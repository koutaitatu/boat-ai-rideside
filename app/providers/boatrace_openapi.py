from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from ..models import Boat, Race
from .base import RaceDataProvider, ProviderNotConfigured


BASE_URL = "https://boatraceopenapi.github.io/api/v1"


class BoatRaceOpenAPIProvider(RaceDataProvider):
    """Unofficial public feed. Data may lag and is not an official source."""

    def __init__(self, timeout: float = 12.0):
        self.timeout = timeout

    async def _load(self, venue: str, race_no: int):
        try:
            stadium_no = int(venue)
        except (TypeError, ValueError):
            raise ProviderNotConfigured("競艇場は場コード1〜24で指定してください。")

        if stadium_no not in range(1, 25) or race_no not in range(1, 13):
            raise ProviderNotConfigured("場コードは1〜24、レース番号は1〜12で指定してください。")

        today = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
        url = f"{BASE_URL}/{today[:4]}/{today}.json"
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.get(url)
                response.raise_for_status()
                payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ProviderNotConfigured(f"公開データを取得できませんでした: {exc}") from exc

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
            if not racer:
                raise ProviderNotConfigured("6艇分の出走表が揃っていません。")
            preview = preview_racers.get(str(boat_no)) or {}
            boats.append(Boat(
                boat=boat_no,
                racer=racer.get("name") or "",
                racer_win_rate=racer.get("national_win_rate") or 0,
                motor_win_rate=racer.get("motor_top_2_percent") or 0,
                # The feed provides venue-local rate, not lane-specific course rate.
                # Keep the course feature neutral rather than mislabel the statistic.
                course_win_rate=0,
                exhibition_time=preview.get("exhibition_time"),
                start_timing=preview.get("start_timing"),
            ))

        race = Race(venue=str(stadium_no), race_no=race_no, boats=boats)
        trifecta = {}
        odds = race_data.get("odds") or {}
        nested = odds.get("trifecta") or {}
        for first, seconds in nested.items():
            if not isinstance(seconds, dict):
                continue
            for second, thirds in seconds.items():
                if not isinstance(thirds, dict):
                    continue
                for third, value in thirds.items():
                    try:
                        odd = float(value)
                    except (TypeError, ValueError):
                        continue
                    if odd > 1 and first != second and first != third and second != third:
                        trifecta[f"{first}-{second}-{third}"] = odd

        return race, trifecta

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
            "warning": "更新遅延・欠損の可能性があります。公式情報と照合してください。",
        }
