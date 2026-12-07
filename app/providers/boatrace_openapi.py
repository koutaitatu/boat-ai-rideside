from datetime import datetime
from time import monotonic
from zoneinfo import ZoneInfo

import httpx

from ..models import Boat, Race
from .base import RaceDataProvider, ProviderNotConfigured


BASE_URL = "https://boatraceopenapi.github.io/api/v1"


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
            racer_win_rate=racer.get("national_win_rate") or 0,
            local_win_rate=racer.get("local_win_rate") or 0,
            motor_win_rate=racer.get("motor_top_2_percent") or 0,
            boat_win_rate=racer.get("boat_top_2_percent") or 0,
            # local_win_rate is not lane-specific course performance.
            # Keep course_win_rate neutral until a matching metric is available.
            course_win_rate=0,
            exhibition_time=preview.get("exhibition_time"),
            start_timing=preview.get("start_timing"),
        ))

    race = Race(venue=str(stadium_no), race_no=race_no, boats=boats)

    # This public feed documents race entries, preview and results/payouts,
    # but not live trifecta odds. Never mistake result payouts for current odds.
    trifecta = {}
    return race, trifecta


class BoatRaceOpenAPIProvider(RaceDataProvider):
    """Unofficial public feed with a short in-process cache."""

    def __init__(self, timeout: float = 12.0, cache_seconds: int = 180):
        self.timeout = timeout
        self.cache_seconds = cache_seconds
        self._payload = None
        self._payload_date = None
        self._loaded_at = 0.0

    async def _load_payload(self, date: str):
        now = monotonic()
        if (
            self._payload is not None
            and self._payload_date == date
            and now - self._loaded_at < self.cache_seconds
        ):
            return self._payload

        url = f"{BASE_URL}/{date[:4]}/{date}.json"
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.get(url)
                response.raise_for_status()
                payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ProviderNotConfigured(f"公開データを取得できませんでした: {exc}") from exc

        if not isinstance(payload, dict):
            raise ProviderNotConfigured("公開データの形式が正しくありません。")
        self._payload = payload
        self._payload_date = date
        self._loaded_at = now
        return payload

    async def _load(self, venue: str, race_no: int):
        try:
            stadium_no = int(venue)
        except (TypeError, ValueError):
            raise ProviderNotConfigured("競艇場は場コード1〜24で指定してください。")
        if stadium_no not in range(1, 25) or race_no not in range(1, 13):
            raise ProviderNotConfigured("場コードは1〜24、レース番号は1〜12で指定してください。")

        today = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
        payload = await self._load_payload(today)
        return parse_race_payload(payload, stadium_no, race_no)


    async def get_today_venues(self):
        """Return conservative venue availability from today's public race program."""
        today = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
        payload = await self._load_payload(today)
        stadiums = (payload.get("programs") or {}).get("stadiums") or {}
        venues = {}
        for venue_no, stadium in stadiums.items():
            races = (stadium or {}).get("races") or {}
            if not races:
                continue
            result_count = sum(1 for race in races.values() if isinstance(race, dict) and race.get("result"))
            first_race = next((r for r in races.values() if isinstance(r, dict)), {})
            day_label = first_race.get("day_number_source") or first_race.get("day_number")
            title = first_race.get("title") or ""
            venues[str(venue_no)] = {
                "status": "終了" if result_count >= len(races) else "開催あり",
                "race_count": len(races),
                "result_count": result_count,
                "day": str(day_label) if day_label else "",
                "title": title,
            }
        return {"date": today, "venues": venues, "source": "Boatrace Open API (非公式)", "warning": "開催状況は公開データの反映に遅れや欠損がある場合があります。"}

    async def get_race(self, venue: str, race_no: int) -> Race:
        race, _ = await self._load(venue, race_no)
        return race

    async def get_race_bundle(self, venue: str, race_no: int):
        race, trifecta_odds = await self._load(venue, race_no)
        return {
            "race": race.model_dump(),
            "trifecta_odds": trifecta_odds,
            "odds_available": bool(trifecta_odds),
            "source": "Boatrace Open API (unofficial)",
            "warning": "約10分間隔の更新で遅延・欠損の可能性があります。締切前に公式情報と照合してください。",
        }
