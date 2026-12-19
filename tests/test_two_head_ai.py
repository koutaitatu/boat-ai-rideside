import pytest
from app.two_head_ai import build_two_head_ai_candidates


def rows():
    return [
        {"boat": i, "head_score": 7-i, "second_score": i, "third_score": 7-i}
        for i in range(1, 7)
    ]


def test_selects_two_heads_and_independent_second_third():
    result = build_two_head_ai_candidates(rows(), second_count=3, third_count=3)
    assert result["heads"] == [1, 2]
    assert result["ticket_count"] > 0
    assert all(len(set(x["ticket"].split("-"))) == 3 for x in result["tickets"])
    assert all(x["probability_status"] == "uncalibrated_rank_scores_only" for x in result["tickets"])


def test_requires_exactly_six_boats():
    with pytest.raises(ValueError):
        build_two_head_ai_candidates(rows()[:-1])


def test_requires_two_heads():
    with pytest.raises(ValueError):
        build_two_head_ai_candidates(rows(), head_count=1)
