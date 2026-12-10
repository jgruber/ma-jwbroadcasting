"""
JW Broadcasting provider for Music Assistant.

Serves audio from jw.org's public video library as a browsable and
searchable catalog. The top-level VOD categories (``JW Broadcasting``,
``Dramas``, ``The Bible``, …) are exposed as "artists"; each leaf
subcategory inside them is an "album"; each media item is a "track".
``VODMusicVideos`` is excluded because its songs are the same ones the
companion JW Music provider already serves as real MP3s.

For each item the provider first checks whether jw.org publishes an
audio-only sibling (``_AUDIO`` key variant). When it does, the MP3 URL
in that sibling is streamed directly. When it doesn't, the smallest-byte
entry from the item's video ``files[]`` is streamed and Music
Assistant's own ffmpeg pipeline on the user's server extracts the audio
from the MP4.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from music_assistant_models.enums import (
    AlbumType,
    ContentType,
    ImageType,
    MediaType,
    ProviderFeature,
    StreamType,
)
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import (
    Album,
    Artist,
    AudioFormat,
    BrowseFolder,
    ItemMapping,
    MediaItemImage,
    MediaItemType,
    ProviderMapping,
    SearchResults,
    Track,
    UniqueList,
)
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.models.music_provider import MusicProvider

from .constants import PUBLISHER
from .helpers import (
    ApiClient,
    JwAlbumMeta,
    JwLeaf,
    JwTrack,
    decode_track_id,
    encode_album_id,
    encode_artist_id,
    encode_track_id,
    select_smallest_video,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Sequence

    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType


SUPPORTED_FEATURES = {
    ProviderFeature.BROWSE,
    ProviderFeature.SEARCH,
}

#: Max concurrent per-leaf fetches during a cold-cache track search.
#: jw.org's mediator serves one leaf per request; 10 in flight is enough to
#: drain all leaves in a couple of seconds without looking like a scrape.
_SEARCH_CONCURRENCY = 10


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize the provider instance with the given configuration."""
    return JwBroadcastingProvider(mass, manifest, config, SUPPORTED_FEATURES)


class JwBroadcastingProvider(MusicProvider):
    """MA music provider over the public jw.org video mediator API."""

    _api: ApiClient | None = None

    @property
    def supported_features(self) -> set[ProviderFeature]:
        """Return the set of features this provider supports."""
        return SUPPORTED_FEATURES

    @property
    def is_streaming_provider(self) -> bool:
        """We serve HTTP streams, not local files."""
        return True

    async def loaded_in_mass(self) -> None:
        """Create the API client now that mass.http_session is ready."""
        self._api = ApiClient(self.mass.http_session, logger=self.logger)

    def _client(self) -> ApiClient:
        if self._api is None:
            self._api = ApiClient(self.mass.http_session, logger=self.logger)
        return self._api

    # ---------- browse ----------

    async def browse(self, path: str) -> Sequence[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Browse the provider's catalog as a folder tree all the way to tracks.

        Root yields one ``BrowseFolder`` per top-level VOD category.
        ``top/<key>`` drills into that category and yields a folder per
        leaf subcategory. ``leaf/<key>`` yields that leaf's playable
        tracks. Intermediate levels are ``BrowseFolder`` items (not
        ``Artist`` / ``Album``) so Music Assistant's browse UI descends
        on click instead of opening a media-item detail page — which is
        what stops the folder walk at the first level when the
        intermediate rows are modelled as ``Artist``.
        """
        _, _, sub = path.partition("://")
        parts = [p for p in sub.strip("/").split("/") if p]

        if len(parts) >= 2 and parts[0] == "leaf":
            leaf = await self._safe_get_leaf(parts[1])
            if leaf is None:
                return []
            return [self._track_full(leaf, t) for t in leaf.tracks]

        albums = await self._client().get_albums()

        if len(parts) >= 2 and parts[0] == "top":
            matched = [a for a in albums if a.parent_key == parts[1]]
            return [self._leaf_folder(a) for a in matched]

        unique: dict[str, str] = {}
        for album in albums:
            unique.setdefault(album.parent_key, album.parent_name)
        return [self._top_folder(key, name) for key, name in unique.items()]

    # ---------- search ----------

    async def search(
        self,
        search_query: str,
        media_types: list[MediaType],
        limit: int = 10,
    ) -> SearchResults:
        """
        Substring search over every leaf album's cached track list.

        First call warms the whole category tree; every later call within
        the TTL filters in memory. Albums match by name, tracks by title.
        """
        query = search_query.strip().lower()
        if not query:
            return SearchResults()
        want_tracks = not media_types or MediaType.TRACK in media_types
        want_albums = not media_types or MediaType.ALBUM in media_types
        want_artists = not media_types or MediaType.ARTIST in media_types
        if not (want_tracks or want_albums or want_artists):
            return SearchResults()

        results = SearchResults()
        albums = await self._client().get_albums()
        if want_artists:
            results.artists = UniqueList(self._search_artists(albums, query, limit))
        if want_albums:
            results.albums = UniqueList(self._search_albums(albums, query, limit))
        if want_tracks:
            results.tracks = UniqueList(await self._search_tracks(albums, query, limit))
        return results

    def _search_artists(self, albums: list[JwAlbumMeta], query: str, limit: int) -> list[Artist]:
        """Match the parent-category name of each leaf; dedupe by parent key."""
        seen: dict[str, str] = {}
        for album in albums:
            if album.parent_key not in seen and query in album.parent_name.lower():
                seen[album.parent_key] = album.parent_name
            if len(seen) >= limit:
                break
        return [self._artist_full(key, name) for key, name in seen.items()]

    def _search_albums(self, albums: list[JwAlbumMeta], query: str, limit: int) -> list[Album]:
        """Match the leaf category name."""
        matched: list[Album] = []
        for album in albums:
            if query in album.name.lower():
                matched.append(self._album_full(album))
            if len(matched) >= limit:
                break
        return matched

    async def _search_tracks(
        self, albums: list[JwAlbumMeta], query: str, limit: int
    ) -> list[Track]:
        """
        Match track titles across every leaf, fanned out with bounded concurrency.

        Leaves whose own name hints at the query are probed first so a
        warm-cache search returns the obvious matches near-instant; the
        rest follow under a semaphore so a cold cache fills in parallel
        without hammering jw.org. Pending leaves are cancelled as soon as
        ``limit`` is reached. Per-leaf results are cached for an hour, so
        repeat queries within that window serve entirely from memory.
        Results are deduped by ``natural_key``: jw.org files the same
        video under several leaves (a Monthly Program also shows up under
        Featured Videos, for example) and the first occurrence wins.
        """
        hinted = [a for a in albums if query in a.name.lower()]
        hinted_keys = {a.key for a in hinted}
        ordered = hinted + [a for a in albums if a.key not in hinted_keys]

        sem = asyncio.Semaphore(_SEARCH_CONCURRENCY)

        async def fetch_matches(album_meta: JwAlbumMeta) -> list[tuple[str, Track]]:
            async with sem:
                try:
                    leaf = await self._safe_get_leaf(album_meta.key)
                except Exception as err:  # noqa: BLE001
                    # One flaky leaf (e.g. transient mediator 5xx) must not
                    # fail the whole search — return no matches from it and
                    # let the user see the other leaves' hits.
                    self.logger.debug("search skipping leaf %s: %s", album_meta.key, err)
                    return []
            if leaf is None:
                return []
            return [
                (t.natural_key, self._track_full(leaf, t))
                for t in leaf.tracks
                if query in t.title.lower()
            ]

        tasks = [asyncio.create_task(fetch_matches(a)) for a in ordered]
        matched: list[Track] = []
        seen: set[str] = set()
        try:
            for coro in asyncio.as_completed(tasks):
                for natural_key, track in await coro:
                    if natural_key in seen:
                        continue
                    seen.add(natural_key)
                    matched.append(track)
                if len(matched) >= limit:
                    break
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
        return matched[:limit]

    # ---------- library (used by Music Assistant's "browse the provider" UI) ----------

    async def get_library_artists(self) -> AsyncGenerator[Artist]:
        """Yield every top-level VOD category as an artist."""
        albums = await self._client().get_albums()
        unique: dict[str, str] = {}
        for album in albums:
            unique.setdefault(album.parent_key, album.parent_name)
        for key, name in unique.items():
            yield self._artist_full(key, name)

    async def get_library_albums(self) -> AsyncGenerator[Album]:
        """Yield every leaf category as an album."""
        albums = await self._client().get_albums()
        for album in albums:
            yield self._album_full(album)

    async def get_library_tracks(self) -> AsyncGenerator[Track]:
        """
        Yield nothing — iterating every leaf's tracks would hammer jw.org.

        MA calls this during a full sync and when a user asks for 'All
        Tracks'; triggering hundreds of API calls per sync is not a
        reasonable cost. Tracks are discoverable by browsing into an
        album or by search.
        """
        return
        yield  # type: ignore[unreachable]  # make this an async generator per the supertype

    # ---------- item lookups ----------

    async def get_artist(self, prov_artist_id: str) -> Artist:
        """Return a top-level VOD category as an artist."""
        albums = await self._client().get_albums()
        for album in albums:
            if album.parent_key == prov_artist_id:
                return self._artist_full(album.parent_key, album.parent_name)
        raise MediaNotFoundError(f"Unknown artist '{prov_artist_id}'")

    async def get_artist_albums(self, prov_artist_id: str) -> list[Album]:
        """Return every leaf album nested under the given top-level category."""
        albums = await self._client().get_albums()
        matched = [a for a in albums if a.parent_key == prov_artist_id]
        if not matched:
            raise MediaNotFoundError(f"Unknown artist '{prov_artist_id}'")
        return [self._album_full(a) for a in matched]

    async def get_album(self, prov_album_id: str) -> Album:
        """Return a leaf album for the given leaf key."""
        albums = await self._client().get_albums()
        album_meta = next((a for a in albums if a.key == prov_album_id), None)
        if album_meta is None:
            raise MediaNotFoundError(f"Unknown album '{prov_album_id}'")
        return self._album_full(album_meta)

    async def get_album_tracks(self, prov_album_id: str) -> list[Track]:
        """Return every track in the given leaf album."""
        leaf = await self._safe_get_leaf(prov_album_id)
        if leaf is None:
            raise MediaNotFoundError(f"Unknown album '{prov_album_id}'")
        return [self._track_full(leaf, t) for t in leaf.tracks]

    async def get_track(self, prov_track_id: str) -> Track:
        """Return a full track object, resolving against the leaf cache."""
        try:
            leaf_key, natural_key = decode_track_id(prov_track_id)
        except ValueError as err:
            raise MediaNotFoundError(str(err)) from err
        leaf = await self._safe_get_leaf(leaf_key)
        if leaf is None:
            raise MediaNotFoundError(f"Unknown album '{leaf_key}' on track '{prov_track_id}'")
        for t in leaf.tracks:
            if t.natural_key == natural_key:
                return self._track_full(leaf, t)
        raise MediaNotFoundError(f"Track '{prov_track_id}' not found")

    # ---------- streaming ----------

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """
        Resolve a track id to StreamDetails.

        Fast path: when jw.org publishes an ``_AUDIO`` sibling, return its
        MP3 URL with ``content_type=MP3``. Fallback: return the smallest
        video file URL with ``content_type=MP4`` (or whatever matches the
        picked file's mime). MA's HTTP streamer feeds the URL to ffmpeg,
        which demuxes audio from the MP4 container transparently.
        """
        if media_type != MediaType.TRACK:
            raise MediaNotFoundError(f"Unsupported media type {media_type}")
        try:
            leaf_key, natural_key = decode_track_id(item_id)
        except ValueError as err:
            raise MediaNotFoundError(str(err)) from err
        leaf = await self._safe_get_leaf(leaf_key)
        if leaf is None:
            raise MediaNotFoundError(f"Unknown album '{leaf_key}' on track '{item_id}'")
        track = next((t for t in leaf.tracks if t.natural_key == natural_key), None)
        if track is None:
            raise MediaNotFoundError(f"Track '{item_id}' not found")

        audio = await self._client().probe_audio(track.natural_key)
        if audio is not None:
            audio_url, audio_size = audio
            return StreamDetails(
                item_id=item_id,
                provider=self.instance_id,
                audio_format=AudioFormat(
                    content_type=ContentType.MP3,
                    bit_rate=128,
                ),
                media_type=MediaType.TRACK,
                stream_type=StreamType.HTTP,
                path=audio_url,
                duration=track.duration or None,
                size=audio_size or None,
                can_seek=True,
                allow_seek=True,
            )

        video = select_smallest_video(track.video_files)
        if video is None:
            # Unreachable in normal flow — `_track_from_media` drops items
            # with no usable video files — but defensive against upstream
            # schema changes.
            raise MediaNotFoundError(f"No streamable file for track '{item_id}'")
        content_type = _content_type_for_video(video.mimetype)
        return StreamDetails(
            item_id=item_id,
            provider=self.instance_id,
            audio_format=AudioFormat(content_type=content_type),
            media_type=MediaType.TRACK,
            stream_type=StreamType.HTTP,
            path=video.url,
            duration=track.duration or None,
            size=video.filesize or None,
            can_seek=True,
            allow_seek=True,
        )

    # ---------- internal helpers ----------

    async def _safe_get_leaf(self, key: str) -> JwLeaf | None:
        """
        Fetch a leaf, returning None (not raising) when the key is unknown.

        ``ApiClient.get_leaf`` raises KeyError for unknown leaves; this
        wrapper turns that into "not found" at the provider boundary
        where every caller already has a MediaNotFoundError path.
        """
        try:
            return await self._client().get_leaf(key)
        except KeyError:
            return None

    # ---------- builders ----------

    def _publisher_artist(self) -> Artist:
        """
        Return the top-of-tree 'JW' artist for albums that have no parent category.

        Not currently used — every album in this provider lives under a
        top-level VOD category — but kept for parity with JW Music's
        attribution model in case a loose album ever needs one.
        """
        return Artist(
            item_id=self.domain,
            provider=self.instance_id,
            name=PUBLISHER,
            provider_mappings={
                ProviderMapping(
                    item_id=self.domain,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                )
            },
        )

    def _top_folder(self, parent_key: str, parent_name: str) -> BrowseFolder:
        """Build a folder that lists the leaf subcategories of a top-level VOD category."""
        return BrowseFolder(
            item_id=parent_key,
            provider=self.instance_id,
            name=parent_name,
            path=f"{self.instance_id}://top/{parent_key}",
        )

    def _leaf_folder(self, album: JwAlbumMeta) -> BrowseFolder:
        """Build a folder that lists a leaf category's tracks."""
        return BrowseFolder(
            item_id=album.key,
            provider=self.instance_id,
            name=album.name,
            path=f"{self.instance_id}://leaf/{album.key}",
        )

    def _artist_full(self, parent_key: str, parent_name: str) -> Artist:
        """Build a full Artist for a top-level VOD category."""
        item_id = encode_artist_id(parent_key)
        return Artist(
            item_id=item_id,
            provider=self.instance_id,
            name=parent_name,
            provider_mappings={
                ProviderMapping(
                    item_id=item_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                )
            },
        )

    def _artist_mapping(self, parent_key: str, parent_name: str) -> Artist:
        """Return the top-level category as an artist, used on nested items."""
        return self._artist_full(parent_key, parent_name)

    def _album_full(self, album: JwAlbumMeta) -> Album:
        """Build a full Album pointing back at its parent-category artist."""
        item_id = encode_album_id(album.key)
        return Album(
            item_id=item_id,
            provider=self.instance_id,
            name=album.name,
            album_type=AlbumType.ALBUM,
            artists=UniqueList([self._artist_mapping(album.parent_key, album.parent_name)]),
            provider_mappings={
                ProviderMapping(
                    item_id=item_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                )
            },
        )

    def _track_full(self, leaf: JwLeaf, track: JwTrack) -> Track:
        """Build a full Track pointing at the album and the parent-artist."""
        item_id = encode_track_id(leaf.key, track.natural_key)
        # The AudioFormat carried on the ProviderMapping describes what
        # the track file is before any ffmpeg transcode. Fast path items
        # are MP3; fallback items are MP4-containered AAC.
        smallest = select_smallest_video(track.video_files)
        video_mime = smallest.mimetype if smallest is not None else "video/mp4"
        container = _content_type_for_video(video_mime)
        result = Track(
            item_id=item_id,
            provider=self.instance_id,
            name=track.title or track.natural_key,
            duration=float(track.duration) if track.duration else 0.0,
            artists=UniqueList([self._artist_mapping(leaf.parent_key, leaf.parent_name)]),
            provider_mappings={
                ProviderMapping(
                    item_id=item_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    audio_format=AudioFormat(content_type=container),
                )
            },
        )
        result.album = ItemMapping(
            media_type=MediaType.ALBUM,
            item_id=leaf.key,
            provider=self.instance_id,
            name=leaf.name,
            available=True,
        )
        if track.image_url:
            result.metadata.images = UniqueList(
                [
                    MediaItemImage(
                        type=ImageType.THUMB,
                        path=track.image_url,
                        provider=self.instance_id,
                        remotely_accessible=True,
                    )
                ]
            )
        return result


def _content_type_for_video(mimetype: str) -> ContentType:
    """
    Return the MA ContentType that best matches a video file mime.

    ``video/3gpp`` and ``video/mp4`` are both MPEG-4 containers; we hand
    them to MA as ``MP4`` so ffmpeg knows to demux audio from them.
    Anything else is unknown — ffmpeg will probe, but the hint is best-
    effort.
    """
    lower = (mimetype or "").lower()
    if lower in ("video/mp4", "video/3gpp", "video/mp2t"):
        return ContentType.MP4
    return ContentType.UNKNOWN
