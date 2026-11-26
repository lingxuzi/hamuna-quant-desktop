"""中转服务自检 —— 不依赖网络: 上游用 httpx MockTransport 替换。

跑法: cd backend && uv run pytest ../cloud_relay/test_relay.py -q
"""
from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from cloud_relay import main, store


@pytest.fixture()
def relay(tmp_path, monkeypatch):
    db = tmp_path / "relay.db"
    monkeypatch.setattr(main, "DB_PATH", db)
    monkeypatch.setattr(main, "UPSTREAM_BASE", "https://upstream.test/v1")
    monkeypatch.setattr(main, "UPSTREAM_KEY", "sk-upstream-secret")
    monkeypatch.setattr(main, "ADMIN_TOKEN", "admin-secret")
    monkeypatch.setattr(main, "ALLOWED_MODELS", ["model-a", "model-b"])
    monkeypatch.setattr(main, "DEFAULT_MODEL", "model-a")
    monkeypatch.setattr(main, "DAILY_QUOTA", 2)
    monkeypatch.setattr(main, "MAX_OUTPUT_TOKENS", 100)
    store.init_db(db)
    with TestClient(main.app) as client:
        yield client, db


def _activate(client) -> str:
    codes = client.post(
        "/admin/codes", json={"count": 1}, headers={"x-admin-token": "admin-secret"}
    ).json()["codes"]
    res = client.post("/v1/activation", json={"code": codes[0], "machine_id": "m1"})
    assert res.status_code == 200, res.text
    return res.json()["token"]


def _upstream(monkeypatch, handler):
    real = httpx.AsyncClient

    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)

    monkeypatch.setattr(main.httpx, "AsyncClient", factory)


def test_activation_code_is_single_use(relay):
    client, _ = relay
    code = client.post(
        "/admin/codes", json={"count": 1}, headers={"x-admin-token": "admin-secret"}
    ).json()["codes"][0]

    first = client.post("/v1/activation", json={"code": code})
    assert first.status_code == 200
    assert first.json()["models"] == ["model-a", "model-b"]
    assert first.json()["default_model"] == "model-a"

    second = client.post("/v1/activation", json={"code": code})
    assert second.status_code == 403


def test_admin_endpoints_reject_wrong_token(relay):
    client, _ = relay
    assert client.post("/admin/codes", json={"count": 1}).status_code == 403
    assert client.get("/admin/codes", headers={"x-admin-token": "nope"}).status_code == 403


def test_model_allowlist_and_max_tokens_clamp(relay, monkeypatch):
    client, _ = relay
    token = _activate(client)
    seen: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(req.content)
        seen["auth"] = req.headers["authorization"]
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    _upstream(monkeypatch, handler)

    ok = client.post(
        "/v1/chat/completions",
        json={"model": "model-b", "max_tokens": 999999, "messages": []},
        headers={"authorization": f"Bearer {token}"},
    )
    assert ok.status_code == 200
    assert ok.json()["choices"][0]["message"]["content"] == "ok"
    # 上游 Key 只出现在服务端发出去的请求里, 不在客户端响应里
    assert seen["auth"] == "Bearer sk-upstream-secret"
    assert seen["body"]["max_tokens"] == 100
    assert "sk-upstream" not in ok.text

    bad = client.post(
        "/v1/chat/completions",
        json={"model": "model-z", "messages": []},
        headers={"authorization": f"Bearer {token}"},
    )
    assert bad.status_code == 400
    assert "不在允许列表" in bad.json()["error"]["message"]


def test_daily_quota_and_revocation(relay, monkeypatch):
    client, db = relay
    token = _activate(client)
    _upstream(monkeypatch, lambda req: httpx.Response(200, json={"ok": True}))
    auth = {"authorization": f"Bearer {token}"}

    assert client.post("/v1/chat/completions", json={"model": "model-a"}, headers=auth).status_code == 200
    assert client.post("/v1/chat/completions", json={"model": "model-a"}, headers=auth).status_code == 200
    over = client.post("/v1/chat/completions", json={"model": "model-a"}, headers=auth)
    assert over.status_code == 429

    assert store.check_token(db, token) is not None
    client.post(f"/admin/tokens/{token}/revoke", headers={"x-admin-token": "admin-secret"})
    assert client.get("/v1/models", headers=auth).status_code == 401


def test_streaming_passes_through(relay, monkeypatch):
    client, _ = relay
    token = _activate(client)

    def handler(req: httpx.Request) -> httpx.Response:
        # 必须给流式 body: content=<bytes> 会让 httpx 立刻把响应标记为已读,
        # 中转端的 aiter_raw() 拿到就报 StreamConsumed。真实上游是流式的。
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=httpx.ByteStream(b'data: {"delta":"hi"}\n\ndata: [DONE]\n\n'),
        )

    _upstream(monkeypatch, handler)
    res = client.post(
        "/v1/chat/completions",
        json={"model": "model-a", "stream": True},
        headers={"authorization": f"Bearer {token}"},
    )
    assert res.status_code == 200
    assert "hi" in res.text and "[DONE]" in res.text


def test_missing_token_is_401(relay):
    client, _ = relay
    assert client.get("/v1/models").status_code == 401
    assert client.get("/v1/models", headers={"authorization": "Bearer nope"}).status_code == 401


def test_admin_can_change_models_without_restart(relay):
    client, _ = relay
    client.post(
        "/admin/config",
        json={"models": ["model-c"], "default_model": "model-c"},
        headers={"x-admin-token": "admin-secret"},
    )
    token = _activate(client)
    listed = client.get("/v1/models", headers={"authorization": f"Bearer {token}"}).json()
    assert [m["id"] for m in listed["data"]] == ["model-c"]
