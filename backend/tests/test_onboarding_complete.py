"""引导完成时显式落盘拉取开关 (Q1 真落盘)。

「上一步」不保存; 只有点「进入面板」带全量值一次性落盘。本测试直接调用端点
函数 (与 test_quote_interval_settings 同一模式), 隔离 preferences.json。
"""
from __future__ import annotations

import pytest

from app.api.settings import OnboardingCompleteIn, complete_onboarding
from app.services import preferences


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    path = tmp_path / "preferences.json"
    monkeypatch.setattr(preferences, "_path", lambda: path)
    preferences._invalidate_cache()
    yield
    preferences._invalidate_cache()


def test_complete_persists_explicit_toggles():
    """传入的开关全部落盘, 回显真实值。"""
    result = complete_onboarding(OnboardingCompleteIn(
        pipeline_pull_a_share=True,
        pipeline_pull_etf=False,
        pipeline_pull_index=True,
        minute_sync_enabled=False,
        financial_sync_enabled=True,
    ))
    assert result["ok"] is True
    assert result["onboarding_completed"] is True
    assert result["pipeline_pull_etf"] is False
    assert result["minute_sync_enabled"] is False
    # 落盘后再读一致
    preferences._invalidate_cache()
    assert preferences.get_pipeline_pull_etf() is False
    assert preferences.get_minute_sync_enabled() is False
    assert preferences.get_financial_sync_enabled() is True


def test_complete_without_body_only_marks_done():
    """旧客户端不传体: 只写完成标记, 不改任何开关。"""
    preferences.save({"minute_sync_enabled": False, "pipeline_pull_etf": False})
    result = complete_onboarding(None)
    assert result["onboarding_completed"] is True
    # 原有显式值不变
    assert preferences.get_minute_sync_enabled() is False
    assert preferences.get_pipeline_pull_etf() is False


def test_partial_body_leaves_unset_keys_untouched():
    """只传部分键时, 未传的保留原值 (exclude_none)。"""
    preferences.save({"pipeline_pull_index": False})
    complete_onboarding(OnboardingCompleteIn(minute_sync_enabled=True))
    assert preferences.get_pipeline_pull_index() is False  # 未被 None 覆盖
    assert preferences.get_minute_sync_enabled() is True
