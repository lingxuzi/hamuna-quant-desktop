"""盘后管道 API — 异步触发 + 进度跟踪。"""
from __future__ import annotations

import asyncio
import concurrent.futures as _cf
from datetime import datetime as _dt
import logging

from fastapi import APIRouter, HTTPException, Request

from app.api.data import invalidate_storage_cache
from app.jobs import daily_pipeline
from app.services import mesh_gate
from app.services.pipeline_jobs import (
    JobCancelledError,
    job_store,
    release_run_slot,
    run_with_capacity,
    try_acquire_run_slot,
)
from app.services.sync_window import (
    daily_backfill_window,
    incremental_daily_start,
    minute_backfill_trading_days,
    minute_needs_backfill,
)

# 长时间任务专用线程池（隔离于 FastAPI 默认线程池，防止阻塞请求处理）
_long_task_executor = _cf.ThreadPoolExecutor(max_workers=2, thread_name_prefix="long-task")

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/pipeline", tags=["pipeline"])

# 补齐的覆盖目标 (日K 10 年 / 分钟 = 源深度 97 交易日) 定义在
# services/sync_window.py, 盘后管道与数据页按钮共用同一套窗口决策。


@router.post("/run")
async def run_now(request: Request) -> dict:
    """异步触发盘后管道,立即返回 job_id。客户端轮询 /jobs/{id} 拿进度。"""
    return await trigger_pipeline_job(
        request.app.state.repo,
        request.app.state.capabilities,
        getattr(request.app.state, "quote_service", None),
    )


async def trigger_pipeline_job(repo, capset, quote_service=None) -> dict:
    """触发盘后管道后台任务(HTTP 端点与 AI 助手共用同一条触发路径)。

    若已有任务在跑,**返回该任务 id 而不是开新任务**(防止并发拉数据撞限流)。
    卡死判定按「进度停滞」而非总时长(慢带宽下长任务不会被误杀), 见 reap_stale。
    """
    return await _submit_job(
        repo, quote_service,
        lambda progress: (lambda: daily_pipeline.run_now(repo, capset, on_progress=progress)),
        # 首次全量同步要拉全市场历史 (20 分钟起), 普通任务的 1200s 停滞阈值会
        # 在拉取中途把任务判死。取长任务档, 与分钟K全市场同步同口径。
        long_running=True,
    )


async def _submit_job(repo, quote_service, make_run, *, long_running: bool = False) -> dict:
    """任务化执行公共机制: 单飞 create → 重任务槽 → 行情暂停 → 缓存失效。

    make_run(progress) 返回实际执行闭包(阻塞 IO + CPU, 在 executor 里跑)。
    盘后管道与独立除权因子同步共用 —— 两者写同一批 parquet, 必须共享
    单飞与重任务槽防并发覆写。

    long_running: 是否按长任务取卡死阈值 (默认 1800s 而非 1200s)。
    """
    # 网段门禁: 没接通就不建任务 (所有走本函数的同步端点共用这一处)。
    mesh_gate.require_mesh()

    # 检测卡死的 running job (如 reload 后孤儿 task / 网络读无限阻塞)。
    # reap_stale 会在 /run 和 /jobs/{id} 轮询端点都调用,保证卡死后能自愈。
    job_store.reap_stale()

    # 单飞: 复用任何活跃 (pending∨running) 任务, is_new=False 时不再调度新任务
    job_id, is_new = job_store.create(long_running=long_running)
    if not is_new:
        return {"job_id": job_id, "reused": True}

    def progress(stage: str, pct: int, msg: str, stage_pct: int | None = None,
                 skip_log: bool = False) -> None:
        job_store.progress(job_id, stage, pct, msg, stage_pct=stage_pct, skip_log=skip_log)

    run = make_run(progress)

    # 在 executor 里跑同步任务(pipeline 内部都是阻塞 IO + CPU)
    async def task() -> None:
        # 重任务执行槽: 防僵尸并发(reap 后线程仍活时新任务不得并行写 parquet)
        if not try_acquire_run_slot(job_id):
            job_store.fail(job_id, "已有数据任务在运行(或上一次任务卡死未结束),请稍后再试")
            return
        # 任务运行期间暂停实时行情取数, 防止覆写同一批 parquet 竞态
        qs = quote_service
        try:
            loop = asyncio.get_event_loop()

            def _run() -> dict:
                try:
                    if qs:
                        with qs.paused():
                            return run()
                    return run()
                finally:
                    repo.refresh_cache()

            result = await loop.run_in_executor(_long_task_executor, run_with_capacity, job_id, _run)
            job_store.succeed(job_id, result)
            invalidate_storage_cache()
        except JobCancelledError:
            # 已被 reap/手动取消终止: job 状态已由 terminate() 写为 failed,
            # 拉取线程在分块回调处自行退出, 这里无需(也无法)再写状态。
            logger.warning("pipeline job %s cancelled", job_id)
        except Exception as e:
            logger.exception("pipeline job failed")
            job_store.fail(job_id, str(e))
            invalidate_storage_cache()
        finally:
            release_run_slot(job_id)

    asyncio.create_task(task())
    return {"job_id": job_id, "reused": False}


def _sync_etf_adj(repo, capset, progress) -> None:
    """补齐 ETF 除权因子 (失败降级为忽略)。

    日K 落盘时按因子算前复权, 因子文件缺失/落后会让复权价停在旧口径 ——
    数据页单补 ETF 也必须带上这一步, 否则补出来的历史是未复权价。
    """
    from app.data_providers.capabilities import Cap
    from app.market_time import cn_now, cn_today
    from app.services import index_sync

    if not capset.has(Cap.ADJ_FACTOR):
        return
    try:
        inst = repo.get_etf_instruments()
        if inst.is_empty() or "symbol" not in inst.columns:
            return
        symbols = sorted(set(inst["symbol"].to_list()))
        if not symbols:
            return
        progress("sync_index", 15, "补齐 ETF 除权因子…")
        history_start = daily_backfill_window(
            *repo.daily_date_range("etf"), cn_today(),
        )[0]
        adj_path = repo.store.data_dir / "adj_factor_etf" / "all.parquet"
        adj_start = index_sync.etf_adj_factor_window_start(adj_path, history_start)
        index_sync.sync_etf_adj_factor(
            symbols, repo, capset,
            start_time=adj_start,
            end_time=cn_now().replace(tzinfo=None),
        )
    except Exception as e:  # noqa: BLE001 — 因子失败不影响日K补齐
        logger.warning("ETF adj_factor skipped: %s", e)


@router.post("/adj-factor/run")
async def run_adj_factor_now(request: Request) -> dict:
    """独立同步除权因子(全历史 + 受影响个股 enriched 局部重算), 任务化+进度轮询。

    与盘后管道共用单飞与重任务槽 (两者写同一批 parquet); 门控与矩阵
    usable 同口径: 生效源未声明 adj_factor 且无其他可用源时 400。
    """
    from app.data_providers import custom as custom_sources
    from app.data_providers.capabilities import Cap
    from app.services import preferences

    capset = request.app.state.capabilities
    adj_provider = preferences.get_adj_factor_provider()
    if not (capset.has(Cap.ADJ_FACTOR)
            or custom_sources.provider_has_dataset(adj_provider, "adj_factor")):
        raise HTTPException(
            status_code=400,
            detail="除权因子能力不可用: 请先在 设置 → 数据源 中配置可用数据源",
        )
    repo = request.app.state.repo
    return await _submit_job(
        repo,
        getattr(request.app.state, "quote_service", None),
        lambda progress: (lambda: daily_pipeline.run_adj_factor_sync(repo, capset, on_progress=progress)),
    )


@router.post("/dataset/{dataset}/run")
async def run_dataset_sync(dataset: str, request: Request) -> dict:
    """按单个数据集补齐 —— 数据页每一行的「补齐」按钮。

    与 /run 的区别: 整条管道会把日K/除权/分钟/指数/ETF 全跑一遍, 用户只想补
    缺的那一份时既慢又可能撞上游限流。这里只跑目标数据集, 共用同一条
    _submit_job 链路 (单飞 / 重任务槽 / 行情暂停 / 缓存失效)。

    dataset 取值与数据页表格的 key 一致:
      daily / adj_factor / minute / index / etf / instruments / financials / enriched
    """
    from app.services import preferences

    repo = request.app.state.repo
    capset = request.app.state.capabilities
    quote_service = getattr(request.app.state, "quote_service", None)
    data_dir = repo.store.data_dir

    def _need(ok: bool, msg: str) -> None:
        if not ok:
            raise HTTPException(status_code=400, detail=msg)

    if dataset == "daily":
        from app.data_providers.capabilities import Cap
        _need(capset.has(Cap.KLINE_DAILY_BATCH), "日K能力不可用: 请先在 设置 → 数据源 中配置可用数据源")

        def _run(progress):
            def body():
                from app.jobs.daily_pipeline import _refresh_single_view, _resolve_universe
                from app.market_time import cn_today
                from app.services import kline_sync
                symbols = _resolve_universe(capset, repo)
                start, end = daily_backfill_window(
                    repo.earliest_daily_date(), repo.latest_daily_date(), cn_today(),
                )
                # stage_pct 是**本阶段内**的进度 0-100 (前端按它画阶段进度条),
                # progress 是整任务百分比。两者不能混: 把阶段自己的 70% 片段
                # 塞进 stage_pct, 阶段进度条就永远到不了 100 —— 看着像卡住。
                progress("sync_daily", 10, f"补齐日K {len(symbols)} 只标的…", stage_pct=0)
                written = kline_sync.sync_and_persist_daily_batch(
                    symbols, repo, capset,
                    start_date=start, end_date=end,
                    on_chunk_done=lambda cur, tot: progress(
                        "sync_daily", 10 + int(70 * cur / tot), f"日K 批次 {cur}/{tot}",
                        stage_pct=int(100 * cur / tot), skip_log=True,
                    ),
                )
                _refresh_single_view(repo, "kline_daily")

                # 除权因子与日K同窗口一起补 —— 因子窗口在 run_adj_factor_sync 里
                # 钳在本地日K起点, 只补因子永远追不上日K的深度。两个按钮互相死锁:
                # 单点「日K补齐」因子停在旧范围, 单点「除权因子补齐」又被旧日K钳住。
                # 补齐日K时顺手把因子拉到同一窗口, 才能一起到 10 年。
                adj_written = 0
                if capset.has(Cap.ADJ_FACTOR):
                    progress("sync_adj", 80, "同步除权因子…", stage_pct=0)
                    try:
                        adj_written, _ = kline_sync.sync_adj_factor(
                            symbols, repo, capset, start_time=start, end_time=end,
                            on_chunk_done=lambda cur, tot: progress(
                                "sync_adj", 80 + int(15 * cur / tot),
                                f"除权因子批次 {cur}/{tot}",
                                stage_pct=int(100 * cur / tot), skip_log=True,
                            ),
                        )
                        _refresh_single_view(repo, "adj_factor")
                    except Exception as e:  # noqa: BLE001 — 因子失败不该让日K补齐整体判失败
                        progress("sync_adj", 95, f"除权因子同步失败: {e}")
                        logger.warning("daily fill: adj_factor sync failed: %s", e)
                return {
                    "rows_written": written,
                    "adj_rows_written": adj_written,
                    "symbols": len(symbols),
                }
            return body

        return await _submit_job(repo, quote_service, _run, long_running=True)

    if dataset == "adj_factor":
        from app.data_providers import custom as custom_sources
        from app.data_providers.capabilities import Cap
        adj_provider = preferences.get_adj_factor_provider()
        _need(
            capset.has(Cap.ADJ_FACTOR)
            or custom_sources.provider_has_dataset(adj_provider, "adj_factor"),
            "除权因子能力不可用: 请先在 设置 → 数据源 中配置可用数据源",
        )
        return await _submit_job(
            repo, quote_service,
            lambda progress: (lambda: daily_pipeline.run_adj_factor_sync(repo, capset, on_progress=progress)),
        )

    if dataset == "minute":
        from app.api.kline import _minute_allowed
        _need(_minute_allowed(capset), "分钟K能力不可用: 请先在 设置 → 数据源 中配置可用数据源")
        # 数据页「补齐」的目标是补满源能给的深度 (97 交易日), 不是偏好里那 5 天。
        # 偏好 (minute_sync_days, 上限 30) 服务于盘中增量刷新, 与这里语义不同 ——
        # 用它当补齐窗口会让分钟历史永远只有几天。实际拉多少仍由
        # _minute_incremental_start 决定 (本地已有的不重拉)。
        days = minute_backfill_trading_days()

        def _run(progress):
            def body():
                from app.jobs.daily_pipeline import _refresh_single_view, _resolve_minute_symbols
                from app.market_time import cn_today
                from app.services import kline_sync
                symbols = _resolve_minute_symbols(capset, repo)
                # 本地不足源深度 → 向前扩展; 已够 → 常规增量。不这样分, 增量模式只从
                # 「最落后标的的末根 K」续拉, 历史缺口永远补不上。
                need_backfill = minute_needs_backfill(repo.earliest_minute_date(), cn_today())
                progress("sync_minute", 5, f"补齐分钟K {len(symbols)} 只标的…")
                written = kline_sync.sync_and_persist_minute(
                    symbols, repo, capset, days=days,
                    extend_backward=need_backfill,
                    # 数据页「补齐」是全市场例行补齐, 走整分区文件通道。
                    # 是否真的走成由覆盖率闸决定 (少量标的时整文件反而慢 6 倍)。
                    prefer_bulk=True,
                    on_chunk_done=lambda cur, tot, seg="": progress(
                        "sync_minute", 5 + int(90 * cur / tot), f"分钟K 批次 {cur}/{tot}",
                        stage_pct=int(100 * cur / tot), skip_log=True,
                    ),
                )
                _refresh_single_view(repo, "kline_minute")
                return {"rows_written": written, "symbols": len(symbols), "days": days}
            return body

        # 分钟K数据量是日K的 ~240 倍, 与 /api/kline/sync_minute 同取长任务档
        return await _submit_job(repo, quote_service, _run, long_running=True)

    if dataset in ("index", "etf"):
        from app.data_providers.capabilities import Cap
        _need(capset.has(Cap.KLINE_DAILY_BATCH), "指数/ETF 能力不可用: 请先在 设置 → 数据源 中配置可用数据源")

        def _run(progress):
            def body():
                from app.jobs.daily_pipeline import _refresh_single_view
                from app.market_time import cn_today
                from app.services import index_sync
                # 指数与 ETF 共用 index_instruments 维表, 先确保维表就绪
                index_sync.sync_index_instruments(repo)
                # 与每日管道同口径: 有历史就从最新日续拉, 首次同步才拉满 N 年。
                # (以前这里固定用 daily_backfill_window —— 历史不足 5 年时每天
                #  都把最多 5 年全市场重下一遍, 补一次 ETF/指数要按分钟计。)
                lo, hi = repo.daily_date_range(dataset)
                start = incremental_daily_start(lo, hi, cn_today())
                end = _dt.combine(cn_today(), _dt.max.time())

                def _chunk(cur: int, tot: int) -> None:
                    # 长同步期间阶段进度不能停在 20% 一动不动
                    progress(
                        "sync_index", 20 + int(70 * cur / tot) if tot else 90,
                        f"{'指数' if dataset == 'index' else 'ETF'}日K 批次 {cur}/{tot}",
                        stage_pct=int(100 * cur / tot) if tot else 100,
                        skip_log=cur < tot,
                    )

                if dataset == "index":
                    progress("sync_index", 20, "补齐指数日K…")
                    rows = index_sync.sync_and_persist_index_daily(
                        repo, capset, start_date=start, end_date=end,
                        on_chunk_done=_chunk,
                    )
                    _refresh_single_view(repo, "kline_index_daily")
                    _refresh_single_view(repo, "kline_index_enriched")
                else:
                    index_sync.sync_etf_instruments(repo)
                    _sync_etf_adj(repo, capset, progress)
                    progress("sync_index", 20, "补齐 ETF 日K…")
                    rows = index_sync.sync_and_persist_etf_daily(
                        repo, capset, start_date=start, end_date=end,
                        on_chunk_done=_chunk,
                    )
                    # append_* 只写分区, 视图要单独刷 —— 不刷则 DuckDB 仍读旧分区清单
                    _refresh_single_view(repo, "kline_etf_daily")
                    _refresh_single_view(repo, "kline_etf_enriched")
                progress("sync_index", 95, f"完成, {rows} 行")
                return {"rows_written": rows, "dataset": dataset}
            return body

        return await _submit_job(repo, quote_service, _run, long_running=True)

    if dataset == "instruments":
        def _run(progress):
            def body():
                from app.jobs.daily_pipeline import _refresh_instruments_view
                from app.services import instrument_sync
                progress("instruments", 20, "同步标的维表…")
                rows = instrument_sync.sync_instruments(data_dir)
                _refresh_instruments_view(repo)
                return {"rows_written": rows}
            return body

        return await _submit_job(repo, quote_service, _run)

    if dataset == "enriched":
        def _run(progress):
            def body():
                from app.indicators.pipeline import enriched_progress_hooks, run_pipeline
                progress("compute_enriched", 10, "重算 enriched…")
                on_batch, on_merge = enriched_progress_hooks(
                    progress, compute_from=10, compute_to=85,
                    merge_from=85, merge_to=95,
                )
                written = run_pipeline(
                    on_batch_done=on_batch,
                    on_merge_done=on_merge,
                )
                return {"rows_written": written}
            return body

        return await _submit_job(repo, quote_service, _run, long_running=True)

    if dataset == "financials":
        from app.services.financial_sync import _financial_available

        fs = getattr(request.app.state, "financial_scheduler", None)
        # 两种「不可用」必须分开报, 否则把用户引向错误的修法:
        #   调度器没挂上 = lifespan 没走到初始化那一步 (启动链异常 / 非标准挂载方式),
        #     用户去「设置 → 数据源」改配置永远修不好, 只能重启后端 → 503;
        #   调度器在、但没有任何生效数据源声明 financial → 真缺配置 → 409 + 指引。
        if fs is None:
            raise HTTPException(
                status_code=503,
                detail="财务调度器未初始化（后端启动未完成），请重启后端后再试",
            )
        if not _financial_available():
            raise HTTPException(
                status_code=409,
                detail="财务数据源不可用: 请先在 设置 → 数据源 中配置可用的财务数据源",
            )
        # 财务同步自带线程与防并发 (_is_syncing), 且不写 K 线 parquet —— 不占重任务槽。
        # 进度靠轮询 /api/financials/status 的 syncing 字段, 不在这张 job 表里。
        result = fs.trigger(None)
        if not result.get("started"):
            raise HTTPException(
                status_code=409,
                detail=result.get("reason") or "财务同步已在运行",
            )
        return {"started": True, "poll": "/api/financials/status"}

    raise HTTPException(
        status_code=400,
        detail=f"未知数据集: {dataset}",
    )


@router.get("/jobs/{job_id}")
def get_job(job_id: str) -> dict:
    # 每次轮询都检查卡死 job — 前端持续轮询, 进度停滞超阈值后必定自愈,
    # 无需用户再次手动点「同步」。
    job_store.reap_stale()
    j = job_store.get(job_id)
    if not j:
        raise HTTPException(status_code=404, detail="job not found")
    return j


@router.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str) -> dict:
    """手动取消一个 running 的 job(协作式: 拉取线程在当前分块完成后自行退出)。"""
    j = job_store.get(job_id)
    if not j:
        raise HTTPException(status_code=404, detail="job not found")
    if j["status"] not in ("running", "pending"):
        raise HTTPException(status_code=400, detail=f"job status is {j['status']}, cannot cancel")
    job_store.terminate(job_id, "用户手动取消")
    return {"cancelled": job_id}


@router.get("/jobs")
def list_jobs(limit: int = 20) -> dict:
    # 列表是页面无活跃任务时唯一的轮询源, 也必须回收: 只靠单 job 轮询与
    # /run 触发 reap 时, 一个卡在排队/停滞的任务在没人盯 id 的会话里永远
    # 不被回收, 而 create() 又会把新请求复用到它身上(reused), 用户点补齐
    # 毫无反应, 只能等阈值或重启进程。
    job_store.reap_stale()
    return {
        "active_id": job_store.active_id(),
        "jobs": job_store.list_recent(limit=limit),
    }
