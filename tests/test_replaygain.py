"""ReplayGain: BS.1770 gating math, tagio round-trips (MP3 + Opus), ffmpeg
measurement on real tones, the standardize/import/audit integration, and the
/api/album payload the player reads."""
import subprocess
from pathlib import Path

import pytest
from mutagen.id3 import ID3, TXXX

import audit
import replaygain
import settings as settings_mod
import tagio
from conftest import make_audio, make_mp3, make_opus


def _tone(path: Path, db: float, duration: float = 3.0,
          codec=("-c:a", "libmp3lame", "-q:a", "0")):
    """A stereo 1 kHz tone at *db* below the generator's default level. MP3s are
    V0: LAME's default 128k CBR audibly shaves ~0.4 dB off a pure tone, which is
    real (and why import measures the encoded output) but noise for these tests."""
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"sine=frequency=1000:duration={duration}:sample_rate=48000",
         "-af", f"volume={db}dB", "-ac", "2", *codec, str(path)],
        check=True)
    return path


def _opus_tone(path, db, duration=3.0):
    return _tone(path, db, duration, codec=("-c:a", "libopus", "-b:a", "128k"))


VALUES = {"track_gain": -6.54, "track_peak": 0.988123,
          "album_gain": -7.1, "album_peak": 0.999}


# ── Gating math (pure) ────────────────────────────────────────────────────────

def test_integrated_constant_blocks():
    e = replaygain._energy(-20.0)
    assert replaygain.integrated_loudness([e] * 50) == pytest.approx(-20.0)


def test_integrated_relative_gate_drops_quiet_blocks():
    loud = [replaygain._energy(-20.0)] * 50
    quiet = [replaygain._energy(-45.0)] * 50       # > 10 LU under the mean → gated
    assert replaygain.integrated_loudness(loud + quiet) == pytest.approx(-20.0, abs=0.01)


def test_integrated_empty_is_none():
    assert replaygain.integrated_loudness([]) is None


def test_relative_gate_ignores_a_much_quieter_track():
    """BS.1770: blocks > 10 LU under the gated mean don't count, so a near-silent
    hidden track can't drag an album's gain up."""
    loud = [replaygain._energy(-14.0)] * 100
    hidden = [replaygain._energy(-40.0)] * 100
    assert replaygain.integrated_loudness(loud + hidden) == pytest.approx(-14.0, abs=0.01)


# ── tagio round-trips ─────────────────────────────────────────────────────────

@pytest.mark.ffmpeg
def test_mp3_roundtrip_v23_and_replaces_case_variants(tmp_path):
    p = tmp_path / "a.mp3"
    make_mp3(p)
    t = ID3(p, translate=False)
    t.add(TXXX(encoding=1, desc="replaygain_track_gain", text="+1.00 dB"))
    t.save(p, v2_version=3, v1=0)

    tagio.open_audio(p).write_replaygain(VALUES)

    t = ID3(p, translate=False)
    assert t.version[:2] == (2, 3)
    rg_keys = sorted(k for k in t.keys() if k.lower().startswith("txxx:replaygain"))
    assert rg_keys == ["TXXX:REPLAYGAIN_ALBUM_GAIN", "TXXX:REPLAYGAIN_ALBUM_PEAK",
                       "TXXX:REPLAYGAIN_TRACK_GAIN", "TXXX:REPLAYGAIN_TRACK_PEAK"]
    assert str(t["TXXX:REPLAYGAIN_TRACK_GAIN"].text[0]) == "-6.54 dB"
    assert tagio.open_audio(p).read_replaygain() == VALUES
    assert not any(k.startswith("RVA2") for k in t.keys())


@pytest.mark.ffmpeg
@pytest.mark.opus
def test_opus_writes_replaygain_and_r128(tmp_path):
    p = tmp_path / "a.opus"
    make_opus(p)
    tagio.open_audio(p).write_replaygain(VALUES)
    from mutagen.oggopus import OggOpus
    f = OggOpus(str(p))
    assert f["REPLAYGAIN_TRACK_GAIN"] == ["-6.54 dB"]
    # R128 is Q7.8 relative to -23 LUFS: (-6.54 - 5) * 256
    assert f["R128_TRACK_GAIN"] == [str(round((-6.54 - 5) * 256))]
    assert f["R128_ALBUM_GAIN"] == [str(round((-7.1 - 5) * 256))]
    assert tagio.open_audio(p).read_replaygain() == VALUES


@pytest.mark.ffmpeg
@pytest.mark.opus
def test_opus_reads_r128_only(tmp_path):
    p = tmp_path / "a.opus"
    make_opus(p)
    from mutagen.oggopus import OggOpus
    f = OggOpus(str(p))
    f["R128_TRACK_GAIN"] = ["-512"]                 # -2 dB vs -23 → +3 dB vs -18
    f.save()
    vals = tagio.open_audio(p).read_replaygain()
    assert vals["track_gain"] == pytest.approx(3.0)
    assert vals["album_gain"] is None


# ── Measurement on real audio ─────────────────────────────────────────────────

@pytest.mark.ffmpeg
def test_measured_gains_track_level_difference(tmp_path):
    a = _tone(tmp_path / "a.mp3", -6)
    b = _tone(tmp_path / "b.mp3", -12)
    vals = replaygain.analyze_album([a, b])
    ga, gb = vals[a]["track_gain"], vals[b]["track_gain"]
    assert gb - ga == pytest.approx(6.0, abs=0.2)
    album = vals[a]["album_gain"]
    assert vals[b]["album_gain"] == album
    assert ga < album < gb                           # gated mean sits between them
    assert vals[a]["album_peak"] == max(vals[a]["track_peak"], vals[b]["track_peak"])
    # ffmpeg's own integrated figure agrees with our gating of its blocks
    out = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(a),
                          "-af", "ebur128=dualmono=true", "-f", "null", "-"],
                         capture_output=True, text=True).stderr
    i = float(replaygain._SUMMARY_I_RE.search(out).group(1))
    assert ga == pytest.approx(replaygain.REFERENCE_LUFS - i, abs=0.1)


@pytest.mark.ffmpeg
def test_single_track_album_gain_equals_track_gain(tmp_path):
    a = _tone(tmp_path / "a.mp3", -3)
    v = replaygain.analyze_album([a])[a]
    assert v["album_gain"] == v["track_gain"]
    assert v["album_peak"] == v["track_peak"]


@pytest.mark.ffmpeg
def test_silence_gets_no_gain(tmp_path):
    p = tmp_path / "s.mp3"
    make_mp3(p, duration=1.0)                        # anullsrc → digital silence
    v = replaygain.analyze_album([p])[p]
    assert v["track_gain"] is None and v["album_gain"] is None


@pytest.mark.ffmpeg
@pytest.mark.opus
def test_mixed_format_album(tmp_path):
    a = _tone(tmp_path / "a.mp3", -6)
    b = _opus_tone(tmp_path / "b.opus", -6)
    vals = replaygain.analyze_album([a, b])
    assert vals[a]["track_gain"] == pytest.approx(vals[b]["track_gain"], abs=0.3)


# ── Library scan (standardize step 17) ────────────────────────────────────────

@pytest.mark.ffmpeg
def test_scan_library_is_idempotent_and_catches_added_tracks(tmp_path):
    album = tmp_path / "Band" / "2020 - Rec"
    _tone(album / "01. Band - A.mp3", -6)
    _tone(album / "02. Band - B.mp3", -12)

    assert replaygain.scan_library(tmp_path, dry_run=False)["scanned"] == 1
    first = tagio.open_audio(album / "01. Band - A.mp3").read_replaygain()
    assert first["album_gain"] is not None

    assert replaygain.scan_library(tmp_path, dry_run=False)["scanned"] == 0

    # A merged-in track (no RG yet) makes the whole album stale → rescanned,
    # and the existing tracks' album gain moves. (Kept within 10 LU of the
    # others: anything quieter is correctly dropped by the BS.1770 relative gate.)
    _tone(album / "03. Band - C.mp3", -9)
    assert replaygain.album_needs_scan(sorted(album.glob("*.mp3")))
    assert replaygain.scan_library(tmp_path, dry_run=False)["scanned"] == 1
    after = tagio.open_audio(album / "01. Band - A.mp3").read_replaygain()
    assert after["album_gain"] != first["album_gain"]
    assert after["track_gain"] == first["track_gain"]


@pytest.mark.ffmpeg
def test_scan_library_dry_run_writes_nothing(tmp_path):
    album = tmp_path / "Band" / "2020 - Rec"
    p = _tone(album / "01. Band - A.mp3", -6)
    assert replaygain.scan_library(tmp_path, dry_run=True)["scanned"] == 1
    assert replaygain.read(p) is None


@pytest.mark.ffmpeg
def test_inconsistent_album_values_need_scan(tmp_path):
    a = _tone(tmp_path / "a.mp3", -6)
    b = _tone(tmp_path / "b.mp3", -6)
    tagio.open_audio(a).write_replaygain(VALUES)
    tagio.open_audio(b).write_replaygain({**VALUES, "album_gain": -2.0})
    assert replaygain.album_needs_scan([a, b])
    assert "differs" in replaygain.album_issue([a, b])


# ── Import ────────────────────────────────────────────────────────────────────

@pytest.mark.ffmpeg
def test_import_computes_replaygain_over_whole_album(tmp_path):
    from import_tracks import import_tracks
    lib = tmp_path / "lib"
    lib.mkdir()
    cfg = {**settings_mod.DEFAULTS, "compute_replay_gain": True}

    def _src(name, n, db):
        d = tmp_path / name
        p = _tone(d / f"{n:02d}.mp3", db)
        t = ID3()
        for cls, text in (("TIT2", f"Song {n}"), ("TPE1", "Band"), ("TPE2", "Band"),
                          ("TALB", "Rec"), ("TYER", "2020"), ("TRCK", str(n))):
            from mutagen import id3
            t.add(getattr(id3, cls)(encoding=1, text=text))
        t.save(p, v2_version=3, v1=0)
        return d

    import_tracks(_src("disc1", 1, -6), lib, dry_run=False, settings=cfg)
    (track1,) = lib.rglob("*.mp3")
    before = tagio.open_audio(track1).read_replaygain()
    assert before["track_gain"] is not None
    assert before["album_gain"] == before["track_gain"]

    # Merge a quieter track into the same album: album gain is re-derived for
    # the existing track too.
    import_tracks(_src("disc2", 2, -12), lib, dry_run=False, settings=cfg)
    tracks = sorted(lib.rglob("*.mp3"))
    assert len(tracks) == 2
    vals = [tagio.open_audio(t).read_replaygain() for t in tracks]
    assert vals[0]["album_gain"] == vals[1]["album_gain"] != before["album_gain"]


# ── Audit ─────────────────────────────────────────────────────────────────────

def _cats(root):
    cats = set()
    for _f, ai, _files in audit.scan(root):
        cats |= {i.cat for i in ai}
    return cats


@pytest.mark.ffmpeg
def test_audit_flags_missing_replaygain_only_when_enabled(tmp_path):
    album = tmp_path / "Band" / "2020 - Rec"
    p = album / "01. Band - Song.mp3"
    make_audio("mp3", p, title="Song", artist="Band", album_artist="Band",
               album="Rec", date="2020", track="01/1")
    assert "REPLAY_GAIN" not in _cats(tmp_path)

    settings_mod.save(tmp_path, {**settings_mod.load(tmp_path), "compute_replay_gain": True})
    assert "REPLAY_GAIN" in _cats(tmp_path)

    tagio.open_audio(p).write_replaygain(VALUES)
    assert "REPLAY_GAIN" not in _cats(tmp_path)


def test_setting_round_trips(tmp_path):
    assert settings_mod.load(tmp_path)["compute_replay_gain"] is False
    settings_mod.save(tmp_path, {**settings_mod.load(tmp_path), "compute_replay_gain": True})
    assert settings_mod.load(tmp_path)["compute_replay_gain"] is True


# ── Server payload ────────────────────────────────────────────────────────────

@pytest.mark.ffmpeg
def test_api_album_carries_rg(tmp_path):
    from fastapi.testclient import TestClient
    import server
    album = tmp_path / "Band" / "2020 - Rec"
    tagged = album / "01. Band - A.mp3"
    plain = album / "02. Band - B.mp3"
    make_mp3(tagged)
    make_mp3(plain)
    tagio.open_audio(tagged).write_replaygain(VALUES)
    server.set_root(tmp_path)
    c = TestClient(server.app, client=("127.0.0.1", 12345))
    tracks = {Path(t["path"]).name: t
              for t in c.get("/api/album", params={"path": str(album)}).json()["tracks"]}
    assert tracks[tagged.name]["rg"] == VALUES
    assert tracks[plain.name]["rg"] is None
