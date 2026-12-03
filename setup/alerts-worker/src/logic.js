// Pure logic for bebop-alerts: request checks, the filters that turn raw events into
// one clean alert, site up/down state, and dedupe. No I/O here; src/index.js does it.

export const SOURCES = ["github", "cloudflare", "supabase", "test"];
export const SEVERITIES = ["cost", "broken", "info"];
export const DEDUPE_S = 6 * 3600;      // same id forwarded at most once per 6 hours
export const FAILS_TO_ALERT = 2;       // a site alerts only after 2 failed checks in a row

// The live sites the cron checks. Add a host here and deploy (README.md).
export const SITES = [
  "authorelliecalloway.com",
  "authortessacross.com",
  "rmpeacockwriter.com",
  "flight7publishing.com",
  "swimtrack.ai",
  "attainprep.com",
  "app.attainprep.com",
  "ultimateportugal.com",
  "arismanagement.com",
  "booksthatmademe.com",
];

const LIMITS = { source: 20, kind: 60, target: 120, severity: 10, title: 200, detail: 500, url: 500, id: 200 };

const clip = (v, n) => {
  const s = (v === undefined || v === null ? "" : String(v)).replace(/\s+/g, " ").trim();
  return s.length > n ? s.slice(0, n - 1) + "…" : s;
};

// The one payload shape T3 receives: exactly these 8 string keys, in this order.
// Returns null when a required value is missing or not allowed.
export function makeAlert(a) {
  const out = {};
  for (const k of Object.keys(LIMITS)) out[k] = clip(a?.[k], LIMITS[k]);
  if (!SOURCES.includes(out.source) || !SEVERITIES.includes(out.severity)) return null;
  if (!out.kind || !out.target || !out.title || !out.id) return null;
  if (out.url && !/^https:\/\//.test(out.url)) out.url = "";
  return out;
}

// Constant-time string compare (both sides are short secrets or hex digests).
export function sameSecret(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || !a || !b) return false;
  const x = new TextEncoder().encode(a), y = new TextEncoder().encode(b);
  let diff = x.length ^ y.length;
  for (let i = 0; i < Math.max(x.length, y.length); i++) diff |= (x[i] ?? 0) ^ (y[i] ?? 0);
  return diff === 0;
}

export function bearerOk(header, secret) {
  const s = (secret || "").trim();
  if (!s || typeof header !== "string") return false;
  const m = /^Bearer (.+)$/.exec(header.trim());
  return Boolean(m) && sameSecret(m[1], s);
}

async function hmacHex(secret, body) {
  const key = await crypto.subtle.importKey("raw", new TextEncoder().encode(secret),
    { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const sig = await crypto.subtle.sign("HMAC", key, typeof body === "string" ? new TextEncoder().encode(body) : body);
  return [...new Uint8Array(sig)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

// GitHub signs the raw body: X-Hub-Signature-256: sha256=<hex HMAC>.
export async function githubSignatureOk(secret, rawBody, header) {
  const s = (secret || "").trim();
  if (!s || typeof header !== "string" || !header.startsWith("sha256=")) return false;
  return sameSecret(header.slice(7), await hmacHex(s, rawBody));
}

// Only a finished workflow run that failed or timed out becomes an alert.
export function githubAlert(event, p) {
  if (event !== "workflow_run" || p?.action !== "completed") return null;
  const run = p.workflow_run || {};
  if (!["failure", "timed_out"].includes(run.conclusion)) return null;
  const repo = p.repository?.full_name || run.repository?.full_name || "";
  const attempt = run.run_attempt || 1;
  return makeAlert({
    source: "github",
    kind: "workflow_failed",
    target: repo,
    severity: "broken",
    title: `${run.name || "workflow"} ${run.conclusion === "timed_out" ? "timed out" : "failed"} on ${run.head_branch || "?"}`,
    detail: `${repo}: run ${run.run_number ?? run.id} (attempt ${attempt}), event ${run.event || "?"}, commit ${(run.head_sha || "").slice(0, 7)}`,
    url: run.html_url,
    id: `github:${repo}:${run.id}:${attempt}`,
  });
}

// A Cloudflare notification. Cloudflare sends a test message when a destination is
// made or tested; that is answered and not forwarded.
export function cloudflareAlert(p) {
  if (!p || typeof p !== "object") return null;
  const type = String(p.alert_type || "");
  if (!type || /test message|configured properly/i.test(String(p.text || ""))) return null;
  const data = p.data && typeof p.data === "object" ? p.data : {};
  const severity = /billing|usage|budget|spend|cost/i.test(type) ? "cost"
    : /fail|error|down|unhealthy|incident|outage/i.test(type + " " + (p.name || "")) ? "broken" : "info";
  const target = data.worker_name || data.script_name || data.project_name || data.zone_name
    || p.policy_name || "cloudflare";
  const ref = data.build_uuid || data.build_id || data.id || p.ts || "";
  return makeAlert({
    source: "cloudflare",
    kind: type,
    target,
    severity,
    title: p.name || type,
    detail: p.text,
    url: data.url || data.build_url || data.dashboard_url || "https://dash.cloudflare.com/",
    id: `cloudflare:${type}:${target}:${ref}`,
  });
}

// POST /ingest from Rex's own machines (the VM Supabase check). Only these sources.
export function ingestAlert(body) {
  if (!body || typeof body !== "object") return null;
  if (!["supabase", "test"].includes(body.source)) return null;
  return makeAlert(body);
}

// Site state machine. state: { fails, announced: "up"|"down", since, last }
// Returns the next state (before any send) and the alert to send, if any.
// The caller marks the alert announced only after T3 took it (see markAnnounced).
export function siteStep(prev, host, result, nowS) {
  const s = { fails: 0, announced: "up", since: 0, ...(prev || {}) };
  s.last = { ok: result.ok, status: result.status, ts: nowS };
  if (result.ok) {
    s.fails = 0;
    if (s.announced === "down") {
      return { state: s, alert: makeAlert({
        source: "cloudflare", kind: "site_recovered", target: host, severity: "info",
        title: `${host} is back up`,
        detail: `${host} answers again (HTTP ${result.status}) after being down since ${new Date(s.since * 1000).toISOString()}`,
        url: `https://${host}/`, id: `site:${host}:up:${s.since}`,
      }), to: "up" };
    }
    s.since = 0;
    return { state: s, alert: null };
  }
  s.fails += 1;
  if (s.fails === 1) s.since = nowS;
  if (s.fails >= FAILS_TO_ALERT && s.announced !== "down") {
    return { state: s, alert: makeAlert({
      source: "cloudflare", kind: "site_down", target: host, severity: "broken",
      title: `${host} is down`,
      detail: `${host}: ${s.fails} failed checks in a row (${result.status ? "HTTP " + result.status : result.error || "no answer"})`,
      url: `https://${host}/`, id: `site:${host}:down:${s.since}`,
    }), to: "down" };
  }
  return { state: s, alert: null };
}

export function markAnnounced(state, to) {
  const s = { ...state, announced: to };
  if (to === "up") s.since = 0;
  return s;
}

// A site answers if the final response (after redirects) is below 400.
export function judgeResponse(status) {
  return status >= 200 && status < 400;
}

// Dedupe store: { id: { ts, state: "queued" } }. An id is marked when its alert enters
// the outbox; the same id is not queued again for DEDUPE_S. Older entry formats count
// as free.
export function claimState(entry, nowS) {
  if (!entry || typeof entry !== "object") return "free";
  if (["queued", "sent"].includes(entry.state) && nowS - entry.ts < DEDUPE_S) return "queued";
  return "free";
}

export function pruneSeen(seen, nowS) {
  const out = {};
  for (const [id, e] of Object.entries(seen || {})) if (claimState(e, nowS) !== "free") out[id] = e;
  return out;
}

// Outbox: T3 is reachable only on Rex's tailnet, so the Worker never pushes to it. Alerts
// wait here until the VM pull job (pull.py, every minute) fetches them with GET /outbox,
// delivers them to T3 and confirms with POST /ack. Dropped after OUTBOX_S, which matches
// the T3 task's 12-hour delivery age limit, or when more than OUTBOX_MAX wait.
export const OUTBOX_S = 12 * 3600;
export const OUTBOX_MAX = 100;
export const PULL_MAX = 20;            // alerts per GET /outbox

export function outboxAdd(outbox, alert, nowS) {
  const list = (outbox || []).filter((e) => e.alert.id !== alert.id);
  list.push({ ts: nowS, alert });
  return list.slice(-OUTBOX_MAX);
}

export function outboxLive(outbox, nowS) {
  return (outbox || []).filter((e) => nowS - e.ts < OUTBOX_S);
}

// The oldest live alerts first, as the plain 8-key alerts.
export function outboxPeek(outbox, nowS, n = PULL_MAX) {
  return outboxLive(outbox, nowS).slice(0, n).map((e) => e.alert);
}

// POST /ack body: { ids: [...] } (delivered) and optional { rejected: [...] } (T3 said
// 4xx: it will never pass). Both leave the outbox. Returns null for a bad body.
export function parseAck(body) {
  if (!body || typeof body !== "object") return null;
  const clean = (v) => (Array.isArray(v) ? v.filter((x) => typeof x === "string" && x.length <= 200) : null);
  const ids = clean(body.ids ?? []), rejected = clean(body.rejected ?? []);
  if (!ids || !rejected || ids.length + rejected.length === 0 || ids.length + rejected.length > 100) return null;
  return { ids, rejected };
}

export function outboxAck(outbox, ids) {
  const set = new Set(ids);
  return (outbox || []).filter((e) => !set.has(e.alert.id));
}

// Routes. Returns { kind } or null (404).
export function route(method, path) {
  if (method === "POST" && path === "/github") return { kind: "github" };
  if (method === "POST" && path === "/cloudflare") return { kind: "cloudflare" };
  if (method === "POST" && path === "/ingest") return { kind: "ingest" };
  if (method === "GET" && path === "/status") return { kind: "status" };
  if (method === "GET" && path === "/outbox") return { kind: "outbox" };
  if (method === "POST" && path === "/ack") return { kind: "ack" };
  return null;
}
