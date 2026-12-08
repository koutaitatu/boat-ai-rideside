from datetime import date

import pytest

from app.providers.official_k_archive import parse_official_k_text


def test_parse_official_k_result_rows_and_actual_course():
    sample = """STARTK
24KBGN
   1R       サンライズＶ                 H1800m  曇り  風  西 2m 波 2cm
  着 艇 登番 選手名 モーター ボート 展示 進入 ｽﾀｰﾄﾀｲﾐﾝｸﾞ ﾚｰｽﾀｲﾑ
  01  4 3614 谷 勝幸 38 119 6.74 4 0.07 1.47.3
  02  3 3998 冨成 謙児 55 170 6.75 3 0.11 1.49.2
  F   2 5000 選手三 12 120 6.80 2 F.01 . .
24KEND
"""
    rows = parse_official_k_text(sample, date(2026, 11, 25))
    assert len(rows) == 3
    assert rows[0]["venue"] == "24"
    assert rows[0]["race_no"] == 1
    assert rows[0]["boat"] == 4
    assert rows[0]["racer_number"] == 3614
    assert rows[0]["course"] == 4
    assert rows[0]["finish"] == 1
    assert rows[2]["finish"] == "F"
    assert rows[2]["start_timing"] == "F.01"


def test_parser_refuses_unrecognized_or_empty_file():
    with pytest.raises(ValueError):
        parse_official_k_text("STARTK\n24KBGN\nno recognizable rows\n24KEND", date(2026, 11, 25))


def test_parser_refuses_invalid_cp932_bytes():
    with pytest.raises(UnicodeDecodeError):
        parse_official_k_text(b"\x81", date(2026, 11, 25))
