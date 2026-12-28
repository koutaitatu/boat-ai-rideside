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


def test_scoring_uses_comparable_percentiles_and_lower_times_better():
    from app.models import Boat
    from app.scoring import rank_boats
    boats = [
        Boat(boat=1, racer_win_rate=7.0, motor_win_rate=40, course_win_rate=50, exhibition_time=6.80, start_timing=0.10),
        Boat(boat=2, racer_win_rate=5.0, motor_win_rate=30, course_win_rate=35, exhibition_time=6.90, start_timing=0.20),
        Boat(boat=3, racer_win_rate=6.0, motor_win_rate=35, course_win_rate=40, exhibition_time=6.85, start_timing=0.15),
        Boat(boat=4, racer_win_rate=4.0, motor_win_rate=25, course_win_rate=30, exhibition_time=6.95, start_timing=0.25),
        Boat(boat=5, racer_win_rate=5.5, motor_win_rate=32, course_win_rate=38, exhibition_time=6.88, start_timing=0.18),
        Boat(boat=6, racer_win_rate=4.5, motor_win_rate=28, course_win_rate=32, exhibition_time=6.92, start_timing=0.22),
    ]
    ranking = rank_boats(boats)
    assert ranking[0]["boat"] == 1
    assert ranking[0]["score_percent"] > ranking[-1]["score_percent"]


def test_equal_feature_values_do_not_depend_on_boat_order():
    from app.scoring import _percentile
    assert _percentile([0, 0, 0, 0, 0, 0]) == [0.5] * 6



def test_scoring_exposes_feature_contributions_without_changing_total():
    from app.models import Boat
    from app.scoring import rank_boats
    boats = [
        Boat(boat=1, racer_win_rate=7.0, local_win_rate=6.0, motor_win_rate=40, boat_win_rate=35, course_win_rate=50, exhibition_time=6.80, start_timing=0.10),
        Boat(boat=2, racer_win_rate=5.0, local_win_rate=4.0, motor_win_rate=30, boat_win_rate=30, course_win_rate=35, exhibition_time=6.90, start_timing=0.20),
        Boat(boat=3, racer_win_rate=6.0, local_win_rate=5.0, motor_win_rate=35, boat_win_rate=32, course_win_rate=40, exhibition_time=6.85, start_timing=0.15),
        Boat(boat=4, racer_win_rate=4.0, local_win_rate=3.0, motor_win_rate=25, boat_win_rate=28, course_win_rate=30, exhibition_time=6.95, start_timing=0.25),
        Boat(boat=5, racer_win_rate=5.5, local_win_rate=4.5, motor_win_rate=32, boat_win_rate=31, course_win_rate=38, exhibition_time=6.88, start_timing=0.18),
        Boat(boat=6, racer_win_rate=4.5, local_win_rate=3.5, motor_win_rate=28, boat_win_rate=29, course_win_rate=32, exhibition_time=6.92, start_timing=-0.01),
    ]
    ranking = rank_boats(boats)
    assert ranking[0]["boat"] == 1
    for row in ranking:
        parts = row["score_breakdown"]
        assert set(parts) == {
            "racer_win_rate", "local_win_rate", "motor_win_rate", "boat_win_rate",
            "national_top2_rate", "national_top3_rate", "local_top2_rate", "local_top3_rate",
            "motor_top3_rate", "boat_top3_rate",
            "course_win_rate", "exhibition_time", "start_timing", "course_number",
        }
        assert round(sum(part["contribution"] for part in parts.values()), 5) == row["score"]
    boat_six = next(row for row in ranking if row["boat"] == 6)
    assert boat_six["score_breakdown"]["start_timing"]["available"] is True
    assert boat_six["score_breakdown"]["start_timing"]["foul"] is True
    assert boat_six["score_breakdown"]["start_timing"]["raw"] == -0.01
