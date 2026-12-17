"""财务因子点时接入测试: 公告日门控 / 无数据 null 安全 / 双路径一致 / 历史累积同步。"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import numpy as np
import polars as pl

from app.backtest.fundamentals import (
    FUNDAMENTAL_FACTOR_NAMES,
    attach_fundamental_factors,
    build_fundamental_matrices,
    load_fundamental_snapshot,
)
from app.backtest.matrix import build_market_data_matrix


def _snapshot_frame(rows: list[dict]) -> pl.DataFrame:
    frame = pl.DataFrame({
        "period_end": ["2026-03-31"] * len(rows),
        "symbol": [r["symbol"] for r in rows],
        "announce_date": [r["announce"] for r in rows],
        "roe": [r.get("roe", 10.0) for r in rows],
        "bps": [r.get("bps", 5.0) for r in rows],
        "revenue_yoy": [r.get("revenue_yoy", 8.0) for r in rows],
    })
    return (
        frame.with_columns(
            pl.col("announce_date").str.slice(0, 10).str.to_date().alias("_announce")
        )
        .sort(["symbol", "_announce"])
    )


def _daily_panel(start: date, days: int, symbols: tuple[str, ...]) -> pl.DataFrame:
    rows = []
    for offset in range(days):
        for symbol in symbols:
            rows.append({
                "symbol": symbol,
                "date": start + timedelta(days=offset),
                "open": 10.0,
                "high": 10.5,
                "low": 9.5,
                "close": 10.0 + offset * 0.1,
                "volume": 1000.0,
            })
    return pl.DataFrame(rows).sort(["symbol", "date"])


def test_attach_gates_on_announce_date_strictly():
    panel = _daily_panel(date(2026, 4, 1), 10, ("600000.SH", "000001.SZ"))
    snapshot = _snapshot_frame([
        # 公告日 4-5: 4-5 当天不可用, 4-6 起 roe=20
        {"symbol": "600000.SH", "announce": "2026-04-05", "roe": 20.0, "bps": 4.0},
        # 无财务数据的标的
    ])
    attached = attach_fundamental_factors(panel, snapshot, ["roe_latest", "pb_latest"])

    values = attached.filter(pl.col("symbol") == "600000.SH").sort("date")
    roe = values["roe_latest"].to_list()
    assert roe[:5] == [None] * 5  # 4-1 ~ 4-5 均不可用 (含公告当日)
    assert roe[5:] == [20.0] * 5  # 4-6 起生效

    # 无财务数据标的全 null, 绝不填 0
    other = attached.filter(pl.col("symbol") == "000001.SZ")["roe_latest"]
    assert other.null_count() == other.len()

    # pb = close / bps, 公告前 null
    pb = values["pb_latest"].to_list()
    assert pb[:5] == [None] * 5
    close_6 = values.filter(pl.col("date") == date(2026, 4, 6))["close"].item()
    assert abs(pb[5] - close_6 / 4.0) < 1e-12


def test_attach_replaces_with_newer_announcement():
    panel = _daily_panel(date(2026, 4, 1), 20, ("600000.SH",))
    snapshot = _snapshot_frame([
        {"symbol": "600000.SH", "announce": "2026-04-05", "roe": 20.0},
        {"symbol": "600000.SH", "announce": "2026-04-15", "roe": 33.0},
    ])
    attached = attach_fundamental_factors(panel, snapshot, ["roe_latest"]).sort("date")
    roe = attached["roe_latest"].to_list()
    assert roe[4] is None            # 4-5 公告日
    assert roe[5] == 20.0            # 4-6 起 20.0
    assert roe[13] == 20.0           # 4-14
    assert roe[14] == 20.0           # 4-15 二次公告日: 新一期尚未生效, 仍保留上一期
    assert roe[15] == 33.0           # 4-16 起新公告生效


def test_attach_without_snapshot_keeps_null_columns():
    panel = _daily_panel(date(2026, 4, 1), 5, ("600000.SH",))
    attached = attach_fundamental_factors(panel, None, ["roe_latest", "pb_latest"])
    for name in ("roe_latest", "pb_latest"):
        assert name in attached.columns
        assert attached[name].null_count() == attached.height


def test_matrix_field_matches_polars_attach():
    panel = _daily_panel(date(2026, 4, 1), 12, ("600000.SH", "000001.SZ"))
    snapshot = _snapshot_frame([
        {"symbol": "600000.SH", "announce": "2026-04-05", "roe": 20.0, "bps": 4.0},
        {"symbol": "000001.SZ", "announce": "2026-04-08", "roe": -5.0, "bps": -1.0},
    ])
    attached = attach_fundamental_factors(panel, snapshot, ["roe_latest", "pb_latest"])
    market = build_market_data_matrix(panel)
    matrices = build_fundamental_matrices(market, snapshot, ["roe_latest", "pb_latest"])
    symbols = {s: i for i, s in enumerate(market.symbols)}
    dates = {str(d): t for t, d in enumerate(
        sorted({row["date"] for row in panel.iter_rows(named=True)})
    )}
    for name in ("roe_latest", "pb_latest"):
        matrix = matrices[name]
        for row in attached.iter_rows(named=True):
            expected = row[name]
            actual = matrix[dates[str(row["date"])], symbols[row["symbol"]]]
            if expected is None:
                assert np.isnan(actual), (name, row["date"], row["symbol"], actual)
            else:
                np.testing.assert_allclose(actual, expected, rtol=1e-6)


def test_matrix_field_matches_polars_attach_across_two_announcements():
    """换报告期时两条路径仍须一致: 新公告当日应保留上一期值(前向填充不断档)。"""
    panel = _daily_panel(date(2026, 4, 1), 20, ("600000.SH",))
    snapshot = _snapshot_frame([
        {"symbol": "600000.SH", "announce": "2026-04-05", "roe": 20.0},
        {"symbol": "600000.SH", "announce": "2026-04-15", "roe": 33.0},
    ])
    attached = attach_fundamental_factors(panel, snapshot, ["roe_latest"]).sort("date")
    market = build_market_data_matrix(panel)
    matrix = build_fundamental_matrices(market, snapshot, ["roe_latest"])["roe_latest"]
    column = market.symbols.index("600000.SH")
    for row_index, value in enumerate(attached["roe_latest"].to_list()):
        actual = matrix[row_index, column]
        if value is None:
            assert np.isnan(actual), (row_index, actual)
        else:
            np.testing.assert_allclose(actual, value, rtol=1e-6)


def test_matrix_field_clears_value_when_newer_report_lacks_metric():
    """新一期财报缺该指标时不得继续沿用上一期值, 否则同一行混用两期报告。

    矩阵路径逐列前向填充, 若跳过空值写入, 4-16 起 pb 已换到新期 bps=6,
    roe 却仍停在上一期的 20 —— polars 侧 join_asof 只认最新一期整行 (roe 为
    null), 两条路径给出不同的因子值。
    """
    panel = _daily_panel(date(2026, 4, 1), 20, ("600000.SH",))
    snapshot = _snapshot_frame([
        {"symbol": "600000.SH", "announce": "2026-04-05", "roe": 20.0, "bps": 4.0},
        {"symbol": "600000.SH", "announce": "2026-04-15", "roe": None, "bps": 6.0},
    ])
    attached = attach_fundamental_factors(panel, snapshot, ["roe_latest", "pb_latest"]).sort("date")
    market = build_market_data_matrix(panel)
    matrices = build_fundamental_matrices(market, snapshot, ["roe_latest", "pb_latest"])
    column = market.symbols.index("600000.SH")

    # polars 口径: 新公告生效 (4-16) 后 roe 无值, pb 走新一期 bps
    assert attached["roe_latest"].to_list()[15:] == [None] * 5
    assert all(value is not None for value in attached["pb_latest"].to_list()[15:])

    for name in ("roe_latest", "pb_latest"):
        for row_index, value in enumerate(attached[name].to_list()):
            actual = matrices[name][row_index, column]
            if value is None:
                assert np.isnan(actual), (name, row_index, actual)
            else:
                np.testing.assert_allclose(actual, value, rtol=1e-6)


def test_bps_nonpositive_gives_null_pb():
    panel = _daily_panel(date(2026, 4, 1), 8, ("000001.SZ",))
    snapshot = _snapshot_frame([
        {"symbol": "000001.SZ", "announce": "2026-04-02", "bps": -1.0},
    ])
    attached = attach_fundamental_factors(panel, snapshot, ["pb_latest"])
    assert attached["pb_latest"].null_count() == attached.height


def test_load_snapshot_from_missing_dir_returns_none(tmp_path: Path):
    assert load_fundamental_snapshot(tmp_path) is None
    assert load_fundamental_snapshot(None) is None


def test_snapshot_requires_announce_date(tmp_path: Path):
    out = tmp_path / "financials" / "metrics"
    out.mkdir(parents=True)
    pl.DataFrame({
        "symbol": ["600000.SH"],
        "announce_date": [None],
        "roe": [10.0],
        "gross_margin": [30.0],
        "net_margin": [5.0],
        "revenue_yoy": [8.0],
        "net_income_yoy": [6.0],
        "debt_to_asset_ratio": [40.0],
        "bps": [5.0],
    }).write_parquet(out / "part.parquet")
    # 公告日缺失的行无法做点时门控, 视为无有效快照
    assert load_fundamental_snapshot(tmp_path) is None


def test_fundamental_factor_names_are_catalogued():
    from app.backtest.factor import FACTOR_COLUMNS

    catalog_ids = {item["id"] for item in FACTOR_COLUMNS}
    assert catalog_ids >= FUNDAMENTAL_FACTOR_NAMES


def test_financial_sync_merges_history(tmp_path: Path):
    from app.services import financial_sync as fs

    old = pl.DataFrame({
        "symbol": ["600000.SH", "600000.SH"],
        "period_end": ["2025-09-30", "2025-12-31"],
        "announce_date": ["2025-10-28", "2026-01-20"],
        "roe": [8.0, 9.0],
    })
    latest = pl.DataFrame({
        "symbol": ["600000.SH", "000001.SZ"],
        "period_end": ["2026-03-31", "2026-03-31"],
        "announce_date": ["2026-04-25", "2026-04-24"],
        "roe": [10.0, 5.0],
    })
    merged = fs._merge_report_history(old, latest)
    assert merged.height == 4  # 旧各期保留 + 新一期并入
    # 同期修正: 旧 2025-12-31 公告 2026-01-20 vs 更晚的修正公告
    revised = pl.DataFrame({
        "symbol": ["600000.SH"],
        "period_end": ["2025-12-31"],
        "announce_date": ["2026-02-01"],
        "roe": [9.5],
    })
    merged2 = fs._merge_report_history(old, revised)
    row = merged2.filter(
        (pl.col("symbol") == "600000.SH") & (pl.col("period_end") == "2025-12-31")
    )
    assert row.height == 1
    assert row["roe"].item() == 9.5
    assert merged2.height == 2  # 修正不增加行数


def test_financial_sync_merge_unknown_announce_date_does_not_win():
    """公告日未知的旧行不得压过带公告日的新行。

    多源并存时旧行可能没有 announce_date (provider 不提供 / 上游缺该字段)。
    这类"公告日未知"的行若排在真实公告日之后, 逐列取最后一个非空值时反而胜出,
    合并结果会出现「announce_date 是新公告、数值仍是旧值」的自相矛盾行,
    点时因子据此在公告日之后放出的是修正前的数。
    """
    from app.services import financial_sync as fs

    revised = pl.DataFrame({
        "symbol": ["600000.SH"],
        "period_end": ["2025-12-31"],
        "announce_date": ["2026-02-01"],
        "roe": [9.5],
    })
    # 旧行有 announce_date 列但取值为空
    old_null = pl.DataFrame({
        "symbol": ["600000.SH"],
        "period_end": ["2025-12-31"],
        "announce_date": [None],
        "roe": [9.0],
    })
    row = fs._merge_report_history(old_null, revised).to_dicts()[0]
    assert row["announce_date"] == "2026-02-01"
    assert row["roe"] == 9.5

    # 旧帧整列缺失 (另一数据源不提供该字段) — 文档承诺"后写优先"
    old_missing = pl.DataFrame({
        "symbol": ["600000.SH"],
        "period_end": ["2025-12-31"],
        "roe": [9.0],
    })
    row = fs._merge_report_history(old_missing, revised).to_dicts()[0]
    assert row["announce_date"] == "2026-02-01"
    assert row["roe"] == 9.5


def test_ttm_valuation_factors_from_raw_statements(tmp_path: Path):
    """PE/PS/PCF 用 income/cash_flow/shares 现算 TTM, 按公告日门控。

    A 股报表是累计口径: 2025Q3 TTM = 2025Q3 + 2024年报 - 2024Q3。
    metrics 只覆盖最近一期, 但估值列必须能覆盖完整年报历史 (这里以 income 行为基线)。
    """
    metrics_dir = tmp_path / "financials" / "metrics"
    income_dir = tmp_path / "financials" / "income"
    cash_dir = tmp_path / "financials" / "cash_flow"
    shares_dir = tmp_path / "financials" / "shares"
    for path in (metrics_dir, income_dir, cash_dir, shares_dir):
        path.mkdir(parents=True)

    pl.DataFrame({
        "symbol": ["600000.SH"],
        "period_end": ["2025-09-30"],
        "announce_date": ["2025-10-25"],
        "roe": [10.0],
        "revenue_yoy": [8.0],
    }).write_parquet(metrics_dir / "part.parquet")

    pl.DataFrame({
        "symbol": ["600000.SH"] * 5,
        "period_end": ["2024-06-30", "2024-09-30", "2024-12-31", "2025-06-30", "2025-09-30"],
        "announce_date": ["2024-08-20", "2024-10-25", "2025-03-20", "2025-08-20", "2025-10-25"],
        "revenue": [500.0, 800.0, 1000.0, 600.0, 900.0],
        "net_income_attributable": [50.0, 70.0, 100.0, 60.0, 90.0],
    }).write_parquet(income_dir / "part.parquet")

    pl.DataFrame({
        "symbol": ["600000.SH"] * 2,
        "period_end": ["2024-12-31", "2025-09-30"],
        "announce_date": ["2025-03-20", "2025-10-25"],
        "net_operating_cash_flow": [200.0, 150.0],
    }).write_parquet(cash_dir / "part.parquet")

    pl.DataFrame({
        "symbol": ["600000.SH"],
        "period_end": ["2024-12-31"],
        "announce_date": ["2025-01-05"],
        "total_shares": [1000.0],
        "float_shares": [1000.0],
    }).write_parquet(shares_dir / "part.parquet")

    snapshot = load_fundamental_snapshot(tmp_path)
    assert snapshot is not None

    panel = _daily_panel(date(2025, 10, 20), 10, ("600000.SH",))
    attached = attach_fundamental_factors(
        panel, snapshot, ["pe_ttm_latest", "ps_ttm_latest", "pcf_ttm_latest"]
    ).sort("date")
    rows = attached.filter(pl.col("symbol") == "600000.SH")

    # 公告日 10-25 之前只能看到 2025Q2 的 TTM (eps 0.11), 10-26 起切到 Q3 (0.12)
    before_close = rows.filter(pl.col("date") == date(2025, 10, 20))["close"].item()
    assert abs(rows["pe_ttm_latest"].to_list()[0] - before_close / 0.11) < 1e-9
    close_after = rows.filter(pl.col("date") == date(2025, 10, 26))["close"].item()

    # 2025Q3 TTM: 营收 900 + 1000 - 800 = 1100; 归母净利 90 + 100 - 70 = 120
    # 总股本 1000 → 每股营收 1.1, 每股收益 0.12
    assert abs(rows["ps_ttm_latest"].to_list()[6] - close_after / 1.1) < 1e-9
    assert abs(rows["pe_ttm_latest"].to_list()[6] - close_after / 0.12) < 1e-9
    # 2025Q3 经营现金流 TTM 缺上年同期, 不近似 → 整列为空
    assert rows["pcf_ttm_latest"].null_count() == rows.height


def test_negative_ttm_eps_gives_null_pe(tmp_path: Path):
    """亏损公司的市盈率没有经济含义, 不能输出负 PE 参与排名。"""
    for name in ("metrics", "income", "shares"):
        (tmp_path / "financials" / name).mkdir(parents=True)
    pl.DataFrame({
        "symbol": ["600000.SH"], "period_end": ["2025-12-31"],
        "announce_date": ["2026-03-20"], "roe": [1.0],
    }).write_parquet(tmp_path / "financials" / "metrics" / "part.parquet")
    pl.DataFrame({
        "symbol": ["600000.SH"], "period_end": ["2025-12-31"],
        "announce_date": ["2026-03-20"],
        "revenue": [1000.0], "net_income_attributable": [-100.0],
    }).write_parquet(tmp_path / "financials" / "income" / "part.parquet")
    pl.DataFrame({
        "symbol": ["600000.SH"], "period_end": ["2025-12-31"],
        "announce_date": ["2025-12-31"], "total_shares": [1000.0],
    }).write_parquet(tmp_path / "financials" / "shares" / "part.parquet")

    snapshot = load_fundamental_snapshot(tmp_path)
    assert snapshot is not None
    panel = _daily_panel(date(2026, 3, 21), 4, ("600000.SH",))
    attached = attach_fundamental_factors(panel, snapshot, ["pe_ttm_latest"])
    assert attached["pe_ttm_latest"].null_count() == attached.height


def test_statement_derived_metrics_backfill_history_point_in_time(tmp_path: Path):
    """metrics 只有最近一期时, 从三大报表重算历史指标并仍按公告日门控。

    中心指标接口配额受限导致多数标的 metrics 只有最新一期; 三大报表却有
    完整历史。历史区间要用报表按当期口径重算的指标, 而不是把最新一期值
    套到过去; 同期 metrics 非空值优先, 空列/缺列用重算值兜底。
    """
    for name in ("metrics", "income", "balance_sheet", "cash_flow"):
        (tmp_path / "financials" / name).mkdir(parents=True)

    # metrics 只有最新一期; revenue_yoy 显式为空 (走兜底), gross_margin 整列缺失
    pl.DataFrame({
        "symbol": ["600000.SH"],
        "period_end": ["2025-09-30"],
        "announce_date": ["2025-10-25"],
        "roe": [9.0],
        "revenue_yoy": [None],
    }).write_parquet(tmp_path / "financials" / "metrics" / "part.parquet")

    pl.DataFrame({
        "symbol": ["600000.SH"] * 4,
        "period_end": ["2023-12-31", "2024-09-30", "2024-12-31", "2025-09-30"],
        "announce_date": ["2024-03-25", "2024-10-25", "2025-03-25", "2025-10-25"],
        "revenue": [800.0, 700.0, 1000.0, 900.0],
        "operating_cost": [480.0, 490.0, 600.0, 500.0],
        "net_income": [85.0, 75.0, 110.0, 95.0],
        "net_income_attributable": [80.0, 70.0, 100.0, 90.0],
        "operating_profit": [100.0, 90.0, 150.0, 130.0],
    }).write_parquet(tmp_path / "financials" / "income" / "part.parquet")

    pl.DataFrame({
        "symbol": ["600000.SH"] * 3,
        "period_end": ["2023-12-31", "2024-12-31", "2025-09-30"],
        "announce_date": ["2024-03-25", "2025-03-25", "2025-10-25"],
        "total_assets": [2000.0, 2200.0, 2400.0],
        "total_liabilities": [1200.0, 1320.0, 1440.0],
        "total_equity": [800.0, 880.0, 960.0],
    }).write_parquet(tmp_path / "financials" / "balance_sheet" / "part.parquet")

    pl.DataFrame({
        "symbol": ["600000.SH"] * 2,
        "period_end": ["2024-12-31", "2025-09-30"],
        "announce_date": ["2025-03-25", "2025-10-25"],
        "net_operating_cash_flow": [110.0, 135.0],
    }).write_parquet(tmp_path / "financials" / "cash_flow" / "part.parquet")

    snapshot = load_fundamental_snapshot(tmp_path)
    assert snapshot is not None

    def row(announce: str):
        rows = snapshot.filter(pl.col("announce_date") == announce)
        assert rows.height == 1, announce
        return rows.to_dicts()[0]

    q4 = row("2025-03-25")  # 2024 年报
    assert abs(q4["roe"] - 100.0 / 840.0 * 100.0) < 1e-9
    assert abs(q4["gross_margin"] - 40.0) < 1e-9
    assert abs(q4["net_margin"] - 11.0) < 1e-9
    assert abs(q4["roa"] - 110.0 / 2100.0 * 100.0) < 1e-9
    assert abs(q4["debt_to_asset_ratio"] - 60.0) < 1e-9
    assert abs(q4["revenue_yoy"] - 25.0) < 1e-9
    assert abs(q4["net_income_yoy"] - 25.0) < 1e-9
    assert abs(q4["calculate_operating_profit_yoy_growth_ratio"] - 50.0) < 1e-9
    assert abs(q4["net_profit_cash_content"] - 110.0) < 1e-9
    assert abs(q4["total_assets_turnover_ratio"] - 1000.0 / 2100.0) < 1e-9
    assert abs(q4["total_assets_growth_ratio"] - 10.0) < 1e-9

    q3 = row("2025-10-25")  # 2025 三季报: metrics 的 roe 优先, 其余走报表重算
    assert abs(q3["roe"] - 9.0) < 1e-9
    assert abs(q3["gross_margin"] - 400.0 / 900.0 * 100.0) < 1e-9
    assert abs(q3["revenue_yoy"] - 200.0 / 700.0 * 100.0) < 1e-9
    assert abs(q3["net_profit_cash_content"] - 150.0) < 1e-9
    assert abs(q3["operating_cash_to_revenue"] - 15.0) < 1e-9

    # 点时门控: 年报 3-25 公告, 3-25 当日不可用, 3-26 起生效; 此前为 2024Q3
    panel_a = _daily_panel(date(2025, 3, 24), 4, ("600000.SH",))
    attached_a = attach_fundamental_factors(
        panel_a, snapshot, ["roe_latest", "gross_margin_latest", "debt_ratio_latest"]
    ).sort("date")
    roe_a = attached_a["roe_latest"].to_list()
    assert roe_a[0] is None and roe_a[1] is None
    assert abs(roe_a[2] - 100.0 / 840.0 * 100.0) < 1e-9
    assert roe_a[3] == roe_a[2]
    assert attached_a["debt_ratio_latest"].to_list()[:2] == [None, None]
    assert abs(attached_a["debt_ratio_latest"].to_list()[2] - 60.0) < 1e-9
    assert attached_a["gross_margin_latest"].to_list()[0] == 30.0  # 2024Q3 重算值
    assert abs(attached_a["gross_margin_latest"].to_list()[2] - 40.0) < 1e-9

    # 三季报 10-25 公告, 10-26 起生效; 此前为 2024 年报
    panel_b = _daily_panel(date(2025, 10, 24), 4, ("600000.SH",))
    attached_b = attach_fundamental_factors(
        panel_b, snapshot, ["roe_latest", "gross_margin_latest", "revenue_yoy_latest"]
    ).sort("date")
    assert abs(attached_b["roe_latest"].to_list()[0] - 100.0 / 840.0 * 100.0) < 1e-9
    assert abs(attached_b["roe_latest"].to_list()[1] - 100.0 / 840.0 * 100.0) < 1e-9
    assert abs(attached_b["roe_latest"].to_list()[2] - 9.0) < 1e-9
    assert abs(attached_b["gross_margin_latest"].to_list()[1] - 40.0) < 1e-9
    assert abs(attached_b["gross_margin_latest"].to_list()[2] - 400.0 / 900.0 * 100.0) < 1e-9
    assert abs(attached_b["revenue_yoy_latest"].to_list()[1] - 25.0) < 1e-9
    assert abs(attached_b["revenue_yoy_latest"].to_list()[2] - 200.0 / 700.0 * 100.0) < 1e-9


def test_rolled_announce_dates_are_recovered(tmp_path: Path):
    """上游把历史 announce_date 写成下一年同期公告日时, 还原真实披露日。

    正常滞后 0~180 天的行保持不变; 错位行优先用上一年同期行还原, 无同期行
    时退到法定披露截止日。metrics 与三大报表两条输入都要修正。
    """
    for name in ("metrics", "income"):
        (tmp_path / "financials" / name).mkdir(parents=True)

    # 600000: 全部历史行都错位一年 (2025Q3 为最新正常行)
    pl.DataFrame({
        "symbol": ["600000.SH"] * 3,
        "period_end": ["2023-09-30", "2024-09-30", "2025-09-30"],
        "announce_date": ["2024-10-20", "2025-10-25", "2025-10-25"],
        "roe": [1.0, 2.0, 3.0],
    }).write_parquet(tmp_path / "financials" / "metrics" / "part.parquet")

    # 000001: 只存在于 income (metrics 无行), 验证报表路径也修正公告日
    pl.DataFrame({
        "symbol": ["000001.SZ"] * 3,
        "period_end": ["2023-09-30", "2024-09-30", "2025-09-30"],
        "announce_date": ["2024-10-20", "2025-10-25", "2025-10-25"],
        "revenue": [100.0, 200.0, 300.0],
        "operating_cost": [60.0, 120.0, 150.0],
    }).write_parquet(tmp_path / "financials" / "income" / "part.parquet")

    snapshot = load_fundamental_snapshot(tmp_path)
    assert snapshot is not None

    bank = snapshot.filter(pl.col("symbol") == "600000.SH").sort("_announce")
    assert bank["announce_date"].to_list() == ["2023-10-31", "2024-10-20", "2025-10-25"]

    other = snapshot.filter(pl.col("symbol") == "000001.SZ").sort("_announce")
    assert other["announce_date"].to_list() == ["2023-10-31", "2024-10-20", "2025-10-25"]
    assert abs(other["gross_margin"].to_list()[1] - 40.0) < 1e-9

    # 2024Q3 公告日 2024-10-20: 当日仍为上期, 10-21 起切到 roe=2.0
    panel = _daily_panel(date(2024, 10, 19), 4, ("600000.SH",))
    attached = attach_fundamental_factors(panel, snapshot, ["roe_latest"]).sort("date")
    roe = attached["roe_latest"].to_list()
    assert roe[0] == 1.0
    assert roe[1] == 1.0  # 10-20 公告日当天
    assert roe[2] == 2.0  # 10-21
    assert roe[3] == 2.0
