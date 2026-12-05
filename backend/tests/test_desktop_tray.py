"""系统托盘 — 关窗收托盘 / 托盘退出真退出 / 二次启动唤起。

不起真实 pystray 消息循环 (测试机未必有桌面环境), 用假 pystray 模块 +
假窗口验证接线: closing 事件返回值约定 (False=取消关闭)、退出标志、
唤起信号文件、图标起不来时的降级。
"""
from __future__ import annotations

import sys
import time
import types

import pytest

import app.desktop_tray as tray_mod
from app.config import settings


class FakeEvents:
    def __init__(self):
        self.closing: list = []

    def __getattr__(self, name):
        raise AttributeError(name)


class ClosingEvent:
    """模拟 pywebview Event: += 订阅, 返回 False 的处理器表示「取消关闭」。"""

    def __init__(self):
        self.items: list = []

    def __iadd__(self, fn):
        self.items.append(fn)
        return self

    def __isub__(self, fn):
        self.items.remove(fn)
        return self

    def fire(self) -> bool:
        """返回 True = 真关闭 (无人拦截)。"""
        values = [fn() for fn in self.items]
        return False not in values


class FakeWindow:
    def __init__(self):
        self.events = types.SimpleNamespace(closing=ClosingEvent())
        self.shown = []
        self.hidden = []
        self.destroyed = []

    def show(self):
        self.shown.append(True)

    def hide(self):
        self.hidden.append(True)

    def destroy(self):
        self.destroyed.append(True)


def _fake_pystray(monkeypatch, *, run_detached=True):
    started = []
    stopped = []

    class FakeIcon:
        def __init__(self, name, icon, title, menu=None):
            self.name = name
            self.title = title
            self.menu = menu
            self.visible = True  # 就绪即显示 (真实 pystray 由 setup 线程置位)

        def run_detached(self, setup=None):
            if not run_detached:
                raise RuntimeError("no detached")
            started.append(self)

        def run(self, setup=None):
            started.append(self)

        def stop(self):
            stopped.append(self)

    def menu(*items):
        return items

    menu.SEPARATOR = object()
    fake = types.SimpleNamespace(
        Icon=FakeIcon, Menu=menu, MenuItem=lambda *a, **k: a[0]
    )
    monkeypatch.setitem(sys.modules, "pystray", fake)
    return started, stopped


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path, raising=False)
    return tmp_path


def test_close_hides_window_and_cancels_close(data_dir, monkeypatch):
    _fake_pystray(monkeypatch)
    window = FakeWindow()

    tray = tray_mod.attach(window, "H-Quant")
    assert tray is not None
    assert tray_mod.activate_file() == data_dir / ".desktop.activate"

    assert window.events.closing.fire() is False  # 取消关闭
    assert window.hidden == [True]
    assert window.destroyed == []
    tray.stop()


def test_quit_from_tray_really_closes(data_dir, monkeypatch):
    _fake_pystray(monkeypatch)
    window = FakeWindow()
    tray = tray_mod.attach(window, "H-Quant")

    tray._on_quit()

    assert tray.quitting is True
    assert window.destroyed == [True]
    assert window.events.closing.fire() is True  # 这次是真关闭, 不再拦截
    tray.stop()


def test_close_passes_through_when_icon_not_visible(data_dir, monkeypatch):
    """图标没真正显示 (后端初始化慢/失败) 时藏窗等于把窗口弄丢, 必须放行关闭。"""
    started, _ = _fake_pystray(monkeypatch)
    window = FakeWindow()
    tray = tray_mod.attach(window, "H-Quant")
    started[0].visible = False  # 消息循环起来了但图标还没显示
    assert window.events.closing.fire() is True
    assert window.hidden == []
    started[0].visible = True  # 让 stop() 不必等到超时
    tray.stop()


def test_hide_failure_does_not_trap_window(data_dir, monkeypatch):
    """窗口藏不住 (GUI 已经半死) 时必须放行关闭, 否则窗口关不掉也看不见。"""
    _fake_pystray(monkeypatch)
    window = FakeWindow()

    def boom():
        raise RuntimeError("gui gone")

    window.hide = boom
    tray = tray_mod.attach(window, "H-Quant")
    assert window.events.closing.fire() is True
    tray.stop()


def test_icon_unavailable_falls_back_to_close(data_dir, monkeypatch):
    """pystray 起不来 (缺依赖/无桌面环境): 不注册拦截, 维持关窗即退出。"""
    monkeypatch.setitem(sys.modules, "pystray", None)  # import 直接失败

    window = FakeWindow()
    assert tray_mod.attach(window, "H-Quant") is None
    assert window.events.closing.items == []  # 拦截已摘干净
    assert window.events.closing.fire() is True


def test_window_without_events_degrades(data_dir, monkeypatch):
    _fake_pystray(monkeypatch)
    assert tray_mod.attach(object(), "H-Quant") is None


def test_second_launch_brings_window_back(data_dir, monkeypatch):
    """收在托盘里时用户再双击 exe: 新进程写信号文件, 老进程 1s 内亮窗。"""
    _fake_pystray(monkeypatch)
    window = FakeWindow()
    tray = tray_mod.Tray(window, "H-Quant", poll_interval=0.02)
    assert tray.start()

    tray_mod.request_activate()
    deadline = time.monotonic() + 2.0
    while not window.shown and time.monotonic() < deadline:
        time.sleep(0.01)

    assert window.shown == [True]
    assert not tray_mod.activate_file().exists()  # 信号消费后清掉
    tray.stop()


def test_stale_activate_file_ignored(data_dir, monkeypatch):
    """上次强退残留的唤起信号不得在新进程启动时弹一次窗口。"""
    _fake_pystray(monkeypatch)
    tray_mod.activate_file().touch()
    window = FakeWindow()
    tray = tray_mod.Tray(window, "H-Quant", poll_interval=0.02)
    assert tray.start()
    time.sleep(0.1)
    assert not tray_mod.activate_file().exists()
    assert window.shown == []
    tray.stop()
