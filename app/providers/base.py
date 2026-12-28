from abc import ABC, abstractmethod
from ..models import Race

class RaceDataProvider(ABC):
    @abstractmethod
    async def get_race(self, venue: str, race_no: int) -> Race:
        """Return verified, current race data from an authorized provider."""
        raise NotImplementedError

class ProviderNotConfigured(RuntimeError):
    pass
