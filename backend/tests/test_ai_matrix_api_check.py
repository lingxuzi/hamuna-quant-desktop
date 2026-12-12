"""AI 生成策略的矩阵 API 参数名校验 (#用户反馈: 生成的策略回测才炸)。

真实事故: 生成的策略写 ``make_signal_matrix(market.shape, entry=...,
scoring_features={...})`` —— 真实签名里没有这个参数, 静态校验全过, 存盘也过,
到回测才报 ``make_signal_matrix() got an unexpected keyword argument
'scoring_features'``。
"""
from __future__ import annotations

import numpy as np

from app.backtest.matrix import MarketDataMatrix, make_signal_matrix
from app.strategy.ai_generator import AIStrategyGenerator
from app.strategy.matrix_api_check import (
    API_ERROR_PREFIX,
    check_matrix_api_calls,
)

BROKEN = '''
import numpy as np
from app.backtest.matrix import MarketDataMatrix, SignalMatrix, make_signal_matrix, matrix_feature

META = {"id": "ai_broken", "name": "坏策略", "description": "d",
        "asset_types": ["stock"], "timeframes": ["1d"], "params": [], "scoring": {},
        "order_by": "score", "descending": True, "limit": 100}
EXECUTION_BACKEND = "matrix_native"

class BrokenMatrixStrategy:
    def required_fields(self):
        return frozenset({"close"})

    def required_warmup_bars(self, params):
        return 60

    def compute_signals(self, market, params):
        entry = market.close > 0
        return make_signal_matrix(
            market.shape,
            entry=entry.astype(np.uint8),
            scoring_features={"ma20_bias": market.close},
        )

MATRIX_STRATEGY = BrokenMatrixStrategy()
'''

OK_CODE = '''
import numpy as np
from app.backtest.matrix import MarketDataMatrix, SignalMatrix, make_signal_matrix, matrix_feature

META = {"id": "ai_ok", "name": "好策略", "description": "d",
        "asset_types": ["stock"], "timeframes": ["1d"], "params": [], "scoring": {},
        "order_by": "score", "descending": True, "limit": 100}
EXECUTION_BACKEND = "matrix_native"
RULES = """
1. 收盘价为正
2. 只做 A 股
3. 矩阵原生实现
"""

class OkMatrixStrategy:
    def required_fields(self):
        return frozenset({"close"})

    def required_warmup_bars(self, params):
        return 60

    def compute_signals(self, market, params):
        entry = market.close > 0
        return make_signal_matrix(market.shape, entry=entry.astype(np.uint8))

MATRIX_STRATEGY = OkMatrixStrategy()
'''


def test_flags_invented_keyword_argument() -> None:
    problems = check_matrix_api_calls(BROKEN)

    assert problems, "臆造的 scoring_features 参数必须被拦下"
    assert "scoring_features" in problems[0]
    assert "make_signal_matrix" in problems[0]
    assert "entry_signal_ids" in problems[0], "报错里要带真实签名, 模型才知道怎么改"


def test_accepts_correct_usage() -> None:
    assert check_matrix_api_calls(OK_CODE) == []


def test_flags_wrong_positional_count() -> None:
    code = '''
from app.backtest.matrix import make_signal_matrix
make_signal_matrix((2, 2), (2, 2))
'''
    problems = check_matrix_api_calls(code)
    assert problems
    assert "make_signal_matrix" in problems[0]


def test_flags_missing_required_argument() -> None:
    code = '''
from app.backtest.matrix import matrix_feature
matrix_feature()
'''
    problems = check_matrix_api_calls(code)
    assert problems
    assert "market" in problems[0]


def test_detects_alias_import() -> None:
    """from ... import make_signal_matrix as msm 也要能查出来。"""
    code = '''
from app.backtest.matrix import make_signal_matrix as msm
msm((2, 2), scoring_features={})
'''
    problems = check_matrix_api_calls(code)
    assert problems
    assert "make_signal_matrix" in problems[0]


def test_generation_validation_rejects_broken_code() -> None:
    """生成期校验: 坏代码必须被判无效, 且错误前缀触发自动修复。"""
    generator = AIStrategyGenerator(execution_backend="matrix_native")
    result = generator.validate_code(BROKEN)

    assert result["valid"] is False
    assert result["error"].startswith(API_ERROR_PREFIX)
    assert AIStrategyGenerator.needs_structural_repair(result), "该错误要交给模型自动改"


def test_generation_validation_accepts_good_code() -> None:
    generator = AIStrategyGenerator(execution_backend="matrix_native")
    result = generator.validate_code(OK_CODE)

    assert result["valid"] is True, result["error"]


def test_fixed_strategy_runs_on_synthetic_market() -> None:
    """修好的策略要真能跑: 合成一个小矩阵跑一次 compute_signals。"""
    days, symbols = 40, 3
    shape = (days, symbols)
    close = np.tile(np.linspace(10.0, 12.0, days, dtype=np.float32).reshape(days, 1), (1, symbols))
    fields = {
        name: np.full(shape, 1.0, dtype=np.float32)
        for name in ("ma5", "ma10", "ma20", "turnover_rate", "rsi_14", "momentum_5d")
    }
    market = MarketDataMatrix(
        timestamps=np.arange(days, dtype=np.int64),
        timestamp_labels=tuple(str(i) for i in range(days)),
        session_ids=np.arange(days, dtype=np.int32),
        symbols=tuple(f"{i:06d}.SZ" for i in range(symbols)),
        names=tuple(f"标的{i}" for i in range(symbols)),
        open=close.copy(),
        high=close.copy(),
        low=close.copy(),
        close=close.copy(),
        volume=np.full(shape, 1000.0, dtype=np.float32),
        tradable=np.ones(shape, dtype=bool),
        limit_up_locked=np.zeros(shape, dtype=bool),
        limit_down_locked=np.zeros(shape, dtype=bool),
        fields=fields,
    )

    signals = make_signal_matrix(market.shape, entry=(market.close > 0).astype(np.uint8))

    assert signals.entry.shape == shape
    assert signals.entry.dtype == np.uint8
