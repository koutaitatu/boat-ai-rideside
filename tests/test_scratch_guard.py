from app.main import _official_scratch_snapshot_payload, _official_scratched_boats, _official_scratched_boats_from_snapshot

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


def test_official_scratch_database_read_error_is_unknown(monkeypatch):
    def fail_read(*args, **kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr("app.main.provider.get_odds_snapshot", fail_read)
    assert _official_scratched_boats("20261231", 4, 5) is None


def test_official_scratch_missing_snapshot_is_unknown(monkeypatch):
    monkeypatch.setattr("app.main.provider.get_odds_snapshot", lambda *args, **kwargs: None)
    assert _official_scratched_boats("20261231", 4, 5) is None


def test_official_scratch_verified_snapshot_returns_empty_list(monkeypatch):
    monkeypatch.setattr(
        "app.main.provider.get_odds_snapshot",
        lambda *args, **kwargs: {"live_scratched_boats": [], "closing_scratched_boats": []},
    )
    assert _official_scratched_boats("20261231", 4, 5) == []


def test_snapshot_payload_accepts_postgres_jsonb_dict():
    payload = {"live_scratched_boats": [2]}
    assert _official_scratch_snapshot_payload(payload) is payload


def test_snapshot_payload_accepts_serialized_json():
    assert _official_scratch_snapshot_payload('{"live_scratched_boats": [5]}') == {
        "live_scratched_boats": [5]
    }


def test_snapshot_payload_rejects_missing_or_malformed_values():
    assert _official_scratch_snapshot_payload(None) is None
    assert _official_scratch_snapshot_payload("") is None
    assert _official_scratch_snapshot_payload("not-json") is None
    assert _official_scratch_snapshot_payload("[]") is None
