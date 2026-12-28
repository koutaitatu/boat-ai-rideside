import json

from app.providers.boatrace_openapi import BoatRaceOpenAPIProvider


class _DB:
    def __init__(self):
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=()):
        self.calls.append((sql, params))
        return self


def test_save_fund_record_persists_real_purchase_and_ticket_details():
    provider = object.__new__(BoatRaceOpenAPIProvider)
    provider._db_available = True
    db = _DB()
    provider._db_connect = lambda: db

    saved = provider.save_fund_record({
        "date": "2026-12-26",
        "venue": 19,
        "race": 6,
        "stake": 1200,
        "payout": 0,
        "recordType": "real",
        "heads": [1, 4],
        "tickets": [{"ticket": "1-4-2", "amount": 600}, {"ticket": "4-1-2", "amount": 600}],
    })

    assert saved is True
    assert len(db.calls) == 1
    sql, params = db.calls[0]
    assert "INSERT INTO fund_records" in sql
    assert "ON CONFLICT(record_key) DO UPDATE" in sql
    assert params[0] == "20261226-19-06"
    assert params[1:6] == ("20261226", "19", 6, 1200, 0)
    assert json.loads(params[7]) == [1, 4]
    assert json.loads(params[8]) == [
        {"ticket": "1-4-2", "amount": 600},
        {"ticket": "4-1-2", "amount": 600},
    ]
    assert params[11] == 0
    assert params[13] == "real"


def test_save_fund_record_keeps_test_records_separate_by_record_type():
    provider = object.__new__(BoatRaceOpenAPIProvider)
    provider._db_available = True
    db = _DB()
    provider._db_connect = lambda: db

    assert provider.save_fund_record({
        "date": "20261226", "venue": 1, "race": 1, "stake": 100,
        "payout": 500, "recordType": "test", "tickets": ["1-2-3"],
    }) is True
    assert db.calls[0][1][13] == "test"
    assert json.loads(db.calls[0][1][8]) == [{"ticket": "1-2-3", "amount": 100}]


def test_save_fund_record_rejects_invalid_ticket_without_writing():
    provider = object.__new__(BoatRaceOpenAPIProvider)
    provider._db_available = True
    db = _DB()
    provider._db_connect = lambda: db

    assert provider.save_fund_record({
        "date": "20261226", "venue": 1, "race": 1, "stake": 100,
        "payout": 0, "tickets": ["1-1-3"],
    }) is False
    assert db.calls == []


def test_save_fund_record_returns_false_when_database_is_unavailable():
    provider = object.__new__(BoatRaceOpenAPIProvider)
    provider._db_available = False
    assert provider.save_fund_record({
        "date": "20261226", "venue": 1, "race": 1, "stake": 100,
        "payout": 0,
    }) is False



def test_save_fund_memo_preserves_valid_ticket_with_zero_amount_during_edit():
    provider = object.__new__(BoatRaceOpenAPIProvider)
    provider._db_available = True
    db = _DB()
    provider._db_connect = lambda: db

    saved = provider.save_fund_memo({
        "date": "20261228", "venue": 19, "race": 6,
        "tickets": [
            {"ticket": "1-4-2", "amount": 600, "odds": 12.5},
            {"ticket": "4-1-2", "amount": 0, "odds": None},
        ],
        "combinedOdds": 8.2,
    })

    assert saved is True
    assert len(db.calls) == 1
    _, params = db.calls[0]
    saved_tickets = json.loads(params[4])
    assert saved_tickets == [
        {"ticket": "1-4-2", "amount": 600, "odds": 12.5},
        {"ticket": "4-1-2", "amount": 0, "odds": None},
    ]
    assert params[6] == 600
