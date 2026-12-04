"""上游原始行 → 契约帧。

★ 与 ``backend/app/data_providers/normalizer.py`` 的关系: **只复制必要部分**。
backend 那份带 ``quote_ts`` 重命名、pandas 回退、通用 HTTP 源适配, 是给
「任意第三方源」用的; ingest 只吃 eltdx 一种形状, 用不上那些分支, 抄过来
反而是死代码。但 ``filter_halt_days`` 的口径必须一致: 停牌日不进分区。

列契约见 ``contract.py``。本模块只负责 dtype 与筛选, 列裁剪由 ``contract.conform`` 做。
"""

from __future__ import annotations

import math
from datetime import date, datetime

import polars as pl


def to_float(value) -> float | None:
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(out) else out


def to_int_lots(lots) -> int | None:
    """手 → 整数手 (向下取整)。eltdx 的 volume_lots 已是手, 不再 ÷100。"""
    v = to_float(lots)
    return math.floor(v) if v is not None else None


def naive_beijing(value) -> datetime | None:
    """eltdx 的带时区 datetime → 北京墙钟 naive (落盘契约)。

    **不能** ``.astimezone(CN_TZ)`` 再剥 tz: 上游已是 +08:00, 再换一次是恒等,
    但若上游某天给的是别的 tz, 剥 tz 会静默错 8 小时。保持「原样剥」与
    backend 逐字一致, 口径漂移才是更难查的错。
    """
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    return None


def filter_halt_days(df: pl.DataFrame) -> pl.DataFrame:
    """过滤停牌日 (与 ``indicators.pipeline.filter_halt_days`` 同口径)。

    停牌日 open/high 必为 0。close 可能被源填成前收, 所以不能只看 OHLC 全零;
    零成交量 + 零成交额也判停牌。
    """
    if df.is_empty() or "open" not in df.columns or "high" not in df.columns:
        return df
    halted = (pl.col("open") == 0) & (pl.col("high") == 0)
    if "volume" in df.columns and "amount" in df.columns:
        halted = halted | ((pl.col("volume") == 0) & (pl.col("amount") == 0))
    return df.filter(~halted)


def daily_rows(
    symbol: str, bars: list, start_d: date | None, end_d: date,
) -> list[dict]:
    """eltdx 日K bar → 契约行 (原始价, volume 整数手)。"""
    rows: list[dict] = []
    for bar in bars:
        dt = naive_beijing(bar.time)
        if dt is None:
            continue
        d = dt.date()
        if d > end_d or (start_d is not None and d < start_d):
            continue
        rows.append({
            "symbol": symbol, "date": d,
            "open": to_float(bar.open), "high": to_float(bar.high),
            "low": to_float(bar.low), "close": to_float(bar.close),
            "volume": to_int_lots(bar.volume_lots), "amount": to_float(bar.amount),
        })
    return rows


def minute_rows(
    symbol: str, bars: list, start_dt: datetime | None, end_dt: datetime | None,
) -> list[dict]:
    """eltdx 分钟 bar → 契约行 (volume 小数手, amount 元)。"""
    rows: list[dict] = []
    for bar in bars:
        dt = naive_beijing(bar.time)
        if dt is None:
            continue
        if end_dt is not None and dt > end_dt:
            continue
        if start_dt is not None and dt < start_dt:
            continue
        rows.append({
            "symbol": symbol, "datetime": dt,
            "open": to_float(bar.open), "high": to_float(bar.high),
            "low": to_float(bar.low), "close": to_float(bar.close),
            "volume": to_float(bar.volume_lots), "amount": to_float(bar.amount),
        })
    return rows


def daily_frame(rows: list[dict], schema: dict) -> pl.DataFrame:
    """行 → 定型帧 + 停牌过滤。空输入返回带 schema 的空帧 (不返回裸空表)。

    返回空表没有列, 下游 ``contract.conform`` 补列时会全 null, 但更早的
    ``filter_halt_days`` 会因为缺 ``open`` 列直接放行 —— 所以这里就定型。
    """
    if not rows:
        return pl.DataFrame(schema=schema)
    df = pl.DataFrame(rows, schema=schema)
    return filter_halt_days(df)


def invalid_price_mask(df: pl.DataFrame) -> pl.Series:
    """日K 非法行的布尔掩码 (True = 坏)。

    只判**数学不变量**, 不判行情合理性 —— 一切以上游为准:
      1. 非正价 / 非有限值;
      2. 最高最低与开收不自洽 (low <= open/close <= high 不成立)。

    ★ 不设振幅阈值: 新股上市首日无涨跌幅限制、科创板 ±20%, 任何「涨太多」的
    推断都可能误杀真实行情。客户端 ``data_integrity._daily_validation`` 也只有
    上面两条, 中心与它严格同口径 —— 判据一致, 才不会「中心放行一行, 客户端
    拒绝整个分区」的死循环。

    ★ 为什么要它: 上游 eltdx 对**极少数**板块指数长期返回错位价。实测全 1678
    只指数只有 10 只中招 (880005/880006/880015/880016/880035/880036/880045/
    880046/880075/880076), 完整历史 5% 的日子是坏行, 2016 年就有。典型值
    ``open=0.01 high=436 low=1 close=426``, 逐日随机跳变, 但**能通过停牌过滤**
    (open/high 非零, volume 非零)。这类行一旦落盘就分发给所有客户端, 客户端
    完整性自检随后判「数据源仍异常」拒绝入库 —— 取数→判坏→再取数 的死循环,
    正是 issue 现场。

    只判「这一行是否自洽」, 不判「这只标的该不该存在」: 整只坏标的会因此变成
    大量缺日 (那是数据缺失, 客户端能如实展示), 而不是一堆假行情。
    """
    if df.is_empty() or not {"open", "high", "low", "close"}.issubset(df.columns):
        return pl.Series([], dtype=pl.Boolean)
    prices = [pl.col(c) for c in ("open", "high", "low", "close")]
    high, low = pl.col("high"), pl.col("low")
    bad = (
        pl.any_horizontal(*(p.is_null() | ~p.is_finite() | (p <= 0) for p in prices))
        | (high < pl.max_horizontal(pl.col("open"), pl.col("close"), low))
        | (low > pl.min_horizontal(pl.col("open"), pl.col("close"), high))
    )
    return df.select(bad.fill_null(True).alias("bad"))["bad"]


def symbol_to_eltdx(symbol: str) -> str:
    """``600519.SH`` → ``sh600519``。非法格式抛 ValueError (不猜市场)。

    与 ``backend/app/plugins/eltdx/client.py:to_eltdx`` 同口径; 复制这一段是
    为了避免 ingest 依赖 backend, 不是为了省事。eltdx 的 normalize_code 对
    裸 6 位代码按代码段猜市场, 债券段沪深重叠会猜错, 所以永远传全码。
    """
    code, _, suffix = (symbol or "").strip().upper().partition(".")
    prefix = {"SH": "sh", "SZ": "sz", "BJ": "bj"}.get(suffix)
    if not code or prefix is None or len(code) != 6 or not code.isdigit():
        raise ValueError(f"无法解析标的代码 {symbol!r}: 需要 6 位代码 + .SH/.SZ/.BJ 后缀")
    return prefix + code


def symbol_from_eltdx(full_code: str) -> str | None:
    """``sh600519`` → ``600519.SH``; 前缀不认识返回 None。"""
    text = (full_code or "").strip().lower()
    if len(text) != 8:
        return None
    suffix = {"sh": "SH", "sz": "SZ", "bj": "BJ"}.get(text[:2])
    code = text[2:]
    if suffix is None or not code.isdigit():
        return None
    return f"{code}.{suffix}"