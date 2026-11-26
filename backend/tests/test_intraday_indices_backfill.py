"""`/api/intraday/indices` 在实时缓存非空时仍须补齐请求的指数符号。

场景 (2026-11-26 实测): 客户端切 center provider 后 `_index_quotes_cache` 有 9 只
指数 (CORE_INDEX_SYMBOLS 4 只 + 基准 + 监控规则), 缓存非空 → 不触发整表日K兜底。
但前端指数页/侧栏要 10 只核心指数, 缺的 5 只 (沪深300/上证50/中证500/中证1000/
中小100) 返回里没有, 前端全显示「—」。原客户端因缓存为空走整表兜底 (607 行)
反而没暴露这个问题。
"""
from __future__ import annotations

from types import SimpleNamespace

import polars as pl

from app.api import intraday
from app.services.index_const import CORE_INDEX_SYMBOLS


class _FakeQS:
    def __init__(self, symbols):
        self._df = pl.DataFrame({"symbol": symbols, "last_price": [100.0] * len(symbols),
                                 "change_pct": [1.0] * len(symbols)})

    def get_index_quotes(self, symbols=None):
        if not symbols:
            return self._df
        return self._df.filter(pl.col("symbol").is_in(symbols))


class _FakeRepo:
    def __init__(self, daily_symbols):
        self._symbols = daily_symbols
        self.queries: list[list] = []

    def execute_all(self, sql, params):
        self.queries.append(list(params))
        wanted = [p for p in params if isinstance(p, str)]
        return [(s, "2026-11-25", 200.0, 196.0) for s in self._symbols if s in wanted]


def _request(qs, repo):
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(quote_service=qs, repo=repo)))


CORE10 = ["000001.SH", "399001.SZ", "399006.SZ", "000680.SH", "000300.SH",
          "000016.SH", "000905.SH", "000852.SH", "399005.SZ", "000688.SH"]


def test_missing_symbols_backfilled_from_daily_when_cache_non_empty():
    qs = _FakeQS(list(CORE_INDEX_SYMBOLS))  # 4 只实时
    repo = _FakeRepo(CORE10)
    out = intraday.index_quotes(request=_request(qs, repo),
                                symbols=",".join(CORE10))

    got = {r["symbol"] for r in out["rows"]}
    assert got == set(CORE10), f"缺: {set(CORE10) - got}"
    assert out["source"] == "realtime"
    # 只对缺的 6 只查日K, 已有实时行的不重复取
    assert sorted(repo.queries[0]) == sorted(set(CORE10) - set(CORE_INDEX_SYMBOLS))


def test_no_symbols_argument_kwargs_returns_cache_untouched():
    """不传 symbols 时行为不变 (整表语义), 不做补齐 —— 补齐只在显式请求符号时。"""
    qs = _FakeQS(list(CORE_INDEX_SYMBOLS))
    repo = _FakeRepo(CORE10)
    out = intraday.index_quotes(request=_request(qs, repo), symbols=None)

    assert out["count"] == len(CORE_INDEX_SYMBOLS)
    assert repo.queries == []


def test_all_symbols_present_no_daily_query():
    qs = _FakeQS(CORE10)
    repo = _FakeRepo(CORE10)
    out = intraday.index_quotes(request=_request(qs, repo), symbols=",".join(CORE10))

    assert out["count"] == 10
    assert out["source"] == "realtime"
    assert repo.queries == []