"""进度合成: plan/step/tick → 一条 0-100% 与一句当前步骤说明。"""

from __future__ import annotations

from ingest import progress


def _collect() -> list[tuple[int, int, int, int, str]]:
    out: list[tuple[int, int, int, int, str]] = []
    progress.bind(lambda *a: out.append(a))
    return out


def test_no_binding_is_noop():
    """调度循环 / --once 不绑定进度, step/tick 必须一声不响。"""
    progress.unbind()
    progress.plan(5)
    progress.step("x")
    progress.tick(1, 10)


def test_steps_auto_increment_within_plan():
    out = _collect()
    try:
        progress.plan(4)
        progress.step("第一步")
        progress.tick(0, 10)
        progress.tick(10, 10)   # 步内跑满 → 25%
        progress.step("第二步")
        progress.tick(10, 10)   # 第二步跑满 → 50%
    finally:
        progress.unbind()

    assert out[0][:2] == (1, 4), out[0]
    assert out[0][4] == "第一步" and out[0][2] == 0
    assert (1, 4, 25) in [e[:3] for e in out], f"步内跑满应报 25%: {out}"
    last = out[-1]
    assert last[:4] == (2, 4, 50, 100), last
    assert last[4] == "第二步"


def test_plan_never_shrinks():
    """daily_pipeline 先算好总步数, 再调 task_instruments(plan 3)。

    若 plan 直接覆盖, 总步数会从 6 掉到 3, 进度提前走满后停在 100% 干等。
    """
    _collect()
    try:
        progress.plan(6)
        progress.plan(3)
        assert progress._state()["steps"] == 6
        progress.plan(9)
        assert progress._state()["steps"] == 9
    finally:
        progress.unbind()


def test_step_resets_inner_progress():
    out = _collect()
    try:
        progress.plan(2)
        progress.step("a")
        progress.tick(10, 10)
        progress.step("b")          # 步内清零, 否则第二步起步就 50%
        progress.tick(0, 10)
    finally:
        progress.unbind()
    assert out[-1][2] == 50 and out[-1][3] == 0, out[-1]


def test_never_exceeds_hundred():
    out = _collect()
    try:
        progress.plan(1)
        progress.step("唯一一步")
        progress.tick(999, 10)
        progress.tick(11, 10)   # done > total 也不能溢出
    finally:
        progress.unbind()
    assert all(e[2] <= 100 for e in out)


def test_tick_throttles_but_lands_on_complete():
    """5600 次 tick 不该每次都抢锁, 但满额那次必须落地。"""
    out = _collect()
    try:
        progress.plan(2)
        progress.step("批量")
        for i in range(1, 501):
            progress.tick(i, 500)
    finally:
        progress.unbind()
    assert len(out) < 60, f"节流失效, 落盘了 {len(out)} 次"
    assert out[-1][2] == 50, "满额最后一次没落地"
