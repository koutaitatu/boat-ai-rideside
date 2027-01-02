import pytest

from datetime import date

from app.providers.boatrace_openapi import BOATERS_SLUGS, BoatRaceOpenAPIProvider, _BoatersTableParser, aggregate_racer_history, parse_race_payload


def sample_payload():
    racers = {
        str(i): {
            "name": f"選手{i}",
            "national_win_rate": 6.0 + i / 10,
            "motor_top_2_percent": 35.0 + i,
            "national_top_2_percent": 40.0 + i,
            "national_top_3_percent": 60.0 + i,
            "local_win_rate": 7.0,
            "local_top_2_percent": 30.0 + i,
            "local_top_3_percent": 50.0 + i,
            "motor_top_3_percent": 55.0 + i,
            "boat_top_2_percent": 25.0 + i,
            "boat_top_3_percent": 45.0 + i,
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
    assert race.boats[0].national_top2_rate == pytest.approx(41.0)
    assert race.boats[0].national_top3_rate == pytest.approx(61.0)
    assert race.boats[0].local_top2_rate == pytest.approx(31.0)
    assert race.boats[0].local_top3_rate == pytest.approx(51.0)
    assert race.boats[0].motor_top2_rate == pytest.approx(36.0)
    assert race.boats[0].motor_top3_rate == pytest.approx(56.0)
    assert race.boats[0].boat_top2_rate == pytest.approx(26.0)
    assert race.boats[0].boat_top3_rate == pytest.approx(46.0)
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


def test_aggregate_racer_history_counts_accidents_as_starts_not_podiums():
    rows = [
        {"date": date(2026, 12, 7), "place": 1, "venue": "15", "lane": "01"},
        {"date": date(2026, 12, 6), "place": 2, "venue": "15", "lane": "1"},
        {"date": date(2026, 12, 5), "place": "F", "venue": "07", "lane": "2"},
        {"date": date(2026, 10, 1), "place": 4, "venue": "15", "lane": "1"},
    ]

    result = aggregate_racer_history(rows, 1234, 15, "20261208")

    assert result["recent10"]["starts"] == 4
    assert result["recent10"]["win_rate"] == 25.0
    assert result["recent10"]["top2_rate"] == 50.0
    assert result["recent10"]["top3_rate"] == 50.0
    assert result["local_6m"]["starts"] == 3
    assert result["lane_6m"]["1"]["starts"] == 3
    assert result["lane_6m"]["2"]["starts"] == 1


def test_aggregate_racer_history_returns_null_rates_for_empty_groups():
    result = aggregate_racer_history([], 1234, 15, "20261208")

    assert result["recent10"] == {
        "starts": 0, "win_rate": None, "top2_rate": None, "top3_rate": None
    }
    assert result["as_of"] is None
    assert result["local_6m"]["starts"] == 0



def test_boaters_entry_statistics_parses_racer_card_text_layout():
    parser = _BoatersTableParser()
    names = ["渡邉 雄朗", "岩田 凌", "田頭 虎親", "原村 拓也", "津留 浩一郎", "西村 仁吾"]
    rows = []
    for lane, name in enumerate(names, 1):
        rows.append(
            f"<div>{lane} Image {name} A1 40歳 52.0 kg "
            f"6.25 47.1 % 64.7 % 5.11 44.4 % 55.6 % "
            f"No.84 19.9 % 41.1 % No.51 42.0 % 59.4 %</div>"
        )
    parser.feed("".join(rows))
    data = parser.entry_statistics(names)

    assert len(data) == 6
    assert data["1"]["national_top2_rate"] == pytest.approx(47.1)
    assert data["1"]["national_top3_rate"] == pytest.approx(64.7)
    assert data["1"]["local_top2_rate"] == pytest.approx(44.4)
    assert data["1"]["motor_top2_rate"] == pytest.approx(19.9)
    assert data["1"]["boat_top3_rate"] == pytest.approx(59.4)



def test_official_boatrace_racelist_entry_statistics():
    parser = _BoatersTableParser()
    parser.feed("""
    <table>
      <tr>
        <td>1</td>
        <td>4748 / A1 渡邉 雄朗 40歳 52.0kg</td>
        <td>F0 L0 0.16</td>
        <td>6.25 47.06 64.71</td>
        <td>5.11 44.44 55.56</td>
        <td>84 19.86 41.10</td>
        <td>51 42.03 59.42</td>
      </tr>
    </table>
    """)
    data = parser.official_entry_statistics()

    assert data["1"]["national_top2_rate"] == pytest.approx(47.06)
    assert data["1"]["national_top3_rate"] == pytest.approx(64.71)
    assert data["1"]["local_top2_rate"] == pytest.approx(44.44)
    assert data["1"]["local_top3_rate"] == pytest.approx(55.56)
    assert data["1"]["motor_top2_rate"] == pytest.approx(19.86)
    assert data["1"]["motor_top3_rate"] == pytest.approx(41.10)
    assert data["1"]["boat_top2_rate"] == pytest.approx(42.03)
    assert data["1"]["boat_top3_rate"] == pytest.approx(59.42)



def test_boaters_preview_parses_mobile_racer_cards_and_start_graphic():
    parser = _BoatersTableParser()
    names = ["齋藤 真之", "金山 立樹", "森 智哉", "柳内 敬太", "米丸 乃絵", "知念 侑奈"]
    parts = [
        "<div>直前情報</div>",
        "<div>枠 レーサー 調整重量 体重 展示タイム チルト プロペラ</div>",
    ]
    times = ["6.90", "6.92", "7.10", "6.97", "6.94", "6.93"]
    weights = ["53.8", "52.0", "52.0", "52.1", "47.0", "47.0"]
    tilts = ["0.0", "0.0", "-0.5", "0.0", "0.0", "0.0"]
    for lane, name in enumerate(names):
        parts.append(
            f"<div>{lane + 1} {name} B1 - {weights[lane]} kg "
            f"{times[lane]} {tilts[lane]} -</div>"
        )
    parts.extend([
        "<div>スタート展示</div>",
        "<div>枠</div><div>並び</div><div>ST</div>",
        "<div>.15</div><div>.01</div><div>.02</div>",
        "<div>F.06</div><div>.09</div><div>.12</div>",
    ])
    parser.feed("".join(parts))
    data = parser.preview_fields(racer_names=names)

    assert len(data) == 6
    assert [data[str(i)]["exhibition_time"] for i in range(1, 7)] == pytest.approx(
        [6.90, 6.92, 7.10, 6.97, 6.94, 6.93]
    )
    assert [data[str(i)]["weight"] for i in range(1, 7)] == pytest.approx(
        [53.8, 52.0, 52.0, 52.1, 47.0, 47.0]
    )
    assert [data[str(i)]["start_timing"] for i in range(1, 7)] == pytest.approx(
        [0.15, 0.01, 0.02, -0.06, 0.09, 0.12]
    )



def test_boaters_preview_parses_combined_st_text_and_image_alt_without_shifting_lanes():
    parser = _BoatersTableParser()
    parser.feed('<div>スタート展示</div><div>ST .15 .01 .02 F.06 .09 .12</div>')
    data = parser.preview_fields()
    assert [data[str(i)]["start_timing"] for i in range(1, 7)] == pytest.approx(
        [0.15, 0.01, 0.02, -0.06, 0.09, 0.12]
    )

    image_parser = _BoatersTableParser()
    image_parser.feed('<div>スタート展示</div><div><img alt="ST .15 .01 .02 F.06 .09 .12"></div>')
    image_data = image_parser.preview_fields()
    assert [image_data[str(i)]["start_timing"] for i in range(1, 7)] == pytest.approx(
        [0.15, 0.01, 0.02, -0.06, 0.09, 0.12]
    )

    incomplete_parser = _BoatersTableParser()
    incomplete_parser.feed('<div>スタート展示</div><div>ST .15 .01 .02 F.06 .09</div>')
    incomplete_data = incomplete_parser.preview_fields()
    assert not any(item.get("start_timing") is not None for item in incomplete_data.values())


def test_boaters_preview_has_unique_routes_for_all_24_venues():
    assert set(BOATERS_SLUGS) == set(range(1, 25))
    assert len(set(BOATERS_SLUGS.values())) == 24
    assert BOATERS_SLUGS[20] == "wakamatsu"
    assert BOATERS_SLUGS[24] == "omura"


def test_complete_combined_odds_requires_every_ticket_and_uses_reciprocal_sum():
    from app.providers.boatrace_openapi import _complete_combined_odds

    tickets = ["1-2-3", "1-3-2"]
    assert _complete_combined_odds(tickets, {"1-2-3": 2.0, "1-3-2": 4.0}) == pytest.approx(1.3333)
    assert _complete_combined_odds(tickets, {"1-2-3": 2.0}) is None
    assert _complete_combined_odds(tickets, {"1-2-3": 0.8, "1-3-2": 4.0}) is None



def test_official_racer_profile_parses_available_season_and_course_metrics(monkeypatch):
    """A normal official profile with numeric history must not be classified as unparsed."""
    import asyncio
    from app.providers import boatrace_openapi as provider_module
    from app.providers.boatrace_openapi import BoatRaceOpenAPIProvider

    season_html = """
    <html><h1>テスト 選手（期別成績）</h1><div>
    集計期間：2025/11/01-2026/04/30
    勝率 6.25 2連対率 45.0% 3連対率 65.0%
    出走回数 100回 優出回数 3回 優勝回数 1回
    平均スタートタイミング 0.15 フライング回数 0回 能力指数 55
    </div></html>
    """
    course_html = """
    <html><div>
    コース別進入率 1 20.0% 2 18.0% 3 17.0% 4 16.0% 5 15.0% 6 14.0%
    コース別3連対率 1 80.0% 2 70.0% 3 60.0% 4 50.0% 5 40.0% 6 30.0%
    コース別平均スタートタイミング 1 0.12 2 0.14 3 0.15 4 0.16 5 0.17 6 0.18
    コース別スタート順 1 2.0 2 3.0 3 3.5 4 4.0 5 4.5 6 5.0
    </div></html>
    """

    class FakeResponse:
        def __init__(self, html):
            self.content = html.encode("utf-8")
            self.headers = {"content-type": "text/html; charset=utf-8"}

        def raise_for_status(self):
            return None

    class FakeClient:
        def __init__(self, responses):
            self.responses = responses

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url):
            if "boaters-boatrace.com" in url:
                raise RuntimeError("BOATERS unavailable in isolated test")
            return FakeResponse(self.responses.pop(0))

    responses = [season_html, course_html]

    def fake_client(*args, **kwargs):
        return FakeClient(responses)

    monkeypatch.setattr(provider_module.httpx, "AsyncClient", fake_client)
    provider = BoatRaceOpenAPIProvider()

    result = asyncio.run(provider.get_official_racer_profile(9998))

    assert result["season"]["data_status"] == "available"
    assert result["season"]["win_rate"] == "6.25"
    assert result["season"]["top2_rate"] == "45.0"
    assert result["season"]["top3_rate"] == "65.0"
    assert result["season"]["starts"] == "100"
    assert result["season"]["average_st"] == "0.15"
    assert result["season"]["ability"] == "55"
    assert result["course"]["1"]["entry_rate"] == "20.0%"
    assert result["course"]["1"]["top3_rate"] == "80.0%"
    assert result["course"]["1"]["average_st"] == "0.12"
    assert result["course"]["1"]["start_order"] == "2.0"



def test_model_prediction_preserve_existing_is_atomic_first_write_wins(tmp_path, monkeypatch):
    """A later refresh must not rewrite the original model forecast for a race."""
    from app.providers.boatrace_openapi import BoatRaceOpenAPIProvider
    import json

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("BOAT_AI_DB_PATH", str(tmp_path / "model_predictions.sqlite3"))
    provider = BoatRaceOpenAPIProvider()
    assert provider._db_available is True

    ranking_first = [{"boat": i, "score": 1.0 - i / 10} for i in range(1, 7)]
    ranking_later = [{"boat": 7 - i, "score": 1.0 - i / 10} for i in range(1, 7)]
    assert provider.save_model_race_prediction(
        "20261226", "15", 9, "legacy_ai", [1, 2], ranking_first,
        ["1-2-3"], None, "first_snapshot", preserve_existing=True
    )
    assert provider.save_model_race_prediction(
        "20261226", "15", 9, "legacy_ai", [6, 5], ranking_later,
        ["6-5-4"], None, "later_refresh", preserve_existing=True
    )

    with provider._db_connect() as db:
        row = db.execute(
            "SELECT heads_json, ranking_json, tickets_json, source_label FROM model_race_predictions "
            "WHERE race_date=? AND venue_code=? AND race_no=? AND model_key=?",
            ("20261226", "15", 9, "legacy_ai")
        ).fetchone()
    assert json.loads(row[0]) == [1, 2]
    assert json.loads(row[1]) == ranking_first
    assert json.loads(row[2]) == ["1-2-3"]
    assert row[3] == "first_snapshot"



def test_four_model_duel_uses_pre_result_auto_snapshots_and_native_ticket_counts(tmp_path, monkeypatch):
    """Exclude manual/late forecasts and keep KRESTIVA's native 24-ticket strategy."""
    import json
    from app.providers.boatrace_openapi import BoatRaceOpenAPIProvider

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("BOAT_AI_DB_PATH", str(tmp_path / "four_model_duel.sqlite3"))
    provider = BoatRaceOpenAPIProvider()
    assert provider._db_available is True

    actual = [1, 2, 3, 4, 5, 6]
    payout = {"payouts": {"trifecta": [{"combination": "1-2-3", "amount": 1000}]}}
    ranking = []
    for boat in range(1, 7):
        item = {"boat": boat, "score": 1.0 - (boat - 1) / 10}
        item["new_ai_version"] = "independent_v2"
        ranking.append(item)
    character_ranking = []
    for boat in range(1, 7):
        character_ranking.append({
            "boat": boat, "score": 1.0 - (boat - 1) / 10,
            "krestiva_character_version": "character_v1",
        })
    all_tickets = [
        f"{a}-{b}-{c}" for a in range(1, 7) for b in range(1, 7)
        for c in range(1, 7) if len({a, b, c}) == 3
    ]
    tickets_28 = ["1-2-3"] + [ticket for ticket in all_tickets if ticket != "1-2-3"][:27]
    tickets_24 = ["1-2-3"] + [ticket for ticket in all_tickets if ticket != "1-2-3"][:23]

    with provider._db_connect() as db:
        db.execute(
            "INSERT INTO race_results (race_date,venue_code,race_no,result_json,source,collected_at) "
            "VALUES (?,?,?,?,?,?)",
            ("20261226", "15", 9, json.dumps(payout), "test", "2026-12-26T20:00:00+09:00"),
        )
        db.execute(
            "INSERT INTO race_evaluations "
            "(race_date,venue_code,race_no,actual_order_json,head_hit,head_candidate_hit,rideside_hit,evaluated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("20261226", "15", 9, json.dumps(actual), 1, 1, 1, "2026-12-26T20:01:00+09:00"),
        )
        for model_key, model_ranking, tickets in [
            ("new_ai_v2", ranking, tickets_28),
            ("legacy_ai", ranking, tickets_28),
            ("rideside", ranking, tickets_28),
            ("krestiva_character", character_ranking, tickets_24),
        ]:
            db.execute(
                "INSERT INTO model_race_predictions "
                "(race_date,venue_code,race_no,model_key,heads_json,ranking_json,tickets_json,combined_odds,source_label,saved_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("20261226", "15", 9, model_key, "[1,2]", json.dumps(model_ranking),
                 json.dumps(tickets), None, "auto_test", "2026-12-26T19:00:00+09:00"),
            )
        # A manual snapshot created after result import must not enter the clean comparison.
        db.execute(
            "INSERT INTO race_results (race_date,venue_code,race_no,result_json,source,collected_at) "
            "VALUES (?,?,?,?,?,?)",
            ("20261226", "15", 10, json.dumps(payout), "test", "2026-12-26T20:00:00+09:00"),
        )
        db.execute(
            "INSERT INTO race_evaluations "
            "(race_date,venue_code,race_no,actual_order_json,head_hit,head_candidate_hit,rideside_hit,evaluated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("20261226", "15", 10, json.dumps(actual), 1, 1, 1, "2026-12-26T20:01:00+09:00"),
        )
        for model_key, model_ranking, tickets in [
            ("new_ai_v2", ranking, tickets_28),
            ("legacy_ai", ranking, tickets_28),
            ("rideside", ranking, tickets_28),
            ("krestiva_character", character_ranking, tickets_24),
        ]:
            db.execute(
                "INSERT INTO model_race_predictions "
                "(race_date,venue_code,race_no,model_key,heads_json,ranking_json,tickets_json,combined_odds,source_label,saved_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("20261226", "15", 10, model_key, "[1,2]", json.dumps(model_ranking),
                 json.dumps(tickets), None, "manual_test", "2026-12-26T20:30:00+09:00"),
            )

    result = provider._get_four_model_duel_extension("20261226", "20261226")
    assert result["four_model_comparison"]["evaluated_races"] == 1
    simulation = result["four_model_ticket_simulation"]
    assert simulation["evaluated_races"] == 1
    assert simulation["models"]["new_ai_v2"]["stake"] == 5000
    assert simulation["models"]["krestiva_character"]["stake"] == 5000
    assert simulation["ticket_count_by_model"]["krestiva_character"] == 24



def test_saved_prediction_result_evaluation_is_persisted_and_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("BOAT_AI_DB_PATH", str(tmp_path / "evaluation.sqlite3"))
    provider = BoatRaceOpenAPIProvider()

    with provider._db_connect() as db:
        db.execute(
            """INSERT INTO race_predictions
               (race_date,venue_code,race_no,heads_json,ranking_json,scenarios_json,
                predicted_tickets_json,feature_evidence_json,prediction_source,saved_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            ("20261227", "20", 1, "[1,2]", "[]", "{}", '["1-3-6"]',
             "{}", "auto", "2026-12-27T14:00:00+09:00"),
        )

    result = {
        "finish_order": [1, 3, 6],
        "racers": {
            "1": {"entry_number": 1, "place_number": 1},
            "3": {"entry_number": 3, "place_number": 2},
            "6": {"entry_number": 6, "place_number": 3},
        },
        "payouts": {"trifecta": [{"combination": "1-3-6", "amount": 1860}]},
    }

    assert provider._save_race_result("20261227", "20", 1, result) is True
    assert provider._save_race_result("20261227", "20", 1, result) is True

    with provider._db_connect() as db:
        rows = db.execute(
            """SELECT actual_order_json,head_hit,head_candidate_hit,rideside_hit
               FROM race_evaluations WHERE race_date=? AND venue_code=? AND race_no=?""",
            ("20261227", "20", 1),
        ).fetchall()

    assert len(rows) == 1
    assert rows[0] == ("[1, 3, 6]", 1, 1, 1)


def test_saved_prediction_result_evaluation_rejects_incomplete_result(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("BOAT_AI_DB_PATH", str(tmp_path / "incomplete.sqlite3"))
    provider = BoatRaceOpenAPIProvider()

    with provider._db_connect() as db:
        db.execute(
            """INSERT INTO race_predictions
               (race_date,venue_code,race_no,heads_json,ranking_json,scenarios_json,
                predicted_tickets_json,feature_evidence_json,prediction_source,saved_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            ("20261227", "20", 2, "[4,5]", "[]", "{}", '["4-5-1"]',
             "{}", "auto", "2026-12-27T14:00:00+09:00"),
        )

    assert provider._save_race_result(
        "20261227", "20", 2,
        {"racers": {"4": {"place_number": 1}}},
    ) is True
    with provider._db_connect() as db:
        count = db.execute(
            "SELECT COUNT(*) FROM race_evaluations WHERE race_date=? AND venue_code=? AND race_no=?",
            ("20261227", "20", 2),
        ).fetchone()[0]
    assert count == 0


def test_prediction_saves_report_cross_source_conflicts(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from app.providers.boatrace_openapi import BoatRaceOpenAPIProvider

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("BOAT_AI_DB_PATH", str(tmp_path / "prediction_rowcount.sqlite3"))
    provider = BoatRaceOpenAPIProvider()
    race = SimpleNamespace(race_date="20261231", venue=15, race_no=1)
    ranking = [{"boat": boat, "score": 1.0 - boat / 10} for boat in range(1, 7)]

    assert provider.save_race_prediction(race, ranking, {}, heads=[1], prediction_source="auto")
    assert not provider.save_race_prediction(race, ranking, {}, heads=[2], prediction_source="manual")
    assert provider.save_race_prediction(race, ranking, {}, heads=[3], prediction_source="auto")

    scenarios = {
        "escape": 0.8,
        "sashi": [{"boat": 2, "probability": 0.7}],
        "makuri": [{"boat": 3, "probability": 0.6}],
        "makuri_sashi": [{"boat": 4, "probability": 0.5}],
    }
    assert provider.save_scenario_predictions(race, scenarios, ranking, prediction_source="auto")
    assert not provider.save_scenario_predictions(race, scenarios, ranking, prediction_source="manual")
    assert provider.save_scenario_predictions(race, scenarios, ranking, prediction_source="auto")

def test_official_course_profile_target_refresh_is_coalesced_and_keeps_cache_on_failure(tmp_path, monkeypatch):
    """A partial fresh profile triggers one shared refresh; failures keep prior evidence."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from app.providers.boatrace_openapi import BoatRaceOpenAPIProvider
    import asyncio

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("BOAT_AI_DB_PATH", str(tmp_path / "course_refresh.sqlite3"))
    provider = BoatRaceOpenAPIProvider()
    partial = {
        "course_data_status": "available",
        "course": {
            "3": {
                "top3_rate": "60.0%",
                "average_st": None,
                "start_order": "3.5",
            }
        },
    }
    provider._official_racer_profile_cache[5392] = {
        "saved_at": datetime.now(ZoneInfo("Asia/Tokyo")),
        "data": partial,
    }

    calls = 0
    gate = asyncio.Event()

    async def fake_fetch(racer_number, force_refresh=False):
        nonlocal calls
        calls += 1
        assert racer_number == 5392
        assert force_refresh is True
        await gate.wait()
        return partial

    monkeypatch.setattr(provider, "get_official_racer_profile", fake_fetch)

    async def run():
        first = asyncio.create_task(provider.get_official_racer_profile_for_course(5392, 3))
        second = asyncio.create_task(provider.get_official_racer_profile_for_course(5392, 3))
        await asyncio.sleep(0)
        gate.set()
        return await asyncio.gather(first, second)

    results = asyncio.run(run())
    assert calls == 1
    assert results == [partial, partial]
    assert provider._official_racer_profile_cache[5392]["data"] is partial

    async def fail_fetch(racer_number, force_refresh=False):
        raise RuntimeError("official site unavailable")

    monkeypatch.setattr(provider, "get_official_racer_profile", fail_fetch)
    try:
        asyncio.run(provider.get_official_racer_profile_for_course(5392, 3))
    except RuntimeError:
        pass
    else:
        raise AssertionError("refresh failure should remain visible to caller")
    assert provider._official_racer_profile_cache[5392]["data"] is partial


def test_official_course_profile_target_refresh_skips_complete_fresh_cache(tmp_path, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from app.providers.boatrace_openapi import BoatRaceOpenAPIProvider
    import asyncio

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("BOAT_AI_DB_PATH", str(tmp_path / "course_cache_complete.sqlite3"))
    provider = BoatRaceOpenAPIProvider()
    complete = {
        "course": {
            "3": {
                "top3_rate": "60.0%",
                "average_st": "0.15",
                "start_order": "3.5",
            }
        }
    }
    provider._official_racer_profile_cache[5392] = {
        "saved_at": datetime.now(ZoneInfo("Asia/Tokyo")),
        "data": complete,
    }

    async def unexpected_fetch(*args, **kwargs):
        raise AssertionError("complete fresh cache must not refresh")

    monkeypatch.setattr(provider, "get_official_racer_profile", unexpected_fetch)
    assert asyncio.run(provider.get_official_racer_profile_for_course(5392, 3)) is complete

def test_official_course_profile_marks_explicit_entry_lane_dashes_as_no_starts(tmp_path, monkeypatch):
    """A single lane with four official dashes is no-history, not racer-wide no-history."""
    import asyncio
    from app.providers import boatrace_openapi as provider_module
    from app.providers.boatrace_openapi import BoatRaceOpenAPIProvider

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("BOAT_AI_DB_PATH", str(tmp_path / "course_lane_no_starts.sqlite3"))

    season_html = """
    <html><div>
    勝率 6.25 2連対率 45.0% 3連対率 65.0%
    出走回数 100回 優出回数 3回 優勝回数 1回
    平均スタートタイミング 0.15 フライング回数 0回 能力指数 55
    </div></html>
    """
    course_html = """
    <html><div>
    コース別進入率 1 20.0% 2 18.0% 3 - 4 16.0% 5 15.0% 6 14.0%
    コース別3連対率 1 80.0% 2 70.0% 3 - 4 50.0% 5 40.0% 6 30.0%
    コース別平均スタートタイミング 1 0.12 2 0.14 3 - 4 0.16 5 0.17 6 0.18
    コース別スタート順 1 2.0 2 3.0 3 - 4 4.0 5 4.5 6 5.0
    </div></html>
    """

    class FakeResponse:
        def __init__(self, html):
            self.content = html.encode("utf-8")
            self.headers = {"content-type": "text/html; charset=utf-8"}

        def raise_for_status(self):
            return None

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url):
            return FakeResponse(course_html if "/course?" in url else season_html)

    monkeypatch.setattr(provider_module.httpx, "AsyncClient", lambda *args, **kwargs: FakeClient())
    profile = asyncio.run(BoatRaceOpenAPIProvider().get_official_racer_profile(5431))

    assert profile["course_data_status"] == "available"
    assert profile["course"]["3"]["data_status"] == "no_starts"
    assert profile["course"]["3"]["field_status"] == {
        "entry_rate": "explicit_no_data",
        "top3_rate": "explicit_no_data",
        "average_st": "explicit_no_data",
        "start_order": "explicit_no_data",
    }
    assert profile["course"]["2"]["data_status"] == "available"

def test_results_feed_fallback_logs_missing_race_result(tmp_path, monkeypatch, caplog):
    import asyncio
    import logging

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("BOAT_AI_DB_PATH", str(tmp_path / "results_feed_missing.sqlite3"))
    provider = BoatRaceOpenAPIProvider()

    async def missing_payload(_race_date):
        return {"programs": {"stadiums": {"15": {"races": {"9": {"result": {}}}}}}}

    monkeypatch.setattr(provider, "_load_results_payload", missing_payload)
    with caplog.at_level(logging.INFO, logger="boat_ai.odds_storage"):
        result = asyncio.run(provider._get_official_result_api_payout_fallback("20270102", 15, 9))

    assert result is None
    assert "RESULTS_FEED_RACE_CHECK" in caplog.text
    assert "outcome=result_missing" in caplog.text


def test_results_feed_fallback_logs_present_result_and_returns_source(tmp_path, monkeypatch, caplog):
    import asyncio
    import logging

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("BOAT_AI_DB_PATH", str(tmp_path / "results_feed_present.sqlite3"))
    provider = BoatRaceOpenAPIProvider()
    result_data = {
        "racers": {
            "1": {"entry_number": 1, "place_number": 1},
            "2": {"entry_number": 2, "place_number": 2},
            "3": {"entry_number": 3, "place_number": 3},
            "4": {"entry_number": 4, "place_number": 4},
            "5": {"entry_number": 5, "place_number": 5},
            "6": {"entry_number": 6, "place_number": 6},
        },
        "payouts": {
            "trifecta": [{"combination": "1-2-3", "amount": 1230}],
        },
    }

    async def present_payload(_race_date):
        return {"programs": {"stadiums": {"15": {"races": {"9": {"result": result_data}}}}}}

    monkeypatch.setattr(provider, "_load_results_payload", present_payload)
    with caplog.at_level(logging.INFO, logger="boat_ai.odds_storage"):
        result = asyncio.run(provider._get_official_result_api_payout_fallback("20270102", 15, 9))

    assert result is not None
    assert result["source"] == "Boatrace Open API results fallback"
    assert "outcome=result_present" in caplog.text
    assert "payout_present=True" in caplog.text

def test_results_feed_fallback_handles_result_without_finish_order_or_payout(tmp_path, monkeypatch, caplog):
    import asyncio
    import logging

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("BOAT_AI_DB_PATH", str(tmp_path / "results_feed_incomplete.sqlite3"))
    provider = BoatRaceOpenAPIProvider()

    async def incomplete_payload(_race_date):
        return {
            "programs": {
                "stadiums": {
                    "15": {
                        "races": {
                            "9": {
                                "result": {"racers": {}, "payouts": {}},
                            }
                        }
                    }
                }
            }
        }

    monkeypatch.setattr(provider, "_load_results_payload", incomplete_payload)
    with caplog.at_level(logging.INFO, logger="boat_ai.odds_storage"):
        result = asyncio.run(
            provider._get_official_result_api_payout_fallback("20270102", 15, 9)
        )

    assert result is None
    assert "outcome=result_present" in caplog.text
    assert "top3_valid=False" in caplog.text
    assert "payout_present=False" in caplog.text

