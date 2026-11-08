// node --test trigger/worker.test.mjs
import assert from "node:assert/strict";
import test from "node:test";
import { tick } from "./worker.js";

const ENV = { GH_TOKEN: "t", GH_REPO: "o/r", GH_WORKFLOW: "daily.yml", GH_REF: "main" };

function fake(runs, dispatchStatus = 204) {
  const calls = [];
  const fn = async (url, init = {}) => {
    calls.push({ url, method: init.method || "GET", body: init.body, auth: init.headers?.Authorization });
    if (url.includes("/runs?")) {
      return { status: runs === "error" ? 500 : 200, json: async () => ({ workflow_runs: runs }) };
    }
    return { status: dispatchStatus, text: async () => "boom" };
  };
  return { fn, calls };
}

test("沒有進行中的 daily：觸發一次，參數標明來自 Worker", async () => {
  const f = fake([{ status: "completed", run_number: 7 }]);
  assert.equal(await tick(ENV, f.fn, () => {}), "dispatched");
  const posts = f.calls.filter((c) => c.method === "POST");
  assert.equal(posts.length, 1);
  assert.equal(posts[0].url, "https://api.github.com/repos/o/r/actions/workflows/daily.yml/dispatches");
  assert.deepEqual(JSON.parse(posts[0].body), { ref: "main", inputs: { trigger: "worker", lookback: "10" } });
  assert.equal(posts[0].auth, "Bearer t");
});

test("GitHub 新版回 200 也算成功", async () => {
  assert.equal(await tick(ENV, fake([], 200).fn, () => {}), "dispatched");
});

for (const st of ["queued", "in_progress", "waiting", "pending", "requested"]) {
  test(`上一次 daily 仍是 ${st}：不觸發`, async () => {
    const f = fake([{ status: st, run_number: 8 }, { status: "completed", run_number: 7 }]);
    assert.equal(await tick(ENV, f.fn, () => {}), "skipped");
    assert.equal(f.calls.filter((c) => c.method === "POST").length, 0);
  });
}

test("查不到執行狀態：不觸發，並回報錯誤", async () => {
  const f = fake("error");
  await assert.rejects(tick(ENV, f.fn, () => {}), /查詢 daily 執行狀態失敗/);
  assert.equal(f.calls.filter((c) => c.method === "POST").length, 0);
});

test("觸發失敗要回報錯誤（Cloudflare 的 Cron Events 會顯示失敗）", async () => {
  await assert.rejects(tick(ENV, fake([], 403).fn, () => {}), /HTTP 403/);
});

test("缺少 token 時不送任何請求", async () => {
  const f = fake([]);
  await assert.rejects(tick({ ...ENV, GH_TOKEN: "" }, f.fn, () => {}), /GH_TOKEN/);
  assert.equal(f.calls.length, 0);
});
