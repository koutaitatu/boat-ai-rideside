from types import SimpleNamespace

from app.scoring import rank_boats


def _boats():
    return [
        SimpleNamespace(
            boat=i,
            racer=f"選手{i}",
            racer_win_rate=6.0,
            local_win_rate=5.0,
            motor_win_rate=40.0,
            boat_win_rate=40.0,
            course_win_rate=40.0,
            exhibition_time=6.90,
            start_timing=0.15,
            course_number=i,
        )
        for i in range(1, 7)
    ]


def test_entry_course_is_included_in_auditable_score():
    ranking = rank_boats(_boats())
    lane_one = next(row for row in ranking if row["boat"] == 1)
    lane_six = next(row for row in ranking if row["boat"] == 6)
    assert lane_one["score_breakdown"]["course_number"]["available"] is True
    assert lane_one["score"] > lane_six["score"]


def test_exhibition_f_is_not_treated_as_missing_or_fast_st():
    boats = _boats()
    boats[4].start_timing = -0.04
    ranking = rank_boats(boats)
    foul_boat = next(row for row in ranking if row["boat"] == 5)
    normal_boat = next(row for row in ranking if row["boat"] == 1)
    assert foul_boat["score_breakdown"]["start_timing"]["foul"] is True
    assert foul_boat["score_breakdown"]["start_timing"]["available"] is True
    assert foul_boat["score_breakdown"]["start_timing"]["contribution"] < normal_boat["score_breakdown"]["start_timing"]["contribution"]


def test_score_weights_sum_to_one():
    ranking = rank_boats(_boats())
    row = ranking[0]
    total_weight = sum(item["weight"] for item in row["score_breakdown"].values())
    assert round(total_weight, 5) == 1.0
