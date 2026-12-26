"""「沒檢查到」不能算「通過」：每個測試對應一種曾經會無聲流出的錯誤（docs/DESIGN.md §4.8）。"""
import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

from tests.synth import Market, trading_days
from tests.test_pipeline import make
from twchip import calendar, cli
from twchip.checks import rules
from twchip.config import TPE
from twchip.site import build
from twchip.sources import Parsed

DAYS = trading_days(date(2026, 3, 2), 8)
D, PREV = DAYS[-1], DAYS[-2]
MK = Market(DAYS)


def at(d, h):
    return lambda: datetime.combine(d, datetime.min.time(), tzinfo=TPE) + timedelta(hours=h)


def run(tmp_path, faults=None, now=None, start=DAYS[0], waivers=None, holiday=None, end=D):
    p = make(tmp_path, MK, faults, now=now or at(D, 25))
    if waivers is not None:
        tmp_path.mkdir(parents=True, exist_ok=True)
        p.cfg.waivers_path = tmp_path / "w.json"
        p.cfg.waivers_path.write_text(json.dumps(waivers), encoding="utf-8")
    if holiday:
        p.cal.holidays[holiday] = "test:假日"
    p.run(start, end, fetch_holidays=False)
    return p


def unit(p, name, d=D):
    return p.store.read_quality(d)["units"][name]


def failed(u):
    return {c["id"] for c in u["checks"] if c["status"] == "fail" and c["level"] == "B"}


# ---------------------------------------------------------------- G8 空值
@pytest.mark.parametrize("ds,cols", [
    ("quotes", ["open", "high", "low", "close", "volume_shares", "value_twd"]),
    ("inst_flows", [f"{g}_{k}" for g in rules.GROUPS for k in ("buy", "sell", "net")] + ["total_net"]),
    ("foreign_holdings", ["foreign_shares"]),
])
def test_all_null_numbers_are_quarantined(tmp_path, ds, cols):
    def fault(mk):
        p = mk.parsed(ds, "TWSE", D)
        for c in cols:
            p.df[c] = pd.Series(pd.NA, index=p.df.index, dtype="Float64")
        return p
    u = unit(run(tmp_path, {(ds, "TWSE", D): fault}), f"{ds}/TWSE")
    assert u["status"] == "quarantined" and "G8" in failed(u), u


def test_few_untraded_stocks_do_not_trip_g8(tmp_path):
    """當日無成交的股票沒有開高低收，是正常的。"""
    def fault(mk):
        p = mk.parsed("quotes", "TWSE", D)
        p.df.loc[p.df.index[-4:], ["open", "high", "low", "close", "change"]] = float("nan")
        return p
    assert unit(run(tmp_path, {("quotes", "TWSE", D): fault}), "quotes/TWSE")["status"] == "published"


# ---------------------------------------------------------------- 前一日缺資料
def _drop(p, d, *datasets):
    for ds in datasets:
        p.store.curated_path(ds, "TWSE", d).unlink()


def _stale(mk):
    src = mk.parsed("foreign_holdings", "TWSE", PREV)
    return Parsed("foreign_holdings", "TWSE", src.df.assign(date=D), D)


@pytest.mark.parametrize("missing", [("foreign_holdings",), ("foreign_holdings", "inst_flows")])
@pytest.mark.parametrize("stale", [False, True])
def test_h3_still_works_when_previous_day_is_missing(tmp_path, missing, stale):
    """前一日缺漏時改用累計買賣超（或較低門檻）比對：正確資料照常發布，前一日的舊快照照樣擋下。"""
    p = run(tmp_path, end=PREV)
    _drop(p, PREV, *missing)
    p2 = run(tmp_path, {("foreign_holdings", "TWSE", D): _stale} if stale else None, start=D)
    u = unit(p2, "foreign_holdings/TWSE")
    assert u["status"] == ("quarantined" if stale else "published"), u
    h3 = next(c for c in u["checks"] if c["id"] == "H3")
    assert h3["status"] == ("fail" if stale else "pass"), h3


def test_unverifiable_h3_blocks_until_waived_or_repaired(tmp_path):
    """連缺兩天又沒有買賣超：無法檢查，不發布，並說明原因；補齊後自動恢復。"""
    p = run(tmp_path, end=PREV)
    for d in DAYS[-3:-1]:
        _drop(p, d, "foreign_holdings", "inst_flows")
    u = unit(run(tmp_path, start=D), "foreign_holdings/TWSE")
    assert u["status"] == "quarantined" and "無法檢查日期錯位" in u["detail"], u
    assert unit(run(tmp_path), "foreign_holdings/TWSE")["status"] == "published"


def test_first_day_of_history_is_not_blocked(tmp_path):
    assert unit(run(tmp_path), "foreign_holdings/TWSE", DAYS[0])["status"] == "published"


# ---------------------------------------------------------------- 日曆與告警
def test_trading_day_listed_as_holiday_raises_conflict(tmp_path, monkeypatch):
    p = run(tmp_path, holiday=DAYS[3])
    assert any(str(DAYS[3]) in i and "日曆矛盾" in i for i in p.overdue())
    assert not p.store.has_curated("quotes", "TWSE", DAYS[3])          # 確認日曆之前不發布
    monkeypatch.setitem(calendar.CONFIRMED_TRADING, str(DAYS[3]), "測試")       # 人工確認 → 恢復正常處理
    p = run(tmp_path, holiday=DAYS[3])
    assert p.store.has_curated("quotes", "TWSE", DAYS[3]) and p.overdue() == []


def test_real_holiday_is_confirmed_once(tmp_path):
    calls = []

    def closed(mk):
        calls.append(1)
        return Parsed("quotes", "TWSE", pd.DataFrame(), None, no_data=True)
    faults = {("quotes", m, DAYS[3]): closed for m in ("TWSE", "TPEX")}
    run(tmp_path, faults, now=at(DAYS[3], 20), holiday=DAYS[3])
    assert not calls                                     # 當天還沒過完，不下結論
    p = run(tmp_path, faults, holiday=DAYS[3])
    assert len(calls) == 2 and not any(str(DAYS[3]) in i for i in p.overdue())
    run(tmp_path, faults, holiday=DAYS[3])
    assert len(calls) == 2                               # 已確認過，不再請求


def test_old_unfinished_day_keeps_alerting(tmp_path):
    p = run(tmp_path)
    _drop(p, DAYS[1], "inst_flows")
    p.now = at(DAYS[1], 24 * 15)
    hit = [i for i in p.overdue() if f"{DAYS[1]} inst_flows/TWSE" in i]
    assert len(hit) == 1 and f"twchip backfill {DAYS[1]}" in hit[0], hit
    assert not any(str(DAYS[1]) in i for i in p.overdue(lookback_days=10))


# ---------------------------------------------------------------- 豁免
def test_waiver_without_count_needs_identical_detail(tmp_path):
    def short(n):
        def f(mk):
            p = mk.parsed("inst_flows", "TWSE", D)
            p.df = p.df.head(n)
            return p
        return {("inst_flows", "TWSE", D): f}
    g4 = next(c for c in unit(run(tmp_path / "a", short(40)), "inst_flows/TWSE")["checks"] if c["id"] == "G4")
    assert g4["status"] == "fail"
    w = {"date": str(D), "unit": "inst_flows/TWSE", "check": "G4", "max_n_bad": 0, "reason": "測試"}
    for i, (n, extra, want) in enumerate([(40, {"detail": g4["detail"]}, "published"),
                                          (5, {"detail": g4["detail"]}, "quarantined"),   # 惡化 → 失效
                                          (40, {}, "quarantined")]):                       # 沒記錄 detail → 無效
        p = run(tmp_path / f"b{i}", short(n), waivers=[{**w, **extra}])
        assert unit(p, "inst_flows/TWSE")["status"] == want, (n, extra)


# ---------------------------------------------------------------- 稽核
def audit(p, monkeypatch, units):
    import twchip.pipeline as pl
    monkeypatch.setattr(pl, "default_sources", lambda fx: (units, p.broker_fn))
    monkeypatch.setattr(cli, "datetime", SimpleNamespace(now=lambda tz=None: at(D, 25)()))
    return cli.cmd_audit(p.cfg, SimpleNamespace(n=500, days=90, seed=1))


def test_audit_fails_when_nothing_was_compared(tmp_path, monkeypatch, capsys):
    p = run(tmp_path / "a")
    for f in (p.cfg.curated_dir / "broker_top").rglob("*.parquet"):
        f.unlink()
    q = {("quotes", "TWSE"): p.units[("quotes", "TWSE")]}
    assert audit(p, monkeypatch, q) == 0
    gone = {("quotes", "TWSE"): lambda d: Parsed("quotes", "TWSE", pd.DataFrame(), None, no_data=True)}
    assert audit(p, monkeypatch, gone) == 1 and "空資料" in capsys.readouterr().out
    assert audit(make(tmp_path / "empty", MK), monkeypatch, q) == 1      # 抽不到樣本
    p.store.write_curated("block_trades", "TWSE", DAYS[2], pd.DataFrame(columns=["date", "market", "code", "seq"]))
    none = {("block_trades", "TWSE"): lambda d: Parsed("block_trades", "TWSE", pd.DataFrame(), None, no_data=True)}
    assert audit(p, monkeypatch, none) == 0                               # 兩邊都是「當日無鉅額」


def test_audit_ignores_null_vs_null_but_not_null_vs_value(tmp_path, monkeypatch, capsys):
    """當日無成交的股票沒有開高低收：空對空不是差異（曾讓每週稽核連續 7 週誤報）；空對有值仍是差異。"""
    px = ["open", "high", "low", "close", "change"]

    def untraded(mk):
        p = mk.parsed("quotes", "TWSE", D)
        p.df.loc[p.df.index[-4:], px] = float("nan")
        return p
    p = run(tmp_path, {("quotes", "TWSE", D): untraded})
    for f in (p.cfg.curated_dir / "broker_top").rglob("*.parquet"):
        f.unlink()
    monkeypatch.setattr(cli, "timedelta", lambda days: timedelta(days=0 if days == 1 else days))   # 讓 D 也進抽樣
    src = p.units[("quotes", "TWSE")]
    assert audit(p, monkeypatch, {("quotes", "TWSE"): src}) == 0, capsys.readouterr().out
    assert f"OK   quotes/TWSE {D}" in capsys.readouterr().out

    def now_traded(d):
        return MK.parsed("quotes", "TWSE", d)                 # 4 檔原本是空的，現在有值
    assert audit(p, monkeypatch, {("quotes", "TWSE"): now_traded}) == 1
    out = capsys.readouterr().out
    assert f"DIFF quotes/TWSE {D}：4 列不同" in out and "close" in out and "volume_shares" not in out

    def fewer(d):
        q = MK.parsed("quotes", "TWSE", d) if d != D else untraded(MK)
        q.df = q.df.iloc[2:]
        return q
    assert audit(p, monkeypatch, {("quotes", "TWSE"): fewer}) == 1
    assert "存檔 60 列、現在 58 列" in capsys.readouterr().out


# ---------------------------------------------------------------- 強制重抓
def _bad_total(mk):
    p = mk.parsed("inst_flows", "TWSE", D)
    p.df["total_net"] += 1
    return p


def test_failed_refetch_alerts_until_fixed_or_accepted(tmp_path):
    U = "inst_flows/TWSE"
    p = run(tmp_path)
    before = p.store.read_curated("inst_flows", "TWSE", D)

    def go(faults=None, force=False, waivers=None):
        q = make(tmp_path, MK, faults, now=at(D, 26))
        if waivers:
            q.cfg.waivers_path = tmp_path / "w.json"
            q.cfg.waivers_path.write_text(json.dumps(waivers), encoding="utf-8")
        q.run(D, D, fetch_holidays=False, force=force)
        return q, [i for i in q.overdue() if U in i]

    q, hit = go({("inst_flows", "TWSE", D): _bad_total}, force=True)
    assert len(hit) == 1 and "正式區仍是舊資料" in hit[0], hit          # 未滿 30 小時也要告警
    pd.testing.assert_frame_equal(q.store.read_curated("inst_flows", "TWSE", D), before)
    q, hit = go()                                                       # 每小時的一般排程不可把記號洗掉
    u = unit(q, U)
    assert len(hit) == 1 and u["status"] == "quarantined" and "F3" in failed(u)
    w = {"date": str(D), "unit": U, "check": "KEEP", "max_n_bad": 0, "reason": "測試"}
    assert go(waivers=[{**w, "detail": u["kept_old"]}])[1] == []         # 人工確認沿用舊資料
    assert len(go(waivers=[{**w, "detail": "別的原因"}])[1]) == 1
    q, hit = go(force=True)                                             # 重抓成功 → 解除
    assert hit == [] and unit(q, U)["status"] == "published"


@pytest.mark.parametrize("bad", [["1101"], ["1101", "1102", "6101"]])
def test_failed_broker_refetch_keeps_old_rows_and_alerts(tmp_path, bad):
    p = run(tmp_path)
    codes = p.cfg.broker_codes
    before = p.store.read_curated("broker_top", "ALL", D)
    assert set(before["code"]) == set(codes)

    def broken(code):
        def f(mk):
            x = mk.broker(code, D)
            x.df = x.df[x.df["side"] == "buy"]
            return x
        return f

    def go(faults=None, force=False):
        q = make(tmp_path, MK, now=at(D, 26), broker_faults=faults)
        q.run(D, D, fetch_holidays=False, force=force)
        return q, [i for i in q.overdue() if "broker_top" in i]
    for force in (True, False):        # 第二輪是一般排程：不可把記號洗掉
        q, hit = go({(c, D): broken(c) for c in bad} if force else None, force)
        assert len(hit) == 1 and all(c in hit[0] for c in bad), hit
        pd.testing.assert_frame_equal(q.store.read_curated("broker_top", "ALL", D), before)
        assert set(q.store.read_curated("broker_top_summary", "ALL", D)["code"]) == set(codes)
    assert go(force=True)[1] == []


# ---------------------------------------------------------------- 網站
def test_rank_lists_missing_days(tmp_path):
    p = run(tmp_path)
    _drop(p, DAYS[-3], "inst_flows")
    for ds in ("quotes", "inst_flows"):                     # 兩個市場都沒有的日子：行情也看不到，要靠日曆
        for m in ("TWSE", "TPEX"):
            p.store.curated_path(ds, m, DAYS[-4]).unlink()
    build(p.cfg, tmp_path / "site")
    r = {w: json.loads((tmp_path / f"site/data/rank_{w}.json").read_text(encoding="utf-8")) for w in (1, 5)}
    assert r[1]["missing"] == {}
    assert r[5]["missing"] == {"TWSE": [str(DAYS[-4]), str(DAYS[-3])], "TPEX": [str(DAYS[-4])]}


# ---------------------------------------------------------------- 定稿時間
def _with_blocks(tmp_path, h, fn, start=D):
    p = make(tmp_path, MK, now=at(D, h))
    p.units[("block_trades", "TWSE")] = fn
    p.run(start, D, fetch_holidays=False)
    return p


def _blank(d):
    """官方收盤前的回應：stat OK、有表頭、0 列。"""
    return Parsed("block_trades", "TWSE", pd.DataFrame(columns=["date", "market", "seq", "code"]), d,
                  extras={"reported_total_shares": 0, "reported_total_value": 0, "total_rows": 1})


def test_unsettled_units_are_not_requested_before_21(tmp_path):
    """16:17 的上市成交量、法人、鉅額都不是定稿（2026-11-09~12-24 連續 33 天）：21:00 前不抓，也不可誤判休市。"""
    run(tmp_path, end=PREV)
    asked = []
    p = make(tmp_path, MK, now=at(D, 20.9))
    for k, f in list(p.units.items()):
        p.units[k] = lambda d, k=k, f=f: asked.append(k) or f(d)
    p.units[("block_trades", "TWSE")] = lambda d: asked.append(("block_trades", "TWSE")) or _blank(d)
    p.run(D, D, fetch_holidays=False)
    assert asked == [("quotes", "TPEX")]                          # 上櫃行情當下即定稿
    p = make(tmp_path, MK, now=at(D, 21.3))
    p.run(D, D, fetch_holidays=False)
    st = {k: v["status"] for k, v in p.store.read_quality(D)["units"].items()}
    assert {k for k, v in st.items() if v == "published"} >= {"quotes/TWSE", "inst_flows/TWSE", "inst_flows/TPEX",
                                                              "foreign_holdings/TWSE", "broker_top/ALL"}, st


def test_waiting_is_not_evidence_of_closure(tmp_path):
    run(tmp_path, end=PREV)
    faults = {("quotes", "TPEX", D): lambda mk: Parsed("quotes", "TPEX", pd.DataFrame(), None, no_data=True)}
    p = make(tmp_path, MK, faults, now=at(D, 17))
    p.run(D, D, fetch_holidays=False)
    assert p.cal.status(D, at(D, 41)()).status == "expected"      # 上市還沒去抓，不可推定臨時休市


def test_blank_block_table_waits_until_next_day(tmp_path):
    run(tmp_path)
    U = "block_trades/TWSE"
    p = _with_blocks(tmp_path, 22, _blank)
    assert unit(p, U)["status"] == "not_published" and not p.store.has_curated("block_trades", "TWSE", D)
    p = _with_blocks(tmp_path, 25, _blank)                        # 隔日仍是空表 → 當日確實沒有
    assert unit(p, U)["status"] == "published" and p.store.read_curated("block_trades", "TWSE", D).empty

    def wrong_day(d):
        x = _blank(d)
        x.served_date = PREV
        return x
    p.store.curated_path("block_trades", "TWSE", D).unlink()
    assert unit(_with_blocks(tmp_path, 25, wrong_day), U)["status"] == "quarantined"


def test_force_only_refetches_named_datasets(tmp_path):
    run(tmp_path)
    asked = []
    p = make(tmp_path, MK, now=at(D, 26))
    for k, f in list(p.units.items()):
        p.units[k] = lambda d, k=k, f=f: asked.append(k[0]) or f(d)
    p.run(D, D, ["inst_flows"], force=True, fetch_holidays=False)
    assert set(asked) == {"inst_flows"}
