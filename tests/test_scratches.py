import pytest

from app.scratches import (
    detect_scratched_boats,
    filter_scratched_tickets,
    ticket_contains_scratched_boat,
)


def test_detects_unique_boats_from_boaters_dom_cell_text():
    cells = [
        {"text": "3\n\n欠場"},
        {"text": "4\n欠場"},
        {"text": "3\n欠場"},
        {"text": "欠場"},
        {"text": "2\n\n12.4"},
    ]
    assert detect_scratched_boats(cells) == [3, 4]


def test_filters_every_ticket_containing_scratched_boat():
    odds = {"1-2-3": 4.2, "1-4-5": 9.8, "2-5-6": 20.1}
    assert filter_scratched_tickets(odds, [3, 4]) == {"2-5-6": 20.1}


def test_ticket_validation():
    assert ticket_contains_scratched_boat("1-2-3", [2])
    assert not ticket_contains_scratched_boat("1-3-5", [2])
    with pytest.raises(ValueError):
        ticket_contains_scratched_boat("1-1-3", [1])


def test_rejects_invalid_scratched_boat_number():
    with pytest.raises(ValueError):
        filter_scratched_tickets({"1-2-3": 4.2}, [7])
