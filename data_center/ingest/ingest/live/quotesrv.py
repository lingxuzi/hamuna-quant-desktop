"""实时快照 HTTP 端点 —— 供 Go serve 反向代理 (CENTER_REALTIME_URL=http://ingest:3019)。

为什么在 ingest 侧而不是 Go 侧: 打通达信 (eltdx) 是 Rust core + Python 绑定, Go
要接要么 cgo 要么再包一层 HTTP 桥; 而 ingest 本来就长期持有 eltdx 连接。这里
直接把 backend 那套「实时三方法」复刻过来, 让 serve 无脑透传。

★ 契约与 ``backend/app/api/internal_raw.py`` -> ``mirror_source`` -> eltdx provider
逐字对齐 (serve 端 ``realtime.go`` 原样透传 body, 不做任何加工):
  GET /api/internal/quote-raw              -> list[record]  全市场, 16 键
  GET /api/internal/index-quote-raw?symbols=... -> list[record]
  GET /api/internal/depth-raw?symbols=...       -> {symbol: depth_entry}
  GET /api/internal/jobs                        -> {task: status}
  POST /api/internal/jobs {"task": "..."}       -> {ok, message} (管理员手动同步)
  POST /api/internal/toggle {"task","enabled"}   -> {ok, message} (开关自动调度)
record 见 ``_map_snapshot_row``; depth 见 ``_depth_entry``。两者都是 provider
契约形状: change_pct/turnover_rate 小数制, volume 整数手, timestamp/session None。

symbols 参数是 backend 符号格式 (``600519.SH``), 用 ``symbol_to_eltdx`` 转 ``sh600519``。

缓存沿用 mirror_source 的「有缓存立即返回、过期后台刷新、冷启动同步一次」:
全市场快照单次要数十秒, 同步阻塞会把 serve 的 120s 超时耗光且并发堆上游。TTL 取
3s 是历史口径 (与 backend mirror 一致); 上游真实刷新周期远大于它, 于是后台线程被
上游速度天然限流, 不会空转。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from ingest.client import ElTdxClient
from ingest.normalize import symbol_from_eltdx, symbol_to_eltdx, to_float, to_int_lots

logger = logging.getLogger("ingest.live")

_LIVE_TTL_S = 3.0
_DEPTH_BATCH = 100  # eltdx get_depth 单请求上限 100 只 (与 backend 一致)


# ── 单行映射 (逐字复刻 backend eltdx provider) ────────────────────────

def _map_snapshot_row(row) -> dict | None:
    """eltdx 快照行 (RealtimeRankRow / QuoteSnapshot) → provider realtime record。"""
    raw = getattr(row, "raw", row)
    symbol = symbol_from_eltdx(getattr(row, "full_code", "") or "")
    if symbol is None:
        return None
    last = to_float(getattr(row, "last_price", None))
    prev = to_float(getattr(row, "pre_close", None))
    if prev is None:
        prev = to_float(getattr(raw, "pre_close_price", None))
    open_price = to_float(getattr(raw, "open_price", None))
    high = to_float(getattr(raw, "high_price", None))
    low = to_float(getattr(raw, "low_price", None))
    # 停牌/未上市票的快照 OHLC 全 0 → 会算出 -100% 假跌停, 视为无行情剔除
    if last is None or last <= 0:
        return None
    volume = to_float(getattr(row, "volume_hand", None))
    if volume is None:
        volume = to_float(getattr(raw, "total_hand", None))
    amount = to_float(getattr(row, "amount", None))
    if amount is None:
        amount = to_float(getattr(raw, "amount", None))
    change_amount = last - prev if prev is not None else None
    change_pct = change_amount / prev if (change_amount is not None and prev) else None
    return {
        "symbol": symbol,
        "name": getattr(row, "name", None),
        "last_price": last,
        "prev_close": prev,
        "open": open_price,
        "high": high,
        "low": low,
        "volume": int(volume) if volume is not None else None,
        "amount": amount,
        "change_pct": change_pct,
        "change_amount": change_amount,
        "amplitude": (high - low) / prev if (high is not None and low is not None and prev) else None,
        "turnover_rate": None,  # 分类榜不提供换手率
        "timestamp": None,
        "session": None,
    }


def _depth_entry(row) -> dict | None:
    symbol = symbol_from_eltdx(getattr(row, "full_code", "") or "")
    if symbol is None:
        return None
    bids = getattr(row, "buy_levels", ()) or ()
    asks = getattr(row, "sell_levels", ()) or ()
    bid_prices = [to_float(getattr(b, "price", None)) for b in bids]
    bid_volumes = [to_int_lots(getattr(b, "volume", None)) or 0 for b in bids]
    ask_prices = [to_float(getattr(a, "price", None)) for a in asks]
    ask_volumes = [to_int_lots(getattr(a, "volume", None)) or 0 for a in asks]
    if not bid_prices or not ask_prices:
        return None
    return {
        "symbol": symbol,
        "bid_prices": bid_prices,
        "bid_volumes": bid_volumes,
        "ask_prices": ask_prices,
        "ask_volumes": ask_volumes,
        "timestamp": None,
    }


# ── 短期缓存 (有旧值立即返回, 过期后台刷新) ──────────────────────────

class _LiveCache:
    def __init__(self, ttl: float = _LIVE_TTL_S) -> None:
        self.ttl = ttl
        self._lock = threading.Lock()
        self._data: dict[str, tuple[float, Any]] = {}
        self._inflight: set[str] = set()

    def get(self, key: str, produce: Callable[[], Any]) -> Any:
        now = time.monotonic()
        with self._lock:
            hit = self._data.get(key)
            stale = hit is None or now - hit[0] >= self.ttl
            if hit is not None and stale and key not in self._inflight:
                self._inflight.add(key)
                threading.Thread(
                    target=self._refresh, args=(key, produce),
                    daemon=True, name=f"live-refresh:{key[:12]}",
                ).start()
            if hit is not None:
                return hit[1]
        # 冷启动: 没有旧数据, 只能同步等一次
        return self._refresh(key, produce)

    def _refresh(self, key: str, produce: Callable[[], Any]) -> Any:
        try:
            value = produce()
        except Exception:  # noqa: BLE001 — 后台线程不能把异常抛给无人接的地方
            logger.exception("live 刷新失败: %s", key)
            value = None
        finally:
            with self._lock:
                self._inflight.discard(key)
        if value is not None:
            with self._lock:
                self._data[key] = (time.monotonic(), value)
        return value


# ── 服务 ──────────────────────────────────────────────────────────────

def _split_symbols(raw: str) -> list[str]:
    return [s.strip() for s in raw.split(",") if s.strip()]


def _to_eltdx_list(symbols: list[str]) -> list[str]:
    out: list[str] = []
    for s in symbols:
        try:
            out.append(symbol_to_eltdx(s))
        except ValueError:
            logger.warning("live: 无法解析标的代码 %r, 跳过", s)
    return out


class _LiveServer:
    """持有独立 eltdx 连接 + 缓存; 与 ingest 主循环的 client 隔离, 互不阻塞。

    ``jobs`` 由 main 注入 (start/status/toggle), 让控制台能经 Go 反向代理触发手动同步与开关自动调度。
    """

    def __init__(self, jobs: dict[str, Callable[..., Any]] | None = None) -> None:
        self._client: ElTdxClient | None = None
        self._cache = _LiveCache()
        self._client_lock = threading.Lock()
        self.jobs = jobs or {}

    def _conn(self) -> ElTdxClient:
        with self._client_lock:
            if self._client is None:
                self._client = ElTdxClient()
                self._client.prepare()
            return self._client

    def realtime(self) -> list[dict]:
        def produce() -> list[dict]:
            rows = self._conn().rank_snapshot()
            recs = [r for r in (_map_snapshot_row(x) for x in rows) if r]
            if len(recs) > 1:  # 分类榜偶发同一标的多行, 不去重会在下游 join 里平方放大
                recs = list({r["symbol"]: r for r in recs}.values())
            return recs
        return self._cache.get("realtime", produce) or []

    def index_realtime(self, symbols: list[str]) -> list[dict]:
        if not symbols:
            return []
        key = "index:" + ",".join(sorted(set(symbols)))

        def produce() -> list[dict]:
            full = _to_eltdx_list(symbols)
            rows = self._conn().snapshots(full) if full else []
            return [r for r in (_map_snapshot_row(x) for x in rows) if r]
        return self._cache.get(key, produce) or []

    def depth(self, symbols: list[str]) -> dict[str, dict]:
        if not symbols:
            return {}
        key = "depth:" + ",".join(sorted(symbols))

        def produce() -> dict[str, dict]:
            client = self._conn()
            out: dict[str, dict] = {}
            for i in range(0, len(symbols), _DEPTH_BATCH):
                batch = _to_eltdx_list(symbols[i : i + _DEPTH_BATCH])
                if not batch:
                    continue
                try:
                    rows = client.depth(batch)
                except Exception as e:  # noqa: BLE001 — 单批失败不拖垮整轮
                    logger.warning("live depth 批次失败: %s", e)
                    continue
                for row in rows:
                    entry = _depth_entry(row)
                    if entry is not None:
                        out[entry.pop("symbol")] = entry
            return out
        return self._cache.get(key, produce) or {}


def _make_handler(srv: _LiveServer):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _write_json(self, obj: Any, status: int = 200) -> None:
            body = json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _write_err(self, msg: str, status: int) -> None:
            self._write_json({"error": msg}, status)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            try:
                if path == "/healthz":
                    return self._write_json({"status": "ok"})
                if path == "/api/internal/quote-raw":
                    return self._write_json(srv.realtime())
                if path == "/api/internal/index-quote-raw":
                    syms = _split_symbols(qs.get("symbols", [""])[0])
                    return self._write_json(srv.index_realtime(syms))
                if path == "/api/internal/jobs" and srv.jobs:
                    return self._write_json(srv.jobs["status"]())
                if path == "/api/internal/depth-raw":
                    syms = _split_symbols(qs.get("symbols", [""])[0])
                    return self._write_json(srv.depth(syms))
                return self._write_err("not found", 404)
            except Exception as e:  # noqa: BLE001
                logger.exception("live handler 异常: %s", path)
                return self._write_err(str(e), 500)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            try:
                if parsed.path == "/api/internal/jobs" and srv.jobs:
                    payload = json.loads(body or b"{}")
                    name = str(payload.get("task") or "")
                    ok, message = srv.jobs["start"](name)
                    return self._write_json({"ok": ok, "message": message},
                                            202 if ok else 409)
                if parsed.path == "/api/internal/toggle" and srv.jobs:
                    payload = json.loads(body or b"{}")
                    name = str(payload.get("task") or "")
                    enabled = bool(payload.get("enabled"))
                    ok, message = srv.jobs["toggle"](name, enabled)
                    return self._write_json({"ok": ok, "message": message},
                                            202 if ok else 409)
                return self._write_err("not found", 404)
            except Exception as e:
                logger.exception("live POST 异常: %s", parsed.path)
                return self._write_err(str(e), 500)

        def log_message(self, fmt: str, *args: Any) -> None:  # 静默 access log, 走 logger
            logger.debug("live %s - %s", self.address_string(), fmt % args)

    return Handler


def serve(port: int, jobs: dict[str, Callable[..., Any]] | None = None) -> ThreadingHTTPServer:
    """在后台 daemon 线程起实时服务, 返回 server 句柄 (供测试/关闭)。"""
    srv = _LiveServer(jobs)
    httpd = ThreadingHTTPServer(("0.0.0.0", port), _make_handler(srv))
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True, name="live-http").start()
    logger.info("实时快照服务已启动 :%d (contract: /api/internal/quote-raw)", port)
    return httpd
