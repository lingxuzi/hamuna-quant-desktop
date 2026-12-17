"""AI 生成策略的两道生成期闸: 选股逻辑不能是空壳、评分字段必须是真列。"""
from __future__ import annotations

import asyncio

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
2. 规则二
3. 规则三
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


def test_single_wrapper_scoring_is_flattened() -> None:
    """模型爱写 {"features": {...}} / {"weights": {...}} → 无歧义时直接展平。"""
    generator = AIStrategyGenerator()
    nested = '{"features": {"ma20_bias": 1.0}}'

    result = generator.validate_code(_polars_code(nested, REAL_FILTER))

    assert result["valid"] is True, result["error"]
    assert result["meta"]["scoring"] == {"ma20_bias": 1.0}
    assert "features" not in result["code"]


def test_ambiguous_nested_scoring_is_rejected_with_shape_hint() -> None:
    """features 与 weights 同时出现时形状有歧义, 报错并说明正确形状。"""
    generator = AIStrategyGenerator()
    nested = '{"features": {"ma20_bias": 0.6}, "weights": {"ma20_bias": 0.4}}'

    result = generator.validate_code(_polars_code(nested, REAL_FILTER))

    assert result["valid"] is False
    error = result["error"] or ""
    assert "权重必须是非负有限数值" in error
    assert "扁平的" in error, "报错要告诉模型正确形状"
    assert AIStrategyGenerator.needs_structural_repair(result)


def test_scoring_repair_prompt_spells_out_flat_shape(monkeypatch) -> None:
    """回炉提示要直接给出扁平目标形状, 否则模型只会把嵌套换个写法。"""
    generator = AIStrategyGenerator()
    captured: dict[str, str] = {}

    async def fake_call_llm(prompt: str, _guide: str) -> str:
        captured["prompt"] = prompt
        return _polars_code('{"ma20_bias": 1.0}', REAL_FILTER)

    monkeypatch.setattr(generator, "_call_llm", fake_call_llm)
    code = _polars_code(
        '{"features": {"ma20_bias": 0.6}, "weights": {"ma20_bias": 0.4}}',
        REAL_FILTER,
    )
    broken = generator.validate_code(code)

    repaired = asyncio.run(generator.repair_code(code, broken["error"] or ""))

    assert repaired["valid"] is True, repaired["error"]
    assert "扁平字典" in captured["prompt"]
    assert '{"features": {...}}' in captured["prompt"]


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


MATRIX_CODE = '''
import numpy as np
from app.backtest.matrix import MarketDataMatrix, SignalMatrix, make_signal_matrix

META = {
    "id": "ai_matrix", "name": "矩阵", "description": "d",
    "asset_types": ["stock"], "timeframes": ["1d"], "params": [], "scoring": {},
    "order_by": "score", "descending": True, "limit": 100,
}
EXECUTION_BACKEND = "matrix_native"

class ExampleMatrixStrategy:
    def required_fields(self) -> frozenset[str]:
        return frozenset({"close"})

    def required_warmup_bars(self, params: dict) -> int:
        return 60

    def compute_signals(self, market: MarketDataMatrix, params: dict) -> SignalMatrix:
        return make_signal_matrix(market.shape)

MATRIX_STRATEGY = ExampleMatrixStrategy()
'''


def test_polars_expr_rejects_filter_history_mix() -> None:
    """引擎加载期只允许 polars_expr 定义 filter(); 生成期提前拦, 不等到加载才报。"""
    code = _polars_code("{}", REAL_FILTER) + '''

def filter_history(df: pl.DataFrame, params: dict) -> pl.DataFrame:
    return df
'''
    result = AIStrategyGenerator().validate_code(code)

    assert result["valid"] is False
    assert "不能定义 filter_history" in (result["error"] or "")
    assert AIStrategyGenerator.needs_structural_repair(result)


def test_matrix_native_rejects_expression_entrypoints() -> None:
    """matrix_native 不得混入 filter/filter_history/filter_minute_history。"""
    code = MATRIX_CODE + '''

def filter(df, params):
    return df
'''
    result = AIStrategyGenerator().validate_code(code)

    assert result["valid"] is False
    assert "must not declare" in (result["error"] or "")
    assert AIStrategyGenerator.needs_structural_repair(result)


def test_unrelated_registered_signal_is_rejected() -> None:
    """RSI 规则却引用布林信号: 能跑但和规则无关, 必须拦下回炉。"""
    code = _polars_code("{}", 'return pl.col("signal_boll_breakdown_lower")').replace(
        "signal_n_day_high", "signal_boll_breakdown_lower"
    ).replace(
        "1. 规则一\n2. 规则二\n3. 规则三",
        "1. RSI 低于 30 时买入\n2. 只做 A 股\n3. RSI 高于 70 时卖出",
    )

    result = AIStrategyGenerator().validate_code(code)

    assert result["valid"] is False
    assert "选股信号与规则不匹配" in (result["error"] or "")
    assert AIStrategyGenerator.needs_structural_repair(result)


def test_mismatch_repair_switches_to_matrix_when_not_locked(monkeypatch) -> None:
    gen = AIStrategyGenerator()
    captured: dict[str, str] = {}

    async def fake_call(prompt: str, _guide: str) -> str:
        captured["prompt"] = prompt
        return _polars_code("{}", REAL_FILTER)

    monkeypatch.setattr(gen, "_call_llm", fake_call)
    code = _polars_code("{}", 'return pl.col("signal_boll_breakdown_lower")').replace(
        "signal_n_day_high", "signal_boll_breakdown_lower"
    ).replace(
        "1. 规则一\n2. 规则二\n3. 规则三",
        "1. RSI 低于 30 时买入\n2. 只做 A 股\n3. RSI 高于 70 时卖出",
    )
    error = gen.validate_code(code)["error"] or ""

    asyncio.run(gen.repair_code(code, error))

    assert '改为 EXECUTION_BACKEND = "matrix_native"' in captured["prompt"]


def test_locked_polars_mismatch_repair_forbids_unrelated_signal(monkeypatch) -> None:
    gen = AIStrategyGenerator(execution_backend="polars_expr")
    captured: dict[str, str] = {}

    async def fake_call(prompt: str, _guide: str) -> str:
        captured["prompt"] = prompt
        return _polars_code("{}", REAL_FILTER)

    monkeypatch.setattr(gen, "_call_llm", fake_call)
    code = _polars_code("{}", 'return pl.col("signal_limit_up")').replace(
        "signal_n_day_high", "signal_limit_up"
    ).replace(
        "1. 规则一\n2. 规则二\n3. 规则三",
        "1. RSI 低于 30 时买入\n2. 只做 A 股\n3. RSI 高于 70 时卖出",
    )
    error = gen.validate_code(code)["error"] or ""

    asyncio.run(gen.repair_code(code, error))

    assert '保留 EXECUTION_BACKEND = "polars_expr"' in captured["prompt"]
    assert "无关信号" in captured["prompt"]
    assert '改为 EXECUTION_BACKEND = "matrix_native"' not in captured["prompt"]


def test_unused_declared_param_is_rejected() -> None:
    code = _polars_code("{}", REAL_FILTER).replace(
        '"params": []',
        '"params": [{"id": "threshold", "label": "阈值", "type": "float", '
        '"default": 1.5, "min": 0.1, "max": 5.0, "step": 0.1}]',
    )

    result = AIStrategyGenerator().validate_code(code)

    assert result["valid"] is False
    assert "参数未使用" in (result["error"] or "")
    assert AIStrategyGenerator.needs_structural_repair(result)


def test_placeholder_meta_is_rejected() -> None:
    code = _polars_code("{}", REAL_FILTER).replace('"守门"', '"占位策略名"')

    result = AIStrategyGenerator().validate_code(code)

    assert result["valid"] is False
    assert "模板占位元数据" in (result["error"] or "")
    assert AIStrategyGenerator.needs_structural_repair(result)


def test_unfenced_reasoning_is_stripped_before_code() -> None:
    raw = (
        "策略：先用均线判断趋势，再确认量能。\n"
        "这里展开说明为什么这样设计……\n"
        "import polars as pl\n"
        'META = {"id": "ai_x"}\n'
        "def filter(df, params):\n"
        '    return pl.col("signal_limit_up")\n'
    )

    extracted = AIStrategyGenerator._extract_code_block(raw)

    assert extracted.startswith("import polars as pl")
    assert "策略：先用均线" not in extracted


def test_dead_param_read_is_rejected() -> None:
    """params.get 赋给从不读取的局部变量不算使用 (假参数化绕过)。"""
    code = _polars_code("{}", (
        '_buy_mode = params.get("buy_mode", "amount")\n'
        '    _stop = params.get("stop_loss_pct", 0.05)\n'
        '    return pl.col("signal_n_day_high")'
    )).replace(
        '"params": []',
        '"params": ['
        '{"id": "buy_mode", "label": "买入方式", "type": "select", "default": "amount", '
        '"options": ["amount", "shares"]}, '
        '{"id": "stop_loss_pct", "label": "止损", "type": "float", "default": 0.05, '
        '"min": 0.0, "max": 0.5, "step": 0.01}]',
    )

    result = AIStrategyGenerator().validate_code(code)

    assert result["valid"] is False
    assert "buy_mode" in (result["error"] or "")
    assert "stop_loss_pct" in (result["error"] or "")
    assert AIStrategyGenerator.needs_structural_repair(result)
