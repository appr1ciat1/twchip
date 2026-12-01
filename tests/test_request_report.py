"""scripts/request_report.py：把請求日誌整理成每晚、每時段、公布時間。"""
import importlib.util
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

spec = importlib.util.spec_from_file_location("rr", Path(__file__).parents[1] / "scripts" / "request_report.py")
rr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rr)

URL = {"twse": "https://www.twse.com.tw/x", "tpex": "https://www.tpex.org.tw/x",
       "fubon": "https://fubon-ebrokerdj.fbs.com.tw/z/zc/zco/zco.djhtm"}


def recs():
    out = []

    def run(t_tpe, items, d="2026-11-09"):
        t = datetime(2026, 11, 9, 0, 0, tzinfo=rr.TPE) + t_tpe
        for i, (src, host, key) in enumerate(items):
            at = (t + timedelta(seconds=3 * i)).astimezone(timezone.utc).isoformat()
            out.append({"at": at, "source": src, "date": d, "key": key, "sha256": f"{src}{key}{at}", "url": URL[host]})

    h = lambda x, m=17: timedelta(hours=x, minutes=m)  # noqa: E731
    run(h(16), [("twse_mi", "twse", "a"), ("twse_t86", "twse", "a"), ("tpex_q", "tpex", "a"),
                ("fubon_zco", "fubon", "2330"), ("fubon_zco", "fubon", "2317")])
    run(h(17), [("fubon_zco", "fubon", "2330"), ("fubon_zco", "fubon", "2317")])
    run(h(21), [("fubon_zco", "fubon", str(c)) for c in range(20)])
    run(h(24), [("tpex_fh", "tpex", "a")])               # 隔天 00:17：上櫃外資持股
    return out


def test_report_tables():
    df = rr.frame(recs(), date(2026, 11, 9))
    assert df["run"].nunique() == 4
    assert set(df["evening"]) == {date(2026, 11, 9)}       # 00:17 歸到前一個晚上
    text = rr.report(df)
    assert "| evening | 富邦 | 櫃買 | 證交所 | 合計 |" in text and "| 2026-11-09 | 24 | 2 | 2 | 28 |" in text
    assert "| 24 | 0.0 | 1.0 | 0.0 | 1 |" in text      # 隔天 0 點排在最後
    # 富邦：21:17 發布，發布前探測 4 次
    assert "| 2026-11-09 | 24 | 3 | 21:17 | 4 |" in text
    # 上櫃外資持股的最後請求是隔天 00:17，顯示為 24:17
    assert "24:17" in text


def test_local_logs_both_formats(tmp_path):
    import json
    (tmp_path / "2026-11-09").mkdir()
    (tmp_path / "2026-11-09.jsonl").write_text(json.dumps(recs()[0]) + "\n")              # 舊格式
    (tmp_path / "2026-11-09" / "081700_1.jsonl").write_text(json.dumps(recs()[1]) + "\n")  # 新格式
    assert len(rr.read_local(tmp_path)) == 2


def test_publish_time_ignores_lookback_refetch():
    r = recs()
    late = dict(r[0]); late["at"] = "2026-11-13T08:17:00+00:00"; late["sha256"] = "late"   # 4 天後回頭重抓
    text = rr.report(rr.frame(r + [late], date(2026, 11, 9)))
    assert "| twse_mi | 1.0 | 16:17 |" in text
