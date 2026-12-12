"""
ReplayGain 2.0 analysis — measure loudness with ffmpeg, write tags through tagio.

Loudness is ITU-R BS.1770 / EBU R128 integrated loudness, measured by ffmpeg's
``ebur128`` filter (ffmpeg is already a hard dependency; no rsgain/loudgain).
Gains target the ReplayGain 2.0 reference of -18 LUFS; peaks are *true* peaks
(4x oversampled), the conservative choice for clip prevention.

Album gain is not an average of track gains: BS.1770 integrated loudness is a
*gated* mean over 400 ms blocks, so the album figure must gate the blocks of the
whole album together. ffmpeg logs every block's loudness ("M:", one line per
100 ms step), so each track is decoded once and its block energies are kept; the
album value is the same gating run over all tracks' blocks. That is exactly
libebur128's "loudness of multiple states", with one decode per track instead of
a second concatenated pass. Track loudness goes through the same function, so a
one-track album gets album gain == track gain.

Tags are written by the tagio backends (`AudioTags.write_replaygain`): MP3 as
TXXX:REPLAYGAIN_* in ID3v2.3; Opus as REPLAYGAIN_* plus the RFC 7845 R128_*.

Public surface:
  available()                      -> bool   ffmpeg present
  measure(path)                    -> Measurement
  analyze_album(paths, ...)        -> {path: values}   (tagio.RG_KEYS dict)
  read(path)                       -> values | None    (mtime-cached; for the UI)
  album_needs_scan(paths)          -> bool
  album_issue(paths)               -> str | None       (audit message)
  scan_album(folder, ...)          -> bool              (measure + write one album)
  scan_library(root, dry_run, ...) -> stats             (standardize step 17)
"""
from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import tagio
from chars import audio_files

REFERENCE_LUFS = -18.0          # ReplayGain 2.0
_ABS_GATE = -70.0               # BS.1770 absolute gate (LUFS)
_REL_GATE = -10.0               # relative gate (LU below the ungated mean)
_ALBUM_TOLERANCE = 0.005        # album values "agree" across tracks within this

_M_RE = re.compile(r"\bM:\s*(-?inf|-?\d+(?:\.\d+)?)")
_SUMMARY_PEAK_RE = re.compile(r"True peak:\s*\n\s*Peak:\s*(-?inf|-?\d+(?:\.\d+)?)\s*dBFS")
_SUMMARY_I_RE = re.compile(r"Integrated loudness:\s*\n\s*I:\s*(-?inf|-?\d+(?:\.\d+)?)\s*LUFS")


def available() -> bool:
    return shutil.which("ffmpeg") is not None


@dataclass
class Measurement:
    """One track's analysis. *energies* are the per-400ms-block mean-square
    values (linear) that survive the absolute gate; *peak* is linear."""
    path: Path
    energies: list[float] = field(default_factory=list)
    peak: float | None = None
    error: str | None = None


def _energy(lufs: float) -> float:
    return 10 ** ((lufs + 0.691) / 10)


def _lufs(energy: float) -> float:
    return -0.691 + 10 * math.log10(energy)


def integrated_loudness(energies: list[float]) -> float | None:
    """BS.1770 integrated loudness of absolute-gated block *energies*: drop
    blocks more than 10 LU below their mean, average what's left. None when
    nothing survives (silence, or audio shorter than one 400 ms block)."""
    if not energies:
        return None
    threshold = _lufs(sum(energies) / len(energies)) + _REL_GATE
    kept = [e for e in energies if _lufs(e) > threshold]
    if not kept:
        return None
    return _lufs(sum(kept) / len(kept))


def _num(text: str) -> float:
    return float("-inf") if text.endswith("inf") else float(text)


def measure(path: Path) -> Measurement:
    """Decode *path* once through ebur128 and collect its blocks + true peak."""
    path = Path(path)
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-nostdin", "-i", str(path),
           "-map", "0:a:0", "-vn",
           "-af", "ebur128=peak=true:dualmono=true:framelog=info",
           "-f", "null", "-"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              errors="replace", timeout=1800)
    except (OSError, subprocess.TimeoutExpired) as e:
        return Measurement(path, error=str(e))
    log = proc.stderr
    if proc.returncode != 0:
        tail = log.strip().splitlines()[-1:] or ["ffmpeg failed"]
        return Measurement(path, error=tail[0])

    energies = []
    for m in _M_RE.finditer(log):
        v = _num(m.group(1))
        if v > _ABS_GATE:
            energies.append(_energy(v))
    peak = None
    pm = _SUMMARY_PEAK_RE.search(log)
    if pm:
        db = _num(pm.group(1))
        peak = 0.0 if db == float("-inf") else 10 ** (db / 20)
    if not energies and peak is None and not _SUMMARY_I_RE.search(log):
        return Measurement(path, error="no ebur128 output")
    return Measurement(path, energies=energies, peak=peak)


def _gain(lufs: float | None) -> float | None:
    return None if lufs is None else round(REFERENCE_LUFS - lufs, 2)


def _workers() -> int:
    return max(1, min(4, os.cpu_count() or 1))


def analyze_album(paths, *, cancelled=None) -> dict[Path, dict] | None:
    """Measure every track of one album (in parallel) and derive the full
    ReplayGain set for each. Returns None if cancelled or any track failed to
    decode — a partial album must not get an album gain."""
    paths = [Path(p) for p in paths]
    if not paths:
        return {}

    def _one(p):
        if cancelled and cancelled():
            return Measurement(p, error="cancelled")
        return measure(p)

    with ThreadPoolExecutor(max_workers=_workers()) as pool:
        results = list(pool.map(_one, paths))
    if cancelled and cancelled():
        return None
    failed = [m for m in results if m.error]
    if failed:
        for m in failed:
            print(f"    ERROR measuring {m.path.name}: {m.error}")
        return None

    all_energies = [e for m in results for e in m.energies]
    album_gain = _gain(integrated_loudness(all_energies))
    peaks = [m.peak for m in results if m.peak is not None]
    album_peak = round(max(peaks), 6) if peaks else None

    out = {}
    for m in results:
        out[m.path] = {
            "track_gain": _gain(integrated_loudness(m.energies)),
            "track_peak": None if m.peak is None else round(m.peak, 6),
            "album_gain": album_gain,
            "album_peak": album_peak,
        }
    return out


# ── Reading back ──────────────────────────────────────────────────────────────

_READ_CACHE: dict[str, tuple[tuple[int, int], dict | None]] = {}


def _read_raw(path: Path) -> dict | None:
    a = tagio.open_audio(path)
    if a is None:
        return None
    try:
        return a.read_replaygain()
    except Exception:
        return None


def read(path) -> dict | None:
    """The file's ReplayGain values, or None when it carries none. Cached on
    (mtime, size) — cheap enough for every /api/album request."""
    p = Path(path)
    try:
        st = p.stat()
    except OSError:
        return None
    sig = (st.st_mtime_ns, st.st_size)
    hit = _READ_CACHE.get(str(p))
    if hit and hit[0] == sig:
        return hit[1]
    vals = _read_raw(p)
    if vals is not None and all(v is None for v in vals.values()):
        vals = None
    _READ_CACHE[str(p)] = (sig, vals)
    return vals


def _album_state(paths) -> tuple[int, bool]:
    """(tracks missing a value, whether album values disagree across tracks)."""
    missing = 0
    gains, peaks = [], []
    for p in paths:
        v = _read_raw(Path(p)) or {}
        if v.get("track_peak") is None or v.get("album_gain") is None:
            missing += 1
            continue
        gains.append(v["album_gain"])
        if v.get("album_peak") is not None:
            peaks.append(v["album_peak"])
    disagree = any(max(vs) - min(vs) > _ALBUM_TOLERANCE
                   for vs in (gains, peaks) if vs)
    return missing, disagree


def album_needs_scan(paths) -> bool:
    """True when an album is missing ReplayGain on any track, or its album
    values disagree — the cheap tell that tracks were added/replaced since the
    last scan (an import merge, a re-encode)."""
    missing, disagree = _album_state(paths)
    return bool(missing or disagree)


def album_issue(paths) -> str | None:
    """Audit message for an album's ReplayGain state, or None when complete."""
    paths = list(paths)
    missing, disagree = _album_state(paths)
    if missing:
        return f"Missing ReplayGain on {missing} of {len(paths)} track(s)"
    if disagree:
        return "Album gain differs between tracks (album changed since last scan)"
    return None


# ── Writing ───────────────────────────────────────────────────────────────────

def scan_album(folder: Path, *, cancelled=None) -> bool:
    """Measure one album folder and write ReplayGain to every track. Returns
    True when all tracks were written."""
    tracks = audio_files(folder)
    if not tracks:
        return True
    values = analyze_album(tracks, cancelled=cancelled)
    if values is None:
        return False
    ok = True
    for path, vals in values.items():
        try:
            a = tagio.open_audio(path)
            if a is None:
                raise ValueError("unreadable")
            a.write_replaygain(vals)
        except Exception as e:
            print(f"    ERROR writing {path.name}: {e}")
            ok = False
    album = next(iter(values.values()), {})
    if album.get("album_gain") is not None:
        print(f"    album gain {album['album_gain']:+.2f} dB, "
              f"peak {album['album_peak']:.3f}")
    return ok


def _album_folders(root: Path) -> list[Path]:
    seen: dict[Path, None] = {}
    for f in audio_files(root, recursive=True):
        seen.setdefault(f.parent, None)
    return sorted(seen)


def scan_library(root: Path, dry_run: bool, *, force: bool = False,
                 cancelled=None, progress=None) -> dict:
    """Compute ReplayGain for every album under *root* that needs it (all of
    them with *force*). *progress(done, total)* is called per album."""
    stats = {"scanned": 0, "already_ok": 0, "errors": 0}
    if not available():
        print("  ffmpeg not found — skipping ReplayGain analysis.")
        stats["errors"] += 1
        return stats
    folders = _album_folders(root)
    for i, folder in enumerate(folders):
        if cancelled and cancelled():
            print("\n  Cancelled.")
            break
        if progress:
            progress(i, len(folders))
        tracks = audio_files(folder)
        if not force and not album_needs_scan(tracks):
            stats["already_ok"] += 1
            continue
        try:
            rel = folder.relative_to(root)
        except ValueError:
            rel = folder
        print(f"  {rel}  ({len(tracks)} track(s))")
        if dry_run:
            stats["scanned"] += 1
            continue
        if scan_album(folder, cancelled=cancelled):
            stats["scanned"] += 1
        elif not (cancelled and cancelled()):
            stats["errors"] += 1
    if progress:
        progress(len(folders), len(folders))

    verb = "Would scan" if dry_run else "Scanned"
    if stats["scanned"] == 0 and stats["errors"] == 0:
        print("  All albums already have ReplayGain tags.")
    else:
        parts = [f"{verb}: {stats['scanned']}"]
        if stats["already_ok"]:
            parts.append(f"Already OK: {stats['already_ok']}")
        if stats["errors"]:
            parts.append(f"Errors: {stats['errors']}")
        print("\n  " + "  ".join(parts))
    return stats
