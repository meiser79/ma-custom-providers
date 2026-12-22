"""
The page "Tonies": its files, its images and the small JSON API it talks to.

The server serves the page sandboxed under a secret address bound to the user who opened it,
and runs every request of it as that user. The app shows it in a frame that only runs inline
scripts and styles, so the page is one document with its script and style put in. The page only
talks to its own address: ``api/...`` for the commands, ``img/<token>`` for images, which it
fetches and shows as ``blob:`` addresses.
"""

from __future__ import annotations

import asyncio
import json
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from aiohttp import web
from music_assistant_models.errors import MediaNotFoundError, MusicAssistantError
from music_assistant_models.translations import TRANSLATION_RESOLVER

from music_assistant.helpers.json import json_dumps, json_loads

from .constants import DOMAIN
from .errors import DraftConflictError, error_text, plain

if TYPE_CHECKING:
    from collections.abc import Mapping

    from .creative import CreativeTonies

WEB_DIR: Final = Path(__file__).parent / "web"
# where index.html takes in the style and the script
STYLE_LINK: Final = '<link rel="stylesheet" href="style.css">'
SCRIPT_TAG: Final = '<script src="app.js"></script>'
IMAGE_TYPES: Final = {b"\x89PNG": "image/png", b"\xff\xd8": "image/jpeg", b"RIFF": "image/webp"}
THUMB_SIZE: Final = 160
# the texts of the page, under page_texts in strings.json
TEXTS_PREFIX: Final = f"provider.{DOMAIN}.page_texts."


class BadRequest(Exception):
    """A request of the page that misses or mistypes a value."""


class PageServer:
    """Answers the requests of the page of one provider instance."""

    def __init__(self, tonies: CreativeTonies) -> None:
        """
        Initialize the page server.

        :param tonies: The tonies of the provider instance whose page this is.
        """
        self.provider = tonies
        self.mass = tonies.mass
        self._text_keys: list[str] | None = None
        self._document: bytes | None = None

    async def handle(self, request: web.Request, path: str) -> web.StreamResponse:
        """
        Answer a request of the page.

        :param request: The request.
        :param path: The path below the address of the page.
        """
        if path == "":
            if self._document is None:
                self._document = await asyncio.to_thread(_document)
            return web.Response(body=self._document, content_type="text/html", charset="utf-8")
        if path.startswith("img/"):
            return await self._image(path.removeprefix("img/"))
        if not path.startswith("api/"):
            raise web.HTTPNotFound
        locale = _locale(request)
        await self.mass.translations.ensure_locale_loaded(locale)
        resolver = TRANSLATION_RESOLVER.set(
            partial(self.mass.translations.get_translation, locale=locale)
        )
        try:
            return await self._answer(request, path.removeprefix("api/"), locale)
        finally:
            TRANSLATION_RESOLVER.reset(resolver)

    async def _answer(self, request: web.Request, name: str, locale: str | None) -> web.Response:
        """Run a command of the page and answer with its result or its error."""
        try:
            if request.method == "GET":
                result = await self._query(name, request.query, locale)
            elif request.method == "POST":
                result = await self._change(name, await _body(request))
            else:
                raise web.HTTPMethodNotAllowed(request.method, ["GET", "POST"])
        except BadRequest as err:
            return _json({"error": f"Bad request: {err}"}, status=400)
        except MusicAssistantError as err:
            status = 409 if isinstance(err, DraftConflictError) else 400
            if isinstance(err, MediaNotFoundError):
                status = 404
            answer = {"error": str(error_text(err)), "conflict": status == 409}
            return _json(answer, status=status)
        return _json(plain(result))

    async def _query(self, name: str, query: Mapping[str, str], locale: str | None) -> Any:
        """Answer a command of the page that changes nothing."""
        provider = self.provider
        if name == "tonies":
            return await provider.get_tonies(refresh=query.get("refresh") == "1")
        if name == "draft":
            return await provider.get_draft(_text(query, "tonie"))
        if name == "library":
            return await provider.library.list_items(
                query.get("kind", "album"),
                query.get("q"),
                _number(query.get("offset", "0")),
                provider.music_sources(),
            )
        if name == "children":
            return await provider.library.list_children(
                _text(query, "uri"), provider.music_sources()
            )
        if name == "wait":
            return {"seen": await provider.wait_for_change(_number(query.get("seen", "0")))}
        if name == "texts":
            return await self._texts(locale)
        raise web.HTTPNotFound

    async def _change(self, name: str, body: dict[str, Any]) -> Any:
        """Run a command of the page that changes the draft of a tonie."""
        provider = self.provider
        tonie = _text(body, "tonie")
        if name == "draft/update":
            entries, version, tempo = body.get("entries"), body.get("version"), body.get("tempo")
            if not isinstance(entries, list) or not isinstance(version, int):
                raise BadRequest("entries and version")
            if tempo is not None and not isinstance(tempo, int | float):
                raise BadRequest("tempo")
            return await provider.update_draft(tonie, version, entries, tempo)
        if name == "draft/add":
            uris = body.get("uris")
            if not isinstance(uris, list) or not all(isinstance(uri, str) for uri in uris):
                raise BadRequest("uris")
            return await provider.add_to_draft(uris, tonie)
        if name == "draft/discard":
            return await provider.discard_draft(tonie)
        if name == "save":
            return await provider.save_draft(tonie)
        raise web.HTTPNotFound

    async def _texts(self, locale: str | None) -> dict[str, str]:
        """Return the texts of the page in the language of the browser."""
        if self._text_keys is None:
            strings = await asyncio.to_thread(
                (Path(__file__).parent / "strings.json").read_text, encoding="utf-8"
            )
            self._text_keys = list(_flatten(json.loads(strings).get("page_texts", {})))
        texts = {}
        for key in self._text_keys:
            value = self.mass.translations.get_translation(TEXTS_PREFIX + key, locale)
            if value is not None:
                texts[key] = value
        return texts

    async def _image(self, token: str) -> web.Response:
        """Return the thumb of an image the page got a token for."""
        if (image := self.provider.images.resolve(token)) is None:
            raise web.HTTPNotFound
        path, image_provider = image
        try:
            data = await self.mass.metadata.get_thumbnail(path, image_provider, size=THUMB_SIZE)
        except MusicAssistantError as err:
            raise web.HTTPNotFound from err
        if not isinstance(data, bytes):
            raise web.HTTPNotFound
        content_type = next(
            (kind for magic, kind in IMAGE_TYPES.items() if data.startswith(magic)), "image/jpeg"
        )
        return web.Response(
            body=data, content_type=content_type, headers={"Cache-Control": "max-age=86400"}
        )


async def _body(request: web.Request) -> dict[str, Any]:
    """Return the JSON object a request of the page posts as text (no CORS preflight)."""
    try:
        body = json_loads(await request.text())
    except ValueError as err:
        raise BadRequest("no JSON") from err
    if not isinstance(body, dict):
        raise BadRequest("no JSON object")
    return body


def _document() -> bytes:
    """Return the page as one document, with its style and its script put in."""
    page = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    style = (WEB_DIR / "style.css").read_text(encoding="utf-8")
    script = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    if "</" in style or "</script" in script.lower():
        msg = "the style or the script of the page closes its tag"
        raise RuntimeError(msg)
    page = page.replace(STYLE_LINK, f"<style>\n{style}</style>")
    page = page.replace(SCRIPT_TAG, f"<script>\n{script}</script>")
    return page.encode()


def _locale(request: web.Request) -> str | None:
    """
    Return the language of the page, such as "de_DE".

    The page sends the language of the browser as ``lang``, as the app does not pass on the
    headers of the browser; without it the first language of ``Accept-Language`` counts.
    """
    header = request.query.get("lang") or request.headers.get("Accept-Language") or ""
    first = header.split(",", 1)[0].split(";", 1)[0].strip()
    if not first or first == "*" or not first.replace("-", "").isalnum():
        return None
    return first.replace("-", "_")


def _text(values: Any, key: str) -> str:
    """Return a text value of a request, refusing one that is missing."""
    value = values.get(key)
    if not isinstance(value, str) or not value:
        raise BadRequest(key)
    return value


def _number(value: str) -> int:
    """Return a whole number of a query, refusing anything else."""
    try:
        number = int(value)
    except ValueError as err:
        raise BadRequest(value) from err
    if number < 0:
        raise BadRequest(value)
    return number


def _flatten(texts: dict[str, Any], prefix: str = "") -> list[str]:
    """Return the keys of nested texts, joined with dots."""
    keys = []
    for name, value in texts.items():
        if isinstance(value, dict):
            keys += _flatten(value, f"{prefix}{name}.")
        else:
            keys.append(f"{prefix}{name}")
    return keys


def _json(data: Any, status: int = 200) -> web.Response:
    return web.Response(text=json_dumps(data), status=status, content_type="application/json")
