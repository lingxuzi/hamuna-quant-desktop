"""数据页统计的磁盘快照: 签名判定 + 读写往返。"""
from __future__ import annotations

import os
import time
from pathlib import Path

from app.services import status_snapshot


def _make(data_dir: Path, table_dir: str, days: list[str]) -> Path:
    root = data_dir / table_dir
    root.mkdir(parents=True, exist_ok=True)
    for d in days:
        part = root / f"date={d}"
        part.mkdir(parents=True, exist_ok=True)
        (part / "part.parquet").write_bytes(b"x")
    return root


def test_roundtrip_reuses_value_when_signature_matches(tmp_path: Path) -> None:
    _make(tmp_path, "kline_daily", ["2026-12-01", "2026-12-02"])
    status_snapshot.remember(tmp_path, "daily", {"rows": 10})

    assert status_snapshot.usable(tmp_path, {"daily"}) == {"daily": {"rows": 10}}


def test_new_partition_invalidates(tmp_path: Path) -> None:
    _make(tmp_path, "kline_daily", ["2026-12-01"])
    status_snapshot.remember(tmp_path, "daily", {"rows": 10})

    _make(tmp_path, "kline_daily", ["2026-12-02"])

    assert status_snapshot.usable(tmp_path, {"daily"}) == {}


def test_rewritten_latest_partition_invalidates(tmp_path: Path) -> None:
    root = _make(tmp_path, "kline_daily", ["2026-12-01"])
    status_snapshot.remember(tmp_path, "daily", {"rows": 10})

    # 盘中实时合并会重写当天分区而不改分区集合 —— 靠 mtime 抓出来
    part = root / "date=2026-12-01" / "part.parquet"
    future = time.time() + 60
    os.utime(part, (future, future))

    assert status_snapshot.usable(tmp_path, {"daily"}) == {}


def test_unknown_table_is_never_persisted(tmp_path: Path) -> None:
    status_snapshot.remember(tmp_path, "financials", {"rows": 1})

    assert status_snapshot.usable(tmp_path, {"financials"}) == {}


def test_empty_value_is_a_valid_result(tmp_path: Path) -> None:
    # None = 这张表不存在/为空, 也是有效结论 —— 不应每次重启都重算
    _make(tmp_path, "kline_daily", [])
    status_snapshot.remember(tmp_path, "daily", None)

    assert status_snapshot.usable(tmp_path, {"daily"}) == {"daily": None}
