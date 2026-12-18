from app.confidence_shadow import build_confidence_shadow


def test_marks_gap_at_threshold_as_shadow_candidate():
    result = build_confidence_shadow([{"score": 0.80}, {"score": 0.60}])
    assert result["candidate"] is True
    assert result["gap"] == 0.2
    assert result["shadow_only"] is True


def test_gap_below_threshold_is_not_candidate():
    result = build_confidence_shadow([{"score": 0.80}, {"score": 0.61}])
    assert result["candidate"] is False


def test_missing_or_non_finite_scores_fail_closed():
    assert build_confidence_shadow([{"score": 0.8}])["available"] is False
    assert build_confidence_shadow([{"score": float("nan")}, {"score": 0.1}])["candidate"] is False


def test_does_not_modify_ranking():
    ranking = [{"boat": 3, "score": 0.8}, {"boat": 1, "score": 0.55}]
    before = [dict(row) for row in ranking]
    build_confidence_shadow(ranking)
    assert ranking == before
