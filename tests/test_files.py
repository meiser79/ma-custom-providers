"""Checks of the provider's files that need no server; the catalog refuses a release that fails them."""

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

import pytest
from music_assistant_models.provider import ProviderManifest

from music_assistant import providers
from tests import DOMAINS, PROVIDERS, REPOSITORY

# a package name with optional extras and version specifiers, as the server installs them
REQUIREMENT = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9._, -]+\])?"
    r"(\s*(==|>=|<=|~=|!=|<|>)\s*[A-Za-z0-9.*+!_-]+"
    r"(\s*,\s*(==|>=|<=|~=|!=|<|>)\s*[A-Za-z0-9.*+!_-]+)*)?"
)
MAX_ICON_BYTES = 5 * 1024
SERVER_TRANSLATIONS = Path(providers.__file__).parents[1] / "translations"
SVG = "{http://www.w3.org/2000/svg}"
ICONS = ("icon.svg", "icon_dark.svg", "icon_monochrome.svg")

each_provider = pytest.mark.parametrize("domain", DOMAINS)


def test_providers_found() -> None:
    """The repository holds its providers in providers/<domain>, nowhere else."""
    assert DOMAINS, "no provider in providers/"
    for folder in (REPOSITORY / "provider", *(REPOSITORY / domain for domain in DOMAINS)):
        assert not (folder / "manifest.json").is_file(), f"a provider outside providers/: {folder}"


def test_ci_checks_each_provider() -> None:
    """The catalog checks in ci.yml run for every provider folder."""
    ci = (REPOSITORY / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    for domain in DOMAINS:
        assert f"- providers/{domain}\n" in ci, f"ci.yml does not check providers/{domain}"


@each_provider
def test_folder_named_after_domain(domain: str) -> None:
    """The folder of a provider is named after the domain in its manifest."""
    assert _manifest(domain)["domain"] == domain


@each_provider
def test_domain_is_free(domain: str) -> None:
    """The server has no provider of its own with this domain."""
    builtin = Path(providers.__file__).parent / domain
    assert not builtin.exists(), f"the server already has a provider named {domain}"


@each_provider
async def test_manifest_is_valid(domain: str) -> None:
    """The manifest is plain JSON that the server parses."""
    manifest = await ProviderManifest.parse(str(PROVIDERS / domain / "manifest.json"))
    assert manifest.name.strip()
    assert manifest.description.strip()
    assert manifest.codeowners
    assert manifest.documentation


@each_provider
def test_requirements_are_package_names(domain: str) -> None:
    """Each requirement is a package name with version specifiers: no URL, marker or option."""
    for requirement in _manifest(domain).get("requirements", []):
        assert requirement.isprintable(), requirement
        assert REQUIREMENT.fullmatch(requirement), requirement


@each_provider
def test_texts_are_valid(domain: str) -> None:
    """The texts are plain JSON, translated only into languages the server has."""
    folder = PROVIDERS / domain
    texts = _keys(_read_json(folder / "strings.json"))
    # strings.json holds the English texts; the server ignores a translations/en.json
    languages = {path.stem for path in SERVER_TRANSLATIONS.glob("*.json")} - {"en"}
    for path in (folder / "translations").glob("*.json"):
        assert path.stem in languages, f"the server has no translations into {path.stem}"
        extra = _keys(_read_json(path)) - texts
        assert not extra, f"{path.name} has texts that strings.json does not have: {extra}"


@pytest.mark.parametrize("icon", ICONS)
@each_provider
def test_icon_only_draws(domain: str, icon: str) -> None:
    """The icons are small SVGs without scripts, event handlers or references out of the file."""
    # a first check; the catalog checks the icon in full, see the README
    path = PROVIDERS / domain / icon
    if not path.exists():
        pytest.skip(f"the provider has no {icon}")
    content = path.read_text(encoding="utf-8")
    assert len(content.encode()) <= MAX_ICON_BYTES, f"{icon} is larger than 5 KB"
    assert "<!" not in content.replace("<!--", ""), f"{icon} holds a declaration"
    root = ET.fromstring(content)  # noqa: S314 - declarations are refused above
    assert root.tag == f"{SVG}svg"
    for element in root.iter():
        assert element.tag.startswith(SVG), f"{element.tag} is not an SVG element"
        assert element.tag.removeprefix(SVG) not in {"script", "foreignObject", "a", "animate"}
        for key, value in element.attrib.items():
            assert not key.lower().startswith("on"), f"event handler {key}"
            targets = [*re.findall(r"url\(\s*['\"]?([^'\")]*)", value)]
            if key.endswith("href"):
                targets.append(value)
            assert all(target.startswith("#") for target in targets), f"{key} refers out"


def _manifest(domain: str) -> dict[str, Any]:
    """Return the content of the manifest of a provider."""
    manifest = _read_json(PROVIDERS / domain / "manifest.json")
    assert isinstance(manifest, dict)
    return manifest


def _keys(texts: Any, prefix: str = "") -> set[str]:
    """Return the keys of nested texts, joined with dots."""
    if not isinstance(texts, dict):
        return {prefix}
    return {key for name, value in texts.items() for key in _keys(value, f"{prefix}{name}.")}


def _read_json(path: Path) -> Any:
    """Return the content of a JSON file, refusing NaN, Infinity and a key that appears twice."""

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        keys = [key for key, _ in items]
        assert len(keys) == len(set(keys)), f"{path.name} has a key twice"
        return dict(items)

    def constant(value: str) -> None:
        msg = f"{path.name} holds {value}"
        raise AssertionError(msg)

    return json.loads(
        path.read_text(encoding="utf-8"), object_pairs_hook=pairs, parse_constant=constant
    )


def test_web_sources_are_not_installed() -> None:
    """The GitHub archive a server installs from leaves out the source of the VIDAA web UI."""
    git = shutil.which("git")
    assert git is not None
    attributes = subprocess.run(  # noqa: S603 - a fixed command
        [git, "check-attr", "export-ignore", "providers/vidaa_sendspin/web/build.mjs"],
        cwd=REPOSITORY,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert attributes.strip().endswith("export-ignore: set")
