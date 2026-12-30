#!/usr/bin/env python3
"""Safe, resumable migration of prediction history from old Supabase to staging.

Source is transaction-level read-only. Target rows are inserted only when the
primary key is absent. Existing rows are never updated or deleted.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import psycopg
from psycopg.rows import tuple_row

TABLES = {
    "race_predictions": {
        "pk": ("race_date", "venue_code", "race_no"),
        "columns": (
            "race_date", "venue_code", "race_no", "heads_json", "ranking_json",
            "scenarios_json", "saved_at", "predicted_tickets_json", "combined_odds",
            "stake_tier", "feature_evidence_json", "prediction_source",
        ),
    },
    "race_scenario_predictions": {
        "pk": ("race_date", "venue_code", "race_no", "scenario_key"),
        "columns": (
            "race_date", "venue_code", "race_no", "scenario_key", "scenario_label",
            "head_boat", "score", "tickets_json", "prediction_source", "saved_at",
            "combined_odds",
        ),
    },
}


def secure_url(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().rstrip(".")
    if not host.endswith(".pooler.supabase.com"):
        raise ValueError(f"Supabase shared pooler hostname required; got {host or 'empty'}")
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k.lower() not in {"sslmode", "hostaddr"}]
    query.append(("sslmode", "require"))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def digest(rows) -> str:
    h = hashlib.sha256()
    for row in rows:
        h.update(json.dumps(row, ensure_ascii=False, separators=(",", ":"), default=str).encode())
        h.update(b"\n")
    return h.hexdigest()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    source_url = os.getenv("OLD_SUPABASE_DATABASE_URL", "").strip()
    target_url = os.getenv("DATABASE_URL", "").strip()
    if not source_url or not target_url or source_url == target_url:
        print("ERROR: distinct OLD_SUPABASE_DATABASE_URL and DATABASE_URL are required.", file=sys.stderr)
        return 2

    totals = {}
    with psycopg.connect(secure_url(source_url), row_factory=tuple_row) as source, \
         psycopg.connect(secure_url(target_url), row_factory=tuple_row) as target:
        with target.transaction():
            if not target.execute("SELECT pg_try_advisory_xact_lock(%s)", (7319420261231,)).fetchone()[0]:
                print("ERROR: another prediction migration is running.", file=sys.stderr)
                return 3

        for table, spec in TABLES.items():
            cols = spec["columns"]
            pk = spec["pk"]
            col_sql = ", ".join('"' + c + '"' for c in cols)
            order_sql = ", ".join('"' + c + '"' for c in pk)
            source_sql = f'SELECT {col_sql} FROM public."{table}" ORDER BY {order_sql}'
            target_sql = f'SELECT {col_sql} FROM public."{table}" ORDER BY {order_sql}'

            with source.transaction():
                source.execute("SET TRANSACTION READ ONLY")
                src_rows = source.execute(source_sql).fetchall()
            with target.transaction():
                dst_rows = target.execute(target_sql).fetchall()

            src_by_key = {tuple(row[cols.index(k)] for k in pk): row for row in src_rows}
            dst_by_key = {tuple(row[cols.index(k)] for k in pk): row for row in dst_rows}
            missing = [src_by_key[k] for k in src_by_key.keys() - dst_by_key.keys()]
            common = src_by_key.keys() & dst_by_key.keys()
            mismatched = [k for k in common if digest([src_by_key[k]]) != digest([dst_by_key[k]])]
            missing.sort(key=lambda row: tuple(row[cols.index(k)] for k in pk))
            missing_hash = digest(missing)
            print(
                f"TABLE={table} source={len(src_rows)} target={len(dst_rows)} "
                f"missing={len(missing)} existing_mismatch={len(mismatched)} "
                f"missing_sha256={missing_hash}"
            )
            if mismatched:
                print(f"CONTENT_MISMATCH table={table} count={len(mismatched)}; no rows changed.")
                return 4

            inserted = 0
            if not args.dry_run and missing:
                placeholders = ", ".join(["%s"] * len(cols))
                conflict = ", ".join('"' + k + '"' for k in pk)
                insert_sql = (
                    f'INSERT INTO public."{table}" ({col_sql}) VALUES ({placeholders}) '
                    f'ON CONFLICT ({conflict}) DO NOTHING'
                )
                with target.transaction():
                    with target.cursor() as cur:
                        cur.executemany(insert_sql, missing)
                        inserted = cur.rowcount if cur.rowcount >= 0 else 0

            # Re-read target and verify every source key/value; never accept count-only equality.
            with target.transaction():
                verified_rows = target.execute(target_sql).fetchall()
            verified_by_key = {
                tuple(row[cols.index(k)] for k in pk): row for row in verified_rows
            }
            post_mismatch = [
                k for k, row in src_by_key.items()
                if k not in verified_by_key or digest([row]) != digest([verified_by_key[k]])
            ]
            if not args.dry_run and post_mismatch:
                print(f"POST_VERIFY_FAILED table={table} count={len(post_mismatch)}", file=sys.stderr)
                return 5

            totals[table] = {
                "source": len(src_rows), "target_before": len(dst_rows),
                "missing": len(missing), "inserted": inserted,
                "existing_mismatch": len(mismatched),
                "post_verify_mismatch": len(post_mismatch),
            }

    print("PREDICTION_MIGRATION_TOTALS " + json.dumps(totals, ensure_ascii=False))
    print("DRY_RUN_OK" if args.dry_run else "MIGRATION_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
