"""数据状态的内存快照: 请求只读缓存, 单个 daemon 线程刷新过期统计。"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)


class DataStatusCache:
    def __init__(self, ttls: dict[str, float]) -> None:
        self._ttls = ttls
        self._values: dict[str, Any] = dict.fromkeys(ttls)
        self._expires = dict.fromkeys(ttls, 0.0)
        self._versions = dict.fromkeys(ttls, 0)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def invalidate(self, name: str | None = None, *, discard_stale: bool = False) -> None:
        with self._lock:
            names = self._ttls if name is None else (name,)
            for key in names:
                if key not in self._ttls:
                    continue
                # 刷新在锁外计算; 失效后的旧计算不得重新把缓存标记为新鲜。
                self._versions[key] += 1
                self._expires[key] = 0.0
                if discard_stale:
                    self._values[key] = None

    def hydrate(self, values: dict[str, Any]) -> None:
        """启动时注入上次落盘的统计 (签名已由调用方校验过)。

        只填空位: 已经有值的键不覆盖 —— 进程内已经算过的新数据更可信。
        """
        with self._lock:
            now = time.monotonic()
            for key, value in values.items():
                if key not in self._ttls or self._values[key] is not None:
                    continue
                self._versions[key] += 1
                self._values[key] = value
                self._expires[key] = now + self._ttls[key]

    def snapshot(
        self,
        loaders: dict[str, Callable[[], Any]],
        *,
        is_busy: Callable[[], bool],
    ) -> dict[str, Any]:
        """读快照; 过期的键交给单个后台线程重算。

        有写入方在跑 (is_busy) 时整批都不刷新 —— 期间重算既是白读 (几秒后又
        过期), 又和写入方抢 DuckDB 读锁。请求拿到旧值 + stats_pending, 前端跟到
        pending 消失为止 (DataPage refetchInterval)。
        """
        busy = is_busy()
        worker = None
        with self._lock:
            now = time.monotonic()
            due = {key: self._versions[key] for key in loaders if now >= self._expires[key]}
            result = {key: self._values[key] for key in loaders}
            result["stats_pending"] = bool(due)
            if due and not busy and self._thread is None:
                worker = threading.Thread(
                    target=self._refresh,
                    args=(loaders, due, is_busy),
                    name="data-status-refresh",
                    daemon=True,
                )
                # 在启动前占位, 并发请求不能重复启动或排队刷新。
                self._thread = worker
        if worker is not None:
            try:
                worker.start()
            except RuntimeError:
                with self._lock:
                    self._thread = None
                logger.exception("unable to start data status refresh")
        return result

    # 并发度上限: 每个聚合都要打开数千个 parquet footer, 串行跑是冷启动最大
    # 的一块等待 (5 张慢表 12s)。仓库每条 SELECT 自带独立 cursor + 读信号量
    # (TICK_DUCKDB_READ_CONCURRENCY, 默认 3), 3 路并发实测 12s → 4s。
    _REFRESH_WORKERS = 3

    def _refresh(
        self,
        loaders: dict[str, Callable[[], Any]],
        versions: dict[str, int],
        is_busy: Callable[[], bool],
    ) -> None:
        fresh: dict[str, Any] = {}

        def run(key: str) -> tuple[str, Any] | None:
            # 同步/预热可能在请求返回后开始, 不再启动后续重统计。
            if is_busy():
                return None
            try:
                return key, loaders[key]()
            except Exception:
                # 保留旧统计, 后续请求可重试。
                logger.exception("data status refresh failed: %s", key)
                return None

        keys = list(versions)
        try:
            if len(keys) <= 1:
                for key in keys:
                    got = run(key)
                    if got is not None:
                        fresh[got[0]] = got[1]
            else:
                from concurrent.futures import ThreadPoolExecutor

                with ThreadPoolExecutor(
                    max_workers=min(self._REFRESH_WORKERS, len(keys)),
                    thread_name_prefix="status-stat",
                ) as pool:
                    for got in pool.map(run, keys):
                        if got is not None:
                            fresh[got[0]] = got[1]
        finally:
            with self._lock:
                now = time.monotonic()
                # 整批发布, 请求不会看到后台刷新中的半成品。
                for key, value in fresh.items():
                    if self._versions[key] == versions[key]:
                        self._values[key] = value
                        # None 也是有效的空表结果, 避免每次轮询都重算。
                        self._expires[key] = now + self._ttls[key]
                self._thread = None
