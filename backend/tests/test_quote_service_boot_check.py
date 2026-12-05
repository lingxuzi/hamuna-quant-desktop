"""`QuoteService.boot_check()` 的**启动决策 + 可观测性**回归测试。

背景(本机实测事故 2026-09-16): 面板 08:58 起, 直到用户 09:35:33 手动开启才有行情
⇒ 开盘后 6 分钟实时评估全空。根因 = 旧版 `stop()` 把 `realtime_quotes_enabled` 写成 False
(lifespan shutdown 也调 `stop`) ⇒ 次日 `boot_check()` 读到 False 就**静默不启动**,
且**一行日志都不打** ⇒ 排查只能靠排除法。

⚠️ 与本文件的分工:
  * `tests/test_realtime_preference_persistence.py` 管**根因**(`stop()` 不持久化 / `disable()` 才持久化)
    —— 上游已有该文件, 本文件**不重复**它的断言。
  * 本文件管 `boot_check()` **拿这个偏好做了什么决策**、**有没有留下痕迹**。

⚠️ 2026-12-05 事故: 本文件曾有一个用例没打桩 `preferences.save`, 而 `boot_check()`
在档位不允许时会 `_save_enabled(False)` —— 跑一次全量测试就把**用户真实**的
`data/user_data/preferences.json` 里的实时行情开关写成 False。现在 `_make` 统一打桩,
并显式断言「boot_check 不写偏好」。

⚠️ 标点惯例: 本仓 `tests/` 共 288 个文件, 其中 271 个不含 RUF00x(全角标点)告警 ⇒ 本文件随多数派
  在**文档串/注释**里用 ASCII 标点(`(` `)` `,` `:` `;`), 以保持 `ruff check tests` 零新增。
"""
from __future__ import annotations

import logging

import pytest

from app.services import preferences
from app.services.quote_service import QuoteService


def _make(monkeypatch, *, tier_allowed: bool, pref_enabled: bool, repo=None):
    """构造一个不真启动线程的 QuoteService, 返回 (qs, started 记录器, saved 记录器)。"""
    saved: list[dict] = []
    monkeypatch.setattr(QuoteService, "is_realtime_allowed", classmethod(lambda cls: tier_allowed))
    monkeypatch.setattr(preferences, "get_realtime_quotes_enabled", lambda: pref_enabled)
    monkeypatch.setattr(preferences, "save", lambda updates: saved.append(updates))
    qs = QuoteService()
    # 默认无 repo: 跳过首用门禁, 本文件只测偏好/档位决策
    qs.set_repo(repo)
    started: list = []
    monkeypatch.setattr(qs, "start", lambda *a, **k: started.append(1))
    return qs, started, saved


class _Repo:
    def __init__(self, daily=None, enriched=None):
        self._daily = daily
        self._enriched = enriched

    def latest_daily_date(self):
        return self._daily

    def latest_enriched_date(self):
        return self._enriched


def test_starts_when_preference_enabled(monkeypatch):
    """⭐ 反向对照: 偏好为开且档位允许 ⇒ **必须**启动(防止把守卫写成「永远不启动」)。"""
    qs, started, _saved = _make(monkeypatch, tier_allowed=True, pref_enabled=True)
    qs.boot_check()
    assert started == [1], "偏好为开且档位允许时必须启动"


def test_does_not_start_when_preference_disabled(monkeypatch):
    """偏好为关 ⇒ 不得启动(这正是 09-16 事故的表象; 根因已由 stop() 修掉)。"""
    qs, started, _saved = _make(monkeypatch, tier_allowed=True, pref_enabled=False)
    qs.boot_check()
    assert started == [], "偏好为关时不应启动"


def test_logs_and_does_not_start_when_tier_disallows(monkeypatch, caplog):
    """档位 none ⇒ 不启动 **且必须留日志**(09-16 事故的教训: 静默不可排查)。"""
    qs, started, _saved = _make(monkeypatch, tier_allowed=False, pref_enabled=True)
    with caplog.at_level(logging.INFO, logger="app.services.quote_service"):
        qs.boot_check()
    assert started == [], "档位 none 时不应启动"
    msgs = [r.getMessage() for r in caplog.records]
    assert any("未启动" in m for m in msgs), f"档位不允许时必须留下可解析的日志行, 实际={msgs}"


def test_tier_disallows_does_not_write_preference(monkeypatch):
    """档位 none 时**不得**改偏好。

    旧实现把偏好同步写 False, 让「源临时不可用」变成「用户主动关闭」—— 源恢复后
    仍停在关闭态, 且用户无从知道是谁关的。UI 的「已开启」由 realtime_allowed 兜底。
    """
    qs, started, saved = _make(monkeypatch, tier_allowed=False, pref_enabled=True)
    qs.boot_check()
    assert started == []
    assert saved == [], f"档位不允许不得篡改偏好, 实际={saved}"


def test_preference_disabled_leaves_a_log(monkeypatch, caplog):
    """偏好为关而档位允许时也应留下日志。

    「不启动」本身没有错, 错的是一句话都不说 —— 那让「没行情」与「没权限/没数据/没启动」无法区分。
    """
    qs, started, _saved = _make(monkeypatch, tier_allowed=True, pref_enabled=False)
    with caplog.at_level(logging.INFO, logger="app.services.quote_service"):
        qs.boot_check()
    assert started == []
    msgs = [r.getMessage() for r in caplog.records]
    assert any("未启动" in m for m in msgs), f"偏好为关时也应留日志, 实际={msgs}"


def test_no_local_data_skips_start(monkeypatch):
    """本地无任何日K/enriched ⇒ 不启动 (与 PUT 端点首用门禁同口径), 但也不写偏好。"""
    qs, started, saved = _make(
        monkeypatch, tier_allowed=True, pref_enabled=True, repo=_Repo(None, None),
    )
    qs.boot_check()
    assert started == [], "空数据下轮询只是空转, 不应启动"
    assert saved == []


def test_has_local_data_starts(monkeypatch):
    """有任一本地日K/enriched ⇒ 正常启动。"""
    from datetime import date

    qs, started, _saved = _make(
        monkeypatch, tier_allowed=True, pref_enabled=True,
        repo=_Repo(date(2026, 12, 4), None),
    )
    qs.boot_check()
    assert started == [1]


def test_unset_preference_defaults_to_enabled(monkeypatch):
    """没设置过 realtime_quotes_enabled ⇒ 默认开 (用户明确要求: 实时行情默认打开)。"""
    monkeypatch.setattr(preferences, "load", lambda: {})
    assert preferences.get_realtime_quotes_enabled() is True


def test_explicit_false_stays_false(monkeypatch):
    """显式 False 才是关 —— 默认值改动不能覆盖用户主动关闭。"""
    monkeypatch.setattr(preferences, "load", lambda: {"realtime_quotes_enabled": False})
    assert preferences.get_realtime_quotes_enabled() is False
