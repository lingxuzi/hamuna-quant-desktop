"""交易日探针 (trading_day oracle) 与两个消费方接入的测试。

不依赖真实网络: 探测函数 (_probe_calendar_provider / _probe_internal) 全部 monkeypatch。
覆盖: 周末零成本直判、中心日历权威、分钟K兜底、失败/未知 → None、
TTL 缓存、实时行情门控与分钟增量 gate_reason 的 holiday 分支。
"""

from __future__ import annotations

from datetime import date, datetime, time as dt_time, timezone, timedelta

import polars as pl
import pytest

from app.services import trading_day
from app.services.trading_day import is_trading_day, reset_cache

CN = timezone(timedelta(hours=8))


@pytest.fixture(autouse=True)
def _clean_cache():
    reset_cache()
    yield
    reset_cache()


def _boom_probe(now):
    raise AssertionError("不应探测")


def _patch_calendar(monkeypatch, fn):
    """把中心日历探针换成 fn(now) (探测链只剩这一条日历入口)。"""
    monkeypatch.setattr(trading_day, "_probe_calendar_provider", lambda now, name: fn(now))

def _no_probes(monkeypatch):
    """探测函数替换为爆炸 — 用于验证未被打到。"""
    _patch_calendar(monkeypatch, _boom_probe)
    monkeypatch.setattr(trading_day, "_probe_internal", _boom_probe)


def _eltdx_bars(monkeypatch, rows, *, exc: Exception | None = None) -> list:
    """把 eltdx provider 的分钟 K 换成假实现, 返回调用记录。"""
    from app.data_providers import custom as custom_sources

    calls: list = []

    class _Provider:
        def get_minute(self, symbols, start_time=None, end_time=None,
                       asset_type="stock", freq="1m", on_chunk_done=None):
            calls.append((symbols, start_time, end_time))
            if exc is not None:
                raise exc
            return pl.DataFrame({"datetime": list(rows)})

    monkeypatch.setattr(custom_sources, "get_provider", lambda name: _Provider())
    return calls


# ---- 周末零成本直判 ----

def test_weekend_returns_false_without_probing(monkeypatch):
    sat = datetime(2026, 8, 29, 10, 0, tzinfo=CN)  # 周六
    sun = datetime(2026, 8, 30, 10, 0, tzinfo=CN)  # 周日
    _no_probes(monkeypatch)
    assert is_trading_day(sat) is False
    assert is_trading_day(sun) is False


# ---- 探测链优先级 ----

def test_center_calendar_is_authoritative_even_before_open(monkeypatch):
    """中心日历结论无时段依赖: 开盘缓冲窗内也直接生效。"""
    holiday_mon = datetime(2026, 9, 7, 9, 31, tzinfo=CN)  # 周一 (缓冲窗内)
    _patch_calendar(monkeypatch, lambda now: False)
    assert is_trading_day(holiday_mon) is False



def test_all_probes_unknown_returns_none(monkeypatch):
    monday = datetime(2026, 9, 7, 10, 0, tzinfo=CN)
    _patch_calendar(monkeypatch, lambda now: None)
    monkeypatch.setattr(trading_day, "_probe_internal", lambda now: None)
    assert is_trading_day(monday) is None


# ---- 分钟K 兜底 (中心日历缺当日时) ----

def test_center_calendar_skips_minute_fallback(monkeypatch):
    """中心日历可用时不打分钟K: 日历无需兜底, 省一次请求。"""
    monday = datetime(2026, 9, 7, 10, 0, tzinfo=CN)
    _patch_calendar(monkeypatch, lambda now: True)
    monkeypatch.setattr(trading_day, "_probe_internal", _boom_probe)
    assert is_trading_day(monday) is True


def test_eltdx_fallback_trading_day_has_minute_bar(monkeypatch):
    """今天窗口内有 1m K → 开过盘 → 交易日。"""
    monday = datetime(2026, 9, 7, 10, 0, tzinfo=CN)
    _patch_calendar(monkeypatch, lambda now: None)
    calls = _eltdx_bars(monkeypatch, [datetime(2026, 9, 7, 9, 31)])
    assert is_trading_day(monday) is True
    symbols, start, end = calls[0]
    assert symbols == [trading_day._CALENDAR_SYMBOL]
    assert start.hour == 0 and start.minute == 0  # 窗口从今天零点起
    assert end == monday


def test_eltdx_fallback_no_minute_bar_after_open_is_holiday(monkeypatch):
    """过了开盘缓冲仍无 1m K → 今天没交易 → 休市。"""
    monday = datetime(2026, 9, 7, 10, 0, tzinfo=CN)
    _patch_calendar(monkeypatch, lambda now: None)
    _eltdx_bars(monkeypatch, [])
    assert is_trading_day(monday) is False


def test_eltdx_fallback_no_minute_bar_before_open_is_unknown(monkeypatch):
    """开盘缓冲期内无 1m K 无法区分「未开盘」与「休市」→ 未知 (不误停轮询)。"""
    monday = datetime(2026, 9, 7, 9, 31, tzinfo=CN)
    _patch_calendar(monkeypatch, lambda now: None)
    _eltdx_bars(monkeypatch, [])
    assert is_trading_day(monday) is None


def test_eltdx_fallback_failure_is_unknown(monkeypatch):
    """分钟K 拉取失败 → 未知, 不上抛 (错误结论会停掉全市场轮询)。"""
    monday = datetime(2026, 9, 7, 10, 0, tzinfo=CN)
    _patch_calendar(monkeypatch, lambda now: None)
    _eltdx_bars(monkeypatch, [], exc=RuntimeError("网络不通"))
    assert is_trading_day(monday) is None


def test_eltdx_probe_timeout_does_not_block_caller(monkeypatch):
    """建连卡住 (选主机超时) → 主线程按未知返回, 不拖住轮询线程。"""
    import time as _t

    from app.data_providers import custom as custom_sources

    monday = datetime(2026, 9, 7, 10, 0, tzinfo=CN)
    _patch_calendar(monkeypatch, lambda now: None)
    monkeypatch.setattr(trading_day, "_INTERNAL_PROBE_TIMEOUT_S", 0.05)

    class _Slow:
        def get_minute(self, *args, **kwargs):
            _t.sleep(2)
            return pl.DataFrame({"datetime": []})

    monkeypatch.setattr(custom_sources, "get_provider", lambda name: _Slow())
    assert is_trading_day(monday) is None


def test_concurrent_cold_oracle_requests_share_one_upstream_probe(monkeypatch):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    barrier = threading.Barrier(20)
    calls = []
    monday = datetime(2026, 9, 7, 10, 0, tzinfo=CN)

    def probe(now):
        calls.append(1)
        time.sleep(0.05)
        return False

    _patch_calendar(monkeypatch, probe)

    def request(_):
        barrier.wait(3)
        return is_trading_day(monday)

    with ThreadPoolExecutor(20) as pool:
        assert list(pool.map(request, range(20))) == [False] * 20
    assert calls == [1]


def test_slow_oracle_followers_degrade_to_unknown_without_duplicate_probes(monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    entered, release = threading.Event(), threading.Event()
    calls = []
    monday = datetime(2026, 9, 7, 10, 0, tzinfo=CN)

    def probe(now):
        calls.append(1)
        entered.set()
        assert release.wait(3)
        return False

    _patch_calendar(monkeypatch, probe)
    with ThreadPoolExecutor(1) as pool:
        owner = pool.submit(is_trading_day, monday)
        assert entered.wait(1)
        try:
            assert is_trading_day(monday) is None
            assert calls == [1]
        finally:
            release.set()
        assert owner.result(1) is False
    assert is_trading_day(monday) is False


# ---- TTL 缓存 ----

def test_verdict_cached_within_ttl(monkeypatch):
    monday = datetime(2026, 9, 7, 10, 0, tzinfo=CN)
    calls = {"n": 0}

    def _counting_probe(now):
        calls["n"] += 1
        return True

    _patch_calendar(monkeypatch, _counting_probe)
    assert is_trading_day(monday) is True
    assert is_trading_day(monday) is True
    assert is_trading_day(monday) is True
    assert calls["n"] == 1  # 命中缓存, 只探一次


def test_unknown_verdict_retries_after_short_ttl(monkeypatch):
    monday = datetime(2026, 9, 7, 10, 0, tzinfo=CN)
    calls = {"n": 0}

    def _counting_probe(now):
        calls["n"] += 1
        return None

    _patch_calendar(monkeypatch, _counting_probe)
    monkeypatch.setattr(trading_day, "_probe_internal", lambda now: None)
    assert is_trading_day(monday) is None
    # 手动把缓存时间拨回 10 分钟前 (超过 unknown TTL 300s) → 重探
    with trading_day._CACHE_LOCK:
        trading_day._CACHE.probed_at -= 600
    assert is_trading_day(monday) is None
    assert calls["n"] == 2


# ---- 消费方 1: 实时行情门控 ----

def test_quote_service_holiday_gate_blocks_polling(monkeypatch):
    from app.services.quote_service import QuoteService

    qs = QuoteService()
    monkeypatch.setattr(trading_day, "is_trading_day", lambda now=None: False)
    assert qs._should_poll_for_phase("morning") is False
    assert qs._should_poll_for_phase("preopen") is False
    # final 定版同样被剔除: 休市日没有需要定版的当日行情
    assert qs._should_poll_for_phase("close_final") is False


def test_quote_service_polls_when_trading_or_unknown(monkeypatch):
    from app.services.quote_service import QuoteService

    qs = QuoteService()
    monkeypatch.setattr(trading_day, "is_trading_day", lambda now=None: True)
    assert qs._should_poll_for_phase("morning") is True
    # 未知 → 维持现状 (周几近似)
    monkeypatch.setattr(trading_day, "is_trading_day", lambda now=None: None)
    assert qs._should_poll_for_phase("morning") is True


# ---- 消费方 2: 分钟增量 gate_reason ----

def _minute_service(monkeypatch):
    from app.services.minute_refresh import MinuteRefreshService

    svc = MinuteRefreshService.__new__(MinuteRefreshService)
    svc._app_state = None
    monkeypatch.setattr(
        "app.services.minute_refresh.preferences.get_minute_refresh_enabled",
        lambda: True,
    )
    monkeypatch.setattr(svc, "capability_ok", lambda: True)
    return svc


def test_minute_refresh_gate_returns_holiday(monkeypatch):
    """周几+时段门控放行 (周一盘中) 但探针判休市 → holiday。"""
    svc = _minute_service(monkeypatch)
    monday_1030 = datetime(2026, 9, 7, 10, 30, tzinfo=CN)
    monkeypatch.setattr(
        "app.services.minute_refresh._in_continuous_session", lambda now=None: True
    )
    monkeypatch.setattr(trading_day, "is_trading_day", lambda now=None: False)
    assert svc._gate_reason() == "holiday"


def test_minute_refresh_gate_passes_when_trading(monkeypatch):
    svc = _minute_service(monkeypatch)
    monkeypatch.setattr(
        "app.services.minute_refresh._in_continuous_session", lambda now=None: True
    )
    monkeypatch.setattr(trading_day, "is_trading_day", lambda now=None: True)
    assert svc._gate_reason() is None


# ---- 中心日历解析 ----

def test_center_provider_parses_days_list(monkeypatch):
    from app.plugins.center import provider as center_provider

    class _P(center_provider.CenterProvider):
        def _get(self, path, params):
            assert path == "/v1/trading_calendar"
            return {"today": "2026-09-07", "is_trading_day": True,
                    "days": ["2026-09-04", "2026-09-07"]}

    assert _P().trading_days() == {date(2026, 9, 4), date(2026, 9, 7)}

def test_unknown_verdict_is_cached_within_short_ttl(monkeypatch):
    """未知结论也要按 _TTL_UNKNOWN_S 缓存: 轮询每拍重探会重复打 tickflow 请求。"""
    monday = datetime(2026, 9, 7, 10, 0, tzinfo=CN)
    calls = {"calendar": 0}

    def _calendar(now):
        calls["calendar"] += 1
        return None

    _patch_calendar(monkeypatch, _calendar)
    monkeypatch.setattr(trading_day, "_probe_internal", lambda now: None)

    assert is_trading_day(monday) is None
    assert is_trading_day(monday) is None
    assert is_trading_day(monday) is None
    assert calls == {"calendar": 1}
