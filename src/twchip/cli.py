"""命令列介面。

  twchip probe [--date D] [--codes 2330,2317]   每個資料源抓一次，印出解析與檢查結果，不寫入 curated
  twchip run [--lookback 10] [--force]          處理最近 N 個日曆日中尚未完成的交易日（每日排程用）
  twchip backfill START END [--datasets ...]    依日期順序回補
  twchip status [--days 30]                     各單位每日狀態表
  twchip sla                                    逾時或待確認項目；有就以非零代碼結束（讓 CI 告警）
  twchip legacy-import ARCHIVE_DIR              匯入舊專案封存庫
  twchip legacy-compare                         legacy 與官方資料逐列比對
  twchip hf-pull [--years 2025 2026]            從 Hugging Face 下載
  twchip hf-push --since EPOCH                  上傳該時間後變更的檔案
  twchip audit [--n 10] [--days 90]             隨機重抓過去資料逐列比對（偵測事後改寫）
  twchip site [--out site] [--placeholder]      產生靜態網站（--placeholder：不含資料的佔位頁）
  twchip access-check URL ...                   確認網址未登入時會被 Cloudflare Access 擋下；任一未擋就非零結束
  twchip bsr CODE                               證交所日報表人工稽核（需輸入驗證碼）
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date, datetime, timedelta

import pandas as pd

from .config import TPE, Config


def _d(s: str) -> date:
    return date.fromisoformat(s)


def cmd_probe(cfg: Config, args) -> int:
    from .checks import rules
    from .http import Fetcher
    from .rawstore import RawStore
    from .sources import fubon, tpex, twse
    d = _d(args.date) if args.date else datetime.now(TPE).date()
    fx = Fetcher(RawStore(cfg.data_dir), cfg.min_interval)
    print(f"== probe {d}（原始回應存於 {cfg.raw_dir}）")
    results, quotes = {}, {}
    for name, fn in [("quotes/TWSE", twse.fetch_mi_index), ("quotes/TPEX", tpex.fetch_otc_quotes),
                     ("inst_flows/TWSE", twse.fetch_t86), ("inst_flows/TPEX", tpex.fetch_daily_trade),
                     ("foreign_holdings/TWSE", twse.fetch_mi_qfiis), ("foreign_holdings/TPEX", tpex.fetch_qfii)]:
        try:
            p = fn(fx, d)
        except Exception as e:  # noqa: BLE001
            print(f"\n[{name}] 抓取失敗：{e}")
            continue
        ds, m = name.split("/")
        print(f"\n[{name}] rows={len(p.df)} served={p.served_date} no_data={p.no_data} raw={[str(r.path) for r in p.raw]}")
        print(f"  fields={p.fields}")
        if p.field_issues:
            print(f"  ⚠ 欄位問題：{p.field_issues}")
        if not p.df.empty:
            print(p.df.head(3).to_string(max_cols=12))
            res = rules.generic(p, d, ds, [], None)
            if ds == "quotes":
                quotes[m] = p.df
                res += rules.quotes(p.df, None)
            elif ds == "inst_flows":
                res += rules.inst_flows(p.df, quotes.get(m), cfg.f4_tol_for(m))
            elif ds == "foreign_holdings":
                res += rules.foreign_holdings(p.df, None, None, None)
            for r in res:
                print(f"  {r.status.upper():4} {r.level} {r.id} {r.name}：{r.detail}")
        results[name] = p
    qall = pd.concat(list(quotes.values())) if quotes else pd.DataFrame()
    for code in (args.codes.split(",") if args.codes else cfg.broker_codes[:2]):
        try:
            p = fubon.fetch_broker_top(fx, code, d)
        except Exception as e:  # noqa: BLE001
            print(f"\n[broker {code}] 抓取失敗：{e}")
            continue
        print(f"\n[broker {code}] rows={len(p.df)} served={p.served_date} summary={p.extras.get('summary')}")
        if not p.df.empty:
            print(p.df.head(4).to_string())
            q = qall.set_index("code").loc[code] if not qall.empty and code in set(qall["code"]) else None
            for r in rules.broker_stock(p.df, p.extras["summary"], p.served_date, d, q, cfg.broker_volume_tol):
                print(f"  {r.status.upper():4} {r.level} {r.id} {r.name}：{r.detail}")
    return 0


def _pipeline(cfg: Config):
    from .pipeline import Pipeline
    return Pipeline(cfg)


def report_run(p) -> None:
    """印出本次新發布的單位數與對各主機的請求數。在 GitHub Actions 上另外寫入
    步驟輸出（published、requests，供 daily 決定要不要重建網站）與執行摘要。"""
    import os
    counts = p.request_counts()
    total = sum(counts.values())
    line = "、".join(f"{h} {n} 次" for h, n in sorted(counts.items())) or "無"
    print(f"本次新發布 {p.n_published} 個單位；對資料來源的請求共 {total} 次（{line}）")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"published={p.n_published}\nrequests={total}\n")
    summ = os.environ.get("GITHUB_STEP_SUMMARY")
    if summ:
        with open(summ, "a", encoding="utf-8") as f:
            f.write("### 本次執行\n\n| 項目 | 數量 |\n|---|---|\n"
                    f"| 新發布的單位 | {p.n_published} |\n"
                    + "".join(f"| 請求 {h} | {n} |\n" for h, n in sorted(counts.items()))
                    + f"| 請求合計 | {total} |\n")


def cmd_run(cfg: Config, args) -> int:
    end = datetime.now(TPE).date()
    p = _pipeline(cfg)
    p.run(end - timedelta(days=args.lookback), end, args.datasets, args.force)
    report_run(p)
    return 0


def cmd_backfill(cfg: Config, args) -> int:
    p = _pipeline(cfg)
    p.run(_d(args.start), _d(args.end), args.datasets, args.force)
    report_run(p)
    return 0


def cmd_status(cfg: Config, args) -> int:
    from .store import Store
    s = Store(cfg)
    end = datetime.now(TPE).date()
    rows = []
    for i in range(args.days, -1, -1):
        d = end - timedelta(days=i)
        q = s.read_quality(d)
        if not q:
            continue
        r = {"date": d.isoformat(), "calendar": q.get("calendar", {}).get("status", "")}
        for k, v in (q.get("units") or {}).items():
            r[k] = v.get("status", "")
        rows.append(r)
    print(pd.DataFrame(rows).to_string(index=False) if rows else "尚無品質紀錄")
    return 0


def cmd_sla(cfg: Config, args) -> int:
    issues = _pipeline(cfg).overdue(args.lookback)
    for i in issues:
        print("⚠", i)
    if not issues:
        print("OK：沒有逾時或待確認項目")
    return 1 if issues else 0


def cmd_legacy_import(cfg: Config, args) -> int:
    from .legacy import import_archive
    print(import_archive(cfg, args.archive))
    return 0


def cmd_legacy_compare(cfg: Config, args) -> int:
    from .legacy import compare
    res = compare(cfg)
    if res.empty:
        print("沒有可比對的重疊日期")
        return 0
    cols = ["both", "mismatched", "only_official", "only_legacy"] + \
        (["branch_relabel"] if "branch_relabel" in res.columns else []) + sorted(c for c in res.columns if c.startswith("mm_"))
    s = res.groupby("dataset")[cols].sum().astype("int64")
    print("== 各資料集合計（mm_欄位 = 該欄位不符的列數）")
    print(s.T.to_string())
    bad = res[(res["mismatched"] > 0) | (res["only_legacy"] > 0)]
    print(f"\n== 有差異的 (資料集, 市場, 日期)：{len(bad)} 組")
    with pd.option_context("display.max_rows", 2000, "display.width", 250):
        print(bad[["dataset", "market", "date"] + cols].to_string(index=False) if not bad.empty else "（無）")
    ps = cfg.quality_dir / "legacy_compare_shift.json"
    if ps.exists():
        print("\n== 不符的列是否為日期錯位：舊資料 D 日的值，等於官方 D+k 日的比例（k=+1 代表舊資料早一天拿到隔日的值）")
        stats = json.loads(ps.read_text(encoding="utf-8"))
        bb = stats.pop("broker_top_by_branch", None)
        for ds, st in stats.items():
            print(f"   {ds}: " + "，".join(f"{k} {v}" for k, v in st.items()))
        if bb:
            print("\n== 券商分點改以分點比對（套用由資料推得的代號重編對照，規則見 legacy._broker_by_branch）")
            for k, v in bb.items():
                print(f"   {k}: {v}")
    p = cfg.quality_dir / "legacy_compare_rows.parquet"
    if p.exists():
        rows = pd.read_parquet(p)
        print(f"\n== 差異明細（共 {len(rows)} 列，完整內容在 {p}）各資料集前 15 列：")
        with pd.option_context("display.width", 250, "display.max_columns", 30):
            for ds, g in rows.groupby("dataset"):
                print(f"\n-- {ds}")
                print(g.drop(columns="dataset").head(15).to_string(index=False))
    return 0


def cmd_hf_pull(cfg: Config, args) -> int:
    from . import hf
    hf.pull(cfg, args.years, args.raw)
    return 0


def cmd_hf_push(cfg: Config, args) -> int:
    from . import hf
    hf.ensure_repo(cfg)
    files = hf.changed_since(cfg, args.since)
    n = hf.push(cfg, files, args.message) if files else 0
    print(f"已上傳 {n} 個檔案")
    return 0


def cmd_audit(cfg: Config, args) -> int:
    """隨機抽過去已發布的 (單位, 日期) 重新向官方／富邦抓取，逐列比對。有差異就非零結束。
    沒有東西可比（抽不到樣本、重抓不到資料）不是「沒有差異」，一樣非零結束。"""
    import random
    from .http import Fetcher
    from .pipeline import default_sources
    from .rawstore import RawStore
    from .schemas import KEYS, conform
    from .store import Store
    s = Store(cfg)
    units, broker_fn = default_sources(Fetcher(RawStore(cfg.data_dir), cfg.min_interval))
    end = datetime.now(TPE).date()
    pool = [(ds, m, d) for (ds, m) in units for d in s.curated_dates(ds, m)
            if end - timedelta(days=args.days) <= d < end - timedelta(days=1)]
    pool += [("broker_top", "ALL", d) for d in s.curated_dates("broker_top", "ALL")
             if end - timedelta(days=args.days) <= d < end - timedelta(days=1)]
    if not pool:
        print("⚠ 沒有可稽核的已發布資料：沒有比對任何東西")
        return 1
    random.seed(args.seed)
    picks = random.sample(pool, min(args.n, len(pool)))
    diffs = 0
    for ds, m, d in sorted(picks, key=lambda x: x[2]):
        cur = s.read_curated(ds, m, d)
        if ds == "broker_top":
            code = random.choice(sorted(set(cur["code"])))
            new, cur = broker_fn(code, d).df, cur[cur["code"] == code]
        else:
            new = units[(ds, m)](d).df
        if new.empty or cur.empty:
            n_diff = len(cur) + len(new)      # 兩邊都空（當日無鉅額交易）才算相同
            diffs += n_diff
            why = "重抓得到空資料（來源撤下、被擋或改版）" if len(cur) else "原本是空的，現在有資料"
            print(f"{'DIFF' if n_diff else 'OK  '} {ds}/{m} {d}：{n_diff} 列不同" + (f"，{why}" if n_diff else ""))
            continue
        new = conform(new, ds)       # 與存檔相同的欄位與型別再比
        keys, vals = KEYS[ds], [c for c in cur.columns if c not in KEYS[ds] and c != "name"]
        a, b = (x.astype({k: str for k in keys}).set_index(keys)[vals].sort_index() for x in (cur, new))
        common = a.index.intersection(b.index)
        x, y = a.loc[common], b.loc[common]
        # 兩邊都是空值（當日無成交的股票）算相同；一邊有值、一邊沒有才算不同
        ne = (x.astype(str) != y.astype(str)) & ~(x.isna() & y.isna())
        n_diff = len(a.index.symmetric_difference(b.index)) + int(ne.any(axis=1).sum())
        diffs += n_diff
        # 只印列數與欄位名稱，不印數值：足以分辨「少了幾筆」和「同一筆被更正」
        why = (f"（存檔 {len(a)} 列、現在 {len(b)} 列；數值不同的欄位："
               f"{'、'.join(c for c in vals if ne[c].any()) or '無'}）") if n_diff else ""
        print(f"{'OK  ' if n_diff == 0 else 'DIFF'} {ds}/{m} {d}{' ' + code if ds == 'broker_top' else ''}：{n_diff} 列不同{why}")
    return 1 if diffs else 0


def cmd_site(cfg: Config, args) -> int:
    import os
    from .site import build, placeholder
    if args.placeholder:
        placeholder(args.out)
        print(f"佔位頁已產生於 {args.out}（不含任何資料）")
        return 0
    inc = os.environ.get("TWCHIP_SITE_BROKER", "1") not in ("0", "false", "False")
    stats = build(cfg, args.out, include_broker=inc)
    print(f"網站已產生於 {args.out}：{stats['stocks']} 檔股票、{stats['brokers']} 個分點")
    return 0


def cmd_bsr(cfg: Config, args) -> int:
    from .http import Fetcher
    from .rawstore import RawStore
    from .sources import bsr
    d = _d(args.date) if args.date else datetime.now(TPE).date()
    fx = Fetcher(RawStore(cfg.data_dir), cfg.min_interval)

    def ask(img):
        print(f"驗證碼圖片：{img}（請打開後輸入）")
        return input("驗證碼：")

    p = bsr.fetch_interactive(fx, args.code, d, ask, cfg.data_dir / ".bsr_tmp")
    print(f"rows={len(p.df)} served={p.served_date} raw={[str(r.path) for r in p.raw]}")
    if not p.df.empty:
        agg = p.df.groupby(["broker_id", "broker_name"])[["buy_shares", "sell_shares"]].sum()
        agg["net_lots"] = ((agg["buy_shares"] - agg["sell_shares"]) / 1000).round().astype(int)
        print("全分點買進合計", int(p.df["buy_shares"].sum()), "賣出合計", int(p.df["sell_shares"].sum()))
        print(agg.sort_values("net_lots").head(15).to_string())
        print(agg.sort_values("net_lots").tail(15).to_string())
    return 0


def cmd_access_check(cfg: Config, args) -> int:
    from .access import check_all
    ok = check_all(args.urls)
    print("全部受保護" if ok else "有網址未受保護：不可部署資料")
    return 0 if ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="twchip")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("probe"); a.add_argument("--date"); a.add_argument("--codes")
    a = sub.add_parser("run"); a.add_argument("--lookback", type=int, default=10)
    a.add_argument("--datasets", nargs="*"); a.add_argument("--force", action="store_true")
    a = sub.add_parser("backfill"); a.add_argument("start"); a.add_argument("end")
    a.add_argument("--datasets", nargs="*"); a.add_argument("--force", action="store_true")
    a = sub.add_parser("status"); a.add_argument("--days", type=int, default=30)
    a = sub.add_parser("sla")
    a.add_argument("--lookback", type=int, default=None, help="只查最近幾個日曆日（預設：查全部歷史）")
    a = sub.add_parser("legacy-import"); a.add_argument("archive")
    sub.add_parser("legacy-compare")
    a = sub.add_parser("hf-pull"); a.add_argument("--years", nargs="*", type=int); a.add_argument("--raw", action="store_true")
    a = sub.add_parser("hf-push"); a.add_argument("--since", type=float, required=True)
    a.add_argument("--message", default="data update")
    a = sub.add_parser("audit"); a.add_argument("--n", type=int, default=10)
    a.add_argument("--days", type=int, default=90); a.add_argument("--seed", type=int, default=None)
    a = sub.add_parser("site"); a.add_argument("--out", default="site"); a.add_argument("--placeholder", action="store_true")
    a = sub.add_parser("access-check"); a.add_argument("urls", nargs="+")
    a = sub.add_parser("bsr"); a.add_argument("code"); a.add_argument("--date")
    args = ap.parse_args(argv)
    cfg = Config()
    fn = {"probe": cmd_probe, "run": cmd_run, "backfill": cmd_backfill, "status": cmd_status, "sla": cmd_sla,
          "legacy-import": cmd_legacy_import, "legacy-compare": cmd_legacy_compare, "hf-pull": cmd_hf_pull,
          "hf-push": cmd_hf_push, "audit": cmd_audit, "site": cmd_site, "bsr": cmd_bsr,
          "access-check": cmd_access_check}[args.cmd]
    return fn(cfg, args)


if __name__ == "__main__":
    sys.exit(main())
