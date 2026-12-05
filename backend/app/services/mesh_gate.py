"""同步前置门禁 —— 走数据网段时, 运行组件 / 组网进程 / 网段地址三者齐备才放行。

为什么: 组件没装或网段没接通时, 同步任务会一路失败到超时, 用户只看到一句
「同步失败」, 不知道根因是网段没通。门禁把原因在任务创建之前就说清楚。

只在「桌面版 + 走网段中心」时生效 (component_download.status()["required"])。
源码 / Docker / 自建直连部署没有组网组件, 拦它们等于把同步永久锁死。
"""
from __future__ import annotations

import logging

from fastapi import HTTPException

logger = logging.getLogger(__name__)

# 提示文案会直接弹给用户 (toast), 不出现组件名。
_MISSING_COMPONENT = "运行组件尚未安装，无法连接数据服务。请重启应用完成下载后重试。"
_NO_PROCESS = "组网进程未运行，无法连接数据服务。请到设置页重新接入。"
_NO_ADDRESS = "数据网段尚未接通，无法连接数据服务。请稍后重试，或到设置页重新接入。"


def blocked_reason() -> str | None:
    """返回阻塞原因; None = 可以同步。

    判定顺序按「用户下一步该做什么」排: 组件缺失 → 重启下载; 进程没起来 →
    重新接入; 进程在跑但没拿到地址 → 再等一会儿。
    """
    from app import mesh_bootstrap
    from app.services import component_download

    st = component_download.status()
    if not st["required"]:
        return None
    if not st["installed"]:
        return _MISSING_COMPONENT
    if mesh_bootstrap._tun_present():
        return None
    return _NO_ADDRESS if mesh_bootstrap._core_running() else _NO_PROCESS


def require_mesh() -> None:
    """HTTP 同步入口用: 不满足就抛 409, 任务不创建。"""
    reason = blocked_reason()
    if reason is not None:
        logger.warning("同步被网段门禁拦下: %s", reason)
        raise HTTPException(status_code=409, detail=reason)
