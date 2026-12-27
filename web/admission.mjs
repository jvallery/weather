// SPDX-License-Identifier: MIT
/**
 * Slots for pages that read the API. A pod renders `total` at once and at most `history` of the
 * expensive station history. One visitor holds at most `perClient` of them, `historyPerClient` for
 * history, so slow requests from one address always leave a slot for the others.
 * A request without a client address (an in-cluster probe) counts only against the totals.
 */
export function createAdmission({ total = 4, history = 3, perClient = 3, historyPerClient = 2 } = {}) {
  let active = 0, activeHistory = 0;
  const clients = new Map();
  /** Takes a slot: `{ release }`, or `{ refused }` with the reason. */
  return function admit(client, isHistory) {
    const held = (client && clients.get(client)) || { all: 0, history: 0 };
    if (client && (held.all >= perClient || (isHistory && held.history >= historyPerClient))) return { refused: "client_limit" };
    if (active >= total || (isHistory && activeHistory >= history)) return { refused: "overloaded" };
    const step = isHistory ? 1 : 0;
    active += 1; activeHistory += step;
    if (client) { held.all += 1; held.history += step; clients.set(client, held); }
    let released = false;
    return { release() {
      if (released) return;
      released = true; active -= 1; activeHistory -= step;
      if (client) { held.all -= 1; held.history -= step; if (held.all === 0) clients.delete(client); }
    } };
  };
}

// React Router uses .data and /_.data for client navigation.
function documentPath(path) {
  if (path === "/_root.data") return "/";
  return path.toLowerCase().replace(/(?:\/_)?\.data$/, "").replace(/\/+$/, "") + "/";
}
export function isHistory(path) {
  return documentPath(path) === "/weather/history/";
}
export function routeName(path) {
  if (path.startsWith("/assets/") || path.startsWith("/fonts/")) return "assets";
  if (path === "/healthz" || path === "/readyz") return path;
  path = documentPath(path);
  if (/^\/day\/\d{4}-\d\d-\d\d\/?$/.test(path)) return "/day/:date/";
  if (/^\/timelapses\/[^/]+\/[^/]+\/[^/]+\/?$/.test(path)) return "/timelapses/:camera/:date/:segment/";
  if (/^\/archive\/\d{4}\/\d\d\/?$/.test(path)) return "/archive/:year/:month/";
  return ["/", "/about/", "/archive/", "/weather/history/", "/weather/almanac/", "/events/", "/search/", "/embed/weather/", "/editor/", "/stills/"].includes(path) ? path : "/other";
}
