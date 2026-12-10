"""DuckDB 资源上限: 内存上限按整机内存自动给, 元数据缓存按内存充裕度决定开不开。

背景: 7GB 机器上后端常驻 1.7GB, 其中 ~400MB 是 parquet 元数据缓存 (1.5 万个文件
的 footer + 列统计), 而它只换来状态页聚合查询 0.2s —— 内存紧张时这笔常驻不划算。
"""
from __future__ import annotations

from app.data_providers import repository as repo_mod
from app.services import memory_budget

GIB = 1024**3


def _set_total(monkeypatch, total: int) -> None:
    monkeypatch.setattr(
        memory_budget,
        "memory_budget",
        lambda *a, **k: memory_budget.MemoryBudget(total, total // 2),
    )


def test_auto_memory_limit_scales_with_ram(monkeypatch) -> None:
    _set_total(monkeypatch, 7 * GIB)
    # min(4GB, RAM/4) = 1.75GB → 1792MB
    assert repo_mod._auto_duckdb_memory_limit() == "1792MB"

    _set_total(monkeypatch, 64 * GIB)
    assert repo_mod._auto_duckdb_memory_limit() == "4096MB"


def test_auto_memory_limit_never_below_floor(monkeypatch) -> None:
    _set_total(monkeypatch, 512 * 1024 * 1024)
    assert repo_mod._auto_duckdb_memory_limit() == "256MB"


def test_metadata_cache_auto_follows_ram(monkeypatch) -> None:
    monkeypatch.setattr(repo_mod.settings, "duckdb_metadata_cache", "auto", raising=False)
    _set_total(monkeypatch, 6 * GIB)
    assert repo_mod._metadata_cache_enabled() is False
    _set_total(monkeypatch, 16 * GIB)
    assert repo_mod._metadata_cache_enabled() is True


def test_metadata_cache_can_be_forced(monkeypatch) -> None:
    monkeypatch.setattr(repo_mod.settings, "duckdb_metadata_cache", "on", raising=False)
    _set_total(monkeypatch, 2 * GIB)
    assert repo_mod._metadata_cache_enabled() is True

    monkeypatch.setattr(repo_mod.settings, "duckdb_metadata_cache", "off", raising=False)
    _set_total(monkeypatch, 64 * GIB)
    assert repo_mod._metadata_cache_enabled() is False


def test_auto_memory_limit_survives_missing_budget(monkeypatch) -> None:
    def _boom(*a, **k):
        raise RuntimeError("no budget")

    monkeypatch.setattr(memory_budget, "memory_budget", _boom)
    assert repo_mod._auto_duckdb_memory_limit() == ""
    monkeypatch.setattr(repo_mod.settings, "duckdb_metadata_cache", "auto", raising=False)
    assert repo_mod._metadata_cache_enabled() is False
