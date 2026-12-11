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
    """Transparent provisional ranking with auditable feature contributions."""
    rows = list(boats)
    # Transparent provisional weights. Entry course is a small positional signal;
    # it must not override racer, motor, course-win-rate or live exhibition evidence.
    # Negative start_timing values encode exhibition F and are deliberately ranked
    # behind ordinary ST values instead of being treated as missing/neutral.
    def value(boat, name):
        raw = getattr(boat, name, None)
        # Entry-sheet 2連率 is the canonical equipment signal. Keep compatibility
        # with existing form/API fields while falling back to the explicit rate
        # fields when a caller sends those fields without their legacy aliases.
        if name == "motor_win_rate" and (raw is None or raw == 0):
            return getattr(boat, "motor_top2_rate", raw)
        if name == "boat_win_rate" and (raw is None or raw == 0):
            return getattr(boat, "boat_top2_rate", raw)
        return raw

    st_for_ranking = [
        (0.50 + abs(float(value(b, "start_timing"))))
        if value(b, "start_timing") is not None and value(b, "start_timing") < 0
        else value(b, "start_timing")
        for b in rows
    ]
    # The exhibition evaluation shown in the AI screen now drives half of
    # the final AI score: exhibition time 25% + ST 25%.
    # The remaining 50% preserves the relative weighting of racer, local,
    # motor, boat, course-win-rate and entry-course evidence.
    components = {
        "racer_win_rate": (0.11125, _percentile([value(b, "racer_win_rate") for b in rows])),
        "local_win_rate": (0.065, _percentile([value(b, "local_win_rate") for b in rows])),
        "motor_win_rate": (0.09625, _percentile([value(b, "motor_win_rate") for b in rows])),
        "boat_win_rate": (0.03875, _percentile([value(b, "boat_win_rate") for b in rows])),
        "national_top2_rate": (0.02, _percentile([value(b, "national_top2_rate") for b in rows])),
        "national_top3_rate": (0.015, _percentile([value(b, "national_top3_rate") for b in rows])),
        "local_top2_rate": (0.01, _percentile([value(b, "local_top2_rate") for b in rows])),
        "local_top3_rate": (0.005, _percentile([value(b, "local_top3_rate") for b in rows])),
        "motor_top3_rate": (0.01, _percentile([value(b, "motor_top3_rate") for b in rows])),
        "boat_top3_rate": (0.005, _percentile([value(b, "boat_top3_rate") for b in rows])),
        "course_win_rate": (0.0775, _percentile([value(b, "course_win_rate") for b in rows])),
        "exhibition_time": (0.25, _percentile([value(b, "exhibition_time") for b in rows], higher_is_better=False)),
        "start_timing": (0.25, _percentile(st_for_ranking, higher_is_better=False)),
        "course_number": (0.03125, _percentile([value(b, "course_number") for b in rows], higher_is_better=False)),
    }
    # Normalize the configured feature weights so the displayed score is
    # always a true 0..1 weighted sum, including newly added BOATERS features.
    weight_total = sum(weight for weight, _ in components.values()) or 1.0
    components = {
        name: (weight / weight_total, percentiles)
        for name, (weight, percentiles) in components.items()
    }
    scored = []
    for i, b in enumerate(rows):
        breakdown = {}
        score = 0.0
        for name, (weight, percentiles) in components.items():
            percentile = percentiles[i]
            contribution = round(weight * percentile, 5)
            score += contribution
            raw_value = value(b, name)
            is_foul = name == "start_timing" and raw_value is not None and raw_value < 0
            breakdown[name] = {
                "raw": raw_value,
                "percentile": round(percentile, 5),
                "weight": weight,
                "contribution": round(contribution, 5),
                "available": raw_value is not None,
                "foul": bool(is_foul),
            }
        scored.append({
            "boat": b.boat,
            "racer": b.racer,
            "score": round(score, 5),
            "score_percent": round(score * 100, 1),
            "score_breakdown": breakdown,
        })
    # Shadow model: evaluate actual-entry-course evidence without changing live picks.
    course_top3 = _percentile([getattr(b, "entry_course_top3_rate", None) for b in rows])
    course_st = _percentile([getattr(b, "entry_course_average_st", None) for b in rows], higher_is_better=False)
    course_start_order = _percentile([getattr(b, "entry_course_start_order", None) for b in rows], higher_is_better=False)
    for i, item in enumerate(scored):
        experimental = item["score"] * 0.95 + course_top3[i] * 0.025 + course_st[i] * 0.015 + course_start_order[i] * 0.01
        item["experimental_score"] = round(experimental, 5)
        item["experimental_score_percent"] = round(experimental * 100, 1)
        item["experimental_course_evidence"] = {
            "entry_course_top3_rate": getattr(rows[i], "entry_course_top3_rate", None),
            "entry_course_average_st": getattr(rows[i], "entry_course_average_st", None),
            "entry_course_start_order": getattr(rows[i], "entry_course_start_order", None),
            "available": any(value is not None for value in (
                getattr(rows[i], "entry_course_top3_rate", None),
                getattr(rows[i], "entry_course_average_st", None),
                getattr(rows[i], "entry_course_start_order", None),
            )),
            "shadow_only": True,
        }
    experimental_order = sorted(scored, key=lambda x: (-x["experimental_score"], x["boat"]))
    experimental_rank = {item["boat"]: index + 1 for index, item in enumerate(experimental_order)}
    for item in scored:
        item["experimental_rank"] = experimental_rank[item["boat"]]
    return sorted(scored, key=lambda x: (-x["score"], x["boat"]))


def estimate_race_scenarios(boats, ranking):
    """Heuristic scenario shares for display; not calibrated race probabilities."""
    by_boat = {b.boat: b for b in boats}
    score_by_boat = {row["boat"]: row["score"] for row in ranking}

    def bounded(value):
        return min(max(float(value or 0), 0.0), 100.0) / 100.0

    raw = {"escape": 0.25}
    one = by_boat[1]
    raw["escape"] += bounded(one.course_win_rate) * 1.35
    raw["escape"] += bounded(one.racer_win_rate) * 0.30
    raw["escape"] += score_by_boat.get(1, 0.5) * 0.45
    if one.start_timing is not None and 0 <= one.start_timing <= 0.15:
        raw["escape"] += 0.12

    for boat_no in range(2, 7):
        b = by_boat[boat_no]
        score = score_by_boat.get(boat_no, 0.5)
        course = bounded(b.course_win_rate)
        motor = bounded(b.motor_win_rate)
        racer = bounded(b.racer_win_rate)
        st_advantage = 0.10 if b.start_timing is not None and 0 <= b.start_timing <= 0.15 else 0.0

        # 2コースの差しを強めに評価。3コースも展開次第で差し候補。
        raw[f"sashi_{boat_no}"] = (
            0.035 + (0.18 if boat_no == 2 else 0.07 if boat_no == 3 else 0.015)
            + course * 0.48 + motor * 0.16 + racer * 0.10 + score * 0.28
            + st_advantage * 0.55
        )
        # まくりは3コース以降を中心に評価。
        raw[f"makuri_{boat_no}"] = (
            0.012 + (0.15 if boat_no == 3 else 0.08 if boat_no == 4 else 0.025)
            + course * 0.42 + motor * 0.22 + racer * 0.08 + score * 0.30
            + st_advantage
        )
        # まくり差しは3〜6コースを対象にした別シナリオ。
        raw[f"makuri_sashi_{boat_no}"] = (
            0.01 + (0.11 if boat_no in (4, 5) else 0.055)
            + course * 0.35 + motor * 0.24 + racer * 0.10 + score * 0.28
            + st_advantage * 0.65
        )

    total = sum(raw.values()) or 1.0
    shares = {key: round(value / total * 100, 1) for key, value in raw.items()}
    drift = round(100.0 - sum(shares.values()), 1)
    shares["escape"] = round(shares["escape"] + drift, 1)
    return {
        "escape": shares["escape"],
        "sashi": [
            {"boat": n, "probability": shares[f"sashi_{n}"]}
            for n in range(2, 7)
        ],
        "makuri": [
            {"boat": n, "probability": shares[f"makuri_{n}"]}
            for n in range(2, 7)
        ],
        "makuri_sashi": [
            {"boat": n, "probability": shares[f"makuri_sashi_{n}"]}
            for n in range(2, 7)
        ],
        "note": "入力されたコース勝率・選手/モーター成績・暫定スコア・STを使った仮説ベースの参考配分です。実測確率や校正済み予測ではありません。場平均・風・波・進入変化は未反映です。"
    }
