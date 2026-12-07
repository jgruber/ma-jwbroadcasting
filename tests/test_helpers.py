"""
Unit tests for the helpers module.

Fixtures are captured from the real mediator endpoint; the tests run
without touching the network by feeding the raw JSON to the parsing
functions directly.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from jwbroadcasting.helpers import (
    VideoFile,
    _first_image_url,
    _parse_int,
    _sorted_video_files,
    _url_is_allowed,
    audio_key_for,
    decode_track_id,
    encode_album_id,
    encode_artist_id,
    encode_track_id,
    extract_audio_file,
    select_smallest_video,
)

FIXTURES = Path(__file__).parent / "fixtures"


def _load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


# ---------- URL allowlist ----------


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("https://cfp2.jw-cdn.org/a/e3089c/1/o/jwb-143_E_01.mp3", True),
        ("https://b.jw-cdn.org/apis/mediator/v1/categories/E/X", True),
        ("https://www.jw.org/en/library/videos/", True),
        ("https://sub.jw-cdn.org/foo", True),
        ("https://evil.example/mp3", False),
        ("ftp://cfp2.jw-cdn.org/a.mp3", False),
        ("", False),
        ("not-a-url", False),
        ("https:///path", False),
    ],
)
def test_url_allowlist(url: str, allowed: bool) -> None:  # noqa: FBT001
    """Allow jw.org / jw-cdn.org hosts over http(s); deny everything else."""
    assert _url_is_allowed(url) is allowed


# ---------- naturalKey → _AUDIO swap ----------


@pytest.mark.parametrize(
    ("video_key", "expected"),
    [
        ("pub-jwb-143_1_VIDEO", "pub-jwb-143_1_AUDIO"),
        ("docid-1011214_1_VIDEO", "docid-1011214_1_AUDIO"),
        # _VIDEO appearing earlier in the key must not be touched; only
        # the trailing one gets swapped. This hypothetical key tests that.
        ("pub-x_VIDEO_things_1_VIDEO", "pub-x_VIDEO_things_1_AUDIO"),
        # Non-video keys yield None — the caller skips the fast path.
        ("pub-jwb-143_1_AUDIO", None),
        ("random-string", None),
        ("", None),
    ],
)
def test_audio_key_for(video_key: str, expected: str | None) -> None:
    """Only the trailing _VIDEO is swapped; other patterns return None."""
    assert audio_key_for(video_key) == expected


# ---------- smallest-video selection ----------


def test_select_smallest_video_prefers_sized() -> None:
    """Pick the smallest byte-sized entry even when a zero-sized one exists."""
    files = (
        VideoFile(url="https://cfp2.jw-cdn.org/a.mp4", mimetype="video/mp4", filesize=0, label=""),
        VideoFile(
            url="https://cfp2.jw-cdn.org/240.mp4",
            mimetype="video/mp4",
            filesize=67_000_000,
            label="240p",
        ),
        VideoFile(
            url="https://cfp2.jw-cdn.org/144.3gp",
            mimetype="video/3gpp",
            filesize=116_000_000,
            label="144p",
        ),
        VideoFile(
            url="https://cfp2.jw-cdn.org/360.mp4",
            mimetype="video/mp4",
            filesize=176_000_000,
            label="360p",
        ),
    )
    smallest = select_smallest_video(files)
    assert smallest is not None
    assert smallest.label == "240p"


def test_select_smallest_video_falls_back_to_unsized() -> None:
    """When every entry has filesize 0, the first one is returned as best guess."""
    files = (
        VideoFile(url="https://cfp2.jw-cdn.org/a.mp4", mimetype="video/mp4", filesize=0, label=""),
        VideoFile(url="https://cfp2.jw-cdn.org/b.mp4", mimetype="video/mp4", filesize=0, label=""),
    )
    smallest = select_smallest_video(files)
    assert smallest is files[0]


def test_select_smallest_video_empty() -> None:
    """An empty file list has no smallest entry."""
    assert select_smallest_video(()) is None


def test_sorted_video_files_drops_disallowed_hosts() -> None:
    """A URL on a non-allowed host is dropped even if the mime says video/mp4."""
    files: list[dict[str, Any]] = [
        {
            "progressiveDownloadURL": "https://evil.example/a.mp4",
            "mimetype": "video/mp4",
            "filesize": 1,
            "label": "144p",
        },
        {
            "progressiveDownloadURL": "https://cfp2.jw-cdn.org/good.mp4",
            "mimetype": "video/mp4",
            "filesize": 2,
            "label": "240p",
        },
    ]
    result = _sorted_video_files(files)
    assert len(result) == 1
    assert result[0].label == "240p"


def test_sorted_video_files_from_fixture() -> None:
    """Real mediator payload produces the expected ordered VideoFile tuple."""
    video_item = _load("item_video.json")["media"][0]
    sorted_files = _sorted_video_files(video_item["files"])
    # jw.org publishes 144p (3gp), 240p / 360p / 480p / 720p (mp4). The
    # 240p mp4 is smallest by filesize despite the higher label number.
    assert len(sorted_files) == 5
    assert all(f.filesize > 0 for f in sorted_files)
    smallest = select_smallest_video(sorted_files)
    assert smallest is not None
    assert smallest.label == "240p"


# ---------- audio-variant extraction ----------


def test_extract_audio_file_from_fixture() -> None:
    """A real _AUDIO response yields the known MP3 URL and mime."""
    audio_item = _load("item_audio.json")["media"][0]
    extracted = extract_audio_file(audio_item)
    assert extracted is not None
    url, size = extracted
    assert url == "https://cfp2.jw-cdn.org/a/e3089c/1/o/jwb-143_E_01.mp3"
    assert size > 40_000_000  # ~44MB per the live response


def test_extract_audio_file_rejects_disallowed_host() -> None:
    """An audio file served off a disallowed host is dropped entirely."""
    media = {
        "files": [
            {
                "progressiveDownloadURL": "https://evil.example/a.mp3",
                "mimetype": "audio/mpeg",
                "filesize": 1,
            }
        ]
    }
    assert extract_audio_file(media) is None


def test_extract_audio_file_empty_media() -> None:
    """An item with no files returns None."""
    assert extract_audio_file({}) is None
    assert extract_audio_file({"files": []}) is None


# ---------- image URL extraction ----------


def test_first_image_url_list() -> None:
    """Prefers the first allow-listed URL in a list-shaped images field."""
    images = [
        {"url": "ftp://cfp2.jw-cdn.org/x.jpg"},  # disallowed scheme
        {"url": "https://cfp2.jw-cdn.org/good.jpg"},
    ]
    assert _first_image_url(images) == "https://cfp2.jw-cdn.org/good.jpg"


def test_first_image_url_dict() -> None:
    """Accepts dict-shaped images and returns the first allow-listed one."""
    images = {"thumb": {"url": "https://cfp2.jw-cdn.org/t.jpg"}}
    assert _first_image_url(images) == "https://cfp2.jw-cdn.org/t.jpg"


def test_first_image_url_none_for_bad_shape() -> None:
    """A malformed images field yields None, never a crash."""
    assert _first_image_url(None) is None
    assert _first_image_url("just a string") is None
    assert _first_image_url([]) is None


# ---------- id codec ----------


def test_track_id_roundtrip() -> None:
    """encode_track_id ↔ decode_track_id round-trips a known payload."""
    encoded = encode_track_id("StudioMonthlyPrograms", "pub-jwb-143_1_VIDEO")
    leaf, natural = decode_track_id(encoded)
    assert leaf == "StudioMonthlyPrograms"
    assert natural == "pub-jwb-143_1_VIDEO"


@pytest.mark.parametrize(
    "bad",
    ["", "no-pipe-here", "|missing-leaf", "missing-natural|", "|"],
)
def test_decode_track_id_rejects_malformed(bad: str) -> None:
    """Malformed ids raise ValueError, not an opaque crash."""
    with pytest.raises(ValueError, match="invalid jwbroadcasting track id"):
        decode_track_id(bad)


def test_encode_album_artist_are_identity() -> None:
    """Browse ids are the category keys themselves."""
    assert encode_album_id("StudioTalks") == "StudioTalks"
    assert encode_artist_id("VODStudio") == "VODStudio"


# ---------- int parsing ----------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (42, 42),
        ("42", 42),
        (42.7, 42),
        (None, 0),
        ("not-a-number", 0),
        ({}, 0),
    ],
)
def test_parse_int(value: object, expected: int) -> None:
    """_parse_int returns the parsed int or the default on non-numeric input."""
    assert _parse_int(value) == expected
