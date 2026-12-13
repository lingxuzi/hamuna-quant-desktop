from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import polars as pl

from app.services import screener as screener_module
from app.services.screener import ScreenerService


class _Repo:
    def __init__(self, data_dir, *, warming: bool):
        self.store = SimpleNamespace(data_dir=data_dir)
        self.enriched_warming = warming
        self.latest_cache_reads = 0
        self.frame = pl.DataFrame({"symbol": ["000001.SZ"], "close": [10.0]})
        self.frame_date = date(2026, 12, 11)

    def enriched_latest_date(self):
        return None

    def get_enriched_latest_asset(self, asset_type):
        self.latest_cache_reads += 1
        if self.enriched_warming:
            return pl.DataFrame(), None
        return self.frame, self.frame_date

    def get_instruments_asset(self, asset_type):
        return pl.DataFrame()

    def execute_one(self, *_args, **_kwargs):
        raise AssertionError("目录回退可用时不应再走 DuckDB 全表扫描")


def test_load_enriched_for_date_waits_for_background_warmup(monkeypatch, tmp_path):
    repo = _Repo(tmp_path, warming=True)
    svc = ScreenerService(repo, asset_type="stock")
    monkeypatch.setattr(svc, "_assert_integrity", lambda *_a, **_k: None)
    monkeypatch.setattr(
        screener_module.time, "sleep",
        lambda _seconds: setattr(repo, "enriched_warming", False),
    )

    frame = svc._load_enriched_for_date(repo.frame_date)

    assert frame.height == 1
    # 预热结束后命中 repo 缓存, 而不是自己再算一遍全市场指标
    assert repo.latest_cache_reads == 1


def test_latest_date_falls_back_to_partition_dirs_without_duckdb(tmp_path):
    enriched = tmp_path / "kline_daily_enriched"
    for name in ("date=2026-12-11", "date=2026-12-13", "date=bad"):
        (enriched / name).mkdir(parents=True)
    repo = _Repo(tmp_path, warming=False)
    svc = ScreenerService(repo, asset_type="stock")

    # 2026-12-13 是周日残留分区, 必须与 DuckDB 回退同口径排除
    assert svc.latest_date() == date(2026, 12, 11)
