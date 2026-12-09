from app.placement import estimate_placement_distribution


def _ranking(scores):
    return [
        {"boat": boat, "score": score}
        for boat, score in enumerate(scores, start=1)
    ]


def test_equal_scores_produce_equal_place_shares():
    result = estimate_placement_distribution(_ranking([0.5] * 6))
    assert result["calibrated"] is False
    for place in result["places"]:
        assert 99.5 <= sum(row["probability_percent"] for row in place["boats"]) <= 100.5
        assert all(row["probability_percent"] == 16.7 for row in place["boats"])


def test_stronger_score_increases_first_place_share():
    result = estimate_placement_distribution(_ranking([0.9, 0.5, 0.5, 0.5, 0.5, 0.5]))
    first = result["places"][0]["boats"]
    lane_one = next(row for row in first if row["boat"] == 1)
    lane_two = next(row for row in first if row["boat"] == 2)
    assert lane_one["probability_percent"] > lane_two["probability_percent"]


def test_missing_boats_are_rejected():
    try:
        estimate_placement_distribution([{"boat": 1, "score": 0.5}] * 6)
    except ValueError as exc:
        assert "boats 1 through 6" in str(exc)
    else:
        raise AssertionError("invalid ranking should be rejected")


def test_invalid_temperature_is_rejected():
    for temperature in (0, float("nan"), float("inf"), "not-a-number"):
        try:
            estimate_placement_distribution(_ranking([0.5] * 6), temperature=temperature)
        except ValueError as exc:
            assert "temperature" in str(exc)
        else:
            raise AssertionError("invalid temperature should be rejected")


def test_non_finite_ranking_scores_are_rejected():
    for invalid_score in (float("nan"), float("inf"), float("-inf")):
        try:
            estimate_placement_distribution(_ranking([0.5, 0.5, invalid_score, 0.5, 0.5, 0.5]))
        except ValueError as exc:
            assert "finite numbers" in str(exc)
        else:
            raise AssertionError("non-finite score should be rejected")
