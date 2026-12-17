"""指数/ETF 日K同步的数据源路由 (#502)。

指数/ETF 日K跟随日K数据源: 生效源声明 daily 数据集时接管 (asset_type=index/etf),
源只服务股票 (fuyao) 时空手而归, 由链上下一跳 (内置 center) 接管。
"""
from datetime import datetime
from types import SimpleNamespace

import polars as pl
import pytest

from app.data_providers.capabilities import CapabilitySet
from app.services import index_sync, preferences


class _FakeProvider:
    """自定义源替身: iter_daily/get_daily 记录入参并产出预置帧; frames 为空模拟「仅服务股票」。"""

    def __init__(self, frames: list[pl.DataFrame] | None = None,
                 bulk_frames: list[pl.DataFrame] | None = None) -> None:
        self.frames = frames or []
        self.bulk_frames = bulk_frames or []
        self._bulk_yielded = False
        self.iter_calls: list[dict] = []
        self.bulk_calls: list[dict] = []

    def iter_daily(self, symbols, start_time=None, end_time=None, asset_type="stock", on_chunk_done=None):
        self.iter_calls.append({
            "symbols": list(symbols), "asset_type": asset_type,
            "start_time": start_time, "end_time": end_time,
        })
        yield from self.frames

    def get_daily(self, symbols, start_time=None, end_time=None, asset_type="stock", on_chunk_done=None):
        self.iter_calls.append({
            "symbols": list(symbols), "asset_type": asset_type,
            "start_time": start_time, "end_time": end_time,
        })
        return pl.concat(self.frames, how="diagonal_relaxed") if self.frames else pl.DataFrame()

    def iter_daily_files(self, days, symbols, asset_type="stock", on_day_done=None):
        """整分区日K路径: 记录入参, 按预置帧逐日产出 (与 center 契约一致)。

        仅对**首个日期**产出帧, 其余日期视作「中心无该分区」不产出 —— center 的单日
        失败/缺分区正是这种语义。并发路径会把日期切段后逐段调用本方法, 所以绝不能
        每段都吐同一帧 (那会把段数放大成帧数)。
        """
        self.bulk_calls.append({
            "days": list(days), "asset_type": asset_type, "symbols": list(symbols),
        })
        if not self.bulk_frames:
            return
        # 只有第一段的第一天「有分区」, 避免并发分段把帧数放大
        if self._bulk_yielded:
            return
        self._bulk_yielded = True
        yield days[0], self.bulk_frames[0]


class _FakeRepo:
    def __init__(self, tmp_path) -> None:
        self.tmp = tmp_path
        self.index_rows: list[pl.DataFrame] = []
        self.index_enriched: list[pl.DataFrame] = []
        self.etf_rows: list[pl.DataFrame] = []
        self.etf_enriched: list[pl.DataFrame] = []
        self.refreshed = 0

    @property
    def store(self):
        return SimpleNamespace(data_dir=self.tmp)

    def get_index_instruments(self):
        return pl.DataFrame({"symbol": ["000001.SH", "399001.SZ"]})

    def get_etf_instruments(self):
        return pl.DataFrame({"symbol": ["510300.SH"]})

    def get_instruments_asset(self, asset_type):
        universe = {
            "index": ["000001.SH", "399001.SZ"],
            "etf": ["510300.SH"],
            "stock": [],
        }
        return pl.DataFrame({"symbol": universe.get(asset_type, [])})

    def append_index_daily(self, df):
        self.index_rows.append(df)

    def append_index_enriched(self, df):
        self.index_enriched.append(df)

    def append_etf_daily(self, df):
        self.etf_rows.append(df)

    def append_etf_enriched(self, df):
        self.etf_enriched.append(df)

    def refresh_index_views(self):
        self.refreshed += 1


@pytest.fixture
def harness(tmp_path, monkeypatch):
    """路由到 fake_src, 默认日K源固定为内置 center。"""
    monkeypatch.setattr(preferences, "get_daily_data_provider", lambda: "fake_src")
    monkeypatch.setattr(index_sync, "compute_enriched", lambda df, factors=None, instruments=None: df)
    from app.data_providers import custom as custom_sources
    # 默认日K源 = 内置 center (capabilities._default_provider 读 custom.names())
    monkeypatch.setattr(custom_sources, "names", lambda: {"fake_src", "center"})
    return SimpleNamespace(tmp_path=tmp_path, monkeypatch=monkeypatch)


def _route(harness, provider, fallback=None):
    """取数链 = 生效源 fake_src (+ 默认源 center)。"""
    from app.data_providers import custom as custom_sources

    providers = {"fake_src": provider}
    if fallback is not None:
        providers["center"] = fallback
    harness.monkeypatch.setattr(
        custom_sources, "provider_has_dataset",
        lambda name, ds: ds == "daily" and name in providers,
    )
    harness.monkeypatch.setattr(custom_sources, "get_provider", lambda name: providers[name])


def _index_df() -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": ["000001.SH", "399001.SZ"],
        "date": ["2026-10-20", "2026-10-20"],
        "close": [3813.79, 13118.62],
    })


def _etf_df() -> pl.DataFrame:
    return pl.DataFrame({"symbol": ["510300.SH"], "date": ["2026-10-20"], "close": [4.236]})


# ---------------------------------------------------------------- 指数日K
def test_custom_provider_takes_over_index_daily(harness):
    provider = _FakeProvider(frames=[_index_df()])
    fallback = _FakeProvider(frames=[_index_df()])
    _route(harness, provider, fallback)
    repo = _FakeRepo(harness.tmp_path)

    rows = index_sync.sync_and_persist_index_daily(repo, CapabilitySet())

    assert rows == 2
    assert provider.iter_calls[0]["asset_type"] == "index"
    assert provider.iter_calls[0]["symbols"] == ["000001.SH", "399001.SZ"]
    assert repo.index_rows and repo.index_rows[0].height == 2
    assert repo.index_enriched and repo.index_enriched[0].height == 2
    assert repo.refreshed == 1
    assert fallback.iter_calls == []  # 生效源已接管, 不落到默认源


def test_custom_index_daily_via_get_daily_only_provider(harness):
    """仅实现 get_daily (无 iter_daily) 的源: 包装为单帧, 同样接管。"""
    provider = _FakeProvider(frames=[_index_df()])
    provider.iter_daily = None  # 摘掉 iter_daily, 强制走 get_daily 分支
    fallback = _FakeProvider(frames=[_index_df()])
    _route(harness, provider, fallback)
    repo = _FakeRepo(harness.tmp_path)

    rows = index_sync.sync_and_persist_index_daily(repo, CapabilitySet())

    assert rows == 2
    assert provider.iter_calls[0]["asset_type"] == "index"
    assert fallback.iter_calls == []


def test_custom_provider_stock_only_falls_back_to_center(harness):
    """源对 asset_type=index 空手而归 (fuyao 只服务股票) → 回退默认源 center。"""
    provider = _FakeProvider(frames=[])
    fallback = _FakeProvider(frames=[_index_df()])
    _route(harness, provider, fallback)
    repo = _FakeRepo(harness.tmp_path)

    rows = index_sync.sync_and_persist_index_daily(repo, CapabilitySet())

    assert rows == 2
    assert provider.iter_calls[0]["asset_type"] == "index"
    assert fallback.iter_calls[0]["asset_type"] == "index"
    assert repo.index_rows and repo.index_rows[0].height == 2
    assert repo.refreshed == 1


def test_provider_without_daily_dataset_falls_back_to_center(harness):
    from app.data_providers import custom as custom_sources

    provider = _FakeProvider(frames=[_index_df()])
    fallback = _FakeProvider(frames=[_index_df()])
    _route(harness, provider, fallback)
    # 生效源没声明 daily → 链上只剩默认源 center
    harness.monkeypatch.setattr(
        custom_sources, "provider_has_dataset",
        lambda name, ds: ds == "daily" and name == "center",
    )
    repo = _FakeRepo(harness.tmp_path)

    rows = index_sync.sync_and_persist_index_daily(repo, CapabilitySet())

    assert rows == 2
    assert provider.iter_calls == []
    assert fallback.iter_calls[0]["asset_type"] == "index"


def test_center_selected_keeps_builtin_path(harness):
    """生效源就是内置 center: 链上只有一跳, 数据由它直接提供。"""
    harness.monkeypatch.setattr(preferences, "get_daily_data_provider", lambda: "center")
    fallback = _FakeProvider(frames=[_index_df()])
    _route(harness, _FakeProvider(frames=[_index_df()]), fallback)
    repo = _FakeRepo(harness.tmp_path)

    rows = index_sync.sync_and_persist_index_daily(repo, CapabilitySet())

    assert rows == 2
    assert fallback.iter_calls[0]["asset_type"] == "index"


# ---------------------------------------------------------------- ETF 日K
def test_custom_provider_takes_over_etf_daily(harness):
    provider = _FakeProvider(frames=[_etf_df()])
    fallback = _FakeProvider(frames=[_etf_df()])
    _route(harness, provider, fallback)
    repo = _FakeRepo(harness.tmp_path)

    rows = index_sync.sync_and_persist_etf_daily(repo, CapabilitySet())

    assert rows == 1
    assert provider.iter_calls[0]["asset_type"] == "etf"
    assert repo.etf_rows and repo.etf_rows[0].height == 1
    assert repo.etf_enriched and repo.etf_enriched[0].height == 1
    assert fallback.iter_calls == []


def test_custom_etf_stock_only_falls_back_to_center(harness):
    provider = _FakeProvider(frames=[])
    fallback = _FakeProvider(frames=[_etf_df()])
    _route(harness, provider, fallback)
    repo = _FakeRepo(harness.tmp_path)

    rows = index_sync.sync_and_persist_etf_daily(repo, CapabilitySet())

    assert rows == 1
    assert provider.iter_calls[0]["asset_type"] == "etf"
    assert fallback.iter_calls[0]["asset_type"] == "etf"
    assert repo.etf_rows and repo.etf_rows[0].height == 1


# ------------------------------------------------- 整分区文件路径 (P2P/整文件)
def test_etf_daily_prefers_bulk_files_when_wide(harness):
    """长窗口 + 高覆盖率: ETF 日K先走整分区 (经 center.iter_daily_files), 命中即返回。"""
    from app.services import kline_sync

    harness.monkeypatch.setattr(kline_sync, "_BULK_FILES_MIN_COVERAGE", 0.0)
    bulk = _FakeProvider(bulk_frames=[_etf_df()])
    # 生效源无数据, 默认源 center 提供整文件
    _route(harness, _FakeProvider(frames=[]), bulk)
    repo = _FakeRepo(harness.tmp_path)

    rows = index_sync.sync_and_persist_etf_daily(repo, CapabilitySet())

    assert rows == 1
    assert bulk.bulk_calls and bulk.bulk_calls[0]["asset_type"] == "etf"
    assert repo.etf_rows and repo.etf_rows[0].height == 1
    assert bulk.iter_calls == []  # 整文件已命中, 不回流式


def test_index_daily_bulk_falls_back_to_stream_when_no_data(harness):
    """整文件拿不到数据 → 无声回落流式路径, 不丢同步。"""
    from app.services import kline_sync

    harness.monkeypatch.setattr(kline_sync, "_BULK_FILES_MIN_COVERAGE", 0.0)
    fallback = _FakeProvider(frames=[_index_df()], bulk_frames=[])  # 整文件空
    _route(harness, _FakeProvider(frames=[]), fallback)
    repo = _FakeRepo(harness.tmp_path)

    rows = index_sync.sync_and_persist_index_daily(repo, CapabilitySet())

    assert rows == 2
    assert fallback.bulk_calls  # 试过整文件
    assert fallback.iter_calls[0]["asset_type"] == "index"  # 回落到流式


def test_stream_empty_falls_back_to_bulk(harness):
    """流式返回空 ≠ 没有数据: 中心 /v1/daily 快照未吸收当天分区时返回 []。

    短窗口增量 (历史已满足时 daily_backfill_window 只给 1 天) 够不到整文件闸,
    流式空 → 以前直接判「无数据」, 指数当天只剩实时行情写的 9 只核心指数。
    整文件通道直接读盘、当天就有数据, 必须兜底。
    """
    from datetime import datetime

    from app.services import kline_sync

    # 构造「整文件闸不过」的场景: 覆盖率门槛抬到不可能满足 (闸已不看窗口长度)
    harness.monkeypatch.setattr(kline_sync, "_BULK_FILES_MIN_COVERAGE", 9.0)

    class _StreamEmptyBulkHasData(_FakeProvider):
        def iter_daily_files(self, days, symbols, asset_type="stock", on_day_done=None):
            self.bulk_calls.append({"days": list(days), "asset_type": asset_type})
            if self._bulk_yielded:
                return
            self._bulk_yielded = True
            yield days[0], _index_df()

        def iter_daily(self, symbols, start_time=None, end_time=None,
                       asset_type="stock", on_chunk_done=None):
            self.iter_calls.append({"asset_type": asset_type})
            return iter([])  # 快照未吸收当天分区 → 空

    provider = _StreamEmptyBulkHasData()
    _route(harness, provider, provider)
    repo = _FakeRepo(harness.tmp_path)

    rows = index_sync.sync_and_persist_index_daily(
        repo, CapabilitySet(),
        start_date=datetime(2026, 12, 3), end_date=datetime(2026, 12, 3),
    )

    assert rows == 2, f"整文件有数据却判成「无数据」, 实际 {rows}"
    assert provider.iter_calls, "应先试流式"
    assert provider.bulk_calls, "流式空后应兜底整文件"
    assert repo.index_rows and repo.index_rows[0].height == 2


def test_bulk_frames_with_different_columns_still_concat(harness):
    """整文件帧列集不固定 (当日分区多 quote_ts / 早年分区没有) 时不得整条路径失败。

    严格 concat 会在 width 8 vs 9 上抛错, 异常被 `except Exception` 吞掉后静默回落
    逐日 API —— 数据不丢, 但 10 年回补从 ~75s 退化到 ~160s, 并且只剩回退源覆盖的
    那部分标的。这里断言两帧都经整文件路径落盘 (不回流式)。
    """
    from app.services import kline_sync

    harness.monkeypatch.setattr(kline_sync, "_BULK_FILES_MIN_COVERAGE", 0.0)

    plain = _index_df()  # 8 列
    with_quote_ts = plain.with_columns(pl.lit(0).alias("quote_ts"))  # 9 列

    stream = _FakeProvider(frames=[_index_df()])

    class _Both(_FakeProvider):
        """同一年的两帧列集不同 (模拟盘中/收盘后分区), 流式产出 8 列帧。

        哪条路径被走到由落盘结果判定: 整文件成功 → 落 9 列; 回落流式 → 记 iter_calls。
        """

        _yielded = False

        def iter_daily_files(self, days, symbols, asset_type="stock", on_day_done=None):
            self.bulk_calls.append({
                "days": list(days), "asset_type": asset_type, "symbols": list(symbols),
            })
            if self._yielded:  # 并发分段: 只吐一帧, 否则段数会放大成帧数
                return
            self._yielded = True
            yield days[0], plain          # 8 列
            yield days[0], with_quote_ts  # 9 列 → 严格 concat 会抛 width 8 vs 9

        def iter_daily(self, symbols, start_time=None, end_time=None, asset_type="stock", on_chunk_done=None):
            stream.iter_calls.append({"asset_type": asset_type})
            yield plain

    both = _Both(bulk_frames=[with_quote_ts])
    from app.data_providers import custom as custom_sources

    harness.monkeypatch.setattr(
        custom_sources, "provider_has_dataset", lambda name, ds: ds == "daily",
    )
    harness.monkeypatch.setattr(custom_sources, "get_provider", lambda name: both)
    repo = _FakeRepo(harness.tmp_path)

    from datetime import datetime

    rows = index_sync.sync_and_persist_index_daily(
        repo, CapabilitySet(),
        start_date=datetime(2026, 10, 19), end_date=datetime(2026, 10, 21),
    )

    assert rows == 4, f"两帧各 2 行都该落盘, 实际 {rows}"
    assert stream.iter_calls == [], "整文件路径不该因列宽差异回落流式"
    assert len(repo.index_rows) == 1
    assert "quote_ts" in repo.index_rows[0].columns


def test_split_by_year_keeps_order_and_boundaries():
    """整文件落盘按自然年分批: 5 年窗口重算 5 次, 不是 1 次也不是 1200 次。"""
    days = [
        "2021-12-30", "2021-12-31",
        "2022-01-03", "2022-12-30",
        "2023-01-03",
    ]
    assert index_sync._split_by_year(days) == [
        ["2021-12-30", "2021-12-31"],
        ["2022-01-03", "2022-12-30"],
        ["2023-01-03"],
    ]
    assert index_sync._split_by_year([]) == []


def test_bulk_etf_persists_once_per_year(harness):
    """5 年窗口的 ETF 整文件同步: 落盘次数 = 年数, 不随天数线性增长。

    每帧落盘都要重算该批 symbol 的完整历史 (前复权 + 指标), 按天落盘会把
    成本乘以天数; 整窗口一帧又会把 5 年数据常驻内存。
    """
    from app.services import kline_sync

    harness.monkeypatch.setattr(kline_sync, "_BULK_FILES_MIN_COVERAGE", 0.0)

    class _PerYearProvider(_FakeProvider):
        """每个年份段的首日都产出一帧 (模拟中心每年都有分区)。"""

        def iter_daily_files(self, days, symbols, asset_type="stock", on_day_done=None):
            self.bulk_calls.append({
                "days": list(days), "asset_type": asset_type, "symbols": list(symbols),
            })
            yield days[0], _etf_df()

    bulk = _PerYearProvider(bulk_frames=[_etf_df()])
    _route(harness, _FakeProvider(frames=[]), bulk)
    repo = _FakeRepo(harness.tmp_path)

    from datetime import datetime

    index_sync.sync_and_persist_etf_daily(
        repo, CapabilitySet(),
        start_date=datetime(2022, 1, 3), end_date=datetime(2024, 12, 31),
    )

    # 2022 / 2023 / 2024 三段 → 三次落盘 (每次 append 一帧)
    assert len(repo.etf_rows) == 3, f"应按年落盘 3 次, 实际 {len(repo.etf_rows)}"


def test_bulk_path_reports_progress_monotonically(harness):
    """整分区路径必须回调进度: 否则进度条在整段下载期间完全不动 (看着像卡死)。

    回调口径 = (已拉天数, 总天数); 跨年累加, 不许每年从 0 重来 (会来回跳)。
    """
    from app.services import kline_sync

    harness.monkeypatch.setattr(kline_sync, "_BULK_FILES_MIN_COVERAGE", 0.0)

    class _DailyProvider(_FakeProvider):
        """每一天都产出一帧 (模拟中心每天都有分区)。"""

        def iter_daily_files(self, days, symbols, asset_type="stock", on_day_done=None):
            self.bulk_calls.append({
                "days": list(days), "asset_type": asset_type, "symbols": list(symbols),
            })
            for d in days:
                yield d, _etf_df()

    bulk = _DailyProvider(bulk_frames=[_etf_df()])
    _route(harness, _FakeProvider(frames=[]), bulk)
    repo = _FakeRepo(harness.tmp_path)

    from datetime import datetime

    seen: list[tuple[int, int]] = []
    index_sync.sync_and_persist_etf_daily(
        repo, CapabilitySet(),
        start_date=datetime(2022, 1, 3), end_date=datetime(2022, 1, 7),
        on_chunk_done=lambda done, total: seen.append((done, total)),
    )

    assert seen, "整分区路径没有回调进度"
    assert all(total == seen[0][1] for _, total in seen), "总天数应固定"
    assert [d for d, _ in seen] == sorted(d for d, _ in seen), "进度必须单调不减"
    assert seen[-1][0] == seen[0][1], f"最后应拉满, 实际 {seen[-1]}"


# ------------------------------------------------- 增量: 整文件 + 免重算历史
def test_etf_daily_uses_bulk_files_on_short_incremental_window(harness):
    """增量窗口只有 1 天也走整文件 —— 流式要按标的多次往返并逐帧重算。

    回归点: 整文件闸曾要求窗口 ≥ 20 天, 于是每天都落到流式路径, ETF/指数
    增量同步慢一个量级。
    """
    from app.services import kline_sync

    harness.monkeypatch.setattr(kline_sync, "_BULK_FILES_MIN_COVERAGE", 0.0)
    bulk = _FakeProvider(bulk_frames=[_etf_df()])
    _route(harness, _FakeProvider(frames=[]), bulk)
    repo = _FakeRepo(harness.tmp_path)
    day = datetime(2026, 10, 20)

    rows = index_sync.sync_and_persist_etf_daily(
        repo, CapabilitySet(), start_date=day, end_date=day,
    )

    assert rows == 1
    assert bulk.bulk_calls, "1 天的增量也应走整文件"
    assert bulk.iter_calls == []


def test_etf_enriched_skips_history_without_new_factor_events(harness):
    """窗口内没有除权事件 → 不回读历史 (以前每帧读全历史重算, 1000 只 ~6s)。"""
    from app.services import kline_sync

    harness.monkeypatch.setattr(kline_sync, "_BULK_FILES_MIN_COVERAGE", 0.0)
    factors = pl.DataFrame({"symbol": ["510300.SH"], "trade_date": ["2026-01-05"], "cum": [1.0]})
    harness.monkeypatch.setattr(index_sync, "_load_etf_factors", lambda repo: factors)
    # 这个事件日上次已经应用过 (标记文件里有记录) → 本次无需重算历史
    index_sync._save_applied_markers(harness.tmp_path, {"510300.SH": "2026-01-05"})
    calls: list[list[str]] = []
    harness.monkeypatch.setattr(
        index_sync, "_load_local_etf_daily",
        lambda repo, syms: (calls.append(list(syms)) or pl.DataFrame()),
    )
    bulk = _FakeProvider(bulk_frames=[_etf_df()])
    _route(harness, _FakeProvider(frames=[]), bulk)
    repo = _FakeRepo(harness.tmp_path)
    day = datetime(2026, 10, 20)

    index_sync.sync_and_persist_etf_daily(repo, CapabilitySet(), start_date=day, end_date=day)

    assert calls == [], "事件日没变时不该回读历史"


def test_etf_enriched_skips_history_when_no_factor_file(harness):
    """没有 ETF 因子文件 = 没有前复权可套 —— 回读全历史重算纯属浪费。

    回归点: 数据页单补 ETF 时 adj_factor_etf 为空, 旧逻辑把全市场当「受除权影响」
    回读 5 年历史重算, 实测 1882 只 ETF 卡住约 3.5 分钟。
    """
    from app.services import kline_sync

    harness.monkeypatch.setattr(kline_sync, "_BULK_FILES_MIN_COVERAGE", 0.0)
    harness.monkeypatch.setattr(index_sync, "_load_etf_factors", lambda repo: pl.DataFrame())
    calls: list[list[str]] = []
    harness.monkeypatch.setattr(
        index_sync, "_load_local_etf_daily",
        lambda repo, syms: (calls.append(list(syms)) or pl.DataFrame()),
    )
    bulk = _FakeProvider(bulk_frames=[_etf_df()])
    _route(harness, _FakeProvider(frames=[]), bulk)
    repo = _FakeRepo(harness.tmp_path)
    day = datetime(2026, 10, 20)

    index_sync.sync_and_persist_etf_daily(repo, CapabilitySet(), start_date=day, end_date=day)

    assert calls == [], "没有因子文件时不该回读历史重算"


def test_etf_enriched_reloads_history_only_for_affected_symbols(harness):
    """窗口内出现除权事件 → 只回读这些标的的历史 (前复权会改写它们的旧价)。"""
    from app.services import kline_sync

    harness.monkeypatch.setattr(kline_sync, "_BULK_FILES_MIN_COVERAGE", 0.0)
    factors = pl.DataFrame({"symbol": ["510300.SH"], "trade_date": ["2026-10-20"], "cum": [1.0]})
    harness.monkeypatch.setattr(index_sync, "_load_etf_factors", lambda repo: factors)
    calls: list[list[str]] = []
    harness.monkeypatch.setattr(
        index_sync, "_load_local_etf_daily",
        lambda repo, syms: (calls.append(list(syms)) or pl.DataFrame()),
    )
    bulk = _FakeProvider(bulk_frames=[_etf_df()])
    _route(harness, _FakeProvider(frames=[]), bulk)
    repo = _FakeRepo(harness.tmp_path)
    day = datetime(2026, 10, 20)

    index_sync.sync_and_persist_etf_daily(repo, CapabilitySet(), start_date=day, end_date=day)

    assert calls == [["510300.SH"]]


# ------------------------------------------ 中心日K分区就绪等待 (15:35 竞态)
def _patch_wait_env(monkeypatch, *, hour=15, minute=36, trading=True, day=None):
    from datetime import date, datetime

    from app import market_time
    from app.market_time import CN_TZ
    from app.services import trading_day

    d = day or date(2026, 12, 16)
    now = datetime(d.year, d.month, d.day, hour, minute, tzinfo=CN_TZ)
    monkeypatch.setattr(index_sync, "_CENTER_WAIT_POLL_S", 0.0)
    monkeypatch.setattr(index_sync, "_CENTER_WAIT_MAX_S", 1.0)
    monkeypatch.setattr(market_time, "cn_now", lambda: now)
    monkeypatch.setattr(market_time, "cn_today", lambda: now.date())
    monkeypatch.setattr(trading_day, "is_trading_day", lambda *a, **k: trading)
    return now.date()


def test_wait_center_daily_waits_for_today_partition(monkeypatch):
    """中心 15:35 还没写出当天 ETF 分区 → 轮询到出现再放行。"""
    target = _patch_wait_env(monkeypatch)
    calls: list[tuple[str, float | None]] = []

    class _Center:
        def available_dates(self, dataset, timeout=None):
            calls.append((dataset, timeout))
            return {"2026-12-15"} if len(calls) == 1 else {"2026-12-15", "2026-12-16"}

    index_sync._wait_center_daily_ready(_Center(), "etf", target)

    assert len(calls) == 2, "第一次没今天分区, 第二次出现后放行"
    assert calls[0] == ("daily_etf", 3.0)


def test_wait_center_daily_skips_before_close_time(monkeypatch):
    """15:35 之前中心本来就没有今天分区, 不要白等。"""
    target = _patch_wait_env(monkeypatch, hour=10, minute=0)

    class _Center:
        def available_dates(self, dataset, timeout=None):
            raise AssertionError("收盘前不该去问中心索引")

    index_sync._wait_center_daily_ready(_Center(), "etf", target)


def test_wait_center_daily_skips_non_trading_day(monkeypatch):
    target = _patch_wait_env(monkeypatch, trading=False)

    class _Center:
        def available_dates(self, dataset, timeout=None):
            raise AssertionError("非交易日不该等")

    index_sync._wait_center_daily_ready(_Center(), "etf", target)


def test_wait_center_daily_returns_when_index_unavailable(monkeypatch):
    """旧版中心/索引不可达 (None): 不依赖索引, 立即放行。"""
    target = _patch_wait_env(monkeypatch)
    calls = []

    class _Center:
        def available_dates(self, dataset, timeout=None):
            calls.append(dataset)
            return None

    index_sync._wait_center_daily_ready(_Center(), "etf", target)
    assert calls == ["daily_etf"]


def test_wait_center_daily_times_out(monkeypatch):
    target = _patch_wait_env(monkeypatch)
    monkeypatch.setattr(index_sync, "_CENTER_WAIT_MAX_S", 0.0)
    calls = []

    class _Center:
        def available_dates(self, dataset, timeout=None):
            calls.append(dataset)
            return {"2026-12-15"}

    index_sync._wait_center_daily_ready(_Center(), "index", target)
    assert calls and calls[0] == "daily_index"
