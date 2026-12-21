// Посередник для кнопки «Оновити» на сайті «Вашингтон — Київ» (Cloudflare Workers).
// Відвідувач натискає кнопку → посередник запускає збір на GitHub своїм ключем.
// Ключ (секрет GITHUB_TOKEN) лежить лише тут і в код сайту не потрапляє.
//
// POST /run    — запустити збір (якщо він уже йде або щойно був — нового не запускає)
// GET  /status — чи йде збір зараз і яка версія даних остання
//
// Захист від зловживань: один збір за раз, пауза COOLDOWN_MIN після свіжого збору, не більше DAILY_MAX запусків за добу.

const REPO = "nsinko393-svg/washington-kyiv";
const WORKFLOW = "news.yml";
const DATA_BRANCH = "news-data";
const COOLDOWN_MIN = 10;
const DAILY_MAX = 40;
const ORIGINS = [/^https:\/\/[\w-]+\.github\.io$/, /^http:\/\/(localhost|127\.0\.0\.1)(:\d+)?$/];   // свій домен — додати сюди

const ACTIVE = new Set(["queued", "in_progress", "waiting", "pending", "requested"]);

export default {
  async fetch(request, env) {
    const origin = request.headers.get("Origin") || "";
    const cors = {
      "Access-Control-Allow-Origin": ORIGINS.some((rx) => rx.test(origin)) ? origin : "null",
      "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
      "Access-Control-Max-Age": "86400",
      "Vary": "Origin",
    };
    const reply = (body, status = 200) =>
      new Response(JSON.stringify(body), { status, headers: { ...cors, "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" } });

    if (request.method === "OPTIONS") return new Response(null, { status: 204, headers: cors });
    const path = new URL(request.url).pathname;
    if (!env.GITHUB_TOKEN) return reply({ state: "error", reason: "no_token" }, 500);

    const gh = (p, init = {}) =>
      fetch(`https://api.github.com/repos/${REPO}${p}`, {
        ...init,
        headers: {
          "Authorization": `Bearer ${env.GITHUB_TOKEN}`,
          "Accept": "application/vnd.github+json",
          "X-GitHub-Api-Version": "2022-11-28",
          "User-Agent": "washington-kyiv-refresh",
          ...(init.body ? { "Content-Type": "application/json" } : {}),
        },
      });

    try {
      const [runsRes, branchRes] = await Promise.all([gh(`/actions/workflows/${WORKFLOW}/runs?per_page=50`), gh(`/branches/${DATA_BRANCH}`)]);
      if (runsRes.status === 401 || runsRes.status === 403) return reply({ state: "error", reason: "token" }, 502);
      if (!runsRes.ok) return reply({ state: "error", reason: "github", code: runsRes.status }, 502);
      const runs = (await runsRes.json()).workflow_runs || [];
      const branch = branchRes.ok ? await branchRes.json() : null;
      const sha = branch?.commit?.sha || null;
      const updated = branch?.commit?.commit?.committer?.date || null;
      const active = runs.find((r) => ACTIVE.has(r.status));
      const status = { sha, updated, running: active ? { since: active.created_at, url: active.html_url } : null };

      if (path === "/status" && request.method === "GET") return reply({ state: active ? "running" : "idle", ...status });
      if (path !== "/run" || request.method !== "POST") return reply({ state: "error", reason: "not_found" }, 404);

      if (active) return reply({ state: "running", ...status });
      if (updated && Date.now() - Date.parse(updated) < COOLDOWN_MIN * 60e3) return reply({ state: "fresh", ...status });
      const today = new Date().toISOString().slice(0, 10);
      if (runs.filter((r) => r.event === "workflow_dispatch" && r.created_at.startsWith(today)).length >= DAILY_MAX)
        return reply({ state: "limit", ...status });

      const go = await gh(`/actions/workflows/${WORKFLOW}/dispatches`, { method: "POST", body: JSON.stringify({ ref: "main" }) });
      if (go.status === 401 || go.status === 403) return reply({ state: "error", reason: "token" }, 502);
      if (!go.ok) return reply({ state: "error", reason: "github", code: go.status }, 502);
      return reply({ state: "started", ...status, running: { since: new Date().toISOString() } });
    } catch (e) {
      return reply({ state: "error", reason: "network" }, 502);
    }
  },
};
