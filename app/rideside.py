def right_axis(head: int) -> tuple[int, int]:
    if head not in range(1, 7):
        raise ValueError("head must be 1..6")
    return (head % 6 + 1, (head + 1) % 6 + 1)

def rideside_tickets(head: int) -> list[str]:
    """Generate the 14-ticket RIDE SIDE pattern for one head."""
    axis = right_axis(head)
    remaining = [n for n in range(1, 7) if n != head and n not in axis]
    tickets = set()
    for second in axis:
        for third in range(1, 7):
            if third != head and third != second:
                tickets.add(f"{head}-{second}-{third}")
    for second in remaining:
        for third in axis:
            if second != third:
                tickets.add(f"{head}-{second}-{third}")
    return sorted(tickets, key=lambda t: tuple(map(int, t.split("-"))))

def independent_rideside_tickets(ranking: list[dict], limit: int = 28) -> list[str]:
    """Select RIDE SIDE trifectas from all six independently scored boats."""
    scores = {}
    for row in ranking or []:
        try:
            boat = int(row.get("boat"))
            score = float(row.get("score"))
        except (TypeError, ValueError, AttributeError):
            continue
        if boat in range(1, 7):
            scores[boat] = score
    if len(scores) != 6:
        return []
    ranked = []
    for head in range(1, 7):
        for second in range(1, 7):
            if second == head:
                continue
            for third in range(1, 7):
                if third == head or third == second:
                    continue
                score = 0.50 * scores[head] + 0.30 * scores[second] + 0.20 * scores[third]
                ranked.append((score, f"{head}-{second}-{third}"))
    ranked.sort(key=lambda item: (-item[0], tuple(map(int, item[1].split("-")))))
    return [ticket for _, ticket in ranked[:max(1, min(int(limit), 120))]]


def candidate_tickets(heads: list[int]) -> list[str]:
    result = set()
    for head in heads:
        result.update(rideside_tickets(head))
    return sorted(result, key=lambda t: tuple(map(int, t.split("-"))))



def krestiva_character_tickets(ranking: list[dict], limit: int = 24) -> list[str]:
    """Build KRESTIVA tickets from character-specific role scores, not shared head templates."""
    rows = {}
    for item in ranking or []:
        try:
            boat = int(item.get("boat"))
            base = float(item.get("score"))
        except (TypeError, ValueError, AttributeError):
            continue
        if boat not in range(1, 7):
            continue
        parts = (item.get("score_breakdown") or {}).get("character_features") or {}
        def feature(name):
            try:
                return max(0.0, min(1.0, float(parts.get(name, 0.5))))
            except (TypeError, ValueError):
                return 0.5
        rows[boat] = {
            "base": base,
            "start": feature("start_timing"),
            "exhibition": feature("exhibition_time"),
            "course": feature("course_number"),
            "motor": feature("motor_win_rate"),
            "racer": feature("racer_win_rate"),
        }
    if len(rows) != 6:
        return []
    scored = []
    for head in range(1, 7):
        for second in range(1, 7):
            if second == head:
                continue
            for third in range(1, 7):
                if third == head or third == second:
                    continue
                h, s, t = rows[head], rows[second], rows[third]
                # KRESTIVA's character model evaluates each finishing role differently:
                # head = start/course shape; second = course/equipment; third = exhibition/equipment.
                head_fit = 0.48*h["base"] + 0.24*h["start"] + 0.18*h["course"] + 0.10*h["exhibition"]
                second_fit = 0.42*s["base"] + 0.24*s["course"] + 0.20*s["motor"] + 0.14*s["racer"]
                third_fit = 0.38*t["base"] + 0.26*t["exhibition"] + 0.22*t["motor"] + 0.14*t["racer"]
                score = 0.46*head_fit + 0.32*second_fit + 0.22*third_fit
                scored.append((score, f"{head}-{second}-{third}"))
    scored.sort(key=lambda item: (-item[0], tuple(map(int, item[1].split("-")))))
    return [ticket for _, ticket in scored[:max(1, min(int(limit), 120))]]
