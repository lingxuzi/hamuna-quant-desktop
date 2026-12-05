"""客户端集中认证: 登录/注册转发数据中心账号。

钉住的关键行为:
  - center 模式: 登录成功把中心 API Key 落盘到 secrets.json, 并设会话 cookie;
  - center 模式的错误映射: 401/403/429/502;
  - center 模式下 /setup 410、/change-password 400;
  - 注册不限来源 (客户端为本机桌面应用) + 失败限流;
  - logout 清中心 Key;
  - local 回退: 无 CENTER_URL 时仍是本地密码。
"""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import auth as auth_api
from app.plugins.center import account_client
from app.plugins.center.account_client import CenterAccount, CenterAuthError, MeshConfig
from app.services import auth


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """独立 data 目录 + 干净会话/缓存 + 固定为本机来源。"""
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(auth_api, "_client_ip", lambda request: "127.0.0.1")
    auth._sessions.clear()
    auth._configured_cache = None
    auth_api._fail_counter.clear()
    yield
    auth._sessions.clear()
    auth._configured_cache = None
    auth_api._fail_counter.clear()


def _set_center(monkeypatch: pytest.MonkeyPatch, url: str = "http://center.test") -> None:
    from app.config import settings

    monkeypatch.setattr(settings, "center_url", url)
    monkeypatch.setattr(settings, "tracker_url", "http://tracker.test:42100")


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(auth_api.router)
    return TestClient(app)


def _secrets(tmp_path: Path) -> dict:
    import json

    p = tmp_path / "user_data" / "secrets.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def test_center_status_configured_true(client, monkeypatch):
    _set_center(monkeypatch)
    body = client.get("/api/auth/status").json()
    assert body["mode"] == "center"
    assert body["configured"] is True
    assert body["authenticated"] is False


def test_center_login_success_stores_key_and_cookie(client, tmp_path, monkeypatch):
    _set_center(monkeypatch)
    monkeypatch.setattr(
        account_client, "login",
        lambda u, p: CenterAccount(username=u, api_key="hqc_secretkey123"),
    )
    r = client.post("/api/auth/login", json={"username": "alice", "password": "secret123"})
    assert r.status_code == 200, r.text
    assert r.json()["authenticated"] is True
    # Key 落到 secrets.json, provider 会自动使用
    assert _secrets(tmp_path).get("center_api_key") == "hqc_secretkey123"


def test_center_login_triggers_mesh_with_login_response(client, tmp_path, monkeypatch):
    """登录响应里带了网段配置就直接用它建网, 不再额外打一次 tracker。"""
    _set_center(monkeypatch)
    seen = {}
    from app.services import auth as auth_mod

    monkeypatch.setattr(
        auth_mod, "create_session", lambda: "sess",
    )
    monkeypatch.setattr(
        account_client, "login",
        lambda u, p: CenterAccount(
            username=u, api_key="hqc_k",
            mesh=MeshConfig("HMCZ-MESH", "s3cret", ["tcp://1.2.3.4:12010"], "10.144.1.18/16"),
        ),
    )
    import app.mesh_bootstrap as mb

    monkeypatch.setattr(mb, "ensure_mesh_async",
                        lambda key, cfg=None: seen.update(key=key, cfg=cfg))
    token = auth_mod.login_with_center("alice", "s")
    assert token == "sess"
    assert seen["key"] == "hqc_k"
    assert seen["cfg"]["network_secret"] == "s3cret"
    assert seen["cfg"]["ipv4"] == "10.144.1.18/16"
    assert _secrets(tmp_path).get("center_api_key") == "hqc_k"

def test_login_without_mesh_still_succeeds(client, tmp_path, monkeypatch):
    """tracker 未配网段时登录照样成功, 只是不建网 (只从中心取数)。"""
    _set_center(monkeypatch)
    seen = {}
    import app.mesh_bootstrap as mb

    monkeypatch.setattr(mb, "ensure_mesh_async",
                        lambda key, cfg=None: seen.update(key=key, cfg=cfg))
    monkeypatch.setattr(
        account_client, "login",
        lambda u, p: CenterAccount(username=u, api_key="hqc_k"),
    )
    r = client.post("/api/auth/login", json={"username": "alice", "password": "s"})
    assert r.status_code == 200, r.text
    assert seen["cfg"] is None
    assert _secrets(tmp_path).get("center_api_key") == "hqc_k"

def test_mode_center_when_only_tracker_configured(client, monkeypatch):
    """账号面在 tracker: 只配 tracker、没配 CENTER_URL 也必须是 center 模式。"""
    from app.config import settings

    monkeypatch.setattr(settings, "center_url", "")
    monkeypatch.setattr(settings, "tracker_url", "http://tracker.test:42100")
    body = client.get("/api/auth/status").json()
    assert body["mode"] == "center"
    assert body["configured"] is True

def test_center_login_wrong_password_401(client, monkeypatch):
    _set_center(monkeypatch)

    def boom(u, p):
        raise CenterAuthError(account_client.KIND_UNAUTHORIZED, "账号或密码错误")

    monkeypatch.setattr(account_client, "login", boom)
    r = client.post("/api/auth/login", json={"username": "alice", "password": "bad"})
    assert r.status_code == 401


def test_center_login_unavailable_502_does_not_lock(client, monkeypatch):
    _set_center(monkeypatch)

    def boom(u, p):
        raise CenterAuthError(account_client.KIND_UNAVAILABLE, "数据中心不可达")

    monkeypatch.setattr(account_client, "login", boom)
    # 中心不可达不计入本地失败限流: 连续 6 次仍应是 502 而非 429
    for _ in range(6):
        r = client.post("/api/auth/login", json={"username": "alice", "password": "x"})
        assert r.status_code == 502


def test_center_login_rate_limited_429(client, monkeypatch):
    _set_center(monkeypatch)

    def rate(u, p):
        raise CenterAuthError(account_client.KIND_RATE_LIMITED, "太频繁")

    monkeypatch.setattr(account_client, "login", rate)
    r = client.post("/api/auth/login", json={"username": "alice", "password": "x"})
    assert r.status_code == 429


def test_center_setup_returns_410(client, monkeypatch):
    _set_center(monkeypatch)
    r = client.post("/api/auth/setup", json={"password": "secret123"})
    assert r.status_code == 410


def test_center_change_password_returns_400(client, monkeypatch):
    _set_center(monkeypatch)
    r = client.post("/api/auth/change-password", json={
        "old_password": "old123", "new_password": "new123456",
    })
    assert r.status_code == 400


def test_register_success_stores_key(client, tmp_path, monkeypatch):
    _set_center(monkeypatch)
    monkeypatch.setattr(
        account_client, "register",
        lambda u, p, inv="": CenterAccount(username=u, api_key="hqc_newkey456"),
    )
    r = client.post("/api/auth/register", json={
        "username": "bob", "password": "secret123", "invite_code": "",
    })
    assert r.status_code == 200, r.text
    assert _secrets(tmp_path).get("center_api_key") == "hqc_newkey456"
    assert client.cookies.get(auth_api.COOKIE_NAME)


def test_register_allowed_from_any_ip(client, tmp_path, monkeypatch):
    """客户端是用户本机桌面应用, 注册不再做公网门禁 — 任意来源均可转发注册。"""
    _set_center(monkeypatch)
    monkeypatch.setattr(auth_api, "_client_ip", lambda request: "8.8.8.8")
    monkeypatch.setattr(
        account_client, "register",
        lambda u, p, inv="": CenterAccount(username=u, api_key="hqc_publicip"),
    )
    r = client.post("/api/auth/register", json={"username": "bob", "password": "secret123"})
    assert r.status_code == 200, r.text
    assert _secrets(tmp_path).get("center_api_key") == "hqc_publicip"


def test_register_rejected_in_local_mode(client, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "center_url", "")
    monkeypatch.setattr(settings, "tracker_url", "")
    r = client.post("/api/auth/register", json={"username": "bob", "password": "secret123"})
    assert r.status_code == 410


def test_center_session_invalid_without_key(client, tmp_path, monkeypatch):
    """center 模式: 中心 key 被清/吊销后, 旧会话必须立刻作废 (status false + 401)。"""
    _set_center(monkeypatch)
    monkeypatch.setattr(
        account_client, "login",
        lambda u, p: CenterAccount(username=u, api_key="hqc_keygone"),
    )
    client.post("/api/auth/login", json={"username": "alice", "password": "secret123"})
    assert client.get("/api/auth/status").json()["authenticated"] is True

    # 模拟中心吊销: key 从 secrets.json 消失(会话仍在)
    from app import secrets_store
    secrets_store.clear("center_api_key")
    assert client.get("/api/auth/status").json()["authenticated"] is False


def test_logout_clears_center_key(client, tmp_path, monkeypatch):
    _set_center(monkeypatch)
    monkeypatch.setattr(
        account_client, "login",
        lambda u, p: CenterAccount(username=u, api_key="hqc_willbecleared"),
    )
    client.post("/api/auth/login", json={"username": "alice", "password": "secret123"})
    assert _secrets(tmp_path).get("center_api_key") == "hqc_willbecleared"

    r = client.post("/api/auth/logout")
    assert r.status_code == 200
    assert "center_api_key" not in _secrets(tmp_path)


def test_local_mode_still_uses_password(client, monkeypatch):
    """无 CENTER_URL 且无 TRACKER_URL → 本地密码模式; 设密码后能登录。"""
    from app.config import settings
    monkeypatch.setattr(settings, "center_url", "")
    monkeypatch.setattr(settings, "tracker_url", "")

    status = client.get("/api/auth/status").json()
    assert status["mode"] == "local"
    assert status["configured"] is False

    r = client.post("/api/auth/setup", json={"password": "secret123"})
    assert r.status_code == 200

    r = client.post("/api/auth/login", json={"password": "secret123"})
    assert r.status_code == 200
    assert client.cookies.get(auth_api.COOKIE_NAME)

    # local 模式注册被拒
    r = client.post("/api/auth/register", json={"username": "x", "password": "secret123"})
    assert r.status_code == 410

def test_device_id_persisted_and_stable(tmp_path, monkeypatch):
    """设备标识只生成一次并落盘: 每次启动换 UUID 会让网段地址跟着漂移。"""
    from app.config import settings
    from app.plugins.center import account_client as ac

    monkeypatch.setattr(settings, "data_dir", tmp_path / "d")
    first = ac.device_id()
    assert first and ac.device_id() == first
    assert (tmp_path / "d" / "device-id").read_text(encoding="utf-8").strip() == first


def test_login_sends_device_header(monkeypatch):
    """登录/换配置都必须带 X-Device-Id, 否则 tracker 退回账号级哈希, 同账号多机同 IP。"""
    import httpx

    from app.config import settings
    from app.plugins.center import account_client as ac

    monkeypatch.setattr(settings, "tracker_url", "http://tracker.test:42100")
    seen: list[dict] = []

    def fake_post(self, url, **kw):
        seen.append(kw.get("headers") or {})
        return httpx.Response(200, json={
            "username": "alice", "api_key": "hqc_k",
            "mesh": {"network_name": "n", "network_secret": "s",
                     "peers": ["tcp://1.2.3.4:12010"], "ipv4": "10.144.1.9/16"},
        })

    def fake_get(url, **kw):
        seen.append(kw.get("headers") or {})
        return httpx.Response(200, json={
            "network_name": "n", "network_secret": "s",
            "peers": ["tcp://1.2.3.4:12010"], "ipv4": "10.144.1.9/16",
        })

    monkeypatch.setattr(ac.httpx.Client, "post", fake_post)
    monkeypatch.setattr(ac.httpx, "get", fake_get)
    ac.login("alice", "p")
    ac.fetch_mesh("hqc_k")
    assert len(seen) == 2
    for h in seen:
        assert h.get("X-Device-Id") == ac.device_id()
