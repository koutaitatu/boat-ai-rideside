from fastapi.testclient import TestClient

from app.main import app


client = TestClient(app)


def test_placement_endpoint_returns_six_boats_for_each_place():
    race = {
        "venue": "15",
        "race_no": 1,
        "boats": [
            {
                "boat": boat,
                "racer": f"選手{boat}",
                "racer_win_rate": 6.0,
                "motor_win_rate": 40.0,
                "course_win_rate": 35.0,
                "exhibition_time": 6.85 + boat * 0.01,
                "start_timing": 0.12 + boat * 0.01,
                "course_number": boat,
            }
            for boat in range(1, 7)
        ],
    }
    response = client.post("/api/placement", json=race)
    assert response.status_code == 200
    data = response.json()
    assert data["calibrated"] is False
    assert len(data["places"]) == 3
    assert all(len(place["boats"]) == 6 for place in data["places"])
    assert all(
        round(sum(row["probability_percent"] for row in place["boats"]), 1) == 100.2
        or round(sum(row["probability_percent"] for row in place["boats"]), 1) == 100.0
        for place in data["places"]
    )
