"""Tests of the HTTP Stream Player, loaded by a real server."""

import asyncio
import contextlib
import time
from pathlib import Path

import aiohttp
from aiohttp import web
from music_assistant_models.enums import FlowStepType, PlaybackState

from music_assistant.mass import MusicAssistant
from music_assistant.models.player_provider import PlayerProvider

DOMAIN = "http_stream_player"
PROTOCOL_ID = "httpstream_test-radio"


async def _setup(mass: MusicAssistant, *names: str) -> PlayerProvider:
    """Add the provider through its setup flow, with a player per name."""
    step = await mass.config.setup_provider(DOMAIN)
    assert step.type == FlowStepType.FORM
    step = await mass.config.submit_setup_flow(step.flow_id, {"players": list(names)})
    assert step.type == FlowStepType.FINISH
    assert step.result is not None
    provider = mass.get_provider(step.result["instance_id"])
    assert isinstance(provider, PlayerProvider)
    return provider


async def _wait_for(condition: object, timeout: float = 10) -> None:
    """Wait until a callable returns a truthy value."""
    assert callable(condition)
    async with asyncio.timeout(timeout):
        while not condition():  # noqa: ASYNC110 - polls the state of the server
            await asyncio.sleep(0.05)


async def test_player_streams_silence(mass: MusicAssistant) -> None:
    """A configured player is attached and its URL streams MP3 while nothing plays."""
    provider = await _setup(mass, "Test Radio")
    await _wait_for(lambda: (p := provider.get_protocol(PROTOCOL_ID)) and p.player)
    protocol = provider.get_protocol(PROTOCOL_ID)
    assert protocol is not None
    assert protocol.player is not None
    assert protocol.player.name == "Test Radio"

    url = f"{mass.streams.base_url}/stream/test-radio.mp3"
    async with aiohttp.ClientSession() as session:
        async with session.head(url) as response:
            assert response.status == 200
            assert response.headers["Content-Type"] == "audio/mpeg"
            assert response.headers["icy-name"] == "Test Radio"
        async with session.get(url, headers={"Icy-MetaData": "1"}) as response:
            assert response.status == 200
            assert response.headers["icy-metaint"] == "16384"
            data = await response.content.readexactly(4096)
    # an MP3 frame header starts with 11 set bits
    assert any(data[i] == 0xFF and data[i + 1] & 0xE0 == 0xE0 for i in range(len(data) - 1))

    async with (
        aiohttp.ClientSession() as session,
        session.get(f"{mass.streams.base_url}/stream/unknown.mp3") as response,
    ):
        assert response.status == 404


async def test_player_removed_with_its_name(mass: MusicAssistant) -> None:
    """A player whose name leaves the provider settings is removed for good."""
    provider = await _setup(mass, "Test Radio", "Other")
    await _wait_for(lambda: (p := provider.get_protocol(PROTOCOL_ID)) and p.player)
    protocol = provider.get_protocol(PROTOCOL_ID)
    assert protocol is not None
    assert protocol.player is not None
    player_id = protocol.player.player_id

    await mass.config.save_provider_config(
        DOMAIN, {"players": ["Other"]}, instance_id=provider.instance_id
    )
    await _wait_for(lambda: mass.players.get_player(player_id) is None)
    assert provider.get_protocol("httpstream_other") is not None


async def test_queue_is_broadcast(mass: MusicAssistant, tmp_path: Path) -> None:
    """A track played on the queue reaches a listener in real time, with its title."""
    tone = tmp_path / "tone.mp3"
    ffmpeg = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=4",
        "-metadata",
        "title=Test Tone",
        str(tone),
    )
    assert await ffmpeg.wait() == 0

    async def serve_tone(_: web.Request) -> web.FileResponse:
        return web.FileResponse(tone)

    app = web.Application()
    app.router.add_get("/tone.mp3", serve_tone)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]

    provider = await _setup(mass, "Test Radio")
    await _wait_for(lambda: (p := provider.get_protocol(PROTOCOL_ID)) and p.player)
    protocol = provider.get_protocol(PROTOCOL_ID)
    assert protocol is not None
    assert protocol.player is not None
    player = protocol.player

    received = bytearray()

    async def listen() -> None:
        url = f"{mass.streams.base_url}/stream/test-radio.mp3"
        async with (
            aiohttp.ClientSession() as session,
            session.get(url, headers={"Icy-MetaData": "1"}) as response,
        ):
            async for chunk in response.content.iter_any():
                received.extend(chunk)

    listener = asyncio.create_task(listen())
    try:
        await asyncio.sleep(1)
        await mass.player_queues.play_media(player.player_id, f"http://127.0.0.1:{port}/tone.mp3")
        await _wait_for(lambda: player.playback_state == PlaybackState.PLAYING)
        started = time.monotonic()
        await _wait_for(lambda: player.playback_state == PlaybackState.IDLE, timeout=30)
        played = time.monotonic() - started
        size_at_end = len(received)
        await asyncio.sleep(3)
    finally:
        listener.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await listener
        await runner.cleanup()

    # the track takes its own length on air, not the time to decode it
    assert played > 3
    # silence goes on after the track, in real time: 128 kbit/s
    assert 30_000 < len(received) - size_at_end < 70_000
    assert b"StreamTitle='Test Tone';" in received
