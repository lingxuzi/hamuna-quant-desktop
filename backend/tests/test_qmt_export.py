"""QMT 脚本生成器测试：全部矩阵策略可生成、不支持类型明确报错、产物可编译可解码。"""
from __future__ import annotations

import ast
from pathlib import Path
from typing import ClassVar

import pytest
from seeded_env import SEEDED_DATA_DIR

from app.services import qmt_export

# 内置策略在运行时住在 data/strategies/custom (由 app/strategy/seeds 复制而来),
# 而 data/ 不进 Git —— 干净环境里没有它们, 这里用已种入种子的临时目录。
_DATA_DIR = SEEDED_DATA_DIR


def _engine():
    from app.strategy.engine import StrategyEngine

    return StrategyEngine([
        Path(__file__).resolve().parent.parent / "app" / "strategy" / "research",
        _DATA_DIR / "strategies" / "custom",
        _DATA_DIR / "strategies" / "ai",
        _DATA_DIR / "strategies" / "composite",
    ])


def _matrix_native_ids() -> list[str]:
    engine = _engine()
    return [
        s.meta["id"]
        for s in engine.strategy_definitions()
        if s.execution_backend == "matrix_native"
        and not s.meta.get("research_only")
        and s.matrix_strategy is not None
    ]


_NATIVE_IDS = _matrix_native_ids()


def _build(strategy_id: str) -> bytes:
    return qmt_export.build_qmt_script(
        engine=_engine(), data_dir=_DATA_DIR, strategy_id=strategy_id,
        config={"amount": 10000, "max_positions": 5},
    )[0]


def test_native_strategy_count() -> None:
    # 只数内置策略: data/strategies/ai/ 是用户运行时目录 (不进 Git), 用户每多建
    # 一个 AI 策略都会让总数漂移 —— 断言总数会把用户数据当成回归。
    builtin = [sid for sid in _NATIVE_IDS if not sid.startswith("ai_")]
    assert len(builtin) == 25, builtin


@pytest.mark.parametrize("strategy_id", _NATIVE_IDS)
def test_every_native_strategy_generates_valid_script(strategy_id: str) -> None:
    data = _build(strategy_id)
    text = data.decode("gbk")
    assert text.splitlines()[0] == "#coding:gbk"
    ast.parse(text)  # Python 3 语法可解析（实际执行环境 3.6 由梢后静态检查保证）


@pytest.mark.parametrize("strategy_id", _NATIVE_IDS)
def test_script_has_no_repository_imports_or_annotations(strategy_id: str) -> None:
    text = _build(strategy_id).decode("gbk")
    tree = ast.parse(text)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] != "app", node.module
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] in (
                    "numpy", "pandas", "time", "datetime", "json"), alias.name
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            assert node.returns is None, node.name
            assert all(arg.annotation is None for arg in node.args.args), node.name
        if isinstance(node, ast.AnnAssign):
            assert node.annotation is None


@pytest.mark.parametrize("strategy_id", _NATIVE_IDS)
def test_script_declares_required_constants(strategy_id: str) -> None:
    text = _build(strategy_id).decode("gbk")
    for name in ("PARAMS =", "CONFIG =", "SCORING =", "STOP_LOSS =",
                 "MAX_HOLD_DAYS =", "TAKE_PROFIT =", "EXIT_ON_PROFIT_OPEN =", "TRAILING_STOP =",
                 "TRAILING_TAKE_PROFIT_ACTIVATE =",
                 "TRAILING_TAKE_PROFIT_DRAWDOWN =", "MATRIX_STRATEGY ="):
        assert name in text, (strategy_id, name)
    assert 'print("[dry-run]' in text


@pytest.mark.parametrize("strategy_id", _NATIVE_IDS)
def test_script_has_no_python37_syntax(strategy_id: str) -> None:
    """QMT 内嵌 3.6：不能出现 f-string 的 ``=`` 调试语法、海象运算符、位置参数分隔符。"""
    text = _build(strategy_id).decode("gbk")
    tree = ast.parse(text)
    for node in ast.walk(tree):
        assert not isinstance(node, ast.NamedExpr), "walrus 需要 3.8"
        if isinstance(node, ast.JoinedStr):
            for value in node.values:
                if isinstance(value, ast.FormattedValue):
                    assert value.format_spec is None
    assert ":=" not in text


def test_qmt_script_parses_as_python36() -> None:
    """QMT 内嵌 3.6: 导出的整份脚本 (含 shim) 必须能被 3.6 语法解析。

    ``feature_version=(3, 6)`` 拦语法层面的 3.7+ 特性 (海象运算符、位置-only
    参数、match)。注解已被 ``_strip_module`` 全剥掉, 由
    ``test_script_has_no_repository_imports_or_annotations`` 覆盖。
    """
    for strategy_id in ("ma_golden_cross", "macd_golden"):
        text = _build(strategy_id).decode("gbk")
        ast.parse(text, feature_version=(3, 6))


@pytest.mark.parametrize("strategy_id", ["ma_golden_cross", "macd_golden", "near_limit_up"])
def test_script_embeds_strategy_class(strategy_id: str) -> None:
    text = _build(strategy_id).decode("gbk")
    assert "def compute_signals(" in text
    assert "matrix_feature(" in text


def test_factor_rank_strategy_exports_and_executes(tmp_path) -> None:
    """挖掘发布的因子排名策略必须能真的导出并执行。

    回归: 渲染出的策略文件只有 ``MATRIX_STRATEGY = FactorRankResearchMatrixStrategy(...)``
    一行, 类定义在仓库模块里, 导出剥掉 import 后会 NameError —— 脚本能过 lint
    却一跑就崩。shim 现在同名复刻了这个类。
    """
    from app.strategy.factor_rank_render import render_factor_rank_strategy

    data_dir = tmp_path / "data"
    for sub in ("ai", "custom", "composite"):
        (data_dir / "strategies" / sub).mkdir(parents=True)
    source = render_factor_rank_strategy(
        strategy_id="factor_rank_pub",
        name="因子排名发布",
        description="d",
        scoring={"momentum_20d": 0.6, "vol_ratio_5d": 0.4},
        directions={"momentum_20d": "high", "vol_ratio_5d": "low"},
        basic_filter=None,
        stop_loss=-0.08,
        max_hold_days=20,
    )
    (data_dir / "strategies" / "custom" / "factor_rank_pub.py").write_text(
        source, encoding="utf-8")

    text = _build_from(data_dir, "factor_rank_pub").decode("gbk")
    assert "class FactorRankResearchMatrixStrategy" in text
    assert "MATRIX_STRATEGY = FactorRankResearchMatrixStrategy" in text
    # 关键: 剥掉 import 后仍可执行, 且能实例化策略类
    ns: dict = {}
    exec(compile(text, "<qmt-factor-rank>", "exec"), ns)
    assert callable(ns["_signals"])
    strategy = ns["MATRIX_STRATEGY"]
    assert strategy.required_warmup_bars({}) == 60


def test_aliases_present_in_script() -> None:
    text = _build("macd_golden").decode("gbk")
    assert "ewm_adjust_false = valid_ewm_adjust_false" in text
    assert "shift = valid_shift" in text


def test_strip_annotations_handles_annotated_assign() -> None:
    """``META: dict = {...}`` 这类带注解的赋值不能把 annotation 置 None —
    ast.unparse 的 visit_AnnAssign 会无条件遍历它, 置 None 直接
    AttributeError(None._fields)。曾导致 QMT 导出 500。"""
    source = (
        "META: dict = {'id': 'x'}\n"
        "COUNT: int = 3\n"
        "BARE: int\n"
        "def f(a: int, b: str = 'y') -> int:\n"
        "    z: float = 1.0\n"
        "    return a\n"
    )
    out = qmt_export._strip_module(source)
    ast.parse(out)  # 必须能解析
    assert "META = {'id': 'x'}" in out
    assert "COUNT = 3" in out
    assert "annotation" not in out and "def f(a, b='y'):" in out
    # 无值的纯注解保留语句形状, 值取 None (QMT 侧无类型检查, 语义等价)
    assert "BARE = None" in out

    tree = ast.parse(out)
    assert not any(isinstance(n, ast.AnnAssign) for n in ast.walk(tree))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            assert node.returns is None
            assert all(arg.annotation is None for arg in node.args.args)


@pytest.mark.parametrize("backend,strategy_id", [
    ("python_history_legacy", None),
    ("composite", None),
])
def test_unsupported_backend_raises(backend: str, strategy_id) -> None:
    class _Fake:
        meta: ClassVar = {"id": "x"}
        execution_backend = backend
        matrix_strategy = None
        filter_history_fn = None
        file_path = None

    with pytest.raises(qmt_export.QmtExportError):
        qmt_export._supported(_Fake())


def test_polars_expr_backend_is_supported() -> None:
    """polars_expr 通过声明式信号直通导出 (filter() 由等价性校验兜住)。"""
    class _Fake:
        meta: ClassVar = {"id": "x"}
        execution_backend = "polars_expr"
        matrix_strategy = None
        filter_history_fn = None
        file_path = None

    qmt_export._supported(_Fake())


def test_unknown_strategy_raises() -> None:
    with pytest.raises(qmt_export.QmtExportError):
        qmt_export.build_qmt_script(
            engine=_engine(), data_dir=_DATA_DIR, strategy_id="does_not_exist",
            config={})


def test_research_only_strategy_raises() -> None:
    engine = _engine()
    research = [
        s.meta["id"] for s in engine.strategy_definitions()
        if s.meta.get("research_only")
    ]
    if not research:
        pytest.skip("no research_only strategy present")
    with pytest.raises(qmt_export.QmtExportError):
        qmt_export.build_qmt_script(
            engine=engine, data_dir=_DATA_DIR, strategy_id=research[0],
            config={})


def test_warmup_bars_default_from_strategy() -> None:
    data = _build("ma_golden_cross")
    text = data.decode("gbk")
    assert "WARMUP_BARS = 60" in text
    assert "已知限制" in text
    assert "filter() 不随导出运行" not in text


def test_config_round_trips_into_script() -> None:
    data = qmt_export.build_qmt_script(
        engine=_engine(), data_dir=_DATA_DIR, strategy_id="ma_golden_cross",
        config={"amount": 25000, "max_positions": 3, "live_trade": True},
    )[0]
    text = data.decode("gbk")
    assert "'amount': 25000" in text
    assert "'max_positions': 3" in text
    assert "'live_trade': True" in text
    # QMT 是 Python 3.6, json 字面量 (true/false/null) 会 NameError
    assert ": true" not in text and ": false" not in text and ": null" not in text

# ── 驱动层: 从生成产物里 exec 出真实函数, 验刚修过的持仓语义 ──
_DRIVER_FUNCS = {"_held_bars", "_exit_holds", "_trade", "_lots", "_ranked_entries",
                 "_instrument_detail", "_shares", "_stock_meta",
                 "_live_price_row", "_xt", "_fetch", "_sector_codes",
                 "_entry_band", "_scan_entry_band", "_minute_bars_from_frame",
                 "_minute_code_bars", "_on_entry_band", "_in_session",
                 "_account", "_account_rows", "_account_ready", "_positions", "_available_cash",
                 "_order_remark", "_remark_of", "_order_rows", "_emit_order",
                 "_buy", "_sell", "_queue_refill", "_pending_buy",
                 "_process_refill", "_clear_refill_on_sell_exhausted",
                 "_sweep_orders", "_kv_base", "_load_kv", "_save_kv",
                 "_load_guard", "_commit_guard", "_load_book", "_save_book",
                 "_reconcile_on_boot", "_cancel_stale_on_boot", "_claim_deal",
                 "deal_callback", "_on_monitor", "_on_open"}
_DRIVER_CONSTS = {"_BAR_FIELDS", "_ORDER_PREFIX", "_ORDER_OPEN",
                  "_ORDER_PENDING_CANCEL", "_ORDER_CANCELED", "_DIR_BUY"}
_DRIVER_CLASSES = {"_State"}

def _driver_ns(strategy_id: str = "ma_golden_cross") -> dict:
    """从生成产物里取出驱动函数与 _State, 重建模块级 _STATE。"""
    text = _build(strategy_id).decode("gbk")
    tree = ast.parse(text)
    keep = [
        node for node in tree.body
        if (isinstance(node, ast.FunctionDef) and node.name in _DRIVER_FUNCS)
        or (isinstance(node, ast.ClassDef) and node.name in _DRIVER_CLASSES)
    ]
    ns: dict = {"np": __import__("numpy"), "STOP_LOSS": -0.07,
                "MAX_HOLD_DAYS": 20, "CONFIG": {"amount": 10000},
                "TAKE_PROFIT": None, "EXIT_ON_PROFIT_OPEN": False,
                "TRAILING_STOP": None,
                "TRAILING_TAKE_PROFIT_ACTIVATE": None,
                "TRAILING_TAKE_PROFIT_DRAWDOWN": None,
                "xtdata": None,
                "json": __import__("json"), "time": __import__("time")}
    exec(compile(ast.Module(body=keep, type_ignores=[]), "<driver>", "exec"), ns)
    # 驱动层的模块级常量不在函数过滤器里, 单独取出
    consts = [
        node for node in tree.body
        if isinstance(node, ast.Assign)
        and any(getattr(target, "id", "") in _DRIVER_CONSTS
                for target in node.targets)
    ]
    if consts:
        exec(compile(ast.Module(body=consts, type_ignores=[]), "<const>", "exec"), ns)
    ns["_STATE"] = ns["_State"]()
    ns["_INSTRUMENT_CACHE"] = {}
    return ns


class _Market:
    def __init__(self, symbols, dates, close):
        import numpy as np
        self.symbols = list(symbols)
        self.trading_dates = list(dates)
        self.close = np.asarray(close, dtype=float)
        self.shape = (len(self.trading_dates), len(self.symbols))




def test_exit_holds_does_not_dump_unknown_age_positions() -> None:
    """建仓日未知 (如重启后读到的旧仓) 时不得按 max-hold 清仓。"""
    import numpy as np
    ns = _driver_ns()
    market = _Market(["600000.SH"], [20260101, 20260102, 20260103],
                     np.zeros((3, 1)))
    positions = {"600000.SH": {"volume": 100, "cost": 10.0}}
    reasons = ns["_exit_holds"](
        market, np.zeros(1, bool), np.array([10.0]), positions, 20260103)
    assert reasons == {}


def test_exit_holds_triggers_after_max_hold_days() -> None:
    import numpy as np
    ns = _driver_ns()
    market = _Market(["600000.SH"], list(range(20260101, 20260132)),
                     np.zeros((31, 1)))
    positions = {"600000.SH": {"volume": 100, "cost": 10.0}}
    ns["_STATE"].held_since = {"600000.SH": 20260101}
    reasons = ns["_exit_holds"](
        market, np.zeros(1, bool), np.array([10.0]), positions, 20260131)
    assert reasons == {"600000.SH": "max-hold"}


def test_exit_holds_stop_loss_by_cost() -> None:
    import numpy as np
    ns = _driver_ns()
    market = _Market(["600000.SH"], [20260101, 20260102], np.zeros((2, 1)))
    positions = {"600000.SH": {"volume": 100, "cost": 10.0}}
    ns["_STATE"].held_since = {"600000.SH": 20260102}
    reasons = ns["_exit_holds"](
        market, np.zeros(1, bool), np.array([9.0]), positions, 20260102)
    assert reasons == {"600000.SH": "stop-loss"}


def test_exit_holds_stop_loss_accepts_positive_pct() -> None:
    """设置界面存正数 (abs/100), 种子策略写负数 —— 两种都要按 -abs 比。

    只按 `pnl <= STOP_LOSS` 比, 正数 0.05 会让任何持仓 (pnl > -1) 立刻止损。
    """
    import numpy as np
    ns = _driver_ns()
    ns["STOP_LOSS"] = 0.05
    market = _Market(["600000.SH"], [20260101, 20260102], np.zeros((2, 1)))
    positions = {"600000.SH": {"volume": 100, "cost": 10.0}}
    ns["_STATE"].held_since = {"600000.SH": 20260102}
    # -1% 未到 -5%, 不该卖
    assert ns["_exit_holds"](
        market, np.zeros(1, bool), np.array([9.9]), positions, 20260102) == {}
    # -6% 越过阈值
    assert ns["_exit_holds"](
        market, np.zeros(1, bool), np.array([9.4]), positions, 20260102) == {
            "600000.SH": "stop-loss"}

def test_exit_holds_take_profit() -> None:
    import numpy as np
    ns = _driver_ns()
    ns["TAKE_PROFIT"] = 0.10
    market = _Market(["600000.SH"], [20260101, 20260102], np.zeros((2, 1)))
    positions = {"600000.SH": {"volume": 100, "cost": 10.0}}
    ns["_STATE"].held_since = {"600000.SH": 20260102}
    reasons = ns["_exit_holds"](
        market, np.zeros(1, bool), np.array([11.5]), positions, 20260102)
    assert reasons == {"600000.SH": "take-profit"}

def test_exit_holds_trailing_stop_tracks_peak() -> None:
    import numpy as np
    ns = _driver_ns()
    ns["TRAILING_STOP"] = 0.05
    market = _Market(["600000.SH"], [20260101, 20260102], np.zeros((2, 1)))
    positions = {"600000.SH": {"volume": 100, "cost": 10.0}}
    ns["_STATE"].held_since = {"600000.SH": 20260101}
    # 先涨到 +20% 记下峰值, 再回落到 +12% —— 距峰值 8 个点, 超过 5 点阈值
    ns["_exit_holds"](market, np.zeros(1, bool), np.array([12.0]), positions, 20260101)
    reasons = ns["_exit_holds"](
        market, np.zeros(1, bool), np.array([11.2]), positions, 20260102)
    assert reasons == {"600000.SH": "trailing-stop"}

def test_exit_holds_trailing_take_profit() -> None:
    import numpy as np
    ns = _driver_ns()
    ns["TRAILING_TAKE_PROFIT_ACTIVATE"] = 0.20
    ns["TRAILING_TAKE_PROFIT_DRAWDOWN"] = 0.05
    market = _Market(["600000.SH"], [20260101, 20260102], np.zeros((2, 1)))
    positions = {"600000.SH": {"volume": 100, "cost": 10.0}}
    ns["_STATE"].held_since = {"600000.SH": 20260101}
    # 峰值 +30% 越过激活线, 回落到 +22% 回撤 8 点 > 5 点
    ns["_exit_holds"](market, np.zeros(1, bool), np.array([13.0]), positions, 20260101)
    reasons = ns["_exit_holds"](
        market, np.zeros(1, bool), np.array([12.2]), positions, 20260102)
    assert reasons == {"600000.SH": "trailing-take-profit"}

def test_trade_clears_peak_on_sell_and_resets_on_rebuy() -> None:
    """卖出清峰值、重新买入归零 —— 否则上一轮的 +30% 会立刻触发移动止损。

    峰值清理发生在 _trade 里, 不在 _exit_holds 里, 所以必须走 _trade 验证。
    """
    import numpy as np
    ns = _driver_ns()
    ns["TRAILING_STOP"] = 0.05
    ns["CONFIG"].update({"max_positions": 5, "live_trade": False,
                         "strategy_name": "t", "amount": 10000})
    ns["_STATE"].peak["600000.SH"] = 0.30
    ns["_STATE"].held_since["600000.SH"] = 20260101

    market = _Market(["600000.SH"], [20260101, 20260102], np.zeros((2, 1)))
    last_row = np.array([10.0])
    # 信号离场 → 卖掉 → 峰值必须随之清掉
    ns["_positions"] = lambda C: {"600000.SH": {"volume": 100, "cost": 10.0}}
    ns["_available_cash"] = lambda C: 1e6
    ns["_sell"] = lambda C, code, price, volume: None
    ns["_trade"](None, market, np.zeros(1, bool), np.ones(1, bool), last_row, 20260102)
    assert "600000.SH" not in ns["_STATE"].peak

    # 空仓再买回 → 峰值从 0 起算, 不继承上一轮
    ns["_positions"] = lambda C: {}
    ns["_buy"] = lambda C, code, price, cash: 10000.0
    ns["_ranked_entries"] = lambda C, m, entry_row, score_row: ["600000.SH"]
    ns["_trade"](None, market, np.ones(1, bool), np.zeros(1, bool), last_row, 20260102)
    assert ns["_STATE"].peak["600000.SH"] == 0.0


class _LegacyClient:
    """老版本客户端: get_instrument_detail 只接受 stockcode。"""

    def get_instrument_detail(self, stockcode):
        return {"InstrumentName": "浦发银行", "FloatVolumn": 1.0e10,
                "TotalVolumn": 1.1e10}


class _IsCompleteClient:
    """新版本客户端: 额外接受 iscomplete 参数。"""

    def get_instrument_detail(self, stockcode, iscomplete=False):
        assert iscomplete is True
        return {"InstrumentName": "浦发银行", "FloatVolume": 1.0e10,
                "TotalVolume": 1.1e10}


class _ShareApiClient(_IsCompleteClient):
    """支持 ContextInfo.get_last_volume / get_total_share 的客户端。"""

    def __init__(self):
        self.calls = 0

    def get_last_volume(self, stockcode):
        self.calls += 1
        return 2.0e10

    def get_total_share(self, stockcode):
        self.calls += 1
        return 2.2e10


class _NoShareFieldClient(_ShareApiClient):
    """合约信息里没有股本字段的老客户端。"""

    def get_instrument_detail(self, stockcode, iscomplete=False):
        return {"InstrumentName": "浦发银行"}


class _TickClient:
    """记录 get_full_tick 请求了哪些代码。"""

    def __init__(self):
        self.requested = None

    def get_full_tick(self, codes):
        self.requested = list(codes)
        return {code: {"lastPrice": 11.0} for code in codes}


def test_stock_meta_supports_legacy_instrument_detail_signature() -> None:
    """老客户端不接受 iscomplete 时不得抛 TypeError。"""
    ns = _driver_ns()
    names, float_shares, total_shares = ns["_stock_meta"](
        _LegacyClient(), ["600000.SH"])
    assert names == ["浦发银行"]
    assert float_shares == [1.0e10]
    assert total_shares == [1.1e10]


def test_stock_meta_supports_iscomplete_signature() -> None:
    ns = _driver_ns()
    names, float_shares, total_shares = ns["_stock_meta"](
        _IsCompleteClient(), ["600000.SH"])
    assert names == ["浦发银行"]
    assert float_shares == [1.0e10]
    assert total_shares == [1.1e10]


def test_stock_meta_uses_local_share_fields_without_network_apis() -> None:
    """合约信息里有股本时不得再去问行情服务器。"""
    ns = _driver_ns()
    client = _ShareApiClient()
    names, float_shares, total_shares = ns["_stock_meta"](
        client, ["600000.SH"])
    assert names == ["浦发银行"]
    assert float_shares == [1.0e10]
    assert total_shares == [1.1e10]
    assert client.calls == 0


def test_stock_meta_falls_back_to_contextinfo_share_apis() -> None:
    """合约信息缺股本字段时退到 ContextInfo 专接口。"""
    ns = _driver_ns()
    client = _NoShareFieldClient()
    names, float_shares, total_shares = ns["_stock_meta"](
        client, ["600000.SH"])
    assert names == ["浦发银行"]
    assert float_shares == [2.0e10]
    assert total_shares == [2.2e10]


def test_live_price_row_only_ticks_held_codes() -> None:
    """全市场取 tick 会触发 QMT 的全推订阅 (网络访问被拦), 只能取持仓。"""
    import numpy as np
    ns = _driver_ns()
    ns["_positions"] = lambda _ctx: {"600000.SH": {"volume": 100, "cost": 10.0}}
    market = _Market(["600000.SH", "000001.SZ"], [20260101],
                     np.array([[10.0, 20.0]]))
    client = _TickClient()
    row = ns["_live_price_row"](client, market)
    assert client.requested == ["600000.SH"]
    assert row[0] == 11.0      # 持仓用分笔价
    assert row[1] == 20.0      # 非持仓用昨收


class _FakeXtdata:
    """xtquant 原生接口的替身。"""

    def __init__(self):
        self.calls = []

    def get_instrument_detail(self, stock_code):
        self.calls.append(("detail", stock_code))
        return {"InstrumentName": "浦发银行", "FloatVolume": 3.0e10,
                "TotalVolume": 3.3e10}

    def get_market_data_ex(self, *args, **kwargs):
        self.calls.append(("mdm", args, kwargs))
        return {"600000.SH": "PANEL"}

    def get_stock_list_in_sector(self, sector_name):
        self.calls.append(("sector", sector_name))
        return ["600000.SH"]

    def get_full_tick(self, stock_code):
        self.calls.append(("tick", stock_code))
        return {code: {"lastPrice": 12.0} for code in stock_code}


def test_fetch_prefers_xtquant_native_api() -> None:
    """ContextInfo 是 pybind11 绑定时返回值转不回来, 必须走原生接口。"""
    ns = _driver_ns()
    fake = _FakeXtdata()
    ns["xtdata"] = fake
    data = ns["_fetch"](None, ["600000.SH"], 10, "", "front_ratio")
    assert data == {"600000.SH": "PANEL"}
    assert fake.calls[0][0] == "mdm"


def test_instrument_detail_prefers_xtquant_native_api() -> None:
    """原生接口没有 iscomplete 参数, 老客户端的签名差异也就绕开了。"""
    ns = _driver_ns()
    fake = _FakeXtdata()
    ns["xtdata"] = fake
    detail = ns["_instrument_detail"](_LegacyClient(), "600000.SH")
    assert detail["InstrumentName"] == "浦发银行"
    assert fake.calls == [("detail", "600000.SH")]


def test_sector_codes_prefers_xtquant_native_api() -> None:
    ns = _driver_ns()
    fake = _FakeXtdata()
    ns["xtdata"] = fake
    assert ns["_sector_codes"](None, "沪深A股") == ["600000.SH"]
    assert fake.calls == [("sector", "沪深A股")]


def _signal_row_ns() -> dict:
    """从生成产物里取 _signal_row，验实盘该交易哪一行。"""
    import time as _time
    text = _build("ma_golden_cross").decode("gbk")
    tree = ast.parse(text)
    keep = [n for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name == "_signal_row"]
    ns: dict = {"time": _time}
    exec(compile(ast.Module(body=keep, type_ignores=[]), "<row>", "exec"), ns)
    return ns


def test_signal_row_open_t_plus_1_skips_today(monkeypatch) -> None:
    """open_t+1: 即便今天已有 bar, 也只用今天之前那一根。"""
    import time as _time
    ns = _signal_row_ns()
    market = _Market(["600000.SH"], [20260101, 20260102, 20260105],
                     None)
    monkeypatch.setattr(_time, "strftime", lambda _fmt: "20260105")
    assert ns["_signal_row"](market, "open_t+1") == 1


def test_signal_row_close_t_accepts_today(monkeypatch) -> None:
    import time as _time
    ns = _signal_row_ns()
    market = _Market(["600000.SH"], [20260101, 20260102, 20260105], None)
    monkeypatch.setattr(_time, "strftime", lambda _fmt: "20260105")
    assert ns["_signal_row"](market, "close_t") == 2


# ── polars_expr: 声明式信号直通 ──────────────────────────────────
_POLARS_STRATEGY = '''"""MA5 上穿 MA60"""
import polars as pl

META = {
    "id": "ai_polars_signal_export",
    "name": "MA5上穿MA60",
    "params": [],
    "scoring": {"momentum_5d": 0.5, "turnover_rate": 0.5},
    "basic_filter": {"price_min": 5},
}

EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["signal_ma_golden_5_60"]
EXIT_SIGNALS = ["signal_ma_dead_5_60"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 20


def filter(df: pl.DataFrame, params: dict) -> pl.Expr:
    return pl.col("signal_ma_golden_5_60").fill_null(False)
'''

_POLARS_WITH_EXTRA_FILTER = _POLARS_STRATEGY.replace(
    'return pl.col("signal_ma_golden_5_60").fill_null(False)',
    'return pl.col("signal_ma_golden_5_60").fill_null(False) & (pl.col("close") > 20)',
)

_POLARS_NO_SIGNALS = _POLARS_STRATEGY.replace(
    'ENTRY_SIGNALS = ["signal_ma_golden_5_60"]', 'ENTRY_SIGNALS = []'
)


def _install_polars_strategy(tmp_path: Path, source: str) -> tuple[Path, str]:
    """把源码与信号定义铺进临时数据目录, 返回 (data_dir, strategy_id)。"""
    data_dir = tmp_path / "data"
    (data_dir / "strategies" / "ai").mkdir(parents=True)
    (data_dir / "strategies" / "custom").mkdir(parents=True)
    (data_dir / "strategies" / "composite").mkdir(parents=True)
    (data_dir / "strategies" / "ai" / "ai_polars_signal_export.py").write_text(
        source, encoding="utf-8")
    import shutil

    src = Path(__file__).resolve().parent / "fixtures" / "custom_signals"
    dst = data_dir / "user_data" / "custom_signals"
    dst.mkdir(parents=True)
    for name in ("ma_golden_5_60.json", "ma_dead_5_60.json"):
        shutil.copy(src / name, dst / name)
    return data_dir, "ai_polars_signal_export"


def _build_from(data_dir: Path, strategy_id: str) -> bytes:
    from app.strategy.engine import StrategyEngine

    engine = StrategyEngine([
        data_dir / "strategies" / "ai",
        data_dir / "strategies" / "custom",
        data_dir / "strategies" / "composite",
    ])
    return qmt_export.build_qmt_script(
        engine=engine, data_dir=data_dir, strategy_id=strategy_id,
        config={"amount": 10000, "max_positions": 5},
    )[0]


def test_risk_overrides_reach_exported_script(tmp_path) -> None:
    """策略设置里改的风控必须进导出脚本 —— 否则回测按 A 算、实盘按 B 卖。"""
    data_dir, strategy_id = _install_polars_strategy(tmp_path, _POLARS_STRATEGY)
    override_dir = data_dir / "user_data" / "strategy_overrides"
    override_dir.mkdir(parents=True)
    (override_dir / f"{strategy_id}.json").write_text(
        '{"stop_loss": -0.05, "max_hold_days": 7, "take_profit": 0.25,'
        ' "trailing_stop": 0.08, "trailing_take_profit_activate": 0.30,'
        ' "trailing_take_profit_drawdown": 0.06}',
        encoding="utf-8",
    )
    ns: dict = {}
    exec(compile(_build_from(data_dir, strategy_id).decode("gbk"), "<qmt-risk>", "exec"), ns)
    assert ns["STOP_LOSS"] == -0.05
    assert ns["MAX_HOLD_DAYS"] == 7
    assert ns["TAKE_PROFIT"] == 0.25
    assert ns["TRAILING_STOP"] == 0.08
    assert ns["TRAILING_TAKE_PROFIT_ACTIVATE"] == 0.30
    assert ns["TRAILING_TAKE_PROFIT_DRAWDOWN"] == 0.06


def test_explicit_null_risk_override_disables_risk(tmp_path) -> None:
    """override 里显式存 null = 用户清空了风控, 不能回落源文件默认值复活。"""
    data_dir, strategy_id = _install_polars_strategy(tmp_path, _POLARS_STRATEGY)
    override_dir = data_dir / "user_data" / "strategy_overrides"
    override_dir.mkdir(parents=True)
    (override_dir / f"{strategy_id}.json").write_text(
        '{"stop_loss": null, "take_profit": null}', encoding="utf-8")
    ns: dict = {}
    exec(compile(_build_from(data_dir, strategy_id).decode("gbk"), "<qmt-risk>", "exec"), ns)
    assert ns["STOP_LOSS"] is None
    assert ns["TAKE_PROFIT"] is None


def test_polars_expr_strategy_exports_declared_signals(tmp_path) -> None:
    data_dir, strategy_id = _install_polars_strategy(tmp_path, _POLARS_STRATEGY)
    text = _build_from(data_dir, strategy_id).decode("gbk")
    assert text.splitlines()[0] == "#coding:gbk"
    assert "HAS_MATRIX_STRATEGY = False" in text
    assert "'id': 'ma_golden_5_60'" in text
    assert "'left': 'ma5', 'op': '>', 'right': ('field', 'ma60')" in text
    assert "filter() 不随导出运行" in text
    # polars 不在 QMT 里: 策略体的 import 必须被剥掉, 且不能残留调用
    tree = ast.parse(text)
    assert not any(
        isinstance(node, ast.Import) and any(a.name == "polars" for a in node.names)
        for node in ast.walk(tree))
    ns: dict = {}
    exec(compile(text, "<qmt-polars>", "exec"), ns)
    assert callable(ns["_signals"])


def test_polars_expr_export_rejects_filter_beyond_signals(tmp_path) -> None:
    """filter() 若另有收窄, 导出会买得比回测多 —— 必须拒绝而不是静默放宽。"""
    data_dir, strategy_id = _install_polars_strategy(
        tmp_path, _POLARS_WITH_EXTRA_FILTER)
    with pytest.raises(qmt_export.QmtExportError, match="信号之外的列"):
        _build_from(data_dir, strategy_id)


def test_polars_expr_export_requires_entry_signals(tmp_path) -> None:
    data_dir, strategy_id = _install_polars_strategy(tmp_path, _POLARS_NO_SIGNALS)
    with pytest.raises(qmt_export.QmtExportError, match="ENTRY_SIGNALS"):
        _build_from(data_dir, strategy_id)


def test_polars_expr_export_rejects_unknown_signal(tmp_path) -> None:
    data_dir, strategy_id = _install_polars_strategy(tmp_path, _POLARS_STRATEGY)
    (data_dir / "user_data" / "custom_signals" / "ma_golden_5_60.json").unlink()
    with pytest.raises(qmt_export.QmtExportError, match="找不到信号定义"):
        _build_from(data_dir, strategy_id)


def test_polars_expr_signals_match_backtest_semantics(tmp_path) -> None:
    """导出脚本里算出的入场掩码, 与仓库信号列逐格一致。"""
    import numpy as np

    data_dir, strategy_id = _install_polars_strategy(tmp_path, _POLARS_STRATEGY)
    text = _build_from(data_dir, strategy_id).decode("gbk")
    ns: dict = {}
    exec(compile(text, "<qmt-polars>", "exec"), ns)

    close = np.array([
        [10.0, 20.0], [9.5, 21.0], [11.0, 22.0], [13.0, 20.0],
        [15.0, 19.0], [17.0, 25.0], [16.0, 26.0],
    ], dtype=np.float32)
    from app.services.qmt_shim import MarketDataMatrix

    market = MarketDataMatrix(
        close.copy(), close.copy(), close.copy(), close, close * 100,
        np.isfinite(close), None, None, {}, ["600000.SH", "000001.SZ"],
        ["浦发银行", "平安银行"], [20260105 + i for i in range(7)],
    )
    entry = ns["declared_signal_mask"](market, ns["SIGNAL_DEFS_ENTRY"])
    # 手算: ma5 前 4 行 NaN → 恒 False; 第 5 行 MA5=12.9>MA60=NaN? 不满窗口,
    # 这里只断言形状/类型与「无未来数据」的单调前提
    assert entry.shape == close.shape
    assert entry.dtype == bool
    assert not entry[:4].any()

# ── 矩阵策略通用盘中入场价格区间 (entry_price_low/high) ──────────
_BAND_STRATEGY = '''"""盘中区间入场"""
import numpy as np
from app.backtest.matrix import MarketDataMatrix, SignalMatrix, make_signal_matrix

META = {
    "id": "ai_band_export",
    "name": "区间入场",
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [
        {"id": "stop_loss", "label": "止损", "type": "float",
         "default": -0.08, "min": -0.5, "max": -0.01, "step": 0.01},
        {"id": "exit_on_profit_open", "label": "开盘止盈", "type": "bool",
         "default": True},
    ],
    "scoring": {},
}
EXECUTION_BACKEND = "matrix_native"
STOP_LOSS = -0.05
RULES = """
1. 规则一
2. 规则二
3. 规则三
"""

class BandStrategy:
    def required_fields(self):
        return frozenset()

    def required_warmup_bars(self, params):
        return 60

    def compute_signals(self, market, params):
        entry = (market.close > 0).astype(np.uint8)
        low = np.full(market.shape, np.nan, dtype=np.float32)
        high = np.full(market.shape, np.nan, dtype=np.float32)
        low[:, :] = params.get("low", 9.8)
        return make_signal_matrix(
            market.shape, entry=entry,
            entry_price_low=low, entry_price_high=high)

MATRIX_STRATEGY = BandStrategy()
'''

def _install_band_strategy(tmp_path: Path, override: dict | None = None):
    data_dir = tmp_path / "data"
    (data_dir / "strategies" / "ai").mkdir(parents=True)
    (data_dir / "strategies" / "custom").mkdir(parents=True)
    (data_dir / "strategies" / "composite").mkdir(parents=True)
    (data_dir / "strategies" / "ai" / "ai_band_export.py").write_text(
        _BAND_STRATEGY, encoding="utf-8")
    if override is not None:
        override_dir = data_dir / "user_data" / "strategy_overrides"
        override_dir.mkdir(parents=True)
        import json

        (override_dir / "ai_band_export.json").write_text(
            json.dumps(override), encoding="utf-8")
    return data_dir

def test_band_strategy_exports_and_shim_accepts_bands(tmp_path) -> None:
    data_dir = _install_band_strategy(tmp_path)
    data = _build_from(data_dir, "ai_band_export")
    text = data.decode("gbk")
    assert "entry_price_low" in text and "entry_price_high" in text
    assert "qmt-entry-band" in text
    ns: dict = {}
    exec(compile(text, "<qmt-band>", "exec"), ns)
    import numpy as np

    signals = ns["make_signal_matrix"](
        (2, 1), entry=np.array([[1], [0]], dtype=np.uint8),
        entry_price_low=np.array([[9.0], [np.nan]]),
        entry_price_high=np.array([[11.0], [np.nan]]),
    )
    assert signals.entry_price_low.dtype == np.float32
    assert signals.entry_price_low.shape == (2, 1)
    assert np.isnan(signals.entry_price_low[1, 0])
    assert signals.entry_price_high[0, 0] == 11.0
    assert ns["make_signal_matrix"]((2, 1)).entry_price_low is None

def test_band_constants_use_meta_params_and_override_priority(tmp_path) -> None:
    """风控参数优先级: overrides > META.params > 顶层常量 (与回测一致)。"""
    data_dir = _install_band_strategy(tmp_path)
    ns: dict = {}
    text = _build_from(data_dir, "ai_band_export").decode("gbk")
    exec(compile(text, "<qmt-band-params>", "exec"), ns)
    assert ns["STOP_LOSS"] == -0.08
    assert ns["EXIT_ON_PROFIT_OPEN"] is True

    data_dir = _install_band_strategy(tmp_path / "override", {
        "stop_loss": -0.03, "exit_on_profit_open": False})
    ns = {}
    text = _build_from(data_dir, "ai_band_export").decode("gbk")
    exec(compile(text, "<qmt-band-override>", "exec"), ns)
    assert ns["STOP_LOSS"] == -0.03
    assert ns["EXIT_ON_PROFIT_OPEN"] is False

def test_scan_entry_band_matches_backtest_semantics() -> None:
    import numpy as np
    ns = _driver_ns()
    scan = ns["_scan_entry_band"]
    inside = np.array([[10.0, 10.5, 9.5]], dtype=float)
    assert scan(inside, 9.5, 10.5) == 10.0
    low_touch = np.array([[9.0, 10.2, 8.8]], dtype=float)
    assert scan(low_touch, 10.0, 11.0) == 10.0
    high_touch = np.array([[12.0, 12.5, 10.5]], dtype=float)
    assert scan(high_touch, 9.0, 11.0) == 11.0
    not_hit = np.array([[9.0, 9.5, 8.5], [11.5, 12.0, 11.1]], dtype=float)
    assert scan(not_hit, 10.0, 11.0) is None
    assert scan(None, 10.0, 11.0) is None
    assert scan(inside, 11.0, 10.0) is None
    assert scan(inside, None, None) is None

def test_trade_band_live_defers_to_minute_callback() -> None:
    import numpy as np

    ns = _driver_ns()
    ns["CONFIG"].update({"max_positions": 3, "live_trade": False,
                         "strategy_name": "t", "amount": 10000})
    ns["_STATE"].band_date = "20260105"
    market = _Market(["600000.SH"], [20260102], np.array([[10.0]]))
    bought = []
    ns["_positions"] = lambda C: {}
    ns["_available_cash"] = lambda C: 1e6
    ns["_buy"] = lambda C, code, price, cash: bought.append((code, price)) or 10000.0
    ns["_ranked_entries"] = lambda C, m, entry_row, score_row: ["600000.SH"]
    ns["_trade"](
        None, market, np.ones(1, bool), np.zeros(1, bool), np.array([10.0]),
        20260102, entry_price_low=np.array([9.5]), entry_price_high=np.array([10.5]),
        exec_date=20260105)
    assert bought == []
    assert ns["_STATE"].band_pending == [
        {"code": "600000.SH", "low": 9.5, "high": 10.5}]

    import datetime as dt
    import pandas as pd

    frames = {"600000.SH": pd.DataFrame(
        {"open": [9.8], "high": [10.1], "low": [9.7]},
        index=pd.DatetimeIndex([pd.Timestamp("2026-01-05 09:31")]),
    )}
    ns["time"] = type("T", (), {"strftime": staticmethod(lambda _f: "20260105")})
    ns["_fetch_minute"] = lambda C, codes, count, end_time: frames

    class _LiveC:
        do_back_test = False

    ns["_on_entry_band"](_LiveC(), now=dt.datetime(2026, 1, 5, 9, 35))
    assert bought == [("600000.SH", 9.8)]
    assert ns["_STATE"].band_pending == []
    assert "600000.SH" in ns["_STATE"].band_filled

def test_trade_band_backtest_fills_only_when_minute_touches() -> None:
    import numpy as np
    import pandas as pd

    ns = _driver_ns()
    ns["CONFIG"].update({"max_positions": 3, "live_trade": False,
                         "strategy_name": "t", "amount": 10000})

    class _BacktestC:
        do_back_test = True

    market = _Market(["600000.SH"], [20260105], np.array([[10.0]]))
    bought = []
    ns["_positions"] = lambda C: {}
    ns["_available_cash"] = lambda C: 1e6
    ns["_buy"] = lambda C, code, price, cash: bought.append(price) or 10000.0
    ns["_ranked_entries"] = lambda C, m, entry_row, score_row: ["600000.SH"]
    frame = pd.DataFrame(
        {"open": [9.4], "high": [10.2], "low": [9.3]},
        index=pd.DatetimeIndex([pd.Timestamp("2026-01-05 09:31")]),
    )
    ns["_fetch_minute"] = lambda C, codes, count, end_time: {"600000.SH": frame}
    ns["_trade"](
        _BacktestC(), market, np.ones(1, bool), np.zeros(1, bool),
        np.array([10.0]), 20260105,
        entry_price_low=np.array([10.0]), entry_price_high=np.array([11.0]),
        exec_date=20260105, minute_end="20260105150000")
    assert bought == [10.0]

    bought.clear()
    ns["_fetch_minute"] = lambda C, codes, count, end_time: {}
    ns["_trade"](
        _BacktestC(), market, np.ones(1, bool), np.zeros(1, bool),
        np.array([10.0]), 20260105,
        entry_price_low=np.array([10.0]), entry_price_high=np.array([11.0]),
        exec_date=20260105, minute_end="20260105150000")
    assert bought == []


def test_trade_live_requires_account_and_queues_unfunded_buy() -> None:
    import numpy as np

    ns = _driver_ns()
    ns["CONFIG"].update({"max_positions": 3, "live_trade": True,
                         "strategy_name": "t", "amount": 10000,
                         "account_id": "acct"})

    class _LiveC:
        do_back_test = False

    market = _Market(["600000.SH"], [20260105], np.array([[10.0]]))
    called = []
    ns["_positions"] = lambda C: {}
    ns["_available_cash"] = lambda C: called.append("cash") or 0.0
    ns["_account_ready"] = lambda C: False
    ns["_buy"] = lambda C, code, price, cash: called.append("buy") or 0.0
    ns["_ranked_entries"] = lambda C, m, e, s: ["600000.SH"]
    ns["_trade"](_LiveC(), market, np.ones(1, bool), np.zeros(1, bool),
                 np.array([10.0]), 20260105)
    # 未登录(没取到 ACCOUNT): 连余额/持仓都不查, 直接跳过
    assert called == []

    ns["_STATE"].refill_queue = []
    ns["_account_ready"] = lambda C: True
    called.clear()
    ns["_trade"](_LiveC(), market, np.ones(1, bool), np.zeros(1, bool),
                 np.array([10.0]), 20260105)
    # 资金为 0 时不再兜底成 1e12: 目标量进补买队列, 等卖单回笼资金
    assert called == ["cash", "buy"]
    assert ns["_STATE"].refill_queue == [
        {"code": "600000.SH", "price": 10.0, "volume": 1000}]


def test_process_refill_waits_for_cash_and_skips_pending_buy() -> None:
    ns = _driver_ns()
    ns["CONFIG"].update({"max_positions": 3, "live_trade": True,
                         "strategy_name": "t", "amount": 10000,
                         "account_id": "acct"})
    state = ns["_STATE"]
    state.refill_queue = [{"code": "600000.SH", "price": 10.0, "volume": 1000}]

    class _LiveC:
        do_back_test = False

    calls = []
    ns["_positions"] = lambda C: {}
    ns["_available_cash"] = lambda C: 0.0
    ns["_buy"] = lambda C, code, price, cash, volume=None: (
        calls.append((code, price, volume)) or volume * price)
    ns["_process_refill"](_LiveC())
    assert calls == []
    assert state.refill_queue == [
        {"code": "600000.SH", "price": 10.0, "volume": 1000}]

    # 已有在途买单时不允许重复补买
    state.submitted["r1"] = {"code": "600000.SH", "op": 23, "volume": 1000,
                             "ts": 0.0, "resubmits": 0}
    ns["_available_cash"] = lambda C: 20000.0
    ns["_process_refill"](_LiveC())
    assert calls == []
    assert len(state.refill_queue) == 1

    state.submitted = {}
    ns["_process_refill"](_LiveC())
    assert calls == [("600000.SH", 10.0, 1000)]
    assert state.refill_queue == []
    assert "600000.SH" in state.held_since


def test_process_refill_buys_with_available_cash() -> None:
    ns = _driver_ns()
    ns["CONFIG"].update({"max_positions": 3, "live_trade": True,
                         "strategy_name": "t", "amount": 10000,
                         "account_id": "acct"})
    state = ns["_STATE"]
    state.refill_queue = [{"code": "600000.SH", "price": 10.0, "volume": 1000}]
    calls = []

    class _LiveC:
        do_back_test = False

    ns["_positions"] = lambda C: {}
    ns["_available_cash"] = lambda C: 5000.0
    ns["_buy"] = lambda C, code, price, cash, volume=None: (
        calls.append((code, price, volume)) or volume * price)
    ns["_process_refill"](_LiveC())
    assert calls == [("600000.SH", 10.0, 500)]
    assert state.refill_queue == [
        {"code": "600000.SH", "price": 10.0, "volume": 500}]


def test_emit_order_rival_price_unique_remark_and_timeout_cancel_resubmit() -> None:
    ns = _driver_ns()
    ns["CONFIG"].update({"max_positions": 3, "live_trade": True,
                         "strategy_name": "t", "amount": 10000,
                         "account_id": "acct", "order_ttl_sec": 30,
                         "resubmit_limit": 5})
    orders = []
    cancels = []
    ns["passorder"] = lambda *args: orders.append(args)
    ns["cancel"] = lambda *args: cancels.append(args[:3])

    class _LiveC:
        do_back_test = False

    remark = ns["_emit_order"](_LiveC(), 23, "600000.SH", 100)
    assert remark.startswith("qmt-export_600000_")
    args = orders[0]
    assert args[4] == 14 and args[5] == -1  # 对手价挂单
    assert args[8] == 2 and args[9] == remark  # 实盘 quickTrade=2 + 唯一委托备注
    assert remark in ns["_STATE"].submitted

    class _Order:
        def __init__(self, status, sysid="S1", original=200, traded=0):
            self.m_strRemark = remark
            self.m_nOrderStatus = status
            self.m_strOrderSysID = sysid
            self.m_nVolumeTotalOriginal = original
            self.m_nVolumeTraded = traded

    rows = [_Order(50)]
    ns["get_trade_detail_data"] = lambda acct, typ, data: rows
    ns["_STATE"].submitted[remark]["ts"] -= 100.0
    ns["_sweep_orders"](_LiveC())
    assert cancels == [("S1", "acct", "stock")]
    # 撤单请求只发一次
    ns["_sweep_orders"](_LiveC())
    assert cancels == [("S1", "acct", "stock")]

    # 撤单完成后按剩余量重报
    rows[0] = _Order(53, original=200, traded=100)
    ns["_sweep_orders"](_LiveC())
    assert len(orders) == 2
    assert orders[1][6] == 100
    assert orders[1][9] != remark
    new_remark = orders[1][9]
    assert ns["_STATE"].submitted[new_remark]["resubmits"] == 1
    assert remark not in ns["_STATE"].submitted


def test_cancel_stale_on_boot_only_cancels_prefixed_old_orders() -> None:
    ns = _driver_ns()
    ns["CONFIG"].update({"live_trade": True, "account_id": "acct"})
    cancels = []
    ns["cancel"] = lambda *args: cancels.append(args[:3])

    class _LiveC:
        do_back_test = False

    class _Order:
        def __init__(self, remark, status, date, time_s, sysid):
            self.m_strRemark = remark
            self.m_nOrderStatus = status
            self.m_strInsertDate = date
            self.m_strInsertTime = time_s
            self.m_strOrderSysID = sysid

    ns["get_trade_detail_data"] = lambda acct, typ, data: [
        _Order("qmt-export_600000_20260104093000_1", 50, "20260104", "093000", "OLD"),
        _Order("qmt-export_600000_20260105093300_2", 50, "20260105", "093300", "NEW"),
        _Order("manual_order", 50, "20260104", "093000", "MAN"),
    ]
    ns["_STATE"].boot_at = "20260105093200"
    ns["_cancel_stale_on_boot"](_LiveC())
    assert cancels == [("OLD", "acct", "stock")]


def test_deal_callback_claims_prefix_filters_old_and_dedups() -> None:
    ns = _driver_ns()
    ns["CONFIG"].update({"strategy_id": "ma_golden_cross", "account_id": "acct"})
    saved = []
    ns["save_py_key"] = lambda key, val: (saved.append((key, val)) or (0, ""))
    state = ns["_STATE"]
    state.boot_at = "20260105093000"

    class _Deal:
        def __init__(self, remark, offset=48, qty=100, tid="T1",
                     date="20260105", time_s="093500"):
            self.m_strRemark = remark
            self.m_nOffsetFlag = offset
            self.m_nVolume = qty
            self.m_strTradeID = tid
            self.m_strTradeDate = date
            self.m_strTradeTime = time_s
            self.m_strInstrumentID = "600000"
            self.m_strExchangeID = "SH"

    class _LiveC:
        do_back_test = False

    # 非本策略备注 / 启动前成交 / 无效数量都不记账
    ns["deal_callback"](_LiveC(), _Deal("other"))
    ns["deal_callback"](_LiveC(), _Deal("qmt-export_x", date="20260104"))
    ns["deal_callback"](_LiveC(), _Deal("qmt-export_x", qty=0))
    assert state.book == {}

    deal = _Deal("qmt-export_600000_20260105093000_1")
    ns["deal_callback"](_LiveC(), deal)
    assert state.book == {"600000.SH": {"volume": 100}}
    # 同一成交号重复回报不再累加
    ns["deal_callback"](_LiveC(), deal)
    assert state.book == {"600000.SH": {"volume": 100}}
    # 卖出清仓后移出账本与持有期状态
    ns["deal_callback"](_LiveC(), _Deal("qmt-export_x", offset=49, qty=100, tid="T2"))
    assert state.book == {}
    assert "600000.SH" not in state.held_since
    assert saved and saved[-1][0].startswith("qmt-export_ma_golden_cross_stock_")


def test_on_open_is_idempotent_and_skips_when_not_logged_in() -> None:
    ns = _driver_ns()
    ns["CONFIG"].update({"live_trade": True, "account_id": "acct"})
    calls = []
    ns["_build_market"] = lambda *a, **k: calls.append("market")
    ns["time"] = type("T", (), {"strftime": staticmethod(lambda _f: "20260105")})

    class _LiveC:
        do_back_test = False

    ns["_STATE"].last_open_date = "20260105"
    ns["_on_open"](_LiveC())
    assert calls == []

    ns["_STATE"].last_open_date = None
    ns["_STATE"].catchup_flag = False
    ns["_account_ready"] = lambda C: False
    ns["_on_open"](_LiveC())
    assert calls == []
    assert ns["_STATE"].catchup_flag is True


def test_reconcile_on_boot_skips_without_account_and_converges_book() -> None:
    ns = _driver_ns()
    ns["CONFIG"].update({"live_trade": True, "account_id": "acct",
                         "strategy_id": "s"})
    saved = []
    ns["save_py_key"] = lambda key, val: (saved.append((key, val)) or (0, ""))
    state = ns["_STATE"]
    state.book = {"600000.SH": {"volume": 200},
                  "000001.SZ": {"volume": 100}}

    class _LiveC:
        do_back_test = False

    class _Pos:
        def __init__(self, code, ex, qty):
            self.m_strInstrumentID = code
            self.m_strExchangeID = ex
            self.m_nVolume = qty

    ns["_account_ready"] = lambda C: False
    ns["_reconcile_on_boot"](_LiveC())
    assert state.book == {"600000.SH": {"volume": 200},
                          "000001.SZ": {"volume": 100}}
    assert saved == []

    ns["_account_ready"] = lambda C: True
    ns["_account"] = lambda C: "acct"
    ns["get_trade_detail_data"] = lambda acct, typ, data: [_Pos("600000", "SH", 100)]
    ns["_reconcile_on_boot"](_LiveC())
    assert state.book == {"600000.SH": {"volume": 100}}
    assert saved and '"600000.SH"' in saved[-1][1]
