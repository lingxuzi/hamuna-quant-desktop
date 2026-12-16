from __future__ import annotations

import pytest

from app.strategy.ai_generator import GUIDE_PATH, AIStrategyGenerator
from app.strategy.prompt_builder import build_step1, build_step2


def test_ai_strategy_generator_uses_compact_guide():
    assert GUIDE_PATH.name == "strategy-guide-compact.md"

    guide = AIStrategyGenerator()._get_guide()

    assert "AI 策略生成精简指南" in guide
    assert "策略示例" not in guide
    # 上限是防「提示词无限膨胀」, 不是精确预算: 评分字段形状/空壳 filter/矩阵轴序/
    # 分钟返回值这些模型反复犯的错对应的闸, 值得占这点长度 (7.5KB 出头仍是紧凑量级)。
    assert len(guide) < 8000


def test_missing_guide_fails_closed(monkeypatch, tmp_path):
    """打包漏收 prompts/ 时必须明确报错, 不能空着规范让模型瞎生成。"""
    from app.strategy import ai_generator

    monkeypatch.setattr(ai_generator, "GUIDE_PATH", tmp_path / "missing.md")

    with pytest.raises(RuntimeError, match="策略编写规范缺失"):
        ai_generator.AIStrategyGenerator()._get_guide()


def test_missing_step2_guide_fails_closed(monkeypatch, tmp_path):
    from app.strategy import prompt_builder

    monkeypatch.setattr(prompt_builder, "_DOCS_DIR", tmp_path)
    monkeypatch.setattr(prompt_builder, "_cache", {})

    with pytest.raises(RuntimeError, match="策略编写规范缺失"):
        prompt_builder.build_step2("META = {}", "改一下")


def test_guide_warns_against_hand_rolled_rolling_windows():
    """回归: 模型手搓 `np.cumsum` 差分算动态均线, 必然差一行 → 形状广播失败。

    实测报错 ``operands could not be broadcast together with shapes (43,5583) (44,5583)``,
    用户保存时只看到这句英文。指南必须点名 valid_rolling_* 这一组现成算子。
    """
    guide = AIStrategyGenerator()._get_guide()

    assert "valid_rolling_mean" in guide
    assert "cumsum" in guide


def test_build_step1_keeps_user_prompt_compact():
    prompt = build_step1(
        "测试策略",
        "测试描述",
        "long",
        "1. 收盘价站上 MA20\n2. 成交量放大\n3. RSI 不过热",
        "ai_test",
    )

    assert "# 步骤 1：根据规则生成完整策略" not in prompt
    assert "模式 A 框架" not in prompt
    assert "策略ID（必须使用此ID）：ai_test" in prompt
    assert len(prompt) < 1000


def test_build_step1_without_basic_filter_keeps_prompt_unchanged_shape():
    """basic_filter=None: 提示词不含默认基础过滤段 (既有行为零变化)。"""
    prompt = build_step1("测试策略", "测试描述", "long", "1. 规则", "")

    assert "默认基础过滤" not in prompt
    assert "策略规则：\n1. 规则" in prompt


def test_build_step1_injects_user_default_basic_filter():
    """basic_filter 传入: 提示词要求 META.basic_filter 严格采用用户默认值。"""
    bf = {
        "price_min": 3, "price_max": 100,
        "float_cap_min": 20e8, "float_cap_max": None,
        "exclude_st": False, "boards": ["沪主板", "深主板"],
    }

    prompt = build_step1("测试策略", "测试描述", "long", "1. 规则", "", basic_filter=bf)

    assert "默认基础过滤" in prompt
    assert "'price_min': 3" in prompt
    # Python 字面量语义 (True/False/None), 而非 JSON 的 true/false/null
    assert "'exclude_st': False" in prompt
    assert "'float_cap_max': None" in prompt
    assert "'boards': ['沪主板', '深主板']" in prompt


def test_build_step2_uses_runtime_meta_constraints():
    prompt = build_step2("META = {}", "调整参数和评分")

    assert "权重总和保持 1.0" in prompt
    assert "权重总和保持 100" not in prompt
    assert "filter()`、`filter_minute_history()` 或 `MATRIX_STRATEGY" in prompt
    assert "不得引入 `filter_history()`" in prompt
    assert "不得声明 `daily_history_bars`" in prompt
    assert "没有匹配信号时允许为空" in prompt
    assert "模块顶层字面量字典" in prompt


def test_matrix_backend_prompt_and_imports_are_supported():
    prompt = build_step1(
        "矩阵策略",
        "矩阵原生示例",
        "long",
        "收盘价站上 MA20",
        "ai_matrix",
        "matrix_native",
    )
    assert "执行后端：matrix_native" in prompt

    AIStrategyGenerator._validate_safety(
        "import numpy as np\n"
        "from app.backtest.matrix import MarketDataMatrix, SignalMatrix, make_signal_matrix\n"
    )


@pytest.mark.asyncio
async def test_generate_only_repairs_structural_output_once(monkeypatch):
    calls = 0

    async def fake_call_llm(self, user_prompt, guide):
        nonlocal calls
        calls += 1
        return "import polars as pl\n\ndef filter(df, params):\n    return pl.lit(True)"

    monkeypatch.setattr(AIStrategyGenerator, "_call_llm", fake_call_llm)

    result = await AIStrategyGenerator().generate("生成测试策略")

    assert calls == 2
    assert result["valid"] is False
    assert "找不到 META 字典" in result["error"]


def test_guide_does_not_bake_in_chasing_scoring_or_tight_stop_defaults():
    """回归: 模板默认值会被模型照抄; 不能把追高评分/紧止损写成所有策略的默认。"""
    guide = AIStrategyGenerator()._get_guide()
    assert '"ma20_bias": 0.6' not in guide
    assert "STOP_LOSS = -0.05" not in guide
    assert "追高" in guide
