import asyncio
import json
import sqlite3

import pytest

from app.providers.boatrace_odds import (
    TRIFECTA_ORDER,
    parse_trifecta_odds_html,
)
from app.providers.base import ProviderNotConfigured


def test_official_metadata_fetch_retries_transient_timeout_once():
    from app.providers.boatrace_odds import fetch_official_odds_metadata_response
    import httpx

    class FakeResponse:
        def raise_for_status(self):
            return None

    class FakeClient:
        def __init__(self):
            self.calls = 0
        async def get(self, url, timeout=None, extensions=None):
            self.calls += 1
            if self.calls == 1:
                raise httpx.ReadTimeout("temporary read timeout")
            return FakeResponse()

    client = FakeClient()
    response = asyncio.run(fetch_official_odds_metadata_response(client, "https://example.invalid", max_attempts=2))
    assert isinstance(response, FakeResponse)
    assert client.calls == 2


def test_official_metadata_fetch_does_not_retry_http_status_errors():
    from app.providers.boatrace_odds import fetch_official_odds_metadata_response
    import httpx

    class FakeResponse:
        status_code = 403
        def raise_for_status(self):
            raise httpx.HTTPStatusError("forbidden", request=None, response=self)

    class FakeClient:
        def __init__(self):
            self.calls = 0
        async def get(self, url, timeout=None, extensions=None):
            self.calls += 1
            return FakeResponse()

    client = FakeClient()
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(fetch_official_odds_metadata_response(client, "https://example.invalid", max_attempts=2))
    assert client.calls == 1


def test_official_trifecta_order_has_120_unique_combinations():
    assert len(TRIFECTA_ORDER) == 120
    assert len(set(TRIFECTA_ORDER)) == 120
    assert TRIFECTA_ORDER[0] == (1, 2, 3)


def test_parse_all_120_official_odds_cells_with_quoted_values():
    cells = "".join(
        f'<td class="oddsPoint">{chr(39)}{i + 1}.5{chr(39)}</td>'
        for i in range(120)
    )
    parsed = parse_trifecta_odds_html(cells)
    assert parsed["1-2-3"] == 1.5
    assert parsed["6-5-4"] == 120.5
    assert len(parsed) == 120


def test_parse_all_120_official_odds_cells():
    cells = "".join(
        f'<td class="oddsPoint">{i + 1}.5</td>'
        for i in range(120)
    )
    parsed = parse_trifecta_odds_html(cells)
    assert parsed["1-2-3"] == 1.5
    assert len(parsed) == 120


def test_parse_official_mobile_trifecta_odds_by_id():
    from app.providers.boatrace_odds import parse_official_mobile_trifecta_odds_html

    html = "".join(
        f'<td id="odds3t{a}{b}{c}">'
        f'{"29.4" if (a,b,c)==(1,2,3) else "74.3" if (a,b,c)==(2,1,3) else "4.2"}'
        f'</td>'
        for a in range(1,7) for b in range(1,7) if b != a
        for c in range(1,7) if c not in (a,b)
    )
    parsed = parse_official_mobile_trifecta_odds_html(html)
    assert len(parsed) == 120
    assert parsed["1-2-3"] == 29.4
    assert parsed["2-1-3"] == 74.3


def test_parse_official_mobile_trifecta_odds_from_odds_point_table_without_ids():
    from app.providers.boatrace_odds import parse_official_mobile_trifecta_odds_html

    html = "".join(
        f'<td class="oddsPoint">{i + 1}.5</td>'
        for i in range(120)
    )
    parsed = parse_official_mobile_trifecta_odds_html(html)
    assert len(parsed) == 120
    assert parsed["1-2-3"] == 1.5
    assert parsed["6-5-4"] == 120.5


def test_official_mobile_parser_rejects_missing_or_unavailable_odds():
    from app.providers.boatrace_odds import parse_official_mobile_trifecta_odds_html

    html = "".join(
        f'<td id="odds3t{a}{b}{c}">'
        f'{"-" if (a,b,c)==(1,2,3) else "5.0"}</td>'
        for a in range(1,7) for b in range(1,7) if b != a
        for c in range(1,7) if c not in (a,b)
    )
    with pytest.raises(ProviderNotConfigured):
        parse_official_mobile_trifecta_odds_html(html)


def test_parse_skips_unavailable_cells_without_guessing():
    values = ["-"] + ["2.4"] * 119
    html = "".join(f'<td class="oddsPoint">{value}</td>' for value in values)
    with pytest.raises(ProviderNotConfigured, match="119/120"):
        parse_trifecta_odds_html(html)


def test_parser_rejects_unrecognized_page_structure():
    with pytest.raises(ProviderNotConfigured):
        parse_trifecta_odds_html('<html><body>ページ構造変更</body></html>')




def test_parse_boatrace_open_api_nested_trifecta_odds():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from app.providers.boatrace_odds import parse_boatrace_open_api_odds_payload

    today = datetime.now(ZoneInfo("Asia/Tokyo")).date().isoformat()
    payload = {
        "programs": {
            "stadiums": {
                "15": {
                    "races": {
                        "10": {
                            "date": today,
                            "odds": {
                                "trifecta": {
                                    "1": {"2": {"3": 4.2, "4": 0}, "3": {"2": "8.5"}}
                                }
                            },
                        }
                    }
                }
            }
        }
    }
    result = parse_boatrace_open_api_odds_payload(payload, 15, 10, [1])
    assert result is not None
    assert result["odds"] == {"1-2-3": 4.2, "1-3-2": 8.5}
    assert result["candidate_count"] == 14
    assert result["priced_ticket_count"] == 2
    assert result["missing_odds_count"] == 12


def test_parse_boatrace_open_api_full_market_requires_all_120_numeric_odds():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from app.providers.boatrace_odds import (
        TRIFECTA_ORDER,
        parse_boatrace_open_api_odds_payload,
    )

    today = datetime.now(ZoneInfo("Asia/Tokyo")).date().isoformat()
    trifecta = {}
    for first, second, third in TRIFECTA_ORDER:
        trifecta.setdefault(str(first), {}).setdefault(str(second), {})[str(third)] = 3.5
    payload = {
        "programs": {"stadiums": {"15": {"races": {"10": {
            "date": today, "odds": {"trifecta": trifecta}
        }}}}}
    }
    result = parse_boatrace_open_api_odds_payload(
        payload, 15, 10, [1, 2, 3, 4, 5, 6], full_market=True
    )
    assert result is not None
    assert len(result["odds"]) == 120
    assert result["priced_ticket_count"] == 120


def test_parse_boatrace_open_api_rejects_wrong_date_and_missing_odds():
    from app.providers.boatrace_odds import parse_boatrace_open_api_odds_payload

    payload = {"programs": {"stadiums": {"15": {"races": {
        "10": {"date": "2000-01-01", "odds": {"trifecta": {"1": {"2": {"3": 5.0}}}}}
    }}}}}
    assert parse_boatrace_open_api_odds_payload(payload, 15, 10, [1]) is None


def test_parse_published_mirror_odds_for_selected_rideside_tickets():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from app.providers.boatrace_odds import parse_published_odds_payload

    today = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
    payload = {
        "date": today,
        "fetched_at": "2026-12-07T20:45:00+09:00",
        "races": {
            "15-10": {
                "at": "20:44",
                "trifecta": {
                    "1-2-3": 4.2,
                    "1-2-4": 0,
                    "1-3-2": "8.5",
                },
            }
        },
    }
    result = parse_published_odds_payload(payload, 15, 10, [1])
    assert result is not None
    assert result["odds"] == {"1-2-3": 4.2, "1-3-2": 8.5}
    assert result["candidate_count"] == 14
    assert result["priced_ticket_count"] == 2
    assert result["missing_odds_count"] == 12


def test_parse_published_mirror_rejects_wrong_date_and_never_guesses():
    from app.providers.boatrace_odds import parse_published_odds_payload

    payload = {"date": "20000101", "races": {"15-10": {"trifecta": {"1-2-3": 9.9}}}}
    assert parse_published_odds_payload(payload, 15, 10, [1]) is None


def test_parse_lamrongol_v3_trifecta_odds_for_selected_rideside_tickets():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from app.providers.boatrace_odds import parse_lamrongol_odds_payload

    today = datetime.now(ZoneInfo("Asia/Tokyo")).date().isoformat()
    payload = {
        "odds": [{
            "date": today,
            "stadium_number": 15,
            "number": 10,
            "trifecta_odds": {
                "1": {
                    "2": {"3": 4.2, "4": 0},
                    "3": {"2": "8.5"},
                }
            },
        }]
    }
    result = parse_lamrongol_odds_payload(payload, 15, 10, [1])
    assert result is not None
    assert result["odds"] == {"1-2-3": 4.2, "1-3-2": 8.5}
    assert result["candidate_count"] == 14
    assert result["priced_ticket_count"] == 2
    assert result["missing_odds_count"] == 12
    assert "約30分" in result["warning"]


def test_parse_lamrongol_v3_rejects_wrong_race_and_date():
    from app.providers.boatrace_odds import parse_lamrongol_odds_payload

    payload = {"odds": [{
        "date": "2000-01-01",
        "stadium_number": 15,
        "number": 10,
        "trifecta_odds": {"1": {"2": {"3": 5.0}}},
    }]}
    assert parse_lamrongol_odds_payload(payload, 15, 10, [1]) is None


def test_parse_boatracecsv_realtime_trifecta_csv():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from app.providers.boatrace_odds import parse_boatracecsv_odds_csv

    race_code = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d") + "1510"
    csv_text = (
        "レースコード,レース日,レース場,レース回,締切時刻,取得日時,3連単_1-2-3,3連単_1-2-4,3連単_1-3-2\n"
        f"{race_code},2026-12-07,15,10,21:00,2026-12-07T20:55:00+09:00,4.2,0.0,8.5\n"
    )
    result = parse_boatracecsv_odds_csv(csv_text, 15, 10, [1])
    assert result is not None
    assert result["odds"] == {"1-2-3": 4.2, "1-3-2": 8.5}
    assert result["candidate_count"] == 14
    assert result["priced_ticket_count"] == 2
    assert result["missing_odds_count"] == 12
    assert "確定オッズではありません" in result["warning"]


def test_parse_boatracecsv_realtime_trifecta_csv_rejects_other_race():
    from app.providers.boatrace_odds import parse_boatracecsv_odds_csv

    csv_text = (
        "レースコード,取得日時,3連単_1-2-3\n"
        "200001011501,2000-01-01T12:00:00+09:00,5.0\n"
    )
    assert parse_boatracecsv_odds_csv(csv_text, 15, 1, [1]) is None


def test_odds_snapshot_keeps_live_and_closing_markets_independent():
    from app.providers.boatrace_openapi import BoatRaceOpenAPIProvider

    db = sqlite3.connect(":memory:")
    db.execute("""CREATE TABLE race_odds_snapshots (
        race_date TEXT, venue_code TEXT, race_no INTEGER, payload_json TEXT,
        source TEXT, collected_at TEXT,
        PRIMARY KEY (race_date, venue_code, race_no)
    )""")
    db.execute("""CREATE TABLE race_predictions (
        race_date TEXT, venue_code TEXT, race_no INTEGER,
        predicted_tickets_json TEXT, feature_evidence_json TEXT, combined_odds REAL
    )""")
    db.execute(
        "INSERT INTO race_predictions VALUES (?, ?, ?, ?, ?, NULL)",
        ("20261228", "15", 1, json.dumps(["1-2-3"]), "{}"),
    )
    provider = object.__new__(BoatRaceOpenAPIProvider)
    provider._db_available = True
    provider._db_error = None
    provider._retry_database_after_deadlock = lambda: None
    provider._db_connect = lambda: db

    live_old = {
        "odds_phase": "live", "capture_phase": "live",
        "fetched_at": "2026-12-28T10:00:00+09:00",
        "live_fetched_at": "2026-12-28T10:00:00+09:00",
        "odds": {"1-2-3": 3.0}, "live_odds": {"1-2-3": 3.0},
        "source": "BOATERS Safari連携",
    }
    closing = {
        "odds_phase": "closing", "capture_phase": "closing",
        "fetched_at": "2026-12-28T10:05:00+09:00",
        "closing_fetched_at": "2026-12-28T10:05:00+09:00",
        "odds": {"1-2-3": 4.0}, "closing_odds": {"1-2-3": 4.0},
        "source": "BOATERS Safari連携",
    }
    live_new_after_close = {
        "odds_phase": "closing", "capture_phase": "live",
        "fetched_at": "2026-12-28T10:06:00+09:00",
        "live_fetched_at": "2026-12-28T10:06:00+09:00",
        "closing_fetched_at": "2026-12-28T10:05:00+09:00",
        "odds": {"1-2-3": 4.0},
        "live_odds": {"1-2-3": 3.5},
        "closing_odds": {"1-2-3": 4.0},
        "source": "BOATERS Safari連携",
    }

    assert provider.save_odds_snapshot("20261228", 15, 1, live_old)
    assert provider.save_odds_snapshot("20261228", 15, 1, closing)
    assert provider.save_odds_snapshot("20261228", 15, 1, live_new_after_close)

    stored = json.loads(db.execute(
        "SELECT payload_json FROM race_odds_snapshots"
    ).fetchone()[0])
    assert stored["live_odds"] == {"1-2-3": 3.5}
    assert stored["closing_odds"] == {"1-2-3": 4.0}
    assert stored["odds"] == {"1-2-3": 4.0}
    assert stored["odds_phase"] == "closing"
    assert stored["capture_phase"] == "live"
    assert db.execute(
        "SELECT combined_odds FROM race_predictions"
    ).fetchone()[0] == pytest.approx(3.5)


def test_odds_snapshot_rejects_stale_update_without_erasing_newer_values():
    from app.providers.boatrace_openapi import BoatRaceOpenAPIProvider

    db = sqlite3.connect(":memory:")
    db.execute("""CREATE TABLE race_odds_snapshots (
        race_date TEXT, venue_code TEXT, race_no INTEGER, payload_json TEXT,
        source TEXT, collected_at TEXT,
        PRIMARY KEY (race_date, venue_code, race_no)
    )""")
    db.execute("""CREATE TABLE race_predictions (
        race_date TEXT, venue_code TEXT, race_no INTEGER,
        predicted_tickets_json TEXT, feature_evidence_json TEXT, combined_odds REAL
    )""")
    provider = object.__new__(BoatRaceOpenAPIProvider)
    provider._db_available = True
    provider._db_error = None
    provider._retry_database_after_deadlock = lambda: None
    provider._db_connect = lambda: db
    fresh = {
        "odds_phase": "live", "capture_phase": "live",
        "fetched_at": "2026-12-28T10:10:00+09:00",
        "live_fetched_at": "2026-12-28T10:10:00+09:00",
        "odds": {"1-2-3": 5.0}, "live_odds": {"1-2-3": 5.0},
        "source": "official",
    }
    stale = {
        "odds_phase": "live", "capture_phase": "live",
        "fetched_at": "2026-12-28T10:02:00+09:00",
        "live_fetched_at": "2026-12-28T10:02:00+09:00",
        "odds": {"1-2-3": 2.0}, "live_odds": {"1-2-3": 2.0},
        "source": "old mirror",
    }
    assert provider.save_odds_snapshot("20261228", 15, 1, fresh)
    assert provider.save_odds_snapshot("20261228", 15, 1, stale)
    stored = json.loads(db.execute(
        "SELECT payload_json FROM race_odds_snapshots"
    ).fetchone()[0])
    assert stored["live_odds"] == {"1-2-3": 5.0}
    assert stored["source"] == "official"


def test_odds_history_uses_actual_capture_phase_when_effective_market_is_closing():
    from app.providers.boatrace_openapi import BoatRaceOpenAPIProvider

    db = sqlite3.connect(":memory:")
    db.execute("""CREATE TABLE race_odds_snapshot_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT, race_date TEXT, venue_code TEXT,
        race_no INTEGER, captured_at TEXT, odds_phase TEXT, payload_json TEXT, source TEXT
    )""")
    db.execute("""CREATE TABLE race_scenario_predictions (
        race_date TEXT, venue_code TEXT, race_no INTEGER, scenario_key TEXT,
        tickets_json TEXT, combined_odds REAL
    )""")
    provider = object.__new__(BoatRaceOpenAPIProvider)
    provider._db_available = True
    provider._retry_database_after_deadlock = lambda: None
    provider._db_connect = lambda: db
    payload = {
        "odds_phase": "closing",
        "capture_phase": "live",
        "odds": {"1-2-3": 4.0},
        "live_odds": {"1-2-3": 3.5},
        "closing_odds": {"1-2-3": 4.0},
        "live_fetched_at": "2026-12-28T10:06:00+09:00",
        "closing_fetched_at": "2026-12-28T10:05:00+09:00",
        "source": "BOATERS Safari連携",
    }

    assert provider.save_odds_snapshot_history("20261228", 15, 1, payload)
    row = db.execute(
        "SELECT captured_at, odds_phase, payload_json FROM race_odds_snapshot_history"
    ).fetchone()
    saved_payload = json.loads(row[2])
    assert row[0] == "2026-12-28T10:06:00+09:00"
    assert row[1] == "live"
    assert saved_payload["odds"] == {"1-2-3": 3.5}




def test_t5_odds_history_freezes_fund_memo_and_model_context_once():
    from app.providers.boatrace_openapi import BoatRaceOpenAPIProvider

    db = sqlite3.connect(":memory:")
    db.execute("""CREATE TABLE race_odds_snapshot_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT, race_date TEXT, venue_code TEXT,
        race_no INTEGER, captured_at TEXT, odds_phase TEXT, payload_json TEXT, source TEXT
    )""")
    db.execute("""CREATE TABLE race_scenario_predictions (
        race_date TEXT, venue_code TEXT, race_no INTEGER, scenario_key TEXT,
        tickets_json TEXT, combined_odds REAL
    )""")
    db.execute("""CREATE TABLE fund_memos (
        race_date TEXT, venue_code TEXT, race_no INTEGER, tickets_json TEXT,
        combined_odds REAL, total_stake INTEGER, updated_at TEXT
    )""")
    db.execute("""CREATE TABLE model_race_predictions (
        race_date TEXT, venue_code TEXT, race_no INTEGER, model_key TEXT,
        heads_json TEXT, ranking_json TEXT, tickets_json TEXT,
        combined_odds REAL, source_label TEXT, saved_at TEXT
    )""")
    db.execute(
        "INSERT INTO fund_memos VALUES (?,?,?,?,?,?,?)",
        ("20270102", "15", 1, json.dumps([{"ticket": "1-2-3", "amount": 500}]),
         12.5, 500, "2027-01-02T10:00:00+09:00"),
    )
    db.execute(
        "INSERT INTO model_race_predictions VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("20270102", "15", 1, "new_ai_v2", "[1,2]", "[1,2,3]",
         '[{"ticket":"1-2-3"}]', 12.5, "test", "2027-01-02T10:01:00+09:00"),
    )
    db.commit()
    provider = object.__new__(BoatRaceOpenAPIProvider)
    provider._db_available = True
    provider._retry_database_after_deadlock = lambda: None
    provider._db_connect = lambda: db
    odds = {f"{a}-{b}-{c}": 10.0 for a in range(1, 7)
            for b in range(1, 7) if b != a
            for c in range(1, 7) if c not in (a, b)}
    payload = {
        "odds_phase": "live", "capture_target_minutes": 5,
        "fetched_at": "2027-01-02T10:05:00+09:00",
        "odds": odds, "source": "test",
    }

    assert provider.save_odds_snapshot_history("20270102", 15, 1, payload)
    db.execute(
        "UPDATE fund_memos SET tickets_json=?, total_stake=?, updated_at=?",
        (json.dumps([{"ticket": "2-1-3", "amount": 1000}]), 1000,
         "2027-01-02T10:06:00+09:00"),
    )
    db.commit()
    # A repeated capture for the same complete T-5 target must not replace
    # the original odds or the memo/model context frozen at first capture.
    duplicate_payload = dict(payload)
    duplicate_payload["fetched_at"] = "2027-01-02T10:06:30+09:00"
    duplicate_payload["odds"] = dict(odds, **{"1-2-3": 99.0})
    assert provider.save_odds_snapshot_history("20270102", 15, 1, duplicate_payload)
    # A later memo edit must not mutate the already captured checkpoint.
    rows = db.execute(
        "SELECT payload_json FROM race_odds_snapshot_history"
    ).fetchall()
    assert len(rows) == 1
    saved = json.loads(rows[0][0])
    context = saved["checkpoint_context"]
    assert context["fund_memo"]["total_stake"] == 500
    assert context["fund_memo"]["tickets"] == [{"ticket": "1-2-3", "amount": 500}]
    assert context["model_predictions"][0]["model_key"] == "new_ai_v2"
    assert saved["odds"]["1-2-3"] == 10.0


def test_parse_official_mobile_trifecta_odds_when_ids_are_on_nested_elements():
    from app.providers.boatrace_odds import parse_official_mobile_trifecta_odds_html

    html = "".join(
        f'<div id="odds3t{a}{b}{c}"><span>'
        f'{"29.4" if (a,b,c)==(1,2,3) else "74.3" if (a,b,c)==(2,1,3) else "4.2"}'
        f'</span></div>'
        for a in range(1,7) for b in range(1,7) if b != a
        for c in range(1,7) if c not in (a,b)
    )
    parsed = parse_official_mobile_trifecta_odds_html(html)
    assert len(parsed) == 120
    assert parsed["1-2-3"] == 29.4
    assert parsed["2-1-3"] == 74.3



def test_parse_official_mobile_trifecta_odds_from_void_input_value_attributes():
    from app.providers.boatrace_odds import parse_official_mobile_trifecta_odds_html

    html = "".join(
        f'<input id="odds3t{a}{b}{c}" value="'
        f'{"29.4" if (a,b,c)==(1,2,3) else "74.3" if (a,b,c)==(2,1,3) else "4.2"}">'
        for a in range(1,7) for b in range(1,7) if b != a
        for c in range(1,7) if c not in (a,b)
    )
    parsed = parse_official_mobile_trifecta_odds_html(html)
    assert len(parsed) == 120
    assert parsed["1-2-3"] == 29.4
    assert parsed["2-1-3"] == 74.3


def test_full_market_ticket_keys_are_string_keys_matching_official_parser():
    from app.providers.boatrace_odds import _full_market_ticket_keys

    keys = _full_market_ticket_keys()
    assert len(keys) == 120
    assert len(set(keys)) == 120
    assert keys[0] == "1-2-3"
    assert keys[-1] == "6-5-4"
    parsed = parse_trifecta_odds_html(
        "".join(f'<td class="oddsPoint">{i + 1}.5</td>' for i in range(120))
    )
    assert set(keys) == set(parsed)


def test_parse_boatracecsv_full_market_uses_string_ticket_keys():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from app.providers.boatrace_odds import _full_market_ticket_keys, parse_boatracecsv_odds_csv

    race_code = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d") + "1510"
    keys = _full_market_ticket_keys()
    header = "レースコード,取得日時," + ",".join(f"3連単_{key}" for key in keys)
    values = race_code + ",2026-12-28T19:00:00+09:00," + ",".join("5.5" for _ in keys)
    result = parse_boatracecsv_odds_csv(header + "\n" + values + "\n", 15, 10, [1, 2, 3, 4, 5, 6], full_market=True)
    assert result is not None
    assert len(result["odds"]) == 120
    assert result["candidate_count"] == 120
    assert result["priced_ticket_count"] == 120



def test_official_pc_parser_accepts_consistent_withdrawn_boat_cells():
    from app.providers.boatrace_odds import TRIFECTA_ORDER
    html = "<table>" + "".join(
        f'<td class="oddsPoint">{ "欠場" if 1 in combo else "12.3" }</td>'
        for combo in TRIFECTA_ORDER
    ) + "</table>"
    parsed = parse_trifecta_odds_html(html)
    assert len(parsed) == 60
    assert all("1" not in key.split("-") for key in parsed)


def test_official_mobile_parser_accepts_consistent_withdrawn_boat_cells():
    from app.providers.boatrace_odds import TRIFECTA_ORDER, parse_official_mobile_trifecta_odds_html
    html = "<table>" + "".join(
        f'<td class="oddsPoint">{ "欠場" if 1 in combo else "12.3" }</td>'
        for combo in TRIFECTA_ORDER
    ) + "</table>"
    parsed = parse_official_mobile_trifecta_odds_html(html)
    assert len(parsed) == 60
    assert all("1" not in key.split("-") for key in parsed)


def test_official_mobile_withdrawn_boat_keeps_only_available_tickets_in_full_market():
    from app.providers.boatrace_odds import (
        TRIFECTA_ORDER,
        parse_official_mobile_trifecta_odds_with_scratches,
    )
    html = "<table>" + "".join(
        f'<td class="oddsPoint">{"欠場" if 1 in combo else "12.3"}</td>'
        for combo in TRIFECTA_ORDER
    ) + "</table>"
    odds, scratched = parse_official_mobile_trifecta_odds_with_scratches(html)
    candidates = ["-".join(map(str, combo)) for combo in TRIFECTA_ORDER]
    selected = {ticket: odds[ticket] for ticket in candidates if ticket in odds}
    assert scratched == [1]
    assert len(selected) == 60
    assert all("1" not in ticket.split("-") for ticket in selected)


def test_record_odds_update_syncs_watchlist_success_and_failure_status():
    from app.providers.boatrace_openapi import BoatRaceOpenAPIProvider

    db = sqlite3.connect(":memory:")
    db.execute("""CREATE TABLE odds_update_status (
        race_date TEXT, venue_code TEXT, race_no INTEGER, last_attempt TEXT,
        last_success TEXT, source TEXT, error TEXT, odds_count INTEGER,
        PRIMARY KEY (race_date, venue_code, race_no)
    )""")
    db.execute("""CREATE TABLE odds_capture_attempts (
        id INTEGER PRIMARY KEY AUTOINCREMENT, race_date TEXT, venue_code TEXT,
        race_no INTEGER, attempted_at TEXT, succeeded BOOLEAN, source TEXT,
        error TEXT, odds_count INTEGER
    )""")
    db.execute("""CREATE TABLE odds_background_watchlist (
        race_date TEXT, venue_code TEXT, race_no INTEGER, last_success TEXT,
        last_error TEXT, PRIMARY KEY (race_date, venue_code, race_no)
    )""")
    db.execute(
        "INSERT INTO odds_background_watchlist VALUES (?, ?, ?, ?, ?)",
        ("20261231", "16", 12, None, None),
    )
    provider = object.__new__(BoatRaceOpenAPIProvider)
    provider._db_available = True
    provider._db_connect = lambda: db
    provider._retry_database_after_deadlock = lambda: None

    success_at = "2026-12-31T16:21:38+09:00"
    assert provider.record_odds_update(
        "20261231", 16, 12, source="official", success=True,
        odds_count=120, observed_at=success_at,
    )
    row = db.execute(
        "SELECT last_success, last_error FROM odds_background_watchlist "
        "WHERE race_date=? AND venue_code=? AND race_no=?",
        ("20261231", "16", 12),
    ).fetchone()
    assert row == (success_at, None)

    assert provider.record_odds_update(
        "20261231", 16, 12, source="official", success=False,
        error="ReadTimeout",
        observed_at="2026-12-31T16:22:38+09:00",
    )
    row = db.execute(
        "SELECT last_success, last_error FROM odds_background_watchlist "
        "WHERE race_date=? AND venue_code=? AND race_no=?",
        ("20261231", "16", 12),
    ).fetchone()
    assert row == (success_at, "ReadTimeout")

    # A delayed older success must not move the watchlist timestamp backwards.
    newer_success_at = "2026-12-31T16:24:38+09:00"
    assert provider.record_odds_update(
        "20261231", 16, 12, source="official", success=True,
        odds_count=120, observed_at=newer_success_at,
    )
    assert provider.record_odds_update(
        "20261231", 16, 12, source="official", success=True,
        odds_count=120, observed_at="2026-12-31T16:23:38+09:00",
    )
    row = db.execute(
        "SELECT last_success, last_error FROM odds_background_watchlist "
        "WHERE race_date=? AND venue_code=? AND race_no=?",
        ("20261231", "16", 12),
    ).fetchone()
    assert row == (newer_success_at, None)


def test_official_odds_watch_closes_after_complete_closing_market():
    from app.main import _official_odds_watch_close_reason

    assert _official_odds_watch_close_reason({"1-2-3": 4.2}, 1) == "complete_closing_snapshot"


def test_official_odds_watch_does_not_treat_incomplete_market_as_closing():
    from app.main import _official_odds_watch_close_reason

    assert _official_odds_watch_close_reason({"1-2-3": 4.2}, 2) is None
    assert _official_odds_watch_close_reason({}, 0) is None


def test_official_odds_watch_does_not_close_at_schedule_deadline_without_closing_market():
    from app.main import _official_odds_watch_close_reason

    assert _official_odds_watch_close_reason({}, 120) is None
    assert _official_odds_watch_close_reason({"1-2-3": 4.2}, 120) is None


def test_official_odds_watch_closes_only_after_complete_closing_market():
    from app.main import _official_odds_watch_close_reason

    assert _official_odds_watch_close_reason({"1-2-3": 4.2}, 1) == "complete_closing_snapshot"


def test_t5_checkpoint_history_survives_missing_optional_context_tables():
    from app.providers.boatrace_openapi import BoatRaceOpenAPIProvider

    db = sqlite3.connect(":memory:")
    db.execute("""CREATE TABLE race_odds_snapshot_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT, race_date TEXT, venue_code TEXT,
        race_no INTEGER, captured_at TEXT, odds_phase TEXT, payload_json TEXT, source TEXT
    )""")
    db.execute("""CREATE TABLE race_scenario_predictions (
        race_date TEXT, venue_code TEXT, race_no INTEGER, scenario_key TEXT,
        tickets_json TEXT, combined_odds REAL
    )""")
    provider = object.__new__(BoatRaceOpenAPIProvider)
    provider._db_available = True
    provider._retry_database_after_deadlock = lambda: None
    provider._db_connect = lambda: db
    odds = {f"{a}-{b}-{c}": 10.0 for a in range(1, 7)
            for b in range(1, 7) if b != a
            for c in range(1, 7) if c not in (a, b)}
    payload = {
        "odds_phase": "live", "capture_target_minutes": 5,
        "fetched_at": "2027-01-02T10:05:00+09:00",
        "odds": odds, "source": "test",
    }

    assert provider.save_odds_snapshot_history("20270102", 15, 1, payload)
    saved = json.loads(db.execute(
        "SELECT payload_json FROM race_odds_snapshot_history"
    ).fetchone()[0])
    assert saved["checkpoint_context"]["fund_memo"] is None
    assert saved["checkpoint_context"]["model_predictions"] == []


def test_t5_checkpoint_history_survives_malformed_optional_json():
    from app.providers.boatrace_openapi import BoatRaceOpenAPIProvider

    db = sqlite3.connect(":memory:")
    db.execute("""CREATE TABLE race_odds_snapshot_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT, race_date TEXT, venue_code TEXT,
        race_no INTEGER, captured_at TEXT, odds_phase TEXT, payload_json TEXT, source TEXT
    )""")
    db.execute("""CREATE TABLE race_scenario_predictions (
        race_date TEXT, venue_code TEXT, race_no INTEGER, scenario_key TEXT,
        tickets_json TEXT, combined_odds REAL
    )""")
    db.execute("""CREATE TABLE fund_memos (
        race_date TEXT, venue_code TEXT, race_no INTEGER, tickets_json TEXT,
        combined_odds REAL, total_stake INTEGER, updated_at TEXT
    )""")
    db.execute("""CREATE TABLE model_race_predictions (
        race_date TEXT, venue_code TEXT, race_no INTEGER, model_key TEXT,
        heads_json TEXT, ranking_json TEXT, tickets_json TEXT,
        combined_odds REAL, source_label TEXT, saved_at TEXT
    )""")
    db.execute(
        "INSERT INTO fund_memos VALUES (?,?,?,?,?,?,?)",
        ("20270102", "15", 1, "{bad-json", 12.5, 500, "2027-01-02T10:00:00+09:00"),
    )
    db.execute(
        "INSERT INTO model_race_predictions VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("20270102", "15", 1, "new_ai_v2", "{bad", "null", "[oops",
         12.5, "test", "2027-01-02T10:01:00+09:00"),
    )
    db.commit()
    provider = object.__new__(BoatRaceOpenAPIProvider)
    provider._db_available = True
    provider._retry_database_after_deadlock = lambda: None
    provider._db_connect = lambda: db
    odds = {f"{a}-{b}-{c}": 10.0 for a in range(1, 7)
            for b in range(1, 7) if b != a
            for c in range(1, 7) if c not in (a, b)}
    payload = {
        "odds_phase": "live", "capture_target_minutes": 5,
        "fetched_at": "2027-01-02T10:05:00+09:00",
        "odds": odds, "source": "test",
    }

    assert provider.save_odds_snapshot_history("20270102", 15, 1, payload)
    saved = json.loads(db.execute(
        "SELECT payload_json FROM race_odds_snapshot_history"
    ).fetchone()[0])
    context = saved["checkpoint_context"]
    assert context["fund_memo"]["tickets"] == []
    assert context["model_predictions"][0]["heads"] == []
    assert context["model_predictions"][0]["ranking"] == []
    assert context["model_predictions"][0]["tickets"] == []
