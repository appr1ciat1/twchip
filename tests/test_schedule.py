"""觸發排程與請求量控制：Worker 的時間換成台北時間要正確、GitHub 排程只當備援、
開關擋得住 Worker、沒有新資料不重建網站、請求數有被計算。"""
import json
import os
import re
import shutil
import subprocess
import tomllib
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]


def _wf(name):
    yaml = pytest.importorskip("yaml")
    d = yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))
    return {("on" if k is True else k): v for k, v in d.items()}   # YAML 把 on 讀成 True


def _expand(cron: str) -> set[tuple[str, str]]:
    """只支援本專案用到的寫法：固定分鐘、小時是單一值或 a-b、星期是名稱或名稱範圍。回傳 (台北星期, 台北時刻)。"""
    minute, hour, dom, mon, dow = cron.split()
    assert dom == mon == "*"
    assert re.fullmatch(r"[A-Z]{3}(-[A-Z]{3})?", dow), f"星期請用名稱，避免 Cloudflare 的 1 = 星期日：{cron}"
    a, _, b = dow.partition("-")
    wdays = DAYS[DAYS.index(a): DAYS.index(b or a) + 1]
    h0, _, h1 = hour.partition("-")
    out = set()
    for wd in wdays:
        for h in range(int(h0), int(h1 or h0) + 1):
            th = h + 8
            out.add((DAYS[(DAYS.index(wd) + th // 24) % 7], f"{th % 24:02d}:{int(minute):02d}"))
    return out


def test_worker_schedule_in_taipei_time():
    cfg = tomllib.loads((ROOT / "trigger" / "wrangler.toml").read_text(encoding="utf-8"))
    got = set().union(*(_expand(c) for c in cfg["triggers"]["crons"]))
    want = {("SAT", "10:17")}
    for i, wd in enumerate(DAYS[:5]):                       # 週一到週五 16:17～23:17，隔天 00:17
        want |= {(wd, f"{h:02d}:17") for h in range(16, 24)} | {(DAYS[i + 1], "00:17")}
    assert got == want, sorted(got ^ want)
    assert len(got) == 5 * 9 + 1                            # 一週 46 次
    assert cfg["workers_dev"] is False                      # 沒有對外網址
    assert cfg["vars"]["GH_WORKFLOW"] == "daily.yml"


def test_github_schedule_is_backup_only():
    crons = [c["cron"] for c in _wf("daily.yml")["on"]["schedule"]]
    assert crons == ["47 16 * * 1-5", "47 2 * * 6"]         # 台北平日 00:47、週六 10:47


def test_daily_switch_also_stops_worker():
    """Worker 用 workflow_dispatch 觸發；開關關掉時必須擋住它，只放行你在網頁上手動按的。"""
    wf = _wf("daily.yml")
    cond = " ".join(wf["jobs"]["update"]["if"].split())
    assert cond == ("vars.TWCHIP_DAILY == 'on' || "
                    "(github.event_name == 'workflow_dispatch' && inputs.trigger != 'worker')")
    assert wf["on"]["workflow_dispatch"]["inputs"]["trigger"]["default"] == "manual"


def test_site_rebuilt_only_when_new_data():
    wf = _wf("daily.yml")
    assert wf["permissions"] == {"contents": "read", "actions": "write"}
    steps = wf["jobs"]["update"]["steps"]
    ids = [s.get("id") for s in steps]
    rb = next(s for s in steps if "gh workflow run pages.yml" in s.get("run", ""))
    i = steps.index(rb)
    assert ids.index("run") < ids.index("push") < i         # 先上傳 HF，再重建網站
    cond = " ".join(rb["if"].split())
    assert "steps.push.outcome == 'success'" in cond and "steps.run.outputs.published != '0'" in cond
    # pages 不再因為每次 daily 結束就部署
    assert _wf("pages.yml")["on"]["workflow_run"]["workflows"] == ["backfill"]


def test_report_run_writes_outputs(tmp_path, monkeypatch, capsys):
    from collections import Counter
    from twchip.cli import report_run

    class P:
        n_published = 4
        def request_counts(self):
            return dict(Counter({"www.twse.com.tw": 3, "fubon-ebrokerdj.fbs.com.tw": 2}))
    out, summ = tmp_path / "out", tmp_path / "summ"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summ))
    report_run(P())
    assert out.read_text() == "published=4\nrequests=5\n"
    assert "| 請求合計 | 5 |" in summ.read_text()
    assert "請求共 5 次" in capsys.readouterr().out


def test_fetcher_counts_every_attempt(tmp_path, monkeypatch):
    """重試也算一次請求：計數反映的是對方實際收到的請求數。"""
    from twchip import http
    from twchip.rawstore import RawStore
    monkeypatch.setattr(http.time, "sleep", lambda s: None)

    class R:
        def __init__(self, code):
            self.status_code, self.content, self.url = code, b"{}", "https://www.twse.com.tw/x"

    class S:
        headers = {}
        def __init__(self):
            self.codes = [503, 200]
        def get(self, url, params=None, timeout=None):
            return R(self.codes.pop(0))
    fx = http.Fetcher(RawStore(tmp_path), {"www.twse.com.tw": 0}, session=S())
    fx.get("https://www.twse.com.tw/x", None, source="t", d=date(2026, 3, 2), key="k", ext="json")
    assert fx.counts == {"www.twse.com.tw": 2}


@pytest.mark.skipif(shutil.which("node") is None, reason="沒有 Node.js")
def test_worker_unit_tests():
    r = subprocess.run(["node", "--test", "trigger/worker.test.mjs"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]


# GitHub 已棄用 Node 20 的 action。這些版本經查證 action.yml 為 runs.using: node24（2026-11-08）。
NODE24 = {"actions/checkout": 6, "actions/setup-python": 6, "actions/setup-node": 6, "actions/upload-artifact": 6}


def test_actions_run_on_node24():
    seen = set()
    for p in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        for m in re.finditer(r"uses:\s*([\w.-]+/[\w.-]+)@v(\d+)", p.read_text(encoding="utf-8")):
            name, major = m.group(1), int(m.group(2))
            assert name in NODE24, f"{p.name}：{name} 尚未確認執行環境，請先查它的 action.yml"
            assert major >= NODE24[name], f"{p.name}：{name}@v{major} 仍是 Node 20"
            seen.add(name)
    assert seen == set(NODE24)
