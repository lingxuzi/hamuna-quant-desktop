"""EXIT_ON_PROFIT_OPEN: 持仓且非建仓日, 开盘价 > 买入价即按开盘价卖出。"""
from __future__ import annotations

from datetime import date, timedelta

import polars as pl

from app.backtest.engine import BacktestEngine, MatcherConfig
from app.strategy.engine import StrategyEngine


def _panel(overrides: dict[int, dict]) -> pl.DataFrame:
    start = date(2024, 1, 1)
    rows = []
    for i in range(3):
        patch = overrides.get(i, {})
        rows.append({
            "symbol": "A", "name": "A", "date": start + timedelta(days=i),
            "open": patch.get("open", 10.0),
            "high": patch.get("high", 10.0),
            "low": patch.get("low", 10.0),
            "close": patch.get("close", 10.0),
            "volume": 100_000,
            "signal_limit_up": False,
            "signal_limit_down": False,
        })
    return pl.DataFrame(rows)


def _entries(panel: pl.DataFrame) -> pl.Series:
    return pl.Series([True, False, False], dtype=pl.Boolean)


def _exits(panel: pl.DataFrame) -> pl.Series:
    return pl.Series([False, False, False], dtype=pl.Boolean)


def _config() -> MatcherConfig:
    return MatcherConfig(
        matching="close_t", fees_pct=0, slippage_bps=0, exit_on_profit_open=True,
    )


def test_portfolio_exits_at_open_when_open_above_entry():
    panel = _panel({1: {"open": 10.5, "high": 11.0, "low": 10.4, "close": 10.8}})
    result = BacktestEngine(repo=None).simulate_portfolio(
        panel, _entries(panel), _exits(panel), _config(),
    )
    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.exit_reason == "take_profit_open"
    assert trade.exit_price == 10.5
    assert str(trade.exit_date) == "2024-01-02"


def test_independent_exits_at_open_when_open_above_entry():
    panel = _panel({1: {"open": 10.5, "high": 11.0, "low": 10.4, "close": 10.8}})
    result = BacktestEngine(repo=None).simulate_independent_candidates(
        panel, _entries(panel), _exits(panel), _config(),
    )
    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.exit_reason == "take_profit_open"
    assert trade.exit_price == 10.5


def test_no_exit_when_open_not_above_entry():
    panel = _panel({
        1: {"open": 10.0, "high": 11.0, "low": 10.0, "close": 11.0},
        2: {"open": 10.0, "high": 10.6, "low": 9.9, "close": 10.5},
    })
    result = BacktestEngine(repo=None).simulate_portfolio(
        panel, _entries(panel), _exits(panel), _config(),
    )
    assert result.trades[0].exit_reason == "end"


def test_loader_reads_take_profit_and_exit_on_profit_open(tmp_path):
    custom = tmp_path / "strategies" / "custom"
    custom.mkdir(parents=True)
    (custom / "probe.py").write_text('''
import polars as pl

META = {
    "id": "custom_probe", "name": "探针", "description": "d", "tags": [],
    "asset_types": ["stock"], "timeframes": ["1d"], "params": [], "scoring": {},
}

STOP_LOSS = -0.10
TAKE_PROFIT = 0.08
EXIT_ON_PROFIT_OPEN = True

def filter(df: pl.DataFrame, params: dict) -> pl.Expr:
    return pl.lit(True)
''', encoding="utf-8")
    strategy = StrategyEngine(strategy_dirs=[custom]).get("custom_probe")
    assert strategy.take_profit == 0.08
    assert strategy.exit_on_profit_open is True
