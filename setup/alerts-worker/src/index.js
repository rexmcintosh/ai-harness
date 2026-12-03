// bebop-alerts: catches events from GitHub, Cloudflare and the VM, drops the noise,
// and queues one clean alert per event. T3 lives only on Rex's tailnet, which Cloudflare
// cannot reach, so the Worker never pushes: the VM pull job (pull.py, every minute)
// fetches the queue and posts each alert to the T3 task "Infra alerts -> Chief of Staff".
// State (dedupe, outbox, site up/down) lives in one Durable Object.
//
//   POST /github      GitHub webhook (X-Hub-Signature-256, secret GITHUB_WEBHOOK_SECRET)
//   POST /cloudflare  Cloudflare notification webhook (cf-webhook-auth = CF_WEBHOOK_SECRET)
//   POST /ingest      alerts from Rex's machines            (Bearer INGEST_SECRET)
//   GET  /outbox      alerts waiting for the VM pull job    (Bearer INGEST_SECRET)
//   POST /ack         {ids, rejected}: alerts the pull job finished (Bearer INGEST_SECRET)
//   GET  /status      JSON state                            (Bearer INGEST_SECRET)
//   cron */5          checks the live sites in SITES; drops expired outbox entries
import { DurableObject } from "cloudflare:workers";
import {
  SITES, bearerOk, claimState, cloudflareAlert, githubAlert, githubSignatureOk, ingestAlert,
  judgeResponse, markAnnounced, outboxAck, outboxAdd, outboxLive, outboxPeek, parseAck,
  pruneSeen, route, sameSecret, siteStep,
} from "./logic.js";

const json = (obj, status = 200) =>
  new Response(JSON.stringify(obj, null, 1), { status, headers: { "content-type": "application/json" } });
const text = (body, status) => new Response(body + "\n", { status });
const nowS = () => Math.floor(Date.now() / 1000);
const LOG_MAX = 50;

export class Hub extends DurableObject {
  async get(key, fallback) {
    return (await this.ctx.storage.get(key)) ?? fallback;
  }

  async note(entry) {
    const log = await this.get("log", []);
    log.push({ ts: nowS(), ...entry });
    await this.ctx.storage.put("log", log.slice(-LOG_MAX));
  }

  // Queue once per id per 6 hours. No network call happens in here, so the Durable
  // Object runs it as one step: two copies of one event cannot both get in.
  async queue(alert) {
    const t = nowS();
    const seen = pruneSeen(await this.get("seen", {}), t);
    if (claimState(seen[alert.id], t) !== "free") return { result: "duplicate" };
    const before = await this.get("outbox", []);
    const after = outboxAdd(before, alert, t);
    for (const e of before) if (!after.includes(e) && e.alert.id !== alert.id) {
      delete seen[e.alert.id];  // never delivered: let the same id be queued again
      await this.note({ id: e.alert.id, dropped: "outbox full" });
    }
    seen[alert.id] = { ts: t, state: "queued" };
    await this.ctx.storage.put("outbox", after);
    await this.ctx.storage.put("seen", seen);
    await this.note({ id: alert.id, severity: alert.severity, queued: true });
    return { result: "queued" };
  }

  async pull() {
    const t = nowS();
    await this.ctx.storage.put("lastPull", t);
    return { alerts: outboxPeek(await this.get("outbox", []), t) };
  }

  async ack({ ids, rejected }) {
    const outbox = await this.get("outbox", []);
    const known = new Set(outbox.map((e) => e.alert.id));
    await this.ctx.storage.put("outbox", outboxAck(outbox, [...ids, ...rejected]));
    for (const id of ids) if (known.has(id)) await this.note({ id, delivered: true });
    for (const id of rejected) if (known.has(id)) await this.note({ id, dropped: "T3 refused it" });
    await this.ctx.storage.put("lastAck", { ts: nowS(), delivered: ids.length, rejected: rejected.length });
    return { removed: [...ids, ...rejected].filter((id) => known.has(id)).length };
  }

  async expire() {
    const all = await this.get("outbox", []);
    const live = outboxLive(all, nowS());
    if (live.length === all.length) return;
    for (const e of all) if (!live.includes(e)) await this.note({ id: e.alert.id, dropped: "outbox 12 h limit" });
    await this.ctx.storage.put("outbox", live);
  }

  async checkSites() {
    const t = nowS();
    const results = await Promise.all(SITES.map(async (host) => {
      try {
        const r = await fetch(`https://${host}/`, {
          redirect: "follow",
          headers: { "user-agent": "bebop-alerts/1 (uptime check)" },
          signal: AbortSignal.timeout(15000),
        });
        return [host, { ok: judgeResponse(r.status), status: r.status }];
      } catch (e) {
        return [host, { ok: false, status: 0, error: e?.name === "TimeoutError" ? "timeout" : "no answer" }];
      }
    }));
    const sites = await this.get("sites", {});
    for (const [host, result] of results) {
      const step = siteStep(sites[host], host, result, t);
      sites[host] = step.state;
      if (step.alert) {
        await this.queue(step.alert);  // queued (or already queued): announced
        sites[host] = markAnnounced(step.state, step.to);
      }
    }
    await this.ctx.storage.put("sites", sites);
    await this.expire();
    await this.ctx.storage.put("lastCron", t);
  }

  async status() {
    return {
      now: nowS(),
      lastCron: await this.get("lastCron", null),
      lastPull: await this.get("lastPull", null),
      lastAck: await this.get("lastAck", null),
      sites: await this.get("sites", {}),
      seen: Object.keys(pruneSeen(await this.get("seen", {}), nowS())).length,
      outbox: (await this.get("outbox", [])).map((e) => ({ ts: e.ts, id: e.alert.id })),
      log: await this.get("log", []),
    };
  }
}

const hub = (env) => env.HUB.get(env.HUB.idFromName("main"));

// Map a queue result to an HTTP answer.
function answer(f) {
  return f.result === "queued" ? text("queued", 202) : text("duplicate", 200);
}

async function readJson(request) {
  try {
    return await request.json();
  } catch {
    return null;
  }
}

export default {
  async fetch(request, env) {
    const r = route(request.method, new URL(request.url).pathname);
    if (!r) return text("not found", 404);

    if (r.kind === "github") {
      const raw = await request.text();
      const ok = await githubSignatureOk(env.GITHUB_WEBHOOK_SECRET, raw,
        request.headers.get("x-hub-signature-256"));
      if (!ok) return text("bad signature", 401);
      let payload;
      try { payload = JSON.parse(raw); } catch { return text("bad json", 400); }
      const alert = githubAlert(request.headers.get("x-github-event"), payload);
      if (!alert) return new Response(null, { status: 204 });
      return answer(await hub(env).queue(alert));
    }

    if (r.kind === "cloudflare") {
      if (!sameSecret(request.headers.get("cf-webhook-auth") || "", (env.CF_WEBHOOK_SECRET || "").trim()))
        return text("bad secret", 401);
      const alert = cloudflareAlert(await readJson(request));
      if (!alert) return text("ok", 200);
      return answer(await hub(env).queue(alert));
    }

    if (!bearerOk(request.headers.get("authorization"), env.INGEST_SECRET)) return text("not found", 404);
    if (r.kind === "status") return json(await hub(env).status());
    if (r.kind === "outbox") return json(await hub(env).pull());
    if (r.kind === "ack") {
      const ack = parseAck(await readJson(request));
      if (!ack) return text("bad ack", 400);
      return json(await hub(env).ack(ack));
    }
    const alert = ingestAlert(await readJson(request));
    if (!alert) return text("bad alert", 400);
    return answer(await hub(env).queue(alert));
  },

  async scheduled(_event, env, ctx) {
    ctx.waitUntil(hub(env).checkSites());
  },
};
