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



def rank_rideside_boats(boats, boaters_events=None):
    """Independent RIDE SIDE scorer focused on exhibition, ST and race-course evidence."""
    rows = list(boats)
    if len(rows) != 6:
        raise ValueError("RIDE SIDEは6艇分のデータが必要です")

    def raw(boat, name):
        value = getattr(boat, name, None)
        if name == "motor_win_rate" and (value is None or value == 0):
            value = getattr(boat, "motor_top2_rate", value)
        if name == "boat_win_rate" and (value is None or value == 0):
            value = getattr(boat, "boat_top2_rate", value)
        return value

    st_values = [
        (0.50 + abs(float(raw(b, "start_timing"))))
        if raw(b, "start_timing") is not None and float(raw(b, "start_timing")) < 0
        else raw(b, "start_timing") for b in rows
    ]
    weights = {
        "exhibition_time": 0.28,
        "start_timing": 0.22,
        "course_win_rate": 0.14,
        "motor_win_rate": 0.12,
        "racer_win_rate": 0.10,
        "local_win_rate": 0.06,
        "motor_top3_rate": 0.04,
        "national_top2_rate": 0.02,
        "boat_win_rate": 0.02,
    }
    percentiles = {}
    for name in weights:
        values = st_values if name == "start_timing" else [raw(b, name) for b in rows]
        percentiles[name] = _percentile(
            values, higher_is_better=name not in ("exhibition_time", "start_timing")
        )

    tactical_by_boat = {n: [] for n in range(1, 7)}
    for event in (boaters_events or []):
        if not isinstance(event, dict):
            continue
        try:
            boat_no = int(event.get("boat") or 0)
            probability = float(event.get("probability"))
            average = float(event.get("venue_average"))
            method = str(event.get("method") or "")
        except (TypeError, ValueError):
            continue
        if boat_no not in range(1, 7) or not (0 <= probability <= 100 and 0 <= average <= 100):
            continue
        if any(word in method for word in ("逃げ", "差し", "まくり")):
            tactical_by_boat[boat_no].append(max(-20.0, min(20.0, probability - average)))
    tactical_raw = [
        sum(tactical_by_boat[n]) / len(tactical_by_boat[n]) if tactical_by_boat[n] else None
        for n in range(1, 7)
    ]
    tactical_pct = _percentile(tactical_raw)

    result = []
    for i, boat in enumerate(rows):
        feature_parts = {name: round(percentiles[name][i], 5) for name in weights}
        core_score = sum(weights[name] * feature_parts[name] for name in weights)
        tactical_score = 0.03 * tactical_pct[i]
        score = core_score * 0.97 + tactical_score
        result.append({
            "boat": int(boat.boat),
            "racer": getattr(boat, "racer", None),
            "score": round(score, 5),
            "score_percent": round(score * 100, 1),
            "rideside_version": "independent_v1",
            "score_breakdown": {
                "rideside_features": feature_parts,
                "feature_weights": weights,
                "boaters_tactical": {
                    "weight": 0.03,
                    "raw_delta": round(tactical_raw[i], 2) if tactical_raw[i] is not None else None,
                    "available": tactical_raw[i] is not None,
                },
                "exhibition_available": raw(boat, "exhibition_time") is not None,
                "start_timing_available": raw(boat, "start_timing") is not None,
                "start_timing_foul": raw(boat, "start_timing") is not None and float(raw(boat, "start_timing")) < 0,
            },
        })
    return sorted(result, key=lambda item: (-item["score"], item["boat"]))


def rank_new_ai_boats(boats, boaters_events=None):
    """Independent KRESTIVA New AI scorer. Never consumes legacy/RIDE SIDE scores."""
    rows = list(boats)
    if len(rows) != 6:
        raise ValueError("新AIは6艇分の出走データが必要です")

    def raw(boat, name):
        value = getattr(boat, name, None)
        if name == "motor_win_rate" and (value is None or value == 0):
            value = getattr(boat, "motor_top2_rate", value)
        if name == "boat_win_rate" and (value is None or value == 0):
            value = getattr(boat, "boat_top2_rate", value)
        return value

    st_values = [
        (0.50 + abs(float(raw(b, "start_timing"))))
        if raw(b, "start_timing") is not None and float(raw(b, "start_timing")) < 0
        else raw(b, "start_timing") for b in rows
    ]
    # 85% independently computed race-form/exhibition core.
    core_weights = {
        "racer_win_rate": .16, "local_win_rate": .08,
        "motor_win_rate": .13, "boat_win_rate": .06,
        "national_top2_rate": .04, "national_top3_rate": .02,
        "local_top2_rate": .02, "local_top3_rate": .01,
        "motor_top3_rate": .02, "boat_top3_rate": .01,
        "course_win_rate": .08, "exhibition_time": .18, "start_timing": .17,
    }
    core_percentiles = {}
    for name in core_weights:
        values = st_values if name == "start_timing" else [raw(b, name) for b in rows]
        core_percentiles[name] = _percentile(
            values, higher_is_better=name not in ("exhibition_time", "start_timing")
        )
    core_total = sum(core_weights.values()) or 1.0
    core_weights = {k: v / core_total * .85 for k, v in core_weights.items()}

    # 10% official actual-entry-course history. Missing fields remain neutral;
    # no synthetic or inferred course-history values are introduced.
    course_fields = {
        "entry_course_top3_rate": (.05, True),
        "entry_course_average_st": (.03, False),
        "entry_course_start_order": (.02, False),
    }
    course_percentiles = {
        name: _percentile([getattr(b, name, None) for b in rows], higher_is_better=better)
        for name, (_, better) in course_fields.items()
    }

    # 5% BOATERS support: only measured event-vs-venue-average deltas.
    # Map each published method to its actual attacking boat; absent methods
    # contribute zero rather than a guessed probability.
    event_scores = {n: [] for n in range(1, 7)}
    for event in (boaters_events or []):
        if not isinstance(event, dict):
            continue
        try:
            boat = int(event.get("boat") or 0)
            probability = float(event.get("probability"))
            average = float(event.get("venue_average"))
            method = str(event.get("method") or "")
        except (TypeError, ValueError):
            continue
        if boat not in range(1, 7) or not 0 <= probability <= 100 or not 0 <= average <= 100:
            continue
        if "逃げ" not in method and "差し" not in method and "まくり" not in method:
            continue
        event_scores[boat].append(max(-20.0, min(20.0, probability - average)))
    boaters_raw = [
        (sum(event_scores[n]) / len(event_scores[n])) if event_scores[n] else None
        for n in range(1, 7)
    ]
    boaters_pct = _percentile(boaters_raw)

    scored = []
    for i, boat in enumerate(rows):
        breakdown = {}
        core = 0.0
        for name, weight in core_weights.items():
            pct = core_percentiles[name][i]
            core += weight * pct
            raw_value = raw(boat, name)
            breakdown[name] = {"percentile": round(pct, 5), "weight": round(weight, 5),
                               "available": (st_values[i] if name == "start_timing" else raw_value) is not None,
                               "raw": raw_value,
                               "foul": bool(name == "start_timing" and raw_value is not None and float(raw_value) < 0)}
        course = 0.0
        for name, (weight, _) in course_fields.items():
            pct = course_percentiles[name][i]
            course += weight * pct
            breakdown[name] = {"percentile": round(pct, 5), "weight": weight,
                               "available": getattr(boat, name, None) is not None}
        support = .05 * boaters_pct[i]
        breakdown["boaters_support"] = {
            "percentile": round(boaters_pct[i], 5), "weight": .05,
            "raw_delta": round(boaters_raw[i], 2) if boaters_raw[i] is not None else None,
            "available": boaters_raw[i] is not None,
        }
        score = core + course + support
        scored.append({
            "boat": int(boat.boat), "racer": getattr(boat, "racer", None),
            "score": round(score, 5), "score_percent": round(score * 100, 1),
            "new_ai_score": round(score, 5), "new_ai_version": "independent_v2",
            "score_breakdown": breakdown,
            "experimental_course_evidence": {
                "entry_course_top3_rate": getattr(boat, "entry_course_top3_rate", None),
                "entry_course_average_st": getattr(boat, "entry_course_average_st", None),
                "entry_course_start_order": getattr(boat, "entry_course_start_order", None),
                "source": "independent_new_ai_features",
                "verified_identity": bool(getattr(boat, "racer_number", None)),
                "racer_number": getattr(boat, "racer_number", None),
                "entry_course": getattr(boat, "course_number", None),
            },
        })
    return sorted(scored, key=lambda item: (-item["score"], item["boat"]))


def rank_krestiva_character_boats(boats, boaters_events=None):
    """KRESTIVA character model: a separate course-position and race-shape heuristic."""
    rows = list(boats)
    if len(rows) != 6:
        raise ValueError("KRESTIVAキャラクターAIは6艇分のデータが必要です")
    def val(b, name):
        v = getattr(b, name, None)
        if name == "motor_win_rate" and (v is None or v == 0):
            v = getattr(b, "motor_top2_rate", v)
        return v
    # Character model emphasizes start/exhibition, course position, and equipment.
    weights = {
        "start_timing": .27, "exhibition_time": .23, "course_number": .15,
        "motor_win_rate": .13, "racer_win_rate": .10, "course_win_rate": .07,
        "local_win_rate": .05,
    }
    pct = {}
    for name in weights:
        vals = [val(b, name) for b in rows]
        if name == "start_timing":
            vals = [(0.5 + abs(float(x))) if x is not None and float(x) < 0 else x for x in vals]
        pct[name] = _percentile(vals, higher_is_better=name not in ("start_timing", "exhibition_time", "course_number"))
    # Small tactical support, intentionally separate from the New AI's feature blend.
    support = {n: [] for n in range(1, 7)}
    for event in (boaters_events or []):
        if not isinstance(event, dict):
            continue
        try:
            n = int(event.get("boat") or 0)
            delta = float(event.get("probability")) - float(event.get("venue_average"))
            method = str(event.get("method") or "")
        except (TypeError, ValueError):
            continue
        if n in range(1, 7) and any(k in method for k in ("逃げ", "差し", "まくり")):
            support[n].append(max(-20.0, min(20.0, delta)))
    raw_support = [(sum(support[n])/len(support[n]) if support[n] else None) for n in range(1,7)]
    support_pct = _percentile(raw_support)
    result = []
    for i,b in enumerate(rows):
        parts = {name: round(pct[name][i],5) for name in weights}
        base = sum(weights[name] * parts[name] for name in weights)
        # 2% tactical input; missing BOATERS evidence is neutral and explicitly marked.
        tactical = .02 * support_pct[i]
        score = base * .98 + tactical
        result.append({"boat":int(b.boat),"racer":getattr(b,"racer",None),
            "score":round(score,5),"score_percent":round(score*100,1),
            "krestiva_character_version":"character_v1",
            "score_breakdown":{"character_features":parts,"boaters_support":{
                "weight":.02,"raw_delta":round(raw_support[i],2) if raw_support[i] is not None else None,
                "available":raw_support[i] is not None}}})
    return sorted(result,key=lambda x:(-x["score"],x["boat"]))
