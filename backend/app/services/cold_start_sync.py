"""冷启动自动同步 —— 盘上还没有行情底座时, 不等用户点「补齐」直接开拉。

新装 / 清空 data/ 后第一次打开, 数据页是空的: 不点就永远没有数据, 而「补齐」
按钮对第一次用的人并不是显然的下一步。这里在启动时判一次「本地有没有日K」,
没有就走数据页同一条管道 (首次 run_now 的窗口是 5 年全市场, 含除权/enriched/
指数/ETF/分钟), 外加财务调度器。

判据是盘上有没有日K, 不是「本进程跑过没有」: uvicorn --reload 与 supervisor
都会重启进程, 用「跑过没有」当判据会在每次重启后重拉一遍全市场。
"""
from __future__ import annotations

import asyncio
import logging
import time

logger = logging.getLogger(__name__)

# 网段还没接通时最多等多久。桌面版启动后 EasyTier 建链要几秒; 等不到就放弃
# (下次启动再试), 不能无限挂一个后台任务占着 executor 与状态位。
_MESH_WAIT_S = 180.0
_MESH_POLL_S = 2.0


def is_cold_start(repo) -> bool:
    """本地没有日K → 冷启动。探测失败按「不是」处理 (宁可不动)。"""
    try:
        return repo.latest_daily_date() is None
    except Exception as e:  # noqa: BLE001 — 判据读不到不该阻断启动
        logger.warning("冷启动判据读取失败 (跳过自动同步): %s", e)
        return False


async def _wait_mesh_ready(timeout_s: float = _MESH_WAIT_S) -> bool:
    from app.services import mesh_gate

    deadline = time.monotonic() + timeout_s
    while True:
        if mesh_gate.blocked_reason() is None:
            return True
        if time.monotonic() >= deadline:
            logger.warning("冷启动自动同步放弃: 网段 %ds 内未接通", int(timeout_s))
            return False
        await asyncio.sleep(_MESH_POLL_S)


async def run(repo, capset, quote_service=None, financial_scheduler=None) -> None:
    """判据成立时触发一次全量同步 (行情底座 + 财务)。失败只记日志。"""
    # latest_daily_date 要注册 parquet 视图, 老数据目录上可能耗秒级 —— 放线程里,
    # 别在启动阶段卡事件循环。
    if not await asyncio.to_thread(is_cold_start, repo):
        return
    # 没有任何日K数据源时管道必然失败, 不建一个注定失败的 job (开发机常见)。
    from app.data_providers.capabilities import Cap

    if not capset.has(Cap.KLINE_DAILY_BATCH):
        logger.info("冷启动自动同步跳过: 没有可用的日K数据源")
        return
    if not await _wait_mesh_ready():
        return
    from app.api.pipeline import trigger_pipeline_job

    try:
        res = await trigger_pipeline_job(repo, capset, quote_service)
        logger.info("冷启动自动同步已触发: %s", res)
    except Exception as e:  # noqa: BLE001 — 后台任务失败不该拖垮进程
        logger.warning("冷启动自动同步触发失败: %s", e)
        return
    if financial_scheduler is not None:
        # 财务不走 run_now (独立调度器, 只报 syncing 状态), 单独触发一次。
        try:
            financial_scheduler.trigger(None)
        except Exception as e:  # noqa: BLE001
            logger.warning("冷启动财务同步触发失败: %s", e)


def launch(app, repo, capset, quote_service=None, financial_scheduler=None) -> None:
    """lifespan 里调用: 排一次冷启动检查。task 引用挂 app.state 防 GC。"""
    from app.config import settings

    if not settings.cold_start_auto_sync:
        return
    app.state.cold_start_task = asyncio.create_task(
        run(repo, capset, quote_service, financial_scheduler),
        name="cold-start-sync",
    )
