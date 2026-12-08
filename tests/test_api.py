from fastapi.testclient import TestClient

from app.main import app
from app import main as main_module


client = TestClient(app)


def test_health_reports_manual_odds():
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["odds"] == "automatic_and_manual"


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

