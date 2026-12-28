import itertools
import json
import sqlite3

from app.providers.boatrace_openapi import BoatRaceOpenAPIProvider


def test_simulation_5000_aggregates_saved_tickets_for_automatic_results():
    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE race_predictions (
            race_date TEXT, venue_code TEXT, race_no INTEGER,
            predicted_tickets_json TEXT
        );
        CREATE TABLE race_evaluations (
            race_date TEXT, venue_code TEXT, race_no INTEGER,
            actual_order_json TEXT
        );
        CREATE TABLE race_results (
            race_date TEXT, venue_code TEXT, race_no INTEGER,
            result_json TEXT
        );
    """)
    tickets = ["-".join(map(str, item)) for item in itertools.islice(itertools.permutations(range(1, 7), 3), 28)]
    winning = tickets[0]
    losing_order = next(
        "-".join(map(str, item))
        for item in itertools.permutations(range(1, 7), 3)
        if "-".join(map(str, item)) not in tickets
    )

    db.execute(
        "INSERT INTO race_predictions VALUES (?,?,?,?)",
        ("20261214", "1", 1, json.dumps(tickets)),
    )
    db.execute(
        "INSERT INTO race_evaluations VALUES (?,?,?,?)",
        ("20261214", "1", 1, json.dumps([int(x) for x in winning.split("-")])),
    )
    db.execute(
        "INSERT INTO race_results VALUES (?,?,?,?)",
        ("20261214", "1", 1, json.dumps({
            "finish_order": [int(x) for x in winning.split("-")],
            "payouts": {"trifecta": [{"combination": winning, "payout": 1800}]},
        })),
    )

    db.execute(
        "INSERT INTO race_predictions VALUES (?,?,?,?)",
        ("20261214", "1", 2, json.dumps(tickets)),
    )
    db.execute(
        "INSERT INTO race_evaluations VALUES (?,?,?,?)",
        ("20261214", "1", 2, json.dumps([int(x) for x in losing_order.split("-")])),
    )
    db.execute(
        "INSERT INTO race_results VALUES (?,?,?,?)",
        ("20261214", "1", 2, json.dumps({
            "finish_order": [int(x) for x in losing_order.split("-")],
            "payouts": {"trifecta": [{"combination": losing_order, "payout": 2400}]},
        })),
    )
    db.commit()

    provider = BoatRaceOpenAPIProvider.__new__(BoatRaceOpenAPIProvider)
    provider._db_available = True
    provider._db_connect = lambda: db

    result = provider.get_simulation_5000_performance()

    assert result["enabled"] is True
    assert result["simulated_races"] == 2
    assert result["hits"] == 1
    assert result["misses"] == 1
    assert result["stake"] == 10000
    # 5,000 yen / 28 tickets gives 200 yen to the first ticket.
    assert result["payout"] == 3600
    assert result["net"] == -6400
    assert result["roi"] == 36.0
    assert result["hit_rate"] == 50.0
    assert result["evaluated_without_simulation"] == 0
