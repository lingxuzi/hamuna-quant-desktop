"""市场感知策略生成: 近 120 天事实 + 挖掘冠军因子池 → AI 决策 → 合并渲染落盘。

分工:
- 挖掘冠军提供「因子池 + 权重 + 方向」(全样本长窗口验证, 平台渲染, AI 不改);
- AI 只决定「入场/离场分、基础过滤、止损与持有天数」, 越界夹逼, 缺项用默认。
"""
from __future__ import annotations

import json
import logging
import math
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import date
from typing import Any

import polars as pl

from app.backtest.mining import evaluate_candidate_gate
from app.services.market_facts import DEFAULT_WINDOW_DAYS, build_market_facts
from app.strategy import market_plan
from app.strategy.factor_rank_render import render_factor_rank_strategy

logger = logging.getLogger(__name__)


def champion_from_run(run_store, run_id: str) -> dict[str, Any]:
    """取挖掘 run 的冠军候选 (整体表现最高分的因子组合); 无合格冠军时报错。"""
    manifest = run_store.get(run_id)
    if manifest is None:
        raise ValueError("挖掘任务不存在")
    artifacts = manifest.get("artifacts") or {}
    if not isinstance(artifacts, dict) or "candidates" not in artifacts:
        raise ValueError("该挖掘任务没有候选结果, 请先等挖掘跑完")
    path = run_store.artifact_path(run_id, "candidates")
    if not path.is_file():
        raise ValueError("候选结果文件缺失, 请重新运行挖掘")
    frame = pl.read_parquet(path)
    if frame.is_empty():
        raise ValueError("该挖掘任务没有产出候选, 请换更长区间或更低的挖掘档位再试")
    frame = frame.filter(pl.col("kind") == "factor_combination")
    if frame.is_empty():
        raise ValueError("该挖掘任务没有因子组合类候选, 无法合并为因子排名策略")
    summary = run_store.read_summary(run_id) or {}
    # nulls_last 是关键: 有 OOS 证据的候选排前, 证伪不了的自然垫底。
    # 优先取过门槛的: 全天候版本卡回撤时, 同一结构的「只在某类行情开仓」版本
    # 才是真正能上线的那个 —— 它会带着 REGIME_FILTER 渲染, 与证据同口径。
    rows = frame.sort("score", descending=True, nulls_last=True).to_dicts()
    qualified: list[tuple[dict[str, Any], Any]] = []
    for row in rows:
        gate = evaluate_candidate_gate(
            confidence=row.get("confidence"),
            valid_folds=row.get("valid_folds"),
            positive_fold_ratio=row.get("oos_positive_fold_ratio"),
            sharpe=row.get("oos_sharpe"),
            max_drawdown=row.get("oos_max_drawdown"),
            n_trades=row.get("oos_n_trades"),
            worst_fold_sharpe=row.get("oos_worst_sharpe"),
        )
        if gate.qualified:
            qualified.append((row, gate))
    row, gate = qualified[0] if qualified else (rows[0], evaluate_candidate_gate(
        confidence=rows[0].get("confidence"),
        valid_folds=rows[0].get("valid_folds"),
        positive_fold_ratio=rows[0].get("oos_positive_fold_ratio"),
        sharpe=rows[0].get("oos_sharpe"),
        max_drawdown=rows[0].get("oos_max_drawdown"),
        n_trades=rows[0].get("oos_n_trades"),
        worst_fold_sharpe=rows[0].get("oos_worst_sharpe"),
    ))
    definition = json.loads(row["definition_json"])
    names = list(definition["factor_names"])
    # 没有任何折级证据 (score/valid_folds 为空) 的结构不是冠军, 只是「唯一还能用的」:
    # 产物按观察级落盘, 不进公开列表、不可发布、不可挂监控。
    # 有证据但过不了晋级门槛的同样不能发布 (publish 端点会按同一门槛拒绝),
    # 提前标成观察级, 免得用户点发布才撞墙。
    observation_only = not gate.qualified
    return {
        "run_id": run_id,
        "signature": row["signature"],
        "name": row["name"],
        "score": _finite(row["score"]),
        "observation_only": observation_only,
        "gate_reasons": list(gate.reasons),
        "factors": {name: float(definition["scoring"][name]) for name in names},
        "directions": {name: definition["directions"][name] for name in names},
        "regime_filter": definition.get("regime_filter"),
        "provenance": {
            "origin_run_id": run_id,
            "candidate_signature": row["signature"],
            "mining_algorithm_version": str(summary.get("algorithm_version") or "mining-v1"),
            "factor_methodology_version": str(summary.get("methodology_version") or "factor_v2"),
        },
        "metrics": {
            "oos_sharpe": _finite(row.get("oos_sharpe")),
            "oos_return": _finite(row.get("oos_return")),
            "oos_max_drawdown": _finite(row.get("oos_max_drawdown")),
            "oos_n_trades": row.get("oos_n_trades"),
            "confidence": row.get("confidence"),
        },
    }


def validate_decisions(decisions: dict, factors: dict[str, float]) -> dict:
    """渲染前的最后一道校验: 结构化问题直接拒绝, 数值越界已在 parse 阶段夹逼。"""
    params = decisions["params"]
    if not (0.0 <= params["exit_score"] < params["entry_score"] <= 100.0):
        raise ValueError("AI 给出的入场/离场分不合法")
    if not 1 <= params["top_rank"] <= 100:
        raise ValueError("AI 给出的每日入选数不合法")
    if set(decisions["risk"]) != {"stop_loss", "max_hold_days"}:
        raise ValueError("AI 给出的风控参数不完整")
    stop = decisions["risk"]["stop_loss"]
    if not (-0.5 <= stop <= -0.01):
        raise ValueError("AI 给出的止损比例不合法")
    return decisions


def new_market_aware_id(*, observation_only: bool = False) -> str:
    # custom_ 前缀是落盘校验的硬要求; 观察级再嵌一段 obs_, 供删除端点放行识别。
    if observation_only:
        return f"custom_obs_market_aware_{uuid.uuid4().hex[:12]}"
    return f"custom_market_aware_{uuid.uuid4().hex[:12]}"


def render_market_aware_strategy(
    champion: dict,
    decisions: dict,
    *,
    strategy_id: str,
    asset_type: str,
    observation_only: bool = False,
) -> str:
    name = decisions.get("name") or f"市场感知·{champion['name']}"
    description = decisions.get("description") or "由近 120 天市场事实与挖掘冠军因子池合并生成"
    return render_factor_rank_strategy(
        strategy_id=strategy_id,
        name=name[:30],
        description=description,
        tags=("market-aware", "factor-rank"),
        asset_type=asset_type,
        scoring=champion["factors"],
        directions=champion["directions"],
        params=decisions["params"],
        basic_filter=decisions["basic_filter"],
        stop_loss=decisions["risk"]["stop_loss"],
        max_hold_days=decisions["risk"]["max_hold_days"],
        provenance=champion.get("provenance"),
        research_only=observation_only,
        regime_filter=champion.get("regime_filter"),
        docstring="市场感知因子排名策略: 挖掘冠军因子池 + 近 120 天市场事实决定的参数。",
    )


def build_strategy(
    *,
    data_dir,
    repo,
    run_store,
    run_id: str,
    dimensions: list[str],
    asset_type: str,
    ai_text: str,
    facts: dict | None = None,
    window_days: int = DEFAULT_WINDOW_DAYS,
    as_of: date | None = None,
) -> dict:
    """纯函数式核心: 事实 + 冠军 + AI 输出 → 源码 + 决策 (不落盘)。"""
    champion = champion_from_run(run_store, run_id)
    if facts is None:
        facts = build_market_facts(
            data_dir, repo, dimensions=dimensions, asset_type=asset_type,
            window_days=window_days, as_of=as_of,
        )
    decisions = validate_decisions(
        market_plan.parse_and_validate(ai_text, factors=champion["factors"]),
        champion["factors"],
    )
    observation_only = bool(champion.get("observation_only"))
    strategy_id = new_market_aware_id(observation_only=observation_only)
    source = render_market_aware_strategy(
        champion,
        decisions,
        strategy_id=strategy_id,
        asset_type=asset_type,
        observation_only=observation_only,
    )
    return {
        "strategy_id": strategy_id,
        "source": source,
        "champion": champion,
        "decisions": decisions,
        "facts": facts,
        "observation_only": observation_only,
    }


async def build_market_aware_stream(
    *,
    data_dir,
    repo,
    run_store,
    run_id: str,
    dimensions: list[str],
    asset_type: str,
    window_days: int = DEFAULT_WINDOW_DAYS,
    persist: Callable[[str, str, dict], Awaitable[None]],
) -> AsyncIterator[dict[str, Any]]:
    """市场感知生成的阶段事件流 (NDJSON 事件字典)。

    事件类型:
      {"type":"stage","key","label"}  阶段推进
      {"type":"delta","content":"..."}   AI 输出增量
      {"type":"error","message":"..."}  失败原因
      {"type":"done","result":{...}}    成功 (result 同 MarketAwareBuildResult)

    落盘由调用方的 persist(source, strategy_id, decisions) 负责, 复用策略落盘唯一实现。
    """
    from app.services.ai_provider import stream_ai_text
    from app.services.market_facts import build_market_facts

    def _stage(key: str, label: str) -> dict[str, Any]:
        return {"type": "stage", "key": key, "label": label}

    try:
        yield _stage("facts", "汇总市场事实")
        facts = build_market_facts(
            data_dir, repo, dimensions=dimensions, asset_type=asset_type,
            window_days=window_days,
        )
        yield _stage("champion", "读取挖掘冠军因子池")
        champion = champion_from_run(run_store, run_id)
        yield _stage("ai", "AI 生成入场 / 离场与风控参数")
        messages = market_plan.build_messages(
            facts,
            factors=champion["factors"],
            directions=champion["directions"],
            asset_type=asset_type,
        )
        chunks: list[str] = []
        try:
            async for delta in stream_ai_text(
                messages, temperature=0.2, max_tokens=None, prefer_final_answer=True
            ):
                chunks.append(delta)
                yield {"type": "delta", "content": delta}
        except Exception as exc:
            logger.exception("市场感知 AI 生成失败: %s", exc)
            yield {"type": "error", "message": f"AI 生成失败: {exc}"}
            return
        text = "".join(chunks).strip()
        if not text:
            yield {"type": "error", "message": "AI 未返回内容(输出可能被截断), 请重试"}
            return
        yield _stage("validate", "校验参数并夹逼越界值")
        decisions = validate_decisions(
            market_plan.parse_and_validate(text, factors=champion["factors"]),
            champion["factors"],
        )
        observation_only = bool(champion.get("observation_only"))
        yield _stage(
            "render",
            "渲染观察级策略源码（未过晋级门槛）" if observation_only
            else "渲染因子排名策略源码",
        )
        strategy_id = new_market_aware_id(observation_only=observation_only)
        source = render_market_aware_strategy(
            champion,
            decisions,
            strategy_id=strategy_id,
            asset_type=asset_type,
            observation_only=observation_only,
        )
        yield _stage("save", "落盘并自检策略")
        await persist(source, strategy_id, decisions)
    except Exception as exc:
        logger.exception("市场感知生成失败: %s", exc)
        yield {"type": "error", "message": str(exc)}
        return
    yield {
        "type": "done",
        "result": {
            "ok": True,
            "strategy_id": strategy_id,
            "champion": champion,
            "decisions": decisions,
            "facts": facts,
            "observation_only": observation_only,
        },
    }


def _finite(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    number = float(value)
    return round(number, 4) if math.isfinite(number) else None
