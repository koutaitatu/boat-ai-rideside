from app.rideside import rideside_tickets, right_axis, candidate_tickets
from app.odds import combined_odds

def test_head_four_axis_wrap_rule_and_14_tickets():
    assert right_axis(4) == (5, 6)
    tickets = rideside_tickets(4)
    assert len(tickets) == 14
    assert "4-5-1" in tickets
    assert "4-6-2" in tickets
    assert "4-1-5" in tickets
    assert all(len(set(t.split("-"))) == 3 for t in tickets)

def test_head_six_wraps_to_one_two():
    assert right_axis(6) == (1, 2)
    assert len(rideside_tickets(6)) == 14

def test_multiple_heads_remove_duplicates():
    tickets = candidate_tickets([1, 2])
    assert len(tickets) == 28
    assert len(tickets) == len(set(tickets))

def test_combined_odds():
    assert round(combined_odds({"a": 2.0, "b": 2.0}), 2) == 1.0
