"""
import_tracks conversion and tag-transfer tests (ffmpeg), plus the pure
cover/fill helpers (which need no audio, only PIL for the resize paths).
"""
from pathlib import Path

import pytest
from mutagen.id3 import ID3
from mutagen.mp3 import MP3

from convert_lossless import _apply_source_tags
from import_tracks import (
    _find_cover,
    _prepare_cover_data,
    convert_to_mp3_progress,
    fill_album_tags,
    fill_track_tags,
)

from conftest import TINY_PNG, make_flac, make_m4a


# ── convert_to_mp3_progress (ffmpeg) ─────────────────────────────────────────

@pytest.mark.ffmpeg
@pytest.mark.parametrize("maker,ext", [(make_flac, ".flac"), (make_m4a, ".m4a")])
def test_convert_to_mp3_progress(tmp_path, maker, ext):
    src = tmp_path / f"track{ext}"
    maker(src)
    dst = tmp_path / "track.mp3"
    events = []

    def progress(name, pct, done=False):
        events.append((name, pct, done))

    ok = convert_to_mp3_progress(src, dst, 192, progress=progress)

    assert ok is True
    info = MP3(dst).info                    # a real decodable MP3 came out
    assert 0.5 < info.length < 2.0
    assert events, "progress callback must be invoked"
    assert events[0][0] == src.name
    assert events[-1] == (src.name, 100, True)


@pytest.mark.ffmpeg
def test_apply_source_tags_carries_flac_tags(tmp_path):
    src = tmp_path / "track.flac"
    make_flac(src, title="Song", artist="Band", albumartist="The Band",
              album="Record", date="2019-06-01", genre="Rock", tracknumber="3/10")
    dst = tmp_path / "track.mp3"
    assert convert_to_mp3_progress(src, dst, 192, progress=lambda *a, **k: None)

    _apply_source_tags(src, dst)

    t = ID3(dst, translate=False)
    assert str(t["TIT2"]) == "Song"
    assert str(t["TPE1"]) == "Band"
    assert str(t["TPE2"]) == "The Band"      # albumartist → TPE2
    assert str(t["TALB"]) == "Record"
    assert str(t["TYER"]) == "2019"          # year extracted from full date
    assert str(t["TCON"]) == "Rock"
    assert str(t["TRCK"]) == "3/10"


# ── fill_album_tags / fill_track_tags (pure) ─────────────────────────────────

@pytest.mark.parametrize("dry_run", [True, False])
def test_fill_album_tags(dry_run):
    group = [
        (Path("a.mp3"), {"TPE1": "Band", "TALB": None, "YEAR": None, "TCON": None}),
        (Path("b.mp3"), {"TPE1": None, "TALB": "Record", "YEAR": None, "TCON": "Rock"}),
    ]
    fill_album_tags(group, "2020 - Record", dry_run)
    a, b = group[0][1], group[1][1]
    assert a["YEAR"] == b["YEAR"] == "2020"   # from the folder label
    assert a["TCON"] == "Unknown" and b["TCON"] == "Rock"
    assert a["TALB"] == "Record"              # propagated from the other track
    assert b["TPE1"] == "Band"
    assert a["ALBUMARTIST"] == b["ALBUMARTIST"] == "Band"


def test_fill_album_tags_year_fallback_1900():
    group = [(Path("a.mp3"), {"YEAR": None})]
    fill_album_tags(group, "No Year Here", False)
    assert group[0][1]["YEAR"] == "1900"


def test_fill_track_tags():
    td = {"TIT2": "Kept"}
    fill_track_tags(Path("01. Artist - Other.mp3"), td, False)
    assert td["TIT2"] == "Kept"                       # existing title wins

    td = {}
    fill_track_tags(Path("01. Artist - My Song.mp3"), td, False)
    assert td["TIT2"] == "My Song"                    # after " - "

    td = {}
    fill_track_tags(Path("07. Numbered Title.mp3"), td, False)
    assert td["TIT2"] == "Numbered Title"             # leading digits stripped

    td = {}
    fill_track_tags(Path("justastem.mp3"), td, False)
    assert td["TIT2"] == "justastem"


@pytest.mark.ffmpeg
def test_import_can_skip_one_album_without_aborting(tmp_path):
    """The graphical preview's album skip flag drops only that album's tracks."""
    from conftest import make_mp3
    from import_tracks import import_tracks
    from webjobs import _apply_entry_edits

    source = tmp_path / "source"
    make_mp3(source / "keep" / "one.mp3", TIT2="One", TPE1="Band", TPE2="Band",
             TALB="Keep", TYER="2020", TRCK="1")
    make_mp3(source / "drop" / "two.mp3", TIT2="Two", TPE1="Band", TPE2="Band",
             TALB="Drop", TYER="2021", TRCK="1")
    library = tmp_path / "library"

    def preview(entries, _has_lossless):
        edited = [{"i": i, "skip": td.get("TALB") == "Drop"}
                  for i, (_path, td) in enumerate(entries)]
        _apply_entry_edits(entries, edited)
        return True

    import_tracks(source, library, dry_run=False, preview_fn=preview)

    assert list((library / "Band" / "2020 - Keep").glob("*.mp3"))
    assert not (library / "Band" / "2021 - Drop").exists()


def test_codec_label_preserves_brand_casing():
    from server import _codec_label

    assert _codec_label(Path("song.opus")) == "Opus"
    assert _codec_label(Path("song.mp3")) == "MP3"


# ── _find_cover / _prepare_cover_data ────────────────────────────────────────

def test_find_cover_prefers_cover_stem(tmp_path):
    (tmp_path / "aaa.png").write_bytes(TINY_PNG)
    (tmp_path / "cover.jpg").write_bytes(TINY_PNG)
    assert _find_cover(tmp_path) == tmp_path / "cover.jpg"


def test_find_cover_falls_back_to_any_image(tmp_path):
    (tmp_path / "scan.png").write_bytes(TINY_PNG)
    (tmp_path / "notes.txt").write_text("x")
    assert _find_cover(tmp_path) == tmp_path / "scan.png"


def test_find_cover_none(tmp_path):
    (tmp_path / "notes.txt").write_text("x")
    assert _find_cover(tmp_path) is None


def test_prepare_cover_data_normalizes_to_baseline_jpeg(tmp_path):
    # Even a small PNG that needs no resize is re-encoded to baseline JPEG so
    # Rockbox's embedded-art loader (baseline-only) can display it.
    Image = pytest.importorskip("PIL.Image")
    import io
    p = tmp_path / "cover.png"
    p.write_bytes(TINY_PNG)

    data, mime = _prepare_cover_data(p, max_size=500)

    assert mime == "image/jpeg"
    out = Image.open(io.BytesIO(data))
    assert out.format == "JPEG"
    assert not out.info.get("progression")     # baseline, not progressive


def test_prepare_cover_data_resizes_large_image(tmp_path):
    Image = pytest.importorskip("PIL.Image")
    import io
    p = tmp_path / "cover.png"
    Image.new("RGB", (800, 600), (10, 20, 30)).save(p, "PNG")

    data, mime = _prepare_cover_data(p, max_size=200)

    assert mime == "image/jpeg"               # resize re-encodes as JPEG
    out = Image.open(io.BytesIO(data))
    assert max(out.size) <= 200
    assert not out.info.get("progression")     # baseline, not progressive


def test_prepare_cover_data_unreadable_returns_none(tmp_path):
    assert _prepare_cover_data(tmp_path / "absent.png", 500) is None


# ── Full import run: preserve_* settings parity with standardize step 4 ──────

def _src_track_with_extras(tmp_path):
    """A source album whose track carries every preserve-guarded tag plus junk."""
    from mutagen.id3 import COMM, TCMP, TPOS, TXXX
    from conftest import make_mp3
    src_dir = tmp_path / "src" / "2020 - Rec"
    mp3 = src_dir / "01. Band - Song.mp3"
    make_mp3(mp3, TIT2="Song", TPE1="Band", TPE2="Band",
             TALB="Rec", TYER="2020", TRCK="01/1")
    t = ID3(mp3, translate=False)
    t.add(TXXX(encoding=1, desc="replaygain_track_gain", text="-3.20 dB"))
    t.add(TXXX(encoding=1, desc="iTunSMPB", text=" 00000000 00000210 00000AD4"))
    t.add(TPOS(encoding=1, text="1/2"))
    t.add(TCMP(encoding=1, text="1"))
    t.add(COMM(encoding=1, lang="eng", desc="", text="ripper junk"))
    t.save(mp3, v2_version=3, v1=0)
    return src_dir


def _run_import(tmp_path, settings):
    from import_tracks import import_tracks
    src_dir = _src_track_with_extras(tmp_path)
    lib = tmp_path / "lib"
    lib.mkdir()
    import_tracks(src_dir, lib, dry_run=False, settings=settings)
    out = list(lib.rglob("*.mp3"))
    assert len(out) == 1, "expected exactly one imported track"
    return set(ID3(out[0], translate=False).keys())


@pytest.mark.ffmpeg
def test_import_honors_preserve_settings(tmp_path):
    keys = _run_import(tmp_path, {
        "preserve_replay_gain": True, "preserve_tcmp": True,
        "preserve_disc_numbers": True, "preserve_gapless": True,
    })
    assert "TXXX:replaygain_track_gain" in keys
    assert "TXXX:iTunSMPB" in keys
    assert "TPOS" in keys
    assert "TCMP" in keys
    assert not any(k.startswith("COMM") for k in keys), "junk must still go"


@pytest.mark.ffmpeg
def test_import_strips_when_preserve_off(tmp_path):
    keys = _run_import(tmp_path, {
        "preserve_replay_gain": False, "preserve_tcmp": False,
        "preserve_disc_numbers": False, "preserve_gapless": False,
    })
    assert not any(k.startswith("TXXX") for k in keys)
    assert "TPOS" not in keys and "TCMP" not in keys


def test_rip_preview_entries_are_normalized():
    """Disc metadata (MusicBrainz) carries typographic apostrophes; the pre-rip
    review must already show the ASCII form the import will write."""
    import webjobs
    meta = {"artist": "Elvis Presley", "album": "Elvis’ Jams", "year": "1970",
            "tracks": ["It’s My Way / This Time / I Can’t Stop Loving You (studio jam)"]}
    (_, td), (_, td2) = webjobs._rip_preview_entries(meta, 2)
    assert td["TIT2"] == "It's My Way / This Time / I Can't Stop Loving You (studio jam)"
    assert td["TALB"] == td2["TALB"] == "Elvis' Jams"
    assert td2["TIT2"] == ""


# ── Opus sources: copied verbatim, never re-encoded ──────────────────────────

def _packet_md5(path) -> str:
    """MD5 of the audio *packets* (stream copy, no decode) — equal iff the
    encoded audio is bit-identical, regardless of the comment header."""
    import subprocess
    out = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path),
         "-map", "0:a", "-c:a", "copy", "-f", "md5", "-"],
        capture_output=True, text=True, check=True)
    return out.stdout.strip()


@pytest.mark.ffmpeg
@pytest.mark.opus
@pytest.mark.parametrize("preserve", [False, True])
def test_import_copies_opus_without_reencoding(tmp_path, preserve):
    from mutagen.oggopus import OggOpus
    from conftest import make_opus
    from import_tracks import import_tracks

    src = tmp_path / "src" / "2021 - Rec" / "song.opus"
    make_opus(src, title="Song", artist="Band", albumartist="Band",
              album="Rec", date="2021", tracknumber="3", discnumber="1",
              replaygain_track_gain="-3.20 dB", comment="ripper junk",
              encoder="some tool")
    before = src.read_bytes()
    lib = tmp_path / "lib"
    lib.mkdir()
    import_tracks(src.parent, lib, dry_run=False, settings={
        "preserve_replay_gain": preserve, "preserve_disc_numbers": preserve})

    assert src.read_bytes() == before, "source must never be modified"
    out = list(lib.rglob("*.opus"))
    assert len(out) == 1 and not list(lib.rglob("*.mp3"))
    dst = out[0]
    assert dst.relative_to(lib).as_posix() == "Band/2021 - Rec/01. Band - Song.opus"
    assert _packet_md5(dst) == _packet_md5(src), "audio must not be re-encoded"

    tags = OggOpus(str(dst))
    assert tags["TITLE"] == ["Song"] and tags["TRACKNUMBER"] == ["01"]
    assert tags["TRACKTOTAL"] == ["1"]
    assert "COMMENT" not in tags and "ENCODER" not in tags, "junk must go"
    assert ("REPLAYGAIN_TRACK_GAIN" in tags) is preserve
    assert ("DISCNUMBER" in tags) is preserve


def test_opus_is_an_import_extension():
    from import_tracks import IMPORT_AUDIO_EXTENSIONS
    assert ".opus" in IMPORT_AUDIO_EXTENSIONS
