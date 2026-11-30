"""ElTdx(eltdx)内置数据源 provider —— 彻底替代 easytdx。

方法签名与 easytdx 逐一对齐 (service 分流点按这套签名调用), 所以替换时各
service 零改动。实现数据集: daily / adj_factor / realtime / minute / depth5 /
full_minute。financial 暂不声明 (见下)。

★ 相对 easytdx 的能力差 (eltdx 更全), 第一阶段先只做「对齐」:
  - 五档盘口: eltdx 原生给全 5 档, 不再只有买一/卖一 (depth_service 只取 [0],
    数组变长是纯增强, 不破坏消费端)。
  - 分钟深度: 1m K 线实测可回溯 97 个交易日 (easytdx 只有约 20 天)。
  - instruments: ext 里多出 ST / 停牌标记。
  - financial: eltdx 有 finance_batch, 但它是**单期快照**, 无 period_end /
    announce_date 历史序列, 塞进 financial_sync 的五表会造出无报告期的假行,
    等于未来函数。故第一阶段**不声明** financial (回退默认源 fuyao), 待单独
    设计带报告期的财务快照表后再接。

单位与口径 (★ 与 easytdx 不同, 不可照抄):
  - 日K/分钟K volume_lots 已是**手**, 不再 ÷100; amount 元直通。
  - 时间戳带 +08:00 时区 → 剥成 naive 北京墙钟落盘。
  - 取数固定 adjust=None 锁定原始价; 前复权由 indicators.pipeline 用本地因子链。
  - 除权事件 c1/c2/c3/c4 是**每 10 股**口径 → ÷10 成每股 (配股价除外)。
  - ex_factor 为单事件比值(非累积), 公式与自检走共享模块 ex_factor.py。
"""

from __future__ import annotations

import importlib.util
import logging
import math
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import ClassVar

import polars as pl

from app.data_providers.ex_factor import factor_rows
from app.market_time import cn_now, cn_today
from app.plugins.eltdx.client import ElTdxClient, ElTdxError, from_eltdx, to_eltdx

logger = logging.getLogger(__name__)

_DATASETS = ("daily", "adj_factor", "realtime", "minute", "depth5", "full_minute")

_ADJ_BACKDAYS = 30  # 推导因子时向前找「除权日前收盘」的回看天数(容忍长期停牌)
_ADJ_FUTURE_DAYS = 15  # 未来已公告事件窗口(无前收盘自然跳过)
_DAILY_MAX_COUNT = 6000  # ≈24 年; 服务端深度不足时在空页自动终止
_MINUTE_BARS_PER_DAY = 240
_MINUTE_HISTORY_DAYS = 90  # 实测 1m 可回溯 97 个交易日, 向下留余量
_DAILY_FRAME_SYMBOLS = 500  # 每帧聚合的标的数 → 落盘小文件数 = 帧数 × 天数
_DEPTH_BATCH = 100  # eltdx get_depth 单请求上限 100 只

# eltdx 的池化 client 线程安全, 并发靠内部连接池; 这里只控调用侧线程数,
# 避免一次把 5600 只全压进队列(实测 12 路已能跑满上游带宽)。
_SYNC_WORKERS = 12

_DAILY_SCHEMA = {
    "symbol": pl.String, "date": pl.Date,
    "open": pl.Float64, "high": pl.Float64, "low": pl.Float64, "close": pl.Float64,
    "volume": pl.Int64, "amount": pl.Float64,
}
_ADJ_SCHEMA = {
    "symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64,
    "dividend": pl.Float64, "bonus": pl.Float64, "allot": pl.Float64,
    "allot_price": pl.Float64, "prev_close": pl.Float64,
}
_MINUTE_SCHEMA = {
    "symbol": pl.String, "datetime": pl.Datetime("us"),
    "open": pl.Float64, "high": pl.Float64, "low": pl.Float64, "close": pl.Float64,
    "volume": pl.Float64, "amount": pl.Float64,
}


def _module_available() -> bool:
    try:
        return importlib.util.find_spec("eltdx") is not None
    except Exception:  # noqa: BLE001 — find_spec 对损坏安装也会抛
        return False


def availability() -> tuple[bool, str]:
    """loader 启动自检: 只查模块是否装好, 不做网络探测(冷启动不该等 TCP 超时)。"""
    if not _module_available():
        return False, "运行库未安装, 点「安装依赖」自动补齐"
    return True, "ok"


@dataclass
class _ElTdxConfig:
    """轻量 config shim, 让 custom loader 的 provider_has_dataset 能识别本 provider。"""

    name: str = "eltdx"
    display_name: str = "内部数据源"
    datasets: dict = field(default_factory=lambda: dict.fromkeys(_DATASETS))
    path: None = None
    builtin: bool = True


def _to_float(value) -> float | None:
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(out) else out


def _to_int_lots(lots) -> int | None:
    """手 → 整数手(向下取整)。eltdx 的 volume_lots 已是手, 不再 ÷100。"""
    v = _to_float(lots)
    return math.floor(v) if v is not None else None


def _naive_beijing(value) -> datetime | None:
    """eltdx 的带时区 datetime → 北京墙钟 naive (落盘契约)。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    return None


def _bars_for_window(span_days: int) -> int:
    """窗口自然日跨度 → count 模式请求根数(交易日≈自然日×5/7, 加停牌冗余)。"""
    return max(30, min(_DAILY_MAX_COUNT, int(span_days * 5 / 7) + 20))


def _map_parallel(
    client: ElTdxClient,
    symbols: list[str],
    fn: Callable[[ElTdxClient, str], object],
) -> Iterator[tuple[str, object]]:
    """逐标的并发拉取, 结果按 symbols 原序产出。

    与 easytdx 版本的差别: 不再 fork 独立连接 —— eltdx 的 Client 自带连接池
    (server_count × connections_per_server), 多线程调用同一实例即并发, 额外
    fork 反而绕过池子重复建连。前提是 ElTdxClient 不在网络调用外持全局锁。
    """
    if not symbols:
        return
    from concurrent.futures import ThreadPoolExecutor

    workers = max(1, min(_SYNC_WORKERS, len(symbols)))
    client.prepare()
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="eltdx-sync") as ex:
        yield from zip(symbols, ex.map(lambda s: fn(client, s), symbols), strict=True)


def _minute_count_for_window(start_dt: datetime | None, end_dt: datetime) -> int:
    """分钟窗口 → count 根数。eltdx 1m 单日 240 根, 服务端上限按历史天数截断。"""
    span = (end_dt - start_dt).days if start_dt else _MINUTE_HISTORY_DAYS
    return max(
        _MINUTE_BARS_PER_DAY,
        min(_MINUTE_HISTORY_DAYS * _MINUTE_BARS_PER_DAY + 300, (int(span) + 1) * _MINUTE_BARS_PER_DAY + 300),
    )


def _minute_frame(
    symbol: str,
    bars: list,
    start_dt: datetime | None,
    end_dt: datetime | None,
) -> pl.DataFrame:
    """分钟K → 契约帧。volume 手, amount 元, datetime 剥 tz 成北京墙钟。"""
    rows = []
    for bar in bars:
        dt = _naive_beijing(bar.time)
        if dt is None or (end_dt is not None and dt > end_dt) or (start_dt is not None and dt < start_dt):
            continue
        rows.append({
            "symbol": symbol, "datetime": dt,
            "open": _to_float(bar.open), "high": _to_float(bar.high),
            "low": _to_float(bar.low), "close": _to_float(bar.close),
            "volume": _to_float(bar.volume_lots),
            "amount": _to_float(bar.amount),
        })
    return pl.DataFrame(rows, schema=_MINUTE_SCHEMA)


class ElTdxProvider:
    """eltdx 数据源。realtime = 全市场分类榜一次拉取; depth5 = 原生五档。"""

    name = "eltdx"
    builtin = True
    minute_history_days = _MINUTE_HISTORY_DAYS

    def __init__(self) -> None:
        self.config = _ElTdxConfig()
        self._client: ElTdxClient | None = None

    def close(self) -> None:  # loader.load_all 重建注册表时会对每个 provider 调 close
        if self._client is not None:
            self._client.close()
            self._client = None

    def _get_client(self) -> ElTdxClient:
        if self._client is None:
            self._client = ElTdxClient()
        return self._client

    # ---- realtime ----
    def get_realtime(self) -> list[dict]:
        """全市场实时快照(实测 5584 只 / 9.1 秒, 含北交所)。软失败返回 []。"""
        try:
            rows = self._get_client().rank_snapshot()
        except ElTdxError as e:
            logger.warning("ElTdx 全市场快照失败: %s", e)
            return []
        records = [r for r in (_map_snapshot_row(row) for row in rows) if r]
        if not records:
            logger.warning("ElTdx 实时行情本轮 0 条(原始 %d 行), 疑似协议结构变化", len(rows))
        # 全市场分类榜偶发同一标的多行。不去重会在下游按 symbol 的 join 里
        # 平方放大, 落盘分区出现重复行, 回测矩阵直接拒绝。
        if len(records) > 1:
            deduped = {r["symbol"]: r for r in records}
            if len(deduped) != len(records):
                logger.info("ElTdx 实时快照去重: %d → %d 条", len(records), len(deduped))
            records = list(deduped.values())
        return records

    def get_realtime_indices(self, symbols: list[str]) -> list[dict] | None:
        """指数实时快照。失败返回 None 保留上轮缓存, 成功但无数据返回 []。"""
        wanted = [s for s in dict.fromkeys(symbols or []) if s]
        if not wanted:
            return []
        try:
            rows = self._get_client().snapshots(wanted)
        except ElTdxError as e:
            logger.warning("ElTdx 指数行情拉取失败: %s", e)
            return None
        return [r for r in (_map_snapshot_row(row) for row in rows) if r]

    # ---- daily ----
    def get_daily(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        on_chunk_done: Callable[[int, int], None] | None = None,
    ) -> pl.DataFrame:
        chunks = [
            df
            for df in self.iter_daily(
                symbols, start_time=start_time, end_time=end_time,
                asset_type=asset_type, on_chunk_done=on_chunk_done,
            )
            if not df.is_empty()
        ]
        return pl.concat(chunks, how="diagonal_relaxed") if chunks else pl.DataFrame(schema=_DAILY_SCHEMA)

    def iter_daily(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        on_chunk_done: Callable[[int, int], None] | None = None,
        on_symbol_failed: Callable[[str, str], None] | None = None,
    ) -> Iterator[pl.DataFrame]:
        """并发拉日K → 原始价契约帧。

        聚帧: 每 _DAILY_FRAME_SYMBOLS 只聚成一帧 —— 落盘侧按 (帧 × 日期) 写
        staging 小文件, 逐只一帧会写出「标的数 × 天数」个文件(全市场一年 =
        139 万个), 聚帧后是「帧数 × 天数」。

        on_symbol_failed(symbol, reason): 单票拉取失败时触发, 上层据此把单票
        失败上浮为阶段错误, 不与「窗口内无数据」混为一谈。
        """
        if not symbols:
            if on_chunk_done:
                on_chunk_done(0, 0)
            return
        start_d = start_time.date() if start_time else None
        end_d = end_time.date() if end_time else cn_today()
        span = (end_d - start_d).days if start_d else None
        count = _bars_for_window(int(span)) if span is not None else _DAILY_MAX_COUNT

        client = self._get_client()

        def _fetch(conn: ElTdxClient, symbol: str) -> pl.DataFrame:
            try:
                bars = conn.kline(symbol, period_name="day", count=count)
            except ElTdxError as e:
                logger.warning("ElTdx 日K %s 拉取失败: %s", symbol, e)
                if on_symbol_failed:
                    on_symbol_failed(symbol, str(e))
                bars = []
            rows = self._daily_rows(symbol, bars, start_d, end_d)
            if rows and start_d is not None and rows[0]["date"] > start_d:
                logger.info("ElTdx 日K %s: count=%d 仅覆盖到 %s(窗口起点 %s 之前不在返回内)",
                            symbol, count, rows[0]["date"], start_d)
            return pl.DataFrame(rows, schema=_DAILY_SCHEMA)

        buf: list[pl.DataFrame] = []
        for done, (_symbol, frame) in enumerate(_map_parallel(client, symbols, _fetch), 1):
            buf.append(frame)
            if on_chunk_done:
                on_chunk_done(done, len(symbols))
            if len(buf) >= _DAILY_FRAME_SYMBOLS:
                yield pl.concat(buf, how="vertical")
                buf = []
        if buf:
            yield pl.concat(buf, how="vertical")

    @staticmethod
    def _daily_rows(symbol: str, bars: list, start_d: date | None, end_d: date) -> list[dict]:
        rows: list[dict] = []
        for bar in bars:
            dt = _naive_beijing(bar.time)
            if dt is None:
                continue
            d = dt.date()
            if d > end_d or (start_d is not None and d < start_d):
                continue
            rows.append({
                "symbol": symbol, "date": d,
                "open": _to_float(bar.open), "high": _to_float(bar.high),
                "low": _to_float(bar.low), "close": _to_float(bar.close),
                "volume": _to_int_lots(bar.volume_lots), "amount": _to_float(bar.amount),
            })
        return rows

    # ---- adj_factor ----
    def get_adj_factors(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        on_chunk_done: Callable[[int, int], None] | None = None,
    ) -> pl.DataFrame:
        """除权因子 → 内部契约(单事件比值 + 明细列, 每股口径)。

        数据链: capital_changes 事件(每 10 股口径) → ÷10 成每股 → 同一标的
        日K配前收 → 交易所公式 + 涨跌停自检, 公式与自检在 ex_factor.py 共享。

        ★ 校验口径: 70 只标的 / 585 个除权事件与 easytdx 已落盘结果逐行比对,
        ex_factor 最大相对误差 5.6e-8 (float32 vs float64 精度差), 零不一致。
        """
        if not symbols:
            return pl.DataFrame(schema=_ADJ_SCHEMA)
        client = self._get_client()
        start_d = start_time.date() if start_time else None
        end_d = end_time.date() if end_time else cn_today()

        # 代码格式非法(缺 .SH/.SZ/.BJ)是调用方的数据问题, 不是数据源不可用:
        # 个别脏 symbol 不该让整轮全市场除权失败。
        valid: list[str] = []
        for symbol in symbols:
            try:
                to_eltdx(symbol)
            except ElTdxError:
                logger.warning("ElTdx 除权跳过无法解析的标的代码: %r", symbol)
                continue
            valid.append(symbol)
        if not valid:
            return pl.DataFrame(schema=_ADJ_SCHEMA)

        horizon = end_d + timedelta(days=_ADJ_FUTURE_DAYS)

        def _fetch(conn: ElTdxClient, symbol: str) -> list[dict]:
            # 事件取失败不能当作「该股无除权」; 抛出让任务层标记失败, 不写不完整因子
            events = self._events(conn, symbol)
            # 先按目标窗口裁事件, 再决定是否拉日K。窗口外历史事件最终被 factor_rows
            # 丢弃, 但若用它们算 first_ex, 每只股票都要按其最早除权日拉满 6000 根
            # 日K —— 全市场同步从几分钟变十几小时。
            in_window = [
                ev for ev in events
                if (start_d is None or ev["date"] >= start_d) and ev["date"] <= horizon
            ]
            if not in_window:
                return []
            first_ex = min(ev["date"] for ev in in_window)
            count = _bars_for_window((end_d - (first_ex - timedelta(days=_ADJ_BACKDAYS))).days)
            closes = conn.close_map(symbol, count=count)
            return factor_rows(symbol, in_window, closes, start_d, end_d)

        out_rows: list[dict] = []
        for done, (_symbol, rows) in enumerate(_map_parallel(client, valid, _fetch), 1):
            out_rows.extend(rows or [])
            if on_chunk_done:
                on_chunk_done(done, len(symbols))
        if not out_rows:
            return pl.DataFrame(schema=_ADJ_SCHEMA)
        return (
            pl.DataFrame(out_rows, schema=_ADJ_SCHEMA)
            .unique(subset=["symbol", "trade_date"], keep="last")
            .sort(["symbol", "trade_date"])
        )

    def _events(self, conn: ElTdxClient, symbol: str) -> list[dict]:
        """eltdx capital_changes → 共享模块要求的事件结构(每股口径)。"""
        out: list[dict] = []
        for rec in conn.capital_changes(symbol):
            # category 1 = 除权除息; 其余(送配股说明等)不进因子
            try:
                if int(rec.category_raw) != 1 or rec.date is None:
                    continue
            except (TypeError, ValueError):
                continue
            out.append({
                "date": rec.date,
                # ★ c1..c4 是每 10 股口径, ÷10 成每股; c2 是配股价不参与归一
                "dividend": (_to_float(rec.c1_value) or 0.0) / 10.0,
                "bonus": (_to_float(rec.c3_value) or 0.0) / 10.0,
                "allot": (_to_float(rec.c4_value) or 0.0) / 10.0,
                "allot_price": _to_float(rec.c2_value),
            })
        return out

    # ---- minute ----
    def get_minute(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        freq: str = "1m",
        on_chunk_done: Callable[[int, int], None] | None = None,
    ) -> pl.DataFrame:
        """分钟K → 契约帧(datetime 北京墙钟 naive, volume 手, amount 元)。"""
        if not symbols or freq != "1m":
            if on_chunk_done:
                on_chunk_done(0, 0)
            return pl.DataFrame(schema=_MINUTE_SCHEMA)
        client = self._get_client()
        start_dt = start_time.replace(tzinfo=None) if start_time is not None else None
        end_dt = (end_time or cn_now()).replace(tzinfo=None)
        count = _minute_count_for_window(start_dt, end_dt)

        def _fetch(conn: ElTdxClient, symbol: str) -> pl.DataFrame:
            try:
                bars = conn.kline(symbol, period_name="1m", count=count)
            except ElTdxError as e:
                # 请求失败应中止历史同步并标记失败, 不得作为无数据继续遍历全市场
                raise ElTdxError(f"分钟K {symbol}: {e}") from e
            return _minute_frame(symbol, bars, start_dt, end_dt)

        parts = [f for _s, f in _map_parallel(client, symbols, _fetch) if not f.is_empty()]
        if on_chunk_done:
            on_chunk_done(len(parts), len(symbols))
        return pl.concat(parts, how="diagonal_relaxed") if parts else pl.DataFrame(schema=_MINUTE_SCHEMA)

    def get_intraday_batch(
        self, symbols: list[str], count: int = 300, asset_type: str = "stock",
    ) -> pl.DataFrame:
        """全量分钟修复轮: 当日窗口逐标的拉取, 只保留今日 1m 行。

        count 模式尾部天然带前一日余量, 按今日过滤掉。
        """
        if not symbols or asset_type != "stock":
            return pl.DataFrame(schema=_MINUTE_SCHEMA)
        client = self._get_client()
        today = cn_now().date()
        start_dt = datetime.combine(today, datetime.min.time())
        fetch = min(_MINUTE_HISTORY_DAYS * _MINUTE_BARS_PER_DAY, _MINUTE_BARS_PER_DAY + max(int(count), 0))

        def _fetch(conn: ElTdxClient, symbol: str) -> pl.DataFrame | None:
            try:
                bars = conn.kline(symbol, period_name="1m", count=fetch)
            except ElTdxError:
                # 单标的失败不拖垮整轮(修复轮会重来), 与 realtime 软失败同语义
                return None
            return _minute_frame(symbol, bars, start_dt, None)

        parts = [
            f for _s, f in _map_parallel(client, symbols, _fetch)
            if f is not None and not f.is_empty()
        ]
        return pl.concat(parts, how="diagonal_relaxed") if parts else pl.DataFrame(schema=_MINUTE_SCHEMA)

    # ---- depth5 ----
    def get_depth_batch(self, symbols: list[str]) -> dict[str, dict]:
        """原生五档盘口 → 标准盘口字典。

        ★ eltdx 给全 5 档 (easytdx 只有买一/卖一)。消费端 depth_service 按
        [0] 索引取买一/卖一, 数组变长是纯增强。get_depth 单请求上限 100 只,
        按 _DEPTH_BATCH 分批。
        """
        if not symbols:
            return {}
        client = self._get_client()
        out: dict[str, dict] = {}
        for i in range(0, len(symbols), _DEPTH_BATCH):
            batch = symbols[i : i + _DEPTH_BATCH]
            try:
                rows = client.depth(batch)
            except ElTdxError as e:
                logger.warning("ElTdx 盘口批次失败(第 %d 批): %s", i // _DEPTH_BATCH + 1, e)
                continue
            for row in rows:
                entry = self._depth_entry(row)
                if entry is not None:
                    out[entry.pop("symbol")] = entry
        return out

    @staticmethod
    def _depth_entry(row) -> dict | None:
        symbol = from_eltdx(getattr(row, "full_code", "") or "")
        if symbol is None:
            return None
        bids = getattr(row, "buy_levels", ()) or ()
        asks = getattr(row, "sell_levels", ()) or ()
        bid_prices = [_to_float(getattr(b, "price", None)) for b in bids]
        bid_volumes = [_to_int_lots(getattr(b, "volume", None)) or 0 for b in bids]
        ask_prices = [_to_float(getattr(a, "price", None)) for a in asks]
        ask_volumes = [_to_int_lots(getattr(a, "volume", None)) or 0 for a in asks]
        if not bid_prices or not ask_prices:
            return None
        return {
            "symbol": symbol,
            "bid_prices": bid_prices,
            "bid_volumes": bid_volumes,
            "ask_prices": ask_prices,
            "ask_volumes": ask_volumes,
            "timestamp": None,  # eltdx 盘口不带毫秒时间戳, 消费端按能力降级
        }

    # ---- instruments ----
    _INSTRUMENT_ASSET_TYPES: ClassVar[tuple[str, ...]] = ("stock", "index", "etf")
    # eltdx 指数/ETF 代码表含大量通达信板块指数(sh881xxx); 核心指数保底补齐,
    # 否则指数页缺头条指数。
    _CORE_INDEX_NAMES: ClassVar[dict[str, str]] = {
        "000001.SH": "上证指数",
        "399001.SZ": "深证成指",
        "399006.SZ": "创业板指",
    }

    def get_instruments(self, asset_type: str = "stock") -> list[dict]:
        """标的维表 (canonical Instrument 形状)。

        ★ eltdx 多出的能力: stock 的 ext 里带 ``st`` / ``suspended`` 标记。
        """
        if asset_type not in self._INSTRUMENT_ASSET_TYPES:
            return []
        client = self._get_client()
        if asset_type == "stock":
            return self._stock_instruments(client)
        return self._code_instruments(client, asset_type)

    def _stock_instruments(self, client: ElTdxClient) -> list[dict]:
        rows = client.rank_snapshot()
        try:
            st_set = client.st()
            suspended_set = client.suspended()
        except ElTdxError as e:  # 标记是增强信息, 取不到不影响维表本体
            logger.warning("ElTdx ST/停牌清单拉取失败(维表照常返回): %s", e)
            st_set, suspended_set = set(), set()

        out: list[dict] = []
        seen: set[str] = set()
        for row in rows:
            symbol = from_eltdx(getattr(row, "full_code", "") or "")
            if symbol is None or symbol in seen:
                continue
            seen.add(symbol)
            price = _to_float(getattr(row, "last_price", None))
            if price is None or price <= 0:
                continue  # 停牌/未上市的快照 OHLC 全 0, 不进维表
            out.append(self._instrument_row(
                symbol, getattr(row, "name", None),
                asset_type="stock",
                st=symbol in st_set, suspended=symbol in suspended_set,
            ))
        return out

    def _code_instruments(self, client: ElTdxClient, asset_type: str) -> list[dict]:
        getter = client.index_codes if asset_type == "index" else client.etf_codes
        try:
            codes = getter()
        except ElTdxError as e:
            logger.warning("ElTdx %s 代码表拉取失败: %s", asset_type, e)
            return []
        out: list[dict] = []
        seen: set[str] = set()
        for full_code in codes or []:
            symbol = from_eltdx(full_code)
            if symbol is None or symbol in seen:
                continue
            seen.add(symbol)
            out.append(self._instrument_row(symbol, None, asset_type=asset_type))
        if asset_type == "index":
            for symbol, name in self._CORE_INDEX_NAMES.items():
                if symbol not in seen:
                    seen.add(symbol)
                    out.append(self._instrument_row(symbol, name, asset_type="index"))
        return out

    @staticmethod
    def _instrument_row(
        symbol: str, name: str | None, *, asset_type: str = "stock",
        st: bool = False, suspended: bool = False,
    ) -> dict:
        return {
            "symbol": symbol,
            "name": name or None,
            "code": symbol.split(".")[0],
            "exchange": symbol.rsplit(".", 1)[-1],
            "region": "CN",
            "type": asset_type,
            "ext": {
                "listing_date": None,
                "total_shares": None,
                "float_shares": None,
                "tick_size": None,
                "limit_up": None,
                "limit_down": None,
                "st": st,
                "suspended": suspended,
            },
        }

    def resolve_symbols(self, codes: list[str]) -> dict[str, str]:
        """裸代码 → 带交易所后缀的完整代码 (权威: eltdx 全市场代码表)。

        日K 同步的裸符号 (自选里手打的 600519) 用它补后缀, 不靠代码前缀猜:
        市场里不存在的代码不返回 → 调用方显式跳过, 不带着无效代码发请求。
        代码表取不到 → 抛 ElTdxError (与「代码不存在」是两回事)。
        """
        want = {str(c) for c in codes if c and "." not in str(c)}
        if not want:
            return {}
        out: dict[str, str] = {}
        for full_code in self._get_client().all_stocks():
            code = full_code[2:]
            if code not in want:
                continue
            symbol = from_eltdx(full_code)
            if symbol:
                out.setdefault(code, symbol)
        return out

    # ---- 设置页试拉 ----
    def test_dataset(self, dataset: str, symbols: list[str] | None = None) -> dict:
        if dataset == "realtime":
            recs = self.get_realtime()
            return {"provider": self.name, "dataset": dataset, "rows": len(recs),
                    "columns": list(recs[0].keys()) if recs else [],
                    "preview": recs[:5],
                    **({} if recs else {"error": "本轮快照 0 条, 请检查网络或节点连通性"})}
        if dataset == "depth5":
            syms = [s for s in (symbols or [])][:5] or ["600519.SH", "000001.SZ"]
            try:
                depths = self.get_depth_batch(syms)
            except ElTdxError as e:
                return {"provider": self.name, "dataset": dataset, "rows": 0, "error": str(e)}
            return {"provider": self.name, "dataset": dataset, "rows": len(depths),
                    "columns": ["symbol", "bid_prices", "bid_volumes", "ask_prices",
                                "ask_volumes", "timestamp"],
                    "preview": [{"symbol": c, **d} for c, d in list(depths.items())[:5]]}
        if dataset in ("daily", "adj_factor", "minute", "full_minute"):
            syms = [s for s in (symbols or [])][:3] or ["600519.SH"]
            try:
                if dataset == "daily":
                    df = self.get_daily(syms, cn_now() - timedelta(days=30), cn_now())
                elif dataset == "adj_factor":
                    df = self.get_adj_factors(syms, cn_now() - timedelta(days=365), cn_now())
                elif dataset == "minute":
                    end = cn_now()
                    df = self.get_minute(syms, end - timedelta(days=3), end)
                else:
                    df = self.get_intraday_batch(syms, count=3)
            except ElTdxError as e:
                return {"provider": self.name, "dataset": dataset, "rows": 0, "error": str(e)}
            return self._preview(dataset, df)
        return {"provider": self.name, "dataset": dataset, "rows": 0,
                "error": f"eltdx 插件未接入 {dataset} 数据集(自动回退默认源)"}

    def _preview(self, dataset: str, df: pl.DataFrame) -> dict:
        head = df.head(5).to_dicts()
        for row in head:  # date/datetime → ISO 字符串, 保证 JSON 可序列化
            for k, v in list(row.items()):
                if isinstance(v, (date, datetime)):
                    row[k] = v.isoformat()
        return {"provider": self.name, "dataset": dataset, "rows": df.height,
                "columns": df.columns, "preview": head}


def _map_snapshot_row(row) -> dict | None:
    """eltdx 快照行 (RealtimeRankRow / QuoteSnapshot) → 内部 realtime record。

    两个来源形状不同但都带 full_code / last_price / pre_close / 量额:
       - RealtimeRankRow (分类榜): 顶层字段直接可用, raw 是 CategoryQuoteRecord。
       - QuoteSnapshot (逐只): 字段名一致(pre_close_price), 无 raw。
    volume 已是手直通, amount 元, change_pct 小数制 (不乘 100)。
    """
    raw = getattr(row, "raw", row)
    symbol = from_eltdx(getattr(row, "full_code", "") or "")
    if symbol is None:
        return None
    last = _to_float(getattr(row, "last_price", None))
    prev = _to_float(getattr(row, "pre_close", None))
    if prev is None:
        prev = _to_float(getattr(raw, "pre_close_price", None))
    open_price = _to_float(getattr(raw, "open_price", None))
    high = _to_float(getattr(raw, "high_price", None))
    low = _to_float(getattr(raw, "low_price", None))
    # 停牌/未上市票的快照 OHLC 全 0 → 会算出 -100% 的假跌停, 视为无行情剔除
    if last is None or last <= 0:
        return None
    volume = _to_float(getattr(row, "volume_hand", None))
    if volume is None:
        volume = _to_float(getattr(raw, "total_hand", None))
    amount = _to_float(getattr(row, "amount", None))
    if amount is None:
        amount = _to_float(getattr(raw, "amount", None))
    change_amount = last - prev if (prev is not None) else None
    change_pct = change_amount / prev if (change_amount is not None and prev) else None
    return {
        "symbol": symbol,
        "name": getattr(row, "name", None),
        "last_price": last,
        "prev_close": prev,
        "open": open_price,
        "high": high,
        "low": low,
        "volume": math.floor(volume) if volume is not None else None,
        "amount": amount,
        "change_pct": change_pct,
        "change_amount": change_amount,
        "amplitude": (high - low) / prev if (high is not None and low is not None and prev) else None,
        "turnover_rate": None,  # 分类榜不提供换手率, 无流通股本可算, 留 None
        "timestamp": None,  # eltdx 快照不带毫秒时间戳, 消费端按能力降级
        "session": None,
    }


__all__ = ["ElTdxProvider", "availability"]
