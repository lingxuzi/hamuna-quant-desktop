from __future__ import annotations

import threading
from collections.abc import Callable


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
