"""The errors of the page "Tonies" and their texts in the language of the page."""

from __future__ import annotations

from typing import Any

from music_assistant_models.errors import InvalidDataError, MusicAssistantError
from music_assistant_models.translations import TranslatableText

from .constants import OWNER


class DraftConflictError(InvalidDataError):
    """The page edited an outdated draft."""


def error(message: str, key: str, *args: str) -> MusicAssistantError:
    """
    Return an error with its text under `errors` in strings.json.

    :param message: The English text, for the log.
    :param key: The key of the text under `errors`.
    :param args: The values of the placeholders of the text.
    """
    return MusicAssistantError(
        message, translation_key=key, translation_args=list(args), translation_owner=OWNER
    )


def error_text(err: Exception) -> TranslatableText:
    """Return the text of an error for the page, in its language once serialized."""
    if isinstance(err, MusicAssistantError) and err.translation_key:
        return TranslatableText(
            key=f"errors.{err.translation_key}",
            fallback=str(err),
            owner=err.translation_owner,
            params=[str(arg) for arg in err.translation_args],
        )
    # an error of TeddyCloud or an unexpected one: its English text as detail
    return TranslatableText(
        key="errors.save_failed",
        fallback=str(err) or type(err).__name__,
        owner=OWNER,
        params=[str(err) or type(err).__name__],
    )


def plain(value: Any) -> Any:
    """Return a result for the page with each translatable text as text."""
    if isinstance(value, TranslatableText):
        return str(value)
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [plain(item) for item in value]
    return value
