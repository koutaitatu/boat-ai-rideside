def _percentile(values, higher_is_better=True):
    """Return 0..1 percentile scores; ties share a score and missing values get 0.5."""
    present = [(i, v) for i, v in enumerate(values) if v is not None]
    if not present:
        return [0.5] * len(values)
    ordered = sorted(present, key=lambda item: item[1], reverse=higher_is_better)
    scores = [0.5] * len(values)
    n = len(ordered)
    if n == 1:
        scores[ordered[0][0]] = 1.0
        return scores

    # Assign the average rank to equal values so boat number/order cannot break ties.
    start = 0
    while start < n:
        end = start + 1
        while end < n and ordered[end][1] == ordered[start][1]:
            end += 1
        average_rank = (start + end - 1) / 2
        score = 1.0 - average_rank / (n - 1)
        for pos in range(start, end):
            scores[ordered[pos][0]] = score
        start = end
    return scores


def rank_boats(boats):
    """Transparent provisional ranking; not a calibrated win-probability model."""
    rows = list(boats)
    racer = _percentile([b.racer_win_rate for b in rows])
    local = _percentile([b.local_win_rate for b in rows])
    motor = _percentile([b.motor_win_rate for b in rows])
    boat = _percentile([b.boat_win_rate for b in rows])
    course = _percentile([b.course_win_rate for b in rows])
    exhibition = _percentile([b.exhibition_time for b in rows], higher_is_better=False)
    start = _percentile(
        [abs(b.start_timing) if b.start_timing is not None else None for b in rows],
        higher_is_better=False,
    )
    scored = []
    for i, b in enumerate(rows):
        score = (
            0.22 * racer[i]
            + 0.13 * local[i]
            + 0.18 * motor[i]
            + 0.07 * boat[i]
            + 0.20 * course[i]
            + 0.12 * exhibition[i]
            + 0.08 * start[i]
        )
        scored.append({
            "boat": b.boat,
            "racer": b.racer,
            "score": round(score, 5),
            "score_percent": round(score * 100, 1),
        })
    return sorted(scored, key=lambda x: (-x["score"], x["boat"]))
