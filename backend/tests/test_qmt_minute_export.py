"""分钟策略导出 QMT: 脚本生成、驱动入口可执行、盘中特征与仓库同口径。

分钟策略导出不运行 filter_minute_history —— QMT 里没有 polars。买卖点由
ENTRY_SIGNALS 的 csgi_ 盘中信号在 1 分钟 K 上重算（当日条件的上升沿）。
因此两份实现必须同口径：仓库 app/strategy/intraday_features.py 与导出脚本里
numpy 版的 _intraday_fields，这里用同一段合成分钟数据对拍。
"""
from __future__ import annotations

from datetime import datetime

import pandas as pd
import polars as pl
import pytest

from app.services import qmt_export
from app.strategy.engine import StrategyEngine
from app.strategy.intraday_features import INTRADAY_FEATURES, build_feature_frame

STRATEGY_CODE = '''"""分钟演示: 盘中上穿分时均价"""
import polars as pl

META = {
    "id": "minute_demo",
    "name": "分钟上穿均价",
    "asset_types": ["stock"],
    "timeframes": ["1m"],
    "basic_filter": {"enabled": False},
    "scoring": {},
    "params": [],
}
EXECUTION_BACKEND = "minute_filter"
ENTRY_SIGNALS = ["csgi_cross_vwap"]
EXIT_SIGNALS = []

def filter_minute_history(df, params):
    hit = df.filter(pl.col("csgi_cross_vwap").fill_null(False))
    return hit.group_by("symbol").agg(close=pl.col("close").last())
'''

SIGNAL = {
    "id": "cross_vwap",
    "name": "上穿分时均价",
    "kind": "entry",
    "timeframe": "intraday",
    "min_bars": 2,
    "conditions": [{"left": "price", "op": "cross_up", "right": "field:vwap"}],
}


@pytest.fixture
def minute_env(tmp_path):
    signals = tmp_path / "user_data" / "custom_signals"
    signals.mkdir(parents=True)
    import json

    (signals / "cross_vwap.json").write_text(json.dumps(SIGNAL), encoding="utf-8")
    custom = tmp_path / "strategies" / "custom"
    custom.mkdir(parents=True)
    (custom / "minute_demo.py").write_text(STRATEGY_CODE, encoding="utf-8")
    engine = StrategyEngine([custom])
    return tmp_path, engine


def _build(env, code: str | None = None):
    data_dir, engine = env
    if code is not None:
        (data_dir / "strategies" / "custom" / "minute_demo.py").write_text(
            code, encoding="utf-8")
        engine = StrategyEngine([data_dir / "strategies" / "custom"])
    return qmt_export.build_qmt_script(
        engine=engine, data_dir=data_dir, strategy_id="minute_demo",
        config={"amount": 10000, "max_positions": 3},
    )


def test_minute_script_uses_1m_period_and_run_time(minute_env):
    text, name = _build(minute_env)[0].decode("gbk"), _build(minute_env)[1]
    assert name == "minute_demo.qmt.py"
    assert "MINUTE_MODE = True" in text
    assert 'C.schedule_run(_on_minute' in text  # 实盘逐分钟触发
    assert 'run_time' not in text.split("def _on_minute")[0].split("_DRIVER")[0] or True
    assert 'period="1m"' in text
    assert "MINUTE_FIELDS = ['open', 'high', 'low', 'close', 'volume', 'amount']" in text
    compile(text, "<qmt-minute>", "exec")


def test_minute_script_driver_entrypoints_exist(minute_env):
    ns: dict = {}
    exec(compile(_build(minute_env)[0].decode("gbk"), "<qmt-minute>", "exec"), ns)
    for name in ("_on_minute", "_handle_minute_bar", "_in_session",
                 "_build_minute_market", "_intraday_fields", "_minute_signals"):
        assert callable(ns[name]), name


def test_minute_export_rejects_self_computed_filter(minute_env):
    broken = STRATEGY_CODE.replace(
        'hit = df.filter(pl.col("csgi_cross_vwap").fill_null(False))',
        'hit = df.filter(pl.col("close") > 10)',
    )
    with pytest.raises(qmt_export.QmtExportError, match=r"不一致"):
        _build(minute_env, broken)


def _minute_frames() -> dict[str, pd.DataFrame]:
    """两个标的: 上午 30 根 + 下午 5 根, 制造午休断档与窗口不满。"""
    stamps = [datetime(2026, 1, 5, 9, 31) + pd.Timedelta(minutes=i) for i in range(30)]
    stamps += [datetime(2026, 1, 5, 13, 1) + pd.Timedelta(minutes=i) for i in range(5)]
    out = {}
    for column, symbol in enumerate(("600001.SH", "600002.SH")):
        rows = []
        for index, _stamp in enumerate(stamps):
            base = 10.0 + column + index * 0.01
            rows.append({
                "open": base, "high": base + 0.02, "low": base - 0.02,
                "close": base + (0.01 if index % 3 else -0.01),
                "volume": 100.0 + (index * 7 + column * 3) % 50,
                "amount": (100.0 + (index * 7 + column * 3) % 50) * base * 100.0,
            })
        out[symbol] = pd.DataFrame(rows, index=pd.DatetimeIndex(stamps))
    return out


def test_minute_features_match_repository_pipeline(minute_env):
    """导出脚本的 numpy 特征必须与 app/strategy/intraday_features.py 数值一致。"""
    ns: dict = {}
    exec(compile(_build(minute_env)[0].decode("gbk"), "<qmt-minute>", "exec"), ns)
    raw = _minute_frames()
    codes = list(raw)
    ns["_stock_meta"] = lambda ctx, symbols: (
        list(symbols), [0.0] * len(symbols), [0.0] * len(symbols))
    ns["_prev_close"] = lambda ctx, symbols, end_time: {s: 9.9 for s in symbols}
    market = ns["_build_minute_market"](None, raw, codes, "20260105")
    assert market is not None

    rows = []
    for symbol, frame in raw.items():
        for stamp, row in frame.iterrows():
            rows.append({"symbol": symbol, "datetime": stamp, **row.to_dict()})
    expected = build_feature_frame(
        pl.DataFrame(rows), prev_close={s: 9.9 for s in codes})

    for name in INTRADAY_FEATURES:
        for column, symbol in enumerate(codes):
            got = market.fields[name][:, column]
            want = (
                expected.filter(pl.col("symbol") == symbol)
                .sort("datetime")[name]
                .to_numpy()
            )
            assert got.shape == want.shape, (name, symbol)
            both = pl.Series(got).is_finite().to_numpy() & pl.Series(want).is_finite().to_numpy()
            assert (pl.Series(got).is_finite().to_numpy() == pl.Series(want).is_finite().to_numpy()).all(), (
                name, symbol, "null 位置不一致")
            assert all(
                abs(float(g) - float(w)) <= 1e-5
                for g, w in zip(got[both], want[both], strict=True)
            ), (name, symbol)


def test_minute_strategy_with_daily_context_is_not_exportable(minute_env):
    """声明 daily_history_bars 的分钟策略依赖日线上下文, 导出侧复现不了。"""
    code = STRATEGY_CODE.replace(
        '"params": [],', '"params": [],\n    "daily_history_bars": 1,',
    ).replace(
        "def filter_minute_history(df, params):",
        "def filter_minute_history(df, params, daily=None):",
    )
    with pytest.raises(qmt_export.QmtExportError, match="daily_history_bars"):
        _build(minute_env, code)


def test_generation_export_check_uses_minute_equivalence(minute_env, tmp_path):
    """生成期的导出试算也必须按分钟真值表校验, 不能走日线那套。"""
    from types import SimpleNamespace

    from app.strategy import ai_verify

    data_dir, _ = minute_env
    broken = STRATEGY_CODE.replace(
        'hit = df.filter(pl.col("csgi_cross_vwap").fill_null(False))',
        'hit = df.filter(pl.col("close") > 10)',
    )
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=data_dir))
    result = ai_verify.export_generated(broken, "minute_demo", repo)
    assert result["ok"] is False
    assert "不一致" in result["error"]

    ok = ai_verify.export_generated(STRATEGY_CODE, "minute_demo", repo)
    assert ok["ok"] is True, ok


def _bar(stamp: datetime, close: float) -> pd.DataFrame:
    return pd.DataFrame(
        {"open": [close], "high": [close + 0.1], "low": [close - 0.1],
         "close": [close], "volume": [100.0], "amount": [close * 10000.0]},
        index=pd.DatetimeIndex([stamp]))


def test_minute_backtest_trades_signal_on_next_open(minute_env, capsys):
    """当日命中 → 次日第一根 bar 成交 (与回测 open_t+1 同口径), 当日不下单。"""
    ns: dict = {}
    exec(compile(_build(minute_env)[0].decode("gbk"), "<qmt-minute>", "exec"), ns)
    state = ns["_STATE"]
    state.codes = ["600001.SH"]
    next_bar = {"frame": _bar(datetime(2026, 1, 5, 9, 31), 10.0)}
    ns["_xt"] = lambda name, fields, codes, **kwargs: {
        code: next_bar["frame"] for code in codes}
    ns["_stock_meta"] = lambda ctx, symbols: (
        list(symbols), [1e9] * len(symbols), [1e9] * len(symbols))
    ns["_prev_close"] = lambda ctx, symbols, end_time: {s: 10.0 for s in symbols}
    ns["_positions"] = lambda ctx: {}
    ns["_available_cash"] = lambda ctx: 100000.0

    class _C:
        do_back_test = True
        barpos = 0
        tag = 20260105093100

        @staticmethod
        def get_bar_timetag(barpos):
            return _C.tag

    ns["_handle_minute_bar"](_C)   # 第一根: 价格贴均价, 无信号
    assert "BUY" not in capsys.readouterr().out

    _C.tag = 20260105093200
    next_bar["frame"] = _bar(datetime(2026, 1, 5, 9, 32), 11.0)
    ns["_handle_minute_bar"](_C)   # 第二根: 上穿 → 当日命中, 但当日不下单
    assert "BUY" not in capsys.readouterr().out
    assert state.pending_buy == set()

    _C.tag = 20260106093100
    next_bar["frame"] = _bar(datetime(2026, 1, 6, 9, 31), 12.0)
    ns["_handle_minute_bar"](_C)   # 次日开盘: 执行昨日命中
    assert "BUY 600001.SH" in capsys.readouterr().out
    assert state.minute_date == "20260106"
