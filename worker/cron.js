/**
 * Cloudflare Worker：给 GitHub Actions 当定时闹钟
 *
 * 背景：GitHub 自带的 schedule 是 best-effort，实测 24 天里设定 96 次/天，
 *      实际只跑了 74 次（平均 7.9 小时一次，最坏间隔 25.8 小时），丢弃率 96.8%。
 *      对下载镜像来说太脆，因此改由 Cloudflare Cron Trigger 主动调 GitHub 的
 *      workflow_dispatch 接口。
 *
 * 绑定：
 *   GH_TOKEN  secret   GitHub PAT（需 Actions: Read and write，或 classic 的 repo 权限）
 *   RUN_KEY   secret   手动触发用的口令，访问 /run?k=<RUN_KEY> 可立即跑一次
 *
 * 定时：靠 API 或 dashboard 配 cron expression，代码里不写死。
 */

const OWNER = "hch838";
const REPO = "hch838.github.io";
const WORKFLOW = "sync.yml";
const REF = "master";

async function dispatchGithub(env) {
  const url = `https://api.github.com/repos/${OWNER}/${REPO}/actions/workflows/${WORKFLOW}/dispatches`;
  const res = await fetch(url, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.GH_TOKEN}`,
      Accept: "application/vnd.github+json",
      "User-Agent": "cf-worker-tasker-sync",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ ref: REF }),
  });
  // 成功是 204 No Content，没有响应体
  const body = await res.text();
  return { status: res.status, body: body.slice(0, 300) };
}

export default {
  async scheduled(event, env, ctx) {
    const r = await dispatchGithub(env);
    if (r.status === 204) {
      console.log(`[cron ${event.cron}] dispatch ok`);
    } else {
      console.error(`[cron ${event.cron}] dispatch FAILED ${r.status}: ${r.body}`);
    }
  },

  async fetch(request, env) {
    const u = new URL(request.url);

    if (u.pathname === "/run") {
      if (!env.RUN_KEY || u.searchParams.get("k") !== env.RUN_KEY) {
        return new Response("forbidden\n", { status: 403 });
      }
      const r = await dispatchGithub(env);
      return reply({
        ok: r.status === 204,
        status: r.status,
        body: r.body,
        at: new Date().toISOString(),
      });
    }

    return reply({
      service: "tasker-sync-cron",
      target: `${OWNER}/${REPO} → ${WORKFLOW}@${REF}`,
      usage: "GET /run?k=<RUN_KEY> 立即触发一次",
    });
  },
};

function reply(obj, status = 200) {
  return new Response(JSON.stringify(obj, null, 2) + "\n", {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8" },
  });
}
