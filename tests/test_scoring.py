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



def test_all_entry_sheet_rates_influence_ranking_and_top2_fallbacks():
    boats = _boats()
    for index, boat in enumerate(boats, start=1):
        boat.motor_win_rate = 0.0
        boat.boat_win_rate = 0.0
        boat.national_top2_rate = 10.0 * index
        boat.national_top3_rate = 12.0 * index
        boat.local_top2_rate = 8.0 * index
        boat.local_top3_rate = 9.0 * index
        boat.motor_top2_rate = 7.0 * index
        boat.motor_top3_rate = 11.0 * index
        boat.boat_top2_rate = 6.0 * index
        boat.boat_top3_rate = 10.0 * index

    ranking = rank_boats(boats)
    top = ranking[0]
    assert top["boat"] == 6
    assert top["score_breakdown"]["national_top2_rate"]["available"] is True
    assert top["score_breakdown"]["national_top3_rate"]["available"] is True
    assert top["score_breakdown"]["local_top2_rate"]["available"] is True
    assert top["score_breakdown"]["local_top3_rate"]["available"] is True
    assert top["score_breakdown"]["motor_top3_rate"]["available"] is True
    assert top["score_breakdown"]["boat_top3_rate"]["available"] is True
    assert top["score_breakdown"]["motor_win_rate"]["raw"] == 42.0
    assert top["score_breakdown"]["boat_win_rate"]["raw"] == 36.0

def test_entry_course_shadow_evidence_never_changes_live_ranking():
    boats = _boats()
    baseline = rank_boats(boats)
    baseline_order = [row["boat"] for row in baseline]

    # Give the experimental model a deliberately strong signal for lane six.
    for boat in boats:
        boat.entry_course_top3_rate = 95.0 if boat.boat == 6 else 5.0
        boat.entry_course_average_st = 0.05 if boat.boat == 6 else 0.25
        boat.entry_course_start_order = 1.0 if boat.boat == 6 else 6.0

    shadow = rank_boats(boats)
    assert [row["boat"] for row in shadow] == baseline_order
    lane_six = next(row for row in shadow if row["boat"] == 6)
    assert lane_six["experimental_course_evidence"]["shadow_only"] is True
    assert lane_six["experimental_course_evidence"]["available"] is True
    assert isinstance(lane_six["experimental_rank"], int)


def test_entry_course_shadow_marks_missing_evidence_without_inventing_values():
    ranking = rank_boats(_boats())
    assert all(row["experimental_course_evidence"]["shadow_only"] is True for row in ranking)
    assert all(row["experimental_course_evidence"]["available"] is False for row in ranking)
    assert all(
        row["experimental_course_evidence"]["entry_course_top3_rate"] is None
        and row["experimental_course_evidence"]["entry_course_average_st"] is None
        and row["experimental_course_evidence"]["entry_course_start_order"] is None
        for row in ranking
    )
