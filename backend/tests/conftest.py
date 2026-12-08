"""共享 fixture —— 数据目录自带内置策略与内置信号。

种子的来源与理由见 ``seeded_env.py`` 的模块说明。
"""
from __future__ import annotations

from pathlib import Path

import pytest
from seeded_env import seed_builtin_signals, seed_builtin_strategies

from app.config import settings


@pytest.fixture(autouse=True)
def _default_center_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """测试默认给一个 center_url —— 客户端以数据中心为唯一行情源, 启动期硬校验
    非空。绝大多数用例与中心无关, 统一注入避免每个 lifespan 用例都要显式设;
    专测「未配中心」的用例自行 monkeypatch.setattr(settings, "center_url", "") 覆盖。"""
    if not (settings.center_url or "").strip():
        monkeypatch.setattr(settings, "center_url", "http://center.test")


@pytest.fixture(autouse=True)
def _disable_cold_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """测试默认关掉冷启动自动同步 —— 临时数据目录都没有日K, 每个 lifespan 用例
    都会触发一次真实的 5 年全量管道 (打桩不全时还会打真网络)。专测冷启动的用例
    自行 monkeypatch.setattr(settings, "cold_start_auto_sync", True)。"""
    monkeypatch.setattr(settings, "cold_start_auto_sync", False)

@pytest.fixture
def seeded_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """每个测试独享的、已种入内置策略与信号的数据目录 (并接管 settings.data_dir)。"""
    from app.indicators import pipeline

    data_dir = tmp_path / "data"
    seed_builtin_strategies(data_dir)
    seed_builtin_signals(data_dir)
    monkeypatch.setattr(settings, "data_dir", data_dir)
    # 自定义信号表达式是模块级缓存: 换目录必须失效, 否则读到上一个测试的信号
    pipeline.invalidate_custom_signals()
    yield data_dir
    pipeline.invalidate_custom_signals()
