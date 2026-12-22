"""
The library as the page "Tonies" shows it: what the music sources the user may use hold.

The page runs sandboxed and can not use the API of the app, so the provider lists the library
for it. Every list is limited to the music sources the user may use; inside an album, artist,
playlist or podcast only the items of those sources are shown.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections import OrderedDict
from typing import TYPE_CHECKING, Any

from music_assistant_models.enums import MediaType
from music_assistant_models.errors import MusicAssistantError
from music_assistant_models.media_items import (
    Album,
    Artist,
    Audiobook,
    Playlist,
    Podcast,
    PodcastEpisode,
    Track,
)

if TYPE_CHECKING:
    from music_assistant_models.media_items import MediaItemType

    from music_assistant.mass import MusicAssistant

# the kinds of the library panel, by the name the page uses
KINDS = {
    "album": MediaType.ALBUM,
    "playlist": MediaType.PLAYLIST,
    "artist": MediaType.ARTIST,
    "track": MediaType.TRACK,
    "audiobook": MediaType.AUDIOBOOK,
    "podcast": MediaType.PODCAST,
}
PAGE_SIZE = 100
# the field of the search results for each kind
SEARCH_RESULTS = {
    MediaType.ALBUM: "albums",
    MediaType.PLAYLIST: "playlists",
    MediaType.ARTIST: "artists",
    MediaType.TRACK: "tracks",
    MediaType.AUDIOBOOK: "audiobooks",
    MediaType.PODCAST: "podcasts",
}
# the most catalog results of one search, per source
CATALOG_LIMIT = 25
# what is inside an album, artist or playlist is shown up to this many items
MAX_CHILDREN = 1000
MAX_IMAGE_TOKENS = 5000


class ImageTokens:
    """
    Short random tokens for the images the page shows.

    The page can only ask for images by these tokens, so it can not make the server read a path
    or address it likes.
    """

    def __init__(self) -> None:
        """Initialize an empty token store."""
        self._tokens: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._by_image: dict[tuple[str, str], str] = {}

    def token(self, path: str, provider: str) -> str:
        """
        Return the token of an image, the same one each time.

        :param path: The path or address of the image.
        :param provider: The provider that can read the image ("http" for an address).
        """
        key = (path, provider)
        if (token := self._by_image.get(key)) is not None:
            self._tokens.move_to_end(token)
            return token
        token = secrets.token_urlsafe(9)
        self._tokens[token] = key
        self._by_image[key] = token
        while len(self._tokens) > MAX_IMAGE_TOKENS:
            _, old = self._tokens.popitem(last=False)
            self._by_image.pop(old, None)
        return token

    def item_token(self, item: MediaItemType) -> str | None:
        """Return the token of the thumb of a media item, None when it has none."""
        image = getattr(item, "image", None)
        return None if image is None else self.token(image.path, image.provider)

    def resolve(self, token: str) -> tuple[str, str] | None:
        """Return the path and provider of the image of a token."""
        return self._tokens.get(token)


class Library:
    """Lists the library for the page, and searches the catalogs of the music sources."""

    def __init__(self, mass: MusicAssistant, images: ImageTokens) -> None:
        """
        Initialize the library listing.

        :param mass: The Music Assistant server.
        :param images: The tokens the images are shown by.
        """
        self.mass = mass
        self.images = images

    async def list_items(
        self, kind: str, search: str | None, offset: int, sources: list[str]
    ) -> dict[str, Any]:
        """
        Return a page of the library items of a kind that the music sources have.

        A search also lists, on its first page, what the catalogs of the sources find beyond the
        library.

        :param kind: album, playlist, artist, track, audiobook or podcast.
        :param search: Only items matching this text, when given.
        :param offset: The number of items to skip.
        :param sources: The music sources the user may use.
        """
        if not sources:
            return {"items": [], "more": False}
        media_type = KINDS.get(kind, MediaType.ALBUM)
        controller = self.mass.music.get_controller(media_type)
        items = await controller.library_items(
            search=search or None, limit=PAGE_SIZE + 1, offset=offset, provider=sources
        )
        result: dict[str, Any] = {
            "items": [self._row(item) for item in items[:PAGE_SIZE]],
            "more": len(items) > PAGE_SIZE,
        }
        if search and offset == 0:
            result["catalog"] = await self._search_catalogs(search, media_type, sources, items)
        return result

    async def _search_catalogs(
        self, search: str, media_type: MediaType, sources: list[str], library: list[Any]
    ) -> list[dict[str, Any]]:
        """
        Return the items the catalogs of the sources find that are not in the library yet.

        Such as an album of a streaming service or a podcast that was never added to the library.

        :param search: The text searched for.
        :param media_type: The kind searched for.
        :param sources: The sources searched, those the user may use.
        :param library: The library items the search found, which are left out.
        """
        try:
            found = await self.mass.music.search(
                search, [media_type], limit=CATALOG_LIMIT, providers=sources
            )
        except MusicAssistantError as err:
            logging.getLogger(__name__).warning("Searching the catalogs failed: %s", err)
            return []
        known = {
            (mapping.provider_instance, mapping.item_id)
            for item in library
            for mapping in item.provider_mappings
        }
        items = getattr(found, SEARCH_RESULTS[media_type])
        rows = []
        for item in items:
            if not isinstance(item, Album | Artist | Playlist | Track | Audiobook | Podcast):
                continue
            mappings = {(m.provider_instance, m.item_id) for m in item.provider_mappings}
            mappings.add((item.provider, item.item_id))
            if item.provider == "library" or mappings & known:
                continue
            if _is_own(item, sources):
                rows.append(self._row(item))
        return rows

    async def list_children(self, uri: str, sources: list[str]) -> dict[str, Any]:
        """
        Return the items of an album, playlist, artist or podcast that the sources have.

        Items no music source of the user has are left out.

        :param uri: The album, playlist, artist or podcast.
        :param sources: The music sources the user may use.
        """
        item = await self.mass.music.get_item_by_uri(uri)
        children: list[Any]
        if isinstance(item, Artist):
            children = await self.mass.music.artists.albums(
                item.item_id, item.provider, limit=MAX_CHILDREN
            )
        elif isinstance(item, Album | Playlist):
            children = await self.mass.player_queues.get_tracks_for_playback(item)
        elif isinstance(item, Podcast):
            children = await self.mass.music.podcasts.episodes(
                item.item_id, item.provider, limit=MAX_CHILDREN
            )
        else:
            children = []
        rows: list[dict[str, Any]] = []
        for index, child in enumerate(children):
            if index % PAGE_SIZE == 0:
                # a playlist can be long
                await asyncio.sleep(0)
            if len(rows) >= MAX_CHILDREN:
                break
            if _is_own(child, sources):
                rows.append(self._row(child))
        return {"name": item.name, "items": rows}

    def _row(self, item: MediaItemType) -> dict[str, Any]:
        """Return a media item as a row of the library panel."""
        sub = ""
        if isinstance(item, Track | Album):
            sub = item.artist_str
        if isinstance(item, Album) and item.year:
            sub = f"{sub} · {item.year}" if sub else str(item.year)
        if isinstance(item, Playlist) and item.owner:
            sub = item.owner
        if isinstance(item, Audiobook):
            sub = ", ".join(str(getattr(a, "name", a)) for a in item.authors)
        if isinstance(item, Podcast) and item.publisher:
            sub = item.publisher
        if isinstance(item, PodcastEpisode):
            sub = item.podcast.name
        return {
            "uri": item.uri,
            "kind": item.media_type.value,
            "name": item.name,
            "sub": sub,
            "seconds": (item.duration or 0)
            if isinstance(item, Track | Audiobook | PodcastEpisode)
            else 0,
            "image": self.images.item_token(item),
        }


def _is_own(item: Any, sources: list[str]) -> bool:
    """Return whether one of the user's music sources has the item, so it can go on a tonie."""
    return any(
        mapping.available and mapping.provider_instance in sources
        for mapping in getattr(item, "provider_mappings", ())
    )
