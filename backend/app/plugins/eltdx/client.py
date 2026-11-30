"""eltdx 统一封装 —— 符号映射 + 连接管理 + 异常归一 (替代 easy_tdx 的双通道 model)。

★ 为什么不再分双通道: easy_tdx 的标准协议 K 线在本机实测恒返回 2 字节残缺
响应, 只能靠 MAC 协议取行情、标准协议取除权 —— 两套连接、两套 fork。eltdx 的
7709 协议由 Rust 实现, K 线与除权事件同走一个 Client, 自带连接池
(server_count / connections_per_server), 并发靠内部池而不是外部 fork。

★ 符号格式是全仓库唯一的分歧点: 本库用 ``600519.SH``, eltdx 用 ``sh600519``。
映射只在本模块做, provider 及以上一律保持本库格式 —— 别处再转一次必然漂移。
注意 eltdx 的 normalize_code 对裸 6 位代码按代码段猜市场, 猜错会静默取到
别的票 (债券段沪深重叠), 所以这里**永远传全码**, 不传裸码。

单位约定 (★ 与 easy_tdx 不同, 不可照抄):
  - KlineBar.volume_lots 已是**手**(float), 不是股 —— 不再 ÷100。
  - KlineBar.amount 为元直通。
  - KlineBar.time 带 +08:00 时区 → 落盘要 naive 北京墙钟, 由 provider 剥 tz。
  - QuoteSnapshot.total_hand / current_hand 为手; amount 为元。
"""

from __future__ import annotations

import logging
import math
import threading
from typing import Any

logger = logging.getLogger(__name__)

# 本库后缀 → eltdx 前缀
_PREFIX_BY_SUFFIX = {"SH": "sh", "SZ": "sz", "BJ": "bj"}
_SUFFIX_BY_PREFIX = {v: k for k, v in _PREFIX_BY_SUFFIX.items()}

# 连接池: 全市场逐标的拉取实测并发 12 路 4ms/只、串行 45ms/只 (差 10 倍)。
# 池开太小会把并发退化成串行; 开太大对上游节点不礼貌, 12 路是压测过的点。
_SERVER_COUNT = 2
_CONNECTIONS_PER_SERVER = 8


class ElTdxError(RuntimeError):
    """eltdx 调用失败的统一异常。provider 据此决定软失败还是标记整轮失败。"""


def to_eltdx(symbol: str) -> str:
    """``600519.SH`` → ``sh600519``。格式非法抛 ElTdxError (不猜市场)。"""
    code, _, suffix = (symbol or "").strip().upper().partition(".")
    prefix = _PREFIX_BY_SUFFIX.get(suffix)
    if not code or prefix is None or len(code) != 6 or not code.isdigit():
        raise ElTdxError(
            f"无法解析标的代码 {symbol!r}: 需要 6 位代码 + .SH/.SZ/.BJ 后缀"
        )
    return prefix + code


def from_eltdx(full_code: str) -> str | None:
    """``sh600519`` → ``600519.SH``; 市场前缀不认识返回 None (不猜后缀)。"""
    text = (full_code or "").strip().lower()
    if len(text) != 8:
        return None
    suffix = _SUFFIX_BY_PREFIX.get(text[:2])
    code = text[2:]
    if suffix is None or not code.isdigit():
        return None
    return f"{code}.{suffix}"


class ElTdxClient:
    """懒连接的 eltdx 封装。底层 Client 线程安全, 本模块只做符号映射与异常归一。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._client: Any = None

    def _require(self, module: str):
        try:
            return __import__(module, fromlist=["_"])
        except ImportError as e:  # 插件 unavailable 时 loader 不会走到这里
            raise ElTdxError(f"eltdx 不可用: {e}") from e

    def _conn(self):
        with self._lock:
            if self._client is not None:
                return self._client
            top = self._require("eltdx")
            # 连接池在构造时生效; heartbeat 保活让盘中长连接不因空闲被断。
            client = top.Client(
                server_count=_SERVER_COUNT,
                connections_per_server=_CONNECTIONS_PER_SERVER,
            )
            self._client = client
            return client

    def close(self) -> None:
        with self._lock:
            if self._client is not None:
                try:
                    self._client.close()
                except Exception:  # noqa: BLE001 — 关闭失败不影响重建
                    logger.debug("eltdx 关闭异常", exc_info=True)
                self._client = None

    def prepare(self) -> None:
        """预热连接 (选优主机 + 建连)。并发前调一次, 避免各路重复选优。"""
        self._conn()

    def _guard(self, what: str, fn, *args, **kwargs):
        """统一异常转换: 任何底层异常 → ElTdxError (任务层据此标记失败/软失败)。"""
        try:
            return fn(*args, **kwargs)
        except ElTdxError:
            raise
        except Exception as e:
            raise ElTdxError(f"{what}: {e}") from e

    # ---- K 线 ----
    def kline(
        self, symbol: str, *, period_name: str, count: int, all_pages: bool = False,
    ) -> list[dict]:
        """日K/分钟K → [{time, open, high, low, close, volume_lots, amount}]。

        adjust 固定 None 锁定原始价 (前复权由本地因子链投影, 不得用库的复权)。

        ★ 时间语义: bar_time 默认 "start" 是通达信原始口径 (上午最后一根 5min
        标 11:25、下午第一根标 13:00); 本库分钟 K 的历史口径同样是 start
        (easytdx 直通服务端墙钟), 所以这里**保持默认, 不要改成 "end"**, 否则
        全库分钟时间戳会整体平移一根。
        """
        code = to_eltdx(symbol)
        # 单页上限 800 根; 超过必须开 all_pages 让库翻页, 否则直接 ValueError。
        pages = all_pages or int(count) > 800
        page = self._guard(
            f"K线 {symbol} {period_name}",
            self._conn().bars.get,
            code, period=period_name, count=int(count),
            adjust=None, all_pages=pages,
        )
        return list(page.bars) if page is not None else []

    def close_map(
        self, symbol: str, *, count: int,
    ) -> dict[Any, float]:
        """日K → {交易日: 原始收盘价} (推导除权前收与涨跌停自检共用)。"""
        out: dict[Any, float] = {}
        for bar in self.kline(symbol, period_name="day", count=count):
            d = bar.time.date()
            close = _to_float(bar.close)
            if d is not None and close is not None:
                out[d] = close
        return out

    # ---- 快照 ----
    def rank_snapshot(self, category: str = "沪深A股", count: int = 6000) -> list[Any]:
        """全市场分类快照 (RealtimeRankTable.rows)。实测 5584 只 / 9.1 秒。

        用 realtime_rank 而不是 quotes.get_snapshots: 后者要按代码逐个发请求,
        全市场 5600 只等于 5600 个请求; rank 是单一分页查询, 且行里的 raw 已带
        bid1/ask1/量, 一个调用同时喂 realtime / depth5 / instruments 三个数据集。
        """
        table = self._guard(
            "全市场快照", self._conn().helpers.realtime_rank,
            category=category, count=int(count),
        )
        return list(table.rows) if table is not None else []

    def snapshots(self, symbols: list[str]) -> list[Any]:
        """逐只报价快照 (指数等不在分类榜里的标的用它)。"""
        if not symbols:
            return []
        codes = [to_eltdx(s) for s in symbols]
        out = self._guard(
            f"报价 {len(codes)} 只", self._conn().quotes.get_snapshots, codes,
        )
        return list(out) if out is not None else []

    def depth(self, symbols: list[str]) -> list[Any]:
        """五档盘口 (eltdx 原生给全 5 档, 不再只有买一/卖一)。

        ★ get_depth 返回 QuoteRefreshPage(不是 list), 盘口在 .records[].buy_levels
        / .sell_levels (QuoteLevel.price / .volume)。返回 record 列表供 provider 映射。
        """
        if not symbols:
            return []
        codes = [to_eltdx(s) for s in symbols]
        page = self._guard(
            f"盘口 {len(codes)} 只", self._conn().quotes.get_depth, codes,
        )
        return list(getattr(page, "records", ()) or ())

    # ---- 除权事件 ----
    def capital_changes(self, symbol: str) -> list[Any]:
        """除权除息记录 (capital_changes 的 cat==1 行)。

        ★ 列语义靠实测确定, 不能凭字段名推断 (c1..c4 是匿名列):
          c1 = 每 10 股派息(元), c2 = 配股价(元/股),
          c3 = 每 10 股送转(股), c4 = 每 10 股配股(股)。
        区分 c2/c4 靠实证: sh601988 2010-11-11 是「每 10 股配 1 股、配股价
        2.36 元」, 行值 c2=2.36 c4=1 —— 若反过来, 该股全部历史因子会被
        ex_factor.factor_rows 的涨跌停自检剔除。
        """
        code = to_eltdx(symbol)
        block = self._guard(
            f"除权事件 {symbol}", self._conn().corporate.capital_changes, code,
        )
        return list(block.records) if block is not None else []

    # ---- 分钟 ----
    def minute_today(self, symbols: list[str]) -> dict[str, Any]:
        """当日分时 (一次性批量, 每只 240 点)。键是 eltdx 全码。"""
        if not symbols:
            return {}
        codes = [to_eltdx(s) for s in symbols]
        out = self._guard("当日分时", self._conn().minutes.today, codes)
        return dict(out) if isinstance(out, dict) else {}

    # ---- 证券清单 ----
    def all_stocks(self) -> list[str]:
        """全市场 A 股代码 (eltdx 全码)。"""
        out = self._guard("全市场代码表", self._conn().codes.all_stocks)
        return list(out) if out else []

    def index_codes(self) -> list[str]:
        """指数代码 (eltdx 全码, 含 sh881xxx 板块指数)。"""
        out = self._guard("指数代码表", self._conn().codes.all_indices)
        return list(out) if out else []

    def etf_codes(self) -> list[str]:
        """ETF 代码 (eltdx 全码)。"""
        out = self._guard("ETF 代码表", self._conn().codes.all_etfs)
        return list(out) if out else []

    def suspended(self) -> set[str]:
        """停牌代码集合 (本库符号格式)。latest_suspended 返回裸全码字符串。"""
        rows = self._guard("停牌清单", self._conn().codes.latest_suspended)
        out: set[str] = set()
        for row in rows or []:
            # 实测 latest_suspended 给的是 'sh688496' 这种裸字符串, 不是对象
            full_code = row if isinstance(row, str) else getattr(row, "full_code", "")
            sym = from_eltdx(full_code or "")
            if sym:
                out.add(sym)
        return out

    def st(self) -> set[str]:
        """ST 代码集合 (本库符号格式)。latest_st 返回 SecurityCode 对象。"""
        rows = self._guard("ST 清单", self._conn().codes.latest_st)
        out: set[str] = set()
        for row in rows or []:
            full_code = row if isinstance(row, str) else getattr(row, "full_code", "")
            sym = from_eltdx(full_code or "")
            if sym:
                out.add(sym)
        return out


def _to_float(value) -> float | None:
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(out) else out


__all__ = ["ElTdxClient", "ElTdxError", "from_eltdx", "to_eltdx"]