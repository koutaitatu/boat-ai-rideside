from fastapi.testclient import TestClient

from app.main import app
from app import main as main_module


client = TestClient(app)


def test_health_reports_manual_odds():
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["odds"] == "automatic_and_manual"


def test_odds_worker_status_is_read_only_and_reports_capture_counters():
    response = client.get("/api/odds/worker-status")
    assert response.status_code == 200
    data = response.json()
    assert data["capture_targets_minutes"] == [10, 5]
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

    monkeypatch.setattr(main_module.provider, "_load_official_race_progress", fail_progress)
    response = client.get("/api/venue-progress/14")
    assert response.status_code == 200
    data = response.json()
    assert data["available"] is False
    assert data["progress"] is None
    assert "引き続き利用できます" in data["note"]


def test_venue_progress_rejects_invalid_venue():
    response = client.get("/api/venue-progress/25")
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
