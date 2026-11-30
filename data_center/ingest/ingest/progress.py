"""任务进度寄存器: 后台取数任务把「跑到第几步、步内到哪」报给控制台。

语义与客户端 ``backend/app/services/pipeline_jobs.py`` 的 ``progress(stage, pct,
msg, stage_pct)`` 一致 —— 这里 ``step`` 对应 stage, ``tick`` 对应 stage_pct,
两者合成单一 progress(0-100):

    progress = (step-1 + 步内比例) / 总步数 * 100

总步数由任务入口 ``plan(n)`` 声明, fetcher 只报「我走到第几步」+ 步内计数 ——
fetcher 不知道自己有几个兄弟阶段, 让它自己定总步数只会算错。
``daily_pipeline`` 这类串联多个 fetcher 的任务由 task 层 plan, 各 fetcher 依次 step。

为什么用线程局部而不是给 TASKS 加参数: 任务签名 ``(client, data_dir)`` 同时被
调度循环 / ``--once`` / 手动任务三处复用, 加回调参数要改三处, 而真正有循环的是
fetcher 那一层, 拿不到回调。没绑定时 step/tick 全是 no-op —— 调度循环与
``--once`` 一行不用改。
"""

from __future__ import annotations

import threading
import time
from typing import Callable

# emit(step_no, steps, pct, stage_pct, msg) —— 由 main._run_job 绑到具体 job。
# 按线程存: 两个通道的任务可能同时在跑, 全局单例会让后绑的把前者顶掉。
_local = threading.local()
_THROTTLE_S = 0.2  # 全市场 5600 次 tick 不必每次都抢锁


def bind(emit: Callable[[int, int, int, int, str], None]) -> None:
    _local.emit = emit
    _local.state = {"step": 0, "steps": 1, "done": 0, "total": 0, "at": 0.0, "msg": ""}


def unbind() -> None:
    _local.emit = None
    _local.state = None


def _state() -> dict | None:
    return getattr(_local, "state", None)


def plan(total: int) -> None:
    """声明本任务共几步。必须在第一个 step 之前调。

    只增不减: ``daily_pipeline`` 先按「维表+除权+日K」算总数, 再调
    ``task_instruments`` —— 后者只知道自己的 3 步, 直接覆盖会把总数改小,
    进度就会提前走满。
    """
    st = _state()
    if st is not None:
        st["steps"] = max(st["steps"], max(1, total))


def step(msg: str = "") -> None:
    """进入下一步 (自动递增)。任务内各阶段严格串行, 顺序调用即可。

    自动递增而非传序号: 一个任务常常串几个 fetcher, 各自从 1 数会倒退;
    传绝对序号又要求每个 fetcher 知道自己前面有几个兄弟, 那是编排层的知识。
    """
    st = _state()
    if st is None:
        return
    st.update(step=st["step"] + 1 if st["at"] else 1, msg=msg,
              done=0, total=0, at=time.monotonic())
    _fire(msg)


def tick(done: int, total: int, msg: str = "") -> None:
    """当前步内已处理 done/total。节流: 200ms 内只在末尾那次落地。"""
    st = _state()
    if st is None:
        return
    st["done"], st["total"] = done, total
    if msg:
        st["msg"] = msg
    now = time.monotonic()
    if now - st["at"] < _THROTTLE_S and done < total:
        return
    st["at"] = now
    _fire(st.get("msg", ""))


def _fire(msg: str) -> None:
    emit = getattr(_local, "emit", None)
    st = _state()
    if emit is None or st is None:
        return
    ratio = min(1.0, st["done"] / st["total"]) if st["total"] else 0.0
    steps = st["steps"]
    done_steps = max(0, st["step"] - 1)
    pct = int(min(1.0, (done_steps + ratio) / steps) * 100)
    emit(st["step"], steps, pct, int(ratio * 100), msg)
