import pytest

from app.providers.boatrace_odds import (
    TRIFECTA_ORDER,
    parse_trifecta_odds_html,
)
from app.providers.base import ProviderNotConfigured


def test_official_trifecta_order_has_120_unique_combinations():
    assert len(TRIFECTA_ORDER) == 120
    assert len(set(TRIFECTA_ORDER)) == 120
    assert TRIFECTA_ORDER[0] == (1, 2, 3)


def test_parse_all_120_official_odds_cells():
    cells = "".join(
        f'<td class="oddsPoint">{i + 1}.5</td>'
        for i in range(120)
    )
    parsed = parse_trifecta_odds_html(cells)
    assert parsed["1-2-3"] == 1.5
    assert len(parsed) == 120


def test_parse_skips_unavailable_cells_without_guessing():
    values = ["-"] + ["2.4"] * 119
    html = "".join(f'<td class="oddsPoint">{value}</td>' for value in values)
    parsed = parse_trifecta_odds_html(html)
    assert "1-2-3" not in parsed
    assert len(parsed) == 119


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
