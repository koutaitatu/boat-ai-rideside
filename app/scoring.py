def _percentile(values, higher_is_better=True):
    """Return comparable 0..1 percentile scores; missing values get neutral 0.5."""
    present = [(i, v) for i, v in enumerate(values) if v is not None]
    if not present:
        return [0.5] * len(values)
    ordered = sorted(present, key=lambda item: item[1], reverse=higher_is_better)
    scores = [0.5] * len(values)
    n = len(ordered)
    if n == 1:
        scores[ordered[0][0]] = 1.0
        return scores
    for rank, (idx, _) in enumerate(ordered):
        scores[idx] = 1.0 - rank / (n - 1)
    return scores

def rank_boats(boats):
    """Transparent provisional ranking; not a calibrated win-probability model."""
    rows = list(boats)
    racer = _percentile([b.racer_win_rate for b in rows])
    motor = _percentile([b.motor_win_rate for b in rows])
    course = _percentile([b.course_win_rate for b in rows])
    exhibition = _percentile([b.exhibition_time for b in rows], higher_is_better=False)
    start = _percentile(
        [abs(b.start_timing) if b.start_timing is not None else None for b in rows],
        higher_is_better=False,
    )
    scored = []
    for i, b in enumerate(rows):
        score = (
            0.30 * racer[i]
            + 0.20 * motor[i]
            + 0.25 * course[i]
            + 0.15 * exhibition[i]
            + 0.10 * start[i]
        )
        scored.append({
            "boat": b.boat,
            "racer": b.racer,
            "score": round(score, 5),
            "score_percent": round(score * 100, 1),
        })
    return sorted(scored, key=lambda x: (-x["score"], x["boat"]))
