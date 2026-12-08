"""任务表 —— 常驻进程 ``main.py`` 用它算「下一个该跑什么」。

★ 为什么不用 APScheduler: 依赖 list 里少一个包, 而这里只需要「每个任务有
一个下次执行时刻」这一件事。cron 型任务用 ``CronTrigger`` 的语义手写 5 行;
interval 型任务在窗口内每秒轮询、窗口外等下一个窗口。

★ 时间全部北京时间 (``clock.cn_now``)。服务器在 UTC 时区跑的, 直接取
``datetime.now()`` 会让所有任务偏移 8 小时。

  | 任务 | 时刻 | 类型 |
  | --- | --- | --- |
  | instruments | 工作日 09:10 | cron |
  | daily_pipeline | 工作日 15:35 | cron (含除权因子 + 历史股本) |
  | depth_finalize | 工作日 16:30 | cron |
  | market_extra | 工作日 16:20 | cron (市场统计/涨跌停价/资金流) |
  | minute_intraday | 09:25–15:05 每 60s | interval |
  | premarket | 每 60s (全天) | interval |
  | us_overnight | 每 30s (全天) | interval |
  | trading_calendar | 09:20–15:10 每 60s; 其余每 10min | interval |
  | financial | 工作日 16:45 (盘后) | cron |
  | dragon_tiger / auction_benchmark | 工作日 16:15 (榜单发布后) | cron |
  | board_membership | 工作日 16:50 (周频实际靠幂等) | cron |
  | minute_history | 工作日 17:10 (盘后全量核验重修) | cron |
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta

from ingest.clock import CN_TZ, cn_now, is_weekend

WEEKDAY_ONLY = "mon-fri"


@dataclass
class Task:
    name: str
    kind: str                 # "cron" | "interval"
    at: dtime | None = None   # cron 型: 每日时刻
    every_s: int = 0          # interval 型: 间隔
    window: tuple[dtime, dtime] | None = None  # interval 型: 只在窗口内跑
    weekday_only: bool = True


TASKS: tuple[Task, ...] = (
    Task("instruments", "cron", at=dtime(9, 10)),
    Task("daily_pipeline", "cron", at=dtime(15, 35)),
    Task("depth_finalize", "cron", at=dtime(16, 30)),
    Task("minute_intraday", "interval", every_s=60,
         window=(dtime(9, 25), dtime(15, 5))),
    Task("trading_calendar", "interval", every_s=60,
         window=(dtime(9, 20), dtime(15, 10))),
    # 这两个不受交易日约束: 美股夜盘/外围数据在周末也会变
    Task("premarket", "interval", every_s=60, weekday_only=False),
    Task("us_overnight", "interval", every_s=30, weekday_only=False),
    # 扶摇派生: 交易日盘后。财务季报频率但每日重抓最新期最省心;
    # 榜单/竞价当天发布, 16:15 后抓; 概念行业变动慢, 每日跑靠幂等 (内容未变不写)。
    Task("dragon_tiger", "cron", at=dtime(16, 15)),
    Task("auction_benchmark", "cron", at=dtime(16, 15)),
    # 汇总三表 (市场统计/涨跌停价/资金流): 需要 15:00 收盘后上游把当日汇总算完。
    # 16:20 是实测安全点, 排在 depth_finalize(16:30) 之前不与它抢 eltdx 通道。
    Task("market_extra", "cron", at=dtime(16, 20)),
    Task("financial", "cron", at=dtime(16, 45)),
    Task("board_membership", "cron", at=dtime(16, 50)),
    # 盘后全量核验重修: 重拉 97 天全市场分钟并 merge-upsert, 补齐盘中增量补不到
    # 的残缺口。放在所有 cron 之后 (17:10)、且走后台通道不占单线程循环 —— 全量
    # 耗时随上游波动 (实测约 1 小时, 个别票超时会拖长), 卡在循环里会让同分钟的
    # 其它 cron 漏跑。控制台可一键关。
    Task("minute_history", "cron", at=dtime(17, 10)),
    # 完整性轮询: 每 10 分钟比一次「表的最新分区 vs 应到交易日」, 落后就补派
    # 所属任务 (见 healthcheck.py)。周末也跑 —— 它只看日期, 没缺口就什么都不做。
    Task("data_health", "interval", every_s=600, weekday_only=False),
)

# 有日程自动跑的任务名。所有任务都排了日程 (minute_history 亦 17:10 盘后重修),
# 控制台的「自动/手动」开关对它们全开放。
SCHEDULED: frozenset[str] = frozenset(t.name for t in TASKS)


def next_fire(task: Task, now: datetime) -> datetime:
    """任务下一次应该在什么时刻跑 (北京时区)。"""
    if task.kind == "cron":
        assert task.at is not None
        t = datetime.combine(now.date(), task.at, tzinfo=CN_TZ)
        if t <= now:
            t += timedelta(days=1)
        if task.weekday_only:
            while is_weekend(t.date()):
                t += timedelta(days=1)
        return t

    # interval: 从 now 起算下一个整点间隔 (对齐到整秒)
    step = timedelta(seconds=task.every_s)
    nxt = now + step
    if task.weekday_only and is_weekend(nxt.date()):
        # 周末不跑: 推到下一个工作日窗口起始
        nxt = _next_weekday_window(nxt, task.window)
    elif task.window is not None:
        start, end = task.window
        if nxt.time() > end or nxt.time() < start:
            nxt = _next_weekday_window(nxt, task.window)
    return nxt


def _next_weekday_window(now: datetime, window: tuple[dtime, dtime] | None) -> datetime:
    """跳到下一个工作日 (跨越周末时) 的窗口起点; 无窗口则跳到当日 00:00 次日。"""
    d = now.date()
    t = now.time()
    if window is None:
        if not is_weekend(d):
            return now
        d += timedelta(days=1)
        while is_weekend(d):
            d += timedelta(days=1)
        return datetime.combine(d, dtime(0, 0), tzinfo=CN_TZ)
    start, end = window
    if not is_weekend(d) and t < start:
        return datetime.combine(d, start, tzinfo=CN_TZ)
    d += timedelta(days=1)
    while is_weekend(d):
        d += timedelta(days=1)
    return datetime.combine(d, start, tzinfo=CN_TZ)


# cron 的补跑宽限: 单线程循环里只要有同步任务跑超 1 分钟, 那个 cron 就整点错过了。
# 实测 2026-12-08: financial 16:45 跑了 85 分钟, 17:10 的 minute_history 直接丢失,
# 当天分钟历史空白。所以 cron 改成「时刻已到且未超宽限」即算到期, 由 main 按日去重
# 保证一天只跑一次。宽限不能太大: 否则重启会一口气补跑几小时前的所有 cron。
CRON_GRACE = timedelta(minutes=120)

CRON_NAMES: frozenset[str] = frozenset(t.name for t in TASKS if t.kind == "cron")
TASK_BY_NAME: dict[str, Task] = {t.name: t for t in TASKS}

def due_tasks(now: datetime | None = None) -> list[str]:
    """当前时刻应该跑的任务 (精度到秒, 由 main 的 1s 循环驱动)。

    cron 型是「到期且未过宽限」而不是「正好这一分钟」—— 循环被长任务阻塞时,
    补跑比整天丢失更接近用户期待。去重由 main 的 fired 表按日做。
    """
    n = now or cn_now()
    out: list[str] = []
    for task in TASKS:
        if task.kind == "cron":
            if n.weekday() >= 5 and task.weekday_only:
                continue
            if task.at is not None:
                t = datetime.combine(n.date(), task.at, tzinfo=CN_TZ)
                if t <= n <= t + CRON_GRACE:
                    out.append(task.name)
        else:
            if task.weekday_only and is_weekend(n.date()):
                continue
            if task.window is not None:
                start, end = task.window
                if not (start <= n.time() <= end):
                    continue
            # 按「当日秒序」取模, 不是只看秒字段 —— every_s=600 的检查器要真的
            # 每 10 分钟一次, 只看 n.second 会退化成每分钟一次。
            if (n.minute * 60 + n.second) % max(task.every_s, 1) == 0:
                out.append(task.name)
    return out