"""
Tests of the provider, loaded by a real server.

Hits the live jw.org mediator API: the catalog there is public and
cacheable at the CDN edge, so a daily CI run is low-impact. If jw.org
takes the API down, these tests fail and we address it; silently
mocking away the integration would hide real breakage.
"""

from typing import TYPE_CHECKING

from music_assistant_models.enums import MediaType, ProviderTier, StreamType

from music_assistant.mass import MusicAssistant
from music_assistant.models.music_provider import MusicProvider
from tests import DOMAIN

if TYPE_CHECKING:
    from music_assistant_models.media_items import Track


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
