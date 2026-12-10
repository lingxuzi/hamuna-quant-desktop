"""按策略保存最近一次回测结果 —— 切策略/刷新页面后还能拿回自己那份。

为什么要有: 回测结果原本只活在浏览器内存里。换个策略就没了(lite 里切策略直接
`backtestTask.clear()`), 刷新页面更没了; 完整版则是把上一份结果配到新策略的标题
下 —— 看着像新策略的结果, 其实是旧的。

这里在本地按 strategy_id 留一份最近结果: 页面回来时按策略取回, 切策略时拿回
自己的那份, 而不是清空或错配。写盘失败不影响回测本身(回测结果照常返回)。
"""
from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

# 策略 id 是用户可控的字符串, 进文件名前必须校验 (不能直接拼路径)
_STRATEGY_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")
# 结果体积上限: 十年日线 + 交易明细约几百 KB ~ 几 MB; 超了就不落盘(只留最新一次)
_MAX_RESULT_BYTES = 16 * 1024 * 1024


def result_dir(data_dir: Path) -> Path:
    """按策略存回测结果的目录。"""
    return Path(data_dir) / "backtest_results" / "strategies"


def save_strategy_result(
    data_dir: Path,
    strategy_id: str,
    result: dict,
    *,
    config: dict | None = None,
) -> bool:
    """保存某策略最近一次回测结果 (覆盖同策略的旧结果)。返回是否落盘成功。"""
    if not _STRATEGY_ID_RE.match(strategy_id or ""):
        logger.warning("策略 id 非法, 不保存回测结果: %r", strategy_id)
        return False
    try:
        payload = {
            "strategy_id": strategy_id,
            "saved_at": datetime.now(UTC).isoformat(timespec="seconds"),
            # 回测结果自带 config (本次跑的参数/覆盖), 少了它就没法判断
            # 「这份结果是不是当前配置跑的」。
            "config": config if config is not None else (result.get("config") or {}),
            "result": result,
        }
        content = json.dumps(payload, ensure_ascii=False, default=str)
        size = len(content.encode("utf-8"))
        if size > _MAX_RESULT_BYTES:
            logger.info("回测结果过大 (%d 字节), 不落盘: %s", size, strategy_id)
            return False
        from app.services.fs_utils import atomic_write_text

        out = result_dir(data_dir)
        out.mkdir(parents=True, exist_ok=True)
        atomic_write_text(out / f"{strategy_id}.json", content)
        return True
    except Exception as e:  # noqa: BLE001 — 存盘失败不该影响回测本身
        logger.warning("保存策略回测结果失败 (ignored): %s", e)
        return False


def load_strategy_result(data_dir: Path, strategy_id: str) -> dict | None:
    """取某策略最近一次回测结果; 没有/坏了返回 None。"""
    if not _STRATEGY_ID_RE.match(strategy_id or ""):
        return None
    path = result_dir(data_dir) / f"{strategy_id}.json"
    try:
        if not path.exists():
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001 — 读坏了当没有, 不挡页面
        logger.warning("读取策略回测结果失败 (ignored): %s", e)
        return None
    if not isinstance(payload, dict) or payload.get("strategy_id") != strategy_id:
        return None
    return payload


__all__ = ["load_strategy_result", "result_dir", "save_strategy_result"]
