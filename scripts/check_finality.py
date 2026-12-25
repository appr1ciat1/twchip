"""存檔是不是官方定稿：把已發布的資料和官方現在的值逐日比對（docs/DESIGN.md §10）。唯讀，不改任何資料。

用法：python scripts/check_finality.py 起日 迄日 [--datasets inst_flows block_trades] [--every 1]
每個（日, 資料）印一行：存檔與現在的列數、少了幾列、多了幾列、數值不同幾列。
      python scripts/check_finality.py --fingerprint 日期   （此刻各資料的列數與雜湊，用來找定稿時間）
另外檢查「法人數字的差異能不能由存檔缺少的鉅額交易解釋」。repo 公開，只印彙總，不印個股。
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from twchip.config import Config  # noqa: E402
from twchip.http import Fetcher  # noqa: E402
from twchip.pipeline import default_sources  # noqa: E402
from twchip.rawstore import RawStore  # noqa: E402
from twchip.schemas import KEYS, conform  # noqa: E402
from twchip.store import Store  # noqa: E402

BLOCK_KEYS = ["code", "trade_type", "price", "volume_shares", "value_twd"]


def block_diff(old: pd.DataFrame, new: pd.DataFrame):
    """鉅額沒有自然主鍵，seq 會因插入新成交而移位，所以用內容做多重集合比對。"""
    def key(x):
        k = x[BLOCK_KEYS].astype(str)
        return pd.MultiIndex.from_frame(k.assign(n=k.groupby(BLOCK_KEYS).cumcount()))
    a, b = key(old), key(new)
    return new[~b.isin(a)], old[~a.isin(b)]


def table_diff(old: pd.DataFrame, new: pd.DataFrame, ds: str):
    vals = [c for c in old.columns if c not in KEYS[ds] and c != "name"]
    a, b = (x.set_index("code")[vals] for x in (old, new))
    both = a.index.intersection(b.index)
    x, y = a.loc[both], b.loc[both]
    ne = (x.astype(str) != y.astype(str)) & ~(x.isna() & y.isna())
    return a, b, list(both[ne.any(axis=1)]), [c for c in vals if ne[c].any()]


def fingerprint(d: date) -> int:
    """印出各資料此刻的列數與內容雜湊。同一天每小時跑一次，雜湊不再改變的時刻就是定稿時間。"""
    import hashlib
    from datetime import datetime
    from twchip.config import TPE
    cfg = Config()
    units, _ = default_sources(Fetcher(RawStore(cfg.data_dir), cfg.min_interval))
    print(f"{datetime.now(TPE):%m-%d %H:%M} 台北，資料日 {d}")
    for (ds, m), fn in units.items():
        try:
            p = fn(d)
        except Exception as e:  # noqa: BLE001
            print(f"  {ds}/{m:5} 失敗：{str(e)[:120]}")
            continue
        if p.no_data:
            print(f"  {ds}/{m:5} 無資料（{(p.extras or {}).get('stat')}）")
            continue
        if p.df.empty:
            print(f"  {ds}/{m:5} 空表（只有表頭，0 列）")
            continue
        df = conform(p.df, ds)
        h = hashlib.sha256(df.to_csv(index=False).encode()).hexdigest()[:10]
        col = {"quotes": "volume_shares", "inst_flows": "total_net", "foreign_holdings": "foreign_shares",
               "block_trades": "volume_shares"}[ds]
        print(f"  {ds}/{m:5} {len(df):5} 列  {h}  {col} 絕對值合計 {int(df[col].abs().sum())}")
    return 0


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == "--fingerprint":
        return fingerprint(date.fromisoformat(sys.argv[2]))
    ap = argparse.ArgumentParser()
    ap.add_argument("start", type=date.fromisoformat)
    ap.add_argument("end", type=date.fromisoformat)
    ap.add_argument("--datasets", nargs="*", default=["block_trades", "inst_flows"])
    ap.add_argument("--every", type=int, default=1, help="每幾個交易日取一天")
    a = ap.parse_args()
    cfg = Config()
    st = Store(cfg)
    units, _ = default_sources(Fetcher(RawStore(cfg.data_dir), cfg.min_interval))
    # 鉅額先做：法人的差異要拿來和缺少的鉅額對照
    todo = sorted((k for k in units if k[0] in a.datasets), key=lambda k: (k[0] != "block_trades", k))
    days = [a.start + timedelta(days=i) for i in range((a.end - a.start).days + 1)]
    days = [d for d in days if st.has_curated("quotes", "TWSE", d)][::a.every]
    tot: dict[str, list[int]] = {}
    for d in days:
        missing_blk = None
        for ds, m in todo:
            u, old = f"{ds}/{m}", st.read_curated(ds, m, d)
            if old is None:
                print(f"{d} {u:21} 沒有存檔")
                continue
            try:
                p = units[(ds, m)](d)
            except Exception as e:  # noqa: BLE001
                print(f"{d} {u:21} 重抓失敗：{str(e)[:160]}")
                continue
            if p.no_data or p.df.empty:
                n = len(old)
                print(f"{d} {u:21} 存檔 {n:4} 現在 無資料")
                t = tot.setdefault(u, [0, 0])
                t[0] += 1
                t[1] += n > 0
                continue
            new = conform(p.df, ds)
            if ds == "block_trades":
                add, gone = block_diff(old, new) if len(old) else (new, old)
                missing_blk = add.groupby("code")["volume_shares"].sum()
                share = add["volume_shares"].sum() / new["volume_shares"].sum()
                n = len(add) + len(gone)
                line = f"存檔 {len(old):4} 現在 {len(new):4} 少 {len(add):3} 多 {len(gone):3} 缺少股數占比 {share:.1%}"
            else:
                x, y, chg, cols = table_diff(old, new, ds)
                add, gone = y.index.difference(x.index), x.index.difference(y.index)
                n = len(add) + len(gone) + len(chg)
                line = f"存檔 {len(x):4} 現在 {len(y):4} 少 {len(add):3} 多 {len(gone):3} 數值不同 {len(chg):4}"
                if ds == "inst_flows" and n:
                    z = pd.Series(0, index=x.index.union(y.index))
                    dn = (y["total_net"].reindex(z.index).fillna(0) - x["total_net"].reindex(z.index).fillna(0)).astype(float)
                    dn = dn[dn != 0].abs()
                    flip = int(((x["total_net"].reindex(chg) > 0) != (y["total_net"].reindex(chg) > 0)).sum())
                    if len(dn):
                        line += f" 合計買賣超差：{len(dn)} 檔，中位 {dn.median() / 1000:.0f} 張，最大 {dn.max() / 1000:.0f} 張，方向相反 {flip} 檔"
                    if m == "TWSE" and missing_blk is not None:
                        touched = set(chg) | set(add) | set(gone)
                        line += f"；屬於缺少鉅額的股票 {len(touched & set(missing_blk.index))}/{len(touched)}"
                        # 法人多出來的買賣股數，不該超過該股缺少的鉅額股數
                        g = [c for c in touched & set(missing_blk.index) if c in x.index and c in y.index]
                        cols3 = ["fx_buy", "fx_sell", "trust_buy", "trust_sell", "ds_buy", "ds_sell", "dh_buy", "dh_sell"]
                        cols3 = [c for c in cols3 if c in x.columns]
                        dv = (y.loc[g, cols3].astype("Float64").fillna(0) - x.loc[g, cols3].astype("Float64").fillna(0)).max(axis=1)
                        fit = int((dv <= missing_blk.reindex(g).astype("Float64")).sum())
                        line += f"，差額不超過缺少的鉅額 {fit}/{len(g)}；其餘股票 {len(touched) - len(touched & set(missing_blk.index))}"
                elif chg:
                    line += f" 欄位 {'、'.join(cols)}"
            t = tot.setdefault(u, [0, 0])
            t[0] += 1
            t[1] += n > 0
            print(f"{d} {u:21} {line}", flush=True)
    print("\n彙總（與官方現值不同的天數／比對天數）")
    for u, (n, bad) in tot.items():
        print(f"{u:21} {bad}/{n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
