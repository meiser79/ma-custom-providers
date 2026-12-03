# MA Provider Sync

Installs the providers of [meiser79/ma-custom-providers](https://github.com/meiser79/ma-custom-providers)
into the regular **Music Assistant** app, for as long as they are not in the community catalog.
It can also install custom providers from a local folder, such as your own ones in development.

The Supervisor recreates the container of Music Assistant from its image on every update and
often on a restart, which drops every file copied into it. The app leaves a small state file
(`.provider_sync.json`) next to the providers it installs. As soon as Docker starts a
container, and once a minute, it compares that file with what it should install; when the file
is gone or differs, it installs the providers again and restarts Music Assistant.

## Requirements

- The providers of this repository need Music Assistant **2.11 or newer**. The app does not
  check the version: on an older one, those providers fail to load.
- **Protection mode off** for this app (Info tab), so it may reach the Docker API.
- Music Assistant running as a **Home Assistant app**. A container of its own (plain Docker) is
  not supported.

## How it works

1. It downloads the repository from GitHub (`repository` at `ref`) and keeps the folders of
   `providers/` it should install in its own data folder. It adds the providers of
   `local_folder`, if set.
2. Through the Docker API it removes the providers it installed before, unpacks the current ones
   into the providers folder of Music Assistant
   (`/app/venv/lib/python3.x/site-packages/music_assistant/providers`), merges their texts into
   the translations of Music Assistant and restarts it.
3. When a provider it installed is no longer wanted (taken out of `providers` or the local
   folder, or gone from the repository), it does not delete it but has the Supervisor restart
   the Music Assistant app. The Supervisor creates the container anew from the image, which
   brings back a built-in provider the app had replaced and the original texts. The app then
   installs the providers still wanted into the new container and restarts Music Assistant
   once more.
4. Every `update_interval_hours` it downloads the repository again, and installs and restarts
   only when the files changed. It checks `local_folder` for changes every minute.

The app runs on `aarch64` and `amd64`.

Providers installed this way load as built-in providers. They are not the community catalog's
copies: once a provider is listed in the catalog, install it from there and take it out of
`providers` here (or remove this app), so it is not installed twice.

## Options

| Option | Default | |
|---|---|---|
| `repository` | `meiser79/ma-custom-providers` | GitHub repository holding a `providers/` folder; empty installs only the local folder. |
| `ref` | `main` | Branch, tag or commit to install. |
| `providers` | empty | Domains to install (folder names in `providers/`); empty installs all. |
| `update_interval_hours` | `24` | How often to check for changes; `0` only at the start. |
| `ma_container` | empty | Name of the container of the Music Assistant app, e.g. `app_<slug>`; empty finds the regular app (not the dev app). |
| `local_folder` | empty | Folder under `/share` with more providers, see below. |

### Local folder

Put each provider in its own subfolder with a `manifest.json`, e.g.
`/share/music_assistant/providers/my_provider/manifest.json`, and set `local_folder` to
`/share/music_assistant/providers`. The app installs these providers in addition to those
of the repository; one with the same domain as a provider of the repository replaces it. The
`providers` option does not apply to the local folder. Within a minute of a change in the
folder (a provider added, changed or removed) the app installs again and restarts Music
Assistant. The app sees `/share` read-only.

Note that the app downloads code from GitHub and runs it inside Music Assistant without
asking; pin `ref` to a release tag to install only what you chose.

## Credits

The app icon and logo are `sync` from [Material Design Icons](https://pictogrammers.com/library/mdi/)
by Pictogrammers (`@mdi/svg` 7.4.47), licensed under the
[Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0).
