# VIDAA Sendspin

A Sendspin player for VIDAA TVs, running in the TV's browser and built on
[`sendspin/sendspin-js`](https://github.com/Sendspin/sendspin-js). This Music Assistant community
plugin serves it, so there is nothing else to run.

**Status:** beta. Requires Music Assistant 2.11 or newer and its Sendspin provider.

The TV becomes a synchronized Music Assistant speaker with a full-screen Now Playing display. The
player connects to the Music Assistant that serves it, so there is nothing to configure — pair once
and it plays.

## Features

- **Now Playing screen**: large artwork, title, artist, album and year, with a live progress bar
- **Artwork colours**: accent colour and background glow are taken from the current cover; neutral
  graphite when there is no artwork
- **Auto-hiding controls**: shuffle, previous, play/pause, next, repeat and volume fade out after
  5 s without a key press; the next key press brings them back
- **Seeking** on the progress bar in 10 s steps
- **Track changes as one transition**: artwork and colours are loaded first, then the text rises
  while the artwork and background crossfade
- **Clean startup**: the screen stays dark until the first track is ready, then fades in
- **Burn-in protection**: after 2 minutes paused without input the screen dims and slowly drifts;
  any key restores it
- **No configuration**: connects to the Sendspin server of the Music Assistant serving it, with
  automatic reconnect
- **Pairing required** before playback (unpaired access is disabled)
- **Settings drawer** (gear icon, top right) for pairing, connection status and a debug log
- Remote-control navigation (D-pad, OK, Back) and play/pause/stop media keys where available
- Bundled Inter font, so the TV needs no internet access
- App icon and web app manifest

## Installation

See [Installation](../../README.md#installation) in the README of the repository: with the Home
Assistant app MA Provider Sync, or on a development server with `provider_repo` set to
`meiser79/ma-custom-providers`. The plugin is not listed in the community catalog. Then add the
**VIDAA Sendspin** plugin under Settings → Plugins.

Open the address shown in the plugin settings (`http://YOUR-MA-IP:8097/vidaa/`) on the VIDAA TV and
pair it (see [Pairing](#pairing)).

## Pairing

Pairing is needed once per TV. Press the gear icon (top right), then start pairing for this player
in Music Assistant. The PIN appears in the Settings drawer automatically — the drawer opens by
itself when a PIN arrives. If Music Assistant asks for a confirmation on the device, press **Allow
pairing**.

Clearing the TV browser's data removes the pairing; pair again the same way.

## Updating

After an update of the plugin, reload the page on the TV.

Every build gets a build ID, which is added to the script URL so the TV never combines a new page
with an old cached script. The ID is shown at the top of the Settings debug log
(`VIDAA Sendspin UI ready, build …`) — check it first if the TV seems to run an older version.

## How it works

The plugin serves the UI on Music Assistant's plain-HTTP stream server (port `8097`), which TV
browsers reach without TLS, and provides one endpoint next to it:

| Endpoint | Purpose |
|---|---|
| `GET /vidaa/api/server` | The Sendspin server of this Music Assistant, with the name, port and path it announces over mDNS. The host is the address the TV used to open the page. |

If `api/server` is unavailable, the UI shows "No server found" and retries.

Artwork needs no endpoint of its own. Music Assistant hands out its covers as `/imageproxy/…` URLs
on its web server and answers the same path on the stream server, so the UI loads them from the
page's own address and may read their pixels for the colours. Artwork from any other address is
shown as it is, with the neutral colours.

Before it loads the player, the page checks that the TV browser has what Sendspin needs (BigInt,
WebSocket, Web Audio, Web Crypto, TextEncoder and TextDecoder). If something is missing, it says so
on screen and in the debug log, together with the browser's user agent, instead of staying silent.

## Remote control

| Key | Action |
|---|---|
| Any key while the controls are hidden | Show the controls again (the key itself is not acted on) |
| Arrow keys | Move between controls |
| OK | Activate the focused control |
| Left / Right on the progress bar | Seek 10 s back / forward; presses add up and the seek is sent when you pause, press OK or leave the bar |
| OK on the volume slider | Start adjusting: Left / Right change the volume; OK, Back, Up or Down stop |
| Up / Down on the debug log | Scroll the log |
| Back | Stop volume adjustment, close Settings, or — on the Now Playing screen — close the app |

Focus moves by on-screen position. While Settings is open, focus stays inside the drawer.

## Development

The source of the web UI is in [`web/`](web). It requires Node.js 20.19 or newer.

```bash
cd providers/vidaa_sendspin/web
npm ci
npm run build        # builds the UI into providers/vidaa_sendspin/www/
```

Commit `www/` after a build, since Music Assistant installs the plugin without running npm.
`web/` is marked `export-ignore` in `.gitattributes`, so it is left out of the GitHub archive
that the community catalog (and the MA Provider Sync) installs from: a server gets the built
`www/` only.

```text
providers/vidaa_sendspin/
├── __init__.py           # serves www/ and api/server
├── manifest.json, strings.json, translations/
├── www/                  # built UI (checked in, installed)
└── web/                  # source of the UI (not installed)
    ├── build.mjs         # bundles src/main.js, copies public/ and the Inter fonts, adds the build ID
    ├── package.json
    ├── public/           # index.html, app icon, manifest
    └── src/main.js       # UI logic, bundled to www/sendspin.js
```

## VIDAA notes

- The app is bundled as a single IIFE with an ES2017 target and needs no native ES module support.
  WebSocket, Web Audio and WebCrypto must still be provided by the TV's browser.
- Audio starts on launch. If a TV browser blocks that, any remote key press starts it.
- Remote keys are captured on `window` in the capture phase, because some VIDAA shells consume them
  earlier. Navigation keys are 37/38/39/40, OK is 13 and Back is 8.
- Focus uses plain `element.focus()` for compatibility with older VIDAA browser engines.
- Remote keys the app does not handle are written to the debug log, e.g.
  `Unhandled key key=ColorF0Red code=403`.

## Credits

- **Plugin icon** (`icon.svg`, `icon_dark.svg`): `vidaa` from
  [Arcticons](https://github.com/Arcticons-Team/Arcticons) by Donnnno and the Arcticons team,
  licensed under [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/). Changed: the
  stroke colour is set to black and white instead of `currentColor`. VIDAA is a trademark of
  Hisense.
- **App icon of the web player** (`favicon.svg`, `favicon.png`): the
  Sendspin mark from `music_assistant/providers/sendspin/icon_monochrome.svg` of the
  [Music Assistant server](https://github.com/music-assistant/server), licensed under the
  [Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0), in white on a dark
  background.
- **Font**: [Inter](https://rsms.me/inter/) by Rasmus Andersson, bundled from `@fontsource/inter`
  (`www/fonts/`), licensed under the [SIL Open Font License 1.1](https://openfontlicense.org/).
- **Bundled into `www/sendspin.js`**: [`@sendspin/sendspin-js`](https://github.com/Sendspin/sendspin-js)
  (Apache License 2.0), [`@noble/ciphers`](https://github.com/paulmillr/noble-ciphers),
  [`@noble/curves`](https://github.com/paulmillr/noble-curves) and
  [`@noble/hashes`](https://github.com/paulmillr/noble-hashes) (MIT), and
  [`opus-encdec`](https://github.com/mmig/opus-encdec) (MIT) with the Opus decoder of
  [libopus](https://opus-codec.org/) (BSD 3-Clause).

The licence texts of the bundled packages and of the font are in
[`www/THIRD_PARTY_LICENSES.txt`](www/THIRD_PARTY_LICENSES.txt), which the build writes from
`node_modules` and the plugin serves at `/vidaa/THIRD_PARTY_LICENSES.txt`.

## License

Apache License 2.0, see [LICENSE](../../LICENSE), except for the files named in
[Credits](#credits) under another license.
