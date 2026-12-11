"""启动自检只比校验值 (云端 sha256 / 本地记录 / 上次校验指纹), 不读本地数据。"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest

from app.services import data_integrity as di
from app.services import partition_digests


def _part(data_dir: Path, day: str, payload: bytes = b"x") -> Path:
    part = data_dir / "kline_daily" / f"date={day}"
    part.mkdir(parents=True, exist_ok=True)
    (part / "part.parquet").write_bytes(payload)
    return part


@pytest.fixture()
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    today = date(2026, 12, 9)
    _part(tmp_path, "2026-12-08")
    _part(tmp_path, "2026-12-09")
    monkeypatch.setattr(partition_digests, "recorded", lambda *a, **k: {})
    return tmp_path, today, monkeypatch


def _upsert(data_dir: Path, dataset: str, mapping: dict[str, str], monkeypatch) -> None:
    monkeypatch.setattr(
        di, "_upstream_digests", lambda d, table, cache, m=mapping: dict(m)
    )


def test_all_digests_match_means_clean(setup) -> None:
    data_dir, today, mp = setup
    mp.setattr(
        partition_digests, "recorded", lambda *a, **k: {"2026-12-08": "aaa", "2026-12-09": "bbb"}
    )
    _upsert(data_dir, "daily", {"2026-12-08": "aaa", "2026-12-09": "bbb"}, mp)

    issues = di.checksum_boot_issues(data_dir, tables=["kline_daily"], today=today)

    assert issues == []


def test_cloud_has_a_day_local_lacks(setup) -> None:
    data_dir, today, mp = setup
    # 本地从 12-05 开始有数据, 云端多出 12-06 —— 窗口内缺一天, 要补
    _part(data_dir, "2026-12-05")
    mp.setattr(partition_digests, "recorded", lambda *a, **k: {"2026-12-05": "e"})
    _upsert(
        data_dir, "daily",
        {"2026-12-05": "e", "2026-12-06": "f", "2026-12-08": "aaa", "2026-12-09": "bbb"},
        mp,
    )

    issues = di.checksum_boot_issues(data_dir, tables=["kline_daily"], today=today)

    assert issues is not None
    missing = [i for i in issues if i.kind == "missing"]
    assert [i.day.isoformat() for i in missing] == ["2026-12-06"]


def test_digest_mismatch_is_reported(setup) -> None:
    data_dir, today, mp = setup
    mp.setattr(partition_digests, "recorded", lambda *a, **k: {"2026-12-08": "old"})
    _upsert(data_dir, "daily", {"2026-12-08": "new"}, mp)

    issues = di.checksum_boot_issues(data_dir, tables=["kline_daily"], today=today)

    assert issues is not None
    assert [(i.day.isoformat(), i.kind) for i in issues] == [("2026-12-08", "checksum")]


def test_unrecorded_days_are_not_guessed(setup) -> None:
    # 没记录过下载校验值 = 无法证明坏, 不据此创建修复任务
    data_dir, today, mp = setup
    mp.setattr(partition_digests, "recorded", lambda *a, **k: {})
    _upsert(data_dir, "daily", {"2026-12-08": "whatever"}, mp)

    issues = di.checksum_boot_issues(data_dir, tables=["kline_daily"], today=today)

    assert issues == []


def test_offline_uses_last_verification_fingerprints(setup) -> None:
    data_dir, today, mp = setup
    _upsert(data_dir, "daily", {}, mp)
    key = "kline_daily/2026-12-08"
    fp = di.partition_fingerprint(data_dir / "kline_daily" / "date=2026-12-08")
    assert fp
    di.save_fingerprints(data_dir, {key: {"quick": fp}})

    issues = di.checksum_boot_issues(data_dir, tables=["kline_daily"], today=today)

    # 有指纹可证明「自上次校验没动过」→ 已判定, 无问题
    assert issues == []


def test_offline_without_cache_is_undecidable(setup) -> None:
    data_dir, today, mp = setup
    _upsert(data_dir, "daily", {}, mp)

    issues = di.checksum_boot_issues(data_dir, tables=["kline_daily"], today=today)

    assert issues is None


def test_missing_partition_outside_window_is_ignored(setup) -> None:
    data_dir, today, mp = setup
    _upsert(data_dir, "daily", {"2026-01-05": "aaa"}, mp)
    mp.setattr(partition_digests, "recorded", lambda *a, **k: {})

    issues = di.checksum_boot_issues(data_dir, tables=["kline_daily"], today=today)

    assert issues == []


def test_stale_table_without_recent_activity_is_skipped(setup, monkeypatch) -> None:
    data_dir, today, mp = setup
    old = data_dir / "kline_daily" / f"date={(today - timedelta(days=400)).isoformat()}"
    old.mkdir(parents=True, exist_ok=True)
    (old / "part.parquet").write_bytes(b"x")
    for p in data_dir.joinpath("kline_daily").glob("date=2026-12-0*"):
        for f in p.iterdir():
            f.unlink()
        p.rmdir()
    _upsert(data_dir, "daily", {}, mp)

    issues = di.checksum_boot_issues(data_dir, tables=["kline_daily"], today=today)

    assert issues is None
