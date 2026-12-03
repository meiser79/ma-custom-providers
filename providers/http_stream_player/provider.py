"""Persistent HTTP Stream Player provider implementation."""

from __future__ import annotations

import asyncio
from contextlib import aclosing, suppress
from typing import TYPE_CHECKING

from aiohttp import web
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType, ContentType, PlaybackState
from music_assistant_models.errors import AudioError
from music_assistant_models.media_items import AudioFormat

from music_assistant.constants import (
    CONF_ENABLE_ICY_METADATA,
    DEFAULT_STREAM_HEADERS,
    DLNA_CONTENT_FEATURES_REALTIME,
    ICY_HEADERS,
)
from music_assistant.helpers.ffmpeg import get_ffmpeg_stream
from music_assistant.models.player_provider import PlayerProvider

from .constants import (
    CONF_ENTRY_ENABLE_ICY_METADATA_BASIC,
    CONF_PLAYERS,
    ICY_INTERVAL_BASIC,
    ICY_INTERVAL_FULL,
    PLAYER_ID_PREFIX,
    URL_PATH_PREFIX,
)
from .helpers import format_icy_metadata_frame, slugify_name
from .player import HTTPStreamPlayer

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.player import PlayerMedia

_SUBSCRIBER_QUEUE_SIZE = 128
# Fixed PCM format in which Music Assistant hands over each source to the persistent encoder.
_PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16, channels=2
)
_OUTPUT_FORMAT = AudioFormat(
    content_type=ContentType.MP3, sample_rate=44100, bit_depth=16, channels=2, bit_rate=128
)
# 100 ms of silence in _PCM_FORMAT.
_SILENCE_CHUNK = bytes(44100 * 2 * 2 // 10)
_ICY_NO_CHANGE_FRAME = b"\x00"
# One of the sizes the imageproxy accepts: 0, 80, 160, 256, 512, 1024.
_ICY_IMAGE_SIZE = 512


class _BroadcastHub:
    """Fan one MA source stream out to all listeners without closing on stop/EOF."""

    def __init__(
        self,
        provider: HTTPStreamPlayerProvider,
        player: HTTPStreamPlayer,
    ) -> None:
        self.provider = provider
        self.player = player
        self.subscribers: set[asyncio.Queue[bytes | None]] = set()
        self.task: asyncio.Task[None] | None = None
        # Revision of the last source whose decoder was started.
        self.started_revision: int | None = None
        self._closed = False

    def subscribe(self) -> asyncio.Queue[bytes | None]:
        """Add a listener and start the shared producer on first use."""
        queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=_SUBSCRIBER_QUEUE_SIZE)
        self.subscribers.add(queue)
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(
                self._run(), name=f"http-stream-{self.player.protocol_id}"
            )
            if (
                self.player.source_media
                and self.started_revision == self.player.stream_revision
                and self.player.playback_state == PlaybackState.PLAYING
                and (queue_id := self.player.queue_id)
            ):
                # The last listener left while the queue kept playing, and the
                # source cannot be fetched again; resume the queue where it is now.
                self.provider.mass.create_task(self.provider.mass.player_queues.resume(queue_id))
        return queue

    def unsubscribe(self, queue: asyncio.Queue[bytes | None]) -> None:
        """Remove a listener; the producer exits once the last listener is gone."""
        self.subscribers.discard(queue)

    async def close(self) -> None:
        """Stop the shared producer."""
        self._closed = True
        if self.task and not self.task.done():
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
        self.task = None
        self._end_subscribers()

    @property
    def closed(self) -> bool:
        """Return whether listeners are kept out, while the player is disabled or removed."""
        return self._closed

    def reopen(self) -> None:
        """Let listeners tune in again after close."""
        self._closed = False

    def _broadcast(self, chunk: bytes) -> None:
        """Fan out a chunk without allowing slow clients to stall the producer."""
        for queue in tuple(self.subscribers):
            if queue.full():
                with suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            with suppress(asyncio.QueueFull):
                queue.put_nowait(chunk)

    async def _run(self) -> None:
        """Keep one MP3 encoder alive for as long as listeners are connected."""
        encoder = get_ffmpeg_stream(
            audio_input=self._pcm_source(),
            input_format=_PCM_FORMAT,
            output_format=_OUTPUT_FORMAT,
            # The sources come unpaced from Music Assistant: the encoder reads in real time,
            # with a short head start for listeners that tune in.
            extra_input_args=["-readrate", "1", "-readrate_initial_burst", "2"],
            # get_ffmpeg_stream encodes MP3 at its own default bitrate; the last -b:a wins.
            extra_output_args=[
                "-b:a",
                f"{_OUTPUT_FORMAT.bit_rate}k",
                "-reservoir",
                "0",
                "-flush_packets",
                "1",
            ],
        )
        try:
            async with aclosing(encoder):
                async for chunk in encoder:
                    self._broadcast(chunk)
        except AudioError as err:
            self.provider.logger.warning(
                "HTTP stream encoder of %s stopped: %s", self.player.protocol_id, err
            )
        except Exception:
            self.provider.logger.exception(
                "HTTP stream encoder of %s failed", self.player.protocol_id
            )
        finally:
            self.task = None
            if not self._closed:
                # Listeners still connected get no more audio from this run: end their
                # responses, so they reconnect and start a new one.
                self._end_subscribers()

    def _end_subscribers(self) -> None:
        """End the response of every listener."""
        for queue in tuple(self.subscribers):
            while not queue.empty():
                queue.get_nowait()
            queue.put_nowait(None)
        self.subscribers.clear()

    async def _pcm_source(self) -> AsyncGenerator[bytes]:
        """Yield the PCM of the current MA source, and real-time silence when there is none."""
        source_revision: int | None = None
        source_finished = False
        if self.started_revision == self.player.stream_revision:
            # A previous run already consumed this source; never replay it.
            source_revision = self.started_revision
            source_finished = True

        while self.subscribers and not self._closed:
            revision = self.player.stream_revision
            # A new play_media/stop invalidates any previous source.
            if source_revision != revision:
                source_revision = revision
                source_finished = False

            media = self.player.source_media
            if media and not source_finished:
                async for pcm in self._source_pcm(media, revision):
                    yield pcm
                # Ended or replaced; a replacement is picked up by the revision check.
                # Never restart an exhausted URL; after its end only silence follows.
                source_finished = True
                continue

            # No source, or it reached its end: silence, paced by the encoder's real-time read.
            yield _SILENCE_CHUNK

    async def _source_pcm(self, media: PlayerMedia, revision: int) -> AsyncGenerator[bytes]:
        """Yield one MA source as PCM until it ends or is replaced."""
        self.started_revision = revision
        # Straight from Music Assistant, without a detour over its HTTP stream; a queue
        # plays on as one continuous flow.
        source = self.provider.mass.streams.get_stream(
            media, _PCM_FORMAT, self.player.protocol_id, force_flow_mode=True
        )
        first_chunk = True
        try:
            async with aclosing(source):
                async for pcm in source:
                    if (
                        revision != self.player.stream_revision
                        or not self.subscribers
                        or self._closed
                    ):
                        return
                    if first_chunk:
                        # The queue measures its position against this source's audio.
                        self.player.restart_elapsed_time()
                        first_chunk = False
                    yield pcm
        except AudioError as err:
            self.provider.logger.warning(
                "HTTP stream source of %s failed: %s", self.player.protocol_id, err
            )
        # The source played to its end (or failed) without being replaced.
        self.player.source_ended(revision)


class HTTPStreamPlayerProvider(PlayerProvider):
    """Create virtual players and expose each one as a persistent HTTP MP3 stream."""

    _hubs: dict[str, _BroadcastHub]

    async def handle_async_init(self) -> None:
        """Set up the broadcast of each player, by protocol id."""
        self._hubs = {}

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return the config entries of the provider, holding its list of players."""
        return (
            ConfigEntry(
                key=CONF_PLAYERS,
                type=ConfigEntryType.STRING,
                default_value=[],
                required=False,
                multi_value=True,
            ),
        )

    async def loaded_in_mass(self) -> None:
        """Register the stable HTTP route and the configured players."""
        # On the plain-HTTP stream server, which simple web radios can reach without TLS.
        self.mass.streams.register_dynamic_route(
            f"{URL_PATH_PREFIX}*", self._handle_stream_request, "*"
        )
        await self._sync_players()
        # Players whose name left the settings while the provider was not loaded.
        configured = set(self._hubs)
        for protocol_id in self.mass.config.get_protocol_ids_of_provider(self.instance_id):
            if protocol_id not in configured:
                await self.mass.players.remove_protocol(protocol_id)

    async def update_config(self, config: ProviderConfig, changed_keys: set[str]) -> None:
        """Add and remove players in place when only the list of players changed."""
        if changed_keys - {f"values/{CONF_PLAYERS}"}:
            await super().update_config(config, changed_keys)
            return
        # Skip the reload, so listeners of the other players stay connected.
        self.config = config
        await self._sync_players()

    async def unload(self, is_removed: bool = False) -> None:  # noqa: FBT001, FBT002 - signature set by Music Assistant
        """Unregister routes, producers and players."""
        self.mass.streams.unregister_dynamic_route(f"{URL_PATH_PREFIX}*", "*")
        for hub in list(self._hubs.values()):
            await hub.close()
        self._hubs.clear()
        for protocol in self.protocols:
            await self.mass.players.unregister(protocol.protocol_id)

    async def discover_players(self) -> None:
        """Create configured virtual players."""
        await self._sync_players()

    async def close_broadcast(self, protocol_id: str) -> None:
        """Disconnect the listeners of a player and stop its encoder."""
        if hub := self._hubs.get(protocol_id):
            await hub.close()

    def open_broadcast(self, protocol_id: str) -> None:
        """Let listeners tune into a player again."""
        if hub := self._hubs.get(protocol_id):
            hub.reopen()

    async def on_protocol_removed(self, protocol_id: str) -> None:
        """Drop the name of a player the user removed, so discovery does not bring it back."""
        if hub := self._hubs.pop(protocol_id, None):
            await hub.close()
        slug = protocol_id.removeprefix(PLAYER_ID_PREFIX)
        names = self._player_names()
        new_names = [name for name in names if slugify_name(name) != slug]
        if new_names != names:
            self._update_config_value(CONF_PLAYERS, new_names, immediate=True)

    def _player_names(self) -> list[str]:
        """Return the configured player names."""
        value = self.config.get_value(CONF_PLAYERS)
        if not isinstance(value, list):
            return []
        return [str(name).strip() for name in value if str(name).strip()]

    def _migrate_setup_data(self) -> None:
        """Move the names collected by the setup flow into the editable provider config."""
        if not (setup_names := self.config.setup_data.get(CONF_PLAYERS)):
            return
        if not self._player_names():
            self._update_config_value(CONF_PLAYERS, list(setup_names))
        self._update_setup_data(CONF_PLAYERS, [])

    def _rename_players_sharing_a_url(self) -> None:
        """Give a player whose name yields the URL of an earlier one a numbered name."""
        raw_names = self._player_names()
        names: list[str] = []
        taken: set[str] = set()
        for raw_name in raw_names:
            name, number = raw_name, 1
            while (slug := slugify_name(name)) in taken:
                number += 1
                name = f"{raw_name} ({number})"
            if slug:
                taken.add(slug)
            names.append(name)
        if names != raw_names:
            # Stored, so the name in the settings, the player and the URL all agree.
            self._update_config_value(CONF_PLAYERS, names)

    async def _sync_players(self) -> None:
        """Register configured players and unregister those no longer configured."""
        self._migrate_setup_data()
        self._rename_players_sharing_a_url()
        configured: dict[str, str] = {}
        for name in self._player_names():
            if not (slug := slugify_name(name)):
                self.logger.warning("Ignoring invalid HTTP stream player name: %r", name)
                continue
            configured[f"{PLAYER_ID_PREFIX}{slug}"] = name

        for protocol_id in list(self._hubs):
            if protocol_id not in configured:
                await self._remove_hub(protocol_id)

        for protocol_id, name in configured.items():
            if hub := self._hubs.get(protocol_id):
                if hub.player.name != name:
                    # Same URL, different spelling: only the shown name changes.
                    hub.player.set_name(name)
                continue
            slug = protocol_id.removeprefix(PLAYER_ID_PREFIX)
            player = HTTPStreamPlayer(self, protocol_id, name, slug)
            self._hubs[protocol_id] = _BroadcastHub(self, player)
            await self.mass.players.register(player)
            self.logger.info(
                "Persistent HTTP stream player '%s' available at %s",
                name,
                player.stream_url,
            )

    async def _remove_hub(self, protocol_id: str) -> None:
        """Disconnect the listeners of a player that is no longer configured and remove it."""
        if hub := self._hubs.pop(protocol_id, None):
            await hub.close()
        if (protocol := self.get_protocol(protocol_id)) and protocol.player:
            # for good, with its queue and settings: its name is gone from the config
            await self.mass.players.remove(protocol.player.player_id)
        else:
            await self.mass.players.unregister(protocol_id)

    def _icy_metadata_frame(self, player: HTTPStreamPlayer, icy_preference: str) -> bytes:
        """Return the ICY metadata frame describing what the player broadcasts now."""
        queue = self.mass.player_queues.get(player.queue_id) if player.queue_id else None
        current_item = queue.current_item if queue else None
        if player.playback_state != PlaybackState.PLAYING or current_item is None:
            return format_icy_metadata_frame(player.display_name)
        title = current_item.name or player.display_name
        if current_item.streamdetails and current_item.streamdetails.stream_title:
            title = current_item.streamdetails.stream_title
        image_url = None
        if icy_preference == "full" and current_item.image is not None:
            # Proxied through the plain-HTTP stream server, so local artwork works too
            # and simple devices get a small image without needing TLS.
            image_url = self.mass.metadata.get_image_url(
                current_item.image,
                size=_ICY_IMAGE_SIZE,
                prefer_proxy=True,
                prefer_stream_server=True,
            )
        return format_icy_metadata_frame(title, image_url)

    async def _handle_stream_request(self, request: web.Request) -> web.StreamResponse:
        """Keep the client connection open across track changes, stop and queue end."""
        hub = self._hub_of_request(request)
        player = hub.player
        headers = self._stream_headers(player)
        if request.method == "HEAD":
            # Some radios probe the URL before they tune in.
            return web.Response(status=200, headers=headers)

        icy_preference = str(
            player.config.get_value(
                CONF_ENABLE_ICY_METADATA, CONF_ENTRY_ENABLE_ICY_METADATA_BASIC.default_value
            )
        )
        icy: _IcyFramer | None = None
        if request.headers.get("Icy-MetaData", "") == "1" and icy_preference != "disabled":
            icy = _IcyFramer(
                ICY_INTERVAL_FULL if icy_preference == "full" else ICY_INTERVAL_BASIC,
                lambda: self._icy_metadata_frame(player, icy_preference),
            )
            headers["icy-metaint"] = str(icy.interval)

        # Without a Content-Length an HTTP/1.1 listener gets chunked transfer encoding
        # and an HTTP/1.0 one a plain stream until the connection closes.
        response = web.StreamResponse(status=200, headers=headers)
        response.force_close()
        await response.prepare(request)
        subscriber = hub.subscribe()
        self.logger.info("HTTP listener connected to %s (icy=%s)", player.protocol_id, bool(icy))
        try:
            while (data := await subscriber.get()) is not None:
                # None: the player was removed or the provider unloaded
                await response.write(icy.frame(data) if icy else data)
        except ConnectionResetError, BrokenPipeError, asyncio.CancelledError:
            pass
        finally:
            hub.unsubscribe(subscriber)
            self.logger.info("HTTP listener disconnected from %s", player.protocol_id)
        return response

    def _hub_of_request(self, request: web.Request) -> _BroadcastHub:
        """Return the broadcast of the player a request asks for, or raise 404."""
        tail = request.path[len(URL_PATH_PREFIX) :]
        slug = tail.removesuffix(".mp3").strip("/")
        hub = self._hubs.get(f"{PLAYER_ID_PREFIX}{slug}") if slug and "/" not in slug else None
        if hub is None or hub.closed or hub.player.player is None:
            # unknown, or a player the user disabled
            raise web.HTTPNotFound(text="Unknown HTTP stream player")
        return hub

    @staticmethod
    def _stream_headers(player: HTTPStreamPlayer) -> dict[str, str]:
        """Return the response headers of the stream of a player."""
        station_name = " ".join(player.display_name.split())
        return {
            **DEFAULT_STREAM_HEADERS,
            **ICY_HEADERS,
            "Content-Type": "audio/mpeg",
            "contentFeatures.dlna.org": DLNA_CONTENT_FEATURES_REALTIME,
            "Cache-Control": "no-cache, no-store",
            "icy-name": station_name,
            "icy-description": f"Music Assistant stream: {station_name}",
            "icy-br": str(_OUTPUT_FORMAT.bit_rate),
            "icy-pub": "0",
        }


class _IcyFramer:
    """Insert an ICY metadata frame after every `interval` bytes of audio of one listener."""

    def __init__(self, interval: int, metadata: Callable[[], bytes]) -> None:
        """
        Initialize the framer.

        :param interval: The audio bytes between two metadata frames.
        :param metadata: Returns the metadata frame that describes what plays now.
        """
        self.interval = interval
        self._metadata = metadata
        # Audio bytes left until the next metadata frame is due.
        self._bytes_left = interval
        self._last_metadata = b""

    def frame(self, data: bytes) -> bytes:
        """Return the audio with the metadata frames that fall due within it."""
        out = bytearray()
        while data:
            chunk = data[: self._bytes_left]
            data = data[len(chunk) :]
            out += chunk
            self._bytes_left -= len(chunk)
            if self._bytes_left == 0:
                self._bytes_left = self.interval
                metadata = self._metadata()
                if metadata != self._last_metadata:
                    out += metadata
                    self._last_metadata = metadata
                else:
                    out += _ICY_NO_CHANGE_FRAME
        return bytes(out)
