def combined_odds(odds: dict[str, float]) -> float:
    """Combined decimal odds for mutually exclusive outcomes."""
    if not odds:
        raise ValueError("at least one priced ticket is required")
    values = list(odds.values())
    if any(not isinstance(v, (int, float)) or v <= 1 for v in values):
        raise ValueError("every decimal odds value must be greater than 1")
    return 1.0 / sum(1.0 / float(v) for v in values)

def priced_tickets(candidates: list[str], odds: dict[str, float]) -> dict[str, float]:
    return {ticket: float(odds[ticket]) for ticket in candidates if ticket in odds}
