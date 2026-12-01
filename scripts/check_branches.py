"""單檔股票「多日累計分點」掃描，並和官方三大法人做雙向勾稽。

用法（在 twchip 專案根目錄，啟用 .venv 後）：
    python scripts/check_branches.py 1785 2026-11-09 2026-11-11

會即時向資料來源請求（不讀 twchip 已存的資料）：
    富邦 zco：每日 1 頁 + 區間累計 1 頁（區間參數若被忽略，會再試一次反向）
    官方三大法人與收盤行情：每日各 1~2 次（上櫃 TPEX 或上市 TWSE）
請求間隔沿用 twchip 的限速設定。結果寫到 $TWCHIP_DATA_DIR/quality/check_<代號>.txt 與 .csv。

先講清楚資料的上限：富邦只給「買超前 15、賣超前 15」。完整的全部分點要用官方「券商買賣日報表」，
那個網頁有驗證碼，且交易所條款不允許自動下載，所以這裡不抓。
"""
from __future__ import annotations

import re
import sys
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from twchip.config import Config  # noqa: E402
from twchip.http import Fetcher  # noqa: E402
from twchip.rawstore import RawStore  # noqa: E402
from twchip.sources import fubon, tpex, twse  # noqa: E402

# 外資券商（總公司）。名稱關鍵字 + 2015–2026 富邦資料中實際出現的總公司代號。
# 「群益金鼎-高盛」之類是本國券商的分點，名稱含外資字樣但不是外資券商，下面另外標示。
FOREIGN_KW = ("美林|摩根|高盛|瑞銀|匯豐|花旗|麥格理|野村|法銀|大和|港商|美商|新加坡商|法國興業|德意志|"
              "瑞士信貸|星展|渣打|日商|匯立|聯昌|巴克萊|富瑞|里昂|美好")
FOREIGN_HQ = {"1360", "1380", "1440", "1470", "1480", "1520", "1530", "1560", "1570", "1590",
              "1650", "1660", "8440", "8890", "8900", "8960"}


def classify(name: str, bhid: str, b: str) -> str:
    branch = fubon.branch_id(b, bhid)
    hq_is_branch = bool(bhid) and branch == bhid
    kw = bool(re.search(FOREIGN_KW, name or ""))
    if bhid in FOREIGN_HQ or (kw and hq_is_branch and "-" not in name):
        return "外資"
    if kw:
        return "本國(名稱含外資字樣)"
    return "本國"


def fetch_fubon(fx: Fetcher, code: str, e: date, f: date, tag: str):
    resp = fx.get(fubon.URL, {"a": code, "e": e.isoformat(), "f": f.isoformat()},
                  source="fubon_zco_check", d=f, key=f"{code}_{tag}", ext="html")
    df, summ, served = fubon.parse_page(resp.content, code, f)
    text = re.sub(r"\s+", " ", resp.content.decode("cp950", "ignore") if b"big5" in resp.content[:2000].lower()
                  else resp.content.decode("utf-8", "ignore"))
    period = re.findall(r"\d{4}/\d{1,2}/\d{1,2}\s*[~～-]\s*\d{4}/\d{1,2}/\d{1,2}", text)
    return df, summ, served, (period[0] if period else ""), resp.content


def official(fx: Fetcher, code: str, d: date):
    """回傳 (市場, 外資買賣超張數, 成交張數, 收盤, 備註)。先試上櫃，找不到再試上市。"""
    p = tpex.fetch_daily_trade(fx, d)
    if p.served_date == d and not p.df.empty and code in set(p.df["code"]):
        r = p.df[p.df["code"] == code].iloc[0]
        q = tpex.fetch_otc_quotes(fx, d)
        qq = q.df[q.df["code"] == code] if q.served_date == d and not q.df.empty else pd.DataFrame()
        vol = qq["volume_shares"].iloc[0] / 1000 if len(qq) else None
        close = qq["close"].iloc[0] if len(qq) else None
        return ("TPEX", r["foreign_net"] / 1000, r["fx_net"] / 1000, r["fd_net"] / 1000, vol, close, "")
    p = twse.fetch_t86(fx, d)
    if p.served_date == d and not p.df.empty and code in set(p.df["code"]):
        r = p.df[p.df["code"] == code].iloc[0]
        q = twse.fetch_mi_index(fx, d)
        qq = q.df[q.df["code"] == code] if q.served_date == d and not q.df.empty else pd.DataFrame()
        vol = qq["volume_shares"].iloc[0] / 1000 if len(qq) else None
        close = qq["close"].iloc[0] if len(qq) else None
        fxn, fdn = r["fx_net"] / 1000, r.get("fd_net", 0) / 1000
        return ("TWSE", fxn + fdn, fxn, fdn, vol, close, "")
    return (None, None, None, None, None, None, f"{d} 官方沒有 {code} 的資料（休市、尚未公布或代號錯誤）")


def bounds_when_absent(day_df: pd.DataFrame) -> tuple[float, float]:
    """某分點沒出現在當日前 15 名時，它的當日買賣超必定落在 [-賣超第15名, 買超第15名] 之間。"""
    b = day_df[day_df.side == "buy"]["net_lots"]
    s = day_df[day_df.side == "sell"]["net_lots"]
    hi = b.min() if len(b) >= 15 else 0      # 買超不足 15 名：其他分點都沒有買超
    lo = s.max() if len(s) >= 15 else 0      # s 是負數；最接近 0 的那個
    return float(lo), float(hi)


def main() -> None:
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    code, d0, d1 = sys.argv[1], date.fromisoformat(sys.argv[2]), date.fromisoformat(sys.argv[3])
    cfg = Config()
    fx = Fetcher(RawStore(cfg.data_dir), cfg.min_interval)
    out_dir = cfg.data_dir / "quality"
    out_dir.mkdir(parents=True, exist_ok=True)
    L: list[str] = []
    say = lambda s="": (print(s), L.append(s))  # noqa: E731

    # ---------- 官方資料：決定哪幾天是交易日
    days, off = [], {}
    d = d0
    while d <= d1:
        if d.weekday() < 5:
            o = official(fx, code, d)
            if o[0]:
                days.append(d)
                off[d] = o
            else:
                say(o[-1])
        d += timedelta(days=1)
    if not days:
        say("區間內沒有交易日資料，結束。")
        return

    # ---------- 富邦：每日 + 區間
    daily, summ = {}, {}
    for d in days:
        df, sm, served, _, _ = fetch_fubon(fx, code, d, d, d.isoformat())
        if served != d:
            say(f"⚠ 富邦 {d} 頁面的最後更新日是 {served}，不是請求日。這天的分點不採用。")
            continue
        df["cls"] = [classify(n, h, b) for n, h, b in zip(df.broker_name, df.bhid, df.broker_b)]
        daily[d], summ[d] = df, sm
    if not daily:
        say("富邦這幾天都沒有可用的頁面（可能尚未更新），結束。")
        return

    def same_as_one_day(df):  # 區間參數被忽略時，頁面會和某一天的單日頁完全相同
        sig = lambda x: sorted(zip(x.side, x.broker_b, x.net_lots))  # noqa: E731
        return any(sig(df) == sig(dd) for dd in daily.values())

    rng, rng_sm, rng_served, period, html = fetch_fubon(fx, code, days[0], days[-1], "range")
    range_ok = len(days) == 1 or not same_as_one_day(rng)
    if not range_ok:  # 參數可能是反的；再試一次反向
        r2 = fetch_fubon(fx, code, days[-1], days[0], "range_rev")
        if not same_as_one_day(r2[0]):
            rng, rng_sm, rng_served, period, html = r2
            range_ok = True
    (out_dir / f"check_{code}_range.html").write_bytes(html)
    rng["cls"] = [classify(n, h, b) for n, h, b in zip(rng.broker_name, rng.bhid, rng.broker_b)]

    say(f"# {code} 分點掃描 {days[0]} ~ {days[-1]}（交易日 {len(days)} 天：{', '.join(map(str, days))}）")
    say(f"市場：{off[days[0]][0]}。富邦區間頁標示的期間：{period or '（頁面未標示）'}；最後更新日 {rng_served}")
    if not range_ok:
        say("⚠ 富邦區間頁和某一天的單日頁完全相同：區間參數沒有作用。第 1 節不可信，請看第 2 節。")
    say()

    # ---------- 1. 三日累計買超分點（區間頁 = 富邦自己加總的結果）
    say("## 1. 三日累計買超（富邦區間頁，前 15 名）")
    rb = rng[rng.side == "buy"].sort_values("rank")
    for r in rb.itertuples():
        say(f"{r.rank:>3}  {r.broker_name:<14} {r.cls:<6} 買 {r.buy_lots:>8,} 賣 {r.sell_lots:>8,} 買超 {r.net_lots:>+8,}  {r.pct}%")
    say(f"頁尾合計買超張數 {rng_sm.get('total_buy_net_lots')}；表格加總 {int(rb.net_lots.sum()):,}")
    say()

    # ---------- 2. 逐日表格加總（把有出現的天數相加；沒出現的天數給區間）
    say("## 2. 逐日拼出的累計（每天前 15 名的聯集；沒上榜的天數用上下界表示）")
    allb = pd.concat([df.assign(day=d) for d, df in daily.items()], ignore_index=True)
    allb["branch"] = [fubon.branch_id(b, h) for b, h in zip(allb.broker_b, allb.bhid)]
    bnd = {d: bounds_when_absent(df) for d, df in daily.items()}
    rows = []
    for br, g in allb.groupby("branch"):
        seen = set(g.day)
        known = g.net_lots.sum()
        lo = known + sum(bnd[d][0] for d in daily if d not in seen)
        hi = known + sum(bnd[d][1] for d in daily if d not in seen)
        rows.append({"branch": br, "name": g.broker_name.iloc[-1], "cls": g.cls.iloc[-1],
                     "days_seen": len(seen), "known_net": int(known), "net_lo": int(lo), "net_hi": int(hi),
                     **{f"net_{d:%m%d}": (int(g[g.day == d].net_lots.sum()) if d in seen else None) for d in daily}})
    U = pd.DataFrame(rows).sort_values("net_lo", ascending=False)
    rng["branch"] = [fubon.branch_id(b, h) for b, h in zip(rng.broker_b, rng.bhid)]
    U = U.merge(rng[["branch", "net_lots"]].rename(columns={"net_lots": "range_net"}), on="branch", how="left")
    U.to_csv(out_dir / f"check_{code}.csv", index=False, encoding="utf-8-sig")
    sure = U[U.net_lo > 0]
    maybe = U[(U.net_lo <= 0) & (U.net_hi > 0)]
    say(f"確定三日累計為買超的分點（下界 > 0）：{len(sure)} 個")
    for r in sure.itertuples():
        say(f"   {r.name:<14} {r.cls:<6} 已知 {r.known_net:>+8,}  範圍 [{r.net_lo:+,}, {r.net_hi:+,}]  上榜 {r.days_seen} 天"
            + (f"  區間頁 {int(r.range_net):+,}" if pd.notna(r.range_net) else ""))
    say(f"可能是買超、但缺的天數無法確定（範圍跨 0）：{len(maybe)} 個")
    for r in maybe.itertuples():
        say(f"   {r.name:<14} {r.cls:<6} 已知 {r.known_net:>+8,}  範圍 [{r.net_lo:+,}, {r.net_hi:+,}]")
    say()

    # ---------- 3. 勾稽 A：逐日 ↔ 區間頁
    say("## 3. 勾稽 A：區間頁的數字是否落在逐日拼出的範圍內")
    bad = 0
    for r in rng.itertuples():
        u = U[U.branch == r.branch]
        if u.empty:
            lo = sum(b[0] for b in bnd.values()); hi = sum(b[1] for b in bnd.values())
        else:
            lo, hi = u.net_lo.iloc[0], u.net_hi.iloc[0]
        ok = lo <= r.net_lots <= hi
        bad += not ok
        if not ok:
            say(f"   ✗ {r.broker_name} 區間頁 {r.net_lots:+,} 不在 [{lo:+,}, {hi:+,}]")
    say(f"   區間頁 {len(rng)} 列，不一致 {bad} 列" + ("（全部吻合）" if not bad else ""))
    say()

    # ---------- 4. 勾稽 B：分點 → 官方（外資券商買賣超加總 vs 官方外資買賣超）
    say("## 4. 勾稽 B（分點 → 官方）與 C（官方 → 分點），單位：張")
    say("   日期        官方外資    外資券商(上榜)   差額     上榜外資券商")
    for d in days:
        mk, f_all, fxn, fdn, vol, close, _ = off[d]
        df = daily.get(d)
        if df is None:
            say(f"   {d}  官方 {f_all:+,.0f}  （富邦當日不可用）")
            continue
        fdf = df[df.cls == "外資"]
        vis = fdf.net_lots.sum()
        names = "、".join(f"{n}{v:+,}" for n, v in zip(fdf.broker_name, fdf.net_lots)) or "（無）"
        say(f"   {d}  {f_all:>+10,.0f}  {vis:>+12,}  {f_all - vis:>+9,.0f}   {names}")
        lo, hi = bnd[d]
        # C：官方外資買賣超很大，但前 15 名沒有任何外資券商 → 可疑（或外資透過本國券商下單）
        if f_all > hi and (fdf.net_lots > 0).sum() == 0:
            say(f"      C ⚠ 官方外資買超 {f_all:,.0f} 張 > 買超第 15 名 {hi:,.0f} 張，前 15 名卻沒有外資券商買超")
        if f_all < lo and (fdf.net_lots < 0).sum() == 0:
            say(f"      C ⚠ 官方外資賣超 {f_all:,.0f} 張 < 賣超第 15 名 {lo:,.0f} 張，前 15 名卻沒有外資券商賣超")
        # B：上榜外資券商的淨額方向和官方相反、且差距大
        if vis and f_all and (vis > 0) != (f_all > 0) and abs(vis - f_all) > max(abs(hi), abs(lo)) * 3:
            say(f"      B ⚠ 上榜外資券商淨 {vis:+,} 與官方外資 {f_all:+,.0f} 方向相反，差距超過合理範圍")
        if fdn:
            say(f"      （官方外資自營商 {fdn:+,.0f} 張，已含在官方外資內）")
        # 5. 成交量：前 15 名的買進張數不可能超過成交量
        if vol is not None:
            tb = df[df.side == "buy"].buy_lots.sum()
            if tb > vol:
                say(f"      ⚠ 買超前 15 名的買進合計 {tb:,} 張 > 當日成交量 {vol:,.0f} 張")
    say("   說明：外資也會透過本國券商下單，外資券商也有本國客戶，所以 B 只看方向與量級，不要求相等。")
    say()

    # ---------- 6. 「0」的來源
    say("## 5. 檢查有沒有顯示為 0 的分點")
    z = pd.concat([allb, rng.assign(day="range")], ignore_index=True)
    zeros = z[(z.net_lots == 0) | z.net_lots.isna() | ((z.buy_lots == 0) & (z.sell_lots == 0))]
    if zeros.empty:
        say("   富邦頁面上沒有任何買賣超為 0 或買賣都為 0 的分點（含外資券商）。")
    else:
        for r in zeros.itertuples():
            say(f"   {r.day} {r.side} {r.broker_name} 買 {r.buy_lots} 賣 {r.sell_lots} 買賣超 {r.net_lots}")
    tracked = code in cfg.broker_codes
    say(f"   twchip 每日追蹤的股票{'包含' if tracked else '不包含'} {code}"
        + ("" if tracked else "：網站上這檔股票沒有分點表；要追蹤需加入 TWCHIP_BROKER_CODES。"))

    say()
    say("請求次數：" + "、".join(f"{h} {n} 次" for h, n in fx.counts.items()))
    (out_dir / f"check_{code}.txt").write_text("\n".join(L) + "\n", encoding="utf-8")
    print(f"\n已寫入 {out_dir / f'check_{code}.txt'} 與 check_{code}.csv")


if __name__ == "__main__":
    main()
