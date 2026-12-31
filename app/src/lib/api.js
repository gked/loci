const BASE = "/api";

const TOKEN_HEADER = "X-Loci-Token";
const TOKEN_STORAGE_KEY = "loci_api_token";

// The token proves a request came from this app rather than from some other
// page the user has open. Sending it as a custom header (rather than a query
// param) is deliberate — custom headers force a CORS preflight, so the browser
// enforces the server's origin allowlist before the request is ever sent.
//
// Three sources, in order of how much they can be trusted to be current:
//
//   1. A meta tag, when the API served this page itself (an installed Loci,
//      where the bundle ships inside the wheel). The server stamps in its own
//      token as it serves index.html, so this is right by construction — and
//      it is why the token is not baked into the bundle at build time, where
//      it would be whatever the machine that ran the build happened to have.
//   2. localStorage, for a frontend hosted somewhere the server cannot reach.
//      The user pastes the token in once.
//   3. The build-time value vite injects from config.yml, which is what makes
//      `make dev` work with no setup.
export function getApiToken() {
  try {
    const meta = document?.querySelector('meta[name="loci-token"]');
    const injected = meta?.getAttribute("content");
    if (injected) return injected;
  } catch {
    // No DOM (unit tests run this module under node).
  }

  try {
    if (typeof localStorage !== "undefined") {
      const stored = localStorage.getItem(TOKEN_STORAGE_KEY);
      if (stored) return stored;
    }
  } catch {
    // localStorage throws in some sandboxed/private-browsing contexts.
  }
  return import.meta.env?.VITE_LOCI_TOKEN || "";
}

export function setApiToken(token) {
  localStorage.setItem(TOKEN_STORAGE_KEY, token);
}

async function request(path) {
  const res = await fetch(BASE + path);
  if (!res.ok) throw new Error(`${res.status} ${res.statusText} — ${path}`);
  return res.json();
}

function qs(params) {
  const p = Object.entries(params)
    .filter(([, v]) => v != null && v !== "")
    .map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(v)}`);
  return p.length ? "?" + p.join("&") : "";
}

export function getNodes(params = {}) {
  return request(`/nodes${qs(params)}`);
}

export function getNode(uid) {
  return request(`/nodes/${uid}`);
}

// The type vocabulary, from the vault's registry: [{name, extends, subtypes: [...]}, …]
// in ontology order; `extends` names the canonical parent of a user-defined type
// and is null for canonical ones. Drives the top type bar and the rail's groups.
export function getTypes() {
  return request("/types");
}

export function getNodeNeighbors(uid) {
  return request(`/nodes/${uid}/neighbors`);
}

export function getRecentNodes(params = {}) {
  return request(`/nodes/recent${qs(params)}`);
}

export function searchNodes(q, state) {
  return request(`/search${qs({ q, state })}`);
}

export function getGraph() {
  return request("/graph");
}

export function getHealth() {
  return request("/health");
}

export async function openLocalPath(path, fetchImpl = fetch) {
  const url = `${BASE}/open-local${qs({ path })}`;
  const res = await fetchImpl(url, {
    method: "POST",
    headers: { [TOKEN_HEADER]: getApiToken() },
  });
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      const body = await res.json();
      detail = body.detail || detail;
    } catch {
      // Keep the HTTP status when the response has no JSON error body.
    }
    throw new Error(detail);
  }
  return res.json();
}

// What an undo would undo: {undoable, subject, commit, files} or {undoable: false, reason}.
export function getLastChange() {
  return request("/history/last");
}

// `commit` is the hash getLastChange showed, so the server undoes that change
// and refuses when a newer one has landed since.
export async function undoLastChange(commit, fetchImpl = fetch) {
  const query = commit ? `?commit=${encodeURIComponent(commit)}` : "";
  const res = await fetchImpl(`${BASE}/undo${query}`, {
    method: "POST",
    headers: { [TOKEN_HEADER]: getApiToken() },
  });
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      detail = (await res.json()).detail || detail;
    } catch {
      // Keep the HTTP status when the response has no JSON error body.
    }
    throw new Error(detail);
  }
  return res.json();
}

// The "(conflicted copy …)" notes a sync tool left in the vault, each with what
// merging it does: [{copy, original, kind, clashes?, text?, new_name?}].
export function getConflicts() {
  return request("/conflicts");
}

// Merge one copy into its note. `choices` is "a" (the kept file) or "b" (the
// copy) for each clash getConflicts listed, in order.
export async function resolveConflict(file, choices = [], token = null, fetchImpl = fetch) {
  const res = await fetchImpl(`${BASE}/conflicts/resolve`, {
    method: "POST",
    headers: { [TOKEN_HEADER]: getApiToken(), "Content-Type": "application/json" },
    body: JSON.stringify({ file, choices, token }),
  });
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      detail = (await res.json()).detail || detail;
    } catch {
      // Keep the HTTP status when the response has no JSON error body.
    }
    throw new Error(detail);
  }
  return res.json();
}

// {overridden: true, commit, date} when the newest change to the node is an edit
// that won over a delete on another computer, else {overridden: false}.
export function getOverriddenDelete(uid) {
  return request(`/nodes/${encodeURIComponent(uid)}/overridden-delete`);
}

// Delete the node again. The server refuses (409) unless the node is in that state.
export async function deleteAgain(uid, fetchImpl = fetch) {
  const res = await fetchImpl(`${BASE}/nodes/${encodeURIComponent(uid)}/delete-again`, {
    method: "POST",
    headers: { [TOKEN_HEADER]: getApiToken() },
  });
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      detail = (await res.json()).detail || detail;
    } catch {
      // Keep the HTTP status when the response has no JSON error body.
    }
    throw new Error(detail);
  }
  return res.json();
}

// The open review questions: {entries, total, offset, limit, next_offset}. Each
// entry: {kind, reason, added, target, notes, answers}. Paged by offset/limit.
export function getReview(params = {}) {
  return request(`/review${qs(params)}`);
}

// Apply one answer to one review question on every note carrying it, as a
// single commit. `body` is the entry's kind/reason/target plus `note_uids` (the
// full uid list), `answer` and any free-form `extra`. One call answers the whole
// deduplicated entry — no per-note loop.
export async function applyReviewAnswer(body, fetchImpl = fetch) {
  const res = await fetchImpl(`${BASE}/review/answer`, {
    method: "POST",
    headers: { [TOKEN_HEADER]: getApiToken(), "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      detail = (await res.json()).detail || detail;
    } catch {
      // Keep the HTTP status when the response has no JSON error body.
    }
    throw new Error(detail);
  }
  return res.json();
}

// The setup checklist and effective save policy, from GET /api/setup-status:
// {vault: {set, path}, automatic_saving, ask_first, version, items: [...]}.
export function getSetupStatus() {
  return request("/setup-status");
}

// Describe a candidate vault directory via GET /api/vault-inspect, without
// writing anything: {exists, had_vault, empty}. Read-only, but it inspects an
// arbitrary local path, so it sends the token header like the write endpoints.
export async function inspectVault(path, fetchImpl = fetch) {
  const res = await fetchImpl(`${BASE}/vault-inspect${qs({ path })}`, {
    headers: { [TOKEN_HEADER]: getApiToken() },
  });
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      detail = (await res.json()).detail || detail;
    } catch {
      // Keep the HTTP status when the response has no JSON error body.
    }
    throw new Error(detail);
  }
  return res.json();
}

// Point Loci at a vault directory via POST /api/vault-root. The server creates
// or adopts the directory and returns {vault_root, created, configured_at}.
export async function setVaultRoot(path, fetchImpl = fetch) {
  const res = await fetchImpl(`${BASE}/vault-root`, {
    method: "POST",
    headers: { [TOKEN_HEADER]: getApiToken(), "Content-Type": "application/json" },
    body: JSON.stringify({ path }),
  });
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      detail = (await res.json()).detail || detail;
    } catch {
      // Keep the HTTP status when the response has no JSON error body.
    }
    throw new Error(detail);
  }
  return res.json();
}

export function getUpdateStatus() {
  return request(`/update`);
}

export async function setUpdateSettings(body, fetchImpl = fetch) {
  const res = await fetchImpl(`${BASE}/update`, {
    method: "POST",
    headers: { [TOKEN_HEADER]: getApiToken(), "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || res.statusText);
  return res.json();
}

// Write the save policy (automatic_saving + ask_first) via POST /api/behavior.
export async function updateBehavior(body, fetchImpl = fetch) {
  const res = await fetchImpl(`${BASE}/behavior`, {
    method: "POST",
    headers: { [TOKEN_HEADER]: getApiToken(), "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      detail = (await res.json()).detail || detail;
    } catch {
      // Keep the HTTP status when the response has no JSON error body.
    }
    throw new Error(detail);
  }
  return res.json();
}

// The "Test Loci" self-check: save a throwaway note, read it back, remove it.
// The backend guarantees the note is removed even when the read-back fails.
export async function testLoci(fetchImpl = fetch) {
  const res = await fetchImpl(`${BASE}/test`, {
    method: "POST",
    headers: { [TOKEN_HEADER]: getApiToken() },
  });
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      detail = (await res.json()).detail || detail;
    } catch {
      // Keep the HTTP status when the response has no JSON error body.
    }
    throw new Error(detail);
  }
  return res.json();
}
