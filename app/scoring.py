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


def estimate_race_scenarios(boats, ranking):
    """Return provisional scenario-share estimates, not calibrated win probabilities."""
    by_boat = {b.boat: b for b in boats}
    score_by_boat = {row["boat"]: row["score"] for row in ranking}
    raw = {}
    one = by_boat[1]
    raw["escape"] = (
        0.25
        + min(max(one.course_win_rate, 0.0), 100.0) / 100.0 * 1.5
        + min(max(one.racer_win_rate, 0.0), 100.0) / 100.0 * 0.35
        + score_by_boat.get(1, 0.5) * 0.55
        + (0.15 if one.start_timing is not None and one.start_timing <= 0.15 else 0.0)
    )
    for boat_no in range(2, 7):
        b = by_boat[boat_no]
        raw[f"makuri_{boat_no}"] = (
            0.08
            + min(max(b.course_win_rate, 0.0), 100.0) / 100.0 * 1.0
            + min(max(b.motor_win_rate, 0.0), 100.0) / 100.0 * 0.35
            + score_by_boat.get(boat_no, 0.5) * 0.55
            + (0.12 if b.start_timing is not None and b.start_timing <= 0.15 else 0.0)
        )
    total = sum(raw.values()) or 1.0
    shares = {key: round(value / total * 100, 1) for key, value in raw.items()}
    # Correct rounding drift so displayed shares sum to exactly 100.0%.
    drift = round(100.0 - sum(shares.values()), 1)
    shares["escape"] = round(shares["escape"] + drift, 1)
    return {
        "escape": shares["escape"],
        "makuri": [
            {"boat": boat_no, "probability": shares[f"makuri_{boat_no}"]}
            for boat_no in range(2, 7)
        ],
        "note": "入力されたコース勝率・選手/モーター成績・暫定スコア・STから算出した参考推定です。実測確率ではなく、場平均との比較データも未使用です。"
    }
