import asyncio
import csv
import hashlib
import io
import json
import logging
import math
import os
import re
import sqlite3
import threading
import copy
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic
from zoneinfo import ZoneInfo

import httpx
from html.parser import HTMLParser

from ..models import Boat, Race
from ..rideside import candidate_tickets
from .base import RaceDataProvider, ProviderNotConfigured
from .official_k_archive import extract_official_k_lzh, parse_official_k_text


logger = logging.getLogger("boat_ai.odds_storage")

# Process-local cache for read-only verification aggregates.
# A longer TTL avoids repeating full-history scans on every screen refresh.
_VERIFICATION_CACHE_TTL_SECONDS = 120
_verification_cache = {}
_verification_cache_lock = threading.RLock()


def _cache_verification_aggregate(func):
    def wrapped(self, *args, **kwargs):
        key = (func.__name__, id(self), args, tuple(sorted(kwargs.items())))
        now = monotonic()
        with _verification_cache_lock:
            cached = _verification_cache.get(key)
            if cached and now - cached[0] < _VERIFICATION_CACHE_TTL_SECONDS:
                return copy.deepcopy(cached[1])
        # Do not hold the global cache lock during database work: unrelated
        # aggregate endpoints must not block each other on simultaneous misses.
        value = func(self, *args, **kwargs)
        snapshot = copy.deepcopy(value)
        with _verification_cache_lock:
            _verification_cache[key] = (monotonic(), snapshot)
            expired = [cache_key for cache_key, item in _verification_cache.items()
                       if monotonic() - item[0] >= _VERIFICATION_CACHE_TTL_SECONDS]
            for cache_key in expired:
                _verification_cache.pop(cache_key, None)
        return copy.deepcopy(value)
    return wrapped



def _complete_combined_odds(tickets, odds):
    """Return combined odds only when every saved ticket has a valid live price."""
    if not isinstance(tickets, list) or not tickets or not isinstance(odds, dict):
        return None
    prices = []
    for ticket in tickets:
        value = odds.get(str(ticket))
        try:
            price = float(value)
        except (TypeError, ValueError):
            return None
        if not (price >= 1.0 and price < float("inf")):
            return None
        prices.append(price)
    inverse_sum = sum(1.0 / value for value in prices)
    return round(1.0 / inverse_sum, 4) if inverse_sum > 0 else None



BASE_URL = "https://boatraceopenapi.github.io/api/v1"

# Share result-page negative cache and single-flight locks across provider instances
# in this worker process. No database writes or cross-instance assumptions.
_RESULT_POPULARITY_SHARED_CACHE = {}
_RESULT_POPULARITY_SHARED_RETRY_AFTER = {}
_RESULT_POPULARITY_SHARED_LOCKS = {}
_RESULT_POPULARITY_SHARED_GUARD = threading.RLock()

class _VisibleTextParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript"}:
            self.hidden += 1
        elif tag == "img" and not self.hidden:
            # BOATRACE renders course lane numbers as image assets on some pages.
            # HTMLParser.handle_data() cannot see those labels, so preserve alt/title
            # text as real tokens for the course-stat row parser.
            attrs = dict(attrs)
            label = str(attrs.get("alt") or attrs.get("title") or "").strip()
            if label:
                self.parts.extend((" ", label, " "))

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript"} and self.hidden:
            self.hidden -= 1
        if tag in {"tr", "td", "th", "p", "br", "div", "li"}:
            self.parts.append(" ")

    def handle_data(self, data):
        if not self.hidden:
            value = " ".join(str(data).split())
            if value:
                self.parts.append(value)

    def text(self):
        return " ".join(self.parts)


class _RacerProfileHTMLParser(HTMLParser):
    """Preserve BOATRACE profile headings and table-cell boundaries."""
    def __init__(self):
        super().__init__()
        self.parts, self.rows = [], []
        self.row = self.cell = None
        self.heading_parts = []
        self.heading_depth = 0
        self.hidden = 0

    def _append(self, value):
        value = " ".join(str(value or "").split())
        if value:
            self.parts.append(value)
            if self.cell is not None:
                self.cell.append(value)
            if self.heading_depth:
                self.heading_parts.append(value)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in {"script", "style", "noscript"}:
            self.hidden += 1
            return
        if self.hidden:
            return
        if tag in {"h1", "h2", "h3", "h4"}:
            self.heading_depth += 1
        if tag == "tr":
            self.row = []
        elif tag in {"td", "th"} and self.row is not None:
            self.cell = []
        elif tag == "img":
            self._append(attrs.get("alt") or attrs.get("title") or "")

    def handle_data(self, data):
        if not self.hidden:
            self._append(data)

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript"}:
            self.hidden = max(0, self.hidden - 1)
            return
        if self.hidden:
            return
        if tag in {"td", "th"} and self.cell is not None and self.row is not None:
            self.row.append(" ".join(" ".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            if self.row:
                self.rows.append(self.row)
            self.row = None
        elif tag in {"h1", "h2", "h3", "h4"} and self.heading_depth:
            self.heading_depth -= 1
        if tag in {"tr", "td", "th", "p", "br", "div", "li", "dt", "dd", "section"}:
            self.parts.append(" ")

    def text(self):
        return " ".join(" ".join(self.parts).split())

    def headings(self):
        return " ".join(" ".join(self.heading_parts).split())


class _OfficialPayoutTableParser(HTMLParser):
    """Extract official BOATRACE payout combinations from the public daily payout table."""
    def __init__(self, venue_names):
        super().__init__()
        self.venue_names = set(venue_names)
        self.tables = []
        self.table = None
        self.row = None
        self.cell = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "table":
            self.table = {"rows": []}
        elif tag == "tr" and self.table is not None:
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []
        elif tag == "img" and self.cell is not None:
            alt = str(attrs.get("alt") or "").replace("Image:", "").strip()
            if alt:
                self.cell.append(alt)

    def handle_data(self, data):
        if self.cell is not None and data:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.cell is not None and self.row is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None and self.table is not None:
            if self.row:
                self.table["rows"].append(self.row)
            self.row = None
        elif tag == "table" and self.table is not None:
            self.tables.append(self.table)
            self.table = None

    def results(self):
        output = {}
        combo_pattern = re.compile(r"(?<![0-9])([1-6])\s+([1-6])\s+([1-6])(?![0-9])")
        payout_pattern = re.compile(r"[¥￥]\s*([0-9,]+)")
        for table in self.tables:
            venues = []
            for row in table["rows"]:
                for cell in row:
                    normalized = cell.replace("ボートレース", "").strip()
                    for venue in self.venue_names:
                        if venue in normalized and venue not in venues:
                            venues.append(venue)
            if not venues:
                continue
            for row in table["rows"]:
                if not row:
                    continue
                race_match = re.fullmatch(r"\s*(1[0-2]|[1-9])R\s*", row[0])
                if not race_match:
                    continue
                race_no = int(race_match.group(1))
                for index, venue in enumerate(venues):
                    base = 1 + index * 3
                    if len(row) <= base + 1:
                        continue
                    combo_match = combo_pattern.search(row[base])
                    payout_match = payout_pattern.search(row[base + 1])
                    if not combo_match or not payout_match:
                        continue
                    order = [int(combo_match.group(i)) for i in (1, 2, 3)]
                    if len(set(order)) != 3:
                        continue
                    popularity = None
                    if len(row) > base + 2:
                        pop_match = re.search(r"\d+", row[base + 2])
                        if pop_match:
                            popularity = int(pop_match.group(0))
                    output[(venue, race_no)] = {
                        "combination": "-".join(map(str, order)),
                        "payout": int(payout_match.group(1).replace(",", "")),
                        "popularity": popularity,
                    }
        return output


BOATERS_SLUGS = {
    1: "kiryu", 2: "toda", 3: "edogawa", 4: "heiwajima",
    5: "tamagawa", 6: "hamanako", 7: "gamagori", 8: "tokoname",
    9: "tsu", 10: "mikuni", 11: "biwako", 12: "suminoe",
    13: "amagasaki", 14: "naruto", 15: "marugame", 16: "kojima",
    17: "miyajima", 18: "tokuyama", 19: "shimonoseki", 20: "wakamatsu",
    21: "ashiya", 22: "fukuoka", 23: "karatsu", 24: "omura",
}

def _http_error_diagnostics(exc):
    """Return safe, structured HTTP failure details for provider diagnostics."""
    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None)
    if status_code is not None:
        category = "http_status"
    elif isinstance(exc, httpx.TimeoutException):
        category = "timeout"
    elif isinstance(exc, httpx.ConnectError):
        category = "connect_error"
    elif isinstance(exc, httpx.TransportError):
        category = "transport_error"
    elif isinstance(exc, ValueError):
        category = "invalid_response"
    else:
        category = "request_error"
    detail = " ".join(str(exc or "").split())[:240]
    return {
        "status_code": status_code,
        "category": category,
        "detail": detail,
    }


def classify_odds_failure(error):
    """Map provider errors to stable diagnostic buckets without hiding the raw message."""
    message = str(error or "").lower()
    if "providernotconfigured" in message or "provider not configured" in message or "未設定" in message:
        return "provider_not_configured"
    if "403" in message or "forbidden" in message or "アクセス拒否" in message:
        return "http_403_forbidden"
    if "404" in message or "not found" in message:
        return "http_404_not_found"
    if "timeout" in message or "timed out" in message or "時間切れ" in message:
        return "timeout"
    if "オッズ不足" in message or "incomplete" in message or "120点" in message:
        return "incomplete_odds"
    if "保存失敗" in message or "save_failed" in message:
        return "save_failed"
    if "parse" in message or "解析" in message or "0点" in message:
        return "parse_or_empty"
    if not message:
        return "unknown"
    return "other"


BOAT_RACE_VENUE_NAMES = {
    1: "桐生", 2: "戸田", 3: "江戸川", 4: "平和島",
    5: "多摩川", 6: "浜名湖", 7: "蒲郡", 8: "常滑",
    9: "津", 10: "三国", 11: "びわこ", 12: "住之江",
    13: "尼崎", 14: "鳴門", 15: "丸亀", 16: "児島",
    17: "宮島", 18: "徳山", 19: "下関", 20: "若松",
    21: "芦屋", 22: "福岡", 23: "唐津", 24: "大村",
}


class _BoatersTableParser(HTMLParser):
    """Read visible table rows from BOATERS result pages."""
    def __init__(self):
        super().__init__()
        self.rows = []
        self.row = None
        self.cell = None
        self.text_parts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "tr":
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []
        elif tag == "img":
            # Some mobile preview graphics expose lane/ST labels through alt text.
            alt = str(attrs.get("alt") or attrs.get("title") or "").strip()
            if alt:
                self.text_parts.append(alt)
                if self.cell is not None:
                    self.cell.append(alt)

    def handle_data(self, data):
        if data:
            self.text_parts.append(data)
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            if self.row:
                self.rows.append(self.row)
            self.row = None

    def official_entry_statistics(self):
        """Parse official racelist cells: national/local and motor/boat 2連率・3連率."""
        import re
        output = {}
        number_pattern = re.compile(r"(?<![0-9.])(?:[0-9]+(?:\.[0-9]+)?)(?![0-9.])")

        for row in self.rows:
            if not row:
                continue
            cells = [" ".join(str(cell).split()) for cell in row]
            lane_match = re.match(r"^\s*([1-6])\s*$", cells[0] if cells else "")
            if not lane_match:
                continue
            lane = int(lane_match.group(1))
            rate_groups = []
            equipment_groups = []
            for cell in cells[1:]:
                values = [float(value) for value in number_pattern.findall(cell)]
                if len(values) != 3:
                    continue
                first, second, third = values
                if 0 < first <= 10 and 0 <= second <= 100 and 0 <= third <= 100:
                    rate_groups.append((second, third))
                elif 1 <= first <= 200 and 0 <= second <= 100 and 0 <= third <= 100:
                    equipment_groups.append((second, third))

            # Keep only rows with all four official data groups. Missing values
            # remain missing rather than being inferred or filled with zero.
            if len(rate_groups) >= 2 and len(equipment_groups) >= 2:
                output[str(lane)] = {
                    "national_top2_rate": rate_groups[0][0],
                    "national_top3_rate": rate_groups[0][1],
                    "local_top2_rate": rate_groups[1][0],
                    "local_top3_rate": rate_groups[1][1],
                    "motor_top2_rate": equipment_groups[0][0],
                    "motor_top3_rate": equipment_groups[0][1],
                    "boat_top2_rate": equipment_groups[1][0],
                    "boat_top3_rate": equipment_groups[1][1],
                }
        return output

    def preview_fields(self, racer_names=None):
        """Extract BOATERS last-minute exhibition and start data from tables and racer-card layouts."""
        import re

        def lane_number(value):
            text = str(value or "").strip().replace(" ", "").replace("　", "")
            text = text.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
            text = text.translate(str.maketrans({"一":"1","二":"2","三":"3","四":"4","五":"5","六":"6"}))
            match = re.fullmatch(r"([1-6])(?:号艇|艇番|艇|枠番|枠|コース)?", text)
            return int(match.group(1)) if match else None

        def numeric(value):
            text = str(value or "").strip().translate(str.maketrans("０１２３４５６７８９", "0123456789"))
            match = re.search(r"(?<![0-9])(-?[0-9]+\.[0-9]{1,2})(?![0-9])", text)
            return float(match.group(1)) if match else None

        def start_value(value):
            text = str(value or "").strip().upper().replace(" ", "").translate(str.maketrans("０１２３４５６７８９", "0123456789"))
            if not text or text in {"—", "-", "L"}:
                return None
            flying = text.startswith("F")
            raw = text[1:] if flying else text
            if raw.startswith("."):
                raw = "0" + raw
            try:
                parsed = float(raw)
            except ValueError:
                return None
            return -parsed if flying else parsed

        result = {str(boat): {} for boat in range(1, 7)}
        for header_index, row in enumerate(self.rows):
            labels = [str(cell).strip() for cell in row]
            normalized_labels = [str(label).strip().replace(" ", "").replace("　", "") for label in labels]
            lane_index = next((i for i, label in enumerate(normalized_labels)
                               if "枠" in label or "艇番" in label or label == "艇"), None)
            time_index = next((i for i, label in enumerate(normalized_labels)
                               if "展示" in label and ("タイム" in label or "時計" in label)), None)
            if lane_index is None or time_index is None:
                continue
            course_index = next((i for i, label in enumerate(normalized_labels) if "進入" in label or "コース" in label), None)
            weight_index = next((i for i, label in enumerate(normalized_labels) if "体重" in label), None)
            tilt_index = next((i for i, label in enumerate(normalized_labels) if "チルト" in label), None)
            for data_row in self.rows[header_index + 1:]:
                if max(lane_index, time_index) >= len(data_row):
                    continue
                lane = lane_number(data_row[lane_index])
                if lane is None:
                    continue
                item = result[str(lane)]
                value = numeric(data_row[time_index])
                if value is not None:
                    item["exhibition_time"] = value
                if course_index is not None and course_index < len(data_row):
                    course = lane_number(data_row[course_index])
                    if course is not None:
                        item["course_number"] = course
                if weight_index is not None and weight_index < len(data_row):
                    weight = numeric(data_row[weight_index])
                    if weight is not None:
                        item["weight"] = weight
                if tilt_index is not None and tilt_index < len(data_row):
                    tilt = numeric(data_row[tilt_index])
                    if tilt is not None:
                        item["tilt_adjustment"] = tilt
            break

        # BOATERS' current last-minute page uses racer-card/div layouts on mobile.
        # Those cards are visible to the browser but are not represented as <tr>/<td>,
        # so anchor each card to the six racer names from the race card.
        if racer_names and len(racer_names) == 6:
            page_text = " ".join(" ".join(self.text_parts).split())
            page_text = page_text.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
            markers = []
            for lane, name in enumerate(racer_names, 1):
                normalized_name = " ".join(str(name or "").split())
                if not normalized_name:
                    continue
                pattern = r"\s*".join(re.escape(part) for part in normalized_name.split())
                match = re.search(pattern, page_text)
                if match:
                    markers.append((match.start(), match.end(), lane))
            markers.sort()
            for index, (start, end, lane) in enumerate(markers):
                stop = markers[index + 1][0] if index + 1 < len(markers) else len(page_text)
                block = page_text[end:stop]
                item = result[str(lane)]
                # Exhibition times are the only 5.50-8.50 second values in a
                # racer card; weight (kg) and tilt are deliberately not confused.
                if item.get("exhibition_time") is None:
                    candidates = [
                        float(value) for value in re.findall(r"(?<![0-9.])([0-9]+\.[0-9]{1,2})(?![0-9])", block)
                        if 5.50 <= float(value) <= 8.50
                    ]
                    if candidates:
                        item["exhibition_time"] = candidates[0]
                if item.get("weight") is None:
                    weight_match = re.search(r"([0-9]{2}(?:\.[0-9])?)\s*kg", block, re.IGNORECASE)
                    if weight_match:
                        item["weight"] = float(weight_match.group(1))

        # The mobile start-information graphic is also rendered without table rows.
        # Read ST-only text nodes in lane order, but require all six values so a
        # partial/ambiguous graphic can never shift one boat's ST onto another.
        if not any(values.get("start_timing") is not None for values in result.values()):
            # The official beforeinfo page also contains previous-race ST values.
            # Only read the dedicated "スタート展示" section; never take the first
            # generic ST header from the page (which may belong to 前走成績).
            page_text = " ".join(str(part) for part in self.text_parts)
            page_text = page_text.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
            section_match = re.search(r"スタート\s*展示", page_text, re.IGNORECASE)
            if section_match:
                section_text = page_text[section_match.end():]
                text_tokens = [
                    token for token in re.split(r"\s+", section_text.upper().strip())
                    if token
                ]
                st_header = next(
                    (i for i, token in enumerate(text_tokens)
                     if token.strip(":：") == "ST"),
                    None,
                )
                if st_header is not None:
                    st_values = []
                    for token in text_tokens[st_header + 1:]:
                        token = token.strip("、,，;；|")
                        if not re.fullmatch(r"F?(?:0?\.[0-9]{1,2}|[0-9]{1,2})", token):
                            continue
                        value = start_value(token)
                        if value is not None and abs(value) <= 1.5:
                            st_values.append(value)
                            if len(st_values) == 6:
                                break
                    if len(st_values) == 6:
                        for lane, value in enumerate(st_values, 1):
                            result[str(lane)]["start_timing"] = value

        return {lane: values for lane, values in result.items() if values}

    def entry_statistics(self, racer_names=None):
        """Extract BOATERS entry-sheet rates, anchored to the six known racer names."""
        import re
        output = {}

        def rate_record(rates):
            return {
                "national_top2_rate": rates[0], "national_top3_rate": rates[1],
                "local_top2_rate": rates[2], "local_top3_rate": rates[3],
                "motor_top2_rate": rates[4], "motor_top3_rate": rates[5],
                "boat_top2_rate": rates[6], "boat_top3_rate": rates[7],
            }

        def parse_rates(value):
            return [
                float(item) for item in re.findall(
                    r"(?<![0-9.])([0-9]{1,3}(?:\.[0-9]+)?)\s*%", value
                ) if float(item) <= 100
            ]

        # Use the known race card order when available. This avoids guessing
        # boat numbers from unrelated numerals in the page's navigation.
        page_text = " ".join(" ".join(self.text_parts).split())
        page_text = page_text.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
        if racer_names and len(racer_names) == 6:
            markers = []
            for lane, name in enumerate(racer_names, 1):
                normalized_name = " ".join(str(name or "").split())
                if not normalized_name:
                    continue
                name_pattern = r"\s*".join(re.escape(part) for part in normalized_name.split())
                match = re.search(name_pattern, page_text)
                if match:
                    markers.append((match.start(), match.end(), lane))
            markers.sort()
            for index, (start, end, lane) in enumerate(markers):
                block_end = markers[index + 1][0] if index + 1 < len(markers) else len(page_text)
                rates = parse_rates(page_text[end:block_end])
                if len(rates) >= 8:
                    output[str(lane)] = rate_record(rates[:8])

        # Fallback for semantic HTML tables whose rows begin with a lane number.
        for row in self.rows:
            if not row:
                continue
            normalized = [
                str(cell).strip().translate(str.maketrans("０１２３４５６７８９", "0123456789"))
                for cell in row
            ]
            lane = None
            for cell in normalized[:3]:
                match = re.match(r"^\s*([1-6])(?:号艇|艇)?(?:\s|$)", cell)
                if match:
                    lane = int(match.group(1))
                    break
            if lane is None or str(lane) in output:
                continue
            rates = parse_rates(" ".join(str(cell) for cell in row))
            if len(rates) >= 8:
                output[str(lane)] = rate_record(rates[:8])
        return output

    def finish_order(self):
        def number(value):
            try:
                text = str(value).strip().translate(str.maketrans("０１２３４５６７８９", "0123456789"))
                return int(text) if text.isdigit() else None
            except (TypeError, ValueError):
                return None

        # Prefer the explicit result-table headers. BOATERS pages also contain
        # other numeric tables (e.g. start information), so fixed columns can
        # silently turn lane order into finish order.
        rank_index = lane_index = None
        header_row_index = None
        for index, row in enumerate(self.rows):
            labels = [str(cell).strip() for cell in row]
            rank_index = next((i for i, label in enumerate(labels) if "着" in label), None)
            lane_index = next((i for i, label in enumerate(labels) if "枠" in label), None)
            if rank_index is not None and lane_index is not None:
                header_row_index = index
                break

        found = []
        source_rows = self.rows[header_row_index + 1:] if header_row_index is not None else self.rows
        for row in source_rows:
            if rank_index is not None and lane_index is not None:
                if max(rank_index, lane_index) >= len(row):
                    continue
                rank, lane = number(row[rank_index]), number(row[lane_index])
            else:
                if len(row) < 2:
                    continue
                rank, lane = number(row[0]), number(row[1])
            if rank in range(1, 7) and lane in range(1, 7):
                if not any(existing_rank == rank or existing_lane == lane for existing_rank, existing_lane in found):
                    found.append((rank, lane))
        found.sort()
        if len(found) < 3:
            return None
        return [lane for rank, lane in found]

    def trifecta_payout(self):
        """Extract the 3連単 winning combination and dividend per 100 yen."""
        import re
        for row in self.rows:
            if not row:
                continue
            row_text = " ".join(str(cell) for cell in row)
            # BOATERS may place the bet type in a separate leading cell or
            # include it in a merged label; inspect the entire row, not cell 0.
            if "3連単" not in row_text.replace(" ", ""):
                continue
            combo_match = re.search(r"(?<![0-9])([1-6])\s*[-－ー―−]\s*([1-6])\s*[-－ー―−]\s*([1-6])(?![0-9])", row_text)
            # Some BOATERS result rows contain placeholder/secondary amounts
            # before the actual dividend. Read all yen values and use the final
            # amount in the 3連単 row; zero is treated as unpublished, not a payout.
            payout_matches = re.findall(r"([0-9][0-9,]*)\s*円", row_text)
            if not combo_match or not payout_matches:
                continue
            combo = "-".join(combo_match.groups())
            if len(set(combo.split("-"))) != 3:
                continue
            try:
                payout = int(payout_matches[-1].replace(",", ""))
            except ValueError:
                continue
            if payout <= 0:
                continue
            popularity = None
            for cell in reversed(row):
                match = re.fullmatch(r"\s*(\d+)\s*", str(cell))
                if match:
                    rank = int(match.group(1))
                    if 1 <= rank <= 120:
                        popularity = rank
                    break
            return {"combination": combo, "payout_per_100": payout,
                    "popularity": popularity}
        # Some BOATERS pages render the payout list with divs rather than
        # table rows. Fall back to the visible text stream and isolate only
        # the 3連単 section before the next payout type.
        page_text = " ".join(" ".join(self.text_parts).split())
        section_match = re.search(
            r"3\\s*連\\s*単(.*?)(?=3\\s*連\\s*複|2\\s*連\\s*単|2\\s*連\\s*複|拡\\s*連\\s*複|単\\s*勝|複\\s*勝|$)",
            page_text,
        )
        if section_match:
            section = section_match.group(1)
            combo_match = re.search(
                r"(?<![0-9])([1-6])\\s*[-－ー―−]\\s*([1-6])\\s*[-－ー―−]\\s*([1-6])(?![0-9])",
                section,
            )
            payout_match = re.search(r"([0-9][0-9,]*)\\s*円", section)
            if combo_match and payout_match:
                combo = "-".join(combo_match.groups())
                if len(set(combo.split("-"))) == 3:
                    try:
                        payout = int(payout_match.group(1).replace(",", ""))
                    except ValueError:
                        payout = 0
                    # The popularity rank follows the dividend in BOATERS'
                    # visible result row. Restrict to a small suffix to avoid
                    # accidentally reading the next payout category.
                    suffix = section[payout_match.end():payout_match.end() + 80]
                    rank_match = re.match(r"\\s*(?:人気順)?\\s*(\\d{1,3})(?![0-9])", suffix)
                    popularity = int(rank_match.group(1)) if rank_match and 1 <= int(rank_match.group(1)) <= 120 else None
                    if payout > 0:
                        return {
                            "combination": combo,
                            "payout_per_100": payout,
                            "popularity": popularity,
                        }
        return None


class _OfficialRaceIndexParser(HTMLParser):
    """Extract each venue's live progress line from the official BOAT RACE index."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self._row_text = None
        self._row_links = []
        self._anchor_href = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "tr":
            self._row_text = []
            self._row_links = []
        elif tag == "a" and self._row_text is not None:
            self._anchor_href = attrs.get("href", "")
        elif tag == "img" and self._row_text is not None:
            alt = attrs.get("alt")
            if alt:
                self._row_text.append(alt)

    def handle_data(self, data):
        if self._row_text is not None:
            value = " ".join(data.split())
            if value:
                self._row_text.append(value)

    def handle_endtag(self, tag):
        if tag == "a" and self._anchor_href is not None:
            self._row_links.append(self._anchor_href)
            self._anchor_href = None
        elif tag == "tr" and self._row_text is not None:
            self.rows.append({"text": " ".join(self._row_text), "links": self._row_links})
            self._row_text = None
            self._row_links = []


def _postgres_hybrid_row(cursor):
    """Return rows supporting positional and named indexing, resolving columns after execution."""
    def make_row(values):
        column_names = [column.name for column in (cursor.description or ())]
        class HybridRow(tuple):
            def __getitem__(self, key):
                if isinstance(key, str):
                    try:
                        key = column_names.index(key)
                    except ValueError:
                        raise KeyError(key) from None
                return super().__getitem__(key)
        return HybridRow(values)
    return make_row


class _DatabaseConnection:
    """Small SQLite/PostgreSQL compatibility layer for the app's simple SQL."""
    def __init__(self, connection, postgres=False):
        self.connection = connection
        self.postgres = postgres

    def __enter__(self):
        self.connection.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self.connection.__exit__(exc_type, exc, tb)

    @property
    def row_factory(self):
        return getattr(self.connection, "row_factory", None)

    @row_factory.setter
    def row_factory(self, value):
        if self.postgres:
            # Match sqlite3.Row semantics used throughout the provider:
            # support both row[0] and row["column"] on pooled PostgreSQL rows.
            self.connection.row_factory = _postgres_hybrid_row
        else:
            self.connection.row_factory = value

    def _sql(self, sql):
        statement = sql.strip()
        ignore = statement.upper().startswith("INSERT OR IGNORE INTO")
        if ignore:
            statement = statement.replace("INSERT OR IGNORE INTO", "INSERT INTO", 1)
            statement = statement.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
        return statement.replace("?", "%s") if self.postgres else statement

    def execute(self, sql, params=()):
        try:
            return self.connection.execute(self._sql(sql), params)
        except Exception as exc:
            if self.postgres:
                raise sqlite3.OperationalError(str(exc)) from exc
            raise

    def executemany(self, sql, params):
        try:
            statement = self._sql(sql)
            if self.postgres:
                # psycopg3 exposes executemany on Cursor, not Connection.
                with self.connection.cursor() as cursor:
                    return cursor.executemany(statement, params)
            return self.connection.executemany(statement, params)
        except Exception as exc:
            if self.postgres:
                raise sqlite3.OperationalError(f"PostgreSQL executemany failed: {type(exc).__name__}: {exc}") from exc
            raise




def parse_race_payload(payload: dict, stadium_no: int, race_no: int, race_date: str | None = None):
    """Parse only pre-race fields; deliberately never reads result data."""
    try:
        race_data = payload["programs"]["stadiums"][str(stadium_no)]["races"][str(race_no)]
        racers = race_data["racers"]
    except (KeyError, TypeError):
        raise ProviderNotConfigured("指定レースの出走表がまだ公開されていません。")

    if not isinstance(racers, dict):
        raise ProviderNotConfigured("出走表データの形式が正しくありません。")

    preview_racers = (race_data.get("preview") or {}).get("racers") or {}
    boats = []
    for boat_no in range(1, 7):
        racer = racers.get(str(boat_no))
        if not isinstance(racer, dict):
            raise ProviderNotConfigured("6艇分の出走表が揃っていません。")
        preview = preview_racers.get(str(boat_no)) or {}
        boats.append(Boat(
            boat=boat_no,
            racer=racer.get("name") or "",
            racer_number=racer.get("number"),
            racer_grade=racer.get("grade") or racer.get("racer_grade") or racer.get("class") or racer.get("classification"),
            racer_win_rate=racer.get("national_win_rate") or 0,
            local_win_rate=racer.get("local_win_rate") or 0,
            motor_win_rate=racer.get("motor_top_2_percent") or 0,
            boat_win_rate=racer.get("boat_top_2_percent") or 0,
            # The existing JSON feed already includes the official entry-sheet
            # 2連率/3連率 fields. Preserve them instead of scraping blocked HTML.
            national_top2_rate=racer.get("national_top_2_percent"),
            national_top3_rate=racer.get("national_top_3_percent"),
            local_top2_rate=racer.get("local_top_2_percent"),
            local_top3_rate=racer.get("local_top_3_percent"),
            motor_top2_rate=racer.get("motor_top_2_percent"),
            motor_top3_rate=racer.get("motor_top_3_percent"),
            boat_top2_rate=racer.get("boat_top_2_percent"),
            boat_top3_rate=racer.get("boat_top_3_percent"),
            # local_win_rate is not lane-specific course performance.
            # Keep course_win_rate neutral until a matching metric is available.
            course_win_rate=0,
            exhibition_time=preview.get("exhibition_time"),
            start_timing=preview.get("start_timing"),
            course_number=preview.get("course_number"),
            weight=preview.get("weight"),
            weight_adjustment=preview.get("weight_adjustment"),
            tilt_adjustment=preview.get("tilt_adjustment"),
            propeller=preview.get("propeller"),
            parts=preview.get("parts") or [],
        ))

    race = Race(venue=str(stadium_no), race_no=race_no, race_date=race_date, boats=boats)

    # This public feed documents race entries, preview and results/payouts,
    # but not live trifecta odds. Never mistake result payouts for current odds.
    trifecta = {}
    return race, trifecta


def aggregate_racer_history(rows: list[dict], racer_number: int, venue: int, race_date: str):
    """Build consistent, real-result statistics from normalized historical starts."""
    try:
        target_date = datetime.strptime(race_date, "%Y%m%d").date()
        stadium_no = int(venue)
    except (TypeError, ValueError) as exc:
        raise ProviderNotConfigured("集計対象の日付または競艇場コードが正しくありません。") from exc

    ordered = sorted(
        (row for row in rows if isinstance(row, dict) and row.get("date") and row["date"] < target_date),
        key=lambda row: row["date"],
        reverse=True,
    )
    cutoff = target_date - timedelta(days=183)
    recent10 = ordered[:10]
    recent6m = [row for row in ordered if cutoff <= row["date"]]
    local = [
        row for row in recent6m
        if str(row.get("venue") or "").strip().zfill(2) == str(stadium_no).zfill(2)
    ]

    def normalized_lane(row):
        raw = str(row.get("lane") or "").strip()
        digits = "".join(ch for ch in raw if ch.isdigit())
        return digits.lstrip("0") or ("0" if digits else "")

    def rates(group):
        starts = len(group)
        if not starts:
            return {"starts": 0, "win_rate": None, "top2_rate": None, "top3_rate": None}
        # F/L/K/S disqualifications are starts, but never podium finishes.
        places = []
        for row in group:
            value = row.get("place")
            try:
                place = int(value)
            except (TypeError, ValueError):
                place = None
            places.append(place)
        return {
            "starts": starts,
            "win_rate": round(sum(place == 1 for place in places) * 100 / starts, 1),
            "top2_rate": round(sum(place in (1, 2) for place in places) * 100 / starts, 1),
            "top3_rate": round(sum(place in (1, 2, 3) for place in places) * 100 / starts, 1),
        }

    lane_stats = {
        str(lane): rates([row for row in recent6m if normalized_lane(row) == str(lane)])
        for lane in range(1, 7)
    }
    return {
        "racer_number": int(racer_number),
        "as_of": max((row["date"] for row in ordered), default=None).strftime("%Y-%m-%d") if ordered else None,
        "recent10": rates(recent10),
        "recent6m": rates(recent6m),
        "local_6m": rates(local),
        "lane_6m": lane_stats,
        "recent10_results": [
            {
                "date": row["date"].strftime("%Y-%m-%d"),
                "place": row.get("place") if row.get("place") not in (None, "") else "事故等",
                "venue": row.get("venue"),
                "lane": row.get("lane"),
            }
            for row in recent10
        ],
        "source": "艇愛ボートレースDB",
        "source_url": "https://boatrace-db.jp/",
        "note": "CSVに含まれる着順データから集計。直近6か月は対象レース日から遡る183日。事故・失格等も出走数に含み、着順率には加算しません。データ提供元の更新は原則1日1回。",
    }


class _PooledDatabaseConnection:
    """Borrow a PostgreSQL connection from the process-wide pool for one unit of work."""
    def __init__(self, pool):
        self.pool = pool
        self.manager = None
        self.db = None

    def __enter__(self):
        self.manager = self.pool.connection()
        connection = self.manager.__enter__()
        # Always use a row type compatible with both SQLite access styles.
        # Some code paths do not explicitly set db.row_factory, so configuring
        # only in the setter is insufficient for pooled PostgreSQL connections.
        connection.row_factory = _postgres_hybrid_row
        self.db = _DatabaseConnection(connection, postgres=True)
        return self.db

    def __exit__(self, exc_type, exc, tb):
        return self.manager.__exit__(exc_type, exc, tb)


class BoatRaceOpenAPIProvider(RaceDataProvider):
    """Unofficial public feed with a short in-process cache."""

    def __init__(self, timeout: float = 20.0, cache_seconds: int = 600):
        self.timeout = timeout
        # The upstream feed refreshes about every 10 minutes; cache one daily
        # payload across venue/race selections instead of downloading it repeatedly.
        self.cache_seconds = cache_seconds
        self._payload = None
        self._payload_date = None
        self._loaded_at = 0.0
        self._payload_lock = asyncio.Lock()
        self._official_index_cache = {}
        self._official_index_lock = asyncio.Lock()
        self._results_payload_cache = {}
        # Separate locks allow different dates to download concurrently while
        # still coalescing duplicate requests for the same date.
        self._results_payload_locks = {}
        self._finished_results_import_status = {"running": False, "percent": 0, "stage": "待機中", "message": "", "result": None, "error": None}
        self._result_popularity_lock = asyncio.Lock()
        self._result_popularity_last_fetch = 0.0
        self._result_popularity_rate_limited_until = 0.0
        self._result_popularity_cache = {}
        # Short negative cache for upstream 403s prevents repeated blocked requests.
        self._result_popularity_retry_after = {}
        self._racer_stats_cache = {}
        self._official_racer_profile_cache = {}
        # Coalesce targeted refreshes for fresh-but-incomplete course profiles.
        self._official_profile_refresh_tasks = {}
        self._official_racer_course_cache = {}
        self._official_racer_profile_semaphore = asyncio.Semaphore(2)
        self._scenario_condition_cache = {}
        self._history_fetch_lock = asyncio.Lock()
        self._history_last_fetch = 0.0
        self._history_rate_limited_until = 0.0
        self._official_k_import_lock = asyncio.Lock()
        self._official_k_import_status = {"running": False, "processed": 0, "total": 0, "last_date": None, "error": None, "fallback_days": 0, "fallback_rows": 0, "blocked_days": 0}
        self._official_k_last_fetch = 0.0
        self._database_url = os.getenv("DATABASE_URL", "").strip()
        self._db_error = None
        self._db_path = os.getenv("BOAT_AI_DB_PATH", "/tmp/boat_ai.sqlite3")
        self._db_backend = "PostgreSQL" if self._database_url else "SQLite"
        self._db_pool = None
        self._db_recovery_lock = threading.Lock()
        self._db_recovery_last_attempt = 0.0
        if self._database_url:
            try:
                from psycopg_pool import ConnectionPool
                url = self._database_url
                if "sslmode=" not in url:
                    url += ("&" if "?" in url else "?") + "sslmode=require"
                # Reuse warm connections instead of opening a new TLS/Postgres
                # connection for every API request and background task.
                self._db_pool = ConnectionPool(
                    conninfo=url, min_size=0, max_size=3, timeout=12,
                    kwargs={"connect_timeout": 5, "prepare_threshold": None},
                    open=True,
                )
            except Exception as exc:
                message = str(exc).replace(self._database_url, "[DATABASE_URL]")
                self._db_error = f"{type(exc).__name__}: {message[:500]}"
                self._db_pool = None
        self._init_history_db()

    def _db_connect(self):
        if self._database_url:
            if self._db_pool is None:
                raise sqlite3.OperationalError(self._db_error or "PostgreSQL connection pool is unavailable")
            return _PooledDatabaseConnection(self._db_pool)
        return _DatabaseConnection(sqlite3.connect(self._db_path), postgres=False)

    def close(self):
        """Close this provider's PostgreSQL pool during worker or app shutdown."""
        pool = self._db_pool
        self._db_pool = None
        if pool is not None:
            pool.close()


    def _init_history_db(self):
        """Initialize persistent PostgreSQL storage when DATABASE_URL is configured; otherwise SQLite fallback."""
        self._db_available = False
        try:
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
            with self._db_connect() as db:
                # Serialize PostgreSQL schema initialization across Render workers.
                # Acquire the transaction-scoped lock before touching any relation,
                # otherwise concurrent ALTER/CREATE operations can deadlock at startup.
                if self._db_backend == "PostgreSQL":
                    db.execute("SELECT pg_advisory_xact_lock(20261223, 1)")
                db.execute("""
                    CREATE TABLE IF NOT EXISTS racer_history (
                        racer_number INTEGER NOT NULL,
                        race_date TEXT NOT NULL,
                        venue_code TEXT NOT NULL DEFAULT '',
                        lane TEXT NOT NULL DEFAULT '',
                        finish TEXT NOT NULL DEFAULT '',
                        source TEXT NOT NULL,
                        collected_at TEXT NOT NULL,
                        PRIMARY KEY (racer_number, race_date, venue_code, lane, finish)
                    )
                """)
                db.execute("CREATE INDEX IF NOT EXISTS idx_racer_history ON racer_history(racer_number, race_date)")
                db.execute("""
                    CREATE TABLE IF NOT EXISTS official_k_files (
                        file_date TEXT PRIMARY KEY,
                        status TEXT NOT NULL,
                        records_count INTEGER NOT NULL DEFAULT 0,
                        sha256 TEXT,
                        collected_at TEXT NOT NULL,
                        note TEXT
                    )
                """)
                db.execute("""
                    CREATE TABLE IF NOT EXISTS official_k_import_jobs (
                        job_id INTEGER PRIMARY KEY,
                        days INTEGER NOT NULL,
                        end_date TEXT NOT NULL,
                        retry_missing INTEGER NOT NULL DEFAULT 0,
                        state TEXT NOT NULL,
                        started_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        last_error TEXT
                    )
                """)
                db.execute("""
                    CREATE TABLE IF NOT EXISTS official_k_results (
                        race_date TEXT NOT NULL,
                        venue_code TEXT NOT NULL,
                        race_no INTEGER NOT NULL DEFAULT 0,
                        boat_no INTEGER NOT NULL,
                        racer_number INTEGER NOT NULL,
                        racer_name TEXT NOT NULL DEFAULT '',
                        course_no INTEGER NOT NULL,
                        finish TEXT NOT NULL,
                        motor_number INTEGER,
                        boat_number INTEGER,
                        exhibition_time REAL,
                        start_timing TEXT,
                        source TEXT NOT NULL DEFAULT 'BOAT RACE公式Kファイル',
                        collected_at TEXT NOT NULL,
                        PRIMARY KEY (race_date, venue_code, race_no, boat_no, racer_number)
                    )
                """)
                db.execute("CREATE INDEX IF NOT EXISTS idx_official_k_racer_date ON official_k_results(racer_number, race_date)")
                db.execute("""
                    CREATE TABLE IF NOT EXISTS official_k_import_conflicts (
                        conflict_key TEXT PRIMARY KEY, race_date TEXT NOT NULL,
                        venue_code TEXT NOT NULL, race_no INTEGER NOT NULL,
                        boat_no INTEGER NOT NULL, racer_number INTEGER NOT NULL,
                        existing_payload_json TEXT NOT NULL, incoming_payload_json TEXT NOT NULL,
                        source TEXT NOT NULL, detected_at TEXT NOT NULL
                    )
                """)
                db.execute("CREATE INDEX IF NOT EXISTS idx_official_k_conflicts_date ON official_k_import_conflicts(race_date)")
                db.execute("""
                    CREATE TABLE IF NOT EXISTS race_results (
                        race_date TEXT NOT NULL,
                        venue_code TEXT NOT NULL,
                        race_no INTEGER NOT NULL,
                        result_json TEXT NOT NULL,
                        source TEXT NOT NULL,
                        collected_at TEXT NOT NULL,
                        PRIMARY KEY (race_date, venue_code, race_no)
                    )
                """)
                db.execute("CREATE INDEX IF NOT EXISTS idx_race_results_date ON race_results(race_date, venue_code)")
                db.execute("""
                    CREATE TABLE IF NOT EXISTS race_popularity_cache (
                        race_date TEXT NOT NULL,
                        venue_code TEXT NOT NULL,
                        race_no INTEGER NOT NULL,
                        payload_json TEXT NOT NULL,
                        source TEXT NOT NULL,
                        collected_at TEXT NOT NULL,
                        PRIMARY KEY (race_date, venue_code, race_no)
                    )
                """)
                db.execute("""
                    CREATE TABLE IF NOT EXISTS odds_background_watchlist (
                        race_date TEXT NOT NULL,
                        venue_code TEXT NOT NULL,
                        race_no INTEGER NOT NULL,
                        heads_json TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        last_success TEXT,
                        last_error TEXT,
                        PRIMARY KEY (race_date, venue_code, race_no)
                    )
                """)
                db.execute("""
                    CREATE TABLE IF NOT EXISTS odds_update_status (
                        race_date TEXT NOT NULL,
                        venue_code TEXT NOT NULL,
                        race_no INTEGER NOT NULL,
                        last_attempt TEXT,
                        last_success TEXT,
                        source TEXT,
                        error TEXT,
                        odds_count INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (race_date, venue_code, race_no)
                    )
                """)
                db.execute("""
                    CREATE TABLE IF NOT EXISTS odds_capture_attempts (
                        id BIGSERIAL PRIMARY KEY,
                        race_date TEXT NOT NULL,
                        venue_code TEXT NOT NULL,
                        race_no INTEGER NOT NULL,
                        attempted_at TEXT NOT NULL,
                        succeeded BOOLEAN NOT NULL DEFAULT FALSE,
                        source TEXT NOT NULL DEFAULT '',
                        error TEXT,
                        odds_count INTEGER NOT NULL DEFAULT 0
                    )
                """)
                db.execute("CREATE INDEX IF NOT EXISTS idx_odds_capture_attempts_date ON odds_capture_attempts(race_date, venue_code, race_no)")
                db.execute("""
                    CREATE TABLE IF NOT EXISTS race_odds_snapshots (
                        race_date TEXT NOT NULL,
                        venue_code TEXT NOT NULL,
                        race_no INTEGER NOT NULL,
                        payload_json TEXT NOT NULL,
                        source TEXT NOT NULL,
                        collected_at TEXT NOT NULL,
                        PRIMARY KEY (race_date, venue_code, race_no)
                    )
                """)
                db.execute("""
                    CREATE TABLE IF NOT EXISTS race_odds_snapshot_history (
                        id BIGSERIAL PRIMARY KEY,
                        race_date TEXT NOT NULL,
                        venue_code TEXT NOT NULL,
                        race_no INTEGER NOT NULL,
                        captured_at TEXT NOT NULL,
                        odds_phase TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        source TEXT NOT NULL
                    )
                """)
                db.execute("CREATE INDEX IF NOT EXISTS idx_odds_history_race_time ON race_odds_snapshot_history(race_date, venue_code, race_no, captured_at)")
                db.execute("""
                    CREATE TABLE IF NOT EXISTS race_popularity_api_usage (
                        request_date TEXT PRIMARY KEY,
                        request_count INTEGER NOT NULL DEFAULT 0,
                        updated_at TEXT NOT NULL
                    )
                """)
                db.execute("""CREATE TABLE IF NOT EXISTS race_predictions (
                    race_date TEXT NOT NULL, venue_code TEXT NOT NULL, race_no INTEGER NOT NULL,
                    heads_json TEXT NOT NULL, ranking_json TEXT NOT NULL, scenarios_json TEXT NOT NULL,
                    predicted_tickets_json TEXT NOT NULL DEFAULT '[]',
                    combined_odds REAL,
                    stake_tier TEXT,
                    feature_evidence_json TEXT NOT NULL DEFAULT '{}',
                    prediction_source TEXT NOT NULL DEFAULT 'legacy',
                    saved_at TEXT NOT NULL, PRIMARY KEY (race_date, venue_code, race_no))""")
                db.execute("""CREATE TABLE IF NOT EXISTS provisional_race_predictions (
                    race_date TEXT NOT NULL, venue_code TEXT NOT NULL, race_no INTEGER NOT NULL,
                    heads_json TEXT NOT NULL DEFAULT '[]', ranking_json TEXT NOT NULL DEFAULT '[]',
                    tickets_json TEXT NOT NULL DEFAULT '[]', source_label TEXT NOT NULL DEFAULT 'entry_sheet_provisional',
                    saved_at TEXT NOT NULL,
                    PRIMARY KEY (race_date, venue_code, race_no)
                )""")
                db.execute("CREATE INDEX IF NOT EXISTS idx_provisional_predictions_date ON provisional_race_predictions(race_date, venue_code, race_no)")
                db.execute("""CREATE TABLE IF NOT EXISTS model_race_predictions (
                    race_date TEXT NOT NULL, venue_code TEXT NOT NULL, race_no INTEGER NOT NULL,
                    model_key TEXT NOT NULL, heads_json TEXT NOT NULL DEFAULT '[]',
                    ranking_json TEXT NOT NULL DEFAULT '[]', tickets_json TEXT NOT NULL DEFAULT '[]',
                    combined_odds REAL, source_label TEXT NOT NULL DEFAULT '',
                    saved_at TEXT NOT NULL,
                    PRIMARY KEY (race_date, venue_code, race_no, model_key)
                )""")
                db.execute("CREATE INDEX IF NOT EXISTS idx_model_race_predictions_date ON model_race_predictions(race_date, model_key, venue_code)")
                db.execute("CREATE INDEX IF NOT EXISTS idx_model_race_predictions_model_race ON model_race_predictions(model_key, race_date, venue_code, race_no)")
                db.execute("""CREATE TABLE IF NOT EXISTS race_evaluations (
                    race_date TEXT NOT NULL, venue_code TEXT NOT NULL, race_no INTEGER NOT NULL,
                    actual_order_json TEXT NOT NULL, head_hit INTEGER NOT NULL,
                    head_candidate_hit INTEGER NOT NULL DEFAULT 0,
                    rideside_hit INTEGER NOT NULL DEFAULT 0,
                    evaluated_at TEXT NOT NULL,
                    PRIMARY KEY (race_date, venue_code, race_no))""")
                db.execute("""CREATE TABLE IF NOT EXISTS race_scenario_predictions (
                    race_date TEXT NOT NULL, venue_code TEXT NOT NULL, race_no INTEGER NOT NULL,
                    scenario_key TEXT NOT NULL, scenario_label TEXT NOT NULL,
                    head_boat INTEGER NOT NULL, score REAL,
                    tickets_json TEXT NOT NULL, combined_odds REAL,
                    prediction_source TEXT NOT NULL DEFAULT 'auto',
                    saved_at TEXT NOT NULL,
                    PRIMARY KEY (race_date, venue_code, race_no, scenario_key))""")
                db.execute("""CREATE TABLE IF NOT EXISTS race_scenario_evaluations (
                    race_date TEXT NOT NULL, venue_code TEXT NOT NULL, race_no INTEGER NOT NULL,
                    scenario_key TEXT NOT NULL, actual_order_json TEXT NOT NULL,
                    actual_decision_method TEXT, ticket_hit INTEGER NOT NULL DEFAULT 0,
                    method_match INTEGER, payout_per_100 INTEGER,
                    evaluated_at TEXT NOT NULL,
                    PRIMARY KEY (race_date, venue_code, race_no, scenario_key))""")
                db.execute("CREATE INDEX IF NOT EXISTS idx_scenario_predictions_date ON race_scenario_predictions(race_date, venue_code, race_no)")
                db.execute("CREATE INDEX IF NOT EXISTS idx_scenario_evaluations_date ON race_scenario_evaluations(race_date, scenario_key)")
                db.execute("""CREATE TABLE IF NOT EXISTS fund_records (
                    record_key TEXT PRIMARY KEY,
                    race_date TEXT NOT NULL,
                    venue_code TEXT NOT NULL,
                    race_no INTEGER NOT NULL,
                    stake INTEGER NOT NULL DEFAULT 0,
                    payout INTEGER NOT NULL DEFAULT 0,
                    odds REAL,
                    heads_json TEXT NOT NULL DEFAULT '[]',
                    tickets_json TEXT NOT NULL DEFAULT '[]',
                    actual_order_json TEXT,
                    settlement_source TEXT,
                    settled INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                )""")
                db.execute("CREATE INDEX IF NOT EXISTS idx_fund_records_date ON fund_records(race_date, venue_code)")
                db.execute("""CREATE TABLE IF NOT EXISTS fund_memos (
                    record_key TEXT PRIMARY KEY,
                    race_date TEXT NOT NULL,
                    venue_code TEXT NOT NULL,
                    race_no INTEGER NOT NULL,
                    tickets_json TEXT NOT NULL DEFAULT '[]',
                    combined_odds REAL,
                    total_stake INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                )""")
                db.execute("CREATE INDEX IF NOT EXISTS idx_fund_memos_date ON fund_memos(race_date, venue_code)")
                # Model-specific funds are provisioned with the shared history schema,
                # never lazily created by a read or save request.
                db.execute("""CREATE TABLE IF NOT EXISTS model_fund_records (
                    record_id TEXT PRIMARY KEY,
                    race_date TEXT NOT NULL,
                    venue_code TEXT NOT NULL,
                    race_no INTEGER NOT NULL,
                    model_key TEXT NOT NULL,
                    record_type TEXT NOT NULL,
                    stake INTEGER NOT NULL,
                    payout INTEGER NOT NULL DEFAULT 0,
                    tickets_json TEXT NOT NULL DEFAULT '[]',
                    note TEXT,
                    source_label TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                )""")
                # Persist resumable New AI bulk-generation jobs on both SQLite
                # and PostgreSQL. The table must exist before startup recovery runs.
                db.execute("""CREATE TABLE IF NOT EXISTS new_ai_bulk_jobs (
                    job_id TEXT PRIMARY KEY,
                    race_date TEXT NOT NULL,
                    status TEXT NOT NULL,
                    total INTEGER NOT NULL DEFAULT 0,
                    processed INTEGER NOT NULL DEFAULT 0,
                    saved INTEGER NOT NULL DEFAULT 0,
                    already_saved INTEGER NOT NULL DEFAULT 0,
                    skipped INTEGER NOT NULL DEFAULT 0,
                    failed INTEGER NOT NULL DEFAULT 0,
                    current_json TEXT NOT NULL DEFAULT 'null',
                    targets_json TEXT NOT NULL DEFAULT '[]',
                    skip_reasons_json TEXT NOT NULL DEFAULT '[]',
                    skip_reason_counts_json TEXT NOT NULL DEFAULT '{}',
                    errors_json TEXT NOT NULL DEFAULT '[]',
                    updated_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT
                )""")
                db.execute("CREATE INDEX IF NOT EXISTS idx_new_ai_bulk_jobs_status_created ON new_ai_bulk_jobs(status, updated_at)")
                if self._db_backend == "PostgreSQL":
                    # Avoid issuing ALTER TABLE on every worker restart. Even
                    # ADD COLUMN IF NOT EXISTS takes an AccessExclusiveLock when
                    # the column already exists, which can deadlock with live writes.
                    existing_columns = {
                        (row[0], row[1]) for row in db.execute("""
                            SELECT table_name, column_name
                            FROM information_schema.columns
                            WHERE table_schema = current_schema()
                              AND table_name IN (
                                  'fund_records', 'race_predictions',
                                  'race_evaluations', 'race_scenario_predictions',
                                  'model_fund_records'
                              )
                        """).fetchall()
                    }
                    def ensure_pg_column(table, column, definition):
                        if (table, column) not in existing_columns:
                            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
                            existing_columns.add((table, column))
                    ensure_pg_column("fund_records", "settled", "INTEGER NOT NULL DEFAULT 0")
                    ensure_pg_column("fund_records", "record_type", "TEXT NOT NULL DEFAULT 'real'")
                    ensure_pg_column("model_fund_records", "source_label", "TEXT NOT NULL DEFAULT ''")
                else:
                    fund_columns = {row[1] for row in db.execute("PRAGMA table_info(fund_records)").fetchall()}
                    if "settled" not in fund_columns:
                        db.execute("ALTER TABLE fund_records ADD COLUMN settled INTEGER NOT NULL DEFAULT 0")
                    if "record_type" not in fund_columns:
                        db.execute("ALTER TABLE fund_records ADD COLUMN record_type TEXT NOT NULL DEFAULT 'real'")
                    model_fund_columns = {row[1] for row in db.execute("PRAGMA table_info(model_fund_records)").fetchall()}
                    if "source_label" not in model_fund_columns:
                        db.execute("ALTER TABLE model_fund_records ADD COLUMN source_label TEXT NOT NULL DEFAULT ''")
                db.execute("CREATE INDEX IF NOT EXISTS idx_model_fund_records_period ON model_fund_records(race_date, record_type, model_key)")
                # User confirmed this exact row was a test entry, not a real purchase.
                db.execute("UPDATE fund_records SET record_type='test' WHERE record_key='20261209-19-6' AND stake=8000 AND payout=0")
                if self._db_backend == "PostgreSQL":
                    # Reuse the catalog snapshot above: repeatedly executing
                    # IF NOT EXISTS still takes strong table locks on PostgreSQL.
                    ensure_pg_column("race_predictions", "predicted_tickets_json", "TEXT NOT NULL DEFAULT '[]'")
                    ensure_pg_column("race_predictions", "combined_odds", "DOUBLE PRECISION")
                    ensure_pg_column("race_predictions", "stake_tier", "TEXT")
                    ensure_pg_column("race_predictions", "feature_evidence_json", "TEXT NOT NULL DEFAULT '{}'")
                    ensure_pg_column("race_predictions", "prediction_source", "TEXT NOT NULL DEFAULT 'legacy'")
                    ensure_pg_column("race_evaluations", "head_candidate_hit", "INTEGER NOT NULL DEFAULT 0")
                    ensure_pg_column("race_evaluations", "rideside_hit", "INTEGER NOT NULL DEFAULT 0")
                    ensure_pg_column("race_scenario_predictions", "combined_odds", "DOUBLE PRECISION")
                else:
                    prediction_columns = {row[1] for row in db.execute("PRAGMA table_info(race_predictions)").fetchall()}
                    evaluation_columns = {row[1] for row in db.execute("PRAGMA table_info(race_evaluations)").fetchall()}
                    if "feature_evidence_json" not in prediction_columns:
                        db.execute("ALTER TABLE race_predictions ADD COLUMN feature_evidence_json TEXT NOT NULL DEFAULT '{}'")
                    if "prediction_source" not in prediction_columns:
                        db.execute("ALTER TABLE race_predictions ADD COLUMN prediction_source TEXT NOT NULL DEFAULT 'legacy'")
                    if "predicted_tickets_json" not in prediction_columns:
                        db.execute("ALTER TABLE race_predictions ADD COLUMN predicted_tickets_json TEXT NOT NULL DEFAULT '[]'")
                    if "combined_odds" not in prediction_columns:
                        db.execute("ALTER TABLE race_predictions ADD COLUMN combined_odds REAL")
                    if "stake_tier" not in prediction_columns:
                        db.execute("ALTER TABLE race_predictions ADD COLUMN stake_tier TEXT")
                    if "head_candidate_hit" not in evaluation_columns:
                        db.execute("ALTER TABLE race_evaluations ADD COLUMN head_candidate_hit INTEGER NOT NULL DEFAULT 0")
                    if "rideside_hit" not in evaluation_columns:
                        db.execute("ALTER TABLE race_evaluations ADD COLUMN rideside_hit INTEGER NOT NULL DEFAULT 0")
                    scenario_columns = {row[1] for row in db.execute("PRAGMA table_info(race_scenario_predictions)").fetchall()}
                    if "combined_odds" not in scenario_columns:
                        db.execute("ALTER TABLE race_scenario_predictions ADD COLUMN combined_odds REAL")


            self._db_available = True
        except Exception as exc:
            self._db_available = False
            if not self._db_error:
                message = str(exc).replace(self._database_url, "[DATABASE_URL]")
                self._db_error = f"{type(exc).__name__}: {message[:500]}"
            logger.error("DATABASE_INITIALIZATION_FAILED backend=%s error=%s", self._db_backend, self._db_error)
        else:
            self._db_error = None
            logger.info("DATABASE_INITIALIZATION_OK backend=%s", self._db_backend)

    def _retry_database_after_deadlock(self):
        """Recover any unavailable database worker after a transient startup/connectivity failure."""
        if self._db_available:
            return True
        now = monotonic()
        # A failed worker must not remain permanently unavailable just because its
        # first startup error was not literally a PostgreSQL deadlock.
        if now - self._db_recovery_last_attempt < 15:
            return False
        with self._db_recovery_lock:
            if self._db_available:
                return True
            now = monotonic()
            if now - self._db_recovery_last_attempt < 15:
                return False
            self._db_recovery_last_attempt = now
            reason = "deadlock" if "deadlock detected" in str(self._db_error or "").lower() else "transient_database_unavailable"
            logger.warning("DATABASE_INITIALIZATION_RETRY backend=%s reason=%s", self._db_backend, reason)
            self._init_history_db()
            return self._db_available

    def save_odds_snapshot_history(self, race_date: str, venue: int, race_no: int, payload: dict):
        """Append each complete capture to history under its actual market phase."""
        self._retry_database_after_deadlock()
        if not self._db_available:
            return False
        phase = str(payload.get("capture_phase") or payload.get("odds_phase") or "live")
        if phase not in {"live", "closing"}:
            phase = "live"
        phase_key = "closing" if phase == "closing" else "live"
        phase_odds = payload.get(f"{phase_key}_odds") or (
            payload.get("odds") if str(payload.get("odds_phase") or "live") == phase else {}
        )
        phase_time = payload.get(f"{phase_key}_fetched_at") or payload.get("fetched_at")
        captured_at = str(phase_time or datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds"))
        source = str(payload.get("source") or "unknown")
        if not isinstance(phase_odds, dict) or not phase_odds:
            return False
        history_payload = dict(payload)
        history_payload.update({
            "odds_phase": phase,
            "capture_phase": phase,
            "odds": phase_odds,
            "fetched_at": captured_at,
        })
        try:
            with self._db_connect() as db:
                target = payload.get("capture_target_minutes")
                if target is not None and len(phase_odds) >= 120:
                    # Serialize the complete-history check and insert across all
                    # Render instances. Keep the lock in this same DB transaction.
                    lock_key = f"odds-history:{race_date}:{venue:02d}:{race_no}:{phase}:{target}"
                    if getattr(db, "postgres", False):
                        db.execute(
                            "SELECT pg_advisory_xact_lock(hashtext(?))",
                            (lock_key,)
                        )
                    else:
                        # SQLite's deferred transaction can let concurrent readers
                        # both pass the duplicate check; reserve the write lock first.
                        db.execute("BEGIN IMMEDIATE")
                    existing_rows = db.execute("""
                        SELECT payload_json FROM race_odds_snapshot_history
                        WHERE race_date=? AND venue_code=? AND race_no=? AND odds_phase=?
                        ORDER BY captured_at DESC
                    """, (race_date, f"{venue:02d}", race_no, phase)).fetchall()
                    for existing_row in existing_rows:
                        try:
                            existing_payload = json.loads(existing_row[0] or "{}")
                            existing_odds = existing_payload.get("odds") or {}
                            if (str(existing_payload.get("capture_target_minutes")) == str(target)
                                    and isinstance(existing_odds, dict) and len(existing_odds) >= 120):
                                logger.info(
                                    "ODDS_HISTORY_DUPLICATE_TARGET_SKIPPED date=%s venue=%s race=%s phase=%s target=%s",
                                    race_date, venue, race_no, phase, target
                                )
                                return True
                        except (TypeError, ValueError, IndexError):
                            continue
                # Freeze the allocation memo and model predictions at T-10/T-5.
                # This is append-only context: never update fund_memos or prior history.
                target_value = payload.get("capture_target_minutes")
                if phase == "live" and str(target_value) in {"5", "10"}:
                    def _checkpoint_json(raw, fallback):
                        try:
                            value = json.loads(raw) if raw else fallback
                        except (TypeError, ValueError):
                            return fallback
                        return value if isinstance(value, type(fallback)) else fallback

                    memo_row = None
                    model_rows = []

                    # PostgreSQL marks the whole transaction failed after a SQL error.
                    # Isolate each optional lookup so a missing table cannot prevent
                    # the required odds-history INSERT that follows.
                    try:
                        db.execute("SAVEPOINT odds_checkpoint_memo")
                        memo_row = db.execute("""
                            SELECT tickets_json, combined_odds, total_stake, updated_at
                            FROM fund_memos
                            WHERE race_date=? AND venue_code=? AND race_no=?
                        """, (race_date, f"{venue:02d}", race_no)).fetchone()
                        db.execute("RELEASE SAVEPOINT odds_checkpoint_memo")
                    except Exception as exc:
                        try:
                            db.execute("ROLLBACK TO SAVEPOINT odds_checkpoint_memo")
                            db.execute("RELEASE SAVEPOINT odds_checkpoint_memo")
                        except Exception:
                            logger.exception("ODDS_CHECKPOINT_MEMO_SAVEPOINT_RECOVERY_FAILED")
                        logger.warning("ODDS_CHECKPOINT_MEMO_UNAVAILABLE: %s", exc)
                    try:
                        db.execute("SAVEPOINT odds_checkpoint_models")
                        model_rows = db.execute("""
                            SELECT model_key, heads_json, ranking_json, tickets_json,
                                   combined_odds, source_label, saved_at
                            FROM model_race_predictions
                            WHERE race_date=? AND venue_code=? AND race_no=?
                            ORDER BY model_key
                        """, (race_date, f"{venue:02d}", race_no)).fetchall()
                        db.execute("RELEASE SAVEPOINT odds_checkpoint_models")
                    except Exception as exc:
                        try:
                            db.execute("ROLLBACK TO SAVEPOINT odds_checkpoint_models")
                            db.execute("RELEASE SAVEPOINT odds_checkpoint_models")
                        except Exception:
                            logger.exception("ODDS_CHECKPOINT_MODELS_SAVEPOINT_RECOVERY_FAILED")
                        logger.warning("ODDS_CHECKPOINT_MODELS_UNAVAILABLE: %s", exc)
                    checkpoint_context = {
                        "captured_at": captured_at,
                        "target_minutes": int(target_value),
                        "fund_memo": None if not memo_row else {
                            "tickets": _checkpoint_json(memo_row[0], []),
                            "combined_odds": memo_row[1],
                            "total_stake": int(memo_row[2] or 0),
                            "updated_at": memo_row[3],
                        },
                        "model_predictions": [{
                            "model_key": row[0],
                            "heads": _checkpoint_json(row[1], []),
                            "ranking": _checkpoint_json(row[2], []),
                            "tickets": _checkpoint_json(row[3], []),
                            "combined_odds": row[4],
                            "source_label": row[5],
                            "saved_at": row[6],
                        } for row in model_rows],
                    }
                    history_payload["checkpoint_context"] = checkpoint_context
                db.execute("""
                    INSERT INTO race_odds_snapshot_history
                    (race_date, venue_code, race_no, captured_at, odds_phase, payload_json, source)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (race_date, f"{venue:02d}", race_no, captured_at, phase,
                      json.dumps(history_payload, ensure_ascii=False), source))
                if phase == "live" and len(phase_odds) >= 120:
                    scenario_rows = db.execute("""
                        SELECT scenario_key, tickets_json FROM race_scenario_predictions
                        WHERE race_date=? AND venue_code=? AND race_no=?
                    """, (race_date, f"{venue:02d}", race_no)).fetchall()
                    for scenario_key, raw_tickets in scenario_rows:
                        try:
                            tickets = json.loads(raw_tickets or "[]")
                            inverse_sum = 0.0
                            complete = bool(tickets)
                            for ticket in tickets:
                                raw_value = phase_odds.get(str(ticket))
                                if isinstance(raw_value, dict):
                                    raw_value = raw_value.get("odds") or raw_value.get("value")
                                value = float(str(raw_value).replace(",", "")) if raw_value not in (None, "") else 0.0
                                if value <= 0:
                                    complete = False
                                    break
                                inverse_sum += 1.0 / value
                            combined = round(1.0 / inverse_sum, 3) if complete and inverse_sum > 0 else None
                            db.execute("""
                                UPDATE race_scenario_predictions SET combined_odds=?
                                WHERE race_date=? AND venue_code=? AND race_no=? AND scenario_key=?
                            """, (combined, race_date, f"{venue:02d}", race_no, scenario_key))
                        except (TypeError, ValueError, ZeroDivisionError):
                            continue
            return True
        except Exception as exc:
            logger.warning("ODDS_SNAPSHOT_HISTORY_SAVE_FAILED: %s", str(exc)[:240])
            return False

    def save_odds_snapshot(self, race_date: str, venue: int, race_no: int, payload: dict):
        """Persist live and closing markets independently; ignore stale phase updates."""
        self._retry_database_after_deadlock()
        if not self._db_available:
            logger.warning("ODDS_SNAPSHOT_SAVE_SKIPPED database_unavailable error=%s", str(self._db_error or "unknown")[:240])
            return False
        collected_at = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
        source = str(payload.get("source") or "unknown")

        def parse_stamp(value):
            if not value:
                return None
            try:
                parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=ZoneInfo("Asia/Tokyo"))
                return parsed.astimezone(ZoneInfo("Asia/Tokyo"))
            except (TypeError, ValueError):
                return None

        try:
            with self._db_connect() as db:
                row = db.execute("""
                    SELECT payload_json FROM race_odds_snapshots
                    WHERE race_date=? AND venue_code=? AND race_no=?
                """, (race_date, f"{venue:02d}", race_no)).fetchone()
                try:
                    existing = json.loads(row[0] or "{}") if row else {}
                except (TypeError, ValueError, IndexError):
                    existing = {}
                existing = existing if isinstance(existing, dict) else {}

                existing_live = existing.get("live_odds") or (
                    existing.get("odds", {}) if existing.get("odds_phase") != "closing" else {}
                )
                existing_closing = existing.get("closing_odds") or (
                    existing.get("odds", {}) if existing.get("odds_phase") == "closing" else {}
                )
                existing_live_at = parse_stamp(existing.get("live_fetched_at") or (
                    existing.get("fetched_at") if existing_live else None
                ))
                existing_closing_at = parse_stamp(existing.get("closing_fetched_at") or (
                    existing.get("fetched_at") if existing_closing else None
                ))

                capture_phase = str(payload.get("capture_phase") or payload.get("odds_phase") or "live")
                if capture_phase not in {"live", "closing"}:
                    capture_phase = "live"

                incoming_live = payload.get("live_odds") or (
                    payload.get("odds", {}) if capture_phase == "live" else {}
                )
                incoming_closing = payload.get("closing_odds") or (
                    payload.get("odds", {}) if capture_phase == "closing" else {}
                )
                incoming_live_at = parse_stamp(payload.get("live_fetched_at") or (
                    payload.get("fetched_at") if capture_phase == "live" else None
                ))
                incoming_closing_at = parse_stamp(payload.get("closing_fetched_at") or (
                    payload.get("fetched_at") if capture_phase == "closing" else None
                ))

                live_updated = (
                    isinstance(incoming_live, dict) and bool(incoming_live) and incoming_live_at is not None
                    and (not existing_live or existing_live_at is None or incoming_live_at > existing_live_at)
                )
                closing_updated = (
                    isinstance(incoming_closing, dict) and bool(incoming_closing) and incoming_closing_at is not None
                    and (not existing_closing or existing_closing_at is None or incoming_closing_at > existing_closing_at)
                )
                if row and not live_updated and not closing_updated:
                    logger.info(
                        "ODDS_SNAPSHOT_OLDER_WRITE_SKIPPED date=%s venue=%s race=%s capture_phase=%s",
                        race_date, venue, race_no, capture_phase
                    )
                    return True

                merged = dict(existing)
                merged.update(payload)
                live_odds = incoming_live if live_updated else existing_live
                closing_odds = incoming_closing if closing_updated else existing_closing
                live_fetched_at = (
                    payload.get("live_fetched_at") or payload.get("fetched_at")
                    if live_updated else existing.get("live_fetched_at") or (
                        existing.get("fetched_at") if existing_live else None
                    )
                )
                closing_fetched_at = (
                    payload.get("closing_fetched_at") or payload.get("fetched_at")
                    if closing_updated else existing.get("closing_fetched_at") or (
                        existing.get("fetched_at") if existing_closing else None
                    )
                )
                merged.update({
                    "live_odds": live_odds or {},
                    "live_fetched_at": live_fetched_at,
                    "closing_odds": closing_odds or {},
                    "closing_fetched_at": closing_fetched_at,
                    "odds_phase": "closing" if closing_odds else "live",
                    "odds": closing_odds if closing_odds else live_odds,
                    "fetched_at": closing_fetched_at if closing_odds else live_fetched_at,
                    "capture_phase": capture_phase,
                })
                if live_updated:
                    merged["live_scratched_boats"] = payload.get(
                        "live_scratched_boats", payload.get("scratched_boats", [])
                    )
                if closing_updated:
                    merged["closing_scratched_boats"] = payload.get(
                        "closing_scratched_boats", payload.get("scratched_boats", [])
                    )
                merged_source = str(payload.get("source") if (live_updated or closing_updated) else existing.get("source") or source)
                db.execute("""
                    INSERT INTO race_odds_snapshots
                    (race_date, venue_code, race_no, payload_json, source, collected_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT (race_date, venue_code, race_no) DO UPDATE SET
                    payload_json=excluded.payload_json, source=excluded.source,
                    collected_at=excluded.collected_at
                """, (race_date, f"{venue:02d}", race_no,
                      json.dumps(merged, ensure_ascii=False), merged_source, collected_at))

                prediction = db.execute("""
                    SELECT predicted_tickets_json, feature_evidence_json
                    FROM race_predictions
                    WHERE race_date=? AND venue_code=? AND race_no=?
                """, (race_date, f"{venue:02d}", race_no)).fetchone()
                if prediction:
                    try:
                        tickets = json.loads(prediction[0] or "[]")
                        evidence = json.loads(prediction[1] or "{}")
                    except (TypeError, ValueError):
                        tickets, evidence = [], {}
                    total = _complete_combined_odds(tickets, live_odds or {})
                    if total is not None:
                        evidence = evidence if isinstance(evidence, dict) else {}
                        evidence["odds_snapshot"] = {
                            "combined_odds": total,
                            "ticket_count": len(tickets),
                            "source": merged_source,
                            "captured_at": str(live_fetched_at or collected_at),
                            "phase": "live",
                        }
                        db.execute("""
                            UPDATE race_predictions
                            SET combined_odds=?, feature_evidence_json=?
                            WHERE race_date=? AND venue_code=? AND race_no=?
                        """, (total, json.dumps(evidence, ensure_ascii=False),
                              race_date, f"{venue:02d}", race_no))
            return True
        except Exception as exc:
            logger.warning("ODDS_SNAPSHOT_SAVE_FAILED: %s", str(exc)[:240])
            return False

    def get_odds_snapshot(self, race_date: str, venue: int, race_no: int):
        """Load the last persisted odds snapshot, including its original observation time."""
        self._retry_database_after_deadlock()
        if not self._db_available:
            return None
        try:
            with self._db_connect() as db:
                db.row_factory = sqlite3.Row
                row = db.execute("""
                    SELECT payload_json, source, collected_at FROM race_odds_snapshots
                    WHERE race_date=? AND venue_code=? AND race_no=?
                """, (race_date, f"{venue:02d}", race_no)).fetchone()
            if not row:
                return None
            payload = json.loads(row["payload_json"])
            payload["persisted_at"] = row["collected_at"]
            payload["persistence"] = "PostgreSQL/SQLite"
            return payload
        except Exception as exc:
            logger.warning("ODDS_SNAPSHOT_READ_FAILED: %s", str(exc)[:240])
            return None

    def save_odds_watch(self, race_date: str, venue: int, race_no: int, watch: dict):
        self._retry_database_after_deadlock()
        if not self._db_available:
            return False
        try:
            with self._db_connect() as db:
                db.execute("""
                    INSERT INTO odds_background_watchlist
                    (race_date, venue_code, race_no, heads_json, created_at, last_success, last_error)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (race_date, venue_code, race_no) DO UPDATE SET
                    heads_json=excluded.heads_json, created_at=excluded.created_at,
                    last_success=excluded.last_success, last_error=excluded.last_error
                """, (race_date, f"{venue:02d}", race_no, json.dumps(watch.get("heads", [])),
                      float(watch.get("created_at", 0.0)), watch.get("last_success"), watch.get("last_error")))
            return True
        except Exception as exc:
            logger.warning("ODDS_WATCH_SAVE_FAILED: %s", str(exc)[:240])
            return False

    def load_odds_watches(self, race_date: str):
        if not self._db_available:
            return []
        try:
            with self._db_connect() as db:
                db.row_factory = sqlite3.Row
                rows = db.execute("""
                    SELECT venue_code, race_no, heads_json, created_at, last_success, last_error
                    FROM odds_background_watchlist WHERE race_date=?
                """, (race_date,)).fetchall()
            return [{"venue": int(row["venue_code"]), "race_no": int(row["race_no"]),
                     "heads": json.loads(row["heads_json"]), "created_at": float(row["created_at"]),
                     "last_success": row["last_success"], "last_error": row["last_error"]} for row in rows]
        except Exception as exc:
            logger.warning("ODDS_WATCH_LOAD_FAILED: %s", str(exc)[:240])
            return []

    def delete_odds_watch(self, race_date: str, venue: int, race_no: int):
        if not self._db_available:
            return False
        try:
            with self._db_connect() as db:
                db.execute("DELETE FROM odds_background_watchlist WHERE race_date=? AND venue_code=? AND race_no=?",
                           (race_date, f"{venue:02d}", race_no))
            return True
        except Exception as exc:
            logger.warning("ODDS_WATCH_DELETE_FAILED: %s", str(exc)[:240])
            return False

    def record_odds_update(self, race_date: str, venue: int, race_no: int, *, source: str, success: bool, odds_count: int = 0, error: str | None = None, observed_at: str | None = None):
        if not self._db_available:
            return False
        stamp = observed_at or datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
        try:
            with self._db_connect() as db:
                db.execute("""
                    INSERT INTO odds_update_status
                    (race_date, venue_code, race_no, last_attempt, last_success, source, error, odds_count)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (race_date, venue_code, race_no) DO UPDATE SET
                    last_attempt=excluded.last_attempt,
                    last_success=CASE WHEN excluded.last_success IS NOT NULL THEN excluded.last_success ELSE odds_update_status.last_success END,
                    source=excluded.source, error=excluded.error, odds_count=excluded.odds_count
                """, (race_date, f"{venue:02d}", race_no, stamp, stamp if success else None, source, error, int(odds_count)))
                db.execute("""
                    INSERT INTO odds_capture_attempts
                    (race_date, venue_code, race_no, attempted_at, succeeded, source, error, odds_count)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (race_date, f"{venue:02d}", race_no, stamp, bool(success), source, error, int(odds_count)))
                # Keep the transient watchlist status aligned with the durable update status.
                db.execute("""
                    UPDATE odds_background_watchlist
                    SET last_success=CASE
                            WHEN ? AND (last_success IS NULL OR last_success < ?) THEN ?
                            ELSE last_success
                        END,
                        last_error=?
                    WHERE race_date=? AND venue_code=? AND race_no=?
                """, (bool(success), stamp, stamp if success else None, error,
                      race_date, f"{venue:02d}", race_no))
            return True
        except Exception as exc:
            logger.warning("ODDS_UPDATE_STATUS_SAVE_FAILED: %s", str(exc)[:240])
            return False

    def get_daily_data_coverage(self, race_date: str):
        """Read-only daily coverage summary for predictions, results, evaluations and odds."""
        if not self._db_available:
            return {"enabled": False, "date": race_date, "error": "database_unavailable"}
        try:
            datetime.strptime(str(race_date), "%Y%m%d")
            with self._db_connect() as db:
                predictions = int(db.execute(
                    "SELECT COUNT(*) FROM race_predictions WHERE race_date=?", (race_date,)
                ).fetchone()[0] or 0)
                results = int(db.execute(
                    "SELECT COUNT(*) FROM race_results WHERE race_date=?", (race_date,)
                ).fetchone()[0] or 0)
                evaluations = int(db.execute(
                    "SELECT COUNT(*) FROM race_evaluations WHERE race_date=?", (race_date,)
                ).fetchone()[0] or 0)
                auto_predictions = int(db.execute(
                    "SELECT COUNT(*) FROM race_predictions WHERE race_date=? AND prediction_source='auto'",
                    (race_date,)
                ).fetchone()[0] or 0)
                odds_snapshots = int(db.execute(
                    "SELECT COUNT(DISTINCT (venue_code, race_no)) FROM race_odds_snapshots WHERE race_date=?",
                    (race_date,)
                ).fetchone()[0] or 0)
                odds_attempted, odds_success = db.execute(
                    """SELECT COUNT(*), COUNT(*) FILTER (WHERE succeeded=TRUE)
                       FROM odds_capture_attempts WHERE race_date=?""", (race_date,)
                ).fetchone()
                t10_attempted, t10_success = db.execute(
                    """SELECT COUNT(*), COUNT(*) FILTER (WHERE succeeded=TRUE)
                       FROM odds_capture_attempts
                       WHERE race_date=? AND source LIKE ?""", (race_date, "%締切10分前%")
                ).fetchone()
                t5_attempted, t5_success = db.execute(
                    """SELECT COUNT(*), COUNT(*) FILTER (WHERE succeeded=TRUE)
                       FROM odds_capture_attempts
                       WHERE race_date=? AND source LIKE ?""", (race_date, "%締切5分前%")
                ).fetchone()
                failure_rows = db.execute(
                    """SELECT venue_code, race_no, source, error, odds_count
                       FROM odds_capture_attempts
                       WHERE race_date=? AND succeeded=FALSE
                       ORDER BY attempted_at DESC LIMIT 10""", (race_date,)
                ).fetchall()
            return {
                "enabled": True, "date": race_date,
                "predictions": predictions, "auto_predictions": auto_predictions,
                "results": results, "evaluations": evaluations,
                "results_without_evaluation": max(0, results - evaluations),
                "predictions_without_result": max(0, predictions - results),
                "odds_snapshots": odds_snapshots,
                "odds_attempted": int(odds_attempted or 0),
                "odds_success": int(odds_success or 0),
                "odds_t10_attempted": int(t10_attempted or 0),
                "odds_t10_success": int(t10_success or 0),
                "odds_t5_attempted": int(t5_attempted or 0),
                "odds_t5_success": int(t5_success or 0),
                "odds_failures": [
                    {"venue_code": str(row[0]), "race_no": int(row[1]),
                     "source": str(row[2] or ""), "error": str(row[3] or ""),
                     "odds_count": int(row[4] or 0)}
                    for row in failure_rows
                ],
            }
        except Exception as exc:
            logger.exception("DAILY_DATA_COVERAGE_FAILED date=%s", race_date)
            return {"enabled": False, "date": race_date,
                    "error": f"{type(exc).__name__}: {str(exc)[:160]}"}

    def get_odds_update_status(self, race_date: str, venue: int, race_no: int):
        if not self._db_available:
            return None
        try:
            with self._db_connect() as db:
                db.row_factory = sqlite3.Row
                row = db.execute("""
                    SELECT last_attempt, last_success, source, error, odds_count
                    FROM odds_update_status WHERE race_date=? AND venue_code=? AND race_no=?
                """, (race_date, f"{venue:02d}", race_no)).fetchone()
            return ({"last_attempt": row["last_attempt"], "last_success": row["last_success"],
                     "source": row["source"], "error": row["error"], "odds_count": row["odds_count"]}
                    if row else None)
        except Exception as exc:
            logger.warning("ODDS_UPDATE_STATUS_READ_FAILED: %s", str(exc)[:240])
            return None

    def _save_history_rows(self, racer_number: int, rows: list[dict]):
        if not self._db_available:
            return
        collected_at = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat()
        try:
            with self._db_connect() as db:
                db.executemany("""
                    INSERT INTO racer_history
                    (racer_number, race_date, venue_code, lane, finish, source, collected_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (racer_number, race_date, venue_code, lane, finish)
                    DO UPDATE SET source=excluded.source, collected_at=excluded.collected_at
                """, [
                    (int(racer_number), row["date"].strftime("%Y-%m-%d"),
                     str(row.get("venue") or ""), str(row.get("lane") or ""),
                     str(row.get("place") or ""), "艇愛ボートレースDB", collected_at)
                    for row in rows
                ])
        except sqlite3.Error:
            self._db_available = False

    def _history_cache_is_fresh(self, racer_number: int):
        """Refresh persisted racer CSV at most once per day, without freezing old history forever."""
        if not self._db_available:
            return False
        try:
            with self._db_connect() as db:
                row = db.execute(
                    "SELECT MAX(collected_at) FROM racer_history WHERE racer_number=?",
                    (int(racer_number),),
                ).fetchone()
            stamp = row[0] if row else None
            if not stamp:
                return False
            collected = datetime.fromisoformat(str(stamp))
            if collected.tzinfo is None:
                collected = collected.replace(tzinfo=ZoneInfo("Asia/Tokyo"))
            age = (datetime.now(ZoneInfo("Asia/Tokyo")) - collected.astimezone(ZoneInfo("Asia/Tokyo"))).total_seconds()
            return 0 <= age < 86400
        except (sqlite3.Error, TypeError, ValueError, OverflowError):
            return False

    def _load_history_rows(self, racer_number: int):
        if not self._db_available:
            return []
        try:
            with self._db_connect() as db:
                rows = db.execute("""
                    SELECT race_date, venue_code, lane, finish
                    FROM racer_history WHERE racer_number=? ORDER BY race_date DESC
                """, (int(racer_number),)).fetchall()
            saved = []
            for race_date, venue, lane, finish in rows:
                try:
                    date_value = datetime.strptime(race_date, "%Y-%m-%d").date()
                    finish_value = int(finish) if str(finish).isdigit() else str(finish)
                    saved.append({"date": date_value, "place": finish_value, "venue": venue, "lane": lane})
                except (TypeError, ValueError):
                    continue
            return saved
        except sqlite3.Error:
            self._db_available = False
            return []

    def get_official_k_backtest(self, days: int = 90):
        """Evaluate official K history in bounded daily batches to cap memory use.

        The K-file start_timing is actual race ST, so it is deliberately excluded
        to prevent post-start information leakage into a pre-race evaluation.
        """
        if not self._db_available:
            raise ProviderNotConfigured("履歴データベースを利用できません。Supabase PostgreSQLの接続を確認してください。")
        if not 1 <= int(days) <= 365:
            raise ProviderNotConfigured("検証期間は1〜365日で指定してください。")
        today = datetime.now(ZoneInfo("Asia/Tokyo")).date()
        start_date = today - timedelta(days=int(days))
        end_date = today - timedelta(days=1)
        start = start_date.strftime("%Y%m%d")
        end = end_date.strftime("%Y%m%d")
        tested = head_hits = candidate_hits = rideside_hits = 0
        venue_stats = {}
        with self._db_connect() as db:
            files = db.execute("""
                SELECT COUNT(*), COALESCE(SUM(records_count),0)
                FROM official_k_files
                WHERE file_date>=? AND file_date<=? AND status='complete'
            """, (start, end)).fetchone()
            day = start_date
            while day <= end_date:
                rows = db.execute("""
                    SELECT race_date, venue_code, race_no, boat_no, course_no, exhibition_time, finish
                    FROM official_k_results
                    WHERE race_date=?
                    ORDER BY venue_code, race_no, boat_no,
                             CASE WHEN exhibition_time IS NULL THEN 1 ELSE 0 END,
                             exhibition_time, finish, course_no
                """, (day.strftime("%Y%m%d"),)).fetchall()
                grouped = {}
                for race_date, venue, race_no, boat, course, exhibition, finish in rows:
                    venue_text = str(venue).strip()
                    venue_key = venue_text.zfill(2) if venue_text.isdigit() else venue_text
                    key = (venue_key, int(race_no))
                    boat_row = {
                        "boat": int(boat),
                        "course": int(course) if course is not None else None,
                        "exhibition": float(exhibition) if exhibition is not None else None,
                        "finish": int(finish) if str(finish).isdigit() else None,
                    }
                    race_boats = grouped.setdefault(key, {})
                    previous = race_boats.get(boat_row["boat"])
                    completeness = lambda item: int(item["exhibition"] is not None) + int(item["finish"] is not None)
                    if previous is None or completeness(boat_row) > completeness(previous):
                        race_boats[boat_row["boat"]] = boat_row
                for (venue, _race_no), boat_map in grouped.items():
                    boats = list(boat_map.values())
                    if len(boats) != 6 or {boat["boat"] for boat in boats} != set(range(1, 7)):
                        continue
                    if any(boat["exhibition"] is None or boat["finish"] is None for boat in boats):
                        continue
                    if sorted(boat["finish"] for boat in boats) != [1, 2, 3, 4, 5, 6]:
                        continue
                    ranked = sorted(boats, key=lambda boat: (boat["exhibition"], boat["boat"]))
                    heads = [boat["boat"] for boat in ranked[:2]]
                    winner = next(boat["boat"] for boat in boats if boat["finish"] == 1)
                    actual = [boat["boat"] for boat in sorted(boats, key=lambda boat: boat["finish"])[:3]]
                    hit = "-".join(str(value) for value in actual) in set(candidate_tickets(heads))
                    tested += 1
                    head_hits += int(heads[0] == winner)
                    candidate_hits += int(winner in heads)
                    rideside_hits += int(hit)
                    stat = venue_stats.setdefault(venue, {"races": 0, "head_hits": 0, "candidate_hits": 0, "rideside_hits": 0})
                    stat["races"] += 1
                    stat["head_hits"] += int(heads[0] == winner)
                    stat["candidate_hits"] += int(winner in heads)
                    stat["rideside_hits"] += int(hit)
                day += timedelta(days=1)
        return {
            "period_days": int(days), "start_date": start, "end_date": end,
            "completed_files": int(files[0] or 0), "official_k_rows": int(files[1] or 0),
            "complete_races_tested": tested, "top_exhibition_head_hits": head_hits,
            "top_exhibition_head_hit_rate": round(head_hits / tested * 100, 2) if tested else None,
            "top2_head_candidate_hits": candidate_hits,
            "top2_head_candidate_hit_rate": round(candidate_hits / tested * 100, 2) if tested else None,
            "rideside_3ren_hit_count": rideside_hits,
            "rideside_3ren_hit_rate": round(rideside_hits / tested * 100, 2) if tested else None,
            "venue_stats": [
                {"venue_code": venue, **values,
                 "top_exhibition_head_hit_rate": round(values["head_hits"] / values["races"] * 100, 2) if values["races"] else None,
                 "top2_head_candidate_hit_rate": round(values["candidate_hits"] / values["races"] * 100, 2) if values["races"] else None,
                 "rideside_3ren_hit_rate": round(values["rideside_hits"] / values["races"] * 100, 2) if values["races"] else None}
                for venue, values in sorted(venue_stats.items(), key=lambda item: int(item[0]))
            ],
            "method": "Exhibition-time-only baseline: fastest boat as primary head, two fastest boats as head candidates, union of RIDE SIDE ticket patterns for those heads.",
            "limitations": [
                "Official K-file start_timing is actual race ST and is excluded to avoid using post-start information.",
                "Historical racer/motor win-rate snapshots and historical trifecta odds are not present in this dataset.",
                "This is a baseline check, not a full replay of the current KRESTIVA AI model or an ROI backtest."
            ]
        }

    def save_official_k_import_job(self, days: int, end_date: str, retry_missing: bool, state: str, error: str | None = None):
        """Persist the import request so it can be resumed after a web-process restart."""
        if not self._db_available:
            raise ProviderNotConfigured("公式データの保存先DBが利用できません。")
        stamp = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
        with self._db_connect() as db:
            db.execute("""
                INSERT INTO official_k_import_jobs
                (job_id, days, end_date, retry_missing, state, started_at, updated_at, last_error)
                VALUES (1, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    days=excluded.days, end_date=excluded.end_date,
                    retry_missing=excluded.retry_missing, state=excluded.state,
                    started_at=CASE WHEN excluded.state='queued' THEN excluded.started_at ELSE official_k_import_jobs.started_at END,
                    updated_at=excluded.updated_at, last_error=excluded.last_error
            """, (int(days), end_date, int(bool(retry_missing)), state, stamp, stamp, error))

    def get_official_k_import_job(self):
        if not self._db_available:
            return None
        try:
            with self._db_connect() as db:
                row = db.execute("""
                    SELECT days, end_date, retry_missing, state, started_at, updated_at, last_error
                    FROM official_k_import_jobs WHERE job_id=1
                """).fetchone()
            if not row:
                return None
            return {
                "days": int(row[0]), "end_date": str(row[1]),
                "retry_missing": bool(row[2]), "state": str(row[3]),
                "started_at": str(row[4]), "updated_at": str(row[5]),
                "last_error": row[6],
            }
        except Exception as exc:
            logger.warning("OFFICIAL_K_IMPORT_JOB_READ_FAILED error=%s", str(exc)[:180])
            return None

    def audit_official_k_quality(self, start_date: str, end_date: str):
        """Read-only quality audit. Reduced-field races are never auto-classified as valid."""
        if not self._db_available:
            raise ProviderNotConfigured("Official K database is unavailable.")
        if not re.fullmatch(r"\d{8}", start_date or "") or not re.fullmatch(r"\d{8}", end_date or "") or start_date > end_date:
            raise ProviderNotConfigured("Dates must use YYYYMMDD.")
        with self._db_connect() as db:
            totals = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(records_count),0) FROM official_k_files WHERE file_date BETWEEN ? AND ?",
                (start_date, end_date)
            ).fetchone()
            states = db.execute(
                "SELECT status, COUNT(*) FROM official_k_files WHERE file_date BETWEEN ? AND ? GROUP BY status",
                (start_date, end_date)
            ).fetchall()
            races = db.execute("""
                SELECT race_date, venue_code, race_no, COUNT(*) AS boats,
                       STRING_AGG(CAST(boat_no AS TEXT), ',' ORDER BY boat_no) AS boat_numbers,
                       STRING_AGG(DISTINCT finish, ',' ORDER BY finish) AS finishes
                FROM official_k_results
                WHERE race_date BETWEEN ? AND ?
                GROUP BY race_date, venue_code, race_no
                HAVING COUNT(*) < 6
                ORDER BY race_date, venue_code, race_no
            """, (start_date, end_date)).fetchall()
        items = []
        summary = {"five_boats_no_special_code": 0, "five_boats_with_special_code": 0,
                   "four_or_fewer_boats": 0}
        for row in races:
            finishes = str(row[5] or "").split(",")
            special = any(value in {"F", "K0", "K1", "L0", "L1", "S0", "S1", "S2"} for value in finishes)
            present = {int(value) for value in str(row[4] or "").split(",") if value}
            missing = [boat for boat in range(1, 7) if boat not in present]
            count = int(row[3])
            if count <= 4:
                bucket = "four_or_fewer_boats"
            elif special:
                bucket = "five_boats_with_special_code"
            else:
                bucket = "five_boats_no_special_code"
            summary[bucket] += 1
            items.append({"date": str(row[0]), "venue_code": str(row[1]), "race_no": int(row[2]),
                          "recorded_boats": count, "boat_numbers": str(row[4] or ""),
                          "missing_boat_numbers": missing, "finishes": finishes,
                          "has_special_result": special, "audit_category": bucket,
                          "verdict": "requires_official_source_check"})
        return {"range": {"start": start_date, "end": end_date},
                "file_days": int(totals[0] or 0), "file_records": int(totals[1] or 0),
                "file_status_counts": {str(row[0]): int(row[1]) for row in states},
                "races_with_fewer_than_six_boats": len(items), "summary": summary,
                "races": items,
                "note": "Read-only audit. No race is declared valid or missing without checking the official source."}

    def get_official_k_import_status(self):
        status = dict(self._official_k_import_status)
        job = self.get_official_k_import_job()
        if job:
            status["persistent_job"] = job
            if job["state"] in ("queued", "running") and not status.get("running"):
                status["running"] = True
                status["resume_pending"] = True
            elif job["state"] == "completed":
                status["job_state"] = "completed"
            elif job["state"] == "failed":
                status["job_state"] = "failed"
            # Rebuild progress from durable per-day records after a process restart.
            # Existing records are intentionally skipped by the importer, so they count.
            try:
                job_end = datetime.strptime(job["end_date"], "%Y%m%d").date()
                job_start = job_end - timedelta(days=job["days"] - 1)
                with self._db_connect() as db:
                    persisted = db.execute(
                        "SELECT COUNT(*) FROM official_k_files WHERE file_date BETWEEN ? AND ?",
                        (job_start.strftime("%Y%m%d"), job_end.strftime("%Y%m%d"))
                    ).fetchone()
                persisted_processed = min(job["days"], int(persisted[0] or 0))
                status["processed"] = max(int(status.get("processed") or 0), persisted_processed)
                status["total"] = job["days"]
                status["progress_percent"] = min(100, round(status["processed"] / job["days"] * 100)) if job["days"] else 0
                status["remaining_days"] = max(0, job["days"] - status["processed"])
                status["progress_range_start"] = job_start.strftime("%Y%m%d")
                status["progress_range_end"] = job_end.strftime("%Y%m%d")
            except Exception as exc:
                logger.warning("OFFICIAL_K_IMPORT_PROGRESS_REBUILD_FAILED error=%s", str(exc)[:180])

        status["storage_enabled"] = self._db_available
        status["storage_backend"] = self._db_backend if self._db_available else "unavailable"
        if self._db_available:
            try:
                with self._db_connect() as db:
                    totals = db.execute("SELECT COUNT(*), MIN(file_date), MAX(file_date) FROM official_k_files WHERE status='complete'").fetchone()
                    rows = db.execute("SELECT COUNT(*) FROM official_k_results").fetchone()
                    fallback = db.execute("SELECT COUNT(*) FROM official_k_files WHERE status='complete' AND note LIKE ?", ("%BoatraceOpenAPI%",)).fetchone()
                    blocked = db.execute("SELECT COUNT(*) FROM official_k_files WHERE status='blocked'").fetchone()
                    daily_files = db.execute("""
                        SELECT file_date, status, records_count, note
                        FROM official_k_files
                        ORDER BY file_date DESC
                        LIMIT 60
                    """).fetchall()
                daily_quality = []
                status.update({"completed_files": int(totals[0] or 0), "first_completed_date": totals[1], "last_completed_date": totals[2], "stored_result_rows": int(rows[0] or 0), "fallback_completed_files": int(fallback[0] or 0), "blocked_files": int(blocked[0] or 0),
                    "daily_files": [{"date": str(item[0]), "status": str(item[1]), "records": int(item[2] or 0), "note": str(item[3] or "")} for item in daily_files],
                    "daily_quality": [], "daily_quality_deferred": True})
            except Exception as exc:
                status["storage_error"] = f"{type(exc).__name__}: {str(exc)[:180]}"
        return status

    def audit_official_k_archive_bytes(self, filename: str, content: bytes):
        """Compare one official K archive with stored rows using bounded bulk reads only."""
        if not self._db_available:
            raise ProviderNotConfigured("公式データの保存先DBが利用できません。")
        safe_filename = Path(str(filename or "").strip().replace("\\", "/")).name.strip()
        match = re.search(r"k(\d{6})\.(?:lzh|lha)$", safe_filename, flags=re.IGNORECASE)
        if not match:
            raise ProviderNotConfigured("ファイル名は kYYMMDD.lzh の形式にしてください。")
        date_part = match.group(1)
        file_day = datetime.strptime("20" + date_part, "%Y%m%d").date()
        archive_name, raw_text = extract_official_k_lzh(content)
        expected = f"k{date_part}.txt"
        if Path(archive_name).name.lower() != expected:
            raise ProviderNotConfigured(f"LZH内のファイル名が想定外です: {Path(archive_name).name}")
        parsed = parse_official_k_text(raw_text.decode("cp932", errors="strict"), file_day)
        date_text = file_day.strftime("%Y%m%d")
        source_map = {(str(row["venue"]), int(row["race_no"]), int(row["boat"])): row for row in parsed}
        with self._db_connect() as db:
            db_rows = db.execute(
                "SELECT venue_code,race_no,boat_no,racer_number,finish,course_no FROM official_k_results WHERE race_date=?",
                (date_text,)
            ).fetchall()
        db_map = {(str(row[0]), int(row[1]), int(row[2])): row for row in db_rows}
        mismatches = []
        for key, row in source_map.items():
            stored = db_map.get(key)
            if stored is None:
                mismatches.append({"venue_code": key[0], "race_no": key[1], "boat_no": key[2],
                                   "issue": "missing_in_database", "source_racer_number": row["racer_number"],
                                   "source_finish": str(row["finish"])})
            elif (int(stored[3]) != int(row["racer_number"]) or str(stored[4]) != str(row["finish"])
                  or int(stored[5]) != int(row["course"])):
                mismatches.append({"venue_code": key[0], "race_no": key[1], "boat_no": key[2],
                                   "issue": "field_mismatch", "source_racer_number": row["racer_number"],
                                   "database_racer_number": stored[3], "source_finish": str(row["finish"]),
                                   "database_finish": str(stored[4]), "source_course": row["course"],
                                   "database_course": stored[5]})
        extra = [{"venue_code": key[0], "race_no": key[1], "boat_no": key[2]}
                 for key in db_map.keys() - source_map.keys()]
        return {"date": date_text, "source_records": len(source_map), "database_records": len(db_map),
                "source_only_or_mismatched": mismatches, "database_only": extra,
                "match": not mismatches and not extra,
                "note": "読み取り専用。DBへの追加・更新・削除は行っていません。"}

    def _save_official_k_rows_without_overwrite(self, db, rows, date_text: str):
        """Insert only missing K rows; persist differing same-key payloads for review."""
        if not rows:
            return {"inserted": 0, "conflicts": 0}
        existing_rows = db.execute("""
            SELECT race_date,venue_code,race_no,boat_no,racer_number,racer_name,course_no,finish,
                   motor_number,boat_number,exhibition_time,start_timing,source,collected_at
            FROM official_k_results WHERE race_date=?
        """, (date_text,)).fetchall()
        existing = {(str(r[0]),str(r[1]),int(r[2]),int(r[3]),int(r[4])):tuple(r) for r in existing_rows}
        conflicts = 0
        now = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
        for row in rows:
            key=(str(row[0]),str(row[1]),int(row[2]),int(row[3]),int(row[4]))
            old=existing.get(key)
            if old is None or list(old[5:12]) == list(row[5:12]):
                continue
            old_json=json.dumps(list(old[5:12]),ensure_ascii=False,sort_keys=True,default=str)
            new_json=json.dumps(list(row[5:12]),ensure_ascii=False,sort_keys=True,default=str)
            conflict_key=hashlib.sha256(json.dumps([key,old_json,new_json],ensure_ascii=False).encode("utf-8")).hexdigest()
            db.execute("""
                INSERT INTO official_k_import_conflicts
                (conflict_key,race_date,venue_code,race_no,boat_no,racer_number,
                 existing_payload_json,incoming_payload_json,source,detected_at)
                VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(conflict_key) DO NOTHING
            """,(conflict_key,key[0],key[1],key[2],key[3],key[4],old_json,new_json,str(row[12]),now))
            conflicts+=1
        db.executemany("""
            INSERT INTO official_k_results
            (race_date,venue_code,race_no,boat_no,racer_number,racer_name,course_no,finish,
             motor_number,boat_number,exhibition_time,start_timing,source,collected_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(race_date,venue_code,race_no,boat_no,racer_number) DO NOTHING
        """,rows)
        inserted=sum(1 for row in rows if (str(row[0]),str(row[1]),int(row[2]),int(row[3]),int(row[4])) not in existing)
        return {"inserted":inserted,"conflicts":conflicts}

    def import_official_k_archive_bytes(self, filename: str, content: bytes):
        """Import one user-downloaded official K archive into persistent history."""
        if not self._db_available:
            raise ProviderNotConfigured("公式データの保存先DBが利用できません。Supabase PostgreSQLの接続を確認してください。")
        safe_filename = Path(str(filename or "").strip().replace("\\", "/")).name.strip()
        match = re.search(r"k(\d{6})\.(?:lzh|lha)$", safe_filename, flags=re.IGNORECASE)
        if not match:
            raise ProviderNotConfigured("ファイル名は kYYMMDD.lzh の形式にしてください。")
        date_part = match.group(1)
        file_day = datetime.strptime("20" + date_part, "%Y%m%d").date()
        archive_name, raw_text = extract_official_k_lzh(content)
        expected = f"k{date_part}.txt"
        if Path(archive_name).name.lower() != expected:
            raise ProviderNotConfigured(f"LZH内のファイル名が想定外です: {Path(archive_name).name}")
        decoded = raw_text.decode("cp932", errors="strict")
        parsed = parse_official_k_text(decoded, file_day)
        unfinished = "この場の全レース終了後に登録" in decoded or "データは、全レース終了後に登録" in decoded
        collected = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
        date_text = file_day.strftime("%Y%m%d")
        with self._db_connect() as db:
            rows_to_save = [
                (date_text,row["venue"],row["race_no"],row["boat"],row["racer_number"],row["racer_name"],
                 row["course"],str(row["finish"]),row["motor_number"],row["boat_number"],
                 row["exhibition_time"],row["start_timing"],
                 "BOAT RACE公式Kファイル（手動アップロード）",collected) for row in parsed
            ]
            save_result = self._save_official_k_rows_without_overwrite(db, rows_to_save, date_text)
            db.execute("""INSERT INTO official_k_files(file_date,status,records_count,sha256,collected_at,note)
                VALUES(?,?,?,?,?,?) ON CONFLICT(file_date) DO UPDATE SET
                status=excluded.status, records_count=excluded.records_count, sha256=excluded.sha256,
                collected_at=excluded.collected_at, note=excluded.note
                WHERE official_k_files.status <> 'complete' AND excluded.status = 'complete'""",
                (date_text, "incomplete" if unfinished else "complete", len(parsed),
                 hashlib.sha256(content).hexdigest(), collected,
                 "手動アップロード。未終了の場あり" if unfinished else "手動アップロードで正常に取り込みました"))
        return {"date": date_text, "records": len(parsed), "status": "incomplete" if unfinished else "complete"}

    async def import_official_k_history(self, days: int = 183, end_date: str | None = None, retry_missing: bool = False):
        """Import one official K archive per day, sequentially, with >=2s between requests."""
        if not self._db_available:
            raise ProviderNotConfigured("公式データの保存先DBが利用できません。Supabase PostgreSQLの接続を確認してください。")
        if not 1 <= int(days) <= 365:
            raise ProviderNotConfigured("取得日数は1〜365日で指定してください。")
        today = datetime.now(ZoneInfo("Asia/Tokyo")).date()
        end = datetime.strptime(end_date, "%Y%m%d").date() if end_date else today - timedelta(days=1)
        # Allow a three-year historical backfill while keeping each
        # import batch capped at 365 days by the days argument above.
        if end >= today or end < today - timedelta(days=1100):
            raise ProviderNotConfigured("終了日は昨日以前、かつ過去1100日以内にしてください。")
        start = end - timedelta(days=int(days) - 1)
        async with self._official_k_import_lock:
            self._official_k_import_status = {"running": True, "processed": 0, "total": int(days), "last_date": None, "error": None, "fallback_days": 0, "fallback_rows": 0, "blocked_days": 0}
            self.save_official_k_import_job(int(days), end.strftime("%Y%m%d"), retry_missing, "running")
            try:
                # Read all per-day archive states in one indexed range query.
                # This avoids opening a DB connection and issuing a SELECT for
                # every calendar day during a long 365-day import.
                with self._db_connect() as db:
                    existing_files = {
                        str(row[0]): (str(row[1]), row[2], int(row[3] or 0), int(row[4] or 0))
                        for row in db.execute(
                            """SELECT f.file_date, f.status, f.collected_at, f.records_count,
                                      COALESCE(r.actual_count, 0)
                               FROM official_k_files f
                               LEFT JOIN (
                                   SELECT race_date, COUNT(*) AS actual_count
                                   FROM official_k_results
                                   WHERE race_date BETWEEN ? AND ?
                                   GROUP BY race_date
                               ) r ON r.race_date=f.file_date
                               WHERE f.file_date BETWEEN ? AND ?""",
                            (start.strftime("%Y%m%d"), end.strftime("%Y%m%d"),
                             start.strftime("%Y%m%d"), end.strftime("%Y%m%d"))
                        ).fetchall()
                    }
                async with httpx.AsyncClient(timeout=25.0, follow_redirects=True) as client:
                    async def get_with_retry(url, headers=None, attempts=3):
                        last_error = None
                        for attempt in range(attempts):
                            try:
                                return await client.get(url, headers=headers)
                            except (httpx.TimeoutException, httpx.TransportError) as exc:
                                last_error = exc
                                if attempt + 1 < attempts:
                                    await asyncio.sleep(3 * (attempt + 1))
                        raise last_error

                    for offset in range(int(days)):
                        file_day = start + timedelta(days=offset)
                        day_text = file_day.strftime("%Y%m%d")
                        now_text = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
                        old = existing_files.get(day_text)
                        # A complete file marker is not sufficient: verify that its
                        # recorded row count still matches the persistent result table.
                        # This repairs historical cases where metadata survived but rows did not.
                        if old and old[0] == "complete" and old[2] > 0 and old[3] >= old[2]:
                            self._official_k_import_status.update({"processed": offset + 1, "last_date": day_text})
                            continue
                        if old and old[0] == "not_found" and not retry_missing:
                            self._official_k_import_status.update({"processed": offset + 1, "last_date": day_text})
                            continue
                        if old and old[0] == "incomplete" and not retry_missing:
                            try:
                                if datetime.fromisoformat(str(old[1])).date() >= today:
                                    self._official_k_import_status.update({"processed": offset + 1, "last_date": day_text})
                                    continue
                            except ValueError:
                                pass
                        wait = 2.0 - (monotonic() - self._official_k_last_fetch)
                        if wait > 0:
                            await asyncio.sleep(wait)
                        url = f"http://www1.mbrace.or.jp/od2/K/{day_text[:6]}/k{day_text[2:]}.lzh"
                        try:
                            # The official download index constructs legacy HTTP archive links.
                            # Try that exact link first, then HTTPS as a fallback.
                            headers = {
                                "User-Agent": (
                                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                                    "Chrome/131.0.0.0 Safari/537.36"
                                ),
                                "Referer": "http://www1.mbrace.or.jp/od2/K/dindex.html",
                                "Accept": "application/octet-stream,application/x-lzh,*/*",
                                "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
                            }
                            response = await get_with_retry(url, headers=headers)
                            self._official_k_last_fetch = monotonic()
                            if response.status_code == 403:
                                https_url = url.replace("http://", "https://", 1)
                                headers["Referer"] = "https://www1.mbrace.or.jp/od2/K/dindex.html"
                                await asyncio.sleep(2.0)
                                response = await get_with_retry(https_url, headers=headers)
                                self._official_k_last_fetch = monotonic()
                            if response.status_code == 403:
                                # Fallback: public community API mirrors official program/preview/result
                                # data for all 24 venues. Keep source attribution explicit in DB.
                                fallback_url = f"https://boatraceopenapi.github.io/api/v1/{day_text[:4]}/{day_text}.json"
                                await asyncio.sleep(2.0)
                                fallback = await get_with_retry(fallback_url, headers={
                                    "User-Agent": "KRESTIVA-AI/1.0 (+historical results import)",
                                    "Accept": "application/json",
                                })
                                self._official_k_last_fetch = monotonic()
                                if fallback.status_code == 200:
                                    payload = fallback.json()
                                    race_rows = []
                                    for venue_key, venue_data in (payload.get("programs", {}).get("stadiums", {}) or {}).items():
                                        for race_key, race in (venue_data.get("races", {}) or {}).items():
                                            result = race.get("result") or {}
                                            result_racers = result.get("racers") or {}
                                            preview_racers = (race.get("preview") or {}).get("racers") or {}
                                            entry_racers = race.get("racers") or {}
                                            for boat_key, rr in result_racers.items():
                                                if not isinstance(rr, dict) or rr.get("place_number") is None:
                                                    continue
                                                entry = str(boat_key)
                                                er = entry_racers.get(entry) or {}
                                                pr = preview_racers.get(entry) or {}
                                                try:
                                                    racer_no = int(rr.get("number") or er.get("number") or 0)
                                                    boat_no = int(rr.get("entry_number") or er.get("entry_number") or entry)
                                                    venue_no = int(race.get("stadium_number") or venue_key)
                                                    race_no = int(race.get("race_number") or race_key)
                                                    finish = str(int(rr.get("place_number")))
                                                except (TypeError, ValueError):
                                                    continue
                                                if racer_no <= 0 or not finish.isdigit() or int(finish) > 6:
                                                    continue
                                                exhibition = pr.get("exhibition_time")
                                                try:
                                                    exhibition = float(exhibition) if exhibition is not None else None
                                                except (TypeError, ValueError):
                                                    exhibition = None
                                                start_value = rr.get("start_timing")
                                                race_rows.append((
                                                    day_text, str(venue_no), race_no, boat_no, racer_no,
                                                    str(rr.get("name") or er.get("name") or ""),
                                                    int(pr.get("course_number") or rr.get("course_number")) if (pr.get("course_number") or rr.get("course_number")) is not None else None,
                                                    finish,
                                                    er.get("motor_number"), er.get("boat_number"), exhibition,
                                                    str(start_value) if start_value is not None else None,
                                                    "BoatraceOpenAPI（非公式ミラー／公式公開情報由来）", now_text
                                                ))
                                    if race_rows:
                                        with self._db_connect() as db:
                                            save_result = self._save_official_k_rows_without_overwrite(db, race_rows, day_text)
                                            db.execute("""INSERT INTO official_k_files(file_date,status,records_count,sha256,collected_at,note)
                                                VALUES(?, 'complete', ?, ?, ?, ?) ON CONFLICT(file_date) DO UPDATE SET
                                                status=excluded.status, records_count=excluded.records_count,
                                                sha256=excluded.sha256, collected_at=excluded.collected_at,
                                                note=excluded.note
                                                WHERE official_k_files.status <> 'complete'""",
                                                (day_text, len(race_rows), hashlib.sha256(fallback.content).hexdigest(),
                                                 now_text, "公式K配信元403のためBoatraceOpenAPIミラーから代替取得。非公式データとして出典を記録。"))
                                        self._official_k_import_status.update({
                                            "processed": offset + 1, "last_date": day_text,
                                            "fallback_days": int(self._official_k_import_status.get("fallback_days", 0)) + 1,
                                            "fallback_rows": int(self._official_k_import_status.get("fallback_rows", 0)) + len(race_rows)
                                        })
                                        logger.info("OFFICIAL_K_IMPORT_FALLBACK date=%s rows=%s", day_text, len(race_rows))
                                        continue
                                detail = f"公式Kは403、代替APIも利用不可または対象データなし（HTTP {fallback.status_code}）"
                                with self._db_connect() as db:
                                    db.execute("""INSERT INTO official_k_files(file_date,status,records_count,sha256,collected_at,note)
                                        VALUES(?, 'blocked', 0, NULL, ?, ?) ON CONFLICT(file_date) DO NOTHING""",
                                        (day_text, now_text, detail))
                                self._official_k_import_status.update({
                                    "error": f"{day_text}: {detail}",
                                    "processed": offset + 1, "last_date": day_text,
                                    "blocked_days": int(self._official_k_import_status.get("blocked_days", 0)) + 1
                                })
                                logger.warning("OFFICIAL_K_IMPORT_BLOCKED_CONTINUE date=%s fallback_status=%s", day_text, fallback.status_code)
                                continue
                            if response.status_code == 404:
                                status = "incomplete" if file_day >= today - timedelta(days=1) else "not_found"
                                note = "公式ファイル未公開（翌日以降に再確認）" if status == "incomplete" else "該当日の公式ファイルなし"
                                with self._db_connect() as db:
                                    db.execute("""INSERT INTO official_k_files(file_date,status,records_count,sha256,collected_at,note)
                                        VALUES(?,?,0,NULL,?,?) ON CONFLICT(file_date) DO NOTHING""",
                                        (day_text, status, now_text, note))
                                self._official_k_import_status.update({"processed": offset + 1, "last_date": day_text})
                                continue
                            response.raise_for_status()
                            archive_name, raw_text = extract_official_k_lzh(response.content)
                            expected = f"k{day_text[2:]}.txt"
                            if Path(archive_name).name.lower() != expected:
                                raise ValueError(f"LZH内のファイル名が想定外です: {Path(archive_name).name}")
                            decoded = raw_text.decode("cp932", errors="strict")
                            parsed = parse_official_k_text(decoded, file_day)
                            unfinished = "この場の全レース終了後に登録" in decoded or "データは、全レース終了後に登録" in decoded
                            collected = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
                            with self._db_connect() as db:
                                rows_to_save = [
                                    (day_text,row["venue"],row["race_no"],row["boat"],row["racer_number"],row["racer_name"],
                                     row["course"],str(row["finish"]),row["motor_number"],row["boat_number"],
                                     row["exhibition_time"],row["start_timing"],"BOAT RACE公式Kファイル",collected)
                                    for row in parsed
                                ]
                                save_result = self._save_official_k_rows_without_overwrite(db, rows_to_save, day_text)
                                db.execute("""INSERT INTO official_k_files(file_date,status,records_count,sha256,collected_at,note)
                                    VALUES(?,?,?,?,?,?) ON CONFLICT(file_date) DO UPDATE SET
                status=excluded.status, records_count=excluded.records_count, sha256=excluded.sha256,
                collected_at=excluded.collected_at, note=excluded.note
                WHERE official_k_files.status <> 'complete' AND excluded.status = 'complete'""",
                                    (day_text, "incomplete" if unfinished else "complete", len(parsed),
                                     hashlib.sha256(response.content).hexdigest(), collected,
                                     "未終了の場があるため翌日以降に1回再取得" if unfinished else "正常に取り込みました"))
                            self._official_k_import_status.update({"processed": offset + 1, "last_date": day_text})
                        except Exception as exc:
                            self._official_k_import_status.update({"error": f"{day_text}: {type(exc).__name__}: {str(exc)[:180]}"})
                            logger.exception("OFFICIAL_K_IMPORT_FAILED date=%s", day_text)
                            break
            finally:
                self._official_k_import_status["running"] = False
            final_error = self._official_k_import_status.get("error")
            self.save_official_k_import_job(
                int(days), end.strftime("%Y%m%d"), retry_missing,
                "failed" if final_error else "completed", final_error
            )
        return self.get_official_k_import_status()

    def get_official_k_course_metrics(self, racer_number: int, race_date: str):
        """Derive fallback course metrics only from stored official K-file race rows."""
        if not self._db_available:
            return {}
        try:
            raw_race_date = str(race_date or "").strip()
            # Race payloads may carry either compact K-file dates (YYYYMMDD)
            # or ISO dates (YYYY-MM-DD). Normalize before querying the K table.
            parsed_race_date = None
            for date_format in ("%Y%m%d", "%Y-%m-%d"):
                try:
                    parsed_race_date = datetime.strptime(raw_race_date[:10], date_format)
                    break
                except ValueError:
                    continue
            if parsed_race_date is None:
                raise ValueError(f"Unsupported race_date format: {raw_race_date[:20]!r}")
            target = parsed_race_date.strftime("%Y%m%d")
            with self._db_connect() as db:
                rows = db.execute("""
                    WITH prior_races AS (
                        SELECT DISTINCT race_date, venue_code, race_no
                        FROM official_k_results WHERE racer_number=? AND REPLACE(CAST(race_date AS TEXT), '-', '') < ?
                    ), starts AS (
                        SELECT k.racer_number, k.course_no, k.finish,
                               CASE WHEN k.start_timing ~ '^[0-9]+([.][0-9]*)$|^[0-9]+$' THEN CAST(k.start_timing AS REAL) END AS st,
                               COUNT(*) FILTER (WHERE k.start_timing ~ '^[0-9]+([.][0-9]*)$|^[0-9]+$')
                                   OVER (PARTITION BY k.race_date,k.venue_code,k.race_no) AS valid_st_count,
                               ROW_NUMBER() OVER (PARTITION BY k.race_date,k.venue_code,k.race_no
                                   ORDER BY CASE WHEN k.start_timing ~ '^[0-9]+([.][0-9]*)$|^[0-9]+$' THEN CAST(k.start_timing AS REAL) END NULLS LAST, k.boat_no) AS st_order
                        FROM official_k_results k JOIN prior_races r USING (race_date,venue_code,race_no)
                    )
                    SELECT course_no,
                           -- Official start-count convention: K0/L0/S0 are not starts;
                           -- K1/L1/S1/S2 and F remain counted.
                           COUNT(*) FILTER (WHERE finish NOT IN ('K0','L0','S0')) AS starts,
                           AVG(CASE WHEN finish IN ('1','2','3') THEN 100.0 ELSE 0.0 END)
                               FILTER (WHERE finish NOT IN ('K0','L0','S0')) AS top3_rate,
                           -- Average ST convention includes numeric ST for 1-6 and S0/S1/S2;
                           -- exclude F and K/L start-accident/absence codes.
                           AVG(st) FILTER (WHERE finish IN ('1','2','3','4','5','6','S0','S1','S2')) AS average_st,
                           AVG(CASE WHEN valid_st_count=6 THEN st_order::REAL END) AS start_order,
                           COUNT(st) FILTER (WHERE finish IN ('1','2','3','4','5','6','S0','S1','S2')) AS st_starts,
                           COUNT(*) FILTER (WHERE valid_st_count=6) AS ordered_starts
                    FROM starts WHERE racer_number=? AND course_no BETWEEN 1 AND 6 GROUP BY course_no
                """, (int(racer_number), target, int(racer_number))).fetchall()
            result = {}
            for row in rows:
                course, starts, top3, avg_st, avg_order, st_starts, ordered = row
                result[str(int(course))] = {
                    "top3_rate": round(float(top3), 1) if starts >= 3 and top3 is not None else None,
                    "average_st": round(float(avg_st), 3) if st_starts >= 3 and avg_st is not None else None,
                    "start_order": round(float(avg_order), 2) if ordered >= 3 and avg_order is not None else None,
                    "starts": int(starts), "st_starts": int(st_starts),
                    "ordered_starts": int(ordered), "source": "official_k_file"
                }
            logger.info(
                "OFFICIAL_K_COURSE_EVIDENCE racer=%s race_date=%s course_rows=%s target_course=%s target_metrics=%s",
                int(racer_number), target, len(result),
                result.get("5") and "5" or "not_present",
                result.get("5") or {},
            )
            return result
        except (sqlite3.Error, TypeError, ValueError) as exc:
            # Keep the failure actionable in Render logs. The exception text is
            # truncated and contains no connection string or query parameters.
            logger.exception(
                "OFFICIAL_K_COURSE_METRICS_FAILED racer=%s error_type=%s error=%s",
                racer_number, type(exc).__name__, str(exc)[:300],
            )
            return {}
    def _load_official_k_history_rows(self, racer_number: int):
        if not self._db_available:
            return []
        try:
            with self._db_connect() as db:
                rows = db.execute("""SELECT race_date,venue_code,course_no,finish FROM official_k_results
                    WHERE racer_number=? ORDER BY race_date DESC""", (int(racer_number),)).fetchall()
            parsed = []
            for race_date, venue, course, finish in rows:
                try:
                    parsed.append({"date": datetime.strptime(race_date, "%Y-%m-%d").date(),
                                   "venue": venue, "lane": str(course),
                                   "place": int(finish) if str(finish).isdigit() else str(finish)})
                except (TypeError, ValueError):
                    continue
            return parsed
        except sqlite3.Error:
            return []

    def get_history_storage_status(self):
        return {
            "enabled": self._db_available,
            "backend": self._db_backend if self._db_available else "unavailable",
            "path": "Supabase PostgreSQL" if self._database_url else self._db_path,
            "persistent_volume_required": False,
            "persistence": "managed" if self._database_url else "temporary",
            "connection_error": self._db_error,
            "note": "Supabase PostgreSQLに保存します。" if self._database_url else "一時SQLite保存です。再起動・再デプロイで消える可能性があります。"
        }


    def _evaluate_saved_prediction(self, race_date, venue_code, race_no, result_data):
        """Evaluate one saved race prediction against a verified official top-three result."""
        actual = self._extract_actual_order(result_data)
        if not isinstance(actual, (list, tuple)) or len(actual) < 3:
            return False
        try:
            actual_top3 = [int(lane) for lane in actual[:3]]
        except (TypeError, ValueError):
            return False
        if (any(lane not in range(1, 7) for lane in actual_top3)
                or len(set(actual_top3)) != 3):
            return False

        compact_date = str(race_date or "").replace("-", "")
        if not re.fullmatch(r"\d{8}", compact_date):
            return False
        dashed_date = f"{compact_date[:4]}-{compact_date[4:6]}-{compact_date[6:8]}"
        try:
            race_number = int(race_no)
            venue_number = int(venue_code)
        except (TypeError, ValueError):
            return False
        if race_number not in range(1, 13) or venue_number not in range(1, 25):
            return False

        try:
            with self._db_connect() as db:
                prediction = db.execute(
                    """SELECT race_date,venue_code,heads_json,predicted_tickets_json
                       FROM race_predictions
                       WHERE CAST(race_date AS TEXT) IN (?,?)
                         AND CAST(venue_code AS INTEGER)=?
                         AND CAST(race_no AS INTEGER)=?
                       ORDER BY saved_at DESC LIMIT 1""",
                    (compact_date, dashed_date, venue_number, race_number),
                ).fetchone()
                if not prediction:
                    return False

                saved_date, saved_venue, raw_heads, raw_tickets = prediction
                try:
                    heads = json.loads(raw_heads or "[]") if isinstance(raw_heads, (str, bytes, bytearray)) else raw_heads
                    tickets = json.loads(raw_tickets or "[]") if isinstance(raw_tickets, (str, bytes, bytearray)) else raw_tickets
                except (TypeError, ValueError, json.JSONDecodeError):
                    logger.warning(
                        "SAVED_PREDICTION_EVALUATION_INVALID_JSON date=%s venue=%s race=%s",
                        compact_date, venue_number, race_number,
                    )
                    return False
                if not isinstance(heads, list):
                    return False
                valid_heads = []
                for value in heads:
                    try:
                        lane = int(value)
                    except (TypeError, ValueError):
                        continue
                    if lane in range(1, 7) and lane not in valid_heads:
                        valid_heads.append(lane)
                if not valid_heads:
                    return False

                normalized_tickets = set()
                if isinstance(tickets, list):
                    for item in tickets:
                        raw_ticket = item.get("ticket") if isinstance(item, dict) else item
                        ticket = re.sub(r"\s+", "", str(raw_ticket or "")).replace("－", "-").replace("−", "-")
                        if re.fullmatch(r"[1-6]-[1-6]-[1-6]", ticket) and len(set(ticket.split("-"))) == 3:
                            normalized_tickets.add(ticket)
                if not normalized_tickets:
                    normalized_tickets = set(candidate_tickets(valid_heads))

                winning_ticket = "-".join(str(lane) for lane in actual_top3)
                evaluated_at = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
                db.execute(
                    """INSERT INTO race_evaluations
                       (race_date,venue_code,race_no,actual_order_json,head_hit,
                        head_candidate_hit,rideside_hit,evaluated_at)
                       VALUES (?,?,?,?,?,?,?,?)
                       ON CONFLICT(race_date,venue_code,race_no) DO UPDATE SET
                        actual_order_json=excluded.actual_order_json,
                        head_hit=excluded.head_hit,
                        head_candidate_hit=excluded.head_candidate_hit,
                        rideside_hit=excluded.rideside_hit,
                        evaluated_at=excluded.evaluated_at""",
                    (
                        str(saved_date), str(saved_venue), race_number,
                        json.dumps(actual_top3), int(actual_top3[0] == valid_heads[0]),
                        int(actual_top3[0] in valid_heads),
                        int(winning_ticket in normalized_tickets), evaluated_at,
                    ),
                )
            return True
        except (sqlite3.Error, TypeError, ValueError, KeyError):
            logger.exception(
                "SAVED_PREDICTION_EVALUATION_FAILED date=%s venue=%s race=%s",
                compact_date, venue_number, race_number,
            )
            return False

    def _save_race_result(self, race_date: str, venue_code: str, race_no: int, result_data):
        """Store the source result payload verbatim; interpretation is kept separate."""
        if not result_data or not self._db_available:
            return False
        try:
            serialized = json.dumps(result_data, ensure_ascii=False, sort_keys=True, default=str)
            collected_at = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat()
            canonical_result = result_data
            with self._db_connect() as db:
                existing = db.execute(
                    """SELECT result_json FROM race_results
                       WHERE race_date=? AND venue_code=? AND race_no=?""",
                    (race_date, str(venue_code), int(race_no)),
                ).fetchone()
                if existing and existing[0]:
                    try:
                        existing_result = json.loads(existing[0]) if isinstance(existing[0], (str, bytes, bytearray)) else existing[0]
                    except (TypeError, ValueError):
                        existing_result = None
                    existing_order = self._extract_actual_order(existing_result) if isinstance(existing_result, dict) else None
                    incoming_order = self._extract_actual_order(result_data)
                    valid_existing = (
                        isinstance(existing_order, (list, tuple)) and len(existing_order) >= 3
                        and all(lane in range(1, 7) for lane in existing_order[:3])
                        and len(set(existing_order[:3])) == 3
                    )
                    if valid_existing:
                        if list(existing_order[:3]) != list(incoming_order[:3]):
                            logger.error(
                                "FINISHED_RESULT_CONFLICT_PRESERVED date=%s venue=%s race=%s",
                                race_date, venue_code, race_no,
                            )
                            return False
                        # Keep the persisted payload (including any verified payout).
                        canonical_result = existing_result
                    else:
                        db.execute("""
                            INSERT INTO race_results
                            (race_date, venue_code, race_no, result_json, source, collected_at)
                            VALUES (?, ?, ?, ?, ?, ?)
                            ON CONFLICT(race_date, venue_code, race_no) DO UPDATE SET
                                result_json=excluded.result_json,
                                source=excluded.source,
                                collected_at=excluded.collected_at
                        """, (race_date, str(venue_code), int(race_no), serialized,
                              str(result_data.get("source") or "unknown"), collected_at))
                else:
                    db.execute("""
                        INSERT INTO race_results
                        (race_date, venue_code, race_no, result_json, source, collected_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(race_date, venue_code, race_no) DO UPDATE SET
                            result_json=excluded.result_json,
                            source=excluded.source,
                            collected_at=excluded.collected_at
                    """, (race_date, str(venue_code), int(race_no), serialized,
                          str(result_data.get("source") or "unknown"), collected_at))
            # Result persistence must not fail when the legacy prediction evaluator
            # is absent in this deployment. Scenario evaluation is independent.
            evaluator = getattr(self, "_evaluate_saved_prediction", None)
            if callable(evaluator):
                evaluator(race_date, venue_code, race_no, canonical_result)
            self._evaluate_saved_scenarios(race_date, venue_code, race_no, canonical_result)
            return True
        except (sqlite3.Error, TypeError, ValueError):
            return False

    def get_pending_scenario_races(self, race_date=None, limit=100):
        """Compatibility reader for scenarios that do not yet have a result."""
        history = self.get_scenario_history(race_date, limit)
        races = history.get("races", []) if isinstance(history, dict) else []
        pending = [
            race for race in races
            if any(scenario.get("actual_order") is None for scenario in race.get("scenarios", []))
        ]
        return {**(history if isinstance(history, dict) else {"enabled": False}),
                "races": pending, "pending_races": len(pending)}

    @_cache_verification_aggregate
    def get_scenario_condition_analysis(self, race_date=None):
        """Aggregate verified scenario outcomes against features saved with each forecast."""
        self._retry_database_after_deadlock()
        result = {
            "enabled": bool(self._db_available), "date": race_date,
            "evaluation_rows": 0, "races_with_evidence": 0, "condition_groups": 0,
            "scenario_keys": [], "feature_coverage": {
                "展示タイム": 0, "ST": 0, "選手勝率": 0, "進入コース": 0, "合成オッズ": 0,
            },
            "conditions": [], "scenario_overall": [], "composite_conditions": [],
            "monthly_comparison": [], "monthly_composite_comparison": [],
            "note": "予想保存時点の保存済み特徴量と、結果照合済みの展開記録だけを集計。回収率は各展開6点×100円（1レース600円）で、該当展開の買い目が的中した場合のみ公式3連単払戻を加算。欠損値は推測・補完しません。",
        }
        if not self._db_available:
            result["enabled"] = False
            result["error"] = "database_unavailable"
            return result

        def as_number(value):
            if value is None or value == "":
                return None
            try:
                number = float(value)
                return number if math.isfinite(number) else None
            except (TypeError, ValueError):
                return None

        def make_stats():
            return {"races": 0, "hits": 0, "payout": 0}

        def finish_stats(stats):
            races = int(stats["races"])
            hits = int(stats["hits"])
            payout = int(stats["payout"])
            stake = races * 600
            return {
                "races": races, "hits": hits,
                "hit_rate": round(hits / races * 100, 1) if races else None,
                "roi": round(payout / stake * 100, 1) if stake else None,
                "net": payout - stake, "stake": stake, "payout": payout,
            }

        condition_perf_started = monotonic()
        condition_perf = {}
        try:
            params = []
            where = ""
            if race_date:
                where = "WHERE p.race_date=?"
                params.append(str(race_date))
            with self._db_connect() as db:
                condition_query_started = monotonic()
                # Keep the evaluation rows narrow. The saved feature JSON can be
                # large and is identical for every scenario in the same race.
                rows = db.execute(f"""SELECT sp.race_date,sp.venue_code,sp.race_no,
                    sp.scenario_key,sp.scenario_label,sp.combined_odds,
                    e.ticket_hit,e.payout_per_100
                    FROM race_scenario_predictions sp
                    JOIN race_scenario_evaluations e
                      ON e.race_date=sp.race_date AND e.venue_code=sp.venue_code
                     AND e.race_no=sp.race_no AND e.scenario_key=sp.scenario_key
                    JOIN race_predictions p
                      ON p.race_date=sp.race_date AND p.venue_code=sp.venue_code
                     AND p.race_no=sp.race_no
                    {('WHERE sp.race_date=?' if race_date else '')}
                    ORDER BY sp.race_date,sp.venue_code,sp.race_no,sp.scenario_key""",
                    [str(race_date)] if race_date else []).fetchall()
                condition_perf["evaluation_rows_sql_ms"] = round((monotonic() - condition_query_started) * 1000, 1)

                if not rows:
                    logger.info("SCENARIO_CONDITION_PROFILE date=%s parts_ms=%s evaluation_rows=0 feature_rows=0",
                                race_date, json.dumps(condition_perf))
                    return result

                feature_query_started = monotonic()
                feature_rows = db.execute(f"""SELECT p.race_date,p.venue_code,p.race_no,
                    p.feature_evidence_json,p.combined_odds
                    FROM race_predictions p
                    WHERE EXISTS (
                        SELECT 1 FROM race_scenario_predictions sp
                        JOIN race_scenario_evaluations e
                          ON e.race_date=sp.race_date AND e.venue_code=sp.venue_code
                         AND e.race_no=sp.race_no AND e.scenario_key=sp.scenario_key
                        WHERE sp.race_date=p.race_date
                          AND sp.venue_code=p.venue_code AND sp.race_no=p.race_no
                          {('AND p.race_date=?' if race_date else '')}
                    )""", [str(race_date)] if race_date else []).fetchall()
                condition_perf["feature_rows_sql_ms"] = round((monotonic() - feature_query_started) * 1000, 1)

            feature_parse_started = monotonic()
            race_features = {}
            for day, venue, race_no, evidence_raw, prediction_odds in feature_rows:
                race_id = (str(day), str(venue), int(race_no))
                try:
                    evidence = json.loads(evidence_raw or "{}") if isinstance(evidence_raw, str) else (evidence_raw or {})
                except (TypeError, ValueError, json.JSONDecodeError):
                    evidence = {}
                lanes = {}
                if isinstance(evidence, dict):
                    for lane in range(1, 7):
                        entry = evidence.get(str(lane))
                        features = entry.get("features") if isinstance(entry, dict) else None
                        if isinstance(features, dict):
                            lanes[lane] = features
                exhibition = {
                    lane: as_number(features.get("exhibition_time"))
                    for lane, features in lanes.items()
                }
                exhibition_order = sorted(
                    ((value, lane) for lane, value in exhibition.items() if value is not None),
                    key=lambda item: (item[0], item[1])
                )
                exhibition_rank = {lane: index + 1 for index, (_, lane) in enumerate(exhibition_order)}
                start_values = {
                    lane: as_number(features.get("start_timing"))
                    for lane, features in lanes.items()
                }
                valid_start_order = sorted(
                    ((value, lane) for lane, value in start_values.items()
                     if value is not None and value >= 0),
                    key=lambda item: (item[0], item[1])
                )
                start_rank = {lane: index + 1 for index, (_, lane) in enumerate(valid_start_order)}
                race_features[race_id] = {
                    "lanes": lanes, "exhibition_rank": exhibition_rank,
                    "start_rank": start_rank, "start_values": start_values,
                    "odds": as_number(prediction_odds),
                    "odds_snapshot": evidence.get("odds_snapshot") if isinstance(evidence, dict) else None,
                }

            condition_perf["feature_json_parse_ms"] = round((monotonic() - feature_parse_started) * 1000, 1)
            aggregation_started = monotonic()
            evaluated = []
            scenario_keys = set()
            for row in rows:
                (day, venue, race_no, scenario_key, scenario_label,
                 scenario_odds, ticket_hit, payout_per_100) = row
                race_id = (str(day), str(venue), int(race_no))
                features = race_features.get(race_id)
                if features is None:
                    features = {
                        "lanes": {}, "exhibition_rank": {}, "start_rank": {},
                        "start_values": {}, "odds": None, "odds_snapshot": None,
                    }
                    race_features[race_id] = features
                # Preserve the previous precedence: first scenario by key,
                # then prediction odds, then the saved odds snapshot.
                if "scenario_odds_resolved" not in features:
                    saved_odds = as_number(scenario_odds)
                    if saved_odds is None:
                        saved_odds = features["odds"]
                    if saved_odds is None and isinstance(features["odds_snapshot"], dict):
                        saved_odds = as_number(features["odds_snapshot"].get("combined_odds"))
                    features["odds"] = saved_odds
                    features["scenario_odds_resolved"] = True
                lane1 = features["lanes"].get(1, {})
                win_rate = as_number(lane1.get("racer_win_rate"))
                course = as_number(lane1.get("course_number"))
                evaluated.append({
                    "race_id": race_id, "month": str(day)[:6],
                    "scenario_key": str(scenario_key), "label": str(scenario_label or scenario_key),
                    "hit": int(bool(ticket_hit)), "payout": int(payout_per_100 or 0) if bool(ticket_hit) else 0,
                    "exhibition_rank": features["exhibition_rank"].get(1),
                    "start_rank": features["start_rank"].get(1),
                    "win_rate": win_rate, "course": int(course) if course is not None and course.is_integer() else course,
                    "odds": features["odds"],
                })
                scenario_keys.add(str(scenario_key))

            # Coverage counts are race-level counts, not boat-row counts.
            for race_id, features in race_features.items():
                lanes = features["lanes"]
                if len(lanes) == 6 and all(as_number(lanes.get(i, {}).get("exhibition_time")) is not None for i in range(1, 7)):
                    result["feature_coverage"]["展示タイム"] += 1
                if len(lanes) == 6 and all(as_number(lanes.get(i, {}).get("start_timing")) is not None for i in range(1, 7)):
                    result["feature_coverage"]["ST"] += 1
                if all(as_number(lanes.get(i, {}).get("racer_win_rate")) is not None for i in range(1, 7)):
                    result["feature_coverage"]["選手勝率"] += 1
                if len(lanes) == 6 and all(as_number(lanes.get(i, {}).get("course_number")) is not None for i in range(1, 7)):
                    result["feature_coverage"]["進入コース"] += 1
                if features["odds"] is not None and features["odds"] > 0:
                    result["feature_coverage"]["合成オッズ"] += 1

            result["evaluation_rows"] = len(evaluated)
            result["races_with_evidence"] = sum(
                1 for features in race_features.values()
                if features["lanes"].get(1)
            )
            result["scenario_keys"] = sorted(scenario_keys, key=lambda key: (
                {"escape": 1, "sashi": 2, "makuri": 3, "makuri_sashi": 4}.get(key, 99), key
            ))

            def aggregate(items):
                stats = {}
                for item in items:
                    key = (item["scenario_key"], item["label"])
                    bucket = stats.setdefault(key, make_stats())
                    bucket["races"] += 1
                    bucket["hits"] += item["hit"]
                    bucket["payout"] += item["payout"]
                return [
                    {"key": key, "label": label, **finish_stats(value)}
                    for (key, label), value in sorted(stats.items(), key=lambda pair: (
                        {"escape": 1, "sashi": 2, "makuri": 3, "makuri_sashi": 4}.get(pair[0][0], 99),
                        pair[0][0]
                    ))
                ]

            result["scenario_overall"] = aggregate(evaluated)

            def quantile_ranges(values):
                clean = sorted(value for value in values if value is not None)
                if len(clean) < 3:
                    return None
                q1 = clean[(len(clean) - 1) // 3]
                q2 = clean[(2 * (len(clean) - 1)) // 3]
                if q1 == q2:
                    return None
                return q1, q2

            win_ranges = quantile_ranges([item["win_rate"] for item in evaluated])
            odds_ranges = quantile_ranges([item["odds"] for item in evaluated])

            def bucket_label(value, ranges, unit):
                if value is None:
                    return None
                if ranges is None:
                    return f"{value:.2f}{unit}"
                low, high = ranges
                if value <= low:
                    return f"低群（〜{low:.2f}{unit}）"
                if value <= high:
                    return f"中群（{low:.2f}{unit}超〜{high:.2f}{unit}）"
                return f"高群（{high:.2f}{unit}超）"

            dimension_specs = [
                ("展示順位（1号艇）", "exhibition_rank", lambda item: f"{item['exhibition_rank']}位" if item["exhibition_rank"] else None),
                ("ST順位（1号艇）", "start_rank", lambda item: f"{item['start_rank']}位" if item["start_rank"] else None),
                ("1号艇・選手勝率", "win_rate", lambda item: bucket_label(item["win_rate"], win_ranges, "%")),
                ("1号艇・進入コース", "course", lambda item: f"{item['course']}コース" if item["course"] is not None else None),
                ("合成オッズ", "odds", lambda item: bucket_label(item["odds"], odds_ranges, "倍")),
            ]
            condition_groups = {}
            for item in evaluated:
                for title, field, labeler in dimension_specs:
                    value = labeler(item)
                    if value is None:
                        continue
                    group = condition_groups.setdefault((title, value), [])
                    group.append(item)
            conditions = []
            for (title, value), items in sorted(condition_groups.items(), key=lambda pair: (pair[0][0], pair[0][1])):
                conditions.append({
                    "title": title, "value": value,
                    "scenarios": aggregate(items),
                })
            result["conditions"] = conditions
            result["condition_groups"] = len(conditions)

            # Composite comparison is limited to races with all three saved values.
            composite_groups = {}
            monthly_composite_groups = {}
            for item in evaluated:
                if item["exhibition_rank"] is None or item["start_rank"] is None or item["odds"] is None:
                    continue
                odds_label = bucket_label(item["odds"], odds_ranges, "倍")
                if not odds_label:
                    continue
                condition = f"展示{item['exhibition_rank']}位 × ST{item['start_rank']}位 × 合成オッズ{odds_label}"
                composite_groups.setdefault(condition, []).append(item)
                monthly_composite_groups.setdefault((item["month"], condition), []).append(item)
            # Keep composite rows in the exact schema expected by the client.
            composite_rows = []
            for condition, items in composite_groups.items():
                stats = make_stats()
                for item in items:
                    stats["races"] += 1
                    stats["hits"] += item["hit"]
                    stats["payout"] += item["payout"]
                composite_rows.append({"key": condition, "label": condition, "condition": condition, **finish_stats(stats)})
            result["composite_conditions"] = composite_rows

            monthly = {}
            for item in evaluated:
                key = (item["month"], item["scenario_key"], item["label"])
                stats = monthly.setdefault(key, make_stats())
                stats["races"] += 1
                stats["hits"] += item["hit"]
                stats["payout"] += item["payout"]
            result["monthly_comparison"] = [
                {"month": month, "key": key, "label": label, **finish_stats(stats)}
                for (month, key, label), stats in sorted(monthly.items())
            ]
            monthly_composite = []
            for (month, condition), items in monthly_composite_groups.items():
                stats = make_stats()
                for item in items:
                    stats["races"] += 1
                    stats["hits"] += item["hit"]
                    stats["payout"] += item["payout"]
                monthly_composite.append({
                    "month": month, "key": condition, "label": condition,
                    "condition": condition, **finish_stats(stats),
                })
            result["monthly_composite_comparison"] = monthly_composite
            condition_perf["aggregation_ms"] = round((monotonic() - aggregation_started) * 1000, 1)
            condition_perf["total_ms"] = round((monotonic() - condition_perf_started) * 1000, 1)
            logger.info(
                "SCENARIO_CONDITION_PROFILE date=%s parts_ms=%s evaluation_rows=%s feature_rows=%s evaluated=%s",
                race_date, json.dumps(condition_perf, ensure_ascii=False),
                len(rows), len(feature_rows), len(evaluated),
            )
            return result
        except (sqlite3.Error, TypeError, ValueError, KeyError, AttributeError, json.JSONDecodeError) as exc:
            logger.exception("SCENARIO_CONDITION_ANALYSIS_FAILED date=%s", race_date)
            return {**result, "enabled": False, "error": f"{type(exc).__name__}: {str(exc)[:180]}"}

    def get_scenario_data_coverage(self):
        self._retry_database_after_deadlock()
        """Return row-level coverage for saved scenario predictions and evaluations."""
        result = {
            "enabled": bool(self._db_available),
            "prediction_rows": 0,
            "prediction_races": 0,
            "evaluation_rows": 0,
            "evaluated_races": 0,
            "pending_rows": 0,
            "coverage_percent": None,
        }
        if not self._db_available:
            return result
        try:
            with self._db_connect() as db:
                prediction_rows = int(db.execute(
                    "SELECT COUNT(*) FROM race_scenario_predictions"
                ).fetchone()[0] or 0)
                prediction_races = int(db.execute(
                    """SELECT COUNT(*) FROM (
                        SELECT DISTINCT race_date,venue_code,race_no
                        FROM race_scenario_predictions
                    ) q"""
                ).fetchone()[0] or 0)
                evaluation_rows = int(db.execute(
                    "SELECT COUNT(*) FROM race_scenario_evaluations"
                ).fetchone()[0] or 0)
                evaluated_rows = int(db.execute(
                    """SELECT COUNT(*) FROM race_scenario_predictions p
                    JOIN race_scenario_evaluations e
                    ON e.race_date=p.race_date AND e.venue_code=p.venue_code
                    AND e.race_no=p.race_no AND e.scenario_key=p.scenario_key"""
                ).fetchone()[0] or 0)
                evaluated_races = int(db.execute(
                    """SELECT COUNT(*) FROM (
                        SELECT DISTINCT p.race_date,p.venue_code,p.race_no
                        FROM race_scenario_predictions p
                        JOIN race_scenario_evaluations e
                        ON e.race_date=p.race_date AND e.venue_code=p.venue_code
                        AND e.race_no=p.race_no AND e.scenario_key=p.scenario_key
                    ) q"""
                ).fetchone()[0] or 0)
            result.update({
                "prediction_rows": prediction_rows,
                "prediction_races": prediction_races,
                "evaluation_rows": evaluation_rows,
                "evaluated_rows": evaluated_rows,
                "evaluated_races": evaluated_races,
                "pending_rows": max(0, prediction_rows - evaluated_rows),
                "coverage_percent": round(evaluated_rows / prediction_rows * 100, 1) if prediction_rows else None,
            })
            return result
        except (sqlite3.Error, TypeError, ValueError) as exc:
            return {**result, "enabled": False, "error": f"{type(exc).__name__}: {str(exc)[:180]}"}

    def get_simulation_5000_performance(self, date_from=None, date_to=None):
        """Simulate saved 28-ticket plans at 5,000 yen per race within an optional date range."""
        result = {
            "enabled": bool(self._db_available), "simulated_races": 0,
            "hits": 0, "misses": 0, "stake": 0, "payout": 0,
            "net": 0, "roi": None, "hit_rate": None,
            "evaluated_without_simulation": 0,
            "date_from": str(date_from) if date_from else None,
            "date_to": str(date_to) if date_to else None,
            "note": "保存済みAI買い目28点を1レース5,000円（先頭22点を各200円、残り6点を各100円）で仮想集計。実購入成績ではありません。",
        }
        if not self._db_available:
            return result
        try:
            date_where = []
            params = []
            if date_from:
                date_where.append("p.race_date >= ?")
                params.append(str(date_from))
            if date_to:
                date_where.append("p.race_date <= ?")
                params.append(str(date_to))
            where_sql = (" WHERE " + " AND ".join(date_where)) if date_where else ""
            with self._db_connect() as db:
                rows = db.execute("""
                    SELECT p.predicted_tickets_json, e.actual_order_json, r.result_json
                    FROM race_predictions p
                    JOIN race_evaluations e
                      ON e.race_date=p.race_date AND e.venue_code=p.venue_code
                     AND e.race_no=p.race_no
                    LEFT JOIN race_results r
                      ON r.race_date=p.race_date AND r.venue_code=p.venue_code
                     AND r.race_no=p.race_no
                """ + where_sql + """
                    ORDER BY p.race_date, p.venue_code, p.race_no
                """, params).fetchall()
            for raw_tickets, raw_actual, raw_result in rows:
                try:
                    tickets_data = json.loads(raw_tickets or "[]") if isinstance(raw_tickets, (str, bytes, bytearray)) else (raw_tickets or [])
                    actual = json.loads(raw_actual or "[]") if isinstance(raw_actual, (str, bytes, bytearray)) else (raw_actual or [])
                    result_data = json.loads(raw_result or "{}") if isinstance(raw_result, (str, bytes, bytearray)) else (raw_result or {})
                    payout_info = self._extract_trifecta_payout(result_data)
                    clean = []
                    for item in tickets_data if isinstance(tickets_data, list) else []:
                        ticket = str(item.get("ticket") if isinstance(item, dict) else item).replace("－", "-").replace("−", "-").strip()
                        parts = ticket.split("-")
                        if re.fullmatch(r"[1-6]-[1-6]-[1-6]", ticket) and len(set(parts)) == 3 and ticket not in clean:
                            clean.append(ticket)
                    actual = [int(x) for x in actual]
                    if len(clean) != 28 or len(actual) < 3 or len(set(actual[:3])) != 3 or not payout_info:
                        result["evaluated_without_simulation"] += 1
                        continue
                    winning = "-".join(str(x) for x in actual[:3])
                    if payout_info["combination"] != winning:
                        result["evaluated_without_simulation"] += 1
                        continue
                    stake_by_ticket = {ticket: (200 if index < 22 else 100) for index, ticket in enumerate(clean)}
                    result["simulated_races"] += 1
                    result["stake"] += 5000
                    if winning in stake_by_ticket:
                        result["hits"] += 1
                        result["payout"] += int(payout_info["payout_per_100"]) * (stake_by_ticket[winning] // 100)
                    else:
                        result["misses"] += 1
                except (TypeError, ValueError, KeyError, json.JSONDecodeError):
                    result["evaluated_without_simulation"] += 1
            result["net"] = result["payout"] - result["stake"]
            result["roi"] = round(result["payout"] / result["stake"] * 100, 1) if result["stake"] else None
            result["hit_rate"] = round(result["hits"] / result["simulated_races"] * 100, 1) if result["simulated_races"] else None
            return result
        except (sqlite3.Error, TypeError, ValueError) as exc:
            logger.exception("SIMULATION_5000_PERFORMANCE_FAILED")
            return {**result, "enabled": False, "error": f"{type(exc).__name__}: {str(exc)[:180]}"}

    def get_fund_performance(self):
        """Aggregate real purchases while reporting test and pending counts separately."""
        result = {"enabled": bool(self._db_available), "records": 0, "settled_records": 0,
                  "pending_records": 0, "test_records": 0,
                  "total_stake": 0, "total_payout": 0, "profit": 0, "roi": None}
        if not self._db_available:
            return result
        try:
            with self._db_connect() as db:
                row = db.execute("""
                    SELECT COUNT(*), SUM(CASE WHEN settled=1 THEN 1 ELSE 0 END),
                           SUM(CASE WHEN settled=0 THEN 1 ELSE 0 END),
                           COALESCE(SUM(CASE WHEN settled=1 THEN stake ELSE 0 END),0),
                           COALESCE(SUM(CASE WHEN settled=1 THEN payout ELSE 0 END),0)
                    FROM fund_records
                    WHERE record_type='real'
                """).fetchone()
                test_row = db.execute(
                    "SELECT COUNT(*) FROM fund_records WHERE record_type='test'"
                ).fetchone()
            result.update({"records": int(row[0] or 0), "settled_records": int(row[1] or 0),
                           "pending_records": int(row[2] or 0), "test_records": int(test_row[0] or 0),
                           "total_stake": int(row[3] or 0), "total_payout": int(row[4] or 0)})
            result["profit"] = result["total_payout"] - result["total_stake"]
            result["roi"] = round(result["total_payout"] / result["total_stake"] * 100, 2) if result["total_stake"] else None
            return result
        except sqlite3.Error as exc:
            return {**result, "enabled": False, "error": f"{type(exc).__name__}: {str(exc)[:180]}"}

    def save_fund_record(self, record):
        """Persist one explicitly entered purchase record (real or test), idempotently."""
        if not self._db_available or not isinstance(record, dict):
            return False
        try:
            race_date = str(record.get("date") or "").replace("-", "")
            datetime.strptime(race_date, "%Y%m%d")
            venue = int(record.get("venue"))
            race_no = int(record.get("race"))
            stake = int(record.get("stake"))
            payout = int(record.get("payout") or 0)
            record_type = str(record.get("recordType") or "real").strip().lower()
            if venue not in range(1, 25) or race_no not in range(1, 13):
                return False
            if stake <= 0 or payout < 0 or record_type not in {"real", "test"}:
                return False

            tickets = record.get("tickets") or []
            heads = record.get("heads") or []
            actual_order = record.get("actual_order", record.get("actualOrder"))
            if not isinstance(tickets, list) or not isinstance(heads, list):
                return False
            if actual_order is not None and not isinstance(actual_order, list):
                return False

            # Keep ticket detail exactly as supplied; normalize only the common
            # string form so settlement can safely compare it with the result.
            normalized_tickets = []
            for item in tickets:
                if isinstance(item, str):
                    ticket = item.replace("－", "-").replace("−", "-").strip()
                    if not re.fullmatch(r"[1-6]-[1-6]-[1-6]", ticket) or len(set(ticket.split("-"))) != 3:
                        return False
                    normalized_tickets.append({"ticket": ticket, "amount": 100})
                elif isinstance(item, dict):
                    ticket = str(item.get("ticket") or item.get("combination") or "").replace("－", "-").replace("−", "-").strip()
                    amount = int(item.get("amount") or item.get("stake") or 0)
                    if not re.fullmatch(r"[1-6]-[1-6]-[1-6]", ticket) or len(set(ticket.split("-"))) != 3 or amount <= 0:
                        return False
                    normalized_tickets.append({**item, "ticket": ticket, "amount": amount})
                else:
                    return False

            for head in heads:
                if int(head) not in range(1, 7):
                    return False
            if actual_order is not None:
                actual_order = [int(x) for x in actual_order]
                if len(actual_order) < 3 or any(x not in range(1, 7) for x in actual_order[:3]) or len(set(actual_order[:3])) != 3:
                    return False

            odds = record.get("odds")
            odds = float(odds) if odds not in (None, "") else None
            if odds is not None and (odds < 1 or odds == float("inf")):
                return False
            settled = bool(record.get("settled", actual_order is not None))
            settlement_source = record.get("settlement_source") or record.get("settlementSource")
            updated_at = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
            record_key = f"{race_date}-{venue:02d}-{race_no:02d}"
            with self._db_connect() as db:
                db.execute("""
                    INSERT INTO fund_records
                    (record_key, race_date, venue_code, race_no, stake, payout, odds,
                     heads_json, tickets_json, actual_order_json, settlement_source,
                     settled, updated_at, record_type)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(record_key) DO UPDATE SET
                        stake=excluded.stake, payout=excluded.payout, odds=excluded.odds,
                        heads_json=excluded.heads_json, tickets_json=excluded.tickets_json,
                        actual_order_json=excluded.actual_order_json,
                        settlement_source=excluded.settlement_source,
                        settled=excluded.settled, updated_at=excluded.updated_at,
                        record_type=excluded.record_type
                """, (
                    record_key, race_date, str(venue), race_no, stake, payout, odds,
                    json.dumps(heads, ensure_ascii=False),
                    json.dumps(normalized_tickets, ensure_ascii=False),
                    json.dumps(actual_order, ensure_ascii=False) if actual_order is not None else None,
                    str(settlement_source) if settlement_source else None,
                    1 if settled else 0, updated_at, record_type,
                ))
            return True
        except (sqlite3.Error, TypeError, ValueError, OverflowError):
            logger.exception("FUND_RECORD_SAVE_FAILED")
            return False

    def get_fund_record_details(self, limit=100):
        """Return saved real/settlement records without mixing in allocation memos."""
        if not self._db_available:
            return {"enabled": False, "records": []}
        try:
            with self._db_connect() as db:
                rows = db.execute("""
                    SELECT race_date, venue_code, race_no, stake, payout, odds,
                           heads_json, tickets_json, actual_order_json,
                           settlement_source, settled, updated_at, record_type
                    FROM fund_records ORDER BY race_date DESC, updated_at DESC LIMIT ?
                """, (max(1, min(int(limit), 500)),)).fetchall()
            records = []
            for row in rows:
                records.append({"date": row[0], "venue": int(row[1]), "race": int(row[2]),
                    "stake": int(row[3] or 0), "payout": int(row[4] or 0), "odds": row[5],
                    "heads": json.loads(row[6] or "[]"), "tickets": json.loads(row[7] or "[]"),
                    "actual_order": json.loads(row[8]) if row[8] else None,
                    "settlement_source": row[9], "settled": bool(row[10]),
                    "updated_at": row[11], "record_type": row[12]})
            return {"enabled": True, "records": records}
        except (sqlite3.Error, TypeError, ValueError) as exc:
            return {"enabled": False, "records": [], "error": f"{type(exc).__name__}: {str(exc)[:180]}"}

    def list_fund_memos(self, limit=2000):
        """List virtual allocation memos, explicitly separate from actual fund records."""
        # A transient startup deadlock must not leave this read endpoint
        # permanently unavailable for the lifetime of the web worker.
        self._retry_database_after_deadlock()
        if not self._db_available:
            return {"enabled": False, "memos": []}
        try:
            with self._db_connect() as db:
                rows = db.execute("""
                    SELECT race_date, venue_code, race_no, tickets_json, combined_odds,
                           total_stake, updated_at
                    FROM fund_memos ORDER BY race_date DESC, updated_at DESC LIMIT ?
                """, (max(1, min(int(limit), 5000)),)).fetchall()
            memos = [{"date": row[0], "venue": int(row[1]), "race": int(row[2]),
                      "tickets": json.loads(row[3] or "[]"), "combinedOdds": row[4],
                      "totalStake": int(row[5] or 0), "updatedAt": row[6]} for row in rows]
            return {"enabled": True, "memos": memos}
        except (sqlite3.Error, TypeError, ValueError) as exc:
            return {"enabled": False, "memos": [], "error": f"{type(exc).__name__}: {str(exc)[:180]}"}

    def get_fund_memo(self, race_date, venue, race_no):
        """Read the saved virtual allocation memo for one race."""
        if not self._db_available:
            return None
        try:
            with self._db_connect() as db:
                row = db.execute(
                    "SELECT tickets_json, combined_odds, total_stake, updated_at FROM fund_memos WHERE race_date=? AND venue_code=? AND race_no=?",
                    (str(race_date), str(int(venue)), int(race_no)),
                ).fetchone()
            if not row:
                return None
            return {"date": str(race_date), "venue": int(venue), "race": int(race_no),
                    "tickets": json.loads(row[0] or "[]"), "combinedOdds": row[1],
                    "totalStake": int(row[2] or 0), "updatedAt": row[3]}
        except (sqlite3.Error, TypeError, ValueError):
            return None

    def save_fund_memo(self, memo):
        """Persist a virtual allocation memo without creating a real purchase record."""
        if not self._db_available or not isinstance(memo, dict):
            return False
        try:
            race_date = str(memo.get("date") or "")
            venue = str(int(memo.get("venue")))
            race_no = int(memo.get("race"))
            tickets = memo.get("tickets") or []
            if not re.fullmatch(r"\d{8}", race_date) or int(venue) not in range(1, 25) or race_no not in range(1, 13):
                return False
            if not isinstance(tickets, list):
                return False
            normalized = []
            total_stake = 0
            for item in tickets:
                if not isinstance(item, dict):
                    continue
                ticket = str(item.get("ticket") or "")
                amount = int(item.get("amount") or 0)
                if not re.fullmatch(r"[1-6]-[1-6]-[1-6]", ticket) or len(set(ticket.split("-"))) != 3 or amount < 0:
                    continue
                normalized.append({**item, "ticket": ticket, "amount": amount})
                total_stake += amount
            if not normalized:
                return False
            updated = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat()
            with self._db_connect() as db:
                db.execute("""
                    INSERT INTO fund_memos
                    (record_key, race_date, venue_code, race_no, tickets_json, combined_odds, total_stake, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(record_key) DO UPDATE SET
                    tickets_json=excluded.tickets_json, combined_odds=excluded.combined_odds,
                    total_stake=excluded.total_stake, updated_at=excluded.updated_at
                """, (f"{race_date}-{int(venue):02d}-{race_no:02d}", race_date, venue,
                      race_no, json.dumps(normalized, ensure_ascii=False),
                      memo.get("combinedOdds"), total_stake, updated))
            return True
        except (sqlite3.Error, TypeError, ValueError):
            logger.exception("FUND_MEMO_SAVE_FAILED")
            return False

    def get_allocation_settlement_history(self, limit=500):
        """Settle saved virtual allocation memos against verified official trifecta results."""
        # Keep the virtual-summary endpoints on the same bounded recovery path
        # as other persistent reads/writes after a transient DB initialization failure.
        self._retry_database_after_deadlock()
        empty = {"enabled": bool(self._db_available), "source": "fund_memos_virtual",
                 "records": [], "summary": {"races": 0, "hits": 0, "stake": 0,
                 "payout": 0, "net": 0, "roi": None}, "note": "仮想資金配分。実購入記録とは別集計。"}
        if not self._db_available:
            return {**empty, "enabled": False}
        try:
            with self._db_connect() as db:
                rows = db.execute("""
                    SELECT m.race_date,m.venue_code,m.race_no,m.tickets_json,m.total_stake,
                           r.result_json,r.source
                    FROM fund_memos m
                    LEFT JOIN race_results r
                      ON r.race_date=m.race_date AND r.venue_code=m.venue_code
                     AND r.race_no=m.race_no
                    ORDER BY m.race_date DESC,m.venue_code,m.race_no
                    LIMIT ?
                """, (max(1, min(int(limit), 2000)),)).fetchall()
            records = []
            for race_date, venue, race_no, raw_tickets, total_stake, raw_result, result_source in rows:
                try:
                    tickets = json.loads(raw_tickets or "[]")
                except (TypeError, ValueError):
                    tickets = []
                result_data = None
                if raw_result:
                    try:
                        result_data = json.loads(raw_result)
                    except (TypeError, ValueError):
                        result_data = None
                actual = self._extract_actual_order(result_data) if result_data else []
                payout_info = self._extract_trifecta_payout(result_data) if result_data else None
                stake = int(total_stake or 0)
                winning_ticket = payout_info.get("combination") if payout_info else (
                    "-".join(str(x) for x in actual[:3]) if len(actual) >= 3 else None
                )
                hit_stake = 0
                if winning_ticket:
                    for item in tickets:
                        if not isinstance(item, dict):
                            continue
                        ticket = str(item.get("ticket") or "").replace("－", "-").replace("−", "-").strip()
                        try:
                            amount = max(0, int(item.get("amount") or 0))
                        except (TypeError, ValueError):
                            amount = 0
                        if ticket == winning_ticket:
                            hit_stake += amount
                settled = bool(len(actual) >= 3 and len(set(actual[:3])) == 3 and payout_info)
                payout = (payout_info["payout_per_100"] * hit_stake // 100) if settled and hit_stake else 0
                net = payout - stake if settled else None
                records.append({
                    "date": str(race_date), "venue": int(venue),
                    "venue_name": BOAT_RACE_VENUE_NAMES.get(int(venue), f"場{venue}"),
                    "race": int(race_no),
                    "tickets": len(tickets), "stake": stake, "actual_order": actual or None,
                    "winning_ticket": winning_ticket, "hit_stake": hit_stake,
                    "payout_per_100": payout_info.get("payout_per_100") if payout_info else None,
                    "payout": payout if settled else None, "net": net,
                    "roi": round(payout / stake * 100, 1) if settled and stake else None,
                    "hit": bool(settled and hit_stake > 0), "settled": settled,
                    "result_source": result_source,
                    "allocation_type": "virtual_memo",
                })
            settled_rows = [r for r in records if r["settled"]]
            summary = {
                "races": len(settled_rows),
                "hits": sum(1 for r in settled_rows if r["hit"]),
                "stake": sum(r["stake"] for r in settled_rows),
                "payout": sum(r["payout"] or 0 for r in settled_rows),
                "net": sum(r["net"] or 0 for r in settled_rows),
            }
            summary["roi"] = round(summary["payout"] / summary["stake"] * 100, 1) if summary["stake"] else None
            return {**empty, "records": records, "summary": summary,
                    "pending": sum(1 for r in records if not r["settled"])}
        except (sqlite3.Error, TypeError, ValueError) as exc:
            return {**empty, "enabled": False, "error": f"{type(exc).__name__}: {str(exc)[:180]}"}

    def get_race_result_storage_status(self):
        status = self.get_history_storage_status()
        status.update({"table": "race_results", "saved_races": 0})
        if not self._db_available:
            return status
        try:
            with self._db_connect() as db:
                row = db.execute("SELECT COUNT(*) FROM race_results").fetchone()
            status["saved_races"] = int(row[0])
        except sqlite3.Error:
            status["enabled"] = False
            status["backend"] = "unavailable"
        return status


    def has_saved_prediction(self, race_date: str, venue_code: str, race_no: int) -> bool:
        """Return whether a prediction already exists; auto collection must never overwrite it."""
        if not self._db_available:
            return False
        try:
            with self._db_connect() as db:
                row = db.execute(
                    "SELECT 1 FROM race_predictions WHERE race_date=? AND venue_code=? AND race_no=? LIMIT 1",
                    (str(race_date), str(venue_code), int(race_no)),
                ).fetchone()
            return row is not None
        except (sqlite3.Error, TypeError, ValueError):
            return False

    def get_saved_race_prediction(self, race_date: str, venue_code: str, race_no: int):
        """Return one saved race prediction for the read-only dashboard."""
        if not self._db_available:
            return {"available": False, "reason": "database_unavailable"}
        if not re.fullmatch(r"\d{8}", str(race_date or "")):
            return {"available": False, "reason": "invalid_date"}
        try:
            venue = str(venue_code).strip()
            with self._db_connect() as db:
                # Normalize legacy PostgreSQL/SQLite column representations.
                # Older rows may store dates as YYYYMMDD or YYYY-MM-DD and venue
                # codes as 7, "7", or "07". Compare text forms to avoid relying
                # on implicit database casts.
                compact_date = str(race_date)
                dashed_date = f"{compact_date[:4]}-{compact_date[4:6]}-{compact_date[6:8]}"
                venue_forms = sorted({venue, venue.zfill(2) if venue.isdigit() else venue})
                row = db.execute(
                    """SELECT race_date, venue_code, race_no, heads_json, ranking_json,
                              prediction_source, saved_at
                       FROM race_predictions
                       WHERE CAST(race_date AS TEXT) IN (?, ?)
                         AND TRIM(CAST(venue_code AS TEXT)) IN (?, ?)
                         AND CAST(race_no AS INTEGER)=?
                       ORDER BY saved_at DESC LIMIT 1""",
                    (compact_date, dashed_date, venue_forms[0], venue_forms[-1], int(race_no)),
                ).fetchone()
            if not row:
                return {"available": False, "reason": "not_saved"}
            ranking = json.loads(row[4] or "[]")
            if not isinstance(ranking, list):
                ranking = []
            return {
                "available": bool(ranking),
                "race_date": str(row[0]), "venue": str(row[1]),
                "race_no": int(row[2]), "heads": json.loads(row[3] or "[]"),
                "boat_ranking": ranking, "prediction_source": str(row[5] or "legacy"),
                "saved_at": str(row[6] or ""),
            }
        except (sqlite3.Error, TypeError, ValueError, json.JSONDecodeError) as exc:
            logger.warning("SAVED_RACE_PREDICTION_READ_FAILED date=%s venue=%s race=%s error=%s",
                           race_date, venue_code, race_no, type(exc).__name__)
            return {"available": False, "reason": "read_error"}

    def get_venue_prediction_status(self, race_date: str, venue_code: str):
        """Return saved AI prediction and evaluated race numbers for one boat-racing venue."""
        if not self._db_available:
            return {"available": False, "reason": "database_unavailable", "saved_races": [], "evaluated_races": []}
        if not re.fullmatch(r"\d{8}", str(race_date or "")):
            return {"available": False, "reason": "invalid_date", "saved_races": [], "evaluated_races": []}
        try:
            venue = str(venue_code).strip()
            if not venue.isdigit() or int(venue) not in range(1, 25):
                return {"available": False, "reason": "invalid_venue", "saved_races": [], "evaluated_races": []}
            venue_forms = sorted({venue, venue.zfill(2)})
            with self._db_connect() as db:
                prediction_rows = db.execute(
                    """SELECT race_no, prediction_source, heads_json, ranking_json
                       FROM race_predictions
                       WHERE race_date IN (?, ?) AND TRIM(CAST(venue_code AS TEXT)) IN (?, ?)
                       ORDER BY race_no""",
                    (str(race_date), f"{race_date[:4]}-{race_date[4:6]}-{race_date[6:8]}", venue_forms[0], venue_forms[-1]),
                ).fetchall()
                evaluation_rows = db.execute(
                    """SELECT race_no FROM race_evaluations
                       WHERE race_date IN (?, ?) AND TRIM(CAST(venue_code AS TEXT)) IN (?, ?)
                       ORDER BY race_no""",
                    (str(race_date), f"{race_date[:4]}-{race_date[4:6]}-{race_date[6:8]}", venue_forms[0], venue_forms[-1]),
                ).fetchall()
            saved = []
            for row in prediction_rows:
                try:
                    heads = json.loads(row[2] or "[]")
                    ranking = json.loads(row[3] or "[]")
                except (TypeError, ValueError, json.JSONDecodeError):
                    heads, ranking = [], []
                saved.append({
                    "race_no": int(row[0]), "prediction_source": str(row[1] or "legacy"),
                    "heads": heads if isinstance(heads, list) else [],
                    "boat_ranking": ranking if isinstance(ranking, list) else [],
                })
            evaluated = sorted({int(row[0]) for row in evaluation_rows if row[0] is not None})
            return {"available": True, "date": str(race_date), "venue": int(venue),
                    "saved_count": len(saved), "evaluated_count": len(evaluated),
                    "saved_races": saved, "evaluated_races": evaluated}
        except Exception as exc:
            logger.warning("VENUE_PREDICTION_STATUS_READ_FAILED date=%s venue=%s error=%s", race_date, venue_code, type(exc).__name__)
            return {"available": False, "reason": "read_error", "saved_races": [], "evaluated_races": []}

    def save_model_race_prediction(self, race_date, venue_code, race_no, model_key, heads, ranking, tickets, combined_odds=None, source_label="", preserve_existing=False):
        """Persist one independently generated model forecast for fair same-race comparison."""
        if not self._db_available or model_key not in ("new_ai", "new_ai_v2", "legacy_ai", "rideside", "krestiva_character"):
            return False
        if not re.fullmatch(r"\d{8}", str(race_date)) or not str(venue_code).isdigit() or int(race_no) not in range(1, 13):
            return False
        if not isinstance(heads, list) or not isinstance(ranking, list) or not isinstance(tickets, list):
            return False
        valid_heads = [int(x) for x in heads if str(x).isdigit() and int(x) in range(1, 7)]
        valid_tickets = []
        for item in tickets:
            raw = item.get("ticket") if isinstance(item, dict) else item
            value = str(raw or "").replace("－", "-").replace("−", "-").replace(" ", "")
            if re.fullmatch(r"[1-6]-[1-6]-[1-6]", value):
                valid_tickets.append(value)
        if not valid_heads or not ranking:
            return False
        saved_at = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
        try:
            with self._db_connect() as db:
                insert_sql = """INSERT INTO model_race_predictions
                    (race_date,venue_code,race_no,model_key,heads_json,ranking_json,tickets_json,combined_odds,source_label,saved_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?)"""
                if preserve_existing:
                    # First-write-wins must be atomic across workers. A SELECT-then-UPSERT
                    # can still overwrite the original forecast when two workers race.
                    insert_sql += " ON CONFLICT(race_date,venue_code,race_no,model_key) DO NOTHING"
                else:
                    insert_sql += """ ON CONFLICT(race_date,venue_code,race_no,model_key) DO UPDATE SET
                        heads_json=excluded.heads_json,ranking_json=excluded.ranking_json,
                        tickets_json=excluded.tickets_json,combined_odds=excluded.combined_odds,
                        source_label=excluded.source_label,saved_at=excluded.saved_at"""
                db.execute(insert_sql,
                    (str(race_date),str(int(venue_code)),int(race_no),model_key,
                     json.dumps(valid_heads),json.dumps(ranking,ensure_ascii=False),
                     json.dumps(sorted(set(valid_tickets))),combined_odds,str(source_label)[:80],saved_at))
            return True
        except Exception:
            logger.exception("MODEL_RACE_PREDICTION_SAVE_FAILED model=%s", model_key)
            return False

    @_cache_verification_aggregate
    def get_model_race_comparison(self, race_date=None, limit=10000, date_from=None, date_to=None):
        """Compare model forecasts overall and on an identical race sample."""
        empty = {"available": False, "models": {}, "same_race_count": 0, "evaluated_count": 0, "same_race_comparison": {"sample_count": 0, "models": {}}}
        # A Render worker can start while another worker is applying PostgreSQL
        # schema changes. If its initial connection hit a transient deadlock,
        # retry recovery on this read endpoint before returning an empty result.
        if not self._db_available:
            self._retry_database_after_deadlock()
        if not self._db_available:
            logger.warning("MODEL_COMPARISON_UNAVAILABLE backend=%s error=%s",
                           self._db_backend, str(self._db_error or "unknown")[:180])
            return empty
        perf_last = monotonic()
        perf_parts = {}
        def _perf_mark(name):
            nonlocal perf_last
            now = monotonic()
            perf_parts[name] = round((now - perf_last) * 1000, 1)
            perf_last = now
        try:
            params = []
            where = ""
            saved_where = ""
            if race_date:
                if not re.fullmatch(r"\d{8}", str(race_date)):
                    return {**empty, "error": "invalid_date"}
                where = " AND p.race_date=?"
                saved_where = " AND race_date=?"
                params.append(str(race_date))
            elif date_from or date_to:
                if (date_from and not re.fullmatch(r"\d{8}", str(date_from))) or (date_to and not re.fullmatch(r"\d{8}", str(date_to))):
                    return {**empty, "error": "invalid_date_range"}
                if date_from and date_to and str(date_from) > str(date_to):
                    return {**empty, "error": "invalid_date_range"}
                if date_from:
                    where += " AND p.race_date>=?"
                    saved_where += " AND race_date>=?"
                    params.append(str(date_from))
                if date_to:
                    where += " AND p.race_date<=?"
                    saved_where += " AND race_date<=?"
                    params.append(str(date_to))
            with self._db_connect() as db:
                saved_count_rows = db.execute(
                    "SELECT model_key, COUNT(*) FROM model_race_predictions WHERE 1=1" + saved_where + " GROUP BY model_key",
                    tuple(params)
                ).fetchall()
                _perf_mark("saved_counts_sql")
                saved_counts = {"new_ai": 0, "new_ai_v2": 0, "legacy_ai": 0, "rideside": 0, "krestiva_character": 0}
                for saved_key, saved_count in saved_count_rows:
                    if saved_key in saved_counts and saved_key != "new_ai":
                        saved_counts[str(saved_key)] = int(saved_count or 0)
                excluded_unverified_new_ai = 0
                # Only the legacy key needs JSON inspection. Counting every model with
                # ranking_json loaded an unbounded history into memory on the 512 MiB instance.
                legacy_rows = db.execute(
                    "SELECT ranking_json FROM model_race_predictions WHERE model_key='new_ai'" + saved_where,
                    tuple(params)
                )
                # Stream legacy rows instead of materializing the full history in RAM.
                for (saved_ranking_raw,) in legacy_rows:
                    try:
                        saved_ranking = json.loads(saved_ranking_raw or "[]")
                        verified = (
                            isinstance(saved_ranking, list) and len(saved_ranking) == 6
                            and all(isinstance(item, dict)
                                and isinstance(item.get("experimental_course_evidence"), dict)
                                and item["experimental_course_evidence"].get("source") in ("independent_new_ai_features", "boatrace_official_racer_course_page")
                                and item["experimental_course_evidence"].get("verified_identity") is True
                                and item["experimental_course_evidence"].get("racer_number")
                                and item["experimental_course_evidence"].get("entry_course") in range(1, 7)
                                and all(item["experimental_course_evidence"].get(field) is not None for field in ("entry_course_top3_rate", "entry_course_average_st", "entry_course_start_order"))
                                for item in saved_ranking)
                        )
                    except (TypeError, ValueError, json.JSONDecodeError):
                        verified = False
                    if verified:
                        saved_counts["new_ai"] += 1
                    else:
                        excluded_unverified_new_ai += 1
                _perf_mark("legacy_json_scan")
                comparison_sql = """WITH selected_races AS (
                    SELECT p.race_date,p.venue_code,p.race_no
                    FROM model_race_predictions p
                    JOIN race_results r ON r.race_date=p.race_date
                      AND r.venue_code=p.venue_code AND r.race_no=p.race_no
                    WHERE p.model_key IN ('new_ai_v2','legacy_ai','rideside','krestiva_character')
                      AND substr(p.source_label, 1, 5)='auto_'
                      AND r.collected_at IS NOT NULL
                      AND p.saved_at <= r.collected_at""" + where + """
                    GROUP BY p.race_date,p.venue_code,p.race_no
                    HAVING COUNT(DISTINCT p.model_key)=4
                    ORDER BY p.race_date DESC,p.venue_code,p.race_no
                    LIMIT ?
                )
                SELECT p.race_date,p.venue_code,p.race_no,p.model_key,
                    p.heads_json,
                    CASE WHEN p.model_key='new_ai_v2' THEN p.ranking_json ELSE NULL END,
                    p.tickets_json,r.result_json
                FROM selected_races s
                JOIN model_race_predictions p ON p.race_date=s.race_date
                  AND p.venue_code=s.venue_code AND p.race_no=s.race_no
                JOIN race_results r ON r.race_date=p.race_date
                  AND r.venue_code=p.venue_code AND r.race_no=p.race_no
                WHERE p.model_key IN ('new_ai_v2','legacy_ai','rideside','krestiva_character')
                  AND substr(p.source_label, 1, 5)='auto_'
                  AND r.collected_at IS NOT NULL
                  AND p.saved_at <= r.collected_at
                ORDER BY p.race_date DESC,p.venue_code,p.race_no,p.model_key"""
                # Apply the cap to complete race keys, then retrieve all four
                # eligible model rows for every selected race.
                comparison_params = tuple(params + [max(1, min(int(limit), 10000))])
                # Keep EXPLAIN out of the request path: planning every page adds latency
                # and emits a large plan log without changing the comparison result.
                comparison_query_started = monotonic()
                rows = db.execute(comparison_sql, comparison_params).fetchall()
                comparison_query_ms = round((monotonic() - comparison_query_started) * 1000, 1)
                # The comparison query already joins the exact official result row.
                # Read result_json in that same query instead of issuing a second
                # tuple-IN lookup for every distinct race.
                _perf_mark("evaluated_rows_sql")
                perf_parts["comparison_query_sql"] = comparison_query_ms
                perf_parts["official_result_fetch"] = 0.0
                model_keys = ("new_ai_v2", "legacy_ai", "rideside", "krestiva_character")
                by_model = {k: {"saved": saved_counts.get(k, 0), "evaluated": 0, "pending": saved_counts.get(k, 0),
                                "head_hits": 0, "candidate_hits": 0, "ticket_hits": 0,
                                "payout": None, "stake": None, "roi": None} for k in model_keys}
                by_model["new_ai_v2"]["excluded_unverified"] = 0
                by_model["new_ai_v2"]["exclusion_reason"] = "独立スコア版の予想のみを集計します。"
                races = {}
                # Official result JSON is shared by every model row for the same race.
                # Parse and normalize its finish order once, without changing validation rules.
                result_order_cache = {}
                for row in rows:
                    date, venue, rno, key, heads_raw, ranking_raw, tickets_raw, result_raw = row
                    if key not in by_model:
                        continue
                    if key == "new_ai_v2":
                        try:
                            saved_ranking = json.loads(ranking_raw or "[]")
                            verified = isinstance(saved_ranking, list) and len(saved_ranking) == 6 and all(isinstance(item, dict) and item.get("new_ai_version") == "independent_v2" for item in saved_ranking)
                        except (TypeError, ValueError, json.JSONDecodeError):
                            verified = False
                        if not verified:
                            continue
                    stat = by_model[key]
                    try:
                        heads = json.loads(heads_raw or "[]")
                        tickets = json.loads(tickets_raw or "[]")
                        race_key = (date, venue, rno)
                        if race_key not in result_order_cache:
                            result = json.loads(result_raw or "{}")
                            order = result.get("finish_order") or result.get("actual_order") or result.get("order") or []
                            if not order and isinstance(result.get("racers"), dict):
                                order = sorted([(int(v.get("place_number") or 99), int(k)) for k, v in result["racers"].items()], key=lambda x: x[0])
                                order = [x[1] for x in order]
                            if order and isinstance(order[0], list):
                                order = [x[0] for x in order]
                            order = [int(x) for x in order if str(x).isdigit()]
                            valid_top_three = (
                                len(order) >= 3
                                and len(set(order[:3])) == 3
                                and all(lane in range(1, 7) for lane in order[:3])
                            )
                            result_order_cache[race_key] = tuple(order[:3]) if valid_top_three else None
                        order = result_order_cache[race_key]
                        if order is None:
                            continue
                        head_hit = int(bool(heads) and int(order[0]) == int(heads[0]))
                        candidate_hit = int(int(order[0]) in [int(x) for x in heads])
                        winning = "-".join(map(str, order[:3]))
                        ticket_hit = int(winning in set(str(x) for x in tickets))
                        stat["evaluated"] += 1
                        stat["head_hits"] += head_hit
                        stat["candidate_hits"] += candidate_hit
                        stat["ticket_hits"] += ticket_hit
                        race_key = (date, venue, rno)
                        races.setdefault(race_key, {})[key] = {"head_hit": head_hit, "candidate_hit": candidate_hit, "ticket_hit": ticket_hit}
                    except Exception:
                        continue
                _perf_mark("model_rows_python")
                for stat in by_model.values():
                    n = stat["evaluated"]
                    stat["pending"] = max(0, stat["saved"] - n)
                    stat["head_hit_rate"] = round(stat["head_hits"] / n * 100, 1) if n else None
                    stat["head_candidate_hit_rate"] = round(stat["candidate_hits"] / n * 100, 1) if n else None
                    stat["ticket_hit_rate"] = round(stat["ticket_hits"] / n * 100, 1) if n else None
                common_races = [metrics for metrics in races.values() if all(k in metrics for k in model_keys)]
                same_race_models = {}
                sample_count = len(common_races)
                coverage = {"first_prediction_date": None, "last_prediction_date": None,
                            "first_result_date": None, "last_result_date": None,
                            "four_model_saved_races": 0, "uncompared_races": 0}
                try:
                    # Count common saves from the canonical prediction table using
                    # correlated EXISTS. This avoids join fan-out and keeps the date
                    # predicate scoped to the anchor model row.
                    common_where = saved_where.replace("race_date", "p0.race_date")
                    coverage_row = db.execute(
                        "SELECT MIN(race_date), MAX(race_date), COUNT(*) FROM ("
                        "SELECT race_date,venue_code,race_no FROM model_race_predictions WHERE 1=1" + saved_where +
                        " GROUP BY race_date,venue_code,race_no "
                        "HAVING COUNT(DISTINCT CASE WHEN model_key IN "
                        "('new_ai_v2','legacy_ai','rideside','krestiva_character') THEN model_key END)=4) AS common_races",
                        tuple(params)
                    ).fetchone()
                    coverage["first_prediction_date"] = coverage_row[0] if coverage_row else None
                    coverage["last_prediction_date"] = coverage_row[1] if coverage_row else None
                    coverage["four_model_saved_races"] = int(coverage_row[2] or 0) if coverage_row else 0
                    result_where = ""
                    if race_date:
                        result_where = " WHERE race_date=?"
                    elif date_from or date_to:
                        result_clauses = []
                        if date_from:
                            result_clauses.append("race_date>=?")
                        if date_to:
                            result_clauses.append("race_date<=?")
                        result_where = " WHERE " + " AND ".join(result_clauses)
                    result_row = db.execute(
                        "SELECT MIN(race_date),MAX(race_date) FROM race_results" + result_where,
                        tuple(params)
                    ).fetchone()
                    coverage["first_result_date"] = result_row[0] if result_row else None
                    coverage["last_result_date"] = result_row[1] if result_row else None
                    coverage["uncompared_races"] = max(0, coverage["four_model_saved_races"] - sample_count)
                except Exception:
                    logger.exception("MODEL_COMPARISON_COVERAGE_READ_FAILED")
                _perf_mark("coverage_sql")
                # Read-only diagnostics are fetched in one joined query instead of one query per race.
                # Keep the same four-model eligibility and reason classification.
                uncompared_details = []
                try:
                    diagnostic_rows = db.execute(
                        "SELECT k.race_date,k.venue_code,k.race_no,p.model_key,"
                        "CASE WHEN p.model_key='new_ai_v2' THEN p.ranking_json ELSE NULL END,"
                        "r.result_json,p.heads_json,p.tickets_json,p.source_label,p.saved_at,r.collected_at "
                        "FROM (SELECT DISTINCT p0.race_date,p0.venue_code,p0.race_no "
                        "FROM model_race_predictions p0 "
                        "WHERE p0.model_key='new_ai_v2'" + saved_where.replace("race_date", "p0.race_date") +
                        " AND EXISTS (SELECT 1 FROM model_race_predictions p1 "
                        "WHERE p1.race_date=p0.race_date AND p1.venue_code=p0.venue_code "
                        "AND p1.race_no=p0.race_no AND p1.model_key='legacy_ai') "
                        "AND EXISTS (SELECT 1 FROM model_race_predictions p2 "
                        "WHERE p2.race_date=p0.race_date AND p2.venue_code=p0.venue_code "
                        "AND p2.race_no=p0.race_no AND p2.model_key='rideside') "
                        "AND EXISTS (SELECT 1 FROM model_race_predictions p3 "
                        "WHERE p3.race_date=p0.race_date AND p3.venue_code=p0.venue_code "
                        "AND p3.race_no=p0.race_no AND p3.model_key='krestiva_character') "
                        "ORDER BY p0.race_date DESC,p0.venue_code,p0.race_no LIMIT 100) k "
                        "JOIN model_race_predictions p ON p.race_date=k.race_date "
                        "AND p.venue_code=k.venue_code AND p.race_no=k.race_no "
                        "LEFT JOIN race_results r ON r.race_date=k.race_date "
                        "AND r.venue_code=k.venue_code AND r.race_no=k.race_no "
                        "WHERE p.model_key IN ('new_ai_v2','legacy_ai','rideside','krestiva_character') "
                        "ORDER BY k.race_date DESC,k.venue_code,k.race_no LIMIT 400",
                        tuple(params)
                    ).fetchall()
                    _perf_mark("diagnostics_sql")
                    diagnostics_by_race = {}
                    for row in diagnostic_rows:
                        race_key = (row[0], row[1], row[2])
                        diagnostics_by_race.setdefault(race_key, []).append(
                            (row[3], row[4], row[5], row[6], row[7], row[8], row[9], row[10])
                        )
                    common_race_keys = {race_key for race_key, metrics in races.items()
                                        if all(model_key in metrics for model_key in model_keys)}
                    for race_date_value, venue_value, race_no_value in diagnostics_by_race:
                        if (race_date_value, venue_value, race_no_value) in common_race_keys:
                            continue
                        diagnostic_rows = diagnostics_by_race[(race_date_value, venue_value, race_no_value)]
                        diagnostic_by_model = {row[0]: row for row in diagnostic_rows}
                        reason = None
                        result_raw = next((row[2] for row in diagnostic_rows if row[2] is not None), None)
                        if result_raw is None:
                            reason = "確定結果が未保存"
                        else:
                            try:
                                result_data = json.loads(result_raw or "{}")
                                finish_order = result_data.get("finish_order") or result_data.get("actual_order") or result_data.get("order") or []
                                if not finish_order and isinstance(result_data.get("racers"), dict):
                                    finish_order = sorted(
                                        [(int(v.get("place_number") or 99), int(k)) for k, v in result_data["racers"].items()],
                                        key=lambda x: x[0]
                                    )
                                    finish_order = [x[1] for x in finish_order]
                                if finish_order and isinstance(finish_order[0], list):
                                    finish_order = [x[0] for x in finish_order]
                                finish_order = [int(x) for x in finish_order if str(x).isdigit()]
                                if (len(finish_order) < 3 or len(set(finish_order[:3])) != 3
                                        or any(lane not in range(1, 7) for lane in finish_order[:3])):
                                    reason = "確定着順3着分が未確定または形式不正"
                            except Exception:
                                reason = "確定結果データの読み取り不可"
                        if reason is None:
                            for required_model in model_keys:
                                model_row = diagnostic_by_model.get(required_model)
                                if model_row is None:
                                    reason = f"{required_model}の保存行がありません"
                                    break
                                source_label = str(model_row[5] or "")
                                saved_at = str(model_row[6] or "")
                                collected_at = str(model_row[7] or "")
                                if not source_label.startswith("auto_"):
                                    reason = f"{required_model}の保存元が自動予想ではありません"
                                    break
                                if not saved_at or not collected_at:
                                    reason = f"{required_model}の保存時刻または確定結果の収集時刻がありません"
                                    break
                                if saved_at > collected_at:
                                    reason = f"{required_model}の予想保存が確定結果の収集後です"
                                    break
                        if reason is None:
                            new_ai_row = diagnostic_by_model.get("new_ai_v2")
                            try:
                                new_ai_ranking = json.loads(new_ai_row[1] or "[]") if new_ai_row else []
                                if not (isinstance(new_ai_ranking, list) and len(new_ai_ranking) == 6
                                        and all(isinstance(item, dict) and item.get("new_ai_version") == "independent_v2"
                                                for item in new_ai_ranking)):
                                    reason = "新AI v2の独立版データ条件を満たさない"
                            except (TypeError, ValueError, json.JSONDecodeError):
                                reason = "新AI v2の予想データを読み取れない"
                        # The common-sample builder also requires parseable heads/tickets
                        # for every model. Diagnose those failures explicitly; otherwise
                        # the UI can show excluded races with no explanation.
                        if reason is None:
                            for required_model in model_keys:
                                model_row = diagnostic_by_model.get(required_model)
                                if model_row is None:
                                    reason = f"{required_model}の保存行がありません"
                                    break
                                try:
                                    parsed_heads = json.loads(model_row[3] or "[]")
                                    parsed_tickets = json.loads(model_row[4] or "[]")
                                    if not isinstance(parsed_heads, list) or not isinstance(parsed_tickets, list):
                                        reason = f"{required_model}の頭候補・買い目データ形式が不正です"
                                        break
                                except (TypeError, ValueError, json.JSONDecodeError, IndexError):
                                    reason = f"{required_model}の順位データを読み取れません"
                                    break
                        if reason is None:
                            reason = "4モデル共通保存・確定結果はありますが、共通比較の評価処理に入りませんでした（個別条件を特定できず）"
                        uncompared_details.append({
                            "race_date": str(race_date_value),
                            "venue_code": str(venue_value),
                            "race_no": int(race_no_value),
                            "reason": reason
                        })
                except Exception:
                    logger.exception("MODEL_COMPARISON_UNCOMPARED_DIAGNOSTIC_FAILED")
                _perf_mark("diagnostics_python")
                logger.warning("MODEL_COMPARISON_PROFILE date=%s range=%s..%s limit=%s parts_ms=%s rows=%s diagnostics=%s", race_date, date_from, date_to, limit, json.dumps(perf_parts, ensure_ascii=False), len(rows), len(diagnostic_rows) if "diagnostic_rows" in locals() else 0)
                coverage["uncompared_details"] = uncompared_details
                coverage["diagnostic_count"] = len(uncompared_details)
                coverage["diagnostics_limit"] = 100
                coverage["diagnostics_truncated"] = (
                    coverage["uncompared_races"] > len(uncompared_details)
                )
                for key in model_keys:
                    head_hits = sum(r[key]["head_hit"] for r in common_races)
                    candidate_hits = sum(r[key]["candidate_hit"] for r in common_races)
                    ticket_hits = sum(r[key]["ticket_hit"] for r in common_races)
                    same_race_models[key] = {
                        "evaluated": sample_count,
                        "head_hits": head_hits,
                        "candidate_hits": candidate_hits,
                        "ticket_hits": ticket_hits,
                        "head_hit_rate": round(head_hits / sample_count * 100, 1) if sample_count else None,
                        "head_candidate_hit_rate": round(candidate_hits / sample_count * 100, 1) if sample_count else None,
                        "ticket_hit_rate": round(ticket_hits / sample_count * 100, 1) if sample_count else None,
                    }
                return {"available": True, "models": by_model, "same_race_count": sample_count,
                        "same_race_comparison": {"sample_count": sample_count, "models": same_race_models},
                        "coverage": coverage,
                        "evaluated_count": len(races), "date": race_date, "date_from": date_from, "date_to": date_to,
                        "note": "通常集計は各モデルの有効な確定結果を分母にします。同一レース比較は4モデルすべての予想と確定結果が揃った同じレースだけを分母にします。購入金額・払戻が紐付かない回収率は算出しません。"}
        except Exception as exc:
            logger.exception("MODEL_RACE_COMPARISON_FAILED")
            return {**empty, "error": type(exc).__name__}

    def save_provisional_race_prediction(self, race_date, venue_code, race_no, heads, ranking, tickets, source_label="entry_sheet_provisional"):
        """Save an entry-sheet-only forecast separately from final predictions/evaluation."""
        if not self._db_available or not re.fullmatch(r"\d{8}", str(race_date)):
            return False
        if not str(venue_code).isdigit() or int(race_no) not in range(1, 13):
            return False
        if not isinstance(heads, list) or not isinstance(ranking, list) or len(ranking) != 6:
            return False
        valid_heads = [int(x) for x in heads if str(x).isdigit() and int(x) in range(1, 7)]
        valid_tickets = [str(x) for x in tickets if re.fullmatch(r"[1-6]-[1-6]-[1-6]", str(x))]
        if not valid_heads:
            return False
        saved_at = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
        try:
            with self._db_connect() as db:
                db.execute("""INSERT INTO provisional_race_predictions
                    (race_date,venue_code,race_no,heads_json,ranking_json,tickets_json,source_label,saved_at)
                    VALUES (?,?,?,?,?,?,?,?)
                    ON CONFLICT(race_date,venue_code,race_no) DO UPDATE SET
                    heads_json=excluded.heads_json,ranking_json=excluded.ranking_json,
                    tickets_json=excluded.tickets_json,source_label=excluded.source_label,
                    saved_at=excluded.saved_at""",
                    (str(race_date),str(int(venue_code)),int(race_no),
                     json.dumps(valid_heads),json.dumps(ranking,ensure_ascii=False),
                     json.dumps(sorted(set(valid_tickets))),str(source_label)[:80],saved_at))
            return True
        except Exception:
            logger.exception("PROVISIONAL_RACE_PREDICTION_SAVE_FAILED date=%s venue=%s race=%s",
                             race_date, venue_code, race_no)
            return False

    def save_race_prediction(self, race, ranking, scenarios, heads=None, combined_odds=None, stake_tier=None, feature_evidence=None, prediction_source="manual"):
        if not self._db_available:
            return False
        race_date = getattr(race, "race_date", None) or datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
        if not (isinstance(race_date, str) and len(race_date) == 8 and race_date.isdigit()):
            race_date = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
        selected_heads = [int(value) for value in (heads if heads is not None else [row["boat"] for row in ranking[:2]])]
        tickets = candidate_tickets(selected_heads) if selected_heads else []
        saved_at = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat()
        try:
            with self._db_connect() as db:
                if combined_odds is None:
                    snapshot_row = db.execute("""
                        SELECT payload_json, source, collected_at FROM race_odds_snapshots
                        WHERE race_date=? AND venue_code=? AND race_no=?
                    """, (race_date, f"{int(race.venue):02d}", int(race.race_no))).fetchone()
                    if snapshot_row:
                        try:
                            snapshot_payload = json.loads(snapshot_row[0] or "{}")
                            snapshot_odds = snapshot_payload.get("odds") or snapshot_payload.get("live_odds") or {}
                            combined_odds = _complete_combined_odds(tickets, snapshot_odds)
                            if combined_odds is not None:
                                evidence = feature_evidence if isinstance(feature_evidence, dict) else {}
                                evidence = dict(evidence)
                                evidence["odds_snapshot"] = {
                                    "combined_odds": combined_odds,
                                    "ticket_count": len(tickets),
                                    "source": str(snapshot_row[1] or "unknown"),
                                    "captured_at": str(snapshot_payload.get("live_fetched_at") or snapshot_payload.get("fetched_at") or snapshot_row[2]),
                                    "phase": str(snapshot_payload.get("odds_phase") or "live"),
                                }
                                feature_evidence = evidence
                        except (TypeError, ValueError, AttributeError):
                            pass
                cursor = db.execute("""INSERT INTO race_predictions
                    (race_date, venue_code, race_no, heads_json, ranking_json, scenarios_json, predicted_tickets_json, combined_odds, stake_tier, feature_evidence_json, prediction_source, saved_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(race_date, venue_code, race_no) DO UPDATE SET
                    heads_json=excluded.heads_json, ranking_json=excluded.ranking_json,
                    scenarios_json=excluded.scenarios_json, predicted_tickets_json=excluded.predicted_tickets_json,
                    combined_odds=excluded.combined_odds, stake_tier=excluded.stake_tier,
                    feature_evidence_json=excluded.feature_evidence_json, prediction_source=excluded.prediction_source,
                    saved_at=excluded.saved_at
                    WHERE race_predictions.prediction_source = excluded.prediction_source
                       OR race_predictions.prediction_source NOT IN ('auto','manual')""",
                    (race_date, str(race.venue), int(race.race_no), json.dumps(selected_heads),
                     json.dumps(ranking, ensure_ascii=False), json.dumps(scenarios, ensure_ascii=False),
                     json.dumps(tickets, ensure_ascii=False), combined_odds, stake_tier,
                     json.dumps(feature_evidence or {}, ensure_ascii=False),
                     prediction_source if prediction_source in ("manual", "auto") else "legacy", saved_at))
                saved = cursor.rowcount == 1
            return saved
        except (sqlite3.Error, TypeError, ValueError, KeyError):
            return False


    @staticmethod
    def _scenario_decision_method(data):
        """Read an explicitly supplied official decision-method field; never infer it."""
        if not isinstance(data, dict):
            return None
        result = data.get("result") if isinstance(data.get("result"), dict) else data
        for key in ("decision_method", "kimarite", "winning_method", "race_kimarite", "決まり手"):
            value = result.get(key) if isinstance(result, dict) else None
            if isinstance(value, dict):
                value = value.get("name") or value.get("label") or value.get("value")
            if value not in (None, ""):
                return str(value).strip()
        return None

    @staticmethod
    def _scenario_method_matches(scenario_key, actual_method):
        if not actual_method:
            return None
        normalized = str(actual_method).replace(" ", "").replace("　", "")
        aliases = {
            "escape": ("逃げ", "イン逃げ"),
            "sashi": ("差し", "抜き差し"),
            "makuri": ("まくり",),
            "makuri_sashi": ("まくり差し", "捲り差し"),
        }
        return int(any(alias in normalized for alias in aliases.get(scenario_key, ())))

    def save_scenario_predictions(self, race, scenarios, ranking, prediction_source="auto", race_date=None):
        """Persist four independent six-ticket scenario forecasts at pre-deadline time."""
        if not self._db_available or not isinstance(scenarios, dict) or not ranking:
            return False
        race_date = str(race_date or getattr(race, "race_date", "") or "")
        if not re.fullmatch(r"\d{8}", race_date):
            return False
        venue = str(getattr(race, "venue", ""))
        race_no = int(getattr(race, "race_no", 0))
        ranked_boats = [int(row.get("boat")) for row in ranking if row.get("boat") in range(1, 7)]
        scenario_defs = []
        escape_score = float(scenarios.get("escape") or 0)
        scenario_defs.append(("escape", "逃げ", 1, escape_score))
        for key, label in (("sashi", "差し"), ("makuri", "まくり"), ("makuri_sashi", "まくり差し")):
            candidates = scenarios.get(key) or []
            if isinstance(candidates, dict):
                candidates = [{"boat": boat, "probability": score} for boat, score in candidates.items()]
            valid = [x for x in candidates if isinstance(x, dict) and str(x.get("boat", "")).isdigit() and int(x["boat"]) in range(2,7)]
            if valid:
                best = max(valid, key=lambda x: float(x.get("probability") or 0))
                scenario_defs.append((key, label, int(best["boat"]), float(best.get("probability") or 0)))
            else:
                fallback = next((boat for boat in ranked_boats if boat != 1), None)
                if fallback is not None:
                    scenario_defs.append((key, label, fallback, 0.0))
        if len(scenario_defs) != 4:
            return False
        saved_at = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
        try:
            saved_count = 0
            with self._db_connect() as db:
                for key, label, head, score in scenario_defs:
                    tickets = candidate_tickets([head])[:6]
                    cursor = db.execute("""INSERT INTO race_scenario_predictions
                        (race_date,venue_code,race_no,scenario_key,scenario_label,head_boat,score,tickets_json,combined_odds,prediction_source,saved_at)
                        VALUES (?,?,?,?,?,?,?,?,NULL,?,?)
                        ON CONFLICT(race_date,venue_code,race_no,scenario_key) DO UPDATE SET
                        scenario_label=excluded.scenario_label,head_boat=excluded.head_boat,
                        score=excluded.score,tickets_json=excluded.tickets_json,
                        prediction_source=excluded.prediction_source,saved_at=excluded.saved_at
                        WHERE race_scenario_predictions.prediction_source = excluded.prediction_source
                           OR race_scenario_predictions.prediction_source NOT IN ('auto','manual')""",
                        (race_date, venue, race_no, key, label, head, score,
                         json.dumps(tickets, ensure_ascii=False),
                         prediction_source if prediction_source in ("auto","manual") else "legacy", saved_at))
                    if cursor.rowcount == 1:
                        saved_count += 1
            return saved_count == len(scenario_defs)
        except (sqlite3.Error, TypeError, ValueError):
            logger.exception("SCENARIO_PREDICTION_SAVE_FAILED date=%s venue=%s race=%s", race_date, venue, race_no)
            return False

    def _evaluate_saved_scenarios(self, race_date, venue, race_no, result_data):
        actual = self._extract_actual_order(result_data)
        if not actual or len(actual) < 3:
            return 0
        actual_ticket = "-".join(str(x) for x in actual[:3])
        decision_method = self._scenario_decision_method(result_data)
        payout = self._extract_trifecta_payout(result_data)
        payout_per_100 = payout.get("payout_per_100") if payout else None
        evaluated_at = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
        # A rolling deploy can briefly overlap schema maintenance and result writes.
        # Retry only PostgreSQL deadlocks; each attempt gets a fresh transaction.
        for attempt in range(3):
            try:
                with self._db_connect() as db:
                    rows = db.execute("""SELECT scenario_key,tickets_json FROM race_scenario_predictions
                        WHERE race_date=? AND venue_code=? AND race_no=?""",
                        (str(race_date), str(venue), int(race_no))).fetchall()
                    count = 0
                    for key, raw_tickets in rows:
                        tickets = json.loads(raw_tickets or "[]")
                        hit = int(actual_ticket in set(tickets))
                        method_match = self._scenario_method_matches(key, decision_method)
                        db.execute("""INSERT INTO race_scenario_evaluations
                            (race_date,venue_code,race_no,scenario_key,actual_order_json,actual_decision_method,
                             ticket_hit,method_match,payout_per_100,evaluated_at)
                            VALUES (?,?,?,?,?,?,?,?,?,?)
                            ON CONFLICT(race_date,venue_code,race_no,scenario_key) DO UPDATE SET
                            actual_order_json=excluded.actual_order_json,
                            actual_decision_method=excluded.actual_decision_method,
                            ticket_hit=excluded.ticket_hit,method_match=excluded.method_match,
                            payout_per_100=excluded.payout_per_100,evaluated_at=excluded.evaluated_at""",
                            (str(race_date), str(venue), int(race_no), key, json.dumps(actual),
                             decision_method, hit, method_match, payout_per_100, evaluated_at))
                        count += 1
                    return count
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if "deadlock detected" in message and attempt < 2:
                    logger.warning(
                        "SCENARIO_EVALUATION_DEADLOCK_RETRY date=%s venue=%s race=%s attempt=%s",
                        race_date, venue, race_no, attempt + 1
                    )
                    import time
                    time.sleep(0.2 * (attempt + 1))
                    continue
                logger.exception("SCENARIO_EVALUATION_FAILED date=%s venue=%s race=%s", race_date, venue, race_no)
                return 0
            except (TypeError, ValueError):
                logger.exception("SCENARIO_EVALUATION_FAILED date=%s venue=%s race=%s", race_date, venue, race_no)
                return 0
        return 0

    @_cache_verification_aggregate
    def get_scenario_performance(self, race_date=None):
        self._retry_database_after_deadlock()
        """Six tickets at 100 yen each: simulation ROI from official trifecta dividend."""
        result = {"enabled": bool(self._db_available), "date": race_date, "scenarios": [],
                  "evaluated_races": 0, "note": "各展開6点×各100円の参考シミュレーション。決まり手未取得は一致率の分母から除外。"}
        if not self._db_available:
            return result
        params = []
        where = ""
        if race_date:
            where = "WHERE e.race_date=?"
            params.append(str(race_date))
        try:
            with self._db_connect() as db:
                rows = db.execute(f"""SELECT p.scenario_key,p.scenario_label,
                    COUNT(e.race_no),SUM(e.ticket_hit),
                    SUM(CASE WHEN e.method_match IS NOT NULL THEN 1 ELSE 0 END),
                    SUM(CASE WHEN e.method_match=1 THEN 1 ELSE 0 END),
                    SUM(CASE WHEN e.ticket_hit=1 THEN COALESCE(e.payout_per_100,0) ELSE 0 END)
                    FROM race_scenario_predictions p JOIN race_scenario_evaluations e
                    ON e.race_date=p.race_date AND e.venue_code=p.venue_code
                    AND e.race_no=p.race_no AND e.scenario_key=p.scenario_key
                    {where} GROUP BY p.scenario_key,p.scenario_label
                    ORDER BY CASE p.scenario_key WHEN 'escape' THEN 1 WHEN 'sashi' THEN 2 WHEN 'makuri' THEN 3 ELSE 4 END""", params).fetchall()
                for key,label,count,hits,method_count,method_hits,payout_sum in rows:
                    count=int(count or 0);hits=int(hits or 0);method_count=int(method_count or 0);method_hits=int(method_hits or 0)
                    stake=count*600;payout_sum=int(payout_sum or 0)
                    result["scenarios"].append({
                        "key":key,"label":label,"races":count,"ticket_hits":hits,
                        "hit_rate":round(hits/count*100,1) if count else None,
                        "method_samples":method_count,"method_matches":method_hits,
                        "method_match_rate":round(method_hits/method_count*100,1) if method_count else None,
                        "simulated_stake":stake,"simulated_payout":payout_sum,
                        "roi":round(payout_sum/stake*100,1) if stake else None
                    })
                # Count saved predictions, matched evaluations and orphan evaluations
                # independently. The history endpoint is row-limited (4 scenario rows
                # per race), so its grouped length must never be presented as total saves.
                pred_where = "WHERE p.race_date=?" if race_date else ""
                pred_params = [str(race_date)] if race_date else []
                result["prediction_rows"] = int(db.execute(
                    f"SELECT COUNT(*) FROM race_scenario_predictions p {pred_where}",
                    pred_params).fetchone()[0] or 0)
                result["prediction_races"] = int(db.execute(
                    f"SELECT COUNT(DISTINCT p.race_date||'-'||p.venue_code||'-'||p.race_no) FROM race_scenario_predictions p {pred_where}",
                    pred_params).fetchone()[0] or 0)
                result["evaluation_rows"] = int(db.execute(
                    f"SELECT COUNT(*) FROM race_scenario_evaluations e {where}",
                    params).fetchone()[0] or 0)
                matched_where = "WHERE e.race_date=?" if race_date else ""
                matched_params = [str(race_date)] if race_date else []
                result["evaluated_races"] = int(db.execute(
                    f"""SELECT COUNT(DISTINCT e.race_date||'-'||e.venue_code||'-'||e.race_no)
                    FROM race_scenario_evaluations e
                    JOIN race_scenario_predictions p
                    ON p.race_date=e.race_date AND p.venue_code=e.venue_code
                    AND p.race_no=e.race_no AND p.scenario_key=e.scenario_key
                    {matched_where}""",
                    matched_params).fetchone()[0] or 0)
                result["orphan_evaluation_rows"] = int(db.execute(
                    f"""SELECT COUNT(*) FROM race_scenario_evaluations e
                    LEFT JOIN race_scenario_predictions p
                    ON p.race_date=e.race_date AND p.venue_code=e.venue_code
                    AND p.race_no=e.race_no AND p.scenario_key=e.scenario_key
                    {("WHERE e.race_date=? AND p.scenario_key IS NULL" if race_date else "WHERE p.scenario_key IS NULL")}""",
                    ([str(race_date)] if race_date else [])).fetchone()[0] or 0)
            return result
        except sqlite3.Error as exc:
            return {**result,"enabled":False,"error":f"{type(exc).__name__}: {str(exc)[:180]}"}

    @_cache_verification_aggregate
    def get_scenario_history(self, race_date=None, limit=200):
        self._retry_database_after_deadlock()
        if not self._db_available:
            return {"enabled":False,"races":[]}
        params=[];where=""
        if race_date:
            where="WHERE p.race_date=?";params.append(str(race_date))
        params.append(max(1,min(int(limit),2000)))
        try:
            with self._db_connect() as db:
                rows=db.execute(f"""SELECT p.race_date,p.venue_code,p.race_no,
                    p.scenario_key,p.scenario_label,p.head_boat,p.score,p.tickets_json,p.saved_at,
                    e.actual_order_json,e.actual_decision_method,e.ticket_hit,e.method_match,e.payout_per_100,
                    CASE WHEN rr.race_no IS NOT NULL THEN 1 ELSE 0 END AS result_saved
                    FROM race_scenario_predictions p
                    LEFT JOIN race_scenario_evaluations e
                    ON e.race_date=p.race_date AND e.venue_code=p.venue_code
                    AND e.race_no=p.race_no AND e.scenario_key=p.scenario_key
                    LEFT JOIN race_results rr
                    ON rr.race_date=p.race_date
                    AND CAST(rr.venue_code AS INTEGER)=CAST(p.venue_code AS INTEGER)
                    AND CAST(rr.race_no AS INTEGER)=CAST(p.race_no AS INTEGER)
                    {where} ORDER BY p.race_date DESC,p.venue_code,p.race_no,
                    CASE p.scenario_key WHEN 'escape' THEN 1 WHEN 'sashi' THEN 2 WHEN 'makuri' THEN 3 ELSE 4 END
                    LIMIT ?""",params).fetchall()
            races={}
            for row in rows:
                date,venue,rno,key,label,head,score,tickets,saved,actual,method,hit,match,payout,result_saved=row
                ident=(date,venue,rno)
                item=races.setdefault(ident,{"date":date,"venue":venue,"race_no":rno,"scenarios":[],"pending_scenarios":[],"result_saved":bool(result_saved)})
                parsed_actual=json.loads(actual) if actual else None
                item["scenarios"].append({"key":key,"label":label,"head":head,"score":score,
                    "tickets":json.loads(tickets or "[]"),"saved_at":saved,
                    "actual_order":parsed_actual,
                    "actual_decision_method":method,"ticket_hit":None if hit is None else bool(hit),
                    "method_match":None if match is None else bool(match),"payout_per_100":payout})
                if parsed_actual is None:
                    item["pending_scenarios"].append(str(key))
                item["result_saved"] = item["result_saved"] or bool(result_saved)
            return {"enabled":True,"races":list(races.values())}
        except Exception as exc:
            logger.exception("SCENARIO_HISTORY_READ_FAILED")
            return {"enabled":False,"races":[],"error":f"{type(exc).__name__}: {str(exc)[:180]}"}

    def reconcile_pending_scenario_races(self, race_date=None, limit=200):
        """Re-evaluate every saved scenario prediction that has a stored official result."""
        self._retry_database_after_deadlock()
        if not self._db_available:
            return {"enabled": False, "date": race_date, "processed_races": 0,
                    "evaluated_rows": 0, "skipped": 0, "error": "database_unavailable"}
        if race_date and not re.fullmatch(r"\d{8}", str(race_date)):
            raise ValueError("日付はYYYYMMDD形式で指定してください。")
        max_rows = max(1, min(int(limit), 500))
        try:
            params = []
            where = ""
            if race_date:
                where = "AND p.race_date=?"
                params.append(str(race_date))
            params.append(max_rows)
            with self._db_connect() as db:
                rows = db.execute(f"""
                    SELECT p.race_date,p.venue_code,p.race_no,r.result_json
                    FROM race_scenario_predictions p
                    JOIN race_results r
                      ON r.race_date=p.race_date
                     AND r.venue_code=p.venue_code
                     AND r.race_no=p.race_no
                    WHERE 1=1 {where}
                    GROUP BY p.race_date,p.venue_code,p.race_no,r.result_json
                    ORDER BY p.race_date,p.venue_code,p.race_no
                    LIMIT ?
                """, params).fetchall()
            processed_races = evaluated_rows = skipped = 0
            for date_value, venue_code, race_no, raw_result in rows:
                try:
                    result_data = json.loads(raw_result or "{}") if isinstance(raw_result, (str, bytes, bytearray)) else (raw_result or {})
                except (TypeError, ValueError):
                    skipped += 1
                    continue
                count = self._evaluate_saved_scenarios(
                    str(date_value), str(venue_code), int(race_no), result_data
                )
                if count:
                    processed_races += 1
                    evaluated_rows += int(count)
                else:
                    skipped += 1
            return {
                "enabled": True, "date": race_date,
                "processed_races": processed_races,
                "evaluated_rows": evaluated_rows,
                "skipped": skipped,
                "source": "saved_official_results",
            }
        except (sqlite3.Error, TypeError, ValueError) as exc:
            logger.exception("PENDING_SCENARIO_RECONCILIATION_FAILED date=%s", race_date)
            return {
                "enabled": False, "date": race_date,
                "processed_races": 0, "evaluated_rows": 0, "skipped": 0,
                "error": f"{type(exc).__name__}: {str(exc)[:180]}",
            }

    @staticmethod
    def _extract_actual_order(data):
        """Extract finish order from v1 result racers, with trifecta payout fallback."""
        if not isinstance(data, dict):
            return None
        result = data.get("result") if isinstance(data.get("result"), dict) else data
        direct_order = result.get("finish_order") if isinstance(result, dict) else None
        if isinstance(direct_order, (list, tuple)) and len(direct_order) >= 3:
            normalized = []
            for value in direct_order:
                try:
                    lane = int(str(value).strip().replace("号艇", ""))
                except (TypeError, ValueError):
                    continue
                if lane in range(1, 7) and lane not in normalized:
                    normalized.append(lane)
            if len(normalized) >= 3:
                return normalized
        racers = result.get("racers") if isinstance(result, dict) else None
        rows = []
        if isinstance(racers, dict):
            for entry_key, racer in racers.items():
                if isinstance(racer, dict):
                    lane = racer.get("entry_number")
                    if lane in (None, ""):
                        lane = entry_key
                    rows.append((lane, racer.get("place_number", racer.get("rank"))))
        elif isinstance(racers, list):
            for racer in racers:
                if isinstance(racer, dict):
                    rows.append((racer.get("entry_number", racer.get("boat", racer.get("lane"))),
                                 racer.get("place_number", racer.get("rank"))))

        def as_int(value):
            if value is None or isinstance(value, bool):
                return None
            value = str(value).strip().replace("号艇", "")
            value = value.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
            try:
                return int(value)
            except (TypeError, ValueError):
                return None

        parsed, seen_lanes = [], set()
        for lane, rank in rows:
            lane, rank = as_int(lane), as_int(rank)
            if lane in range(1, 7) and rank in range(1, 7) and lane not in seen_lanes:
                parsed.append((rank, lane))
                seen_lanes.add(lane)
        if len(parsed) >= 3:
            return [lane for rank, lane in sorted(parsed, key=lambda item: (item[0], item[1]))]

        # Fallback: the trifecta payout combination is ordered 1st-2nd-3rd.
        payouts = result.get("payouts") if isinstance(result, dict) else None
        trifecta = payouts.get("trifecta") if isinstance(payouts, dict) else None
        if isinstance(trifecta, list):
            for payout in trifecta:
                if not isinstance(payout, dict):
                    continue
                combination = payout.get("combination")
                if not isinstance(combination, str):
                    continue
                parts = combination.replace("－", "-").replace("−", "-").split("-")
                order = [as_int(part) for part in parts]
                if len(order) == 3 and all(lane in range(1, 7) for lane in order) and len(set(order)) == 3:
                    return order
        return None

    def reconcile_saved_evaluations(self, race_date: str, limit: int = 300):
        """Evaluate already-stored results against predictions, normalizing venue codes."""
        if not self._db_available:
            return {"matched": 0, "evaluated": 0, "skipped": 0, "error": "database_unavailable"}
        if not re.fullmatch(r"\d{8}", str(race_date)):
            raise ValueError("日付はYYYYMMDD形式で指定してください。")
        max_rows = max(1, min(int(limit), 1000))
        try:
            with self._db_connect() as db:
                predictions = db.execute(
                    "SELECT venue_code, race_no FROM race_predictions WHERE race_date=? ORDER BY venue_code, race_no LIMIT ?",
                    (race_date, max_rows)
                ).fetchall()
                results = db.execute(
                    "SELECT venue_code, race_no, result_json FROM race_results WHERE race_date=? ORDER BY collected_at DESC",
                    (race_date,)
                ).fetchall()
                evaluated_keys = {
                    (str(row[0]), int(row[1]))
                    for row in db.execute(
                        "SELECT venue_code, race_no FROM race_evaluations WHERE race_date=?",
                        (race_date,)
                    ).fetchall()
                }
            result_by_key = {}
            for venue_code, race_no, raw_json in results:
                # Ignore malformed legacy/header rows without aborting the
                # reconciliation of every other valid race for this date.
                try:
                    race_number = int(race_no)
                except (TypeError, ValueError):
                    continue
                raw_venue = str(venue_code or "").strip()
                if not raw_venue:
                    continue
                venue_key = raw_venue.zfill(2) if raw_venue.isdigit() else raw_venue
                result_by_key.setdefault((venue_key, race_number), raw_json)
            matched = evaluated = skipped = 0
            for venue_code, race_no in predictions:
                raw_venue = str(venue_code).strip()
                venue_key = raw_venue.zfill(2) if raw_venue.isdigit() else raw_venue
                raw_result = result_by_key.get((venue_key, int(race_no)))
                if raw_result is None:
                    continue
                matched += 1
                try:
                    result_data = json.loads(raw_result)
                except (TypeError, ValueError):
                    skipped += 1
                    continue
                # Scenario predictions may have been saved after the primary
                # prediction evaluation. Always reconcile them even when the
                # race-level evaluation row already exists.
                self._evaluate_saved_scenarios(race_date, str(venue_code), int(race_no), result_data)
                if (str(venue_code), int(race_no)) in evaluated_keys:
                    skipped += 1
                    continue
                evaluator = getattr(self, "_evaluate_saved_prediction", None)
                if callable(evaluator) and evaluator(race_date, str(venue_code), int(race_no), result_data):
                    evaluated += 1
                else:
                    skipped += 1
            return {"matched": matched, "evaluated": evaluated, "skipped": skipped,
                    "date": race_date, "source": "saved_database_results"}
        except (sqlite3.Error, TypeError, ValueError) as exc:
            logger.exception("SAVED_RESULT_RECONCILIATION_FAILED date=%s", race_date)
            return {"matched": 0, "evaluated": 0, "skipped": 0,
                    "date": race_date, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}

    @staticmethod
    def _extract_trifecta_payout(result_data):
        """Extract the official 3連単 winning combination and payout per 100 yen."""
        if not isinstance(result_data, dict):
            return None
        payload = result_data.get("result") if isinstance(result_data.get("result"), dict) else result_data
        payouts = payload.get("payouts") if isinstance(payload, dict) else None
        if not isinstance(payouts, dict):
            return None
        trifecta = payouts.get("trifecta")
        if isinstance(trifecta, dict):
            trifecta = [trifecta]
        if not isinstance(trifecta, list):
            return None
        for item in trifecta:
            if not isinstance(item, dict):
                continue
            combination = str(item.get("combination") or item.get("ticket") or "").replace("－", "-").replace("−", "-").strip()
            parts = combination.split("-")
            if not re.fullmatch(r"[1-6]-[1-6]-[1-6]", combination) or len(set(parts)) != 3:
                continue
            amount = item.get("amount")
            if amount is None:
                amount = item.get("payout_per_100", item.get("payout"))
            try:
                payout_per_100 = int(str(amount).replace(",", "").replace("円", "").strip())
            except (TypeError, ValueError):
                continue
            if payout_per_100 <= 0:
                continue
            return {"combination": combination, "payout_per_100": payout_per_100}
        return None

    @_cache_verification_aggregate
    def _get_four_model_duel_extension(self, date_from=None, date_to=None):
        """Return four-model ranking and fixed-budget ticket comparisons only."""
        model_keys = ("new_ai_v2", "legacy_ai", "rideside", "krestiva_character")
        model_stats = {
            key: {"head_hits": 0, "head_hit_rate": None, "winner_in_top3": 0,
                  "winner_in_top3_rate": None, "exact_top3_order": 0,
                  "exact_top3_order_rate": None}
            for key in model_keys
        }
        ticket_stats = {
            key: {"hits": 0, "stake": 0, "payout": 0, "net": 0, "roi": None,
                  "hit_rate": None, "torigami": 0, "torigami_rate": None}
            for key in model_keys
        }
        result = {
            "date_from": date_from,
            "date_to": date_to,
            "four_model_comparison": {
                "evaluated_races": 0, "excluded_invalid_rows": 0,
                "exclusion_reasons": {"invalid_actual": 0, "invalid_ranking": 0},
                "source_rows": 0, "models": model_stats,
                "labels": {"new_ai_v2": "新AI v2", "legacy_ai": "従来AI",
                           "rideside": "RIDE SIDE", "krestiva_character": "KRESTIVA"},
                "note": "4モデル共通の自動保存予測のうち、公式結果の取込前に保存された照合済みレースのみを集計。手動再計算・結果取込後の保存は除外。"
            },
            "four_model_ticket_simulation": {
                "evaluated_races": 0, "excluded_missing_tickets_or_payout": 0,
                "budget_per_race": 5000, "ticket_count": 28,
                "ticket_count_by_model": {"new_ai_v2": 28, "legacy_ai": 28, "rideside": 28, "krestiva_character": 24},
                "models": ticket_stats,
                "allocation_rule": "各モデルの保存順位から頭40%・2着30%・3着30%で買い目スコアを算出。28点モデルは上位22点を各200円・残り6点を各100円、KRESTIVAの24点モデルは上位2点を各300円・残り22点を各200円。全モデル1レース5,000円。",
                "note": "4モデルの自動保存予測（公式結果の取込前に保存）と公式3連単払戻が揃った共通レースのみ。KRESTIVAは本来の24点買い目を維持します。"
            }
        }
        if not self._db_available:
            result["error"] = "database_unavailable"
            return result
        try:
            date_filter_sql = ""
            date_filter_params = []
            if date_from:
                date_filter_sql += " AND e.race_date >= ?"
                date_filter_params.append(str(date_from))
            if date_to:
                date_filter_sql += " AND e.race_date <= ?"
                date_filter_params.append(str(date_to))
            with self._db_connect() as db:
                rows = db.execute(f"""
                    SELECT e.race_date, e.venue_code, e.race_no, e.actual_order_json,
                           n.ranking_json, l.ranking_json, s.ranking_json, k.ranking_json,
                           n.tickets_json, l.tickets_json, s.tickets_json, k.tickets_json,
                           r.result_json
                    FROM race_evaluations e
                    JOIN race_results r
                      ON r.race_date=e.race_date AND r.venue_code=e.venue_code AND r.race_no=e.race_no
                    JOIN model_race_predictions n
                      ON n.race_date=e.race_date AND n.venue_code=e.venue_code AND n.race_no=e.race_no
                     AND n.model_key='new_ai_v2'
                    JOIN model_race_predictions l
                      ON l.race_date=e.race_date AND l.venue_code=e.venue_code AND l.race_no=e.race_no
                     AND l.model_key='legacy_ai'
                    JOIN model_race_predictions s
                      ON s.race_date=e.race_date AND s.venue_code=e.venue_code AND s.race_no=e.race_no
                     AND s.model_key='rideside'
                    JOIN model_race_predictions k
                      ON k.race_date=e.race_date AND k.venue_code=e.venue_code AND k.race_no=e.race_no
                     AND k.model_key='krestiva_character'
                    WHERE NOT (
                        REPLACE(CAST(e.race_date AS TEXT), '-', '') = '20261225'
                        AND (
                            (CAST(e.venue_code AS INTEGER) = 15 AND CAST(e.race_no AS INTEGER) = 9)
                            OR
                            (CAST(e.venue_code AS INTEGER) = 24 AND CAST(e.race_no AS INTEGER) = 5)
                        )
                    )
                      AND substr(n.source_label, 1, 5)='auto_'
                      AND substr(l.source_label, 1, 5)='auto_'
                      AND substr(s.source_label, 1, 5)='auto_'
                      AND substr(k.source_label, 1, 5)='auto_'
                      AND n.saved_at <= r.collected_at
                      AND l.saved_at <= r.collected_at
                      AND s.saved_at <= r.collected_at
                      AND k.saved_at <= r.collected_at
                    {date_filter_sql}
                    ORDER BY e.race_date,e.venue_code,e.race_no
                """, tuple(date_filter_params)).fetchall()
            comparison = result["four_model_comparison"]
            comparison["excluded_cancelled_races"] = 2
            simulation = result["four_model_ticket_simulation"]
            comparison["source_rows"] = len(rows)
            valid_rows = []
            excluded = 0
            for row in rows:
                try:
                    raw_actual = row[3]
                    actual_data = json.loads(raw_actual or "[]") if isinstance(raw_actual, (str, bytes, bytearray)) else (raw_actual or [])
                    actual = [int(v) for v in actual_data]
                    if len(actual) < 3 or len(set(actual[:3])) != 3:
                        excluded += 1
                        comparison["exclusion_reasons"]["invalid_actual"] += 1
                        continue
                    rankings = {}
                    for key, raw in zip(model_keys, row[4:8]):
                        parsed = json.loads(raw or "[]") if isinstance(raw, (str, bytes, bytearray)) else (raw or [])
                        if not isinstance(parsed, list) or len(parsed) != 6:
                            raise ValueError("ranking must contain six boats")
                        if key == "new_ai_v2" and not all(isinstance(item, dict) and item.get("new_ai_version") == "independent_v2" for item in parsed):
                            raise ValueError("new_ai_v2 version mismatch")
                        if key == "krestiva_character" and not all(isinstance(item, dict) and item.get("krestiva_character_version") == "character_v1" for item in parsed):
                            raise ValueError("krestiva_character version mismatch")
                        ordered = [int(item["boat"]) for item in sorted(parsed, key=lambda item: (-float(item.get("score", item.get("score_percent", 0))), int(item["boat"])))]
                        if len(set(ordered)) != 6:
                            raise ValueError("duplicate boat")
                        rankings[key] = ordered
                    valid_rows.append((row, actual[:3], rankings))
                    for key, ordered in rankings.items():
                        stats = model_stats[key]
                        stats["head_hits"] += int(ordered[0] == actual[0])
                        stats["winner_in_top3"] += int(actual[0] in ordered[:3])
                        stats["exact_top3_order"] += int(ordered[:3] == actual[:3])
                except (TypeError, ValueError, KeyError, json.JSONDecodeError):
                    excluded += 1
                    comparison["exclusion_reasons"]["invalid_ranking"] += 1
            n_valid = len(valid_rows)
            comparison["evaluated_races"] = n_valid
            comparison["excluded_invalid_rows"] = excluded
            for stats in model_stats.values():
                stats["head_hit_rate"] = round(stats["head_hits"] / n_valid * 100, 1) if n_valid else None
                stats["winner_in_top3_rate"] = round(stats["winner_in_top3"] / n_valid * 100, 1) if n_valid else None
                stats["exact_top3_order_rate"] = round(stats["exact_top3_order"] / n_valid * 100, 1) if n_valid else None

            # Diagnose new_ai_v2 head misses on the exact same four-model sample.
            miss_rows = [entry for entry in valid_rows
                         if entry[2]["new_ai_v2"][0] != entry[1][0]]
            top3_miss_rows = [entry for entry in valid_rows
                              if entry[1][0] not in entry[2]["new_ai_v2"][:3]]
            def frequency(values):
                counts = {}
                for value in values:
                    key = str(value)
                    counts[key] = counts.get(key, 0) + 1
                return [{"value": key, "count": count}
                        for key, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))]
            miss_rank = {}
            model_head_hits_on_misses = {key: 0 for key in model_keys}
            for row, actual, rankings in miss_rows:
                new_order = rankings["new_ai_v2"]
                winning_boat = actual[0]
                miss_rank[winning_boat] = miss_rank.get(winning_boat, 0) + 1
                for key in model_keys:
                    model_head_hits_on_misses[key] += int(rankings[key][0] == winning_boat)
            rank_distribution = {}
            for row, actual, rankings in miss_rows:
                winner = actual[0]
                rank = rankings["new_ai_v2"].index(winner) + 1
                rank_distribution[rank] = rank_distribution.get(rank, 0) + 1
            result["four_model_comparison"]["new_ai_v2_failure_analysis"] = {
                "sample_count": n_valid,
                "head_miss_races": len(miss_rows),
                "head_miss_rate": round(len(miss_rows) / n_valid * 100, 1) if n_valid else None,
                "winner_not_top3_races": len(top3_miss_rows),
                "winner_boat_distribution": frequency([entry[1][0] for entry in miss_rows]),
                "winner_ai_rank_distribution": frequency([
                    entry[2]["new_ai_v2"].index(entry[1][0]) + 1 for entry in miss_rows
                ]),
                "other_model_head_hits_on_new_ai_misses": model_head_hits_on_misses,
                "examples": [{
                    "race_date": str(row[0]), "venue_code": str(row[1]).zfill(2),
                    "race_no": int(row[2]), "winner": int(actual[0]),
                    "new_ai_v2_head": int(rankings["new_ai_v2"][0]),
                    "new_ai_v2_winner_rank": int(rankings["new_ai_v2"].index(actual[0]) + 1),
                    "legacy_head": int(rankings["legacy_ai"][0]),
                    "rideside_head": int(rankings["rideside"][0]),
                    "krestiva_head": int(rankings["krestiva_character"][0]),
                } for row, actual, rankings in miss_rows[:30]],
                "note": "4モデルすべての独立予想・確定結果が揃った同一レースだけで集計。新AI v2の失敗レースを他モデルが頭1位で当てた件数を比較します。"
            }
            # Split new_ai_v2 misses into rank 2-3 near-misses and rank 4-6 deep misses.
            near_misses = [entry for entry in miss_rows
                           if entry[2]["new_ai_v2"].index(entry[1][0]) + 1 in (2, 3)]
            deep_misses = [entry for entry in miss_rows
                           if entry[2]["new_ai_v2"].index(entry[1][0]) + 1 in (4, 5, 6)]
            def summarize_miss_group(group):
                hits = {key: 0 for key in model_keys}
                feature_totals = {}
                feature_counts = {}
                feature_wrong_favor = {}
                feature_ties = {}
                st_deltas = []
                st_winner_better = st_head_better = st_ties = st_missing = 0
                st_raw_deltas = []
                st_raw_winner_better = st_raw_head_better = st_raw_ties = st_raw_missing = 0
                st_raw_foul_pairs = 0
                for row, actual, rankings in group:
                    for key in model_keys:
                        hits[key] += int(rankings[key][0] == actual[0])
                    try:
                        saved_new_ranking = json.loads(row[4] or "[]") if isinstance(row[4], (str, bytes, bytearray)) else (row[4] or [])
                        by_boat = {int(item.get("boat")): item for item in saved_new_ranking if isinstance(item, dict)}
                        winner_item = by_boat.get(int(actual[0]), {})
                        head_item = by_boat.get(int(rankings["new_ai_v2"][0]), {})
                        winner_breakdown = winner_item.get("score_breakdown") or {}
                        head_breakdown = head_item.get("score_breakdown") or {}
                        winner_st = winner_breakdown.get("start_timing") or {}
                        head_st = head_breakdown.get("start_timing") or {}
                        if "raw" in winner_st and "raw" in head_st and winner_st.get("raw") is not None and head_st.get("raw") is not None:
                            if winner_st.get("foul") or head_st.get("foul"):
                                st_raw_foul_pairs += 1
                            else:
                                raw_delta = float(winner_st.get("raw")) - float(head_st.get("raw"))
                                st_raw_deltas.append(raw_delta)
                                if raw_delta < 0: st_raw_winner_better += 1
                                elif raw_delta > 0: st_raw_head_better += 1
                                else: st_raw_ties += 1
                        else:
                            st_raw_missing += 1
                        if winner_st.get("available") and head_st.get("available"):
                            delta_st = float(winner_st.get("percentile")) - float(head_st.get("percentile"))
                            st_deltas.append(delta_st)
                            if delta_st > 0: st_winner_better += 1
                            elif delta_st < 0: st_head_better += 1
                            else: st_ties += 1
                        else:
                            st_missing += 1
                        for feature_name in set(winner_breakdown) & set(head_breakdown):
                            winner_part, head_part = winner_breakdown[feature_name], head_breakdown[feature_name]
                            if not isinstance(winner_part, dict) or not isinstance(head_part, dict):
                                continue
                            if not winner_part.get("available") or not head_part.get("available"):
                                continue
                            winner_pct = float(winner_part.get("percentile"))
                            head_pct = float(head_part.get("percentile"))
                            weight = float(winner_part.get("weight", head_part.get("weight", 0)))
                            delta = (winner_pct - head_pct) * weight
                            feature_totals[feature_name] = feature_totals.get(feature_name, 0.0) + delta
                            feature_counts[feature_name] = feature_counts.get(feature_name, 0) + 1
                            feature_wrong_favor[feature_name] = feature_wrong_favor.get(feature_name, 0) + int(delta < 0)
                            feature_ties[feature_name] = feature_ties.get(feature_name, 0) + int(delta == 0)
                    except (TypeError, ValueError, KeyError, json.JSONDecodeError):
                        pass
                feature_labels = {
                    "racer_win_rate": "選手勝率", "local_win_rate": "当地勝率",
                    "motor_win_rate": "モーター勝率", "boat_win_rate": "ボート勝率",
                    "national_top2_rate": "全国2連対率", "national_top3_rate": "全国3連対率",
                    "local_top2_rate": "当地2連対率", "local_top3_rate": "当地3連対率",
                    "motor_top3_rate": "モーター3連対率", "boat_top3_rate": "ボート3連対率",
                    "course_win_rate": "コース勝率", "exhibition_time": "展示タイム",
                    "start_timing": "ST", "entry_course_top3_rate": "進入コース3連対率",
                    "entry_course_average_st": "進入コース平均ST",
                    "entry_course_start_order": "進入コースST順位", "boaters_support": "BOATERS展開情報"
                }
                feature_comparison = [{
                    "key": name, "label": feature_labels.get(name, name),
                    "sample_count": feature_counts[name],
                    "avg_weighted_delta": round(feature_totals[name] / feature_counts[name], 5),
                    "winner_feature_advantage_count": feature_counts[name] - feature_wrong_favor.get(name, 0) - feature_ties.get(name, 0),
                    "wrong_head_feature_advantage_count": feature_wrong_favor.get(name, 0),
                    "feature_tie_count": feature_ties.get(name, 0),
                    "note": "実際の1着艇の寄与点－新AI v2の頭1位艇の寄与点"
                } for name in sorted(feature_counts, key=lambda key: feature_totals[key] / feature_counts[key])]
                return {
                    "count": len(group),
                    "feature_comparison": feature_comparison,
                    "st_comparison": {
                        "available_pairs": len(st_deltas), "missing_pairs": st_missing,
                        "winner_better": st_winner_better, "head_better": st_head_better, "ties": st_ties,
                        "average_percentile_delta_winner_minus_head": round(sum(st_deltas) / len(st_deltas), 5) if st_deltas else None,
                        "raw_available_pairs": len(st_raw_deltas),
                        "raw_missing_pairs": st_raw_missing,
                        "raw_foul_pairs": st_raw_foul_pairs,
                        "raw_winner_better": st_raw_winner_better,
                        "raw_head_better": st_raw_head_better,
                        "raw_ties": st_raw_ties,
                        "average_raw_delta_winner_minus_head": round(sum(st_raw_deltas) / len(st_raw_deltas), 5) if st_raw_deltas else None,
                        "note": "パーセンタイルは保存済み全予想を比較。生STは新たにraw値を保存した予想だけを比較し、Fフラグのある組は通常ST比較から除外します。ST入力元が展示STか本番STかは別途データソース確認が必要です。"
                    },
                    "rate_of_head_misses": round(len(group) / len(miss_rows) * 100, 1) if miss_rows else None,
                    "winner_boat_distribution": frequency([entry[1][0] for entry in group]),
                    "new_ai_v2_rank_distribution": frequency([
                        entry[2]["new_ai_v2"].index(entry[1][0]) + 1 for entry in group
                    ]),
                    "other_model_head_hits": hits,
                    "examples": [{
                        "race_date": str(row[0]), "venue_code": str(row[1]).zfill(2),
                        "race_no": int(row[2]), "winner": int(actual[0]),
                        "new_ai_v2_head": int(rankings["new_ai_v2"][0]),
                        "new_ai_v2_winner_rank": int(rankings["new_ai_v2"].index(actual[0]) + 1),
                        "legacy_head": int(rankings["legacy_ai"][0]),
                        "rideside_head": int(rankings["rideside"][0]),
                        "krestiva_head": int(rankings["krestiva_character"][0]),
                    } for row, actual, rankings in group[:40]]
                }
            result["four_model_comparison"]["new_ai_v2_failure_analysis"]["near_miss_rank_2_3"] = summarize_miss_group(near_misses)
            result["four_model_comparison"]["new_ai_v2_failure_analysis"]["all_head_misses"] = summarize_miss_group(miss_rows)
            result["four_model_comparison"]["new_ai_v2_failure_analysis"]["deep_miss_rank_4_6"] = summarize_miss_group(deep_misses)
            result["four_model_comparison"]["new_ai_v2_failure_analysis"]["rank_2_3_vs_4_6_note"] = (
                "2-3位は上位候補内の順位入れ替え対象、4-6位は候補順位そのものの見直し対象として分けています。"
                "これは順位分布の診断であり、展示・ST等の個別要因を証明するものではありません。"
            )
            ticket_count = 0
            ticket_excluded = 0
            for row, actual, rankings in valid_rows:
                try:
                    payout_info = self._extract_trifecta_payout(json.loads(row[12] or "{}"))
                    if not payout_info:
                        ticket_excluded += 1
                        continue
                    tickets_by_model = {}
                    for key, raw in zip(model_keys, row[8:12]):
                        parsed = json.loads(raw or "[]") if isinstance(raw, (str, bytes, bytearray)) else (raw or [])
                        if not isinstance(parsed, list):
                            raise ValueError("invalid tickets")
                        clean = []
                        for item in parsed:
                            ticket = str(item.get("ticket") if isinstance(item, dict) else item).replace("－", "-").replace("−", "-").strip()
                            parts = ticket.split("-")
                            if re.fullmatch(r"[1-6]-[1-6]-[1-6]", ticket) and len(set(parts)) == 3 and ticket not in clean:
                                clean.append(ticket)
                        expected_count = 24 if key == "krestiva_character" else 28
                        if len(clean) != expected_count:
                            raise ValueError(f"ticket count is not {expected_count}")
                        tickets_by_model[key] = clean
                    if len(tickets_by_model) != 4:
                        raise ValueError("missing model tickets")
                    winning = payout_info["combination"]
                    payout100 = int(payout_info["payout_per_100"])
                    for key, tickets in tickets_by_model.items():
                        rank_by_boat = {boat: index + 1 for index, boat in enumerate(rankings[key])}
                        tickets.sort(key=lambda ticket: (
                            0.40 * rank_by_boat[int(ticket.split("-")[0])]
                            + 0.30 * rank_by_boat[int(ticket.split("-")[1])]
                            + 0.30 * rank_by_boat[int(ticket.split("-")[2])], ticket))
                        if len(tickets) == 28:
                            stakes = {ticket: (200 if index < 22 else 100) for index, ticket in enumerate(tickets)}
                        elif len(tickets) == 24 and key == "krestiva_character":
                            stakes = {ticket: (300 if index < 2 else 200) for index, ticket in enumerate(tickets)}
                        else:
                            raise ValueError("unsupported model ticket count")
                        stats = ticket_stats[key]
                        stats["stake"] += 5000
                        if winning in stakes:
                            stats["hits"] += 1
                            returned = payout100 * (stakes[winning] // 100)
                            stats["payout"] += returned
                            if returned < 5000:
                                stats["torigami"] += 1
                    ticket_count += 1
                except (TypeError, ValueError, KeyError, json.JSONDecodeError):
                    ticket_excluded += 1
            simulation["evaluated_races"] = ticket_count
            simulation["excluded_missing_tickets_or_payout"] = ticket_excluded
            for stats in ticket_stats.values():
                stats["net"] = stats["payout"] - stats["stake"]
                stats["roi"] = round(stats["payout"] / stats["stake"] * 100, 1) if stats["stake"] else None
                stats["hit_rate"] = round(stats["hits"] / ticket_count * 100, 1) if ticket_count else None
                stats["torigami_rate"] = round(stats["torigami"] / ticket_count * 100, 1) if ticket_count else None
            return result
        except Exception as exc:
            logger.exception("FOUR_MODEL_DUEL_EXTENSION_FAILED")
            result["error"] = f"{type(exc).__name__}: {str(exc)[:240]}"
            return result

    @_cache_verification_aggregate
    def get_ai_duel_performance(self):
        """Compare saved AI rankings and matched ticket simulations using captured T-5/T-10 odds."""
        result = {
            "enabled": bool(self._db_available), "evaluated_races": 0,
            "current": {"head_hits": 0, "head_hit_rate": None, "winner_in_top3": 0,
                        "winner_in_top3_rate": None, "exact_top3_order": 0, "exact_top3_order_rate": None},
            "course_model": {"head_hits": 0, "head_hit_rate": None, "winner_in_top3": 0,
                             "winner_in_top3_rate": None, "exact_top3_order": 0, "exact_top3_order_rate": None},
            "sample_windows": [],
            "ticket_simulation": {
                "enabled": True, "budget_per_race": 5000, "ticket_count": 28,
                "allocation_rule": "各モデルの買い目28点に最低100円ずつ配分し、残額を各買い目の逆オッズ比で100円単位配分。T-5分優先、なければT-10分。",
                "evaluated_races": 0, "excluded_missing_tickets_or_payout": 0,
                "current": {"hits": 0, "hit_rate": None, "stake": 0, "payout": 0, "net": 0, "roi": None, "torigami": 0, "torigami_rate": None},
                "course_model": {"hits": 0, "hit_rate": None, "stake": 0, "payout": 0, "net": 0, "roi": None, "torigami": 0, "torigami_rate": None},
                "focused_model": {"hits": 0, "hit_rate": None, "stake": 0, "payout": 0, "net": 0, "roi": None, "torigami": 0, "torigami_rate": None},
            },
            "odds_simulation": {
                "enabled": True, "budget_per_race": 5000, "ticket_count": 28,
                "allocation_rule": "28点に各100円を確保し、残額を逆オッズ比で100円単位配分。締切5分前を優先し、なければ10分前。",
                "preferred_phase": "締切5分前", "fallback_phase": "締切10分前",
                "evaluated_races": 0, "used_t5": 0, "used_t10": 0, "excluded_missing_odds": 0,
                "diagnostics": {"history_rows": 0, "history_races": 0, "explicit_t5": 0, "explicit_t10": 0, "inferred_t5": 0, "inferred_t10": 0, "unclassified": 0, "outside_window": 0, "outside_window_before_deadline": 0, "post_deadline_snapshots": 0, "timing_unknown": 0, "history_races_without_evaluated_prediction": 0, "schedule_lookup_pending": 0, "schedule_lookup_failed": 0, "schedule_deadline_missing": 0, "schedule_race_missing": 0, "legacy_missing_metadata": 0, "invalid_odds_payload": 0, "valid_snapshots": 0, "races_without_snapshot": 0, "insufficient_ticket_odds": 0, "missing_ticket_sets": 0},
                "current": {"hits": 0, "hit_rate": None, "stake": 0, "payout": 0, "net": 0, "roi": None, "torigami": 0, "torigami_rate": None},
                "course_model": {"hits": 0, "hit_rate": None, "stake": 0, "payout": 0, "net": 0, "roi": None, "torigami": 0, "torigami_rate": None},
                "focused_model": {"hits": 0, "hit_rate": None, "stake": 0, "payout": 0, "net": 0, "roi": None, "torigami": 0, "torigami_rate": None},
            },
            "excluded_missing_model_data": 0,
            "note": "順位比較は照合済みレース。旧シミュレーションは公式払戻、オッズシミュレーションは保存済み締切前オッズを使う理論値です。実購入結果ではありません。",
        }
        if not self._db_available:
            return result
        try:
            with self._db_connect() as db:
                rows = db.execute("""
                    SELECT p.race_date, p.venue_code, p.race_no,
                           p.ranking_json, p.predicted_tickets_json, e.actual_order_json, r.result_json
                    FROM race_predictions p
                    JOIN race_evaluations e
                      ON e.race_date=p.race_date AND e.venue_code=p.venue_code AND e.race_no=p.race_no
                    LEFT JOIN race_results r
                      ON r.race_date=p.race_date AND r.venue_code=p.venue_code AND r.race_no=p.race_no
                    ORDER BY p.race_date,p.venue_code,p.race_no
                """).fetchall()
                odds_rows = db.execute("""
                    SELECT race_date, venue_code, race_no, captured_at, payload_json
                    FROM race_odds_snapshot_history
                    WHERE payload_json IS NOT NULL
                    ORDER BY race_date,venue_code,race_no,captured_at DESC,id DESC
                """).fetchall()
            odds_by_race = {}
            diag = result["odds_simulation"]["diagnostics"]
            diag["history_rows"] = len(odds_rows)
            diag["history_races"] = len({(str(row[0]), str(row[1]).strip().zfill(2), int(row[2])) for row in odds_rows})
            for race_date, venue_code, race_no, captured_at, payload_json in odds_rows:
                key = (str(race_date), str(venue_code).strip().zfill(2), int(race_no))
                try:
                    payload = json.loads(payload_json or "{}")
                    raw_target = payload.get("capture_target_minutes")
                    target = 0
                    if raw_target is not None:
                        try:
                            target = int(float(raw_target))
                        except (TypeError, ValueError):
                            target_match = re.search(r"(?<!\d)(5|10)(?!\d)(?:分|minutes?)?", str(raw_target), re.IGNORECASE)
                            target = int(target_match.group(1)) if target_match else 0
                    explicit_target = target in (5, 10)
                    # Backward-compatible classification: older snapshots may
                    # have the capture timestamp and scheduled deadline without
                    # an explicit target label.
                    seconds_left = None
                    if target not in (5, 10):
                        seconds_left = payload.get("seconds_before_deadline")
                        try:
                            seconds_left = int(float(seconds_left)) if seconds_left is not None else None
                        except (TypeError, ValueError):
                            seconds_left = None
                        if seconds_left is None and payload.get("scheduled_deadline"):
                            try:
                                deadline_dt = datetime.fromisoformat(
                                    str(payload["scheduled_deadline"]).replace("Z", "+00:00")
                                )
                                captured_dt = datetime.fromisoformat(str(captured_at).replace("Z", "+00:00"))
                                if deadline_dt.tzinfo is None:
                                    deadline_dt = deadline_dt.replace(tzinfo=ZoneInfo("Asia/Tokyo"))
                                if captured_dt.tzinfo is None:
                                    captured_dt = captured_dt.replace(tzinfo=ZoneInfo("Asia/Tokyo"))
                                seconds_left = int((deadline_dt - captured_dt).total_seconds())
                            except (TypeError, ValueError):
                                seconds_left = None
                        if seconds_left is not None:
                            if 8 * 60 <= seconds_left <= 12 * 60:
                                target = 10
                            elif 3 * 60 <= seconds_left <= 7 * 60:
                                target = 5
                    if target == 5:
                        diag["explicit_t5" if explicit_target else "inferred_t5"] += 1
                    elif target == 10:
                        diag["explicit_t10" if explicit_target else "inferred_t10"] += 1
                    else:
                        diag["unclassified"] += 1
                        if seconds_left is not None:
                            diag["outside_window"] += 1
                            if seconds_left > 0:
                                diag["outside_window_before_deadline"] += 1
                            else:
                                diag["post_deadline_snapshots"] += 1
                        else:
                            diag["timing_unknown"] += 1
                        reason = str(payload.get("capture_classification_reason") or "")
                        if reason == "schedule_lookup_pending":
                            diag["schedule_lookup_pending"] += 1
                        elif reason == "schedule_lookup_failed":
                            diag["schedule_lookup_failed"] += 1
                        elif reason == "deadline_missing_from_schedule":
                            diag["schedule_deadline_missing"] += 1
                        elif reason == "race_missing_from_schedule":
                            diag["schedule_race_missing"] += 1
                        elif not reason:
                            diag["legacy_missing_metadata"] += 1
                    odds = payload.get("odds") or payload.get("live_odds") or {}
                    if target not in (5, 10):
                        continue
                    if not isinstance(odds, dict):
                        diag["invalid_odds_payload"] += 1
                        continue
                    clean = {}
                    for ticket, value in odds.items():
                        # Some collectors store each trifecta quote as a small
                        # object ({"odds": 12.3}) rather than a bare number.
                        # Normalize both forms before validating the snapshot.
                        raw_odd = value
                        if isinstance(raw_odd, dict):
                            raw_odd = raw_odd.get("odds")
                            if raw_odd in (None, ""):
                                raw_odd = value.get("value")
                        if isinstance(raw_odd, str):
                            raw_odd = raw_odd.strip().replace(",", "").replace("倍", "")
                        try:
                            odd = float(raw_odd)
                        except (TypeError, ValueError):
                            continue
                        if re.fullmatch(r"[1-6]-[1-6]-[1-6]", str(ticket)) and 1 <= odd < float("inf"):
                            clean[str(ticket)] = odd
                    if len(clean) < 28:
                        diag["invalid_odds_payload"] += 1
                        continue
                    diag["valid_snapshots"] += 1
                    entry = {"target": target, "captured_at": str(captured_at), "odds": clean}
                    previous = odds_by_race.get(key)
                    if previous is None or (target == 5 and previous["target"] != 5):
                        odds_by_race[key] = entry
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
            evaluated_race_keys = {
                (str(row[0]), str(row[1]).strip().zfill(2), int(row[2]))
                for row in rows
            }
            diag["history_races_without_evaluated_prediction"] = sum(
                1 for key in odds_by_race if key not in evaluated_race_keys
            )

            def select_balanced_six(course_order):
                """Select three RIDE SIDE tickets for each of the top two heads."""
                per_head = []
                for head in course_order[:2]:
                    head_tickets = candidate_tickets([head])
                    head_tickets.sort(
                        key=lambda ticket: tuple(course_order.index(int(part)) for part in ticket.split("-"))
                    )
                    per_head.append(head_tickets[:3])
                if any(len(items) != 3 for items in per_head):
                    return []
                return [per_head[0][0], per_head[1][0],
                        per_head[0][1], per_head[1][1],
                        per_head[0][2], per_head[1][2]]

            valid, official_sim_rows, odds_sim_rows = [], [], []
            for race_date, venue_code, race_no, ranking_json, tickets_json, actual_json, result_json in rows:
                try:
                    ranking = json.loads(ranking_json or "[]")
                    actual = [int(x) for x in json.loads(actual_json or "[]")]
                    if not isinstance(ranking, list) or len(ranking) != 6 or len(actual) < 3:
                        result["excluded_missing_model_data"] += 1
                        continue
                    current_order = [int(x["boat"]) for x in sorted(ranking, key=lambda x: (-float(x.get("score", 0)), int(x["boat"])))]
                    course_order = [int(x["boat"]) for x in sorted(ranking, key=lambda x: (int(x["experimental_rank"]), int(x["boat"])))]
                    if len(set(current_order)) != 6 or len(set(course_order)) != 6 or len(set(actual[:3])) != 3:
                        result["excluded_missing_model_data"] += 1
                        continue
                except (TypeError, ValueError, KeyError, json.JSONDecodeError):
                    result["excluded_missing_model_data"] += 1
                    continue
                valid.append((current_order, course_order, actual[:3]))
                try:
                    current_tickets = sorted(set(str(x) for x in json.loads(tickets_json or "[]")))
                    course_tickets = candidate_tickets(course_order[:2])
                    payout_info = self._extract_trifecta_payout(json.loads(result_json or "{}")) if result_json else None
                    focused_tickets = select_balanced_six(course_order)
                    if len(current_tickets) == 28 and len(course_tickets) == 28 and len(focused_tickets) == 6 and payout_info:
                        official_sim_rows.append((current_tickets, course_tickets, focused_tickets, payout_info["combination"], int(payout_info["payout_per_100"])))
                except (TypeError, ValueError, KeyError, json.JSONDecodeError):
                    pass
                odds_key = (str(race_date), str(venue_code).strip().zfill(2), int(race_no))
                snapshot = odds_by_race.get(odds_key)
                if snapshot:
                    try:
                        current_tickets = sorted(set(str(x) for x in json.loads(tickets_json or "[]")))
                        course_tickets = candidate_tickets(course_order[:2])
                        if len(current_tickets) != 28 or len(course_tickets) != 28:
                            diag["missing_ticket_sets"] += 1
                            result["odds_simulation"]["excluded_missing_odds"] += 1
                        elif not all(t in snapshot["odds"] for t in set(current_tickets) | set(course_tickets)):
                            diag["insufficient_ticket_odds"] += 1
                            result["odds_simulation"]["excluded_missing_odds"] += 1
                        else:
                            # Use the same balanced 3+3 head split as the official-payout
                            # simulation so both focused-model reports evaluate identical tickets.
                            focused_tickets = select_balanced_six(course_order)
                            if len(focused_tickets) != 6:
                                diag["missing_ticket_sets"] += 1
                                result["odds_simulation"]["excluded_missing_odds"] += 1
                            elif not all(t in snapshot["odds"] for t in focused_tickets):
                                diag["insufficient_ticket_odds"] += 1
                                result["odds_simulation"]["excluded_missing_odds"] += 1
                            else:
                                odds_sim_rows.append((current_tickets, course_tickets, focused_tickets, "-".join(map(str, actual[:3])), snapshot["odds"], snapshot["target"]))
                    except (TypeError, ValueError, KeyError, json.JSONDecodeError):
                        result["odds_simulation"]["excluded_missing_odds"] += 1
                else:
                    diag["races_without_snapshot"] += 1
                    result["odds_simulation"]["excluded_missing_odds"] += 1

            def summarize(sample):
                n = len(sample)
                values = {}
                for key, order_index in (("current", 0), ("course_model", 1)):
                    head = top3 = exact = 0
                    for item in sample:
                        order, actual = item[order_index], item[2]
                        head += int(order[0] == actual[0])
                        top3 += int(actual[0] in order[:3])
                        exact += int(order[:3] == actual[:3])
                    values[key] = {"head_hits": head, "head_hit_rate": round(head/n*100,1) if n else None,
                        "winner_in_top3": top3, "winner_in_top3_rate": round(top3/n*100,1) if n else None,
                        "exact_top3_order": exact, "exact_top3_order_rate": round(exact/n*100,1) if n else None}
                values["races"] = n
                values["head_rate_gap_pp"] = round((values["course_model"]["head_hit_rate"] or 0)-(values["current"]["head_hit_rate"] or 0),1) if n else None
                values["top3_rate_gap_pp"] = round((values["course_model"]["winner_in_top3_rate"] or 0)-(values["current"]["winner_in_top3_rate"] or 0),1) if n else None
                return values

            overall = summarize(valid)
            result["evaluated_races"] = len(valid)
            result["current"], result["course_model"] = overall["current"], overall["course_model"]
            for size in (30, 100, 300):
                sample = valid[-size:]
                result["sample_windows"].append({"label": f"直近{size}レース", "requested_races": size, **summarize(sample), "enough_samples": len(sample)==size})
            result["sample_windows"].append({"label": "全期間", "requested_races": len(valid), **overall, "enough_samples": len(valid)>=30})

            def allocate(tickets, odds):
                # Keep at least 100 yen per ticket; distribute the remaining budget
                # in inverse proportion to observed odds, rounded to 100-yen units.
                weights = [1.0 / float(odds[t]) for t in tickets]
                total_weight = sum(weights)
                extra_units = 50 - len(tickets)
                raw = [extra_units * w / total_weight for w in weights]
                units = [1 + int(value) for value in raw]
                remainder = 50 - sum(units)
                fractions = sorted(range(len(tickets)), key=lambda i: (raw[i] - int(raw[i]), -i), reverse=True)
                for i in fractions[:remainder]:
                    units[i] += 1
                return {ticket: units[i] * 100 for i, ticket in enumerate(tickets)}

            def simulate(rows, target):
                sim = result[target]
                sim["evaluated_races"] = len(rows)
                for model_key, index in (("current", 0), ("course_model", 1), ("focused_model", 2)):
                    stats = sim[model_key]
                    for current_tickets, course_tickets, focused_tickets, winning_ticket, odds, phase in rows:
                        tickets = (current_tickets, course_tickets, focused_tickets)[index]
                        stakes = allocate(tickets, odds)
                        total_stake = sum(stakes.values())
                        stats["stake"] += total_stake
                        if winning_ticket in stakes:
                            stats["hits"] += 1
                            returned = int(round(stakes[winning_ticket] * odds[winning_ticket] / 10) * 10)
                            stats["payout"] += returned
                            if returned < total_stake:
                                stats["torigami"] += 1
                    n = sim["evaluated_races"]
                    stats["net"] = stats["payout"] - stats["stake"]
                    stats["hit_rate"] = round(stats["hits"]/n*100,1) if n else None
                    stats["roi"] = round(stats["payout"]/stats["stake"]*100,1) if stats["stake"] else None
                    stats["torigami_rate"] = round(stats["torigami"]/n*100,1) if n else None
                if target == "odds_simulation":
                    sim["used_t5"] = sum(1 for row in rows if row[5] == 5)
                    sim["used_t10"] = sum(1 for row in rows if row[5] == 10)

            official = result["ticket_simulation"]
            official["evaluated_races"] = len(official_sim_rows)
            for model_key, index in (("current",0),("course_model",1),("focused_model",2)):
                stats = official[model_key]
                for ct, mt, ft, winning, payout100 in official_sim_rows:
                    tickets = (ct, mt, ft)[index]
                    units = 50 // len(tickets)
                    extra = 50 % len(tickets)
                    ordered = sorted(tickets)
                    stake_units = units + (1 if ordered.index(winning) < extra else 0) if winning in tickets else 0
                    stats["stake"] += 5000
                    if winning in tickets:
                        stats["hits"] += 1
                        returned = payout100 * stake_units
                        stats["payout"] += returned
                        if returned < 5000:
                            stats["torigami"] += 1
                n = official["evaluated_races"]
                stats["net"] = stats["payout"]-stats["stake"]
                stats["hit_rate"] = round(stats["hits"]/n*100,1) if n else None
                stats["roi"] = round(stats["payout"]/stats["stake"]*100,1) if stats["stake"] else None
                stats["torigami_rate"] = round(stats["torigami"]/n*100,1) if n else None
            simulate(odds_sim_rows, "odds_simulation")

            # This is the active (last-defined) method. Compare all three
            # independently persisted model rankings on the exact same races.
            with self._db_connect() as comparison_db:
                model_rows = comparison_db.execute("""
                    SELECT e.actual_order_json,
                           n.ranking_json AS new_ranking,
                           l.ranking_json AS legacy_ranking,
                           s.ranking_json AS rideside_ranking
                    FROM race_evaluations e
                    JOIN model_race_predictions n
                      ON n.race_date=e.race_date AND n.venue_code=e.venue_code AND n.race_no=e.race_no
                     AND n.model_key='new_ai'
                    JOIN model_race_predictions l
                      ON l.race_date=e.race_date AND l.venue_code=e.venue_code AND l.race_no=e.race_no
                     AND l.model_key='legacy_ai'
                    JOIN model_race_predictions s
                      ON s.race_date=e.race_date AND s.venue_code=e.venue_code AND s.race_no=e.race_no
                     AND s.model_key='rideside'
                    ORDER BY e.race_date,e.venue_code,e.race_no
                """).fetchall()
            model_stats = {
                key: {"head_hits": 0, "head_hit_rate": None, "winner_in_top3": 0,
                      "winner_in_top3_rate": None, "exact_top3_order": 0,
                      "exact_top3_order_rate": None}
                for key in ("new_ai", "legacy_ai", "rideside")
            }
            common_count = 0
            excluded = 0
            for row in model_rows:
                try:
                    actual_raw = row["actual_order_json"]
                    actual_data = json.loads(actual_raw or "[]") if isinstance(actual_raw, (str, bytes, bytearray)) else (actual_raw or [])
                    actual = [int(value) for value in actual_data]
                    if len(actual) < 3 or len(set(actual[:3])) != 3:
                        excluded += 1
                        continue
                    orders = {}
                    for key, column in (("new_ai", "new_ranking"), ("legacy_ai", "legacy_ranking"), ("rideside", "rideside_ranking")):
                        raw = row[column]
                        parsed = json.loads(raw or "[]") if isinstance(raw, (str, bytes, bytearray)) else (raw or [])
                        if not isinstance(parsed, list) or len(parsed) != 6:
                            raise ValueError("invalid ranking")
                        ordered = [int(item["boat"]) for item in sorted(
                            parsed, key=lambda item: (-float(item.get("score", item.get("score_percent", 0))), int(item["boat"]))
                        )]
                        if len(set(ordered)) != 6:
                            raise ValueError("invalid boat order")
                        orders[key] = ordered
                    common_count += 1
                    for key, ordered in orders.items():
                        stats = model_stats[key]
                        stats["head_hits"] += int(ordered[0] == actual[0])
                        stats["winner_in_top3"] += int(actual[0] in ordered[:3])
                        stats["exact_top3_order"] += int(ordered[:3] == actual[:3])
                except (TypeError, ValueError, KeyError, json.JSONDecodeError):
                    excluded += 1
            for stats in model_stats.values():
                stats["head_hit_rate"] = round(stats["head_hits"] / common_count * 100, 1) if common_count else None
                stats["winner_in_top3_rate"] = round(stats["winner_in_top3"] / common_count * 100, 1) if common_count else None
                stats["exact_top3_order_rate"] = round(stats["exact_top3_order"] / common_count * 100, 1) if common_count else None
            result["three_model_comparison"] = {
                "evaluated_races": common_count,
                "excluded_invalid_rows": excluded,
                "source_rows": len(model_rows),
                "models": model_stats,
                "labels": {"new_ai": "新AI", "legacy_ai": "従来AI", "rideside": "RIDE SIDE"},
                "note": "3モデルすべての独立保存順位と確定結果が揃った共通レースのみを集計。"
            }
            # The earlier four-model implementation was shadowed by this
            # later method definition. Merge its four-model payload explicitly.
            try:
                four_model_data = self._get_four_model_duel_extension()
                four_model_error = four_model_data.get("error")
                result["four_model_comparison"] = four_model_data.get("four_model_comparison") or {
                    "evaluated_races": 0, "excluded_invalid_rows": 0,
                    "models": {}, "note": "4モデル集計を取得できませんでした。"
                }
                result["four_model_ticket_simulation"] = four_model_data.get("four_model_ticket_simulation") or {
                    "evaluated_races": 0, "excluded_missing_tickets_or_payout": 0,
                    "budget_per_race": 5000, "ticket_count": 28, "models": {},
                    "note": "4モデル買い目集計を取得できませんでした。"
                }
                if four_model_error:
                    result["four_model_extension_error"] = str(four_model_error)[:300]
                    result["four_model_comparison"]["note"] = "集計エラー: " + str(four_model_error)[:200]
                    logger.error("FOUR_MODEL_DUEL_EXTENSION_ERROR error=%s", str(four_model_error)[:500])
            except Exception as four_model_exc:
                logger.exception("FOUR_MODEL_DUEL_EXTENSION_FAILED")
                result["four_model_extension_error"] = type(four_model_exc).__name__
                result["four_model_comparison"] = {
                    "evaluated_races": 0, "excluded_invalid_rows": 0, "models": {},
                    "note": "集計エラー: " + type(four_model_exc).__name__
                }
                result["four_model_ticket_simulation"] = {
                    "evaluated_races": 0, "excluded_missing_tickets_or_payout": 0,
                    "budget_per_race": 5000, "ticket_count": 28, "models": {},
                    "note": "集計エラー: " + type(four_model_exc).__name__
                }
            return result
        except (sqlite3.Error, TypeError, ValueError) as exc:
            return {**result, "enabled": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}

    def get_prediction_audit(self, limit: int = 288, race_date: str | None = None):
        """Return a complete, display-ready daily audit from saved predictions and official results."""
        empty = {
            "available": False, "reason": "database_unavailable", "items": [],
            "predictions_saved": 0, "saved_races": 0, "evaluated_races": 0,
            "head_hits": 0, "head_hit_rate": None, "head_candidate_hits": 0,
            "head_candidate_hit_rate": None, "rideside_hits": 0, "rideside_hit_rate": None,
            "stake_tier_stats": [], "venue_stats": [], "head_stats": [],
        }
        if not self._db_available:
            return empty
        try:
            params = []
            where = ""
            date_params = ()
            if race_date:
                compact = str(race_date)
                if not re.fullmatch(r"\d{8}", compact):
                    return {**empty, "reason": "invalid_date"}
                dashed = f"{compact[:4]}-{compact[4:6]}-{compact[6:8]}"
                where = "WHERE CAST(p.race_date AS TEXT) IN (?, ?)"
                params.extend([compact, dashed])
                date_params = (compact, dashed)
            params.append(max(1, min(int(limit), 1000)))
            with self._db_connect() as db:
                rows = db.execute(
                    """SELECT p.race_date, p.venue_code, p.race_no,
                              p.heads_json, p.ranking_json, p.predicted_tickets_json,
                              p.feature_evidence_json,
                              e.actual_order_json, e.head_hit, e.head_candidate_hit, e.rideside_hit,
                              r.result_json, r.source,
                              CASE WHEN e.race_no IS NOT NULL THEN 1 ELSE 0 END AS is_evaluated,
                              CASE WHEN r.race_no IS NOT NULL THEN 1 ELSE 0 END AS has_result
                       FROM race_predictions p
                       LEFT JOIN race_evaluations e
                         ON CAST(e.race_date AS TEXT)=CAST(p.race_date AS TEXT)
                        AND CAST(e.venue_code AS INTEGER)=CAST(p.venue_code AS INTEGER)
                        AND CAST(e.race_no AS INTEGER)=CAST(p.race_no AS INTEGER)
                       LEFT JOIN race_results r
                         ON CAST(r.race_date AS TEXT)=CAST(p.race_date AS TEXT)
                        AND CAST(r.venue_code AS INTEGER)=CAST(p.venue_code AS INTEGER)
                        AND CAST(r.race_no AS INTEGER)=CAST(p.race_no AS INTEGER)
                       """ + where + """
                       ORDER BY p.race_date DESC, p.venue_code, p.race_no
                       LIMIT ?""",
                    tuple(params),
                ).fetchall()
                if race_date:
                    saved_races = db.execute(
                        "SELECT COUNT(*) FROM race_results WHERE CAST(race_date AS TEXT) IN (?, ?)",
                        date_params,
                    ).fetchone()[0]
                else:
                    saved_races = db.execute("SELECT COUNT(*) FROM race_results").fetchone()[0]

            def parsed_json(raw, fallback):
                try:
                    value = json.loads(raw or "") if isinstance(raw, (str, bytes, bytearray)) else raw
                    return value if value is not None else fallback
                except (TypeError, ValueError, json.JSONDecodeError):
                    return fallback

            items = []
            cancelled_races = {("15", 9), ("24", 5)} if race_date == "20261225" else set()
            for row in rows:
                heads = parsed_json(row[3], [])
                ranking = parsed_json(row[4], [])
                tickets = parsed_json(row[5], [])
                evidence = parsed_json(row[6], {})
                actual = parsed_json(row[7], [])
                result_data = parsed_json(row[11], {})
                if not isinstance(heads, list): heads = []
                if not isinstance(ranking, list): ranking = []
                if not isinstance(tickets, list): tickets = []
                if not isinstance(evidence, dict): evidence = {}
                if not isinstance(actual, list): actual = []
                if not actual and isinstance(result_data, dict):
                    actual = self._extract_actual_order(result_data) or []
                payout = self._extract_trifecta_payout(result_data) if isinstance(result_data, dict) else None
                payouts = []
                if payout:
                    payouts.append({
                        "combination": payout.get("combination"),
                        "payout_per_100": payout.get("payout_per_100"),
                    })
                is_cancelled = (str(row[1]).lstrip("0"), int(row[2])) in cancelled_races
                evaluated = bool(row[13]) and not is_cancelled
                has_result = bool(row[14])
                items.append({
                    "race_date": str(row[0]),
                    "venue_code": str(row[1]).zfill(2),
                    "race_no": int(row[2]),
                    "predicted_heads": heads,
                    "predicted_ranking": ranking,
                    "predicted_tickets": tickets,
                    "feature_evidence": evidence,
                    "actual_order": actual,
                    "result_payouts_trifecta": payouts,
                    "result_source": row[12],
                    "head_hit": bool(row[8]) if evaluated else None,
                    "head_candidate_hit": bool(row[9]) if evaluated else None,
                    "rideside_hit": bool(row[10]) if evaluated else None,
                    "state": "cancelled" if is_cancelled else ("evaluated" if evaluated else ("result_saved_waiting" if has_result else "waiting_result")),
                })
            evaluated_items = [item for item in items if item["state"] == "evaluated"]
            evaluated_count = len(evaluated_items)
            head_hits = sum(item["head_hit"] is True for item in evaluated_items)
            candidate_hits = sum(item["head_candidate_hit"] is True for item in evaluated_items)
            rideside_hits = sum(item["rideside_hit"] is True for item in evaluated_items)
            return {
                "available": True,
                "items": items,
                "count": len(items),
                "predictions_saved": len(items),
                "saved_races": int(saved_races or 0),
                "evaluated_races": evaluated_count,
                "head_hits": head_hits,
                "head_hit_rate": round(head_hits / evaluated_count * 100, 1) if evaluated_count else None,
                "head_candidate_hits": candidate_hits,
                "head_candidate_hit_rate": round(candidate_hits / evaluated_count * 100, 1) if evaluated_count else None,
                "rideside_hits": rideside_hits,
                "rideside_hit_rate": round(rideside_hits / evaluated_count * 100, 1) if evaluated_count else None,
                "stake_tier_stats": [],
                "venue_stats": [],
                "head_stats": [],
            }
        except (sqlite3.Error, TypeError, ValueError, KeyError) as exc:
            logger.exception("PREDICTION_AUDIT_READ_FAILED date=%s", race_date)
            return {**empty, "reason": f"read_error:{type(exc).__name__}"}

    def get_prediction_failure_analysis(self, race_date: str | None = None):
        """Return all saved, evaluated losing predictions for read-only failure analysis."""
        empty = {"available": False, "reason": "database_unavailable",
                 "total_evaluated": 0, "losing_races": 0, "items": []}
        if not self._db_available:
            return empty
        try:
            where = ""
            params = []
            if race_date:
                compact = str(race_date).replace("-", "")
                if not re.fullmatch(r"\d{8}", compact):
                    return {**empty, "reason": "invalid_date"}
                dashed = f"{compact[:4]}-{compact[4:6]}-{compact[6:8]}"
                where = " AND CAST(p.race_date AS TEXT) IN (?, ?)"
                params.extend([compact, dashed])
            with self._db_connect() as db:
                total_sql = """SELECT COUNT(*) FROM race_predictions p
                    INNER JOIN race_evaluations e
                      ON CAST(e.race_date AS TEXT)=CAST(p.race_date AS TEXT)
                     AND CAST(e.venue_code AS INTEGER)=CAST(p.venue_code AS INTEGER)
                     AND CAST(e.race_no AS INTEGER)=CAST(p.race_no AS INTEGER)
                    WHERE 1=1""" + where
                total_evaluated = int(db.execute(total_sql, tuple(params)).fetchone()[0] or 0)
                loss_sql = """SELECT p.race_date,p.venue_code,p.race_no,
                                     p.heads_json,p.predicted_tickets_json,p.feature_evidence_json,
                                     e.actual_order_json,e.rideside_hit
                              FROM race_predictions p
                              INNER JOIN race_evaluations e
                                ON CAST(e.race_date AS TEXT)=CAST(p.race_date AS TEXT)
                               AND CAST(e.venue_code AS INTEGER)=CAST(p.venue_code AS INTEGER)
                               AND CAST(e.race_no AS INTEGER)=CAST(p.race_no AS INTEGER)
                              WHERE COALESCE(e.rideside_hit,0)=0
                                AND e.actual_order_json IS NOT NULL
                                AND TRIM(CAST(e.actual_order_json AS TEXT)) NOT IN ('','[]','null')""" + where + """
                              ORDER BY p.race_date DESC,p.venue_code,p.race_no"""
                rows = db.execute(loss_sql, tuple(params)).fetchall()

            def parsed(raw, fallback):
                try:
                    value = json.loads(raw or "") if isinstance(raw, (str, bytes, bytearray)) else raw
                    return value if value is not None else fallback
                except (TypeError, ValueError, json.JSONDecodeError):
                    return fallback

            items = []
            for row in rows:
                heads = parsed(row[3], [])
                tickets = parsed(row[4], [])
                evidence = parsed(row[5], {})
                actual = parsed(row[6], [])
                if not isinstance(heads, list): heads = []
                if not isinstance(tickets, list): tickets = []
                if not isinstance(evidence, dict): evidence = {}
                if not isinstance(actual, list) or len(actual) < 3: continue
                items.append({
                    "race_date": str(row[0]), "venue_code": str(row[1]).zfill(2),
                    "race_no": int(row[2]), "predicted_heads": heads,
                    "predicted_tickets": tickets, "feature_evidence": evidence,
                    "actual_order": actual, "rideside_hit": bool(row[7]),
                })
            return {"available": True, "scope": "all_history" if not race_date else str(race_date),
                    "total_evaluated": total_evaluated, "losing_races": len(items),
                    "truncated": False, "items": items}
        except (sqlite3.Error, TypeError, ValueError, KeyError) as exc:
            logger.exception("PREDICTION_FAILURE_ANALYSIS_READ_FAILED date=%s", race_date)
            return {**empty, "reason": f"read_error:{type(exc).__name__}"}

    def get_prediction_performance(self, race_date: str | None = None):
        status = self.get_race_result_storage_status()
        status.update({"predictions_saved": 0, "manual_predictions_saved": 0, "auto_predictions_saved": 0,
                       "legacy_predictions": 0, "evaluated_races": 0, "head_hits": 0, "head_hit_rate": None,
                       "head_candidate_hits": 0, "head_candidate_hit_rate": None, "rideside_hits": 0, "rideside_hit_rate": None})
        if not self._db_available:
            return status
        if race_date is not None:
            try:
                datetime.strptime(str(race_date), "%Y%m%d")
                if not re.fullmatch(r"\d{8}", str(race_date)):
                    raise ValueError
            except ValueError:
                raise ValueError("日付はYYYYMMDD形式で指定してください。")
        try:
            with self._db_connect() as db:
                if race_date is None:
                    pred = db.execute("SELECT COUNT(*) FROM race_predictions").fetchone()[0]
                    evaluated, hits, candidate_hits, rideside_hits = db.execute(
                        "SELECT COUNT(*), COALESCE(SUM(head_hit),0), COALESCE(SUM(head_candidate_hit),0), COALESCE(SUM(rideside_hit),0) FROM race_evaluations"
                    ).fetchone()
                else:
                    pred = db.execute("SELECT COUNT(*) FROM race_predictions WHERE race_date=?", (str(race_date),)).fetchone()[0]
                    evaluated, hits, candidate_hits, rideside_hits = db.execute(
                        "SELECT COUNT(*), COALESCE(SUM(head_hit),0), COALESCE(SUM(head_candidate_hit),0), COALESCE(SUM(rideside_hit),0) FROM race_evaluations WHERE race_date=?",
                        (str(race_date),)
                    ).fetchone()
                    status["saved_races"] = db.execute(
                        "SELECT COUNT(*) FROM race_results WHERE race_date=?", (str(race_date),)
                    ).fetchone()[0]
                source_filter = " WHERE race_date=?" if race_date is not None else ""
                source_params = (str(race_date),) if race_date is not None else ()
                source_rows = db.execute(
                    "SELECT prediction_source, COUNT(*) FROM race_predictions" + source_filter + " GROUP BY prediction_source",
                    source_params,
                ).fetchall()
                source_counts = {str(row[0] or "legacy"): int(row[1]) for row in source_rows}
                # Older predictions may have a combined_odds value but no
                # stake_tier label. Derive the historical tier from the saved
                # odds so the audit section does not silently appear empty.
                date_filter_p = " WHERE p.race_date=?" if race_date is not None else ""
                date_filter_e = " WHERE race_date=?" if race_date is not None else ""
                date_params = (str(race_date),) if race_date is not None else ()
                tier_rows = db.execute("""
                    SELECT
                        CASE
                          WHEN p.combined_odds > 0 AND p.combined_odds < 1.0
                            THEN '1.00倍未満'
                          WHEN p.combined_odds >= 1.0 AND p.combined_odds < 1.5 THEN '1.00〜1.49倍'
                          WHEN p.combined_odds >= 1.5 AND p.combined_odds < 1.8 THEN '1.50〜1.79倍'
                          WHEN p.combined_odds >= 1.8 AND p.combined_odds <= 2.0 THEN '1.80〜2.00倍'
                          WHEN p.combined_odds > 2.0 THEN '2.00倍超'
                          ELSE COALESCE(p.stake_tier, 'オッズ未保存')
                        END AS odds_tier,
                        COUNT(*), COALESCE(SUM(e.rideside_hit),0),
                        AVG(CASE WHEN p.combined_odds > 0 THEN p.combined_odds END)
                    FROM race_predictions p
                    JOIN race_evaluations e
                      ON e.race_date=p.race_date AND e.venue_code=p.venue_code AND e.race_no=p.race_no
                """ + date_filter_p + """
                    GROUP BY odds_tier ORDER BY odds_tier
                """, date_params).fetchall()
                venue_rows = db.execute("""
                    SELECT venue_code, COUNT(*), COALESCE(SUM(head_hit),0),
                           COALESCE(SUM(head_candidate_hit),0), COALESCE(SUM(rideside_hit),0)
                    FROM race_evaluations
                """ + date_filter_e + """
                    GROUP BY venue_code ORDER BY venue_code
                """, date_params).fetchall()
                monthly_rows = db.execute("""
                    SELECT substr(race_date,1,6), COUNT(*),
                           COALESCE(SUM(head_hit),0),
                           COALESCE(SUM(head_candidate_hit),0),
                           COALESCE(SUM(rideside_hit),0)
                    FROM race_evaluations
                    GROUP BY substr(race_date,1,6)
                    ORDER BY substr(race_date,1,6) DESC
                """).fetchall()
                head_rows = db.execute("""
                    SELECT p.heads_json, e.actual_order_json
                    FROM race_predictions p
                    JOIN race_evaluations e
                      ON e.race_date=p.race_date AND e.venue_code=p.venue_code AND e.race_no=p.race_no
                """ + date_filter_p, date_params).fetchall()
                result_rows = db.execute(
                    "SELECT result_json FROM race_results" + (" WHERE race_date=?" if race_date is not None else ""),
                    date_params,
                ).fetchall()
            trifecta_confirmed = 0
            manbune_races = 0
            for (result_raw,) in result_rows:
                try:
                    result_data = json.loads(result_raw or "{}") if isinstance(result_raw, (str, bytes, bytearray)) else (result_raw or {})
                    payouts = result_data.get("payouts") if isinstance(result_data, dict) else {}
                    trifecta_items = payouts.get("trifecta") if isinstance(payouts, dict) else []
                    if not isinstance(trifecta_items, list):
                        continue
                    race_payouts = []
                    for item in trifecta_items:
                        if not isinstance(item, dict) or not item.get("combination"):
                            continue
                        amount = item.get("payout", item.get("amount"))
                        try:
                            amount = int(float(amount))
                        except (TypeError, ValueError):
                            continue
                        if amount > 0:
                            race_payouts.append(amount)
                    if not race_payouts:
                        continue
                    trifecta_confirmed += 1
                    if max(race_payouts) >= 10000:
                        manbune_races += 1
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
            status.update({
                "trifecta_confirmed_races": trifecta_confirmed,
                "manbune_races": manbune_races,
                "manbune_rate": round(manbune_races / trifecta_confirmed * 100, 2) if trifecta_confirmed else None,
                "manbune_definition": "3連単払戻10,000円以上。確定した3連単結果のみを対象。",
            })
            head_totals = {boat: {"selected": 0, "wins": 0} for boat in range(1, 7)}
            for heads_json, actual_json in head_rows:
                try:
                    selected_heads = json.loads(heads_json or "[]")
                    actual_order = json.loads(actual_json or "[]")
                    winner = int(actual_order[0]) if actual_order else None
                except (TypeError, ValueError, IndexError, json.JSONDecodeError):
                    continue
                for selected_head in set(int(x) for x in selected_heads if str(x).isdigit()):
                    if selected_head in head_totals:
                        head_totals[selected_head]["selected"] += 1
                        if winner == selected_head:
                            head_totals[selected_head]["wins"] += 1
            status.update({"predictions_saved": int(pred),
                "manual_predictions_saved": source_counts.get("manual", 0),
                "auto_predictions_saved": source_counts.get("auto", 0),
                "legacy_predictions": source_counts.get("legacy", 0),
                "evaluated_races": int(evaluated), "head_hits": int(hits), "head_hit_rate": round(hits / evaluated * 100, 1) if evaluated else None,
                "head_candidate_hits": int(candidate_hits),
                "head_candidate_hit_rate": round(candidate_hits / evaluated * 100, 1) if evaluated else None,
                "rideside_hits": int(rideside_hits),
                "rideside_hit_rate": round(rideside_hits / evaluated * 100, 1) if evaluated else None,
                "stake_tier_stats": [
                    {"tier": str(t[0]), "evaluated_races": int(t[1]),
                     "rideside_hits": int(t[2]),
                     "rideside_hit_rate": round(t[2] / t[1] * 100, 1) if t[1] else None,
                     "average_combined_odds": round(float(t[3]), 3) if t[3] is not None else None}
                    for t in tier_rows
                ],
                "venue_stats": [
                    {"venue_code": str(v[0]), "evaluated_races": int(v[1]), "head_hits": int(v[2]),
                     "head_hit_rate": round(v[2] / v[1] * 100, 1) if v[1] else None,
                     "head_candidate_hits": int(v[3]), "head_candidate_hit_rate": round(v[3] / v[1] * 100, 1) if v[1] else None,
                     "rideside_hits": int(v[4]), "rideside_hit_rate": round(v[4] / v[1] * 100, 1) if v[1] else None}
                    for v in venue_rows
                ],
                "head_stats": [
                    {"boat": boat, "selected_races": values["selected"], "wins": values["wins"],
                     "hit_rate": round(values["wins"] / values["selected"] * 100, 1) if values["selected"] else None}
                    for boat, values in head_totals.items() if values["selected"]
                ],
                "monthly_evaluation_stats": [
                    {"month": str(m[0]), "evaluated_races": int(m[1]),
                     "head_hits": int(m[2]), "head_candidate_hits": int(m[3]), "rideside_hits": int(m[4]),
                     "head_hit_rate": round(m[2] / m[1] * 100, 1) if m[1] else None,
                     "head_candidate_hit_rate": round(m[3] / m[1] * 100, 1) if m[1] else None,
                     "rideside_hit_rate": round(m[4] / m[1] * 100, 1) if m[1] else None}
                    for m in monthly_rows
                ]})
        except sqlite3.Error:
            status["enabled"] = False
        return status

    async def _load_payload(self, date: str, force_refresh: bool = False):
        def cached_payload():
            now = monotonic()
            if (
                self._payload is not None
                and self._payload_date == date
                and now - self._loaded_at < self.cache_seconds
            ):
                return self._payload
            return None

        cached = None if force_refresh else cached_payload()
        if cached is not None:
            logger.info("RACE_FEED_CACHE_HIT date=%s force_refresh=%s", date, force_refresh)
            return cached
        logger.warning("RACE_FEED_CACHE_MISS date=%s force_refresh=%s", date, force_refresh)
        logger.warning("RACE_FEED_LOCK_WAIT_BEGIN date=%s force_refresh=%s", date, force_refresh)
        lock_started = monotonic()

        # Coalesce simultaneous requests from the venue picker, race list and
        # AI screen into one upstream download for the same date.
        async with self._payload_lock:
            lock_wait_ms = round((monotonic() - lock_started) * 1000)
            cached = None if force_refresh else cached_payload()
            if cached is not None:
                logger.info("RACE_FEED_CACHE_HIT_AFTER_LOCK date=%s lock_wait_ms=%s", date, lock_wait_ms)
                return cached
            logger.warning("RACE_FEED_LOCK_ACQUIRED date=%s force_refresh=%s lock_wait_ms=%s",
                        date, force_refresh, lock_wait_ms)

            url = f"{BASE_URL}/{date[:4]}/{date}.json"
            archive_url = f"https://boatraceopenapi.github.io/api-archive/v1/{date[:4]}/{date}.json"
            # Retry the primary feed, then use the provider's supported archive
            # for previous dates before reporting a failure.
            stale_same_date = self._payload if self._payload_date == date and isinstance(self._payload, dict) else None
            last_error = None
            payload = None
            async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True) as client:
                for attempt in range(2):
                    request_started = monotonic()
                    logger.warning("RACE_FEED_PRIMARY_REQUEST_BEGIN date=%s attempt=%s", date, attempt + 1)
                    try:
                        response = await client.get(url)
                        response.raise_for_status()
                        candidate = await asyncio.to_thread(response.json)
                        if not isinstance(candidate, dict):
                            raise ValueError("公開データの形式が正しくありません。")
                        payload = candidate
                        logger.info("RACE_FEED_PRIMARY_OK date=%s attempt=%s status=%s elapsed_ms=%s",
                                    date, attempt + 1, response.status_code,
                                    round((monotonic() - request_started) * 1000))
                        break
                    except (httpx.HTTPError, ValueError) as exc:
                        last_error = exc
                        logger.warning("RACE_FEED_PRIMARY_FAILED date=%s attempt=%s elapsed_ms=%s error=%s",
                                       date, attempt + 1, round((monotonic() - request_started) * 1000),
                                       type(exc).__name__)
                        if attempt == 0:
                            await asyncio.sleep(0.6)
                if payload is None:
                    archive_started = monotonic()
                    logger.warning("RACE_FEED_ARCHIVE_REQUEST_BEGIN date=%s", date)
                    try:
                        response = await client.get(archive_url)
                        response.raise_for_status()
                        candidate = await asyncio.to_thread(response.json)
                        if not isinstance(candidate, dict):
                            raise ValueError("アーカイブデータの形式が正しくありません。")
                        payload = candidate
                        logger.warning("RACE_DATA_ARCHIVE_FALLBACK date=%s elapsed_ms=%s status=%s",
                                       date, round((monotonic() - archive_started) * 1000),
                                       response.status_code)
                    except (httpx.HTTPError, ValueError) as exc:
                        last_error = exc
                        logger.warning("RACE_FEED_ARCHIVE_FAILED date=%s elapsed_ms=%s error=%s",
                                       date, round((monotonic() - archive_started) * 1000),
                                       type(exc).__name__)
            if payload is None and stale_same_date is not None:
                logger.warning("RACE_DATA_STALE_CACHE_FALLBACK date=%s error=%s", date, str(last_error)[:180])
                return stale_same_date
            if payload is None:
                status_code = getattr(getattr(last_error, "response", None), "status_code", None)
                today_jst = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
                if status_code == 404 and date == today_jst:
                    logger.info("RACE_DATA_NOT_PUBLISHED date=%s; automatic retry will fetch when published", date)
                    raise ProviderNotConfigured(
                        f"{date}の当日レースデータはまだ公開されていません。"
                        "開催なしとは判断せず、データ公開後の自動巡回で再取得します。"
                    ) from last_error
                raise ProviderNotConfigured(f"公開データを通常URL・アーカイブURLから取得できませんでした: {last_error}") from last_error
            self._payload = payload
            self._payload_date = date
            self._loaded_at = monotonic()
            return payload
    async def _load(
        self, venue: str, race_no: int, race_date: str | None = None,
        force_refresh: bool = False,
    ):
        try:
            stadium_no = int(venue)
        except (TypeError, ValueError):
            raise ProviderNotConfigured("競艇場は場コード1〜24で指定してください。")
        if stadium_no not in range(1, 25) or race_no not in range(1, 13):
            raise ProviderNotConfigured("場コードは1〜24、レース番号は1〜12で指定してください。")

        selected_date = race_date or datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
        if not re.fullmatch(r"\d{8}", selected_date):
            raise ProviderNotConfigured("日付はYYYYMMDD形式で指定してください。")
        try:
            datetime.strptime(selected_date, "%Y%m%d")
        except ValueError as exc:
            raise ProviderNotConfigured("指定された日付が正しくありません。") from exc

        payload = await self._load_payload(selected_date, force_refresh=force_refresh)
        return parse_race_payload(payload, stadium_no, race_no, race_date=selected_date)


    async def get_today_venues(self, race_date: str | None = None, force_refresh: bool = False):
        """Return venue availability for a selected date."""
        today = race_date or datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
        if len(today) != 8 or not today.isdigit():
            raise ProviderNotConfigured("日付はYYYYMMDD形式で指定してください。")
        try:
            datetime.strptime(today, "%Y%m%d")
        except ValueError as exc:
            raise ProviderNotConfigured("指定された日付が正しくありません。") from exc
        payload = await self._load_payload(today, force_refresh=force_refresh)
        stadiums = (payload.get("programs") or {}).get("stadiums") or {}
        now_jst = datetime.now(ZoneInfo("Asia/Tokyo"))
        venues = {}
        for venue_no, stadium in stadiums.items():
            races = (stadium or {}).get("races") or {}
            if not races:
                continue
            race_items = [(int(key), race) for key, race in races.items()
                          if str(key).isdigit() and isinstance(race, dict)]
            race_items.sort(key=lambda item: item[0])
            result_count = sum(1 for _, race in race_items if race.get("result"))
            first_race = race_items[0][1] if race_items else {}
            last_race = race_items[-1][1] if race_items else {}
            day_label = first_race.get("day_number_source") or first_race.get("day_number")
            title = first_race.get("title") or ""
            # The feed stores meeting grade as grade_number (code) and
            # grade_number_source (official CSS/source label). Resolve the
            # numeric code first; never infer a grade from race title text.
            grade_labels = {1: "SG", 2: "G1", 3: "G2", 4: "G3", 5: "一般", 6: "PG1"}
            grade = ""
            grade_source = ""
            for _, race in race_items:
                raw_grade = race.get("grade_number")
                raw_source = str(race.get("grade_number_source") or "").strip()
                try:
                    grade_code = int(raw_grade) if raw_grade is not None else None
                except (TypeError, ValueError):
                    grade_code = None
                if grade_code in grade_labels:
                    grade = grade_labels[grade_code]
                    grade_source = raw_source
                    break
                # Some archived/older payloads contain only the source class.
                source_map = {"SGa": "SG", "G1b": "G1", "G2b": "G2", "G3b": "G3", "ippan": "一般", "G1a": "PG1"}
                if raw_source in source_map:
                    grade = source_map[raw_source]
                    grade_source = raw_source
                    break
            def parse_deadline(value):
                raw = str(value or "").strip()
                if not raw:
                    return None
                try:
                    normalized = raw.replace("Z", "+00:00")
                    if "T" in normalized or " " in normalized:
                        parsed = datetime.fromisoformat(normalized)
                        if parsed.tzinfo is None:
                            parsed = parsed.replace(tzinfo=ZoneInfo("Asia/Tokyo"))
                        return parsed.astimezone(ZoneInfo("Asia/Tokyo"))
                    clock = datetime.strptime(raw[-5:], "%H:%M").time()
                    return datetime.combine(now_jst.date(), clock, tzinfo=ZoneInfo("Asia/Tokyo"))
                except (TypeError, ValueError):
                    return None

            scheduled_deadlines = [
                (race_no, race, parse_deadline(race.get("closed_at")))
                for race_no, race in race_items
            ]
            upcoming = [(race_no, race, dt) for race_no, race, dt in scheduled_deadlines if dt and dt >= now_jst]
            if upcoming:
                current_race, current_deadline = upcoming[0][0], upcoming[0][2]
            else:
                # No future cutoff remains today; do not keep showing a stale past deadline.
                current_race, current_deadline = None, None
            upcoming_races = [
                {
                    "race_no": race_no,
                    "deadline": deadline.isoformat(timespec="minutes"),
                    "title": str(race.get("title") or title or "").strip(),
                }
                for race_no, race, deadline in upcoming
            ]
            # Keep all known cutoffs, including past races, for safe monitor shutdown.
            # Unknown deadlines remain absent rather than being guessed.
            race_deadlines = {
                str(race_no): deadline.isoformat(timespec="minutes")
                for race_no, _race, deadline in scheduled_deadlines if deadline is not None
            }
            deadline_time = parse_deadline(last_race.get("closed_at"))
            # Use the official final-race cutoff as the schedule-based time-band signal.
            # The feed has no dedicated day/night field; avoid guessing when cutoff is absent.
            is_night = (deadline_time.hour >= 18) if deadline_time else None
            # A result payload can appear before the final scheduled race deadline.
            # While the final deadline is still ahead, the venue is not finished.
            if deadline_time and now_jst <= deadline_time:
                venue_status = "開催中"
            elif result_count >= len(race_items) and race_items:
                venue_status = "終了"
            elif deadline_time:
                venue_status = "結果待ち"
            else:
                venue_status = "開催状況確認中"
            venues[str(venue_no)] = {
                "status": venue_status,
                "race_count": len(race_items),
                "result_count": result_count,
                "day": str(day_label) if day_label else "",
                "title": title,
                "grade": grade,
                "grade_source": grade_source,
                "current_race": current_race,
                "current_deadline": current_deadline.strftime("%H:%M") if current_deadline else None,
                "is_night": is_night,
                "time_band": ("ナイター" if is_night else "デイ") if is_night is not None else None,
                "upcoming_races": upcoming_races,
                "race_deadlines": race_deadlines,
            }
        return {"date": today, "venues": venues, "source": "Boatrace Open API (出走表・締切時刻・結果)", "warning": "最終レースの締切時刻と結果データから判定。情報が不足する場合は確認中と表示します。"}


    async def _get_official_result_api_payout_fallback(self, race_date: str, stadium_no: int, race_no: int):
        """Recover finish order and trifecta payout from the maintained daily results feed."""
        try:
            payload = await self._load_results_payload(race_date)
            stadiums = ((payload.get("programs") or {}).get("stadiums") or {}) if isinstance(payload, dict) else {}
            stadium = stadiums.get(str(stadium_no)) or stadiums.get(str(stadium_no).zfill(2))
            races = stadium.get("races") or {} if isinstance(stadium, dict) else {}
            race_data = races.get(str(race_no)) or races.get(str(race_no).zfill(2))
            result_data = race_data.get("result") if isinstance(race_data, dict) else None
            if not isinstance(result_data, dict) or not result_data:
                logger.info(
                    "RESULTS_FEED_RACE_CHECK date=%s venue=%s race=%s outcome=result_missing source=boatraceopenapi",
                    race_date, stadium_no, race_no,
                )
                return None
            # Result rows may be published before a usable finish order is available.
            # Normalize the parser's None result before slicing or validating the top three.
            finish_order = self._extract_actual_order(result_data) or []
            trifecta = self._extract_trifecta_payout(result_data)
            entries = []
            if trifecta:
                entries.append({"combination": trifecta["combination"],
                                "payout": trifecta["payout_per_100"]})
            if not finish_order and trifecta:
                finish_order = [int(x) for x in trifecta["combination"].split("-")]
            top3 = finish_order[:3]
            top3_valid = (
                len(top3) == 3
                and len(set(top3)) == 3
                and all(isinstance(lane, int) and 1 <= lane <= 6 for lane in top3)
            )
            logger.info(
                "RESULTS_FEED_RACE_CHECK date=%s venue=%s race=%s outcome=result_present top3_valid=%s payout_present=%s source=boatraceopenapi",
                race_date, stadium_no, race_no, top3_valid, bool(entries),
            )
            if not finish_order and not entries:
                return None
            return {
                "date": race_date, "stadium_number": stadium_no, "number": race_no,
                "payouts": {"trifecta": entries}, "finish_order": finish_order or [],
                "source": "Boatrace Open API results fallback",
                "warning": None if entries else "確定着順は取得できましたが3連単払戻は未公開です。",
            }
        except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError) as exc:
            logger.warning(
                "OFFICIAL_RESULT_FALLBACK_UNAVAILABLE date=%s venue=%s race=%s error=%s detail=%s",
                race_date, stadium_no, race_no, type(exc).__name__, str(exc)[:240],
            )
            return None

    async def get_result_popularity(self, race_date: str, venue: str, race_no: int):
        """Coalesce result lookups across provider instances in this worker process."""
        try:
            datetime.strptime(race_date, "%Y%m%d")
            key = (race_date, int(venue), int(race_no))
        except (TypeError, ValueError):
            # Preserve the original validation message and behavior.
            return await self._get_result_popularity_uncached(race_date, venue, race_no)
        with _RESULT_POPULARITY_SHARED_GUARD:
            lock = _RESULT_POPULARITY_SHARED_LOCKS.setdefault(key, asyncio.Lock())
        async with lock:
            return await self._get_result_popularity_uncached(race_date, venue, race_no)

    async def _get_result_popularity_uncached(self, race_date: str, venue: str, race_no: int):
        """Fetch a result once per race at a time, using the worker-shared negative cache."""
        try:
            datetime.strptime(race_date, "%Y%m%d")
            stadium_no, number = int(venue), int(race_no)
        except (TypeError, ValueError):
            raise ProviderNotConfigured("日付・競艇場・レース番号が正しくありません。")
        if stadium_no not in range(1, 25) or number not in range(1, 13):
            raise ProviderNotConfigured("競艇場またはレース番号が範囲外です。")

        key = (race_date, stadium_no, number)
        with _RESULT_POPULARITY_SHARED_GUARD:
            cached = _RESULT_POPULARITY_SHARED_CACHE.get(key)
            retry_after = _RESULT_POPULARITY_SHARED_RETRY_AFTER.get(key, 0.0)
            if cached and (not retry_after or monotonic() < retry_after):
                return cached
            if retry_after and monotonic() >= retry_after:
                _RESULT_POPULARITY_SHARED_RETRY_AFTER.pop(key, None)
                _RESULT_POPULARITY_SHARED_CACHE.pop(key, None)
        if self._db_available:
            try:
                with self._db_connect() as db:
                    row = db.execute(
                        "SELECT payload_json FROM race_popularity_cache WHERE race_date=? AND venue_code=? AND race_no=?",
                        (race_date, str(stadium_no), number)
                    ).fetchone()
                if row:
                    payload = json.loads(row[0])
                    entries = ((payload.get("payouts") or {}).get("trifecta") or []) if isinstance(payload, dict) else []
                    has_rank = any(
                        isinstance(item, dict) and item.get("popularity", item.get("popularity_rank", item.get("ninki"))) is not None
                        for item in entries
                    )
                    if has_rank and str(payload.get("source") or "").startswith("BOATERS"):
                        _RESULT_POPULARITY_SHARED_CACHE[key] = payload
                        return payload
            except (sqlite3.Error, ValueError, TypeError):
                pass

        slug = BOATERS_SLUGS.get(stadium_no)
        if not slug:
            raise ProviderNotConfigured("この競艇場のBOATERS結果ページURLを特定できません。")
        date_label = f"{race_date[:4]}-{race_date[4:6]}-{race_date[6:]}"
        boaters_url = f"https://boaters-boatrace.com/race/{slug}/{date_label}/{number}R/race-result"
        http_status = None
        html_length = 0
        final_url = boaters_url
        parsed_rows = 0
        try:
            async with httpx.AsyncClient(
                timeout=min(self.timeout, 12.0), follow_redirects=True,
                headers={
                    # Keep the exact generic UA used by the previously working
                    # BOATERS result importer; the mobile Safari UA was being rejected.
                    "User-Agent": "Mozilla/5.0 (compatible; BOATAI/1.0)",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "ja,en-US;q=0.8,en;q=0.6",
                }
            ) as client:
                response = await client.get(boaters_url)
            http_status = response.status_code
            html_length = len(response.text or "")
            final_url = str(response.url)
            if response.status_code == 404:
                fallback = await self._get_official_result_api_payout_fallback(race_date, stadium_no, number)
                if fallback:
                    return fallback
                return {
                    "date": race_date, "stadium_number": stadium_no, "number": number,
                    "payouts": {"trifecta": []}, "source": "BOATERS result page",
                    "warning": "BOATERS・公式結果APIの両方で払戻情報を確認できませんでした。",
                    "source_url": boaters_url,
                }
            response.raise_for_status()
            parser = _BoatersTableParser()
            parser.feed(response.text)
            parsed_rows = len(parser.rows)
            finish_order = parser.finish_order()
            trifecta = parser.trifecta_payout()
            # A confirmed 3連単 combination itself encodes the exact top-three
            # finish order. If the mobile result page omits a semantic result
            # table, safely recover 1st-3rd from that same BOATERS payout row.
            if not finish_order and trifecta:
                combo_parts = str(trifecta.get("combination") or "").split("-")
                if (len(combo_parts) == 3 and all(part in {"1","2","3","4","5","6"} for part in combo_parts)
                        and len(set(combo_parts)) == 3):
                    finish_order = [int(part) for part in combo_parts]
            if not trifecta:
                visible_text = " ".join(" ".join(parser.text_parts).split())
                marker = visible_text.find("3連単")
                excerpt = visible_text[max(0, marker - 30):marker + 220] if marker >= 0 else visible_text[:180]
                logger.warning(
                    "BOATERS_RESULT_PARSE_MISS venue=%s race=%s status=%s html=%s rows=%s excerpt=%r",
                    stadium_no, number, http_status, html_length, parsed_rows, excerpt
                )
                fallback = await self._get_official_result_api_payout_fallback(race_date, stadium_no, number)
                if fallback:
                    return fallback
                return {
                    "date": race_date, "stadium_number": stadium_no, "number": number,
                    "payouts": {"trifecta": []}, "finish_order": finish_order,
                    "source": "BOATERS result page",
                    "warning": f"BOATERSページの3連単行を解析できず、公式結果APIにも払戻情報がありません（HTTP {http_status}）。",
                    "source_url": final_url,
                    "diagnostics": {"http_status": http_status, "html_length": html_length,
                                    "table_rows": parsed_rows, "has_trifecta_label": marker >= 0},
                }

            entry = {
                "combination": trifecta["combination"],
                "payout": trifecta["payout_per_100"],
            }
            if trifecta.get("popularity") is not None:
                entry["popularity"] = trifecta["popularity"]
            payload = {
                "date": race_date, "stadium_number": stadium_no, "number": number,
                "payouts": {"trifecta": [entry]},
                "finish_order": finish_order,
                "source": "BOATERS result page", "source_url": boaters_url,
            }
            if trifecta.get("popularity") is None:
                payload["warning"] = "払戻金は取得できましたが、人気順位の欄を読み取れませんでした。DBへの代替アクセスは行っていません。"
            self._result_popularity_cache[key] = payload

            # Persist only complete popularity results. Incomplete reads can be retried.
            if trifecta.get("popularity") is not None and self._db_available:
                try:
                    with self._db_connect() as db:
                        db.execute("""
                            INSERT INTO race_popularity_cache
                            (race_date,venue_code,race_no,payload_json,source,collected_at)
                            VALUES (?,?,?,?,?,?)
                            ON CONFLICT(race_date,venue_code,race_no) DO UPDATE SET
                            payload_json=excluded.payload_json,source=excluded.source,
                            collected_at=excluded.collected_at
                        """, (
                            race_date, str(stadium_no), number,
                            json.dumps(payload, ensure_ascii=False), "BOATERS",
                            datetime.now(ZoneInfo("Asia/Tokyo")).isoformat()
                        ))
                except (sqlite3.Error, TypeError, ValueError):
                    pass
            return payload
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            logger.warning(
                "BOATERS_RESULT_POPULARITY_UNAVAILABLE venue=%s race=%s error=%s status=%s url=%s",
                stadium_no, number, type(exc).__name__,
                getattr(getattr(exc, "response", None), "status_code", http_status),
                final_url,
            )
            fallback = await self._get_official_result_api_payout_fallback(race_date, stadium_no, number)
            if fallback:
                return fallback
            failure_payload = {
                "date": race_date, "stadium_number": stadium_no, "number": number,
                "payouts": {"trifecta": []}, "source": "BOATERS result page",
                "warning": f"BOATERS取得失敗（HTTP {http_status or '接続失敗'} / {type(exc).__name__}）。結果フィードにも一致するデータがありません。",
                "source_url": final_url,
                "diagnostics": {"http_status": http_status, "html_length": html_length,
                                "final_url": final_url},
            }
            # 403 is an upstream access denial, not a transient race result.
            # Cache the negative response briefly so UI and worker calls coalesce.
            if http_status == 403:
                _RESULT_POPULARITY_SHARED_CACHE[key] = failure_payload
                _RESULT_POPULARITY_SHARED_RETRY_AFTER[key] = monotonic() + 60.0
                logger.warning(
                    "BOATERS_RESULT_403_COOLDOWN date=%s venue=%s race=%s retry_seconds=60",
                    race_date, stadium_no, number,
                )
            return failure_payload


    async def _load_results_payload(self, race_date: str):
        """Load the historical results feed (finish order and payouts), cached per date."""
        cached = self._results_payload_cache.get(race_date)
        if cached and monotonic() - cached["loaded_at"] < cached.get("ttl_seconds", 1800):
            return cached["payload"]
        lock = self._results_payload_locks.setdefault(race_date, asyncio.Lock())
        async with lock:
            cached = self._results_payload_cache.get(race_date)
            if cached and monotonic() - cached["loaded_at"] < cached.get("ttl_seconds", 1800):
                return cached["payload"]

            # The maintained v1 feed publishes today's results about every 10
            # minutes. Historical dates before the current year are served by
            # api-archive; a transient failure must never be cached for 30 min.
            today_jst = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
            is_today = race_date == today_jst
            url = f"https://boatraceopenapi.github.io/api/v1/{race_date[:4]}/{race_date}.json"
            archive_url = f"https://boatraceopenapi.github.io/api-archive/v1/{race_date[:4]}/{race_date}.json"
            payload = None
            cache_ttl = 300 if is_today else 1800
            failure_reason = None
            status_code = None
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(8.0), follow_redirects=True) as client:
                    response = await client.get(url)
                    status_code = response.status_code
                    if status_code == 404 and not is_today:
                        # Older dates are hosted on the maintained archive.
                        archive_response = await client.get(archive_url)
                        status_code = archive_response.status_code
                        archive_response.raise_for_status()
                        payload = archive_response.json()
                        logger.info("OFFICIAL_RESULTS_ARCHIVE_FALLBACK date=%s", race_date)
                    elif status_code == 404:
                        # Today's file may not have been published yet. Retry soon.
                        failure_reason = "not_published"
                    else:
                        response.raise_for_status()
                        payload = response.json()

                if payload is not None and (
                    not isinstance(payload, dict)
                    or not isinstance((payload.get("programs") or {}).get("stadiums"), dict)
                ):
                    failure_reason = "invalid_payload_shape"
                    payload = None
            except (httpx.HTTPError, ValueError, TypeError) as exc:
                failure_reason = type(exc).__name__
                status_code = getattr(getattr(exc, "response", None), "status_code", status_code)

            if payload is None:
                # Short negative cache prevents a burst of per-race retries,
                # while allowing the next scheduled pass to recover quickly.
                cache_ttl = 60
                payload = {"programs": {"stadiums": {}}}
                logger.warning(
                    "OFFICIAL_RESULTS_FEED_UNAVAILABLE date=%s status=%s reason=%s retry_seconds=%s",
                    race_date, status_code, failure_reason or "empty_payload", cache_ttl
                )
            else:
                stadiums = payload["programs"]["stadiums"]
                result_count = sum(
                    1
                    for stadium_data in stadiums.values()
                    if isinstance(stadium_data, dict)
                    for race_data in (stadium_data.get("races") or {}).values()
                    if isinstance(race_data, dict)
                    and isinstance(race_data.get("result"), dict)
                    and bool(race_data.get("result"))
                )
                logger.info(
                    "RESULTS_FEED_LOADED date=%s status=%s source=%s stadiums=%s races_with_result=%s cache_seconds=%s",
                    race_date, status_code or 200,
                    "archive" if not is_today and status_code != 200 else "daily",
                    len(stadiums), result_count, cache_ttl,
                )

            self._results_payload_cache[race_date] = {
                "payload": payload, "loaded_at": monotonic(), "ttl_seconds": cache_ttl
            }
            return payload

    async def refresh_official_payout_results(self, limit: int = 100, race_date: str | None = None):
        """Fetch the official BOATRACE daily payout table and save published trifecta results."""
        target = race_date or datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
        datetime.strptime(target, "%Y%m%d")
        result = {"fetched": 0, "evaluated": 0, "attempted": 0, "skipped": 0,
                  "errors": [], "source": "BOATRACE_OFFICIAL_PAYOUT",
                  "diagnostics": {"available": True, "published_rows": 0}}
        if not self._db_available:
            result["diagnostics"] = {"available": False, "reason": "database_unavailable"}
            return result

        url = f"https://www.boatrace.jp/owpc/pc/race/pay?hd={target}"
        try:
            timeout = httpx.Timeout(12.0, connect=5.0)
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=True,
                    headers={"User-Agent": "Mozilla/5.0 (compatible; KRESTIVA-AI/1.0)"}) as client:
                response = await client.get(url)
                response.raise_for_status()
                parser = _OfficialPayoutTableParser(BOAT_RACE_VENUE_NAMES.values())
                parser.feed(response.text)
                published = parser.results()
        except (httpx.HTTPError, ValueError) as exc:
            diagnostics = _http_error_diagnostics(exc)
            result["errors"].append(
                "official_page:" + diagnostics["category"]
                + (f":http_{diagnostics['status_code']}" if diagnostics["status_code"] else "")
            )
            result["diagnostics"].update({
                "available": False,
                "reason": "official_page_unavailable",
                **diagnostics,
            })
            logger.warning(
                "OFFICIAL_PAYOUT_PAGE_UNAVAILABLE date=%s status=%s category=%s error_type=%s detail=%s url=%s",
                target, diagnostics["status_code"], diagnostics["category"],
                type(exc).__name__, diagnostics["detail"], url,
            )
            return result

        result["diagnostics"]["published_rows"] = len(published)
        if not published:
            result["diagnostics"]["reason"] = "no_published_payout_rows"
            return result

        venue_numbers = {name: number for number, name in BOAT_RACE_VENUE_NAMES.items()}
        try:
            with self._db_connect() as db:
                rows = db.execute(
                    """
                    SELECT p.venue_code, p.race_no, r.result_json
                    FROM (
                        SELECT venue_code, race_no FROM race_predictions WHERE race_date=?
                        UNION
                        SELECT venue_code, race_no FROM model_race_predictions WHERE race_date=?
                    ) p
                    LEFT JOIN race_results r
                      ON r.race_date=? AND r.venue_code=p.venue_code AND r.race_no=p.race_no
                    ORDER BY CAST(p.venue_code AS INTEGER), CAST(p.race_no AS INTEGER)
                    LIMIT ?
                    """,
                    (target, target, target, max(1, min(int(limit), 1000))),
                ).fetchall()
        except (sqlite3.Error, TypeError, ValueError) as exc:
            result["errors"].append("candidate_query:" + type(exc).__name__)
            return result

        for venue_raw, race_raw, raw_existing in rows:
            try:
                venue_no, race_no = int(venue_raw), int(race_raw)
            except (TypeError, ValueError):
                continue
            if venue_no not in range(1, 25) or race_no not in range(1, 13):
                continue
            try:
                existing = json.loads(raw_existing) if raw_existing else None
            except (TypeError, ValueError):
                existing = None
            existing_order = self._extract_actual_order(existing) if isinstance(existing, dict) else []
            if (isinstance(existing_order, (list, tuple)) and len(existing_order) >= 3
                    and len(set(existing_order[:3])) == 3
                    and all(lane in range(1, 7) for lane in existing_order[:3])):
                result["skipped"] += 1
                continue
            entry = published.get((BOAT_RACE_VENUE_NAMES[venue_no], race_no))
            if not entry:
                continue
            order = [int(part) for part in entry["combination"].split("-")]
            if len(order) != 3 or len(set(order)) != 3 or any(lane not in range(1, 7) for lane in order):
                continue
            payload = {
                "finish_order": order,
                "payouts": {"trifecta": [{
                    "combination": entry["combination"],
                    "payout_per_100": int(entry["payout"]),
                    "popularity": entry.get("popularity"),
                }]},
                "source": "BOATRACE official payout page",
                "source_url": url,
                "collected_at": datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(),
                "payout_available": True,
            }
            result["attempted"] += 1
            if self._save_race_result(target, str(venue_no), race_no, payload):
                result["fetched"] += 1
                result["evaluated"] += 1
            else:
                result["errors"].append(f"{venue_no}-{race_no}:save_failed")

        result["diagnostics"].update({
            "predicted_candidates": len(rows),
            "official_payout_matches": result["attempted"],
            "missing_or_unpublished": max(0, len(rows) - result["attempted"] - result["skipped"]),
        })
        logger.warning("OFFICIAL_PAYOUT_REFRESH_FINISHED date=%s published=%s attempted=%s saved=%s skipped=%s errors=%s",
                       target, len(published), result["attempted"], result["fetched"],
                       result["skipped"], len(result["errors"]))
        return result

    async def refresh_boaters_results(self, limit: int = 50, race_date: str | None = None):
        """Fetch BOATERS results for missing or incomplete saved race results."""
        target = race_date or datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
        datetime.strptime(target, "%Y%m%d")
        result = {"fetched": 0, "evaluated": 0, "attempted": 0, "skipped": 0,
                  "errors": [], "source": "BOATERS", "diagnostics": {"available": True}}
        if not self._db_available:
            result["diagnostics"] = {"available": False, "reason": "database_unavailable"}
            return result

        # Do not use race_evaluations as a proxy for result completeness:
        # a partial finish order may already have produced a primary evaluation.
        try:
            with self._db_connect() as db:
                rows = db.execute(
                    """
                    SELECT p.venue_code, p.race_no, r.result_json, r.source
                    FROM (
                        SELECT venue_code, race_no FROM race_predictions WHERE race_date=?
                        UNION
                        SELECT venue_code, race_no FROM model_race_predictions WHERE race_date=?
                    ) p
                    LEFT JOIN race_results r
                      ON r.race_date=? AND r.venue_code=p.venue_code
                     AND r.race_no=p.race_no
                    ORDER BY CASE WHEN r.result_json IS NULL THEN 0 ELSE 1 END,
                             CAST(p.venue_code AS INTEGER), CAST(p.race_no AS INTEGER)
                    LIMIT ?
                    """,
                    (target, target, target, max(1, min(int(limit), 1000))),
                ).fetchall()
            candidates = []
            complete_existing = 0
            for venue_raw, race_raw, result_raw, source_raw in rows:
                try:
                    venue_no, race_no = int(venue_raw), int(race_raw)
                except (TypeError, ValueError):
                    continue
                if venue_no not in range(1, 25) or race_no not in range(1, 13):
                    continue
                try:
                    existing_data = json.loads(result_raw) if result_raw else None
                except (TypeError, ValueError):
                    existing_data = None
                existing_order = self._extract_actual_order(existing_data) if existing_data else []
                existing_payout = self._extract_trifecta_payout(existing_data) if existing_data else None
                # Model comparison needs only a confirmed, unique 1st-3rd order.
                # Payout collection is a separate concern and must not block result persistence.
                valid_top_three = (
                    isinstance(existing_order, (list, tuple))
                    and len(existing_order) >= 3
                    and len(set(existing_order[:3])) == 3
                    and all(int(lane) in range(1, 7) for lane in existing_order[:3])
                )
                if valid_top_three:
                    complete_existing += 1
                    continue
                candidates.append((venue_no, race_no))
        except (sqlite3.Error, TypeError, ValueError) as exc:
            logger.exception("BOATERS_RESULT_CANDIDATE_QUERY_FAILED date=%s error_type=%s", target, type(exc).__name__)
            result["errors"].append("candidate_query:" + type(exc).__name__)
            candidates = []
            complete_existing = 0

        result["attempted"] = len(candidates)
        for venue_no, race_no in candidates:
            try:
                # Respect the per-race short negative cache after upstream 403.
                payload = await self.get_result_popularity(target, str(venue_no), race_no)
                source = str(payload.get("source") or "")
                actual = self._extract_actual_order(payload)
                trifecta = ((payload.get("payouts") or {}).get("trifecta") or [])
                # The model comparison and trifecta settlement require the
                # verified top-three order plus official BOATERS trifecta payout.
                # Boats disqualified or fallen after the top three do not have
                # numeric 1st-6th ranks, so a six-rank requirement rejects valid races.
                valid_top_three = (
                    isinstance(actual, (list, tuple))
                    and len(actual) >= 3
                    and len(set(actual[:3])) == 3
                    and all(int(lane) in range(1, 7) for lane in actual[:3])
                )
                if source not in {"BOATERS", "BOATERS result page", "Boatrace Open API results fallback"} or not valid_top_three:
                    result["skipped"] += 1
                    logger.info(
                        "BOATERS_RESULT_REFRESH_SKIPPED date=%s venue=%s race=%s source=%s top3=%s",
                        target, venue_no, race_no, source, len(actual or [])
                    )
                    continue
                normalized = {
                    "finish_order": actual,
                    "payouts": payload.get("payouts") or {},
                    "source": "BOATERS" if source == "BOATERS result page" else "Boatrace Open API",
                    "source_url": payload.get("source_url"),
                    "collected_at": datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(),
                    "payout_available": bool(trifecta),
                }
                if self._save_race_result(target, str(venue_no), race_no, normalized):
                    result["fetched"] += 1
                    result["evaluated"] += 1
                    if trifecta:
                        result.setdefault("payout_saved", 0)
                        result["payout_saved"] += 1
                    else:
                        result.setdefault("finish_order_only", 0)
                        result["finish_order_only"] += 1
                else:
                    result["errors"].append(f"{venue_no}-{race_no}:save_failed")
            except Exception as exc:
                result["errors"].append(f"{venue_no}-{race_no}:{type(exc).__name__}")
            await asyncio.sleep(0.25)
        result["diagnostics"].update({
            "candidates": len(candidates),
            "complete_existing_results": complete_existing,
            "incomplete_or_missing_results": len(candidates),
            "requires_confirmed_top3_and_trifecta": True,
        })
        logger.warning(
            "BOATERS_RESULT_REFRESH_FINISHED date=%s candidates=%s attempted=%s fetched=%s skipped=%s errors=%s",
            target, len(candidates), result["attempted"], result["fetched"],
            result["skipped"], len(result["errors"])
        )
        return result

    def save_venue_race_results(self, race_date: str, venue: str, races: list[dict]):
        """Persist only race-list results with a verifiable, unique top-three order."""
        for race in races or []:
            result_data = race.get("result_data") if isinstance(race, dict) else None
            race_no = race.get("race_no") if isinstance(race, dict) else None
            if not isinstance(result_data, dict) or not race_no:
                continue
            try:
                actual = self._extract_actual_order(result_data)
                if not isinstance(actual, (list, tuple)) or len(actual) < 3:
                    logger.info(
                        "RACE_LIST_RESULT_INCOMPLETE date=%s venue=%s race=%s reason=missing_top3",
                        race_date, venue, race_no,
                    )
                    continue
                top3 = [int(lane) for lane in actual[:3]]
                if (any(lane not in range(1, 7) for lane in top3)
                        or len(set(top3)) != 3):
                    logger.info(
                        "RACE_LIST_RESULT_INCOMPLETE date=%s venue=%s race=%s reason=invalid_top3",
                        race_date, venue, race_no,
                    )
                    continue
                self._save_race_result(race_date, str(venue), int(race_no), result_data)
            except (TypeError, ValueError):
                continue

    async def import_finished_results(self, race_date: str | None = None):
        """Persist every published result for all venues on a date and evaluate saved predictions."""
        if not self._db_available:
            raise ProviderNotConfigured("結果の保存先DBが利用できません。Supabase PostgreSQLの接続を確認してください。")
        target = race_date or datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
        try:
            parsed_date = datetime.strptime(target, "%Y%m%d").date()
        except (TypeError, ValueError) as exc:
            raise ProviderNotConfigured("日付はYYYYMMDD形式で指定してください。") from exc
        today = datetime.now(ZoneInfo("Asia/Tokyo")).date()
        if parsed_date > today or (today - parsed_date).days > 30:
            raise ProviderNotConfigured("取得対象は今日から過去30日以内にしてください。")

        # Keep the short-lived cache for historical dates: their official
        # results are already final. Refresh today's feed to pick up newly
        # published finishes, while avoiding needless repeat downloads for past days.
        results_cache = getattr(self, "_results_payload_cache", None)
        if isinstance(results_cache, dict) and parsed_date == today:
            results_cache.pop(target, None)
        self._finished_results_import_status = {"running": True, "percent": 1, "stage": "結果データ取得", "message": "公開結果データを取得中…", "result": None, "error": None}
        payload = await self._load_results_payload(target)
        # Run the CPU/DB-heavy parsing and bulk persistence away from the web event loop.
        return await asyncio.to_thread(self._process_finished_results_payload, target, payload)

    def _process_finished_results_payload(self, target: str, payload: dict):
        """Parse and persist an already-fetched results payload in a worker thread."""
        stadiums = ((payload.get("programs") or {}).get("stadiums") or {})
        self._finished_results_import_status.update({"percent": 2, "stage": "結果を解析", "message": "全競艇場の結果を確認中…"})
        saved = evaluated = skipped = 0
        venue_counts = {}
        settlements = []
        result_rows = []
        evaluation_rows = []
        ticket_updates = []
        collected_at = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat()
        with self._db_connect() as db:
            prediction_rows = db.execute(
                "SELECT venue_code, race_no, heads_json, predicted_tickets_json FROM race_predictions WHERE race_date=?",
                (target,),
            ).fetchall()
        predictions = {
            (str(row[0]), int(row[1])): (json.loads(row[2] or "[]"), json.loads(row[3] or "[]"))
            for row in prediction_rows
        }
        with self._db_connect() as db:
            existing_result_rows = db.execute(
                "SELECT venue_code, race_no, result_json FROM race_results WHERE race_date=?",
                (target,),
            ).fetchall()
        existing_results = {}
        for existing_venue, existing_race, raw_existing in existing_result_rows:
            try:
                parsed_existing = json.loads(raw_existing or "{}") if isinstance(raw_existing, (str, bytes, bytearray)) else raw_existing
            except (TypeError, ValueError):
                parsed_existing = None
            if isinstance(parsed_existing, dict):
                existing_results[(str(existing_venue), int(existing_race))] = parsed_existing
        venue_items = list(stadiums.items())
        total_venues = max(1, len(venue_items))
        total_race_items = max(1, sum(
            len((stadium.get("races") or {})) for _, stadium in venue_items if isinstance(stadium, dict)
        ))
        processed_race_items = 0

        for venue_index, (venue_code, stadium) in enumerate(venue_items, start=1):
            self._finished_results_import_status.update({
                "percent": min(90, 2 + int(88 * processed_race_items / total_race_items)),
                "stage": "結果を解析・集計",
                "message": f"競艇場データを確認中… {venue_index}/{len(venue_items)}",
                "processed": processed_race_items,
                "total": total_race_items,
            })
            try:
                venue_no = int(venue_code)
            except (TypeError, ValueError):
                continue
            if venue_no not in range(1, 25) or not isinstance(stadium, dict):
                continue
            races = stadium.get("races") or {}
            for race_key, race_data in races.items():
                processed_race_items += 1
                progress_percent = min(90, 2 + int(88 * processed_race_items / total_race_items))
                self._finished_results_import_status.update({
                    "percent": progress_percent,
                    "stage": "結果を解析・集計",
                    "message": f"公式結果を照合中… {processed_race_items}/{total_race_items}",
                    "processed": processed_race_items,
                    "total": total_race_items,
                })
                try:
                    race_no = int(race_key)
                except (TypeError, ValueError):
                    continue
                if race_no not in range(1, 13) or not isinstance(race_data, dict):
                    continue
                result_data = race_data.get("result")
                if not isinstance(result_data, dict) or not result_data:
                    skipped += 1
                    continue
                # A non-empty result object is not necessarily a published finish.
                # Persist only races with a verifiable top-three order; otherwise
                # a preliminary/weather-only payload can masquerade as a saved result
                # and remain permanently un-evaluable in comparison screens.
                actual = self._extract_actual_order(result_data)
                if (not isinstance(actual, (list, tuple)) or len(actual) < 3
                        or any(lane not in range(1, 7) for lane in actual[:3])
                        or len(set(actual[:3])) != 3):
                    skipped += 1
                    logger.info(
                        "FINISHED_RESULT_INCOMPLETE date=%s venue=%s race=%s reason=missing_valid_top3",
                        target, venue_no, race_no,
                    )
                    continue
                existing_result = existing_results.get((str(venue_no), race_no))
                if existing_result:
                    existing_order = self._extract_actual_order(existing_result)
                    if (isinstance(existing_order, (list, tuple)) and len(existing_order) >= 3
                            and all(lane in range(1, 7) for lane in existing_order[:3])
                            and len(set(existing_order[:3])) == 3):
                        if list(existing_order[:3]) != list(actual[:3]):
                            skipped += 1
                            logger.error(
                                "FINISHED_RESULT_CONFLICT_PRESERVED date=%s venue=%s race=%s",
                                target, venue_no, race_no,
                            )
                            continue
                        # Existing verified payload is canonical; never replace its payout.
                        result_data = existing_result
                        actual = existing_order
                result_rows.append((
                    target, str(venue_no), race_no,
                    json.dumps(result_data, ensure_ascii=False, sort_keys=True, default=str),
                    "Boatrace Open API (非公式)", collected_at,
                ))
                saved += 1
                venue_counts[str(venue_no)] = venue_counts.get(str(venue_no), 0) + 1
                prediction = predictions.get((str(venue_no), race_no))
                if prediction:
                    heads, tickets = prediction
                    if not tickets and heads:
                        tickets = candidate_tickets([int(head) for head in heads])
                        ticket_updates.append((json.dumps(tickets, ensure_ascii=False), target, str(venue_no), race_no))
                    actual_ticket = "-".join(str(x) for x in actual[:3])
                    evaluation_rows.append((
                        target, str(venue_no), race_no, json.dumps(actual),
                        int(bool(heads and int(heads[0]) == actual[0])),
                        int(bool(heads and actual[0] in [int(x) for x in heads])),
                        int(actual_ticket in set(tickets)),
                        collected_at,
                    ))
                trifecta = self._extract_trifecta_payout(result_data)
                if trifecta:
                    settlements.append({
                        "venue_code": venue_no,
                        "race_no": race_no,
                        "actual_order": actual,
                        "trifecta": trifecta,
                    })

        save_phase_started = monotonic()
        self._finished_results_import_status.update({"percent": 95, "stage": "データベース保存", "message": "結果・予想検証をまとめて保存中…"})
        # Persist all published results and their prediction evaluations in a
        # small number of DB operations instead of opening a connection per race.
        try:
            with self._db_connect() as db:
                if result_rows:
                    db.executemany("""
                        INSERT INTO race_results
                        (race_date, venue_code, race_no, result_json, source, collected_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(race_date, venue_code, race_no) DO UPDATE SET
                            result_json=excluded.result_json,
                            collected_at=excluded.collected_at
                    """, result_rows)
                if ticket_updates:
                    db.executemany(
                        "UPDATE race_predictions SET predicted_tickets_json=? WHERE race_date=? AND venue_code=? AND race_no=?",
                        ticket_updates,
                    )
                if evaluation_rows:
                    db.executemany("""
                        INSERT INTO race_evaluations
                        (race_date, venue_code, race_no, actual_order_json, head_hit, head_candidate_hit, rideside_hit, evaluated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(race_date, venue_code, race_no) DO UPDATE SET
                            actual_order_json=excluded.actual_order_json,
                            head_hit=excluded.head_hit,
                            head_candidate_hit=excluded.head_candidate_hit,
                            rideside_hit=excluded.rideside_hit,
                            evaluated_at=excluded.evaluated_at
                    """, evaluation_rows)

                # Reconcile all saved scenario predictions in this same bulk
                # transaction. Avoid one database connection/transaction per race.
                scenario_eval_rows = []
                if result_rows:
                    scenario_predictions = db.execute(
                        "SELECT venue_code, race_no, scenario_key, tickets_json FROM race_scenario_predictions WHERE race_date=?",
                        (target,),
                    ).fetchall()
                    scenarios_by_race = {}
                    for scenario_venue, scenario_race, scenario_key, raw_tickets in scenario_predictions:
                        scenarios_by_race.setdefault((str(scenario_venue), int(scenario_race)), []).append((scenario_key, raw_tickets))
                    for result_date, result_venue, result_race, raw_result, _source, _collected in result_rows:
                        try:
                            result_data = json.loads(raw_result)
                        except (TypeError, ValueError):
                            continue
                        actual = self._extract_actual_order(result_data)
                        if not actual or len(actual) < 3:
                            continue
                        actual_ticket = "-".join(str(x) for x in actual[:3])
                        decision_method = self._scenario_decision_method(result_data)
                        payout = self._extract_trifecta_payout(result_data)
                        payout_per_100 = payout.get("payout_per_100") if payout else None
                        for scenario_key, raw_tickets in scenarios_by_race.get((str(result_venue), int(result_race)), []):
                            try:
                                tickets = json.loads(raw_tickets or "[]")
                            except (TypeError, ValueError):
                                tickets = []
                            hit = int(actual_ticket in set(tickets)) if isinstance(tickets, list) else 0
                            scenario_eval_rows.append((
                                target, str(result_venue), int(result_race), scenario_key,
                                json.dumps(actual), decision_method,
                                hit, self._scenario_method_matches(scenario_key, decision_method),
                                payout_per_100, collected_at,
                            ))
                if scenario_eval_rows:
                    db.executemany("""
                        INSERT INTO race_scenario_evaluations
                        (race_date,venue_code,race_no,scenario_key,actual_order_json,actual_decision_method,
                         ticket_hit,method_match,payout_per_100,evaluated_at)
                        VALUES (?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(race_date,venue_code,race_no,scenario_key) DO UPDATE SET
                         actual_order_json=excluded.actual_order_json,
                         actual_decision_method=excluded.actual_decision_method,
                         ticket_hit=excluded.ticket_hit,method_match=excluded.method_match,
                         payout_per_100=excluded.payout_per_100,evaluated_at=excluded.evaluated_at
                    """, scenario_eval_rows)

                # Settle saved real-purchase records server-side as well as in the
                # browser. Only pending records with fully explicit 3連単 tickets
                # are eligible; manually settled records are never overwritten.
                auto_settled_records = 0
                pending_fund_rows = db.execute(
                    """SELECT record_key, venue_code, race_no, tickets_json
                       FROM fund_records
                       WHERE race_date=? AND settled=0 AND record_type='real'""",
                    (target,),
                ).fetchall()
                pending_fund_by_race = {}
                for pending_row in pending_fund_rows:
                    pending_fund_by_race.setdefault(
                        (str(pending_row[1]), int(pending_row[2])), pending_row
                    )
                total_settlements = max(1, len(settlements))
                for settlement_index, settlement in enumerate(settlements, start=1):
                    if settlement_index == 1 or settlement_index % 10 == 0 or settlement_index == total_settlements:
                        self._finished_results_import_status.update({
                            "percent": min(99, 96 + int(3 * settlement_index / total_settlements)),
                            "stage": "購入記録を精算・最終確認",
                            "message": f"購入記録を精算・最終確認中… {settlement_index}/{len(settlements)}",
                        })
                    trifecta = settlement.get("trifecta") or {}
                    winning = str(trifecta.get("combination") or "")
                    try:
                        dividend = int(trifecta.get("payout_per_100"))
                        venue_no = int(settlement.get("venue_code"))
                        race_no = int(settlement.get("race_no"))
                    except (TypeError, ValueError):
                        continue
                    if not re.fullmatch(r"[1-6]-[1-6]-[1-6]", winning) or dividend < 0:
                        continue
                    if len(set(winning.split("-"))) != 3:
                        continue
                    row = pending_fund_by_race.get((str(venue_no), race_no))
                    if not row:
                        continue
                    try:
                        tickets = json.loads(row[3] or "[]")
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(tickets, list) or not tickets:
                        continue
                    payout = 0
                    valid = True
                    for ticket in tickets:
                        if not isinstance(ticket, dict):
                            valid = False
                            break
                        text = re.sub(r"\s+", "", str(ticket.get("ticket") or ""))
                        if not re.fullmatch(r"[1-6]-[1-6]-[1-6]", text) or len(set(text.split("-"))) != 3:
                            valid = False
                            break
                        try:
                            amount = int(ticket.get("amount") or 0)
                        except (TypeError, ValueError):
                            valid = False
                            break
                        if amount < 0:
                            valid = False
                            break
                        if text == winning:
                            payout += amount * dividend // 100
                    if not valid:
                        continue
                    db.execute(
                        """UPDATE fund_records
                           SET payout=?, actual_order_json=?, settlement_source=?,
                               settled=1, updated_at=?
                           WHERE record_key=? AND settled=0""",
                        (payout, json.dumps(settlement.get("actual_order") or [], ensure_ascii=False),
                         "published-trifecta-result", collected_at, row[0]),
                    )
                    auto_settled_records += 1
            evaluated = len(evaluation_rows)
        except sqlite3.Error as exc:
            raise ProviderNotConfigured(f"結果の一括保存に失敗しました: {type(exc).__name__}") from exc

        # Audit import must not depend on the optional BOATERS purchase-settlement
        # helper. The published results feed above already settles only explicit,
        # pending 3連単 records when a valid payout is present.
        result_summary = {
            "date": target,
            "source": "Boatrace Open API published results",
            "saved_races": saved,
            "evaluated_predictions": evaluated,
            "skipped_or_unavailable": skipped,
            "venues_with_results": len(venue_counts),
            "venue_race_counts": venue_counts,
            "settlements": settlements,
            "auto_settled_records": auto_settled_records,
            "auto_settled_payout": 0,
            "boaters_settled_records": 0,
            "settlement_diagnostics": {
                "available": False,
                "reason": "BOATERS settlement is optional and is not required for prediction audit",
            },
            "note": "公開済み結果のみを保存・照合します。BOATERSの任意精算処理には依存せず、未公開・欠損結果は推測しません。",
        }
        settled_count = int(result_summary["auto_settled_records"] or 0)
        settled_payout = int(result_summary["auto_settled_payout"] or 0)
        settlement_diag = result_summary["settlement_diagnostics"]
        diag_text = (
            f"対象購入記録 {settlement_diag.get('target_records', 0)}件／"
            f"BOATERS確認 {settlement_diag.get('checked_records', 0)}件／"
            f"結果ページ取得 {settlement_diag.get('result_pages_ok', 0)}件／"
            f"結果未公開 {settlement_diag.get('result_not_published', 0)}件／"
            f"3連単結果不足 {settlement_diag.get('missing_trifecta', 0)}件／"
            f"買い目形式不正 {settlement_diag.get('invalid_ticket_data', 0)}件／"
            f"取得エラー {settlement_diag.get('request_errors', 0)}件"
        )
        save_phase_elapsed_ms = round((monotonic() - save_phase_started) * 1000)
        logger.info(
            "FINISHED_RESULTS_IMPORT_SAVE_TIMING date=%s elapsed_ms=%s result_rows=%s evaluation_rows=%s scenario_evaluation_rows=%s settlements=%s auto_settled=%s",
            target, save_phase_elapsed_ms, len(result_rows), len(evaluation_rows),
            len(scenario_eval_rows), len(settlements), auto_settled_records,
        )
        self._finished_results_import_status.update({
            "running": False, "percent": 100, "stage": "完了",
            "message": f"結果保存完了：{saved}レース／予想検証 {evaluated}件／自動精算 {settled_count}レース（払戻 {settled_payout:,}円）。{diag_text}",
            "result": result_summary, "error": None,
        })
        return result_summary

    async def get_venue_races(self, venue: str, race_date: str | None = None):
        """Return the selected date's race list and six-entry lineups."""
        try:
            stadium_no = int(venue)
        except (TypeError, ValueError):
            raise ProviderNotConfigured("競艇場コードが正しくありません。")
        if stadium_no not in range(1, 25):
            raise ProviderNotConfigured("競艇場コードは1〜24で指定してください。")
        today = race_date or datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
        if len(today) != 8 or not today.isdigit():
            raise ProviderNotConfigured("日付はYYYYMMDD形式で指定してください。")
        try:
            datetime.strptime(today, "%Y%m%d")
        except ValueError as exc:
            raise ProviderNotConfigured("指定された日付が正しくありません。") from exc
        payload = await self._load_payload(today)
        stadium = ((payload.get("programs") or {}).get("stadiums") or {}).get(str(stadium_no))
        if not isinstance(stadium, dict):
            return {"date": today, "venue": stadium_no, "races": [], "warning": "本日の開催データがありません。"}
        result = []
        for race_key, race_data in sorted((stadium.get("races") or {}).items(), key=lambda item: int(item[0])):
            if not isinstance(race_data, dict):
                continue
            racers = race_data.get("racers") or {}
            entries = []
            for lane in range(1, 7):
                racer = racers.get(str(lane)) or {}
                entries.append({
                    "boat": lane,
                    "name": racer.get("name") or "データ未取得",
                    "racer_number": racer.get("number"),
                    "racer_number": racer.get("number"),
                    "grade": next((str(racer.get(key) or "").strip().upper() for key in ("grade", "racer_grade", "class", "classification", "rank") if str(racer.get(key) or "").strip().upper() in {"A1", "A2", "B1", "B2"}), ""),
                    "birthplace": racer.get("birthplace_number_source") or "",
                })
            preview = race_data.get("preview") or {}
            preview_racers = preview.get("racers") or {}
            for entry in entries:
                preview_entry = preview_racers.get(str(entry["boat"])) or {}
                entry["exhibition_time"] = preview_entry.get("exhibition_time")
                entry["start_timing"] = preview_entry.get("start_timing")
            result_data = race_data.get("result")
            result.append({
                "race_no": int(race_key),
                "title": race_data.get("title") or "",
                "subtitle": race_data.get("subtitle") or "",
                "grade": race_data.get("grade_number_source") or "",
                "closed_at": race_data.get("closed_at") or "",
                "status": "結果確定" if result_data else "結果待ち",
                "has_preview": bool(preview),
                "has_result": bool(self._extract_actual_order(result_data)),
                "actual_order": self._extract_actual_order(result_data) if result_data else None,
                "result_data": result_data if result_data else None,
                "racers": entries,
            })
        # Label races clearly while the official result is not available.
        # closed_at is the ticket deadline, not the actual start time; before it,
        # use the broad and user-friendly label "開催前".
        now_jst = datetime.now(ZoneInfo("Asia/Tokyo"))
        selected_day = datetime.strptime(today, "%Y%m%d").date()
        for race in result:
            if race.get("has_result"):
                race["status"] = "結果確定"
            elif selected_day > now_jst.date():
                race["status"] = "開催前"
            elif selected_day < now_jst.date():
                race["status"] = "結果未取得"
            else:
                closed = race.get("closed_at") or ""
                close_dt = None
                try:
                    if "T" in closed:
                        close_dt = datetime.fromisoformat(closed.replace("Z", "+00:00"))
                        if close_dt.tzinfo is None:
                            close_dt = close_dt.replace(tzinfo=ZoneInfo("Asia/Tokyo"))
                        close_dt = close_dt.astimezone(ZoneInfo("Asia/Tokyo"))
                    elif len(closed) >= 5 and ":" in closed:
                        close_dt = datetime.combine(selected_day, datetime.strptime(closed[-5:], "%H:%M").time(), tzinfo=ZoneInfo("Asia/Tokyo"))
                except ValueError:
                    close_dt = None
                race["status"] = ("開催前" if now_jst < close_dt else "開催状況確認中") if close_dt else "開催時刻確認中"

        # Keep the race-list response independent from optional upstream feeds.
        # The official progress page can return 403/502 from hosted servers, and
        # the historical results endpoint duplicates the program feed hierarchy.
        # Race names, entries, preview and published results are already in payload.
        return {"date": today, "venue": stadium_no, "races": result, "source": "Boatrace Open API (非公式)", "results_source": "Boatrace Open API for Results v3 (非公式)", "warning": "結果データは約3時間間隔で更新されます。欠損・遅延の可能性があるため公式情報と照合してください。"}


    async def get_official_racer_profile(self, racer_number: int, force_refresh: bool = False):
        """Fetch profile, season stats and course stats from BOAT RACE official pages."""
        number = int(racer_number)
        cached = self._official_racer_profile_cache.get(number)
        if not force_refresh and cached and (datetime.now(ZoneInfo("Asia/Tokyo")) - cached["saved_at"]).total_seconds() < 86400:
            return cached["data"]
        if not 1 <= number <= 99999:
            raise ProviderNotConfigured("選手登録番号が不正です。")
        base = "https://www.boatrace.jp/owpc/pc/data/racersearch"
        urls = {
            "season": f"{base}/season?toban={number}",
            "course": f"{base}/course?toban={number}",
        }
        texts = {}
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ja,en-US;q=0.8,en;q=0.6",
            "Referer": "https://www.boatrace.jp/owpc/pc/",
        }
        async with self._official_racer_profile_semaphore:
            # Another request for this racer may have populated the cache while
            # this call waited for the two-slot official-site semaphore.
            cached = self._official_racer_profile_cache.get(number)
            if not force_refresh and cached and (datetime.now(ZoneInfo("Asia/Tokyo")) - cached["saved_at"]).total_seconds() < 86400:
                logger.info("OFFICIAL_RACER_PROFILE_CACHE_HIT_AFTER_SEMAPHORE racer=%s", number)
                return cached["data"]
            async with httpx.AsyncClient(timeout=12.0, follow_redirects=True, headers=headers) as client:
                async def fetch_page(key, url):
                    last_error = None
                    for attempt in range(3):
                        try:
                            response = await client.get(url)
                            response.raise_for_status()
                            parser = _RacerProfileHTMLParser()
                            content_type = response.headers.get("content-type", "")
                            charset_match = re.search(r"charset\s*=\s*([A-Za-z0-9._-]+)", content_type, re.I)
                            meta_match = re.search(rb"<meta[^>]+charset=([A-Za-z0-9._-]+)", response.content[:4096], re.I)
                            declared = charset_match.group(1) if charset_match else (meta_match.group(1).decode("ascii", "ignore") if meta_match else None)
                            try:
                                page_text = response.content.decode("utf-8-sig")
                            except UnicodeDecodeError:
                                encodings = ([declared] if declared else []) + ["cp932", "shift_jis", "euc_jp"]
                                page_text = None
                                for encoding in encodings:
                                    try:
                                        page_text = response.content.decode(encoding)
                                        break
                                    except (LookupError, UnicodeDecodeError):
                                        continue
                                if page_text is None:
                                    page_text = response.content.decode("utf-8", errors="replace")
                            parser.feed(page_text)
                            return key, {"text": parser.text(), "heading": parser.headings(), "rows": parser.rows}, None
                        except httpx.HTTPStatusError as exc:
                            last_error = exc
                            status = exc.response.status_code
                            if status == 403 or (status < 500 and status != 429):
                                break
                        except (httpx.TimeoutException, httpx.TransportError, UnicodeError) as exc:
                            last_error = exc
                        if attempt < 2:
                            await asyncio.sleep(0.5 * (attempt + 1))
                    return key, None, last_error
                results = await asyncio.gather(*(fetch_page(key, url) for key, url in urls.items()))
                for key, page_data, error in results:
                    if error is not None:
                        status = getattr(getattr(error, "response", None), "status_code", None)
                        logger.warning("OFFICIAL_RACER_PROFILE_FETCH_FAILED racer=%s page=%s status=%s error=%s", number, key, status, type(error).__name__)
                        raise ProviderNotConfigured("BOAT RACE公式の選手データを取得できませんでした。") from error
                    texts[key] = page_data
        season_text, course_text = texts["season"]["text"], texts["course"]["text"]
        combined = season_text
        def pick(pattern, source=combined):
            match = re.search(pattern, source, re.I)
            return match.group(1).strip() if match else None
        # The season page contains the canonical racer name and basic profile.
        # Do not fall back to broad matches on the course page: course tables can
        # contain unrelated numeric values (which previously produced 57kg).
        season_heading = texts["season"]["heading"]
        heading_match = re.search(
            r"([一-龥ぁ-んァ-ンー]+\s+[一-龥ぁ-んァ-ンー]+)\s*（期別成績）",
            season_heading,
        )
        racer_name = heading_match.group(1).strip() if heading_match else None
        if not racer_name:
            name_match = re.search(
                r"([一-龥ぁ-んァ-ンー]+\s+[一-龥ぁ-んァ-ンー]+)\s*（期別成績）",
                season_text,
            )
            racer_name = name_match.group(1).strip() if name_match else None

        # Read each label and its adjacent value from season-page table rows.
        # Keep a text fallback, but scope it strictly to the season page.
        profile_cells = {}
        for row in texts["season"]["rows"]:
            cells = [re.sub(r"\s+", "", str(cell or "")) for cell in row]
            for index, cell in enumerate(cells[:-1]):
                label = re.sub(r"\s+", "", cell)
                if label in {"生年月日", "身長", "体重", "血液型", "支部", "出身地", "登録期", "級別"}:
                    profile_cells[label] = " ".join(row[index + 1:])

        def profile_value(label, pattern):
            # The visible text preserves the official label/value order more
            # reliably than table rows on this page (some labels share a row).
            match = re.search(
                re.escape(label) + r"\s*[:：]?\s*" + pattern,
                season_text,
                re.I,
            )
            if match:
                return match.group(1).strip()
            value = profile_cells.get(label)
            match = re.search(pattern, value, re.I) if value else None
            return match.group(1).strip() if match else None

        # Use BOAT RACE official pages only. BOATERS frequently returns 403
        # from hosted environments and is not required for course metrics.
        official_profile = {
            "name": racer_name,
            "birth_date": profile_value("生年月日", r"(\d{4}/\d{2}/\d{2})"),
            "height_cm": profile_value("身長", r"(\d+)\s*cm"),
            "weight_kg": profile_value("体重", r"(\d+)\s*kg"),
            "blood_type": profile_value("血液型", r"([ABO]+型)"),
            "branch": profile_value("支部", r"([ぁ-んァ-ン一-龥]+)"),
            "hometown": profile_value("出身地", r"([ぁ-んァ-ン一-龥]+)"),
            "期": profile_value("登録期", r"(\d+期)"),
            "grade": profile_value("級別", r"(A1|A2|B1|B2)級"),
        }
        profile = {
            "racer_number": number,
            **official_profile,
            "source": "BOAT RACE公式（プロフィール・成績）",
            "source_urls": list(urls.values()),
        }
        period = pick(r"集計期間：\s*([0-9/]+-[0-9/]+)")
        import unicodedata
        season_compact = re.sub(r"\s+", "", unicodedata.normalize("NFKC", season_text))
        def metric(label, pattern):
            value = pick(pattern)
            if value is not None:
                return value
            # Official HTML layouts vary by season; tolerate omitted units,
            # full-width punctuation and whitespace in the visible-text parser.
            compact_label = re.sub(r"\s+", "", unicodedata.normalize("NFKC", label))
            match = re.search(
                re.escape(compact_label) + r"[:：]?([0-9]+(?:\.[0-9]+)?)",
                season_compact,
            )
            if match:
                return match.group(1)
            for row in texts["season"]["rows"]:
                cells = [re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(cell or ""))) for cell in row]
                for index, cell in enumerate(cells):
                    if cell == compact_label and index + 1 < len(cells):
                        match = re.search(r"([0-9]+(?:\.[0-9]+)?)", cells[index + 1])
                        if match:
                            return match.group(1)
            return None
        profile["season"] = {
            "period": period,
            "win_rate": metric("勝率", r"勝率\s*([0-9]+\.[0-9]+)"),
            "top2_rate": metric("2連対率", r"2連対率\s*([0-9]+\.[0-9]+)%?"),
            "top3_rate": metric("3連対率", r"3連対率\s*([0-9]+\.[0-9]+)%?"),
            "starts": metric("出走回数", r"出走回数\s*(\d+)\s*回?"),
            "podiums": metric("優出回数", r"優出回数\s*(\d+)\s*回?"),
            "wins": metric("優勝回数", r"優勝回数\s*(\d+)\s*回?"),
            "average_st": metric("平均スタートタイミング", r"平均スタートタイミング\s*([0-9]+\.[0-9]+)"),
            "f_count": metric("フライング回数", r"フライング回数\s*(\d+)\s*回?"),
            "ability": metric("能力指数", r"能力指数\s*(\d+)"),
        }
        season_metric_count = sum(
            profile["season"].get(key) is not None
            for key in ("win_rate", "top2_rate", "top3_rate", "starts", "podiums", "wins", "average_st", "f_count", "ability")
        )
        season_no_history = (
            season_metric_count == 0
            and (
                "集計期間内にデータがない場合" in season_text
                or "データがありません" in season_text
                or "該当するデータがありません" in season_text
            )
        )
        if season_metric_count == 0:
            profile["season"]["data_status"] = "no_history" if season_no_history else "unparsed"
            logger.log(
                logging.INFO if season_no_history else logging.WARNING,
                "RACER_SEASON_PROFILE_%s racer=%s period=%s text_length=%s sample=%r",
                "NO_HISTORY" if season_no_history else "UNPARSED",
                number, period, len(season_text), season_text[:700],
            )
        else:
            profile["season"]["data_status"] = "available"
            logger.info(
                "RACER_SEASON_PROFILE_PARSED racer=%s parsed_values=%s period=%s",
                number, season_metric_count, period,
            )
        def parse_course_section(title, next_titles, suffix_pattern):
            import unicodedata
            normalized = unicodedata.normalize("NFKC", course_text)
            normalized_title = unicodedata.normalize("NFKC", title)
            start = normalized.find(normalized_title)
            if start < 0:
                return {}
            start += len(normalized_title)
            ends = [normalized.find(unicodedata.normalize("NFKC", item), start) for item in next_titles]
            ends = [pos for pos in ends if pos >= 0]
            section = normalized[start:min(ends)] if ends else normalized[start:]
            found = {}
            # Preserve official dashes as explicit per-course evidence.
            # A dash for one course must never be treated as racer-wide no-history.
            dash_pattern = r"(?:-|ー|―|−|ｰ|－)"
            value_pattern = r"(?:" + suffix_pattern + r"|" + dash_pattern + r")"
            row_pattern = re.compile(
                r"(?:^|\s)([1-6])\s*(?:[|｜]\s*)(" + value_pattern + r")"
                r"|(?:^|\s)([1-6])\s+(" + value_pattern + r")"
            )
            for match in row_pattern.finditer(section):
                lane = match.group(1) or match.group(3)
                value = match.group(2) or match.group(4)
                found[lane] = "-" if value in {"-", "ー", "―", "−", "ｰ", "－"} else value
            return found

        next_course_titles = ["コース別3連対率", "コース別平均スタートタイミング", "コース別スタート順"]
        entry_rates = parse_course_section("コース別進入率", next_course_titles, r"[0-9]+(?:\.[0-9]+)?%")
        top3_rates = parse_course_section("コース別3連対率", ["コース別平均スタートタイミング", "コース別スタート順"], r"[0-9]+(?:\.[0-9]+)?%")
        average_st = parse_course_section("コース別平均スタートタイミング", ["コース別スタート順"], r"[0-9]+(?:\.[0-9]+)?")
        start_orders = parse_course_section("コース別スタート順", [], r"[0-9]+(?:\.[0-9]+)?")
        # Reject zero: it is not a valid average start-order value.
        start_orders = {lane: value for lane, value in start_orders.items() if value == "-" or float(value) > 0}
        raw_course_values = {
            "entry_rate": entry_rates,
            "top3_rate": top3_rates,
            "average_st": average_st,
            "start_order": start_orders,
        }
        course_rows = {}
        for lane in range(1, 7):
            key = str(lane)
            raw = {name: values.get(key) for name, values in raw_course_values.items()}
            numeric_values = {
                name: (None if value in (None, "-") else value)
                for name, value in raw.items()
            }
            explicit_dash_count = sum(value == "-" for value in raw.values())
            numeric_count = sum(value is not None and value != "-" for value in raw.values())
            course_rows[key] = {
                **numeric_values,
                "field_status": {
                    name: ("explicit_no_data" if value == "-" else "available" if value is not None else "unverified")
                    for name, value in raw.items()
                },
                "data_status": (
                    "no_starts" if explicit_dash_count == 4
                    else "available" if numeric_count == 4
                    else "partial" if numeric_count or explicit_dash_count
                    else "unverified"
                ),
            }
        # Some BOAT RACE course pages render the four course-stat sections as
        # chart/table rows whose dash markers are split across multiple cells.
        # The flattened text parser can miss those markers. Confirm the official
        # no-history note AND four complete 1..6 lane groups containing only
        # explicit dash cells before applying the racer-wide no-history exception.
        official_no_history_note = "集計期間内にデータがない場合" in course_text
        explicit_dash_lane_groups = 0
        current_dash_group = []
        if official_no_history_note:
            for source_row in texts["course"]["rows"]:
                cells = [unicodedata.normalize("NFKC", re.sub(r"\s+", "", str(cell or ""))) for cell in source_row]
                lane = cells[0] if cells else ""
                remainder = re.sub(r"[\s|｜,，・:：]", "", "".join(cells[1:]))
                row_is_explicit_dash = (
                    lane in {"1", "2", "3", "4", "5", "6"}
                    and bool(remainder)
                    and re.fullmatch(r"[-ー―−ｰ－]+", remainder) is not None
                )
                if row_is_explicit_dash:
                    current_dash_group.append(int(lane))
                    if current_dash_group == [1, 2, 3, 4, 5, 6]:
                        explicit_dash_lane_groups += 1
                        current_dash_group = []
                    elif current_dash_group != list(range(1, len(current_dash_group) + 1)):
                        current_dash_group = [int(lane)] if lane == "1" else []
                else:
                    current_dash_group = []
        official_table_confirms_no_history = explicit_dash_lane_groups >= 4
        if official_table_confirms_no_history:
            for lane in range(1, 7):
                key = str(lane)
                course_rows[key] = {
                    **{name: None for name in ("entry_rate", "top3_rate", "average_st", "start_order")},
                    "field_status": {
                        name: "explicit_no_data"
                        for name in ("entry_rate", "top3_rate", "average_st", "start_order")
                    },
                    "data_status": "no_starts",
                }
            logger.info(
                "RACER_COURSE_PROFILE_NO_HISTORY_TABLE_ROWS racer=%s verified_lane_groups=%s",
                number, explicit_dash_lane_groups,
            )
        profile["course"] = course_rows
        all_course_cells_explicitly_empty = all(
            all(row["field_status"][name] == "explicit_no_data" for name in ("entry_rate", "top3_rate", "average_st", "start_order"))
            for row in course_rows.values()
        )
        parsed_course_values = sum(
            1 for row in course_rows.values()
            for key in ("entry_rate", "top3_rate", "average_st", "start_order")
            if row.get(key) is not None
        )
        profile["course_data_status"] = (
            "no_history" if official_no_history_note and (all_course_cells_explicitly_empty or official_table_confirms_no_history)
            else "available" if parsed_course_values
            else "unparsed"
        )
        if parsed_course_values == 0:
            # Only classify racer-wide no-history when every one of the
            # six official course rows explicitly reports no data in all four
            # sections. A single dash or partial text match is not enough.
            empty_history = profile["course_data_status"] == "no_history"
            if empty_history:
                # A racer can have no starts in the current six-month period.
                # Preserve the six-lane schema and return null metrics.
                logger.info(
                    "RACER_COURSE_PROFILE_NO_HISTORY racer=%s course_text_length=%s",
                    number, len(course_text),
                )
            else:
                logger.warning(
                    "RACER_COURSE_PROFILE_EMPTY racer=%s course_text_length=%s headings=%s sample=%r",
                    number, len(course_text),
                    {title: title in course_text for title in next_course_titles + ["コース別進入率"]},
                    course_text[course_text.find("コース別進入率"):course_text.find("コース別進入率") + 520],
                )
                raise ProviderNotConfigured("公式プロフィールからコース別データを解析できませんでした。")
        else:
            logger.info(
                "RACER_COURSE_PROFILE_READY racer=%s parsed_values=%s",
                number, parsed_course_values,
            )
        if not profile["grade"]:
            profile["grade"] = None
        self._official_racer_profile_cache[number] = {
            "saved_at": datetime.now(ZoneInfo("Asia/Tokyo")), "data": profile
        }
        return profile

    async def get_official_racer_profile_for_course(self, racer_number: int, course_number: int):
        """Return a complete cached course profile or coalesce one targeted refresh."""
        number = int(racer_number)
        course = int(course_number)
        if not 1 <= number <= 99999 or course not in range(1, 7):
            raise ProviderNotConfigured("選手番号または進入コースが不正です。")

        def course_complete(profile):
            row = ((profile or {}).get("course") or {}).get(str(course)) or {}
            return all(row.get(key) is not None for key in ("top3_rate", "average_st", "start_order"))

        cached = self._official_racer_profile_cache.get(number)
        if cached and (datetime.now(ZoneInfo("Asia/Tokyo")) - cached["saved_at"]).total_seconds() < 86400:
            if course_complete(cached.get("data")):
                return cached["data"]

        tasks = self._official_profile_refresh_tasks
        task = tasks.get(number)
        if task is None or task.done():
            task = asyncio.create_task(self.get_official_racer_profile(number, force_refresh=True))
            tasks[number] = task

            def clear_refresh(done, racer=number):
                if tasks.get(racer) is done:
                    tasks.pop(racer, None)
                # Consume exceptions when all waiters time out or are cancelled.
                if not done.cancelled():
                    try:
                        done.exception()
                    except Exception:
                        pass

            task.add_done_callback(clear_refresh)
        return await asyncio.shield(task)

    async def get_racer_statistics(self, racer_number: int, venue: int, race_date: str):
        """Aggregate verified historical starts from 艇愛DB's published racer-results CSV."""
        if not 1 <= int(racer_number) <= 99999:
            raise ProviderNotConfigured("選手登録番号が不正です。")
        cache_key = (int(racer_number), int(venue), race_date)
        cached = self._racer_stats_cache.get(cache_key)
        if cached and (datetime.now(ZoneInfo("Asia/Tokyo")) - cached["saved_at"]).total_seconds() < 86400:
            return cached["data"]
        # Persistent DB first: the data provider asks clients to cache results
        # and limit API requests to a few times per day.
        official_rows = self._load_official_k_history_rows(int(racer_number))
        if official_rows:
            result = aggregate_racer_history(official_rows, int(racer_number), int(venue), race_date)
            result["source"] = "BOAT RACE公式・競走成績Kファイル"
            result["source_url"] = "https://www.boatrace.jp/owpc/pc/extra/data/download.html"
            result["note"] = "公式Kファイルの競走成績から集計。直近6か月は対象レース日から遡る183日。事故・失格等も出走数に含み、着順率には加算しません。進入コース別の実績です。取込済みの公式ファイルのみを集計するため、未取得日がある場合は実績件数が少なくなります。"
            self._racer_stats_cache[cache_key] = {"saved_at": datetime.now(ZoneInfo("Asia/Tokyo")), "data": result}
            return result
        parsed = self._load_history_rows(int(racer_number))
        cache_fallback = False
        if not parsed or not self._history_cache_is_fresh(int(racer_number)):
            url = f"https://boatrace-db.jp/api/racer/{int(racer_number):04d}/results/"
            raw = None
            try:
                async with self._history_fetch_lock:
                    now = monotonic()
                    if now < self._history_rate_limited_until:
                        raise ProviderNotConfigured("過去成績の提供元がアクセス制限中です。時間をおいて再試行してください。")
                    wait = 5.0 - (now - self._history_last_fetch)
                    if wait > 0:
                        await asyncio.sleep(wait)
                    async with httpx.AsyncClient(timeout=min(self.timeout, 8.0), follow_redirects=True) as client:
                        response = await client.get(url, headers={"User-Agent": "BOAT-AI-RIDE-SIDE/1.0"})
                    self._history_last_fetch = monotonic()
                    if response.status_code == 429:
                        retry_after = response.headers.get("Retry-After", "60")
                        try:
                            cooldown = max(60.0, min(float(retry_after), 300.0))
                        except (TypeError, ValueError):
                            cooldown = 60.0
                        self._history_rate_limited_until = monotonic() + cooldown
                        raise ProviderNotConfigured(f"過去成績の提供元がアクセス制限中です。約{int(cooldown)}秒後に再試行してください。")
                    response.raise_for_status()
                    raw = response.content.decode("utf-8-sig")
            except ProviderNotConfigured:
                if not parsed:
                    raise
                cache_fallback = True
                logger.warning("RACER_HISTORY_CACHE_FALLBACK racer=%s", int(racer_number))
            except (httpx.HTTPError, UnicodeError) as exc:
                if not parsed:
                    raise ProviderNotConfigured(f"選手の過去成績を取得できませんでした: {exc}") from exc
                cache_fallback = True
                logger.warning("RACER_HISTORY_CACHE_FALLBACK racer=%s error=%s", int(racer_number), type(exc).__name__)

            if raw is not None:
                try:
                    dialect = csv.Sniffer().sniff(raw[:4096], delimiters=",\\t;")
                    rows = list(csv.DictReader(io.StringIO(raw), dialect=dialect))
                except (csv.Error, StopIteration) as exc:
                    if not parsed:
                        raise ProviderNotConfigured("過去成績CSVの形式を読み取れませんでした。") from exc
                    rows = []
                    cache_fallback = True
                if not rows and not parsed:
                    raise ProviderNotConfigured("この選手の過去成績データがありません。")
                if rows:
                    keys = list(rows[0].keys())
                    def find_key(candidates):
                        return next((k for k in keys if k and k.strip().upper() in candidates), None)
                    date_key = find_key({"OPDT", "RACEDATE", "RACE_DATE", "DATE", "開催日"})
                    place_key = find_key({"FIXPLC", "FINISH", "FINISHPLACE", "RANK", "着順"})
                    venue_key = find_key({"RCOURSECD", "STADIUM", "VENUE", "VENUE_CODE", "場コード"})
                    lane_key = find_key({"TEINO", "LANE", "BOAT", "艇番"})
                    if not date_key or not place_key:
                        if not parsed:
                            raise ProviderNotConfigured("過去成績CSVの列名が想定と異なるため、安全に集計できません。")
                        rows = []
                        cache_fallback = True
                    if rows:
                        def parse_date(value):
                            digits = "".join(ch for ch in str(value or "") if ch.isdigit())
                            if len(digits) >= 8:
                                try:
                                    return datetime.strptime(digits[:8], "%Y%m%d").date()
                                except ValueError:
                                    return None
                            return None
                        fresh_rows = []
                        for row in rows:
                            d = parse_date(row.get(date_key))
                            place_raw = str(row.get(place_key) or "").strip()
                            try:
                                place = int(place_raw)
                            except ValueError:
                                place = None
                            valid_start = (place is not None and 1 <= place <= 6) or place_raw.upper() in {"S1", "S2", "F", "L1", "K1"}
                            if d and valid_start:
                                fresh_rows.append({
                                    "date": d, "place": place,
                                    "venue": str(row.get(venue_key) or "").strip() if venue_key else "",
                                    "lane": str(row.get(lane_key) or "").strip() if lane_key else "",
                                })
                        if not fresh_rows and not parsed:
                            raise ProviderNotConfigured("集計できる着順データがCSVにありません。")
                        if fresh_rows:
                            fresh_rows.sort(key=lambda x: x["date"], reverse=True)
                            self._save_history_rows(int(racer_number), fresh_rows)
                            stored = self._load_history_rows(int(racer_number))
                            merged = {
                                (row["date"], str(row.get("venue") or ""), str(row.get("lane") or ""), str(row.get("place") or "")): row
                                for row in [*stored, *fresh_rows]
                            }
                            parsed = sorted(merged.values(), key=lambda x: x["date"], reverse=True)
                        elif parsed:
                            cache_fallback = True
        result = aggregate_racer_history(parsed, int(racer_number), int(venue), race_date)
        if cache_fallback:
            result["note"] += " 外部データが一時取得できないため、保存済み履歴を使用しています。"
        self._racer_stats_cache[cache_key] = {"saved_at": datetime.now(ZoneInfo("Asia/Tokyo")), "data": result}
        return result


    @staticmethod
    def _normalize_result_row(row):
        normalized = {str(k or "").strip().lower().replace(" ", "").replace("_", ""): v for k, v in row.items()}
        def pick(*keys):
            for key in keys:
                if key in normalized and normalized[key] not in (None, ""):
                    return normalized[key]
            return None
        date_raw = pick("date", "racedate", "開催日", "日付")
        venue_raw = pick("stadium", "stadiumno", "stadiumnumber", "pid", "場コード", "競艇場", "場")
        lane_raw = pick("boat", "boatno", "boatnumber", "entrynumber", "entry", "lane", "course", "艇番", "枠番")
        rank_raw = pick("rank", "result", "place", "placenumber", "着順", "着")
        if not all((date_raw, lane_raw, rank_raw)):
            return None
        try:
            date_text = str(date_raw).replace("-", "").replace("/", "")[:8]
            if len(date_text) != 8:
                return None
            date_value = datetime.strptime(date_text, "%Y%m%d").date()
            lane = int(float(str(lane_raw).replace("号艇", "")))
        except (TypeError, ValueError):
            return None
        rank_text = str(rank_raw).strip()
        try:
            rank = int(float(rank_text))
        except ValueError:
            rank = rank_text.upper()
        try:
            venue_no = int(float(str(venue_raw))) if venue_raw is not None else None
        except ValueError:
            venue_no = None
        return {"date": date_value, "venue": venue_no, "lane": lane, "rank": rank}

    async def _get_racer_statistics_legacy(self, venue: str, race_no: int):
        """Compute historical rates from each entered racer's result CSV; cache once per JST day."""
        stadium_no = int(venue)
        race, _ = await self._load(venue, race_no)
        today = datetime.now(ZoneInfo("Asia/Tokyo")).date()
        cutoff = today - timedelta(days=183)
        output = []
        for boat in race.boats:
            regno = boat.racer_number
            if not regno:
                output.append({"boat": boat.boat, "name": boat.racer, "available": False, "reason": "選手登録番号がありません"})
                continue
            cache_key = (today.isoformat(), int(regno))
            if cache_key not in self._racer_stats_cache:
                url = f"https://boatrace-db.jp/api/racer/{int(regno)}/results/"
                try:
                    async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True) as client:
                        response = await client.get(url, headers={"User-Agent": "BOAT-AI-RIDE-SIDE/1.0"})
                        response.raise_for_status()
                    text_data = response.content.decode("utf-8-sig", errors="replace")
                    rows = list(csv.DictReader(io.StringIO(text_data)))
                    parsed = [item for row in rows if (item := self._normalize_result_row(row))]
                    self._racer_stats_cache[cache_key] = parsed
                except (httpx.HTTPError, UnicodeError, csv.Error) as exc:
                    self._racer_stats_cache[cache_key] = None
                    output.append({"boat": boat.boat, "name": boat.racer, "available": False, "reason": f"過去成績を取得できません: {exc}"})
                    continue
            rows = self._racer_stats_cache[cache_key]
            if rows is None or not rows:
                output.append({"boat": boat.boat, "name": boat.racer, "available": False, "reason": "過去成績CSVの形式を確認できません"})
                continue
            rows.sort(key=lambda item: item["date"], reverse=True)
            eligible = [item for item in rows if item["rank"] in range(1, 7) or item["rank"] in {"F", "L1", "K1", "S1", "S2"}]
            recent10 = eligible[:10]
            recent6m = [item for item in eligible if item["date"] >= cutoff]
            local = [item for item in eligible if item["venue"] == stadium_no]
            lane_rows = [item for item in eligible if item["lane"] == boat.boat]
            def rates(items):
                # Match the provider's denominator: 1-6着 and F/L1/K1/S1/S2.
                valid = [item for item in items if item["rank"] in range(1, 7) or item["rank"] in {"F", "L1", "K1", "S1", "S2"}]
                n = len(valid)
                if not n:
                    return {"starts": 0, "win": None, "top2": None, "top3": None}
                first = sum(x["rank"] == 1 for x in valid)
                second = sum(x["rank"] == 2 for x in valid)
                third = sum(x["rank"] == 3 for x in valid)
                return {"starts": n, "win": round(first/n*100, 1), "top2": round((first+second)/n*100, 1), "top3": round((first+second+third)/n*100, 1)}
            output.append({
                "boat": boat.boat, "name": boat.racer, "racer_number": int(regno), "available": True,
                "recent10": rates(recent10), "recent6m": rates(recent6m),
                "local": rates(local), "lane": rates(lane_rows),
                "data_as_of": max(item["date"] for item in rows).isoformat()
            })
        return {
            "venue": stadium_no, "race_no": race_no, "data": output,
            "source": "艇愛ボートレースDB", "source_url": "https://boatrace-db.jp/",
            "warning": "過去成績は日次更新です。公式発表と照合してください。取得できない選手は数値を表示しません。"
        }

    def get_meeting_results(self, venue: int, race_date: str, racer_numbers: list[int], days: int = 7):
        """Return verified same-venue race starts from imported official K files.

        Dates are shown explicitly instead of guessing BOATERS day labels, because
        the K-file archive does not carry a meeting/session identifier.
        """
        if not self._db_available:
            return {"available": False, "racers": {}, "source": "BOAT RACE公式Kファイル",
                    "note": "履歴データベースが利用できません。"}
        try:
            target = datetime.strptime(str(race_date).replace("-", ""), "%Y%m%d").date()
            start = target - timedelta(days=max(1, min(int(days), 7)) - 1)
            ids = sorted({int(value) for value in racer_numbers if 1 <= int(value) <= 99999})
            if not ids:
                return {"available": False, "racers": {}, "source": "BOAT RACE公式Kファイル",
                        "note": "選手登録番号が取得できません。"}
            venue_text = str(int(venue))
            venue_codes = sorted({venue_text, venue_text.zfill(2)})
            id_marks = ",".join("?" for _ in ids)
            venue_marks = ",".join("?" for _ in venue_codes)
            sql = f"""
                SELECT race_date, race_no, racer_number, finish, course_no, start_timing
                FROM official_k_results
                WHERE venue_code IN ({venue_marks})
                  AND racer_number IN ({id_marks})
                  AND race_date>=? AND race_date<=?
                ORDER BY race_date, race_no, racer_number
            """
            # official_k_results.race_date is stored as YYYYMMDD (not ISO YYYY-MM-DD).
            with self._db_connect() as db:
                rows = db.execute(sql, (*venue_codes, *ids, start.strftime("%Y%m%d"),
                                        target.strftime("%Y%m%d"))).fetchall()
            output = {str(number): [] for number in ids}
            for row in rows:
                date_value, race_no, racer_number, finish, course_no, start_timing = row
                key = str(int(racer_number))
                if key not in output:
                    continue
                output[key].append({
                    "date": str(date_value),
                    "race_no": int(race_no) if race_no is not None else None,
                    "finish": str(finish or "").strip() or None,
                    "course": int(course_no) if course_no is not None else None,
                    "start_timing": str(start_timing or "").strip() or None,
                })
            count = sum(len(items) for items in output.values())
            return {
                "available": count > 0,
                "period_start": start.strftime("%Y-%m-%d"),
                "period_end": target.strftime("%Y-%m-%d"),
                "racers": output,
                "source": "BOAT RACE公式Kファイル",
                "records": count,
                "note": "同一競艇場・対象日を含む直近7日間の公式Kファイル取込済み実績です。開催節の初日・2日目は推定せず、実際の日付で表示します。実戦STは展示STではありません。"
            }
        except (sqlite3.Error, TypeError, ValueError) as exc:
            logger.warning("MEETING_RESULTS_UNAVAILABLE venue=%s error=%s", venue, type(exc).__name__)
            return {"available": False, "racers": {}, "source": "BOAT RACE公式Kファイル",
                    "note": "公式Kファイルの節間データを取得できませんでした。"}

    async def get_race_statistics(self, venue: str, race_no: int):
        race, _ = await self._load(venue, race_no)
        today = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
        results = []
        for boat in race.boats:
            if not boat.racer_number:
                results.append({"boat": boat.boat, "racer": boat.racer, "available": False, "reason": "登録番号が未取得"})
                continue
            try:
                stats = await self.get_racer_statistics(boat.racer_number, int(venue), today)
                results.append({"boat": boat.boat, "racer": boat.racer, "available": True, **stats})
            except ProviderNotConfigured as exc:
                results.append({"boat": boat.boat, "racer": boat.racer, "available": False, "reason": str(exc)})
        return {"venue": int(venue), "race_no": race_no, "date": today, "racers": results, "source": "艇愛ボートレースDB", "source_url": "https://boatrace-db.jp/"}

    async def get_race(self, venue: str, race_no: int) -> Race:
        race, _ = await self._load(venue, race_no)
        return race

    async def _load_boaters_entry_stats(self, venue: str, race_no: int, race_date: str | None = None, racer_names=None):
        """Fetch BOATERS race-detail page and extract six boats' published rates."""
        self._boaters_entry_stats_diagnostics = {
            "url": None, "http_status": None, "final_url": None,
            "html_length": 0, "contains_racer_names": [],
            "parser_rows": 0, "parsed_boats": 0, "error": None,
        }
        try:
            if getattr(self, "_boaters_entry_stats_blocked", False):
                self._boaters_entry_stats_diagnostics["error"] = "previous_http_403"
                return {}
            stadium_no = int(venue)
            slug = BOATERS_SLUGS.get(stadium_no)
            if not slug:
                self._boaters_entry_stats_diagnostics["error"] = "unknown_venue"
                return {}
            selected_date = race_date or datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
            selected_date = selected_date.replace("-", "")
            if not re.fullmatch(r"\d{8}", selected_date):
                self._boaters_entry_stats_diagnostics["error"] = "invalid_date"
                return {}
            date_label = f"{selected_date[:4]}-{selected_date[4:6]}-{selected_date[6:]}"
            url = f"https://boaters-boatrace.com/race/{slug}/{date_label}/{int(race_no)}R/race-detail"
            self._boaters_entry_stats_diagnostics["url"] = url
            async with httpx.AsyncClient(timeout=min(self.timeout, 15.0), follow_redirects=True,
                                          headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"}) as client:
                response = await client.get(url)
                self._boaters_entry_stats_diagnostics.update({
                    "http_status": response.status_code,
                    "final_url": str(response.url),
                    "html_length": len(response.text),
                })
                if response.status_code == 403:
                    self._boaters_entry_stats_blocked = True
                response.raise_for_status()
            status["http_ok"] += 1
            parser = _BoatersTableParser()
            parser.feed(response.text)
            self._boaters_entry_stats_diagnostics["parser_rows"] = len(parser.rows)
            names = [str(name or "").strip() for name in (racer_names or [])]
            page_text = " ".join(parser.text_parts)
            self._boaters_entry_stats_diagnostics["contains_racer_names"] = [
                bool(name and name in page_text) for name in names
            ]
            stats = parser.entry_statistics(racer_names)
            self._boaters_entry_stats_diagnostics["parsed_boats"] = len(stats)
            return stats
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            self._boaters_entry_stats_diagnostics["error"] = type(exc).__name__
            logger.warning("BOATERS_ENTRY_STATS_UNAVAILABLE venue=%s race=%s error=%s",
                           venue, race_no, type(exc).__name__)
            return {}

    async def _load_official_entry_stats(self, venue: str, race_no: int, race_date: str | None = None):
        """Fetch official BOAT RACE racelist and extract national/local/motor/boat rates."""
        diagnostics = {
            "url": None, "http_status": None, "final_url": None,
            "html_length": 0, "table_rows": 0, "parsed_boats": 0,
            "error": None, "source": "BOAT RACE公式 出走表",
        }
        try:
            stadium_no = int(venue)
            if stadium_no not in range(1, 25):
                diagnostics["error"] = "unknown_venue"
                return {}, diagnostics
            selected_date = (race_date or datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")).replace("-", "")
            if not re.fullmatch(r"\d{8}", selected_date):
                diagnostics["error"] = "invalid_date"
                return {}, diagnostics
            url = (
                "https://www.boatrace.jp/owpc/pc/race/racelist"
                f"?hd={selected_date}&jcd={stadium_no:02d}&rno={int(race_no)}"
            )
            diagnostics["url"] = url
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "ja,en-US;q=0.8,en;q=0.6",
                "Referer": "https://www.boatrace.jp/owpc/pc/",
            }
            async with httpx.AsyncClient(timeout=min(self.timeout, 20.0), follow_redirects=True, headers=headers) as client:
                response = await client.get(url)
                diagnostics.update({
                    "http_status": response.status_code,
                    "final_url": str(response.url),
                    "html_length": len(response.text),
                })
                response.raise_for_status()
            parser = _BoatersTableParser()
            parser.feed(response.text)
            diagnostics["table_rows"] = len(parser.rows)
            stats = parser.official_entry_statistics()
            diagnostics["parsed_boats"] = len(stats)
            return stats, diagnostics
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            diagnostics["error"] = type(exc).__name__
            logger.warning(
                "OFFICIAL_ENTRY_STATS_UNAVAILABLE venue=%s race=%s error=%s",
                venue, race_no, type(exc).__name__,
            )
            return {}, diagnostics

    async def _load_official_preview(self, venue: str, race_no: int, race_date: str | None = None, racer_names=None):
        """Fetch official BOAT RACE beforeinfo as the primary live exhibition fallback."""
        try:
            stadium_no = int(venue)
            selected_date = race_date or datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
            if not re.fullmatch(r"\d{8}", selected_date) or not 1 <= stadium_no <= 24:
                return {}
            url = (
                "https://www.boatrace.jp/owpc/pc/race/beforeinfo"
                f"?rno={int(race_no)}&jcd={stadium_no:02d}&hd={selected_date}"
            )
            async with httpx.AsyncClient(
                timeout=min(self.timeout, 8.0), follow_redirects=True,
                headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Version/17.0 Mobile/15E148 Safari/604.1"}
            ) as client:
                response = await client.get(url)
                response.raise_for_status()
            parser = _BoatersTableParser()
            parser.feed(response.text)
            parsed = parser.preview_fields(racer_names=racer_names)
            exhibition_count = sum(1 for item in parsed.values() if item.get("exhibition_time") is not None)
            st_count = sum(1 for item in parsed.values() if item.get("start_timing") is not None)
            course_count = sum(1 for item in parsed.values() if item.get("course_number") is not None)
            logger.info(
                "OFFICIAL_PREVIEW_PARSED date=%s venue=%s race=%s exhibition_boats=%s st_boats=%s course_boats=%s",
                selected_date, venue, race_no, exhibition_count, st_count, course_count,
            )
            return parsed if exhibition_count or st_count or course_count else {}
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            logger.warning("OFFICIAL_PREVIEW_UNAVAILABLE venue=%s race=%s error=%s",
                           venue, race_no, type(exc).__name__)
            return {}

    async def _load_boaters_preview(self, venue: str, race_no: int, race_date: str | None = None, racer_names=None):
        """Fallback for live preview fields when the public JSON feed is incomplete."""
        status = getattr(self, "_boaters_preview_fetch_status", None)
        if not isinstance(status, dict):
            status = {
                "attempted": 0, "http_ok": 0, "parsed": 0, "st_complete_races": 0,
                "st_partial_races": 0, "st_missing_races": 0, "not_published": 0,
                "blocked_403": 0, "failed": 0, "last_attempt_at": None,
                "last_success_at": None, "last_error": None,
            }
            self._boaters_preview_fetch_status = status
        try:
            retry_until = float(getattr(self, "_boaters_preview_retry_until", 0.0) or 0.0)
            if monotonic() < retry_until:
                return {}
            stadium_no = int(venue)
            slug = BOATERS_SLUGS.get(stadium_no)
            if not slug:
                return {}
            selected_date = race_date or datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
            if not re.fullmatch(r"\d{8}", selected_date):
                return {}
            attempt_key = f"{selected_date}:{stadium_no}:{int(race_no)}"
            now_mono = monotonic()
            attempts = getattr(self, "_boaters_preview_last_attempts", None)
            if not isinstance(attempts, dict):
                attempts = {}
                self._boaters_preview_last_attempts = attempts
            last_attempt = float(attempts.get(attempt_key) or 0.0)
            if now_mono - last_attempt < 300.0:
                return {}
            attempts[attempt_key] = now_mono
            if len(attempts) > 1200:
                self._boaters_preview_last_attempts = {
                    key: value for key, value in attempts.items()
                    if now_mono - float(value or 0.0) < 900.0
                }
            date_label = f"{selected_date[:4]}-{selected_date[4:6]}-{selected_date[6:]}"
            url = f"https://boaters-boatrace.com/race/{slug}/{date_label}/{int(race_no)}R/last-minute"
            status["attempted"] += 1
            status["last_attempt_at"] = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
            async with httpx.AsyncClient(timeout=min(self.timeout, 10.0), follow_redirects=True,
                                          headers={"User-Agent": "Mozilla/5.0 KRESTIVA-AI"}) as client:
                response = await client.get(url)
                if response.status_code == 404:
                    status["not_published"] += 1
                    status["last_error"] = "HTTP 404: preview not published"
                    logger.info(
                        "BOATERS_PREVIEW_NOT_PUBLISHED date=%s venue=%s race=%s",
                        selected_date, venue, race_no,
                    )
                    return {}
                if response.status_code == 403:
                    # Temporary per-process cooldown, not a permanent circuit breaker.
                    # BOATERS can become available again later in the same meeting.
                    self._boaters_preview_retry_until = monotonic() + 600.0
                    status["blocked_403"] += 1
                    status["last_error"] = "HTTP 403: 10-minute cooldown"
                    logger.warning(
                        "BOATERS_PREVIEW_HTTP_403_COOLDOWN venue=%s race=%s retry_seconds=600",
                        venue, race_no,
                    )
                response.raise_for_status()
            parser = _BoatersTableParser()
            parser.feed(response.text)
            parsed = parser.preview_fields(racer_names=racer_names)
            st_count = sum(1 for item in parsed.values() if item.get("start_timing") is not None)
            exhibition_count = sum(1 for item in parsed.values() if item.get("exhibition_time") is not None)
            status["parsed"] += 1
            if st_count == 6:
                status["st_complete_races"] += 1
                status["last_success_at"] = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
                status["last_error"] = None
            elif st_count:
                status["st_partial_races"] += 1
                status["last_error"] = f"ST partial: {st_count}/6"
            else:
                status["st_missing_races"] += 1
                status["last_error"] = "ST values not found in parsed preview"
            logger.info(
                "BOATERS_PREVIEW_PARSED date=%s venue=%s race=%s st_boats=%s exhibition_boats=%s",
                selected_date, venue, race_no, st_count, exhibition_count,
            )
            return parsed
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            status["failed"] += 1
            status["last_error"] = f"{type(exc).__name__}: {str(exc)[:140]}"
            logger.warning("BOATERS_PREVIEW_UNAVAILABLE venue=%s race=%s error=%s",
                           venue, race_no, type(exc).__name__)
            return {}

    async def get_race_bundle(
        self, venue: str, race_no: int, race_date: str | None = None,
        force_refresh: bool = False,
    ):
        bundle_started = monotonic()
        race, trifecta_odds = await self._load(
            venue, race_no, race_date=race_date, force_refresh=force_refresh
        )
        # Prefer structured feed values, but fill individual missing preview fields
        # from BOATERS. A partially populated preview object must not suppress ST fallback.
        # BOATERS HTTP 403 is handled by a finite cooldown in _load_boaters_preview.
        raw_feed_preview = {}
        race_payload = {}
        try:
            race_payload = (
                self._payload["programs"]["stadiums"][str(int(venue))]
                ["races"][str(int(race_no))]
            )
            raw_feed_preview = race_payload.get("preview") or {}
        except (KeyError, TypeError, ValueError):
            pass
        # A completed race still has a valid entry sheet in the daily/archive
        # feed. Do not depend on BOATERS last-minute pages after the race closes;
        # those pages may disappear or return 403. Keep official entry metrics,
        # and leave preview-only fields empty when the feed has no saved values.
        race_finished = bool(race_payload.get("result"))
        feed_stats_complete = all(any(value is not None for value in (
            boat.national_top2_rate, boat.national_top3_rate,
            boat.local_top2_rate, boat.local_top3_rate,
            boat.motor_top2_rate, boat.motor_top3_rate,
            boat.boat_top2_rate, boat.boat_top3_rate,
        )) for boat in race.boats)
        # The public JSON feed often contains wind/weather or exhibition data while
        # leaving preview.racers.start_timing empty. Test the six parsed boats, not
        # whether the preview object merely exists.
        preview_needs_fallback = (
            not race_finished and (
                not raw_feed_preview
                or any(
                    boat.exhibition_time is None or boat.start_timing is None
                    for boat in race.boats
                )
            )
        )
        preview_request = (
            asyncio.gather(
                self._load_official_preview(venue, race_no, race_date, [boat.racer for boat in race.boats]),
                self._load_boaters_preview(venue, race_no, race_date, [boat.racer for boat in race.boats]),
                return_exceptions=True,
            )
            if preview_needs_fallback
            else asyncio.sleep(0, result=({}, {}))
        )
        entry_stats_request = (
            self._load_boaters_entry_stats(venue, race_no, race_date, [boat.racer for boat in race.boats])
            if not race_finished and not feed_stats_complete and not getattr(self, "_boaters_entry_stats_blocked", False)
            else asyncio.sleep(0, result={})
        )
        preview_sources, boaters_entry_stats = await asyncio.gather(
            preview_request, entry_stats_request, return_exceptions=True
        )
        official_preview, boaters_racers = ({}, {})
        if isinstance(preview_sources, Exception):
            logger.warning("PREVIEW_SOURCES_FAILED venue=%s race=%s error=%s",
                           venue, race_no, type(preview_sources).__name__)
        elif isinstance(preview_sources, (tuple, list)) and len(preview_sources) == 2:
            official_preview, boaters_racers = preview_sources
        if isinstance(official_preview, Exception):
            logger.warning("OFFICIAL_PREVIEW_FAILED venue=%s race=%s error=%s",
                           venue, race_no, type(official_preview).__name__)
            official_preview = {}
        if isinstance(boaters_racers, Exception):
            logger.warning("BOATERS_PREVIEW_FAILED venue=%s race=%s error=%s",
                           venue, race_no, type(boaters_racers).__name__)
            boaters_racers = {}
        if not isinstance(official_preview, dict):
            official_preview = {}
        if not isinstance(boaters_racers, dict):
            boaters_racers = {}
        # Keep per-field provenance before merging; never infer source from the merged values.
        official_html_preview = official_preview if isinstance(official_preview, dict) else {}
        boaters_fallback_preview = boaters_racers if isinstance(boaters_racers, dict) else {}
        # Official BOAT RACE HTML values have priority; BOATERS fills only missing fields.
        combined_preview = {}
        for lane in set(official_html_preview) | set(boaters_fallback_preview):
            combined_preview[str(lane)] = {
                **(boaters_fallback_preview.get(str(lane)) or {}),
                **(official_html_preview.get(str(lane)) or {}),
            }
        boaters_racers = combined_preview
        if isinstance(boaters_entry_stats, Exception):
            logger.warning("BOATERS_ENTRY_STATS_FAILED venue=%s race=%s error=%s",
                           venue, race_no, type(boaters_entry_stats).__name__)
            boaters_entry_stats = {}

        # Record first-observed publication evidence for official feed vs BOATERS.
        # This is diagnostic only: it does not change source priority or save rules.
        def preview_counts(items):
            values = list((items or {}).values()) if isinstance(items, dict) else []
            return {
                "exhibition": sum(1 for item in values if isinstance(item, dict) and item.get("exhibition_time") not in (None, "")),
                "st": sum(1 for item in values if isinstance(item, dict) and item.get("start_timing") not in (None, "")),
                "course": sum(1 for item in values if isinstance(item, dict) and item.get("course_number") not in (None, "")),
            }
        official_counts = preview_counts(raw_feed_preview.get("racers") or {})
        boaters_counts = preview_counts(boaters_racers)
        observation_state = getattr(self, "_preview_observation_state", None)
        if not isinstance(observation_state, dict):
            observation_state = self._preview_observation_state = {}
        observation_key = f"{race_date or datetime.now(ZoneInfo('Asia/Tokyo')).strftime('%Y%m%d')}:{int(venue)}:{int(race_no)}"
        observed_at = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
        state = observation_state.setdefault(observation_key, set())
        for source_name, counts in (("official_feed", official_counts), ("boaters", boaters_counts)):
            for field_name, count in counts.items():
                marker = f"{source_name}:{field_name}:first_nonzero"
                if count > 0 and marker not in state:
                    state.add(marker)
                    logger.info(
                        "PREVIEW_SOURCE_FIRST_SEEN date=%s venue=%s race=%s source=%s field=%s boats=%s observed_at=%s elapsed_ms=%s",
                        observation_key.split(":")[0], venue, race_no, source_name, field_name,
                        count, observed_at, round((monotonic() - bundle_started) * 1000),
                    )
                complete_marker = f"{source_name}:{field_name}:six"
                if count == 6 and complete_marker not in state:
                    state.add(complete_marker)
                    logger.info(
                        "PREVIEW_SOURCE_SIX_BOATS date=%s venue=%s race=%s source=%s field=%s observed_at=%s elapsed_ms=%s",
                        observation_key.split(":")[0], venue, race_no, source_name, field_name,
                        observed_at, round((monotonic() - bundle_started) * 1000),
                    )
        entry_stats_source = "Boatrace Open API（公式出走表データ由来）" if race_finished else "BOATERS 出走表"
        entry_stats_diagnostics = getattr(self, "_boaters_entry_stats_diagnostics", {})
        if not boaters_entry_stats:
            # The already-loaded Open API JSON feed carries official-source
            # national/local/motor/boat 2連率 and 3連率 fields. Prefer these
            # structured fields before attempting another blocked HTML request.
            feed_stats = {}
            for boat in race.boats:
                values = {
                    "national_top2_rate": boat.national_top2_rate,
                    "national_top3_rate": boat.national_top3_rate,
                    "local_top2_rate": boat.local_top2_rate,
                    "local_top3_rate": boat.local_top3_rate,
                    "motor_top2_rate": boat.motor_top2_rate,
                    "motor_top3_rate": boat.motor_top3_rate,
                    "boat_top2_rate": boat.boat_top2_rate,
                    "boat_top3_rate": boat.boat_top3_rate,
                }
                if any(value is not None for value in values.values()):
                    feed_stats[str(boat.boat)] = values
            if len(feed_stats) == 6:
                boaters_entry_stats = feed_stats
                entry_stats_source = "Boatrace Open API（公式出走表データ由来）"
                entry_stats_diagnostics = {
                    "boaters": entry_stats_diagnostics,
                    "official_html": "HTTP 403のため未使用",
                    "structured_feed": {"parsed_boats": len(feed_stats)},
                }
            else:
                official_stats, official_diagnostics = await self._load_official_entry_stats(
                    venue, race_no, race_date
                )
                if official_stats:
                    boaters_entry_stats = official_stats
                    entry_stats_source = "BOAT RACE公式 出走表"
                entry_stats_diagnostics = {
                    "boaters": entry_stats_diagnostics,
                    "official": official_diagnostics,
                    "structured_feed": {"parsed_boats": len(feed_stats)},
                }
        for boat in race.boats:
            entry_stats = boaters_entry_stats.get(str(boat.boat), {})
            for key, value in entry_stats.items():
                setattr(boat, key, value)
            # BOATERS is the preferred source for equipment 2連率 when present.
            if entry_stats.get("motor_top2_rate") is not None:
                boat.motor_win_rate = entry_stats["motor_top2_rate"]
            if entry_stats.get("boat_top2_rate") is not None:
                boat.boat_win_rate = entry_stats["boat_top2_rate"]
            fallback = boaters_racers.get(str(boat.boat), {})
            if boat.exhibition_time is None:
                boat.exhibition_time = fallback.get("exhibition_time")
            if boat.start_timing is None:
                boat.start_timing = fallback.get("start_timing")
            # Only an actual published entry course (1..6) is usable.
            # Treat 0/out-of-range feed values as unknown so a valid official
            # fallback can fill them; never infer from the lane/boat number.
            try:
                current_course = int(boat.course_number) if boat.course_number is not None else None
            except (TypeError, ValueError):
                current_course = None
            if current_course not in range(1, 7):
                boat.course_number = None
            if boat.course_number is None:
                try:
                    fallback_course = int(fallback.get("course_number"))
                except (TypeError, ValueError):
                    fallback_course = None
                if fallback_course in range(1, 7):
                    boat.course_number = fallback_course
            if boat.weight is None:
                boat.weight = fallback.get("weight")
            if boat.tilt_adjustment is None:
                boat.tilt_adjustment = fallback.get("tilt_adjustment")

        # Attach official course-by-course stats after the entry course is known.
        # Profiles are cached for 24 hours and requests are limited to two at a time.
        async def enrich_entry_course(boat):
            if not boat.racer_number or not boat.course_number:
                return
            try:
                profile = await self.get_official_racer_profile(boat.racer_number)
                course = (profile.get("course") or {}).get(str(boat.course_number)) or {}
                def as_number(value):
                    try:
                        return float(str(value).replace("%", "").strip())
                    except (TypeError, ValueError):
                        return None
                boat.entry_course_top3_rate = as_number(course.get("top3_rate"))
                boat.entry_course_average_st = as_number(course.get("average_st"))
                boat.entry_course_start_order = as_number(course.get("start_order"))
            except Exception as exc:
                logger.info("RACER_COURSE_PROFILE_UNAVAILABLE racer=%s error=%s",
                            boat.racer_number, type(exc).__name__)

        # Apply a warm 24-hour profile cache immediately; fetch missing profiles
        # in the background so the live six-boat response remains fast on mobile.
        # The next race request can then use the newly cached official course stats.
        def apply_cached_or_warm_course_profile(boat):
            if not boat.racer_number:
                logger.info("RACER_COURSE_PROFILE_SKIP_NO_RACER boat=%s", boat.boat)
                return
            if not boat.course_number:
                logger.info(
                    "RACER_COURSE_PROFILE_SKIP_NO_ENTRY_COURSE racer=%s boat=%s",
                    boat.racer_number, boat.boat,
                )
                return
            number = int(boat.racer_number)
            logger.info(
                "RACER_COURSE_PROFILE_CHECK racer=%s boat=%s entry_course=%s",
                number, boat.boat, boat.course_number,
            )
            cached = self._official_racer_profile_cache.get(number)
            if cached and (datetime.now(ZoneInfo("Asia/Tokyo")) - cached["saved_at"]).total_seconds() < 86400:
                profile = cached["data"]
                course = (profile.get("course") or {}).get(str(boat.course_number)) or {}
                def as_number(value):
                    try:
                        return float(str(value).replace("%", "").strip())
                    except (TypeError, ValueError):
                        return None
                boat.entry_course_top3_rate = as_number(course.get("top3_rate"))
                boat.entry_course_average_st = as_number(course.get("average_st"))
                boat.entry_course_start_order = as_number(course.get("start_order"))
                return
            pending = getattr(self, "_official_profile_warm_tasks", None)
            if pending is None:
                pending = self._official_profile_warm_tasks = set()
            if number in pending:
                return
            pending.add(number)
            task = asyncio.create_task(self.get_official_racer_profile(number))
            def finish_profile_warm(done, racer=number):
                pending.discard(racer)
                try:
                    done.result()
                except Exception as exc:
                    logger.info("RACER_COURSE_PROFILE_WARM_FAILED racer=%s error=%s",
                                racer, type(exc).__name__)
            task.add_done_callback(finish_profile_warm)

        for boat in race.boats:
            apply_cached_or_warm_course_profile(boat)

        preview = {}
        fallback_preview_available = any(
            boat.exhibition_time is not None
            or boat.start_timing is not None
            or boat.course_number is not None
            for boat in race.boats
        )
        feed_preview_available = any(
            isinstance(preview_entry, dict) and any(
                preview_entry.get(field) not in (None, "")
                for field in ("exhibition_time", "start_timing", "course_number")
            )
            for preview_entry in (raw_feed_preview.get("racers") or {}).values()
        )
        closed_at = None
        try:
            race_payload = (
                self._payload["programs"]["stadiums"][str(int(venue))]["races"][str(int(race_no))]
            )
            closed_at = race_payload.get("closed_at")
            raw_preview = race_payload.get("preview") or {}
            wind_direction = raw_preview.get("wind_direction_number")
            weather_number = raw_preview.get("weather_number")
            wind_labels = {
                1:"北",2:"北北東",3:"北東",4:"東北東",5:"東",6:"東南東",
                7:"南東",8:"南南東",9:"南",10:"南南西",11:"南西",
                12:"西南西",13:"西",14:"西北西",15:"北西",16:"北北西",17:"無風"
            }
            weather_labels = {1:"晴",2:"曇り",3:"雨",4:"雪",5:"霧",6:"台風",99:"その他"}
            merged_preview_racers = dict(raw_preview.get("racers") or {})
            for boat in race.boats:
                lane = str(boat.boat)
                merged_preview_racers[lane] = {
                    **(merged_preview_racers.get(lane) or {}),
                    "exhibition_time": boat.exhibition_time,
                    "start_timing": boat.start_timing,
                    "course_number": boat.course_number,
                    "weight": boat.weight,
                    "tilt_adjustment": boat.tilt_adjustment,
                }
            preview = {
                "available": feed_preview_available or fallback_preview_available,
                "date": raw_preview.get("date"),
                "wind_speed": raw_preview.get("wind_speed"),
                "wind_direction_number": wind_direction,
                "wind_direction": wind_labels.get(wind_direction, "—"),
                "wave_height": raw_preview.get("wave_height"),
                "weather_number": weather_number,
                "weather": weather_labels.get(weather_number, "—"),
                "air_temperature": raw_preview.get("air_temperature"),
                "water_temperature": raw_preview.get("water_temperature"),
                "racers": merged_preview_racers,
                "field_sources": {
                    str(boat.boat): {
                        field: (
                            "Boatrace Open API（非公式公開フィード）" if (raw_feed_preview.get("racers") or {}).get(str(boat.boat), {}).get(field) not in (None, "")
                            else "BOAT RACE公式サイト" if (official_html_preview.get(str(boat.boat)) or {}).get(field) not in (None, "")
                            else "BOATERS" if (boaters_fallback_preview.get(str(boat.boat)) or {}).get(field) not in (None, "")
                            else "未取得"
                        )
                        for field in ("exhibition_time", "start_timing", "course_number")
                    }
                    for boat in race.boats
                },
                "source": "項目別取得元を表示",
                "note": ("BOATERSの直前情報を補完取得しました。値がない項目は未取得のまま表示します。 " if fallback_preview_available else "") + "直前情報は展示の進入・STです。本番の進入・STとは異なります。"
            }
        except (KeyError, TypeError, ValueError):
            preview = {"available": False, "note": "直前情報はまだ公開されていません。"}

        # The UI renders the six-boat preview table only when preview.available is true.
        # BOATERS fallback values live on race.boats, so expose their availability here too.
        boaters_preview_available = any(
            boat.exhibition_time is not None or boat.start_timing is not None
            or boat.course_number is not None
            for boat in race.boats
        )
        if boaters_preview_available:
            preview["available"] = True
            preview["source"] = "項目別取得元を表示"
            preview["note"] = "展示タイム・展示ST・進入の取得元は項目別に表示します。取得できない項目は未取得です。"
        return {
            "race": race.model_dump(),
            "boaters_entry_stats": {"available_boats": len(boaters_entry_stats), "data": boaters_entry_stats, "source": entry_stats_source, "available": len(boaters_entry_stats) > 0, "diagnostics": entry_stats_diagnostics},
            "closed_at": closed_at,
            "preview": preview,
            "trifecta_odds": trifecta_odds,
            "odds_available": bool(trifecta_odds),
            "source": "Boatrace Open API (unofficial)",
            "race_finished": race_finished,
            "entry_data_mode": "completed_race_archive" if race_finished else "live_race",
            "warning": "終了済みレースは保存済み出走表を優先し、展示・STなど保存されていない直前情報は未取得として扱います。約10分間隔の更新で遅延・欠損の可能性があります。締切前に公式情報と照合してください。",
        }