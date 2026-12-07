# JW Broadcasting

A [Music Assistant](https://music-assistant.io) community provider that plays
audio from the public video library published at
[jw.org/library/videos](https://www.jw.org/en/library/videos/) — Monthly
Programs, Talks, Dramas, Bible teachings, and more.

## What JW Broadcasting is

- **A public-catalog audio provider over jw.org's video library.** It walks the
  video library tree via the same `mediator` JSON API the site's own player
  uses, and serves each item as a playable track.
- **Dual-source streaming.** Each item has two possible audio paths:
  1. **Direct MP3 fast path.** When jw.org publishes an audio-only sibling
     (notably every JW Broadcasting Monthly Program), the provider streams
     that MP3 URL directly.
  2. **MP4-demux fallback.** When only video is published (most standalone
     Talks, News, dramas), the provider hands Music Assistant the
     smallest-byte video file URL and MA's own ffmpeg pipeline on your
     server extracts the audio. Sort key is byte size, not resolution
     label — the 240p MP4 is usually smaller than the 144p 3GP because of
     codec differences.
- **Read-only.** It reads the publicly-published catalog; it does not sync
  anything to jw.org, does not require a login, and does not upload data.
- **Zero-dependency.** All HTTP goes through Music Assistant's bundled
  `aiohttp`; no external Python packages.

## What JW Broadcasting is not

- Not a replacement for the jw.org website or the JW Library mobile apps.
- Not a video player — only the audio is delivered to Music Assistant players.
- **Not the music-songs catalog.** The companion **JW Music** provider
  (`jwmusic`) covers Original Songs, Sing to Jehovah, and the rest of
  jw.org's audio-song albums. JW Broadcasting deliberately excludes the
  `VODMusicVideos` top-level category to avoid duplicate listings.

## Included top-level categories

The provider walks every leaf under these 13 top-level categories:

| Key | Display name |
|---|---|
| `VODStudio` | JW Broadcasting |
| `VODChildren` | Children |
| `VODTeenagers` | Teenagers |
| `VODFamily` | Family |
| `VODProgramsEvents` | Programs and Events |
| `VODOurActivities` | Our Activities |
| `VODMinistry` | Our Meetings and Ministry |
| `VODOurOrganization` | Our Organization |
| `VODBible` | The Bible |
| `VODMovies` | Dramas |
| `VODSeries` | Series |
| `VODIntExp` | Interviews and Experiences |
| `VODAudioDescriptions` | Audio Descriptions |

The `VODMusicVideos` (Music) top-level category is **excluded** — JW Music
serves the same content as real MP3s.

## Requirements

- Music Assistant 2.11 or later (the server version this release is developed
  against is pinned in `pyproject.toml`).
- Outbound HTTPS access to `www.jw.org`, `b.jw-cdn.org`, and the file CDNs
  (`cfp2.jw-cdn.org`, `download-a.akamaihd.net`).
- A working `ffmpeg` on the Music Assistant host — the add-on ships one.

## Installing

### Direct install (today)

Clone or copy this repository into your Music Assistant server's custom
providers folder:

```
/data/custom_providers/jwbroadcasting/
```

Then restart Music Assistant and add **JW Broadcasting** under
**Settings → Music sources**.

### Through the Music Assistant community catalog (if admitted)

Once catalog admission is complete, this provider is installable via
**Settings → Marketplace → Community catalog**.

## Developer mode (for contributors)

See `AGENTS.md` and the [provider template
docs](https://github.com/music-assistant/community-provider-template) for the
dev-container setup. JW Broadcasting follows the standard layout:
`jwbroadcasting/` holds the provider, `tests/` holds the catalog's required
file-level checks, offline unit tests over the parsing helpers, and a boot
test that loads the provider under a real Music Assistant server.

## Configuration

No mandatory configuration — no API keys, no tokens, no accounts. The
English catalog is fetched by default. If you want a different language,
open an issue; the mediator API supports every language jw.org publishes in.

## Caveats

- Items that have neither an MP3 sibling nor a streamable video file are
  dropped on load — not included in the catalog at all.
- When the ffmpeg fallback runs, the server fetches the whole video file
  to extract its audio track; for a 1-hour broadcast that's ~65 MB of
  video to yield ~15 MB of audio. Your Music Assistant host's bandwidth
  and CPU bear that cost.
- jw.org occasionally restructures its video library tree. When the
  mediator API changes, a provider update fixes it.
- The provider caches the category tree for 24 hours and each leaf's
  track list for 1 hour. New releases appear in Music Assistant on cache
  expiry or on a provider reload.

## Credits

Built against the publicly-documented behaviour of jw.org's mediator API,
the same one its own site player uses. No external Python dependencies.

## License

Apache-2.0. See [LICENSE](LICENSE).
