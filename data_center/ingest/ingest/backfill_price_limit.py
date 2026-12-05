"""涨跌停价历史回填 (一次性, 非日常调度)。

★ **上游只对 2023-08-16 之后给真实数据** (2026-12-03 实测二分定位)。更早的
日期, ``stock_daily_price_limits`` 返回 ``pre_close=None / limit_up=None`` 但
``limit_rule`` 照填、``status='missing_pre_close'`` —— 看着像有效行, 其实是空壳。
实测 2023-08-15 五个标的全部 missing, 08-16 起全部 normal; 边界是**按日期的**,
不随标的变 (688981 例外是它自己 2020-07 才上市)。

所以:
  - ``EARLIEST_USABLE`` 之前一律不请求, 直接拒绝 —— 跑 2850 天会白耗 38 小时
    换来满库 None;
  - 每行落盘前检查 ``pre_close`` 是否为 None, 空壳行不写 (不污染分区)。

为什么只有这张表能回填: ``helpers.stock_daily_price_limits(*, trade_date)``
带交易日参数。``market_stat`` 无此参数、``money_flow`` 上游只留 60 天 —— 它们
的历史只能从部署日往后攒，回填无解。

实测耗时: 全市场约 5586 只 / 交易日 38~48 秒 (200 只一批)。可用区间
2023-08-16 至今约 600 个交易日 ≈ **7~8 小时**。

运行 (服务器上 detached, 别放在调度里 —— 会和常驻任务抢 eltdx 通道)::

    nohup python -m ingest.backfill_price_limit --data-dir /data >/dev/null 2>&1 &

日志由脚本自己写 ``<data-dir>/.backfill_price_limit.log`` (1MB 轮转, 只留 .1),
不要用 ``>`` 重定向 —— 那样没人轮转, 一跑七八小时能攒出几百 MB。

已落盘的日子默认跳过, 可中断续跑。
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import date, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path

import polars as pl

from ingest.client import ElTdxClient
from ingest.clock import cn_today, is_weekend
from ingest.fetchers import market_extra

logger = logging.getLogger(__name__)

# 上游最早给真实涨跌停价的交易日 (2026-12-03 二分实测)。更早一律返回空壳行。
EARLIEST_USABLE = date(2023, 8, 16)


def _existing_days(data_dir: Path) -> set[str]:
    root = data_dir / "price_limit"
    if not root.exists():
        return set()
    return {p.name[5:] for p in root.glob("date=*")}


def _stock_symbols(data_dir: Path) -> list[str]:
    p = data_dir / "instruments" / "instruments.parquet"
    if not p.exists():
        raise SystemExit(f"股票维表不存在: {p} —— 先跑一次 instruments 任务")
    return pl.read_parquet(p, columns=["symbol"])["symbol"].to_list()


def backfill(
    client: ElTdxClient, data_dir: Path, start: date, end: date,
) -> dict[str, int]:
    """逐个交易日回填, 已存在的跳过。返回 ``{"days", "rows", "skipped"}``。"""
    symbols = _stock_symbols(data_dir)
    have = _existing_days(data_dir)
    done_rows = 0
    n_days = n_skip = 0

    if start < EARLIEST_USABLE:
        logger.warning("起始日 %s 早于上游可用边界 %s, 提前到边界",
                       start, EARLIEST_USABLE)
        start = EARLIEST_USABLE

    d = start
    while d <= end:
        if not is_weekend(d):
            key = d.isoformat()
            if key in have:
                n_skip += 1
            else:
                try:
                    n = market_extra.sync_price_limit(client, data_dir, symbols, d)
                except Exception as e:  # noqa: BLE001
                    # 单日失败不中断整段: 回填最怕跑到第 2000 天崩掉要重来。
                    logger.warning("%s 回填失败, 跳过: %s", d, e)
                    n = 0
                if n:
                    done_rows += n
                    n_days += 1
                    logger.info("%s: %d 行", d, n)
        d += timedelta(days=1)

    logger.info("回填完成: %d 天写入 / %d 行, 跳过已有 %d 天", n_days, done_rows, n_skip)
    return {"days": n_days, "rows": done_rows, "skipped": n_skip}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="涨跌停价历史回填 (可中断续跑)")
    ap.add_argument("--data-dir", type=Path, required=True)
    ap.add_argument("--start", type=date.fromisoformat, default=EARLIEST_USABLE)
    ap.add_argument("--end", type=date.fromisoformat, default=None,
                    help="默认今天; 回填历史时应给昨天或更早")
    ap.add_argument("--dry-run", action="store_true", help="只列出待回填的交易日数")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    end = a.end or cn_today()
    if a.dry_run:
        have = _existing_days(a.data_dir)
        todo = sum(
            1 for i in range((end - a.start).days + 1)
            if not is_weekend(a.start + timedelta(days=i))
            and (a.start + timedelta(days=i)).isoformat() not in have
        )
        print(f"待回填约 {todo} 个工作日 ({a.start} ~ {end})")
        return 0

    # detached 跑七八小时, 终端输出全丢; 日志落盘由脚本自己管, 1MB 轮转留一份。
    _fh = RotatingFileHandler(
        a.data_dir / ".backfill_price_limit.log",
        maxBytes=1024 * 1024, backupCount=1, encoding="utf-8", errors="replace",
    )
    _fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.getLogger().addHandler(_fh)

    client = ElTdxClient()
    try:
        client.prepare()
        backfill(client, a.data_dir, a.start, end)
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
