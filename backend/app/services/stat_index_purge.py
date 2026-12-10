"""一次性清理: 把 880 统计量从已落盘的指数数据与完整性状态中剔除。

为什么需要: 中心 ingest 早已不再收录这 10 只统计量 (涨跌家数/停板家数, 见
``data_providers.stat_indices``), 但客户端历史版本把它们同步进了
``kline_index_daily`` / ``kline_index_enriched`` 和维表, 且自检把它们登记进
``daily_integrity_state.json``。维表落盘已改成剔除 (新数据不再进来), 但
**已写进分区的历史行不会自己消失** —— merge-upsert 只增不删 —— 只能显式删一次。

删除范围严格限定在这 10 个 symbol:
  1. ``instruments_index`` 维表行 (让它们彻底不在指数池);
  2. 日期分区里这些 symbol 的日K/enriched 行 (整只删除, 与中心 ``purge`` 同口径);
  3. ``daily_integrity_state`` 里针对它们的异常记录 (否则自检会一直提示)。

幂等且廉价: 先看维表和 daily 分区里还有没有这些 symbol, 一个都没有就直接返回。
不是在启动时无条件扫全历史。
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path

import polars as pl

from app.data_providers.stat_indices import STAT_INDEX_SYMBOLS

logger = logging.getLogger(__name__)

_DAILY_TABLE = "kline_index_daily"
_ENRICHED_TABLE = "kline_index_enriched"
# 「已确认无残留」标记: 见 _write_clean_marker
_CLEAN_MARKER = ".stat_index_purged"


def _purge_partitions(root: Path, table: str, targets: set[str]) -> int:
    """删掉 ``<root>/<table>/date=*/part.parquet`` 里 targets 的行; 返回删掉的行数。

    与中心 purge 同语义: 某分区只剩这些 symbol 时整目录删掉, 否则原子重写。
    """
    from app.services.fs_utils import atomic_write_parquet

    base = root / table
    if not base.is_dir():
        return 0
    removed_total = 0
    for part in sorted(base.glob("date=*")):
        files = sorted(part.glob("*.parquet"))
        if not files:
            continue
        try:
            src = (pl.read_parquet(files[0]) if len(files) == 1
                   else pl.concat([pl.read_parquet(f) for f in files], how="diagonal_relaxed"))
        except Exception as exc:  # noqa: BLE001 — 单分区损坏跳过, 不阻断其余
            logger.warning("%s %s 读取失败, 跳过清理: %s", table, part.name, exc)
            continue
        if "symbol" not in src.columns:
            continue
        mask = src["symbol"].cast(pl.String).is_in(list(targets))
        removed = int(mask.sum())
        if not removed:
            continue
        kept = src.filter(~mask)
        if kept.is_empty():
            import shutil

            shutil.rmtree(part, ignore_errors=True)
        else:
            atomic_write_parquet(kept, part / "part.parquet")
            for f in files:
                if f.name != "part.parquet":
                    f.unlink(missing_ok=True)
        removed_total += removed
    return removed_total


def _clean_state(root: Path, symbols: list[str]) -> int:
    """删掉 daily_integrity_state 里这些 symbol 的记录; 返回删掉的条数。"""
    from app.services import daily_health

    old = daily_health.snapshot(root)
    kept = [e for e in old["entries"] if e.get("symbol") not in symbols]
    removed = len(old["entries"]) - len(kept)
    if removed:
        daily_health._save(root, old, kept)  # noqa: SLF001 — 与 record_scan 共用同一锁/写入口
    return removed


def _has_targets(root: Path, table: str, targets: set[str]) -> bool:
    """分区里是否还残留这些 symbol。

    启动期每次都要判断。逐分区 ``read_parquet`` 全列在 10 年指数数据上是
    4862 次文件读 (本机实测 ~5s, Windows 杀软/机械盘下更久) —— 这正是
    「有数据后桌面窗口很久才出来」的一项固定开销。DuckDB 只读 symbol 一列
    并做谓词下推, 一次扫描即可; 没有残留时整段清理直接跳过。
    """
    base = root / table
    if not base.is_dir() or not any(base.glob("date=*/part.parquet")):
        return False
    import duckdb

    con = duckdb.connect()
    try:
        marks = ",".join("?" * len(targets))
        # 路径拼进 SQL: data_dir 由用户决定, 单引号转义防注入
        pattern = str(base).replace("'", "''")
        hit = con.execute(
            f"SELECT 1 FROM read_parquet('{pattern}/**/*.parquet', union_by_name=true) "
            f"WHERE CAST(symbol AS VARCHAR) IN ({marks}) LIMIT 1",
            sorted(targets),
        ).fetchone()
        return hit is not None
    except Exception as exc:  # noqa: BLE001 — 查不出来就按「有残留」处理, 不漏清
        logger.warning("%s 残留检查失败, 退回逐分区清理: %s", table, exc)
        return True
    finally:
        con.close()


def purge_stat_indices(data_dir: Path) -> dict[str, int]:
    """幂等清理; 返回 ``{"instruments", "daily", "enriched", "state"}`` 各项删除量。"""
    root = Path(data_dir)
    targets = set(STAT_INDEX_SYMBOLS)
    out = {"instruments": 0, "daily": 0, "enriched": 0, "state": 0}
    # 已确认干净过 → 跳过那两次全量扫描 (~2s)
    if (root / _CLEAN_MARKER).exists():
        return out

    # 维表: 读出来先看有没有, 没有就跳过全部 (常见情况, 零成本)。
    inst_path = root / "instruments_index" / "instruments_index.parquet"
    if inst_path.exists():
        try:
            inst = pl.read_parquet(inst_path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("instruments_index 读取失败, 跳过存量清理: %s", exc)
            return out
        if "symbol" in inst.columns:
            hit = inst.filter(pl.col("symbol").cast(pl.String).is_in(list(targets)))
            if not hit.is_empty():
                from app.services.fs_utils import atomic_write_parquet

                out["instruments"] = hit.height
                atomic_write_parquet(
                    inst.filter(~pl.col("symbol").cast(pl.String).is_in(list(targets))),
                    inst_path,
                )

    # 分区清理先做一次廉价残留检查: 已经清干净的机器 (绝大多数) 一次扫描就返回,
    # 不再逐个分区读全列。
    for key, table in (("daily", _DAILY_TABLE), ("enriched", _ENRICHED_TABLE)):
        if _has_targets(root, table, targets):
            out[key] = _purge_partitions(root, table, targets)
    if any(out.values()):
        out["state"] = _clean_state(root, sorted(targets))
        logger.info("存量统计量清理完成: %s", out)
    _write_clean_marker(root)
    return out


def _write_clean_marker(root: Path) -> None:
    """记下「已确认无残留」, 下次启动直接跳过那两次全量扫描。

    残留检查要 glob 指数的两张分区表 (各 ~2400 个 parquet), 实测 ~2s ——
    而这份数据只可能来自历史版本, 新 ingest 已在维表落盘时剔除 (见模块头),
    所以确认干净一次之后就不必每次启动再付这两秒。真要恢复老数据目录, 连
    标记一起恢复即可 —— 那种情况下删掉这个标记文件就会重新清理。
    """
    marker = root / _CLEAN_MARKER
    try:
        marker.write_text(datetime.now(UTC).isoformat(timespec="seconds"), encoding="utf-8")
    except OSError as exc:
        logger.debug("写清理标记失败 (下次启动会重扫): %s", exc)


__all__ = ["purge_stat_indices"]
