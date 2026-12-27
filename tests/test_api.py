from fastapi.testclient import TestClient

from app.main import app
from app import main as main_module


client = TestClient(app)


def test_simulation_5000_passes_selected_date_range(monkeypatch):
    captured = {}

    def fake_simulation(date_from=None, date_to=None):
        captured.update(date_from=date_from, date_to=date_to)
        return {"enabled": True, "simulated_races": 0}

    monkeypatch.setattr(main_module.provider, "get_simulation_5000_performance", fake_simulation)
    response = client.get("/api/verification/simulation-5000?date_from=20261219&date_to=20261226")
    assert response.status_code == 200
    assert captured == {"date_from": "20261219", "date_to": "20261226"}


def test_simulation_5000_rejects_invalid_calendar_date():
    response = client.get("/api/verification/simulation-5000?date_from=20261340")
    assert response.status_code == 422


def test_simulation_5000_rejects_reversed_or_oversized_range():
    reversed_response = client.get("/api/verification/simulation-5000?date_from=20261226&date_to=20261219")
    oversized_response = client.get("/api/verification/simulation-5000?date_from=20250101&date_to=20261226")
    assert reversed_response.status_code == 422
    assert oversized_response.status_code == 422


def test_health_reports_manual_odds():
    # The first request is recorded after its response; the second can observe it.
    client.get("/api/health")
    response = client.get("/api/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["odds"] == "automatic_and_manual"
    runtime = data["runtime"]
    assert runtime["requests_total"] >= 1
    assert runtime["request_samples"] >= 1
    assert runtime["thresholds"]["slow_request_ms"] == 1000
    assert runtime["thresholds"]["event_loop_lag_warning_ms"] == 250
    assert runtime["thresholds"]["event_loop_sample_interval_seconds"] == 5


def test_odds_worker_status_is_read_only_and_reports_capture_counters():
    response = client.get("/api/odds/worker-status")
    assert response.status_code == 200
    data = response.json()
    assert data["capture_targets_minutes"] == []
    assert {"attempted", "saved", "failed", "watchlist_count", "server_time"} <= data.keys()
    assert isinstance(data["running"], bool)


def test_rideside_endpoint_returns_fourteen_tickets():
    response = client.get("/api/rideside/4")
    assert response.status_code == 200
    data = response.json()
    assert data["axis"] == [5, 6]
    assert data["count"] == 14


def test_rideside_rejects_invalid_head():
    response = client.get("/api/rideside/7")
    assert response.status_code == 422


def test_analyze_rejects_incomplete_boat_data():
    response = client.post("/api/analyze", json={
        "race": {"venue": "15", "race_no": 10, "boats": []},
        "heads": [1],
    })
    assert response.status_code == 422



def test_venue_race_statistics_uses_race_level_aggregator(monkeypatch):
    async def fake_get_race_statistics(venue, race_no):
        return {"venue": int(venue), "race_no": race_no, "racers": []}

    monkeypatch.setattr(main_module.provider, "get_race_statistics", fake_get_race_statistics)
    response = client.get("/api/venue/15/race/10/statistics")
    assert response.status_code == 200
    assert response.json() == {"venue": 15, "race_no": 10, "racers": []}


def test_race_statistics_alias_returns_same_six_racer_contract(monkeypatch):
    async def fake_get_race_statistics(venue, race_no):
        return {"venue": int(venue), "race_no": race_no, "racers": [{"boat": 1, "available": False}]}

    monkeypatch.setattr(main_module.provider, "get_race_statistics", fake_get_race_statistics)
    response = client.get("/api/race/15/10/statistics")
    assert response.status_code == 200
    assert response.json()["racers"][0]["boat"] == 1


def test_official_k_import_status_is_read_only():
    response = client.get("/api/history/official-k/status")
    assert response.status_code == 200
    assert "storage_enabled" in response.json()
    assert response.json()["running"] is False


def test_official_k_import_requires_server_token(monkeypatch):
    monkeypatch.delenv("OFFICIAL_K_IMPORT_TOKEN", raising=False)
    response = client.post("/api/admin/history/official-k/import?days=183")
    assert response.status_code == 503

def test_venue_progress_upstream_failure_is_non_blocking(monkeypatch):
    async def fail_progress(_race_date):
        raise RuntimeError("upstream unavailable")

    monkeypatch.setattr(main_module.provider, "get_today_venues", fail_progress)
    response = client.get("/api/venue-progress/14")
    assert response.status_code == 200
    data = response.json()
    assert data["available"] is False
    assert data["progress"] is None
    assert "引き続き利用できます" in data["note"]


def test_venue_progress_rejects_invalid_venue():
    response = client.get("/api/venue-progress/25")
    assert response.status_code == 422



def test_fund_memo_endpoint_saves_and_reads_race_scoped_tickets(monkeypatch):
    saved = {}

    def fake_save(memo):
        saved.update(memo)
        return True

    def fake_get(date, venue, race):
        if not saved:
            return None
        return {
            "date": date, "venue": venue, "race": race,
            "tickets": saved["tickets"], "combinedOdds": saved.get("combinedOdds"),
            "totalStake": sum(int(item.get("amount") or 0) for item in saved["tickets"]),
            "updatedAt": "2026-12-16T12:00:00+09:00",
        }

    monkeypatch.setattr(main_module.provider, "save_fund_memo", fake_save)
    monkeypatch.setattr(main_module.provider, "get_fund_memo", fake_get)
    payload = {"tickets": [
        {"ticket": "1-2-3", "amount": 900, "odds": 5.3},
        {"ticket": "1-3-2", "amount": 800, "odds": 8.2},
    ], "combinedOdds": 3.1}
    response = client.put("/api/funds/memo/20261216/15/11", json=payload)
    assert response.status_code == 200
    assert response.json()["saved"] is True
    assert response.json()["totalStake"] == 1700
    loaded = client.get("/api/funds/memo/2026-12-16/15/11")
    assert loaded.status_code == 200
    assert loaded.json()["found"] is True
    assert loaded.json()["tickets"] == payload["tickets"]


def test_fund_memo_endpoint_rejects_invalid_ticket_amount(monkeypatch):
    monkeypatch.setattr(main_module.provider, "save_fund_memo", lambda memo: True)
    response = client.put("/api/funds/memo/20261216/15/11", json={
        "tickets": [{"ticket": "1-1-2", "amount": 150, "odds": 4.2}]
    })
    assert response.status_code == 422


def test_fund_record_endpoint_preserves_test_record_type(monkeypatch):
    saved = {}

    def fake_save(record):
        saved.update(record)
        return True

    monkeypatch.setattr(main_module.provider, "save_fund_record", fake_save)
    monkeypatch.setattr(main_module.provider, "get_fund_performance", lambda: {
        "records": 0, "test_records": 1, "stake": 0, "payout": 0, "net": 0, "roi": None
    })
    response = client.post("/api/funds/records", json={
        "date": "2026-12-09", "venue": 19, "race": 6, "stake": 8000, "payout": 0,
        "recordType": "test", "tickets": [{"ticket": "2-1-3", "amount": 8000}]
    })
    assert response.status_code == 200
    assert saved["recordType"] == "test"
    assert response.json()["performance"]["stake"] == 0


def test_fund_record_endpoint_rejects_unknown_record_type(monkeypatch):
    response = client.post("/api/funds/records", json={
        "date": "2026-12-09", "venue": 19, "race": 6, "stake": 8000, "payout": 0,
        "recordType": "maybe"
    })
    assert response.status_code == 422


def test_analyze_combines_standard_and_inside_escape_ticket_strings(monkeypatch):
    monkeypatch.setattr(main_module.provider, "save_race_prediction", lambda *args, **kwargs: None)
    monkeypatch.setattr(main_module, "_load_boaters_ai_snapshot", lambda *args: {
        "source": "BOATERS test", "captured_at": "2026-12-12T14:00:00+09:00",
        "events": [{"boat": 1, "method": "逃げ", "probability": 72.0, "venue_average": 65.0}]
    })
    boats = []
    for boat in range(1, 7):
        boats.append({
            "boat": boat,
            "racer": f"選手{boat}",
            "racer_win_rate": 7.0 - boat * 0.5,
            "local_win_rate": 6.0 - boat * 0.4,
            "motor_win_rate": 40.0 + boat,
            "boat_win_rate": 35.0 + boat,
            "course_win_rate": 60.0 - boat * 5,
            "entry_course_win_rate": 65.0 if boat == 1 else None,
            "entry_course_win_starts": 12 if boat == 1 else None,
            "exhibition_time": 6.65 + boat * 0.01,
            "start_timing": 0.08 + boat * 0.01,
            "course_number": boat,
        })
    response = client.post("/api/analyze", json={
        "race": {"venue": "17", "race_no": 6, "race_date": "2026-12-12", "boats": boats},
        "heads": [1, 5],
        "odds": {},
    })
    assert response.status_code == 200
    data = response.json()
    unified = data["unified_ticket_ranking"]
    assert len(unified["top_six"]) == 6
    assert len(unified["a_rank"]) <= 6
    assert len(unified["cover"]) <= 6
    assert all(isinstance(row["ticket"], str) for row in unified["top_six"])
    assert any("イン逃げ" in row["sources"] for row in unified["top_six"] + unified["a_rank"] + unified["cover"])

def test_odds_failure_classifier_groups_provider_and_transport_errors():
    from app.providers.boatrace_openapi import classify_odds_failure

    assert classify_odds_failure("ProviderNotConfigured: official odds unavailable") == "provider_not_configured"
    assert classify_odds_failure("HTTPStatusError: 403 Forbidden") == "http_403_forbidden"
    assert classify_odds_failure("HTTPStatusError: 404 Not Found") == "http_404_not_found"
    assert classify_odds_failure("ReadTimeout: timed out") == "timeout"
    assert classify_odds_failure("3連単オッズ不足: 18/120点") == "incomplete_odds"
    assert classify_odds_failure("オッズスナップショット保存失敗") == "save_failed"
    assert classify_odds_failure("HTML解析エラー") == "parse_or_empty"
    assert classify_odds_failure("unexpected upstream response") == "other"


def test_apify_odds_normalizer_accepts_exact_120_combinations():
    rows = [
        {"combination": f"{a}-{b}-{d}", "odds": 10.5}
        for a in range(1, 7)
        for b in range(1, 7) if b != a
        for d in range(1, 7) if d not in (a, b)
    ]
    item = {
        "raceDate": "2026-12-13",
        "stadiumCode": "16",
        "raceNo": 1,
        "trifectaOdds": rows,
    }
    odds = main_module._normalize_apify_trifecta_odds(
        item, expected_date="20261213", expected_venue=16, expected_race=1
    )
    assert len(odds) == 120
    assert odds["3-1-2"] == 10.5


def test_apify_odds_normalizer_collapses_identical_duplicate_rows():
    rows = [
        {"combination": f"{a}-{b}-{d}", "odds": 10.5}
        for a in range(1, 7)
        for b in range(1, 7) if b != a
        for d in range(1, 7) if d not in (a, b)
    ]
    rows.append({"combination": "3-1-2", "odds": 10.5})
    item = {
        "raceDate": "2026-12-13",
        "stadiumCode": "16",
        "raceNo": 1,
        "trifectaOdds": rows,
    }
    odds = main_module._normalize_apify_trifecta_odds(
        item, expected_date="20261213", expected_venue=16, expected_race=1
    )
    assert len(odds) == 120
    assert odds["3-1-2"] == 10.5


def test_apify_odds_normalizer_rejects_conflicting_duplicate_rows():
    rows = [
        {"combination": f"{a}-{b}-{d}", "odds": 10.5}
        for a in range(1, 7)
        for b in range(1, 7) if b != a
        for d in range(1, 7) if d not in (a, b)
    ]
    rows.append({"combination": "3-1-2", "odds": 11.2})
    item = {
        "raceDate": "2026-12-13",
        "stadiumCode": "16",
        "raceNo": 1,
        "trifectaOdds": rows,
    }
    from fastapi import HTTPException
    import pytest
    with pytest.raises(HTTPException) as exc:
        main_module._normalize_apify_trifecta_odds(
            item, expected_date="20261213", expected_venue=16, expected_race=1
        )
    assert exc.value.status_code == 502
    assert "オッズが一致しません" in exc.value.detail


def test_apify_odds_normalizer_rejects_incomplete_or_mismatched_data():
    item = {
        "raceDate": "2026-12-13",
        "stadiumCode": "16",
        "raceNo": 1,
        "trifectaOdds": [{"combination": "1-2-3", "odds": 12.3}],
    }
    from fastapi import HTTPException
    import pytest
    with pytest.raises(HTTPException) as exc:
        main_module._normalize_apify_trifecta_odds(
            item, expected_date="20261213", expected_venue=16, expected_race=1
        )
    assert exc.value.status_code == 502
    assert "1/120" in exc.value.detail


def test_apify_import_endpoint_requires_private_trigger_token(monkeypatch):
    monkeypatch.delenv("APIFY_IMPORT_TRIGGER_TOKEN", raising=False)
    response = client.post("/api/odds/apify-import", json={
        "date": "20261213", "venue": 16, "race_no": 1
    })
    assert response.status_code == 403


def test_boaters_escape_adjustment_rewards_above_average_and_penalizes_below():
    ranking = [
        {"boat": 1, "score": 0.50, "score_percent": 50.0},
        {"boat": 2, "score": 0.54, "score_percent": 54.0},
    ]
    above, above_meta = main_module._apply_boaters_escape_adjustment(
        ranking, {"probability": 80, "venue_average": 60}
    )
    assert above_meta["applied"] is True
    assert above_meta["score_adjustment"] == 0.03
    # Ranking is sorted by adjusted score: boat 2 remains ahead at 0.54,
    # while boat 1 receives the +0.03 BOATERS escape adjustment (0.53).
    assert above[0]["boat"] == 2
    assert above[0]["score"] == 0.54
    assert above[1]["boat"] == 1
    assert above[1]["score"] == 0.53
    assert above[1]["base_score"] == 0.50

    below, below_meta = main_module._apply_boaters_escape_adjustment(
        ranking, {"probability": 40, "venue_average": 60}
    )
    assert below_meta["score_adjustment"] == -0.03
    assert below[0]["boat"] == 2
    assert below[1]["score"] == 0.47


def test_boaters_escape_adjustment_is_disabled_when_data_is_missing():
    ranking = [{"boat": 1, "score": 0.50, "score_percent": 50.0}]
    adjusted, metadata = main_module._apply_boaters_escape_adjustment(ranking, None)
    assert metadata["applied"] is False
    assert metadata["score_adjustment"] == 0.0
    assert adjusted[0]["score"] == 0.50
    assert "補正なし" in metadata["note"]


def test_scenario_analysis_date_filter_accepts_yyyymmdd(monkeypatch):
    calls = {}

    def fake_conditions(race_date=None):
        calls["conditions"] = race_date
        return {"enabled": True, "date": race_date, "conditions": []}

    def fake_pending(race_date=None, limit=100):
        calls["pending"] = race_date
        return {"enabled": True, "races": []}

    monkeypatch.setattr(main_module.provider, "get_scenario_condition_analysis", fake_conditions)
    monkeypatch.setattr(main_module.provider, "get_pending_scenario_races", fake_pending)

    conditions = client.get("/api/scenario-evaluation/conditions?date=20261216")
    pending = client.get("/api/scenario-evaluation/pending?date=20261216")

    assert conditions.status_code == 200
    assert pending.status_code == 200
    assert calls == {"conditions": "20261216", "pending": "20261216"}

async def test_live_unpublished_race_returns_retryable_503(monkeypatch):
    async def unavailable(*args, **kwargs):
        raise main_module.ProviderNotConfigured("指定レースの出走表がまだ公開されていません。")

    monkeypatch.setattr(main_module.provider, "get_race_bundle", unavailable)
    response = client.get("/api/live/14/1")
    assert response.status_code == 503
    assert response.headers["retry-after"] == "60"
    assert "まだ公開されていません" in response.json()["detail"]


async def test_live_invalid_venue_returns_422(monkeypatch):
    async def invalid(*args, **kwargs):
        raise main_module.ProviderNotConfigured("場コードは1〜24で指定してください。")

    monkeypatch.setattr(main_module.provider, "get_race_bundle", invalid)
    response = client.get("/api/live/25/1")
    assert response.status_code == 422
