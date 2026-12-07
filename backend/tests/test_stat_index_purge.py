"""880 统计量 (涨跌家数/停板家数) 不得进入指数池。

现场: eltdx 把 10 个统计量塞在 880 指数号段, OHLC 装的是家数不是价格。中心
已不再收录并清过历史行, 但客户端 merge-upsert 的维表会把源推来的旧行留下,
导致: 进指数池 → 同步日K → 自检判坏 → 登记异常 → 修补永远失败 (源返坏行)。
"""
import polars as pl

from app.data_providers.repository import DataStore, KlineRepository
from app.data_providers.stat_indices import STAT_INDEX_SYMBOLS, is_stat_index
from app.services.stat_index_purge import purge_stat_indices

STAT = "880006.SH"


def _row(symbol: str, name: str | None = None, asset_type: str = "index") -> dict:
    return {"symbol": symbol, "name": name or symbol,
            "code": symbol.split(".")[0], "asset_type": asset_type}


def _repo(tmp_path) -> KlineRepository:
    return KlineRepository(DataStore(data_dir=tmp_path))


def test_cleaner_list_matches_center_exclude_set():
    """客户端清单必须与中心 STAT_INDEX_EXCLUDE 同口径, 否则一处删一处漏。"""
    assert STAT in STAT_INDEX_SYMBOLS
    assert is_stat_index(STAT) and not is_stat_index("880202.SH")


def test_save_drops_new_stat_rows(tmp_path):
    """源推来统计量时, 维表落盘直接剔除。"""
    repo = _repo(tmp_path)
    repo.save_index_instruments(pl.DataFrame([_row(STAT), _row("880202.SH")]))

    saved = pl.read_parquet(tmp_path / "instruments_index" / "instruments_index.parquet")
    assert STAT not in set(saved["symbol"].to_list())
    assert "880202.SH" in set(saved["symbol"].to_list())


def test_save_prunes_existing_stat_rows(tmp_path):
    """上一版留下的统计量旧行, 下一次同步必须一并清掉 (merge-upsert 不自删)。"""
    path = tmp_path / "instruments_index" / "instruments_index.parquet"
    path.parent.mkdir(parents=True)
    pl.DataFrame([_row(STAT), _row("880202.SH")]).write_parquet(path)

    _repo(tmp_path).save_index_instruments(pl.DataFrame([_row("880202.SH")]))

    saved = pl.read_parquet(path)
    assert STAT not in set(saved["symbol"].to_list())


def _daily(symbol: str, day: str) -> pl.DataFrame:
    from datetime import date

    return pl.DataFrame({
        "symbol": [symbol], "date": [date.fromisoformat(day)],
        "open": [8.0], "high": [74.0], "low": [7.0], "close": [68.0],
        "volume": [100], "amount": [1e6],
    })


def test_purge_removes_daily_enriched_and_state(tmp_path):
    """存量清理: 维表 + 日K + enriched + 完整性状态四处一起清, 且幂等。"""
    from app.services import daily_health
    from app.services.data_integrity import IntegrityIssue

    repo = _repo(tmp_path)
    repo.append_index_daily(pl.concat([_daily(STAT, "2026-11-26"), _daily("880202.SH", "2026-11-26")]))
    repo.append_index_enriched(pl.concat([_daily(STAT, "2026-11-26"), _daily("880202.SH", "2026-11-26")]))
    # 只为记录一条针对 STAT 的异常, 触发 state 清理分支
    daily_health.record_issues(tmp_path, [
        IntegrityIssue(__import__("datetime").date(2026, 11, 26), "kline_index_daily",
                       "invalid", symbols=(STAT,), reason="最低价大于开盘价、收盘价或最高价"),
    ])

    out = purge_stat_indices(tmp_path)

    assert out["daily"] == 1 and out["enriched"] == 1
    daily = pl.read_parquet(tmp_path / "kline_index_daily/date=2026-11-26/part.parquet")
    assert STAT not in set(daily["symbol"].to_list())
    assert "880202.SH" in set(daily["symbol"].to_list())
    assert not any(e.get("symbol") == STAT for e in daily_health.snapshot(tmp_path)["entries"])
    # 再跑一次: 已经是干净的, 不应再改任何东西
    again = purge_stat_indices(tmp_path)
    assert again == {"instruments": 0, "daily": 0, "enriched": 0, "state": 0}
