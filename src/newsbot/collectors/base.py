"""Base collector interface and shared exceptions."""

from __future__ import annotations

from abc import ABC, abstractmethod

from newsbot.db.models import RawItem


class AuthExpiredError(RuntimeError):
    """Raised when a browser-backed collector detects a logged-out or challenged session."""


class BaseCollector(ABC):
    """Every ingestion source implements this minimal interface."""

    name: str = "base"

    @abstractmethod
    async def collect(self) -> list[RawItem]:
        """Fetch recent items from this source and return normalized RawItem objects."""
        raise NotImplementedError
