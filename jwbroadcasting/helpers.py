"""
Async client over the jw.org public mediator API.

Two endpoints do all the work:

* ``categories/E/<KEY>`` returns one category's metadata plus its
  subcategories (``type=container``) and/or its ``media[]`` items
  (``type=ondemand`` leaves).
* ``media-items/E/<naturalKey>`` returns the single item's files[] list.
  Swapping a VIDEO item's naturalKey's trailing ``_VIDEO`` for ``_AUDIO``
  and calling this endpoint returns an audio-only sibling when jw.org
  publishes one; otherwise the response holds an empty ``media[]``.

Every URL handed on to Music Assistant is first checked against an
allowlist of jw.org hosts so a tampered upstream response cannot talk MA
into fetching an arbitrary address.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from aiohttp import ClientError, ClientTimeout

from .constants import (
    AUDIO_PROBE_TTL_SECONDS,
    CATEGORIES_ENDPOINT,
    CATEGORY_TREE_TTL_SECONDS,
    CLIENT_TYPE,
    EXCLUDED_TOP_LEVEL,
    MEDIA_ITEMS_ENDPOINT,
    MEDIA_LIMIT_PER_LEAF,
    MEDIA_LIST_TTL_SECONDS,
    ROOT_CATEGORY,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from aiohttp import ClientSession


#: Hosts jw.org serves its public catalog and media from. Both the
#: metadata endpoints (``b.jw-cdn.org``) and the file CDN
#: (``cfp2.jw-cdn.org``, akamai mirror) have to be reachable; any URL
#: that resolves anywhere else is treated as tampered.
_ALLOWED_HOSTS: tuple[str, ...] = (
    "jw.org",
    "www.jw.org",
    "download-a.akamaihd.net",
    "cfp2.jw-cdn.org",
    "b.jw-cdn.org",
    "a.jw-cdn.org",
)


def _url_is_allowed(url: str) -> bool:
    """Return True if ``url`` is https(s) and lives on an allowed jw.org host."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if host in _ALLOWED_HOSTS:
        return True
    return host.endswith((".jw.org", ".jw-cdn.org"))


@dataclass(frozen=True)
class VideoFile:
    """One entry from a video media item's ``files[]`` array."""

    url: str
    mimetype: str
    filesize: int  # bytes; 0 when upstream did not provide one
    label: str  # "144p", "240p", ...


@dataclass(frozen=True)
class JwTrack:
    """
    A single playable item from the video library.

    Every track carries its sorted-ascending video file list so the
    stream path can pick the smallest even after cache load. ``audio_url``
    is populated lazily by ``ApiClient.probe_audio``; browse-time
    construction leaves it None.
    """

    natural_key: str  # languageAgnosticNaturalKey (ends in _VIDEO)
    title: str
    duration: int  # seconds; 0 when upstream did not provide one
    image_url: str | None
    video_files: tuple[VideoFile, ...]  # sorted by filesize ascending


@dataclass(frozen=True)
class JwLeaf:
    """A leaf category (``type=ondemand``) that holds media directly."""

    key: str  # category key, e.g. "StudioMonthlyPrograms"
    name: str  # human name, e.g. "Monthly Programs"
    parent_key: str  # the top-level VOD category this leaf lives under
    parent_name: str  # the top-level VOD category's human name
    tracks: tuple[JwTrack, ...]


@dataclass(frozen=True)
class JwAlbumMeta:
    """Browse-shape summary of a leaf category without its tracks."""

    key: str
    name: str
    parent_key: str
    parent_name: str


@dataclass
class _CategoryNode:
    """Mutable intermediate node used while walking the tree."""

    key: str
    name: str
    type: str  # "container" or "ondemand"
    subcategories: list[_CategoryNode] = field(default_factory=list)


def _parse_int(value: object, default: int = 0) -> int:
    try:
        return int(float(value))  # type: ignore[arg-type]
    except TypeError, ValueError:
        return default


def _first_image_url(images: object) -> str | None:
    """
    Return the first usable image URL from a mediator ``images`` field.

    The mediator API returns images as either a list of ``{"url": "..."}``
    dicts or a mapping keyed by image size name. We take whichever comes
    first and verify host allow before returning.
    """
    if isinstance(images, list):
        for entry in images:
            if isinstance(entry, dict):
                url = entry.get("url")
                if isinstance(url, str) and url and _url_is_allowed(url):
                    return url
        return None
    if isinstance(images, dict):
        for value in images.values():
            if isinstance(value, dict):
                url = value.get("url")
                if isinstance(url, str) and url and _url_is_allowed(url):
                    return url
            elif isinstance(value, str) and value and _url_is_allowed(value):
                return value
    return None


def audio_key_for(video_key: str) -> str | None:
    """
    Return the ``_AUDIO`` sibling key for a ``_VIDEO`` naturalKey.

    Replaces the trailing ``_VIDEO`` only — not any earlier occurrence
    inside the key — so a title-ish substring never gets corrupted. If
    the key does not end in ``_VIDEO`` we have no basis for a sibling
    probe; return None and let the caller skip the audio fast path.
    """
    if not video_key.endswith("_VIDEO"):
        return None
    return f"{video_key[: -len('_VIDEO')]}_AUDIO"


def select_smallest_video(files: tuple[VideoFile, ...]) -> VideoFile | None:
    """
    Pick the smallest-byte entry from a track's sorted ``video_files``.

    Filesize is the sort key, not resolution label: jw.org's 144p 3GP is
    often larger than its 240p MP4 because of the older codec. ``files``
    is already sorted ascending by ``_sorted_video_files``, so entry 0
    with ``filesize>0`` wins; if every entry has filesize 0 (unknown),
    entry 0 is still the best guess.
    """
    if not files:
        return None
    sized = [f for f in files if f.filesize > 0]
    if sized:
        return sized[0]
    return files[0]


def _sorted_video_files(files: list[Any]) -> tuple[VideoFile, ...]:
    """Return all host-allowed video files sorted ascending by filesize."""
    collected: list[VideoFile] = []
    for entry in files:
        if not isinstance(entry, dict):
            continue
        url = entry.get("progressiveDownloadURL")
        if not isinstance(url, str) or not url or not _url_is_allowed(url):
            continue
        mime = entry.get("mimetype")
        if not isinstance(mime, str) or not mime.startswith("video/"):
            continue
        collected.append(
            VideoFile(
                url=url,
                mimetype=mime,
                filesize=_parse_int(entry.get("filesize")),
                label=str(entry.get("label") or ""),
            )
        )
    # Zero-filesize entries sort first; select_smallest_video prefers any
    # entry with a positive filesize over a zero one.
    return tuple(sorted(collected, key=lambda v: v.filesize))


def extract_audio_file(media: dict[str, Any]) -> tuple[str, int] | None:
    """
    Return the ``(url, filesize)`` of the first allowed audio/* file.

    The ``_AUDIO`` variant typically returns exactly one audio file;
    we still check the mime and the allowlist defensively.
    """
    files = media.get("files")
    if not isinstance(files, list):
        return None
    for entry in files:
        if not isinstance(entry, dict):
            continue
        url = entry.get("progressiveDownloadURL")
        if not isinstance(url, str) or not url or not _url_is_allowed(url):
            continue
        mime = entry.get("mimetype")
        if not isinstance(mime, str) or not mime.startswith("audio/"):
            continue
        return url, _parse_int(entry.get("filesize"))
    return None


async def fetch_category(
    session: ClientSession,
    key: str,
    *,
    detailed: bool = True,
    media_limit: int = 0,
) -> dict[str, Any]:
    """GET a category by key, returning its parsed JSON body."""
    url = f"{CATEGORIES_ENDPOINT}/{key}"
    params = {
        "clientType": CLIENT_TYPE,
        "detailed": "1" if detailed else "0",
        "mediaLimit": str(media_limit),
    }
    async with session.get(url, params=params, timeout=ClientTimeout(total=30)) as resp:
        resp.raise_for_status()
        data = await resp.json()
    if not isinstance(data, dict):
        raise TypeError(f"mediator /categories/E/{key} returned {type(data).__name__}, not dict")
    return data


async def fetch_media_item(session: ClientSession, natural_key: str) -> dict[str, Any] | None:
    """
    Return the single media item for ``natural_key`` or None on no-match.

    Mediator's media-items endpoint returns HTTP 200 with
    ``{"media": []}`` when the key does not exist, so "None means
    not present" is the right semantics here. Transport errors escape
    so the caller can decide whether to cache the miss or retry.
    """
    url = f"{MEDIA_ITEMS_ENDPOINT}/{natural_key}"
    params = {"clientType": CLIENT_TYPE}
    async with session.get(url, params=params, timeout=ClientTimeout(total=30)) as resp:
        resp.raise_for_status()
        data = await resp.json()
    if not isinstance(data, dict):
        return None
    media = data.get("media")
    if not isinstance(media, list) or not media:
        return None
    first = media[0]
    return first if isinstance(first, dict) else None


def _parse_node(raw: dict[str, Any]) -> _CategoryNode | None:
    """
    Turn a mediator category payload into a tree node.

    Unrecognized ``type`` values default to ``container`` so we keep
    traversing — a future category type won't silently hide content.
    """
    key = raw.get("key")
    if not isinstance(key, str) or not key:
        return None
    node = _CategoryNode(
        key=key,
        name=str(raw.get("name") or key),
        type=str(raw.get("type") or "container"),
    )
    for sub in raw.get("subcategories", []) or []:
        if isinstance(sub, dict):
            child = _parse_node(sub)
            if child is not None:
                node.subcategories.append(child)
    return node


def _iter_leaves(node: _CategoryNode) -> Iterator[_CategoryNode]:
    """Yield every ondemand leaf under ``node`` in tree order."""
    if node.type == "ondemand":
        yield node
        return
    for sub in node.subcategories:
        yield from _iter_leaves(sub)


async def _walk_from_root(
    session: ClientSession,
    logger: logging.Logger,
) -> list[tuple[_CategoryNode, _CategoryNode]]:
    """
    Return every (top-level, leaf) pair, excluding ``EXCLUDED_TOP_LEVEL``.

    The mediator returns subcategories as containers without their own
    deeper tree populated in the root response, so for each included
    top-level category we fetch its own detail to find the leaves.
    """
    root = await fetch_category(session, ROOT_CATEGORY, detailed=True, media_limit=0)
    root_cat = root.get("category")
    if not isinstance(root_cat, dict):
        logger.warning("mediator /%s returned no 'category' object", ROOT_CATEGORY)
        return []
    pairs: list[tuple[_CategoryNode, _CategoryNode]] = []
    for sub in root_cat.get("subcategories", []) or []:
        if not isinstance(sub, dict):
            continue
        top = _parse_node(sub)
        if top is None:
            continue
        if top.key in EXCLUDED_TOP_LEVEL:
            continue
        # Each top-level category needs its own detailed fetch to expose
        # nested containers and ondemand leaves.
        try:
            detail = await fetch_category(session, top.key, detailed=True, media_limit=0)
        except (ClientError, TimeoutError, TypeError) as err:
            logger.warning("skipping top-level %s — detail fetch failed: %s", top.key, err)
            continue
        detail_cat = detail.get("category")
        if not isinstance(detail_cat, dict):
            continue
        hydrated = _parse_node(detail_cat)
        if hydrated is None:
            continue
        pairs.extend((top, leaf) for leaf in _iter_leaves(hydrated))
    return pairs


class ApiClient:
    """Shared facade over the mediator API with request-local caches."""

    def __init__(
        self,
        session: ClientSession,
        logger: logging.Logger | None = None,
    ) -> None:
        """Hold an HTTP session and empty per-key caches."""
        self._session = session
        self._logger = logger or logging.getLogger(__name__)
        self._tree_entry: tuple[float, list[JwAlbumMeta]] | None = None
        self._tree_lock = asyncio.Lock()
        self._leaf_entries: dict[str, tuple[float, JwLeaf]] = {}
        self._leaf_locks: dict[str, asyncio.Lock] = {}
        self._audio_entries: dict[str, tuple[float, tuple[str, int] | None]] = {}
        self._audio_locks: dict[str, asyncio.Lock] = {}

    async def get_albums(self) -> list[JwAlbumMeta]:
        """Return a summary of every leaf category, cached for a day."""
        now = time.monotonic()
        if self._tree_entry is not None and now - self._tree_entry[0] < CATEGORY_TREE_TTL_SECONDS:
            return list(self._tree_entry[1])
        async with self._tree_lock:
            if (
                self._tree_entry is not None
                and time.monotonic() - self._tree_entry[0] < CATEGORY_TREE_TTL_SECONDS
            ):
                return list(self._tree_entry[1])
            pairs = await _walk_from_root(self._session, self._logger)
            albums = [
                JwAlbumMeta(
                    key=leaf.key,
                    name=leaf.name,
                    parent_key=top.key,
                    parent_name=top.name,
                )
                for top, leaf in pairs
            ]
            self._tree_entry = (time.monotonic(), albums)
            return list(albums)

    async def get_leaf(self, key: str) -> JwLeaf:
        """Return a leaf category's full media list, cached for an hour."""
        now = time.monotonic()
        entry = self._leaf_entries.get(key)
        if entry is not None and now - entry[0] < MEDIA_LIST_TTL_SECONDS:
            return entry[1]
        lock = self._leaf_locks.setdefault(key, asyncio.Lock())
        async with lock:
            entry = self._leaf_entries.get(key)
            if entry is not None and time.monotonic() - entry[0] < MEDIA_LIST_TTL_SECONDS:
                return entry[1]
            albums = await self.get_albums()
            top = next((a for a in albums if a.key == key), None)
            if top is None:
                raise KeyError(f"no leaf category with key {key!r}")
            data = await fetch_category(
                self._session,
                key,
                detailed=True,
                media_limit=MEDIA_LIMIT_PER_LEAF,
            )
            cat = data.get("category")
            if not isinstance(cat, dict):
                leaf = JwLeaf(
                    key=key,
                    name=top.name,
                    parent_key=top.parent_key,
                    parent_name=top.parent_name,
                    tracks=(),
                )
            else:
                tracks = [
                    track
                    for track in (self._track_from_media(m) for m in cat.get("media", []) or [])
                    if track is not None
                ]
                leaf = JwLeaf(
                    key=key,
                    name=str(cat.get("name") or top.name),
                    parent_key=top.parent_key,
                    parent_name=top.parent_name,
                    tracks=tuple(tracks),
                )
            self._leaf_entries[key] = (time.monotonic(), leaf)
            return leaf

    async def probe_audio(self, natural_key: str) -> tuple[str, int] | None:
        """
        Return ``(audio_url, filesize)`` for the ``_AUDIO`` sibling or None.

        Caches both hits and misses for a day — the mediator's answer for
        "does this item publish an MP3?" rarely changes retroactively,
        and the fast path's whole value is avoiding this call on repeat.
        """
        audio_key = audio_key_for(natural_key)
        if audio_key is None:
            return None
        now = time.monotonic()
        entry = self._audio_entries.get(audio_key)
        if entry is not None and now - entry[0] < AUDIO_PROBE_TTL_SECONDS:
            return entry[1]
        lock = self._audio_locks.setdefault(audio_key, asyncio.Lock())
        async with lock:
            entry = self._audio_entries.get(audio_key)
            if entry is not None and time.monotonic() - entry[0] < AUDIO_PROBE_TTL_SECONDS:
                return entry[1]
            try:
                item = await fetch_media_item(self._session, audio_key)
            except (ClientError, TimeoutError) as err:
                # Network issue — don't cache the failure, so a later
                # browse can try again. The caller still falls through
                # to the video path, so the user hears something.
                self._logger.debug("audio probe %s failed: %s", audio_key, err)
                return None
            result = extract_audio_file(item) if item is not None else None
            self._audio_entries[audio_key] = (time.monotonic(), result)
            return result

    def invalidate(self) -> None:
        """Drop every cached entry (invoked on provider reload)."""
        self._tree_entry = None
        self._leaf_entries.clear()
        self._leaf_locks.clear()
        self._audio_entries.clear()
        self._audio_locks.clear()

    def _track_from_media(self, media: Any) -> JwTrack | None:
        if not isinstance(media, dict):
            return None
        natural = media.get("languageAgnosticNaturalKey")
        if not isinstance(natural, str) or not natural:
            return None
        if not natural.endswith("_VIDEO"):
            # The category walker only yields VIDEO leaves; any other
            # trailing tag is a schema variation we don't understand yet.
            # Drop it rather than guess.
            return None
        files = media.get("files") or []
        if not isinstance(files, list):
            files = []
        video_files = _sorted_video_files(files)
        if not video_files:
            # No usable video file (every URL failed host-allow). An item
            # we cannot stream at all has no place in the catalog.
            return None
        return JwTrack(
            natural_key=natural,
            title=str(media.get("title") or "").strip() or natural,
            duration=_parse_int(media.get("duration")),
            image_url=_first_image_url(media.get("images")),
            video_files=video_files,
        )


def encode_track_id(leaf_key: str, natural_key: str) -> str:
    """Pack the leaf category key and the item's naturalKey into a stable id."""
    return f"{leaf_key}|{natural_key}"


def decode_track_id(item_id: str) -> tuple[str, str]:
    """Unpack ``encode_track_id``; raises ``ValueError`` on malformed input."""
    leaf_key, sep, natural_key = item_id.partition("|")
    if not sep or not leaf_key or not natural_key:
        raise ValueError(f"invalid jwbroadcasting track id: {item_id!r}")
    return leaf_key, natural_key


def encode_album_id(leaf_key: str) -> str:
    """Return the browse id for a leaf category (the leaf key itself)."""
    return leaf_key


def encode_artist_id(parent_key: str) -> str:
    """Return the browse id for a top-level category (the parent key)."""
    return parent_key
