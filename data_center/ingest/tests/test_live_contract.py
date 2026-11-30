"""实时快照契约自检 —— 钉死 ingest 输出与 backend eltdx provider 逐字一致。

serve 端 (realtime.go) 原样透传 body, 客户端 center provider 按 provider 契约
消费。所以这里断言的是「键名 / 单位 / 小数制」三者, 而不是数值本身。任何改动
映射的地方都会让这些断言失败, 强迫同步改 backend 或认账口径变更。
"""

from __future__ import annotations

from types import SimpleNamespace as NS

from ingest.live import quotesrv


def _rank_row():
    # RealtimeRankRow: 顶层 last_price/volume_hand/amount, raw=CategoryQuoteRecord
    raw = NS(
        pre_close_price=10.0, open_price=10.2, high_price=10.8,
        low_price=9.9, total_hand=1234.6, amount=1.26e7,
    )
    return NS(
        full_code="sh600519", name="贵州茅台",
        last_price=10.5, pre_close=10.0, volume_hand=1234.9, amount=1.27e7, raw=raw,
    )


def test_snapshot_record_shape():
    rec = quotesrv._map_snapshot_row(_rank_row())
    assert rec is not None
    assert set(rec) == {
        "symbol", "name", "last_price", "prev_close", "open", "high", "low",
        "volume", "amount", "change_pct", "change_amount", "amplitude",
        "turnover_rate", "timestamp", "session",
    }
    assert rec["symbol"] == "600519.SH"
    assert rec["volume"] == 1234 and isinstance(rec["volume"], int)  # 整数手
    # change_pct 小数制: (10.5-10.0)/10.0 = 0.05
    assert abs(rec["change_pct"] - 0.05) < 1e-9
    assert abs(rec["change_amount"] - 0.5) < 1e-9
    # amplitude=(high-low)/prev=(10.8-9.9)/10.0
    assert abs(rec["amplitude"] - 0.09) < 1e-9
    assert rec["turnover_rate"] is None and rec["timestamp"] is None and rec["session"] is None


def test_quote_snapshot_row_shape():
    # QuoteSnapshot: 无 raw, pre_close 走 pre_close_price? 这里顶层直接给 pre_close
    row = NS(
        full_code="sz000001", name="平安银行",
        last_price=12.0, pre_close=11.8, volume_hand=None, amount=None,
        pre_close_price=11.8, open_price=11.9, high_price=12.1, low_price=11.7,
        total_hand=500.0,
    )
    rec = quotesrv._map_snapshot_row(row)
    assert rec is not None and rec["symbol"] == "000001.SZ"
    assert rec["volume"] == 500  # 回退 raw/total_hand
    assert abs(rec["change_pct"] - (0.2 / 11.8)) < 1e-9


def test_zero_price_dropped():
    row = NS(full_code="sh600000", name="x", last_price=0.0, pre_close=10.0,
             volume_hand=0, amount=0, raw=NS())
    assert quotesrv._map_snapshot_row(row) is None


def test_depth_entry_shape():
    lv = lambda p, v: NS(price=p, volume=v)  # noqa: E731
    row = NS(
        full_code="sh600519",
        buy_levels=[lv(10.4, 300), lv(10.3, 500)],
        sell_levels=[lv(10.5, 200), lv(10.6, 400)],
    )
    entry = quotesrv._depth_entry(row)
    assert entry is not None
    assert entry.pop("symbol") == "600519.SH"
    assert set(entry) == {"bid_prices", "bid_volumes", "ask_prices", "ask_volumes", "timestamp"}
    assert entry["bid_prices"] == [10.4, 10.3]
    assert entry["bid_volumes"] == [300, 500]
    assert entry["ask_prices"] == [10.5, 10.6]
    assert entry["timestamp"] is None


def test_depth_entry_dropped_without_both_sides():
    lv = lambda p, v: NS(price=p, volume=v)  # noqa: E731
    assert quotesrv._depth_entry(NS(full_code="sh600519", buy_levels=[lv(1, 1)], sell_levels=[])) is None
