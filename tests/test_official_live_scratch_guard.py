import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import app.main as main


def _today():
    return datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")


def test_live_official_scratch_check_returns_withdrawn_boats(monkeypatch):
    calls = []

    async def fake_fetch(*args, **kwargs):
        calls.append((args, kwargs))
        return {
            "source": "BOAT RACE公式サイト PC版（3連単）",
            "scratched_boats": [2],
        }

    monkeypatch.setattr(main, "fetch_candidate_trifecta_odds", fake_fetch)
    result = asyncio.run(main._fetch_live_official_scratched_boats(_today(), 4, 5))

    assert result == [2]
    assert calls
    assert calls[0][1]["allow_official"] is True
    assert calls[0][1]["allow_boaters"] is False
    assert calls[0][1]["full_market"] is True


def test_live_official_scratch_check_returns_empty_only_for_verified_clear_market(monkeypatch):
    async def fake_fetch(*args, **kwargs):
        return {
            "source": "BOAT RACE公式サイト スマホ版（3連単）",
            "scratched_boats": [],
        }

    monkeypatch.setattr(main, "fetch_candidate_trifecta_odds", fake_fetch)
    result = asyncio.run(main._fetch_live_official_scratched_boats(_today(), 4, 5))

    assert result == []


def test_live_official_scratch_check_fails_closed_on_fetch_error(monkeypatch):
    async def fake_fetch(*args, **kwargs):
        raise RuntimeError("simulated official source failure")

    monkeypatch.setattr(main, "fetch_candidate_trifecta_odds", fake_fetch)
    result = asyncio.run(main._fetch_live_official_scratched_boats(_today(), 4, 5))

    assert result is None


def test_live_official_scratch_check_rejects_non_official_or_malformed_result(monkeypatch):
    async def fake_fetch(*args, **kwargs):
        return {
            "source": "public mirror",
            "scratched_boats": [],
        }

    monkeypatch.setattr(main, "fetch_candidate_trifecta_odds", fake_fetch)
    assert asyncio.run(main._fetch_live_official_scratched_boats(_today(), 4, 5)) is None

    async def malformed_fetch(*args, **kwargs):
        return {
            "source": "BOAT RACE公式サイト PC版（3連単）",
            "scratched_boats": "unknown",
        }

    monkeypatch.setattr(main, "fetch_candidate_trifecta_odds", malformed_fetch)
    assert asyncio.run(main._fetch_live_official_scratched_boats(_today(), 4, 5)) is None


def test_live_official_scratch_check_does_not_fetch_historical_races(monkeypatch):
    async def unexpected_fetch(*args, **kwargs):
        raise AssertionError("historical races must not use live official odds")

    monkeypatch.setattr(main, "fetch_candidate_trifecta_odds", unexpected_fetch)
    assert asyncio.run(main._fetch_live_official_scratched_boats("20000101", 4, 5)) is None
