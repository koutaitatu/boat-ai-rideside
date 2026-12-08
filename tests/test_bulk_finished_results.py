import pytest

from app.providers.boatrace_openapi import BoatRaceOpenAPIProvider


class _DB:
    def __init__(self):
        self.evaluated = set()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=()):
        class _Result:
            def __init__(self, row):
                self.row = row

            def fetchone(self):
                return self.row

        key = (params[0], params[1], params[2])
        return _Result((1,) if key in self.evaluated else None)


@pytest.mark.asyncio
async def test_import_finished_results_saves_all_published_races_and_counts_evaluations():
    provider = object.__new__(BoatRaceOpenAPIProvider)
    provider._db_available = True
    provider._load_results_payload = _load_payload
    provider._save_race_result = lambda date, venue, race, data: True
    provider._extract_actual_order = lambda data: [1, 2, 3]
    db = _DB()
    db.evaluated.add(("20261208", "14", 1))
    provider._db_connect = lambda: db

    result = await provider.import_finished_results("20261208")

    assert result["saved_races"] == 2
    assert result["venues_with_results"] == 2
    assert result["evaluated_predictions"] == 1
    assert result["skipped_or_unavailable"] == 1


async def _load_payload(date):
    return {
        "programs": {
            "stadiums": {
                "14": {"races": {
                    "1": {"result": {"result": {"payouts": {}}}},
                    "2": {"result": None},
                }},
                "15": {"races": {
                    "3": {"result": {"result": {"payouts": {}}}},
                }},
                "99": {"races": {"1": {"result": {"result": {}}}}},
            }
        }
    }


@pytest.mark.asyncio
async def test_import_finished_results_rejects_future_dates():
    provider = object.__new__(BoatRaceOpenAPIProvider)
    provider._db_available = True
    with pytest.raises(Exception):
        await provider.import_finished_results("29991231")
