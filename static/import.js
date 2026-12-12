// Import view. In a browser: drag-and-drop folders (uploaded to a temp dir on the
// server) OR point at a server-side path. In the desktop shell: a native folder
// chooser, and no upload at all — the folder is already on this machine, so the
// job reads it in place. Preview + prompts go through the global job tracker.
import { startJob, mountJobPane, setPreviewRenderer, disableWhileBusy, isBusy } from "./jobs.js";
import { toast, escapeHtml, escapeAttr, openModal, closeModal, enableRowDrag } from "./util.js";
import { isDesktop, pickFolder } from "./desktop.js";

const CONFIDENT_SCORE = 140;                 // mirrors fetch_art.CONFIDENT_MATCH_SCORE
// The encode-profile registry, delivered in the import preview payload
// (p.profiles). Set when the preview renders; used to build the grouped picker.
let PROFILES = [];
// chars.CHAR_REPLACEMENTS, shipped with the preview prompt (p.char_map) so the
// client never carries its own copy of the table.
let CHAR_MAP = {};

function normalizeChars(s) {
  let out = (s || "").normalize("NFC");
  for (const [from, to] of Object.entries(CHAR_MAP)) out = out.split(from).join(to);
  return out;
}
const FMT_GROUP = { opus: "Opus", mp3: "MP3" };

// Build a <select data-profile> grouped by format (Opus group, then MP3),
// preselecting `selected`.
function profileSelect(selected) {
  const groups = [];
  for (const p of PROFILES) {
    let g = groups.find(x => x.fmt === p.fmt);
    if (!g) { g = { fmt: p.fmt, items: [] }; groups.push(g); }
    g.items.push(p);
  }
  const opts = groups.map(g =>
    `<optgroup label="${FMT_GROUP[g.fmt] || g.fmt}">${g.items.map(p =>
      `<option value="${p.id}" ${p.id === selected ? "selected" : ""}>${escapeHtml(p.label)}</option>`
    ).join("")}</optgroup>`).join("");
  return `<select data-profile>${opts}</select>`;
}
const REQUIRED_ALBUM = ["album", "albumartist", "year"];

const AUDIO_EXTS = [".mp3", ".opus", ".flac", ".m4a", ".alac"];
const IMAGE_EXTS = [".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"];
// Sidecars uploaded alongside the audio: a .cue sheet splits a single-file FLAC
// album into its individual tracks on import.
const SIDECAR_EXTS = [".cue"];
const KEEP_EXTS = new Set([...AUDIO_EXTS, ...IMAGE_EXTS, ...SIDECAR_EXTS]);

const extOf = (name) => {
  const i = name.lastIndexOf(".");
  return i < 0 ? "" : name.slice(i).toLowerCase();
};
const wanted = (name) => KEEP_EXTS.has(extOf(name));
const isAudio = (name) => AUDIO_EXTS.includes(extOf(name));
const isImage = (name) => IMAGE_EXTS.includes(extOf(name));

let dropped = [];   // [{ file, path }] collected from a drop / folder pick

const REVIEW_BLURB = `You'll review and edit every album graphically — tags,
  cover art, and encode profile — before anything is copied.`;

export function show(el) {
  setPreviewRenderer(renderImportPreview);
  el.innerHTML = `<div class="page">
    <h2>Import</h2>
    ${isDesktop() ? desktopSourceMarkup() : uploadSourceMarkup()}
    <div id="importPreview"></div>
    <div id="jobArea" style="margin-top:14px"></div>
  </div>`;
  if (isDesktop()) wireDesktopSource(el);
  else wireUploadSource(el);
  mountJobPane(el.querySelector("#jobArea"), { kind: "import", log: false });
}

// ── Desktop: native folder chooser, imported in place ─────────────────────────

function desktopSourceMarkup() {
  return `<p class="muted">Choose a folder of music to import. ${REVIEW_BLURB}</p>

    <div class="field" style="margin-top:10px">
      <label style="min-width:auto">Source folder</label>
      <input id="srcPath" readonly placeholder="No folder chosen" style="width:360px">
      <button class="btn" id="pickBtn">Choose folder…</button>
    </div>

    <div class="row" style="justify-content:flex-start;margin-top:12px">
      <button class="btn primary" id="runPathBtn" disabled>Start import</button>
    </div>`;
}

function wireDesktopSource(el) {
  const srcPath = el.querySelector("#srcPath");
  const runBtn = el.querySelector("#runPathBtn");
  el.querySelector("#pickBtn").onclick = async () => {
    try {
      const path = await pickFolder(srcPath.value);   // reopen where we left off
      if (!path) return;                              // cancelled
      srcPath.value = path;
      runBtn.disabled = isBusy();
    } catch (e) { toast(e.message, true); }
  };
  runBtn.onclick = async () => {
    const source = srcPath.value.trim();
    if (!source) return;
    try { await startJob("import", { source }); }
    catch (e) { toast(e.message, true); }
  };
  disableWhileBusy(runBtn, () => !srcPath.value.trim());
}

// ── Browser: drag-and-drop upload, or a path on the server ────────────────────

function uploadSourceMarkup() {
  return `<p class="muted">Drop music folders below (or use a server path). ${REVIEW_BLURB}</p>

    <div id="dropZone" class="dropzone">
      <div class="dzbig">Drop folders here</div>
      <div class="muted">or click to choose a folder</div>
      <div id="dropSummary" class="muted" style="margin-top:8px"></div>
      <input type="file" id="dirPicker" webkitdirectory directory multiple hidden>
    </div>

    <div class="row" style="justify-content:flex-start;margin-top:12px">
      <button class="btn primary" id="runBtn" disabled>Start import</button>
      <span id="upStatus" class="muted"></span>
    </div>

    <details style="margin-top:14px">
      <summary class="muted">Or import from a folder on the server</summary>
      <div class="field" style="margin-top:8px">
        <label style="min-width:auto">Source folder</label>
        <input id="srcPath" placeholder="/path/to/incoming/music" style="width:360px">
      </div>
      <div class="row" style="justify-content:flex-start">
        <button class="btn" id="runPathBtn">Start import from path</button>
      </div>
    </details>`;
}

function wireUploadSource(el) {
  const zone = el.querySelector("#dropZone");
  const picker = el.querySelector("#dirPicker");
  const runBtn = el.querySelector("#runBtn");
  const summary = el.querySelector("#dropSummary");
  const upStatus = el.querySelector("#upStatus");
  dropped = [];

  const noAudio = () => !dropped.some(d => isAudio(d.file.name));
  const refresh = () => {
    if (!dropped.length) { summary.textContent = ""; runBtn.disabled = true; return; }
    const folders = new Set(dropped.map(d => d.path.split("/")[0]));
    const audio = dropped.filter(d => isAudio(d.file.name)).length;
    const images = dropped.filter(d => isImage(d.file.name)).length;
    summary.textContent =
      `${folders.size} folder${folders.size === 1 ? "" : "s"} · ` +
      `${audio} audio · ${images} image${images === 1 ? "" : "s"}`;
    runBtn.disabled = isBusy() || audio === 0;
    if (audio === 0) summary.textContent += " — no audio files found";
  };

  zone.onclick = () => picker.click();
  zone.ondragover = (e) => { e.preventDefault(); zone.classList.add("over"); };
  zone.ondragleave = () => zone.classList.remove("over");
  zone.ondrop = async (e) => {
    e.preventDefault();
    zone.classList.remove("over");
    summary.textContent = "Reading…";
    dropped = await collectFromDrop(e.dataTransfer);
    refresh();
  };
  picker.onchange = () => {
    dropped = [...picker.files]
      .filter(f => wanted(f.name))
      .map(f => ({ file: f, path: f.webkitRelativePath || f.name }));
    refresh();
  };

  runBtn.onclick = async () => {
    runBtn.disabled = true;
    try {
      const token = await uploadAll(dropped, (n, m) => {
        upStatus.textContent = `Uploading ${n}/${m}…`;
      });
      upStatus.textContent = "";
      await startJob("import", { upload_token: token });
    } catch (e) {
      upStatus.textContent = "";
      toast(e.message, true);
      runBtn.disabled = false;
    }
  };

  const runPathBtn = el.querySelector("#runPathBtn");
  runPathBtn.onclick = async () => {
    const source = el.querySelector("#srcPath").value.trim();
    if (!source) { toast("Enter a source folder.", true); return; }
    try { await startJob("import", { source }); }
    catch (e) { toast(e.message, true); }
  };

  // Block starting an import while another operation (or this one) is running.
  disableWhileBusy(runBtn, noAudio);
  disableWhileBusy(runPathBtn);
}

// Upload each collected file into a fresh server-side session; returns its token.
async function uploadAll(files, onProgress) {
  const { token } = await (await fetch("/api/import/upload/start", { method: "POST" })).json();
  for (let i = 0; i < files.length; i++) {
    const { file, path } = files[i];
    const r = await fetch("/api/import/upload/file?token=" + encodeURIComponent(token) +
                          "&path=" + encodeURIComponent(path), {
      method: "POST",
      headers: { "Content-Type": file.type || "application/octet-stream" },
      body: file,
    });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
    onProgress(i + 1, files.length);
  }
  return token;
}

// ── Drag-drop folder traversal (webkitGetAsEntry) ─────────────────────────────

async function collectFromDrop(dt) {
  const entries = [...dt.items]
    .map(it => (it.webkitGetAsEntry ? it.webkitGetAsEntry() : null))
    .filter(Boolean);
  const acc = [];
  for (const entry of entries) await walkEntry(entry, "", acc);
  return acc;
}

async function walkEntry(entry, prefix, acc) {
  if (entry.isFile) {
    if (!wanted(entry.name)) return;
    const file = await new Promise((res, rej) => entry.file(res, rej));
    acc.push({ file, path: prefix + entry.name });
  } else if (entry.isDirectory) {
    const reader = entry.createReader();
    for (const child of await readAllEntries(reader)) {
      await walkEntry(child, prefix + entry.name + "/", acc);
    }
  }
}

// readEntries returns at most ~100 entries per call; keep reading until empty.
function readAllEntries(reader) {
  return new Promise((resolve, reject) => {
    const out = [];
    const step = () => reader.readEntries(batch => {
      if (!batch.length) return resolve(out);
      out.push(...batch);
      step();
    }, reject);
    step();
  });
}

// ── Inline import preview (edit-menu-style album sections) ────────────────────

// Registered with jobs.js: render the preview prompt inline in the Import view.
// Returns {proceed, entries} | {proceed:false}, or null to fall back to the modal
// (e.g. when no host view is currently mounted). Fully graphical: tags, cover art
// (auto-searched in the background), and encode profile are all edited here.
// The host is whichever mounted view (Import or Rip) carries an #importPreview div;
// it is looked up document-wide so the same renderer drives both views.
export function renderImportPreview(p) {
  const host = document.querySelector("#importPreview");
  if (!host || !host.isConnected) return null;

  // Merge entries that will land in the same library album (album-artist + album +
  // year — matching the import's destination), so multi-disc folders show as one
  // section. Within each album, keep the server's merge_order_key discovery order
  // (the single source of truth): a folder's own tracks first, then subfolders
  // (Bonus Track / CD2) appended after — never interleaved.
  const groups = new Map();
  for (const e of p.entries) {
    const key = [(e.albumartist || e.artist), e.album, e.year]
      .map(s => (s || "").trim().toLowerCase()).join("|");
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(e);
  }
  PROFILES = p.profiles || [];
  CHAR_MAP = p.char_map || {};
  const albums = [...groups.values()].map((rows, idx) => {
    rows.sort((a, b) => a.i - b.i);   // preserve server discovery order
    return ({
    idx, folder: rows[0].src.slice(0, rows[0].src.lastIndexOf("/")), rows,
    hasLossless: rows.some(r => r.lossless),
    hasConflict: rows.some(r => r.conflict),
    profile: p.default_profile || "opus-128",
    conflict: "add",
    skipped: false,
    // art.mode: "source" (keep folder cover) | "url" (chosen/found) | "none" (placeholder)
    art: { mode: "source", url: null, results: null, state: "init" },
    });
  });

  host.innerHTML = `<div class="importpreview">
    <h3>Review import — ${albums.length} album${albums.length === 1 ? "" : "s"}</h3>
    <p class="muted">Edit tags, cover art and encode profile. Track order sets the numbering.
      Skip any album you do not want included in this import.</p>
    ${albums.map(renderSection).join("")}
    <div class="previewactions">
      <button class="btn" data-cancel>Cancel</button>
      <button class="btn primary" data-ok>Import</button>
    </div>
  </div>`;
  host.scrollIntoView({ block: "start" });

  const okBtn = host.querySelector("[data-ok]");
  const validate = () => { okBtn.disabled = !albums.every(a => albumValid(host, a)); };
  for (const album of albums) wireSection(host, album, validate);
  host.querySelectorAll(".importpreview input").forEach(i => i.addEventListener("input", validate));
  // Typed / pasted text gets the same character normalization the import applies
  // (curly apostrophes and quotes → ASCII), so the review shows what is written.
  host.querySelectorAll(".importpreview input.tag, .importpreview input.hdr").forEach(i =>
    i.addEventListener("change", () => {
      const v = normalizeChars(i.value);
      if (v !== i.value) { i.value = v; validate(); }
    }));
  validate();

  return new Promise(resolve => {
    let done = false;
    const finish = (v) => { if (!done) { done = true; host.innerHTML = ""; resolve(v); } };
    okBtn.onclick = () => finish({ proceed: true, entries: collectEntries(host, albums) });
    host.querySelector("[data-cancel]").onclick = () => finish({ proceed: false });
  });
}

function renderSection(album) {
  const f = album.rows[0];
  const trackRows = album.rows.map((e, n) => `
    <tr data-i="${e.i}">
      <td><span class="draghandle" title="Drag to reorder">⠿</span> <span class="num">${n + 1}</span></td>
      <td><input class="tag" data-f="title" value="${escapeAttr(e.title)}"></td>
      <td><input class="tag" data-f="artist" value="${escapeAttr(e.artist)}"></td>
    </tr>`).join("");
  const bitrate = album.hasLossless ? `
    <label class="muted" style="display:flex;align-items:center;gap:6px">Encode
      ${profileSelect(album.profile)}
    </label>` : "";
  const conflict = album.hasConflict ? `
    <label class="warn" style="display:flex;align-items:center;gap:6px"
           title="An album with this title already exists — these tracks will be appended after the existing ones (e.g. CD 2 of a set continues the numbering)">
      ⚠ Album already in library — will merge
      <select data-conflict>
        <option value="add">Append after existing tracks</option>
        <option value="skip">Skip</option>
      </select>
    </label>` : "";
  return `<section class="albumsection" data-idx="${album.idx}">
    <div class="albumhead">
      <div class="importcover" data-cover title="Choose cover art"></div>
      <div class="albummeta">
        <input class="hdr title" data-a="album" value="${escapeAttr(f.album)}" placeholder="Album title">
        <div class="sub">
          <input class="hdr sub" data-a="albumartist" value="${escapeAttr(f.albumartist || f.artist)}" placeholder="Album artist"> ·
          <input class="hdr sub" data-a="year" value="${escapeAttr(f.year)}" placeholder="Year"> ·
          <input class="hdr sub" data-a="genre" value="${escapeAttr(f.genre || "")}" placeholder="Genre">
        </div>
        <div class="sub" style="display:flex;gap:16px;flex-wrap:wrap;align-items:center">
          <span>${album.rows.length} track${album.rows.length === 1 ? "" : "s"}</span>
          ${bitrate}${conflict}
          <button type="button" class="btn" data-skip-album aria-pressed="false">Skip album</button>
          <span class="warn" data-skip-state hidden>Will be skipped</span>
        </div>
      </div>
    </div>
    <table>
      <thead><tr><th>#</th><th>Title</th><th>Artist</th></tr></thead>
      <tbody>${trackRows}</tbody>
    </table>
  </section>`;
}

// Size an inline header field to its content (mirrors tree.js so the
// "Album artist · Year · Genre" line stays tight, like the edit menu).
let _measureEl = null;
function autosizeField(inp) {
  if (!_measureEl) {
    _measureEl = document.createElement("span");
    _measureEl.style.cssText =
      "position:absolute;left:-9999px;top:-9999px;visibility:hidden;white-space:pre;";
    document.body.appendChild(_measureEl);
  }
  const cs = getComputedStyle(inp);
  _measureEl.style.fontSize = cs.fontSize;
  _measureEl.style.fontFamily = cs.fontFamily;
  _measureEl.style.fontWeight = cs.fontWeight;
  _measureEl.style.fontStyle = cs.fontStyle;
  _measureEl.style.letterSpacing = cs.letterSpacing;
  _measureEl.textContent = inp.value || inp.placeholder || "";
  inp.style.width = (_measureEl.offsetWidth + 1) + "px";
}

function wireSection(host, album, onSelectionChange) {
  const sec = host.querySelector(`.albumsection[data-idx="${album.idx}"]`);
  album.coverEl = sec.querySelector("[data-cover]");
  album.coverEl.onclick = () => openArtPicker(album);

  // Hug the sub-line fields to their content (album artist / year / genre).
  sec.querySelectorAll(".albummeta input.hdr.sub").forEach(inp => {
    autosizeField(inp);
    inp.addEventListener("input", () => autosizeField(inp));
  });

  // Drag tracks to reorder; renumber the visible # after each drop. Submit order
  // (DOM order) is what import uses for the final track numbers.
  const tbody = sec.querySelector("tbody");
  enableRowDrag(tbody, () => {
    tbody.querySelectorAll("tr .num").forEach((s, n) => s.textContent = n + 1);
  });
  const pr = sec.querySelector("[data-profile]");
  if (pr) pr.onchange = () => { album.profile = pr.value; };
  const cf = sec.querySelector("[data-conflict]");
  if (cf) cf.onchange = () => { album.conflict = cf.value; };
  const skip = sec.querySelector("[data-skip-album]");
  skip.onclick = () => {
    album.skipped = !album.skipped;
    sec.classList.toggle("skipped", album.skipped);
    skip.textContent = album.skipped ? "Include album" : "Skip album";
    skip.setAttribute("aria-pressed", String(album.skipped));
    sec.querySelector("[data-skip-state]").hidden = !album.skipped;
    sec.querySelectorAll("input, select").forEach(control => {
      control.disabled = album.skipped;
    });
    onSelectionChange();
  };

  // Start with the source folder cover; if there isn't one, search online.
  const img = new Image();
  img.onload = () => { album.art = { mode: "source", state: "found" }; paintCover(album); };
  img.onerror = () => { searchAlbumArt(album); };
  album.srcCoverUrl = "/api/import/cover?path=" + encodeURIComponent(album.folder);
  img.src = album.srcCoverUrl;
}

function albumArtistOf(album) {
  const sec = album.coverEl.closest(".albumsection");
  return sec.querySelector('[data-a="albumartist"]').value.trim();
}
function albumTitleOf(album) {
  const sec = album.coverEl.closest(".albumsection");
  return sec.querySelector('[data-a="album"]').value.trim();
}

// Online art searches: a few at a time (a big import used to fire one per album
// at once and trip the art sources' rate limits), each with a client-side cap so
// a stalled source can't leave the preview spinning. The server bounds a search
// at ~15 s; the extra slack covers queueing behind the rate limiter.
const ART_SEARCH_CONCURRENCY = 3;
const ART_SEARCH_TIMEOUT_MS = 30000;
let artSearchActive = 0;
const artSearchQueue = [];

async function artSearch(artist, title) {
  if (artSearchActive >= ART_SEARCH_CONCURRENCY) {
    await new Promise(res => artSearchQueue.push(res));
  }
  artSearchActive++;
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), ART_SEARCH_TIMEOUT_MS);
  try {
    const r = await fetch(`/api/art/search?artist=${encodeURIComponent(artist)}&album=${encodeURIComponent(title)}`,
                          { signal: ctl.signal, credentials: "same-origin" });
    if (!r.ok) return { ok: false, results: [] };
    const data = await r.json();
    return { ok: true, results: (data.results || []).filter(x => x.url) };
  } catch (e) {
    return { ok: false, results: [] };
  } finally {
    clearTimeout(timer);
    artSearchActive--;
    const next = artSearchQueue.shift();
    if (next) next();
  }
}

async function searchAlbumArt(album) {
  const artist = albumArtistOf(album), title = albumTitleOf(album);
  if (!artist && !title) { album.art = { mode: "none", state: "done" }; paintCover(album); return; }
  album.art = { mode: "auto", state: "searching" };
  paintCover(album);
  const { ok, results } = await artSearch(artist, title);
  // The user may have picked a cover while we were searching — keep their choice.
  if (album.art.state !== "searching") return;
  const top = results[0];
  if (top && (top.score || 0) >= CONFIDENT_SCORE) {
    album.art = { mode: "url", url: top.url, thumb: top.thumb || top.url, results, state: "done" };
  } else if (ok) {
    album.art = { mode: "none", results, state: "done" };
  } else {
    // Search failed / timed out: don't force a blank cover. "auto" sends no
    // override, so the import resolves art itself (embedded → folder → online).
    album.art = { mode: "auto", results: results.length ? results : null, state: "failed" };
  }
  paintCover(album);
}

function paintCover(album) {
  const el = album.coverEl;
  const a = album.art;
  if (a.state === "searching") {
    el.className = "importcover shimmer";
    el.innerHTML = `<span class="covertext">Searching…</span>`;
  } else if (a.state === "failed") {
    el.className = "importcover placeholder";
    el.innerHTML = `<span class="covertext">Art search failed<br><small>click to retry or choose</small></span>`;
  } else if (a.mode === "url" && a.url) {
    el.className = "importcover";
    el.innerHTML = `<img class="cover" src="/api/art/thumb?url=${encodeURIComponent(a.thumb || a.url)}" alt="">`;
  } else if (a.mode === "local" && a.localUrl) {
    el.className = "importcover";
    el.innerHTML = `<img class="cover" src="${escapeAttr(a.localUrl)}" alt="">`;
  } else if (a.mode === "source") {
    el.className = "importcover";
    el.innerHTML = `<img class="cover" src="${escapeAttr(album.srcCoverUrl)}" alt="">`;
  } else {
    el.className = "importcover placeholder";
    el.innerHTML = `<span class="covertext">No art<br><small>click to choose</small></span>`;
  }
}

async function openArtPicker(album) {
  // Lazily search if we haven't yet (e.g. a source cover was present).
  if (!album.art.results) {
    const { ok, results } = await artSearch(albumArtistOf(album), albumTitleOf(album));
    album.art.results = ok || results.length ? results : null;   // null → retry next open
  }
  const results = album.art.results || [];
  const tiles = results.map((rr, i) => `
    <div class="art" data-pick="${i}"><img src="/api/art/thumb?url=${encodeURIComponent(rr.thumb || rr.url)}" loading="lazy">
      <div class="cap">${escapeHtml(rr.source_label || rr.source || "")} · ${rr.score ?? ""}</div></div>`).join("");
  openModal(`
    <h3>Cover art — ${escapeHtml(albumTitleOf(album) || "album")}</h3>
    <div class="grid">
      ${album.srcCoverUrl ? `<div class="art" data-src><img src="${escapeAttr(album.srcCoverUrl)}" onerror="this.closest('.art').style.display='none'"><div class="cap">Folder cover</div></div>` : ""}
      <div class="art" data-none><div class="coverph" style="aspect-ratio:1;display:flex;align-items:center;justify-content:center">No art</div><div class="cap">Placeholder</div></div>
      ${tiles || `<p class="muted">${album.art.results === null ? "Online search failed — close and reopen to retry." : "No online results."}</p>`}
    </div>
    <div class="row">
      <input type="file" accept="image/*" data-artfile hidden>
      <button class="btn" data-local>Choose local file…</button>
      <span class="muted" data-localstatus></span>
      <button class="btn" data-close>Close</button>
    </div>`,
    (box) => {
      box.querySelectorAll("[data-pick]").forEach(t => t.onclick = () => {
        const rr = results[+t.dataset.pick];
        album.art = { mode: "url", url: rr.url, thumb: rr.thumb || rr.url, results, state: "done" };
        paintCover(album); closeModal();
      });
      const src = box.querySelector("[data-src]");
      if (src) src.onclick = () => { album.art = { mode: "source", results, state: "found" }; paintCover(album); closeModal(); };
      box.querySelector("[data-none]").onclick = () => { album.art = { mode: "none", results, state: "done" }; paintCover(album); closeModal(); };
      const fileInput = box.querySelector("[data-artfile]");
      const status = box.querySelector("[data-localstatus]");
      box.querySelector("[data-local]").onclick = () => fileInput.click();
      fileInput.onchange = async () => {
        const file = fileInput.files[0];
        if (!file) return;
        status.textContent = "Uploading…";
        try {
          const path = await uploadLocalArt(file);
          album.art = { mode: "local", file: path, localUrl: URL.createObjectURL(file), results, state: "done" };
          paintCover(album); closeModal();
        } catch (e) {
          status.textContent = "";
          toast(e.message, true);
        }
      };
      box.querySelector("[data-close]").onclick = () => closeModal();
    });
}

// Upload a chosen local image to the server's import art stash; returns its path.
async function uploadLocalArt(file) {
  const r = await fetch("/api/import/art/upload", {
    method: "POST",
    headers: { "Content-Type": file.type || "image/jpeg" },
    body: file,
  });
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
  return (await r.json()).path;
}

function albumValid(host, album) {
  const sec = host.querySelector(`.albumsection[data-idx="${album.idx}"]`);
  if (album.skipped) {
    sec.querySelectorAll("input.needs").forEach(inp => inp.classList.remove("needs"));
    return true;
  }
  let ok = true;
  REQUIRED_ALBUM.forEach(a => {
    const inp = sec.querySelector(`[data-a="${a}"]`);
    const empty = !inp.value.trim();
    inp.classList.toggle("needs", empty);
    if (empty) ok = false;
  });
  sec.querySelectorAll('input[data-f="title"]').forEach(inp => {
    const empty = !inp.value.trim();
    inp.classList.toggle("needs", empty);
    if (empty) ok = false;
  });
  return ok;
}

function collectEntries(host, albums) {
  const out = [];
  for (const album of albums) {
    const sec = host.querySelector(`.albumsection[data-idx="${album.idx}"]`);
    const alb = {};
    sec.querySelectorAll(".albummeta input[data-a]").forEach(i => alb[i.dataset.a] = i.value);
    // mode "auto" (still searching / search failed) sends no override, so the
    // import's own chain (embedded → folder → online → blank) decides.
    const art = album.art.mode === "url" ? { art_url: album.art.url, art_thumb: album.art.thumb }
              : album.art.mode === "local" ? { art_file: album.art.file }
              : album.art.mode === "none" ? { art_none: true } : {};
    sec.querySelectorAll("tr[data-i]").forEach(tr => {
      const row = {
        i: Number(tr.dataset.i),
        album: alb.album, albumartist: alb.albumartist, year: alb.year, genre: alb.genre,
        conflict: album.hasConflict ? album.conflict : undefined,
        skip: album.skipped,
        ...(album.hasLossless ? { profile: album.profile } : {}),
        ...art,
      };
      tr.querySelectorAll("input[data-f]").forEach(inp => row[inp.dataset.f] = inp.value);
      out.push(row);
    });
  }
  return out;
}
