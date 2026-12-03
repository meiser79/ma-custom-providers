"""
Keep the providers of a GitHub repository and of a local folder installed in Music Assistant.

Runs as a Home Assistant app that may use the Docker API. Music Assistant loads every folder of
its own providers folder, but the Supervisor creates its container anew from the image on each
update, which loses them. The app reconciles: it writes a state file next to the providers
it installs, and whenever Docker starts a container, and once a minute, it compares that file
with the providers it should install. When they differ, or the file is gone, it installs them
and restarts Music Assistant.

When a provider it installed is no longer wanted, it has the Supervisor restart the Music
Assistant app instead, which creates the container anew from the image: that brings back a
built-in provider the app had replaced, and the original texts. Only Music Assistant running as
a Home Assistant app is supported.

Runs on the Python of the app's Alpine image, so it keeps to Python 3.12.
"""

import hashlib
import http.client
import io
import json
import logging
import os
import queue
import re
import shutil
import signal
import socket
import tarfile
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger("provider_sync")

DATA = Path("/data")
DOWNLOAD = DATA / "repository"
STATE_FILE = ".provider_sync.json"
MERGE_SCRIPT = Path(__file__).with_name("merge_translations.py")
MA_PYTHON = "/app/venv/bin/python3"
# the container of the regular Music Assistant app; the dev app's name ends differently
MA_CONTAINER = re.compile(r"^(?:app|addon)_[0-9a-f]{8}_music_assistant$")
# the container of any app, named after the app's slug
APP_CONTAINER = re.compile(r"^(?:app|addon)_([0-9a-z_]+)$")
SUPERVISOR_URL = "http://supervisor"
DOMAIN = re.compile(r"^[a-z0-9_]+$")
SKIPPED_PARTS = {"__pycache__", ".git", ".mypy_cache", ".ruff_cache", ".pytest_cache"}
TICK_SECONDS = 60
DOWNLOAD_RETRY_SECONDS = 300

# Ask the Python of Music Assistant for its version and folders, without importing the server.
PROBE = """
import importlib.metadata, importlib.util, json
root = importlib.util.find_spec("music_assistant").submodule_search_locations[0]
print(json.dumps({"version": importlib.metadata.version("music-assistant"), "root": root}))
"""
REMOVE = """
import shutil, sys
from pathlib import Path
for name in sys.argv[2:]:
    shutil.rmtree(Path(sys.argv[1], name), ignore_errors=True)
"""


@dataclass(frozen=True)
class Options:
    """The options of the app, from its configuration tab."""

    repository: str
    ref: str
    providers: tuple[str, ...]
    update_interval_hours: int
    ma_container: str
    local_folder: Path | None

    @classmethod
    def load(cls, path: Path) -> "Options":
        """
        Read the options the Supervisor wrote.

        :param path: The options.json file.
        """
        raw: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        local = (raw.get("local_folder") or "").strip()
        return cls(
            repository=(raw.get("repository") or "").strip(),
            ref=(raw.get("ref") or "").strip() or "main",
            providers=tuple(raw.get("providers") or ()),
            update_interval_hours=int(raw.get("update_interval_hours") or 0),
            ma_container=(raw.get("ma_container") or "").strip(),
            local_folder=Path(local) if local else None,
        )


class DockerError(Exception):
    """The Docker API answered with an error."""

    def __init__(self, status: int, message: str) -> None:
        """
        Keep the status of the answer.

        :param status: The HTTP status.
        :param message: The message of the Docker API.
        """
        super().__init__(f"Docker API {status}: {message}")
        self.status = status


class _UnixConnection(http.client.HTTPConnection):
    """An HTTP connection over the socket of the Docker daemon."""

    def __init__(self, socket_path: str, timeout: float | None) -> None:
        super().__init__("docker", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


class Docker:
    """The few calls of the Docker Engine API the app needs."""

    def __init__(self, socket_path: str) -> None:
        """
        Use the Docker daemon at a socket.

        :param socket_path: The path of the socket.
        """
        self.socket_path = socket_path

    def _send(  # noqa: PLR0913
        self,
        method: str,
        path: str,
        *,
        payload: object = None,
        body: bytes | None = None,
        content_type: str = "application/json",
        timeout: float | None = 60,
    ) -> http.client.HTTPResponse:
        connection = _UnixConnection(self.socket_path, timeout)
        if payload is not None:
            body = json.dumps(payload).encode()
        headers = {"Content-Type": content_type, "Connection": "close"}
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        if response.status >= 300:
            text = response.read().decode(errors="replace")
            try:
                message = json.loads(text).get("message", text)
            except ValueError:
                message = text
            raise DockerError(response.status, message.strip())
        return response

    def call(self, method: str, path: str, **kwargs: Any) -> bytes:
        """
        Send a request and return the body of the answer.

        :param method: The HTTP method.
        :param path: The path with the query.
        """
        return self._send(method, path, **kwargs).read()

    def ping(self) -> bool:
        """Tell whether the Docker API answers."""
        try:
            return self.call("GET", "/_ping") == b"OK"
        except (OSError, DockerError):
            return False

    def running_containers(self) -> list[dict[str, Any]]:
        """Return the running containers, each with its name without the leading slash."""
        containers: list[dict[str, Any]] = json.loads(self.call("GET", "/containers/json"))
        for container in containers:
            container["Name"] = container["Names"][0].lstrip("/")
        return containers

    def run(self, container_id: str, command: list[str], timeout: float = 300) -> tuple[int, str]:
        """
        Run a command in a container.

        :param container_id: The container.
        :param command: The program and its arguments.
        :param timeout: How long the command may take, in seconds.
        :return: Its exit code and output.
        """
        created = json.loads(
            self.call(
                "POST",
                f"/containers/{container_id}/exec",
                payload={
                    "Cmd": command,
                    "Env": ["PYTHON_COLORS=0", "NO_COLOR=1"],
                    "AttachStdout": True,
                    "AttachStderr": True,
                    "Tty": True,
                },
            )
        )
        output = self.call(
            "POST",
            f"/exec/{created['Id']}/start",
            payload={"Detach": False, "Tty": True},
            timeout=timeout,
        )
        details = json.loads(self.call("GET", f"/exec/{created['Id']}/json"))
        return int(details.get("ExitCode") or 0), output.decode(errors="replace").replace("\r", "")

    def read_file(self, container_id: str, path: str) -> bytes | None:
        """
        Return the content of a file in a container, or None when there is none.

        :param container_id: The container.
        :param path: The absolute path of the file.
        """
        query = urllib.parse.urlencode({"path": path})
        try:
            archive = self.call("GET", f"/containers/{container_id}/archive?{query}")
        except DockerError as err:
            if err.status == 404:
                return None
            raise
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            member = tar.next()
            extracted = tar.extractfile(member) if member and member.isfile() else None
            return extracted.read() if extracted else None

    def unpack(self, container_id: str, folder: str, archive: bytes) -> None:
        """
        Unpack a tar archive into a folder of a container.

        :param container_id: The container.
        :param folder: The folder, which must exist.
        :param archive: The uncompressed tar archive.
        """
        query = urllib.parse.urlencode({"path": folder})
        self.call(
            "PUT",
            f"/containers/{container_id}/archive?{query}",
            body=archive,
            content_type="application/x-tar",
            timeout=300,
        )

    def restart(self, container_id: str) -> None:
        """
        Restart a container, giving it 30 seconds to stop.

        :param container_id: The container.
        """
        self.call("POST", f"/containers/{container_id}/restart?t=30", timeout=120)

    def watch_starts(self) -> Iterator[dict[str, Any]]:
        """Yield an event each time Docker starts a container, until the connection ends."""
        query = urllib.parse.urlencode(
            {"filters": json.dumps({"type": ["container"], "event": ["start"]})}
        )
        response = self._send("GET", f"/events?{query}", timeout=None)
        while line := response.readline():
            if line.strip():
                yield json.loads(line)


class Supervisor:
    """The one call of the Supervisor API the app needs."""

    def __init__(self, url: str, token: str) -> None:
        """
        Use the Supervisor API.

        :param url: The base URL of the Supervisor API.
        :param token: The token the Supervisor gave this app.
        """
        self.url = url
        self.token = token

    def restart_app(self, slug: str) -> None:
        """
        Restart an app, which creates its container anew from the image.

        :param slug: The slug of the app.
        """
        if not self.token:
            raise RuntimeError("No Supervisor token: the app needs hassio_api")
        request = urllib.request.Request(  # noqa: S310 - the URL is the Supervisor's
            f"{self.url}/addons/{urllib.parse.quote(slug)}/restart",
            method="POST",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        with urllib.request.urlopen(request, timeout=300) as response:  # noqa: S310
            response.read()


def provider_files(sources: dict[str, Path]) -> Iterator[tuple[str, Path]]:
    """
    Yield each file of the providers, by its path in the providers folder, in a fixed order.

    :param sources: The folder of each provider, by domain.
    """
    for domain in sorted(sources):
        folder = sources[domain]
        for path in sorted(folder.rglob("*")):
            relative = path.relative_to(folder)
            if not path.is_file() or SKIPPED_PARTS.intersection(relative.parts):
                continue
            if path.suffix in {".pyc", ".pyo"}:
                continue
            yield f"{domain}/{relative.as_posix()}", path


def fingerprint(sources: dict[str, Path]) -> str:
    """
    Return a checksum over the names and contents of the files of the providers.

    :param sources: The folder of each provider, by domain.
    """
    digest = hashlib.sha256()
    for name, path in provider_files(sources):
        digest.update(name.encode() + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _add_bytes(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = 0o644
    info.mtime = int(time.time())
    tar.addfile(info, io.BytesIO(data))


def pack(sources: dict[str, Path]) -> bytes:
    """
    Pack the providers into a tar archive for the providers folder.

    :param sources: The folder of each provider, by domain.
    """
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name, path in provider_files(sources):
            info = tar.gettarinfo(str(path), arcname=name)
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            with path.open("rb") as file:
                tar.addfile(info, file)
    return buffer.getvalue()


def pack_state(state: dict[str, Any]) -> bytes:
    """
    Pack the state file, which records what was installed, into a tar archive.

    :param state: The content of the state file.
    """
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        _add_bytes(tar, STATE_FILE, json.dumps(state, indent=2).encode())
    return buffer.getvalue()


def download_repository(repository: str, ref: str, wanted: tuple[str, ...], target: Path) -> None:
    """
    Download a GitHub repository and keep the folders of its providers/ folder in target.

    :param repository: The repository as owner/name.
    :param ref: The branch, tag or commit.
    :param wanted: The domains to keep; empty keeps all.
    :param target: The folder that receives the providers, replaced only on success.
    """
    url = f"https://codeload.github.com/{repository}/tar.gz/{urllib.parse.quote(ref, safe='')}"
    request = urllib.request.Request(url, headers={"User-Agent": "provider-sync"})
    with tempfile.TemporaryDirectory() as tmp:
        staging = Path(tmp, "providers")
        staging.mkdir()
        with urllib.request.urlopen(request, timeout=120) as response:  # noqa: S310
            archive = tarfile.open(fileobj=response, mode="r|gz")  # noqa: SIM115
            with archive:
                for member in archive:
                    # <repository>-<ref>/providers/<domain>/...
                    parts = member.name.split("/")
                    if len(parts) < 4 or parts[1] != "providers":
                        continue
                    if wanted and parts[2] not in wanted:
                        continue
                    member.name = "/".join(parts[2:])
                    archive.extract(member, staging, filter="data")
        found = {p.name for p in staging.iterdir() if (p / "manifest.json").is_file()}
        for path in staging.iterdir():
            if path.name not in found:
                shutil.rmtree(path) if path.is_dir() else path.unlink()
        for domain in sorted(set(wanted) - found):
            LOGGER.warning("%s@%s has no provider %s", repository, ref, domain)
        shutil.rmtree(target, ignore_errors=True)
        shutil.move(staging, target)


def collect(download: Path, local_folder: Path | None) -> dict[str, Path]:
    """
    Return the folder of each provider to install: the downloaded ones and the local ones.

    :param download: The folder with the providers of the repository.
    :param local_folder: The local folder, whose providers replace those of the same domain.
    """
    sources: dict[str, Path] = {}
    for folder in (download, local_folder):
        if folder is None or not folder.is_dir():
            continue
        for path in sorted(folder.iterdir()):
            if not (path / "manifest.json").is_file():
                continue
            if not DOMAIN.match(path.name):
                LOGGER.warning("Skipped %s: not a valid provider domain", path)
                continue
            sources[path.name] = path
    return sources


@dataclass
class Target:
    """What the app knows about a running Music Assistant container."""

    container_id: str
    name: str
    slug: str
    version: str
    providers_folder: str


class ProviderSync:
    """Brings the providers in the Music Assistant container up to date."""

    def __init__(
        self,
        options: Options,
        docker: Docker,
        supervisor: Supervisor,
        download: Path = DOWNLOAD,
    ) -> None:
        """
        Set up the sync.

        :param options: The options of the app.
        :param docker: The Docker API.
        :param supervisor: The Supervisor API.
        :param download: The folder for the providers of the repository.
        """
        self.options = options
        self.docker = docker
        self.supervisor = supervisor
        self.download = download
        self.wakeups: queue.Queue[str] = queue.Queue()
        self.next_download = 0.0
        self.sources: dict[str, Path] = {}
        self.wanted = ""
        self._targets: dict[str, Target] = {}
        self._given_up: tuple[str, str] | None = None
        self._reported_current: tuple[str, str] | None = None
        self._reported_missing = False
        self._reported_local = False

    def refresh(self, now: float) -> None:
        """
        Download the repository when it is due, and look at the local folder.

        :param now: The current time.
        """
        options = self.options
        if options.repository and now >= self.next_download:
            try:
                download_repository(
                    options.repository, options.ref, options.providers, self.download
                )
            except Exception:
                LOGGER.exception("Could not download %s@%s", options.repository, options.ref)
                self.next_download = now + DOWNLOAD_RETRY_SECONDS
            else:
                hours = options.update_interval_hours
                self.next_download = now + hours * 3600 if hours > 0 else float("inf")
        local = options.local_folder
        if local and not local.is_dir() and not self._reported_local:
            LOGGER.warning("The local folder %s does not exist", local)
            self._reported_local = True
        sources = collect(self.download, local)
        wanted = fingerprint(sources)
        if wanted != self.wanted:
            LOGGER.info("Providers to install: %s", ", ".join(sorted(sources)) or "none")
        self.sources, self.wanted = sources, wanted

    def find_container(self) -> dict[str, Any] | None:
        """Return the running Music Assistant container, or None."""
        containers = self.docker.running_containers()
        for container in containers:
            if self.options.ma_container:
                if container["Name"] != self.options.ma_container:
                    continue
                if APP_CONTAINER.match(container["Name"]):
                    return container
                if not self._reported_missing:
                    LOGGER.error(
                        "%s is not the container of a Home Assistant app; only Music Assistant "
                        "running as an app is supported",
                        container["Name"],
                    )
                    self._reported_missing = True
                return None
            if MA_CONTAINER.match(container["Name"]):
                return container
        if not self._reported_missing:
            others = [c["Name"] for c in containers if "music" in c["Name"].lower()]
            LOGGER.warning(
                "Music Assistant is not running%s; set ma_container if its container has "
                "another name",
                f" (similar containers: {', '.join(others)})" if others else "",
            )
            self._reported_missing = True
        return None

    def target(self, container: dict[str, Any]) -> Target:
        """
        Return the version and providers folder of a Music Assistant container.

        :param container: The container, from the list of running containers.
        """
        container_id: str = container["Id"]
        if container_id not in self._targets:
            code, output = self.docker.run(container_id, [MA_PYTHON, "-c", PROBE])
            if code != 0:
                last_line = output.strip().splitlines()[-1:] or ["no output"]
                raise RuntimeError(f"Cannot read the Music Assistant version: {last_line[0]}")
            probe = json.loads(output.strip().splitlines()[-1])
            app = APP_CONTAINER.match(container["Name"])
            if app is None:
                raise RuntimeError(f"{container['Name']} is not the container of an app")
            self._targets = {
                container_id: Target(
                    container_id=container_id,
                    name=container["Name"],
                    slug=app.group(1),
                    version=probe["version"],
                    providers_folder=f"{probe['root']}/providers",
                )
            }
        return self._targets[container_id]

    def installed_state(self, target: Target) -> dict[str, Any] | None:
        """
        Return the state file in the container, or None when there is none.

        :param target: The Music Assistant container.
        """
        data = self.docker.read_file(target.container_id, f"{target.providers_folder}/{STATE_FILE}")
        if data is None:
            return None
        try:
            state: dict[str, Any] = json.loads(data)
        except ValueError:
            return None
        return state

    def reconcile(self) -> None:
        """Install the providers when the container does not hold what it should."""
        container = self.find_container()
        if container is None:
            return
        self._reported_missing = False
        try:
            target = self.target(container)
        except RuntimeError as err:
            # a container that has only just started may not answer yet; try again next time
            LOGGER.warning("%s", err)
            return
        state = self.installed_state(target) or {}
        attempt = (target.container_id, self.wanted)
        if state.get("fingerprint") == self.wanted:
            if attempt != self._reported_current:
                LOGGER.info(
                    "%s (Music Assistant %s) has the current providers: %s",
                    target.name,
                    target.version,
                    ", ".join(state.get("providers", [])) or "none",
                )
                self._reported_current = attempt
            return
        if attempt == self._given_up:
            return
        previous: list[str] = [p for p in state.get("providers", []) if DOMAIN.match(p)]
        if not self.sources and not previous:
            return
        if not self.try_install(target, previous):
            self._given_up = attempt

    def try_install(self, target: Target, previous: list[str]) -> bool:
        """
        Install, and tell whether a failure is worth trying again on the next pass.

        :param target: The Music Assistant container.
        :param previous: The providers the app installed into this container before.
        """
        try:
            return self.install(target, previous)
        except (OSError, DockerError) as err:
            LOGGER.warning(
                "Installing into %s failed (%s), trying again in a minute", target.name, err
            )
            return True
        except Exception:
            LOGGER.exception("Installing into %s failed", target.name)
            return False

    def install(self, target: Target, previous: list[str]) -> bool:
        """
        Replace the providers in the container, merge their texts and restart Music Assistant.

        :param target: The Music Assistant container.
        :param previous: The providers the app installed into this container before.
        :return: Whether everything succeeded, and the state file was written.
        """
        domains = sorted(self.sources)
        dropped = sorted(set(previous) - set(domains))
        if dropped:
            # deleting a provider that replaced a built-in one would leave neither; a new
            # container from the image has the originals, and no state file, so the next pass
            # installs the providers still wanted into it
            LOGGER.info(
                "No longer installing %s: restarting the app %s, which creates its container "
                "anew from the image",
                ", ".join(dropped),
                target.slug,
            )
            self.supervisor.restart_app(target.slug)
            self._targets = {}
            self._reported_current = None
            return True
        LOGGER.info(
            "Installing %s into %s (Music Assistant %s)",
            ", ".join(domains) or "nothing",
            target.name,
            target.version,
        )
        stale = sorted(set(previous) | set(domains))
        if stale:
            code, output = self.docker.run(
                target.container_id, [MA_PYTHON, "-c", REMOVE, target.providers_folder, *stale]
            )
            if code != 0:
                raise RuntimeError(f"removing the old providers failed: {output.strip()}")
        self.docker.unpack(target.container_id, target.providers_folder, pack(self.sources))
        LOGGER.info(
            "Installed %s into %s", ", ".join(domains) or "nothing", target.providers_folder
        )
        merged = self.merge_texts(target, domains) if domains else True
        self.docker.restart(target.container_id)
        LOGGER.info("Restarted Music Assistant")
        if merged:
            # only a complete install is recorded; otherwise the next start of the app tries again
            state = {"fingerprint": self.wanted, "providers": domains}
            self.docker.unpack(target.container_id, target.providers_folder, pack_state(state))
        self._reported_current = (target.container_id, self.wanted) if merged else None
        return merged

    def merge_texts(self, target: Target, domains: list[str]) -> bool:
        """
        Merge the texts of the providers into the translations of Music Assistant.

        Music Assistant reads the texts of a provider in its own folder only from its own
        translations/<lang>.json files.

        :param target: The Music Assistant container.
        :param domains: The installed providers.
        :return: Whether the texts were merged.
        """
        # passed as source rather than copied in: files unpacked into a tmpfs such as /tmp do
        # not show in the running container
        script = MERGE_SCRIPT.read_text(encoding="utf-8")
        command = [MA_PYTHON, "-c", script, target.providers_folder, *domains]
        code, output = self.docker.run(target.container_id, command)
        if code == 0:
            for line in output.splitlines():
                LOGGER.info("  %s", line)
            LOGGER.info("Merged the texts of the providers")
            return True
        LOGGER.error("Merging the texts failed: %s", output.strip())
        return False

    def listen(self) -> None:
        """Wake the main loop whenever Docker starts a container; runs in its own thread."""
        while True:
            try:
                for event in self.docker.watch_starts():
                    self.wakeups.put(event.get("Actor", {}).get("Attributes", {}).get("name", ""))
            except Exception:
                LOGGER.debug("Lost the Docker events, reconnecting", exc_info=True)
            time.sleep(5)

    def run(self) -> None:
        """Reconcile at the start, after each container start and every minute."""
        threading.Thread(target=self.listen, name="docker-events", daemon=True).start()
        while True:
            try:
                self.refresh(time.time())
                self.reconcile()
            except (OSError, DockerError) as err:
                # the daemon is busy now and then, e.g. during a backup
                LOGGER.warning("No answer from the Docker API (%s), trying again in a minute", err)
            except Exception:
                LOGGER.exception("Unexpected error")
            try:
                self.wakeups.get(timeout=TICK_SECONDS)
                # let a container that just started settle, and take a burst of events at once
                time.sleep(3)
                while not self.wakeups.empty():
                    self.wakeups.get_nowait()
            except queue.Empty:
                pass


def stop(signum: int, _frame: object) -> None:
    """
    End the app at once, as the main process of its container ignores SIGTERM otherwise.

    A provider install it interrupts is not recorded in the state file yet, so the next start
    installs again.

    :param signum: The signal received.
    """
    LOGGER.info("Stopping (%s)", signal.Signals(signum).name)
    raise SystemExit(0)


def docker_socket() -> str:
    """Return the path of the Docker socket, from DOCKER_HOST if it names one."""
    host = os.environ.get("DOCKER_HOST", "")
    if host.startswith("unix://"):
        return host.removeprefix("unix://")
    return "/run/docker.sock"


def main() -> None:
    """Start the app."""
    signal.signal(signal.SIGTERM, stop)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S"
    )
    options = Options.load(DATA / "options.json")
    source = f"{options.repository}@{options.ref}" if options.repository else "no repository"
    LOGGER.info(
        "MA Provider Sync: %s, providers %s, local folder %s",
        source,
        ", ".join(options.providers) or "all",
        options.local_folder or "none",
    )
    if not options.repository and not options.local_folder:
        LOGGER.error("Set the option repository or local_folder")
    if not options.repository:
        shutil.rmtree(DOWNLOAD, ignore_errors=True)
    docker = Docker(docker_socket())
    if not docker.ping():
        LOGGER.error("The Docker API is not reachable: turn off the protection mode of this app")
        while not docker.ping():
            time.sleep(30)
    supervisor = Supervisor(SUPERVISOR_URL, os.environ.get("SUPERVISOR_TOKEN", ""))
    ProviderSync(options, docker, supervisor).run()


if __name__ == "__main__":
    main()
