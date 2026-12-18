"""Non-operative confidence labels for shadow evaluation only."""

from math import isfinite

SHADOW_CONFIDENCE_GAP = 0.20


def build_confidence_shadow(ranking):
    """Label a wide top-two score gap without changing ranking or bet selection."""
    if not isinstance(ranking, (list, tuple)) or len(ranking) < 2:
        return {
            "available": False,
            "candidate": False,
            "gap": None,
            "threshold": SHADOW_CONFIDENCE_GAP,
            "shadow_only": True,
        }
    try:
        first = float(ranking[0].get("score"))
        second = float(ranking[1].get("score"))
    except (AttributeError, TypeError, ValueError):
        first = second = float("nan")
    gap = round(max(0.0, first - second), 5) if isfinite(first) and isfinite(second) else None
    return {
        "available": gap is not None,
        "candidate": gap is not None and gap >= SHADOW_CONFIDENCE_GAP,
        "gap": gap,
        "threshold": SHADOW_CONFIDENCE_GAP,
        "shadow_only": True,
    }
