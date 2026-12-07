def rank_boats(boats):
    """Provisional heuristic only; weights require historical calibration."""
    scored = []
    for b in boats:
        ex = b.exhibition_time
        st = b.start_timing
        score = (
            0.30 * b.racer_win_rate
            + 0.25 * b.motor_win_rate
            + 0.20 * b.course_win_rate
            + (0.15 / ex if ex else 0)
            + (0.10 / max(abs(st), 0.01) if st is not None else 0)
        )
        scored.append({"boat": b.boat, "racer": b.racer, "score": round(score, 5)})
    return sorted(scored, key=lambda x: x["score"], reverse=True)
