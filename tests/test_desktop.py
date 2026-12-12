"""
Desktop (native-window) mode: the app-level config that remembers which library
to reopen, the gate that holds the API closed until one *is* open, and the
/api/desktop/* picker surface.

None of it needs pywebview — the dialog helper short-circuits when there is no
window, which is exactly the headless case here.
"""
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import desktop
import server


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    """Redirect the app config at a tmp dir, never the developer's real one."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    return tmp_path


@pytest.fixture()
def client(tmp_path):
    (tmp_path / "lib").mkdir()
    server.set_root(tmp_path / "lib")
    return TestClient(server.app, client=("127.0.0.1", 12345))


@pytest.fixture()
def desktop_client(client, monkeypatch):
    """The same owner client, with the server believing it is in a native window."""
    monkeypatch.setattr(desktop, "ACTIVE", True)
    return client


# ── App config ───────────────────────────────────────────────────────────────

def test_remembers_last_root(cfg):
    lib = cfg / "Music"
    lib.mkdir()
    desktop.remember_root(lib)
    assert desktop.last_root() == str(lib.resolve())
    assert desktop.recent_roots() == [str(lib.resolve())]


def test_recent_is_most_recent_first_and_deduped(cfg):
    a, b = cfg / "A", cfg / "B"
    a.mkdir(); b.mkdir()
    desktop.remember_root(a)
    desktop.remember_root(b)
    desktop.remember_root(a)          # re-opening A moves it back to the front
    assert desktop.recent_roots() == [str(a.resolve()), str(b.resolve())]


def test_vanished_libraries_are_not_offered(cfg):
    gone, kept = cfg / "Gone", cfg / "Kept"
    gone.mkdir(); kept.mkdir()
    desktop.remember_root(kept)
    desktop.remember_root(gone)
    gone.rmdir()                      # e.g. an unmounted drive
    assert desktop.recent_roots() == [str(kept.resolve())]
    assert desktop.last_root() == ""  # nothing to reopen → the picker opens


def test_corrupt_config_is_survivable(cfg):
    desktop.config_dir().mkdir(parents=True, exist_ok=True)
    desktop.config_path().write_text("{not json")
    assert desktop.load_config() == {}
    assert desktop.last_root() == ""
    assert desktop.recent_roots() == []


def test_remember_root_rewrites_a_corrupt_config(cfg):
    desktop.config_dir().mkdir(parents=True, exist_ok=True)
    desktop.config_path().write_text("{not json")
    lib = cfg / "Music"
    lib.mkdir()
    desktop.remember_root(lib)
    assert json.loads(desktop.config_path().read_text())["last_root"] == str(lib.resolve())


# ── The /api/desktop surface ─────────────────────────────────────────────────

def test_desktop_routes_refused_when_not_in_a_window(client):
    assert client.post("/api/desktop/pick", json={}).status_code == 400
    assert client.get("/api/desktop/recent").status_code == 400
    assert client.post("/api/desktop/root", json={"path": "/tmp"}).status_code == 400


def test_desktop_routes_are_owner_only(desktop_client, tmp_path):
    """A LAN guest must not open dialogs on the owner's screen or repoint ROOT."""
    guest = TestClient(server.app, client=("192.168.1.50", 12345))
    assert guest.post("/api/desktop/pick", json={}).status_code == 403
    assert guest.post("/api/desktop/root", json={"path": str(tmp_path)}).status_code == 403
    assert guest.get("/api/desktop/recent").status_code == 403


def test_pick_with_no_window_reads_as_cancelled(desktop_client):
    assert desktop_client.post("/api/desktop/pick", json={"kind": "folder"}).json() == {"path": ""}


def test_pick_rejects_unknown_dialogs(desktop_client):
    assert desktop_client.post("/api/desktop/pick", json={"kind": "file"}).status_code == 400


def test_open_library_switches_root_and_remembers_it(desktop_client, cfg, tmp_path):
    other = tmp_path / "Other Library"
    other.mkdir()
    r = desktop_client.post("/api/desktop/root", json={"path": str(other)})
    assert r.status_code == 200
    assert r.json()["root"] == str(other.resolve())
    assert server.ROOT == other.resolve()
    assert desktop.last_root() == str(other.resolve())
    # …and the SPA is told which library it is now looking at.
    assert desktop_client.get("/api/whoami").json()["library"] == str(other.resolve())


def test_open_library_rejects_non_directories(desktop_client, cfg, tmp_path):
    f = tmp_path / "not-a-dir.txt"
    f.write_text("x")
    assert desktop_client.post("/api/desktop/root", json={"path": str(f)}).status_code == 400
    assert desktop_client.post("/api/desktop/root", json={"path": ""}).status_code == 400


def test_recent_lists_libraries_for_the_picker(desktop_client, cfg, tmp_path):
    lib = tmp_path / "Recent Library"
    lib.mkdir()
    desktop.remember_root(lib)
    data = desktop_client.get("/api/desktop/recent").json()
    assert str(lib.resolve()) in data["recent"]
    assert data["current"] == str(server.ROOT)


# ── The library gate ─────────────────────────────────────────────────────────

def test_api_is_closed_until_a_library_is_open(desktop_client, monkeypatch):
    monkeypatch.setattr(server, "LIBRARY_READY", False)
    assert desktop_client.get("/api/tree").status_code == 503
    assert desktop_client.get("/api/settings").status_code == 503
    assert desktop_client.post("/api/tags", json={}).status_code == 503


def test_bootstrap_surface_stays_open_with_no_library(desktop_client, cfg, monkeypatch):
    monkeypatch.setattr(server, "LIBRARY_READY", False)
    who = desktop_client.get("/api/whoami").json()
    assert who["desktop"] is True
    assert who["library"] == ""            # → the SPA shows the library picker
    assert desktop_client.get("/api/desktop/recent").status_code == 200
    assert desktop_client.post("/api/desktop/pick", json={}).status_code == 200
    assert desktop_client.get("/").status_code == 200      # the SPA shell itself


def test_whoami_reports_the_web_shell_by_default(client):
    who = client.get("/api/whoami").json()
    assert who["desktop"] is False
    assert who["library"] == str(server.ROOT)
