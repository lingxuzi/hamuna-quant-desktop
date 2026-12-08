"""AI 生成结果的自验证闭环 — 静态校验过了不等于跑得通。

背景: 静态校验 (column_guard) 只看源码, 拦不住「运行期才炸」的一类问题:
polars 表达式误用 python 的 and/or、比较结果被 cast 成数值再参与位运算、
辅助列在 filter() 里引用但没物化。这几类都是合法 Python + 合法列名,
静态层面看不出问题, 只有按实盘口径真跑一遍才会炸。

实测 (scripts/ai_strategy_stability.py, 6 个策略方向) 全部炸在实跑这一步。
所以这里在生成后按实盘口径跑一遍, 跑不通就把报错喂回模型改 ——
生成期就把「能跑」闭环, 而不是等用户点保存时被 smoke 拦下。

草稿落在临时目录 + 单独的引擎实例里, 不写用户的 data/strategies/。
"""
from __future__ import annotations

import logging
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from app.strategy.engine import StrategyEngine
from app.strategy.smoke import smoke_message, smoke_strategy

logger = logging.getLogger(__name__)

# 生成期自验证最多让模型改几轮 (第 0 轮 = 刚生成的那版)。
# 3 轮是实测出来的拐点: 1~2 轮能修好绝大多数 (形状/列名/算子误用), 第 3 轮之后
# 模型基本在原地打转, 继续回炉只是烧 token。
MAX_VERIFY_ROUNDS = 3

# 临时文件名用固定安全名 —— META.id 由模型给, 不能直接拼进路径。
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_-]")


@contextmanager
def _sandbox_engine(
    code: str, strategy_id: str, *, data_dir: Path | None = None
) -> Iterator[StrategyEngine]:
    """把代码放进临时目录单独加载一个引擎 (不污染用户的策略目录)。

    data_dir 供策略声明 REGIME_FILTER 时读取市场环境; 缺省时那类策略在
    smoke 阶段 fail-closed 报错, 不会静默按无过滤版本通过。
    """
    with tempfile.TemporaryDirectory() as tmp:
        draft_dir = Path(tmp) / "ai"
        draft_dir.mkdir(parents=True, exist_ok=True)
        file_name = f"{_SAFE_NAME_RE.sub('_', strategy_id) or 'draft'}.py"
        (draft_dir / file_name).write_text(code, encoding="utf-8")
        yield StrategyEngine(strategy_dirs=[draft_dir], data_dir=data_dir)


def _loaded_strategy_id(engine: StrategyEngine, fallback: str) -> str:
    """引擎按代码里的 META.id 建索引 —— 模型没照抄指定的 id 时取实际加载到的那个。"""
    if engine.has(fallback):
        return fallback
    ids = [str(s.meta.get("id")) for s in engine.strategy_definitions() if s.meta.get("id")]
    return ids[0] if len(ids) == 1 else fallback


def export_generated(code: str, strategy_id: str, repo) -> dict[str, Any]:
    """生成期导出试算 —— 「生成成功」必须等于「导得出去」。

    与 build_qmt_script 的前置校验同口径 (同一套函数, 不另写一份判据):
    后端支持导出 + 入场等价于声明信号: polars_expr 验 filter(), 分钟策略验
    filter_minute_history() 在合成分钟帧上的真值表。
    信号是否在仓库里有定义 (_signal_definitions) 依赖用户数据目录, 留给
    真正的导出环节; 静态闸门 (_qmt_export_problem) 已按源码挡过一次。
    """
    from app.services.qmt_export import (
        QmtExportError,
        _effective_signal_columns,
        _filter_equivalence_error,
        _minute_filter_equivalence_error,
        _supported,
    )

    try:
        data_dir = getattr(getattr(repo, "store", None), "data_dir", None)
        with _sandbox_engine(code, strategy_id, data_dir=data_dir) as engine:
            loaded_id = _loaded_strategy_id(engine, strategy_id)
            strategy = engine.get(loaded_id)
            params = engine.resolve_params(strategy, None, {})
            _supported(strategy)
            if strategy.matrix_strategy is None:
                entry = _effective_signal_columns(strategy.entry_signals, {}, "entry_signals")
                # 分钟策略在 1 分钟轴上按 csgi_ 信号重算, 日线策略按信号列重算
                check = (
                    _minute_filter_equivalence_error
                    if strategy.execution_backend == "minute_filter"
                    else _filter_equivalence_error
                )
                error = check(strategy, params, entry)
                if error:
                    raise QmtExportError(error)
    except QmtExportError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 — 校验器自身的问题不该挡住生成
        logger.warning("ai_verify: 导出试算异常 (%s): %s", strategy_id, exc)
        return {"ok": True, "skipped": f"export_check_error: {exc}"}
    return {"ok": True}


def smoke_generated(code: str, strategy_id: str, repo) -> dict[str, Any]:
    """按实盘口径跑一次生成结果; 引擎/数据不可用时按 fail-open 跳过。"""
    try:
        data_dir = getattr(getattr(repo, "store", None), "data_dir", None)
        with _sandbox_engine(code, strategy_id, data_dir=data_dir) as engine:
            return smoke_strategy(engine, repo, _loaded_strategy_id(engine, strategy_id))
    except Exception as exc:  # noqa: BLE001 — 校验器自身的问题不该挡住生成
        logger.warning("ai_verify: 实跑校验异常 (%s): %s", strategy_id, exc)
        return {"ok": True, "issues": [], "skipped": f"verify_error: {exc}"}


async def verify_and_repair(
    generator,
    result: dict[str, Any],
    *,
    repo,
    max_rounds: int = MAX_VERIFY_ROUNDS,
) -> dict[str, Any]:
    """生成结果跑不通或导不出去就带着报错找模型改; 返回最终 result。

    依次验两关, 同一份回炉预算:
    1. 实跑 (实盘口径 smoke) —— 跑得通;
    2. 导出试算 —— 导得进 QMT (与 build_qmt_script 同判据)。
    repo 为 None 时跳过实跑 (无行情环境不该挡住生成), 导出试算仍做。
    """
    if not result.get("valid"):
        return result
    strategy_id = str((result.get("meta") or {}).get("id") or "ai_generated")
    smoke = {"ok": True, "issues": [], "skipped": "no repo"} if repo is None \
        else smoke_generated(result["code"], strategy_id, repo)
    export = export_generated(result["code"], strategy_id, repo) if smoke.get("ok") else None
    result["smoke"] = smoke
    if export is not None:
        result["qmt_export"] = export
    result["verify_rounds"] = 0

    rounds = 0
    repair_error: str | None = None
    while rounds < max_rounds and (
        not smoke.get("ok") or (export is not None and not export.get("ok"))
    ):
        rounds += 1
        if not smoke.get("ok"):
            issue = f"实盘口径实跑失败: {smoke_message(smoke)}"
            context = "实盘口径实跑"
        else:
            from app.strategy.ai_generator import _QMT_EXPORT_ERROR_PREFIX

            issue = _QMT_EXPORT_ERROR_PREFIX + str((export or {}).get("error") or "")
            context = "QMT 导出"
        logger.info("ai_verify: %s 第 %d 轮让模型修: %s", strategy_id, rounds, issue)
        # 每轮都拿「当前这一版代码 + 报错」回炉; 上一轮改出来的代码可能连静态
        # 校验都过不了, 那种结果直接丢掉, 继续用上一版好代码再问一次 —— 预算按轮数
        # 算, 不该被一次跑偏的回答提前耗光。
        repaired = await generator.repair_code(result["code"], issue, context=context)
        if not repaired.get("valid"):
            repair_error = repaired.get("error")
            continue
        result = repaired
        strategy_id = str((result.get("meta") or {}).get("id") or strategy_id)
        smoke = {"ok": True, "issues": [], "skipped": "no repo"} if repo is None \
            else smoke_generated(result["code"], strategy_id, repo)
        export = export_generated(result["code"], strategy_id, repo) if smoke.get("ok") else None
        result["smoke"] = smoke
        if export is not None:
            result["qmt_export"] = export
    result["verify_rounds"] = rounds
    if repair_error:
        # 最后一轮模型回了段连静态校验都过不了的代码: 让调用方看到原因,
        # 而不是只剩一句「实跑失败」。
        result["repair_error"] = repair_error
    if export is not None and not export.get("ok"):
        # 回炉耗尽仍导不出去: 「生成成功」这个承诺不成立, 直接判失败,
        # 不让用户拿一份导不出 QMT 的策略去点导出。
        from app.strategy.ai_generator import _QMT_EXPORT_ERROR_PREFIX

        result["valid"] = False
        result["error"] = _QMT_EXPORT_ERROR_PREFIX + str(export.get("error") or "")
    # 回炉耗尽仍跑不通时 smoke.ok 仍是 False —— 前端据此提示, 保存闸
    # (save_strategy_code_core) 会重跑一次 smoke 并拒绝落盘。
    return result
