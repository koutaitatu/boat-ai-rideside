import asyncio

import pytest

import httpx

from app.providers.boatrace_openapi import (
    BoatRaceOpenAPIProvider, _BoatersTableParser, _OfficialPayoutTableParser,
    _http_error_diagnostics,
)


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
        if "SELECT venue_code, race_no, result_json FROM race_results WHERE race_date=?" in sql:
            return _Result([])
        if "SELECT venue_code, race_no, heads_json, predicted_tickets_json" in sql:
            return _Result([
                ("14", 1, "[1]", '["1-2-3"]'),
            ])
        if "SELECT p.race_date" in sql:
            return _Result([
                ("20261211", "14", 1, None),
            ])
        if "SELECT venue_code, race_no, scenario_key, tickets_json FROM race_scenario_predictions" in sql:
            return _Result([])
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



def test_scheduled_result_refresh_bypasses_thirty_minute_cache():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    target = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
    provider = object.__new__(BoatRaceOpenAPIProvider)
    provider._db_available = True
    provider._results_payload_cache = {
        target: {"payload": {"programs": {"stadiums": {}}}, "loaded_at": 1}
    }
    provider._finished_results_import_status = {}

    async def load_fresh(date):
        assert date == target
        assert date not in provider._results_payload_cache
        payload = {"programs": {"stadiums": {
            "14": {"races": {"1": {"result": {"racers": {"1": {}, "2": {}, "3": {}}}}}}
        }}}
        provider.loaded_payload = payload
        provider._results_payload_cache[date] = {"payload": payload, "loaded_at": 9999999999}
        return payload

    provider._load_results_payload = load_fresh
    provider._process_finished_results_payload = lambda date, payload: {
        "date": date, "payload_received": payload is provider.loaded_payload
    }
    result = asyncio.run(provider.import_finished_results(target))

    assert result == {"date": target, "payload_received": True}
    assert target in provider._results_payload_cache
    assert provider._results_payload_cache[target]["payload"] is provider.loaded_payload



def test_import_finished_results_rejects_future_dates():
    provider = object.__new__(BoatRaceOpenAPIProvider)
    provider._db_available = True
    with pytest.raises(Exception):
        asyncio.run(provider.import_finished_results("29991231"))


def test_boaters_refresh_includes_model_only_races_and_saves_top_three_without_payout():
    class _CandidateDB:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=()):
            assert "UNION" in sql
            assert "FROM model_race_predictions" in sql
            assert params[:3] == ("20261228", "20261228", "20261228")
            return _Result([("14", 9, None, None)])

    provider = object.__new__(BoatRaceOpenAPIProvider)
    provider._db_available = True
    provider._result_popularity_cache = {}
    provider._db_connect = lambda: _CandidateDB()
    provider._extract_actual_order = lambda payload: [2, 1, 3]
    provider._extract_trifecta_payout = lambda payload: None
    saved = []

    async def get_result_popularity(date, venue, race_no):
        assert (date, venue, race_no) == ("20261228", "14", 9)
        return {"source": "BOATERS", "source_url": "https://example.invalid/result", "payouts": {}}

    provider.get_result_popularity = get_result_popularity
    provider._save_race_result = lambda date, venue, race_no, data: (
        saved.append((date, venue, race_no, data)) or True
    )

    result = asyncio.run(provider.refresh_boaters_results(limit=50, race_date="20261228"))

    assert result["attempted"] == 1
    assert result["fetched"] == 1
    assert result["skipped"] == 0
    assert saved[0][:3] == ("20261228", "14", 9)
    assert saved[0][3]["finish_order"] == [2, 1, 3]
    assert saved[0][3]["payout_available"] is False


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


def test_official_payout_page_parser_maps_venue_and_race_to_trifecta():
    html = """
    <table>
      <tr>
        <th></th>
        <th colspan="3"><img alt="Image: 蒲郡"></th>
        <th colspan="3"><img alt="Image: 下関"></th>
      </tr>
      <tr>
        <td>11R</td>
        <td>1 4 5</td><td>¥3,030</td><td>9</td>
        <td>20:07</td><td></td><td></td>
      </tr>
      <tr>
        <td>12R</td>
        <td>20:45</td><td></td><td></td>
        <td>20:38</td><td></td><td></td>
      </tr>
    </table>
    """
    parser = _OfficialPayoutTableParser(["蒲郡", "下関"])
    parser.feed(html)
    results = parser.results()

    assert results[("蒲郡", 11)] == {
        "combination": "1-4-5",
        "payout": 3030,
        "popularity": 9,
    }
    assert ("蒲郡", 12) not in results
    assert ("下関", 11) not in results



def test_import_finished_results_does_not_save_nonempty_result_without_top_three():
    provider = object.__new__(BoatRaceOpenAPIProvider)
    provider._db_available = True
    provider._load_results_payload = _load_incomplete_payload
    provider._extract_actual_order = lambda data: None
    provider._extract_trifecta_payout = lambda data: None
    provider._finished_results_import_status = {}
    provider.refresh_boaters_fund_settlements = _empty_boaters_settlements
    db = _DB()
    provider._db_connect = lambda: db

    result = asyncio.run(provider.import_finished_results("20261208"))

    assert result["saved_races"] == 0
    assert result["evaluated_predictions"] == 0
    assert result["skipped_or_unavailable"] == 1
    assert db.saved == []


async def _load_incomplete_payload(date):
    return {
        "programs": {
            "stadiums": {
                "14": {"races": {
                    "1": {"result": {"racers": {"1": {}, "2": {}, "3": {}}, "payouts": {}}},
                }}
            }
        }
    }


@pytest.mark.parametrize(
    "actual_order, expected_saved",
    [
        ([1, 2, 3], 1),
        ([6, 2, 4, 1], 1),
        (None, 0),
        ([1, 2], 0),
        ([1, 1, 3], 0),
        ([1, 2, 7], 0),
    ],
)
def test_race_list_background_save_requires_valid_top_three(actual_order, expected_saved):
    provider = object.__new__(BoatRaceOpenAPIProvider)
    provider._extract_actual_order = lambda data: actual_order
    saved = []
    provider._save_race_result = lambda date, venue, race_no, data: (
        saved.append((date, venue, race_no, data)) or True
    )

    provider.save_venue_race_results(
        "20261230",
        "14",
        [{"race_no": 5, "result_data": {"result": {"racers": {}}}}],
    )

    assert len(saved) == expected_saved
    if expected_saved:
        assert saved[0][:3] == ("20261230", "14", 5)


def test_race_list_background_save_ignores_non_dict_and_empty_payloads():
    provider = object.__new__(BoatRaceOpenAPIProvider)
    provider._extract_actual_order = lambda data: [1, 2, 3] if data else None
    saved = []
    provider._save_race_result = lambda *args: saved.append(args) or True

    provider.save_venue_race_results(
        "20261230",
        "14",
        [None, {}, {"race_no": 1, "result_data": None},
         {"race_no": 2, "result_data": {}}],
    )

    assert saved == []


@pytest.mark.parametrize(
    "error, expected_category, expected_status",
    [
        (
            httpx.HTTPStatusError(
                "403 Forbidden",
                request=httpx.Request("GET", "https://www.boatrace.jp/owpc/pc/race/pay"),
                response=httpx.Response(403, request=httpx.Request("GET", "https://www.boatrace.jp/owpc/pc/race/pay")),
            ),
            "http_status",
            403,
        ),
        (httpx.ReadTimeout("read timed out"), "timeout", None),
        (httpx.ConnectError("connection failed"), "connect_error", None),
    ],
)
def test_http_error_diagnostics_classifies_official_result_failures(
    error, expected_category, expected_status
):
    diagnostics = _http_error_diagnostics(error)

    assert diagnostics["category"] == expected_category
    assert diagnostics["status_code"] == expected_status
    assert isinstance(diagnostics["detail"], str)
    assert len(diagnostics["detail"]) <= 240
