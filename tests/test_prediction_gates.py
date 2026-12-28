from types import SimpleNamespace

from app.prediction_gates import preview_evidence_status


def complete_boats():
    return [
        SimpleNamespace(boat=lane, exhibition_time=6.80 + lane / 100, start_timing=0.10 + lane / 100)
        for lane in range(1, 7)
    ]


def test_preview_evidence_requires_all_six_exhibition_times_and_st_values():
    boats = complete_boats()
    boats[4].exhibition_time = None
    boats[1].start_timing = None
    result = preview_evidence_status(boats)
    assert result["complete"] is False
    assert result["exhibition_count"] == 5
    assert result["st_count"] == 5
    assert result["missing_exhibition_boats"] == [5]
    assert result["missing_st_boats"] == [2]


def test_preview_evidence_accepts_six_finite_exhibition_times_and_st_values():
    result = preview_evidence_status(complete_boats())
    assert result == {
        "complete": True, "exhibition_count": 6, "st_count": 6,
        "missing_exhibition_boats": [], "missing_st_boats": [],
    }


def test_preview_evidence_rejects_non_finite_values_and_wrong_boat_count():
    boats = complete_boats()
    boats[0].start_timing = float("nan")
    result = preview_evidence_status(boats[:5])
    assert result["complete"] is False
    assert result["exhibition_count"] == 5
    assert result["st_count"] == 4
