"""策略实跑 smoke — 按「实盘口径」跑一次, 跑了就拦。

背景: 静态校验 (column_guard) 只看源码, 拦不住运行期才炸的问题 (列在实盘帧里
不存在、dtype 不匹配、算子用错)。这里在保存/发布前用最近交易日的真实数据按
engine.run 的实盘口径真跑一遍: 引擎喂给 polars_expr 策略的是「当日一行一标的」
的快照, 喂给 python_history_legacy 策略的是历史窗口 —— 与回测路径的整段面板
不同, 正是回测口径与实盘口径分叉的地方。

形状对齐 app/definitions.py::smoke_definition: {"ok", "issues": [{"code", "message"}]}。

fail-open 边界: 数据不可用 (无行情 / 完整性不通过) 时跳过实跑, 不阻断保存 ——
「无法校验」不等于「策略无效」。策略自身运行失败则 fail-closed 阻断。
"""
from __future__ import annotations

import logging
from datetime import date
from typing import Any

logger = logging.getLogger(__name__)

# 这些后端的实跑需要别的数据域, 保存期不实跑:
# - composite: 依赖子策略, 子策略各自有闸
# matrix_native 不再跳过: 它的轴序是 (交易日 × 标的), 与直觉相反, 模型常写成
# (标的 × 交易日) —— 代码能跑通但 0 命中, 静态校验和空跑都看不出来 (实测)。
# 走 enriched 历史窗口实跑一次即可发现, 成本只多建一份矩阵。
# minute_filter 也不再跳过: 它只在 timeframes=["1m"] 下才有数据, 走日线上下文
# 实跑必然报 "requires minute history data" —— 那不是策略的错。改成按 1m 口径
# 装配上下文再跑 (见 _minute_context)。
_SKIP_BACKENDS = frozenset({"composite"})


def _window_entry_count(engine, strategy, context) -> int:
    """整个历史窗口内的矩阵入场信号数 (不限当日, 不截断 limit)。

    区分「今天恰好没有符合的股票」和「策略永远筛不出东西」—— 后者才是轴序写错
    的特征。与实盘同口径 (含基础过滤), fail-open: 判定本身出错时按「有信号」放行。
    """
    try:
        import numpy as np

        from app.backtest.matrix import MatrixPipelineConfig, MatrixStrategyPipeline
        from app.backtest.strategy import _basic_filter_for_asset

        history = getattr(context, "history", None)
        if history is None or history.is_empty():
            return 1
        params = engine.resolve_params(strategy, None, None)
        market = engine.build_shared_matrix(
            context, [(str(strategy.meta["id"]), strategy)], {}, {}
        )
        if market is None:
            return 1
        signals = MatrixStrategyPipeline().run(
            strategy.matrix_strategy,
            market,
            params,
            MatrixPipelineConfig(
                basic_filter=_basic_filter_for_asset(
                    dict(strategy.basic_filter or {}), context.asset_type
                ),
                scoring={},
                order_by=None,
                descending=True,
            ),
        )
        return int(np.count_nonzero(signals.entry))
    except Exception:  # noqa: BLE001 — 辅助判定失败不应变成阻断理由
        logger.info("smoke: 窗口信号统计失败, 跳过 0 命中判定", exc_info=True)
        return 1


def _load_error_message(engine, strategy_id: str, exc: Exception) -> str:
    """加载失败时把引擎记录的真实原因带出来。

    只报 "unknown strategy: xxx" 看不出问题 (策略文件根本没加载上),
    模型拿这个报错没法改 —— 必须带上 load_errors 里的原文。
    """
    message = str(exc)
    try:
        errors = engine.load_errors() or []
    except Exception:  # noqa: BLE001 — 取不到就按原样返回
        errors = []
    if not errors:
        return message
    details = "; ".join(
        str(item.get("error") or "") for item in errors if item.get("error")
    )
    return f"{message}: {details}" if details else message


def _explain_run_error(exc: Exception) -> str:
    """把运行期原始异常补一句可行动的提示。

    原文保留 —— 模型回炉时要靠它定位; 但 ``operands could not be broadcast
    together with shapes (43,5583) (44,5583)`` 这种对用户和模型都没有指引,
    补上最常见成因 (手搓 cumsum 差分算滚动窗口, 差一行)。
    """
    message = str(exc) or type(exc).__name__
    if "could not be broadcast together" in message:
        return (
            message
            + " — 多为手写滚动窗口差一行: 改用 app.backtest.matrix 的 "
            "valid_rolling_mean/max/min/std/sum(values, valid_mask, window), "
            "不要用 np.cumsum 差分"
        )
    if "matrix shape" in message and "does not match expected" in message:
        return message + " — 信号矩阵须按 market.shape 建"
    return message


def smoke_strategy(
    engine,
    repo,
    strategy_id: str,
    *,
    as_of: date | None = None,
) -> dict[str, Any]:
    """在最近交易日按实盘口径实跑一次策略。

    Returns:
        {"ok": bool, "issues": [{"code", "message"}], "skipped": str | None,
         "hits": int, "as_of": str | None}
    """
    try:
        s = engine.get(strategy_id)
    except ValueError as exc:
        return {
            "ok": False,
            "issues": [{"code": "load_failed", "message": _load_error_message(engine, strategy_id, exc)}],
            "skipped": None,
        }
    except Exception as exc:  # noqa: BLE001 — 引擎接口异常不该让 smoke 变成崩溃源
        return {"ok": True, "issues": [], "skipped": f"engine_error: {exc}"}
    if s.execution_backend in _SKIP_BACKENDS:
        return {"ok": True, "issues": [], "skipped": s.execution_backend}
    if repo is None:
        return {"ok": True, "issues": [], "skipped": "no_repo"}

    from app.services.screener import ScreenerService

    svc = ScreenerService(repo)
    try:
        as_of = as_of or svc.latest_date()
    except Exception as exc:  # noqa: BLE001 — 数据侧问题不阻断保存
        logger.info("strategy smoke %s: 取最新交易日失败, 跳过实跑: %s", strategy_id, exc)
        return {"ok": True, "issues": [], "skipped": "no_market_data"}
    if as_of is None:
        return {"ok": True, "issues": [], "skipped": "no_market_data"}

    # 分钟策略的数据源是当日分钟分区, 用日线上下文跑必然报 "requires minute
    # history data" —— 那是口径错, 不是策略错。按它自己声明的 timeframe 装配。
    timeframe = "1m" if s.execution_backend == "minute_filter" else "1d"
    try:
        ctx = svc.build_strategy_context(engine, as_of, [strategy_id], timeframe=timeframe)
    except Exception as exc:  # noqa: BLE001 — 数据侧问题不阻断保存
        logger.info("strategy smoke %s: 数据准备失败, 跳过实跑: %s", strategy_id, exc)
        return {"ok": True, "issues": [], "skipped": f"context_failed: {exc}"}

    try:
        result = engine.run(strategy_id, ctx)
    except Exception as exc:  # noqa: BLE001 — 策略自身失败 → 阻断
        return {
            "ok": False,
            "issues": [{"code": "run_failed", "message": _explain_run_error(exc)}],
            "skipped": None,
        }

    rows = getattr(result, "rows", None) or []
    hits = len(rows)
    # 矩阵策略的「跑得通但筛不出」是真实故障, 不是空数据: 轴序写成
    # (标的 × 交易日) 时 numpy 广播照常执行、entry 全 False, 静态校验和 run
    # 都不报错 (实测 0 命中)。当日 0 命中本身可能只是行情清淡, 所以再看整个
    # 窗口的入场信号: 全部为 0 才判定策略失效, 避免误伤正常策略。
    if hits == 0 and s.execution_backend == "matrix_native" and _window_entry_count(
        engine, s, ctx
    ) == 0:
        return {
            "ok": False,
            "issues": [{
                "code": "no_hits",
                "message": (
                    "矩阵策略在最近交易日的整个历史窗口内 0 命中。矩阵轴序是 "
                    "(交易日 × 标的): market.shape[0] 是交易日数, shape[1] 是标的数; "
                    "常见原因是按 (标的 × 交易日) 计算, 或入场条件被基础过滤全部排除"
                ),
            }],
            "skipped": None,
            "hits": 0,
            "as_of": as_of.isoformat(),
        }
    return {
        "ok": True,
        "issues": [],
        "skipped": None,
        "hits": hits,
        "as_of": as_of.isoformat(),
    }


def smoke_message(result: dict[str, Any]) -> str:
    """把 smoke 结果压成一行可读文案 (给 LLM 提示 / 错误详情用)。"""
    if result.get("ok"):
        skipped = result.get("skipped")
        return f"实跑通过 (跳过: {skipped})" if skipped else "实跑通过"
    return "; ".join(
        str(issue.get("message") or issue.get("code") or "")
        for issue in result.get("issues") or []
    )
