"""分钟落盘: 历史回补必须按 datetime 的日期分到对应分区。

回归自一次真实踩坑: polars 的 ``partition_by`` 只认列名, 传 Expr 会
``TypeError: 'Expr' object is not an instance of 'str'`` —— 分钟历史回补整段失败。
现在分区由 ``staging.StageWriter`` 统一负责, 这里断言端到端落到对的目录、列契约干净。
"""

from __future__ import annotations

from datetime import datetime

import polars as pl
import pytest

from ingest import contract
from ingest.fetchers import minute
from ingest.staging import StageWriter
from ingest.store import upsert_partition


def _frame(symbol: str, day: str, close: float) -> pl.DataFrame:
    rows = [{
        "symbol": symbol,
        "datetime": datetime.fromisoformat(f"{day} 09:3{m}:00"),
        "open": close, "high": close, "low": close, "close": close,
        "volume": 10.0, "amount": close * 10,
    } for m in range(2)]
    return contract.conform(pl.DataFrame(rows), contract.MINUTE)


@pytest.mark.parametrize("table", ["kline_minute", "kline_etf_minute"])
def test_history_partitions_by_date(tmp_path, table):
    writer = StageWriter(tmp_path, table)
    writer.add(_frame("600519.SH", "2026-11-26", 1700.0))
    writer.add(_frame("600519.SH", "2026-11-27", 1710.0))
    n = writer.commit()
    assert n == 4, f"应写 2 天 × 2 行 = 4 行, 实际 {n}"
    d26 = tmp_path / table / "date=2026-11-26" / "part.parquet"
    d27 = tmp_path / table / "date=2026-11-27" / "part.parquet"
    assert d26.exists() and d27.exists(), "两天的分区都要落盘"
    assert pl.read_parquet(d26).schema == contract.MINUTE, "分区列契约必须干净"
    assert pl.read_parquet(d27)["close"].to_list() == [1710.0, 1710.0]


@pytest.mark.parametrize("transient, formal", [
    ("intraday_minute", "kline_minute"),
    ("etf_intraday_minute", "kline_etf_minute"),
])
def test_commit_transient_to_formal(tmp_path, transient, formal):
    """收盘把当日瞬态分钟并入正式分区: 落进正式 date=当日, 幂等, 不碰历史。

    这是「手动项自动同步」的核心 —— 盘中只写瞬态, 收盘补齐正式当日分区,
    否则正式分钟永远差一天。
    """
    day = "2026-11-28"
    # 历史正式分区 (昨天): 并入后必须原样保留
    upsert_partition(tmp_path, formal, "2026-11-27", _frame("600519.SH", "2026-11-27", 1.0))

    # 瞬态当日分区
    writer = StageWriter(tmp_path, transient)
    writer.add(_frame("600519.SH", day, 9.9))
    writer.commit()

    merged = minute._commit_transient_to_formal(tmp_path, day)
    assert merged.get(formal) == 2, "当日应并入 2 行"

    formal_day = tmp_path / formal / f"date={day}" / "part.parquet"
    assert formal_day.exists(), "正式分区应出现当日"
    assert pl.read_parquet(formal_day)["close"].to_list() == [9.9, 9.9]
    # 历史分区不受影响
    hist_day = tmp_path / formal / "date=2026-11-27" / "part.parquet"
    assert pl.read_parquet(hist_day)["close"].to_list() == [1.0, 1.0]

    # 幂等: 再并一次, 行数不变
    again = minute._commit_transient_to_formal(tmp_path, day)
    assert again.get(formal) == 2


def test_commit_transient_skips_missing_day(tmp_path):
    """瞬态无当日分区时(停牌/空仓)不落任何正式文件。"""
    assert minute._commit_transient_to_formal(tmp_path, "2026-11-29") == {}
    assert not (tmp_path / "kline_minute").exists()



def test_sync_history_skips_failed_symbols(tmp_path, monkeypatch):
    """单只取数失败跳过, 其余照常 commit —— 不因一只超时丢掉整轮。"""
    def fake_fetch(client, sym, count, a, b):
        if sym == "BAD":
            raise RuntimeError("upstream timeout")
        return _frame(sym, "2026-11-27", 10.0)
    monkeypatch.setattr(minute, "_fetch_one", fake_fetch)
    monkeypatch.setattr(minute, "_WORKERS", 2)
    n = minute.sync_history(None, tmp_path, ["600519.SH", "BAD", "000001.SZ"])
    assert n == 4, f"两只成功 × 2 行 = 4 行, 实际 {n}"
    assert (tmp_path / "kline_minute" / "date=2026-11-27" / "part.parquet").exists()


def test_sync_history_all_failed_raises(tmp_path, monkeypatch):
    """全部失败 = 上游整体不可用, 如实报错 (让调度记 last_error)。"""
    def fake_fetch(client, sym, count, a, b):
        raise RuntimeError("upstream down")
    monkeypatch.setattr(minute, "_fetch_one", fake_fetch)
    monkeypatch.setattr(minute, "_WORKERS", 2)
    with pytest.raises(minute.ElTdxError):
        minute.sync_history(None, tmp_path, ["600519.SH", "000001.SZ"])


def test_sync_intraday_skips_failed_symbols(tmp_path, monkeypatch):
    """盘中轮询单只失败跳过 —— 一票拖垮整盘等于全市场丢一分钟。"""
    def fake_fetch(client, sym, count, a, b):
        if sym == "BAD":
            raise RuntimeError("upstream timeout")
        return _frame(sym, minute.cn_today().isoformat(), 10.0)
    monkeypatch.setattr(minute, "_fetch_one", fake_fetch)
    monkeypatch.setattr(minute, "_WORKERS", 2)
    written = minute.sync_intraday(None, tmp_path, ["600519.SH", "BAD"], [])
    assert written["intraday_minute"] == 2, "坏票跳过, 好票 2 行照常落盘"


def test_sync_intraday_all_failed_raises(tmp_path, monkeypatch):
    """盘中本轮全部失败 = 上游整体不可用, 上抛让调度记 last_error。"""
    def fake_fetch(client, sym, count, a, b):
        raise RuntimeError("upstream down")
    monkeypatch.setattr(minute, "_fetch_one", fake_fetch)
    monkeypatch.setattr(minute, "_WORKERS", 2)
    with pytest.raises(minute.ElTdxError):
        minute.sync_intraday(None, tmp_path, ["600519.SH", "000001.SZ"], [])


def test_minute_depth_is_pinned_to_upstream_hard_limit():
    """分钟窗口 = 上游硬上限, 不是可以调大的参数。

    2026-12-03 实测: sh600519 / sh510050 的 1 分钟线, max_pages 从 200 加到 800
    (翻 4 倍请求量) 返回仍是 21840 根 = 91 个交易日, 最早固定 2026-07-22;
    anchor_date 往前锚 (2023-12 / 2024-06) 直接返回 0 根。

    所以「分钟要 2 年」在现上游无法实现 —— 这个断言防止有人把 97 当成保守值
    调大, 那只会让翻页空转、耗时翻几倍却一根不多。
    """
    assert minute._MINUTE_HISTORY_DAYS == 97
    # 240 根/日 × 91 交易日 = 21840, 与实测返回根数一致
    assert minute._MINUTE_BARS_PER_DAY == 240
    # 窗口换算必须封顶, 传多大的 span_days 都不能超过上游上限
    assert minute._count_for_window(10**6) == 97 * 240
