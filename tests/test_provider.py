"""
Tests of the provider, loaded by a real server.

Hits the live jw.org mediator API: the catalog there is public and
cacheable at the CDN edge, so a daily CI run is low-impact. If jw.org
takes the API down, these tests fail and we address it; silently
mocking away the integration would hide real breakage.
"""

from music_assistant_models.enums import MediaType, ProviderTier, StreamType
from music_assistant_models.media_items import BrowseFolder, MediaItemType, Track

from music_assistant.mass import MusicAssistant
from music_assistant.models.music_provider import MusicProvider
from tests import DOMAIN


async def test_provider_loads(mass: MusicAssistant) -> None:
    """The server loads the provider from this repository as a community provider."""
    assert mass.get_provider_manifest(DOMAIN).tier == ProviderTier.COMMUNITY


async def test_browse_and_stream(mass: MusicAssistant) -> None:
    """
    An added provider lists albums and resolves a track to a fetchable URL.

    The exact album that tops ``get_library_albums`` depends on jw.org's
    tree order, which can shift; assert on shape instead. Pick the first
    album that has at least one track and verify its stream URL serves
    bytes.
    """
    step = await mass.config.setup_provider(DOMAIN)
    assert step.result is not None
    provider = mass.get_provider(step.result["instance_id"])
    assert isinstance(provider, MusicProvider)

    albums = [a async for a in provider.get_library_albums()]
    assert albums, "get_library_albums returned no albums"

    track: Track | None = None
    for album in albums:
        tracks = await provider.get_album_tracks(album.item_id)
        if tracks:
            track = tracks[0]
            break
    assert track is not None, "no album with at least one track"

    details = await provider.get_stream_details(track.item_id, MediaType.TRACK)
    assert details.stream_type is StreamType.HTTP
    assert isinstance(details.path, str)
    assert details.path, "resolved StreamDetails had no URL"

    async with mass.http_session.get(details.path) as response:
        response.raise_for_status()
        chunk = await response.content.read(1024)
    assert len(chunk) > 0, "HTTP fetch of the stream URL returned no bytes"


async def test_browse_descends_as_folders_to_tracks(mass: MusicAssistant) -> None:
    """
    Browsing reaches tracks through nested ``BrowseFolder`` items.

    MA's browse UI only descends into items it recognises as folders; an
    intermediate ``Artist`` opens the artist detail page and stops the
    folder walk. This test exercises the whole chain — root →
    top-level → leaf → tracks — against the live catalog to guard
    against a regression where a non-folder sneaks back in.
    """
    step = await mass.config.setup_provider(DOMAIN)
    assert step.result is not None
    provider = mass.get_provider(step.result["instance_id"])
    assert isinstance(provider, MusicProvider)
    instance = step.result["instance_id"]

    root = await provider.browse(f"{instance}://")
    assert root, "root browse returned no items"
    assert all(isinstance(item, BrowseFolder) for item in root), (
        "root browse must only yield BrowseFolders so MA descends on click"
    )

    top_folder = next((f for f in root if f.item_id == "VODStudio"), None)
    assert isinstance(top_folder, BrowseFolder), "VODStudio top-level folder missing from root"
    assert top_folder.path.endswith("://top/VODStudio")

    leaves = await provider.browse(top_folder.path)
    assert leaves, "top-level browse returned no leaf folders"
    assert all(isinstance(item, BrowseFolder) for item in leaves), (
        "top-level browse must only yield BrowseFolders"
    )

    leaf_folder: BrowseFolder | None = None
    tracks: list[MediaItemType] = []
    for candidate in leaves:
        assert isinstance(candidate, BrowseFolder)
        assert candidate.path.startswith(f"{instance}://leaf/")
        tracks_at_leaf = await provider.browse(candidate.path)
        if tracks_at_leaf:
            leaf_folder = candidate
            tracks = [item for item in tracks_at_leaf if isinstance(item, Track)]
            break
    assert leaf_folder is not None, "no leaf under VODStudio yielded tracks"
    assert tracks, "leaf browse must yield Track items, not folders"


async def test_search_tracks_walks_all_leaves(mass: MusicAssistant) -> None:
    """
    Track search reaches titles under leaves whose own names don't match the query.

    The prior implementation only probed leaves whose category name
    contained the query (plus the first three as a fallback), so queries
    like "jehovah" returned nothing even though many video titles under
    non-matching leaves match. The fanned-out walk must find those now.
    """
    step = await mass.config.setup_provider(DOMAIN)
    assert step.result is not None
    provider = mass.get_provider(step.result["instance_id"])
    assert isinstance(provider, MusicProvider)

    # Pick a query that matches many track titles but no leaf (category) name,
    # so we know the old 3-leaf probe path would have returned nothing.
    result = await provider.search("jehovah", [MediaType.TRACK], limit=10)
    assert result.tracks, "search for 'jehovah' returned no tracks"
    ids = [t.item_id for t in result.tracks]
    assert len(ids) == len(set(ids)), "search returned duplicate track ids"
