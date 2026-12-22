"""
What the player provider uses of the TeddyCloud CFW music provider.

The two are separate providers: this one imports nothing of the other and reaches it through
the server's list of providers, by its domain.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant_models.media_items import Audiobook


class TeddyCloudConnection(Protocol):
    """A TeddyCloud CFW music provider instance, with its server and login."""

    instance_id: str

    async def api_request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json: Any = None,
        data: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        """Send a request to the TeddyCloud API; return the status and the text of the answer."""
        ...

    def api_event_lines(self, path: str) -> AsyncGenerator[str]:
        """Yield the lines of a TeddyCloud event stream as they arrive."""
        ...

    async def get_tonie_ruid(self, item_id: str) -> str:
        """Return the RUID of a tonie of the provider."""
        ...

    async def get_audiobook(self, prov_audiobook_id: str) -> Audiobook:
        """Return the audiobook of a tonie of the provider."""
        ...


def ruid_to_uid(ruid: str) -> str:
    """
    Return the UID of a tag (E0:04:03:50:...) from its RUID.

    :param ruid: The RUID: 16 hex digits.
    """
    ruid = ruid.upper()
    return ":".join(ruid[pos : pos + 2] for pos in range(len(ruid) - 2, -1, -2))
