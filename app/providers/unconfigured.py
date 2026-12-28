from .base import RaceDataProvider, ProviderNotConfigured

class UnconfiguredProvider(RaceDataProvider):
    async def get_race(self, venue: str, race_no: int):
        raise ProviderNotConfigured(
            "Live data provider is not configured. No live exhibition/ST/odds data was retrieved."
        )
