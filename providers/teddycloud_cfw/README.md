# TeddyCloud CFW

A fork of the [TeddyCloud](https://music-assistant.io/music-providers/teddycloud/) music provider of
Music Assistant, under its own domain `teddycloud_cfw`, so it runs next to the built-in provider.
It browses and streams the audio of your own Tonies from a self-hosted
[TeddyCloud](https://github.com/toniebox-reverse-engineering/teddycloud) as audiobooks, like the
built-in provider, and adds what the [TeddyCloud CFW Player](../teddycloud_cfw_player#readme) needs
to control Tonieboxes with the custom firmware through the same server and login.

## What it adds to the built-in provider

The API the player uses, with the server URL and login of this instance: `api_request` and
`api_event_lines` (TeddyCloud's event stream `/api/sse`), `get_tonie_ruid` and the conversion
between the UID and the RUID of a tag.

## The page "Tonies"

The page *Tonies* in the main menu of the app puts music, audiobooks and podcast episodes of any of
your music sources on your tonies, such as Creative Tonies, without the Tonie Cloud. It shows the
library on the left and the chapters of a tonie on the right: add, rename, remove and reorder them,
then save. *Add to tonie* in the menu of an album, artist, playlist, track, audiobook or podcast
episode adds it to the draft of the tonie used last. An audiobook with chapters becomes one chapter
of the tonie per chapter; a podcast is opened on the page to choose its episodes. New items can play
up to 15 % faster without changing the pitch.

- Every music source you may use in Music Assistant can be used. The setting "Music sources for
  the tonies" limits this to the sources you pick there; left empty, all are allowed. A search
  also lists what the catalogs of the sources find beyond your library.
- A save writes the whole content anew: the chapters already on the tonie are cut out of its
  current TAF and decoded, the new items are read from their source, and TeddyCloud encodes all of
  it into one TAF (`/api/pcmUpload`) in the folder `music_assistant` of its library. The tonie
  gets it as its source, with *nocloud*. The old content stays where it was; content written here
  before is deleted.
- The new content has a newer audio id, so TeddyCloud marks the tonie at the next freshness check
  of the Toniebox, and the box loads the new content the next time the tonie is placed. The box
  checks when it starts, and with the custom firmware also when you hold an ear for 3 seconds.
  Until then it plays the copy on its SD card.
- TAF has no chapter titles: they are written next to the TAF in TeddyCloud, as
  `<RUID>-<audio id>.json` with the name of the tonie and the title and length of each chapter,
  and show on the page and as the chapters of the audiobook. Content without such a file shows its
  chapters by number. A save deletes the TAF and JSON the tonie played before; a TAF in
  `music_assistant` that no tonie plays any more is not deleted, as you may have assigned it
  yourself.
- The login needs the rights to write to the library and to assign content to tonies (a
  TeddyCloud admin).

## Setup

1. Add the provider *TeddyCloud CFW* and enter the base URL of your TeddyCloud, for example
   `http://teddycloud.local`, and the login when the web login is turned on.
2. For Tonieboxes with the custom firmware, add the *TeddyCloud CFW Player* and pick this
   instance. To start streams on a box, the login has to be a TeddyCloud admin.

The built-in TeddyCloud provider can stay configured next to it, but then every tonie shows up
twice in the library; one of the two is enough.

## Credits

- For the TeddyCloud CFW Player: the [TeddyCloud with CFW
  support](https://github.com/Oaradla/teddycloud_cfw) and the [Toniebox custom
  firmware](https://github.com/Oaradla/Hackiebox1_CFW).
- [TeddyCloud](https://github.com/toniebox-reverse-engineering/teddycloud).
- The page "Tonies" follows [ma-creative-tonie](https://github.com/redeye86/ma-creative-tonie)
  by @redeye86 (Apache-2.0).
- Based on the TeddyCloud provider of Music Assistant by @yoyixms (Apache-2.0).
