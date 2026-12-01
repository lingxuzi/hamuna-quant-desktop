"""历史股本 fetcher 的合成自检 (无网络)。

验证 ``sync_shares`` 把 eltdx 股本变迁事件正确落成 ``financials/shares/part.parquet``,
覆盖三个易错点: 未来解禁事件必须丢弃、cat 6 (增发量口径) 必须排除、股本为 0 的事件跳过。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

import polars as pl

from ingest.fetchers.shares import sync_shares


@dataclass
class _Rec:
    category_raw: int
    date: date | None
    c3_value: float = 0.0
    c4_value: float = 0.0


@dataclass
class _Block:
    full_code: str
    records: list = field(default_factory=list)


class _FakeClient:
    def __init__(self, blocks):
        self._blocks = blocks
        self.calls = 0

    def capital_changes_batch(self, full_codes, *, batch_size=200):
        self.calls += 1
        return self._blocks


def test_sync_shares_filters_and_writes(tmp_path):
    today = date(2026, 12, 1)
    blocks = [
        _Block("sh600000", [
            _Rec(category_raw=5, date=date(2020, 1, 1), c3_value=1.0e9, c4_value=1.2e9),
            _Rec(category_raw=6, date=date(2021, 1, 1), c3_value=5.0e8, c4_value=0.0),   # 增发量, 排除
            _Rec(category_raw=5, date=date(2027, 1, 1), c3_value=9.9e9, c4_value=9.9e9), # 未来, 丢弃
            _Rec(category_raw=1, date=date(2022, 1, 1), c3_value=1.0, c4_value=1.0),     # 除权, 排除
        ]),
        _Block("sz000001", [
            _Rec(category_raw=2, date=date(2019, 6, 1), c3_value=0.0, c4_value=0.0),     # 全 0, 跳过
            _Rec(category_raw=2, date=date(2019, 6, 1), c3_value=0.0, c4_value=3.0e9),   # 同 (sym,date) 取后者
        ]),
    ]
    client = _FakeClient(blocks)

    out = sync_shares(client, tmp_path, ["600000.SH", "000001.SZ", "bad"], today=today)
    assert client.calls == 1
    assert out == {"shares": 2}

    df = pl.read_parquet(tmp_path / "financials" / "shares" / "part.parquet")
    assert set(df.columns) == {"symbol", "period_end", "announce_date", "float_shares", "total_shares"}
    got = {(r["symbol"], r["period_end"]): (r["float_shares"], r["total_shares"]) for r in df.to_dicts()}
    # 只有生效内的股本事件留下; 未来 / cat6 / cat1 / 全 0 都被过滤
    assert got == {
        ("600000.SH", "2020-01-01"): (1.0e9, 1.2e9),
        ("000001.SZ", "2019-06-01"): (0.0, 3.0e9),  # 同一事件取非空的那条
    }


def test_sync_shares_idempotent_rewrite(tmp_path):
    today = date(2026, 12, 1)
    blocks = [_Block("sh600000", [
        _Rec(category_raw=5, date=date(2020, 1, 1), c3_value=1.0e9, c4_value=1.2e9),
    ])]
    path = tmp_path / "financials" / "shares" / "part.parquet"
    sync_shares(_FakeClient(blocks), tmp_path, ["600000.SH"], today=today)
    mtime = path.stat().st_mtime_ns
    sync_shares(_FakeClient(blocks), tmp_path, ["600000.SH"], today=today)
    assert path.stat().st_mtime_ns == mtime  # 内容未变不重写