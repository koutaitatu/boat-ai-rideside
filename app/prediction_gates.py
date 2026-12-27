"""Shared completeness checks for automatic prediction snapshots."""
import math


def preview_evidence_status(boats):
    """Return whether all six boats have finite exhibition and ST values."""
    boats = list(boats or [])
    missing_exhibition = []
    missing_st = []
    for index, boat in enumerate(boats, start=1):
        lane = getattr(boat, "boat", None) or index
        for attr, missing in (("exhibition_time", missing_exhibition), ("start_timing", missing_st)):
            value = getattr(boat, attr, None)
            try:
                valid = value is not None and math.isfinite(float(value))
            except (TypeError, ValueError, OverflowError):
                valid = False
            if not valid:
                missing.append(int(lane) if str(lane).isdigit() else index)
    return {
        "complete": len(boats) == 6 and not missing_exhibition and not missing_st,
        "exhibition_count": len(boats) - len(missing_exhibition),
        "st_count": len(boats) - len(missing_st),
        "missing_exhibition_boats": missing_exhibition,
        "missing_st_boats": missing_st,
    }
