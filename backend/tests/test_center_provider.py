"""中心数据服务客户端 provider 测试。

覆盖四个最容易出错的地方:
  1. offset 分页 —— 中心按 limit 截断, 客户端必须翻页到「不足 limit」才停,
     否则要么少一半数据, 要么无限翻同一页;
  2. adj_factor 类型 —— 全 null 列会被 polars 推成 Null dtype, 落盘时与
     已有 schema 冲突;
  3. depth 形状 —— easytdx 给平铺 bid_prices/ask_prices, 通用 HTTP 源给
     [[价,量]], 两边都要归一成 depth_service 认的形状;
  4. instruments —— 中心返回扁平 13 列, provider 契约要 ext 嵌套。
"""
from __future__ import annotations

import httpx
import polars as pl
import pytest

from app.data_providers.base import ProviderRequestError
from app.plugins.center import provider as center_mod
from app.plugins.center.provider import CenterProvider


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> CenterProvider:
    monkeypatch.setattr(center_mod, "center_url", lambda: "http://center.test")
    monkeypatch.setattr(center_mod, "center_token", lambda: "")
    # 对等层必须一起关掉: `_peer_partition` 用的是 peer_source 模块级的连接池,
    # `_bind` 只换了 provider 自己的 client, 关不掉它 —— 测试会真去连同网段节点,
    # 慢节点能把用例拖到超时。需要测对等路径的用例自己再 monkeypatch 覆盖。
    from app.services import peer_source

    monkeypatch.setattr(peer_source, "pick_peer", lambda *a, **k: None)
    p = CenterProvider()
    yield p
    p.close()


def _bind(p: CenterProvider, handler) -> list[httpx.Request]:
    """把 provider 的 HTTP 客户端换成 mock, 并记录收到的请求。"""
    seen: list[httpx.Request] = []

    def _wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    p._client = httpx.Client(transport=httpx.MockTransport(_wrapped))
    return seen


# ── 1. offset 分页 ──────────────────────────────────────────────
def test_pages_advance_offset_until_short_page(provider, monkeypatch):
    monkeypatch.setattr(center_mod, "_PAGE_SIZE", 3)
    rows = [{"symbol": f"S{i}.SZ", "date": "2024-01-02"} for i in range(7)]

    def handler(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params.get("offset", "0"))
        limit = int(request.url.params.get("limit", "0"))
        return httpx.Response(200, json=rows[offset:offset + limit])

    seen = _bind(provider, handler)
    out = provider._rows("/v1/daily", {"symbols": "A"})

    assert len(out) == 7
    assert [int(r.url.params.get("offset")) for r in seen] == [0, 3, 6]
    # limit 必须与中心的 maxRows 对齐, 否则服务端会按更小的上限截断
    assert int(seen[0].url.params.get("limit")) == 3


def test_pages_single_full_page_stops(provider, monkeypatch):
    """恰好一页取满时仍要再要一次, 靠「不足 limit」判断结束。"""
    monkeypatch.setattr(center_mod, "_PAGE_SIZE", 2)
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(int(request.url.params.get("offset", "0")))
        offset = calls[-1]
        if offset == 0:
            return httpx.Response(200, json=[{"symbol": "A"}, {"symbol": "B"}])
        return httpx.Response(200, json=[])

    _bind(provider, handler)
    assert len(provider._rows("/v1/daily", {})) == 2
    assert calls == [0, 2]


def test_get_raises_on_error_status(provider):
    _bind(provider, lambda request: httpx.Response(401, text="令牌无效"))
    with pytest.raises(ProviderRequestError, match="令牌"):
        provider.get_realtime()

    _bind(provider, lambda request: httpx.Response(500, text="boom"))
    with pytest.raises(ProviderRequestError, match="500"):
        provider.get_realtime()


def test_get_raises_when_payload_not_array(provider):
    _bind(provider, lambda request: httpx.Response(200, json={"oops": 1}))
    with pytest.raises(ProviderRequestError):
        provider.get_realtime()


def test_minute_retries_busy_503_then_succeeds(provider, monkeypatch):
    """/v1/minute 遇并发闸 503 应退避重试, 退避后成功即返回数据 (不中断回补)。

    重试的 sleep 用 monkeypatch 抹掉, 避免测试真的等退避时长。
    """
    monkeypatch.setattr(center_mod.time, "sleep", lambda _s: None)
    seen = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["n"] += 1
        if seen["n"] == 1:
            return httpx.Response(503, headers={"Retry-After": "1"}, text="繁忙")
        return httpx.Response(200, json=[
            {"symbol": "600519.SH", "datetime": "2026-12-01 10:00:00",
             "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0,
             "volume": 1.0, "amount": 1.0},
        ])

    _bind(provider, handler)
    df = provider.get_minute(["600519.SH"], start_time=None, end_time=None)
    assert seen["n"] == 2          # 第一次 503, 重试一次成功
    assert df.height == 1


def test_non_minute_endpoint_fails_fast_on_503(provider, monkeypatch):
    """非 /v1/minute 端点 (实时快照等) 的 503 是真故障, 必须立即失败, 不重试。

    否则实时行情遇瞬时 503 会被退避重试卡住 ~23s, 拖垮看盘。
    """
    slept = {"n": 0}

    def _fake_sleep(_s):
        slept["n"] += 1

    monkeypatch.setattr(center_mod.time, "sleep", _fake_sleep)
    seen = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["n"] += 1
        return httpx.Response(503, text="上游不可用")

    _bind(provider, handler)
    assert provider.get_realtime_indices(["000001.SH"]) is None
    assert seen["n"] == 1          # 只发一次, 不重试
    assert slept["n"] == 0         # 没有退避等待


# ── 2. adj_factor 类型 ─────────────────────────────────────────
def test_adj_factor_casts_all_null_columns(provider):
    rows = [{
        "symbol": "000001.SZ",
        "trade_date": "2024-01-02",
        "ex_factor": 1.0,
        "dividend": None,
        "bonus": None,
        "allot": None,
        "allot_price": None,
        "prev_close": 10.5,
    }]
    _bind(provider, lambda request: httpx.Response(200, json=rows))

    df = provider.get_adj_factors(["000001.SZ"], None, None)
    assert df.schema["trade_date"] == pl.Date
    # 全 null 列不能是 Null dtype —— 落盘会与已有分区 schema 冲突
    for col in ("dividend", "bonus", "allot", "allot_price"):
        assert df.schema[col] == pl.Float64, f"{col} 应为 Float64"
    assert df.schema["ex_factor"] == pl.Float64
    assert df.height == 1


def test_adj_factor_empty_returns_typed_frame(provider):
    _bind(provider, lambda request: httpx.Response(200, json=[]))
    df = provider.get_adj_factors(["000001.SZ"], None, None)
    assert df.is_empty()
    assert df.schema["trade_date"] == pl.Date


def test_financial_sparse_column_after_infer_window(provider):
    """财务宽表: 某指标列前 100 行全 null、之后才有值, 不能整表炸掉。

    polars 默认只采样前 100 行推断 dtype, 稀疏列会被推断成 Null, 后续 float
    追加即抛 "could not append value ... to the builder", 外层吞成 0 行 ——
    实测 metrics 表因此恒为空 (前台核心指标全 0/空)。
    """
    rows = [{"symbol": f"{i:06d}.SZ", "period_end": "2024-09-30", "gross_margin": None}
            for i in range(101)]
    rows.append({"symbol": "600519.SH", "period_end": "2024-09-30", "gross_margin": 91.5})
    _bind(provider, lambda request: httpx.Response(200, json=rows))

    df = provider.get_financials("metrics", ["600519.SH"])
    assert df.height == len(rows)
    assert df.schema["gross_margin"] == pl.Float64
    assert df.filter(pl.col("symbol") == "600519.SH")["gross_margin"][0] == 91.5


# ── 3. depth 形状归一 ──────────────────────────────────────────
def test_depth_normalizes_both_shapes(provider):
    body = {
        # 通用 HTTP 源形状: [[价,量], ...]
        "A.SZ": {"asks": [[11.0, 100]], "bids": [[10.9, 200]]},
        # easytdx 形状: 平铺价量数组
        "B.SZ": {
            "ask_prices": [12.0], "ask_volumes": [300],
            "bid_prices": [11.9], "bid_volumes": [400],
            "timestamp": 1700000000000,
        },
    }
    _bind(provider, lambda request: httpx.Response(200, json=body))

    out = provider.get_depth_batch(["A.SZ", "B.SZ"])
    assert out["A.SZ"]["asks"] == [[11.0, 100]]
    assert out["A.SZ"]["ask_volumes"] == [100]
    assert out["A.SZ"]["bids"] == [[10.9, 200]]
    assert out["B.SZ"]["asks"] == [[12.0, 300]]
    assert out["B.SZ"]["bid_volumes"] == [400]
    assert out["B.SZ"]["timestamp"] == 1700000000000


def test_depth_empty_symbols_returns_empty(provider):
    assert provider.get_depth_batch([]) == {}


# ── 4. instruments ext 嵌套 ────────────────────────────────────
def test_instruments_renest_into_ext(provider):
    body = [{
        "symbol": "000001.SZ", "name": "平安银行", "code": "000001",
        "exchange": "SZSE", "region": "CN", "type": "stock",
        "listing_date": "1991-04-03", "total_shares": 19405918198.0,
        "float_shares": 19405918198.0, "tick_size": 0.01,
        "limit_up": 14.36, "limit_down": 10.2,
    }]
    _bind(provider, lambda request: httpx.Response(200, json=body))

    out = provider.get_instruments("stock")
    assert len(out) == 1
    item = out[0]
    assert item["symbol"] == "000001.SZ"
    assert item["name"] == "平安银行"
    # 维表同步只认 ext 里的字段, 扁平形状会被静默丢掉
    assert item["ext"]["listing_date"] == "1991-04-03"
    assert item["ext"]["tick_size"] == 0.01
    assert item["ext"]["limit_up"] == 14.36


def test_instruments_drops_absent_limits(provider):
    """中心 parquet 的 limit_up/limit_down 是未填充列 —— 不该搬成 None 传下去。"""
    body = [{
        "symbol": "920992.BJ", "name": "X", "code": "920992",
        "exchange": "BSE", "region": "CN", "type": "stock",
        "listing_date": "2022-10-18", "total_shares": 1.0,
        "float_shares": 1.0, "tick_size": 0.01,
    }]
    _bind(provider, lambda request: httpx.Response(200, json=body))

    ext = provider.get_instruments("stock")[0]["ext"]
    assert "limit_up" not in ext and "limit_down" not in ext
    assert ext["listing_date"] == "2022-10-18"


# ── daily 形状 ─────────────────────────────────────────────────
def test_daily_volume_is_int64(provider):
    rows = [{
        "symbol": "000001.SZ", "date": "2024-01-02",
        "open": 10.0, "high": 10.5, "low": 9.8, "close": 10.2,
        "volume": 12345.0, "amount": 1.2e8,
    }]
    _bind(provider, lambda request: httpx.Response(200, json=rows))

    df = provider.get_daily(["000001.SZ"], None, None)
    assert df.schema["volume"] == pl.Int64
    assert df.schema["date"] == pl.Date
    assert df["volume"][0] == 12345


def test_daily_no_symbols_yields_nothing(provider):
    _bind(provider, lambda request: httpx.Response(200, json=[]))
    assert provider.get_daily([], None, None).is_empty()

# ── 5. 指数实时快照 ────────────────────────────────────────────
def test_index_realtime_hits_dedicated_endpoint(provider):
    """指数在源侧是独立端点: 全市场快照 (/v1/realtime) 里根本没有指数代码。

    quote_service 用 getattr 鸭子类型探测, 缺这个方法时指数缓存恒空 ——
    盘中侧栏指数退化成上一交易日收盘, kline_index_enriched 也不再更新。
    """
    rows = [{"symbol": "000001.SH", "name": "上证指数", "last_price": 3476.9,
             "prev_close": 3476.4, "change_pct": 0.001}]
    seen = _bind(provider, lambda request: httpx.Response(200, json=rows))

    out = provider.get_realtime_indices(["000001.SH"])
    assert out == rows
    assert seen[0].url.path == "/v1/index_realtime"
    assert seen[0].url.params["symbols"] == "000001.SH"

def test_index_realtime_failure_returns_none_not_empty(provider):
    """None = 拉取失败 (上层保留上轮缓存), [] = 确实没数据。两者不能混淆。"""
    _bind(provider, lambda request: httpx.Response(503, text="上游不可用"))
    assert provider.get_realtime_indices(["000001.SH"]) is None

def test_index_realtime_empty_symbols_returns_empty(provider):
    assert provider.get_realtime_indices([]) == []


# ── 5. 整分区文件 (P2: iter_minute_files) ────────────────────────
def _parquet_bytes(rows: list[dict]) -> bytes:
    """造真 parquet 字节, 让 read_parquet 走真解析路径。"""
    import io

    buf = io.BytesIO()
    pl.DataFrame(rows).write_parquet(buf)
    return buf.getvalue()


def _minute_rows(symbols: list[str]) -> list[dict]:
    from datetime import datetime

    return [
        {"symbol": s, "datetime": datetime(2026, 8, 17, 9, 31),
         "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0,
         "volume": 1.0, "amount": 2.0}
        for s in symbols
    ]


def test_iter_minute_files_filters_and_yields(provider):
    """整文件下载后本地按 symbols 过滤, 一天一帧, 带日期。"""
    import hashlib

    body = _parquet_bytes(_minute_rows(["600519.SH", "000001.SZ"]))
    sha = hashlib.sha256(body).hexdigest()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/files"
        return httpx.Response(200, content=body, headers={"X-Content-SHA256": sha})

    _bind(provider, handler)
    out = list(provider.iter_minute_files(["2026-08-17"], ["600519.SH"]))

    assert len(out) == 1
    d, df = out[0]
    assert d == "2026-08-17"
    assert df.height == 1
    assert df["symbol"].to_list() == ["600519.SH"]
    # datetime 列保持 Datetime, 不因过滤退化成字符串
    assert str(df.schema["datetime"]).startswith("Datetime")


def test_iter_minute_files_sha_mismatch_skips_day(provider):
    """sha 不符 -> 不产出该日 (留给上层走 API 回退), 不抛。"""
    import hashlib

    body = _parquet_bytes(_minute_rows(["600519.SH"]))
    bad = "0" * 64  # 与真实的内容哈希不同

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"X-Content-SHA256": bad})

    _bind(provider, handler)
    out = list(provider.iter_minute_files(["2026-08-17"], ["600519.SH"]))
    assert out == []
    assert hashlib.sha256(body).hexdigest() != bad


def test_iter_minute_files_404_returns_nothing(provider):
    """中心没有该日分区是常态 (非交易日/未落盘), 直接跳过不报错。"""
    _bind(provider, lambda request: httpx.Response(404))
    assert list(provider.iter_minute_files(["2026-08-17"], ["600519.SH"])) == []


def test_iter_minute_files_skips_dates_missing_from_index(provider):
    """索引说没有的日期一个请求都不该发。

    中心分钟只有约 103 个分区, 客户端却按「1 年工作日」逐日盲发, 每一天浪费
    HEAD + GET 两次 404。这里断言: 索引里没有的日期连 /v1/files 都不碰。
    """
    body = _parquet_bytes(_minute_rows(["600519.SH"]))
    import hashlib

    sha = hashlib.sha256(body).hexdigest()
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/files/index":
            # 中心只有 08-17, 没有 08-18
            return httpx.Response(200, json={
                "dataset": "minute", "single": False,
                "dates": ["2026-08-17"], "latest": "2026-08-17",
            })
        asked.append(request.url.params.get("date", ""))
        return httpx.Response(200, content=body, headers={"X-Content-SHA256": sha})

    _bind(provider, handler)
    out = list(provider.iter_minute_files(
        ["2026-08-17", "2026-08-18", "2026-08-19"], ["600519.SH"],
    ))

    assert [d for d, _ in out] == ["2026-08-17"]
    # 只请求了索引里存在的那一天, 其余两天零请求
    assert asked == ["2026-08-17"]


def test_iter_minute_files_falls_back_to_blind_when_index_unavailable(provider):
    """索引挂了不能把整条回补路径打死 —— 退回原行为, 该发还得发。"""
    body = _parquet_bytes(_minute_rows(["600519.SH"]))
    import hashlib

    sha = hashlib.sha256(body).hexdigest()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/files/index":
            return httpx.Response(500, text="boom")
        return httpx.Response(200, content=body, headers={"X-Content-SHA256": sha})

    _bind(provider, handler)
    out = list(provider.iter_minute_files(["2026-08-17", "2026-08-18"], ["600519.SH"]))
    assert [d for d, _ in out] == ["2026-08-17", "2026-08-18"]


def test_iter_minute_files_auth_error_raises(provider):
    """鉴权失败是配置错误: 继续循环只会把每一天都失败一遍, 必须直接抛。"""
    _bind(provider, lambda request: httpx.Response(401, text="no"))
    with pytest.raises(ProviderRequestError, match="令牌"):
        list(provider.iter_minute_files(["2026-08-17", "2026-08-18"], ["600519.SH"]))


def test_iter_minute_files_empty_symbols_no_request(provider):
    seen = _bind(provider, lambda request: httpx.Response(500))
    assert list(provider.iter_minute_files(["2026-08-17"], [])) == []
    assert seen == []  # 一个请求都不该发


# ── 日K / 除权 / 财务 整文件路径 ──────────────────────────────────
def _daily_rows(symbols, day="2026-08-17"):
    import datetime as _dt
    return pl.DataFrame({
        "symbol": list(symbols), "date": [_dt.date(2026, 8, 17)] * len(symbols),
        "open": [1.0] * len(symbols), "high": [1.0] * len(symbols),
        "low": [1.0] * len(symbols), "close": [1.0] * len(symbols),
        "volume": [100] * len(symbols), "amount": [1.0] * len(symbols),
    })


def test_iter_daily_files_filters_and_keeps_int_volume(provider, monkeypatch):
    p = provider
    df = _daily_rows(["600519.SH", "000001.SZ"]).with_columns(pl.col("volume").cast(pl.Float64))
    monkeypatch.setattr(p, "_fetch_partition", lambda _ds, _d, _a: df)
    got = list(p.iter_daily_files(["2026-08-17"], ["600519.SH"]))
    assert len(got) == 1
    assert got[0][1]["symbol"].to_list() == ["600519.SH"]
    # 落盘契约: volume 整数手, 别让 float 漏进分区
    assert got[0][1].schema["volume"] == pl.Int64


def test_iter_daily_files_missing_column_falls_back(provider, monkeypatch):
    """中心 schema 漂移 (缺 open) → 该日回退 API, 不产出缺列帧。"""
    p = provider
    df = _daily_rows(["600519.SH"]).drop("open")
    monkeypatch.setattr(p, "_fetch_partition", lambda _ds, _d, _a: df)
    assert list(p.iter_daily_files(["2026-08-17"], ["600519.SH"])) == []

def test_available_dates_cached_per_dataset(provider, monkeypatch):
    """日期清单按数据集缓存 —— 回补按年切段, 每段重下 300KB 清单是纯浪费。"""
    p = provider
    calls = {"n": 0}

    def _fetch(dataset, **_kw):
        calls["n"] += 1
        return {"2026-08-17"}

    monkeypatch.setattr(p, "_fetch_available_dates", _fetch)
    assert p._available_dates("daily") == {"2026-08-17"}
    assert p._available_dates("daily") == {"2026-08-17"}
    assert calls["n"] == 1
    p._available_dates("minute")
    assert calls["n"] == 2  # 不同数据集另算一份


def test_get_adj_factors_prefers_single_file(provider, monkeypatch):
    import datetime as _dt
    p = provider
    df = pl.DataFrame({
        "symbol": ["600519.SH", "000001.SZ"],
        "trade_date": [_dt.date(2026, 8, 17)] * 2,
        "ex_factor": [1.0, 2.0],
    })
    monkeypatch.setattr(p, "_fetch_single_file", lambda _ds, table=None: df)
    monkeypatch.setattr(p, "_rows", lambda *_a, **_k: pytest.fail("不该回退 API"))
    out = p.get_adj_factors(["600519.SH"], None, None)
    assert out.height == 1
    assert set(out.columns) <= set(center_mod._ADJ_SCHEMA)
    assert out["trade_date"].dtype == pl.Date


def test_get_adj_factors_falls_back_to_api(provider, monkeypatch):
    p = provider
    monkeypatch.setattr(p, "_fetch_single_file", lambda _ds, table=None: None)
    monkeypatch.setattr(p, "_rows", lambda *_a, **_k: [])
    out = p.get_adj_factors(["600519.SH"], None, None)
    assert out.is_empty()
    assert list(out.columns) == list(center_mod._ADJ_SCHEMA)


def test_get_financials_prefers_single_file(provider, monkeypatch):
    p = provider
    df = pl.DataFrame({"symbol": ["600519.SH", "000001.SZ"], "revenue": [1.0, 2.0]})
    monkeypatch.setattr(p, "_fetch_single_file", lambda _ds, table=None: df)
    monkeypatch.setattr(p, "_rows", lambda *_a, **_k: pytest.fail("不该回退 API"))
    out = p.get_financials("income", ["000001.SZ"])
    assert out["symbol"].to_list() == ["000001.SZ"]


def test_fetch_single_file_sha_mismatch_returns_none(provider, monkeypatch):
    p = provider
    body = _parquet_bytes(_daily_rows(["600519.SH"]))
    _bind(p, lambda _r: httpx.Response(200, content=body,
                                       headers={"X-Content-SHA256": "deadbeef"}))
    assert p._fetch_single_file("adj_factor") is None


def test_fetch_single_file_401_raises(provider, monkeypatch):
    p = provider
    _bind(p, lambda _r: httpx.Response(401, text="no"))
    with pytest.raises(Exception, match="令牌"):
        p._fetch_single_file("adj_factor")


# ── 6. ETF/指数分区: 规范 dataset 名, 不传 asset, 不串资产 ──────────
def test_canonical_dataset_mapping():
    from app.plugins.center.provider import _canonical_dataset as c

    assert c("daily", "stock") == "daily"
    assert c("daily", None) == "daily"
    assert c("daily", "etf") == "daily_etf"
    assert c("daily", "index") == "daily_index"
    assert c("minute", "stock") == "minute"
    assert c("minute", "etf") == "minute_etf"
    assert c("minute", "index") == "minute_index"
    # 单文件表不参与整分区规范化
    assert c("adj_factor", "etf") == "adj_factor"


def test_fetch_partition_etf_minute_uses_canonical_name(provider, monkeypatch):
    """ETF 分钟必须请求 dataset=minute_etf 且不带 asset —— 否则会拉到股票分钟。"""
    import hashlib

    p = provider
    body = _parquet_bytes(_minute_rows(["600519.SH"]))
    sha = hashlib.sha256(body).hexdigest()
    monkeypatch.setattr(p, "_peer_partition", lambda *a, **k: None)
    seen = _bind(
        p, lambda _r: httpx.Response(200, content=body, headers={"X-Content-SHA256": sha}),
    )
    assert p._fetch_partition("minute", "2026-08-17", "etf") is not None
    assert seen[0].url.params["dataset"] == "minute_etf"
    assert "asset" not in seen[0].url.params


def test_fetch_partition_index_daily_uses_canonical_name(provider, monkeypatch):
    import hashlib

    p = provider
    body = _parquet_bytes(_daily_rows(["000300.SH"]))
    sha = hashlib.sha256(body).hexdigest()
    monkeypatch.setattr(p, "_peer_partition", lambda *a, **k: None)
    seen = _bind(
        p, lambda _r: httpx.Response(200, content=body, headers={"X-Content-SHA256": sha}),
    )
    assert p._fetch_partition("daily", "2026-08-17", "index") is not None
    assert seen[0].url.params["dataset"] == "daily_index"


def test_peer_partition_covers_etf_index_but_not_index_minute(provider, monkeypatch):
    """ETF 日K 走对等; 指数分钟无全市场分区, 不选源 (防止串到股票分钟)。"""
    import hashlib

    from app.services import peer_source

    p = provider
    body = _parquet_bytes(_daily_rows(["510300.SH"]))
    sha = hashlib.sha256(body).hexdigest()
    calls: list[tuple[str, str]] = []

    def fake_pick(dataset, date):
        calls.append((dataset, date))
        return "http://peer.test"

    def fake_fetch(_base, _dataset, _date):
        return httpx.Response(200, content=body, headers={"X-Content-SHA256": sha})

    monkeypatch.setattr(peer_source, "pick_peer", fake_pick)
    monkeypatch.setattr(peer_source, "fetch_partition", fake_fetch)

    df = p._peer_partition("daily_etf", "2026-08-17", "etf")
    assert df is not None and calls[-1] == ("daily_etf", "2026-08-17")
    n = len(calls)
    assert p._peer_partition("minute_index", "2026-08-17", "index") is None
    assert len(calls) == n  # 没有再多打一次候选
