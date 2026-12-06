"""分钟增量分批: 主批按众数末根 K, 落后票各自窄窗口。

实测 (2026-12-06): 5582/5584 只票末根 K 都是 2026-12-04 15:00, 两只
(301661.SZ 源侧只有 11-26 一根, 688121.SH 停牌) 把单窗口起点拖到 11-26,
全市场同步 42.9s; 按主批/落后批拆开后主批窗口只有 1 天, 实测 5.9s。
中心对这两只票本来就没有更多数据, 每次重拉是纯浪费。
"""
from __future__ import annotations

from datetime import datetime

from app.services.kline_sync import CN_TZ, _split_minute_batches


def _dt(y, m, d, h=15, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=CN_TZ)

def test_split_puts_mode_symbols_in_one_batch():
    """绝大多数票同一末根 K → 单批, 起点就是它 (不退到最落后的那只)。"""
    last = {"600519.SH": _dt(2026, 12, 4), "000001.SZ": _dt(2026, 12, 4)}
    batches = _split_minute_batches(
        last, ["600519.SH", "000001.SZ"], floor=_dt(2026, 11, 20),
    )
    assert batches == [(["600519.SH", "000001.SZ"], _dt(2026, 12, 4))]

def test_split_isolates_laggards_with_own_start():
    """两只落后票各自成批, 主批起点不受它们影响。"""
    last = {
        "600519.SH": _dt(2026, 12, 4),
        "000001.SZ": _dt(2026, 12, 4),
        "301661.SZ": _dt(2026, 11, 26, 9, 31),
        "688121.SH": _dt(2026, 12, 3),
    }
    batches = _split_minute_batches(
        last, list(last), floor=_dt(2026, 11, 20),
    )
    assert batches[0] == (["600519.SH", "000001.SZ"], _dt(2026, 12, 4))
    assert (["301661.SZ"], _dt(2026, 11, 26, 9, 31)) in batches
    assert (["688121.SH"], _dt(2026, 12, 3)) in batches
    assert len(batches) == 3

def test_split_symbols_without_local_data_join_main_batch():
    """本地无数据的票 (新上市) 没有末根 K, 跟着主批窗口一起拉。"""
    last = {"600519.SH": _dt(2026, 12, 4)}
    batches = _split_minute_batches(
        last, ["600519.SH", "301999.SZ"], floor=_dt(2026, 11, 20),
    )
    assert batches == [(["600519.SH", "301999.SZ"], _dt(2026, 12, 4))]

def test_split_symbols_stale_beyond_floor_do_not_pull_window_back():
    """末根 K 早于 floor 的票跟着主批走, 但不参与起点计算 (不能变多年回溯)。"""
    last = {"600519.SH": _dt(2026, 12, 4), "000002.SZ": _dt(2023, 1, 5)}
    batches = _split_minute_batches(
        last, list(last), floor=_dt(2026, 11, 20),
    )
    assert batches == [(["600519.SH", "000002.SZ"], _dt(2026, 12, 4))]

def test_split_empty_when_no_recent_data():
    """全部落在 floor 之前 → 返回空, 调用方退回全表最新。"""
    last = {"000002.SZ": _dt(2023, 1, 5)}
    assert _split_minute_batches(last, list(last), floor=_dt(2026, 11, 20)) == []
    assert _split_minute_batches({}, ["600519.SH"], floor=_dt(2026, 11, 20)) == []


def test_split_uses_one_group_query_not_per_symbol():
    """分批取末根 K 必须一次 GROUP BY 拿全量 —— 5584 只逐只查就是 5584 次扫描。"""
    from types import SimpleNamespace

    from app.services import kline_sync

    calls: list[str] = []

    class _Repo:
        def execute_all(self, sql, params=None):
            calls.append(sql)
            return [("600519.SH", datetime(2026, 12, 4, 15, 0))]

    out = kline_sync._minute_symbol_last_dts(
        _Repo(), ["600519.SH", "000001.SZ"], "stock",
    )

    assert len(calls) == 1
    assert "GROUP BY symbol" in calls[0]
    assert out == {"600519.SH": _dt(2026, 12, 4)}


def test_split_etf_uses_etf_minute_table():
    from app.services import kline_sync

    seen: list[str] = []

    class _Repo:
        def execute_all(self, sql, params=None):
            seen.append(sql)
            return []

    kline_sync._minute_symbol_last_dts(_Repo(), ["510300.SH"], "etf")
    assert "kline_etf_minute" in seen[0]
