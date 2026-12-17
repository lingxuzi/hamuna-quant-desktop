"""AI 策略生成: 实时信号目录、信号校验与锁定后端修复。"""
from __future__ import annotations

import asyncio

from app.services import ai_provider
from app.strategy import ai_generator, custom_signals
from app.strategy.ai_generator import AIStrategyGenerator

POLARS_TEMPLATE = '''"""策略"""
import polars as pl

META = {
    "id": "ai_catalog", "name": "目录测试", "description": "d", "tags": [],
    "asset_types": ["stock"], "timeframes": ["1d"],
    "params": [], "scoring": {}, "order_by": "score",
    "descending": True, "limit": 100,
}

EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = %s
EXIT_SIGNALS = []
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 20

RULES = """
1. 规则一
2. 规则二
3. 规则三
"""

def filter(df: pl.DataFrame, params: dict) -> pl.Expr:
    return %s
'''


def _code(entry_signals: list[str], body: str) -> str:
    return POLARS_TEMPLATE % (entry_signals, body)


def test_guide_appends_live_signal_catalog_from_data_dir(tmp_path) -> None:
    custom_signals.save_one(tmp_path, {
        "id": "my_sig", "name": "自定义", "kind": "entry", "enabled": True,
        "conditions": [{
            "left": "close", "op": ">", "right": "10", "leftDays": 0, "rightDays": 0,
        }],
    })

    guide = AIStrategyGenerator(data_dir=tmp_path)._get_guide()

    assert "## 当前可用信号" in guide
    assert "`csg_my_sig`" in guide
    assert "`signal_limit_up`" in guide


def test_custom_signal_in_catalog_is_accepted(tmp_path) -> None:
    custom_signals.save_one(tmp_path, {
        "id": "my_sig", "name": "自定义", "kind": "entry", "enabled": True,
        "conditions": [{
            "left": "close", "op": ">", "right": "10", "leftDays": 0, "rightDays": 0,
        }],
    })

    result = AIStrategyGenerator(
        execution_backend="polars_expr", data_dir=tmp_path
    ).validate_code(_code(["csg_my_sig"], 'pl.col("csg_my_sig").fill_null(False)'))

    assert result["valid"] is True, result["error"]


def test_unknown_entry_signal_is_rejected_and_repairable() -> None:
    gen = AIStrategyGenerator(execution_backend="polars_expr")

    result = gen.validate_code(
        _code(["signal_not_registered"], 'pl.col("signal_limit_up").fill_null(False)')
    )

    assert result["valid"] is False
    assert "不可用的信号" in (result["error"] or "")
    assert AIStrategyGenerator.needs_structural_repair(result)


def test_empty_filter_repair_prompt_asks_for_real_condition(monkeypatch) -> None:
    gen = AIStrategyGenerator(execution_backend="polars_expr")
    captured: dict[str, str] = {}

    async def fake_call(prompt: str, _guide: str) -> str:
        captured["prompt"] = prompt
        return _code(["signal_limit_up"], 'pl.col("signal_limit_up").fill_null(False)')

    monkeypatch.setattr(gen, "_call_llm", fake_call)
    bad = _code(["signal_limit_up"], "pl.lit(True)")
    broken = gen.validate_code(bad)

    repaired = asyncio.run(gen.repair_code(bad, broken["error"] or ""))

    assert repaired["valid"] is True, repaired["error"]
    assert "NotImplementedError" in captured["prompt"]
    assert "当前可用信号" in captured["prompt"]
    assert "filter_history" not in captured["prompt"]


def test_locked_polars_repair_keeps_backend(monkeypatch) -> None:
    gen = AIStrategyGenerator(execution_backend="polars_expr")
    captured: dict[str, str] = {}

    async def fake_call(prompt: str, _guide: str) -> str:
        captured["prompt"] = prompt
        return _code(["signal_limit_up"], 'pl.col("signal_limit_up").fill_null(False)')

    monkeypatch.setattr(gen, "_call_llm", fake_call)
    bad = _code([], 'pl.col("close") > 0')

    repaired = asyncio.run(
        gen.repair_code(bad, "生成结果导不出 QMT: filter() 不在 ENTRY_SIGNALS 内")
    )

    assert repaired["valid"] is True, repaired["error"]
    assert '保留 EXECUTION_BACKEND = "polars_expr"' in captured["prompt"]
    assert '改为 EXECUTION_BACKEND = "matrix_native"' not in captured["prompt"]


def test_same_prompt_reuses_cached_llm_output(monkeypatch) -> None:
    ai_generator._LLM_CACHE.clear()
    calls: list[list[dict]] = []

    async def fake_generate(messages, **_kwargs):
        calls.append(messages)
        return '```python\nMETA = {"id": "ai_cached"}\n```'

    monkeypatch.setattr(ai_provider, "generate_ai_text", fake_generate)
    gen = AIStrategyGenerator(execution_backend="polars_expr")

    first = asyncio.run(gen._call_llm("同一提示词", "guide"))
    second = asyncio.run(gen._call_llm("同一提示词", "guide"))

    assert first == second
    assert len(calls) == 1
    ai_generator._LLM_CACHE.clear()


def test_generation_uses_fixed_seed_for_same_code_across_machines(monkeypatch) -> None:
    ai_generator._LLM_CACHE.clear()
    seen: list[object] = []

    async def fake_generate(_messages, **kwargs):
        seen.append(kwargs.get("seed"))
        return '```python\nMETA = {"id": "ai_seeded"}\n```'

    async def fake_stream(_messages, **kwargs):
        seen.append(kwargs.get("seed"))
        yield '```python\nMETA = {"id": "ai_seeded"}\n```'

    monkeypatch.setattr(ai_provider, "generate_ai_text", fake_generate)
    monkeypatch.setattr(ai_provider, "stream_ai_text", fake_stream)
    gen = AIStrategyGenerator(execution_backend="polars_expr")

    asyncio.run(gen._call_llm("固定种子", "guide"))

    async def consume() -> None:
        async for _ in gen.stream("固定种子2"):
            pass

    asyncio.run(consume())
    assert seen == [
        ai_provider.STRATEGY_GENERATION_SEED,
        ai_provider.STRATEGY_GENERATION_SEED,
    ]
    ai_generator._LLM_CACHE.clear()
