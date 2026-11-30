"""ElTdxProvider 契约与单位标准化测试。

不联网: 用假 ElTdxClient 回放 eltdx 的返回形状 (KlineBar / RealtimeRankRow /
QuoteRefreshRecord / CapitalChange), 钉住三件最容易悄悄坏掉的事:

1. 单位口径 —— volume_lots 已是手 (不再 ÷100)、amount 元直通、时间戳剥 tz。
2. c1..c4 匿名列语义 —— 每 10 股口径 ÷10, 配股价不归一。
3. 并发模型 —— 不再 fork 连接, 所有标的共用同一个池化 client。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.plugins.eltdx import provider as ep
from app.plugins.eltdx.client import ElTdxError, from_eltdx, to_eltdx
from app.plugins.eltdx.provider import ElTdxProvider


# ---------------------------------------------------------------- fakes
def _bar(d: date, *, o=10.0, h=11.0, low=9.0, c=10.5, vol=1000.0, amount=1_000_000.0):
    """KlineBar ── 时间是带 +08:00 的 datetime, volume_lots 已是手。"""
    from app.market_time import CN_TZ
    return SimpleNamespace(
        time=datetime(d.year, d.month, d.day, tzinfo=CN_TZ),
        open=o, high=h, low=low, close=c, volume_lots=vol, amount=amount,
    )


def _snapshot(full_code, *, last=10.0, prev=9.8, vol=1000.0, amount=None, name="X",
              o=9.9, h=10.1, low=9.7):
    """RealtimeRankRow ── raw 是 CategoryQuoteRecord, 顶层字段优先。"""
    raw = SimpleNamespace(pre_close_price=prev, open_price=o, high_price=h,
                          low_price=low, total_hand=vol, amount=amount)
    return SimpleNamespace(full_code=full_code, name=name, last_price=last,
                           pre_close=prev, volume_hand=vol,
                           amount=amount, raw=raw)


def _change(d: date, *, c1=0.0, c2=0.0, c3=0.0, c4=0.0, category=1):
    """CapitalChange ── c1..c4 是每 10 股口径的匿名列。"""
    return SimpleNamespace(category_raw=category, date=d, c1_value=c1,
                           c2_value=c2, c3_value=c3, c4_value=c4)


class _FakeClient:
    """预置返回值; 记录调用供参数断言。所有调用都落在同一个实例上 (无 fork)。"""

    def __init__(self):
        self.bars_by_symbol: dict[str, list] = {}
        self.bar_error: Exception | None = None
        self.kline_calls: list[dict] = []
        self.client_ids: list[int] = []
        self.rank_rows: list = []
        self.snapshot_rows: list = []
        self.depth_rows: list = []
        self.changes: dict[str, object] = {}
        self.codes: list[str] = []
        self.prepare_calls = 0
        self.closed = False

    def prepare(self):
        self.prepare_calls += 1

    def close(self):
        self.closed = True

    def kline(self, symbol, *, period_name, count, all_pages=False):
        self.kline_calls.append({"symbol": symbol, "period": period_name,
                                 "count": count, "all_pages": all_pages})
        self.client_ids.append(id(self))
        if self.bar_error:
            raise self.bar_error
        return list(self.bars_by_symbol.get(symbol, []))

    def close_map(self, symbol, *, count):
        return {b.time.date(): b.close for b in self.kline(symbol, period_name="day", count=count)}

    def rank_snapshot(self, category="沪深A股", count=6000):
        return list(self.rank_rows)

    def snapshots(self, symbols):
        return list(self.snapshot_rows)

    def depth(self, symbols):
        return list(self.depth_rows)

    def capital_changes(self, symbol):
        item = self.changes.get(symbol, [])
        if isinstance(item, Exception):
            raise item
        return list(item)

    def all_stocks(self):
        return list(self.codes)

    def index_codes(self):
        return list(self.codes)

    def etf_codes(self):
        return list(self.codes)

    def st(self):
        return set()

    def suspended(self):
        return set()


@pytest.fixture
def provider():
    fake = _FakeClient()
    p = ElTdxProvider()
    p._client = fake
    return p, fake


class _KlinePage:
    """bars.get 返回的页 —— provider 只取 .bars。"""

    def __init__(self, bars):
        self.bars = bars


# ---------------------------------------------------------------- 符号映射
def test_symbol_roundtrip_covers_all_three_exchanges():
    for symbol, full in (("600519.SH", "sh600519"), ("000001.SZ", "sz000001"),
                         ("920374.BJ", "bj920374")):
        assert to_eltdx(symbol) == full
        assert from_eltdx(full) == symbol


def test_symbol_parsing_rejects_bare_code_and_guesses_nothing():
    """裸码按代码段猜市场会静默取错票 (债券段沪深重叠) —— 必须显式失败。"""
    for bad in ("600519", "", "600519.HK", "60051.SH", "abcdea.SH"):
        with pytest.raises(ElTdxError):
            to_eltdx(bad)
    assert from_eltdx("xx600519") is None
    assert from_eltdx("sh60051") is None


# ---------------------------------------------------------------- daily
def test_daily_volume_lots_is_passthrough_not_divided_by_100(provider):
    """★ 与 easytdx 的差异点: eltdx 的 volume_lots 已经是手。"""
    p, fake = provider
    fake.bars_by_symbol["600519.SH"] = [_bar(date(2026, 11, 6), vol=42847.0)]
    df = p.get_daily(["600519.SH"], None, datetime(2026, 11, 6))
    assert df["volume"].to_list() == [42847]


def test_daily_keeps_raw_unadjusted_ohlc(provider):
    p, fake = provider
    fake.bars_by_symbol["600519.SH"] = [
        _bar(date(2026, 11, 6), o=1450.0, h=1457.72, low=1436.0, c=1453.0)]
    row = p.get_daily(["600519.SH"], None, datetime(2026, 11, 6)).to_dicts()[0]
    assert (row["open"], row["high"], row["low"], row["close"]) == (1450.0, 1457.72, 1436.0, 1453.0)
    assert row["amount"] == 1_000_000.0  # 元直通


def test_daily_date_range_filter(provider):
    p, fake = provider
    fake.bars_by_symbol["000001.SZ"] = [
        _bar(date(2026, 10, 30)), _bar(date(2026, 11, 2)), _bar(date(2026, 11, 6))]
    df = p.get_daily(["000001.SZ"], datetime(2026, 11, 1), datetime(2026, 11, 5))
    assert df["date"].to_list() == [date(2026, 11, 2)]


def test_daily_requests_max_count_and_day_period(provider):
    p, fake = provider
    p.get_daily(["600519.SH"], None, datetime(2026, 11, 6))
    assert fake.kline_calls[0]["count"] == ep._DAILY_MAX_COUNT
    assert fake.kline_calls[0]["period"] == "day"


def test_kline_opens_all_pages_when_count_exceeds_800():
    """单页上限 800, 超了不翻页库直接 ValueError —— 分页逻辑在 client 层。"""
    from app.plugins.eltdx.client import ElTdxClient

    seen: list[dict] = []

    class _Bars:
        def get(self, code, **kwargs):
            seen.append(kwargs)
            return SimpleNamespace(bars=[])

    client = ElTdxClient()
    client._client = SimpleNamespace(bars=_Bars(), close=lambda: None)
    client.kline("600519.SH", period_name="day", count=6000)
    assert seen[0]["all_pages"] is True

    client.kline("600519.SH", period_name="1m", count=240)
    assert seen[1]["all_pages"] is False
    assert seen[1]["adjust"] is None  # 锁定原始价, 前复权交给本地因子链


def test_daily_symbol_failure_yields_empty_frame_not_raise(provider):
    p, fake = provider
    fake.bar_error = ElTdxError("节点断连")
    df = p.get_daily(["600519.SH"], None, datetime(2026, 11, 6))
    assert df.is_empty() and df.columns == list(ep._DAILY_SCHEMA)


def test_daily_batches_symbols_into_frames(monkeypatch, provider):
    """帧数 = 标的数 / 每帧标的数 —— 落盘小文件数随之收敛。"""
    p, fake = provider
    monkeypatch.setattr(ep, "_DAILY_FRAME_SYMBOLS", 3)
    syms = [f"{600000 + i:06d}.SH" for i in range(7)]
    for s in syms:
        fake.bars_by_symbol[s] = [_bar(date(2026, 11, 6))]

    frames = list(p.iter_daily(syms, datetime(2026, 11, 6), datetime(2026, 11, 6)))

    assert [f.height for f in frames] == [3, 3, 1]
    assert frames[0].columns == list(ep._DAILY_SCHEMA)


def test_concurrency_shares_one_pooled_client(provider):
    """★ 与 easytdx 的差异点: 不再 fork 连接 —— eltdx Client 自带连接池。"""
    p, fake = provider
    syms = [f"{600000 + i:06d}.SH" for i in range(6)]
    for s in syms:
        fake.bars_by_symbol[s] = [_bar(date(2026, 11, 6))]

    list(p.iter_daily(syms, datetime(2026, 11, 6), datetime(2026, 11, 6)))

    assert len(set(fake.client_ids)) == 1
    assert fake.prepare_calls >= 1  # 并发前只选优一次主机


def test_daily_progress_callback_counts_every_symbol(provider):
    p, fake = provider
    syms = [f"{600000 + i:06d}.SH" for i in range(5)]
    for s in syms:
        fake.bars_by_symbol[s] = [_bar(date(2026, 11, 6))]
    seen: list[tuple[int, int]] = []

    list(p.iter_daily(syms, datetime(2026, 11, 6), datetime(2026, 11, 6),
                      on_chunk_done=lambda cur, tot: seen.append((cur, tot))))

    assert [cur for cur, _ in seen] == [1, 2, 3, 4, 5]
    assert all(tot == len(syms) for _, tot in seen)


def test_daily_one_symbol_failure_does_not_drop_others(provider):
    p, fake = provider
    syms = ["600000.SH", "600001.SH", "600002.SH"]
    for s in syms:
        fake.bars_by_symbol[s] = [_bar(date(2026, 11, 6))]

    def kline(symbol, *, period_name, count, all_pages=False):
        if symbol == "600001.SH":
            raise ElTdxError("节点断连")
        return fake.bars_by_symbol[symbol]

    fake.kline = kline
    df = p.get_daily(syms, datetime(2026, 11, 6), datetime(2026, 11, 6))

    assert set(df["symbol"].to_list()) == {"600000.SH", "600002.SH"}


def test_daily_iter_reports_symbol_failure(provider):
    """单票失败经 on_symbol_failed 上报, 上层据此上浮 stage_error。"""
    p, fake = provider
    syms = ["600000.SH", "600001.SH"]
    for s in syms:
        fake.bars_by_symbol[s] = [_bar(date(2026, 11, 6))]

    def kline(symbol, *, period_name, count, all_pages=False):
        if symbol == "600001.SH":
            raise ElTdxError("节点断连")
        return fake.bars_by_symbol[symbol]

    fake.kline = kline
    failed: list[tuple[str, str]] = []

    frames = list(p.iter_daily(
        syms, datetime(2026, 11, 6), datetime(2026, 11, 6),
        on_symbol_failed=lambda symbol, reason: failed.append((symbol, reason)),
    ))

    assert [s for s, _ in failed] == ["600001.SH"]
    assert set(frames[0]["symbol"].to_list()) == {"600000.SH"}


def test_daily_keeps_input_symbol_order(provider):
    """并发完成顺序是乱的, 落盘顺序必须跟输入一致。"""
    p, fake = provider
    syms = [f"{600000 + i:06d}.SH" for i in range(8)]
    for s in syms:
        fake.bars_by_symbol[s] = [_bar(date(2026, 11, 6))]

    df = p.get_daily(syms, datetime(2026, 11, 6), datetime(2026, 11, 6))

    assert df["symbol"].to_list() == syms


# ---------------------------------------------------------------- adj_factor
def test_adj_factor_matches_exchange_formula(provider):
    """每 10 股派 10 元 → 每股 1 元 → 参考价 9.00 → 因子 10/9。"""
    p, fake = provider
    fake.changes["600000.SH"] = [_change(date(2026, 6, 26), c1=10.0)]
    fake.bars_by_symbol["600000.SH"] = [
        _bar(date(2026, 6, 25), c=10.0), _bar(date(2026, 6, 26), o=9.0, c=9.05)]

    row = p.get_adj_factors(["600000.SH"], datetime(2026, 6, 1),
                            datetime(2026, 6, 30)).to_dicts()[0]

    assert row["trade_date"] == date(2026, 6, 26)
    assert row["ex_factor"] == pytest.approx(10.0 / 9.0)
    assert row["dividend"] == pytest.approx(1.0)  # 10 元/10 股 → 1 元/股
    assert row["prev_close"] == 10.0


def test_adj_factor_divides_each_anonymous_column_by_ten(provider):
    """c1/c3/c4 是每 10 股口径 → ÷10; c2 是配股价, 不归一。"""
    p, fake = provider
    fake.changes["600000.SH"] = [_change(date(2026, 6, 26), c1=3.0, c2=5.5, c3=3.0, c4=2.0)]
    fake.bars_by_symbol["600000.SH"] = [
        _bar(date(2026, 6, 25), c=20.0), _bar(date(2026, 6, 26), c=15.0)]

    row = p.get_adj_factors(["600000.SH"], datetime(2026, 6, 1),
                            datetime(2026, 6, 30)).to_dicts()[0]

    assert row["dividend"] == pytest.approx(0.3)
    assert row["bonus"] == pytest.approx(0.3)
    assert row["allot"] == pytest.approx(0.2)
    assert row["allot_price"] == pytest.approx(5.5)  # 价格列不参与 ÷10
    # 交易所公式 (P - D + AR·AP) / (1 + S + AR) = (20 - 0.3 + 0.2×5.5) / 1.5
    expected_ref = round((20.0 - 0.3 + 0.2 * 5.5) / (1 + 0.3 + 0.2) + 1e-9, 2)
    assert expected_ref == pytest.approx(13.87)
    assert row["ex_factor"] == pytest.approx(20.0 / expected_ref)


def test_adj_factor_drops_limit_violating_event(provider):
    """错误事件会让复权后除权日涨跌幅超板限 → 自检剔除。"""
    p, fake = provider
    fake.changes["600000.SH"] = [_change(date(2026, 6, 26), c1=50.0)]
    fake.bars_by_symbol["600000.SH"] = [
        _bar(date(2026, 6, 25), c=10.0), _bar(date(2026, 6, 26), c=10.0)]
    assert p.get_adj_factors(["600000.SH"], datetime(2026, 6, 1),
                             datetime(2026, 6, 30)).is_empty()


def test_adj_factor_ignores_non_xdxr_category(provider):
    p, fake = provider
    fake.changes["600000.SH"] = [_change(date(2026, 6, 26), c1=10.0, category=2)]
    fake.bars_by_symbol["600000.SH"] = [_bar(date(2026, 6, 25), c=10.0)]
    assert p.get_adj_factors(["600000.SH"], None, datetime(2026, 6, 30)).is_empty()


def test_adj_factor_event_error_propagates(provider):
    """事件接口失败不得当成「该股无除权」——必须上抛让任务层标记失败。"""
    p, fake = provider
    fake.changes["600000.SH"] = ElTdxError("capital_changes 超时")
    with pytest.raises(ElTdxError):
        p.get_adj_factors(["600000.SH"], None, datetime(2026, 6, 30))


def test_adj_factor_skips_unparsable_symbol_instead_of_aborting(provider):
    """代码缺后缀是调用方的数据问题, 不能让整轮全市场除权失败。"""
    p, fake = provider
    fake.changes["600000.SH"] = [_change(date(2026, 6, 26), c1=10.0)]
    fake.bars_by_symbol["600000.SH"] = [
        _bar(date(2026, 6, 25), c=10.0), _bar(date(2026, 6, 26), o=9.0, c=9.05)]

    df = p.get_adj_factors(["600000", "600000.SH"], datetime(2026, 6, 1),
                           datetime(2026, 6, 30))

    assert df["symbol"].to_list() == ["600000.SH"]


# ---------------------------------------------------------------- realtime
def test_realtime_change_pct_is_decimal_and_volume_is_lots(provider):
    p, fake = provider
    fake.rank_rows = [_snapshot("sh600519", last=11.0, prev=10.0, vol=42847.0)]

    rec = p.get_realtime()[0]

    assert rec["symbol"] == "600519.SH"
    assert rec["volume"] == 42847  # 手直通, 不再 ÷100
    assert rec["change_pct"] == pytest.approx(0.1)  # 小数制, 不乘 100


def test_realtime_drops_zero_price_rows(provider):
    """停牌/未上市票快照 OHLC 全 0 → 会算出 -100% 的假跌停, 视为无行情剔除。"""
    p, fake = provider
    fake.rank_rows = [_snapshot("sh600519", last=10.0), _snapshot("sh688496", last=0.0)]
    assert [r["symbol"] for r in p.get_realtime()] == ["600519.SH"]


def test_realtime_dedupes_duplicate_symbols(provider):
    """分类榜偶发同一标的多行 → 不去重会在下游 join 里平方放大。"""
    p, fake = provider
    fake.rank_rows = [_snapshot("sh600519", last=10.0), _snapshot("sh600519", last=10.5)]
    assert len(p.get_realtime()) == 1


def test_realtime_keeps_bj_rows(provider):
    p, fake = provider
    fake.rank_rows = [_snapshot("bj920374", last=12.0)]
    assert p.get_realtime()[0]["symbol"] == "920374.BJ"


def test_realtime_soft_failure_returns_empty_list(provider):
    p, fake = provider

    def boom(*a, **k):
        raise ElTdxError("节点断连")

    fake.rank_snapshot = boom
    assert p.get_realtime() == []


def test_realtime_indices_failure_returns_none_to_keep_cache(provider):
    p, fake = provider

    def boom(*a, **k):
        raise ElTdxError("节点断连")

    fake.snapshots = boom
    assert p.get_realtime_indices(["000001.SH"]) is None
    assert p.get_realtime_indices([]) == []


# ---------------------------------------------------------------- depth5
def test_depth_batch_returns_full_five_levels(provider):
    """★ 与 easytdx 的差异点: eltdx 原生给全 5 档, 不再只有买一/卖一。"""
    p, fake = provider
    bids = [SimpleNamespace(price=10.0 - i / 100, volume=100.0 + i) for i in range(5)]
    asks = [SimpleNamespace(price=10.01 + i / 100, volume=200.0 + i) for i in range(5)]
    fake.depth_rows = [SimpleNamespace(full_code="sh600519", buy_levels=bids, sell_levels=asks)]

    depth = p.get_depth_batch(["600519.SH"])["600519.SH"]

    assert len(depth["bid_prices"]) == 5 and len(depth["ask_prices"]) == 5
    assert depth["bid_prices"][0] == pytest.approx(10.0)
    assert depth["bid_volumes"][0] == 100


def test_depth_batch_isolates_single_batch_failure(provider):
    """一个批次失败不影响另一批次。"""
    p, fake = provider
    calls = {"n": 0}

    def flaky(symbols):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ElTdxError("第一批超时")
        return list(fake.depth_rows)

    fake.depth = flaky
    fake.depth_rows = [SimpleNamespace(
        full_code="sz000001",
        buy_levels=[SimpleNamespace(price=11.8, volume=10.0)],
        sell_levels=[SimpleNamespace(price=11.81, volume=20.0)])]

    syms = ["600519.SH"] + [f"{i:06d}.SZ" for i in range(1, ep._DEPTH_BATCH + 1)]
    assert set(p.get_depth_batch(syms)) == {"000001.SZ"}


def test_depth_entry_drops_row_without_levels(provider):
    p, fake = provider
    fake.depth_rows = [SimpleNamespace(full_code="sh600519", buy_levels=(), sell_levels=())]
    assert p.get_depth_batch(["600519.SH"]) == {}


# ---------------------------------------------------------------- minute
def test_minute_datetime_is_naive_beijing_wallclock(provider):
    p, fake = provider
    fake.bars_by_symbol["000001.SZ"] = [
        _bar(date(2026, 11, 6), vol=100.0, amount=1000.0)]
    df = p.get_minute(["000001.SZ"], None, datetime(2026, 11, 6, 15, 0))
    dt = df["datetime"].to_list()[0]
    assert dt == datetime(2026, 11, 6, 0, 0) and dt.tzinfo is None


def test_minute_volume_lots_passthrough_and_amount_null(provider):
    p, fake = provider
    fake.bars_by_symbol["600519.SH"] = [
        _bar(date(2026, 11, 6), vol=2826.0, amount=None)]
    row = p.get_minute(["600519.SH"], None, datetime(2026, 11, 6, 15, 0)).to_dicts()[0]
    assert row["volume"] == pytest.approx(2826.0)  # 手, 不再 ÷100
    assert row["amount"] is None  # 不伪造


def test_minute_window_filter_and_freq_guard(provider):
    p, fake = provider
    fake.bars_by_symbol["600519.SH"] = [
        _bar(date(2026, 11, 3)), _bar(date(2026, 11, 6))]
    df = p.get_minute(["600519.SH"], datetime(2026, 11, 5),
                      datetime(2026, 11, 6, 15, 0))
    assert df["datetime"].to_list() == [datetime(2026, 11, 6)]
    assert p.get_minute(["600519.SH"], None, None, freq="5m").is_empty()


def test_minute_failure_raises_for_task_layer(provider):
    """分钟历史同步必须能区分「请求失败」与「窗口无数据」—— 前者要上抛。"""
    p, fake = provider
    fake.bar_error = ElTdxError("节点断连")
    with pytest.raises(ElTdxError):
        p.get_minute(["600519.SH"], None, datetime(2026, 11, 6, 15, 0))


def test_minute_history_days_declared(provider):
    p, _ = provider
    assert p.minute_history_days == ep._MINUTE_HISTORY_DAYS == 90


# ---------------------------------------------------------------- full_minute
def test_intraday_batch_keeps_only_today(provider):
    """修复轮只要当日窗口: count 模式尾部的前一日余量必须滤掉。"""
    p, fake = provider
    today = date.today()
    fake.bars_by_symbol["600519.SH"] = [
        _bar(today - timedelta(days=1), vol=100.0), _bar(today, vol=200.0)]
    df = p.get_intraday_batch(["600519.SH"], count=3)
    assert df.height == 1
    assert df["volume"].to_list() == [200.0]


def test_intraday_batch_isolates_symbol_failure(provider):
    p, fake = provider
    today = date.today()

    def kline(symbol, *, period_name, count, all_pages=False):
        if symbol == "000001.SZ":
            raise ElTdxError("节点断连")
        return [_bar(today)]

    fake.kline = kline
    df = p.get_intraday_batch(["600519.SH", "000001.SZ"], count=3)
    assert df["symbol"].to_list() == ["600519.SH"]


def test_intraday_batch_empty_symbols_returns_schema(provider):
    p, _ = provider
    df = p.get_intraday_batch([], count=3)
    assert df.is_empty() and df.columns == list(ep._MINUTE_SCHEMA)


# ---------------------------------------------------------------- instruments
def test_instruments_carries_st_and_suspended_flags(provider):
    """★ 与 easytdx 的差异点: ext 里带 ST / 停牌标记。"""
    p, fake = provider
    fake.rank_rows = [
        _snapshot("sh600519", last=1453.0, name="贵州茅台"),
        _snapshot("sh600001", last=5.0, name="*ST 示例"),
    ]
    fake.st = lambda: {"600001.SH"}
    fake.suspended = lambda: {"600001.SH"}

    items = {i["symbol"]: i for i in p.get_instruments("stock")}

    assert items["600519.SH"]["ext"]["st"] is False
    assert items["600001.SH"]["ext"]["st"] is True
    assert items["600001.SH"]["ext"]["suspended"] is True
    assert items["600519.SH"]["ext"]["listing_date"] is None  # 上游不提供, 不伪造


def test_instruments_skips_zero_price_rows(provider):
    p, fake = provider
    fake.rank_rows = [_snapshot("sh688496", last=0.0)]
    assert p.get_instruments("stock") == []


def test_instruments_rejects_unknown_asset_type(provider):
    p, _ = provider
    assert p.get_instruments("bond") == []


def test_index_instruments_backfill_core_indices(provider):
    """指数代码表缺头条指数时保底补齐, 否则指数页是空的。"""
    p, fake = provider
    fake.codes = ["sh000300"]
    symbols = {i["symbol"] for i in p.get_instruments("index")}
    assert {"000300.SH", "000001.SH", "399001.SZ", "399006.SZ"} <= symbols


# ---------------------------------------------------------------- 代码解析
def test_resolve_symbols_maps_bare_code_to_exchange(provider):
    p, fake = provider
    fake.codes = ["sh600519", "sz000001", "bj920374"]
    assert p.resolve_symbols(["600519", "000001", "920374", "999999"]) == {
        "600519": "600519.SH", "000001": "000001.SZ", "920374": "920374.BJ"}
    assert p.resolve_symbols(["600519.SH"]) == {}  # 已带后缀不再解析


def test_resolve_symbols_raises_when_code_table_unavailable(provider):
    """代码表取不到 ≠ 代码不存在 —— 后者是空结果, 前者必须上抛。"""
    p, fake = provider

    def boom():
        raise ElTdxError("代码表超时")

    fake.all_stocks = boom
    with pytest.raises(ElTdxError):
        p.resolve_symbols(["600519"])


# ---------------------------------------------------------------- 声明与可用性
def test_declared_datasets_match_plugin_yaml():
    import pathlib

    import yaml
    yml = pathlib.Path(ep.__file__).with_name("plugin.yaml")
    manifest = yaml.safe_load(yml.read_text(encoding="utf-8"))
    assert tuple(manifest["datasets"]) == ep._DATASETS


def test_provider_does_not_declare_financial(provider):
    """finance_batch 是单期快照, 无报告期 → 硬塞进五表等于未来函数。"""
    p, _ = provider
    assert "financial" not in p.config.datasets


def test_availability_false_when_module_missing(monkeypatch):
    monkeypatch.setattr(ep, "_module_available", lambda: False)
    ok, reason = ep.availability()
    assert not ok and "未安装" in reason


def test_availability_true_when_module_present(monkeypatch):
    monkeypatch.setattr(ep, "_module_available", lambda: True)
    assert ep.availability() == (True, "ok")


def test_close_resets_client():
    p = ElTdxProvider()
    fake = _FakeClient()
    p._client = fake
    p.close()
    assert fake.closed and p._client is None


# ---------------------------------------------------------------- 试拉
def test_test_dataset_reports_error_for_undeclared_dataset(provider):
    p, _ = provider
    out = p.test_dataset("financial")
    assert out["rows"] == 0 and "未接入" in out["error"]


def test_test_dataset_returns_serializable_preview(provider):
    p, fake = provider
    fake.bars_by_symbol["600519.SH"] = [_bar(date(2026, 11, 6))]
    out = p.test_dataset("daily", ["600519.SH"])
    assert out["rows"] == 1 and isinstance(out["preview"][0]["date"], str)


def test_test_dataset_realtime_empty_reports_error(provider):
    p, fake = provider
    fake.rank_rows = []
    out = p.test_dataset("realtime")
    assert out["rows"] == 0 and out["error"]
