"""/api/internal/* 本机取数端点测试。

Go 分发进程用这两个端点反向代理实时快照, 没有会话 cookie, 所以:
  - 路径在 auth 中间件白名单里 (否则一律 401);
  - 端点自己按 peer 地址校验, 非本机/内网 403;
  - 不在 api_gateway 规则表里, 持 Token 也调不动 (不进开放面)。
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import internal_raw


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    app = FastAPI()
    app.include_router(internal_raw.router)
    return TestClient(app)


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch):
    """替换取数实现, 测的是端点契约而不是上游源。"""
    calls: dict = {}

    def fake_realtime() -> list[dict]:
        calls["realtime"] = calls.get("realtime", 0) + 1
        return [{"symbol": "000001.SZ", "last_price": 10.2, "change_pct": 0.05}]

    def fake_depth5(symbols: list[str]) -> dict:
        calls["depth5"] = symbols
        return {s: {"asks": [[11.0, 100]], "bids": [[10.9, 200]],
                    "ask_volumes": [100], "bid_volumes": [200]} for s in symbols}

    monkeypatch.setattr(internal_raw.mirror_source, "read_realtime", fake_realtime)
    monkeypatch.setattr(internal_raw.mirror_source, "read_depth5", fake_depth5)
    return calls


def _as_local(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(internal_raw, "is_local_network", lambda host: True)


def _as_public(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(internal_raw, "is_local_network", lambda host: False)


def test_quote_raw_returns_snapshot(client, fakes, monkeypatch):
    _as_local(monkeypatch)
    r = client.get("/api/internal/quote-raw")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body[0]["symbol"] == "000001.SZ"
    assert body[0]["change_pct"] == 0.05  # 小数制不能在这里被改写


def test_depth_raw_parses_symbols(client, fakes, monkeypatch):
    _as_local(monkeypatch)
    r = client.get("/api/internal/depth-raw", params={"symbols": "A.SZ, B.SZ ,,"})
    assert r.status_code == 200, r.text
    assert fakes["depth5"] == ["A.SZ", "B.SZ"]
    assert set(r.json()) == {"A.SZ", "B.SZ"}


def test_depth_raw_empty_symbols(client, fakes, monkeypatch):
    _as_local(monkeypatch)
    r = client.get("/api/internal/depth-raw")
    assert r.status_code == 200
    assert r.json() == {}
    assert fakes["depth5"] == []


@pytest.mark.parametrize("path", ["/api/internal/quote-raw", "/api/internal/depth-raw"])
def test_non_local_is_forbidden(client, fakes, monkeypatch, path):
    _as_public(monkeypatch)
    r = client.get(path)
    assert r.status_code == 403
    # 拒绝必须发生在取数之前, 不能白打一次上游
    assert fakes == {}


def test_paths_are_whitelisted_and_not_open_surface():
    """白名单与开放面是两条独立约束, 一起断言防止改一处漏一处。"""
    from app.main import _AUTH_WHITELIST_EXACT, _AUTH_WHITELIST_PREFIX
    from app.services.api_gateway import required_scope

    # 精确路径白名单, 不能用 /api/internal/ 前缀 —— 前缀会让将来新增的内部
    # 端点默认绕过认证 (fail-open)。
    assert "/api/internal/" not in _AUTH_WHITELIST_PREFIX
    for path in ("/api/internal/quote-raw", "/api/internal/depth-raw"):
        assert path in _AUTH_WHITELIST_EXACT
        # 不在 _RULES → 持 API Token 调用被 403, 也不进 openapi 契约快照
        assert required_scope("GET", path) is None
