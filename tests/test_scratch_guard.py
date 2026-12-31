from app.main import _official_scratched_boats_from_snapshot

# Safety contract: unknown official scratch status must never be treated as clear.


def test_official_scratch_snapshot_returns_valid_unique_boat_numbers():
    snapshot = {
        "live_scratched_boats": [2, "5", 2],
        "closing_scratched_boats": [5],
        "scratched_boats": [],
    }
    assert _official_scratched_boats_from_snapshot(snapshot) == [2, 5]


def test_official_scratch_snapshot_with_verified_empty_lists_is_no_scratch():
    assert _official_scratched_boats_from_snapshot({
        "live_scratched_boats": [],
        "closing_scratched_boats": [],
    }) == []


def test_official_scratch_snapshot_missing_or_malformed_metadata_is_unknown():
    assert _official_scratched_boats_from_snapshot(None) is None
    assert _official_scratched_boats_from_snapshot({}) is None
    assert _official_scratched_boats_from_snapshot({"live_scratched_boats": "2"}) is None
    assert _official_scratched_boats_from_snapshot({"live_scratched_boats": [None]}) is None
    assert _official_scratched_boats_from_snapshot({"live_scratched_boats": [8]}) is None
