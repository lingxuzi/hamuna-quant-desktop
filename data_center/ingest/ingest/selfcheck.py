"""列契约自检 —— 启动前/CI 里跑, 断言 ingest 写出的 parquet 与现状一致。

跑: ``uv run python -m ingest --data ../data --selfcheck``

三个层次:
  1. **schema**: 列名 + dtype 逐列等于 ``contract.py``;
  2. **非空**: 关键列的空值率必须为 0 (volume/amount/date/symbol);
  3. **单调性**: date/datetime 分区名与列值一致 (分区写错日 = 整天错位)。

★ 这不是「顺便检查」, 它是「数据与现状一致」的落地断言。任何一条失败都
必须在合并前修掉, 不能靠眼睛看。
"""

from __future__ import annotations

import sys
from pathlib import Path

import polars as pl

from ingest import contract

# 关键列: 空值率必须 0。volume 可以为 0 (停牌日被过滤后一般没有, 但整手可能取整到 0),
# 所以这里只要求「不为 null」, 不要求 > 0。
NON_NULL = {
    "kline_daily": ["symbol", "date", "open", "high", "low", "close", "volume", "amount"],
    "kline_index_daily": ["symbol", "date", "close", "volume"],
    "kline_etf_daily": ["symbol", "date", "close", "volume"],
    "kline_minute": ["symbol", "datetime", "close", "volume"],
    "adj_factor": ["symbol", "trade_date", "ex_factor"],
    "adj_factor_etf": ["symbol", "trade_date", "ex_factor"],
    "depth5": ["symbol", "status", "fetched_at"],
    "instruments": ["symbol", "name", "code", "type"],
    "instruments_index": ["symbol", "code"],
    "instruments_etf": ["symbol", "code"],
}

SINGLE_FILE = {
    "instruments": ("instruments", "instruments.parquet"),
    "instruments_index": ("instruments_index", "instruments_index.parquet"),
    "instruments_etf": ("instruments_etf", "instruments_etf.parquet"),
    "adj_factor": ("adj_factor", "all.parquet"),
    "adj_factor_etf": ("adj_factor_etf", "all.parquet"),
}


class _Result:
    def __init__(self) -> None:
        self.failures: list[str] = []
        self.checked = 0

    def ok(self) -> bool:
        return not self.failures

    def fail(self, msg: str) -> None:
        self.failures.append(msg)


# 客户端历史路径 (eltdx 时代) 留下的列 / 类型差: ingest 目标契约与它们不同,
# 但两者 Go 端都能读、下游口径一致, 不阻塞「并行期」。它们不是错误, 是待收敛项:
#   - quote_ts: 客户端实时 flush 写进 kline_daily 的列, ingest 不写。
#   - limit_up / limit_down: 历史 instruments 里的全 null 死列, ingest 不写。
#   - volume: 历史 index/etf daily 有 Float64 分区 (值全是整数); ingest 统一 Int64。
LEGACY_EXTRA_COLS = {"quote_ts", "limit_up", "limit_down"}
LEGACY_DTYPES: dict[str, dict[str, pl.DataType]] = {
    "kline_index_daily": {"volume": pl.Float64},
    "kline_etf_daily": {"volume": pl.Float64},
}


def _check_schema(path: Path, table: str, r: _Result) -> bool:
    expected = contract.SCHEMAS[table]
    try:
        actual = pl.read_parquet_schema(path)
    except Exception as e:  # noqa: BLE001
        r.fail(f"{table}: {path.name} 无法读取 schema: {e}")
        return False
    missing = set(expected) - set(actual)
    extra = set(actual) - set(expected) - LEGACY_EXTRA_COLS
    if missing:
        r.fail(f"{table}: 缺列 {sorted(missing)}")
    if extra:
        r.fail(f"{table}: 多出契约外列 {sorted(extra)}")
    legacy = LEGACY_DTYPES.get(table, {})
    for col, dtype in expected.items():
        if col in actual and actual[col] != dtype:
            # 历史遗留的等价类型 (如 float volume 值全是整数) 放行。
            if legacy.get(col) == actual[col]:
                continue
            r.fail(f"{table}.{col}: 期望 {dtype}, 实际 {actual[col]}")
    return not missing and not extra


def _check_nulls(df: pl.DataFrame, table: str, r: _Result) -> None:
    for col in NON_NULL.get(table, []):
        if col not in df.columns:
            continue
        n = df[col].null_count()
        if n:
            r.fail(f"{table}.{col}: {n}/{df.height} 行为 null (契约要求非空)")


def _check_partition_date(path: Path, df: pl.DataFrame, table: str, r: _Result) -> None:
    """分区目录名 date=YYYY-MM-DD 必须与列里的日期一致。"""
    part = path.parent.name
    if not part.startswith("date="):
        return
    want = part.removeprefix("date=")
    col = "date" if "date" in df.columns else ("datetime" if "datetime" in df.columns else None)
    if col is None:
        return
    series = df[col]
    if series.dtype == pl.Date:
        actual = {d.isoformat() for d in series.unique().to_list() if d is not None}
    else:
        actual = {d.date().isoformat() for d in series.unique().to_list() if d is not None}
    if actual and actual != {want}:
        r.fail(f"{table}: 分区 {want} 里出现了 {sorted(actual)[:3]} 的日期 (分区错位)")


def _check_one(path: Path, table: str, r: _Result) -> None:
    r.checked += 1
    if not _check_schema(path, table, r):
        return
    try:
        df = pl.read_parquet(path)
    except Exception as e:  # noqa: BLE001
        r.fail(f"{table}: {path} 读取失败: {e}")
        return
    _check_nulls(df, table, r)
    _check_partition_date(path, df, table, r)


def run(data_dir: Path) -> bool:
    r = _Result()
    for table, schema in contract.SCHEMAS.items():
        if table in SINGLE_FILE:
            d, fn = SINGLE_FILE[table]
            path = data_dir / d / fn
            if path.exists():
                _check_one(path, table, r)
            continue
        paths = sorted((data_dir / table).glob("date=*/part.parquet"))
        if not paths:
            continue
        # 只查最新 5 个分区 + 最老 1 个: 全量查 1160 个分区要 1 分钟, 抽样够用
        for p in paths[-5:]:
            _check_one(p, table, r)
        _check_one(paths[0], table, r)

    # 正式分区目录里不许出现多个 part 文件 (碎片 = 视图注册变慢)
    for table in contract.SCHEMAS:
        if table in SINGLE_FILE:
            continue
        for day_dir in (data_dir / table).glob("date=*"):
            files = list(day_dir.glob("*.parquet"))
            if len(files) > 1:
                r.fail(f"{table}/{day_dir.name}: 有 {len(files)} 个 parquet (必须 1 个)")

    if r.ok():
        print(f"[selfcheck] OK: {r.checked} 个文件/分区通过契约断言")
        return True
    print(f"[selfcheck] FAIL: {len(r.failures)} 条", file=sys.stderr)
    for msg in r.failures[:40]:
        print(f"  - {msg}", file=sys.stderr)
    if len(r.failures) > 40:
        print(f"  ... 还有 {len(r.failures) - 40} 条", file=sys.stderr)
    return False