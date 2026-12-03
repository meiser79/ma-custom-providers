"""Tests of the VIDAA Sendspin plugin, loaded by a real server."""

import aiohttp
from music_assistant_models.enums import FlowStepType

from music_assistant.mass import MusicAssistant

DOMAIN = "vidaa_sendspin"


async def test_serves_the_web_player(mass: MusicAssistant) -> None:
    """The plugin serves the web player and tells it the Sendspin server to connect to."""
    step = await mass.config.setup_provider(DOMAIN)
    assert step.type == FlowStepType.FINISH
    base = f"{mass.streams.base_url}/vidaa"
    async with aiohttp.ClientSession() as session:
        async with session.get(base, allow_redirects=False) as response:
            assert response.status == 302
            assert response.headers["Location"] == "/vidaa/"
        async with session.get(f"{base}/") as response:
            assert response.status == 200
            assert response.headers["Content-Type"].startswith("text/html")
            assert "sendspin.js?v=" in await response.text()
        async with session.get(f"{base}/fonts/inter-latin-400-normal.woff2") as response:
            assert response.status == 200
            assert response.headers["Content-Type"] == "font/woff2"
        async with session.get(f"{base}/THIRD_PARTY_LICENSES.txt") as response:
            assert response.status == 200
            assert response.headers["Content-Type"].startswith("text/plain")
            assert "@sendspin/sendspin-js" in await response.text()
        # no artwork proxy: the page loads /imageproxy/ from the stream server itself
        async with session.get(f"{base}/api/art?url=http://example.com/a.png") as response:
            assert response.status == 404
        async with session.get(f"{mass.streams.base_url}/imageproxy/not-an-id") as response:
            # only Music Assistant's imageproxy handler answers this; an unknown route is a 404
            assert response.status == 400
            assert "Invalid image id" in await response.text()
        async with session.get(f"{base}/api/server") as response:
            assert response.status == 200
            server = (await response.json())["server"]
    assert server is not None
    assert server["path"] == "/sendspin"
    assert server["url"] == f"ws://{server['host']}:{server['port']}/sendspin"
