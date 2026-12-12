#!/usr/bin/env python3
"""
Import tracks from a source directory into a music library.

Reads each source file's tags (MP3 / Opus / lossless), fills any that are
missing, normalizes all tags, then places each file into LIBRARY under:

  LIBRARY/Album Artist/YEAR - Album/XX. Artist - Title.<ext>

Lossy sources (MP3, Opus) are copied byte-for-byte — the audio is never
re-encoded; only their tags are rewritten. Lossless sources are encoded to
the chosen encoding.py profile. Source files are never modified. All required tags are written to
each copy so that running audit.py on the library reports no issues.
"""

import argparse
import re
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path
from mutagen import File as _AudioFile

import settings as settings_mod
import encoding
import tagio
from fetch_art import DEFAULT_JPEG_QUALITY, normalize_cover_art
from convert_lossless import (
    LOSSLESS_EXTENSIONS, find_lossless, read_lossless_tags,
    read_cue_tracks, has_lame_header, _has_lame_binary, _lame_pipe,
    _opus_convert, _valid_opus, _decode_args,
)
from chars import (
    extract_year,
    normalize as normalize_string,
    parse_track,
    sanitize as sanitize_name,
)
from standardize import _is_gapless_key, _is_replay_gain_key
from mutagen.mp3 import MP3 as _MP3Info
from mutagen.id3 import (
    ID3, ID3NoHeaderError,
    TPE1, TIT2, TALB, TYER, TCON, TRCK,
    TPE2, APIC,
)


# ── Constants ─────────────────────────────────────────────────────────────────

KEEP_TAGS = {"TPE1", "TPE2", "TIT2", "TALB", "TYER", "TCON", "TRCK"}
# TPE2 is the canonical album artist frame. The TXXX variants are legacy —
# read them for migration but never write them.
ALBUM_ARTIST_KEYS = (
    "TPE2",
    "TXXX:album artist",
    "TXXX:ALBUMARTIST",
    "TXXX:ALBUM ARTIST",
    "TXXX:AlbumArtist",
    "TXXX:Album Artist",
)
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
# Lossy formats an import copies verbatim (no re-encode — lossy→lossy is never done).
COPY_EXTENSIONS = {".mp3", ".opus"}
# Audio formats an import can read from a source folder (copied + the lossless set).
IMPORT_AUDIO_EXTENSIONS = COPY_EXTENSIONS | LOSSLESS_EXTENSIONS

# Vorbis comments a copied Opus file keeps (the KEEP_TAGS equivalent); the
# preserve_* settings widen it exactly as they do for MP3 frames.
OPUS_KEEP_COMMENTS = {"TITLE", "ARTIST", "ALBUMARTIST", "ALBUM", "DATE", "GENRE",
                      "TRACKNUMBER", "TRACKTOTAL", "TOTALTRACKS"}
OPUS_DISC_COMMENTS = {"DISCNUMBER", "DISCTOTAL", "TOTALDISCS"}

TAG_NAMES = {
    "TPE1": "Artist", "ALBUMARTIST": "Album Artist", "TIT2": "Title", "TALB": "Album",
    "YEAR": "Year",   "TCON": "Genre", "TRCK": "Track",
}
ALBUM_TAGS = ("TPE1", "ALBUMARTIST", "TALB", "YEAR", "TCON")
TRACK_TAGS = ("TIT2",)   # TRCK is computed, not prompted


# ── Helpers ───────────────────────────────────────────────────────────────────

def _natural_key(s: str) -> tuple:
    """Split a string into digit/non-digit chunks so that '2' sorts before
    '10' and 'CD2' before 'CD10'. Each chunk is a uniformly-typed 3-tuple so
    keys are always comparable (no int-vs-str TypeError)."""
    out = []
    for tok in re.findall(r"\d+|\D+", s.lower()):
        if tok.isdigit():
            out.append((0, int(tok), ""))
        else:
            out.append((1, 0, tok))
    return tuple(out)


def _disc_track_nums(td: dict) -> tuple[int, int]:
    """(disc, track) from TPOS/TRCK. Missing disc → 1; missing track → large
    sentinel so untagged files fall to the natural-filename tiebreak."""
    disc_raw = (td.get("TPOS") or "1").split("/")[0].strip()
    trck_raw = (td.get("TRCK") or "").split("/")[0].strip()
    try:
        disc = int(disc_raw)
    except ValueError:
        disc = 1
    try:
        track = int(trck_raw)
    except ValueError:
        track = 10**9
    return disc, track


def merge_order_key(source: Path, src: Path, td: dict) -> list:
    """Discovery sort key that keeps merged albums in a robust, predictable
    order. A folder's own files always come before its subfolders' files, so
    "Bonus Tracks" / "CD2" subfolders append after the parent / "CD1" tracks
    instead of interleaving in the middle. Folders and filenames sort
    naturally, and within a single folder tracks order by disc then track
    number (falling back to natural filename order)."""
    try:
        rel = src.relative_to(source)
    except ValueError:
        rel = Path(src.name)
    parts = rel.parts or (src.name,)
    disc, track = _disc_track_nums(td)
    # Directory components first (marker 1), then the file leaf (marker 0).
    # Comparing a leaf (0, …) against a sibling directory (1, …) short-circuits
    # on the marker, so a folder's files always precede its subfolders' files.
    key = [(1, _natural_key(p)) for p in parts[:-1]]
    key.append((0, disc, track, _natural_key(parts[-1])))
    return key


def get_input(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        print()
        sys.exit(0)


def load_id3(path: Path) -> ID3:
    """Load raw ID3 frames without mutagen's v2.4 translation layer."""
    return ID3(path, translate=False)


def _audio_duration(path: Path) -> float | None:
    try:
        audio = _AudioFile(path)
        if audio and audio.info and audio.info.length:
            return float(audio.info.length)
    except Exception:
        pass
    return None


def _progress_bar(done: float, total: float, width: int = 28) -> str:
    if total <= 0:
        filled = 0
    else:
        filled = min(width, int(width * done / total))
    return "[" + "#" * filled + "-" * (width - filled) + "]"


def _conversion_duration(src: Path, start_time: float | None, end_time: float | None) -> float | None:
    total = _audio_duration(src)
    if start_time is not None and end_time is not None:
        return max(0.01, end_time - start_time)
    if start_time is not None and total is not None:
        return max(0.01, total - start_time)
    return total


def convert_audio_progress(src: Path, dst: Path, profile: encoding.EncodeProfile,
                           start_time: float | None = None,
                           end_time: float | None = None,
                           progress=None) -> bool:
    """Encode src to *dst* per EncodeProfile *profile*, reporting progress via
    callback or CLI progress bar. Tags are re-applied by the caller, so the
    conversion itself need not preserve them.

    Opus uses ffmpeg libopus (gapless is inherent to Ogg Opus). MP3 prefers the
    reference `lame` encoder (correct gapless Xing/LAME header). Those two paths
    report only meaningful start/completion status because their subprocesses do
    not expose progress; the ffmpeg MP3 fallback reports a real percentage when
    source duration is available."""
    if profile.fmt == "opus":
        if progress:
            progress(src.name, None)
        else:
            print(f"    Converting {src.name}…", flush=True)
        ok = _opus_convert(src, dst, profile.opus_bitrate, start_time, end_time)
        if progress:
            progress(src.name, 100, done=True)
        if ok and not _valid_opus(dst):
            print(f"    WARNING: {dst.name} did not probe as valid Opus")
        return ok

    if _has_lame_binary():
        if progress:
            progress(src.name, None)
        else:
            print(f"    Converting {src.name}…", flush=True)
        ok = _lame_pipe(src, dst, profile.lame_args, start_time, end_time)
        if progress:
            progress(src.name, 100, done=True)
        if ok and not has_lame_header(dst):
            print(f"    WARNING: {dst.name} has no valid LAME/Xing gapless header — gapless may break")
        return ok

    # Fallback: no `lame` binary — encode with ffmpeg directly (non-gapless).
    print("    NOTE: `lame` not found — using ffmpeg (gapless header will be "
          "incomplete; install lame for gapless output)")
    if profile.lame_args and profile.lame_args[0] == "-V":
        rate_args = ["-q:a", str(profile.lame_args[1])]
    else:  # ("--cbr", "-b", "N")
        rate_args = ["-b:a", f"{profile.lame_args[-1]}k"]
    duration = _conversion_duration(src, start_time, end_time)
    try:
        cmd = ["ffmpeg", "-hide_banner", "-nostats", "-i", str(src)]
        if start_time is not None:
            cmd += ["-ss", f"{start_time:.6f}"]
        if end_time is not None:
            cmd += ["-to", f"{end_time:.6f}"]
        cmd += [
            "-c:a", "libmp3lame",
            *rate_args,
            "-compression_level", "0",
            "-map", "0:a",
            *_decode_args(src),
            "-map_metadata", "0",
            "-id3v2_version", "3",
            "-f", "mp3",
            "-progress", "pipe:1",
            "-y", str(dst),
        ]
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )

        last_secs = 0.0
        ffmpeg_output: list[str] = []
        if progress:
            progress(src.name, None)
        elif not duration:
            print(f"    Converting {src.name}…", flush=True)
        if proc.stdout:
            for line in proc.stdout:
                line = line.strip()
                if line.startswith("out_time_ms="):
                    try:
                        last_secs = int(line.split("=", 1)[1]) / 1_000_000
                    except ValueError:
                        continue
                    if duration:
                        pct = min(100, int((last_secs / duration) * 100))
                        if progress:
                            progress(src.name, pct)
                        else:
                            bar = _progress_bar(last_secs, duration)
                            print(f"\r    Converting {bar} {pct:3d}%", end="", flush=True)
                elif line == "progress=end":
                    if progress:
                        progress(src.name, 100)
                    elif duration:
                        print(f"\r    Converting {_progress_bar(1, 1)} 100%", end="", flush=True)
                elif line:
                    ffmpeg_output.append(line)
                    ffmpeg_output = ffmpeg_output[-20:]

        rc = proc.wait()
        if progress:
            progress(src.name, 100, done=True)
        elif duration:
            print()
        if rc != 0:
            print(f"    ffmpeg error: {' '.join(ffmpeg_output)[-300:].strip()}")
            return False
        if not has_lame_header(dst):
            print(f"    WARNING: {dst.name} has no LAME/Xing gapless header — gapless may break")
        return True
    except FileNotFoundError:
        print("    ERROR: ffmpeg not found. Install it: sudo apt install ffmpeg")
        return False
    except Exception as e:
        print(f"    ERROR: {e}")
        return False


def convert_to_mp3_progress(src: Path, dst: Path, bitrate: int,
                            start_time: float | None = None,
                            end_time: float | None = None,
                            progress=None) -> bool:
    """Back-compat shim: CBR-MP3 convert with progress at *bitrate* kbps. New code
    calls convert_audio_progress() with an EncodeProfile."""
    profile = encoding.EncodeProfile("mp3-cbr", "mp3", ".mp3", "",
                                     lame_args=("--cbr", "-b", str(bitrate)))
    return convert_audio_progress(src, dst, profile, start_time, end_time, progress)


def album_artist_value(tags: ID3 | None) -> str | None:
    if tags is None:
        return None
    for key in ALBUM_ARTIST_KEYS:
        frame = tags.get(key)
        if frame and hasattr(frame, "text") and frame.text:
            return str(frame.text[0])
    return None


def set_album_artist(tags: ID3, value: str) -> None:
    for key in ALBUM_ARTIST_KEYS:
        if key != "TPE2" and key in tags:
            del tags[key]
    tags["TPE2"] = TPE2(encoding=1, text=value)


# ── Tag reading ────────────────────────────────────────────────────────────────

def read_tags(mp3: Path) -> dict | None:
    """Return a flat tag dict for import, or None on error."""
    try:
        audio = _MP3Info(mp3, ID3=lambda *a, **kw: ID3(*a, translate=False, **kw))
    except Exception as e:
        print(f"  ERROR reading {mp3.name}: {e}")
        return None

    try:
        tags = load_id3(mp3)
    except ID3NoHeaderError:
        tags = None

    def g(k: str) -> str | None:
        if tags is None:
            return None
        f = tags.get(k)
        return str(f.text[0]) if f and hasattr(f, "text") else None

    year_raw = g("TYER") or g("TDRC")
    bitrate  = int(audio.info.bitrate / 1000) if audio.info else None
    return {
        "TPE1": g("TPE1"),
        "ALBUMARTIST": album_artist_value(tags),
        "TIT2": g("TIT2"),
        "TALB": g("TALB"),
        "YEAR": extract_year(year_raw) if year_raw else None,
        "TCON": g("TCON"),
        "TRCK": g("TRCK"),
        "TPOS": g("TPOS"),
        "_MP3_BITRATE": bitrate,
    }


def read_opus_tags(path: Path) -> dict | None:
    """Return the import tag dict for an Opus source (via tagio), or None on error."""
    try:
        a = tagio.open_audio(path)
    except Exception as e:
        a = None
        print(f"  ERROR reading {path.name}: {e}")
    if a is None:
        print(f"  ERROR reading {path.name}: not a valid Ogg Opus file")
        return None
    t = a.read()
    date = t.get("date")
    return {
        "TPE1": t.get("artist"),
        "ALBUMARTIST": t.get("album_artist"),
        "TIT2": t.get("title"),
        "TALB": t.get("album"),
        "YEAR": extract_year(date) if date else None,
        "TCON": t.get("genre"),
        "TRCK": t.get("track"),
        "TPOS": t.get("disc"),
        "_MP3_BITRATE": a.info().get("bitrate_kbps"),
    }


def _strip_opus_comments(path: Path, settings: dict | None) -> None:
    """Drop every Vorbis comment a copied Opus file shouldn't carry into the
    library (incl. its embedded picture — the resolved cover is re-applied after),
    honoring the same preserve_* settings as the MP3 path. Only the comment
    header is rewritten; the audio packets are untouched."""
    from mutagen.oggopus import OggOpus
    keep_rg   = bool(settings and (settings.get("preserve_replay_gain")
                                   or settings.get("compute_replay_gain")))
    keep_tcmp = bool(settings and settings.get("preserve_tcmp"))
    keep = OPUS_KEEP_COMMENTS | (OPUS_DISC_COMMENTS if settings
                                 and settings.get("preserve_disc_numbers") else set())
    audio = OggOpus(str(path))
    for key in list(audio.keys()):
        k = key.upper()
        if (k not in keep
                and not (keep_rg and k.startswith(("REPLAYGAIN_", "R128_")))
                and not (keep_tcmp and k == "COMPILATION")):
            del audio[key]
    audio.save()


# ── Prompting ──────────────────────────────────────────────────────────────────

def fill_album_tags(group: list[tuple[Path, dict]], label: str, dry_run: bool) -> None:
    """Auto-fill/suggest album tags in place — never prompts. Year←folder/1900,
    Genre←'Unknown', Album Artist←Artist, and propagate any Artist/Album value found
    on one track to the rest. Truly-missing Artist/Album are left blank for the UI."""
    year_default = extract_year(label) or "1900"
    for _, td in group:
        if not td.get("YEAR"):
            td["YEAR"] = year_default
        if not td.get("TCON"):
            td["TCON"] = "Unknown"

    # Propagate a single known Artist/Album across the album group as a suggestion.
    for key in ("TPE1", "TALB"):
        suggestion = next((td[key] for _, td in group if td.get(key)), "")
        if suggestion:
            for _, td in group:
                if not td.get(key):
                    td[key] = suggestion

    for _, td in group:
        if not td.get("ALBUMARTIST") and td.get("TPE1"):
            td["ALBUMARTIST"] = td["TPE1"]


def fill_track_tags(mp3: Path, td: dict, dry_run: bool) -> None:
    """Suggest a Title from the filename if missing — never prompts."""
    if td.get("TIT2"):
        return
    stem = mp3.stem
    if " - " in stem:
        td["TIT2"] = stem.split(" - ", 1)[-1]
    else:
        td["TIT2"] = re.sub(r"^\d+[\.\s\-]+", "", stem).strip() or stem


# ── Core ──────────────────────────────────────────────────────────────────────

def _find_cover(folder: Path) -> Path | None:
    for f in sorted(folder.iterdir()):
        if f.is_file() and f.stem.lower() == "cover" and f.suffix.lower() in IMAGE_EXTENSIONS:
            return f
    for f in sorted(folder.iterdir()):
        if f.is_file() and f.suffix.lower() in IMAGE_EXTENSIONS:
            return f
    return None


def _embedded_cover(path: Path) -> tuple[bytes, str] | None:
    """Extract the embedded front-cover image from a source audio file
    (FLAC / MP4-ALAC / MP3 / Opus). Returns raw (bytes, mime), or None. tagio's
    registry only covers mp3/opus, so FLAC and MP4 are read via mutagen directly."""
    suffix = path.suffix.lower()
    try:
        if suffix == ".flac":
            from mutagen.flac import FLAC
            for pic in FLAC(str(path)).pictures:
                if pic.data:
                    return pic.data, (pic.mime or "image/jpeg")
        elif suffix in (".m4a", ".alac", ".mp4"):
            from mutagen.mp4 import MP4, MP4Cover
            covr = (MP4(str(path)).tags or {}).get("covr")
            if covr:
                c = covr[0]
                mime = ("image/png" if getattr(c, "imageformat", None) == MP4Cover.FORMAT_PNG
                        else "image/jpeg")
                return bytes(c), mime
        elif suffix == ".mp3":
            tags = load_id3(path)
            for key in tags:
                if key.startswith("APIC"):
                    apic = tags[key]
                    if getattr(apic, "data", None):
                        return apic.data, (getattr(apic, "mime", "image/jpeg") or "image/jpeg")
        elif suffix == ".opus":
            a = tagio.open_audio(path)
            if a is not None:
                return a.get_cover()
    except Exception:
        return None
    return None


def _first_embedded_cover(paths) -> tuple[bytes, str] | None:
    """First embedded front-cover found among *paths* (source audio files)."""
    for p in paths:
        cov = _embedded_cover(Path(p))
        if cov and cov[0]:
            return cov
    return None


def _prepare_cover_data(image_path: Path, max_size: int,
                        quality: int = DEFAULT_JPEG_QUALITY) -> tuple[bytes, str] | None:
    try:
        suffix = image_path.suffix.lower()
        mime   = "image/jpeg" if suffix in (".jpg", ".jpeg") else "image/png"
        data   = image_path.read_bytes()
        return normalize_cover_art(data, mime, max_size, quality)
    except Exception as e:
        print(f"  ERROR reading {image_path.name}: {e}")
        return None


def _create_placeholder_cover(path: Path) -> bool:
    """Write a 600x600 solid dark-grey baseline JPEG. Returns True on success."""
    try:
        from PIL import Image
        img = Image.new("RGB", (600, 600), color=(30, 30, 30))
        img.save(path, "JPEG", quality=85, progressive=False,
                 subsampling="4:2:0", optimize=True)
        return True
    except ImportError:
        print("    (Pillow not installed — run: pip install Pillow)")
        return False
    except Exception as e:
        print(f"    ERROR creating placeholder: {e}")
        return False


def _fetch_art_url(url: str, max_size: int,
                   quality: int = DEFAULT_JPEG_QUALITY) -> tuple[bytes, str] | None:
    """Download a specific artwork URL (user/auto choice) and normalize. None on failure."""
    try:
        from fetch_art import fetch_artwork
        data, mime = fetch_artwork(url)
        return normalize_cover_art(data, mime, max_size, quality)
    except Exception as e:
        print(f"  Cover       : art fetch failed: {e}")
        return None


def _try_fetch_art(artist: str, album: str, settings: dict, max_size: int,
                   quality: int = DEFAULT_JPEG_QUALITY) -> tuple[bytes, str] | None:
    """Fetch album art online. Returns (data, mime) on a confident match, else None.

    Bounded: the search has a wall-clock budget, sources that recently failed are
    skipped (see fetch_art's cooldown), and each download is time-capped — so an
    unreachable art source can't stall the import; the album just gets no art.
    """
    try:
        from fetch_art import CONFIDENT_MATCH_SCORE, search_art_sources, fetch_artwork
    except ImportError:
        return None
    print("  Cover       : searching online…")
    try:
        results = [r for r in search_art_sources(artist, album, settings, interactive=False)
                   if r.get("url") and r.get("score", 0) >= CONFIDENT_MATCH_SCORE]
    except Exception as e:
        print(f"  Cover       : art search failed: {e}")
        return None
    if not results:
        print("  Cover       : no confident online match")
        return None
    for result in results[:2]:      # the best match, then one fallback
        source_s = result.get("source_label", result.get("source", "online"))
        try:
            data, mime = fetch_artwork(result["url"])
            out = normalize_cover_art(data, mime, max_size, quality)
        except Exception as e:
            print(f"  Cover       : {source_s} download failed: {e}")
            continue
        print(f"  Cover       : found via {source_s}: "
              f"{result.get('artist', '')} - {result.get('album', '')}")
        return out
    return None


def _headless_preview(entries, has_lossless: bool,
                      default_profile: str = encoding.DEFAULT_PROFILE) -> bool:
    """Non-interactive preview for the CLI (no curses): print a one-line summary per
    track, default the lossless encode profile so those entries survive the
    post-preview filter, and always proceed. The web UI uses a graphical preview_fn
    instead."""
    print(f"\nImporting {len(entries)} track(s):")
    for path, td in entries:
        num = td.get("TRCK", "") or "?"
        title = td.get("TIT2") or Path(path).name
        artist = td.get("TPE1", "")
        print(f"  {num:>3}. {artist} - {title}".rstrip(" -"))
        if (has_lossless and Path(path).suffix.lower() in LOSSLESS_EXTENSIONS
                and td.get("_ENCODE_PROFILE") is None):
            td["_ENCODE_PROFILE"] = default_profile
    if has_lossless:
        print(f"  (lossless files convert to {encoding.get(default_profile).label})")
    return True


def import_tracks(source: Path, library: Path, dry_run: bool,
                  cover_art: str = "folder", cover_art_size: int = 500,
                  settings: dict | None = None,
                  cover_art_quality: int = DEFAULT_JPEG_QUALITY,
                  *, preview_fn=None, progress=None, overall=None) -> None:
    print(f"Source  : {source}")
    print(f"Library : {library}")
    if dry_run:
        print("Mode    : DRY RUN – no files will be modified")
    print()

    # ── Discover ──────────────────────────────────────────────────────────────
    all_mp3s     = sorted(source.rglob("*.mp3"))
    all_opus     = sorted(source.rglob("*.opus"))
    all_lossless = find_lossless(source)

    if not all_mp3s and not all_opus and not all_lossless:
        print("No MP3, Opus or lossless files found in source directory.")
        return

    if all_mp3s:
        print(f"Found {len(all_mp3s)} MP3 file(s).")
    if all_opus:
        print(f"Found {len(all_opus)} Opus file(s) (copied as-is, no re-encode).")
    if all_lossless:
        ext_summary = ", ".join(
            f"{sum(1 for f in all_lossless if f.suffix.lower() == e)} "
            f"{e.upper().lstrip('.')}"
            for e in sorted({f.suffix.lower() for f in all_lossless})
        )
        print(f"Found {len(all_lossless)} lossless file(s): {ext_summary}.")

    print("Reading tags...\n")

    # ── Read tags ──────────────────────────────────────────────────────────────
    entries: list[tuple[Path, dict]] = []
    for mp3 in all_mp3s:
        td = read_tags(mp3)
        if td is None:
            continue
        entries.append((mp3, td))

    for op in all_opus:
        td = read_opus_tags(op)
        if td is None:
            continue
        entries.append((op, td))

    for lf in all_lossless:
        if lf.suffix.lower() == ".flac":
            cue_entries = read_cue_tracks(lf)
            if cue_entries:
                entries.extend(cue_entries)
                continue
        td = read_lossless_tags(lf)
        entries.append((lf, td))

    # ── Order for merge (subfolders append after parent; CD2 after CD1) ─────────
    # This discovery order is the single source of truth: the preview, the web
    # UI default order, and the final track numbering all follow it.
    entries.sort(key=lambda e: merge_order_key(source, e[0], e[1]))

    # ── Fill missing tags (grouped by source folder for prompting) ─────────────
    by_src: dict[Path, list[tuple[Path, dict]]] = defaultdict(list)
    for mp3, td in entries:
        by_src[mp3.parent].append((mp3, td))

    for src_folder in sorted(by_src):
        group = by_src[src_folder]
        label = src_folder.name if src_folder != source else source.name
        fill_album_tags(group, label, dry_run)
        for mp3, td in group:
            fill_track_tags(mp3, td, dry_run)

    # ── Normalize tags in memory ───────────────────────────────────────────────
    def _normalize_entries(elist):
        for _, td in elist:
            for key in ("TPE1", "ALBUMARTIST", "TIT2", "TALB", "TCON"):
                if td.get(key):
                    td[key] = normalize_string(td[key])
            if td.get("YEAR"):
                td["YEAR"] = extract_year(td["YEAR"]) or td["YEAR"]

    _normalize_entries(entries)

    # ── Import preview ─────────────────────────────────────────────────────────
    # The web UI always supplies a graphical preview_fn. The CLI has no UI, so it
    # falls back to a non-interactive summary that defaults the lossless bitrate
    # (otherwise those entries are dropped below) and proceeds.
    default_profile = (settings or {}).get("import_profile", encoding.DEFAULT_PROFILE)
    _preview = preview_fn or (lambda elist, has_loss: _headless_preview(
        elist, has_loss, default_profile))
    proceed = _preview(entries, bool(all_lossless))
    if not proceed:
        print("\nImport aborted.")
        return

    # Build a position index matching what the preview displayed, so that track
    # numbers written to the library reflect the user's arranged order rather than
    # TPOS/TRCK tags (which matter for manual multi-CD merges in particular).
    entries_index = {id(td): i for i, (_, td) in enumerate(entries)}

    # Drop whole albums the user explicitly skipped in the preview, followed by
    # lossless entries for which no encode profile was selected. Keep the first
    # count for the summary so a completed partial import reports what was omitted.
    preview_skipped = sum(1 for _src, td in entries if td.get("_SKIP_IMPORT"))
    if preview_skipped:
        print(f"Skipping {preview_skipped} track(s) from deselected album(s).")
        entries = [(src, td) for src, td in entries if not td.get("_SKIP_IMPORT")]

    # Drop lossless entries the user chose to skip in the preview.
    if all_lossless:
        entries = [(src, td) for src, td in entries
                   if src.suffix.lower() not in LOSSLESS_EXTENSIONS
                   or td.get("_ENCODE_PROFILE") is not None]

    # Re-normalize in case the user edited tags in the preview
    _normalize_entries(entries)

    # ── Overall progress (web UI total-progress bar + ETA) ──────────────────────
    # `overall(done, total, fraction)` reports whole-import progress; every track
    # ticks `processed` so the bar reaches 100%. The TUI/CLI pass `progress` (the
    # per-file conversion bar) but not `overall`, so this is a no-op for them.
    total_tracks = len(entries)
    processed = 0

    def _emit(sub: float = 0.0) -> None:
        if not (overall and total_tracks):
            return
        frac = min(1.0, (processed + min(max(sub, 0.0), 1.0)) / total_tracks)
        overall(processed, total_tracks, frac)

    def _conv(name, pct=None, done=False):
        # Forward to the original per-file progress (TUI bar / CLI), and feed the
        # conversion percentage into the overall bar when the encoder supplied a
        # real value. A None status event must not conjure a synthetic 0% bar.
        if progress:
            progress(name, pct, done)
        if pct is not None:
            _emit(sub=pct / 100.0)

    # ── Group by tag-derived destination folder ────────────────────────────────
    by_dest: dict[tuple[str, str], list[tuple[Path, dict]]] = defaultdict(list)
    skipped = preview_skipped
    for mp3, td in entries:
        if not td.get("TPE1") or not td.get("ALBUMARTIST") or not td.get("TALB") or not td.get("YEAR"):
            print(f"  SKIP (missing Artist/Album Artist/Album/Year after prompts): {mp3.name}")
            skipped += 1
            processed += 1
            _emit()
            continue
        artist_dir = sanitize_name(td["ALBUMARTIST"])
        album_dir  = sanitize_name(f"{td['YEAR']} - {td['TALB']}")
        by_dest[(artist_dir, album_dir)].append((mp3, td))

    stats = {"copied": 0, "skipped": skipped, "errors": 0}
    touched: list[Path] = []      # destination albums that received tracks

    # ── Copy each destination group ────────────────────────────────────────────
    for (artist_dir, album_dir), group in sorted(by_dest.items()):
        dest_folder = library / artist_dir / album_dir
        copied_before = stats["copied"]

        album_artist_tag = Counter(td["ALBUMARTIST"] for _, td in group).most_common(1)[0][0]
        artist_tag       = Counter(td["TPE1"] for _, td in group).most_common(1)[0][0]
        album_tag        = Counter(td["TALB"] for _, td in group).most_common(1)[0][0]
        year_tag         = Counter(td["YEAR"] for _, td in group).most_common(1)[0][0]

        print(f"{'─' * 60}")
        print(f"  Destination : {artist_dir}/{album_dir}")
        print(f"  Tracks      : {len(group)}")

        # ── Conflict check ─────────────────────────────────────────────────────
        # Detect an existing album across *all* audio formats (mp3 + opus), not
        # just mp3 — otherwise a second CD merged into an Opus library wouldn't be
        # seen and its tracks would collide with (overwrite) the first disc's.
        offset = 0
        existing_tracks: list[Path] = []

        if dest_folder.exists():
            existing_tracks = sorted(p for p in dest_folder.iterdir()
                                     if p.is_file() and p.suffix.lower() in tagio.AUDIO_EXTENSIONS)
            if existing_tracks:
                print(f"  Existing    : {len(existing_tracks)} track(s) already in library")
                # Resolution comes from the UI (rides in the entry dict); default add.
                resolution = next((td.get("_CONFLICT") for _, td in group
                                   if td.get("_CONFLICT")), "add")
                if resolution == "skip":
                    print("  Skipped (existing album).\n")
                    stats["skipped"] += len(group)
                    processed += len(group)
                    _emit()
                    continue
                offset = len(existing_tracks)

        # ── Sort and assign track numbers ──────────────────────────────────────
        # Sort by position in the entries list, which matches the preview display
        # order. This ensures manual multi-CD merges produce consecutive numbering
        # rather than interleaving by TPOS/TRCK tags.
        group_sorted = sorted(group, key=lambda x: x[1].get(
            "_ORDER", entries_index.get(id(x[1]), 9999)))
        total = offset + len(group_sorted)
        width = 3 if total >= 100 else 2

        if not dry_run:
            dest_folder.mkdir(parents=True, exist_ok=True)

        # Update track totals on any existing tracks we're appending to (format-
        # agnostic via tagio, so Opus tracks are updated too, not just ID3).
        if offset > 0 and not dry_run:
            for ex in existing_tracks:
                try:
                    a = tagio.open_audio(ex)
                    if a is None:
                        continue
                    n, _ = parse_track(a.read().get("track") or "")
                    if n is not None:
                        a.write({"track": f"{str(n).zfill(width)}/{total}"})
                except Exception as e:
                    print(f"  ERROR updating existing track total ({ex.name}): {e}")

        # ── Resolve the album's cover ─────────────────────────────────────────
        # Default priority (when the preview set no explicit override): embedded
        # art in the source files → a local folder image (cover.*, Folder.*, any
        # image) → online fetch → blank. Overrides ride in the entry dict:
        # _ART_FILE (chosen file), _ART_URL (chosen/online), _ART_NONE (force blank).
        # `cover_data` is the resolved, already-normalized (baseline-JPEG) cover.
        art_file = next((td.get("_ART_FILE") for _, td in group if td.get("_ART_FILE")), None)
        art_url  = next((td.get("_ART_URL") for _, td in group if td.get("_ART_URL")), None)
        art_thumb = next((td.get("_ART_THUMB") for _, td in group if td.get("_ART_THUMB")), None)
        art_none = any(td.get("_ART_NONE") for _, td in group)

        cover_data: tuple[bytes, str] | None = None
        cover_origin = ""
        if art_none:
            pass                                   # user forced no art
        elif art_file and Path(art_file).is_file():
            cover_data = _prepare_cover_data(Path(art_file), cover_art_size, cover_art_quality)
            cover_origin = Path(art_file).name
        elif art_url:
            if not dry_run:
                cover_data = _fetch_art_url(art_url, cover_art_size, cover_art_quality)
                if cover_data is None and art_thumb:
                    # The full-size image failed/timed out; the preview's thumbnail
                    # (500-600 px) still beats a blank cover at the usual embed sizes.
                    print("  Cover       : retrying with the smaller preview image")
                    cover_data = _fetch_art_url(art_thumb, cover_art_size, cover_art_quality)
                cover_origin = "online"
        else:
            # No override → the priority chain.
            emb = _first_embedded_cover([src for src, _ in group])
            if emb:
                cover_data = normalize_cover_art(emb[0], emb[1], cover_art_size, cover_art_quality)
                cover_origin = "embedded art"
            else:
                src_cover = None
                for sf in sorted({src.parent for src, _ in group}):
                    if sf.is_dir():
                        c = _find_cover(sf)
                        if c:
                            src_cover = c
                            break
                if src_cover:
                    cover_data = _prepare_cover_data(src_cover, cover_art_size, cover_art_quality)
                    cover_origin = src_cover.name
                elif not dry_run and settings and settings.get("fetch_art_online"):
                    cover_data = _try_fetch_art(album_artist_tag, album_tag, settings,
                                                cover_art_size, cover_art_quality)
                    if cover_data:
                        cover_origin = "online"

        cover_apic_data: tuple[bytes, str] | None = (
            cover_data if cover_art in ("embed", "both") else None)
        if cover_apic_data and cover_origin:
            print(f"  Cover art  : embedding from {cover_origin}")

        # ── Copy new files ─────────────────────────────────────────────────────
        for i, (src, td) in enumerate(group_sorted, offset + 1):
          try:
            is_lossless = src.suffix.lower() in LOSSLESS_EXTENSIONS
            profile     = encoding.get(td.get("_ENCODE_PROFILE"))
            # Lossy sources keep their own format: no lossy→lossy re-encode.
            out_ext     = profile.ext if is_lossless else src.suffix.lower()
            artist_safe = sanitize_name(td.get("TPE1") or artist_tag)
            title_safe  = sanitize_name(td.get("TIT2") or src.stem)
            new_name    = f"{str(i).zfill(width)}. {artist_safe} - {title_safe}{out_ext}"
            dest_path   = dest_folder / new_name

            if dest_path.exists():
                print(f"  SKIP (file exists): {new_name}")
                stats["skipped"] += 1
                continue

            lossless_label = (f" [{profile.label}]" if is_lossless
                              else "")
            print(f"  {src.parent.name}/{src.name}{lossless_label}")
            print(f"    → {new_name}")

            if dry_run:
                stats["copied"] += 1
                continue

            tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")
            try:
                if is_lossless:
                    cue_start = td.get("_CUE_START")
                    cue_end   = td.get("_CUE_END")
                    if not convert_audio_progress(src, tmp_path, profile,
                                                  cue_start, cue_end,
                                                  progress=_conv):
                        stats["errors"] += 1
                        if tmp_path.exists():
                            tmp_path.unlink()
                        continue
                else:
                    shutil.copy2(src, tmp_path)

                if out_ext == ".mp3":
                    try:
                        dtags = load_id3(tmp_path)
                    except ID3NoHeaderError:
                        dtags = ID3()

                    # Honor the same preserve_* library settings as standardize
                    # step 4, so an import doesn't strip tags the owner chose to keep.
                    keep_gapless     = bool(settings and settings.get("preserve_gapless"))
                    keep_replay_gain = bool(settings and (settings.get("preserve_replay_gain")
                                                          or settings.get("compute_replay_gain")))
                    keep_tcmp        = bool(settings and settings.get("preserve_tcmp"))
                    keep_tpos        = bool(settings and settings.get("preserve_disc_numbers"))
                    keep = KEEP_TAGS | ({"TPOS"} if keep_tpos else set())
                    for key in list(dtags.keys()):
                        if (key[:4] not in keep
                                and not (keep_gapless and _is_gapless_key(key))
                                and not (keep_replay_gain and _is_replay_gain_key(key))
                                and not (keep_tcmp and key == "TCMP")):
                            del dtags[key]

                    dtags["TPE1"] = TPE1(encoding=1, text=td.get("TPE1") or artist_tag)
                    set_album_artist(dtags, td.get("ALBUMARTIST") or album_artist_tag)
                    dtags["TIT2"] = TIT2(encoding=1, text=td.get("TIT2") or src.stem)
                    dtags["TALB"] = TALB(encoding=1, text=album_tag)
                    dtags["TYER"] = TYER(encoding=1, text=year_tag)
                    dtags["TRCK"] = TRCK(encoding=1,
                        text=f"{str(i).zfill(width)}/{total}")
                    if td.get("TCON"):
                        dtags["TCON"] = TCON(encoding=1, text=td["TCON"])
                    if cover_apic_data:
                        apic_data, apic_mime = cover_apic_data
                        dtags["APIC:"] = APIC(
                            encoding=3, mime=apic_mime, type=3, desc="", data=apic_data,
                        )

                    dtags.save(tmp_path, v2_version=3, v1=0)
                    tmp_path.rename(dest_path)
                else:
                    # Non-MP3 output (Opus): tags/cover go through the
                    # format-agnostic tagio interface. A freshly-encoded file is
                    # tagless (the converter doesn't copy source tags); a copied
                    # Opus source is first stripped to the library whitelist
                    # (honoring preserve_*), like the MP3 path. Rename first so
                    # tagio dispatches on the real .opus extension.
                    if not is_lossless:
                        _strip_opus_comments(tmp_path, settings)
                    tmp_path.rename(dest_path)
                    audio = tagio.open_audio(dest_path)
                    audio.write({
                        "artist":       td.get("TPE1") or artist_tag,
                        "album_artist": td.get("ALBUMARTIST") or album_artist_tag,
                        "title":        td.get("TIT2") or src.stem,
                        "album":        album_tag,
                        "date":         year_tag,
                        "genre":        td.get("TCON") or None,
                        "track":        f"{str(i).zfill(width)}/{total}",
                    })
                    if cover_apic_data:
                        apic_data, apic_mime = cover_apic_data
                        audio.set_cover(apic_data, apic_mime)
                stats["copied"] += 1

            except BaseException as e:
                if tmp_path.exists():
                    tmp_path.unlink()
                if isinstance(e, Exception):
                    print(f"    ERROR: {e}")
                    stats["errors"] += 1
                else:
                    raise
          finally:
            processed += 1
            _emit()

        # ── Cover image file ───────────────────────────────────────────────────
        # cover_data is the resolved cover (embedded / folder / online), already
        # normalized to baseline JPEG. Keep an existing cover.* (e.g. a CD 2 merge
        # into an album that already has one); otherwise write the resolved art, or
        # a placeholder only when nothing was found anywhere.
        if cover_art in ("folder", "both"):
            dest_has_cover = dest_folder.exists() and any(
                f.is_file() and f.stem.lower() == "cover"
                and f.suffix.lower() in IMAGE_EXTENSIONS
                for f in dest_folder.iterdir()
            )
            dest_cover = dest_folder / "cover.jpg"
            if dest_has_cover:
                pass                                   # keep the existing folder cover
            elif cover_data:
                label = f" ({cover_origin})" if cover_origin else ""
                print(f"  Cover       : {dest_cover.name}{label}")
                if not dry_run:
                    try:
                        dest_cover.write_bytes(cover_data[0])
                    except Exception as e:
                        print(f"    ERROR writing cover: {e}")
            elif not art_none and dry_run and settings and settings.get("fetch_art_online"):
                print("  Cover       : (dry run) would attempt online art fetch")
            else:
                # Nothing found anywhere (or the user forced no art) → blank placeholder.
                print("  Cover       : creating placeholder cover.jpg")
                if not dry_run:
                    _create_placeholder_cover(dest_cover)

        if stats["copied"] > copied_before:
            touched.append(dest_folder)
        print()

    # ── ReplayGain ─────────────────────────────────────────────────────────────
    # Measured on the *output* files (encoding barely moves loudness but does move
    # peaks), and over each whole destination album rather than just the new
    # tracks: merging a second disc into an album changes its album gain.
    if settings and settings.get("compute_replay_gain") and touched:
        import replaygain
        if dry_run:
            print(f"ReplayGain : (dry run) would scan {len(touched)} album(s)")
        elif not replaygain.available():
            print("ReplayGain : ffmpeg not found — skipped")
        else:
            print("ReplayGain :")
            for folder in touched:
                print(f"  {folder.relative_to(library)}")
                if not replaygain.scan_album(folder):
                    stats["errors"] += 1
        print()

    # ── Summary ────────────────────────────────────────────────────────────────
    print("═" * 60)
    print(f"  Copied  : {stats['copied']}")
    print(f"  Skipped : {stats['skipped']}")
    print(f"  Errors  : {stats['errors']}")
    if not dry_run and stats["copied"] > 0:
        print()
        print("  Run Audit from mp3tools to verify compliance.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Import MP3/Opus/lossless tracks from a source directory into a music library",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python import_tracks.py ~/Downloads/NewAlbum
  python import_tracks.py ~/Downloads/NewAlbum ~/Music
  python import_tracks.py ~/Downloads/NewAlbum -n
        """,
    )
    parser.add_argument("source",  type=Path, help="Source directory with tracks to import")
    parser.add_argument("library", type=Path, nargs="?", default=Path.cwd(),
                        help="Music library root directory (default: current directory)")
    parser.add_argument(
        "-n", "--dry-run",
        action="store_true",
        help="Show what would be done without modifying anything",
    )
    parser.add_argument(
        "--cover-art",
        choices=["folder", "embed", "both"],
        default=None,
        help="Cover art mode (default: read from library settings)",
    )
    parser.add_argument(
        "--cover-art-size",
        type=int,
        default=None,
        metavar="PX",
        help="Max embed pixel width (0 = no resize; default: read from library settings)",
    )
    args = parser.parse_args()

    for path, name in [(args.source, "source"), (args.library, "library")]:
        if not path.is_dir():
            print(f"Error: not a directory: {path} ({name})", file=sys.stderr)
            sys.exit(1)

    src_resolved = args.source.resolve()
    lib_resolved = args.library.resolve()
    if src_resolved == lib_resolved or lib_resolved in src_resolved.parents:
        print("Error: source cannot be the same as or a subdirectory of the library", file=sys.stderr)
        sys.exit(1)

    sett           = settings_mod.load(lib_resolved)
    cover_art      = args.cover_art or sett["cover_art"]
    cover_art_size = (args.cover_art_size if args.cover_art_size is not None
                      else sett["cover_art_embed_size"])
    cover_art_quality = sett.get("cover_art_jpeg_quality", DEFAULT_JPEG_QUALITY)

    import_tracks(src_resolved, lib_resolved, args.dry_run,
                  cover_art=cover_art, cover_art_size=cover_art_size,
                  settings=sett, cover_art_quality=cover_art_quality)


if __name__ == "__main__":
    main()
