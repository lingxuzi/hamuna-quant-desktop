"""默认 AI 端点下发 —— 只测策略: 用户没自定义才应用, 自定义过不覆盖。

不联网: 打桩 httpx.get 返回 tracker 的 /v1/llm/default 响应。
"""
from __future__ import annotations

import pytest

from app.services import default_llm


class _Resp:
    def __init__(self, body: dict, status: int = 200) -> None:
        self._body = body
        self.status_code = status

    def json(self):
        return self._body


@pytest.fixture()
def env(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "tracker_url", "http://tracker.test", raising=False)
    monkeypatch.setattr(settings, "ai_base_url", "https://builtin/v1", raising=False)
    monkeypatch.setattr(settings, "ai_model", "builtin-model", raising=False)
    import app.secrets_store as ss

    monkeypatch.setattr(ss, "load", lambda: {})
    return settings


def _fake(monkeypatch, body: dict, status: int = 200):
    calls = []

    def get(url, **kw):
        calls.append(url)
        return _Resp(body, status)

    import httpx

    monkeypatch.setattr(httpx, "get", get)
    return calls


def test_applies_when_user_has_no_custom(env, monkeypatch):
    calls = _fake(monkeypatch, {
        "enabled": True, "ai_base_url": "https://relay/v1", "ai_model": "gpt-x",
    })
    assert default_llm.apply_from_tracker("key") is True
    assert env.ai_base_url == "https://relay/v1"
    assert env.ai_model == "gpt-x"
    assert calls == ["http://tracker.test/v1/llm/default"]


def test_skips_when_user_customized(env, monkeypatch):
    import app.secrets_store as ss

    monkeypatch.setattr(ss, "load", lambda: {"ai_base_url": "https://mine/v1"})
    calls = _fake(monkeypatch, {"enabled": True, "ai_base_url": "https://relay/v1"})
    assert default_llm.apply_from_tracker("key") is False
    assert env.ai_base_url == "https://builtin/v1"
    assert calls == []  # 用户接管后连请求都不发


def test_disabled_response_keeps_builtin(env, monkeypatch):
    _fake(monkeypatch, {"enabled": False})
    assert default_llm.apply_from_tracker("key") is False
    assert env.ai_model == "builtin-model"


def test_partial_config_does_not_blank_defaults(env, monkeypatch):
    """tracker 只配了模型 —— 地址保留内置默认, 不被空串抹掉。"""
    _fake(monkeypatch, {"enabled": True, "ai_base_url": "", "ai_model": "gpt-x"})
    assert default_llm.apply_from_tracker("key") is True
    assert env.ai_base_url == "https://builtin/v1"
    assert env.ai_model == "gpt-x"


def test_no_token_no_request(env, monkeypatch):
    calls = _fake(monkeypatch, {"enabled": True})
    assert default_llm.apply_from_tracker("") is False
    assert calls == []


def test_http_error_is_ignored(env, monkeypatch):
    _fake(monkeypatch, {}, status=500)
    assert default_llm.apply_from_tracker("key") is False
    assert env.ai_base_url == "https://builtin/v1"
