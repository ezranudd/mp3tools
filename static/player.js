// Persistent gapless player. Lives in #player (sibling of #view) so it survives
// navigation.
//
// Two playback backends, chosen once at init:
//   • Desktop — the Web Audio API. Each track is decoded to an AudioBuffer and the
//     next is scheduled to start at the exact sample the current ends (using the
//     AudioContext clock), so albums play with no gap. MP3 encoder delay/padding is
//     parsed from the Xing/Info+LAME header and trimmed, since decodeAudioData keeps
//     that baked-in silence.
//   • Mobile (IS_MOBILE) — a plain <audio> element. Web Audio on iOS is muted by the
//     hardware silent switch and has no lock-screen controls; an <audio> element
//     plays through the media channel, supports MediaSession, and streams via Range
//     (no full in-memory decode). Per-track mode reloads .src each track, so there
//     is a small boundary gap. Stream mode (opt-in, mStreamOn) instead points the
//     element at /api/album_stream — the whole album as one gapless stream: WAV,
//     or (quality pref) a server-cached transcode (Opus/AAC/CAF/MP3), playing WAV
//     until that cache is ready — and fakes per-track seek/next/prev/metadata over
//     it via the manifest offsets, so there is no gap at all. Only bounded
//     Range-seekable resources are ever played (iOS mishandles unbounded ones).
//     The queue/transport/UI below is shared; only the sound backend differs,
//     branched at startPlayback/toggle/seek/elapsed.
import { toast, clientId, jget, getPref } from "./util.js";

// Stream URL for a track, carrying our stable client id so the server's Devices
// view can attribute "now playing" to this specific browser.
function trackUrl(path) {
  return "/api/track?path=" + encodeURIComponent(path) + "&cid=" + encodeURIComponent(clientId());
}
// Whole-album gapless stream for stream mode: one continuous WAV, or (stream-
// quality pref) the same gapless audio as a server-cached bounded transcode.
// The client only ever plays bounded Range-seekable resources — iOS handles
// unbounded streams badly (restarts instead of resuming when the locked
// connection drops, no duration) — so until the transcode cache is ready the
// stream plays as WAV and swaps over once the manifest reports stream_ready.
function streamUrl(albumPath, opts = {}) {
  let u = "/api/album_stream?path=" + encodeURIComponent(albumPath) + "&cid=" + encodeURIComponent(clientId());
  if (opts.codec && opts.codec !== "wav") u += "&codec=" + opts.codec + "&br=" + opts.br;
  return u;
}

// Phones/tablets: touch, no hover. These get the <audio> backend.
const IS_MOBILE = window.matchMedia("(hover: none) and (pointer: coarse)").matches;
// Per-device opt-in (Settings → Playback): on mobile, play whole albums as one
// gapless stream instead of reloading per track. Read fresh at each playAlbum.
const GAPLESS_PREF = "gapless_stream";
// Stream-quality companion pref: "wav" (default, lossless PCM), "opus_high"
// (160k), "opus_low" (96k), or "mp3" (256k, the most-compatible transcode).
// The Opus tiers resolve per platform: Apple devices get AAC in MP4 (Safari's
// Ogg demuxer seeks/durations unreliably; MP4 has a real sample table) — or,
// with the experimental CAF pref, the same Opus packets in Apple's CAF
// container. Everything else gets true Opus in Ogg, with the tier's MP3
// bitrate as the no-Opus fallback.
const QUALITY_PREF = "stream_quality";
// ReplayGain pref (Settings → Playback): "album" (default) | "track" | "off".
// Read at playAlbum time, like the stream prefs. Album mode keeps one constant
// gain for the whole album, so gapless transitions and the album's dynamics are
// untouched; track mode levels every track on its own.
const RG_PREF = "replaygain";
let rgMode = "album";
const CAF_PREF = "stream_caf";           // experimental: Opus-in-CAF on Apple
const QUALITY_TIERS = {
  opus_high: { opus: 160, aac: 192, mp3: 256 },
  opus_low:  { opus: 96,  aac: 128, mp3: 160 },
  mp3:       { mp3: 256 },
};
// Apple's media stack (all iOS browsers + Safari on Mac share it).
const IS_APPLE = /iP(hone|ad|od)/.test(navigator.userAgent)
  || (navigator.vendor || "").indexOf("Apple") === 0;
let mAudio = null;             // HTMLAudioElement (mobile backend only)
let mWantPos = 0;              // position (s) to restore to after a reload
let mRetries = 0;              // reloads attempted for the current track
let mWatchdog = 0;             // setInterval id watching for a stalled stream
let mLastTime = 0;             // last observed currentTime, for stall detection
const M_MAX_RETRIES = 3;
// ── Stream-mode state (mobile, gapless single-stream) ──
let mStreamOn = false;         // this queue is playing as one gapless album stream
let mManifest = [];            // [{ start_sec, dur_sec, title, artist, ... }] per track
let mStreamAlbum = null;       // album path the loaded stream/manifest is for
let mStreamCodec = "wav";      // desired codec ("wav" | "opus" | "aac" | "caf" | "mp3")
let mStreamBr = 0;             // desired transcode bitrate (kbps); 0 for wav
let mStreamWant = "wav@0";     // desired codec@br the loaded stream was chosen for
let mStreamSrcCodec = "wav";   // codec actually loaded (wav until the cache is ready)
let mStreamReady = false;      // manifest said the cached bounded transcode exists
let mStreamPoll = 0;           // timer polling the manifest until stream_ready
let serverOpus = false;        // whoami capability: server ffmpeg has libopus

// Album position (s). Every stream we play is bounded, so element time is it.
function mPos() { return mAudio && mAudio.currentTime || 0; }

// Resolve the stream-quality pref to a concrete {codec, br} for this device +
// server. Apple: AAC (or Opus-in-CAF when the experimental pref is on and the
// server can encode Opus); elsewhere: Opus in Ogg when both ends support it;
// the tier's MP3 bitrate as the universal fallback.
function resolveStreamQuality() {
  const tier = QUALITY_TIERS[getPref(QUALITY_PREF)];
  if (!tier) return { codec: "wav", br: 0 };
  if (tier.opus && IS_APPLE) {
    if (serverOpus && getPref(CAF_PREF) === "1") return { codec: "caf", br: tier.opus };
    return { codec: "aac", br: tier.aac };
  }
  const canOpus = tier.opus && serverOpus && mAudio
    && !!mAudio.canPlayType('audio/ogg; codecs="opus"');
  return canOpus ? { codec: "opus", br: tier.opus }
                 : { codec: "mp3", br: tier.mp3 };
}

// Pre-warm the transcode cache for an album the user is looking at, so that
// pressing play starts directly on the cached bounded stream instead of the
// WAV interim. Fire-and-forget: the manifest endpoint kicks the server-side
// encode; errors don't matter (playback falls back to the interim as usual).
export function prewarmStream(albumPath) {
  if (!IS_MOBILE || !albumPath || getPref(GAPLESS_PREF) !== "1") return;
  const q = resolveStreamQuality();
  if (q.codec === "wav") return;
  jget("/api/album_manifest?path=" + encodeURIComponent(albumPath)
       + "&codec=" + q.codec + "&br=" + q.br).catch(() => {});
}

// Linear gain for a queue entry under `mode`: the preferred scope's gain (the
// other scope as fallback), capped by its peak so it can never clip. Files with
// no ReplayGain tags play untouched.
function rgLinear(t, mode = rgMode) {
  const rg = t && t.rg;
  if (mode === "off" || !rg) return 1;
  for (const scope of mode === "track" ? ["track", "album"] : ["album", "track"]) {
    const g = rg[scope + "_gain"];
    if (typeof g !== "number") continue;
    let lin = Math.pow(10, g / 20);
    const pk = rg[scope + "_peak"];
    if (typeof pk === "number" && pk > 0) lin = Math.min(lin, 1 / pk);
    return lin;
  }
  return 1;
}

// <audio> backend: element volume can only attenuate (max 1), and iOS ignores
// it entirely (volume is hardware-only there). Stream mode is one continuous
// album resource, so it always uses album gain — a per-track volume change
// would land late, on the next timeupdate after each boundary.
function mApplyGain() {
  if (!mAudio) return;
  const mode = rgMode === "off" ? "off" : (mStreamOn ? "album" : rgMode);
  try { mAudio.volume = Math.min(1, rgLinear(queue[index], mode)); } catch { /* read-only */ }
}

let bar = null;
let queue = [];          // [{ path, title, artist, track, bitrate, rg }]
let index = -1;
let currentAlbumPath = null;   // album dir of the playing queue, for "jump to album"
let reveal = null;             // callback to show the playing album in Browse
const els = {};
const subs = new Set();

// ── Web Audio engine state ──────────────────────────────────────────────────
let ctx = null;
let gain = null;
const cache = new Map();   // path → { buffer, delaySec, durationSec }
let gen = 0;               // bumped on any user action to invalidate stale async work
let curSource = null;
let nextSource = null;
let nextStart = 0;         // ctx time the scheduled next track begins
let nextMeta = null;
let startCtxTime = 0;      // ctx time at which the current track's offset 0 plays
let startOffset = 0;       // track position (s) at startCtxTime
let duration = 0;          // trimmed duration (s) of the current track
let playing = false;
let rafId = 0;

// Transport icons as inline SVG (24×24, fill:currentColor) — uniform size/baseline
// across play/pause/skip, unlike the Unicode media glyphs.
const SVG = (body) => `<svg viewBox="0 0 24 24" aria-hidden="true">${body}</svg>`;
const ICON = {
  prev: SVG(`<path d="M6 6h2v12H6z M20 6v12l-10.5-6z"/>`),
  next: SVG(`<path d="M16 6h2v12h-2z M4 6l10.5 6L4 18z"/>`),
  play: SVG(`<path d="M8 5v14l11-7z"/>`),
  pause: SVG(`<path d="M7 5h3.5v14H7z M13.5 5H17v14h-3.5z"/>`),
};

export function getCurrentPath() {
  return index >= 0 && queue[index] ? queue[index].path : null;
}
export function getCurrentAlbumPath() {
  return index >= 0 ? currentAlbumPath : null;
}
export function subscribe(fn) { subs.add(fn); fn(getCurrentPath()); return () => subs.delete(fn); }
function notify() { const p = getCurrentPath(); for (const fn of subs) fn(p); }

export function initPlayer(revealFn = null, caps = {}) {
  reveal = revealFn;
  serverOpus = !!caps.streamOpus;
  bar = document.getElementById("player");

  bar.innerHTML = `
    <button class="pbtn" data-prev title="Previous">${ICON.prev}</button>
    <button class="pbtn play" data-play title="Play/Pause">${ICON.play}</button>
    <button class="pbtn" data-next title="Next">${ICON.next}</button>
    <img class="palbum noart" data-album alt="" title="Show in library"
         onerror="this.classList.add('noart')">
    <div class="pmeta">
      <span class="ptitle" data-title></span>
      <span class="partist" data-artist></span>
    </div>
    <span class="pbitrate" data-bitrate></span>
    <div class="pseekrow">
      <span class="ptime" data-cur>0:00</span>
      <input type="range" class="pseek" data-seek min="0" max="1000" value="0">
      <span class="ptime" data-dur>0:00</span>
    </div>`;

  els.play = bar.querySelector("[data-play]");
  els.album = bar.querySelector("[data-album]");
  els.title = bar.querySelector("[data-title]");
  els.artist = bar.querySelector("[data-artist]");
  els.cur = bar.querySelector("[data-cur]");
  els.dur = bar.querySelector("[data-dur]");
  els.bitrate = bar.querySelector("[data-bitrate]");
  els.seek = bar.querySelector("[data-seek]");

  bar.querySelector("[data-prev]").onclick = prev;
  bar.querySelector("[data-next]").onclick = next;
  // Title/artist are plain text; the album art is the "jump to album" affordance.
  els.album.onclick = jumpToAlbum;
  els.play.onclick = toggle;

  els.seek.oninput = () => { if (curDuration()) seek(els.seek.value / 1000); };

  // Re-measure the marquee when the viewport changes (notably iOS orientation
  // change, which fires "resize"): the scroll distance depends on the bar width, so
  // a stale --mq-shift from the previous orientation scrolls the wrong amount.
  if (IS_MOBILE) {
    let mqTimer = 0;
    window.addEventListener("resize", () => {
      clearTimeout(mqTimer);
      mqTimer = setTimeout(() => { applyMarquee(els.title); applyMarquee(els.artist); }, 150);
    });
  }

  if (IS_MOBILE) initElementBackend();
}

// ── Mobile <audio> backend ────────────────────────────────────────────────────

function initElementBackend() {
  mAudio = new Audio();
  mAudio.preload = "auto";
  mAudio.setAttribute("playsinline", "");
  mAudio.style.display = "none";
  bar.appendChild(mAudio);
  mAudio.onended = () => {
    stopWatchdog();
    // Stream mode: the element only ends at the end of the WHOLE album.
    if (mStreamOn) {
      playing = false; els.play.innerHTML = ICON.play; stopRaf(); updateMediaState();
      return;
    }
    if (index < queue.length - 1) startPlayback(index + 1, 0);
    else { playing = false; els.play.innerHTML = ICON.play; stopRaf(); updateMediaState(); }
  };
  // A dropped connection (backgrounded PWA, slept radio) surfaces here or as a
  // silent stall. Reload the source on a fresh connection rather than giving up;
  // only surface an error once the retry budget is spent.
  mAudio.onerror = () => mRecover();
  mAudio.addEventListener("playing", () => { mLastTime = mAudio.currentTime; });
  mAudio.addEventListener("timeupdate", () => {
    mLastTime = mAudio.currentTime;
    if (mStreamOn) mStreamSync();
  });

  applyMediaHandlers();
}

// Register ONLY play/pause/prev/next — and NOTHING seek-related (no seekto,
// seekbackward, seekforward, or setPositionState). On iOS/WebKit any seek/position
// signal makes the lock screen prefer the ±10s skip UI over previous/next TRACK
// buttons. Re-asserted on every track (updateMediaSession) in case iOS drops the
// handlers when the media item changes. Wrap: unsupported actions throw.
function applyMediaHandlers() {
  if (!("mediaSession" in navigator)) return;
  const ms = navigator.mediaSession;
  const setH = (action, handler) => { try { ms.setActionHandler(action, handler); } catch { /* unsupported */ } };
  setH("play", () => { if (!playing) toggle(); });
  setH("pause", () => { if (playing) toggle(); });
  setH("previoustrack", prev);
  setH("nexttrack", next);
}

// Play queue[i] from `offset` seconds through the <audio> element.
function mStart(i, offset) {
  index = i;
  playing = true;
  mWantPos = offset || 0;
  mRetries = 0;
  bar.classList.add("show");
  mApplyGain();
  mLoadSrc(offset || 0);
  reflectTrack();
  els.play.innerHTML = ICON.pause;
  startRaf();
  startWatchdog();
}

// (Re)point the <audio> element at the current track and start it at `offset`.
// `bust` adds a cache-busting query so iOS opens a NEW connection on a retry
// instead of reusing the dead socket that just failed.
function mLoadSrc(offset, bust = 0) {
  let src = trackUrl(queue[index].path);
  if (bust) src += "&_r=" + bust;
  mAudio.src = src;
  mLastTime = 0;
  if (offset) {
    mAudio.addEventListener("loadedmetadata",
      () => { try { mAudio.currentTime = offset; } catch { /* ignore */ } }, { once: true });
  }
  const p = mAudio.play();
  if (p) p.catch(err => {
    // Autoplay rejections (user-gesture) are surfaced; transient load failures
    // are handled by the error/watchdog recovery path.
    if (err && err.name !== "AbortError") toast("Playback failed: " + (err.message || err), true);
  });
}

// Reload the current track on a fresh connection after a drop/stall.
function mRecover() {
  if (!playing) return;                 // user paused/stopped — nothing to recover
  if (mRetries >= M_MAX_RETRIES) {
    stopWatchdog();
    toast("Could not play this track", true);
    return;
  }
  mRetries += 1;
  // Stream mode: reopen the album stream on a fresh connection and Range-seek
  // back to where we were (every stream we play is bounded). mSetStreamSrc
  // also silently upgrades WAV → transcode if the cache finished meanwhile.
  if (mStreamOn) {
    const pos = mPos() || 0;
    mSetStreamSrc(mRetries);
    mStreamSeekTo(pos);
    mAudio.play().catch(() => {});
    return;
  }
  mWantPos = mAudio.currentTime || mWantPos;
  mLoadSrc(mWantPos, mRetries);
}

// Watch for a silent stall: if we should be playing but currentTime hasn't moved
// for ~10s, the stream is wedged — recover it.
function startWatchdog() {
  stopWatchdog();
  let stuckSince = 0;
  mWatchdog = setInterval(() => {
    if (!playing || !mAudio) return;
    if (mAudio.currentTime > mLastTime + 0.01 || mAudio.paused) { stuckSince = 0; return; }
    if (!stuckSince) { stuckSince = Date.now(); return; }
    if (Date.now() - stuckSince >= 10000) { stuckSince = 0; mRecover(); }
  }, 2000);
}

function stopWatchdog() {
  if (mWatchdog) { clearInterval(mWatchdog); mWatchdog = 0; }
}

function mToggle() {
  if (index < 0) return;
  if (playing) {
    mAudio.pause();
    playing = false;
    els.play.innerHTML = ICON.play;
    stopRaf();
  } else if (mAudio.ended || !mAudio.src) {
    // End → restart: the whole album in stream mode, else the current track.
    startPlayback(mStreamOn && mAudio.ended ? 0 : index, 0);
  } else {
    mAudio.play().catch(() => {});
    playing = true;
    els.play.innerHTML = ICON.pause;
    startRaf();
  }
  updateMediaState();
}

// Mirror the current track to the OS (lock screen / Control Center).
function updateMediaSession() {
  if (!("mediaSession" in navigator)) return;
  const t = queue[index];
  if (!t) return;
  const artwork = currentAlbumPath
    ? [{ src: "/api/cover?path=" + encodeURIComponent(currentAlbumPath),
         sizes: "500x500", type: "image/jpeg" }]
    : [];
  try {
    navigator.mediaSession.metadata = new MediaMetadata({
      title: t.title || "", artist: t.artist || "", album: "", artwork });
  } catch { /* MediaMetadata unsupported */ }
  // Deliberately NO setPositionState — a seekable position hint makes iOS show the
  // ±10s skip controls instead of next/prev track. Re-assert the track handlers in
  // case iOS cleared them when the media item changed.
  applyMediaHandlers();
  updateMediaState();
}

function updateMediaState() {
  if ("mediaSession" in navigator) {
    navigator.mediaSession.playbackState = playing ? "playing" : "paused";
  }
}

// ── Stream mode (mobile): one gapless album stream + per-track shim ────────────

// Play the album as a single continuous stream, starting at track `i` + `offset`.
// The .src/.play() happen synchronously so iOS treats this as the user gesture;
// the manifest fetch + seek to track `i` follow asynchronously (a brief play of
// track 0 first when i > 0, which is fine — usually i is 0).
function mStreamStart(i, offset) {
  index = i;
  playing = true;
  bar.classList.add("show");
  mApplyGain();
  els.play.innerHTML = ICON.pause;
  mRetries = 0;
  const want = mStreamCodec + "@" + mStreamBr;
  if (mStreamAlbum !== currentAlbumPath || mStreamWant !== want) {
    mManifest = [];
    mStreamReady = false;
    mStreamAlbum = currentAlbumPath;
    mStreamWant = want;
    // Readiness is unknown on a fresh album, so mSetStreamSrc starts on WAV
    // (bounded, reliable); the manifest below swaps to the transcode if the
    // cache already exists, else the poll swaps once it does.
    mSetStreamSrc();
  }
  reflectTrack();
  const p = mAudio.play();
  if (p) p.catch(err => {
    if (err && err.name !== "AbortError") toast("Playback failed: " + (err.message || err), true);
  });
  startRaf();
  startWatchdog();
  ensureManifest().then(() => {
    if (!mStreamOn) return;
    const t = mManifest[i];
    const target = t ? t.start_sec + (offset || 0) : 0;
    if (mStreamReady && mStreamSrcCodec !== mStreamCodec) {
      mSwapToTranscode(Math.max(target, mPos()));
    } else if (t && (target > 0.05 || mPos() > 0.5)) {
      mStreamSeekTo(target);      // skip the no-op seek on a fresh top-of-album play
    }
    if (mStreamCodec !== "wav" && mStreamSrcCodec !== mStreamCodec) mStartStreamPoll();
    reflectTrack();
  });
}

async function ensureManifest() {
  if (mManifest.length && mStreamAlbum === currentAlbumPath) return;
  try {
    const m = await jget(mManifestUrl());
    mManifest = m.tracks || [];
    mStreamReady = !!m.stream_ready;
    mStreamAlbum = currentAlbumPath;
  } catch { mManifest = []; }
}

function mManifestUrl() {
  let u = "/api/album_manifest?path=" + encodeURIComponent(currentAlbumPath);
  if (mStreamCodec !== "wav") u += "&codec=" + mStreamCodec + "&br=" + mStreamBr;
  return u;
}

// Point the element at the best bounded stream currently available: the cached
// transcode when the server has it, else WAV. Never the live encoder stream —
// iOS restarts unbounded resources from byte 0 when a locked connection drops.
function mSetStreamSrc(bust = 0) {
  const useTc = mStreamCodec !== "wav" && mStreamReady;
  mStreamSrcCodec = useTc ? mStreamCodec : "wav";
  let src = useTc ? streamUrl(currentAlbumPath, { codec: mStreamCodec, br: mStreamBr })
                  : streamUrl(currentAlbumPath);
  if (bust) src += "&_r=" + bust;
  mAudio.src = src;
}

// Swap the element from the interim WAV onto the cached bounded transcode at
// absolute second `pos` (a one-time, sub-second reload early in the album).
function mSwapToTranscode(pos) {
  stopStreamPoll();
  mSetStreamSrc();
  mStreamSeekTo(pos);
  if (playing) mAudio.play().catch(() => {});
  reflectTrack();                 // encoding indicator: WAV → transcode
}

// While playing the interim WAV, poll the manifest until the transcode cache
// is ready, then swap. Polling also re-kicks the server-side encode if it
// died. Deferred while the screen is locked/hidden — .play() can be rejected
// there, and the WAV stream is already reliable; the swap happens on return.
function mStartStreamPoll() {
  stopStreamPoll();
  let tries = 0;
  mStreamPoll = setInterval(() => {
    if (!mStreamOn || mStreamSrcCodec === mStreamCodec || ++tries > 80) {
      stopStreamPoll();
      return;
    }
    if (document.hidden) return;
    jget(mManifestUrl()).then(m => {
      if (m.stream_ready && mStreamOn && mStreamSrcCodec !== mStreamCodec) {
        mStreamReady = true;
        mSwapToTranscode(mPos());
      }
    }).catch(() => { /* keep polling */ });
  }, 5000);
}

function stopStreamPoll() {
  if (mStreamPoll) { clearInterval(mStreamPoll); mStreamPoll = 0; }
}

// Seek the single stream to an absolute second offset via currentTime (every
// stream we serve is Range-seekable), waiting for metadata if the element
// hasn't loaded enough to accept a currentTime yet.
function mStreamSeekTo(sec) {
  if (mAudio.readyState >= 1) { try { mAudio.currentTime = sec; } catch { /* ignore */ } }
  else mAudio.addEventListener("loadedmetadata",
    () => { try { mAudio.currentTime = sec; } catch { /* ignore */ } }, { once: true });
}

// Keep `index` in sync with the playhead as it crosses track boundaries (covers
// both natural progression and seeks). Fired from the element's timeupdate.
function mStreamSync() {
  if (!mStreamOn || index < 0 || !mManifest.length) return;
  const t = mPos();
  let i = index;
  while (i + 1 < mManifest.length && t >= mManifest[i + 1].start_sec) i++;
  while (i > 0 && t < mManifest[i].start_sec) i--;
  if (i !== index) { index = i; reflectTrack(); }
}

// Stream-mode transport (operate on offsets within the single stream).
function mStreamNext() {
  if (index < mManifest.length - 1) {
    index += 1;
    mStreamSeekTo(mManifest[index].start_sec);
    reflectTrack();
  }
}
function mStreamPrev() {
  if (elapsed() > 3 || index <= 0) { seek(0); return; }
  index -= 1;
  mStreamSeekTo(mManifest[index].start_sec);
  reflectTrack();
}

function ensureCtx() {
  if (ctx) return ctx;
  try {
    ctx = new (window.AudioContext || window.webkitAudioContext)();
    gain = ctx.createGain();
    gain.connect(ctx.destination);
  } catch { ctx = null; }
  return ctx;
}

export function playAlbum(tracks, startIndex = 0, albumPath = null) {
  queue = (tracks || []).map(t => ({
    path: t.path,
    title: t.title || t.label || t.path,
    artist: t.artist || "",
    track: (t.track || "").split("/")[0],
    bitrate: t.bitrate || "",
    rg: t.rg || null,
  }));
  currentAlbumPath = albumPath;
  rgMode = getPref(RG_PREF, "album");
  if (!IS_MOBILE && !ensureCtx()) return;
  // Stream mode needs a real album dir (the stream is per-album); fall back to the
  // per-track backend for loose/search playback or when the pref is off.
  mStreamOn = IS_MOBILE && !!albumPath && getPref(GAPLESS_PREF) === "1";
  const q = mStreamOn ? resolveStreamQuality() : { codec: "wav", br: 0 };
  mStreamCodec = q.codec;
  mStreamBr = q.br;
  startPlayback(startIndex, 0);
}

// Jump to the playing album in Browse (wired via initPlayer's reveal callback).
function jumpToAlbum() {
  if (!currentAlbumPath || !reveal) return;
  reveal({ album_path: currentAlbumPath, track_path: getCurrentPath() });
}

// ── Decode + gapless metadata ────────────────────────────────────────────────

async function load(path) {
  const hit = cache.get(path);
  if (hit) return hit;
  const resp = await fetch(trackUrl(path));
  const raw = await resp.arrayBuffer();
  // Parse BEFORE decodeAudioData — it detaches the ArrayBuffer.
  const g = parseGapless(new Uint8Array(raw));
  const buffer = await ctx.decodeAudioData(raw);
  const delaySec = g.sampleRate ? g.delaySamples / g.sampleRate : 0;
  const padSec = g.sampleRate ? g.paddingSamples / g.sampleRate : 0;
  const durationSec = Math.max(0.01, buffer.duration - delaySec - padSec);
  const meta = { buffer, delaySec, durationSec };
  cache.set(path, meta);
  return meta;
}

function evictBuffers() {
  const keep = new Set([queue[index - 1], queue[index], queue[index + 1]]
    .filter(Boolean).map(t => t.path));
  for (const k of [...cache.keys()]) if (!keep.has(k)) cache.delete(k);
}

const _MPEG_RATES = {
  // [version bits][sample-rate bits] — version: 3=MPEG1, 2=MPEG2, 0=MPEG2.5
  3: [44100, 48000, 32000],
  2: [22050, 24000, 16000],
  0: [11025, 12000, 8000],
};

// Best-effort Xing/Info + LAME gapless reader. Returns {delaySamples,
// paddingSamples, sampleRate}; zeros (no trim) on anything unexpected.
function parseGapless(b) {
  const none = { delaySamples: 0, paddingSamples: 0, sampleRate: 0 };
  try {
    let o = 0;
    if (b[0] === 0x49 && b[1] === 0x44 && b[2] === 0x33) {   // "ID3" v2
      const size = (b[6] << 21) | (b[7] << 14) | (b[8] << 7) | b[9];   // syncsafe
      o = 10 + size;
    }
    if (b[o] !== 0xff || (b[o + 1] & 0xe0) !== 0xe0) return none;      // frame sync
    const verBits = (b[o + 1] >> 3) & 0x03;     // 3=MPEG1, 2=MPEG2, 0=MPEG2.5
    const chanBits = (b[o + 3] >> 6) & 0x03;    // 3=mono
    const rateBits = (b[o + 2] >> 2) & 0x03;
    const rates = _MPEG_RATES[verBits];
    if (!rates || rateBits === 3) return none;
    const sampleRate = rates[rateBits];

    // Xing/Info tag sits after the side-info block, whose size depends on
    // MPEG version and channel mode.
    const mono = chanBits === 3;
    const sideInfo = verBits === 3 ? (mono ? 17 : 32) : (mono ? 9 : 17);
    const p = o + 4 + sideInfo;
    const tag = String.fromCharCode(b[p], b[p + 1], b[p + 2], b[p + 3]);
    if (tag !== "Xing" && tag !== "Info") return none;

    // Skip the Xing header's variable-length fields to reach the LAME tag, whose
    // 3 gapless bytes (12-bit delay + 12-bit padding) sit at LAME offset 21.
    const flags = (b[p + 4] << 24) | (b[p + 5] << 16) | (b[p + 6] << 8) | b[p + 7];
    let lame = p + 8;
    if (flags & 1) lame += 4;     // frame count
    if (flags & 2) lame += 4;     // byte count
    if (flags & 4) lame += 100;   // TOC
    if (flags & 8) lame += 4;     // quality
    const g = lame + 21;
    const delaySamples = (b[g] << 4) | (b[g + 1] >> 4);
    const paddingSamples = ((b[g + 1] & 0x0f) << 8) | b[g + 2];
    // Decoder priming adds 528+1 samples beyond the stored encoder delay.
    return { delaySamples: delaySamples + 529, paddingSamples: Math.max(0, paddingSamples - 529), sampleRate };
  } catch {
    return none;
  }
}

// ── Scheduling ───────────────────────────────────────────────────────────────

function makeSource(buffer, token) {
  const src = ctx.createBufferSource();
  src.buffer = buffer;
  // Per-source ReplayGain node, so a gain change lands on the exact sample the
  // next track starts (track mode) with no ramp or timer involved.
  const rg = ctx.createGain();
  rg.gain.value = rgLinear(queue[token]);
  src.connect(rg);
  rg.connect(gain);
  src._rg = rg;
  src._gen = gen;
  src._token = token;
  src._natural = true;
  src.onended = onSourceEnded;
  return src;
}

function stopSource(src) {
  if (!src) return;
  try { src._natural = false; src.stop(); } catch { /* not started */ }
  try { src.disconnect(); } catch { /* ignore */ }
  try { if (src._rg) src._rg.disconnect(); } catch { /* ignore */ }
}

function clearNext() {
  if (nextSource) { stopSource(nextSource); nextSource = null; nextMeta = null; }
}

// Start the current track at musical `offset`, beginning at ctx time `when`.
function scheduleCurrent(meta, offset, when) {
  curSource = makeSource(meta.buffer, index);
  duration = meta.durationSec;
  startCtxTime = when;
  startOffset = offset;
  const endIn = duration - offset;
  curSource.start(when, meta.delaySec + offset);
  curSource.stop(when + endIn);          // trim end padding
}

// Pre-schedule the next track to begin exactly when the current ends.
function scheduleNext() {
  clearNext();
  const nextTrack = queue[index + 1];
  if (!nextTrack) return;
  const myGen = gen;
  const endCtxTime = startCtxTime + (duration - startOffset);
  load(nextTrack.path).then(meta => {
    if (gen !== myGen) return;   // a newer action superseded this
    // Scheduling while the context is suspended (paused) is fine: the node fires
    // when the clock resumes, at the same absolute ctx time.
    nextSource = makeSource(meta.buffer, index + 1);
    nextMeta = meta;
    nextStart = endCtxTime;
    nextSource.start(endCtxTime, meta.delaySec);
  }).catch(() => {});
}

function onSourceEnded(e) {
  const src = e.target;
  if (!src._natural || src !== curSource) return;   // manual stop or stale node
  if (nextSource && queue[index + 1]) {
    // Gapless handoff: the next node is already playing.
    index += 1;
    curSource = nextSource;
    const meta = nextMeta;
    nextSource = null; nextMeta = null;
    startCtxTime = nextStart;
    startOffset = 0;
    duration = meta.durationSec;
    curSource.stop(startCtxTime + duration);   // trim its end padding
    reflectTrack();
    evictBuffers();
    scheduleNext();
  } else {
    curSource = null;          // end of album — allow play to restart this track
    playing = false;
    els.play.innerHTML = ICON.play;
    stopRaf();
  }
}

async function startPlayback(i, offset) {
  if (i < 0 || i >= queue.length) return;
  if (IS_MOBILE) { mStreamOn ? mStreamStart(i, offset) : mStart(i, offset); return; }
  if (!ensureCtx()) return;
  gen += 1;
  const myGen = gen;
  stopSource(curSource); curSource = null;
  clearNext();
  if (ctx.state === "suspended") ctx.resume();
  index = i;
  let meta;
  try { meta = await load(queue[i].path); } catch { return; }
  if (gen !== myGen) return;            // a newer action superseded this load
  playing = true;
  scheduleCurrent(meta, offset, ctx.currentTime + 0.05);
  bar.classList.add("show");
  reflectTrack();
  els.play.innerHTML = ICON.pause;
  evictBuffers();
  scheduleNext();
  startRaf();
}

// ── Transport ────────────────────────────────────────────────────────────────

export function toggle() {
  if (IS_MOBILE) { mToggle(); return; }
  if (index < 0 || !ctx) return;
  if (playing) {
    ctx.suspend();
    playing = false;
    els.play.innerHTML = ICON.play;
    stopRaf();
  } else if (!curSource) {
    startPlayback(index, startOffset || 0);   // ended/seeked-empty → (re)start
  } else {
    ctx.resume();
    playing = true;
    els.play.innerHTML = ICON.pause;
    startRaf();
  }
}

export function next() {
  if (IS_MOBILE && mStreamOn) { mStreamNext(); return; }
  if (index < queue.length - 1) startPlayback(index + 1, 0);
}

export function prev() {
  if (IS_MOBILE && mStreamOn) { mStreamPrev(); return; }
  if (elapsed() > 3 || index <= 0) seek(0);
  else startPlayback(index - 1, 0);
}

function seek(frac) {
  if (IS_MOBILE) {
    // Stream mode: seek within the CURRENT track's window of the single stream.
    if (mStreamOn) {
      const t = mManifest[index];
      if (t) {
        mStreamSeekTo(t.start_sec + Math.max(0, Math.min(1, frac)) * t.dur_sec);
        updateProgress();
      }
      return;
    }
    if (mAudio && mAudio.duration) {
      mAudio.currentTime = Math.max(0, Math.min(1, frac)) * mAudio.duration;
      updateProgress();
    }
    return;
  }
  if (index < 0 || duration <= 0) return;
  const meta = cache.get(queue[index].path);
  if (!meta) return;
  gen += 1;
  const offset = Math.max(0, Math.min(1, frac)) * duration;
  stopSource(curSource); curSource = null;
  clearNext();
  // Reschedule from the new offset. When paused the context stays suspended, so
  // the (re)scheduled nodes simply wait until toggle() resumes the clock.
  scheduleCurrent(meta, offset, ctx.currentTime + 0.02);
  scheduleNext();
  updateProgress();
}

// ── Progress UI ────────────────────────────────────────────────────────────

// Trimmed duration (s) of the current track, from whichever backend is active.
function curDuration() {
  if (!IS_MOBILE) return duration;
  if (mStreamOn) return mManifest[index] ? mManifest[index].dur_sec : 0;
  return mAudio && mAudio.duration ? mAudio.duration : 0;
}

function elapsed() {
  if (index < 0) return 0;
  if (IS_MOBILE) {
    if (!mAudio) return 0;
    // Stream mode: position WITHIN the current track (playhead − track start).
    if (mStreamOn) {
      const t = mManifest[index];
      return t ? Math.max(0, Math.min(t.dur_sec, mPos() - t.start_sec)) : 0;
    }
    return mAudio.currentTime || 0;
  }
  const e = playing ? startOffset + (ctx.currentTime - startCtxTime) : startOffset;
  return Math.max(0, Math.min(duration, e));
}

function updateProgress() {
  const e = elapsed();
  const d = curDuration();
  els.seek.value = d ? String(Math.round((e / d) * 1000)) : "0";
  els.cur.textContent = fmt(e);
  els.dur.textContent = fmt(d);
}

function startRaf() {
  stopRaf();
  const tick = () => { updateProgress(); rafId = requestAnimationFrame(tick); };
  rafId = requestAnimationFrame(tick);
}
function stopRaf() { if (rafId) cancelAnimationFrame(rafId); rafId = 0; }

// Scroll an overflowing label back and forth (mobile player) so the full text is
// readable, instead of truncating. Falls back to the CSS ellipsis when it fits or
// when the user prefers reduced motion.
function applyMarquee(el) {
  el.classList.remove("marquee");
  el.style.removeProperty("--mq-shift");
  el.style.removeProperty("--mq-dur");
  if (matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  requestAnimationFrame(() => {
    const overflow = el.scrollWidth - el.clientWidth;
    if (overflow <= 4) return;
    el.style.setProperty("--mq-shift", `-${overflow}px`);
    el.style.setProperty("--mq-dur", `${Math.max(6, overflow / 30 + 3).toFixed(1)}s`);
    el.classList.add("marquee");
  });
}

function reflectTrack() {
  const t = queue[index];
  if (IS_MOBILE) {
    // Phone bar shows the song title over the artist (no track number); .partist
    // is hidden on desktop via CSS.
    els.title.textContent = t.title || "";
    els.artist.textContent = t.artist || "";
    applyMarquee(els.title);
    applyMarquee(els.artist);
  } else {
    const num = t.track ? t.track.padStart(2, "0") + ". " : "";
    els.title.textContent = num + t.title + (t.artist ? " — " + t.artist : "");
  }
  els.bitrate.textContent = encodingLabel(t);
  if (currentAlbumPath) {
    els.album.src = "/api/cover?path=" + encodeURIComponent(currentAlbumPath);
    els.album.classList.remove("noart");
  } else {
    els.album.classList.add("noart");
  }
  updateProgress();
  if (IS_MOBILE) updateMediaSession();
  notify();
}

function fmt(s) {
  s = Math.max(0, Math.floor(s || 0));
  const m = Math.floor(s / 60);
  return m + ":" + String(s % 60).padStart(2, "0");
}

// What's actually reaching this device, e.g. "320 kbps" (original file served
// untouched), "320 kbps MP3 → WAV (lossless)", "320 kbps MP3 → 160k Opus", or
// "320 kbps MP3 → 256k MP3" (Opus-unsupported fallback).
function encodingLabel(t) {
  const src = t.bitrate ? t.bitrate + " kbps" : "";
  if (!(IS_MOBILE && mStreamOn)) return src;      // original bytes, no re-encode
  const from = src ? src + " MP3 " : "MP3 ";
  const NAME = { opus: "Opus", caf: "Opus (CAF)", aac: "AAC", mp3: "MP3" };
  if (mStreamSrcCodec !== "wav") {
    return from + "→ " + mStreamBr + "k " + NAME[mStreamSrcCodec];
  }
  if (mStreamCodec !== "wav") {   // interim: WAV while the transcode caches
    return from + "→ WAV (" + mStreamBr + "k " + NAME[mStreamCodec] + " soon)";
  }
  return from + "→ WAV (lossless)";
}
