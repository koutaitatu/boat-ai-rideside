import pytest

from app.providers.boatrace_odds import (
    TRIFECTA_ORDER,
    ProviderNotConfigured,
    parse_official_mobile_trifecta_odds_with_scratches,
    parse_trifecta_odds_with_scratches,
)


def _official_cells_html(scratch_boats, *, mobile=False, inconsistent=False):
    cells = []
    for combo in TRIFECTA_ORDER:
        withdrawn = bool(set(combo) & set(scratch_boats))
        value = "欠場" if withdrawn else "12.3"
        if inconsistent and not cells:
            value = "12.3"
        if mobile:
            a, b, c = combo
            cells.append(f'<input id="odds3t{a}{b}{c}" value="{value}">')
        else:
            cells.append(f'<td class="oddsPoint">{value}</td>')
    return "".join(cells) if mobile else "<table>" + "".join(cells) + "</table>"


@pytest.mark.parametrize(
    ("parser", "mobile"),
    [
        (parse_trifecta_odds_with_scratches, False),
        (parse_official_mobile_trifecta_odds_with_scratches, True),
    ],
)
def test_official_parser_recognizes_two_withdrawn_boats(parser, mobile):
    odds, scratched = parser(_official_cells_html([1, 2], mobile=mobile))
    assert scratched == [1, 2]
    assert len(odds) == 24
    assert all(not ({"1", "2"} & set(ticket.split("-"))) for ticket in odds)


@pytest.mark.parametrize(
    ("parser", "mobile"),
    [
        (parse_trifecta_odds_with_scratches, False),
        (parse_official_mobile_trifecta_odds_with_scratches, True),
    ],
)
def test_official_parser_rejects_inconsistent_withdrawal_pattern(parser, mobile):
    with pytest.raises(ProviderNotConfigured):
        parser(_official_cells_html([1], mobile=mobile, inconsistent=True))
