from __future__ import annotations

"""Independent boat-racing probability model primitives.

Uses six-boat pre-race ranking scores as a baseline feature only. It does not
generate RIDE SIDE tickets and does not connect to live betting or bankrolls.
"""
from itertools import permutations
from math import exp, log
from typing import Any, Iterable


def _as_list(value: Any) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        import json
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def ranking_scores(ranking: Any) -> dict[int, float]:
    """Extract boat->score from saved pre-race ranking JSON."""
    rows = _as_list(ranking)
    scores: dict[int, float] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            boat = int(row.get("boat"))
            score = float(row.get("score"))
        except (TypeError, ValueError):
            continue
        if 1 <= boat <= 6:
            scores[boat] = score
    return scores if len(scores) == 6 else {}


def _weights(scores: dict[int, float], temperature: float) -> dict[int, float]:
    if temperature <= 0:
        raise ValueError("temperature must be positive")
    scaled = {boat: score / temperature for boat, score in scores.items()}
    peak = max(scaled.values())
    raw = {boat: exp(value - peak) for boat, value in scaled.items()}
    total = sum(raw.values())
    return {boat: value / total for boat, value in raw.items()}


def trifecta_probabilities(scores: dict[int, float], temperature: float) -> dict[str, float]:
    """Plackett-Luce probabilities for all 120 ordered top-three outcomes."""
    if set(scores) != {1, 2, 3, 4, 5, 6}:
        return {}
    base = _weights(scores, temperature)
    result: dict[str, float] = {}
    for first, second, third in permutations(range(1, 7), 3):
        p1 = base[first]
        remaining = sum(base[b] for b in range(1, 7) if b != first)
        p2 = base[second] / remaining
        remaining2 = remaining - base[second]
        p3 = base[third] / remaining2
        result[f"{first}-{second}-{third}"] = p1 * p2 * p3
    return result


def observed_order_log_likelihood(scores: dict[int, float], order: Iterable[int], temperature: float) -> float:
    order = list(order)
    if len(order) != 6 or set(order) != {1, 2, 3, 4, 5, 6}:
        raise ValueError("order must contain each boat exactly once")
    weights = _weights(scores, temperature)
    remaining = set(order)
    likelihood = 0.0
    for boat in order:
        denominator = sum(weights[b] for b in remaining)
        likelihood += log(weights[boat] / denominator)
        remaining.remove(boat)
    return likelihood


def fit_temperature(samples: Iterable[dict], candidates: Iterable[float] | None = None) -> dict:
    """Fit temperature on training races only by full finishing-order likelihood."""
    grid = list(candidates or [0.02, 0.03, 0.05, 0.075, 0.1, 0.15, 0.2, 0.3, 0.5, 0.75, 1.0, 1.5, 2.0])
    valid = []
    for sample in samples:
        scores = sample.get("scores") or {}
        order = sample.get("order") or []
        if set(scores) == {1, 2, 3, 4, 5, 6} and len(order) == 6 and set(order) == {1, 2, 3, 4, 5, 6}:
            valid.append((scores, order))
    if not valid:
        return {"temperature": None, "training_races": 0, "log_likelihood": None}
    best = max(
        ((sum(observed_order_log_likelihood(s, o, t) for s, o in valid), t) for t in grid),
        key=lambda item: item[0],
    )
    return {"temperature": best[1], "training_races": len(valid), "log_likelihood": best[0]}


def select_positive_edge(probabilities: dict[str, float], odds: dict[str, float], min_edge: float = 0.03) -> list[dict]:
    """Rank all priced trifectas by probability*odds-1; never forces a bet."""
    rows = []
    for ticket, probability in probabilities.items():
        price = odds.get(ticket)
        if price is None:
            continue
        edge = probability * price - 1.0
        if edge >= min_edge:
            rows.append({"ticket": ticket, "probability": probability, "odds": price, "edge": edge})
    return sorted(rows, key=lambda row: row["edge"], reverse=True)
