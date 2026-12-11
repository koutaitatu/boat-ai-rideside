import asyncio

import pytest

from app.providers.boatrace_openapi import BoatRaceOpenAPIProvider, _BoatersTableParser


class _Result:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class _DB:
    def __init__(self):
        self.saved = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=()):
        if "FROM race_predictions" in sql:
            return _Result([
                ("14", 1, "[1]", '["1-2-3"]'),
            ])
        if "FROM fund_records" in sql:
            # No real-purchase record exists in this test fixture.
            return _Result([])
        if "UPDATE fund_records" in sql:
            return _Result([])
        raise AssertionError(f"Unexpected SQL in test double: {sql}")

    def executemany(self, sql, rows):
        self.saved.append((sql, list(rows)))


def test_import_finished_results_saves_all_published_races_and_counts_evaluations():
    provider = object.__new__(BoatRaceOpenAPIProvider)
    provider._db_available = True
    provider._load_results_payload = _load_payload
    provider._extract_actual_order = lambda data: [1, 2, 3]
    provider._extract_trifecta_payout = lambda data: {
        "combination": "1-2-3",
        "payout_per_100": 500,
    }
    provider._finished_results_import_status = {}
    provider.refresh_boaters_fund_settlements = _empty_boaters_settlements
    db = _DB()
    provider._db_connect = lambda: db

    result = asyncio.run(provider.import_finished_results("20261208"))

    assert result["saved_races"] == 2
    assert result["venues_with_results"] == 2
    assert result["evaluated_predictions"] == 1
    assert result["skipped_or_unavailable"] == 1
    assert len(db.saved) == 2


async def _load_payload(date):
    return {
        "programs": {
            "stadiums": {
                "14": {"races": {
                    "1": {"result": {"result": {"payouts": {}}}},
                    "2": {"result": None},
                }},
                "15": {"races": {
                    "3": {"result": {"result": {"payouts": {}}}},
                }},
                "99": {"races": {"1": {"result": {"result": {}}}}},
            }
        }
    }


def test_import_finished_results_rejects_future_dates():
    provider = object.__new__(BoatRaceOpenAPIProvider)
    provider._db_available = True
    with pytest.raises(Exception):
        asyncio.run(provider.import_finished_results("29991231"))


async def _empty_boaters_settlements(date):
    return {"fetched": 0, "settled": 0, "settlements": [], "source": "BOATERS"}


def test_boaters_parser_extracts_trifecta_order_and_dividend():
    parser = _BoatersTableParser()
    parser.feed("""
      <table>
        <tr><th>着</th><th>枠</th></tr>
        <tr><td>1</td><td>4</td></tr>
        <tr><td>2</td><td>1</td></tr>
        <tr><td>3</td><td>3</td></tr>
        <tr><td>3連単</td><td>4 - 1 - 3</td><td>23,570円</td><td>65</td></tr>
      </table>
    """)
    assert parser.finish_order() == [4, 1, 3]
    assert parser.trifecta_payout() == {
        "combination": "4-1-3",
        "payout_per_100": 23570,
        "popularity": 65,
    }
