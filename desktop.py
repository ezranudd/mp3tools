#!/usr/bin/env python3
"""
Desktop (native-window) mode — the pywebview shell around the same FastAPI app.

pywebview is an optional dependency (the ``desktop`` extra), so it is imported
lazily inside run()/the dialog helpers: importing *this* module must stay free of
it, because server.py imports it unconditionally to read ACTIVE.

Two things live here that the web UI has no use for:

  * **app-level config** (``~/.config/mp3tools/desktop.json``) — the library root
    the app reopens on launch, plus the recent list. The web UI takes its root
    from argv; a desktop app has to remember it, so ``root`` is optional under
    ``--desktop`` and the SPA shows a picker when there is nothing to reopen.
  * **native file dialogs** — the SPA asks for a folder over HTTP
    (``/api/desktop/pick``); we marshal that to the pywebview window and hand
    back a real filesystem path. Because the path is real, desktop imports go
    straight to an import job — no uploading a local folder to a local server.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

# True once run() has taken over the process. server.py keys /api/desktop/* and
# the SPA's native affordances off this; it stays False for plain web serving.
ACTIVE: bool = False

# The live pywebview Window — file dialogs are methods on it.
_WINDOW = None

_RECENT_LIMIT = 8


# ── App-level config (not per-library: that is settings.py) ───────────────────

def config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or "~/.config"
    return Path(base).expanduser() / "mp3tools"


def config_path() -> Path:
    return config_dir() / "desktop.json"


def load_config() -> dict:
    """Best-effort: a missing or corrupt config is an empty one. Losing this file
    only costs the remembered root — the picker opens instead."""
    try:
        with open(config_path(), encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def save_config(cfg: dict) -> None:
    try:
        config_dir().mkdir(parents=True, exist_ok=True)
        with open(config_path(), "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except Exception:
        pass


def recent_roots() -> list[str]:
    """Remembered libraries, most recent first. Paths that no longer resolve to a
    directory are dropped — a library on an unmounted drive isn't offerable."""
    cfg = load_config()
    raw = cfg.get("recent_roots")
    out: list[str] = []
    for p in raw if isinstance(raw, list) else []:
        if isinstance(p, str) and p not in out and Path(p).is_dir():
            out.append(p)
    return out[:_RECENT_LIMIT]


def last_root() -> str:
    """The library to reopen on launch; "" when there is none to reopen."""
    p = load_config().get("last_root")
    return p if isinstance(p, str) and p and Path(p).is_dir() else ""


def remember_root(path) -> None:
    """Record `path` as the library to reopen, and push it onto the recent list."""
    p = str(Path(path).expanduser().resolve())
    cfg = load_config()
    cfg["last_root"] = p
    cfg["recent_roots"] = [p] + [x for x in recent_roots() if x != p][:_RECENT_LIMIT - 1]
    save_config(cfg)


# ── Native dialogs ───────────────────────────────────────────────────────────

def pick_folder(directory: str = "") -> str:
    """Open a native folder chooser; "" if cancelled (or if we aren't in a window).

    Called from a uvicorn worker thread — the same off-main-thread position
    pywebview's own js_api handlers run in, which is what create_file_dialog is
    built to be called from.
    """
    if _WINDOW is None:
        return ""
    import webview
    # pywebview 6 renamed the constants (FileDialog.FOLDER); the old module-level
    # FOLDER_DIALOG still works but warns. The extra isn't version-pinned, so try
    # the new spelling and fall back.
    kind = getattr(getattr(webview, "FileDialog", None), "FOLDER", None)
    if kind is None:
        kind = webview.FOLDER_DIALOG
    start = directory if directory and Path(directory).is_dir() else ""
    result = _WINDOW.create_file_dialog(kind, directory=start)
    if not result:                      # cancelled → None (or () on older builds)
        return ""
    return str(result[0]) if isinstance(result, (list, tuple)) else str(result)


# ── Launch ───────────────────────────────────────────────────────────────────

def run(app, host: str, port: int, *, title: str = "mp3tools") -> None:
    """Serve `app` on a background thread and open it in a native window. Blocks
    until the window is closed."""
    global ACTIVE, _WINDOW
    import threading
    import uvicorn
    try:
        import webview
    except ImportError:
        raise SystemExit('--desktop needs pywebview: '
                         'pip install -e ".[desktop]" --break-system-packages')

    ACTIVE = True
    threading.Thread(
        target=lambda: uvicorn.run(app, host=host, port=port,
                                   log_level="warning",
                                   timeout_keep_alive=65,
                                   # See the note in server.main(): we must see the
                                   # real socket peer for _is_owner to hold.
                                   proxy_headers=False),
        daemon=True,
    ).start()
    # Under --lan the server binds 0.0.0.0, which is not an address to *browse*
    # to: point the window at loopback so it stays the owner (see _is_owner).
    ui_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    _WINDOW = webview.create_window(title, f"http://{ui_host}:{port}",
                                    width=1280, height=820, min_size=(820, 560))
    # private_mode=False is REQUIRED, not a preference: pywebview defaults it to
    # True, which leaves `localStorage` undefined. static/mode.js reads it while
    # the module graph is evaluating, so in private mode the whole SPA dies before
    # boot() with "Can't find variable: localStorage" and the window renders an
    # empty shell. It also makes the theme, browse/edit mode and device id persist
    # across launches, which is what a desktop app should do anyway.
    webview.start(private_mode=False, storage_path=str(config_dir() / "webview"))
