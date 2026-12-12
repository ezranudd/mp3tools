"""
fetch_art's failure handling — retries, source cooldown, time budgets, the search
cache and the thread-safe rate limiter. No network: `_http_get` is stubbed.
"""
import email.message
import io
import threading
import time
import urllib.error

import pytest

import fetch_art


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    fetch_art.reset_source_health()
    fetch_art._NEXT_SLOT.clear()
    # No real spacing between stubbed calls unless a test asks for it.
    monkeypatch.setattr(fetch_art, "_MIN_INTERVALS", {})
    yield
    fetch_art.reset_source_health()
    fetch_art._NEXT_SLOT.clear()


def _http_error(code, retry_after=None):
    hdrs = email.message.Message()
    if retry_after is not None:
        hdrs["Retry-After"] = str(retry_after)
    return urllib.error.HTTPError("https://x", code, "err", hdrs, io.BytesIO(b""))


def test_user_agent_has_contact_part():
    # MusicBrainz 503s a bare "name/version" UA on every request.
    assert "(" in fetch_art._USER_AGENT and ")" in fetch_art._USER_AGENT


def test_503_is_retried_then_succeeds(monkeypatch):
    calls = []

    def fake_get(url, timeout, headers=None, deadline=None, max_bytes=0):
        calls.append(url)
        if len(calls) == 1:
            raise _http_error(503, retry_after=0)
        return b'{"ok": 1}', "application/json"

    monkeypatch.setattr(fetch_art, "_http_get", fake_get)
    monkeypatch.setattr(fetch_art.time, "sleep", lambda s: None)
    assert fetch_art._request_json("https://mb", "musicbrainz") == {"ok": 1}
    assert len(calls) == 2
    assert fetch_art.source_down("musicbrainz") is None


def test_persistent_503_puts_source_on_cooldown(monkeypatch):
    calls = []

    def fake_get(*a, **k):
        calls.append(1)
        raise _http_error(503, retry_after=0)

    monkeypatch.setattr(fetch_art, "_http_get", fake_get)
    monkeypatch.setattr(fetch_art.time, "sleep", lambda s: None)
    with pytest.raises(RuntimeError, match="rate-limited"):
        fetch_art._request_bytes("https://mb", "musicbrainz")
    n = len(calls)
    assert fetch_art.source_down("musicbrainz")
    # While cooling down the source is skipped without touching the network.
    with pytest.raises(RuntimeError, match="skipped"):
        fetch_art._request_bytes("https://mb", "musicbrainz")
    assert len(calls) == n


def test_unreachable_source_goes_on_cooldown(monkeypatch):
    def fake_get(*a, **k):
        raise urllib.error.URLError("Name or service not known")

    monkeypatch.setattr(fetch_art, "_http_get", fake_get)
    with pytest.raises(RuntimeError):
        fetch_art._request_bytes("https://itunes", "itunes")
    assert "unreachable" in fetch_art.source_down("itunes")


def test_404_does_not_mark_source_down(monkeypatch):
    def fake_get(*a, **k):
        raise _http_error(404)

    monkeypatch.setattr(fetch_art, "_http_get", fake_get)
    with pytest.raises(RuntimeError, match="not found"):
        fetch_art._request_bytes("https://caa", "coverartarchive")
    assert fetch_art.source_down("coverartarchive") is None


def test_auto_search_skips_down_source_and_falls_through(monkeypatch):
    seen = []

    def fake_source(source, artist, album, settings=None, limit=5, deadline=None):
        seen.append(source)
        if source == "itunes":
            raise RuntimeError("iTunes request failed: unreachable")
        return [fetch_art._result(source, artist, album, "", "https://img", 220)]

    monkeypatch.setattr(fetch_art, "search_source", fake_source)
    cfg = {"art_sources": {"itunes": True, "musicbrainz": True}}
    res = fetch_art.search_art_sources("A", "B", cfg, interactive=False)
    assert seen == ["itunes", "musicbrainz"]
    assert res[0]["source"] == "musicbrainz"


def test_interactive_search_returns_within_budget_when_a_source_hangs(monkeypatch):
    release = threading.Event()

    def fake_source(source, artist, album, settings=None, limit=5, deadline=None):
        if source == "musicbrainz":
            release.wait(5)          # a source that never answers in time
            return []
        return [fetch_art._result(source, artist, album, "", "https://img", 220)]

    monkeypatch.setattr(fetch_art, "search_source", fake_source)
    cfg = {"art_sources": {"itunes": True, "musicbrainz": True}}
    t0 = time.monotonic()
    try:
        res = fetch_art.search_art_sources("A", "B", cfg, interactive=True, budget=0.3)
    finally:
        release.set()
    assert time.monotonic() - t0 < 2.5
    assert [r["source"] for r in res] == ["itunes"]


def test_search_results_are_cached(monkeypatch):
    calls = []

    def fake_source(source, artist, album, settings=None, limit=5, deadline=None):
        calls.append(source)
        return [fetch_art._result(source, artist, album, "", "https://img", 220)]

    monkeypatch.setattr(fetch_art, "search_source", fake_source)
    cfg = {"art_sources": {"itunes": True}}
    a = fetch_art.search_art_sources("Artist", "Album", cfg, interactive=True)
    a[0]["url"] = "mutated"          # callers can't poison the cache
    b = fetch_art.search_art_sources("Artist", "Album", cfg, interactive=True)
    assert calls == ["itunes"]
    assert b[0]["url"] == "https://img"


def test_failed_search_is_not_cached(monkeypatch):
    calls = []

    def fake_source(source, artist, album, settings=None, limit=5, deadline=None):
        calls.append(source)
        raise RuntimeError("down")

    monkeypatch.setattr(fetch_art, "search_source", fake_source)
    cfg = {"art_sources": {"itunes": True}}
    for _ in range(2):
        with pytest.raises(RuntimeError):
            fetch_art.search_art_sources("A", "B", cfg)
    assert calls == ["itunes", "itunes"]


def test_rate_limiter_spaces_concurrent_callers(monkeypatch):
    monkeypatch.setattr(fetch_art, "_MIN_INTERVALS", {"musicbrainz": 0.1})
    starts = []
    lock = threading.Lock()

    def worker():
        fetch_art._rate_limit("musicbrainz")
        with lock:
            starts.append(time.monotonic())

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    starts.sort()
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    assert all(g >= 0.08 for g in gaps), gaps


def test_rate_limit_respects_deadline(monkeypatch):
    monkeypatch.setattr(fetch_art, "_MIN_INTERVALS", {"musicbrainz": 10})
    fetch_art._rate_limit("musicbrainz")
    with pytest.raises(fetch_art._Deadline):
        fetch_art._rate_limit("musicbrainz", deadline=time.monotonic() + 0.5)


def test_bounded_read_enforces_wall_clock_and_size():
    class Slow:
        def read(self, n):
            time.sleep(0.05)
            return b"x" * 10

    with pytest.raises(fetch_art._Deadline):
        fetch_art._read_bounded(Slow(), time.monotonic() + 0.12, 10**9)

    class Big:
        def read(self, n):
            return b"x" * n

    with pytest.raises(RuntimeError, match="too large"):
        fetch_art._read_bounded(Big(), time.monotonic() + 5, 100_000)
