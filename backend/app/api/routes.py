"""API 路由 — Phase 0 仅 /health 与 /api/capabilities。"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from app import __version__
from app.data_providers.capabilities import detect_capabilities

router = APIRouter()


def _require_local(request: Request) -> None:
    """这两个端点在认证白名单里 (登录前要能下载组件), 所以必须自己按来源限本机/内网。

    桌面版后端监听 0.0.0.0 让网段邻居能连做种端点, 不限来源的话同网段任何人都能
    触发 25MB 下载。反向代理场景下真实客户端由 auth._client_ip 还原 (仅当直连
    peer 可信时采信 X-Forwarded-For), 与其它白名单端点同一套判据。
    """
    from app.api import auth as auth_api

    if not auth_api._is_local_network(auth_api._client_ip(request)):
        raise HTTPException(status_code=403, detail="仅本机或内网可访问")


def _read_cgroup_int(path: Path) -> int | None:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text or text == "max":
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _memory_snapshot() -> dict:
    """内存可观测性 (issue #516): 主进程 RSS + 系统可用 + cgroup v2 节流态。

    让外部看门狗在「服务活着但被 cgroup MemoryHigh 节流到假死」时有数可判,
    而不是只有 status=ok。
    """
    import psutil

    vm = psutil.virtual_memory()
    from app.services.memory_budget import memory_budget, windows_commit_bytes

    budget = memory_budget(vm)
    snap: dict[str, object] = {
        "rss_bytes": psutil.Process().memory_info().rss,
        "system_total_bytes": vm.total,
        "system_available_bytes": vm.available,
        "system_used_pct": vm.percent,
        "effective_total_bytes": budget.total_bytes,
        # 还能再分配多少 (Windows = 提交余量: 物理内存 + 页面文件)
        "effective_available_bytes": budget.available_bytes,
        # 物理可用 (缺了它新分配全进页面文件 → 整机变慢)
        "physical_available_bytes": budget.physical_available_bytes,
    }
    # Windows: 提交上限 = 物理内存 + 页面文件, 页面文件将满时物理还宽裕但分配
    # 已经在失败 —— 不报这两个数就看不出「虚拟内存」这一头。
    commit = windows_commit_bytes()
    if commit is not None:
        snap["commit_limit_bytes"] = commit[0]
        snap["commit_available_bytes"] = commit[1]
    cg = Path("/sys/fs/cgroup")
    if _read_cgroup_int(cg / "memory.current") is not None:
        snap["cgroup_current_bytes"] = _read_cgroup_int(cg / "memory.current")
        snap["cgroup_high_bytes"] = _read_cgroup_int(cg / "memory.high")
        snap["cgroup_max_bytes"] = _read_cgroup_int(cg / "memory.max")
        events: dict[str, int] = {}
        try:
            for line in (cg / "memory.events").read_text(encoding="utf-8").splitlines():
                parts = line.split()
                if len(parts) == 2:
                    try:
                        events[parts[0]] = int(parts[1])
                    except ValueError:
                        continue
        except OSError:
            pass
        if events:
            snap["cgroup_events"] = events
    return snap


@router.get("/health")
def health() -> dict:
    return {
        "status": "ok",
        "version": __version__,
        "memory": _memory_snapshot(),
    }


@router.get("/api/capabilities")
def capabilities() -> dict:
    """前端用来决定哪些功能可用、哪些灰显。"""
    capset = detect_capabilities()
    return {
        "capabilities": capset.to_dict(),
    }


@router.get("/api/mesh/status")
def mesh_status(request: Request) -> dict:
    """网段接入状态 —— 建网失败在 UI 上可见, 而不是只写日志。

    connected 以「本机是否真有 10.144.x 地址」为准 (实时探测), 不信上次结果:
    easytier-core 可能在两次调用之间崩掉。
    """
    _require_local(request)
    from app import mesh_bootstrap
    from app.services import component_download

    connected = mesh_bootstrap._tun_present()
    last = mesh_bootstrap.last_result()
    comp = component_download.status()
    return {
        "connected": connected,
        "ok": last.ok if last else None,
        "detail": last.detail if last else "",
        "core_present": mesh_bootstrap._core_binary() is not None,
        # 进程在跑但没拿到地址 ≠ 进程根本没起来, 两种故障的下一步完全不同,
        # 所以状态里要能分开看。
        "core_running": mesh_bootstrap._core_running(),
        # 运行组件按需下载 (安装包不再内置组网二进制)。
        # required=False (源码/Docker) 时前端不弹窗也不显示这一块。
        "component_required": comp["required"],
        "component_installed": comp["installed"],
        "downloading": comp["downloading"],
        "progress": comp["progress"],
        "download_error": comp["error"],
    }


@router.post("/api/mesh/component/install")
def mesh_component_install(request: Request) -> dict:
    """开始下载运行组件 (用户点「立即下载」)。后台下载, 用 status 轮询进度。"""
    _require_local(request)
    from app.services import component_download

    if component_download.installed():
        return {"ok": True, "detail": "已安装"}
    if not component_download.install_async():
        return {"ok": True, "detail": "正在下载"}
    return {"ok": True, "detail": "已开始下载"}


@router.post("/api/mesh/repair")
def mesh_repair(request: Request) -> dict:
    """一键修复: 校验本地文件 → 缺/坏就重下 → 文件齐了就重连。

    按「最省事的一步先做」排序: 文件坏了重连也没用 (core 起不来), 所以先
    校验文件; 文件齐全时重连一次即可, 不白白重下 25MB。返回 ``action`` 让
    前端知道接下来该轮询下载进度还是直接看连通状态。
    """
    _require_local(request)
    from app import mesh_bootstrap
    from app.services import component_download

    if not component_download.status()["required"]:
        return {"ok": True, "action": "none", "detail": "当前部署无需组网"}

    fine, reason = component_download.verify()
    if not fine:
        started = component_download.install_async()
        return {
            "ok": True,
            "action": "download",
            "detail": ("正在重新下载运行组件" if started else "正在下载") + f"（{reason}）",
        }

    from app.plugins.center.provider import center_token

    token = center_token()
    if not token:
        return {"ok": False, "action": "login", "detail": "未登录，无法换取网段配置"}
    result = mesh_bootstrap.ensure_mesh(token)
    return {
        "ok": result.ok,
        "action": "reconnect",
        "detail": result.detail if result.detail else ("已连接" if result.ok else "连接失败"),
    }


@router.post("/api/mesh/reconnect")
def mesh_reconnect() -> dict:
    """手动重试建网 (设置页「重试」)。

    同步执行: 失败时用户就在等结果, 且这是显式点击 —— 与启动/登录时的
    fire-and-forget 不同, 这里要把原因直接还给调用方。

    端点是 def 而非 async def: FastAPI 会把 def 端点丢进线程池, 25s 的 TUN
    轮询不会卡住事件循环。
    """
    from app import mesh_bootstrap
    from app.plugins.center.provider import center_token

    token = center_token()
    if not token:
        return {"ok": False, "detail": "未登录，无法换取网段配置"}
    result = mesh_bootstrap.ensure_mesh(token)
    return {"ok": result.ok, "detail": result.detail}
