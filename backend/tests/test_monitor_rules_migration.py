"""策略监控自动迁移: 草稿/观察级策略不得进监控池 (fail-closed)。"""
from __future__ import annotations

from pathlib import Path

from app.strategy import monitor_rules


def test_migrate_skips_ineligible_strategy(tmp_path: Path) -> None:
    touched = monitor_rules.migrate_strategy_monitors(
        tmp_path,
        ["custom_pub", "custom_obs_market_aware_abc"],
        {"custom_pub": "公开策略", "custom_obs_market_aware_abc": "观察草稿"},
        ineligible_ids=["custom_obs_market_aware_abc"],
    )
    assert [r["strategy_id"] for r in touched] == ["custom_pub"]

    enabled = [r for r in monitor_rules.load_all(tmp_path) if r.get("enabled")]
    assert [r["strategy_id"] for r in enabled] == ["custom_pub"]


def test_migrate_disables_rule_that_became_ineligible(tmp_path: Path) -> None:
    """策略先可监控, 后被标为观察级 → 原规则停用 (保留历史关联)。"""
    monitor_rules.migrate_strategy_monitors(tmp_path, ["custom_x"], {"custom_x": "X"})
    assert monitor_rules.load_all(tmp_path)[0]["enabled"] is True

    monitor_rules.migrate_strategy_monitors(
        tmp_path, ["custom_x"], {"custom_x": "X"}, ineligible_ids=["custom_x"]
    )
    assert monitor_rules.load_all(tmp_path)[0]["enabled"] is False
