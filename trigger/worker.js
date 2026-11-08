// twchip 每日更新的觸發器（Cloudflare Worker，只有排程，沒有對外網址）。
//
// 為什麼需要它：GitHub Actions 自己的排程在高負載時會丟棄（實測平日 9 次只觸發 1 次）。
// Cloudflare 的 Cron Triggers 準時，所以由這裡呼叫 GitHub 的 workflow_dispatch 執行 daily。
//
// 控制頻率：
// - 只在 wrangler.toml 列出的時間觸發（平日台北 16:17 到隔日 00:17 每小時一次、週六 10:17）。
// - 上一次 daily 還在排隊或執行中，就不再觸發。同一時間最多一個 daily。
// - daily 自己只處理「還沒完成」的資料；已發布的不會再向資料來源請求。
//
// 需要的設定：Secret GH_TOKEN（fine-grained token，只授權這個 repo 的 Actions 讀寫）；
// vars GH_REPO、GH_WORKFLOW、GH_REF 在 wrangler.toml。

const API = "https://api.github.com";
const ACTIVE = new Set(["queued", "in_progress", "waiting", "pending", "requested"]);

function headers(env) {
  return {
    Authorization: `Bearer ${env.GH_TOKEN}`,
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "twchip-trigger",
  };
}

// 回傳仍在進行中的 daily run（沒有則回傳 null）。查詢失敗就丟出錯誤：寧可這次不觸發。
export async function activeRun(env, fetchFn = fetch) {
  const url = `${API}/repos/${env.GH_REPO}/actions/workflows/${env.GH_WORKFLOW}/runs?per_page=10`;
  const r = await fetchFn(url, { headers: headers(env) });
  if (r.status !== 200) throw new Error(`查詢 daily 執行狀態失敗：HTTP ${r.status}`);
  const j = await r.json();
  return (j.workflow_runs || []).find((x) => ACTIVE.has(x.status)) || null;
}

export async function dispatch(env, fetchFn = fetch) {
  const url = `${API}/repos/${env.GH_REPO}/actions/workflows/${env.GH_WORKFLOW}/dispatches`;
  const body = JSON.stringify({ ref: env.GH_REF, inputs: { trigger: "worker", lookback: "10" } });
  const r = await fetchFn(url, { method: "POST", headers: { ...headers(env), "Content-Type": "application/json" }, body });
  // GitHub 舊版回 204、新版回 200（附 run id），兩者都是成功
  if (r.status !== 200 && r.status !== 204) {
    const text = (await r.text()).slice(0, 300);
    throw new Error(`觸發 daily 失敗：HTTP ${r.status} ${text}`);
  }
  return r.status;
}

export async function tick(env, fetchFn = fetch, log = console.log) {
  for (const k of ["GH_TOKEN", "GH_REPO", "GH_WORKFLOW", "GH_REF"]) {
    if (!env[k]) throw new Error(`缺少設定 ${k}`);
  }
  const run = await activeRun(env, fetchFn);
  if (run) {
    log(`略過：daily #${run.run_number} 仍在 ${run.status}`);
    return "skipped";
  }
  await dispatch(env, fetchFn);
  log("已觸發 daily");
  return "dispatched";
}

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(tick(env));
  },
  // 沒有對外功能。wrangler.toml 已關閉 workers.dev 網址；萬一有人連到也只回 404。
  async fetch() {
    return new Response("Not found", { status: 404 });
  },
};
