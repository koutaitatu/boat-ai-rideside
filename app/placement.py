"""Experimental placement-distribution model derived from the existing race ranking.

Important: these are model-implied shares, not empirically calibrated probabilities.
They must not be presented as reliable win/quinella/place probabilities until
walk-forward backtesting and calibration against held-out official results.
"""
from itertools import permutations
from math import exp, isfinite


MODEL_VERSION = "plackett-luce-prototype-0.1"
TEMPERATURE = 0.12


def estimate_placement_distribution(ranking, temperature=TEMPERATURE):
    """Aggregate exact Plackett-Luce permutation shares for 1st/2nd/3rd place."""
    rows = list(ranking)
    if len(rows) != 6 or {int(row["boat"]) for row in rows} != set(range(1, 7)):
        raise ValueError("ranking must contain exactly boats 1 through 6")
    try:
        temperature = float(temperature)
    except (TypeError, ValueError) as exc:
        raise ValueError("temperature must be a finite number greater than zero") from exc
    if not isfinite(temperature) or temperature <= 0:
        raise ValueError("temperature must be a finite number greater than zero")

    scores = {int(row["boat"]): float(row["score"]) for row in rows}
    if any(not isfinite(score) or not 0.0 <= score <= 1.0 for score in scores.values()):
        raise ValueError("ranking scores must be finite numbers between 0 and 1")

    # Subtract the maximum utility before exponentiation for numerical stability.
    max_score = max(scores.values())
    strengths = {
        boat: exp((score - max_score) / temperature)
        for boat, score in scores.items()
    }
    totals = {place: {boat: 0.0 for boat in range(1, 7)} for place in (1, 2, 3)}

    # Six boats means only 720 orders; exact enumeration is cheap and deterministic.
    for order in permutations(range(1, 7)):
        remaining_strength = sum(strengths.values())
        probability = 1.0
        for boat in order:
            probability *= strengths[boat] / remaining_strength
            remaining_strength -= strengths[boat]
        for place in (1, 2, 3):
            totals[place][order[place - 1]] += probability

    return {
        "model_version": MODEL_VERSION,
        "calibrated": False,
        "temperature": temperature,
        "places": [
            {
                "place": place,
                "boats": [
                    {
                        "boat": boat,
                        "probability_percent": round(totals[place][boat] * 100, 1),
                        "ranking_score": round(scores[boat] * 100, 1),
                    }
                    for boat in range(1, 7)
                ],
            }
            for place in (1, 2, 3)
        ],
        "note": (
            "既存AIスコアから算出した試験版の相対的な着順分布です。"
            "過去レースによる時系列バックテスト・確率校正は未完了のため、"
            "実測確率・的中保証・購入推奨として使用しないでください。"
        ),
    }
