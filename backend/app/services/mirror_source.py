"""中心数据层取数 — 把本机已落库的数据按 provider 契约形状导出 (只读)。

客户端 (另一台完整 H-Quant) 通过 ``app/plugins/center`` 插件消费这些行, 走它
自己的同步管道落盘 + 重算 enriched。传输层只负责「喂数据」, 不做单位换算、
不做指标计算 —— 单一 enriched 口径仍由客户端 indicators/pipeline 掌握。

两处刻意的不对称, 都是为了客户端不双重复权:
  - daily 返回``kline_daily`` 原始价: 客户端用本地 adj_factor 重算前复权。
  - minute 返回经 repo 读出后的前复权序列: 客户端分钟读取默认无 .raw_basis
    标记 (= 前复权口径), 且客户端不会重算分钟复权。
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime
from typing import Any

import polars as pl

from app.polars_guard import guarded_collect

logger = logging.getLogger(__name__)

# realtime / depth5 由本模块直接向中心的上游源要一次快照。
# 客户端可能多个、轮询间隔数秒; 不缓存会把中心的上游打爆。
_LIVE_TTL_S = 3.0
_live_lock = threading.Lock()
# key -> (写入时刻, 值)
_live_cache: dict[str, tuple[float, Any]] = {}
# key -> 正在回源的线程/标记。上游全市场快照实测要 55~60 秒, TTL 只有 3 秒:
# 没有这个标记时每个请求都会起一次回源, 十几秒内就能把上游连接堆住
# (当前生效源是 easytdx, 走 easy_tdx 的 MAC 通道)。
_live_inflight: set[str] = set()

def _cached_live(key: str, produce):
    """有缓存就立即返回(即便过期), 过期只触发后台刷新。

    以前是「过期就同步回源」: 上游要 55s, 于是 /api/internal/quote-raw 每次
    都卡满一分钟, Go 侧 10s 超时直接 503 —— 实时通道等于没有。
    """
    now = time.monotonic()
    with _live_lock:
        hit = _live_cache.get(key)
        stale = hit is None or now - hit[0] >= _LIVE_TTL_S
        if hit is not None and stale and key not in _live_inflight:
            _live_inflight.add(key)
            threading.Thread(
                target=_refresh_live, args=(key, produce), daemon=True,
                name=f"mirror-live-{key[:16]}",
            ).start()
        if hit is not None:
            return hit[1]
    # 冷启动: 没有旧数据可用, 只能同步等一次
    return _refresh_live(key, produce)

def _refresh_live(key: str, produce):
    try:
        value = produce()
    except Exception:  # 后台线程不能把异常抛给无人接的地方
        logger.exception("mirror live 刷新失败: %s", key)
        return None
    finally:
        with _live_lock:
            _live_inflight.discard(key)
    with _live_lock:
        _live_cache[key] = (time.monotonic(), value)
    return value

def _resolve(dataset: str):
    """按能力路由取当前生效源 (与主程序取数同一套 resolver)。"""
    from app.data_providers import custom as custom_sources
    from app.services import preferences

    chosen = {
        "realtime": preferences.get_realtime_data_provider,
        "depth5": preferences.get_depth5_data_provider,
    }[dataset]()
    return custom_sources.resolve_provider(chosen, dataset)

def read_daily(repo, symbols: list[str] | None, start: date | None, end: date | None) -> list[dict]:
    """原始日K (未复权)。列与 provider 契约一致: OHLC / 量(手) / 额(元)。"""
    from app.data_providers.normalizer import DAILY_COLS
    from app.parquet import dataset_glob, scan_daily_parquet

    lf = scan_daily_parquet(dataset_glob(repo.store.data_dir / "kline_daily"))
    if symbols:
        lf = lf.filter(pl.col("symbol").is_in(symbols))
    if start is not None:
        lf = lf.filter(pl.col("date") >= start)
    if end is not None:
        lf = lf.filter(pl.col("date") <= end)
    cols = [c for c in DAILY_COLS if c in lf.collect_schema().names()]
    df = guarded_collect(lf.select(cols).sort(["symbol", "date"]))
    return df.to_dicts() if not df.is_empty() else []

def read_adj_factors(repo, symbols: list[str] | None, start: date | None, end: date | None) -> list[dict]:
    """单事件除权因子 (非累积)。累积链由客户端 pipeline 自行构建。"""
    from app.data_providers.normalizer import ADJ_FACTOR_COLS
    from app.parquet import dataset_glob, scan_parquet_compat

    lf = scan_parquet_compat(dataset_glob(repo.store.data_dir / "adj_factor"))
    if symbols:
        lf = lf.filter(pl.col("symbol").is_in(symbols))
    if start is not None:
        lf = lf.filter(pl.col("trade_date") >= start)
    if end is not None:
        lf = lf.filter(pl.col("trade_date") <= end)
    cols = [c for c in ADJ_FACTOR_COLS if c in lf.collect_schema().names()]
    df = guarded_collect(lf.select(cols).sort(["symbol", "trade_date"]))
    return df.to_dicts() if not df.is_empty() else []

def read_minute(
    repo, symbols: list[str], start: datetime, end: datetime, asset_type: str = "stock",
) -> list[dict]:
    """分钟K (前复权口径, 见模块 docstring)。datetime 为北京墙钟 naive。"""
    df = repo.get_minute_range(symbols, start.date(), end.date(), asset_type=asset_type)
    if df.is_empty():
        return []
    # repo 返回的是整日窗口, 按调用方给的起止再裁一次 (与 provider 契约同语义)
    df = df.filter(
        (pl.col("datetime") >= start) & (pl.col("datetime") <= end)
    )
    return df.to_dicts() if not df.is_empty() else []

def read_realtime() -> list[dict]:
    """全市场实时快照 (provider 契约: change_pct/turnover_rate 为小数制)。"""
    def produce():
        provider, name = _resolve("realtime")
        if provider is None:
            logger.warning("mirror realtime: 无可用实时源 (配置源 %s)", name)
            return []
        try:
            return provider.get_realtime() or []
        except Exception as e:  # noqa: BLE001 — 单轮失败让客户端用上一轮缓存
            logger.warning("mirror realtime 拉取失败: %s", e)
            return []
    return _cached_live("realtime", produce)

def read_index_realtime(symbols: list[str]) -> list[dict]:
    """指数实时快照 —— 多数源把指数放在独立端点 (get_realtime_indices)。

    全市场快照 (read_realtime) 不含指数: A 股分类列表里根本没有指数代码。中心
    缺这一条, 客户端 quote_service 的指数缓存就永远为空, /api/intraday/indices
    退化成读上一交易日收盘, 盘中侧栏指数不动, 且 kline_index_enriched 不更新
    → 指数监控规则与偏离值列失效。

    按请求代码集做 key 缓存 (指数是定集小请求, 与全市场快照分开缓存)。
    """
    wanted = [s for s in symbols if s]
    if not wanted:
        return []

    def produce():
        provider, name = _resolve("realtime")
        if provider is None:
            logger.warning("mirror index_realtime: 无可用实时源 (配置源 %s)", name)
            return []
        fetch = getattr(provider, "get_realtime_indices", None)
        if not callable(fetch):
            logger.warning("mirror index_realtime: 源 %s 未实现 get_realtime_indices", name)
            return []
        try:
            return fetch(wanted) or []
        except Exception as e:  # noqa: BLE001 — 单轮失败保留上一轮快照
            logger.warning("mirror index_realtime 拉取失败: %s", e)
            return []

    return _cached_live("index_realtime:" + ",".join(sorted(set(wanted))), produce)

def read_depth5(symbols: list[str]) -> dict[str, dict]:
    """五档盘口 (逐批注入代码参数, 契约同 provider.get_depth_batch)。

    五档是分批小请求(百毫秒级), 按 symbols 做 key 的短 TTL 缓存即可, 不走
    后台刷新 —— 客户端每轮问的标的集合本来就不同, 按 key 缓存命中率更高。
    """
    if not symbols:
        return {}
    key = "depth5:" + ",".join(sorted(symbols))
    now = time.monotonic()
    with _live_lock:
        hit = _live_cache.get(key)
        if hit is not None and now - hit[0] < _LIVE_TTL_S:
            return hit[1]

    provider, name = _resolve("depth5")
    if provider is None:
        logger.warning("mirror depth5: 无可用五档源 (配置源 %s)", name)
        return {}
    fetch = getattr(provider, "get_depth_batch", None)
    if not callable(fetch):
        logger.warning("mirror depth5: 源 %s 未实现 get_depth_batch", name)
        return {}
    try:
        value = fetch(symbols) or {}
    except Exception as e:  # noqa: BLE001
        logger.warning("mirror depth5 拉取失败: %s", e)
        return {}
    with _live_lock:
        _live_cache[key] = (time.monotonic(), value)
    return value

def read_financial(repo, table: str, symbols: list[str] | None) -> list[dict]:
    """财务表 (metrics/income/balance_sheet/cash_flow/shares), 按报告期累积。"""
    from app.services.financial_sync import FINANCIAL_TABLES, get_financial_df

    if table not in FINANCIAL_TABLES:
        raise ValueError(f"未知财务表: {table}")
    df = get_financial_df(repo.store.data_dir, table)
    if df.is_empty():
        return []
    if symbols:
        df = df.filter(pl.col("symbol").is_in(symbols))
    return df.to_dicts()

def read_instruments(repo, asset_type: str = "stock") -> list[dict]:
    """标的维表。ext 嵌套形状与 provider.get_instruments 契约一致。"""
    df = repo.get_instruments_asset(asset_type)
    if df.is_empty():
        return []
    rows = df.to_dicts()
    out = []
    for row in rows:
        out.append({
            "symbol": row.get("symbol"),
            "name": row.get("name"),
            "code": row.get("code"),
            "exchange": row.get("exchange"),
            "region": row.get("region"),
            "type": row.get("type"),
            "ext": {
                "listing_date": _text(row.get("listing_date")),
                "total_shares": row.get("total_shares"),
                "float_shares": row.get("float_shares"),
                "tick_size": row.get("tick_size"),
                "limit_up": row.get("limit_up"),
                "limit_down": row.get("limit_down"),
            },
        })
    return out

def _text(value):
    """日期类字段统一成字符串 (JSON 之外的消费方按字符串解析)。"""
    return value.isoformat() if hasattr(value, "isoformat") else value
