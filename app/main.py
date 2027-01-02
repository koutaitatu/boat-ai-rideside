from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request, Response, Header, UploadFile, File, Depends
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
import asyncio
from collections import deque
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from pydantic import ValidationError
import json
import io
import math
import logging
import traceback
import os
import secrets
import hashlib
import hmac
import sqlite3
import re
import time
import unicodedata
import httpx
from datetime import datetime, timedelta
from time import perf_counter
from zoneinfo import ZoneInfo

from .models import AnalyzeRequest, Race, Boat
from .prediction_gates import preview_evidence_status
from .rideside import candidate_tickets, independent_rideside_tickets, krestiva_character_tickets, rideside_tickets, right_axis
from .odds import combined_odds, priced_tickets
from .scoring import rank_boats, rank_rideside_boats, rank_new_ai_boats, rank_krestiva_character_boats, estimate_race_scenarios
from .providers.boatrace_openapi import BoatRaceOpenAPIProvider, BOAT_RACE_VENUE_NAMES, BOATERS_SLUGS, _BoatersTableParser, _RacerProfileHTMLParser
from .providers.boatrace_odds import fetch_candidate_trifecta_odds, parse_official_odds_metadata, fetch_official_odds_metadata_response, close_official_odds_client, _get_official_odds_client
from .providers.base import ProviderNotConfigured
from .worker_lock import WorkerAdvisoryLock
from .worker_supervisor import supervise_worker

logger = logging.getLogger("boat_ai.race_data")


def _venue_display_name(venue_no):
    """Return the Japanese venue name for operational diagnostics."""
    try:
        number = int(venue_no)
    except (TypeError, ValueError):
        return f"会場コード{venue_no}"
    return BOAT_RACE_VENUE_NAMES.get(number) or BOAT_RACE_VENUE_NAMES.get(str(number)) or f"会場コード{number:02d}"

# Apify automatic jobs are paused by default. Manual/diagnostic Apify endpoints remain available.
_APIFY_AUTO_ENABLED = os.getenv("KRESTIVA_ENABLE_APIFY_AUTO", "false").strip().lower() in ("1", "true", "yes", "on")

# Server-side T-10/T-5 odds capture is explicitly opt-in per environment.
# It uses official/public odds providers only; it does not use Safari or Apify.
_SERVER_ODDS_WORKER_ENABLED = os.getenv("KRESTIVA_ENABLE_SERVER_ODDS_WORKER", "false").strip().lower() in ("1", "true", "yes", "on")

# Allows staging to pause all automatic race-data ingestion without disabling the app UI.
_RACE_DATA_WORKERS_ENABLED = os.getenv("KRESTIVA_ENABLE_RACE_DATA_WORKERS", "true").strip().lower() in ("1", "true", "yes", "on")

# Independently resume the primary race inventory/prediction scan without enabling K-file repair jobs.
_AUTO_PREDICTION_SCAN_ENABLED = os.getenv("KRESTIVA_ENABLE_AUTO_PREDICTION_SCAN", "false").strip().lower() in ("1", "true", "yes", "on")

# Dedicated switch: official odds change monitoring can run while other race-data workers are paused.
_OFFICIAL_ODDS_CHANGE_MONITOR_ENABLED = os.getenv("KRESTIVA_ENABLE_OFFICIAL_ODDS_CHANGE_MONITOR", "false").strip().lower() in ("1", "true", "yes", "on")

# Independently allow only the missing-model AI saver while all race-data workers remain paused.
_NEW_AI_WAITING_WORKER_ENABLED = os.getenv("KRESTIVA_ENABLE_NEW_AI_WAITING_WORKER", "false").strip().lower() in ("1", "true", "yes", "on")

BASE = Path(__file__).resolve().parent
app = FastAPI(title="KRESTIVA AI", version="1.0.0")


@app.on_event("shutdown")
async def close_official_odds_http_pool():
    await close_official_odds_client()


# Lightweight runtime observability. This is intentionally in-memory only:
# it never reads or writes race, ticket, bankroll, or user data.
_RUNTIME_SAMPLE_LIMIT = 120
_RUNTIME_SLOW_REQUEST_SECONDS = 1.0
_RUNTIME_EVENT_LOOP_INTERVAL_SECONDS = 5.0
_RUNTIME_EVENT_LOOP_LAG_WARNING_SECONDS = 0.25
_runtime_request_durations = deque(maxlen=_RUNTIME_SAMPLE_LIMIT)
_runtime_event_loop_lags = deque(maxlen=_RUNTIME_SAMPLE_LIMIT)
_runtime_metrics = {
    "requests_total": 0,
    "slow_requests_total": 0,
    "last_request_at": None,
    "last_slow_request": None,
    "event_loop_last_lag_ms": None,
    "event_loop_max_lag_ms": 0.0,
    "event_loop_lag_warnings": 0,
    "monitor_started_at": None,
}
_runtime_monitor_task = None


def _runtime_diagnostics_snapshot():
    request_samples = list(_runtime_request_durations)
    lag_samples = list(_runtime_event_loop_lags)
    return {
        **_runtime_metrics,
        "request_samples": len(request_samples),
        "request_avg_ms": round(sum(request_samples) / len(request_samples) * 1000, 1) if request_samples else None,
        "request_max_ms": round(max(request_samples) * 1000, 1) if request_samples else None,
        "event_loop_samples": len(lag_samples),
        "event_loop_avg_lag_ms": round(sum(lag_samples) / len(lag_samples) * 1000, 1) if lag_samples else None,
        "event_loop_max_lag_ms": round(max(lag_samples) * 1000, 1) if lag_samples else None,
        "thresholds": {
            "slow_request_ms": int(_RUNTIME_SLOW_REQUEST_SECONDS * 1000),
            "event_loop_lag_warning_ms": int(_RUNTIME_EVENT_LOOP_LAG_WARNING_SECONDS * 1000),
            "event_loop_sample_interval_seconds": _RUNTIME_EVENT_LOOP_INTERVAL_SECONDS,
        },
    }


@app.middleware("http")
async def record_runtime_request(request, call_next):
    started = perf_counter()
    try:
        response = await call_next(request)
        return response
    finally:
        elapsed = perf_counter() - started
        _runtime_metrics["requests_total"] += 1
        _runtime_metrics["last_request_at"] = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
        _runtime_request_durations.append(elapsed)
        if elapsed >= _RUNTIME_SLOW_REQUEST_SECONDS:
            _runtime_metrics["slow_requests_total"] += 1
            _runtime_metrics["last_slow_request"] = {
                "method": request.method,
                "path": request.url.path,
                "duration_ms": round(elapsed * 1000, 1),
                "at": _runtime_metrics["last_request_at"],
            }
            logger.warning(
                "SLOW_API_REQUEST method=%s path=%s duration_ms=%.1f",
                request.method, request.url.path, elapsed * 1000,
            )


async def _runtime_event_loop_monitor():
    """Measure event-loop scheduling delay without touching application data."""
    loop = asyncio.get_running_loop()
    expected = loop.time() + _RUNTIME_EVENT_LOOP_INTERVAL_SECONDS
    _runtime_metrics["monitor_started_at"] = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
    logger.info("RUNTIME_EVENT_LOOP_MONITOR_STARTED interval=%ss", _RUNTIME_EVENT_LOOP_INTERVAL_SECONDS)
    try:
        while True:
            await asyncio.sleep(_RUNTIME_EVENT_LOOP_INTERVAL_SECONDS)
            now = loop.time()
            lag = max(0.0, now - expected)
            _runtime_event_loop_lags.append(lag)
            lag_ms = round(lag * 1000, 1)
            _runtime_metrics["event_loop_last_lag_ms"] = lag_ms
            _runtime_metrics["event_loop_max_lag_ms"] = max(
                float(_runtime_metrics["event_loop_max_lag_ms"]), lag_ms
            )
            if lag >= _RUNTIME_EVENT_LOOP_LAG_WARNING_SECONDS:
                _runtime_metrics["event_loop_lag_warnings"] += 1
                logger.warning("EVENT_LOOP_LAG lag_ms=%.1f interval_seconds=%s",
                               lag_ms, _RUNTIME_EVENT_LOOP_INTERVAL_SECONDS)
            expected = now + _RUNTIME_EVENT_LOOP_INTERVAL_SECONDS
    except asyncio.CancelledError:
        raise


# Admin PIN sessions are short-lived and signed with the existing server-side admin secret.
_ADMIN_PIN_ATTEMPTS = {}
_ADMIN_PIN_WINDOW_SECONDS = 900
_ADMIN_PIN_MAX_ATTEMPTS = 5
_ADMIN_SESSION_SECONDS = 900


def _admin_session_token(expiry):
    secret = os.getenv("KRESTIVA_ADMIN_PASSWORD", "").strip()
    if not secret:
        return ""
    signature = hmac.new(secret.encode("utf-8"), f"krestiva-admin:{expiry}".encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{expiry}.{signature}"


def _admin_session_valid(request):
    token = request.cookies.get("krestiva_admin_session", "")
    try:
        expiry_text, supplied = token.split(".", 1)
        expiry = int(expiry_text)
    except (ValueError, TypeError):
        return False
    if expiry < int(time.time()):
        return False
    expected = _admin_session_token(expiry)
    return bool(expected) and secrets.compare_digest(supplied, expected.split(".", 1)[1])


@app.post("/api/admin/pin-login")
async def admin_pin_login(request: Request):
    pin = os.getenv("KRESTIVA_ADMIN_PIN", "").strip()
    signing_secret = os.getenv("KRESTIVA_ADMIN_PASSWORD", "").strip()
    if not re.fullmatch(r"\d{4}", pin) or not signing_secret:
        return JSONResponse(status_code=503, content={"ok": False, "message": "管理者PINが未設定です。ステージングの環境変数を設定してください。"})
    client_ip = request.client.host if request.client else "unknown"
    now = time.time()
    state = _ADMIN_PIN_ATTEMPTS.get(client_ip, {"count": 0, "window_start": now, "locked_until": 0})
    if state["locked_until"] > now:
        return JSONResponse(status_code=429, content={"ok": False, "message": "試行回数が上限に達しました。15分後に再試行してください。"})
    if now - state["window_start"] >= _ADMIN_PIN_WINDOW_SECONDS:
        state = {"count": 0, "window_start": now, "locked_until": 0}
    try:
        body = await request.json()
    except Exception:
        body = {}
    supplied = str(body.get("pin", "")) if isinstance(body, dict) else ""
    if not secrets.compare_digest(supplied, pin):
        state["count"] += 1
        if state["count"] >= _ADMIN_PIN_MAX_ATTEMPTS:
            state["locked_until"] = now + _ADMIN_PIN_WINDOW_SECONDS
        _ADMIN_PIN_ATTEMPTS[client_ip] = state
        remaining = max(0, _ADMIN_PIN_MAX_ATTEMPTS - state["count"])
        return JSONResponse(status_code=401, content={"ok": False, "message": f"PINが違います。残り試行回数: {remaining}回"})
    _ADMIN_PIN_ATTEMPTS.pop(client_ip, None)
    expiry = int(now + _ADMIN_SESSION_SECONDS)
    response = JSONResponse(content={"ok": True, "expires_in": _ADMIN_SESSION_SECONDS})
    response.set_cookie(
        "krestiva_admin_session", _admin_session_token(expiry),
        max_age=_ADMIN_SESSION_SECONDS, httponly=True, secure=True,
        samesite="strict", path="/",
    )
    return response


@app.post("/api/admin/pin-logout")
def admin_pin_logout():
    response = JSONResponse(content={"ok": True})
    response.delete_cookie("krestiva_admin_session", path="/", secure=True, httponly=True, samesite="strict")
    return response

@app.exception_handler(Exception)
async def log_unhandled_api_exception(request, exc):
    """Log the traceback and return a JSON diagnostic instead of opaque HTML 500."""
    logger.exception(
        "UNHANDLED_API_EXCEPTION method=%s path=%s error_type=%s error=%s",
        request.method, request.url.path, type(exc).__name__, str(exc)[:500],
    )
    return JSONResponse(
        status_code=500,
        content={
            "detail": "サーバー内部エラー",
            "error_type": type(exc).__name__,
            "error": str(exc)[:500],
            "traceback": traceback.format_exc()[-5000:],
            "path": request.url.path,
        },
    )

app.add_middleware(CORSMiddleware, allow_origins=["https://boaters-boatrace.com", "https://www.boaters-boatrace.com"], allow_methods=["POST", "GET", "OPTIONS"], allow_headers=["Content-Type"])
# Compress large HTML/JSON responses to reduce transfer size on mobile Safari.
app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=5)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
provider = BoatRaceOpenAPIProvider()
_official_k_import_resume_task = None
_meeting_history_refresh_last_started = 0.0

_finished_results_import_task = None

_saved_payout_backfill_task = None
_saved_payout_backfill_status = {
    "running": False, "dates_total": 0, "dates_done": 0,
    "current_date": None, "saved_races": 0, "evaluated_predictions": 0,
    "errors": [], "started_at": None, "finished_at": None, "error": None,
}

# Upcoming races are cached by the normal schedule scan. A lightweight worker
# checks only BOATERS AI pages inside the publication window, without repeatedly
# re-fetching all 24 venue schedules.
_boaters_ai_realtime_task = None
_boaters_ai_schedule_task = None
_boaters_ai_realtime_targets = {}
_boaters_ai_realtime_status = {
    "running": False, "poll_interval_seconds": 30,
    "checked": 0, "saved": 0, "waiting": 0,
    "last_check_at": None, "last_error": None,
}

async def _boaters_ai_schedule_worker():
    """Refresh only the race deadlines needed by the optional BOATERS AI fetcher."""
    logger.info("BOATERS_AI_SCHEDULE_WORKER_STARTED interval=180s")
    while True:
        try:
            now = datetime.now(_AUTO_TZ)
            date_key = now.strftime("%Y%m%d")
            venue_data = await provider.get_today_venues(date_key)
            venues = venue_data.get("venues") or {}
            refreshed = 0
            active_keys = set()
            for venue_code, venue_info in venues.items():
                try:
                    venue_no = int(venue_code)
                    if venue_no not in range(1, 25):
                        continue
                    race_list = await provider.get_venue_races(str(venue_no), date_key)
                    for race_item in race_list.get("races") or []:
                        race_no = int(race_item.get("race_no") or 0)
                        if race_no not in range(1, 13) or race_item.get("has_result"):
                            continue
                        deadline = _parse_race_deadline(race_item.get("closed_at"), now.date())
                        if deadline is None or deadline <= now:
                            continue
                        key = f"{date_key}:{venue_no}:{race_no}"
                        _boaters_ai_realtime_targets[key] = {
                            "date": date_key, "venue": venue_no,
                            "race_no": race_no, "deadline": deadline,
                        }
                        active_keys.add(key)
                        refreshed += 1
                except Exception as exc:
                    logger.warning(
                        "BOATERS_AI_SCHEDULE_VENUE_FAILED venue=%s error=%s",
                        venue_code, type(exc).__name__,
                    )
            for key, item in list(_boaters_ai_realtime_targets.items()):
                if item.get("date") != date_key or key not in active_keys:
                    _boaters_ai_realtime_targets.pop(key, None)
            logger.info(
                "BOATERS_AI_SCHEDULE_REFRESH_DONE date=%s venues=%s targets=%s",
                date_key, len(venues), refreshed,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("BOATERS_AI_SCHEDULE_REFRESH_FAILED error=%s", type(exc).__name__)
        await asyncio.sleep(180)


async def _boaters_ai_realtime_worker():
    _boaters_ai_realtime_status["running"] = True
    logger.info("BOATERS_AI_REALTIME_WORKER_STARTED interval=30s")
    try:
        while True:
            now = datetime.now(_AUTO_TZ)
            date_key = now.strftime("%Y%m%d")
            # Remove stale dates and races that have passed their deadline.
            for key, item in list(_boaters_ai_realtime_targets.items()):
                if item.get("date") != date_key:
                    _boaters_ai_realtime_targets.pop(key, None)
                    continue
                deadline = item.get("deadline")
                if deadline is None or deadline <= now:
                    _boaters_ai_realtime_targets.pop(key, None)
                    continue
                minutes_to_deadline = (deadline - now).total_seconds() / 60.0
                if not 0 < minutes_to_deadline <= 14:
                    continue
                venue_no, race_no = item["venue"], item["race_no"]
                if await asyncio.to_thread(_load_boaters_ai_snapshot, date_key, venue_no, race_no):
                    _boaters_ai_realtime_targets.pop(key, None)
                    continue
                _boaters_ai_realtime_status["checked"] += 1
                result = await _fetch_and_save_boaters_ai_snapshot(date_key, venue_no, race_no)
                if result.get("saved"):
                    _boaters_ai_realtime_status["saved"] += 1
                    _boaters_ai_realtime_targets.pop(key, None)
                else:
                    _boaters_ai_realtime_status["waiting"] += 1
                    if result.get("reason") not in ("server_fetch_cooldown", "http_403_cooldown", "not_published", "parse_empty"):
                        _boaters_ai_realtime_status["last_error"] = str(result.get("reason") or "取得失敗")
                await asyncio.sleep(0.5)
            _boaters_ai_realtime_status["last_check_at"] = now.isoformat(timespec="seconds")
            await asyncio.sleep(30)
    except asyncio.CancelledError:
        raise
    finally:
        _boaters_ai_realtime_status["running"] = False


async def _refresh_boaters_results_if_supported(limit: int = 50, race_date: str | None = None):
    """Call the optional BOATERS result refresher only when implemented."""
    refresher = getattr(provider, "refresh_boaters_results", None)
    if not callable(refresher):
        return {"fetched": 0, "evaluated": 0, "diagnostics": {"available": False, "reason": "provider_method_unavailable"}, "source": None}
    return await refresher(limit=limit, race_date=race_date)


async def _run_finished_results_import(date):
    import_started = perf_counter()
    official_elapsed_ms = None
    boaters_elapsed_ms = None
    try:
        target = date or datetime.now(_AUTO_TZ).strftime("%Y%m%d")
        provider._finished_results_import_status.update({
            "running": True, "percent": 10, "stage": "全国24場の結果取得",
            "message": "公式結果データから全国24場・各レースの公開済み結果を取得しています。"
        })
        # The official importer evaluates primary predictions and all saved
        # scenario predictions in one bulk transaction. BOATERS fallback writes
        # each recovered result through _save_race_result, which evaluates both
        # prediction types as well. Running reconcile_saved_evaluations before
        # and after this flow only repeats per-race DB reads/writes (and was
        # re-evaluating already-complete rows), so keep the single bulk path.
        official_started = perf_counter()
        official_result = await provider.import_finished_results(target)
        official_elapsed_ms = round((perf_counter() - official_started) * 1000)
        current_percent = int(provider._finished_results_import_status.get("percent") or 0)
        provider._finished_results_import_status.update({
            "running": True, "percent": max(90, current_percent), "stage": "BOATERS未取得分の補完",
            "message": "公式データで未取得の予想対象レースをBOATERSで追加確認しています。",
            "official_result": official_result
        })
        boaters_started = perf_counter()
        boaters_result = await _refresh_boaters_results_if_supported(limit=100, race_date=target)
        boaters_elapsed_ms = round((perf_counter() - boaters_started) * 1000)
        result = {
            "date": target,
            "official_all_venue_import": official_result,
            "boaters_missing_result_refresh": boaters_result,
            "venues_with_results": int(official_result.get("venues_with_results") or 0),
            "saved_races": int(official_result.get("saved_races") or 0),
            "evaluated_predictions": int(official_result.get("evaluated_predictions") or 0) + int(boaters_result.get("evaluated") or 0),
            "boaters_fetched": int(boaters_result.get("fetched") or 0),
            "evaluation_source": "bulk_import_and_boaters_result_save"
        }
        total_elapsed_ms = round((perf_counter() - import_started) * 1000)
        logger.info(
            "FINISHED_RESULTS_IMPORT_PHASE_TIMING date=%s official_ms=%s boaters_ms=%s total_ms=%s saved_races=%s evaluated=%s",
            target, official_elapsed_ms, boaters_elapsed_ms, total_elapsed_ms,
            result["saved_races"], result["evaluated_predictions"],
        )
        provider._finished_results_import_status.update({
            "running": False, "percent": 100, "stage": "完了",
            "message": "全国24場の公開済み結果取得・BOATERS補完・予想照合が完了しました。未公開や欠損結果は未確定のままです。",
            "result": result, "error": None, "source": "Boatrace Open API + BOATERS",
            "timing_ms": {"official": official_elapsed_ms, "boaters": boaters_elapsed_ms, "total": total_elapsed_ms}
        })
    except Exception as exc:
        total_elapsed_ms = round((perf_counter() - import_started) * 1000)
        logger.exception(
            "FINISHED_RESULTS_IMPORT_FAILED date=%s official_ms=%s boaters_ms=%s total_ms=%s",
            date, official_elapsed_ms, boaters_elapsed_ms, total_elapsed_ms,
        )
        provider._finished_results_import_status.update({"running": False, "percent": 100, "stage": "エラー", "message": "全国結果の取得・照合に失敗しました。", "error": str(exc)[:300], "timing_ms": {"official": official_elapsed_ms, "boaters": boaters_elapsed_ms, "total": total_elapsed_ms}})


_AUTO_TZ = ZoneInfo("Asia/Tokyo")
_auto_prediction_task = None
_auto_prediction_last_import_date = None
_model_nightly_audit_task = None
_model_nightly_audit_status = {
    "enabled": True, "running": False, "last_run_at": None,
    "last_run_date": None, "next_run_local": "毎日 02:30 JST",
    "same_race_count": 0, "models": {}, "note": "保存済みの独立モデル予想と確定結果を毎晩集計します。"
}
auto_prediction_status = {
    "running": False, "date": None, "last_scan_at": None,
    "venues_checked": 0, "venues_total": 0, "closed_venues_included": 0,
    "race_items_seen": 0, "result_races_skipped": 0, "completed_races_seen": 0,
    "past_deadline_skipped": 0, "past_deadline_races_recorded": 0,
    "future_races": 0, "scheduled_races_found": 0, "missing_deadline_races": 0,
    "races_checked": 0, "predictions_saved": 0, "already_saved": 0,
    "waiting_preview": 0, "unknown_schedule": 0, "race_samples": [], "venue_progress": [], "results_fetched": 0,
    "last_result_check_at": None, "errors": [], "daily_import": "未実行", "venue_inventory": [],
    "last_completed_venue_progress": [], "last_completed_venues_checked": 0, "last_completed_scan_at": None,
    "boaters_ai_auto_fetch": _boaters_ai_fetch_status if "_boaters_ai_fetch_status" in globals() else {},
}


def _ensure_model_nightly_history_table():
    """Create only the additive daily-metrics table; never alters or deletes race data."""
    with provider._db_connect() as db:
        if getattr(provider, "_db_backend", "") == "PostgreSQL":
            db.execute("SELECT pg_advisory_xact_lock(20261228, 1)")
        db.execute("""CREATE TABLE IF NOT EXISTS model_nightly_metric_history (
            snapshot_date TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            sample_count INTEGER NOT NULL DEFAULT 0,
            payload_json TEXT NOT NULL
        )""")


def _load_model_nightly_audit_state():
    """Restore retry progress after process restarts; does not touch race predictions."""
    try:
        with provider._db_connect() as db:
            row = db.execute("SELECT payload_json FROM model_nightly_audit_state WHERE id=1").fetchone()
        if not row:
            return {}
        payload = json.loads(row[0] or "{}")
        return payload if isinstance(payload, dict) else {}
    except Exception:
        logger.exception("MODEL_NIGHTLY_AUDIT_STATE_LOAD_FAILED")
        return {}


def _save_model_nightly_audit_state(status):
    """Persist only the small audit cursor/status needed to resume safely."""
    payload = {key: status.get(key) for key in (
        "last_run_date", "last_run_at", "last_check_at", "snapshot_date",
        "candidate_same_race_count", "stable_checks", "same_race_count",
        "available", "snapshot_stored"
    )}
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    updated_at = datetime.now(_AUTO_TZ).isoformat(timespec="seconds")
    with provider._db_connect() as db:
        db.execute(
            """INSERT INTO model_nightly_audit_state(id,payload_json,updated_at)
               VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET
               payload_json=excluded.payload_json,updated_at=excluded.updated_at""",
            (encoded, updated_at),
        )


def _store_model_nightly_snapshot(snapshot_date, result):
    if not result.get("available"):
        return False
    _ensure_model_nightly_history_table()
    payload = json.dumps({
        "models": result.get("same_race_comparison", {}).get("models", {}),
        "same_race_count": int(result.get("same_race_count") or 0),
        "note": result.get("note") or "",
    }, ensure_ascii=False, separators=(",", ":"))
    created_at = datetime.now(_AUTO_TZ).isoformat(timespec="seconds")
    with provider._db_connect() as db:
        db.execute(
            """INSERT INTO model_nightly_metric_history(snapshot_date,created_at,sample_count,payload_json)
               VALUES(?,?,?,?) ON CONFLICT(snapshot_date) DO UPDATE SET
               created_at=excluded.created_at,sample_count=excluded.sample_count,payload_json=excluded.payload_json""",
            (snapshot_date, created_at, int(result.get("same_race_count") or 0), payload),
        )
    return True


@app.get("/api/verification/nightly-history")
def model_nightly_audit_history(days: int = Query(default=30, ge=1, le=90)):
    try:
        _ensure_model_nightly_history_table()
        with provider._db_connect() as db:
            rows = db.execute(
                "SELECT snapshot_date,created_at,sample_count,payload_json FROM model_nightly_metric_history ORDER BY snapshot_date DESC LIMIT ?",
                (days,),
            ).fetchall()
        history = []
        for row in rows:
            try:
                payload = json.loads(row[3] or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                payload = {}
            history.append({"date": row[0], "created_at": row[1], "sample_count": int(row[2] or 0), **payload})
        return {"available": True, "days": days, "count": len(history), "history": history}
    except Exception as exc:
        logger.exception("MODEL_NIGHTLY_HISTORY_READ_FAILED")
        raise HTTPException(status_code=503, detail="日別成績履歴を取得できません。") from exc


async def _model_nightly_audit_worker():
    """Persist a stable previous-day four-model snapshot after official results arrive."""
    restored = await asyncio.to_thread(_load_model_nightly_audit_state)
    if restored:
        _model_nightly_audit_status.update(restored)
        logger.info(
            "MODEL_NIGHTLY_AUDIT_STATE_RESTORED last_run_date=%s snapshot_date=%s stable_checks=%s",
            restored.get("last_run_date"), restored.get("snapshot_date"),
            restored.get("stable_checks", 0),
        )
    while True:
        try:
            now = datetime.now(_AUTO_TZ)
            run_date = now.strftime("%Y%m%d")
            if (now.hour >= 2 and (now.hour > 2 or now.minute >= 30)
                    and _model_nightly_audit_status.get("last_run_date") != run_date):
                last_check_raw = _model_nightly_audit_status.get("last_check_at")
                last_check = None
                if last_check_raw:
                    try:
                        last_check = datetime.fromisoformat(last_check_raw)
                    except (TypeError, ValueError):
                        last_check = None
                if last_check is None or (now - last_check).total_seconds() >= 300:
                    _model_nightly_audit_status["running"] = True
                    snapshot_day = (now.date() - timedelta(days=1)).strftime("%Y%m%d")
                    result = await asyncio.to_thread(
                        provider.get_model_race_comparison, None, 2000, snapshot_day, snapshot_day
                    )
                    checked_at = datetime.now(_AUTO_TZ).isoformat(timespec="seconds")
                    same_race_count = int(result.get("same_race_count") or 0)
                    previous_count = int(_model_nightly_audit_status.get("candidate_same_race_count") or 0)
                    stable_checks = int(_model_nightly_audit_status.get("stable_checks") or 0)
                    if result.get("available") and same_race_count > 0:
                        stable_checks = stable_checks + 1 if same_race_count == previous_count else 1
                        _model_nightly_audit_status.update({
                            "candidate_same_race_count": same_race_count,
                            "stable_checks": stable_checks,
                        })
                    else:
                        stable_checks = 0
                        _model_nightly_audit_status.update({
                            "candidate_same_race_count": 0, "stable_checks": 0,
                        })
                    completed = bool(result.get("available")) and same_race_count > 0 and stable_checks >= 2
                    stored = False
                    if completed:
                        stored = await asyncio.to_thread(_store_model_nightly_snapshot, snapshot_day, result)
                    _model_nightly_audit_status.update({
                        "running": False, "last_check_at": checked_at,
                        "last_run_at": checked_at if completed and stored else _model_nightly_audit_status.get("last_run_at"),
                        "last_run_date": run_date if completed and stored else _model_nightly_audit_status.get("last_run_date"),
                        "snapshot_date": snapshot_day,
                        "same_race_count": same_race_count,
                        "models": result.get("same_race_comparison", {}).get("models", {}),
                        "available": bool(result.get("available")),
                        "snapshot_stored": bool(stored),
                        "stable_checks": stable_checks,
                        "retry_in_seconds": 300 if not (completed and stored) else None,
                        "error": result.get("error"),
                    })
                    await asyncio.to_thread(_save_model_nightly_audit_state, _model_nightly_audit_status)
                    if completed and stored:
                        logger.info("MODEL_NIGHTLY_AUDIT_COMPLETED date=%s same_races=%s stored=%s",
                                    snapshot_day, same_race_count, stored)
                    else:
                        logger.info("MODEL_NIGHTLY_AUDIT_WAITING date=%s same_races=%s stable_checks=%s available=%s retry_seconds=300",
                                    snapshot_day, same_race_count, stable_checks, bool(result.get("available")))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _model_nightly_audit_status.update({"running": False, "error": f"{type(exc).__name__}: {str(exc)[:180]}"})
            logger.exception("MODEL_NIGHTLY_AUDIT_FAILED")
        await asyncio.sleep(60)


@app.get("/api/verification/nightly-status")
def model_nightly_audit_status():
    return dict(_model_nightly_audit_status)


def _parse_race_deadline(value, today):
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        normalized = raw.replace("Z", "+00:00")
        if "T" in normalized or " " in normalized:
            parsed = datetime.fromisoformat(normalized)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=_AUTO_TZ)
            return parsed.astimezone(_AUTO_TZ)
        clock = datetime.strptime(raw[-5:], "%H:%M").time()
        return datetime.combine(today, clock, tzinfo=_AUTO_TZ)
    except (TypeError, ValueError):
        return None


def _backfill_virtual_allocation_from_saved_prediction(race_date, venue_no, race_no):
    """Create a virtual allocation from KRESTIVA's own saved prediction only.

    BOATERS AI snapshots and live odds are optional external evidence; neither is
    required to preserve an independently generated KRESTIVA prediction.
    Missing odds remain null and are never inferred.
    """
    if not getattr(provider, "_db_available", False):
        return "database_unavailable"
    get_memo = getattr(provider, "get_fund_memo", None)
    save_memo = getattr(provider, "save_fund_memo", None)
    if not callable(get_memo) or not callable(save_memo):
        return "fund_memo_api_unavailable"
    if get_memo(race_date, venue_no, race_no):
        return "memo_exists"
    try:
        with provider._db_connect() as db:
            row = db.execute(
                """SELECT ranking_json, heads_json, saved_at, prediction_source
                   FROM race_predictions WHERE race_date=? AND venue_code=? AND race_no=?""",
                (str(race_date), str(venue_no), int(race_no))
            ).fetchone()
        if not row:
            return "no_saved_prediction"
        if str(row[3] or "") != "auto":
            return "not_auto_prediction"
        ranking = json.loads(row[0] or "[]")
        heads = json.loads(row[1] or "[]")
        if not isinstance(ranking, list) or not isinstance(heads, list):
            return "prediction_evidence_incomplete"
        scores = {}
        for item in ranking:
            if not isinstance(item, dict):
                continue
            boat = int(item.get("boat") or 0)
            score = float(item.get("score"))
            if boat in range(1, 7) and math.isfinite(score):
                scores[boat] = score
        heads = list(dict.fromkeys(int(x) for x in heads if int(x) in range(1, 7)))
        if len(scores) != 6 or not heads:
            return "prediction_evidence_incomplete"
        candidates = sorted(set(candidate_tickets(heads)))
        ranked = []
        for ticket in candidates:
            try:
                h, s, t = (int(part) for part in ticket.split("-"))
            except (TypeError, ValueError):
                continue
            if len({h, s, t}) != 3 or any(x not in range(1, 7) for x in (h, s, t)):
                continue
            ranked.append((ticket, .40 * scores[h] + .30 * scores[s] + .30 * scores[t]))
        ranked.sort(key=lambda x: (-x[1], x[0]))
        selected = [ticket for ticket, _ in ranked[:18]]
        if len(selected) != 18:
            return "not_18_candidates"
        units, extra = divmod(5000, 18)
        memo = {
            "date": str(race_date), "venue": int(venue_no), "race": int(race_no),
            "combinedOdds": None,
            "tickets": [
                {"ticket": ticket, "amount": units + (1 if i < extra else 0),
                 "odds": None, "source": "krestiva-saved-prediction-18"}
                for i, ticket in enumerate(selected)
            ],
        }
        return "saved" if save_memo(memo) else "memo_save_failed"
    except Exception:
        logger.exception("VIRTUAL_ALLOCATION_BACKFILL_FAILED date=%s venue=%s race=%s", race_date, venue_no, race_no)
        return "backfill_error"


async def _backfill_saved_prediction_allocations_once():
    """Bounded startup sweep for older automatic predictions missing virtual memos."""
    logger.warning("VIRTUAL_ALLOCATION_SWEEP_STARTED db_available=%s", bool(getattr(provider, "_db_available", False)))
    auto_prediction_status["virtual_allocation_sweep"] = {
        "state": "running", "started_at": datetime.now(_AUTO_TZ).isoformat(timespec="seconds")
    }
    if not getattr(provider, "_db_available", False):
        logger.error("VIRTUAL_ALLOCATION_SWEEP_SKIPPED database_unavailable")
        return
    try:
        def load_candidates():
            with provider._db_connect() as db:
                return db.execute(
                    """SELECT DISTINCT p.race_date,p.venue_code,p.race_no
                       FROM race_predictions p
                       LEFT JOIN fund_memos m
                         ON m.race_date=p.race_date AND m.venue_code=p.venue_code
                        AND m.race_no=p.race_no
                       WHERE p.prediction_source='auto' AND m.record_key IS NULL
                       ORDER BY p.race_date DESC,p.venue_code,p.race_no
                       LIMIT 120"""
                ).fetchall()
        candidates = await asyncio.to_thread(load_candidates)
        counts = {}
        for row in candidates:
            state = await asyncio.to_thread(
                _backfill_virtual_allocation_from_saved_prediction,
                str(row[0]), int(row[1]), int(row[2])
            )
            counts[state] = counts.get(state, 0) + 1
        logger.warning(
            "VIRTUAL_ALLOCATION_SWEEP_FINISHED scanned=%s counts=%s",
            len(candidates), json.dumps(counts, ensure_ascii=False, sort_keys=True)
        )

        # Reconcile recent saved results independently of today's live race scan.
        # This catches scenarios saved after the original race-level evaluation.
        def load_result_dates():
            with provider._db_connect() as db:
                return [str(row[0]) for row in db.execute(
                    """SELECT DISTINCT p.race_date
                       FROM race_predictions p
                       JOIN race_results r
                         ON r.race_date=p.race_date AND r.venue_code=p.venue_code
                        AND r.race_no=p.race_no
                       WHERE p.race_date >= ?
                       ORDER BY p.race_date DESC LIMIT 7""",
                    ((datetime.now(_AUTO_TZ) - timedelta(days=7)).strftime("%Y%m%d"),)
                ).fetchall()]
        result_dates = await asyncio.to_thread(load_result_dates)
        reconciliation_by_date = {}
        for result_date in result_dates:
            reconciliation_by_date[result_date] = await asyncio.to_thread(
                provider.reconcile_saved_evaluations, result_date, 1000
            )
        logger.warning(
            "SAVED_RESULT_BACKFILL_FINISHED dates=%s results=%s",
            len(result_dates), json.dumps(reconciliation_by_date, ensure_ascii=False, sort_keys=True)
        )
        auto_prediction_status["saved_result_backfill"] = reconciliation_by_date

        auto_prediction_status["virtual_allocation_sweep"] = {
            "scanned": len(candidates), "counts": counts,
            "finished_at": datetime.now(_AUTO_TZ).isoformat(timespec="seconds")
        }
    except Exception as exc:
        auto_prediction_status["virtual_allocation_sweep"] = {
            "state": "failed", "error": f"{type(exc).__name__}: {str(exc)[:200]}",
            "finished_at": datetime.now(_AUTO_TZ).isoformat(timespec="seconds")
        }
        logger.exception("VIRTUAL_ALLOCATION_SWEEP_FAILED")




async def _supervise_auto_prediction_worker():
    """Keep one cross-instance race inventory worker active."""
    logger.warning("AUTO_PREDICTION_SUPERVISOR_STARTED retry_seconds=30")
    await supervise_worker(
        _run_auto_prediction_worker_guarded, retry_seconds=30, logger=logger
    )


async def _run_auto_prediction_worker_guarded():
    """Acquire a PostgreSQL advisory lock before running the shared race scan."""
    lock_key = 2027010201
    database_url = getattr(provider, "_database_url", "")
    if not database_url:
        logger.critical("AUTO_PREDICTION_WORKER_LOCK_UNAVAILABLE backend=no_database_url")
        raise RuntimeError("Cross-instance auto prediction lock requires PostgreSQL.")
    lock = await asyncio.to_thread(WorkerAdvisoryLock.acquire, database_url, lock_key)
    if lock is None:
        logger.warning("AUTO_PREDICTION_WORKER_LOCK_BUSY key=%s", lock_key)
        return
    owner_task = asyncio.current_task()

    async def monitor_lock():
        while True:
            await asyncio.sleep(15)
            if not await asyncio.to_thread(lock.check):
                logger.critical("AUTO_PREDICTION_WORKER_LOCK_LOST key=%s action=stop_worker", lock_key)
                if owner_task and not owner_task.done():
                    owner_task.cancel()
                return

    monitor_task = asyncio.create_task(monitor_lock())
    logger.warning(
        "AUTO_PREDICTION_WORKER_LOCK_ACQUIRED key=%s backend=%s",
        lock_key, getattr(provider, "_db_backend", "unknown"),
    )
    try:
        await _auto_prediction_worker()
    finally:
        monitor_task.cancel()
        try:
            await monitor_task
        except asyncio.CancelledError:
            pass
        await asyncio.to_thread(lock.close)
        logger.warning("AUTO_PREDICTION_WORKER_LOCK_RELEASED key=%s", lock_key)


async def _auto_prediction_worker():
    """Capture each race before its ticket deadline, then import the day's results."""
    global _auto_prediction_last_import_date
    logger.warning("AUTO_PREDICTION_WORKER_STARTED")
    while True:
        try:
            logger.warning("AUTO_PREDICTION_SCAN_INITIALIZING")
            now = datetime.now(_AUTO_TZ)
            date_key = now.strftime("%Y%m%d")
            logger.warning("AUTO_PREDICTION_SCAN_STARTED date=%s", date_key)
        except Exception as exc:
            logger.exception("AUTO_PREDICTION_SCAN_INITIALIZATION_FAILED")
            auto_prediction_status.update({
                "running": False,
                "last_error": f"{type(exc).__name__}: {str(exc)[:200]}",
                "last_error_at": datetime.now().isoformat(timespec="seconds"),
            })
            raise
        auto_prediction_status.update({
            "running": True, "date": date_key, "last_scan_at": now.isoformat(timespec="seconds"),
            "venues_checked": 0, "venues_total": 0, "closed_venues_included": 0,
            "race_items_seen": 0, "result_races_skipped": 0, "completed_races_seen": 0,
            "past_deadline_skipped": 0, "past_deadline_races_recorded": 0,
            "future_races": 0, "scheduled_races_found": 0, "missing_deadline_races": 0,
            "races_checked": 0, "predictions_saved": 0, "already_saved": 0,
            "waiting_preview": 0, "unknown_schedule": 0, "race_samples": [], "venue_progress": [],
            "results_fetched": 0, "result_reevaluated_saved": 0, "last_result_check_at": None,
            "result_check_diagnostics": {}, "errors": [], "venue_inventory": [],
        })

        # Official payouts are always checked first. BOATERS then fills any
        # still-missing/incomplete result, including official 403 or unpublished rows.
        official_result_refresh = {"fetched": 0, "evaluated": 0, "diagnostics": {"available": False}}
        try:
            official_refresher = getattr(provider, "refresh_official_payout_results", None)
            if callable(official_refresher):
                official_result_refresh = await official_refresher(limit=100, race_date=date_key)
        except Exception as exc:
            official_result_refresh["errors"] = [type(exc).__name__]
            official_result_refresh["diagnostics"] = {
                "available": False, "reason": "official_refresh_exception"
            }
            logger.exception("OFFICIAL_PAYOUT_REFRESH_FAILED date=%s", date_key)

        boaters_result_refresh = {"fetched": 0, "evaluated": 0,
                                  "diagnostics": {"available": False, "reason": "not_run"}}
        try:
            boaters_result_refresh = await _refresh_boaters_results_if_supported(
                limit=100, race_date=date_key
            )
        except Exception as exc:
            boaters_result_refresh["errors"] = [type(exc).__name__]
            boaters_result_refresh["diagnostics"] = {
                "available": False, "reason": "boaters_refresh_exception"
            }
            logger.exception("BOATERS_RESULT_FALLBACK_FAILED date=%s", date_key)

        official_saved = int(official_result_refresh.get("fetched") or 0)
        boaters_saved = int(boaters_result_refresh.get("fetched") or 0)
        auto_prediction_status["results_fetched"] = official_saved + boaters_saved
        auto_prediction_status["result_reevaluated_saved"] = (
            int(official_result_refresh.get("evaluated") or 0)
            + int(boaters_result_refresh.get("evaluated") or 0)
        )
        auto_prediction_status["result_check_diagnostics"] = {
            "official": official_result_refresh.get("diagnostics") or {},
            "boaters_fallback": boaters_result_refresh.get("diagnostics") or {},
        }
        auto_prediction_status["last_result_check_at"] = datetime.now(_AUTO_TZ).isoformat(timespec="seconds")
        auto_prediction_status["result_source"] = "BOATRACE_OFFICIAL_THEN_BOATERS"
        logger.warning(
            "RESULT_REFRESH_CHAIN_FINISHED date=%s official_saved=%s boaters_saved=%s "
            "official_available=%s boaters_available=%s",
            date_key, official_saved, boaters_saved,
            bool((official_result_refresh.get("diagnostics") or {}).get("available")),
            bool((boaters_result_refresh.get("diagnostics") or {}).get("available")),
        )
        try:
            logger.warning("AUTO_PREDICTION_VENUE_FETCH_BEGIN date=%s", date_key)
            venue_fetch_started = datetime.now(_AUTO_TZ)
            venue_data = await provider.get_today_venues(date_key)
            venues = venue_data.get("venues") or {}
            logger.warning(
                "AUTO_PREDICTION_VENUE_FETCH_DONE date=%s venues=%s elapsed_seconds=%.1f",
                date_key, len(venues), (datetime.now(_AUTO_TZ) - venue_fetch_started).total_seconds()
            )
            present_venue_codes = {
                int(code) for code in venues if str(code).isdigit() and int(code) in range(1, 25)
            }
            auto_prediction_status["venue_inventory"] = [
                {"venue": venue_no, "name": BOAT_RACE_VENUE_NAMES.get(venue_no, f"場{venue_no}"),
                 "status": (
                     str((venues.get(str(venue_no)) or {}).get("status") or "状態不明")
                     if venue_no in present_venue_codes
                     else "公式データ未掲載・開催有無未確認"
                 ),
                 "race_count": int((venues.get(str(venue_no)) or {}).get("race_count") or 0),
                 "result_count": int((venues.get(str(venue_no)) or {}).get("result_count") or 0),
                 "current_race": (venues.get(str(venue_no)) or {}).get("current_race"),
                 "current_deadline": (venues.get(str(venue_no)) or {}).get("current_deadline")}
                for venue_no in range(1, 25)
            ]
            auto_prediction_status["venues_missing_from_feed"] = 24 - len(present_venue_codes)
            if auto_prediction_status["venues_missing_from_feed"]:
                logger.warning(
                    "AUTO_PREDICTION_VENUES_MISSING_FROM_FEED date=%s missing=%s codes=%s",
                    date_key, auto_prediction_status["venues_missing_from_feed"],
                    ",".join(str(n) for n in range(1, 25) if n not in present_venue_codes),
                )
            auto_prediction_status["venues_total"] = sum(
                1 for code in venues if str(code).isdigit() and int(code) in range(1, 25)
            )
            for venue_code, venue_info in venues.items():
                try:
                    venue_no = int(venue_code)
                    if venue_no not in range(1, 25):
                        continue
                    # Include ended venues too: their race inventory and results
                    # remain part of the all-races audit, even though no pre-race
                    # prediction can be created after the deadline.
                    if str((venue_info or {}).get("status")) == "終了":
                        auto_prediction_status["closed_venues_included"] += 1
                    logger.warning("AUTO_PREDICTION_VENUE_RACES_BEGIN date=%s venue=%s", date_key, venue_no)
                    venue_races_started = time.monotonic()
                    race_list = await provider.get_venue_races(str(venue_no), date_key)
                    races_for_venue = race_list.get("races") or []
                    auto_prediction_status["venues_checked"] += 1
                    logger.warning(
                        "AUTO_PREDICTION_VENUE_RACES_DONE date=%s venue=%s races=%s elapsed_seconds=%.1f",
                        date_key, venue_no, len(races_for_venue), time.monotonic() - venue_races_started
                    )
                    venue_progress = {
                        "venue": venue_no,
                        "name": str((venue_info or {}).get("name") or (venue_info or {}).get("venue_name") or f"場{venue_no}"),
                        "races": 0, "preview_ready": 0, "saved": 0, "already_saved": 0,
                        "waiting_preview": 0, "result_skipped": 0, "past_deadline": 0,
                        "unknown_schedule": 0,
                    }
                    for race_item in races_for_venue:
                        venue_progress["races"] += 1
                        auto_prediction_status["race_items_seen"] += 1
                        race_no = int(race_item.get("race_no") or 0)
                        if race_no not in range(1, 13):
                            continue
                        deadline = _parse_race_deadline(race_item.get("closed_at"), now.date())
                        # Cache upcoming race deadlines; the dedicated BOATERS worker
                        # checks publication availability every 30 seconds in real time.
                        target_key = f"{date_key}:{venue_no}:{race_no}"
                        if deadline is not None and not race_item.get("has_result"):
                            _boaters_ai_realtime_targets[target_key] = {
                                "date": date_key, "venue": venue_no,
                                "race_no": race_no, "deadline": deadline,
                            }
                        else:
                            _boaters_ai_realtime_targets.pop(target_key, None)
                        if deadline is None:
                            auto_prediction_status["unknown_schedule"] += 1
                            auto_prediction_status["missing_deadline_races"] += 1
                            venue_progress["unknown_schedule"] += 1
                            reason = "締切時刻不明"
                        elif deadline <= now:
                            auto_prediction_status["past_deadline_skipped"] += 1
                            auto_prediction_status["past_deadline_races_recorded"] += 1
                            venue_progress["past_deadline"] += 1
                            reason = "締切経過"
                        else:
                            auto_prediction_status["future_races"] += 1
                            reason = "締切前"
                        if race_item.get("has_result"):
                            auto_prediction_status["result_races_skipped"] += 1
                            auto_prediction_status["completed_races_seen"] += 1
                            venue_progress["result_skipped"] += 1
                            reason = "結果取得済み"
                        if len(auto_prediction_status["race_samples"]) < 288:
                            auto_prediction_status["race_samples"].append({
                                "venue": venue_no, "race_no": race_no,
                                "closed_at": race_item.get("closed_at"),
                                "has_preview": bool(race_item.get("has_preview")),
                                "has_result": bool(race_item.get("has_result")),
                                "classification": reason,
                            })
                        # Completed/past-deadline races may have valid archives saved
                        # earlier. Record their verified existence without generating,
                        # changing, or backdating any prediction.
                        if race_item.get("has_result") or (deadline is not None and deadline <= now):
                            verified_models = await asyncio.to_thread(
                                _backfill_model_prediction_status_from_archives,
                                date_key, venue_no, race_no,
                            )
                            if verified_models:
                                logger.info(
                                    "MODEL_ARCHIVE_STATUS_BACKFILLED date=%s venue=%s race=%s models=%s",
                                    date_key, venue_no, race_no, ",".join(verified_models),
                                )
                        # Completed, past-deadline, and unknown-deadline races are
                        # retained in the all-races audit, but never backfilled as
                        # pre-race predictions (prevents look-ahead leakage).
                        if race_item.get("has_result"):
                            backfill_state = await asyncio.to_thread(
                                _backfill_virtual_allocation_from_saved_prediction, date_key, venue_no, race_no
                            )
                            counters = auto_prediction_status.setdefault("virtual_allocation_backfill", {})
                            counters[backfill_state] = counters.get(backfill_state, 0) + 1
                            continue
                        if deadline is None or deadline <= now:
                            continue
                        auto_prediction_status["scheduled_races_found"] += 1
                        # Do not gate on the race-list has_preview flag: it only reflects
                        # the structured feed and can be false while BOATERS fallback data
                        # is already available. Ask get_race_bundle, which merges both sources,
                        # and make the final save decision from bundle.preview.available.
                        auto_prediction_status["races_checked"] += 1
                        already_saved_prediction = await asyncio.to_thread(
                            provider.has_saved_prediction, date_key, str(venue_no), race_no
                        )
                        official_scratches = await asyncio.to_thread(
                            _official_scratched_boats, date_key, venue_no, race_no
                        )
                        if official_scratches is None:
                            logger.warning(
                                "AUTO_PREDICTION_SKIPPED_SCRATCH_STATUS_UNKNOWN date=%s venue=%s race=%s",
                                date_key, venue_no, race_no
                            )
                            continue
                        if official_scratches:
                            logger.warning(
                                "AUTO_PREDICTION_SKIPPED_OFFICIAL_SCRATCH date=%s venue=%s race=%s boats=%s",
                                date_key, venue_no, race_no, official_scratches
                            )
                            continue
                        if already_saved_prediction:
                            # Existing unified predictions must not suppress independent model
                            # snapshots. Verify each archive before treating it as complete, and
                            # backfill the status ledger for valid pre-existing model rows.
                            try:
                                def _read_existing_model_keys():
                                    with provider._db_connect() as model_db:
                                        return model_db.execute(
                                            "SELECT model_key FROM model_race_predictions "
                                            "WHERE race_date=? AND venue_code=? AND race_no=?",
                                            (date_key, str(int(venue_no)), int(race_no)),
                                        ).fetchall()
                                existing_model_rows = await asyncio.to_thread(_read_existing_model_keys)
                                raw_existing_model_keys = {str(row[0]) for row in existing_model_rows}
                                required_model_keys = ("legacy_ai", "rideside", "new_ai_v2", "krestiva_character")
                                existing_model_keys = set()
                                for model_key in required_model_keys:
                                    if model_key not in raw_existing_model_keys:
                                        continue
                                    archive_complete = await asyncio.to_thread(
                                        _saved_model_prediction_has_tickets,
                                        date_key, venue_no, race_no, model_key,
                                    )
                                    if archive_complete:
                                        existing_model_keys.add(model_key)
                                        await asyncio.to_thread(
                                            _record_model_prediction_save_status,
                                            date_key, venue_no, race_no, model_key, "saved",
                                            "既存アーカイブの6艇順位・有効買い目を確認",
                                            {"archive_verified": True, "source": "auto_prediction_existing_archive"},
                                        )
                                if set(required_model_keys).issubset(existing_model_keys):
                                    auto_prediction_status["already_saved"] += 1
                                    venue_progress["already_saved"] += 1
                                    continue
                            except Exception as model_db_error:
                                auto_prediction_status["errors"].append(
                                    f"場{venue_no} {race_no}R：独立モデル保存状態の確認失敗 "
                                    f"{type(model_db_error).__name__}"
                                )
                                continue
                        else:
                            existing_model_keys = set()
                        try:
                            logger.warning("AUTO_PREDICTION_BUNDLE_BEGIN date=%s venue=%s race=%s", date_key, venue_no, race_no)
                            bundle_started = time.monotonic()
                            bundle = await provider.get_race_bundle(str(venue_no), race_no, race_date=date_key)
                            logger.warning(
                                "AUTO_PREDICTION_BUNDLE_DONE date=%s venue=%s race=%s elapsed_seconds=%.1f preview=%s",
                                date_key, venue_no, race_no, time.monotonic() - bundle_started,
                                bool((bundle.get("preview") or {}).get("available")) if isinstance(bundle, dict) else False
                            )
                            raw_race = bundle.get("race") if isinstance(bundle, dict) else None
                            if not isinstance(raw_race, dict):
                                for model_key in ("legacy_ai", "rideside", "new_ai_v2", "krestiva_character"):
                                    if model_key not in existing_model_keys:
                                        await asyncio.to_thread(_record_model_prediction_save_status, date_key, venue_no, race_no, model_key, "waiting_preview", "出走表・展示データ未取得")
                                auto_prediction_status["waiting_preview"] += 1
                                venue_progress["waiting_preview"] += 1
                                continue
                            raw_race["race_date"] = date_key
                            race = Race.model_validate(raw_race)
                            preview = bundle.get("preview") or {}
                            # Save an entry-sheet-only forecast separately while live
                            # exhibition/ST evidence is incomplete. It is never included
                            # in final prediction evaluation or virtual-ticket settlement.
                            provisional_status = preview_evidence_status(race.boats)
                            if not provisional_status["complete"]:
                                entry_sheet_boats = [
                                    boat.model_copy(update={
                                        "exhibition_time": None,
                                        "start_timing": None,
                                        "course_number": None,
                                    })
                                    for boat in race.boats
                                ]
                                provisional_ranking = rank_boats(entry_sheet_boats)
                                provisional_heads = [int(row["boat"]) for row in provisional_ranking[:2]]
                                provisional_saved = await asyncio.to_thread(
                                    provider.save_provisional_race_prediction,
                                    date_key, str(venue_no), race_no,
                                    provisional_heads, provisional_ranking,
                                    candidate_tickets(provisional_heads),
                                )
                                if provisional_saved:
                                    logger.info(
                                        "AUTO_PROVISIONAL_PREDICTION_SAVED date=%s venue=%s race=%s",
                                        date_key, venue_no, race_no
                                    )
                                else:
                                    logger.warning(
                                        "AUTO_PROVISIONAL_PREDICTION_SAVE_FAILED date=%s venue=%s race=%s",
                                        date_key, venue_no, race_no
                                    )
                            if not preview.get("available"):
                                for model_key in ("legacy_ai", "rideside", "new_ai_v2", "krestiva_character"):
                                    if model_key not in existing_model_keys:
                                        await asyncio.to_thread(_record_model_prediction_save_status, date_key, venue_no, race_no, model_key, "waiting_preview", "展示・直前情報の公開待ち")
                                auto_prediction_status["waiting_preview"] += 1
                                venue_progress["waiting_preview"] += 1
                                continue
                            # Do not save a final automatic snapshot from a partially published preview.
                            preview_status = preview_evidence_status(race.boats)
                            if not preview_status["complete"]:
                                reason = (
                                    f"展示・ST待ち（展示{preview_status['exhibition_count']}/6・"
                                    f"ST{preview_status['st_count']}/6）"
                                )
                                details = {
                                    "exhibition_boats": preview_status["exhibition_count"],
                                    "st_boats": preview_status["st_count"],
                                    "required_boats": 6,
                                    "missing_exhibition_boats": preview_status["missing_exhibition_boats"],
                                    "missing_st_boats": preview_status["missing_st_boats"],
                                }
                                for model_key in ("legacy_ai", "rideside", "new_ai_v2", "krestiva_character"):
                                    if model_key not in existing_model_keys:
                                        await asyncio.to_thread(
                                            _record_model_prediction_save_status,
                                            date_key, venue_no, race_no, model_key,
                                            "waiting_preview", reason, details
                                        )
                                auto_prediction_status["waiting_preview"] += 1
                                venue_progress["waiting_preview"] += 1
                                logger.info("AUTO_PREDICTION_WAITING_COMPLETE_PREVIEW date=%s venue=%s race=%s details=%s",
                                            date_key, venue_no, race_no, json.dumps(details, ensure_ascii=False))
                                continue
                            # The live bundle warms official profiles in the background for speed.
                            # The all-race worker waits for those official course metrics before
                            # deciding whether the independent new-AI model can be saved.
                            await _ensure_official_course_history(race)
                            base_ranking = rank_boats(race.boats)
                            rideside_snapshot, escape_event = await asyncio.to_thread(_boaters_escape_snapshot_for_race, race)
                            ranking, _ = _apply_boaters_escape_adjustment(base_ranking, escape_event)
                            rideside_ranking = rank_rideside_boats(race.boats, (rideside_snapshot or {}).get("events") or [])
                            has_signal = bool(ranking) and ranking[0]["score"] != ranking[-1]["score"]
                            if len(base_ranking) == 6 and len(rideside_ranking) == 6:
                                # Save legacy and RIDE SIDE as separately computed ranking models.
                                legacy_heads = [int(row["boat"]) for row in base_ranking[:2]]
                                rideside_heads = [int(row["boat"]) for row in rideside_ranking[:2]]
                                legacy_saved = (
                                    True if "legacy_ai" in existing_model_keys else await asyncio.to_thread(
                                        provider.save_model_race_prediction, date_key, str(venue_no), race_no,
                                        "legacy_ai", legacy_heads, base_ranking,
                                        candidate_tickets(legacy_heads), None, "auto_base_ranker",
                                        preserve_existing=True
                                    )
                                )
                                rideside_saved = (
                                    True if "rideside" in existing_model_keys else await asyncio.to_thread(
                                        provider.save_model_race_prediction, date_key, str(venue_no), race_no,
                                        "rideside", rideside_heads, rideside_ranking,
                                        independent_rideside_tickets(rideside_ranking), None, "auto_independent_rideside_v1",
                                        preserve_existing=True
                                    )
                                )
                                for model_key, model_saved in (("legacy_ai", legacy_saved), ("rideside", rideside_saved)):
                                    await asyncio.to_thread(
                                        _record_model_prediction_save_status, date_key, venue_no, race_no,
                                        model_key, "saved" if model_saved else "save_failed",
                                        "独立予想を保存済み" if model_saved else "DB保存処理がFalseを返しました"
                                    )
                                course_evidence_complete = _course_history_evidence_complete(race)
                                snapshot, _ = await asyncio.to_thread(_boaters_escape_snapshot_for_race, race)
                                # Isolate each independent model: one scorer failure must not
                                # prevent the remaining models from being saved for this race.
                                st_evidence_complete = (
                                    len(race.boats) == 6
                                    and all(
                                        boat.start_timing is not None
                                        and math.isfinite(float(boat.start_timing))
                                        for boat in race.boats
                                    )
                                )
                                new_ai_saved = "new_ai_v2" in existing_model_keys
                                try:
                                    if new_ai_saved:
                                        await asyncio.to_thread(_record_model_prediction_save_status, date_key, venue_no, race_no, "new_ai_v2", "saved", "既存の独立予想を確認")
                                    elif not st_evidence_complete:
                                        st_count = sum(1 for boat in race.boats if boat.start_timing is not None and math.isfinite(float(boat.start_timing)))
                                        await asyncio.to_thread(_record_model_prediction_save_status, date_key, venue_no, race_no, "new_ai_v2", "waiting_st", f"有効STが{st_count}/6艇", {"st_boats": st_count, "required_st_boats": 6})
                                        logger.info("AUTO_NEW_AI_V2_WAITING_ST date=%s venue=%s race=%s available=%s/6", date_key, venue_no, race_no, st_count)
                                    elif not course_evidence_complete:
                                        diagnostic = _course_history_diagnostic(race)
                                        await asyncio.to_thread(_record_model_prediction_save_status, date_key, venue_no, race_no, "new_ai_v2", "waiting_course_history", "公式コース履歴6艇分が未完備", {"diagnostics": diagnostic})
                                        logger.info("AUTO_NEW_AI_V2_WAITING_COURSE_HISTORY date=%s venue=%s race=%s details=%s", date_key, venue_no, race_no, json.dumps(diagnostic, ensure_ascii=False, separators=(",", ":")))
                                    else:
                                        independent_ranking = rank_new_ai_boats(race.boats, (snapshot or {}).get("events") or [])
                                        _attach_course_history_provenance(race, independent_ranking)
                                        if len(independent_ranking) != 6:
                                            await asyncio.to_thread(_record_model_prediction_save_status, date_key, venue_no, race_no, "new_ai_v2", "generation_failed", f"順位生成が6艇未満（{len(independent_ranking)}/6艇）")
                                        else:
                                            new_heads = [int(row["boat"]) for row in independent_ranking[:2]]
                                            new_ai_saved = await asyncio.to_thread(provider.save_model_race_prediction, date_key, str(venue_no), race_no, "new_ai_v2", new_heads, independent_ranking, candidate_tickets(new_heads), None, "auto_independent_new_ai_v2", preserve_existing=True)
                                            await asyncio.to_thread(_record_model_prediction_save_status, date_key, venue_no, race_no, "new_ai_v2", "saved" if new_ai_saved else "save_failed", "独立予想を保存" if new_ai_saved else "DB保存処理がFalseを返しました", {"ranking_count": len(independent_ranking), "heads": new_heads})
                                    if not new_ai_saved and st_evidence_complete and course_evidence_complete:
                                        logger.error("AUTO_MODEL_SAVE_FALSE model=new_ai_v2 date=%s venue=%s race=%s", date_key, venue_no, race_no)
                                except Exception as exc:
                                    await asyncio.to_thread(_record_model_prediction_save_status, date_key, venue_no, race_no, "new_ai_v2", "generation_failed", f"{type(exc).__name__}: {str(exc)[:300]}")
                                    logger.exception("AUTO_MODEL_SCORER_FAILED model=new_ai_v2 date=%s venue=%s race=%s", date_key, venue_no, race_no)
                                character_saved = "krestiva_character" in existing_model_keys
                                try:
                                    if character_saved:
                                        await asyncio.to_thread(_record_model_prediction_save_status, date_key, venue_no, race_no, "krestiva_character", "saved", "既存の独立予想を確認")
                                    else:
                                        character_ranking = rank_krestiva_character_boats(race.boats, (snapshot or {}).get("events") or [])
                                        if len(character_ranking) != 6:
                                            await asyncio.to_thread(_record_model_prediction_save_status, date_key, venue_no, race_no, "krestiva_character", "generation_failed", f"順位生成が6艇未満（{len(character_ranking)}/6艇）")
                                        else:
                                            character_heads = [int(row["boat"]) for row in character_ranking[:2]]
                                            character_saved = await asyncio.to_thread(provider.save_model_race_prediction, date_key, str(venue_no), race_no, "krestiva_character", character_heads, character_ranking, krestiva_character_tickets(character_ranking), None, "auto_krestiva_character_v2", preserve_existing=True)
                                            await asyncio.to_thread(_record_model_prediction_save_status, date_key, venue_no, race_no, "krestiva_character", "saved" if character_saved else "save_failed", "独立予想を保存" if character_saved else "DB保存処理がFalseを返しました", {"ranking_count": len(character_ranking), "heads": character_heads})
                                    if not character_saved:
                                        logger.error("AUTO_MODEL_SAVE_FALSE model=krestiva_character date=%s venue=%s race=%s", date_key, venue_no, race_no)
                                except Exception as exc:
                                    await asyncio.to_thread(_record_model_prediction_save_status, date_key, venue_no, race_no, "krestiva_character", "generation_failed", f"{type(exc).__name__}: {str(exc)[:300]}")
                                    logger.exception("AUTO_MODEL_SCORER_FAILED model=krestiva_character date=%s venue=%s race=%s", date_key, venue_no, race_no)
                                logger.info(
                                    "AUTO_MODEL_PREDICTIONS_SAVED date=%s venue=%s race=%s legacy=%s rideside=%s new_ai=%s character=%s course_evidence=%s existing_unified=%s",
                                    date_key, venue_no, race_no, legacy_saved, rideside_saved,
                                    new_ai_saved, character_saved, course_evidence_complete, already_saved_prediction
                                )
                            # Do not overwrite the original unified prediction or duplicate
                            # its virtual allocation when only backfilling independent model rows.
                            if already_saved_prediction:
                                await asyncio.sleep(1.5)
                                continue
                            scenarios = estimate_race_scenarios(race.boats, ranking) if has_signal else None
                            heads = [row["boat"] for row in ranking[:2]] if has_signal else []
                            saved = await asyncio.to_thread(
                                provider.save_race_prediction,
                                race, ranking, scenarios, heads=heads,
                                feature_evidence=_build_feature_evidence(race, ranking),
                                prediction_source="auto",
                            )
                            if saved:
                                # Persist a fixed 5,000 JPY virtual allocation for every
                                # automatically predicted race using the RIDE SIDE candidates.
                                # This is an audit simulation only; it never places a bet.
                                # Match the app's normal unified ranking: selected-head RIDE SIDE
                                # candidates plus the independent 1-head set, ranked with the same
                                # 40/30/30 boat-score blend and optional inside-escape bonus.
                                score_by_boat = {int(row["boat"]): float(row["score"]) for row in ranking}
                                exhibition_order = sorted(
                                    [boat for boat in race.boats if boat.exhibition_time is not None],
                                    key=lambda boat: float(boat.exhibition_time),
                                )
                                start_order = sorted(
                                    [boat for boat in race.boats if boat.start_timing is not None and float(boat.start_timing) >= 0],
                                    key=lambda boat: float(boat.start_timing),
                                )
                                escape_bonus_eligible = bool(
                                    escape_event
                                    and any(int(row["boat"]) == 1 for row in ranking[:2])
                                    and len(exhibition_order) >= 3
                                    and any(int(boat.boat) == 1 for boat in exhibition_order[:3])
                                    and len(start_order) >= 3
                                    and any(int(boat.boat) == 1 for boat in start_order[:3])
                                    and escape_event.get("probability") is not None
                                    and escape_event.get("venue_average") is not None
                                    and float(escape_event["probability"]) >= float(escape_event["venue_average"])
                                )
                                regular_candidates = set(candidate_tickets(heads)) if heads else set()
                                inside_candidates = set(candidate_tickets([1]))
                                unified_candidates = regular_candidates | inside_candidates
                                ranked_allocation = []
                                for ticket in unified_candidates:
                                    head, second, third = (int(part) for part in ticket.split("-"))
                                    score = (0.40 * score_by_boat.get(head, 0.0)
                                             + 0.30 * score_by_boat.get(second, 0.0)
                                             + 0.30 * score_by_boat.get(third, 0.0))
                                    if head == 1 and escape_bonus_eligible:
                                        score *= 1.05
                                    ranked_allocation.append((ticket, score))
                                ranked_allocation.sort(key=lambda item: (-item[1], item[0]))
                                allocation_tickets = [ticket for ticket, _ in ranked_allocation[:18]]
                                if len(allocation_tickets) == 18:
                                    base_units, remainder_units = divmod(50, 18)
                                    allocation_memo = {
                                        "date": date_key, "venue": venue_no, "race": race_no,
                                        "combinedOdds": None,
                                        "tickets": [
                                            {"ticket": ticket,
                                             "amount": (base_units + (1 if index < remainder_units else 0)) * 100,
                                             "odds": None, "source": "auto-unified-18-fixed-5000"}
                                            for index, ticket in enumerate(allocation_tickets)
                                        ],
                                    }
                                    save_fund_memo = getattr(provider, "save_fund_memo", None)
                                    if not callable(save_fund_memo):
                                        memo_saved = False
                                        auto_prediction_status["allocation_skipped"] = auto_prediction_status.get("allocation_skipped", 0) + 1
                                        auto_prediction_status["allocation_skip_reason"] = "fund_memo_api_unavailable"
                                    else:
                                        memo_saved = await asyncio.to_thread(save_fund_memo, allocation_memo)
                                    if callable(save_fund_memo) and not memo_saved:
                                        auto_prediction_status["errors"].append(
                                            f"場{venue_no} {race_no}R：18点・5,000円仮想配分の保存に失敗"
                                        )
                                    else:
                                        auto_prediction_status["allocations_saved"] = auto_prediction_status.get("allocations_saved", 0) + 1
                                else:
                                    auto_prediction_status["allocation_skipped"] = auto_prediction_status.get("allocation_skipped", 0) + 1
                                scenario_saved = await asyncio.to_thread(
                                    provider.save_scenario_predictions, race, scenarios, ranking,
                                    prediction_source="auto", race_date=date_key,
                                )
                                if not scenario_saved:
                                    auto_prediction_status["errors"].append(
                                        f"場{venue_no} {race_no}R：展開別予想の保存に失敗"
                                    )
                                auto_prediction_status["predictions_saved"] += 1
                                venue_progress["saved"] += 1
                            else:
                                auto_prediction_status["errors"].append(
                                    f"場{venue_no} {race_no}R：予想のDB保存に失敗"
                                )
                            # Keep upstream requests sequential and gentle.
                            await asyncio.sleep(1.5)
                        except Exception as exc:
                            auto_prediction_status["errors"].append(
                                f"場{venue_no} {race_no}R：{type(exc).__name__}: {str(exc)[:140]}"
                            )
                    auto_prediction_status["venue_progress"].append(venue_progress)
                except Exception as exc:
                    logger.exception("AUTO_PREDICTION_VENUE_FAILED date=%s venue=%s", date_key, venue_code)
                    auto_prediction_status["errors"].append(
                        f"場{venue_code}：{type(exc).__name__}: {str(exc)[:140]}"
                    )

            # Reconcile any result payloads already saved before requesting more BOATERS pages.
            # This repairs evaluations left pending after a restart or a transient DB/API failure.
            try:
                reconciliation = await asyncio.to_thread(
                    provider.reconcile_saved_evaluations, date_key, 300
                )
                auto_prediction_status["saved_result_reconciliation"] = reconciliation
            except Exception as exc:
                auto_prediction_status["saved_result_reconciliation"] = {
                    "error": f"{type(exc).__name__}: {str(exc)[:180]}"
                }
                logger.warning(
                    "AUTO_SAVED_RESULT_RECONCILIATION_FAILED date=%s error=%s",
                    date_key, str(exc)[:240]
                )

            # Once after the last evening races, import published results across all venues,
            # then use BOATERS as a secondary source for remaining predicted races.
            if now.hour == 23 and now.minute >= 50 and _auto_prediction_last_import_date != date_key:
                try:
                    await _run_finished_results_import(date_key)
                    final_status = provider._finished_results_import_status
                    final_result = final_status.get("result") or {}
                    auto_prediction_status["daily_import"] = (
                        "全国24場の結果取得・照合完了"
                        if not final_status.get("error") else "エラー：" + str(final_status.get("error"))[:180]
                    )
                    auto_prediction_status["daily_result_fetched"] = int(
                        (final_result.get("saved_races") or 0) + (final_result.get("boaters_fetched") or 0)
                    )
                    auto_prediction_status["daily_result_evaluated"] = int(final_result.get("evaluated_predictions") or 0)
                    _auto_prediction_last_import_date = date_key
                except Exception as exc:
                    auto_prediction_status["daily_import"] = "エラー：" + str(exc)[:180]
                    auto_prediction_status["errors"].append(
                        "全国確定結果の最終取得：" + type(exc).__name__ + ": " + str(exc)[:140]
                    )
        except Exception as exc:
            auto_prediction_status["errors"].append(
                "全体スキャン：" + type(exc).__name__ + ": " + str(exc)[:180]
            )
            logger.exception("AUTO_PREDICTION_SCAN_FAILED date=%s", date_key)
        # Preserve the last useful scan while the next 3-minute cycle initializes.
        # A transient empty in-progress list must not make every venue look unscanned.
        completed_progress = list(auto_prediction_status.get("venue_progress") or [])
        if completed_progress:
            auto_prediction_status["last_completed_venue_progress"] = completed_progress
            auto_prediction_status["last_completed_venues_checked"] = int(auto_prediction_status.get("venues_checked") or 0)
            auto_prediction_status["last_completed_scan_at"] = auto_prediction_status.get("last_scan_at")
        logger.warning(
            "AUTO_PREDICTION_SCAN_FINISHED date=%s venues=%s/%s races_seen=%s races_checked=%s saved=%s waiting_preview=%s already_saved=%s results_fetched=%s errors=%s",
            date_key, auto_prediction_status.get("venues_checked"), auto_prediction_status.get("venues_total"),
            auto_prediction_status.get("race_items_seen"), auto_prediction_status.get("races_checked"),
            auto_prediction_status.get("predictions_saved"), auto_prediction_status.get("waiting_preview"),
            auto_prediction_status.get("already_saved"), auto_prediction_status.get("results_fetched"),
            len(auto_prediction_status.get("errors") or []),
        )
        await asyncio.sleep(180)


async def _resume_official_k_import_in_background(resume_existing_only: bool = False):
    """Resume a persisted K import; optionally avoid creating routine repair jobs."""
    global _official_k_import_resume_task
    logger.warning("OFFICIAL_K_STARTUP_CHECK_BEGIN resume_existing_only=%s", resume_existing_only)
    try:
        try:
            import_job = await asyncio.wait_for(
                asyncio.to_thread(provider.get_official_k_import_job),
                timeout=20.0,
            )
        except asyncio.TimeoutError:
            logger.exception("OFFICIAL_K_STARTUP_DB_CHECK_TIMEOUT seconds=20")
            return
        logger.warning(
            "OFFICIAL_K_STARTUP_CHECK_DONE db_available=%s job_found=%s job_state=%s",
            getattr(provider, "_db_available", None),
            bool(import_job),
            (import_job or {}).get("state"),
        )
        if resume_existing_only and not (import_job and import_job.get("state") in ("queued", "running")):
            logger.info("OFFICIAL_K_RESUME_EXISTING_SKIPPED reason=no_queued_or_running_job")
            return
        if _official_k_import_resume_task is None or _official_k_import_resume_task.done():
            if import_job and import_job.get("state") in ("queued", "running"):
                days = import_job["days"]
                end_date = import_job["end_date"]
                retry_missing = import_job.get("retry_missing", False)
                logger.warning(
                    "OFFICIAL_K_IMPORT_RESUME_SCHEDULED days=%s end_date=%s",
                    days, end_date
                )
                _official_k_import_resume_task = asyncio.create_task(
                    provider.import_official_k_history(days, end_date, retry_missing)
                )
            else:
                repair_end = (datetime.now(_AUTO_TZ).date() - timedelta(days=1)).strftime("%Y%m%d")
                # A successful recent repair already checked the same trailing
                # seven-day window. Avoid repeating archive requests on every
                # short-lived web-process restart; retry at most every 6 hours.
                recent_success = False
                if import_job and import_job.get("state") == "completed" and import_job.get("end_date") == repair_end:
                    try:
                        updated_at = datetime.fromisoformat(str(import_job.get("updated_at") or ""))
                        if updated_at.tzinfo is None:
                            updated_at = updated_at.replace(tzinfo=_AUTO_TZ)
                        age_seconds = (datetime.now(_AUTO_TZ) - updated_at).total_seconds()
                        recent_success = 0 <= age_seconds < 6 * 60 * 60
                    except (TypeError, ValueError):
                        recent_success = False
                if recent_success:
                    logger.info(
                        "OFFICIAL_K_RECENT_REPAIR_SKIPPED reason=recent_completed_window end_date=%s cooldown_hours=6",
                        repair_end,
                    )
                else:
                    logger.warning("OFFICIAL_K_RECENT_REPAIR_SCHEDULED days=7 end_date=%s", repair_end)
                    _official_k_import_resume_task = asyncio.create_task(
                        provider.import_official_k_history(7, repair_end, True)
                    )
            def _log_official_k_task_result(task):
                if task.cancelled():
                    logger.warning("OFFICIAL_K_BACKGROUND_TASK_CANCELLED")
                    return
                error = task.exception()
                if error:
                    logger.exception(
                        "OFFICIAL_K_BACKGROUND_TASK_FAILED error=%s",
                        type(error).__name__,
                        exc_info=(type(error), error, error.__traceback__),
                    )
                else:
                    logger.warning("OFFICIAL_K_BACKGROUND_TASK_FINISHED")
            if _official_k_import_resume_task is not None:
                _official_k_import_resume_task.add_done_callback(_log_official_k_task_result)
            else:
                logger.info(
                    "OFFICIAL_K_BACKGROUND_TASK_NOT_NEEDED reason=recent_completed_window"
                )
        else:
            logger.warning("OFFICIAL_K_BACKGROUND_TASK_ALREADY_RUNNING")
    except Exception as exc:
        logger.exception("OFFICIAL_K_IMPORT_RESUME_CHECK_FAILED error=%s", type(exc).__name__)

@app.on_event("startup")
async def start_auto_prediction_worker():
    global _auto_prediction_task, _model_nightly_audit_task
    global _boaters_ai_realtime_task, _runtime_monitor_task, _NEW_AI_WAITING_TASK
    # Keep health/diagnostics available even when staging race-data ingestion is paused.
    if _runtime_monitor_task is None or _runtime_monitor_task.done():
        _runtime_monitor_task = asyncio.create_task(_runtime_event_loop_monitor())
    if _NEW_AI_WAITING_WORKER_ENABLED and (_NEW_AI_WAITING_TASK is None or _NEW_AI_WAITING_TASK.done()):
        _NEW_AI_WAITING_STATUS = {
            "running": False, "state": "starting",
            "date": datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d"),
            "checked": 0, "saved": 0, "waiting_preview": 0, "waiting_history": 0,
            "last_check": None
        }
        _NEW_AI_WAITING_TASK = asyncio.create_task(_supervise_new_ai_waiting_worker())
        def _log_waiting_worker_exit(task):
            if _NEW_AI_WAITING_STATUS.get("state") == "already_running":
                return
            if task.cancelled():
                logger.warning("NEW_AI_WAITING_WORKER_CANCELLED")
                _NEW_AI_WAITING_STATUS.update({"running": False, "state": "cancelled"})
                return
            error = task.exception()
            if error:
                logger.error("NEW_AI_WAITING_WORKER_TASK_EXIT error=%s", type(error).__name__, exc_info=error)
                _NEW_AI_WAITING_STATUS.update({"running": False, "state": "task_error", "error": type(error).__name__})
            else:
                logger.warning("NEW_AI_WAITING_WORKER_TASK_EXIT unexpected=true")
                _NEW_AI_WAITING_STATUS.update({"running": False, "state": "stopped"})
        _NEW_AI_WAITING_TASK.add_done_callback(_log_waiting_worker_exit)
        logger.warning("NEW_AI_WAITING_WORKER_TASK_CREATED isolated=true")
    # Nightly comparison is an independent audit task; it must run even when
    # race-data ingestion workers are intentionally paused on staging.
    if _model_nightly_audit_task is None or _model_nightly_audit_task.done():
        _model_nightly_audit_task = asyncio.create_task(_model_nightly_audit_worker())
        logger.warning("MODEL_NIGHTLY_AUDIT_WORKER_TASK_CREATED isolated=true")
    # BOATERS supplemental capture has its own schedule cache and must not
    # depend on the primary race-data worker switch.
    global _boaters_ai_schedule_task
    if _boaters_ai_schedule_task is None or _boaters_ai_schedule_task.done():
        _boaters_ai_schedule_task = asyncio.create_task(_boaters_ai_schedule_worker())
    if _boaters_ai_realtime_task is None or _boaters_ai_realtime_task.done():
        _boaters_ai_realtime_task = asyncio.create_task(_boaters_ai_realtime_worker())
    if not _RACE_DATA_WORKERS_ENABLED:
        logger.warning("RACE_DATA_WORKERS_PAUSED env=KRESTIVA_ENABLE_RACE_DATA_WORKERS; BOATERS_SUPPLEMENTAL_WORKERS_ISOLATED=true")
        # Resume only an already-persisted K import. Do not schedule the routine
        # seven-day repair while the general race-data workers are paused.
        await _resume_official_k_import_in_background(resume_existing_only=True)
        if _AUTO_PREDICTION_SCAN_ENABLED:
            task_present = _auto_prediction_task is not None
            task_done = bool(task_present and _auto_prediction_task.done())
            logger.warning("AUTO_PREDICTION_ISOLATED_SCAN_STARTUP enabled=true task_present=%s task_done=%s", task_present, task_done)
            if not task_present or task_done:
                _auto_prediction_task = asyncio.create_task(_supervise_auto_prediction_worker())
                logger.warning("AUTO_PREDICTION_ISOLATED_SCAN_TASK_CREATED k_import_repair=false")
        else:
            logger.warning("AUTO_PREDICTION_ISOLATED_SCAN_PAUSED env=KRESTIVA_ENABLE_AUTO_PREDICTION_SCAN")
        return
    # Await only the bounded DB state check; the archive import itself remains a background task.
    await _resume_official_k_import_in_background()
    logger.warning("VIRTUAL_ALLOCATION_SWEEP_SCHEDULED")
    asyncio.create_task(_backfill_saved_prediction_allocations_once())
    task_present = _auto_prediction_task is not None
    task_done = bool(task_present and _auto_prediction_task.done())
    logger.warning(
        "AUTO_PREDICTION_STARTUP_CHECK task_present=%s task_done=%s",
        task_present, task_done
    )
    if not task_present or task_done:
        _auto_prediction_task = asyncio.create_task(_supervise_auto_prediction_worker())
        logger.warning("AUTO_PREDICTION_WORKER_TASK_CREATED")
    else:
        logger.warning("AUTO_PREDICTION_WORKER_ALREADY_EXISTS")
    # New AI waiting worker is started only through the feature-flagged supervisor above.
    # Do not create an unguarded second worker here.


@app.on_event("shutdown")
async def stop_auto_prediction_worker():
    global _auto_prediction_task, _boaters_ai_realtime_task, _boaters_ai_schedule_task, _runtime_monitor_task, _model_nightly_audit_task
    for task in (_auto_prediction_task, _boaters_ai_realtime_task, _boaters_ai_schedule_task, _runtime_monitor_task, _model_nightly_audit_task):
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
    _auto_prediction_task = None
    _boaters_ai_realtime_task = None
    _boaters_ai_schedule_task = None
    global _NEW_AI_WAITING_TASK
    if _NEW_AI_WAITING_TASK and not _NEW_AI_WAITING_TASK.done():
        _NEW_AI_WAITING_TASK.cancel()
        try:
            await _NEW_AI_WAITING_TASK
        except asyncio.CancelledError:
            pass
    _NEW_AI_WAITING_TASK = None
    _runtime_monitor_task = None
    _model_nightly_audit_task = None
    try:
        provider.close()
    except Exception as exc:
        logger.warning("DATABASE_POOL_CLOSE_FAILED error=%s", type(exc).__name__)


async def _ensure_official_course_history(race):
    """Fill missing official course metrics without blocking AI generation on profile HTTP."""
    def numeric(value):
        try:
            return float(str(value).replace("%", "").strip())
        except (TypeError, ValueError):
            return None

    async def enrich(boat):
        boat_started = time.monotonic()
        number = int(getattr(boat, "racer_number", 0) or 0)
        course_number = int(getattr(boat, "course_number", 0) or 0)
        # Zero and out-of-range values mean the actual entry course is not
        # published/verified. Never substitute the boat lane as a guess.
        if course_number not in range(1, 7):
            course_number = 0
            boat.course_number = None
        if not (1 <= number <= 99999):
            logger.info("AUTO_COURSE_HISTORY_SKIP_ID boat=%s racer=%s course=%s",
                        getattr(boat, "boat", None), number, course_number)
            return

        values = {
            "entry_course_top3_rate": numeric(getattr(boat, "entry_course_top3_rate", None)),
            "entry_course_average_st": numeric(getattr(boat, "entry_course_average_st", None)),
            "entry_course_start_order": numeric(getattr(boat, "entry_course_start_order", None)),
        }
        sources = {key: "race_bundle" for key, value in values.items() if value is not None}

        # Course-specific evidence must wait for the published actual entry course.
        # Never infer the course from the boat/lane number.
        if 1 <= course_number <= 6 and any(value is None for value in values.values()):
            try:
                race_date = str(getattr(race, "race_date", "") or "")
                if not race_date:
                    race_date = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
                _kfile_started = time.monotonic()
                logger.info(
                    "NEW_AI_COURSE_KFILE_BEGIN boat=%s racer=%s course=%s db_available=%s race_date=%s",
                    getattr(boat, "boat", None), number, course_number,
                    getattr(provider, "_db_available", None), race_date,
                )
                fallback = await asyncio.wait_for(asyncio.to_thread(
                    provider.get_official_k_course_metrics, number, race_date
                ), timeout=8.0)
                k_course = fallback.get(str(course_number)) or {}
                fallback_values = {
                    "entry_course_top3_rate": numeric(k_course.get("top3_rate")),
                    "entry_course_average_st": numeric(k_course.get("average_st")),
                    "entry_course_start_order": numeric(k_course.get("start_order")),
                }
                for key, value in fallback_values.items():
                    if values[key] is None and value is not None:
                        values[key] = value
                        sources[key] = "official_k_file"
                logger.info(
                    "NEW_AI_COURSE_KFILE_DONE boat=%s racer=%s course=%s elapsed_ms=%s found=%s evidence=%s",
                    getattr(boat, "boat", None), number, course_number,
                    round((time.monotonic() - _kfile_started) * 1000),
                    sum(value is not None for value in fallback_values.values()),
                    k_course,
                )
            except Exception as exc:
                logger.warning(
                    "AUTO_COURSE_HISTORY_KFILE_UNAVAILABLE boat=%s racer=%s course=%s error=%s detail=%s",
                    getattr(boat, "boat", None), number, course_number,
                    type(exc).__name__, str(exc)[:180],
                )

        # Use a recently cached official profile if one already exists (for example,
        # from the racer profile API). Do not issue two remote HTTP requests per boat
        # inside the race-generation critical path; that caused six-boat timeouts.
        if 1 <= course_number <= 6 and any(value is None for value in values.values()):
            cached = getattr(provider, "_official_racer_profile_cache", {}).get(number)
            cache_fresh = bool(
                cached and
                (datetime.now(ZoneInfo("Asia/Tokyo")) - cached.get("saved_at", datetime.min.replace(tzinfo=ZoneInfo("Asia/Tokyo")))).total_seconds() < 86400
            )
            profile = cached.get("data") if cache_fresh else None
            # A cache miss must not silently turn a verified official no-history
            # racer into an ordinary missing-data case. Fetch only this boat's
            # missing profile, bounded by a timeout; failures remain unverified.
            if not profile:
                try:
                    profile = await asyncio.wait_for(
                        provider.get_official_racer_profile(number),
                        timeout=45.0,
                    )
                    logger.info(
                        "AUTO_COURSE_HISTORY_PROFILE_FETCHED boat=%s racer=%s status=%s",
                        getattr(boat, "boat", None), number,
                        profile.get("course_data_status") or "unverified",
                    )
                except Exception as profile_error:
                    logger.info(
                        "AUTO_COURSE_HISTORY_PROFILE_FETCH_DEFERRED boat=%s racer=%s error=%s",
                        getattr(boat, "boat", None), number, type(profile_error).__name__,
                    )
                    profile = None
            course = (profile.get("course") or {}).get(str(course_number)) or {} if profile else {}
            # A fresh cache can still be partial for this actual entry course.
            # Refresh only that incomplete racer profile; provider coalesces
            # concurrent requests and preserves the last good cache on failure.
            # An official per-course row with explicit dashes is verified no-history,
            # not a transient missing-data case; do not retry it on every generation.
            course_has_no_history = str(course.get("data_status") or "").lower() == "no_starts"
            if profile and not course_has_no_history and any(
                numeric(course.get(key)) is None for key in ("top3_rate", "average_st", "start_order")
            ):
                try:
                    refreshed = await asyncio.wait_for(
                        provider.get_official_racer_profile_for_course(number, course_number),
                        timeout=45.0,
                    )
                    profile = refreshed
                    course = (profile.get("course") or {}).get(str(course_number)) or {}
                    logger.info(
                        "AUTO_COURSE_HISTORY_PROFILE_TARGET_REFRESHED boat=%s racer=%s course=%s",
                        getattr(boat, "boat", None), number, course_number,
                    )
                except Exception as refresh_error:
                    logger.info(
                        "AUTO_COURSE_HISTORY_PROFILE_TARGET_REFRESH_DEFERRED boat=%s racer=%s course=%s error=%s",
                        getattr(boat, "boat", None), number, course_number, type(refresh_error).__name__,
                    )
            if profile:
                course_has_no_history = str(course.get("data_status") or "").lower() == "no_starts"
                boat.official_course_history_status = (
                    "no_history" if course_has_no_history
                    else str(profile.get("course_data_status") or "unverified")
                )
            logger.info(
                "AUTO_COURSE_HISTORY_PROFILE_CACHE boat=%s racer=%s course=%s fresh=%s has_profile=%s course_metrics=%s",
                getattr(boat, "boat", None), number, course_number,
                cache_fresh, bool(profile), course,
            )
            profile_values = {
                "entry_course_top3_rate": numeric(course.get("top3_rate")),
                "entry_course_average_st": numeric(course.get("average_st")),
                "entry_course_start_order": numeric(course.get("start_order")),
            }
            for key, value in profile_values.items():
                if values[key] is None and value is not None:
                    values[key] = value
                    sources[key] = "boatrace_official_racer_course_page_cache"
            if not profile:
                logger.info("AUTO_COURSE_HISTORY_PROFILE_FETCH_DEFERRED boat=%s racer=%s course=%s",
                            getattr(boat, "boat", None), number, course_number)

        for key, value in values.items():
            if value is not None:
                setattr(boat, key, value)
        missing = [key for key, value in values.items() if value is None]
        logger.warning("NEW_AI_COURSE_HISTORY_BOAT_TIMING boat=%s racer=%s elapsed_ms=%s missing=%s",
                       getattr(boat, "boat", None), number,
                       round((time.monotonic() - boat_started) * 1000), len(missing))
        if missing:
            logger.info("AUTO_COURSE_HISTORY_INCOMPLETE boat=%s racer=%s course=%s missing=%s sources=%s",
                        getattr(boat, "boat", None), number, course_number, missing, sources)
        else:
            logger.info("AUTO_COURSE_HISTORY_READY boat=%s racer=%s course=%s sources=%s",
                        getattr(boat, "boat", None), number, course_number, sources)

    await asyncio.gather(*(enrich(boat) for boat in (getattr(race, "boats", []) or [])))
    return _course_history_evidence_complete(race)

def _course_history_diagnostic(race):
    """Return per-boat missing official course-history fields for safe troubleshooting."""
    diagnostics = []
    for boat in (getattr(race, "boats", []) or []):
        try:
            racer_number = int(getattr(boat, "racer_number", 0) or 0)
            course_number = int(getattr(boat, "course_number", 0) or 0)
        except (TypeError, ValueError):
            racer_number, course_number = None, None
        fields = {
            "entry_course_top3_rate": getattr(boat, "entry_course_top3_rate", None),
            "entry_course_average_st": getattr(boat, "entry_course_average_st", None),
            "entry_course_start_order": getattr(boat, "entry_course_start_order", None),
        }
        missing = [key for key, value in fields.items() if value is None]
        if course_number not in range(1, 7):
            missing.insert(0, "entry_course_unconfirmed")
        if missing:
            cache = getattr(provider, "_official_racer_profile_cache", {}).get(racer_number) if racer_number else None
            diagnostics.append({
                "boat": getattr(boat, "boat", None),
                "racer_number": racer_number,
                "entry_course": course_number,
                "missing_fields": missing,
                "official_profile_cached": bool(cache),
                "official_profile_cache_has_data": bool(cache and cache.get("data")),
            })
    return diagnostics

def _course_history_evidence_complete(race):
    """Require six uniquely identified boats in six actual courses with official course metrics."""
    boats = list(getattr(race, "boats", []) or [])
    if len(boats) != 6:
        return False
    racer_numbers = set()
    entry_courses = set()
    for boat in boats:
        try:
            racer_number = int(getattr(boat, "racer_number", 0) or 0)
            entry_course = int(getattr(boat, "course_number", 0) or 0)
        except (TypeError, ValueError):
            return False
        if not (1 <= racer_number <= 99999 and 1 <= entry_course <= 6):
            return False
        if racer_number in racer_numbers or entry_course in entry_courses:
            return False
        racer_numbers.add(racer_number)
        entry_courses.add(entry_course)
        values = (
            getattr(boat, "entry_course_top3_rate", None),
            getattr(boat, "entry_course_average_st", None),
            getattr(boat, "entry_course_start_order", None),
        )
        history_status = str(getattr(boat, "official_course_history_status", "") or "").lower()
        if history_status == "no_history":
            # Only explicit official no-data markers for this actual course (or
            # the provider's strict racer-wide no-history check) can set this.
            continue
        if any(value is None for value in values):
            return False
        try:
            top3, average_st, start_order = (float(value) for value in values)
        except (TypeError, ValueError):
            return False
        if not (0 <= top3 <= 100 and 0 <= average_st <= 2 and 0 < start_order <= 6):
            return False
    return entry_courses == set(range(1, 7))

def _attach_course_history_provenance(race, ranking):
    """Persist the exact racer/course identity beside each shadow-only metric."""
    boats = {int(boat.boat): boat for boat in (getattr(race, "boats", []) or [])}
    for row in ranking:
        try:
            boat = boats.get(int(row.get("boat")))
        except (TypeError, ValueError):
            boat = None
        if not boat:
            continue
        evidence = dict(row.get("experimental_course_evidence") or {})
        evidence.update({
            "racer_number": getattr(boat, "racer_number", None),
            "entry_course": getattr(boat, "course_number", None),
            "source": "boatrace_official_course_page_with_official_k_file_fallback",
            "verified_identity": bool(
                getattr(boat, "racer_number", None)
                and getattr(boat, "course_number", None) in range(1, 7)
            ),
        })
        row["experimental_course_evidence"] = evidence


def _build_feature_evidence(race, ranking):
    """Capture the exact raw inputs and provisional score used for this prediction."""
    positions = {int(row["boat"]): index + 1 for index, row in enumerate(ranking)}
    scores = {int(row["boat"]): row.get("score") for row in ranking}
    fields = (
        "racer_win_rate", "local_win_rate", "motor_win_rate", "boat_win_rate",
        "national_top2_rate", "national_top3_rate",
        "local_top2_rate", "local_top3_rate",
        "motor_top2_rate", "motor_top3_rate",
        "boat_top2_rate", "boat_top3_rate",
        "course_win_rate", "entry_course_win_rate", "entry_course_win_starts",
        "exhibition_time", "start_timing", "course_number",
        "weight", "weight_adjustment", "tilt_adjustment",
        "entry_course_top3_rate", "entry_course_average_st", "entry_course_start_order",
    )
    experimental_positions = {
        int(row["boat"]): int(row.get("experimental_rank") or 99) for row in ranking
    }
    experimental_scores = {
        int(row["boat"]): row.get("experimental_score") for row in ranking
    }
    return {
        str(boat.boat): {
            "racer": boat.racer,
            "racer_number": boat.racer_number,
            "overall_rank": positions.get(int(boat.boat)),
            "score": scores.get(int(boat.boat)),
            "experimental_rank": experimental_positions.get(int(boat.boat)),
            "experimental_score": experimental_scores.get(int(boat.boat)),
            "experimental_course_evidence": {
                "entry_course_top3_rate": getattr(boat, "entry_course_top3_rate", None),
                "entry_course_average_st": getattr(boat, "entry_course_average_st", None),
                "entry_course_start_order": getattr(boat, "entry_course_start_order", None),
            },
            "features": {name: getattr(boat, name, None) for name in fields},
        }
        for boat in race.boats
    }



def _init_model_prediction_save_status_storage():
    """Persist per-model save attempts so missing forecasts have an explicit reason."""
    if not getattr(provider, "_db_available", False):
        logger.warning("MODEL_SAVE_STATUS_STORAGE_UNAVAILABLE database is not available")
        return
    with provider._db_connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS model_prediction_save_status (
            race_date TEXT NOT NULL, venue_code TEXT NOT NULL, race_no INTEGER NOT NULL,
            model_key TEXT NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
            evidence_json TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL,
            PRIMARY KEY (race_date, venue_code, race_no, model_key)
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS idx_model_save_status_date ON model_prediction_save_status(race_date, model_key, status)")


def _backfill_model_prediction_status_from_archives(race_date, venue_code, race_no):
    """Record only already-saved, structurally valid model archives; never generate predictions."""
    required_models = ("legacy_ai", "rideside", "new_ai_v2", "krestiva_character")
    verified = []
    for model_key in required_models:
        try:
            archive_complete = _saved_model_prediction_has_tickets(
                race_date, venue_code, race_no, model_key
            )
            if not archive_complete:
                continue
            recorded = _record_model_prediction_save_status(
                race_date, venue_code, race_no, model_key, "saved",
                "締切後の既存アーカイブ確認（当時の保存時刻を示すものではありません）",
                {"archive_verified": True, "source": "past_race_archive_audit",
                 "historical_save_time_inferred": False},
            )
            if recorded:
                verified.append(model_key)
        except Exception as exc:
            logger.warning(
                "MODEL_ARCHIVE_STATUS_BACKFILL_FAILED date=%s venue=%s race=%s model=%s error=%s",
                race_date, venue_code, race_no, model_key, type(exc).__name__,
            )
    return verified


def _record_model_prediction_save_status(race_date, venue_code, race_no, model_key, status, reason="", evidence=None):
    """Upsert the latest explicit generation/save state; never infer a missing model as a skip."""
    if not getattr(provider, "_db_available", False):
        return False
    allowed_models = {"new_ai_v2", "legacy_ai", "rideside", "krestiva_character"}
    allowed_statuses = {"saved", "waiting_preview", "waiting_st", "waiting_course_history", "generation_failed", "save_failed"}
    if model_key not in allowed_models or status not in allowed_statuses:
        return False
    try:
        payload = json.dumps(evidence or {}, ensure_ascii=False, separators=(",", ":"))[:12000]
        updated_at = datetime.now(_AUTO_TZ).isoformat(timespec="seconds")
        with provider._db_connect() as db:
            db.execute("""INSERT INTO model_prediction_save_status
                (race_date,venue_code,race_no,model_key,status,reason,evidence_json,updated_at)
                VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(race_date,venue_code,race_no,model_key) DO UPDATE SET
                status=excluded.status,reason=excluded.reason,
                evidence_json=excluded.evidence_json,updated_at=excluded.updated_at""",
                (str(race_date), str(int(venue_code)), int(race_no), model_key,
                 status, str(reason or "")[:500], payload, updated_at))
        return True
    except Exception as exc:
        logger.warning("MODEL_SAVE_STATUS_WRITE_FAILED model=%s date=%s venue=%s race=%s error=%s",
                       model_key, race_date, venue_code, race_no, type(exc).__name__)
        return False


# Web Push subscriptions are stored in the same persistent database as race predictions.
def _init_web_push_storage():
    if not provider._db_available:
        logger.warning("WEB_PUSH_STORAGE_UNAVAILABLE database is not available")
        return
    with provider._db_connect() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS web_push_subscriptions (
                endpoint TEXT PRIMARY KEY,
                subscription_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS preview_head_notification_events_v2 (
                event_key TEXT PRIMARY KEY,
                race_date TEXT NOT NULL,
                venue_code TEXT NOT NULL,
                race_no INTEGER NOT NULL,
                venue_name TEXT NOT NULL,
                previous_heads_json TEXT NOT NULL,
                heads_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS preview_head_notification_events (
                event_key TEXT PRIMARY KEY,
                created_at TEXT NOT NULL
            )
        """)


def _get_web_push_config():
    """Normalize supported VAPID private-key encodings for pywebpush."""
    public_key = os.getenv("VAPID_PUBLIC_KEY", "").strip()
    private_key = os.getenv("VAPID_PRIVATE_KEY", "").strip()
    if not public_key or not private_key:
        return public_key, private_key

    import base64
    import re
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    # Remove optional surrounding quotes and normalize escaped PEM newlines.
    if len(private_key) >= 2 and private_key[0] == private_key[-1] and private_key[0] in ("'", '"'):
        private_key = private_key[1:-1].strip()
    private_key = private_key.replace("\\\\r\\n", "\\n").replace("\\n", "\\n")
    private_key = private_key.replace("\\r\\n", "\\n").replace("\\n", "\n").strip()

    private_obj = None
    if "-----BEGIN" in private_key and "PRIVATE KEY-----" in private_key:
        private_obj = serialization.load_pem_private_key(
            private_key.encode("utf-8"), password=None
        )
    else:
        # Accept raw 32-byte base64url VAPID keys, as well as base64-encoded
        # DER/PKCS8 keys used by some deployment tools.
        compact = re.sub(r"\\s+", "", private_key)
        compact += "=" * (-len(compact) % 4)
        try:
            decoded = base64.urlsafe_b64decode(compact.encode("ascii"))
        except Exception as exc:
            raise ValueError("VAPID_PRIVATE_KEY is not valid PEM/base64url") from exc
        if len(decoded) == 32:
            private_obj = ec.derive_private_key(
                int.from_bytes(decoded, "big"), ec.SECP256R1()
            )
        else:
            try:
                private_obj = serialization.load_der_private_key(decoded, password=None)
            except Exception as exc:
                raise ValueError(
                    "VAPID_PRIVATE_KEY must be PEM, raw 32-byte base64url, or base64 DER"
                ) from exc

    if not isinstance(private_obj, ec.EllipticCurvePrivateKey) or not isinstance(
        private_obj.curve, ec.SECP256R1
    ):
        raise ValueError("VAPID_PRIVATE_KEY must use the P-256 curve")

    derived_public = private_obj.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    normalized_public = re.sub(r"\\s+", "", public_key)
    normalized_public += "=" * (-len(normalized_public) % 4)
    try:
        configured_public = base64.urlsafe_b64decode(normalized_public.encode("ascii"))
    except Exception as exc:
        raise ValueError("VAPID_PUBLIC_KEY is not valid base64url") from exc
    if configured_public != derived_public:
        raise ValueError("VAPID public/private keys do not match")

    pem = private_obj.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return public_key, pem.decode("ascii")


def _save_web_push_subscription(subscription):
    if not provider._db_available:
        raise RuntimeError("通知登録用データベースが利用できません")
    endpoint = str(subscription.get("endpoint") or "").strip()
    if not endpoint.startswith("https://"):
        raise ValueError("Push endpoint が正しくありません")
    with provider._db_connect() as db:
        db.execute("""INSERT INTO web_push_subscriptions (endpoint, subscription_json, created_at)
            VALUES (?, ?, ?) ON CONFLICT(endpoint) DO UPDATE SET
            subscription_json=excluded.subscription_json, created_at=excluded.created_at""",
            (endpoint, json.dumps(subscription, ensure_ascii=False),
             datetime.now(_AUTO_TZ).isoformat(timespec="seconds")))


def _delete_web_push_subscription(endpoint):
    if not provider._db_available:
        return
    with provider._db_connect() as db:
        db.execute("DELETE FROM web_push_subscriptions WHERE endpoint=?", (endpoint,))



async def _notify_ss_rank_if_qualified(race_date, venue_no, race_no, venue_label):
    """Send one SS-rank push only when all four saved models strongly agree."""
    if not provider._db_available:
        return False
    try:
        def _read_models():
            with provider._db_connect() as db:
                return db.execute(
                    """SELECT model_key,heads_json,tickets_json,combined_odds
                       FROM model_race_predictions
                       WHERE race_date=? AND venue_code=? AND race_no=?""",
                    (str(race_date), str(venue_no), int(race_no)),
                ).fetchall()
        rows = await asyncio.to_thread(_read_models)
        models = {}
        for row in rows:
            key = str(row[0])
            if key not in ("new_ai_v2", "legacy_ai", "rideside", "krestiva_character"):
                continue
            try: heads = json.loads(row[1] or "[]")
            except Exception: heads = []
            try: raw_tickets = json.loads(row[2] or "[]")
            except Exception: raw_tickets = []
            tickets = set()
            for item in raw_tickets if isinstance(raw_tickets, list) else []:
                ticket = item if isinstance(item, str) else (item or {}).get("ticket")
                if isinstance(ticket, str) and re.fullmatch(r"[1-6]-[1-6]-[1-6]", ticket):
                    a,b,c = (int(x) for x in ticket.split("-"))
                    if len({a,b,c}) == 3:
                        tickets.add(ticket)
            clean_heads = []
            for item in heads if isinstance(heads, list) else []:
                try:
                    lane = int(item.get("boat") if isinstance(item, dict) else item)
                    if lane in range(1,7) and lane not in clean_heads:
                        clean_heads.append(lane)
                except (TypeError, ValueError):
                    continue
            try: odds = float(row[3])
            except (TypeError, ValueError): odds = 0.0
            models[key] = {"heads": clean_heads, "tickets": tickets, "odds": odds}
        required = ("new_ai_v2", "legacy_ai", "rideside", "krestiva_character")
        if any(key not in models for key in required):
            return False
        if any(models[key]["odds"] <= 0 or not math.isfinite(models[key]["odds"]) for key in required):
            return False
        head_votes = {}
        ticket_votes = {}
        for key in required:
            for lane in models[key]["heads"][:2]:
                head_votes[lane] = head_votes.get(lane, 0) + 1
            for ticket in models[key]["tickets"]:
                ticket_votes[ticket] = ticket_votes.get(ticket, 0) + 1
        strongest_head = max(head_votes.values(), default=0)
        strongest_ticket = max(ticket_votes.values(), default=0)
        common_tickets = sorted(ticket for ticket, votes in ticket_votes.items() if votes >= 3)
        if strongest_head < 3 or strongest_ticket < 3 or not common_tickets:
            return False
        def _claim():
            with provider._db_connect() as db:
                db.execute("""CREATE TABLE IF NOT EXISTS ss_rank_notification_events (
                    race_date TEXT NOT NULL, venue_code TEXT NOT NULL, race_no INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(race_date,venue_code,race_no)
                )""")
                cur = db.execute("""INSERT INTO ss_rank_notification_events
                    (race_date,venue_code,race_no,created_at) VALUES (?,?,?,?)
                    ON CONFLICT(race_date,venue_code,race_no) DO NOTHING""",
                    (str(race_date), str(venue_no), int(race_no),
                     datetime.now(_AUTO_TZ).isoformat(timespec="seconds")))
                return cur.rowcount == 1
        claimed = await asyncio.to_thread(_claim)
        if not claimed:
            return False
        head_label = "・".join(f"{lane}号艇" for lane, votes in sorted(head_votes.items(), key=lambda x:(-x[1],x[0])) if votes >= 3)
        notification_title = "🔥 KRESTIVA AI｜SSランク 厚張り候補"
        notification_body = f"{venue_label} {race_no}R｜頭候補{strongest_head}/4モデル一致・共通3連単{len(common_tickets)}点。最新オッズを再確認してください。"
        await _send_web_push_notification({
            "title": notification_title,
            "body": notification_body,
            "url": f"/?venue={venue_no}&race={race_no}&date={race_date}",
            "tag": f"krestiva-ss-{race_date}-{venue_no}-{race_no}",
            "race_date": str(race_date), "venue": int(venue_no), "race": int(race_no),
            "head_candidates": head_label, "common_tickets": common_tickets[:12],
        })
        telegram_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        telegram_chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        if telegram_token and re.fullmatch(r"\d+:[A-Za-z0-9_-]{30,}", telegram_token) and re.fullmatch(r"-?\d{1,20}", telegram_chat_id):
            try:
                telegram_message = "\n".join([
                    notification_title,
                    notification_body,
                    f"頭候補：{head_label}",
                    "共通買い目：" + "、".join(common_tickets[:12]),
                    f"https://krestiva-ai-staging.onrender.com/?venue={venue_no}&race={race_no}&date={race_date}",
                ])
                async with httpx.AsyncClient(timeout=8.0) as client:
                    telegram_response = await client.post(
                        f"https://api.telegram.org/bot{telegram_token}/sendMessage",
                        json={"chat_id": telegram_chat_id, "text": telegram_message, "disable_web_page_preview": True},
                    )
                if telegram_response.is_success and (telegram_response.json() or {}).get("ok") is True:
                    logger.info("SS_RANK_TELEGRAM_SENT date=%s venue=%s race=%s",
                                race_date, venue_no, race_no)
                else:
                    logger.warning("SS_RANK_TELEGRAM_FAILED status=%s date=%s venue=%s race=%s",
                                   telegram_response.status_code, race_date, venue_no, race_no)
            except Exception as telegram_exc:
                logger.warning("SS_RANK_TELEGRAM_FAILED error=%s date=%s venue=%s race=%s",
                               type(telegram_exc).__name__, race_date, venue_no, race_no)
        else:
            logger.info("SS_RANK_TELEGRAM_SKIPPED token_configured=%s chat_id_valid=%s",
                        bool(telegram_token), bool(re.fullmatch(r"-?\d{1,20}", telegram_chat_id)))
        logger.info("SS_RANK_PUSH_SENT date=%s venue=%s race=%s head_votes=%s ticket_votes=%s",
                    race_date, venue_no, race_no, strongest_head, strongest_ticket)
        return True
    except Exception as exc:
        logger.warning("SS_RANK_CHECK_FAILED date=%s venue=%s race=%s error=%s",
                       race_date, venue_no, race_no, type(exc).__name__)
        return False


async def _notify_ss_combined_odds_threshold(race_date, venue_no, race_no):
    """Send a deduplicated Telegram alert when fresh SS common-ticket odds cross 3x/5x."""
    if not provider._db_available:
        return False
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not re.fullmatch(r"\d+:[A-Za-z0-9_-]{30,}", token):
        return False
    if not re.fullmatch(r"-?\d{1,20}", chat_id):
        return False
    try:
        def _read_models():
            with provider._db_connect() as db:
                return db.execute(
                    """SELECT model_key,heads_json,tickets_json
                       FROM model_race_predictions
                       WHERE race_date=? AND venue_code=? AND race_no=?""",
                    (str(race_date), str(venue_no), int(race_no)),
                ).fetchall()
        rows = await asyncio.to_thread(_read_models)
        required = ("new_ai_v2", "legacy_ai", "rideside", "krestiva_character")
        models = {}
        for row in rows:
            key = str(row[0])
            if key not in required:
                continue
            try:
                heads = json.loads(row[1] or "[]")
            except (TypeError, ValueError):
                heads = []
            try:
                raw_tickets = json.loads(row[2] or "[]")
            except (TypeError, ValueError):
                raw_tickets = []
            clean_heads = []
            for item in heads if isinstance(heads, list) else []:
                try:
                    lane = int(item.get("boat") if isinstance(item, dict) else item)
                    if lane in range(1, 7) and lane not in clean_heads:
                        clean_heads.append(lane)
                except (TypeError, ValueError):
                    continue
            tickets = set()
            for item in raw_tickets if isinstance(raw_tickets, list) else []:
                ticket = item if isinstance(item, str) else (item or {}).get("ticket")
                if isinstance(ticket, str) and re.fullmatch(r"[1-6]-[1-6]-[1-6]", ticket):
                    if len(set(ticket.split("-"))) == 3:
                        tickets.add(ticket)
            models[key] = {"heads": clean_heads, "tickets": tickets}
        if any(key not in models for key in required):
            return False
        head_votes, ticket_votes = {}, {}
        for key in required:
            for lane in models[key]["heads"][:2]:
                head_votes[lane] = head_votes.get(lane, 0) + 1
            for ticket in models[key]["tickets"]:
                ticket_votes[ticket] = ticket_votes.get(ticket, 0) + 1
        if max(head_votes.values(), default=0) < 3:
            return False
        common_tickets = sorted(ticket for ticket, votes in ticket_votes.items() if votes >= 3)
        if not common_tickets:
            return False

        snapshot = await asyncio.to_thread(
            provider.get_odds_snapshot, str(race_date), int(venue_no), int(race_no)
        )
        snapshot = snapshot if isinstance(snapshot, dict) else {}
        closing = snapshot.get("closing_odds") if isinstance(snapshot.get("closing_odds"), dict) else {}
        live = snapshot.get("live_odds") if isinstance(snapshot.get("live_odds"), dict) else {}
        if not live and snapshot.get("odds_phase") != "closing" and isinstance(snapshot.get("odds"), dict):
            live = snapshot.get("odds")
        if not closing and snapshot.get("odds_phase") == "closing" and isinstance(snapshot.get("odds"), dict):
            closing = snapshot.get("odds")
        use_closing = bool(closing) and all(ticket in closing for ticket in common_tickets)
        odds_map = closing if use_closing else live
        captured_at = (
            snapshot.get("closing_fetched_at") or snapshot.get("fetched_at")
            if use_closing else
            snapshot.get("live_fetched_at") or snapshot.get("fetched_at")
        )
        if not captured_at:
            return False
        captured = datetime.fromisoformat(str(captured_at).replace("Z", "+00:00"))
        if captured.tzinfo is None:
            captured = captured.replace(tzinfo=ZoneInfo("Asia/Tokyo"))
        age_seconds = max(0, int((datetime.now(ZoneInfo("Asia/Tokyo")) - captured.astimezone(ZoneInfo("Asia/Tokyo"))).total_seconds()))
        if age_seconds > 180:
            return False
        valid_odds = {}
        for ticket in common_tickets:
            try:
                value = float(odds_map.get(ticket))
            except (TypeError, ValueError):
                continue
            if math.isfinite(value) and value >= 1:
                valid_odds[ticket] = value
        if len(valid_odds) != len(common_tickets):
            return False
        combined = float(combined_odds(valid_odds))
        if not math.isfinite(combined) or combined < 3:
            return False
        tier = "big" if combined >= 5 else "mid"
        venue_names = {
            "1":"桐生","2":"戸田","3":"江戸川","4":"平和島","5":"多摩川","6":"浜名湖",
            "7":"蒲郡","8":"常滑","9":"津","10":"三国","11":"びわこ","12":"住之江",
            "13":"尼崎","14":"鳴門","15":"丸亀","16":"児島","17":"宮島","18":"徳山",
            "19":"下関","20":"若松","21":"芦屋","22":"福岡","23":"唐津","24":"大村"
        }
        venue_label = venue_names.get(str(venue_no).lstrip("0"), f"{venue_no}場")
        title = "🎯 KRESTIVA AI｜SS大穴候補" if tier == "big" else "🎯 KRESTIVA AI｜SS中穴候補"
        url = f"https://krestiva-ai-staging.onrender.com/?venue={venue_no}&race={race_no}&date={race_date}"
        message = "\n".join([
            title,
            f"{venue_label} {race_no}R｜SS共通買い目 合成オッズ {combined:.2f}倍",
            f"判定：{'大穴（5.0倍以上）' if tier == 'big' else '中穴（3.0〜5.0倍未満）'}",
            f"買い目：{len(common_tickets)}点",
            "共通3連単：" + "、".join(common_tickets[:20]),
            f"オッズ取得：{captured.isoformat(timespec='seconds')}｜{age_seconds}秒前",
            url,
        ])
        def _already_sent():
            with provider._db_connect() as db:
                db.execute("""CREATE TABLE IF NOT EXISTS ss_odds_threshold_notifications (
                    race_date TEXT NOT NULL, venue_code TEXT NOT NULL, race_no INTEGER NOT NULL,
                    tier TEXT NOT NULL, combined_odds REAL NOT NULL, sent_at TEXT NOT NULL,
                    PRIMARY KEY(race_date, venue_code, race_no, tier)
                )""")
                if tier == "mid":
                    row = db.execute(
                        """SELECT 1 FROM ss_odds_threshold_notifications
                           WHERE race_date=? AND venue_code=? AND race_no=? AND tier IN ('mid','big') LIMIT 1""",
                        (str(race_date), str(venue_no), int(race_no)),
                    ).fetchone()
                else:
                    row = db.execute(
                        """SELECT 1 FROM ss_odds_threshold_notifications
                           WHERE race_date=? AND venue_code=? AND race_no=? AND tier='big' LIMIT 1""",
                        (str(race_date), str(venue_no), int(race_no)),
                    ).fetchone()
                return row is not None
        if await asyncio.to_thread(_already_sent):
            return False
        async with httpx.AsyncClient(timeout=8.0) as client:
            telegram_response = await client.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": message, "disable_web_page_preview": True},
            )
        if not telegram_response.is_success or (telegram_response.json() or {}).get("ok") is not True:
            logger.warning("SS_ODDS_TELEGRAM_FAILED status=%s date=%s venue=%s race=%s",
                           telegram_response.status_code, race_date, venue_no, race_no)
            return False
        def _record_sent():
            with provider._db_connect() as db:
                db.execute("""CREATE TABLE IF NOT EXISTS ss_odds_threshold_notifications (
                    race_date TEXT NOT NULL, venue_code TEXT NOT NULL, race_no INTEGER NOT NULL,
                    tier TEXT NOT NULL, combined_odds REAL NOT NULL, sent_at TEXT NOT NULL,
                    PRIMARY KEY(race_date, venue_code, race_no, tier)
                )""")
                cur = db.execute(
                    """INSERT INTO ss_odds_threshold_notifications
                       (race_date,venue_code,race_no,tier,combined_odds,sent_at)
                       VALUES (?,?,?,?,?,?) ON CONFLICT(race_date,venue_code,race_no,tier) DO NOTHING""",
                    (str(race_date), str(venue_no), int(race_no), tier, combined,
                     datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")),
                )
                return cur.rowcount == 1
        recorded = await asyncio.to_thread(_record_sent)
        logger.info("SS_ODDS_TELEGRAM_SENT date=%s venue=%s race=%s tier=%s odds=%.3f recorded=%s",
                    race_date, venue_no, race_no, tier, combined, recorded)
        return recorded
    except Exception as exc:
        logger.warning("SS_ODDS_THRESHOLD_CHECK_FAILED date=%s venue=%s race=%s error=%s",
                       race_date, venue_no, race_no, type(exc).__name__)
        return False


async def _send_web_push_notification(payload):
    try:
        public_key, private_key = _get_web_push_config()
    except Exception as exc:
        raw_key = os.getenv("VAPID_PRIVATE_KEY", "")
        compact_key = "".join(raw_key.split()).strip("\\\"'")
        try:
            import base64
            probe = compact_key + ("=" * (-len(compact_key) % 4))
            decoded_len = len(base64.urlsafe_b64decode(probe.encode("ascii")))
            base64_ok = True
        except Exception:
            decoded_len = None
            base64_ok = False
        key_format = (
            "pem" if "-----BEGIN" in raw_key and "PRIVATE KEY-----" in raw_key
            else "json_jwk" if raw_key.lstrip().startswith("{")
            else "base64url_candidate" if base64_ok
            else "unknown"
        )
        logger.warning(
            "WEB_PUSH_CONFIG_INVALID error=%s format=%s chars=%s decoded_bytes=%s has_literal_newline=%s has_whitespace=%s",
            type(exc).__name__, key_format, len(raw_key), decoded_len,
            "\\n" in raw_key or "\\n" in raw_key,
            any(ch.isspace() for ch in raw_key),
        )
        return
    if not public_key or not private_key or not provider._db_available:
        return
    try:
        from pywebpush import webpush, WebPushException
        from py_vapid import Vapid
        from cryptography.hazmat.primitives import serialization
        # pywebpush passes string values to Vapid.from_string(), which expects
        # base64url raw/DER text rather than a PEM block. Pass a parsed Vapid
        # object so PEM keys are not misinterpreted as base64url data.
        private_obj = serialization.load_pem_private_key(
            private_key.encode("utf-8"), password=None
        )
        vapid_key = Vapid(private_key=private_obj)
    except ImportError:
        logger.warning("WEB_PUSH_DISABLED pywebpush/py-vapid package is missing")
        return
    except Exception as exc:
        logger.warning("WEB_PUSH_KEY_LOAD_FAILED error=%s: %s", type(exc).__name__, str(exc)[:180])
        return
    try:
        def _read_subscriptions():
            with provider._db_connect() as db:
                return db.execute("SELECT endpoint, subscription_json FROM web_push_subscriptions").fetchall()
        rows = await asyncio.to_thread(_read_subscriptions)
    except Exception as exc:
        logger.warning("WEB_PUSH_DATABASE_READ_FAILED error=%s: %s", type(exc).__name__, str(exc)[:180])
        return
    for endpoint, raw_subscription in rows:
        try:
            subscription = json.loads(raw_subscription)
            await asyncio.to_thread(
                webpush,
                subscription_info=subscription,
                data=json.dumps(payload, ensure_ascii=False),
                vapid_private_key=vapid_key,
                vapid_claims={"sub": os.getenv("VAPID_SUBJECT", "https://boat-ai-rideside.onrender.com")},
                ttl=1800,
            )
        except WebPushException as exc:
            response = getattr(exc, "response", None)
            status_code = getattr(response, "status_code", None)
            response_text = str(getattr(response, "text", "") or "")[:500]
            stale_vapid_subscription = status_code == 400 and "VapidPkHashMismatch" in response_text
            if status_code in (404, 410) or stale_vapid_subscription:
                # A VAPID public-key rotation invalidates old browser subscriptions.
                # Remove only that stale endpoint so the same failing push is not retried forever;
                # the browser can register again using the currently published public key.
                await asyncio.to_thread(_delete_web_push_subscription, endpoint)
                if stale_vapid_subscription:
                    logger.info("WEB_PUSH_STALE_VAPID_SUBSCRIPTION_REMOVED endpoint_host=%s",
                                endpoint.partition("://")[2].split("/", 1)[0] if endpoint.startswith("https://") else "unknown")
            logger.warning(
                "WEB_PUSH_DELIVERY_FAILED status=%s response=%s",
                status_code, response_text.replace("\\n", " ")[:500],
            )
        except Exception as exc:
            logger.warning("WEB_PUSH_DELIVERY_FAILED error=%s: %s", type(exc).__name__, str(exc)[:180])


@app.get("/api/push/public-key")
def web_push_public_key():
    public_key, private_key = _get_web_push_config()
    if not public_key or not private_key:
        raise HTTPException(status_code=503, detail="プッシュ通知のVAPIDキーが未設定です。")
    return {"publicKey": public_key}


@app.post("/api/push/subscribe")
async def web_push_subscribe(request: Request):
    public_key, private_key = _get_web_push_config()
    if not public_key or not private_key:
        raise HTTPException(status_code=503, detail="プッシュ通知のVAPIDキーが未設定です。")
    subscription = await request.json()
    if not isinstance(subscription, dict) or not subscription.get("endpoint") or not subscription.get("keys"):
        raise HTTPException(status_code=400, detail="通知登録情報が不完全です。")
    try:
        _save_web_push_subscription(subscription)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"enabled": True, "message": "プッシュ通知を登録しました。"}


@app.delete("/api/push/subscribe")
async def web_push_unsubscribe(request: Request):
    body = await request.json()
    endpoint = str((body or {}).get("endpoint") or "").strip()
    if endpoint:
        _delete_web_push_subscription(endpoint)
    return {"enabled": False}


@app.post("/api/push/test")
async def web_push_test(request: Request):
    """Send a real test push to the requesting device only."""
    body = await request.json()
    endpoint = str((body or {}).get("endpoint") or "").strip()
    if not endpoint.startswith("https://"):
        raise HTTPException(status_code=400, detail="この端末の通知登録情報が見つかりません。先に通知を再登録してください。")
    try:
        public_key, private_key = _get_web_push_config()
    except Exception as exc:
        logger.warning("WEB_PUSH_TEST_CONFIG_INVALID error=%s: %s", type(exc).__name__, str(exc)[:160])
        raise HTTPException(status_code=503, detail="VAPIDキーを読み込めません。RenderのVAPID設定を確認してください。") from exc
    if not public_key or not private_key:
        raise HTTPException(status_code=503, detail="VAPIDキーが未設定です。")
    if not provider._db_available:
        raise HTTPException(status_code=503, detail="通知登録データベースに接続できません。")
    try:
        from pywebpush import webpush, WebPushException
        from py_vapid import Vapid
        from cryptography.hazmat.primitives import serialization
        private_obj = serialization.load_pem_private_key(private_key.encode("utf-8"), password=None)
        vapid_key = Vapid(private_key=private_obj)
        with provider._db_connect() as db:
            row = db.execute(
                "SELECT subscription_json FROM web_push_subscriptions WHERE endpoint=?",
                (endpoint,),
            ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="この端末はサーバーに登録されていません。「通知を再登録」を押してください。")
        subscription = json.loads(row[0])
        payload = {
            "title": "KRESTIVA AI テスト通知",
            "body": "テスト通知が届きました。プッシュ通知は正常に動作しています。",
            "tag": "krestiva-test-" + str(int(time.time())),
            "url": "/",
        }
        await asyncio.to_thread(
            webpush,
            subscription_info=subscription,
            data=json.dumps(payload, ensure_ascii=False),
            vapid_private_key=vapid_key,
            vapid_claims={"sub": os.getenv("VAPID_SUBJECT", "https://boat-ai-rideside.onrender.com")},
            ttl=300,
        )
        logger.info("WEB_PUSH_TEST_SENT")
        return {"sent": True, "message": "テスト通知を送信しました。iPhoneの通知センターを確認してください。"}
    except HTTPException:
        raise
    except ImportError as exc:
        logger.exception("WEB_PUSH_TEST_DEPENDENCY_MISSING")
        raise HTTPException(status_code=503, detail="通知送信ライブラリが見つかりません。") from exc
    except Exception as exc:
        response = getattr(exc, "response", None)
        status_code = getattr(response, "status_code", None)
        logger.warning("WEB_PUSH_TEST_FAILED status=%s error=%s: %s", status_code, type(exc).__name__, str(exc)[:180])
        detail = "通知送信に失敗しました"
        if status_code:
            detail += "（Pushサービス HTTP " + str(status_code) + "）"
        elif isinstance(exc, ValueError):
            detail += "。VAPID秘密鍵の形式または公開鍵との組み合わせを確認してください"
        raise HTTPException(status_code=502, detail=detail) from exc


# Server-side preview monitor: runs independently of the iPhone/Safari tab.
_preview_monitor_task = None
_preview_monitor_signatures = {}
_preview_monitor_heads = {}
_preview_monitor_new_ai_retry_at = {}
preview_monitor_status = {
    "running": False, "scan_in_progress": False, "next_scan_at": None,
    "last_scan_at": None, "last_scan_completed_at": None,
    "venues_checked": 0, "races_checked": 0, "races_listed": 0,
    "skipped_result": 0, "skipped_invalid_deadline": 0,
    "skipped_outside_window": 0, "next_upcoming_deadline": None,
    "predictions_updated": 0, "waiting_preview": 0, "errors": [],
    "total_scans": 0, "total_venues_checked": 0, "total_races_checked": 0,
    "total_predictions_saved": 0, "total_waiting_preview": 0,
    "total_new_ai_v2_refreshed": 0, "total_waiting_course_history": 0,
    "total_st_complete_races": 0, "total_st_incomplete_races": 0,
    "current_venues_checked": 0, "current_races_checked": 0,
    "current_predictions_saved": 0, "current_waiting_preview": 0,
    "current_new_ai_v2_refreshed": 0, "current_waiting_course_history": 0,
    "current_st_complete_races": 0, "current_st_incomplete_races": 0,
}


def _saved_new_ai_v2_has_complete_st(race_date, venue_no, race_no):
    """Return true only when the persisted independent v2 ranking contains six raw ST values."""
    if not getattr(provider, "_db_available", False):
        return False
    try:
        with provider._db_connect() as db:
            row = db.execute(
                """SELECT ranking_json FROM model_race_predictions
                   WHERE race_date=? AND venue_code=? AND race_no=? AND model_key='new_ai_v2'""",
                (str(race_date), str(int(venue_no)), int(race_no)),
            ).fetchone()
        if not row:
            return False
        ranking = json.loads(row[0] or "[]")
        if not isinstance(ranking, list) or len(ranking) != 6:
            return False
        for item in ranking:
            if not isinstance(item, dict) or item.get("new_ai_version") != "independent_v2":
                return False
            st = (item.get("score_breakdown") or {}).get("start_timing") or {}
            raw = st.get("raw")
            if raw is None or not st.get("available"):
                return False
            if not math.isfinite(float(raw)):
                return False
        return True
    except Exception as exc:
        logger.warning(
            "NEW_AI_V2_ST_COMPLETENESS_CHECK_FAILED date=%s venue=%s race=%s error=%s",
            race_date, venue_no, race_no, type(exc).__name__,
        )
        return False


def _saved_model_prediction_has_tickets(race_date, venue_no, race_no, model_key):
    """Return true only when an independent model row has a six-boat ranking and usable tickets."""
    if not getattr(provider, "_db_available", False):
        return False
    try:
        with provider._db_connect() as db:
            row = db.execute(
                """SELECT ranking_json,tickets_json FROM model_race_predictions
                   WHERE race_date=? AND venue_code=? AND race_no=? AND model_key=?""",
                (str(race_date), str(int(venue_no)), int(race_no), str(model_key)),
            ).fetchone()
        if not row:
            return False
        ranking = json.loads(row[0] or "[]")
        tickets = json.loads(row[1] or "[]")
        if not isinstance(ranking, list) or len(ranking) != 6:
            return False
        valid = set()
        for item in tickets if isinstance(tickets, list) else []:
            ticket = item if isinstance(item, str) else (item or {}).get("ticket")
            if isinstance(ticket, str) and re.fullmatch(r"[1-6]-[1-6]-[1-6]", ticket):
                if len(set(ticket.split("-"))) == 3:
                    valid.add(ticket)
        return bool(valid)
    except Exception as exc:
        logger.warning(
            "MODEL_PREDICTION_COMPLETENESS_CHECK_FAILED model=%s date=%s venue=%s race=%s error=%s",
            model_key, race_date, venue_no, race_no, type(exc).__name__,
        )
        return False


async def _preview_monitor_worker():
    # `running` means the background worker is alive; scan_in_progress is per-cycle.
    preview_monitor_status.update({"running": True, "scan_in_progress": False})
    while True:
        now = datetime.now(_AUTO_TZ)
        date_key = now.strftime("%Y%m%d")
        scan = {
            "venues_checked": 0, "races_checked": 0, "races_listed": 0,
            "skipped_result": 0, "skipped_invalid_deadline": 0,
            "skipped_outside_window": 0, "next_upcoming_deadline": None,
            "predictions_updated": 0, "waiting_preview": 0,
            "new_ai_v2_refreshed": 0, "waiting_course_history": 0,
            "st_complete_races": 0, "st_incomplete_races": 0,
            "errors": [],
        }
        preview_monitor_status.update({
            "running": True, "scan_in_progress": True,
            "scan_started_at": now.isoformat(timespec="seconds"),
            "current_venues_checked": 0, "current_races_checked": 0,
            "current_races_listed": 0, "current_skipped_result": 0,
            "current_skipped_invalid_deadline": 0, "current_skipped_outside_window": 0,
            "current_next_upcoming_deadline": None,
            "current_predictions_saved": 0, "current_waiting_preview": 0,
            "current_new_ai_v2_refreshed": 0, "current_waiting_course_history": 0,
            "current_st_complete_races": 0, "current_st_incomplete_races": 0,
            "current_errors": [],
        })
        try:
            venue_data = await provider.get_today_venues(date_key, force_refresh=False)
            for venue_code, venue_info in (venue_data.get("venues") or {}).items():
                try:
                    venue_no = int(venue_code)
                    if venue_no not in range(1, 25) or str((venue_info or {}).get("status")) == "終了":
                        continue
                    race_list = await provider.get_venue_races(str(venue_no), date_key)
                    scan["venues_checked"] += 1
                    preview_monitor_status["current_venues_checked"] = scan["venues_checked"]
                    listed_races = race_list.get("races") or []
                    scan["races_listed"] += len(listed_races)
                    preview_monitor_status["current_races_listed"] = scan["races_listed"]
                    for item in listed_races:
                        race_no = int(item.get("race_no") or 0)
                        if race_no not in range(1, 13):
                            continue
                        if item.get("has_result"):
                            scan["skipped_result"] += 1
                            preview_monitor_status["current_skipped_result"] = scan["skipped_result"]
                            continue
                        deadline = _parse_race_deadline(item.get("closed_at"), now.date())
                        if deadline is None:
                            scan["skipped_invalid_deadline"] += 1
                            preview_monitor_status["current_skipped_invalid_deadline"] = scan["skipped_invalid_deadline"]
                            continue
                        if deadline <= now:
                            continue
                        if (scan["next_upcoming_deadline"] is None
                                or deadline.isoformat() < scan["next_upcoming_deadline"]):
                            scan["next_upcoming_deadline"] = deadline.isoformat(timespec="seconds")
                            preview_monitor_status["current_next_upcoming_deadline"] = scan["next_upcoming_deadline"]
                        if deadline > now + __import__("datetime").timedelta(minutes=35):
                            scan["skipped_outside_window"] += 1
                            preview_monitor_status["current_skipped_outside_window"] = scan["skipped_outside_window"]
                            continue
                        scan["races_checked"] += 1
                        preview_monitor_status["current_races_checked"] = scan["races_checked"]
                        try:
                            bundle = await provider.get_race_bundle(str(venue_no), race_no,
                                race_date=date_key, force_refresh=False)
                            raw = bundle.get("race") if isinstance(bundle, dict) else None
                            if not isinstance(raw, dict):
                                scan["waiting_preview"] += 1
                                preview_monitor_status["current_waiting_preview"] = scan["waiting_preview"]
                                continue
                            raw["race_date"] = date_key
                            race = Race.model_validate(raw)
                            boats = race.boats
                            # Track merged structured-feed + BOATERS ST availability by race.
                            st_available_count = sum(
                                1 for boat in boats
                                if boat.start_timing is not None and math.isfinite(float(boat.start_timing))
                            )
                            if st_available_count == 6:
                                scan["st_complete_races"] += 1
                                preview_monitor_status["current_st_complete_races"] = scan["st_complete_races"]
                            else:
                                scan["st_incomplete_races"] += 1
                                preview_monitor_status["current_st_incomplete_races"] = scan["st_incomplete_races"]
                            # Require all six exhibition times and ST values; negative F values are valid.
                            if len(boats) != 6 or any(b.exhibition_time is None or b.start_timing is None for b in boats):
                                scan["waiting_preview"] += 1
                                preview_monitor_status["current_waiting_preview"] = scan["waiting_preview"]
                                continue
                            signature = tuple((int(b.boat), b.course_number, b.exhibition_time,
                                b.start_timing, b.weight, b.tilt_adjustment)
                                for b in sorted(boats, key=lambda x: int(x.boat)))
                            key = (date_key, venue_no, race_no)
                            has_complete_saved_st = False
                            has_saved_character_model = False
                            if _preview_monitor_signatures.get(key) == signature:
                                venue_label = str(venue_info.get("name") or venue_info.get("venue_name")
                                    or BOAT_RACE_VENUE_NAMES.get(venue_no)
                                    or BOAT_RACE_VENUE_NAMES.get(str(venue_no)) or f"場{venue_no}")
                                await _ensure_official_course_history(race)
                                if _course_history_evidence_complete(race):
                                    await _notify_ss_rank_if_qualified(date_key, venue_no, race_no, venue_label)
                                # A race is complete only when both independent models have
                                # durable six-boat rankings and valid ticket sets.
                                has_complete_saved_st = await asyncio.to_thread(
                                    _saved_new_ai_v2_has_complete_st, date_key, venue_no, race_no
                                )
                                has_saved_character_model = await asyncio.to_thread(
                                    _saved_model_prediction_has_tickets,
                                    date_key, venue_no, race_no, "krestiva_character"
                                )
                                if has_complete_saved_st:
                                    await asyncio.to_thread(_record_model_prediction_save_status,
                                        date_key, venue_no, race_no, "new_ai_v2", "saved",
                                        "既存の6艇ST順位・有効買い目を確認済み",
                                        {"archive_verified": True, "source": "preview_monitor_backfill"},
                                    )
                                if has_saved_character_model:
                                    await asyncio.to_thread(_record_model_prediction_save_status,
                                        date_key, venue_no, race_no, "krestiva_character", "saved",
                                        "既存の6艇順位・有効買い目を確認済み",
                                        {"archive_verified": True, "source": "preview_monitor_backfill"},
                                    )
                                if has_complete_saved_st and has_saved_character_model:
                                    continue
                                last_new_ai_attempt = float(_preview_monitor_new_ai_retry_at.get(key) or 0.0)
                                if not has_complete_saved_st and time.monotonic() - last_new_ai_attempt < 300.0:
                                    continue
                            _preview_monitor_new_ai_retry_at[key] = time.monotonic()
                            base_ranking = rank_boats(boats)
                            boaters_snapshot, escape_event = await asyncio.to_thread(_boaters_escape_snapshot_for_race, race)
                            ranking, _ = _apply_boaters_escape_adjustment(base_ranking, escape_event)
                            has_signal = bool(ranking) and ranking[0]["score"] != ranking[-1]["score"]
                            scenarios = estimate_race_scenarios(boats, ranking) if has_signal else None
                            heads = [row["boat"] for row in ranking[:2]] if has_signal else []

                            # Compare against the persisted prediction BEFORE overwriting it.
                            # In-memory-only comparison would forget the previous heads after a
                            # Render restart and could send false "changed" notifications.
                            previous_heads = None
                            prediction_existed = False
                            if provider._db_available:
                                try:
                                    def _read_saved_heads():
                                        with provider._db_connect() as db:
                                            return db.execute(
                                                "SELECT heads_json FROM race_predictions WHERE race_date=? AND venue_code=? AND race_no=?",
                                                (date_key, str(venue_no), race_no),
                                            ).fetchone()
                                    saved_row = await asyncio.to_thread(_read_saved_heads)
                                    if saved_row:
                                        prediction_existed = True
                                        previous_heads = json.loads(saved_row[0] or "[]")
                                except Exception as compare_exc:
                                    logger.warning(
                                        "PREVIEW_NOTIFICATION_COMPARE_FAILED date=%s venue=%s race=%s error=%s",
                                        date_key, venue_no, race_no, str(compare_exc)[:160],
                                    )

                            saved_prediction = await asyncio.to_thread(
                                provider.save_race_prediction, race, ranking, scenarios,
                                heads=heads, feature_evidence=_build_feature_evidence(race, ranking),
                                prediction_source="auto",
                            )
                            if not saved_prediction:
                                raise RuntimeError("予想のDB保存に失敗（DB接続・保存処理を確認してください）")
                            await asyncio.to_thread(
                                provider.save_scenario_predictions, race, scenarios, ranking,
                                prediction_source="auto", race_date=date_key,
                            )

                            # Character AI has no course-history dependency. Save it as soon
                            # as the six published exhibition/ST snapshots are available.
                            if not has_saved_character_model:
                                try:
                                    character_ranking = rank_krestiva_character_boats(
                                        boats, (boaters_snapshot or {}).get("events") or []
                                    )
                                    if len(character_ranking) == 6:
                                        character_heads = [int(row["boat"]) for row in character_ranking[:2]]
                                        character_tickets = krestiva_character_tickets(character_ranking)
                                        character_saved = await asyncio.to_thread(
                                            provider.save_model_race_prediction,
                                            date_key, str(venue_no), race_no, "krestiva_character",
                                            character_heads, character_ranking, character_tickets, None,
                                            "auto_independent_krestiva_character_v2_preview_st_complete",
                                            preserve_existing=True,
                                        )
                                        character_verified = bool(character_saved) and await asyncio.to_thread(
                                            _saved_model_prediction_has_tickets,
                                            date_key, venue_no, race_no, "krestiva_character",
                                        )
                                        await asyncio.to_thread(_record_model_prediction_save_status,
                                            date_key, venue_no, race_no, "krestiva_character",
                                            "saved" if character_verified else "save_failed",
                                            "保存済み6艇順位・有効買い目を確認済み" if character_verified
                                            else "保存後の6艇順位・有効買い目を確認できません",
                                            {"archive_verified": character_verified, "source": "preview_monitor"},
                                        )
                                        if not character_verified:
                                            raise RuntimeError("キャラクターAI独立予想の保存確認に失敗しました")
                                        logger.info(
                                            "PREVIEW_CHARACTER_MODEL_SAVED date=%s venue=%s race=%s tickets=%s",
                                            date_key, venue_no, race_no, len(character_tickets),
                                        )
                                    else:
                                        await asyncio.to_thread(_record_model_prediction_save_status,
                                            date_key, venue_no, race_no, "krestiva_character", "waiting_preview",
                                            "展示・STから6艇順位を生成できていません",
                                            {"ranking_count": len(character_ranking), "source": "preview_monitor"},
                                        )
                                        logger.warning(
                                            "PREVIEW_CHARACTER_MODEL_DEFERRED date=%s venue=%s race=%s ranking_count=%s",
                                            date_key, venue_no, race_no, len(character_ranking),
                                        )
                                except Exception as character_exc:
                                    await asyncio.to_thread(_record_model_prediction_save_status,
                                        date_key, venue_no, race_no, "krestiva_character", "save_failed",
                                        type(character_exc).__name__,
                                        {"source": "preview_monitor"},
                                    )
                                    logger.exception(
                                        "PREVIEW_CHARACTER_MODEL_SAVE_FAILED date=%s venue=%s race=%s",
                                        date_key, venue_no, race_no,
                                    )

                            # New AI v2 retains its separate official-course-history gate.
                            # Missing history is not fabricated or silently filled with zero.
                            await _ensure_official_course_history(race)
                            if _course_history_evidence_complete(race):
                                await _notify_ss_rank_if_qualified(
                                    date_key, venue_no, race_no,
                                    str(venue_info.get("name") or venue_info.get("venue_name")
                                        or BOAT_RACE_VENUE_NAMES.get(venue_no)
                                        or BOAT_RACE_VENUE_NAMES.get(str(venue_no)) or f"場{venue_no}")
                                )
                                if not has_complete_saved_st:
                                    independent_ranking = rank_new_ai_boats(
                                        boats, (boaters_snapshot or {}).get("events") or []
                                    )
                                    _attach_course_history_provenance(race, independent_ranking)
                                    if len(independent_ranking) == 6:
                                        independent_heads = [
                                            int(row["boat"]) for row in independent_ranking[:2]
                                        ]
                                        new_ai_saved = await asyncio.to_thread(
                                            provider.save_model_race_prediction,
                                            date_key, str(venue_no), race_no, "new_ai_v2",
                                            independent_heads, independent_ranking,
                                            candidate_tickets(independent_heads), None,
                                            "auto_independent_new_ai_v2_st_complete",
                                            preserve_existing=True,
                                        )
                                        new_ai_verified = bool(new_ai_saved) and await asyncio.to_thread(
                                            _saved_new_ai_v2_has_complete_st, date_key, venue_no, race_no
                                        ) and await asyncio.to_thread(
                                            _saved_model_prediction_has_tickets,
                                            date_key, venue_no, race_no, "new_ai_v2",
                                        )
                                        await asyncio.to_thread(_record_model_prediction_save_status,
                                            date_key, venue_no, race_no, "new_ai_v2",
                                            "saved" if new_ai_verified else "save_failed",
                                            "保存済み6艇ST順位・有効買い目を確認済み" if new_ai_verified
                                            else "保存後の6艇ST順位・有効買い目を確認できません",
                                            {"archive_verified": new_ai_verified, "source": "preview_monitor"},
                                        )
                                        if not new_ai_verified:
                                            raise RuntimeError("ST完備後のnew_ai_v2独立予想保存確認に失敗しました")
                                        scan["new_ai_v2_refreshed"] += 1
                                        preview_monitor_status["current_new_ai_v2_refreshed"] = scan["new_ai_v2_refreshed"]
                                        logger.info(
                                            "PREVIEW_NEW_AI_V2_ST_REFRESHED date=%s venue=%s race=%s st_boats=6",
                                            date_key, venue_no, race_no,
                                        )
                                else:
                                    await asyncio.to_thread(_record_model_prediction_save_status,
                                        date_key, venue_no, race_no, "new_ai_v2", "saved",
                                        "既存の6艇ST順位・有効買い目を確認済み",
                                        {"archive_verified": True, "source": "preview_monitor_backfill"},
                                    )
                            else:
                                await asyncio.to_thread(_record_model_prediction_save_status,
                                    date_key, venue_no, race_no, "new_ai_v2", "waiting_course_history",
                                    "公式コース履歴が未完了のため新AI v2を保留",
                                    {"source": "preview_monitor"},
                                )
                                scan["waiting_course_history"] += 1
                                preview_monitor_status["current_waiting_course_history"] = scan["waiting_course_history"]
                                logger.info(
                                    "PREVIEW_NEW_AI_V2_WAITING_COURSE_HISTORY date=%s venue=%s race=%s",
                                    date_key, venue_no, race_no,
                                )
                            _preview_monitor_signatures[key] = signature
                            _preview_monitor_heads[key] = heads

                            # Suppress rank-only swaps: notify only when the two-boat candidate
                            # membership changes. This avoids noisy alerts for [2, 1] -> [1, 2].
                            if prediction_existed and previous_heads and heads:
                                previous_set = set(previous_heads)
                                current_set = set(heads)
                                added_heads = [h for h in heads if h not in previous_set]
                                removed_heads = [h for h in previous_heads if h not in current_set]
                                if not added_heads and not removed_heads:
                                    if previous_heads != heads:
                                        logger.info(
                                            "PREVIEW_HEAD_RANK_ONLY_CHANGE_SUPPRESSED date=%s venue=%s race=%s previous=%s current=%s",
                                            date_key, venue_no, race_no, previous_heads, heads,
                                        )
                                else:
                                    venue_label = str(
                                        venue_info.get("name")
                                        or venue_info.get("venue_name")
                                        or BOAT_RACE_VENUE_NAMES.get(venue_no)
                                        or BOAT_RACE_VENUE_NAMES.get(str(venue_no))
                                        or f"場{venue_no}"
                                    )
                                    old_label = "・".join(f"{h}号艇" for h in previous_heads)
                                    new_label = "・".join(f"{h}号艇" for h in heads)
                                    added_label = "・".join(f"{h}号艇" for h in added_heads)
                                    removed_label = "・".join(f"{h}号艇" for h in removed_heads)
                                    # Claim this exact candidate transition in the shared database before sending.
                                    # The primary key prevents duplicate pushes across overlapping Render instances.
                                    event_key = "|".join((
                                        date_key, str(venue_no), str(race_no),
                                        ",".join(map(str, previous_heads)),
                                        ",".join(map(str, heads)),
                                    ))
                                    def _claim_head_change_event():
                                        with provider._db_connect() as db:
                                            cur = db.execute(
                                                """INSERT INTO preview_head_notification_events (event_key, created_at)
                                                   VALUES (?, ?) ON CONFLICT(event_key) DO NOTHING""",
                                                (event_key, datetime.now(_AUTO_TZ).isoformat(timespec="seconds")),
                                            )
                                            db.execute(
                                                """INSERT INTO preview_head_notification_events_v2
                                                   (event_key, race_date, venue_code, race_no, venue_name,
                                                    previous_heads_json, heads_json, created_at)
                                                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                                                   ON CONFLICT(event_key) DO NOTHING""",
                                                (event_key, date_key, str(venue_no), race_no, venue_label,
                                                 json.dumps(previous_heads), json.dumps(heads),
                                                 datetime.now(_AUTO_TZ).isoformat(timespec="seconds")),
                                            )
                                            return cur.rowcount == 1
                                    claimed = await asyncio.to_thread(_claim_head_change_event)
                                    if claimed:
                                        await _send_web_push_notification({
                                            "title": f"KRESTIVA AI｜{venue_label} {race_no}R 頭候補入替",
                                            "body": f"候補追加：{added_label}／候補除外：{removed_label}（{old_label} → {new_label}）",
                                            "url": f"/?venue={venue_no}&race={race_no}&date={date_key}",
                                            "tag": f"krestiva-{date_key}-{venue_no}-{race_no}-heads",
                                            "date": date_key, "venue": venue_no, "race": race_no,
                                            "venue_name": venue_label,
                                            "previous_heads": previous_heads, "heads": heads,
                                            "added_heads": added_heads, "removed_heads": removed_heads,
                                        })
                                    else:
                                        logger.info(
                                            "PREVIEW_HEAD_NOTIFICATION_DUPLICATE_SUPPRESSED date=%s venue=%s race=%s old=%s new=%s",
                                            date_key, venue_no, race_no, previous_heads, heads,
                                        )
                            scan["predictions_updated"] += 1
                            preview_monitor_status["current_predictions_saved"] = scan["predictions_updated"]
                            await asyncio.sleep(1.2)
                        except Exception as exc:
                            scan["errors"].append(
                                f"場{venue_no} {race_no}R：{type(exc).__name__}: {str(exc)[:180]}")
                            preview_monitor_status["current_errors"] = scan["errors"][-10:]
                except Exception as exc:
                    scan["errors"].append(
                        f"場{venue_code}：{type(exc).__name__}: {str(exc)[:180]}")
                    preview_monitor_status["current_errors"] = scan["errors"][-10:]
        except Exception as exc:
            scan["errors"].append(
                "全体スキャン：" + type(exc).__name__ + ": " + str(exc)[:220])
            preview_monitor_status["current_errors"] = scan["errors"][-10:]
        finally:
            completed_at = datetime.now(_AUTO_TZ).isoformat(timespec="seconds")
            preview_monitor_status.update({
                "running": True, "scan_in_progress": False,
                "next_scan_at": (datetime.now(_AUTO_TZ) + __import__("datetime").timedelta(seconds=60)).isoformat(timespec="seconds"),
                "last_scan_at": now.isoformat(timespec="seconds"),
                "last_scan_completed_at": completed_at,
                "venues_checked": scan["venues_checked"],
                "races_checked": scan["races_checked"],
                "races_listed": scan["races_listed"],
                "skipped_result": scan["skipped_result"],
                "skipped_invalid_deadline": scan["skipped_invalid_deadline"],
                "skipped_outside_window": scan["skipped_outside_window"],
                "next_upcoming_deadline": scan["next_upcoming_deadline"],
                "predictions_updated": scan["predictions_updated"],
                "waiting_preview": scan["waiting_preview"],
                "errors": scan["errors"][-20:],
                "total_scans": int(preview_monitor_status.get("total_scans") or 0) + 1,
                "total_venues_checked": int(preview_monitor_status.get("total_venues_checked") or 0) + scan["venues_checked"],
                "total_races_checked": int(preview_monitor_status.get("total_races_checked") or 0) + scan["races_checked"],
                "total_predictions_saved": int(preview_monitor_status.get("total_predictions_saved") or 0) + scan["predictions_updated"],
                "total_waiting_preview": int(preview_monitor_status.get("total_waiting_preview") or 0) + scan["waiting_preview"],
                "new_ai_v2_refreshed": scan["new_ai_v2_refreshed"],
                "waiting_course_history": scan["waiting_course_history"],
                "total_new_ai_v2_refreshed": int(preview_monitor_status.get("total_new_ai_v2_refreshed") or 0) + scan["new_ai_v2_refreshed"],
                "total_waiting_course_history": int(preview_monitor_status.get("total_waiting_course_history") or 0) + scan["waiting_course_history"],
                "st_complete_races": scan["st_complete_races"],
                "st_incomplete_races": scan["st_incomplete_races"],
                "total_st_complete_races": int(preview_monitor_status.get("total_st_complete_races") or 0) + scan["st_complete_races"],
                "total_st_incomplete_races": int(preview_monitor_status.get("total_st_incomplete_races") or 0) + scan["st_incomplete_races"],
            })
        await asyncio.sleep(60)

@app.on_event("startup")
async def start_preview_monitor_worker():
    global _preview_monitor_task
    try:
        await asyncio.to_thread(_init_web_push_storage)
    except Exception as exc:
        logger.warning("WEB_PUSH_STORAGE_INIT_FAILED error=%s", str(exc)[:180])
    try:
        await asyncio.to_thread(_init_model_prediction_save_status_storage)
    except Exception as exc:
        logger.warning("MODEL_SAVE_STATUS_STORAGE_INIT_FAILED error=%s", str(exc)[:180])
    if _preview_monitor_task is None or _preview_monitor_task.done():
        _preview_monitor_task = asyncio.create_task(_preview_monitor_worker())


@app.on_event("shutdown")
async def stop_preview_monitor_worker():
    global _preview_monitor_task
    if _preview_monitor_task and not _preview_monitor_task.done():
        _preview_monitor_task.cancel()
        try:
            await _preview_monitor_task
        except asyncio.CancelledError:
            pass
    _preview_monitor_task = None
    preview_monitor_status.update({"running": False, "scan_in_progress": False, "next_scan_at": None})


# Short-lived in-memory bridge for odds copied from the user's real Safari session.
# User-requested mode: Userscript is the only live odds source; the cloud worker cannot
# reuse Safari cookies and must not generate misleading failed-capture noise.

safari_odds_cache: dict[tuple[str, int, int], dict] = {}
safari_odds_persistence_status: dict[tuple[str, int, int], dict] = {}
# Reuse the same venue/day race schedule across consecutive 10m/5m Safari captures.
_safari_venue_races_cache: dict[tuple[str, int], dict] = {}
odds_watchlist: dict[tuple[str, int, int], dict] = {}
background_odds_cache: dict[tuple[str, int, int], dict] = {}
odds_watch_task: asyncio.Task | None = None
_official_odds_metadata_baselines: dict[tuple[str, int, int], str] = {}
_official_odds_closed_keys: set[tuple[str, int, int]] = set()
_official_odds_closed_date: str | None = None
_official_odds_change_watch_status = {"running": False, "last_scan_at": None, "last_change_at": None, "checked": 0, "updated": 0, "failed": 0, "last_error": None}
official_odds_change_watch_task: asyncio.Task | None = None
_odds_worker_status = {
    "running": False, "started_at": None, "last_scan_at": None,
    "last_success_at": None, "last_error": None, "scan_count": 0,
    "attempted": 0, "saved": 0, "failed": 0, "current_race": None,
    "last_result": None, "next_sleep_seconds": None,
}


# Apify Free-plan budget guard. Keep a safety reserve and fail closed if usage cannot be verified.
_APIFY_FREE_STOP_USD = 4.50
_APIFY_BUDGET_STATUS = {
    "enabled": True, "stopped": False, "stop_threshold_usd": _APIFY_FREE_STOP_USD,
    "monthly_usage_usd": None, "monthly_limit_usd": None, "remaining_to_stop_usd": None,
    "last_checked_at": None, "last_error": None, "notified": False,
}
_APIFY_BUDGET_CHECK_LOCK = asyncio.Lock()
_APIFY_ACTOR_RUN_LOCK = asyncio.Lock()
_APIFY_BUDGET_LAST_CHECK_MONOTONIC = 0.0

async def _check_apify_free_budget(force: bool = False):
    """Verify Apify account usage before paid Actor execution; stop at $4.50 or fail closed."""
    global _APIFY_BUDGET_LAST_CHECK_MONOTONIC
    if _APIFY_BUDGET_STATUS.get("stopped"):
        raise HTTPException(status_code=429, detail="Apify無料枠の安全上限に達したため自動取得を停止しました。")
    async with _APIFY_BUDGET_CHECK_LOCK:
        now_mono = time.monotonic()
        if not force and _APIFY_BUDGET_STATUS.get("monthly_usage_usd") is not None and now_mono - _APIFY_BUDGET_LAST_CHECK_MONOTONIC < 2:
            return dict(_APIFY_BUDGET_STATUS)
        token = os.getenv("APIFY_API_TOKEN", "").strip()
        if not token:
            _APIFY_BUDGET_STATUS["last_error"] = "APIFY_API_TOKEN未設定"
            raise HTTPException(status_code=503, detail="Apify利用額を確認できないため取得を停止しました。")
        try:
            import httpx
            async with httpx.AsyncClient(timeout=httpx.Timeout(12.0, connect=5.0)) as client:
                response = await client.get(
                    "https://api.apify.com/v2/users/me/limits",
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                )
                response.raise_for_status()
                payload = response.json().get("data") or {}
            current = payload.get("current") or {}
            limits = payload.get("limits") or {}
            usage = float(current.get("monthlyUsageUsd"))
            limit = float(limits.get("maxMonthlyUsageUsd"))
            _APIFY_BUDGET_LAST_CHECK_MONOTONIC = time.monotonic()
            _APIFY_BUDGET_STATUS.update({
                "monthly_usage_usd": round(usage, 4), "monthly_limit_usd": round(limit, 4),
                "remaining_to_stop_usd": round(max(0.0, _APIFY_FREE_STOP_USD - usage), 4),
                "last_checked_at": datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds"),
                "last_error": None,
            })
        except Exception as exc:
            _APIFY_BUDGET_STATUS["last_error"] = f"{type(exc).__name__}: {str(exc)[:180]}"
            logger.warning("APIFY_FREE_BUDGET_CHECK_FAILED error=%s", _APIFY_BUDGET_STATUS["last_error"])
            raise HTTPException(status_code=503, detail="Apify利用額の確認に失敗したため、安全のため取得を停止しました。") from exc

        if usage >= min(_APIFY_FREE_STOP_USD, limit):
            _APIFY_BUDGET_STATUS["stopped"] = True
            _APIFY_BUDGET_STATUS["enabled"] = False
            _APIFY_BUDGET_STATUS["remaining_to_stop_usd"] = 0.0
            if not _APIFY_BUDGET_STATUS.get("notified"):
                _APIFY_BUDGET_STATUS["notified"] = True
                await _send_web_push_notification({
                    "title": "KRESTIVA AI：Apify無料枠の安全上限",
                    "body": f"Apify利用額が${usage:.2f}に達したため、自動取得を停止しました。追加課金を避けるため再開していません。",
                    "tag": "krestiva-apify-free-budget-stop",
                    "url": "/",
                })
            logger.warning("APIFY_FREE_BUDGET_STOPPED usage_usd=%.4f limit_usd=%.4f", usage, limit)
            raise HTTPException(status_code=429, detail="Apify無料枠の安全上限（$4.50）に達したため自動取得を停止しました。")
        return dict(_APIFY_BUDGET_STATUS)


@app.get("/api/odds/apify-budget/status")
async def get_apify_budget_status():
    try:
        await _check_apify_free_budget(force=True)
    except HTTPException:
        pass
    return dict(_APIFY_BUDGET_STATUS)


async def _fetch_apify_full_trifecta_odds(race_date: str, venue_no: int, race_no: int):
    """Fetch and strictly validate one full 120-combination market from the configured Apify Actor."""
    api_token = os.getenv("APIFY_API_TOKEN", "").strip()
    # Canonical Actor ID for the configured Japan Boat Racing Data actor.
    actor_id = "jpopendata~japan-boatrace"
    actor_input = {
        "mode": "odds",
        "date": f"{race_date[:4]}-{race_date[4:6]}-{race_date[6:]}",
        "stadium": f"{venue_no:02d}",
        "raceNo": race_no,
    }
    apify_stage = "actor_request"
    apify_response = None
    try:
        import httpx
        async with httpx.AsyncClient(timeout=httpx.Timeout(240.0, connect=20.0), follow_redirects=True) as client:
            # Serialize the full paid Actor run and refresh account usage immediately before each run.
            # This prevents parallel requests in this process from spending against one stale snapshot.
            async with _APIFY_ACTOR_RUN_LOCK:
                await _check_apify_free_budget(force=True)
                apify_response = await client.post(
                    f"https://api.apify.com/v2/acts/{actor_id}/run-sync-get-dataset-items",
                    params={"maxTotalChargeUsd": "0.01"},
                    headers={"Authorization": f"Bearer {api_token}", "Accept": "application/json"},
                    json=actor_input,
                )
                apify_response.raise_for_status()
            apify_stage = "parse_dataset"
            dataset = apify_response.json()
    except httpx.HTTPStatusError as exc:
        upstream = exc.response
        upstream_text = (upstream.text or "").strip().replace("\\n", " ")[:1200]
        request_id = upstream.headers.get("x-apify-request-id") or upstream.headers.get("x-request-id") or "不明"
        logger.warning(
            "APIFY_ODDS_HTTP_ERROR actor=%s date=%s venue=%s race=%s status=%s request_id=%s body=%s",
            actor_id, race_date, venue_no, race_no, upstream.status_code, request_id, upstream_text[:500],
        )
        raise HTTPException(
            status_code=502,
            detail=f"Apify上流HTTPエラー（段階: {apify_stage} / HTTP {upstream.status_code} / Request ID: {request_id}）。応答: {upstream_text or '本文なし'}",
        ) from exc
    except httpx.TimeoutException as exc:
        logger.warning("APIFY_ODDS_TIMEOUT actor=%s date=%s venue=%s race=%s error=%s",
                       actor_id, race_date, venue_no, race_no, type(exc).__name__)
        raise HTTPException(status_code=504, detail=f"Apifyタイムアウト（段階: {apify_stage} / 240秒）。Actorの実行時間または応答待ちを確認してください。") from exc
    except Exception as exc:
        logger.exception("APIFY_ODDS_FETCH_FAILED actor=%s date=%s venue=%s race=%s stage=%s",
                         actor_id, race_date, venue_no, race_no, apify_stage)
        raise HTTPException(status_code=502, detail=f"Apify取得エラー（段階: {apify_stage} / {type(exc).__name__}: {str(exc)[:500]}）") from exc
    if not isinstance(dataset, list) or len(dataset) != 1:
        actual_count = len(dataset) if isinstance(dataset, list) else "配列ではない"
        run_id = apify_response.headers.get("x-apify-run-id", "不明") if apify_response else "不明"
        dataset_id = apify_response.headers.get("x-apify-dataset-id", "不明") if apify_response else "不明"
        logger.warning("APIFY_ODDS_DATASET_SHAPE actor=%s date=%s venue=%s race=%s count=%s run_id=%s dataset_id=%s",
                       actor_id, race_date, venue_no, race_no, actual_count, run_id, dataset_id)
        raise HTTPException(
            status_code=502,
            detail=f"Apify返却データ不正（段階: dataset_validation / 期待: 1件 / 実際: {actual_count} / Run ID: {run_id} / Dataset ID: {dataset_id}）。Actor入力と対象レースの公開状況を確認してください。",
        )
    apify_stage = "normalize_odds"
    odds = _normalize_apify_trifecta_odds(
        dataset[0], expected_date=race_date, expected_venue=venue_no, expected_race=race_no
    )
    captured_at = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
    return {
        "odds": odds,
        "scratched_boats": [],
        "source": "Apify Japan Boat Racing Data",
        "fetched_at": captured_at,
        "live_fetched_at": captured_at,
        "odds_phase": "live",
        "apify_items": 1,
    }


async def _all_today_venues_finished(race_date: str) -> tuple[bool, int, int]:
    """Return true only when the official daily venue feed lists venues and every one is finished."""
    schedule = await provider.get_today_venues(race_date, force_refresh=False)
    venues = schedule.get("venues") or {}
    if not venues:
        return False, 0, 0
    finished = sum(1 for info in venues.values() if str((info or {}).get("status") or "") == "終了")
    return finished == len(venues), finished, len(venues)


def _seconds_until_next_jst_day(now: datetime) -> int:
    tomorrow = (now + timedelta(days=1)).date()
    next_midnight = datetime.combine(tomorrow, datetime.min.time(), tzinfo=ZoneInfo("Asia/Tokyo"))
    return max(60, int((next_midnight - now).total_seconds()) + 5)

def _seconds_until_next_odds_start_jst(now: datetime) -> int:
    """Return seconds until the next daily 07:45 JST odds-worker start."""
    start_today = datetime.combine(now.date(), datetime.min.time(), tzinfo=ZoneInfo("Asia/Tokyo")).replace(
        hour=7, minute=45
    )
    next_start = start_today if now < start_today else start_today + timedelta(days=1)
    return max(1, int((next_start - now).total_seconds()))


def _official_odds_watch_close_reason(closing_market, closing_expected):
    """Close an odds watch only after a complete closing market is persisted."""
    if isinstance(closing_market, dict) and closing_expected > 0 and len(closing_market) == closing_expected:
        return "complete_closing_snapshot"
    return None


async def _official_odds_metadata_watch_worker():
    """Check saved watchlist against official update-time metadata once per minute."""
    _official_odds_change_watch_status.update({
        "running": True, "last_error": None,
    })
    logger.info(
        "OFFICIAL_ODDS_CHANGE_WATCH_STARTED interval=60s source=official_metadata instance=%s pid=%s",
        os.getenv("RENDER_INSTANCE_ID", "unknown"), os.getpid(),
    )
    global _official_odds_closed_date
    while True:
        scan_started = datetime.now(ZoneInfo("Asia/Tokyo"))
        today = scan_started.strftime("%Y%m%d")
        scan_had_error = False
        watch_count = 0
        scan_failed = 0
        if _official_odds_closed_date != today:
            _official_odds_closed_keys.clear()
            _official_odds_closed_date = today
        _official_odds_change_watch_status["last_scan_at"] = scan_started.isoformat(timespec="seconds")
        try:
            if not getattr(provider, "_db_available", False):
                raise RuntimeError("永続DBが利用できません")
            all_finished, finished_venues, total_venues = await _all_today_venues_finished(today)
            # Even after every venue is marked finished, retain the watchlist:
            # races without a persisted complete closing market still need one final
            # official fetch. The per-race loop below removes each watch only after
            # its closing snapshot and history have both been saved successfully.
            _official_odds_change_watch_status.update({
                "running": True, "all_venues_finished": bool(all_finished),
                "finished_date": today if all_finished else None,
            })
            schedule = await provider.get_today_venues(today, force_refresh=False)
            race_deadlines = {}
            for venue_key, venue_data in (schedule.get("venues") or {}).items():
                for race_key, deadline_value in (venue_data.get("race_deadlines") or {}).items():
                    try:
                        deadline = datetime.fromisoformat(str(deadline_value))
                        if deadline.tzinfo is None:
                            deadline = deadline.replace(tzinfo=ZoneInfo("Asia/Tokyo"))
                        race_deadlines[(today, int(venue_key), int(race_key))] = deadline.astimezone(ZoneInfo("Asia/Tokyo"))
                    except (TypeError, ValueError):
                        continue
            watches = await asyncio.to_thread(provider.load_odds_watches, today)
            watch_count = len(watches)
            logger.info(
                "OFFICIAL_ODDS_CHANGE_WATCH_SCAN_BEGIN instance=%s pid=%s watches=%s",
                os.getenv("RENDER_INSTANCE_ID", "unknown"), os.getpid(), watch_count,
            )
            for watch in watches:
                venue_no = int(watch.get("venue") or 0)
                race_no = int(watch.get("race_no") or 0)
                heads = watch.get("heads") or [1, 2, 3, 4, 5, 6]
                if venue_no not in range(1, 25) or race_no not in range(1, 13):
                    continue
                key = (today, venue_no, race_no)
                if key in _official_odds_closed_keys:
                    continue
                # A complete persisted closing market is terminal: never poll official odds again.
                saved_snapshot = await asyncio.to_thread(
                    provider.get_odds_snapshot, today, venue_no, race_no
                )
                saved_snapshot = saved_snapshot if isinstance(saved_snapshot, dict) else {}
                closing_market = saved_snapshot.get("closing_odds") or (
                    saved_snapshot.get("odds", {}) if saved_snapshot.get("odds_phase") == "closing" else {}
                )
                closing_scratched = {
                    int(value) for value in (
                        saved_snapshot.get("closing_scratched_boats")
                        or saved_snapshot.get("scratched_boats") or []
                    ) if str(value).isdigit() and 1 <= int(value) <= 6
                }
                closing_expected = sum(
                    1 for a in range(1, 7) for b in range(1, 7) for c in range(1, 7)
                    if a != b and a != c and b != c
                    and not ({a, b, c} & closing_scratched)
                )
                close_reason = _official_odds_watch_close_reason(
                    closing_market, closing_expected
                )
                if close_reason:
                    _official_odds_closed_keys.add(key)
                    _official_odds_metadata_baselines.pop(key, None)
                    await asyncio.to_thread(provider.delete_odds_watch, today, venue_no, race_no)
                    if close_reason == "complete_closing_snapshot":
                        logger.info(
                            "OFFICIAL_ODDS_CHANGE_WATCH_CLOSED venue=%02d race=%s reason=%s count=%s",
                            venue_no, race_no, close_reason, len(closing_market),
                        )
                    else:
                        logger.info(
                            "OFFICIAL_ODDS_CHANGE_WATCH_CLOSED venue=%02d race=%s reason=%s deadline=%s",
                            venue_no, race_no, close_reason, deadline.isoformat(timespec="minutes"),
                        )
                    continue
                url = f"https://www.boatrace.jp/owpc/pc/race/odds3t?rno={race_no}&jcd={venue_no:02d}&hd={today}"
                stage = "metadata_fetch"
                try:
                    # Reuse the same keep-alive pool as official full-market retrieval.
                    client = await _get_official_odds_client()
                    response = await fetch_official_odds_metadata_response(
                        client, url, timeout=httpx.Timeout(15.0, connect=5.0), max_attempts=2,
                    )
                    stage = "metadata_parse"
                    metadata = parse_official_odds_metadata(response.text, today)
                    observed_at = metadata.get("race_odds_at")
                    _official_odds_change_watch_status["checked"] += 1
                    if metadata.get("odds_status") == "締切時":
                        # Keep the watch active until the full closing market is
                        # re-fetched, validated, and durably saved by the shared path.
                        closing_result = await official_odds(str(venue_no), race_no)
                        closing_persistence = (
                            closing_result.get("snapshot_persistence", {})
                            if isinstance(closing_result, dict) else {}
                        )
                        if closing_persistence.get("snapshot_saved") and closing_persistence.get("history_saved"):
                            _official_odds_closed_keys.add(key)
                            _official_odds_metadata_baselines.pop(key, None)
                            await asyncio.to_thread(provider.delete_odds_watch, today, venue_no, race_no)
                            logger.info(
                                "OFFICIAL_ODDS_CHANGE_WATCH_CLOSED venue=%02d race=%s reason=closing_snapshot_persisted_by_watch",
                                venue_no, race_no,
                            )
                        else:
                            logger.warning(
                                "OFFICIAL_ODDS_CHANGE_WATCH_CLOSING_SAVE_PENDING venue=%02d race=%s phase=%s reason=%s",
                                venue_no, race_no,
                                closing_persistence.get("phase", "unknown"),
                                str(closing_persistence.get("reason") or "closing persistence not confirmed")[:300],
                            )
                        continue
                    if not observed_at:
                        logger.info("OFFICIAL_ODDS_METADATA_UNAVAILABLE venue=%02d race=%s", venue_no, race_no)
                        continue
                    previous = _official_odds_metadata_baselines.get(key)
                    if previous is None:
                        saved = await asyncio.to_thread(provider.get_odds_snapshot, today, venue_no, race_no)
                        saved_observed = (saved or {}).get("race_odds_at") if isinstance(saved, dict) else None
                        _official_odds_metadata_baselines[key] = str(saved_observed or observed_at)
                        previous = _official_odds_metadata_baselines[key]
                        logger.info("OFFICIAL_ODDS_METADATA_BASELINE venue=%02d race=%s observed_at=%s saved_baseline=%s", venue_no, race_no, observed_at, bool(saved_observed))
                        if observed_at == previous:
                            continue
                    if observed_at == previous:
                        continue
                    # Advance baseline only after a complete official market is safely persisted.
                    stage = "full_market_fetch"
                    snapshot = await fetch_candidate_trifecta_odds(
                        str(venue_no), race_no, heads, timeout=12.0,
                        allow_official=True, allow_boaters=False, full_market=True,
                    )
                    odds = snapshot.get("odds") or {}
                    source = str(snapshot.get("source") or "")
                    scratched = {
                        int(value) for value in (snapshot.get("scratched_boats") or [])
                        if str(value).isdigit() and 1 <= int(value) <= 6
                    }
                    expected = sum(
                        1 for a in range(1, 7) for b in range(1, 7) for c in range(1, 7)
                        if a != b and a != c and b != c and not ({a, b, c} & scratched)
                    )
                    if not source.startswith("BOAT RACE公式サイト") or len(odds) != expected:
                        raise RuntimeError(f"公式120点検証失敗: source={source or '不明'} count={len(odds)}/{expected}")
                    captured_at = snapshot.get("fetched_at") or datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
                    payload = {
                        **snapshot, "odds_phase": "live", "capture_phase": "live",
                        "live_odds": odds, "live_fetched_at": captured_at,
                        "race_odds_at": observed_at, "race_odds_time_kind": "official_update_time",
                        "official_update_detected_at": datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds"),
                        "capture_reason": "official_update_time_changed",
                    }
                    stage = "snapshot_save"
                    if not await asyncio.to_thread(provider.save_odds_snapshot, today, venue_no, race_no, payload):
                        raise RuntimeError("公式オッズ最新スナップショット保存失敗")
                    stage = "history_save"
                    if not await asyncio.to_thread(provider.save_odds_snapshot_history, today, venue_no, race_no, payload):
                        raise RuntimeError("公式オッズ履歴保存失敗")
                    stage = "success_status_save"
                    await asyncio.to_thread(
                        provider.record_odds_update,
                        today, venue_no, race_no, source="BOAT RACE公式サイト（更新時刻変化検知）",
                        success=True, odds_count=len(odds), observed_at=captured_at,
                    )
                    _official_odds_metadata_baselines[key] = observed_at
                    _official_odds_change_watch_status["updated"] += 1
                    _official_odds_change_watch_status["last_change_at"] = captured_at
                    logger.info("OFFICIAL_ODDS_CHANGE_CAPTURED venue=%02d race=%s count=%s observed_at=%s", venue_no, race_no, len(odds), observed_at)
                except asyncio.CancelledError:
                    raise
                except Exception as race_exc:
                    scan_had_error = True
                    scan_failed += 1
                    _official_odds_change_watch_status["failed"] += 1
                    _official_odds_change_watch_status["last_error"] = f"{stage}: {type(race_exc).__name__}: {str(race_exc)[:1800]}"
                    await asyncio.to_thread(
                        provider.record_odds_update,
                        today, venue_no, race_no, source="BOAT RACE公式サイト（更新時刻監視）",
                        success=False, error=_official_odds_change_watch_status["last_error"],
                    )
                    logger.warning("OFFICIAL_ODDS_CHANGE_WATCH_FAILED venue=%02d race=%s stage=%s error=%s", venue_no, race_no, stage, _official_odds_change_watch_status["last_error"])
            # Drop in-memory baselines for watches no longer registered.
            active_keys = {(today, int(w.get("venue") or 0), int(w.get("race_no") or 0)) for w in watches}
            for stale_key in list(_official_odds_metadata_baselines):
                if stale_key[0] != today or stale_key not in active_keys:
                    _official_odds_metadata_baselines.pop(stale_key, None)
            if all_finished:
                # Stop only when every unfinished closing capture has been persisted
                # and its watch removed. Failed or incomplete final captures remain
                # registered and are retried on the next scan.
                remaining_watches = await asyncio.to_thread(provider.load_odds_watches, today)
                if not remaining_watches:
                    _official_odds_change_watch_status.update({
                        "running": False, "all_venues_finished": True, "finished_date": today,
                    })
                    logger.info(
                        "OFFICIAL_ODDS_CHANGE_WATCH_STOPPED_ALL_VENUES_FINISHED date=%s venues=%s",
                        today, total_venues,
                    )
                    await asyncio.sleep(_seconds_until_next_jst_day(scan_started))
                    _official_odds_change_watch_status.update({"running": True, "all_venues_finished": False})
                    continue
                logger.warning(
                    "OFFICIAL_ODDS_CHANGE_WATCH_FINAL_CAPTURE_PENDING date=%s venues=%s remaining_watches=%s",
                    today, total_venues, len(remaining_watches),
                )
            if not scan_had_error:
                _official_odds_change_watch_status["last_error"] = None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _official_odds_change_watch_status["last_error"] = f"{type(exc).__name__}: {str(exc)[:220]}"
            logger.exception("OFFICIAL_ODDS_CHANGE_WATCH_SCAN_FAILED")
        elapsed = (datetime.now(ZoneInfo("Asia/Tokyo")) - scan_started).total_seconds()
        logger.info(
            "OFFICIAL_ODDS_CHANGE_WATCH_SCAN_END instance=%s pid=%s watches=%s failed=%s elapsed_seconds=%.3f",
            os.getenv("RENDER_INSTANCE_ID", "unknown"), os.getpid(), watch_count, scan_failed, elapsed,
        )
        await asyncio.sleep(max(5, 60 - elapsed))


async def _background_odds_worker():
    """Server-side scheduled odds captures at T-10 and T-5 for every saved prediction."""
    captured_targets: set[tuple[str, int, int, int]] = set()

    def _read_existing_odds_history(today_value, venue_value, race_value):
        if not getattr(provider, "_db_available", False):
            return []
        with provider._db_connect() as history_db:
            return history_db.execute(
                """SELECT payload_json FROM race_odds_snapshot_history
                   WHERE race_date=? AND venue_code=? AND race_no=?
                   ORDER BY captured_at DESC, id DESC""",
                (today_value, f"{venue_value:02d}", race_value)
            ).fetchall()

    def _save_scheduled_odds(today_value, venue_value, race_value, snapshot_value, target_value, odds_count_value, captured_value):
        if not provider.save_odds_snapshot(today_value, venue_value, race_value, snapshot_value):
            raise RuntimeError("オッズスナップショット保存失敗")
        if not provider.save_odds_snapshot_history(today_value, venue_value, race_value, snapshot_value):
            raise RuntimeError("オッズ履歴保存失敗")
        provider.record_odds_update(
            today_value, venue_value, race_value,
            source=f"サーバー自動取得（締切{target_value}分前目標）",
            success=True, odds_count=odds_count_value, observed_at=captured_value
        )

    def _record_scheduled_odds_failure(today_value, venue_value, race_value, target_value, error_value):
        provider.record_odds_update(
            today_value, venue_value, race_value,
            source=f"サーバー自動取得（締切{target_value}分前目標）",
            success=False, error=error_value
        )
    _odds_worker_status.update({
        "running": True, "started_at": datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds"),
        "last_error": None, "current_race": None,
    })
    logger.info(
        "SCHEDULED_ODDS_WORKER_INSTANCE_STARTED instance=%s pid=%s targets=T-10,T-5",
        os.getenv("RENDER_INSTANCE_ID", "unknown"), os.getpid(),
    )
    while True:
        now = datetime.now(ZoneInfo("Asia/Tokyo"))
        seconds_until_start = _seconds_until_next_odds_start_jst(now) if now.hour < 7 or (now.hour == 7 and now.minute < 45) else 0
        if seconds_until_start:
            _odds_worker_status.update({
                "running": True, "current_race": None,
                "next_sleep_seconds": seconds_until_start,
                "last_error": None,
            })
            logger.info("SCHEDULED_ODDS_WORKER_WAITING_FOR_START start=07:45 JST sleep=%ss", seconds_until_start)
            await asyncio.sleep(seconds_until_start)
            continue
        _odds_worker_status["last_scan_at"] = now.isoformat(timespec="seconds")
        _odds_worker_status["scan_count"] += 1
        today = now.strftime("%Y%m%d")
        scan_sleep = 300
        logger.info(
            "SCHEDULED_ODDS_SCAN_BEGIN date=%s instance=%s pid=%s scan_count=%s",
            today, os.getenv("RENDER_INSTANCE_ID", "unknown"), os.getpid(),
            _odds_worker_status["scan_count"],
        )
        try:
            # Reuse the date-scoped feed cache during the 30-second odds scan. The upstream
            # JSON changes only periodically; forcing a full download on every pass
            # needlessly parses a large nationwide payload and stalls the event loop.
            venue_data = await provider.get_today_venues(today, force_refresh=False)
            venue_statuses = list((venue_data.get("venues") or {}).values())
            if venue_statuses and all(str((item or {}).get("status") or "") == "終了" for item in venue_statuses):
                _odds_worker_status.update({"running": False, "current_race": None, "next_sleep_seconds": None})
                logger.info("SCHEDULED_ODDS_WORKER_STOPPED_ALL_VENUES_FINISHED date=%s venues=%s", today, len(venue_statuses))
                seconds_until_next_start = _seconds_until_next_odds_start_jst(now)
                _odds_worker_status.update({"running": False, "next_sleep_seconds": seconds_until_next_start})
                logger.info("SCHEDULED_ODDS_WORKER_WAITING_FOR_NEXT_DAY start=07:45 JST sleep=%ss", seconds_until_next_start)
                await asyncio.sleep(seconds_until_next_start)
                _odds_worker_status.update({"running": True, "next_sleep_seconds": 300})
                captured_targets.clear()
                continue
            # Sort venues by their next scheduled cutoff so the nearest deadline
            # is processed first, regardless of feed ordering.
            def _venue_cutoff_sort_key(item):
                parsed = _parse_race_deadline((item[1] or {}).get("current_deadline"), now.date())
                return parsed.timestamp() if parsed else float("inf")

            ordered_venues = sorted(
                (venue_data.get("venues") or {}).items(),
                key=_venue_cutoff_sort_key,
            )
            # Keep the worker dormant outside the useful pre-race window. The
            # schedule endpoint exposes the next upcoming cutoff per venue.
            upcoming_deadlines = []
            for info in (venue_data.get("venues") or {}).values():
                raw_deadline = (info or {}).get("current_deadline")
                if not raw_deadline:
                    continue
                parsed_deadline = _parse_race_deadline(raw_deadline, now.date())
                if parsed_deadline and parsed_deadline > now:
                    upcoming_deadlines.append(parsed_deadline)
            nearest_deadline = min(upcoming_deadlines) if upcoming_deadlines else None
            seconds_to_next = (nearest_deadline - now).total_seconds() if nearest_deadline else None
            if seconds_to_next is None:
                _odds_worker_status.update({"current_race": None, "next_sleep_seconds": 300})
                logger.info("ODDS_WORKER_IDLE date=%s reason=no_upcoming_races sleep=300s", today)
                await asyncio.sleep(300)
                continue
            if seconds_to_next > 11 * 60:
                # Wake shortly before the T-10 capture window; avoid repeatedly
                # fetching every venue's race table during closed hours.
                scan_sleep = min(300, max(30, int(seconds_to_next - 11 * 60)))
                _odds_worker_status.update({"current_race": None, "next_sleep_seconds": scan_sleep})
                logger.info("ODDS_WORKER_IDLE date=%s next_cutoff=%s sleep=%ss",
                            today, nearest_deadline.isoformat(timespec="minutes"), scan_sleep)
                await asyncio.sleep(scan_sleep)
                continue
            scan_sleep = 30
            audit = await asyncio.to_thread(provider.get_prediction_audit, 288, today)
            predictions = {
                (str(item.get("venue_code")).zfill(2), int(item.get("race_no") or 0)): item
                for item in (audit.get("items") or [])
                if item.get("predicted_heads") and item.get("state") in ("not_started", "waiting_result")
            }
            for venue_code, venue_info in ordered_venues:
                try:
                    venue_no = int(venue_code)
                    if venue_no not in range(1, 25) or str((venue_info or {}).get("status")) == "終了":
                        continue
                    venue_deadline = _parse_race_deadline((venue_info or {}).get("current_deadline"), now.date())
                    if venue_deadline is None or (venue_deadline - now).total_seconds() > 11 * 60:
                        continue
                    race_list = await provider.get_venue_races(str(venue_no), today)
                    # Process each venue's earliest cutoff first as well.
                    def _race_cutoff_sort_key(item):
                        parsed = _parse_race_deadline((item or {}).get("closed_at"), now.date())
                        return parsed.timestamp() if parsed else float("inf")

                    ordered_races = sorted(
                        (race_list.get("races") or []),
                        key=_race_cutoff_sort_key,
                    )
                    for race in ordered_races:
                        race_no = int(race.get("race_no") or 0)
                        if race_no not in range(1, 13) or race.get("has_result"):
                            continue
                        prediction = predictions.get((str(venue_no).zfill(2), race_no))
                        if not prediction:
                            continue
                        deadline = _parse_race_deadline(race.get("closed_at"), now.date())
                        if deadline is None:
                            continue
                        seconds_left = (deadline - now).total_seconds()
                        if seconds_left <= 0 or seconds_left > 11 * 60:
                            continue
                        # Capture a T-10 backup first, then replace it with the preferred
                        # T-5 snapshot when that window is reached. If T-5 fails, the
                        # previously persisted T-10 snapshot remains available.
                        target = 10 if 8 * 60 <= seconds_left <= 12 * 60 else (
                            5 if 3 * 60 <= seconds_left <= 7 * 60 else None
                        )
                        if target is None:
                            continue
                        key = (today, venue_no, race_no, target)
                        if key in captured_targets:
                            continue
                        # Persisted dedupe: after a restart or repeated scan, do not
                        # fetch the same T-10/T-5 window again if a complete snapshot
                        # for that target is already in history. Failed attempts remain retryable.
                        try:
                            existing_rows = await asyncio.to_thread(
                                _read_existing_odds_history, today, venue_no, race_no
                            )
                        except Exception as history_exc:
                            logger.warning(
                                "ODDS_DEDUPE_HISTORY_READ_FAILED venue=%s race=%s target=%s error=%s",
                                venue_no, race_no, target, str(history_exc)[:180]
                            )
                            existing_rows = []
                        already_saved_target = False
                        for existing_row in existing_rows:
                            try:
                                existing_payload = json.loads(existing_row[0] or "{}")
                                existing_target = existing_payload.get("capture_target_minutes")
                                existing_odds = existing_payload.get("odds") or existing_payload.get("live_odds") or {}
                                if str(existing_target) == str(target) and isinstance(existing_odds, dict) and len(existing_odds) >= 120:
                                    already_saved_target = True
                                    break
                            except (TypeError, ValueError, IndexError):
                                continue
                        if already_saved_target:
                            captured_targets.add(key)
                            continue
                        heads = [int(value) for value in prediction.get("predicted_heads", [])]
                        if not heads:
                            continue
                        try:
                            _odds_worker_status["attempted"] += 1
                            _odds_worker_status["current_race"] = {
                                "date": today, "venue": venue_no, "race_no": race_no,
                                "target_minutes": target, "deadline": deadline.isoformat(timespec="seconds"),
                            }
                            logger.info(
                                "SCHEDULED_ODDS_CAPTURE_BEGIN date=%s venue=%02d venue_name=%s race=%s target=T-%s seconds_left=%s instance=%s pid=%s",
                                today, venue_no, _venue_display_name(venue_no), race_no, target,
                                int(seconds_left), os.getenv("RENDER_INSTANCE_ID", "unknown"), os.getpid(),
                            )
                            # Cloud-hosted scheduled captures must not call BOATERS directly:
                            # it returns HTTP 403 from this server and has no Safari session.
                            # Use the official site and existing public mirrors; keep Apify
                            # disabled for automatic jobs to avoid unexpected charges.
                            snapshot = await fetch_candidate_trifecta_odds(
                                str(venue_no), race_no, heads, timeout=20.0,
                                allow_official=True, allow_boaters=False, full_market=True
                            )
                            odds = snapshot.get("odds") or {}
                            scratched = {
                                int(value) for value in (snapshot.get("scratched_boats") or [])
                                if str(value).isdigit() and 1 <= int(value) <= 6
                            }
                            expected_count = sum(
                                1 for a in range(1, 7) for b in range(1, 7)
                                for c in range(1, 7)
                                if a != b and a != c and b != c
                                and not ({a, b, c} & scratched)
                            )
                            if len(odds) != expected_count:
                                raise RuntimeError(
                                    f"3連単オッズ不足: {len(odds)}/{expected_count}点"
                                    + (f"（欠場艇 {','.join(map(str, sorted(scratched)))}）" if scratched else "")
                                )
                            captured_at = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
                            snapshot.update({
                                "fetched_at": captured_at,
                                "live_fetched_at": captured_at,
                                "odds_phase": "live",
                                "capture_target_minutes": target,
                                "seconds_before_deadline": int(seconds_left),
                                "scheduled_deadline": deadline.isoformat(timespec="seconds"),
                                "source": str(snapshot.get("source") or "サーバー自動取得"),
                                "server_scheduled_capture": True,
                            })
                            await asyncio.to_thread(
                                _save_scheduled_odds, today, venue_no, race_no,
                                snapshot, target, len(odds), captured_at
                            )
                            await _notify_ss_combined_odds_threshold(today, venue_no, race_no)
                            # Successful scheduled captures become candidates for official
                            # update-time monitoring. Keep this separate from the core odds
                            # persistence path so a watchlist write failure cannot invalidate
                            # an already-saved 120-point snapshot/history pair.
                            watch_record = {
                                "heads": heads,
                                "created_at": time.time(),
                                "last_success": captured_at,
                                "last_error": None,
                            }
                            watch_saved = await asyncio.to_thread(
                                provider.save_odds_watch, today, venue_no, race_no, watch_record
                            )
                            if watch_saved:
                                logger.info(
                                    "SCHEDULED_ODDS_WATCH_REGISTERED venue=%02d race=%s target=%s",
                                    venue_no, race_no, target,
                                )
                            else:
                                logger.warning(
                                    "SCHEDULED_ODDS_WATCH_REGISTER_FAILED venue=%02d race=%s target=%s",
                                    venue_no, race_no, target,
                                )
                            captured_targets.add(key)
                            logger.info(
                                "SCHEDULED_ODDS_CAPTURE_SAVED date=%s venue=%02d venue_name=%s race=%s target=T-%s odds_count=%s source=%s instance=%s pid=%s",
                                today, venue_no, _venue_display_name(venue_no), race_no, target,
                                len(odds), str(snapshot.get("source") or "")[:100],
                                os.getenv("RENDER_INSTANCE_ID", "unknown"), os.getpid(),
                            )
                            _odds_worker_status.update({
                                "saved": _odds_worker_status["saved"] + 1,
                                "last_success_at": captured_at, "last_error": None,
                                "last_result": {"venue": venue_no, "venue_name": _venue_display_name(venue_no), "race_no": race_no, "target_minutes": target,
                                                "odds_count": len(odds), "source": snapshot.get("source")},
                            })
                        except Exception as exc:
                            _odds_worker_status["failed"] += 1
                            _odds_worker_status["last_error"] = f"{_venue_display_name(venue_no)} {race_no}R（場{venue_no:02d}） T-{target}: {type(exc).__name__}: {str(exc)[:240]}"
                            _odds_worker_status["last_result"] = {"venue": venue_no, "venue_name": _venue_display_name(venue_no), "race_no": race_no,
                                "target_minutes": target, "error": _odds_worker_status["last_error"]}
                            await asyncio.to_thread(
                                _record_scheduled_odds_failure, today, venue_no, race_no,
                                target, f"{type(exc).__name__}: {str(exc)[:1800]}"
                            )
                            logger.warning(
                                "SCHEDULED_ODDS_CAPTURE_FAILED date=%s venue=%02d venue_name=%s race=%s target=T-%s instance=%s pid=%s error=%s",
                                today, venue_no, _venue_display_name(venue_no), race_no, target,
                                os.getenv("RENDER_INSTANCE_ID", "unknown"), os.getpid(), str(exc)[:240],
                            )
                            logger.warning(
                                "SCHEDULED_ODDS_CAPTURE_FAILED_LEGACY venue=%s race=%s target=%s error=%s",
                                venue_no, race_no, target, str(exc)[:240]
                            )
                        await asyncio.sleep(0.8)
                except Exception as exc:
                    logger.exception(
                        "SCHEDULED_ODDS_VENUE_SCAN_FAILED venue=%s error_type=%s error_repr=%r",
                        venue_code, type(exc).__name__, exc
                    )
        except Exception as exc:
            _odds_worker_status["last_error"] = f"{type(exc).__name__}: {str(exc)[:240]}"
            logger.exception(
                "SCHEDULED_ODDS_SCAN_FAILED error_type=%s error_repr=%r",
                type(exc).__name__, exc
            )
        _odds_worker_status.update({"current_race": None, "next_sleep_seconds": scan_sleep})
        await asyncio.sleep(scan_sleep)


@app.get("/api/odds/official-change-monitor-status")
def get_official_odds_change_monitor_status():
    """Read-only status for the dedicated official odds metadata watcher."""
    task = official_odds_change_watch_task
    task_done = bool(task is None or task.done())
    task_error = None
    if task is not None and task.done() and not task.cancelled():
        try:
            task_error = str(task.exception())[:220] if task.exception() else None
        except Exception as exc:
            task_error = f"{type(exc).__name__}: {str(exc)[:160]}"
    return {
        **_official_odds_change_watch_status,
        "enabled": _OFFICIAL_ODDS_CHANGE_MONITOR_ENABLED,
        "db_available": bool(getattr(provider, "_db_available", False)),
        "task_created": task is not None,
        "task_done": task_done,
        "task_cancelled": bool(task.cancelled()) if task is not None else False,
        "task_error": task_error,
        "server_time": datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds"),
        "poll_interval_seconds": 60,
        "source": "official_metadata_only",
    }


@app.get("/api/odds/worker-status")
def get_odds_worker_status():
    """Expose the server-side scheduled T-10/T-5 odds capture state."""
    task = odds_watch_task
    running = bool(task is not None and not task.done())
    return {
        **_odds_worker_status,
        "running": running,
        "task_done": bool(task is None or task.done()),
        "watchlist_count": len(odds_watchlist),
        "server_time": datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds"),
        "capture_targets_minutes": [10, 5] if _SERVER_ODDS_WORKER_ENABLED else [],
        "apify_auto_enabled": False,
        "automatic_source_policy": (
            "サーバー側で公式・公開ミラーから締切10分前と5分前を自動取得。"
            "BOATERS Safariセッション・Apifyは使用せず、120点を検証して通常オッズ履歴へ保存します。"
            if _SERVER_ODDS_WORKER_ENABLED else
            "サーバー側の締切前自動取得は停止中。Userscript受信後のDB保存は継続します。"
        ),
        "disabled_reason": (
            None if _SERVER_ODDS_WORKER_ENABLED else
            "KRESTIVA_ENABLE_SERVER_ODDS_WORKER=false"
        ),
    }


@app.on_event("startup")
async def start_official_odds_change_watch_worker():
    global official_odds_change_watch_task
    logger.info(
        "OFFICIAL_ODDS_CHANGE_WATCH_STARTUP_CHECK monitor_enabled=%s db_available=%s instance=%s pid=%s",
        _OFFICIAL_ODDS_CHANGE_MONITOR_ENABLED, getattr(provider, "_db_available", False),
        os.getenv("RENDER_INSTANCE_ID", "unknown"), os.getpid(),
    )
    if not _OFFICIAL_ODDS_CHANGE_MONITOR_ENABLED or not getattr(provider, "_db_available", False):
        _official_odds_change_watch_status.update({"running": False, "last_error": "専用監視設定または永続DBが無効です"})
        logger.warning("OFFICIAL_ODDS_CHANGE_WATCH_NOT_STARTED monitor_enabled=%s db_available=%s", _OFFICIAL_ODDS_CHANGE_MONITOR_ENABLED, getattr(provider, "_db_available", False))
        return
    if official_odds_change_watch_task is None or official_odds_change_watch_task.done():
        official_odds_change_watch_task = asyncio.create_task(_official_odds_metadata_watch_worker())

@app.on_event("startup")
async def start_background_odds_worker():
    global odds_watch_task
    if not _SERVER_ODDS_WORKER_ENABLED:
        odds_watch_task = None
        _odds_worker_status.update({
            "running": False, "last_error": "KRESTIVA_ENABLE_SERVER_ODDS_WORKER=false",
            "current_race": None, "next_sleep_seconds": None,
        })
        return
    if not getattr(provider, "_db_available", False):
        odds_watch_task = None
        _odds_worker_status.update({
            "running": False, "last_error": "永続DBが利用できないため自動取得を開始できません。",
            "current_race": None, "next_sleep_seconds": None,
        })
        logger.error("SCHEDULED_ODDS_WORKER_BLOCKED reason=database_unavailable")
        return
    if odds_watch_task is None or odds_watch_task.done():
        odds_watch_task = asyncio.create_task(_background_odds_worker())
        logger.info("SCHEDULED_ODDS_WORKER_STARTED targets=T-10,T-5 source=official_and_public_mirrors apify=false")


@app.on_event("shutdown")
async def stop_official_odds_change_watch_worker():
    global official_odds_change_watch_task
    if official_odds_change_watch_task and not official_odds_change_watch_task.done():
        official_odds_change_watch_task.cancel()
        try:
            await official_odds_change_watch_task
        except asyncio.CancelledError:
            pass
    official_odds_change_watch_task = None
    _official_odds_change_watch_status["running"] = False

@app.on_event("shutdown")
async def stop_background_odds_worker():
    global odds_watch_task
    if odds_watch_task and not odds_watch_task.done():
        odds_watch_task.cancel()
        try:
            await odds_watch_task
        except asyncio.CancelledError:
            pass
    odds_watch_task = None


@app.get("/sw.js")
def service_worker():
    return FileResponse(BASE / "static" / "sw.js", media_type="application/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/" })


@app.get("/", response_class=HTMLResponse)
def home():
    index_file = BASE / "static" / "index.html"
    if not index_file.is_file():
        return HTMLResponse("<h1>KRESTIVA AI</h1><p>index.html が見つかりません。</p>", status_code=500)
    return HTMLResponse(content=index_file.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0", "Pragma": "no-cache", "Expires": "0"})

@app.get("/admin", response_class=HTMLResponse)
def admin_panel(request: Request):
    no_cache = {"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0", "Pragma": "no-cache"}
    if not _admin_session_valid(request):
        login_html = """<!doctype html><html lang="ja"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no"><meta name="robots" content="noindex,nofollow"><title>管理者PIN</title><style>*{box-sizing:border-box}body{font-family:-apple-system,BlinkMacSystemFont,sans-serif;background:#08172b;color:#f4f7fb;margin:0;padding:24px 18px}.wrap{max-width:360px;margin:8vh auto}.card{background:#10243d;border:1px solid #29425f;border-radius:18px;padding:22px;box-shadow:0 14px 40px #0005}h1{text-align:center;font-size:21px;margin:4px 0 8px}.hint{text-align:center;color:#aabbd0;font-size:13px;margin:0 0 22px}.dots{display:flex;justify-content:center;gap:15px;margin:20px 0 22px}.dot{width:13px;height:13px;border:1px solid #8ba2bd;border-radius:50%}.dot.on{background:#e6c36a;border-color:#e6c36a}.keys{display:grid;grid-template-columns:repeat(3,1fr);gap:9px}.keys button{height:54px;border:1px solid #35516f;border-radius:12px;background:#183451;color:white;font-size:21px;font-weight:700}.keys button:active{background:#28547c}.keys .minor{font-size:15px}.status{text-align:center;min-height:36px;color:#ffb4a9;font-size:13px;padding-top:12px}.back{display:block;text-align:center;color:#b8c8da;text-decoration:none;font-size:13px;margin-top:12px}</style><main class="wrap"><section class="card"><h1>🔐 管理者モード</h1><p class="hint">4桁の管理者PINを入力してください</p><div class="dots" id="dots"><i class="dot"></i><i class="dot"></i><i class="dot"></i><i class="dot"></i></div><div class="keys"><button data-key="1">1</button><button data-key="2">2</button><button data-key="3">3</button><button data-key="4">4</button><button data-key="5">5</button><button data-key="6">6</button><button data-key="7">7</button><button data-key="8">8</button><button data-key="9">9</button><button class="minor" data-key="clear">消去</button><button data-key="0">0</button><button class="minor" data-key="back">⌫</button></div><div class="status" id="status" role="status"></div><a class="back" href="/">ホームへ戻る</a></section></main><script>let pin='';const dots=[...document.querySelectorAll('.dot')],status=document.getElementById('status');function paint(){dots.forEach((d,i)=>d.classList.toggle('on',i<pin.length));}async function submitPin(){status.textContent='確認中…';try{const r=await fetch('/api/admin/pin-login',{method:'POST',headers:{'Content-Type':'application/json'},credentials:'same-origin',body:JSON.stringify({pin})});const d=await r.json();if(!r.ok||!d.ok){pin='';paint();status.textContent=d.message||'認証できませんでした';return;}location.replace('/admin');}catch(e){status.textContent='通信に失敗しました。再度お試しください。';pin='';paint();}}document.querySelectorAll('[data-key]').forEach(b=>b.addEventListener('click',()=>{const k=b.dataset.key;if(k==='clear')pin='';else if(k==='back')pin=pin.slice(0,-1);else if(pin.length<4)pin+=k;paint();if(pin.length===4)submitPin();}));document.addEventListener('keydown',e=>{if(/^\d$/.test(e.key)&&pin.length<4){pin+=e.key;paint();if(pin.length===4)submitPin();}else if(e.key==='Backspace'){pin=pin.slice(0,-1);paint();}});</script></html>"""
        return HTMLResponse(content=login_html, headers=no_cache)
    html = """<!doctype html><html lang="ja"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>KRESTIVA AI 管理者</title><style>body{font-family:-apple-system,BlinkMacSystemFont,sans-serif;background:#f4f6fa;color:#172033;margin:0;padding:18px}.wrap{max-width:760px;margin:auto}.card{background:#fff;border:1px solid #e1e7ef;border-radius:14px;padding:16px;margin:12px 0}h1{font-size:23px}.muted{color:#667085;font-size:13px}button,a.btn{display:inline-block;background:#175cd3;color:white;border:0;border-radius:9px;padding:11px 14px;text-decoration:none;font-weight:700;margin:4px}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#101828;color:#e6edf7;padding:12px;border-radius:9px;font-size:12px}</style><div class="wrap"><h1>🔐 KRESTIVA AI 管理者パネル</h1><p class="muted">PIN認証済み。状態確認専用ページです（15分で再認証）。</p><div class="card"><h2>システム状態</h2><div id="health">確認中…</div><button onclick="refresh()">状態を更新</button><button onclick="logout()">ログアウト</button><a class="btn" href="/">ホームへ戻る</a></div><div class="card"><h2>関連管理画面</h2><p><a href="/docs">API・処理確認（Swagger）</a></p><p><a href="/api/odds/apify-backtest-batch/status">Apifyバックテスト状態</a></p><p><a href="/api/preview-monitor/status">直前情報モニター状態</a></p><p><a href="/api/health">ヘルスチェック</a></p></div><div class="card"><h2>管理者アクセス</h2><p class="muted">PINはサーバー側で照合し、5回連続失敗すると15分間ロックします。</p></div></div><script>async function refresh(){const el=document.getElementById('health');el.textContent='確認中…';try{const r=await fetch('/api/health',{cache:'no-store'});const d=await r.json();const p=document.createElement('pre');p.textContent=JSON.stringify(d,null,2);el.replaceChildren(p);}catch(e){el.textContent='取得失敗: '+e.message;}}async function logout(){await fetch('/api/admin/pin-logout',{method:'POST',credentials:'same-origin'});location.replace('/admin');}refresh();</script></html>"""
    return HTMLResponse(content=html, headers=no_cache)


@app.get("/diagnostic", response_class=HTMLResponse)
def diagnostic():
    return """<!doctype html><html lang="ja"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>KRESTIVA AI 診断</title><body style="font-family:-apple-system,sans-serif;background:#f4f6fa;color:#172033;padding:24px">
    <h1>KRESTIVA AI 接続確認</h1><p style="color:green;font-weight:bold">診断ページの表示に成功しました。</p>
    <p>RenderのサーバーとSafariのHTML表示は正常です。</p>
    <p><a href="/api/health">API応答を確認</a></p><p><a href="/">KRESTIVA AI本体へ戻る</a></p>
    </body></html>"""


@app.get("/api/preview-monitor/status")
def preview_monitor_health(response: Response):
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    # Runtime-only counters: no race/user records are changed by this status endpoint.
    return {
        **preview_monitor_status,
        "boaters_preview_fetch": getattr(provider, "_boaters_preview_fetch_status", {
            "attempted": 0, "http_ok": 0, "parsed": 0, "st_complete_races": 0,
            "st_partial_races": 0, "st_missing_races": 0, "not_published": 0,
            "blocked_403": 0, "failed": 0, "last_attempt_at": None,
            "last_success_at": None, "last_error": None,
        }),
    }


@app.get("/api/preview-monitor/notification-performance")
def preview_notification_performance(response: Response, date: str | None = Query(default=None, pattern=r"^\d{8}$")):
    """Compare notified old/new head candidates with finalized race outcomes."""
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="履歴DBに接続できません。")
    if date:
        try:
            datetime.strptime(date, "%Y%m%d")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。") from exc
    try:
        with provider._db_connect() as db:
            if date:
                rows = db.execute(
                    """SELECT n.race_date, n.venue_code, n.race_no, n.venue_name,
                              n.previous_heads_json, n.heads_json, n.created_at,
                              COALESCE(e.actual_order_json, rr.result_json)
                       FROM preview_head_notification_events_v2 n
                       LEFT JOIN race_evaluations e
                         ON e.race_date=n.race_date AND e.venue_code=n.venue_code
                        AND e.race_no=n.race_no
                       LEFT JOIN race_results rr
                         ON rr.race_date=n.race_date AND rr.venue_code=n.venue_code
                        AND rr.race_no=n.race_no
                       WHERE n.race_date=?
                       ORDER BY n.created_at DESC""", (date,)
                ).fetchall()
            else:
                rows = db.execute(
                    """SELECT n.race_date, n.venue_code, n.race_no, n.venue_name,
                              n.previous_heads_json, n.heads_json, n.created_at,
                              COALESCE(e.actual_order_json, rr.result_json)
                       FROM preview_head_notification_events_v2 n
                       LEFT JOIN race_evaluations e
                         ON e.race_date=n.race_date AND e.venue_code=n.venue_code
                        AND e.race_no=n.race_no
                       LEFT JOIN race_results rr
                         ON rr.race_date=n.race_date AND rr.venue_code=n.venue_code
                        AND rr.race_no=n.race_no
                       ORDER BY n.created_at DESC LIMIT 500"""
                ).fetchall()
    except Exception as exc:
        logger.exception("PREVIEW_NOTIFICATION_PERFORMANCE_READ_FAILED")
        raise HTTPException(status_code=503, detail="通知履歴を読み込めませんでした。") from exc

    def parse_heads(raw):
        try:
            value = json.loads(raw or "[]")
            if isinstance(value, dict):
                value = value.get("heads") or value.get("order") or []
            return [int(x) for x in value if str(x).isdigit() and 1 <= int(x) <= 6][:2]
        except (TypeError, ValueError):
            return []

    venue_names_jp = {
        "01": "桐生", "02": "戸田", "03": "江戸川", "04": "平和島",
        "05": "多摩川", "06": "浜名湖", "07": "蒲郡", "08": "常滑",
        "09": "津", "10": "三国", "11": "びわこ", "12": "住之江",
        "13": "尼崎", "14": "鳴門", "15": "丸亀", "16": "児島",
        "17": "宮島", "18": "徳山", "19": "下関", "20": "若松",
        "21": "芦屋", "22": "福岡", "23": "唐津", "24": "大村",
    }
    evaluated = []
    pending = []
    for row in rows:
        old_heads, new_heads = parse_heads(row[4]), parse_heads(row[5])
        try:
            actual = json.loads(row[7] or "[]") if row[7] else []
            if isinstance(actual, dict):
                actual_order = actual.get("actual_order") or actual.get("order")
                if actual_order:
                    actual = actual_order
                else:
                    racers = actual.get("racers") or {}
                    ranked = []
                    if isinstance(racers, dict):
                        for boat_key, racer in racers.items():
                            if not isinstance(racer, dict):
                                continue
                            place = racer.get("place_number")
                            boat = racer.get("entry_number") or racer.get("course_number") or boat_key
                            try:
                                place, boat = int(place), int(boat)
                            except (TypeError, ValueError):
                                continue
                            if 1 <= place <= 6 and 1 <= boat <= 6:
                                ranked.append((place, boat))
                    actual = [boat for _, boat in sorted(ranked)]
            actual = [int(x) for x in actual if str(x).isdigit() and 1 <= int(x) <= 6]
        except (TypeError, ValueError):
            actual = []
        item = {
            "date": row[0], "venue_code": row[1], "race_no": row[2],
            "venue_name": venue_names_jp.get(str(row[1]).strip().zfill(2), f"場{row[1]}"), "previous_heads": old_heads,
            "notified_heads": new_heads, "notified_at": row[6],
        }
        if actual:
            item["actual_order"] = actual
            item["previous_hit"] = bool(old_heads and actual[0] in old_heads)
            item["notified_hit"] = bool(new_heads and actual[0] in new_heads)
            evaluated.append(item)
        else:
            pending.append(item)

    def hit_summary(key):
        hits = sum(1 for x in evaluated if x[key])
        total = len(evaluated)
        return {"hits": hits, "races": total,
                "hit_rate": round(hits / total * 100, 1) if total else None}
    payload = {
        "notification_events": len(rows),
        "evaluated_events": len(evaluated),
        "awaiting_results": len(pending),
        "previous_heads": hit_summary("previous_hit"),
        "notified_heads": hit_summary("notified_hit"),
        "events": evaluated[:100],
        "pending": pending[:100],
        "note": "通知履歴を確定結果と照合した集計です。未確定レースは的中率に含めません。",
        "report_version": "unicode-escaped-v1",
    }
    # Escape non-ASCII characters so intermediaries cannot mis-decode Japanese text.
    return Response(
        content=json.dumps(payload, ensure_ascii=True),
        media_type="application/json",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                 "X-Krestiva-Report-Version": "unicode-escaped-v1"},
    )


def _get_daily_auto_prediction_counts(race_date: str):
    """Read persisted prediction/result/evaluation totals for one JST calendar date."""
    if not getattr(provider, "_db_available", False):
        return {"enabled": False, "date": race_date}
    try:
        datetime.strptime(str(race_date), "%Y%m%d")
        with provider._db_connect() as db:
            predictions = int(db.execute(
                "SELECT COUNT(*) FROM race_predictions WHERE race_date=?", (race_date,)
            ).fetchone()[0] or 0)
            results = int(db.execute(
                "SELECT COUNT(*) FROM race_results WHERE race_date=?", (race_date,)
            ).fetchone()[0] or 0)
            row = db.execute(
                """SELECT COUNT(*), COALESCE(SUM(head_hit),0),
                          COALESCE(SUM(head_candidate_hit),0), COALESCE(SUM(rideside_hit),0)
                   FROM race_evaluations WHERE race_date=?""", (race_date,)
            ).fetchone()
            evaluated, head_hits, candidate_hits, rideside_hits = [int(x or 0) for x in row]
            auto_saved = int(db.execute(
                "SELECT COUNT(*) FROM race_predictions WHERE race_date=? AND prediction_source='auto'",
                (race_date,)
            ).fetchone()[0] or 0)
            results_without_evaluation = int(db.execute(
                """SELECT COUNT(*) FROM race_predictions p
                   JOIN race_results r ON r.race_date=p.race_date AND r.venue_code=p.venue_code AND r.race_no=p.race_no
                   LEFT JOIN race_evaluations e ON e.race_date=p.race_date AND e.venue_code=p.venue_code AND e.race_no=p.race_no
                   WHERE p.race_date=? AND e.race_no IS NULL""", (race_date,)
            ).fetchone()[0] or 0)
        return {
            "enabled": True, "date": race_date,
            "predictions_saved": predictions, "auto_predictions_saved": auto_saved,
            "results_saved": results, "evaluated": evaluated,
            "awaiting_evaluation": max(0, predictions - evaluated),
            "results_without_evaluation": results_without_evaluation,
            "head_hits": head_hits,
            "head_hit_rate": round(head_hits / evaluated * 100, 1) if evaluated else None,
            "head_candidate_hits": candidate_hits,
            "head_candidate_hit_rate": round(candidate_hits / evaluated * 100, 1) if evaluated else None,
            "rideside_hits": rideside_hits,
            "rideside_hit_rate": round(rideside_hits / evaluated * 100, 1) if evaluated else None,
        }
    except Exception as exc:
        logger.exception("AUTO_PREDICTION_DAILY_COUNTS_FAILED date=%s", race_date)
        return {"enabled": False, "date": race_date, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}


@app.get("/api/auto-prediction/status")
async def auto_prediction_health(date: str | None = Query(default=None, pattern=r"^\d{8}$")):
    race_date = date or datetime.now(_AUTO_TZ).strftime("%Y%m%d")
    try:
        datetime.strptime(race_date, "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式の実在日を指定してください。") from exc
    # This endpoint is read-only. Worker lifecycle is managed by the startup hook.
    status = dict(auto_prediction_status)
    status["worker_task_running"] = bool(_auto_prediction_task is not None and not _auto_prediction_task.done())
    status["worker_task_done"] = bool(_auto_prediction_task is not None and _auto_prediction_task.done())
    status["worker_task_exception"] = None
    if _auto_prediction_task is not None and _auto_prediction_task.done() and not _auto_prediction_task.cancelled():
        try:
            task_exc = _auto_prediction_task.exception()
            if task_exc is not None:
                status["worker_task_exception"] = f"{type(task_exc).__name__}: {str(task_exc)[:240]}"
        except Exception as task_status_exc:
            status["worker_task_exception"] = f"{type(task_status_exc).__name__}: {str(task_status_exc)[:160]}"
    status["daily_database_counts"] = await asyncio.to_thread(_get_daily_auto_prediction_counts, race_date)
    try:
        coverage_reader = getattr(provider, "get_daily_data_coverage", None)
        if callable(coverage_reader):
            status["daily_data_coverage"] = await asyncio.to_thread(coverage_reader, race_date)
        else:
            status["daily_data_coverage"] = {"enabled": False, "date": race_date, "error": "coverage_method_not_deployed"}
    except Exception as exc:
        logger.exception("AUTO_PREDICTION_COVERAGE_FAILED date=%s", race_date)
        status["daily_data_coverage"] = {"enabled": False, "date": race_date, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
    return status


@app.get("/api/boaters-ai/auto-status")
async def boaters_ai_auto_status():
    """Expose the live BOATERS AI polling worker state for diagnostics."""
    now = datetime.now(_AUTO_TZ)
    task = _boaters_ai_realtime_task
    targets = []
    for item in list(_boaters_ai_realtime_targets.values()):
        deadline = item.get("deadline")
        minutes = ((deadline - now).total_seconds() / 60.0) if deadline else None
        targets.append({
            "date": item.get("date"), "venue": item.get("venue"),
            "race_no": item.get("race_no"),
            "deadline": deadline.isoformat(timespec="seconds") if deadline else None,
            "minutes_to_deadline": round(minutes, 1) if minutes is not None else None,
            "inside_14_minute_window": bool(minutes is not None and 0 < minutes <= 14),
        })
    return {
        "date": now.strftime("%Y%m%d"),
        "server_time": now.isoformat(timespec="seconds"),
        "worker_running": bool(task is not None and not task.done()),
        "worker_done": bool(task is not None and task.done()),
        "targets_registered": len(targets),
        "targets": targets[:30],
        "polling": dict(_boaters_ai_realtime_status),
        "fetch": dict(_boaters_ai_fetch_status),
        "auto_prediction_worker_running": bool(_auto_prediction_task is not None and not _auto_prediction_task.done()),
        "note": "対象レースは全国24場スキャンで登録され、締切14分前から30秒間隔で確認されます。",
    }

# Last successful heartbeat from the user's BOATERS Safari bookmarklet.
# This reports recent bookmarklet activity, not direct browser-tab inspection.
_safari_connection_heartbeats = {}

@app.post("/api/safari/connection-heartbeat")
async def receive_safari_connection_heartbeat(request: Request):
    try:
        payload = await request.json()
        race_date = str(payload.get("date") or "")
        venue = int(payload.get("venue") or 0)
        race_no = int(payload.get("race_no") or 0)
        source_type = str(payload.get("source_type") or "").strip().lower()
    except (TypeError, ValueError, AttributeError):
        raise HTTPException(status_code=400, detail="接続確認データの形式が正しくありません。")
    if not re.fullmatch(r"\d{8}", race_date) or venue not in range(1, 25) or race_no not in range(1, 13):
        raise HTTPException(status_code=422, detail="日付・競艇場・レース番号が正しくありません。")
    if source_type not in ("odds", "ai"):
        raise HTTPException(status_code=422, detail="取得種別が正しくありません。")
    now = datetime.now(ZoneInfo("Asia/Tokyo"))
    key = f"{race_date}:{venue}:{race_no}"
    record = _safari_connection_heartbeats.setdefault(key, {})
    record[source_type] = {
        "last_seen_at": now.isoformat(timespec="seconds"),
        "source": "BOATERS Safari",
    }
    return {"accepted": True, "source_type": source_type, "last_seen_at": record[source_type]["last_seen_at"]}


@app.get("/api/safari/connection-status/{venue}/{race_no}")
def get_safari_connection_status(venue: int, race_no: int, race_date: str):
    if venue not in range(1, 25) or race_no not in range(1, 13) or not re.fullmatch(r"\d{8}", race_date or ""):
        raise HTTPException(status_code=422, detail="日付・競艇場・レース番号が正しくありません。")
    key = f"{race_date}:{venue}:{race_no}"
    now = datetime.now(ZoneInfo("Asia/Tokyo"))
    record = _safari_connection_heartbeats.get(key, {})
    result = {}
    for source_type in ("odds", "ai"):
        item = record.get(source_type) or {}
        raw = item.get("last_seen_at")
        age_seconds = None
        if raw:
            try:
                captured = datetime.fromisoformat(raw)
                age_seconds = max(0, int((now - captured).total_seconds()))
            except ValueError:
                age_seconds = None
        result[source_type] = {
            "last_seen_at": raw,
            "age_seconds": age_seconds,
            "online": age_seconds is not None and age_seconds <= 75,
        }
    return {"date": race_date, "venue": venue, "race_no": race_no, "status": result,
            "note": "75秒以内にBOATERS Safariのお気に入りから応答があったかを表示します。ブラウザタブ自体を直接検出するものではありません。"}


@app.get("/api/health")
async def health():
    return {
        "status": "ok",
        "render_commit": os.getenv("RENDER_GIT_COMMIT", ""),
        "render_service_id": os.getenv("RENDER_SERVICE_ID", ""),
        "live_data": "unofficial_feed",
        "odds": "automatic_and_manual",
        "runtime": _runtime_diagnostics_snapshot(),
        "database": {
            "available": bool(provider._db_available),
            "backend": provider._db_backend,
            "error": provider._db_error if not provider._db_available else None,
        },
    }

@app.get("/api/verification/historical-race-audit/{race_date}/{venue}/{race_no}")
def historical_race_audit(race_date: str, venue: str, race_no: int):
    """Read-only audit of original K-file rows and saved prediction evidence for one historical race."""
    if not re.fullmatch(r"\d{8}", str(race_date or "")):
        raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。")
    if not str(venue).isdigit() or int(venue) not in range(1, 25) or race_no not in range(1, 13):
        raise HTTPException(status_code=422, detail="競艇場またはレース番号が正しくありません。")
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="データベースを利用できません。")
    result = {"date": race_date, "venue": str(int(venue)), "race_no": race_no,
              "read_only": True, "official_k": [], "saved_features": {},
              "model_keys": [], "errors": []}
    with provider._db_connect() as db:
        try:
            rows = db.execute("""
                SELECT boat_no,racer_number,racer_name,course_no,finish,
                       motor_number,boat_number,exhibition_time,start_timing,
                       source,collected_at
                FROM official_k_results
                WHERE race_date IN (?,?) AND venue_code IN (?,?) AND race_no=?
                ORDER BY boat_no
            """, (race_date, f"{race_date[:4]}-{race_date[4:6]}-{race_date[6:]}",
                  str(int(venue)), str(int(venue)).zfill(2), race_no)).fetchall()
            result["official_k"] = [
                {"boat": int(row[0]), "racer_number": row[1], "racer": row[2],
                 "course": row[3], "finish": row[4], "motor": row[5], "boat_number": row[6],
                 "exhibition_time": row[7], "start_timing": row[8],
                 "source": row[9], "collected_at": row[10]}
                for row in rows
            ]
            result["official_k_count"] = len(rows)
        except Exception as exc:
            result["errors"].append({"table":"official_k_results","reason":type(exc).__name__})
        try:
            row = db.execute(
                "SELECT feature_evidence_json FROM race_predictions WHERE race_date=? AND venue_code IN (?,?) AND race_no=?",
                (race_date, str(int(venue)), str(int(venue)).zfill(2), race_no)
            ).fetchone()
            evidence = json.loads((row[0] if row else None) or "{}")
            required = ("racer_win_rate","local_win_rate","motor_win_rate","boat_win_rate",
                        "course_win_rate","exhibition_time","start_timing","course_number")
            for n in range(1,7):
                item = evidence.get(str(n)) if isinstance(evidence,dict) else None
                features = (item or {}).get("features") or {} if isinstance(item,dict) else {}
                result["saved_features"][str(n)] = {
                    "racer_number": (item or {}).get("racer_number") if isinstance(item,dict) else None,
                    "present": {key: features.get(key) is not None for key in required},
                    "missing": [key for key in required if features.get(key) is None]
                }
        except Exception as exc:
            result["errors"].append({"table":"race_predictions","reason":type(exc).__name__})
        try:
            file_row = db.execute(
                "SELECT status,records_count,sha256,collected_at,note FROM official_k_files WHERE file_date=?",
                (race_date,)
            ).fetchone()
            result["official_k_file"] = ({
                "status": file_row[0], "records_count": int(file_row[1] or 0),
                "sha256_present": bool(file_row[2]), "collected_at": file_row[3],
                "note": file_row[4]
            } if file_row else None)
        except Exception as exc:
            result["errors"].append({"table":"official_k_files","reason":type(exc).__name__})
        try:
            rows = db.execute(
                "SELECT model_key FROM model_race_predictions WHERE race_date=? AND venue_code IN (?,?) AND race_no=?",
                (race_date, str(int(venue)), str(int(venue)).zfill(2), race_no)
            ).fetchall()
            result["model_keys"] = [str(row[0]) for row in rows]
        except Exception as exc:
            result["errors"].append({"table":"model_race_predictions","reason":type(exc).__name__})
    result["official_k_complete"] = sorted({x["boat"] for x in result["official_k"]}) == [1,2,3,4,5,6]
    result["historical_features_complete"] = all(
        not item["missing"] for item in result["saved_features"].values()
    ) and len(result["saved_features"]) == 6
    return result


@app.get("/api/course-shadow/check/{venue}/{race_no}")
async def course_shadow_check(
    venue: str,
    race_no: int,
    date: str | None = Query(default=None, pattern=r"^\d{8}$"),
):
    """Fetch one real race and report official entry-course evidence without saving a prediction."""
    source = "Boatrace Open API"
    try:
        bundle = await provider.get_race_bundle(
            venue, race_no, race_date=date, force_refresh=True
        )
        race = Race.model_validate(bundle["race"])
        race.race_date = date
    except (ProviderNotConfigured, ValidationError) as live_error:
        # Finished races may no longer be present in the pre-race feed, and some
        # historical feed payloads fail Race validation. In either case, rebuild
        # the six entrants from the already-imported official K-file rows.
        # Rebuild the six entrants from the already-imported official K-file rows.
        if not date or not provider._db_available:
            raise live_error
        try:
            with provider._db_connect() as db:
                rows = db.execute("""
                    SELECT boat_no, racer_number, racer_name, course_no,
                           exhibition_time, start_timing
                    FROM official_k_results
                    WHERE race_date IN (?, ?)
                      AND venue_code IN (?, ?)
                      AND race_no=?
                    ORDER BY boat_no
                """, (
                    date, f"{date[:4]}-{date[4:6]}-{date[6:]}",
                    str(int(venue)), str(int(venue)).zfill(2), int(race_no),
                )).fetchall()
        except Exception as db_error:
            raise HTTPException(status_code=502, detail=f"保存済み公式Kデータの読込に失敗: {type(db_error).__name__}") from db_error
        by_boat = {int(row[0]): row for row in rows if row[0] is not None}
        if set(by_boat) != set(range(1, 7)):
            raise HTTPException(
                status_code=404,
                detail={
                    "message": "開催終了後の出走表を通常フィードから取得できず、保存済み公式Kデータも6艇分揃っていません。",
                    "date": date, "venue": int(venue), "race_no": int(race_no),
                    "stored_boats": sorted(by_boat),
                    "original_error": str(live_error),
                },
            )
        boats = []
        for boat_no in range(1, 7):
            row = by_boat[boat_no]
            try:
                exhibition = float(row[4]) if row[4] is not None else None
            except (TypeError, ValueError):
                exhibition = None
            boats.append(Boat(
                boat=boat_no,
                racer_number=int(row[1]) if row[1] is not None else None,
                racer=str(row[2] or ""),
                course_number=int(row[3]) if row[3] is not None and 1 <= int(row[3]) <= 6 else None,
                exhibition_time=exhibition,
                start_timing=None,
            ))
        race = Race(venue=str(int(venue)), race_no=int(race_no), race_date=date, boats=boats)
        source = "保存済み公式Kファイル"
    try:
        # Enrich both live-feed and historical-K-file race objects uniformly.
        async def attach_course_profile(boat):
            if not boat.racer_number or not boat.course_number:
                return
            try:
                profile = await provider.get_official_racer_profile(boat.racer_number)
                course = (profile.get("course") or {}).get(str(boat.course_number)) or {}
                boat.official_course_history_status = str(profile.get("course_data_status") or "unverified")
                def number(value):
                    try:
                        return float(str(value).replace("%", "").strip())
                    except (TypeError, ValueError):
                        return None
                boat.entry_course_top3_rate = number(course.get("top3_rate"))
                boat.entry_course_average_st = number(course.get("average_st"))
                parsed_start_order = number(course.get("start_order"))
                # Zero is not a valid official course start-order statistic.
                boat.entry_course_start_order = parsed_start_order if parsed_start_order and parsed_start_order > 0 else None
                if profile.get("name"):
                    boat.racer = str(profile["name"])
            except Exception as profile_error:
                logger.info("COURSE_SHADOW_HISTORY_PROFILE_FAILED racer=%s error=%s",
                            boat.racer_number, type(profile_error).__name__)
        await asyncio.gather(*(attach_course_profile(boat) for boat in race.boats))
        ranking = rank_boats(race.boats)
        evidence = []
        for boat in race.boats:
            evidence.append({
                "boat": boat.boat,
                "racer": boat.racer,
                "racer_number": boat.racer_number,
                "entry_course": boat.course_number,
                "entry_course_top3_rate": boat.entry_course_top3_rate,
                "entry_course_average_st": boat.entry_course_average_st,
                "entry_course_start_order": boat.entry_course_start_order,
                "source": "boatrace_official_racer_course_page",
                "verified_identity": bool(
                    boat.racer_number and boat.course_number in range(1, 7)
                ),
                "official_course_history_status": boat.official_course_history_status or "unverified",
                "available": bool(
                    boat.racer_number and boat.course_number in range(1, 7)
                    and boat.entry_course_top3_rate is not None
                    and boat.entry_course_average_st is not None
                    and boat.entry_course_start_order is not None
                ),
            })
        return {
            "status": "ok",
            "date": race.race_date,
            "venue": race.venue,
            "race_no": race.race_no,
            "source": source,
            "course_evidence_coverage": {
                "boats_with_any_course_data": sum(1 for row in evidence if row["available"]),
                "boats_total": 6,
                "top3_rate_count": sum(1 for row in evidence if row["entry_course_top3_rate"] is not None),
                "average_st_count": sum(1 for row in evidence if row["entry_course_average_st"] is not None),
                "start_order_count": sum(1 for row in evidence if row["entry_course_start_order"] is not None),
            },
            "boats": evidence,
            "course_history_gate_passed": _course_history_evidence_complete(race),
            "course_history_gate_note": "no_history は公式プロフィールの全24セル明示ダッシュ＋公式注記を確認した艇のみ例外通過します。",
            "current_ranking": [
                {"rank": index + 1, "boat": row["boat"], "score_percent": row.get("score_percent")}
                for index, row in enumerate(sorted(ranking, key=lambda item: (-item["score"], item["boat"])))
            ],
            "experimental_ranking": [
                {"rank": row["experimental_rank"], "boat": row["boat"],
                 "score_percent": row["experimental_score_percent"]}
                for row in sorted(ranking, key=lambda item: item["experimental_rank"])
            ],
            "shadow_only": True,
            "prediction_saved": False,
            "note": "実レース情報を取得して比較する診断専用APIです。通常予想の順位・保存データは変更しません。",
        }
    except ProviderNotConfigured as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=f"レース診断データを作成できません: {type(exc).__name__}") from exc


def _boaters_escape_snapshot_for_race(race):
    """Load this exact race's saved BOATERS escape event; never substitute venue averages."""
    race_date = str(getattr(race, "race_date", None) or "").replace("-", "").replace("/", "")
    try:
        venue = int(race.venue)
    except (TypeError, ValueError):
        return None, None
    if not re.fullmatch(r"\d{8}", race_date) or venue not in range(1, 25):
        return None, None
    snapshot = _load_boaters_ai_snapshot(race_date, venue, race.race_no)
    if not snapshot:
        return None, None
    event = next(
        (item for item in (snapshot.get("events") or [])
         if int(item.get("boat") or 0) == 1 and "逃げ" in str(item.get("method") or "")),
        None,
    )
    return snapshot, event


def _apply_boaters_escape_adjustment(ranking, escape_event):
    """Apply a deliberately small, auditable score adjustment when both BOATERS values exist."""
    rows = [dict(row) for row in ranking]
    probability = average = None
    if escape_event:
        try:
            probability = float(escape_event.get("probability"))
            average = float(escape_event.get("venue_average"))
            if not (0 <= probability <= 100 and 0 <= average <= 100):
                probability = average = None
        except (TypeError, ValueError):
            probability = average = None
    difference = probability - average if probability is not None and average is not None else None
    adjustment = max(-0.06, min(0.06, difference * 0.0015)) if difference is not None else 0.0
    for row in rows:
        base_score = float(row.get("base_score", row.get("score", 0.5)))
        row["base_score"] = round(base_score, 5)
        row["boaters_adjustment"] = round(adjustment if int(row.get("boat", 0)) == 1 else 0.0, 5)
        row["score"] = round(max(0.0, min(1.0, base_score + row["boaters_adjustment"])), 5)
        row["score_percent"] = round(row["score"] * 100, 1)
    rows.sort(key=lambda row: (-row["score"], row["boat"]))
    return rows, {
        "applied": difference is not None,
        "boat": 1,
        "escape_probability": probability,
        "venue_average": average,
        "difference_points": round(difference, 1) if difference is not None else None,
        "score_adjustment": round(adjustment, 5),
        "note": (
            "BOATERS逃げ確率と場平均の差を1号艇の総合スコアに小幅反映（最大±6点）。"
            if difference is not None else
            "BOATERS逃げ確率または場平均が未取得のため補正なし。従来AIスコアを使用。"
        ),
    }


@app.post("/api/rank")
def rank(
    req: Race,
    background_tasks: BackgroundTasks,
    count: int = Query(default=2, ge=1, le=6),
):
    """Return the provisional ranking immediately; persist its audit record after responding."""
    base_ranking = rank_boats(req.boats)
    snapshot, escape_event = _boaters_escape_snapshot_for_race(req)
    ranking, boaters_adjustment = _apply_boaters_escape_adjustment(base_ranking, escape_event)
    # Apply the BOATERS sashi signal only if the AI's initial shortlist already
    # includes boat 2. External data must not promote boat 2 into the shortlist.
    initial_heads = [row["boat"] for row in ranking[:count]]
    sashi_event = next(
        (item for item in ((snapshot or {}).get("events") or [])
         if int(item.get("boat") or 0) == 2
         and "差し" in str(item.get("method") or "")
         and "まくり差し" not in str(item.get("method") or "")),
        None,
    ) if 2 in initial_heads else None
    sashi_probability = sashi_average = None
    if sashi_event:
        try:
            sashi_probability = float(sashi_event.get("probability"))
            sashi_average = float(sashi_event.get("venue_average"))
            if not (0 <= sashi_probability <= 100 and 0 <= sashi_average <= 100):
                sashi_probability = sashi_average = None
        except (TypeError, ValueError):
            sashi_probability = sashi_average = None
    sashi_difference = (
        sashi_probability - sashi_average
        if sashi_probability is not None and sashi_average is not None else None
    )
    sashi_adjustment = (
        max(-0.06, min(0.06, sashi_difference * 0.0015))
        if sashi_difference is not None else 0.0
    )
    if sashi_difference is not None:
        for row in ranking:
            base_score = float(row.get("score", 0.5))
            row["boaters_sashi_adjustment"] = round(sashi_adjustment if int(row.get("boat", 0)) == 2 else 0.0, 5)
            row["score"] = round(max(0.0, min(1.0, base_score + row["boaters_sashi_adjustment"])), 5)
            row["score_percent"] = round(row["score"] * 100, 1)
        ranking.sort(key=lambda row: (-row["score"], row["boat"]))
    boaters_sashi_adjustment = {
        "applied": sashi_difference is not None,
        "condition_met": 2 in initial_heads,
        "boat": 2,
        "sashi_probability": sashi_probability,
        "venue_average": sashi_average,
        "difference_points": round(sashi_difference, 1) if sashi_difference is not None else None,
        "score_adjustment": round(sashi_adjustment, 5),
        "note": (
            "AIの初期候補に2号艇が含まれたため、同一レースのBOATERS差し確率と場平均の差を2号艇の順位に小幅反映（最大±6点）。"
            if sashi_difference is not None else
            "AIの初期候補に2号艇が含まれない、または同一レースの差し確率・場平均が未取得のため補正なし。"
        ),
    }
    # Never break a complete score tie by lane number and present it as an AI pick.
    # A flat ranking means the submitted metrics contain no usable separation.
    has_signal = bool(ranking) and (ranking[0]["score"] != ranking[-1]["score"])
    scenarios = estimate_race_scenarios(req.boats, ranking) if has_signal else None
    recommended_heads = [row["boat"] for row in ranking[:count]] if has_signal else []
    note = (
        f"暫定スコアによる上位{count}艇です。的中確率ではありません。"
        if has_signal else
        "選定保留：6艇の入力データに差がなく、順位を判定できません。選手・モーター・コース勝率、展示タイム、展示STを確認して再実行してください。"
    )
    # Database latency must not hold the interactive AI head-selection request open.
    background_tasks.add_task(
        provider.save_race_prediction, req, ranking, scenarios, heads=recommended_heads,
        feature_evidence=_build_feature_evidence(req, ranking)
    )
    background_tasks.add_task(
        provider.save_scenario_predictions, req, scenarios, ranking, prediction_source="manual",
        race_date=req.race_date
    )
    coverage = {
        "exhibition": sum(1 for boat in req.boats if boat.exhibition_time is not None),
        "start_timing": sum(1 for boat in req.boats if boat.start_timing is not None and math.isfinite(float(boat.start_timing))),
        "racer_win_rate": sum(1 for boat in req.boats if boat.racer_win_rate > 0),
        "motor_win_rate": sum(1 for boat in req.boats if boat.motor_win_rate > 0),
        "course_win_rate": sum(1 for boat in req.boats if boat.course_win_rate > 0),
        "national_entry_rates": sum(1 for boat in req.boats if boat.national_top2_rate is not None or boat.national_top3_rate is not None),
        "local_entry_rates": sum(1 for boat in req.boats if boat.local_top2_rate is not None or boat.local_top3_rate is not None),
        "motor_entry_rates": sum(1 for boat in req.boats if boat.motor_top2_rate is not None or boat.motor_top3_rate is not None),
        "boat_entry_rates": sum(1 for boat in req.boats if boat.boat_top2_rate is not None or boat.boat_top3_rate is not None),
        "entry_course_top3_rate": sum(1 for boat in req.boats if boat.entry_course_top3_rate is not None),
        "entry_course_average_st": sum(1 for boat in req.boats if boat.entry_course_average_st is not None),
        "entry_course_start_order": sum(1 for boat in req.boats if boat.entry_course_start_order is not None),
        "total_boats": 6,
    }
    coverage_note = (
        "展示・STのどちらかに未入力艇があります。未入力値は推測せず中立扱いのため、候補順位は暫定です。"
        if coverage["exhibition"] < 6 or coverage["start_timing"] < 6 else
        "展示タイム・STは6艇分そろっています。"
    )
    return {
        "boat_ranking": ranking,
        "scenario_probabilities": scenarios,
        "boaters_escape_adjustment": boaters_adjustment,
        "boaters_sashi_adjustment": boaters_sashi_adjustment,
        "recommended_heads": recommended_heads,
        "selection_limit": count,
        "data_coverage": coverage,
        "experimental_course_ranking": [
            {"rank": row["experimental_rank"], "boat": row["boat"],
             "score": row["experimental_score"], "score_percent": row["experimental_score_percent"],
             "evidence": row["experimental_course_evidence"]}
            for row in sorted(ranking, key=lambda item: item["experimental_rank"])
        ],
        "experimental_course_note": "公式の実進入コース別3連対率・平均ST・スタート順を使った検証専用順位です。現行の買い目選定には未使用です。",
        "note": note + " " + coverage_note + " " + boaters_adjustment["note"]
    }

_boaters_ai_snapshots = {}
_boaters_ai_retry_after = None
_boaters_ai_fetch_status = {"attempted": 0, "saved": 0, "not_published": 0, "blocked": False, "retry_after": None, "last_attempt_at": None, "last_error": None}


async def _fetch_and_save_boaters_ai_snapshot(race_date, venue, race_no):
    """Fetch the public BOATERS AI展開 page server-side and persist its visible probabilities."""
    global _boaters_ai_retry_after
    now = datetime.now(_AUTO_TZ)
    if _boaters_ai_retry_after is not None:
        if now < _boaters_ai_retry_after:
            return {"saved": False, "reason": "server_fetch_cooldown"}
        _boaters_ai_retry_after = None
        _boaters_ai_fetch_status.update({"blocked": False, "retry_after": None})
    slug = BOATERS_SLUGS.get(int(venue))
    if not slug:
        return {"saved": False, "reason": "unknown_venue"}
    date_label = f"{race_date[:4]}-{race_date[4:6]}-{race_date[6:]}"
    url = f"https://boaters-boatrace.com/race/{slug}/{date_label}/{int(race_no)}R/data"
    _boaters_ai_fetch_status["attempted"] += 1
    _boaters_ai_fetch_status["last_attempt_at"] = datetime.now(_AUTO_TZ).isoformat(timespec="seconds")
    try:
        import httpx
        async with httpx.AsyncClient(
            timeout=12.0, follow_redirects=True,
            headers={
                "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Version/17.0 Mobile/15E148 Safari/604.1",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "ja,en-US;q=0.8,en;q=0.6",
                "Referer": "https://boaters-boatrace.com/",
            },
        ) as client:
            response = await client.get(url)
        if response.status_code == 403:
            # Cool down after a temporary denial, then retry on a later scan.
            _boaters_ai_retry_after = datetime.now(_AUTO_TZ) + timedelta(minutes=10)
            _boaters_ai_fetch_status.update({
                "blocked": True,
                "retry_after": _boaters_ai_retry_after.isoformat(timespec="seconds"),
                "last_error": "BOATERS HTTP 403（10分後に再試行）",
            })
            return {"saved": False, "reason": "http_403_cooldown"}
        if response.status_code == 404:
            _boaters_ai_fetch_status["not_published"] += 1
            return {"saved": False, "reason": "not_published"}
        response.raise_for_status()
        parser = _BoatersTableParser()
        parser.feed(response.text or "")
        page_text = re.sub(r"\s+", " ", " ".join(parser.text_parts))
        pattern = re.compile(r"([1-6])\s*が\s*[「『]([^」』]+)[」』]\s*の確率\s*今レース\s*(\d+(?:\.\d+)?)\s*%\s*場平均\s*(\d+(?:\.\d+)?)\s*%")
        events = [
            {"boat": int(m.group(1)), "method": m.group(2).strip(),
             "probability": round(float(m.group(3)), 1), "venue_average": round(float(m.group(4)), 1)}
            for m in pattern.finditer(page_text)
        ]
        if not events:
            _boaters_ai_fetch_status["last_error"] = "AI確率の表示をページ本文から検出できません"
            return {"saved": False, "reason": "parse_empty"}
        snapshot = {
            "date": race_date, "venue": int(venue), "race_no": int(race_no),
            "events": events, "source": "BOATERS server auto",
            "source_url": url,
            "captured_at": datetime.now(_AUTO_TZ).isoformat(timespec="seconds"),
        }
        if not await asyncio.to_thread(_ensure_boaters_ai_storage):
            _boaters_ai_fetch_status["last_error"] = "DB unavailable"
            return {"saved": False, "reason": "db_unavailable"}
        def _save_snapshot():
            with provider._db_connect() as db:
                db.execute("""INSERT INTO boaters_ai_snapshots
                    (race_date, venue_code, race_no, snapshot_json, captured_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(race_date, venue_code, race_no) DO UPDATE SET
                    snapshot_json=excluded.snapshot_json, captured_at=excluded.captured_at""",
                    (race_date, str(int(venue)), int(race_no),
                     json.dumps(snapshot, ensure_ascii=False), snapshot["captured_at"]))
        await asyncio.to_thread(_save_snapshot)
        _boaters_ai_snapshots[f"{race_date}:{int(venue)}:{int(race_no)}"] = snapshot
        _boaters_ai_fetch_status["saved"] += 1
        _boaters_ai_fetch_status["last_error"] = None
        return {"saved": True, "event_count": len(events)}
    except Exception as exc:
        _boaters_ai_fetch_status["last_error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
        logger.warning("BOATERS_AI_AUTO_FETCH_FAILED race=%s-%sR error=%s", venue, race_no, _boaters_ai_fetch_status["last_error"])
        return {"saved": False, "reason": type(exc).__name__}



def _ensure_boaters_ai_storage():
    if not provider._db_available:
        return False
    with provider._db_connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS boaters_ai_snapshots (
            race_date TEXT NOT NULL, venue_code TEXT NOT NULL, race_no INTEGER NOT NULL,
            snapshot_json TEXT NOT NULL, captured_at TEXT NOT NULL,
            PRIMARY KEY (race_date, venue_code, race_no)
        )""")
    return True

def _load_boaters_ai_snapshot(race_date, venue, race_no):
    key = f"{race_date}:{venue}:{race_no}"
    snapshot = _boaters_ai_snapshots.get(key)
    if snapshot:
        return snapshot
    if not _ensure_boaters_ai_storage():
        return None
    with provider._db_connect() as db:
        row = db.execute(
            "SELECT snapshot_json FROM boaters_ai_snapshots WHERE race_date=? AND venue_code=? AND race_no=?",
            (race_date, str(venue), int(race_no))
        ).fetchone()
    if not row:
        # Older race data may use a zero-padded venue code.
        with provider._db_connect() as db:
            rows = db.execute(
                "SELECT venue_code, snapshot_json FROM boaters_ai_snapshots WHERE race_date=? AND race_no=?",
                (race_date, int(race_no))
            ).fetchall()
        row = next((item for item in rows if str(item[0]).strip().zfill(2) == str(venue).zfill(2)), None)
    if not row:
        return None
    try:
        snapshot = json.loads(row[0] if len(row) == 1 else row[1])
    except (ValueError, TypeError):
        return None
    _boaters_ai_snapshots[key] = snapshot
    return snapshot

def _boaters_ai_result_comparison(race_date, venue, race_no, snapshot):
    if not provider._db_available or not snapshot:
        return None
    try:
        with provider._db_connect() as db:
            rows = db.execute(
                "SELECT venue_code, actual_order_json FROM race_evaluations WHERE race_date=? AND race_no=?",
                (race_date, int(race_no))
            ).fetchall()
        wanted = str(venue).strip().zfill(2)
        row = next((item for item in rows if str(item[0]).strip().zfill(2) == wanted), None)
        if not row:
            return {"available": False, "note": "確定着順の自動照合待ちです。"}
        actual = json.loads(row[1] or "[]")
        if not isinstance(actual, list) or not actual:
            return {"available": False, "note": "確定着順データがまだありません。"}
        events = snapshot.get("events") or []
        if not events:
            return {"available": False, "note": "比較できる展開確率がありません。"}
        top_event = max(events, key=lambda item: float(item.get("probability") or 0))
        actual_winner = int(actual[0])
        predicted_boat = int(top_event.get("boat") or 0)
        return {
            "available": True, "actual_order": actual,
            "predicted_boat": predicted_boat, "predicted_method": top_event.get("method"),
            "predicted_probability": float(top_event.get("probability") or 0),
            "winner_match": predicted_boat == actual_winner,
            "actual_winner": actual_winner,
            "note": "最高確率イベントの艇と実際の1着艇を比較。決まり手そのものの一致判定ではありません。"
        }
    except (sqlite3.Error, ValueError, TypeError, KeyError, IndexError):
        return {"available": False, "note": "確定結果との照合データを読み取れませんでした。"}

@app.post("/api/boaters-ai/safari-import")
async def import_boaters_ai_snapshot(request: Request):
    """Receive visible BOATERS AI展開予想 values from the user's Safari bookmarklet."""
    try:
        raw = await request.body()
        payload = json.loads(raw.decode("utf-8"))
        race_date = str(payload.get("date") or "")
        venue = int(payload.get("venue") or 0)
        race_no = int(payload.get("race_no") or 0)
        if not re.fullmatch(r"\d{8}", race_date) or venue not in range(1, 25) or race_no not in range(1, 13):
            raise ValueError("日付・競艇場・レース番号が正しくありません。")
        events = payload.get("events")
        if not isinstance(events, list) or len(events) > 12:
            raise ValueError("AI展開予想データの形式が正しくありません。")
        clean_events = []
        for item in events:
            if not isinstance(item, dict):
                continue
            boat = int(item.get("boat") or 0)
            method = str(item.get("method") or "").strip()
            probability = float(item.get("probability"))
            average = item.get("venue_average")
            average = float(average) if average is not None else None
            if boat not in range(1, 7) or not method or not 0 <= probability <= 100:
                continue
            if average is not None and not 0 <= average <= 100:
                continue
            clean_events.append({"boat": boat, "method": method, "probability": round(probability, 1),
                                 "venue_average": round(average, 1) if average is not None else None})
        # Metrics-only submissions are valid; some BOATERS pages expose rates before scenario text.
        raw_metrics = payload.get("metrics") or {}
        period = str(raw_metrics.get("period") or "不明").strip()[:30]
        # Never persist an unverified period or a partial/misaligned six-boat table.
        allowed_periods = {"直近10走", "直近6ヶ月", "当地", "今期", "SG/G1~3", "SG/G1～3"}
        period_verified = period in allowed_periods
        clean_metrics = {"period": period if period_verified else "不明", "boats": [], "periods": {}, "row_alignment_verified": False, "read_mode": "unverified"}
        for item in (raw_metrics.get("boats") or [])[:6]:
            if not isinstance(item, dict):
                continue
            boat = int(item.get("boat") or 0)
            if boat not in range(1, 7):
                continue
            clean_item = {"boat": boat}
            for key in ("ai_top3", "top2", "top3", "first", "second", "third"):
                value = item.get(key)
                if value is None:
                    continue
                value = float(value)
                if 0 <= value <= 100:
                    clean_item[key] = round(value, 1)
            # BOATERS may provide 1着率 and 2着率 separately.
            # Normalize 2連対率 once so every consumer sees the same metric.
            if "top2" not in clean_item and "first" in clean_item and "second" in clean_item:
                combined_top2 = round(clean_item["first"] + clean_item["second"], 1)
                if 0 <= combined_top2 <= 100:
                    clean_item["top2"] = combined_top2
            if len(clean_item) > 1:
                clean_metrics["boats"].append(clean_item)
        # Accept only all-five-field rows explicitly verified by the Userscript's
        # semantic table or same-row container parser. Six labels alone are not proof.
        required_metric_keys = ("ai_top3", "top3", "first", "second", "third")
        alignment_verified = raw_metrics.get("row_alignment_verified") is True
        read_mode = str(raw_metrics.get("read_mode") or "unverified")[:40]
        valid_boats = len(clean_metrics["boats"]) == 6 and {x["boat"] for x in clean_metrics["boats"]} == set(range(1, 7))
        valid_fields = valid_boats and all(all(key in row for key in required_metric_keys) for row in clean_metrics["boats"])
        if period_verified and alignment_verified and read_mode in {"semantic-table", "row-container"} and valid_fields:
            clean_metrics["row_alignment_verified"] = True
            clean_metrics["read_mode"] = read_mode
        else:
            clean_metrics["boats"] = []
            clean_metrics["period"] = "不明"

        # Preserve only previously verified metrics. Legacy coordinate-based values
        # are deliberately suppressed until replaced by a verified capture.
        previous = _load_boaters_ai_snapshot(race_date, venue, race_no) or {}
        previous_metrics = previous.get("metrics") or {}
        if previous_metrics.get("row_alignment_verified") is True:
            clean_metrics["periods"] = dict(previous_metrics.get("periods") or {})
        if clean_metrics["boats"]:
            clean_metrics["periods"][period] = {
                "boats": clean_metrics["boats"],
                "captured_at": datetime.now(_AUTO_TZ).isoformat(timespec="seconds"),
                "row_alignment_verified": True,
                "read_mode": read_mode
            }
        elif previous_metrics.get("row_alignment_verified") is True:
            clean_metrics["boats"] = previous_metrics.get("boats") or []
            clean_metrics["period"] = previous_metrics.get("period") or "不明"
            clean_metrics["row_alignment_verified"] = True
            clean_metrics["read_mode"] = previous_metrics.get("read_mode") or "verified"
        if not clean_events:
            clean_events = previous.get("events") or []
        if not clean_metrics["boats"] and not clean_metrics["periods"] and not clean_events:
            raise ValueError("有効なAI展開・連対率データがありません。")
        snapshot = {
            "date": race_date, "venue": venue, "race_no": race_no,
            "events": clean_events, "metrics": clean_metrics,
            "source": "BOATERS Safari連携",
            "source_url": str(payload.get("source_url") or "")[:500],
            "captured_at": datetime.now(_AUTO_TZ).isoformat(timespec="seconds"),
        }
        _boaters_ai_snapshots[f"{race_date}:{venue}:{race_no}"] = snapshot
        if _ensure_boaters_ai_storage():
            with provider._db_connect() as db:
                db.execute("""INSERT INTO boaters_ai_snapshots
                    (race_date, venue_code, race_no, snapshot_json, captured_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(race_date, venue_code, race_no) DO UPDATE SET
                    snapshot_json=excluded.snapshot_json, captured_at=excluded.captured_at""",
                    (race_date, str(venue), race_no, json.dumps(snapshot, ensure_ascii=False), snapshot["captured_at"]))
        return {"accepted": True, "event_count": len(clean_events), "metrics_saved": bool(clean_metrics["boats"]), "metrics_boats_count": len(clean_metrics["boats"]), "captured_at": snapshot["captured_at"], "persisted": bool(provider._db_available)}
    except (ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc) or "BOATERS AIデータを解析できません。") from exc


@app.get("/api/boaters-ai/{venue}/{race_no}")
def get_boaters_ai_snapshot(venue: int, race_no: int, race_date: str):
    if venue not in range(1, 25) or race_no not in range(1, 13) or not re.fullmatch(r"\d{8}", race_date or ""):
        raise HTTPException(status_code=422, detail="日付・競艇場・レース番号が正しくありません。")
    snapshot = _load_boaters_ai_snapshot(race_date, venue, race_no)
    if not snapshot:
        return {"available": False, "note": "締切14分前を目安にサーバーがBOATERS AI展開予想を自動取得します。公開前・取得制限中は未受信のまま表示されます。"}
    snapshot = dict(snapshot)
    metrics = dict(snapshot.get("metrics") or {})
    if metrics.get("row_alignment_verified") is not True:
        metrics = {"period": "不明", "boats": [], "periods": {}, "row_alignment_verified": False,
                   "note": "旧形式の座標読み取りデータは艇番号との対応が未検証のため非表示です。BOATERSから最新版Userscriptで再取得してください。"}
    snapshot["metrics"] = metrics
    comparison = _boaters_ai_result_comparison(race_date, venue, race_no, snapshot)
    return {"available": True, **snapshot, "result_comparison": comparison}


@app.post("/api/analyze")
def analyze(req: AnalyzeRequest):
    base_ranking = rank_boats(req.race.boats)
    boaters_snapshot, boaters_escape_event = _boaters_escape_snapshot_for_race(req.race)
    ranking, boaters_adjustment = _apply_boaters_escape_adjustment(base_ranking, boaters_escape_event)
    scenarios = estimate_race_scenarios(req.race.boats, ranking)
    candidates = candidate_tickets(req.heads)
    priced = priced_tickets(candidates, req.odds)
    rideside_live_ranking = rank_rideside_boats(
        req.race.boats, (boaters_snapshot or {}).get("events") or []
    )
    rideside_independent_tickets_list = independent_rideside_tickets(rideside_live_ranking)
    rideside_independent_priced = priced_tickets(rideside_independent_tickets_list, req.odds)
    rideside_independent_candidates = [
        {"ticket": ticket, "odds": rideside_independent_priced.get(ticket)}
        for ticket in rideside_independent_tickets_list
    ]
    total = round(combined_odds(priced), 4) if priced else None
    missing_odds = len(candidates) - len(priced)
    score_by_boat = {int(row["boat"]): float(row["score"]) for row in ranking}
    odds_by_ticket = priced
    ticket_priority = []
    for ticket in candidates:
        head, second, third = (int(part) for part in ticket.split("-"))
        priority_score = score_by_boat.get(second, 0.0) + score_by_boat.get(third, 0.0)
        ticket_priority.append({
            "ticket": ticket,
            "priority_score": round(priority_score, 5),
            "second_score": round(score_by_boat.get(second, 0.0) * 100, 1),
            "third_score": round(score_by_boat.get(third, 0.0) * 100, 1),
            "odds": odds_by_ticket.get(ticket),
            "odds_available": ticket in odds_by_ticket,
        })
    ticket_priority.sort(key=lambda item: (-item["priority_score"], item["ticket"]))
    by_boat = {b.boat: b for b in req.race.boats}
    exhibition_values = sorted(
        [b for b in req.race.boats if b.exhibition_time is not None],
        key=lambda b: b.exhibition_time
    )
    st_values = sorted(
        [b for b in req.race.boats if b.start_timing is not None and b.start_timing >= 0],
        key=lambda b: b.start_timing
    )
    exhibition_rank = {b.boat: i + 1 for i, b in enumerate(exhibition_values)}
    st_rank = {b.boat: i + 1 for i, b in enumerate(st_values)}
    ranking_position = {row["boat"]: i + 1 for i, row in enumerate(ranking)}
    ranking_by_boat = {row["boat"]: row for row in ranking}
    head_evidence = []
    for h in req.heads:
        boat = by_boat[h]
        head_evidence.append({
            "boat": h,
            "overall_rank": ranking_position.get(h),
            "score": ranking_by_boat.get(h, {}).get("score"),
            "score_percent": ranking_by_boat.get(h, {}).get("score_percent"),
            "exhibition_time": boat.exhibition_time,
            "exhibition_rank": exhibition_rank.get(h),
            "start_timing": boat.start_timing,
            "start_rank": st_rank.get(h),
            "course_number": boat.course_number,
        })
    exhibition_missing_boats = sorted(
        b.boat for b in req.race.boats
        if b.exhibition_time is None or not math.isfinite(float(b.exhibition_time))
    )
    st_missing_boats = sorted(
        b.boat for b in req.race.boats
        if b.start_timing is None or not math.isfinite(float(b.start_timing))
    )
    st_f_boats = sorted(
        b.boat for b in req.race.boats
        if b.start_timing is not None and math.isfinite(float(b.start_timing)) and b.start_timing < 0
    )
    evidence_coverage = {
        "exhibition": len(exhibition_values),
        "start_timing": len(st_values),
        "total_boats": 6,
        "exhibition_missing_boats": exhibition_missing_boats,
        "start_timing_missing_boats": st_missing_boats,
        "start_timing_f_boats": st_f_boats,
        "start_timing_numeric": sum(
            1 for b in req.race.boats
            if b.start_timing is not None and math.isfinite(float(b.start_timing))
        ),
    }
    if not priced or missing_odds > 0:
        judgement = "判定保留"
        judgement_reason = "買い目のオッズが不足しています。未取得オッズを補完・推測せず、全点確認後に再判定してください。"
    elif total is None or total < req.target_combined_odds:
        judgement = "見送り候補"
        judgement_reason = "合成オッズが設定目標に届いていません。"
    else:
        judgement = "条件クリア・最終確認へ"
        judgement_reason = "合成オッズの目標を満たしました。展示・ST・進入・直前情報を確認して最終判断してください。"

    # Select the six highest-ranked RIDE SIDE tickets when the full-set
    # combined odds are at or below 1.50. Priority is a relative score, not probability.
    selected_head_ranks = [ranking_position.get(h) for h in req.heads]
    evidence_complete = len(exhibition_values) == 6 and len(st_values) == 6
    selected_heads_top_two = bool(selected_head_ranks) and all(
        rank is not None and rank <= 2 for rank in selected_head_ranks
    )
    st_numeric_count = sum(
        1 for b in req.race.boats
        if b.start_timing is not None and math.isfinite(float(b.start_timing))
    )
    st_f_boats = sorted(
        b.boat for b in req.race.boats
        if b.start_timing is not None and math.isfinite(float(b.start_timing)) and b.start_timing < 0
    )
    # Independent inside-escape signal; informational only, never a gate for the six-ticket S tier.
    inside_boat = by_boat.get(1)
    inside_course_win_rate = (
        float(inside_boat.entry_course_win_rate)
        if inside_boat is not None and inside_boat.entry_course_win_rate is not None
        else None
    )
    inside_course_win_starts = int(inside_boat.entry_course_win_starts or 0) if inside_boat is not None else 0

    # Use the actual BOATERS AI 展開予想 "1が逃げ" probability for this exact race.
    # Historical course win rate remains supplementary evidence, not a substitute.
    boaters_escape_probability = (
        float(boaters_escape_event["probability"])
        if boaters_escape_event and boaters_escape_event.get("probability") is not None else None
    )
    boaters_escape_venue_average = (
        float(boaters_escape_event["venue_average"])
        if boaters_escape_event and boaters_escape_event.get("venue_average") is not None else None
    )
    boaters_escape_available = (
        boaters_escape_probability is not None and boaters_escape_venue_average is not None
    )
    escape_strong_margin = (
        boaters_escape_available
        and boaters_escape_probability >= boaters_escape_venue_average + 15.0
        and boaters_escape_probability >= boaters_escape_venue_average * 1.30
    )
    escape_f_exception = bool(
        escape_strong_margin
        and ranking_position.get(1) is not None and ranking_position.get(1) <= 2
        and exhibition_rank.get(1) is not None and exhibition_rank.get(1) <= 3
        and len(exhibition_values) == 6
        and st_numeric_count == 6
        and bool(st_f_boats)
    )
    inside_escape_checks = {
        "ai_top_two": ranking_position.get(1) is not None and ranking_position.get(1) <= 2,
        "boaters_escape_at_or_above_venue_average": (
            boaters_escape_available and boaters_escape_probability >= boaters_escape_venue_average
        ),
        "exhibition_top_three": exhibition_rank.get(1) is not None and exhibition_rank.get(1) <= 3,
        "st_top_three": st_rank.get(1) is not None and st_rank.get(1) <= 3,
        "strong_escape_margin": bool(escape_strong_margin),
        "f_exception_eligible": escape_f_exception,
    }
    # Keep the ordinary escape signal independent from the stricter F exception.
    # Strong-margin/F checks are additional exception evidence, not normal gates.
    inside_escape_candidate = all(inside_escape_checks[key] for key in (
        "ai_top_two", "boaters_escape_at_or_above_venue_average",
        "exhibition_top_three", "st_top_three",
    ))
    if inside_escape_candidate:
        inside_escape_label = "イン逃げ候補"
    elif not boaters_escape_available:
        inside_escape_label = "BOATERS逃げ確率未取得"
    elif not inside_escape_checks["boaters_escape_at_or_above_venue_average"]:
        inside_escape_label = "BOATERS逃げ確率が場平均未満"
    else:
        inside_escape_label = "イン逃げ条件未達"
    inside_escape_signal = {
        "candidate": inside_escape_candidate,
        "boaters_available": boaters_escape_available,
        "boaters_escape_probability": boaters_escape_probability,
        "boaters_escape_venue_average": boaters_escape_venue_average,
        "boaters_source": boaters_snapshot.get("source") if boaters_snapshot else None,
        "boaters_captured_at": boaters_snapshot.get("captured_at") if boaters_snapshot else None,
        "course_win_rate_available": inside_course_win_rate is not None and inside_course_win_starts >= 3,
        "course_win_rate_starts": inside_course_win_starts,
        "checks": inside_escape_checks,
        "boat": 1,
        "course_win_rate": inside_course_win_rate,
        "overall_rank": ranking_position.get(1),
        "exhibition_rank": exhibition_rank.get(1),
        "start_rank": st_rank.get(1),
        "label": inside_escape_label,
        "strong_escape_margin": bool(escape_strong_margin),
        "escape_margin_points": round(boaters_escape_probability - boaters_escape_venue_average, 1) if boaters_escape_available else None,
        "escape_average_multiple": round(boaters_escape_probability / boaters_escape_venue_average, 2) if boaters_escape_available and boaters_escape_venue_average > 0 else None,
        "f_exception_eligible": escape_f_exception,
        "f_boats": st_f_boats,
        "note": "通常はAI順位2位以内・場平均以上の逃げ確率・展示3位以内・有効ST3位以内で判定。例外は逃げ確率が場平均+15ポイント以上かつ1.30倍以上、1号艇AI順位2位以内、展示全6艇と1号艇展示3位以内、ST数値が全6艇取得済みでF艇がある場合に限り、Fを理由とする厚張り保留を解除します。ST未取得は例外対象外です。",
    }
    # Independent 1号艇逃げシナリオ: rank its own 1-head RIDE SIDE ticket set.
    inside_escape_candidates = candidate_tickets([1])
    inside_escape_priced = priced_tickets(inside_escape_candidates, req.odds)
    inside_escape_priority = []
    for ticket in inside_escape_candidates:
        _, second, third = (int(part) for part in ticket.split("-"))
        inside_escape_priority.append({
            "ticket": ticket,
            "priority_score": round(score_by_boat.get(second, 0.0) + score_by_boat.get(third, 0.0), 5),
            "odds": inside_escape_priced.get(ticket),
            "odds_available": ticket in inside_escape_priced,
        })
    inside_escape_priority.sort(key=lambda item: (-item["priority_score"], item["ticket"]))
    inside_escape_top_six = [
        {**row, "rank": index + 1}
        for index, row in enumerate(inside_escape_priority[:6])
    ]
    inside_escape_combined = (
        round(combined_odds({row["ticket"]: row["odds"] for row in inside_escape_top_six}), 4)
        if len(inside_escape_top_six) == 6 and all(row["odds_available"] for row in inside_escape_top_six) else None
    )
    inside_escape_signal.update({
        "top_tickets": inside_escape_top_six,
        "top_ticket_count": len(inside_escape_top_six),
        "top_six_combined_odds": inside_escape_combined,
        "top_six_note": "1号艇1着固定の独立ランキング。2・3着艇のAIスコア合計順で、オッズ取得済みの上位6点を表示。厚張り資金配分とは別枠です。",
    })
    # Independent BOATERS "差し" scenario: show a separate six-ticket list
    # only when the leading sashi event is at least as likely as 1号艇逃げ
    # and is not below the venue average. This remains a reference ranking.
    sashi_event = None
    if boaters_snapshot:
        sashi_events = [
            event for event in (boaters_snapshot.get("events") or [])
            if int(event.get("boat") or 0) == 2
            and "差し" in str(event.get("method") or "")
        ]
        if sashi_events:
            sashi_event = max(sashi_events, key=lambda event: float(event.get("probability") or 0))
    sashi_boat = int(sashi_event.get("boat")) if sashi_event else None
    sashi_probability = float(sashi_event.get("probability")) if sashi_event and sashi_event.get("probability") is not None else None
    sashi_venue_average = float(sashi_event.get("venue_average")) if sashi_event and sashi_event.get("venue_average") is not None else None
    sashi_escape_probability = boaters_escape_probability
    # Only surface the BOATERS sashi ticket set when boat 2 is actually
    # among the selected heads and is independently ranked in the AI top two.
    # The BOATERS rate is a supporting scenario signal, not a global score boost.
    sashi_ai_head_candidate = bool(
        2 in req.heads
        and ranking_position.get(2) is not None
        and ranking_position.get(2) <= 2
    )
    # User rule: when AI selects boat 2 as a head candidate, show the
    # independent sashi scenario. Do not suppress it by comparing sashi
    # probability with boat 1's escape probability or the venue average.
    sashi_candidate = bool(
        sashi_ai_head_candidate
        and sashi_boat == 2 and sashi_probability is not None
    )
    sashi_strong_margin = bool(
        sashi_boat == 2 and sashi_probability is not None and sashi_venue_average is not None
        and sashi_probability >= sashi_venue_average + 15.0
        and sashi_probability >= sashi_venue_average * 1.30
        and sashi_escape_probability is not None
        and sashi_probability >= sashi_escape_probability
    )
    sashi_f_exception = bool(
        sashi_strong_margin
        and ranking_position.get(2) is not None and ranking_position.get(2) <= 2
        and exhibition_rank.get(2) is not None and exhibition_rank.get(2) <= 3
        and len(exhibition_values) == 6
        and st_numeric_count == 6
        and bool(st_f_boats)
        and 2 not in st_f_boats
    )
    sashi_top_six = []
    sashi_combined = None
    if sashi_candidate:
        sashi_candidates = candidate_tickets([sashi_boat])
        sashi_priced = priced_tickets(sashi_candidates, req.odds)
        sashi_priority = []
        for ticket in sashi_candidates:
            _, second, third = (int(part) for part in ticket.split("-"))
            sashi_priority.append({
                "ticket": ticket,
                "priority_score": round(score_by_boat.get(second, 0.0) + score_by_boat.get(third, 0.0), 5),
                "odds": sashi_priced.get(ticket),
                "odds_available": ticket in sashi_priced,
            })
        sashi_priority.sort(key=lambda item: (-item["priority_score"], item["ticket"]))
        sashi_top_six = [
            {**row, "rank": index + 1}
            for index, row in enumerate(sashi_priority[:6])
        ]
        if len(sashi_top_six) == 6 and all(row["odds_available"] for row in sashi_top_six):
            sashi_combined = round(combined_odds({row["ticket"]: row["odds"] for row in sashi_top_six}), 4)
    sashi_scenario = {
        "candidate": sashi_candidate,
        "ai_head_candidate": sashi_ai_head_candidate,
        "boat": sashi_boat,
        "probability": sashi_probability,
        "venue_average": sashi_venue_average,
        "escape_probability": sashi_escape_probability,
        "top_tickets": sashi_top_six,
        "top_six_combined_odds": sashi_combined,
        "strong_margin": sashi_strong_margin,
        "f_exception_eligible": sashi_f_exception,
        "f_boats": st_f_boats,
        "note": "2号艇のBOATERS差し確率が1号艇逃げ確率以上かつ場平均以上の場合に参考表示。強力例外は場平均+15ポイント以上かつ1.30倍以上、2号艇AI上位2位・展示上位3位、展示全6艇・ST数値全6艇、2号艇自身にFなしの場合。差し艇1着固定の6点を別枠表示します。",
    }
    def build_boaters_head_scenario(target_boat, method_key, exclude_method=None):
        events = []
        if boaters_snapshot:
            for event in (boaters_snapshot.get("events") or []):
                method = str(event.get("method") or "")
                if int(event.get("boat") or 0) != target_boat:
                    continue
                if method_key not in method:
                    continue
                if exclude_method and exclude_method in method:
                    continue
                events.append(event)
        event = max(events, key=lambda item: float(item.get("probability") or 0)) if events else None
        probability = None
        venue_average = None
        if event:
            try:
                probability = float(event.get("probability")) if event.get("probability") is not None else None
                venue_average = float(event.get("venue_average")) if event.get("venue_average") is not None else None
            except (TypeError, ValueError):
                probability = venue_average = None
        # The AI ranking itself is the source of truth for head candidacy.
        # req.heads may be a separate/manual ticket selection and must not hide
        # a scenario when this boat is actually in the AI's top two.
        ai_head_candidate = bool(
            ranking_position.get(target_boat) is not None
            and ranking_position.get(target_boat) <= 2
        )
        candidate = bool(ai_head_candidate and probability is not None)
        top_tickets = []
        combined = None
        if candidate:
            candidates_for_head = candidate_tickets([target_boat])
            priced_for_head = priced_tickets(candidates_for_head, req.odds)
            priority = []
            for ticket in candidates_for_head:
                _, second, third = (int(part) for part in ticket.split("-"))
                priority.append({
                    "ticket": ticket,
                    "priority_score": round(score_by_boat.get(second, 0.0) + score_by_boat.get(third, 0.0), 5),
                    "odds": priced_for_head.get(ticket),
                    "odds_available": ticket in priced_for_head,
                })
            priority.sort(key=lambda item: (-item["priority_score"], item["ticket"]))
            top_tickets = [{**row, "rank": index + 1} for index, row in enumerate(priority[:6])]
            if len(top_tickets) == 6 and all(row["odds_available"] for row in top_tickets):
                combined = round(combined_odds({row["ticket"]: row["odds"] for row in top_tickets}), 4)
        return {
            "candidate": candidate,
            "ai_head_candidate": ai_head_candidate,
            "boat": target_boat,
            "method": method_key,
            "probability": probability,
            "venue_average": venue_average,
            "top_tickets": top_tickets,
            "top_six_combined_odds": combined,
            "note": "AI頭候補に対象艇が選ばれ、BOATERSの該当展開確率が取得できた場合に表示する独立参考ランキングです。順位は2・3着艇のAI評価合計による相対順位で、的中確率ではありません。",
        }

    makuri_sashi_scenario = build_boaters_head_scenario(3, "まくり差し")
    makuri_scenario = build_boaters_head_scenario(4, "まくり", exclude_method="まくり差し")
    # Build the ticket pool from genuinely saved, independent model forecasts.
    # Never fill a missing model with another model's tickets.
    model_ticket_sets = {}
    model_ticket_scores = {}
    model_keys = (
        ("new_ai_v2", "新AI v2"),
        ("legacy_ai", "従来AI"),
        ("rideside", "RIDE SIDE"),
        ("krestiva_character", "KRESTIVA AI"),
    )
    model_date = str(req.race.race_date or "").replace("-", "")
    model_venue = str(req.race.venue).strip().zfill(2)
    if provider._db_available and re.fullmatch(r"\d{8}", model_date):
        try:
            with provider._db_connect() as db:
                saved_model_rows = db.execute(
                    """SELECT model_key,tickets_json,ranking_json
                       FROM model_race_predictions
                       WHERE race_date=? AND CAST(venue_code AS INTEGER)=? AND race_no=?""",
                    (model_date, int(model_venue), int(req.race.race_no)),
                ).fetchall()
            for saved_key, tickets_raw, ranking_raw in saved_model_rows:
                if saved_key not in dict(model_keys):
                    continue
                try:
                    saved_tickets = json.loads(tickets_raw or "[]")
                except (TypeError, ValueError):
                    saved_tickets = []
                valid = []
                for raw_ticket in saved_tickets if isinstance(saved_tickets, list) else []:
                    ticket = str(raw_ticket).strip()
                    parts = ticket.split("-")
                    if len(parts) == 3 and all(part in {"1","2","3","4","5","6"} for part in parts) and len(set(parts)) == 3:
                        valid.append(ticket)
                if valid:
                    model_ticket_sets[saved_key] = list(dict.fromkeys(valid))
                    try:
                        saved_ranking = json.loads(ranking_raw or "[]")
                    except (TypeError, ValueError):
                        saved_ranking = []
                    model_ticket_scores[saved_key] = {
                        str(item.get("ticket")): float(item.get("score", item.get("priority_score", 0)) or 0)
                        for item in saved_ranking if isinstance(item, dict) and item.get("ticket")
                    } if isinstance(saved_ranking, list) else {}
        except Exception:
            logger.exception("FOUR_MODEL_TICKET_LOAD_FAILED date=%s venue=%s race=%s", model_date, model_venue, req.race.race_no)
    model_ticket_votes = {}
    for model_key, model_label in model_keys:
        for position, ticket in enumerate(model_ticket_sets.get(model_key, [])):
            entry = model_ticket_votes.setdefault(ticket, {"sources": [], "vote_score": 0.0})
            entry["sources"].append(model_label)
            # Each model contributes at most one equal vote; rank is a tie-breaker only.
            entry["vote_score"] += 1.0 + (max(0, 30-position) / 300.0)
    four_model_available = len(model_ticket_sets)
    unified_tickets = {}
    inside_ticket_set = set(inside_escape_candidates)
    unified_odds = {**odds_by_ticket, **inside_escape_priced}
    regular_ticket_set = set(candidates)
    model_pool_active = four_model_available > 0
    pool = set(model_ticket_votes) if model_pool_active else (regular_ticket_set | inside_ticket_set)
    for ticket in sorted(pool):
        head, second, third = (int(part) for part in ticket.split("-"))
        head_score = score_by_boat.get(head, 0.0)
        second_score = score_by_boat.get(second, 0.0)
        third_score = score_by_boat.get(third, 0.0)
        if model_pool_active:
            vote = model_ticket_votes[ticket]
            unified_score = vote["vote_score"]
            source_labels = list(vote["sources"])
            if ticket in inside_ticket_set:
                source_labels.append("BOATERSイン逃げ参考")
        else:
            unified_score = 0.40 * head_score + 0.30 * second_score + 0.30 * third_score
            if head == 1 and inside_escape_signal["candidate"]:
                unified_score *= 1.05
            source_labels = []
            if ticket in regular_ticket_set:
                source_labels.append("通常AI")
            if ticket in inside_ticket_set:
                source_labels.append("イン逃げ")
        unified_tickets[ticket] = {
            "ticket": ticket,
            "priority_score": round(unified_score, 6),
            "head_score": round(head_score * 100, 1),
            "second_score": round(second_score * 100, 1),
            "third_score": round(third_score * 100, 1),
            "odds": unified_odds.get(ticket),
            "odds_available": ticket in unified_odds,
            "sources": source_labels,
            "model_vote_count": len(model_ticket_votes.get(ticket, {}).get("sources", [])),
        }
    unified_sorted = sorted(unified_tickets.values(), key=lambda row: (-row["priority_score"], row["ticket"]))
    unified_top, unified_a, unified_cover = [], [], []
    for index, row in enumerate(unified_sorted):
        ranked = {**row, "rank": index + 1}
        if index < 6:
            ranked["grade"] = "本線"; unified_top.append(ranked)
        elif index < 12:
            ranked["grade"] = "Aランク"; unified_a.append(ranked)
        elif index < 18:
            ranked["grade"] = "抑え"; unified_cover.append(ranked)
    model_labels = [label for key, label in model_keys if key in model_ticket_sets]
    unified_ranking = {
        "top_six": unified_top, "a_rank": unified_a, "cover": unified_cover,
        "candidate_count": len(unified_sorted),
        "model_aggregation": model_pool_active,
        "available_models": model_labels,
        "missing_models": [label for key, label in model_keys if key not in model_ticket_sets],
        "model_count": four_model_available,
        "note": (
            "保存済みの独立モデル買い目を各モデル1票として統合。票数を優先し、同票は各モデル内の順位で補助。未保存モデルは補完していません。"
            if model_pool_active else
            "4モデルの独立買い目が未保存のため、従来の通常AI＋イン逃げ参考ランキングです。4モデル総合判定ではありません。"
        ),
    }
    f_exception_scenario = (
        "inside" if escape_f_exception and (
            not sashi_f_exception
            or (boaters_escape_probability - boaters_escape_venue_average) / max(boaters_escape_venue_average, 0.01)
            >= (sashi_probability - sashi_venue_average) / max(sashi_venue_average, 0.01)
        ) else "sashi" if sashi_f_exception else None
    )
    f_exception_tickets = inside_escape_top_six if f_exception_scenario == "inside" else sashi_top_six if f_exception_scenario == "sashi" else []
    six_ranked = (
        [row for row in f_exception_tickets if row.get("odds_available") and row.get("odds") is not None][:6]
        if f_exception_scenario else
        [row for row in ticket_priority if row.get("odds_available") and row.get("odds") is not None][:6]
    )
    stake_evidence_complete = evidence_complete or bool(f_exception_scenario)
    six_point_stakes = [900, 900, 800, 800, 800, 800]
    stake_tickets = [
        {
            "rank": index + 1,
            "ticket": row["ticket"],
            "odds": row["odds"],
            "priority_score": row["priority_score"],
            "stake_yen": six_point_stakes[index],
        }
        for index, row in enumerate(six_ranked)
    ]
    six_combined = round(combined_odds({row["ticket"]: row["odds"] for row in six_ranked}), 4) if len(six_ranked) == 6 else None
    stake_signal = {
        "status": "判定保留",
        "tier": "保留",
        "reason": "判定に必要なデータを確認しています。",
        "combined_odds": total,
        "six_ticket_combined_odds": six_combined,
        "evidence_complete": stake_evidence_complete,
        "standard_evidence_complete": evidence_complete,
        "escape_f_exception": escape_f_exception,
        "sashi_f_exception": sashi_f_exception,
        "f_exception_scenario": f_exception_scenario,
        "selected_heads_top_two": selected_heads_top_two,
        "inside_escape": inside_escape_signal,
        "all_odds_complete": bool(priced) and missing_odds == 0,
        "stake_tickets": stake_tickets,
        "stake_ticket_count": len(stake_tickets),
        "budget_yen": 5000,
        "budget_policy": "6点合計5,000円。上位2点に各900円、残り4点に各800円。",
    }
    if not priced or missing_odds > 0 or total is None:
        stake_signal.update(status="判定保留", tier="保留",
                            reason="28点すべてのオッズがそろっていません。")
    elif total < 1.0:
        stake_signal.update(status="見送り", tier="見送り",
                            reason="28点全体の合成オッズが1.0倍未満です。")
    elif total <= 1.5:
        if not stake_evidence_complete:
            stake_signal.update(status="判定保留", tier="保留",
                                reason="合成オッズは1.50倍以下ですが、展示6艇・有効ST6艇、または強力なイン逃げF例外の条件を満たしていません。")
        elif not selected_heads_top_two:
            stake_signal.update(status="見送り候補", tier="見送り",
                                reason="頭候補の順位がAI上位2艇で確認できません。低い合成オッズだけを理由に6点厚張りには進みません。")
        elif len(stake_tickets) != 6:
            stake_signal.update(status="判定保留", tier="保留",
                                reason="AI優先順位上位6点のオッズがそろいません。")
        else:
            stake_signal.update(status="6点厚張り候補", tier="S",
                                reason=(("強力な"+("イン逃げ" if f_exception_scenario=="inside" else "2号艇差し")+"例外：場平均+15ポイント以上かつ1.30倍以上。対象艇AI上位2位・展示上位3位・展示全6艇・ST数値全6艇を確認。F艇 "+ "・".join(str(x)+"号艇" for x in st_f_boats) + "を警告し、対象シナリオのAI上位6点を候補表示します。") if f_exception_scenario else
                                "28点全体の合成オッズが1.50倍以下で、展示・有効ST各6艇分と頭候補AI上位2艇を確認。AI買い目優先順位トップ6を候補表示します。購入はオッズ・展開を最終確認してください。"))
    elif total <= 2.5 and evidence_complete and selected_heads_top_two:
        stake_signal.update(status="通常ベット候補", tier="A",
                            reason="厚張り条件外です。通常ベットとして確認してください。")
    else:
        stake_signal.update(status="見送り候補", tier="見送り",
                            reason="合成オッズまたは予想データが設定条件を満たしていません。")

    # Save genuinely generated live model variants independently for later same-race evaluation.
    # The base ranker is retained as legacy_ai; the BOATERS-adjusted RIDE SIDE output is stored separately.
    model_race_date = getattr(req.race, "race_date", None) or datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
    legacy_heads = [int(row["boat"]) for row in base_ranking[:2]]
    legacy_tickets = candidate_tickets(legacy_heads) if legacy_heads else []
    provider.save_model_race_prediction(
        model_race_date, req.race.venue, req.race.race_no, "legacy_ai",
        legacy_heads, base_ranking, legacy_tickets, None, "live_base_ranker",
        preserve_existing=True
    )
    rideside_model_ranking = rank_rideside_boats(
        req.race.boats, (boaters_snapshot or {}).get("events") or []
    )
    rideside_model_heads = [int(row["boat"]) for row in rideside_model_ranking[:2]]
    provider.save_model_race_prediction(
        model_race_date, req.race.venue, req.race.race_no, "rideside",
        rideside_model_heads, rideside_model_ranking,
        independent_rideside_tickets(rideside_model_ranking), None, "live_independent_rideside_v1",
        preserve_existing=True
    )
    # Save the two remaining independent models from the same live, pre-race
    # snapshot. New AI v2 keeps its strict six-boat ST and course-history gates;
    # the character model has its own six-boat ranking and ticket generator.
    model_race_date = str(model_race_date).replace("-", "")
    live_st_complete = (
        len(req.race.boats) == 6
        and all(
            boat.start_timing is not None
            and math.isfinite(float(boat.start_timing))
            for boat in req.race.boats
        )
    )
    live_course_complete = _course_history_evidence_complete(req.race)
    try:
        if live_st_complete and live_course_complete:
            new_ai_live_ranking = rank_new_ai_boats(
                req.race.boats, (boaters_snapshot or {}).get("events") or []
            )
            _attach_course_history_provenance(req.race, new_ai_live_ranking)
            if len(new_ai_live_ranking) == 6:
                new_ai_live_heads = [int(row["boat"]) for row in new_ai_live_ranking[:2]]
                new_ai_live_saved = provider.save_model_race_prediction(
                    model_race_date, req.race.venue, req.race.race_no, "new_ai_v2",
                    new_ai_live_heads, new_ai_live_ranking,
                    candidate_tickets(new_ai_live_heads), None,
                    "live_independent_new_ai_v2_st_course_complete",
                    preserve_existing=True
                )
                logger.info(
                    "LIVE_MODEL_SAVE_RESULT model=new_ai_v2 date=%s venue=%s race=%s saved=%s st_complete=%s course_complete=%s",
                    model_race_date, req.race.venue, req.race.race_no,
                    new_ai_live_saved, live_st_complete, live_course_complete,
                )
        else:
            logger.info(
                "LIVE_MODEL_SAVE_DEFERRED model=new_ai_v2 date=%s venue=%s race=%s st_complete=%s course_complete=%s",
                model_race_date, req.race.venue, req.race.race_no,
                live_st_complete, live_course_complete,
            )
    except Exception:
        logger.exception(
            "LIVE_MODEL_SAVE_FAILED model=new_ai_v2 date=%s venue=%s race=%s",
            model_race_date, req.race.venue, req.race.race_no,
        )
    try:
        character_live_ranking = rank_krestiva_character_boats(
            req.race.boats, (boaters_snapshot or {}).get("events") or []
        )
        if len(character_live_ranking) == 6:
            character_live_heads = [int(row["boat"]) for row in character_live_ranking[:2]]
            character_live_saved = provider.save_model_race_prediction(
                model_race_date, req.race.venue, req.race.race_no, "krestiva_character",
                character_live_heads, character_live_ranking,
                krestiva_character_tickets(character_live_ranking), None,
                "live_krestiva_character_v2",
                preserve_existing=True
            )
            logger.info(
                "LIVE_MODEL_SAVE_RESULT model=krestiva_character date=%s venue=%s race=%s saved=%s",
                model_race_date, req.race.venue, req.race.race_no, character_live_saved,
            )
        else:
            logger.warning(
                "LIVE_MODEL_SAVE_DEFERRED model=krestiva_character date=%s venue=%s race=%s ranking_count=%s",
                model_race_date, req.race.venue, req.race.race_no, len(character_live_ranking),
            )
    except Exception:
        logger.exception(
            "LIVE_MODEL_SAVE_FAILED model=krestiva_character date=%s venue=%s race=%s",
            model_race_date, req.race.venue, req.race.race_no,
        )
    # Generate the shadow course-history model only when all six boats have prior-course evidence.
    # This keeps missing historical features from silently becoming a fake new-AI prediction.
    course_evidence_complete = _course_history_evidence_complete(req.race)
    experimental_ranking = sorted(
        [dict(row) for row in ranking],
        key=lambda row: (-float(row.get("experimental_score") or 0), int(row["boat"]))
    )
    _attach_course_history_provenance(req.race, experimental_ranking)
    if course_evidence_complete and len(experimental_ranking) == 6:
        experimental_heads = [int(row["boat"]) for row in experimental_ranking[:2]]
        experimental_tickets = candidate_tickets(experimental_heads)
        provider.save_model_race_prediction(
            model_race_date, req.race.venue, req.race.race_no, "new_ai",
            experimental_heads, experimental_ranking, experimental_tickets, None,
            "live_course_history_shadow_full_evidence"
        )

    provider.save_race_prediction(
        req.race, ranking, scenarios, heads=req.heads,
        combined_odds=total,
        stake_tier=(
            "見送り候補"
            if judgement == "見送り候補" or stake_signal.get("status") in ("見送り", "見送り候補")
            else (stake_signal.get("tier") or stake_signal.get("status"))
        ),
        feature_evidence=_build_feature_evidence(req.race, ranking),
    )

    # Persist an explicit pass-decision snapshot only when the live analysis says
    # this race should be skipped. A missing independent model must remain pending:
    # never judge a pass as correct from a partial model-ticket set.
    pass_verdict = (
        "見送り候補"
        if judgement == "見送り候補" or stake_signal.get("status") in ("見送り", "見送り候補")
        else None
    )
    if pass_verdict and getattr(provider, "_db_available", False):
        try:
            pass_model_keys = ("new_ai_v2", "legacy_ai", "rideside", "krestiva_character")
            saved_pass_models = {}
            with provider._db_connect() as db:
                pass_rows = db.execute(
                    """SELECT model_key,tickets_json FROM model_race_predictions
                       WHERE race_date=? AND CAST(venue_code AS INTEGER)=? AND race_no=?""",
                    (model_race_date, int(req.race.venue), int(req.race.race_no)),
                ).fetchall()
                for saved_key, tickets_raw in pass_rows:
                    if saved_key not in pass_model_keys:
                        continue
                    try:
                        raw_tickets = json.loads(tickets_raw or "[]")
                    except (TypeError, ValueError):
                        raw_tickets = []
                    valid_tickets = []
                    for raw_ticket in raw_tickets if isinstance(raw_tickets, list) else []:
                        ticket = str(raw_ticket).strip()
                        parts = ticket.split("-")
                        if len(parts) == 3 and all(part in {"1","2","3","4","5","6"} for part in parts) and len(set(parts)) == 3:
                            valid_tickets.append(ticket)
                    if valid_tickets:
                        saved_pass_models[saved_key] = list(dict.fromkeys(valid_tickets))
                four_models_complete = all(saved_pass_models.get(key) for key in pass_model_keys)
                ticket_union = (
                    sorted({ticket for key in pass_model_keys for ticket in saved_pass_models[key]})
                    if four_models_complete else []
                )
                pass_evidence = {
                    "ticket_union": ticket_union,
                    "model_tickets": saved_pass_models,
                    "models_available": [key for key in pass_model_keys if saved_pass_models.get(key)],
                    "missing_models": [key for key in pass_model_keys if not saved_pass_models.get(key)],
                    "four_models_complete": four_models_complete,
                    "combined_odds": total,
                    "target_combined_odds": req.target_combined_odds,
                    "judgement_status": judgement,
                    "judgement_reason": judgement_reason,
                    "stake_tier": str(stake_signal.get("tier") or ""),
                    "stake_status": str(stake_signal.get("status") or ""),
                    "stake_reason": str(stake_signal.get("reason") or ""),
                    "explicit_skip_source": (
                        "race_judgement" if judgement == "見送り候補"
                        else "low_odds_stake_signal"
                    ),
                }
                db.execute("""CREATE TABLE IF NOT EXISTS ai_pass_decisions (
                    race_date TEXT NOT NULL, venue_code TEXT NOT NULL, race_no INTEGER NOT NULL,
                    verdict TEXT NOT NULL, reasons_json TEXT NOT NULL, evidence_json TEXT NOT NULL,
                    created_at TEXT NOT NULL, PRIMARY KEY(race_date,venue_code,race_no)
                )""")
                db.execute("""INSERT INTO ai_pass_decisions
                    (race_date,venue_code,race_no,verdict,reasons_json,evidence_json,created_at)
                    VALUES (?,?,?,?,?,?,?)
                    ON CONFLICT(race_date,venue_code,race_no) DO UPDATE SET
                    verdict=excluded.verdict,reasons_json=excluded.reasons_json,
                    evidence_json=excluded.evidence_json""",
                    (model_race_date, str(int(req.race.venue)), int(req.race.race_no),
                     pass_verdict,
                     json.dumps([judgement_reason, str(stake_signal.get("reason") or "")][:12], ensure_ascii=False),
                     json.dumps(pass_evidence, ensure_ascii=False)[:12000],
                     datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")))
            logger.info(
                "PASS_DECISION_AUTO_SAVED date=%s venue=%s race=%s four_models=%s tickets=%s",
                model_race_date, req.race.venue, req.race.race_no,
                four_models_complete, len(ticket_union),
            )
        except Exception:
            # Audit persistence must not interrupt the user's live prediction response.
            logger.exception(
                "PASS_DECISION_AUTO_SAVE_FAILED date=%s venue=%s race=%s",
                model_race_date, req.race.venue, req.race.race_no,
            )
    return {
        "race_date": model_race_date,
        "venue": req.race.venue,
        "venue_code": str(int(req.race.venue)),
        "race_no": req.race.race_no,
        "boat_ranking": ranking,
        "scenario_probabilities": scenarios,
        "head_evidence": head_evidence,
        "evidence_coverage": evidence_coverage,
        "heads": req.heads,
        "axis_by_head": {str(h): list(right_axis(h)) for h in req.heads},
        "rideside_candidates": candidates,
        "rideside_independent_candidates": rideside_independent_candidates,
        "rideside_independent_ranking": rideside_live_ranking,
        "rideside_independent_version": "independent_v1",
        "ticket_priority": ticket_priority,
        "ticket_priority_note": "2着・3着候補の暫定総合スコア合計による表示順です。的中確率・期待値ではなく、買い目を削除するものでもありません。",
        "candidate_count": len(candidates),
        "priced_candidates": priced,
        "priced_ticket_count": len(priced),
        "combined_odds": total,
        "low_odds_stake_signal": stake_signal,
        "sashi_scenario": sashi_scenario,
        "makuri_sashi_scenario": makuri_sashi_scenario,
        "makuri_scenario": makuri_scenario,
        "boaters_escape_adjustment": boaters_adjustment,
        "boaters_ai": ({"available": True, **boaters_snapshot} if boaters_snapshot else {
            "available": False,
            "note": "BOATERS AIデータは未保存です。公開・取得状況を確認してください。",
        }),
        "unified_ticket_ranking": unified_ranking,
        "target_combined_odds": req.target_combined_odds,
        "target_reached": total is not None and total >= req.target_combined_odds,
        "missing_odds_count": missing_odds,
        "race_judgement": {
            "status": judgement,
            "reason": judgement_reason,
            "type": "暫定的な合成オッズ判定（BOATERS絞り込み型AIの再現ではありません）"
        },
        "note": "Only odds supplied in this request are used. Missing odds are never guessed."
    }

def _load_saved_boaters_result(race_date: str, venue: str, race_no: int):
    """Read only a previously saved BOATERS/Safari result from this app's race_results table."""
    if not getattr(provider, "_db_available", False):
        return None
    try:
        with provider._db_connect() as db:
            row = db.execute(
                "SELECT result_json,source,collected_at FROM race_results WHERE race_date=? AND venue_code=? AND race_no=?",
                (str(race_date), str(venue), int(race_no)),
            ).fetchone()
        if not row:
            return None
        saved = json.loads(row[0] or "{}")
        source = str(row[1] or saved.get("source") or "")
        if not source.upper().startswith("BOATERS") and "BOATERS" not in source.upper():
            return None
        payouts = saved.get("payouts") if isinstance(saved, dict) else {}
        trifecta = payouts.get("trifecta") if isinstance(payouts, dict) else []
        if not isinstance(trifecta, list) or not trifecta:
            return None
        return {
            "date": str(race_date), "stadium_number": int(venue), "number": int(race_no),
            "payouts": {"trifecta": trifecta},
            "finish_order": saved.get("finish_order"),
            "source": source,
            "source_url": saved.get("source_url"),
            "received_at": saved.get("received_at") or row[2],
            "warning": "BOATERSサーバーへの再接続は失敗しました。アプリ内に保存済みのBOATERS結果を表示しています。着順未保存の場合は未確定です。",
            "saved_fallback": True,
        }
    except (sqlite3.Error, ValueError, TypeError, AttributeError):
        logger.exception("SAVED_BOATERS_RESULT_READ_FAILED")
        return None


@app.get("/api/result/{race_date}/{venue}/{race_no}")
async def result_popularity(race_date: str, venue: str, race_no: int):
    """Return live BOATERS result, or the same app's previously saved BOATERS result."""
    try:
        payload = await provider.get_result_popularity(race_date, venue, race_no)
        entries = ((payload.get("payouts") or {}).get("trifecta") or []) if isinstance(payload, dict) else []
        if entries:
            return payload
        saved = _load_saved_boaters_result(race_date, venue, race_no)
        return saved or payload
    except ProviderNotConfigured as exc:
        saved = _load_saved_boaters_result(race_date, venue, race_no)
        if saved:
            return saved
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/funds/virtual-results/receive/{race_date}/{venue}/{race_no}")
async def receive_virtual_allocation_result(race_date: str, venue: str, race_no: int):
    """Fetch and persist a verified official result for virtual memo settlement only.

    This endpoint intentionally never reads or updates fund_records (real purchases).
    """
    try:
        datetime.strptime(race_date, "%Y%m%d")
        venue_no, number = int(venue), int(race_no)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="日付・競艇場・レース番号が正しくありません。")
    if venue_no not in range(1, 25) or number not in range(1, 13):
        raise HTTPException(status_code=422, detail="競艇場またはレース番号が範囲外です。")
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="結果保存用DBが利用できません。")

    try:
        payload = await provider.get_result_popularity(race_date, str(venue_no), number)
    except ProviderNotConfigured as exc:
        return {"confirmed": False, "status": "pending", "message": str(exc)}

    entries = ((payload.get("payouts") or {}).get("trifecta") or []) if isinstance(payload, dict) else []
    trifecta = next((item for item in entries if isinstance(item, dict)), None)
    finish = payload.get("finish_order") if isinstance(payload, dict) else None
    if not isinstance(finish, list) or len(finish) != 6:
        return {"confirmed": False, "status": "pending",
                "message": "公式の6艇分の確定着順が揃っていません。仮想精算は保留しました。"}
    try:
        actual_order = [int(x) for x in finish]
    except (TypeError, ValueError):
        actual_order = []
    if sorted(actual_order) != [1, 2, 3, 4, 5, 6]:
        return {"confirmed": False, "status": "pending",
                "message": "6艇分の着順に欠損または重複があります。仮想精算は保留しました。"}
    if not trifecta:
        return {"confirmed": False, "status": "pending",
                "message": "公式3連単払戻が取得できません。仮想精算は保留しました。"}
    winning = "-".join(str(x) for x in actual_order[:3])
    combo = str(trifecta.get("combination") or "").replace("－", "-").replace("−", "-").replace(" ", "")
    try:
        dividend = int(str(trifecta.get("payout") or "").replace(",", "").replace("円", "").strip())
    except (TypeError, ValueError):
        dividend = 0
    if combo != winning or dividend <= 0:
        return {"confirmed": False, "status": "pending",
                "message": "着順と3連単払戻の組番・金額が一致しません。仮想精算は保留しました。"}

    result_data = {
        "racers": {str(lane): {"entry_number": lane, "place_number": rank}
                   for rank, lane in enumerate(actual_order, start=1)},
        "finish_order": actual_order,
        "payouts": {"trifecta": [trifecta]},
        "source": "BOATERS verified result page",
        "source_url": payload.get("source_url"),
        "received_at": datetime.now(_AUTO_TZ).isoformat(timespec="seconds"),
        "allocation_type": "virtual_memo_only",
    }
    if not provider._save_race_result(race_date, str(venue_no), number, result_data):
        raise HTTPException(status_code=503, detail="公式結果を保存できませんでした。仮想精算は未確定です。")
    return {"confirmed": True, "status": "saved_for_virtual_settlement",
            "date": race_date, "venue": venue_no, "race": number,
            "finish_order": actual_order, "winning_combination": winning,
            "payout_per_100": dividend, "source": result_data["source"]}


@app.post("/api/result/receive/{race_date}/{venue}/{race_no}")
async def receive_boaters_result(race_date: str, venue: str, race_no: int):
    """Force-refresh BOATERS, save the confirmed result, compare 28 tickets and settle records."""
    try:
        datetime.strptime(race_date, "%Y%m%d")
        venue_no, number = int(venue), int(race_no)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="日付・競艇場・レース番号が正しくありません。")
    if venue_no not in range(1, 25) or number not in range(1, 13):
        raise HTTPException(status_code=422, detail="競艇場またはレース番号が範囲外です。")

    # Preserve previously confirmed results. A manual retry must not delete a good
    # cache entry before contacting BOATERS, because BOATERS may temporarily return 403.
    try:
        payload = await provider.get_result_popularity(race_date, str(venue_no), number)
    except ProviderNotConfigured as exc:
        payload = {"warning": str(exc), "payouts": {"trifecta": []}}

    entries = ((payload.get("payouts") or {}).get("trifecta") or []) if isinstance(payload, dict) else []
    finish = payload.get("finish_order") if isinstance(payload, dict) else None

    # If BOATERS is unavailable or its page cannot be parsed, inspect BOTH
    # durable stores. An older incomplete race_results row must not hide the
    # valid Safari-imported result in race_popularity_cache.
    if (not isinstance(finish, list) or len(finish) < 3 or
            not any(isinstance(x, dict) for x in entries)) and getattr(provider, "_db_available", False):
        try:
            candidates = []
            with provider._db_connect() as db:
                for table, column in (("race_results", "result_json"),
                                      ("race_popularity_cache", "payload_json")):
                    rows = db.execute(
                        f"SELECT {column}, source FROM {table} "
                        "WHERE race_date=? AND CAST(venue_code AS INTEGER)=? AND race_no=? "
                        "ORDER BY collected_at DESC LIMIT 5",
                        (race_date, venue_no, number),
                    ).fetchall()
                    candidates.extend(rows)
            # Prefer a complete BOATERS/Safari payload over an incomplete row.
            for saved_json, saved_source in candidates:
                if "boaters" not in str(saved_source or "").lower():
                    continue
                saved_payload = json.loads(saved_json or "{}")
                saved_entries = ((saved_payload.get("payouts") or {}).get("trifecta") or [])
                saved_trifecta = next((x for x in saved_entries if isinstance(x, dict)), None)
                saved_finish = saved_payload.get("finish_order")
                if (not isinstance(saved_finish, list) or len(saved_finish) < 3) and saved_trifecta:
                    saved_combo = str(saved_trifecta.get("combination") or "").replace("－", "-").replace("−", "-").replace(" ", "")
                    if re.fullmatch(r"[1-6]-[1-6]-[1-6]", saved_combo) and len(set(saved_combo.split("-"))) == 3:
                        saved_finish = [int(x) for x in saved_combo.split("-")]
                if isinstance(saved_finish, list) and len(saved_finish) >= 3 and saved_trifecta:
                    payload = saved_payload
                    entries = saved_entries
                    finish = saved_finish
                    # Keep the recovered finish order on the payload as well;
                    # downstream response construction reads from this object.
                    payload["finish_order"] = saved_finish
                    break
        except Exception:
            logger.exception("SAVED_BOATERS_RESULT_FALLBACK_FAILED")

    trifecta = next((x for x in entries if isinstance(x, dict)), None)
    finish = finish if isinstance(finish, list) and len(finish) >= 3 else (payload.get("finish_order") if isinstance(payload, dict) else None)
    received_at = datetime.now(_AUTO_TZ).isoformat(timespec="seconds")
    if not isinstance(finish, list) or len(finish) < 3 or not trifecta:
        return {
            "confirmed": False, "status": "pending", "source": "BOATERS",
            "received_at": received_at, "finish_order": finish or None,
            "payout": None, "ticket_count": 0, "expected_ticket_count": 28,
            "message": payload.get("warning") or "BOATERSの確定着順・3連単払戻が揃っていません。未確定のまま保存対象外です。",
            "source_url": payload.get("source_url"),
        }

    actual_order = [int(x) for x in finish[:3]]
    winning = "-".join(map(str, actual_order))
    combo = str(trifecta.get("combination") or "").replace("－", "-").replace("−", "-").replace(" ", "")
    try:
        dividend = int(trifecta.get("payout"))
    except (TypeError, ValueError):
        dividend = 0
    if combo != winning or dividend <= 0:
        return {
            "confirmed": False, "status": "pending", "source": "BOATERS",
            "received_at": received_at, "finish_order": actual_order,
            "winning_combination": combo or None, "payout_per_100": dividend or None,
            "expected_ticket_count": 28,
            "message": "着順と3連単払戻の組番が一致しないか、払戻金が未確定です。未確定のままにしました。",
            "source_url": payload.get("source_url"),
        }

    result_data = {
        "racers": {str(lane): {"entry_number": lane, "place_number": rank}
                   for rank, lane in enumerate(actual_order, start=1)},
        "finish_order": actual_order,
        "payouts": {"trifecta": [trifecta]},
        "source": "BOATERS result page",
        "source_url": payload.get("source_url"),
        "received_at": received_at,
    }
    result_saved = bool(provider._save_race_result(race_date, str(venue_no), number, result_data))
    if not result_saved:
        raise HTTPException(status_code=503, detail="BOATERS結果をSupabaseへ保存できませんでした。照合・精算は未確定です。")

    prediction_tickets = []
    fund_record = None
    try:
        with provider._db_connect() as db:
            pred = db.execute(
                "SELECT predicted_tickets_json FROM race_predictions WHERE race_date=? AND venue_code=? AND race_no=?",
                (race_date, str(venue_no), number),
            ).fetchone()
            if pred:
                prediction_tickets = json.loads(pred[0] or "[]")
            fund_record = db.execute(
                "SELECT stake,tickets_json,record_type FROM fund_records WHERE record_key=?",
                (f"{race_date}-{venue_no}-{number}",),
            ).fetchone()
    except Exception:
        logger.exception("BOATERS_RESULT_TICKET_LOOKUP_FAILED")

    def _ticket_text(item):
        raw = item.get("ticket") if isinstance(item, dict) else item
        return str(raw or "").replace("－", "-").replace("−", "-").replace(" ", "")

    normalized_tickets = [_ticket_text(x) for x in prediction_tickets]
    normalized_tickets = [x for x in normalized_tickets if re.fullmatch(r"[1-6]-[1-6]-[1-6]", x)]
    ticket_count = len(set(normalized_tickets))
    simulated = None
    if ticket_count == 28:
        # A 5,000-yen test budget, distributed in 100-yen units as evenly as possible.
        ordered = list(dict.fromkeys(normalized_tickets))
        base_units, extra_units = divmod(5000 // 100, len(ordered))
        stake_by_ticket = {t: (base_units + (1 if i < extra_units else 0)) * 100
                           for i, t in enumerate(ordered)}
        hit_stake = stake_by_ticket.get(winning, 0)
        simulated_payout = (dividend * hit_stake // 100) if hit_stake else 0
        simulated = {
            "ticket_count": ticket_count, "budget": 5000,
            "winning_ticket_stake": hit_stake, "payout": simulated_payout,
            "net": simulated_payout - 5000,
            "roi": round(simulated_payout / 5000 * 100, 1),
            "hit": bool(hit_stake),
            "allocation_rule": "28点に100円単位で均等配分（合計5,000円）",
        }

    actual_settlement = None
    if fund_record:
        try:
            actual_stake = int(fund_record[0] or 0)
            saved_tickets = json.loads(fund_record[1] or "[]")
            record_type = str(fund_record[2] or "real")
            saved_ticket_keys = {
                _ticket_text(item) for item in saved_tickets
                if isinstance(item, dict) and re.fullmatch(r"[1-6]-[1-6]-[1-6]", _ticket_text(item))
            }
            if len(saved_ticket_keys) != 28:
                actual_settlement = {
                    "settled": False, "record_type": record_type,
                    "stake": actual_stake, "ticket_count": len(saved_ticket_keys),
                    "message": "購入記録の買い目が28点揃っていないため、実購入精算は未確定です。",
                }
            else:
                matching_amount = sum(
                    max(0, int(item.get("amount") or 0))
                    for item in saved_tickets
                    if isinstance(item, dict) and _ticket_text(item) == winning
                )
                actual_payout = dividend * matching_amount // 100
                settlement_source = "BOATERS"
                with provider._db_connect() as db:
                    db.execute("""
                        UPDATE fund_records
                        SET payout=?,actual_order_json=?,settlement_source=?,settled=1,updated_at=?
                        WHERE record_key=?
                    """, (actual_payout, json.dumps(actual_order), settlement_source,
                          received_at, f"{race_date}-{venue_no}-{number}"))
                actual_settlement = {
                    "record_type": record_type, "stake": actual_stake,
                    "winning_ticket_stake": matching_amount, "payout": actual_payout,
                    "net": actual_payout - actual_stake,
                    "roi": round(actual_payout / actual_stake * 100, 1) if actual_stake else None,
                    "settled": True, "ticket_count": len(saved_ticket_keys),
                }
        except Exception:
            logger.exception("BOATERS_FUND_SETTLEMENT_FAILED")
            actual_settlement = {"settled": False, "message": "購入記録の自動精算に失敗しました。結果は保存済みです。"}

    # Persist the 5,000-yen simulation alongside the BOATERS source payload and receive timestamp.
    try:
        result_data["simulation_5000"] = simulated
        with provider._db_connect() as db:
            db.execute("""
                UPDATE race_results
                SET result_json=?,source=?,collected_at=?
                WHERE race_date=? AND venue_code=? AND race_no=?
            """, (json.dumps(result_data, ensure_ascii=False, sort_keys=True),
                  "BOATERS result page", received_at, race_date, str(venue_no), number))
    except Exception:
        logger.exception("BOATERS_RESULT_AUDIT_METADATA_SAVE_FAILED")

    return {
        "confirmed": True, "status": "confirmed", "source": "BOATERS",
        "received_at": received_at, "finish_order": actual_order,
        "winning_combination": winning, "payout_per_100": dividend,
        "popularity": trifecta.get("popularity"),
        "result_saved": result_saved, "prediction_evaluated": True,
        "ticket_count": ticket_count, "expected_ticket_count": 28,
        "ticket_count_match": ticket_count == 28,
        "winning_ticket_in_prediction": winning in set(normalized_tickets),
        "predicted_tickets": list(dict.fromkeys(normalized_tickets)),
        "simulation_5000": simulated, "actual_settlement": actual_settlement,
        "source_url": payload.get("source_url"),
    }


@app.post("/api/result/boaters-safari-import")
async def import_boaters_safari_finish_order(request: Request):
    """Accept a finish order captured from the exact BOATERS result page in Safari."""
    raw_body = await request.body()
    if len(raw_body) > 8000:
        raise HTTPException(status_code=413, detail="結果データが大きすぎます。")
    try:
        payload = json.loads(raw_body.decode("utf-8"))
        race_date = str(payload.get("date") or "").replace("-", "")
        venue = int(payload.get("venue"))
        race_no = int(payload.get("race_no"))
        finish_raw = payload.get("finish_order")
        source_url = str(payload.get("source_url") or "")
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError, AttributeError) as exc:
        raise HTTPException(status_code=400, detail="結果データの形式が正しくありません。") from exc

    if not re.fullmatch(r"\d{8}", race_date):
        raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。")
    try:
        datetime.strptime(race_date, "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="日付が正しくありません。") from exc
    if venue not in range(1, 25) or race_no not in range(1, 13):
        raise HTTPException(status_code=422, detail="競艇場またはレース番号が正しくありません。")

    expected_slug = BOATERS_SLUGS.get(venue)
    expected_path = f"/race/{expected_slug}/{race_date[:4]}-{race_date[4:6]}-{race_date[6:]}/{race_no}R/race-result"
    if not source_url.startswith("https://boaters-boatrace.com/") or source_url.split("?", 1)[0].split("#", 1)[0].replace("https://boaters-boatrace.com", "") != expected_path:
        raise HTTPException(status_code=422, detail="BOATERSの対象レース結果URLと一致しません。")

    if not isinstance(finish_raw, list):
        raise HTTPException(status_code=422, detail="確定着順がありません。")
    try:
        finish_order = [int(x) for x in finish_raw]
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="着順データが正しくありません。") from exc
    if len(finish_order) not in (3, 6) or any(x not in range(1, 7) for x in finish_order) or len(set(finish_order)) != len(finish_order):
        raise HTTPException(status_code=422, detail="着順は重複のない3艇または6艇で指定してください。")

    payout = payload.get("payout")
    popularity = payload.get("popularity")
    trifecta = []
    if payout not in (None, "") and popularity not in (None, ""):
        try:
            payout_value, popularity_value = int(payout), int(popularity)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail="払戻金または人気順位が正しくありません。") from exc
        if payout_value > 0 and 1 <= popularity_value <= 120:
            trifecta.append({
                "combination": "-".join(str(x) for x in finish_order[:3]),
                "payout": payout_value,
                "popularity": popularity_value,
            })

    received_at = datetime.now(_AUTO_TZ).isoformat(timespec="seconds")
    saved = {
        "date": race_date, "stadium_number": venue, "number": race_no,
        "finish_order": finish_order,
        "racers": {str(lane): {"entry_number": lane, "place_number": rank}
                   for rank, lane in enumerate(finish_order, start=1)},
        "payouts": {"trifecta": trifecta},
        "source": "BOATERS Safari result import",
        "source_url": source_url, "received_at": received_at,
    }
    result_saved = bool(provider._save_race_result(race_date, str(venue), race_no, saved))
    if not result_saved:
        raise HTTPException(status_code=503, detail="結果をSupabaseへ保存できませんでした。")

    key = (race_date, venue, race_no)
    # Historical race odds are immutable; share the same capture across both UI panels for 24 hours.
    cache_max_age = 86400 if race_date < today.strftime("%Y%m%d") else 180
    provider._result_popularity_cache[key] = saved
    try:
        with provider._db_connect() as db:
            db.execute("""
                INSERT INTO race_popularity_cache
                (race_date,venue_code,race_no,payload_json,source,collected_at)
                VALUES (?,?,?,?,?,?)
                ON CONFLICT(race_date,venue_code,race_no) DO UPDATE SET
                payload_json=excluded.payload_json,source=excluded.source,
                collected_at=excluded.collected_at
            """, (race_date, str(venue), race_no, json.dumps(saved, ensure_ascii=False),
                  "BOATERS Safari", received_at))
    except Exception:
        logger.exception("BOATERS_SAFARI_FINISH_ORDER_CACHE_SAVE_FAILED")

    return {
        "accepted": True, "saved": True, "result_saved": result_saved,
        "date": race_date, "venue": venue, "race_no": race_no,
        "finish_order": finish_order,
        "payout_saved": bool(trifecta),
        "evaluated": True,
        "message": "確定着順を保存しました。" if trifecta else "確定着順を保存しました。払戻は未取得のため別途未確定です。",
    }


@app.get("/api/result/import-gamagori-20261211", response_class=HTMLResponse)
async def import_gamagori_20261211_result():
    """One-time, narrowly scoped recovery page for the known completed Gamagori 12R result."""
    page = """<!doctype html><html lang="ja"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>蒲郡12R 結果登録</title><body style="font-family:system-ui;padding:24px;max-width:560px;margin:auto">
    <h2>2026年12月11日 蒲郡12R</h2><p>3連単 <b>1-2-5</b> ／ 払戻 <b>1,440円</b> ／ 6番人気</p>
    <button id="save" style="font-size:18px;padding:14px 20px">結果をDBに登録して再検証</button><pre id="status" style="white-space:pre-wrap"></pre>
    <script>
    document.getElementById('save').onclick=async function(){
      const b=this; b.disabled=true; b.textContent='登録中…';
      try {
        const r=await fetch('/api/result/safari-import',{method:'POST',headers:{'Content-Type':'application/json'},
          body:JSON.stringify({date:'20261211',venue:7,race_no:12,combination:'1-2-5',payout:1440,popularity:6})});
        const j=await r.json(); document.getElementById('status').textContent=JSON.stringify(j,null,2);
        b.textContent=j.result_saved?'DB保存・再検証の受付完了':'受付済み／DB保存未確認';
      } catch(e) { document.getElementById('status').textContent=String(e); b.disabled=false; b.textContent='もう一度登録'; }
    };
    </script></body></html>"""
    return HTMLResponse(page)


@app.post("/api/result/safari-import")
async def import_safari_result(request: Request):
    """Accept a completed-race payout/popularity explicitly read in the user's Safari tab."""
    raw_body = await request.body()
    if len(raw_body) > 8000:
        raise HTTPException(status_code=413, detail="結果データが大きすぎます。")
    try:
        payload = json.loads(raw_body.decode("utf-8"))
        race_date = str(payload.get("date") or "")
        venue = int(payload.get("venue"))
        race_no = int(payload.get("race_no"))
        combo = str(payload.get("combination") or "").strip()
        payout = int(payload.get("payout"))
        popularity = int(payload.get("popularity"))
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError, AttributeError) as exc:
        raise HTTPException(status_code=400, detail="結果データの形式が正しくありません。") from exc
    if not re.fullmatch(r"\d{8}", race_date):
        raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。")
    try:
        datetime.strptime(race_date, "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="日付が正しくありません。") from exc
    if venue not in range(1, 25) or race_no not in range(1, 13):
        raise HTTPException(status_code=422, detail="競艇場またはレース番号が正しくありません。")
    if not re.fullmatch(r"[1-6]-[1-6]-[1-6]", combo) or len(set(combo.split("-"))) != 3:
        raise HTTPException(status_code=422, detail="3連単の組番が正しくありません。")
    if payout <= 0 or not 1 <= popularity <= 120:
        raise HTTPException(status_code=422, detail="払戻金または人気順位が正しくありません。")
    key = (race_date, venue, race_no)
    saved = {
        "date": race_date, "stadium_number": venue, "number": race_no,
        "finish_order": [int(x) for x in combo.split("-")],
        "payouts": {"trifecta": [{
            "combination": combo, "payout": payout, "popularity": popularity
        }]},
        "source": "BOATERS Safari result import",
    }
    provider._result_popularity_cache[key] = saved
    result_saved = False
    if getattr(provider, "_db_available", False):
        # Keep the result and evaluate the previously saved prediction.  The
        # popularity cache alone is not enough for the audit/evaluation tables.
        try:
            result_saved = bool(provider._save_race_result(
                race_date, str(venue), race_no, saved
            ))
        except Exception as exc:
            logger.warning("BOATERS_SAFARI_RESULT_SAVE_FAILED: %s", type(exc).__name__)
        try:
            with provider._db_connect() as db:
                db.execute("""
                    INSERT INTO race_popularity_cache
                    (race_date,venue_code,race_no,payload_json,source,collected_at)
                    VALUES (?,?,?,?,?,?)
                    ON CONFLICT(race_date,venue_code,race_no) DO UPDATE SET
                    payload_json=excluded.payload_json,source=excluded.source,
                    collected_at=excluded.collected_at
                """, (race_date, str(venue), race_no, json.dumps(saved, ensure_ascii=False),
                      "BOATERS Safari", datetime.now(ZoneInfo("Asia/Tokyo")).isoformat()))
        except Exception as exc:
            logger.warning("BOATERS_SAFARI_RESULT_CACHE_SAVE_FAILED: %s", type(exc).__name__)
    return {"accepted": True, "saved": result_saved, "result_saved": result_saved,
            "combination": combo, "payout": payout, "popularity": popularity}


async def _persist_safari_odds_in_background(race_date, venue, race_no, snapshot_record, watch_to_save, save_history):
    """Persist the received odds immediately; enrich deadline metadata afterward."""
    status_key = (race_date, venue, race_no)
    status = safari_odds_persistence_status.setdefault(status_key, {})
    status.update({
        "status": "saving",
        "received_at": snapshot_record.get("fetched_at"),
        "phase": snapshot_record.get("odds_phase", "live"),
        "odds_count": snapshot_record.get("priced_ticket_count", 0),
        "started_at": datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds"),
        "snapshot_saved": False, "history_saved": False,
        "watch_registered": False, "error": None,
    })

    # Critical path: write the complete 120-point snapshot before any schedule/API lookup.
    snapshot_ok = await asyncio.to_thread(
        provider.save_odds_snapshot, race_date, venue, race_no, snapshot_record
    )
    status.update({
        "snapshot_saved": bool(snapshot_ok),
        "status": "snapshot_saved" if snapshot_ok else "failed",
        "snapshot_saved_at": datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds"),
        "error": None if snapshot_ok else "オッズスナップショットをDBへ保存できませんでした。",
    })
    if not snapshot_ok:
        logger.error("SAFARI_ODDS_BACKGROUND_PERSIST_FAILED task=snapshot venue=%s race=%s date=%s",
                     venue, race_no, race_date)
        return

    # Deadline enrichment is deliberately non-blocking for the initial DB save.
    metadata_enriched = False
    if not snapshot_record.get("scheduled_deadline"):
        snapshot_record["capture_classification_reason"] = "schedule_lookup_pending"
        try:
            schedule_key = (race_date, venue)
            cached_schedule = _safari_venue_races_cache.get(schedule_key)
            if cached_schedule and cached_schedule.get("expires_at", 0) > time.time():
                venue_races = cached_schedule["data"]
            else:
                venue_races = await provider.get_venue_races(str(venue), race_date)
                _safari_venue_races_cache[schedule_key] = {
                    "data": venue_races, "expires_at": time.time() + 300,
                }
            captured_raw = snapshot_record.get("fetched_at")
            captured_dt = datetime.fromisoformat(str(captured_raw).replace("Z", "+00:00"))
            if captured_dt.tzinfo is None:
                captured_dt = captured_dt.replace(tzinfo=ZoneInfo("Asia/Tokyo"))
            matching_race = next(
                (item for item in (venue_races.get("races") or [])
                 if int(item.get("race_no") or 0) == int(race_no)),
                None,
            )
            if not matching_race:
                snapshot_record["capture_classification_reason"] = "race_missing_from_schedule"
            else:
                deadline_dt = _parse_race_deadline(matching_race.get("closed_at"), captured_dt.date())
                if not deadline_dt:
                    snapshot_record["capture_classification_reason"] = "deadline_missing_from_schedule"
                else:
                    seconds_before_deadline = int(round((deadline_dt - captured_dt).total_seconds()))
                    target_minutes = (
                        10 if 8 * 60 <= seconds_before_deadline <= 12 * 60 else
                        5 if 3 * 60 <= seconds_before_deadline <= 7 * 60 else None
                    )
                    snapshot_record["seconds_before_deadline"] = seconds_before_deadline
                    snapshot_record["scheduled_deadline"] = deadline_dt.isoformat(timespec="seconds")
                    snapshot_record["capture_target_minutes"] = target_minutes
                    snapshot_record["capture_classification_source"] = "official_race_schedule"
                    snapshot_record["capture_classification_reason"] = (
                        "classified_t5" if target_minutes == 5 else
                        "classified_t10" if target_minutes == 10 else "outside_t5_t10_window"
                    )
                    metadata_enriched = True
        except Exception as exc:
            snapshot_record["capture_classification_reason"] = "schedule_lookup_failed"
            logger.warning("SAFARI_ODDS_BACKGROUND_SCHEDULE_LOOKUP_FAILED venue=%s race=%s date=%s error=%s",
                           venue, race_no, race_date, str(exc)[:180])

    # Refresh the already-saved snapshot with schedule metadata when available.
    if metadata_enriched:
        enriched_ok = await asyncio.to_thread(
            provider.save_odds_snapshot, race_date, venue, race_no, snapshot_record
        )
        if not enriched_ok:
            logger.warning("SAFARI_ODDS_BACKGROUND_METADATA_UPDATE_FAILED venue=%s race=%s date=%s",
                           venue, race_no, race_date)

    jobs = []
    labels = []
    if watch_to_save is not None:
        jobs.append(asyncio.to_thread(provider.save_odds_watch, race_date, venue, race_no, watch_to_save))
        labels.append("watch")
    if save_history:
        jobs.append(asyncio.to_thread(provider.save_odds_snapshot_history, race_date, venue, race_no, snapshot_record))
        labels.append("history")
    results = await asyncio.gather(*jobs, return_exceptions=True) if jobs else []
    outcomes = {label: (not isinstance(result, BaseException) and bool(result))
                for label, result in zip(labels, results)}
    for label, result in zip(labels, results):
        if not outcomes[label]:
            logger.error("SAFARI_ODDS_BACKGROUND_PERSIST_FAILED task=%s venue=%s race=%s date=%s result=%s",
                         label, venue, race_no, race_date, str(result)[:240])

    history_ok = outcomes.get("history", False) if save_history else None
    watch_ok = outcomes.get("watch", False) if watch_to_save is not None else False
    final_ok = bool(snapshot_ok) and (not save_history or bool(history_ok))
    status.update({
        "status": "saved" if final_ok else "partial",
        "snapshot_saved": True,
        "history_saved": history_ok,
        "watch_registered": watch_ok,
        "completed_at": datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds"),
        "error": None if final_ok else "DB保存の一部が失敗しました。スナップショット保存状態を確認してください。",
    })
    logger.info(
        "SAFARI_ODDS_PERSISTENCE_COMPLETE date=%s venue=%s race=%s status=%s odds=%s snapshot=%s history=%s watch=%s",
        race_date, venue, race_no, status["status"], status["odds_count"],
        status["snapshot_saved"], status["history_saved"], status["watch_registered"],
    )



def _compare_apify_odds_with_saved_prediction(race_date, venue, race_no, odds):
    """Compare a verified 120-point Apify odds map with the saved AI tickets; read-only."""
    base = {
        "available": False, "saved_prediction_found": False,
        "saved_ticket_count": 0, "matched_ticket_count": 0,
        "missing_ticket_count": 0, "predicted_tickets": [],
        "note": "保存済みAI予想が見つからないため、照合できません。",
    }
    if not getattr(provider, "_db_available", False):
        base["note"] = "予想DBに接続できないため、照合できません。"
        return base
    try:
        with provider._db_connect() as db:
            row = db.execute(
                "SELECT venue_code, predicted_tickets_json FROM race_predictions "
                "WHERE race_date=? AND venue_code=? AND race_no=?",
                (race_date, str(venue), int(race_no)),
            ).fetchone()
            if not row:
                rows = db.execute(
                    "SELECT venue_code, predicted_tickets_json FROM race_predictions "
                    "WHERE race_date=? AND race_no=?",
                    (race_date, int(race_no)),
                ).fetchall()
                wanted = str(venue).strip().zfill(2)
                row = next((item for item in rows
                            if str(item[0]).strip().zfill(2) == wanted), None)
        if not row:
            return base
        raw_tickets = json.loads(row[1] or "[]")
        if not isinstance(raw_tickets, list):
            base["note"] = "保存済みAI買い目の形式が不正です。"
            return base
        tickets = []
        for item in raw_tickets:
            value = item.get("ticket") if isinstance(item, dict) else item
            ticket = str(value or "").strip().replace("－", "-").replace("−", "-").replace(" ", "")
            if (re.fullmatch(r"[1-6]-[1-6]-[1-6]", ticket)
                    and len(set(ticket.split("-"))) == 3 and ticket not in tickets):
                tickets.append(ticket)
        if not tickets:
            base.update({"saved_prediction_found": True, "note": "保存済みAI買い目が0点のため照合できません。"})
            return base
        matched = [
            {"combination": ticket, "odds": float(odds[ticket])}
            for ticket in tickets if ticket in odds
        ]
        matched.sort(key=lambda item: item["odds"])
        missing = [ticket for ticket in tickets if ticket not in odds]
        return {
            "available": True, "saved_prediction_found": True,
            "saved_ticket_count": len(tickets),
            "matched_ticket_count": len(matched),
            "missing_ticket_count": len(missing),
            "predicted_tickets": matched,
            "missing_tickets": missing,
            "all_120_odds_verified": len(odds) == 120,
            "note": "保存済みAI買い目をApifyの120点オッズと照合しました。オッズ取得・照合のみで、買い目や資金配分は変更していません。",
        }
    except (sqlite3.Error, json.JSONDecodeError, TypeError, ValueError) as exc:
        logger.warning("APIFY_SAVED_PREDICTION_COMPARE_FAILED date=%s venue=%s race=%s error=%s",
                       race_date, venue, race_no, type(exc).__name__)
        base["note"] = "保存済みAI予想の照合中にエラーが発生しました。"
        return base


def _normalize_apify_trifecta_odds(item, *, expected_date, expected_venue, expected_race):
    """Convert JP Open Data Actor output into KRESTIVA's strict ticket->odds map."""
    if not isinstance(item, dict):
        raise HTTPException(status_code=502, detail="Apifyの出力形式が不正です。")
    date_value = str(item.get("raceDate") or item.get("date") or "")
    date_value = date_value.replace("-", "")
    venue_value = str(item.get("stadiumCode") or item.get("stadium") or "")
    race_value = item.get("raceNo") or item.get("race_no")
    try:
        venue_number = int(venue_value)
        race_number = int(race_value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=502, detail="Apify出力の場・レース番号を確認できません。")
    if date_value != expected_date or venue_number != expected_venue or race_number != expected_race:
        raise HTTPException(status_code=409, detail="Apify出力の日付・場・レース番号が指定内容と一致しません。")
    raw = item.get("trifectaOdds")
    if not isinstance(raw, list):
        raise HTTPException(status_code=502, detail="Apify出力にtrifectaOdds配列がありません。")
    odds = {}
    for row in raw:
        if not isinstance(row, dict):
            continue
        combination = str(row.get("combination") or "").strip().replace(" ", "-")
        value = row.get("odds")
        if not re.fullmatch(r"[1-6]-[1-6]-[1-6]", combination):
            continue
        if len(set(combination.split("-"))) != 3:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if number >= 1.0 and number < float("inf"):
            if combination in odds:
                # Some Actor datasets repeat an identical ticket row. It is safe
                # to collapse exact duplicates, but never guess when odds conflict.
                if odds[combination] == number:
                    continue
                raise HTTPException(
                    status_code=502,
                    detail=(
                        f"Apify出力で同じ買い目のオッズが一致しません（{combination}: "
                        f"{odds[combination]} と {number}）。安全のため保存しませんでした。"
                    ),
                )
            odds[combination] = number
    expected = {
        f"{a}-{b}-{d}" for a in range(1, 7)
        for b in range(1, 7) if b != a
        for d in range(1, 7) if d not in (a, b)
    }
    if set(odds) != expected:
        raise HTTPException(
            status_code=502,
            detail=f"Apifyの3連単オッズが120点揃っていません（{len(odds)}/120）。保存しませんでした。",
        )
    return odds


@app.get("/api/odds/apify-test", response_class=HTMLResponse, include_in_schema=False)
async def apify_odds_test_page():
    """Small same-origin test form; the trigger token is entered by the operator and never stored."""
    return HTMLResponse(
        content="""<!doctype html><html lang="ja"><meta name="viewport" content="width=device-width,initial-scale=1">
        <title>KRESTIVA AI Apify接続テスト</title>
        <body style="font-family:system-ui;background:#101114;color:#f5f5f5;padding:20px;max-width:620px;margin:auto">
        <h2>Apify接続テスト</h2><p>過去日のデータを確認します。ライブオッズには保存しません。</p>
        <label>取込用トークン<br><input id="token" type="password" autocomplete="off" style="box-sizing:border-box;width:100%;padding:13px;margin:8px 0 16px"></label>
        <div style="display:flex;gap:10px"><label>日付<br><input id="date" value="20261213" style="padding:12px;width:130px"></label>
        <label>場コード<br><input id="venue" type="number" value="16" style="padding:12px;width:70px"></label>
        <label>R<br><input id="race" type="number" value="1" style="padding:12px;width:55px"></label></div>
        <button id="run" style="margin-top:18px;padding:14px 22px;font-size:16px">接続テスト開始</button>
        <pre id="result" style="white-space:pre-wrap;overflow-wrap:anywhere;background:#202329;padding:14px;margin-top:18px"></pre>
        <script>
        document.getElementById('run').addEventListener('click',async()=>{
          const b=document.getElementById('run'),t=document.getElementById('token'),out=document.getElementById('result');
          const secret=t.value;b.disabled=true;out.textContent='Apifyに接続中です。最大数分かかる場合があります…';
          try{
            const r=await fetch('/api/odds/apify-import',{method:'POST',headers:{'Content-Type':'application/json','x-apify-import-token':secret},
              body:JSON.stringify({date:document.getElementById('date').value,venue:Number(document.getElementById('venue').value),race_no:Number(document.getElementById('race').value)})});
            const body=await r.json();out.textContent='HTTP '+r.status+'\\n'+JSON.stringify(body,null,2);
          }catch(e){out.textContent='通信エラー: '+e.message;}
          finally{t.value='';b.disabled=false;}
        });
        </script></body></html>""",
        headers={"Cache-Control":"no-store, max-age=0", "Pragma":"no-cache"},
    )



# One-time server-side Apify audit schedule for the requested Karatsu 1R.
_APIFY_AUDIT_SCHEDULE_DATE = "20261214"
_APIFY_AUDIT_SCHEDULE_TIME = "08:30"
_APIFY_AUDIT_SCHEDULE_VENUE = 23
_APIFY_AUDIT_SCHEDULE_RACE = 1
_apify_audit_schedule_task = None
_apify_audit_schedule_status = {
    "state": "scheduled", "date": _APIFY_AUDIT_SCHEDULE_DATE,
    "venue": _APIFY_AUDIT_SCHEDULE_VENUE, "race_no": _APIFY_AUDIT_SCHEDULE_RACE,
    "scheduled_at": "2026-12-14T08:30:00+09:00", "executed_at": None,
    "error": None, "result": None,
}


def _save_apify_audit_run(race_date: str, venue: int, race_no: int, status: str, payload: dict):
    """Persist the isolated Apify audit report; never touches live odds or purchase tables."""
    if not getattr(provider, "_db_available", False):
        raise RuntimeError("永続DBが利用できません")
    with provider._db_connect() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS apify_ai_audit_runs (
                race_date TEXT NOT NULL, venue_code TEXT NOT NULL, race_no INTEGER NOT NULL,
                status TEXT NOT NULL, payload_json TEXT NOT NULL, executed_at TEXT NOT NULL,
                PRIMARY KEY (race_date, venue_code, race_no)
            )
        """)
        db.execute("""
            INSERT INTO apify_ai_audit_runs
            (race_date, venue_code, race_no, status, payload_json, executed_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (race_date, venue_code, race_no) DO UPDATE SET
            status=excluded.status, payload_json=excluded.payload_json, executed_at=excluded.executed_at
        """, (race_date, f"{venue:02d}", race_no, status,
              json.dumps(payload, ensure_ascii=False), datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")))


async def _execute_scheduled_apify_ai_audit(race_date: str, venue: int, race_no: int):
    # Reuse the canonical, already-validated Apify fetch path. This keeps the
    # isolated audit input identical to the known-good odds fetcher and avoids
    # actor-id/input drift (the former override used a different actor slug and
    # maxItems/maxApiRequests fields that could yield an empty dataset).
    captured = await _fetch_apify_full_trifecta_odds(race_date, venue, race_no)
    odds = captured.get("odds") or {}

    # AI prediction comparison is optional for the isolated odds audit.
    # Some provider deployments do not expose get_prediction_audit; this must
    # never block the independent Apify 120-combination capture.
    prediction = None
    if hasattr(provider, "get_prediction_audit"):
        try:
            audit = await asyncio.to_thread(provider.get_prediction_audit, 288, race_date)
            prediction = next((
                item for item in (audit.get("items") or [])
                if str(item.get("venue_code") or "").zfill(2) == f"{venue:02d}"
                and int(item.get("race_no") or 0) == race_no
            ), None)
        except Exception:
            logger.exception("APIFY_AUDIT_OPTIONAL_PREDICTION_LOOKUP_FAILED date=%s venue=%s race=%s",
                             race_date, venue, race_no)
    else:
        logger.info("APIFY_AUDIT_OPTIONAL_PREDICTION_LOOKUP_SKIPPED provider_method_unavailable")
    tickets = []
    if prediction:
        for raw in (prediction.get("predicted_tickets") or []):
            value = raw.get("ticket") if isinstance(raw, dict) else raw
            ticket = str(value or "").replace("－", "-").replace("−", "-").replace(" ", "")
            if re.fullmatch(r"[1-6]-[1-6]-[1-6]", ticket) and len(set(ticket.split("-"))) == 3 and ticket not in tickets:
                tickets.append(ticket)
    rows = [{"ticket": t, "odds": odds.get(t), "available": t in odds} for t in tickets]
    available = [x["odds"] for x in rows if x["available"]]
    actual = prediction.get("actual_order") if prediction else None
    winner = "-".join(str(int(x)) for x in actual[:3]) if isinstance(actual, list) and len(actual) >= 3 else None
    return {
        "date": race_date, "venue": venue, "race_no": race_no,
        "priced_ticket_count": len(odds), "expected_odds_count": 120,
        "prediction_found": bool(prediction), "ai_ticket_count": len(tickets),
        "matched_count": len(available), "missing_count": len(tickets) - len(available),
        "rows": rows, "summary": {
            "min_odds": min(available) if available else None,
            "max_odds": max(available) if available else None,
            "average_odds": round(sum(available) / len(available), 2) if available else None,
        },
        "winning_ticket": winner, "winning_ticket_odds": odds.get(winner) if winner else None,
        "odds": odds,
        "fetched_at": datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds"),
        "preview_only": True, "saved_to_live_odds": False,
        "note": "自動取得したApify 120点と保存済みAI買い目の照合結果。通常オッズ・資金配分・購入記録には反映していません。",
    }


async def _apify_audit_schedule_worker():
    target = datetime(2026, 12, 14, 8, 30, tzinfo=ZoneInfo("Asia/Tokyo"))
    now = datetime.now(ZoneInfo("Asia/Tokyo"))
    if now.date() != target.date():
        _apify_audit_schedule_status.update({"state": "not_scheduled_today", "error": "対象日を過ぎています"})
        return
    # Avoid duplicate Apify charges if Render restarts after the scheduled run.
    if getattr(provider, "_db_available", False):
        try:
            with provider._db_connect() as db:
                db.row_factory = sqlite3.Row
                prior = db.execute(
                    "SELECT status, payload_json, executed_at FROM apify_ai_audit_runs WHERE race_date=? AND venue_code=? AND race_no=?",
                    (_APIFY_AUDIT_SCHEDULE_DATE, f"{_APIFY_AUDIT_SCHEDULE_VENUE:02d}", _APIFY_AUDIT_SCHEDULE_RACE),
                ).fetchone()
            if prior and prior["status"] in ("completed", "incomplete"):
                _apify_audit_schedule_status.update({
                    "state": prior["status"], "executed_at": prior["executed_at"],
                    "result": json.loads(prior["payload_json"]), "error": None,
                })
                return
        except Exception:
            pass
    if now < target:
        _apify_audit_schedule_status["state"] = "waiting"
        await asyncio.sleep((target - now).total_seconds())
    if _apify_audit_schedule_status.get("state") == "completed":
        return
    _apify_audit_schedule_status.update({"state": "running", "error": None})
    try:
        result = await _execute_scheduled_apify_ai_audit(
            _APIFY_AUDIT_SCHEDULE_DATE, _APIFY_AUDIT_SCHEDULE_VENUE, _APIFY_AUDIT_SCHEDULE_RACE
        )
        run_state = "completed" if result.get("priced_ticket_count") == 120 else "incomplete"
        executed_at = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
        _save_apify_audit_run(_APIFY_AUDIT_SCHEDULE_DATE, _APIFY_AUDIT_SCHEDULE_VENUE,
                              _APIFY_AUDIT_SCHEDULE_RACE, run_state, result)
        _apify_audit_schedule_status.update({"state": run_state, "executed_at": executed_at, "result": result})
        logger.info("SCHEDULED_APIFY_AI_AUDIT_FINISHED date=%s venue=%s race=%s count=%s",
                    _APIFY_AUDIT_SCHEDULE_DATE, _APIFY_AUDIT_SCHEDULE_VENUE,
                    _APIFY_AUDIT_SCHEDULE_RACE, result.get("priced_ticket_count"))
    except Exception as exc:
        message = f"{type(exc).__name__}: {str(exc)[:300]}"
        executed_at = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
        _apify_audit_schedule_status.update({
            "state": "failed", "executed_at": executed_at, "error": message,
        })
        try:
            _save_apify_audit_run(
                _APIFY_AUDIT_SCHEDULE_DATE, _APIFY_AUDIT_SCHEDULE_VENUE,
                _APIFY_AUDIT_SCHEDULE_RACE, "failed", {"error": message, "preview_only": True}
            )
        except Exception:
            logger.exception("SCHEDULED_APIFY_AI_AUDIT_STATUS_SAVE_FAILED")
        logger.exception("SCHEDULED_APIFY_AI_AUDIT_FAILED")


@app.on_event("startup")
async def start_apify_audit_schedule_worker():
    global _apify_audit_schedule_task
    today = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
    if _APIFY_AUTO_ENABLED and today == _APIFY_AUDIT_SCHEDULE_DATE and (_apify_audit_schedule_task is None or _apify_audit_schedule_task.done()):
        _apify_audit_schedule_task = asyncio.create_task(_apify_audit_schedule_worker())


@app.on_event("shutdown")
async def stop_apify_audit_schedule_worker():
    global _apify_audit_schedule_task
    if _apify_audit_schedule_task and not _apify_audit_schedule_task.done():
        _apify_audit_schedule_task.cancel()
        try:
            await _apify_audit_schedule_task
        except asyncio.CancelledError:
            pass
    _apify_audit_schedule_task = None


@app.get("/api/odds/apify-audit/scheduled")
def get_scheduled_apify_audit(date: str = Query(default="20261214"), venue: int = Query(default=23), race_no: int = Query(default=1)):
    if not re.fullmatch(r"\d{8}", str(date)) or venue not in range(1, 25) or race_no not in range(1, 13):
        raise HTTPException(status_code=422, detail="日付・競艇場・レース番号が正しくありません。")
    if getattr(provider, "_db_available", False):
        try:
            with provider._db_connect() as db:
                db.row_factory = sqlite3.Row
                row = db.execute(
                    "SELECT status, payload_json, executed_at FROM apify_ai_audit_runs WHERE race_date=? AND venue_code=? AND race_no=?",
                    (date, f"{venue:02d}", race_no),
                ).fetchone()
            if row:
                return {"state": row["status"], "date": date, "venue": venue, "race_no": race_no,
                        "executed_at": row["executed_at"], "result": json.loads(row["payload_json"])}
        except Exception:
            pass
    return _apify_audit_schedule_status


@app.get("/api/odds/apify-audit/daily")
def get_daily_apify_audit(date: str = Query(default=None, pattern=r"^\d{8}$")):
    """Return isolated Apify audit captures for a date with exact 120-point coverage rates."""
    race_date = date or datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
    if not re.fullmatch(r"\d{8}", race_date):
        raise HTTPException(status_code=422, detail="日付はYYYYMMDDで指定してください。")
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="検証用DBに接続できません。")
    try:
        with provider._db_connect() as db:
            db.row_factory = sqlite3.Row
            db.execute("""CREATE TABLE IF NOT EXISTS apify_ai_audit_runs (
                race_date TEXT NOT NULL, venue_code TEXT NOT NULL, race_no INTEGER NOT NULL,
                status TEXT NOT NULL, payload_json TEXT NOT NULL, executed_at TEXT NOT NULL,
                PRIMARY KEY (race_date, venue_code, race_no)
            )""")
            rows = db.execute(
                "SELECT venue_code, race_no, status, payload_json, executed_at FROM apify_ai_audit_runs WHERE race_date=? ORDER BY CAST(venue_code AS INTEGER), race_no",
                (race_date,),
            ).fetchall()
    except Exception as exc:
        logger.warning("APIFY_DAILY_AUDIT_READ_FAILED date=%s error=%s", race_date, type(exc).__name__)
        raise HTTPException(status_code=503, detail="今日の検証用オッズを読み込めませんでした。") from exc
    items, source_stats = [], {}
    complete = incomplete = failed = total_priced = 0
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (TypeError, ValueError):
            payload = {}
        odds = payload.get("odds") if isinstance(payload.get("odds"), dict) else {}
        priced = max(0, min(120, int(payload.get("priced_ticket_count") or len(odds))))
        status = str(row["status"] or "incomplete")
        if status == "completed" and priced == 120:
            complete += 1
        elif status == "failed":
            failed += 1
        else:
            incomplete += 1
        total_priced += priced
        source = str(payload.get("source") or "Apify")
        stat = source_stats.setdefault(source, {"source": source, "total_races": 0, "complete_races": 0})
        stat["total_races"] += 1
        if status == "completed" and priced == 120:
            stat["complete_races"] += 1
        items.append({"date": race_date, "venue": int(row["venue_code"]), "race_no": int(row["race_no"]),
                      "status": status, "priced_ticket_count": priced, "expected_odds_count": 120,
                      "source": source, "executed_at": row["executed_at"], "odds": odds})
    total = len(items)
    return {
        "date": race_date, "total_races": total, "complete_races": complete,
        "incomplete_races": incomplete, "failed_races": failed,
        "complete_rate_percent": round(complete / total * 100, 1) if total else 0.0,
        "odds_receive_rate_percent": round(total_priced / (total * 120) * 100, 1) if total else 0.0,
        "source_rates": [{**value, "complete_rate_percent": round(value["complete_races"] / value["total_races"] * 100, 1) if value["total_races"] else 0.0}
                         for value in source_stats.values()],
        "items": items, "isolated_verification_data": True, "live_odds_modified": False,
    }


# Background fill for historical backtests. This only processes races that already
# have both a saved AI prediction and a confirmed evaluation in the requested window.
_APIFY_BACKTEST_BATCH_START = "20261115"
_APIFY_BACKTEST_BATCH_END = "20261214"
_APIFY_BACKTEST_BATCH_DAILY_LIMIT = 24
_APIFY_BACKTEST_BATCH_TASK = None
_APIFY_BACKTEST_BATCH_STATUS = {
    "state": "pending", "start_date": _APIFY_BACKTEST_BATCH_START,
    "end_date": _APIFY_BACKTEST_BATCH_END, "eligible": 0,
    "already_complete": 0, "remaining": None, "batch_limit": _APIFY_BACKTEST_BATCH_DAILY_LIMIT,
    "attempted": 0, "saved": 0, "failed": 0, "current": None,
    "last_error": None, "started_at": None, "finished_at": None,
}


def _persist_apify_backtest_batch_status():
    """Persist the batch checkpoint so a Render restart cannot erase progress."""
    if not getattr(provider, "_db_available", False):
        return
    try:
        payload = json.dumps(_APIFY_BACKTEST_BATCH_STATUS, ensure_ascii=False)
        updated = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
        with provider._db_connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS apify_backtest_batch_state (
                state_id INTEGER PRIMARY KEY, status_json TEXT NOT NULL, updated_at TEXT NOT NULL
            )""")
            db.execute("DELETE FROM apify_backtest_batch_state WHERE state_id=1")
            db.execute("INSERT INTO apify_backtest_batch_state (state_id,status_json,updated_at) VALUES (1,?,?)", (payload, updated))
    except Exception:
        logger.exception("APIFY_BACKTEST_BATCH_CHECKPOINT_SAVE_FAILED")


def _restore_apify_backtest_batch_status():
    """Restore the last durable checkpoint after process startup."""
    if not getattr(provider, "_db_available", False):
        return False
    try:
        with provider._db_connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS apify_backtest_batch_state (
                state_id INTEGER PRIMARY KEY, status_json TEXT NOT NULL, updated_at TEXT NOT NULL
            )""")
            row = db.execute("SELECT status_json FROM apify_backtest_batch_state WHERE state_id=1").fetchone()
        if not row:
            return False
        saved = json.loads(row["status_json"] if hasattr(row, "keys") else row[0])
        if not isinstance(saved, dict):
            return False
        _APIFY_BACKTEST_BATCH_STATUS.update(saved)
        return True
    except Exception:
        logger.exception("APIFY_BACKTEST_BATCH_CHECKPOINT_RESTORE_FAILED")
        return False


async def _apify_backtest_batch_worker(start_date: str = _APIFY_BACKTEST_BATCH_START,
                                       end_date: str = _APIFY_BACKTEST_BATCH_END,
                                       max_races: int = _APIFY_BACKTEST_BATCH_DAILY_LIMIT,
                                       resume_existing: bool = False):
    """Fill missing isolated historical odds; durable checkpoints allow restart recovery."""
    status = _APIFY_BACKTEST_BATCH_STATUS
    if not resume_existing:
        status.update({"attempted": 0, "saved": 0, "failed": 0})
    status.update({"state": "scanning", "start_date": start_date, "end_date": end_date,
                   "batch_limit": max_races,
                   "started_at": datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds"),
                   "last_error": None, "current": None})
    _persist_apify_backtest_batch_status()
    if not os.getenv("APIFY_API_TOKEN", "").strip():
        status.update({"state": "blocked", "last_error": "RenderのAPIFY_API_TOKENが未設定です"})
        return
    if not getattr(provider, "_db_available", False):
        status.update({"state": "blocked", "last_error": "永続DBに接続できません"})
        return
    try:
        with provider._db_connect() as db:
            db.row_factory = sqlite3.Row
            races = db.execute("""
                SELECT DISTINCT p.race_date, p.venue_code, p.race_no
                FROM race_predictions p
                JOIN race_evaluations e
                  ON e.race_date=p.race_date AND e.venue_code=p.venue_code AND e.race_no=p.race_no
                WHERE p.race_date>=? AND p.race_date<=?
                ORDER BY p.race_date, p.venue_code, p.race_no
            """, (start_date, end_date)).fetchall()
            saved_rows = db.execute("""
                SELECT race_date, venue_code, race_no, status, payload_json
                FROM apify_ai_audit_runs
                WHERE race_date>=? AND race_date<=?
            """, (start_date, end_date)).fetchall()
            # Existing odds from BOATERS/Safari/Apify live capture also count as
            # completed. Do not spend Apify credits fetching a race that already
            # has a complete saved snapshot, regardless of its original source.
            snapshot_rows = db.execute("""
                SELECT race_date, venue_code, race_no, payload_json
                FROM race_odds_snapshot_history
                WHERE race_date>=? AND race_date<=?
            """, (start_date, end_date)).fetchall()
        completed = set()
        for row in saved_rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
                odds = payload.get("odds") if isinstance(payload, dict) else None
                if row["status"] == "completed" and isinstance(odds, dict) and len(odds) == 120:
                    completed.add((str(row["race_date"]), str(row["venue_code"]).zfill(2), int(row["race_no"])))
            except (TypeError, ValueError):
                continue
        for row in snapshot_rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
                odds = payload.get("odds") or payload.get("live_odds") or payload.get("closing_odds") or {}
                scratched = payload.get("scratched_boats") or payload.get("live_scratched_boats") or payload.get("closing_scratched_boats") or []
                if not isinstance(odds, dict):
                    continue
                expected = 120 - sum(
                    1 for a in range(1, 7) for b in range(1, 7) if b != a
                    for c in range(1, 7) if c not in (a, b) and ({a, b, c} & set(scratched))
                )
                if expected > 0 and len(odds) >= expected:
                    completed.add((str(row["race_date"]), str(row["venue_code"]).zfill(2), int(row["race_no"])))
            except (TypeError, ValueError):
                continue
        queue = []
        for race in races:
            key = (str(race["race_date"]), str(race["venue_code"]).zfill(2), int(race["race_no"]))
            if key not in completed:
                queue.append(key)
        status.update({"eligible": len(races), "already_complete": len(completed),
                       "remaining": len(queue), "state": "running" if queue else "completed"})
        _persist_apify_backtest_batch_status()
        # Process the full eligible queue in bounded chunks. The 24-race limit
        # controls chunk size, not total work; this avoids requiring manual restarts.
        for index, (race_date, venue_code, race_no) in enumerate(queue):
            status["current"] = {"date": race_date, "venue": int(venue_code), "race_no": race_no}
            status["attempted"] += 1
            _persist_apify_backtest_batch_status()
            try:
                result = await _execute_scheduled_apify_ai_audit(race_date, int(venue_code), race_no)
                count = int(result.get("priced_ticket_count") or 0)
                run_state = "completed" if count == 120 else "incomplete"
                _save_apify_audit_run(race_date, int(venue_code), race_no, run_state, result)
                if run_state == "completed":
                    status["saved"] += 1
                else:
                    status["failed"] += 1
                    status["last_error"] = f"{race_date} {venue_code}場 {race_no}R: 120点未満 ({count}点)"
            except Exception as exc:
                message = f"{race_date} {venue_code}場 {race_no}R: {type(exc).__name__}: {str(exc)[:180]}"
                status["failed"] += 1
                status["last_error"] = message
                logger.exception("APIFY_BACKTEST_BATCH_RACE_FAILED %s", message)
                try:
                    _save_apify_audit_run(race_date, int(venue_code), race_no, "failed",
                                          {"error": message, "preview_only": True})
                except Exception:
                    logger.exception("APIFY_BACKTEST_BATCH_FAILURE_SAVE_FAILED")
            processed = index + 1
            status["remaining"] = max(0, len(queue) - processed + status["failed"])
            _persist_apify_backtest_batch_status()
            if processed < len(queue):
                await asyncio.sleep(8)
        status["current"] = None
        status["remaining"] = status["failed"]
        status["state"] = "completed" if status["failed"] == 0 else "completed_with_errors"
        _persist_apify_backtest_batch_status()
    except Exception as exc:
        status.update({"state": "failed", "last_error": f"{type(exc).__name__}: {str(exc)[:250]}"})
        _persist_apify_backtest_batch_status()
        logger.exception("APIFY_BACKTEST_BATCH_WORKER_FAILED")
    finally:
        status["finished_at"] = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
        _persist_apify_backtest_batch_status()


@app.get("/api/odds/apify-backtest-batch/preview")
def preview_apify_backtest_batch(
    start_date: str = Query(_APIFY_BACKTEST_BATCH_START, pattern=r"^\d{8}$"),
    end_date: str = Query(_APIFY_BACKTEST_BATCH_END, pattern=r"^\d{8}$"),
):
    """Read-only estimate of eligible historical races; never calls Apify."""
    try:
        start_dt = datetime.strptime(start_date, "%Y%m%d").date()
        end_dt = datetime.strptime(end_date, "%Y%m%d").date()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="日付はYYYYMMDDで指定してください。") from exc
    if end_dt < start_dt or (end_dt - start_dt).days > 365:
        raise HTTPException(status_code=422, detail="期間は1日以上、最大366日以内で指定してください。")
    if not getattr(provider, "_db_available", False):
        return {"state": "blocked", "reason": "永続DBに接続できません",
                "start_date": start_date, "end_date": end_date,
                "eligible": None, "already_complete": None, "remaining": None,
                "preview_only": True, "apify_calls": 0}
    try:
        with provider._db_connect() as db:
            db.row_factory = sqlite3.Row
            races = db.execute("""
                SELECT DISTINCT p.race_date, p.venue_code, p.race_no
                FROM race_predictions p
                JOIN race_evaluations e
                  ON e.race_date=p.race_date AND e.venue_code=p.venue_code AND e.race_no=p.race_no
                WHERE p.race_date>=? AND p.race_date<=?
                ORDER BY p.race_date, p.venue_code, p.race_no
            """, (start_date, end_date)).fetchall()
            saved_rows = db.execute("""
                SELECT race_date, venue_code, race_no, status, payload_json
                FROM apify_ai_audit_runs
                WHERE race_date>=? AND race_date<=?
            """, (start_date, end_date)).fetchall()
            snapshot_rows = db.execute("""
                SELECT race_date, venue_code, race_no, payload_json
                FROM race_odds_snapshot_history
                WHERE race_date>=? AND race_date<=?
            """, (start_date, end_date)).fetchall()
        completed = set()
        for row in saved_rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
                odds = payload.get("odds") if isinstance(payload, dict) else None
                if row["status"] == "completed" and isinstance(odds, dict) and len(odds) == 120:
                    completed.add((str(row["race_date"]), str(row["venue_code"]).zfill(2), int(row["race_no"])))
            except (TypeError, ValueError):
                continue
        for row in snapshot_rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
                odds = payload.get("odds") or payload.get("live_odds") or payload.get("closing_odds") or {}
                scratched = payload.get("scratched_boats") or payload.get("live_scratched_boats") or payload.get("closing_scratched_boats") or []
                if not isinstance(odds, dict):
                    continue
                scratched_set = {int(x) for x in scratched}
                expected = 120 - sum(
                    1 for a in range(1, 7) for b in range(1, 7) if b != a
                    for c in range(1, 7) if c not in (a, b) and ({a, b, c} & scratched_set)
                )
                if expected > 0 and len(odds) >= expected:
                    completed.add((str(row["race_date"]), str(row["venue_code"]).zfill(2), int(row["race_no"])))
            except (TypeError, ValueError):
                continue
        eligible_keys = [
            (str(race["race_date"]), str(race["venue_code"]).zfill(2), int(race["race_no"]))
            for race in races
        ]
        eligible_set = set(eligible_keys)
        already_complete_count = len(eligible_set & completed)
        queue = [key for key in eligible_keys if key not in completed]
        by_venue = {}
        for _, venue_code, _ in queue:
            by_venue[venue_code] = by_venue.get(venue_code, 0) + 1
        return {
            "state": "preview_ready", "start_date": start_date, "end_date": end_date,
            "eligible": len(races), "already_complete": already_complete_count,
            "remaining": len(queue), "remaining_by_venue": by_venue,
            "preview_only": True, "apify_calls": 0,
            "note": "件数確認のみ。Apify取得・オッズ保存・買い目変更は行っていません。",
        }
    except Exception as exc:
        logger.exception("APIFY_BACKTEST_BATCH_PREVIEW_FAILED")
        raise HTTPException(status_code=500, detail=f"対象件数の確認に失敗しました: {type(exc).__name__}") from exc


@app.get("/api/odds/apify-backtest-batch/status")
def get_apify_backtest_batch_status():
    return dict(_APIFY_BACKTEST_BATCH_STATUS)


@app.post("/api/odds/apify-backtest-batch/start")
async def start_apify_backtest_batch(
    start_date: str = Query(_APIFY_BACKTEST_BATCH_START, pattern=r"^\d{8}$"),
    end_date: str = Query(_APIFY_BACKTEST_BATCH_END, pattern=r"^\d{8}$"),
    max_races: int = Query(_APIFY_BACKTEST_BATCH_DAILY_LIMIT, ge=1, le=24),
):
    """Start a full resumable backfill; processes at most 24 races per bounded chunk."""
    global _APIFY_BACKTEST_BATCH_TASK
    try:
        start_dt = datetime.strptime(start_date, "%Y%m%d").date()
        end_dt = datetime.strptime(end_date, "%Y%m%d").date()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="日付はYYYYMMDDで指定してください。") from exc
    if end_dt < start_dt or (end_dt - start_dt).days > 365:
        raise HTTPException(status_code=422, detail="期間は1日以上、最大366日以内で指定してください。")
    if _APIFY_BACKTEST_BATCH_TASK and not _APIFY_BACKTEST_BATCH_TASK.done():
        return {"state": "already_running", **_APIFY_BACKTEST_BATCH_STATUS}
    _APIFY_BACKTEST_BATCH_TASK = asyncio.create_task(
        _apify_backtest_batch_worker(start_date, end_date, max_races)
    )
    return {"state": "started", "start_date": start_date, "end_date": end_date,
            "batch_limit": max_races, "note": "対象期間の未取得レースを24件以下の単位で順次すべて取得します。失敗分は最後に確認できます。"}


@app.on_event("startup")
async def start_apify_backtest_batch_worker():
    global _APIFY_BACKTEST_BATCH_TASK
    restored = _restore_apify_backtest_batch_status()
    previous_state = _APIFY_BACKTEST_BATCH_STATUS.get("state")
    if restored and previous_state in {"scanning", "running"}:
        # Rebuild the queue from durable prediction/result rows and completed audit
        # records. Already completed races are skipped; unfinished races resume.
        start_date = _APIFY_BACKTEST_BATCH_STATUS.get("start_date") or _APIFY_BACKTEST_BATCH_START
        end_date = _APIFY_BACKTEST_BATCH_STATUS.get("end_date") or _APIFY_BACKTEST_BATCH_END
        max_races = int(_APIFY_BACKTEST_BATCH_STATUS.get("batch_limit") or _APIFY_BACKTEST_BATCH_DAILY_LIMIT)
        logger.info("APIFY_BACKTEST_BATCH_AUTO_RESUME start=%s end=%s", start_date, end_date)
        _APIFY_BACKTEST_BATCH_TASK = asyncio.create_task(
            _apify_backtest_batch_worker(start_date, end_date, max_races, resume_existing=True)
        )
        return
    # New batches still require an explicit start request; deployment alone
    # must never initiate a new paid Apify run.
    logger.info("APIFY_BACKTEST_BATCH_NO_INTERRUPTED_RUN_TO_RESUME")
    return
    if _APIFY_BACKTEST_BATCH_TASK is None or _APIFY_BACKTEST_BATCH_TASK.done():
        _APIFY_BACKTEST_BATCH_TASK = asyncio.create_task(_apify_backtest_batch_worker())


@app.on_event("shutdown")
async def stop_apify_backtest_batch_worker():
    global _APIFY_BACKTEST_BATCH_TASK
    if _APIFY_BACKTEST_BATCH_TASK and not _APIFY_BACKTEST_BATCH_TASK.done():
        _APIFY_BACKTEST_BATCH_TASK.cancel()
        try:
            await _APIFY_BACKTEST_BATCH_TASK
        except asyncio.CancelledError:
            pass
    _APIFY_BACKTEST_BATCH_TASK = None


# Automatic odds capture for every venue holding races today, 2026-12-14.
# Capture each race once, 14 minutes before its scheduled deadline, into the
# isolated Apify audit table only. This does not write live odds or purchase records.
_APIFY_TODAY_ODDS_DATE = "20261214"
_APIFY_TODAY_VENUES = tuple(range(1, 25))
_APIFY_TODAY_ODDS_LEAD_MINUTES = 14
_APIFY_TODAY_ODDS_TASK = None
_APIFY_TODAY_ODDS_ATTEMPTED = set()
_APIFY_TODAY_ODDS_STATUS = {
    "state": "pending", "date": _APIFY_TODAY_ODDS_DATE,
    "venues": [], "all_today_venues": True, "lead_minutes": _APIFY_TODAY_ODDS_LEAD_MINUTES,
    "scheduled": 0, "attempted": 0, "completed": 0,
    "incomplete": 0, "failed": 0, "current": None,
    "venues_scanned": 0, "races_seen": 0, "last_venue": None,
    "last_scan_at": None, "last_error": None, "items": [],
}


def _apify_today_odds_existing_status(race_date: str, venue: int, race_no: int):
    if not getattr(provider, "_db_available", False):
        return None
    try:
        with provider._db_connect() as db:
            row = db.execute("""
                SELECT status, payload_json, executed_at
                FROM apify_ai_audit_runs
                WHERE race_date=? AND venue_code=? AND race_no=?
            """, (race_date, f"{venue:02d}", race_no)).fetchone()
        if not row:
            return None
        return {"status": row[0], "payload": json.loads(row[1] or "{}"), "executed_at": row[2]}
    except Exception:
        logger.exception("APIFY_TODAY_ODDS_EXISTING_STATUS_READ_FAILED")
        return None


async def _apify_today_odds_worker():
    status = _APIFY_TODAY_ODDS_STATUS
    tz = ZoneInfo("Asia/Tokyo")
    if datetime.now(tz).strftime("%Y%m%d") != _APIFY_TODAY_ODDS_DATE:
        status.update({"state": "not_today", "last_error": "対象日を過ぎています"})
        return
    if not os.getenv("APIFY_API_TOKEN", "").strip():
        status.update({"state": "blocked", "last_error": "RenderのAPIFY_API_TOKENが未設定です"})
        return
    if not getattr(provider, "_db_available", False):
        status.update({"state": "blocked", "last_error": "永続DBに接続できません"})
        return
    status["state"] = "watching"
    logger.info("APIFY_TODAY_ODDS_WORKER_STARTED date=%s venues=%s",
                _APIFY_TODAY_ODDS_DATE, _APIFY_TODAY_VENUES)
    while True:
        now = datetime.now(tz)
        if now.strftime("%Y%m%d") != _APIFY_TODAY_ODDS_DATE:
            status["state"] = "finished"
            return
        status["last_scan_at"] = now.isoformat(timespec="seconds")
        try:
            venue_data = await provider.get_today_venues(_APIFY_TODAY_ODDS_DATE)
            venues = venue_data.get("venues") or {}
            # Scan currently開催中 venues, plus ended venues only when a
            # prior odds capture failed and still needs a successful retry.
            active_venues = sorted(
                int(code) for code, info in venues.items()
                if str(code).isdigit()
                and int(code) in range(1, 25)
                and str((info or {}).get("status") or "") in ("開催中", "結果待ち", "終了")
            )
            status["venues"] = active_venues
            status["venues_scanned"] = 0
            status["races_seen"] = 0
            for venue in active_venues:
                status["last_venue"] = venue
                try:
                    race_data = await asyncio.wait_for(
                        provider.get_venue_races(str(venue), _APIFY_TODAY_ODDS_DATE),
                        timeout=25.0,
                    )
                    status["venues_scanned"] += 1
                    races = race_data.get("races") or []
                    status["races_seen"] += len(races)
                    for race_item in races:
                        try:
                            race_no = int(race_item.get("race_no") or 0)
                        except (TypeError, ValueError):
                            continue
                        if race_no not in range(1, 13):
                            continue
                        deadline = _parse_race_deadline(race_item.get("closed_at"), now.date())
                        key = (_APIFY_TODAY_ODDS_DATE, venue, race_no)
                        if key in _APIFY_TODAY_ODDS_ATTEMPTED:
                            continue
                        prior = _apify_today_odds_existing_status(_APIFY_TODAY_ODDS_DATE, venue, race_no)
                        # A saved live snapshot is final. For ended venues, retry
                        # only races with a recorded failed capture; never start
                        # new historical captures after the venue has ended.
                        if prior and prior["status"] == "completed":
                            prior_payload = prior.get("payload") or {}
                            if prior_payload.get("saved_to_live_odds") is True:
                                _APIFY_TODAY_ODDS_ATTEMPTED.add(key)
                                continue
                        venue_status = str((venues.get(str(venue)) or {}).get("status") or "")
                        venue_finished = venue_status in ("結果待ち", "終了")
                        retry_after_end = (
                            venue_finished
                            and prior is not None
                            and prior.get("status") == "failed"
                        )
                        if venue_finished and not retry_after_end:
                            continue
                        if deadline is None:
                            if not retry_after_end:
                                continue
                        elif deadline <= now:
                            if not retry_after_end:
                                continue
                        else:
                            capture_at = deadline - timedelta(minutes=_APIFY_TODAY_ODDS_LEAD_MINUTES)
                            if now < capture_at:
                                status["scheduled"] += 1
                                continue
                        _APIFY_TODAY_ODDS_ATTEMPTED.add(key)
                        status["attempted"] += 1
                        status["current"] = {"date": _APIFY_TODAY_ODDS_DATE,
                                             "venue": venue, "race_no": race_no,
                                             "deadline": deadline.isoformat(timespec="minutes")}
                        try:
                            # T-14 Apify capture is a verified full market and is now
                            # persisted through the same live snapshot/history path as T-10/T-5.
                            snapshot = await _fetch_apify_full_trifecta_odds(
                                _APIFY_TODAY_ODDS_DATE, venue, race_no
                            )
                            odds = snapshot.get("odds") or {}
                            if len(odds) != 120:
                                raise RuntimeError(f"3連単オッズ不足: {len(odds)}/120点")
                            captured_at = datetime.now(tz).isoformat(timespec="seconds")
                            snapshot.update({
                                "fetched_at": captured_at,
                                "live_fetched_at": captured_at,
                                "odds_phase": "live",
                                "capture_target_minutes": 14,
                                "scheduled_deadline": deadline.isoformat(timespec="seconds"),
                                "seconds_before_deadline": int((deadline - datetime.now(tz)).total_seconds()),
                                "source": "Apify Japan Boat Racing Data",
                                "server_scheduled_capture": True,
                            })
                            if not provider.save_odds_snapshot(_APIFY_TODAY_ODDS_DATE, venue, race_no, snapshot):
                                raise RuntimeError("通常オッズスナップショット保存失敗")
                            if not provider.save_odds_snapshot_history(_APIFY_TODAY_ODDS_DATE, venue, race_no, snapshot):
                                raise RuntimeError("通常オッズ履歴保存失敗")
                            provider.record_odds_update(
                                _APIFY_TODAY_ODDS_DATE, venue, race_no,
                                source="Apify自動取得（締切14分前）",
                                success=True, odds_count=len(odds), observed_at=captured_at
                            )
                            audit_result = {
                                "date": _APIFY_TODAY_ODDS_DATE, "venue": venue, "race_no": race_no,
                                "priced_ticket_count": len(odds), "expected_odds_count": 120,
                                "odds": odds, "source": snapshot["source"],
                                "preview_only": False, "saved_to_live_odds": True,
                                "executed_at": captured_at,
                            }
                            _save_apify_audit_run(
                                _APIFY_TODAY_ODDS_DATE, venue, race_no, "completed", audit_result
                            )
                            status["completed"] += 1
                            status["items"].append({
                                "venue": venue, "race_no": race_no, "state": "completed",
                                "odds_count": len(odds), "saved_to_live_odds": True,
                                "source": snapshot["source"], "executed_at": captured_at
                            })
                            logger.info("APIFY_TODAY_ODDS_LIVE_SAVED venue=%s race=%s count=%s",
                                        venue, race_no, len(odds))
                        except Exception as exc:
                            message = f"{venue:02d}場 {race_no}R: {type(exc).__name__}: {str(exc)[:180]}"
                            status["failed"] += 1
                            status["last_error"] = message
                            status["items"].append({"venue": venue, "race_no": race_no,
                                                    "state": "failed", "error": message})
                            logger.exception("APIFY_TODAY_ODDS_RACE_FAILED %s", message)
                            # A failed capture must remain retryable while the
                            # venue is still開催中 and the race deadline is ahead.
                            _APIFY_TODAY_ODDS_ATTEMPTED.discard(key)
                            try:
                                _save_apify_audit_run(_APIFY_TODAY_ODDS_DATE, venue, race_no,
                                                      "failed", {"error": message, "preview_only": True})
                            except Exception:
                                logger.exception("APIFY_TODAY_ODDS_FAILURE_SAVE_FAILED")
                        status["current"] = None
                        status["last_scan_at"] = datetime.now(tz).isoformat(timespec="seconds")
                        await asyncio.sleep(8)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    message = f"{venue:02d}場のレース一覧取得失敗: {type(exc).__name__}: {str(exc)[:180]}"
                    status["last_error"] = message
                    logger.exception("APIFY_TODAY_ODDS_VENUE_SCAN_FAILED %s", message)
                finally:
                    status["last_scan_at"] = datetime.now(tz).isoformat(timespec="seconds")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            status["last_error"] = f"{type(exc).__name__}: {str(exc)[:220]}"
            logger.exception("APIFY_TODAY_ODDS_SCAN_FAILED")
        await asyncio.sleep(30)


@app.get("/api/odds/apify-today-venues/status")
def get_apify_today_venues_status():
    return dict(_APIFY_TODAY_ODDS_STATUS)


@app.on_event("startup")
async def start_apify_today_venues_worker():
    global _APIFY_TODAY_ODDS_TASK
    if _APIFY_AUTO_ENABLED and datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d") == _APIFY_TODAY_ODDS_DATE:
        if _APIFY_TODAY_ODDS_TASK is None or _APIFY_TODAY_ODDS_TASK.done():
            _APIFY_TODAY_ODDS_TASK = asyncio.create_task(_apify_today_odds_worker())


@app.on_event("shutdown")
async def stop_apify_today_venues_worker():
    global _APIFY_TODAY_ODDS_TASK
    if _APIFY_TODAY_ODDS_TASK and not _APIFY_TODAY_ODDS_TASK.done():
        _APIFY_TODAY_ODDS_TASK.cancel()
        try:
            await _APIFY_TODAY_ODDS_TASK
        except asyncio.CancelledError:
            pass
    _APIFY_TODAY_ODDS_TASK = None

# Nightly next-day odds probe: 23:45 JST. Only complete 120-ticket markets are saved.
_APIFY_NIGHTLY_ODDS_TASK = None
_APIFY_NIGHTLY_ODDS_STATUS = {"state":"waiting","scheduled_time":"23:45 JST","date":None,"venues_checked":0,"races_checked":0,"saved":0,"unavailable":0,"failed":0,"current":None,"last_error":None}

async def _apify_nightly_odds_worker():
    status = _APIFY_NIGHTLY_ODDS_STATUS
    tz = ZoneInfo("Asia/Tokyo")
    while True:
        now = datetime.now(tz)
        target = now.replace(hour=23, minute=45, second=0, microsecond=0)
        if now >= target:
            target += timedelta(days=1)
        await asyncio.sleep(max(1, (target-now).total_seconds()))
        race_date = (datetime.now(tz).date()+timedelta(days=1)).strftime("%Y%m%d")
        status.update({"state":"running","date":race_date,"venues_checked":0,"races_checked":0,"saved":0,"unavailable":0,"failed":0,"current":None,"last_error":None})
        if not os.getenv("APIFY_API_TOKEN","").strip() or not getattr(provider,"_db_available",False):
            status.update({"state":"blocked","last_error":"APIFY_API_TOKENまたは永続DBが未設定"})
            continue
        try:
            schedule = await provider.get_today_venues(race_date, force_refresh=True)
            venues = schedule.get("venues") or {}
            for venue_text in sorted(venues, key=lambda x: int(x) if str(x).isdigit() else 99):
                if not str(venue_text).isdigit() or int(venue_text) not in range(1,25):
                    continue
                venue = int(venue_text)
                status["venues_checked"] += 1
                try:
                    program = await provider.get_venue_races(str(venue), race_date)
                    for race in program.get("races") or []:
                        race_no = int(race.get("race_no") or 0)
                        if race_no not in range(1,13):
                            continue
                        status["races_checked"] += 1
                        status["current"] = {"date":race_date,"venue":venue,"race_no":race_no}
                        try:
                            snap = await _fetch_apify_full_trifecta_odds(race_date,venue,race_no)
                            odds = snap.get("odds") or {}
                            if len(odds) != 120:
                                status["unavailable"] += 1
                                continue
                            stamp = datetime.now(tz).isoformat(timespec="seconds")
                            snap.update({"fetched_at":stamp,"live_fetched_at":stamp,"odds_phase":"previous_night","capture_target_minutes":None,"scheduled_deadline":race.get("closed_at"),"seconds_before_deadline":None,"source":"Apify Japan Boat Racing Data","server_scheduled_capture":True,"capture_window":"previous_night_2345"})
                            if not provider.save_odds_snapshot(race_date,venue,race_no,snap):
                                raise RuntimeError("オッズスナップショット保存失敗")
                            if not provider.save_odds_snapshot_history(race_date,venue,race_no,snap):
                                raise RuntimeError("オッズ履歴保存失敗")
                            audit = {"date":race_date,"venue":venue,"race_no":race_no,"priced_ticket_count":120,"expected_odds_count":120,"odds":odds,"source":snap["source"],"preview_only":False,"saved_to_live_odds":True,"capture_window":"previous_night_2345","executed_at":stamp}
                            _save_apify_audit_run(race_date,venue,race_no,"completed",audit)
                            status["saved"] += 1
                        except HTTPException as exc:
                            if exc.status_code in (404,422,502): status["unavailable"] += 1
                            else: status["failed"] += 1
                        except Exception as exc:
                            status["failed"] += 1
                            status["last_error"] = f"{venue:02d}場{race_no}R: {type(exc).__name__}: {str(exc)[:160]}"
                        status["current"] = None
                        await asyncio.sleep(2)
                except Exception as exc:
                    status["failed"] += 1
                    status["last_error"] = f"{venue:02d}場一覧: {type(exc).__name__}: {str(exc)[:160]}"
            status.update({"state":"completed","completed_at":datetime.now(tz).isoformat(timespec="seconds")})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            status.update({"state":"failed","last_error":f"{type(exc).__name__}: {str(exc)[:200]}"})
            logger.exception("APIFY_NIGHTLY_ODDS_WORKER_FAILED")

@app.get("/api/odds/apify-nightly/status")
def get_apify_nightly_odds_status():
    return dict(_APIFY_NIGHTLY_ODDS_STATUS)

@app.on_event("startup")
async def start_apify_nightly_odds_worker():
    global _APIFY_NIGHTLY_ODDS_TASK
    if _APIFY_AUTO_ENABLED and (_APIFY_NIGHTLY_ODDS_TASK is None or _APIFY_NIGHTLY_ODDS_TASK.done()):
        _APIFY_NIGHTLY_ODDS_TASK = asyncio.create_task(_apify_nightly_odds_worker())
    else:
        _APIFY_NIGHTLY_ODDS_STATUS.update({"state": "paused", "last_error": "自動Apify取得は停止中（KRESTIVA_ENABLE_APIFY_AUTO=false）"})

@app.on_event("shutdown")
async def stop_apify_nightly_odds_worker():
    global _APIFY_NIGHTLY_ODDS_TASK
    if _APIFY_NIGHTLY_ODDS_TASK and not _APIFY_NIGHTLY_ODDS_TASK.done():
        _APIFY_NIGHTLY_ODDS_TASK.cancel()
        try: await _APIFY_NIGHTLY_ODDS_TASK
        except asyncio.CancelledError: pass
    _APIFY_NIGHTLY_ODDS_TASK = None


# Production-safe Apify capture: isolated audit storage only.
# Does not write race_odds_snapshot, race_odds_snapshot_history, BOATERS odds,
# bankroll, tickets, or purchase records.
# Separate opt-in for the isolated T-14 audit worker. Keep the legacy
# KRESTIVA_ENABLE_APIFY_AUTO flag false so its previous-night live-odds writer
# remains disabled.
_PROD_APIFY_ISOLATED_CAPTURE_ENABLED = (
    os.getenv("KRESTIVA_ENABLE_APIFY_ISOLATED_AUTO", "false").strip().lower() in ("1", "true", "yes", "on")
)
_PROD_APIFY_CAPTURE_LEAD_MINUTES = 14
_PROD_APIFY_CAPTURE_TASK = None
_PROD_APIFY_CAPTURE_ATTEMPTED = set()
_PROD_APIFY_CAPTURE_STATUS = {
    "state": "paused", "date": None, "lead_minutes": _PROD_APIFY_CAPTURE_LEAD_MINUTES,
    "venues": [], "scanned": 0, "races_seen": 0, "attempted": 0,
    "completed": 0, "failed": 0, "current": None, "last_error": None,
    "note": "Apify専用監査テーブルにのみ保存。通常オッズ・BOATERSオッズは変更しません。",
}


def _prod_apify_existing_audit(race_date: str, venue: int, race_no: int):
    if not getattr(provider, "_db_available", False):
        return None
    try:
        with provider._db_connect() as db:
            row = db.execute(
                "SELECT status, payload_json, executed_at FROM apify_ai_audit_runs WHERE race_date=? AND venue_code=? AND race_no=?",
                (race_date, f"{venue:02d}", race_no),
            ).fetchone()
        if not row:
            return None
        payload_raw = row["payload_json"] if hasattr(row, "keys") else row[1]
        status_value = row["status"] if hasattr(row, "keys") else row[0]
        executed_at = row["executed_at"] if hasattr(row, "keys") else row[2]
        return {"status": status_value, "payload": json.loads(payload_raw or "{}"), "executed_at": executed_at}
    except Exception:
        logger.exception("PROD_APIFY_EXISTING_AUDIT_READ_FAILED")
        return None


async def _prod_apify_isolated_capture_worker():
    status = _PROD_APIFY_CAPTURE_STATUS
    tz = ZoneInfo("Asia/Tokyo")
    if not _PROD_APIFY_ISOLATED_CAPTURE_ENABLED:
        status.update({"state": "paused", "last_error": "KRESTIVA_ENABLE_APIFY_AUTO=false"})
        return
    if not os.getenv("APIFY_API_TOKEN", "").strip() or not getattr(provider, "_db_available", False):
        status.update({"state": "blocked", "last_error": "APIFY_API_TOKENまたは永続DBが未設定"})
        return
    status.update({"state": "watching", "last_error": None})
    while True:
        now = datetime.now(tz)
        race_date = now.strftime("%Y%m%d")
        status["date"] = race_date
        try:
            schedule = await provider.get_today_venues(race_date)
            venue_map = schedule.get("venues") or {}
            active_venues = sorted(
                int(code) for code in venue_map
                if str(code).isdigit() and int(code) in range(1, 25)
            )
            status["venues"] = active_venues
            for venue in active_venues:
                try:
                    program = await asyncio.wait_for(
                        provider.get_venue_races(str(venue), race_date), timeout=25.0
                    )
                    status["scanned"] += 1
                    races = program.get("races") or []
                    status["races_seen"] += len(races)
                    for item in races:
                        try:
                            race_no = int(item.get("race_no") or 0)
                        except (TypeError, ValueError):
                            continue
                        if race_no not in range(1, 13):
                            continue
                        deadline = _parse_race_deadline(item.get("closed_at"), now.date())
                        if deadline is None or deadline <= now:
                            continue
                        capture_at = deadline - timedelta(minutes=_PROD_APIFY_CAPTURE_LEAD_MINUTES)
                        if now < capture_at:
                            continue
                        key = (race_date, venue, race_no)
                        if key in _PROD_APIFY_CAPTURE_ATTEMPTED:
                            continue
                        # A complete audit record is the only dedupe signal. Existing
                        # BOATERS snapshots do not suppress independent Apify capture.
                        prior = _prod_apify_existing_audit(race_date, venue, race_no)
                        if prior and prior.get("status") == "completed":
                            payload = prior.get("payload") or {}
                            odds = payload.get("odds") if isinstance(payload, dict) else None
                            if isinstance(odds, dict) and len(odds) == 120:
                                _PROD_APIFY_CAPTURE_ATTEMPTED.add(key)
                                continue
                        _PROD_APIFY_CAPTURE_ATTEMPTED.add(key)
                        status["attempted"] += 1
                        status["current"] = {"date": race_date, "venue": venue, "race_no": race_no}
                        try:
                            result = await _execute_scheduled_apify_ai_audit(race_date, venue, race_no)
                            odds = result.get("odds") or {}
                            if not isinstance(odds, dict) or len(odds) != 120:
                                raise RuntimeError(f"3連単オッズ不足: {len(odds) if isinstance(odds, dict) else 0}/120点")
                            stamp = datetime.now(tz).isoformat(timespec="seconds")
                            result.update({
                                "fetched_at": stamp, "source": "Apify Japan Boat Racing Data",
                                "capture_window": "T-14", "capture_target_minutes": _PROD_APIFY_CAPTURE_LEAD_MINUTES,
                                "scheduled_deadline": deadline.isoformat(timespec="seconds"),
                                "preview_only": True, "saved_to_live_odds": False,
                                "note": "Apify専用監査データとして保存。通常オッズ・BOATERSオッズには反映していません。",
                            })
                            _save_apify_audit_run(race_date, venue, race_no, "completed", result)
                            status["completed"] += 1
                        except Exception as exc:
                            message = f"{venue:02d}場{race_no}R: {type(exc).__name__}: {str(exc)[:160]}"
                            status["failed"] += 1
                            status["last_error"] = message
                            try:
                                _save_apify_audit_run(race_date, venue, race_no, "failed", {
                                    "date": race_date, "venue": venue, "race_no": race_no,
                                    "error": message, "preview_only": True, "saved_to_live_odds": False,
                                })
                            except Exception:
                                logger.exception("PROD_APIFY_ISOLATED_FAILURE_AUDIT_SAVE_FAILED")
                            logger.exception("PROD_APIFY_ISOLATED_CAPTURE_FAILED %s", message)
                        finally:
                            status["current"] = None
                        await asyncio.sleep(8)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    status["last_error"] = f"{venue:02d}場一覧: {type(exc).__name__}: {str(exc)[:160]}"
                    logger.exception("PROD_APIFY_ISOLATED_VENUE_SCAN_FAILED")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            status["last_error"] = f"{type(exc).__name__}: {str(exc)[:180]}"
            logger.exception("PROD_APIFY_ISOLATED_SCAN_FAILED")
        await asyncio.sleep(30)


@app.post("/api/odds/apify-production-capture/test")
async def run_prod_apify_isolated_capture_test(request: Request):
    """Manually test exactly one today's race; save only to the isolated Apify audit table."""
    trigger_secret = os.getenv("APIFY_IMPORT_TRIGGER_TOKEN", "").strip()
    supplied_secret = request.headers.get("x-apify-import-token", "")
    if not trigger_secret or not secrets.compare_digest(supplied_secret, trigger_secret):
        raise HTTPException(status_code=403, detail="Apify取込用トークンが未設定、または一致しません。")
    if not os.getenv("APIFY_API_TOKEN", "").strip():
        raise HTTPException(status_code=503, detail="APIFY_API_TOKENが未設定です。")
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="永続DBが利用できません。")
    try:
        body = await request.json()
        race_date = str(body.get("date") or datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")).replace("-", "")
        venue = int(body.get("venue"))
        race_no = int(body.get("race_no"))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=400, detail="date・venue・race_noを指定してください。")
    today = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
    if race_date != today or not re.fullmatch(r"\d{8}", race_date) or venue not in range(1, 25) or race_no not in range(1, 13):
        raise HTTPException(status_code=422, detail="本日のdate、venue（1〜24）、race_no（1〜12）を指定してください。")
    existing = _prod_apify_existing_audit(race_date, venue, race_no)
    if existing and existing.get("status") == "completed":
        payload = existing.get("payload") or {}
        odds = payload.get("odds") if isinstance(payload, dict) else None
        if isinstance(odds, dict) and len(odds) == 120:
            raise HTTPException(status_code=409, detail="このレースはApify監査データ取得済みです。重複課金を避けるため停止しました。")
    try:
        result = await _execute_scheduled_apify_ai_audit(race_date, venue, race_no)
        odds = result.get("odds") or {}
        if not isinstance(odds, dict) or len(odds) != 120:
            raise RuntimeError(f"3連単オッズ不足: {len(odds) if isinstance(odds, dict) else 0}/120点")
        result.update({
            "source": "Apify Japan Boat Racing Data",
            "capture_mode": "manual_single_race_test",
            "preview_only": True,
            "saved_to_live_odds": False,
            "note": "手動1レース検証。Apify専用監査テーブルのみ保存し、BOATERS・通常オッズ・購入関連データは変更しません。",
        })
        _save_apify_audit_run(race_date, venue, race_no, "completed", result)
        return {"accepted": True, "saved": True, "live_odds_changed": False,
                "date": race_date, "venue": venue, "race_no": race_no,
                "priced_ticket_count": len(odds), "expected_odds_count": 120,
                "result": result}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("PROD_APIFY_SINGLE_RACE_TEST_FAILED")
        try:
            _save_apify_audit_run(race_date, venue, race_no, "failed", {
                "date": race_date, "venue": venue, "race_no": race_no,
                "error": f"{type(exc).__name__}: {str(exc)[:300]}",
                "preview_only": True, "saved_to_live_odds": False,
            })
        except Exception:
            logger.exception("PROD_APIFY_SINGLE_RACE_FAILURE_AUDIT_SAVE_FAILED")
        raise HTTPException(status_code=502, detail=f"Apify1レース検証失敗: {type(exc).__name__}") from exc


@app.get("/api/odds/apify-production-capture/status")
def get_prod_apify_isolated_capture_status():
    return dict(_PROD_APIFY_CAPTURE_STATUS)


@app.on_event("startup")
async def start_prod_apify_isolated_capture():
    global _PROD_APIFY_CAPTURE_TASK
    if _PROD_APIFY_ISOLATED_CAPTURE_ENABLED:
        if _PROD_APIFY_CAPTURE_TASK is None or _PROD_APIFY_CAPTURE_TASK.done():
            _PROD_APIFY_CAPTURE_TASK = asyncio.create_task(_prod_apify_isolated_capture_worker())
    else:
        _PROD_APIFY_CAPTURE_STATUS.update({"state": "paused", "last_error": "自動取得は停止中"})


@app.on_event("shutdown")
async def stop_prod_apify_isolated_capture():
    global _PROD_APIFY_CAPTURE_TASK
    if _PROD_APIFY_CAPTURE_TASK and not _PROD_APIFY_CAPTURE_TASK.done():
        _PROD_APIFY_CAPTURE_TASK.cancel()
        try:
            await _PROD_APIFY_CAPTURE_TASK
        except asyncio.CancelledError:
            pass
    _PROD_APIFY_CAPTURE_TASK = None


_APIFY_AUTO_PREVIEW_LOCKS = {}
_APIFY_AUTO_PREVIEW_DAILY_COUNT = {}


def _apify_audit_cache_is_fresh(executed_at: str, max_age_seconds: int = 180) -> bool:
    try:
        captured = datetime.fromisoformat(str(executed_at))
        if captured.tzinfo is None:
            captured = captured.replace(tzinfo=ZoneInfo("Asia/Tokyo"))
        age = (datetime.now(ZoneInfo("Asia/Tokyo")) - captured).total_seconds()
        return -30 <= age <= max_age_seconds
    except (TypeError, ValueError):
        return False


@app.get("/api/odds/apify-auto-preview/history")
def list_apify_audit_history(limit: int = Query(default=50, ge=1, le=100)):
    """List isolated Apify verification records; never starts an Actor run."""
    if not getattr(provider, "_db_available", False):
        return {"available": False, "items": [], "count": 0, "error": "database_unavailable"}
    try:
        with provider._db_connect() as db:
            rows = db.execute(
                """SELECT race_date, venue_code, race_no, status, payload_json, executed_at
                   FROM apify_ai_audit_runs
                   ORDER BY race_date DESC, executed_at DESC, CAST(venue_code AS INTEGER), race_no
                   LIMIT ?""", (limit,)
            ).fetchall()
        items = []
        for row in rows:
            try:
                payload = json.loads(row[4] or "{}")
            except (TypeError, ValueError):
                payload = {}
            summary = payload.get("summary") if isinstance(payload, dict) else {}
            items.append({
                "date": str(row[0]), "venue": int(row[1]), "race_no": int(row[2]),
                "status": str(row[3]), "executed_at": str(row[5]),
                "priced_ticket_count": int(payload.get("priced_ticket_count") or 0),
                "ai_ticket_count": int(payload.get("ai_ticket_count") or 0),
                "matched_count": int(payload.get("matched_count") or 0),
                "prediction_found": bool(payload.get("prediction_found")),
                "min_odds": (summary or {}).get("min_odds"),
                "max_odds": (summary or {}).get("max_odds"),
                "average_odds": (summary or {}).get("average_odds"),
            })
        return {"available": True, "items": items, "count": len(items)}
    except Exception as exc:
        logger.exception("APIFY_AUDIT_HISTORY_LIST_FAILED")
        raise HTTPException(status_code=503, detail="Apify検証履歴を読み取れませんでした。") from exc


@app.get("/api/odds/apify-auto-preview/history/{race_date}/{venue}/{race_no}")
def get_apify_audit_history_record(race_date: str, venue: int, race_no: int):
    """Read one previously saved verification payload without contacting Apify."""
    normalized_date = re.sub(r"[^0-9]", "", str(race_date or ""))
    if len(normalized_date) != 8 or venue not in range(1, 25) or race_no not in range(1, 13):
        raise HTTPException(status_code=422, detail="日付・開催場・レース番号が正しくありません。")
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="検証DBを利用できません。")
    try:
        with provider._db_connect() as db:
            row = db.execute(
                """SELECT status, payload_json, executed_at FROM apify_ai_audit_runs
                   WHERE REPLACE(REPLACE(race_date, '-', ''), '/', '')=?
                     AND CAST(venue_code AS INTEGER)=? AND race_no=?""",
                (normalized_date, venue, race_no),
            ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="このレースの保存済み検証記録はありません。")
        payload = json.loads(row[1] or "{}")
        if not isinstance(payload, dict) or not isinstance(payload.get("odds"), dict):
            raise HTTPException(status_code=422, detail="保存済みオッズデータが不完全です。")
        return {**payload, "cached": True, "saved_record": True, "executed_at": row[2], "status": row[0]}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("APIFY_AUDIT_HISTORY_READ_FAILED date=%s venue=%s race=%s", race_date, venue, race_no)
        raise HTTPException(status_code=503, detail="保存済み検証記録を読み取れませんでした。") from exc


@app.post("/api/odds/apify-auto-preview")
async def auto_preview_apify_odds(request: Request):
    """Server-side, deduplicated preview for both Apify panels; never writes live odds."""
    try:
        body = await request.json()
        race_date = str(body.get("date") or "").replace("-", "")
        venue = int(body.get("venue"))
        race_no = int(body.get("race_no"))
        datetime.strptime(race_date, "%Y%m%d")
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=400, detail="日付・競艇場・レース番号を指定してください。")
    today = datetime.now(ZoneInfo("Asia/Tokyo")).date()
    target_date = datetime.strptime(race_date, "%Y%m%d").date()
    if venue not in range(1, 25) or race_no not in range(1, 13):
        raise HTTPException(status_code=422, detail="競艇場またはレース番号が正しくありません。")
    if target_date > today or (today - target_date).days > 31:
        raise HTTPException(status_code=422, detail="自動検証は本日から過去31日以内の日付を指定してください。")
    if not os.getenv("APIFY_API_TOKEN", "").strip():
        raise HTTPException(status_code=503, detail="RenderのAPIFY_API_TOKENが未設定です。")

    key = (race_date, venue, race_no)
    if getattr(provider, "_db_available", False):
        try:
            with provider._db_connect() as db:
                db.row_factory = sqlite3.Row
                row = db.execute(
                    "SELECT status, payload_json, executed_at FROM apify_ai_audit_runs WHERE race_date=? AND venue_code=? AND race_no=?",
                    (race_date, f"{venue:02d}", race_no),
                ).fetchone()
            if row and row["status"] in ("completed", "incomplete"):
                cache_max_age = 86400 if row["status"] == "completed" else 180
                if _apify_audit_cache_is_fresh(row["executed_at"], max_age_seconds=cache_max_age):
                    cached = json.loads(row["payload_json"])
                    if isinstance(cached, dict) and isinstance(cached.get("odds"), dict):
                        logger.info("APIFY_AUTO_PREVIEW_CACHE_HIT date=%s venue=%s race=%s", race_date, venue, race_no)
                        return {**cached, "cached": True, "executed_at": row["executed_at"], "fetched_at": row["executed_at"]}
        except Exception:
            logger.exception("APIFY_AUTO_PREVIEW_CACHE_READ_FAILED")

    lock = _APIFY_AUTO_PREVIEW_LOCKS.setdefault(key, asyncio.Lock())
    async with lock:
        if getattr(provider, "_db_available", False):
            try:
                with provider._db_connect() as db:
                    db.row_factory = sqlite3.Row
                    row = db.execute(
                        "SELECT status, payload_json, executed_at FROM apify_ai_audit_runs WHERE race_date=? AND venue_code=? AND race_no=?",
                        (race_date, f"{venue:02d}", race_no),
                    ).fetchone()
                if row and row["status"] in ("completed", "incomplete"):
                    cache_max_age = 86400 if row["status"] == "completed" else 180
                    if _apify_audit_cache_is_fresh(row["executed_at"], max_age_seconds=cache_max_age):
                        cached = json.loads(row["payload_json"])
                        if isinstance(cached, dict) and isinstance(cached.get("odds"), dict):
                            logger.info("APIFY_AUTO_PREVIEW_CACHE_HIT date=%s venue=%s race=%s", race_date, venue, race_no)
                            return {**cached, "cached": True, "executed_at": row["executed_at"]}
            except Exception:
                logger.exception("APIFY_AUTO_PREVIEW_CACHE_RECHECK_FAILED")

        day_key = today.strftime("%Y%m%d")
        used = _APIFY_AUTO_PREVIEW_DAILY_COUNT.get(day_key, 0)
        if used >= 24:
            raise HTTPException(status_code=429, detail="本日の自動Apify取得上限（24レース）に達しました。")
        _APIFY_AUTO_PREVIEW_DAILY_COUNT[day_key] = used + 1
        try:
            result = await _execute_scheduled_apify_ai_audit(race_date, venue, race_no)
            state = "completed" if result.get("priced_ticket_count") == 120 else "incomplete"
            _save_apify_audit_run(race_date, venue, race_no, state, result)
            logger.info("APIFY_AUTO_PREVIEW_FINISHED date=%s venue=%s race=%s count=%s",
                        race_date, venue, race_no, result.get("priced_ticket_count"))
            return {**result, "cached": False, "executed_at": datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")}
        except HTTPException:
            _APIFY_AUTO_PREVIEW_DAILY_COUNT[day_key] = max(0, _APIFY_AUTO_PREVIEW_DAILY_COUNT.get(day_key, 1) - 1)
            raise
        except Exception as exc:
            _APIFY_AUTO_PREVIEW_DAILY_COUNT[day_key] = max(0, _APIFY_AUTO_PREVIEW_DAILY_COUNT.get(day_key, 1) - 1)
            logger.exception("APIFY_AUTO_PREVIEW_FAILED date=%s venue=%s race=%s", race_date, venue, race_no)
            raise HTTPException(status_code=502, detail=f"Apify自動取得に失敗しました: {type(exc).__name__}") from exc


@app.post("/api/odds/apify-audit")
async def audit_apify_odds(request: Request):
    """Fetch Apify's 120 trifecta odds and compare them with saved AI tickets without saving odds."""
    trigger_secret = os.getenv("APIFY_IMPORT_TRIGGER_TOKEN", "").strip()
    supplied_secret = request.headers.get("x-apify-import-token", "")
    if not trigger_secret or not secrets.compare_digest(supplied_secret, trigger_secret):
        raise HTTPException(status_code=403, detail="Apify照合用トークンが未設定、または一致しません。")
    api_token = os.getenv("APIFY_API_TOKEN", "").strip()
    if not api_token:
        raise HTTPException(status_code=503, detail="RenderにAPIFY_API_TOKENを設定してください。")
    try:
        body = await request.json()
        race_date = str(body.get("date") or datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")).replace("-", "")
        venue = int(body.get("venue"))
        race_no = int(body.get("race_no"))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=400, detail="date・venue・race_noを指定してください。")
    if not re.fullmatch(r"\d{8}", race_date) or venue not in range(1, 25) or race_no not in range(1, 13):
        raise HTTPException(status_code=422, detail="日付・競艇場・レース番号が正しくありません。")
    try:
        datetime.strptime(race_date, "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="日付が正しくありません。") from exc

    # Canonical Actor ID from https://apify.com/jpopendata/japan-boatrace.
    # Do not use an overridden legacy ID: it points to a non-existent/different actor.
    actor_id = "jpopendata~japan-boatrace"
    # Keep this payload identical to the Actor documented single-race odds input.
    actor_input = {
        "mode": "odds",
        "date": f"{race_date[:4]}-{race_date[4:6]}-{race_date[6:]}",
        "stadium": f"{venue:02d}",
        "raceNo": race_no,
    }
    try:
        import httpx
        async with httpx.AsyncClient(timeout=240.0, follow_redirects=True) as client:
            async with _APIFY_ACTOR_RUN_LOCK:
                await _check_apify_free_budget(force=True)
                response = await client.post(
                    f"https://api.apify.com/v2/acts/{actor_id}/run-sync-get-dataset-items",
                    params={"maxTotalChargeUsd": "0.01"},
                    headers={"Authorization": f"Bearer {api_token}", "Accept": "application/json"},
                    json=actor_input,
                )
                response.raise_for_status()
            dataset = response.json()
    except Exception as exc:
        logger.warning("APIFY_ODDS_AUDIT_FAILED actor=%s date=%s venue=%s race=%s error=%s",
                       actor_id, race_date, venue, race_no, str(exc)[:300])
        raise HTTPException(status_code=502, detail=f"Apify照合データの取得に失敗しました: {type(exc).__name__}") from exc
    if not isinstance(dataset, list) or len(dataset) != 1:
        count = len(dataset) if isinstance(dataset, list) else "不正形式"
        raise HTTPException(status_code=502, detail=f"Apifyの返却件数が1件ではありません（{count}）。")
    odds = _normalize_apify_trifecta_odds(
        dataset[0], expected_date=race_date, expected_venue=venue, expected_race=race_no
    )

    try:
        audit = await asyncio.to_thread(provider.get_prediction_audit, 288, race_date)
    except Exception as exc:
        logger.exception("APIFY_ODDS_AUDIT_PREDICTION_READ_FAILED")
        raise HTTPException(status_code=503, detail="保存済みAI予想を読み取れませんでした。") from exc
    prediction = next((
        item for item in (audit.get("items") or [])
        if str(item.get("venue_code") or "").zfill(2) == f"{venue:02d}"
        and int(item.get("race_no") or 0) == race_no
    ), None)
    if not prediction:
        result = {
            "accepted": True, "saved": False, "preview_only": True,
            "date": race_date, "venue": venue, "race_no": race_no,
            "source": "Apify Japan Boat Racing Data",
            "priced_ticket_count": len(odds), "expected_odds_count": 120,
            "prediction_found": False, "ai_ticket_count": 0, "matched_count": 0,
            "missing_count": 0, "rows": [],
            "summary": {"min_odds": None, "max_odds": None, "average_odds": None},
            "note": "120点の取得を確認しました。このレースの保存済みAI予想はありません。オッズは保存していません。",
            "odds": odds,
        }
        try:
            _save_apify_audit_run(race_date, venue, race_no, "completed", result)
        except Exception as exc:
            logger.warning("APIFY_MANUAL_AUDIT_SAVE_FAILED date=%s venue=%s race=%s error=%s", race_date, venue, race_no, type(exc).__name__)
        return result

    raw_tickets = prediction.get("predicted_tickets") or []
    tickets = []
    for raw_ticket in raw_tickets:
        value = raw_ticket.get("ticket") if isinstance(raw_ticket, dict) else raw_ticket
        ticket = str(value or "").replace("－", "-").replace("−", "-").replace(" ", "")
        if re.fullmatch(r"[1-6]-[1-6]-[1-6]", ticket) and len(set(ticket.split("-"))) == 3 and ticket not in tickets:
            tickets.append(ticket)
    rows = [
        {"ticket": ticket, "odds": odds.get(ticket), "available": ticket in odds}
        for ticket in tickets
    ]
    available = [row["odds"] for row in rows if row["available"]]
    actual_order = prediction.get("actual_order")
    winning_ticket = "-".join(str(int(x)) for x in actual_order[:3]) if isinstance(actual_order, list) and len(actual_order) >= 3 else None
    result = {
        "accepted": True, "saved": False, "preview_only": True,
        "date": race_date, "venue": venue, "race_no": race_no,
        "source": "Apify Japan Boat Racing Data",
        "priced_ticket_count": len(odds), "expected_odds_count": 120,
        "prediction_found": True, "ai_ticket_count": len(tickets),
        "matched_count": len(available), "missing_count": len(tickets) - len(available),
        "rows": rows,
        "summary": {
            "min_odds": min(available) if available else None,
            "max_odds": max(available) if available else None,
            "average_odds": round(sum(available) / len(available), 2) if available else None,
        },
        "winning_ticket": winning_ticket,
        "winning_ticket_odds": odds.get(winning_ticket) if winning_ticket else None,
        "note": "Apifyの120点と保存済みAI買い目を照合しました。結果・ライブオッズ・資金配分・通常オッズDBへの保存は行っていません。",
        "odds": odds,
    }
    try:
        _save_apify_audit_run(race_date, venue, race_no, "completed", result)
    except Exception as exc:
        logger.warning("APIFY_MANUAL_AUDIT_SAVE_FAILED date=%s venue=%s race=%s error=%s", race_date, venue, race_no, type(exc).__name__)
    return result


@app.post("/api/odds/apify-import")
async def import_apify_odds(request: Request):
    """Run the configured Apify Actor, verify all 120 trifecta odds, then import today's snapshot."""
    trigger_secret = os.getenv("APIFY_IMPORT_TRIGGER_TOKEN", "").strip()
    supplied_secret = request.headers.get("x-apify-import-token", "")
    if not trigger_secret or not secrets.compare_digest(supplied_secret, trigger_secret):
        raise HTTPException(status_code=403, detail="Apify取込用トークンが未設定、または一致しません。")
    api_token = os.getenv("APIFY_API_TOKEN", "").strip()
    if not api_token:
        raise HTTPException(status_code=503, detail="RenderにAPIFY_API_TOKENを設定してください。")
    try:
        body = await request.json()
        race_date = str(body.get("date") or datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")).replace("-", "")
        venue = int(body.get("venue"))
        race_no = int(body.get("race_no"))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=400, detail="date・venue・race_noを指定してください。")
    if not re.fullmatch(r"\d{8}", race_date) or venue not in range(1, 25) or race_no not in range(1, 13):
        raise HTTPException(status_code=422, detail="日付・競艇場・レース番号が正しくありません。")
    try:
        datetime.strptime(race_date, "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="日付が正しくありません。") from exc

    actor_id = os.getenv("APIFY_ACTOR_ID", "jpopendata~japan-boat-race").strip()
    actor_input = {
        "mode": "odds",
        "date": f"{race_date[:4]}-{race_date[4:6]}-{race_date[6:]}",
        "stadium": f"{venue:02d}",
        "raceNo": race_no,
        "maxItems": 1,
        "maxApiRequests": 5,
    }
    try:
        import httpx
        async with httpx.AsyncClient(timeout=240.0, follow_redirects=True) as client:
            response = await client.post(
                f"https://api.apify.com/v2/acts/{actor_id}/run-sync-get-dataset-items",
                params={"maxTotalChargeUsd": "0.01"},
                headers={"Authorization": f"Bearer {api_token}", "Accept": "application/json"},
                json=actor_input,
            )
            response.raise_for_status()
            dataset = response.json()
    except Exception as exc:
        logger.warning("APIFY_ODDS_FETCH_FAILED actor=%s date=%s venue=%s race=%s error=%s",
                       actor_id, race_date, venue, race_no, str(exc)[:300])
        raise HTTPException(status_code=502, detail=f"Apify取得に失敗しました: {type(exc).__name__}") from exc
    if not isinstance(dataset, list) or len(dataset) != 1:
        raise HTTPException(status_code=502, detail=f"Apifyの返却件数が1件ではありません（{len(dataset) if isinstance(dataset, list) else '不正形式'}）。")
    odds = _normalize_apify_trifecta_odds(
        dataset[0], expected_date=race_date, expected_venue=venue, expected_race=race_no
    )
    now_dt = datetime.now(ZoneInfo("Asia/Tokyo"))
    today = now_dt.strftime("%Y%m%d")
    if race_date != today:
        return {
            "accepted": True, "preview_only": True, "saved": False,
            "reason": "historical_odds_not_used_as_live_snapshot",
            "date": race_date, "venue": venue, "race_no": race_no,
            "source": "Apify Japan Boat Racing Data",
            "priced_ticket_count": len(odds),
            "odds": odds,
            "saved_prediction_comparison": _compare_apify_odds_with_saved_prediction(race_date, venue, race_no, odds),
            "sample": [{"combination": key, "odds": value} for key, value in list(odds.items())[:5]],
            "note": "過去日の120点を検証しました。過去オッズを現在のライブオッズとして保存することは避けています。",
        }

    import_body = {
        "venue": venue, "race_no": race_no, "date": race_date,
        "odds": odds, "scratched_boats": [],
        "source": "Apify Japan Boat Racing Data",
        "captured_at": now_dt.isoformat(timespec="seconds"),
        "odds_phase": "live",
    }
    raw = json.dumps(import_body, ensure_ascii=False).encode("utf-8")
    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}
    delegated_request = Request({
        "type": "http", "http_version": "1.1", "method": "POST",
        "scheme": "http", "path": "/api/odds/safari-import",
        "raw_path": b"/api/odds/safari-import", "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "server": ("localhost", 80), "client": ("localhost", 1),
    }, receive)
    tasks = BackgroundTasks()
    result = await import_safari_odds(delegated_request, tasks)
    await tasks()
    comparison = _compare_apify_odds_with_saved_prediction(race_date, venue, race_no, odds)
    return {**result, "source": "Apify Japan Boat Racing Data", "apify_items": 1,
            "saved_prediction_comparison": comparison}


@app.post("/api/odds/safari-import")
async def import_safari_odds(request: Request, background_tasks: BackgroundTasks):
    """Accept odds explicitly extracted by the user from an official Safari page."""
    raw_body = await request.body()
    if len(raw_body) > 40000:
        raise HTTPException(status_code=413, detail="オッズデータが大きすぎます。")
    try:
        payload = json.loads(raw_body.decode("utf-8"))
        venue = int(payload.get("venue"))
        race_no = int(payload.get("race_no"))
        race_date = str(payload.get("date", ""))
        raw_odds = payload.get("odds")
        raw_scratched = payload.get("scratched_boats", [])
        requested_source = str(payload.get("source") or "BOAT RACE公式画面（Safari連携）")
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError, AttributeError) as exc:
        raise HTTPException(status_code=400, detail="Safari連携データの形式が正しくありません。") from exc
    today = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
    if venue not in range(1, 25) or race_no not in range(1, 13):
        raise HTTPException(status_code=422, detail="競艇場またはレース番号が正しくありません。")
    if not re.fullmatch(r"\d{8}", race_date):
        raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。")
    try:
        datetime.strptime(race_date, "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="指定された日付が正しくありません。") from exc
    if race_date > today:
        raise HTTPException(status_code=409, detail="未来日のオッズは取り込めません。")
    if not isinstance(raw_odds, dict) or not raw_odds or len(raw_odds) > 120:
        raise HTTPException(status_code=422, detail="3連単オッズが見つかりません。")
    if (not isinstance(raw_scratched, list) or len(raw_scratched) > 5
            or any(type(value) is not int or value not in range(1, 7) for value in raw_scratched)
            or len(set(raw_scratched)) != len(raw_scratched)):
        raise HTTPException(status_code=422, detail="欠場艇情報が正しくありません。")
    scratched_boats = sorted(raw_scratched)
    scratched_set = set(scratched_boats)
    expected_tickets = {
        f"{first}-{second}-{third}"
        for first in range(1, 7) for second in range(1, 7) if second != first
        for third in range(1, 7) if third not in (first, second)
        if not ({first, second, third} & scratched_set)
    }
    clean_odds = {}
    for ticket, value in raw_odds.items():
        if not isinstance(ticket, str) or not re.fullmatch(r"[1-6]-[1-6]-[1-6]", ticket):
            continue
        if len(set(ticket.split("-"))) != 3:
            continue
        try:
            odd = float(value)
        except (TypeError, ValueError):
            continue
        if 1.0 <= odd < float("inf"):
            clean_odds[ticket] = odd
    if not clean_odds:
        raise HTTPException(status_code=422, detail="有効な数値オッズがありません。")
    if set(clean_odds) != expected_tickets:
        raise HTTPException(
            status_code=422,
            detail=f"欠場艇を除く有効買い目とオッズの組合せが一致しません。受信：{len(clean_odds)}点／必要：{len(expected_tickets)}点。誤った組合せを防ぐため保存を中止しました。",
        )
    allowed_sources = {
        "BOATERS Safari連携",
        "BOAT RACE公式画面（Safari連携）",
        "Apify Japan Boat Racing Data",
    }
    if requested_source not in allowed_sources:
        raise HTTPException(status_code=422, detail="未対応のオッズ取得元です。")
    now_dt = datetime.now(ZoneInfo("Asia/Tokyo"))
    now = now_dt.isoformat(timespec="seconds")
    captured_raw = payload.get("captured_at")
    if not isinstance(captured_raw, str) or not captured_raw.strip():
        raise HTTPException(status_code=422, detail="取得時刻がありません。新しいSafariお気に入り「オッズ取込」を使ってください。")
    try:
        captured_dt = datetime.fromisoformat(captured_raw.replace("Z", "+00:00"))
        if captured_dt.tzinfo is None:
            captured_dt = captured_dt.replace(tzinfo=ZoneInfo("Asia/Tokyo"))
        captured_dt = captured_dt.astimezone(ZoneInfo("Asia/Tokyo"))
        age = (now_dt - captured_dt).total_seconds()
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="取得時刻の形式が正しくありません。")
    if age < -30 or age > 90:
        raise HTTPException(status_code=409, detail="取得したオッズが古すぎます。BOATERS画面を更新して再取得してください。")
    captured_at = captured_dt.isoformat(timespec="seconds")
    # Deadline metadata and the previous DB snapshot are independent reads.
    # Fetch them concurrently to avoid serial network + database wait time.
    capture_target_minutes = None
    seconds_before_deadline = None
    scheduled_deadline = None
    key = (race_date, venue, race_no)
    previous_snapshot = safari_odds_cache.get(key)
    try:
        schedule_key = (race_date, venue)
        cached_schedule = _safari_venue_races_cache.get(schedule_key)
        venue_races = (
            cached_schedule["data"]
            if cached_schedule and cached_schedule.get("expires_at", 0) > time.time()
            else None
        )
        if cached_schedule and cached_schedule.get("expires_at", 0) <= time.time():
            _safari_venue_races_cache.pop(schedule_key, None)
        db_snapshot_result = await asyncio.to_thread(
            provider.get_odds_snapshot, race_date, venue, race_no
        ) if previous_snapshot is None else None
        if previous_snapshot is None and not isinstance(db_snapshot_result, BaseException):
            previous_snapshot = db_snapshot_result or {}
        if venue_races is not None:
            matching_race = next(
                (item for item in (venue_races.get("races") or [])
                 if int(item.get("race_no") or 0) == race_no),
                None,
            )
            if matching_race:
                deadline_dt = _parse_race_deadline(matching_race.get("closed_at"), captured_dt.date())
                if deadline_dt:
                    seconds_before_deadline = int(round((deadline_dt - captured_dt).total_seconds()))
                    scheduled_deadline = deadline_dt.isoformat(timespec="seconds")
                    if 8 * 60 <= seconds_before_deadline <= 12 * 60:
                        capture_target_minutes = 10
                    elif 3 * 60 <= seconds_before_deadline <= 7 * 60:
                        capture_target_minutes = 5
    except Exception as exc:
        logger.warning("SAFARI_ODDS_DEADLINE_LOOKUP_FAILED venue=%s race=%s date=%s error=%s",
                       venue, race_no, race_date, str(exc)[:180])
        if previous_snapshot is None:
            previous_snapshot = {}

    odds_phase = "closing" if payload.get("odds_phase") == "closing" else "live"
    odds_updated_raw = payload.get("odds_updated_at")
    odds_updated_at = None
    if isinstance(odds_updated_raw, str) and odds_updated_raw.strip():
        try:
            odds_updated_dt = datetime.fromisoformat(odds_updated_raw.replace("Z", "+00:00"))
            if odds_updated_dt.tzinfo is None:
                odds_updated_dt = odds_updated_dt.replace(tzinfo=ZoneInfo("Asia/Tokyo"))
            odds_updated_dt = odds_updated_dt.astimezone(ZoneInfo("Asia/Tokyo"))
            if odds_updated_dt.strftime("%Y%m%d") == race_date and -86400 <= (now_dt - odds_updated_dt).total_seconds() <= 86400:
                odds_updated_at = odds_updated_dt.isoformat(timespec="seconds")
        except (TypeError, ValueError):
            pass
    previous_snapshot = previous_snapshot or {}
    previous_phase = previous_snapshot.get("odds_phase") or "live"
    previous_live_odds = previous_snapshot.get("live_odds") or (
        previous_snapshot.get("odds", {}) if previous_phase != "closing" else {}
    )
    previous_closing_odds = previous_snapshot.get("closing_odds") or (
        previous_snapshot.get("odds", {}) if previous_phase == "closing" else {}
    )
    previous_live_fetched_at = previous_snapshot.get("live_fetched_at") or (
        previous_snapshot.get("fetched_at") if previous_live_odds else None
    )
    previous_closing_fetched_at = previous_snapshot.get("closing_fetched_at") or (
        previous_snapshot.get("fetched_at") if previous_closing_odds else None
    )
    previous_live_scratched = previous_snapshot.get("live_scratched_boats", previous_snapshot.get("scratched_boats", []) if previous_live_odds else [])
    previous_closing_scratched = previous_snapshot.get("closing_scratched_boats", previous_snapshot.get("scratched_boats", []) if previous_closing_odds else [])
    if odds_phase == "closing":
        closing_odds, closing_scratched_boats, closing_fetched_at = clean_odds, scratched_boats, captured_at
        live_odds, live_scratched_boats, live_fetched_at = previous_live_odds, previous_live_scratched, previous_live_fetched_at
    else:
        live_odds, live_scratched_boats, live_fetched_at = clean_odds, scratched_boats, captured_at
        closing_odds, closing_scratched_boats, closing_fetched_at = previous_closing_odds, previous_closing_scratched, previous_closing_fetched_at
    closing_expected = 120 - sum(1 for a in range(1,7) for b in range(1,7) if b != a for c in range(1,7) if c not in (a,b) and ({a,b,c} & set(closing_scratched_boats)))
    has_closing_snapshot = bool(closing_odds) and len(closing_odds) == closing_expected and bool(closing_fetched_at)
    effective_odds = closing_odds if has_closing_snapshot else live_odds
    effective_scratched_boats = closing_scratched_boats if has_closing_snapshot else live_scratched_boats
    effective_phase = "closing" if has_closing_snapshot else "live"
    effective_fetched_at = closing_fetched_at if has_closing_snapshot else live_fetched_at
    # BOATERS pages do not always expose a provider-side update clock. In that
    # case record the exact time the complete page was captured, and label it
    # as a capture time in the API/UI rather than pretending it is provider time.
    effective_race_odds_at = closing_fetched_at if has_closing_snapshot else (odds_updated_at or captured_at)
    race_odds_time_kind = "closing" if has_closing_snapshot else ("provider" if odds_updated_at else "captured")
    snapshot_record = {
        "venue": f"{venue:02d}", "race_no": race_no, "date": race_date,
        "fetched_at": effective_fetched_at, "race_odds_at": effective_race_odds_at,
        # effective phase is the UI market; capture_phase is the newly received market.
        "odds_phase": effective_phase, "capture_phase": odds_phase, "source": requested_source,
        "race_odds_time_kind": race_odds_time_kind,
        "capture_target_minutes": capture_target_minutes,
        "seconds_before_deadline": seconds_before_deadline,
        "scheduled_deadline": scheduled_deadline,
        "capture_classification_source": "official_race_schedule" if capture_target_minutes else "outside_target_window_or_schedule_unavailable",
        "candidate_count": len(effective_odds), "official_total_count": 120,
        "priced_ticket_count": len(effective_odds), "missing_odds_count": 0,
        "scratched_boats": effective_scratched_boats,
        "live_scratched_boats": live_scratched_boats,
        "closing_scratched_boats": closing_scratched_boats,
        "odds": effective_odds,
        "live_odds": live_odds, "live_fetched_at": live_fetched_at,
        "closing_odds": closing_odds, "closing_fetched_at": closing_fetched_at,
        "warning": "締切時オッズを別保存しています。締切後の値は投票用の最新オッズではありません。" if has_closing_snapshot else "BOATERSから取得した通常オッズです。投票直前に公式画面を再確認してください。",
    }
    safari_odds_cache[key] = {**snapshot_record, "expires_at": time.time() + 90}
    # Initial Safari import seeds the snapshot; it is not a background refresh success.
    watch_key = (race_date, venue, race_no)
    # A complete 120-point Safari import automatically registers a server-side
    # watch for all six possible heads. Safari can then be closed; the worker
    # refreshes only from independent public feeds and records their freshness.
    watch = odds_watchlist.get(watch_key)
    watch_to_save = None
    if race_date == today:
        watch = {
            "heads": [1, 2, 3, 4, 5, 6],
            "created_at": time.time(),
            "last_success": None,
            "last_error": None,
        }
        odds_watchlist[watch_key] = watch
        watch_to_save = watch
    elif watch and race_date == today:
        # Preserve only a genuine background refresh success timestamp.
        watch_to_save = watch
    # Determine whether this complete snapshot adds a new history point.
    previous_phase_odds = previous_closing_odds if odds_phase == "closing" else previous_live_odds
    previous_phase_scratched = previous_closing_scratched if odds_phase == "closing" else previous_live_scratched
    previous_target = int(previous_snapshot.get("capture_target_minutes") or 0)
    duplicate_snapshot = (
        bool(previous_phase_odds)
        and previous_phase_odds == clean_odds
        and sorted(previous_phase_scratched or []) == scratched_boats
        and (not capture_target_minutes or previous_target == capture_target_minutes)
    )
    # Persist before acknowledging success: a green Userscript badge now means
    # the complete odds snapshot is already committed to the database.
    safari_odds_persistence_status[key] = {
        "status": "saving", "received_at": now, "phase": effective_phase,
        "odds_count": len(clean_odds), "snapshot_saved": False,
        "history_saved": False, "watch_registered": False,
        "queued_at": now, "error": None,
    }
    await _persist_safari_odds_in_background(
        race_date, venue, race_no, snapshot_record, watch_to_save, not duplicate_snapshot,
    )
    persisted_status = dict(safari_odds_persistence_status.get(key) or {})
    if not persisted_status.get("snapshot_saved"):
        raise HTTPException(
            status_code=503,
            detail=persisted_status.get("error") or "120点のDB保存に失敗しました。再取得してください。",
        )
    return {"accepted": True, "persistence_queued": False,
            "venue": venue, "race_no": race_no, "date": race_date,
            "priced_ticket_count": len(clean_odds), "fetched_at": now,
            "duplicate_snapshot_skipped": duplicate_snapshot,
            "odds_phase": effective_phase, "odds_updated_at": effective_race_odds_at,
            "server_watch_registered": bool(persisted_status.get("watch_registered")),
            "server_watch_interval_seconds": None,
            "snapshot_persisted": True,
            "history_persisted": bool(persisted_status.get("history_saved")),
            "persistence": "saved_before_response",
            "persistence_status": persisted_status}

@app.get("/api/odds/safari-persistence-status/{venue}/{race_no}")
def safari_odds_persistence_status_endpoint(
    venue: int,
    race_no: int,
    race_date: str = Query(..., pattern=r"^\d{8}$"),
):
    """Report server receipt and DB persistence as separate states for the latest Safari import."""
    if venue not in range(1, 25) or race_no not in range(1, 13):
        raise HTTPException(status_code=422, detail="競艇場またはレース番号が正しくありません。")
    try:
        datetime.strptime(race_date, "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="日付が正しくありません。") from exc
    key = (race_date, venue, race_no)
    status = safari_odds_persistence_status.get(key)
    snapshot = provider.get_odds_snapshot(race_date, venue, race_no) if getattr(provider, "_db_available", False) else None
    # Verify history in the database itself. In-memory status can be missing or stale
    # when requests are served by different Render instances.
    history_count = None
    latest_history = None
    if getattr(provider, "_db_available", False):
        try:
            with provider._db_connect() as db:
                row = db.execute(
                    "SELECT COUNT(*) FROM race_odds_snapshot_history WHERE race_date=? AND venue_code=? AND race_no=?",
                    (race_date, f"{venue:02d}", race_no),
                ).fetchone()
                history_count = int(row[0] or 0) if row else 0
                # Keep the newest capture for diagnostics, but prefer an
                # official closing row as the authoritative closing market.
                # Later BOATERS/live captures must not mask saved official odds.
                latest = db.execute(
                    "SELECT captured_at, odds_phase, payload_json, source FROM race_odds_snapshot_history WHERE race_date=? AND venue_code=? AND race_no=? ORDER BY captured_at DESC, id DESC LIMIT 1",
                    (race_date, f"{venue:02d}", race_no),
                ).fetchone()
                official_closing = db.execute(
                    "SELECT captured_at, odds_phase, payload_json, source FROM race_odds_snapshot_history WHERE race_date=? AND venue_code=? AND race_no=? AND odds_phase='closing' AND LEFT(source, 14) = 'BOAT RACE公式サイト' ORDER BY captured_at DESC, id DESC LIMIT 1",
                    (race_date, f"{venue:02d}", race_no),
                ).fetchone()
                authoritative = official_closing or latest
                if authoritative:
                    try:
                        payload = json.loads(authoritative[2] or "{}")
                    except (TypeError, ValueError):
                        payload = {}
                    latest_history = {
                        "captured_at": authoritative[0], "phase": authoritative[1],
                        "source": authoritative[3] or payload.get("source") or "",
                        "odds_status": payload.get("odds_status"),
                    }
        except Exception as exc:
            logger.warning("SAFARI_ODDS_HISTORY_STATUS_LOOKUP_FAILED date=%s venue=%s race=%s error=%s",
                           race_date, venue, race_no, str(exc)[:180])
    if status:
        result = {"available": True, **status}
        if history_count is not None and history_count > 0:
            result["history_saved"] = True
            result["history_record_count"] = history_count
        # The database snapshot is authoritative for source and market phase.
        # A recent Safari receipt in process memory must not hide an official
        # closing snapshot committed by the official-odds endpoint.
        if snapshot:
            db_phase = snapshot.get("odds_phase") or "live"
            db_source = str((latest_history or {}).get("source") or snapshot.get("source") or "")
            db_odds = snapshot.get("closing_odds" if db_phase == "closing" else "live_odds") or snapshot.get("odds") or {}
            result.update({
                "phase": db_phase,
                "odds_count": len(db_odds) if isinstance(db_odds, dict) else 0,
                "snapshot_saved": True,
                "source": db_source,
                "official_only": db_source.startswith("BOAT RACE公式サイト"),
                "fetched_at": snapshot.get("fetched_at"),
                "closing_fetched_at": (snapshot.get("closing_fetched_at") or (latest_history or {}).get("captured_at")) if db_phase == "closing" else None,
                "odds_status": snapshot.get("odds_status"),
            })
            if db_phase == "closing" and history_count is not None:
                result["history_saved"] = history_count > 0
        # History is independently authoritative. It must still be exposed when
        # a snapshot read is unavailable on this request/instance.
        if latest_history:
            history_source = str(latest_history.get("source") or "")
            history_phase = str(latest_history.get("phase") or "live")
            result.update({
                "source": history_source,
                "official_only": history_source.startswith("BOAT RACE公式サイト"),
                "phase": history_phase,
                "closing_fetched_at": latest_history.get("captured_at") if history_phase == "closing" else result.get("closing_fetched_at"),
                "odds_status": latest_history.get("odds_status") or result.get("odds_status"),
                "history_saved": bool(history_count and history_count > 0),
                "history_record_count": history_count,
            })
        return result
    if snapshot:
        phase = snapshot.get("odds_phase") or "live"
        count = len(snapshot.get("closing_odds" if phase == "closing" else "live_odds") or snapshot.get("odds") or {})
        db_source = str((latest_history or {}).get("source") or snapshot.get("source") or "")
        phase = str((latest_history or {}).get("phase") or phase)
        return {
            "available": True, "status": "saved", "received_at": snapshot.get("fetched_at"),
            "phase": phase, "odds_count": count, "snapshot_saved": True,
            "history_saved": history_count > 0 if history_count is not None else None,
            "history_record_count": history_count,
            "source": db_source, "official_only": db_source.startswith("BOAT RACE公式サイト"),
            "fetched_at": snapshot.get("fetched_at"),
            "closing_fetched_at": (snapshot.get("closing_fetched_at") or (latest_history or {}).get("captured_at")) if phase == "closing" else None,
            "odds_status": snapshot.get("odds_status"),
            "watch_registered": False,
            "note": "DBのスナップショットと履歴テーブルを直接確認しました。",
        }
    if latest_history:
        history_source = str(latest_history.get("source") or "")
        history_phase = str(latest_history.get("phase") or "live")
        return {
            "available": True, "status": "saved",
            "received_at": latest_history.get("captured_at"),
            "phase": history_phase,
            "odds_count": 0,
            "snapshot_saved": bool(snapshot),
            "history_saved": bool(history_count and history_count > 0),
            "history_record_count": history_count,
            "source": history_source,
            "official_only": history_source.startswith("BOAT RACE公式サイト"),
            "fetched_at": snapshot.get("fetched_at") if snapshot else latest_history.get("captured_at"),
            "closing_fetched_at": latest_history.get("captured_at") if history_phase == "closing" else None,
            "odds_status": latest_history.get("odds_status"),
            "watch_registered": False,
            "note": "履歴DBを直接確認しました。スナップショット本体は別途確認が必要です。",
        }
    return {"available": False, "status": "not_received", "snapshot_saved": False,
            "history_saved": False, "watch_registered": False, "odds_count": 0}




@app.get("/api/odds/t10-t5/performance")
def odds_t10_t5_performance():
    """Read-only T-10/T-5 trifecta hit-rate and ROI from saved AI tickets, odds and confirmed results."""
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="履歴DBに接続できません。")
    try:
        with provider._db_connect() as db:
            predictions = db.execute("""
                SELECT race_date, venue_code, race_no, predicted_tickets_json
                FROM race_predictions
                WHERE race_date >= '20261231'
                ORDER BY race_date, venue_code, race_no
            """).fetchall()
            results = db.execute("""
                SELECT race_date, venue_code, race_no, result_json
                FROM race_results
                WHERE race_date >= '20261231'
            """).fetchall()
            histories = db.execute("""
                SELECT race_date, venue_code, race_no, captured_at, payload_json
                FROM race_odds_snapshot_history
                WHERE race_date >= '20261231'
                ORDER BY captured_at ASC, id ASC
            """).fetchall()

        def ticket_key(item):
            raw = item.get("ticket") if isinstance(item, dict) else item
            value = str(raw or "").replace("－", "-").replace("−", "-").replace(" ", "")
            return value if re.fullmatch(r"[1-6]-[1-6]-[1-6]", value) else None

        prediction_map = {}
        for row in predictions:
            try:
                raw = json.loads(row[3] or "[]")
            except (TypeError, ValueError):
                raw = []
            tickets = list(dict.fromkeys(x for x in (ticket_key(v) for v in raw) if x))
            if tickets:
                prediction_map[(str(row[0]), str(row[1]).zfill(2), int(row[2]))] = tickets

        result_map = {}
        for row in results:
            try:
                saved = json.loads(row[3] or "{}")
            except (TypeError, ValueError):
                continue
            payouts = saved.get("payouts") if isinstance(saved, dict) else {}
            entries = payouts.get("trifecta") if isinstance(payouts, dict) else []
            winning = None
            dividend = None
            for entry in entries if isinstance(entries, list) else []:
                if not isinstance(entry, dict):
                    continue
                combo = ticket_key(entry.get("combination") or entry.get("ticket") or entry.get("組番"))
                amount = entry.get("payout", entry.get("amount", entry.get("払戻金")))
                try:
                    amount = int(str(amount).replace(",", "").replace("円", ""))
                except (TypeError, ValueError):
                    amount = 0
                if combo and amount > 0:
                    winning, dividend = combo, amount
                    break
            if winning:
                result_map[(str(row[0]), str(row[1]).zfill(2), int(row[2]))] = {
                    "winning_ticket": winning, "payout_per_100": dividend
                }

        snapshots = {}
        for row in histories:
            try:
                payload = json.loads(row[4] or "{}")
                target = int(payload.get("capture_target_minutes"))
            except (TypeError, ValueError, AttributeError):
                continue
            if target not in (10, 5):
                continue
            odds = payload.get("odds") or payload.get("live_odds") or {}
            if not isinstance(odds, dict):
                continue
            clean = {}
            for raw_ticket, raw_odd in odds.items():
                key = ticket_key(raw_ticket)
                try:
                    odd = float(raw_odd)
                except (TypeError, ValueError):
                    continue
                if key and odd >= 1:
                    clean[key] = odd
            if clean:
                key = (str(row[0]), str(row[1]).zfill(2), int(row[2]), target)
                # The latest saved snapshot for each checkpoint is authoritative.
                snapshots[key] = {"captured_at": row[3], "odds": clean}

        stats = {10: {"races": 0, "hits": 0, "tickets": 0, "stake": 0, "payout": 0},
                 5: {"races": 0, "hits": 0, "tickets": 0, "stake": 0, "payout": 0}}
        excluded = {10: {"no_prediction": 0, "no_result": 0, "no_odds": 0},
                    5: {"no_prediction": 0, "no_result": 0, "no_odds": 0}}
        details = {10: [], 5: []}
        curves = {10: [], 5: [], "10_anti": [], "5_anti": []}
        cumulative = {10: 0, 5: 0, "10_anti": 0, "5_anti": 0}
        anti_stats = {10: {"races": 0, "bet_races": 0, "hits": 0, "tickets": 0, "stake": 0, "payout": 0, "skipped": 0},
                      5: {"races": 0, "bet_races": 0, "hits": 0, "tickets": 0, "stake": 0, "payout": 0, "skipped": 0}}
        for race_key, tickets in prediction_map.items():
            result = result_map.get(race_key)
            for target in (10, 5):
                snapshot = snapshots.get((*race_key, target))
                if not result:
                    excluded[target]["no_result"] += 1
                    continue
                if not snapshot or result["winning_ticket"] not in snapshot["odds"]:
                    excluded[target]["no_odds"] += 1
                    continue
                stats[target]["races"] += 1
                stats[target]["tickets"] += len(tickets)
                stake = len(tickets) * 100
                stats[target]["stake"] += stake
                hit = result["winning_ticket"] in tickets
                payout = result["payout_per_100"] if hit else 0
                if hit:
                    stats[target]["hits"] += 1
                    stats[target]["payout"] += payout

                # Conservative anti-torigami filter: iteratively retain only tickets
                # whose 100-yen payout at the checkpoint odds covers the total
                # stake of the retained ticket set. Recompute after each removal.
                anti_tickets = list(tickets)
                while anti_tickets:
                    anti_stake = len(anti_tickets) * 100
                    threshold = anti_stake / 100.0
                    next_tickets = [
                        ticket for ticket in anti_tickets
                        if snapshot["odds"].get(ticket, 0) >= threshold
                    ]
                    if len(next_tickets) == len(anti_tickets):
                        break
                    anti_tickets = next_tickets
                anti_stake = len(anti_tickets) * 100
                anti_hit = bool(anti_tickets) and result["winning_ticket"] in anti_tickets
                anti_payout = result["payout_per_100"] if anti_hit else 0
                anti_stats[target]["races"] += 1
                if anti_tickets:
                    anti_stats[target]["bet_races"] += 1
                    anti_stats[target]["tickets"] += len(anti_tickets)
                    anti_stats[target]["stake"] += anti_stake
                    if anti_hit:
                        anti_stats[target]["hits"] += 1
                        anti_stats[target]["payout"] += anti_payout
                else:
                    anti_stats[target]["skipped"] += 1
                cumulative[target] += payout - stake
                cumulative[f"{target}_anti"] += anti_payout - anti_stake
                curves[target].append({"net": cumulative[target]})
                curves[f"{target}_anti"].append({"net": cumulative[f"{target}_anti"]})
                if True:
                    details[target].append({
                        "date": race_key[0], "venue": race_key[1], "race_no": race_key[2],
                        "ticket_count": len(tickets), "winning_ticket": result["winning_ticket"],
                        "hit": hit, "stake": stake, "payout": payout,
                        "anti_ticket_count": len(anti_tickets), "anti_hit": anti_hit,
                        "anti_stake": anti_stake, "anti_payout": anti_payout,
                        "anti_skipped": not bool(anti_tickets),
                        "captured_at": snapshot["captured_at"],
                        "winner_odds_at_capture": snapshot["odds"][result["winning_ticket"]]
                    })

        def summarize_anti(target):
            s = anti_stats[target]
            return {
                "races": s["races"], "bet_races": s["bet_races"], "skipped": s["skipped"],
                "hits": s["hits"],
                "hit_rate": round(s["hits"] / s["bet_races"] * 100, 1) if s["bet_races"] else None,
                "tickets": s["tickets"], "stake": s["stake"], "payout": s["payout"],
                "net": s["payout"] - s["stake"],
                "roi": round(s["payout"] / s["stake"] * 100, 1) if s["stake"] else None
            }

        def summarize(target):
            s = stats[target]
            return {
                "races": s["races"], "hits": s["hits"],
                "hit_rate": round(s["hits"] / s["races"] * 100, 1) if s["races"] else None,
                "tickets": s["tickets"], "stake": s["stake"], "payout": s["payout"],
                "net": s["payout"] - s["stake"],
                "roi": round(s["payout"] / s["stake"] * 100, 1) if s["stake"] else None,
                "excluded": excluded[target], "details": details[target]
            }
        def build_breakdown(items, mode):
            bands = [("10未満",0,10),("10-30",10,30),("30-100",30,100),("100以上",100,float("inf"))]
            ticket_bands = [("1-10点",1,10),("11-20点",11,20),("21-30点",21,30),("31点以上",31,float("inf"))]
            result = {"odds": [], "ticket_count": []}
            for label, low, high in bands:
                chosen = [x for x in items if low <= float(x.get("winner_odds_at_capture") or 0) < high]
                stake_key = "anti_stake" if mode == "anti" else "stake"
                payout_key = "anti_payout" if mode == "anti" else "payout"
                hit_key = "anti_hit" if mode == "anti" else "hit"
                stake = sum(int(x.get(stake_key) or 0) for x in chosen)
                payout = sum(int(x.get(payout_key) or 0) for x in chosen)
                bet_races = sum(1 for x in chosen if int(x.get(stake_key) or 0) > 0)
                hits = sum(1 for x in chosen if int(x.get(stake_key) or 0) > 0 and bool(x.get(hit_key)))
                result["odds"].append({
                    "band": label, "races": len(chosen), "bet_races": bet_races,
                    "hits": hits,
                    "hit_rate": round(hits / bet_races * 100, 1) if bet_races else None,
                    "stake": stake, "payout": payout,
                    "roi": round(payout / stake * 100, 1) if stake else None,
                    "net": payout - stake,
                })
            for label, low, high in ticket_bands:
                field = "anti_ticket_count" if mode == "anti" else "ticket_count"
                chosen = [x for x in items if low <= int(x.get(field) or 0) < high]
                stake_key = "anti_stake" if mode == "anti" else "stake"
                payout_key = "anti_payout" if mode == "anti" else "payout"
                hit_key = "anti_hit" if mode == "anti" else "hit"
                stake = sum(int(x.get(stake_key) or 0) for x in chosen)
                payout = sum(int(x.get(payout_key) or 0) for x in chosen)
                bet_races = sum(1 for x in chosen if int(x.get(stake_key) or 0) > 0)
                hits = sum(1 for x in chosen if int(x.get(stake_key) or 0) > 0 and bool(x.get(hit_key)))
                result["ticket_count"].append({
                    "band": label, "races": len(chosen), "bet_races": bet_races,
                    "hits": hits,
                    "hit_rate": round(hits / bet_races * 100, 1) if bet_races else None,
                    "stake": stake, "payout": payout,
                    "roi": round(payout / stake * 100, 1) if stake else None,
                    "net": payout - stake,
                })
            return result
        return {
            "available": True, "period_from": "20261231",
            "basis": "通常成績：保存済みAI三連単買い目を各100円。トリガミ回避：各時点の保存オッズで、残存買い目数×100円以上の100円払戻が見込めるオッズの買い目だけを反復選別。確定払戻で事後検証。",
            "t10": summarize(10), "t5": summarize(5),
            "t10_anti_torigami": summarize_anti(10), "t5_anti_torigami": summarize_anti(5),
            "breakdowns": {"t10": {"normal": build_breakdown(details[10], "normal"), "anti": build_breakdown(details[10], "anti")}, "t5": {"normal": build_breakdown(details[5], "normal"), "anti": build_breakdown(details[5], "anti")}},
            "curves": {"t10": curves[10], "t5": curves[5], "t10_anti_torigami": curves["10_anti"], "t5_anti_torigami": curves["5_anti"]},
            "prediction_races": len(prediction_map), "confirmed_result_races": len(result_map)
        }
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("ODDS_T10_T5_PERFORMANCE_FAILED")
        raise HTTPException(status_code=500, detail=f"T-10/T-5成績集計に失敗: {type(exc).__name__}") from exc

@app.get("/api/odds/history/{venue}/{race_no}")
def odds_history_analysis(
    venue: str,
    race_no: int,
    race_date: str = Query(..., pattern=r"^\d{8}$"),
):
    """Return recorded odds snapshots and adjacent-snapshot movement; never infer missing odds."""
    try:
        venue_no = int(venue)
        datetime.strptime(race_date, "%Y%m%d")
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="日付または競艇場コードが正しくありません。") from exc
    if venue_no not in range(1, 25) or race_no not in range(1, 13):
        raise HTTPException(status_code=422, detail="競艇場またはレース番号が正しくありません。")
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="履歴DBに接続できません。")
    try:
        with provider._db_connect() as db:
            rows = db.execute("""
                SELECT captured_at, odds_phase, payload_json, source
                FROM race_odds_snapshot_history
                WHERE race_date=? AND venue_code=? AND race_no=?
                ORDER BY captured_at ASC, id ASC
            """, (race_date, f"{venue_no:02d}", race_no)).fetchall()
        snapshots = []
        phase_odds = {}
        previous = None
        for row in rows:
            payload = json.loads(row[2] or "{}")
            odds = payload.get("odds") or payload.get("live_odds") or {}
            clean = {}
            if isinstance(odds, dict):
                for ticket, value in odds.items():
                    try:
                        odd = float(value)
                    except (TypeError, ValueError):
                        continue
                    if re.fullmatch(r"[1-6]-[1-6]-[1-6]", str(ticket)) and odd >= 1:
                        clean[str(ticket)] = odd
            changes = []
            if previous is not None:
                for ticket in set(previous).intersection(clean):
                    before, after = previous[ticket], clean[ticket]
                    if before > 0 and after != before:
                        changes.append({
                            "ticket": ticket, "before": before, "after": after,
                            "change_pct": round((after / before - 1) * 100, 1),
                        })
            target_minutes = payload.get("capture_target_minutes")
            if target_minutes in (10, 5) and clean:
                phase_odds[int(target_minutes)] = {
                    "captured_at": row[0], "source": row[3], "odds": clean,
                }
            snapshots.append({
                "captured_at": row[0],
                "phase": row[1],
                "capture_target_minutes": target_minutes,
                "seconds_before_deadline": payload.get("seconds_before_deadline"),
                "source": row[3],
                "odds_count": len(clean),
                "changed_tickets": len(changes),
                "largest_rises": sorted(changes, key=lambda x: x["change_pct"], reverse=True)[:5],
                "largest_drops": sorted(changes, key=lambda x: x["change_pct"])[:5],
            })
            if clean:
                previous = clean
        t10 = phase_odds.get(10)
        t5 = phase_odds.get(5)
        t10_to_t5 = None
        if t10 and t5:
            movement = []
            for ticket in set(t10["odds"]).intersection(t5["odds"]):
                before, after = t10["odds"][ticket], t5["odds"][ticket]
                if before > 0:
                    movement.append({
                        "ticket": ticket, "t10_odds": before, "t5_odds": after,
                        "change_pct": round((after / before - 1) * 100, 1),
                    })
            t10_to_t5 = {
                "t10_captured_at": t10["captured_at"], "t5_captured_at": t5["captured_at"],
                "t10_source": t10["source"], "t5_source": t5["source"],
                "compared_ticket_count": len(movement),
                "largest_rises": sorted(movement, key=lambda x: x["change_pct"], reverse=True)[:5],
                "largest_drops": sorted(movement, key=lambda x: x["change_pct"])[:5],
            }
        return {
            "date": race_date, "venue": f"{venue_no:02d}", "race_no": race_no,
            "snapshot_count": len(snapshots), "snapshots": snapshots,
            "t10_to_t5": t10_to_t5,
            "torigami_snapshots": {
                "t10": ({
                    "captured_at": t10["captured_at"], "source": t10["source"],
                    "odds_count": len(t10["odds"]), "odds": t10["odds"]
                } if t10 else None),
                "t5": ({
                    "captured_at": t5["captured_at"], "source": t5["source"],
                    "odds_count": len(t5["odds"]), "odds": t5["odds"]
                } if t5 else None),
            },
            "note": "保存された実測スナップショット間の比較です。T-10分とT-5分の両方がある場合は同一買い目の変化率も比較します。欠損オッズ・未取得時刻は補完していません。",
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"オッズ推移の分析に失敗: {type(exc).__name__}") from exc


@app.get("/api/odds/source-comparison/{venue}/{race_no}")
def odds_source_comparison(
    venue: int,
    race_no: int,
    race_date: str = Query(..., pattern=r"^\d{8}$"),
):
    """Compare the latest complete persisted Apify and BOATERS 3T odds snapshots."""
    if venue not in range(1, 25) or race_no not in range(1, 13):
        raise HTTPException(status_code=422, detail="競艇場またはレース番号が正しくありません。")
    try:
        datetime.strptime(race_date, "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="日付が正しくありません。") from exc
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="履歴DBに接続できません。")
    try:
        with provider._db_connect() as db:
            rows = db.execute("""
                SELECT captured_at, source, payload_json
                FROM race_odds_snapshot_history
                WHERE race_date=? AND venue_code=? AND race_no=?
                ORDER BY captured_at ASC, id ASC
            """, (race_date, f"{venue:02d}", race_no)).fetchall()
            # The previous-night scheduled Apify audit historically lived only
            # in apify_ai_audit_runs (preview-only), not in odds snapshot history.
            audit_row = None
            try:
                audit_row = db.execute("""
                    SELECT payload_json, executed_at, status
                    FROM apify_ai_audit_runs
                    WHERE race_date=? AND venue_code=? AND race_no=?
                    ORDER BY executed_at DESC LIMIT 1
                """, (race_date, f"{venue:02d}", race_no)).fetchone()
            except Exception:
                logger.info("ODDS_COMPARE_APIFY_AUDIT_TABLE_UNAVAILABLE")
        grouped = {"Apify": [], "BOATERS": []}
        for captured_at, source, payload_json in rows:
            try:
                payload = json.loads(payload_json or "{}")
            except (TypeError, ValueError):
                continue
            source_text = " ".join(str(value or "") for value in (source, payload.get("source")))
            if "apify" in source_text.lower():
                source_key = "Apify"
            elif "boaters" in source_text.lower() or "safari" in source_text.lower():
                source_key = "BOATERS"
            else:
                continue
            odds = payload.get("odds") or payload.get("live_odds") or payload.get("closing_odds") or {}
            scratched = payload.get("scratched_boats") or payload.get("live_scratched_boats") or payload.get("closing_scratched_boats") or []
            expected = 120 - sum(
                1 for a in range(1, 7) for b in range(1, 7) if b != a
                for c in range(1, 7) if c not in (a, b) and ({a, b, c} & set(scratched))
            )
            if not isinstance(odds, dict):
                continue
            clean = {}
            for ticket, value in odds.items():
                if not re.fullmatch(r"[1-6]-[1-6]-[1-6]", str(ticket)):
                    continue
                try:
                    odd = float(value)
                except (TypeError, ValueError):
                    continue
                if len(set(str(ticket).split("-"))) == 3 and 1 <= odd < float("inf"):
                    clean[str(ticket)] = odd
            if len(clean) != expected:
                continue
            try:
                stamp = datetime.fromisoformat(str(captured_at).replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=ZoneInfo("Asia/Tokyo"))
                stamp = stamp.astimezone(ZoneInfo("Asia/Tokyo"))
            except (TypeError, ValueError):
                continue
            grouped[source_key].append({
                "captured_at": stamp.isoformat(timespec="seconds"),
                "odds_count": len(clean),
                "phase": str(payload.get("odds_phase") or "live"),
                "target_minutes": payload.get("capture_target_minutes"),
                "seconds_before_deadline": payload.get("seconds_before_deadline"),
                "odds": clean,
            })
        # Fall back to the exact prior-night Apify audit if it was not copied
        # into the normal history table. Never treat same-day audit data as night data.
        if audit_row:
            try:
                audit_payload = json.loads(audit_row[0] or "{}")
                audit_stamp = datetime.fromisoformat(str(audit_row[1]).replace("Z", "+00:00"))
                if audit_stamp.tzinfo is None:
                    audit_stamp = audit_stamp.replace(tzinfo=ZoneInfo("Asia/Tokyo"))
                audit_stamp = audit_stamp.astimezone(ZoneInfo("Asia/Tokyo"))
                race_day = datetime.strptime(race_date, "%Y%m%d").date()
                audit_odds = audit_payload.get("odds") if isinstance(audit_payload, dict) else None
                if (audit_stamp.date() < race_day and isinstance(audit_odds, dict)
                        and len(audit_odds) == 120
                        and not any(item["captured_at"] == audit_stamp.isoformat(timespec="seconds")
                                    for item in grouped["Apify"])):
                    clean_audit = {}
                    for ticket, value in audit_odds.items():
                        if not re.fullmatch(r"[1-6]-[1-6]-[1-6]", str(ticket)) or len(set(str(ticket).split("-"))) != 3:
                            continue
                        try:
                            odd = float(value)
                        except (TypeError, ValueError):
                            continue
                        if 1 <= odd < float("inf"):
                            clean_audit[str(ticket)] = odd
                    if len(clean_audit) == 120:
                        grouped["Apify"].append({
                            "captured_at": audit_stamp.isoformat(timespec="seconds"),
                            "odds_count": 120, "phase": "night_audit",
                            "target_minutes": None, "seconds_before_deadline": None,
                            "odds": clean_audit,
                        })
                        grouped["Apify"].sort(key=lambda item: item["captured_at"])
            except (TypeError, ValueError, KeyError):
                logger.warning("ODDS_COMPARE_APIFY_AUDIT_PARSE_FAILED date=%s venue=%s race=%s",
                               race_date, venue, race_no)
        result = {}
        for source_key, items in grouped.items():
            first = items[0] if items else None
            latest = items[-1] if items else None
            result[source_key] = {
                "capture_count": len(items),
                "first_complete": ({k:v for k,v in first.items() if k != "odds"} if first else None),
                "latest_complete": ({k:v for k,v in latest.items() if k != "odds"} if latest else None),
            }
        race_day_iso = datetime.strptime(race_date, "%Y%m%d").date().isoformat()
        # Keep the prior-night snapshot distinct from any same-day Apify refresh.
        apify_night_items = [item for item in grouped["Apify"] if item["captured_at"][:10] < race_day_iso]
        boaters_day_items = [item for item in grouped["BOATERS"] if item["captured_at"][:10] == race_day_iso]
        apify_latest = apify_night_items[-1] if apify_night_items else None
        boaters_latest = boaters_day_items[-1] if boaters_day_items else None
        t10_items = [item for source_items in grouped.values() for item in source_items
                     if item.get("target_minutes") == 10 and item["captured_at"][:10] == race_day_iso]
        t5_items = [item for source_items in grouped.values() for item in source_items
                    if item.get("target_minutes") == 5 and item["captured_at"][:10] == race_day_iso]
        comparison = None
        if apify_latest and boaters_latest:
            apify_odds, boaters_odds = apify_latest["odds"], boaters_latest["odds"]
            common = sorted(set(apify_odds) & set(boaters_odds))
            movements = [{
                "ticket": ticket,
                "apify_odds": apify_odds[ticket],
                "boaters_odds": boaters_odds[ticket],
                "change_pct": round((boaters_odds[ticket] / apify_odds[ticket] - 1) * 100, 1),
                "difference": round(boaters_odds[ticket] - apify_odds[ticket], 1),
            } for ticket in common if apify_odds[ticket] > 0]
            changed = [item for item in movements if item["difference"] != 0]
            comparison = {
                "available": True,
                "basis": "各取得元で最後にDB保存された完全なオッズ120点同士の比較",
                "apify_captured_at": apify_latest["captured_at"],
                "boaters_captured_at": boaters_latest["captured_at"],
                "apify_count": len(apify_odds),
                "boaters_count": len(boaters_odds),
                "matched_count": len(common),
                "missing_from_apify": sorted(set(boaters_odds) - set(apify_odds)),
                "missing_from_boaters": sorted(set(apify_odds) - set(boaters_odds)),
                "changed_count": len(changed),
                "largest_rises": sorted(changed, key=lambda x: x["change_pct"], reverse=True)[:10],
                "largest_drops": sorted(changed, key=lambda x: x["change_pct"])[:10],
            }
        else:
            comparison = {
                "available": False,
                "missing_source": "Apify" if not apify_latest else "BOATERS",
                "note": "比較にはApifyとBOATERSの両方の完全な120点履歴が必要です。受付済みでもDB履歴保存前の場合は、保存完了後に再実行してください。",
            }
        firsts = [
            (source_key, datetime.fromisoformat(value["first_complete"]["captured_at"]))
            for source_key, value in result.items() if value["first_complete"]
        ]
        firsts.sort(key=lambda item: item[1])
        winner = firsts[0][0] if firsts else None
        delta_seconds = round(abs((firsts[1][1] - firsts[0][1]).total_seconds()), 1) if len(firsts) == 2 else None
        return {
            "date": race_date, "venue": venue, "race_no": race_no,
            "sources": result, "first_complete_source": winner,
            "first_capture_gap_seconds": delta_seconds,
            "latest_odds_comparison": comparison,
            "checkpoints": {
                "previous_night_apify": {
                    "capture_count": len(apify_night_items),
                    "latest": ({k:v for k,v in apify_latest.items() if k != "odds"} if apify_latest else None),
                },
                "same_day_boaters": {
                    "capture_count": len(boaters_day_items),
                    "latest": ({k:v for k,v in boaters_latest.items() if k != "odds"} if boaters_latest else None),
                },
                "t10": [{"source": source, "captured_at": item["captured_at"], "odds_count": item["odds_count"]}
                        for source, items in grouped.items() for item in items
                        if item.get("target_minutes") == 10 and item["captured_at"][:10] == race_day_iso],
                "t5": [{"source": source, "captured_at": item["captured_at"], "odds_count": item["odds_count"]}
                       for source, items in grouped.items() for item in items
                       if item.get("target_minutes") == 5 and item["captured_at"][:10] == race_day_iso],
            },
            "comparison_basis": "前夜Apifyは対象日の00:00より前に保存された完全スナップショット、当日BOATERSは対象日内の最新完全スナップショット。T-10/T-5は保存済みのcapture_target_minutesで別集計。",
            "note": "前夜Apifyがない場合は当日Apifyで代用しません。T-10/T-5は実際に保存された完全スナップショットのみを表示します。受付のみでDB未保存のデータは比較しません。",
        }
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("ODDS_SOURCE_COMPARISON_FAILED date=%s venue=%s race=%s", race_date, venue, race_no)
        raise HTTPException(status_code=500, detail=f"取得元比較に失敗: {type(exc).__name__}") from exc


@app.get("/api/odds/history/coverage")
def odds_history_coverage(race_date: str = Query(..., pattern=r"^\d{8}$")):
    """Report immutable odds capture coverage for a date; no odds are inferred."""
    try:
        datetime.strptime(race_date, "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="日付が正しくありません。") from exc
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="履歴DBに接続できません。")
    try:
        with provider._db_connect() as db:
            rows = db.execute("""
                SELECT venue_code, race_no, captured_at, source, payload_json
                FROM race_odds_snapshot_history
                WHERE race_date=?
                ORDER BY venue_code, race_no, captured_at, id
            """, (race_date,)).fetchall()
        by_race = {}
        target_counts = {10: 0, 5: 0, "other": 0}
        source_counts = {}
        for item in rows:
            venue_code, race_no, captured_at, source, payload_json = item
            try:
                payload = json.loads(payload_json or "{}")
            except (TypeError, ValueError):
                payload = {}
            target = payload.get("capture_target_minutes")
            if str(target) in ("10", "5"):
                target = int(target)
                target_counts[target] += 1
            else:
                target = None
                target_counts["other"] += 1
            source_name = str(source or payload.get("source") or "unknown")
            source_counts[source_name] = source_counts.get(source_name, 0) + 1
            key = (str(venue_code), int(race_no))
            entry = by_race.setdefault(key, {
                "venue": str(venue_code), "race_no": int(race_no),
                "captures": 0, "first_at": captured_at, "last_at": captured_at,
                "t10_captures": 0, "t5_captures": 0, "other_captures": 0,
                "capture_details": []
            })
            entry["captures"] += 1
            entry["last_at"] = captured_at
            if target == 10:
                entry["t10_captures"] += 1
            elif target == 5:
                entry["t5_captures"] += 1
            else:
                entry["other_captures"] += 1
            if len(entry["capture_details"]) < 12:
                entry["capture_details"].append({
                    "captured_at": captured_at, "target_minutes": target,
                    "source": source_name,
                    "odds_count": len(payload.get("odds") or payload.get("live_odds") or {})
                })
        race_samples = list(by_race.values())[:30]
        return {
            "date": race_date,
            "capture_count": len(rows),
            "races_with_captures": len(by_race),
            "first_capture_at": rows[0][2] if rows else None,
            "last_capture_at": rows[-1][2] if rows else None,
            "target_capture_counts": {
                "t10": target_counts[10], "t5": target_counts[5],
                "unclassified": target_counts["other"]
            },
            "races_with_t10": sum(1 for value in by_race.values() if value["t10_captures"] > 0),
            "races_with_t5": sum(1 for value in by_race.values() if value["t5_captures"] > 0),
            "sources": source_counts,
            "samples": race_samples,
            "note": "T-10/T-5は保存payloadのcapture_target_minutesを基準に集計しています。過去のラベルなし履歴はunclassifiedに分類し、推測で補完しません。"
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"履歴集計に失敗: {type(exc).__name__}") from exc


@app.get("/api/odds/safari-import/{venue}/{race_no}")
def get_safari_imported_odds(
    venue: str,
    race_no: int,
    heads: list[int] = Query(default=[]),
    race_date: str | None = Query(default=None),
):
    """Read a fresh Safari-imported snapshot for the currently selected RIDE SIDE heads."""
    try:
        stadium_no = int(venue)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="競艇場コードが正しくありません。") from exc
    if stadium_no not in range(1, 25) or race_no not in range(1, 13):
        raise HTTPException(status_code=422, detail="競艇場またはレース番号が正しくありません。")
    if not heads or any(head not in range(1, 7) for head in heads) or len(set(heads)) != len(heads):
        raise HTTPException(status_code=422, detail="頭候補を1艇以上選んでください。")
    today = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
    selected_date = race_date or today
    if not re.fullmatch(r"\d{8}", selected_date):
        raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。")
    try:
        datetime.strptime(selected_date, "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="指定された日付が正しくありません。") from exc
    if selected_date > today:
        raise HTTPException(status_code=409, detail="未来日のオッズは取得できません。")
    historical = selected_date < today
    key = (selected_date, stadium_no, race_no)
    snapshot = safari_odds_cache.get(key)
    if snapshot and snapshot["expires_at"] <= time.time():
        safari_odds_cache.pop(key, None)
        snapshot = None
    persisted = provider.get_odds_snapshot(selected_date, stadium_no, race_no) if not snapshot else None
    selected_snapshot = snapshot or persisted or {}
    # Expose DB persistence separately from the in-memory Safari receipt.
    persistence_status = safari_odds_persistence_status.get(key)
    if persistence_status:
        persistence_status = dict(persistence_status)
    elif persisted:
        persisted_odds = persisted.get("closing_odds") or persisted.get("live_odds") or persisted.get("odds") or {}
        persistence_status = {
            "status": "saved", "snapshot_saved": True, "history_saved": None,
            "watch_registered": False, "odds_count": len(persisted_odds),
            "received_at": persisted.get("fetched_at") or persisted.get("persisted_at"),
            "phase": persisted.get("odds_phase") or "live",
            "note": "DBに保存済みのスナップショットを確認しました。",
        }
    elif snapshot:
        persistence_status = {
            "status": "received_in_memory", "snapshot_saved": False,
            "history_saved": False, "watch_registered": False,
            "odds_count": len(snapshot.get("odds") or snapshot.get("live_odds") or {}),
            "received_at": snapshot.get("fetched_at"),
            "phase": snapshot.get("odds_phase") or "live",
            "note": "サーバー受信済みですが、DB保存はまだ確認できていません。",
        }
    else:
        persistence_status = {
            "status": "not_received", "snapshot_saved": False,
            "history_saved": False, "watch_registered": False, "odds_count": 0,
        }
    closing_odds = selected_snapshot.get("closing_odds") or (
        selected_snapshot.get("odds", {}) if selected_snapshot.get("odds_phase") == "closing" else {}
    )
    live_odds = selected_snapshot.get("live_odds") or (
        selected_snapshot.get("odds", {}) if selected_snapshot.get("odds_phase") != "closing" else {}
    )
    closing_scratched = selected_snapshot.get("closing_scratched_boats", selected_snapshot.get("scratched_boats", []) if closing_odds else [])
    live_scratched = selected_snapshot.get("live_scratched_boats", selected_snapshot.get("scratched_boats", []) if live_odds else [])
    closing_expected = 120 - sum(1 for a in range(1,7) for b in range(1,7) if b != a for c in range(1,7) if c not in (a,b) and ({a,b,c} & set(closing_scratched)))
    live_expected = 120 - sum(1 for a in range(1,7) for b in range(1,7) if b != a for c in range(1,7) if c not in (a,b) and ({a,b,c} & set(live_scratched)))
    has_closing_snapshot = bool(closing_odds) and len(closing_odds) == closing_expected and bool(selected_snapshot.get("closing_fetched_at") or selected_snapshot.get("fetched_at"))
    odds_data = closing_odds if has_closing_snapshot else live_odds
    scratched_boats = closing_scratched if has_closing_snapshot else live_scratched
    expected_count = closing_expected if has_closing_snapshot else live_expected
    odds_phase = "closing" if has_closing_snapshot else "live"
    fetched_at = (
        selected_snapshot.get("closing_fetched_at") or selected_snapshot.get("fetched_at")
        if has_closing_snapshot else
        selected_snapshot.get("live_fetched_at") or selected_snapshot.get("fetched_at")
    )
    if not odds_data:
        return {"available": False, "source": "Safari連携", "odds": {},
                "live_fetched_at": selected_snapshot.get("live_fetched_at"),
                "closing_fetched_at": selected_snapshot.get("closing_fetched_at"),
                "persistence_status": persistence_status,
                "requested_date": selected_date, "server_date": today}
    # For live odds, freshness must use BOATERS' update timestamp, not local receipt time.
    source_timestamp = (
        selected_snapshot.get("closing_fetched_at") or selected_snapshot.get("fetched_at")
        if odds_phase == "closing" else (selected_snapshot.get("race_odds_at") or selected_snapshot.get("live_fetched_at") or selected_snapshot.get("fetched_at"))
    )
    try:
        source_dt = datetime.fromisoformat(str(source_timestamp)) if source_timestamp else None
        if source_dt and source_dt.tzinfo is None:
            source_dt = source_dt.replace(tzinfo=ZoneInfo("Asia/Tokyo"))
        source_age_raw = (datetime.now(ZoneInfo("Asia/Tokyo")) - source_dt).total_seconds() if source_dt else None
        age_seconds = max(0, int(source_age_raw)) if source_age_raw is not None else None
    except (TypeError, ValueError):
        source_age_raw = None
        age_seconds = None
    try:
        captured_dt = datetime.fromisoformat(str(fetched_at)) if fetched_at else None
        if captured_dt and captured_dt.tzinfo is None:
            captured_dt = captured_dt.replace(tzinfo=ZoneInfo("Asia/Tokyo"))
        captured_age_seconds = max(0, int((datetime.now(ZoneInfo("Asia/Tokyo")) - captured_dt).total_seconds())) if captured_dt else None
    except (TypeError, ValueError):
        captured_age_seconds = None
    source_fresh = source_age_raw is not None and -30 <= source_age_raw <= 180
    if len(odds_data) != expected_count or (not historical and odds_phase != "closing" and not source_fresh):
        return {"available": False, "stale": True, "age_seconds": age_seconds,
                "source_age_seconds": age_seconds, "captured_age_seconds": captured_age_seconds,
                "priced_ticket_count": 0, "official_total_count": len(odds_data),
                "source": "BOATERS Safari連携", "odds": {},
                "requested_date": selected_date, "server_date": today,
                "warning": "BOATERS配信元の更新時刻から180秒超、または更新時刻不明です。受信時刻が新しくても資金配分には使用できません。"}

    candidates = [ticket for ticket in candidate_tickets(heads) if not (set(map(int, ticket.split("-"))) & set(scratched_boats))]
    selected = {ticket: odds_data[ticket] for ticket in candidates if ticket in odds_data}
    # A user's saved head candidates may all be scratched. The full-market
    # Safari snapshot is still valid and must remain readable; do not turn a
    # successfully persisted snapshot into "unavailable" just because the
    # current head filter yields zero tickets.
    if not selected:
        selected = dict(odds_data)
    if not selected:
        return {"available": False, "source": "Safari連携", "odds": {}}
    return {
        "available": True,
        "live_fetched_at": selected_snapshot.get("live_fetched_at") or (selected_snapshot.get("fetched_at") if selected_snapshot.get("odds_phase") != "closing" else None),
        "closing_fetched_at": (selected_snapshot.get("closing_fetched_at") or selected_snapshot.get("fetched_at")) if has_closing_snapshot else None,
        "live_all_odds": live_odds,
        "closing_all_odds": closing_odds,
        "venue": f"{stadium_no:02d}",
        "race_no": race_no,
        "date": selected_date,
        "requested_date": selected_date,
        "server_date": today,
        "historical": historical,
        "fetched_at": fetched_at,
        "captured_at": fetched_at,
        "age_seconds": age_seconds,
        "source_age_seconds": age_seconds,
        "captured_age_seconds": captured_age_seconds,
        "freshness": "historical" if historical else ("closing" if odds_phase == "closing" else "fresh"),
        "race_odds_at": (selected_snapshot.get("closing_fetched_at") if odds_phase == "closing" else (selected_snapshot.get("race_odds_at") or selected_snapshot.get("live_fetched_at") or selected_snapshot.get("fetched_at"))),
        "race_odds_time_kind": selected_snapshot.get("race_odds_time_kind") or ("closing" if odds_phase == "closing" else ("provider" if selected_snapshot.get("race_odds_at") else "captured")),
        "odds_phase": odds_phase,
        "source": str((snapshot or persisted or {}).get("source") or "Safari連携（取得元未記録）"),
        "persistence_status": persistence_status,
        "candidate_count": len(candidates),
        "official_total_count": 120,
        "scratched_boats": scratched_boats,
        "priced_ticket_count": len(selected),
        "missing_odds_count": len(candidates) - len(selected),
        "odds": selected,
        "all_odds": odds_data,
        "warning": "前日以前の保存済みオッズです。過去データの分析専用です。" if historical else ("BOATERSの締切時オッズとして保存した確定時点のスナップショットです。投票用の最新オッズではありません。" if odds_phase == "closing" else "保存済みの通常オッズです。投票直前に公式画面で再確認してください。"),
    }


@app.post("/api/odds/background-watch")
async def start_background_odds_watch(request: Request):
    try:
        payload = await request.json()
        venue_no = int(payload.get("venue"))
        race_no = int(payload.get("race_no"))
        heads = [int(value) for value in payload.get("heads", [])]
        race_date = str(payload.get("date", ""))
    except (TypeError, ValueError, AttributeError):
        raise HTTPException(status_code=400, detail="監視設定の形式が正しくありません。")
    today = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
    if race_date != today or venue_no not in range(1, 25) or race_no not in range(1, 13):
        raise HTTPException(status_code=422, detail="当日の競艇場・レースを指定してください。")
    if not heads or len(set(heads)) != len(heads) or any(head not in range(1, 7) for head in heads):
        raise HTTPException(status_code=422, detail="頭候補を正しく指定してください。")
    key = (race_date, venue_no, race_no)
    old = odds_watchlist.get(key, {})
    odds_watchlist[key] = {"heads": heads, "created_at": old.get("created_at", time.time()),
                           "last_success": old.get("last_success"), "last_error": None}
    saved = provider.save_odds_watch(race_date, venue_no, race_no, odds_watchlist[key])
    if not saved:
        raise HTTPException(status_code=503, detail="監視設定をデータベースに保存できませんでした。DATABASE_URLとDB接続を確認してください。")
    return {"watching": True, "persisted": True, "venue": venue_no, "race_no": race_no, "interval_seconds": 300,
            "note": "監視設定をDBに保存しました。サーバー再起動後も復元します。サーバー稼働中のみ約5分ごとに公開オッズを確認します。"}


@app.get("/api/odds/background-watch/{venue}/{race_no}")
def get_background_odds_snapshot(venue: int, race_no: int):
    today = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
    key = (today, venue, race_no)
    memory_snapshot = background_odds_cache.get(key)
    saved_snapshot = provider.get_odds_snapshot(today, venue, race_no)
    snapshot = memory_snapshot or saved_snapshot
    if memory_snapshot and saved_snapshot:
        try:
            memory_time = datetime.fromisoformat(str(memory_snapshot.get("fetched_at") or ""))
            saved_time = datetime.fromisoformat(str(saved_snapshot.get("fetched_at") or ""))
            if saved_time > memory_time:
                snapshot = saved_snapshot
        except (TypeError, ValueError):
            pass
    watch = odds_watchlist.get(key)
    update_status = provider.get_odds_update_status(today, venue, race_no)
    # Ignore legacy status rows written by the initial Safari import; only worker attempts count as server refreshes.
    if update_status and str(update_status.get("source", "")).startswith(("BOATERS Safari", "BOAT RACE公式画面")):
        update_status = None
    if watch is None:
        saved_watches = provider.load_odds_watches(today)
        saved_watch = next((item for item in saved_watches if item["venue"] == venue and item["race_no"] == race_no), None)
        if saved_watch:
            watch = saved_watch
            odds_watchlist[key] = {k: saved_watch[k] for k in ("heads", "created_at", "last_success", "last_error")}
    if not snapshot:
        return {"available": False, "watching": bool(watch), "persisted": bool(watch),
                "last_success": (watch.get("last_success") if watch else None),
                "last_attempt": (update_status or {}).get("last_attempt"),
                "update_source": (update_status or {}).get("source"),
                "update_error": (update_status or {}).get("error") or (watch.get("last_error") if watch else None),
                "odds_count": (update_status or {}).get("odds_count", 0),
                "last_error": (update_status or {}).get("error") or (watch.get("last_error") if watch else None)}
    # Freshness must be based on the source's observation timestamp, never our
    # download/save time. Some mirrors expose no observation time; mark those unknown.
    observed = snapshot.get("race_odds_at")
    try:
        observed_dt = datetime.fromisoformat(str(observed)) if observed else None
        if observed_dt and observed_dt.tzinfo is None:
            observed_dt = observed_dt.replace(tzinfo=ZoneInfo("Asia/Tokyo"))
        age_seconds = max(0, int((datetime.now(ZoneInfo("Asia/Tokyo")) - observed_dt).total_seconds())) if observed_dt else None
    except (TypeError, ValueError):
        age_seconds = None
    return {**snapshot, "available": True, "watching": bool(watch), "persisted": bool(watch),
            "last_success": (watch.get("last_success") if watch else None),
            "last_attempt": (update_status or {}).get("last_attempt"),
            "update_source": (update_status or {}).get("source"),
            "update_error": (update_status or {}).get("error") or (watch.get("last_error") if watch else None),
            "odds_count": (update_status or {}).get("odds_count", len(snapshot.get("odds", {}))),
            "age_seconds": age_seconds,
            "freshness": "fresh" if age_seconds is not None and age_seconds <= 180 else "stale_or_unknown",
            "source": str(snapshot.get("source", ""))}


@app.get("/api/odds/{venue}/{race_no}")
async def odds(
    venue: str,
    race_no: int,
    heads: list[int] = Query(...),
    full_market: bool = Query(default=False),
):
    """Fetch server-side odds; optionally return all 120 trifecta combinations."""
    try:
        result = await fetch_candidate_trifecta_odds(
            venue, race_no, heads, allow_official=True, allow_boaters=True, full_market=full_market
        )
        if full_market:
            all_odds = result.get("odds") or {}
            candidates = candidate_tickets(heads)
            result["all_odds"] = all_odds
            result["official_total_count"] = len(all_odds)
            result["odds"] = {ticket: all_odds[ticket] for ticket in candidates if ticket in all_odds}
            result["candidate_count"] = len(candidates)
            result["priced_ticket_count"] = len(result["odds"])
            result["missing_odds_count"] = len(candidates) - len(result["odds"])
        return result
    except ProviderNotConfigured as exc:
        # Missing/unpublished odds are an expected data-availability state,
        # not an upstream gateway failure. Return a typed empty result so the
        # client can keep the rest of KRESTIVA AI usable without showing 502.
        logger.warning(
            "ODDS_UNAVAILABLE venue=%s race=%s full_market=%s reason=%s",
            venue, race_no, full_market, str(exc)[:300],
        )
        return JSONResponse(
            status_code=200,
            content={
                "available": False,
                "venue": venue,
                "race_no": race_no,
                "odds": {},
                "all_odds": {},
                "priced_ticket_count": 0,
                "official_total_count": 0,
                "candidate_count": 0,
                "missing_odds_count": 0,
                "retryable": True,
                "source": None,
                "warning": "対象レースの数値オッズを取得できませんでした。Safari連携または次回更新をお待ちください。",
                "detail": str(exc)[:1000],
            },
        )

@app.get("/api/odds/official/{venue}/{race_no}")
async def official_odds(venue: str, race_no: int):
    """Fetch official trifecta odds; persist only an explicitly published closing market."""
    endpoint_started = time.monotonic()
    try:
        venue_no = int(venue)
        if venue_no not in range(1, 25) or race_no not in range(1, 13):
            raise ProviderNotConfigured("競艇場またはレース番号が正しくありません。")
        result = await fetch_candidate_trifecta_odds(
            str(venue_no), race_no, [1, 2, 3, 4, 5, 6],
            timeout=5.5, allow_official=True, allow_boaters=False, full_market=True,
        )
        official_provider_seconds = round(time.monotonic() - endpoint_started, 3)
        source = str(result.get("source") or "")
        odds = result.get("odds") or {}
        scratched_boats = sorted({
            int(item) for item in (result.get("scratched_boats") or [])
            if str(item).isdigit() and int(item) in range(1, 7)
        })
        expected_official_count = 120 - sum(
            1 for a in range(1, 7) for b in range(1, 7) if b != a
            for c in range(1, 7) if c not in (a, b)
            and ({a, b, c} & set(scratched_boats))
        )
        if (not source.startswith("BOAT RACE公式サイト") or not isinstance(odds, dict)
                or len(odds) != expected_official_count):
            raise ProviderNotConfigured(
                f"公式サイトから有効な3連単オッズを取得できませんでした（{len(odds) if isinstance(odds, dict) else 0}/{expected_official_count}点）。"
                + str(result.get("official_source_error") or result.get("warning") or "")
            )

        captured_at = datetime.now(_AUTO_TZ).isoformat(timespec="seconds")
        date_key = str(result.get("date") or datetime.now(_AUTO_TZ).strftime("%Y%m%d"))
        odds_status = str(result.get("odds_status") or "")
        persistence = {
            "attempted": False, "snapshot_saved": False, "history_saved": False,
            "phase": "live", "reason": "公式ページが締切時オッズと明示していません。",
        }
        logger.info(
            "OFFICIAL_CLOSING_DIAGNOSTIC stage=fetch venue=%s race=%s date=%s source=%s odds_status=%s odds_count=%s result_keys=%s",
            venue_no, race_no, date_key, source[:80], odds_status[:40],
            len(odds) if isinstance(odds, dict) else -1,
            ",".join(sorted(str(key) for key in result.keys())[:40]),
        )

        # Do not relabel ordinary/live official odds as closing odds. The official
        # page's own status and the published race deadline must both confirm closure.
        if odds_status == "締切時":
            try:
                race_date = datetime.strptime(date_key, "%Y%m%d").date()
                schedule = await provider.get_venue_races(str(venue_no), date_key)
                race_row = next(
                    (item for item in (schedule.get("races") or [])
                     if int(item.get("race_no") or 0) == race_no),
                    None,
                )
                deadline = _parse_race_deadline(
                    (race_row or {}).get("closed_at")
                    or (race_row or {}).get("deadline_time")
                    or (race_row or {}).get("deadline"),
                    race_date,
                )
                now_dt = datetime.now(_AUTO_TZ)
                logger.info(
                    "OFFICIAL_CLOSING_DIAGNOSTIC stage=deadline venue=%s race=%s date=%s race_row=%s deadline=%s now=%s",
                    venue_no, race_no, date_key, bool(race_row),
                    deadline.isoformat(timespec="seconds") if deadline else "missing",
                    now_dt.isoformat(timespec="seconds"),
                )
                if not race_row or not deadline or deadline > now_dt:
                    persistence["reason"] = "公式ページは締切時表示ですが、公式開催情報の締切経過を確認できないため保存を保留しました。"
                else:
                    scratched = set()
                    raw_scratched = (
                        race_row.get("scratched_boats")
                        or race_row.get("withdrawn_boats")
                        or race_row.get("欠場艇")
                        or []
                    )
                    if isinstance(raw_scratched, (list, tuple, set)):
                        for item in raw_scratched:
                            try:
                                boat_no = int(item.get("boat") if isinstance(item, dict) else item)
                                if boat_no in range(1, 7):
                                    scratched.add(boat_no)
                            except (TypeError, ValueError):
                                continue
                    for racer in race_row.get("racers") or []:
                        if not isinstance(racer, dict):
                            continue
                        status_text = str(racer.get("status") or racer.get("entry_status") or "")
                        if "欠場" in status_text or "除外" in status_text:
                            try:
                                boat_no = int(racer.get("boat") or racer.get("boat_no") or 0)
                                if boat_no in range(1, 7):
                                    scratched.add(boat_no)
                            except (TypeError, ValueError):
                                continue

                    valid_odds = {
                        str(ticket): float(value)
                        for ticket, value in odds.items()
                        if re.fullmatch(r"[1-6]-[1-6]-[1-6]", str(ticket))
                        and len(set(str(ticket).split("-"))) == 3
                        and not (set(map(int, str(ticket).split("-"))) & scratched)
                        and isinstance(value, (int, float))
                        and math.isfinite(float(value)) and float(value) >= 1
                    }
                    expected_count = 120 - sum(
                        1 for a in range(1, 7) for b in range(1, 7) if b != a
                        for c in range(1, 7) if c not in (a, b)
                        and ({a, b, c} & scratched)
                    )
                    persistence.update({
                        "attempted": True, "expected_count": expected_count,
                        "actual_count": len(valid_odds), "scratched_boats": sorted(scratched),
                        "phase": "closing",
                    })
                    if len(valid_odds) != expected_count or not getattr(provider, "_db_available", False):
                        persistence["reason"] = (
                            f"有効オッズが不足しています（{len(valid_odds)}/{expected_count}点）。"
                            if len(valid_odds) != expected_count else "履歴DBに接続できないため保存できません。"
                        )
                    else:
                        previous = await asyncio.to_thread(
                            provider.get_odds_snapshot, date_key, venue_no, race_no
                        )
                        previous = previous or {}
                        live_odds = previous.get("live_odds") or (
                            previous.get("odds", {}) if previous.get("odds_phase") != "closing" else {}
                        )
                        live_at = previous.get("live_fetched_at") or (
                            previous.get("fetched_at") if live_odds else None
                        )
                        snapshot = {
                            "venue": f"{venue_no:02d}", "race_no": race_no, "date": date_key,
                            "fetched_at": captured_at, "race_odds_at": captured_at,
                            "race_odds_time_kind": "closing", "odds_phase": "closing",
                            "capture_phase": "closing", "source": source,
                            "odds_status": odds_status, "scheduled_deadline": deadline.isoformat(timespec="seconds"),
                            "scratched_boats": sorted(scratched),
                            "live_scratched_boats": previous.get("live_scratched_boats", previous.get("scratched_boats", [])),
                            "closing_scratched_boats": sorted(scratched),
                            "candidate_count": expected_count, "official_total_count": 120,
                            "priced_ticket_count": len(valid_odds), "missing_odds_count": 0,
                            "odds": valid_odds, "live_odds": live_odds, "live_fetched_at": live_at,
                            "closing_odds": valid_odds, "closing_fetched_at": captured_at,
                            "warning": "BOAT RACE公式サイトが締切時と表示した3連単オッズです。投票用の最新オッズではありません。",
                        }
                        snapshot_ok = await asyncio.to_thread(
                            provider.save_odds_snapshot, date_key, venue_no, race_no, snapshot
                        )
                        history_ok = False
                        if snapshot_ok:
                            history_ok = await asyncio.to_thread(
                                provider.save_odds_snapshot_history, date_key, venue_no, race_no, snapshot
                            )
                        persistence.update({
                            "snapshot_saved": bool(snapshot_ok), "history_saved": bool(history_ok),
                            "reason": None if snapshot_ok and history_ok else "スナップショットまたは履歴のDB保存に失敗しました。",
                        })
                        logger.info(
                            "OFFICIAL_CLOSING_ODDS_PERSIST venue=%s race=%s date=%s count=%s/%s snapshot=%s history=%s",
                            venue_no, race_no, date_key, len(valid_odds), expected_count,
                            bool(snapshot_ok), bool(history_ok),
                        )
                        if snapshot_ok and history_ok:
                            # Closing odds are terminal. Stop background polling immediately
                            # after both durable writes have succeeded.
                            await asyncio.to_thread(
                                provider.delete_odds_watch, date_key, venue_no, race_no
                            )
                            logger.info(
                                "OFFICIAL_ODDS_CHANGE_WATCH_CLOSED venue=%02d race=%s reason=closing_snapshot_persisted",
                                venue_no, race_no,
                            )
            except Exception as persist_exc:
                logger.warning(
                    "OFFICIAL_CLOSING_ODDS_PERSIST_FAILED venue=%s race=%s date=%s error=%s",
                    venue_no, race_no, date_key, type(persist_exc).__name__,
                )
                persistence["reason"] = "締切時オッズの保存確認に失敗しました。"
        elif odds_status:
            persistence["reason"] = "公式ページは通常オッズ表示のため、締切時履歴には保存していません。"

        logger.info(
            "OFFICIAL_CLOSING_DIAGNOSTIC stage=result venue=%s race=%s date=%s phase=%s attempted=%s snapshot_saved=%s history_saved=%s reason=%s",
            venue_no, race_no, date_key, persistence.get("phase"),
            bool(persistence.get("attempted")), bool(persistence.get("snapshot_saved")),
            bool(persistence.get("history_saved")), str(persistence.get("reason") or "none")[:180],
        )
        return {
            **result, "available": True, "all_odds": odds,
            "priced_ticket_count": len(odds), "missing_odds_count": expected_official_count - len(odds),
            "official_only": True, "snapshot_persistence": persistence,
            "official_server_seconds": round(time.monotonic() - endpoint_started, 3),
            "official_provider_seconds": official_provider_seconds,
        }
    except ProviderNotConfigured as exc:
        logger.warning("OFFICIAL_ODDS_UNAVAILABLE venue=%s race=%s reason=%s", venue, race_no, str(exc)[:300])
        return JSONResponse(status_code=503, content={
            "available": False, "official_only": True, "venue": venue, "race_no": race_no,
            "odds": {}, "all_odds": {}, "priced_ticket_count": 0,
            "detail": str(exc)[:1000],
        })


@app.get("/api/rideside/{head}")
def get_rideside(head: int):
    try:
        return {"head": head, "axis": list(right_axis(head)), "tickets": rideside_tickets(head), "count": len(rideside_tickets(head))}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.get("/api/history/storage")
def history_storage_status():
    return provider.get_history_storage_status()

@app.get("/api/history/results/storage")
def race_result_storage_status():
    return provider.get_race_result_storage_status()

@app.get("/api/history/performance")
def prediction_performance(date: str | None = Query(default=None, pattern=r"^\d{8}$")):
    return provider.get_prediction_performance(date)

@app.get("/api/scenario-evaluation/summary")
def scenario_evaluation_summary(date: str | None = Query(default=None, pattern=r"^\d{8}$")):
    if date:
        try:
            datetime.strptime(date, "%Y%m%d")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。") from exc
    return provider.get_scenario_performance(date)


@app.get("/api/scenario-evaluation/data-coverage")
def scenario_evaluation_data_coverage():
    return provider.get_scenario_data_coverage()


@app.get("/api/scenario-evaluation/conditions")
def scenario_evaluation_conditions(date: str | None = Query(default=None, pattern=r"^\d{8}$")):
    if date:
        try:
            datetime.strptime(date, "%Y%m%d")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。") from exc
    """Compatibility route: use the available scenario performance aggregation."""
    reader = getattr(provider, "get_scenario_condition_analysis", None)
    if callable(reader):
        return reader(date)
    return provider.get_scenario_performance(date)


@app.get("/api/scenario-evaluation/pending")
def scenario_evaluation_pending(date: str | None = Query(default=None, pattern=r"^\d{8}$")):
    if date:
        try:
            datetime.strptime(date, "%Y%m%d")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。") from exc
    reader = getattr(provider, "get_pending_scenario_races", None)
    if callable(reader):
        return reader(date, 2000)
    history = provider.get_scenario_history(date, 2000)
    races = history.get("races", []) if isinstance(history, dict) else []
    pending = [
        race for race in races
        if any(scenario.get("actual_order") is None for scenario in race.get("scenarios", []))
    ]
    return {**history, "races": pending, "pending_races": len(pending)}


@app.post("/api/scenario-evaluation/reconcile-pending")
def scenario_evaluation_reconcile_pending(
    date: str | None = Query(default=None, pattern=r"^\d{8}$")
):
    target = date or datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
    race_result = provider.reconcile_saved_evaluations(target, 1000)
    scenario_result = provider.reconcile_pending_scenario_races(target, 500)
    return {
        "enabled": bool(race_result.get("error") is None and scenario_result.get("enabled", False)),
        "date": target,
        "race_result": race_result,
        "scenario_result": scenario_result,
        "processed_races": int(scenario_result.get("processed_races") or 0),
        "evaluated_rows": int(scenario_result.get("evaluated_rows") or 0),
        "skipped": int(scenario_result.get("skipped") or 0),
    }


@app.get("/api/scenario-evaluation/history")
def scenario_evaluation_history(
    date: str | None = Query(default=None, pattern=r"^\d{8}$"),
    limit: int = Query(default=200, ge=1, le=500),
):
    if date:
        try:
            datetime.strptime(date, "%Y%m%d")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。") from exc
    return provider.get_scenario_history(date, limit)

class ModelRacePredictionPayload(__import__("pydantic").BaseModel):
    race_date: str
    venue_code: str
    race_no: int
    model_key: str
    heads: list
    ranking: list
    tickets: list
    combined_odds: float | None = None
    source_label: str = ""

@app.post("/api/verification/model-prediction")
def save_model_race_prediction(payload: ModelRacePredictionPayload):
    if not re.fullmatch(r"\d{8}", payload.race_date) or payload.model_key not in ("new_ai_v2","legacy_ai","rideside","krestiva_character"):
        raise HTTPException(status_code=422, detail="日付またはモデル識別子が不正です。")
    saved = provider.save_model_race_prediction(
        payload.race_date,payload.venue_code,payload.race_no,payload.model_key,
        payload.heads,payload.ranking,payload.tickets,payload.combined_odds,payload.source_label,
        preserve_existing=True)
    verified = bool(saved) and _saved_model_prediction_has_tickets(
        payload.race_date, int(payload.venue_code), payload.race_no, payload.model_key
    )
    _record_model_prediction_save_status(
        payload.race_date, payload.venue_code, payload.race_no, payload.model_key,
        "saved" if verified else "save_failed",
        "独立予想の保存と有効買い目を確認済み" if verified else "保存後の6艇順位・有効買い目を確認できません",
        {"archive_verified": verified, "source": "model_prediction_api"}
    )
    if not verified:
        raise HTTPException(status_code=503, detail="モデル予想の保存確認に失敗しました。保存状況を記録しました。")
    return {"saved":True,"model_key":payload.model_key,"race_date":payload.race_date,
            "venue_code":payload.venue_code,"race_no":payload.race_no,"archive_verified":True}

@app.get("/api/verification/storage-status")
def model_storage_status(date: str | None = Query(default=None, pattern=r"^\d{8}$")):
    """Read-only audit of the exact database used by this KRESTIVA instance."""
    target = date or datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
    result = {
        "date": target,
        "database_available": bool(provider._db_available),
        "backend": provider._db_backend if provider._db_available else "unavailable",
        "unified_prediction_races": 0,
        "independent_model_races": {"new_ai_v2": 0, "legacy_ai": 0, "rideside": 0, "krestiva_character": 0},
        "missing_new_ai_races": None,
        "model_table_exists": False,
    }
    if not provider._db_available:
        result["database_error"] = type(provider._db_error).__name__ if provider._db_error else "database_unavailable"
        return result
    try:
        with provider._db_connect() as db:
            row = db.execute(
                "SELECT COUNT(DISTINCT venue_code || '-' || CAST(race_no AS TEXT)) FROM race_predictions WHERE race_date=?",
                (target,)
            ).fetchone()
            result["unified_prediction_races"] = int(row[0] or 0)
            rows = db.execute(
                "SELECT model_key, COUNT(DISTINCT venue_code || '-' || CAST(race_no AS TEXT)) "
                "FROM model_race_predictions WHERE race_date=? GROUP BY model_key",
                (target,)
            ).fetchall()
            result["model_table_exists"] = True
            for key, count in rows:
                if str(key) in result["independent_model_races"]:
                    result["independent_model_races"][str(key)] = int(count or 0)
            missing = db.execute(
                "SELECT COUNT(*) FROM race_predictions p LEFT JOIN model_race_predictions m "
                "ON m.race_date=p.race_date AND m.venue_code=p.venue_code AND m.race_no=p.race_no "
                "AND m.model_key='new_ai_v2' WHERE p.race_date=? AND m.model_key IS NULL",
                (target,)
            ).fetchone()
            result["missing_new_ai_races"] = int(missing[0] or 0)
    except Exception as exc:
        result["storage_error"] = type(exc).__name__
    logger.info("MODEL_STORAGE_AUDIT %s", json.dumps(result, ensure_ascii=False))
    return result


def _verification_history_db_recover(exc=None):
    """Retry transient history-store initialization for the pass-decision API only."""
    if exc is not None:
        provider._db_available = False
        message = str(exc).replace(getattr(provider, "_database_url", ""), "[DATABASE_URL]")
        provider._db_error = f"{type(exc).__name__}: {message[:500]}"
        logger.warning("PASS_DECISIONS_DB_OPERATION_FAILED error=%s", type(exc).__name__)
    if not getattr(provider, "_db_available", False):
        return bool(provider._retry_database_after_deadlock())
    return True


@app.post("/api/verification/pass-decisions")
async def save_pass_decision(request: Request):
    """Idempotently save a four-model pass/skip decision for later result review."""
    try:
        body = await request.json()
        race_date = str(body.get("race_date") or "")
        venue_code = str(int(body.get("venue_code")))
        race_no = int(body.get("race_no"))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=422, detail="レース情報が正しくありません。")
    if not re.fullmatch(r"\d{8}", race_date) or int(venue_code) not in range(1,25) or race_no not in range(1,13):
        raise HTTPException(status_code=422, detail="レース情報が正しくありません。")
    verdict = str(body.get("verdict") or "")
    if verdict not in ("見送り候補", "判定保留", "条件付き検討"):
        raise HTTPException(status_code=422, detail="判断区分が正しくありません。")
    reasons = body.get("reasons") if isinstance(body.get("reasons"), list) else []
    evidence = body.get("evidence") if isinstance(body.get("evidence"), dict) else {}
    for attempt in range(2):
        if not _verification_history_db_recover():
            raise HTTPException(status_code=503, detail="履歴DBを復旧中です。少し待って再度お試しください。")
        try:
            with provider._db_connect() as db:
                db.execute("""CREATE TABLE IF NOT EXISTS ai_pass_decisions (
                    race_date TEXT NOT NULL, venue_code TEXT NOT NULL, race_no INTEGER NOT NULL,
                    verdict TEXT NOT NULL, reasons_json TEXT NOT NULL, evidence_json TEXT NOT NULL,
                    created_at TEXT NOT NULL, PRIMARY KEY(race_date,venue_code,race_no)
                )""")
                db.execute("""INSERT INTO ai_pass_decisions
                    (race_date,venue_code,race_no,verdict,reasons_json,evidence_json,created_at)
                    VALUES (?,?,?,?,?,?,?)
                    ON CONFLICT(race_date,venue_code,race_no) DO UPDATE SET
                    verdict=excluded.verdict,reasons_json=excluded.reasons_json,
                    evidence_json=excluded.evidence_json""",
                    (race_date,venue_code,race_no,verdict,
                     json.dumps(reasons[:12], ensure_ascii=False),
                     json.dumps(evidence, ensure_ascii=False)[:12000],
                     datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")))
            return {"saved": True, "race_date": race_date, "venue_code": venue_code, "race_no": race_no}
        except Exception as exc:
            if attempt == 1 or not _verification_history_db_recover(exc):
                logger.exception("PASS_DECISIONS_SAVE_FAILED")
                raise HTTPException(status_code=503, detail="見送り記録を保存できません。履歴DBの復旧後に再試行してください。") from exc
    raise HTTPException(status_code=503, detail="履歴DBを復旧中です。")


@app.post("/api/verification/pass-decisions/backfill")
def backfill_pass_decisions():
    """Restore only historical rows with an explicitly saved pass label; never infer a pass."""
    if not _verification_history_db_recover():
        raise HTTPException(status_code=503, detail="履歴DBを復旧中です。")
    model_keys = ("new_ai_v2", "legacy_ai", "rideside", "krestiva_character")
    inserted = incomplete_models = missing_result = 0
    try:
        with provider._db_connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS ai_pass_decisions (
                race_date TEXT NOT NULL, venue_code TEXT NOT NULL, race_no INTEGER NOT NULL,
                verdict TEXT NOT NULL, reasons_json TEXT NOT NULL, evidence_json TEXT NOT NULL,
                created_at TEXT NOT NULL, PRIMARY KEY(race_date,venue_code,race_no)
            )""")
            rows = db.execute("""SELECT p.race_date,p.venue_code,p.race_no,p.stake_tier,
                       p.combined_odds,p.feature_evidence_json,p.saved_at,
                       r.result_json
                FROM race_predictions p
                LEFT JOIN race_results r
                  ON CAST(r.race_date AS TEXT)=CAST(p.race_date AS TEXT)
                 AND CAST(r.venue_code AS INTEGER)=CAST(p.venue_code AS INTEGER)
                 AND CAST(r.race_no AS INTEGER)=CAST(p.race_no AS INTEGER)
                WHERE TRIM(COALESCE(p.stake_tier,'')) IN ('見送り','見送り候補')
                ORDER BY p.race_date DESC,p.venue_code,p.race_no
                LIMIT 2000""").fetchall()
            for race_date, venue, race_no, tier, combined_odds, raw_features, saved_at, raw_result in rows:
                try:
                    features = json.loads(raw_features or "{}")
                except (TypeError, ValueError):
                    features = {}
                model_tickets = {}
                model_rows = db.execute("""SELECT model_key,tickets_json
                    FROM model_race_predictions
                    WHERE race_date=? AND CAST(venue_code AS INTEGER)=? AND race_no=?""",
                    (str(race_date), int(venue), int(race_no))).fetchall()
                for model_key, raw_tickets in model_rows:
                    if model_key not in model_keys:
                        continue
                    try:
                        parsed = json.loads(raw_tickets or "[]")
                    except (TypeError, ValueError):
                        parsed = []
                    clean = []
                    for item in parsed if isinstance(parsed, list) else []:
                        value = str(item.get("ticket") if isinstance(item, dict) else item or "")
                        value = value.replace("－","-").replace("−","-").replace(" ","")
                        parts = value.split("-")
                        if len(parts)==3 and all(part in {"1","2","3","4","5","6"} for part in parts) and len(set(parts))==3:
                            clean.append(value)
                    if clean:
                        model_tickets[model_key] = sorted(set(clean))
                complete = all(model_tickets.get(key) for key in model_keys)
                if not complete:
                    incomplete_models += 1
                union = sorted({ticket for key in model_keys for ticket in model_tickets.get(key, [])}) if complete else []
                try:
                    result_data = json.loads(raw_result or "{}")
                    actual = provider._extract_actual_order(result_data)
                except (TypeError, ValueError, AttributeError):
                    actual = None
                if not actual or len(actual) < 3:
                    missing_result += 1
                evidence = {
                    "ticket_union": union,
                    "model_tickets": model_tickets,
                    "models_available": [key for key in model_keys if model_tickets.get(key)],
                    "missing_models": [key for key in model_keys if not model_tickets.get(key)],
                    "four_models_complete": complete,
                    "combined_odds": combined_odds,
                    "historical_restore": True,
                    "restore_basis": "race_predictions.stake_tier exact saved value",
                    "saved_stake_tier": str(tier),
                    "stake_tier": str(tier),
                    "result_present": bool(actual and len(actual)>=3),
                    "feature_evidence": features if isinstance(features, dict) else {},
                }
                cursor = db.execute("""INSERT INTO ai_pass_decisions
                    (race_date,venue_code,race_no,verdict,reasons_json,evidence_json,created_at)
                    VALUES (?,?,?,?,?,?,?) ON CONFLICT(race_date,venue_code,race_no) DO NOTHING""",
                    (str(race_date), str(int(venue)), int(race_no), "見送り候補",
                     json.dumps(["過去に保存された判断区分を復元（推測なし）"], ensure_ascii=False),
                     json.dumps(evidence, ensure_ascii=False)[:12000],
                     str(saved_at or datetime.now(ZoneInfo("Asia/Tokyo")).isoformat())))
                inserted += max(0, int(getattr(cursor, "rowcount", 0) or 0))
        result = {"available": True, "inserted": inserted, "incomplete_four_model_records": incomplete_models,
                  "missing_confirmed_result": missing_result,
                  "note": "保存済み判断区分が「見送り」「見送り候補」と完全一致する記録だけを追加。既存記録は上書きしません。"}
        logger.info("PASS_DECISIONS_BACKFILL_FINISHED %s", json.dumps(result, ensure_ascii=False))
        return result
    except Exception as exc:
        logger.exception("PASS_DECISIONS_BACKFILL_FAILED")
        raise HTTPException(status_code=503, detail="過去の見送り記録を復元できませんでした。") from exc


@app.get("/api/verification/pass-decisions")
def list_pass_decisions(date_from: str | None = Query(default=None, pattern=r"^\d{8}$"),
                        date_to: str | None = Query(default=None, pattern=r"^\d{8}$"),
                        limit: int = Query(default=300, ge=1, le=1000)):
    clauses, params = [], []
    if date_from: clauses.append("d.race_date>=?"); params.append(date_from)
    if date_to: clauses.append("d.race_date<=?"); params.append(date_to)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    # This GET endpoint is strictly read-only. Historical backfill is available only
    # through the explicit POST endpoint and is never triggered by viewing the page.
    for attempt in range(2):
        if not _verification_history_db_recover():
            raise HTTPException(status_code=503, detail="履歴DBを復旧中です。少し待って再度お試しください。")
        try:
            with provider._db_connect() as db:
                db.execute("""CREATE TABLE IF NOT EXISTS ai_pass_decisions (
                    race_date TEXT NOT NULL, venue_code TEXT NOT NULL, race_no INTEGER NOT NULL,
                    verdict TEXT NOT NULL, reasons_json TEXT NOT NULL, evidence_json TEXT NOT NULL,
                    created_at TEXT NOT NULL, PRIMARY KEY(race_date,venue_code,race_no)
                )""")
                rows = db.execute("""SELECT d.race_date,d.venue_code,d.race_no,d.verdict,
                    d.reasons_json,d.evidence_json,d.created_at,r.result_json,
                    p.stake_tier,p.combined_odds,p.feature_evidence_json,p.ranking_json,p.heads_json
                    FROM ai_pass_decisions d LEFT JOIN race_results r
                    ON r.race_date=d.race_date AND CAST(r.venue_code AS TEXT)=d.venue_code
                    AND r.race_no=d.race_no
                    LEFT JOIN race_predictions p
                    ON CAST(p.race_date AS TEXT)=d.race_date
                    AND CAST(p.venue_code AS INTEGER)=CAST(d.venue_code AS INTEGER)
                    AND p.race_no=d.race_no""" + where +
                    " ORDER BY d.race_date DESC,d.venue_code,d.race_no LIMIT ?",
                    tuple(params+[limit])).fetchall()
                archive_rows = db.execute("""SELECT m.race_date,m.venue_code,m.race_no,
                    m.model_key,m.heads_json,m.ranking_json,m.tickets_json,m.source_label,m.saved_at
                    FROM model_race_predictions m
                    INNER JOIN ai_pass_decisions d
                    ON d.race_date=m.race_date AND CAST(d.venue_code AS INTEGER)=CAST(m.venue_code AS INTEGER)
                    AND d.race_no=m.race_no""" + where +
                    " ORDER BY m.race_date DESC,m.venue_code,m.race_no",
                    tuple(params)).fetchall()
                attempt_rows = db.execute("""SELECT s.race_date,s.venue_code,s.race_no,
                    s.model_key,s.status,s.reason,s.evidence_json,s.updated_at
                    FROM model_prediction_save_status s
                    INNER JOIN ai_pass_decisions d
                    ON d.race_date=s.race_date AND CAST(d.venue_code AS INTEGER)=CAST(s.venue_code AS INTEGER)
                    AND d.race_no=s.race_no""" + where +
                    " ORDER BY s.race_date DESC,s.venue_code,s.race_no,s.model_key",
                    tuple(params)).fetchall()
            break
        except Exception as exc:
            if attempt == 1 or not _verification_history_db_recover(exc):
                logger.exception("PASS_DECISIONS_READ_FAILED")
                raise HTTPException(status_code=503, detail="見送り記録を読み込めません。履歴DBの復旧後に再試行してください。") from exc
    records=[]
    for row in rows:
        try: reasons=json.loads(row[4] or "[]")
        except Exception: reasons=[]
        try: evidence=json.loads(row[5] or "{}")
        except Exception: evidence={}
        # Reconstruct transparent rule-based clues from the original saved prediction row.
        # This is explicitly NOT represented as the original human/model explanation.
        try:
            saved_features = json.loads(row[10] or "{}")
        except (TypeError, ValueError):
            saved_features = {}
        try:
            saved_ranking = json.loads(row[11] or "[]")
        except (TypeError, ValueError):
            saved_ranking = []
        try:
            saved_heads = json.loads(row[12] or "[]")
        except (TypeError, ValueError):
            saved_heads = []
        saved_tier_raw = str(row[8] or "").strip()
        saved_tier = None if saved_tier_raw in ("見送り", "見送り候補") else (saved_tier_raw or None)
        saved_odds = row[9]
        clues = []
        numeric_odds = None
        try:
            numeric_odds = float(saved_odds) if saved_odds is not None else None
        except (TypeError, ValueError):
            pass
        boats = [v for v in saved_features.values() if isinstance(v, dict)] if isinstance(saved_features, dict) else []
        exhibition_count = 0
        st_count = 0
        for boat_item in boats:
            feature_values = boat_item.get("features") if isinstance(boat_item.get("features"), dict) else {}
            exhibition_value = feature_values.get("exhibition_time")
            if exhibition_value is not None:
                exhibition_count += 1
            st_value = feature_values.get("start_timing")
            try:
                if st_value is not None and float(st_value) >= 0:
                    st_count += 1
            except (TypeError, ValueError):
                pass
        st_value_details = []
        st_recorded_count = 0
        st_f_count = 0
        st_missing_boats = []
        st_invalid_boats = []
        for boat_no in range(1, 7):
            boat_item = saved_features.get(str(boat_no), {}) if isinstance(saved_features, dict) else {}
            feature_values = boat_item.get("features") if isinstance(boat_item, dict) and isinstance(boat_item.get("features"), dict) else {}
            raw_st = feature_values.get("start_timing")
            parsed_st = None
            try:
                parsed_st = float(raw_st) if raw_st is not None and str(raw_st).strip() else None
            except (TypeError, ValueError):
                pass
            if raw_st is None or not str(raw_st).strip():
                st_missing_boats.append(boat_no)
                st_status = "未記録"
                st_display = None
            elif parsed_st is None:
                st_invalid_boats.append(boat_no)
                st_status = "数値化不可"
                st_display = str(raw_st)
            elif not math.isfinite(parsed_st):
                st_invalid_boats.append(boat_no)
                st_status = "数値異常"
                st_display = str(raw_st)
            elif parsed_st < 0:
                st_recorded_count += 1
                st_f_count += 1
                st_status = "F（フライング）"
                st_display = f"F{abs(parsed_st):.2f}"
            else:
                st_recorded_count += 1
                st_status = "通常ST"
                st_display = f"{parsed_st:.2f}"
            st_value_details.append({
                "boat": boat_no, "value": st_display, "status": st_status,
                "raw_value": raw_st,
            })
        st_value_details.append({
            "summary": True, "recorded": st_recorded_count,
            "ordinary": st_count, "f_count": st_f_count,
            "missing_boats": st_missing_boats, "invalid_boats": st_invalid_boats,
        })
        rank_by_boat = {}
        for index, item in enumerate(saved_ranking if isinstance(saved_ranking, list) else []):
            if isinstance(item, dict) and str(item.get("boat", "")).isdigit():
                rank_by_boat[int(item["boat"])] = int(item.get("overall_rank") or (index+1))
        valid_heads = [int(h) for h in saved_heads if str(h).isdigit()] if isinstance(saved_heads, list) else []
        heads_top_two = len(valid_heads) >= 1 and all(rank_by_boat.get(h, 99) <= 2 for h in valid_heads)
        if numeric_odds is not None:
            if numeric_odds < 1.0:
                clues.append("保存済み合成オッズが1.0倍未満")
            elif numeric_odds <= 1.5:
                if exhibition_count < 6 or st_count < 6:
                    clues.append("合成オッズ1.50倍以下だが、展示6艇・有効ST6艇の条件が不足")
                elif not heads_top_two:
                    clues.append("合成オッズ1.50倍以下だが、頭候補がAI上位2艇の条件を満たさない")
                else:
                    clues.append("合成オッズ1.50倍以下。保存済みデータ上は厚張り候補条件の一部を満たすため、別条件・当時の判定ログの確認が必要")
            elif numeric_odds > 2.5:
                clues.append("保存済み合成オッズが2.5倍を超過")
            elif exhibition_count < 6 or st_count < 6:
                clues.append("合成オッズは2.5倍以下だが、展示6艇・有効ST6艇の条件が不足")
            elif not heads_top_two:
                clues.append("合成オッズは2.5倍以下だが、頭候補がAI上位2艇の条件を満たさない")
            else:
                clues.append("保存済みの合成オッズ・展示/ST・頭候補だけでは見送り理由を特定できない")
        else:
            clues.append("当時の合成オッズが保存されていないため、オッズ条件は再現できない")
        if isinstance(saved_features, dict) and saved_features:
            evidence["feature_evidence"] = saved_features
        if numeric_odds is not None:
            evidence["combined_odds"] = numeric_odds
        evidence["saved_reason_analysis"] = {
            "status": "保存データからの再構成（保存値と当時の判定ルールの条件照合）",
            "saved_stake_tier": saved_tier or None,
            "combined_odds": numeric_odds,
            "exhibition_boats": exhibition_count,
            "valid_st_boats": st_count,
            "st_recorded_boats": st_recorded_count,
            "st_f_boats": st_f_count,
            "st_missing_boats": st_missing_boats,
            "st_invalid_boats": st_invalid_boats,
            "st_categories": {
                "missing_or_invalid": bool(st_missing_boats or st_invalid_boats),
                "f_present": bool(st_f_count),
                "ordinary_only": st_recorded_count == 6 and st_f_count == 0 and not st_missing_boats and not st_invalid_boats,
            },
            "st_value_details": st_value_details,
            "heads_top_two": heads_top_two,
            "clues": clues,
            "is_original_reason": False,
        }
        # Read-only forensic inventory, prefetched in one batch above to avoid
        # one database connection per historical race.
        try:
            archive = {}
            required_model_keys = ("new_ai_v2", "legacy_ai", "rideside", "krestiva_character")
            decision_snapshot = {}
            existing_model_tickets = evidence.get("model_tickets") if isinstance(evidence.get("model_tickets"), dict) else {}
            for required_key in required_model_keys:
                existing_rows = existing_model_tickets.get(required_key, [])
                existing_clean = []
                for item in existing_rows if isinstance(existing_rows, list) else []:
                    raw_ticket = item.get("ticket") if isinstance(item, dict) else item
                    ticket = str(raw_ticket or "").replace("－", "-").replace("−", "-").replace(" ", "")
                    parts = ticket.split("-")
                    if len(parts) == 3 and all(part in {"1","2","3","4","5","6"} for part in parts) and len(set(parts)) == 3:
                        existing_clean.append(ticket)
                if existing_clean:
                    decision_snapshot[required_key] = sorted(set(existing_clean))
            archive_model_tickets = {}
            matching_attempts = [item for item in attempt_rows
                if str(item[0]) == str(row[0]) and int(item[1]) == int(row[1]) and int(item[2]) == int(row[2])]
            model_save_status = {}
            for _, _, _, model_key, save_state, save_reason, save_evidence, save_updated_at in matching_attempts:
                try: parsed_save_evidence = json.loads(save_evidence or "{}")
                except Exception: parsed_save_evidence = {}
                model_save_status[str(model_key)] = {"status": str(save_state or ""), "reason": str(save_reason or ""), "evidence": parsed_save_evidence, "updated_at": str(save_updated_at or "")}
            matching_archives = [item for item in archive_rows
                if str(item[0]) == str(row[0]) and int(item[1]) == int(row[1]) and int(item[2]) == int(row[2])]
            for _, _, _, model_key, heads_raw, ranking_raw, tickets_raw, source_label, model_saved_at in matching_archives:
                try: saved_heads = json.loads(heads_raw or "[]")
                except Exception: saved_heads = []
                try: saved_ranking = json.loads(ranking_raw or "[]")
                except Exception: saved_ranking = []
                try: saved_tickets = json.loads(tickets_raw or "[]")
                except Exception: saved_tickets = []
                clean_tickets = []
                for item in saved_tickets if isinstance(saved_tickets, list) else []:
                    raw_ticket = item.get("ticket") if isinstance(item, dict) else item
                    ticket = str(raw_ticket or "").replace("－", "-").replace("−", "-").replace(" ", "")
                    parts = ticket.split("-")
                    if len(parts) == 3 and all(part in {"1","2","3","4","5","6"} for part in parts) and len(set(parts)) == 3:
                        clean_tickets.append(ticket)
                if str(model_key) in required_model_keys and clean_tickets:
                    archive_model_tickets[str(model_key)] = sorted(set(clean_tickets))
                archive[str(model_key)] = {
                    "heads_count": len(saved_heads) if isinstance(saved_heads, list) else 0,
                    "ranking_count": len(saved_ranking) if isinstance(saved_ranking, list) else 0,
                    "tickets_count": len(saved_tickets) if isinstance(saved_tickets, list) else 0,
                    "valid_tickets_count": len(set(clean_tickets)),
                    "source_label": str(source_label or ""),
                    "saved_at": str(model_saved_at or ""),
                }
            # Older races predate the status ledger. If their independent archive
            # contains both a full ranking and valid tickets, expose that as archive
            # evidence without pretending the original generation status was recorded.
            for required_key in required_model_keys:
                if required_key in model_save_status:
                    continue
                archived = archive.get(required_key) or {}
                if int(archived.get("ranking_count") or 0) > 0 and int(archived.get("valid_tickets_count") or 0) > 0:
                    model_save_status[required_key] = {
                        "status": "archive_verified",
                        "reason": "既存の独立保存アーカイブを確認（当時の生成・保存状態は未記録）",
                        "evidence": {
                            "ranking_count": int(archived.get("ranking_count") or 0),
                            "valid_tickets_count": int(archived.get("valid_tickets_count") or 0),
                            "source_label": str(archived.get("source_label") or ""),
                        },
                        "updated_at": str(archived.get("saved_at") or ""),
                    }
            # Prefer immutable decision-time tickets. For missing models only, an
            # archive may fill the gap when its own saved_at is no later than the
            # pass-decision row's created_at. Later archives must never rewrite history.
            model_tickets = dict(decision_snapshot)
            verified_archive_fallback = []
            decision_created_at = None
            try:
                decision_created_at = datetime.fromisoformat(str(row[6]).replace("Z", "+00:00"))
            except (TypeError, ValueError):
                decision_created_at = None
            for required_key in required_model_keys:
                if model_tickets.get(required_key):
                    continue
                archived = archive.get(required_key) or {}
                try:
                    archive_saved_at = datetime.fromisoformat(str(archived.get("saved_at") or "").replace("Z", "+00:00"))
                except (TypeError, ValueError):
                    archive_saved_at = None
                archived_tickets = archive_model_tickets.get(required_key) or []
                if (decision_created_at is not None and archive_saved_at is not None
                        and archive_saved_at <= decision_created_at
                        and int(archived.get("ranking_count") or 0) > 0
                        and int(archived.get("valid_tickets_count") or 0) > 0
                        and archived_tickets):
                    model_tickets[required_key] = archived_tickets
                    verified_archive_fallback.append(required_key)
            if verified_archive_fallback:
                evidence["model_tickets_source"] = "判定時スナップショット＋保存時刻確認済みアーカイブ"
                evidence["verified_archive_fallback_models"] = verified_archive_fallback
            elif decision_snapshot:
                evidence["model_tickets_source"] = "判定時スナップショット"
            else:
                evidence["model_tickets_source"] = "保存アーカイブ（判定時点後の可能性あり）"
            models_available = [key for key in required_model_keys if model_tickets.get(key)]
            missing_models = [key for key in required_model_keys if not model_tickets.get(key)]
            four_models_complete = not missing_models
            evidence["model_tickets"] = model_tickets
            evidence["models_available"] = models_available
            evidence["missing_models"] = missing_models
            evidence["four_models_complete"] = four_models_complete
            evidence["ticket_union"] = (
                sorted({ticket for key in required_model_keys for ticket in model_tickets[key]})
                if four_models_complete else []
            )
            evidence["available_ticket_union"] = sorted({
                ticket for key in models_available for ticket in model_tickets[key]
            })
            evidence["model_archive"] = archive
            evidence["model_save_status"] = model_save_status
        except Exception as archive_exc:
            logger.warning("PASS_DECISIONS_MODEL_ARCHIVE_READ_FAILED date=%s venue=%s race=%s error=%s",
                           row[0], row[1], row[2], type(archive_exc).__name__)
            evidence["model_archive"] = {}
        trifecta_payout = None
        try:
            result=json.loads(row[7] or "{}")
            finish=result.get("finish_order") or result.get("actual_order") or []
            if not finish and isinstance(result.get("racers"),dict):
                ranked=sorted(((int(v.get("place_number")),int(k)) for k,v in result["racers"].items()
                               if isinstance(v,dict) and v.get("place_number")), key=lambda x:x[0])
                finish=[lane for _,lane in ranked]
            payouts = result.get("payouts") if isinstance(result.get("payouts"),dict) else {}
            trifecta_rows = payouts.get("trifecta") if isinstance(payouts.get("trifecta"),list) else []
            for payout_row in trifecta_rows:
                if not isinstance(payout_row,dict):
                    continue
                combination = str(payout_row.get("combination") or "").replace("－","-").replace("−","-").replace(" ","")
                try:
                    raw_amount = payout_row.get("payout")
                    if raw_amount in (None, ""):
                        raw_amount = payout_row.get("amount")
                    amount = int(str(raw_amount if raw_amount is not None else "").replace(",","").replace("円","").strip())
                except (TypeError,ValueError):
                    continue
                if combination and amount >= 0:
                    trifecta_payout = {"combination":combination,"payout":amount}
                    break
        except Exception:
            finish=[]
            trifecta_payout=None
        winning_ticket = "-".join(str(value) for value in finish[:3]) if len(finish) >= 3 else ""
        if trifecta_payout and trifecta_payout.get("combination") != winning_ticket:
            trifecta_payout = None
        model_hit_results = {}
        for model_key in required_model_keys:
            saved = evidence.get("model_tickets", {}).get(model_key, [])
            model_hit_results[model_key] = {
                "available": bool(saved),
                "hit": bool(winning_ticket and winning_ticket in saved),
                "ticket_count": len(saved) if isinstance(saved, list) else 0,
            }
        hit_models = [key for key, value in model_hit_results.items() if value["hit"]]
        available_models = [key for key, value in model_hit_results.items() if value["available"]]
        all_models_available = len(available_models) == len(required_model_keys)
        if len(finish) < 3:
            pass_review_status = "waiting_result"
        elif hit_models:
            # Any saved model ticket matching the confirmed result proves a miss.
            pass_review_status = "missed_hit"
        elif all_models_available:
            pass_review_status = "pass_correct"
        else:
            # No available model hit, but missing model data prevents a correct-pass claim.
            pass_review_status = "pending_missing_models"
        evidence["model_hit_results"] = model_hit_results
        evidence["hit_models"] = hit_models
        evidence["available_models"] = available_models
        evidence["pass_review_status"] = pass_review_status
        evidence["pass_review_rule"] = "1モデル以上の保存買い目が的中→見送り失敗／4モデル完備かつ的中なし→見送り正解／一部不足かつ的中なし→判定保留"
        records.append({"race_date":row[0],"venue_code":row[1],"race_no":row[2],
            "verdict":row[3],"saved_stake_tier":(str(row[8]).strip() if row[8] is not None and str(row[8]).strip() else None),
            "reasons":reasons,"evidence":evidence,"created_at":row[6],
            "result_confirmed":len(finish)>=3,"finish_order":finish[:6] if len(finish)>=3 else None,
            "trifecta_payout":trifecta_payout})
    return {"available":True,"records":records,"count":len(records)}

@app.get("/api/verification/model-comparison")
def model_race_comparison(date: str | None = Query(default=None, pattern=r"^\d{8}$"),
                          date_from: str | None = Query(default=None, pattern=r"^\d{8}$"),
                          date_to: str | None = Query(default=None, pattern=r"^\d{8}$"),
                          limit: int = Query(default=10000, ge=1, le=10000)):
    if date and (date_from or date_to):
        raise HTTPException(status_code=422, detail="dateとdate_from/date_toは同時に指定できません。")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="date_fromはdate_to以前の日付にしてください。")
    # Read-only storage diagnostic: inspect the exact DB used by this staging app.
    if date:
        diagnostic = {"date": date, "backend": getattr(provider, "_db_backend", "unknown"),
                      "available": getattr(provider, "_db_available", None), "tables": {}}
        try:
            with provider._db_connect() as db:
                for table in ("race_predictions", "race_evaluations", "race_results",
                              "race_scenario_predictions", "race_scenario_evaluations",
                              "model_race_predictions"):
                    try:
                        row = db.execute(f"SELECT COUNT(*) FROM {table} WHERE race_date=?", (date,)).fetchone()
                        diagnostic["tables"][table] = {"exists": True, "count": int(row[0] or 0)}
                    except Exception as exc:
                        diagnostic["tables"][table] = {"exists": False, "error": type(exc).__name__}
                try:
                    rows = db.execute("SELECT model_key, COUNT(*) FROM model_race_predictions WHERE race_date=? GROUP BY model_key", (date,)).fetchall()
                    diagnostic["model_keys"] = {str(row[0]): int(row[1]) for row in rows}
                except Exception:
                    diagnostic["model_keys"] = {}
        except Exception as exc:
            diagnostic["database_error"] = type(exc).__name__
        print("MODEL_STORAGE_DIAGNOSTIC " + __import__("json").dumps(diagnostic, ensure_ascii=False))
    # Emit JSON with non-ASCII characters escaped so Japanese labels remain
    # intact even when an intermediary incorrectly decodes UTF-8 response bytes.
    comparison = provider.get_model_race_comparison(date, limit, date_from, date_to)
    return Response(
        content=json.dumps(comparison, ensure_ascii=True, separators=(",", ":")),
        media_type="application/json; charset=utf-8",
    )




@app.get("/api/verification/new-ai-weight-simulation")
def new_ai_weight_simulation(
    date_from: str | None = Query(default=None, pattern=r"^\d{8}$"),
    date_to: str | None = Query(default=None, pattern=r"^\d{8}$"),
    st_weight_percent: float = Query(default=14.45, ge=0, le=50),
):
    """Read-only shadow simulation: reweight saved independent new_ai_v2 percentiles."""
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="開始日は終了日以前にしてください。")
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="履歴DBに接続できません。")
    clauses = ["p.model_key='new_ai_v2'"]
    params = []
    if date_from:
        clauses.append("p.race_date>=?")
        params.append(date_from)
    if date_to:
        clauses.append("p.race_date<=?")
        params.append(date_to)
    where = " AND ".join(clauses)
    try:
        with provider._db_connect() as db:
            saved_rows = db.execute(
                "SELECT ranking_json FROM model_race_predictions p WHERE " + where,
                tuple(params),
            ).fetchall()
            evaluated_rows = db.execute(
                """SELECT p.race_date,p.venue_code,p.race_no,p.heads_json,p.ranking_json,r.result_json
                   FROM model_race_predictions p
                   JOIN race_results r ON r.race_date=p.race_date
                     AND r.venue_code=p.venue_code AND r.race_no=p.race_no
                   WHERE """ + where + " ORDER BY p.race_date,p.venue_code,p.race_no",
                tuple(params),
            ).fetchall()
    except Exception as exc:
        logger.exception("NEW_AI_WEIGHT_SIMULATION_READ_FAILED")
        raise HTTPException(status_code=503, detail="配点検証データを読み込めませんでした。") from exc

    def parse_order(raw):
        try:
            result = json.loads(raw or "{}")
            order = result.get("finish_order") or result.get("actual_order") or result.get("order") or []
            if not order and isinstance(result.get("racers"), dict):
                ranked = []
                for boat_key, racer in result["racers"].items():
                    if isinstance(racer, dict):
                        ranked.append((int(racer.get("place_number") or 99), int(boat_key)))
                order = [boat for _, boat in sorted(ranked)]
            if order and isinstance(order[0], list):
                order = [item[0] for item in order]
            values = [int(item) for item in order if str(item).isdigit()]
            return values if len(values) == 6 and set(values) == set(range(1, 7)) else None
        except (TypeError, ValueError, AttributeError, json.JSONDecodeError):
            return None

    st_boats = 0
    total_boats = 0
    complete_races = 0
    partial_races = 0
    foul_boats = 0
    valid_saved_races = 0
    for (ranking_raw,) in saved_rows:
        try:
            ranking = json.loads(ranking_raw or "[]")
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(ranking, list) or len(ranking) != 6:
            continue
        if not all(isinstance(item, dict) and item.get("new_ai_version") == "independent_v2" for item in ranking):
            continue
        valid_saved_races += 1
        race_st = 0
        for item in ranking:
            breakdown = item.get("score_breakdown") or {}
            st = breakdown.get("start_timing") or {}
            total_boats += 1
            if st.get("available") and st.get("raw") is not None:
                st_boats += 1
                race_st += 1
                if st.get("foul"):
                    foul_boats += 1
        if race_st == 6:
            complete_races += 1
        elif race_st:
            partial_races += 1

    baseline = {"evaluated": 0, "head_hits": 0, "candidate_hits": 0}
    simulated = {"evaluated": 0, "head_hits": 0, "candidate_hits": 0}
    current_st_weights = []
    for row in evaluated_rows:
        _, _, _, heads_raw, ranking_raw, result_raw = row
        try:
            ranking = json.loads(ranking_raw or "[]")
            heads = json.loads(heads_raw or "[]")
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        actual = parse_order(result_raw)
        if not actual or not isinstance(ranking, list) or len(ranking) != 6:
            continue
        if not all(isinstance(item, dict) and item.get("new_ai_version") == "independent_v2" for item in ranking):
            continue
        winner = actual[0]
        baseline_order = [int(item.get("boat")) for item in sorted(
            ranking, key=lambda item: (-float(item.get("score") or 0), int(item.get("boat") or 0))
        )]
        current_st = []
        other_weight = []
        valid_breakdown = True
        for item in ranking:
            breakdown = item.get("score_breakdown") or {}
            st_part = breakdown.get("start_timing") or {}
            if "percentile" not in st_part or "weight" not in st_part:
                valid_breakdown = False
                break
            current_st.append(float(st_part.get("weight") or 0))
            other_weight.append(sum(
                float(part.get("weight") or 0)
                for name, part in breakdown.items()
                if name != "start_timing" and isinstance(part, dict)
                and part.get("percentile") is not None and part.get("weight") is not None
            ))
        if not valid_breakdown:
            continue
        base_st = sum(current_st) / len(current_st)
        base_other = sum(other_weight) / len(other_weight)
        if base_st <= 0 or base_other <= 0:
            continue
        target_st = float(st_weight_percent) / 100.0
        scale_other = (1.0 - target_st) / base_other
        candidate_scores = []
        for item in ranking:
            breakdown = item.get("score_breakdown") or {}
            score = 0.0
            for name, part in breakdown.items():
                if not isinstance(part, dict) or part.get("percentile") is None:
                    continue
                pct = float(part["percentile"])
                weight = float(part.get("weight") or 0)
                new_weight = target_st if name == "start_timing" else weight * scale_other
                score += pct * new_weight
            candidate_scores.append((int(item["boat"]), score))
        candidate_order = [boat for boat, _ in sorted(candidate_scores, key=lambda pair: (-pair[1], pair[0]))]
        try:
            saved_heads = [int(value) for value in heads if str(value).isdigit()]
        except (TypeError, ValueError):
            saved_heads = []
        if not saved_heads:
            saved_heads = baseline_order[:2]
        baseline["evaluated"] += 1
        baseline["head_hits"] += int(baseline_order[0] == winner)
        baseline["candidate_hits"] += int(winner in baseline_order[:2])
        simulated["evaluated"] += 1
        simulated["head_hits"] += int(candidate_order[0] == winner)
        simulated["candidate_hits"] += int(winner in candidate_order[:2])
        current_st_weights.append(base_st)

    def rates(stat):
        count = stat["evaluated"]
        return {
            **stat,
            "head_hit_rate": round(stat["head_hits"] / count * 100, 2) if count else None,
            "head_candidate_hit_rate": round(stat["candidate_hits"] / count * 100, 2) if count else None,
        }

    current_st_weight = round(sum(current_st_weights) / len(current_st_weights) * 100, 2) if current_st_weights else 14.45
    return {
        "available": True,
        "date_from": date_from,
        "date_to": date_to,
        "st_weight_percent": round(float(st_weight_percent), 2),
        "current_st_weight_percent": current_st_weight,
        "saved_races": valid_saved_races,
        "st_coverage": {
            "boats_with_st": st_boats,
            "boat_records": total_boats,
            "boat_coverage_percent": round(st_boats / total_boats * 100, 2) if total_boats else None,
            "complete_six_boat_races": complete_races,
            "partial_st_races": partial_races,
            "foul_st_boats": foul_boats,
        },
        "baseline": rates(baseline),
        "simulated": rates(simulated),
        "note": "読み取り専用。保存済みnew_ai_v2の艇別パーセンタイルを再加重した影響試算です。実AIの配点・予想・DBは変更しません。ST取得率の分母は保存済み独立予想の6艇データであり、取得試行全体に対する保存成功率ではありません。",
    }


@app.get("/api/verification/model-comparison/races")
def list_four_model_saved_races(date: str | None = Query(default=None, pattern=r"^\d{8}$"),
                                date_from: str | None = Query(default=None, pattern=r"^\d{8}$"),
                                date_to: str | None = Query(default=None, pattern=r"^\d{8}$"),
                                limit: int = Query(default=5000, ge=1, le=5000)):
    """List only races with independently saved forecasts from all four models."""
    if date and (date_from or date_to):
        raise HTTPException(status_code=422, detail="dateとdate_from/date_toは同時に指定できません。")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="date_fromはdate_to以前の日付にしてください。")
    if not getattr(provider, "_db_available", False):
        return {"available": False, "races": [], "count": 0, "error": "database_unavailable"}
    clauses = []
    params = []
    if date:
        clauses.append("race_date=?")
        params.append(date)
    else:
        if date_from:
            clauses.append("race_date>=?")
            params.append(date_from)
        if date_to:
            clauses.append("race_date<=?")
            params.append(date_to)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = (
        "SELECT race_date, venue_code, race_no, COUNT(DISTINCT model_key) AS model_count "
        "FROM model_race_predictions " + where +
        " GROUP BY race_date, venue_code, race_no "
        "HAVING COUNT(DISTINCT CASE WHEN model_key IN "
        "('new_ai_v2','legacy_ai','rideside','krestiva_character') THEN model_key END)=4 "
        "ORDER BY race_date DESC, CAST(venue_code AS INTEGER), race_no LIMIT ?"
    )
    try:
        with provider._db_connect() as db:
            rows = db.execute(sql, tuple(params + [limit])).fetchall()
        races = [{
            "race_date": str(row[0]), "venue_code": str(row[1]),
            "race_no": int(row[2]), "model_count": int(row[3] or 0)
        } for row in rows]
        # Report excluded partial-model races separately; never synthesize missing forecasts.
        coverage_sql = (
            "SELECT COUNT(*), "
            "SUM(CASE WHEN model_count=4 THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN model_count BETWEEN 1 AND 3 THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN model_count BETWEEN 1 AND 3 AND has_new=0 THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN model_count BETWEEN 1 AND 3 AND has_legacy=0 THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN model_count BETWEEN 1 AND 3 AND has_rideside=0 THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN model_count BETWEEN 1 AND 3 AND has_character=0 THEN 1 ELSE 0 END) "
            "FROM (SELECT race_date,venue_code,race_no,"
            "COUNT(DISTINCT CASE WHEN model_key IN ('new_ai_v2','legacy_ai','rideside','krestiva_character') THEN model_key END) AS model_count,"
            "MAX(CASE WHEN model_key='new_ai_v2' THEN 1 ELSE 0 END) AS has_new,"
            "MAX(CASE WHEN model_key='legacy_ai' THEN 1 ELSE 0 END) AS has_legacy,"
            "MAX(CASE WHEN model_key='rideside' THEN 1 ELSE 0 END) AS has_rideside,"
            "MAX(CASE WHEN model_key='krestiva_character' THEN 1 ELSE 0 END) AS has_character "
            "FROM model_race_predictions " + where +
            " GROUP BY race_date,venue_code,race_no)"
        )
        with provider._db_connect() as db:
            coverage_row = db.execute(coverage_sql, tuple(params)).fetchone()
        coverage = {
            "total_races": int((coverage_row[0] if coverage_row else 0) or 0),
            "four_model_races": int((coverage_row[1] if coverage_row else 0) or 0),
            "partial_races": int((coverage_row[2] if coverage_row else 0) or 0),
            "missing_by_model": {
                "new_ai_v2": int((coverage_row[3] if coverage_row else 0) or 0),
                "legacy_ai": int((coverage_row[4] if coverage_row else 0) or 0),
                "rideside": int((coverage_row[5] if coverage_row else 0) or 0),
                "krestiva_character": int((coverage_row[6] if coverage_row else 0) or 0),
            },
        }
        return {"available": True, "races": races, "count": len(races), "coverage": coverage}
    except Exception as exc:
        logger.exception("FOUR_MODEL_SAVED_RACES_LIST_FAILED")
        return {"available": False, "races": [], "count": 0, "error": type(exc).__name__}


@app.post("/api/verification/model-race/generate/{race_date}/{venue}/{race_no}")
async def generate_new_ai_model_race_prediction(race_date: str, venue: str, race_no: int):
    """Explicitly generate and independently save the course-history model when evidence is complete."""
    if not re.fullmatch(r"\d{8}", str(race_date or "")):
        raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。")
    if not str(venue).isdigit() or int(venue) not in range(1, 25) or race_no not in range(1, 13):
        raise HTTPException(status_code=422, detail="競艇場またはレース番号が正しくありません。")
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="データベースを利用できません。")
    required_keys = {"new_ai_v2", "legacy_ai", "rideside", "krestiva_character"}
    existing_keys = set()
    active_stage = "archive_lookup"
    generation_started = time.monotonic()
    try:
        _stage_started = time.monotonic()
        logger.warning("NEW_AI_GENERATION_STAGE_BEGIN stage=archive_lookup date=%s venue=%s race=%s",
                       race_date, venue, race_no)
        with provider._db_connect() as db:
            existing_rows = db.execute(
                "SELECT model_key FROM model_race_predictions WHERE race_date=? AND venue_code=? AND race_no=?",
                (race_date, str(int(venue)), int(race_no))
            ).fetchall()
        logger.warning("NEW_AI_GENERATION_STAGE_DONE stage=archive_lookup date=%s venue=%s race=%s elapsed_ms=%s rows=%s",
                       race_date, venue, race_no, round((time.monotonic() - _stage_started) * 1000),
                       len(existing_rows))
        raw_existing_keys = {str(row[0]) for row in existing_rows}
        required_keys = {"new_ai_v2", "legacy_ai", "rideside", "krestiva_character"}
        existing_keys = set()
        for model_key in required_keys:
            if model_key in raw_existing_keys:
                active_stage = "ticket_verify:" + model_key
                _ticket_check_started = time.monotonic()
                logger.warning("NEW_AI_GENERATION_STAGE_BEGIN stage=ticket_verify model=%s venue=%s race=%s",
                               model_key, venue, race_no)
                has_tickets = await asyncio.wait_for(
                    asyncio.to_thread(_saved_model_prediction_has_tickets, race_date, int(venue), race_no, model_key),
                    timeout=12
                )
                logger.warning("NEW_AI_GENERATION_STAGE_DONE stage=ticket_verify model=%s venue=%s race=%s elapsed_ms=%s valid=%s",
                               model_key, venue, race_no,
                               round((time.monotonic() - _ticket_check_started) * 1000), bool(has_tickets))
            else:
                has_tickets = False
            if has_tickets:
                existing_keys.add(model_key)
                active_stage = "existing_status_record:" + model_key
                _status_started = time.monotonic()
                logger.warning("NEW_AI_GENERATION_STAGE_BEGIN stage=existing_status_record model=%s date=%s venue=%s race=%s",
                            model_key, race_date, venue, race_no)
                await asyncio.to_thread(
                    _record_model_prediction_save_status, race_date, int(venue), race_no,
                    model_key, "saved", "既存の独立保存アーカイブ（6艇順位・有効買い目）を確認",
                    {"archive_verified": True, "source": "missing_model_recovery"}
                )
                logger.warning("NEW_AI_GENERATION_STAGE_DONE stage=existing_status_record model=%s date=%s venue=%s race=%s elapsed_ms=%s",
                            model_key, race_date, venue, race_no,
                            round((time.monotonic() - _status_started) * 1000))
        if required_keys.issubset(existing_keys):
            return {"saved": True, "already_saved": True, "model_key": "new_ai_v2"}
        scratched_boats = await asyncio.to_thread(
            _official_scratched_boats, race_date, int(venue), int(race_no)
        )
        if scratched_boats is None:
            scratched_boats = await _fetch_live_official_scratched_boats(
                race_date, int(venue), int(race_no)
            )
        if scratched_boats is None:
            logger.warning("NEW_AI_GENERATION_SKIPPED_SCRATCH_STATUS_UNKNOWN date=%s venue=%s race=%s",
                           race_date, venue, race_no)
            raise HTTPException(
                status_code=503,
                detail="公式欠場情報を確認できないため、安全のためAI予想を生成しません。オッズ情報を再取得してからお試しください。",
            )
        if scratched_boats:
            logger.warning("NEW_AI_GENERATION_SKIPPED_OFFICIAL_SCRATCH date=%s venue=%s race=%s boats=%s",
                           race_date, venue, race_no, scratched_boats)
            raise HTTPException(
                status_code=409,
                detail=f"公式欠場艇があるため6艇前提のAI予想を生成しません（欠場艇: {scratched_boats}）。",
            )
        # Historical backfill path: reuse only the exact feature snapshot saved
        # with the original unified prediction. Never refresh live race data for a
        # past race and never infer exhibition/ST/course values that were absent.
        if race_date < datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d"):
            with provider._db_connect() as db:
                evidence_row = db.execute(
                    "SELECT feature_evidence_json FROM race_predictions "
                    "WHERE race_date=? AND venue_code=? AND race_no=?",
                    (race_date, str(int(venue)), int(race_no))
                ).fetchone()
            evidence = {}
            try:
                evidence = json.loads((evidence_row[0] if evidence_row else None) or "{}")
            except (TypeError, ValueError):
                evidence = {}
            if isinstance(evidence, dict) and all(
                str(n) in evidence and isinstance(evidence[str(n)], dict)
                and isinstance(evidence[str(n)].get("features"), dict)
                for n in range(1, 7)
            ):
                # Never coerce absent historical evidence to zero: that would turn
                # unknown values into apparently real performance signals.
                required_features = (
                    "racer_win_rate", "local_win_rate", "motor_win_rate",
                    "boat_win_rate", "course_win_rate", "exhibition_time",
                    "start_timing", "course_number",
                )
                missing_by_boat = {}
                saved_boats = []
                for n in range(1, 7):
                    item = evidence[str(n)]
                    features = dict(item.get("features") or {})
                    missing = [name for name in required_features if features.get(name) is None]
                    if missing:
                        missing_by_boat[str(n)] = missing
                        continue
                    payload = {
                        "boat": n,
                        "racer": str(item.get("racer") or ""),
                        "racer_number": item.get("racer_number"),
                        **features,
                    }
                    saved_boats.append(Boat.model_validate(payload))
                if missing_by_boat:
                    reason = "保存済み過去データに必要な展示・ST・選手指標が不足"
                    for model_key in required_keys - existing_keys:
                        await asyncio.to_thread(
                            _record_model_prediction_save_status, race_date, int(venue), race_no,
                            model_key, "generation_failed", reason,
                            {"historical_feature_replay": True, "missing_by_boat": missing_by_boat}
                        )
                    logger.info(
                        "HISTORICAL_FEATURE_BACKFILL_SKIPPED date=%s venue=%s race=%s missing_by_boat=%s",
                        race_date, venue, race_no, json.dumps(missing_by_boat, ensure_ascii=False, sort_keys=True)
                    )
                    return {
                        "saved": False, "skipped": True, "reason": "historical_features_incomplete",
                        "missing_by_boat": missing_by_boat, "race_date": race_date,
                        "venue_code": str(int(venue)), "race_no": race_no,
                    }
                snapshot = await asyncio.to_thread(_load_boaters_ai_snapshot, race_date, str(int(venue)), race_no)
                events = (snapshot or {}).get("events") or []
                legacy_ranking = rank_boats(saved_boats)
                new_ranking = rank_new_ai_boats(saved_boats, events)
                character_ranking = rank_krestiva_character_boats(saved_boats, events)
                rideside_ranking = rank_rideside_boats(saved_boats, events)
                if all(len(x) == 6 for x in (legacy_ranking, new_ranking, character_ranking, rideside_ranking)):
                    missing_inputs = []
                    for name in ("entry_course_top3_rate", "entry_course_average_st", "entry_course_start_order"):
                        if not all(getattr(b, name, None) is not None for b in saved_boats):
                            missing_inputs.append(name)
                    source = "historical_saved_feature_backfill_v2;missing=" + (
                        ",".join(missing_inputs) if missing_inputs else "none"
                    )
                    model_specs = (
                        ("legacy_ai", legacy_ranking, candidate_tickets([int(x["boat"]) for x in legacy_ranking[:2]]), "legacy"),
                        ("new_ai_v2", new_ranking, candidate_tickets([int(x["boat"]) for x in new_ranking[:2]]), "new"),
                        ("krestiva_character", character_ranking, krestiva_character_tickets(character_ranking), "character"),
                        ("rideside", rideside_ranking, independent_rideside_tickets(rideside_ranking), "rideside"),
                    )
                    saved_keys = []
                    for model_key, ranking, tickets, label in model_specs:
                        if model_key in existing_keys:
                            continue
                        heads = [int(x["boat"]) for x in ranking[:2]]
                        ok = await asyncio.to_thread(
                            provider.save_model_race_prediction, race_date, str(int(venue)), race_no,
                            model_key, heads, ranking, tickets, None, source + ":" + label,
                            preserve_existing=True
                        )
                        verified = bool(ok) and await asyncio.to_thread(
                            _saved_model_prediction_has_tickets, race_date, int(venue), race_no, model_key
                        )
                        await asyncio.to_thread(
                            _record_model_prediction_save_status, race_date, int(venue), race_no,
                            model_key, "saved" if verified else "save_failed",
                            "過去保存済みデータからの独立再構成を確認" if verified else "保存後の6艇順位・有効買い目を確認できません",
                            {"historical_feature_replay": True, "archive_verified": verified, "source": source}
                        )
                        if verified:
                            saved_keys.append(model_key)
                    logger.info(
                        "HISTORICAL_FEATURE_BACKFILL date=%s venue=%s race=%s saved=%s missing_inputs=%s",
                        race_date, venue, race_no, ",".join(saved_keys), ",".join(missing_inputs)
                    )
                    return {
                        "saved": bool(saved_keys), "already_saved": not bool(saved_keys),
                        "historical_backfill": True, "saved_models": saved_keys,
                        "missing_inputs": missing_inputs, "race_date": race_date,
                        "venue_code": str(int(venue)), "race_no": race_no,
                    }
        logger.warning("NEW_AI_GENERATION_STAGE_DONE stage=existing_archive_checks date=%s venue=%s race=%s existing_models=%s",
                    race_date, venue, race_no, ",".join(sorted(existing_keys)))
        active_stage = "race_bundle"
        _stage_started = time.monotonic()
        logger.warning("NEW_AI_GENERATION_STAGE_BEGIN stage=race_bundle date=%s venue=%s race=%s",
                    race_date, venue, race_no)
        bundle = await provider.get_race_bundle(str(int(venue)), race_no, race_date=race_date, force_refresh=True)
        logger.warning("NEW_AI_GENERATION_STAGE_DONE stage=race_bundle date=%s venue=%s race=%s elapsed_ms=%s",
                    race_date, venue, race_no, round((time.monotonic() - _stage_started) * 1000))
        raw_race = (bundle or {}).get("race") if isinstance(bundle, dict) else None
        if not isinstance(raw_race, dict):
            raise HTTPException(status_code=409, detail="出走表を取得できません。")
        raw_race["race_date"] = race_date
        race = Race.model_validate(raw_race)
        preview = (bundle or {}).get("preview") or {}
        if not preview.get("available"):
            raise HTTPException(status_code=409, detail="展示・ST情報がまだ公開されていません。")
        active_stage = "official_course_history"
        _stage_started = time.monotonic()
        logger.warning("NEW_AI_GENERATION_STAGE_BEGIN stage=official_course_history date=%s venue=%s race=%s",
                    race_date, venue, race_no)
        await _ensure_official_course_history(race)
        logger.warning("NEW_AI_GENERATION_STAGE_DONE stage=official_course_history date=%s venue=%s race=%s elapsed_ms=%s complete=%s",
                    race_date, venue, race_no, round((time.monotonic() - _stage_started) * 1000),
                    _course_history_evidence_complete(race))
        if not _course_history_evidence_complete(race):
            diagnostic = _course_history_diagnostic(race)
            logger.warning(
                "NEW_AI_COURSE_HISTORY_DIAGNOSTIC date=%s venue=%s race=%s details=%s",
                race_date, venue, race_no,
                __import__("json").dumps(diagnostic, ensure_ascii=False, separators=(",", ":"))
            )
            raise HTTPException(status_code=409, detail="6艇分の公式コース履歴データがそろっていません。")
        active_stage = "boaters_snapshot"
        _stage_started = time.monotonic()
        logger.warning("NEW_AI_GENERATION_STAGE_BEGIN stage=boaters_snapshot date=%s venue=%s race=%s",
                       race_date, venue, race_no)
        snapshot, _ = await asyncio.wait_for(
            asyncio.to_thread(_boaters_escape_snapshot_for_race, race),
            timeout=10.0
        )
        logger.warning("NEW_AI_GENERATION_STAGE_DONE stage=boaters_snapshot date=%s venue=%s race=%s elapsed_ms=%s available=%s",
                       race_date, venue, race_no, round((time.monotonic() - _stage_started) * 1000),
                       bool(snapshot))
        active_stage = "model_ranking"
        _stage_started = time.monotonic()
        logger.warning("NEW_AI_GENERATION_STAGE_BEGIN stage=model_ranking date=%s venue=%s race=%s",
                       race_date, venue, race_no)
        legacy_ranking = rank_boats(race.boats)
        new_ranking = rank_new_ai_boats(race.boats, (snapshot or {}).get("events") or [])
        character_ranking = rank_krestiva_character_boats(race.boats, (snapshot or {}).get("events") or [])
        rideside_ranking = rank_rideside_boats(race.boats, (snapshot or {}).get("events") or [])
        logger.warning("NEW_AI_GENERATION_STAGE_DONE stage=model_ranking date=%s venue=%s race=%s elapsed_ms=%s legacy=%s new=%s character=%s rideside=%s",
                       race_date, venue, race_no, round((time.monotonic() - _stage_started) * 1000),
                       len(legacy_ranking), len(new_ranking), len(character_ranking), len(rideside_ranking))
        if len(new_ranking) != 6 or len(character_ranking) != 6 or len(rideside_ranking) != 6:
            raise HTTPException(status_code=409, detail="独立モデルの順位を計算できません。")
        _attach_course_history_provenance(race, new_ranking)
        legacy_heads = [int(row["boat"]) for row in legacy_ranking[:2]]
        new_heads = [int(row["boat"]) for row in new_ranking[:2]]
        character_heads = [int(row["boat"]) for row in character_ranking[:2]]
        rideside_heads = [int(row["boat"]) for row in rideside_ranking[:2]]
        active_stage = "model_save"
        _stage_started = time.monotonic()
        logger.warning("NEW_AI_GENERATION_STAGE_BEGIN stage=model_save date=%s venue=%s race=%s",
                       race_date, venue, race_no)
        legacy_saved = await asyncio.to_thread(
            provider.save_model_race_prediction, race_date, str(int(venue)), race_no,
            "legacy_ai", legacy_heads, legacy_ranking, candidate_tickets(legacy_heads),
            None, "manual_legacy_base_ranker", preserve_existing=True
        )
        saved = await asyncio.to_thread(provider.save_model_race_prediction, race_date, str(int(venue)), race_no, "new_ai_v2", new_heads, new_ranking, candidate_tickets(new_heads), None, "manual_independent_new_ai_v2", preserve_existing=True)
        character_saved = await asyncio.to_thread(provider.save_model_race_prediction, race_date, str(int(venue)), race_no, "krestiva_character", character_heads, character_ranking, krestiva_character_tickets(character_ranking), None, "manual_krestiva_character_v2", preserve_existing=True)
        rideside_saved = await asyncio.to_thread(
            provider.save_model_race_prediction, race_date, str(int(venue)), race_no,
            "rideside", rideside_heads, rideside_ranking, independent_rideside_tickets(rideside_ranking),
            None, "manual_independent_rideside_v1", preserve_existing=True
        )
        save_results = (
            ("legacy_ai", legacy_saved), ("new_ai_v2", saved),
            ("krestiva_character", character_saved), ("rideside", rideside_saved),
        )
        logger.warning("NEW_AI_GENERATION_STAGE_DONE stage=model_save date=%s venue=%s race=%s elapsed_ms=%s results=%s",
                       race_date, venue, race_no, round((time.monotonic() - _stage_started) * 1000),
                       ",".join(f"{key}:{bool(ok)}" for key, ok in save_results))
        active_stage = "save_verify"
        _stage_started = time.monotonic()
        logger.warning("NEW_AI_GENERATION_STAGE_BEGIN stage=save_verify date=%s venue=%s race=%s",
                       race_date, venue, race_no)
        for model_key, save_ok in save_results:
            verified = bool(save_ok) and await asyncio.to_thread(
                _saved_model_prediction_has_tickets, race_date, int(venue), race_no, model_key
            )
            await asyncio.to_thread(
                _record_model_prediction_save_status, race_date, int(venue), race_no,
                model_key, "saved" if verified else "save_failed",
                "独立予想の保存と有効買い目を確認済み" if verified else "保存後の6艇順位・有効買い目を確認できません",
                {"archive_verified": verified, "source": "on_demand_four_model_generation"}
            )
        all_saved_verified = True
        for key, ok in save_results:
            if not bool(ok) or not await asyncio.to_thread(
                _saved_model_prediction_has_tickets, race_date, int(venue), race_no, key
            ):
                all_saved_verified = False
        logger.warning("NEW_AI_GENERATION_STAGE_DONE stage=save_verify date=%s venue=%s race=%s elapsed_ms=%s verified=%s",
                       race_date, venue, race_no, round((time.monotonic() - _stage_started) * 1000),
                       bool(all_saved_verified))
        if not all_saved_verified:
            raise HTTPException(status_code=503, detail="4モデルの保存確認に失敗しました。保存状況を記録しました。")
        logger.info("NEW_AI_V2_ON_DEMAND_SAVED date=%s venue=%s race=%s tickets=%s",
                    race_date, venue, race_no, len(candidate_tickets(new_heads)))
        return {"saved": True, "already_saved": False, "model_key": "new_ai_v2",
                "race_date": race_date, "venue_code": str(int(venue)),
                "race_no": race_no, "heads": new_heads, "character_heads": character_heads, "rideside_heads": rideside_heads, "ticket_count": len(candidate_tickets(new_heads)), "legacy_heads": legacy_heads, "legacy_saved": legacy_saved, "character_saved": character_saved, "rideside_saved": rideside_saved}
    except asyncio.CancelledError:
        logger.warning("NEW_AI_GENERATION_CANCELLED date=%s venue=%s race=%s stage=%s elapsed_ms=%s",
                       race_date, venue, race_no, active_stage,
                       round((time.monotonic() - generation_started) * 1000))
        raise
    except HTTPException as exc:
        detail = str(exc.detail or "生成条件を満たしていません")
        state = (
            "waiting_preview" if "展示・ST情報" in detail or "出走表" in detail
            else "waiting_course_history" if "公式コース履歴" in detail
            else "generation_failed"
        )
        for model_key in required_keys:
            if model_key not in existing_keys:
                await asyncio.to_thread(
                    _record_model_prediction_save_status, race_date, int(venue), race_no,
                    model_key, state, detail
                )
        raise
    except Exception as exc:
        logger.exception("NEW_AI_V2_ON_DEMAND_GENERATION_FAILED")
        for model_key in required_keys:
            if model_key not in existing_keys:
                await asyncio.to_thread(
                    _record_model_prediction_save_status, race_date, int(venue), race_no,
                    model_key, "generation_failed", type(exc).__name__
                )
        raise HTTPException(status_code=500, detail="新AI予想の生成に失敗しました：" + type(exc).__name__)



# In-memory progress for the staging-only, evidence-gated bulk generator.
_NEW_AI_BULK_JOBS = {}

def _persist_new_ai_bulk_job(job):
    """Persist bulk-job state in staging PostgreSQL so status survives worker restarts."""
    if not getattr(provider, "_db_available", False):
        return
    try:
        with provider._db_connect() as db:
            db.execute(
                """INSERT INTO new_ai_bulk_jobs
                   (job_id,race_date,status,total,processed,saved,already_saved,skipped,failed,
                    current_json,targets_json,skip_reasons_json,skip_reason_counts_json,errors_json,
                    updated_at,started_at,finished_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, ?,?)
                   ON CONFLICT(job_id) DO UPDATE SET
                    status=excluded.status, processed=excluded.processed, saved=excluded.saved,
                    already_saved=excluded.already_saved, skipped=excluded.skipped, failed=excluded.failed,
                    current_json=excluded.current_json, skip_reasons_json=excluded.skip_reasons_json,
                    skip_reason_counts_json=excluded.skip_reason_counts_json, errors_json=excluded.errors_json,
                    updated_at=excluded.updated_at, started_at=COALESCE(new_ai_bulk_jobs.started_at,excluded.started_at),
                    finished_at=excluded.finished_at""",
                (job["job_id"], job["race_date"], job["status"], job["total"], job["processed"],
                 job["saved"], job["already_saved"], job["skipped"], job["failed"],
                 json.dumps(job.get("current"), ensure_ascii=False),
                 json.dumps(job.get("targets", []), ensure_ascii=False),
                 json.dumps(job.get("skip_reasons", []), ensure_ascii=False),
                 json.dumps(job.get("skip_reason_counts", {}), ensure_ascii=False),
                 json.dumps(job.get("errors", []), ensure_ascii=False),
                 datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(),
                 job.get("started_at"), job.get("finished_at"))
            )
    except Exception:
        logger.exception("NEW_AI_BULK_PERSIST_FAILED job=%s", job.get("job_id"))

_NEW_AI_WAITING_TASK = None
_NEW_AI_WAITING_STATUS = {
    "running": False, "date": None, "checked": 0, "saved": 0,
    "waiting_preview": 0, "waiting_history": 0, "last_check": None
}

def _official_scratched_boats_from_snapshot(snapshot):
    """Return scratch boats, [] when verified clear, or None when metadata is unknown."""
    if not isinstance(snapshot, dict):
        return None
    scratched = set()
    recognized = False
    for key in ("closing_scratched_boats", "live_scratched_boats", "scratched_boats"):
        if key not in snapshot or snapshot[key] is None:
            # Optional scratch metadata may be explicitly null when that phase
            # has not published a value; another valid official field can still
            # establish the scratch state.
            continue
        recognized = True
        values = snapshot[key]
        if not isinstance(values, (list, tuple, set)):
            return None
        for value in values:
            if isinstance(value, bool):
                return None
            try:
                boat_no = int(value)
            except (TypeError, ValueError):
                return None
            if not 1 <= boat_no <= 6:
                return None
            scratched.add(boat_no)
    if not recognized:
        return None
    return sorted(scratched)


def _official_scratch_snapshot_payload(payload):
    """Normalize PostgreSQL JSONB dicts and serialized JSON into a snapshot dict."""
    if isinstance(payload, dict):
        return payload
    if not isinstance(payload, (str, bytes, bytearray)) or not payload:
        return None
    try:
        parsed = json.loads(payload)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _official_scratched_boats(race_date, venue, race_no):
    """Read official scratch metadata; fail closed when the snapshot is unavailable."""
    try:
        snapshot = provider.get_odds_snapshot(str(race_date), int(venue), int(race_no))
    except Exception as exc:
        logger.warning("OFFICIAL_SCRATCH_SNAPSHOT_READ_FAILED date=%s venue=%s race=%s error=%s",
                       race_date, venue, race_no, type(exc).__name__)
        return None
    return _official_scratched_boats_from_snapshot(snapshot)


async def _fetch_live_official_scratched_boats(race_date, venue, race_no):
    """Resolve unknown today's scratch status only from a complete official 3T market."""
    today = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
    if str(race_date) != today:
        return None
    try:
        result = await fetch_candidate_trifecta_odds(
            str(venue), int(race_no), [1, 2, 3, 4, 5, 6],
            timeout=12.0, allow_official=True, allow_boaters=False, full_market=True,
        )
    except Exception as exc:
        logger.warning(
            "OFFICIAL_LIVE_SCRATCH_FETCH_FAILED date=%s venue=%s race=%s error=%s",
            race_date, venue, race_no, type(exc).__name__,
        )
        return None
    source = str(result.get("source") or "")
    if not source.startswith("BOAT RACE公式サイト"):
        logger.warning(
            "OFFICIAL_LIVE_SCRATCH_REJECTED_NON_OFFICIAL date=%s venue=%s race=%s source=%s",
            race_date, venue, race_no, source[:100],
        )
        return None
    return _official_scratched_boats_from_snapshot(result)


async def _supervise_new_ai_waiting_worker():
    """Reacquire the cross-instance lock and restart after any worker exit."""
    logger.warning("NEW_AI_WAITING_SUPERVISOR_STARTED retry_seconds=30")
    await supervise_worker(
        _run_new_ai_waiting_worker_guarded, retry_seconds=30, logger=logger
    )


async def _run_new_ai_waiting_worker_guarded():
    """Run one cross-process instance and stop if its lock connection is lost."""
    lock_key = 2027010101
    lock = await asyncio.to_thread(
        WorkerAdvisoryLock.acquire, getattr(provider, "_database_url", ""), lock_key
    )
    if lock is None:
        _NEW_AI_WAITING_STATUS.update({"running": False, "state": "already_running", "lock": "held_by_another_instance"})
        logger.warning("NEW_AI_WAITING_WORKER_LOCK_BUSY key=%s", lock_key)
        return
    owner_task = asyncio.current_task()
    async def monitor_lock():
        while True:
            await asyncio.sleep(15)
            healthy = await asyncio.to_thread(lock.check)
            if not healthy:
                logger.critical("NEW_AI_WAITING_WORKER_LOCK_LOST key=%s action=stop_worker", lock_key)
                if owner_task and not owner_task.done():
                    owner_task.cancel()
                return
    monitor_task = asyncio.create_task(monitor_lock())
    logger.warning("NEW_AI_WAITING_WORKER_LOCK_ACQUIRED key=%s backend=%s", lock_key, getattr(provider, "_db_backend", "unknown"))
    try:
        await _new_ai_waiting_worker()
    finally:
        monitor_task.cancel()
        try:
            await monitor_task
        except asyncio.CancelledError:
            pass
        await asyncio.to_thread(lock.close)
        logger.warning("NEW_AI_WAITING_WORKER_LOCK_RELEASED key=%s", lock_key)

async def _new_ai_waiting_worker():
    """Revisit today's unsaved races after publication; no manual bulk rerun required."""
    global _NEW_AI_WAITING_STATUS
    semaphore = asyncio.Semaphore(2)
    logger.warning("NEW_AI_WAITING_WORKER_ENTERED db_available=%s", bool(getattr(provider, "_db_available", False)))
    while True:
        try:
            now_jst = datetime.now(ZoneInfo("Asia/Tokyo"))
            if now_jst.hour >= 23 or now_jst.hour < 8:
                resume_date = now_jst.date() if now_jst.hour < 8 else now_jst.date() + timedelta(days=1)
                resume_at = datetime.combine(
                    resume_date, datetime.min.time().replace(hour=8),
                    tzinfo=ZoneInfo("Asia/Tokyo")
                )
                _NEW_AI_WAITING_STATUS = {
                    "running": False, "state": "paused_night",
                    "date": now_jst.strftime("%Y%m%d"),
                    "checked": 0, "saved": 0, "remaining": 0,
                    "waiting_preview": 0, "waiting_history": 0,
                    "timed_out": 0, "failed": 0,
                    "last_check": now_jst.isoformat(timespec="seconds"),
                    "resume_at": resume_at.isoformat(timespec="seconds")
                }
                logger.info(
                    "NEW_AI_WAITING_NIGHT_PAUSE now=%s resume_at=%s",
                    now_jst.isoformat(timespec="seconds"),
                    resume_at.isoformat(timespec="seconds")
                )
                await asyncio.sleep(max(60, (resume_at - now_jst).total_seconds()))
                continue

            race_date = now_jst.strftime("%Y%m%d")
            db_available = bool(getattr(provider, "_db_available", False))
            if not db_available:
                _NEW_AI_WAITING_STATUS = {
                    "running": False, "date": race_date, "checked": 0, "saved": 0,
                    "waiting_preview": 0, "waiting_history": 0, "last_check": None,
                    "state": "database_unavailable"
                }
                logger.error("NEW_AI_WAITING_DB_UNAVAILABLE date=%s provider_db_available=false retry_seconds=300", race_date)
                await asyncio.sleep(300)
                continue
            _NEW_AI_WAITING_STATUS = {
                "running": True, "state": "scanning", "date": race_date,
                "checked": 0, "saved": 0, "waiting_preview": 0, "waiting_history": 0,
                "last_check": datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
            }
            logger.warning("NEW_AI_WAITING_SCAN_BEGIN date=%s db_available=true", race_date)
            def load_targets():
                logger.warning("NEW_AI_WAITING_DB_CONNECT_BEGIN date=%s", race_date)
                with provider._db_connect() as db:
                    logger.warning("NEW_AI_WAITING_DB_CONNECTED date=%s", race_date)
                    rows = db.execute(
                        """SELECT p.venue_code, p.race_no, o.payload_json
                           FROM race_predictions p
                           LEFT JOIN race_odds_snapshots o
                             ON o.race_date=p.race_date
                            AND CAST(o.venue_code AS INTEGER)=CAST(p.venue_code AS INTEGER)
                            AND o.race_no=p.race_no
                           WHERE p.race_date=?
                             AND (
                               (SELECT COUNT(DISTINCT m.model_key) FROM model_race_predictions m
                                WHERE m.race_date=p.race_date AND m.venue_code=p.venue_code
                                  AND m.race_no=p.race_no
                                  AND m.model_key IN ('new_ai_v2','legacy_ai','rideside','krestiva_character')) < 4
                               OR EXISTS (
                                 SELECT 1 FROM model_prediction_save_status s
                                 WHERE s.race_date=p.race_date AND s.venue_code=p.venue_code
                                   AND s.race_no=p.race_no
                                   AND s.model_key IN ('new_ai_v2','legacy_ai','rideside','krestiva_character')
                                   AND LOWER(COALESCE(s.status, '')) <> 'saved'
                               )
                               OR EXISTS (
                                 SELECT 1 FROM model_race_predictions m
                                 WHERE m.race_date=p.race_date AND m.venue_code=p.venue_code
                                   AND m.race_no=p.race_no
                                   AND m.model_key IN ('new_ai_v2','legacy_ai','rideside','krestiva_character')
                                   AND NOT EXISTS (
                                     SELECT 1 FROM model_prediction_save_status s
                                     WHERE s.race_date=m.race_date AND s.venue_code=m.venue_code
                                       AND s.race_no=m.race_no AND s.model_key=m.model_key
                                   )
                               )
                             )
                           ORDER BY CAST(p.venue_code AS INTEGER), p.race_no""",
                        (race_date,)
                    ).fetchall()
                result = []
                scratch_skipped = 0
                for row in rows:
                    snapshot = _official_scratch_snapshot_payload(row[2])
                    scratched = _official_scratched_boats_from_snapshot(snapshot)
                    if scratched is None:
                        logger.info("NEW_AI_WAITING_RACE_RETAINED_FOR_OFFICIAL_SCRATCH_CHECK date=%s venue=%s race=%s",
                                    race_date, row[0], row[1])
                    if scratched:
                        scratch_skipped += 1
                        logger.info("NEW_AI_WAITING_RACE_SKIPPED_OFFICIAL_SCRATCH date=%s venue=%s race=%s boats=%s",
                                    race_date, row[0], row[1], scratched)
                        continue
                    result.append((str(row[0]), int(row[1])))
                logger.warning("NEW_AI_WAITING_DB_QUERY_DONE date=%s targets=%s scratch_skipped=%s",
                               race_date, len(result), scratch_skipped)
                return result
            targets = await asyncio.wait_for(asyncio.to_thread(load_targets), timeout=45)
            logger.warning("NEW_AI_WAITING_TARGETS_READY date=%s targets=%s", race_date, len(targets))
            saved = waiting_preview = waiting_history = checked = timed_out = failed = 0

            async def check_one(venue, race_no):
                nonlocal saved, waiting_preview, waiting_history, checked, timed_out, failed
                async with semaphore:
                    race_started = time.monotonic()
                    logger.warning("NEW_AI_WAITING_RACE_BEGIN venue=%s race=%s timeout_seconds=75", venue, race_no)
                    try:
                        result = await asyncio.wait_for(
                            generate_new_ai_model_race_prediction(race_date, venue, race_no),
                            timeout=75
                        )
                        if result.get("saved") and not result.get("already_saved"):
                            saved += 1
                        logger.info("NEW_AI_WAITING_RACE_DONE venue=%s race=%s saved=%s already_saved=%s",
                                    venue, race_no, bool(result.get("saved")), bool(result.get("already_saved")))
                    except asyncio.TimeoutError:
                        timed_out += 1
                        logger.warning("NEW_AI_WAITING_RACE_TIMEOUT venue=%s race=%s timeout_seconds=75 elapsed_ms=%s",
                                       venue, race_no, round((time.monotonic() - race_started) * 1000))
                    except asyncio.CancelledError:
                        logger.warning("NEW_AI_WAITING_RACE_CANCELLED venue=%s race=%s elapsed_ms=%s",
                                       venue, race_no, round((time.monotonic() - race_started) * 1000))
                        raise
                    except HTTPException as exc:
                        reason = str(exc.detail or "")
                        if "展示・ST情報がまだ公開" in reason:
                            waiting_preview += 1
                        elif "公式コース履歴データがそろっていません" in reason:
                            waiting_history += 1
                        else:
                            failed += 1
                            logger.warning("NEW_AI_WAITING_RACE_HTTP_ERROR venue=%s race=%s status=%s reason=%s",
                                           venue, race_no, exc.status_code, reason[:240])
                    except Exception:
                        failed += 1
                        logger.exception("NEW_AI_WAITING_CHECK_FAILED venue=%s race=%s", venue, race_no)
                    finally:
                        checked += 1

            # Limit each cycle to 12 races; rotate order by current 5-minute slot.
            if targets:
                offset = (int(datetime.now(ZoneInfo("Asia/Tokyo")).timestamp()) // 300 * 12) % len(targets)
                batch = (targets[offset:] + targets[:offset])[:12]
                await asyncio.gather(*(check_one(v, n) for v, n in batch))
            _NEW_AI_WAITING_STATUS = {
                "running": True, "state": "scanned", "date": race_date, "targets": len(targets),
                "checked": checked, "remaining": max(0, len(targets) - saved),
                "saved": saved, "waiting_preview": waiting_preview,
                "waiting_history": waiting_history, "timed_out": timed_out, "failed": failed,
                "last_check": datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
            }
            logger.info("NEW_AI_WAITING_SCAN date=%s targets=%s checked=%s saved=%s waiting_preview=%s waiting_history=%s timed_out=%s failed=%s",
                        race_date, len(targets), checked, saved, waiting_preview, waiting_history, timed_out, failed)
            await asyncio.sleep(300)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _NEW_AI_WAITING_STATUS = {
                "running": False, "state": "error", "date": datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d"),
                "checked": 0, "saved": 0, "waiting_preview": 0, "waiting_history": 0,
                "last_check": datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds"),
                "error": type(exc).__name__
            }
            logger.exception("NEW_AI_WAITING_WORKER_ERROR error=%s", type(exc).__name__)
            await asyncio.sleep(300)


async def _run_new_ai_bulk_job(job_id: str, race_date: str, targets: list):
    job = _NEW_AI_BULK_JOBS.get(job_id)
    if not job:
        return
    job["status"] = "running"
    job["started_at"] = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat()
    _persist_new_ai_bulk_job(job)
    # Three races can progress concurrently. Official racer-profile HTTP access
    # remains globally limited by the provider semaphore to protect the source.
    race_limit = asyncio.Semaphore(3)

    async def process_one(venue, race_no):
        async with race_limit:
            job["current"] = {"venue_code": venue, "race_no": race_no}
            logger.info("NEW_AI_BULK_RACE_START job=%s date=%s venue=%s race=%s",
                        job_id, race_date, venue, race_no)
            try:
                # A single missing/slow official profile must never block the whole batch.
                result = await asyncio.wait_for(
                    generate_new_ai_model_race_prediction(race_date, venue, race_no),
                    timeout=75
                )
                if result.get("saved") and not result.get("already_saved"):
                    job["saved"] += 1
                else:
                    job["already_saved"] += 1
            except asyncio.TimeoutError:
                job["failed"] += 1
                reason = "1レースの生成が75秒を超えたためタイムアウトしました"
                if len(job["errors"]) < 20:
                    job["errors"].append({"venue_code": venue, "race_no": race_no, "reason": reason})
                logger.warning("NEW_AI_BULK_RACE_TIMEOUT job=%s venue=%s race=%s",
                               job_id, venue, race_no)
            except HTTPException as exc:
                detail = str(exc.detail or "")
                if exc.status_code == 409:
                    job["skipped"] += 1
                    job["skip_reason_counts"][detail] = job["skip_reason_counts"].get(detail, 0) + 1
                    if len(job["skip_reasons"]) < 20:
                        job["skip_reasons"].append({"venue_code": venue, "race_no": race_no, "reason": detail})
                else:
                    job["failed"] += 1
                    if len(job["errors"]) < 20:
                        job["errors"].append({"venue_code": venue, "race_no": race_no, "reason": detail})
            except Exception as exc:
                job["failed"] += 1
                if len(job["errors"]) < 20:
                    job["errors"].append({"venue_code": venue, "race_no": race_no, "reason": type(exc).__name__})
                logger.exception("NEW_AI_BULK_RACE_FAILED job=%s venue=%s race=%s",
                                 job_id, venue, race_no)
            finally:
                job["processed"] += 1
                _persist_new_ai_bulk_job(job)
                logger.info("NEW_AI_BULK_RACE_DONE job=%s venue=%s race=%s processed=%s/%s saved=%s skipped=%s failed=%s",
                            job_id, venue, race_no, job["processed"], job["total"],
                            job["saved"], job["skipped"], job["failed"])

    await asyncio.gather(*(process_one(venue, race_no) for venue, race_no in targets))
    job["current"] = None
    job["status"] = "completed"
    job["finished_at"] = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat()
    _persist_new_ai_bulk_job(job)

async def _resume_interrupted_new_ai_bulk_jobs():
    """Resume queued/running bulk jobs after a Render process restart."""
    if not getattr(provider, "_db_available", False):
        logger.warning("NEW_AI_BULK_RESUME_SKIPPED database_unavailable")
        return
    try:
        def load_jobs():
            with provider._db_connect() as db:
                return db.execute(
                    """SELECT job_id,race_date,total,targets_json
                       FROM new_ai_bulk_jobs
                       WHERE status IN ('queued','running')
                       ORDER BY updated_at"""
                ).fetchall()
        rows = await asyncio.to_thread(load_jobs)
        if not rows:
            logger.info("NEW_AI_BULK_NO_INTERRUPTED_JOBS")
            return
        logger.warning("NEW_AI_BULK_RESUME_FOUND count=%s", len(rows))
        for row in rows:
            job_id, race_date, total, targets_raw = row
            try:
                targets = json.loads(targets_raw or "[]")
                targets = [(str(item[0]), int(item[1])) for item in targets
                           if isinstance(item, (list, tuple)) and len(item) == 2]
            except (TypeError, ValueError):
                logger.exception("NEW_AI_BULK_RESUME_TARGETS_INVALID job=%s", job_id)
                continue
            if not targets:
                logger.error("NEW_AI_BULK_RESUME_EMPTY_TARGETS job=%s", job_id)
                continue
            # Re-run the complete target list: the generator is idempotent for
            # already-saved model rows, so completed races are safely counted again.
            job = {
                "job_id": str(job_id), "race_date": str(race_date), "status": "queued",
                "total": int(total or len(targets)), "processed": 0, "saved": 0,
                "already_saved": 0, "skipped": 0, "failed": 0,
                "current": None, "targets": targets, "skip_reasons": [],
                "skip_reason_counts": {}, "errors": [], "started_at": None, "finished_at": None
            }
            _NEW_AI_BULK_JOBS[str(job_id)] = job
            _persist_new_ai_bulk_job(job)
            asyncio.create_task(_run_new_ai_bulk_job(str(job_id), str(race_date), targets))
            logger.warning("NEW_AI_BULK_RESUME_SCHEDULED job=%s date=%s targets=%s",
                           job_id, race_date, len(targets))
    except Exception:
        logger.exception("NEW_AI_BULK_RESUME_FAILED")


@app.on_event("startup")
async def resume_interrupted_new_ai_bulk_jobs():
    # Schedule recovery without delaying the ASGI startup handshake.
    asyncio.create_task(_resume_interrupted_new_ai_bulk_jobs())


@app.post("/api/verification/model-race/generate-missing/{race_date}")
async def start_new_ai_bulk_generation(race_date: str, background_tasks: BackgroundTasks):
    if not re.fullmatch(r"\d{8}", str(race_date or "")):
        raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。")
    try:
        datetime.strptime(race_date, "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="実在する日付を指定してください。") from exc
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="データベースを利用できません。")
    for existing in _NEW_AI_BULK_JOBS.values():
        if existing.get("race_date") == race_date and existing.get("status") == "running":
            return {"started": False, "already_running": True, "job_id": existing["job_id"]}
    try:
        with provider._db_connect() as db:
            rows = db.execute(
                """SELECT p.venue_code, p.race_no
                   FROM race_predictions p
                           WHERE p.race_date=?
                             AND (SELECT COUNT(DISTINCT m.model_key) FROM model_race_predictions m
                                  WHERE m.race_date=p.race_date AND m.venue_code=p.venue_code
                                    AND m.race_no=p.race_no
                                    AND m.model_key IN ('new_ai_v2','legacy_ai','rideside','krestiva_character')) < 4
                   ORDER BY CAST(p.venue_code AS INTEGER), p.race_no""",
                (race_date,)
            ).fetchall()
        targets = [(str(row[0]), int(row[1])) for row in rows]
    except Exception as exc:
        logger.exception("NEW_AI_BULK_TARGET_DISCOVERY_FAILED")
        raise HTTPException(status_code=503, detail="未保存レースの確認に失敗しました：" + type(exc).__name__)
    if not targets:
        return {"started": False, "already_complete": True, "total": 0}
    job_id = secrets.token_urlsafe(12)
    job = {
        "job_id": job_id, "race_date": race_date, "status": "queued",
        "total": len(targets), "processed": 0, "saved": 0,
        "already_saved": 0, "skipped": 0, "failed": 0,
        "current": None, "targets": targets, "skip_reasons": [],
        "skip_reason_counts": {}, "errors": [], "started_at": None, "finished_at": None
    }
    _NEW_AI_BULK_JOBS[job_id] = job
    _persist_new_ai_bulk_job(job)
    background_tasks.add_task(_run_new_ai_bulk_job, job_id, race_date, targets)
    return {"started": True, "job_id": job_id, "total": len(targets)}

@app.post("/api/verification/model-race/generate-one-missing/{race_date}")
async def start_new_ai_single_generation_test(race_date: str, background_tasks: BackgroundTasks):
    """Generate at most one missing new-AI race for a controlled staging test."""
    if not re.fullmatch(r"\d{8}", str(race_date or "")):
        raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。")
    try:
        datetime.strptime(race_date, "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="実在する日付を指定してください。") from exc
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="データベースを利用できません。")
    for existing in _NEW_AI_BULK_JOBS.values():
        if existing.get("race_date") == race_date and existing.get("status") == "running":
            raise HTTPException(status_code=409, detail="同じ日付の生成処理が実行中です。先に進捗を確認してください。")
    try:
        with provider._db_connect() as db:
            row = db.execute(
                """SELECT p.venue_code,p.race_no
                   FROM race_predictions p
                           WHERE p.race_date=?
                             AND (SELECT COUNT(DISTINCT m.model_key) FROM model_race_predictions m
                                  WHERE m.race_date=p.race_date AND m.venue_code=p.venue_code
                                    AND m.race_no=p.race_no
                                    AND m.model_key IN ('new_ai_v2','legacy_ai','rideside','krestiva_character')) < 4
                   ORDER BY CAST(p.venue_code AS INTEGER),p.race_no LIMIT 1""",
                (race_date,)
            ).fetchone()
    except Exception as exc:
        logger.exception("NEW_AI_SINGLE_TEST_TARGET_FAILED")
        raise HTTPException(status_code=503, detail="テスト対象の確認に失敗しました：" + type(exc).__name__)
    if not row:
        return {"started": False, "already_complete": True, "total": 0}
    targets = [(str(row[0]), int(row[1]))]
    job_id = secrets.token_urlsafe(12)
    job = {
        "job_id": job_id, "race_date": race_date, "status": "queued",
        "total": 1, "processed": 0, "saved": 0, "already_saved": 0,
        "skipped": 0, "failed": 0, "current": None, "targets": targets,
        "skip_reasons": [], "skip_reason_counts": {}, "errors": [],
        "started_at": None, "finished_at": None
    }
    _NEW_AI_BULK_JOBS[job_id] = job
    _persist_new_ai_bulk_job(job)
    background_tasks.add_task(_run_new_ai_bulk_job, job_id, race_date, targets)
    logger.info("NEW_AI_SINGLE_TEST_STARTED job=%s date=%s venue=%s race=%s",
                job_id, race_date, targets[0][0], targets[0][1])
    return {"started": True, "job_id": job_id, "total": 1, "target": {"venue_code": targets[0][0], "race_no": targets[0][1]}}

@app.get("/api/verification/model-race/waiting-status")
def get_new_ai_waiting_status():
    return dict(_NEW_AI_WAITING_STATUS)


@app.get("/api/verification/model-race/waiting-list")
def get_new_ai_waiting_list(
    date: str | None = Query(default=None, pattern=r"^\d{8}$"),
    limit: int = Query(default=100, ge=1, le=288),
):
    """Read-only list of explicit New AI v2 states that are not yet saved."""
    race_date = date or datetime.now(_AUTO_TZ).strftime("%Y%m%d")
    if not getattr(provider, "_db_available", False):
        return {"date": race_date, "items": [], "available": False}
    try:
        with provider._db_connect() as db:
            rows = db.execute(
                """SELECT venue_code, race_no, status, reason, updated_at
                   FROM model_prediction_save_status
                   WHERE race_date=? AND model_key='new_ai_v2'
                     AND LOWER(COALESCE(status, '')) <> 'saved'
                   ORDER BY CAST(venue_code AS INTEGER), race_no
                   LIMIT ?""",
                (race_date, limit),
            ).fetchall()
        items = [
            {"venue": str(row[0]), "race_no": int(row[1]), "status": str(row[2] or ""),
             "reason": str(row[3] or ""), "updated_at": row[4]}
            for row in rows
        ]
        return {"date": race_date, "items": items, "count": len(items), "available": True}
    except Exception as exc:
        logger.exception("NEW_AI_WAITING_LIST_READ_FAILED date=%s", race_date)
        raise HTTPException(status_code=503, detail=f"新AI保存待ち一覧を取得できませんでした：{type(exc).__name__}") from exc

@app.get("/api/verification/model-race/bulk-status/{job_id}")
def get_new_ai_bulk_generation_status(job_id: str):
    job = _NEW_AI_BULK_JOBS.get(job_id)
    if job:
        return dict(job)
    try:
        with provider._db_connect() as db:
            row = db.execute(
                "SELECT job_id,race_date,status,total,processed,saved,already_saved,skipped,failed,current_json,targets_json,skip_reasons_json,skip_reason_counts_json,errors_json,created_at,updated_at,started_at,finished_at FROM new_ai_bulk_jobs WHERE job_id=?",
                (job_id,)
            ).fetchone()
        if row:
            keys = ["job_id","race_date","status","total","processed","saved","already_saved","skipped","failed"]
            restored = dict(zip(keys, row[:9]))
            for key, value in zip(["current","targets","skip_reasons","skip_reason_counts","errors"], row[9:14]):
                try: restored[key] = json.loads(value or ("{}" if key=="skip_reason_counts" else "[]"))
                except (TypeError, ValueError): restored[key] = {} if key=="skip_reason_counts" else []
            restored.update({"updated_at": row[15], "started_at": row[16], "finished_at": row[17]})
            return restored
    except Exception:
        logger.exception("NEW_AI_BULK_STATUS_DB_READ_FAILED job=%s", job_id)
    raise HTTPException(status_code=404, detail="一括生成ジョブが見つかりません。")

@app.get("/api/verification/model-race/{race_date}/{venue}/{race_no}")
async def get_model_race_predictions(race_date: str, venue: str, race_no: int):
    """Read-only per-race independent model forecasts for the UI."""
    if not re.fullmatch(r"\d{8}", str(race_date or "")):
        raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。")
    if not str(venue).isdigit() or int(venue) not in range(1, 25) or race_no not in range(1, 13):
        raise HTTPException(status_code=422, detail="競艇場またはレース番号が正しくありません。")
    result = {"available": True, "race_date": race_date, "venue_code": str(int(venue)), "race_no": race_no, "models": {}}
    if not getattr(provider, "_db_available", False):
        return {**result, "available": False, "reason": "database_unavailable"}
    # Read saved forecasts first. A saved forecast must render immediately; do not
    # fetch live race/course-history data just to display an already-saved record.
    try:
        with provider._db_connect() as db:
            rows = db.execute(
                "SELECT model_key,heads_json,ranking_json,tickets_json,combined_odds,source_label,saved_at "
                "FROM model_race_predictions WHERE race_date=? AND venue_code=? AND race_no=?",
                (str(race_date), str(int(venue)), int(race_no))
            ).fetchall()
        for row in rows:
            key = str(row[0])
            if key not in ("new_ai_v2", "legacy_ai", "rideside", "krestiva_character"):
                continue
            def parsed(value):
                try:
                    return json.loads(value or "[]")
                except (TypeError, ValueError):
                    return []
            result["models"][key] = {
                "heads": parsed(row[1]), "ranking": parsed(row[2]), "tickets": parsed(row[3]),
                "combined_odds": row[4], "source_label": str(row[5] or ""), "saved_at": str(row[6] or "")
            }
        # A saved independent new-AI forecast can be rendered immediately.
        # If it is missing, continue below and calculate the readiness diagnostic;
        # otherwise the UI cannot show the generation button for unsaved races.
        if result["models"].get("new_ai_v2"):
            return result
    except Exception as exc:
        logger.exception("MODEL_RACE_PREDICTION_READ_FAILED")
        return {**result, "available": False, "reason": type(exc).__name__}

    # Historical races must be diagnosed from the exact feature snapshot used
    # for the original prediction. Never use refreshed live values to claim that
    # a historical backfill is ready.
    if race_date < datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d"):
        try:
            with provider._db_connect() as db:
                evidence_row = db.execute(
                    "SELECT feature_evidence_json FROM race_predictions "
                    "WHERE race_date=? AND venue_code=? AND race_no=?",
                    (race_date, str(int(venue)), int(race_no))
                ).fetchone()
            evidence = {}
            try:
                evidence = json.loads((evidence_row[0] if evidence_row else None) or "{}")
            except (TypeError, ValueError):
                evidence = {}
            required_features = (
                "racer_win_rate", "local_win_rate", "motor_win_rate",
                "boat_win_rate", "course_win_rate", "exhibition_time",
                "start_timing", "course_number",
            )
            lanes = []
            seen_courses = set()
            for n in range(1, 7):
                item = evidence.get(str(n)) if isinstance(evidence, dict) else None
                features = dict((item or {}).get("features") or {}) if isinstance(item, dict) else {}
                missing = [name for name in required_features if features.get(name) is None]
                course = features.get("course_number")
                try:
                    course_no = int(course or 0)
                except (TypeError, ValueError):
                    course_no = 0
                if not 1 <= course_no <= 6:
                    if "course_number" not in missing:
                        missing.append("course_number")
                elif course_no in seen_courses:
                    missing.append("進入コース重複")
                else:
                    seen_courses.add(course_no)
                lanes.append({
                    "boat": n, "racer_number": (item or {}).get("racer_number"),
                    "course_number": course, "complete": not missing, "missing": missing
                })
            result["new_ai_diagnostic"] = {
                "available": True, "boat_count": sum(1 for n in range(1,7)
                    if isinstance(evidence, dict) and isinstance(evidence.get(str(n)), dict)
                    and isinstance(evidence[str(n)].get("features"), dict)),
                "complete_count": sum(1 for item in lanes if item["complete"]),
                "required_boats": 6, "required_courses": 6,
                "missing_courses": sorted(set(range(1,7))-seen_courses),
                "lanes": lanes,
                "ready": len(lanes)==6 and all(item["complete"] for item in lanes)
                    and seen_courses==set(range(1,7)),
                "rule": "過去レースは当時保存した特徴量のみを使用します。選手・当地・モーター・ボート・コース勝率、展示タイム、ST、進入コースが6艇分必要です。"
            }
            return result
        except Exception as diagnostic_exc:
            logger.exception("HISTORICAL_NEW_AI_DIAGNOSTIC_FAILED")
            result["new_ai_diagnostic"] = {"available": False, "reason": type(diagnostic_exc).__name__}
            return result

    # For today's race, inspect the current published race/course-history data.
    try:
        bundle = await provider.get_race_bundle(str(int(venue)), race_no, race_date=race_date, force_refresh=False)
        raw_race = (bundle or {}).get("race") if isinstance(bundle, dict) else None
        if raw_race:
            diagnostic_race = Race.model_validate(raw_race)
            await _ensure_official_course_history(diagnostic_race)
            boats = list(getattr(diagnostic_race, "boats", []) or [])
            lane_checks = []
            seen_courses = set()
            seen_racers = set()
            for boat in boats:
                lane = int(getattr(boat, "boat", 0) or 0)
                racer = getattr(boat, "racer_number", None)
                course = getattr(boat, "course_number", None)
                missing = []
                try:
                    racer_i, course_i = int(racer or 0), int(course or 0)
                except (TypeError, ValueError):
                    racer_i, course_i = 0, 0
                if not 1 <= racer_i <= 99999: missing.append("選手番号なし")
                elif racer_i in seen_racers: missing.append("選手番号重複")
                if not 1 <= course_i <= 6: missing.append("進入コースなし")
                elif course_i in seen_courses: missing.append("進入コース重複")
                values = [
                    getattr(boat, "entry_course_top3_rate", None),
                    getattr(boat, "entry_course_average_st", None),
                    getattr(boat, "entry_course_start_order", None),
                ]
                labels = ["コース別3連対率", "コース別平均ST", "コース別スタート順"]
                for value, label in zip(values, labels):
                    if value is None: missing.append(label+"なし")
                if racer_i: seen_racers.add(racer_i)
                if 1 <= course_i <= 6: seen_courses.add(course_i)
                lane_checks.append({"boat": lane, "racer_number": racer, "course_number": course,
                                    "complete": not missing, "missing": missing})
            result["new_ai_diagnostic"] = {
                "available": True, "boat_count": len(boats),
                "complete_count": sum(1 for item in lane_checks if item["complete"]),
                "required_boats": 6, "required_courses": 6,
                "missing_courses": sorted(set(range(1,7))-seen_courses),
                "lanes": lane_checks,
                "ready": len(boats)==6 and len(lane_checks)==6 and all(item["complete"] for item in lane_checks)
                         and seen_courses==set(range(1,7)) and len(seen_racers)==6,
                "rule": "6艇すべての選手番号・進入コースと、コース別3連対率・平均ST・スタート順が必要です。"
            }
    except Exception as diagnostic_exc:
        logger.info("NEW_AI_DIAGNOSTIC_UNAVAILABLE venue=%s race=%s reason=%s",
                    venue, race_no, type(diagnostic_exc).__name__)
        result["new_ai_diagnostic"] = {"available": False, "reason": "race_data_unavailable"}
    return result

@app.get("/api/verification/ai-duel")
def ai_duel_performance():
    return provider.get_ai_duel_performance()

@app.get("/api/verification/four-model-duel")
def four_model_duel_performance(
    date_from: str | None = Query(default=None, pattern=r"^\d{8}$"),
    date_to: str | None = Query(default=None, pattern=r"^\d{8}$"),
):
    """Read-only four-model comparison, optionally bounded to a historical date range."""
    if date_from:
        try:
            datetime.strptime(date_from, "%Y%m%d")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="開始日は実在する日付を指定してください。") from exc
    if date_to:
        try:
            datetime.strptime(date_to, "%Y%m%d")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="終了日は実在する日付を指定してください。") from exc
    if date_from and date_to:
        start_dt = datetime.strptime(date_from, "%Y%m%d").date()
        end_dt = datetime.strptime(date_to, "%Y%m%d").date()
        if end_dt < start_dt or (end_dt - start_dt).days > 365:
            raise HTTPException(status_code=422, detail="期間は1日以上、最大366日以内で指定してください。")
    reader = getattr(provider, "_get_four_model_duel_extension", None)
    if not callable(reader):
        return {"error": "four_model_comparison_unavailable"}
    return reader(date_from=date_from, date_to=date_to)

@app.get("/api/verification/simulation-5000")
def simulation_5000_performance(
    date_from: str | None = Query(default=None, pattern=r"^\d{8}$"),
    date_to: str | None = Query(default=None, pattern=r"^\d{8}$"),
):
    """Read-only 5,000-yen virtual simulation, optionally bounded to the selected period."""
    for label, value in (("開始日", date_from), ("終了日", date_to)):
        if value:
            try:
                datetime.strptime(value, "%Y%m%d")
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=f"{label}は実在する日付を指定してください。") from exc
    if date_from and date_to:
        start_dt = datetime.strptime(date_from, "%Y%m%d").date()
        end_dt = datetime.strptime(date_to, "%Y%m%d").date()
        if end_dt < start_dt or (end_dt - start_dt).days > 365:
            raise HTTPException(status_code=422, detail="期間は1日以上、最大366日以内で指定してください。")
    reader = getattr(provider, "get_simulation_5000_performance", None)
    if callable(reader):
        return reader(date_from=date_from, date_to=date_to)
    return provider.get_ai_duel_performance()


@app.get("/api/funds/performance")
def fund_performance():
    return provider.get_fund_performance()

@app.get("/api/funds/allocation-settlements")
def fund_allocation_settlements(limit: int = Query(default=500, ge=1, le=2000)):
    """Read-only settlement history for saved virtual allocations; real purchases stay separate."""
    return provider.get_allocation_settlement_history(limit)

@app.get("/api/funds/records")
def fund_record_details(limit: int = Query(default=100, ge=1, le=500)):
    """Read-only details for saved purchase records, including ticket-level stakes."""
    return provider.get_fund_record_details(limit)

@app.get("/api/funds/memos")
def fund_memo_inventory(limit: int = Query(default=2000, ge=1, le=5000)):
    """Read-only inventory of saved allocation memos, separate from real purchase records."""
    return provider.list_fund_memos(limit)






@app.get("/api/funds/memo/{race_date}/{venue}/{race_no}")
def get_fund_memo(race_date: str, venue: int, race_no: int):
    normalized_date = str(race_date or "").replace("-", "")
    if not re.fullmatch(r"\d{8}", normalized_date):
        raise HTTPException(status_code=422, detail="日付はYYYYMMDDまたはYYYY-MM-DD形式で指定してください。")
    try:
        datetime.strptime(normalized_date, "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="実在する日付を指定してください。") from exc
    if venue not in range(1, 25) or race_no not in range(1, 13):
        raise HTTPException(status_code=422, detail="競艇場またはレース番号が正しくありません。")
    memo = provider.get_fund_memo(normalized_date, venue, race_no)
    if memo is None:
        return {"found": False, "date": normalized_date, "venue": venue, "race": race_no, "tickets": []}
    return {"found": True, **memo}


@app.put("/api/funds/memo/{race_date}/{venue}/{race_no}")
async def put_fund_memo(race_date: str, venue: int, race_no: int, request: Request):
    normalized_date = str(race_date or "").replace("-", "")
    if not re.fullmatch(r"\d{8}", normalized_date):
        raise HTTPException(status_code=422, detail="日付はYYYYMMDDまたはYYYY-MM-DD形式で指定してください。")
    try:
        datetime.strptime(normalized_date, "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="実在する日付を指定してください。") from exc
    if venue not in range(1, 25) or race_no not in range(1, 13):
        raise HTTPException(status_code=422, detail="競艇場またはレース番号が正しくありません。")
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="買い目メモのJSON形式が正しくありません。") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("tickets"), list):
        raise HTTPException(status_code=422, detail="買い目一覧が正しくありません。")
    if len(payload["tickets"]) > 120:
        raise HTTPException(status_code=422, detail="買い目は120点以内で指定してください。")
    seen_tickets = set()
    for item in payload["tickets"]:
        if not isinstance(item, dict):
            raise HTTPException(status_code=422, detail="買い目は組番・金額・オッズを含む形式で指定してください。")
        ticket = str(item.get("ticket") or "").replace("－", "-").replace("−", "-").replace(" ", "")
        if not re.fullmatch(r"[1-6]-[1-6]-[1-6]", ticket) or len(set(ticket.split("-"))) != 3:
            raise HTTPException(status_code=422, detail=f"買い目の組番が正しくありません：{ticket or '未入力'}")
        if ticket in seen_tickets:
            raise HTTPException(status_code=422, detail=f"同じ買い目が重複しています：{ticket}")
        seen_tickets.add(ticket)
        try:
            amount = int(item.get("amount") or 0)
            odd = float(item.get("odds")) if item.get("odds") not in (None, "") else None
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail="購入金額またはオッズが数値ではありません。") from exc
        if amount < 0 or amount % 100 != 0:
            raise HTTPException(status_code=422, detail="購入金額は0円または100円単位で指定してください。")
        if odd is not None and (not math.isfinite(odd) or odd <= 0):
            raise HTTPException(status_code=422, detail="オッズは0より大きい数値を指定してください。")
    normalized = dict(payload, date=normalized_date, venue=venue, race=race_no)
    if not provider.save_fund_memo(normalized):
        raise HTTPException(status_code=503, detail="買い目メモをSupabaseへ保存できませんでした。")
    saved = provider.get_fund_memo(normalized_date, venue, race_no)
    if not saved or len(saved.get("tickets") or []) != len(payload["tickets"]):
        raise HTTPException(status_code=503, detail="保存後の買い目メモを確認できませんでした。")
    return {"saved": True, **saved}


@app.post("/api/funds/records")
async def save_fund_record(request: Request):
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="購入記録のJSON形式が正しくありません。") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="購入記録が正しくありません。")
    try:
        race_date = str(payload.get("date") or "").replace("-", "")
        venue = int(payload.get("venue"))
        race_no = int(payload.get("race"))
        stake = int(payload.get("stake"))
        payout = int(payload.get("payout") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="日付・場・レース・購入額・払戻額を確認してください。")
    if len(race_date) != 8 or not race_date.isdigit() or venue not in range(1, 25) or race_no not in range(1, 13) or stake <= 0 or payout < 0:
        raise HTTPException(status_code=422, detail="購入額は1円以上、払戻額は0円以上で入力してください。")
    record_type = str(payload.get("recordType") or "real").strip().lower()
    if record_type not in {"real", "test"}:
        raise HTTPException(status_code=422, detail="記録種別はrealまたはtestを指定してください。")
    normalized = dict(payload, date=race_date, venue=venue, race=race_no, stake=stake, payout=payout, recordType=record_type)
    if not provider.save_fund_record(normalized):
        raise HTTPException(status_code=503, detail="購入記録をSupabaseへ保存できませんでした。DB接続を確認してください。")
    return {"saved": True, "record_key": f"{race_date}-{venue}-{race_no}", "performance": provider.get_fund_performance()}



_MODEL_FUND_KEYS = {
    "new_ai_v2": "新AI v2",
    "legacy_ai": "従来AI",
    "rideside": "RIDE SIDE",
    "krestiva_character": "KRESTIVA AI",
}




@app.get("/api/verification/model-funds")
def model_fund_performance(
    period: str = Query(default="all"),
    record_type: str = Query(default="test", alias="recordType"),
    race_date: str | None = Query(default=None),
):
    """Return model-isolated ROI; real and simulated records are never mixed by default."""
    period = str(period or "all").strip().lower()
    period = {"累計": "all", "直近30日": "30d", "直近7日": "7d", "選択日": "day", "cumulative": "all"}.get(period, period)
    if period not in {"day", "7d", "30d", "all"}:
        raise HTTPException(status_code=422, detail="集計期間は累計・直近30日・直近7日・選択日から指定してください。")
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="データベースを利用できません。")
    record_type = str(record_type or "test").strip().lower()
    if record_type in {"virtual", "virtual_purchase", "仮想購入", "仮想検証"}:
        record_type = "test"
    elif record_type in {"real_purchase", "実購入"}:
        record_type = "real"
    if record_type not in {"real", "test", "all"}:
        raise HTTPException(status_code=422, detail="記録種別は仮想購入または実購入を指定してください。")
    if race_date:
        end_date = re.sub(r"\D", "", str(race_date))
        if not re.fullmatch(r"\d{8}", end_date):
            raise HTTPException(status_code=422, detail="集計日はYYYY-MM-DD形式で指定してください。")
    else:
        end_date = datetime.now(_AUTO_TZ).strftime("%Y%m%d")
    try:
        datetime.strptime(end_date, "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="集計日は実在する日付を指定してください。") from exc
    start_date = None
    if period in ("day", "7d", "30d"):
        end_dt = datetime.strptime(end_date, "%Y%m%d")
        days = 0 if period == "day" else 6 if period == "7d" else 29
        start_date = (end_dt - timedelta(days=days)).strftime("%Y%m%d")
    clauses, params = [], []
    if start_date:
        clauses.append("race_date>=?")
        params.append(start_date)
    clauses.append("race_date<=?")
    params.append(end_date)
    if record_type != "all":
        clauses.append("record_type=?")
        params.append(record_type)
    # Keep explicitly labelled setup/test entries in storage, but exclude them from model-performance rankings.
    clauses.append("COALESCE(note, '') NOT LIKE ?")
    params.append("%動作確認用%")
    where = " WHERE " + " AND ".join(clauses)
    try:
        with provider._db_connect() as db:
            rows = db.execute(
                "SELECT model_key, COALESCE(source_label,''), COUNT(*), COALESCE(SUM(stake),0), "
                "COALESCE(SUM(payout),0) FROM model_fund_records" + where +
                " GROUP BY model_key, COALESCE(source_label,'')",
                tuple(params),
            ).fetchall()
        totals = {}
        version_totals = {}
        for row in rows:
            key, source_label = str(row[0]), str(row[1] or "")
            item = {"records": int(row[2] or 0), "stake": int(row[3] or 0), "payout": int(row[4] or 0)}
            base = totals.setdefault(key, {"records": 0, "stake": 0, "payout": 0})
            for metric in base:
                base[metric] += item[metric]
            version_totals.setdefault(key, []).append({
                "source_label": source_label or "version_unattributed", **item,
                "net": item["payout"] - item["stake"],
                "roi": round(item["payout"] / item["stake"] * 100, 2) if item["stake"] else None,
            })
    except Exception as exc:
        logger.exception("MODEL_FUND_PERFORMANCE_FAILED")
        raise HTTPException(status_code=503, detail="モデル別回収率を集計できませんでした。") from exc
    models = []
    for key, label in _MODEL_FUND_KEYS.items():
        item = totals.get(key, {"records": 0, "stake": 0, "payout": 0})
        stake, payout = item["stake"], item["payout"]
        models.append({
            "model_key": key, "label": label, **item,
            "net": payout - stake,
            "roi": round(payout / stake * 100, 2) if stake else None,
        })
    return {
        "available": True, "period": period, "recordType": record_type,
        "date_from": start_date, "date_to": end_date,
        "models": models, "model_versions": version_totals,
        "note": "動作確認用と明記されたテスト記録は保存したままランキング集計から除外。バージョン不明の既存記録はversion_unattributedとして分離します。",
    }



@app.get("/api/verification/model-independence")
def model_prediction_independence_audit(
    date_from: str | None = Query(default=None, pattern=r"^\d{8}$"),
    date_to: str | None = Query(default=None, pattern=r"^\d{8}$"),
    limit: int = Query(default=100, ge=1, le=500),
    krestiva_v2_only: bool = Query(default=False),
):
    """Read-only pairwise audit of separately stored model predictions and ticket overlap."""
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="データベースを利用できません。")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="日付範囲が正しくありません。")
    keys = ("new_ai_v2", "legacy_ai", "rideside", "krestiva_character")
    labels = dict(_MODEL_FUND_KEYS)
    clauses = ["model_key IN (?,?,?,?)"]
    params = list(keys)
    if date_from:
        clauses.append("race_date>=?")
        params.append(date_from)
    if date_to:
        clauses.append("race_date<=?")
        params.append(date_to)
    params.append(limit)
    try:
        with provider._db_connect() as db:
            rows = db.execute(
                """SELECT race_date,venue_code,race_no,model_key,heads_json,tickets_json,source_label
                   FROM model_race_predictions WHERE """ + " AND ".join(clauses) +
                " ORDER BY race_date DESC,venue_code,race_no LIMIT ?",
                tuple(params),
            ).fetchall()
    except Exception as exc:
        logger.exception("MODEL_INDEPENDENCE_AUDIT_FAILED")
        raise HTTPException(status_code=503, detail="独立性監査を実行できませんでした。") from exc
    if krestiva_v2_only:
        # Restrict the comparison to races whose saved KRESTIVA tickets were
        # generated by the character-specific v2 ticket builder.
        eligible_races = {
            (str(row[0]), str(row[1]).zfill(2), int(row[2]))
            for row in rows
            if str(row[3]) == "krestiva_character"
            and ("character_v2" in str(row[6] or ""))
        }
        rows = [
            row for row in rows
            if (str(row[0]), str(row[1]).zfill(2), int(row[2])) in eligible_races
        ]
    races = {}
    for row in rows:
        date, venue, race_no, key, heads_raw, tickets_raw, source = row
        race_key = (str(date), str(venue).zfill(2), int(race_no))
        item = races.setdefault(race_key, {})
        try:
            heads = json.loads(heads_raw or "[]")
        except (TypeError, ValueError):
            heads = []
        try:
            tickets = json.loads(tickets_raw or "[]")
        except (TypeError, ValueError):
            tickets = []
        item[str(key)] = {
            "heads": [int(x) for x in heads if str(x).isdigit()] if isinstance(heads, list) else [],
            "tickets": sorted(set(
                str(x.get("ticket") if isinstance(x, dict) else x).replace("－","-").replace("−","-").replace(" ","")
                for x in tickets if isinstance(x, (str, dict))
            )) if isinstance(tickets, list) else [],
            "source_label": str(source or ""),
        }
    pairs = []
    for i, left in enumerate(keys):
        for right in keys[i+1:]:
            compared = exact_tickets = exact_heads = 0
            overlaps = []
            examples = []
            for (date, venue, race_no), models in races.items():
                if left not in models or right not in models:
                    continue
                compared += 1
                a, b = models[left], models[right]
                same_tickets = bool(a["tickets"]) and a["tickets"] == b["tickets"]
                same_heads = bool(a["heads"]) and a["heads"] == b["heads"]
                exact_tickets += int(same_tickets)
                exact_heads += int(same_heads)
                union = set(a["tickets"]) | set(b["tickets"])
                intersection = set(a["tickets"]) & set(b["tickets"])
                overlaps.append(len(intersection) / len(union) if union else 0.0)
                if same_tickets or same_heads:
                    examples.append({
                        "date": date, "venue_code": venue, "race_no": race_no,
                        "same_heads": same_heads, "same_tickets": same_tickets,
                        "left_heads": a["heads"], "right_heads": b["heads"],
                        "left_source": a["source_label"], "right_source": b["source_label"],
                    })
            pairs.append({
                "left": left, "left_label": labels[left],
                "right": right, "right_label": labels[right],
                "races_compared": compared,
                "identical_head_races": exact_heads,
                "identical_ticket_races": exact_tickets,
                "mean_ticket_jaccard_percent": round(sum(overlaps)/len(overlaps)*100, 1) if overlaps else None,
                "matching_examples": examples[:10],
            })
    return {
        "available": True, "read_only": True, "date_from": date_from, "date_to": date_to, "krestiva_v2_only": krestiva_v2_only,
        "races_with_saved_models": len(races),
        "model_keys": [{"key": k, "label": labels[k]} for k in keys],
        "pairwise": pairs,
        "note": "予想記録は変更していません。異なるモデルでも同じ頭候補・買い目になる場合があります。独立性は保存元ラベルと買い目重複率を併せて確認してください。",
    }


@app.post("/api/verification/model-funds")
async def create_model_fund_record(request: Request):
    """Append one explicitly attributed model purchase/settlement record."""
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="データベースを利用できません。")
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="記録JSONを読み取れません。") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="記録形式が正しくありません。")
    model_key = str(payload.get("model_key") or "")
    if model_key not in _MODEL_FUND_KEYS:
        raise HTTPException(status_code=422, detail="AIモデルを正しく指定してください。")
    record_type = str(payload.get("recordType") or "test").strip().lower()
    if record_type not in ("real", "test"):
        raise HTTPException(status_code=422, detail="記録種別はrealまたはtestを指定してください。")
    try:
        race_date = str(payload.get("date") or "").replace("-", "")
        datetime.strptime(race_date, "%Y%m%d")
        venue, race_no = int(payload.get("venue")), int(payload.get("race"))
        stake, payout = int(payload.get("stake")), int(payload.get("payout") or 0)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="日付・場・レース・購入額・払戻額を確認してください。") from exc
    if venue not in range(1, 25) or race_no not in range(1, 13):
        raise HTTPException(status_code=422, detail="競艇場またはレース番号が正しくありません。")
    if stake <= 0 or payout < 0:
        raise HTTPException(status_code=422, detail="購入額は1円以上、払戻額は0円以上で指定してください。")
    tickets = payload.get("tickets") or []
    if not isinstance(tickets, list) or len(tickets) > 120:
        raise HTTPException(status_code=422, detail="買い目は120点以内の配列で指定してください。")
    record_id = secrets.token_hex(16)
    created_at = datetime.now(_AUTO_TZ).isoformat(timespec="seconds")
    try:
        with provider._db_connect() as db:
            db.execute(
                """INSERT INTO model_fund_records
                   (record_id, race_date, venue_code, race_no, model_key, record_type,
                    stake, payout, tickets_json, note, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (record_id, race_date, f"{venue:02d}", race_no, model_key, record_type,
                 stake, payout, json.dumps(tickets, ensure_ascii=False),
                 str(payload.get("note") or "")[:500], created_at),
            )
    except Exception as exc:
        logger.exception("MODEL_FUND_RECORD_SAVE_FAILED")
        raise HTTPException(status_code=503, detail="モデル別購入記録を保存できませんでした。") from exc
    return {"saved": True, "record_id": record_id, "model_key": model_key,
            "recordType": record_type, "stake": stake, "payout": payout,
            "note": "この記録は指定したモデルだけに紐付きます。既存の共通購入記録は変更していません。"}




@app.post("/api/verification/model-funds/sync")
def sync_model_fund_simulations(
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    unit_stake: int = Query(default=100, ge=1, le=10000),
):
    """Idempotently settle virtual 100-yen-per-ticket model records from saved forecasts and official results."""
    for field_name, field_value in (("開始日", date_from), ("終了日", date_to)):
        if field_value:
            compact = re.sub(r"\D", "", str(field_value))
            if not re.fullmatch(r"\d{8}", compact):
                raise HTTPException(status_code=422, detail=f"{field_name}はYYYYMMDD形式で指定してください。")
            try:
                datetime.strptime(compact, "%Y%m%d")
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=f"{field_name}は実在する日付を指定してください。") from exc
            if field_name == "開始日":
                date_from = compact
            else:
                date_to = compact
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="データベースを利用できません。")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="日付範囲が正しくありません。")
    clauses = ["p.model_key IN ('new_ai_v2','legacy_ai','rideside','krestiva_character')"]
    params = []
    if date_from:
        clauses.append("p.race_date>=?")
        params.append(date_from)
    if date_to:
        clauses.append("p.race_date<=?")
        params.append(date_to)
    try:
        with provider._db_connect() as db:
            rows = db.execute(
                """SELECT p.race_date,p.venue_code,p.race_no,p.model_key,p.source_label,p.tickets_json,
                          r.result_json,r.source
                   FROM model_race_predictions p
                   JOIN race_results r
                     ON CAST(r.race_date AS TEXT)=CAST(p.race_date AS TEXT)
                    AND TRIM(CAST(r.venue_code AS TEXT))=TRIM(CAST(p.venue_code AS TEXT))
                    AND CAST(r.race_no AS INTEGER)=CAST(p.race_no AS INTEGER)
                   WHERE """ + " AND ".join(clauses) + " ORDER BY p.race_date,p.venue_code,p.race_no,p.model_key",
                tuple(params),
            ).fetchall()
            settled = 0
            skipped = 0
            for row in rows:
                race_date, venue, race_no, model_key, source_label, raw_tickets, raw_result, result_source = row
                try:
                    tickets = json.loads(raw_tickets or "[]")
                    result_data = json.loads(raw_result or "{}")
                    if not isinstance(tickets, list) or not isinstance(result_data, dict):
                        skipped += 1
                        continue
                    clean_tickets = []
                    for item in tickets:
                        ticket = str(item.get("ticket") if isinstance(item, dict) else item or "")
                        ticket = ticket.replace("－", "-").replace("−", "-").replace(" ", "")
                        if re.fullmatch(r"[1-6]-[1-6]-[1-6]", ticket) and len(set(ticket.split("-"))) == 3:
                            clean_tickets.append(ticket)
                    clean_tickets = sorted(set(clean_tickets))
                    actual = provider._extract_actual_order(result_data)
                    payout_info = provider._extract_trifecta_payout(result_data)
                    if not clean_tickets or not actual or len(actual) < 3 or not payout_info:
                        skipped += 1
                        continue
                    winning_ticket = "-".join(str(x) for x in actual[:3])
                    official_combo = str(payout_info.get("combination") or winning_ticket)
                    if official_combo != winning_ticket:
                        # Prefer the official dividend combination only when it agrees with the parsed finish order.
                        skipped += 1
                        continue
                    stake = len(clean_tickets) * unit_stake
                    payout = int(payout_info["payout_per_100"]) * (unit_stake // 100) if unit_stake % 100 == 0 and winning_ticket in clean_tickets else 0
                    if unit_stake % 100:
                        # Official dividends are expressed per 100 yen; scale exactly for non-100-yen units.
                        payout = int(round(int(payout_info["payout_per_100"]) * unit_stake / 100)) if winning_ticket in clean_tickets else 0
                    existing_manual = db.execute(
                        """SELECT 1 FROM model_fund_records
                           WHERE race_date=? AND venue_code=? AND race_no=?
                             AND model_key=? AND record_type='test'
                             AND substr(record_id,1,5) <> 'auto-' LIMIT 1""",
                        (str(race_date).replace("-", ""), str(venue).zfill(2), int(race_no), str(model_key)),
                    ).fetchone()
                    if existing_manual:
                        skipped += 1
                        continue
                    source_key = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(source_label or "unattributed"))[:80]
                    record_id = "auto-" + "-".join([str(race_date), str(venue).zfill(2), str(int(race_no)), str(model_key), source_key, str(unit_stake)])
                    created_at = datetime.now(_AUTO_TZ).isoformat(timespec="seconds")
                    db.execute(
                        """INSERT INTO model_fund_records
                           (record_id,race_date,venue_code,race_no,model_key,record_type,stake,payout,tickets_json,note,created_at,source_label)
                           VALUES (?,?,?,?,?,'test',?,?,?,?,?,?)
                           ON CONFLICT(record_id) DO UPDATE SET
                             stake=excluded.stake,payout=excluded.payout,
                             tickets_json=excluded.tickets_json,note=excluded.note,
                             created_at=excluded.created_at,source_label=excluded.source_label""",
                        (record_id, str(race_date).replace("-", ""), str(venue).zfill(2),
                         int(race_no), str(model_key), stake, payout,
                         json.dumps(clean_tickets, ensure_ascii=False),
                         "自動仮想検証：保存買い目×公式確定3連単。1点あたり" + str(unit_stake) + "円。実購入ではありません。",
                         created_at, str(source_label or "")[:120]),
                    )
                    settled += 1
                except (TypeError, ValueError, KeyError, json.JSONDecodeError):
                    skipped += 1
        return {"available": True, "settled_records": settled, "skipped_records": skipped,
                "unit_stake": unit_stake, "recordType": "test",
                "note": "保存済みモデル買い目と公式確定結果が揃ったレースだけを仮想精算しました。実購入記録は変更していません。"}
    except Exception as exc:
        logger.exception("MODEL_FUND_AUTO_SYNC_FAILED")
        raise HTTPException(status_code=503, detail="モデル別仮想精算を実行できませんでした。") from exc


@app.get("/api/web-search")
async def web_search(q: str = Query(..., min_length=1, max_length=200), count: int = Query(default=8, ge=1, le=10)):
    """Search the public web via Tavily and return a small, safe result payload."""
    import urllib.request
    api_key = os.getenv("TAVILY_API_KEY", "").strip()
    if not api_key:
        raise HTTPException(status_code=503, detail="ウェブ検索APIキーが未設定です。管理者がTAVILY_API_KEYを設定してください。")
    query = q.strip()
    if not query:
        raise HTTPException(status_code=422, detail="検索語を入力してください。")
    request = urllib.request.Request(
        "https://api.tavily.com/search",
        data=json.dumps({
            "api_key": api_key, "query": query, "search_depth": "basic",
            "max_results": count, "topic": "general",
        }).encode("utf-8"),
        headers={"Accept": "application/json", "Content-Type": "application/json", "User-Agent": "KRESTIVA-AI/1.0"},
        method="POST",
    )
    def _fetch():
        with urllib.request.urlopen(request, timeout=8) as response:
            return json.loads(response.read().decode("utf-8"))
    try:
        payload = await asyncio.to_thread(_fetch)
    except Exception as exc:
        logger.warning("WEB_SEARCH_PROVIDER_FAILED type=%s error=%s", type(exc).__name__, str(exc)[:200])
        raise HTTPException(status_code=502, detail="ウェブ検索サービスに接続できませんでした。時間をおいて再試行してください。") from exc
    results = []
    for item in (payload.get("results") or [])[:count] if isinstance(payload, dict) else []:
        url = str(item.get("url") or "")
        if not url.startswith(("https://", "http://")):
            continue
        results.append({
            "title": str(item.get("title") or "ページを開く")[:240],
            "url": url[:2000],
            "description": str(item.get("content") or "")[:700],
            "source": __import__("urllib.parse", fromlist=["urlparse"]).urlparse(url).netloc[:120],
        })
    return {"query": query, "results": results, "provider": "Tavily"}
    
def _normalize_audit_race_date(race_date: str | None) -> str | None:
    """Accept YYYYMMDD and YYYY-MM-DD, then normalize to YYYYMMDD."""
    if race_date is None:
        return None
    normalized = str(race_date).replace("-", "")
    try:
        if not re.fullmatch(r"^\d{8}$", normalized):
            raise ValueError("format")
        datetime.strptime(normalized, "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="検証日はYYYYMMDDまたはYYYY-MM-DD形式の実在日を指定してください。") from exc
    return normalized

@app.get("/api/history/audit")
async def prediction_audit(
    background_tasks: BackgroundTasks,
    limit: int = Query(default=288, ge=1, le=288),
    race_date: str | None = Query(default=None, pattern=r"^\d{4}-?\d{2}-?\d{2}$"),
):
    # Normalize compact API dates and native HTML date-input values.
    race_date = _normalize_audit_race_date(race_date)
    # Keep this read endpoint fast; external enrichment must not block it.
    try:
        # Run synchronous database aggregation outside the async event loop.
        # This keeps /api/health responsive while the audit snapshot is assembled.
        status = await asyncio.to_thread(
            provider.get_prediction_audit, limit, race_date
        )
    except Exception as exc:
        logger.exception("PREDICTION_AUDIT_STATUS_FAILED")
        raise HTTPException(
            status_code=503,
            detail=f"検証状況を集計できませんでした：{type(exc).__name__}: {str(exc)[:180]}",
        ) from exc

    # Result imports are started only by /api/history/audit/summary.
    # Do not launch a second BOATERS scraper from this snapshot endpoint:
    # it races the official published-results importer and can return 403.
    status["archive_refresh"] = None
    status["auto_prediction_status"] = dict(auto_prediction_status)
    status["daily_database_counts"] = await asyncio.to_thread(
        _get_daily_auto_prediction_counts,
        race_date or datetime.now(_AUTO_TZ).strftime("%Y%m%d"),
    )
    status["boaters_refresh"] = {
        "source": "BOATRACE_OPENAPI_RESULTS_FEED",
        "scheduled": 0,
        "note": "確定結果は公式公開結果フィードから取得します。未公開・欠損結果は未確定のまま残します。",
    }
    return status


@app.get("/api/history/failure-analysis")
async def prediction_failure_analysis(
    race_date: str | None = Query(default=None, pattern=r"^\d{4}-?\d{2}-?\d{2}$"),
):
    """Read all saved evaluated losing predictions for the 03-08 failure analysis."""
    normalized = _normalize_audit_race_date(race_date)
    try:
        return await asyncio.to_thread(provider.get_prediction_failure_analysis, normalized)
    except Exception as exc:
        logger.exception("PREDICTION_FAILURE_ANALYSIS_FAILED")
        raise HTTPException(status_code=503, detail=f"敗因分析データを取得できませんでした：{type(exc).__name__}") from exc


@app.get("/api/history/performance-degradation")
def prediction_performance_degradation(
    as_of: str | None = Query(default=None, pattern=r"^\d{8}$"),
):
    """Read-only model drift check: compare the latest 7 days with the preceding 7 days."""
    if not getattr(provider, "_db_available", False):
        return {
            "available": False, "reason": "database_unavailable",
            "min_sample_size": 20, "models": [],
        }
    try:
        end_date = datetime.strptime(as_of, "%Y%m%d").date() if as_of else datetime.now(ZoneInfo("Asia/Tokyo")).date()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。") from exc
    recent_start = (end_date - timedelta(days=6)).strftime("%Y%m%d")
    recent_end = end_date.strftime("%Y%m%d")
    baseline_start = (end_date - timedelta(days=13)).strftime("%Y%m%d")
    baseline_end = (end_date - timedelta(days=7)).strftime("%Y%m%d")
    model_keys = ("new_ai_v2", "legacy_ai", "rideside", "krestiva_character")

    def parse_list(raw):
        try:
            value = json.loads(raw or "[]") if isinstance(raw, (str, bytes, bytearray)) else raw
            return value if isinstance(value, list) else []
        except (TypeError, ValueError, json.JSONDecodeError):
            return []

    try:
        with provider._db_connect() as db:
            rows = db.execute(
                """SELECT p.model_key, p.heads_json, e.actual_order_json, p.race_date
                   FROM model_race_predictions p
                   INNER JOIN race_evaluations e
                     ON CAST(e.race_date AS TEXT)=CAST(p.race_date AS TEXT)
                    AND CAST(e.venue_code AS INTEGER)=CAST(p.venue_code AS INTEGER)
                    AND CAST(e.race_no AS INTEGER)=CAST(p.race_no AS INTEGER)
                   WHERE CAST(p.race_date AS TEXT) BETWEEN ? AND ?
                     AND e.actual_order_json IS NOT NULL
                     AND TRIM(CAST(e.actual_order_json AS TEXT)) NOT IN ('','[]','null')
                   ORDER BY p.race_date""",
                (baseline_start, recent_end),
            ).fetchall()
    except Exception as exc:
        logger.exception("PERFORMANCE_DEGRADATION_READ_FAILED")
        raise HTTPException(status_code=503, detail="性能検知データを読み込めませんでした。") from exc

    grouped = {key: {"recent": [], "baseline": []} for key in model_keys}
    for model_key, heads_raw, actual_raw, race_date in rows:
        if model_key not in grouped:
            continue
        heads = parse_list(heads_raw)
        actual = parse_list(actual_raw)
        if not heads or not actual:
            continue
        try:
            winner = int(actual[0])
            candidates = {int(value) for value in heads[:2]}
        except (TypeError, ValueError):
            continue
        hit = winner in candidates
        date_key = str(race_date).replace("-", "")[:8]
        if recent_start <= date_key <= recent_end:
            grouped[model_key]["recent"].append(hit)
        elif baseline_start <= date_key <= baseline_end:
            grouped[model_key]["baseline"].append(hit)

    min_sample = 20
    models = []
    for key in model_keys:
        recent = grouped[key]["recent"]
        baseline = grouped[key]["baseline"]
        recent_rate = round(sum(recent) / len(recent) * 100, 1) if recent else None
        baseline_rate = round(sum(baseline) / len(baseline) * 100, 1) if baseline else None
        delta = round(recent_rate - baseline_rate, 1) if recent_rate is not None and baseline_rate is not None else None
        enough = len(recent) >= min_sample and len(baseline) >= min_sample
        status = "insufficient_sample"
        if enough:
            status = "degradation_alert" if delta <= -10.0 else "stable_or_no_clear_decline"
        models.append({
            "model_key": key,
            "recent": {"start": recent_start, "end": recent_end, "evaluated_races": len(recent), "head_candidate_hit_rate": recent_rate},
            "baseline": {"start": baseline_start, "end": baseline_end, "evaluated_races": len(baseline), "head_candidate_hit_rate": baseline_rate},
            "delta_percentage_points": delta,
            "status": status,
        })
    return {
        "available": True,
        "as_of": recent_end,
        "metric": "winner_in_top_two_saved_model_heads",
        "min_sample_size_per_period": min_sample,
        "alert_threshold_percentage_points": -10.0,
        "models": models,
        "note": "確定結果と照合済みの独立モデル保存予想のみを集計。サンプル不足は判定保留。利益・回収率の低下を示す指標ではありません。",
    }


@app.get("/api/history/prediction-replay")
def prediction_replay(
    date: str = Query(..., pattern=r"^\d{8}$"),
    venue: str | None = Query(default=None, pattern=r"^\d{1,2}$"),
    race_no: int | None = Query(default=None, ge=1, le=12),
):
    """Read-only replay of original saved model forecasts and published results."""
    if not getattr(provider, "_db_available", False):
        return {"available": False, "races": [], "models": []}
    if (venue is None) != (race_no is None):
        raise HTTPException(status_code=422, detail="venueとrace_noはセットで指定してください。")
    try:
        with provider._db_connect() as db:
            if venue is None:
                rows = db.execute(
                    """SELECT p.venue_code,p.race_no,COUNT(DISTINCT p.model_key),
                              COUNT(DISTINCT CASE WHEN e.actual_order_json IS NOT NULL
                                AND TRIM(CAST(e.actual_order_json AS TEXT)) NOT IN ('','[]','null')
                                THEN p.model_key END)
                       FROM model_race_predictions p
                       LEFT JOIN race_evaluations e
                         ON CAST(e.race_date AS TEXT)=CAST(p.race_date AS TEXT)
                        AND CAST(e.venue_code AS INTEGER)=CAST(p.venue_code AS INTEGER)
                        AND CAST(e.race_no AS INTEGER)=CAST(p.race_no AS INTEGER)
                       WHERE REPLACE(CAST(p.race_date AS TEXT),'-','')=?
                       GROUP BY p.venue_code,p.race_no
                       ORDER BY CAST(p.venue_code AS INTEGER),p.race_no""",
                    (date,),
                ).fetchall()
                return {"available": True, "date": date, "races": [
                    {"venue_code": str(row[0]), "race_no": int(row[1]),
                     "model_count": int(row[2] or 0), "evaluated_model_count": int(row[3] or 0)}
                    for row in rows
                ]}
            rows = db.execute(
                """SELECT p.model_key,p.heads_json,p.ranking_json,p.tickets_json,
                          p.source_label,p.saved_at,e.actual_order_json
                   FROM model_race_predictions p
                   LEFT JOIN race_evaluations e
                     ON CAST(e.race_date AS TEXT)=CAST(p.race_date AS TEXT)
                    AND CAST(e.venue_code AS INTEGER)=CAST(p.venue_code AS INTEGER)
                    AND CAST(e.race_no AS INTEGER)=CAST(p.race_no AS INTEGER)
                   WHERE REPLACE(CAST(p.race_date AS TEXT),'-','')=?
                     AND CAST(p.venue_code AS INTEGER)=? AND p.race_no=?
                   ORDER BY p.model_key""",
                (date, int(venue), int(race_no)),
            ).fetchall()
        def parse_json(value, fallback):
            try:
                parsed = json.loads(value) if isinstance(value, (str, bytes, bytearray)) else value
                return parsed if parsed is not None else fallback
            except (TypeError, ValueError, json.JSONDecodeError):
                return fallback
        actual_order = []
        models = []
        for row in rows:
            actual = parse_json(row[6], [])
            if isinstance(actual, dict):
                actual = actual.get("finish_order") or actual.get("actual_order") or actual.get("order") or []
            if actual and isinstance(actual[0], list):
                actual = [item[0] for item in actual]
            if not actual_order and isinstance(actual, list):
                actual_order = [int(value) for value in actual if str(value).isdigit()]
            models.append({
                "model_key": str(row[0]),
                "heads": parse_json(row[1], []),
                "ranking": parse_json(row[2], []),
                "tickets": parse_json(row[3], []),
                "source_label": str(row[4] or ""),
                "saved_at": str(row[5] or ""),
            })
        return {"available": True, "date": date, "venue": str(int(venue)),
                "race_no": int(race_no), "actual_order": actual_order, "models": models}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("PREDICTION_REPLAY_READ_FAILED date=%s venue=%s race=%s", date, venue, race_no)
        raise HTTPException(status_code=503, detail="保存済み予想の再現データを読み込めませんでした。") from exc


@app.get("/api/history/performance-coverage")
def prediction_performance_coverage(
    as_of: str | None = Query(default=None, pattern=r"^\d{8}$"),
):
    """Read-only coverage counts for the two periods used by 07-07."""
    if not getattr(provider, "_db_available", False):
        return {"available": False, "reason": "database_unavailable", "models": []}
    end_date = datetime.strptime(as_of, "%Y%m%d").date() if as_of else datetime.now(ZoneInfo("Asia/Tokyo")).date()
    recent_start = (end_date - timedelta(days=6)).strftime("%Y%m%d")
    recent_end = end_date.strftime("%Y%m%d")
    baseline_start = (end_date - timedelta(days=13)).strftime("%Y%m%d")
    baseline_end = (end_date - timedelta(days=7)).strftime("%Y%m%d")
    model_keys = ("new_ai_v2", "legacy_ai", "rideside", "krestiva_character")
    try:
        with provider._db_connect() as db:
            rows = db.execute(
                """SELECT p.model_key,
                          CASE WHEN CAST(p.race_date AS TEXT) BETWEEN ? AND ? THEN 'recent' ELSE 'baseline' END AS period,
                          COUNT(*) AS saved_predictions,
                          SUM(CASE WHEN e.actual_order_json IS NOT NULL
                                    AND TRIM(CAST(e.actual_order_json AS TEXT)) NOT IN ('','[]','null')
                                   THEN 1 ELSE 0 END) AS evaluated_predictions
                   FROM model_race_predictions p
                   LEFT JOIN race_evaluations e
                     ON CAST(e.race_date AS TEXT)=CAST(p.race_date AS TEXT)
                    AND CAST(e.venue_code AS INTEGER)=CAST(p.venue_code AS INTEGER)
                    AND CAST(e.race_no AS INTEGER)=CAST(p.race_no AS INTEGER)
                   WHERE CAST(p.race_date AS TEXT) BETWEEN ? AND ?
                     AND p.model_key IN (?,?,?,?)
                   GROUP BY p.model_key, period""",
                (recent_start, recent_end, baseline_start, recent_end, *model_keys),
            ).fetchall()
    except Exception as exc:
        logger.exception("PERFORMANCE_COVERAGE_READ_FAILED")
        raise HTTPException(status_code=503, detail="比較データ蓄積状況を読み込めませんでした。") from exc
    grouped = {key: {"recent": {"saved": 0, "evaluated": 0}, "baseline": {"saved": 0, "evaluated": 0}} for key in model_keys}
    for model_key, period, saved, evaluated in rows:
        if model_key in grouped and period in ("recent", "baseline"):
            grouped[model_key][period] = {"saved": int(saved or 0), "evaluated": int(evaluated or 0)}
    models = []
    for key in model_keys:
        item = {"model_key": key}
        for period in ("recent", "baseline"):
            saved = grouped[key][period]["saved"]
            evaluated = grouped[key][period]["evaluated"]
            item[period] = {"saved_predictions": saved, "evaluated_predictions": evaluated, "pending_predictions": max(0, saved - evaluated)}
        models.append(item)
    return {
        "available": True,
        "recent": {"start": recent_start, "end": recent_end},
        "baseline": {"start": baseline_start, "end": baseline_end},
        "models": models,
        "note": "保存予想と確定結果照合の件数のみを表示します。予想履歴の復元・補完は行いません。",
    }


_audit_refresh_last_started = 0.0

_boaters_audit_repair_status = {"running": False, "last_run": None}
_boaters_audit_repair_task = None

async def _run_boaters_audit_repair(limit: int, race_date: str | None):
    """Import published daily results and reconcile saved predictions without relying on BOATERS."""
    global _boaters_audit_repair_status, _boaters_audit_repair_task
    target = race_date or datetime.now(_AUTO_TZ).strftime("%Y%m%d")
    started_at = datetime.now(_AUTO_TZ).isoformat(timespec="seconds")
    _boaters_audit_repair_status = {
        "running": True, "stage": "official_results", "date": target,
        "started_at": started_at, "boaters": None, "official": None, "error": None,
    }
    try:
        # The official results importer already evaluates matching saved predictions
        # in one bulk pass. Skip the duplicate pre-import reconciliation here;
        # run one reconciliation after import to catch older stored results.
        _boaters_audit_repair_status.update({
            "stage": "official_import",
            "message": "公開済み公式結果データを一括取得しています。",
        })
        # This importer reads the date's all-venue results feed, stores only
        # published finish orders, and evaluates matching pre-saved predictions.
        official_result = await provider.import_finished_results(target)
        _boaters_audit_repair_status.update({
            "stage": "reconcile",
            "message": "保存済み結果とAI予想を再照合しています。",
            "official": {
                "fetched": int(official_result.get("saved_races") or 0),
                "reevaluated_saved_results": int(official_result.get("evaluated_predictions") or 0),
                "diagnostics": {"pending_rows": None},
                "import_result": official_result,
            },
        })
        # Primary and scenario evaluations are now written by the importer's
        # single bulk database transaction; no second per-race reconciliation pass.
        official_summary = _boaters_audit_repair_status.get("official") or {}
        official_summary["diagnostics"] = {"pending_rows": None}
        _boaters_audit_repair_status.update({
            "running": False, "stage": "finished",
            "finished_at": datetime.now(_AUTO_TZ).isoformat(timespec="seconds"),
            "official": official_summary,
            "boaters": {"fetched": 0, "evaluated": 0, "diagnostics": {
                "available": False, "reason": "official_daily_results_feed_used"
            }},
            "error": None,
            "source_policy": "BOATRACE_OPENAPI_RESULTS_FEED",
            "message": "公開済み公式結果の保存とAI予想の照合が完了しました。未公開結果は未確定のままです。",
        })
        logger.info(
            "PREDICTION_AUDIT_REPAIR_FINISHED date=%s imported=%s evaluated=%s matched=%s",
            target, official_summary["fetched"],
            official_summary["reevaluated_saved_results"],
            "bulk",
        )
    except Exception as exc:
        logger.exception("PREDICTION_AUDIT_REPAIR_FAILED date=%s", target)
        _boaters_audit_repair_status.update({
            "running": False, "stage": "failed",
            "finished_at": datetime.now(_AUTO_TZ).isoformat(timespec="seconds"),
            "source_policy": "BOATRACE_OPENAPI_RESULTS_FEED",
            "error": f"{type(exc).__name__}: {str(exc)[:180]}",
        })
    finally:
        _boaters_audit_repair_task = None


@app.get("/api/history/audit/summary")
async def prediction_audit_summary(
    background_tasks: BackgroundTasks,
    limit: int = Query(default=288, ge=1, le=288),
    race_date: str | None = Query(default=None, pattern=r"^\d{4}-?\d{2}-?\d{2}$"),
):
    """Return compact counts and start one combined result refresh."""
    global _boaters_audit_repair_task, _boaters_audit_repair_status
    race_date = _normalize_audit_race_date(race_date)
    # Every explicit refresh request starts a new repair when no task is active.
    # Previously a completed same-day run left stage="finished", preventing retries.
    if _boaters_audit_repair_task is None and not _boaters_audit_repair_status.get("running"):
        _boaters_audit_repair_task = asyncio.create_task(
            _run_boaters_audit_repair(limit, race_date)
        )
    audit = await asyncio.to_thread(provider.get_prediction_audit, limit, race_date)
    items = audit.get("items") or []
    evaluated = sum(1 for item in items if item.get("state") == "evaluated")
    pending = len(items) - evaluated
    return {
        "date": race_date,
        "total": len(items),
        "evaluated": evaluated,
        "pending": pending,
        "audit_available": bool(audit.get("available")),
        "audit_reason": audit.get("reason"),
        "audit_state_counts": {
            "evaluated": evaluated,
            "pending": pending,
            "missing_state": sum(1 for item in items if not item.get("state")),
        },
        "database_backend": getattr(provider, "_db_backend", "unknown"),
        "refresh_running": bool(_boaters_audit_repair_status.get("running")),
        "refresh_stage": _boaters_audit_repair_status.get("stage", "starting"),
        "message": "Published results are imported from the official BOATRACE results feed and reconciled with saved predictions. Unavailable results remain unverified.",
    }


@app.get("/api/history/audit/repair/status")
async def prediction_audit_repair_status(race_date: str | None = Query(default=None, pattern=r"^\d{4}-?\d{2}-?\d{2}$")):
    race_date = _normalize_audit_race_date(race_date)
    """Return compact status for the combined BOATERS and official archive refresh."""
    status = _boaters_audit_repair_status
    if race_date is not None and status.get("date") not in (None, race_date):
        return {"date": race_date, "running": False, "stage": "not_started"}
    boaters = status.get("boaters") or {}
    if status.get("running"):
        live_boaters = getattr(provider, "_boaters_result_refresh_status", {}) or {}
        if live_boaters.get("date") in (None, status.get("date")):
            boaters = live_boaters
    official = status.get("official") or {}
    diagnostics = boaters.get("diagnostics") or {}
    import_progress = getattr(provider, "_finished_results_import_status", {}) or {}
    import_active = bool(import_progress.get("running")) and status.get("stage") == "official_import"
    return {
        "date": status.get("date"),
        "running": bool(status.get("running")),
        "stage": status.get("stage"),
        "progress_percent": int(import_progress.get("percent") or 0) if import_active else (90 if status.get("stage") == "reconcile" else 100 if status.get("stage") == "finished" else 0),
        "progress_message": import_progress.get("message") if import_active else status.get("message"),
        "boaters_processed": boaters.get("processed", diagnostics.get("attempted", 0)),
        "boaters_total": boaters.get("total", 0),
        "boaters_progress_percent": boaters.get("progress_percent", 0),
        "boaters_current_race": boaters.get("current_race"),
        "boaters_attempted": diagnostics.get("attempted", 0),
        "boaters_orders_parsed": diagnostics.get("orders_parsed", 0),
        "boaters_fetched": boaters.get("fetched", 0),
        "boaters_evaluated": boaters.get("evaluated", 0),
        "boaters_http_errors": diagnostics.get("http_errors", 0),
        "boaters_not_published": diagnostics.get("result_not_published", 0),
        "boaters_parse_empty": diagnostics.get("parse_empty", 0),
        "boaters_pages_ok": diagnostics.get("result_pages_ok", 0),
        "boaters_parse_samples": boaters.get("parse_samples", [])[:5],
        "boaters_not_published_samples": boaters.get("not_published_samples", [])[:10],
        "boaters_in_progress_samples": boaters.get("in_progress_samples", [])[:10],
        "boaters_http_error_samples": boaters.get("http_error_samples", [])[:10],
        "boaters_missing_slug_samples": boaters.get("missing_slug_samples", [])[:10],
        "official_fetched": official.get("fetched", 0),
        "official_reevaluated": official.get("reevaluated_saved_results", 0),
        "official_missing": (official.get("diagnostics") or {}).get("archive_result_missing", 0),
        "official_invalid": (official.get("diagnostics") or {}).get("archive_result_invalid", 0),
        "official_fetch_failed": (official.get("diagnostics") or {}).get("archive_fetch_failed", 0),
        "official_payout_pages_fetched": (official.get("official_payout_page") or {}).get("pages_fetched", 0),
        "official_payout_results_imported": (official.get("official_payout_page") or {}).get("results_imported", 0),
        "official_payout_fetch_errors": (official.get("official_payout_page") or {}).get("fetch_errors", [])[:5],
        "pending_after_refresh": (official.get("diagnostics") or {}).get("pending_rows"),
        "error": status.get("error"),
        "finished_at": status.get("finished_at"),
    }


_historical_backtest_status = {"running": False, "date": None, "processed": 0, "total": 0, "result": None, "error": None}
_historical_backtest_task = None


async def _run_historical_prediction_backtest(race_date: str):
    global _historical_backtest_status
    try:
        if not getattr(provider, "_db_available", False):
            raise RuntimeError("履歴DBに接続できません。")
        with provider._db_connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS race_backtest_predictions (
                race_date TEXT NOT NULL, venue_code TEXT NOT NULL, race_no INTEGER NOT NULL,
                ranking_json TEXT NOT NULL, heads_json TEXT NOT NULL, tickets_json TEXT NOT NULL,
                actual_order_json TEXT NOT NULL, head_hit INTEGER NOT NULL,
                head_candidate_hit INTEGER NOT NULL, rideside_hit INTEGER NOT NULL,
                exhibition_count INTEGER NOT NULL, st_count INTEGER NOT NULL,
                source TEXT NOT NULL, created_at TEXT NOT NULL,
                PRIMARY KEY (race_date, venue_code, race_no))""")
        venues_data = await provider.get_today_venues(race_date, force_refresh=True)
        venue_map = venues_data.get("venues") or {}
        totals = {
            "date": race_date, "venues": len(venue_map), "scheduled_races": 0,
            "already_official_saved": 0, "recomputed": 0, "insufficient_preview": 0,
            "result_missing": 0, "errors": 0, "items": [],
            "note": "参考バックテスト。事前保存済みAI予想の正式成績・累計成績には混ぜていません。"
        }
        races = []
        for venue_code in sorted(venue_map, key=lambda x: int(x)):
            try:
                venue_races = await provider.get_venue_races(str(int(venue_code)), race_date)
                for item in venue_races.get("races") or []:
                    race_no = int(item.get("race_no") or 0)
                    if race_no in range(1, 13):
                        races.append((str(int(venue_code)), race_no, item))
            except Exception as exc:
                totals["errors"] += 1
                totals["items"].append({"venue_code": str(venue_code), "status": "開催情報取得エラー", "error": f"{type(exc).__name__}: {str(exc)[:100]}"})
        totals["scheduled_races"] = len(races)
        _historical_backtest_status.update({"total": len(races), "processed": 0})
        for venue_code, race_no, race_item in races:
            try:
                if provider.has_saved_prediction(race_date, venue_code, race_no):
                    totals["already_official_saved"] += 1
                    continue
                actual = provider._extract_actual_order(race_item.get("result_data"))
                if not actual or len(actual) < 3:
                    totals["result_missing"] += 1
                    totals["items"].append({"venue_code": venue_code, "race_no": race_no, "status": "結果データ不足"})
                    continue
                race, _historical_odds = await provider._load(venue_code, race_no, race_date=race_date, force_refresh=False)
                race.race_date = race_date
                exhibition_count = sum(1 for boat in race.boats if boat.exhibition_time is not None)
                st_count = sum(1 for boat in race.boats if boat.start_timing is not None)
                if len(race.boats) != 6 or exhibition_count < 6 or st_count < 6:
                    totals["insufficient_preview"] += 1
                    totals["items"].append({"venue_code": venue_code, "race_no": race_no, "status": "展示・ST不足", "exhibition_count": exhibition_count, "st_count": st_count})
                    continue
                ranking = rank_boats(race.boats)
                if not ranking or ranking[0]["score"] == ranking[-1]["score"]:
                    totals["insufficient_preview"] += 1
                    totals["items"].append({"venue_code": venue_code, "race_no": race_no, "status": "順位判定不可"})
                    continue
                heads = [int(row["boat"]) for row in ranking[:2]]
                tickets = candidate_tickets(heads)
                actual_ticket = "-".join(str(x) for x in actual[:3])
                head_hit = int(heads[0] == actual[0])
                candidate_hit = int(actual[0] in heads)
                rideside_hit = int(actual_ticket in set(tickets))
                with provider._db_connect() as db:
                    db.execute("""INSERT INTO race_backtest_predictions
                        (race_date,venue_code,race_no,ranking_json,heads_json,tickets_json,actual_order_json,
                         head_hit,head_candidate_hit,rideside_hit,exhibition_count,st_count,source,created_at)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(race_date,venue_code,race_no) DO UPDATE SET
                         ranking_json=excluded.ranking_json,heads_json=excluded.heads_json,
                         tickets_json=excluded.tickets_json,actual_order_json=excluded.actual_order_json,
                         head_hit=excluded.head_hit,head_candidate_hit=excluded.head_candidate_hit,
                         rideside_hit=excluded.rideside_hit,exhibition_count=excluded.exhibition_count,
                         st_count=excluded.st_count,source=excluded.source,created_at=excluded.created_at""",
                        (race_date, venue_code, race_no, json.dumps(ranking, ensure_ascii=False),
                         json.dumps(heads), json.dumps(tickets), json.dumps(actual), head_hit,
                         candidate_hit, rideside_hit, exhibition_count, st_count,
                         "Boatrace Open API archive (historical recomputation)",
                         datetime.now(_AUTO_TZ).isoformat(timespec="seconds")))
                totals["recomputed"] += 1
                totals["items"].append({"venue_code": venue_code, "race_no": race_no, "status": "参考再計算完了",
                    "predicted_heads": heads, "actual_order": actual[:3], "head_hit": bool(head_hit),
                    "head_candidate_hit": bool(candidate_hit), "rideside_hit": bool(rideside_hit)})
            except Exception as exc:
                totals["errors"] += 1
                totals["items"].append({"venue_code": venue_code, "race_no": race_no, "status": "取得エラー", "error": f"{type(exc).__name__}: {str(exc)[:100]}"})
            finally:
                _historical_backtest_status["processed"] += 1
                await asyncio.sleep(0)
        with provider._db_connect() as db:
            row = db.execute("""SELECT COUNT(*), SUM(head_hit), SUM(head_candidate_hit), SUM(rideside_hit)
                FROM race_backtest_predictions WHERE race_date=?""", (race_date,)).fetchone()
        total = int(row[0] or 0)
        totals.update({"backtest_total": total, "head_hits": int(row[1] or 0),
            "head_candidate_hits": int(row[2] or 0), "rideside_hits": int(row[3] or 0)})
        totals["head_hit_rate"] = round(100 * totals["head_hits"] / total, 1) if total else None
        totals["head_candidate_hit_rate"] = round(100 * totals["head_candidate_hits"] / total, 1) if total else None
        totals["rideside_hit_rate"] = round(100 * totals["rideside_hits"] / total, 1) if total else None
        _historical_backtest_status.update({"running": False, "result": totals, "error": None})
    except Exception as exc:
        _historical_backtest_status.update({"running": False, "error": f"{type(exc).__name__}: {str(exc)[:250]}"})


def _compute_course_shadow_compare(race_date: str | None = None):
    """Leakage-safe shadow comparison rebuilt from official K-file starts before each race."""
    if race_date is not None:
        try:
            datetime.strptime(race_date, "%Y%m%d")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。") from exc
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="履歴DBに接続できません。")

    if not race_date:
        raise HTTPException(status_code=422, detail="比較対象日はYYYYMMDD形式で指定してください。")
    query = """
        SELECT p.race_date,p.venue_code,p.race_no,p.ranking_json,
               p.feature_evidence_json,e.actual_order_json
        FROM race_predictions p
        JOIN race_evaluations e
          ON p.race_date=e.race_date AND p.venue_code=e.venue_code AND p.race_no=e.race_no
        WHERE p.race_date=?
        ORDER BY p.race_date,p.venue_code,p.race_no
    """
    with provider._db_connect() as db:
        saved = db.execute(query, (race_date,)).fetchall()
        target_rows = db.execute("""
            SELECT venue_code,race_no,boat_no,racer_number,course_no
            FROM official_k_results WHERE race_date=?
        """, (race_date,)).fetchall()
        name_rows = db.execute("""
            SELECT racer_name, racer_number FROM official_k_results
            WHERE racer_name IS NOT NULL AND racer_name <> ''
            GROUP BY racer_name, racer_number
        """).fetchall()
        history_cursor = db.execute("""
            SELECT race_date,venue_code,race_no,racer_number,course_no,finish,start_timing
            FROM official_k_results WHERE race_date < ?
            ORDER BY race_date,venue_code,race_no
        """, (race_date,))
        prior_course_stats={}
        active_key=None
        active_rows=[]
        def flush_prior_race(rows):
            if not rows:
                return
            valid=[]
            for idx,row in enumerate(rows):
                st=str(row[6] or "").strip().upper()
                if st and not st.startswith("F"):
                    try: valid.append((idx,float(st)))
                    except ValueError: pass
            valid.sort(key=lambda x:x[1])
            ranks={idx:rank for rank,(idx,_) in enumerate(valid,1)}
            for idx,row in enumerate(rows):
                try:
                    racer_no=int(row[3]); course_no=int(row[4])
                    item=prior_course_stats.setdefault((racer_no,course_no),
                        {"starts":0,"top3":0,"st_sum":0.0,"st_count":0,"rank_sum":0.0,"rank_count":0})
                    item["starts"]+=1
                    place=int(row[5]) if str(row[5]).isdigit() else None
                    item["top3"]+=int(place is not None and place<=3)
                    st=str(row[6] or "").strip().upper()
                    if st and not st.startswith("F"):
                        item["st_sum"]+=float(st); item["st_count"]+=1
                    if idx in ranks:
                        item["rank_sum"]+=ranks[idx]; item["rank_count"]+=1
                except (TypeError,ValueError):
                    continue
        for row in history_cursor:
            key=(str(row[0]),str(row[1]).zfill(2),int(row[2]))
            if active_key is not None and key!=active_key:
                flush_prior_race(active_rows); active_rows=[]
            active_key=key
            active_rows.append(row)
        flush_prior_race(active_rows)
    name_to_numbers={}
    for racer_name,racer_number in name_rows:
        normalized=re.sub(r"\\s+","",unicodedata.normalize("NFKC",str(racer_name or "")))
        if normalized:
            name_to_numbers.setdefault(normalized,set()).add(int(racer_number))
    unique_name_to_number={name:next(iter(numbers)) for name,numbers in name_to_numbers.items() if len(numbers)==1}
    target_race_rows={}
    for venue,rn,boat_no,racer_no,course in target_rows:
        try:
            key=(race_date,str(venue).zfill(2),int(rn))
            target_race_rows.setdefault(key,{})[int(boat_no)]=(int(racer_no),int(course) if course is not None else None)
        except (TypeError,ValueError):
            continue
    totals={
        "date":race_date or "all","evaluated_races":0,"eligible_shadow_races":0,
        "excluded_missing_historical_course_data":0,
        "missing_boat_reasons":{"missing_official_racer_id":0,"missing_saved_entry_course":0,"prior_starts_below_3":0},
        "racer_number_sources":{"saved_prediction_snapshot":0,"unique_official_name_match":0,"same_day_official_k":0},
        "entry_course_sources":{"saved_prediction_snapshot":0,"same_day_official_k":0},
        "missing_boat_samples":[],
        "rank_change_samples":[],
        "current":{"head_hits":0,"candidate_hits":0,"rideside_hits":0},
        "experimental":{"head_hits":0,"candidate_hits":0,"rideside_hits":0},
        "focused_model":{"six_ticket_hits":0,"head1_wins":0,"head1_six_hits":0,"head2_wins":0,"head2_six_hits":0},
        "ranking_diagnostics":{
            "races_with_any_rank_change":0,
            "first_place_changed":0,
            "top_two_members_changed":0,
            "current_only_head_hit":0,
            "experimental_only_head_hit":0,
            "current_only_candidate_hit":0,
            "experimental_only_candidate_hit":0,
            "current_only_rideside_hit":0,
            "experimental_only_rideside_hit":0
        },
    }
    for row in saved:
        try:
            d,venue,rn,ranking_json,evidence_json,actual_json=row
            ranking=json.loads(ranking_json or "[]")
            evidence=json.loads(evidence_json or "{}")
            actual=json.loads(actual_json or "[]")
            if len(actual)<3 or len(evidence)!=6:
                continue
            current=sorted(ranking,key=lambda x:(-float(x.get("score") or 0),int(x["boat"])))
            if len(current)!=6:
                continue
            totals["evaluated_races"]+=1

            # Racer numbers are read from this race's official K file only as IDs;
            # all performance metrics below come strictly from earlier dates.
            target_rows=target_race_rows.get((str(d),str(venue).zfill(2),int(rn)),{})
            # Only prior-date official starts contribute performance metrics.
            boats=[]
            missing=[]
            for boat_no in range(1,7):
                ev=evidence.get(str(boat_no)) or {}
                features=dict(ev.get("features") or {})
                racer_no=features.get("racer_number") or ev.get("racer_number")
                racer_source="saved_prediction_snapshot" if racer_no else None
                if not racer_no:
                    normalized_name=re.sub(r"\s+","",unicodedata.normalize("NFKC",str(ev.get("racer") or "")))
                    racer_no=unique_name_to_number.get(normalized_name)
                    if racer_no:
                        racer_source="unique_official_name_match"
                if racer_source:
                    totals["racer_number_sources"][racer_source]+=1
                course=features.get("course_number")
                target_entry=target_rows.get(boat_no)
                if target_entry:
                    target_racer_no,target_course_no=target_entry
                    if racer_no is None:
                        racer_no=target_racer_no
                        totals["racer_number_sources"]["same_day_official_k"]+=1
                    if course is None:
                        course=target_course_no
                        totals["entry_course_sources"]["same_day_official_k"]+=1
                    else:
                        totals["entry_course_sources"]["saved_prediction_snapshot"]+=1
                elif course is not None:
                    totals["entry_course_sources"]["saved_prediction_snapshot"]+=1
                reason=None
                starts=0
                if racer_no is None:
                    reason="missing_official_racer_id"
                elif course is None:
                    reason="missing_saved_entry_course"
                else:
                    stats=prior_course_stats.get((racer_no,int(course)))
                    starts=int(stats["starts"]) if stats else 0
                    if starts<3:
                        reason="prior_starts_below_3"
                if reason:
                    missing.append(boat_no)
                    totals["missing_boat_reasons"][reason]+=1
                    if len(totals["missing_boat_samples"])<60:
                        totals["missing_boat_samples"].append({
                            "race_date":str(d),"venue_code":str(venue).zfill(2),
                            "race_no":int(rn),"boat_no":boat_no,
                            "racer_number":racer_no,"entry_course":course,
                            "prior_starts":starts,"reason":reason,
                        })
                    continue
                n=stats["starts"]
                features.update({
                    "boat":boat_no,"racer":ev.get("racer") or "",
                    "racer_number":racer_no,
                    "entry_course_top3_rate":stats["top3"]*100/n,
                    "entry_course_average_st":(stats["st_sum"]/stats["st_count"]) if stats["st_count"] else None,
                    "entry_course_start_order":(stats["rank_sum"]/stats["rank_count"]) if stats["rank_count"] else None,
                })
                boats.append(Boat(**features))
            if missing or len(boats)!=6:
                totals["excluded_missing_historical_course_data"]+=1
                continue
            experimental=rank_boats(boats)
            experimental_order=sorted(experimental,key=lambda x:(-float(x["experimental_score"]),int(x["boat"])))
            current_order=[int(x["boat"]) for x in current]
            experimental_order_boats=[int(x["boat"]) for x in experimental_order]
            current_heads=current_order[:2]
            experimental_heads=experimental_order_boats[:2]
            actual_head=int(actual[0])
            actual_ticket="-".join(str(int(x)) for x in actual[:3])
            current_head_hit=current_heads[0]==actual_head
            experimental_head_hit=experimental_heads[0]==actual_head
            current_candidate_hit=actual_head in current_heads
            experimental_candidate_hit=actual_head in experimental_heads
            current_rideside_hit=actual_ticket in set(candidate_tickets(current_heads))
            experimental_rideside_hit=actual_ticket in set(candidate_tickets(experimental_heads))
            # Shadow 6-ticket strategy: retain both experimental head candidates.
            # Select the top three RIDE SIDE combinations for each head, then
            # interleave them so the fixed-budget rounding remainder is split.
            focused_by_head=[]
            for head in experimental_heads:
                head_tickets=candidate_tickets([head])
                head_tickets.sort(
                    key=lambda ticket: tuple(experimental_order_boats.index(int(part)) for part in ticket.split("-"))
                )
                focused_by_head.append(head_tickets[:3])
            focused_tickets=(
                [focused_by_head[0][0],focused_by_head[1][0],
                 focused_by_head[0][1],focused_by_head[1][1],
                 focused_by_head[0][2],focused_by_head[1][2]]
                if len(focused_by_head)==2 and all(len(items)==3 for items in focused_by_head)
                else []
            )
            focused_six_ticket_hit=actual_ticket in set(focused_tickets)
            if actual_head==experimental_heads[0]:
                totals["focused_model"]["head1_wins"]+=1
                totals["focused_model"]["head1_six_hits"]+=int(focused_six_ticket_hit)
            elif actual_head==experimental_heads[1]:
                totals["focused_model"]["head2_wins"]+=1
                totals["focused_model"]["head2_six_hits"]+=int(focused_six_ticket_hit)
            diag=totals["ranking_diagnostics"]
            diag["races_with_any_rank_change"]+=int(current_order!=experimental_order_boats)
            diag["first_place_changed"]+=int(current_order[0]!=experimental_order_boats[0])
            diag["top_two_members_changed"]+=int(set(current_heads)!=set(experimental_heads))
            diag["current_only_head_hit"]+=int(current_head_hit and not experimental_head_hit)
            diag["experimental_only_head_hit"]+=int(experimental_head_hit and not current_head_hit)
            diag["current_only_candidate_hit"]+=int(current_candidate_hit and not experimental_candidate_hit)
            diag["experimental_only_candidate_hit"]+=int(experimental_candidate_hit and not current_candidate_hit)
            diag["current_only_rideside_hit"]+=int(current_rideside_hit and not experimental_rideside_hit)
            diag["experimental_only_rideside_hit"]+=int(experimental_rideside_hit and not current_rideside_hit)
            if current_order!=experimental_order_boats and len(totals["rank_change_samples"])<60:
                current_rank_by_boat={boat_no:index+1 for index,boat_no in enumerate(current_order)}
                experimental_rank_by_boat={boat_no:index+1 for index,boat_no in enumerate(experimental_order_boats)}
                actual_rank_by_boat={int(boat_no):index+1 for index,boat_no in enumerate(actual)}
                evidence_by_boat={int(x["boat"]):x for x in experimental}
                boat_changes=[]
                for boat_no in range(1,7):
                    item=evidence_by_boat[boat_no]
                    course_evidence=item.get("experimental_course_evidence") or {}
                    boat_changes.append({
                        "boat_no":boat_no,
                        "current_rank":current_rank_by_boat[boat_no],
                        "experimental_rank":experimental_rank_by_boat[boat_no],
                        "rank_delta":current_rank_by_boat[boat_no]-experimental_rank_by_boat[boat_no],
                        "actual_finish":actual_rank_by_boat.get(boat_no),
                        "entry_course_top3_rate":course_evidence.get("entry_course_top3_rate"),
                        "entry_course_average_st":course_evidence.get("entry_course_average_st"),
                        "entry_course_start_order":course_evidence.get("entry_course_start_order"),
                        "experimental_score":item.get("experimental_score"),
                        "base_score":item.get("score")
                    })
                totals["rank_change_samples"].append({
                    "race_date":str(d),
                    "venue_code":str(venue).zfill(2),
                    "race_no":int(rn),
                    "actual_order":[int(x) for x in actual[:3]],
                    "current_order":current_order,
                    "experimental_order":experimental_order_boats,
                    "first_place_changed":current_order[0]!=experimental_order_boats[0],
                    "top_two_members_changed":set(current_heads)!=set(experimental_heads),
                    "current_head_hit":current_head_hit,
                    "experimental_head_hit":experimental_head_hit,
                    "current_candidate_hit":current_candidate_hit,
                    "experimental_candidate_hit":experimental_candidate_hit,
                    "current_rideside_hit":current_rideside_hit,
                    "experimental_rideside_hit":experimental_rideside_hit,
                    "boats":boat_changes
                })
            for key,heads in (("current",current_heads),("experimental",experimental_heads)):
                totals[key]["head_hits"]+=int(heads[0]==actual_head)
                totals[key]["candidate_hits"]+=int(actual_head in heads)
                totals[key]["rideside_hits"]+=int(actual_ticket in set(candidate_tickets(heads)))
            totals["focused_model"]["six_ticket_hits"]+=int(focused_six_ticket_hit)
            totals["eligible_shadow_races"]+=1
        except (TypeError,ValueError,KeyError,AttributeError):
            totals["excluded_missing_historical_course_data"]+=1

    n=totals["eligible_shadow_races"]
    for key in ("current","experimental"):
        metrics=totals[key]
        metrics["head_hit_rate"]=round(metrics["head_hits"]*100/n,1) if n else None
        metrics["candidate_hit_rate"]=round(metrics["candidate_hits"]*100/n,1) if n else None
        metrics["rideside_hit_rate"]=round(metrics["rideside_hits"]*100/n,1) if n else None
    focused=totals["focused_model"]
    focused["six_ticket_hit_rate"]=round(focused["six_ticket_hits"]*100/n,1) if n else None
    focused["head1_conditional_six_hit_rate"]=round(focused["head1_six_hits"]*100/focused["head1_wins"],1) if focused["head1_wins"] else None
    focused["head2_conditional_six_hit_rate"]=round(focused["head2_six_hits"]*100/focused["head2_wins"],1) if focused["head2_wins"] else None
    focused["races"]=n
    totals["ranking_diagnostics"]["rank_change_rate"]=round(
        totals["ranking_diagnostics"]["races_with_any_rank_change"]*100/n,1
    ) if n else None
    totals["ranking_diagnostics"]["first_place_change_rate"]=round(
        totals["ranking_diagnostics"]["first_place_changed"]*100/n,1
    ) if n else None
    totals["ranking_diagnostics"]["top_two_change_rate"]=round(
        totals["ranking_diagnostics"]["top_two_members_changed"]*100/n,1
    ) if n else None
    totals["minimum_prior_starts_per_racer_course"]=3
    totals["missing_boat_sample_limit"]=60
    totals["method"]="公式Kファイルの対象レース開催日前データのみ。進入コース別3走以上を条件に、3連対率・平均ST・平均ST順位を再計算。"
    totals["note"]="現行AIと実験AIは同じ保存済み6艇データで比較。過去の実STは対象レースの予想入力には使用せず、対象日より前の履歴集計にのみ使用。"
    return totals


def _run_course_shadow_compare_job(job_id: str, race_date: str):
    """Run the expensive shadow comparison after returning HTTP 202 to the client."""
    now = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
    try:
        with provider._db_connect() as db:
            db.execute("""
                UPDATE course_shadow_compare_jobs
                SET status='running', started_at=?, updated_at=?, error=NULL
                WHERE job_id=?
            """, (now, now, job_id))
        result = _compute_course_shadow_compare(race_date)
        finished = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
        with provider._db_connect() as db:
            db.execute("""
                UPDATE course_shadow_compare_jobs
                SET status='completed', result_json=?, finished_at=?, updated_at=?, error=NULL
                WHERE job_id=?
            """, (json.dumps(result, ensure_ascii=False), finished, finished, job_id))
    except Exception as exc:
        logger.exception("COURSE_SHADOW_COMPARE_JOB_FAILED job_id=%s", job_id)
        failed = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
        try:
            with provider._db_connect() as db:
                db.execute("""
                    UPDATE course_shadow_compare_jobs
                    SET status='failed', error=?, finished_at=?, updated_at=?
                    WHERE job_id=?
                """, (f"{type(exc).__name__}: {str(exc)[:300]}", failed, failed, job_id))
        except Exception:
            logger.exception("COURSE_SHADOW_COMPARE_JOB_STATUS_SAVE_FAILED job_id=%s", job_id)


@app.on_event("startup")
async def resume_interrupted_course_shadow_compare_jobs():
    """Resume queued/running comparison jobs after a Render restart."""
    if not getattr(provider, "_db_available", False):
        logger.warning("COURSE_SHADOW_COMPARE_RESUME_SKIPPED database_unavailable")
        return
    try:
        def load_interrupted_jobs():
            with provider._db_connect() as db:
                db.execute("""
                    CREATE TABLE IF NOT EXISTS course_shadow_compare_jobs (
                        job_id TEXT PRIMARY KEY, race_date TEXT NOT NULL, status TEXT NOT NULL,
                        created_at TEXT NOT NULL, started_at TEXT, updated_at TEXT NOT NULL,
                        finished_at TEXT, result_json TEXT, error TEXT
                    )
                """)
                rows = db.execute("""
                    SELECT job_id, race_date FROM course_shadow_compare_jobs
                    WHERE status IN ('queued','running')
                    ORDER BY created_at
                """).fetchall()
                return rows
        rows = await asyncio.to_thread(load_interrupted_jobs)
        if not rows:
            logger.info("COURSE_SHADOW_COMPARE_NO_INTERRUPTED_JOBS")
            return
        logger.warning("COURSE_SHADOW_COMPARE_RESUMING count=%s", len(rows))
        for job_id, race_date in rows:
            # Reset status first so the job remains recoverable if this process restarts again.
            now = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
            def reset_job(jid=job_id, updated=now):
                with provider._db_connect() as db:
                    db.execute("""
                        UPDATE course_shadow_compare_jobs
                        SET status='queued', updated_at=?, error=NULL
                        WHERE job_id=? AND status IN ('queued','running')
                    """, (updated, jid))
            await asyncio.to_thread(reset_job)
            asyncio.create_task(asyncio.to_thread(_run_course_shadow_compare_job, job_id, race_date))
    except Exception:
        logger.exception("COURSE_SHADOW_COMPARE_RESUME_FAILED")


@app.post("/api/history/course-shadow/compare/start", status_code=202)
def start_course_shadow_compare(
    background_tasks: BackgroundTasks,
    race_date: str = Query(..., pattern=r"^\d{8}$"),
):
    try:
        datetime.strptime(race_date, "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。") from exc
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="履歴DBに接続できません。")
    job_id = secrets.token_hex(16)
    now = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
    try:
        with provider._db_connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS course_shadow_compare_jobs (
                    job_id TEXT PRIMARY KEY, race_date TEXT NOT NULL, status TEXT NOT NULL,
                    created_at TEXT NOT NULL, started_at TEXT, updated_at TEXT NOT NULL,
                    finished_at TEXT, result_json TEXT, error TEXT
                )
            """)
            # Reuse an active comparison for the same date to prevent duplicate heavy work.
            active = db.execute("""
                SELECT job_id, status FROM course_shadow_compare_jobs
                WHERE race_date=? AND status IN ('queued','running')
                ORDER BY created_at DESC LIMIT 1
            """, (race_date,)).fetchone()
            if active:
                return {"job_id": active[0], "status": active[1], "race_date": race_date, "reused": True}
            db.execute("""
                INSERT INTO course_shadow_compare_jobs
                (job_id,race_date,status,created_at,updated_at)
                VALUES (?,?, 'queued', ?, ?)
            """, (job_id, race_date, now, now))
    except Exception as exc:
        logger.exception("COURSE_SHADOW_COMPARE_JOB_CREATE_FAILED")
        raise HTTPException(status_code=503, detail="比較ジョブを保存できませんでした。") from exc
    background_tasks.add_task(_run_course_shadow_compare_job, job_id, race_date)
    return {"job_id": job_id, "status": "queued", "race_date": race_date, "reused": False}


@app.get("/api/history/course-shadow/compare/status/{job_id}")
def course_shadow_compare_job_status(job_id: str):
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="履歴DBに接続できません。")
    try:
        with provider._db_connect() as db:
            row = db.execute("""
                SELECT race_date,status,created_at,started_at,updated_at,finished_at,result_json,error
                FROM course_shadow_compare_jobs WHERE job_id=?
            """, (job_id,)).fetchone()
    except Exception as exc:
        raise HTTPException(status_code=503, detail="比較ジョブの状態を取得できません。") from exc
    if not row:
        raise HTTPException(status_code=404, detail="比較ジョブが見つかりません。")
    race_date,status,created_at,started_at,updated_at,finished_at,result_json,error = row
    result = json.loads(result_json) if result_json else None
    return {"job_id": job_id, "race_date": race_date, "status": status,
            "created_at": created_at, "started_at": started_at, "updated_at": updated_at,
            "finished_at": finished_at, "result": result, "error": error}


@app.get("/api/history/course-shadow/compare")
def course_shadow_compare(
    race_date: str | None = Query(default=None, pattern=r"^\d{8}$"),
):
    # Backward-compatible synchronous endpoint; the app UI uses the background job API.
    return _compute_course_shadow_compare(race_date)


@app.post("/api/history/backtest/rebuild")
async def start_historical_prediction_backtest(race_date: str = Query(..., pattern=r"^\d{8}$")):
    global _historical_backtest_task, _historical_backtest_status
    try:
        datetime.strptime(race_date, "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="日付が正しくありません。") from exc
    if _historical_backtest_status.get("running"):
        if _historical_backtest_status.get("date") == race_date:
            return {"accepted": True, "already_running": True}
        raise HTTPException(status_code=409, detail="別の日付の参考再計算が実行中です。")
    _historical_backtest_status = {"running": True, "date": race_date, "processed": 0, "total": 0, "result": None, "error": None}
    _historical_backtest_task = asyncio.create_task(_run_historical_prediction_backtest(race_date))
    return {"accepted": True, "already_running": False}




def _add_ticket_count_comparison(comparison, tickets, odds_map, winning, budget):
    """Compare ordered prefixes of the saved ticket list at 14/18/28 points."""
    for count in (14, 18, 28):
        if len(tickets) < count:
            comparison[str(count)]["excluded"] += 1
            continue
        selected = tickets[:count]
        hit = winning in selected and winning in odds_map
        winning_odds = odds_map.get(winning)
        unit_count = budget // 100
        base_each = unit_count // count
        remainder = unit_count % count
        flat = {ticket: (base_each + (1 if index < remainder else 0)) * 100
                for index, ticket in enumerate(selected)}
        flat = {ticket: stake for ticket, stake in flat.items() if stake > 0}
        flat_cost = sum(flat.values())
        flat_return = int(round(flat.get(winning, 0) * winning_odds)) if hit else 0

        minimum_budget = count * 100
        low, high = 0, budget * max(odds_map[ticket] for ticket in selected)
        allocation = {ticket: 100 for ticket in selected}
        if minimum_budget <= budget:
            while low <= high:
                target = (low + high) // 2
                candidate = {
                    ticket: max(100, int((target / odds_map[ticket] + 99.999999) // 100) * 100)
                    for ticket in selected
                }
                if sum(candidate.values()) <= budget:
                    allocation = candidate
                    low = target + 1
                else:
                    high = target - 1
        be_cost = sum(allocation.values())
        be_return = int(round(allocation.get(winning, 0) * winning_odds)) if hit else 0
        for name, cost, returned in (
            ("flat", flat_cost, flat_return),
            ("break_even", be_cost, be_return),
        ):
            bucket = comparison[str(count)][name]
            bucket["races"] += 1
            bucket["stake"] += cost
            bucket["estimated_return"] += returned
            bucket["profit"] += returned - cost
            if hit:
                bucket["hits"] += 1
                if returned < cost:
                    bucket["tragami"] += 1



@app.get("/api/diagnostics/data-confidence")
def data_confidence_status():
    """Read-only health summary for data persistence and acquisition workers."""
    storage = provider.get_history_storage_status()
    apify_today = dict(_APIFY_TODAY_ODDS_STATUS)
    backfill = dict(_APIFY_BACKTEST_BATCH_STATUS)
    boaters = dict(_boaters_ai_realtime_status)
    warnings = []
    if not storage.get("enabled"):
        warnings.append("履歴DBに接続できません。予想・結果・オッズの保存状態を確認してください。")
    elif storage.get("persistence") != "managed":
        warnings.append("保存先が一時DBです。再起動・再デプロイで履歴が失われる可能性があります。")
    if apify_today.get("state") == "blocked":
        warnings.append("当日Apify取得が停止状態です。")
    if apify_today.get("last_error"):
        warnings.append("当日Apify取得にエラーがあります。")
    if boaters.get("last_error"):
        warnings.append("BOATERS AI自動取得にエラーがあります。")
    return {
        "checked_at": datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds"),
        "database": {
            "enabled": bool(storage.get("enabled")),
            "backend": storage.get("backend"),
            "persistence": storage.get("persistence"),
            "connection_error": storage.get("connection_error"),
        },
        "apify_today": {key: apify_today.get(key) for key in
                        ("state", "attempted", "completed", "incomplete", "failed", "last_scan_at", "last_error")},
        "apify_backfill": {key: backfill.get(key) for key in
                           ("state", "start_date", "end_date", "eligible", "already_complete", "remaining",
                            "attempted", "saved", "failed", "current", "last_error")},
        "boaters_ai": {key: boaters.get(key) for key in
                       ("running", "checked", "saved", "waiting", "last_check_at", "last_error")},
        "warnings": warnings,
        "note": "取得元の応答・DB保存状態の診断です。個別レースの展示/ST/オッズの鮮度を保証するものではありません。",
    }


@app.get("/api/history/head-confidence")
def head_confidence_history(
    start_date: str = Query(..., pattern=r"^\d{8}$"),
    end_date: str = Query(..., pattern=r"^\d{8}$"),
):
    """Read-only historical accuracy for saved first-head and selected head candidates."""
    try:
        start_dt = datetime.strptime(start_date, "%Y%m%d").date()
        end_dt = datetime.strptime(end_date, "%Y%m%d").date()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="開始日・終了日が正しくありません。") from exc
    if end_dt < start_dt or (end_dt - start_dt).days > 365:
        raise HTTPException(status_code=422, detail="期間は1日以上、最大366日以内で指定してください。")
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="履歴DBに接続できません。")
    try:
        with provider._db_connect() as db:
            rows = db.execute("""
                SELECT p.race_date, p.venue_code, p.heads_json, p.ranking_json,
                       e.actual_order_json
                FROM race_predictions p
                JOIN race_evaluations e
                  ON e.race_date=p.race_date AND e.venue_code=p.venue_code AND e.race_no=p.race_no
                WHERE p.race_date>=? AND p.race_date<=?
                ORDER BY p.race_date, p.venue_code
            """, (start_date, end_date)).fetchall()
        evaluated = 0
        top_head_hits = 0
        candidate_hits = 0
        by_head = {str(n): {"selected": 0, "first_hits": 0} for n in range(1, 7)}
        by_venue = {}
        for row in rows:
            try:
                heads = json.loads(row[2] or "[]")
                actual = json.loads(row[4] or "[]")
                if isinstance(actual, dict):
                    actual = actual.get("order") or actual.get("actual_order") or actual.get("lanes") or []
                if isinstance(actual, str):
                    actual = re.findall(r"[1-6]", actual)
                actual_first = int(actual[0]) if actual else None
                heads = [int(x) for x in heads if str(x).isdigit() and int(x) in range(1, 7)]
            except (TypeError, ValueError, json.JSONDecodeError, IndexError):
                continue
            if actual_first not in range(1, 7) or not heads:
                continue
            evaluated += 1
            top_head_hits += int(heads[0] == actual_first)
            candidate_hits += int(actual_first in heads)
            venue = str(row[1]).zfill(2)
            bucket = by_venue.setdefault(venue, {"races": 0, "top_head_hits": 0, "candidate_hits": 0})
            bucket["races"] += 1
            bucket["top_head_hits"] += int(heads[0] == actual_first)
            bucket["candidate_hits"] += int(actual_first in heads)
            for head in set(heads):
                by_head[str(head)]["selected"] += 1
                by_head[str(head)]["first_hits"] += int(head == actual_first)
        for item in by_venue.values():
            n = item["races"]
            item["top_head_hit_rate"] = round(item["top_head_hits"] / n * 100, 1) if n else None
            item["candidate_hit_rate"] = round(item["candidate_hits"] / n * 100, 1) if n else None
        for item in by_head.values():
            n = item["selected"]
            item["first_hit_rate"] = round(item["first_hits"] / n * 100, 1) if n else None
        return {
            "start_date": start_date, "end_date": end_date, "evaluated_races": evaluated,
            "top_head_hits": top_head_hits,
            "top_head_hit_rate": round(top_head_hits / evaluated * 100, 1) if evaluated else None,
            "candidate_hits": candidate_hits,
            "candidate_hit_rate": round(candidate_hits / evaluated * 100, 1) if evaluated else None,
            "by_head": by_head, "by_venue": by_venue,
            "note": "保存済み予想の先頭頭候補と選択頭候補を確定1着と比較した実績です。将来の的中確率を保証するものではありません。",
        }
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("HEAD_CONFIDENCE_HISTORY_FAILED")
        raise HTTPException(status_code=500, detail=f"頭候補の履歴集計に失敗しました: {type(exc).__name__}") from exc


@app.get("/api/history/fund-allocation-backtest")
def fund_allocation_historical_backtest(
    start_date: str = Query(..., pattern=r"^\d{8}$"),
    end_date: str = Query(..., pattern=r"^\d{8}$"),
    budget: int = Query(5000, ge=100, le=100000),
):
    """Compare flat and break-even-oriented allocation using saved predictions, odds snapshots and actual results.
    Returns read-only estimates; never writes purchase records or live allocation state.
    """
    try:
        start_dt = datetime.strptime(start_date, "%Y%m%d").date()
        end_dt = datetime.strptime(end_date, "%Y%m%d").date()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="開始日・終了日が正しくありません。") from exc
    if end_dt < start_dt or (end_dt - start_dt).days > 365:
        raise HTTPException(status_code=422, detail="期間は1日以上、最大366日以内で指定してください。")
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="履歴DBに接続できません。")
    try:
        with provider._db_connect() as db:
            db.row_factory = sqlite3.Row
            races = db.execute("""
                SELECT p.race_date, p.venue_code, p.race_no, p.predicted_tickets_json,
                       p.ranking_json, e.actual_order_json
                FROM race_predictions p
                JOIN race_evaluations e
                  ON e.race_date=p.race_date AND e.venue_code=p.venue_code AND e.race_no=p.race_no
                WHERE p.race_date>=? AND p.race_date<=?
                ORDER BY p.race_date, p.venue_code, p.race_no
            """, (start_date, end_date)).fetchall()
            # Batch-load all candidate odds in two range queries instead of opening
            # a new DB connection for every race (N+1 query/connection pattern).
            snapshot_rows = db.execute("""
                SELECT race_date, venue_code, race_no, captured_at, odds_phase, source, payload_json
                FROM race_odds_snapshot_history
                WHERE race_date>=? AND race_date<=?
                ORDER BY race_date, venue_code, race_no,
                         CASE WHEN odds_phase='closing' THEN 0 ELSE 1 END,
                         captured_at DESC, id DESC
            """, (start_date, end_date)).fetchall()
            apify_rows = db.execute("""
                SELECT race_date, venue_code, race_no, status, payload_json, executed_at
                FROM apify_ai_audit_runs
                WHERE race_date>=? AND race_date<=?
                  AND status IN ('completed','incomplete')
            """, (start_date, end_date)).fetchall()
        snapshot_by_race = {}
        for snap in snapshot_rows:
            key = (str(snap["race_date"]), str(snap["venue_code"]).zfill(2), int(snap["race_no"]))
            snapshot_by_race.setdefault(key, []).append(
                (snap["captured_at"], snap["odds_phase"], snap["source"], snap["payload_json"])
            )
        apify_by_race = {
            (str(item["race_date"]), str(item["venue_code"]).zfill(2), int(item["race_no"])):
                (item["status"], item["payload_json"], item["executed_at"])
            for item in apify_rows
        }
        prediction_result_keys = {
            (str(row["race_date"]), str(row["venue_code"]).zfill(2), int(row["race_no"]))
            for row in races
        }
        apify_usable_120 = 0
        for apify_item in apify_by_race.values():
            try:
                parsed = json.loads(apify_item[1] or "{}")
                odds_obj = parsed.get("odds") if isinstance(parsed, dict) else None
                valid = {}
                if isinstance(odds_obj, dict):
                    for ticket, value in odds_obj.items():
                        try:
                            odd = float(value)
                        except (TypeError, ValueError):
                            continue
                        if re.fullmatch(r"[1-6]-[1-6]-[1-6]", str(ticket)) and len(set(str(ticket).split("-"))) == 3 and 1 <= odd < float("inf"):
                            valid[str(ticket)] = odd
                if len(valid) == 120:
                    apify_usable_120 += 1
            except (ValueError, TypeError):
                pass
        apify_diagnostics = {
            "stored_rows": len(apify_by_race),
            "matching_prediction_result_races": len(set(apify_by_race) & prediction_result_keys),
            "usable_120_point_rows": apify_usable_120,
            "selected_for_backtest": 0,
            "note": "保存件数・120点完全データ・予想結果との一致・実際の採用件数"
        }
        odds_source_diagnostics = {"snapshot_used": 0, "apify_used": 0, "no_complete_source": 0, "snapshot_available_apify_not_selected": 0}
        apify_comparison = {"races": 0, "hits": 0, "stake": 0, "estimated_return": 0, "profit": 0, "torigami": 0}
        snapshot_comparison = {"races": 0, "hits": 0, "stake": 0, "estimated_return": 0, "profit": 0, "torigami": 0}
        matched_odds_comparison_rows = []
        totals = {
            "start_date": start_date, "end_date": end_date, "budget": budget,
            "races_found": len(races), "tested": 0, "missing_odds": 0,
            "missing_result": 0, "unallocatable": 0,
            "flat": {"hits": 0, "stake": 0, "estimated_return": 0, "profit": 0, "tragami": 0},
            "break_even": {"races": 0, "hits": 0, "stake": 0, "estimated_return": 0, "profit": 0, "tragami": 0, "excluded_unallocatable": 0},
            "items": [],
            "selection_comparison": {
                mode: {method: {"races": 0, "hits": 0, "stake": 0, "estimated_return": 0,
                                "profit": 0, "tragami": 0}
                       for method in ("flat", "break_even")}
                for mode in ("current_first14", "ai_priority", "odds_adjusted")
            },
            "weight_comparison": {
                weight: {method: {"races": 0, "hits": 0, "stake": 0, "estimated_return": 0,
                                  "profit": 0, "tragami": 0}
                         for method in ("flat", "break_even")}
                for weight in ("ai40_odds60", "ai50_odds50", "ai60_odds40")
            },
            "head_axis_comparison": {
                mode: {
                    method: {"races": 0, "hits": 0, "head_hits": 0, "stake": 0,
                             "estimated_return": 0, "profit": 0, "tragami": 0}
                    for method in ("flat", "break_even")
                }
                for mode in ("top_ai_head_rideside14", "top2_exhibition_st_odds_rideside14",
                             "course1_vs_ai_head_rideside14")
            },
            "point_comparison": {str(n): {"excluded": 0, "flat": {"races": 0, "hits": 0, "stake": 0, "estimated_return": 0, "profit": 0, "tragami": 0}, "break_even": {"races": 0, "hits": 0, "stake": 0, "estimated_return": 0, "profit": 0, "tragami": 0}} for n in (14, 18, 28)},
            "note": "保存済みAI予想・保存済みオッズ履歴・確定着順を使った参考試算です。払戻は保存オッズによる推定で、公式確定払戻ではありません。購入記録・通常オッズ・資金配分DBは変更しません。"
        }
        segment_buckets = {kind: {} for kind in ("venue", "head", "winning_odds", "exhibition_rank")}
        def _add_backtest_segment(kind, label, cost, returned, hit):
            bucket = segment_buckets[kind].setdefault(label, {
                "races": 0, "hits": 0, "stake": 0, "estimated_return": 0, "profit": 0
            })
            bucket["races"] += 1
            bucket["hits"] += int(bool(hit))
            bucket["stake"] += int(cost)
            bucket["estimated_return"] += int(returned)
            bucket["profit"] += int(returned) - int(cost)

        for row in races:
            race_date, venue, race_no = row["race_date"], str(row["venue_code"]).zfill(2), int(row["race_no"])
            try:
                tickets = json.loads(row["predicted_tickets_json"] or "[]")
                ranking_rows = json.loads(row["ranking_json"] or "[]")
                actual = json.loads(row["actual_order_json"] or "[]")
            except (ValueError, TypeError):
                totals["missing_result"] += 1
                continue
            if not isinstance(actual, list) or len(actual) < 3:
                totals["missing_result"] += 1
                continue
            if isinstance(tickets, dict):
                tickets = tickets.get("tickets") or tickets.get("items") or []
            clean_tickets = []
            for item in tickets if isinstance(tickets, list) else []:
                ticket = str(item.get("ticket") or item.get("combination") or "") if isinstance(item, dict) else str(item)
                if re.fullmatch(r"[1-6]-[1-6]-[1-6]", ticket) and ticket not in clean_tickets:
                    clean_tickets.append(ticket)
            if not clean_tickets:
                totals["missing_odds"] += 1
                continue
            race_key = (str(race_date), venue, race_no)
            snapshots = snapshot_by_race.get(race_key, [])
            odds_map = {}
            selected_capture = None
            # Use one actual capture only; never combine odds from different timestamps.
            for snap in snapshots:
                payload = json.loads(snap[3] or "{}")
                candidate = payload.get("odds") or payload.get("live_odds") or {}
                candidate_map = {}
                if isinstance(candidate, dict):
                    for ticket, value in candidate.items():
                        try:
                            value = float(value)
                        except (TypeError, ValueError):
                            continue
                        if re.fullmatch(r"[1-6]-[1-6]-[1-6]", str(ticket)) and value >= 1:
                            candidate_map[str(ticket)] = value
                if all(ticket in candidate_map for ticket in clean_tickets):
                    odds_map = candidate_map
                    selected_capture = {"captured_at": snap[0], "phase": snap[1], "source": snap[2]}
                    break
            snapshot_complete = all(ticket in odds_map for ticket in clean_tickets)
            apify_verified_for_comparison = {}
            apify_row_for_comparison = apify_by_race.get(race_key)
            if apify_row_for_comparison and str(apify_row_for_comparison[0]) in ("completed", "incomplete"):
                try:
                    apify_payload_for_comparison = json.loads(apify_row_for_comparison[1] or "{}")
                    apify_candidate_for_comparison = apify_payload_for_comparison.get("odds") if isinstance(apify_payload_for_comparison, dict) else None
                    if isinstance(apify_candidate_for_comparison, dict):
                        for apify_ticket, apify_value in apify_candidate_for_comparison.items():
                            try:
                                apify_odd = float(apify_value)
                            except (TypeError, ValueError):
                                continue
                            if re.fullmatch(r"[1-6]-[1-6]-[1-6]", str(apify_ticket)) and len(set(str(apify_ticket).split("-"))) == 3 and 1 <= apify_odd < float("inf"):
                                apify_verified_for_comparison[str(apify_ticket)] = apify_odd
                except (ValueError, TypeError):
                    apify_verified_for_comparison = {}
            if snapshot_complete and len(apify_verified_for_comparison) == 120 and all(ticket in apify_verified_for_comparison for ticket in clean_tickets):
                apify_comparison["races"] += 1
                apify_comparison["stake"] += budget
                apify_win = "-".join(str(x) for x in actual[:3])
                apify_each, apify_rem = divmod(budget // 100, len(clean_tickets))
                apify_win_stake = (apify_each + (1 if clean_tickets.index(apify_win) < apify_rem else 0)) * 100 if apify_win in clean_tickets else 0
                apify_return = int(round(apify_win_stake * apify_verified_for_comparison[apify_win])) if apify_win in apify_verified_for_comparison else 0
                apify_comparison["estimated_return"] += apify_return
                apify_comparison["profit"] += apify_return - budget
                if apify_return:
                    apify_comparison["hits"] += 1
                    if apify_return < budget:
                        apify_comparison["torigami"] += 1
                if snapshot_complete:
                    snapshot_comparison["races"] += 1
                    snapshot_comparison["stake"] += budget
                    snapshot_win_odd = odds_map.get(apify_win)
                    snapshot_return = int(round(apify_win_stake * snapshot_win_odd)) if snapshot_win_odd is not None else 0
                    snapshot_comparison["estimated_return"] += snapshot_return
                    snapshot_comparison["profit"] += snapshot_return - budget
                    if snapshot_return:
                        snapshot_comparison["hits"] += 1
                        if snapshot_return < budget:
                            snapshot_comparison["torigami"] += 1
                    matched_odds_comparison_rows.append({
                        "date": str(race_date), "venue": venue, "race_no": race_no,
                        "stake": budget,
                        "snapshot_return": snapshot_return,
                        "apify_return": apify_return,
                        "snapshot_hit": bool(snapshot_return),
                        "apify_hit": bool(apify_return),
                        "snapshot_torigami": bool(snapshot_return and snapshot_return < budget),
                        "apify_torigami": bool(apify_return and apify_return < budget),
                    })
            if not all(ticket in odds_map for ticket in clean_tickets):
                # Historical Apify previews are intentionally isolated from live odds.
                # They are stored in apify_ai_audit_runs and may be used only by this
                # read-only historical backtest when a complete 120-point map exists.
                try:
                    apify_row = apify_by_race.get(race_key)
                    if apify_row and str(apify_row[0]) in ("completed", "incomplete"):
                        apify_payload = json.loads(apify_row[1] or "{}")
                        candidate = apify_payload.get("odds") if isinstance(apify_payload, dict) else None
                        verified = {}
                        if isinstance(candidate, dict):
                            candidate_items = candidate.items()
                        elif isinstance(apify_payload, dict) and isinstance(apify_payload.get("rows"), list):
                            candidate_items = (
                                (item.get("ticket"), item.get("odds"))
                                for item in apify_payload["rows"] if isinstance(item, dict)
                            )
                        else:
                            candidate_items = ()
                        for ticket, value in candidate_items:
                            try:
                                odd = float(value)
                            except (TypeError, ValueError):
                                continue
                            if re.fullmatch(r"[1-6]-[1-6]-[1-6]", str(ticket)) and len(set(str(ticket).split("-"))) == 3 and 1 <= odd < float("inf"):
                                verified[str(ticket)] = odd
                        if len(verified) == 120:
                                odds_map = verified
                                selected_capture = {"captured_at": apify_row[2], "phase": "apify_historical_preview", "source": "Apify（過去取得データ）"}
                                apify_diagnostics["selected_for_backtest"] += 1
                except (sqlite3.Error, ValueError, TypeError):
                    logger.exception("FUND_BACKTEST_APIFY_CACHE_READ_FAILED date=%s venue=%s race=%s",
                                     race_date, venue, race_no)
            if selected_capture and selected_capture.get("phase") == "apify_historical_preview":
                odds_source_diagnostics["apify_used"] += 1
            elif selected_capture:
                odds_source_diagnostics["snapshot_used"] += 1
                if len(apify_verified_for_comparison) == 120:
                    odds_source_diagnostics["snapshot_available_apify_not_selected"] += 1
            if not odds_map or not all(ticket in odds_map for ticket in clean_tickets):
                available_count = sum(ticket in odds_map for ticket in clean_tickets)
                totals["missing_odds"] += 1
                totals["items"].append({"date": race_date, "venue": venue, "race_no": race_no,
                    "status": "買い目全点のオッズ不足", "tickets": len(clean_tickets),
                    "odds_available": available_count})
                continue

            winning = "-".join(str(x) for x in actual[:3])
            winning_odds = odds_map.get(winning)
            is_hit = winning in clean_tickets and winning_odds is not None
            _add_ticket_count_comparison(totals["point_comparison"], clean_tickets, odds_map, winning, budget)

            # Head-selection experiments. Candidate selection uses prediction-time
            # ranking evidence and captured odds only; actual order is evaluation-only.
            if isinstance(ranking_rows, list) and ranking_rows:
                rank_by_boat = {}
                for item in ranking_rows:
                    if not isinstance(item, dict):
                        continue
                    try:
                        boat_no = int(item.get("boat"))
                        rank_by_boat[boat_no] = item
                    except (TypeError, ValueError):
                        continue

                def _raw_component(item, key):
                    value = (item.get("score_breakdown") or {}).get(key, {}).get("percentile")
                    try:
                        return float(value)
                    except (TypeError, ValueError):
                        return None

                def _head_axis_metrics(mode_key, selected_head):
                    try:
                        axis_tickets = rideside_tickets(int(selected_head))
                    except (TypeError, ValueError):
                        return
                    if len(axis_tickets) != 14 or not all(ticket in odds_map for ticket in axis_tickets):
                        return
                    axis_hit = winning in axis_tickets
                    axis_head_hit = bool(actual and int(actual[0]) == int(selected_head))
                    each_units, remainder_units = divmod(budget // 100, 14)
                    flat_alloc = {ticket: (each_units + (1 if i < remainder_units else 0)) * 100
                                  for i, ticket in enumerate(axis_tickets)}
                    flat_cost = sum(flat_alloc.values())
                    flat_return = int(round(flat_alloc.get(winning, 0) * odds_map[winning])) if axis_hit else 0
                    low, high = 0, budget * max(odds_map[t] for t in axis_tickets)
                    be_alloc = {ticket: 100 for ticket in axis_tickets}
                    while low <= high:
                        target = (low + high) // 2
                        candidate = {ticket: max(100, int((target / odds_map[ticket] + 99.999999) // 100) * 100)
                                     for ticket in axis_tickets}
                        if sum(candidate.values()) <= budget:
                            be_alloc = candidate
                            low = target + 1
                        else:
                            high = target - 1
                    be_cost = sum(be_alloc.values())
                    be_return = int(round(be_alloc.get(winning, 0) * odds_map[winning])) if axis_hit else 0
                    for method, cost, returned in (
                        ("flat", flat_cost, flat_return),
                        ("break_even", be_cost, be_return),
                    ):
                        bucket = totals["head_axis_comparison"][mode_key][method]
                        bucket["races"] += 1
                        bucket["stake"] += cost
                        bucket["estimated_return"] += returned
                        bucket["profit"] += returned - cost
                        bucket["head_hits"] += int(axis_head_hit)
                        if axis_hit:
                            bucket["hits"] += 1
                            if returned < cost:
                                bucket["tragami"] += 1

                # Baseline: current AI rank #1 as the fixed head.
                top_ai_head = int(ranking_rows[0].get("boat")) if ranking_rows[0].get("boat") is not None else None
                if top_ai_head is not None:
                    _head_axis_metrics("top_ai_head_rideside14", top_ai_head)

                def _rank_pair(values):
                    order = sorted(range(len(values)), key=lambda i: values[i], reverse=True)
                    ranks = [0.0] * len(values)
                    if len(order) == 1:
                        ranks[order[0]] = 1.0
                    else:
                        for pos, idx in enumerate(order):
                            ranks[idx] = 1.0 - pos / (len(order) - 1)
                    return ranks

                # For the top-two candidate, combine AI rank, exhibition, ST and
                # average inverse odds across each candidate head's 14-ticket pattern.
                top_two = [int(item["boat"]) for item in ranking_rows[:2]
                           if isinstance(item, dict) and item.get("boat") is not None]
                candidate_rows = []
                for head in top_two:
                    item = rank_by_boat.get(head, {})
                    exhibition = _raw_component(item, "exhibition_time")
                    st = _raw_component(item, "start_timing")
                    tickets = rideside_tickets(head)
                    available_odds = [odds_map[t] for t in tickets if t in odds_map]
                    if len(available_odds) != 14 or exhibition is None or st is None:
                        continue
                    ai_score = float(item.get("score", item.get("score_percent", 0)) or 0)
                    mean_inverse_odds = sum(1.0 / odd for odd in available_odds) / len(available_odds)
                    candidate_rows.append((head, ai_score, exhibition, st, mean_inverse_odds))
                if len(candidate_rows) == 2:
                    ai_r = _rank_pair([x[1] for x in candidate_rows])
                    ex_r = _rank_pair([x[2] for x in candidate_rows])
                    st_r = _rank_pair([x[3] for x in candidate_rows])
                    odds_r = _rank_pair([x[4] for x in candidate_rows])
                    combo = [
                        (candidate_rows[i][0],
                         0.40 * ai_r[i] + 0.25 * ex_r[i] + 0.15 * st_r[i] + 0.20 * odds_r[i])
                        for i in range(2)
                    ]
                    selected_head = sorted(combo, key=lambda x: (-x[1], x[0]))[0][0]
                    _head_axis_metrics("top2_exhibition_st_odds_rideside14", selected_head)

                # Compare 1-course escape with the top AI head using AI/exhibition/ST
                # evidence and captured head-pattern odds. Require complete odds
                # for both alternatives to avoid choosing from partial markets.
                course_candidates = set(top_two + [1])
                course_rows = []
                for head in sorted(course_candidates):
                    item = rank_by_boat.get(head, {})
                    exhibition = _raw_component(item, "exhibition_time")
                    st = _raw_component(item, "start_timing")
                    tickets = rideside_tickets(head)
                    available_odds = [odds_map[t] for t in tickets if t in odds_map]
                    if len(available_odds) != 14 or exhibition is None or st is None:
                        continue
                    ai_score = float(item.get("score", item.get("score_percent", 0)) or 0)
                    course = _raw_component(item, "course_win_rate")
                    if course is None:
                        course = 0.5
                    mean_inverse_odds = sum(1.0 / odd for odd in available_odds) / len(available_odds)
                    course_rows.append((head, ai_score, exhibition, st, course, mean_inverse_odds))
                if len(course_rows) == len(course_candidates):
                    ai_r = _rank_pair([x[1] for x in course_rows])
                    ex_r = _rank_pair([x[2] for x in course_rows])
                    st_r = _rank_pair([x[3] for x in course_rows])
                    course_r = _rank_pair([x[4] for x in course_rows])
                    odds_r = _rank_pair([x[5] for x in course_rows])
                    combo = [
                        (course_rows[i][0],
                         0.30 * ai_r[i] + 0.20 * ex_r[i] + 0.10 * st_r[i]
                         + 0.20 * course_r[i] + 0.20 * odds_r[i])
                        for i in range(len(course_rows))
                    ]
                    selected_head = sorted(combo, key=lambda x: (-x[1], x[0]))[0][0]
                    _head_axis_metrics("course1_vs_ai_head_rideside14", selected_head)

            # Selection experiment: compare the same 14-ticket budget using only
            # prediction-time boat scores and the captured odds (never race results).
            if len(clean_tickets) >= 14 and isinstance(ranking_rows, list):
                boat_scores = {}
                for item in ranking_rows:
                    if not isinstance(item, dict):
                        continue
                    try:
                        boat_scores[int(item.get("boat"))] = float(item.get("score", item.get("score_percent", 0)) or 0)
                    except (TypeError, ValueError):
                        continue
                scored = []
                for ticket in clean_tickets:
                    head, second, third = (int(part) for part in ticket.split("-"))
                    if not all(boat in boat_scores for boat in (head, second, third)):
                        continue
                    priority = 0.40 * boat_scores[head] + 0.30 * boat_scores[second] + 0.30 * boat_scores[third]
                    odd = odds_map[ticket]
                    scored.append((ticket, priority, odd))
                if len(scored) >= 14:
                    selections = {
                        "ai_priority": [x[0] for x in sorted(scored, key=lambda x: (-x[1], x[0]))[:14]],
                        "odds_adjusted": [x[0] for x in sorted(scored, key=lambda x: (-(x[1] / (x[2] ** 0.5)), x[0]))[:14]],
                    }
                    selections["current_first14"] = clean_tickets[:14]

                    # Weight sweep: normalize AI ticket scores and inverse odds to
                    # within-race percentile ranks before combining them. This keeps
                    # unlike scales comparable and uses no result/outcome information.
                    def _percentile_rank(values, higher_is_better=True):
                        order = sorted(range(len(values)),
                                       key=lambda i: values[i],
                                       reverse=higher_is_better)
                        ranks = [0.0] * len(values)
                        if len(order) <= 1:
                            return [1.0] * len(values)
                        for pos, idx in enumerate(order):
                            ranks[idx] = 1.0 - pos / (len(order) - 1)
                        return ranks

                    ai_ranks = _percentile_rank([x[1] for x in scored], True)
                    odds_ranks = _percentile_rank([1.0 / x[2] for x in scored], True)
                    for ai_weight, odds_weight, weight_key in (
                        (0.40, 0.60, "ai40_odds60"),
                        (0.50, 0.50, "ai50_odds50"),
                        (0.60, 0.40, "ai60_odds40"),
                    ):
                        combined = [
                            (scored[i][0], ai_weight * ai_ranks[i] + odds_weight * odds_ranks[i])
                            for i in range(len(scored))
                        ]
                        selected = [x[0] for x in sorted(combined, key=lambda x: (-x[1], x[0]))[:14]]
                        selected_hit = winning in selected and winning in odds_map
                        each_units, remainder_units = divmod(budget // 100, 14)
                        flat_alloc = {ticket: (each_units + (1 if i < remainder_units else 0)) * 100
                                      for i, ticket in enumerate(selected)}
                        flat_cost = sum(flat_alloc.values())
                        flat_return = int(round(flat_alloc.get(winning, 0) * winning_odds)) if selected_hit else 0
                        low, high = 0, budget * max(odds_map[t] for t in selected)
                        be_alloc = {ticket: 100 for ticket in selected}
                        while low <= high:
                            target = (low + high) // 2
                            candidate = {ticket: max(100, int((target / odds_map[ticket] + 99.999999) // 100) * 100)
                                         for ticket in selected}
                            if sum(candidate.values()) <= budget:
                                be_alloc = candidate
                                low = target + 1
                            else:
                                high = target - 1
                        be_cost = sum(be_alloc.values())
                        be_return = int(round(be_alloc.get(winning, 0) * winning_odds)) if selected_hit else 0
                        for method, cost, returned in (
                            ("flat", flat_cost, flat_return),
                            ("break_even", be_cost, be_return),
                        ):
                            bucket = totals["weight_comparison"][weight_key][method]
                            bucket["races"] += 1
                            bucket["stake"] += cost
                            bucket["estimated_return"] += returned
                            bucket["profit"] += returned - cost
                            if selected_hit:
                                bucket["hits"] += 1
                                if returned < cost:
                                    bucket["tragami"] += 1

                    for mode, selected in selections.items():
                        selected_hit = winning in selected and winning in odds_map
                        each_units, remainder_units = divmod(budget // 100, 14)
                        flat_alloc = {ticket: (each_units + (1 if i < remainder_units else 0)) * 100
                                      for i, ticket in enumerate(selected)}
                        flat_cost = sum(flat_alloc.values())
                        flat_return = int(round(flat_alloc.get(winning, 0) * winning_odds)) if selected_hit else 0
                        low, high = 0, budget * max(odds_map[t] for t in selected)
                        be_alloc = {ticket: 100 for ticket in selected}
                        while low <= high:
                            target = (low + high) // 2
                            candidate = {ticket: max(100, int((target / odds_map[ticket] + 99.999999) // 100) * 100)
                                         for ticket in selected}
                            if sum(candidate.values()) <= budget:
                                be_alloc = candidate
                                low = target + 1
                            else:
                                high = target - 1
                        be_cost = sum(be_alloc.values())
                        be_return = int(round(be_alloc.get(winning, 0) * winning_odds)) if selected_hit else 0
                        for method, cost, returned in (
                            ("flat", flat_cost, flat_return),
                            ("break_even", be_cost, be_return),
                        ):
                            bucket = totals["selection_comparison"][mode][method]
                            bucket["races"] += 1
                            bucket["stake"] += cost
                            bucket["estimated_return"] += returned
                            bucket["profit"] += returned - cost
                            if selected_hit:
                                bucket["hits"] += 1
                                if returned < cost:
                                    bucket["tragami"] += 1

            # Flat baseline: spread the same fixed budget in 100-yen units.
            unit_count = budget // 100
            base_each = unit_count // len(clean_tickets)
            remainder = unit_count % len(clean_tickets)
            flat_stakes = {ticket: (base_each + (1 if idx < remainder else 0)) * 100
                           for idx, ticket in enumerate(clean_tickets)}
            flat_stakes = {k: v for k, v in flat_stakes.items() if v > 0}
            flat_cost = sum(flat_stakes.values())
            flat_return = int(round(flat_stakes.get(winning, 0) * winning_odds)) if is_hit else 0

            # Maximize the minimum gross return across every predicted ticket,
            # with 100-yen stake increments and a strict budget ceiling.
            minimum_all_ticket_budget = len(clean_tickets) * 100
            low, high = 0, budget * max(odds_map[t] for t in clean_tickets)
            best = {ticket: 100 for ticket in clean_tickets}
            if minimum_all_ticket_budget <= budget:
                while low <= high:
                    target = (low + high) // 2
                    allocation = {ticket: max(100, int((target / odds_map[ticket] + 99.999999) // 100) * 100)
                                  for ticket in clean_tickets}
                    cost = sum(allocation.values())
                    if cost <= budget:
                        best = allocation
                        low = target + 1
                    else:
                        high = target - 1
            be_cost = sum(best.values())
            be_return = int(round(best.get(winning, 0) * winning_odds)) if is_hit else 0
            be_floor = min(int(round(best[t] * odds_map[t])) for t in clean_tickets)
            be_feasible = minimum_all_ticket_budget <= budget and be_floor >= be_cost and be_cost <= budget

            # Group the same saved-ticket break-even result for diagnostic comparisons.
            venue_names = {
                "01":"桐生","02":"戸田","03":"江戸川","04":"平和島","05":"多摩川","06":"浜名湖",
                "07":"蒲郡","08":"常滑","09":"津","10":"三国","11":"びわこ","12":"住之江",
                "13":"尼崎","14":"鳴門","15":"丸亀","16":"児島","17":"宮島","18":"徳山",
                "19":"下関","20":"若松","21":"芦屋","22":"福岡","23":"唐津","24":"大村"
            }
            # Condition diagnostics use the same fixed-budget flat allocation for every race.
            # This keeps all groups comparable and avoids counting over-budget allocations.
            _add_backtest_segment("venue", venue + " " + venue_names.get(venue, "場"), flat_cost, flat_return, is_hit)
            if isinstance(ranking_rows, list) and ranking_rows:
                top_item = ranking_rows[0] if isinstance(ranking_rows[0], dict) else {}
                top_boat = top_item.get("boat")
                if top_boat is not None:
                    _add_backtest_segment("head", str(int(top_boat)) + "号艇頭", flat_cost, flat_return, is_hit)
                exhibition_pct = ((top_item.get("score_breakdown") or {}).get("exhibition_time") or {}).get("percentile")
                try:
                    exhibition_pct = float(exhibition_pct)
                    exhibition_band = "上位（70%以上）" if exhibition_pct >= .70 else ("中位（40〜70%）" if exhibition_pct >= .40 else "下位（40%未満）")
                    _add_backtest_segment("exhibition_rank", exhibition_band, flat_cost, flat_return, is_hit)
                except (TypeError, ValueError):
                    _add_backtest_segment("exhibition_rank", "展示順位データなし", flat_cost, flat_return, is_hit)
            if winning_odds is None:
                odds_band = "決着オッズ不明"
            elif winning_odds < 10:
                odds_band = "10倍未満"
            elif winning_odds < 30:
                odds_band = "10〜30倍"
            elif winning_odds < 100:
                odds_band = "30〜100倍"
            else:
                odds_band = "100倍以上"
            _add_backtest_segment("winning_odds", odds_band, flat_cost, flat_return, is_hit)

            flat_bucket = totals["flat"]
            flat_bucket["stake"] += flat_cost
            flat_bucket["estimated_return"] += flat_return
            flat_bucket["profit"] += flat_return - flat_cost
            if is_hit:
                flat_bucket["hits"] += 1
                if flat_return < flat_cost:
                    flat_bucket["tragami"] += 1

            if be_feasible:
                be_bucket = totals["break_even"]
                be_bucket["races"] += 1
                be_bucket["stake"] += be_cost
                be_bucket["estimated_return"] += be_return
                be_bucket["profit"] += be_return - be_cost
                if is_hit:
                    be_bucket["hits"] += 1
                    if be_return < be_cost:
                        be_bucket["tragami"] += 1
            else:
                totals["unallocatable"] += 1
                totals["break_even"]["excluded_unallocatable"] += 1
            totals["tested"] += 1
            totals["items"].append({
                "date": race_date, "venue": venue, "race_no": race_no,
                "status": "的中" if is_hit else "不的中",
                "ticket_count": len(clean_tickets), "winning_ticket": winning,
                "winning_odds": winning_odds, "capture": selected_capture,
                "odds_source": (selected_capture or {}).get("source"),
                "odds_source_phase": (selected_capture or {}).get("phase"),
                "apify_comparison_available": len(apify_verified_for_comparison) == 120,
                "flat_stake": flat_cost, "flat_return": flat_return,
                "flat_profit": flat_return-flat_cost,
                "break_even_stake": be_cost if be_feasible else None,
                "break_even_return": be_return if be_feasible else None,
                "break_even_profit": be_return-be_cost if be_feasible else None,
                "minimum_payout": be_floor, "break_even_feasible": be_feasible,
                "break_even_tickets": [{"ticket": ticket, "odds": odds_map[ticket], "stake": best[ticket], "gross_return": int(round(best[ticket] * odds_map[ticket]))} for ticket in clean_tickets],
                "flat_tickets": [{"ticket": ticket, "odds": odds_map[ticket], "stake": flat_stakes.get(ticket, 0), "gross_return": int(round(flat_stakes.get(ticket, 0) * odds_map[ticket]))} for ticket in clean_tickets],
            })
        for key in ("flat", "break_even"):
            bucket = totals[key]
            bucket["roi"] = round(bucket["estimated_return"] / bucket["stake"] * 100, 2) if bucket["stake"] else None
            bucket["tragami_rate"] = round(bucket["tragami"] / bucket["hits"] * 100, 2) if bucket["hits"] else None
        for mode_data in totals["selection_comparison"].values():
            for method in ("flat", "break_even"):
                bucket = mode_data[method]
                bucket["roi"] = round(bucket["estimated_return"] / bucket["stake"] * 100, 2) if bucket["stake"] else None
                bucket["tragami_rate"] = round(bucket["tragami"] / bucket["hits"] * 100, 2) if bucket["hits"] else None
        for axis_data in totals["head_axis_comparison"].values():
            for method in ("flat", "break_even"):
                bucket = axis_data[method]
                bucket["roi"] = round(bucket["estimated_return"] / bucket["stake"] * 100, 2) if bucket["stake"] else None
                bucket["tragami_rate"] = round(bucket["tragami"] / bucket["hits"] * 100, 2) if bucket["hits"] else None
                bucket["head_hit_rate"] = round(bucket["head_hits"] / bucket["races"] * 100, 2) if bucket["races"] else None
        totals["head_axis_comparison_note"] = "top_ai_headはAI順位1位固定。top2_exhibition_st_oddsはAI上位2艇からAI40%・展示25%・ST15%・平均逆オッズ20%で頭を選定。course1_vs_ai_headは1号艇とAI上位2艇をAI30%・展示20%・ST10%・コース適性20%・平均逆オッズ20%で比較。各候補のRIDE SIDE14点すべてのオッズがあるレースのみ対象。確定着順は選定に使用しません。"
        for weight_data in totals["weight_comparison"].values():
            for method in ("flat", "break_even"):
                bucket = weight_data[method]
                bucket["roi"] = round(bucket["estimated_return"] / bucket["stake"] * 100, 2) if bucket["stake"] else None
                bucket["tragami_rate"] = round(bucket["tragami"] / bucket["hits"] * 100, 2) if bucket["hits"] else None
        totals["weight_comparison_note"] = "AI艇スコアと逆オッズのレース内パーセンタイル順位を合成。AI40%:オッズ60%、AI50%:オッズ50%、AI60%:オッズ40%。同じ保存済み予想・オッズを使用し、確定着順は選定に使用しません。"
        totals["selection_comparison_note"] = "14点の選び方比較。AI優先は予想時の艇スコアを40:30:30（1着:2着:3着）で評価。オッズ調整は同スコアを√オッズで割った順位。現行先頭14点も併記。選定に確定着順は使用しません。"
        for count_data in totals["point_comparison"].values():
            for method in ("flat", "break_even"):
                bucket = count_data[method]
                bucket["roi"] = round(bucket["estimated_return"] / bucket["stake"] * 100, 2) if bucket["stake"] else None
                bucket["tragami_rate"] = round(bucket["tragami"] / bucket["hits"] * 100, 2) if bucket["hits"] else None
        totals["point_comparison_note"] = "14点・18点・28点は保存済み買い目の並び順の先頭N点を使用。各点数で均等配分とトリガミ回避型を比較します。必要点数に満たないレースはexcludedに計上します。"
        totals["segment_analysis"] = {}
        for kind, groups in segment_buckets.items():
            finished = []
            for label, bucket in groups.items():
                bucket["roi"] = round(bucket["estimated_return"] / bucket["stake"] * 100, 2) if bucket["stake"] else None
                bucket["hit_rate"] = round(bucket["hits"] / bucket["races"] * 100, 2) if bucket["races"] else None
                bucket["sample_reliable"] = bucket["races"] >= 30
                finished.append({"label": label, **bucket})
            totals["segment_analysis"][kind] = sorted(
                finished, key=lambda item: (item["roi"] is None, -(item["roi"] or 0), -item["races"])
            )
        totals["segment_analysis_note"] = "場別・頭候補別・決着3連単オッズ帯別・AI1位艇の展示順位別の診断。全条件で1レース予算内の均等配分を使用。決着オッズ帯は結果確定後の分類で、事前予測条件ではありません。30レース未満は参考値。展示順位は予想時の保存スコアpercentileを使用。"

        # Chronological half-split comparison. Only races with complete saved odds
        # and confirmed results reach the tested-item shape below. This is a
        # read-only derivative of the same rows; no purchase/allocation tables are touched.
        tested_items = sorted(
            [item for item in totals["items"] if "flat_stake" in item and "flat_return" in item],
            key=lambda item: (str(item.get("date") or ""), str(item.get("venue") or ""), int(item.get("race_no") or 0)),
        )
        split_at = (len(tested_items) + 1) // 2

        def _period_method_summary(period_items, method):
            if method == "flat":
                rows_for_method = period_items
                stake_key, return_key = "flat_stake", "flat_return"
            else:
                rows_for_method = [item for item in period_items if item.get("break_even_stake") is not None]
                stake_key, return_key = "break_even_stake", "break_even_return"
            races_n = len(rows_for_method)
            hits_n = sum(1 for item in rows_for_method if item.get("status") == "的中")
            stake_n = sum(int(item.get(stake_key) or 0) for item in rows_for_method)
            return_n = sum(int(item.get(return_key) or 0) for item in rows_for_method)
            torigami_n = sum(
                1 for item in rows_for_method
                if item.get("status") == "的中"
                and int(item.get(return_key) or 0) < int(item.get(stake_key) or 0)
            )
            return {
                "races": races_n,
                "hits": hits_n,
                "hit_rate": round(hits_n / races_n * 100, 2) if races_n else None,
                "stake": stake_n,
                "estimated_return": return_n,
                "profit": return_n - stake_n,
                "roi": round(return_n / stake_n * 100, 2) if stake_n else None,
                "torigami": torigami_n,
                "torigami_rate": round(torigami_n / hits_n * 100, 2) if hits_n else None,
            }

        def _period_summary(period_items):
            dates = [str(item.get("date")) for item in period_items if item.get("date")]
            return {
                "start_date": min(dates) if dates else None,
                "end_date": max(dates) if dates else None,
                "races": len(period_items),
                "flat": _period_method_summary(period_items, "flat"),
                "break_even": _period_method_summary(period_items, "break_even"),
            }

        # Monthly coverage diagnostics: distinguish prediction/result records from
        # races that actually qualify for the odds-based backtest.
        monthly_coverage = {}
        prediction_result_dates = []
        for row in races:
            race_date_value = str(row["race_date"] or "")
            if len(race_date_value) < 6:
                continue
            month_key = race_date_value[:6]
            prediction_result_dates.append(race_date_value)
            month = monthly_coverage.setdefault(month_key, {
                "prediction_result_races": 0, "testable_races": 0,
                "not_testable_races": 0
            })
            month["prediction_result_races"] += 1
        for item in tested_items:
            date_value = str(item.get("date") or "")
            if len(date_value) < 6:
                continue
            month = monthly_coverage.setdefault(date_value[:6], {
                "prediction_result_races": 0, "testable_races": 0,
                "not_testable_races": 0
            })
            month["testable_races"] += 1
        for month in monthly_coverage.values():
            month["not_testable_races"] = max(
                0, month["prediction_result_races"] - month["testable_races"]
            )
            month["testable_rate"] = round(
                month["testable_races"] / month["prediction_result_races"] * 100, 1
            ) if month["prediction_result_races"] else 0
        tested_dates = [str(item.get("date") or "") for item in tested_items if item.get("date")]
        threshold_comparisons = {}
        for target_count in (30, 50, 100):
            cohort = matched_odds_comparison_rows[:target_count]
            def _matched_source_summary(source_key):
                stake_total = sum(int(row["stake"]) for row in cohort)
                return_total = sum(int(row[source_key + "_return"]) for row in cohort)
                hit_total = sum(bool(row[source_key + "_hit"]) for row in cohort)
                torigami_total = sum(bool(row[source_key + "_torigami"]) for row in cohort)
                return {
                    "races": len(cohort), "target_races": target_count,
                    "target_reached": len(cohort) >= target_count,
                    "hits": hit_total, "torigami": torigami_total,
                    "torigami_rate": round(torigami_total / hit_total * 100, 2) if hit_total else 0,
                    "stake": stake_total, "estimated_return": return_total,
                    "profit": return_total - stake_total,
                    "roi": round(return_total / stake_total * 100, 2) if stake_total else 0,
                }
            threshold_comparisons[str(target_count)] = {
                "snapshot": _matched_source_summary("snapshot"),
                "apify": _matched_source_summary("apify"),
            }
        totals["matched_odds_threshold_comparison"] = threshold_comparisons
        totals["matched_odds_comparison_note"] = "時系列順の同一レース・同一買い目・同一予算で、通常オッズとApifyの両方に買い目全点のデータがあるレースのみを対象。30/50/100R未満は未到達として明示。推定払戻による参考値。"
        totals["apify_diagnostics"] = apify_diagnostics
        totals["odds_source_diagnostics"] = odds_source_diagnostics
        totals["apify_comparison"] = apify_comparison
        totals["snapshot_comparison"] = snapshot_comparison
        totals["data_coverage"] = {
            "prediction_result_races": len(races),
            "prediction_result_start_date": min(prediction_result_dates) if prediction_result_dates else None,
            "prediction_result_end_date": max(prediction_result_dates) if prediction_result_dates else None,
            "testable_races": len(tested_items),
            "testable_start_date": min(tested_dates) if tested_dates else None,
            "testable_end_date": max(tested_dates) if tested_dates else None,
            "monthly": [
                {"month": month_key, **monthly_coverage[month_key]}
                for month_key in sorted(monthly_coverage)
            ],
            "note": "予想・結果の保存件数と、保存買い目分のオッズがそろい収支試算できる件数を分けて表示しています。"
        }
        totals["period_comparison"] = {
            "split_rule": "検証可能レースを日付・場コード・R順に並べ、件数がほぼ同数になる位置で前半・後半に分割。同一日が境界になる場合は同日内で件数を調整。",
            "total_tested_races": len(tested_items),
            "first_half": _period_summary(tested_items[:split_at]),
            "second_half": _period_summary(tested_items[split_at:]),
        }
        return totals
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("FUND_ALLOCATION_BACKTEST_FAILED")
        raise HTTPException(status_code=500, detail=f"資金配分バックテストに失敗しました: {type(exc).__name__}") from exc


@app.get("/api/history/backtest/status")
def historical_prediction_backtest_status():
    return _historical_backtest_status


@app.get("/api/history/backtest/analysis")
def historical_prediction_backtest_analysis(
    race_date: str = Query(..., pattern=r"^\d{8}$"),
):
    """Read-only breakdown of saved reference-backtest races."""
    try:
        datetime.strptime(race_date, "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="日付が正しくありません。") from exc
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="履歴DBに接続できません。")
    with provider._db_connect() as db:
        rows = db.execute(
            """SELECT venue_code, race_no, ranking_json, heads_json,
                      actual_order_json, head_hit, head_candidate_hit, rideside_hit
               FROM race_backtest_predictions
               WHERE race_date=?
               ORDER BY CAST(venue_code AS INTEGER), race_no""",
            (race_date,),
        ).fetchall()

    def decode_json(value, fallback):
        try:
            return json.loads(value) if value else fallback
        except (TypeError, ValueError):
            return fallback

    def fresh_group(label):
        return {
            "label": label, "races": 0, "head_hits": 0,
            "candidate_hits": 0, "rideside_hits": 0,
        }

    def finish_group(group):
        count = group["races"]
        group["head_hit_rate"] = round(group["head_hits"] * 100 / count, 1) if count else 0
        group["candidate_hit_rate"] = round(group["candidate_hits"] * 100 / count, 1) if count else 0
        group["rideside_hit_rate"] = round(group["rideside_hits"] * 100 / count, 1) if count else 0
        return group
    totals = fresh_group("全場")
    venues = {}
    predicted_heads = {}
    misses = []
    candidate_only_misses = []
    for row in rows:
        venue_code, race_no = str(row[0]), int(row[1])
        ranking = decode_json(row[2], [])
        heads = decode_json(row[3], [])
        actual = decode_json(row[4], [])
        head_hit, candidate_hit, rideside_hit = bool(row[5]), bool(row[6]), bool(row[7])
        if not heads or not actual:
            continue
        top_head = str(heads[0])
        venue_group = venues.setdefault(venue_code, fresh_group("場" + venue_code))
        head_group = predicted_heads.setdefault(top_head, fresh_group(top_head + "号艇"))
        for group in (totals, venue_group, head_group):
            group["races"] += 1
            group["head_hits"] += int(head_hit)
            group["candidate_hits"] += int(candidate_hit)
            group["rideside_hits"] += int(rideside_hit)
        item = {
            "venue_code": venue_code, "race_no": race_no,
            "predicted_heads": heads, "actual_order": actual[:3],
            "head_hit": head_hit, "head_candidate_hit": candidate_hit,
            "rideside_hit": rideside_hit,
        }
        if not rideside_hit:
            misses.append(item)
        if candidate_hit and not rideside_hit:
            candidate_only_misses.append(item)

    return {
        "date": race_date,
        "source": "race_backtest_predictions",
        "note": "参考バックテスト専用。正式成績・累計成績は変更しない読み取り専用集計です。",
        "summary": finish_group(totals),
        "by_venue": [finish_group(venues[key]) for key in sorted(venues, key=lambda x: int(x))],
        "by_predicted_top_head": [finish_group(predicted_heads[key]) for key in sorted(predicted_heads, key=lambda x: int(x))],
        "rideside_misses": misses,
        "candidate_hit_but_rideside_miss": candidate_only_misses,
    }



@app.get("/api/history/head-candidate-backtest")
def head_candidate_historical_backtest(
    start_date: str = Query(..., pattern=r"^\d{8}$"),
    end_date: str = Query(..., pattern=r"^\d{8}$"),
):
    """Read-only date-bounded head-candidate evaluation from saved predictions/results."""
    try:
        start_dt = datetime.strptime(start_date, "%Y%m%d").date()
        end_dt = datetime.strptime(end_date, "%Y%m%d").date()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="開始日・終了日が正しくありません。") from exc
    if end_dt < start_dt or (end_dt - start_dt).days > 365:
        raise HTTPException(status_code=422, detail="期間は最大366日以内で指定してください。")
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="履歴DBに接続できません。")
    try:
        with provider._db_connect() as db:
            row = db.execute("""
                SELECT COUNT(DISTINCT p.race_date || '-' || p.venue_code || '-' || p.race_no),
                       COUNT(DISTINCT e.race_date || '-' || e.venue_code || '-' || e.race_no),
                       COALESCE(SUM(e.head_hit),0), COALESCE(SUM(e.head_candidate_hit),0)
                FROM race_predictions p
                LEFT JOIN race_evaluations e
                  ON e.race_date=p.race_date AND e.venue_code=p.venue_code AND e.race_no=p.race_no
                WHERE p.race_date>=? AND p.race_date<=?
            """, (start_date, end_date)).fetchone()
        predictions, evaluated, head_hits, candidate_hits = (int(x or 0) for x in row)
        return {"start_date": start_date, "end_date": end_date, "predictions": predictions,
                "evaluated": evaluated, "head_hits": head_hits, "candidate_hits": candidate_hits,
                "head_hit_rate": round(head_hits / evaluated * 100, 2) if evaluated else None,
                "candidate_hit_rate": round(candidate_hits / evaluated * 100, 2) if evaluated else None,
                "note": "保存済み予想と確定評価の結合結果。評価のない予想は分母に含めません。"}
    except Exception as exc:
        logger.exception("HEAD_CANDIDATE_BACKTEST_FAILED")
        raise HTTPException(status_code=500, detail="頭候補の期間集計に失敗しました。") from exc

@app.get("/api/history/official-k/backtest")
def official_k_history_backtest(days: int = Query(default=365, ge=1, le=365)):
    try:
        return provider.get_official_k_backtest(days)
    except ProviderNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("OFFICIAL_K_BACKTEST_FAILED days=%s", days)
        raise HTTPException(
            status_code=500,
            detail=f"公式Kバックテスト内部エラー: {type(exc).__name__}。Renderアプリログの OFFICIAL_K_BACKTEST_FAILED を確認してください。",
        ) from exc


@app.get("/api/history/official-k/quality-audit")
def official_k_history_quality_audit(
    start_date: str = Query(..., pattern=r"^\d{8}$"),
    end_date: str = Query(..., pattern=r"^\d{8}$"),
):
    """Read-only audit of incomplete race rows; does not alter imported history."""
    try:
        return provider.audit_official_k_quality(start_date, end_date)
    except ProviderNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/api/history/official-k/status")
def official_k_history_status():
    """Progress and storage status for the official K-file import."""
    return provider.get_official_k_import_status()


@app.post("/api/admin/history/official-k/audit-upload")
async def audit_official_k_archives(
    files: list[UploadFile] = File(...),
    import_token: str | None = Header(default=None, alias="X-Import-Token"),
):
    """Compare uploaded official K archives with stored rows without mutating history."""
    expected = os.getenv("OFFICIAL_K_IMPORT_TOKEN", "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="OFFICIAL_K_IMPORT_TOKEN がRender環境変数に設定されていません。")
    if not import_token or not secrets.compare_digest(import_token, expected):
        raise HTTPException(status_code=401, detail="インポート用トークンが正しくありません。")
    if not files or len(files) > 100:
        raise HTTPException(status_code=400, detail="一度に選択できるファイルは1〜100個です。")
    total_bytes = 0
    results = []
    for upload in files:
        content = await upload.read()
        total_bytes += len(content)
        if total_bytes > 100 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="合計100MBを超えています。")
        try:
            results.append({"filename": upload.filename, **provider.audit_official_k_archive_bytes(upload.filename or "", content)})
        except Exception as exc:
            results.append({"filename": upload.filename, "error": f"{type(exc).__name__}: {str(exc)[:180]}"})
        finally:
            await upload.close()
    return {"audited": len(results), "matched": sum(1 for item in results if item.get("match") is True),
            "failed": sum(1 for item in results if "error" in item), "results": results,
            "read_only": True}


@app.post("/api/admin/history/official-k/upload")
async def upload_official_k_archives(
    files: list[UploadFile] = File(...),
    import_token: str | None = Header(default=None, alias="X-Import-Token"),
):
    """Import user-downloaded official K archives; filename must be kYYMMDD.lzh."""
    expected = os.getenv("OFFICIAL_K_IMPORT_TOKEN", "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="OFFICIAL_K_IMPORT_TOKEN がRender環境変数に設定されていません。")
    if not import_token or not secrets.compare_digest(import_token, expected):
        raise HTTPException(status_code=401, detail="インポート用トークンが正しくありません。")
    if not files or len(files) > 100:
        raise HTTPException(status_code=400, detail="一度に選択できるファイルは1〜100個です。")
    total_bytes = 0
    results = []
    for upload in files:
        content = await upload.read()
        total_bytes += len(content)
        if total_bytes > 100 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="合計100MBを超えています。ファイルを分けてアップロードしてください。")
        try:
            results.append({"filename": upload.filename, **provider.import_official_k_archive_bytes(upload.filename or "", content)})
        except Exception as exc:
            results.append({"filename": upload.filename, "error": f"{type(exc).__name__}: {str(exc)[:180]}"})
        finally:
            await upload.close()
    succeeded = sum(1 for item in results if "error" not in item)
    return {"uploaded": len(results), "succeeded": succeeded, "failed": len(results)-succeeded, "results": results}


@app.post("/api/admin/history/official-k/import", status_code=202)
async def start_official_k_history_import(
    background_tasks: BackgroundTasks,
    days: int = Query(default=365, ge=1, le=365),
    end_date: str | None = Query(default=None, pattern=r"^\d{8}$"),
    retry_missing: bool = Query(default=False),
    import_token: str | None = Header(default=None, alias="X-Import-Token"),
):
    """Start an explicitly authorized import; the initial bulk import is never automatic."""
    expected = os.getenv("OFFICIAL_K_IMPORT_TOKEN", "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="OFFICIAL_K_IMPORT_TOKEN がRender環境変数に設定されていません。")
    if not import_token or not secrets.compare_digest(import_token, expected):
        raise HTTPException(status_code=401, detail="インポート用トークンが正しくありません。")
    status = provider.get_official_k_import_status()
    if status.get("running"):
        raise HTTPException(status_code=409, detail="公式Kファイルの取り込みは既に実行中です。")
    resolved_end = end_date or (datetime.now(_AUTO_TZ).date() - timedelta(days=1)).strftime("%Y%m%d")
    try:
        provider.save_official_k_import_job(days, resolved_end, retry_missing, "queued")
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"取得ジョブをDBに保存できません: {type(exc).__name__}") from exc
    background_tasks.add_task(provider.import_official_k_history, days, resolved_end, retry_missing)
    return {"accepted": True, "days": days, "end_date": resolved_end, "message": "公式Kファイルの取り込みをサーバー側バックグラウンドで開始します。Safariを閉じても継続し、Render再起動時は保存済み日付をスキップして再開します。", "note": "1日分ずつ順番に取得し、進捗はPostgreSQLに保存されます。"}


@app.get("/api/race/{venue}/{race_no}/statistics")
async def race_statistics(venue: str, race_no: int):
    try:
        return await provider.get_race_statistics(venue, race_no)
    except ProviderNotConfigured as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

@app.post("/api/venue/{venue}/meeting-results/refresh", status_code=202)
async def refresh_venue_meeting_results(venue: str, date: str, background_tasks: BackgroundTasks):
    """Refresh at most the seven days needed for this venue's meeting-history panel."""
    global _meeting_history_refresh_last_started
    try:
        venue_no = int(venue)
        if venue_no not in range(1, 25):
            raise HTTPException(status_code=422, detail="競艇場コードは1〜24で指定してください。")
        normalized_date = date.replace("-", "").replace("/", "")
        if not re.fullmatch(r"\d{8}", normalized_date):
            raise HTTPException(status_code=422, detail="日付はYYYYMMDDで指定してください。")
        target = datetime.strptime(normalized_date, "%Y%m%d").date()
        today = datetime.now(_AUTO_TZ).date()
        if target > today or target < today - __import__("datetime").timedelta(days=365):
            raise HTTPException(status_code=422, detail="対象日は過去365日以内の日付を指定してください。")
        end = min(target, today - __import__("datetime").timedelta(days=1))
        end_text = end.strftime("%Y%m%d")
        status = provider.get_official_k_import_status()
        if status.get("running"):
            return {"accepted": False, "running": True, "message": "公式Kデータの取り込みは既に実行中です。"}
        now_mono = time.monotonic()
        if now_mono - _meeting_history_refresh_last_started < 600:
            return {"accepted": False, "cooldown": True, "message": "直近の履歴更新を実行済みです。"}
        _meeting_history_refresh_last_started = now_mono
        background_tasks.add_task(provider.import_official_k_history, 7, end_text, True)
        return {"accepted": True, "days": 7, "end_date": end_text, "message": "対象日の直近7日分の公式Kデータをバックグラウンドで確認します。"}
    except HTTPException:
        raise
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="日付または競艇場コードが正しくありません。") from exc


@app.get("/api/venue/{venue}/meeting-results")
async def venue_meeting_results(venue: str, date: str, racers: str):
    """Return imported official K-file starts for the six current entrants."""
    try:
        venue_no = int(venue)
        if venue_no not in range(1, 25):
            raise HTTPException(status_code=422, detail="競艇場コードは1〜24で指定してください。")
        normalized_date = date.replace("-", "").replace("/", "")
        if not __import__("re").fullmatch(r"\d{8}", normalized_date):
            raise HTTPException(status_code=422, detail="日付はYYYYMMDDで指定してください。")
        racer_numbers = []
        for item in racers.split(","):
            if item.strip().isdigit():
                racer_numbers.append(int(item.strip()))
        if not racer_numbers or len(racer_numbers) > 6:
            raise HTTPException(status_code=422, detail="選手登録番号を1〜6人指定してください。")
        return provider.get_meeting_results(venue_no, normalized_date, racer_numbers, days=7)
    except ProviderNotConfigured as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


_OFFICIAL_ROSTER_CACHE = {"saved_at": 0.0, "rows": []}
_OFFICIAL_ROSTER_LOCK = asyncio.Lock()


async def _load_official_racer_roster():
    """Load the latest official half-year racer roster from BOAT RACE's LZH download."""
    now = time.time()
    if _OFFICIAL_ROSTER_CACHE["rows"] and now - _OFFICIAL_ROSTER_CACHE["saved_at"] < 21600:
        return _OFFICIAL_ROSTER_CACHE["rows"]
    async with _OFFICIAL_ROSTER_LOCK:
        now = time.time()
        if _OFFICIAL_ROSTER_CACHE["rows"] and now - _OFFICIAL_ROSTER_CACHE["saved_at"] < 21600:
            return _OFFICIAL_ROSTER_CACHE["rows"]
        from lhafile import LhaFile
        url = "https://www.boatrace.jp/static_extra/pc_static/download/data/kibetsu/fan2610.lzh"
        headers = {
            "User-Agent": "Mozilla/5.0 (compatible; KRESTIVA-AI/1.0)",
            "Accept": "application/octet-stream,*/*",
            "Referer": "https://www.boatrace.jp/owpc/pc/extra/data/download.html",
        }
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True, headers=headers) as client:
            response = await client.get(url)
            response.raise_for_status()
        archive = LhaFile(io.BytesIO(response.content))
        records = []
        for filename in archive.namelist() or []:
            payload = archive.read(filename)
            # The official fixed-width file is normally line-delimited; retain
            # a fixed-record fallback for archives without line terminators.
            lines = [line for line in payload.splitlines() if len(line) >= 41]
            if not lines and len(payload) >= 331:
                lines = [payload[i:i + 331] for i in range(0, len(payload), 331)
                         if len(payload[i:i + 331]) >= 41]
            for line in lines:
                try:
                    number = line[0:4].decode("cp932").strip()
                    name = line[4:20].decode("cp932").strip()
                    kana = line[20:35].decode("cp932").strip()
                    grade = line[39:41].decode("cp932").strip()
                except UnicodeDecodeError:
                    continue
                if re.fullmatch(r"\d{4}", number) and name:
                    records.append({"number": number, "name": name, "kana": kana, "grade": grade})
        unique = {item["number"]: item for item in records}
        if not unique:
            raise RuntimeError("official racer roster contained no valid fixed-width records")
        rows = list(unique.values())
        _OFFICIAL_ROSTER_CACHE["rows"] = rows
        _OFFICIAL_ROSTER_CACHE["saved_at"] = time.time()
        logger.info("OFFICIAL_RACER_ROSTER_LOADED count=%s source=%s", len(rows), url)
        return rows


_RACER_IMPORT_JOBS = {}

def _process_racer_import(job_id: str, raw: bytes, filename: str):
    job = _RACER_IMPORT_JOBS[job_id]
    job.update({"state": "processing", "percent": 5, "message": "ファイル形式を解析中…"})
    try:
        import csv
        import io as _io
        rows = []
        if filename.endswith(".lzh"):
            from lhafile import LhaFile
            archive = LhaFile(_io.BytesIO(raw))
            names = archive.namelist() or []
            if not names:
                raise ValueError("LZH内にファイルがありません")
            payload = b"\n".join(archive.read(name) for name in names)
            lines = [line for line in payload.splitlines() if len(line) >= 41]
            if not lines and len(payload) >= 41:
                lines = [payload[i:i + 331] for i in range(0, len(payload), 331) if len(payload[i:i + 331]) >= 41]
            job.update({"percent": 25, "message": "選手レコードを抽出中…"})
            for n, line in enumerate(lines):
                try:
                    number = line[0:4].decode("cp932").strip()
                    name = line[4:20].decode("cp932").strip()
                    kana = line[20:35].decode("cp932").strip()
                    grade = line[39:41].decode("cp932").strip()
                except UnicodeDecodeError:
                    continue
                if re.fullmatch(r"\d{4}", number) and name:
                    rows.append((number, name, kana, grade))
                if n and n % 1000 == 0:
                    job.update({"percent": min(65, 25 + n * 40 // max(1, len(lines))), "message": f"選手データを解析中… {n:,}件"})
        else:
            decoded = None
            for encoding in ("utf-8-sig", "cp932", "shift_jis"):
                try:
                    decoded = raw.decode(encoding)
                    break
                except UnicodeDecodeError:
                    continue
            if decoded is None:
                raise ValueError("CSV文字コードを読み取れません")
            reader = csv.DictReader(_io.StringIO(decoded))
            if not reader.fieldnames:
                raise ValueError("CSVの1行目に項目名が必要です")
            normalized = {unicodedata.normalize("NFKC", str(k or "")).strip().lower(): k for k in reader.fieldnames}
            def pick(row, keys):
                for key in keys:
                    original = normalized.get(key)
                    if original is not None and row.get(original) not in (None, ""):
                        return str(row[original]).strip()
                return ""
            for row in reader:
                number = re.sub(r"\D", "", pick(row, ("登録番号", "登番", "番号", "number", "toban", "racer_no")))
                name = pick(row, ("選手名", "名前漢字", "氏名", "name", "racer_name"))
                kana = pick(row, ("フリガナ", "名前カナ", "ふりがな", "kana", "name_kana"))
                grade = pick(row, ("級別", "級", "grade", "class"))
                if len(number) == 4 and name:
                    rows.append((number, name, kana, grade))
        if not rows:
            raise ValueError("有効な選手データがありません。公式LZHまたは登録番号・選手名のCSVを確認してください。")
        job.update({"percent": 70, "message": f"{len(rows):,}名をデータベースへ登録中…", "total_rows": len(rows)})
        with provider._db_connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS official_racer_directory (
                racer_number TEXT PRIMARY KEY, racer_name TEXT NOT NULL,
                kana TEXT NOT NULL DEFAULT '', grade TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL)""")
            stamp = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
            db.executemany("""INSERT INTO official_racer_directory
                (racer_number,racer_name,kana,grade,updated_at) VALUES (?,?,?,?,?)
                ON CONFLICT(racer_number) DO UPDATE SET racer_name=excluded.racer_name,
                kana=excluded.kana,grade=excluded.grade,updated_at=excluded.updated_at""",
                [(number, name, kana, grade, stamp) for number, name, kana, grade in rows])
            total = db.execute("SELECT COUNT(*) FROM official_racer_directory").fetchone()[0]
        job.update({"state": "completed", "percent": 100, "imported": len(rows), "total": total,
                    "message": f"{len(rows):,}名分を取り込みました。登録済み合計 {total:,}名"})
        logger.info("OFFICIAL_RACER_DIRECTORY_IMPORTED rows=%s total=%s", len(rows), total)
    except Exception as exc:
        logger.exception("OFFICIAL_RACER_DIRECTORY_IMPORT_FAILED job=%s", job_id)
        job.update({"state": "failed", "percent": 0, "message": str(exc)[:240]})

@app.post("/api/racers/import")
async def import_racer_directory(background_tasks: BackgroundTasks, file: UploadFile = File(...)):
    filename = (file.filename or "").lower()
    if not filename.endswith((".csv", ".txt", ".lzh")):
        raise HTTPException(status_code=400, detail="公式LZH・CSV・TXTファイルを選択してください。")
    raw = await file.read()
    if len(raw) > 12 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="ファイルサイズは12MB以下にしてください。")
    job_id = secrets.token_urlsafe(12)
    _RACER_IMPORT_JOBS[job_id] = {"state": "queued", "percent": 1, "message": "サーバー処理を開始しています…"}
    background_tasks.add_task(_process_racer_import, job_id, raw, filename)
    return {"ok": True, "job_id": job_id, "state": "queued"}

@app.get("/api/racers/import/{job_id}")
async def racer_import_status(job_id: str):
    job = _RACER_IMPORT_JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="取込ジョブが見つかりません。再度ファイルを選択してください。")
    return job


@app.get("/api/racers/search")
async def search_official_racers(q: str = Query(..., min_length=1, max_length=40), limit: int = Query(default=30, ge=1, le=50)):
    """Search imported official racer directory using normalized Japanese name/kana."""
    query = unicodedata.normalize("NFKC", " ".join(str(q or "").split())).strip()
    if not query:
        raise HTTPException(status_code=422, detail="選手名または登録番号を入力してください。")
    def norm(value):
        return "".join(unicodedata.normalize("NFKC", str(value or "")).casefold().split())
    try:
        roster = []
        source = "official_racer_directory"
        if getattr(provider, "_db_available", False):
            try:
                with provider._db_connect() as db:
                    saved = db.execute("SELECT racer_number,racer_name,kana,grade FROM official_racer_directory").fetchall()
                    roster = [{"number": str(r[0]).strip(), "name": str(r[1] or "").strip(),
                               "kana": str(r[2] or "").strip(), "grade": str(r[3] or "").strip()}
                              for r in saved]
            except Exception as db_exc:
                logger.warning("OFFICIAL_RACER_DIRECTORY_READ_FAILED error=%s detail=%s",
                               type(db_exc).__name__, str(db_exc)[:240])
        if not roster:
            source = "official_half_year_fallback"
            roster = await _load_official_racer_roster()
        needle = norm(query)
        matches = [row for row in roster if needle in norm(row["name"])
                   or needle in norm(row["kana"])
                   or needle in norm(row["number"])]
        logger.info("OFFICIAL_RACER_SEARCH query=%s roster=%s matches=%s source=%s sample=%s",
                    query, len(roster), len(matches), source,
                    [(x["number"], x["name"]) for x in matches[:3]])
        results = [{"number": row["number"], "name": row["name"], "grade": row["grade"]}
                   for row in matches[:limit]]
        return {"available": True, "query": query, "count": len(matches),
                "results": results, "source": source, "directory_count": len(roster)}
    except Exception as exc:
        logger.warning("OFFICIAL_RACER_ROSTER_FAILED query=%s error=%s detail=%s",
                       query, type(exc).__name__, str(exc)[:300])
        raise HTTPException(status_code=502, detail="公式選手データを取得できませんでした。時間をおいて再検索してください。") from exc

@app.get("/api/racer/{racer_number}/profile")
async def racer_official_profile(racer_number: int):
    try:
        profile = await provider.get_official_racer_profile(racer_number)
        # ASCII-escaped JSON avoids downstream clients mis-decoding Japanese
        # response bytes; JSON.parse restores the original Unicode strings.
        return Response(
            content=json.dumps(profile, ensure_ascii=True, separators=(",", ":")),
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )
    except ProviderNotConfigured as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("OFFICIAL_RACER_PROFILE_FAILED racer=%s error=%s", racer_number, type(exc).__name__)
        raise HTTPException(status_code=502, detail="公式プロフィールを取得できませんでした。") from exc

@app.get("/api/racer/{racer_number}/statistics")
async def racer_statistics(racer_number: int, venue: int = Query(ge=1, le=24), date: str | None = None):
    race_date = date or __import__("datetime").datetime.now(__import__("zoneinfo").ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
    try:
        return await provider.get_racer_statistics(racer_number, venue, race_date)
    except ProviderNotConfigured as exc:
        message = str(exc)
        limited = "アクセス制限中" in message
        return {
            "status": "rate_limited" if limited else "unavailable",
            "available": False,
            "detail": message,
            "retry_after_seconds": 60 if limited else None,
            "source": "公式Kファイル・保存済み履歴を優先確認。未取得分は外部提供元の制限解除後に再取得します。",
        }

@app.get("/api/venue/{venue}/race/{race_no}/statistics")
async def venue_race_statistics(venue: str, race_no: int):
    if race_no not in range(1, 13):
        raise HTTPException(status_code=422, detail="レース番号は1〜12で指定してください。")
    try:
        # This endpoint serves all six racers in a race. The per-racer method
        # requires (racer_number, venue, date), so use the race-level aggregator.
        return await provider.get_race_statistics(venue, race_no)
    except ProviderNotConfigured as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

@app.post("/api/results/import-finished")
async def start_import_finished_race_results(date: str | None = None):
    """Start a background import so the client can display real progress."""
    global _finished_results_import_task
    if _finished_results_import_task and not _finished_results_import_task.done():
        return {"started": True, "already_running": True}
    _finished_results_import_task = asyncio.create_task(_run_finished_results_import(date))
    return {"started": True, "already_running": False}


@app.get("/api/results/import-finished/status")
async def finished_race_results_import_status():
    """Return progress for the current all-venue results import."""
    return provider._finished_results_import_status


def _import_saved_payout_date_in_worker(date_key):
    """Run one date's async result import on an isolated worker thread/event loop."""
    worker_provider = BoatRaceOpenAPIProvider()
    try:
        return asyncio.run(worker_provider.import_finished_results(date_key))
    finally:
        worker_provider.close()


async def _run_saved_payout_backfill():
    """Refresh published results and trifecta payouts for every recent saved-prediction date."""
    global _saved_payout_backfill_status
    status = _saved_payout_backfill_status
    status.update({"running": True, "current_date": None, "errors": [], "error": None})
    try:
        if not getattr(provider, "_db_available", False):
            raise ProviderNotConfigured("履歴DBに接続できません。")
        today = datetime.now(_AUTO_TZ).date()
        cutoff = (today - timedelta(days=30)).strftime("%Y%m%d")
        today_key = today.strftime("%Y%m%d")
        with provider._db_connect() as db:
            date_rows = db.execute(
                """SELECT DISTINCT race_date FROM race_predictions
                   WHERE race_date >= ? AND race_date <= ?
                   ORDER BY race_date""",
                (cutoff, today_key),
            ).fetchall()
        dates = [str(row[0]) for row in date_rows if row and re.fullmatch(r"\d{8}", str(row[0] or ""))]
        status.update({"dates_total": len(dates), "dates_done": 0})
        # This service runs with a small memory/CPU budget. Process one date
        # at a time and move the full import (including JSON parsing and DB work)
        # off the web event loop so status/health endpoints remain responsive.
        semaphore = asyncio.Semaphore(1)
        active_dates = set()

        async def process_date(date_key):
            async with semaphore:
                active_dates.add(date_key)
                status["current_date"] = ", ".join(sorted(active_dates))
                try:
                    summary = await asyncio.to_thread(
                        _import_saved_payout_date_in_worker, date_key
                    )
                    status["saved_races"] += int(summary.get("saved_races") or 0)
                    status["evaluated_predictions"] += int(summary.get("evaluated_predictions") or 0)
                    status["last_date_result"] = {
                        "date": date_key,
                        "saved_races": int(summary.get("saved_races") or 0),
                        "evaluated_predictions": int(summary.get("evaluated_predictions") or 0),
                        "skipped_or_unavailable": int(summary.get("skipped_or_unavailable") or 0),
                    }
                except Exception as exc:
                    status["errors"].append({
                        "date": date_key,
                        "error": f"{type(exc).__name__}: {str(exc)[:220]}",
                    })
                    logger.exception("SAVED_PAYOUT_BACKFILL_FAILED date=%s", date_key)
                finally:
                    active_dates.discard(date_key)
                    status["dates_done"] += 1
                    status["current_date"] = ", ".join(sorted(active_dates)) or None

        # Three daily archive downloads can run together. Each date still uses
        # one atomic DB save, and failures remain isolated to that date.
        await asyncio.gather(*(process_date(date_key) for date_key in dates))
        status["running"] = False
        status["current_date"] = None
        status["finished_at"] = datetime.now(_AUTO_TZ).isoformat(timespec="seconds")
    except Exception as exc:
        status.update({
            "running": False, "current_date": None,
            "error": f"{type(exc).__name__}: {str(exc)[:300]}",
            "finished_at": datetime.now(_AUTO_TZ).isoformat(timespec="seconds"),
        })
        logger.exception("SAVED_PAYOUT_BACKFILL_ABORTED")


@app.post("/api/results/backfill-saved-payouts")
async def start_saved_payout_backfill():
    """Refresh recent saved prediction dates so all three models can use published trifecta payouts."""
    global _saved_payout_backfill_task, _saved_payout_backfill_status
    if _saved_payout_backfill_task and not _saved_payout_backfill_task.done():
        return {"started": True, "already_running": True, "status": _saved_payout_backfill_status}
    if _finished_results_import_task and not _finished_results_import_task.done():
        raise HTTPException(status_code=409, detail="通常の結果一括取得が実行中です。完了後に再実行してください。")
    _saved_payout_backfill_status = {
        "running": True, "dates_total": 0, "dates_done": 0,
        "current_date": None, "saved_races": 0, "evaluated_predictions": 0,
        "errors": [], "started_at": datetime.now(_AUTO_TZ).isoformat(timespec="seconds"),
        "finished_at": None, "error": None,
    }
    _saved_payout_backfill_task = asyncio.create_task(_run_saved_payout_backfill())
    return {"started": True, "already_running": False}


@app.get("/api/results/backfill-saved-payouts/status")
async def saved_payout_backfill_status():
    return _saved_payout_backfill_status


@app.get("/api/venue/{venue}/races/today")
async def venue_races_today(
    venue: str,
    background_tasks: BackgroundTasks,
    date: str | None = None,
):
    started = perf_counter()
    logger.info("RACE_LIST_START venue=%s date=%s", venue, date or "today")
    try:
        result = await provider.get_venue_races(venue, date)
        background_tasks.add_task(provider.save_venue_race_results, result.get("date"), venue, result.get("races") or [])
        logger.info(
            "RACE_LIST_OK venue=%s date=%s races=%s elapsed=%.2fs",
            venue, result.get("date"), len(result.get("races") or []), perf_counter() - started
        )
        return result
    except ProviderNotConfigured as exc:
        logger.warning("RACE_LIST_PROVIDER_ERROR venue=%s date=%s error=%s elapsed=%.2fs",
                       venue, date or "today", str(exc), perf_counter() - started)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception:
        logger.exception("RACE_LIST_UNEXPECTED_ERROR venue=%s date=%s elapsed=%.2fs",
                         venue, date or "today", perf_counter() - started)
        raise

@app.get("/api/venues/today")
async def today_venues(date: str | None = None, refresh: bool = False):
    started = perf_counter()
    logger.info("VENUES_START date=%s", date or "today")
    try:
        result = await provider.get_today_venues(date, force_refresh=refresh)
        logger.info("VENUES_OK date=%s venues=%s elapsed=%.2fs",
                    result.get("date"), len(result.get("venues") or {}), perf_counter() - started)
        return JSONResponse(content=result, media_type="application/json; charset=utf-8")
    except ProviderNotConfigured as exc:
        logger.warning("VENUES_PROVIDER_ERROR date=%s error=%s elapsed=%.2fs",
                       date or "today", str(exc), perf_counter() - started)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception:
        logger.exception("VENUES_UNEXPECTED_ERROR date=%s elapsed=%.2fs",
                         date or "today", perf_counter() - started)
        raise

@app.post("/api/telegram/favorite-racer-check")
async def telegram_favorite_racer_check(request: Request):
    """Verify today's official race entries and send deduplicated Telegram alerts."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    recipient = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not re.fullmatch(r"\d+:[A-Za-z0-9_-]{30,}", token):
        logger.error("FAVORITE_RACER_TELEGRAM_CONFIG_ERROR reason=missing_or_invalid_bot_token")
        raise HTTPException(status_code=503, detail="Telegram Bot token が未設定または形式不正です。")
    if not re.fullmatch(r"-?\d{1,20}", recipient):
        logger.error("FAVORITE_RACER_TELEGRAM_CONFIG_ERROR reason=invalid_chat_id")
        raise HTTPException(status_code=503, detail="Telegram chat ID が未設定または形式不正です。")
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="JSON形式を確認してください。") from exc
    favorites = payload.get("favorites") if isinstance(payload, dict) else None
    if not isinstance(favorites, list) or not favorites or len(favorites) > 100:
        raise HTTPException(status_code=422, detail="お気に入り選手を1〜100人指定してください。")
    favorite_map = {}
    for item in favorites:
        if not isinstance(item, dict):
            continue
        number = str(item.get("number") or "")
        name = str(item.get("name") or "")[:40]
        if re.fullmatch(r"\d{1,5}", number) and name:
            favorite_map[number] = name
    if not favorite_map:
        raise HTTPException(status_code=422, detail="有効な選手番号がありません。")
    if not provider._db_available:
        raise HTTPException(status_code=503, detail="通知履歴DBを利用できません。")
    today = datetime.now(_AUTO_TZ).strftime("%Y%m%d")
    venues_result = await provider.get_today_venues()
    venues = venues_result.get("venues") or {}
    found = []
    for venue_code, venue_info in venues.items():
        try:
            races_result = await provider.get_venue_races(str(venue_code), today)
        except Exception as exc:
            logger.warning("FAVORITE_TELEGRAM_RACE_LOOKUP_FAILED venue=%s error=%s",
                           venue_code, type(exc).__name__)
            continue
        venue_meta = venue_info if isinstance(venue_info, dict) else {}
        venue_code_text = str(venue_code).strip()
        try:
            venue_number = int(venue_code_text)
        except (TypeError, ValueError):
            venue_number = 0
        venue_name = str(
            venue_meta.get("name")
            or venue_meta.get("venue_name")
            or venue_meta.get("stadium_name")
            or BOAT_RACE_VENUE_NAMES.get(venue_number)
            or BOAT_RACE_VENUE_NAMES.get(venue_code_text)
            or f"競艇場コード{venue_code_text}"
        ).strip()
        for race in races_result.get("races") or []:
            for racer in race.get("racers") or []:
                number = str(racer.get("racer_number") or "")
                if number in favorite_map:
                    found.append({
                        "number": number, "name": favorite_map[number],
                        "venue": venue_name, "venue_code": str(venue_code),
                        "race": int(race.get("race_no") or 0),
                        "boat": int(racer.get("boat") or 0),
                        "deadline": str(race.get("deadline_time") or race.get("deadline") or race.get("close_time") or ""),
                    })
    sent_count = 0
    for entry in found:
        if entry["race"] not in range(1, 13) or entry["boat"] not in range(1, 7):
            continue
        event_key = f'{today}-{entry["number"]}-{entry["venue_code"]}-{entry["race"]}'
        def _claim_favorite_event(key):
            with provider._db_connect() as db:
                db.execute("""CREATE TABLE IF NOT EXISTS telegram_favorite_notification_events (
                    event_key TEXT PRIMARY KEY, created_at TEXT NOT NULL
                )""")
                cur = db.execute(
                    "INSERT INTO telegram_favorite_notification_events(event_key,created_at) VALUES(?,?) ON CONFLICT(event_key) DO NOTHING",
                    (key, datetime.now(_AUTO_TZ).isoformat(timespec="seconds")),
                )
                return cur.rowcount == 1
        def _release_favorite_event(key):
            with provider._db_connect() as db:
                db.execute("DELETE FROM telegram_favorite_notification_events WHERE event_key=?", (key,))
        claimed = await asyncio.to_thread(_claim_favorite_event, event_key)
        if not claimed:
            continue
        message = (f'☆ マイレーサー出走通知\n{entry["name"]}（{entry["number"]}）\n'
                   f'{entry["venue"]}（場コード{entry["venue_code"]}） {entry["race"]}R｜{entry["boat"]}号艇\n'
                   f'https://krestiva-ai-staging.onrender.com/')
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                response = await client.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json={"chat_id": recipient, "text": message, "disable_web_page_preview": True},
                )
            if response.is_success and (response.json() or {}).get("ok") is True:
                sent_count += 1
                logger.info("FAVORITE_RACER_TELEGRAM_SENT date=%s racer=%s venue=%s race=%s",
                            today, entry["number"], entry["venue_code"], entry["race"])
            else:
                await asyncio.to_thread(_release_favorite_event, event_key)
                logger.warning("FAVORITE_RACER_TELEGRAM_FAILED status=%s racer=%s",
                               response.status_code, entry["number"])
        except Exception as exc:
            await asyncio.to_thread(_release_favorite_event, event_key)
            logger.warning("FAVORITE_RACER_TELEGRAM_FAILED error=%s racer=%s",
                           type(exc).__name__, entry["number"])
    return {"ok": True, "matched": len(found), "sent": sent_count}


@app.get("/api/venue-progress/{venue}")
async def venue_progress(venue: str, date: str | None = None):
    """Return official venue progress without making the page depend on this feed."""
    race_date = date or __import__("datetime").datetime.now(
        __import__("zoneinfo").ZoneInfo("Asia/Tokyo")
    ).strftime("%Y%m%d")
    if len(race_date) != 8 or not race_date.isdigit():
        raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。")
    try:
        __import__("datetime").datetime.strptime(race_date, "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。") from exc
    try:
        stadium_no = int(venue)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="競艇場コードが正しくありません。") from exc
    if stadium_no not in range(1, 25):
        raise HTTPException(status_code=422, detail="競艇場コードが正しくありません。")

    today = __import__("datetime").datetime.now(
        __import__("zoneinfo").ZoneInfo("Asia/Tokyo")
    ).strftime("%Y%m%d")
    if race_date != today:
        return {"date": race_date, "venue": stadium_no, "available": False,
                "progress": None, "note": "公式開催状況は当日分のみ取得します。"}

    try:
        # Reuse the official daily program feed already implemented by this provider.
        # The former _load_official_race_progress method does not exist on this provider.
        daily = await provider.get_today_venues(race_date)
        item = (daily.get("venues") or {}).get(str(stadium_no))
        return {"date": race_date, "venue": stadium_no, "available": bool(item),
                "progress": item, "source": daily.get("source", "Boatrace Open API"),
                "note": daily.get("warning", "公式開催データを表示しています。")}
    except Exception:
        logger.exception("VENUE_PROGRESS_UNAVAILABLE venue=%s date=%s", stadium_no, race_date)
        return {"date": race_date, "venue": stadium_no, "available": False,
                "progress": None, "source": "BOAT RACE公式サイト",
                "note": "公式開催状況を取得できません。レース一覧・AI予想は引き続き利用できます。"}


class ScenarioSimulationPayload(__import__("pydantic").BaseModel):
    boats: list[Boat]
    target_boat: int
    exhibition_delta: float = 0.0
    start_timing_delta: float = 0.0

    @__import__("pydantic").model_validator(mode="after")
    def validate_scenario(self):
        if len(self.boats) != 6 or {b.boat for b in self.boats} != set(range(1, 7)):
            raise ValueError("boats must contain exactly boat numbers 1 through 6")
        if self.target_boat not in range(1, 7):
            raise ValueError("target_boat must be 1 through 6")
        if not -0.20 <= self.exhibition_delta <= 0.20:
            raise ValueError("展示タイムの変化幅は±0.20秒以内です")
        if not -0.20 <= self.start_timing_delta <= 0.20:
            raise ValueError("STの変化幅は±0.20秒以内です")
        return self


@app.post("/api/scenario-simulator")
def scenario_simulator(payload: ScenarioSimulationPayload):
    """Read-only what-if simulation; never saves or changes official predictions."""
    baseline = rank_new_ai_boats(payload.boats)
    target = next(b for b in payload.boats if b.boat == payload.target_boat)
    updates = {}
    applied = []
    skipped = []
    if target.exhibition_time is None:
        skipped.append("展示タイム未取得のため展示変化は適用していません。")
    else:
        value = float(target.exhibition_time) + float(payload.exhibition_delta)
        if value <= 0:
            raise HTTPException(status_code=422, detail="変更後の展示タイムは0より大きくしてください。")
        updates["exhibition_time"] = round(value, 3)
        applied.append("展示タイム")
    if target.start_timing is None:
        skipped.append("ST未取得のためST変化は適用していません。")
    else:
        updates["start_timing"] = round(float(target.start_timing) + float(payload.start_timing_delta), 3)
        applied.append("ST")
    simulated_boats = [
        b.model_copy(update=updates) if b.boat == payload.target_boat else b
        for b in payload.boats
    ]
    simulated = rank_new_ai_boats(simulated_boats)
    base_rank = {int(row["boat"]): i + 1 for i, row in enumerate(baseline)}
    sim_rank = {int(row["boat"]): i + 1 for i, row in enumerate(simulated)}
    changes = [
        {"boat": n, "before_rank": base_rank[n], "after_rank": sim_rank[n],
         "rank_change": base_rank[n] - sim_rank[n]}
        for n in range(1, 7)
    ]
    return {
        "read_only": True,
        "saved_prediction_changed": False,
        "model": "new_ai_v2",
        "target_boat": payload.target_boat,
        "requested_adjustment": {
            "exhibition_delta": payload.exhibition_delta,
            "start_timing_delta": payload.start_timing_delta,
        },
        "applied_fields": applied,
        "skipped_fields": skipped,
        "baseline": baseline,
        "simulated": simulated,
        "rank_changes": sorted(changes, key=lambda row: row["after_rank"]),
        "note": "仮定条件による参考シミュレーションです。実際の展示・STや保存済み予想は変更しません。確率・的中率を示すものではありません。",
    }


@app.get("/api/live/{venue}/{race_no}")
async def live(
    venue: str, race_no: int,
    date: str | None = None,
    refresh: bool = False,
):
    try:
        # Accept both HTML date-input format (YYYY-MM-DD) and API format (YYYYMMDD).
        # Normalize at the HTTP boundary so stale/mobile clients cannot pass a hyphenated date.
        normalized_date = date.replace("-", "").replace("/", "") if date else None
        if hasattr(provider, "get_race_bundle"):
            return await provider.get_race_bundle(
                venue, race_no, race_date=normalized_date, force_refresh=refresh
            )
        race = await provider.get_race(venue, race_no)
        return {"race": race.model_dump(), "trifecta_odds": {}}
    except ProviderNotConfigured as exc:
        detail = str(exc)
        invalid_request_markers = (
            "競艇場は", "場コードは", "レース番号は", "日付は", "指定された日付",
        )
        if any(marker in detail for marker in invalid_request_markers):
            raise HTTPException(status_code=422, detail=detail) from exc
        # A missing/unpublished upstream race is temporary, not an unsupported
        # server feature. 503 lets clients retry instead of surfacing a false 501.
        logger.warning(
            "LIVE_RACE_DATA_UNAVAILABLE venue=%s race_no=%s date=%s detail=%s",
            venue, race_no, normalized_date, detail[:240],
        )
        raise HTTPException(
            status_code=503,
            detail=detail,
            headers={"Retry-After": "60"},
        ) from exc


@app.get("/api/history/fund-allocation-backtest/diagnostics")
def fund_allocation_backtest_odds_diagnostics(
    start_date: str = Query(..., pattern=r"^\d{8}$"),
    end_date: str = Query(..., pattern=r"^\d{8}$"),
):
    """Read-only explanation of missing odds coverage for saved prediction/result races."""
    try:
        start_dt = datetime.strptime(start_date, "%Y%m%d").date()
        end_dt = datetime.strptime(end_date, "%Y%m%d").date()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="開始日・終了日が正しくありません。") from exc
    if end_dt < start_dt or (end_dt - start_dt).days > 365:
        raise HTTPException(status_code=422, detail="期間は1日以上、最大366日以内で指定してください。")
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="履歴DBに接続できません。")

    try:
        with provider._db_connect() as db:
            db.row_factory = sqlite3.Row
            races = db.execute("""
                SELECT p.race_date, p.venue_code, p.race_no, p.predicted_tickets_json
                FROM race_predictions p
                JOIN race_evaluations e
                  ON e.race_date=p.race_date AND e.venue_code=p.venue_code AND e.race_no=p.race_no
                WHERE p.race_date>=? AND p.race_date<=?
                ORDER BY p.race_date, p.venue_code, p.race_no
            """, (start_date, end_date)).fetchall()
            snapshots = db.execute("""
                SELECT race_date, venue_code, race_no, captured_at, odds_phase, payload_json
                FROM race_odds_snapshot_history
                WHERE race_date>=? AND race_date<=?
                ORDER BY race_date, venue_code, race_no, captured_at DESC, id DESC
            """, (start_date, end_date)).fetchall()
            audits = db.execute("""
                SELECT race_date, venue_code, race_no, status, payload_json, executed_at
                FROM apify_ai_audit_runs
                WHERE race_date>=? AND race_date<=?
            """, (start_date, end_date)).fetchall()
    except Exception as exc:
        logger.exception("FUND_BACKTEST_ODDS_DIAGNOSTICS_READ_FAILED")
        raise HTTPException(status_code=503, detail="検証用オッズ履歴を読み込めませんでした。") from exc

    def valid_odds_map(raw):
        result = {}
        if isinstance(raw, list):
            raw = {
                item.get("ticket"): item.get("odds")
                for item in raw if isinstance(item, dict)
            }
        if not isinstance(raw, dict):
            return result
        for ticket, value in raw.items():
            try:
                odd = float(value)
            except (TypeError, ValueError):
                continue
            if re.fullmatch(r"[1-6]-[1-6]-[1-6]", str(ticket)) and len(set(str(ticket).split("-"))) == 3 and 1 <= odd < float("inf"):
                result[str(ticket)] = odd
        return result

    snapshots_by_race = {}
    for item in snapshots:
        key = (str(item["race_date"]), str(item["venue_code"]).zfill(2), int(item["race_no"]))
        snapshots_by_race.setdefault(key, []).append(item)
    audits_by_race = {
        (str(item["race_date"]), str(item["venue_code"]).zfill(2), int(item["race_no"])): item
        for item in audits
    }

    categories = {
        "no_saved_odds": {"label": "保存オッズなし", "count": 0, "samples": []},
        "partial_snapshot": {"label": "BOATERS等の保存オッズが不足", "count": 0, "samples": []},
        "partial_apify": {"label": "Apify保存オッズが120点未満", "count": 0, "samples": []},
        "ticket_mismatch": {"label": "保存オッズと予想買い目が不一致", "count": 0, "samples": []},
        "covered": {"label": "予想買い目分のオッズあり", "count": 0, "samples": []},
    }
    race_keys = {
        (str(race["race_date"]), str(race["venue_code"]).zfill(2), int(race["race_no"]))
        for race in races
    }
    source_totals = {
        "snapshot_rows": len(snapshots), "apify_rows": len(audits),
        "apify_completed_120": 0, "apify_incomplete": 0, "apify_failed": 0,
        "apify_races_matching_prediction_results": 0,
        "apify_matching_completed_120": 0, "apify_matching_incomplete": 0,
        "apify_matching_failed": 0,
        "apify_unmatched_prediction_results": 0,
        "apify_unmatched_completed_120": 0,
    }
    for audit in audits:
        try:
            payload = json.loads(audit["payload_json"] or "{}")
        except (TypeError, ValueError):
            payload = {}
        odds = valid_odds_map(payload.get("odds") if isinstance(payload, dict) else None)
        complete_120 = audit["status"] == "completed" and len(odds) == 120
        if complete_120:
            source_totals["apify_completed_120"] += 1
        elif audit["status"] == "failed":
            source_totals["apify_failed"] += 1
        else:
            source_totals["apify_incomplete"] += 1

        audit_key = (
            str(audit["race_date"]), str(audit["venue_code"]).zfill(2),
            int(audit["race_no"]),
        )
        if audit_key in race_keys:
            source_totals["apify_races_matching_prediction_results"] += 1
            if complete_120:
                source_totals["apify_matching_completed_120"] += 1
            elif audit["status"] == "failed":
                source_totals["apify_matching_failed"] += 1
            else:
                source_totals["apify_matching_incomplete"] += 1
        else:
            source_totals["apify_unmatched_prediction_results"] += 1
            if complete_120:
                source_totals["apify_unmatched_completed_120"] += 1

    for race in races:
        key = (str(race["race_date"]), str(race["venue_code"]).zfill(2), int(race["race_no"]))
        try:
            tickets_raw = json.loads(race["predicted_tickets_json"] or "[]")
        except (TypeError, ValueError):
            tickets_raw = []
        if isinstance(tickets_raw, dict):
            tickets_raw = tickets_raw.get("tickets") or tickets_raw.get("items") or []
        tickets = []
        for item in tickets_raw if isinstance(tickets_raw, list) else []:
            ticket = str(item.get("ticket") or item.get("combination") or "") if isinstance(item, dict) else str(item)
            if re.fullmatch(r"[1-6]-[1-6]-[1-6]", ticket) and len(set(ticket.split("-"))) == 3 and ticket not in tickets:
                tickets.append(ticket)

        snapshot_maps = []
        for snap in snapshots_by_race.get(key, []):
            try:
                payload = json.loads(snap["payload_json"] or "{}")
            except (TypeError, ValueError):
                payload = {}
            snapshot_maps.append(valid_odds_map((payload.get("odds") or payload.get("live_odds")) if isinstance(payload, dict) else None))
        audit = audits_by_race.get(key)
        audit_map = {}
        audit_status = None
        if audit:
            audit_status = str(audit["status"])
            try:
                payload = json.loads(audit["payload_json"] or "{}")
            except (TypeError, ValueError):
                payload = {}
            audit_map = valid_odds_map(payload.get("odds") if isinstance(payload, dict) else None)

        snapshot_coverage = max((sum(ticket in odds for ticket in tickets) for odds in snapshot_maps), default=0)
        apify_coverage = sum(ticket in audit_map for ticket in tickets)
        required = len(tickets)
        has_any_source = bool(snapshot_maps) or bool(audit)
        if required and (snapshot_coverage == required or apify_coverage == required):
            category = "covered"
        elif not has_any_source:
            category = "no_saved_odds"
        elif snapshot_coverage or apify_coverage:
            category = "partial_snapshot" if snapshot_coverage >= apify_coverage else "partial_apify"
        else:
            category = "ticket_mismatch"
        bucket = categories[category]
        bucket["count"] += 1
        if len(bucket["samples"]) < 12:
            bucket["samples"].append({
                "date": key[0], "venue": int(key[1]), "race_no": key[2],
                "required_ticket_count": required,
                "snapshot_count": len(snapshot_maps),
                "snapshot_max_matching_tickets": snapshot_coverage,
                "apify_status": audit_status,
                "apify_matching_tickets": apify_coverage,
            })

    return {
        "start_date": start_date, "end_date": end_date,
        "prediction_result_races": len(races),
        "categories": categories,
        "source_totals": source_totals,
        "read_only": True,
        "note": "原因別の件数と各分類の最大12レースの例です。通常オッズ・ライブオッズ・購入記録・資金配分は変更しません。",
    }


# Read-only KRESTIVA dashboard endpoints (production-safe).
@app.get("/api/ss-odds-hunt")
def get_ss_odds_hunt(date: str | None = Query(default=None, pattern=r"^\d{8}$")):
    """Read-only list of four-model SS-rank races with fresh market combined odds."""
    race_date = date or datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
    try:
        datetime.strptime(race_date, "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。") from exc
    if not getattr(provider, "_db_available", False):
        return {"available": False, "date": race_date, "races": [],
                "reason": "staging_database_unavailable", "read_only": True}
    venue_names = {
        "1":"桐生","2":"戸田","3":"江戸川","4":"平和島","5":"多摩川","6":"浜名湖",
        "7":"蒲郡","8":"常滑","9":"津","10":"三国","11":"びわこ","12":"住之江",
        "13":"尼崎","14":"鳴門","15":"丸亀","16":"児島","17":"宮島","18":"徳山",
        "19":"下関","20":"若松","21":"芦屋","22":"福岡","23":"唐津","24":"大村"
    }
    required = ("new_ai_v2", "legacy_ai", "rideside", "krestiva_character")
    try:
        with provider._db_connect() as db:
            rows = db.execute(
                """SELECT venue_code,race_no,model_key,heads_json,tickets_json
                   FROM model_race_predictions
                   WHERE race_date=? AND model_key IN (?,?,?,?)
                   ORDER BY CAST(venue_code AS INTEGER),race_no,model_key""",
                (race_date, *required),
            ).fetchall()
        grouped = {}
        for row in rows:
            key = (str(row[0]).lstrip("0") or "0", int(row[1]))
            grouped.setdefault(key, {})[str(row[2])] = {
                "heads": row[3], "tickets": row[4]
            }
        # Read all saved odds snapshots for the requested date in one DB round trip.
        # The previous per-race get_odds_snapshot() calls caused N+1 queries and
        # made this dashboard endpoint take tens of seconds on staging.
        snapshots_by_race = {}
        with provider._db_connect() as db:
            db.row_factory = sqlite3.Row
            snapshot_rows = db.execute(
                """SELECT venue_code,race_no,payload_json,source,collected_at
                   FROM race_odds_snapshots WHERE race_date=?""",
                (race_date,),
            ).fetchall()
        for snapshot_row in snapshot_rows:
            try:
                saved_snapshot = json.loads(snapshot_row["payload_json"] or "{}")
            except (TypeError, ValueError):
                saved_snapshot = {}
            if not isinstance(saved_snapshot, dict):
                saved_snapshot = {}
            saved_snapshot.setdefault("source", snapshot_row["source"])
            saved_snapshot["persisted_at"] = snapshot_row["collected_at"]
            saved_snapshot["persistence"] = "PostgreSQL/SQLite"
            snapshot_key = (str(snapshot_row["venue_code"]).lstrip("0") or "0", int(snapshot_row["race_no"]))
            snapshots_by_race[snapshot_key] = saved_snapshot

        results = []
        for (venue_code, race_no), models in sorted(grouped.items(), key=lambda item:(int(item[0][0]),item[0][1])):
            if any(model not in models for model in required):
                continue
            head_votes, ticket_votes = {}, {}
            for model in required:
                try:
                    heads = json.loads(models[model]["heads"] or "[]")
                except (TypeError, ValueError):
                    heads = []
                clean_heads = []
                for item in heads if isinstance(heads, list) else []:
                    try:
                        lane = int(item.get("boat") if isinstance(item, dict) else item)
                        if lane in range(1,7) and lane not in clean_heads:
                            clean_heads.append(lane)
                    except (TypeError, ValueError):
                        continue
                for lane in clean_heads[:2]:
                    head_votes[lane] = head_votes.get(lane, 0) + 1
                try:
                    tickets = json.loads(models[model]["tickets"] or "[]")
                except (TypeError, ValueError):
                    tickets = []
                clean_tickets = set()
                for item in tickets if isinstance(tickets, list) else []:
                    ticket = item if isinstance(item, str) else (item or {}).get("ticket")
                    if isinstance(ticket, str) and re.fullmatch(r"[1-6]-[1-6]-[1-6]", ticket) and len(set(ticket.split("-"))) == 3:
                        clean_tickets.add(ticket)
                for ticket in clean_tickets:
                    ticket_votes[ticket] = ticket_votes.get(ticket, 0) + 1
            common_tickets = sorted(ticket for ticket, votes in ticket_votes.items() if votes >= 3)
            strongest_head = max(head_votes.values(), default=0)
            strongest_ticket = max(ticket_votes.values(), default=0)
            if strongest_head < 3 or strongest_ticket < 3 or not common_tickets:
                continue
            snapshot = snapshots_by_race.get((venue_code, race_no), {})
            closing = snapshot.get("closing_odds") if isinstance(snapshot.get("closing_odds"), dict) else {}
            live = snapshot.get("live_odds") if isinstance(snapshot.get("live_odds"), dict) else {}
            if not live and snapshot.get("odds_phase") != "closing" and isinstance(snapshot.get("odds"), dict):
                live = snapshot.get("odds")
            if not closing and snapshot.get("odds_phase") == "closing" and isinstance(snapshot.get("odds"), dict):
                closing = snapshot.get("odds")
            phase = "closing" if closing and all(ticket in closing for ticket in common_tickets) else "live"
            odds_map = closing if phase == "closing" else live
            captured_at = (
                snapshot.get("closing_fetched_at") or snapshot.get("fetched_at")
                if phase == "closing" else
                snapshot.get("live_fetched_at") or snapshot.get("fetched_at")
            )
            age_seconds = None
            fresh = False
            if captured_at:
                try:
                    captured = datetime.fromisoformat(str(captured_at).replace("Z", "+00:00"))
                    if captured.tzinfo is None:
                        captured = captured.replace(tzinfo=ZoneInfo("Asia/Tokyo"))
                    age_seconds = max(0, int((datetime.now(ZoneInfo("Asia/Tokyo")) - captured.astimezone(ZoneInfo("Asia/Tokyo"))).total_seconds()))
                    fresh = age_seconds <= 180
                except (TypeError, ValueError, OverflowError):
                    fresh = False
            valid_odds = {}
            if isinstance(odds_map, dict):
                for ticket in common_tickets:
                    try:
                        value = float(odds_map.get(ticket))
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(value) and value >= 1:
                        valid_odds[ticket] = value
            complete = len(valid_odds) == len(common_tickets)
            combined = round(combined_odds(valid_odds), 3) if fresh and complete else None
            tier = "大穴" if combined is not None and combined >= 5 else "中穴" if combined is not None and combined >= 3 else "基準未満" if combined is not None else "オッズ確認待ち"
            results.append({
                "venue": int(venue_code), "venue_name": venue_names.get(venue_code, "場名不明"),
                "race_no": race_no, "ss_rank": True, "head_agreement": strongest_head,
                "ticket_agreement": strongest_ticket, "tickets": common_tickets,
                "ticket_count": len(common_tickets), "combined_odds": combined, "tier": tier,
                "odds_phase": phase, "odds_source": snapshot.get("source") or "保存済みオッズ",
                "captured_at": captured_at, "odds_age_seconds": age_seconds,
                "odds_complete": complete, "odds_fresh": fresh,
                "note": "合成オッズはSS共通買い目（3/4モデル以上一致）の各オッズから逆数合算で算出。"
            })
        results.sort(key=lambda item: (
            0 if item["tier"] == "大穴" else 1 if item["tier"] == "中穴" else 2,
            -(item["combined_odds"] or 0), item["venue"], item["race_no"]
        ))
        return {
            "available": True, "date": race_date, "races": results,
            "ss_races": len(results),
            "mid_hole": sum(1 for item in results if item["tier"] == "中穴"),
            "long_shot": sum(1 for item in results if item["tier"] == "大穴"),
            "below_threshold": sum(1 for item in results if item["tier"] == "基準未満"),
            "waiting_odds": sum(1 for item in results if item["tier"] == "オッズ確認待ち"),
            "freshness_limit_seconds": 180,
            "read_only": True,
        }
    except Exception as exc:
        logger.exception("SS_ODDS_HUNT_READ_FAILED")
        raise HTTPException(status_code=503, detail="SSランク・合成オッズ一覧を読み込めませんでした。") from exc


@app.get("/api/predictions/saved/{race_date}/{venue}/{race_no}")
def saved_race_prediction(race_date: str, venue: str, race_no: int):
    if not re.fullmatch(r"\d{8}", str(race_date or "")):
        raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。")
    if not str(venue).isdigit() or int(venue) not in range(1, 25) or race_no not in range(1, 13):
        raise HTTPException(status_code=422, detail="競艇場またはレース番号が正しくありません。")
    return provider.get_saved_race_prediction(race_date, str(venue), race_no)


@app.get("/api/predictions/venue-status/{race_date}/{venue}")
def venue_prediction_status(race_date: str, venue: str):
    if not re.fullmatch(r"\d{8}", str(race_date or "")):
        raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。")
    try:
        datetime.strptime(race_date, "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="実在する日付を指定してください。") from exc
    if not str(venue).isdigit() or int(venue) not in range(1, 25):
        raise HTTPException(status_code=422, detail="競艇場コードは1〜24で指定してください。")
    return provider.get_venue_prediction_status(race_date, str(venue))


# Read-only Apify audit endpoints. These never start Actor runs or import live odds.
@app.get("/api/diagnostics/apify")
async def diagnose_apify_connection():
    """Read-only Apify diagnostics. Does not start an Actor run or spend Actor compute."""
    import httpx

    token = os.getenv("APIFY_API_TOKEN", "").strip()
    configured_actor_id = os.getenv("APIFY_ACTOR_ID", "").strip()
    actor_id = configured_actor_id or "jpopendata~japan-boatrace"
    result = {
        "token_configured": bool(token),
        "actor_id_configured": bool(configured_actor_id),
        "actor_id": actor_id,
        "limits_http_status": None,
        "actor_http_status": None,
        "monthly_usage_usd": None,
        "monthly_limit_usd": None,
        "ok": False,
        "read_only": True,
        "actor_run_started": False,
    }
    if not token:
        result["error"] = "APIFY_API_TOKEN is not configured"
        return result

    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    async with httpx.AsyncClient(timeout=httpx.Timeout(12.0, connect=5.0), follow_redirects=True) as client:
        try:
            limits_response = await client.get("https://api.apify.com/v2/users/me/limits", headers=headers)
            result["limits_http_status"] = limits_response.status_code
            if limits_response.is_success:
                data = (limits_response.json() or {}).get("data") or {}
                current = data.get("current") or {}
                limits = data.get("limits") or {}
                result["monthly_usage_usd"] = current.get("monthlyUsageUsd")
                result["monthly_limit_usd"] = limits.get("maxMonthlyUsageUsd")
        except httpx.HTTPError as exc:
            result["limits_error"] = type(exc).__name__

        try:
            actor_response = await client.get(
                f"https://api.apify.com/v2/acts/{actor_id}",
                headers=headers,
            )
            result["actor_http_status"] = actor_response.status_code
            result["actor_accessible"] = actor_response.is_success
        except httpx.HTTPError as exc:
            result["actor_error"] = type(exc).__name__
            result["actor_accessible"] = False

    result["ok"] = (
        result["limits_http_status"] == 200
        and result["actor_http_status"] == 200
    )
    return result


@app.get("/api/odds/apify-audit/coverage")
def get_apify_audit_coverage(date: str = Query(default=None, pattern=r"^\d{8}$")):
    """Read-only 24-venue / 12-race audit coverage; never starts Apify runs."""
    race_date = date or datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
    try:
        datetime.strptime(race_date, "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="日付はYYYYMMDDで指定してください。") from exc
    records = {}
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="検証用DBに接続できません。")
    try:
        with provider._db_connect() as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                "SELECT venue_code, race_no, status, payload_json, executed_at FROM apify_ai_audit_runs WHERE race_date=?",
                (race_date,),
            ).fetchall()
        for row in rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except (TypeError, ValueError):
                payload = {}
            priced = int(payload.get("priced_ticket_count") or len(payload.get("odds") or {}))
            summary = payload.get("summary") or {}
            venue, race_no = int(row["venue_code"]), int(row["race_no"])
            records[(venue, race_no)] = {
                "status": row["status"], "priced_ticket_count": priced,
                "prediction_found": bool(payload.get("prediction_found")),
                "ai_ticket_count": int(payload.get("ai_ticket_count") or 0),
                "matched_count": int(payload.get("matched_count") or 0),
                "missing_count": int(payload.get("missing_count") or 0),
                "combined_odds": summary.get("combined_odds"),
                "combined_odds_status": payload.get("combined_odds_status", "not_calculated"),
                "executed_at": row["executed_at"],
            }
    except Exception as exc:
        logger.exception("APIFY_AUDIT_COVERAGE_READ_FAILED")
        raise HTTPException(status_code=503, detail="検証状況を読み込めませんでした。") from exc
    venues = []
    for venue in range(1, 25):
        races = []
        for race_no in range(1, 13):
            item = records.get((venue, race_no))
            if item:
                state = "complete" if item["status"] == "completed" and item["priced_ticket_count"] == 120 else "incomplete"
                races.append({"race_no": race_no, "state": state, **item})
            else:
                races.append({"race_no": race_no, "state": "not_checked"})
        venues.append({"venue": venue, "checked": sum(x["state"] != "not_checked" for x in races),
                       "complete": sum(x["state"] == "complete" for x in races),
                       "incomplete": sum(x["state"] == "incomplete" for x in races), "races": races})
    checked = sum(v["checked"] for v in venues)
    complete = sum(v["complete"] for v in venues)
    return {"date": race_date, "venues_total": 24, "races_per_venue": 12,
            "races_total": 288, "checked_races": checked, "complete_races": complete,
            "incomplete_races": sum(v["incomplete"] for v in venues),
            "unchecked_races": 288 - checked,
            "coverage_percent": round(complete / 288 * 100, 1),
            "venues": venues, "read_only": True, "actor_run_started": False,
            "live_odds_modified": False, "funds_allocation_modified": False}


@app.get("/api/odds/apify-audit/available")
async def apify_audit_available(race_date: str = Query(..., pattern=r"^\d{8}$")):
    """Read-only list of saved AI predictions eligible for Apify odds comparison."""
    try:
        datetime.strptime(race_date, "%Y%m%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。") from exc
    audit = await asyncio.to_thread(provider.get_prediction_audit, 288, race_date)
    items = []
    for item in audit.get("items") or []:
        tickets = item.get("predicted_tickets") or []
        if not tickets:
            continue
        venue = str(item.get("venue_code") or "").zfill(2)
        race_no = int(item.get("race_no") or 0)
        if venue.isdigit() and 1 <= int(venue) <= 24 and 1 <= race_no <= 12:
            items.append({"venue": int(venue), "race_no": race_no, "ticket_count": len(tickets)})
    return {"date": race_date, "count": len(items), "races": items}



# Read-only historical closing-odds ROI comparison.
def _compute_closing_odds_roi_backtest(start_date: str, end_date: str):
    """Read-only ROI comparison: saved current tickets vs experimental top-two RIDE SIDE tickets."""
    try:
        start_dt = datetime.strptime(start_date, "%Y%m%d").date()
        end_dt = datetime.strptime(end_date, "%Y%m%d").date()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。") from exc
    if end_dt < start_dt or (end_dt - start_dt).days > 365:
        raise HTTPException(status_code=422, detail="期間は1日以上、最大366日以内で指定してください。")
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="履歴DBに接続できません。")

    with provider._db_connect() as db:
        rows = db.execute("""
            SELECT p.race_date,p.venue_code,p.race_no,p.predicted_tickets_json,
                   p.ranking_json,r.result_json,h.payload_json,h.captured_at
            FROM race_predictions p
            JOIN race_results r
              ON r.race_date=p.race_date AND r.venue_code=p.venue_code AND r.race_no=p.race_no
            JOIN race_odds_snapshot_history h
              ON h.race_date=p.race_date AND h.venue_code=p.venue_code AND h.race_no=p.race_no
            WHERE p.race_date BETWEEN ? AND ? AND h.odds_phase='closing'
              AND h.captured_at=(
                SELECT MAX(h2.captured_at) FROM race_odds_snapshot_history h2
                WHERE h2.race_date=p.race_date AND h2.venue_code=p.venue_code
                  AND h2.race_no=p.race_no AND h2.odds_phase='closing'
              )
            ORDER BY p.race_date,p.venue_code,p.race_no
        """, (start_date, end_date)).fetchall()

    summary = {
        "current": {"races": 0, "tickets": 0, "stake_yen": 0, "payout_yen": 0, "hits": 0},
        "experimental": {"races": 0, "tickets": 0, "stake_yen": 0, "payout_yen": 0, "hits": 0},
    }
    daily = {}
    exclusions = {
        "incomplete_closing_odds": 0, "invalid_result": 0,
        "invalid_current_ticket_set": 0, "invalid_ranking": 0,
    }
    included_races = 0
    samples = []

    for row in rows:
        race_date, venue, race_no, tickets_raw, ranking_raw, result_raw, odds_raw, captured_at = row
        try:
            odds_payload = json.loads(odds_raw or "{}")
            odds_map = odds_payload.get("closing_odds") or odds_payload.get("odds") or {}
            if (odds_payload.get("odds_phase") != "closing"
                    or odds_payload.get("race_odds_time_kind") != "closing"
                    or int(odds_payload.get("priced_ticket_count") or 0) != 120
                    or int(odds_payload.get("missing_odds_count") or 0) != 0
                    or not isinstance(odds_map, dict) or len(odds_map) != 120):
                exclusions["incomplete_closing_odds"] += 1
                continue

            result = json.loads(result_raw or "{}")
            trifecta = ((result.get("payouts") or {}).get("trifecta") or [])
            payout_item = next((item for item in trifecta if isinstance(item, dict)), None)
            if not payout_item:
                exclusions["invalid_result"] += 1
                continue
            winning = str(payout_item.get("combination") or "").replace("－", "-").replace("−", "-").replace(" ", "")
            if not re.fullmatch(r"[1-6]-[1-6]-[1-6]", winning) or len(set(winning.split("-"))) != 3:
                exclusions["invalid_result"] += 1
                continue
            payout100 = int(payout_item.get("amount") or payout_item.get("payout") or 0)
            if payout100 <= 0:
                exclusions["invalid_result"] += 1
                continue

            current_tickets = json.loads(tickets_raw or "[]")
            current_tickets = list(dict.fromkeys(
                str(item.get("ticket") if isinstance(item, dict) else item)
                .replace("－", "-").replace("−", "-").replace(" ", "")
                for item in current_tickets
            ))
            current_tickets = [ticket for ticket in current_tickets
                               if re.fullmatch(r"[1-6]-[1-6]-[1-6]", ticket)]
            if len(current_tickets) != 28:
                exclusions["invalid_current_ticket_set"] += 1
                continue

            ranking = json.loads(ranking_raw or "[]")
            if not isinstance(ranking, list) or len(ranking) != 6:
                exclusions["invalid_ranking"] += 1
                continue
            experimental_order = sorted(
                ranking,
                key=lambda item: (-float(item.get("experimental_score") or item.get("score") or 0),
                                  int(item["boat"]))
            )
            experimental_heads = [int(item["boat"]) for item in experimental_order[:2]]
            experimental_tickets = candidate_tickets(experimental_heads)
            if len(experimental_tickets) != 28:
                exclusions["invalid_ranking"] += 1
                continue

            race_key = f"{race_date}-{str(venue).zfill(2)}-{int(race_no)}"
            included_races += 1
            day = daily.setdefault(str(race_date), {
                "current": {"races": 0, "stake_yen": 0, "payout_yen": 0, "hits": 0},
                "experimental": {"races": 0, "stake_yen": 0, "payout_yen": 0, "hits": 0},
            })
            for strategy, tickets in (("current", current_tickets), ("experimental", experimental_tickets)):
                # Same 28-ticket set size and same 100-yen unit stake for both strategies.
                hit = winning in tickets
                returned = payout100 if hit else 0
                stake = len(tickets) * 100
                target = summary[strategy]
                target["races"] += 1
                target["tickets"] += len(tickets)
                target["stake_yen"] += stake
                target["payout_yen"] += returned
                target["hits"] += int(hit)
                day[strategy]["races"] += 1
                day[strategy]["stake_yen"] += stake
                day[strategy]["payout_yen"] += returned
                day[strategy]["hits"] += int(hit)
            if len(samples) < 30:
                samples.append({
                    "race": race_key, "winning": winning, "payout_per_100": payout100,
                    "current_hit": winning in current_tickets,
                    "experimental_hit": winning in experimental_tickets,
                    "experimental_heads": experimental_heads,
                    "closing_odds_captured_at": captured_at,
                })
        except (TypeError, ValueError, KeyError, AttributeError, json.JSONDecodeError):
            exclusions["invalid_result"] += 1
            continue

    for strategy, values in summary.items():
        stake = values["stake_yen"]
        values["net_yen"] = values["payout_yen"] - stake
        values["roi_percent"] = round(values["payout_yen"] * 100 / stake, 2) if stake else None
        values["hit_rate_percent"] = round(values["hits"] * 100 / values["races"], 2) if values["races"] else None
    for day in daily.values():
        for values in day.values():
            values["net_yen"] = values["payout_yen"] - values["stake_yen"]
            values["roi_percent"] = round(values["payout_yen"] * 100 / values["stake_yen"], 2) if values["stake_yen"] else None
            values["hit_rate_percent"] = round(values["hits"] * 100 / values["races"], 2) if values["races"] else None

    return {
        "status": "completed", "start_date": start_date, "end_date": end_date,
        "method": "保存済み現行28点 vs 実験AI上位2艇から再生成したRIDE SIDE28点。締切オッズ120点完備・確定3連単払戻のみ。各点100円。",
        "races_with_closing_snapshot": len(rows), "included_races": included_races,
        "summary": summary, "daily": daily, "exclusions": exclusions,
        "samples": samples,
        "limitations": [
            "払戻は確定3連単の100円あたり金額を使用。",
            "締切オッズは投票時点の価格を保証せず、回収率は締切値を使った歴史的シミュレーション。",
            "実験AIは保存済みranking_jsonのexperimental_scoreから頭候補を再構成。",
            "データがそろったレースだけの比較であり、全開催レースを代表するとは限らない。",
        ],
    }

@app.get("/api/history/roi-backtest")
def closing_odds_roi_backtest(
    start_date: str = Query(..., pattern=r"^\d{8}$"),
    end_date: str = Query(..., pattern=r"^\d{8}$"),
):
    """Read-only closing-odds ROI backtest for current vs experimental RIDE SIDE."""
    return _compute_closing_odds_roi_backtest(start_date, end_date)


# Bounded sequential batch runner for read-only course-shadow comparisons.
@app.post("/api/history/course-shadow/compare/batch", status_code=202)
async def start_course_shadow_compare_batch(
    background_tasks: BackgroundTasks,
    start_date: str = Query(...),
    end_date: str = Query(...),
):
    """Queue a bounded date range and run comparisons sequentially to limit DB load."""
    try:
        start = datetime.strptime(start_date, "%Y%m%d").date()
        end = datetime.strptime(end_date, "%Y%m%d").date()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。") from exc
    if end < start:
        raise HTTPException(status_code=422, detail="終了日は開始日以降にしてください。")
    if (end - start).days > 30:
        raise HTTPException(status_code=422, detail="一度に指定できる期間は最大31日です。")
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="履歴DBに接続できません。")

    dates = [(start + timedelta(days=offset)).strftime("%Y%m%d")
             for offset in range((end - start).days + 1)]
    queued = []
    skipped = []
    now = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
    try:
        with provider._db_connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS course_shadow_compare_jobs (
                    job_id TEXT PRIMARY KEY, race_date TEXT NOT NULL, status TEXT NOT NULL,
                    created_at TEXT NOT NULL, started_at TEXT, updated_at TEXT NOT NULL,
                    finished_at TEXT, result_json TEXT, error TEXT
                )
            """)
            for day in dates:
                existing = db.execute("""
                    SELECT job_id,status FROM course_shadow_compare_jobs
                    WHERE race_date=? AND status IN ('queued','running','completed')
                    ORDER BY created_at DESC LIMIT 1
                """, (day,)).fetchone()
                if existing:
                    skipped.append({"race_date": day, "job_id": existing[0], "status": existing[1]})
                    continue
                job_id = secrets.token_hex(16)
                db.execute("""
                    INSERT INTO course_shadow_compare_jobs
                    (job_id,race_date,status,created_at,updated_at)
                    VALUES (?,?,'queued',?,?)
                """, (job_id, day, now, now))
                queued.append({"race_date": day, "job_id": job_id, "status": "queued"})
    except Exception as exc:
        logger.exception("COURSE_SHADOW_COMPARE_BATCH_CREATE_FAILED")
        raise HTTPException(status_code=503, detail="一括比較ジョブを保存できませんでした。") from exc

    background_tasks.add_task(_run_course_shadow_compare_batch, queued)
    return {"status": "queued" if queued else "no_new_jobs",
            "start_date": start_date, "end_date": end_date,
            "queued_count": len(queued), "skipped": skipped, "jobs": queued}

def _run_course_shadow_compare_batch(jobs):
    """Execute queued shadow comparisons one at a time to protect the database."""
    for item in jobs:
        _run_course_shadow_compare_job(item["job_id"], item["race_date"])

# Mobile-first historical ROI review page.
@app.get("/roi-backtest.html", response_class=HTMLResponse)
def closing_odds_roi_backtest_page():
    """Mobile-first fund allocation backtest page; read-only and staging-safe."""
    return """<!doctype html><html lang="ja"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>KRESTIVA AI 資金配分検証</title>
<style>
:root{color-scheme:dark}*{box-sizing:border-box}body{margin:0;background:#0b1020;color:#edf2ff;font-family:-apple-system,BlinkMacSystemFont,sans-serif;padding:16px}
main{max-width:760px;margin:auto}h1{font-size:23px;margin:8px 0}p{color:#aebbd4;line-height:1.65}
.panel{background:#151e32;border:1px solid #2a3856;border-radius:16px;padding:15px;margin:13px 0}
label{display:block;color:#aebbd4;font-size:13px;margin:10px 0 5px}input,button{font:inherit;border-radius:10px;padding:13px;border:1px solid #3a4b6d;background:#0e172a;color:#fff;width:100%}
button{background:#4d7cff;border:0;font-weight:700;margin-top:14px;font-size:16px}.grid{display:grid;grid-template-columns:1fr 1fr;gap:9px}
.metric{background:#0e172a;border-radius:12px;padding:12px;min-width:0}.metric b{display:block;font-size:21px;margin:6px 0}.muted{font-size:12px;color:#91a1bd}
table{width:100%;border-collapse:collapse;font-size:13px}td,th{text-align:right;padding:9px 4px;border-bottom:1px solid #2a3856}td:first-child,th:first-child{text-align:left}
.good{color:#8fe0b0}.bad{color:#ff9b9b}pre{white-space:pre-wrap;overflow-wrap:anywhere;color:#c8d5ef;font-size:12px}
@media(max-width:420px){.grid{grid-template-columns:1fr 1fr}.metric b{font-size:19px}}
</style><main><h1>KRESTIVA AI 資金配分検証</h1>
<p>1レース予算を決め、買い目14点の均等配分とトリガミ抑制型配分を比較します。AI優先・オッズ調整・現行買い目の選び方も検証します。</p>
<section class="panel"><label>開始日（YYYYMMDD）</label><input id="start" value="20261210" inputmode="numeric">
<label>終了日（YYYYMMDD）</label><input id="end" value="20261216" inputmode="numeric">
<label>1レース予算（円）</label><input id="budget" type="number" min="100" max="100000" step="100" value="5000" inputmode="numeric">
<button id="run">資金配分を検証</button><p id="status" class="muted">初期設定は1レース5,000円です。</p></section>
<div id="output"></div>
<section class="panel muted">読み取り専用の過去シミュレーションです。購入記録・本番予想・ライブ資金配分は変更しません。保存オッズが不足するレースは検証対象外になります。</section></main>
<script>
const yen=n=>Number(n||0).toLocaleString('ja-JP')+'円';
const pct=n=>n==null?'—':Number(n).toFixed(2)+'%';
const safe=n=>Number(n||0).toLocaleString('ja-JP');
const card=(name,x)=>'<div class="metric"><span>'+name+'</span><b>'+pct(x.roi)+'</b><div>収支 '+yen(x.profit)+'</div><div>払戻 '+yen(x.estimated_return)+'</div><div>投資 '+yen(x.stake)+'</div><div>的中 '+safe(x.hits)+' / '+safe(x.races)+'</div><div>トリガミ '+safe(x.tragami)+'件</div></div>';
document.getElementById('run').addEventListener('click',async()=>{
 const start=document.getElementById('start').value.trim(),end=document.getElementById('end').value.trim(),budget=Number(document.getElementById('budget').value);
 const status=document.getElementById('status'),out=document.getElementById('output');
 if(!/^\d{8}$/.test(start)||!/^\d{8}$/.test(end)||!Number.isInteger(budget)||budget<100||budget>100000||budget%100){status.textContent='日付はYYYYMMDD、予算は100円単位・100〜100,000円で入力してください。';return;}
 status.textContent='資金配分を計算中…';out.innerHTML='';
 try{
  const res=await fetch('/api/history/fund-allocation-backtest?start_date='+start+'&end_date='+end+'&budget='+budget);
  const d=await res.json();if(!res.ok)throw new Error(d.detail||JSON.stringify(d));
  let html='<section class="panel"><h2>資金配分比較</h2><div class="grid">'+card('均等配分',d.flat)+card('トリガミ抑制型',d.break_even)+'</div><p>検証可能レース：'+safe(d.tested)+' / 保存予想レース：'+safe(d.races_found)+'<br>オッズ不足：'+safe(d.missing_odds)+' / 配分不可：'+safe(d.unallocatable)+'</p></section>';
  html+='<section class="panel"><h2>買い目の選び方 × 資金配分</h2><table><tr><th>方式</th><th>配分</th><th>回収率</th><th>収支</th></tr>';
  const labels={current_first14:'現行先頭14点',ai_priority:'AI優先14点',odds_adjusted:'オッズ調整14点'};
  for(const [key,label] of Object.entries(labels)){const pair=d.selection_comparison[key]||{};for(const method of ['flat','break_even']){const x=pair[method]||{};html+='<tr><td>'+label+'</td><td>'+(method==='flat'?'均等':'抑制型')+'</td><td>'+pct(x.roi)+'</td><td>'+yen(x.profit)+'</td></tr>';}}
  html+='</table></section><section class="panel"><h2>買い目点数の比較</h2><table><tr><th>点数</th><th>均等 回収率</th><th>抑制型 回収率</th><th>除外</th></tr>';
  for(const n of ['14','18','28']){const x=d.point_comparison[n]||{};html+='<tr><td>'+n+'点</td><td>'+pct((x.flat||{}).roi)+'</td><td>'+pct((x.break_even||{}).roi)+'</td><td>'+safe(x.excluded)+'</td></tr>';}
  html+='</table></section><section class="panel"><h2>検証上の注意</h2><p>'+String(d.note||'')+'</p><p class="muted">トリガミ抑制型は各買い目の払戻下限を予算内で均す試算で、的中や利益を保証するものではありません。締切前の保存オッズを使った推定です。</p></section>';
  out.innerHTML=html;status.textContent='計算完了';
 }catch(e){status.textContent='エラー：'+e.message;}
});
</script></html>"""


# LINE Messaging API webhook for staging notification enrollment.
@app.post("/api/line/webhook")
async def line_messaging_webhook(request: Request):
    """Verify LINE's signature and log privacy-safe event diagnostics for staging setup."""
    channel_secret = os.getenv("LINE_CHANNEL_SECRET", "").strip()
    if not channel_secret:
        logger.error("LINE_WEBHOOK_CONFIG missing_channel_secret=true")
        raise HTTPException(status_code=503, detail="LINE webhook is not configured")
    body = await request.body()
    signature = request.headers.get("x-line-signature", "")
    expected = __import__("base64").b64encode(
        hmac.new(channel_secret.encode("utf-8"), body, hashlib.sha256).digest()
    ).decode("ascii")
    if not signature or not hmac.compare_digest(signature, expected):
        print("LINE_WEBHOOK_SIGNATURE valid=false signature_present=%s", bool(signature))
        raise HTTPException(status_code=401, detail="Invalid LINE signature")
    try:
        payload = json.loads(body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        print("LINE_WEBHOOK_PAYLOAD valid_json=false")
        raise HTTPException(status_code=400, detail="Invalid JSON")

    events = payload.get("events")
    if not isinstance(events, list):
        print("LINE_WEBHOOK_PAYLOAD events_array=false")
        return {"ok": True, "recipient_events": 0}

    print(f"LINE_WEBHOOK_SUMMARY event_count={len(events)}")
    accepted = 0
    for event in events:
        if not isinstance(event, dict):
            print("LINE_WEBHOOK_EVENT type=invalid_event user_id_present=false user_id_format_valid=false")
            continue
        event_type = str(event.get("type") or "missing")
        source = event.get("source") if isinstance(event.get("source"), dict) else {}
        user_id = source.get("userId")
        has_user_id = bool(user_id)
        valid_user_id = bool(user_id and re.fullmatch(r"[UCR][0-9a-fA-F]{32}", str(user_id)))
        print(f"LINE_WEBHOOK_EVENT type={event_type} user_id_present={has_user_id} user_id_format_valid={valid_user_id}")
        if event_type in ("follow", "message") and valid_user_id:
            print(f"LINE_RECIPIENT_EVENT type={event_type} captured=true")
            accepted += 1
        if (
            event_type == "message"
            and valid_user_id
            and isinstance(event.get("message"), dict)
            and event["message"].get("type") == "text"
            and event.get("replyToken")
        ):
            access_token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
            if access_token:
                try:
                    async with httpx.AsyncClient(timeout=8.0) as client:
                        reply_response = await client.post(
                            "https://api.line.me/v2/bot/message/reply",
                            headers={"Authorization": f"Bearer {access_token}"},
                            json={
                                "replyToken": event["replyToken"],
                                "messages": [{
                                    "type": "text",
                                    "text": f"KRESTIVA AI 通知先ID:\\n{user_id}\\n\\nこの文字列をGitHub Secret LINE_TO_USER_ID に登録してください。"
                                }]
                            },
                        )
                    print(f"LINE_ID_REPLY status={reply_response.status_code}")
                except Exception as exc:
                    print(f"LINE_ID_REPLY failed error_type={type(exc).__name__}")
            else:
                print("LINE_ID_REPLY skipped missing_access_token=true")
    print(f"LINE_WEBHOOK_SUMMARY event_count={len(events)} recipient_event_count={accepted}")
    return {"ok": True, "recipient_events": accepted}


@app.get("/api/history/t10-t5-fund-allocation-backtest")
def t10_t5_fund_allocation_backtest(
    start_date: str = Query(..., pattern=r"^\d{8}$"),
    end_date: str = Query(..., pattern=r"^\d{8}$"),
    budget: int = Query(5000, ge=100, le=100000),
):
    """Paired, read-only comparison of T-10 and T-5 odds using identical tickets and races."""
    try:
        start_dt = datetime.strptime(start_date, "%Y%m%d").date()
        end_dt = datetime.strptime(end_date, "%Y%m%d").date()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="日付はYYYYMMDD形式で指定してください。") from exc
    if end_dt < start_dt or (end_dt - start_dt).days > 365:
        raise HTTPException(status_code=422, detail="期間は1日以上、最大366日以内で指定してください。")
    if not getattr(provider, "_db_available", False):
        raise HTTPException(status_code=503, detail="履歴DBに接続できません。")

    with provider._db_connect() as db:
        db.row_factory = sqlite3.Row
        races = db.execute("""
            SELECT p.race_date,p.venue_code,p.race_no,p.predicted_tickets_json,e.actual_order_json
            FROM race_predictions p
            JOIN race_evaluations e
              ON e.race_date=p.race_date AND e.venue_code=p.venue_code AND e.race_no=p.race_no
            WHERE p.race_date>=? AND p.race_date<=?
            ORDER BY p.race_date,p.venue_code,p.race_no
        """, (start_date, end_date)).fetchall()
        snapshots = db.execute("""
            SELECT race_date,venue_code,race_no,captured_at,payload_json
            FROM race_odds_snapshot_history
            WHERE race_date>=? AND race_date<=?
            ORDER BY race_date,venue_code,race_no,captured_at DESC,id DESC
        """, (start_date, end_date)).fetchall()

    latest = {}
    for snap in snapshots:
        try:
            payload = json.loads(snap["payload_json"] or "{}")
            target = str(payload.get("capture_target_minutes") or "")
            if target not in ("10", "5"):
                continue
            key = (str(snap["race_date"]), str(snap["venue_code"]).zfill(2), int(snap["race_no"]), target)
            if key not in latest:
                latest[key] = (str(snap["captured_at"]), payload)
        except (ValueError, TypeError, KeyError):
            continue

    totals = {
        target: {
            method: {"races": 0, "hits": 0, "stake": 0, "estimated_return": 0,
                     "profit": 0, "tragami": 0}
            for method in ("flat", "break_even")
        } for target in ("10", "5")
    }
    exclusions = {"missing_t10": 0, "missing_t5": 0, "incomplete_t10": 0,
                  "incomplete_t5": 0, "invalid_tickets": 0, "invalid_result": 0}
    samples = []
    paired_available = 0
    tested = 0

    def finish_bucket(bucket):
        bucket["roi"] = round(bucket["estimated_return"] / bucket["stake"] * 100, 2) if bucket["stake"] else None
        bucket["hit_rate"] = round(bucket["hits"] / bucket["races"] * 100, 2) if bucket["races"] else None
        bucket["tragami_rate"] = round(bucket["tragami"] / bucket["hits"] * 100, 2) if bucket["hits"] else None

    for row in races:
        race_key = (str(row["race_date"]), str(row["venue_code"]).zfill(2), int(row["race_no"]))
        try:
            raw_tickets = json.loads(row["predicted_tickets_json"] or "[]")
            if isinstance(raw_tickets, dict):
                raw_tickets = raw_tickets.get("tickets") or raw_tickets.get("items") or []
            tickets = []
            for item in raw_tickets if isinstance(raw_tickets, list) else []:
                ticket = str(item.get("ticket") or item.get("combination") or "") if isinstance(item, dict) else str(item)
                ticket = ticket.replace("－", "-").replace("−", "-").replace(" ", "")
                if re.fullmatch(r"[1-6]-[1-6]-[1-6]", ticket) and len(set(ticket.split("-"))) == 3 and ticket not in tickets:
                    tickets.append(ticket)
            if not tickets:
                exclusions["invalid_tickets"] += 1
                continue
            actual = json.loads(row["actual_order_json"] or "[]")
            if not isinstance(actual, list) or len(actual) < 3:
                exclusions["invalid_result"] += 1
                continue
            winning = "-".join(str(x) for x in actual[:3])
            if not re.fullmatch(r"[1-6]-[1-6]-[1-6]", winning) or len(set(winning.split("-"))) != 3:
                exclusions["invalid_result"] += 1
                continue
        except (ValueError, TypeError, AttributeError):
            exclusions["invalid_result"] += 1
            continue

        pair = {}
        missing = False
        for target in ("10", "5"):
            snap = latest.get((*race_key, target))
            if snap is None:
                exclusions["missing_t10" if target == "10" else "missing_t5"] += 1
                missing = True
                continue
            captured_at, payload = snap
            raw_odds = payload.get("odds") or payload.get("live_odds") or {}
            odds = {}
            if isinstance(raw_odds, dict):
                for ticket, value in raw_odds.items():
                    try:
                        odd = float(value)
                    except (TypeError, ValueError):
                        continue
                    if re.fullmatch(r"[1-6]-[1-6]-[1-6]", str(ticket)) and odd >= 1:
                        odds[str(ticket)] = odd
            if not all(ticket in odds for ticket in tickets):
                exclusions["incomplete_t10" if target == "10" else "incomplete_t5"] += 1
                missing = True
                continue
            pair[target] = (captured_at, odds)
        if missing or len(pair) != 2:
            continue
        paired_available += 1
        tested += 1

        race_allocations = {}
        for target in ("10", "5"):
            captured_at, odds = pair[target]
            winning_odds = odds.get(winning)
            hit = winning in tickets and winning_odds is not None

            units, remainder = divmod(budget // 100, len(tickets))
            flat_stakes = {ticket: (units + (1 if idx < remainder else 0)) * 100
                           for idx, ticket in enumerate(tickets)}
            flat_cost = sum(flat_stakes.values())
            flat_return = int(round(flat_stakes.get(winning, 0) * winning_odds)) if hit else 0
            flat_bucket = totals[target]["flat"]
            flat_bucket["races"] += 1
            flat_bucket["stake"] += flat_cost
            flat_bucket["estimated_return"] += flat_return
            flat_bucket["profit"] += flat_return - flat_cost
            if hit:
                flat_bucket["hits"] += 1
                if flat_return < flat_cost:
                    flat_bucket["tragami"] += 1

            minimum_cost = len(tickets) * 100
            low, high = 0, int(budget * max(odds[t] for t in tickets))
            allocation = {ticket: 100 for ticket in tickets}
            if minimum_cost <= budget:
                while low <= high:
                    target_return = (low + high) // 2
                    candidate = {
                        ticket: max(100, int((target_return / odds[ticket] + 99.999999) // 100) * 100)
                        for ticket in tickets
                    }
                    if sum(candidate.values()) <= budget:
                        allocation = candidate
                        low = target_return + 1
                    else:
                        high = target_return - 1
            be_cost = sum(allocation.values())
            be_return = int(round(allocation.get(winning, 0) * winning_odds)) if hit else 0
            be_floor = min(int(round(allocation[t] * odds[t])) for t in tickets)
            be_feasible = minimum_cost <= budget and be_cost <= budget and be_floor >= be_cost
            race_allocations[target] = {
                "feasible": be_feasible, "cost": be_cost, "returned": be_return, "hit": hit
            }

        # Compare break-even allocation only on races feasible at BOTH time points.
        # This keeps the T-10 vs T-5 sample identical rather than changing the denominator.
        if all(race_allocations[target]["feasible"] for target in ("10", "5")):
            for target in ("10", "5"):
                allocation_result = race_allocations[target]
                bucket = totals[target]["break_even"]
                bucket["races"] += 1
                bucket["stake"] += allocation_result["cost"]
                bucket["estimated_return"] += allocation_result["returned"]
                bucket["profit"] += allocation_result["returned"] - allocation_result["cost"]
                if allocation_result["hit"]:
                    bucket["hits"] += 1
                    if allocation_result["returned"] < allocation_result["cost"]:
                        bucket["tragami"] += 1

        if len(samples) < 50:
            samples.append({
                "race": f"{race_key[0]}-{race_key[1]}-{race_key[2]}",
                "winning_ticket": winning,
                "t10_captured_at": pair["10"][0],
                "t5_captured_at": pair["5"][0],
                "t10_winning_odds": pair["10"][1].get(winning),
                "t5_winning_odds": pair["5"][1].get(winning),
                "hit": winning in tickets,
            })

    for target in ("10", "5"):
        for method in ("flat", "break_even"):
            finish_bucket(totals[target][method])

    comparison = {}
    for method in ("flat", "break_even"):
        roi10 = totals["10"][method]["roi"]
        roi5 = totals["5"][method]["roi"]
        comparison[method] = {
            "roi_difference_percentage_points": round(roi5 - roi10, 2)
                if roi10 is not None and roi5 is not None else None,
            "profit_difference_yen": totals["5"][method]["profit"] - totals["10"][method]["profit"],
        }

    return {
        "status": "completed",
        "start_date": start_date,
        "end_date": end_date,
        "budget_per_race_yen": budget,
        "paired_races_tested": tested,
        "paired_races_with_both_snapshots": paired_available,
        "results": {"t10": totals["10"], "t5": totals["5"]},
        "comparison_t5_minus_t10": comparison,
        "exclusions": exclusions,
        "samples": samples,
        "method": "同一レース・同一保存買い目・同一確定着順に限定し、T-10とT-5の最新スナップショットを個別使用。均等配分とトリガミ抑制型を各100円単位・同一予算で比較する読み取り専用試算。",
        "limitations": [
            "締切前オッズによる推定回収率であり、実際の投票時オッズや公式払戻を保証しません。",
            "T-10とT-5の両方で全保存買い目のオッズがそろい、確定着順があるレースだけを同一条件で比較します。",
            "トリガミ抑制型は各買い目の最低払戻を予算内で均す方式で、的中や利益を保証しません。"
        ],
    }

@app.get("/api/research/new-data-capture")
def get_new_data_capture():
    """Read-only coverage for the frozen one-boat candidate research rule."""
    if not getattr(provider, "_db_available", False):
        return {"available": False, "reason": "database_unavailable",
                "prediction_rows": 0, "result_rows": 0, "eligible_races": 0,
                "result_saved": 0, "pending_results": 0, "races": []}
    start_date = "20270101"
    venue_names = {
        "1": "桐生", "2": "戸田", "3": "江戸川", "4": "平和島",
        "5": "多摩川", "6": "浜名湖", "7": "蒲郡", "8": "常滑",
        "9": "津", "10": "三国", "11": "びわこ", "12": "住之江",
        "13": "尼崎", "14": "鳴門", "15": "丸亀", "16": "児島",
        "17": "宮島", "18": "徳山", "19": "下関", "20": "若松",
        "21": "芦屋", "22": "福岡", "23": "唐津", "24": "大村",
    }
    try:
        with provider._db_connect() as db:
            prediction_rows = db.execute(
                """SELECT race_date,venue_code,race_no,feature_evidence_json
                   FROM race_predictions
                   WHERE REPLACE(CAST(race_date AS TEXT),'-','') >= ?
                   ORDER BY race_date,CAST(venue_code AS INTEGER),race_no""",
                (start_date,),
            ).fetchall()
            result_rows = db.execute(
                """SELECT race_date,venue_code,race_no
                   FROM race_results
                   WHERE REPLACE(CAST(race_date AS TEXT),'-','') >= ?""",
                (start_date,),
            ).fetchall()
        result_keys = {
            (str(row[0]).replace("-", ""), str(int(row[1])), int(row[2]))
            for row in result_rows
        }
        eligible = []
        for row in prediction_rows:
            try:
                evidence = json.loads(row[3]) if isinstance(row[3], (str, bytes, bytearray)) else row[3]
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if not isinstance(evidence, dict):
                continue
            boat_one = evidence.get("1") or evidence.get(1)
            if not isinstance(boat_one, dict):
                continue
            features = boat_one.get("features") if isinstance(boat_one.get("features"), dict) else {}
            try:
                rank = int(boat_one.get("overall_rank", boat_one.get("experimental_rank")))
                racer_rate = float(features.get("racer_win_rate"))
                exhibition = float(features.get("exhibition_time"))
                start_timing = float(features.get("start_timing"))
            except (TypeError, ValueError):
                continue
            if not (3 <= rank <= 6 and racer_rate >= 6.0 and exhibition <= 6.70 and start_timing <= 0.08):
                continue
            race_date = str(row[0]).replace("-", "")
            venue_code = str(int(row[1]))
            race_no = int(row[2])
            has_result = (race_date, venue_code, race_no) in result_keys
            eligible.append({
                "race_date": race_date,
                "venue_code": venue_code,
                "venue_name": venue_names.get(venue_code, "場名不明"),
                "race_no": race_no,
                "boat1_ai_rank": rank,
                "boat1_racer_win_rate": racer_rate,
                "boat1_exhibition_time": exhibition,
                "boat1_start_timing": start_timing,
                "result_saved": has_result,
            })
        eligible.sort(key=lambda item: (item["race_date"], int(item["venue_code"]), item["race_no"]), reverse=True)
        saved_count = sum(1 for item in eligible if item["result_saved"])
        return {
            "available": True,
            "start_date": start_date,
            "prediction_rows": len(prediction_rows),
            "result_rows": len(result_rows),
            "eligible_races": len(eligible),
            "result_saved": saved_count,
            "pending_results": len(eligible) - saved_count,
            "races": eligible[:100],
            "rule": "1号艇AI順位3〜6位・選手勝率6.00以上・展示6.70以内・ST0.08以内",
            "ticket_rule": "1号艇→相手AI1位→相手AI5位",
            "read_only": True,
        }
    except Exception as exc:
        logger.exception("NEW_DATA_CAPTURE_READ_FAILED")
        raise HTTPException(status_code=503, detail="新AI検証データの蓄積状況を読み込めませんでした。") from exc