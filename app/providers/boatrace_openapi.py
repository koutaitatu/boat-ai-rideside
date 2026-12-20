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
        if tag == "tr":
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []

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
            text_parts = [
                str(part).strip().upper().translate(str.maketrans("０１２３４５６７８９", "0123456789"))
                for part in self.text_parts
            ]
            st_header = next((i for i, part in enumerate(text_parts) if part == "ST"), None)
            if st_header is not None:
                st_tokens = []
                for part in text_parts[st_header + 1:]:
                    token = part.replace(" ", "")
                    if re.fullmatch(r"(?:F?\.[0-9]{1,2}|F[0-9]{1,2})", token):
                        st_tokens.append(token)
                        if len(st_tokens) == 6:
                            break
                if len(st_tokens) == 6:
                    for lane, token in enumerate(st_tokens, 1):
                        value = start_value(token)
                        if value is not None:
                            result[str(lane)]["start_timing"] = value

        for header_index, row in enumerate(self.rows):
            labels = [str(cell).strip() for cell in row]
            normalized_labels = [str(label).strip().replace(" ", "").replace("　", "").upper() for label in labels]
            lane_index = next((i for i, label in enumerate(normalized_labels)
                               if "枠" in label or "艇番" in label or label == "艇"), None)
            st_index = next((i for i, label in enumerate(normalized_labels)
                             if label == "ST" or label.endswith("ST") or "スタート" in label), None)
            if lane_index is None or st_index is None:
                continue
            for data_row in self.rows[header_index + 1:]:
                if max(lane_index, st_index) >= len(data_row):
                    continue
                lane = lane_number(data_row[lane_index])
                if lane is None:
                    continue
                value = start_value(data_row[st_index])
                if value is not None:
                    result[str(lane)]["start_timing"] = value
            break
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




def parse_race_payload(payload: dict, stadium_no: int, race_no: int):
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

    race = Race(venue=str(stadium_no), race_no=race_no, boats=boats)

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
        self._racer_stats_cache = {}
        self._official_racer_profile_cache = {}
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
        if self._database_url:
            try:
                from psycopg_pool import ConnectionPool
                url = self._database_url
                if "sslmode=" not in url:
                    url += ("&" if "?" in url else "?") + "sslmode=require"
                # Reuse warm connections instead of opening a new TLS/Postgres
                # connection for every API request and background task.
                self._db_pool = ConnectionPool(
                    conninfo=url, min_size=1, max_size=6, timeout=5,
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


    def _init_history_db(self):
        """Initialize persistent PostgreSQL storage when DATABASE_URL is configured; otherwise SQLite fallback."""
        self._db_available = False
        try:
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
            with self._db_connect() as db:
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
                db.execute("""CREATE TABLE IF NOT EXISTS model_race_predictions (
                    race_date TEXT NOT NULL, venue_code TEXT NOT NULL, race_no INTEGER NOT NULL,
                    model_key TEXT NOT NULL, heads_json TEXT NOT NULL DEFAULT '[]',
                    ranking_json TEXT NOT NULL DEFAULT '[]', tickets_json TEXT NOT NULL DEFAULT '[]',
                    combined_odds REAL, source_label TEXT NOT NULL DEFAULT '',
                    saved_at TEXT NOT NULL,
                    PRIMARY KEY (race_date, venue_code, race_no, model_key)
                )""")
                db.execute("CREATE INDEX IF NOT EXISTS idx_model_race_predictions_date ON model_race_predictions(race_date, model_key, venue_code)")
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
                if self._db_backend == "PostgreSQL":
                    db.execute("ALTER TABLE fund_records ADD COLUMN IF NOT EXISTS settled INTEGER NOT NULL DEFAULT 0")
                    db.execute("ALTER TABLE fund_records ADD COLUMN IF NOT EXISTS record_type TEXT NOT NULL DEFAULT 'real'")
                else:
                    fund_columns = {row[1] for row in db.execute("PRAGMA table_info(fund_records)").fetchall()}
                    if "settled" not in fund_columns:
                        db.execute("ALTER TABLE fund_records ADD COLUMN settled INTEGER NOT NULL DEFAULT 0")
                    if "record_type" not in fund_columns:
                        db.execute("ALTER TABLE fund_records ADD COLUMN record_type TEXT NOT NULL DEFAULT 'real'")
                # User confirmed this exact row was a test entry, not a real purchase.
                db.execute("UPDATE fund_records SET record_type='test' WHERE record_key='20261209-19-6' AND stake=8000 AND payout=0")
                if self._db_backend == "PostgreSQL":
                    db.execute("ALTER TABLE race_predictions ADD COLUMN IF NOT EXISTS predicted_tickets_json TEXT NOT NULL DEFAULT '[]'")
                    db.execute("ALTER TABLE race_predictions ADD COLUMN IF NOT EXISTS combined_odds DOUBLE PRECISION")
                    db.execute("ALTER TABLE race_predictions ADD COLUMN IF NOT EXISTS stake_tier TEXT")
                    db.execute("ALTER TABLE race_predictions ADD COLUMN IF NOT EXISTS feature_evidence_json TEXT NOT NULL DEFAULT '{}'")
                    db.execute("ALTER TABLE race_predictions ADD COLUMN IF NOT EXISTS prediction_source TEXT NOT NULL DEFAULT 'legacy'")
                    db.execute("ALTER TABLE race_evaluations ADD COLUMN IF NOT EXISTS head_candidate_hit INTEGER NOT NULL DEFAULT 0")
                    db.execute("ALTER TABLE race_evaluations ADD COLUMN IF NOT EXISTS rideside_hit INTEGER NOT NULL DEFAULT 0")
                    db.execute("ALTER TABLE race_scenario_predictions ADD COLUMN IF NOT EXISTS combined_odds DOUBLE PRECISION")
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

    def save_odds_snapshot_history(self, race_date: str, venue: int, race_no: int, payload: dict):
        """Append every complete odds capture without overwriting earlier timestamps."""
        if not self._db_available:
            return False
        phase = str(payload.get("odds_phase") or "live")
        phase_time = payload.get("closing_fetched_at") if phase == "closing" else payload.get("live_fetched_at")
        captured_at = str(phase_time or payload.get("fetched_at") or datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds"))
        source = str(payload.get("source") or "unknown")
        try:
            with self._db_connect() as db:
                # Idempotency guard: keep at most one complete scheduled snapshot
                # for each T-14/T-10/T-5 target per race.
                target = payload.get("capture_target_minutes")
                odds = payload.get("odds") or payload.get("live_odds") or {}
                if target is not None and isinstance(odds, dict) and len(odds) >= 120:
                    existing_rows = db.execute("""
                        SELECT payload_json FROM race_odds_snapshot_history
                        WHERE race_date=? AND venue_code=? AND race_no=? AND odds_phase=?
                        ORDER BY captured_at DESC
                    """, (race_date, f"{venue:02d}", race_no, phase)).fetchall()
                    for existing_row in existing_rows:
                        try:
                            existing_payload = json.loads(existing_row[0] or "{}")
                            existing_odds = existing_payload.get("odds") or existing_payload.get("live_odds") or {}
                            if (str(existing_payload.get("capture_target_minutes")) == str(target)
                                    and isinstance(existing_odds, dict) and len(existing_odds) >= 120):
                                logger.info(
                                    "ODDS_HISTORY_DUPLICATE_TARGET_SKIPPED date=%s venue=%s race=%s target=%s",
                                    race_date, venue, race_no, target
                                )
                                return True
                        except (TypeError, ValueError, IndexError):
                            continue
                db.execute("""
                    INSERT INTO race_odds_snapshot_history
                    (race_date, venue_code, race_no, captured_at, odds_phase, payload_json, source)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (race_date, f"{venue:02d}", race_no, captured_at, phase,
                      json.dumps(payload, ensure_ascii=False), source))
                if phase == "live" and isinstance(odds, dict) and len(odds) >= 120:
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
                                raw_value = odds.get(str(ticket))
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
        """Persist a verified odds snapshot so it can be reused after process restarts."""
        if not self._db_available:
            return False
        collected_at = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
        source = str(payload.get("source") or "unknown")
        try:
            with self._db_connect() as db:
                db.execute("""
                    INSERT INTO race_odds_snapshots
                    (race_date, venue_code, race_no, payload_json, source, collected_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT (race_date, venue_code, race_no) DO UPDATE SET
                    payload_json=excluded.payload_json, source=excluded.source,
                    collected_at=excluded.collected_at
                """, (race_date, f"{venue:02d}", race_no, json.dumps(payload, ensure_ascii=False), source, collected_at))
                # Join the latest complete odds snapshot back to the saved AI ticket set.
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
                    odds = payload.get("odds") or payload.get("live_odds") or {}
                    total = _complete_combined_odds(tickets, odds)
                    if total is not None:
                        evidence = evidence if isinstance(evidence, dict) else {}
                        evidence["odds_snapshot"] = {
                            "combined_odds": total,
                            "ticket_count": len(tickets),
                            "source": source,
                            "captured_at": str(payload.get("live_fetched_at") or payload.get("fetched_at") or collected_at),
                            "phase": str(payload.get("odds_phase") or "live"),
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
            return True
        except Exception as exc:
            logger.warning("ODDS_UPDATE_STATUS_SAVE_FAILED: %s", str(exc)[:240])
            return False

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
            return dict(row) if row else None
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
        """Evaluate a transparent exhibition-time-only baseline on imported official K files.

        The K-file start_timing is actual race ST, so it is deliberately excluded
        to prevent post-start information leakage into a pre-race evaluation.
        """
        if not self._db_available:
            raise ProviderNotConfigured("履歴データベースを利用できません。Supabase PostgreSQLの接続を確認してください。")
        if not 1 <= int(days) <= 365:
            raise ProviderNotConfigured("検証期間は1〜365日で指定してください。")
        today = datetime.now(ZoneInfo("Asia/Tokyo")).date()
        start = (today - timedelta(days=int(days))).strftime("%Y%m%d")
        end = (today - timedelta(days=1)).strftime("%Y%m%d")
        with self._db_connect() as db:
            rows = db.execute("""
                SELECT race_date, venue_code, race_no, boat_no, course_no, exhibition_time, finish
                FROM official_k_results
                WHERE race_date>=? AND race_date<=?
                ORDER BY race_date, venue_code, race_no, boat_no,
                         CASE WHEN exhibition_time IS NULL THEN 1 ELSE 0 END,
                         exhibition_time, finish, course_no
            """, (start, end)).fetchall()
            files = db.execute("""
                SELECT COUNT(*), COALESCE(SUM(records_count),0)
                FROM official_k_files
                WHERE file_date>=? AND file_date<=? AND status='complete'
            """, (start, end)).fetchone()
        grouped = {}
        for race_date, venue, race_no, boat, course, exhibition, finish in rows:
            venue_text = str(venue).strip()
            # Historical sources may store the same venue as "1" or "01".
            # Normalize to two digits so per-venue results are not split.
            venue_key = venue_text.zfill(2) if venue_text.isdigit() else venue_text
            key = (str(race_date), venue_key, int(race_no))
            boat_row = {
                "boat": int(boat), "course": int(course) if course is not None else None,
                "exhibition": float(exhibition) if exhibition is not None else None,
                "finish": int(finish) if str(finish).isdigit() else None,
            }
            # Venue-code normalization can bring duplicate copies of the same
            # race together. Keep one best-complete record per boat (1-6).
            race_boats = grouped.setdefault(key, {})
            previous = race_boats.get(boat_row["boat"])
            completeness = lambda item: int(item["exhibition"] is not None) + int(item["finish"] is not None)
            if previous is None or completeness(boat_row) > completeness(previous):
                race_boats[boat_row["boat"]] = boat_row
        tested = head_hits = candidate_hits = rideside_hits = 0
        venue_stats = {}
        for key, boat_map in grouped.items():
            venue = key[1]
            boats = list(boat_map.values())
            if len(boats) != 6 or {b["boat"] for b in boats} != set(range(1, 7)):
                continue
            if any(b["exhibition"] is None or b["finish"] is None for b in boats):
                continue
            if sorted(b["finish"] for b in boats) != [1, 2, 3, 4, 5, 6]:
                continue
            ranked = sorted(boats, key=lambda b: (b["exhibition"], b["boat"]))
            heads = [b["boat"] for b in ranked[:2]]
            winner = next(b["boat"] for b in boats if b["finish"] == 1)
            actual = [b["boat"] for b in sorted(boats, key=lambda b: b["finish"])[:3]]
            tickets = set(candidate_tickets(heads))
            hit = "-".join(str(x) for x in actual) in tickets
            tested += 1
            head_hits += int(heads[0] == winner)
            candidate_hits += int(winner in heads)
            rideside_hits += int(hit)
            stat = venue_stats.setdefault(venue, {"races": 0, "head_hits": 0, "candidate_hits": 0, "rideside_hits": 0})
            stat["races"] += 1
            stat["head_hits"] += int(heads[0] == winner)
            stat["candidate_hits"] += int(winner in heads)
            stat["rideside_hits"] += int(hit)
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
            db.executemany("""INSERT INTO official_k_results
                (race_date,venue_code,race_no,boat_no,racer_number,racer_name,course_no,finish,
                 motor_number,boat_number,exhibition_time,start_timing,source,collected_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?, 'BOAT RACE公式Kファイル（手動アップロード）',?)
                ON CONFLICT(race_date,venue_code,race_no,boat_no,racer_number) DO UPDATE SET
                racer_name=excluded.racer_name,course_no=excluded.course_no,finish=excluded.finish,
                motor_number=excluded.motor_number,boat_number=excluded.boat_number,
                exhibition_time=excluded.exhibition_time,start_timing=excluded.start_timing,
                source=excluded.source,collected_at=excluded.collected_at""",
                [(date_text, row["venue"], row["race_no"], row["boat"], row["racer_number"],
                  row["racer_name"], row["course"], str(row["finish"]), row["motor_number"],
                  row["boat_number"], row["exhibition_time"], row["start_timing"], collected) for row in parsed])
            db.execute("""INSERT INTO official_k_files(file_date,status,records_count,sha256,collected_at,note)
                VALUES(?,?,?,?,?,?) ON CONFLICT(file_date) DO UPDATE SET status=excluded.status,
                records_count=excluded.records_count,sha256=excluded.sha256,collected_at=excluded.collected_at,
                note=excluded.note""",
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
        if end >= today or end < today - timedelta(days=365):
            raise ProviderNotConfigured("終了日は昨日以前、かつ過去365日以内にしてください。")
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
                        str(row[0]): (str(row[1]), row[2])
                        for row in db.execute(
                            "SELECT file_date, status, collected_at FROM official_k_files WHERE file_date BETWEEN ? AND ?",
                            (start.strftime("%Y%m%d"), end.strftime("%Y%m%d"))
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
                        if old and (old[0] == "complete" or (old[0] == "not_found" and not retry_missing)):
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
                                            db.executemany("""INSERT INTO official_k_results
                                                (race_date,venue_code,race_no,boat_no,racer_number,racer_name,course_no,finish,
                                                 motor_number,boat_number,exhibition_time,start_timing,source,collected_at)
                                                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                                                ON CONFLICT(race_date,venue_code,race_no,boat_no,racer_number) DO UPDATE SET
                                                racer_name=excluded.racer_name,course_no=excluded.course_no,finish=excluded.finish,
                                                motor_number=excluded.motor_number,boat_number=excluded.boat_number,
                                                exhibition_time=excluded.exhibition_time,start_timing=excluded.start_timing,
                                                source=excluded.source,collected_at=excluded.collected_at""", race_rows)
                                            db.execute("""INSERT INTO official_k_files(file_date,status,records_count,sha256,collected_at,note)
                                                VALUES(?, 'complete', ?, ?, ?, ?) ON CONFLICT(file_date) DO UPDATE SET
                                                status='complete',records_count=excluded.records_count,sha256=excluded.sha256,
                                                collected_at=excluded.collected_at,note=excluded.note""",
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
                                        VALUES(?, 'blocked', 0, NULL, ?, ?) ON CONFLICT(file_date) DO UPDATE SET
                                        status='blocked', collected_at=excluded.collected_at, note=excluded.note""",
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
                                        VALUES(?,?,0,NULL,?,?) ON CONFLICT(file_date) DO UPDATE SET
                                        status=excluded.status,collected_at=excluded.collected_at,note=excluded.note""",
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
                                db.executemany("""INSERT INTO official_k_results
                                    (race_date,venue_code,race_no,boat_no,racer_number,racer_name,course_no,finish,
                                     motor_number,boat_number,exhibition_time,start_timing,source,collected_at)
                                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?, 'BOAT RACE公式Kファイル',?)
                                    ON CONFLICT(race_date,venue_code,race_no,boat_no,racer_number) DO UPDATE SET
                                    racer_name=excluded.racer_name,course_no=excluded.course_no,finish=excluded.finish,
                                    motor_number=excluded.motor_number,boat_number=excluded.boat_number,
                                    exhibition_time=excluded.exhibition_time,start_timing=excluded.start_timing,
                                    collected_at=excluded.collected_at""",
                                    [(day_text, row["venue"], row["race_no"], row["boat"], row["racer_number"], row["racer_name"],
                                      row["course"], str(row["finish"]), row["motor_number"], row["boat_number"],
                                      row["exhibition_time"], row["start_timing"], collected) for row in parsed])
                                db.execute("""INSERT INTO official_k_files(file_date,status,records_count,sha256,collected_at,note)
                                    VALUES(?,?,?,?,?,?) ON CONFLICT(file_date) DO UPDATE SET status=excluded.status,
                                    records_count=excluded.records_count,sha256=excluded.sha256,
                                    collected_at=excluded.collected_at,note=excluded.note""",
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
            target = datetime.strptime(str(race_date), "%Y%m%d").strftime("%Y%m%d")
            with self._db_connect() as db:
                rows = db.execute("""
                    WITH prior_races AS (
                        SELECT DISTINCT race_date, venue_code, race_no
                        FROM official_k_results WHERE racer_number=? AND race_date < ?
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
            return result
        except (sqlite3.Error, TypeError, ValueError):
            logger.exception("OFFICIAL_K_COURSE_METRICS_FAILED racer=%s", racer_number)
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


    def _save_race_result(self, race_date: str, venue_code: str, race_no: int, result_data):
        """Store the source result payload verbatim; interpretation is kept separate."""
        if not result_data or not self._db_available:
            return False
        try:
            serialized = json.dumps(result_data, ensure_ascii=False, sort_keys=True, default=str)
            collected_at = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat()
            with self._db_connect() as db:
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
            self._evaluate_saved_prediction(race_date, venue_code, race_no, result_data)
            self._evaluate_saved_scenarios(race_date, venue_code, race_no, result_data)
            return True
        except (sqlite3.Error, TypeError, ValueError):
            return False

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

    def save_model_race_prediction(self, race_date, venue_code, race_no, model_key, heads, ranking, tickets, combined_odds=None, source_label=""):
        """Persist one independently generated model forecast for fair same-race comparison."""
        if not self._db_available or model_key not in ("new_ai", "legacy_ai", "rideside"):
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
                db.execute("""INSERT INTO model_race_predictions
                    (race_date,venue_code,race_no,model_key,heads_json,ranking_json,tickets_json,combined_odds,source_label,saved_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(race_date,venue_code,race_no,model_key) DO UPDATE SET
                    heads_json=excluded.heads_json,ranking_json=excluded.ranking_json,
                    tickets_json=excluded.tickets_json,combined_odds=excluded.combined_odds,
                    source_label=excluded.source_label,saved_at=excluded.saved_at""",
                    (str(race_date),str(int(venue_code)),int(race_no),model_key,
                     json.dumps(valid_heads),json.dumps(ranking,ensure_ascii=False),
                     json.dumps(sorted(set(valid_tickets))),combined_odds,str(source_label)[:80],saved_at))
            return True
        except Exception:
            logger.exception("MODEL_RACE_PREDICTION_SAVE_FAILED model=%s", model_key)
            return False

    def get_model_race_comparison(self, race_date=None, limit=500):
        """Compare independently saved model forecasts with saved official results."""
        empty = {"available": False, "models": {}, "same_race_count": 0, "evaluated_count": 0}
        if not self._db_available:
            return empty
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
            with self._db_connect() as db:
                saved_rows = db.execute(
                    "SELECT model_key, ranking_json FROM model_race_predictions WHERE 1=1"
                    + saved_where,
                    tuple(params)
                ).fetchall()
                saved_counts = {"new_ai": 0, "legacy_ai": 0, "rideside": 0}
                excluded_unverified_new_ai = 0
                for saved_key, saved_ranking_raw in saved_rows:
                    if saved_key not in saved_counts:
                        continue
                    if saved_key == "new_ai":
                        try:
                            saved_ranking = json.loads(saved_ranking_raw or "[]")
                            verified = (
                                isinstance(saved_ranking, list) and len(saved_ranking) == 6
                                and all(
                                    isinstance(item, dict)
                                    and isinstance(item.get("experimental_course_evidence"), dict)
                                    and item["experimental_course_evidence"].get("source") == "boatrace_official_racer_course_page"
                                    and item["experimental_course_evidence"].get("verified_identity") is True
                                    and item["experimental_course_evidence"].get("racer_number")
                                    and item["experimental_course_evidence"].get("entry_course") in range(1, 7)
                                    and all(item["experimental_course_evidence"].get(field) is not None for field in (
                                        "entry_course_top3_rate", "entry_course_average_st", "entry_course_start_order"
                                    ))
                                    for item in saved_ranking
                                )
                            )
                        except (TypeError, ValueError, json.JSONDecodeError):
                            verified = False
                        if not verified:
                            excluded_unverified_new_ai += 1
                            continue
                    saved_counts[str(saved_key)] += 1
                rows = db.execute("""SELECT p.race_date,p.venue_code,p.race_no,p.model_key,
                    p.heads_json,p.ranking_json,p.tickets_json,p.combined_odds,
                    r.result_json,p.saved_at
                    FROM model_race_predictions p
                    JOIN race_results r ON r.race_date=p.race_date
                      AND r.venue_code=p.venue_code AND r.race_no=p.race_no
                    WHERE 1=1""" + where + " ORDER BY p.race_date DESC LIMIT ?",
                    tuple(params+[max(1,min(int(limit),2000))])).fetchall()
                by_model = {k: {"saved":saved_counts.get(k,0),"evaluated":0,"pending":saved_counts.get(k,0),
                                "head_hits":0,"candidate_hits":0,"ticket_hits":0,
                                "payout":None,"stake":None,"roi":None}
                            for k in ("new_ai","legacy_ai","rideside")}
                by_model["new_ai"]["excluded_unverified"] = excluded_unverified_new_ai
                by_model["new_ai"]["exclusion_reason"] = "6艇すべての公式選手別コース履歴（登録番号・進入コース・3指標）が確認できないため"
                races = {}
                for row in rows:
                    date,venue,rno,key,heads_raw,ranking_raw,tickets_raw,odds,result_raw,saved_at = row
                    if key not in by_model:
                        continue
                    if key == "new_ai":
                        try:
                            saved_ranking = json.loads(ranking_raw or "[]")
                            verified = (
                                isinstance(saved_ranking, list) and len(saved_ranking) == 6
                                and all(
                                    isinstance(item, dict)
                                    and isinstance(item.get("experimental_course_evidence"), dict)
                                    and item["experimental_course_evidence"].get("source") == "boatrace_official_racer_course_page"
                                    and item["experimental_course_evidence"].get("verified_identity") is True
                                    and item["experimental_course_evidence"].get("racer_number")
                                    and item["experimental_course_evidence"].get("entry_course") in range(1, 7)
                                    and all(item["experimental_course_evidence"].get(field) is not None for field in (
                                        "entry_course_top3_rate", "entry_course_average_st", "entry_course_start_order"
                                    ))
                                    for item in saved_ranking
                                )
                            )
                        except (TypeError, ValueError, json.JSONDecodeError):
                            verified = False
                        if not verified:
                            continue
                    stat=by_model[key]
                    stat["evaluated"]+=1
                    try:
                        heads=json.loads(heads_raw or "[]")
                        tickets=json.loads(tickets_raw or "[]")
                        result=json.loads(result_raw or "{}")
                        order=result.get("finish_order") or result.get("actual_order") or result.get("order") or []
                        if not order and isinstance(result.get("racers"),dict):
                            order=sorted([(int(v.get("place_number") or 99),int(k)) for k,v in result["racers"].items()],key=lambda x:x[0])
                            order=[x[1] for x in order]
                        if order and isinstance(order[0],list):
                            order=[x[0] for x in order]
                        order=[int(x) for x in order if str(x).isdigit()]
                        # Count only a fully confirmed six-boat finish order.
                        # Partial result payloads must not inflate model accuracy.
                        if len(order) != 6 or set(order) != set(range(1, 7)):
                            stat["evaluated"]-=1
                            continue
                        stat["head_hits"]+=int(bool(heads) and int(order[0])==int(heads[0]))
                        stat["candidate_hits"]+=int(int(order[0]) in [int(x) for x in heads])
                        winning="-".join(map(str,order[:3]))
                        stat["ticket_hits"]+=int(winning in set(tickets))
                        races.setdefault((date,venue,rno),set()).add(key)
                    except Exception:
                        stat["evaluated"]-=1
                for stat in by_model.values():
                    n=stat["evaluated"]
                    stat["pending"]=max(0,stat["saved"]-n)
                    stat["head_hit_rate"]=round(stat["head_hits"]/n*100,1) if n else None
                    stat["head_candidate_hit_rate"]=round(stat["candidate_hits"]/n*100,1) if n else None
                    stat["ticket_hit_rate"]=round(stat["ticket_hits"]/n*100,1) if n else None
                same=sum(1 for models in races.values() if {"new_ai","legacy_ai","rideside"}.issubset(models))
                return {"available":True,"models":by_model,"same_race_count":same,
                        "evaluated_count":len(races),"date":race_date,
                        "note":"保存済み件数と結果照合済み件数を分離。的中率は有効な確定結果だけを分母にし、購入金額・払戻が紐付かない回収率は算出しません。"}
        except Exception as exc:
            logger.exception("MODEL_RACE_COMPARISON_FAILED")
            return {**empty,"error":type(exc).__name__}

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
                db.execute("""INSERT INTO race_predictions
                    (race_date, venue_code, race_no, heads_json, ranking_json, scenarios_json, predicted_tickets_json, combined_odds, stake_tier, feature_evidence_json, prediction_source, saved_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(race_date, venue_code, race_no) DO UPDATE SET
                    heads_json=excluded.heads_json, ranking_json=excluded.ranking_json,
                    scenarios_json=excluded.scenarios_json, predicted_tickets_json=excluded.predicted_tickets_json,
                    combined_odds=excluded.combined_odds, stake_tier=excluded.stake_tier,
                    feature_evidence_json=excluded.feature_evidence_json, prediction_source=excluded.prediction_source,
                    saved_at=excluded.saved_at""",
                    (race_date, str(race.venue), int(race.race_no), json.dumps(selected_heads),
                     json.dumps(ranking, ensure_ascii=False), json.dumps(scenarios, ensure_ascii=False),
                     json.dumps(tickets, ensure_ascii=False), combined_odds, stake_tier,
                     json.dumps(feature_evidence or {}, ensure_ascii=False),
                     prediction_source if prediction_source in ("manual", "auto") else "legacy", saved_at))
            return True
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
            with self._db_connect() as db:
                for key, label, head, score in scenario_defs:
                    tickets = candidate_tickets([head])[:6]
                    db.execute("""INSERT INTO race_scenario_predictions
                        (race_date,venue_code,race_no,scenario_key,scenario_label,head_boat,score,tickets_json,combined_odds,prediction_source,saved_at)
                        VALUES (?,?,?,?,?,?,?,?,NULL,?,?)
                        ON CONFLICT(race_date,venue_code,race_no,scenario_key) DO UPDATE SET
                        scenario_label=excluded.scenario_label,head_boat=excluded.head_boat,
                        score=excluded.score,tickets_json=excluded.tickets_json,
                        prediction_source=excluded.prediction_source,saved_at=excluded.saved_at""",
                        (race_date, venue, race_no, key, label, head, score,
                         json.dumps(tickets, ensure_ascii=False),
                         prediction_source if prediction_source in ("auto","manual") else "legacy", saved_at))
            return True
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
        except (sqlite3.Error, TypeError, ValueError):
            logger.exception("SCENARIO_EVALUATION_FAILED date=%s venue=%s race=%s", race_date, venue, race_no)
            return 0

    def get_scenario_performance(self, race_date=None):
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

    def get_scenario_history(self, race_date=None, limit=200):
        if not self._db_available:
            return {"enabled":False,"races":[]}
        params=[];where=""
        if race_date:
            where="WHERE p.race_date=?";params.append(str(race_date))
        params.append(max(1,min(int(limit),500)))
        try:
            with self._db_connect() as db:
                rows=db.execute(f"""SELECT p.race_date,p.venue_code,p.race_no,
                    p.scenario_key,p.scenario_label,p.head_boat,p.score,p.tickets_json,p.saved_at,
                    e.actual_order_json,e.actual_decision_method,e.ticket_hit,e.method_match,e.payout_per_100
                    FROM race_scenario_predictions p LEFT JOIN race_scenario_evaluations e
                    ON e.race_date=p.race_date AND e.venue_code=p.venue_code
                    AND e.race_no=p.race_no AND e.scenario_key=p.scenario_key
                    {where} ORDER BY p.race_date DESC,p.venue_code,p.race_no,
                    CASE p.scenario_key WHEN 'escape' THEN 1 WHEN 'sashi' THEN 2 WHEN 'makuri' THEN 3 ELSE 4 END
                    LIMIT ?""",params).fetchall()
            races={}
            for row in rows:
                date,venue,rno,key,label,head,score,tickets,saved,actual,method,hit,match,payout=row
                ident=(date,venue,rno)
                item=races.setdefault(ident,{"date":date,"venue":venue,"race_no":rno,"scenarios":[]})
                item["scenarios"].append({"key":key,"label":label,"head":head,"score":score,
                    "tickets":json.loads(tickets or "[]"),"saved_at":saved,
                    "actual_order":json.loads(actual) if actual else None,
                    "actual_decision_method":method,"ticket_hit":None if hit is None else bool(hit),
                    "method_match":None if match is None else bool(match),"payout_per_100":payout})
            return {"enabled":True,"races":list(races.values())}
        except (sqlite3.Error,TypeError,ValueError) as exc:
            return {"enabled":False,"races":[],"error":f"{type(exc).__name__}: {str(exc)[:180]}"}

    def reconcile_pending_scenario_races(self, limit=100):
        """Re-evaluate scenario predictions for races whose results are already stored."""
        if not self._db_available:
            return {"enabled": False, "processed_races": 0, "evaluated_rows": 0, "error": "database_unavailable"}
        max_rows = max(1, min(int(limit), 200))
        try:
            with self._db_connect() as db:
                rows = db.execute("""
                    SELECT p.race_date, p.venue_code, p.race_no, r.result_json,
                           COUNT(*) AS prediction_rows,
                           SUM(CASE WHEN e.scenario_key IS NULL THEN 1 ELSE 0 END) AS pending_rows
                    FROM race_scenario_predictions p
                    JOIN race_results r
                      ON r.race_date=p.race_date AND r.venue_code=p.venue_code
                     AND r.race_no=p.race_no
                    LEFT JOIN race_scenario_evaluations e
                      ON e.race_date=p.race_date AND e.venue_code=p.venue_code
                     AND e.race_no=p.race_no AND e.scenario_key=p.scenario_key
                    GROUP BY p.race_date,p.venue_code,p.race_no,r.result_json
                    HAVING SUM(CASE WHEN e.scenario_key IS NULL THEN 1 ELSE 0 END)>0
                    ORDER BY p.race_date DESC,p.venue_code,p.race_no
                    LIMIT ?
                """, (max_rows,)).fetchall()
            processed = evaluated = skipped = 0
            details = []
            for race_date, venue, race_no, raw_result, prediction_rows, pending_rows in rows:
                try:
                    result_data = json.loads(raw_result or "{}")
                except (TypeError, ValueError):
                    skipped += 1
                    continue
                count = self._evaluate_saved_scenarios(str(race_date), str(venue), int(race_no), result_data)
                if count:
                    processed += 1
                    evaluated += count
                    details.append({"date": str(race_date), "venue": str(venue),
                                    "race_no": int(race_no), "evaluated_rows": int(count)})
                else:
                    skipped += 1
            return {"enabled": True, "processed_races": processed,
                    "evaluated_rows": evaluated, "skipped": skipped, "races": details,
                    "source": "saved_database_results"}
        except (sqlite3.Error, TypeError, ValueError) as exc:
            logger.exception("PENDING_SCENARIO_RECONCILIATION_FAILED")
            return {"enabled": False, "processed_races": processed if "processed" in locals() else 0,
                    "evaluated_rows": evaluated if "evaluated" in locals() else 0,
                    "error": f"{type(exc).__name__}: {str(exc)[:180]}"}

    def get_scenario_data_coverage(self):
        """Read-only coverage audit for saved scenario predictions, evaluations and feature snapshots."""
        result = {"enabled": bool(self._db_available), "tables": [], "monthly": []}
        if not self._db_available:
            result["error"] = "database_unavailable"
            return result
        try:
            with self._db_connect() as db:
                for table in ("race_scenario_predictions", "race_scenario_evaluations", "race_predictions"):
                    row = db.execute(
                        f"SELECT COUNT(*), MIN(race_date), MAX(race_date), COUNT(DISTINCT SUBSTR(race_date,1,6)) FROM {table}"
                    ).fetchone()
                    result["tables"].append({
                        "table": table, "rows": int(row[0] or 0),
                        "first_date": row[1], "last_date": row[2],
                        "months": int(row[3] or 0)
                    })
                    month_rows = db.execute(
                        f"SELECT SUBSTR(race_date,1,6), COUNT(*) FROM {table} "
                        "GROUP BY SUBSTR(race_date,1,6) ORDER BY SUBSTR(race_date,1,6)"
                    ).fetchall()
                    for month, count in month_rows:
                        result["monthly"].append({
                            "table": table, "month": str(month or ""),
                            "rows": int(count or 0)
                        })
                evidence = db.execute(
                    "SELECT COUNT(*), MIN(race_date), MAX(race_date) FROM race_predictions "
                    "WHERE feature_evidence_json IS NOT NULL AND feature_evidence_json NOT IN ('', '{}')"
                ).fetchone()
                result["feature_evidence"] = {
                    "rows": int(evidence[0] or 0),
                    "first_date": evidence[1], "last_date": evidence[2]
                }
            return result
        except (sqlite3.Error, TypeError, ValueError) as exc:
            return {"enabled": False, "tables": [], "monthly": [],
                    "error": f"{type(exc).__name__}: {str(exc)[:180]}"}

    def get_scenario_condition_analysis(self, race_date=None):
        """Retrospective scenario performance grouped only by saved pre-race evidence."""
        result = {"enabled": bool(self._db_available), "date": race_date, "conditions": [],
                  "note": "予想保存時点の特徴量で分類。各展開6点×100円の参考シミュレーション。"}
        if not self._db_available:
            return result
        cache_key = str(race_date or "__all__")
        cached = self._scenario_condition_cache.get(cache_key)
        if cached and monotonic() - cached[0] < 90:
            return cached[1]
        date_filter = "WHERE e.race_date=?" if race_date else ""
        params = [str(race_date)] if race_date else []
        try:
            with self._db_connect() as db:
                # Scenario odds are populated when live snapshots are saved. Never
                # scan and backfill the full historical odds table during a page read.
                rows = db.execute(f"""
                    SELECT e.race_date,e.venue_code,e.race_no,e.scenario_key,
                           COALESCE(p.scenario_label,e.scenario_key) AS scenario_label,
                           e.ticket_hit,e.payout_per_100,p.head_boat,r.feature_evidence_json,p.combined_odds,
                           r.ranking_json
                    FROM race_scenario_evaluations e
                    LEFT JOIN race_scenario_predictions p ON p.race_date=e.race_date
                     AND p.venue_code=e.venue_code AND p.race_no=e.race_no
                     AND p.scenario_key=e.scenario_key
                    LEFT JOIN race_predictions r ON r.race_date=e.race_date
                     AND r.venue_code=e.venue_code AND r.race_no=e.race_no
                    {date_filter}
                    ORDER BY e.race_date,e.venue_code,e.race_no,e.scenario_key
                """, params).fetchall()
            labels = {"escape":"逃げ", "sashi":"差し", "makuri":"まくり", "makuri_sashi":"まくり差し"}
            aliases = {"逃げ":"escape", "差し":"sashi", "まくり":"makuri", "まくり差し":"makuri_sashi"}
            buckets = {}
            composite_buckets = {}
            period_buckets = {}
            monthly_composite_buckets = {}
            overall_buckets = {}
            scenario_labels = {}
            raw_scenario_keys = set()
            feature_races = {"展示タイム": set(), "ST": set(), "選手勝率": set(), "進入コース": set(), "合成オッズ": set()}
            def add(group, scenario, hit, payout):
                item = buckets.setdefault((group, scenario), {"races":0,"hits":0,"payout":0})
                item["races"] += 1
                item["hits"] += int(hit or 0)
                item["payout"] += int(payout or 0) if hit else 0
            for race_date_value, venue, race_no, raw_scenario, scenario_label, hit, payout, head, raw_evidence, combined_odds, raw_ranking in rows:
                raw_key = str(raw_scenario or "").strip()
                raw_scenario_keys.add(raw_key or "(empty)")
                scenario = aliases.get(raw_key, raw_key.lower())
                scenario_labels[scenario] = labels.get(scenario) or str(scenario_label or raw_key or "名称未設定")
                try:
                    evidence = json.loads(raw_evidence or "{}")
                except (TypeError, ValueError):
                    evidence = {}
                if not isinstance(evidence, dict):
                    evidence = {}
                try:
                    ranking_rows = json.loads(raw_ranking or "[]")
                except (TypeError, ValueError):
                    ranking_rows = []
                if not isinstance(ranking_rows, list):
                    ranking_rows = []
                overall_rank = next((idx + 1 for idx, row in enumerate(ranking_rows)
                                     if isinstance(row, dict) and str(row.get("boat")) == str(head)), None)
                # Scenario prediction rows always retain their selected head boat,
                # even when older prediction snapshots lack raw feature evidence.
                add(("展開の頭候補艇番", f"{int(head)}号艇" if head is not None else "未取得"),
                    scenario, hit, payout)
                overall_item = overall_buckets.setdefault(scenario, {"races": 0, "hits": 0, "payout": 0})
                overall_item["races"] += 1
                overall_item["hits"] += int(hit or 0)
                overall_item["payout"] += int(payout or 0) if hit else 0
                month_key = str(race_date_value or "")[:6]
                if len(month_key) == 6 and month_key.isdigit():
                    period_item = period_buckets.setdefault((month_key, scenario), {"races": 0, "hits": 0, "payout": 0})
                    period_item["races"] += 1
                    period_item["hits"] += int(hit or 0)
                    period_item["payout"] += int(payout or 0) if hit else 0
                if overall_rank is not None:
                    add(("頭候補のAI総合順位", f"{overall_rank}位"), scenario, hit, payout)
                boats = []
                for boat_no, info in evidence.items():
                    if not isinstance(info, dict):
                        continue
                    features = info.get("features") if isinstance(info.get("features"), dict) else {}
                    try:
                        boat_num = int(boat_no)
                    except (TypeError, ValueError):
                        continue
                    boats.append((boat_num, features))
                race_identity = (race_date_value, venue, race_no)
                head_info = next((f for b,f in boats if b == int(head)), {})
                if any(f.get("exhibition_time") is not None for _, f in boats):
                    feature_races["展示タイム"].add(race_identity)
                if any(f.get("start_timing") is not None for _, f in boats):
                    feature_races["ST"].add(race_identity)
                if any(f.get("racer_win_rate") is not None for _, f in boats):
                    feature_races["選手勝率"].add(race_identity)
                if any(f.get("course_number") is not None for _, f in boats):
                    feature_races["進入コース"].add(race_identity)
                if combined_odds is not None:
                    feature_races["合成オッズ"].add(race_identity)
                head_exh = head_info.get("exhibition_time")
                head_st = head_info.get("start_timing")
                valid_exh = sorted((float(f.get("exhibition_time")), b) for b,f in boats if f.get("exhibition_time") is not None)
                valid_st = sorted((float(f.get("start_timing")), b) for b,f in boats if f.get("start_timing") is not None and float(f.get("start_timing")) >= 0)
                exh_rank = next((i+1 for i,(_,b) in enumerate(valid_exh) if b == int(head)), None)
                st_rank = next((i+1 for i,(_,b) in enumerate(valid_st) if b == int(head)), None)
                boat1 = next((f for b,f in boats if b == 1), {})
                racer_rate = boat1.get("racer_win_rate")
                if racer_rate is None:
                    racer_band = "未取得"
                elif float(racer_rate) < 5.5:
                    racer_band = "5.5未満"
                elif float(racer_rate) < 6.5:
                    racer_band = "5.5〜6.49"
                else:
                    racer_band = "6.5以上"
                course_no = boat1.get("course_number")
                course_band = "1号艇が1コース" if str(course_no) == "1" else ("1号艇が1コース以外" if course_no is not None else "進入コース未取得")
                odds = float(combined_odds) if combined_odds is not None else None
                odds_band = "未取得" if odds is None else ("1.50未満" if odds < 1.5 else ("1.50〜2.00" if odds <= 2 else "2.00超"))
                groups = [
                    ("頭候補の展示順位", f"{exh_rank}位" if exh_rank else "展示未取得"),
                    ("頭候補の有効ST順位", f"{st_rank}位" if st_rank else "ST未取得"),
                    ("1号艇の選手勝率", racer_band),
                    ("1号艇の進入コース", course_band),
                    ("保存済み合成オッズ", odds_band),
                ]
                for title, value in groups:
                    add((title, value), scenario, hit, payout)
                exh_band = "上位2位" if exh_rank is not None and exh_rank <= 2 else ("3位以下" if exh_rank is not None else "未取得")
                st_band = "上位2位" if st_rank is not None and st_rank <= 2 else ("3位以下" if st_rank is not None else "未取得")
                odds_band_short = "1.50未満" if odds is not None and odds < 1.5 else ("1.50〜2.00" if odds is not None and odds <= 2 else ("2.00超" if odds is not None else "未取得"))
                # A true three-factor composite requires all three source values.
                # Missing exhibition/ST/odds is tracked as coverage, never ranked as a betting condition.
                if exh_rank is not None and st_rank is not None and odds is not None:
                    composite_value = f"展示{exh_band}・ST{st_band}・合成{odds_band_short}"
                    add(("複合条件（展示×ST×合成オッズ）", composite_value), scenario, hit, payout)
                    composite_item = composite_buckets.setdefault((composite_value, scenario), {"races": 0, "hits": 0, "payout": 0})
                    composite_item["races"] += 1
                    composite_item["hits"] += int(hit or 0)
                    composite_item["payout"] += int(payout or 0) if hit else 0
                    if len(month_key) == 6 and month_key.isdigit():
                        monthly_key = (month_key, composite_value, scenario)
                        monthly_item = monthly_composite_buckets.setdefault(
                            monthly_key, {"races": 0, "hits": 0, "payout": 0}
                        )
                        monthly_item["races"] += 1
                        monthly_item["hits"] += int(hit or 0)
                        monthly_item["payout"] += int(payout or 0) if hit else 0
            ordered = ["展開の頭候補艇番", "頭候補のAI総合順位", "頭候補の展示順位", "頭候補の有効ST順位", "1号艇の選手勝率", "1号艇の進入コース", "保存済み合成オッズ", "複合条件（展示×ST×合成オッズ）"]
            for title in ordered:
                values = sorted({value for (t,value),_ in buckets.items() if t == title})
                for value in values:
                    scenarios = []
                    keys = ["escape","sashi","makuri","makuri_sashi"]
                    keys.extend(sorted({key for (t,v),key in buckets if t == title and v == value and key not in keys}))
                    for key in keys:
                        item = buckets.get(((title,value),key))
                        if not item:
                            continue
                        n=item["races"]; stake=n*600; paid=item["payout"]
                        scenarios.append({"key":key,"label":scenario_labels.get(key,labels.get(key,key)),"races":n,
                            "hits":item["hits"],"hit_rate":round(item["hits"]/n*100,1) if n else None,
                            "roi":round(paid/stake*100,1) if stake else None,"stake":stake,"payout":paid,"net":paid-stake})
                    if scenarios:
                        result["conditions"].append({"title":title,"value":value,"scenarios":scenarios})
            result["races_with_evidence"] = len({(r[0],r[1],r[2]) for r in rows})
            result["evaluation_rows"] = len(rows)
            result["feature_coverage"] = {name: len(races) for name, races in feature_races.items()}
            result["scenario_keys"] = sorted(raw_scenario_keys)
            result["composite_conditions"] = []
            for (condition_value, scenario), item in sorted(composite_buckets.items()):
                n = item["races"]
                stake = n * 600
                result["composite_conditions"].append({
                    "condition": condition_value, "key": scenario,
                    "label": scenario_labels.get(scenario, labels.get(scenario, scenario)),
                    "races": n, "hits": item["hits"],
                    "hit_rate": round(item["hits"] / n * 100, 1) if n else None,
                    "roi": round(item["payout"] / stake * 100, 1) if stake else None,
                    "stake": stake, "payout": item["payout"], "net": item["payout"] - stake
                })
            result["scenario_overall"] = []
            for scenario, item in sorted(overall_buckets.items()):
                n = item["races"]
                stake = n * 600
                result["scenario_overall"].append({
                    "key": scenario, "label": scenario_labels.get(scenario, labels.get(scenario, scenario)),
                    "races": n, "hits": item["hits"],
                    "hit_rate": round(item["hits"] / n * 100, 1) if n else None,
                    "roi": round(item["payout"] / stake * 100, 1) if stake else None,
                    "stake": stake, "payout": item["payout"], "net": item["payout"] - stake
                })
            result["monthly_comparison"] = []
            for (month_key, scenario), item in sorted(period_buckets.items()):
                n = item["races"]
                stake = n * 600
                result["monthly_comparison"].append({
                    "month": month_key, "key": scenario,
                    "label": scenario_labels.get(scenario, labels.get(scenario, scenario)),
                    "races": n, "hits": item["hits"],
                    "hit_rate": round(item["hits"] / n * 100, 1) if n else None,
                    "roi": round(item["payout"] / stake * 100, 1) if stake else None,
                    "net": item["payout"] - stake
                })
            result["monthly_composite_comparison"] = []
            for (month_key, condition_value, scenario), item in sorted(monthly_composite_buckets.items()):
                n = item["races"]
                stake = n * 600
                result["monthly_composite_comparison"].append({
                    "month": month_key, "condition": condition_value,
                    "key": scenario,
                    "label": scenario_labels.get(scenario, labels.get(scenario, scenario)),
                    "races": n, "hits": item["hits"],
                    "hit_rate": round(item["hits"] / n * 100, 1) if n else None,
                    "roi": round(item["payout"] / stake * 100, 1) if stake else None,
                    "net": item["payout"] - stake
                })
            # Legacy-safe fallback: build the guaranteed head-boat grouping
            # directly from scenario prediction/evaluation rows when the
            # optional race_predictions feature snapshot is absent.
            if not result["conditions"] and rows:
                with self._db_connect() as fallback_db:
                    fallback_sql = """
                        SELECT p.scenario_key,p.scenario_label,p.head_boat,
                               e.ticket_hit,e.payout_per_100
                        FROM race_scenario_predictions p
                        JOIN race_scenario_evaluations e
                          ON e.race_date=p.race_date AND e.venue_code=p.venue_code
                         AND e.race_no=p.race_no AND e.scenario_key=p.scenario_key
                    """
                    fallback_params = ()
                    if race_date:
                        fallback_sql += " WHERE p.race_date=?"
                        fallback_params = (str(race_date),)
                    fallback_sql += " ORDER BY p.scenario_key,p.head_boat"
                    fallback_rows = fallback_db.execute(fallback_sql, fallback_params).fetchall()
                fallback = {}
                fallback_labels = {}
                for key, label, head_boat, hit, payout in fallback_rows:
                    scenario = aliases.get(str(key or "").strip(), str(key or "").strip().lower())
                    head_label = f"{int(head_boat)}号艇" if head_boat is not None else "頭候補未取得"
                    item = fallback.setdefault((head_label, scenario), {"races":0,"hits":0,"payout":0})
                    item["races"] += 1
                    item["hits"] += int(hit or 0)
                    item["payout"] += int(payout or 0) if hit else 0
                    fallback_labels[scenario] = labels.get(scenario) or str(label or key or "名称未設定")
                fallback_groups = {}
                for (head_label, scenario), item in fallback.items():
                    fallback_groups.setdefault(head_label, []).append((scenario, item))
                for head_label, entries in sorted(fallback_groups.items()):
                    scenario_stats = []
                    for scenario, item in sorted(entries, key=lambda pair: ["escape","sashi","makuri","makuri_sashi"].index(pair[0]) if pair[0] in ["escape","sashi","makuri","makuri_sashi"] else 99):
                        n = item["races"]
                        stake = n * 600
                        paid = item["payout"]
                        scenario_stats.append({"key":scenario,"label":fallback_labels.get(scenario,scenario),
                            "races":n,"hits":item["hits"],
                            "hit_rate":round(item["hits"]/n*100,1) if n else None,
                            "roi":round(paid/stake*100,1) if stake else None,
                            "stake":stake,"payout":paid,"net":paid-stake})
                    result["conditions"].append({"title":"展開の頭候補艇番","value":head_label,"scenarios":scenario_stats})
            result["condition_groups"] = len(result["conditions"])
            self._scenario_condition_cache[cache_key] = (monotonic(), result)
            return result
        except (sqlite3.Error, TypeError, ValueError) as exc:
            logger.exception("SCENARIO_CONDITION_ANALYSIS_FAILED")
            return {**result,"enabled":False,"error":f"{type(exc).__name__}: {str(exc)[:180]}"}
    def get_pending_scenario_races(self, race_date=None, limit=100):
        """List races with saved scenario predictions but one or more missing evaluations."""
        if not self._db_available:
            return {"enabled": False, "races": [], "error": "database_unavailable"}
        where = "WHERE p.race_date=?" if race_date else ""
        params = [str(race_date)] if race_date else []
        params.append(max(1, min(int(limit), 500)))
        try:
            with self._db_connect() as db:
                rows = db.execute(f"""
                    SELECT p.race_date, p.venue_code, p.race_no,
                           COUNT(*) AS prediction_rows,
                           SUM(CASE WHEN e.scenario_key IS NULL THEN 1 ELSE 0 END) AS pending_rows,
                           STRING_AGG(CASE WHEN e.scenario_key IS NULL THEN p.scenario_key::text END, ',' ORDER BY p.scenario_key::text) AS pending_keys,
                           MAX(CASE WHEN r.race_no IS NOT NULL THEN 1 ELSE 0 END) AS result_saved
                    FROM race_scenario_predictions p
                    LEFT JOIN race_scenario_evaluations e
                      ON e.race_date=p.race_date AND e.venue_code=p.venue_code
                     AND e.race_no=p.race_no AND e.scenario_key=p.scenario_key
                    LEFT JOIN race_results r
                      ON r.race_date=p.race_date AND r.venue_code=p.venue_code
                     AND r.race_no=p.race_no
                    {where}
                    GROUP BY p.race_date,p.venue_code,p.race_no
                    HAVING SUM(CASE WHEN e.scenario_key IS NULL THEN 1 ELSE 0 END)>0
                    ORDER BY p.race_date DESC,p.venue_code,p.race_no
                    LIMIT ?
                """, params).fetchall()
            races = []
            for date, venue, race_no, prediction_rows, pending_rows, pending_keys, result_saved in rows:
                races.append({
                    "date": str(date), "venue": str(venue), "race_no": int(race_no),
                    "prediction_rows": int(prediction_rows or 0),
                    "pending_rows": int(pending_rows or 0),
                    "pending_scenarios": [x for x in str(pending_keys or "").split(",") if x],
                    "result_saved": bool(result_saved),
                })
            return {"enabled": True, "races": races}
        except sqlite3.Error as exc:
            logger.exception("PENDING_SCENARIO_RACES_FAILED")
            return {"enabled": False, "races": [], "error": f"{type(exc).__name__}: {str(exc)[:180]}"}

    def save_fund_memo(self, memo):
        """Persist race-scoped memo tickets and amounts independently of browser storage."""
        if not self._db_available:
            return False
        try:
            race_date = str(memo.get("date") or "").replace("-", "")
            venue = int(memo.get("venue"))
            race_no = int(memo.get("race"))
            tickets = memo.get("tickets") if isinstance(memo.get("tickets"), list) else []
            if len(race_date) != 8 or not race_date.isdigit() or venue not in range(1, 25) or race_no not in range(1, 13):
                return False
            normalized, seen, total = [], set(), 0
            for item in tickets:
                if not isinstance(item, dict):
                    continue
                ticket = str(item.get("ticket") or "").replace("－", "-").replace("−", "-").replace(" ", "")
                if not re.fullmatch(r"[1-6]-[1-6]-[1-6]", ticket) or len(set(ticket.split("-"))) != 3 or ticket in seen:
                    continue
                seen.add(ticket)
                try:
                    amount = int(item.get("amount") or 0)
                    odds = float(item.get("odds")) if item.get("odds") not in (None, "") else None
                except (TypeError, ValueError):
                    return False
                if amount < 0 or amount % 100 != 0 or (odds is not None and (not math.isfinite(odds) or odds <= 0)):
                    return False
                total += amount
                normalized.append({"ticket": ticket, "amount": amount, "odds": odds,
                    "source": str(item.get("source") or "fund-memo")[:40],
                    "oddsCapturedAt": item.get("oddsCapturedAt")})
            combined = memo.get("combinedOdds")
            combined = float(combined) if combined not in (None, "") else None
            if combined is not None and (not math.isfinite(combined) or combined <= 0):
                return False
            key = f"{race_date}-{venue}-{race_no}"
            updated_at = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
            with self._db_connect() as db:
                db.execute("""INSERT INTO fund_memos
                    (record_key,race_date,venue_code,race_no,tickets_json,combined_odds,total_stake,updated_at)
                    VALUES (?,?,?,?,?,?,?,?)
                    ON CONFLICT(record_key) DO UPDATE SET
                    tickets_json=excluded.tickets_json,combined_odds=excluded.combined_odds,
                    total_stake=excluded.total_stake,updated_at=excluded.updated_at""",
                    (key, race_date, str(venue), race_no, json.dumps(normalized, ensure_ascii=False),
                     combined, total, updated_at))
            return True
        except (sqlite3.Error, TypeError, ValueError, KeyError):
            return False

    def get_fund_memo(self, race_date, venue, race_no):
        """Read a previously saved race-scoped memo from the persistent database."""
        if not self._db_available:
            return None
        try:
            date_key = str(race_date or "").replace("-", "")
            venue_no, race_number = int(venue), int(race_no)
            if len(date_key) != 8 or not date_key.isdigit() or venue_no not in range(1, 25) or race_number not in range(1, 13):
                return None
            key = f"{date_key}-{venue_no}-{race_number}"
            with self._db_connect() as db:
                row = db.execute("SELECT tickets_json,combined_odds,total_stake,updated_at FROM fund_memos WHERE record_key=?", (key,)).fetchone()
            if not row:
                return None
            return {"date": date_key, "venue": venue_no, "race": race_number,
                "tickets": json.loads(row[0] or "[]"), "combinedOdds": row[1],
                "totalStake": int(row[2] or 0), "updatedAt": row[3]}
        except (sqlite3.Error, TypeError, ValueError, KeyError):
            return None

    def list_fund_memos(self, limit=2000):
        """Read-only allocation audit with zero-stake counts and settled simulation."""
        result = {
            "enabled": bool(self._db_available), "count": 0, "total_stake": 0,
            "ticket_count": 0, "positive_amount_ticket_count": 0,
            "zero_amount_ticket_count": 0, "funded_race_count": 0,
            "zero_stake_race_count": 0, "settled_race_count": 0,
            "simulated_payout": 0, "simulated_net": 0, "simulated_roi": None,
            "prediction_races": 0, "memos": []
        }
        if not self._db_available:
            return result
        try:
            limit = max(1, min(int(limit or 2000), 5000))
            with self._db_connect() as db:
                total = db.execute("SELECT COUNT(*) FROM fund_memos").fetchone()
                rows = db.execute("""
                    SELECT m.race_date,m.venue_code,m.race_no,m.tickets_json,m.combined_odds,
                           m.total_stake,m.updated_at,e.actual_order_json,r.result_json
                    FROM fund_memos m
                    LEFT JOIN race_evaluations e
                      ON e.race_date=m.race_date AND e.venue_code=m.venue_code AND e.race_no=m.race_no
                    LEFT JOIN race_results r
                      ON r.race_date=m.race_date AND r.venue_code=m.venue_code AND r.race_no=m.race_no
                    ORDER BY m.race_date DESC,m.venue_code,m.race_no DESC
                    LIMIT ?
                """, (limit,)).fetchall()
                prediction_total = db.execute("""
                    SELECT COUNT(*) FROM (
                        SELECT DISTINCT race_date,venue_code,race_no FROM race_predictions
                    ) prediction_races
                """).fetchone()
            result["count"] = int(total[0] or 0) if total else 0
            result["prediction_races"] = int(prediction_total[0] or 0) if prediction_total else 0
            for row in rows:
                try:
                    tickets = json.loads(row[3] or "[]")
                    if not isinstance(tickets, list):
                        tickets = []
                except (TypeError, ValueError):
                    tickets = []
                stake = max(0, int(row[5] or 0))
                positive = zero = 0
                normalized = []
                for item in tickets:
                    ticket = dict(item) if isinstance(item, dict) else {"ticket": str(item)}
                    try:
                        amount = max(0, int(float(ticket.get("amount") or 0)))
                    except (TypeError, ValueError):
                        amount = 0
                    ticket["amount"] = amount
                    if amount > 0:
                        positive += 1
                    else:
                        zero += 1
                    normalized.append(ticket)
                result["ticket_count"] += len(normalized)
                result["positive_amount_ticket_count"] += positive
                result["zero_amount_ticket_count"] += zero
                result["total_stake"] += stake
                if stake > 0:
                    result["funded_race_count"] += 1
                else:
                    result["zero_stake_race_count"] += 1

                actual = None
                try:
                    actual = json.loads(row[7] or "[]") if row[7] else None
                except (TypeError, ValueError):
                    actual = None
                payout_payload = {}
                try:
                    payout_payload = json.loads(row[8] or "{}") if row[8] else {}
                except (TypeError, ValueError):
                    payout_payload = {}
                payout_info = self._extract_trifecta_payout(payout_payload)
                simulated_payout = 0
                settled = bool(actual and isinstance(actual, list) and len(actual) >= 3 and payout_info)
                if settled:
                    winning = "-".join(str(x) for x in actual[:3])
                    if payout_info.get("combination") == winning:
                        winning_amount = sum(
                            int(ticket.get("amount") or 0) for ticket in normalized
                            if str(ticket.get("ticket") or ticket.get("combination") or "").replace("－", "-").replace("−", "-").replace(" ", "") == winning
                        )
                        simulated_payout = int(payout_info["payout_per_100"]) * (winning_amount // 100)
                    result["settled_race_count"] += 1
                    result["simulated_payout"] += simulated_payout
                result["simulated_net"] += simulated_payout - stake
                result["memos"].append({
                    "date": str(row[0]), "venue": int(row[1]), "race": int(row[2]),
                    "ticket_count": len(normalized), "positive_amount_ticket_count": positive,
                    "zero_amount_ticket_count": zero, "total_stake": stake,
                    "combined_odds": row[4], "updated_at": row[6],
                    "settled": settled, "simulated_payout": simulated_payout,
                    "simulated_net": simulated_payout - stake, "tickets": normalized
                })
            if result["total_stake"] > 0:
                result["simulated_roi"] = round(result["simulated_payout"] / result["total_stake"] * 100, 2)
            result["returned"] = len(result["memos"])
            result["truncated"] = result["count"] > result["returned"]
            result["read_only"] = True
            result["note"] = "保存済み配分メモを結果と照合した仮想検証です。実購入記録ではありません。"
            return result
        except (sqlite3.Error, TypeError, ValueError):
            logger.exception("FUND_MEMO_LIST_FAILED")
            return {"enabled": False, "count": 0, "total_stake": 0,
                    "ticket_count": 0, "prediction_races": 0, "memos": [],
                    "error": "資金配分メモ一覧の取得に失敗しました"}

    def save_fund_record(self, record):
        """Persist an explicitly entered purchase record and its published settlement."""
        if not self._db_available:
            return False
        try:
            race_date = str(record.get("date") or "").replace("-", "")
            venue = int(record.get("venue"))
            race_no = int(record.get("race"))
            stake = int(record.get("stake"))
            payout = int(record.get("payout") or 0)
            if len(race_date) != 8 or not race_date.isdigit() or venue not in range(1, 25) or race_no not in range(1, 13) or stake <= 0 or payout < 0:
                return False
            key = f"{race_date}-{venue}-{race_no}"
            heads = record.get("heads") if isinstance(record.get("heads"), list) else []
            tickets = record.get("tickets") if isinstance(record.get("tickets"), list) else []
            actual = record.get("actualOrder") if isinstance(record.get("actualOrder"), list) else None
            odds = record.get("odds")
            odds = float(odds) if odds not in (None, "") else None
            record_type = "test" if str(record.get("recordType") or "real").strip().lower() == "test" else "real"
            updated_at = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
            with self._db_connect() as db:
                db.execute("""INSERT INTO fund_records
                    (record_key,race_date,venue_code,race_no,stake,payout,odds,heads_json,tickets_json,actual_order_json,settlement_source,settled,record_type,updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(record_key) DO UPDATE SET
                    stake=excluded.stake,payout=excluded.payout,odds=excluded.odds,
                    heads_json=excluded.heads_json,tickets_json=excluded.tickets_json,
                    actual_order_json=excluded.actual_order_json,settlement_source=excluded.settlement_source,
                    settled=excluded.settled,record_type=excluded.record_type,updated_at=excluded.updated_at""",
                    (key,race_date,str(venue),race_no,stake,payout,odds,
                     json.dumps(heads,ensure_ascii=False),json.dumps(tickets,ensure_ascii=False),
                     json.dumps(actual,ensure_ascii=False) if actual else None,
                     record.get("settlementSource"),int(bool(record.get("settled") or record.get("settlementSource"))),
                     record_type,updated_at))
            return True
        except (sqlite3.Error, TypeError, ValueError, KeyError):
            return False

    def get_simulation_5000_performance(self):
        """Calculate the saved 5,000-yen simulation from each saved prediction and confirmed result."""
        result = {"enabled": bool(self._db_available), "budget_per_race": 5000,
                  "allocation_rule": "28点に100円単位で均等配分",
                  "simulated_races": 0, "hits": 0, "misses": 0,
                  "stake": 0, "payout": 0, "net": 0, "roi": None, "hit_rate": None,
                  "evaluated_without_simulation": 0, "predictions_without_result": 0,
                  "venue_stats": [], "month_stats": []}
        if not self._db_available:
            return result
        try:
            with self._db_connect() as db:
                totals = db.execute("""
                    SELECT COUNT(*),
                           SUM(CASE WHEN e.race_date IS NULL THEN 1 ELSE 0 END)
                    FROM race_predictions p
                    LEFT JOIN race_evaluations e
                      ON e.race_date=p.race_date AND e.venue_code=p.venue_code AND e.race_no=p.race_no
                """).fetchone()
                rows = db.execute("""
                    SELECT p.race_date,p.venue_code,p.race_no,
                           p.predicted_tickets_json,e.actual_order_json,r.result_json
                    FROM race_predictions p
                    JOIN race_evaluations e
                      ON e.race_date=p.race_date AND e.venue_code=p.venue_code AND e.race_no=p.race_no
                    LEFT JOIN race_results r
                      ON r.race_date=p.race_date AND r.venue_code=p.venue_code AND r.race_no=p.race_no
                    ORDER BY p.race_date,p.venue_code,p.race_no
                """).fetchall()
            result["predictions_saved"] = int(totals[0] or 0)
            result["predictions_without_result"] = int(totals[1] or 0)
            venues, months = {}, {}
            split_records = []
            for race_date, venue, race_no, tickets_json, actual_json, result_json in rows:
                try:
                    raw_tickets = json.loads(tickets_json or "[]")
                    actual = json.loads(actual_json or "[]")
                    payload = json.loads(result_json or "{}") if result_json else {}
                except (TypeError, ValueError, json.JSONDecodeError):
                    result["evaluated_without_simulation"] += 1
                    continue

                def ticket_text(item):
                    raw = item.get("ticket") if isinstance(item, dict) else item
                    return str(raw or "").replace("－", "-").replace("−", "-").replace(" ", "")

                tickets = list(dict.fromkeys(
                    ticket_text(item) for item in raw_tickets
                    if re.fullmatch(r"[1-6]-[1-6]-[1-6]", ticket_text(item))
                    and len(set(ticket_text(item).split("-"))) == 3
                )) if isinstance(raw_tickets, list) else []
                if len(tickets) != 28 or not isinstance(actual, list) or len(actual) < 3:
                    result["evaluated_without_simulation"] += 1
                    continue

                winning = "-".join(str(x) for x in actual[:3])
                hit_index = tickets.index(winning) if winning in tickets else None
                simulated_payout = 0
                if hit_index is not None:
                    published = self._extract_trifecta_payout(payload)
                    if published and published.get("combination") == winning:
                        units, extra = divmod(5000 // 100, len(tickets))
                        hit_units = units + (1 if hit_index < extra else 0)
                        simulated_payout = int(published["payout_per_100"]) * hit_units
                    else:
                        # Preserve older manually saved simulations when their
                        # source result payload did not retain the payout table.
                        old = payload.get("simulation_5000") if isinstance(payload, dict) else None
                        if (isinstance(old, dict) and old.get("hit") is True
                                and int(old.get("budget") or 0) == 5000
                                and int(old.get("ticket_count") or 0) == 28):
                            simulated_payout = max(0, int(old.get("payout") or 0))
                        else:
                            result["evaluated_without_simulation"] += 1
                            continue

                result["simulated_races"] += 1
                split_records.append({"date": str(race_date), "hit": int(hit_index is not None), "stake": 5000, "payout": simulated_payout})
                result["hits"] += int(hit_index is not None)
                result["misses"] += int(hit_index is None)
                result["stake"] += 5000
                result["payout"] += simulated_payout
                for collection, key, label in (
                    (venues, str(venue), "venue_code"),
                    (months, str(race_date)[:6], "month"),
                ):
                    bucket = collection.setdefault(key, {
                        label: key, "races": 0, "hits": 0, "misses": 0,
                        "stake": 0, "payout": 0
                    })
                    bucket["races"] += 1
                    bucket["hits"] += int(hit_index is not None)
                    bucket["misses"] += int(hit_index is None)
                    bucket["stake"] += 5000
                    bucket["payout"] += simulated_payout

            # Chronological holdout check: split eligible, simulated races into two equal-sized groups.
            ordered_split = sorted(split_records, key=lambda item: item["date"])
            midpoint = (len(ordered_split) + 1) // 2
            split_groups = {"early": ordered_split[:midpoint], "late": ordered_split[midpoint:]}
            result["period_split"] = {}
            for period_key, period_rows in split_groups.items():
                period_stake = sum(item["stake"] for item in period_rows)
                period_payout = sum(item["payout"] for item in period_rows)
                period_hits = sum(item["hit"] for item in period_rows)
                result["period_split"][period_key] = {
                    "label": "前半" if period_key == "early" else "後半",
                    "start_date": period_rows[0]["date"] if period_rows else None,
                    "end_date": period_rows[-1]["date"] if period_rows else None,
                    "races": len(period_rows), "hits": period_hits,
                    "misses": len(period_rows) - period_hits,
                    "stake": period_stake, "payout": period_payout,
                    "net": period_payout - period_stake,
                    "roi": round(period_payout / period_stake * 100, 1) if period_stake else None,
                    "hit_rate": round(period_hits / len(period_rows) * 100, 1) if period_rows else None,
                }
            result["period_split_note"] = "対象条件を満たした検証レースを日付順に並べ、件数がほぼ同数になるよう前半・後半に分割。別期間での再現性確認用であり、将来成績を保証しません。"
            result["net"] = result["payout"] - result["stake"]
            result["roi"] = round(result["payout"] / result["stake"] * 100, 1) if result["stake"] else None
            result["hit_rate"] = round(result["hits"] / result["simulated_races"] * 100, 1) if result["simulated_races"] else None
            for bucket in list(venues.values()) + list(months.values()):
                bucket["net"] = bucket["payout"] - bucket["stake"]
                bucket["roi"] = round(bucket["payout"] / bucket["stake"] * 100, 1) if bucket["stake"] else None
                bucket["hit_rate"] = round(bucket["hits"] / bucket["races"] * 100, 1) if bucket["races"] else None
            result["venue_stats"] = sorted(venues.values(), key=lambda x: int(x["venue_code"]))
            result["month_stats"] = sorted(months.values(), key=lambda x: x["month"], reverse=True)
        except (sqlite3.Error, TypeError, ValueError) as exc:
            result["enabled"] = False
            result["error"] = f"{type(exc).__name__}: {str(exc)[:180]}"
        return result

    def get_fund_performance(self):
        """Aggregate only explicitly saved purchase amounts and published payouts."""
        result = {"enabled": bool(self._db_available), "records": 0, "test_records": 0, "settled_records": 0, "pending_records": 0, "stake": 0, "payout": 0,
                  "net": 0, "roi": None, "venue_stats": [], "head_stats": [], "month_stats": []}
        if not self._db_available:
            return result
        try:
            with self._db_connect() as db:
                rows = db.execute("SELECT race_date,venue_code,stake,payout,heads_json,settled,record_type FROM fund_records").fetchall()
            venues, heads, months = {}, {}, {}
            for race_date, venue, stake, payout, heads_json, settled, record_type in rows:
                if str(record_type or "real").lower() == "test":
                    result["test_records"] += 1
                    continue
                result["records"] += 1
                if not bool(settled):
                    result["pending_records"] = int(result.get("pending_records", 0)) + 1
                    continue
                stake, payout = int(stake or 0), int(payout or 0)
                result["settled_records"] = int(result.get("settled_records", 0)) + 1
                result["stake"] += stake
                result["payout"] += payout
                bucket = venues.setdefault(str(venue), {"venue_code": str(venue), "records": 0, "stake": 0, "payout": 0})
                bucket["records"] += 1; bucket["stake"] += stake; bucket["payout"] += payout
                month = str(race_date or "")[:6]
                if len(month) == 6 and month.isdigit():
                    monthly = months.setdefault(month, {"month": month, "records": 0, "stake": 0, "payout": 0})
                    monthly["records"] += 1; monthly["stake"] += stake; monthly["payout"] += payout
                try:
                    selected = json.loads(heads_json or "[]")
                except (TypeError, ValueError):
                    selected = []
                for head in selected:
                    key = str(head)
                    item = heads.setdefault(key, {"head": int(head), "records": 0, "stake": 0, "payout": 0})
                    item["records"] += 1; item["stake"] += stake; item["payout"] += payout
            result["net"] = result["payout"] - result["stake"]
            result["roi"] = round(result["payout"] / result["stake"] * 100, 1) if result["stake"] else None
            for item in venues.values():
                item["net"] = item["payout"] - item["stake"]
                item["roi"] = round(item["payout"] / item["stake"] * 100, 1) if item["stake"] else None
            for item in heads.values():
                item["net"] = item["payout"] - item["stake"]
                item["roi"] = round(item["payout"] / item["stake"] * 100, 1) if item["stake"] else None
            result["venue_stats"] = sorted(venues.values(), key=lambda x: int(x["venue_code"]))
            result["head_stats"] = sorted(heads.values(), key=lambda x: x["head"])
            for item in months.values():
                item["net"] = item["payout"] - item["stake"]
                item["roi"] = round(item["payout"] / item["stake"] * 100, 1) if item["stake"] else None
            result["month_stats"] = sorted(months.values(), key=lambda x: x["month"], reverse=True)
        except (sqlite3.Error, TypeError, ValueError):
            result["enabled"] = False
            result["error"] = "購入・払戻実績の集計に失敗しました"
        return result

    def get_fund_record_details(self, limit=100):
        """Return read-only details for explicitly saved purchase records."""
        result = {"enabled": bool(self._db_available), "records": [], "count": 0}
        if not self._db_available:
            return result
        try:
            limit = max(1, min(int(limit or 100), 500))
            with self._db_connect() as db:
                rows = db.execute("""
                    SELECT record_key,race_date,venue_code,race_no,stake,payout,odds,
                           heads_json,tickets_json,actual_order_json,settlement_source,
                           settled,record_type,updated_at
                    FROM fund_records
                    ORDER BY race_date DESC, venue_code, race_no DESC
                    LIMIT ?
                """, (limit,)).fetchall()
            for row in rows:
                def _json_list(value):
                    try:
                        parsed = json.loads(value or "[]")
                        return parsed if isinstance(parsed, list) else []
                    except (TypeError, ValueError):
                        return []
                result["records"].append({
                    "record_key": row[0], "date": row[1], "venue": row[2],
                    "race": int(row[3]), "stake": int(row[4] or 0),
                    "payout": int(row[5] or 0), "odds": row[6],
                    "heads": _json_list(row[7]), "tickets": _json_list(row[8]),
                    "actual_order": _json_list(row[9]), "settlement_source": row[10],
                    "settled": bool(row[11]), "record_type": row[12] or "real",
                    "updated_at": row[13],
                })
            result["count"] = len(result["records"])
        except (sqlite3.Error, TypeError, ValueError):
            result["enabled"] = False
            result["error"] = "購入記録の詳細取得に失敗しました"
        return result

    @staticmethod
    def _extract_actual_order(data):
        """Extract finish order from v1 result racers, with trifecta payout fallback."""
        if not isinstance(data, dict):
            return None
        result = data.get("result") if isinstance(data.get("result"), dict) else data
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

    @staticmethod
    def _extract_trifecta_payout(data):
        """Return the winning trifecta and dividend per 100 yen when published."""
        if not isinstance(data, dict):
            return None
        result = data.get("result") if isinstance(data.get("result"), dict) else data
        payouts = result.get("payouts") if isinstance(result, dict) else None
        trifecta = payouts.get("trifecta") if isinstance(payouts, dict) else None
        if not isinstance(trifecta, list):
            return None
        for item in trifecta:
            if not isinstance(item, dict):
                continue
            combo = item.get("combination")
            if not isinstance(combo, str):
                continue
            parts = combo.replace("－", "-").replace("−", "-").split("-")
            try:
                lanes = [int(x.strip()) for x in parts]
                amount = int(item.get("payout", item.get("amount", item.get("refund"))))
            except (TypeError, ValueError):
                continue
            if len(lanes) == 3 and len(set(lanes)) == 3 and all(x in range(1, 7) for x in lanes) and amount >= 0:
                popularity = item.get("popularity", item.get("popularity_rank", item.get("ninki")))
                try:
                    popularity = int(popularity) if popularity is not None else None
                except (TypeError, ValueError):
                    popularity = None
                return {"combination": "-".join(map(str, lanes)), "payout_per_100": amount,
                        "popularity": popularity}
        return None

    def _evaluate_saved_prediction(self, race_date, venue, race_no, result_data):
        actual = self._extract_actual_order(result_data)
        if not actual or len(actual) < 3:
            return False
        actual_ticket = "-".join(str(x) for x in actual[:3])
        try:
            with self._db_connect() as db:
                row = db.execute(
                    "SELECT venue_code, heads_json, predicted_tickets_json FROM race_predictions WHERE race_date=? AND venue_code=? AND race_no=?",
                    (race_date, str(venue), int(race_no))
                ).fetchone()
                # Historical rows may use either "1" or "01" for the same venue.
                if not row:
                    candidates = db.execute(
                        "SELECT venue_code, heads_json, predicted_tickets_json FROM race_predictions WHERE race_date=? AND race_no=?",
                        (race_date, int(race_no))
                    ).fetchall()
                    wanted = str(venue).strip()
                    wanted_key = wanted.zfill(2) if wanted.isdigit() else wanted
                    row = next((item for item in candidates
                                if (str(item[0]).strip().zfill(2) if str(item[0]).strip().isdigit()
                                    else str(item[0]).strip()) == wanted_key), None)
                if not row:
                    return False
                prediction_venue = str(row[0])
                heads = json.loads(row[1])
                tickets = json.loads(row[2] or "[]")
                if not tickets and heads:
                    tickets = candidate_tickets([int(head) for head in heads])
                    db.execute(
                        "UPDATE race_predictions SET predicted_tickets_json=? WHERE race_date=? AND venue_code=? AND race_no=?",
                        (json.dumps(tickets, ensure_ascii=False), race_date, prediction_venue, int(race_no))
                    )
                top_head_hit = bool(heads and heads[0] == actual[0])
                candidate_head_hit = bool(heads and actual[0] in heads)
                rideside_hit = actual_ticket in set(tickets)
                db.execute("""INSERT INTO race_evaluations
                    (race_date, venue_code, race_no, actual_order_json, head_hit, head_candidate_hit, rideside_hit, evaluated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(race_date, venue_code, race_no) DO UPDATE SET
                    actual_order_json=excluded.actual_order_json, head_hit=excluded.head_hit,
                    head_candidate_hit=excluded.head_candidate_hit, rideside_hit=excluded.rideside_hit,
                    evaluated_at=excluded.evaluated_at""",
                    (race_date, prediction_venue, int(race_no), json.dumps(actual),
                     int(top_head_hit), int(candidate_head_hit), int(rideside_hit),
                     datetime.now(ZoneInfo("Asia/Tokyo")).isoformat()))
            return True
        except (sqlite3.Error, ValueError, TypeError):
            return False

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
                if (str(venue_code), int(race_no)) in evaluated_keys:
                    skipped += 1
                    continue
                try:
                    result_data = json.loads(raw_result)
                except (TypeError, ValueError):
                    skipped += 1
                    continue
                self._evaluate_saved_scenarios(race_date, str(venue_code), int(race_no), result_data)
                if self._evaluate_saved_prediction(race_date, str(venue_code), int(race_no), result_data):
                    evaluated += 1
                else:
                    skipped += 1
            return {"matched": matched, "evaluated": evaluated, "skipped": skipped,
                    "date": race_date, "source": "saved_database_results"}
        except (sqlite3.Error, TypeError, ValueError) as exc:
            logger.exception("SAVED_RESULT_RECONCILIATION_FAILED date=%s", race_date)
            return {"matched": 0, "evaluated": 0, "skipped": 0,
                    "date": race_date, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}


    def _fetch_pending_result_rows(self, query: str, params: list):
        """Run the pending-result DB read outside the async event loop."""
        with self._db_connect() as db:
            return db.execute(query, params).fetchall()

    async def refresh_boaters_results(self, limit: int = 50, race_date: str | None = None):
        """Fetch saved prediction results with bounded concurrency and cached daily feeds."""
        if not self._db_available:
            return {"fetched": 0, "evaluated": 0, "source": "BOATERS", "error": "database_unavailable"}
        max_refresh = max(1, min(int(limit), 200))
        if race_date is not None:
            if not re.fullmatch(r"\d{8}", str(race_date)):
                raise ValueError("日付はYYYYMMDD形式で指定してください。")
            datetime.strptime(str(race_date), "%Y%m%d")
        query = """
            SELECT p.race_date, p.venue_code, p.race_no
            FROM race_predictions p
            LEFT JOIN race_evaluations e
              ON e.race_date=p.race_date AND e.venue_code=p.venue_code AND e.race_no=p.race_no
            WHERE e.race_date IS NULL
        """
        params = []
        if race_date is not None:
            query += " AND p.race_date=?"
            params.append(str(race_date))
        query += " ORDER BY p.race_date DESC, p.venue_code, p.race_no LIMIT ?"
        params.append(max_refresh)
        rows = await asyncio.to_thread(self._fetch_pending_result_rows, query, params)

        fetched = evaluated = attempted = processed = 0
        diagnostics = {"attempted": 0, "result_not_published": 0, "result_pages_ok": 0,
                       "orders_parsed": 0, "http_errors": 0, "missing_slug": 0,
                       "skipped_in_progress": 0, "evaluated": 0,
                       "result_feed_pages_ok": 0, "result_feed_orders_parsed": 0,
                       "result_feed_missing": 0}
        error_samples = []
        not_published_samples = []
        in_progress_samples = []
        http_error_samples = []
        missing_slug_samples = []
        self._boaters_result_refresh_status = {"running": True, "date": race_date, "diagnostics": diagnostics,
                                               "errors": [], "processed": 0, "total": len(rows),
                                               "fetched": 0, "evaluated": 0,
                                               "current_race": None, "progress_percent": 0,
                                               "updated_at": datetime.now(ZoneInfo("Asia/Tokyo")).isoformat()}
        errors = []
        today = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
        date_keys = sorted({str(row[0]) for row in rows if str(row[0]) <= today})
        progress_cache = {}
        if today in date_keys:
            try:
                progress_cache[today] = await self._load_official_race_progress(today)
            except (httpx.HTTPError, ValueError, TypeError):
                progress_cache[today] = {}

        # Load each daily result feed once before processing races. This avoids
        # duplicate concurrent downloads for the same date.
        async def load_daily_payload(date_text):
            try:
                return await self._load_results_payload(date_text)
            except Exception as feed_exc:
                logger.exception(
                    "RESULT_FEED_UNAVAILABLE date=%s error=%s detail=%s",
                    date_text, type(feed_exc).__name__, str(feed_exc)[:300],
                )
                return {}
        payload_values = await asyncio.gather(*(load_daily_payload(key) for key in date_keys))
        results_payload_cache = dict(zip(date_keys, payload_values))

        semaphore = asyncio.Semaphore(5)
        attempt_lock = asyncio.Lock()
        progress_lock = asyncio.Lock()
        boaters_blocked = asyncio.Event()
        async with httpx.AsyncClient(
                                     timeout=httpx.Timeout(6.0, connect=2.5),
                                     limits=httpx.Limits(max_connections=6, max_keepalive_connections=3),
                                     follow_redirects=True,
                                     headers={"User-Agent": "Mozilla/5.0 (compatible; BOATAI/1.0)"}) as client:
            async def process_row(row):
                nonlocal fetched, evaluated, attempted, processed
                race_date_value, venue_code, race_no = row
                date_text = str(race_date_value)
                race_label = f"{date_text}-{venue_code}-{race_no}R"
                async with semaphore:
                    try:
                        if date_text > today:
                            return
                        if date_text == today:
                            venue_progress = progress_cache.get(date_text, {}).get(str(venue_code))
                            if venue_progress:
                                current_race = int(venue_progress["current_race"])
                                progress = venue_progress.get("progress")
                                if int(race_no) > current_race or (
                                    int(race_no) == current_race and progress in ("発売開始前", "発売中", "レース中")
                                ):
                                    diagnostics["skipped_in_progress"] += 1
                                    if len(in_progress_samples) < 20:
                                        in_progress_samples.append(race_label)
                                    return

                        payload = results_payload_cache.get(date_text) or {}
                        stadium_data = (((payload.get("programs") or {}).get("stadiums") or {})
                                        .get(str(int(venue_code))) or {})
                        race_data = (stadium_data.get("races") or {}).get(str(int(race_no))) or {}
                        feed_result = race_data.get("result") if isinstance(race_data, dict) else None
                        feed_order = self._extract_actual_order(feed_result)
                        if not feed_order or len(feed_order) < 3:
                            diagnostics["result_feed_missing"] += 1
                        if feed_order and len(feed_order) >= 3:
                            result_data = {
                                **feed_result,
                                "source": "Boatrace Open API result feed",
                                "source_url": f"https://boatraceopenapi.github.io/api/v1/{date_text[:4]}/{date_text}.json",
                            }
                            diagnostics["result_feed_pages_ok"] += 1
                            diagnostics["result_feed_orders_parsed"] += 1
                            if await asyncio.to_thread(self._save_race_result, date_text, str(venue_code), int(race_no), result_data):
                                fetched += 1
                                evaluated += 1
                                diagnostics["evaluated"] = evaluated
                                self._boaters_result_refresh_status.update({"fetched": fetched, "evaluated": evaluated})
                            return

                        async with attempt_lock:
                            if attempted >= max_refresh:
                                return
                            attempted += 1
                            diagnostics["attempted"] = attempted

                        slug = BOATERS_SLUGS.get(int(venue_code))
                        if not slug:
                            diagnostics["missing_slug"] += 1
                            if len(missing_slug_samples) < 20:
                                missing_slug_samples.append(race_label)
                            return
                        if len(date_text) != 8:
                            return
                        if boaters_blocked.is_set():
                            return
                        url = f"https://boaters-boatrace.com/race/{slug}/{date_text[:4]}-{date_text[4:6]}-{date_text[6:]}/{int(race_no)}R/race-result"
                        response = await client.get(url)
                        if response.status_code == 404:
                            diagnostics["result_not_published"] += 1
                            if len(not_published_samples) < 20:
                                not_published_samples.append(race_label)
                            return
                        response.raise_for_status()
                        diagnostics["result_pages_ok"] += 1
                        parser = _BoatersTableParser()
                        parser.feed(response.text)
                        order = parser.finish_order()
                        if not order:
                            diagnostics["parse_empty"] = diagnostics.get("parse_empty", 0) + 1
                            if len(error_samples) < 8:
                                error_samples.append({"race": race_label,
                                                      "reason": "result_page_loaded_but_finish_order_not_found",
                                                      "table_rows": parser.rows[:8]})
                            return
                        result_data = {
                            "racers": {
                                str(lane): {"entry_number": lane, "place_number": rank}
                                for rank, lane in enumerate(order, start=1)
                            },
                            "source": "BOATERS",
                            "source_url": url,
                        }
                        diagnostics["orders_parsed"] += 1
                        if await asyncio.to_thread(self._save_race_result, date_text, str(venue_code), int(race_no), result_data):
                            fetched += 1
                            self._boaters_result_refresh_status["fetched"] = fetched
                            if await asyncio.to_thread(self._evaluate_saved_prediction, date_text, str(venue_code), int(race_no), result_data):
                                evaluated += 1
                                diagnostics["evaluated"] = evaluated
                                self._boaters_result_refresh_status["evaluated"] = evaluated
                    except httpx.HTTPStatusError as exc:
                        diagnostics["http_errors"] += 1
                        if exc.response.status_code == 403:
                            boaters_blocked.set()
                            diagnostics["boaters_blocked_403"] = 1
                        detail = f"{race_label}: HTTP {exc.response.status_code}"
                        errors.append(detail)
                        if len(http_error_samples) < 20:
                            http_error_samples.append(detail)
                    except (httpx.HTTPError, ValueError, TypeError) as exc:
                        diagnostics["http_errors"] += 1
                        detail = f"{race_label}: {type(exc).__name__}"
                        errors.append(detail)
                        if len(http_error_samples) < 20:
                            http_error_samples.append(detail)
                    finally:
                        async with progress_lock:
                            processed += 1
                            self._boaters_result_refresh_status.update({
                                "processed": processed,
                                "total": len(rows),
                                "current_race": race_label,
                                "progress_percent": int(processed / max(1, len(rows)) * 100),
                                "updated_at": datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(),
                            })

            await asyncio.gather(*(process_row(row) for row in rows))

        result = {"fetched": fetched, "evaluated": evaluated, "source": "BOATERS",
                  "diagnostics": diagnostics, "errors": errors[:10], "parse_samples": error_samples,
                  "not_published_samples": not_published_samples,
                  "in_progress_samples": in_progress_samples,
                  "http_error_samples": http_error_samples,
                  "missing_slug_samples": missing_slug_samples}
        self._boaters_result_refresh_status = {"running": False, "date": race_date, **result,
                                               "processed": processed, "total": len(rows),
                                               "progress_percent": 100,
                                               "updated_at": datetime.now(ZoneInfo("Asia/Tokyo")).isoformat()}
        return result

    async def refresh_boaters_fund_settlements(self, race_date: str | None = None, limit: int = 50):
        """Settle pending or previously auto-settled fund records from BOATERS results."""
        if not self._db_available:
            return {"fetched": 0, "settled": 0, "settlements": [], "source": "BOATERS"}
        target = race_date or datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
        try:
            parsed = datetime.strptime(target, "%Y%m%d").date()
        except (TypeError, ValueError):
            raise ProviderNotConfigured("日付はYYYYMMDD形式で指定してください。")
        if parsed > datetime.now(ZoneInfo("Asia/Tokyo")).date() or (datetime.now(ZoneInfo("Asia/Tokyo")).date() - parsed).days > 30:
            raise ProviderNotConfigured("BOATERS精算の対象は今日から過去30日以内です。")
        with self._db_connect() as db:
            rows = db.execute("""
                SELECT record_key, venue_code, race_no, tickets_json, settled, settlement_source
                FROM fund_records
                WHERE race_date=? AND (settled=0 OR settlement_source='published-trifecta-result' OR payout=0)
                ORDER BY venue_code, race_no
                LIMIT ?
            """, (target, max(1, min(int(limit), 100)))).fetchall()
        diagnostics = {
            "target_records": len(rows), "checked_records": 0,
            "result_pages_ok": 0, "result_not_published": 0,
            "missing_trifecta": 0, "invalid_ticket_data": 0,
            "unsupported_venue": 0, "request_errors": 0,
            "http_status_errors": 0, "timeout_errors": 0,
            "last_error_type": None, "last_http_status": None,
        }
        fetched = settled = 0
        settlements = []
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True,
                                     headers={"User-Agent": "Mozilla/5.0 (compatible; KRESTIVA-AI/1.0)"}) as client:
            for record_key, venue_code, race_no, tickets_json, was_settled, old_source in rows:
                diagnostics["checked_records"] += 1
                try:
                    venue_no, race_number = int(venue_code), int(race_no)
                    slug = BOATERS_SLUGS.get(venue_no)
                    if not slug:
                        diagnostics["unsupported_venue"] += 1
                        continue
                    url = f"https://boaters-boatrace.com/race/{slug}/{target[:4]}-{target[4:6]}-{target[6:]}/{race_number}R/race-result"
                    response = await client.get(url)
                    if response.status_code == 404:
                        diagnostics["result_not_published"] += 1
                        continue
                    response.raise_for_status()
                    diagnostics["result_pages_ok"] += 1
                    parser = _BoatersTableParser()
                    parser.feed(response.text)
                    trifecta = parser.trifecta_payout()
                    order = parser.finish_order()
                    # A published 3連単 combination itself encodes 1st-2nd-3rd.
                    # Use it only when the separate finish-order table is unavailable.
                    if (not order or len(order) < 3) and trifecta:
                        order = [int(part) for part in trifecta["combination"].split("-")]
                    if not order or len(order) < 3 or not trifecta:
                        diagnostics["missing_trifecta"] += 1
                        continue
                    winning = "-".join(str(x) for x in order[:3])
                    if winning != trifecta["combination"]:
                        diagnostics["missing_trifecta"] += 1
                        continue
                    try:
                        tickets = json.loads(tickets_json or "[]")
                    except (TypeError, ValueError):
                        diagnostics["invalid_ticket_data"] += 1
                        continue
                    if not isinstance(tickets, list) or not tickets:
                        diagnostics["invalid_ticket_data"] += 1
                        continue
                    payout = 0
                    valid = True
                    for ticket in tickets:
                        if not isinstance(ticket, dict):
                            valid = False
                            break
                        combination = re.sub(r"\s+", "", str(ticket.get("ticket") or ""))
                        if not re.fullmatch(r"[1-6]-[1-6]-[1-6]", combination) or len(set(combination.split("-"))) != 3:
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
                        if combination == winning:
                            payout += amount * int(trifecta["payout_per_100"]) // 100
                    if not valid:
                        diagnostics["invalid_ticket_data"] += 1
                        continue
                    fetched += 1
                    collected_at = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
                    with self._db_connect() as db:
                        result = db.execute("""
                            UPDATE fund_records
                            SET payout=?, actual_order_json=?, settlement_source='BOATERS',
                                settled=1, updated_at=?
                            WHERE record_key=? AND (settled=0 OR settlement_source='published-trifecta-result' OR payout=0)
                        """, (payout, json.dumps(order, ensure_ascii=False), collected_at, record_key))
                    if getattr(result, "rowcount", 1) != 0:
                        settled += 1
                        settlements.append({
                            "venue_code": venue_no, "race_no": race_number,
                            "actual_order": order, "trifecta": trifecta,
                            "payout": payout,
                            "settlement_source": "BOATERS",
                        })
                except httpx.HTTPStatusError as exc:
                    diagnostics["request_errors"] += 1
                    diagnostics["http_status_errors"] += 1
                    diagnostics["last_error_type"] = type(exc).__name__
                    diagnostics["last_http_status"] = int(exc.response.status_code)
                    logger.warning("BOATERS_FUND_SETTLEMENT_HTTP_FAILED key=%s status=%s", record_key, exc.response.status_code)
                except httpx.TimeoutException as exc:
                    diagnostics["request_errors"] += 1
                    diagnostics["timeout_errors"] += 1
                    diagnostics["last_error_type"] = type(exc).__name__
                    logger.warning("BOATERS_FUND_SETTLEMENT_TIMEOUT key=%s", record_key)
                except (httpx.HTTPError, ValueError, TypeError, sqlite3.Error) as exc:
                    diagnostics["request_errors"] += 1
                    diagnostics["last_error_type"] = type(exc).__name__
                    logger.warning("BOATERS_FUND_SETTLEMENT_FAILED key=%s error=%s", record_key, type(exc).__name__)
        return {"fetched": fetched, "settled": settled, "settlements": settlements,
                "diagnostics": diagnostics, "source": "BOATERS"}

    async def refresh_prediction_results_from_archive(self, limit: int = 100, race_date: str | None = None):
        """Import published finish orders, optionally restricted to one race date."""
        if not self._db_available:
            return {"fetched": 0, "source": "Boatrace Open API Results v3"}
        target_race_date = str(race_date) if race_date is not None else None
        if target_race_date is not None:
            if not re.fullmatch(r"\d{8}", target_race_date):
                raise ValueError("日付はYYYYMMDD形式で指定してください。")
            datetime.strptime(target_race_date, "%Y%m%d")
        query = """
            SELECT p.race_date, p.venue_code, p.race_no, r.result_json
            FROM race_predictions p
            LEFT JOIN race_evaluations e
              ON e.race_date=p.race_date AND e.venue_code=p.venue_code AND e.race_no=p.race_no
            LEFT JOIN race_results r
              ON r.race_date=p.race_date AND r.venue_code=p.venue_code AND r.race_no=p.race_no
            WHERE e.race_no IS NULL
        """
        params = []
        if race_date is not None:
            query += " AND p.race_date=?"
            params.append(str(race_date))
        query += " ORDER BY p.race_date DESC, p.venue_code, p.race_no LIMIT ?"
        params.append(max(1, min(int(limit), 288)))
        with self._db_connect() as db:
            rows = db.execute(query, params).fetchall()

        fetched = 0
        reevaluated_saved_results = 0
        diagnostics = {
            "pending_rows": len(rows),
            "saved_result_present": 0,
            "saved_result_json_invalid": 0,
            "saved_result_order_missing": 0,
            "saved_result_evaluation_failed": 0,
            "archive_result_missing": 0,
            "archive_result_invalid": 0,
            "archive_saved": 0,
            "archive_fetch_failed": 0,
        }
        checked_dates = set()
        payout_results_by_date = {}
        payout_page_diagnostics = {"pages_fetched": 0, "results_imported": 0, "fetch_errors": []}
        pending_payout_rows = []
        for row_date, venue_code, race_no, saved_result_json in rows:
            race_date = str(row_date or "").strip()
            # Only request a results archive for a real calendar date in YYYYMMDD.
            # Legacy/corrupt rows must not turn into malformed upstream URLs.
            if not re.fullmatch(r"\d{8}", race_date):
                continue
            try:
                datetime.strptime(race_date, "%Y%m%d")
                venue_number = int(venue_code)
                race_number = int(race_no)
            except (TypeError, ValueError):
                continue
            if venue_number not in range(1, 25) or race_number not in range(1, 13):
                continue

            # Repair evaluations from result payloads already persisted in the DB
            # before making another upstream request. This recovers rows where the
            # result was saved successfully but its evaluation was not.
            if saved_result_json:
                diagnostics["saved_result_present"] += 1
                try:
                    saved_result_data = json.loads(saved_result_json)
                except (TypeError, ValueError, json.JSONDecodeError):
                    saved_result_data = None
                    diagnostics["saved_result_json_invalid"] += 1
                if isinstance(saved_result_data, dict):
                    actual_from_saved = self._extract_actual_order(saved_result_data)
                    if not actual_from_saved or len(actual_from_saved) < 3:
                        diagnostics["saved_result_order_missing"] += 1
                    elif self._evaluate_saved_prediction(
                        race_date, str(venue_code), race_number, saved_result_data
                    ):
                        reevaluated_saved_results += 1
                        continue
                    else:
                        diagnostics["saved_result_evaluation_failed"] += 1

            if race_date not in checked_dates:
                checked_dates.add(race_date)
                try:
                    # The server worker polls every few minutes. Bypass the
                    # 30-minute date cache so results published since the
                    # previous poll are visible without an open Safari tab.
                    self._results_payload_cache.pop(race_date, None)
                    self._results_payload_cache[race_date] = {
                        "payload": await self._load_results_payload(race_date),
                        "loaded_at": monotonic(),
                    }
                except (httpx.HTTPError, ValueError, TypeError):
                    diagnostics["archive_fetch_failed"] += 1
                    continue
            archive = self._results_payload_cache.get(race_date, {}).get("payload") or {}
            stadiums = ((archive.get("programs") or {}).get("stadiums") or {})
            stadium = stadiums.get(str(venue_code)) or stadiums.get(str(venue_number))
            races = (stadium or {}).get("races") or {}
            race = races.get(str(race_number)) or {}
            result = race.get("result") if isinstance(race, dict) else None
            if not isinstance(result, dict):
                diagnostics["archive_result_missing"] += 1
                pending_payout_rows.append((race_date, str(venue_code), race_number))
                continue
            racers = result.get("racers") or {}
            if not isinstance(racers, (dict, list)):
                diagnostics["archive_result_invalid"] += 1
                continue
            result_data = {
                "result": result,
                "source": "Boatrace Open API Results v3 (非公式)",
            }
            actual = self._extract_actual_order(result_data)
            if actual and len(actual) >= 3:
                if self._save_race_result(race_date, str(venue_code), race_number, result_data):
                    fetched += 1
                    diagnostics["archive_saved"] += 1
                else:
                    diagnostics["saved_result_evaluation_failed"] += 1
            else:
                diagnostics["archive_result_invalid"] += 1
                pending_payout_rows.append((race_date, str(venue_code), race_number))

        # The official daily payout page may publish a winning trifecta before
        # the unofficial JSON archive catches up. The ordered combination is
        # sufficient to evaluate the first three places.
        if pending_payout_rows:
            for pending_date in sorted({item[0] for item in pending_payout_rows}):
                try:
                    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True,
                                                 headers={"User-Agent": "Mozilla/5.0"}) as client:
                        response = await client.get(
                            f"https://www.boatrace.jp/owpc/pc/race/pay?hd={pending_date}"
                        )
                        response.raise_for_status()
                    payout_parser = _OfficialPayoutTableParser(BOAT_RACE_VENUE_NAMES.values())
                    payout_parser.feed(response.text)
                    payout_results_by_date[pending_date] = payout_parser.results()
                    payout_page_diagnostics["pages_fetched"] += 1
                except (httpx.HTTPError, ValueError, TypeError) as exc:
                    payout_page_diagnostics["fetch_errors"].append(
                        f"{pending_date}: {type(exc).__name__}"
                    )
                    payout_results_by_date[pending_date] = {}

            for pending_date, venue_code, race_number in pending_payout_rows:
                venue_name = BOAT_RACE_VENUE_NAMES.get(int(venue_code))
                payout = (payout_results_by_date.get(pending_date) or {}).get((venue_name, race_number))
                if not payout:
                    continue
                result_data = {
                    "result": {
                        "payouts": {
                            "trifecta": [{
                                "combination": payout["combination"],
                                "payout": payout["payout"],
                                "popularity": payout.get("popularity"),
                            }]
                        }
                    },
                    "source": "BOATRACE official daily payout page",
                    "source_url": f"https://www.boatrace.jp/owpc/pc/race/pay?hd={pending_date}",
                }
                if self._save_race_result(pending_date, venue_code, race_number, result_data):
                    fetched += 1
                    payout_page_diagnostics["results_imported"] += 1

        # The public results feed can lag or omit individual races. Use the
        # existing BOATERS result-page parser as a fallback for predictions
        # that are still unevaluated after the archive pass.
        fallback = {"fetched": 0, "evaluated": 0, "source": "BOATERS",
                    "diagnostics": {}, "errors": []}
        if target_race_date is not None and (diagnostics["archive_result_missing"]
                                      or diagnostics["archive_result_invalid"]
                                      or diagnostics["archive_fetch_failed"]):
            try:
                fallback = await self.refresh_boaters_results(
                    limit=min(50, max(1, diagnostics["pending_rows"])),
                    race_date=target_race_date,
                )
            except (httpx.HTTPError, ValueError, TypeError) as exc:
                fallback = {"fetched": 0, "evaluated": 0, "source": "BOATERS",
                            "diagnostics": {}, "errors": [type(exc).__name__]}
        return {
            "fetched": fetched + int(fallback.get("fetched") or 0),
            "reevaluated_saved_results": reevaluated_saved_results,
            "checked_dates": len(checked_dates),
            "diagnostics": diagnostics,
            "official_payout_page": payout_page_diagnostics,
            "fallback": fallback,
            "source": "Boatrace Open API Results v1 + BOATRACE official payout page + BOATERS fallback",
            "note": "保存済み結果を再検証し、公式アーカイブにないレースはBOATERSの結果ページで補完します。",
        }

    def _get_prediction_audit_uncached(self, limit: int = 50, race_date: str | None = None):
        """Return recent predictions, optionally scoped to a single race date."""
        status = self.get_prediction_performance(race_date=race_date)
        status["items"] = []
        status["audit_date"] = race_date
        if not self._db_available:
            return status
        try:
            query = """
                SELECT p.race_date, p.venue_code, p.race_no, p.heads_json,
                       p.ranking_json, p.scenarios_json, p.predicted_tickets_json,
                       p.feature_evidence_json, p.prediction_source, p.saved_at,
                       r.result_json, r.source, r.collected_at,
                       pc.payload_json AS popularity_payload_json,
                       e.actual_order_json, e.head_hit, e.head_candidate_hit, e.rideside_hit, e.evaluated_at
                FROM race_predictions p
                LEFT JOIN race_results r
                  ON r.race_date=p.race_date AND r.venue_code=p.venue_code AND r.race_no=p.race_no
                LEFT JOIN race_evaluations e
                  ON e.race_date=p.race_date AND e.venue_code=p.venue_code AND e.race_no=p.race_no
                LEFT JOIN race_popularity_cache pc
                  ON pc.race_date=p.race_date AND pc.venue_code=p.venue_code AND pc.race_no=p.race_no
            """
            params = []
            if race_date is not None:
                query += " WHERE p.race_date=?"
                params.append(str(race_date))
            query += " ORDER BY p.race_date DESC, p.venue_code, p.race_no LIMIT ?"
            params.append(max(1, min(int(limit), 288)))
            with self._db_connect() as db:
                db.row_factory = sqlite3.Row
                rows = db.execute(query, params).fetchall()
            for row in rows:
                result_payload = json.loads(row["result_json"]) if row["result_json"] else None
                actual = json.loads(row["actual_order_json"]) if row["actual_order_json"] else None
                parsed = self._extract_actual_order(result_payload) if result_payload else None
                result_trifecta = None
                if isinstance(result_payload, dict):
                    result_trifecta = (
                        (result_payload.get("payouts") or {}).get("trifecta")
                        if isinstance(result_payload.get("payouts"), dict)
                        else (((result_payload.get("result") or {}).get("payouts") or {}).get("trifecta")
                              if isinstance(result_payload.get("result"), dict) else None)
                    )
                popularity_payload = json.loads(row["popularity_payload_json"]) if row["popularity_payload_json"] else None
                cached_trifecta = (
                    (popularity_payload.get("payouts") or {}).get("trifecta")
                    if isinstance(popularity_payload, dict) and isinstance(popularity_payload.get("payouts"), dict)
                    else None
                )
                if cached_trifecta:
                    base_entries = result_trifecta if isinstance(result_trifecta, list) else (
                        list(result_trifecta.values()) if isinstance(result_trifecta, dict) else []
                    )
                    cache_entries = cached_trifecta if isinstance(cached_trifecta, list) else (
                        list(cached_trifecta.values()) if isinstance(cached_trifecta, dict) else []
                    )
                    for base in base_entries:
                        if not isinstance(base, dict):
                            continue
                        for cached in cache_entries:
                            if not isinstance(cached, dict):
                                continue
                            base_combo = str(base.get("combination") or base.get("ticket") or "").replace("－", "-")
                            cached_combo = str(cached.get("combination") or cached.get("ticket") or "").replace("－", "-")
                            if base_combo == cached_combo and cached.get("popularity") is not None:
                                base["popularity"] = cached["popularity"]
                    if not base_entries:
                        result_trifecta = cache_entries
                # A stale/incomplete result payload is not proof of a race result.
                # Treat it as pending until a valid finish order can be parsed.
                state = "evaluated" if actual else ("waiting_result" if result_payload else "waiting_result")
                prediction_day = datetime.strptime(row["race_date"], "%Y%m%d").date()
                today_jst = datetime.now(ZoneInfo("Asia/Tokyo")).date()
                if state != "evaluated":
                    if prediction_day > today_jst:
                        state = "not_started"
                    elif prediction_day < today_jst:
                        state = "result_unavailable"
                status["items"].append({
                    "race_date": row["race_date"], "venue_code": row["venue_code"],
                    "race_no": row["race_no"], "predicted_heads": json.loads(row["heads_json"]),
                    "predicted_tickets": json.loads(row["predicted_tickets_json"] or "[]"),
                    "feature_evidence": json.loads(row["feature_evidence_json"] or "{}"),
                    "prediction_source": row["prediction_source"] or "legacy",
                    "predicted_ranking": [
                        {"boat": item.get("boat"), "score_percent": item.get("score_percent")}
                        for item in (json.loads(row["ranking_json"]) if row["ranking_json"] else [])
                        if isinstance(item, dict)
                    ][:6],
                    "actual_order": actual or parsed, "head_hit": bool(row["head_hit"]) if row["head_hit"] is not None else None,
                    "head_candidate_hit": bool(row["head_candidate_hit"]) if row["head_candidate_hit"] is not None else None,
                    "rideside_hit": bool(row["rideside_hit"]) if row["rideside_hit"] is not None else None,
                    "state": state, "saved_at": row["saved_at"], "result_source": row["source"],
                    "result_collected_at": row["collected_at"], "evaluated_at": row["evaluated_at"],
                    "result_payload_keys": list(result_payload.keys()) if isinstance(result_payload, dict) else None,
                    "result_racers_sample": (
                        {str(k): {kk: vv for kk, vv in v.items() if kk in
                         ("entry_number", "place_number", "place_number_source", "rank", "boat", "lane")}
                         for k, v in list((result_payload.get("racers") or {}).items())[:6]
                         if isinstance(v, dict)}
                        if isinstance(result_payload, dict) and isinstance(result_payload.get("racers"), dict)
                        else None
                    ),
                    "result_payouts_trifecta": result_trifecta
                })
        except (sqlite3.Error, ValueError, TypeError):
            status["audit_error"] = "検証データの読み込みに失敗しました"
        return status

    def get_prediction_audit(self, limit: int = 50, race_date: str | None = None):
        """Return a short-lived cached audit snapshot to avoid repeated full-history scans."""
        cache_key = (max(1, min(int(limit), 288)), str(race_date) if race_date is not None else None)
        now = monotonic()
        cache = getattr(self, "_prediction_audit_cache", None)
        if cache is None:
            cache = {}
            self._prediction_audit_cache = cache
            self._prediction_audit_cache_lock = __import__("threading").RLock()
        lock = self._prediction_audit_cache_lock
        with lock:
            cached = cache.get(cache_key)
            if cached and now - cached[0] < 12:
                return copy.deepcopy(cached[1])
        result = self._get_prediction_audit_uncached(limit, race_date)
        with lock:
            cache[cache_key] = (monotonic(), copy.deepcopy(result))
            # Keep memory bounded across many date filters.
            if len(cache) > 24:
                oldest = sorted(cache, key=lambda key: cache[key][0])[:len(cache) - 24]
                for key in oldest:
                    cache.pop(key, None)
        return result

    async def _load_official_race_progress(self, race_date: str):
        """Fetch official venue progress once per date; refresh the live sales state every 30 seconds."""
        cached = self._official_index_cache.get(race_date)
        if cached and monotonic() - cached["loaded_at"] < 30:
            return cached["venues"]
        async with self._official_index_lock:
            cached = self._official_index_cache.get(race_date)
            if cached and monotonic() - cached["loaded_at"] < 30:
                return cached["venues"]
            url = f"https://www.boatrace.jp/owpc/pc/race/index?hd={race_date}"
            headers = {
                "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Version/17.0 Mobile/15E148 Safari/604.1",
                "Accept-Language": "ja-JP,ja;q=0.9,en;q=0.8",
            }
            async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True, headers=headers) as client:
                response = await client.get(url)
                response.raise_for_status()
            parser = _OfficialRaceIndexParser()
            parser.feed(response.text)
            venues = {}
            for row in parser.rows:
                text = row["text"]
                for venue_no in range(1, 25):
                    venue_name = BOAT_RACE_VENUE_NAMES[venue_no]
                    has_venue = venue_name in text or any(
                        re.search(rf"(?:[?&])jcd={venue_no:02d}(?:&|$)", link)
                        for link in row["links"]
                    )
                    if has_venue:
                        # Official index markup varies slightly between venues/days.
                        # Normalize whitespace and accept both "1R以降" and "1R ～" forms.
                        normalized = re.sub(r"\s+", "", text)
                        match = re.search(r"(\d{1,2})R(?:以降|~|〜|～)?(発売開始前|発売中|レース中|終了)", normalized)
                        if not match:
                            match = re.search(r"(\d{1,2})R(?:以降|~|〜|～)?(発売開始前|発売中|レース中|終了)", text)
                        if match:
                            venues[str(venue_no)] = {
                                "current_race": int(match.group(1)),
                                "progress": match.group(2),
                                "row_text": text[:240],
                            }
            self._official_index_cache[race_date] = {"loaded_at": monotonic(), "venues": venues}
            return venues

    async def enrich_prediction_audit_status(self, status):
        """Use the program feed's scheduled closing times to label pending races."""
        now_jst = datetime.now(ZoneInfo("Asia/Tokyo"))
        payloads = {}
        official_progress = {}
        for item in status.get("items", []):
            if item.get("state") == "evaluated":
                continue
            race_date = str(item.get("race_date") or "")
            venue_code = str(item.get("venue_code") or "")
            try:
                day = datetime.strptime(race_date, "%Y%m%d").date()
            except ValueError:
                item["state"] = "result_unavailable"
                continue
            if day > now_jst.date():
                item["state"] = "not_started"
                continue
            if day < now_jst.date():
                item["state"] = "result_unavailable"
                continue
            # The official race index exposes the venue's current race/progress.
            # It is more useful than the open feed's ticket-deadline field for
            # distinguishing future races from the currently active race.
            try:
                if race_date not in official_progress:
                    official_progress[race_date] = await self._load_official_race_progress(race_date)
                progress = official_progress[race_date].get(venue_code)
                if progress:
                    race_no = int(item.get("race_no"))
                    current_race = progress["current_race"]
                    if race_no > current_race:
                        item["state"] = "not_started"
                        item["official_progress"] = progress["progress"]
                        continue
                    if race_no == current_race:
                        state_by_progress = {
                            "発売開始前": "not_started",
                            "発売中": "on_sale",
                            "レース中": "in_race",
                            "終了": "waiting_result",
                        }
                        item["state"] = state_by_progress.get(progress["progress"], "race_status_unknown")
                        item["official_progress"] = progress["progress"]
                        continue
                    item["state"] = "waiting_result"
                    item["official_progress"] = progress["progress"]
                    continue
            except (httpx.HTTPError, ValueError, TypeError, AttributeError):
                pass
            try:
                if race_date not in payloads:
                    payloads[race_date] = await self._load_payload(race_date)
                stadium = ((payloads[race_date].get("programs") or {}).get("stadiums") or {}).get(venue_code) or {}
                race = (stadium.get("races") or {}).get(str(item.get("race_no"))) or {}
                closed = race.get("closed_at") or ""
                close_dt = None
                if "T" in closed:
                    close_dt = datetime.fromisoformat(closed.replace("Z", "+00:00"))
                    if close_dt.tzinfo is None:
                        close_dt = close_dt.replace(tzinfo=ZoneInfo("Asia/Tokyo"))
                    close_dt = close_dt.astimezone(ZoneInfo("Asia/Tokyo"))
                elif len(closed) >= 5 and ":" in closed:
                    close_dt = datetime.combine(day, datetime.strptime(closed[-5:], "%H:%M").time(), tzinfo=ZoneInfo("Asia/Tokyo"))
                if close_dt:
                    item["state"] = "not_started" if now_jst < close_dt else "race_status_unknown"
                else:
                    # No schedule time was supplied by the feed. Do not imply
                    # that the race has started or that a result is overdue.
                    item["state"] = "schedule_unknown"
                item["scheduled_close"] = closed or None
            except (httpx.HTTPError, ValueError, TypeError, AttributeError):
                # Schedule lookup failed: keep the state neutral instead of
                # asserting that the race has started or is awaiting a result.
                item["state"] = "schedule_unknown"
        return status

    def get_daily_data_coverage(self, race_date: str):
        """Compare saved predictions, results, evaluations and odds snapshots for one date."""
        if not self._db_available:
            return {"enabled": False, "date": race_date, "error": "database_unavailable"}
        if not re.fullmatch(r"^\d{8}$", str(race_date)):
            raise ValueError("日付はYYYYMMDD形式で指定してください。")
        try:
            datetime.strptime(str(race_date), "%Y%m%d")
        except ValueError as exc:
            raise ValueError("指定された日付が正しくありません。") from exc
        try:
            with self._db_connect() as db:
                totals = db.execute("""
                    SELECT
                      (SELECT COUNT(*) FROM race_predictions WHERE race_date=?) AS predictions,
                      (SELECT COUNT(*) FROM race_predictions WHERE race_date=? AND prediction_source='auto') AS auto_predictions,
                      (SELECT COUNT(*) FROM race_results WHERE race_date=?) AS results,
                      (SELECT COUNT(*) FROM race_evaluations WHERE race_date=?) AS evaluations,
                      (SELECT COUNT(*) FROM race_odds_snapshots WHERE race_date=?) AS odds_snapshots,
                      (SELECT COUNT(*) FROM odds_update_status WHERE race_date=? AND last_success IS NOT NULL AND COALESCE(odds_count,0)>0) AS odds_success,
                      (SELECT COUNT(*) FROM odds_update_status WHERE race_date=?) AS odds_attempted
                """, (race_date, race_date, race_date, race_date, race_date, race_date, race_date)).fetchone()
                odds_rows = db.execute("""
                    SELECT venue_code, race_no, attempted_at, succeeded, source, error, odds_count
                    FROM odds_capture_attempts WHERE race_date=?
                    ORDER BY attempted_at DESC
                """, (race_date,)).fetchall()
                venues = db.execute("""
                    SELECT venue_code,
                      SUM(predictions) AS predictions,
                      SUM(auto_predictions) AS auto_predictions,
                      SUM(results) AS results,
                      SUM(evaluations) AS evaluations,
                      SUM(odds_snapshots) AS odds_snapshots,
                      SUM(odds_success) AS odds_success,
                      SUM(odds_attempted) AS odds_attempted
                    FROM (
                      SELECT venue_code, COUNT(*) predictions,
                        SUM(CASE WHEN prediction_source='auto' THEN 1 ELSE 0 END) auto_predictions,
                        0 results, 0 evaluations, 0 odds_snapshots, 0 odds_success, 0 odds_attempted
                      FROM race_predictions WHERE race_date=? GROUP BY venue_code
                      UNION ALL
                      SELECT venue_code,0,0,COUNT(*),0,0,0,0
                      FROM race_results WHERE race_date=? GROUP BY venue_code
                      UNION ALL
                      SELECT venue_code,0,0,0,COUNT(*),0,0,0
                      FROM race_evaluations WHERE race_date=? GROUP BY venue_code
                      UNION ALL
                      SELECT venue_code,0,0,0,0,COUNT(*),0,0
                      FROM race_odds_snapshots WHERE race_date=? GROUP BY venue_code
                      UNION ALL
                      SELECT venue_code,0,0,0,0,0,
                        SUM(CASE WHEN last_success IS NOT NULL AND COALESCE(odds_count,0)>0 THEN 1 ELSE 0 END),
                        COUNT(*)
                      FROM odds_update_status WHERE race_date=? GROUP BY venue_code
                    ) coverage GROUP BY venue_code ORDER BY venue_code
                """, (race_date, race_date, race_date, race_date, race_date)).fetchall()
            failed_rows = [row for row in odds_rows if not bool(row[3]) or int(row[6] or 0) < 120]
            failure_categories = {}
            source_categories = {}
            for row in failed_rows:
                category = classify_odds_failure(row[5] or "")
                failure_categories[category] = failure_categories.get(category, 0) + 1
                source = str(row[4] or "source_unknown")
                source_categories[source] = source_categories.get(source, 0) + 1
            return {
                "enabled": True, "date": race_date,
                "predictions": int(totals[0] or 0), "auto_predictions": int(totals[1] or 0),
                "results": int(totals[2] or 0), "evaluations": int(totals[3] or 0),
                "odds_snapshots": int(totals[4] or 0), "odds_success": int(totals[5] or 0),
                "odds_attempted": int(totals[6] or 0),
                "odds_t10_attempted": sum(1 for row in odds_rows if "締切10分前" in str(row[4] or "")),
                "odds_t10_success": sum(1 for row in odds_rows if "締切10分前" in str(row[4] or "") and bool(row[3]) and int(row[6] or 0) >= 120),
                "odds_t5_attempted": sum(1 for row in odds_rows if "締切5分前" in str(row[4] or "")),
                "odds_t5_success": sum(1 for row in odds_rows if "締切5分前" in str(row[4] or "") and row[3] and int(row[6] or 0) >= 120),
                "odds_failure_categories": [
                    {"category": key, "count": count}
                    for key, count in sorted(failure_categories.items(), key=lambda item: (-item[1], item[0]))
                ],
                "odds_failure_sources": [
                    {"source": key, "count": count}
                    for key, count in sorted(source_categories.items(), key=lambda item: (-item[1], item[0]))
                ],
                "odds_failures": [
                    {"venue_code": str(row[0]), "race_no": int(row[1] or 0),
                     "attempted_at": row[2], "source": str(row[4] or ""),
                     "error_category": classify_odds_failure(row[5] or ""),
                     "error": str(row[5] or "取得成功記録なし")[:240], "odds_count": int(row[6] or 0)}
                    for row in failed_rows
                ][:20],
                "predictions_without_result": max(0, int(totals[0] or 0)-int(totals[2] or 0)),
                "results_without_prediction": max(0, int(totals[2] or 0)-int(totals[0] or 0)),
                "results_without_evaluation": max(0, int(totals[2] or 0)-int(totals[3] or 0)),
                "venues": [
                    {"venue_code": str(row[0]), "predictions": int(row[1] or 0),
                     "auto_predictions": int(row[2] or 0), "results": int(row[3] or 0),
                     "evaluations": int(row[4] or 0), "odds_snapshots": int(row[5] or 0),
                     "odds_success": int(row[6] or 0), "odds_attempted": int(row[7] or 0)}
                    for row in venues
                ],
            }
        except (sqlite3.Error, TypeError, ValueError) as exc:
            return {"enabled": False, "date": race_date, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}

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
                "diagnostics": {"history_rows": 0, "history_races": 0, "explicit_t5": 0, "explicit_t10": 0, "inferred_t5": 0, "inferred_t10": 0, "unclassified": 0, "outside_window": 0, "invalid_odds_payload": 0, "valid_snapshots": 0, "races_without_snapshot": 0, "insufficient_ticket_odds": 0, "missing_ticket_sets": 0, "races_with_complete_model_tickets": 0, "races_with_any_snapshot": 0},
                "current": {"hits": 0, "hit_rate": None, "stake": 0, "payout": 0, "net": 0, "roi": None, "torigami": 0, "torigami_rate": None},
                "course_model": {"hits": 0, "hit_rate": None, "stake": 0, "payout": 0, "net": 0, "roi": None, "torigami": 0, "torigami_rate": None},
                "focused_model": {"hits": 0, "hit_rate": None, "stake": 0, "payout": 0, "net": 0, "roi": None, "torigami": 0, "torigami_rate": None},
            },
            "excluded_missing_model_data": 0,
            "model_comparison_diagnostics": {"valid_races": 0, "identical_rankings": 0, "different_rankings": 0, "identical_ticket_sets": 0, "different_ticket_sets": 0, "average_ticket_overlap_pct": None},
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
                    target = int(payload.get("capture_target_minutes") or 0)
                    explicit_target = target in (5, 10)
                    # Backward-compatible classification: older snapshots may
                    # have the capture timestamp and scheduled deadline without
                    # an explicit target label.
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
                        if payload.get("seconds_before_deadline") is not None or payload.get("scheduled_deadline"):
                            diag["outside_window"] += 1
                    odds = payload.get("odds") or payload.get("live_odds") or {}
                    if target not in (5, 10):
                        continue
                    if not isinstance(odds, dict):
                        diag["invalid_odds_payload"] += 1
                        continue
                    clean = {}
                    for ticket, value in odds.items():
                        try:
                            odd = float(value)
                        except (TypeError, ValueError):
                            continue
                        if re.fullmatch(r"[1-6]-[1-6]-[1-6]", str(ticket)) and odd >= 1 and odd < float("inf"):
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
            def select_balanced_six(course_order):
                # Select three highest-ranked RIDE SIDE tickets for each of the
                # two experimental head candidates. Interleave them so a fixed
                # budget's rounding remainder is split across both head choices.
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

            def select_balanced_six(course_order):
                # Three highest-priority RIDE SIDE tickets for each of the
                # two experimental head candidates, interleaved for fair allocation.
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

            def select_balanced_six(course_order):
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
            model_diag = result["model_comparison_diagnostics"]
            ticket_overlap_total = 0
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
                model_diag["valid_races"] += 1
                if current_order == course_order:
                    model_diag["identical_rankings"] += 1
                else:
                    model_diag["different_rankings"] += 1
                try:
                    current_set = set(str(x) for x in json.loads(tickets_json or "[]"))
                    course_set = set(candidate_tickets(course_order[:2]))
                    if len(current_set) == 28 and len(course_set) == 28:
                        if current_set == course_set:
                            model_diag["identical_ticket_sets"] += 1
                        else:
                            model_diag["different_ticket_sets"] += 1
                        ticket_overlap_total += len(current_set & course_set) / 28 * 100
                except (TypeError, ValueError, json.JSONDecodeError):
                    pass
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
                    diag["races_with_any_snapshot"] += 1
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
                            diag["races_with_complete_model_tickets"] += 1
                            focused_tickets = select_balanced_six(course_order)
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

            model_diag["average_ticket_overlap_pct"] = round(ticket_overlap_total / max(1, model_diag["identical_ticket_sets"] + model_diag["different_ticket_sets"]), 1) if (model_diag["identical_ticket_sets"] + model_diag["different_ticket_sets"]) else None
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
                    # Preserve the interleaved priority order for the 6-point
                    # model so the two head candidates receive one rounding unit each.
                    ordered = list(tickets) if model_key == "focused_model" else sorted(tickets)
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
            return result
        except (sqlite3.Error, TypeError, ValueError) as exc:
            return {**result, "enabled": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}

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
                          WHEN p.combined_odds >= 1.0 AND p.combined_odds < 1.5 THEN '1.00〜1.49倍'
                          WHEN p.combined_odds >= 1.5 AND p.combined_odds < 1.8 THEN '1.50〜1.79倍'
                          WHEN p.combined_odds >= 1.8 AND p.combined_odds <= 2.0 THEN '1.80〜2.00倍'
                          WHEN p.combined_odds > 2.0 THEN '2.00倍超'
                          ELSE COALESCE(p.stake_tier, 'オッズ未保存')
                        END AS odds_tier,
                        COUNT(*), COALESCE(SUM(e.rideside_hit),0),
                        AVG(p.combined_odds)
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
            return cached

        # Coalesce simultaneous requests from the venue picker, race list and
        # AI screen into one upstream download for the same date.
        async with self._payload_lock:
            cached = None if force_refresh else cached_payload()
            if cached is not None:
                return cached

            url = f"{BASE_URL}/{date[:4]}/{date}.json"
            archive_url = f"https://boatraceopenapi.github.io/api-archive/v1/{date[:4]}/{date}.json"
            # Retry the primary feed, then use the provider's supported archive
            # for previous dates before reporting a failure.
            stale_same_date = self._payload if self._payload_date == date and isinstance(self._payload, dict) else None
            last_error = None
            payload = None
            async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True) as client:
                for attempt in range(2):
                    try:
                        response = await client.get(url)
                        response.raise_for_status()
                        candidate = await asyncio.to_thread(response.json)
                        if not isinstance(candidate, dict):
                            raise ValueError("公開データの形式が正しくありません。")
                        payload = candidate
                        break
                    except (httpx.HTTPError, ValueError) as exc:
                        last_error = exc
                        if attempt == 0:
                            await asyncio.sleep(0.6)
                if payload is None:
                    try:
                        response = await client.get(archive_url)
                        response.raise_for_status()
                        candidate = await asyncio.to_thread(response.json)
                        if not isinstance(candidate, dict):
                            raise ValueError("アーカイブデータの形式が正しくありません。")
                        payload = candidate
                        logger.warning("RACE_DATA_ARCHIVE_FALLBACK date=%s", date)
                    except (httpx.HTTPError, ValueError) as exc:
                        last_error = exc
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
        return parse_race_payload(payload, stadium_no, race_no)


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
            deadline_time = parse_deadline(last_race.get("closed_at"))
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
                "current_race": current_race,
                "current_deadline": current_deadline.strftime("%H:%M") if current_deadline else None,
                "upcoming_races": upcoming_races,
            }
        return {"date": today, "venues": venues, "source": "Boatrace Open API (出走表・締切時刻・結果)", "warning": "最終レースの締切時刻と結果データから判定。情報が不足する場合は確認中と表示します。"}


    async def _get_official_result_api_payout_fallback(self, race_date: str, stadium_no: int, race_no: int):
        """Recover confirmed payout/popularity from the maintained official-result feed."""
        try:
            payload = await self._load_results_payload(race_date)
            stadiums = ((payload.get("programs") or {}).get("stadiums") or {})
            stadium = stadiums.get(str(stadium_no)) or stadiums.get(str(stadium_no).zfill(2)) or {}
            races = stadium.get("races") or {}
            race_data = races.get(str(race_no)) or races.get(str(race_no).zfill(2)) or {}
            result_data = race_data.get("result") if isinstance(race_data, dict) else None
            if not isinstance(result_data, dict):
                return None
            finish = self._extract_actual_order(result_data)
            trifecta = self._extract_trifecta_payout(result_data)
            if not finish or len(finish) < 3 or not trifecta:
                return None
            winning = "-".join(str(x) for x in finish[:3])
            if str(trifecta.get("combination") or "") != winning:
                logger.warning("OFFICIAL_RESULT_FALLBACK_MISMATCH date=%s venue=%s race=%s finish=%s payout=%s",
                               race_date, stadium_no, race_no, winning, trifecta.get("combination"))
                return None
            entry = {
                "combination": winning,
                "payout": int(trifecta.get("payout_per_100") or 0),
            }
            if trifecta.get("popularity") is not None:
                entry["popularity"] = int(trifecta["popularity"])
            if entry["payout"] <= 0:
                return None
            recovered = {
                "date": race_date, "stadium_number": stadium_no, "number": race_no,
                "payouts": {"trifecta": [entry]}, "finish_order": finish[:3],
                "source": "Boatrace Open API official results fallback",
                "warning": "BOATERS結果ページに接続できなかったため、公式結果APIの払戻データで補完しました。",
            }
            self._result_popularity_cache[(race_date, stadium_no, race_no)] = recovered
            logger.info("OFFICIAL_RESULT_FALLBACK_OK date=%s venue=%s race=%s popularity=%s",
                        race_date, stadium_no, race_no, entry.get("popularity"))
            return recovered
        except Exception as exc:
            logger.warning("OFFICIAL_RESULT_FALLBACK_UNAVAILABLE date=%s venue=%s race=%s error=%s",
                           race_date, stadium_no, race_no, type(exc).__name__)
            return None

    async def get_result_popularity(self, race_date: str, venue: str, race_no: int):
        """Get trifecta payout and popularity directly from BOATERS; never call 艇愛DB API."""
        try:
            datetime.strptime(race_date, "%Y%m%d")
            stadium_no, number = int(venue), int(race_no)
        except (TypeError, ValueError):
            raise ProviderNotConfigured("日付・競艇場・レース番号が正しくありません。")
        if stadium_no not in range(1, 25) or number not in range(1, 13):
            raise ProviderNotConfigured("競艇場またはレース番号が範囲外です。")

        key = (race_date, stadium_no, number)
        cached = self._result_popularity_cache.get(key)
        if cached:
            return cached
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
                        self._result_popularity_cache[key] = payload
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
                    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Version/17.0 Mobile/15E148 Safari/604.1",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "ja,en-US;q=0.8,en;q=0.6",
                    "Referer": "https://boaters-boatrace.com/",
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
            logger.warning("BOATERS_RESULT_POPULARITY_UNAVAILABLE venue=%s race=%s error=%s",
                           stadium_no, number, type(exc).__name__)
            fallback = await self._get_official_result_api_payout_fallback(race_date, stadium_no, number)
            if fallback:
                return fallback
            return {
                "date": race_date, "stadium_number": stadium_no, "number": number,
                "payouts": {"trifecta": []}, "source": "BOATERS result page",
                "warning": f"BOATERS取得失敗（HTTP {http_status or '接続失敗'} / {type(exc).__name__}）。公式結果APIにも一致する払戻データがありません。",
                "source_url": final_url,
                "diagnostics": {"http_status": http_status, "html_length": html_length,
                                "final_url": final_url},
            }


    async def _load_results_payload(self, race_date: str):
        """Load a daily results feed and retain diagnostics for empty or failed responses."""
        cached = self._results_payload_cache.get(race_date)
        if cached and monotonic() - cached["loaded_at"] < 1800:
            self._results_payload_diagnostics = getattr(self, "_results_payload_diagnostics", {})
            self._results_payload_diagnostics[race_date] = cached.get("diagnostics", {})
            return cached["payload"]

        lock = self._results_payload_locks.setdefault(race_date, asyncio.Lock())
        async with lock:
            cached = self._results_payload_cache.get(race_date)
            if cached and monotonic() - cached["loaded_at"] < 1800:
                self._results_payload_diagnostics = getattr(self, "_results_payload_diagnostics", {})
                self._results_payload_diagnostics[race_date] = cached.get("diagnostics", {})
                return cached["payload"]

            url = f"{BASE_URL}/{race_date[:4]}/{race_date}.json"
            payload = {"programs": {"stadiums": {}}}
            diagnostics = {
                "date": race_date, "url": url, "http_status": None,
                "stadiums_count": 0, "races_count": 0, "results_count": 0,
                "state": "fetching", "error": None,
                "checked_at": datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(),
            }
            try:
                async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True) as client:
                    response = await client.get(url)
                    diagnostics["http_status"] = response.status_code
                    if response.status_code == 404:
                        diagnostics["state"] = "not_published_or_not_found"
                    else:
                        response.raise_for_status()
                        data = response.json()
                        stadiums = ((data.get("programs") or {}).get("stadiums")
                                    if isinstance(data, dict) else None)
                        if not isinstance(stadiums, dict):
                            diagnostics["state"] = "invalid_json_structure"
                            diagnostics["error"] = "programs.stadiums が辞書形式ではありません"
                        else:
                            payload = data
                            diagnostics["stadiums_count"] = len(stadiums)
                            diagnostics["races_count"] = sum(
                                len((stadium or {}).get("races") or {})
                                for stadium in stadiums.values() if isinstance(stadium, dict)
                            )
                            diagnostics["results_count"] = sum(
                                1 for stadium in stadiums.values() if isinstance(stadium, dict)
                                for race in ((stadium.get("races") or {}).values())
                                if isinstance(race, dict) and isinstance(race.get("result"), dict)
                                and bool(race.get("result"))
                            )
                            diagnostics["state"] = "ok" if diagnostics["results_count"] else "empty_results"
            except httpx.HTTPStatusError as exc:
                diagnostics["state"] = "http_error"
                diagnostics["error"] = f"HTTP {exc.response.status_code}"
                logger.warning("RESULT_FEED_FETCH_FAILED date=%s status=%s url=%s",
                               race_date, exc.response.status_code, url)
            except httpx.HTTPError as exc:
                diagnostics["state"] = "network_error"
                diagnostics["error"] = f"{type(exc).__name__}: {str(exc)[:220]}"
                logger.warning("RESULT_FEED_FETCH_FAILED date=%s error=%s url=%s",
                               race_date, diagnostics["error"], url)
            except (ValueError, TypeError) as exc:
                diagnostics["state"] = "json_error"
                diagnostics["error"] = f"{type(exc).__name__}: {str(exc)[:220]}"
                logger.warning("RESULT_FEED_PARSE_FAILED date=%s error=%s url=%s",
                               race_date, diagnostics["error"], url)

            if diagnostics["state"] != "ok":
                logger.warning(
                    "RESULT_FEED_DIAGNOSTIC date=%s state=%s http=%s stadiums=%s races=%s results=%s error=%s",
                    race_date, diagnostics["state"], diagnostics["http_status"],
                    diagnostics["stadiums_count"], diagnostics["races_count"],
                    diagnostics["results_count"], diagnostics["error"],
                )
            self._results_payload_diagnostics = getattr(self, "_results_payload_diagnostics", {})
            self._results_payload_diagnostics[race_date] = diagnostics
            self._results_payload_cache[race_date] = {
                "payload": payload, "loaded_at": monotonic(), "diagnostics": diagnostics
            }
            if len(self._results_payload_locks) > 45:
                for old_date in list(self._results_payload_locks):
                    if old_date not in self._results_payload_cache:
                        self._results_payload_locks.pop(old_date, None)
            return payload

    def save_venue_race_results(self, race_date: str, venue: str, races: list[dict]):
        """Persist published results after the race-list response has been sent."""
        for race in races or []:
            result_data = race.get("result_data") if isinstance(race, dict) else None
            race_no = race.get("race_no") if isinstance(race, dict) else None
            if result_data and race_no:
                try:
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

        # A prior page load may have cached this date before races finished.
        # Always bypass that cache for an explicit bulk import so newly published
        # results are visible immediately when the user taps the import button.
        results_cache = getattr(self, "_results_payload_cache", None)
        if isinstance(results_cache, dict):
            results_cache.pop(target, None)
        self._finished_results_import_status = {"running": True, "percent": 5, "stage": "結果データ取得", "message": "公開結果データを取得中…", "result": None, "error": None}
        payload = await self._load_results_payload(target)
        stadiums = ((payload.get("programs") or {}).get("stadiums") or {})
        feed_diagnostics = getattr(self, "_results_payload_diagnostics", {}).get(target, {})
        self._finished_results_import_status.update({
            "feed_diagnostics": feed_diagnostics,
            "feed_stadiums": len(stadiums),
            "percent": 20, "stage": "結果を解析",
            "message": "全競艇場の結果を確認中…"
        })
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
        venue_items = list(stadiums.items())
        total_venues = max(1, len(venue_items))

        for venue_index, (venue_code, stadium) in enumerate(venue_items, start=1):
            self._finished_results_import_status.update({
                "percent": min(75, 25 + int(50 * venue_index / total_venues)),
                "stage": "結果を解析・集計",
                "message": f"競艇場データを確認中… {venue_index}/{len(venue_items)}",
            })
            try:
                venue_no = int(venue_code)
            except (TypeError, ValueError):
                continue
            if venue_no not in range(1, 25) or not isinstance(stadium, dict):
                continue
            races = stadium.get("races") or {}
            for race_key, race_data in races.items():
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
                result_rows.append((
                    target, str(venue_no), race_no,
                    json.dumps(result_data, ensure_ascii=False, sort_keys=True, default=str),
                    "Boatrace Open API (非公式)", collected_at,
                ))
                saved += 1
                venue_counts[str(venue_no)] = venue_counts.get(str(venue_no), 0) + 1
                actual = self._extract_actual_order(result_data)
                if actual and len(actual) >= 3:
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

        self._finished_results_import_status.update({
            "feed_result_count": saved, "prediction_count": len(predictions),
            "evaluation_count": len(evaluation_rows), "skipped_count": skipped,
            "percent": 85, "stage": "データベース保存",
            "message": "結果・予想検証をまとめて保存中…"
        })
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

                # Settle saved real-purchase records server-side as well as in the
                # browser. Only pending records with fully explicit 3連単 tickets
                # are eligible; manually settled records are never overwritten.
                auto_settled_records = 0
                for settlement in settlements:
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
                    row = db.execute(
                        """SELECT record_key, tickets_json FROM fund_records
                           WHERE race_date=? AND venue_code=? AND race_no=? AND settled=0""",
                        (target, str(venue_no), race_no),
                    ).fetchone()
                    if not row:
                        continue
                    try:
                        tickets = json.loads(row[1] or "[]")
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

        # BOATERS is used as a second result source for real-purchase settlement.
        # It also rechecks machine-settled rows so an incomplete upstream feed cannot
        # leave an incorrect automatic loss in the ledger. Manual settlements are excluded.
        boaters_fund = await self.refresh_boaters_fund_settlements(target)
        settlements.extend(boaters_fund.get("settlements") or [])
        auto_settled_records += int(boaters_fund.get("settled") or 0)

        result_summary = {
            "date": target,
            "source": "Boatrace Open API + BOATERS results",
            "saved_races": saved,
            "evaluated_predictions": evaluated,
            "skipped_or_unavailable": skipped,
            "venues_with_results": len(venue_counts),
            "venue_race_counts": venue_counts,
            "settlements": settlements,
            "auto_settled_records": auto_settled_records,
            "auto_settled_payout": sum(int(item.get("payout") or 0) for item in boaters_fund.get("settlements") or []),
            "boaters_settled_records": int(boaters_fund.get("settled") or 0),
            "settlement_diagnostics": boaters_fund.get("diagnostics") or {},
            "note": "公開結果をBOATERSでも照合し、3連単の着順・払戻が一致した場合のみ購入記録を精算します。手動確定済み記録や形式が不明な買い目は上書きしません。未公開・欠損結果は推測しません。",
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
            has_racer_preview = False
            for entry in entries:
                preview_entry = preview_racers.get(str(entry["boat"])) or {}
                entry["exhibition_time"] = preview_entry.get("exhibition_time")
                entry["start_timing"] = preview_entry.get("start_timing")
                if any(preview_entry.get(field) not in (None, "") for field in (
                    "exhibition_time", "start_timing", "course_number"
                )):
                    has_racer_preview = True
            result_data = race_data.get("result")
            result.append({
                "race_no": int(race_key),
                "title": race_data.get("title") or "",
                "subtitle": race_data.get("subtitle") or "",
                "grade": race_data.get("grade_number_source") or "",
                "closed_at": race_data.get("closed_at") or "",
                "status": "結果確定" if result_data else "結果待ち",
                "has_preview": has_racer_preview,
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


    async def get_official_racer_profile(self, racer_number: int, force_refresh: bool = False, course_only: bool = False):
        """Fetch profile, season stats and course stats from BOAT RACE official pages."""
        number = int(racer_number)
        cache_store = self._official_racer_course_cache if course_only else self._official_racer_profile_cache
        cached = cache_store.get(number)
        if (not force_refresh and cached and
                (datetime.now(ZoneInfo("Asia/Tokyo")) - cached["saved_at"]).total_seconds() < 86400):
            return cached["data"]
        if not 1 <= number <= 99999:
            raise ProviderNotConfigured("選手登録番号が不正です。")
        base = "https://www.boatrace.jp/owpc/pc/data/racersearch"
        urls = {"course": f"{base}/course?toban={number}"} if course_only else {
            "season": f"{base}/season?toban={number}",
            "course": f"{base}/course?toban={number}",
        }
        headers = {"User-Agent": "Mozilla/5.0 (compatible; KRESTIVA-AI/1.0)", "Accept-Language": "ja"}
        texts = {}
        async with self._official_racer_profile_semaphore:
            async with httpx.AsyncClient(timeout=5.0 if course_only else 10.0, follow_redirects=True, headers=headers) as client:
                async def fetch_profile_page(key, url):
                    last_error = None
                    for attempt in range(1 if course_only else 3):
                        try:
                            response = await client.get(url)
                            response.raise_for_status()
                            parser = _VisibleTextParser()
                            page_text = response.content.decode("utf-8", errors="replace")
                            parser.feed(page_text)
                            return key, parser.text(), None
                        except httpx.HTTPStatusError as exc:
                            last_error = exc
                            status = exc.response.status_code
                            if status == 403 or status < 500 and status != 429:
                                break
                        except (httpx.TimeoutException, httpx.TransportError) as exc:
                            last_error = exc
                        if attempt < 2:
                            await asyncio.sleep(0.35 * (attempt + 1))
                    return key, None, last_error

                # Season and course pages are independent; fetch them together.
                page_results = await asyncio.gather(
                    *(fetch_profile_page(key, url) for key, url in urls.items())
                )
                for key, page_text, error in page_results:
                    if error is not None:
                        status = getattr(getattr(error, "response", None), "status_code", None)
                        logger.warning("OFFICIAL_RACER_PROFILE_FETCH_FAILED racer=%s page=%s status=%s error=%s",
                                       number, key, status, type(error).__name__)
                        raise ProviderNotConfigured("BOAT RACE公式の選手データを取得できませんでした。") from error
                    texts[key] = page_text
        season_text, course_text = texts.get("season", ""), texts["course"]
        combined = season_text
        def pick(pattern, source=combined):
            match = re.search(pattern, source, re.I)
            return match.group(1).strip() if match else None
        # The course page heading is preceded by the racer's kanji name.
        name_marker = "（コース別成績）"
        name_prefix = course_text.split(name_marker, 1)[0] if name_marker in course_text else ""
        name_tokens = [token.lstrip("#").strip() for token in name_prefix.split() if token.strip("#")]
        racer_name = " ".join(name_tokens[-2:]) if len(name_tokens) >= 2 else (name_tokens[-1] if name_tokens else None)
        # Course-history generation relies only on BOAT RACE official pages.
        # Do not make an optional BOATERS request here: hosted requests frequently
        # return 403 and add latency without contributing to course metrics.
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
        def metric(label, pattern):
            value = pick(pattern)
            return value
        profile["season"] = {
            "period": period,
            "win_rate": metric("勝率", r"勝率\s*([0-9]+\.[0-9]+)"),
            "top2_rate": metric("2連対率", r"2連対率\s*([0-9]+\.[0-9]+)%"),
            "top3_rate": metric("3連対率", r"3連対率\s*([0-9]+\.[0-9]+)%"),
            "starts": metric("出走回数", r"出走回数\s*(\d+)回"),
            "podiums": metric("優出回数", r"優出回数\s*(\d+)回"),
            "wins": metric("優勝回数", r"優勝回数\s*(\d+)回"),
            "average_st": metric("平均ST", r"平均スタートタイミング\s*([0-9]+\.[0-9]+)"),
            "f_count": metric("F回数", r"フライング回数\s*(\d+)回"),
            "ability": metric("能力指数", r"能力指数\s*(\d+)"),
        }
        def parse_course_section(title, next_titles, suffix_pattern):
            # Normalize ASCII/full-width punctuation from the official HTML table.
            import unicodedata
            normalized = unicodedata.normalize("NFKC", course_text)
            normalized_title = unicodedata.normalize("NFKC", title)
            start = normalized.find(normalized_title)
            if start < 0:
                return {}
            start += len(normalized_title)
            ends = [
                normalized.find(unicodedata.normalize("NFKC", next_title), start)
                for next_title in next_titles
            ]
            ends = [pos for pos in ends if pos >= 0]
            section = normalized[start:min(ends)] if ends else normalized[start:]
            found = {}
            # The official table separators may disappear in visible-text extraction.
            # Accept both pipe-separated and whitespace-separated rows.
            row_pattern = re.compile(
                r"(?<![0-9])([1-6])\s*(?:(?:\||｜)\s*)?(" + suffix_pattern + r")"
            )
            for match in row_pattern.finditer(section):
                found[match.group(1)] = match.group(2)
            return found

        next_course_titles = ["コース別3連対率", "コース別平均スタートタイミング", "コース別スタート順"]
        entry_rates = parse_course_section("コース別進入率", next_course_titles, r"[0-9]+(?:\.[0-9]+)?%")
        top3_rates = parse_course_section("コース別3連対率", ["コース別平均スタートタイミング", "コース別スタート順"], r"[0-9]+(?:\.[0-9]+)?%")
        average_st = parse_course_section("コース別平均スタートタイミング", ["コース別スタート順"], r"[0-9]+(?:\.[0-9]+)?")
        start_orders = parse_course_section("コース別スタート順", [], r"[0-9]+(?:\.[0-9]+)?")
        # Reject zero: it is not a valid average start-order value.
        # Zero is not a valid average start order; never expose it as real data.
        start_orders = {lane: value for lane, value in start_orders.items() if float(value) > 0}
        course_rows = {}
        for lane in range(1, 7):
            key = str(lane)
            course_rows[key] = {
                "entry_rate": entry_rates.get(key),
                "top3_rate": top3_rates.get(key),
                "average_st": average_st.get(key),
                "start_order": start_orders.get(key),
            }
        profile["course"] = course_rows
        parsed_course_values = sum(
            1 for row in course_rows.values()
            for key in ("entry_rate", "top3_rate", "average_st", "start_order")
            if row.get(key) is not None
        )
        if parsed_course_values == 0:
            empty_history = "集計期間内にデータがない場合" in course_text and bool(
                re.search(r"(?:^|\\s)1\\s*-\\s*-", course_text)
            )
            if empty_history:
                # New or inactive racers can legitimately have no course history
                # in the current six-month period. Keep the six-lane schema with
                # null values instead of failing the entire profile API.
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
        cache_store[number] = {
            "saved_at": datetime.now(ZoneInfo("Asia/Tokyo")), "data": profile
        }
        return profile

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

    async def _load_boaters_preview(self, venue: str, race_no: int, race_date: str | None = None, racer_names=None):
        """Fallback for live preview fields when the public JSON feed is incomplete."""
        try:
            if getattr(self, "_boaters_preview_blocked", False):
                return {}
            stadium_no = int(venue)
            slug = BOATERS_SLUGS.get(stadium_no)
            if not slug:
                return {}
            selected_date = race_date or datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
            if not re.fullmatch(r"\d{8}", selected_date):
                return {}
            date_label = f"{selected_date[:4]}-{selected_date[4:6]}-{selected_date[6:]}"
            url = f"https://boaters-boatrace.com/race/{slug}/{date_label}/{int(race_no)}R/last-minute"
            async with httpx.AsyncClient(timeout=min(self.timeout, 10.0), follow_redirects=True,
                                          headers={"User-Agent": "Mozilla/5.0 KRESTIVA-AI"}) as client:
                response = await client.get(url)
                if response.status_code == 404:
                    return {}
                if response.status_code == 403:
                    self._boaters_preview_blocked = True
                response.raise_for_status()
            parser = _BoatersTableParser()
            parser.feed(response.text)
            return parser.preview_fields(racer_names=racer_names)
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            logger.warning("BOATERS_PREVIEW_UNAVAILABLE venue=%s race=%s error=%s",
                           venue, race_no, type(exc).__name__)
            return {}

    async def get_race_bundle(
        self, venue: str, race_no: int, race_date: str | None = None,
        force_refresh: bool = False,
    ):
        race, trifecta_odds = await self._load(
            venue, race_no, race_date=race_date, force_refresh=force_refresh
        )
        # Prefer the already-loaded structured feed. Only request BOATERS HTML
        # when the feed is missing a whole category; a 403 opens a per-process
        # circuit breaker so the same blocked host is not hammered every scan.
        raw_feed_preview = {}
        try:
            raw_feed_preview = (
                self._payload["programs"]["stadiums"][str(int(venue))]
                ["races"][str(int(race_no))].get("preview") or {}
            )
        except (KeyError, TypeError, ValueError):
            pass
        feed_stats_complete = all(any(value is not None for value in (
            boat.national_top2_rate, boat.national_top3_rate,
            boat.local_top2_rate, boat.local_top3_rate,
            boat.motor_top2_rate, boat.motor_top3_rate,
            boat.boat_top2_rate, boat.boat_top3_rate,
        )) for boat in race.boats)
        preview_request = (
            self._load_boaters_preview(venue, race_no, race_date, [boat.racer for boat in race.boats])
            if not raw_feed_preview and not getattr(self, "_boaters_preview_blocked", False)
            else asyncio.sleep(0, result={})
        )
        entry_stats_request = (
            self._load_boaters_entry_stats(venue, race_no, race_date, [boat.racer for boat in race.boats])
            if not feed_stats_complete and not getattr(self, "_boaters_entry_stats_blocked", False)
            else asyncio.sleep(0, result={})
        )
        boaters_racers, boaters_entry_stats = await asyncio.gather(
            preview_request, entry_stats_request, return_exceptions=True
        )
        if isinstance(boaters_racers, Exception):
            logger.warning("BOATERS_PREVIEW_FAILED venue=%s race=%s error=%s",
                           venue, race_no, type(boaters_racers).__name__)
            boaters_racers = {}
        if isinstance(boaters_entry_stats, Exception):
            logger.warning("BOATERS_ENTRY_STATS_FAILED venue=%s race=%s error=%s",
                           venue, race_no, type(boaters_entry_stats).__name__)
            boaters_entry_stats = {}
        entry_stats_source = "BOATERS 出走表"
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
            if boat.course_number is None:
                boat.course_number = fallback.get("course_number")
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
            boat.exhibition_time not in (None, "")
            or boat.start_timing not in (None, "")
            or boat.course_number not in (None, "")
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
                "source": "BOATERS last-minute + Boatrace Open API (unofficial)" if fallback_preview_available else "Boatrace Open API (unofficial)",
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
            preview["source"] = "Boatrace Open API + BOATERS (直前情報)"
            preview["note"] = "展示タイム・展示STはBOATERSから取得した値を含みます。取得できない項目は未取得のまま表示します。"
        return {
            "race": race.model_dump(),
            "boaters_entry_stats": {"available_boats": len(boaters_entry_stats), "data": boaters_entry_stats, "source": entry_stats_source, "available": len(boaters_entry_stats) > 0, "diagnostics": entry_stats_diagnostics},
            "closed_at": closed_at,
            "preview": preview,
            "trifecta_odds": trifecta_odds,
            "odds_available": bool(trifecta_odds),
            "source": "Boatrace Open API (unofficial)",
            "warning": "約10分間隔の更新で遅延・欠損の可能性があります。締切前に公式情報と照合してください。",
        }
        """List races with saved scenario predictions but one or more missing evaluations."""
        if not self._db_available:
            return {"enabled": False, "races": [], "error": "database_unavailable"}
        where = "WHERE p.race_date=?" if race_date else ""
        params = [str(race_date)] if race_date else []
        params.append(max(1, min(int(limit), 500)))
        try:
            with self._db_connect() as db:
                rows = db.execute(f"""
                    SELECT p.race_date, p.venue_code, p.race_no,
                           COUNT(*) AS prediction_rows,
                           SUM(CASE WHEN e.scenario_key IS NULL THEN 1 ELSE 0 END) AS pending_rows,
                           STRING_AGG(CASE WHEN e.scenario_key IS NULL THEN p.scenario_key::text END, ',' ORDER BY p.scenario_key::text) AS pending_keys,
                           MAX(CASE WHEN r.race_no IS NOT NULL THEN 1 ELSE 0 END) AS result_saved
                    FROM race_scenario_predictions p
                    LEFT JOIN race_scenario_evaluations e
                      ON e.race_date=p.race_date AND e.venue_code=p.venue_code
                     AND e.race_no=p.race_no AND e.scenario_key=p.scenario_key
                    LEFT JOIN race_results r
                      ON r.race_date=p.race_date AND r.venue_code=p.venue_code
                     AND r.race_no=p.race_no
                    {where}
                    GROUP BY p.race_date,p.venue_code,p.race_no
                    HAVING SUM(CASE WHEN e.scenario_key IS NULL THEN 1 ELSE 0 END)>0
                    ORDER BY p.race_date DESC,p.venue_code,p.race_no
                    LIMIT ?
                """, params).fetchall()
            races = []
            for date, venue, race_no, prediction_rows, pending_rows, pending_keys, result_saved in rows:
                races.append({
                    "date": str(date), "venue": str(venue), "race_no": int(race_no),
                    "prediction_rows": int(prediction_rows or 0),
                    "pending_rows": int(pending_rows or 0),
                    "pending_scenarios": [x for x in str(pending_keys or "").split(",") if x],
                    "result_saved": bool(result_saved),
                })
            return {"enabled": True, "races": races}
        except sqlite3.Error as exc:
            logger.exception("PENDING_SCENARIO_RACES_FAILED")
            return {"enabled": False, "races": [], "error": f"{type(exc).__name__}: {str(exc)[:180]}"}

    def save_fund_record(self, record):
        """Persist an explicitly entered purchase record and its published settlement."""
        if not self._db_available:
            return False
        try:
            race_date = str(record.get("date") or "").replace("-", "")
            venue = int(record.get("venue"))
            race_no = int(record.get("race"))
            stake = int(record.get("stake"))
            payout = int(record.get("payout") or 0)
            if len(race_date) != 8 or not race_date.isdigit() or venue not in range(1, 25) or race_no not in range(1, 13) or stake <= 0 or payout < 0:
                return False
            key = f"{race_date}-{venue}-{race_no}"
            heads = record.get("heads") if isinstance(record.get("heads"), list) else []
            tickets = record.get("tickets") if isinstance(record.get("tickets"), list) else []
            actual = record.get("actualOrder") if isinstance(record.get("actualOrder"), list) else None
            odds = record.get("odds")
            odds = float(odds) if odds not in (None, "") else None
            record_type = "test" if str(record.get("recordType") or "real").strip().lower() == "test" else "real"
            updated_at = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
            with self._db_connect() as db:
                db.execute("""INSERT INTO fund_records
                    (record_key,race_date,venue_code,race_no,stake,payout,odds,heads_json,tickets_json,actual_order_json,settlement_source,settled,record_type,updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(record_key) DO UPDATE SET
                    stake=excluded.stake,payout=excluded.payout,odds=excluded.odds,
                    heads_json=excluded.heads_json,tickets_json=excluded.tickets_json,
                    actual_order_json=excluded.actual_order_json,settlement_source=excluded.settlement_source,
                    settled=excluded.settled,record_type=excluded.record_type,updated_at=excluded.updated_at""",
                    (key,race_date,str(venue),race_no,stake,payout,odds,
                     json.dumps(heads,ensure_ascii=False),json.dumps(tickets,ensure_ascii=False),
                     json.dumps(actual,ensure_ascii=False) if actual else None,
                     record.get("settlementSource"),int(bool(record.get("settled") or record.get("settlementSource"))),
                     record_type,updated_at))
            return True
        except (sqlite3.Error, TypeError, ValueError, KeyError):
            return False

    def get_simulation_5000_performance(self):
        """Calculate the saved 5,000-yen simulation from each saved prediction and confirmed result."""
        result = {"enabled": bool(self._db_available), "budget_per_race": 5000,
                  "allocation_rule": "28点に100円単位で均等配分",
                  "simulated_races": 0, "hits": 0, "misses": 0,
                  "stake": 0, "payout": 0, "net": 0, "roi": None, "hit_rate": None,
                  "evaluated_without_simulation": 0, "predictions_without_result": 0,
                  "venue_stats": [], "month_stats": []}
        if not self._db_available:
            return result
        try:
            with self._db_connect() as db:
                totals = db.execute("""
                    SELECT COUNT(*),
                           SUM(CASE WHEN e.race_date IS NULL THEN 1 ELSE 0 END)
                    FROM race_predictions p
                    LEFT JOIN race_evaluations e
                      ON e.race_date=p.race_date AND e.venue_code=p.venue_code AND e.race_no=p.race_no
                """).fetchone()
                rows = db.execute("""
                    SELECT p.race_date,p.venue_code,p.race_no,
                           p.predicted_tickets_json,e.actual_order_json,r.result_json
                    FROM race_predictions p
                    JOIN race_evaluations e
                      ON e.race_date=p.race_date AND e.venue_code=p.venue_code AND e.race_no=p.race_no
                    LEFT JOIN race_results r
                      ON r.race_date=p.race_date AND r.venue_code=p.venue_code AND r.race_no=p.race_no
                    ORDER BY p.race_date,p.venue_code,p.race_no
                """).fetchall()
            result["predictions_saved"] = int(totals[0] or 0)
            result["predictions_without_result"] = int(totals[1] or 0)
            venues, months = {}, {}
            for race_date, venue, race_no, tickets_json, actual_json, result_json in rows:
                try:
                    raw_tickets = json.loads(tickets_json or "[]")
                    actual = json.loads(actual_json or "[]")
                    payload = json.loads(result_json or "{}") if result_json else {}
                except (TypeError, ValueError, json.JSONDecodeError):
                    result["evaluated_without_simulation"] += 1
                    continue

                def ticket_text(item):
                    raw = item.get("ticket") if isinstance(item, dict) else item
                    return str(raw or "").replace("－", "-").replace("−", "-").replace(" ", "")

                tickets = list(dict.fromkeys(
                    ticket_text(item) for item in raw_tickets
                    if re.fullmatch(r"[1-6]-[1-6]-[1-6]", ticket_text(item))
                    and len(set(ticket_text(item).split("-"))) == 3
                )) if isinstance(raw_tickets, list) else []
                if len(tickets) != 28 or not isinstance(actual, list) or len(actual) < 3:
                    result["evaluated_without_simulation"] += 1
                    continue

                winning = "-".join(str(x) for x in actual[:3])
                hit_index = tickets.index(winning) if winning in tickets else None
                simulated_payout = 0
                if hit_index is not None:
                    published = self._extract_trifecta_payout(payload)
                    if published and published.get("combination") == winning:
                        units, extra = divmod(5000 // 100, len(tickets))
                        hit_units = units + (1 if hit_index < extra else 0)
                        simulated_payout = int(published["payout_per_100"]) * hit_units
                    else:
                        # Preserve older manually saved simulations when their
                        # source result payload did not retain the payout table.
                        old = payload.get("simulation_5000") if isinstance(payload, dict) else None
                        if (isinstance(old, dict) and old.get("hit") is True
                                and int(old.get("budget") or 0) == 5000
                                and int(old.get("ticket_count") or 0) == 28):
                            simulated_payout = max(0, int(old.get("payout") or 0))
                        else:
                            result["evaluated_without_simulation"] += 1
                            continue

                result["simulated_races"] += 1
                result["hits"] += int(hit_index is not None)
                result["misses"] += int(hit_index is None)
                result["stake"] += 5000
                result["payout"] += simulated_payout
                for collection, key, label in (
                    (venues, str(venue), "venue_code"),
                    (months, str(race_date)[:6], "month"),
                ):
                    bucket = collection.setdefault(key, {
                        label: key, "races": 0, "hits": 0, "misses": 0,
                        "stake": 0, "payout": 0
                    })
                    bucket["races"] += 1
                    bucket["hits"] += int(hit_index is not None)
                    bucket["misses"] += int(hit_index is None)
                    bucket["stake"] += 5000
                    bucket["payout"] += simulated_payout

            result["net"] = result["payout"] - result["stake"]
            result["roi"] = round(result["payout"] / result["stake"] * 100, 1) if result["stake"] else None
            result["hit_rate"] = round(result["hits"] / result["simulated_races"] * 100, 1) if result["simulated_races"] else None
            for bucket in list(venues.values()) + list(months.values()):
                bucket["net"] = bucket["payout"] - bucket["stake"]
                bucket["roi"] = round(bucket["payout"] / bucket["stake"] * 100, 1) if bucket["stake"] else None
                bucket["hit_rate"] = round(bucket["hits"] / bucket["races"] * 100, 1) if bucket["races"] else None
            result["venue_stats"] = sorted(venues.values(), key=lambda x: int(x["venue_code"]))
            result["month_stats"] = sorted(months.values(), key=lambda x: x["month"], reverse=True)
        except (sqlite3.Error, TypeError, ValueError) as exc:
            result["enabled"] = False
            result["error"] = f"{type(exc).__name__}: {str(exc)[:180]}"
        return result

    def get_fund_performance(self):
        """Aggregate only explicitly saved purchase amounts and published payouts."""
        result = {"enabled": bool(self._db_available), "records": 0, "test_records": 0, "settled_records": 0, "pending_records": 0, "stake": 0, "payout": 0,
                  "net": 0, "roi": None, "venue_stats": [], "head_stats": [], "month_stats": []}
        if not self._db_available:
            return result
        try:
            with self._db_connect() as db:
                rows = db.execute("SELECT race_date,venue_code,stake,payout,heads_json,settled,record_type FROM fund_records").fetchall()
            venues, heads, months = {}, {}, {}
            for race_date, venue, stake, payout, heads_json, settled, record_type in rows:
                if str(record_type or "real").lower() == "test":
                    result["test_records"] += 1
                    continue
                result["records"] += 1
                if not bool(settled):
                    result["pending_records"] = int(result.get("pending_records", 0)) + 1
                    continue
                stake, payout = int(stake or 0), int(payout or 0)
                result["settled_records"] = int(result.get("settled_records", 0)) + 1
                result["stake"] += stake
                result["payout"] += payout
                bucket = venues.setdefault(str(venue), {"venue_code": str(venue), "records": 0, "stake": 0, "payout": 0})
                bucket["records"] += 1; bucket["stake"] += stake; bucket["payout"] += payout
                month = str(race_date or "")[:6]
                if len(month) == 6 and month.isdigit():
                    monthly = months.setdefault(month, {"month": month, "records": 0, "stake": 0, "payout": 0})
                    monthly["records"] += 1; monthly["stake"] += stake; monthly["payout"] += payout
                try:
                    selected = json.loads(heads_json or "[]")
                except (TypeError, ValueError):
                    selected = []
                for head in selected:
                    key = str(head)
                    item = heads.setdefault(key, {"head": int(head), "records": 0, "stake": 0, "payout": 0})
                    item["records"] += 1; item["stake"] += stake; item["payout"] += payout
            result["net"] = result["payout"] - result["stake"]
            result["roi"] = round(result["payout"] / result["stake"] * 100, 1) if result["stake"] else None
            for item in venues.values():
                item["net"] = item["payout"] - item["stake"]
                item["roi"] = round(item["payout"] / item["stake"] * 100, 1) if item["stake"] else None
            for item in heads.values():
                item["net"] = item["payout"] - item["stake"]
                item["roi"] = round(item["payout"] / item["stake"] * 100, 1) if item["stake"] else None
            result["venue_stats"] = sorted(venues.values(), key=lambda x: int(x["venue_code"]))
            result["head_stats"] = sorted(heads.values(), key=lambda x: x["head"])
            for item in months.values():
                item["net"] = item["payout"] - item["stake"]
                item["roi"] = round(item["payout"] / item["stake"] * 100, 1) if item["stake"] else None
            result["month_stats"] = sorted(months.values(), key=lambda x: x["month"], reverse=True)
        except (sqlite3.Error, TypeError, ValueError):
            result["enabled"] = False
            result["error"] = "購入・払戻実績の集計に失敗しました"
        return result

    @staticmethod
    def _extract_actual_order(data):
        """Extract finish order from v1 result racers, with trifecta payout fallback."""
        if not isinstance(data, dict):
            return None
        result = data.get("result") if isinstance(data.get("result"), dict) else data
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

    @staticmethod
    def _extract_trifecta_payout(data):
        """Return the winning trifecta and dividend per 100 yen when published."""
        if not isinstance(data, dict):
            return None
        result = data.get("result") if isinstance(data.get("result"), dict) else data
        payouts = result.get("payouts") if isinstance(result, dict) else None
        trifecta = payouts.get("trifecta") if isinstance(payouts, dict) else None
        if not isinstance(trifecta, list):
            return None
        for item in trifecta:
            if not isinstance(item, dict):
                continue
            combo = item.get("combination")
            if not isinstance(combo, str):
                continue
            parts = combo.replace("－", "-").replace("−", "-").split("-")
            try:
                lanes = [int(x.strip()) for x in parts]
                amount = int(item.get("payout", item.get("amount", item.get("refund"))))
            except (TypeError, ValueError):
                continue
            if len(lanes) == 3 and len(set(lanes)) == 3 and all(x in range(1, 7) for x in lanes) and amount >= 0:
                popularity = item.get("popularity", item.get("popularity_rank", item.get("ninki")))
                try:
                    popularity = int(popularity) if popularity is not None else None
                except (TypeError, ValueError):
                    popularity = None
                return {"combination": "-".join(map(str, lanes)), "payout_per_100": amount,
                        "popularity": popularity}
        return None

    def _evaluate_saved_prediction(self, race_date, venue, race_no, result_data):
        actual = self._extract_actual_order(result_data)
        if not actual or len(actual) < 3:
            return False
        actual_ticket = "-".join(str(x) for x in actual[:3])
        try:
            with self._db_connect() as db:
                row = db.execute(
                    "SELECT venue_code, heads_json, predicted_tickets_json FROM race_predictions WHERE race_date=? AND venue_code=? AND race_no=?",
                    (race_date, str(venue), int(race_no))
                ).fetchone()
                # Historical rows may use either "1" or "01" for the same venue.
                if not row:
                    candidates = db.execute(
                        "SELECT venue_code, heads_json, predicted_tickets_json FROM race_predictions WHERE race_date=? AND race_no=?",
                        (race_date, int(race_no))
                    ).fetchall()
                    wanted = str(venue).strip()
                    wanted_key = wanted.zfill(2) if wanted.isdigit() else wanted
                    row = next((item for item in candidates
                                if (str(item[0]).strip().zfill(2) if str(item[0]).strip().isdigit()
                                    else str(item[0]).strip()) == wanted_key), None)
                if not row:
                    return False
                prediction_venue = str(row[0])
                heads = json.loads(row[1])
                tickets = json.loads(row[2] or "[]")
                if not tickets and heads:
                    tickets = candidate_tickets([int(head) for head in heads])
                    db.execute(
                        "UPDATE race_predictions SET predicted_tickets_json=? WHERE race_date=? AND venue_code=? AND race_no=?",
                        (json.dumps(tickets, ensure_ascii=False), race_date, prediction_venue, int(race_no))
                    )
                top_head_hit = bool(heads and heads[0] == actual[0])
                candidate_head_hit = bool(heads and actual[0] in heads)
                rideside_hit = actual_ticket in set(tickets)
                db.execute("""INSERT INTO race_evaluations
                    (race_date, venue_code, race_no, actual_order_json, head_hit, head_candidate_hit, rideside_hit, evaluated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(race_date, venue_code, race_no) DO UPDATE SET
                    actual_order_json=excluded.actual_order_json, head_hit=excluded.head_hit,
                    head_candidate_hit=excluded.head_candidate_hit, rideside_hit=excluded.rideside_hit,
                    evaluated_at=excluded.evaluated_at""",
                    (race_date, prediction_venue, int(race_no), json.dumps(actual),
                     int(top_head_hit), int(candidate_head_hit), int(rideside_hit),
                     datetime.now(ZoneInfo("Asia/Tokyo")).isoformat()))
            return True
        except (sqlite3.Error, ValueError, TypeError):
            return False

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
                raw_venue = str(venue_code).strip()
                venue_key = raw_venue.zfill(2) if raw_venue.isdigit() else raw_venue
                result_by_key.setdefault((venue_key, int(race_no)), raw_json)
            matched = evaluated = skipped = 0
            for venue_code, race_no in predictions:
                raw_venue = str(venue_code).strip()
                venue_key = raw_venue.zfill(2) if raw_venue.isdigit() else raw_venue
                raw_result = result_by_key.get((venue_key, int(race_no)))
                if raw_result is None:
                    continue
                matched += 1
                if (str(venue_code), int(race_no)) in evaluated_keys:
                    skipped += 1
                    continue
                try:
                    result_data = json.loads(raw_result)
                except (TypeError, ValueError):
                    skipped += 1
                    continue
                self._evaluate_saved_scenarios(race_date, str(venue_code), int(race_no), result_data)
                if self._evaluate_saved_prediction(race_date, str(venue_code), int(race_no), result_data):
                    evaluated += 1
                else:
                    skipped += 1
            return {"matched": matched, "evaluated": evaluated, "skipped": skipped,
                    "date": race_date, "source": "saved_database_results"}
        except (sqlite3.Error, TypeError, ValueError) as exc:
            logger.exception("SAVED_RESULT_RECONCILIATION_FAILED date=%s", race_date)
            return {"matched": 0, "evaluated": 0, "skipped": 0,
                    "date": race_date, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}


    async def refresh_boaters_results(self, limit: int = 50, race_date: str | None = None):
        """Fetch saved prediction results from BOATERS and evaluate available races."""
        if not self._db_available:
            return {"fetched": 0, "evaluated": 0, "source": "BOATERS", "error": "database_unavailable"}
        max_refresh = max(1, min(int(limit), 200))
        if race_date is not None:
            if not re.fullmatch(r"^\d{8}$", str(race_date)):
                raise ValueError("日付はYYYYMMDD形式で指定してください。")
            datetime.strptime(str(race_date), "%Y%m%d")
        query = """
            SELECT p.race_date, p.venue_code, p.race_no
            FROM race_predictions p
            LEFT JOIN race_evaluations e
              ON e.race_date=p.race_date AND e.venue_code=p.venue_code AND e.race_no=p.race_no
            WHERE e.race_date IS NULL
        """
        params = []
        if race_date is not None:
            query += " AND p.race_date=?"
            params.append(str(race_date))
        query += " ORDER BY p.race_date DESC, p.venue_code, p.race_no LIMIT 200"
        with self._db_connect() as db:
            rows = db.execute(query, params).fetchall()

        fetched = evaluated = attempted = 0
        diagnostics = {"attempted": 0, "result_not_published": 0, "result_pages_ok": 0,
                       "orders_parsed": 0, "http_errors": 0, "missing_slug": 0,
                       "skipped_in_progress": 0, "evaluated": 0,
                       "result_feed_pages_ok": 0, "result_feed_orders_parsed": 0,
                       "result_feed_missing": 0}
        error_samples = []
        not_published_samples = []
        in_progress_samples = []
        http_error_samples = []
        missing_slug_samples = []
        self._boaters_result_refresh_status = {"running": True, "date": race_date, "diagnostics": diagnostics,
                                               "errors": [], "processed": 0, "total": len(rows),
                                               "fetched": 0, "evaluated": 0,
                                               "current_race": None, "progress_percent": 0,
                                               "updated_at": datetime.now(ZoneInfo("Asia/Tokyo")).isoformat()}
        errors = []
        today = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
        progress_cache = {}
        results_payload_cache = {}
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True,
                                     headers={"User-Agent": "Mozilla/5.0 (compatible; BOATAI/1.0)"}) as client:
            for row_index, (race_date, venue_code, race_no) in enumerate(rows, start=1):
                self._boaters_result_refresh_status.update({
                    "processed": row_index,
                    "total": len(rows),
                    "current_race": f"{race_date}-{venue_code}-{race_no}R",
                    "progress_percent": int(row_index / max(1, len(rows)) * 100),
                    "updated_at": datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(),
                })
                if attempted >= max_refresh:
                    break
                try:
                    date_text = str(race_date)
                    if date_text > today:
                        continue
                    if date_text == today:
                        if date_text not in progress_cache:
                            try:
                                progress_cache[date_text] = await self._load_official_race_progress(date_text)
                            except (httpx.HTTPError, ValueError, TypeError):
                                progress_cache[date_text] = {}
                        venue_progress = progress_cache[date_text].get(str(venue_code))
                        if venue_progress:
                            current_race = int(venue_progress["current_race"])
                            progress = venue_progress.get("progress")
                            if int(race_no) > current_race or (
                                int(race_no) == current_race and progress in ("発売開始前", "発売中", "レース中")
                            ):
                                diagnostics["skipped_in_progress"] += 1
                                if len(in_progress_samples) < 20:
                                    in_progress_samples.append(f"{date_text}-{venue_code}-{race_no}R")
                                continue
                    # First use the maintained daily results JSON feed. This avoids
                    # the BOATERS HTML page, which may return HTTP 403 to server requests.
                    # It is cached once per date and only accepted when a valid finish order exists.
                    if date_text not in results_payload_cache:
                        try:
                            results_payload_cache[date_text] = await self._load_results_payload(date_text)
                        except Exception as feed_exc:
                            logger.warning("RESULT_FEED_UNAVAILABLE date=%s error=%s",
                                           date_text, type(feed_exc).__name__)
                            results_payload_cache[date_text] = {}
                    stadium_data = (
                        ((results_payload_cache[date_text].get("programs") or {}).get("stadiums") or {})
                        .get(str(int(venue_code))) or {}
                    )
                    race_data = (stadium_data.get("races") or {}).get(str(int(race_no))) or {}
                    feed_result = race_data.get("result") if isinstance(race_data, dict) else None
                    feed_order = self._extract_actual_order(feed_result)
                    if not feed_order or len(feed_order) < 3:
                        diagnostics["result_feed_missing"] += 1
                    if feed_order and len(feed_order) >= 3:
                        result_data = {
                            **feed_result,
                            "source": "Boatrace Open API result feed",
                            "source_url": f"https://boatraceopenapi.github.io/api/v1/{date_text[:4]}/{date_text}.json",
                        }
                        diagnostics["result_feed_pages_ok"] = diagnostics.get("result_feed_pages_ok", 0) + 1
                        diagnostics["result_feed_orders_parsed"] = diagnostics.get("result_feed_orders_parsed", 0) + 1
                        if self._save_race_result(date_text, str(venue_code), int(race_no), result_data):
                            fetched += 1
                            evaluated += 1
                            diagnostics["evaluated"] = evaluated
                            self._boaters_result_refresh_status.update({"fetched": fetched, "evaluated": evaluated})
                        continue
                    attempted += 1
                    diagnostics["attempted"] = attempted
                    slug = BOATERS_SLUGS.get(int(venue_code))
                    if not slug:
                        diagnostics["missing_slug"] += 1
                        if len(missing_slug_samples) < 20:
                            missing_slug_samples.append(f"{date_text}-{venue_code}-{race_no}R")
                        continue
                    if len(date_text) != 8:
                        continue
                    url = f"https://boaters-boatrace.com/race/{slug}/{date_text[:4]}-{date_text[4:6]}-{date_text[6:]}/{int(race_no)}R/race-result"
                    response = await client.get(url)
                    if response.status_code == 404:
                        diagnostics["result_not_published"] += 1
                        if len(not_published_samples) < 20:
                            not_published_samples.append(f"{date_text}-{venue_code}-{race_no}R")
                        continue
                    response.raise_for_status()
                    diagnostics["result_pages_ok"] += 1
                    parser = _BoatersTableParser()
                    parser.feed(response.text)
                    order = parser.finish_order()
                    if not order:
                        diagnostics["parse_empty"] += 1
                        if len(error_samples) < 8:
                            error_samples.append({"race": f"{date_text}-{venue_code}-{race_no}R",
                                                  "reason": "result_page_loaded_but_finish_order_not_found",
                                                  "table_rows": parser.rows[:8]})
                        continue
                    result_data = {
                        "racers": {
                            str(lane): {"entry_number": lane, "place_number": rank}
                            for rank, lane in enumerate(order, start=1)
                        },
                        "source": "BOATERS",
                        "source_url": url,
                    }
                    diagnostics["orders_parsed"] += 1
                    if self._save_race_result(date_text, str(venue_code), int(race_no), result_data):
                        fetched += 1
                        self._boaters_result_refresh_status["fetched"] = fetched
                        if self._evaluate_saved_prediction(date_text, str(venue_code), int(race_no), result_data):
                            evaluated += 1
                            diagnostics["evaluated"] = evaluated
                            self._boaters_result_refresh_status["evaluated"] = evaluated
                except httpx.HTTPStatusError as exc:
                    diagnostics["http_errors"] += 1
                    detail = f"{date_text}-{venue_code}-{race_no}R: HTTP {exc.response.status_code}"
                    errors.append(detail)
                    if len(http_error_samples) < 20:
                        http_error_samples.append(detail)
                except (httpx.HTTPError, ValueError, TypeError) as exc:
                    diagnostics["http_errors"] += 1
                    detail = f"{date_text}-{venue_code}-{race_no}R: {type(exc).__name__}"
                    errors.append(detail)
                    if len(http_error_samples) < 20:
                        http_error_samples.append(detail)
        result = {"fetched": fetched, "evaluated": evaluated, "source": "BOATERS",
                  "diagnostics": diagnostics, "errors": errors[:10], "parse_samples": error_samples,
                  "not_published_samples": not_published_samples,
                  "in_progress_samples": in_progress_samples,
                  "http_error_samples": http_error_samples,
                  "missing_slug_samples": missing_slug_samples}
        self._boaters_result_refresh_status = {"running": False, "date": race_date, **result,
                                               "updated_at": datetime.now(ZoneInfo("Asia/Tokyo")).isoformat()}
        return result

    async def refresh_boaters_fund_settlements(self, race_date: str | None = None, limit: int = 50):
        """Settle pending or previously auto-settled fund records from BOATERS results."""
        if not self._db_available:
            return {"fetched": 0, "settled": 0, "settlements": [], "source": "BOATERS"}
        target = race_date or datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
        try:
            parsed = datetime.strptime(target, "%Y%m%d").date()
        except (TypeError, ValueError):
            raise ProviderNotConfigured("日付はYYYYMMDD形式で指定してください。")
        if parsed > datetime.now(ZoneInfo("Asia/Tokyo")).date() or (datetime.now(ZoneInfo("Asia/Tokyo")).date() - parsed).days > 30:
            raise ProviderNotConfigured("BOATERS精算の対象は今日から過去30日以内です。")
        with self._db_connect() as db:
            rows = db.execute("""
                SELECT record_key, venue_code, race_no, tickets_json, settled, settlement_source
                FROM fund_records
                WHERE race_date=? AND (settled=0 OR settlement_source='published-trifecta-result' OR payout=0)
                ORDER BY venue_code, race_no
                LIMIT ?
            """, (target, max(1, min(int(limit), 100)))).fetchall()
        diagnostics = {
            "target_records": len(rows), "checked_records": 0,
            "result_pages_ok": 0, "result_not_published": 0,
            "missing_trifecta": 0, "invalid_ticket_data": 0,
            "unsupported_venue": 0, "request_errors": 0,
            "http_status_errors": 0, "timeout_errors": 0,
            "last_error_type": None, "last_http_status": None,
        }
        fetched = settled = 0
        settlements = []
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True,
                                     headers={"User-Agent": "Mozilla/5.0 (compatible; KRESTIVA-AI/1.0)"}) as client:
            for record_key, venue_code, race_no, tickets_json, was_settled, old_source in rows:
                diagnostics["checked_records"] += 1
                try:
                    venue_no, race_number = int(venue_code), int(race_no)
                    slug = BOATERS_SLUGS.get(venue_no)
                    if not slug:
                        diagnostics["unsupported_venue"] += 1
                        continue
                    url = f"https://boaters-boatrace.com/race/{slug}/{target[:4]}-{target[4:6]}-{target[6:]}/{race_number}R/race-result"
                    response = await client.get(url)
                    if response.status_code == 404:
                        diagnostics["result_not_published"] += 1
                        continue
                    response.raise_for_status()
                    diagnostics["result_pages_ok"] += 1
                    parser = _BoatersTableParser()
                    parser.feed(response.text)
                    trifecta = parser.trifecta_payout()
                    order = parser.finish_order()
                    # A published 3連単 combination itself encodes 1st-2nd-3rd.
                    # Use it only when the separate finish-order table is unavailable.
                    if (not order or len(order) < 3) and trifecta:
                        order = [int(part) for part in trifecta["combination"].split("-")]
                    if not order or len(order) < 3 or not trifecta:
                        diagnostics["missing_trifecta"] += 1
                        continue
                    winning = "-".join(str(x) for x in order[:3])
                    if winning != trifecta["combination"]:
                        diagnostics["missing_trifecta"] += 1
                        continue
                    try:
                        tickets = json.loads(tickets_json or "[]")
                    except (TypeError, ValueError):
                        diagnostics["invalid_ticket_data"] += 1
                        continue
                    if not isinstance(tickets, list) or not tickets:
                        diagnostics["invalid_ticket_data"] += 1
                        continue
                    payout = 0
                    valid = True
                    for ticket in tickets:
                        if not isinstance(ticket, dict):
                            valid = False
                            break
                        combination = re.sub(r"\s+", "", str(ticket.get("ticket") or ""))
                        if not re.fullmatch(r"[1-6]-[1-6]-[1-6]", combination) or len(set(combination.split("-"))) != 3:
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
                        if combination == winning:
                            payout += amount * int(trifecta["payout_per_100"]) // 100
                    if not valid:
                        diagnostics["invalid_ticket_data"] += 1
                        continue
                    fetched += 1
                    collected_at = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="seconds")
                    with self._db_connect() as db:
                        result = db.execute("""
                            UPDATE fund_records
                            SET payout=?, actual_order_json=?, settlement_source='BOATERS',
                                settled=1, updated_at=?
                            WHERE record_key=? AND (settled=0 OR settlement_source='published-trifecta-result' OR payout=0)
                        """, (payout, json.dumps(order, ensure_ascii=False), collected_at, record_key))
                    if getattr(result, "rowcount", 1) != 0:
                        settled += 1
                        settlements.append({
                            "venue_code": venue_no, "race_no": race_number,
                            "actual_order": order, "trifecta": trifecta,
                            "payout": payout,
                            "settlement_source": "BOATERS",
                        })
                except httpx.HTTPStatusError as exc:
                    diagnostics["request_errors"] += 1
                    diagnostics["http_status_errors"] += 1
                    diagnostics["last_error_type"] = type(exc).__name__
                    diagnostics["last_http_status"] = int(exc.response.status_code)
                    logger.warning("BOATERS_FUND_SETTLEMENT_HTTP_FAILED key=%s status=%s", record_key, exc.response.status_code)
                except httpx.TimeoutException as exc:
                    diagnostics["request_errors"] += 1
                    diagnostics["timeout_errors"] += 1
                    diagnostics["last_error_type"] = type(exc).__name__
                    logger.warning("BOATERS_FUND_SETTLEMENT_TIMEOUT key=%s", record_key)
                except (httpx.HTTPError, ValueError, TypeError, sqlite3.Error) as exc:
                    diagnostics["request_errors"] += 1
                    diagnostics["last_error_type"] = type(exc).__name__
                    logger.warning("BOATERS_FUND_SETTLEMENT_FAILED key=%s error=%s", record_key, type(exc).__name__)
        return {"fetched": fetched, "settled": settled, "settlements": settlements,
                "diagnostics": diagnostics, "source": "BOATERS"}

    async def refresh_prediction_results_from_archive(self, limit: int = 100, race_date: str | None = None):
        """Import published finish orders, optionally restricted to one race date."""
        if not self._db_available:
            return {"fetched": 0, "source": "Boatrace Open API Results v3"}
        target_race_date = str(race_date) if race_date is not None else None
        if target_race_date is not None:
            if not re.fullmatch(r"\d{8}", target_race_date):
                raise ValueError("日付はYYYYMMDD形式で指定してください。")
            datetime.strptime(target_race_date, "%Y%m%d")
        query = """
            SELECT p.race_date, p.venue_code, p.race_no, r.result_json
            FROM race_predictions p
            LEFT JOIN race_evaluations e
              ON e.race_date=p.race_date AND e.venue_code=p.venue_code AND e.race_no=p.race_no
            LEFT JOIN race_results r
              ON r.race_date=p.race_date AND r.venue_code=p.venue_code AND r.race_no=p.race_no
            WHERE e.race_no IS NULL
        """
        params = []
        if race_date is not None:
            query += " AND p.race_date=?"
            params.append(str(race_date))
        query += " ORDER BY p.race_date DESC, p.venue_code, p.race_no LIMIT ?"
        params.append(max(1, min(int(limit), 288)))
        with self._db_connect() as db:
            rows = db.execute(query, params).fetchall()

        fetched = 0
        reevaluated_saved_results = 0
        diagnostics = {
            "pending_rows": len(rows),
            "saved_result_present": 0,
            "saved_result_json_invalid": 0,
            "saved_result_order_missing": 0,
            "saved_result_evaluation_failed": 0,
            "archive_result_missing": 0,
            "archive_result_invalid": 0,
            "archive_saved": 0,
            "archive_fetch_failed": 0,
        }
        checked_dates = set()
        payout_results_by_date = {}
        payout_page_diagnostics = {"pages_fetched": 0, "results_imported": 0, "fetch_errors": []}
        pending_payout_rows = []
        for row_date, venue_code, race_no, saved_result_json in rows:
            race_date = str(row_date or "").strip()
            # Only request a results archive for a real calendar date in YYYYMMDD.
            # Legacy/corrupt rows must not turn into malformed upstream URLs.
            if not re.fullmatch(r"\d{8}", race_date):
                continue
            try:
                datetime.strptime(race_date, "%Y%m%d")
                venue_number = int(venue_code)
                race_number = int(race_no)
            except (TypeError, ValueError):
                continue
            if venue_number not in range(1, 25) or race_number not in range(1, 13):
                continue

            # Repair evaluations from result payloads already persisted in the DB
            # before making another upstream request. This recovers rows where the
            # result was saved successfully but its evaluation was not.
            if saved_result_json:
                diagnostics["saved_result_present"] += 1
                try:
                    saved_result_data = json.loads(saved_result_json)
                except (TypeError, ValueError, json.JSONDecodeError):
                    saved_result_data = None
                    diagnostics["saved_result_json_invalid"] += 1
                if isinstance(saved_result_data, dict):
                    actual_from_saved = self._extract_actual_order(saved_result_data)
                    if not actual_from_saved or len(actual_from_saved) < 3:
                        diagnostics["saved_result_order_missing"] += 1
                    elif self._evaluate_saved_prediction(
                        race_date, str(venue_code), race_number, saved_result_data
                    ):
                        reevaluated_saved_results += 1
                        continue
                    else:
                        diagnostics["saved_result_evaluation_failed"] += 1

            if race_date not in checked_dates:
                checked_dates.add(race_date)
                try:
                    # The server worker polls every few minutes. Bypass the
                    # 30-minute date cache so results published since the
                    # previous poll are visible without an open Safari tab.
                    self._results_payload_cache.pop(race_date, None)
                    self._results_payload_cache[race_date] = {
                        "payload": await self._load_results_payload(race_date),
                        "loaded_at": monotonic(),
                    }
                except (httpx.HTTPError, ValueError, TypeError):
                    diagnostics["archive_fetch_failed"] += 1
                    continue
            archive = self._results_payload_cache.get(race_date, {}).get("payload") or {}
            stadiums = ((archive.get("programs") or {}).get("stadiums") or {})
            stadium = stadiums.get(str(venue_code)) or stadiums.get(str(venue_number))
            races = (stadium or {}).get("races") or {}
            race = races.get(str(race_number)) or {}
            result = race.get("result") if isinstance(race, dict) else None
            if not isinstance(result, dict):
                diagnostics["archive_result_missing"] += 1
                pending_payout_rows.append((race_date, str(venue_code), race_number))
                continue
            racers = result.get("racers") or {}
            if not isinstance(racers, (dict, list)):
                diagnostics["archive_result_invalid"] += 1
                continue
            result_data = {
                "result": result,
                "source": "Boatrace Open API Results v3 (非公式)",
            }
            actual = self._extract_actual_order(result_data)
            if actual and len(actual) >= 3:
                if self._save_race_result(race_date, str(venue_code), race_number, result_data):
                    fetched += 1
                    diagnostics["archive_saved"] += 1
                else:
                    diagnostics["saved_result_evaluation_failed"] += 1
            else:
                diagnostics["archive_result_invalid"] += 1
                pending_payout_rows.append((race_date, str(venue_code), race_number))

        # The official daily payout page may publish a winning trifecta before
        # the unofficial JSON archive catches up. The ordered combination is
        # sufficient to evaluate the first three places.
        if pending_payout_rows:
            for pending_date in sorted({item[0] for item in pending_payout_rows}):
                try:
                    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True,
                                                 headers={"User-Agent": "Mozilla/5.0"}) as client:
                        response = await client.get(
                            f"https://www.boatrace.jp/owpc/pc/race/pay?hd={pending_date}"
                        )
                        response.raise_for_status()
                    payout_parser = _OfficialPayoutTableParser(BOAT_RACE_VENUE_NAMES.values())
                    payout_parser.feed(response.text)
                    payout_results_by_date[pending_date] = payout_parser.results()
                    payout_page_diagnostics["pages_fetched"] += 1
                except (httpx.HTTPError, ValueError, TypeError) as exc:
                    payout_page_diagnostics["fetch_errors"].append(
                        f"{pending_date}: {type(exc).__name__}"
                    )
                    payout_results_by_date[pending_date] = {}

            for pending_date, venue_code, race_number in pending_payout_rows:
                venue_name = BOAT_RACE_VENUE_NAMES.get(int(venue_code))
                payout = (payout_results_by_date.get(pending_date) or {}).get((venue_name, race_number))
                if not payout:
                    continue
                result_data = {
                    "result": {
                        "payouts": {
                            "trifecta": [{
                                "combination": payout["combination"],
                                "payout": payout["payout"],
                                "popularity": payout.get("popularity"),
                            }]
                        }
                    },
                    "source": "BOATRACE official daily payout page",
                    "source_url": f"https://www.boatrace.jp/owpc/pc/race/pay?hd={pending_date}",
                }
                if self._save_race_result(pending_date, venue_code, race_number, result_data):
                    fetched += 1
                    payout_page_diagnostics["results_imported"] += 1

        # The public results feed can lag or omit individual races. Use the
        # existing BOATERS result-page parser as a fallback for predictions
        # that are still unevaluated after the archive pass.
        fallback = {"fetched": 0, "evaluated": 0, "source": "BOATERS",
                    "diagnostics": {}, "errors": []}
        if target_race_date is not None and (diagnostics["archive_result_missing"]
                                      or diagnostics["archive_result_invalid"]
                                      or diagnostics["archive_fetch_failed"]):
            try:
                fallback = await self.refresh_boaters_results(
                    limit=min(50, max(1, diagnostics["pending_rows"])),
                    race_date=target_race_date,
                )
            except (httpx.HTTPError, ValueError, TypeError) as exc:
                fallback = {"fetched": 0, "evaluated": 0, "source": "BOATERS",
                            "diagnostics": {}, "errors": [type(exc).__name__]}
        return {
            "fetched": fetched + int(fallback.get("fetched") or 0),
            "reevaluated_saved_results": reevaluated_saved_results,
            "checked_dates": len(checked_dates),
            "diagnostics": diagnostics,
            "official_payout_page": payout_page_diagnostics,
            "fallback": fallback,
            "source": "Boatrace Open API Results v1 + BOATRACE official payout page + BOATERS fallback",
            "note": "保存済み結果を再検証し、公式アーカイブにないレースはBOATERSの結果ページで補完します。",
        }

    def get_prediction_audit(self, limit: int = 50, race_date: str | None = None):
        """Return recent predictions, optionally scoped to a single race date."""
        status = self.get_prediction_performance(race_date=race_date)
        status["items"] = []
        status["audit_date"] = race_date
        if not self._db_available:
            return status
        try:
            query = """
                SELECT p.race_date, p.venue_code, p.race_no, p.heads_json,
                       p.ranking_json, p.scenarios_json, p.predicted_tickets_json,
                       p.feature_evidence_json, p.prediction_source, p.saved_at,
                       r.result_json, r.source, r.collected_at,
                       pc.payload_json AS popularity_payload_json,
                       e.actual_order_json, e.head_hit, e.head_candidate_hit, e.rideside_hit, e.evaluated_at
                FROM race_predictions p
                LEFT JOIN race_results r
                  ON r.race_date=p.race_date AND r.venue_code=p.venue_code AND r.race_no=p.race_no
                LEFT JOIN race_evaluations e
                  ON e.race_date=p.race_date AND e.venue_code=p.venue_code AND e.race_no=p.race_no
                LEFT JOIN race_popularity_cache pc
                  ON pc.race_date=p.race_date AND pc.venue_code=p.venue_code AND pc.race_no=p.race_no
            """
            params = []
            if race_date is not None:
                query += " WHERE p.race_date=?"
                params.append(str(race_date))
            query += " ORDER BY p.race_date DESC, p.venue_code, p.race_no LIMIT ?"
            params.append(max(1, min(int(limit), 288)))
            with self._db_connect() as db:
                db.row_factory = sqlite3.Row
                rows = db.execute(query, params).fetchall()
            for row in rows:
                result_payload = json.loads(row["result_json"]) if row["result_json"] else None
                actual = json.loads(row["actual_order_json"]) if row["actual_order_json"] else None
                parsed = self._extract_actual_order(result_payload) if result_payload else None
                result_trifecta = None
                if isinstance(result_payload, dict):
                    result_trifecta = (
                        (result_payload.get("payouts") or {}).get("trifecta")
                        if isinstance(result_payload.get("payouts"), dict)
                        else (((result_payload.get("result") or {}).get("payouts") or {}).get("trifecta")
                              if isinstance(result_payload.get("result"), dict) else None)
                    )
                popularity_payload = json.loads(row["popularity_payload_json"]) if row["popularity_payload_json"] else None
                cached_trifecta = (
                    (popularity_payload.get("payouts") or {}).get("trifecta")
                    if isinstance(popularity_payload, dict) and isinstance(popularity_payload.get("payouts"), dict)
                    else None
                )
                if cached_trifecta:
                    base_entries = result_trifecta if isinstance(result_trifecta, list) else (
                        list(result_trifecta.values()) if isinstance(result_trifecta, dict) else []
                    )
                    cache_entries = cached_trifecta if isinstance(cached_trifecta, list) else (
                        list(cached_trifecta.values()) if isinstance(cached_trifecta, dict) else []
                    )
                    for base in base_entries:
                        if not isinstance(base, dict):
                            continue
                        for cached in cache_entries:
                            if not isinstance(cached, dict):
                                continue
                            base_combo = str(base.get("combination") or base.get("ticket") or "").replace("－", "-")
                            cached_combo = str(cached.get("combination") or cached.get("ticket") or "").replace("－", "-")
                            if base_combo == cached_combo and cached.get("popularity") is not None:
                                base["popularity"] = cached["popularity"]
                    if not base_entries:
                        result_trifecta = cache_entries
                # A stale/incomplete result payload is not proof of a race result.
                # Treat it as pending until a valid finish order can be parsed.
                state = "evaluated" if actual else ("waiting_result" if result_payload else "waiting_result")
                prediction_day = datetime.strptime(row["race_date"], "%Y%m%d").date()
                today_jst = datetime.now(ZoneInfo("Asia/Tokyo")).date()
                if state != "evaluated":
                    if prediction_day > today_jst:
                        state = "not_started"
                    elif prediction_day < today_jst:
                        state = "result_unavailable"
                status["items"].append({
                    "race_date": row["race_date"], "venue_code": row["venue_code"],
                    "race_no": row["race_no"], "predicted_heads": json.loads(row["heads_json"]),
                    "predicted_tickets": json.loads(row["predicted_tickets_json"] or "[]"),
                    "feature_evidence": json.loads(row["feature_evidence_json"] or "{}"),
                    "prediction_source": row["prediction_source"] or "legacy",
                    "predicted_ranking": [
                        {"boat": item.get("boat"), "score_percent": item.get("score_percent")}
                        for item in (json.loads(row["ranking_json"]) if row["ranking_json"] else [])
                        if isinstance(item, dict)
                    ][:6],
                    "actual_order": actual or parsed, "head_hit": bool(row["head_hit"]) if row["head_hit"] is not None else None,
                    "head_candidate_hit": bool(row["head_candidate_hit"]) if row["head_candidate_hit"] is not None else None,
                    "rideside_hit": bool(row["rideside_hit"]) if row["rideside_hit"] is not None else None,
                    "state": state, "saved_at": row["saved_at"], "result_source": row["source"],
                    "result_collected_at": row["collected_at"], "evaluated_at": row["evaluated_at"],
                    "result_payload_keys": list(result_payload.keys()) if isinstance(result_payload, dict) else None,
                    "result_racers_sample": (
                        {str(k): {kk: vv for kk, vv in v.items() if kk in
                         ("entry_number", "place_number", "place_number_source", "rank", "boat", "lane")}
                         for k, v in list((result_payload.get("racers") or {}).items())[:6]
                         if isinstance(v, dict)}
                        if isinstance(result_payload, dict) and isinstance(result_payload.get("racers"), dict)
                        else None
                    ),
                    "result_payouts_trifecta": result_trifecta
                })
        except (sqlite3.Error, ValueError, TypeError):
            status["audit_error"] = "検証データの読み込みに失敗しました"
        return status

    async def _load_official_race_progress(self, race_date: str):
        """Fetch official venue progress once per date; refresh the live sales state every 30 seconds."""
        cached = self._official_index_cache.get(race_date)
        if cached and monotonic() - cached["loaded_at"] < 30:
            return cached["venues"]
        async with self._official_index_lock:
            cached = self._official_index_cache.get(race_date)
            if cached and monotonic() - cached["loaded_at"] < 30:
                return cached["venues"]
            url = f"https://www.boatrace.jp/owpc/pc/race/index?hd={race_date}"
            headers = {
                "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Version/17.0 Mobile/15E148 Safari/604.1",
                "Accept-Language": "ja-JP,ja;q=0.9,en;q=0.8",
            }
            async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True, headers=headers) as client:
                response = await client.get(url)
                response.raise_for_status()
            parser = _OfficialRaceIndexParser()
            parser.feed(response.text)
            venues = {}
            for row in parser.rows:
                text = row["text"]
                for venue_no in range(1, 25):
                    venue_name = BOAT_RACE_VENUE_NAMES[venue_no]
                    has_venue = venue_name in text or any(
                        re.search(rf"(?:[?&])jcd={venue_no:02d}(?:&|$)", link)
                        for link in row["links"]
                    )
                    if has_venue:
                        # Official index markup varies slightly between venues/days.
                        # Normalize whitespace and accept both "1R以降" and "1R ～" forms.
                        normalized = re.sub(r"\s+", "", text)
                        match = re.search(r"(\d{1,2})R(?:以降|~|〜|～)?(発売開始前|発売中|レース中|終了)", normalized)
                        if not match:
                            match = re.search(r"(\d{1,2})R(?:以降|~|〜|～)?(発売開始前|発売中|レース中|終了)", text)
                        if match:
                            venues[str(venue_no)] = {
                                "current_race": int(match.group(1)),
                                "progress": match.group(2),
                                "row_text": text[:240],
                            }
            self._official_index_cache[race_date] = {"loaded_at": monotonic(), "venues": venues}
            return venues

    async def enrich_prediction_audit_status(self, status):
        """Use the program feed's scheduled closing times to label pending races."""
        now_jst = datetime.now(ZoneInfo("Asia/Tokyo"))
        payloads = {}
        official_progress = {}
        for item in status.get("items", []):
            if item.get("state") == "evaluated":
                continue
            race_date = str(item.get("race_date") or "")
            venue_code = str(item.get("venue_code") or "")
            try:
                day = datetime.strptime(race_date, "%Y%m%d").date()
            except ValueError:
                item["state"] = "result_unavailable"
                continue
            if day > now_jst.date():
                item["state"] = "not_started"
                continue
            if day < now_jst.date():
                item["state"] = "result_unavailable"
                continue
            # The official race index exposes the venue's current race/progress.
            # It is more useful than the open feed's ticket-deadline field for
            # distinguishing future races from the currently active race.
            try:
                if race_date not in official_progress:
                    official_progress[race_date] = await self._load_official_race_progress(race_date)
                progress = official_progress[race_date].get(venue_code)
                if progress:
                    race_no = int(item.get("race_no"))
                    current_race = progress["current_race"]
                    if race_no > current_race:
                        item["state"] = "not_started"
                        item["official_progress"] = progress["progress"]
                        continue
                    if race_no == current_race:
                        state_by_progress = {
                            "発売開始前": "not_started",
                            "発売中": "on_sale",
                            "レース中": "in_race",
                            "終了": "waiting_result",
                        }
                        item["state"] = state_by_progress.get(progress["progress"], "race_status_unknown")
                        item["official_progress"] = progress["progress"]
                        continue
                    item["state"] = "waiting_result"
                    item["official_progress"] = progress["progress"]
                    continue
            except (httpx.HTTPError, ValueError, TypeError, AttributeError):
                pass
            try:
                if race_date not in payloads:
                    payloads[race_date] = await self._load_payload(race_date)
                stadium = ((payloads[race_date].get("programs") or {}).get("stadiums") or {}).get(venue_code) or {}
                race = (stadium.get("races") or {}).get(str(item.get("race_no"))) or {}
                closed = race.get("closed_at") or ""
                close_dt = None
                if "T" in closed:
                    close_dt = datetime.fromisoformat(closed.replace("Z", "+00:00"))
                    if close_dt.tzinfo is None:
                        close_dt = close_dt.replace(tzinfo=ZoneInfo("Asia/Tokyo"))
                    close_dt = close_dt.astimezone(ZoneInfo("Asia/Tokyo"))
                elif len(closed) >= 5 and ":" in closed:
                    close_dt = datetime.combine(day, datetime.strptime(closed[-5:], "%H:%M").time(), tzinfo=ZoneInfo("Asia/Tokyo"))
                if close_dt:
                    item["state"] = "not_started" if now_jst < close_dt else "race_status_unknown"
                else:
                    # No schedule time was supplied by the feed. Do not imply
                    # that the race has started or that a result is overdue.
                    item["state"] = "schedule_unknown"
                item["scheduled_close"] = closed or None
            except (httpx.HTTPError, ValueError, TypeError, AttributeError):
                # Schedule lookup failed: keep the state neutral instead of
                # asserting that the race has started or is awaiting a result.
                item["state"] = "schedule_unknown"
        return status

    def get_daily_data_coverage(self, race_date: str):
        """Compare saved predictions, results, evaluations and odds snapshots for one date."""
        if not self._db_available:
            return {"enabled": False, "date": race_date, "error": "database_unavailable"}
        if not re.fullmatch(r"^\d{8}$", str(race_date)):
            raise ValueError("日付はYYYYMMDD形式で指定してください。")
        try:
            datetime.strptime(str(race_date), "%Y%m%d")
        except ValueError as exc:
            raise ValueError("指定された日付が正しくありません。") from exc
        try:
            with self._db_connect() as db:
                totals = db.execute("""
                    SELECT
                      (SELECT COUNT(*) FROM race_predictions WHERE race_date=?) AS predictions,
                      (SELECT COUNT(*) FROM race_predictions WHERE race_date=? AND prediction_source='auto') AS auto_predictions,
                      (SELECT COUNT(*) FROM race_results WHERE race_date=?) AS results,
                      (SELECT COUNT(*) FROM race_evaluations WHERE race_date=?) AS evaluations,
                      (SELECT COUNT(*) FROM race_odds_snapshots WHERE race_date=?) AS odds_snapshots,
                      (SELECT COUNT(*) FROM odds_update_status WHERE race_date=? AND last_success IS NOT NULL AND COALESCE(odds_count,0)>0) AS odds_success,
                      (SELECT COUNT(*) FROM odds_update_status WHERE race_date=?) AS odds_attempted
                """, (race_date, race_date, race_date, race_date, race_date, race_date, race_date)).fetchone()
                odds_rows = db.execute("""
                    SELECT venue_code, race_no, attempted_at, succeeded, source, error, odds_count
                    FROM odds_capture_attempts WHERE race_date=?
                    ORDER BY attempted_at DESC
                """, (race_date,)).fetchall()
                venues = db.execute("""
                    SELECT venue_code,
                      SUM(predictions) AS predictions,
                      SUM(auto_predictions) AS auto_predictions,
                      SUM(results) AS results,
                      SUM(evaluations) AS evaluations,
                      SUM(odds_snapshots) AS odds_snapshots,
                      SUM(odds_success) AS odds_success,
                      SUM(odds_attempted) AS odds_attempted
                    FROM (
                      SELECT venue_code, COUNT(*) predictions,
                        SUM(CASE WHEN prediction_source='auto' THEN 1 ELSE 0 END) auto_predictions,
                        0 results, 0 evaluations, 0 odds_snapshots, 0 odds_success, 0 odds_attempted
                      FROM race_predictions WHERE race_date=? GROUP BY venue_code
                      UNION ALL
                      SELECT venue_code,0,0,COUNT(*),0,0,0,0
                      FROM race_results WHERE race_date=? GROUP BY venue_code
                      UNION ALL
                      SELECT venue_code,0,0,0,COUNT(*),0,0,0
                      FROM race_evaluations WHERE race_date=? GROUP BY venue_code
                      UNION ALL
                      SELECT venue_code,0,0,0,0,COUNT(*),0,0
                      FROM race_odds_snapshots WHERE race_date=? GROUP BY venue_code
                      UNION ALL
                      SELECT venue_code,0,0,0,0,0,
                        SUM(CASE WHEN last_success IS NOT NULL AND COALESCE(odds_count,0)>0 THEN 1 ELSE 0 END),
                        COUNT(*)
                      FROM odds_update_status WHERE race_date=? GROUP BY venue_code
                    ) coverage GROUP BY venue_code ORDER BY venue_code
                """, (race_date, race_date, race_date, race_date, race_date)).fetchall()
            failed_rows = [row for row in odds_rows if not bool(row[3]) or int(row[6] or 0) < 120]
            failure_categories = {}
            source_categories = {}
            for row in failed_rows:
                category = classify_odds_failure(row[5] or "")
                failure_categories[category] = failure_categories.get(category, 0) + 1
                source = str(row[4] or "source_unknown")
                source_categories[source] = source_categories.get(source, 0) + 1
            return {
                "enabled": True, "date": race_date,
                "predictions": int(totals[0] or 0), "auto_predictions": int(totals[1] or 0),
                "results": int(totals[2] or 0), "evaluations": int(totals[3] or 0),
                "odds_snapshots": int(totals[4] or 0), "odds_success": int(totals[5] or 0),
                "odds_attempted": int(totals[6] or 0),
                "odds_t10_attempted": sum(1 for row in odds_rows if "締切10分前" in str(row[4] or "")),
                "odds_t10_success": sum(1 for row in odds_rows if "締切10分前" in str(row[4] or "") and bool(row[3]) and int(row[6] or 0) >= 120),
                "odds_t5_attempted": sum(1 for row in odds_rows if "締切5分前" in str(row[4] or "")),
                "odds_t5_success": sum(1 for row in odds_rows if "締切5分前" in str(row[4] or "") and row[3] and int(row[6] or 0) >= 120),
                "odds_failure_categories": [
                    {"category": key, "count": count}
                    for key, count in sorted(failure_categories.items(), key=lambda item: (-item[1], item[0]))
                ],
                "odds_failure_sources": [
                    {"source": key, "count": count}
                    for key, count in sorted(source_categories.items(), key=lambda item: (-item[1], item[0]))
                ],
                "odds_failures": [
                    {"venue_code": str(row[0]), "race_no": int(row[1] or 0),
                     "attempted_at": row[2], "source": str(row[4] or ""),
                     "error_category": classify_odds_failure(row[5] or ""),
                     "error": str(row[5] or "取得成功記録なし")[:240], "odds_count": int(row[6] or 0)}
                    for row in failed_rows
                ][:20],
                "predictions_without_result": max(0, int(totals[0] or 0)-int(totals[2] or 0)),
                "results_without_prediction": max(0, int(totals[2] or 0)-int(totals[0] or 0)),
                "results_without_evaluation": max(0, int(totals[2] or 0)-int(totals[3] or 0)),
                "venues": [
                    {"venue_code": str(row[0]), "predictions": int(row[1] or 0),
                     "auto_predictions": int(row[2] or 0), "results": int(row[3] or 0),
                     "evaluations": int(row[4] or 0), "odds_snapshots": int(row[5] or 0),
                     "odds_success": int(row[6] or 0), "odds_attempted": int(row[7] or 0)}
                    for row in venues
                ],
            }
        except (sqlite3.Error, TypeError, ValueError) as exc:
            return {"enabled": False, "date": race_date, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}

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
                "diagnostics": {"history_rows": 0, "history_races": 0, "explicit_t5": 0, "explicit_t10": 0, "inferred_t5": 0, "inferred_t10": 0, "unclassified": 0, "outside_window": 0, "invalid_odds_payload": 0, "valid_snapshots": 0, "races_without_snapshot": 0, "insufficient_ticket_odds": 0, "missing_ticket_sets": 0},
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
                    target = int(payload.get("capture_target_minutes") or 0)
                    explicit_target = target in (5, 10)
                    # Backward-compatible classification: older snapshots may
                    # have the capture timestamp and scheduled deadline without
                    # an explicit target label.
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
                        if payload.get("seconds_before_deadline") is not None or payload.get("scheduled_deadline"):
                            diag["outside_window"] += 1
                    odds = payload.get("odds") or payload.get("live_odds") or {}
                    if target not in (5, 10):
                        continue
                    if not isinstance(odds, dict):
                        diag["invalid_odds_payload"] += 1
                        continue
                    clean = {}
                    for ticket, value in odds.items():
                        try:
                            odd = float(value)
                        except (TypeError, ValueError):
                            continue
                        if re.fullmatch(r"[1-6]-[1-6]-[1-6]", str(ticket)) and odd >= 1 and odd < float("inf"):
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
            return result
        except (sqlite3.Error, TypeError, ValueError) as exc:
            return {**result, "enabled": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}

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
                          WHEN p.combined_odds >= 1.0 AND p.combined_odds < 1.5 THEN '1.00〜1.49倍'
                          WHEN p.combined_odds >= 1.5 AND p.combined_odds < 1.8 THEN '1.50〜1.79倍'
                          WHEN p.combined_odds >= 1.8 AND p.combined_odds <= 2.0 THEN '1.80〜2.00倍'
                          WHEN p.combined_odds > 2.0 THEN '2.00倍超'
                          ELSE COALESCE(p.stake_tier, 'オッズ未保存')
                        END AS odds_tier,
                        COUNT(*), COALESCE(SUM(e.rideside_hit),0),
                        AVG(p.combined_odds)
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
            return cached

        # Coalesce simultaneous requests from the venue picker, race list and
        # AI screen into one upstream download for the same date.
        async with self._payload_lock:
            cached = None if force_refresh else cached_payload()
            if cached is not None:
                return cached

            url = f"{BASE_URL}/{date[:4]}/{date}.json"
            archive_url = f"https://boatraceopenapi.github.io/api-archive/v1/{date[:4]}/{date}.json"
            # Retry the primary feed, then use the provider's supported archive
            # for previous dates before reporting a failure.
            stale_same_date = self._payload if self._payload_date == date and isinstance(self._payload, dict) else None
            last_error = None
            payload = None
            async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True) as client:
                for attempt in range(2):
                    try:
                        response = await client.get(url)
                        response.raise_for_status()
                        candidate = await asyncio.to_thread(response.json)
                        if not isinstance(candidate, dict):
                            raise ValueError("公開データの形式が正しくありません。")
                        payload = candidate
                        break
                    except (httpx.HTTPError, ValueError) as exc:
                        last_error = exc
                        if attempt == 0:
                            await asyncio.sleep(0.6)
                if payload is None:
                    try:
                        response = await client.get(archive_url)
                        response.raise_for_status()
                        candidate = await asyncio.to_thread(response.json)
                        if not isinstance(candidate, dict):
                            raise ValueError("アーカイブデータの形式が正しくありません。")
                        payload = candidate
                        logger.warning("RACE_DATA_ARCHIVE_FALLBACK date=%s", date)
                    except (httpx.HTTPError, ValueError) as exc:
                        last_error = exc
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
        return parse_race_payload(payload, stadium_no, race_no)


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
            deadline_time = parse_deadline(last_race.get("closed_at"))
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
                "current_race": current_race,
                "current_deadline": current_deadline.strftime("%H:%M") if current_deadline else None,
                "upcoming_races": upcoming_races,
            }
        return {"date": today, "venues": venues, "source": "Boatrace Open API (出走表・締切時刻・結果)", "warning": "最終レースの締切時刻と結果データから判定。情報が不足する場合は確認中と表示します。"}


    async def get_result_popularity(self, race_date: str, venue: str, race_no: int):
        """Get trifecta payout and popularity directly from BOATERS; never call 艇愛DB API."""
        try:
            datetime.strptime(race_date, "%Y%m%d")
            stadium_no, number = int(venue), int(race_no)
        except (TypeError, ValueError):
            raise ProviderNotConfigured("日付・競艇場・レース番号が正しくありません。")
        if stadium_no not in range(1, 25) or number not in range(1, 13):
            raise ProviderNotConfigured("競艇場またはレース番号が範囲外です。")

        key = (race_date, stadium_no, number)
        cached = self._result_popularity_cache.get(key)
        if cached:
            return cached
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
                        self._result_popularity_cache[key] = payload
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
                    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Version/17.0 Mobile/15E148 Safari/604.1",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "ja,en-US;q=0.8,en;q=0.6",
                    "Referer": "https://boaters-boatrace.com/",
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
            logger.warning("BOATERS_RESULT_POPULARITY_UNAVAILABLE venue=%s race=%s error=%s",
                           stadium_no, number, type(exc).__name__)
            fallback = await self._get_official_result_api_payout_fallback(race_date, stadium_no, number)
            if fallback:
                return fallback
            return {
                "date": race_date, "stadium_number": stadium_no, "number": number,
                "payouts": {"trifecta": []}, "source": "BOATERS result page",
                "warning": f"BOATERS取得失敗（HTTP {http_status or '接続失敗'} / {type(exc).__name__}）。公式結果APIにも一致する払戻データがありません。",
                "source_url": final_url,
                "diagnostics": {"http_status": http_status, "html_length": html_length,
                                "final_url": final_url},
            }


    async def _load_results_payload(self, race_date: str):
        """Load the historical results feed (finish order and payouts), cached per date."""
        cached = self._results_payload_cache.get(race_date)
        if cached and monotonic() - cached["loaded_at"] < 1800:
            return cached["payload"]
        lock = self._results_payload_locks.setdefault(race_date, asyncio.Lock())
        async with lock:
            cached = self._results_payload_cache.get(race_date)
            if cached and monotonic() - cached["loaded_at"] < 1800:
                return cached["payload"]
            # Use the maintained successor API (v1), which refreshes throughout
            # the day and publishes result.racers/place_number and payouts[].amount.
            url = f"https://boatraceopenapi.github.io/api/v1/{race_date[:4]}/{race_date}.json"
            try:
                async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True) as client:
                    response = await client.get(url)
                    if response.status_code == 404:
                        payload = {"results": []}
                    else:
                        response.raise_for_status()
                        payload = response.json()
                # Results v3 uses the same programs/stadiums/races hierarchy
                # as the current API; it does not expose a top-level "results" list.
                if not isinstance(payload, dict) or not isinstance(
                    (payload.get("programs") or {}).get("stadiums"), dict
                ):
                    payload = {"programs": {"stadiums": {}}}
            except (httpx.HTTPError, ValueError):
                payload = {"results": []}
            self._results_payload_cache[race_date] = {"payload": payload, "loaded_at": monotonic()}
            return payload

    def save_venue_race_results(self, race_date: str, venue: str, races: list[dict]):
        """Persist published results after the race-list response has been sent."""
        for race in races or []:
            result_data = race.get("result_data") if isinstance(race, dict) else None
            race_no = race.get("race_no") if isinstance(race, dict) else None
            if result_data and race_no:
                try:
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

        # A prior page load may have cached this date before races finished.
        # Always bypass that cache for an explicit bulk import so newly published
        # results are visible immediately when the user taps the import button.
        results_cache = getattr(self, "_results_payload_cache", None)
        if isinstance(results_cache, dict):
            results_cache.pop(target, None)
        self._finished_results_import_status = {"running": True, "percent": 5, "stage": "結果データ取得", "message": "公開結果データを取得中…", "result": None, "error": None}
        payload = await self._load_results_payload(target)
        stadiums = ((payload.get("programs") or {}).get("stadiums") or {})
        self._finished_results_import_status.update({"percent": 20, "stage": "結果を解析", "message": "全競艇場の結果を確認中…"})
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
        venue_items = list(stadiums.items())
        total_venues = max(1, len(venue_items))

        for venue_index, (venue_code, stadium) in enumerate(venue_items, start=1):
            self._finished_results_import_status.update({
                "percent": min(75, 25 + int(50 * venue_index / total_venues)),
                "stage": "結果を解析・集計",
                "message": f"競艇場データを確認中… {venue_index}/{len(venue_items)}",
            })
            try:
                venue_no = int(venue_code)
            except (TypeError, ValueError):
                continue
            if venue_no not in range(1, 25) or not isinstance(stadium, dict):
                continue
            races = stadium.get("races") or {}
            for race_key, race_data in races.items():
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
                result_rows.append((
                    target, str(venue_no), race_no,
                    json.dumps(result_data, ensure_ascii=False, sort_keys=True, default=str),
                    "Boatrace Open API (非公式)", collected_at,
                ))
                saved += 1
                venue_counts[str(venue_no)] = venue_counts.get(str(venue_no), 0) + 1
                actual = self._extract_actual_order(result_data)
                if actual and len(actual) >= 3:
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

        self._finished_results_import_status.update({"percent": 85, "stage": "データベース保存", "message": "結果・予想検証をまとめて保存中…"})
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

                # Settle saved real-purchase records server-side as well as in the
                # browser. Only pending records with fully explicit 3連単 tickets
                # are eligible; manually settled records are never overwritten.
                auto_settled_records = 0
                for settlement in settlements:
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
                    row = db.execute(
                        """SELECT record_key, tickets_json FROM fund_records
                           WHERE race_date=? AND venue_code=? AND race_no=? AND settled=0""",
                        (target, str(venue_no), race_no),
                    ).fetchone()
                    if not row:
                        continue
                    try:
                        tickets = json.loads(row[1] or "[]")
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

        # BOATERS is used as a second result source for real-purchase settlement.
        # It also rechecks machine-settled rows so an incomplete upstream feed cannot
        # leave an incorrect automatic loss in the ledger. Manual settlements are excluded.
        boaters_fund = await self.refresh_boaters_fund_settlements(target)
        settlements.extend(boaters_fund.get("settlements") or [])
        auto_settled_records += int(boaters_fund.get("settled") or 0)

        result_summary = {
            "date": target,
            "source": "Boatrace Open API + BOATERS results",
            "saved_races": saved,
            "evaluated_predictions": evaluated,
            "skipped_or_unavailable": skipped,
            "venues_with_results": len(venue_counts),
            "venue_race_counts": venue_counts,
            "settlements": settlements,
            "auto_settled_records": auto_settled_records,
            "auto_settled_payout": sum(int(item.get("payout") or 0) for item in boaters_fund.get("settlements") or []),
            "boaters_settled_records": int(boaters_fund.get("settled") or 0),
            "settlement_diagnostics": boaters_fund.get("diagnostics") or {},
            "note": "公開結果をBOATERSでも照合し、3連単の着順・払戻が一致した場合のみ購入記録を精算します。手動確定済み記録や形式が不明な買い目は上書きしません。未公開・欠損結果は推測しません。",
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


    async def get_official_racer_profile(self, racer_number: int):
        """Fetch profile, season stats and course stats from BOAT RACE official pages."""
        number = int(racer_number)
        cached = self._official_racer_profile_cache.get(number)
        if cached and (datetime.now(ZoneInfo("Asia/Tokyo")) - cached["saved_at"]).total_seconds() < 86400:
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
            # BOATRACE's pipe separator may be omitted from visible text
            # depending on the upstream HTML/text extraction path. Parse each
            # lane/value pair independently and require whitespace or a pipe.
            row_pattern = re.compile(
                r"(?:^|\s)([1-6])\s*(?:[|｜]\s*)(" + suffix_pattern + r")"
                r"|(?:^|\s)([1-6])\s+(" + suffix_pattern + r")"
            )
            for match in row_pattern.finditer(section):
                lane = match.group(1) or match.group(3)
                value = match.group(2) or match.group(4)
                found[lane] = value
            return found

        next_course_titles = ["コース別3連対率", "コース別平均スタートタイミング", "コース別スタート順"]
        entry_rates = parse_course_section("コース別進入率", next_course_titles, r"[0-9]+(?:\.[0-9]+)?%")
        top3_rates = parse_course_section("コース別3連対率", ["コース別平均スタートタイミング", "コース別スタート順"], r"[0-9]+(?:\.[0-9]+)?%")
        average_st = parse_course_section("コース別平均スタートタイミング", ["コース別スタート順"], r"[0-9]+(?:\.[0-9]+)?")
        start_orders = parse_course_section("コース別スタート順", [], r"[0-9]+(?:\.[0-9]+)?")
        # Reject zero: it is not a valid average start-order value.
        start_orders = {lane: value for lane, value in start_orders.items() if float(value) > 0}
        course_rows = {}
        for lane in range(1, 7):
            key = str(lane)
            course_rows[key] = {
                "entry_rate": entry_rates.get(key),
                "top3_rate": top3_rates.get(key),
                "average_st": average_st.get(key),
                "start_order": start_orders.get(key),
            }
        profile["course"] = course_rows
        parsed_course_values = sum(
            1 for row in course_rows.values()
            for key in ("entry_rate", "top3_rate", "average_st", "start_order")
            if row.get(key) is not None
        )
        if parsed_course_values == 0:
            empty_history = (
                "集計期間内にデータがない場合" in course_text
                and bool(re.search(r"(?:^|\s)1\s*-\s*-", course_text))
            )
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

    async def _load_boaters_preview(self, venue: str, race_no: int, race_date: str | None = None, racer_names=None):
        """Fallback for live preview fields when the public JSON feed is incomplete."""
        try:
            if getattr(self, "_boaters_preview_blocked", False):
                return {}
            stadium_no = int(venue)
            slug = BOATERS_SLUGS.get(stadium_no)
            if not slug:
                return {}
            selected_date = race_date or datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
            if not re.fullmatch(r"\d{8}", selected_date):
                return {}
            date_label = f"{selected_date[:4]}-{selected_date[4:6]}-{selected_date[6:]}"
            url = f"https://boaters-boatrace.com/race/{slug}/{date_label}/{int(race_no)}R/last-minute"
            async with httpx.AsyncClient(timeout=min(self.timeout, 10.0), follow_redirects=True,
                                          headers={"User-Agent": "Mozilla/5.0 KRESTIVA-AI"}) as client:
                response = await client.get(url)
                if response.status_code == 404:
                    return {}
                if response.status_code == 403:
                    self._boaters_preview_blocked = True
                response.raise_for_status()
            parser = _BoatersTableParser()
            parser.feed(response.text)
            return parser.preview_fields(racer_names=racer_names)
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            logger.warning("BOATERS_PREVIEW_UNAVAILABLE venue=%s race=%s error=%s",
                           venue, race_no, type(exc).__name__)
            return {}

    async def get_race_bundle(
        self, venue: str, race_no: int, race_date: str | None = None,
        force_refresh: bool = False,
    ):
        race, trifecta_odds = await self._load(
            venue, race_no, race_date=race_date, force_refresh=force_refresh
        )
        # Prefer the already-loaded structured feed. Only request BOATERS HTML
        # when the feed is missing a whole category; a 403 opens a per-process
        # circuit breaker so the same blocked host is not hammered every scan.
        raw_feed_preview = {}
        try:
            raw_feed_preview = (
                self._payload["programs"]["stadiums"][str(int(venue))]
                ["races"][str(int(race_no))].get("preview") or {}
            )
        except (KeyError, TypeError, ValueError):
            pass
        feed_stats_complete = all(any(value is not None for value in (
            boat.national_top2_rate, boat.national_top3_rate,
            boat.local_top2_rate, boat.local_top3_rate,
            boat.motor_top2_rate, boat.motor_top3_rate,
            boat.boat_top2_rate, boat.boat_top3_rate,
        )) for boat in race.boats)
        preview_request = (
            self._load_boaters_preview(venue, race_no, race_date, [boat.racer for boat in race.boats])
            if not raw_feed_preview and not getattr(self, "_boaters_preview_blocked", False)
            else asyncio.sleep(0, result={})
        )
        entry_stats_request = (
            self._load_boaters_entry_stats(venue, race_no, race_date, [boat.racer for boat in race.boats])
            if not feed_stats_complete and not getattr(self, "_boaters_entry_stats_blocked", False)
            else asyncio.sleep(0, result={})
        )
        boaters_racers, boaters_entry_stats = await asyncio.gather(
            preview_request, entry_stats_request, return_exceptions=True
        )
        if isinstance(boaters_racers, Exception):
            logger.warning("BOATERS_PREVIEW_FAILED venue=%s race=%s error=%s",
                           venue, race_no, type(boaters_racers).__name__)
            boaters_racers = {}
        if isinstance(boaters_entry_stats, Exception):
            logger.warning("BOATERS_ENTRY_STATS_FAILED venue=%s race=%s error=%s",
                           venue, race_no, type(boaters_entry_stats).__name__)
            boaters_entry_stats = {}
        entry_stats_source = "BOATERS 出走表"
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
            if boat.course_number is None:
                boat.course_number = fallback.get("course_number")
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
                "source": "BOATERS last-minute + Boatrace Open API (unofficial)" if fallback_preview_available else "Boatrace Open API (unofficial)",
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
            preview["source"] = "Boatrace Open API + BOATERS (直前情報)"
            preview["note"] = "展示タイム・展示STはBOATERSから取得した値を含みます。取得できない項目は未取得のまま表示します。"
        return {
            "race": race.model_dump(),
            "boaters_entry_stats": {"available_boats": len(boaters_entry_stats), "data": boaters_entry_stats, "source": entry_stats_source, "available": len(boaters_entry_stats) > 0, "diagnostics": entry_stats_diagnostics},
            "closed_at": closed_at,
            "preview": preview,
            "trifecta_odds": trifecta_odds,
            "odds_available": bool(trifecta_odds),
            "source": "Boatrace Open API (unofficial)",
            "warning": "約10分間隔の更新で遅延・欠損の可能性があります。締切前に公式情報と照合してください。",
        }