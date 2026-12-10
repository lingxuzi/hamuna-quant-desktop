from __future__ import annotations

import threading
import time

from app.services.heavy_job_limiter import HeavyJobCancelledError, HeavyJobLimiter
from app.services.matrix_prewarm_owner import MatrixCachePrewarmOwner, prewarm_plan


def test_owner_deduplicates_running_work_and_reuses_after_completion() -> None:
    owner = MatrixCachePrewarmOwner()
    started = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def target() -> None:
        calls.append("run")
        started.set()
        assert release.wait(2)

    assert owner.schedule(target)
    assert started.wait(1)
    assert not owner.schedule(target)

    release.set()
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline and len(calls) < 2:
        if owner.schedule(lambda: calls.append("run")):
            break
        time.sleep(0.005)

    assert calls == ["run", "run"]
    assert owner.shutdown(timeout=1)


def test_shutdown_cancels_limiter_wait_and_rejects_new_work() -> None:
    limiter = HeavyJobLimiter(capacity=2, cancel_poll_interval=0.005)
    owner = MatrixCachePrewarmOwner()
    waiting = threading.Event()
    cancelled = threading.Event()
    assert limiter.acquire("mining", timeout=0)

    def target() -> None:
        waiting.set()
        try:
            with limiter.slot("normal", cancel_event=owner.cancel_event):
                raise AssertionError("cancelled prewarm must not acquire capacity")
        except HeavyJobCancelledError:
            cancelled.set()

    assert owner.schedule(target)
    assert waiting.wait(1)
    assert owner.shutdown(timeout=1)
    assert cancelled.is_set()
    assert not owner.schedule(target)
    limiter.release("mining")


def test_shutdown_join_is_bounded_for_uncooperative_target() -> None:
    owner = MatrixCachePrewarmOwner()
    release = threading.Event()
    started = threading.Event()

    def target() -> None:
        started.set()
        release.wait(2)

    assert owner.schedule(target)
    assert started.wait(1)
    before = time.monotonic()
    assert not owner.shutdown(timeout=0.02)
    assert time.monotonic() - before < 0.2

    release.set()
    assert owner.shutdown(timeout=1)

def test_cancel_current_preempts_running_prewarm_and_allows_reschedule() -> None:
    """用户任务创建时抢占预热: 本轮在检查点退出, 之后仍能再排一轮。"""
    owner = MatrixCachePrewarmOwner()
    started = threading.Event()
    preempted = threading.Event()

    def target() -> None:
        started.set()
        if owner.cancel_event.wait(2):
            preempted.set()

    assert owner.schedule(target)
    assert started.wait(1)
    assert owner.cancel_current()
    assert preempted.wait(1)

    # 抢占不是 shutdown: 新一轮能排进去, 且拿到的是全新的 cancel_event
    # (沿用置位的旧事件会让新一轮一进来就自取消)。
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and owner.schedule(lambda: None) is False:
        time.sleep(0.005)
    assert not owner.cancel_event.is_set()
    assert owner.shutdown(timeout=1)


def test_cancel_current_is_noop_without_running_work() -> None:
    owner = MatrixCachePrewarmOwner()
    assert owner.cancel_current() is False
    assert owner.shutdown(timeout=1)
    assert owner.cancel_current() is False


def test_prewarm_plan_scales_with_available_memory() -> None:
    """预热年数按可用内存给: 内存充裕按配置, 紧张降到 2 年, 太紧不预热。"""
    gib = 1024**3
    assert prewarm_plan(5, 16 * gib) == 5
    assert prewarm_plan(5, 5 * gib) == 5
    assert prewarm_plan(5, 3 * gib) == 2
    assert prewarm_plan(5, 1.5 * gib) is None


def test_prewarm_plan_never_exceeds_configured_years() -> None:
    gib = 1024**3
    assert prewarm_plan(1, 3 * gib) == 1


def test_preempt_prewarm_cancels_the_running_round(monkeypatch) -> None:
    """用户重任务来了 → 抢占在跑的矩阵缓存预热, 让出独占重任务槽。

    预热是可重来的背景工作: 用户回测不该排在它后面等到超时。独占槽会把容量占满,
    用户任务等满 120s 只得到一句 timeout waiting for normal job capacity。
    """
    from app.services import matrix_prewarm_owner as owner_mod

    owner = owner_mod.MatrixCachePrewarmOwner()
    monkeypatch.setattr(owner_mod, "shared_prewarm_owner", owner)

    started = threading.Event()
    cancelled = threading.Event()

    def target() -> None:
        started.set()
        cancelled.set() if owner.cancel_event.wait(2) else None

    assert owner.schedule(target)
    assert started.wait(1)
    assert owner_mod.preempt_prewarm() is True
    assert cancelled.wait(1)
    owner.shutdown(timeout=1)
