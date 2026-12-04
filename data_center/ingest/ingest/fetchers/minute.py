"""分钟 fetcher: 历史回补 (正式分区) + 盘中瞬态 (点目录)。

两条路径语义不同, 别混:

  | | 目标 | 谁消费 | 收盘后 |
  | --- | --- | --- | --- |
  | 历史回补 | ``kline_minute/date=*/part.parquet`` | 客户端同步落盘 | 保留 |
  | 盘中瞬态 | ``.intraday_minute/`` ``.index_minute/`` | 中心 ``/v1/full_minute`` ``/v1/minute?asset=index`` | **清理** |

★ 盘中瞬态目录**必须**是点开头。中心扫描 ``data/<table>/date=*``, 正式分区
和瞬态目录若同名会在同一份快照里互相覆盖, 盘中分钟会污染历史分钟。

★ 分钟落盘的是**原始价** (adjust=None)。客户端 ``minute_adjust`` 三层架构
在读取时投影前复权; ingest 写复权价就是双重复权, 且会随因子更新而失效
(历史分钟分区里的复权价不会自动跟着新因子变)。基准标记 ``.raw_basis``
由客户端维护, ingest 不碰。

★ 指数分钟不落正式分区: 客户端历史上就不落 (只读不落盘), 落盘会改变
数据布局。瞬态目录里盘中有效, 收盘即清 —— 分时图用完就扔。
"""

from __future__ import annotations

import logging
from datetime import datetime
from datetime import time as dtime

import polars as pl

from ingest import contract, progress
from ingest.client import ElTdxClient, ElTdxError
from ingest.clock import cn_now, cn_today
from ingest.normalize import minute_rows, symbol_to_eltdx
from ingest.parallel import bounded_map
from ingest.staging import StageWriter
from ingest.store import clear_dir, table_dir, upsert_partition

logger = logging.getLogger(__name__)

_MINUTE_BARS_PER_DAY = 240
# 上游 1 分钟线的**硬上限**, 不是我们的保守取值:
#   2026-12-03 实测 sh600519 / sh510050, max_pages 从 200 加到 800 (翻 4 倍
#   请求量) 返回仍是 21840 根 = 91 个交易日, 最早固定 2026-07-22; anchor_date
#   往前锚 (2023-12 / 2024-06) 直接返回 0 根。
# 所以「分钟要 2 年」无法实现 —— 97 已经是贴着上限取满 (91 个交易日 + 停牌
# 冗余)。想拿更长分钟历史, 只能从现在起每天落盘往前攒, 别指望回补。
_MINUTE_HISTORY_DAYS = 97  # 上游实测深度: 再多取只会拿到空页
_FRAME_SYMBOLS = 200  # 每帧聚合的标的数 → StageWriter 的输入粒度
_WORKERS = 12

# 盘中轮询窗口: 9:25 竞价起, 15:05 收盘后留 5 分钟余量
_INTRADAY_START = dtime(9, 25)
_INTRADAY_END = dtime(15, 5)


def _count_for_window(span_days: int) -> int:
    return min(_MINUTE_HISTORY_DAYS, span_days + 3) * _MINUTE_BARS_PER_DAY


def _fetch_one(client: ElTdxClient, symbol: str, count: int,
               start_dt: datetime | None, end_dt: datetime | None) -> pl.DataFrame:
    try:
        bars = client.kline(symbol_to_eltdx(symbol), period_name="1m", count=count)
    except ElTdxError as e:
        raise ElTdxError(f"分钟K {symbol}: {e}") from e
    rows = minute_rows(symbol, bars, start_dt, end_dt)
    return pl.DataFrame(rows, schema=contract.MINUTE) if rows else pl.DataFrame(
        schema=contract.MINUTE)


def _safe_fetcher(client: ElTdxClient, count: int,
                  start_dt: datetime | None, end_dt: datetime | None,
                  failed: list[str], label: str):
    """worker 工厂: 单只失败吞掉并记入 ``failed``, 返回 None 不毒化整轮。

    全量重修 / 盘中轮询都跑在 ``bounded_map`` 上, 一票抛错会让迭代器整体崩、
    ``finally`` 丢掉整批 staging。个别票停牌/超时属常态, 让它们跳过、其余照常
    落盘; merge 只增不减, 下一轮还能补回。极端情况 (全部失败 = 上游整体不可用)
    由调用方在收尾时判 ``len(failed)`` 决定是否上抛。
    """
    def _w(symbol: str) -> pl.DataFrame | None:
        try:
            return _fetch_one(client, symbol, count, start_dt, end_dt)
        except Exception as e:  # noqa: BLE001 — 单只失败跳过, 不毒化整轮
            failed.append(symbol)
            logger.warning("%s %s 跳过: %s", label, symbol, str(e)[:200])
            return None
    return _w


_HISTORY_TABLE = {"stock": "kline_minute", "etf": "kline_etf_minute"}

def sync_history(client: ElTdxClient, data_dir, symbols: list[str], *, days: int = 97,
                 asset: str = "stock") -> int:
    """历史分钟回补 → ``kline_minute`` (股票) / ``kline_etf_minute`` (ETF)。

    ``days`` 受上游深度限制 (约 97 个交易日), 缺省即取满 —— 中心是客户端的唯一
    数据源, 这里留余量等于给客户端的分钟窗口设了上限。
    ETF 与股票同协议, 只是落不同表。

    除首次回补外, 也作为「每日盘后核验重修」自动跑 (17:10): 全量重拉 97 天再做
    merge-upsert —— 只增不减, 把盘中增量补不到的残缺口 (某票连续多日缺失、早期
    爬坡段行数偏少) 按上游权威数据覆盖补全。深度窗口外的老缺口补不回来 (上游
    没有), 保持原样。merge 的语义保证重拉不会删掉已有行。
    """
    table = _HISTORY_TABLE.get(asset)
    if table is None:
        raise ValueError(f"不支持的分钟资产: {asset!r} (可用: {', '.join(_HISTORY_TABLE)})")
    if not symbols:
        return 0
    count = _count_for_window(days)
    writer = StageWriter(data_dir, table)
    # 单只失败不中断整轮: 全量重修每天自动跑, 一次上游超时打死整轮等于当天白跑、
    # 已有数据也提交不了 (bounded_map 一抛错, finally 就丢掉全部 staging)。
    # 让 worker 自己吞掉失败并返回 None, 其余照常 merge —— merge 只增不减,
    # 下一轮还能补回这一只。
    failed: list[str] = []
    _safe_fetch = _safe_fetcher(client, count, None, None, failed, f"分钟历史 {asset}")

    try:
        buf: list[pl.DataFrame] = []
        for i, frame in enumerate(
            bounded_map(_safe_fetch, symbols, workers=_WORKERS), 1
        ):
            if frame is not None:
                buf.append(frame)
                if len(buf) >= _FRAME_SYMBOLS:
                    writer.add(_frame(buf))
                    buf = []
            progress.tick(i, len(symbols), f"分钟历史 {asset} {i}/{len(symbols)}")
        if buf:
            writer.add(_frame(buf))
        total = writer.commit()
    finally:
        writer.close()  # commit 已清理时是幂等 no-op
    if failed:
        logger.warning("%s 历史回补: %d 只失败已跳过 (%s)", table, len(failed),
                       ", ".join(failed[:10]) + ("…" if len(failed) > 10 else ""))
        # 全部失败 = 上游整体不可用, 如实报错让调度记录 last_error;
        # 部分失败属常态 (个别票停牌/超时), 照常成功, merge 下一轮补回。
        if len(failed) == len(symbols):
            raise ElTdxError(f"分钟历史 {asset}: 全部 {len(symbols)} 只取数失败")
    logger.info("%s 历史回补: %d 行 / %d 只 (失败 %d)", table, total, len(symbols), len(failed))
    return total


def _frame(frames: list[pl.DataFrame]) -> pl.DataFrame:
    non_empty = [f for f in frames if not f.is_empty()]
    if not non_empty:
        return pl.DataFrame(schema=contract.MINUTE)
    return contract.conform(pl.concat(non_empty, how="vertical"), contract.MINUTE)


def sync_intraday(client: ElTdxClient, data_dir,
                  stock_symbols: list[str], index_symbols: list[str],
                  etf_symbols: list[str] | None = None) -> dict[str, int]:
    """盘中一轮: 股票 → ``.intraday_minute``, 指数 → ``.index_minute``,
    ETF → ``.etf_intraday_minute``。

    只取「今日窗口」(count 模式尾部天然带前一交易日余量, 按今日过滤掉)。
    ETF 单独瞬态目录: 客户端 ``/v1/full_minute?asset=etf`` 和股票同日修复轮分开取,
    共用 × 股票目录会把 ETF 行当成股票分钟发出去。
    """
    today = cn_today()
    start_dt = datetime.combine(today, dtime(9, 25))
    written: dict[str, int] = {}

    count = _MINUTE_BARS_PER_DAY + 30
    for table, symbols in (("intraday_minute", stock_symbols),
                           ("index_minute", index_symbols),
                           ("etf_intraday_minute", etf_symbols or [])):
        if not symbols:
            continue
        # 盘中每几分钟一轮, 全市场帧一次性拼起来是 134 万行 ≈ 数百 MB 的峰值。
        # 走 StageWriter: 边取边按日攒, 收尾时对当日分区只 upsert 一次。
        # 单只失败跳过不毒化整轮 (盘中每 60s 一轮, 一票拖垮整盘等于全市场丢一分钟)。
        writer = StageWriter(data_dir, table)
        failed: list[str] = []
        try:
            for frame in bounded_map(
                _safe_fetcher(client, count, start_dt, None, failed, f"盘中分钟 {table}"),
                symbols, workers=_WORKERS,
            ):
                if frame is not None:
                    writer.add(frame)
            written[table] = writer.commit()
        finally:
            writer.close()
        # 全部失败 = 上游整体不可用, 上抛让调度记录 last_error (部分失败属常态)。
        if len(failed) == len(symbols):
            raise ElTdxError(f"盘中分钟 {table}: 全部 {len(symbols)} 只取数失败")
        if failed:
            logger.warning("盘中分钟 %s: %d/%d 只失败已跳过", table, len(failed),
                           len(symbols))

    # 收盘后: 先把当日瞬态分钟并入正式分区, 再清瞬态。
    #
    # 盘中只写瞬态目录, 正式 kline_minute / kline_etf_minute 永远停在昨天 ——
    # 若不并, 当日收盘后的正式分钟要等下一轮 minute_history 回补才补齐 (而那要
    # 全量重拉 97 天)。这里把今日瞬态「增量」并入正式当日分区: 读瞬态当日文件
    # → upsert 进正式 date=今日, 幂等且不去碰历史。指数不落正式 (见模块头), 跳过。
    #
    # 只在 >15:05 触发 (收盘后留余量), 此刻瞬态已是当日全量, 并入即定版。
    now = cn_now()
    if now.time() > _INTRADAY_END:
        merged = _commit_transient_to_formal(data_dir, today.isoformat())
        if merged:
            logger.info("收盘并入正式分钟: %s", merged)
        cleared = 0
        for t in ("index_minute", "intraday_minute", "etf_intraday_minute"):
            cleared += clear_dir(table_dir(data_dir, t))
        if cleared:
            logger.info("收盘清理瞬态分钟: %d 个文件", cleared)
    return written


# 瞬态 → 正式 的映射。指数不在此表 (指数分钟从不落正式分区, 见模块头)。
_TRANSIENT_TO_FORMAL = {"intraday_minute": "kline_minute",
                        "etf_intraday_minute": "kline_etf_minute"}


def _commit_transient_to_formal(data_dir, day: str) -> dict[str, int]:
    """把 ``day`` 当日的瞬态分钟并入正式分区, 返回 {正式表: 合并后行数}。

    幂等: 读瞬态当日分区 → upsert 进正式当日分区 (唯一键 merge)。只碰当日,
    不动历史。瞬态无该日分区时跳过 (空仓/停牌日)。
    """
    merged: dict[str, int] = {}
    for transient, formal in _TRANSIENT_TO_FORMAL.items():
        out = table_dir(data_dir, transient) / f"date={day}" / "part.parquet"
        if not out.exists():
            continue
        rows = pl.read_parquet(out)
        if not rows.is_empty():
            merged[formal] = upsert_partition(data_dir, formal, day, rows)
    return merged


def in_intraday_window(now: datetime | None = None) -> bool:
    n = now or cn_now()
    if n.weekday() >= 5:
        return False
    return _INTRADAY_START <= n.time() <= _INTRADAY_END
