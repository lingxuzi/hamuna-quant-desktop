from __future__ import annotations

import threading
from collections.abc import Callable

# 预热矩阵的内存预算: 5 年全市场矩阵 = 1.2GB 缓存文件 + 建缓存时的读缓冲
# (DuckDB 读 + memmap 写)。预热只是让首次回测快一点, 不值当跟整机抢内存 ——
# 小内存机器上按可用内存给计划, 内存实在不够就不预热 (首次回测按需建, 慢一次)。
_PREWARM_TIGHT_AVAILABLE_GIB = 4.0
_PREWARM_MIN_AVAILABLE_GIB = 2.0
_PREWARM_TIGHT_YEARS = 2


def prewarm_plan(years: int, available_bytes: int | None = None) -> int | None:
    """该预热多少年; None = 本轮不预热。

    ≥4GiB 可用 → 按配置年数; 2~4GiB → 降到 2 年; <2GiB → 不预热。
    """
    if available_bytes is None:
        from app.services.memory_budget import memory_budget

        available_bytes = memory_budget().available_bytes
    gib = available_bytes / 2**30
    if gib < _PREWARM_MIN_AVAILABLE_GIB:
        return None
    if gib < _PREWARM_TIGHT_AVAILABLE_GIB:
        return max(1, min(years, _PREWARM_TIGHT_YEARS))
    return years


class MatrixCachePrewarmOwner:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._stopped = False

    @property
    def cancel_event(self) -> threading.Event:
        return self._cancel_event

    def cancel_current(self) -> bool:
        """抢占在跑的预热(让出独占重任务槽), 但允许之后再 schedule。

        与 shutdown 的区别: shutdown 永久停用预热; 这里只打断当前这一轮。
        预热是可重来的背景工作, 用户任务(数据同步)不该排在它后面「排队中」。
        目标函数在下一个 cancel 检查点抛错退出, 槽由其 with 块释放。
        """
        with self._lock:
            if self._stopped:
                return False
            if self._thread is None or not self._thread.is_alive():
                return False
            # 本轮被抢占后事件保持置位; schedule() 会换新事件再开下一轮。
            self._cancel_event.set()
            return True

    def schedule(self, target: Callable[[], None]) -> bool:
        with self._lock:
            if self._stopped:
                return False
            if self._thread is not None and self._thread.is_alive():
                return False
            if self._cancel_event.is_set():
                # 上一轮被 cancel_current 抢占过: 换新事件, 否则新一轮一进来就自取消。
                self._cancel_event = threading.Event()
            thread = threading.Thread(
                target=self._run,
                args=(target,),
                name="matrix-cache-prewarm",
                daemon=True,
            )
            self._thread = thread
            thread.start()
            return True

    def shutdown(self, timeout: float = 5.0) -> bool:
        with self._lock:
            self._stopped = True
        self._cancel_event.set()
        with self._lock:
            thread = self._thread
        if thread is None:
            return True
        thread.join(timeout=max(0.0, timeout))
        return not thread.is_alive()

    def _run(self, target: Callable[[], None]) -> None:
        try:
            target()
        finally:
            with self._lock:
                if self._thread is threading.current_thread():
                    self._thread = None

# 进程内单例: main.py 驱动预热, pipeline_jobs 在用户任务创建时抢占它。
# 用单例而非各自 new 一个, 否则抢占点在 JobStore 里拿不到 main 那个实例。
shared_prewarm_owner = MatrixCachePrewarmOwner()


def preempt_prewarm() -> bool:
    """用户重任务来了: 抢占在跑的矩阵缓存预热, 让出独占重任务槽。

    预热是可重来的背景工作 —— 用户任务不该排在它后面等到超时 (独占槽会把容量
    2 占满, 用户回测等满 120s 只得到一句 "timeout waiting for normal job
    capacity")。矩阵缓存没预热只是首次回测慢一点, 不该把用户的回测堵住。
    """
    return shared_prewarm_owner.cancel_current()
