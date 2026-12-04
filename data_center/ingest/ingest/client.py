"""eltdx 连接封装 —— ingest 侧唯一与上游打交道的地方。

与 ``backend/app/plugins/eltdx/client.py`` 同口径、同符号映射、同单位约定,
但**只保留 ingest 用得到的方法** (没有 depth 逐只拉、没有 today 分时)。

单位约定 (★ 与 easy_tdx 不同, 不可照抄):
  - KlineBar.volume_lots 已是**手**; KlineBar.amount 为元。
  - KlineBar.time 带 +08:00 → 落盘剥成 naive 北京墙钟。
  - 取数固定 adjust=None 锁原始价; 前复权由客户端本地因子链投影。
"""

from __future__ import annotations

import logging
import threading
from typing import Any

logger = logging.getLogger(__name__)

# 与 backend 同值: 12 路并发实测 4ms/只, 串行 45ms/只。池太小退化成串行,
# 太大对上游节点不礼貌。
_SERVER_COUNT = 2
_CONNECTIONS_PER_SERVER = 8


class ElTdxError(RuntimeError):
    """eltdx 调用失败的统一异常。"""


# 连接池整体失效的标记 (而非单票业务错误)。出现这些时, 坏 client 已被污染,
# 必须丢弃重建, 否则后续每个请求都会在同一个死池上报同样的错 —— 直到进程重启。
# 实测触发: eltdx 3.3.7 原生引擎某次请求后报 "7709 runtime command channel is closed",
# epoch 失效, 整个池连带日K/分钟/维表/探针一起挂。
_FATAL_MARKERS = (
    "runtime command channel is closed",
    "command channel is closed",
    "channel is closed",
    "connection is not open",
    "unable to connect to any host",
    "pool is closed",
    "transport",
    "ConnectionClosed",
)


def _is_fatal(exc: BaseException) -> bool:
    msg = str(exc)
    return any(m in msg for m in _FATAL_MARKERS)


class ElTdxClient:
    """懒连接的 eltdx 封装。底层 Client 线程安全, 这里只做符号映射与异常归一。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._client: Any = None

    def _conn(self):
        with self._lock:
            if self._client is not None:
                return self._client
            try:
                import eltdx
            except ImportError as e:
                raise ElTdxError(f"eltdx 不可用: {e}") from e
            self._client = eltdx.Client(
                server_count=_SERVER_COUNT,
                connections_per_server=_CONNECTIONS_PER_SERVER,
            )
            return self._client

    def _invalidate(self) -> None:
        """丢弃当前 client (连接池已坏), 下次 _conn() 重建一个全新池子。"""
        self.close()

    def close(self) -> None:
        with self._lock:
            if self._client is not None:
                try:
                    self._client.close()
                except Exception:  # noqa: BLE001
                    logger.debug("eltdx 关闭异常", exc_info=True)
                self._client = None

    def prepare(self) -> None:
        """预热连接 (选优主机 + 建连)。并发前调一次, 避免各路重复选优。"""
        self._conn()

    def _guard(self, what: str, make_fn, *args, **kwargs):
        """执行一次上游调用, 连接池失效时重建并重试一次。

        ``make_fn`` 是接收 client 返回绑定方法的访问器 (如 ``lambda c: c.bars.get``),
        而非直接绑死当前 client —— 这样重建后能取到新 client 的方法重试。
        非连接级错误 (单票业务失败等) 直接转 ElTdxError, 不重试不重建。
        """
        for attempt in range(2):
            try:
                fn = make_fn(self._conn())
                return fn(*args, **kwargs)
            except ElTdxError:
                raise
            except Exception as e:  # noqa: BLE001
                if attempt == 0 and _is_fatal(e):
                    logger.warning("%s: 连接池失效, 重建后重试一次 (%s)", what, str(e)[:160])
                    self._invalidate()
                    continue
                raise ElTdxError(f"{what}: {e}") from e

    # ---- K 线 ----
    def kline(self, full_code: str, *, period_name: str, count: int, all_pages: bool = False):
        """日K/分钟K → bars。

        ★ bar_time 默认 "start" 是通达信原始口径; 不要改成 "end", 否则全库
        分钟时间戳整体平移一根。
        ★ 单页上限 800 根, 超过必须开 all_pages。
        """
        pages = all_pages or int(count) > 800
        page = self._guard(
            f"K线 {full_code} {period_name}",
            lambda c: c.bars.get,
            full_code, period=period_name, count=int(count),
            adjust=None, all_pages=pages,
        )
        return list(page.bars) if page is not None else []

    # ---- 除权事件 ----
    def capital_changes(self, full_code: str) -> list[Any]:
        block = self._guard(
            f"除权事件 {full_code}", lambda c: c.corporate.capital_changes, full_code,
        )
        return list(block.records) if block is not None else []

    def capital_changes_batch(self, symbols: list[str], *, batch_size: int = 200):
        """批量除权/股本变迁 → CapitalChangeBlock 列表 (含股本表所需全部事件)。

        入参是契约符号 (``600519.SH``), 内部转 ``sh600519`` —— eltdx 原生 API
        只认后者, 直接透传点分码会 ``invalid code``。

        单只版 ``capital_changes`` 只取第一页; 股本表要每只**全部**历史事件,
        必须走序列入参 —— eltdx 内部分块并发 + 自动翻页, 全市场约 20s。
        """
        from ingest.normalize import symbol_to_eltdx

        codes = [symbol_to_eltdx(s) for s in symbols]
        if not codes:
            return []
        batch = self._guard(
            f"股本变迁 {len(codes)} 只",
            lambda c: c.corporate.capital_changes, codes, batch_size=batch_size,
        )
        return list(getattr(batch, "blocks", ()) or ())

    # ---- 证券清单 ----
    def all_stocks(self) -> list[str]:
        out = self._guard("全市场代码表", lambda c: c.codes.all_stocks)
        return list(out) if out else []

    def index_codes(self) -> list[str]:
        out = self._guard("指数代码表", lambda c: c.codes.all_indices)
        return list(out) if out else []

    def etf_codes(self) -> list[str]:
        out = self._guard("ETF 代码表", lambda c: c.codes.all_etfs)
        return list(out) if out else []

    # ---- 快照 (维表 + depth5 共用一次全市场分类榜) ----
    def rank_snapshot(self, category: str = "沪深A股", count: int = 6000) -> list[Any]:
        """全市场分类快照。实测 5584 只 / 9.1 秒; 单一分页查询而非逐只请求。"""
        table = self._guard(
            "全市场快照", lambda c: c.helpers.realtime_rank,
            category=category, count=int(count),
        )
        return list(table.rows) if table is not None else []

    def snapshots(self, full_codes: list[str]) -> list[Any]:
        """逐只报价快照 (指数等不在分类榜里的标的用它)。"""
        if not full_codes:
            return []
        out = self._guard(f"报价 {len(full_codes)} 只", lambda c: c.quotes.get_snapshots, full_codes)
        return list(out) if out is not None else []

    def depth(self, full_codes: list[str]) -> list[Any]:
        """五档盘口 (eltdx 原生全 5 档)。

        ★ 返回 QuoteRefreshPage 而非 list, 盘口在 ``.records[].buy_levels`` /
        ``.sell_levels`` (QuoteLevel.price / .volume)。
        """
        if not full_codes:
            return []
        page = self._guard(f"盘口 {len(full_codes)} 只", lambda c: c.quotes.get_depth, full_codes)
        return list(getattr(page, "records", ()) or ())

    # ---- 市场统计 / 涨跌停价 / 资金流 ----
    def market_stat(self) -> Any:
        """整市场当日的涨跌家数 / 涨停家数 / 总成交额。

        ★ 没有 trade_date 参数: 上游只给「当下」这一份, 历史必须每日落盘积累。
        """
        return self._guard("市场统计", lambda c: c.helpers.market_stat)

    def daily_price_limits(self, full_codes: list[str], *, trade_date):
        """指定交易日的涨跌停价。返回 ``.rows`` (DailyPriceLimit 列表)。

        ★ 带 trade_date, 是本仓库唯一能**回填历史**的新数据源。
        """
        if not full_codes:
            return []
        table = self._guard(
            f"涨跌停价 {len(full_codes)} 只 {trade_date}",
            lambda c: c.helpers.stock_daily_price_limits,
            full_codes, trade_date=trade_date,
        )
        return list(getattr(table, "rows", ()) or ())

    def money_flow_daily(self, full_codes: list[str], *, batch_size: int = 75):
        """当日资金流。返回各只的 ``MoneyFlowBlock`` (``.records[0]`` 是当日行)。"""
        if not full_codes:
            return []
        batch = self._guard(
            f"资金流 {len(full_codes)} 只", lambda c: c.money_flow.daily,
            full_codes, batch_size=batch_size,
        )
        return list(getattr(batch, "blocks", ()) or ())

    def st(self) -> set[str]:
        """ST 代码集合 (本库符号格式)。latest_st 返回 SecurityCode 对象。"""
        return self._code_set("ST 清单", lambda c: c.codes.latest_st)

    def suspended(self) -> set[str]:
        """停牌代码集合。latest_suspended 实测给裸全码字符串, 不是对象。"""
        return self._code_set("停牌清单", lambda c: c.codes.latest_suspended)

    def _code_set(self, what: str, make_fn) -> set[str]:
        from ingest.normalize import symbol_from_eltdx

        out: set[str] = set()
        for row in self._guard(what, make_fn) or ():
            full_code = row if isinstance(row, str) else getattr(row, "full_code", "")
            sym = symbol_from_eltdx(full_code or "")
            if sym:
                out.add(sym)
        return out