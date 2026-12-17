"""指数 / ETF 数据同步服务。

标的维表与日K都跟随日K数据源: 生效源实现 get_instruments / 提供 index·etf
日K 时直接用它; 源不服务该资产类型时回退默认源 (内置 center)。
"""
from __future__ import annotations

import gc
import json
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import polars as pl

from app.data_providers.capabilities import CapabilitySet
from app.data_providers.repository import KlineRepository
from app.indicators.pipeline import compute_enriched
from app.services import kline_sync, preferences

logger = logging.getLogger(__name__)

def _fetch_instruments_by_type(instrument_type: str, asset_type_label: str) -> pl.DataFrame:
    """拉取指定类型的标的列表 (指数 / ETF)。

    维表跟随日K数据源 (生效源 → 默认源), 源不提供维表时本轮为空。

    instrument_type: 'index' / 'etf'
    asset_type_label: 写入 instruments 表的 asset_type 标记('index' / 'etf')
    """
    from app.services import instrument_sync

    provider_rows = instrument_sync.fetch_instruments_via_provider(instrument_type) or []
    rows = [
        {"symbol": str(r.get("symbol")), "name": r.get("name") or str(r.get("symbol"))}
        for r in provider_rows
        if r.get("symbol")
    ]

    if not rows:
        return pl.DataFrame()

    return (
        pl.DataFrame(rows)
        .with_columns([
            pl.col("symbol").str.split(".").list.first().alias("code"),
            pl.lit(asset_type_label).alias("asset_type"),
        ])
        .unique(subset=["symbol"], keep="last")
        .sort("symbol")
    )


def sync_index_instruments(
    repo: KlineRepository,
    pull_index: bool = True,
    pull_etf: bool = True,
) -> int:
    """同步指数 / ETF 标的维表,返回标的总数。

    新版物理分开保存: 指数写 instruments_index, ETF 写 instruments_etf。
    读取层仍兼容旧版 instruments_index 中 asset_type='etf' 的历史数据。
    """
    index_parts: list[pl.DataFrame] = []
    etf_parts: list[pl.DataFrame] = []

    # 按开关分别拉 index / etf
    if pull_index:
        index_df = _fetch_instruments_by_type("index", "index")
        if not index_df.is_empty():
            index_parts.append(index_df)
    if pull_etf:
        etf_df = _fetch_instruments_by_type("etf", "etf")
        if not etf_df.is_empty():
            etf_parts.append(etf_df)

    total = 0
    if index_parts:
        index_inst = pl.concat(index_parts, how="diagonal_relaxed").unique(subset=["symbol"], keep="last").sort("symbol")
        if not index_inst.is_empty():
            repo.save_index_instruments(index_inst)
            total += index_inst.height
    if etf_parts:
        etf_inst = pl.concat(etf_parts, how="diagonal_relaxed").unique(subset=["symbol"], keep="last").sort("symbol")
        if not etf_inst.is_empty():
            repo.save_etf_instruments(etf_inst)
            total += etf_inst.height

    if total == 0:
        logger.warning("指数/ETF 标的列表为空(pull_index=%s, pull_etf=%s)", pull_index, pull_etf)
        return 0
    repo.refresh_index_views()
    logger.info("指数/ETF 标的同步完成: %d 只", total)
    return total


def sync_etf_instruments(repo: KlineRepository) -> int:
    """单独同步 ETF 标的维表(返回 ETF 数量)。"""
    etf_df = _fetch_instruments_by_type("etf", "etf")
    if etf_df.is_empty():
        return 0
    repo.save_etf_instruments(etf_df)
    repo.refresh_index_views()
    return etf_df.height


def _split_by_year(days: list[str]) -> list[list[str]]:
    """把 ISO 日期串按自然年切段 (保持原顺序)。

    整文件落盘的批次粒度: 一年一帧既让 `persist_frame` 的历史重算只做 5 次,
    又不让 5 年全市场的数据常驻内存。
    """
    out: list[list[str]] = []
    cur: list[str] = []
    year: str | None = None
    for d in days:
        if year is not None and d[:4] != year:
            out.append(cur)
            cur = []
        year = d[:4]
        cur.append(d)
    if cur:
        out.append(cur)
    return out


def _iter_custom_daily_frames(provider, symbols, asset_type, start_time, end_time, on_chunk_done):
    """自定义源日K帧迭代器: iter_daily 流式优先, 仅实现 get_daily 的源包装为单帧。

    asset_type 按内部契约传 "index"/"etf"; 只服务股票的源 (amber
    对 asset_type≠stock 一律空手而归) 由此自然表达「不支持」, 由调用方回退。"""
    yield from kline_sync.iter_custom_daily_frames(
        provider, symbols, asset_type=asset_type, start_time=start_time,
        end_time=end_time, on_chunk_done=on_chunk_done,
    )


def _daily_chain() -> list[tuple[str, object]]:
    """日K取数链: 生效日K源 → 默认日K源 (内置 center)。

    只服务股票的源 (如仅股票日K的自定义源) 对 index/etf 一律空手而归, 由链上
    下一跳接管 —— 插件契约本就如此。
    """
    from app.data_providers import custom as custom_sources
    from app.data_providers.capabilities import default_provider_for

    chain: list[tuple[str, object]] = []
    for name in (preferences.get_daily_data_provider(), default_provider_for("daily")):
        if not name or any(n == name for n, _ in chain):
            continue
        if custom_sources.provider_has_dataset(name, "daily"):
            chain.append((name, custom_sources.get_provider(name)))
    return chain


def _prefer_bulk_files(
    repo: KlineRepository,
    chain: list[tuple[str, object]],
    symbols: list[str],
    asset_type: str,
    start_time: datetime,
    end_time: datetime,
) -> bool:
    """整分区文件路径是否适用 (覆盖率够 + 中心在链上)。

    不再要求窗口 ≥ N 天: 增量同样受益。增量窗口通常只有 1 天, 而整文件是
    **一天一个分区文件**(全市场一块, 本地按标的过滤), 流式却要按标的多次往返、
    且每帧落盘都要重算 - 实测 ETF/指数增量比整文件慢一个量级。
    """
    from app.data_providers.capabilities import default_provider_for

    return (
        any(n == default_provider_for("daily") for n, _ in chain)
        and kline_sync._symbol_coverage(repo, symbols, asset_type)
        >= kline_sync._BULK_FILES_MIN_COVERAGE
    )


def bulk_files_preferred(
    repo: KlineRepository,
    symbols: list[str],
    asset_type: str,
    start_time: datetime,
    end_time: datetime,
) -> bool:
    """整分区路径是否适用 —— 供调用方决定要不要按标的分批。

    整分区按天下载的是**全市场**一块, 本地才按 symbol 过滤: 按标的分批等于把
    同一批分区下载/落盘 N 次 (实测全市场 ETF 回补 2400 个分区 ≈ 3.5 分钟, 分
    10 批就是 35 分钟)。调用方据此一次跑完, 而不是分批重复拉。
    """
    try:
        return _prefer_bulk_files(
            repo, _daily_chain(), symbols, asset_type, start_time, end_time
        )
    except Exception as e:  # noqa: BLE001 - 判不了就按老路走(分批), 不阻断同步
        logger.warning("整分区路径判定失败, 按分批同步: %s", e)
        return False


# 中心盘后管道 15:35 启动 (data_center/ingest/ingest/schedule.py), 客户端默认
# 也是 15:35 —— 同一刻开跑, 客户端读中心索引时当天的 ETF/指数日K分区还没
# 写出来, 于是只拉到昨天, 当天分区永久缺失 (次日完整性自检才补)。
# 收盘后同步窗口含今天、而中心索引可用却还没有今天分区时, 等中心写出再拉。
_CENTER_DAILY_PUBLISH_TIME = (15, 35)
_CENTER_WAIT_MAX_S = 20 * 60
_CENTER_WAIT_POLL_S = 20.0


def _wait_center_daily_ready(center, asset_type: str, target) -> None:
    """中心尚未发布 target 分区时等待盘后管道写出 (有上限)。

    只在「确实是管线竞态」时等:
      - target 是北京今天 (等历史日期没意义);
      - 已过中心盘后管道启动时刻 15:35 (之前今天本来就还没产出);
      - 今天是交易日 (is_trading_day() 非 False);
      - 中心索引可用且不含 target (None = 旧版中心/不可达, 不依赖它)。
    """
    import time as _time

    from app.market_time import cn_now, cn_today
    from app.plugins.center.provider import _canonical_dataset
    from app.services import trading_day

    now = cn_now()
    if target != cn_today() or (now.hour, now.minute) < _CENTER_DAILY_PUBLISH_TIME:
        return
    try:
        if trading_day.is_trading_day() is False:
            return
    except Exception as e:  # noqa: BLE001 — 判不了交易日就按未知继续
        logger.debug("等待中心前判断交易日失败: %s", e)
    fn = getattr(center, "available_dates", None)
    if not callable(fn):
        return
    dataset = _canonical_dataset("daily", asset_type)
    key = target.isoformat()
    deadline = _time.monotonic() + _CENTER_WAIT_MAX_S
    logged = False
    while True:
        dates = fn(dataset, timeout=3.0)
        if dates is None or key in dates:
            return
        if _time.monotonic() >= deadline:
            logger.warning(
                "%s 日K: 等待中心 %s 分区 %s 超时, 按现有数据同步",
                asset_type, dataset, key,
            )
            return
        if not logged:
            logger.info(
                "%s 日K: 中心 %s 尚无 %s 分区, 等盘后管道写出 (最长 %d 分钟)…",
                asset_type, dataset, key, _CENTER_WAIT_MAX_S // 60,
            )
            logged = True
        _time.sleep(_CENTER_WAIT_POLL_S)


def _sync_custom_daily(
    repo: KlineRepository,
    symbols: list[str],
    *,
    asset_type: str,
    asset_label: str,
    start_time: datetime,
    end_time: datetime,
    on_chunk_done: Callable[[int, int], None] | None,
    persist_frame: Callable[[pl.DataFrame], int],
) -> int:
    """指数/ETF 日K同步: 生效日K源优先, 源不服务该资产类型时回退默认源。

    取数链 = [生效日K源, 默认日K源 (内置 center)]。只服务股票的源 (如仅股票日K的自定义源)
    对 index/etf 一律空手而归, 由链上下一跳接管 —— 插件契约本就如此。

    返回 -1 表示「本轮没拿到任何数据」, 调用方按空结果处理。
    persist_frame 接收一帧原始日K并完成 append_*_daily + enriched 落盘,
    返回行数 —— 指数/ETF 各自复用同一套落盘逻辑, 不另起一套。
    """
    from app.data_providers import custom as custom_sources
    from app.data_providers.capabilities import default_provider_for

    chain = _daily_chain()
    if not chain:
        return -1

    # ETF/指数日K整文件路径: 与个股一致, 长窗口 + 高覆盖率时拉整分区 parquet
    # (经 center.iter_daily_files → _fetch_partition, 自动优先同网段对等节点),
    # 本地过滤后逐帧 persist。拿不到数据则无声回落下面的流式循环。
    center_name = default_provider_for("daily")
    has_center = any(n == center_name for n, _ in chain)
    if has_center:
        _wait_center_daily_ready(
            custom_sources.get_provider(center_name), asset_type, end_time.date(),
        )
    prefer_bulk = _prefer_bulk_files(
        repo, chain, symbols, asset_type, start_time, end_time
    )

    def _try_bulk() -> int:
        """整文件拉一次，返回落盘行数；失败/无数据返回 0（不抛）。

        bulk_days 用 start_time..end_time 的整个窗口。
        """
        center = custom_sources.get_provider(center_name)
        bulk_days: list[str] = []
        _cur, _last = start_time.date(), end_time.date()
        while _cur <= _last:
            if _cur.weekday() < 5:  # 周末中心无分区, 少发 2/7 的 404
                bulk_days.append(_cur.isoformat())
            _cur += timedelta(days=1)
        if not bulk_days:
            return 0
        try:
            # 按**年**分批: 每年攒一帧落盘一次, 而不是整窗口攒一帧。
            #
            # 两个相反的成本在拉扯:
            #   - persist_frame 不是「写这一天的行」: 它要把本帧 symbol 的完整
            #     本地历史读出来重算前复权 + 指标 (新除权事件会改写全部历史价)。
            #     按天落盘 = 每天重算一遍全历史。实测 ETF 一年全市场: 整帧
            #     一次 11s, 拆 32 帧 111s, 拆 365 帧 351s。
            #   - 但 5 年全市场攒一帧是数 GB 常驻内存, 违反「大历史不得在内存里
            #     累积」; 落盘时再 concat 一份, 峰值翻倍。
            # 按年切: 重算次数从 1200 降到 5, 单帧内存回到 1 年的量级。
            bulk_total = 0
            total_days = len(bulk_days)
            done_days = 0
            for chunk in _split_by_year(bulk_days):
                year_days = len(chunk)

                def _day_done(cur: int, _tot: int, _base: int = done_days) -> None:
                    # 进度按天单调前进 (跨年累加): 不累加的话每年从 0 重来,
                    # 进度条会来回跳, 看起来像卡住。
                    if on_chunk_done is not None:
                        on_chunk_done(_base + cur, total_days)

                frames: list[pl.DataFrame] = []
                for item in kline_sync.iter_partition_frames(
                    [datetime.fromisoformat(d) for d in chunk],
                    lambda seg: center.iter_daily_files(
                        seg, symbols, asset_type=asset_type,
                    ),
                    label=f"{asset_label}日K整文件",
                    on_day_done=_day_done,
                ):
                    raw = item[1] if isinstance(item, tuple) else item
                    if raw is None or raw.is_empty():
                        continue
                    frames.append(raw)
                if frames:
                    # diagonal_relaxed: 整文件帧的列集不固定 —— 盘中/收盘后的
                    # 当日分区多一列 quote_ts(9 列), 历史分区 8 列。严格 concat
                    # 会在跨到那一帧时抛 "width 8 vs 9", 整条整文件路径被 catch
                    # 吞掉回落到逐日 API(实测 10 年 73s→161s 且只剩 1 只票)。
                    bulk_total += persist_frame(pl.concat(frames, how="diagonal_relaxed"))
                del frames
                gc.collect()
                done_days += year_days
            return bulk_total
        except Exception as e:  # noqa: BLE001 - 整文件失败一律回落流式, 不改正确性
            logger.warning("%s 日K整文件失败, 回落流式同步: %s", asset_label, e)
            return 0

    if prefer_bulk:
        bulk_total = _try_bulk()
        if bulk_total > 0:
            repo.refresh_index_views()
            logger.info("%s daily synced (bulk): +%d rows", asset_label, bulk_total)
            return bulk_total
        logger.warning("%s 日K整文件无数据, 回落流式同步", asset_label)

    for provider_name, provider in chain:
        total_rows = 0
        for raw in _iter_custom_daily_frames(
            provider, symbols, asset_type, start_time, end_time, on_chunk_done,
        ):
            if raw is None or raw.is_empty():
                continue
            total_rows += persist_frame(raw)
            logger.info("%s daily synced (%s): +%d rows", asset_label, provider_name, raw.height)
            del raw
            gc.collect()
        if total_rows > 0:
            repo.refresh_index_views()
            return total_rows
        logger.warning(
            "源 %s 未返回%s日K数据 (源仅服务股票时属预期), 回退下一源",
            provider_name, asset_label,
        )
    # 流式全空 ≠ 没有数据: 中心 /v1/daily 的快照可能还没吸收当天分区 (它按
    # 5 分钟节流重建, 而整文件通道直接读盘、当天就能拿到)。短窗口增量 (历史
    # 已满足时只有 1 天) 本来够不到上面的 bulk 闸, 这里补一次同样窗口的整文件
    # — 否则指数每天只剩实时行情那 9 只, 而 /v1/daily 返回空不报错。
    if not prefer_bulk and has_center:
        rescue = _try_bulk()
        if rescue > 0:
            repo.refresh_index_views()
            logger.info(
                "%s daily synced (bulk 兜底, 流式返回空): +%d rows", asset_label, rescue,
            )
            return rescue
    return -1


def sync_and_persist_index_daily(
    repo: KlineRepository,
    capset: CapabilitySet,
    count: int | None = None,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    symbols_override: list[str] | None = None,
    on_chunk_done: Callable[[int, int], None] | None = None,
) -> int:
    """同步指数/ETF 日K到独立 parquet,并计算 enriched。

    symbols_override 非空时,只拉这些代码(跳过 instruments 表),用于自定义范围。
    否则取 index_instruments 表全量(指数+ETF 合并存储)。
    on_chunk_done(current, total) 每个批次完成后回调。
    """
    if symbols_override:
        symbols = sorted(set(s for s in symbols_override if s))
        if not symbols:
            return 0
    else:
        instruments = repo.get_index_instruments()
        if instruments.is_empty():
            sync_index_instruments(repo, pull_index=True, pull_etf=False)
            instruments = repo.get_index_instruments()
        if not instruments.is_empty() and "asset_type" in instruments.columns:
            instruments = instruments.filter(pl.col("asset_type") != "etf")
        if instruments.is_empty() or "symbol" not in instruments.columns:
            return 0
        symbols = sorted(set(instruments["symbol"].to_list()))

    end_time = end_date or datetime.now()
    start_time = start_date or (end_time - timedelta(days=365))

    def _persist_index_frame(raw: pl.DataFrame) -> int:
        repo.append_index_daily(raw)
        enriched = compute_enriched(raw, factors=None, instruments=None)
        repo.append_index_enriched(enriched)
        del enriched
        return raw.height

    # 指数/ETF 日K走独立路由 (生效源 → 默认源); 个股的 sync_daily_batch 固定
    # asset_type=stock, 不能复用。
    rows = _sync_custom_daily(
        repo, symbols,
        asset_type="index", asset_label="指数",
        start_time=start_time, end_time=end_time,
        on_chunk_done=on_chunk_done,
        persist_frame=_persist_index_frame,
    )
    if rows < 0:
        kline_sync._log_cap_unavailable("daily", "指数/ETF 日K同步")
        return 0
    return rows


def _factor_marker_path(data_dir) -> Path:
    return Path(data_dir) / "adj_factor_etf" / "applied.json"


def _load_applied_markers(data_dir) -> dict[str, str]:
    """每个标的「已应用到的除权事件日」。没有记录 = 从没按新事件重算过。"""
    try:
        raw = json.loads(_factor_marker_path(data_dir).read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_applied_markers(data_dir, markers: dict[str, str]) -> None:
    path = _factor_marker_path(data_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(markers, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    except OSError as e:  # 写不进去只是每次多算一遍, 不影响正确性
        logger.debug("写 ETF 除权应用标记失败 (ignored): %s", e)


def _factor_latest_events(factors: pl.DataFrame) -> dict[str, str]:
    """每个标的最近的除权事件日 (iso)。判不出来返回空 = 调用方按全量算。"""
    if factors.is_empty() or "symbol" not in factors.columns or "trade_date" not in factors.columns:
        return {}
    try:
        rows = (
            factors.select(
                pl.col("symbol").cast(pl.Utf8).alias("symbol"),
                pl.col("trade_date").cast(pl.Utf8).str.slice(0, 10).alias("d"),
            )
            .group_by("symbol")
            .agg(pl.col("d").max())
        )
        return {str(sym): str(d) for sym, d in rows.iter_rows() if d}
    except Exception as e:  # noqa: BLE001 — 判不出来就退回旧行为 (全部重算)
        logger.warning("ETF 除权事件日期解析失败, 回退全量重算: %s", e)
        return {}


def _factor_affected_symbols(data_dir, factors: pl.DataFrame, symbols: list[str]) -> set[str]:
    """哪些标的的前复权历史这次需要重算。

    判据 = 「该标的有比上次应用过的更新的除权事件」。以前每帧都回读全部历史
    重算 (1000 只 ~6s), 增量一天也照付; 现在只有真出了新事件的标的才回读。
    首次运行 (没有标记) 视为全部待重算 —— 顺便修复历史遗留的未复权分区。
    """
    if factors.is_empty():
        # 没有因子文件 = 没有前复权可套, compute_enriched 只会原样算 raw。
        # 这时把全历史读回来重算等于纯浪费 (实测 1882 只 ETF 约 3.5 分钟)。
        return set()
    latest = _factor_latest_events(factors)
    if not latest:
        return set(symbols)
    markers = _load_applied_markers(data_dir)
    return {sym for sym in symbols if latest.get(sym, "") > markers.get(sym, "")}


def _record_applied_markers(data_dir, factors: pl.DataFrame, symbols: list[str]) -> None:
    latest = _factor_latest_events(factors)
    if not latest:
        return
    markers = _load_applied_markers(data_dir)
    for sym in symbols:
        if latest.get(sym):
            markers[sym] = latest[sym]
    _save_applied_markers(data_dir, markers)


def _load_etf_factors(repo: KlineRepository) -> pl.DataFrame:
    factor_path = repo.store.data_dir / "adj_factor_etf" / "all.parquet"
    if not factor_path.exists():
        return pl.DataFrame()
    try:
        return pl.read_parquet(factor_path)
    except Exception as e:  # noqa: BLE001
        logger.warning("ETF 复权因子读取失败: %s", e)
        return pl.DataFrame()


def etf_adj_factor_window_start(adj_path, history_start: datetime) -> datetime:
    """ETF 除权拉取窗口起点。

    本地还没有因子文件时与日K历史对齐 (调用方传入日K窗口起点, 现在是最少 5 年),
    不要只拉最近 30 天: 拆分落在窗口外则窗口外的日K都不复权。已有文件则从最新
    事件日续拉。
    """
    if not adj_path.exists():
        return history_start
    try:
        max_date = pl.scan_parquet(adj_path).select(pl.col("trade_date").max()).collect().item()
    except Exception as e:
        logger.warning("读取 ETF 除权因子最新日期失败, 回退日K历史起点: %s", e)
        return history_start
    if max_date is None:
        return history_start
    if isinstance(max_date, str):
        stored = datetime.combine(datetime.fromisoformat(max_date).date(), datetime.min.time())
    elif isinstance(max_date, datetime):
        stored = datetime.combine(max_date.date(), datetime.min.time())
    else:
        stored = datetime.combine(max_date, datetime.min.time())
    return stored


def _load_local_etf_daily(repo: KlineRepository, symbols: list[str]) -> pl.DataFrame:
    """读本批 symbol 的完整本地 ETF 日K, 供前复权改写历史价。"""
    daily_dir = repo.store.data_dir / "kline_etf_daily"
    if not daily_dir.exists() or not any(daily_dir.glob("date=*")):
        return pl.DataFrame()
    from app.parquet import dataset_glob, scan_daily_parquet
    try:
        return (
            scan_daily_parquet(dataset_glob(daily_dir))
            .filter(pl.col("symbol").is_in(symbols))
            .collect()
        )
    except Exception as e:
        logger.warning("读取本地 ETF 日K失败: %s", e)
        return pl.DataFrame()


def sync_etf_adj_factor(
    symbols: list[str],
    repo: KlineRepository,
    capset: CapabilitySet,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    on_chunk_done=None,
) -> tuple[int, list[str]]:
    """同步 ETF 复权因子；失败由调用方降级为 warning。"""
    return kline_sync.sync_adj_factor(
        symbols,
        repo,
        capset,
        start_time=start_time,
        end_time=end_time,
        on_chunk_done=on_chunk_done,
        asset_type="etf",
    )


def sync_and_persist_etf_daily(
    repo: KlineRepository,
    capset: CapabilitySet,
    count: int | None = None,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    symbols_override: list[str] | None = None,
    on_chunk_done: Callable[[int, int], None] | None = None,
) -> int:
    """同步 ETF 日K到独立 kline_etf_* parquet,并计算 ETF enriched。
    on_chunk_done(current, total) 每个批次完成后回调。
    """
    if symbols_override:
        symbols = sorted(set(s for s in symbols_override if s))
    else:
        instruments = repo.get_etf_instruments()
        if instruments.is_empty():
            sync_etf_instruments(repo)
            instruments = repo.get_etf_instruments()
        if instruments.is_empty() or "symbol" not in instruments.columns:
            return 0
        symbols = sorted(set(instruments["symbol"].to_list()))
    if not symbols:
        return 0

    end_time = end_date or datetime.now()
    start_time = start_date or (end_time - timedelta(days=365))

    factors = _load_etf_factors(repo)
    # 只有拉取窗口内出现新除权事件的标的, 其历史价才会被前复权重写 —— 其余标的
    # 只需算本次新拉到的那几天。以前每帧都把标的的完整本地历史读回来重算
    # (实测 1000 只 ETF ~1.5s 读 + 4.9s 指标), 增量 1 天也要付这份钱。
    affected = _factor_affected_symbols(repo.store.data_dir, factors, symbols)
    recomputed: set[str] = set()

    def _persist_etf_frame(raw: pl.DataFrame) -> int:
        frame_symbols = raw["symbol"].unique().to_list()
        repo.append_etf_daily(raw)
        batch_factors = (
            factors.filter(pl.col("symbol").is_in(frame_symbols))
            if not factors.is_empty() else factors
        )
        # 前复权 ratio = cum/total, 新除权事件会改写全部历史价。只用本次拉取
        # 窗口算 enriched 时, 拆分日前的分区停在未复权价, 日K 留下跳空。
        need = [sym for sym in frame_symbols if sym in affected]
        local = _load_local_etf_daily(repo, need) if need else pl.DataFrame()
        recomputed.update(need)
        hist = local if not local.is_empty() else raw
        # ETF 使用复权和通用技术指标; 不传 instruments, 避免套用 A股涨跌停/连板逻辑。
        enriched = compute_enriched(hist, factors=batch_factors, instruments=None)
        repo.append_etf_enriched(enriched)
        del enriched, local, hist
        return raw.height

    # ETF 日K走独立路由, 语义与上方指数分支一致
    rows = _sync_custom_daily(
        repo, symbols,
        asset_type="etf", asset_label="ETF",
        start_time=start_time, end_time=end_time,
        on_chunk_done=on_chunk_done,
        persist_frame=_persist_etf_frame,
    )
    if recomputed:
        _record_applied_markers(repo.store.data_dir, factors, sorted(recomputed))
    if rows < 0:
        kline_sync._log_cap_unavailable("daily", "ETF 日K同步")
        return 0
    return rows
