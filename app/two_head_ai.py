from __future__ import annotations

"""Independent two-head AI ticket candidate builder (not RIDE SIDE)."""
from typing import Iterable


def build_two_head_ai_candidates(boat_scores: Iterable[dict], *, head_count: int = 2, second_count: int = 3, third_count: int = 3) -> dict:
    """Build 1-2-3 ticket candidates from independent role scores.

    Each boat row must contain boat, head_score, second_score and third_score.
    Scores are rankings, not calibrated probabilities. Joint ticket probabilities
    must be calibrated separately before expected-value allocation is enabled.
    """
    if head_count != 2:
        raise ValueError("the experimental model requires exactly two head candidates")
    if second_count < 1 or third_count < 1:
        raise ValueError("second_count and third_count must be positive")
    rows = list(boat_scores)
    by_boat = {}
    for row in rows:
        try:
            boat = int(row["boat"])
            values = {key: float(row[key]) for key in ("head_score", "second_score", "third_score")}
        except (KeyError, TypeError, ValueError):
            continue
        if boat not in range(1, 7):
            continue
        by_boat[boat] = {"boat": boat, **values}
    if set(by_boat) != set(range(1, 7)):
        raise ValueError("exactly six valid boat score rows are required")
    ordered = lambda key: sorted(by_boat.values(), key=lambda x: (-x[key], x["boat"]))
    heads = [x["boat"] for x in ordered("head_score")[:2]]
    tickets = []
    for head in heads:
        second = [x["boat"] for x in ordered("second_score") if x["boat"] != head][:second_count]
        third = [x["boat"] for x in ordered("third_score") if x["boat"] != head][:third_count]
        for second_boat in second:
            for third_boat in third:
                if second_boat == third_boat:
                    continue
                tickets.append({
                    "ticket": f"{head}-{second_boat}-{third_boat}",
                    "head": head,
                    "second": second_boat,
                    "third": third_boat,
                    "head_score": by_boat[head]["head_score"],
                    "second_score": by_boat[second_boat]["second_score"],
                    "third_score": by_boat[third_boat]["third_score"],
                    "probability_status": "uncalibrated_rank_scores_only",
                })
    unique = {x["ticket"]: x for x in tickets}
    return {
        "status": "research_only",
        "method": "two_head_independent_second_third_ai",
        "heads": heads,
        "head_count": len(heads),
        "second_count_per_head": second_count,
        "third_count_per_head": third_count,
        "tickets": list(unique.values()),
        "ticket_count": len(unique),
        "note": "RIDE SIDE rules are not used. Second and third place are ranked independently. These scores are not probabilities; calibrate joint trifecta probabilities before expected-value allocation.",
    }
