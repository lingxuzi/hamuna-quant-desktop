"""通用盘中入场价格区间: 矩阵契约 + 两条撮合路径端到端。

用抽象合成策略 (非任何具体业务策略) 验证:
- entry_price_low/high 随信号延迟对齐;
- 区间内开盘直接成交、跌破下沿等上触、高于上沿等回落、全天未触达不买、缺分钟不买;
- 单侧边界 / NaN 无界;
- 涨停不买、开盘止盈、盘中止损、T+1;
- 未使用区间的旧策略行为不变。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import numpy as np
import polars as pl
import pytest

from app.backtest.engine import BacktestEngine, MatcherConfig
from app.backtest.matrix import (
    build_market_data_matrix,
    build_market_matrix_from_signals,
    make_signal_matrix,
)

START = date(2024, 1, 1)


def _panel(
    *,
    day1_ohlc: tuple[float, float, float, float] = (10.0, 10.3, 9.8, 10.1),
    day1_limit_up: bool = False,
) -> pl.DataFrame:
    rows = [
        (0, 10.0, 10.0, 10.0, 10.0, False),
        (1, *day1_ohlc, day1_limit_up),
        (2, 10.5, 10.6, 10.4, 10.5, False),
        (3, 10.4, 10.5, 10.3, 10.4, False),
        (4, 10.3, 10.4, 10.2, 10.3, False),
    ]
    return pl.DataFrame([
        {
            "symbol": "A",
            "name": "A",
            "date": START + timedelta(days=day),
            "open": o,
            "high": h,
            "low": lo,
            "close": c,
            "volume": 1_000.0,
            "amount": 1e6,
            "signal_limit_up": limit_up,
            "signal_limit_down": False,
        }
        for day, o, h, lo, c, limit_up in rows
    ])


def _market(panel: pl.DataFrame, *, low, high, entry_delay_bars: int = 1):
    market_data = build_market_data_matrix(panel)
    shape = market_data.shape
    entry = np.zeros(shape, dtype=np.uint8)
    entry[0, 0] = 1  # 第 0 天收盘决策
    low_arr = None if low is None else np.full(shape, np.nan, dtype=np.float32)
    high_arr = None if high is None else np.full(shape, np.nan, dtype=np.float32)
    if low_arr is not None:
        low_arr[0, 0] = low
    if high_arr is not None:
        high_arr[0, 0] = high
    signals = make_signal_matrix(
        shape,
        entry=entry,
        entry_price_low=low_arr,
        entry_price_high=high_arr,
    )
    return build_market_matrix_from_signals(
        market_data,
        signals,
        entry_delay_bars=entry_delay_bars,
        reference_price_fallback=False,
    )


class _MinuteRepo:
    def __init__(self, df: pl.DataFrame | None) -> None:
        self.df = df if df is not None else pl.DataFrame()

    def get_minute_by_dates(self, symbols, dates, asset_type="stock"):
        return self.df


def _minute_df(bars: list[tuple[float, float, float, float]]) -> pl.DataFrame:
    day = START + timedelta(days=1)
    return pl.DataFrame({
        "symbol": ["A"] * len(bars),
        "datetime": [
            datetime(day.year, day.month, day.day, 9, 30 + i) for i in range(len(bars))
        ],
        "open": [b[0] for b in bars],
        "high": [b[1] for b in bars],
        "low": [b[2] for b in bars],
        "close": [b[3] for b in bars],
        "volume": [100.0] * len(bars),
        "amount": [b[3] * 100.0 * 100 for b in bars],
    })


def _run(mode: str, matrix, df: pl.DataFrame | None, **config_kwargs):
    engine = BacktestEngine(repo=_MinuteRepo(df))  # type: ignore[arg-type]
    config_values = dict(
        matching="open_t+1",
        entry_fill="open_t+1",
        exit_fill="close_t",
        fees_pct=0,
        slippage_bps=0,
        max_positions=1,
        max_exposure_pct=1.0,
        initial_capital=100_000,
        max_hold_days=1,
    )
    config_values.update(config_kwargs)
    config = MatcherConfig(**config_values)
    if mode == "independent":
        return engine.simulate_independent_market_matrix(matrix, int(matrix.entry.sum()), config)
    return engine.simulate_market_matrix(matrix, config)


@pytest.mark.parametrize("mode", ["independent", "portfolio"])
def test_band_matches_contract_on_both_matchers(mode):
    cases = [
        # 开盘在区间内 → 按开盘价
        ([(10.02, 10.04, 10.0, 10.03)], 10.02, 0),
        # 低开未触达 → 后续分钟上触下沿 → 按下沿 10.00
        ([(9.95, 9.98, 9.94, 9.96), (9.97, 10.00, 9.96, 10.00)], 10.00, 0),
        # 高开未触达 → 后续分钟回落上沿 → 按上沿 10.05
        ([(10.10, 10.11, 10.08, 10.09), (10.07, 10.09, 10.05, 10.06)], 10.05, 0),
    ]
    for bars, expected_entry, _ in cases:
        matrix = _market(_panel(), low=10.0, high=10.05)
        # 区间随 entry_delay 从第 0 天对齐到第 1 天
        assert np.isnan(matrix.entry_price_low[0, 0])
        assert matrix.entry_price_low[1, 0] == pytest.approx(10.0)
        assert matrix.entry_price_high[1, 0] == pytest.approx(10.05)

        result = _run(mode, matrix, _minute_df(bars))
        assert len(result.trades) == 1
        trade = result.trades[0]
        assert trade.entry_price == pytest.approx(expected_entry)
        assert trade.entry_date == "2024-01-02"


@pytest.mark.parametrize("mode", ["independent", "portfolio"])
def test_band_never_touched_does_not_fall_back_to_close(mode):
    matrix = _market(_panel(), low=10.0, high=10.05)
    bars = [(10.20, 10.30, 10.15, 10.25), (10.25, 10.40, 10.20, 10.30)]
    result = _run(mode, matrix, _minute_df(bars))
    assert result.trades == []
    assert result.stats["execution"]["buy_entry_band_not_hit"] == 1


@pytest.mark.parametrize("mode", ["independent", "portfolio"])
def test_band_missing_minute_data_skips_entry(mode):
    matrix = _market(_panel(), low=10.0, high=10.05)
    result = _run(mode, matrix, None)
    assert result.trades == []
    assert result.stats["execution"]["buy_entry_band_no_minute"] == 1


@pytest.mark.parametrize("mode", ["independent", "portfolio"])
def test_band_single_side_lower_bound(mode):
    matrix = _market(_panel(), low=10.05, high=None)
    # 单侧下界: 开盘 10.10 已在区间内, 直接按开盘价成交
    result = _run(mode, matrix, _minute_df([(10.10, 10.15, 10.08, 10.12)]))
    assert len(result.trades) == 1
    assert result.trades[0].entry_price == pytest.approx(10.10)


@pytest.mark.parametrize("mode", ["independent", "portfolio"])
def test_band_skips_limit_up_locked_day(mode):
    panel = _panel(day1_ohlc=(10.2, 10.2, 10.2, 10.2), day1_limit_up=True)
    matrix = _market(panel, low=10.2, high=10.2)
    result = _run(mode, matrix, _minute_df([(10.2, 10.2, 10.2, 10.2)]))
    assert result.trades == []
    assert result.stats["execution"]["buy_limit_up"] >= 1


@pytest.mark.parametrize("mode", ["independent", "portfolio"])
def test_band_entry_respects_t1_and_open_profit_exit(mode):
    panel = pl.DataFrame([
        {
            "symbol": "A", "name": "A", "date": START + timedelta(days=day),
            "open": o, "high": h, "low": lo, "close": c,
            "volume": 1_000.0, "amount": 1e6,
            "signal_limit_up": False, "signal_limit_down": False,
        }
        for day, (o, h, lo, c) in enumerate([
            (10.0, 10.0, 10.0, 10.0),
            (10.10, 10.80, 10.00, 10.70),
            (10.50, 10.60, 10.40, 10.50),
        ])
    ])
    matrix = _market(panel, low=10.0, high=10.05)
    # 第 1 天分钟先下探触及 10.00 买入; 当日最高 10.80 不得在当天卖出 (T+1)
    df = _minute_df([(10.20, 10.80, 10.05, 10.70), (10.70, 10.75, 10.00, 10.10)])
    result = _run(mode, matrix, df, exit_on_profit_open=True, max_hold_days=None)
    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.entry_date == "2024-01-02"
    assert trade.exit_date == "2024-01-03"
    assert trade.exit_reason == "take_profit_open"
    assert trade.exit_price == pytest.approx(10.50)


@pytest.mark.parametrize("mode", ["independent", "portfolio"])
def test_band_entry_intraday_stop_loss(mode):
    panel = pl.DataFrame([
        {
            "symbol": "A", "name": "A", "date": START + timedelta(days=day),
            "open": o, "high": h, "low": lo, "close": c,
            "volume": 1_000.0, "amount": 1e6,
            "signal_limit_up": False, "signal_limit_down": False,
        }
        for day, (o, h, lo, c) in enumerate([
            (10.0, 10.0, 10.0, 10.0),
            (10.02, 10.06, 9.98, 10.04),
            (10.0, 10.1, 9.4, 9.5),
        ])
    ])
    matrix = _market(panel, low=10.0, high=10.05)
    result = _run(
        mode, matrix, _minute_df([(10.02, 10.04, 10.0, 10.03)]),
        stop_loss_pct=0.05, max_hold_days=None,
    )
    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.exit_reason == "stop_loss"
    assert trade.exit_date == "2024-01-03"
    assert trade.exit_price == pytest.approx(10.02 * 0.95)


def test_scan_single_side_upper_bound():
    scan = BacktestEngine._scan_minute_entry_band
    bars = np.array([[10.10, 10.12, 10.04, 10.09]], dtype=np.float64)
    # 仅上界: 开盘高于上界, 回落触及上界按上界成交
    assert scan(bars, None, 10.05) == pytest.approx(10.05)
    # 仅上界: 开盘低于上界视为已在区间内 (上界无约束下侧), 按开盘成交
    assert scan(bars, None, 10.20) == pytest.approx(10.10)
    # 仅下界: 开盘低于下界且大阳线未触达下界
    assert scan(np.array([[9.5, 9.8, 9.4, 9.7]]), 10.2, None) is None
    assert scan(bars, 10.05, 10.04) is None


def test_ai_validator_accepts_framework_risk_param_ids():
    from app.strategy.ai_generator import AIStrategyGenerator

    code = '''
def compute_signals(market):
    return make_signal_matrix(market.shape)
'''
    meta = {"params": [
        {"id": "stop_loss", "label": "止损", "type": "float", "default": 0.05, "min": 0.01, "max": 0.2, "step": 0.01},
        {"id": "max_hold_days", "label": "持有", "type": "int", "default": 5, "min": 1, "max": 30, "step": 1},
    ]}
    AIStrategyGenerator._validate_params_used(code, meta)  # 不应抛错
    meta["params"].append(
        {"id": "unused_window", "label": "窗口", "type": "int", "default": 5, "min": 1, "max": 30, "step": 1}
    )
    with pytest.raises(ValueError, match="参数未使用"):
        AIStrategyGenerator._validate_params_used(code, meta)
