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

    def _guard(self, what: str, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ElTdxError:
            raise
        except Exception as e:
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
            self._conn().bars.get,
            full_code, period=period_name, count=int(count),
            adjust=None, all_pages=pages,
        )
        return list(page.bars) if page is not None else []

    # ---- 除权事件 ----
    def capital_changes(self, full_code: str) -> list[Any]:
        block = self._guard(
            f"除权事件 {full_code}", self._conn().corporate.capital_changes, full_code,
        )
        return list(block.records) if block is not None else []

    # ---- 证券清单 ----
    def all_stocks(self) -> list[str]:
        out = self._guard("全市场代码表", self._conn().codes.all_stocks)
        return list(out) if out else []

    def index_codes(self) -> list[str]:
        out = self._guard("指数代码表", self._conn().codes.all_indices)
        return list(out) if out else []

    def etf_codes(self) -> list[str]:
        out = self._guard("ETF 代码表", self._conn().codes.all_etfs)
        return list(out) if out else []

    # ---- 快照 (维表 + depth5 共用一次全市场分类榜) ----
    def rank_snapshot(self, category: str = "沪深A股", count: int = 6000) -> list[Any]:
        """全市场分类快照。实测 5584 只 / 9.1 秒; 单一分页查询而非逐只请求。"""
        table = self._guard(
            "全市场快照", self._conn().helpers.realtime_rank,
            category=category, count=int(count),
        )
        return list(table.rows) if table is not None else []

    def snapshots(self, full_codes: list[str]) -> list[Any]:
        """逐只报价快照 (指数等不在分类榜里的标的用它)。"""
        if not full_codes:
            return []
        out = self._guard(f"报价 {len(full_codes)} 只", self._conn().quotes.get_snapshots, full_codes)
        return list(out) if out is not None else []

    def depth(self, full_codes: list[str]) -> list[Any]:
        """五档盘口 (eltdx 原生全 5 档)。

        ★ 返回 QuoteRefreshPage 而非 list, 盘口在 ``.records[].buy_levels`` /
        ``.sell_levels`` (QuoteLevel.price / .volume)。
        """
        if not full_codes:
            return []
        page = self._guard(f"盘口 {len(full_codes)} 只", self._conn().quotes.get_depth, full_codes)
        return list(getattr(page, "records", ()) or ())

    def st(self) -> set[str]:
        """ST 代码集合 (本库符号格式)。latest_st 返回 SecurityCode 对象。"""
        return self._code_set("ST 清单", self._conn().codes.latest_st)

    def suspended(self) -> set[str]:
        """停牌代码集合。latest_suspended 实测给裸全码字符串, 不是对象。"""
        return self._code_set("停牌清单", self._conn().codes.latest_suspended)

    def _code_set(self, what: str, fn) -> set[str]:
        from ingest.normalize import symbol_from_eltdx

        out: set[str] = set()
        for row in self._guard(what, fn) or ():
            full_code = row if isinstance(row, str) else getattr(row, "full_code", "")
            sym = symbol_from_eltdx(full_code or "")
            if sym:
                out.add(sym)
        return out