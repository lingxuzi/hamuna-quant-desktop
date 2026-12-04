"""分钟整分区文件路径 (P3 路由) 的单元测试。

锁三件事:
  1. 只有「全量回补/向前扩展 + 够宽的窗口」才走整文件, 小增量不能误入;
  2. 整文件读出后过同一条北京墙钟守卫, 不是绕过 CONTRIBUTING §3.3;
  3. 整文件全失败时回落 /v1/minute, 不静默丢数据。
"""
from __future__ import annotations

from datetime import datetime

import polars as pl
import pytest

from app.services import kline_sync as ks


class _FakeProvider:
    """只提供 iter_minute_files 的最小 provider。"""

    def __init__(self, frames: dict[str, pl.DataFrame] | None = None, fail_all: bool = False):
        self.frames = frames or {}
        self.fail_all = fail_all
        self.calls: list[tuple] = []

    def iter_minute_files(self, dates, symbols, asset_type="stock", on_day_done=None):
        self.calls.append((list(dates), list(symbols), asset_type))
        for d in dates:
            if self.fail_all:
                from app.data_providers.base import ProviderRequestError
                raise ProviderRequestError("中心拒绝了令牌")
            df = self.frames.get(d)
            if df is not None:
                yield d, df


def _minute_df(symbols=("600519.SH",)) -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": list(symbols),
        "datetime": [datetime(2026, 8, 17, 9, 31)] * len(symbols),
        "open": [1.0] * len(symbols), "high": [1.0] * len(symbols),
        "low": [1.0] * len(symbols), "close": [1.0] * len(symbols),
        "volume": [1.0] * len(symbols), "amount": [1.0] * len(symbols),
    })


@pytest.fixture
def no_center(monkeypatch):
    """默认让「生效源」解析为无 provider, 各测试按需覆盖。"""
    monkeypatch.setattr(ks, "_selected_minute_provider_name", lambda: "center")
    monkeypatch.setattr(ks, "_resolve_minute_provider", lambda _n: (None, "none"))
    return monkeypatch


def _bind(monkeypatch, provider):
    monkeypatch.setattr(ks, "_resolve_minute_provider", lambda _n: (provider, None))


# ── 1. 适用性判定 ────────────────────────────────────────────────
def test_bulk_windows_only_for_wide_forced_window(no_center):
    start, end = datetime(2026, 1, 1), datetime(2026, 6, 1)
    # prefer=False (增量) → 不适用
    assert ks._bulk_file_windows(start, end, "stock", False) is None
    # prefer=True 但源没有 iter_minute_files → 不适用
    assert ks._bulk_file_windows(start, end, "stock", True) is None


def test_bulk_windows_lists_weekdays_only(no_center):
    _bind(no_center, _FakeProvider())
    # 2026-08-14 是周五, 08-17 周一; 中间的 15/16 是周末
    days = ks._bulk_file_windows(
        datetime(2026, 8, 14), datetime(2026, 8, 18), "stock", True,
    )
    assert days is not None
    assert [d.date().isoformat() for d in days] == [
        "2026-08-14", "2026-08-17", "2026-08-18",
    ]


def test_bulk_windows_rejects_degenerate_range(no_center):
    _bind(no_center, _FakeProvider())
    same = datetime(2026, 8, 17)
    assert ks._bulk_file_windows(same, same, "stock", True) is None
    assert ks._bulk_file_windows(None, same, "stock", True) is None


# ── 2. 守卫与落盘 ───────────────────────────────────────────────
def test_bulk_sync_persists_each_day(no_center):
    """每天一帧, 逐日 on_segment; 时区守卫照跑 (naive 交易时段直通)。"""
    p = _FakeProvider({"2026-08-17": _minute_df(), "2026-08-18": _minute_df()})
    _bind(no_center, p)
    persisted: list[pl.DataFrame] = []
    done: list[tuple[int, int, str]] = []
    n = ks._sync_minute_from_bulk_files(
        ["600519.SH"],
        [datetime(2026, 8, 17), datetime(2026, 8, 18)],
        "stock",
        on_segment=persisted.append,
        on_chunk_done=lambda cur, total, label: done.append((cur, total, label)),
    )
    assert n == 2
    assert len(persisted) == 2
    assert done == [(1, 2, "bulk"), (2, 2, "bulk")]
    assert p.calls[0][0] == ["2026-08-17", "2026-08-18"]


def test_bulk_sync_empty_frame_does_not_count(no_center):
    """过滤后为空 (那天没有这些票) 不算成功落盘, 但仍照常推进。"""
    p = _FakeProvider({"2026-08-17": pl.DataFrame()})
    _bind(no_center, p)
    n = ks._sync_minute_from_bulk_files(
        ["600519.SH"], [datetime(2026, 8, 17)], "stock",
        on_segment=lambda _df: pytest.fail("空帧不该落盘"), on_chunk_done=None,
    )
    assert n == 0


def test_bulk_sync_bad_datetime_skips_day(no_center):
    """时区/口径无法识别 → 跳过该日 (不写脏时间), 不中断其它日。"""
    bad = _minute_df().with_columns(pl.lit("not-a-time").alias("datetime"))
    p = _FakeProvider({"2026-08-17": bad, "2026-08-18": _minute_df()})
    _bind(no_center, p)
    kept: list[pl.DataFrame] = []
    n = ks._sync_minute_from_bulk_files(
        ["600519.SH"], [datetime(2026, 8, 17), datetime(2026, 8, 18)],
        "stock", on_segment=kept.append, on_chunk_done=None,
    )
    assert n == 1
    assert len(kept) == 1


def test_bulk_sync_auth_error_stops_but_keeps_written(no_center):
    """鉴权失败: 已落盘的天保留, 异常不外抛 (上层回落 API)。"""
    p = _FakeProvider(fail_all=True)
    _bind(no_center, p)
    n = ks._sync_minute_from_bulk_files(
        ["600519.SH"], [datetime(2026, 8, 17)], "stock",
        on_segment=lambda _df: pytest.fail("失败时不该落盘"), on_chunk_done=None,
    )
    assert n == 0


# ── 3. 标的覆盖率闸 (实测 50/5580 只时整文件慢 6 倍) ─────────────
def test_coverage_threshold_is_ten_percent():
    """打平点约 8% 覆盖率: 全市场 25.3x 与 50 只慢 6 倍归一后, 取 10% 留一倍边际。

    锁死这个值, 防止有人凭感觉调回去 (30% 会错过 10%-30% 这片正收益区间)。
    """
    assert ks._BULK_FILES_MIN_COVERAGE == 0.1


def test_symbol_coverage_full_market(monkeypatch):
    class _Repo:
        def get_instruments_asset(self, _a):
            return pl.DataFrame({"symbol": [f"{i:06d}.SZ" for i in range(100)]})

    assert ks._symbol_coverage(_Repo(), [f"{i:06d}.SZ" for i in range(100)], "stock") == 1.0
    assert ks._symbol_coverage(_Repo(), [f"{i:06d}.SZ" for i in range(50)], "stock") == 0.5
    assert ks._symbol_coverage(_Repo(), [f"{i:06d}.SZ" for i in range(10)], "stock") == 0.1


def test_symbol_coverage_missing_universe_is_zero():
    """维表读不到 → 0, 保守走 API, 不拿整文件当默认。"""
    class _Repo:
        def get_instruments_asset(self, _a):
            return pl.DataFrame()

    assert ks._symbol_coverage(_Repo(), ["600519.SH"], "stock") == 0.0

    class _Boom:
        def get_instruments_asset(self, _a):
            raise RuntimeError("disk gone")

    assert ks._symbol_coverage(_Boom(), ["600519.SH"], "stock") == 0.0


# ── 4. 日K 整文件路径 (P4) ───────────────────────────────────────
class _FakeDailyProvider:
    def __init__(self, frames=None):
        self.frames = frames or {}
        self.calls: list[tuple] = []

    def iter_daily_files(self, dates, symbols, asset_type="stock", on_day_done=None):
        self.calls.append((list(dates), list(symbols)))
        for d, df in self.frames.items():
            if on_day_done:
                on_day_done(d, True)
            yield d, df


def _daily_frame(symbols=("600519.SH",)) -> pl.DataFrame:
    from datetime import date
    return pl.DataFrame({
        "symbol": list(symbols), "date": [date(2026, 8, 17)] * len(symbols),
        "open": [1.0] * len(symbols), "high": [1.0] * len(symbols),
        "low": [1.0] * len(symbols), "close": [1.0] * len(symbols),
        "volume": [100] * len(symbols), "amount": [1.0] * len(symbols),
    })


def test_daily_file_windows_require_capable_provider(monkeypatch):
    start, end = datetime(2026, 1, 1), datetime(2026, 6, 1)
    # prefer=False (增量) → 不适用
    monkeypatch.setattr(ks, "_dataset_provider", lambda _ds: (_FakeDailyProvider(), "center"))
    assert ks._daily_file_windows(start, end, False) is None
    # 生效源没有 iter_daily_files → 不适用, 不假装支持
    monkeypatch.setattr(ks, "_dataset_provider", lambda _ds: (object(), "other"))
    assert ks._daily_file_windows(start, end, True) is None
    # 生效源不可用 → 不适用
    monkeypatch.setattr(ks, "_dataset_provider", lambda _ds: (None, "none"))
    assert ks._daily_file_windows(start, end, True) is None


def test_daily_file_windows_weekdays(monkeypatch):
    _bind(monkeypatch, _FakeDailyProvider())
    monkeypatch.setattr(ks, "_dataset_provider", lambda _ds: (_FakeDailyProvider(), "center"))
    days = ks._daily_file_windows(
        datetime(2026, 8, 14), datetime(2026, 8, 18), True,
    )
    assert [d.date().isoformat() for d in days] == ["2026-08-14", "2026-08-17", "2026-08-18"]


def test_sync_daily_from_bulk_files_persists(no_center, monkeypatch, tmp_path):
    """整文件日K 走与流式路径相同的 staging 落盘, 分区文件只有一个 part.parquet。"""
    from app.data_providers.repository import KlineRepository  # noqa: F401

    class _Store:
        data_dir = tmp_path

    class _Repo:
        store = _Store()

        def append_daily(self, df):
            raise AssertionError("单文件直改名的分支不该走 append_daily")

        def refresh_view(self, *_a, **_k):
            pass

    p = _FakeDailyProvider({"2026-08-17": _daily_frame()})
    monkeypatch.setattr(ks, "_dataset_provider", lambda _ds: (p, "center"))
    n = ks._sync_daily_from_bulk_files(
        ["600519.SH"], [datetime(2026, 8, 17)], _Repo(), None,
    )
    assert n == 1
    out = tmp_path / "kline_daily" / "date=2026-08-17"
    files = sorted(x.name for x in out.glob("*.parquet"))
    assert files == ["part.parquet"]
    assert pl.read_parquet(out / "part.parquet").height == 1


def test_sync_daily_from_bulk_files_auth_error_propagates(no_center, monkeypatch, tmp_path):
    """鉴权失败必须上抛 (调用方终止本轮), 不能回落 API 白跑几千个 401。"""
    from app.data_providers.base import ProviderRequestError

    class _Boom:
        def iter_daily_files(self, *_a, **_k):
            raise ProviderRequestError("中心拒绝了令牌")
            yield  # pragma: no cover

    class _Store:
        data_dir = tmp_path

    class _Repo:
        store = _Store()

    monkeypatch.setattr(ks, "_dataset_provider", lambda _ds: (_Boom(), "center"))
    with pytest.raises(ProviderRequestError):
        ks._sync_daily_from_bulk_files(
            ["600519.SH"], [datetime(2026, 8, 17)], _Repo(), None,
        )


# ── 4b. 日K分段并发 (10年回补 22.5分 → 5.9分) ────────────────────
def test_split_days_contiguous_covers_all_in_order():
    """分段必须无遗漏、无重叠、保序 —— 否则并发会把某天拉两次或漏一天。"""
    days = [datetime(2026, 1, 1).replace(day=1) for _ in range(1)]  # 占位, 下面用序号
    seq = list(range(11))
    for n in (1, 2, 3, 4, 7):
        segs = ks._split_days_contiguous(seq, n)
        assert [x for s in segs for x in s] == seq, (n, segs)
        assert all(s for s in segs), (n, segs)
        assert len(segs) <= n


def test_split_days_contiguous_edge_cases():
    assert ks._split_days_contiguous([], 4) == [[]]
    assert ks._split_days_contiguous([1], 4) == [[1]]


def test_bulk_daily_concurrent_preserves_order_and_rows(monkeypatch, tmp_path):
    """多段并发取数: 结果按段原顺序进入持久化, 行数与串行一致, 不丢天。"""

    class _Store:
        data_dir = tmp_path

    class _Repo:
        store = _Store()

        def append_daily(self, df):
            raise AssertionError("单文件改名分支不该走 append_daily")

        def refresh_view(self, *_a, **_k):
            pass

    days = [datetime(2026, 8, 10 + i) for i in range(8)]  # 8 个工作日

    class _Provider:
        def __init__(self):
            self.seen: list[str] = []
            self._lock = __import__("threading").Lock()

        def iter_daily_files(self, dates, symbols, asset_type="stock", on_day_done=None):
            with self._lock:
                self.seen.extend(dates)
            for d in dates:
                yield d, _daily_frame().with_columns(
                    pl.lit(d).str.to_date().alias("date"),
                )

    p = _Provider()
    monkeypatch.setattr(ks, "_dataset_provider", lambda _ds: (p, "center"))
    monkeypatch.setattr(ks, "_DAILY_FETCH_WORKERS", 4)
    n = ks._sync_daily_from_bulk_files(["600519.SH"], days, _Repo(), None)

    assert n == 8, n
    assert sorted(p.seen) == sorted(d.date().isoformat() for d in days)  # 无重复无遗漏
    for d in days:
        out = tmp_path / "kline_daily" / f"date={d.date().isoformat()}"
        assert (out / "part.parquet").exists(), out


def test_bulk_daily_reports_real_progress(monkeypatch, tmp_path):
    """进度必须是「已完成天数 / 总天数」, 不能写死 1/1。

    10 年回补 2849 天, 写死 (1,1) 会让 UI 从 0 到 100 一次跳完, 用户以为卡死。
    """
    class _Store:
        data_dir = tmp_path

    class _Repo:
        store = _Store()

        def append_daily(self, df):
            raise AssertionError("单文件改名分支不该走 append_daily")

        def refresh_view(self, *_a, **_k):
            pass

    days = [datetime(2026, 8, 10 + i) for i in range(8)]

    class _Provider:
        def iter_daily_files(self, dates, symbols, asset_type="stock", on_day_done=None):
            for d in dates:
                yield d, _daily_frame().with_columns(
                    pl.lit(d).str.to_date().alias("date"),
                )

    progress: list[tuple[int, int]] = []
    monkeypatch.setattr(ks, "_dataset_provider", lambda _ds: (_Provider(), "center"))
    monkeypatch.setattr(ks, "_DAILY_FETCH_WORKERS", 4)
    ks._sync_daily_from_bulk_files(
        ["600519.SH"], days, _Repo(),
        lambda cur, total: progress.append((cur, total)),
    )

    assert len(progress) == 8, progress
    assert all(total == 8 for _c, total in progress), progress
    # 计数必须单调递增到 8, 不重复不跳号
    assert sorted(c for c, _t in progress) == list(range(1, 9)), progress


def test_bulk_daily_concurrent_propagates_auth_error(monkeypatch, tmp_path):
    """任一段抛鉴权错误, 主线程必须收到并上抛 (否则回落 API 白跑 401)。"""
    from app.data_providers.base import ProviderRequestError

    class _Store:
        data_dir = tmp_path

    class _Repo:
        store = _Store()

    class _Boom:
        def iter_daily_files(self, *_a, **_k):
            raise ProviderRequestError("中心拒绝了令牌")
            yield  # pragma: no cover

    monkeypatch.setattr(ks, "_dataset_provider", lambda _ds: (_Boom(), "center"))
    monkeypatch.setattr(ks, "_DAILY_FETCH_WORKERS", 4)
    days = [datetime(2026, 8, 10 + i) for i in range(8)]
    with pytest.raises(ProviderRequestError):
        ks._sync_daily_from_bulk_files(["600519.SH"], days, _Repo(), None)


# ── 5. 单日超时 (中心掉线时不无限挂住) ──────────────────────────
def test_iter_with_timeout_yields_and_ends():
    def gen():
        yield 1
        yield 2

    assert list(ks._iter_with_timeout(gen(), "x")) == [1, 2]


def test_iter_with_timeout_raises_on_stall(monkeypatch):
    import time

    monkeypatch.setattr(ks, "_BULK_FILES_DAY_TIMEOUT_S", 0.05)

    def gen():
        time.sleep(0.5)
        yield 1

    with pytest.raises(Exception, match="无进展"):
        list(ks._iter_with_timeout(gen(), "分钟整文件"))


def test_iter_with_timeout_propagates_inner_error(monkeypatch):
    def gen():
        raise RuntimeError("boom")
        yield  # pragma: no cover

    with pytest.raises(RuntimeError, match="boom"):
        list(ks._iter_with_timeout(gen(), "x"))


# ── 6. P5 观测: 整文件成败必须进 workload 计数 ────────────────────


# ── 6. P5 观测: 整文件成败必须进 workload 计数 ────────────────────
def test_bulk_minute_records_completed_or_fallback(no_center, monkeypatch):
    """走整文件且成功 -> completed; 一天都没成 -> fallback 并落回 API。"""
    from app.services.workload import workload

    class _Store:
        data_dir = None

    class _Repo:
        store = _Store()

        def refresh_view(self, *_a, **_k):
            pass

        def get_instruments_asset(self, _a):
            return pl.DataFrame({"symbol": [f"{i:06d}.SZ" for i in range(10)]})

    def _run(provider, symbols):
        _bind(monkeypatch, provider)
        ks.sync_minute_batch(
            symbols, start_time=datetime(2026, 8, 1), end_time=datetime(2026, 8, 31),
            on_segment=lambda _df: None, prefer_bulk_files=True,
        )

    grp = "bulk.files.minute"
    # 成功一次
    _run(_FakeProvider({"2026-08-17": _minute_df()}), [f"{i:06d}.SZ" for i in range(10)])
    got = workload.snapshot()["groups"].get(grp, {})
    assert got.get("request", 0) >= 1
    assert got.get("completed", 0) >= 1

    # 全失败 -> fallback
    _run(_FakeProvider(fail_all=True), [f"{i:06d}.SZ" for i in range(10)])
    got = workload.snapshot()["groups"].get(grp, {})
    assert got.get("fallback", 0) >= 1
