"""AI 策略需求拆解 — 生成代码前先拆解入场/离场信号、矛盾点与确认用提示词。

职责: 用户填写的策略目标 → LLM 拆解 → 结构化结果
      (entry_signals / exit_signals / refined_prompt / conflicts)。
不知道: 策略代码生成、静态校验、回测、持久化。
"""
from __future__ import annotations

import json
import re
from collections.abc import Sequence

from app.strategy.prompt_builder import DIRECTION_CN

# 可用信号清单太长时只列前一部分, 避免拆解提示词被整本信号库撑爆。
_MAX_SIGNALS_IN_PROMPT = 80

_JSON_OBJECT_RE = re.compile(r"\{")

_SYSTEM_PROMPT = """你是A股量化策略需求分析师。把用户的策略描述拆解成明确、可实现的交易规则，只做需求分析，不写代码。

只输出一个 JSON 对象（不要代码块、不要解释），形如：
{{
  "entry_signals": ["<入场信号：明确条件>"],
  "exit_signals": ["<离场信号：明确条件>"],
  "refined_prompt": "<改写后的清晰、完整、自洽的策略需求>",
  "conflicts": ["<用户输入中的矛盾点或缺失，逐条说明>"]
}}

规则：
1. entry_signals / exit_signals 逐条拆解为可验证的条件：写清指标、比较关系、阈值、时间窗口
   （如「5日均线上穿20日均线」「收盘价跌破20日均线」）。只拆解用户提到的逻辑；
   用户没提离场时，可给出必要补充并在该条标注「（默认补充）」。
2. refined_prompt 是给代码生成器直接使用的最终需求：保留用户全部有效约束（方向、阈值、
   过滤、执行后端要求），合并入场/离场/风控（止损、持有期限、评分偏好），表述清晰无歧义；
   不要引入用户没要求的新条件，必要默认项要注明是补充。
3. 必须逐项检查用户输入策略中的矛盾点，找到的全部写入 conflicts（确实没有才返回 []，不要编造）：
   - 条件自相矛盾：同一指标阈值前后不一致、同时要求互斥条件（如涨幅 >5% 又 <0）
   - 方向冲突：做多规则里出现做空语义的入场，或规则与「策略方向」相反
   - 入场/离场冲突：同一条件既作入场又作离场、止盈与止损位置相反，或入场信号成立的
     同一时刻离场信号也可能已成立（必须检查两组条件的交集是否可能非空：例如
     「16日均线上穿66日均线买入」且「当日跌破120日均线卖出」，金叉当日股价完全可能
     已在120日均线下方；也要检查入场条件本身是否已隐含离场条件）
   - 能力冲突：规则与执行后端/数据能力不符（如 minute_filter 要求日线条件、
     polars_expr 要求自算跨日条件）；规则依赖当前未接入策略的外部数据
     （两融标的资格/融资融券余额、北向/沪深股通、资金流向、财务指标、股东/龙虎榜等），
     在 conflicts 说明该数据当前不支持并给出替代建议，不要编造 is_margin_tradable 之类字段
   - 与基础过滤参数冲突（如规则要求 ST 股但基础过滤排除 ST）
   - 引用了当前可用信号中不存在的信号列名
   - 关键规则缺失或表述含糊（如未定义离场、阈值「放量」没有倍数）
   每条 conflict 写明：哪里矛盾 + 原因 + 建议采用哪种解释。
4. 发现矛盾时不得擅自删改用户条件来消除矛盾：refined_prompt 保留用户原意，
   有歧义处按 conflicts 中建议取一种可执行解释并沿用该解释；若入场与离场可能同时成立，
   refined_prompt 必须写明互斥或优先级规则（如「买入当日若已满足卖出条件则不买入」
   或「卖出优先于买入」），不能留给代码生成器自行决定。
5. 不要臆造当前信号库中不存在的信号列名；需要计算的技术指标用自然语言写清算法（如「5日均线」）。
6. 策略方向：{direction}；执行后端：{backend}。
{basic_filter_block}
当前可用信号（可引用，也可用自然语言描述自算指标）：
{signals}"""


_REPAIR_SYSTEM_PROMPT = """你是A股量化策略需求分析师。下面是已拆解的策略需求和检测到的矛盾点。
请逐条修复这些矛盾点，并在修复后重新检测结果是否还有矛盾；只做需求分析，不写代码。

只输出一个 JSON 对象（不要代码块、不要解释），形如：
{{
  "entry_signals": ["<修复后的入场信号>"],
  "exit_signals": ["<修复后的离场信号>"],
  "refined_prompt": "<修复后的清晰、完整、自洽的策略需求>",
  "conflicts": ["<修复后仍存在的矛盾点；全部解决则为 []>"]
}}

规则：
1. 逐条解决「检测到的矛盾点」：采用每条给出的建议解释；不得为消除矛盾而静默删除用户核心约束。
2. 入场与离场可能同时成立时，refined_prompt 必须写明互斥或优先级规则
   （如「买入当日若已满足卖出条件则不买入」或「卖出优先于买入」）。
3. conflicts 必须是对修复后结果的重新检测结果：确实全部解决则返回 []；仍有无法消除的矛盾才保留，
   写明哪里矛盾 + 原因 + 建议采用哪种解释；不要编造新矛盾。
4. refined_prompt 保留用户全部有效约束（方向、阈值、过滤、执行后端要求），
   合并入场/离场/风控，表述清晰无歧义；不要引入用户没要求的新条件。
5. 不要臆造当前信号库中不存在的信号列名；需要计算的技术指标用自然语言写清算法（如「5日均线」）。
6. 策略方向：{direction}；执行后端：{backend}。
{basic_filter_block}
当前可用信号（可引用，也可用自然语言描述自算指标）：
{signals}"""


def extract_json_object(text: str) -> dict:
    """从模型输出里取出第一个 JSON 对象（容忍代码块包裹或前后说明文字）。"""
    decoder = json.JSONDecoder()
    for match in _JSON_OBJECT_RE.finditer(text):
        try:
            obj, _ = decoder.raw_decode(text, match.start())
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    raise ValueError("AI 需求拆解结果不是有效 JSON，请重试")


def _string_list(value: object) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [text for item in value if (text := str(item).strip())]


def normalize_decomposition(raw: dict) -> dict:
    """规范化模型返回的拆解结果；缺 refined_prompt 视为无效输出。"""
    if not isinstance(raw, dict):
        raise ValueError("AI 需求拆解结果必须是 JSON 对象")
    refined = raw.get("refined_prompt")
    refined = refined.strip() if isinstance(refined, str) else ""
    if not refined:
        raise ValueError("AI 需求拆解结果缺少 refined_prompt")
    return {
        "entry_signals": _string_list(raw.get("entry_signals")),
        "exit_signals": _string_list(raw.get("exit_signals")),
        "refined_prompt": refined,
        "conflicts": _string_list(raw.get("conflicts")),
    }


def build_decompose_messages(
    *,
    name: str,
    description: str,
    direction: str,
    rules: str,
    execution_backend: str,
    basic_filter: dict | None = None,
    signal_columns: Sequence[str] = (),
) -> list[dict]:
    signals = list(signal_columns)[:_MAX_SIGNALS_IN_PROMPT]
    if len(signal_columns) > _MAX_SIGNALS_IN_PROMPT:
        signals.append("…（其余信号未列出）")
    basic_filter_block = (
        f"\n基础过滤参数（已生效的硬过滤）：{dict(basic_filter)!r}\n"
        if basic_filter
        else ""
    )
    system = _SYSTEM_PROMPT.format(
        direction=DIRECTION_CN.get(direction, direction),
        backend=execution_backend,
        basic_filter_block=basic_filter_block,
        signals="\n".join(f"- {column}" for column in signals) or "（当前信号库为空）",
    )
    user = (
        "请拆解以下策略需求：\n"
        f"策略名称：{name}\n"
        f"策略描述：{description}\n"
        f"策略方向：{DIRECTION_CN.get(direction, direction)}\n"
        f"执行后端：{execution_backend}\n"
        f"策略规则：\n{rules}"
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


async def decompose_strategy_request(
    *,
    name: str = "",
    description: str = "",
    direction: str = "long",
    rules: str = "",
    execution_backend: str = "auto",
    basic_filter: dict | None = None,
    signal_columns: Sequence[str] = (),
) -> dict:
    """用户策略目标 → {entry_signals, exit_signals, refined_prompt, conflicts}。"""
    if not rules.strip() and not description.strip():
        raise ValueError("请先填写策略规则或策略描述")
    from app.services.ai_provider import STRATEGY_GENERATION_SEED, generate_ai_text

    messages = build_decompose_messages(
        name=name,
        description=description,
        direction=direction,
        rules=rules,
        execution_backend=execution_backend,
        basic_filter=basic_filter,
        signal_columns=signal_columns,
    )
    content = await generate_ai_text(
        messages,
        temperature=0.0,
        # None = 不传上限: 推理模型思考 token 计入预算, 限死会截断 JSON
        max_tokens=None,
        seed=STRATEGY_GENERATION_SEED,
    )
    return normalize_decomposition(extract_json_object(content))


def build_repair_messages(
    *,
    name: str,
    description: str,
    direction: str,
    rules: str,
    execution_backend: str,
    refined_prompt: str,
    conflicts: Sequence[str],
    entry_signals: Sequence[str] = (),
    exit_signals: Sequence[str] = (),
    basic_filter: dict | None = None,
    signal_columns: Sequence[str] = (),
) -> list[dict]:
    signals = list(signal_columns)[:_MAX_SIGNALS_IN_PROMPT]
    if len(signal_columns) > _MAX_SIGNALS_IN_PROMPT:
        signals.append("…（其余信号未列出）")
    basic_filter_block = (
        f"\n基础过滤参数（已生效的硬过滤）：{dict(basic_filter)!r}\n"
        if basic_filter
        else ""
    )
    system = _REPAIR_SYSTEM_PROMPT.format(
        direction=DIRECTION_CN.get(direction, direction),
        backend=execution_backend,
        basic_filter_block=basic_filter_block,
        signals="\n".join(f"- {column}" for column in signals) or "（当前信号库为空）",
    )
    user = (
        "请修复以下拆解结果的矛盾点，并重新检测：\n"
        f"策略名称：{name}\n"
        f"策略描述：{description}\n"
        f"策略方向：{DIRECTION_CN.get(direction, direction)}\n"
        f"执行后端：{execution_backend}\n"
        f"原始策略规则：\n{rules}\n"
        "当前拆解结果：\n"
        f"入场信号：{list(entry_signals)}\n"
        f"离场信号：{list(exit_signals)}\n"
        f"确认提示词：\n{refined_prompt}\n"
        "检测到的矛盾点：\n"
        + ("\n".join(f"{i + 1}. {c}" for i, c in enumerate(conflicts)) or "（无）")
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


async def repair_decomposition_request(
    *,
    name: str = "",
    description: str = "",
    direction: str = "long",
    rules: str = "",
    execution_backend: str = "auto",
    basic_filter: dict | None = None,
    signal_columns: Sequence[str] = (),
    refined_prompt: str = "",
    conflicts: Sequence[str] = (),
    entry_signals: Sequence[str] = (),
    exit_signals: Sequence[str] = (),
) -> dict:
    """修复拆解结果中的矛盾点，并返回重新检测后的结果。"""
    if not refined_prompt.strip() and not rules.strip() and not description.strip():
        raise ValueError("请先完成需求拆解")
    if not conflicts:
        raise ValueError("没有需要修复的矛盾点")
    from app.services.ai_provider import STRATEGY_GENERATION_SEED, generate_ai_text

    messages = build_repair_messages(
        name=name,
        description=description,
        direction=direction,
        rules=rules,
        execution_backend=execution_backend,
        refined_prompt=refined_prompt,
        conflicts=conflicts,
        entry_signals=entry_signals,
        exit_signals=exit_signals,
        basic_filter=basic_filter,
        signal_columns=signal_columns,
    )
    content = await generate_ai_text(
        messages,
        temperature=0.0,
        max_tokens=None,
        seed=STRATEGY_GENERATION_SEED,
    )
    return normalize_decomposition(extract_json_object(content))
