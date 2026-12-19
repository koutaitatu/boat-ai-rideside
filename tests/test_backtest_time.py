from app.backtest_time import is_pre_deadline_capture


def test_seconds_before_deadline_accepts_zero_and_positive():
    assert is_pre_deadline_capture("2026-12-18T15:00:00+09:00", {"seconds_before_deadline": 0})
    assert is_pre_deadline_capture("2026-12-18T15:00:00+09:00", {"seconds_before_deadline": "60"})


def test_seconds_before_deadline_rejects_negative_even_if_timestamp_looks_early():
    assert not is_pre_deadline_capture(
        "2026-12-18T14:59:00+09:00",
        {"seconds_before_deadline": -1, "scheduled_deadline": "2026-12-18T15:00:00+09:00"},
    )


def test_falls_back_to_explicit_deadline_timestamp():
    assert is_pre_deadline_capture(
        "2026-12-18T14:59:00+09:00",
        {"scheduled_deadline": "2026-12-18T15:00:00+09:00"},
    )
    assert not is_pre_deadline_capture(
        "2026-12-18T15:01:00+09:00",
        {"scheduled_deadline": "2026-12-18T15:00:00+09:00"},
    )


def test_missing_or_ambiguous_deadline_fails_closed():
    assert not is_pre_deadline_capture("2026-12-18T14:59:00+09:00", {})
    assert not is_pre_deadline_capture("not-a-time", {"scheduled_deadline": "2026-12-18T15:00:00+09:00"})
    assert not is_pre_deadline_capture("2026-12-18T14:59:00", {"scheduled_deadline": "2026-12-18T15:00:00+09:00"})
    assert not is_pre_deadline_capture("2026-12-18T14:59:00", {"scheduled_deadline": "2026-12-18T15:00:00"})
