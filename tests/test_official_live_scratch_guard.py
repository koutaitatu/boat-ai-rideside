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


def _prepare_generation_route(monkeypatch, live_result):
    from app.main import provider

    monkeypatch.setattr(provider, "_db_available", True)
    monkeypatch.setattr(provider, "_db_connect", lambda: _EmptyArchiveDB())
    monkeypatch.setattr(main, "_official_scratched_boats", lambda *args: None)

    async def fake_live_check(*args):
        return live_result

    monkeypatch.setattr(main, "_fetch_live_official_scratched_boats", fake_live_check)


def test_generation_route_returns_409_when_official_scratch_exists(monkeypatch):
    import pytest
    from fastapi import HTTPException

    _prepare_generation_route(monkeypatch, [2])

    with pytest.raises(HTTPException) as caught:
        asyncio.run(main.generate_new_ai_model_race_prediction(_today(), "4", 5))

    assert caught.value.status_code == 409
    assert "欠場艇: [2]" in caught.value.detail


def test_generation_route_returns_503_when_official_scratch_status_is_unknown(monkeypatch):
    import pytest
    from fastapi import HTTPException

    _prepare_generation_route(monkeypatch, None)

    with pytest.raises(HTTPException) as caught:
        asyncio.run(main.generate_new_ai_model_race_prediction(_today(), "4", 5))

    assert caught.value.status_code == 503
    assert "公式欠場情報を確認できない" in caught.value.detail


def test_generation_route_continues_when_official_scratch_status_is_clear(monkeypatch):
    from app.main import provider

    class _EmptyEvidenceDB:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, *args, **kwargs):
            class _Rows:
                @staticmethod
                def fetchall():
                    return []

                @staticmethod
                def fetchone():
                    return None
            return _Rows()

    monkeypatch.setattr(provider, "_db_available", True)
    monkeypatch.setattr(provider, "_db_connect", lambda: _EmptyEvidenceDB())
    monkeypatch.setattr(main, "_official_scratched_boats", lambda *args: None)

    calls = []

    async def fake_live_check(*args):
        calls.append(args)
        return []

    monkeypatch.setattr(main, "_fetch_live_official_scratched_boats", fake_live_check)

    # A historical race avoids unrelated live preview/ST dependencies. With no
    # saved feature evidence, the route should reach its normal safe skip result.
    result = asyncio.run(
        main.generate_new_ai_model_race_prediction("20000101", "4", 5)
    )

    assert calls == [("20000101", 4, 5)]
    assert result["skipped"] is True
    assert result["reason"] == "historical_features_incomplete"

