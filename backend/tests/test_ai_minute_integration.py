from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

import polars as pl
import pytest

from app.api.strategy import AIIterateRequest, BuildRequest
from app.custom.assistant import tools as assistant_tools
from app.services import tool_catalog
from app.services.screener import ScreenerService
from app.strategy.ai_generator import AIStrategyGenerator
from app.strategy.ai_iterator import AIStrategyIterator
from app.strategy.engine import StrategyDataContext, StrategyEngine

MINUTE_CODE = '''import polars as pl
META = {"id": "custom_minute", "name": "分钟策略", "asset_types": ["stock"],
        "timeframes": ["1m"], "basic_filter": {"enabled": False}, "scoring": {}}
EXECUTION_BACKEND = "minute_filter"
def filter_minute_history(df, params):
    return df.group_by("symbol").agg(close=pl.col("close").last(),
                                   last_datetime=pl.col("datetime").max())
'''


EXPORTABLE_MINUTE_CODE = '''import polars as pl
META = {"id": "custom_minute", "name": "分钟策略", "asset_types": ["stock"],
        "timeframes": ["1m"], "basic_filter": {"enabled": False}, "scoring": {}}
EXECUTION_BACKEND = "minute_filter"
ENTRY_SIGNALS = ["csgi_breakout"]
EXIT_SIGNALS = []
RULES = """
1. 盘中信号触发入场
2. 只做 A 股
3. 按触发分钟收盘价成交
"""
def filter_minute_history(df, params):
    hit = df.filter(pl.col("csgi_breakout").fill_null(False))
    return hit.group_by("symbol").agg(close=pl.col("close").last(),
                                      last_datetime=pl.col("datetime").max())
'''


def _minute_data_dir(tmp_path, *signal_ids):
    from app.strategy import custom_signals

    for sid in signal_ids:
        custom_signals.save_one(tmp_path, {
            "id": sid, "name": f"盘中信号{sid}", "kind": "entry",
            "timeframe": "intraday",
            "conditions": [{"left": "price", "op": "cross_up", "right": "field:vwap"}],
        })
    custom_signals.invalidate_intraday_cache()
    return tmp_path


def test_ai_generation_accepts_minute_backend(tmp_path):
    """分钟策略可导出 QMT (1m K + 盘中信号上升沿), 生成链路不再排除它。"""
    assert BuildRequest(step=1, execution_backend="minute_filter").execution_backend == "minute_filter"
    assert AIIterateRequest(execution_backend="minute_filter").execution_backend == "minute_filter"
    gen = AIStrategyGenerator(
        execution_backend="minute_filter", data_dir=_minute_data_dir(tmp_path, "breakout")
    )
    result = gen.validate_code(EXPORTABLE_MINUTE_CODE)
    assert result["valid"], result["error"]


def test_ai_generation_rejects_fabricated_minute_signal(tmp_path):
    """编造未注册的 csgi_ 信号 = 假指标, 生成期直接拦下。"""
    bad = EXPORTABLE_MINUTE_CODE.replace("csgi_breakout", "csgi_jjj_trigger")
    result = AIStrategyGenerator(
        execution_backend="minute_filter", data_dir=_minute_data_dir(tmp_path, "breakout")
    ).validate_code(bad)
    assert not result["valid"]
    assert "不可用的信号" in (result["error"] or "")
    assert "csgi_jjj_trigger" in (result["error"] or "")


def test_ai_generation_rejects_minute_self_computed_condition(tmp_path):
    """入场夹带声明信号之外的列 → QMT 侧重算不出来, 生成期就判失败。"""
    bad = EXPORTABLE_MINUTE_CODE.replace(
        'pl.col("csgi_breakout").fill_null(False)',
        '(pl.col("csgi_breakout") & (pl.col("vwap") > pl.col("close")))',
    )
    result = AIStrategyGenerator(
        execution_backend="minute_filter", data_dir=_minute_data_dir(tmp_path, "breakout")
    ).validate_code(bad)
    assert not result["valid"]


def test_ai_generation_rejects_minute_non_stock_asset_types():
    """分钟回测/导出当前只支持 A 股; META.asset_types 写错在生成期就拦。"""
    bad = EXPORTABLE_MINUTE_CODE.replace('"asset_types": ["stock"]', '"asset_types": ["etf"]')

    result = AIStrategyGenerator(execution_backend="minute_filter").validate_code(bad)

    assert not result["valid"]
    assert "asset_types" in (result["error"] or "")


def test_minute_export_requires_close_and_last_datetime():
    """回测按触发分钟收盘价入场、用 last_datetime 记录触发时间, 缺列不能导出。"""
    from types import SimpleNamespace

    from app.services.qmt_export import _minute_filter_equivalence_error

    def fn(df, params):
        return df.filter(pl.col("csgi_x")).group_by("symbol").agg(
            close=pl.col("close").last()
        )

    strategy = SimpleNamespace(
        filter_minute_history_fn=fn,
        meta={"scoring": {}},
        execution_backend="minute_filter",
    )

    error = _minute_filter_equivalence_error(strategy, {}, ["csgi_x"])

    assert "last_datetime" in (error or "")


@pytest.fixture
def context(tmp_path):
    custom = tmp_path / "strategies" / "custom"
    custom.mkdir(parents=True)
    (custom / "custom_minute.py").write_text(MINUTE_CODE, encoding="utf-8")
    engine = StrategyEngine([custom, tmp_path / "strategies" / "ai"])
    return assistant_tools.ToolContext(data_dir=tmp_path, engine=engine, repo=SimpleNamespace())


def test_assistant_executes_latest_minute_partition(monkeypatch, context):
    day = date(2026, 10, 20)
    minute_day = date(2026, 10, 21)
    context.repo.latest_minute_date_global = lambda: minute_day
    monkeypatch.setattr(ScreenerService, "latest_date", lambda self: day)
    monkeypatch.setattr(ScreenerService, "_assert_integrity", lambda *a, **kw: None)
    monkeypatch.setattr(ScreenerService, "_load_enriched_for_date", lambda self, d: pl.DataFrame({
        "symbol": ["600001.SH"], "date": [d], "name": ["测试股"],
    }))
    seen = []

    def history(self, as_of, current):
        seen.append(as_of)
        return pl.DataFrame({"symbol": ["600001.SH"], "close": [10.2],
                             "datetime": [datetime(2026, 10, 21, 10, 0)]})

    monkeypatch.setattr(ScreenerService, "_load_minute_history", history)
    result = assistant_tools._run_strategy({"strategy_id": "custom_minute"}, context)
    assert result["total"] == 1
    assert result["timeframe"] == "1m" and result["as_of"] == str(minute_day)
    assert seen == [minute_day]


def test_assistant_can_create_existing_intraday_signal(context):
    result = assistant_tools._create_signal_strategy({
        "name": "分时上穿均价", "kind": "entry", "timeframe": "intraday", "min_bars": 2,
        "conditions": [{"left": "price", "op": "cross_up", "right": "field:vwap"}],
    }, context)
    assert result["signal"]["timeframe"] == "intraday"
    assert result["signal"]["min_bars"] == 2


@pytest.mark.parametrize("usable", [True, False])
def test_runtime_capabilities_are_visible_to_ai(monkeypatch, usable):
    from app.data_providers import capabilities

    monkeypatch.setattr(capabilities, "resolve_capability_sources", lambda: [
        {"id": "minute", "source": "demo", "usable": usable},
    ])
    rows = tool_catalog.list_data_capabilities()["capabilities"]
    minute = next(row for row in rows if row["id"] == "minute")
    assert minute["source"] == "demo" and minute["usable"] is usable


@pytest.mark.parametrize("args", [{"timeframe": "1d"}, {"asset_type": "etf"}])
def test_assistant_rejects_unsupported_target_before_reading_data(context, args):
    with pytest.raises(ValueError, match="策略不支持"):
        assistant_tools._run_strategy({"strategy_id": "custom_minute", **args}, context)


def test_assistant_reports_missing_minute_data(monkeypatch, context):
    monkeypatch.setattr(ScreenerService, "latest_date", lambda self: date(2026, 10, 21))
    context.repo.latest_minute_date_global = lambda: None
    with pytest.raises(ValueError, match="本地无分钟K"):
        assistant_tools._run_strategy({"strategy_id": "custom_minute"}, context)


def _etf_strategy(context):
    code = '''import polars as pl
META = {"id": "custom_etf", "name": "ETF", "asset_types": ["etf"],
        "timeframes": ["1d"], "basic_filter": {"enabled": False}, "scoring": {}}
def filter(df, params):
    return pl.col("close") > params.get("threshold", 10)
'''
    path = context.data_dir / "strategies" / "custom" / "custom_etf.py"
    path.write_text(code, encoding="utf-8")
    context.engine.reload()
    return context.engine.get("custom_etf")


def test_assistant_selects_etf_and_applies_run_params(monkeypatch, context):
    _etf_strategy(context)
    seen = []
    monkeypatch.setattr(ScreenerService, "latest_date", lambda self: date(2026, 10, 21))

    def load(self, as_of):
        seen.append(self.asset_type)
        return pl.DataFrame({"symbol": ["510300.SH"], "close": [3.5], "name": ["ETF"]})

    monkeypatch.setattr(ScreenerService, "_assert_integrity", lambda *a, **kw: None)
    monkeypatch.setattr(ScreenerService, "_load_enriched_for_date", load)
    result = assistant_tools._run_strategy({
        "strategy_id": "custom_etf", "params": {"threshold": 3},
    }, context)
    assert result["asset_type"] == "etf" and result["timeframe"] == "1d"
    assert result["total"] == 1 and result["rows"][0]["symbol"] == "510300.SH"
    assert seen == ["etf"]
    assert not (context.data_dir / "strategies" / "overrides").exists()


@pytest.mark.asyncio
async def test_backtest_and_final_iteration_select_etf(monkeypatch, context):
    _etf_strategy(context)
    seen = []

    def run(data_dir, *, asset_type, **kwargs):
        seen.append(asset_type)
        return {"stats": {"n_trades": 2}}

    monkeypatch.setattr(tool_catalog, "run_backtest", run)
    payload = await assistant_tools.execute_assistant_tool(
        "run_backtest", {"strategy_id": "custom_etf"}, context,
    )
    assert payload["ok"], payload
    final = await AIStrategyIterator()._backtest_final(
        str(context.data_dir), "custom_etf", engine=context.engine, repo=context.repo,
    )
    assert final == {"n_trades": 2}
    assert seen == ["etf", "etf"]


@pytest.mark.asyncio
@pytest.mark.parametrize("earliest", [None, date(2026, 10, 21)])
async def test_minute_backtest_rejects_missing_coverage_before_worker(monkeypatch, context, earliest):
    context.repo.earliest_minute_date = lambda: earliest
    worker = []
    monkeypatch.setattr("app.backtest.worker.make_worker_task", lambda *a: worker.append(a))
    result = await assistant_tools.execute_assistant_tool("run_backtest", {
        "strategy_id": "custom_minute", "start": "2026-10-20", "end": "2026-10-21",
    }, context)
    assert not result["ok"] and "无法覆盖回测起始日" in result["error"]
    assert not worker


@pytest.mark.asyncio
async def test_minute_backtest_preserves_params_and_worker_contract(monkeypatch, context):
    context.repo.earliest_minute_date = lambda: date(2026, 10, 20)
    seen = []

    def task(kind, data_dir, cfg):
        seen.append((kind, cfg))
        return cfg

    monkeypatch.setattr("app.backtest.worker.make_worker_task", task)
    monkeypatch.setattr("app.backtest.worker.run_worker_task", lambda task: {"stats": {"n_trades": 3}})
    result = await assistant_tools.execute_assistant_tool("run_backtest", {
        "strategy_id": "custom_minute", "start": "2026-10-20", "end": "2026-10-21",
        "params": {"volume_window": 20},
    }, context)
    assert result["ok"], result
    kind, cfg = seen[0]
    assert kind == "backtest" and cfg.strategy_id == "custom_minute"
    assert cfg.asset_type == "stock" and cfg.params == {"volume_window": 20}
    assert cfg.start == date(2026, 10, 20) and cfg.end == date(2026, 10, 21)
    assert result["result"]["stats"]["n_trades"] == 3


def test_minute_custom_output_scoring_runs_with_real_engine(context):
    code = MINUTE_CODE.replace('"scoring": {}', '"scoring": {"minute_strength": 1.0}').replace(
        'last_datetime=pl.col("datetime").max()',
        'last_datetime=pl.col("datetime").max(), minute_strength=pl.col("close").last()',
    )
    (context.data_dir / "strategies" / "custom" / "custom_minute.py").write_text(code, encoding="utf-8")
    context.engine.reload()
    frame = pl.DataFrame({"symbol": ["600001.SH", "600002.SH"], "close": [10., 20.],
                          "datetime": [datetime(2026, 10, 21, 10)] * 2})
    result = context.engine.run("custom_minute", StrategyDataContext(
        asset_type="stock", timeframe="1m", as_of=date(2026, 10, 21), history=frame,
    ))
    assert result.total == 2
    assert [row["symbol"] for row in result.rows] == ["600002.SH", "600001.SH"]
    assert result.rows[0]["score"] > result.rows[1]["score"]


def test_api_and_ai_share_minute_backtest_coverage_error(context):
    from fastapi import HTTPException

    from app.api.backtest import _guard_minute_strategy_backtest

    context.repo.earliest_minute_date = lambda: date(2026, 10, 21)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        strategy_engine=context.engine, repo=context.repo,
    )))
    with pytest.raises(HTTPException) as error:
        _guard_minute_strategy_backtest(request, "custom_minute", date(2026, 10, 20), "stock")
    assert error.value.status_code == 400
    assert "无法覆盖回测起始日" in error.value.detail
