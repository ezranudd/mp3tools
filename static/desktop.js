// Desktop (native-window) shell: whether the SPA is running inside pywebview, and
// the native dialogs it can reach there. In a browser this stays false and every
// web path — drag-and-drop uploads, the root given on the command line — behaves
// exactly as before.
import { jget, jpost } from "./util.js";

let DESKTOP = false;

export function isDesktop() { return DESKTOP; }
export function setDesktop(on) { DESKTOP = !!on; }

// Open a native folder chooser; "" when the user cancels.
// Deliberately a bare fetch rather than jpost: util.js times requests out at 8s,
// and a dialog stays open for as long as the user takes to find their music.
// Aborting wouldn't close the dialog anyway — it would just lose the answer.
export async function pickFolder(directory = "") {
  const r = await fetch("/api/desktop/pick", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    credentials: "same-origin",
    body: JSON.stringify({ kind: "folder", directory }),
  });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail || r.statusText);
  return data.path || "";
}

// Repoint the server at another library (and remember it for next launch).
export function openLibrary(path) {
  return jpost("/api/desktop/root", { path });
}

export function recentLibraries() {
  return jget("/api/desktop/recent");
}
