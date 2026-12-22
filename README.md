# Music Assistant custom providers

Custom providers for [Music Assistant](https://music-assistant.io) 2.11 and newer:

| Provider | Type | What it does |
|---|---|---|
| [Local Audio Source](providers/local_audio_source#readme) | plugin | Plays a PulseAudio/PipeWire capture source (line-in, Bluetooth receiver, microphone, …) in realtime on any player, optionally with the now-playing info of a Home Assistant media player. |
| [TeddyCloud CFW](providers/teddycloud_cfw#readme) | music | A fork of the built-in TeddyCloud provider: the audiobooks of your own Tonies from a self-hosted TeddyCloud, with the API the TeddyCloud CFW Player uses. |
| [TeddyCloud CFW Player](providers/teddycloud_cfw_player#readme) | player | Tonieboxes with the custom firmware as players, controlled through a TeddyCloud with CFW support. |
| [VIDAA Sendspin](providers/vidaa_sendspin#readme) | plugin | Serves a Sendspin web player for VIDAA TVs, so the TV becomes a synchronized speaker with a Now Playing screen. |

**Status:** beta. The providers are not part of the official Music Assistant distribution and are
currently not submitted to the
[community catalog](https://github.com/music-assistant/community-catalog), so they do not show up in
the Marketplace of the server. The repository keeps the layout and the checks of a community
provider repository, so each provider can be submitted later without changes.

## Installation

### Home Assistant: MA Provider Sync

The Home Assistant app **MA Provider Sync** installs the
providers of this repository into the regular Music Assistant app and again
whenever its container is recreated. Add this repository under *Settings → Apps → App store →
⋮ → Repositories* (`https://github.com/meiser79/ma-custom-providers`), install the app,
turn off its protection mode and start it. Its [documentation](ma_provider_sync/DOCS.md) lists
the options, such as which providers to install and from which branch or tag.

### Development server

To try a branch, or without Home Assistant, run a development server that loads the providers
straight from this repository:

- **Home Assistant:** install the app **Music Assistant DEV SERVER** from the
  [Music Assistant app repository](https://github.com/music-assistant/home-assistant-addon) and set
  its option `provider_repo` to `meiser79/ma-custom-providers` (or
  `meiser79/ma-custom-providers@<branch, tag or commit>`). The app runs the nightly server, next
  to and separate from your regular Music Assistant, and is meant for testing only.
- **Docker:** the image `ghcr.io/music-assistant/server:dev` with the environment variable
  `PROVIDER_REPO=meiser79/ma-custom-providers`.
- **From a checkout:** `uv sync`, then `scripts/run.sh`, which starts the server pinned in
  `pyproject.toml` with this repository's providers and opens it on <http://localhost:8095>.

## Development

Each provider lives in `providers/<domain>`. With [uv](https://docs.astral.sh/uv/) and ffmpeg 8 or
newer, or in the development container:

```sh
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run codespell
```

`uv run pytest` checks the manifests, texts and icons of every provider and boots a real server that
loads them. CI also runs the checks of the community catalog for each provider folder; a new
provider has to be added to the matrix in `.github/workflows/ci.yml`.

The web UI of VIDAA Sendspin is built with Node.js from `providers/vidaa_sendspin/web` into
`providers/vidaa_sendspin/www`, which is checked in; `web/` is not installed (`export-ignore`).
See its [README](providers/vidaa_sendspin/README.md#development).

The server version is the `music-assistant` line in `pyproject.toml`; move it with
`uv run python scripts/server_pin.py <version>` and `uv lock`.

### Releases

A GitHub release (not a pre-release) publishes a new version. The tags are named after the provider,
e.g. `local_audio_source-v1.0.0` or `vidaa_sendspin-v1.0.0`, as the community catalog expects from a
repository with several providers.

Should a provider be listed in the catalog later, it is submitted on its own with the form
[Submit a provider](https://github.com/music-assistant/community-catalog/issues/new?template=submit-provider.yml);
an administrator then installs it from the Marketplace of the server.

## License

Apache License 2.0, see [LICENSE](LICENSE). The credits of the icons are in the README of each
provider and in the [documentation](ma_provider_sync/DOCS.md#credits) of the app.
