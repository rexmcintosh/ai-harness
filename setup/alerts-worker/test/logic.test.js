import { test } from "node:test";
import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import {
  DEDUPE_S, SITES, bearerOk, cloudflareAlert, githubAlert, githubSignatureOk, ingestAlert,
  OUTBOX_MAX, OUTBOX_S, PULL_MAX, claimState, judgeResponse, outboxAck, outboxAdd, outboxLive, outboxPeek, parseAck, makeAlert, markAnnounced, pruneSeen, route, sameSecret, siteStep,
} from "../src/logic.js";

const KEYS = ["source", "kind", "target", "severity", "title", "detail", "url", "id"];
const T0 = 1_800_000_000;
const SECRET = "a".repeat(64);

function assertShape(a) {
  assert.deepEqual(Object.keys(a), KEYS);
  for (const k of KEYS) assert.equal(typeof a[k], "string", k);
}

const run = (over = {}) => ({
  action: "completed",
  repository: { full_name: "rexmcintosh/swimtrack-website" },
  workflow_run: {
    id: 123, run_number: 45, run_attempt: 1, name: "CI", head_branch: "main",
    event: "push", head_sha: "abcdef1234567", conclusion: "failure",
    html_url: "https://github.com/rexmcintosh/swimtrack-website/actions/runs/123", ...over,
  },
});

// --- GitHub signature -------------------------------------------------------
test("github signature: correct HMAC passes, anything else fails", async () => {
  const body = JSON.stringify(run());
  const sig = "sha256=" + createHmac("sha256", SECRET).update(body).digest("hex");
  assert.equal(await githubSignatureOk(SECRET, body, sig), true);
  assert.equal(await githubSignatureOk(SECRET + "\n", body, sig), true);   // trimmed secret
  assert.equal(await githubSignatureOk(SECRET, body + " ", sig), false);   // body changed
  assert.equal(await githubSignatureOk("b".repeat(64), body, sig), false); // wrong secret
  assert.equal(await githubSignatureOk(SECRET, body, sig.replace("sha256=", "sha1=")), false);
  assert.equal(await githubSignatureOk(SECRET, body, null), false);
  assert.equal(await githubSignatureOk("", body, sig), false);              // no secret set
});

// --- GitHub filter -----------------------------------------------------------
test("github filter: only completed workflow_run with failure or timed_out", () => {
  const a = githubAlert("workflow_run", run());
  assertShape(a);
  assert.equal(a.source, "github");
  assert.equal(a.severity, "broken");
  assert.equal(a.target, "rexmcintosh/swimtrack-website");
  assert.equal(a.title, "CI failed on main");
  assert.equal(a.id, "github:rexmcintosh/swimtrack-website:123:1");
  assert.equal(a.url, "https://github.com/rexmcintosh/swimtrack-website/actions/runs/123");
  assert.equal(githubAlert("workflow_run", run({ conclusion: "timed_out" })).title, "CI timed out on main");
  for (const c of ["success", "cancelled", "skipped", "neutral", null])
    assert.equal(githubAlert("workflow_run", run({ conclusion: c })), null, String(c));
  assert.equal(githubAlert("workflow_run", { ...run(), action: "requested" }), null);
  assert.equal(githubAlert("workflow_run", { ...run(), action: "in_progress" }), null);
  assert.equal(githubAlert("ping", { zen: "hi" }), null);
  assert.equal(githubAlert("push", run()), null);
});

test("github: a re-run attempt gets its own id", () => {
  assert.equal(githubAlert("workflow_run", run({ run_attempt: 2 })).id,
    "github:rexmcintosh/swimtrack-website:123:2");
});

// --- Payload shape -------------------------------------------------------------
test("makeAlert: exactly 8 string keys, clipped, unknown keys dropped", () => {
  const a = makeAlert({ source: "test", kind: "k", target: "t", severity: "info", title: "x".repeat(500),
    detail: "line1\nline2", id: "1", extra: "dropped", url: undefined });
  assertShape(a);
  assert.equal(a.title.length, 200);
  assert.equal(a.detail, "line1 line2");
  assert.equal(a.url, "");
});

test("makeAlert: refuses bad source, severity or missing fields; drops non-https url", () => {
  const ok = { source: "test", kind: "k", target: "t", severity: "info", title: "x", id: "1" };
  assert.ok(makeAlert(ok));
  assert.equal(makeAlert({ ...ok, source: "evil" }), null);
  assert.equal(makeAlert({ ...ok, severity: "critical" }), null);
  for (const k of ["kind", "target", "title", "id"]) assert.equal(makeAlert({ ...ok, [k]: "" }), null, k);
  assert.equal(makeAlert({ ...ok, url: "javascript:alert(1)" }).url, "");
  assert.equal(makeAlert({ ...ok, url: "https://x.y/" }).url, "https://x.y/");
});

// --- Ingest ------------------------------------------------------------------
test("ingest: only supabase and test sources", () => {
  const body = { source: "supabase", kind: "project_unhealthy", target: "SwimTrack", severity: "broken",
    title: "t", detail: "d", url: "https://supabase.com/dashboard/project/x", id: "supabase:x" };
  assertShape(ingestAlert(body));
  assert.ok(ingestAlert({ ...body, source: "test" }));
  assert.equal(ingestAlert({ ...body, source: "github" }), null);
  assert.equal(ingestAlert({ ...body, source: "cloudflare" }), null);
  assert.equal(ingestAlert(null), null);
  assert.equal(ingestAlert("text"), null);
});

// --- Bearer and secrets ------------------------------------------------------
test("bearer: exact secret only", () => {
  assert.equal(bearerOk(`Bearer ${SECRET}`, SECRET), true);
  assert.equal(bearerOk(`Bearer ${SECRET}`, SECRET + "\n"), true);
  assert.equal(bearerOk(`Bearer ${SECRET}x`, SECRET), false);
  assert.equal(bearerOk(`bearer ${SECRET}`, SECRET), false);
  assert.equal(bearerOk(null, SECRET), false);
  assert.equal(bearerOk("Bearer ", ""), false);
  assert.equal(bearerOk(`Bearer ${SECRET}`, undefined), false);
  assert.equal(sameSecret("abc", "abd"), false);
  assert.equal(sameSecret("", ""), false);
});

// --- Cloudflare --------------------------------------------------------------
test("cloudflare: test message is not forwarded", () => {
  assert.equal(cloudflareAlert({ text: "Hello World! This is a test message sent from https://cloudflare.com. If you can see this, your webhook is configured properly." }), null);
  assert.equal(cloudflareAlert(null), null);
  assert.equal(cloudflareAlert({ text: "no type" }), null);
});

test("cloudflare: build failure maps to broken, billing to cost", () => {
  const a = cloudflareAlert({ name: "Workers Builds failed", text: "Build failed for swimtrack-website",
    alert_type: "workers_build_failure", ts: 1, data: { worker_name: "swimtrack-website", build_uuid: "u1" } });
  assertShape(a);
  assert.equal(a.severity, "broken");
  assert.equal(a.target, "swimtrack-website");
  assert.equal(a.id, "cloudflare:workers_build_failure:swimtrack-website:u1");
  assert.equal(cloudflareAlert({ name: "Usage", alert_type: "billing_usage_alert", text: "x" }).severity, "cost");
  assert.equal(cloudflareAlert({ name: "Note", alert_type: "maintenance_event", text: "x" }).severity, "info");
});

// --- Sites -------------------------------------------------------------------
test("sites: one failure is quiet, two in a row alert broken, recovery alerts info", () => {
  const h = "swimtrack.ai";
  let r = siteStep(undefined, h, { ok: true, status: 200 }, T0);
  assert.equal(r.alert, null);
  r = siteStep(r.state, h, { ok: false, status: 502 }, T0 + 300);
  assert.equal(r.alert, null);                                       // first failure: quiet
  r = siteStep(r.state, h, { ok: false, status: 502 }, T0 + 600);
  assertShape(r.alert);
  assert.equal(r.alert.severity, "broken");
  assert.equal(r.alert.kind, "site_down");
  assert.equal(r.alert.id, `site:${h}:down:${T0 + 300}`);
  let s = markAnnounced(r.state, r.to);
  r = siteStep(s, h, { ok: false, status: 0, error: "timeout" }, T0 + 900);
  assert.equal(r.alert, null);                                       // no repeat while down
  r = siteStep(r.state, h, { ok: true, status: 200 }, T0 + 1200);
  assert.equal(r.alert.severity, "info");
  assert.equal(r.alert.kind, "site_recovered");
  assert.equal(r.alert.id, `site:${h}:up:${T0 + 300}`);
  s = markAnnounced(r.state, r.to);
  assert.equal(s.announced, "up");
  assert.equal(siteStep(s, h, { ok: true, status: 200 }, T0 + 1500).alert, null);
});

test("sites: a single blip that recovers never alerts", () => {
  const h = "attainprep.com";
  let r = siteStep(undefined, h, { ok: false, status: 503 }, T0);
  r = siteStep(r.state, h, { ok: true, status: 200 }, T0 + 300);
  assert.equal(r.alert, null);
  r = siteStep(r.state, h, { ok: false, status: 503 }, T0 + 600);
  assert.equal(r.alert, null);
});

test("sites: an unsent down alert is retried next tick with the same id", () => {
  const h = "authortessacross.com";
  let r = siteStep(undefined, h, { ok: false, status: 500 }, T0);
  r = siteStep(r.state, h, { ok: false, status: 500 }, T0 + 300);
  const id = r.alert.id;
  r = siteStep(r.state, h, { ok: false, status: 500 }, T0 + 600);    // not marked: send failed
  assert.equal(r.alert.id, id);
});

test("sites: recovery before the down alert was sent is quiet", () => {
  const h = "authortessacross.com";
  let r = siteStep(undefined, h, { ok: false, status: 500 }, T0);
  r = siteStep(r.state, h, { ok: false, status: 500 }, T0 + 300);   // alert built, never sent
  r = siteStep(r.state, h, { ok: true, status: 200 }, T0 + 600);
  assert.equal(r.alert, null);
});

test("judgeResponse: final status under 400 is up", () => {
  assert.equal(judgeResponse(200), true);
  assert.equal(judgeResponse(301), true);
  assert.equal(judgeResponse(404), false);
  assert.equal(judgeResponse(503), false);
  assert.equal(judgeResponse(0), false);
});

test("SITES has no duplicates and no scheme", () => {
  assert.equal(new Set(SITES).size, SITES.length);
  for (const s of SITES) assert.doesNotMatch(s, /^https?:|\//);
});

// --- Dedupe ------------------------------------------------------------------
test("dedupe: a queued id is blocked for 6 hours", () => {
  const seen = { a: { ts: T0, state: "queued" } };
  assert.equal(claimState(seen.a, T0 + 60), "queued");
  assert.equal(claimState(seen.a, T0 + DEDUPE_S - 1), "queued");
  assert.equal(claimState(seen.a, T0 + DEDUPE_S), "free");
  assert.equal(claimState(seen.b, T0), "free");
  assert.equal(claimState(T0, T0), "free");                         // old number format
  assert.equal(claimState({ ts: T0, state: "pending" }, T0), "free"); // old pending claim
  assert.deepEqual(pruneSeen({ a: { ts: T0, state: "queued" }, b: { ts: T0 + 100, state: "queued" } },
    T0 + DEDUPE_S + 50), { b: { ts: T0 + 100, state: "queued" } });
});

test("outbox: peek gives the oldest live alerts as plain alerts, capped", () => {
  let o = [];
  for (let i = 0; i < PULL_MAX + 5; i++) o = outboxAdd(o, { id: String(i) }, T0 + i);
  const p = outboxPeek(o, T0 + 100);
  assert.equal(p.length, PULL_MAX);
  assert.deepEqual(p[0], { id: "0" });
  assert.equal(outboxPeek(o, T0 + OUTBOX_S + 2)[0].id, "3");   // 0, 1 and 2 expired
});

test("outbox: ack removes delivered and rejected ids only", () => {
  let o = [];
  for (const id of ["a", "b", "c"]) o = outboxAdd(o, { id }, T0);
  assert.deepEqual(outboxAck(o, ["a", "c", "zzz"]).map((e) => e.alert.id), ["b"]);
});

test("ack body: lists of short strings, 1 to 100 ids", () => {
  assert.deepEqual(parseAck({ ids: ["a"] }), { ids: ["a"], rejected: [] });
  assert.deepEqual(parseAck({ rejected: ["b"] }), { ids: [], rejected: ["b"] });
  assert.deepEqual(parseAck({ ids: ["a", 5, "x".repeat(201)] }), { ids: ["a"], rejected: [] });
  assert.equal(parseAck({ ids: [] }), null);
  assert.equal(parseAck({ ids: "a" }), null);
  assert.equal(parseAck(null), null);
  assert.equal(parseAck({ ids: Array.from({ length: 101 }, (_, i) => String(i)) }), null);
});

test("outbox: one entry per id, newest kept, expires after 12 hours, bounded", () => {
  const a = { id: "x" }, b = { id: "y" };
  let o = outboxAdd([], a, T0);
  o = outboxAdd(o, b, T0 + 10);
  o = outboxAdd(o, a, T0 + 20);                                    // same id replaces
  assert.deepEqual(o.map((e) => [e.alert.id, e.ts]), [["y", T0 + 10], ["x", T0 + 20]]);
  assert.deepEqual(outboxLive(o, T0 + 10 + OUTBOX_S).map((e) => e.alert.id), ["x"]);
  let big = [];
  for (let i = 0; i < OUTBOX_MAX + 5; i++) big = outboxAdd(big, { id: String(i) }, T0 + i);
  assert.equal(big.length, OUTBOX_MAX);
  assert.equal(big[0].alert.id, "5");
});

// --- Routes ------------------------------------------------------------------
test("routes", () => {
  assert.deepEqual(route("POST", "/github"), { kind: "github" });
  assert.deepEqual(route("POST", "/cloudflare"), { kind: "cloudflare" });
  assert.deepEqual(route("POST", "/ingest"), { kind: "ingest" });
  assert.deepEqual(route("GET", "/status"), { kind: "status" });
  assert.equal(route("GET", "/github"), null);
  assert.equal(route("POST", "/status"), null);
  assert.deepEqual(route("GET", "/outbox"), { kind: "outbox" });
  assert.deepEqual(route("POST", "/ack"), { kind: "ack" });
  assert.equal(route("POST", "/outbox"), null);
  assert.equal(route("GET", "/ack"), null);
  assert.equal(route("GET", "/"), null);
});
