"""数据页行数统计: 日K / 日K增强 必须报真实行数, 不能写死 0。

背景 (2026-11-12): 页面顶部显示「日K 0 行」、行情表 日K / 日K·增强 的行数列
长期是 0 —— 后端两个聚合器把 rows 硬编码成 0 (当时为躲开一次全表扫描),
看着像数据丢了。count(*) 只读 parquet footer 不读数据列, 不该省。
"""
from __future__ import annotations

from datetime import date

import polars as pl

from app.api import data as data_api
from app.data_providers.repository import DataStore, KlineRepository

DAY = date(2026, 7, 15)


def _frame(n: int = 3) -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": [f"{i:06d}.SZ" for i in range(n)],
        "date": [DAY] * n,
        "open": [10.0] * n,
        "high": [10.0] * n,
        "low": [10.0] * n,
        "close": [10.0] * n,
        "volume": [100.0] * n,
        "amount": [1000.0] * n,
    })


def test_daily_aggregate_reports_real_row_count(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    repo.append_daily(_frame(3))
    repo.rebuild_views()  # 空目录启动时视图没挂上, 落盘后重挂

    stats = data_api._safe_aggregate_daily(repo)

    assert stats is not None
    assert stats["rows"] == 3, "日K 行数不能写死 0"
    assert stats["trading_days"] == 1


def test_enriched_aggregate_reports_real_row_count(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    repo.append_enriched(_frame(2))
    repo.rebuild_views()

    stats = data_api._safe_aggregate_enriched(repo)

    assert stats is not None
    assert stats["rows"] == 2, "日K增强 行数不能写死 0"
    assert stats["trading_days"] == 1

def test_minute_aggregate_carries_source_latest(tmp_path, monkeypatch):
    """分钟行要带上游定稿日期: 参考日不能是日K最新日 (分钟盘后入库)。"""
    part = tmp_path / "kline_minute" / "date=2026-12-07"
    part.mkdir(parents=True)
    pl.DataFrame({"symbol": ["000001.SZ", "600000.SH"]}).write_parquet(part / "part.parquet")
    monkeypatch.setattr(data_api, "_minute_source_latest", lambda: "2026-12-07")

    stats = data_api._safe_aggregate_minute(KlineRepository(DataStore(tmp_path)))

    assert stats is not None
    assert stats["latest_date"] == "2026-12-07"
    assert stats["source_latest"] == "2026-12-07"


def test_minute_source_latest_reads_provider_index(monkeypatch):
    from app.data_providers import custom as custom_sources

    seen: list[tuple[str, float | None]] = []

    class _Provider:
        def available_dates(self, dataset, timeout=None):
            seen.append((dataset, timeout))
            return {"2026-12-04", "2026-12-07"}

    monkeypatch.setattr(custom_sources, "get_provider", lambda _n: _Provider())
    assert data_api._minute_source_latest() == "2026-12-07"
    assert seen == [("minute", 3.0)], "状态页必须给短超时, 不能等中心 120s"


def test_minute_source_latest_none_when_unavailable(monkeypatch):
    from app.data_providers import custom as custom_sources

    def _raise(_name):
        raise ValueError("provider not configured")

    monkeypatch.setattr(custom_sources, "get_provider", _raise)
    assert data_api._minute_source_latest() is None


def test_etf_daily_aggregate_carries_source_latest(tmp_path, monkeypatch):
    """ETF 日K 盘后定稿: 上游日期要单独给, 参考日不能是股票日K的盘中最新日。"""
    part = tmp_path / "kline_etf_daily" / "date=2026-12-16"
    part.mkdir(parents=True)
    pl.DataFrame({
        "symbol": ["510300.SH"], "date": [date(2026, 12, 16)],
    }).write_parquet(part / "part.parquet")
    monkeypatch.setattr(data_api, "_etf_daily_source_latest", lambda: "2026-12-16")

    stats = data_api._safe_aggregate_etf_daily(KlineRepository(DataStore(tmp_path)))

    assert stats is not None
    assert stats["latest_date"] == "2026-12-16"
    assert stats["source_latest"] == "2026-12-16"


def test_etf_daily_source_latest_reads_provider_index(monkeypatch):
    from app.data_providers import custom as custom_sources

    seen: list[tuple[str, float | None]] = []

    class _Provider:
        def available_dates(self, dataset, timeout=None):
            seen.append((dataset, timeout))
            return {"2026-12-15", "2026-12-16"}

    monkeypatch.setattr(custom_sources, "get_provider", lambda _n: _Provider())
    assert data_api._etf_daily_source_latest() == "2026-12-16"
    assert seen == [("daily_etf", 3.0)], "状态页必须给短超时, 不能等中心 120s"


def test_etf_daily_source_latest_none_when_unavailable(monkeypatch):
    from app.data_providers import custom as custom_sources

    def _raise(_name):
        raise ValueError("provider not configured")

    monkeypatch.setattr(custom_sources, "get_provider", _raise)
    assert data_api._etf_daily_source_latest() is None
