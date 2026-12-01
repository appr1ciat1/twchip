"""對資料來源的請求量與各資料公布時間（docs/DESIGN.md §13 的實測）。

用法（twchip 專案根目錄，啟用 .venv）：
    # 從 Hugging Face 的提交歷史還原每次執行的日誌（需要 HF_TOKEN 或已 huggingface-cli login）
    TWCHIP_HF_REPO=emmalo/twchip-data python scripts/request_report.py --hf --since 2026-11-08
    # 只讀本機 $TWCHIP_DATA_DIR/raw/_log
    python scripts/request_report.py --since 2026-11-08

為什麼要讀提交歷史：2026-11-22 以前，日誌是一天一個檔，而 daily 不下載 raw，
所以每次上傳都蓋掉同一天前幾次的日誌。Hugging Face 是 git，舊版本還在每個提交裡。
之後改成每次執行一個檔，直接讀最新版即可。

日誌只記錄「收到回應」的請求。連線失敗、429/5xx 重試不在日誌裡，所以這裡的數字是下限；
完整次數以 GitHub 執行摘要的「請求共 X 次」為準。
結果寫到 $TWCHIP_DATA_DIR/quality/request_report.md。
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from twchip.config import Config  # noqa: E402

TPE = timezone(timedelta(hours=8))
RUN_GAP = timedelta(minutes=15)   # 兩筆請求間隔超過 15 分鐘，視為不同次執行


def read_local(root: Path) -> list[dict]:
    out = []
    for p in sorted(root.rglob("*.jsonl")):
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                out.append(json.loads(line))
    return out


def read_hf_history(cfg: Config, since: date) -> list[dict]:
    """逐一提交下載當時的 raw/_log 檔。新格式（每次執行一個檔）直接列出最新版。"""
    from huggingface_hub import HfApi, hf_hub_download
    from huggingface_hub.utils import EntryNotFoundError

    api = HfApi()
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    commits = [c for c in api.list_repo_commits(cfg.hf_repo, repo_type="dataset")
               if c.created_at.date() >= since]
    print(f"讀取 {len(commits)} 個提交的日誌……", file=sys.stderr)
    for c in commits:
        day = c.created_at.astimezone(timezone.utc).date()
        for d in (day, day - timedelta(days=1)):      # 執行跨 UTC 午夜時，日誌檔是前一天
            name = f"raw/_log/{d.isoformat()}.jsonl"
            if (c.commit_id, name) in seen:
                continue
            seen.add((c.commit_id, name))
            try:
                p = hf_hub_download(cfg.hf_repo, name, repo_type="dataset", revision=c.commit_id)
            except EntryNotFoundError:
                continue
            except Exception as e:  # noqa: BLE001
                if "404" in str(e):
                    continue
                raise
            for line in Path(p).read_text(encoding="utf-8").splitlines():
                if line.strip():
                    out.append(json.loads(line))
    # 新格式：每次執行一個檔，最新版本就是完整的
    files = [f for f in api.list_repo_files(cfg.hf_repo, repo_type="dataset")
             if f.startswith("raw/_log/") and f.count("/") == 3 and f[9:19] >= since.isoformat()]
    for f in files:
        p = hf_hub_download(cfg.hf_repo, f, repo_type="dataset")
        out += [json.loads(x) for x in Path(p).read_text(encoding="utf-8").splitlines() if x.strip()]
    return out


def frame(recs: list[dict], since: date) -> pd.DataFrame:
    df = pd.DataFrame(recs)
    if df.empty:
        return df
    # 同一筆請求可能出現在多個提交版本裡：以時間、來源、鍵、雜湊去重
    df = df.drop_duplicates(subset=["at", "source", "key", "sha256"])
    df["at"] = pd.to_datetime(df["at"], utc=True).dt.tz_convert(TPE)
    df = df[df["at"].dt.date >= since].sort_values("at").reset_index(drop=True)
    df["host"] = [urlparse(u).netloc if isinstance(u, str) else s.split("_")[0]
                  for u, s in zip(df.get("url", [None] * len(df)), df["source"])]
    df["host"] = df["host"].replace({"www.twse.com.tw": "證交所", "openapi.twse.com.tw": "證交所",
                                     "www.tpex.org.tw": "櫃買", "fubon-ebrokerdj.fbs.com.tw": "富邦"})
    df["run"] = (df["at"].diff() > RUN_GAP).cumsum()
    # 交易日晚上的執行（16:00 到隔天 15:59）歸到同一個「晚上」
    df["evening"] = (df["at"] - pd.Timedelta(hours=16)).dt.date
    return df


def md(t: pd.DataFrame, index: bool = True) -> str:
    """不依賴 tabulate 的簡單 Markdown 表格。"""
    t = t.reset_index() if index else t
    cols = [str(c) for c in t.columns]
    rows = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    rows += ["| " + " | ".join(str(v) for v in r) + " |" for r in t.itertuples(index=False)]
    return "\n".join(rows)


def report(df: pd.DataFrame) -> str:
    L = ["# 請求量與公布時間實測", ""]
    if df.empty:
        return "\n".join(L + ["沒有日誌。"])
    L.append(f"期間 {df['at'].min():%Y-%m-%d %H:%M} 至 {df['at'].max():%Y-%m-%d %H:%M}（台北），"
             f"共 {len(df):,} 筆請求、{df['run'].nunique()} 次執行。")
    L.append("")

    # 1. 每晚每主機
    L.append("## 1. 每個晚上（16:00 到隔天 15:59）對各主機的請求數")
    t = df.pivot_table(index="evening", columns="host", values="key", aggfunc="count", fill_value=0)
    t["合計"] = t.sum(axis=1)
    L.append(md(t))
    L.append("")
    L.append(f"每晚合計：中位數 {t['合計'].median():.0f}、最少 {t['合計'].min()}、最多 {t['合計'].max()}。")
    L.append("")

    # 2. 每小時（台北），各晚平均
    L.append("## 2. 依觸發時段（台北）平均每次執行的請求數")
    r = df.groupby("run").agg(start=("at", "min"), evening=("evening", "first"))
    per = df.groupby(["run", "host"]).size().unstack(fill_value=0)
    per = per.join(r)
    per["時段"] = per["start"].dt.hour.where(per["start"].dt.hour >= 12, per["start"].dt.hour + 24)  # 凌晨記為 24、25 點
    hosts = [c for c in per.columns if c in ("證交所", "櫃買", "富邦")]
    h = per.groupby("時段")[hosts].mean().round(1)
    h["執行次數"] = per.groupby("時段").size()
    L.append(md(h))
    L.append("")
    L.append("註：時段 24 表示隔天 0 點。沒有發出任何請求的執行不會出現在日誌裡，所以不在這張表。")
    L.append("")

    # 3. 公布時間：某 (來源, 資料日) 最後一次被請求的時間。已發布的單位不會再請求，所以這就是發布的那次執行。
    L.append("## 3. 各資料最後一次被請求的時間（≈ 發布時間，台北）")
    # 只看資料日後 2 天內的請求：回頭重抓更早的日子（lookback）不算公布時間
    lag = df["at"].dt.tz_localize(None) - pd.to_datetime(df["date"])
    near = df[(lag >= pd.Timedelta(0)) & (lag <= pd.Timedelta(days=2))]
    last = near.groupby(["source", "date"])["at"].max().reset_index()
    last["分鐘"] = last["at"].dt.hour * 60 + last["at"].dt.minute
    last.loc[last["分鐘"] < 12 * 60, "分鐘"] += 24 * 60          # 隔天凌晨算 24:xx
    s = last.groupby("source")["分鐘"].describe(percentiles=[.5, .9])[["count", "min", "50%", "90%", "max"]]
    fmt = lambda m: f"{int(m) // 60:02d}:{int(m) % 60:02d}"  # noqa: E731
    s = s.assign(**{c: s[c].map(fmt) for c in ["min", "50%", "90%", "max"]}).rename(
        columns={"count": "資料日數", "min": "最早", "50%": "中位數", "90%": "90%", "max": "最晚"})
    L.append(md(s))
    L.append("")
    L.append("註：24:xx 表示隔天凌晨。「最後一次請求」是發布那次執行的時間，不是資料來源實際公布的時間；"
             "實際公布時間介於上一次執行與這一次執行之間。")

    # 4. 富邦：每晚請求數與探測次數
    fb = df[df["host"] == "富邦"]
    if not fb.empty:
        L.append("")
        L.append("## 4. 富邦每晚：探測次數（發布前）與發布時的請求數")
        rows = []
        for ev, g in fb.groupby("evening"):
            runs = g.groupby("run").agg(n=("key", "count"), start=("at", "min"))
            big = runs[runs["n"] > 2]
            rows.append({"晚上": ev, "請求": len(g), "執行次數": len(runs),
                         "發布時刻": f"{big['start'].iloc[0]:%H:%M}" if len(big) else "-",
                         "發布前探測請求": int(runs[runs["start"] < big["start"].iloc[0]]["n"].sum()) if len(big) else len(g)})
        L.append(md(pd.DataFrame(rows), index=False))
    return "\n".join(L) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", type=date.fromisoformat, default=date.today() - timedelta(days=14))
    ap.add_argument("--hf", action="store_true", help="從 Hugging Face 提交歷史讀取")
    a = ap.parse_args()
    cfg = Config()
    recs = read_hf_history(cfg, a.since) if a.hf else read_local(cfg.data_dir / "raw" / "_log")
    text = report(frame(recs, a.since))
    out = cfg.quality_dir / "request_report.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print(text)
    print(f"已寫入 {out}", file=sys.stderr)


if __name__ == "__main__":
    main()
