from __future__ import annotations

"""Data validation helpers for the independent boat-racing AI backtest.

This module deliberately contains no RIDE SIDE ticket generation and does not
write to production prediction, ticket, or bankroll tables.
"""
from datetime import datetime
from typing import Any


def _json_object(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        import json
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def parse_trifecta_odds(payload: Any) -> dict[str, float]:
    """Return valid 3-digit trifecta odds as decimal gross-return multiples."""
    data = _json_object(payload)
    raw = data.get("odds")
    if not isinstance(raw, dict):
        return {}
    result: dict[str, float] = {}
    for ticket, value in raw.items():
        parts = str(ticket).split("-")
        if len(parts) != 3 or any(p not in {"1", "2", "3", "4", "5", "6"} for p in parts):
            continue
        if len(set(parts)) != 3:
            continue
        try:
            odds = float(value)
        except (TypeError, ValueError):
            continue
        if odds > 1:
            result["-".join(parts)] = odds
    return result


def parse_official_trifecta_payouts(result_payload: Any) -> list[tuple[str, int]]:
    """Return every valid official trifecta payout (supports dead-heat entries)."""
    data = _json_object(result_payload)
    payouts = data.get("payouts")
    if not isinstance(payouts, dict):
        return []
    entries = payouts.get("trifecta")
    if not isinstance(entries, list):
        return []
    result: list[tuple[str, int]] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        combo = str(entry.get("combination") or "").strip()
        parts = combo.split("-")
        if len(parts) != 3 or any(p not in {"1", "2", "3", "4", "5", "6"} for p in parts) or len(set(parts)) != 3:
            continue
        try:
            amount = int(entry.get("amount"))
        except (TypeError, ValueError):
            continue
        if amount < 0 or combo in seen:
            continue
        seen.add(combo)
        result.append((combo, amount))
    return result


def parse_official_trifecta_payout(result_payload: Any) -> tuple[str | None, int | None]:
    """Backward-compatible first valid official trifecta payout."""
    entries = parse_official_trifecta_payouts(result_payload)
    return entries[0] if entries else (None, None)


def is_valid_pre_deadline_sample(
    prediction_saved_at: str | None,
    odds_captured_at: str | None,
    seconds_before_deadline: Any,
    *,
    max_seconds_before_deadline: int = 900,
) -> bool:
    """Require prediction saved before snapshot and snapshot before deadline."""
    try:
        seconds = float(seconds_before_deadline)
        if not 0 < seconds <= max_seconds_before_deadline:
            return False
        if not prediction_saved_at or not odds_captured_at:
            return False
        prediction_time = datetime.fromisoformat(prediction_saved_at)
        odds_time = datetime.fromisoformat(odds_captured_at)
        if prediction_time.tzinfo is None or odds_time.tzinfo is None:
            return False
        return prediction_time <= odds_time
    except (TypeError, ValueError, OverflowError):
        return False


def settle_flat_stakes(
    tickets: dict[str, int],
    winning_combination: str,
    payout_per_100_yen: int,
) -> dict:
    """Settle a ticket map using official payout per 100 yen; no odds estimate."""
    normalized: dict[str, int] = {}
    for ticket, stake in tickets.items():
        try:
            amount = int(stake)
        except (TypeError, ValueError):
            continue
        if amount > 0 and amount % 100 == 0:
            normalized[str(ticket)] = amount
    invested = sum(normalized.values())
    winning_stake = normalized.get(winning_combination, 0)
    returned = (winning_stake // 100) * int(payout_per_100_yen) if winning_stake else 0
    return {
        "invested_yen": invested,
        "returned_yen": returned,
        "profit_yen": returned - invested,
        "hit": winning_stake > 0,
        "roi_percent": (returned / invested * 100) if invested else None,
    }
