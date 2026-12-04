"""网段自举 —— 桌面客户端零命令接入 EasyTier 新网段。

流程（Windows/macOS/Linux 同一套）：
  1. 读安装包里随附的 easytier-core 与 TUN 驱动（Windows 还要 wintun.dll）
  2. 从 tracker 换入网配置（凭登录拿到的 api_key），拿到 network_secret / peers / IPv4
  3. 弹窗提权（Windows UAC / macOS 授权框 / Linux pkexec）起 easytier-core
  4. 等本机 TUN 出现 10.144.x 地址，返回给 desktop.py 再去连中心

为什么必须提权：建 TUN 设备需要 CAP_NET_ADMIN / 管理员。这是操作系统层面的
限制，不是实现偷懒。用户看到一次弹窗，之后每次启动都复用已通过的规则（Windows
的计划任务 / macOS 的 launchd 项 / Linux 的 polkit 规则）。

失败语义：任何一步失败都不抛异常到主流程，返回 (None, 原因)；调用方继续起
后端，用户在设置页手动填中心地址即可 —— 不让组网把整个应用拖死。
"""
from __future__ import annotations

import logging
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import NamedTuple

logger = logging.getLogger(__name__)

# 网段就绪判定：本机 TUN 上出现该前缀的地址。
_MESH_PREFIX = "10.144."
_MESH_READY_TIMEOUT_S = 25.0
_MESH_POLL_INTERVAL_S = 0.5



class MeshResult(NamedTuple):
    ok: bool
    detail: str


def _bundle_root() -> Path:
    """安装包里 easytier 资源所在目录。

    PyInstaller onedir: 资源在 _internal/easytier/ 下（见 packaging/hquant.spec）。
    开发模式: 仓库根 packaging/easytier/。
    """
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "easytier"  # type: ignore[attr-defined]
    return Path(__file__).resolve().parents[2] / "packaging" / "easytier"


def _core_binary() -> Path | None:
    name = "easytier-core.exe" if sys.platform == "win32" else "easytier-core"
    p = _bundle_root() / name
    return p if p.exists() else None


def _tun_present() -> bool:
    """本机是否已有网段地址（TUN 已建且路由就绪）。"""
    try:
        if sys.platform == "win32":
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "(Get-NetIPAddress -AddressFamily IPv4).IPAddress"],
                capture_output=True, text=True, timeout=8,
            ).stdout
        else:
            out = subprocess.run(
                ["ip", "-4", "-o", "addr", "show"] if shutil.which("ip")
                else ["ifconfig"],
                capture_output=True, text=True, timeout=8,
            ).stdout
    except Exception:  # noqa: BLE001
        return False
    # Windows 输出就是纯 IP 列表，一行一个。
    if sys.platform == "win32":
        return any(line.strip().startswith(_MESH_PREFIX) for line in out.splitlines())
    # ip 输出形如 `2: tun0    inet 10.144.1.18/16 brd ...`，
    # ifconfig 是 `        inet 10.144.1.18  netmask ...`；只认 inet 后面那个字段，
    # 不要拿行首的第 2 列（那是接口名）。
    for line in out.splitlines():
        parts = line.split()
        for i, tok in enumerate(parts[:-1]):
            if tok == "inet" and parts[i + 1].startswith(_MESH_PREFIX):
                return True
    return False


def _fetch_config(api_key: str) -> dict | None:
    """凭落盘的 api_key 从 tracker 换网段配置。失败返回 None（不抛）。

    登录响应里本来就带一份配置; 这里覆盖「TUN 掉线 / 换了台机器但 secrets.json
    还在」的自愈路径。配置只在内存里流转, 不落盘。
    """
    from app.plugins.center.account_client import fetch_mesh

    if not api_key:
        return None
    cfg = fetch_mesh(api_key)
    if cfg is None:
        return None
    return {
        "network_name": cfg.network_name,
        "network_secret": cfg.network_secret,
        "peers": cfg.peers,
        "ipv4": cfg.ipv4,
        "mtu": cfg.mtu,
    }

def _write_conf(cfg: dict) -> Path:
    """把配置写成 easytier-core 的 toml（0600，含密钥）。"""
    fd, path = tempfile.mkstemp(prefix="hquant-mesh-", suffix=".toml")
    lines = [
        f'hostname = "{platform.node() or "hquant-client"}"',
        'instance_name = "hquant"',
        "dhcp = false",
        f'ipv4 = "{cfg["ipv4"]}"',
        "listeners = []",
        "exit_nodes = []",
        "",
    ]
    for peer in cfg["peers"]:
        lines += ["[[peer]]", f'uri = "{peer}"', ""]
    lines += [
        "[network_identity]",
        f'network_name = "{cfg["network_name"]}"',
        f'network_secret = "{cfg["network_secret"]}"',
        "",
        "[flags]",
        'default_protocol = "udp"',
        'dev_name = "hquant0"',
        "enable_encryption = true",
        "enable_ipv6 = false",
        f'mtu = {cfg.get("mtu", 1380)}',
        "no_tun = false",
        "use_smoltcp = false",
        "",
    ]
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    os.chmod(path, 0o600)
    return Path(path)


def _spawn_elevated(core: Path, conf: Path) -> bool:
    """以提权方式启动 easytier-core（后台常驻）。返回是否成功发起。"""
    if sys.platform == "win32":
        # Start-Process -Verb RunAs 触发 UAC。窗口隐藏，进程独立于桌面应用。
        ps = (
            f"Start-Process -FilePath '{core}' -ArgumentList '-c','{conf}' "
            f"-Verb RunAs -WindowStyle Hidden"
        )
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, text=True, timeout=60)
        return r.returncode == 0
    if sys.platform == "darwin":
        # osascript 管理员授权，后台不占终端。nohup 防 shell 退出时把子进程带走。
        script = (f'do shell script "nohup {core} -c {conf} > /dev/null 2>&1 &" '
                  f'with administrator privileges')
        r = subprocess.run(["osascript", "-e", script],
                           capture_output=True, text=True, timeout=120)
        return r.returncode == 0
    # Linux: 优先 pkexec（图形授权框），否则 sudo -n（已配免密时可用）。
    # 必须 setsid + 后台: easytier-core 无 daemon 参数, 前台跑会一直阻塞调用方
    # 且随父进程退出被回收。setsid 脱离会话后与桌面应用生命周期解耦。
    cmd = f"setsid {core} -c {conf} >/dev/null 2>&1 < /dev/null &"
    if shutil.which("pkexec"):
        r = subprocess.run(["pkexec", "/bin/sh", "-c", cmd],
                           capture_output=True, text=True, timeout=120)
        return r.returncode == 0
    r = subprocess.run(["sudo", "-n", "/bin/sh", "-c", cmd],
                       capture_output=True, text=True, timeout=30)
    return r.returncode == 0


def _join_mesh(api_key: str, cfg: dict | None = None) -> MeshResult:
    """实际建立网段连接。调用方负责去重，本函数可并发安全但会重复起进程。

    cfg 由调用方从登录响应直接传入时省一次 tracker 往返; 缺省则凭 key 现取。
    """
    core = _core_binary()
    if core is None:
        return MeshResult(False, "安装包缺少 easytier-core 组件")

    if cfg is None:
        cfg = _fetch_config(api_key)
    if cfg is None:
        return MeshResult(False, "无法获取网段配置（检查网络或登录状态）")

    conf_path = _write_conf(cfg)
    try:
        if not _spawn_elevated(core, conf_path):
            return MeshResult(False, "用户取消了授权，或系统拒绝提权启动")
        deadline = time.monotonic() + _MESH_READY_TIMEOUT_S
        while time.monotonic() < deadline:
            if _tun_present():
                logger.info("网段就绪: %s", cfg["ipv4"])
                return MeshResult(True, f"已接入 {cfg['ipv4']}")
            time.sleep(_MESH_POLL_INTERVAL_S)
        return MeshResult(False, "网段连接超时（25s 内未获得地址）")
    finally:
        # 配置只在启动时用一次；进程已把内容读进内存，删掉不留密钥残片。
        conf_path.unlink(missing_ok=True)


# 同一时刻只允许一个建网流程：启动时一次 + 首次登录成功后一次，两者可能撞车。
# 否则会弹两次授权、起两个 easytier-core 抢同一个 TUN 名。
_JOIN_LOCK = threading.Lock()


def ensure_mesh(api_key: str, cfg: dict | None = None) -> MeshResult:
    """确保本机在网段里。已就绪直接返回；否则换配置 → 提权起进程 → 等 IP。"""
    if _tun_present():
        return MeshResult(True, "已在网段内")
    if not api_key:
        return MeshResult(False, "未登录，无法换取网段配置")
    with _JOIN_LOCK:
        # 等锁期间另一个流程可能已经建好网。
        if _tun_present():
            return MeshResult(True, "已在网段内")
        return _join_mesh(api_key, cfg)


def ensure_mesh_async(api_key: str, cfg: dict | None = None) -> None:
    """后台建网，不阻塞调用方（登录响应不能等 25s 的 TUN 轮询）。"""

    def _run() -> None:
        result = ensure_mesh(api_key, cfg)
        if not result.ok:
            logger.warning("网段未接入: %s", result.detail)

    threading.Thread(target=_run, name="mesh-bootstrap", daemon=True).start()
