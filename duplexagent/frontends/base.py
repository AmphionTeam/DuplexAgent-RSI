"""Frontend port: the harness side of an interaction-model adapter."""

from __future__ import annotations

from typing import AsyncIterator, Protocol

from duplexagent.core.capabilities import FrontendCapabilities
from duplexagent.core.events import FrontendCommand, FrontendEvent


class FrontendPort(Protocol):
    capabilities: FrontendCapabilities

    async def connect(self) -> None: ...

    async def close(self) -> None: ...

    async def send(self, cmd: FrontendCommand) -> None:
        """Deliver a harness command on the frontend's wire."""

    def events(self) -> AsyncIterator[FrontendEvent]:
        """Async iterator of normalised frontend events (live adapters)."""
