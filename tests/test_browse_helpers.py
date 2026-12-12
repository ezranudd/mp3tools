"""
Pure-function tests for browse.py helpers (no ffmpeg).
"""
import pytest

import browse
from browse import _fmt_dur, _track_label

from conftest import make_opus


def test_fmt_dur():
    assert _fmt_dur(None) == ""
    assert _fmt_dur(0) == ""
    assert _fmt_dur(-3) == ""
    assert _fmt_dur(59.9) == "0:59"
    assert _fmt_dur(61) == "1:01"
    assert _fmt_dur(3661) == "61:01"   # minutes keep growing — no hours unit


def test_track_label_fallbacks():
    assert _track_label({}, "file.mp3") == "file.mp3"          # no title → filename
    assert _track_label({"title": "T"}, "x") == "T"            # no track number
    assert _track_label({"title": "T", "track": "3/12"}, "x") == "03. T"
    assert _track_label({"title": "T", "track": "12"}, "x") == "12. T"
    assert _track_label({"title": "T", "track": "A1"}, "x") == "A1. T"  # non-digit kept as-is


# ── Opus support: discovery + tagio-routed read/write (needs ffmpeg libopus) ──

@pytest.mark.ffmpeg
@pytest.mark.opus
def test_browse_discovers_and_reads_opus(tmp_path):
    album = tmp_path / "A" / "2020 - X"
    album.mkdir(parents=True)
    p = album / "01. A - T.opus"
    make_opus(p, title="T", artist="A", albumartist="A", album="X",
              date="2020", genre="Rock", tracknumber="1")
    # Discovery (_mp3s → audio_files) includes .opus
    assert browse._mp3s(album) == [p]
    # read_tags routes through tagio for .opus
    tags = browse.read_tags(p)
    assert tags["title"] == "T" and tags["artist"] == "A" and tags["year"] == "2020"


@pytest.mark.ffmpeg
@pytest.mark.opus
def test_browse_writes_opus_tags(tmp_path):
    p = tmp_path / "01. A - T.opus"
    make_opus(p, title="Old", artist="A", album="X", tracknumber="1")
    browse.write_tags(p, {"TIT2": "New Title", "TPE1": "New Artist"})
    tags = browse.read_tags(p)
    assert tags["title"] == "New Title" and tags["artist"] == "New Artist"
