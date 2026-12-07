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

def candidate_tickets(heads: list[int]) -> list[str]:
    result = set()
    for head in heads:
        result.update(rideside_tickets(head))
    return sorted(result, key=lambda t: tuple(map(int, t.split("-"))))
