from __future__ import annotations

"""Isolated expected-value optimizer; no RIDE SIDE rules and not wired live."""
from typing import Iterable


def optimize_expected_value(candidates: Iterable[dict], budget_yen: int, *, min_edge: float = 0.03, kelly_fraction: float = 0.25, max_ticket_share: float = 0.20, max_total_stake_share: float = 1.0) -> dict:
    """Allocate capped fractional Kelly only to positive-edge candidates.

    Inputs require ticket, calibrated probability (0..1), and decimal odds.
    Probability calibration is external; this function does not predict it.
    """
    if not isinstance(budget_yen, int) or budget_yen < 0 or budget_yen % 100:
        raise ValueError("budget_yen must be a non-negative multiple of 100")
    if not 0 <= min_edge < 1 or not 0 < kelly_fraction <= 1:
        raise ValueError("invalid edge or Kelly parameter")
    if not 0 < max_ticket_share <= 1 or not 0 < max_total_stake_share <= 1:
        raise ValueError("stake caps must be in (0, 1]")
    eligible, rejected, seen = [], [], set()
    for item in candidates:
        ticket = str(item.get("ticket") or "").strip()
        try:
            p, odds = float(item.get("probability")), float(item.get("odds"))
        except (TypeError, ValueError):
            rejected.append({"ticket": ticket, "reason": "invalid_probability_or_odds"})
            continue
        if not ticket or ticket in seen:
            rejected.append({"ticket": ticket, "reason": "empty_or_duplicate_ticket"})
            continue
        seen.add(ticket)
        if not 0 < p < 1 or odds <= 1:
            rejected.append({"ticket": ticket, "reason": "out_of_range"})
            continue
        edge = p * odds - 1.0
        if edge < min_edge:
            rejected.append({"ticket": ticket, "reason": "edge_below_threshold", "edge": round(edge, 6)})
            continue
        kelly = max(0.0, (odds * p - 1.0) / (odds - 1.0))
        eligible.append({"ticket": ticket, "probability": p, "odds": odds, "edge": edge, "kelly": kelly})
    total_raw = sum(x["kelly"] * kelly_fraction for x in eligible)
    allocations = []
    for x in eligible:
        raw_share = x["kelly"] * kelly_fraction
        normalized = raw_share / total_raw * max_total_stake_share if total_raw else 0
        share = min(raw_share, normalized, max_ticket_share)
        stake = int((budget_yen * share // 100) * 100)
        if stake >= 100:
            allocations.append({"ticket": x["ticket"], "stake_yen": stake, "probability": round(x["probability"], 6), "odds": x["odds"], "expected_edge": round(x["edge"], 6), "kelly_fraction": round(x["kelly"], 6)})
    used = sum(x["stake_yen"] for x in allocations)
    return {"status": "research_only", "budget_yen": budget_yen, "allocated_yen": used, "unallocated_yen": budget_yen-used, "allocations": allocations, "rejected": rejected, "assumptions": ["probabilities require out-of-sample calibration", "odds are decimal gross-return multiples", "positive estimated edge does not guarantee profit", "no RIDE SIDE ticket-generation rule is used"]}
