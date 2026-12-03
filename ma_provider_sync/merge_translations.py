"""
Merge the texts of providers into Music Assistant's translations/<lang>.json files.

A provider in Music Assistant's own providers folder is a core provider, whose texts Music
Assistant only reads from the flat translations/<lang>.json files it ships. A provider's
strings.json is merged into en.json, and each of its translations/<lang>.json files (same
nested layout as strings.json) into the matching translations/<lang>.json. Runs inside the
Music Assistant container, with its Python:

    python3 -c "$(cat merge_translations.py)" <providers_dir> <provider> [<provider> ...]
"""

import json
import re
import sys
from pathlib import Path
from typing import Any

REFERENCE_PATTERN = re.compile(r"^\[%key:(.+)%\]$")


def flatten(data: dict[str, Any], prefix: str, out: dict[str, str]) -> None:
    """
    Add the texts of a nested strings file to out, by their flat key.

    :param data: The nested texts.
    :param prefix: The flat key of data.
    :param out: The flat texts, by key.
    """
    for key, value in data.items():
        full_key = f"{prefix}{key}"
        if isinstance(value, dict):
            flatten(value, f"{full_key}.", out)
        elif isinstance(value, str) and not REFERENCE_PATTERN.match(value):
            # reference values are resolved at runtime via the owner -> common fallback
            out[full_key] = value


def merge(catalog_file: Path, sources: list[tuple[str, Path]]) -> None:
    """
    Replace the texts of each (provider, source file) pair in one catalog file.

    :param catalog_file: A translations/<lang>.json file of Music Assistant.
    :param sources: The provider and the file with its texts in that language.
    """
    catalog: dict[str, str] = json.loads(catalog_file.read_text(encoding="utf-8"))
    for provider, source_file in sources:
        prefix = f"provider.{provider}."
        strings = json.loads(source_file.read_text(encoding="utf-8"))
        # drop stale keys of this provider before adding the current ones
        catalog = {k: v for k, v in catalog.items() if not k.startswith(prefix)}
        added: dict[str, str] = {}
        flatten(strings, prefix, added)
        catalog.update(added)
        sys.stdout.write(f"merged {len(added)} strings for {provider} into {catalog_file.name}\n")
    catalog_file.write_text(
        json.dumps(dict(sorted(catalog.items())), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def main(providers_dir: Path, providers: list[str]) -> None:
    """
    Merge the texts of the given providers.

    :param providers_dir: The providers folder of Music Assistant.
    :param providers: The domains of the providers.
    """
    translations_dir = providers_dir.parent / "translations"
    # catalog file name -> [(provider, source file)]
    sources: dict[str, list[tuple[str, Path]]] = {}
    for provider in providers:
        provider_dir = providers_dir / provider
        strings_file = provider_dir / "strings.json"
        if strings_file.is_file():
            sources.setdefault("en.json", []).append((provider, strings_file))
        provider_translations = provider_dir / "translations"
        if provider_translations.is_dir():
            for source_file in sorted(provider_translations.glob("*.json")):
                # the English source is strings.json
                if source_file.name != "en.json":
                    sources.setdefault(source_file.name, []).append((provider, source_file))

    for name, pairs in sources.items():
        catalog_file = translations_dir / name
        if not catalog_file.is_file():
            # Music Assistant only offers the languages it ships a catalog for
            sys.stdout.write(f"skipped {name}: Music Assistant has no translations/{name}\n")
            continue
        merge(catalog_file, pairs)


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2:])
