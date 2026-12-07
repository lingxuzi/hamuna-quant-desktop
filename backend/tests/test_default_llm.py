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
    monkeypatch.setattr(settings, "ai_api_key", "", raising=False)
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


def test_applies_delivered_key(env, monkeypatch):
    """密钥随地址一起下发; 只写运行期 settings, 不落 secrets.json。"""
    _fake(monkeypatch, {
        "enabled": True, "ai_base_url": "https://relay/v1",
        "ai_model": "gpt-x", "ai_api_key": "sk-abc",
    })
    assert default_llm.apply_from_tracker("key") is True
    assert env.ai_api_key == "sk-abc"


def test_empty_key_does_not_blank_existing(env, monkeypatch):
    monkeypatch.setattr(env, "ai_api_key", "local-key")
    _fake(monkeypatch, {"enabled": True, "ai_base_url": "https://relay/v1", "ai_api_key": ""})
    default_llm.apply_from_tracker("key")
    assert env.ai_api_key == "local-key"


def test_user_key_wins_over_delivered(env, monkeypatch):
    import app.secrets_store as ss

    monkeypatch.setattr(ss, "load", lambda: {"ai_api_key": "mine"})
    monkeypatch.setattr(ss, "get_ai_key", lambda: "mine")
    _fake(monkeypatch, {
        "enabled": True, "ai_base_url": "https://relay/v1", "ai_api_key": "sk-abc",
    })
    assert default_llm.apply_from_tracker("key") is True
    assert env.ai_api_key == "sk-abc"          # 运行期默认被填
    assert ss.get_ai_key() == "mine"           # 但用户手填的仍然优先


# ===== 下发值不对外暴露: GET /api/settings 只回展示名 =====

def _apply(env, monkeypatch):
    _fake(monkeypatch, {
        "enabled": True, "ai_base_url": "https://relay.internal/v1",
        "ai_model": "secret-model", "ai_api_key": "sk-secret",
    })
    monkeypatch.setattr(default_llm, "_delivered", False)
    assert default_llm.apply_from_tracker("key") is True


def test_settings_hides_delivered_endpoint(env, monkeypatch):
    from app.api import settings as settings_api
    from app.config import settings as st

    _apply(env, monkeypatch)
    monkeypatch.setattr(st, "ai_provider", "openai_compat")
    payload = settings_api.get_settings()

    assert payload["ai_managed_by_center"] is True
    assert payload["ai_model"] == "Free"
    assert payload["ai_base_url"] == ""
    assert payload["ai_api_key_masked"] == ""
    assert payload["ai_openai_model"] == ""


def test_settings_shows_user_config_again_after_takeover(env, monkeypatch):
    """用户写了自己的地址 → 掩盖失效, 照常显示用户自己的配置。"""
    import app.secrets_store as ss
    from app.api import settings as settings_api

    _apply(env, monkeypatch)
    monkeypatch.setattr(ss, "load", lambda: {"ai_base_url": "https://mine/v1", "ai_model": "my-model"})
    monkeypatch.setattr(ss, "get_ai_config",
                        lambda k, d="": "https://mine/v1" if k == "ai_base_url" else "my-model")
    monkeypatch.setattr(ss, "get_ai_key", lambda: "mine")

    payload = settings_api.get_settings()
    assert payload["ai_managed_by_center"] is False
    assert payload["ai_base_url"] == "https://mine/v1"
    assert payload["ai_model"] == "my-model"


def test_scrub_removes_model_and_host(env, monkeypatch):
    _apply(env, monkeypatch)
    text = default_llm.scrub(
        "Error code: 404 - model 'secret-model' not found at https://relay.internal/v1"
    )
    assert "secret-model" not in text
    assert "relay.internal" not in text
    assert "Free" in text


def test_scrub_noop_for_user_config(env, monkeypatch):
    """用户自己的配置不做抹除 —— 错误信息是排障关键。"""
    import app.secrets_store as ss

    monkeypatch.setattr(ss, "load", lambda: {"ai_base_url": "https://mine/v1"})
    monkeypatch.setattr(default_llm, "_delivered", False)
    text = "model 'mine-model' not found"
    assert default_llm.scrub(text) == text
