"""Time validation helpers for historical odds backtests."""
from datetime import datetime
import math


def _parse_datetime(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed


def is_pre_deadline_capture(captured_at, payload):
    """Return True only when metadata proves capture happened by race deadline.

    Prefer the capture-time seconds_before_deadline value. If it is absent or
    malformed, require both captured_at and scheduled_deadline timestamps.
    Missing/ambiguous timestamps fail closed.
    """
    if not isinstance(payload, dict):
        return False

    seconds = payload.get("seconds_before_deadline")
    if seconds is not None:
        try:
            seconds = float(seconds)
            if math.isfinite(seconds):
                return seconds >= 0
        except (TypeError, ValueError):
            pass

    captured = _parse_datetime(captured_at)
    deadline = _parse_datetime(payload.get("scheduled_deadline"))
    if captured is None or deadline is None:
        return False
    # Naive timestamps have no reliable timezone context; do not infer one.
    if captured.utcoffset() is None or deadline.utcoffset() is None:
        return False
    try:
        return captured <= deadline
    except TypeError:
        # Do not compare naive and timezone-aware timestamps by guessing a zone.
        return False
