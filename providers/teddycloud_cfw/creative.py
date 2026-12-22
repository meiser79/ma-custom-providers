"""
The page "Tonies": put music, audiobooks and podcast episodes on tonies through TeddyCloud.

The page shows the tonies TeddyCloud knows: the library on the left, a draft of the chapters of
a tonie on the right. Every change (add, delete, rename, move) only changes the draft; saving it
has TeddyCloud encode a new TAF from the chapters of the draft and assigns it to the tonie.

A TAF can not be changed in place, so a save always writes the whole content anew: chapters
already on the tonie are cut out of its current TAF (the header block with the Opus headers and
the 4096-byte blocks of the chapter) and decoded, new items are read from their music source,
all as 48 kHz PCM, which TeddyCloud's ``/api/pcmUpload`` encodes into one TAF, one chapter per
part. Any music source the calling user may use can be read. An audiobook with chapters becomes
one chapter of the tonie per chapter.

The TAF goes into the folder ``music_assistant`` of the TeddyCloud library, with an audio id of
custom content made from the time of the save. The tonie gets it as its source, with ``nocloud``.
A Toniebox keeps playing the copy on its SD card until its next freshness check: TeddyCloud then
marks the tonie, as it has a newer audio id, and the box loads the new content the next time the
tonie is placed. The freshness check runs when the box starts, and with the custom firmware also
when an ear is held for 3 seconds.

TAF has no chapter titles: the titles of the content written here are kept next to its TAF in
TeddyCloud, as ``<RUID>-<audio id>.json``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import time
from collections.abc import AsyncGenerator, Callable, Iterable
from dataclasses import dataclass, field, fields
from typing import TYPE_CHECKING, Any, Final, cast
from urllib.parse import quote

import aiohttp
from music_assistant_models.config_entries import ConfigActionResult
from music_assistant_models.enums import ContentType, ProviderType
from music_assistant_models.errors import (
    InvalidDataError,
    MediaNotFoundError,
    MusicAssistantError,
)
from music_assistant_models.media_items import (
    Audiobook,
    AudioFormat,
    BrowseFolder,
    Podcast,
    PodcastEpisode,
    Track,
)

from music_assistant.controllers.webserver.helpers.auth_middleware import get_current_user
from music_assistant.helpers.ffmpeg import get_ffmpeg_stream
from music_assistant.helpers.provider_access import playback_sources_for
from music_assistant.models.music_provider import MusicProvider

from .constants import (
    CONF_MUSIC_SOURCES,
    CONTENT_SET_PATH,
    CUSTOM_AUDIO_ID_OFFSET,
    DIR_CREATE_PATH,
    FILE_DELETE_PATH,
    FILE_UPLOAD_PATH,
    LIBRARY_FILE_PATH,
    LIBRARY_FOLDER,
    MAX_CHAPTERS,
    MAX_TEMPO,
    MAX_TITLE_LENGTH,
    OWNER,
    PCM_FRAME_BYTES,
    PCM_SAMPLE_RATE,
    PCM_UPLOAD_PATH,
    TAF_HEADER_SIZE,
)
from .errors import DraftConflictError, error, error_text
from .library import ImageTokens, Library
from .page import PageServer

if TYPE_CHECKING:
    from music_assistant_models.media_items import MediaItemType, ProviderMapping
    from music_assistant_models.translations import TranslatableText

    from .provider import TeddyCloudProvider

# whether the server can open the page from the result of an action (since 2.12.0b3)
CAN_OPEN_PAGE: Final = "open_page" in {f.name for f in fields(ConfigActionResult)}
# the menu action of a media item, as named in the manifest
ACTION_ADD: Final = "add"
# a request for changes of the page is answered after this long at the latest
WAIT_TIMEOUT: Final = 25.0
# the bytes of one second of the PCM sent to TeddyCloud
PCM_BYTES_PER_SECOND: Final = PCM_SAMPLE_RATE * PCM_FRAME_BYTES
PCM_FORMAT: Final = AudioFormat(
    content_type=ContentType.PCM_S16LE, sample_rate=PCM_SAMPLE_RATE, bit_depth=16, channels=2
)
OGG_FORMAT: Final = AudioFormat(content_type=ContentType.OGG)
# the blocks of a chapter are handed to ffmpeg in pieces of this size
CHUNK_SIZE: Final = 64 * 1024
LIBRARY_PREFIX: Final = f"lib://{LIBRARY_FOLDER}/"

type PartAudio = Callable[[], AsyncGenerator[bytes]]


@dataclass
class Tonie:
    """A tonie TeddyCloud knows, with the chapters of its current content."""

    ruid: str
    name: str
    # the address of its picture, read through the provider
    image: str | None
    # the source of its content, such as lib://music_assistant/<file>.taf
    source: str
    # (start, length) of each chapter in seconds
    chapters: list[tuple[float, float]]
    # the titles of the chapters, empty for a chapter without one
    titles: list[str]
    tag: dict[str, Any] = field(repr=False)


@dataclass
class Draft:
    """The chapters a tonie should have, as the user edits them before saving."""

    entries: list[dict[str, Any]] = field(default_factory=list)
    version: int = 0
    dirty: bool = False
    # how much faster the new tracks are played
    tempo: float = 1.0
    # the source of the content the chapter entries are taken from
    source: str = ""
    # who added each new entry (by entry key): it is read from that user's music sources
    added_by: dict[str, str | None] = field(default_factory=dict)


@dataclass
class SaveJob:
    """Saving the draft of one tonie."""

    ruid: str
    entries: list[dict[str, Any]]
    source: str
    added_by: dict[str, str | None] = field(default_factory=dict)
    tempo: float = 1.0
    state: str = "queued"  # queued, running, done, failed
    # measure (reading each chapter once to know its length), upload or assign
    step: str = ""
    title: str = ""
    done: int = 0
    total: int = 0
    error: str | None = None
    # the error in the language of the page it is sent to
    error_text: TranslatableText | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return the job for the page."""
        return {
            "state": self.state,
            "step": self.step,
            "title": self.title,
            "done": self.done,
            "total": self.total,
            "error": self.error_text or self.error,
        }


class CreativeTonies:
    """The tonies of one TeddyCloud, their drafts and the saving of them."""

    def __init__(self, provider: TeddyCloudProvider) -> None:
        """
        Initialize the tonies of a TeddyCloud provider instance.

        :param provider: The provider, which talks to TeddyCloud.
        """
        self.provider = provider
        self.mass = provider.mass
        self.logger = provider.logger
        self.images = ImageTokens()
        self.library = Library(self.mass, self.images)
        self.page = PageServer(self)
        self._tonies: dict[str, Tonie] = {}
        self._drafts: dict[str, Draft] = {}
        self._jobs: dict[str, SaveJob] = {}
        self._queue: asyncio.Queue[SaveJob] = asyncio.Queue()
        self._active: str | None = None
        self._worker: asyncio.Task[None] | None = None
        # the chapter titles of the content written here, by its source, from the JSON next to
        # its TAF in TeddyCloud; None when it has none
        self._titles: dict[str, list[str] | None] = {}
        self._titles_lock = asyncio.Lock()
        # counts the changes of drafts and saves; an open page waits for the next one
        self._changes = 0
        self._changed = asyncio.Event()

    async def start(self) -> None:
        """Start the worker that saves the drafts."""
        self._worker = self.mass.create_task(self._run_jobs())

    def stop(self) -> None:
        """Stop the worker; a running save is cancelled."""
        if self._worker:
            self._worker.cancel()

    async def load_titles(self, tags: Iterable[dict[str, Any]]) -> None:
        """
        Read the chapter titles of the content written here that are not known yet.

        Each is read once, from the JSON next to the TAF; the titles of content no tag plays
        any more are forgotten.

        :param tags: All tags of the tag index.
        """
        sources = {str(tag.get("source") or "") for tag in tags}
        async with self._titles_lock:
            for source in set(self._titles) - sources:
                del self._titles[source]
            for source in sorted(sources - set(self._titles)):
                if source.startswith(LIBRARY_PREFIX):
                    self._titles[source] = await self._read_info(source)

    async def _read_info(self, source: str) -> list[str] | None:
        """Return the chapter titles from the JSON next to a TAF, None without one."""
        path = _info_name(source.removeprefix("lib://"))
        try:
            status, text = await self.provider.api_request(
                "GET", f"{LIBRARY_FILE_PATH}{path}", params={"special": "library"}
            )
        except (aiohttp.ClientError, TimeoutError) as err:
            self.logger.debug("Could not read %s: %s", path, err)
            return None
        if status != 200:
            return None
        try:
            chapters = json.loads(text).get("chapters")
            return [str(chapter["title"]) for chapter in chapters]
        except ValueError, TypeError, KeyError, AttributeError:
            self.logger.warning("%s holds no chapter titles", path)
            return None

    def titles_of(self, tag: dict[str, Any]) -> list[str] | None:
        """
        Return the chapter titles of content written here, None for other content.

        :param tag: The tag, from the tag index.
        """
        titles = self._titles.get(str(tag.get("source") or ""))
        seconds = tag.get("trackSeconds")
        if not titles or not isinstance(seconds, list) or len(seconds) != len(titles):
            return None
        return titles

    async def handle_menu_action(self, action_id: str, uri: str) -> ConfigActionResult | None:
        """
        Add the tracks of a media item to the draft of the last used tonie.

        The app then opens the page at that tonie; an app that can not shows only the message.

        :param action_id: The id of the menu action in the manifest.
        :param uri: The media item the action was chosen for.
        :return: The result, None for an action that is not this one.
        """
        if action_id != ACTION_ADD:
            return None
        result = await self.add_to_draft([uri])
        name = self._tonies[result["tonie"]].name
        args = [str(result["added"]), name]
        page = {"open_page": f"?tonie={quote(result['tonie'], safe='')}"} if CAN_OPEN_PAGE else {}
        if result["skipped"]:
            args.append(str(result["skipped"]))
            return ConfigActionResult(
                message=f"Added {args[0]} track(s) to the draft of {name}, left out {args[2]}",
                translation_key="added_some",
                translation_args=args,
                **page,
            )
        return ConfigActionResult(
            message=f"Added {args[0]} track(s) to the draft of {name}",
            translation_key="added",
            translation_args=args,
            **page,
        )

    # --- commands of the page ---

    async def get_tonies(self, *, refresh: bool = False) -> dict[str, Any]:
        """
        Return the tonies and the last used one.

        With them come the music sources the calling user can add items of.

        :param refresh: Load them from TeddyCloud again.
        """
        if refresh or not self._tonies:
            await self._refresh_tonies()
        return {
            "active": self._active,
            "tonies": [self._tonie_dict(t) for t in self._tonies.values()],
            "sources": self.music_sources(),
            "changes": self._changes,
        }

    def music_sources(self) -> list[str]:
        """
        Return the music sources whose items the calling user can add.

        Those the user may use, limited to the ones chosen in the settings when any are.
        """
        allowed = playback_sources_for(self.mass, get_current_user()).usable
        chosen = cast("list[str]", self.provider.config.get_value(CONF_MUSIC_SOURCES) or [])
        return [
            provider.instance_id
            for provider in self.mass.get_providers(ProviderType.MUSIC)
            if (allowed is None or provider.instance_id in allowed)
            and (not chosen or provider.instance_id in chosen)
        ]

    async def wait_for_change(self, seen: int) -> int:
        """
        Return the change number once it is past the one the page has seen.

        Gives up after a while and returns the current number, so the page asks again.

        :param seen: The change number the page has seen.
        """
        if self._changes == seen:
            changed = self._changed
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(changed.wait(), WAIT_TIMEOUT)
        return self._changes

    async def get_draft(self, ruid: str) -> dict[str, Any]:
        """
        Return the draft of a tonie, and remember it as the last used one.

        :param ruid: The RUID of the tonie.
        """
        self._tonie(ruid)
        self._active = ruid
        return self._draft_dict(ruid)

    async def update_draft(
        self,
        ruid: str,
        version: int,
        entries: list[dict[str, Any]],
        tempo: float | None = None,
    ) -> dict[str, Any]:
        """
        Take the draft as the page edited it: order, titles, removed entries and tempo.

        :param ruid: The RUID of the tonie.
        :param version: The version of the draft the edit is based on.
        :param entries: The entries of the draft (key and title), in their new order.
        :param tempo: How much faster the new tracks are played (1.0 to 1.15), unchanged when
            left out. The pitch stays the same.
        """
        tonie = self._tonie(ruid)
        self._refuse_while_saving(tonie)
        draft = self._sync_draft(tonie)
        if version != draft.version:
            raise DraftConflictError(
                "The draft changed in the meantime",
                translation_key="draft_changed",
                translation_owner=OWNER,
            )
        current = {e["key"]: e for e in draft.entries}
        result = []
        for raw in entries:
            # only known entries are taken, each once; of those only the title can be changed
            if not isinstance(raw, dict) or (entry := current.pop(raw.get("key"), None)) is None:
                continue
            title = str(raw.get("title") or "").strip()[:MAX_TITLE_LENGTH]
            result.append({**entry, "title": title or entry["title"]})
        if tempo is not None:
            if not 1.0 <= tempo <= MAX_TEMPO:
                raise InvalidDataError(
                    f"The tempo must be between 1.0 and {MAX_TEMPO}",
                    translation_key="tempo_range",
                    translation_args=[f"{MAX_TEMPO:g}"],
                    translation_owner=OWNER,
                )
            draft.tempo = round(tempo, 2)
        draft.entries = result
        draft.dirty = result != self._chapter_entries(tonie)
        draft.version += 1
        self._signal()
        return self._draft_dict(ruid)

    async def add_to_draft(self, uris: list[str], ruid: str | None = None) -> dict[str, Any]:
        """
        Add tracks, audiobooks or podcast episodes to the draft of a tonie.

        Albums, playlists and artists add their tracks, from the music sources the calling user
        may use; the result counts the items that were left out because none of those has them.

        :param uris: The media items that are added.
        :param ruid: The tonie, the last used one when left out.
        """
        if ruid is None:
            if not self._tonies:
                await self._refresh_tonies()
            if self._active is None:
                raise InvalidDataError(
                    "TeddyCloud knows no tonie",
                    translation_key="no_tonies",
                    translation_owner=OWNER,
                )
            ruid = self._active
        self._sync_draft(self._tonie(ruid))
        user = get_current_user()
        allowed = playback_sources_for(self.mass, user).usable
        new_entries = []
        skipped = 0
        for uri in uris:
            item = await self.mass.music.get_item_by_uri(uri)
            playable = await self._resolve_items(item)
            usable = []
            for media in playable:
                # a playlist or an artist can have many tracks
                await asyncio.sleep(0)
                if _usable_mappings(media, allowed):
                    usable += self._new_entries(media)
                else:
                    skipped += 1
            if playable and not usable:
                raise InvalidDataError(
                    f"None of your music sources has {item.name}",
                    translation_key="not_usable",
                    translation_args=[item.name],
                    translation_owner=OWNER,
                )
            if not usable:
                raise InvalidDataError(
                    f"{item.name} has no playable tracks",
                    translation_key="no_tracks",
                    translation_args=[item.name],
                    translation_owner=OWNER,
                )
            new_entries += usable
        # the draft may have been discarded (a new one made) while the tracks were looked up
        tonie = self._tonie(ruid)
        self._refuse_while_saving(tonie)
        draft = self._sync_draft(tonie)
        draft.entries += new_entries
        draft.added_by.update({e["key"]: user.user_id if user else None for e in new_entries})
        draft.dirty = True
        draft.version += 1
        self._active = ruid
        self._signal()
        return {**self._draft_dict(ruid), "added": len(new_entries), "skipped": skipped}

    async def discard_draft(self, ruid: str) -> dict[str, Any]:
        """
        Drop the changes of a draft and load the chapters of the tonie again.

        :param ruid: The RUID of the tonie.
        """
        self._refuse_while_saving(self._tonie(ruid))
        self._drafts.pop(ruid, None)
        await self._refresh_tonies()
        self._signal()
        return self._draft_dict(ruid)

    async def save_draft(self, ruid: str) -> dict[str, Any]:
        """
        Queue the draft of a tonie to be saved to TeddyCloud.

        :param ruid: The RUID of the tonie.
        """
        tonie = self._tonie(ruid)
        self._refuse_while_saving(tonie)
        draft = self._sync_draft(tonie)
        if not draft.entries:
            raise InvalidDataError(
                f"{tonie.name}: no chapters to save",
                translation_key="no_chapters",
                translation_args=[tonie.name],
                translation_owner=OWNER,
            )
        if len(draft.entries) > MAX_CHAPTERS:
            raise InvalidDataError(
                f"{tonie.name}: {len(draft.entries)} chapters, at most {MAX_CHAPTERS}",
                translation_key="too_many_chapters",
                translation_args=[tonie.name, len(draft.entries), MAX_CHAPTERS],
                translation_owner=OWNER,
            )
        job = SaveJob(
            ruid=ruid,
            entries=[dict(e) for e in draft.entries],
            source=draft.source,
            added_by={e["key"]: draft.added_by.get(e["key"]) for e in draft.entries},
            tempo=draft.tempo,
            total=len(draft.entries),
        )
        self._jobs[ruid] = job
        self._queue.put_nowait(job)
        self._signal()
        return self._draft_dict(ruid)

    # --- tonies and drafts ---

    async def _refresh_tonies(self) -> None:
        """Load the tonies from TeddyCloud and bring clean drafts up to date."""
        try:
            tags = await self.provider.tag_index()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise MusicAssistantError(
                str(err), translation_key="unreachable", translation_owner=OWNER
            ) from err
        await self.load_titles(tags)
        tonies = [tonie for tag in tags if (tonie := self._parse_tonie(tag)) is not None]
        tonies.sort(key=lambda tonie: (tonie.name.casefold(), tonie.ruid))
        self._tonies = {tonie.ruid: tonie for tonie in tonies}
        for tonie in tonies:
            self._sync_draft(tonie)
        if self._active not in self._tonies:
            self._active = tonies[0].ruid if tonies else None

    def _parse_tonie(self, tag: dict[str, Any]) -> Tonie | None:
        """Return a tag of the tag index as a tonie, None for a tag the page does not offer."""
        ruid = str(tag.get("ruid") or "").lower()
        if (
            len(ruid) != 16
            or tag.get("type") != "tag"
            or tag.get("hide") is True
            or tag.get("cfwEvent") is True
        ):
            return None
        chapters: list[tuple[float, float]] = []
        starts = tag.get("trackSeconds")
        if tag.get("valid") and tag.get("exists") and isinstance(starts, list) and starts:
            starts = [float(s) for s in starts]
            total = float(tag.get("lengthSeconds") or 0)
            for index, start in enumerate(starts):
                end = starts[index + 1] if index + 1 < len(starts) else max(total, start)
                chapters.append((start, end - start))
        titles = self.titles_of(tag) or _info(tag, "tracks")
        if not isinstance(titles, list) or len(titles) != len(chapters):
            titles = [""] * len(chapters)
        picture = _info(tag, "picture")
        return Tonie(
            ruid=ruid,
            name=_tonie_name(tag, ruid),
            image=self.provider._abs_url(str(picture)) if picture else None,  # noqa: SLF001
            source=str(tag.get("source") or ""),
            chapters=chapters,
            titles=[str(title)[:MAX_TITLE_LENGTH] for title in titles],
            tag=tag,
        )

    def _sync_draft(self, tonie: Tonie) -> Draft:
        """Return the draft of a tonie, rebuilt from TeddyCloud unless the user changed it."""
        draft = self._drafts.setdefault(tonie.ruid, Draft())
        chapters = self._chapter_entries(tonie)
        if not draft.dirty:
            if draft.entries != chapters or draft.source != tonie.source:
                draft.version += 1
            draft.entries = chapters
            draft.source = tonie.source
            return draft
        if draft.source != tonie.source:
            # the content was changed elsewhere: its chapters replace those the draft had
            new = [e for e in draft.entries if e["type"] == "new"]
            draft.entries = chapters + new
            draft.source = tonie.source
            draft.version += 1
        return draft

    def _chapter_entries(self, tonie: Tonie) -> list[dict[str, Any]]:
        """Return the chapters of the content of a tonie as entries of a draft."""
        return [
            {
                "key": f"c{index}",
                "type": "chapter",
                "index": index,
                "title": tonie.titles[index],
                "sub": "",
                "seconds": length,
                "image": None,
                "transcoding": False,
            }
            for index, (_, length) in enumerate(tonie.chapters)
        ]

    def _new_entries(self, item: Track | Audiobook | PodcastEpisode) -> list[dict[str, Any]]:
        """Return the entries of a track or an episode, or of each chapter of an audiobook."""
        base = {
            "type": "new",
            "uri": item.uri,
            "media_type": item.media_type.value,
            "image": self.images.item_token(item),
            "transcoding": False,
            # where in the item the entry starts and how long it plays; None for all of it
            "start": None,
            "length": None,
        }
        if isinstance(item, Track):
            sub = item.artist_str
        elif isinstance(item, PodcastEpisode):
            sub = item.podcast.name
        else:
            sub = ", ".join(str(getattr(a, "name", a)) for a in item.authors)
        whole = {
            **base,
            "key": "n" + secrets.token_hex(6),
            "title": item.name[:MAX_TITLE_LENGTH],
            "sub": sub,
            "seconds": item.duration or 0,
        }
        chapters = item.metadata.chapters if isinstance(item, Audiobook) else None
        if not chapters or len(chapters) < 2 or len(chapters) > MAX_CHAPTERS:
            return [whole]
        chapters = sorted(chapters, key=lambda chapter: chapter.start)
        entries = []
        for index, chapter in enumerate(chapters):
            if index + 1 < len(chapters):
                end = chapters[index + 1].start
            else:
                end = chapter.end or float(item.duration or 0)
            if end <= chapter.start:
                # a chapter without a known end: the audiobook goes on the tonie in one piece
                return [whole]
            entries.append(
                {
                    **base,
                    "key": "n" + secrets.token_hex(6),
                    "title": (chapter.name or item.name)[:MAX_TITLE_LENGTH],
                    "sub": item.name,
                    "seconds": end - chapter.start,
                    "start": chapter.start,
                    "length": end - chapter.start,
                }
            )
        return entries

    def _tonie(self, ruid: str) -> Tonie:
        if (tonie := self._tonies.get(ruid)) is None:
            msg = f"Unknown tonie {ruid}"
            raise MediaNotFoundError(msg)
        return tonie

    def _refuse_while_saving(self, tonie: Tonie) -> None:
        """Raise while a save of the tonie is queued or running: it saves a copy of the draft."""
        if (job := self._jobs.get(tonie.ruid)) and job.state in ("queued", "running"):
            raise InvalidDataError(
                f"{tonie.name} is being saved",
                translation_key="saving",
                translation_args=[tonie.name],
                translation_owner=OWNER,
            )

    def _tonie_dict(self, tonie: Tonie) -> dict[str, Any]:
        job = self._jobs.get(tonie.ruid)
        return {
            "key": tonie.ruid,
            "name": tonie.name,
            "image": self.images.token(tonie.image, self.provider.instance_id)
            if tonie.image
            else None,
            "seconds_present": sum(length for _, length in tonie.chapters),
            # TeddyCloud sets no limit on the length
            "seconds_max": None,
            "seconds_converting": 0,
            "chapters_max": MAX_CHAPTERS,
            "own": tonie.source.startswith(LIBRARY_PREFIX),
            "dirty": self._drafts.get(tonie.ruid, Draft()).dirty,
            "job": job.to_dict() if job else None,
        }

    def _draft_dict(self, ruid: str) -> dict[str, Any]:
        draft = self._sync_draft(self._tonie(ruid))
        job = self._jobs.get(ruid)
        return {
            "tonie": ruid,
            "version": draft.version,
            "dirty": draft.dirty,
            "tempo": draft.tempo,
            "max_tempo": MAX_TEMPO,
            "entries": draft.entries,
            "job": job.to_dict() if job else None,
            "changes": self._changes,
        }

    async def _resolve_items(
        self, item: MediaItemType | BrowseFolder
    ) -> list[Track | Audiobook | PodcastEpisode]:
        """Return what an item puts on a tonie: itself, or the tracks of an album or the like."""
        if isinstance(item, BrowseFolder):
            return []
        if isinstance(item, Podcast):
            raise InvalidDataError(
                f"{item.name}: choose its episodes",
                translation_key="choose_episodes",
                translation_args=[item.name],
                translation_owner=OWNER,
            )
        if isinstance(item, Audiobook | PodcastEpisode):
            return [item] if item.available else []
        tracks = await self.mass.player_queues.get_tracks_for_playback(item)
        return [t for t in tracks if t.available]

    async def _usable_sources(self, user_id: str | None) -> list[str] | None:
        """Return the music sources a user may use (None for all), the home's for no user."""
        if user_id is None:
            return playback_sources_for(self.mass, None).usable
        if (user := await self.mass.webserver.auth.get_user(user_id)) is None:
            # removed or disabled since adding the track
            return []
        return playback_sources_for(self.mass, user).usable

    def _signal(self) -> None:
        """Tell the open pages that a draft or a save changed."""
        self._changes += 1
        self._changed.set()
        self._changed = asyncio.Event()

    # --- saving ---

    async def _run_jobs(self) -> None:
        """Save the queued drafts, one at a time."""
        while True:
            job = await self._queue.get()
            job.state = "running"
            self._signal()
            try:
                await self._save(job)
            except asyncio.CancelledError:
                job.state = "failed"
                raise
            except Exception as err:
                self.logger.warning("Saving the tonie %s failed: %s", job.ruid, err)
                self.logger.debug("Saving failed", exc_info=True)
                job.state = "failed"
                job.error = str(err) or type(err).__name__
                job.error_text = error_text(err)
            else:
                job.state = "done"
            job.step = job.title = ""
            self._signal()

    async def _save(self, job: SaveJob) -> None:
        """Encode the draft into a new TAF on TeddyCloud and assign it to the tonie."""
        await self._refresh_tonies()
        tonie = self._tonie(job.ruid)
        chapters = [e for e in job.entries if e["type"] == "chapter"]
        if chapters and tonie.source != job.source:
            raise error(f"{tonie.name} was changed elsewhere", "changed_elsewhere", tonie.name)
        cut = await self._chapter_cutter(tonie) if chapters else None
        parts: list[tuple[str, PartAudio]] = []
        for entry in job.entries:
            if entry["type"] == "chapter":
                assert cut is not None
                parts.append((entry["title"], cut(int(entry["index"]))))
            else:
                parts.append((entry["title"], self._item_audio(job, entry)))
        # the upload needs its length in advance, and decoding gives the exact one
        job.step = "measure"
        lengths = []
        for index, (title, audio) in enumerate(parts):
            job.done, job.title = index, title
            self._signal()
            length = 0
            async for chunk in audio():
                length += len(chunk)
            if length < PCM_FRAME_BYTES:
                raise error(f"{title} gave no audio", "could_not_read", title)
            lengths.append(length - length % PCM_FRAME_BYTES)
        job.step = "upload"
        name = await self._upload(job, tonie, parts, lengths)
        job.step, job.title = "assign", ""
        self._signal()
        source = LIBRARY_PREFIX + name
        status, text = await self.provider.api_request(
            "POST",
            f"{CONTENT_SET_PATH}{tonie.ruid}",
            data={"source": source, "nocloud": "true"},
        )
        if status != 200:
            raise error(
                f"Assigning failed: HTTP {status} {text}", "assign_failed", str(text or status)
            )
        self._titles[source] = [e["title"] for e in job.entries]
        await self._write_info(
            tonie,
            name,
            [
                {"title": entry["title"], "seconds": round(length / PCM_BYTES_PER_SECOND, 3)}
                for entry, length in zip(job.entries, lengths, strict=True)
            ],
        )
        if tonie.source.startswith(LIBRARY_PREFIX) and tonie.source != source:
            await self._delete_old(tonie.source, tonie.ruid)
        self._drafts.pop(job.ruid, None)
        await self._refresh_tonies()
        job.done = job.total

    async def _upload(
        self,
        job: SaveJob,
        tonie: Tonie,
        parts: list[tuple[str, PartAudio]],
        lengths: list[int],
    ) -> str:
        """
        Send the chapters to TeddyCloud as PCM, which it encodes into one TAF.

        :return: The file name of the TAF in the library folder.
        """
        audio_id = int(time.time()) - CUSTOM_AUDIO_ID_OFFSET
        name = f"{tonie.ruid}-{audio_id}.taf"
        await self.provider.api_request(
            "POST", DIR_CREATE_PATH, params={"special": "library"}, data=LIBRARY_FOLDER
        )
        boundary = secrets.token_hex(16)
        heads = [
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="file{index}"; '
                f'filename="{index + 1:03d}.pcm"\r\nContent-Type: application/octet-stream\r\n\r\n'
            ).encode()
            for index in range(len(parts))
        ]
        tail = f"--{boundary}--\r\n".encode()
        total = sum(len(head) + length + 2 for head, length in zip(heads, lengths, strict=True))

        async def body() -> AsyncGenerator[bytes]:
            for index, ((title, audio), head, length) in enumerate(
                zip(parts, heads, lengths, strict=True)
            ):
                job.done, job.title = index, title
                self._signal()
                yield head
                async for chunk in _exactly(audio(), length):
                    yield chunk
                yield b"\r\n"
            yield tail

        status, text = await self.provider.api_upload(
            PCM_UPLOAD_PATH,
            params={
                "special": "library",
                "path": f"/{LIBRARY_FOLDER}",
                "name": name,
                "audioId": str(audio_id),
            },
            body=body(),
            length=total + len(tail),
            content_type=f"multipart/form-data; boundary={boundary}",
        )
        if status != 200:
            raise error(
                f"Encoding failed: HTTP {status} {text}", "upload_failed", str(text or status)
            )
        self.logger.info("Wrote %s with %s chapter(s) for %s", name, len(parts), tonie.name)
        return name

    async def _write_info(self, tonie: Tonie, name: str, chapters: list[dict[str, Any]]) -> None:
        """
        Write the chapter titles next to the TAF, as ``<RUID>-<audio id>.json``.

        TAF has no titles of its own. A failure only logs: the content is on the tonie already.

        :param tonie: The tonie the TAF was written for.
        :param name: The file name of the TAF in the library folder.
        :param chapters: Title and length in seconds of each chapter.
        """
        info = {
            "tonie": tonie.name,
            "ruid": tonie.ruid,
            "audio_id": int(name.removesuffix(".taf").rsplit("-", 1)[1]),
            "source": LIBRARY_PREFIX + name,
            "chapters": chapters,
        }
        content = json.dumps(info, ensure_ascii=False, indent=2).encode()
        boundary = secrets.token_hex(16)
        head = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
            f'filename="{_info_name(name)}"\r\nContent-Type: application/json\r\n\r\n'
        ).encode()
        body = head + content + f"\r\n--{boundary}--\r\n".encode()

        async def chunks() -> AsyncGenerator[bytes]:
            yield body

        status, text = await self.provider.api_upload(
            FILE_UPLOAD_PATH,
            params={"special": "library", "path": f"/{LIBRARY_FOLDER}"},
            body=chunks(),
            length=len(body),
            content_type=f"multipart/form-data; boundary={boundary}",
        )
        if status != 200:
            self.logger.warning("Could not write the titles of %s: %s", name, text)

    async def _delete_old(self, source: str, ruid: str) -> None:
        """
        Delete content written here before, which no tonie plays any more, with its titles.

        :param source: The content the tonie played before.
        :param ruid: The tonie that plays new content now (the list of tonies still has the old).
        """
        if any(t.source == source and t.ruid != ruid for t in self._tonies.values()):
            return
        self._titles.pop(source, None)
        path = source.removeprefix("lib://")
        for file in (path, _info_name(path)):
            status, text = await self.provider.api_request(
                "POST", FILE_DELETE_PATH, params={"special": "library"}, data=file
            )
            if status != 200:
                self.logger.warning("Could not delete %s from TeddyCloud: %s", file, text)

    async def _chapter_cutter(self, tonie: Tonie) -> Callable[[int], PartAudio]:
        """Read the current TAF of a tonie and return the audio of each of its chapters."""
        raw = await self.provider.read_content(tonie.tag)
        from .provider import parse_taf_pages  # noqa: PLC0415 - provider imports this module

        _, pages = parse_taf_pages(raw[:TAF_HEADER_SIZE])
        if len(pages) != len(tonie.chapters):
            raise error(f"{tonie.name}: the chapters do not match", "changed_elsewhere", tonie.name)
        ogg = memoryview(raw)[TAF_HEADER_SIZE:]
        bounds = [page * TAF_HEADER_SIZE for page in pages] + [len(ogg)]

        def cut(index: int) -> PartAudio:
            start, end = bounds[index], bounds[index + 1]

            async def ogg_source() -> AsyncGenerator[bytes]:
                if start > 0:
                    # the first block holds the Opus headers every decoder needs
                    yield bytes(ogg[:TAF_HEADER_SIZE])
                for pos in range(start, end, CHUNK_SIZE):
                    yield bytes(ogg[pos : min(pos + CHUNK_SIZE, end)])

            def audio() -> AsyncGenerator[bytes]:
                return get_ffmpeg_stream(
                    audio_input=ogg_source(), input_format=OGG_FORMAT, output_format=PCM_FORMAT
                )

            return audio

        return cut

    def _item_audio(self, job: SaveJob, entry: dict[str, Any]) -> PartAudio:
        """
        Return the audio of an entry, played `tempo` times as fast.

        That is a track, an audiobook or a podcast episode, or the part of an audiobook one of its
        chapters plays, from a music source the user who added it may use.
        """
        tempo = job.tempo
        start = float(entry.get("start") or 0)
        length = entry.get("length")
        # the bytes of PCM per second of the item, once played faster
        rate = PCM_SAMPLE_RATE * PCM_FRAME_BYTES / tempo

        async def audio() -> AsyncGenerator[bytes]:
            item = await self.mass.music.get_item_by_uri(entry["uri"])
            if not isinstance(item, Track | Audiobook | PodcastEpisode):
                raise error(f"{entry['uri']} can not go on a tonie", "not_a_track", entry["title"])
            allowed = await self._usable_sources(job.added_by.get(entry["key"]))
            mappings = _usable_mappings(item, allowed)
            last_error: Exception | None = None
            for mapping, provider in self.mass.streams.audio.get_stream_candidates(
                mappings, allowed
            ):
                if not isinstance(provider, MusicProvider):
                    continue
                try:
                    details = await provider.get_stream_details(mapping.item_id, item.media_type)
                except MusicAssistantError as err:
                    last_error = err
                    continue
                seek = int(start) if start and details.can_seek else 0
                stream = self.mass.streams.audio.get_media_stream(
                    streamdetails=details,
                    pcm_format=PCM_FORMAT,
                    seek_position=seek,
                    filter_params=[f"atempo={tempo}"] if tempo != 1.0 else None,
                )
                # what the seek could not skip is read and dropped
                skip = _frames(round((start - seek) * rate))
                keep = _frames(round(float(length) * rate)) if length else None
                async for chunk in _window(stream, skip, keep):
                    yield chunk
                return
            raise error(f"Could not read {item.name}: {last_error}", "could_not_read", item.name)

        return audio


async def _exactly(chunks: AsyncGenerator[bytes], length: int) -> AsyncGenerator[bytes]:
    """
    Yield exactly `length` bytes: what the chunks have, cut or padded with silence.

    Decoding gives the same length twice, but the upload must never differ from what it said.

    :param chunks: The audio.
    :param length: The number of bytes to yield.
    """
    sent = 0
    try:
        async for chunk in chunks:
            if sent + len(chunk) >= length:
                yield chunk[: length - sent]
                sent = length
                break
            yield chunk
            sent += len(chunk)
    finally:
        await chunks.aclose()
    while sent < length:
        pad = min(CHUNK_SIZE, length - sent)
        yield bytes(pad)
        sent += pad


def _usable_mappings(
    item: Track | Audiobook | PodcastEpisode, allowed: list[str] | None
) -> list[ProviderMapping]:
    """
    Return the available mappings of an item on the music sources the user may use.

    :param item: The track, audiobook or podcast episode.
    :param allowed: The music sources the user may use, None for all of them.
    """
    return [
        m
        for m in item.provider_mappings
        if m.available and (allowed is None or m.provider_instance in allowed)
    ]


def _info_name(taf: str) -> str:
    """Return the name of the file with the titles of a TAF: the same name, ending in .json."""
    return taf.removesuffix(".taf") + ".json"


def _frames(size: int) -> int:
    """Return a number of bytes rounded down to whole PCM frames."""
    return size - size % PCM_FRAME_BYTES


async def _window(
    chunks: AsyncGenerator[bytes], skip: int, keep: int | None
) -> AsyncGenerator[bytes]:
    """
    Yield the audio after its first `skip` bytes, and then only `keep` bytes, all when None.

    :param chunks: The audio.
    :param skip: The number of bytes to drop first.
    :param keep: The number of bytes to yield, None for the rest.
    """
    try:
        async for chunk in chunks:
            if skip >= len(chunk):
                skip -= len(chunk)
                continue
            chunk = chunk[skip:]  # noqa: PLW2901
            skip = 0
            if keep is not None:
                chunk = chunk[:keep]  # noqa: PLW2901
                keep -= len(chunk)
            yield chunk
            if keep == 0:
                break
    finally:
        await chunks.aclose()


def _info(tag: dict[str, Any], key: str) -> Any:
    """Read a field from tonieInfo, falling back to the top level."""
    info = tag.get("tonieInfo")
    if isinstance(info, dict) and info.get(key) not in (None, ""):
        return info[key]
    return tag.get(key)


def _tonie_name(tag: dict[str, Any], ruid: str) -> str:
    """Return the name of a tonie: its series and episode, else its RUID."""
    series = str(_info(tag, "series") or "").strip()
    episode = str(_info(tag, "episode") or "").strip()
    if series and episode and episode != series:
        return f"{series}: {episode}"
    return series or episode or ruid.upper()
