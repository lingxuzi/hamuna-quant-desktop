"""「涨跌家数」类统计量不得进入标的池, 已落盘的也要能清掉。

现场: eltdx 把 880005 涨跌家数 / 880006 停板家数 等 10 个**统计量**塞在 880 指数
号段里, OHLC 装的是家数不是价格 (880005: open=1959 high=5583 low=186 close=3431)。
数学自洽 → 过得了完整性判据 → 分发到客户端后 K 线全是尖刺。

两条防线:
  1. ``instruments.STAT_INDEX_EXCLUDE`` —— 新同步不再收录 (维表 = 日K标的全集);
  2. ``purge.purge_symbols`` —— 已经写进分区的历史行显式删除 (upsert 不删旧行)。
"""

from __future__ import annotations

from datetime import date

import polars as pl
import pytest

from ingest import contract, purge
from ingest.fetchers import instruments


def _daily(symbol: str, day: str, close: float = 10.0) -> dict:
    return {"symbol": symbol, "date": date.fromisoformat(day),
            "open": close, "high": close, "low": close, "close": close,
            "volume": 100, "amount": 1000.0}


class _FakeClient:
    def __init__(self, codes: list[str]) -> None:
        self.codes = codes

    def index_codes(self) -> list[str]:
        return self.codes


def test_default_symbols_match_the_exclude_set():
    """两条防线必须挡同一批标的 —— 清单漂移意味着一处删一处漏。"""
    assert set(purge.DEFAULT_SYMBOLS) == set(instruments.STAT_INDEX_EXCLUDE)


def test_index_instruments_skip_stat_symbols(tmp_path):
    client = _FakeClient(["sh880005", "sh880006", "sh880202", "sh000001"])
    n = instruments.sync_index_instruments(client, tmp_path)
    df = pl.read_parquet(tmp_path / "instruments_index" / "instruments_index.parquet")
    got = set(df["symbol"].to_list())
    assert {"880005.SH", "880006.SH"} & got == set()
    assert {"880202.SH", "000001.SH"} <= got   # _CORE_INDEX_NAMES 会补三条核心指数
    assert n == df.height


def test_stat_symbols_are_pruned_from_existing_table(tmp_path):
    """上次同步落下的脏行, 这次同步必须一并清掉 (merge-upsert 不会自己删)。"""
    out = tmp_path / "instruments_index" / "instruments_index.parquet"
    out.parent.mkdir(parents=True)
    pl.DataFrame({
        "symbol": ["880005.SH", "880202.SH"], "name": [None, None],
        "code": ["880005", "880202"], "asset_type": ["index", "index"],
    }).write_parquet(out)

    instruments.sync_index_instruments(_FakeClient(["sh880005", "sh880202"]), tmp_path)
    got = set(pl.read_parquet(out)["symbol"].to_list())
    assert "880005.SH" not in got
    assert "880202.SH" in got


def test_purge_removes_only_target_rows(tmp_path):
    part = tmp_path / "kline_index_daily" / "date=2026-12-03"
    part.mkdir(parents=True)
    frame = contract.conform(
        pl.DataFrame([_daily("880005.SH", "2026-12-03"), _daily("000001.SH", "2026-12-03")]),
        contract.DAILY,
    )
    frame.write_parquet(part / "part.parquet")

    out = purge.purge_symbols(tmp_path, "kline_index_daily", ["880005.SH"],
                              backup_dir=tmp_path / "bak")
    assert out == {"partitions": 1, "rows": 1}
    left = pl.read_parquet(part / "part.parquet")
    assert left["symbol"].to_list() == ["000001.SH"]
    backup = pl.read_parquet(tmp_path / "bak" / "kline_index_daily__2026-12-03.parquet")
    assert backup["symbol"].to_list() == ["880005.SH"]


def test_purge_drops_partition_when_only_target_left(tmp_path):
    """整天只剩脏标的 → 分区目录整个删掉, 不能留空目录骗 serve。"""
    part = tmp_path / "kline_index_daily" / "date=2026-12-03"
    part.mkdir(parents=True)
    contract.conform(
        pl.DataFrame([_daily("880005.SH", "2026-12-03")]), contract.DAILY
    ).write_parquet(part / "part.parquet")

    purge.purge_symbols(tmp_path, "kline_index_daily", ["880005.SH"])
    assert not part.exists()


def test_purge_is_noop_when_nothing_matches(tmp_path):
    part = tmp_path / "kline_index_daily" / "date=2026-12-03"
    part.mkdir(parents=True)
    contract.conform(
        pl.DataFrame([_daily("000001.SH", "2026-12-03")]), contract.DAILY
    ).write_parquet(part / "part.parquet")
    before = (part / "part.parquet").stat().st_mtime_ns

    out = purge.purge_symbols(tmp_path, "kline_index_daily", ["880005.SH"])
    assert out == {"partitions": 0, "rows": 0}
    # 没改动就不许重写文件: serve 靠 mtime 判断是否重建
    assert (part / "part.parquet").stat().st_mtime_ns == before


def test_purge_dry_run_does_not_touch_disk(tmp_path):
    part = tmp_path / "kline_index_daily" / "date=2026-12-03"
    part.mkdir(parents=True)
    contract.conform(
        pl.DataFrame([_daily("880005.SH", "2026-12-03")]), contract.DAILY
    ).write_parquet(part / "part.parquet")

    assert purge.main(["--data-dir", str(tmp_path)]) == 0
    assert pl.read_parquet(part / "part.parquet").height == 1


@pytest.mark.parametrize("table", ["kline_index_daily"])
def test_purge_keeps_other_partitions_intact(tmp_path, table):
    parts = []
    for day in ("2026-12-02", "2026-12-03"):
        p = tmp_path / table / f"date={day}"
        p.mkdir(parents=True)
        contract.conform(
            pl.DataFrame([_daily("880005.SH", day), _daily("000001.SH", day)]),
            contract.DAILY,
        ).write_parquet(p / "part.parquet")
        parts.append(p)

    purge.purge_symbols(tmp_path, table, ["880005.SH"])
    for p in parts:
        assert pl.read_parquet(p / "part.parquet")["symbol"].to_list() == ["000001.SH"]


def test_purge_handles_single_file_table(tmp_path):
    """instruments_index 是单文件表, 不是 date=* 分区 —— 同一入口必须都认。"""
    root = tmp_path / "instruments_index"
    root.mkdir(parents=True)
    pl.DataFrame({
        "symbol": ["880005.SH", "880202.SH"], "name": [None, "新疆板块"],
        "code": ["880005", "880202"], "asset_type": ["index", "index"],
    }).write_parquet(root / "instruments_index.parquet")

    out = purge.purge_symbols(tmp_path, "instruments_index", ["880005.SH"],
                              backup_dir=tmp_path / "bak")
    assert out == {"partitions": 1, "rows": 1}
    left = pl.read_parquet(root / "instruments_index.parquet")
    assert left["symbol"].to_list() == ["880202.SH"]
    assert (tmp_path / "bak" / "instruments_index__all.parquet").exists()


def test_purge_covers_partition_layout_too(tmp_path):
    root = tmp_path / "kline_index_enriched"
    part = root / "date=2026-12-03"
    part.mkdir(parents=True)
    contract.conform(
        pl.DataFrame([_daily("880005.SH", "2026-12-03"), _daily("000001.SH", "2026-12-03")]),
        contract.DAILY,
    ).write_parquet(part / "part.parquet")

    out = purge.purge_symbols(tmp_path, "kline_index_enriched", ["880005.SH"])
    assert out["rows"] == 1
    assert pl.read_parquet(part / "part.parquet")["symbol"].to_list() == ["000001.SH"]
