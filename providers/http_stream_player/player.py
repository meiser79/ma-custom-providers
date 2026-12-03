"""Virtual HTTP Stream Player."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, cast

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import (
    ConfigEntryType,
    ContentType,
    MediaType,
    PlaybackState,
    PlayerFeature,
)
from music_assistant_models.player import DeviceInfo, PlayerSource

from music_assistant.constants import PlaybackMethod, PlaybackQuality
from music_assistant.models.player_protocol import PlayerProtocol

from .constants import (
    CONF_ENTRY_ENABLE_ICY_METADATA_BASIC,
    CONF_STREAM_URL_LABEL,
    URL_PATH_PREFIX,
)

if TYPE_CHECKING:
    from music_assistant.models.player import Player, PlayerMedia

    from .provider import HTTPStreamPlayerProvider


class HTTPStreamPlayer(PlayerProtocol):
    """Virtual player whose queue is exposed as a persistent HTTP MP3 stream."""

    def __init__(
        self,
        provider: HTTPStreamPlayerProvider,
        protocol_id: str,
        name: str,
        slug: str,
    ) -> None:
        """
        Initialize the player.

        :param provider: The provider the player belongs to.
        :param protocol_id: The stable id of the player within the provider.
        :param name: The name shown for the player.
        :param slug: The URL-safe name of the player, which names its stream URL.
        """
        super().__init__(provider, protocol_id)
        self.slug = slug
        self._attr_name = name
        self._attr_device_info = DeviceInfo(
            model="HTTP Stream Player",
            manufacturer="Music Assistant",
        )
        self._attr_supported_features = {PlayerFeature.PLAY_MEDIA}
        # The broadcast is encoded from one fixed PCM format, whatever the source.
        self._attr_supported_sample_rates = [(44100, 16)]
        self._attr_powered = True
        self._attr_playback_state = PlaybackState.IDLE
        self._source_media: PlayerMedia | None = None
        self._stream_revision = 0
        # Flow session of the queue that the current source belongs to.
        self._session_id: str | None = None

    @property
    def playback_methods(self) -> set[PlaybackMethod]:
        """Play a queue as one continuous stream, which the broadcast relays."""
        return {PlaybackMethod.CONTINUOUS}

    @property
    def playback_quality_codecs(self) -> dict[PlaybackQuality, ContentType]:
        """
        Broadcast in MP3 only.

        A listener can tune into MP3 at any moment; FLAC and WAV need a header at the
        start of the stream that a late listener never gets.
        """
        return {PlaybackQuality.COMPRESSED: ContentType.MP3}

    @property
    def default_playback_quality(self) -> PlaybackQuality:
        """Return the only playback quality level the player has."""
        return PlaybackQuality.COMPRESSED

    @property
    def live_source_codecs(self) -> dict[PlaybackQuality, ContentType]:
        """Broadcast a live source in MP3 as well, so it needs no setting of its own."""
        return self.playback_quality_codecs

    @property
    def source_list(self) -> list[PlayerSource]:
        """
        Return the Music Assistant queue as the source of the player.

        A broadcast cannot seek or pause: listeners hear it live. A player that is not
        playing can be started; next and previous stay available.
        """
        if (player := self.player) is None:
            return []
        queue = self.mass.player_queues.get(player.player_id)
        return [
            PlayerSource(
                id=player.player_id,
                name="Music Assistant Queue",
                passive=False,
                can_play_pause=(
                    self._attr_playback_state != PlaybackState.PLAYING
                    and bool(queue and queue.items)
                ),
                can_seek=False,
                can_next_previous=True,
            ),
        ]

    @property
    def queue_id(self) -> str | None:
        """Return the id of the queue of the player, while the player is attached."""
        return self.player.player_id if self.player else None

    @property
    def stream_url(self) -> str:
        """Return the public URL listeners tune into."""
        base_url = self.mass.streams.base_url
        return f"{base_url}{URL_PATH_PREFIX}{self.slug}.mp3"

    @property
    def source_media(self) -> PlayerMedia | None:
        """Return the media the broadcast plays, None while it sends silence."""
        return self._source_media

    @property
    def stream_revision(self) -> int:
        """Return a counter that changes whenever the source stream changes."""
        return self._stream_revision

    async def get_config_entries(self) -> list[ConfigEntry]:
        """Return the player-level config entries."""
        return [
            ConfigEntry(
                key=CONF_STREAM_URL_LABEL,
                type=ConfigEntryType.LABEL,
                translation_params=[self.stream_url],
            ),
            CONF_ENTRY_ENABLE_ICY_METADATA_BASIC,
        ]

    async def on_detach(self) -> None:
        """Disconnect the listeners of a player that was disabled or removed."""
        await super().on_detach()
        self._set_source(None)
        self.mark_idle()
        await cast("HTTPStreamPlayerProvider", self.provider).close_broadcast(self.protocol_id)

    async def on_attach(self, player: Player) -> None:
        """Let listeners tune in again once the player is enabled."""
        del player
        cast("HTTPStreamPlayerProvider", self.provider).open_broadcast(self.protocol_id)

    async def play(self) -> None:
        """Mark the virtual player as playing when a source is available."""
        if self._source_media:
            self._attr_playback_state = PlaybackState.PLAYING
            self.update_state()

    async def stop(self) -> None:
        """Stop MA playback while keeping connected HTTP listeners alive on silence."""
        self._set_source(None)
        self._attr_active_source = None
        self.mark_idle()

    async def play_media(self, media: PlayerMedia) -> None:
        """Resolve the MA source URL and switch the persistent broadcast to it."""
        self.logger.info("HTTP stream source %s -> %s", self.protocol_id, media.title or media.uri)
        queue = self.mass.player_queues.get(self.queue_id) if self.queue_id else None
        queue_data = self.mass.player_queues.queue_data_or_none(self.queue_id or "")
        self._session_id = queue_data.session_id if queue_data else None
        if queue is not None and media.media_type not in (MediaType.RADIO, MediaType.AUDIO_SOURCE):
            # The broadcast plays the queue on as one flow, once a listener tunes in: until
            # then, keep the queue from handing over the next item on its own.
            queue.flow_mode = True
        self._set_source(media)
        self._attr_current_media = media
        self._attr_playback_state = PlaybackState.PLAYING
        self._attr_elapsed_time = 0
        self._attr_elapsed_time_last_updated = time.time()
        self.update_state()

    def set_name(self, name: str) -> None:
        """Change the name of the player, keeping its URL."""
        self._attr_name = name
        self.update_state()

    def restart_elapsed_time(self) -> None:
        """Restart the elapsed time, called when a source starts sending audio."""
        if self._attr_playback_state != PlaybackState.PLAYING:
            return
        self._attr_elapsed_time = 0
        self._attr_elapsed_time_last_updated = time.time()
        self.update_state()

    def mark_idle(self) -> None:
        """Report the player as idle, with nothing being broadcast."""
        self._attr_playback_state = PlaybackState.IDLE
        self._attr_current_media = None
        self._attr_elapsed_time = None
        self._attr_elapsed_time_last_updated = None
        self.update_state()

    def source_ended(self, revision: int) -> None:
        """Handle the end of a source that played to its end without being replaced."""
        if revision != self._stream_revision:
            return
        # The queue ran out, or core ended the flow early (a format change or a
        # live item) and plays the next item once the player reports idle.
        exhausted = (
            self._session_id is not None
            and self.queue_id is not None
            and self.mass.player_queues.flow_queue_exhausted(self.queue_id, self._session_id)
        )
        if exhausted:
            # A listener that reconnects must not start the queue over.
            self._set_source(None)
        self.mark_idle()

    def _set_source(self, media: PlayerMedia | None) -> None:
        """Atomically replace the active source and wake the broadcast producer."""
        self._source_media = media
        self._stream_revision += 1
