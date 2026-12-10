"""Weighted process-local limiter for memory-heavy jobs."""

from __future__ import annotations

import os
import threading
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from typing import ClassVar, Literal

from app.services.shared_work import WorkBusyError

HeavyJobKind = Literal["normal", "mining", "exclusive"]


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(float(raw))
    except ValueError:
        return default


# 内存准入 (issue #516): 可用内存低于阈值时重任务不进门, 挂起等待恢复,
# 避免叠加任务把整机拖进 swap。0 = 关闭。等待者以 _MEMORY_POLL_S 周期重查
# (内存恢复不会触发 condition notify, 必须轮询)。
_HEAVY_MIN_AVAILABLE_BYTES = _env_int("TICK_HEAVY_MIN_AVAILABLE_BYTES", 1024**3)
_MEMORY_POLL_S = 5.0


def _memory_admission() -> tuple[bool, str]:
    """重任务内存准入: (是否放行, 被什么挡住)。

    两道门:
    - **提交余量** (Windows: 物理内存 + 页面文件): 分配得到才跑得动, 不足必挡。
    - **物理可用** 的换页地板 (门槛的 1/4, 下限 256MiB): 低于它新分配全进页面
      文件, 任务能跑但整机一起慢 —— 这道挡的是体验。虚拟内存 (页面文件) 再大
      也救不了这个: 它只保证「申请得到」, 不保证「跑得不慢」。
    """
    if _HEAVY_MIN_AVAILABLE_BYTES <= 0:
        return True, ""
    from app.services.memory_budget import memory_budget, windows_commit_bytes

    budget = memory_budget()
    commit = windows_commit_bytes()
    if commit is not None:
        # Windows: 门槛看提交余量 (物理+页面文件) —— 页面文件能顶的量都算数。
        if commit[1] < _HEAVY_MIN_AVAILABLE_BYTES:
            return False, (
                f"虚拟内存 (物理+页面文件) 余量不足: 还能再分配 "
                f"{commit[1] / 2**30:.2f} GiB < 门槛 {_HEAVY_MIN_AVAILABLE_BYTES / 2**30:.2f} GiB"
            )
        return True, ""
    # 非 Windows / 容器限额: 物理可用 (cgroup 限额已并入) 是分配上限。
    if budget.available_bytes < _HEAVY_MIN_AVAILABLE_BYTES:
        return False, (
            f"可用内存不足: 还能再分配 {budget.available_bytes / 2**30:.2f} GiB < 门槛 "
            f"{_HEAVY_MIN_AVAILABLE_BYTES / 2**30:.2f} GiB"
        )
    return True, ""


def _memory_admission_ok() -> bool:
    return _memory_admission()[0]


def _memory_gate_message(kind: str) -> str:
    """内存准入门挡住时的说明。

    槽位是空的、只是内存不够 —— 这时用户看到「等槽位超时」完全摸不着头脑
    (实测: 开发实例和装好的包同时跑, 可用内存 0.6GB < 1GB 门槛, 回测等满
    120s 才报一句 timeout waiting for normal job capacity)。直接说清是内存
    不够, 用户才知道该关掉谁。
    """
    ok, reason = _memory_admission()
    detail = reason or "内存不足"
    return (
        f"{detail}, {kind} 重任务拿不到槽位。"
        f"请先关掉占内存的程序 (另一个后端实例 / 浏览器 / 矩阵缓存预热) 再重试。"
    )


class HeavyJobLimitTimeoutError(TimeoutError):
    """Raised when a heavy-job slot cannot be acquired before its deadline."""


class HeavyJobCancelledError(RuntimeError):
    """Raised when slot acquisition is cancelled while waiting."""


class HeavyJobLimiter:
    """FIFO weighted capacity; exclusive jobs reserve the entire process budget."""

    _WEIGHTS: ClassVar[dict[HeavyJobKind, int]] = {"normal": 1, "mining": 2}

    def __init__(self, capacity: int = 2, *, cancel_poll_interval: float = 0.05,
                 max_waiters: int = 32, queue_timeout_s: float = 120) -> None:
        if capacity <= 0:
            raise ValueError("capacity must be positive")
        if cancel_poll_interval <= 0:
            raise ValueError("cancel_poll_interval must be positive")
        self.capacity = capacity
        self._cancel_poll_interval = cancel_poll_interval
        self._used = 0
        self._acquired = {"normal": 0, "mining": 0, "exclusive": 0}
        self._condition = threading.Condition()
        self._waiters: deque[object] = deque()
        self._local = threading.local()
        self._max_waiters, self._queue_timeout_s = max_waiters, queue_timeout_s

    def snapshot(self) -> dict:
        with self._condition:
            return {"capacity": self.capacity, "in_use": self._used, "waiting": len(self._waiters),
                    "max_waiters": self._max_waiters}

    def held_weight(self) -> int:
        """当前线程已持有的重任务预留量 (0 = 未持)。只读, 不参与调度。"""
        return getattr(self._local, "weight", 0)

    @property
    def in_use(self) -> int:
        with self._condition:
            return self._used

    @property
    def available(self) -> int:
        with self._condition:
            return self.capacity - self._used

    def acquire(
        self,
        kind: HeavyJobKind = "normal",
        *,
        timeout: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> bool:
        """Wait for capacity and return ``False`` on cancellation or timeout."""
        weight = self._weight(kind)
        if weight > self.capacity:
            raise ValueError(f"{kind} requires {weight} slots, capacity is {self.capacity}")
        if timeout is not None and timeout < 0:
            raise ValueError("timeout must be non-negative")

        deadline = time.monotonic() + (self._queue_timeout_s if timeout is None else timeout)
        with self._condition:
            if len(self._waiters) >= self._max_waiters:
                raise WorkBusyError("重任务等待队列已满，请稍后重试")
            ticket = object()
            blocked_by_memory = False
            self._local.last_block_reason = None
            self._waiters.append(ticket)
            try:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        return False
                    slots_free = (
                        self._waiters[0] is ticket and self._used + weight <= self.capacity
                    )
                    if slots_free and _memory_admission_ok():
                        self._used += weight
                        self._acquired[kind] += 1
                        return True
                    # 槽位空着但内存不够 → 记下来, 超时时给能照做的说明
                    if slots_free:
                        blocked_by_memory = True

                    remaining = None if deadline is None else deadline - time.monotonic()
                    if remaining is not None and remaining <= 0:
                        # 记住被什么挡住: slot() 靠它给出能照着做的提示
                        self._local.last_block_reason = (
                            _memory_gate_message(kind) if blocked_by_memory else None
                        )
                        return False
                    wait_for = remaining
                    if cancel_event is not None:
                        wait_for = self._cancel_poll_interval
                        if remaining is not None:
                            wait_for = min(wait_for, remaining)
                    # 内存准入需要周期性重查 (内存恢复不触发 notify)
                    if wait_for is None or wait_for > _MEMORY_POLL_S:
                        wait_for = _MEMORY_POLL_S
                    self._condition.wait(wait_for)
            finally:
                self._waiters.remove(ticket)
                self._condition.notify_all()

    def release(self, kind: HeavyJobKind = "normal") -> None:
        """Return capacity previously acquired for ``kind``."""
        weight = self._weight(kind)
        with self._condition:
            if self._acquired[kind] == 0:
                raise RuntimeError(f"cannot release unacquired {kind} capacity")
            self._acquired[kind] -= 1
            self._used -= weight
            self._condition.notify_all()

    @contextmanager
    def slot(
        self,
        kind: HeavyJobKind = "normal",
        *,
        timeout: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> Iterator[HeavyJobLimiter]:
        """Reserve capacity in the executing thread, reusing an outer reservation."""
        weight = self._weight(kind)
        held = getattr(self._local, "weight", 0)
        if held:
            if weight > held:
                raise RuntimeError("cannot upgrade a held heavy-job reservation")
            if cancel_event is not None and cancel_event.is_set():
                raise HeavyJobCancelledError(f"{kind} job was cancelled")
            yield self
            return
        acquired = self.acquire(kind, timeout=timeout, cancel_event=cancel_event)
        if not acquired:
            if cancel_event is not None and cancel_event.is_set():
                raise HeavyJobCancelledError(f"{kind} job was cancelled while waiting")
            reason = getattr(self._local, "last_block_reason", None)
            raise HeavyJobLimitTimeoutError(
                reason or f"timed out waiting for {kind} job capacity"
            )
        try:
            self._local.weight = weight
            yield self
        finally:
            self._local.weight = 0
            self.release(kind)

    def _weight(self, kind: HeavyJobKind) -> int:
        if kind == "exclusive":
            return self.capacity
        try:
            return self._WEIGHTS[kind]
        except KeyError as exc:
            raise ValueError(f"unsupported heavy job kind: {kind!r}") from exc


shared_heavy_job_limiter = HeavyJobLimiter(capacity=2)
# Short alias for entry points that prefer the existing module-singleton naming style.
heavy_job_limiter = shared_heavy_job_limiter
