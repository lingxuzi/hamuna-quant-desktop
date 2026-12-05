"""同步前的网段门禁。

需求: 运行组件 / 组网进程 / 网段地址三者齐备才允许开始同步。
关键约束: 只在「桌面版 + 走网段中心」时生效 —— 源码 / Docker / 自建直连部署
没有组网组件, 拦它们等于把同步永久锁死。
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from app import mesh_bootstrap
from app.services import component_download, mesh_gate


@pytest.fixture
def env(monkeypatch):
    """默认: 需要组件 + 组件已装 + 网段已通。各用例按需改一项。"""
    state = {"required": True, "installed": True, "tun": True, "running": True}

    def _status() -> dict:
        return {"required": state["required"], "installed": state["installed"],
                "downloading": False, "progress": 0, "error": ""}

    monkeypatch.setattr(component_download, "status", _status)
    monkeypatch.setattr(mesh_bootstrap, "_tun_present", lambda: state["tun"])
    monkeypatch.setattr(mesh_bootstrap, "_core_running", lambda: state["running"])
    return state


def test_not_required_never_blocks(env):
    """源码 / Docker / 自建直连: 没组件也不拦。"""
    env.update(required=False, installed=False, tun=False, running=False)
    assert mesh_gate.blocked_reason() is None
    mesh_gate.require_mesh()


def test_ready_passes(env):
    assert mesh_gate.blocked_reason() is None


def test_missing_component_blocks(env):
    env["installed"] = False
    reason = mesh_gate.blocked_reason()
    assert reason and "运行组件" in reason
    assert "easytier" not in reason.lower(), "提示文案不出现组件名"


def test_core_not_running_blocks(env):
    env.update(tun=False, running=False)
    reason = mesh_gate.blocked_reason()
    assert reason and "组网进程" in reason


def test_running_without_address_blocks(env):
    env["tun"] = False
    reason = mesh_gate.blocked_reason()
    assert reason and "网段尚未接通" in reason


def test_require_mesh_raises_409(env):
    env["installed"] = False
    with pytest.raises(HTTPException) as exc:
        mesh_gate.require_mesh()
    assert exc.value.status_code == 409
