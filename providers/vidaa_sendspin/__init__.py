"""
VIDAA Sendspin plugin for Music Assistant.

Serves the VIDAA Sendspin web player (built into ./www) on the Music Assistant stream
server, so a VIDAA TV browser can open it without a separate container. The URL to
open is shown in the plugin settings. Besides the static files it answers the two
endpoints the web player calls next to its own page:

- api/server: the Sendspin server to connect to (this Music Assistant instance)
- api/art: artwork re-served from this origin, so the page may read its pixels
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from aiohttp import ClientError, ClientTimeout, web
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType

from music_assistant.models.plugin import PluginProvider
from music_assistant.providers.sendspin.provider import SendspinProvider

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

URL_PREFIX: Final = "/vidaa"
ROUTE: Final = f"{URL_PREFIX}/*"
# Config key of the read-only label showing the URL to open on the TV.
CONF_PLAYER_URL_LABEL: Final = "player_url"
WWW_DIR: Final = (Path(__file__).parent / "www").resolve()

ART_TIMEOUT: Final = ClientTimeout(total=8)
ART_MAX_BYTES: Final = 8 * 1024 * 1024

# aiohttp guesses types from the system mime database, which lacks the web fonts
CONTENT_TYPES: Final = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".txt": "text/plain; charset=utf-8",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
}


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize the provider instance."""
    return VidaaSendspinProvider(mass, manifest, config, set())


class VidaaSendspinProvider(PluginProvider):
    """Serve the VIDAA Sendspin web player from Music Assistant."""

    @property
    def player_url(self) -> str:
        """Return the URL to open in the TV browser."""
        # The plain-HTTP stream server, which TV browsers reach without TLS.
        return f"{self.mass.streams.base_url}{URL_PREFIX}/"

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Show the URL to open on the TV."""
        return (
            ConfigEntry(
                key=CONF_PLAYER_URL_LABEL,
                type=ConfigEntryType.LABEL,
                translation_params=[self.player_url],
            ),
        )

    async def loaded_in_mass(self) -> None:
        """Register the web player route on the stream server."""
        self.mass.streams.register_dynamic_route(ROUTE, self._handle_request, "*")
        self.logger.info("VIDAA Sendspin player available at %s", self.player_url)

    async def unload(self, is_removed: bool = False) -> None:  # noqa: FBT001, FBT002 - signature set by Music Assistant
        """Unregister the web player route."""
        self.mass.streams.unregister_dynamic_route(ROUTE, "*")
        await super().unload(is_removed)

    async def _handle_request(self, request: web.Request) -> web.StreamResponse:
        """Dispatch a request below the URL prefix."""
        if request.method not in ("GET", "HEAD"):
            return web.Response(status=405)
        path = request.path
        if path == URL_PREFIX:
            # The page loads its files and endpoints relative to the trailing slash.
            raise web.HTTPFound(f"{URL_PREFIX}/")
        if not path.startswith(f"{URL_PREFIX}/"):
            # The prefix route also catches e.g. /vidaafoo.
            return web.Response(status=404)
        rel_path = path[len(URL_PREFIX) + 1 :]
        if rel_path == "api/server":
            return self._handle_server(request)
        if rel_path == "api/art":
            return await self._handle_art(request)
        return self._serve_static(rel_path)

    def _handle_server(self, request: web.Request) -> web.Response:
        """Return the Sendspin server of this Music Assistant instance."""
        server = self._sendspin_server(request)
        return web.json_response(
            {"server": server, "servers": [server] if server else []},
            headers={"Cache-Control": "no-store"},
        )

    def _sendspin_server(self, request: web.Request) -> dict[str, Any] | None:
        """
        Describe the running Sendspin server, as its mDNS record announces it.

        Name, port and path come from the loaded Sendspin provider: the port it
        actually bound and the name and path its server advertises. None while the
        Sendspin provider is not loaded.
        """
        sendspin = self.mass.get_provider("sendspin")
        if not isinstance(sendspin, SendspinProvider):
            self.logger.warning("Sendspin provider not loaded, no server to offer the TV")
            return None
        server_api = sendspin.server_api
        # the port it bound, which moves off the default when that is taken
        port = sendspin.server_port
        path = server_api.API_PATH
        # The TV reached this page on this host, so it can reach the Sendspin server here too.
        host = request.url.host or str(self.mass.streams.publish_ip)
        url_host = f"[{host}]" if ":" in host else host
        return {
            "name": server_api.name or self.mass.webserver.server_name,
            "host": host,
            "port": port,
            "path": path,
            "url": f"ws://{url_host}:{port}{path}",
        }

    async def _handle_art(self, request: web.Request) -> web.Response:
        """Re-serve artwork from this origin; only http(s) URLs returning an image."""
        target = request.query.get("url", "")
        if not target.startswith(("http://", "https://")):
            return web.Response(status=400)
        try:
            async with self.mass.http_session.get(target, timeout=ART_TIMEOUT) as resp:
                content_type = resp.headers.get("Content-Type", "")
                if (
                    resp.status != 200
                    or not content_type.startswith("image/")
                    or (resp.content_length or 0) > ART_MAX_BYTES
                ):
                    return web.Response(status=502)
                body = await resp.content.read(ART_MAX_BYTES + 1)
        except (ClientError, TimeoutError, ValueError) as err:
            self.logger.debug("Artwork fetch failed for %s: %s", target, err)
            return web.Response(status=502)
        if len(body) > ART_MAX_BYTES:
            return web.Response(status=502)
        return web.Response(
            body=body,
            content_type=content_type.split(";", 1)[0].strip(),
            headers={"Cache-Control": "max-age=3600"},
        )

    def _serve_static(self, rel_path: str) -> web.StreamResponse:
        """Serve a file of the built web player."""
        file = (WWW_DIR / (rel_path or "index.html")).resolve()
        if not file.is_relative_to(WWW_DIR) or not file.is_file():
            return web.Response(status=404)
        content_type = CONTENT_TYPES.get(file.suffix, "application/octet-stream")
        cache = "no-cache" if file.suffix == ".html" else "max-age=300"
        return web.FileResponse(
            file, headers={"Content-Type": content_type, "Cache-Control": cache}
        )
