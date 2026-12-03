"""Tests of MA Provider Sync, the Home Assistant app, with a stand-in for the Docker API."""

import importlib.util
import io
import json
import tarfile
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

from tests import REPOSITORY

if TYPE_CHECKING:
    import pytest

PROVIDERS_FOLDER = "/app/venv/lib/python3.13/site-packages/music_assistant/providers"


def _load_app() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "provider_sync", REPOSITORY / "ma_provider_sync" / "provider_sync.py"
    )
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


provider_sync = _load_app()


def _provider(folder: Path, domain: str, code: str = "") -> Path:
    path = folder / domain
    path.mkdir(parents=True)
    (path / "manifest.json").write_text(json.dumps({"domain": domain}), encoding="utf-8")
    (path / "__init__.py").write_text(code, encoding="utf-8")
    return path


class FakeDocker:
    """A Docker API with one running Music Assistant container, whose files live in a dict."""

    def __init__(self, version: str = "2.11.0") -> None:
        """
        Start with an empty providers folder.

        :param version: The version of Music Assistant in the container.
        """
        self.version = version
        self.container_id = "abc123"
        self.name = "app_d5369777_music_assistant"
        self.files: dict[str, bytes] = {}
        self.commands: list[list[str]] = []
        self.restarts = 0
        self.fail_merge = False

    def running_containers(self) -> list[dict[str, Any]]:
        """Return the Music Assistant container and one other."""
        return [{"Id": self.container_id, "Name": self.name}, {"Id": "x", "Name": "other"}]

    def run(self, container_id: str, command: list[str], timeout: float = 300) -> tuple[int, str]:
        """Answer the probe and carry out the removal of providers."""
        self.commands.append(command)
        if command[1:3] == ["-c", provider_sync.PROBE]:
            root = PROVIDERS_FOLDER.removesuffix("/providers")
            return 0, json.dumps({"version": self.version, "root": root}) + "\n"
        if command[1:3] == ["-c", provider_sync.REMOVE]:
            for name in command[4:]:
                prefix = f"{command[3]}/{name}/"
                self.files = {k: v for k, v in self.files.items() if not k.startswith(prefix)}
        if "def merge(" in command[2] and self.fail_merge:
            return 1, "merge failed"
        return 0, ""

    def read_file(self, container_id: str, path: str) -> bytes | None:
        """Return a file of the container."""
        return self.files.get(path)

    def unpack(self, container_id: str, folder: str, archive: bytes) -> None:
        """Add the files of the archive to the container."""
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            for member in tar:
                extracted = tar.extractfile(member)
                assert extracted
                self.files[f"{folder}/{member.name}"] = extracted.read()

    def restart(self, container_id: str) -> None:
        """Count the restart."""
        self.restarts += 1


def _options(local_folder: Path | None = None, **changes: Any) -> Any:
    values: dict[str, Any] = {
        "repository": "",
        "ref": "main",
        "providers": (),
        "update_interval_hours": 24,
        "ma_container": "",
        "local_folder": local_folder,
        "ignore_version": False,
    } | changes
    return provider_sync.Options(**values)


def _app(tmp_path: Path, docker: FakeDocker, **changes: Any) -> Any:
    instance = provider_sync.ProviderSync(
        _options(tmp_path / "local", **changes), docker, download=tmp_path / "download"
    )
    instance.refresh(0.0)
    return instance


def test_options_defaults(tmp_path: Path) -> None:
    """Empty options mean the main branch and no local folder."""
    path = tmp_path / "options.json"
    path.write_text(json.dumps({"repository": "a/b", "ref": "", "local_folder": ""}))
    options = provider_sync.Options.load(path)
    assert options.ref == "main"
    assert options.local_folder is None
    assert options.providers == ()


def test_collect_local_replaces_download(tmp_path: Path) -> None:
    """A provider of the local folder replaces the downloaded one of the same domain."""
    _provider(tmp_path / "download", "one")
    _provider(tmp_path / "download", "two")
    local = _provider(tmp_path / "local", "two")
    (tmp_path / "local" / "no_manifest").mkdir()
    sources = provider_sync.collect(tmp_path / "download", tmp_path / "local")
    assert sorted(sources) == ["one", "two"]
    assert sources["two"] == local


def test_fingerprint_ignores_caches(tmp_path: Path) -> None:
    """Bytecode caches do not count, a changed file does."""
    folder = _provider(tmp_path, "one", "x = 1\n")
    before = provider_sync.fingerprint({"one": folder})
    (folder / "__pycache__").mkdir()
    (folder / "__pycache__" / "x.pyc").write_bytes(b"cache")
    assert provider_sync.fingerprint({"one": folder}) == before
    (folder / "__init__.py").write_text("x = 2\n")
    assert provider_sync.fingerprint({"one": folder}) != before


def test_installs_and_restarts_once(tmp_path: Path) -> None:
    """The first pass installs, later passes find the state file and leave it alone."""
    _provider(tmp_path / "local", "one", "x = 1\n")
    docker = FakeDocker()
    instance = _app(tmp_path, docker)
    instance.reconcile()
    assert f"{PROVIDERS_FOLDER}/one/__init__.py" in docker.files
    merge = [c for c in docker.commands if "def merge(" in "".join(c)]
    assert len(merge) == 1
    assert merge[0][1] == "-c"
    assert merge[0][3:] == [PROVIDERS_FOLDER, "one"]
    state = json.loads(docker.files[f"{PROVIDERS_FOLDER}/{provider_sync.STATE_FILE}"])
    assert state == {"fingerprint": instance.wanted, "providers": ["one"]}
    assert docker.restarts == 1
    instance.reconcile()
    assert docker.restarts == 1


def test_failed_merge_is_not_recorded(tmp_path: Path) -> None:
    """When the texts cannot be merged, no state file is written and the next start tries again."""
    _provider(tmp_path / "local", "one")
    docker = FakeDocker()
    docker.fail_merge = True
    instance = _app(tmp_path, docker)
    instance.reconcile()
    instance.reconcile()
    assert f"{PROVIDERS_FOLDER}/one/manifest.json" in docker.files
    assert f"{PROVIDERS_FOLDER}/{provider_sync.STATE_FILE}" not in docker.files
    assert docker.restarts == 1
    docker.fail_merge = False
    _app(tmp_path, docker).reconcile()
    assert f"{PROVIDERS_FOLDER}/{provider_sync.STATE_FILE}" in docker.files
    assert docker.restarts == 2


def test_new_container_gets_providers_again(tmp_path: Path) -> None:
    """A container created anew holds no state file, so the providers are installed again."""
    _provider(tmp_path / "local", "one")
    docker = FakeDocker()
    instance = _app(tmp_path, docker)
    instance.reconcile()
    docker.container_id, docker.files = "def456", {}
    instance.reconcile()
    assert f"{PROVIDERS_FOLDER}/one/manifest.json" in docker.files
    assert docker.restarts == 2


def test_change_removes_dropped_provider(tmp_path: Path) -> None:
    """A provider gone from the sources is removed from the container on the next install."""
    _provider(tmp_path / "local", "one")
    two = _provider(tmp_path / "local", "two")
    docker = FakeDocker()
    instance = _app(tmp_path, docker)
    instance.reconcile()
    for path in two.iterdir():
        path.unlink()
    two.rmdir()
    instance.refresh(1.0)
    instance.reconcile()
    assert f"{PROVIDERS_FOLDER}/one/manifest.json" in docker.files
    assert not any("/two/" in path for path in docker.files)
    assert docker.restarts == 2


def test_old_version(tmp_path: Path) -> None:
    """Music Assistant before 2.11 gets nothing, and the app does not keep trying."""
    _provider(tmp_path / "local", "one")
    docker = FakeDocker(version="2.10.3")
    instance = _app(tmp_path, docker)
    instance.reconcile()
    instance.reconcile()
    assert docker.restarts == 0
    assert not docker.files


def test_old_version_ignored(tmp_path: Path) -> None:
    """With ignore_version the providers are installed into any version."""
    _provider(tmp_path / "local", "one")
    docker = FakeDocker(version="2.10.3")
    instance = _app(tmp_path, docker, ignore_version=True)
    instance.reconcile()
    assert docker.restarts == 1
    assert f"{PROVIDERS_FOLDER}/one/manifest.json" in docker.files


def test_named_container(tmp_path: Path) -> None:
    """The option ma_container picks a container by name instead of the regular app."""
    _provider(tmp_path / "local", "one")
    docker = FakeDocker()
    instance = _app(tmp_path, docker, ma_container="other")
    assert instance.find_container()["Id"] == "x"


def test_download_keeps_selected_providers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the selected folders of providers/ with a manifest are kept from the download."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name in (
            "repo-main/README.md",
            "repo-main/providers/one/manifest.json",
            "repo-main/providers/one/sub/file.py",
            "repo-main/providers/two/manifest.json",
            "repo-main/providers/notes/readme.txt",
        ):
            info = tarfile.TarInfo(name)
            info.size = 2
            tar.addfile(info, io.BytesIO(b"{}"))
    buffer.seek(0)
    requested: list[str] = []

    def urlopen(request: Any, **_: Any) -> io.BytesIO:
        requested.append(request.full_url)
        return buffer

    monkeypatch.setattr(provider_sync.urllib.request, "urlopen", urlopen)
    target = tmp_path / "download"
    provider_sync.download_repository("owner/repo", "v1.0", ("one", "three"), target)
    assert requested == ["https://codeload.github.com/owner/repo/tar.gz/v1.0"]
    assert sorted(str(p.relative_to(target)) for p in target.rglob("*")) == [
        "one",
        "one/manifest.json",
        "one/sub",
        "one/sub/file.py",
    ]


def test_parse_version() -> None:
    """Development builds count as their release."""
    assert provider_sync.parse_version("2.11.0.dev2026120303") == (2, 11)
    assert provider_sync.parse_version("unknown") is None


def test_log_tells_what_happened(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """The log names what was installed, and once that a container is up to date."""
    _provider(tmp_path / "local", "one")
    docker = FakeDocker()
    caplog.set_level("INFO")
    _app(tmp_path, docker).reconcile()
    assert f"Installed one into {PROVIDERS_FOLDER}" in caplog.text
    assert "Merged the texts of the providers" in caplog.text
    caplog.clear()
    later = _app(tmp_path, docker)
    later.reconcile()
    later.reconcile()
    assert caplog.text.count("has the current providers: one") == 1
