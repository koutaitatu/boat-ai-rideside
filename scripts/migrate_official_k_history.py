#!/usr/bin/env python3
"""Resumable, source-read-only migration of official_k_results into Render Postgres.

Required environment:
  OLD_SUPABASE_DATABASE_URL  Source PostgreSQL URL (read-only role recommended)
  DATABASE_URL               Render staging target PostgreSQL URL

Run:
  python scripts/migrate_official_k_history.py --dry-run
  python scripts/migrate_official_k_history.py

Each date is one target transaction. A failed date rolls back and is retried next run.
Rows are inserted with ON CONFLICT DO NOTHING; existing target rows are never overwritten.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import sys
from datetime import date, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import psycopg
from psycopg.rows import tuple_row

COLUMNS = (
    "race_date", "venue_code", "race_no", "boat_no", "racer_number",
    "racer_name", "course_no", "finish", "motor_number", "boat_number",
    "exhibition_time", "start_timing", "source", "collected_at",
)
PK_ORDER = "race_date, venue_code, race_no, boat_no, racer_number"
INSERT_SQL = (
    "INSERT INTO official_k_results (" + ", ".join(COLUMNS) + ") VALUES ("
    + ", ".join(["%s"] * len(COLUMNS)) + ") "
    "ON CONFLICT (race_date, venue_code, race_no, boat_no, racer_number) DO NOTHING"
)


def require_ssl_ipv4(url: str) -> str:
    """Require Supabase shared pooler (IPv4) and TLS; never pin a transient IP."""
    parts = urlsplit(url)
    hostname = (parts.hostname or "").lower().rstrip(".")
    if not hostname:
        raise ValueError("Database URL must contain a hostname.")
    if not hostname.endswith(".pooler.supabase.com"):
        raise ValueError(
            f"IPv4-safe shared pooler hostname required; configured host is {hostname}. "
            "Use the exact Session pooler connection string from Supabase Connect."
        )
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() not in {"sslmode", "hostaddr"}
    ]
    query.append(("sslmode", "require"))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def row_digest(rows) -> str:
    h = hashlib.sha256()
    for row in rows:
        h.update(json.dumps(row, ensure_ascii=False, separators=(",", ":"), default=str).encode())
        h.update(b"\n")
    return h.hexdigest()


def day_range(start: date, end: date):
    current = start
    while current <= end:
        yield current.strftime("%Y%m%d")
        current += timedelta(days=1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default="20251220", help="YYYYMMDD, inclusive")
    parser.add_argument("--end", default="20261231", help="YYYYMMDD, inclusive")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    source_url = os.getenv("OLD_SUPABASE_DATABASE_URL", "").strip()
    target_url = os.getenv("DATABASE_URL", "").strip()
    if not source_url or not target_url:
        print("ERROR: OLD_SUPABASE_DATABASE_URL and DATABASE_URL are required.", file=sys.stderr)
        return 2
    if source_url == target_url:
        print("ERROR: source and target URLs must be different.", file=sys.stderr)
        return 2

    start = date(int(args.start[:4]), int(args.start[4:6]), int(args.start[6:8]))
    end = date(int(args.end[:4]), int(args.end[4:6]), int(args.end[6:8]))
    if end < start:
        print("ERROR: --end must be on or after --start.", file=sys.stderr)
        return 2

    source_options = require_ssl_ipv4(source_url)
    target_options = require_ssl_ipv4(target_url)

    with psycopg.connect(source_options, row_factory=tuple_row, autocommit=False) as source, \
         psycopg.connect(target_options, row_factory=tuple_row, autocommit=False) as target:
        # A session-level advisory lock prevents two migration runs from racing.
        lock_key = 7319420261228
        if not target.execute("SELECT pg_try_advisory_lock(%s)", (lock_key,)).fetchone()[0]:
            print("ERROR: another official K history migration is already running.", file=sys.stderr)
            return 3

        # Enforce read-only at the database transaction level, in addition to using a
        # read-only source role. No source DDL/DML is ever issued by this program.
        with source.transaction():
            source.execute("SET TRANSACTION READ ONLY")
            source.execute("SET LOCAL statement_timeout = '120s'")
            source_summary = source.execute(
                "SELECT COUNT(*), MIN(race_date), MAX(race_date) FROM official_k_results"
            ).fetchone()

        print(f"SOURCE_SUMMARY rows={source_summary[0]} min={source_summary[1]} max={source_summary[2]}")
        if args.dry_run:
            # Full read-only comparison by race date. No target writes or audit-table changes.
            totals = {"days": 0, "source_rows": 0, "target_rows": 0,
                      "missing_source_keys": 0, "content_mismatches": 0,
                      "target_only_keys": 0}
            pk_indexes = tuple(COLUMNS.index(k) for k in
                               ("race_date", "venue_code", "race_no", "boat_no", "racer_number"))
            for day in day_range(start, end):
                with source.transaction():
                    source.execute("SET TRANSACTION READ ONLY")
                    src_rows = source.execute(
                        "SELECT " + ", ".join(COLUMNS) +
                        " FROM official_k_results WHERE race_date=%s ORDER BY " + PK_ORDER,
                        (day,),
                    ).fetchall()
                with target.transaction():
                    dst_rows = target.execute(
                        "SELECT " + ", ".join(COLUMNS) +
                        " FROM official_k_results WHERE race_date=%s ORDER BY " + PK_ORDER,
                        (day,),
                    ).fetchall()
                src_map = {tuple(row[i] for i in pk_indexes): row for row in src_rows}
                dst_map = {tuple(row[i] for i in pk_indexes): row for row in dst_rows}
                common = src_map.keys() & dst_map.keys()
                mismatches = sum(1 for key in common
                                 if row_digest([src_map[key]]) != row_digest([dst_map[key]]))
                missing = len(src_map.keys() - dst_map.keys())
                target_only = len(dst_map.keys() - src_map.keys())
                totals["days"] += 1
                totals["source_rows"] += len(src_rows)
                totals["target_rows"] += len(dst_rows)
                totals["missing_source_keys"] += missing
                totals["content_mismatches"] += mismatches
                totals["target_only_keys"] += target_only
                if missing or mismatches or target_only:
                    print(f"DRY_RUN_DATE date={day} source={len(src_rows)} target={len(dst_rows)} "
                          f"missing={missing} mismatched={mismatches} target_only={target_only}")
            print("OFFICIAL_K_DRY_RUN_TOTALS " + json.dumps(totals, ensure_ascii=False))
            if totals["content_mismatches"]:
                print("DRY_RUN_BLOCKED: existing primary keys have different content.", file=sys.stderr)
                return 4
            print("DRY_RUN_OK: full key/content comparison complete; target was not modified.")
            return 0

        with target.transaction():
            target.execute("""
                CREATE TABLE IF NOT EXISTS official_k_migration_audit (
                    race_date TEXT PRIMARY KEY,
                    source_rows BIGINT NOT NULL,
                    target_rows BIGINT NOT NULL,
                    source_sha256 TEXT NOT NULL,
                    target_sha256 TEXT NOT NULL,
                    status TEXT NOT NULL,
                    verified_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)

        totals = {"days": 0, "inserted": 0, "verified": 0, "failed": 0}
        for day in day_range(start, end):
            try:
                # One source date at a time keeps memory bounded and makes retries cheap.
                with source.transaction():
                    source.execute("SET TRANSACTION READ ONLY")
                    rows = source.execute(
                        "SELECT " + ", ".join(COLUMNS) +
                        " FROM official_k_results WHERE race_date=%s ORDER BY " + PK_ORDER,
                        (day,),
                    ).fetchall()
                if not rows:
                    continue
                source_hash = row_digest(rows)

                with target.transaction():
                    prior = target.execute(
                        "SELECT source_rows, source_sha256, status FROM official_k_migration_audit WHERE race_date=%s",
                        (day,),
                    ).fetchone()
                    if prior and prior[2] == "verified" and prior[0] == len(rows) and prior[1] == source_hash:
                        # Recheck actual target content before accepting a previous checkpoint.
                        existing = target.execute(
                            "SELECT " + ", ".join(COLUMNS) +
                            " FROM official_k_results WHERE race_date=%s ORDER BY " + PK_ORDER,
                            (day,),
                        ).fetchall()
                        if len(existing) == len(rows) and row_digest(existing) == source_hash:
                            totals["days"] += 1
                            totals["verified"] += 1
                            print(f"SKIP_VERIFIED date={day} rows={len(rows)}")
                            continue

                    before = target.execute(
                        "SELECT COUNT(*) FROM official_k_results WHERE race_date=%s", (day,)
                    ).fetchone()[0]
                    with target.cursor() as insert_cursor:
                        insert_cursor.executemany(INSERT_SQL, rows)
                    actual = target.execute(
                        "SELECT " + ", ".join(COLUMNS) +
                        " FROM official_k_results WHERE race_date=%s ORDER BY " + PK_ORDER,
                        (day,),
                    ).fetchall()
                    target_hash = row_digest(actual)
                    status = "verified" if len(actual) == len(rows) and target_hash == source_hash else "mismatch"
                    target.execute("""
                        INSERT INTO official_k_migration_audit
                            (race_date, source_rows, target_rows, source_sha256, target_sha256, status, verified_at)
                        VALUES (%s,%s,%s,%s,%s,%s,NOW())
                        ON CONFLICT (race_date) DO UPDATE SET
                            source_rows=EXCLUDED.source_rows,
                            target_rows=EXCLUDED.target_rows,
                            source_sha256=EXCLUDED.source_sha256,
                            target_sha256=EXCLUDED.target_sha256,
                            status=EXCLUDED.status,
                            verified_at=NOW()
                    """, (day, len(rows), len(actual), source_hash, target_hash, status))
                    if status != "verified":
                        raise RuntimeError(
                            f"verification mismatch for {day}: source={len(rows)} target={len(actual)}"
                        )
                    totals["inserted"] += max(0, len(actual) - before)
                    totals["days"] += 1
                    totals["verified"] += 1
                    print(f"VERIFIED date={day} rows={len(rows)} inserted={max(0, len(actual)-before)}")

            except Exception as exc:
                totals["failed"] += 1
                print(f"FAILED date={day} error={type(exc).__name__}", file=sys.stderr)
                # Continue with the next date; the failed date remains safe to retry.
                continue

        print("MIGRATION_TOTALS " + json.dumps(totals, ensure_ascii=False))
        return 1 if totals["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
