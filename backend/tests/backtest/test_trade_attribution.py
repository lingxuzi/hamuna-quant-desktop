"""成交归因: MAE/MFE、订单费用拆分、组合风险指标、基准对比指标。"""
from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import polars as pl

from app.backtest.engine import BacktestEngine, MatcherConfig, TradeRecord, _curve_risk_metrics
from app.backtest.strategy import _attach_benchmark_stats


def _panel() -> pl.DataFrame:
    start = date(2024, 1, 1)
    bars = [
        # date, open, high, low, close
        (0, 10.0, 10.0, 10.0, 10.0),
        (1, 10.0, 11.0, 8.5, 9.5),
        (2, 9.5, 11.5, 9.0, 11.0),
        (3, 11.0, 11.0, 11.0, 11.0),
    ]
    return pl.DataFrame([
        {
            "symbol": "A", "name": "A", "date": start + timedelta(days=offset),
            "open": o, "high": h, "low": low, "close": c,
            "volume": 100_000, "score": 1.0,
            "signal_limit_up": False, "signal_limit_down": False,
        }
        for offset, o, h, low, c in bars
    ]).sort(["symbol", "date"])


def _mask(panel: pl.DataFrame, days: set[int]) -> pl.Series:
    base = date(2024, 1, 1)
    return pl.Series(
        [(row["date"] - base).days in days for row in panel.select("date").iter_rows(named=True)],
        dtype=pl.Boolean,
    )


def test_trade_mae_mfe_and_order_breakdown():
    panel = _panel()
    config = MatcherConfig(
        matching="close_t",
        fees_pct=0.0002,
        commission_pct=0.0002,
        stamp_tax_pct=0.001,
        slippage_bps=5,
        initial_capital=100_000,
    )
    result = BacktestEngine(repo=None).simulate_portfolio(
        panel, _mask(panel, {0}), _mask(panel, {2}), config
    )

    assert len(result.trades) == 1
    trade = result.trades[0]
    # 统计区间 = 开仓次根到出场前一根 (第 1 根): high 11 / low 8.5
    assert abs(trade.mfe - 0.1) < 1e-9
    assert abs(trade.mae + 0.15) < 1e-9

    assert len(result.orders) == 2
    buy, sell = result.orders
    assert (buy["side"], sell["side"]) == ("BUY", "SELL")
    assert buy["qty"] == trade.shares
    assert buy["order_value"] == round(trade.shares * trade.entry_price, 2)
    # 买入: 佣金 + 滑点, 无印花税; 卖出: 三段都有
    assert buy["stamp_tax"] == 0
    assert buy["commission"] == round(buy["order_value"] * 0.0002, 2)
    assert buy["slippage_cost"] == round(buy["order_value"] * 0.0005, 2)
    assert sell["stamp_tax"] == round(sell["order_value"] * 0.001, 2)
    assert buy["status"] == sell["status"] == "FILLED"


def test_curve_risk_metrics_from_equity_curve():
    values = np.array([100.0, 110.0, 99.0, 105.0, 120.0, 108.0, 121.0])
    daily = values[1:] / values[:-1] - 1
    dates = [f"2024-01-{day:02d}" for day in range(1, 8)]
    trades = [
        TradeRecord(
            symbol="A", entry_date=date(2024, 1, 1), exit_date=date(2024, 1, 5),
            entry_price=10, exit_price=11, pnl_pct=0.1, duration=4, exit_reason="signal",
            entry_value=10_000, pnl_amount=1_000,
        ),
        TradeRecord(
            symbol="B", entry_date=date(2024, 1, 2), exit_date=date(2024, 1, 6),
            entry_price=10, exit_price=9.5, pnl_pct=-0.05, duration=4, exit_reason="signal",
            entry_value=10_000, pnl_amount=-500,
        ),
    ]

    stats = _curve_risk_metrics(values, daily, dates, trades, 100.0)

    assert stats["annual_vol"] > 0
    assert stats["downside_vol"] > 0
    # 最大回撤: 110 → 99
    assert stats["mdd_start"] == "2024-01-02"
    assert stats["mdd_end"] == "2024-01-03"
    assert stats["mdd_duration"] == 1
    # 两次回到前高都各有修复段, 取最长
    assert stats["max_drawdown_recover"] >= 1
    assert stats["monthly_return_dist"] == 1.0
    assert stats["best_month"] == stats["worst_month"]
    assert stats["profit_concentration"] == 1.0


def test_benchmark_alpha_beta_information_ratio():
    stats = {"total_return": 0.2}
    equity = [
        {"date": f"2024-01-{day:02d}", "value": value}
        for day, value in enumerate([100, 101, 102, 101, 104, 106], start=1)
    ]
    benchmark = [
        {"date": f"2024-01-{day:02d}", "close": value}
        for day, value in enumerate([100, 100.5, 101, 100.8, 102, 103], start=1)
    ]

    merged = _attach_benchmark_stats(stats, benchmark, equity)

    assert merged["benchmark_return"] == round(103 / 100 - 1, 4)
    assert merged["excess"] == merged["excess_return"]
    assert merged["beta"] > 1  # 策略波动放大
    assert "alpha" in merged
    assert "information_ratio" in merged
