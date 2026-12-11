"""AI 生成策略的两道生成期闸: 选股逻辑不能是空壳、评分字段必须是真列。"""
from __future__ import annotations

import pytest

from app.strategy.ai_generator import AIStrategyGenerator

POLARS_HEAD = '''
import polars as pl

META = {
    "id": "ai_guarded", "name": "守门", "description": "d", "tags": [],
    "asset_types": ["stock"], "timeframes": ["1d"],
    "params": [], "scoring": %s, "order_by": "score",
    "descending": True, "limit": 100,
}

EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["signal_n_day_high"]
EXIT_SIGNALS = []
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 20

RULES = """
1. 规则一
"""

def filter(df: pl.DataFrame, params: dict) -> pl.Expr:
    %s
'''

EMPTY_FILTER = "return pl.lit(True)"
REAL_FILTER = 'return pl.col("signal_n_day_high")'


def _polars_code(scoring: str, body: str) -> str:
    return POLARS_HEAD % (scoring, body)


def test_empty_filter_is_rejected_and_triggers_repair() -> None:
    """照抄模板的 pl.lit(True) = 选全市场 → 每个策略回测结果都一样, 必须拦下。"""
    generator = AIStrategyGenerator()

    result = generator.validate_code(_polars_code("{}", EMPTY_FILTER))

    assert result["valid"] is False
    assert "选股逻辑为空" in (result["error"] or "")
    assert AIStrategyGenerator.needs_structural_repair(result), "空壳策略要交回模型重写"


def test_real_filter_passes_the_empty_guard() -> None:
    generator = AIStrategyGenerator()

    result = generator.validate_code(_polars_code("{}", REAL_FILTER))

    assert result["valid"] is True, result["error"]


def test_nested_scoring_shape_is_rejected_with_shape_hint() -> None:
    """模型爱写 {"features": {...}} / {"weights": {...}} → 报错要说明正确形状。"""
    generator = AIStrategyGenerator()
    nested = '{"features": {"ma20_bias": 1.0}}'

    result = generator.validate_code(_polars_code(nested, REAL_FILTER))

    assert result["valid"] is False
    error = result["error"] or ""
    assert "权重必须是非负有限数值" in error
    assert "扁平的" in error, "报错要告诉模型正确形状"
    assert AIStrategyGenerator.needs_structural_repair(result)


def test_matrix_scoring_accepts_real_enriched_columns() -> None:
    """macd_hist 是真实 enriched 列 —— 矩阵策略也该能用 (之前被短名单判成不可用)。"""
    from app.strategy.ai_generator import _MATRIX_SCORING_FIELDS, _POLARS_SCORING_FIELDS

    assert _MATRIX_SCORING_FIELDS == _POLARS_SCORING_FIELDS
    for field in ("macd_hist", "macd_dif", "macd_dea", "vol_ratio_5d", "turnover_rate"):
        assert field in _MATRIX_SCORING_FIELDS, field


def test_unknown_scoring_field_error_lists_allowed_fields() -> None:
    generator = AIStrategyGenerator()

    result = generator.validate_code(
        _polars_code('{"price_trend": 1.0}', REAL_FILTER)
    )

    assert result["valid"] is False
    error = result["error"] or ""
    assert "price_trend" in error
    assert "可用字段" in error, "要把可用字段列出来, 模型才不会继续编字段名"
