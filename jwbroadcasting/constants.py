"""
Constants for the jwbroadcasting provider.

The provider walks the jw.org public video library tree via the mediator
API, starting at the `VideoOnDemand` root and recursing into its
``type=container`` children until reaching ``type=ondemand`` leaves that
hold ``media[]``. For each video media item it checks whether an
audio-only sibling exists (via a `_VIDEO` → `_AUDIO` swap of the
``languageAgnosticNaturalKey``); when it does, the MP3 URL in that
sibling is streamed directly; otherwise the smallest-byte entry from the
video item's ``files[]`` is streamed and MA's ffmpeg pipeline on the
host extracts audio.
"""

from __future__ import annotations

from typing import Final

#: Base of the mediator API jw.org's own site player uses.
API_BASE: Final[str] = "https://b.jw-cdn.org/apis/mediator/v1"

#: Categories endpoint template. The ``E`` segment is the language code
#: jw.org uses internally for English.
CATEGORIES_ENDPOINT: Final[str] = f"{API_BASE}/categories/E"

#: Single-item lookup endpoint; used to probe for ``_AUDIO`` variants.
MEDIA_ITEMS_ENDPOINT: Final[str] = f"{API_BASE}/media-items/E"

#: Root of the public video library, under which every category lives.
ROOT_CATEGORY: Final[str] = "VideoOnDemand"

#: Top-level categories we never descend into. ``VODMusicVideos`` holds
#: the same songs the JW Music provider already serves as real MP3s; if
#: this provider included it, every song would appear twice in a browse,
#: once from each provider.
EXCLUDED_TOP_LEVEL: Final[frozenset[str]] = frozenset({"VODMusicVideos"})

#: Language code for the English catalog. The mediator API supports every
#: language jw.org publishes in; adding a config option is one change here.
DEFAULT_LANG: Final[str] = "E"

#: TTLs for the three in-memory caches, chosen so a cold cache fills
#: quickly and a warm cache still refreshes for monthly releases.
CATEGORY_TREE_TTL_SECONDS: Final[int] = 86_400
MEDIA_LIST_TTL_SECONDS: Final[int] = 3_600
AUDIO_PROBE_TTL_SECONDS: Final[int] = 86_400

#: Upper bound on how many items to ask the mediator endpoint for per
#: category leaf; the API treats missing/0 as "all available" but a
#: bounded page keeps the response cheap on big categories.
MEDIA_LIMIT_PER_LEAF: Final[int] = 500

#: Attribution shown as the album artist on every track. The catalog as a
#: whole is the publisher's work; the on-screen talent varies per item.
PUBLISHER: Final[str] = "Jehovah's Witnesses"

#: Client type the mediator API expects for public web calls.
CLIENT_TYPE: Final[str] = "www"
