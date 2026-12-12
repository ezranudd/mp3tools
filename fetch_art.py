"""
Online album art fetching.

Public API
  search_art_sources(artist, album, settings, interactive=False) -> list[dict]
  search_itunes(artist, album, limit=5)                          -> list[dict]
  fetch_artwork(url)                                             -> (bytes, mime)
  normalize_cover_art(data, mime, max_size, quality)             -> (bytes, "image/jpeg")
  resize_artwork = normalize_cover_art  (back-compat alias)
"""
import difflib
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, wait as _wait_futures

CONFIDENT_MATCH_SCORE = 140
SOURCE_ORDER = ("itunes", "musicbrainz", "theaudiodb", "discogs")
AUTO_SOURCES = ("itunes", "musicbrainz", "theaudiodb")
SOURCE_LABELS = {
    "itunes": "iTunes",
    "musicbrainz": "MusicBrainz",
    "coverartarchive": "Cover Art Archive",
    "theaudiodb": "TheAudioDB",
    "discogs": "Discogs",
}

_MIN_INTERVALS = {
    "itunes": 0.5,
    "musicbrainz": 1.05,
    "coverartarchive": 0.25,
    "theaudiodb": 2.0,
    "discogs": 1.0,
}
# MusicBrainz rejects (HTTP 503, every time) a bare "name/version" User-Agent; its
# policy wants "Application/version ( contact )". Keep the parenthesized part.
_USER_AGENT = "mp3tools/1.0.0 ( self-hosted music library manager )"
_ARTWORK_SIZE_RE = re.compile(r"/(\d+)x(\d+)bb\.(jpg|jpeg|png)(?:\?|$)", re.I)

# ── Time budgets ──────────────────────────────────────────────────────────────
# urllib's `timeout` bounds each socket operation, not the whole request, so a
# slow drip could stall far longer. Every request also gets a hard wall-clock
# deadline, and a search as a whole gets a budget.
INTERACTIVE_SEARCH_BUDGET = 15.0   # picker / import preview (sources run in parallel)
AUTO_SEARCH_BUDGET = 25.0          # unattended import / standardize (sources in order)
FETCH_TIMEOUT = 20.0               # one image download, total
MAX_IMAGE_BYTES = 25 * 1024 * 1024

# ── Source health (circuit breaker) ───────────────────────────────────────────
# A source that is down / blocking / throttling is skipped for a while, so a
# batch of albums pays its timeout once instead of once per album.
SOURCE_COOLDOWN = 120.0
_MAX_RETRY_AFTER = 3.0             # longest Retry-After we'll honor inline

_RATE_LOCK = threading.Lock()
_NEXT_SLOT: dict[str, float] = {}
_DOWN_UNTIL: dict[str, float] = {}
_DOWN_REASON: dict[str, str] = {}

# Recent search results, so the preview's search and the picker (or a re-run)
# don't hit the network twice for the same album.
_SEARCH_CACHE_TTL = 600.0
_SEARCH_CACHE_MAX = 256
_SEARCH_CACHE: dict[tuple, tuple[float, list[dict]]] = {}
_SEARCH_CACHE_LOCK = threading.Lock()


class _Deadline(RuntimeError):
    """The request's / search's wall-clock budget ran out."""


def enabled_sources(settings: dict | None,
                    interactive: bool = False) -> list[str]:
    source_flags = settings.get("art_sources", {}) if isinstance(settings, dict) else {}
    if not isinstance(source_flags, dict):
        source_flags = {}

    order = settings.get("art_source_order", SOURCE_ORDER) if isinstance(settings, dict) else SOURCE_ORDER
    if not isinstance(order, list) or not order:
        order = list(SOURCE_ORDER)

    result: list[str] = []
    for source in order:
        if source not in SOURCE_ORDER:
            continue
        if source == "discogs" and not interactive:
            continue
        if source not in AUTO_SOURCES and source != "discogs":
            continue
        if source_flags.get(source, source == "itunes"):
            result.append(source)
    return result


def source_down(provider: str) -> str | None:
    """Why *provider* is cooling down after a failure, or None if it's usable."""
    until = _DOWN_UNTIL.get(provider, 0.0)
    if until and time.monotonic() < until:
        return _DOWN_REASON.get(provider, "unavailable")
    return None


def _mark_down(provider: str, reason: str) -> None:
    _DOWN_UNTIL[provider] = time.monotonic() + SOURCE_COOLDOWN
    _DOWN_REASON[provider] = reason


def _mark_up(provider: str) -> None:
    _DOWN_UNTIL.pop(provider, None)
    _DOWN_REASON.pop(provider, None)


def reset_source_health() -> None:
    """Forget cooldowns and cached searches (tests; a manual 'try again')."""
    _DOWN_UNTIL.clear()
    _DOWN_REASON.clear()
    with _SEARCH_CACHE_LOCK:
        _SEARCH_CACHE.clear()


def _remaining(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    left = deadline - time.monotonic()
    if left <= 0:
        raise _Deadline("timed out")
    return left


def _rate_limit(provider: str, deadline: float | None = None) -> None:
    """Space requests to *provider*. Thread-safe: each caller reserves the next
    slot under a lock, so concurrent searches (the import preview searches every
    album at once) queue up instead of bursting and tripping the server's limit."""
    interval = _MIN_INTERVALS.get(provider, 0.5)
    with _RATE_LOCK:
        now = time.monotonic()
        slot = max(now, _NEXT_SLOT.get(provider, 0.0))
        if deadline is not None and slot >= deadline:
            raise _Deadline("timed out waiting for rate limit")
        _NEXT_SLOT[provider] = slot + interval
    delay = slot - now
    if delay > 0:
        time.sleep(delay)


def _read_bounded(resp, deadline: float, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        if time.monotonic() > deadline:
            raise _Deadline("download too slow")
        chunk = resp.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise RuntimeError("response too large")
        chunks.append(chunk)
    return b"".join(chunks)


def _http_get(url: str, timeout: float, headers: dict | None = None,
              deadline: float | None = None,
              max_bytes: int = MAX_IMAGE_BYTES) -> tuple[bytes, str]:
    """GET *url* within min(timeout, deadline) wall-clock seconds."""
    req_headers = {"User-Agent": _USER_AGENT}
    if headers:
        req_headers.update(headers)
    own_deadline = time.monotonic() + timeout
    deadline = own_deadline if deadline is None else min(deadline, own_deadline)
    sock_timeout = max(0.5, _remaining(deadline))
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=sock_timeout) as resp:
        data = _read_bounded(resp, deadline, max_bytes)
        mime = resp.headers.get_content_type() or "application/octet-stream"
    return data, mime


def _retry_after(err: urllib.error.HTTPError) -> float:
    try:
        return max(0.5, float(err.headers.get("Retry-After", "1")))
    except (TypeError, ValueError):
        return 1.0


def _request_bytes(url: str, provider: str, timeout: float = 12,
                   headers: dict | None = None,
                   deadline: float | None = None,
                   retries: int = 2) -> tuple[bytes, str]:
    label = SOURCE_LABELS.get(provider, provider)
    down = source_down(provider)
    if down:
        raise RuntimeError(f"{label} skipped ({down}; retrying in a few minutes)")
    attempt = 0
    while True:
        try:
            _rate_limit(provider, deadline)
            data, mime = _http_get(url, timeout, headers, deadline)
            _mark_up(provider)
            return data, mime
        except urllib.error.HTTPError as e:
            if e.code == 404:
                # Normal for e.g. a release group without art; not a health problem.
                raise RuntimeError(f"{label}: not found") from e
            if e.code in (429, 502, 503, 504) and attempt < retries:
                wait = _retry_after(e)
                left = None if deadline is None else deadline - time.monotonic()
                if wait <= _MAX_RETRY_AFTER and (left is None or left > wait + 1):
                    attempt += 1
                    time.sleep(wait)
                    continue
            reason = (f"HTTP {e.code}" if e.code not in (429, 503)
                      else f"rate-limited / busy (HTTP {e.code})")
            if e.code >= 429 or e.code in (401, 403):
                _mark_down(provider, reason)
            raise RuntimeError(f"{label} request failed: {reason}") from e
        except _Deadline as e:
            raise RuntimeError(f"{label} request failed: {e}") from e
        except Exception as e:
            if deadline is not None and time.monotonic() >= deadline - 0.1:
                # The caller's budget ran out mid-request; not the source's fault.
                raise RuntimeError(f"{label} request failed: timed out") from e
            # DNS / connection refused / socket timeout: the source (or network)
            # is unreachable — don't make every following album wait on it too.
            _mark_down(provider, f"unreachable: {e}")
            raise RuntimeError(f"{label} request failed: {e}") from e


def _request_json(url: str, provider: str, timeout: float = 12,
                  headers: dict | None = None,
                  deadline: float | None = None) -> dict:
    data, _ = _request_bytes(url, provider, timeout=timeout, headers=headers,
                             deadline=deadline)
    try:
        return json.loads(data)
    except Exception as e:
        raise RuntimeError(f"{SOURCE_LABELS.get(provider, provider)} parse error: {e}") from e


def _full_size_artwork_url(url: str) -> tuple[str, str]:
    full_url = re.sub(
        r"/\d+x\d+bb\.(jpg|jpeg|png)(?=\?|$)",
        "/3000x3000bb.\\1",
        url,
        count=1,
        flags=re.I,
    )
    m = _ARTWORK_SIZE_RE.search(full_url)
    size = f"{m.group(1)}x{m.group(2)}" if m else ""
    return full_url, size


def _norm(value: str) -> str:
    value = value.lower().replace("&", " and ")
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return " ".join(value.split())


# Edition / version qualifiers that shouldn't block a match ("Album (Deluxe Edition)"
# vs "Album"). Used to broaden provider queries and to compare base titles.
_EDITION_KEYWORDS = (
    r"deluxe|expanded|remaster(?:ed)?|anniversary|"
    r"(?:special|limited|collector'?s?|standard|super ?deluxe)(?: edition)?|"
    r"bonus(?: tracks?)?|reissue|re-?issue|mono|stereo|explicit|clean|"
    r"original (?:motion picture )?soundtrack|edition|version|"
    r"disc\s*\d+|cd\s*\d+|vol(?:ume)?\.?\s*\d+"
)
_EDITION_PAREN = re.compile(
    r"\s*[\(\[][^\)\]]*\b(?:" + _EDITION_KEYWORDS + r")\b[^\)\]]*[\)\]]", re.I)
_EDITION_TRAIL = re.compile(
    r"\s*[-–—:]\s*[^-–—:]*\b(?:" + _EDITION_KEYWORDS + r")\b.*$", re.I)


def _strip_edition(name: str) -> str:
    """Drop edition/version qualifiers so similar titles match. Keeps the original
    if stripping would empty it."""
    s = _EDITION_PAREN.sub("", name or "")
    s = _EDITION_TRAIL.sub("", s)
    s = s.strip(" -–—:")
    return s or (name or "")


def _ratio(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a, b).ratio() if a and b else 0.0


def _overlap_score(wanted: str, candidate: str, weight: int) -> int:
    wanted_tokens = set(wanted.split())
    candidate_tokens = set(candidate.split())
    if not wanted_tokens or not candidate_tokens:
        return 0
    return int(weight * (len(wanted_tokens & candidate_tokens) / len(wanted_tokens)))


def _match_score(wanted_artist: str, wanted_album: str,
                 found_artist: str, found_album: str) -> int:
    artist = _norm(wanted_artist)
    album  = _norm(wanted_album)
    found_artist_n = _norm(found_artist)
    found_album_n  = _norm(found_album)
    base_album   = _norm(_strip_edition(wanted_album))
    found_base    = _norm(_strip_edition(found_album))

    score = 0
    if artist and found_artist_n == artist:
        score += 100
    elif artist and (artist in found_artist_n or found_artist_n in artist):
        score += 60
    else:
        score += max(_overlap_score(artist, found_artist_n, 30),
                     int(_ratio(artist, found_artist_n) * 30))

    if album and found_album_n == album:
        score += 120
    elif base_album and base_album == found_base:   # differ only by an edition tag
        score += 105
    elif album and found_album_n.startswith(album + " "):
        score += 90
    elif album and album in found_album_n:
        score += 70
    elif album and found_album_n in album:
        score += 50
    else:
        score += max(_overlap_score(album, found_album_n, 40),
                     int(_ratio(album, found_album_n) * 60))

    if album and "tribute" not in album and "tribute" in found_album_n:
        score -= 40
    if album and "karaoke" not in album and "karaoke" in found_album_n:
        score -= 40
    if album and "solo violin" not in album and "solo violin" in found_album_n:
        score -= 30

    return score


def _result(source: str, artist: str, album: str, year: str,
            url: str, score: int, size: str = "",
            detail_url: str = "", thumb: str = "") -> dict:
    return {
        "source": source,
        "source_label": SOURCE_LABELS[source],
        "artist": artist,
        "album": album,
        "year": year,
        "size": size,
        "url": url,
        "thumb": thumb or url,
        "score": score,
        "detail_url": detail_url,
    }


def search_itunes(artist: str, album: str, limit: int = 5,
                  deadline: float | None = None) -> list[dict]:
    """Query iTunes Search API and return normalized art results."""
    term = f"{artist} {_strip_edition(album)}".strip()
    params = urllib.parse.urlencode({"term": term, "entity": "album", "limit": limit})
    url = f"https://itunes.apple.com/search?{params}"
    data = _request_json(url, "itunes", timeout=10, deadline=deadline)

    results = []
    for item in data.get("results", []):
        art_url = item.get("artworkUrl100", "")
        thumb = ""
        if art_url:
            thumb = re.sub(r"/\d+x\d+bb\.(jpg|jpeg|png)(?=\?|$)",
                           "/600x600bb.\\1", art_url, count=1, flags=re.I)
            art_url, size = _full_size_artwork_url(art_url)
        else:
            size = ""
        artist_name = item.get("artistName", "")
        album_name = item.get("collectionName", "")
        results.append(_result(
            "itunes",
            artist_name,
            album_name,
            str(item.get("releaseDate", ""))[:4],
            art_url,
            _match_score(artist, album, artist_name, album_name),
            size=size,
            detail_url=item.get("collectionViewUrl", ""),
            thumb=thumb,
        ))
    return sorted(results, key=lambda r: r["score"], reverse=True)


def _musicbrainz_artist_credit(item: dict) -> str:
    parts = []
    for credit in item.get("artist-credit", []):
        if isinstance(credit, dict):
            name = credit.get("name")
            if name:
                parts.append(name)
    return " ".join(parts)


def _caa_front(mbid: str, deadline: float | None) -> tuple[str, str, str]:
    """(art_url, thumb, size) for a release group's front cover, or empty strings."""
    try:
        art_data = _request_json(
            f"https://coverartarchive.org/release-group/{mbid}/",
            "coverartarchive",
            timeout=10,
            deadline=deadline,
        )
    except RuntimeError:
        return "", "", ""
    for image in art_data.get("images", []):
        if not image.get("front"):
            continue
        thumbs = image.get("thumbnails", {})
        art_url = thumbs.get("1200") or thumbs.get("large") or image.get("image", "")
        thumb = thumbs.get("500") or thumbs.get("large") or ""
        size = "1200" if thumbs.get("1200") else "500" if thumbs.get("large") else ""
        return art_url, thumb, size
    return "", "", ""


def search_musicbrainz(artist: str, album: str, limit: int = 5,
                       deadline: float | None = None) -> list[dict]:
    """Search MusicBrainz release-groups and resolve front art from Cover Art Archive."""
    safe_artist = artist.replace('"', "")
    safe_album = _strip_edition(album).replace('"', "")
    query = f'artist:"{safe_artist}" AND releasegroup:"{safe_album}"'
    params = urllib.parse.urlencode({
        "query": query,
        "fmt": "json",
        "limit": min(max(limit, 1), 10),
    })
    url = f"https://musicbrainz.org/ws/2/release-group/?{params}"
    data = _request_json(url, "musicbrainz", timeout=12, deadline=deadline)

    candidates = []
    for item in data.get("release-groups", []):
        mbid = item.get("id", "")
        if not mbid:
            continue
        title = item.get("title", "")
        found_artist = _musicbrainz_artist_credit(item)
        score = _match_score(artist, album, found_artist, title)
        candidates.append((score, mbid, title, found_artist, item))
    candidates.sort(key=lambda c: c[0], reverse=True)
    if not candidates:
        return []

    # One Cover Art Archive lookup per candidate (~1 s each, via archive.org).
    # Run them concurrently — the CAA rate limiter still staggers the starts.
    with ThreadPoolExecutor(max_workers=min(4, len(candidates))) as pool:
        arts = list(pool.map(lambda c: _caa_front(c[1], deadline), candidates))

    results = []
    for (score, mbid, title, found_artist, item), (art_url, thumb, size) in zip(candidates, arts):
        if not art_url:
            continue
        results.append(_result(
            "musicbrainz",
            found_artist,
            title,
            str(item.get("first-release-date", ""))[:4],
            art_url,
            score,
            size=size,
            detail_url=f"https://musicbrainz.org/release-group/{mbid}",
            thumb=thumb,
        ))
    return sorted(results, key=lambda r: r["score"], reverse=True)


def search_theaudiodb(artist: str, album: str, api_key: str = "",
                      limit: int = 5, deadline: float | None = None) -> list[dict]:
    """Search TheAudioDB album endpoint. Requires an API key."""
    if not api_key:
        return []
    params = urllib.parse.urlencode({"s": artist, "a": _strip_edition(album)})
    url = f"https://www.theaudiodb.com/api/v1/json/{urllib.parse.quote(api_key)}/searchalbum.php?{params}"
    data = _request_json(url, "theaudiodb", timeout=12, deadline=deadline)

    results = []
    for item in (data.get("album") or [])[:limit]:
        art_url = item.get("strAlbumThumbHQ") or item.get("strAlbumThumb") or ""
        if not art_url:
            continue
        artist_name = item.get("strArtist", "")
        album_name = item.get("strAlbum", "")
        results.append(_result(
            "theaudiodb",
            artist_name,
            album_name,
            str(item.get("intYearReleased", ""))[:4],
            art_url,
            _match_score(artist, album, artist_name, album_name),
            detail_url=f"https://www.theaudiodb.com/album/{item.get('idAlbum', '')}",
            thumb=item.get("strAlbumThumb") or "",
        ))
    return sorted(results, key=lambda r: r["score"], reverse=True)


def search_discogs(artist: str, album: str, token: str = "",
                   limit: int = 5, deadline: float | None = None) -> list[dict]:
    """Search Discogs releases. Intended for interactive candidate selection only."""
    params = urllib.parse.urlencode({
        "artist": artist,
        "release_title": _strip_edition(album),
        "type": "release",
        "per_page": min(max(limit, 1), 10),
    })
    url = f"https://api.discogs.com/database/search?{params}"
    headers = {}
    if token:
        headers["Authorization"] = f"Discogs token={token}"
    data = _request_json(url, "discogs", timeout=12, headers=headers,
                         deadline=deadline)

    results = []
    for item in data.get("results", []):
        art_url = item.get("cover_image", "")
        if not art_url:
            continue
        title = item.get("title", "")
        if " - " in title:
            found_artist, album_name = title.split(" - ", 1)
        else:
            found_artist, album_name = artist, title
        results.append(_result(
            "discogs",
            found_artist,
            album_name,
            str(item.get("year", "")),
            art_url,
            _match_score(artist, album, found_artist, album_name),
            detail_url=f"https://www.discogs.com{item.get('uri', '')}",
            thumb=item.get("thumb") or "",
        ))
    return sorted(results, key=lambda r: r["score"], reverse=True)


def search_source(source: str, artist: str, album: str,
                  settings: dict | None = None, limit: int = 5,
                  deadline: float | None = None) -> list[dict]:
    settings = settings or {}
    if source == "itunes":
        return search_itunes(artist, album, limit=limit, deadline=deadline)
    if source == "musicbrainz":
        return search_musicbrainz(artist, album, limit=limit, deadline=deadline)
    if source == "theaudiodb":
        return search_theaudiodb(
            artist, album,
            api_key=str(settings.get("theaudiodb_api_key", "") or ""),
            limit=limit, deadline=deadline,
        )
    if source == "discogs":
        return search_discogs(
            artist, album,
            token=str(settings.get("discogs_token", "") or ""),
            limit=limit, deadline=deadline,
        )
    return []


def _sort_results(results: list[dict]) -> list[dict]:
    return sorted(results,
                  key=lambda r: (r.get("score", 0), -SOURCE_ORDER.index(r["source"])),
                  reverse=True)


def search_art_sources(artist: str, album: str, settings: dict | None = None,
                       interactive: bool = False, limit: int = 5,
                       budget: float | None = None) -> list[dict]:
    """Search enabled sources and return normalized results, best first.

    Interactive (picker / import preview): every enabled source runs in
    parallel, and whatever has answered within *budget* seconds is returned.
    Unattended: sources are tried in configured order, stopping at the first
    confident match or when *budget* runs out. Sources cooling down after a
    recent failure are skipped instantly. Raises RuntimeError only when nothing
    was found and at least one source failed.
    """
    sources = enabled_sources(settings, interactive=interactive)
    if budget is None:
        budget = INTERACTIVE_SEARCH_BUDGET if interactive else AUTO_SEARCH_BUDGET
    key = (_norm(artist), _norm(album), interactive, limit, tuple(sources))
    now = time.monotonic()
    with _SEARCH_CACHE_LOCK:
        hit = _SEARCH_CACHE.get(key)
        if hit and now - hit[0] < _SEARCH_CACHE_TTL:
            return [dict(r) for r in hit[1]]

    deadline = now + budget
    results: list[dict] = []
    errors: list[str] = []
    complete = True

    if interactive and len(sources) > 1:
        pool = ThreadPoolExecutor(max_workers=len(sources))
        futures = {pool.submit(search_source, src, artist, album, settings,
                               limit, deadline): src for src in sources}
        done, pending = _wait_futures(futures, timeout=budget + 1)
        pool.shutdown(wait=False, cancel_futures=True)
        for fut in done:
            try:
                results.extend(fut.result())
            except RuntimeError as e:
                errors.append(str(e))
                complete = False
            except Exception as e:      # a parser bug in one source mustn't sink the rest
                errors.append(f"{SOURCE_LABELS.get(futures[fut], futures[fut])}: {e}")
                complete = False
        for fut in pending:
            errors.append(f"{SOURCE_LABELS.get(futures[fut], futures[fut])} timed out")
            complete = False
    else:
        for source in sources:
            if time.monotonic() >= deadline:
                errors.append(f"{SOURCE_LABELS.get(source, source)} skipped (time budget spent)")
                complete = False
                break
            try:
                source_results = search_source(source, artist, album, settings,
                                               limit=limit, deadline=deadline)
            except RuntimeError as e:
                errors.append(str(e))
                complete = False
                continue
            results.extend(source_results)
            if not interactive and any(r.get("score", 0) >= CONFIDENT_MATCH_SCORE
                                       for r in source_results):
                break

    results = _sort_results(results)
    if not results and errors:
        raise RuntimeError("; ".join(errors))
    # Cache only answers that weren't cut short by a failing / slow source.
    if complete:
        with _SEARCH_CACHE_LOCK:
            if len(_SEARCH_CACHE) >= _SEARCH_CACHE_MAX:
                _SEARCH_CACHE.pop(next(iter(_SEARCH_CACHE)))
            _SEARCH_CACHE[key] = (time.monotonic(), [dict(r) for r in results])
    return results


def fetch_artwork(url: str, timeout: float = FETCH_TIMEOUT) -> tuple[bytes, str]:
    """Download image from *url* within *timeout* seconds total (not per socket
    read). Returns (bytes, mime). Raises RuntimeError on failure."""
    try:
        data, mime = _http_get(url, timeout)
    except Exception as e:
        raise RuntimeError(f"Fetch failed: {e}") from e
    if mime == "application/octet-stream":
        mime = "image/jpeg"
    return data, mime


DEFAULT_JPEG_QUALITY = 92


def normalize_cover_art(data: bytes, mime: str, max_size: int,
                        quality: int = DEFAULT_JPEG_QUALITY) -> tuple[bytes, str]:
    """Normalize cover art to a universally-compatible **baseline JPEG**.

    Always re-encodes (never passes the source bytes through) so progressive JPEGs and
    PNGs — which Rockbox's embedded-art loader refuses to display — become baseline JPEG
    with 4:2:0 chroma subsampling and optimized Huffman tables. Downscales to at most
    ``max_size`` x ``max_size`` first (0 = no resize). Returns ``(bytes, "image/jpeg")``.

    Falls back to the original bytes/mime only if Pillow is unavailable — in that case
    Rockbox-safe output cannot be guaranteed.
    """
    try:
        from io import BytesIO
        from PIL import Image
        img = Image.open(BytesIO(data))
        if max_size > 0 and max(img.width, img.height) > max_size:
            img.thumbnail((max_size, max_size), Image.LANCZOS)
        img = img.convert("RGB")
        buf = BytesIO()
        img.save(buf, "JPEG", quality=quality, progressive=False,
                 subsampling="4:2:0", optimize=True)
        return buf.getvalue(), "image/jpeg"
    except ImportError:
        pass
    return data, mime


# Back-compat alias: the historical name, now baseline-normalizing.
resize_artwork = normalize_cover_art
