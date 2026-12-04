"""lite 档路由白名单契约 — 裁多了页面会报错, 裁少了分发包变大。

lite 只保留策略 / 回测 / QMT 导出 / 模拟盘四块能力 (见 docs/lite-build-plan.md)。
白名单里的每一项都是回测页或模拟盘页实际调用过的接口 —— 不是猜的：

- StrategyBacktest.tsx 挂载即发 watchlist / position-policies / factor-columns /
  factor-library / instrument-search 五个请求, 且没有 enabled 守卫
- paper/Page.tsx 用 screener-strategies 列策略、backtest-candidates 取候选

本测试同时锁住两个方向: 白名单内的接口必须在 lite 下存在, 白名单外的必须消失。
前者防止「以为裁掉了但页面还在调」, 后者防止「忘了裁剪」。
"""
from __future__ import annotations

import importlib

import pytest

from app.config import settings


def _lite_paths(monkeypatch) -> set[str]:
    """以 lite 档重新导入 app.main, 返回路由路径集合。"""
    monkeypatch.setattr(settings, "profile", "lite")
    import app.main as main_mod

    importlib.reload(main_mod)
    paths = {route.path for route in main_mod.app.routes}
    monkeypatch.setattr(settings, "profile", "full")
    importlib.reload(main_mod)
    return paths


# 回测页 + 模拟盘页的实际依赖 (含 QMT 导出)。
_LITE_REQUIRED = [
    "/api/strategies",
    "/api/strategies/{strategy_id}/qmt",
    "/api/backtest/strategy/run",
    "/api/backtest/position-policies",
    "/api/backtest/factor/columns",
    "/api/factors",
    "/api/screener/strategies",
    "/api/watchlist",
    "/api/kline/instruments/search",
    "/api/paper/overview",
    "/api/paper/orders",
    "/api/custom-signals/options",
    "/api/definitions",
    "/api/settings",
    "/api/auth/status",
    "/health",
    # 数据页「按数据集补齐」: lite 因子库保留了「财务」组 7 个因子
    # (pb_latest / roe_latest …), 它们读 data/financials/*.parquet。
    # 没有这个 router, 财务明细只能显示「未同步」而无法补齐。
    "/api/financials/status",
    "/api/financials/sync/{table}",
    # 模拟盘「绑定策略自动跟单」—— lite 唯一保留的扩展 (paper_execution)
    "/api/custom/paper-execution/bindings",
    "/api/custom/paper-execution/binding",
    "/api/custom/paper-execution/state",
    "/api/custom/paper-execution/preview",
    "/api/custom/paper-execution/enabled",
]

# 四块能力之外的东西, lite 下必须不存在。
_LITE_FORBIDDEN = [
    "/api/analysis",
    "/api/mining",
    "/api/regime",
    "/api/indices",
    "/api/monitor-rules",
    "/api/lots",
    "/api/news",
    "/api/rps",
    "/api/sector-rotation",
    "/api/intraday",
    "/api/abnormal",
    "/api/etf",
    "/api/stock-analysis",
    "/api/market-recap",
]


@pytest.fixture(scope="module")
def lite_module():
    """模块级: 只 reload 两次, 返回 lite 档下的 (路由路径集, registry, errors)。

    断言必须在 reload 窗口内取完 —— ``app.state`` 是进程级共享的, 窗口关闭后
    再读拿到的是 full 档的值。
    """
    import app.main as main_mod

    original = settings.profile
    settings.profile = "lite"
    try:
        importlib.reload(main_mod)
        snapshot = (
            {route.path for route in main_mod.app.routes},
            main_mod.app.state.extension_registry,
            list(main_mod.extension_load_errors),
        )
    finally:
        settings.profile = original
        importlib.reload(main_mod)
    return snapshot


@pytest.fixture(scope="module")
def lite_paths(lite_module) -> set[str]:
    return lite_module[0]


@pytest.mark.parametrize("path", _LITE_REQUIRED)
def test_lite_keeps_required_endpoint(lite_paths: set[str], path: str) -> None:
    assert path in lite_paths, f"lite 缺少 {path} — 页面挂载会报错"


@pytest.mark.parametrize("prefix", _LITE_FORBIDDEN)
def test_lite_drops_unrelated_router(lite_paths: set[str], prefix: str) -> None:
    leaked = sorted(p for p in lite_paths if p.startswith(prefix))
    assert not leaked, f"lite 不该注册 {prefix}: {leaked[:3]}"


def test_lite_has_fewer_routes_than_full() -> None:
    import app.main as main_mod

    original = settings.profile
    try:
        settings.profile = "lite"
        importlib.reload(main_mod)
        lite_count = len(main_mod.app.routes)
    finally:
        settings.profile = original
        importlib.reload(main_mod)
    full_count = len(main_mod.app.routes)
    assert lite_count < full_count


def test_lite_loads_only_paper_execution_extension(lite_module) -> None:
    """lite 只装 paper_execution 一个扩展 —— 模拟盘跟单属于四块功能之一。

    其余扩展 (assistant / source_packages) 一律不发现: 扩展点是核心域契约,
    lite 不承诺, 少一个启动期不确定性。
    """
    _, registry, load_errors = lite_module
    assert registry is not None
    assert registry.extension_ids() == frozenset({"official.paper-execution"})
    assert load_errors == []
