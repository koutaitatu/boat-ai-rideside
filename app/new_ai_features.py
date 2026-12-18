from __future__ import annotations

"""Trainable feature-based Plackett-Luce model for KRESTIVA's independent AI.

Features are taken only from the saved pre-race feature_evidence_json snapshot.
The model is intentionally research-only and is not wired into live predictions.
"""
import json
import math
from typing import Any, Iterable

FEATURE_DIRECTIONS = {
    "racer_win_rate": 1, "local_win_rate": 1, "motor_top2_rate": 1,
    "boat_top2_rate": 1, "national_top2_rate": 1, "national_top3_rate": 1,
    "local_top2_rate": 1, "local_top3_rate": 1, "motor_top3_rate": 1,
    "boat_top3_rate": 1, "course_win_rate": 1, "exhibition_time": -1,
    "start_timing": -1, "course_number": -1, "entry_course_top3_rate": 1,
    "entry_course_average_st": -1, "entry_course_start_order": -1,
}
FEATURE_NAMES = tuple(FEATURE_DIRECTIONS)


def _object(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def _percentile(values: list[float | None], direction: int) -> list[float]:
    present = [(i, v * direction) for i, v in enumerate(values) if v is not None]
    result = [0.0] * len(values)
    if len(present) < 2:
        return result
    ordered = sorted(present, key=lambda item: item[1])
    n = len(ordered)
    start = 0
    while start < n:
        end = start + 1
        while end < n and ordered[end][1] == ordered[start][1]:
            end += 1
        rank = ((start + end - 1) / 2) / (n - 1)
        for pos in range(start, end):
            result[ordered[pos][0]] = rank - 0.5
        start = end
    return result


def feature_matrix(evidence: Any) -> dict[int, dict[str, float]]:
    """Convert six-boat saved feature evidence to within-race percentile features."""
    data = _object(evidence)
    raw: dict[int, dict[str, float | None]] = {}
    for boat_key, item in data.items():
        if not isinstance(item, dict):
            continue
        try:
            boat = int(boat_key)
        except (TypeError, ValueError):
            continue
        if not 1 <= boat <= 6:
            continue
        features = item.get("features") if isinstance(item.get("features"), dict) else {}
        raw[boat] = {}
        for name in FEATURE_NAMES:
            value = features.get(name)
            # Legacy snapshots use *_win_rate aliases; newer snapshots expose
            # the explicit equipment top-two rates. Avoid double-counting both.
            if name == "motor_top2_rate" and value is None:
                value = features.get("motor_win_rate")
            if name == "boat_top2_rate" and value is None:
                value = features.get("boat_win_rate")
            try:
                number = float(value)
                if name == "start_timing" and number < 0:
                    # A negative ST is a false start (F), not an exceptionally
                    # fast start. Map it to a severe penalty before ranking.
                    number = 0.5 + abs(number)
                raw[boat][name] = number if math.isfinite(number) else None
            except (TypeError, ValueError):
                raw[boat][name] = None
    # Require complete core observations for every boat; optional historical
    # statistics may be absent, but null-heavy races must not become zero-vectors.
    required = ("racer_win_rate", "motor_top2_rate", "boat_top2_rate",
                "exhibition_time", "start_timing", "course_number")
    if set(raw) != {1, 2, 3, 4, 5, 6}:
        return {}
    for boat in range(1, 7):
        if any(raw[boat].get(name) is None for name in required):
            return {}
    matrix = {boat: {} for boat in range(1, 7)}
    for name, direction in FEATURE_DIRECTIONS.items():
        values = [raw[b][name] for b in range(1, 7)]
        ranks = _percentile(values, direction)
        for i, boat in enumerate(range(1, 7)):
            matrix[boat][name] = ranks[i]
    return matrix


def _softmax(values: dict[int, float]) -> dict[int, float]:
    peak = max(values.values())
    exps = {k: math.exp(v - peak) for k, v in values.items()}
    total = sum(exps.values())
    return {k: v / total for k, v in exps.items()}


def _full_order_loglik(scores: dict[int, float], order: list[int]) -> float:
    remaining = set(range(1, 7))
    total = 0.0
    for boat in order:
        denom = sum(math.exp(scores[b]) for b in remaining)
        total += scores[boat] - math.log(denom)
        remaining.remove(boat)
    return total


def fit_feature_weights(samples: Iterable[dict], *, learning_rate: float = 0.08,
                        epochs: int = 700, l2: float = 0.02) -> dict:
    """Fit feature coefficients by full-order Plackett-Luce likelihood."""
    prepared = []
    for sample in samples:
        matrix = sample.get("matrix")
        order = sample.get("order")
        if isinstance(matrix, dict) and set(matrix) == {1, 2, 3, 4, 5, 6} and isinstance(order, list) and set(order) == {1, 2, 3, 4, 5, 6} and len(order) == 6:
            prepared.append((matrix, order))
    if not prepared:
        return {"weights": {}, "training_races": 0, "log_likelihood": None}
    weights = {name: 0.0 for name in FEATURE_NAMES}
    # Small, deterministic full-batch gradient ascent. No held-out data enters here.
    for _ in range(max(1, epochs)):
        grad = {name: 0.0 for name in FEATURE_NAMES}
        for matrix, order in prepared:
            scores = {b: sum(weights[n] * matrix[b][n] for n in FEATURE_NAMES) for b in range(1, 7)}
            remaining = set(range(1, 7))
            for chosen in order:
                probs = _softmax({b: scores[b] for b in remaining})
                for name in FEATURE_NAMES:
                    expected = sum(probs[b] * matrix[b][name] for b in remaining)
                    grad[name] += matrix[chosen][name] - expected
                remaining.remove(chosen)
        scale = 1.0 / len(prepared)
        for name in FEATURE_NAMES:
            weights[name] += learning_rate * (grad[name] * scale - l2 * weights[name])
    ll = 0.0
    for matrix, order in prepared:
        scores = {b: sum(weights[n] * matrix[b][n] for n in FEATURE_NAMES) for b in range(1, 7)}
        ll += _full_order_loglik(scores, order)
    return {"weights": weights, "training_races": len(prepared), "log_likelihood": ll}


def learned_boat_scores(matrix: dict[int, dict[str, float]], weights: dict[str, float]) -> dict[int, float]:
    if set(matrix) != {1, 2, 3, 4, 5, 6} or not weights:
        return {}
    return {boat: sum(weights.get(name, 0.0) * matrix[boat].get(name, 0.0) for name in FEATURE_NAMES) for boat in range(1, 7)}


def ordered_top3_probabilities(scores: dict[int, float]) -> dict[str, float]:
    """Exact top-three Plackett-Luce probabilities over all 120 tickets."""
    if set(scores) != {1, 2, 3, 4, 5, 6}:
        return {}
    base = _softmax(scores)
    out = {}
    for first in range(1, 7):
        rem1 = 1.0 - base[first]
        for second in range(1, 7):
            if second == first:
                continue
            rem2 = rem1 - base[second]
            for third in range(1, 7):
                if third in (first, second):
                    continue
                out[f"{first}-{second}-{third}"] = base[first] * base[second] / rem1 * base[third] / rem2
    return out
