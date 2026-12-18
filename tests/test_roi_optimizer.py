import pytest
from app.roi_optimizer import optimize_expected_value


def test_filters_negative_edge_and_allocates_positive_edge():
    result = optimize_expected_value([
        {"ticket": "1-2-3", "probability": 0.20, "odds": 8.0},
        {"ticket": "2-1-3", "probability": 0.05, "odds": 8.0},
    ], 5000, min_edge=0.03)
    assert result["status"] == "research_only"
    assert result["allocated_yen"] <= 5000
    assert [x["ticket"] for x in result["allocations"]] == ["1-2-3"]
    assert result["rejected"][0]["reason"] == "edge_below_threshold"


def test_no_positive_edge_means_no_bet():
    result = optimize_expected_value([{"ticket": "1-2-3", "probability": 0.01, "odds": 10.0}], 5000, min_edge=0.03)
    assert result["allocated_yen"] == 0
    assert result["unallocated_yen"] == 5000


def test_budget_increment():
    with pytest.raises(ValueError):
        optimize_expected_value([], 5050)


def test_duplicate_tickets_are_rejected():
    result = optimize_expected_value([
        {"ticket": "1-2-3", "probability": 0.2, "odds": 8},
        {"ticket": "1-2-3", "probability": 0.3, "odds": 8},
    ], 5000)
    assert len(result["allocations"]) <= 1
    assert any(x["reason"] == "empty_or_duplicate_ticket" for x in result["rejected"])
