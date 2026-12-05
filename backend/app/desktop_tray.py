"""系统托盘 — 关闭窗口只是收进托盘, 托盘菜单「退出」才真正结束进程。

为什么单独成模块: desktop.py 负责启动/更新/退出编排; 托盘的难点全在线程
模型 (pystray 自建消息循环线程, pywebview 的 closing 事件在各自 GUI 线程
同步触发, 两边互调), 混在一起既难读也难测。这里只认识「一个窗口对象」,
不 import webview, 单测用假对象即可覆盖全部接线。

失败即降级: 建不起来 (无桌面环境 / pystray 缺失 / 图标读不到) 返回 None,
_open_window 维持「关窗即退出」的旧行为 —— 托盘是便利, 不是可用性前提。

二次启动唤起: 应用收在托盘里时用户再双击一次 exe, 单实例锁会拒绝新进程。
新进程往 activate 文件点一下, 本进程的看门狗线程看到就把窗口叫出来,
否则用户看到的是「双击没反应」。
"""
from __future__ import annotations

import contextlib
import logging
import sys
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _data_dir() -> Path:
    from app.config import settings

    return settings.data_dir


def activate_file() -> Path:
    """二次启动的唤起信号文件 (跨平台零 IPC 依赖, 看门狗 1s 内响应)。"""
    return _data_dir() / ".desktop.activate"


def request_activate() -> None:
    """第二次启动时调用: 通知已运行的实例把窗口亮出来。

    信号是锦上添花 —— 写不进去 (只读目录等) 也不能让二次启动卡在异常上。
    """
    try:
        activate_file().touch()
    except OSError:
        logger.warning("写入唤起信号失败", exc_info=True)


def _icon_path() -> Path:
    """托盘图标: frozen 读 _MEIPASS/brand (hquant.spec 打进 datas),
    开发模式读仓库根 brand/。"""
    if getattr(sys, "frozen", False):
        base = Path(sys._MEIPASS)  # type: ignore[attr-defined]
    else:
        # backend/app/desktop_tray.py 上溯两级 = 项目根
        base = Path(__file__).resolve().parents[2]
    return base / "brand" / "icon.ico"


class Tray:
    """托盘图标 + 「关窗收托盘」拦截。由 attach() 创建, 失败不会存在。"""

    def __init__(self, window: Any, app_name: str, *, poll_interval: float = 1.0) -> None:
        self._window = window
        self._app_name = app_name
        self._poll_interval = poll_interval
        self._icon: Any = None
        self._quitting = threading.Event()
        self._stopped = threading.Event()

    @property
    def quitting(self) -> bool:
        return self._quitting.is_set()

    def start(self) -> bool:
        try:
            import pystray
            from PIL import Image

            # 读完即释放文件句柄 (Windows 上句柄会锁文件, _MEIPASS 退出时
            # 要整个删除, 锁着容易出清理失败)。
            with Image.open(_icon_path()) as im:
                image = im.copy()

            icon = pystray.Icon(
                "hquant",
                image,
                self._app_name,
                menu=pystray.Menu(
                    pystray.MenuItem("打开主界面", self._on_show, default=True),
                    pystray.Menu.SEPARATOR,
                    pystray.MenuItem("退出", self._on_quit),
                ),
            )
            if sys.platform in ("win32", "darwin"):
                # win32: 后端自建消息循环线程; darwin: 复用 webview 的
                # NSApplication 主循环 (AppKit 只允许主线程)。
                icon.run_detached()
            else:
                # Linux 的 xorg/gtk 后端没有可用的 run_detached
                # (xorg 的实现还会把 setup 线程起两遍), 用 pystray FAQ 的
                # 普通线程跑 run() 模式。
                threading.Thread(target=icon.run, name="tray-icon", daemon=True).start()
        except Exception:  # noqa: BLE001
            # pystray 各后端失败方式五花八门 (缺依赖/无桌面/图标坏), 一律降级
            logger.warning("系统托盘不可用, 关窗将直接退出", exc_info=True)
            return False
        self._icon = icon
        # 上次退出前残留的唤起信号 (例如上次是更新流程强退的) 不该
        # 在本进程一起来就弹一次窗口。
        with contextlib.suppress(OSError):
            activate_file().unlink(missing_ok=True)
        threading.Thread(target=self._watch_activate, name="tray-activate", daemon=True).start()
        logger.info("系统托盘已启用: 关闭窗口后仍在后台运行")
        return True

    def _watch_activate(self) -> None:
        path = activate_file()
        while not self._stopped.wait(self._poll_interval):
            if not path.exists():
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.warning("清理唤起信号失败: %s", path)
            self._show_window()

    # pystray 菜单回调可能带 (icon, item) 参数; 用 *_ 吞掉
    def _on_show(self, *_: Any) -> None:
        self._show_window()

    def _show_window(self) -> None:
        try:
            self._window.show()
        except Exception:
            logger.exception("唤出主窗口失败")

    def _on_quit(self, *_: Any) -> None:
        # 先置标志再关窗: closing 处理器据它决定「这次是真关闭」。
        # 图标不在这里摘 —— webview.start() 返回后由 _open_window 统一 stop,
        # 避免在 pystray 自己的回调里停它自己的消息循环。
        self._quitting.set()
        try:
            self._window.destroy()
        except Exception:
            logger.exception("从托盘退出失败")

    def on_closing(self) -> bool:
        """pywebview closing 事件的返回值约定: 返回 False = 取消关闭。"""
        if self._quitting.is_set() or self._icon is None or not self._icon.visible:
            # 不拦截: 托盘退出, 或图标尚未真正显示 (后端初始化失败/慢),
            # 此时藏窗等于把窗口弄丢 —— 用户没有入口再叫回来。
            return True
        try:
            self._window.hide()
        except Exception:
            # 藏不住就别拦关闭: 拦下来只会变成一个关不掉又看不见的窗口
            logger.exception("收进托盘失败, 关闭继续")
            return True
        return False

    def stop(self) -> None:
        self._stopped.set()
        icon = self._icon
        if icon is None:
            return
        try:
            # pystray 的 stop() 在图标就绪 (_running) 前是空操作, 而它的消息
            # 循环线程是非 daemon 的 —— 窗口秒关时直接 stop 会留下一个永远
            # 不结束的线程把进程挂住。先等它 ready (visible 置位) 再停。
            deadline = time.monotonic() + 3.0
            while not icon.visible and time.monotonic() < deadline:
                time.sleep(0.02)
            icon.stop()
        except Exception:  # 停止失败不影响进程退出流程 (logger.exception 已记录)
            logger.exception("停止托盘图标失败")


def attach(window: Any, app_name: str) -> Tray | None:
    """给主窗口接上托盘: 关窗收托盘, 托盘「退出」真退出。

    先注册关闭拦截再启动图标: 图标起不来就把拦截摘掉, 不留一个「关不掉」
    的窗口; 图标就绪前的毫秒级空档里按旧行为关闭 (on_closing 检查 _icon)。
    """
    tray = Tray(window, app_name)
    try:
        window.events.closing += tray.on_closing
    except Exception:  # noqa: BLE001
        logger.warning("窗口不支持关闭拦截, 没有系统托盘", exc_info=True)
        return None
    if not tray.start():
        try:
            window.events.closing -= tray.on_closing
        except Exception:
            logger.exception("移除关闭拦截失败")
        return None
    return tray
