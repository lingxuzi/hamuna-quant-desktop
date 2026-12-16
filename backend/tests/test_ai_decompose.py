from __future__ import annotations

import json

import pytest

from app.strategy import ai_decompose
from app.strategy.prompt_builder import build_step1


def test_extract_json_object_tolerates_fences_and_prose():
    text = (
        "分析如下：\n```json\n"
        '{"entry_signals": ["放量突破"], "exit_signals": [], '
        '"refined_prompt": "放量突破买入，跌破均线离场", "conflicts": []}\n```\n完成"'
    )
    raw = ai_decompose.extract_json_object(text)
    assert raw["refined_prompt"] == "放量突破买入，跌破均线离场"

    with pytest.raises(ValueError, match="不是有效 JSON"):
        ai_decompose.extract_json_object("没有 JSON")


def test_normalize_decomposition_requires_refined_prompt():
    plan = ai_decompose.normalize_decomposition({
        "entry_signals": "收盘价站上 MA20",
        "exit_signals": ["", "跌破 MA20"],
        "refined_prompt": "  收盘价站上 MA20 买入，跌破 MA20 卖出  ",
        "conflicts": None,
    })
    assert plan == {
        "entry_signals": ["收盘价站上 MA20"],
        "exit_signals": ["跌破 MA20"],
        "refined_prompt": "收盘价站上 MA20 买入，跌破 MA20 卖出",
        "conflicts": [],
    }
    with pytest.raises(ValueError, match="refined_prompt"):
        ai_decompose.normalize_decomposition({"entry_signals": []})


def test_build_decompose_messages_includes_user_goal_and_signals():
    messages = ai_decompose.build_decompose_messages(
        name="放量突破",
        description="量价齐升",
        direction="long",
        rules="成交量放大 2 倍且收盘价突破前高",
        execution_backend="auto_qmt",
        basic_filter={"price_min": 3},
        signal_columns=["signal_limit_up", "signal_ma20_breakdown"],
    )
    system = messages[0]["content"]
    user = messages[1]["content"]
    assert "做多" in system and "auto_qmt" in system
    assert "'price_min': 3" in system
    assert "signal_limit_up" in system
    assert "成交量放大 2 倍" in user
    assert "放量突破" in user
    # 拆解必须内置矛盾点检查清单
    assert "必须逐项检查用户输入策略中的矛盾点" in system
    for keyword in ("方向冲突", "能力冲突", "基础过滤参数冲突", "关键规则缺失"):
        assert keyword in system
    # 信号重叠（入场与离场可能同时成立）也必须被检查
    assert "交集是否可能非空" in system
    assert "卖出优先于买入" in system


@pytest.mark.asyncio
async def test_decompose_strategy_request_parses_llm_json(monkeypatch):
    captured: dict = {}

    async def fake_generate(messages, **kwargs):
        captured["messages"] = messages
        captured["kwargs"] = kwargs
        return json.dumps({
            "entry_signals": ["5日均线上穿20日均线"],
            "exit_signals": ["收盘价跌破20日均线"],
            "refined_prompt": "做多：5日均线上穿20日均线买入，收盘价跌破20日均线卖出。",
            "conflicts": ["规则要求涨幅小于0但方向为做多，入场条件与方向矛盾"],
        }, ensure_ascii=False)

    import app.services.ai_provider as ai_provider

    monkeypatch.setattr(ai_provider, "generate_ai_text", fake_generate)
    plan = await ai_decompose.decompose_strategy_request(
        name="均线策略",
        description="",
        direction="long",
        rules="5日线上穿20日线买，跌破20日线卖，要求当日涨幅小于0",
        execution_backend="matrix_native",
    )

    assert plan["entry_signals"] == ["5日均线上穿20日均线"]
    assert plan["exit_signals"] == ["收盘价跌破20日均线"]
    assert "20日均线" in plan["refined_prompt"]
    assert plan["conflicts"] and "矛盾" in plan["conflicts"][0]
    assert captured["kwargs"]["temperature"] == 0.0
    assert "5日线上穿20日线买" in captured["messages"][1]["content"]


@pytest.mark.asyncio
async def test_decompose_rejects_empty_goal():
    with pytest.raises(ValueError, match="策略规则或策略描述"):
        await ai_decompose.decompose_strategy_request(
            name="空", description="", rules="  ", direction="long",
        )


@pytest.mark.asyncio
async def test_ai_decompose_endpoint_returns_normalized_plan(monkeypatch):
    from app.api import strategy as strategy_api

    async def fake_generate(messages, **kwargs):
        return json.dumps({
            "entry_signals": ["站上MA20"],
            "exit_signals": ["跌破MA20"],
            "refined_prompt": "确认后的提示词",
            "conflicts": [],
        }, ensure_ascii=False)

    import app.services.ai_provider as ai_provider

    monkeypatch.setattr(ai_provider, "generate_ai_text", fake_generate)
    monkeypatch.setattr(strategy_api.AIStrategyGenerator, "_signal_columns", lambda self: [])

    result = await strategy_api.ai_decompose(
        strategy_api.AIDecomposeRequest(name="均线", rules="站上MA20买入，跌破卖出"), None,
    )
    assert result == {
        "entry_signals": ["站上MA20"],
        "exit_signals": ["跌破MA20"],
        "refined_prompt": "确认后的提示词",
        "conflicts": [],
    }


def test_build_repair_messages_includes_conflicts_and_recheck_rule():
    messages = ai_decompose.build_repair_messages(
        name="均线",
        description="",
        direction="long",
        rules="16日线上穿66日线买入，当日跌破120日线卖出",
        execution_backend="matrix_native",
        refined_prompt="旧提示词",
        conflicts=["买入信号成立时可能同时满足卖出条件"],
        entry_signals=["16日均线上穿66日均线"],
        exit_signals=["跌破120日均线"],
    )
    system = messages[0]["content"]
    user = messages[1]["content"]
    assert "重新检测" in system
    assert "买入信号成立时可能同时满足卖出条件" in user
    assert "旧提示词" in user
    assert "16日线上穿66日线买入" in user


@pytest.mark.asyncio
async def test_repair_strategy_request_returns_rechecked_plan(monkeypatch):
    captured: dict = {}

    async def fake_generate(messages, **kwargs):
        captured["messages"] = messages
        captured["kwargs"] = kwargs
        return json.dumps({
            "entry_signals": ["16日均线上穿66日均线"],
            "exit_signals": ["持仓后收盘价跌破120日均线"],
            "refined_prompt": "买入当日若已跌破120日均线则不买入；买入后跌破120日均线卖出",
            "conflicts": [],
        }, ensure_ascii=False)

    import app.services.ai_provider as ai_provider

    monkeypatch.setattr(ai_provider, "generate_ai_text", fake_generate)
    plan = await ai_decompose.repair_decomposition_request(
        name="均线",
        rules="16日线上穿66日线买入，当日价格跌破120日线卖出",
        execution_backend="matrix_native",
        refined_prompt="旧提示词",
        conflicts=["买入信号成立时可能同时满足卖出条件"],
        entry_signals=["16日均线上穿66日均线"],
        exit_signals=["跌破120日均线"],
    )
    assert plan["conflicts"] == []
    assert "120日均线" in plan["refined_prompt"]
    assert captured["kwargs"]["temperature"] == 0.0
    assert "买入信号成立时可能同时满足卖出条件" in captured["messages"][1]["content"]


@pytest.mark.asyncio
async def test_repair_rejects_without_conflicts():
    with pytest.raises(ValueError, match="没有需要修复的矛盾点"):
        await ai_decompose.repair_decomposition_request(
            refined_prompt="旧提示词", conflicts=[],
        )


@pytest.mark.asyncio
async def test_ai_repair_endpoint_returns_rechecked_plan(monkeypatch):
    from app.api import strategy as strategy_api

    async def fake_generate(messages, **kwargs):
        return json.dumps({
            "entry_signals": ["站上MA20"],
            "exit_signals": ["跌破MA20"],
            "refined_prompt": "修复后的提示词",
            "conflicts": [],
        }, ensure_ascii=False)

    import app.services.ai_provider as ai_provider

    monkeypatch.setattr(ai_provider, "generate_ai_text", fake_generate)
    monkeypatch.setattr(strategy_api.AIStrategyGenerator, "_signal_columns", lambda self: [])

    result = await strategy_api.ai_repair(
        strategy_api.AIRepairRequest(
            name="均线",
            rules="站上MA20买入，跌破卖出",
            refined_prompt="旧提示词",
            conflicts=["信号可能重叠"],
        ),
        None,
    )
    assert result["conflicts"] == []
    assert result["refined_prompt"] == "修复后的提示词"


def test_build_step1_uses_confirmed_refined_prompt():
    prompt = build_step1(
        "均线策略", "描述", "long", "原始规则",
        "ai_x", "matrix_native",
        refined_prompt="已确认：5日均线上穿20日均线买入，跌破离场",
    )
    assert "已确认的策略需求" in prompt
    assert "5日均线上穿20日均线买入" in prompt
    assert "原始规则" not in prompt
