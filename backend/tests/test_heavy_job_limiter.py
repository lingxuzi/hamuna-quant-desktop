from __future__ import annotations

import threading
import time

import pytest

from app.services.heavy_job_limiter import (
    HeavyJobCancelledError,
    HeavyJobLimiter,
    HeavyJobLimitTimeoutError,
    heavy_job_limiter,
    shared_heavy_job_limiter,
)
from app.services.shared_work import WorkBusyError


def test_weighted_capacity_and_timeout() -> None:
    limiter = HeavyJobLimiter(capacity=2)

    assert limiter.acquire("normal", timeout=0)
    assert limiter.acquire("normal", timeout=0)
    assert limiter.available == 0
    assert not limiter.acquire("normal", timeout=0.01)
    limiter.release("normal")
    assert not limiter.acquire("mining", timeout=0)
    limiter.release("normal")
    assert limiter.acquire("mining", timeout=0)
    assert limiter.in_use == 2
    limiter.release("mining")


def test_waiting_acquire_can_be_cancelled() -> None:
    limiter = HeavyJobLimiter(capacity=2, cancel_poll_interval=0.01)
    cancel_event = threading.Event()
    assert limiter.acquire("mining", timeout=0)

    result: list[bool] = []
    waiter = threading.Thread(
        target=lambda: result.append(
            limiter.acquire("normal", timeout=1, cancel_event=cancel_event)
        )
    )
    waiter.start()
    time.sleep(0.03)
    cancel_event.set()
    waiter.join(timeout=1)

    assert not waiter.is_alive()
    assert result == [False]
    assert limiter.in_use == 2
    limiter.release("mining")


def test_context_manager_releases_after_body_error() -> None:
    limiter = HeavyJobLimiter(capacity=2)

    with pytest.raises(ValueError, match="body failed"), limiter.slot("mining", timeout=0):
        raise ValueError("body failed")

    assert limiter.in_use == 0
    assert limiter.acquire("mining", timeout=0)
    limiter.release("mining")


def test_context_manager_distinguishes_timeout_and_cancellation() -> None:
    limiter = HeavyJobLimiter(capacity=2)
    assert limiter.acquire("mining", timeout=0)

    with pytest.raises(HeavyJobLimitTimeoutError), limiter.slot("normal", timeout=0.01):
        pytest.fail("unreachable")

    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(HeavyJobCancelledError), limiter.slot("normal", cancel_event=cancelled):
        pytest.fail("unreachable")

    limiter.release("mining")


def test_invalid_release_does_not_overfill_capacity() -> None:
    limiter = HeavyJobLimiter(capacity=2)

    with pytest.raises(RuntimeError):
        limiter.release("normal")
    assert limiter.available == 2

    assert limiter.acquire("normal", timeout=0)
    with pytest.raises(RuntimeError):
        limiter.release("mining")
    assert limiter.in_use == 1
    limiter.release("normal")


def test_module_aliases_share_the_capacity_two_singleton() -> None:
    assert heavy_job_limiter is shared_heavy_job_limiter
    assert shared_heavy_job_limiter.capacity == 2


def test_waiting_queue_is_bounded_and_expired_waiters_release_admission():
    limiter = HeavyJobLimiter(capacity=1, max_waiters=1)
    assert limiter.acquire(timeout=0)
    started = threading.Event()

    def wait():
        started.set()
        assert not limiter.acquire(timeout=0.15)

    thread = threading.Thread(target=wait)
    thread.start()
    assert started.wait(1)
    deadline = time.monotonic() + 1
    while limiter.snapshot()["waiting"] != 1 and time.monotonic() < deadline:
        time.sleep(0.001)
    with pytest.raises(WorkBusyError):
        limiter.acquire(timeout=0)
    thread.join(1)
    limiter.release()
    assert limiter.acquire(timeout=0)
    limiter.release()


def test_exclusive_job_waits_for_all_normal_jobs() -> None:
    limiter = HeavyJobLimiter(capacity=2)
    assert limiter.acquire("normal", timeout=0)
    assert not limiter.acquire("exclusive", timeout=0)
    limiter.release("normal")
    with limiter.slot("exclusive", timeout=0):
        assert limiter.in_use == 2
        assert not limiter.acquire("normal", timeout=0)
    assert limiter.in_use == 0


def test_nested_cache_refresh_reuses_exclusive_reservation() -> None:
    limiter = HeavyJobLimiter(capacity=2)
    with limiter.slot("exclusive", timeout=0):
        with limiter.slot("exclusive", timeout=0), limiter.slot("normal", timeout=0):
            assert limiter.in_use == 2
        assert limiter.in_use == 2
    assert limiter.in_use == 0


def test_nested_upgrade_fails_instead_of_deadlocking() -> None:
    limiter = HeavyJobLimiter(capacity=2)
    with (
        limiter.slot("normal", timeout=0),
        pytest.raises(RuntimeError, match="upgrade"),
        limiter.slot("exclusive", timeout=0),
    ):
        pytest.fail("unreachable")
    assert limiter.in_use == 0


def test_waiting_exclusive_job_cannot_be_overtaken() -> None:
    limiter = HeavyJobLimiter(capacity=2)
    assert limiter.acquire("normal", timeout=0)
    entered = threading.Event()
    finish = threading.Event()

    def exclusive():
        with limiter.slot("exclusive", timeout=2):
            entered.set()
            assert finish.wait(2)

    waiter = threading.Thread(target=exclusive)
    waiter.start()
    try:
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            with limiter._condition:
                if limiter._waiters:
                    break
            time.sleep(0.005)
        else:
            pytest.fail("exclusive job did not queue")
        # One normal slot is free, but belongs to the exclusive job ahead.
        assert not limiter.acquire("normal", timeout=0)
        limiter.release("normal")
        assert entered.wait(1)
    finally:
        finish.set()
        waiter.join(2)
    assert not waiter.is_alive()
    assert limiter.in_use == 0


def test_memory_gate_timeout_explains_the_cause(monkeypatch) -> None:
    """槽位空着、只是内存不够 → 超时要说清是内存, 而不是「等槽位超时」。

    实测: 开发实例和装好的包同时跑, 可用内存 0.6GB < 1GB 门槛, 回测等满 120s
    只得到一句 timeout waiting for normal job capacity, 用户完全不知道该关谁。
    """
    from app.services import heavy_job_limiter as hjl

    monkeypatch.setattr(
        hjl, "_memory_admission",
        lambda: (False, "物理可用内存不足: 0.13 GiB < 换页地板 0.25 GiB"),
    )
    limiter = HeavyJobLimiter(capacity=2, queue_timeout_s=0.2)

    with pytest.raises(HeavyJobLimitTimeoutError) as exc:
        with limiter.slot("normal"):
            pytest.fail("unreachable")

    message = str(exc.value)
    assert "内存不足" in message
    assert "关掉占内存的程序" in message


def test_slot_timeout_keeps_capacity_message_when_slots_are_held(monkeypatch) -> None:
    """槽位被别人占着 (不是内存问题) → 仍是原来的「等槽位超时」文案。"""
    from app.services import heavy_job_limiter as hjl

    monkeypatch.setattr(hjl, "_memory_admission_ok", lambda: True)
    limiter = HeavyJobLimiter(capacity=1, queue_timeout_s=0.2)
    error: list[str] = []

    def _other_thread() -> None:
        # 同一线程会复用已持槽位 (嵌套预留), 所以必须换线程才是真的排队
        try:
            with limiter.slot("normal"):
                pytest.fail("unreachable")
        except HeavyJobLimitTimeoutError as exc:
            error.append(str(exc))

    with limiter.slot("normal"):
        thread = threading.Thread(target=_other_thread)
        thread.start()
        thread.join(timeout=5)

    assert error and "timed out waiting" in error[0]
