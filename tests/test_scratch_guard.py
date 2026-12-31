from app.main import _official_scratched_boats_from_snapshot


def test_official_scratch_snapshot_returns_valid_unique_boat_numbers():
    snapshot = {
        "live_scratched_boats": [2, "5", 2, 0, 7, "invalid"],
        "closing_scratched_boats": [5],
        "scratched_boats": None,
    }
    assert _official_scratched_boats_from_snapshot(snapshot) == [2, 5]


def test_official_scratch_snapshot_accepts_generic_scratch_field():
    assert _official_scratched_boats_from_snapshot({"scratched_boats": ["3"]}) == [3]


def test_official_scratch_snapshot_ignores_missing_or_malformed_metadata():
    assert _official_scratched_boats_from_snapshot(None) == []
    assert _official_scratched_boats_from_snapshot({"live_scratched_boats": "2"}) == []
    assert _official_scratched_boats_from_snapshot({"live_scratched_boats": [None, "x", 8]}) == []
