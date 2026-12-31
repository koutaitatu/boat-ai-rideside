import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import app.main as main
from app.providers.boatrace_odds import (
    TRIFECTA_ORDER,
    ProviderNotConfigured,
    parse_official_mobile_trifecta_odds_with_scratches,
    parse_trifecta_odds_with_scratches,
)


def _official_cells_html(scratch_boats, *, mobile=False, inconsistent=False):
    cells = []
    for combo in TRIFECTA_ORDER:
        withdrawn = bool(set(combo) & set(scratch_boats))
        value = "欠場" if withdrawn else "12.3"
        if inconsistent and not cells:
            value = "12.3"
        if mobile:
            a, b, c = combo
            cells.append(f'<input id="odds3t{a}{b}{c}" value="{value}">')
        else:
            cells.append(f'<td class="oddsPoint">{value}</td>')
    return "".join(cells) if mobile else "<table>" + "".join(cells) + "</table>"


@pytest.mark.parametrize(
    ("parser", "mobile"),
    [
        (parse_trifecta_odds_with_scratches, False),
        (parse_official_mobile_trifecta_odds_with_scratches, True),
    ],
)
def test_official_parser_recognizes_two_withdrawn_boats(parser, mobile):
    odds, scratched = parser(_official_cells_html([1, 2], mobile=mobile))
    assert scratched == [1, 2]
    assert len(odds) == 24
    assert all(not ({"1", "2"} & set(ticket.split("-"))) for ticket in odds)


@pytest.mark.parametrize(
    ("parser", "mobile"),
    [
        (parse_trifecta_odds_with_scratches, False),
        (parse_official_mobile_trifecta_odds_with_scratches, True),
    ],
)
def test_official_parser_rejects_inconsistent_withdrawal_pattern(parser, mobile):
    with pytest.raises(ProviderNotConfigured):
        parser(_official_cells_html([1], mobile=mobile, inconsistent=True))


class _EmptyArchiveDB:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, *args, **kwargs):
        class _Rows:
            @staticmethod
            def fetchall():
                return []

        return _Rows()


def test_no_scratch_guard_reaches_race_bundle_without_saving(monkeypatch):
    calls = []
    save_calls = []

    class StopAfterGuard(Exception):
        pass

    async def live_check(*args):
        return []

    async def stop_at_bundle(*args, **kwargs):
        calls.append((args, kwargs))
        raise StopAfterGuard("test stopped at race bundle boundary")

    monkeypatch.setattr(main.provider, "_db_available", True)
    monkeypatch.setattr(main.provider, "_db_connect", lambda: _EmptyArchiveDB())
    monkeypatch.setattr(main, "_official_scratched_boats", lambda *args: None)
    monkeypatch.setattr(main, "_fetch_live_official_scratched_boats", live_check)
    monkeypatch.setattr(main.provider, "get_race_bundle", stop_at_bundle)
    monkeypatch.setattr(
        main, "_record_model_prediction_save_status",
        lambda *args, **kwargs: save_calls.append((args, kwargs)),
    )
    monkeypatch.setattr(
        main.provider, "save_model_race_prediction",
        lambda *args, **kwargs: pytest.fail("guard test must not save predictions"),
    )

    today = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
    with pytest.raises(main.HTTPException) as caught:
        asyncio.run(main.generate_new_ai_model_race_prediction(today, "4", 5))

    assert caught.value.status_code == 500
    assert len(calls) == 1
    assert calls[0][1]["force_refresh"] is True
    assert save_calls  # failure status only; no prediction archive save was attempted
