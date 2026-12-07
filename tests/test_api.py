from fastapi.testclient import TestClient

from app.main import app


client = TestClient(app)


def test_health_reports_manual_odds():
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["odds"] == "official_page_fetch_with_manual_fallback"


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
