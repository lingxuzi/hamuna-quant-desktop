"""同步完只比指纹: 本地副本与上游同一份就不用再读本地数据做完整性检查。"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from app.services import data_integrity as di
from app.services import partition_digests as pd


def test_record_and_load_roundtrip(tmp_path: Path) -> None:
    pd.record(tmp_path, "daily", "2026-08-21", "a" * 64)

    assert pd.recorded(tmp_path, "daily") == {"2026-08-21": "a" * 64}
    assert pd.recorded(tmp_path, "minute") == {}


def test_record_ignores_empty_input(tmp_path: Path) -> None:
    pd.record(tmp_path, "daily", "2026-08-21", "")
    pd.record(tmp_path, "", "2026-08-21", "b" * 64)

    assert pd.recorded(tmp_path, "daily") == {}


def test_recorded_survives_a_corrupt_file(tmp_path: Path) -> None:
    path = pd._dir(tmp_path) / "daily.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")

    assert pd.recorded(tmp_path, "daily") == {}


def _write_partition(root: Path, table: str, day: date) -> None:
    import polars as pl

    part = root / table / f"date={day.isoformat()}"
    part.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": ["600001.SH"],
        "date": [day],
        "open": [10.0], "high": [10.1], "low": [9.9], "close": [10.0],
        "volume": [100.0], "amount": [1000.0],
    }).write_parquet(part / "part.parquet")


def test_scan_skips_local_read_when_upstream_unchanged(tmp_path: Path, monkeypatch) -> None:
    """上游没变 → 判定完好, 不再逐分区读本地数据。"""
    root = tmp_path / "data"
    day = date(2026, 8, 21)
    _write_partition(root, "kline_daily", day)
    pd.record(root, "daily", day.isoformat(), "c" * 64)

    class _Provider:
        def partition_digests(self, dataset, *, timeout=None):
            assert dataset == "daily"
            return {day.isoformat(): "c" * 64}

    from app.data_providers import custom as custom_sources

    monkeypatch.setattr(custom_sources, "is_custom_provider", lambda name: name == "center")
    monkeypatch.setattr(custom_sources, "get_provider", lambda name: _Provider())

    def _boom(*args, **kwargs):
        raise AssertionError("上游指纹一致时不该再读本地分区")

    monkeypatch.setattr(di, "inspect_daily_partition", _boom)

    issues = di.scan_recent_integrity(root, today=date(2026, 8, 24), lookback_days=7)

    assert issues == []


def test_scan_falls_back_to_local_read_when_upstream_changed(tmp_path: Path, monkeypatch) -> None:
    """上游变了 → 判不了 → 回落本地读校验 (而不是默默放过)。"""
    root = tmp_path / "data"
    day = date(2026, 8, 21)
    _write_partition(root, "kline_daily", day)
    pd.record(root, "daily", day.isoformat(), "c" * 64)

    class _Provider:
        def partition_digests(self, dataset, *, timeout=None):
            return {day.isoformat(): "d" * 64}   # 上游已改写

    from app.data_providers import custom as custom_sources

    monkeypatch.setattr(custom_sources, "is_custom_provider", lambda name: name == "center")
    monkeypatch.setattr(custom_sources, "get_provider", lambda name: _Provider())

    called: list[date] = []

    def _spy(data_dir, table, d, **kwargs):
        called.append(d)
        return None

    monkeypatch.setattr(di, "inspect_daily_partition", _spy)

    di.scan_recent_integrity(root, today=date(2026, 8, 24), lookback_days=7)

    assert called, "上游变了就必须回落到本地读校验"
