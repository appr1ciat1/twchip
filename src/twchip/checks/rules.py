"""所有檢查的實作。輸入都是標準欄位的 DataFrame，輸出 CheckResult 列表。"""
from __future__ import annotations

from datetime import date
from typing import Optional

import numpy as np
import pandas as pd

from ..schemas import KEYS
from ..sources import CODE_RE, Parsed
from . import CheckResult, bad, ok, skip

FINGERPRINT_COLS = {
    "quotes": ["code", "close", "volume_shares"],
    "inst_flows": ["code", "fx_net", "trust_net", "dealer_net"],
    "foreign_holdings": ["code", "foreign_shares", "issued_shares"],
    "broker_top": ["code", "side", "rank", "bhid", "net_lots"],
    "block_trades": ["code", "price", "volume_shares"],
}


def _ex(df: pd.DataFrame, mask, cols) -> list:
    return df.loc[mask, cols].head(5).astype(str).to_dict("records")


# G8：關鍵數值欄的 NULL 比例上限。恆等式檢查都會跳過 NULL，整欄解析失敗時「違反 0 筆」也會通過，
# 所以要先確認真的有數字。實測（2026-12-16~23，6 個交易日）：股數、金額、法人、持股欄都是 0%；
# 開高低收因當日無成交而空白，上市最高 2.1%、上櫃 4.5%。
NULL_TOL = {
    "quotes": {"volume_shares": 0.05, "value_twd": 0.05, "open": 0.20, "high": 0.20, "low": 0.20, "close": 0.20},
    "inst_flows": {c: 0.05 for c in [f"{g}_{k}" for g in ("fx", "fd", "trust", "ds", "dh")
                                     for k in ("buy", "sell", "net")] + ["dealer_net", "total_net"]},
    "foreign_holdings": {"issued_shares": 0.05, "foreign_shares": 0.05, "foreign_ratio": 0.05},
    "block_trades": {"price": 0.0, "volume_shares": 0.0, "value_twd": 0.0},
}


# ---------------------------------------------------------------- 通用 G1~G5, G7, G8

def generic(p: Parsed, d: date, dataset: str, recent_counts: list[int],
            prev_df: Optional[pd.DataFrame]) -> list[CheckResult]:
    df, out = p.df, []
    if p.served_date == d:
        out.append(ok("G1", "回應日期 = 請求日期", "B", str(d)))
    else:
        out.append(bad("G1", "回應日期 = 請求日期", "B", f"請求 {d}，官方回應 {p.served_date}"))
    if p.field_issues:
        out.append(bad("G2", "欄位名稱符合預期", "B", "; ".join(p.field_issues)))
    else:
        out.append(ok("G2", "欄位名稱符合預期", "B"))
    keys = [k for k in KEYS[dataset] if k in df.columns]
    nulls = int(df[keys].isna().any(axis=1).sum()) if len(df) else 0
    dups = int(df.duplicated(keys).sum()) if len(df) else 0
    out.append((ok if nulls == dups == 0 else bad)("G3", "主鍵唯一且非 NULL", "B",
               f"NULL {nulls} 列，重複 {dups} 列"))
    if len(recent_counts) >= 5:
        med = float(np.median(recent_counts))
        dev = abs(len(df) - med) / med if med else 1.0
        out.append((ok if dev <= 0.15 else bad)("G4", "列數在近期中位數 ±15%", "B",
                   f"今日 {len(df)}，中位數 {med:.0f}，偏差 {dev:.1%}"))
    else:
        out.append(skip("G4", "列數在近期中位數 ±15%", "B", f"歷史不足（{len(recent_counts)} 日）"))
    cols = FINGERPRINT_COLS[dataset]
    if prev_df is None or prev_df.empty or df.empty:
        out.append(skip("G5", "與前一交易日不同", "B", "無前一交易日資料"))
    else:
        val = [c for c in cols if c != "code"]
        nz = df[df[val].fillna(0).ne(0).any(axis=1)]
        a = set(map(tuple, nz[cols].astype(str).values))
        b = set(map(tuple, prev_df[cols].astype(str).values))
        frac = len(a & b) / len(a) if a else 0.0
        out.append((ok if frac <= 0.5 else bad)("G5", "與前一交易日不同", "B",
                   f"{frac:.1%} 的非零列與前一交易日完全相同"))
    tol = {c: t for c, t in NULL_TOL.get(dataset, {}).items() if c in df.columns}
    if tol and len(df):
        over = {c: float(df[c].isna().mean()) for c, t in tol.items() if df[c].isna().mean() > t}
        n_null = int(df[list(over)].isna().any(axis=1).sum()) if over else 0
        out.append((ok if not over else bad)("G8", "關鍵數值欄不是空的", "B",
                   "、".join(f"{c} {r:.1%} 為 NULL" for c, r in over.items()) or "NULL 比例正常", n_null))
    rt = p.extras.get("reported_total")
    if rt not in (None, ""):
        try:
            rt = int(rt)
            got = int(p.extras.get("raw_rows", len(df)))  # 過濾代號前的原始筆數
            out.append((ok if rt == got else bad)("G7", "官方總筆數 = 取得筆數（無分頁遺漏）", "B",
                       f"官方 {rt}，取得 {got}"))
        except (TypeError, ValueError):
            pass
    return out


# ---------------------------------------------------------------- quotes

Q4_MIN_SHARES = 20_000


def quotes(df: pd.DataFrame, prev: Optional[pd.DataFrame]) -> list[CheckResult]:
    out = []
    t = df[(df["volume_shares"].fillna(0) > 0) & df[["open", "high", "low", "close"]].notna().all(axis=1)]
    m = (t["low"] > t[["open", "close"]].min(axis=1)) | (t[["open", "close"]].max(axis=1) > t["high"])
    out.append((ok if not m.any() else bad)("Q1", "最低 ≤ 開、收 ≤ 最高", "B", f"{int(m.sum())} 檔違反",
               int(m.sum()), _ex(t, m, ["code", "open", "high", "low", "close"])))
    if prev is not None and not prev.empty:
        j = df.merge(prev[["code", "close"]].rename(columns={"close": "pclose"}), on="code")
        j = j[j["change"].notna() & j["pclose"].notna() & j["close"].notna() & ~j["ex_right"].fillna(False)]
        m2 = (j["close"] - j["change"] - j["pclose"]).abs() > 0.011
        # 沒有可比的股票（例如收盤價全空）時 mean() 是 NA，不能直接當條件；空值由 G8 判定
        out.append((ok if len(j) == 0 or m2.mean() < 0.01 else bad)("Q2", "收盤 − 漲跌 = 前日收盤", "W",
                   f"{int(m2.sum())}/{len(j)} 檔不符（除權息已排除）", int(m2.sum()),
                   _ex(j, m2, ["code", "close", "change", "pclose"])))
        j3 = j[j["pclose"] > 0]
        m3 = (j3["close"] / j3["pclose"] - 1).abs() > 0.105
        out.append((ok if not m3.any() else bad)("Q3", "漲跌幅 ≤ 10.5%", "W", f"{int(m3.sum())} 檔超過",
                   int(m3.sum()), _ex(j3, m3, ["code", "close", "pclose"])))
    else:
        out.append(skip("Q2", "收盤 − 漲跌 = 前日收盤", "W", "無前日"))
    # 官方成交股數、金額含零股與盤後定價，最高、最低只看整股盤中。成交很少的股票，零股成交價可以落在
    # 整股區間外，均價就會超出 [最低, 最高]，但資料是對的（2026-11-27：17 檔，全部 < 17 張，見 DESIGN §4.2）。
    # 所以只檢查成交 ≥ Q4_MIN_SHARES 股的股票。
    v = t[(t["value_twd"].fillna(0) > 0) & (t["volume_shares"] >= Q4_MIN_SHARES)]
    avg = v["value_twd"].astype(float) / v["volume_shares"].astype(float)
    m4 = (avg < v["low"].astype(float) * 0.995) | (avg > v["high"].astype(float) * 1.005)
    rate = float(m4.mean()) if len(v) else 0.0
    out.append((ok if rate <= 0.01 else bad)("Q4", "均價（金額/股數）落在 [最低, 最高]", "B",
               f"{int(m4.sum())}/{len(v)} 檔不符（成交 ≥ {Q4_MIN_SHARES // 1000} 張；容許 1%）", int(m4.sum()),
               _ex(v, m4, ["code", "low", "high", "value_twd", "volume_shares"])))
    return out


# ---------------------------------------------------------------- inst_flows

GROUPS = ["fx", "fd", "foreign", "trust", "ds", "dh", "dealer"]


def inst_flows(df: pd.DataFrame, quotes_df: Optional[pd.DataFrame], f4_tol: float = 0.03) -> list[CheckResult]:
    out = []
    bad_rows = pd.Series(False, index=df.index)
    for g in GROUPS:
        b, s, n = df[f"{g}_buy"], df[f"{g}_sell"], df[f"{g}_net"]
        has = b.notna() & s.notna() & n.notna()
        bad_rows |= has & ((b - s) != n).fillna(False)
    out.append((ok if not bad_rows.any() else bad)("F1", "每類 買進 − 賣出 = 買賣超", "B",
               f"{int(bad_rows.sum())} 列違反", int(bad_rows.sum()), _ex(df, bad_rows, ["code"])))

    m = pd.Series(False, index=df.index)
    for tot, parts in (("foreign", ("fx", "fd")), ("dealer", ("ds", "dh"))):
        for k in ("net", "buy", "sell"):
            a, b1, b2 = df[f"{tot}_{k}"], df[f"{parts[0]}_{k}"], df[f"{parts[1]}_{k}"]
            has = a.notna() & b1.notna() & b2.notna()
            m |= has & ((b1 + b2) != a).fillna(False)
    out.append((ok if not m.any() else bad)("F2", "外資 = 不含自營 + 外資自營；自營 = 自行 + 避險", "B",
               f"{int(m.sum())} 列違反", int(m.sum()), _ex(df, m, ["code"])))

    has = df["total_net"].notna() & df["foreign_net"].notna() & df["trust_net"].notna() & df["dealer_net"].notna()
    m3 = has & ((df["foreign_net"] + df["trust_net"] + df["dealer_net"]) != df["total_net"]).fillna(False)
    out.append((ok if not m3.any() else bad)("F3", "外資 + 投信 + 自營 = 官方合計", "B",
               f"{int(m3.sum())}/{int(has.sum())} 列違反", int(m3.sum()),
               _ex(df, m3, ["code", "foreign_net", "trust_net", "dealer_net", "total_net"])))

    if quotes_df is None or quotes_df.empty:
        out.append(skip("F4", "法人買進／賣出 ≤ 當日成交股數", "B", "無當日行情"))
        out.append(skip("F5", "有法人交易的股票都有行情", "W", "無當日行情"))
        return out
    j = df.merge(quotes_df[["code", "volume_shares"]], on="code", how="left")
    q = j[j["volume_shares"].notna()]
    over = pd.Series(False, index=q.index)
    for g in ("fx", "fd", "trust", "ds", "dh"):
        over |= (q[f"{g}_buy"].fillna(0) > q["volume_shares"]) | (q[f"{g}_sell"].fillna(0) > q["volume_shares"])
    rate = float(over.mean()) if len(q) else 0.0
    # 少數股票會因統計口徑不同而超過：櫃買行情的成交股數不含盤後定價交易，法人買賣則有含。
    # 實測 2026-10-30 上櫃 10/917 檔（1.09%）。整日錯位時會大量超過。以比例判定，回補後再依分布校正。
    out.append((ok if rate <= f4_tol else bad)("F4", "法人買進／賣出 ≤ 當日成交股數", "B",
               f"{int(over.sum())}/{len(q)} 檔超過（{rate:.2%}，容許 {f4_tol:.1%}）", int(over.sum()),
               _ex(q, over, ["code", "fx_buy", "trust_buy", "volume_shares"])))
    act = j[(j[[f"{g}_net" for g in ("fx", "fd", "trust", "ds", "dh")]].fillna(0) != 0).any(axis=1)]
    miss = act["volume_shares"].isna()
    out.append((ok if not miss.any() else bad)("F5", "有法人交易的股票都有行情", "W",
               f"{int(miss.sum())} 檔缺行情", int(miss.sum()), _ex(act, miss, ["code", "name"])))
    return out


# ---------------------------------------------------------------- foreign_holdings

H3_MIN = 0.80
# 缺一個交易日、那天的買賣超也沒有時，只能拿兩天的持股變化對當日買賣超，正常值本來就較低。
# 實測（2026-12-16~23，兩市場共 8 筆）：正確資料 0.756~0.808，貼成當日的前一日舊快照 0.498~0.608。
# 取兩者中間。樣本很少，累積更多資料後要重新校正。
H3_MIN_ONE_DAY_GAP = 0.68


def foreign_holdings(df: pd.DataFrame, prev: Optional[pd.DataFrame], flows_d: Optional[pd.DataFrame],
                     flows_prev: Optional[pd.DataFrame], h3_min: float = H3_MIN,
                     unverifiable: str = "") -> list[CheckResult]:
    """prev：最近一次已發布的持股（通常是前一交易日）；flows_d：prev 之後到當日的外資買賣超（通常只有當日）。
    unverifiable：有歷史卻無法做日期錯位檢查的原因。此時 H3 視為未通過，不能當成略過而發布。"""
    out = []
    v = df[df["issued_shares"].fillna(0) > 0]
    calc = v["foreign_shares"].astype(float) / v["issued_shares"].astype(float) * 100
    m1 = (calc - v["foreign_ratio"].astype(float)).abs() > 0.011
    m1 = m1.fillna(True)
    out.append((ok if m1.mean() <= 0.005 else bad)("H1", "比率 = 持股 / 發行股數（±0.01%）", "B",
               f"{int(m1.sum())}/{len(v)} 檔不符", int(m1.sum()),
               _ex(v, m1, ["code", "foreign_shares", "issued_shares", "foreign_ratio"])))
    m2 = (v["foreign_shares"] > v["issued_shares"]).fillna(False)
    out.append((ok if not m2.any() else bad)("H2", "持股 ≤ 發行股數", "B", f"{int(m2.sum())} 檔違反", int(m2.sum()),
               _ex(v, m2, ["code", "foreign_shares", "issued_shares"])))
    m2b = (v["foreign_ratio"] > v["limit_ratio"] + 0.011).fillna(False)
    out.append((ok if not m2b.any() else bad)("H2b", "持股比率 ≤ 法令上限", "W", f"{int(m2b.sum())} 檔超過",
               int(m2b.sum()), _ex(v, m2b, ["code", "foreign_ratio", "limit_ratio"])))

    h3 = f"Δ持股與外資買賣超同號率 ≥ {h3_min:.2f}"
    if unverifiable:
        out.append(bad("H3", h3, "B", f"無法檢查日期錯位：{unverifiable}"))
        return out
    if prev is None or prev.empty or flows_d is None or flows_d.empty:
        out.append(skip("H3", h3, "B", "缺前一交易日持股或當日買賣超"))
        return out
    j = df[["code", "foreign_shares"]].merge(prev[["code", "foreign_shares"]], on="code", suffixes=("", "_p"))
    j["delta"] = j["foreign_shares"] - j["foreign_shares_p"]

    def agree(fl: Optional[pd.DataFrame]) -> tuple[float, int]:
        if fl is None or fl.empty:
            return float("nan"), 0
        k = j.merge(fl[["code", "foreign_net"]], on="code")
        k = k[(k["delta"].fillna(0) != 0) & (k["foreign_net"].fillna(0) != 0)]
        if len(k) == 0:
            return float("nan"), 0
        return float((np.sign(k["delta"].astype(float)) == np.sign(k["foreign_net"].astype(float))).mean()), len(k)

    a_d, n_d = agree(flows_d)
    if n_d < 50:
        out.append(skip("H3", h3, "B", f"樣本不足（{n_d}）"))
    else:
        out.append((ok if a_d >= h3_min else bad)("H3", h3, "B",
                   f"同號率 {a_d:.3f}（{n_d} 檔）"))
    a_p, n_p = agree(flows_prev)
    if n_p >= 50 and n_d >= 50:
        out.append((ok if a_d - a_p >= 0.15 else bad)("H4", "同號率對當日明顯高於對前一日（無日期錯位）", "W",
                   f"當日 {a_d:.3f}，前一日 {a_p:.3f}"))
    chg = j.merge(prev[["code", "issued_shares"]], on="code").merge(df[["code", "issued_shares"]], on="code",
                                                                      suffixes=("_p", ""))
    # ETF（00 開頭）與存託憑證（91 開頭）每天申購買回，單位數本來就會變。只看一般股票。
    # 回補實測：上市每日變動 72~96 檔，其中 70~94 檔是 ETF 或存託憑證，一般股票只有 2~6 檔。
    chg = chg[~chg["code"].astype(str).str.startswith(("00", "91"))]
    r5 = float((chg["issued_shares"] != chg["issued_shares_p"]).mean()) if len(chg) else 0.0
    out.append((ok if r5 < 0.01 else bad)("H5", "一般股票發行股數變動檔數 < 1%（不含 ETF、存託憑證）", "W",
               f"{r5:.2%}"))
    return out


# ---------------------------------------------------------------- block_trades

def block_trades(df: pd.DataFrame, quotes_df: Optional[pd.DataFrame],
                 extras: Optional[dict] = None) -> list[CheckResult]:
    out, extras = [], extras or {}
    if df.empty:
        # 空表是否代表「當日無鉅額」由 pipeline 依時間判斷；走到這裡代表日期或欄位不對，不能放行
        return [bad("K0", "當日鉅額交易", "B", "空表，無法確認當日有無鉅額交易")]
    # K4：各筆加總 = 官方「總計」列。抓到總計列才能確認沒有漏抓或多抓。
    ts, tv = extras.get("reported_total_shares"), extras.get("reported_total_value")
    if ts is None or tv is None:
        why = "總計列缺股數或金額" if extras.get("total_rows") else "回應中沒有總計列"
        out.append(bad("K4", "各筆加總 = 官方總計", "B", f"{why}，無法確認是否完整"))
    else:
        ss, sv = int(df["volume_shares"].sum()), int(df["value_twd"].sum())
        # 股數必須完全相同。金額：官方總計是未四捨五入的金額加總後才取整，各列則各自取整，
        # 所以差距最多 0.5 元 ×（列數 + 1）（2026-11-04 回補實測：125 天差 1~2 元，股數全部相同）。
        allow = 0.5 * (len(df) + 1)
        good = ss == ts and abs(sv - tv) <= allow and extras.get("total_rows", 1) == 1
        out.append((ok if good else bad)("K4", "各筆加總 = 官方總計（金額容許四捨五入誤差）", "B",
                   f"股數 {ss:,} vs 官方 {ts:,}；金額 {sv:,} vs 官方 {tv:,}（差 {sv - tv:+,}，容許 ±{allow:g}）"))
    m = (df["value_twd"].astype(float) - df["price"].astype(float) * df["volume_shares"].astype(float)).abs() \
        > np.maximum(1.0, df["value_twd"].astype(float) * 1e-6)
    out.append((ok if not m.any() else bad)("K1", "成交金額 = 成交價 × 成交股數", "B", f"{int(m.sum())} 列不符",
               int(m.sum()), _ex(df, m, ["code", "price", "volume_shares", "value_twd"])))
    if quotes_df is None or quotes_df.empty:
        out.append(skip("K2", "每檔鉅額成交股數 ≤ 當日成交股數", "B", "無當日行情"))
        return out
    agg = df.groupby("code", as_index=False)["volume_shares"].sum()
    j = agg.merge(quotes_df[["code", "volume_shares"]], on="code", how="left", suffixes=("", "_q"))
    # 本專案的行情、法人、外資持股只收錄代號符合 CODE_RE 的證券（2026-11-04 決定維持此範圍）。
    # 範圍外的證券（例：台新金特別股 2887Z1）照樣保存鉅額交易，但不要求有行情，只記警告。
    inside = j["code"].astype(str).str.match(CODE_RE)
    out_codes = sorted(set(j.loc[~inside, "code"].astype(str)))
    out.append((ok if not out_codes else bad)("K2b", "鉅額交易中有本專案範圍外的證券（代號不符格式）", "W",
               f"{len(out_codes)} 檔：{', '.join(out_codes[:10])}" if out_codes else "無", len(out_codes),
               [{"code": c} for c in out_codes[:10]]))
    j = j[inside]
    miss = j["volume_shares_q"].isna()
    out.append((ok if not miss.any() else bad)("K2", "鉅額交易的股票都有當日行情（本專案範圍內）", "B",
               f"{int(miss.sum())} 檔缺行情", int(miss.sum()), _ex(j, miss, ["code"])))
    over = ~miss & (j["volume_shares"] > j["volume_shares_q"])
    # 證交所每日收盤行情的成交股數包含鉅額交易，所以每檔鉅額股數不可能超過當日成交股數。
    out.append((ok if not over.any() else bad)("K3", "每檔鉅額成交股數 ≤ 當日成交股數", "B", f"{int(over.sum())} 檔超過",
               int(over.sum()), _ex(j, over, ["code", "volume_shares", "volume_shares_q"])))
    return out


# ---------------------------------------------------------------- broker_top（每檔股票各自判定）

def implied_volume_lots(rows: pd.DataFrame) -> Optional[float]:
    """由「佔成交比重」反推當日成交張數：|買賣超| ÷ 佔比。取佔比 ≥ 0.5% 的列的中位數，降低捨入誤差。"""
    r = rows[(rows["pct"].fillna(0) > 0) & rows["net_lots"].notna()] if len(rows) else rows
    if r is None or len(r) == 0:
        return None
    implied = r["net_lots"].abs().astype(float) / r["pct"].astype(float) * 100
    big = r["pct"].astype(float) >= 0.5
    return float(implied[big].median()) if big.any() else float(implied.loc[r["pct"].astype(float).idxmax()])


def broker_stock(rows: pd.DataFrame, summary: dict, served: Optional[date], d: date,
                 quote: Optional[pd.Series], tol: float, ref_ratio: Optional[float] = None,
                 t5_level: str = "W", t5_rel_tol: float = 0.03) -> list[CheckResult]:
    """ref_ratio：該股近 20 個交易日「隱含成交量 ÷ 官方成交量」的中位數；有它時 T5 改為與自身歷史比較。"""
    out = []
    out.append((ok if served == d else bad)("T1", "最後更新日 = 請求日期", "B", f"頁面 {served}"))
    nb, ns = int((rows["side"] == "buy").sum()), int((rows["side"] == "sell").sum())
    if nb == 0 and ns == 0 or nb > 15 or ns > 15:
        out.append(bad("T2", "買超、賣超各 ≤ 15 列且非空", "B", f"買 {nb}、賣 {ns}"))
    else:
        out.append((ok if nb == ns == 15 else bad)("T2", "買超、賣超各 15 列", "W" if (nb and ns) else "B",
                   f"買 {nb}、賣 {ns}"))
    m = ((rows["buy_lots"] - rows["sell_lots"]) != rows["net_lots"]).fillna(True)
    out.append((ok if not m.any() else bad)("T3", "買進 − 賣出 = 買賣超", "B", f"{int(m.sum())} 列違反", int(m.sum()),
               _ex(rows, m, ["side", "rank", "broker_name", "buy_lots", "sell_lots", "net_lots"])))
    sb = int(rows.loc[rows["side"] == "buy", "net_lots"].sum())
    ss = int(-rows.loc[rows["side"] == "sell", "net_lots"].sum())
    fb, fs = summary.get("total_buy_net_lots"), summary.get("total_sell_net_lots")
    if fb is None or fs is None:
        out.append(bad("T4", "前 15 名加總 = 頁尾合計（容許捨入）", "B", "頁尾合計解析失敗"))
    else:
        # 實測（2330，2026-10-21）：頁尾 4,786，15 列加總 4,789。頁尾是以「股」加總後才換成張，
        # 每列則各自四捨五入，因此最多差 0.5 張 × 列數。
        tb, ts = 0.5 * nb + 1e-9, 0.5 * ns + 1e-9
        good = abs(sb - fb) <= tb and abs(ss - fs) <= ts
        out.append((ok if good else bad)("T4", "前 15 名加總 = 頁尾合計（容許捨入）", "B",
                   f"加總 買 {sb}／賣 {ss}；頁尾 買 {fb}／賣 {fs}；容許 ±{tb:.1f}／±{ts:.1f}"))
    if quote is None or pd.isna(quote.get("volume_shares")):
        out.append(skip("T5", "隱含成交量與官方成交量一致", "W", "無當日行情"))
        out.append(skip("T6", "平均成本在 [最低, 最高]", "B", "無當日行情"))
    else:
        # T5：富邦「佔成交比重」的分母與官方成交股數口徑不同，而且每檔不同（實測 2330 −4.7%、6488 +10.3%）。
        # 因此有足夠歷史時，比的是「今日比值」與「該股近 20 日比值中位數」，固定的口徑偏差會互相抵消；
        # 某天突然偏離，代表那天的佔比或成交量對不上（例如抓到他日頁面）。歷史不足時退回直接比較，只警告。
        vol_lots = float(quote["volume_shares"]) / 1000.0
        implied = implied_volume_lots(rows)
        if implied is None or vol_lots <= 0:
            out.append(skip("T5", "隱含成交量與官方成交量一致", "W", "無可用佔比"))
        else:
            big = rows["pct"].fillna(0) >= 0.5
            pmin = float(rows.loc[big, "pct"].min()) if big.any() else float(rows["pct"].max())
            rounding = 0.005 / pmin  # 佔比只有兩位小數造成的誤差
            ratio = implied / vol_lots
            if ref_ratio is not None and ref_ratio > 0:
                dev = ratio / ref_ratio - 1
                allow = t5_rel_tol + rounding
                out.append((ok if abs(dev) <= allow else bad)(
                    "T5", "隱含成交量比值與該股近 20 日一致", t5_level,
                    f"今日比值 {ratio:.4f}，近 20 日中位數 {ref_ratio:.4f}，偏離 {dev:+.2%}（容許 {allow:.2%}）"))
            else:
                allow = tol + rounding
                out.append((ok if abs(ratio - 1) <= allow else bad)(
                    "T5", "隱含成交量與官方成交量一致（歷史不足，直接比較）", "W",
                    f"隱含 {implied:,.0f} 張，官方 {vol_lots:,.0f} 張，差 {ratio - 1:+.2%}（容許 {allow:.2%}）"))
        lo, hi = quote.get("low"), quote.get("high")
        bad6 = []
        for k in ("avg_buy_cost", "avg_sell_cost"):
            v = summary.get(k)
            if v is not None and pd.notna(lo) and pd.notna(hi) and not (float(lo) - 0.01 <= v <= float(hi) + 0.01):
                bad6.append(f"{k}={v} 不在 [{lo}, {hi}]")
        out.append((ok if not bad6 else bad)("T6", "平均成本在 [最低, 最高]", "B", "; ".join(bad6) or f"[{lo}, {hi}]"))
    viol = 0
    for side in ("buy", "sell"):
        s = rows[rows["side"] == side].sort_values("rank")["net_lots"].abs().astype(float)
        viol += int((s.diff() > 1).sum())  # 上游以股排序、顯示四捨五入成張，容許 1 張
    out.append((ok if viol == 0 else bad)("T7", "名次依張數遞減（容許 1 張）", "W", f"{viol} 處違反"))
    return out
