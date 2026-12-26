"""逐節點故障注入：每個驗證節點都餵一次「剛好該被它抓到」的錯誤，看正式管線實際怎麼反應。

不連網、不碰真實資料：用 tests/synth.py 的合成市場先跑出乾淨基準，再為每個案例複製一份、
只弄壞最後一個交易日。綠燈的單元測試只證明「寫了的測試會過」；這裡要證明的是「錯誤進得來嗎」。

用法（repo 根目錄）：python .claude/skills/reverse-gate-audit/scripts/node_audit.py [--json 檔案]
判定：
  OK     實際反應 = 應有反應
  GAP    已知漏洞仍存在（KNOWN 清單）
  NEW    沒列在 KNOWN 的不符 → 結束碼 1
  FIXED  KNOWN 裡的漏洞已不存在 → 結束碼 1，請把它從 KNOWN 移除
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import re
import shutil
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[4]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from datetime import date  # noqa: E402

from tests.synth import Market, trading_days  # noqa: E402
from twchip import cli  # noqa: E402
from twchip.access import judge  # noqa: E402
from twchip.checks import rules  # noqa: E402
from twchip.config import TPE, Config  # noqa: E402
from twchip.pipeline import Pipeline  # noqa: E402
from twchip.rawstore import RawStore  # noqa: E402
from twchip.site import build  # noqa: E402
from twchip.sources import Parsed  # noqa: E402

DAYS = trading_days(date(2026, 3, 2), 14)
D, PREV = DAYS[-1], DAYS[-2]
CODES = ["1101", "1102", "6101"]
MK = Market(DAYS)
IF, FH, Q, BT = "inst_flows/TWSE", "foreign_holdings/TWSE", "quotes/TWSE", "block_trades/TWSE"

# 已知漏洞：案例編號 → 一句話。修好後要從這裡移除。
KNOWN = {
    "G2-crash": "上櫃法人改版時 rules.inst_flows 對空表丟例外：不隔離，當天排在它後面的單位也全部沒處理",
    "DOC-ids": "docs/DESIGN.md 列為檢查、但 rules.py 沒有實作",
}


def block(d, codes=("1103",)):
    q = MK.quotes[("TWSE", d)].set_index("code")
    rows = []
    for c in codes:
        px, v = float(q.loc[c, "close"]), 50_000 + 1000 * (d.toordinal() % 97)
        rows.append({"date": d, "market": "TWSE", "seq": len(rows) + 1, "code": c, "name": c,
                     "trade_type": "配對交易", "price": px, "volume_shares": v, "value_twd": int(round(px * v))})
    df = pd.DataFrame(rows)
    return Parsed("block_trades", "TWSE", df, d, extras={
        "reported_total_shares": int(df["volume_shares"].sum()),
        "reported_total_value": int(df["value_twd"].sum()), "total_rows": 1})


def at(d, hours):
    return lambda: datetime.combine(d, datetime.min.time(), tzinfo=TPE) + timedelta(hours=hours)


def make(root, faults=None, broker=None, now=None, waivers=None, settle=True):
    """faults：{單位: 改壞 Parsed 的函式}，只作用在 D；broker 同理，只作用在 1101。"""
    cfg = Config(data_dir=root, broker_codes=CODES)
    cfg.waivers_path = root / "waivers.json"
    if not settle:       # 關掉定稿等待，單獨檢查別的時間限制
        cfg.settle_hours = {}
    if waivers:
        cfg.waivers_path.write_text(json.dumps(waivers), encoding="utf-8")
    faults, units = faults or {}, {}
    for ds in ("quotes", "inst_flows", "foreign_holdings", "block_trades"):
        for m in ("TWSE", "TPEX"):
            if (ds, m) == ("block_trades", "TPEX"):
                continue

            def fn(d, ds=ds, m=m):
                p = block(d) if ds == "block_trades" else MK.parsed(ds, m, d)
                f = faults.get(f"{ds}/{m}")
                return (f(p) or p) if f and d == D else p
            units[(ds, m)] = fn

    def bfn(code, d):
        p = MK.broker(code, d)
        return (broker(p) or p) if broker and code == "1101" and d == D else p
    p = Pipeline(cfg, units, bfn, now=now or at(D, 25), log=lambda s: None)
    p.cal.holidays.clear()
    return p


class Bench:
    def __init__(self, tmp: Path):
        self.tmp, self.n, self.rows = tmp, 0, []
        self.base = tmp / "base"
        make(self.base).run(DAYS[0], PREV, fetch_holidays=False)

    def fresh(self) -> Path:
        self.n += 1
        r = self.tmp / f"c{self.n}"
        shutil.copytree(self.base, r)
        return r

    def run(self, root=None, **k):
        p = make(root or self.fresh(), **k)
        out = p.run(D, D, fetch_holidays=False)
        units = (p.store.read_quality(D) or {}).get("units", {})
        return SimpleNamespace(p=p, units=units, crashed="error" in out.get(D, {}),
                               error=out.get(D, {}).get("error", ""), root=p.cfg.data_dir)

    @staticmethod
    def st(r, unit):
        """單位最後狀態；整天被例外打斷時回傳「當掉」。"""
        return "當掉" if r.crashed else r.units.get(unit, {}).get("status", "無紀錄")

    def add(self, cid, what, want, got, note=""):
        good = want == got
        v = ("FIXED" if cid in KNOWN else "OK") if good else ("GAP" if cid in KNOWN else "NEW")
        self.rows.append({"verdict": v, "id": cid, "what": what, "want": want, "got": got, "note": note})

    def rule(self, cid, unit, what, want, fault=None, broker=None):
        """want：B（隔離）或 W（發布但記錄失敗）。got 由管線的實際狀態與檢查明細推得。"""
        r = self.run(faults={unit: fault} if fault else None, broker=broker)
        u = r.units.get(unit, {})
        if broker:
            u = u.get("stocks", {}).get("1101", {})
        failed = [c["id"] for c in u.get("checks", []) if c["status"] == "fail"]
        gate = cid.split("-")[0]
        if r.crashed:
            got = "當掉"
        elif gate not in failed:
            got = f"漏接（{u.get('status', '無紀錄')}）"
        else:
            got = {"quarantined": "B", "published": "W"}.get(u["status"], u["status"])
        self.add(cid, what, want, got, "失敗的檢查：" + ("、".join(failed) or "無"))


def setcol(col, value, n=None):
    def f(p):
        i = p.df.index if n is None else p.df.index[:n]
        p.df.loc[i, col] = value(p.df.loc[i]) if callable(value) else value
    return f


def cases(b: Bench) -> None:
    base = b.run()
    st = {k: v["status"] for k, v in base.units.items()}
    b.add("BASE", "乾淨資料：8 個單位全部發布", 8, sum(s == "published" for s in st.values()), str(st))
    fails = [c["id"] for u in base.units.values() for c in u.get("checks", []) if c["status"] == "fail"]
    b.add("BASE-0", "乾淨資料：沒有任何檢查失敗", [], fails)

    # ---- 通用
    b.rule("G1", Q, "官方自稱是前一日", "B", lambda p: setattr(p, "served_date", PREV))
    b.rule("G2", Q, "缺必要欄位", "B", lambda p: p.field_issues.append("close"))
    b.rule("G3", IF, "主鍵重複一列", "B",
           lambda p: setattr(p, "df", pd.concat([p.df, p.df.head(1)], ignore_index=True)))
    b.rule("G4", IF, "只拿到一半的列", "B", lambda p: setattr(p, "df", p.df.head(30)))

    def prev_copy(p):
        p.df = MK.parsed(p.dataset, p.market, PREV).df.assign(date=D)
    b.rule("G5", FH, "內容是前一日快照，但自稱當日", "B", prev_copy)
    b.rule("G7", IF, "官方總筆數比取得的多", "B", lambda p: p.extras.update(reported_total=99))
    r = b.run(faults={"inst_flows/TPEX": lambda p: Parsed("inst_flows", "TPEX", pd.DataFrame(), D,
                                                           field_issues=["欄位序列不符預期"])})
    b.add("G2-crash", "上櫃法人欄位改版：只隔離該單位", "quarantined",
          b.st(r, "inst_flows/TPEX"), r.error.strip().split("\n")[-1])

    root = b.fresh()
    for ds in ("inst_flows", "foreign_holdings"):
        (root / "curated" / ds / "TWSE" / f"{PREV:%Y}" / f"{PREV}.parquet").unlink()
    r = b.run(root=root, faults={FH: prev_copy})
    b.add("G5-skip", "前一日缺資料，今日又是舊快照：不應無聲發布", "未發布",
          "已發布" if r.units[FH]["status"] == "published" else "未發布",
          "略過的檢查：" + "、".join(c["id"] for c in r.units[FH]["checks"] if c["status"] == "skip"))

    p = make(b.fresh())
    p.cal.holidays[D] = "test:誤列"
    p.run(D, D, fetch_holidays=False)
    p.now = at(D, 60)
    b.add("G6-holiday", "休市表誤列交易日：應告警", True, any(str(D) in i for i in p.overdue()))
    p = make(b.fresh())
    p.cal.holidays[D] = "test:假日"
    p.cal.observe(D, True, True)
    b.add("G6", "休市表與已觀察到的行情矛盾：conflict", "conflict", p.cal.status(D).status)

    ids = set(re.findall(r"^\| ([A-Z]\d[a-z]?) \|", (ROOT / "docs/DESIGN.md").read_text(encoding="utf-8"), re.M))
    code = set(re.findall(r'"([A-Z]\d[a-z]?)"', (ROOT / "src/twchip/checks/rules.py").read_text(encoding="utf-8")))
    b.add("DOC-ids", "文件列出的檢查都有實作（G6 在 calendar.py）", [], sorted(ids - code - {"G6"}))

    # ---- quotes
    b.rule("Q1", Q, "一檔最低價 > 收盤", "B", setcol("low", lambda x: x["high"] + 1, 1))
    b.rule("Q2", Q, "漲跌價差全錯", "W", setcol("change", lambda x: x["change"] + 5))

    def jump(p):
        i = p.df.index[:1]
        for c in ("open", "high", "low", "close"):
            p.df.loc[i, c] *= 1.5
        p.df.loc[i, "value_twd"] = (p.df.loc[i, "value_twd"] * 1.5).astype("int64")
    b.rule("Q3", Q, "一檔漲 50%", "W", jump)
    b.rule("Q4", Q, "成交金額單位錯（少千倍）", "B", setcol("value_twd", lambda x: x["value_twd"] // 1000))

    def nullify(cols):
        def f(p):
            for c in cols(p.df):
                p.df[c] = pd.Series(pd.NA, index=p.df.index, dtype="Float64")
        return f
    r = b.run(faults={Q: nullify(lambda d: ["open", "high", "low", "close", "volume_shares", "value_twd"])})
    b.add("Q-null", "價量全部解析成 NULL：應隔離", "quarantined", b.st(r, Q))

    # ---- inst_flows
    b.rule("F1", IF, "買 − 賣 ≠ 買賣超", "B", setcol("trust_buy", lambda x: x["trust_buy"] + 1, 1))

    def f2(p):   # 自行 +1、避險不動、合計不動：只有 F2 看得到（F1 用買進一起平移避開）
        for c in ("ds_buy", "ds_net"):
            p.df.loc[p.df.index[0], c] += 1
    b.rule("F2", IF, "自營 ≠ 自行 + 避險", "B", f2)
    b.rule("F3", IF, "三大法人合計不符", "B", setcol("total_net", lambda x: x["total_net"] + 1, 1))

    def other_day(p):
        p.df = MK.parsed(p.dataset, p.market, DAYS[2]).df.assign(date=D)
    b.rule("F4", IF, "他日資料貼上今日日期", "B", other_day)
    b.rule("F5", IF, "一檔有法人交易卻沒有行情", "W", setcol("code", "9999", 1))
    r = b.run(faults={IF: nullify(lambda d: [c for c in d.columns if c.endswith(("_buy", "_sell", "_net"))])})
    b.add("F-null", "法人數值全部解析成 NULL：應隔離", "quarantined", b.st(r, IF))

    # ---- foreign_holdings
    b.rule("H1", FH, "比率解析成 0", "B", setcol("foreign_ratio", 0.0))

    def h2(p):
        i = p.df.index[:1]
        p.df.loc[i, "foreign_shares"] = p.df.loc[i, "issued_shares"] * 2
        p.df.loc[i, "foreign_ratio"] = 200.0
    b.rule("H2", FH, "持股 > 發行股數（比率一致）", "B", h2)
    b.rule("H2b", FH, "超過法令上限", "W", setcol("limit_ratio", 1.0, 1))

    def flip(p):  # 持股變化方向全部相反，比率仍自洽
        prev = MK.hold[("TWSE", PREV)]["foreign_shares"].to_numpy()
        x = 2 * prev - p.df["foreign_shares"].to_numpy()
        p.df["foreign_shares"] = x
        p.df["foreign_ratio"] = (x / p.df["issued_shares"] * 100).round(2)
    b.rule("H3", FH, "持股變化與外資買賣超反向", "B", flip)
    fl = MK.flows[("TWSE", D)]
    res = rules.foreign_holdings(MK.hold[("TWSE", D)], MK.hold[("TWSE", PREV)], fl, fl)
    b.add("H4", "持股變化對前一日同樣吻合（錯位嫌疑）：W", "W fail",
          next(f"{c.level} {c.status}" for c in res if c.id == "H4"))

    def h5(p):
        i = p.df.index[:3]
        p.df.loc[i, "issued_shares"] = (p.df.loc[i, "issued_shares"] * 1.01).astype("int64")
        p.df["foreign_ratio"] = (p.df["foreign_shares"] / p.df["issued_shares"] * 100).round(2)
    b.rule("H5", FH, "5% 股票發行股數變動", "W", h5)

    # ---- block_trades
    def total(p):
        p.extras.update(reported_total_shares=int(p.df["volume_shares"].sum()),
                        reported_total_value=int(p.df["value_twd"].sum()))
    b.rule("K1", BT, "金額 ≠ 價 × 量", "B", lambda p: (setcol("value_twd", lambda x: x["value_twd"] + 999)(p), total(p))[1])
    b.rule("K2", BT, "範圍內股票沒有行情", "B", setcol("code", "9999"))
    b.rule("K2b", BT, "範圍外特別股", "W", setcol("code", "2887Z1"))

    def k3(p):
        p.df["volume_shares"] = 90_000_000
        p.df["value_twd"] = (p.df["price"] * 90_000_000).round().astype("int64")
        total(p)
    b.rule("K3", BT, "鉅額股數 > 當日成交", "B", k3)
    b.rule("K4", BT, "加總 ≠ 官方總計", "B", lambda p: p.extras.update(reported_total_shares=1))

    # ---- broker_top（只弄壞 1101）
    A = "broker_top/ALL"
    b.rule("T1", A, "頁面日期是前一日", "B", broker=lambda p: setattr(p, "served_date", PREV))
    b.rule("T2", A, "賣超整側不見", "B", broker=lambda p: setattr(p, "df", p.df[p.df["side"] == "buy"]))
    b.rule("T3", A, "買 − 賣 ≠ 淨額", "B", broker=setcol("buy_lots", lambda x: x["buy_lots"] + 5, 1))
    b.rule("T4", A, "頁尾合計不符", "B", broker=lambda p: p.extras["summary"].update(total_buy_net_lots=1))
    b.rule("T5", A, "佔比來自另一天的成交量", "W", broker=setcol("pct", lambda x: x["pct"] * 1.6))
    b.rule("T6", A, "平均成本在當日價外", "B", broker=lambda p: p.extras["summary"].update(avg_buy_cost=1e6))

    def swap(p):
        i = p.df.index[p.df["side"] == "buy"]
        p.df.loc[[i[0], i[-1]], "rank"] = [15, 1]
    b.rule("T7", A, "名次順序錯亂", "W", broker=swap)

    def stale(p):
        q = MK.broker("1101", PREV)
        p.df = q.df.assign(date=D)
        p.extras["summary"] = {**q.extras["summary"], "date": D}
    b.rule("G5-broker", A, "分點內容是前一日", "B", broker=stale)

    # ---- 流程節點
    r = b.run(faults={Q: lambda p: setattr(p, "served_date", PREV)})
    b.add("DEP", "行情被隔離：下游全部 blocked", ["blocked"] * 4,
          [r.units[k]["status"] for k in (IF, FH, BT, A)])
    b.add("QUAR", "隔離的資料不在 curated", False, r.p.store.has_curated("quotes", "TWSE", D))
    r2 = b.run(root=r.root)
    b.add("RETRY", "來源修好後重跑：全部發布、隔離檔清除", (8, 0),
          (sum(u["status"] == "published" for u in r2.units.values()),
           len(list((r.root / "quarantine" / "quotes").rglob("*.parquet")))))
    r3 = b.run(root=r.root)
    b.add("IDEM", "再跑一次：0 個新發布", 0, r3.p.n_published)
    r = b.run(now=at(D, 22))
    b.add("SETTLE", "上櫃外資持股隔日 0 時前不抓", "not_published", b.st(r, "foreign_holdings/TPEX"))
    r = b.run(now=at(D, 17))
    b.add("SETTLE-21", "上市行情、法人、鉅額 21:00 前不抓；上櫃行情照抓",
          ["not_published"] * 3 + ["published"],
          [b.st(r, u) if r.units[u]["status"] != "not_published" or "等待" in r.units[u]["detail"] else "已去抓"
           for u in (Q, IF, BT, "quotes/TPEX")])

    def blank(p):
        p.df = p.df.head(0)
        p.extras.update(reported_total_shares=0, reported_total_value=0)
    r = b.run(now=at(D, 22), faults={BT: blank})
    b.add("K0-blank", "鉅額只有表頭：當天不可當成「無鉅額」發布", "not_published", b.st(r, BT))
    r = b.run(now=at(D, 20), settle=False)
    b.add("FUBON", "富邦 21:00 前不請求", "not_published", b.st(r, A))

    w = lambda c, n: [{"date": str(D), "unit": IF, "check": c, "max_n_bad": n, "reason": "測試"}]  # noqa: E731
    r = b.run(faults={IF: setcol("total_net", lambda x: x["total_net"] + 1, 2)}, waivers=w("F3", 1))
    b.add("WAIVE", "違反筆數超過豁免值：豁免失效", "quarantined", b.st(r, IF))
    r = b.run(faults={IF: lambda p: setattr(p, "df", p.df.head(5))}, waivers=w("G4", 0))
    b.add("W-nbad", "豁免 G4 後資料惡化到只剩 5 列：應失效", "quarantined", b.st(r, IF))

    r = b.run(faults={Q: lambda p: setattr(p, "served_date", PREV)})
    r.p.now = at(D, 31)
    b.add("SLA", "超過 30 小時未完成：告警", True, any(str(D) in i for i in r.p.overdue()))
    r.p.now = at(D, 24 * 12)
    b.add("SLA-age", "12 天後仍未完成：應繼續告警", True, any(f"{D} quotes" in i for i in r.p.overdue()))

    r = b.run()
    for name, fault, force in (("FORCE", setcol("total_net", lambda x: x["total_net"] + 1), True), ("FORCE-next", None, False)):
        p = make(r.root, {IF: fault} if fault else None)
        p.run(D, D, fetch_holidays=False, force=force)
        b.add(name, "強制重抓未過、舊資料仍在：應告警" + ("" if force else "（下一次排程後仍在）"), True,
              any(IF in i for i in p.overdue()))

    # ---- 儲存、稽核、網站、保護
    s = RawStore(b.tmp / "raw")
    x, y = s.put("t", D, "k", b"a", "json"), s.put("t", D, "k", b"b", "json")
    b.add("RAW", "原始回應：不同內容並存、可還原", (b"a", b"b"), (s.read(x.path), s.read(y.path)))

    root = b.fresh()
    pub = make(root).store

    def audit(datasets, mutate=None):
        import twchip.pipeline as pl
        orig_s, orig_dt = pl.default_sources, cli.datetime
        p = make(root)
        units = {k: v for k, v in p.units.items() if k[0] in datasets}
        if mutate:
            units = {k: (lambda d, f=v: mutate(f(d))) for k, v in units.items()}
        pl.default_sources = lambda fx: (units, p.broker_fn)
        cli.datetime = SimpleNamespace(now=lambda tz=None: at(D, 25)(), combine=datetime.combine)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                cfg = p.cfg
                return cli.cmd_audit(cfg, SimpleNamespace(n=500, days=90, seed=1))
        except Exception as e:  # noqa: BLE001
            return f"當掉：{type(e).__name__}"
        finally:
            pl.default_sources, cli.datetime = orig_s, orig_dt

    b.add("AUD", "稽核：來源沒變 → 0", 0, audit({"quotes"}))

    def rewrite(p):
        p.df.loc[p.df.index[0], "close"] += 1
        return p
    b.add("AUD-diff", "稽核：來源事後改寫 → 1", 1, audit({"quotes"}, rewrite))

    def untraded(p):
        p.df.loc[p.df.index[-4:], ["open", "high", "low", "close", "change"]] = float("nan")
        return p
    for x in DAYS[:-1]:
        pub.write_curated("quotes", "TWSE", x, untraded(MK.parsed("quotes", "TWSE", x)).df)
    b.add("AUD-null", "稽核：無成交股票空值對空值 → 0", 0,
          audit({"quotes"}, lambda p: untraded(p) if p.market == "TWSE" else p))
    b.add("AUD-null2", "稽核：原本空值、現在有值 → 1", 1, audit({"quotes"}))
    pub.write_curated("block_trades", "TWSE", DAYS[4], pd.DataFrame(columns=["date", "market", "code", "seq"]))
    b.add("AUD-block", "稽核：抽到當日無鉅額的空檔 → 0", 0,
          audit({"block_trades"}, lambda p: Parsed("block_trades", "TWSE", pd.DataFrame(), None, no_data=True)
                if p.served_date == DAYS[4] else p))
    b.add("AUD-gone", "稽核：來源現在回空資料 → 1", 1,
          audit({"inst_flows"}, lambda p: Parsed(p.dataset, p.market, pd.DataFrame(), None, no_data=True)))
    keep, root = root, b.tmp / "empty"
    root.mkdir()
    b.add("AUD-empty", "稽核：一筆都沒抽到 → 不可算成功", 1, audit({"quotes"}))
    root = keep

    r = b.run()
    (r.root / "curated" / "inst_flows" / "TWSE" / f"{DAYS[-3]:%Y}" / f"{DAYS[-3]}.parquet").unlink()
    build(r.p.cfg, r.root / "site")
    j = json.loads((r.root / "site/data/rank_5.json").read_text(encoding="utf-8"))
    row = next(dict(zip(j["fields"], x)) for x in j["rows"] if x[0] == "1101")
    truth = round(sum(int(MK.flows[("TWSE", d)].set_index("code").loc["1101", "foreign_net"]) for d in DAYS[-5:]) / 1000)
    silent = row["foreign"] is not None and row["foreign"] != truth and not ({"missing", "n_days"} & (set(j) | set(row)))
    b.add("SITE-gap", "5 日累計缺一天：應標示或留空", False, bool(silent), f"顯示 {row['foreign']} 張，真值 {truth} 張")

    b.add("ACCESS", "未登入 200／404／假登入頁／斷線都不算受保護", [True, True, False, False, False, False],
          [judge(302, "https://t.cloudflareaccess.com/x")[0], judge(403)[0], judge(200)[0], judge(404)[0],
           judge(302, "https://evilcloudflareaccess.com/")[0], judge(None)[0]])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", type=Path)
    a = ap.parse_args()
    np.seterr(all="ignore")
    with tempfile.TemporaryDirectory() as t:
        b = Bench(Path(t))
        cases(b)
    for r in b.rows:
        line = f"{r['verdict']:5} {r['id']:11} {r['what']}"
        if r["verdict"] != "OK":
            line += f"\n        應為 {r['want']}，實際 {r['got']}。{KNOWN.get(r['id'], '')} {r['note']}"
        print(line)
    n = {v: sum(r["verdict"] == v for r in b.rows) for v in ("OK", "GAP", "NEW", "FIXED")}
    print(f"\n共 {len(b.rows)} 個案例：" + "，".join(f"{k} {v}" for k, v in n.items()))
    if a.json:
        a.json.write_text(json.dumps(b.rows, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return 1 if n["NEW"] or n["FIXED"] else 0


if __name__ == "__main__":
    sys.exit(main())
