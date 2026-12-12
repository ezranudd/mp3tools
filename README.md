# MP3 Tools

> **Disclaimer:** This software is intended for managing music you own legally. Do not use it to copy, distribute, or rip media in violation of copyright law or any applicable terms of service.

A web-based music library manager for maintaining a locally standardized MP3 collection. Covers everything from tagging and renaming to CD ripping and device sync, all from the browser.

## Installation

```bash
pip install -e . --break-system-packages
```

This registers the `mp3tools` command, which launches the web server for a library:

```bash
mp3tools ~/Music                  # or: mp3tools-web ~/Music
# → http://127.0.0.1:8765
```

The headless command-line tools also run directly from the project directory:

```bash
python audit.py ~/Music
python standardize.py ~/Music
python standardize.py -n ~/Music   # dry run
python import_tracks.py ~/Downloads/NewAlbum ~/Music
```

## Requirements

### Required

| Package              | Purpose                          | Install                        |
|----------------------|----------------------------------|--------------------------------|
| `mutagen`            | ID3 tag reading/writing          | `pip install mutagen`          |
| `fastapi` + `uvicorn`| Web server                       | installed by `pip install -e .`|

### Optional

| Package / Tool          | Purpose                                            | Install                                              |
|-------------------------|----------------------------------------------------|------------------------------------------------------|
| `Pillow`                | Resize cover art before embedding                  | `pip install Pillow`                                 |
| `musicbrainzngs`        | MusicBrainz metadata lookup for CD ripping         | `pip install musicbrainzngs`                         |
| `discid` + `libdiscid0` | MusicBrainz disc ID from CD (preferred)            | `pip install discid` + `sudo apt install libdiscid0` |
| `cdparanoia`            | CD audio extraction                                | `sudo apt install cdparanoia`                        |
| `ffmpeg` (with `libopus`) | WAV→FLAC, lossless decode, and Opus encoding      | `sudo apt install ffmpeg`                            |
| `lame`                  | Gapless MP3 encoding (correct encoder delay/padding) | `sudo apt install lame`                            |
| `cd-discid`             | CDDB disc ID fallback (when discid unavailable)    | `sudo apt install cd-discid`                         |
| `cd-info`               | CD-Text reading                                    | `sudo apt install libcdio-utils`                     |
| `pywebview`             | `--desktop` native-window mode                     | `pip install -e ".[desktop]" --break-system-packages`|

## Web UI

The browser interface is the primary way to use mp3tools. It is a thin
[FastAPI](https://fastapi.tiangolo.com/) shell over the shared library modules —
no business logic is duplicated.

```bash
mp3tools ~/Music                  # or: python server.py ~/Music
# → http://127.0.0.1:8765
```

The left nav switches between views:

- **Browse** — the library by **Artists**, **Genres**, or **Albums**, with a
  built-in gapless player (plus an opt-in gapless streaming mode for phones,
  under the header gear, with a per-device stream-quality choice: lossless WAV,
  a high-quality tier (Opus 160k / AAC 192k on Apple devices), a low-data tier
  (Opus 96k / AAC 128k), or MP3 256k — the player bar always shows what's
  actually streaming, and an experimental toggle serves Opus in Apple's CAF
  container instead of AAC. Transcodes are cached server-side — pre-warmed the
  moment you open an album — and served as seekable files once ready, so
  locked-screen playback, lock-screen duration, and scrubbing work like the
  WAV stream; until then the stream plays as WAV). Flip the header toggle to **Edit** mode to change
  anything in place: track titles/artists and album title/artist/year/genre
  auto-save as you edit, drag tracks to reorder (files are renumbered on disk),
  delete tracks or whole albums, and click the cover to search online sources,
  upload an image, or remove the art.
- **Devices** — owner-only: browsers currently connected to the server, what
  each is playing, and a connection history.
- **Access** — owner-only (remote mode): set the shared access password and
  approve, rename, or block the devices that have logged in.
- **Audit** — read-only compliance scan, grouped by album with category labels.
- **Standardize** — runs the full pipeline using your saved Settings, converting
  any lossless files to the library's default [encoding profile](#encoding-profiles).
  Interactive steps (fill missing tags, confirm deletions) prompt right in the browser.
- **Import** — copy tracks from a dragged-in folder (or a server-side path) into
  the library; review an editable preview (tags, cover art, [encode profile](#encoding-profiles)),
  skip any unwanted albums, then import the rest.
- **Import CD** — rip the disc in the server's optical drive to FLAC, look up
  metadata (MusicBrainz → gnudb → CD-Text), then review the same editable import
  preview before the tracks land in the library.
- **Sync** — mirror selected artists/albums to a device: pick an auto-detected
  device, tick what to sync (tri-state per artist, expand for individual albums),
  preview the plan (files/bytes to copy & delete vs. free space), then run it.
- **Settings** — edit every option (default import format/bitrate, cover-art mode,
  preserve flags, art sources, API keys) and save to `{root}/.mp3tools`.

Standardize, Import, Import CD and Sync run as background **jobs** with a live
log; the browser polls each job and surfaces its prompts as dialogs. Only one
operation runs at a time. Tag rules (ID3v2.3, `TPE2` album-artist, etc.) are
enforced by the shared modules.

Pass `--host`/`--port` to change the bind address.

### Desktop app (`--desktop`)

```bash
mp3tools --desktop            # reopens your last library (or asks for one)
mp3tools ~/Music --desktop    # open this library and remember it
```

The same UI in a native window (requires the `desktop` extra). The library root is
optional here: the app remembers it in `~/.config/mp3tools/desktop.json` and shows a
picker on first run — click the library path in the header to switch to another one.
Folder choosing is a real system dialog, and importing reads the chosen folder in
place instead of uploading it.

#### Menu / desktop launcher

`packaging/mp3tools.desktop` is a standard desktop entry (no library argument — the
app reopens the last one). To install it for your user, with the app's own icon:

```bash
# icon (scalable + raster sizes for the launcher)
ICONS=~/.local/share/icons/hicolor
install -Dm644 static/favicon.svg $ICONS/scalable/apps/mp3tools.svg
for s in 48 64 128 256; do
  convert -background none -density 384 static/favicon.svg -resize ${s}x${s} \
          $ICONS/${s}x${s}/apps/mp3tools.png
done

# menu entry (absolute Exec path: a menu launcher may not have ~/.local/bin on PATH)
APPS=~/.local/share/applications
sed "s|^Exec=mp3tools|Exec=$(command -v mp3tools)|" packaging/mp3tools.desktop > $APPS/mp3tools.desktop
update-desktop-database $APPS

# optional: an icon on the desktop itself (must be executable, or XFCE/GNOME
# will ask whether to trust it)
install -m755 $APPS/mp3tools.desktop ~/Desktop/mp3tools.desktop
```

### Sharing on the local network (read-only)

```bash
mp3tools ~/Music --lan
# → http://127.0.0.1:8765            (this machine: full access)
# → http://192.168.1.50:8765         (local network: read-only browse + playback)
```

`--lan` binds `0.0.0.0` so other computers on your network can open the printed
LAN URL in a browser to **browse the library and play music**. Access is decided
by client IP: requests from the machine running the server (loopback) get the
full UI; every other device is a **read-only guest** — no audit, standardize,
import, sync, tag/art editing, or settings changes (the server returns `403` and
the guest UI hides those controls). There is no login. Only use `--lan` on a
network you trust. For authenticated internet access behind a TLS reverse proxy,
see `--remote` and the `Caddyfile`.

> **Heads-up:** edits, standardize, import, rip and sync all write to disk. Point
> the server at a copy of your library if you want to experiment safely.

## Features

The browser views above are backed by these modules, each of which also has a
headless command-line entry point (except where noted):

### Audit (`audit.py`)

Read-only compliance scanner. Reports:

- Missing required tags
- Wrong ID3 version (must be ID3v2.3; no ID3v1, no ID3v2.4)
- Relic `TDRC` frames
- Curly quotes or apostrophes that need normalization
- Malformed year tags
- Track number padding issues
- Filename and folder name mismatches
- Cover image issues (missing, wrong name, multiple images)
- Non-MP3, non-image files in album folders
- CD subfolders needing merge
- Unexpected nested music structure
- Album artist mismatches and misplaced albums

### Standardize (`standardize.py`)

Runs up to 15 sequential fix steps. The core 13 steps always run; optional steps depend on library settings.

#### Standardization Steps

| Step | Name | Notes |
|------|------|-------|
| 0    | Convert lossless files | FLAC/ALAC → the chosen [encoding profile](#encoding-profiles) (Opus, or gapless MP3 via ffmpeg decode → lame encode) |
| 1    | Merge disc subfolders | Flattens CD1/CD2/… into the album folder, renumbers tracks |
| 2    | Fix missing tags | Auto-fills Year from folder name; prompts for Album, Genre, Title |
| 3    | Enforce ID3v2.3 | Strips ID3v1, downgrades ID3v2.4, converts TDRC→TYER |
| 4    | Strip extraneous tags | Keeps only the 7 required frames (+ APIC in embed mode) |
| 5    | Normalize special characters | Curly quotes and apostrophes → ASCII equivalents |
| 5a   | Replace [] with () in titles | Optional; controlled by library setting |
| 6    | Normalize year tags | Trims `1999-01-01` → `1999` |
| 7    | Zero-pad track numbers | `1` → `01`, or `001` for 100+ track albums |
| 8    | Set total track counts | Writes `/N` total into every TRCK tag |
| 9    | Rename album folders | `YEAR - Album Title` format |
| 10   | Deduplicate album titles | Appends `(2)`, `(3)`, … to duplicate TALB values per artist |
| 11   | Rename album artist folders | Prompts when folder name and tag differ: retag or rename |
| 12a  | Enforce Artist = Album Artist | Optional; controlled by library setting |
| 12   | Rename MP3 files | `NN. Artist - Title.mp3` format |
| 13   | Clean non-MP3 files and covers | Keeps exactly one `cover.*` per album folder |
| 14   | Embed cover art | Writes APIC frame into every MP3; optional resize via Pillow |
| 15   | Fetch missing art online | iTunes → MusicBrainz/CAA → TheAudioDB → Discogs |

Run a specific step or steps with `--steps`:

```bash
python standardize.py --steps 5 ~/Music      # normalize chars only
python standardize.py --steps 15 ~/Music     # fetch missing art only
python standardize.py -n --steps 9,12 ~/Music  # dry run steps 9 and 12
```

### Import (`import_tracks.py`)

Copies tracks from a source directory into the library:

- Reads existing tags or infers them from filenames
- Normalizes and sanitizes all tag values
- Optionally converts FLAC/ALAC source files to the chosen [encoding profile](#encoding-profiles)
  (Opus, or gapless MP3); lossy sources are copied as-is, never re-encoded
- In the browser, shows an editable preview (tags, cover art, encode profile)
  before writing; on the CLI, prints a summary and proceeds non-interactively

### Encoding profiles

New lossless→lossy encodes (import and standardize step 0) are driven by named
**encoding profiles** in `encoding.py`, chosen per album in the import preview or
set as the library default in Settings (default **Opus 128**):

| Profile | Format | Encoder | Use |
|---------|--------|---------|-----|
| Opus 192 | Opus | libopus VBR 192k | archival |
| Opus 160 | Opus | libopus VBR 160k | transparent + |
| Opus 128 | Opus | libopus VBR 128k | transparent (default) |
| MP3 V0   | MP3  | lame `-V 0`      | transparent (default MP3) |
| MP3 320  | MP3  | lame `--cbr -b 320` | maximum compatibility |

Opus is the default because it is the best quality-per-byte at these sizes on
modern players and Rockbox targets, and its Ogg container makes gapless inherent
(pre-skip/end-trim are part of the format). The MP3 profiles remain for
maximum-compatibility targets — encoded through the reference `lame` pipe so the
LAME/Xing header carries real encoder delay/padding for gapless playback (V0 as
well as CBR). Encode sources are always lossless (FLAC/ALAC/WAV); there is no
lossy→lossy path. Because new imports default to Opus, libraries become mixed
`.mp3`/`.opus` over time — audit and standardize treat both as first-class.

Opus encodes at maximum encoder complexity (`compression_level 10`, pinned) in
unconstrained VBR. Opus always operates at 48 kHz internally, so non-48k sources
(most music is 44.1 kHz) are resampled during encoding; this uses the
high-quality SoX resampler (`soxr`, 28-bit precision) when the ffmpeg build has
libsoxr, otherwise ffmpeg's default resampler.

### CD Ripping (`rip_cd.py`)

Rips a CD to FLAC using cdparanoia, then looks up metadata in order:

1. **MusicBrainz** — via `python-discid` + `musicbrainzngs` (most accurate; requires `libdiscid0`)
2. **gnudb (CDDB)** — via `cd-discid` or `python-discid` TOC data
3. **CD-Text** — reads metadata embedded on the disc via `cd-info`

Tags are written to the FLAC files and the output is fed straight into the import
workflow. In the web UI this is the **Import CD** view: the server (which owns the
optical drive) rips locally, then presents the editable import preview.

### Artwork (`fetch_art.py`)

Multi-source artwork search with per-source rate limiting:

- **iTunes** — primary batch source
- **MusicBrainz / Cover Art Archive** — release-level art
- **TheAudioDB** — requires API key in settings
- **Discogs** — interactive-only (requires Discogs token); not used in batch fetch

In the browser, use **Find artwork** on an album to search and pick artwork, or on
an artist to batch-fetch for all albums under it, and **Remove art** to delete
folder art, embedded art, or both.

Art can be saved as a folder `cover.jpg`, embedded as an APIC frame, or both, depending on the library's cover art mode setting.

> **Artwork & third-party APIs:** Album art is fetched on demand from third-party
> services (iTunes, MusicBrainz / Cover Art Archive, TheAudioDB, Discogs) and saved
> only to your own machine for your own files. Artwork is copyrighted by its
> respective owners. You are responsible for complying with each provider's terms
> of service and with applicable copyright law. TheAudioDB and Discogs require your
> own API key/token (configured in Settings); none are bundled with this software.
> The tool rate-limits requests per source to stay within those providers' usage
> guidelines.

### Sync (`sync_library.py`)

Mirrors selected artist folders to a target device path. Auto-detects mounted
devices, builds a copy/delete plan against the device, and applies it. Driven
from the **Sync** view.

> **Scope:** sync targets players that read a plain folder tree from mass
> storage — Hiby and similar DAPs, Rockbox'd iPods, SD cards, USB drives.
> Stock-firmware iPods are *not* supported: they ignore the file tree and
> require an iTunesDB written by iTunes/gtkpod.

## Library Standard

All files are required to comply with the rules in `standard.md`, which covers:

- Directory structure: `Artist/YEAR - Album/NN. Artist - Title.mp3`
- Required ID3 tags: TPE1, TPE2, TIT2, TALB, TYER, TCON, TRCK
- ID3v2.3 exclusively (no ID3v2.4, no ID3v1)
- Track number zero-padding and `/total` format
- Character normalization and filesystem sanitization rules
- Cover image naming and placement
- Full description of every standardization step

## ID3 Conventions

- Always read with `ID3(path, translate=False)` — prevents mutagen auto-translating `TYER` → `TDRC`.
- Always write with `.save(path, v2_version=3, v1=0)` — ID3v2.3 only, no ID3v1.
- Album Artist is stored in `TPE2`. Legacy `TXXX:album artist` variants are migrated to `TPE2` during standardization.
- `TDRC` must not be present in compliant files; it is converted to `TYER` during standardization.

## Modules

| Module               | Role                                                         |
|----------------------|--------------------------------------------------------------|
| `server.py`          | FastAPI web server (`mp3tools` entry point)                  |
| `webjobs.py`         | Background job runner (standardize / import / rip / sync)    |
| `webauth.py`         | Remote-access auth: password, device whitelist, sessions     |
| `album_stream.py`    | Gapless album streaming: whole-album WAV + per-track manifest|
| `audit.py`           | Read-only compliance scanner                                 |
| `standardize.py`     | 15-step library fixer                                        |
| `browse.py`          | Library tree, tag I/O, and edit logic (web Browse core)      |
| `import_tracks.py`   | Track import and tag normalization                           |
| `sync_library.py`    | Device detection, sync planning, and mirroring               |
| `fetch_art.py`       | Multi-source artwork search and download                     |
| `rip_cd.py`          | CD ripping, disc ID, and metadata lookup                     |
| `encoding.py`        | Named encode-profile registry (Opus + MP3); the single source of truth for lossless→lossy encodes |
| `convert_lossless.py`| FLAC/ALAC → the chosen encode profile (Opus via libopus; gapless MP3 via ffmpeg decode → lame encode) |
| `settings.py`        | Per-library settings (JSON stored as `{root}/.mp3tools`)     |
| `chars.py`           | Shared character-normalization table                         |

## Tests

```bash
pytest test_server.py
```

Endpoint tests for the web server; they build a tiny real library in a temp
directory, so `ffmpeg` must be installed (tests are skipped without it).
