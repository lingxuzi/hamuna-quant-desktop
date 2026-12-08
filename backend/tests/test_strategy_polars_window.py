"""polars_expr 策略声明 LOOKBACK_DAYS 后, filter() 拿到历史窗口而非当日切片。

回归: 筛选器/监控喂的是当日切片, 回测喂的是多日 panel —— 同一份
`rolling_mean(N).over("symbol")` 在两条路径上一个全 null (零信号)、一个正常,
AI 生成的跨日策略「回测有信号, 筛选器永远空」。声明 LOOKBACK_DAYS 后两边同口径。
"""
from __future__ import annotations

from datetime import date, timedelta

import polars as pl
import pytest

from app.strategy.column_guard import check_strategy_source
from app.strategy.engine import StrategyDataContext, StrategyDef, StrategyEngine

DAYS = [date(2026, 7, 1) + timedelta(days=i) for i in range(10)]
SYMBOLS = ["A", "B"]


def _panel() -> pl.DataFrame:
    """两只票各 10 天, 价格走势不同 —— rolling_mean 只在多日帧上有值。"""
    rows = []
    for i, d in enumerate(DAYS):
        rows.append({"symbol": "A", "date": d, "close": 10.0 + i})
        rows.append({"symbol": "B", "date": d, "close": 20.0 - i})
    return pl.DataFrame(rows)


def _strategy(sid: str, lookback: int, filter_fn) -> StrategyDef:
    return StrategyDef(
        meta={"id": sid, "params": [], "scoring": {}, "limit": 100},
        basic_filter={},
        entry_signals=[],
        exit_signals=[],
        stop_loss=None,
        trailing_stop=None,
        trailing_take_profit_activate=None,
        trailing_take_profit_drawdown=None,
        max_hold_days=None,
        filter_fn=filter_fn,
        filter_history_fn=None,
        lookback_days=lookback,
        source="ai",
        execution_backend="polars_expr",
    )


def _context(panel: pl.DataFrame, as_of: date, *, with_history: bool) -> StrategyDataContext:
    return StrategyDataContext(
        asset_type="stock",
        timeframe="1d",
        as_of=as_of,
        current=panel.filter(pl.col("date") == as_of),
        history=panel if with_history else None,
    )


def _ma_filter(df: pl.DataFrame, params: dict) -> pl.Expr:
    return pl.col("close") > pl.col("close").rolling_mean(3).over("symbol")


@pytest.mark.parametrize("as_of", [DAYS[5], DAYS[-1]])
def test_polars_window_matches_full_panel(as_of):
    """声明窗口后, 筛选器结果 == 回测在全量 panel 上算出的 as_of 行。"""
    panel = _panel()
    engine = StrategyEngine(strategy_dirs=[])
    sid = "ai_window"
    engine._strategies[sid] = _strategy(sid, 3, _ma_filter)

    expected = (
        panel.filter(_ma_filter(panel, {}))
        .filter(pl.col("date") == as_of)["symbol"]
        .to_list()
    )
    assert expected  # 前提: 全量 panel 上确实有命中

    result = engine.run(sid, _context(panel, as_of, with_history=True))
    assert sorted(r["symbol"] for r in result.rows) == sorted(expected)


def test_polars_without_window_sees_single_day_only():
    """未声明窗口 → 只有当日切片, rolling 全 null, 命中为空 (旧行为, 仍要能跑)。"""
    panel = _panel()
    engine = StrategyEngine(strategy_dirs=[])
    sid = "ai_no_window"
    engine._strategies[sid] = _strategy(sid, 1, _ma_filter)

    result = engine.run(sid, _context(panel, DAYS[-1], with_history=False))
    assert result.rows == []


def test_required_history_bars_widens_polars_window():
    """polars_expr 声明 LOOKBACK_DAYS 时按倍数加载窗口 (停牌股行数不足)。"""
    engine = StrategyEngine(strategy_dirs=[])
    engine._strategies["ai_window"] = _strategy("ai_window", 40, _ma_filter)
    engine._strategies["ai_plain"] = _strategy("ai_plain", 1, _ma_filter)

    assert engine.required_history_bars(["ai_window"]) == 80
    assert engine.required_history_bars(["ai_plain"]) == 1


CODE_TMPL = '''
import polars as pl

META = {{"id": "ai_x", "name": "x", "params": [], "scoring": {{}}}}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = []
EXIT_SIGNALS = []
{lookback}

def filter(df: pl.DataFrame, params: dict) -> pl.Expr:
    return {expr}
'''


def _check(lookback: str, expr: str) -> list[str]:
    return check_strategy_source(
        CODE_TMPL.format(lookback=lookback, expr=expr),
        "polars_expr",
        {"id": "ai_x"},
    )


def test_guard_rejects_cross_day_op_without_lookback():
    problems = _check("", 'pl.col("close").rolling_mean(3).over("symbol") > pl.col("close")')
    assert any("LOOKBACK_DAYS" in p for p in problems)


def test_guard_rejects_cross_day_op_without_over():
    problems = _check("LOOKBACK_DAYS = 5", 'pl.col("close").rolling_mean(3) > pl.col("close")')
    assert any(".over" in p for p in problems)


def test_guard_rejects_window_smaller_than_rolling():
    problems = _check("LOOKBACK_DAYS = 2", 'pl.col("close").rolling_mean(5).over("symbol") > pl.col("close")')
    assert any("LOOKBACK_DAYS" in p for p in problems)


def test_guard_accepts_declared_cross_day_op():
    assert _check("LOOKBACK_DAYS = 5", 'pl.col("close").rolling_mean(3).over("symbol") > pl.col("close")') == []


def test_guard_rejects_unbounded_cumulative_ops():
    """cum_*/ewm_* 是无限记忆: 有限窗口永远对不上回测全量 panel, 声明 LOOKBACK 也不行。"""
    problems = _check(
        "LOOKBACK_DAYS = 20",
        'pl.col("volume").cum_sum().over("symbol") > pl.col("amount")',
    )
    assert any("无限记忆算子" in p for p in problems)


def test_guard_rejects_unbounded_ewm():
    problems = _check(
        "LOOKBACK_DAYS = 60",
        'pl.col("close").ewm_mean(span=12).over("symbol") > pl.col("ma20")',
    )
    assert any("无限记忆算子" in p for p in problems)


def test_guard_counts_shift_depth_as_window_plus_one():
    """shift(5) 需要 6 行历史 (含当日), 声明 LOOKBACK_DAYS=5 不足。"""
    problems = _check(
        "LOOKBACK_DAYS = 5",
        'pl.col("close").shift(5).over("symbol") > pl.col("ma20")',
    )
    assert any("LOOKBACK_DAYS" in p for p in problems)

    assert _check(
        "LOOKBACK_DAYS = 6",
        'pl.col("close").shift(5).over("symbol") > pl.col("ma20")',
    ) == []


def test_guard_counts_default_shift_depth_as_two_rows():
    """无参 shift()/diff() 默认 n=1 → 需要 2 行; 声明 1 天不够。"""
    assert _check("", 'pl.col("close").diff().over("symbol") > 0') != []
    assert _check("LOOKBACK_DAYS = 1", 'pl.col("close").diff().over("symbol") > 0') != []
    assert _check("LOOKBACK_DAYS = 2", 'pl.col("close").diff().over("symbol") > 0') == []


def test_declared_history_bars_excludes_suspension_widening():
    """数据充足性提示要比声明窗口: 加载窗口含 ×2 停牌放宽, 比它会让用户白回填一倍。"""
    engine = StrategyEngine(strategy_dirs=[])
    engine._strategies["ai_window"] = _strategy("ai_window", 40, _ma_filter)

    assert engine.declared_history_bars(["ai_window"]) == 40
    assert engine.required_history_bars(["ai_window"]) == 80


def test_monitor_window_without_today_row_yields_nothing():
    """监控窗口必须含今日行: 排掉今日后跨日求值没有 as_of 行可读, 静默空结果。"""
    panel = _panel()
    engine = StrategyEngine(strategy_dirs=[])
    sid = "ai_window"
    engine._strategies[sid] = _strategy(sid, 3, _ma_filter)

    today = DAYS[-1]
    without_today = panel.filter(pl.col("date") != today)
    ctx = StrategyDataContext(
        asset_type="stock",
        timeframe="1d",
        as_of=today,
        current=panel.filter(pl.col("date") == today),
        history=without_today,
    )
    assert engine.run(sid, ctx).rows == []

    # 拼接今日实时行后恢复命中
    with_today = pl.concat(
        [without_today, ctx.current], how="diagonal_relaxed"
    )
    ctx.history = with_today
    assert engine.run(sid, ctx).rows
