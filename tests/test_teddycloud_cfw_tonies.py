"""Tests of the page "Tonies" of the TeddyCloud CFW provider, with a stand-in for TeddyCloud."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import InvalidDataError
from music_assistant_models.media_items import (
    Audiobook,
    ItemMapping,
    MediaItemChapter,
    Podcast,
    PodcastEpisode,
    ProviderMapping,
    SearchResults,
    Track,
)

from music_assistant.providers.teddycloud_cfw import creative
from music_assistant.providers.teddycloud_cfw.constants import (
    CUSTOM_AUDIO_ID_OFFSET,
    TAF_HEADER_SIZE,
)
from music_assistant.providers.teddycloud_cfw.creative import CreativeTonies, _exactly, _window
from music_assistant.providers.teddycloud_cfw.errors import DraftConflictError
from music_assistant.providers.teddycloud_cfw.library import ImageTokens, Library

RUID = "0123456789abcdef"
OWN = "filesystem_local--abc"


def _tag(**overrides: Any) -> dict[str, Any]:
    """Return a tag of the tag index of a tonie with two chapters."""
    tag: dict[str, Any] = {
        "ruid": RUID,
        "uid": "EF:CD:AB:89:67:45:23:01",
        "type": "tag",
        "valid": True,
        "exists": True,
        "hide": False,
        "source": "",
        "trackSeconds": [0, 100],
        "lengthSeconds": 250,
        "tonieInfo": {"series": "Kreativ-Tonie", "episode": "Pirat", "tracks": [], "picture": ""},
    }
    tag.update(overrides)
    return tag


class FakeTeddyCloud:
    """Stands in for the provider: the tag index and the API calls of a save."""

    def __init__(self, tmp_path: Path, tags: list[dict[str, Any]]) -> None:
        """
        Know these tags.

        :param tmp_path: The storage folder of the server.
        :param tags: The tags of the tag index.
        """
        self.tags = tags
        self.instance_id = "teddycloud_cfw--test"
        self.logger = Mock()
        self.mass = Mock()
        self.mass.create_task = Mock(side_effect=asyncio.ensure_future)
        self.mass.get_providers = Mock(return_value=[])
        # the settings: no music sources chosen, so all are allowed
        self.config = Mock()
        self.config.get_value = Mock(return_value=[])
        self.requests: list[tuple[str, str, Any, Any]] = []
        self.upload: dict[str, Any] = {}
        self.files: dict[str, bytes] = {}

    async def tag_index(self) -> list[dict[str, Any]]:
        """Return the tags."""
        return [dict(tag) for tag in self.tags]

    def _abs_url(self, path: str) -> str:
        return f"http://teddycloud.local{path}"

    async def api_request(
        self, method: str, path: str, *, params: Any = None, data: Any = None, json: Any = None
    ) -> tuple[int, str]:
        """Note a request and answer OK; a GET of a library file answers with the file."""
        self.requests.append((method, path, params, data))
        if method == "GET" and path.startswith("/content/"):
            content = self.files.get(path.removeprefix("/content"))
            return (200, content.decode()) if content is not None else (404, "Not Found")
        if path.startswith("/content/json/set/"):
            # TeddyCloud now plays the new file
            self.tags[0]["source"] = data["source"]
        return 200, "OK"

    async def api_upload(
        self, path: str, *, params: dict[str, str], body: Any, length: int, content_type: str
    ) -> tuple[int, str]:
        """Read the whole body and answer OK."""
        data = b"".join([chunk async for chunk in body])
        assert len(data) == length
        if path == "/api/fileUpload":
            # a small file: its name and content from the one part
            head, content = data.split(b"\r\n\r\n", 1)
            name = head.split(b'filename="')[1].split(b'"')[0].decode()
            self.files[f"{params['path']}/{name}"] = content.rsplit(b"\r\n--", 1)[0]
            return 200, "OK"
        self.upload = {
            "path": path,
            "params": params,
            "data": data,
            "length": length,
            "content_type": content_type,
        }
        return 200, "OK"


def _pcm(seconds_bytes: int) -> creative.PartAudio:
    """Return audio that gives this many bytes each time it is read."""

    async def audio() -> AsyncGenerator[bytes]:
        yield b"\x01" * (seconds_bytes // 2)
        yield b"\x01" * (seconds_bytes - seconds_bytes // 2)

    return audio


async def _finished(tonies: CreativeTonies, job: creative.SaveJob) -> None:
    """Wait until the worker is done with a save; every change of a save is signalled."""
    async with asyncio.timeout(5):
        while job.state in ("queued", "running"):
            await tonies.wait_for_change(tonies._changes)


@pytest.fixture
def teddycloud(tmp_path: Path) -> FakeTeddyCloud:
    """Return a TeddyCloud that knows one tonie with two chapters."""
    return FakeTeddyCloud(tmp_path, [_tag()])


@pytest.fixture
def tonies(teddycloud: FakeTeddyCloud, monkeypatch: pytest.MonkeyPatch) -> CreativeTonies:
    """Return the tonies of the fake TeddyCloud, for a user who may use the own files."""
    monkeypatch.setattr(creative, "get_current_user", lambda: None)
    monkeypatch.setattr(
        creative, "playback_sources_for", lambda _mass, _user: SimpleNamespace(usable=None)
    )
    return CreativeTonies(teddycloud)


def _mapping(domain: str, instance: str) -> ProviderMapping:
    return ProviderMapping(
        item_id="1", provider_domain=domain, provider_instance=instance, available=True
    )


def _track(item_id: str, *, own: bool = True) -> Track:
    mapping = _mapping("filesystem_local", OWN) if own else _mapping("spotify", "spotify--x")
    return Track(
        item_id=item_id,
        provider="library",
        name=f"Track {item_id}",
        duration=60,
        provider_mappings={mapping},
    )


async def test_tonies_from_the_tag_index(
    tonies: CreativeTonies, teddycloud: FakeTeddyCloud
) -> None:
    """Tags of tonies become tonies with their chapters; system and hidden tags do not."""
    teddycloud.tags += [
        _tag(ruid="0000000000000001", type="system"),
        _tag(ruid="1111111111111111", hide=True),
        _tag(ruid="2222222222222222", valid=False, trackSeconds=[]),
    ]
    result = await tonies.get_tonies()
    keys = [t["key"] for t in result["tonies"]]
    assert keys == [RUID, "2222222222222222"]
    first = result["tonies"][0]
    assert first["name"] == "Kreativ-Tonie: Pirat"
    assert first["seconds_present"] == 250
    assert first["seconds_max"] is None
    draft = await tonies.get_draft(RUID)
    assert [(e["type"], e["seconds"], e["title"]) for e in draft["entries"]] == [
        ("chapter", 100, ""),
        ("chapter", 150, ""),
    ]
    assert (await tonies.get_draft("2222222222222222"))["entries"] == []


async def test_add_only_usable_tracks(
    tonies: CreativeTonies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tracks of any music source the user may use are added; the others are left out."""
    monkeypatch.setattr(
        creative,
        "playback_sources_for",
        lambda _mass, _user: SimpleNamespace(usable=[OWN, "spotify--x"]),
    )
    await tonies.get_tonies()
    album = Mock()
    album.name = "Album"
    other = _track("3")
    other.provider_mappings = {_mapping("tidal", "tidal--x")}
    tracks = [_track("1"), _track("2", own=False), other]
    tonies.mass.music.get_item_by_uri = AsyncMock(return_value=album)
    tonies.mass.player_queues.get_tracks_for_playback = AsyncMock(return_value=tracks)
    result = await tonies.add_to_draft(["library://album/1"])
    assert (result["added"], result["skipped"]) == (2, 1)
    assert result["dirty"]
    assert [e["type"] for e in result["entries"]] == ["chapter", "chapter", "new", "new"]
    tonies.mass.player_queues.get_tracks_for_playback = AsyncMock(return_value=tracks[2:])
    with pytest.raises(InvalidDataError) as raised:
        await tonies.add_to_draft(["library://album/1"])
    assert raised.value.translation_key == "not_usable"


async def test_update_refuses_an_old_version(tonies: CreativeTonies) -> None:
    """An edit of an outdated draft is refused; a current one reorders and renames."""
    await tonies.get_tonies()
    draft = await tonies.get_draft(RUID)
    second, first = draft["entries"][1], draft["entries"][0]
    result = await tonies.update_draft(RUID, draft["version"], [{**second, "title": "Zwei"}, first])
    assert [e["title"] for e in result["entries"]] == ["Zwei", ""]
    assert result["dirty"]
    with pytest.raises(DraftConflictError):
        await tonies.update_draft(RUID, draft["version"], [first])


async def test_save_writes_a_taf_and_assigns_it(
    tonies: CreativeTonies, teddycloud: FakeTeddyCloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A save sends every chapter as PCM in one upload, assigns the TAF and keeps the titles."""
    old = "lib://music_assistant/old.taf"
    teddycloud.tags[0]["source"] = old
    await tonies.get_tonies()
    draft = await tonies.get_draft(RUID)
    chapter_one = draft["entries"][0]
    new = {
        "key": "nabc",
        "type": "new",
        "uri": "library://track/1",
        "title": "Song",
        "seconds": 60,
    }
    tonies._drafts[RUID].entries = [new, {**chapter_one, "title": "Intro"}]
    tonies._drafts[RUID].dirty = True

    async def cutter(_tonie: Any) -> Any:
        return lambda _index: _pcm(8)

    monkeypatch.setattr(tonies, "_chapter_cutter", cutter)
    monkeypatch.setattr(tonies, "_item_audio", lambda _job, _entry: _pcm(12))
    await tonies.start()
    await tonies.save_draft(RUID)
    await _finished(tonies, tonies._jobs[RUID])
    tonies.stop()
    job = tonies._jobs[RUID]
    assert job.state == "done", job.error

    upload = teddycloud.upload
    assert upload["path"] == "/api/pcmUpload"
    assert len(upload["data"]) == upload["length"]
    boundary = upload["content_type"].split("boundary=")[1]
    parts = upload["data"].split(f"--{boundary}".encode())
    # the preamble, two parts and the closing --
    assert len(parts) == 4
    assert parts[1].endswith(b"\r\n\r\n" + b"\x01" * 12 + b"\r\n")
    assert parts[2].endswith(b"\r\n\r\n" + b"\x01" * 8 + b"\r\n")
    assert parts[3] == b"--\r\n"
    params = upload["params"]
    assert params["special"] == "library"
    assert params["path"] == "/music_assistant"
    assert int(params["audioId"]) < CUSTOM_AUDIO_ID_OFFSET
    assert params["name"] == f"{RUID}-{params['audioId']}.taf"

    source = f"lib://music_assistant/{params['name']}"
    assert ("POST", f"/content/json/set/{RUID}", None, {"source": source, "nocloud": "true"}) in (
        teddycloud.requests
    )
    assert tonies.titles_of({"source": source, "trackSeconds": [0, 5]}) == ["Song", "Intro"]
    # the titles also next to the TAF in TeddyCloud
    info = json.loads(teddycloud.files[f"/music_assistant/{RUID}-{params['audioId']}.json"])
    assert info["source"] == source
    assert info["audio_id"] == int(params["audioId"])
    assert [c["title"] for c in info["chapters"]] == ["Song", "Intro"]
    assert info["chapters"][0]["seconds"] == round(12 / 192000, 3)
    # the content written before goes, with its titles
    deleted = [r[3] for r in teddycloud.requests if r[1] == "/api/fileDelete"]
    assert deleted == ["music_assistant/old.taf", "music_assistant/old.json"]


async def test_save_refuses_content_changed_elsewhere(
    tonies: CreativeTonies, teddycloud: FakeTeddyCloud
) -> None:
    """A draft with chapters of content that was replaced elsewhere is not saved."""
    await tonies.get_tonies()
    await tonies.get_draft(RUID)
    tonies._drafts[RUID].dirty = True
    teddycloud.tags[0]["source"] = "lib://other.taf"
    await tonies.start()
    tonies._jobs[RUID] = job = creative.SaveJob(
        ruid=RUID, entries=list(tonies._drafts[RUID].entries), source=""
    )
    tonies._queue.put_nowait(job)
    await _finished(tonies, job)
    tonies.stop()
    assert job.state == "failed"
    assert not teddycloud.upload


async def test_chapter_cutter_takes_the_blocks_of_a_chapter(
    tonies: CreativeTonies, teddycloud: FakeTeddyCloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chapter is its blocks of the TAF, after the first block with the Opus headers."""
    await tonies.get_tonies()
    # a header with the pages 1 and 3, then four blocks of Ogg data
    proto = b"\x22\x02\x01\x03"
    header = (len(proto).to_bytes(4, "big") + proto).ljust(TAF_HEADER_SIZE, b"\x00")
    blocks = b"".join(bytes([n]) * TAF_HEADER_SIZE for n in range(4))
    teddycloud.read_content = AsyncMock(return_value=header + blocks)  # type: ignore[attr-defined]
    seen: list[bytes] = []

    async def fake_ffmpeg(audio_input: AsyncGenerator[bytes], **_: Any) -> AsyncGenerator[bytes]:
        seen.append(b"".join([chunk async for chunk in audio_input]))
        yield b"pcm"

    monkeypatch.setattr(creative, "get_ffmpeg_stream", fake_ffmpeg)
    cut = await tonies._chapter_cutter(tonies._tonie(RUID))
    assert [chunk async for chunk in cut(1)()] == [b"pcm"]
    assert [chunk async for chunk in cut(0)()] == [b"pcm"]
    block = [bytes([n]) * TAF_HEADER_SIZE for n in range(4)]
    assert seen == [block[0] + block[3], block[0] + block[1] + block[2]]


async def test_exactly_pads_and_cuts() -> None:
    """The audio of a part has the length the upload announced, cut or padded with silence."""

    async def chunks(*sizes: int) -> AsyncGenerator[bytes]:
        for size in sizes:
            yield b"\x07" * size

    assert b"".join([c async for c in _exactly(chunks(3, 3), 4)]) == b"\x07" * 4
    assert b"".join([c async for c in _exactly(chunks(3), 6)]) == b"\x07" * 3 + bytes(3)


async def test_audiobook_chapters_and_podcast_episodes(tonies: CreativeTonies) -> None:
    """An audiobook of the own files adds its chapters; an episode of a feed adds itself."""
    await tonies.get_tonies()
    book = Audiobook(
        item_id="b",
        provider="library",
        name="Book",
        duration=300,
        provider_mappings={_mapping("filesystem_local", OWN)},
    )
    book.metadata.chapters = [
        MediaItemChapter(position=1, name="Eins", start=0),
        MediaItemChapter(position=2, name="Zwei", start=120),
    ]
    episode = PodcastEpisode(
        item_id="e",
        provider="library",
        name="Folge 1",
        position=1,
        duration=90,
        podcast=ItemMapping(item_id="p", provider="library", name="Show"),
        provider_mappings={_mapping("podcastfeed", "podcastfeed--x")},
    )
    tonies.mass.music.get_item_by_uri = AsyncMock(side_effect=[book, episode])
    result = await tonies.add_to_draft([book.uri, episode.uri])
    new = [e for e in result["entries"] if e["type"] == "new"]
    assert [(e["title"], e["start"], e["length"], e["sub"]) for e in new] == [
        ("Eins", 0, 120, "Book"),
        ("Zwei", 120, 180, "Book"),
        ("Folge 1", None, None, "Show"),
    ]


async def test_streaming_audiobook_and_whole_podcast(tonies: CreativeTonies) -> None:
    """An audiobook of a streaming service is added, and a podcast asks for its episodes."""
    await tonies.get_tonies()
    book = Audiobook(
        item_id="b",
        provider="library",
        name="Book",
        provider_mappings={_mapping("audible", "audible--x")},
    )
    podcast = Podcast(
        item_id="p",
        provider="library",
        name="Show",
        provider_mappings={_mapping("podcastfeed", "podcastfeed--x")},
    )
    tonies.mass.music.get_item_by_uri = AsyncMock(return_value=book)
    assert (await tonies.add_to_draft([book.uri]))["added"] == 1
    tonies.mass.music.get_item_by_uri = AsyncMock(return_value=podcast)
    with pytest.raises(InvalidDataError) as raised:
        await tonies.add_to_draft([podcast.uri])
    assert raised.value.translation_key == "choose_episodes"


async def test_titles_come_from_the_json_next_to_the_taf(
    tonies: CreativeTonies, teddycloud: FakeTeddyCloud
) -> None:
    """The titles are read once from TeddyCloud, and forgotten when no tag plays the content."""
    teddycloud.files["/music_assistant/new.json"] = json.dumps(
        {"chapters": [{"title": "Eins", "seconds": 100}, {"title": "Zwei", "seconds": 150}]}
    ).encode()
    teddycloud.tags[0]["source"] = "lib://music_assistant/new.taf"
    tonies._titles = {"lib://music_assistant/old.taf": ["A"]}
    await tonies.get_tonies(refresh=True)
    assert tonies._titles == {"lib://music_assistant/new.taf": ["Eins", "Zwei"]}
    draft = await tonies.get_draft(RUID)
    assert [e["title"] for e in draft["entries"]] == ["Eins", "Zwei"]
    reads = len(teddycloud.requests)
    await tonies.get_tonies(refresh=True)
    assert not [r for r in teddycloud.requests[reads:] if r[1].startswith("/content/")]
    # content without a JSON shows its chapters by number
    teddycloud.tags[0]["source"] = "lib://music_assistant/other.taf"
    await tonies.get_tonies(refresh=True)
    assert tonies._titles == {"lib://music_assistant/other.taf": None}


async def test_window_skips_and_keeps() -> None:
    """The part of an audiobook a chapter plays: after `skip` bytes, `keep` bytes."""

    async def chunks() -> AsyncGenerator[bytes]:
        for n in range(4):
            yield bytes([n]) * 4

    assert b"".join([c async for c in _window(chunks(), 6, 4)]) == b"\x01\x01\x02\x02"
    assert b"".join([c async for c in _window(chunks(), 12, None)]) == b"\x03" * 4


async def test_catalog_search_adds_what_the_library_lacks() -> None:
    """A podcast search also lists the catalog's podcasts that are not in the library yet."""
    feed = "itunes_podcasts--x"
    in_library = Podcast(
        item_id="1",
        provider="library",
        name="Show A",
        provider_mappings={
            ProviderMapping(item_id="a", provider_domain="itunes_podcasts", provider_instance=feed)
        },
    )

    def catalog_podcast(item_id: str, instance: str = feed) -> Podcast:
        return Podcast(
            item_id=item_id,
            provider=instance,
            name=f"Show {item_id}",
            provider_mappings={
                ProviderMapping(
                    item_id=item_id,
                    provider_domain=instance.split("--", maxsplit=1)[0],
                    provider_instance=instance,
                )
            },
        )

    mass = Mock()
    mass.music.get_controller.return_value.library_items = AsyncMock(return_value=[in_library])
    mass.music.search = AsyncMock(
        return_value=SearchResults(
            podcasts=[catalog_podcast("a"), catalog_podcast("b"), catalog_podcast("c", "x--y")]
        )
    )
    library = Library(mass, ImageTokens())
    result = await library.list_items("podcast", "show", 0, [feed])
    assert [row["name"] for row in result["items"]] == ["Show A"]
    assert [row["uri"] for row in result["catalog"]] == [catalog_podcast("b").uri]
    mass.music.search.assert_awaited_once_with(
        "show", [MediaType.PODCAST], limit=25, providers=[feed]
    )
    # no search, or a later page: only the library
    assert "catalog" not in await library.list_items("podcast", None, 0, [feed])
    assert "catalog" not in await library.list_items("podcast", "show", 100, [feed])
    # albums are searched in the catalogs too
    await library.list_items("album", "show", 0, [feed])
    mass.music.search.assert_awaited_with("show", [MediaType.ALBUM], limit=25, providers=[feed])


async def test_music_sources_chosen_in_the_settings(
    tonies: CreativeTonies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sources chosen in the settings limit those the user may use; none chosen means all."""
    monkeypatch.setattr(
        creative,
        "playback_sources_for",
        lambda _mass, _user: SimpleNamespace(usable=["tidal--x", "spotify--x"]),
    )
    tonies.mass.get_providers = Mock(
        return_value=[
            SimpleNamespace(instance_id=instance_id)
            for instance_id in ("tidal--x", "spotify--x", "deezer--x")
        ]
    )
    assert tonies.music_sources() == ["tidal--x", "spotify--x"]
    tonies.provider.config.get_value = Mock(return_value=["spotify--x", "deezer--x"])
    assert tonies.music_sources() == ["spotify--x"]
