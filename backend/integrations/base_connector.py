"""Future-extensible base connector contract (social media v1, web/brokers v2+)."""

from abc import ABC, abstractmethod
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class CapabilitySupport(StrEnum):
    SUPPORTED_API = "SUPPORTED_API"
    RESTRICTED = "RESTRICTED"
    GUIDED_USER_ACTION = "GUIDED_USER_ACTION"
    UNSUPPORTED = "UNSUPPORTED"
    SIMULATED = "SIMULATED"


class ConnectorCapabilities(BaseModel):
    slug: str
    display_name: str
    category: str = "social_media"
    priority_order: int
    access_mode: str = "browser_session"
    required_scopes: list[str] = Field(default_factory=list)
    deletion_scopes: list[str] = Field(default_factory=list)
    operations: dict[str, CapabilitySupport] = Field(default_factory=dict)
    notes: str = ""


class BaseFootprintConnector(ABC):
    """Abstract connector supporting social platforms now and web/brokers in future releases."""

    slug: str
    category: str = "social_media"
    priority_order: int = 999

    @abstractmethod
    def get_capabilities(self) -> ConnectorCapabilities:
        """Declare supported vs guided vs unsupported operations deterministically."""
        raise NotImplementedError

    @abstractmethod
    async def check_public_accessibility(self, source_url: str) -> dict[str, Any]:
        """Probe whether a discovered URL remains publicly accessible."""
        raise NotImplementedError
