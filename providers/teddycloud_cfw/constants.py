"""Constants for the TeddyCloud CFW music provider."""

from __future__ import annotations

from typing import Final

# Provider-specific config entry key (the TeddyCloud server base URL).
CONF_URL: Final[str] = "url"
# The music sources whose items may go on a creative tonie; none chosen means all.
CONF_MUSIC_SOURCES: Final[str] = "music_sources"

# TeddyCloud HTTP API.
TAG_INDEX_PATH: Final[str] = "/api/getTagIndex"
AUTH_LOGIN_PATH: Final[str] = "/api/auth/login"
AUTH_STATUS_PATH: Final[str] = "/api/auth/status"
CONTENT_DOWNLOAD_PATH: Final[str] = "/content/download"

# A TAF (Tonie Audio Format) file is an OGG/Opus stream with a fixed 4096-byte protobuf
# header prepended. TeddyCloud serves it header-stripped with ?skip_header=true; the raw
# header is read (once, cached) to derive the total duration.
TAF_HEADER_SIZE: Final[int] = 4096

# Fallback author/publisher for tags without a recognised series (e.g. custom tonies).
DEFAULT_ARTIST: Final[str] = "TeddyCloud"

# After a failed sign-in, wait this long (seconds) before trying again. TeddyCloud locks
# an address out for 10 minutes after 5 failed sign-ins, so never retry faster than that.
LOGIN_RETRY_DELAY: Final[int] = 600
# TeddyCloud sends a keep-alive on its event stream every 15 seconds: a stream silent for
# this long (seconds) is broken
EVENT_STREAM_READ_TIMEOUT: Final[int] = 60

# How long (seconds) to keep the parsed tag index in memory before refetching.
TAG_CACHE_TTL: Final[int] = 60

# Derived total durations are persisted via mass.cache so they survive restarts. Tonie
# content is immutable (the cache is keyed by audio_id), so keep it around for a long time.
# Use a dedicated category (not the controller's default 0) to avoid any future overlap.
CACHE_CATEGORY_DURATION: Final[int] = 2
DURATION_CACHE_TTL: Final[int] = 86400 * 365

# --- tonies of the page "Tonies", whose content Music Assistant writes ---

DOMAIN: Final[str] = "teddycloud_cfw"
# the namespace of the texts of this provider, for errors raised outside the provider instance
OWNER: Final[str] = f"provider.{DOMAIN}"
PCM_UPLOAD_PATH: Final[str] = "/api/pcmUpload"
FILE_UPLOAD_PATH: Final[str] = "/api/fileUpload"
DIR_CREATE_PATH: Final[str] = "/api/dirCreate"
FILE_DELETE_PATH: Final[str] = "/api/fileDelete"
CONTENT_SET_PATH: Final[str] = "/content/json/set/"
# a file of the library: /content/<path>?special=library
LIBRARY_FILE_PATH: Final[str] = "/content/"
# the folder in the TeddyCloud library that holds the content Music Assistant writes
LIBRARY_FOLDER: Final[str] = "music_assistant"
# TeddyCloud takes 48 kHz 16-bit stereo PCM and encodes it to a TAF itself
PCM_SAMPLE_RATE: Final[int] = 48000
PCM_FRAME_BYTES: Final[int] = 4
# the audio id of custom content is its creation time less this (as TeddyBench writes it);
# a Toniebox loads content again when TeddyCloud has one with a newer audio id
CUSTOM_AUDIO_ID_OFFSET: Final[int] = 0x50000000
# a TAF holds at most 99 chapters (TONIEFILE_MAX_CHAPTERS of TeddyCloud, less one)
MAX_CHAPTERS: Final[int] = 99
# a chapter title longer than this is cut
MAX_TITLE_LENGTH: Final[int] = 100
# new tracks can be played faster (ffmpeg atempo keeps the pitch); above this it gets
# noticeable even for spoken word
MAX_TEMPO: Final[float] = 1.15
# TeddyCloud answers an upload only once it has encoded everything
UPLOAD_READ_TIMEOUT: Final[int] = 900
