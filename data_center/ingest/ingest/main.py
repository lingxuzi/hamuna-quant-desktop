"""ingest 常驻进程 —— 调度 + 任务编排。

用法:
    uv run python -m ingest --data ../data          # 常驻
    uv run python -m ingest --data ../data --once daily_pipeline
    uv run python -m ingest --data ../data --selfcheck   # 只验证契约, 不取数

★ 调度循环单线程串行: 取数任务是慢活 (全市场日K约 2~3 分钟), 并发跑只会让上游
限流。1s 循环里按 schedule 判定该跑什么, 同一任务同分钟只触发一次。
管理员手动任务走独立通道 (见 ``_CHANNEL``), 与调度循环互不阻塞。

★ 失败不退出: 单个任务失败记日志 + 记 last_error, 下一轮照跑。常驻进程被一个
上游超时打死会让中心数据整体断更, 比单日缺数据严重得多。
"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import threading
import time
import traceback
from pathlib import Path

import polars as pl

from ingest import autoctl, contract, fuyao, progress, schedule, store
from ingest.client import ElTdxClient, ElTdxError
from ingest.clock import cn_now, cn_today, is_weekend
from ingest.fetchers import (
    adj_factor, daily, depth5, financial, instruments, market_extra, minute, shares, special,
)
from ingest.live import calendar, premarket, us_overnight

logger = logging.getLogger("ingest")

_STOP = False


def _handle_signal(signum, _frame):
    global _STOP
    logger.info("收到信号 %s, 当前任务跑完后退出", signum)
    _STOP = True


# ── 标的池 ────────────────────────────────────────────────────────────

def _read_symbols(data_dir: Path, table: str, filename: str) -> list[str]:
    path = data_dir / table / filename
    if not path.exists():
        return []
    try:
        return pl.read_parquet(path, columns=["symbol"])["symbol"].to_list()
    except Exception as e:  # noqa: BLE001
        logger.warning("%s 读取失败: %s", path, e)
        return []


def universe(data_dir: Path) -> dict[str, list[str]]:
    """当前标的池。维表未同步时返回空 —— 调用方据此跳过, 不用猜。"""
    return {
        "stock": _read_symbols(data_dir, "instruments", "instruments.parquet"),
        "index": _read_symbols(data_dir, "instruments_index", "instruments_index.parquet"),
        "etf": _read_symbols(data_dir, "instruments_etf", "instruments_etf.parquet"),
    }


# ── 任务 ──────────────────────────────────────────────────────────────

def task_instruments(client: ElTdxClient, data_dir: Path) -> dict:
    """维表同步。股票 / 指数 / ETF 三张表。"""
    progress.plan(3)
    return {
        "stock": instruments.sync_stock_instruments(client, data_dir),
        "index": instruments.sync_index_instruments(client, data_dir),
        "etf": instruments.sync_etf_instruments(client, data_dir),
    }


def task_shares(client: ElTdxClient, data_dir: Path) -> dict:
    """历史股本单独重跑 (bootstrap / 手动)。daily_pipeline 也带一次。"""
    return shares.sync_shares(client, data_dir, universe(data_dir)["stock"])


def task_daily_pipeline(client: ElTdxClient, data_dir: Path) -> dict:
    """盘后主管道: 维表 → 除权/股本 → 日K (指数/ETF) → 日K (股票)。

    顺序不能改:
      1. 维表 —— 标的池是后面所有步骤的输入;
      2. **除权因子先拉** —— 客户端 ``indicators.pipeline`` 用这份因子链算前复权,
         因子比日K晚到一天, 客户端那天的复权价就是错的;
      3. 日K —— 股票放最后, 因为它最慢, 前面失败也不阻塞指数/ETF 的可读性。
    **历史股本**与除权同源 (eltdx 股本变迁), 同为日K下游分母, 与除权同一步拉。

    进度步数在这里统一 plan: 维表(可能跳过) + (除权+股本) + 日K 每个非空资产各一步,
    fetcher 只负责报「我走到第几步」。
    """
    out: dict = {}
    u = universe(data_dir)
    # 步数与实际会走的步对齐 —— 少算进度走不满, 多算走满早于 100%。
    # plan() 只增不减: task_instruments 自己的 plan(3) 不会把这里算的总数改小。
    need_inst = not u["stock"]
    n_assets = sum(1 for a in ("index", "etf", "stock") if u[a])
    progress.plan(3 * int(need_inst) + 2 + n_assets)

    if need_inst:
        progress.step("维表")
        out["instruments"] = task_instruments(client, data_dir)
        u = universe(data_dir)

    progress.step("除权因子")
    out["adj_factor"] = adj_factor.sync_adj_factor(
        client, data_dir, {"stock": u["stock"], "etf": u["etf"]})
    out.update(shares.sync_shares(client, data_dir, u["stock"]))
    # 扶摇只在股票日K上做兜底 (补 eltdx 判坏/缺失的行), 未配 key 时 fy=None。
    fy = _fuyao_or_skip()
    try:
        out["daily"] = daily.sync_daily(client, data_dir, {
            "index": u["index"], "etf": u["etf"], "stock": u["stock"]}, fy=fy)
    finally:
        if fy is not None:
            fy.close()
    return out


def task_depth_finalize(client: ElTdxClient, data_dir: Path) -> int:
    day = cn_today()
    if is_weekend(day):
        return 0
    symbols = universe(data_dir)["stock"]
    return depth5.sync_depth5(client, data_dir, symbols, day)


def task_minute_intraday(client: ElTdxClient, data_dir: Path) -> dict:
    u = universe(data_dir)
    return minute.sync_intraday(client, data_dir, u["stock"], u["index"], u["etf"])


def task_minute_history(client: ElTdxClient, data_dir: Path) -> dict:
    """分钟历史回补: 股票 + ETF 各一张正式分区表 (空仓首次补齐用)。

    股票/ETF 串行 —— 两者共用同一个 eltdx 连接池 (16 路), 同时跑只会在池上排队,
    却把内存峰值翻倍 (90 天 × 5000 只的 DataFrame 缓冲)。
    """
    u = universe(data_dir)
    out: dict[str, int] = {}
    todo = [(a, s) for a, s in (("stock", u["stock"]), ("etf", u["etf"])) if s]
    progress.plan(len(todo) or 1)
    for asset, symbols in todo:
        progress.step(f"分钟历史 {asset} ({len(symbols)} 只)")
        out[asset] = minute.sync_history(client, data_dir, symbols, asset=asset)
    return out


def task_trading_calendar(client: ElTdxClient, data_dir: Path) -> dict:
    return calendar.run_once(data_dir, client)


# 带内部状态的任务 (premarket 需要上一轮 payload 做 stale 回退)
_state: dict[str, dict] = {}


def task_premarket(client: ElTdxClient, data_dir: Path) -> dict | None:
    payload = premarket.run_once(data_dir, _state.get("premarket"))
    if payload is not None:
        _state["premarket"] = payload
    return payload


def task_us_overnight(client: ElTdxClient, data_dir: Path) -> bool:
    return us_overnight.run_once(data_dir)

def task_data_health(client: ElTdxClient, data_dir: Path) -> dict:
    """完整性轮询: 表落后就补派所属任务 (走后台通道, 不阻塞本任务)。"""
    from ingest import healthcheck

    return healthcheck.run_once(
        data_dir,
        dispatch=lambda name: start_job(name, client, data_dir),
        disabled=autoctl.load_disabled(data_dir),
    )


# ── 扶摇派生的非行情数据 (财务 / 龙虎榜 / 竞价 / 概念行业) ──
# 不共用 eltdx client; fuyao 是独立 HTTP 源, 未配 CENTER_FUYAO_KEY 时整体跳过。

def _fuyao_or_skip() -> fuyao.FuyaoClient | None:
    if not fuyao.configured():
        logger.info("CENTER_FUYAO_KEY 未配置, 跳过扶摇相关任务")
        return None
    return fuyao.FuyaoClient()


def task_financial(client: ElTdxClient, data_dir: Path) -> dict:
    fc = _fuyao_or_skip()
    if fc is None:
        return {}
    try:
        return financial.sync_financials(fc, data_dir, universe(data_dir)["stock"])
    finally:
        fc.close()


def task_financial_history(client: ElTdxClient, data_dir: Path) -> dict:
    """历史回补 (一次性手动): 三表 + 指标拉到扶摇上限 ~20 期/~5 年。

    不进日程 —— 约 3.7h, 手动 ``--once financial_history`` 触发。
    """
    fc = _fuyao_or_skip()
    if fc is None:
        return {}
    try:
        return financial.sync_financials_history(
            fc, data_dir, universe(data_dir)["stock"])
    finally:
        fc.close()


def task_dragon_tiger(client: ElTdxClient, data_dir: Path) -> dict:
    fc = _fuyao_or_skip()
    if fc is None:
        return {}
    try:
        return special.sync_dragon_tiger(fc, data_dir)
    finally:
        fc.close()


def task_auction_benchmark(client: ElTdxClient, data_dir: Path) -> dict:
    fc = _fuyao_or_skip()
    if fc is None:
        return {}
    try:
        return special.sync_auction_benchmark(fc, data_dir)
    finally:
        fc.close()


def task_board_membership(client: ElTdxClient, data_dir: Path) -> dict:
    fc = _fuyao_or_skip()
    if fc is None:
        return {}
    try:
        return special.sync_board_membership(fc, data_dir)
    finally:
        fc.close()


def task_market_extra(client: ElTdxClient, data_dir: Path) -> dict:
    """三张 eltdx 汇总表: 市场统计 / 涨跌停价 / 资金流。

    合在一个任务里, 因为它们共用同一个全市场标的池, 且都是「按日落一行」——
    拆成三个 cron 只是让调度表多三行、进度条多三段, 没有任何收益。

    ★ 三者只能取当日: market_stat 上游无 trade_date; money_flow 上游只留 60 天;
      price_limit 虽然能回填, 但日常调度只取当天 (回填走 ``backfill_price_limit``)。
    ★ 必须在 15:00 收盘之后跑, 且要等上游把当日汇总算完。16:20 是实测安全点。
    """
    day = cn_today()
    if is_weekend(day):
        return {}
    symbols = universe(data_dir)["stock"]
    if not symbols:
        logger.warning("market_extra: 股票维表为空, 跳过本轮")
        return {}
    progress.plan(3)
    return {
        "market_stat": market_extra.sync_market_stat(client, data_dir, day),
        "price_limit": market_extra.sync_price_limit(client, data_dir, symbols, day),
        "money_flow": market_extra.sync_money_flow(client, data_dir, symbols, day),
    }


TASKS = {
    "instruments": task_instruments,
    "daily_pipeline": task_daily_pipeline,
    "shares": task_shares,
    "depth_finalize": task_depth_finalize,
    "minute_intraday": task_minute_intraday,
    "minute_history": task_minute_history,
    "trading_calendar": task_trading_calendar,
    "premarket": task_premarket,
    "us_overnight": task_us_overnight,
    # 扶摇派生: 财务 (季报频率)、榜单/竞价 (每交易日盘后)、概念行业 (周频)
    "financial": task_financial,
    "financial_history": task_financial_history,
    "dragon_tiger": task_dragon_tiger,
    "auction_benchmark": task_auction_benchmark,
    "board_membership": task_board_membership,
    "market_extra": task_market_extra,
    "data_health": task_data_health,
}


def run_task(name: str, client: ElTdxClient, data_dir: Path) -> None:
    fn = TASKS[name]
    t0 = time.monotonic()
    logger.info("▶ %s", name)
    try:
        result = fn(client, data_dir)
        logger.info("✓ %s (%.1fs) %s", name, time.monotonic() - t0, result)
    except ElTdxError as e:
        logger.error("✗ %s 上游失败: %s", name, e)
    except Exception:  # noqa: BLE001
        logger.error("✗ %s 异常:\n%s", name, traceback.format_exc())


# ── 首次回补 ──────────────────────────────────────────────────────────

def bootstrap(client: ElTdxClient, data_dir: Path) -> None:
    """空仓首次运行: 维表 → 除权 → 日K(全窗口) → 分钟历史。

    窗口不由调用方给: 日K取到上游深度上限 (≈24 年), 分钟取到 ≈97 个交易日。
    中心是客户端唯一的数据源, 这里少取的部分客户端补不回来。
    """
    logger.info("首次回补: 日K 取满上游深度, 分钟取满可回溯窗口")
    run_task("instruments", client, data_dir)

    run_task("daily_pipeline", client, data_dir)  # 先拉日K (日K 也要 3 分钟)
    # 分钟历史 (股票 + ETF) 走同一任务, 深度上限由 sync_history 自己钳
    t0 = time.monotonic()
    out = task_minute_history(client, data_dir)
    logger.info("✓ minute 历史 (%.1fs) %s", time.monotonic() - t0, out)


def needs_bootstrap(data_dir: Path) -> bool:
    """没有任何日K分区 = 空仓。"""
    return not any((data_dir / "kline_daily").glob("date=*/part.parquet"))


# ── 主循环 ────────────────────────────────────────────────────────────

def loop(client: ElTdxClient, data_dir: Path) -> None:
    if needs_bootstrap(data_dir):
        bootstrap(client, data_dir)

    auto = autoctl.AutoState(data_dir)  # mtime 缓存, 1s 循环免每次读盘
    # 任务 → 上次触发的去重键。cron 按日 (补跑宽限内只跑一次), interval 按分钟。
    fired: dict[str, str] = {}
    logger.info("进入调度循环, %d 个任务", len(schedule.TASKS))
    while not _STOP:
        now = cn_now()
        key = now.strftime("%Y-%m-%d %H:%M")
        day_key = key[:10]
        disabled = auto.disabled()
        for name in schedule.due_tasks(now):
            if name in disabled:
                continue  # 控制台关了自动调度: 跳过, 但手动按钮照常可用
            seen = day_key if name in schedule.CRON_NAMES else key
            if fired.get(name) == seen:
                continue
            fired[name] = seen
            # 有日程但要长跑的 (minute_history: 全量 97 天, 实测约 1 小时) 走后台
            # 通道, 不占 1s 循环 —— 否则循环卡死, 会漏掉后续的 cron (按分钟判定)。
            if name in _SCHEDULED_ASYNC:
                ok, msg = start_job(name, client, data_dir)
                logger.info("调度(后台) %s: %s", name, msg if ok else "跳过: " + msg)
            else:
                run_task(name, client, data_dir)
        time.sleep(1)


# 后台任务句柄: 管理员在控制台触发的手动任务走这里, 不占调度循环。
#
# ★ 并发按客户端同构: 客户端是「任务内部按标的批次并发 (12 路)」, 任务之间串行。
#   这里同样 —— 任务内部并发不变, 任务之间按数据源分通道排队:
#     eltdx 通道容量 1: 日K/分钟/维表/除权四个全市场任务共用同一个 eltdx 连接池,
#       同时跑只会在池上排队, 却把内存峰值翻倍 (服务器 7.7G + swap 已满);
#     fuyao 通道容量 2: 扶摇是 HTTP, 财务逐票 0.12s 节流本来就是瓶颈, 并行两路
#       不会叠加限频;
#     http  通道容量 3: 盘前/美股夜盘/交易日历都是单次外部 HTTP 小请求。
_CHANNEL = {
    "daily_pipeline": "eltdx", "instruments": "eltdx", "minute_history": "eltdx",
    "depth_finalize": "eltdx", "shares": "eltdx", "market_extra": "eltdx",
    "financial": "fuyao", "financial_history": "fuyao", "dragon_tiger": "fuyao",
    "auction_benchmark": "fuyao", "board_membership": "fuyao",
    "premarket": "http", "us_overnight": "http", "trading_calendar": "http",
}
_CHANNEL_CAP = {"eltdx": 1, "fuyao": 2, "http": 3}

# 有日程但必须后台跑的任务: 耗时随上游波动, 同步跑会卡死 1s 调度循环。
# 实测 minute_history 约 1 小时; financial 2026-12-08 跑了 85 分钟, 期间
# premarket / us_overnight 全部停摆, 17:10 的 minute_history 也被挤掉。
# 走 _dispatch 后台通道, 与手动同步共用同一套通道互斥/让位逻辑。
_SCHEDULED_ASYNC = frozenset({"minute_history", "financial"})

_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()
# 手动面排除: minute_intraday 是盘中瞬时任务; data_health 自己就是检查器,
# 手动跑一遍没有意义 (而且它没有对应的 _CHANNEL 通道)。
_MANUAL_ALLOWED = frozenset(TASKS) - {"minute_intraday", "data_health"}


def _run_job(name: str, client: ElTdxClient, data_dir: Path) -> None:
    t0 = time.monotonic()
    with _jobs_lock:
        job = _jobs[name]
        job.update(state="running", progress=0, step=0, steps=0, stage_pct=0,
                   stage="", started_at=cn_now().strftime("%Y-%m-%d %H:%M:%S"))

    def emit(step_no: int, steps: int, pct: int, stage_pct: int, msg: str) -> None:
        with _jobs_lock:
            job.update(progress=pct, step=step_no, steps=steps,
                       stage_pct=stage_pct, stage=msg or job["stage"])

    progress.bind(emit)
    progress.plan(1)  # 不报进度的小任务: 停在 0%, 完成时直接 100%
    try:
        result = TASKS[name](client, data_dir)
        state, message = "succeeded", _job_message(result)
    except Exception as e:  # noqa: BLE001 — 后台任务失败只记状态, 不杀进程
        logger.error("手动任务 %s 失败:\n%s", name, traceback.format_exc())
        state, message = "failed", str(e)[:500]
    finally:
        progress.unbind()
    with _jobs_lock:
        job.update(state=state, message=message,
                   progress=100 if state == "succeeded" else job["progress"],
                   finished_at=cn_now().strftime("%Y-%m-%d %H:%M:%S"),
                   seconds=round(time.monotonic() - t0, 1))
        _dispatch(job["channel"], client, data_dir)  # 让出通道给排队任务


def _job_message(result: object) -> str:
    if isinstance(result, dict):
        return json.dumps(result, ensure_ascii=False)[:500]
    return str(result)[:500]


def _channel_free(channel: str) -> bool:
    # starting 也要算占位: 线程已起但还没拿到锁那一刻不能算空位
    busy = sum(1 for j in _jobs.values() if j.get("channel") == channel
               and j.get("state") in ("starting", "running"))
    return busy < _CHANNEL_CAP.get(channel, 1)


def _dispatch(channel: str, client: ElTdxClient, data_dir: Path) -> None:
    """按排队顺序把该通道的空位填满。调用方必须持 ``_jobs_lock``。

    先来的先跑 (按 requested_at), 保证点一串任务时顺序可预期。
    """
    if not _channel_free(channel):
        return
    queued = sorted((k for k, j in _jobs.items()
                     if j.get("channel") == channel and j.get("state") == "queued"),
                    key=lambda k: _jobs[k]["requested_at"])
    for task in queued:
        if not _channel_free(channel):
            return
        _jobs[task]["state"] = "starting"  # 占位, 防止重复派发
        threading.Thread(
            target=_run_job, args=(task, client, data_dir),
            name=f"manual-{task}", daemon=True,
        ).start()


# 自动开关读取器 (main() 里按真实 data_dir 建; 测试单独调 job_status 时为 None=全自动)
_auto_state: autoctl.AutoState | None = None


def job_status() -> dict:
    """当前/最近一次手动任务的状态 + 各任务自动开关 (供控制台轮询)。

    ``allowed`` 让控制台按它渲染按钮, 不需要在页面里另抄一份任务清单。
    ``scheduled`` 是有日程自动跑的任务 (可开关自动)。所有任务都有日程;
    个别无日程的 (理论上不存在) 才只能手动。
    """
    disabled = _auto_state.disabled() if _auto_state is not None else set()
    scheduled = sorted(schedule.SCHEDULED)
    with _jobs_lock:
        return {"allowed": sorted(_MANUAL_ALLOWED),
                "scheduled": scheduled,
                "auto": {name: name not in disabled for name in scheduled},
                "jobs": {k: dict(v) for k, v in _jobs.items()}}


def set_auto(name: str, enabled: bool, data_dir: Path) -> tuple[bool, str]:
    """开关某任务的「自动调度」。返回 (是否受理, 说明)。

    只对 ``scheduled`` 里的任务开放 —— 无日程的任务谈自动没意义。
    手动按钮不受影响: 关掉自动只是让调度循环跳过它。
    """
    if name not in schedule.SCHEDULED:
        return False, f"{name!r} 无自动调度, 仅手动触发"
    disabled = autoctl.load_disabled(data_dir)
    if enabled:
        disabled.discard(name)
    else:
        disabled.add(name)
    autoctl.save_disabled(data_dir, disabled)
    return True, "已开启自动同步" if enabled else "已关闭自动同步 (手动仍可用)"


def start_job(name: str, client: ElTdxClient, data_dir: Path) -> tuple[bool, str]:
    """起一个手动任务。返回 (是否受理, 说明)。

    写后即返回 —— 日K/分钟全量要几分钟到几十分钟, 不能让 HTTP 请求一直挂着。
    通道满了就排队 (state=queued), 不拒绝: 用户点了一串任务, 期望是它们依次跑完。
    """
    if name not in _MANUAL_ALLOWED:
        return False, f"不支持手动触发: {name!r}"
    with _jobs_lock:
        job = _jobs.get(name)
        if job is not None and job["state"] in ("queued", "starting", "running"):
            return False, f"{name} 正在运行中, 请等它结束"
        _jobs[name] = {"state": "queued", "message": "", "seconds": None,
                       "progress": 0, "step": 0, "steps": 0, "stage_pct": 0,
                       "stage": "", "channel": _CHANNEL.get(name, "http"),
                       "started_at": None, "finished_at": None,
                       "requested_at": cn_now().strftime("%Y-%m-%d %H:%M:%S")}
        _dispatch(_jobs[name]["channel"], client, data_dir)
        state = _jobs[name]["state"]
    return True, "已受理" if state != "queued" else "已排队 (同通道有任务在跑)"


def unlock_check(data_dir: Path) -> None:
    """启动自检: 瞬态目录必须是点开头, 否则会被中心当成正式分区。"""
    for name in contract.INTRADAY_DATASETS:
        rel = store.TRANSIENT.get(name, name)
        if not rel.startswith("."):
            raise SystemExit(
                f"瞬态数据集 {name!r} 的目录 {rel!r} 必须以点开头 (中心扫描 date=* 会撞车)")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ingest")
    ap.add_argument("--data", type=Path, required=True, help="parquet 数据目录")
    ap.add_argument("--once", choices=sorted(TASKS), help="只跑一个任务后退出")
    # --days 保留但已无效: 窗口一律取上游深度上限, 免得有人以为调小能省事。
    ap.add_argument("--days", type=int, default=365, help=argparse.SUPPRESS)
    ap.add_argument("--selfcheck", action="store_true", help="验证列契约后退出")
    ap.add_argument(
        "--live-port", type=int, default=3019,
        help="实时快照 HTTP 端口 (供 Go serve 回源; 0 关闭; --once/--selfcheck 不启)",
    )
    ap.add_argument("--log-level", default="INFO")
    args = ap.parse_args(argv)

    logging.basicConfig(
        level=args.log_level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        datefmt="%H:%M:%S",
    )
    data_dir = args.data.resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    unlock_check(data_dir)

    if args.selfcheck:
        from ingest import selfcheck

        return 0 if selfcheck.run(data_dir) else 1

    client = ElTdxClient()
    client.prepare()
    try:
        if args.once:
            run_task(args.once, client, data_dir)
            return 0
        # 常驻才起实时服务: 独立线程 + 独立 eltdx 连接, 不阻塞取数主循环。
        if args.live_port:
            from ingest.live import quotesrv

            global _auto_state
            _auto_state = autoctl.AutoState(data_dir)
            quotesrv.serve(args.live_port, jobs={
                "status": job_status,
                "start": lambda name: start_job(name, client, data_dir),
                "toggle": lambda name, enabled: set_auto(name, enabled, data_dir),
            })
        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)
        loop(client, data_dir)
    finally:
        us_overnight.close()
        client.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())