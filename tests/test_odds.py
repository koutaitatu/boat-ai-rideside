import pytest

from app.providers.boatrace_odds import (
    TRIFECTA_ORDER,
    parse_trifecta_odds_html,
)
from app.providers.base import ProviderNotConfigured


def test_official_trifecta_order_has_120_unique_combinations():
    assert len(TRIFECTA_ORDER) == 120
    assert len(set(TRIFECTA_ORDER)) == 120
    assert TRIFECTA_ORDER[0] == (1, 2, 3)


def test_parse_all_120_official_odds_cells():
    cells = "".join(
        f'<td class="oddsPoint">{i + 1}.5</td>'
        for i in range(120)
    )
    parsed = parse_trifecta_odds_html(cells)
    assert parsed["1-2-3"] == 1.5
    assert len(parsed) == 120


def test_parse_skips_unavailable_cells_without_guessing():
    values = ["-"] + ["2.4"] * 119
    html = "".join(f'<td class="oddsPoint">{value}</td>' for value in values)
    parsed = parse_trifecta_odds_html(html)
    assert "1-2-3" not in parsed
    assert len(parsed) == 119


def test_parser_rejects_unrecognized_page_structure():
    with pytest.raises(ProviderNotConfigured):
        parse_trifecta_odds_html('<html><body>ページ構造変更</body></html>')
