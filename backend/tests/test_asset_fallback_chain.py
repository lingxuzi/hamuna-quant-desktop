"""维表 / 指数分钟的空结果回退: 生效源不服务某类资产时走链上下一跳。

2026-11-26 实测回归: 客户端日K源切到中心 (center 只镜像 8 个股票数据集) 后,
  - instruments_index / instruments_etf 同步写 0 行 → 指数页、ETF 页标的池空
  - /api/index/minute 恒返回 0 行 → 指数分时图全空
两者根因相同: 生效源「实现了接口但对这类资产返回空」被当成终局答案, 没走
kline_sync 一贯的「生效源空手而归 → 链上下一跳」契约。
"""
from __future__ import annotations

from datetime import date

import polars as pl
import pytest

from app.data_providers import capabilities
from app.data_providers import custom as custom_sources
from app.services import instrument_sync, kline_sync, preferences


class _Provider:
    """按 asset_type 决定给不给数据; config.datasets 供 _resolve_minute_provider 用。"""

    def __init__(self, name: str, fills: set[str]):
        self.name = name
        self._fills = fills
        self.config = type("C", (), {"datasets": {"daily": None, "minute": None}})()

    def get_instruments(self, asset_type: str = "stock") -> list[dict]:
        if asset_type not in self._fills:
            return []
        return [{"symbol": "000001.SH" if asset_type == "index" else "600000.SH",
                 "name": "标的"}]

    def get_minute(self, symbols, start_time=None, end_time=None,
                   asset_type="stock", freq="1m", on_chunk_done=None):
        if asset_type not in self._fills:
            return pl.DataFrame()
        return pl.DataFrame({
            "symbol": list(symbols),
            "datetime": ["2026-11-26 09:31:00"],
            "open": [3000.0], "high": [3000.0], "low": [3000.0],
            "close": [3000.0], "volume": [1.0], "amount": [1.0],
        })


@pytest.fixture()
def chain(monkeypatch):
    """生效源 = 只服务股票; 默认源 = 能填 index/etf。"""
    providers = {
        "center_like": _Provider("center_like", {"stock"}),
        "easytdx": _Provider("easytdx", {"stock", "index", "etf"}),
    }
    monkeypatch.setattr(custom_sources, "is_custom_provider", lambda n: n in providers)
    monkeypatch.setattr(custom_sources, "get_provider", lambda n: providers[n])
    monkeypatch.setattr(custom_sources, "provider_has_dataset", lambda n, ds: n in providers)
    monkeypatch.setattr(capabilities, "default_provider_for", lambda ds: "easytdx")
    monkeypatch.setattr(preferences, "get_daily_data_provider", lambda: "center_like")
    monkeypatch.setattr(kline_sync, "_selected_minute_provider_name", lambda: "center_like")
    return providers


def test_instruments_index_falls_through_empty_provider(chain):
    """生效源对 index 返回空 → 必须继续问下一跳, 不能直接 return 空。"""
    rows = instrument_sync.fetch_instruments_via_provider("index")
    assert rows, "生效源空手而归时必须回退下一源, 否则指数维表同步写 0 行"
    assert rows[0]["symbol"] == "000001.SH"


def test_instruments_etf_falls_through_empty_provider(chain):
    rows = instrument_sync.fetch_instruments_via_provider("etf")
    assert rows, "ETF 维表同样必须回退"


def test_instruments_stock_still_uses_effective_provider(chain):
    """股票维表生效源有数据 → 直接用, 不该白跑一跳。"""
    rows = instrument_sync.fetch_instruments_via_provider("stock")
    assert rows and rows[0]["symbol"] == "600000.SH"


def test_index_minute_falls_back_when_effective_source_empty(chain):
    """指数分钟不落盘, 生效源空手而归时回退不会污染分区 —— 必须回退。"""
    df = kline_sync._fetch_minute_single("000001.SH", date(2026, 11, 26), "index")
    assert not df.is_empty(), "指数分钟生效源为空时必须回退, 否则分时图全空"
    assert df["close"][0] == 3000.0


def test_stock_minute_never_falls_back(monkeypatch, chain):
    """股票分钟必须 fail-closed: 混源会把两份口径写进同一批分区。"""
    chain["center_like"] = _Provider("center_like", set())
    df = kline_sync._fetch_minute_single("000001.SZ", date(2026, 11, 26), "stock")
    assert df.is_empty(), "股票分钟不得跨源补数据"
