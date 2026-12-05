"""一键修复端点 —— 分派顺序: 校验文件 → 缺/坏重下 → 齐了重连。

打桩 component_download / mesh_bootstrap / center_token, 不联网。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch):
    from fastapi import FastAPI

    from app.api import routes

    # 端点自己按来源限本机/内网, TestClient 的 host 不在网段内 → 打桩放行。
    monkeypatch.setattr(routes, "_require_local", lambda request: None)
    # 只挂这一组路由: 整个 app 带认证中间件, 会先把请求 401 掉。
    app = FastAPI()
    app.include_router(routes.router)
    return TestClient(app)


@pytest.fixture()
def stubs(monkeypatch):
    from app import mesh_bootstrap
    from app.plugins.center import provider
    from app.services import component_download

    state = {"required": True, "verify": (True, ""), "installed_async": True,
             "ensured": 0, "token": "k", "ok": True}
    monkeypatch.setattr(component_download, "status", lambda: {"required": state["required"]})
    monkeypatch.setattr(component_download, "verify", lambda: state["verify"])
    monkeypatch.setattr(component_download, "install_async", lambda: state["installed_async"])

    class _R:
        ok = True
        detail = ""

    def ensure(token, *_a, **_kw):
        state["ensured"] += 1
        _R.ok = state["ok"]
        return _R

    monkeypatch.setattr(mesh_bootstrap, "ensure_mesh", ensure)
    monkeypatch.setattr(provider, "center_token", lambda: state["token"])
    return state


def test_not_required_does_nothing(client, stubs):
    stubs["required"] = False
    r = client.post("/api/mesh/repair")
    assert r.status_code == 200
    assert r.json()["action"] == "none"
    assert stubs["ensured"] == 0


def test_broken_files_trigger_download(client, stubs):
    stubs["verify"] = (False, "缺少文件: Packet.dll")
    r = client.post("/api/mesh/repair").json()
    assert r["action"] == "download"
    assert "Packet.dll" in r["detail"]
    assert stubs["ensured"] == 0  # 文件坏时重连没意义, 不试


def test_healthy_files_reconnect(client, stubs):
    r = client.post("/api/mesh/repair").json()
    assert r["action"] == "reconnect"
    assert r["ok"] is True
    assert stubs["ensured"] == 1


def test_reconnect_failure_reports_detail(client, stubs):
    stubs["ok"] = False
    r = client.post("/api/mesh/repair").json()
    assert r["action"] == "reconnect"
    assert r["ok"] is False


def test_no_token_asks_login(client, stubs):
    stubs["token"] = ""
    r = client.post("/api/mesh/repair").json()
    assert r["action"] == "login"
    assert r["ok"] is False
