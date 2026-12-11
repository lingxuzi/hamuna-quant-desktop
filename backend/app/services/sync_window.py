"""「补齐」的数据覆盖目标窗口 —— 数据页按钮与盘后管道共用。

两条目标:
  1. 日K (个股 / 指数 / ETF) 至少 10 年 —— 只从最新日向后续拉会让首次同步
     永远停在 1 年, 是历史缺口的常见来源;
  2. 分钟补到**分钟源的物理深度** —— 用偏好里的 `minute_sync_days`(上限 30)
     当补齐窗口, 分钟历史永远只有几天。

目标必须是可达的。分钟源 (中心 → 上游) 的 1 分钟线硬上限是 91 个交易日
(`data_center/ingest/ingest/fetchers/minute.py` 有实测记录: 把 max_pages 翻 4
倍仍只返回 21840 根), 所以「补到 1 年」这种目标永远判不足 ——
`minute_needs_backfill` 恒为 True, 补齐永久停在向前扩展档, 每轮都白发一遍
请求, 而**永远不碰今天**, 最新日期就卡在昨天。

两者都是「补到够为止」: 本地已满足时只续拉增量, 不重拉全历史。窗口决策是
纯函数, 不读时钟也不碰 IO, 调用方传入 `today`。
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta

DAILY_MIN_YEARS = 10

# 分钟源可回补的深度 (交易日)。上游硬上限 91, 留停牌冗余取 97 —— 与中心
# ingest 的 `_MINUTE_HISTORY_DAYS` 同一个数, 改了那边这里要跟着改。
MINUTE_SOURCE_HISTORY_DAYS = 97

# 换算成自然日, 用于「本地最早日期够不够早」的判定。7/5 系数 + 5 天节假日余量。
MINUTE_BACKFILL_DAYS = MINUTE_SOURCE_HISTORY_DAYS * 7 // 5 + 5


def daily_backfill_window(
    earliest: date | None, latest: date | None, today: date,
) -> tuple[datetime, datetime]:
    """日K 取数窗口 (start, end)。

    历史不足 N 年 → 从「今天 - N 年」向前补齐 (含首次同步);
    历史已满足   → 只续拉最新日到今天。
    """
    target_start = today - timedelta(days=365 * DAILY_MIN_YEARS)
    satisfied = earliest is not None and earliest <= target_start
    begin = (latest or today) if satisfied else target_start
    return datetime.combine(begin, time.min), datetime.combine(today, time.max)


def incremental_daily_start(
    earliest: date | None, latest: date | None, today: date,
) -> datetime:
    """指数/ETF 日K续拉起点: 有历史就从最新日续拉, 不为「凑满 N 年」重下整段。

    首次同步 (latest is None) 仍按 daily_backfill_window 拉满 N 年。
    历史不足 N 年时向前扩历史属于显式回补: 每次增量都重拉最多 5 年全市场,
    会让 ETF/指数日K同步每天多花数分钟 —— 而这段数据本地已经有了。
    """
    if latest is None:
        return daily_backfill_window(earliest, latest, today)[0]
    return datetime.combine(latest, time.min)


def minute_needs_backfill(earliest: date | None, today: date) -> bool:
    """本地分钟历史不足源深度 → 向前扩展, 否则走常规增量。

    目标 = 源能给的最深 (97 交易日 ≈ 139 自然日), 不是 1 年。写 365 会让本机
    在攒够一年之前永远判不足 —— 而源根本给不出一年, 那个状态永远等不到。
    """
    return earliest is None or earliest > today - timedelta(days=MINUTE_BACKFILL_DAYS)


def minute_backfill_trading_days() -> int:
    """向前扩展时请求的交易日数 (= 源深度本身)。

    取满源深度即可: 本地已覆盖的日子由落盘 merge-upsert 幂等去重, 不重复拉;
    超过源深度的部分是空页, 只会白烧请求。
    """
    return MINUTE_SOURCE_HISTORY_DAYS
