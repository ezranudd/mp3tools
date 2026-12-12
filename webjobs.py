"""
Web job layer — a headless port of the TUI's AsyncOperationView / _UiRequest
model (tui.py:150-265) so interactive operations run over HTTP.

A job runs the same business-logic functions the TUI uses, on a background
thread. The injected ask_text / ask_choice / preview_fn callbacks store a
pending prompt on the job and block on a threading.Event; the HTTP layer polls
the job, sees state == "waiting", collects the answer from the browser, and
respond() unblocks the worker. Captured stdout is appended to the job's log.

Because stdout redirection is process-global, only ONE job runs at a time
(matches the TUI, which runs one operation at a time).
"""
from __future__ import annotations

import re
import sys
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from chars import CHAR_REPLACEMENTS
import encoding
import settings as settings_mod

_MAX_LOG_LINES = 5000


def _fmt_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    if seconds >= 3600:
        return f"{seconds // 3600}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d}"
    return f"{seconds // 60}:{seconds % 60:02d}"


def _eta(done_bytes: int, total_bytes: int, elapsed: float) -> str:
    """' · ETA M:SS' from linear extrapolation, or '' when not meaningful yet."""
    if done_bytes <= 0 or done_bytes >= total_bytes or elapsed <= 0.5:
        return ""
    remaining = (total_bytes - done_bytes) * elapsed / done_bytes
    return " · ETA " + _fmt_duration(remaining)


class _Cancelled(BaseException):
    """Raised out of a job's progress callbacks to abort the runner after cancel().
    BaseException, not Exception: the core modules wrap conversion work in broad
    `except Exception` guards that must not swallow it."""


@dataclass
class _Prompt:
    """A pending request for user input (mirrors tui._UiRequest)."""
    kind: str                                   # "text" | "choice" | "preview"
    prompt: str = ""
    options: list[dict] | None = None           # [{key,label}, ...] for choice
    entries: list | None = None                 # serialized rows for preview
    has_lossless: bool = False
    default_profile: str = encoding.DEFAULT_PROFILE   # preview: default encode profile
    profiles: list | None = None                # preview: the profile registry for the UI
    char_map: dict | None = None                # preview: chars.CHAR_REPLACEMENTS (live-normalize edits)
    event: threading.Event = field(default_factory=threading.Event)
    response: object | None = None

    def to_json(self) -> dict:
        return {
            "kind": self.kind,
            "prompt": self.prompt,
            "options": self.options or [],
            "entries": self.entries or [],
            "has_lossless": self.has_lossless,
            "default_profile": self.default_profile,
            "profiles": self.profiles or [],
            "char_map": self.char_map or {},
        }


class Job:
    def __init__(self, kind: str) -> None:
        self.id = uuid.uuid4().hex[:12]
        self.kind = kind
        self.state = "running"                  # running | waiting | done | error
        self.log: list[str] = []
        self.progress = ""
        self.percent: int | None = None          # 0-100 for a determinate bar, else None
        self.result: dict = {}
        self.error = ""
        self.prompt: _Prompt | None = None
        self.cancelled = False
        self.cancel_event = threading.Event()        # set by cancel(); polled by rip_cd.rip
        self._import_started: float | None = None   # monotonic clock for import ETA
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None

    # ── log / progress ────────────────────────────────────────────────────────
    def append_log(self, text: str) -> None:
        with self._lock:
            for line in text.split("\n"):
                self.log.append(line)
            if len(self.log) > _MAX_LOG_LINES:
                self.log = self.log[-_MAX_LOG_LINES:]

    def add_sep(self, text: str) -> None:
        self.append_log(f"\n  ──── {text} ────")

    def set_progress(self, text: str, percent: int | None = None) -> None:
        with self._lock:
            self.progress = text
            self.percent = percent

    # ── interactive prompt round-trip (the heart) ─────────────────────────────
    def _ask(self, prompt: _Prompt):
        with self._lock:
            self.prompt = prompt
            self.state = "waiting"
        prompt.event.wait()                     # blocks the worker thread
        with self._lock:
            self.prompt = None
            if self.state == "waiting":
                self.state = "running"
        return prompt.response

    def ask_text(self, prompt: str) -> str:
        if self.cancelled:
            return ""
        return str(self._ask(_Prompt(kind="text", prompt=prompt)) or "")

    def ask_choice(self, prompt: str) -> str:
        if self.cancelled:
            return ""
        # Parse [X]label tokens out of the prompt to build buttons (tui:204-215).
        keys = re.findall(r"\[([A-Za-z0-9])\]", prompt)
        opts: list[dict] = []
        for k in keys:
            m = re.search(r"\[" + re.escape(k) + r"\]([\w ]*)", prompt, re.IGNORECASE)
            label = (k + (m.group(1).strip() if m else "")).strip()
            opts.append({"key": k.lower(), "label": label or k.upper()})
        if not opts:
            return str(self._ask(_Prompt(kind="text", prompt=prompt)) or "").lower()[:1]
        res = self._ask(_Prompt(kind="choice", prompt=prompt, options=opts))
        return str(res or opts[-1]["key"]).lower()[:1]

    def preview_fn(self, entries, has_lossless) -> bool:
        if self.cancelled:
            return False
        rows = _serialize_entries(entries, getattr(self, "library_root", None))
        res = self.ask_preview(rows, has_lossless)
        _apply_entry_edits(entries, res.get("entries"))
        return bool(res.get("proceed"))

    def ask_preview(self, rows, has_lossless) -> dict:
        """Emit the graphical import-preview prompt and return the raw response
        ``{proceed, entries}``. Unlike preview_fn (which applies edits and returns a
        bool), the caller gets the edited rows back — the CD rip replays them onto
        the freshly-ripped files after the disc is read."""
        if self.cancelled:
            return {"proceed": False}
        res = self._ask(_Prompt(
            kind="preview", entries=rows, has_lossless=bool(has_lossless),
            default_profile=getattr(self, "import_profile", encoding.DEFAULT_PROFILE),
            profiles=encoding.profiles_json(),
            char_map=dict(CHAR_REPLACEMENTS)))
        return res if isinstance(res, dict) else {"proceed": bool(res)}

    def import_progress(self, done: int, total: int, fraction: float) -> None:
        """Whole-import progress for the determinate bar + a header ETA.
        `fraction` (0-1) includes the in-flight track's conversion progress."""
        if self.cancelled:
            raise _Cancelled()
        now = time.monotonic()
        if self._import_started is None:
            self._import_started = now
        eta = _eta(fraction, 1.0, now - self._import_started)
        pct = int(min(1.0, max(0.0, fraction)) * 100)
        self.set_progress(f"{done}/{total}{eta}", percent=pct)

    # ── control / serialization ───────────────────────────────────────────────
    def respond(self, value) -> None:
        # Check-and-set under the lock so a response and a cancel can't both
        # claim the same prompt.
        with self._lock:
            p = self.prompt
            if p is not None and not p.event.is_set():
                p.response = value
                p.event.set()

    def cancel(self) -> None:
        self.cancelled = True
        self.cancel_event.set()                      # aborts an in-flight rip subprocess
        with self._lock:
            p = self.prompt
            if p is not None and not p.event.is_set():
                p.response = "" if p.kind != "preview" else {"proceed": False}
                p.event.set()

    def to_json(self) -> dict:
        with self._lock:
            return {
                "id": self.id,
                "kind": self.kind,
                "state": self.state,
                "cancelled": self.cancelled,
                "log": list(self.log),
                "progress": self.progress,
                "percent": self.percent,
                "prompt": self.prompt.to_json() if self.prompt else None,
                "result": self.result,
                "error": self.error,
            }


# ── stdout capture (mirrors tui.StreamingCapture) ─────────────────────────────

class _Capture:
    def __init__(self, job: Job) -> None:
        self._job = job
        self._buf = ""
        self._old = None

    def write(self, text: str) -> int:
        text = text.replace("\r", "\n")
        self._buf += text
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self._job.append_log(line)
        return len(text)

    def flush(self) -> None:
        pass

    def __enter__(self) -> "_Capture":
        self._old = sys.stdout
        sys.stdout = self
        return self

    def __exit__(self, *_) -> None:
        if self._buf:
            self._job.append_log(self._buf)
            self._buf = ""
        sys.stdout = self._old


# ── entry (import preview) serialization ──────────────────────────────────────

def _dest_exists(root, td) -> bool:
    """Would this entry's tag-derived destination album already exist in the library?
    Matches any audio format (mp3 + opus), so a second CD merged into an Opus album
    is flagged as a conflict/merge in the preview."""
    if root is None or not (td.get("ALBUMARTIST") and td.get("YEAR") and td.get("TALB")):
        return False
    from import_tracks import sanitize_name
    import tagio
    dest = Path(root) / sanitize_name(td["ALBUMARTIST"]) / \
        sanitize_name(f"{td['YEAR']} - {td['TALB']}")
    return dest.is_dir() and any(p.is_file() and p.suffix.lower() in tagio.AUDIO_EXTENSIONS
                                 for p in dest.iterdir())


def _rip_preview_entries(meta: dict | None, total: int):
    """Build synthetic import entries from disc metadata for the *pre-rip* preview.
    One (pseudo-path, tagdict) per track — marked lossless (.flac) so the review
    shows the encode-profile picker, exactly like a real lossless import."""
    from pathlib import Path
    from chars import normalize
    meta = meta or {}
    titles = meta.get("tracks", []) or []
    # Disc metadata (MusicBrainz especially) uses typographic apostrophes; show the
    # review already normalized, exactly as import_tracks will write it.
    artist = normalize(meta.get("artist", "") or "")
    entries = []
    for n in range(1, total + 1):
        td = {
            "TRCK": str(n),
            "TIT2": normalize(titles[n - 1] or "") if n <= len(titles) else "",
            "TPE1": artist,
            "ALBUMARTIST": artist,
            "TALB": normalize(meta.get("album", "") or ""),
            "TCON": normalize(meta.get("genre", "") or ""),
            "YEAR": meta.get("year", ""),
        }
        entries.append((Path(f"track{n:02d}.flac"), td))
    return entries


def _serialize_entries(entries, root=None) -> list[dict]:
    from convert_lossless import LOSSLESS_EXTENSIONS
    rows = []
    for i, (path, td) in enumerate(entries):
        rows.append({
            "i": i,
            "src": str(path),
            "name": Path(path).name,
            "artist": td.get("TPE1", ""),
            "albumartist": td.get("ALBUMARTIST", ""),
            "title": td.get("TIT2", ""),
            "album": td.get("TALB", ""),
            "genre": td.get("TCON", ""),
            "year": td.get("YEAR", ""),
            "track": td.get("TRCK", ""),
            "disc": td.get("TPOS", ""),
            "bitrate": td.get("_MP3_BITRATE", ""),
            "lossless": Path(path).suffix.lower() in LOSSLESS_EXTENSIONS,
            "conflict": _dest_exists(root, td),
        })
    return rows


def _apply_entry_edits(entries, edited) -> None:
    """Apply browser-edited fields back onto the in-place (Path, tagdict) list.
    Tags map to ID3 frames; profile/art/conflict/skip ride in private (underscore)
    keys that import_tracks consumes (encode profile, cover choice, conflict
    add/skip, and an explicit user-requested album skip)."""
    if not edited:
        return
    rows = [row for row in edited if isinstance(row, dict)]
    by_i = {row.get("i"): row for row in rows}
    order = {row.get("i"): pos for pos, row in enumerate(rows)}   # submitted order
    field_map = {"artist": "TPE1", "albumartist": "ALBUMARTIST", "title": "TIT2",
                 "album": "TALB", "genre": "TCON", "year": "YEAR", "track": "TRCK"}
    for i, (_path, td) in enumerate(entries):
        row = by_i.get(i)
        if not row:
            continue
        if i in order:
            td["_ORDER"] = order[i]
        for key, frame in field_map.items():
            if key in row:
                td[frame] = row[key]
        if row.get("profile") and encoding.is_valid(row["profile"]):
            td["_ENCODE_PROFILE"] = row["profile"]
        if row.get("art_file"):
            td["_ART_FILE"] = row["art_file"]
        elif row.get("art_none"):
            td["_ART_NONE"] = True
        elif row.get("art_url"):
            td["_ART_URL"] = row["art_url"]
            if row.get("art_thumb") and row["art_thumb"] != row["art_url"]:
                td["_ART_THUMB"] = row["art_thumb"]   # smaller fallback download
        if row.get("conflict") in ("add", "skip"):
            td["_CONFLICT"] = row["conflict"]
        if row.get("skip") is True:
            td["_SKIP_IMPORT"] = True


# ── Runners ───────────────────────────────────────────────────────────────────

_STD_STEP_NAMES = [
    "Merge disc subfolders", "Fix missing tags", "Enforce ID3v2.3",
    "Strip extraneous tags", "Normalize special characters", "Normalize years",
    "Renumber tracks", "Zero-pad track numbers", "Set total track counts",
    "Rename album folders", "Deduplicate albums", "Rename artist folders",
    "Rename MP3 files", "Clean files",
]


def _run_standardize(job: Job, params: dict) -> None:
    import standardize as std
    from convert_lossless import step_convert_lossless

    root = Path(params["path"])
    dry_run = bool(params.get("dry_run", False))
    cfg = settings_mod.load(root)
    cover_art = cfg.get("cover_art", "folder")
    cover_art_size = cfg.get("cover_art_embed_size", 500)
    cover_art_quality = cfg.get("cover_art_jpeg_quality", 92)
    fetch_art_online = cfg.get("fetch_art_online", False)
    enforce_artist = cfg.get("enforce_artist_equals_album_artist", False)
    replace_brackets = cfg.get("replace_brackets_with_parentheses", False)
    compute_replay_gain = cfg.get("compute_replay_gain", False)
    preserve_replay_gain = cfg.get("preserve_replay_gain", False) or compute_replay_gain
    preserve_tcmp = cfg.get("preserve_tcmp", False)
    preserve_disc_numbers = cfg.get("preserve_disc_numbers", False)
    preserve_gapless = cfg.get("preserve_gapless", False)
    keep_apic = cover_art in ("embed", "both")

    at = job.ask_text
    ac = job.ask_choice

    print(f"Directory : {root}")
    print(f"Cover art : {cover_art}")
    print(f"Mode      : {'DRY RUN' if dry_run else 'LIVE'}")

    # Determinate progress across all phases we'll actually run (the optional ones
    # are known from cfg up front): lossless + the core STEPS + embed? + fetch?
    n_steps = len(std.STEPS)
    total_phases = 1 + n_steps
    if cover_art in ("embed", "both"):
        total_phases += 1
    if fetch_art_online:
        total_phases += 1
    if compute_replay_gain:
        total_phases += 1
    done_phases = 0

    job.set_progress("Convert lossless files", percent=int(done_phases / total_phases * 100))
    job.add_sep("Step 0: Convert lossless files")
    step_convert_lossless(root, dry_run, ask_choice=ac,
                          profile=cfg.get("import_profile", encoding.DEFAULT_PROFILE))
    done_phases += 1

    for idx, fn in enumerate(std.STEPS, 1):
        if job.cancelled:
            print("\nCancelled.")
            break
        name = _STD_STEP_NAMES[idx - 1] if idx <= len(_STD_STEP_NAMES) else fn.__name__
        job.set_progress(f"Step {idx}/{n_steps} · {name}",
                         percent=int(done_phases / total_phases * 100))
        job.add_sep(f"Step {idx}: {name}")
        if fn is std.step_strip_tags:
            fn(root, dry_run, keep_apic=keep_apic, keep_replay_gain=preserve_replay_gain,
               keep_tcmp=preserve_tcmp, keep_tpos=preserve_disc_numbers,
               keep_gapless=preserve_gapless)
        elif fn is std.step_merge_subfolders:
            fn(root, dry_run, preserve_tpos=preserve_disc_numbers)
        elif fn is std.step_renumber_tracks:
            fn(root, dry_run, respect_tpos=preserve_disc_numbers)
        elif fn is std.step_pad_tracks:
            fn(root, dry_run, respect_tpos=preserve_disc_numbers)
        elif fn is std.step_set_total_tracks:
            fn(root, dry_run, respect_tpos=preserve_disc_numbers)
        elif fn is std.step_normalize_year and replace_brackets:
            std.step_replace_title_brackets(root, dry_run)
            fn(root, dry_run)
        elif fn is std.step_clean_files:
            fn(root, dry_run, cover_art=cover_art, ask_choice=ac)
        elif fn is std.step_rename_files and enforce_artist:
            std.step_enforce_track_artist(root, dry_run)
            fn(root, dry_run)
        elif fn is std.step_fix_missing_tags:
            fn(root, dry_run, ask_text=at)
        elif fn is std.step_rename_artist_folders:
            fn(root, dry_run, ask_choice=ac)
        else:
            fn(root, dry_run)
        done_phases += 1

    if cover_art in ("embed", "both") and not job.cancelled:
        job.set_progress("Embed cover art", percent=int(done_phases / total_phases * 100))
        job.add_sep("Step 15: Embed cover art")
        std.step_embed_cover_art(root, dry_run, max_size=cover_art_size,
                                 delete_covers=(cover_art == "embed"),
                                 quality=cover_art_quality)
        done_phases += 1

    if fetch_art_online and not job.cancelled:
        job.set_progress("Fetch missing album art online",
                         percent=int(done_phases / total_phases * 100))
        job.add_sep("Step 16: Fetch missing album art online")
        std.step_fetch_missing_art(root, dry_run, settings=cfg,
                                   cover_art=cover_art, max_size=cover_art_size,
                                   quality=cover_art_quality)
        done_phases += 1

    if compute_replay_gain and not job.cancelled:
        job.set_progress("Compute ReplayGain", percent=int(done_phases / total_phases * 100))
        job.add_sep("Step 17: Compute ReplayGain")
        std.step_replay_gain(root, dry_run, cancelled=lambda: job.cancelled)
        done_phases += 1

    print("\nDone.")


def _run_import(job: Job, params: dict) -> None:
    from import_tracks import import_tracks

    root = Path(params["path"])
    source = Path(params["source"])
    dry_run = bool(params.get("dry_run", False))
    cfg = settings_mod.load(root)
    # Used by preview_fn to compute conflicts and the default encode profile.
    job.library_root = root
    job.import_profile = cfg.get("import_profile", encoding.DEFAULT_PROFILE)

    try:
        import_tracks(
            source, root, dry_run,
            cover_art=cfg.get("cover_art", "folder"),
            cover_art_size=cfg.get("cover_art_embed_size", 500),
            settings=cfg,
            cover_art_quality=cfg.get("cover_art_jpeg_quality", 92),
            preview_fn=job.preview_fn,   # all editing is graphical; no text/choice prompts
            overall=job.import_progress,  # total-progress bar + ETA (not per-file)
        )
        print("\nDone.")
    finally:
        # Drag-and-drop imports run from a temp upload dir we own — remove it.
        if params.get("cleanup_source"):
            import shutil
            shutil.rmtree(source, ignore_errors=True)


def _run_rip(job: Job, params: dict) -> None:
    """Read the disc, let the user review/edit metadata *before* ripping, then rip
    (with real per-track progress) and import — applying the pre-approved edits so
    there's no second review after the long rip."""
    import shutil
    import tempfile

    import rip_cd
    from import_tracks import import_tracks

    root = Path(params["path"])
    device = params["device"]
    dry_run = bool(params.get("dry_run", False))
    cfg = settings_mod.load(root)
    # Used by the preview to compute conflicts and the default encode profile.
    job.library_root = root
    job.import_profile = cfg.get("import_profile", encoding.DEFAULT_PROFILE)

    # ── Phase 1: read the disc (fast) — TOC + online/CD-Text metadata ─────────
    job.set_progress("Reading disc…")
    meta, total, track_lengths = rip_cd.read_disc(device, log_fn=job.append_log)
    if total <= 0:
        job.append_log("ERROR: could not read the disc (is one inserted?).")
        raise RuntimeError("Could not read the disc")

    # ── Phase 2: review/edit metadata BEFORE committing to the rip ───────────
    job.set_progress("Review metadata")
    prev_entries = _rip_preview_entries(meta, total)
    rows = _serialize_entries(prev_entries, root)
    res = job.ask_preview(rows, has_lossless=True)
    if job.cancelled or not res.get("proceed"):
        job.append_log("Cancelled before ripping — the disc was not read.")
        return
    approved = res.get("entries") or []
    approved_rows = [row for row in approved if isinstance(row, dict)]
    if approved_rows and all(row.get("skip") is True for row in approved_rows):
        job.append_log("No albums selected; nothing to rip.")
        return

    # Replay the approved edits onto the freshly-ripped files (same track order),
    # then proceed without a second review. Guarantee a profile so no entry is
    # dropped by import's post-preview lossless filter.
    def _replay(entries, has_lossless) -> bool:
        _apply_entry_edits(entries, approved)
        for _p, td in entries:
            if td.get("_ENCODE_PROFILE") is None:
                td["_ENCODE_PROFILE"] = job.import_profile
        return True

    rip_dir = Path(tempfile.mkdtemp(prefix="mp3tools_rip_"))
    ripped = False
    try:
        # rip_cd.rip() reports track-level progress in two phases (rip → convert);
        # map each onto its half of the bar so it advances monotonically 0→100%,
        # with an ETA. Shown as e.g. "Ripping track 4/11 · 18% · ETA 2:14".
        rip_started: float | None = None

        def progress_fn(done: float, total_t: int, phase: str) -> None:
            nonlocal rip_started
            if rip_started is None:
                rip_started = time.monotonic()
            seg = done / max(1, total_t)
            frac = min(1.0, max(0.0, seg * 0.5 + (0.5 if phase == "convert" else 0.0)))
            n = min(total_t, int(done) + 1)
            verb = "Converting" if phase == "convert" else "Ripping"
            eta = _eta(frac, 1.0, time.monotonic() - rip_started)
            job.set_progress(f"{verb} track {n}/{total_t} · {int(frac * 100)}%{eta}",
                             percent=int(frac * 100))

        # Reuse the metadata/TOC already read (skips a second lookup); the approved
        # tags are (re)written at import time via _replay, so stub tags don't matter.
        job.add_sep("Ripping disc")
        ripped = rip_cd.rip(device, rip_dir,
                            meta=meta, track_lengths=track_lengths,
                            log_fn=job.append_log,
                            progress_fn=progress_fn,
                            cancel_event=job.cancel_event)
        if not ripped or job.cancelled:
            return

        job.set_progress("")
        job.add_sep("Importing ripped tracks")
        import_tracks(
            rip_dir, root, dry_run,
            cover_art=cfg.get("cover_art", "folder"),
            cover_art_size=cfg.get("cover_art_embed_size", 500),
            settings=cfg,
            cover_art_quality=cfg.get("cover_art_jpeg_quality", 92),
            preview_fn=_replay,          # apply the pre-rip edits; no second review
            overall=job.import_progress,  # total-progress bar + ETA (not per-file)
        )
        print("\nDone.")
    finally:
        shutil.rmtree(rip_dir, ignore_errors=True)
        if ripped and cfg.get("eject_cd_after_import"):
            rip_cd.eject_device(device)


def _run_sync(job: Job, params: dict) -> None:
    import shutil
    import sync_library as sync

    library = Path(params["path"])
    device = Path(params["device"])
    dry_run = bool(params.get("dry_run", False))
    selection = params.get("selection", {})

    artists = sync.artists_from_selection(selection)
    plan = sync.combined_plan(library, device, artists)
    usage = shutil.disk_usage(device)
    net = max(0, plan.bytes_to_copy - plan.bytes_to_remove)

    print(f"Device : {device}")
    print(f"Mode   : {'DRY RUN' if dry_run else 'LIVE'}")
    print(f"Copy   : {len(plan.copy_files)} files ({sync.format_size(plan.bytes_to_copy)})")
    print(f"Delete : {len(plan.remove_files)} files ({sync.format_size(plan.bytes_to_remove)})")
    print(f"Free   : {sync.format_size(usage.free)}  (net needed {sync.format_size(net)})")

    if net > usage.free:
        raise RuntimeError(
            f"Not enough free space: need {sync.format_size(net)}, "
            f"free {sync.format_size(usage.free)}")
    if not (plan.copy_files or plan.remove_files or plan.remove_dirs):
        print("\nNothing to do — device already in sync.")
        return

    start = time.monotonic()

    def on_progress(action, name, df, tf, db, tb):
        if job.cancelled:
            raise _Cancelled()
        percent = int(db / tb * 100) if tb else (int(df / tf * 100) if tf else 0)
        eta = "" if dry_run else _eta(db, tb, time.monotonic() - start)
        job.set_progress(
            f"{df}/{tf} files · {sync.format_size(db)} / {sync.format_size(tb)}{eta}",
            percent=min(100, max(0, percent)))

    copied, rf, rd = sync.run_plan(plan, dry_run, on_progress=on_progress)
    verb_c = "Would copy" if dry_run else "Copied"
    verb_d = "would delete" if dry_run else "deleted"
    print(f"\n{verb_c} {copied}, {verb_d} {rf}, removed {rd} folders.")
    print("Dry run complete." if dry_run else "Sync complete.")


_RUNNERS = {
    "standardize": _run_standardize,
    "import": _run_import,
    "sync": _run_sync,
    "rip": _run_rip,
}


# ── Manager (single active job) ───────────────────────────────────────────────

class JobManager:
    def __init__(self) -> None:
        self.jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    def _active(self) -> Job | None:
        for job in self.jobs.values():
            if job.state in ("running", "waiting"):
                return job
        return None

    def start(self, kind: str, params: dict) -> Job:
        runner = _RUNNERS.get(kind)
        if runner is None:
            raise ValueError(f"unknown job kind: {kind!r}")
        with self._lock:
            if self._active() is not None:
                raise RuntimeError("another operation is already running")
            # Finished jobs (and their logs) otherwise accumulate for the life
            # of the process — keep only the most recent few.
            finished = [jid for jid, j in self.jobs.items()
                        if j.state in ("done", "error")]
            for jid in finished[:-5]:
                del self.jobs[jid]
            job = Job(kind)
            self.jobs[job.id] = job

        def worker() -> None:
            try:
                with _Capture(job):
                    runner(job, params)
            except _Cancelled:
                job.append_log("\nCancelled.")
            except BaseException as exc:  # noqa: BLE001 — surface to client
                job.error = str(exc)
                job.append_log(f"ERROR: {exc}")
                job.append_log(traceback.format_exc().rstrip())
                job.state = "error"
            finally:
                job.set_progress("")
                # Jobs rewrite tags/files behind browse's back; a mutagen
                # re-save can slip past the stat signatures (unchanged size +
                # coarse mtime), so drop the caches wholesale.
                try:
                    import browse
                    browse.invalidate_caches()
                except Exception:
                    pass
                if job.state != "error":
                    job.state = "done"

        job._thread = threading.Thread(target=worker, daemon=True)
        job._thread.start()
        return job

    def get(self, job_id: str) -> Job | None:
        return self.jobs.get(job_id)

    def active(self) -> Job | None:
        """The job currently running or waiting on input, if any."""
        return self._active()

    def respond(self, job_id: str, value) -> bool:
        job = self.jobs.get(job_id)
        if not job:
            return False
        job.respond(value)
        return True

    def cancel(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if not job:
            return False
        job.cancel()
        return True


MANAGER = JobManager()
