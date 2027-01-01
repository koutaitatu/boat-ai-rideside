from app.providers.boatrace_odds import (
    TRIFECTA_ORDER,
    _official_cell_diagnostic,
)


def test_official_cell_diagnostic_counts_numeric_odds():
    html = "".join(
        f'<span class="oddsPoint">{10 + index / 10:.1f}</span>'
        for index, _combo in enumerate(TRIFECTA_ORDER)
    )
    candidates = ["-".join(map(str, combo)) for combo in TRIFECTA_ORDER]

    diagnostic = _official_cell_diagnostic(html, candidates)

    assert "cell_count=120" in diagnostic
    assert "numeric_count=120" in diagnostic
    assert "candidate_count=120" in diagnostic
    assert "matched_count=120" in diagnostic


def test_official_cell_diagnostic_does_not_count_unavailable_marker_as_numeric():
    values = ["欠場"] + ["12.3"] * 119
    html = "".join(
        f'<span class="oddsPoint">{value}</span>' for value in values
    )
    candidates = ["-".join(map(str, combo)) for combo in TRIFECTA_ORDER]

    diagnostic = _official_cell_diagnostic(html, candidates)

    assert "cell_count=120" in diagnostic
    assert "numeric_count=119" in diagnostic
