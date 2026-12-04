"""网段自举：只测纯逻辑（配置写入、就绪判定、失败语义、提权分发）。

真实 TUN / 提权弹窗无法在 CI 里跑；这些分支靠 mock 覆盖调用契约。
"""
from __future__ import annotations

import os

from app import mesh_bootstrap as mb


from app.plugins.center.account_client import MeshConfig


CFG = {
    "network_name": "HMCZ-MESH",
    "network_secret": "s3cret-value",
    "peers": ["tcp://1.2.3.4:12010"],
    "ipv4": "10.144.1.18/16",
    "mtu": 1380,
}


def test_fetch_config_ok(monkeypatch):
    from app.plugins.center import account_client

    monkeypatch.setattr(
        account_client, "fetch_mesh",
        lambda key: MeshConfig("HMCZ-MESH", "s3cret-value",
                               ["tcp://1.2.3.4:12010"], "10.144.1.18/16"),
    )
    got = mb._fetch_config("key")
    assert got["network_name"] == "HMCZ-MESH"
    assert got["network_secret"] == "s3cret-value"
    assert got["peers"] == ["tcp://1.2.3.4:12010"]
    assert got["ipv4"] == "10.144.1.18/16"

def test_fetch_config_failure_returns_none(monkeypatch):
    from app.plugins.center import account_client

    monkeypatch.setattr(account_client, "fetch_mesh", lambda key: None)
    assert mb._fetch_config("key") is None

def test_fetch_config_requires_key(monkeypatch):
    assert mb._fetch_config("") is None

def test_write_conf_contains_fields_and_is_0600(tmp_path):
    p = mb._write_conf(CFG)
    try:
        text = p.read_text(encoding="utf-8")
        assert 'ipv4 = "10.144.1.18/16"' in text
        assert 'network_name = "HMCZ-MESH"' in text
        assert 'network_secret = "s3cret-value"' in text
        assert 'uri = "tcp://1.2.3.4:12010"' in text
        assert "mtu = 1380" in text
        assert "no_tun = false" in text
        if os.name != "nt":
            assert (p.stat().st_mode & 0o777) == 0o600
    finally:
        p.unlink(missing_ok=True)


def test_tun_present_parses_ip_output(monkeypatch):
    class R:
        stdout = "1: lo inet 127.0.0.1/8\n2: tun0 inet 10.144.1.18/16\n"

    monkeypatch.setattr(mb.subprocess, "run", lambda *a, **k: R())
    monkeypatch.setattr(mb.shutil, "which", lambda _: "/usr/sbin/ip")
    assert mb._tun_present() is True


def test_tun_absent(monkeypatch):
    class R:
        stdout = "1: lo inet 127.0.0.1/8\n2: eth0 inet 192.168.1.2/24\n"

    monkeypatch.setattr(mb.subprocess, "run", lambda *a, **k: R())
    monkeypatch.setattr(mb.shutil, "which", lambda _: "/usr/sbin/ip")
    assert mb._tun_present() is False


def test_ensure_mesh_already_ready_skips_everything(monkeypatch):
    monkeypatch.setattr(mb, "_tun_present", lambda: True)
    called = []
    monkeypatch.setattr(mb, "_core_binary", lambda: called.append("core") or None)
    r = mb.ensure_mesh("key")
    assert r.ok and "已在网段内" in r.detail
    assert called == []


def test_ensure_mesh_missing_binary(monkeypatch):
    monkeypatch.setattr(mb, "_tun_present", lambda: False)
    monkeypatch.setattr(mb, "_core_binary", lambda: None)
    r = mb.ensure_mesh("key")
    assert not r.ok and "easytier-core" in r.detail


def test_ensure_mesh_no_key(monkeypatch):
    monkeypatch.setattr(mb, "_tun_present", lambda: False)
    monkeypatch.setattr(mb, "_core_binary", lambda: mb.Path("/bin/true"))
    r = mb.ensure_mesh("")
    assert not r.ok and "未登录" in r.detail


def test_ensure_mesh_config_failure(monkeypatch):
    monkeypatch.setattr(mb, "_tun_present", lambda: False)
    monkeypatch.setattr(mb, "_core_binary", lambda: mb.Path("/bin/true"))
    monkeypatch.setattr(mb, "_fetch_config", lambda _k: None)
    r = mb.ensure_mesh("key")
    assert not r.ok and "无法获取网段配置" in r.detail


def test_ensure_mesh_elevation_cancelled(monkeypatch):
    monkeypatch.setattr(mb, "_tun_present", lambda: False)
    monkeypatch.setattr(mb, "_core_binary", lambda: mb.Path("/bin/true"))
    monkeypatch.setattr(mb, "_fetch_config", lambda _k: CFG)
    monkeypatch.setattr(mb, "_spawn_elevated", lambda *a: False)
    r = mb.ensure_mesh("key")
    assert not r.ok and "授权" in r.detail


def test_ensure_mesh_success(monkeypatch):
    state = {"n": 0}
    monkeypatch.setattr(mb, "_core_binary", lambda: mb.Path("/bin/true"))
    monkeypatch.setattr(mb, "_fetch_config", lambda _k: CFG)
    monkeypatch.setattr(mb, "_spawn_elevated", lambda *a: True)
    # 两次前置检查（锁外 + 锁内）+ 一次轮询: 第 3 次才就绪
    monkeypatch.setattr(mb, "_tun_present", lambda: state.__setitem__("n", state["n"] + 1) or state["n"] > 2)
    r = mb.ensure_mesh("key")
    assert r.ok and "10.144.1.18/16" in r.detail


def test_ensure_mesh_async_does_not_block(monkeypatch):
    """登录路径调它: 立刻返回, 建网在后台线程。"""
    import threading
    done = threading.Event()
    monkeypatch.setattr(mb, "ensure_mesh", lambda _k, _c=None: done.set() or mb.MeshResult(True, "ok"))
    mb.ensure_mesh_async("key")
    assert done.wait(2.0), "后台线程未在 2s 内执行"


def test_ensure_mesh_timeout(monkeypatch):
    monkeypatch.setattr(mb, "_core_binary", lambda: mb.Path("/bin/true"))
    monkeypatch.setattr(mb, "_fetch_config", lambda _k: CFG)
    monkeypatch.setattr(mb, "_spawn_elevated", lambda *a: True)
    monkeypatch.setattr(mb, "_tun_present", lambda: False)
    monkeypatch.setattr(mb, "_MESH_READY_TIMEOUT_S", 0.05)
    monkeypatch.setattr(mb, "_MESH_POLL_INTERVAL_S", 0.01)
    r = mb.ensure_mesh("key")
    assert not r.ok and "超时" in r.detail


def test_ensure_mesh_cleans_up_conf_file(monkeypatch, tmp_path):
    """无论成败，含密钥的临时配置都要删掉。"""
    created = []
    real_write = mb._write_conf

    def spy_write(cfg):
        p = real_write(cfg)
        created.append(p)
        return p

    monkeypatch.setattr(mb, "_write_conf", spy_write)
    monkeypatch.setattr(mb, "_tun_present", lambda: False)
    monkeypatch.setattr(mb, "_core_binary", lambda: mb.Path("/bin/true"))
    monkeypatch.setattr(mb, "_fetch_config", lambda _k: CFG)
    monkeypatch.setattr(mb, "_spawn_elevated", lambda *a: False)  # 失败分支
    r = mb.ensure_mesh("key")
    assert not r.ok
    assert created and not created[0].exists()
