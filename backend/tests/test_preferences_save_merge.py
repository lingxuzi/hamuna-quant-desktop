"""`save()` 合并写必须基于**磁盘**真值, 不能用 `load()` 的进程内快照。

2026-12-05 事故: 一个 GET /preferences 的用例把用户真实 `preferences.json`
从 10 个键冲成 1 个。链路是
`get_preferences() → _validated_provider() → save({minute_data_provider: default})`,
而 save 当时的 read-modify-write 读的是被测试替换掉的 `load()`, 拿到只含一个键的
快照, 于是整文件被覆盖。`load()` 是缓存 + 可被替换的函数, 不能当合并写的底座。
"""
from __future__ import annotations

import json

import pytest

from app.services import preferences


@pytest.fixture
def prefs_path(tmp_path, monkeypatch):
    path = tmp_path / "preferences.json"
    monkeypatch.setattr(preferences, "_path", lambda: path)
    preferences._invalidate_cache()
    yield path
    preferences._invalidate_cache()


def _read(path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_save_merges_into_disk_not_into_load_snapshot(prefs_path, monkeypatch):
    """load() 返回残缺快照 (模拟测试替身/别的进程) 时, save 仍不得丢磁盘上的键。"""
    prefs_path.write_text(json.dumps({
        "onboarding_completed": True,
        "realtime_quotes_enabled": False,
        "minute_data_provider": "center",
        "financial_sync_enabled": True,
    }), encoding="utf-8")
    preferences._invalidate_cache()

    # 替身: 只看到一个键 —— 旧实现会拿它做合并底座, 把其余三个键冲掉
    monkeypatch.setattr(preferences, "load", lambda: {"minute_data_provider": "center"})

    preferences.save({"minute_data_provider": "eltdx"})

    stored = _read(prefs_path)
    assert stored["minute_data_provider"] == "eltdx"
    assert stored["onboarding_completed"] is True, "磁盘上的无关键被 load() 快照冲掉了"
    assert stored["realtime_quotes_enabled"] is False
    assert stored["financial_sync_enabled"] is True


def test_save_creates_file_when_missing(prefs_path):
    """文件不存在时照常写入, 不因读盘失败而丢更新。"""
    preferences.save({"a": 1})
    assert _read(prefs_path) == {"a": 1}


def test_save_tolerates_corrupt_file(prefs_path):
    """文件损坏时按空底座写入 (保留新值), 不抛异常。"""
    prefs_path.write_text("{not json", encoding="utf-8")
    preferences._invalidate_cache()

    preferences.save({"b": 2})
    assert _read(prefs_path) == {"b": 2}
