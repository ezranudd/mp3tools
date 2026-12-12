// Entry point: top nav + view router.
import { jget, jpost, toast, clientId, setAuthHandler, escapeAttr, openModal, getPref, setPref } from "./util.js";
import { getMode, setMode, onModeChange } from "./mode.js";
import { isDesktop, setDesktop, pickFolder, openLibrary, recentLibraries } from "./desktop.js";
import { getTheme, toggleTheme, initSystemTheme } from "./theme.js";
import { initBackground } from "./background.js";
import { subscribeJob, cancelJob, jobLabel, initJobs } from "./jobs.js";
import { initPlayer } from "./player.js";
import { initSearch } from "./search.js";
import * as accent from "./accent.js";
import { escapeHtml } from "./util.js";
import * as browse from "./tree.js";
import { goBack } from "./tree.js";
import * as audit from "./audit.js";
import * as standardize from "./standardize.js";
import * as importView from "./import.js";
import * as ripView from "./rip.js";
import * as syncView from "./sync.js";
import * as settings from "./settings.js";
import * as devices from "./devices.js";
import * as access from "./access.js";

// Nav icons: same 24×24 fill:currentColor style as the header/player SVGs.
const navIcon = (d) => `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="${d}"/></svg>`;
const ICONS = {
  browse: "M12 3v10.55c-.59-.34-1.27-.55-2-.55-2.21 0-4 1.79-4 4s1.79 4 4 4 4-1.79 4-4V7h4V3h-6z",
  artists: "M12 12c2.21 0 4-1.79 4-4s-1.79-4-4-4-4 1.79-4 4 1.79 4 4 4zm0 2c-2.67 0-8 1.34-8 4v2h16v-2c0-2.66-5.33-4-8-4z",
  genres: "M17.63 5.84C17.27 5.33 16.67 5 16 5L5 5.01C3.9 5.01 3 5.9 3 7v10c0 1.1.9 1.99 2 1.99L16 19c.67 0 1.27-.33 1.63-.84L22 12l-4.37-6.16zM17 15c-.55 0-1-.45-1-1s.45-1 1-1 1 .45 1 1-.45 1-1 1z",
  albums: "M12 4c-4.41 0-8 3.59-8 8s3.59 8 8 8 8-3.59 8-8-3.59-8-8-8zm0 11c-1.66 0-3-1.34-3-3s1.34-3 3-3 3 1.34 3 3-1.34 3-3 3z",
  collections: "M12 17.27 18.18 21l-1.64-7.03L22 9.24l-7.19-.62L12 2 9.19 8.62 2 9.24l5.46 4.73L5.82 21 12 17.27z",
  devices: "M4 6h18V4H4c-1.1 0-2 .9-2 2v11H0v3h14v-3H4V6zm19 2h-6c-.55 0-1 .45-1 1v10c0 .55.45 1 1 1h6c.55 0 1-.45 1-1V9c0-.55-.45-1-1-1zm-1 9h-4v-7h4v7z",
  access: "M18 8h-1V6c0-2.76-2.24-5-5-5S7 3.24 7 6v2H6c-1.1 0-2 .9-2 2v10c0 1.1.9 2 2 2h12c1.1 0 2-.9 2-2V10c0-1.1-.9-2-2-2zm-6 9c-1.1 0-2-.9-2-2s.9-2 2-2 2 .9 2 2-.9 2-2 2zm3.1-9H8.9V6c0-1.71 1.39-3.1 3.1-3.1 1.71 0 3.1 1.39 3.1 3.1v2z",
  audit: "M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm-2 15-5-5 1.41-1.41L10 14.17l7.59-7.59L19 8l-9 9z",
  standardize: "m19 9 1.25-2.75L23 5l-2.75-1.25L19 1l-1.25 2.75L15 5l2.75 1.25L19 9zm-7.5.5L9 4 6.5 9.5 1 12l5.5 2.5L9 20l2.5-5.5L17 12l-5.5-2.5zM19 15l-1.25 2.75L15 19l2.75 1.25L19 23l1.25-2.75L23 19l-2.75-1.25L19 15z",
  import: "M19 9h-4V3H9v6H5l7 7 7-7zM5 18v2h14v-2H5z",
  rip: "M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm0 14.5c-2.49 0-4.5-2.01-4.5-4.5S9.51 7.5 12 7.5s4.5 2.01 4.5 4.5-2.01 4.5-4.5 4.5zm0-5.5c-.55 0-1 .45-1 1s.45 1 1 1 1-.45 1-1-.45-1-1-1z",
  sync: "M6.99 11 3 15l3.99 4v-3H14v-2H6.99v-3zM21 9l-3.99-4v3H10v2h7.01v3L21 9z",
  settings: "M19.14 12.94c.04-.3.06-.61.06-.94 0-.32-.02-.64-.07-.94l2.03-1.58a.49.49 0 0 0 .12-.61l-1.92-3.32a.488.488 0 0 0-.59-.22l-2.39.96c-.5-.38-1.03-.7-1.62-.94l-.36-2.54a.484.484 0 0 0-.48-.41h-3.84c-.24 0-.43.17-.47.41l-.36 2.54c-.59.24-1.13.57-1.62.94l-2.39-.96c-.22-.08-.47 0-.59.22L2.74 8.87c-.12.21-.08.47.12.61l2.03 1.58c-.05.3-.09.63-.09.94s.02.64.07.94l-2.03 1.58a.49.49 0 0 0-.12.61l1.92 3.32c.12.22.37.29.59.22l2.39-.96c.5.38 1.03.7 1.62.94l.36 2.54c.05.24.24.41.48.41h3.84c.24 0 .44-.17.47-.41l.36-2.54c.59-.24 1.13-.56 1.62-.94l2.39.96c.22.08.47 0 .59-.22l1.92-3.32c.12-.22.07-.47-.12-.61l-2.01-1.58zM12 15.6c-1.98 0-3.6-1.62-3.6-3.6s1.62-3.6 3.6-3.6 3.6 1.62 3.6 3.6-1.62 3.6-3.6 3.6z",
};

// The four Browse subcategories are top-level nav entries; each mounts tree.js in
// its mode. BROWSE_VIEWS drives the shared mobile master-detail CSS + guest access.
const BROWSE_VIEWS = new Set(["artists", "genres", "albums", "collections"]);
const VIEWS = [
  ["artists", "Artists", browse.artists, navIcon(ICONS.artists)],
  ["genres", "Genres", browse.genres, navIcon(ICONS.genres)],
  ["albums", "Albums", browse.albums, navIcon(ICONS.albums)],
  ["collections", "Collections", browse.collections, navIcon(ICONS.collections)],
  ["devices", "Devices", devices, navIcon(ICONS.devices)],
  ["access", "Access", access, navIcon(ICONS.access)],
  ["audit", "Audit", audit, navIcon(ICONS.audit)],
  ["standardize", "Standardize", standardize, navIcon(ICONS.standardize)],
  ["import", "Import", importView, navIcon(ICONS.import)],
  ["rip", "Import CD", ripView, navIcon(ICONS.rip)],
  ["sync", "Sync", syncView, navIcon(ICONS.sync)],
  ["settings", "Settings", settings, navIcon(ICONS.settings)],
];

// cid lets the server's Devices view tell this browser apart from others.
const WHOAMI_URL = "/api/whoami?cid=" + encodeURIComponent(clientId());

// Phones/tablets (touch, no hover): the mobile top bar + full-screen search live
// here; the theme follows the OS rather than a manual toggle.
const IS_MOBILE = window.matchMedia("(hover: none) and (pointer: coarse)").matches;
const viewEl = document.getElementById("view");
const sidebar = document.getElementById("sidebar");
let current = null;
// Owners (loopback) get the full UI; network guests get read-only browse+play.
// Fails safe to guest if /api/whoami can't be reached.
let TRUSTED = false;

async function activate(name) {
  const entry = VIEWS.find(v => v[0] === name);
  if (!entry) return;
  // Let the outgoing view veto the switch (e.g. unsaved Settings changes).
  if (current && current !== name) {
    const curMod = (VIEWS.find(v => v[0] === current) || [])[2];
    if (curMod && curMod.beforeLeave) {
      const ok = await curMod.beforeLeave();
      if (!ok) return;
    }
  }
  current = name;
  for (const btn of sidebar.children) btn.classList.toggle("active", btn.dataset.name === name);
  // Mobile master-detail hooks live on #view: mark Browse, and always start on
  // the master (artist list) when (re)entering a view. The body mirror drives the
  // floating back FAB, so clear it here too.
  // All four Browse subcategories share the master-detail CSS (keyed on ".browse");
  // ".albums" additionally hides the empty index column on desktop.
  viewEl.classList.toggle("browse", BROWSE_VIEWS.has(name));
  for (const m of BROWSE_VIEWS) viewEl.classList.toggle(m, name === m);
  viewEl.classList.remove("show-detail", "show-index", "show-back");
  document.body.classList.remove("show-detail", "show-index", "show-back");
  viewEl.innerHTML = "";
  try {
    entry[2].show(viewEl);
  } catch (e) {
    viewEl.innerHTML = `<div class="page"><p class="err">${e.message}</p></div>`;
  }
}

// Jump from the player to the currently playing album in Browse. The artist dir
// is the album path's parent; requestReveal must run before we (re)mount Browse.
function revealPlaying({ album_path, track_path }) {
  if (!album_path) return;
  const artist_path = album_path.slice(0, album_path.lastIndexOf("/"));
  browse.requestReveal({ artist_path, album_path, track_path });
  activate("artists");
}

function buildNav() {
  // Guests only get the Browse subcategories; other views are owner-only admin tools.
  const views = TRUSTED ? VIEWS : VIEWS.filter(v => BROWSE_VIEWS.has(v[0]));
  for (const [name, label, , icon] of views) {
    const btn = document.createElement("button");
    btn.innerHTML = `<span class="navicon">${icon}</span><span class="navlabel">${escapeHtml(label)}</span>`;
    btn.dataset.name = name;
    btn.onclick = () => activate(name);
    sidebar.appendChild(btn);
  }
}

function buildModeToggle() {
  const wrap = document.getElementById("modeToggle");
  // Edit mode is owner-only. Force browse and hide the toggle for guests so the
  // edit-only affordances in tree.js (inline fields, delete, drag-reorder) never
  // render — and even a stale localStorage "edit" can't resurrect them.
  if (!TRUSTED) { setMode("browse"); wrap.style.display = "none"; return; }
  const mk = (name, label) => {
    const b = document.createElement("button");
    b.textContent = label;
    b.dataset.mode = name;
    b.onclick = () => setMode(name);
    return b;
  };
  wrap.append(mk("browse", "Browse"), mk("edit", "Edit"));
  const reflect = () => {
    for (const b of wrap.children) b.classList.toggle("active", b.dataset.mode === getMode());
  };
  reflect();
  onModeChange(reflect);
}

function buildThemeToggle() {
  const btn = document.getElementById("themeToggle");
  // Show the icon for the theme you'd switch TO.
  const reflect = () => { btn.textContent = getTheme() === "dark" ? "☀" : "☾"; };
  reflect();
  btn.onclick = () => { toggleTheme(); reflect(); accent.refresh(); };
}

function buildJobIndicator() {
  const wrap = document.getElementById("jobIndicator");
  subscribeJob(job => {
    const busy = job && (job.state === "running" || job.state === "waiting");
    if (!busy) { wrap.classList.remove("show"); wrap.innerHTML = ""; return; }
    const status = job.state === "waiting" ? "waiting for input" : (job.progress || "");
    wrap.classList.add("show");
    wrap.innerHTML = `<span class="dot"></span>
      <span><b>${escapeHtml(jobLabel(job.kind))}</b>
        ${status ? `<span class="muted">${escapeHtml(status)}</span>` : ``}</span>
      <button class="iconbtn" data-cancel title="Cancel">✕</button>`;
    wrap.querySelector("[data-cancel]").onclick = () => cancelJob();
  });
}

let APP_STARTED = false;   // initApp() is idempotent — only the first call wires the UI

// Entry: resolve our role, then either gate (login/pending) or start the app.
async function boot() {
  let who;
  try {
    who = await jget(WHOAMI_URL);
  } catch (e) {
    who = { role: "lan" };   // unreachable whoami → fail safe to read-only
  }
  const role = who.role || (who.trusted ? "owner" : "lan");
  if (role === "anonymous") return showLogin(who);
  if (role === "pending")   return showPending();
  if (role === "blocked")   return showBlocked();
  hideAuthGate();
  TRUSTED = role === "owner";
  setDesktop(who.desktop);
  // The native app can start with no library (nothing remembered, no argument).
  if (who.desktop && !who.library) return showLibraryGate();
  initApp(who);
}

function initApp(who = {}) {
  if (APP_STARTED) return;   // already wired (e.g. boot() re-ran after login)
  APP_STARTED = true;
  document.body.classList.toggle("guest", !TRUSTED);   // drives mobile guest CSS
  buildNav();
  buildModeToggle();
  if (IS_MOBILE) initSystemTheme(accent.refresh);   // follow OS theme, no toggle
  else buildThemeToggle();
  initBackground();
  if (TRUSTED) buildJobIndicator();   // jobs are owner-only operations
  initPlayer(revealPlaying, { streamOpus: !!who.stream_opus });
  initSearch(name => { closeSearch(); activate(name); });
  initMobileControls();
  accent.initAccent();
  jget("/api/tree")
    .then(data => { document.getElementById("rootLabel").textContent = data.root; })
    .catch(e => toast(e.message, true));
  activate("artists");
  if (TRUSTED) initJobs();   // resume tracking a job that was already running
  initForegroundWarmup();
  if (isDesktop()) initLibrarySwitcher();
}


// ── Library picker (desktop shell only) ───────────────────────────────────────

async function showLibraryGate() {
  const el = authGate();          // the same full-screen overlay the login gate uses
  let recent = [];
  try { recent = (await recentLibraries()).recent || []; } catch {}
  el.innerHTML = `<div class="authbox card">
    <h2>Choose your music library</h2>
    <p class="muted">Pick the folder that holds your Album Artist folders.
      mp3tools reopens it next time.</p>
    <button id="libpick" class="btn primary" style="width:100%">Choose folder…</button>
    ${recent.length ? `<p class="muted" style="margin:14px 0 6px">Recent</p>
      <div class="recentlibs">${recent.map(pth =>
        `<button class="btn recentlib" data-path="${escapeAttr(pth)}">${escapeHtml(pth)}</button>`
      ).join("")}</div>` : ""}
    <div id="liberr" class="muted" style="margin-top:10px"></div>
  </div>`;
  const err = el.querySelector("#liberr");
  const open = async (path) => {
    err.textContent = "";
    try {
      if (!path) path = await pickFolder();
      if (!path) return;                       // cancelled
      await openLibrary(path);
      hideAuthGate();
      initApp(await jget(WHOAMI_URL));
    } catch (e) { err.textContent = e.message; }
  };
  el.querySelector("#libpick").onclick = () => open("");
  el.querySelectorAll(".recentlib").forEach(b => { b.onclick = () => open(b.dataset.path); });
}

// The header's library path doubles as "open another library" — the menu-bar
// action, until there is a menu bar. A full reload is the honest reset: every
// view, the player and the server-side caches are keyed to the old tree.
function initLibrarySwitcher() {
  const el = document.getElementById("rootLabel");
  if (!el) return;
  el.classList.add("switch");
  el.title = "Open another library…";
  el.onclick = async () => {
    try {
      const path = await pickFolder();
      if (!path) return;
      await openLibrary(path);
      location.reload();
    } catch (e) { toast(e.message, true); }
  };
}

// ── Remote-access gates (only ever shown in --remote mode) ────────────────────

function authGate() {
  let el = document.getElementById("authgate");
  if (!el) {
    el = document.createElement("div");
    el.id = "authgate";
    document.body.appendChild(el);
  }
  el.style.display = "flex";
  return el;
}
function hideAuthGate() {
  const el = document.getElementById("authgate");
  if (el) el.style.display = "none";
}

function showLogin(who) {
  const warn = who && who.password_set === false
    ? `<p class="err">No access password is set on the server yet.</p>` : "";
  const el = authGate();
  el.innerHTML = `<div class="authbox card">
    <h2>Sign in</h2>
    <p class="muted">This music library is private. Enter the access password.</p>
    ${warn}
    <input id="authpw" type="password" autocomplete="current-password" placeholder="Access password" style="width:100%">
    <input id="authname" type="text" placeholder="Device name (optional, e.g. “My phone”)" style="width:100%;margin-top:8px">
    <div id="autherr" class="err" style="min-height:1.2em;margin:6px 0"></div>
    <button id="authbtn" class="btn primary" style="width:100%">Sign in</button>
  </div>`;
  const pw = el.querySelector("#authpw");
  const nm = el.querySelector("#authname");
  const err = el.querySelector("#autherr");
  const btn = el.querySelector("#authbtn");
  pw.focus();
  const submit = async () => {
    err.textContent = "";
    btn.disabled = true;
    try {
      const res = await jpost("/api/auth/login", {
        password: pw.value, cid: clientId(), device_name: nm.value.trim(),
      });
      if (res.role === "pending") return showPending();
      hideAuthGate();
      await boot();   // member → start the app
    } catch (e) {
      err.textContent = e.message || "Sign-in failed";
      btn.disabled = false;
      pw.select();
    }
  };
  btn.onclick = submit;
  pw.onkeydown = e => { if (e.key === "Enter") submit(); };
  nm.onkeydown = e => { if (e.key === "Enter") submit(); };
}

let _pendingTimer = 0;
function showPending() {
  const el = authGate();
  el.innerHTML = `<div class="authbox card">
    <h2>Waiting for approval</h2>
    <p class="muted">Your device signed in, but the owner needs to approve it
      before you can browse. This page will update automatically once approved.</p>
    <div class="spinner" style="margin:14px 0">…</div>
    <button id="authlogout" class="btn" style="width:100%">Cancel</button>
  </div>`;
  el.querySelector("#authlogout").onclick = async () => {
    clearInterval(_pendingTimer); _pendingTimer = 0;
    try { await jpost("/api/auth/logout", {}); } catch {}
    showLogin({});
  };
  clearInterval(_pendingTimer);
  _pendingTimer = setInterval(async () => {
    let who;
    try { who = await jget(WHOAMI_URL); } catch { return; }
    if (who.role === "member" || who.role === "owner") {
      clearInterval(_pendingTimer); _pendingTimer = 0;
      hideAuthGate();
      TRUSTED = who.role === "owner";
      initApp();
    } else if (who.role === "blocked") {
      clearInterval(_pendingTimer); _pendingTimer = 0;
      showBlocked();
    }
  }, 4000);
}

function showBlocked() {
  const el = authGate();
  el.innerHTML = `<div class="authbox card">
    <h2>Access blocked</h2>
    <p class="muted">This device has been blocked by the owner.</p>
    <button id="authlogout" class="btn" style="width:100%">Sign out</button>
  </div>`;
  el.querySelector("#authlogout").onclick = async () => {
    try { await jpost("/api/auth/logout", {}); } catch {}
    showLogin({});
  };
}

// Mobile floating controls: a search toggle that opens the search field overlay,
// and a back FAB that returns from an album/artist page to the artist list. Both
// are inert on desktop (their CSS hides them); wiring them unconditionally is fine.
function openSearch() {
  document.body.classList.add("search-open");
  const inp = document.getElementById("searchInput");
  if (inp) { inp.focus(); inp.select(); }
}
function closeSearch() { document.body.classList.remove("search-open"); }

// Per-device playback prefs (ReplayGain mode, and on phones the gapless-streaming
// opt-in). Lives in a modal off the header gear rather than the Settings view,
// because Settings is owner-only — but the people who need these toggles include
// guests on the LAN. Prefs are read at playAlbum time, so a change applies to
// the next album.
function openPlaybackPrefs() {
  const mobile = window.matchMedia("(hover: none) and (pointer: coarse)").matches;
  const on = getPref("gapless_stream") === "1";
  const q = getPref("stream_quality") || "wav";
  const rg = getPref("replaygain", "album");
  const choice = (name, cur, val, label, desc) => `
     <label class="field" style="display:flex;align-items:baseline;gap:10px;cursor:pointer">
       <input type="radio" name="${name}" value="${val}" ${cur === val ? "checked" : ""}>
       <span>${label} <span class="muted" style="font-size:12px">— ${desc}</span></span>
     </label>`;
  const radio = (val, label, desc) => choice("pp_quality", q, val, label, desc);
  const rgRadio = (val, label, desc) => choice("pp_rg", rg, val, label, desc);
  const streamOpts = !mobile ? "" : `
     <label class="field" style="display:flex;align-items:center;gap:10px;cursor:pointer">
       <input type="checkbox" id="pp_gapless" ${on ? "checked" : ""}>
       <span>Gapless album streaming</span>
     </label>
     <p class="muted">Play a whole album as one continuous stream so tracks run
       together with no gap. Seeking / track-skip is a little less snappy.
       Applies from the next album you play. Saved on this device only.</p>
     <div class="field"><strong>Stream quality</strong></div>
     ${radio("wav", "Original (WAV)", "lossless, most data")}
     ${radio("opus_high", "High quality (160–192 kbps)", "near-transparent, big data savings")}
     ${radio("opus_low", "Low data (96–128 kbps)", "data saver")}
     ${radio("mp3", "MP3 256 kbps", "most compatible fallback")}
     <p class="muted">Only applies when gapless album streaming is on. The
       quality tiers use Opus where supported and AAC on Apple devices (whose
       Ogg playback is unreliable) — the player bar always shows what's actually
       streaming.</p>
     <label class="field" style="display:flex;align-items:center;gap:10px;cursor:pointer">
       <input type="checkbox" id="pp_caf" ${getPref("stream_caf") === "1" ? "checked" : ""}>
       <span>Experimental: Opus (CAF) on Apple devices</span>
     </label>
     <p class="muted">Use Opus in Apple's CAF container instead of AAC for the
       quality tiers. If playback stays solid on your iPhone (lock screen,
       seeking), keep it — otherwise turn it off.</p>`;
  openModal(
    `<h3>Playback (this device)</h3>
     <div class="field"><strong>ReplayGain</strong></div>
     ${rgRadio("album", "Album", "one level per album; keeps its dynamics")}
     ${rgRadio("track", "Track", "levels every track; best for mixed playlists")}
     ${rgRadio("off", "Off", "play files as encoded")}
     <p class="muted">Uses the ReplayGain tags in the library, capped so nothing
       clips; untagged files play unchanged. ${mobile ? `Phone browsers can only
       turn tracks down, not up, and iPhone/iPad ignore it entirely.` : ""}</p>
     ${streamOpts}
     <div class="row"><button class="btn primary" data-close>Done</button></div>`,
    (box, close) => {
      for (const r of box.querySelectorAll('input[name="pp_rg"]')) {
        r.onchange = (e) => { if (e.target.checked) setPref("replaygain", e.target.value); };
      }
      if (mobile) {
        box.querySelector("#pp_gapless").onchange =
          (e) => setPref("gapless_stream", e.target.checked ? "1" : "0");
        for (const r of box.querySelectorAll('input[name="pp_quality"]')) {
          r.onchange = (e) => { if (e.target.checked) setPref("stream_quality", e.target.value); };
        }
        box.querySelector("#pp_caf").onchange =
          (e) => setPref("stream_caf", e.target.checked ? "1" : "0");
      }
      box.querySelector("[data-close]").onclick = close;
    });
}

function initMobileControls() {
  // Relocate the search box into the full-screen overlay on phones so it escapes
  // the header's backdrop-filter containing block (which otherwise traps the
  // results panel to a tiny box). search.js binds by id, so this is transparent.
  if (IS_MOBILE) {
    const overlay = document.getElementById("searchOverlay");
    const search = document.getElementById("search");
    if (overlay && search) overlay.appendChild(search);

    // iOS Safari caches resolved viewport-relative sizes across an orientation
    // change: the browse-landing grid keeps its landscape width (overflowing
    // sideways in portrait) and the body keeps its landscape 100dvh height (pushing
    // the fixed bottom player below the fold). Pure-CSS clamps (max-width:100vw,
    // height:100dvh) don't beat this — the values themselves are stale. Force a full
    // relayout on rotation by toggling <body>'s display: removing it from layout
    // invalidates the cache, and restoring it re-resolves both its own height and
    // every descendant's width against the current viewport. The none→reflow→restore
    // runs in one synchronous turn, so the hidden state is never painted (no flash).
    window.addEventListener("orientationchange", () => {
      setTimeout(() => {
        const b = document.body;
        const prev = b.style.display;
        b.style.display = "none";
        void b.offsetHeight;           // force reflow while detached from layout
        b.style.display = prev;
      }, 60);   // let the viewport dimensions settle first
    });
  }

  const toggle = document.getElementById("searchToggle");
  if (toggle) toggle.onclick = () =>
    document.body.classList.contains("search-open") ? closeSearch() : openSearch();

  const close = document.getElementById("searchClose");
  if (close) close.onclick = closeSearch;

  const prefs = document.getElementById("prefsToggle");
  if (prefs) prefs.onclick = openPlaybackPrefs;

  const back = document.getElementById("backFab");
  if (back) back.onclick = goBack;

  document.addEventListener("keydown", e => {
    if (e.key === "Escape" && document.body.classList.contains("search-open")) closeSearch();
  });
}

// When the PWA returns to the foreground, the keep-alive socket Safari held may be
// dead. Fire a cheap request to detect that and open a fresh connection early, so
// the user's first tap doesn't pay the full fetch timeout+retry. Debounced so a
// flurry of visibility toggles only probes once.
function initForegroundWarmup() {
  let timer = 0;
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState !== "visible") return;
    clearTimeout(timer);
    timer = setTimeout(() => { jget(WHOAMI_URL).catch(() => {}); }, 150);
  });
}

// A 401 from anywhere (remote session expired) drops back to the login gate,
// unless we're already showing it.
setAuthHandler(() => {
  const el = document.getElementById("authgate");
  if (el && el.style.display === "flex") return;
  showLogin({});
});

boot();
