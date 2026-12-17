"""AI 规范闸的回归: 入口签名、后端 import、矩阵静态契约、META 必填项。"""
from __future__ import annotations

import pytest

from app.strategy.ai_generator import AIStrategyGenerator

POLARS_BASE = '''import polars as pl

META = {
    "id": "ai_spec", "name": "规范", "description": "d",
    "asset_types": ["stock"], "timeframes": ["1d"], "params": [], "scoring": {},
    "order_by": "score", "descending": True, "limit": 100,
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
    return pl.col("signal_n_day_high")
'''

MATRIX_BASE = '''import numpy as np
from app.backtest.matrix import (
    MarketDataMatrix, SignalMatrix, make_signal_matrix, matrix_feature,
    valid_rolling_mean,
)

META = {
    "id": "ai_mx", "name": "矩阵", "description": "d",
    "asset_types": ["stock"], "timeframes": ["1d"], "params": [], "scoring": {},
}
EXECUTION_BACKEND = "matrix_native"
RULES = """
1. 规则一
2. 规则二
3. 规则三
"""

class ExampleMatrixStrategy:
    def required_fields(self) -> frozenset[str]:
        return frozenset({"close"})

    def required_warmup_bars(self, params: dict) -> int:
        return 60

    def compute_signals(self, market: MarketDataMatrix, params: dict) -> SignalMatrix:
        return make_signal_matrix(market.shape, entry=(market.close > 0))

MATRIX_STRATEGY = ExampleMatrixStrategy()
'''


def _validate(code: str) -> dict:
    return AIStrategyGenerator().validate_code(code)


def _assert_invalid(code: str, needle: str) -> None:
    result = _validate(code)
    assert result["valid"] is False, result
    assert needle in (result["error"] or ""), result["error"]
    assert AIStrategyGenerator.needs_structural_repair(result)


def test_bases_are_valid() -> None:
    assert _validate(POLARS_BASE)["valid"], _validate(POLARS_BASE)["error"]
    assert _validate(MATRIX_BASE)["valid"], _validate(MATRIX_BASE)["error"]


def test_polars_rejects_non_whitelisted_import() -> None:
    code = POLARS_BASE.replace("import polars as pl", "import polars as pl\nimport numpy as np")
    _assert_invalid(code, "不允许 import 'numpy'")


def test_matrix_rejects_polars_import() -> None:
    code = MATRIX_BASE.replace("import numpy as np", "import numpy as np\nimport polars as pl")
    _assert_invalid(code, "不允许 import 'polars'")


def test_filter_must_accept_two_positional_args() -> None:
    code = POLARS_BASE.replace(
        "def filter(df: pl.DataFrame, params: dict) -> pl.Expr:",
        "def filter(df: pl.DataFrame) -> pl.Expr:",
    )
    _assert_invalid(code, "2 个位置参数")


def test_filter_return_annotation_must_be_expr() -> None:
    code = POLARS_BASE.replace(
        "def filter(df: pl.DataFrame, params: dict) -> pl.Expr:",
        "def filter(df: pl.DataFrame, params: dict) -> pl.DataFrame:",
    )
    _assert_invalid(code, "返回类型应为")


def test_matrix_rejects_invented_market_attribute() -> None:
    code = MATRIX_BASE.replace("market.close > 0", "market.data > 0")
    _assert_invalid(code, "没有属性")


def test_matrix_rejects_unknown_feature() -> None:
    code = MATRIX_BASE.replace(
        "return make_signal_matrix(market.shape, entry=(market.close > 0))",
        "entry = matrix_feature(market, 'price_trend') > 0\n"
        "        return make_signal_matrix(market.shape, entry=entry)",
    )
    _assert_invalid(code, "price_trend")


def test_matrix_requires_feature_in_required_fields() -> None:
    code = MATRIX_BASE.replace(
        "return make_signal_matrix(market.shape, entry=(market.close > 0))",
        "entry = matrix_feature(market, 'turnover_rate') > 0\n"
        "        return make_signal_matrix(market.shape, entry=entry)",
    )
    _assert_invalid(code, "required_fields()")


def test_matrix_warmup_must_cover_rolling_window() -> None:
    code = MATRIX_BASE.replace(
        "return make_signal_matrix(market.shape, entry=(market.close > 0))",
        "ma = valid_rolling_mean(market.close, np.isfinite(market.close), 100)\n"
        "        return make_signal_matrix(market.shape, entry=(market.close > ma))",
    )
    _assert_invalid(code, "required_warmup_bars()")


def test_rules_require_three_non_empty_lines() -> None:
    code = POLARS_BASE.replace(
        'RULES = """\n1. 规则一\n2. 规则二\n3. 规则三\n"""',
        'RULES = """\n1. 只有一条\n"""',
    )
    _assert_invalid(code, "至少需要 3 条")


def test_params_require_label_type_and_default() -> None:
    code = POLARS_BASE.replace('"params": []', '"params": [{"id": "window"}]')
    _assert_invalid(code, "缺少非空 label")


def test_numeric_params_require_bounds_and_step() -> None:
    code = POLARS_BASE.replace(
        '"params": []',
        '"params": [{"id": "window", "label": "窗口", "type": "float", "default": 20}]',
    )
    _assert_invalid(code, "必须提供数值 min")


def test_select_params_require_options() -> None:
    code = POLARS_BASE.replace(
        '"params": []',
        '"params": [{"id": "mode", "label": "模式", "type": "select", "default": "a"}]',
    )
    _assert_invalid(code, "options")


def test_order_by_must_be_known_column() -> None:
    code = POLARS_BASE.replace('"order_by": "score"', '"order_by": "not_a_column"')
    _assert_invalid(code, "order_by")


def test_matrix_requires_all_protocol_methods() -> None:
    code = MATRIX_BASE.replace(
        "    def compute_signals(self, market: MarketDataMatrix, params: dict) -> SignalMatrix:\n"
        "        return make_signal_matrix(market.shape, entry=(market.close > 0))\n",
        "",
    )
    _assert_invalid(code, "compute_signals()")


def test_matrix_method_signature_is_checked() -> None:
    code = MATRIX_BASE.replace(
        "def compute_signals(self, market: MarketDataMatrix, params: dict) -> SignalMatrix:",
        "def compute_signals(self, market: MarketDataMatrix) -> SignalMatrix:",
    )
    _assert_invalid(code, "3 个位置参数")


def test_minute_signal_count_limit(tmp_path) -> None:
    from app.strategy import custom_signals

    custom_signals.save_one(tmp_path, {
        "id": "x", "name": "盘中信号", "kind": "entry", "timeframe": "intraday",
        "conditions": [{"left": "price", "op": "cross_up", "right": "field:vwap"}],
    })
    custom_signals.invalidate_intraday_cache()
    seven = ", ".join(['"csgi_x"'] * 7)
    code = f'''import polars as pl
META = {{"id": "ai_minute", "name": "分钟", "asset_types": ["stock"],
        "timeframes": ["1m"], "params": [], "scoring": {{}}}}
EXECUTION_BACKEND = "minute_filter"
ENTRY_SIGNALS = [{seven}]
EXIT_SIGNALS = []
RULES = """
1. 规则一
2. 规则二
3. 规则三
"""

def filter_minute_history(df, params):
    hit = df.filter(pl.col("csgi_x").fill_null(False))
    return hit.group_by("symbol").agg(
        close=pl.col("close").last(), last_datetime=pl.col("datetime").max())
'''
    result = AIStrategyGenerator(data_dir=tmp_path).validate_code(code)
    assert result["valid"] is False, result
    assert "最多 6 个" in (result["error"] or ""), result["error"]
    assert AIStrategyGenerator.needs_structural_repair(result)


def test_missing_asset_types_and_timeframes_is_rejected() -> None:
    code = POLARS_BASE.replace(
        '"asset_types": ["stock"], "timeframes": ["1d"], ', "",
    )
    _assert_invalid(code, "asset_types")


def test_polars_signal_count_limit() -> None:
    nine = ", ".join(['"signal_n_day_high"'] * 9)
    code = POLARS_BASE.replace(
        'ENTRY_SIGNALS = ["signal_n_day_high"]',
        f"ENTRY_SIGNALS = [{nine}]",
    )
    _assert_invalid(code, "最多 8 个")


def test_filter_empty_shell_not_masked_by_unrelated_helper() -> None:
    """文件里别处有 pl.col 不能掩盖 filter() 返回 pl.lit(True)。"""
    code = POLARS_BASE.replace(
        'def filter(df: pl.DataFrame, params: dict) -> pl.Expr:\n'
        '    return pl.col("signal_n_day_high")',
        'def helper(df: pl.DataFrame) -> pl.Expr:\n'
        '    return pl.col("signal_n_day_high")\n\n'
        'def filter(df: pl.DataFrame, params: dict) -> pl.Expr:\n'
        '    return pl.lit(True)',
    )
    _assert_invalid(code, "选股逻辑为空")


def test_filter_delegating_to_helper_is_allowed() -> None:
    code = POLARS_BASE.replace(
        'def filter(df: pl.DataFrame, params: dict) -> pl.Expr:\n'
        '    return pl.col("signal_n_day_high")',
        'def helper(df: pl.DataFrame) -> pl.Expr:\n'
        '    return pl.col("signal_n_day_high")\n\n'
        'def filter(df: pl.DataFrame, params: dict) -> pl.Expr:\n'
        '    return helper(df)',
    )
    result = _validate(code)
    assert result["valid"], result["error"]


def test_update_path_can_skip_new_meta_rules() -> None:
    """更新历史 AI 策略: 只校验运行期契约, 不因缺 RULES/asset_types 卡住。"""
    from app.strategy.ai_spec_check import validate_ai_strategy_spec

    code = POLARS_BASE.replace(
        'RULES = """\n1. 规则一\n2. 规则二\n3. 规则三\n"""\n',
        "",
    )
    meta = AIStrategyGenerator._extract_meta(code)

    with pytest.raises(ValueError, match="RULES"):
        validate_ai_strategy_spec(code, meta, "polars_expr")

    validate_ai_strategy_spec(code, meta, "polars_expr", strict_meta=False)


def test_unavailable_margin_field_error_explains_external_data() -> None:
    code = MATRIX_BASE.replace(
        "return make_signal_matrix(market.shape, entry=(market.close > 0))",
        'flag = matrix_feature(market, "is_margin_tradable")\n'
        "        return make_signal_matrix(market.shape, entry=(flag > 0))",
    )

    result = _validate(code)
    assert result["valid"] is False
    error = result["error"] or ""
    assert "is_margin_tradable" in error
    assert "两融标的" in error
    assert "不得编造字段名" in error
    assert AIStrategyGenerator.needs_structural_repair(result)
