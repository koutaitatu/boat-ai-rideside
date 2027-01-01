import asyncio
import logging
from datetime import datetime
import csv
import io
from html.parser import HTMLParser
import re
from zoneinfo import ZoneInfo
from time import monotonic

import httpx

from ..rideside import candidate_tickets
from .base import ProviderNotConfigured

BASE_URL = "https://www.boatrace.jp/owpc/pc/race/odds3t"
logger = logging.getLogger(__name__)
_OFFICIAL_ODDS_CLIENT = None


async def close_official_odds_client():
    """Close the shared official-odds HTTP connection pool on app shutdown."""
    global _OFFICIAL_ODDS_CLIENT
    client = _OFFICIAL_ODDS_CLIENT
    _OFFICIAL_ODDS_CLIENT = None
    if client is not None and not client.is_closed:
        await client.aclose()


async def _get_official_odds_client():
    """Reuse keep-alive connections for official PC/mobile odds requests."""
    global _OFFICIAL_ODDS_CLIENT
    if _OFFICIAL_ODDS_CLIENT is None or _OFFICIAL_ODDS_CLIENT.is_closed:
        _OFFICIAL_ODDS_CLIENT = httpx.AsyncClient(
            follow_redirects=True,
            headers=HEADERS,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10, keepalive_expiry=30.0),
        )
    return _OFFICIAL_ODDS_CLIENT


async def fetch_official_odds_metadata_response(client, url, timeout=None, max_attempts=2):
    """Retry transient network failures once; never retry HTTP or parsing errors."""
    attempts = max(1, min(int(max_attempts), 2))
    request_timeout = timeout or httpx.Timeout(10.0, connect=4.0)
    for attempt in range(attempts):
        started = monotonic()
        phase_started = {}
        phase_elapsed = {}
        last_phase = "request_start"

        async def trace_http(event_name, info):
            nonlocal last_phase
            # httpcore exposes connection, TLS and response phases through
            # HTTPX's trace extension. connect_tcp includes DNS resolution.
            phase = event_name.rsplit(".", 1)[-1]
            base = event_name.rsplit(".", 1)[0]
            if phase == "started":
                phase_started[base] = monotonic()
                last_phase = base
            elif phase == "complete" and base in phase_started:
                phase_elapsed[base] = (monotonic() - phase_started.pop(base)) * 1000

        def phase_summary():
            def find_ms(part):
                values = [value for key, value in phase_elapsed.items() if part in key]
                return round(sum(values), 1) if values else None
            return (
                f"connect_tcp_ms={find_ms('connect_tcp')} "
                f"tls_ms={find_ms('start_tls')} "
                f"response_headers_ms={find_ms('receive_response_headers')} "
                f"response_body_ms={find_ms('receive_response_body')} "
                f"last_phase={last_phase}"
            )

        try:
            response = await client.get(
                url, timeout=request_timeout,
                extensions={"trace": trace_http},
            )
            response.raise_for_status()
            elapsed = monotonic() - started
            if elapsed >= 2.0:
                logger.warning(
                    "OFFICIAL_ODDS_METADATA_HTTP_SLOW attempt=%s max_attempts=%s elapsed_ms=%.1f status=%s %s",
                    attempt + 1, attempts, elapsed * 1000, response.status_code, phase_summary(),
                )
            return response
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            elapsed = monotonic() - started
            logger.warning(
                "OFFICIAL_ODDS_METADATA_HTTP_FAILED attempt=%s max_attempts=%s elapsed_ms=%.1f error_type=%s %s",
                attempt + 1, attempts, elapsed * 1000, type(exc).__name__, phase_summary(),
            )
            if attempt + 1 >= attempts:
                raise
            await asyncio.sleep(0.5)


HEADERS = {
    # Use ordinary browser navigation headers; the official site may return an
    # empty shell to generic crawler user agents even with HTTP 200.
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "ja-JP,ja;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": "https://www.boatrace.jp/owpc/pc/race/",
    "Upgrade-Insecure-Requests": "1",
    "Cache-Control": "no-cache",
}

# Official odds page's 120-cell order, verified against the public page structure.
_ROWS = [
    [(1,2,3),(2,1,3),(3,1,2),(4,1,2),(5,1,2),(6,1,2)],
    [(1,2,4),(2,1,4),(3,1,4),(4,1,3),(5,1,3),(6,1,3)],
    [(1,2,5),(2,1,5),(3,1,5),(4,1,5),(5,1,4),(6,1,4)],
    [(1,2,6),(2,1,6),(3,1,6),(4,1,6),(5,1,6),(6,1,5)],
    [(1,3,2),(2,3,1),(3,2,1),(4,2,1),(5,2,1),(6,2,1)],
    [(1,3,4),(2,3,4),(3,2,4),(4,2,3),(5,2,3),(6,2,3)],
    [(1,3,5),(2,3,5),(3,2,5),(4,2,5),(5,2,4),(6,2,4)],
    [(1,3,6),(2,3,6),(3,2,6),(4,2,6),(5,2,6),(6,2,5)],
    [(1,4,2),(2,4,1),(3,4,1),(4,3,1),(5,3,1),(6,3,1)],
    [(1,4,3),(2,4,3),(3,4,2),(4,3,2),(5,3,2),(6,3,2)],
    [(1,4,5),(2,4,5),(3,4,5),(4,3,5),(5,3,4),(6,3,4)],
    [(1,4,6),(2,4,6),(3,4,6),(4,3,6),(5,3,6),(6,3,5)],
    [(1,5,2),(2,5,1),(3,5,1),(4,5,1),(5,4,1),(6,4,1)],
    [(1,5,3),(2,5,3),(3,5,2),(4,5,2),(5,4,2),(6,4,2)],
    [(1,5,4),(2,5,4),(3,5,4),(4,5,3),(5,4,3),(6,4,3)],
    [(1,5,6),(2,5,6),(3,5,6),(4,5,6),(5,4,6),(6,4,5)],
    [(1,6,2),(2,6,1),(3,6,1),(4,6,1),(5,6,1),(6,5,1)],
    [(1,6,3),(2,6,3),(3,6,2),(4,6,2),(5,6,2),(6,5,2)],
    [(1,6,4),(2,6,4),(3,6,4),(4,6,3),(5,6,3),(6,5,3)],
    [(1,6,5),(2,6,5),(3,6,5),(4,6,5),(5,6,4),(6,5,4)],
]
TRIFECTA_ORDER = [combo for row in _ROWS for combo in row]


def _full_market_ticket_keys() -> list[str]:
    """Return all 120 trifecta keys in the same string format as parsed odds."""
    return ["-".join(map(str, combo)) for combo in TRIFECTA_ORDER]

# BOATERS may block cloud-hosted requests with HTTP 403. Once blocked,
# stop retrying the same host for this process and continue to public snapshots.
_BOATERS_ODDS_BLOCKED = False


class _BoatersOddsTableParser(HTMLParser):
    """Collect numeric cells from BOATERS odds tables without mixing other page metrics."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables = []
        self._table_depth = 0
        self._row = None
        self._cell = None
        self._table_rows = None

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "table":
            if self._table_depth == 0:
                self._table_rows = []
            self._table_depth += 1
        elif self._table_depth and tag == "tr":
            self._row = []
        elif self._table_depth and tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("td", "th") and self._cell is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._table_rows is not None and self._row:
                self._table_rows.append(self._row)
            self._row = None
        elif tag == "table" and self._table_depth:
            self._table_depth -= 1
            if self._table_depth == 0 and self._table_rows is not None:
                self.tables.append(self._table_rows)
                self._table_rows = None


def _boaters_trifecta_order():
    return [
        (first, second, third)
        for first in range(1, 7)
        for second in range(1, 7) if second != first
        for third in range(1, 7) if third not in (first, second)
    ]


def parse_boaters_odds_html(html: str, stadium_no: int, race_no: int, heads: list[int], full_market: bool = False) -> dict | None:
    """Parse the 120 3連単 cells from BOATERS' dedicated odds page."""
    parser = _BoatersOddsTableParser()
    parser.feed(html)

    def odds_values(rows):
        values = []
        for row in rows:
            for cell in row:
                raw = cell.replace(",", "").replace("倍", "").strip()
                if re.fullmatch(r"\d+(?:\.\d+)?", raw):
                    number = float(raw)
                    if number >= 1.0 and number < float("inf"):
                        values.append(number)
        return values

    # BOATERS may render one 120-cell table or six first-place groups
    # containing 20 combinations each. Reject ambiguous layouts rather than
    # accidentally mixing 3連複/2連単 values into 3連単 tickets.
    table_values = [odds_values(table) for table in parser.tables]
    matching = [values for values in table_values if len(values) == 120]
    if not matching:
        groups = []
        for start in range(max(0, len(table_values) - 5)):
            window = table_values[start:start + 6]
            if len(window) == 6 and all(len(values) == 20 for values in window):
                groups.append([value for values in window for value in values])
        matching = groups
    if len(matching) != 1:
        return None

    order = _boaters_trifecta_order()
    all_odds = {
        "-".join(map(str, combo)): value
        for combo, value in zip(order, matching[0])
    }
    # Use the same string key format as parsed odds (e.g. '1-2-3').
    # TRIFECTA_ORDER stores tuples; comparing those tuples directly to the
    # parser's string keys silently produced 0/120 despite parsing all cells.
    candidates = (
        ["-".join(map(str, combo)) for combo in TRIFECTA_ORDER]
        if full_market else candidate_tickets(heads)
    )
    selected = {ticket: all_odds[ticket] for ticket in candidates if ticket in all_odds}
    if not selected:
        return None

    now = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
    return {
        "venue": f"{stadium_no:02d}",
        "race_no": race_no,
        "date": datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d"),
        "fetched_at": now,
        "race_odds_at": None,
        "source": "BOATERS 3連単オッズ",
        "candidate_count": len(candidates),
        "priced_ticket_count": len(selected),
        "missing_odds_count": len(candidates) - len(selected),
        "odds": selected,
        "warning": "BOATERSの取得時点オッズです。表示更新時刻を確認し、投票直前に公式情報とも照合してください。",
    }


class _OddsCellParser(HTMLParser):
    """Collect oddsPoint values from any element, not only legacy <td> cells."""
    _VOID_TAGS = {
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr",
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.cells = []
        self._root_tag = None
        self._depth = 0
        self._parts = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attrs = dict(attrs)
        classes = str(attrs.get("class") or "").split()
        if self._root_tag is None:
            if "oddsPoint" not in classes:
                return
            if tag in self._VOID_TAGS:
                raw = attrs.get("value") or attrs.get("data-value") or attrs.get("aria-label") or ""
                self.cells.append(" ".join(str(raw).split()))
                return
            self._root_tag = tag
            self._depth = 1
            self._parts = []
        elif tag not in self._VOID_TAGS:
            self._depth += 1

    def handle_startendtag(self, tag, attrs):
        tag = tag.lower()
        attrs = dict(attrs)
        if self._root_tag is None and "oddsPoint" in str(attrs.get("class") or "").split():
            raw = attrs.get("value") or attrs.get("data-value") or attrs.get("aria-label") or ""
            self.cells.append(" ".join(str(raw).split()))

    def handle_data(self, data):
        if self._root_tag is not None:
            self._parts.append(data)

    def handle_endtag(self, tag):
        if self._root_tag is None or tag.lower() in self._VOID_TAGS:
            return
        self._depth -= 1
        if self._depth <= 0:
            self.cells.append(" ".join("".join(self._parts).split()))
            self._root_tag = None
            self._depth = 0
            self._parts = []


BOATRACECSV_ODDS_BASE_URL = "https://boatracecsv.github.io/data/previews/od3"


def parse_boatracecsv_odds_csv(
    csv_text: str,
    stadium_no: int,
    race_no: int,
    heads: list[int],
    full_market: bool = False,
) -> dict | None:
    """Parse BoatraceCSV's realtime 3T odds snapshot (CSV, near 5 min before deadline)."""
    race_code = (
        datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
        + f"{stadium_no:02d}{race_no:02d}"
    )
    try:
        rows = csv.DictReader(io.StringIO(csv_text))
        row = next((item for item in rows if item.get("レースコード") == race_code), None)
    except (csv.Error, TypeError):
        return None
    if not row:
        return None
    candidates = _full_market_ticket_keys() if full_market else candidate_tickets(heads)
    selected = {}
    for ticket in candidates:
        raw = row.get(f"3連単_{ticket}")
        try:
            number = float(raw)
        except (TypeError, ValueError):
            continue
        if number >= 1.0 and number < float("inf"):
            selected[ticket] = number
    if not selected:
        return None
    fetched_at = row.get("取得日時") or datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
    return {
        "venue": f"{stadium_no:02d}",
        "race_no": race_no,
        "date": race_code[:8],
        "fetched_at": fetched_at,
        "race_odds_at": fetched_at,
        "source": "BoatraceCSV realtime odds (unofficial snapshot)",
        "candidate_count": len(candidates),
        "priced_ticket_count": len(selected),
        "missing_odds_count": len(candidates) - len(selected),
        "odds": selected,
        "warning": "非公式の集計中オッズです。締切約5分前のスナップショットで確定オッズではありません。投票直前に公式情報を確認してください。",
    }


async def _fetch_boatracecsv_odds(
    stadium_no: int,
    race_no: int,
    heads: list[int],
    timeout: float,
    diagnostics: list | None = None,
    full_market: bool = False,
) -> dict | None:
    now = datetime.now(ZoneInfo("Asia/Tokyo"))
    url = f"{BOATRACECSV_ODDS_BASE_URL}/{now:%Y/%m/%d}.csv"
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            response = await client.get(url)
            response.raise_for_status()
            result = parse_boatracecsv_odds_csv(response.text, stadium_no, race_no, heads, full_market=full_market)
    except (httpx.HTTPError, ValueError) as exc:
        if diagnostics is not None:
            diagnostics.append({"source": "BoatraceCSV 3連単", "status": "error", "detail": str(exc)[:240]})
        return None
    if diagnostics is not None:
        diagnostics.append({"source": "BoatraceCSV 3連単", "status": "success" if result else "no_data", "detail": "対象レースの数値オッズあり" if result else "対象レースのCSV行または数値オッズなし"})
    return result


BOATERS_RACE_SLUGS = {
    1: "kiryu", 2: "toda", 3: "edogawa", 4: "heiwajima",
    5: "tamagawa", 6: "hamanako", 7: "gamagori", 8: "tokoname",
    9: "tsu", 10: "mikuni", 11: "biwako", 12: "suminoe",
    13: "amagasaki", 14: "naruto", 15: "marugame", 16: "kojima",
    17: "miyajima", 18: "tokuyama", 19: "shimonoseki", 20: "wakamatsu",
    21: "ashiya", 22: "fukuoka", 23: "karatsu", 24: "omura",
}


BOATRACE_OPEN_API_BASE_URL = "https://boatraceopenapi.github.io/api/v1"


def parse_boatrace_open_api_odds_payload(
    payload: dict,
    stadium_no: int,
    race_no: int,
    heads: list[int],
    full_market: bool = False,
) -> dict | None:
    """Parse the public Boatrace Open API's nested trifecta odds when present."""
    today = datetime.now(ZoneInfo("Asia/Tokyo")).date().isoformat()
    try:
        race = payload["programs"]["stadiums"][str(stadium_no)]["races"][str(race_no)]
        if race.get("date") != today:
            return None
        raw = race["odds"]["trifecta"]
    except (KeyError, TypeError, AttributeError):
        return None
    if not isinstance(raw, dict):
        return None

    candidates = _full_market_ticket_keys() if full_market else candidate_tickets(heads)
    selected = {}
    for ticket in candidates:
        parts = ticket.split("-") if isinstance(ticket, str) else [str(part) for part in ticket]
        if len(parts) != 3:
            continue
        first, second, third = parts
        try:
            value = float(raw[first][second][third])
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        if 1.0 <= value < float("inf"):
            selected["-".join(parts)] = value
    if not selected:
        return None

    fetched_at = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
    return {
        "venue": f"{stadium_no:02d}",
        "race_no": race_no,
        "date": today.replace("-", ""),
        "fetched_at": fetched_at,
        "race_odds_at": None,
        "source": "Boatrace Open API odds mirror (unofficial)",
        "candidate_count": len(candidates),
        "priced_ticket_count": len(selected),
        "missing_odds_count": len(candidates) - len(selected),
        "odds": selected,
        "warning": "非公式の公開APIから取得したスナップショットです。約10分間隔の更新で、反映に10〜20分程度かかる場合があります。投票直前に公式オッズを確認してください。",
    }


async def _fetch_boatrace_open_api_odds(
    stadium_no: int,
    race_no: int,
    heads: list[int],
    timeout: float,
    diagnostics: list | None = None,
    full_market: bool = False,
) -> dict | None:
    today = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
    url = f"{BOATRACE_OPEN_API_BASE_URL}/{today[:4]}/{today}.json"
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            response = await client.get(url)
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        if diagnostics is not None:
            diagnostics.append({"source": "Boatrace Open API", "status": "error", "detail": str(exc)[:240]})
        return None
    result = parse_boatrace_open_api_odds_payload(
        payload, stadium_no, race_no, heads, full_market=full_market
    )
    if diagnostics is not None:
        diagnostics.append({
            "source": "Boatrace Open API",
            "status": "success" if result else "no_data",
            "detail": f"{result['priced_ticket_count']}/{result['candidate_count']}点取得" if result else "対象レースの3連単オッズなし",
        })
    return result


ODDS_ARCHIVE_BASE_URL = "https://lamrongol.github.io/BoatraceOdds/v3"
_LAMRONGOL_404_COOLDOWN_SECONDS = 900
_LAMRONGOL_404_UNTIL: dict[str, float] = {}

def parse_lamrongol_odds_payload(
    payload: dict,
    stadium_no: int,
    race_no: int,
    heads: list[int],
    full_market: bool = False,
) -> dict | None:
    """Parse the public v3 odds feed; it is an unofficial, roughly 30-minute snapshot."""
    today = datetime.now(ZoneInfo("Asia/Tokyo")).date().isoformat()
    if not isinstance(payload, dict) or not isinstance(payload.get("odds"), list):
        return None
    race_data = next(
        (
            row for row in payload["odds"]
            if isinstance(row, dict)
            and row.get("date") == today
            and row.get("stadium_number") == stadium_no
            and row.get("number") == race_no
        ),
        None,
    )
    if not race_data:
        return None
    raw = race_data.get("trifecta_odds")
    if not isinstance(raw, dict):
        return None
    candidates = _full_market_ticket_keys() if full_market else candidate_tickets(heads)
    selected = {}
    for ticket in candidates:
        try:
            first, second, third = ticket.split("-")
            value = raw[first][second][third]
            number = float(value)
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        if number >= 1.0 and number < float("inf"):
            selected[ticket] = number
    if not selected:
        return None
    now = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
    return {
        "venue": str(stadium_no),
        "race_no": race_no,
        "date": today.replace("-", ""),
        "fetched_at": now,
        "race_odds_at": None,
        "source": "BoatraceOdds v3 public mirror (unofficial)",
        "candidate_count": len(candidates),
        "priced_ticket_count": len(selected),
        "missing_odds_count": len(candidates) - len(selected),
        "odds": selected,
        "warning": "非公式ミラーのスナップショットです。更新間隔は約30分で、リアルタイムではありません。投票直前に公式オッズを確認してください。",
    }


async def _fetch_lamrongol_odds(
    stadium_no: int,
    race_no: int,
    heads: list[int],
    timeout: float,
    diagnostics: list | None = None,
    full_market: bool = False,
) -> dict | None:
    # The documented v3 endpoint is date-specific (JST): /v3/YYYY/YYYYMMDD.json.
    # The today.json alias is not consistently published, so use the dated path.
    today = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
    cooldown_until = _LAMRONGOL_404_UNTIL.get(today, 0.0)
    if monotonic() < cooldown_until:
        if diagnostics is not None:
            remaining = int(cooldown_until - monotonic())
            diagnostics.append({"source": "BoatraceOdds v3", "status": "cooldown", "detail": f"同日404のため再確認を{remaining}秒保留"})
        return None
    url = f"{ODDS_ARCHIVE_BASE_URL}/{today[:4]}/{today}.json"
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            response = await client.get(url)
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        response = getattr(exc, "response", None)
        if getattr(response, "status_code", None) == 404:
            _LAMRONGOL_404_UNTIL[today] = monotonic() + _LAMRONGOL_404_COOLDOWN_SECONDS
        if diagnostics is not None:
            status = "not_published" if getattr(response, "status_code", None) == 404 else "error"
            diagnostics.append({"source": "BoatraceOdds v3", "status": status, "detail": str(exc)[:240]})
        return None
    result = parse_lamrongol_odds_payload(payload, stadium_no, race_no, heads, full_market=full_market)
    if diagnostics is not None:
        diagnostics.append({"source": "BoatraceOdds v3", "status": "success" if result else "no_data", "detail": "対象レースの数値オッズあり" if result else "当日データ内に対象レースの数値オッズなし"})
    return result


PUBLISHED_ODDS_URL = "https://ayathyyy.github.io/boatrace-app/data/odds_today.json"


def parse_published_odds_payload(
    payload: dict,
    stadium_no: int,
    race_no: int,
    heads: list[int],
    full_market: bool = False,
) -> dict | None:
    """Select only real, numeric RIDE SIDE odds from a dated public mirror payload."""
    date = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
    if not isinstance(payload, dict) or payload.get("date") != date:
        return None
    races = payload.get("races")
    if not isinstance(races, dict):
        return None
    race_data = races.get(f"{stadium_no:02d}-{race_no}")
    if not isinstance(race_data, dict):
        return None
    raw_odds = race_data.get("trifecta")
    if not isinstance(raw_odds, dict):
        return None

    candidates = _full_market_ticket_keys() if full_market else candidate_tickets(heads)
    selected = {}
    for ticket in candidates:
        value = raw_odds.get(ticket)
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if number >= 1.0 and number < float("inf"):
            selected[ticket] = number

    if not selected:
        return None
    fetched_at = payload.get("fetched_at")
    observed_at = race_data.get("at")
    warning = (
        "非公式の公開ミラーから取得。配信元の取得スケジュールは約30分間隔です。"
        "サーバーが5分ごとに確認しても、配信元の更新前は同じ古いオッズが返る場合があります。"
        "場・レースによって未取得や遅延があります。投票直前に公式画面で再確認してください。"
    )
    return {
        "venue": str(stadium_no),
        "race_no": race_no,
        "date": date,
        "fetched_at": fetched_at or datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds"),
        "race_odds_at": observed_at,
        "source": "Public BOAT RACE odds mirror (unofficial)",
        "candidate_count": len(candidates),
        "priced_ticket_count": len(selected),
        "missing_odds_count": len(candidates) - len(selected),
        "odds": selected,
        "warning": warning,
    }


async def _fetch_published_odds(
    stadium_no: int,
    race_no: int,
    heads: list[int],
    timeout: float,
    diagnostics: list | None = None,
    full_market: bool = False,
) -> dict | None:
    """Use a public, periodically refreshed odds mirror before trying BOAT RACE directly."""
    params = {"t": int(datetime.now(ZoneInfo("Asia/Tokyo")).timestamp())}
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            response = await client.get(PUBLISHED_ODDS_URL, params=params)
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        if diagnostics is not None:
            diagnostics.append({"source": "既存公開ミラー", "status": "error", "detail": str(exc)[:240]})
        return None
    result = parse_published_odds_payload(payload, stadium_no, race_no, heads, full_market=full_market)
    if diagnostics is not None:
        diagnostics.append({"source": "既存公開ミラー", "status": "success" if result else "no_data", "detail": "対象レースの数値オッズあり" if result else "当日データ内に対象レースの数値オッズなし"})
    return result


class _OfficialOddsPageTextParser(HTMLParser):
    """Collect visible text for official update-time/status metadata."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def parse_official_odds_metadata(html: str, race_date: str) -> dict:
    """Read the official update time separately from KRESTIVA's fetch time."""
    parser = _OfficialOddsPageTextParser()
    parser.feed(html)
    page_text = " ".join(" ".join(parser.parts).split())
    status = "締切時" if "締切時オッズ" in page_text else "通常"
    match = re.search(r"オッズ更新時間\s*[:：]?\s*(\d{1,2}:\d{2})", page_text)
    if not match or status == "締切時":
        return {"race_odds_at": None, "odds_status": status}
    try:
        hour, minute = map(int, match.group(1).split(":"))
        observed = datetime.strptime(race_date, "%Y%m%d").replace(
            hour=hour, minute=minute
        ).replace(tzinfo=ZoneInfo("Asia/Tokyo"))
    except (ValueError, TypeError):
        return {"race_odds_at": None, "odds_status": status}
    return {"race_odds_at": observed.isoformat(timespec="seconds"), "odds_status": status}


class _OfficialMobileOddsParser(HTMLParser):
    """Collect odds3tXYZ values regardless of which element owns the ID.

    BOAT RACE's mobile markup has used both table cells and nested wrapper
    elements for the odds identifiers. Restricting the parser to <td> silently
    produced 0/120 when the same data was wrapped in another element.
    """
    _VOID_TAGS = {
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr",
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.cells = {}
        self.current = None
        self.parts = []
        self.depth = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attrs = dict(attrs)
        if self.current is None:
            cell_id = attrs.get("id", "")
            if re.fullmatch(r"odds3t[1-6]{3}", cell_id):
                # Some mobile-page variants expose the odds as a void control
                # (for example <input id="odds3t123" value="12.3">).
                # Such elements have no closing tag, so capture their value
                # immediately instead of waiting for handle_endtag.
                if tag in self._VOID_TAGS:
                    raw = (
                        attrs.get("value")
                        or attrs.get("data-value")
                        or attrs.get("aria-label")
                        or ""
                    )
                    if cell_id in self.cells:
                        raise ProviderNotConfigured(f"公式スマホ版オッズID重複: {cell_id}")
                    self.cells[cell_id] = " ".join(str(raw).split())
                else:
                    self.current, self.parts, self.depth = cell_id, [], 1
                return
        elif tag not in self._VOID_TAGS:
            self.depth += 1

    def handle_startendtag(self, tag, attrs):
        # Self-closing elements do not affect the active odds element's depth.
        tag = tag.lower()
        if self.current is None:
            cell_id = dict(attrs).get("id", "")
            if re.fullmatch(r"odds3t[1-6]{3}", cell_id):
                if cell_id in self.cells:
                    raise ProviderNotConfigured(f"公式スマホ版オッズID重複: {cell_id}")
                self.cells[cell_id] = ""
        elif tag not in self._VOID_TAGS:
            self.depth = max(1, self.depth)

    def handle_data(self, data):
        if self.current is not None:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if self.current is None or tag.lower() in self._VOID_TAGS:
            return
        self.depth -= 1
        if self.depth <= 0:
            if self.current in self.cells:
                raise ProviderNotConfigured(f"公式スマホ版オッズID重複: {self.current}")
            self.cells[self.current] = " ".join("".join(self.parts).split())
            self.current, self.parts, self.depth = None, [], 0


def parse_official_mobile_trifecta_odds_with_scratches(html: str) -> tuple[dict[str, float], list[int]]:
    """Parse official mobile odds from ID or ordered oddsPoint markup."""
    parser = _OfficialMobileOddsParser()
    parser.feed(html)
    expected_ids = {f"odds3t{a}{b}{c}" for a in range(1, 7) for b in range(1, 7)
                    if b != a for c in range(1, 7) if c not in (a, b)}
    if len(parser.cells) == 120 and set(parser.cells) == expected_ids:
        raw_by_ticket = {
            f"{cell_id[-3]}-{cell_id[-2]}-{cell_id[-1]}": raw
            for cell_id, raw in parser.cells.items()
        }
        return _parse_official_trifecta_cells(raw_by_ticket, "公式スマホ版")
    table_parser = _OddsCellParser()
    table_parser.feed(html)
    if len(table_parser.cells) != 120:
        raise ProviderNotConfigured(
            f"公式スマホ版3連単オッズを120件確認できません（ID形式:{len(parser.cells)}、oddsPoint形式:{len(table_parser.cells)}）。"
        )
    raw_by_ticket = {
        "-".join(map(str, combo)): raw
        for combo, raw in zip(TRIFECTA_ORDER, table_parser.cells)
    }
    return _parse_official_trifecta_cells(raw_by_ticket, "公式スマホ版")


def parse_official_mobile_trifecta_odds_html(html: str) -> dict[str, float]:
    parsed, _scratched = parse_official_mobile_trifecta_odds_with_scratches(html)
    return parsed

def _official_response_diagnostic(response: httpx.Response) -> str:
    """Return bounded, non-sensitive diagnostics for an official odds HTML response."""
    html = response.text or ""
    title_match = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    title = re.sub(r"\s+", " ", title_match.group(1)).strip()[:100] if title_match else "(no title)"
    ids = len(re.findall(r"""\bid\s*=\s*["']odds3t[1-6]{3}["']""", html, re.I))
    points = len(re.findall(r"""\bclass\s*=\s*["'][^"']*\boddsPoint\b""", html, re.I))
    return (
        f"http={response.status_code} final_url={str(response.url)[:180]} "
        f"content_type={response.headers.get('content-type', '')[:80]} "
        f"bytes={len(html)} title={title!r} odds3t_ids={ids} oddsPoint_classes={points}"
    )


def _parse_official_trifecta_cells(raw_by_ticket: dict[str, str], source_label: str) -> tuple[dict[str, float], list[int]]:
    """Parse a complete official 120-cell market, recognizing only consistent 欠場 cells."""
    expected = set(_full_market_ticket_keys())
    if set(raw_by_ticket) != expected:
        raise ProviderNotConfigured(
            f"{source_label}の組み合わせ数が不正です（{len(raw_by_ticket)}/120）。"
        )
    parsed = {}
    unavailable = set()
    for ticket, raw in raw_by_ticket.items():
        value = str(raw).replace(",", "").replace("倍", "").strip()
        # Some official responses wrap displayed odds in literal quote characters.
        # Remove only a matching outer pair; keep other non-numeric content rejected.
        if len(value) >= 2 and value[0] == value[-1] and value[0] in (chr(39), chr(34)):
            value = value[1:-1].strip()
        if re.fullmatch(r"\d+(?:\.\d+)?", value):
            number = float(value)
            if not (1.0 <= number < float("inf")):
                raise ProviderNotConfigured(f"{source_label}のオッズ値が不正です: {ticket}={raw}")
            parsed[ticket] = number
        elif value in {"欠場", "欠", "―", "－", "-", "／", "/"}:
            unavailable.add(ticket)
        else:
            raise ProviderNotConfigured(f"{source_label}が数値/欠場以外です: {ticket}={str(raw)[:40]}")
    if not unavailable:
        return parsed, []
    # Infer the scratched set only when its exact market exclusion pattern is unique.
    matches = []
    for mask in range(1, 64):
        scratched = {boat for boat in range(1, 7) if mask & (1 << (boat - 1))}
        excluded = {
            ticket for ticket in expected
            if set(map(int, ticket.split("-"))) & scratched
        }
        if excluded == unavailable:
            matches.append(sorted(scratched))
    if len(matches) != 1:
        raise ProviderNotConfigured(
            f"{source_label}の欠場表示パターンを確定できません（有効数値{len(parsed)}/120、欠場セル{len(unavailable)}件）。"
        )
    return parsed, matches[0]


def parse_trifecta_odds_with_scratches(html: str) -> tuple[dict[str, float], list[int]]:
    parser = _OddsCellParser()
    parser.feed(html)
    if len(parser.cells) != 120:
        raise ProviderNotConfigured(
            f"3連単オッズ欄を120件確認できませんでした（検出数: {len(parser.cells)}）。"
        )
    raw_by_ticket = {
        "-".join(map(str, combo)): raw
        for combo, raw in zip(TRIFECTA_ORDER, parser.cells)
    }
    return _parse_official_trifecta_cells(raw_by_ticket, "公式PC版")


def parse_trifecta_odds_html(html: str) -> dict[str, float]:
    """Parse official PC trifecta odds; withdrawn combinations are omitted."""
    parsed, _scratched = parse_trifecta_odds_with_scratches(html)
    return parsed

def _official_cell_diagnostic(html: str, candidates: list) -> str:
    """Summarize cell text parsing without logging the full official HTML."""
    parser = _OddsCellParser()
    parser.feed(html)
    numeric = 0
    parsed_keys = set()
    samples = []
    for combo, raw in zip(TRIFECTA_ORDER, parser.cells):
        value = raw.replace(",", "").replace("倍", "").strip()
        if re.fullmatch(r"\d+(?:\.\d+)?", value):
            number = float(value)
            if 1.0 <= number < float("inf"):
                numeric += 1
                parsed_keys.add("-".join(map(str, combo)))
        if len(samples) < 5:
            samples.append(repr(raw[:48]))
    candidate_keys = {
        "-".join(map(str, item)) if isinstance(item, (tuple, list)) else str(item)
        for item in candidates
    }
    return (
        f"cell_count={len(parser.cells)} numeric_count={numeric} "
        f"candidate_count={len(candidate_keys)} matched_count={len(parsed_keys & candidate_keys)} "
        f"sample_cells={samples}"
    )


async def _fetch_boaters_odds(
    stadium_no: int,
    race_no: int,
    heads: list[int],
    timeout: float,
    diagnostics: list | None = None,
    full_market: bool = False,
) -> dict | None:
    """Fetch trifecta odds from BOATERS' dedicated odds page."""
    global _BOATERS_ODDS_BLOCKED
    if _BOATERS_ODDS_BLOCKED:
        if diagnostics is not None:
            diagnostics.append({"source": "BOATERS 3連単", "status": "skipped", "detail": "以前HTTP 403で拒否されたため、同一プロセス内の再アクセスを停止"})
        return None
    slug = BOATERS_RACE_SLUGS.get(stadium_no)
    if not slug:
        return None
    today = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y-%m-%d")
    url = f"https://boaters-boatrace.com/race/{slug}/{today}/{race_no}R/odds"
    try:
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
            headers={
                "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Version/17.0 Mobile/15E148 Safari/604.1",
                "Accept-Language": "ja-JP,ja;q=0.9,en;q=0.8",
                "Referer": "https://boaters-boatrace.com/",
            },
        ) as client:
            response = await client.get(url, params={"odds-content": "3rentan"})
            if response.status_code == 404:
                if diagnostics is not None:
                    diagnostics.append({"source": "BOATERS 3連単", "status": "no_data", "detail": "対象ページなし（未開催・未公開の可能性）"})
                return None
            if response.status_code == 403:
                _BOATERS_ODDS_BLOCKED = True
            response.raise_for_status()
            result = parse_boaters_odds_html(response.text, stadium_no, race_no, heads, full_market=full_market)
    except (httpx.HTTPError, ValueError) as exc:
        if diagnostics is not None:
            response = getattr(exc, "response", None)
            status = getattr(response, "status_code", None)
            final_url = str(getattr(response, "url", "") or "")
            content_type = (getattr(response, "headers", {}) or {}).get("content-type", "")
            body_length = len(getattr(response, "content", b"") or b"")
            detail = f"{type(exc).__name__}: {str(exc)[:120]}"
            if status is not None:
                detail += f"; HTTP={status}; body_bytes={body_length}; content_type={content_type[:60]}; final_host={httpx.URL(final_url).host if final_url else 'unknown'}"
            diagnostics.append({"source": "BOATERS 3連単", "status": "error", "detail": detail[:240]})
        return None
    if diagnostics is not None:
        diagnostics.append({
            "source": "BOATERS 3連単",
            "status": "success" if result else "no_data",
            "detail": f"{result['priced_ticket_count']}/{result['candidate_count']}点取得" if result else f"HTML解析後に3連単120セルを一意に特定できず（HTML bytes={len(response.content)}）",
        })
    return result



class _PoseidonOddsTableParser(HTMLParser):
    """Collect table cells with rowspan/colspan metadata from Poseidon HTML."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables = []
        self.text_parts = []
        self._table_depth = 0
        self._rows = None
        self._row = None
        self._cell = None

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "table":
            if self._table_depth == 0:
                self._rows = []
            self._table_depth += 1
        elif self._table_depth and tag == "tr":
            self._row = []
        elif self._table_depth and tag in ("td", "th") and self._row is not None:
            self._cell = {"attrs": dict(attrs), "parts": []}

    def handle_data(self, data):
        self.text_parts.append(data)
        if self._cell is not None:
            self._cell["parts"].append(data)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("td", "th") and self._cell is not None:
            cell = self._cell
            self._row.append((
                cell["attrs"],
                " ".join("".join(cell["parts"]).split()),
            ))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._rows is not None and self._row:
                self._rows.append(self._row)
            self._row = None
        elif tag == "table" and self._table_depth:
            self._table_depth -= 1
            if self._table_depth == 0 and self._rows is not None:
                self.tables.append(self._rows)
                self._rows = None


def _expand_poseidon_table(rows):
    """Expand HTML rowspan/colspan into a rectangular text grid."""
    grid = []
    for row_index, row in enumerate(rows):
        while len(grid) <= row_index:
            grid.append([])
        col_index = 0
        for attrs, value in row:
            while col_index < len(grid[row_index]) and grid[row_index][col_index] is not None:
                col_index += 1
            try:
                rowspan = max(1, int(attrs.get("rowspan", "1") or 1))
                colspan = max(1, int(attrs.get("colspan", "1") or 1))
            except (TypeError, ValueError):
                return None
            if rowspan > 100 or colspan > 100:
                return None
            for target_row in range(row_index, row_index + rowspan):
                while len(grid) <= target_row:
                    grid.append([])
                for target_col in range(col_index, col_index + colspan):
                    while len(grid[target_row]) <= target_col:
                        grid[target_row].append(None)
                    if grid[target_row][target_col] is not None:
                        return None
                    grid[target_row][target_col] = value
            col_index += colspan
    return grid


def parse_poseidon_trifecta_odds_html(
    html: str,
    stadium_no: int,
    race_no: int,
    heads: list[int],
    full_market: bool = False,
) -> dict | None:
    """Parse Poseidon's 120 trifecta odds, including the live page's rowspan layout."""
    parser = _PoseidonOddsTableParser()
    parser.feed(html)

    normalized_rows = None
    # Current Poseidon layout: one player/header row followed by 20 odds rows.
    # Expand rowspan first; the raw row widths vary (18 cells initially, then 12).
    for raw_rows in parser.tables:
        expanded = _expand_poseidon_table(raw_rows)
        if not expanded:
            continue
        if len(expanded) == 21 and all(len(row) == 18 and all(cell is not None for cell in row) for row in expanded):
            data_rows = expanded[1:]
            if all(
                re.fullmatch(r"[1-6]", data_rows[r][g * 3])
                and re.fullmatch(r"[1-6]", data_rows[r][g * 3 + 1])
                and re.fullmatch(r"[0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?(?:倍)?", data_rows[r][g * 3 + 2])
                for r in range(20) for g in range(6)
            ):
                if normalized_rows is not None:
                    return None
                normalized_rows = data_rows

    # Backward compatibility for older 20×18 or six 20×3 table layouts.
    if normalized_rows is None:
        legacy_candidates = []
        for raw_rows in parser.tables:
            expanded = _expand_poseidon_table(raw_rows)
            if expanded and len(expanded) == 20 and all(
                len(row) == 18 and all(cell is not None for cell in row) for row in expanded
            ):
                legacy_candidates.append(expanded)
        if len(legacy_candidates) == 1:
            normalized_rows = legacy_candidates[0]
        elif not legacy_candidates:
            groups = []
            for raw_rows in parser.tables:
                expanded = _expand_poseidon_table(raw_rows)
                if not expanded or len(expanded) != 20:
                    continue
                if all(len(row) == 3 and all(cell is not None for cell in row) for row in expanded):
                    if all(
                        re.fullmatch(r"[1-6]", row[0]) and
                        re.fullmatch(r"[1-6]", row[1]) and
                        re.fullmatch(r"[0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?(?:倍)?", row[2])
                        for row in expanded
                    ):
                        groups.append(expanded)
            if len(groups) == 6:
                normalized_rows = [
                    [cell for group in groups for cell in group[row_index]]
                    for row_index in range(20)
                ]

    if normalized_rows is None or len(normalized_rows) != 20:
        return None

    all_odds = {}
    last_second = {}
    for row in normalized_rows:
        if len(row) != 18:
            return None
        for group in range(6):
            second_raw, third_raw, odds_raw = row[group * 3:group * 3 + 3]
            if second_raw in ("^", "〃", "同上"):
                second = last_second.get(group)
            else:
                try:
                    second = int(second_raw)
                except (TypeError, ValueError):
                    return None
                if not 1 <= second <= 6:
                    return None
                last_second[group] = second
            try:
                third = int(third_raw)
                odds_value = float(odds_raw.replace(",", "").replace("倍", "").strip())
            except (TypeError, ValueError, AttributeError):
                return None
            first = group + 1
            if second is None or not 1 <= third <= 6 or len({first, second, third}) != 3:
                return None
            if not (1.0 <= odds_value < float("inf")):
                return None
            ticket = f"{first}-{second}-{third}"
            if ticket in all_odds:
                return None
            all_odds[ticket] = odds_value

    if len(all_odds) != 120:
        return None
    page_text = " ".join("".join(parser.text_parts).split())
    time_match = re.search(r"オッズ\s*(\d{1,2}:\d{2})\s*時点", page_text)
    if not time_match:
        return None
    now = datetime.now(ZoneInfo("Asia/Tokyo"))
    try:
        hour, minute = map(int, time_match.group(1).split(":"))
        observed_at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    except ValueError:
        return None
    age_seconds = (now - observed_at).total_seconds()
    if age_seconds < -300 or age_seconds > 30 * 60:
        return None

    candidates = _full_market_ticket_keys() if full_market else candidate_tickets(heads)
    selected = {ticket: all_odds[ticket] for ticket in candidates if ticket in all_odds}
    if not selected or (full_market and len(selected) != 120):
        return None
    fetched_at = now.isoformat(timespec="seconds")
    return {
        "venue": f"{stadium_no:02d}",
        "race_no": race_no,
        "date": now.strftime("%Y%m%d"),
        "fetched_at": fetched_at,
        "race_odds_at": observed_at.isoformat(timespec="seconds"),
        "source": "ポセイドン 3連単オッズ（補完）",
        "candidate_count": len(candidates),
        "priced_ticket_count": len(selected),
        "missing_odds_count": len(candidates) - len(selected),
        "odds": selected,
        "warning": "ポセイドン掲載時刻を確認した補完オッズです。更新遅延があるため、投票直前にBOATERSまたは公式画面で再確認してください。",
    }


async def _fetch_poseidon_odds(
    stadium_no: int,
    race_no: int,
    heads: list[int],
    timeout: float,
    diagnostics: list | None = None,
    full_market: bool = False,
) -> dict | None:
    today = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
    url = f"https://poseidon-boatrace.net/race/{today}/{stadium_no}/{race_no}R"
    try:
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; KRESTIVA-AI/1.0)",
                "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
                "Referer": "https://poseidon-boatrace.net/",
            },
        ) as client:
            response = await client.get(url)
            response.raise_for_status()
            html = response.text
        result = parse_poseidon_trifecta_odds_html(
            html, stadium_no, race_no, heads, full_market=full_market
        )
    except (httpx.HTTPError, ValueError) as exc:
        if diagnostics is not None:
            response = getattr(exc, "response", None)
            status = getattr(response, "status_code", None)
            diagnostics.append({
                "source": "ポセイドン 3連単",
                "status": "error",
                "detail": f"{type(exc).__name__}: HTTP={status or 'n/a'}",
            })
        return None
    if diagnostics is not None:
        diagnostics.append({
            "source": "ポセイドン 3連単",
            "status": "success" if result else "no_data",
            "detail": f"{result['priced_ticket_count']}/120点・掲載時刻確認済み" if result else "120通りの表、掲載時刻、鮮度条件を確認できず",
        })
    return result


async def _fetch_candidate_trifecta_odds_uncached(
    venue: str,
    race_no: int,
    heads: list[int],
    timeout: float = 15.0,
    allow_official: bool = True,
    allow_boaters: bool = True,
    full_market: bool = False,
) -> dict:
    """Fetch public odds snapshots, optionally trying the official site when permitted."""
    try:
        stadium_no = int(venue)
    except (TypeError, ValueError):
        raise ProviderNotConfigured("競艇場コードは1〜24で指定してください。")
    if stadium_no not in range(1, 25) or race_no not in range(1, 13):
        raise ProviderNotConfigured("競艇場コードは1〜24、レース番号は1〜12で指定してください。")
    if not heads or any(h not in range(1, 7) for h in heads) or len(set(heads)) != len(heads):
        raise ProviderNotConfigured("頭候補は重複しない1〜6号艇を指定してください。")

    now = datetime.now(ZoneInfo("Asia/Tokyo"))
    date = now.strftime("%Y%m%d")
    url = f"{BASE_URL}?hd={date}&jcd={stadium_no:02d}&rno={race_no}"
    candidates = _full_market_ticket_keys() if full_market else candidate_tickets(heads)
    official_error = None
    official_http_seconds = None
    official_parse_seconds = None

    # Prefer BOATERS as requested. Its page is a separate source from the
    # BOAT RACE official site and the slower public mirrors below.
    boaters_diagnostics = []
    if allow_boaters:
        boaters_result = await _fetch_boaters_odds(
            stadium_no, race_no, heads, min(timeout, 8.0), boaters_diagnostics, full_market=full_market
        )
        if boaters_result and boaters_result.get("odds"):
            if not full_market or len(boaters_result["odds"]) == 120:
                return boaters_result
            boaters_diagnostics.append({
                "source": "BOATERS 3連単",
                "status": "incomplete",
                "detail": f"120点中{len(boaters_result['odds'])}点のため全市場データとして不採用",
            })
    else:
        boaters_diagnostics.append({"source": "BOATERS 3連単", "status": "skipped", "detail": "サーバー側バックグラウンド監視ではSafariセッションを使えないため、BOATERSへの直接アクセスを省略"})

    # Request official PC and mobile pages concurrently. They are independent
    # endpoints; sequential timeouts doubled the visible wait when both stalled.
    # Keep one bounded attempt per endpoint and parse PC first for the preferred source.
    if allow_official:
        mobile_url = f"https://www.boatrace.jp/owsp/sp/race/odds3t?hd={date}&jcd={stadium_no:02d}&rno={race_no}"

        async def request_official_page(request_url):
            try:
                client = await _get_official_odds_client()
                started = monotonic()
                page = await fetch_official_odds_metadata_response(
                    client, request_url,
                    timeout=httpx.Timeout(max(float(timeout), 18.0), connect=6.0),
                    max_attempts=2,
                )
                return page, None, round(monotonic() - started, 3)
            except (httpx.HTTPError, ValueError, ProviderNotConfigured) as exc:
                return None, exc, round(monotonic() - started, 3) if "started" in locals() else None

        (pc_response, pc_exc, pc_elapsed), (mobile_response, mobile_exc, mobile_elapsed) = await asyncio.gather(
            request_official_page(url),
            request_official_page(mobile_url),
        )
        official_http_seconds = pc_elapsed
        pc_response_info = _official_response_diagnostic(pc_response) if pc_response is not None else "no response"
        pc_error = None
        if pc_response is not None:
            try:
                pc_response.raise_for_status()
                official_parse_started = monotonic()
                all_odds, scratched_boats = parse_trifecta_odds_with_scratches(pc_response.text)
                official_parse_seconds = round(monotonic() - official_parse_started, 3)
                valid_candidates = [
                    ticket for ticket in candidates
                    if not (set(map(int, ticket.split("-"))) & set(scratched_boats))
                ]
                selected = {ticket: all_odds[ticket] for ticket in valid_candidates if ticket in all_odds}
                expected_count = 120 - sum(
                    1 for ticket in _full_market_ticket_keys()
                    if set(map(int, ticket.split("-"))) & set(scratched_boats)
                )
                if selected and (not full_market or len(selected) == expected_count):
                    meta = parse_official_odds_metadata(pc_response.text, date)
                    return {
                        "venue": f"{stadium_no:02d}", "race_no": race_no, "date": date,
                        "fetched_at": now.isoformat(timespec="seconds"),
                        "race_odds_at": meta["race_odds_at"], "odds_status": meta["odds_status"],
                        "source": "BOAT RACE公式サイト PC版（3連単）",
                        "candidate_count": len(valid_candidates), "priced_ticket_count": len(selected),
                        "missing_odds_count": len(valid_candidates)-len(selected), "odds": selected,
                        "scratched_boats": scratched_boats,
                        "official_http_seconds": official_http_seconds,
                        "official_parse_seconds": official_parse_seconds,
                        "warning": "公式PC版から取得した時点のオッズです。投票直前にも公式情報を確認してください。",
                    }
                pc_error = f"PC版オッズ不足: {len(selected)}/{expected_count}点 [{pc_response_info}; {_official_cell_diagnostic(pc_response.text, candidates)}]"
            except (httpx.HTTPError, ValueError, ProviderNotConfigured) as exc:
                try:
                    cell_info = _official_cell_diagnostic(pc_response.text, candidates)
                except Exception as diagnostic_exc:
                    cell_info = f"cell_diagnostic_error={type(diagnostic_exc).__name__}"
                pc_error = f"{type(exc).__name__}: {str(exc)[:100]} [{pc_response_info}; {cell_info}]"
        else:
            pc_error = f"{type(pc_exc).__name__}: {str(pc_exc)[:100]}" if pc_exc else "応答なし"

        mobile_response_info = _official_response_diagnostic(mobile_response) if mobile_response is not None else "no response"
        official_http_seconds = mobile_elapsed
        if mobile_response is not None:
            try:
                mobile_response.raise_for_status()
                mobile_html = mobile_response.text
                official_parse_started = monotonic()
                all_odds, scratched_boats = parse_official_mobile_trifecta_odds_with_scratches(mobile_html)
                official_parse_seconds = round(monotonic() - official_parse_started, 3)
                valid_candidates = [
                    ticket for ticket in candidates
                    if not (set(map(int, ticket.split("-"))) & set(scratched_boats))
                ]
                selected = {ticket: all_odds[ticket] for ticket in valid_candidates if ticket in all_odds}
                expected_count = 120 - sum(
                    1 for ticket in _full_market_ticket_keys()
                    if set(map(int, ticket.split("-"))) & set(scratched_boats)
                )
                if selected and (not full_market or len(selected) == expected_count):
                    meta = parse_official_odds_metadata(mobile_html, date)
                    return {
                        "venue": f"{stadium_no:02d}", "race_no": race_no, "date": date,
                        "fetched_at": datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds"),
                        "race_odds_at": meta["race_odds_at"], "odds_status": meta["odds_status"],
                        "source": "BOAT RACE公式サイト スマホ版（3連単）",
                        "candidate_count": len(valid_candidates), "priced_ticket_count": len(selected),
                        "missing_odds_count": len(valid_candidates)-len(selected), "odds": selected,
                        "official_pc_error": pc_error,
                        "scratched_boats": scratched_boats,
                        "official_http_seconds": official_http_seconds,
                        "official_parse_seconds": official_parse_seconds,
                        "warning": "公式スマホ版から取得した時点のオッズです。投票直前にも公式画面で確認してください。",
                    }
                mobile_error = f"{len(selected)}/{expected_count}点 [{mobile_response_info}]"
            except (httpx.HTTPError, ValueError, ProviderNotConfigured) as exc:
                mobile_error = f"{type(exc).__name__}: {str(exc)[:120]} [{mobile_response_info}]"
        else:
            mobile_error = f"{type(mobile_exc).__name__}: {str(mobile_exc)[:120]}" if mobile_exc else "応答なし"
        official_error = f"PC版: {pc_error}; スマホ版: {mobile_error}"
    else:
        official_error = "クラウドサーバーから公式サイトへの直接取得は行わず、公開スナップショットとSafari連携を使用します"

    # The legacy BoatraceCSV GitHub Pages route was discontinued in 2026-11.
    # Prefer the documented public BoatraceOdds v3 mirror (about 30-minute updates).
    # Keep slower/other public fallbacks after it; never enable paid Apify here.
    fallback_diagnostics = [
        f"BOATERS 3連単: {item.get('status')} {item.get('detail', '')}"
        for item in boaters_diagnostics
    ]
    fallback_sources = [
        ("ポセイドン 3連単補完", _fetch_poseidon_odds),
        ("Boatrace Open API（約10分更新）", _fetch_boatrace_open_api_odds),
        ("公開ミラー（配信元の定期更新）", _fetch_published_odds),
        ("BoatraceOdds v3公開ミラー（約30分更新）", _fetch_lamrongol_odds),
    ]
    for source_name, fetcher in fallback_sources:
        source_diagnostics = []
        try:
            fallback = await fetcher(
                stadium_no, race_no, heads, min(timeout, 5.0),
                diagnostics=source_diagnostics, full_market=full_market
            )
        except Exception as exc:
            fallback_diagnostics.append(f"{source_name}: {type(exc).__name__}: {str(exc)[:160]}")
            continue
        for item in source_diagnostics:
            fallback_diagnostics.append(
                f"{source_name}: {item.get('status')} {item.get('detail', '')}"
            )
        if fallback and fallback.get("odds"):
            if full_market and len(fallback["odds"]) != 120:
                fallback_diagnostics.append(
                    f"{source_name}: 不完全な全市場データ {len(fallback['odds'])}/120点のため不採用"
                )
                continue
            fallback["official_source_error"] = official_error
            fallback["warning"] = (
                str(fallback.get("warning") or "")
                + " 公式サイトへの直接接続は失敗したため、公開スナップショットを使用しています。"
                  "取得確認間隔と配信元のデータ更新間隔は異なります。"
                  "遅延や欠損の可能性があり、公式の現在オッズとは限りません。投票前に必ず公式画面で照合してください。"
            )
            return fallback
        if not source_diagnostics:
            fallback_diagnostics.append(f"{source_name}: 対象レースの数値オッズなし")

    detail = official_error or "公式ページに対象買い目の数値オッズがありません"
    if fallback_diagnostics:
        detail += " / 代替取得結果: " + " | ".join(fallback_diagnostics)
    raise ProviderNotConfigured(f"オッズ取得失敗: {detail}")


# Coalesce only simultaneous identical requests. No completed odds are cached:
# the next request always performs a fresh fetch, preserving odds freshness.
_INFLIGHT_ODDS_FETCHES = {}


async def fetch_candidate_trifecta_odds(
    venue: str,
    race_no: int,
    heads: list[int],
    timeout: float = 15.0,
    allow_official: bool = True,
    allow_boaters: bool = True,
    full_market: bool = False,
) -> dict:
    """Share one in-flight fetch among identical requests for the same race."""
    try:
        stadium_no = int(venue)
    except (TypeError, ValueError):
        raise ProviderNotConfigured("競艇場コードは1〜24で指定してください。")
    if stadium_no not in range(1, 25) or race_no not in range(1, 13):
        raise ProviderNotConfigured("競艇場コードは1〜24、レース番号は1〜12で指定してください。")
    if not heads or any(h not in range(1, 7) for h in heads) or len(set(heads)) != len(heads):
        raise ProviderNotConfigured("頭候補は重複しない1〜6号艇を指定してください。")

    request_key = (
        datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d"),
        stadium_no,
        race_no,
        tuple(heads),
        float(timeout),
        bool(allow_official),
        bool(allow_boaters),
        bool(full_market),
    )
    task = _INFLIGHT_ODDS_FETCHES.get(request_key)
    if task is None:
        task = asyncio.create_task(
            _fetch_candidate_trifecta_odds_uncached(
                str(stadium_no), race_no, list(heads), timeout=timeout,
                allow_official=allow_official, allow_boaters=allow_boaters,
                full_market=full_market,
            )
        )
        _INFLIGHT_ODDS_FETCHES[request_key] = task
        task.add_done_callback(
            lambda completed, key=request_key: (
                _INFLIGHT_ODDS_FETCHES.pop(key, None)
                if _INFLIGHT_ODDS_FETCHES.get(key) is completed else None
            )
        )

    return await asyncio.shield(task)
