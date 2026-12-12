"""Scratch-aware trifecta helpers.

BOATERS DOM snapshots can expose cells such as "3\n欠場". Only an
explicit boat-number + 欠場 label is treated as a scratch signal; generic
occurrences of 欠場 are not enough to identify a boat.
"""
from __future__ import annotations

import re
from typing import Iterable, Mapping


_SCRATCH_CELL_RE = re.compile(r"^\s*([1-6])\s*(?:\n\s*)+欠場\s*$")


def detect_scratched_boats(elements: Iterable[object]) -> list[int]:
    """Return unique boat numbers explicitly paired with 欠場 in DOM cell text."""
    scratched: set[int] = set()
    for element in elements:
        if isinstance(element, Mapping):
            raw = element.get("text", "")
        else:
            raw = element
        match = _SCRATCH_CELL_RE.match(str(raw or ""))
        if match:
            scratched.add(int(match.group(1)))
    return sorted(scratched)


def ticket_contains_scratched_boat(ticket: str, scratched_boats: Iterable[int]) -> bool:
    """Check a normalized trifecta ticket (for example '1-2-3')."""
    scratched = set(scratched_boats)
    parts = str(ticket).split("-")
    if len(parts) != 3 or any(not p.isdigit() for p in parts):
        raise ValueError(f"invalid trifecta ticket: {ticket!r}")
    boats = [int(p) for p in parts]
    if any(b not in range(1, 7) for b in boats) or len(set(boats)) != 3:
        raise ValueError(f"invalid trifecta ticket: {ticket!r}")
    return any(b in scratched for b in boats)


def filter_scratched_tickets(
    odds: Mapping[str, float], scratched_boats: Iterable[int]
) -> dict[str, float]:
    """Keep only valid priced tickets that do not include a scratched boat."""
    scratched = set(scratched_boats)
    if any(b not in range(1, 7) for b in scratched):
        raise ValueError("scratched boat numbers must be from 1 through 6")
    return {
        ticket: float(price)
        for ticket, price in odds.items()
        if not ticket_contains_scratched_boat(ticket, scratched)
    }
