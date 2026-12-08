"""Parser and archive helpers for official BOAT RACE daily K result files."""
from __future__ import annotations

import io
import re
import unicodedata
from datetime import date

_ROW = re.compile(
    r"^\\s*(?P<finish>0[1-6]|S[012]|F|K[01]|L[01])\\s+"
    r"(?P<boat>[1-6])\\s+(?P<racer>\\d{4})\\s+"
    r"(?P<name>.+?)\\s+(?P<motor>\\d{1,2})\\s+(?P<boat_no>\\d{1,3})\\s+"
    r"(?P<exhibition>\\d+\\.\\d{2})\\s+(?P<course>[1-6])\\s+"
    r"(?P<start>(?:F)?[+-]?\\d+\\.\\d{2})(?:\\s|$)"
)


def parse_official_k_text(raw: bytes | str, race_date: date) -> list[dict]:
    """Parse K-file result rows. Decode bytes strictly as CP932; never guess layouts."""
    text = raw.decode("cp932", errors="strict") if isinstance(raw, bytes) else raw
    rows: list[dict] = []
    venue: str | None = None
    race_no: int | None = None
    for original in text.splitlines():
        line = unicodedata.normalize("NFKC", original)
        marker = re.match(r"^\\s*(\\d{2})KBGN\\b", line, re.IGNORECASE)
        if marker:
            venue_no = int(marker.group(1))
            venue = f"{venue_no:02d}" if 1 <= venue_no <= 24 else None
            continue
        if re.match(r"^\\s*\\d{2}KEND\\b", line, re.IGNORECASE):
            venue = None
            race_no = None
            continue
        race_header = re.match(r"^\\s*(\\d{1,2})R\\b", line, re.IGNORECASE)
        if race_header and venue:
            race_no = int(race_header.group(1))
            continue
        if not venue or not race_no:
            continue
        match = _ROW.match(line)
        if not match:
            continue
        item = match.groupdict()
        rows.append({
            "date": race_date,
            "venue": venue,
            "race_no": race_no,
            "boat": int(item["boat"]),
            "racer_number": int(item["racer"]),
            "racer_name": item["name"].strip(),
            "motor_number": int(item["motor"]),
            "boat_number": int(item["boat_no"]),
            "exhibition_time": float(item["exhibition"]),
            "course": int(item["course"]),
            "start_timing": item["start"],
            "finish": int(item["finish"]) if item["finish"].isdigit() else item["finish"],
        })
    if not rows:
        raise ValueError("公式Kファイルから着順行を1件も読み取れません。ファイル形式を確認してください。")
    return rows


def extract_official_k_lzh(payload: bytes) -> tuple[str, bytes]:
    """Return the contained TXT filename and bytes from a single-file LZH archive."""
    try:
        import lhafile
    except ImportError as exc:
        raise RuntimeError("lhafile がインストールされていません。") from exc
    archive = lhafile.Lhafile(io.BytesIO(payload))
    try:
        names = [name for name in (archive.namelist() or []) if name.lower().endswith(".txt")]
        if len(names) != 1:
            raise ValueError(f"LZH内のTXTファイル数が想定外です: {len(names)}")
        return names[0], archive.read(names[0])
    finally:
        close = getattr(archive, "close", None)
        if close:
            close()
