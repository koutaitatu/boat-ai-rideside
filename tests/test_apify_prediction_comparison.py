import json
import sqlite3

from app import main


class FakeProvider:
    def __init__(self, db):
        self._db_available = True
        self._db = db

    def _db_connect(self):
        return self._db


def test_apify_120_odds_compare_with_saved_prediction_read_only(monkeypatch):
    db = sqlite3.connect(":memory:")
    db.execute("""
        CREATE TABLE race_predictions (
            race_date TEXT, venue_code TEXT, race_no INTEGER,
            predicted_tickets_json TEXT
        )
    """)
    tickets = ["1-2-3", "1-2-4", "2-1-3"]
    db.execute(
        "INSERT INTO race_predictions VALUES (?,?,?,?)",
        ("20261214", "01", 1, json.dumps(tickets)),
    )
    db.commit()
    monkeypatch.setattr(main, "provider", FakeProvider(db))

    odds = {"1-2-3": 12.5, "1-2-4": 30.0}
    result = main._compare_apify_odds_with_saved_prediction(
        "20261214", 1, 1, odds
    )

    assert result["available"] is True
    assert result["saved_prediction_found"] is True
    assert result["saved_ticket_count"] == 3
    assert result["matched_ticket_count"] == 2
    assert result["missing_ticket_count"] == 1
    assert result["predicted_tickets"] == [
        {"combination": "1-2-3", "odds": 12.5},
        {"combination": "1-2-4", "odds": 30.0},
    ]
    assert result["missing_tickets"] == ["2-1-3"]

    saved = db.execute(
        "SELECT predicted_tickets_json FROM race_predictions"
    ).fetchone()[0]
    assert json.loads(saved) == tickets


def test_apify_comparison_reports_missing_saved_prediction(monkeypatch):
    db = sqlite3.connect(":memory:")
    db.execute("""
        CREATE TABLE race_predictions (
            race_date TEXT, venue_code TEXT, race_no INTEGER,
            predicted_tickets_json TEXT
        )
    """)
    monkeypatch.setattr(main, "provider", FakeProvider(db))

    result = main._compare_apify_odds_with_saved_prediction(
        "20261214", 1, 1, {"1-2-3": 10.0}
    )

    assert result["available"] is False
    assert result["saved_prediction_found"] is False
    assert result["matched_ticket_count"] == 0
