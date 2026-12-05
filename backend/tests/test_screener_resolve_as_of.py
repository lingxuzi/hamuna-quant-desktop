"""日期吸附: 请求非交易日 (周末/节假日) 时读 ≤ 目标日的最近交易日。

背景: 前端日期控件按自然日选, 周末和节假日都能点。enriched 只有交易日分区,
不吸附会读到空表 → 看板/选股全零且 HTTP 200, 用户看到「切换日期没有数据」。
"""
from __future__ import annotations

import types
from datetime import date

import polars as pl

from app.services.market_overview_builder import build_market_overview
from app.services.screener import resolve_as_of


def _mk_partitions(data_dir, days):
    for ds in days:
        (data_dir / "kline_daily" / f"date={ds}").mkdir(parents=True)
        p = data_dir / "kline_daily_enriched" / f"date={ds}"
        p.mkdir(parents=True)
        pl.DataFrame({
            "symbol": ["600000.SH"],
            "name": ["浦发银行"],
            "close": [10.0],
            "change_pct": [0.01],
            "volume": [1000.0],
            "amount": [1e7],
        }).write_parquet(p / "part.parquet")


def test_resolve_as_of_weekend_falls_back_to_friday(tmp_path):
    _mk_partitions(tmp_path, ["2026-12-03", "2026-12-04"])
    # 2026-12-05 是周六
    assert resolve_as_of(tmp_path, date(2026, 12, 5)) == date(2026, 12, 4)


def test_resolve_as_of_trading_day_unchanged(tmp_path):
    _mk_partitions(tmp_path, ["2026-12-03", "2026-12-04"])
    assert resolve_as_of(tmp_path, date(2026, 12, 4)) == date(2026, 12, 4)


def test_resolve_as_of_before_earliest_returns_target(tmp_path):
    _mk_partitions(tmp_path, ["2026-12-04"])
    # 早于全部本地分区 → 原样返回 (由调用方走空数据路径)
    assert resolve_as_of(tmp_path, date(2020, 1, 1)) == date(2020, 1, 1)


def test_resolve_as_of_none_passthrough(tmp_path):
    _mk_partitions(tmp_path, ["2026-12-04"])
    assert resolve_as_of(tmp_path, None) is None


def test_overview_on_weekend_returns_previous_trading_day(tmp_path, monkeypatch):
    """看板: 请求周六 → 装配用周五的数据, as_of 字段也是周五。"""
    _mk_partitions(tmp_path, ["2026-12-03", "2026-12-04"])
    repo = types.SimpleNamespace(
        store=types.SimpleNamespace(data_dir=tmp_path),
        execute_all=lambda *a, **k: [],
    )
    seen: list[date] = []

    def load(self, target_date):
        seen.append(target_date)
        return pl.DataFrame({
            "symbol": ["600000.SH"], "name": ["浦发银行"], "close": [10.0],
            "change_pct": [0.01], "volume": [1000.0], "amount": [1e7],
        })

    monkeypatch.setattr(
        "app.services.screener.ScreenerService._assert_integrity", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "app.services.screener.ScreenerService._load_enriched_for_date", load
    )

    out = build_market_overview(repo, as_of=date(2026, 12, 5))
    assert seen == [date(2026, 12, 4)]
    assert out["as_of"] == "2026-12-04"
    assert out["breadth"]["total"] == 1
