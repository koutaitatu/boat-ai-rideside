import pytest

from app.providers.boatrace_openapi import parse_race_payload


def sample_payload():
    racers = {
        str(i): {
            "name": f"選手{i}",
            "national_win_rate": 6.0 + i / 10,
            "motor_top_2_percent": 35.0 + i,
            "local_win_rate": 7.0,
        }
        for i in range(1, 7)
    }
    preview_racers = {
        str(i): {"exhibition_time": 6.80 + i / 100, "start_timing": 0.10 + i / 100}
        for i in range(1, 7)
    }
    return {
        "programs": {
            "stadiums": {
                "15": {
                    "races": {
                        "10": {
                            "racers": racers,
                            "preview": {"racers": preview_racers},
                            # Result payouts are not live odds and must never be imported.
                            "result": {
                                "racers": {"1": {"place_number": 1}},
                                "payouts": {"trifecta": [{"combination": "1-2-3", "amount": 1000}]},
                            },
                        }
                    }
                }
            }
        }
    }


def test_parse_documented_v1_fields_without_using_result_payouts():
    race, odds = parse_race_payload(sample_payload(), 15, 10)
    assert len(race.boats) == 6
    assert race.boats[0].racer == "選手1"
    assert race.boats[0].racer_win_rate == pytest.approx(6.1)
    assert race.boats[0].motor_win_rate == pytest.approx(36.0)
    assert race.boats[0].exhibition_time == pytest.approx(6.81)
    assert race.boats[0].start_timing == pytest.approx(0.11)
    assert race.boats[0].course_win_rate == 0
    assert odds == {}


def test_missing_preview_is_allowed_but_missing_boat_is_rejected():
    payload = sample_payload()
    race_data = payload["programs"]["stadiums"]["15"]["races"]["10"]
    race_data["preview"] = None
    race, odds = parse_race_payload(payload, 15, 10)
    assert race.boats[0].exhibition_time is None
    assert race.boats[0].start_timing is None
    assert odds == {}

    del race_data["racers"]["6"]
    from app.providers.base import ProviderNotConfigured
    with pytest.raises(ProviderNotConfigured):
        parse_race_payload(payload, 15, 10)
