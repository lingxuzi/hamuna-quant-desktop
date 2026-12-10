"""运行组件按需下载 —— 安装包不再内置组网二进制，首次使用时补齐。

为什么不在打包时内置:
  - 组网二进制约 25MB，且是杀软重点扫描的目标（Packet.dll 是 Npcap 组件、
    easytier-core 是无签名 PE）。打进安装包会让整个 Setup.exe 被判毒。
  - 大多数用户环境用不到组网（自建/单机部署），内置等于白付体积与误报代价。

何时需要下载: 桌面打包版（frozen）且本机缺少组件。源码/Docker 部署一律
required=False，不打扰用户。

组件放哪: ``data/components/easytier/``（用户数据目录，随应用数据保留，
覆盖安装不丢）。mesh_bootstrap 优先从这里找 core，找不到再退回安装包内置
目录（老版本安装包的兼容路径）。

发布侧: release.yml 的 manifest 作业把三个平台的组件打成 zip 连同清单
（sha256/size）上传到 R2 的 ``components/`` 下。zip 名带组件版本（长缓存），
清单固定名 ``mesh-{plat}.json``（短缓存）并给出 zip 的相对路径 —— 客户端
只认「装/没装」，组件升级随下次发布覆盖清单指向。
"""
from __future__ import annotations

import hashlib
import logging
import os
import sys
import threading
import zipfile
from pathlib import Path

logger = logging.getLogger(__name__)

# 每个平台所需的文件（与 release.yml 打包清单一致）：
# - easytier-core.exe 的静态导入里就有 Packet.dll，缺了进程起不来
# - wintun.dll 是 TUN 适配器驱动（运行时动态加载）
_REQUIRED = {
    "windows": ("easytier-core.exe", "wintun.dll", "Packet.dll"),
    "macos": ("easytier-core",),
    "linux": ("easytier-core",),
}
_CORE_NAME = {"windows": "easytier-core.exe", "macos": "easytier-core", "linux": "easytier-core"}

_STATE_LOCK = threading.Lock()
# progress: 0-100；下载完成后为 100，直到下一次安装重置
_STATE = {"downloading": False, "progress": 0, "error": ""}


def platform_key() -> str:
    """组件包的平台名，与 CI 发布侧的命名一致。"""
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def component_dir() -> Path:
    """组件安装目录。"""
    from app.config import settings

    return settings.data_dir / "components" / "easytier"


def required_files() -> tuple[str, ...]:
    return _REQUIRED[platform_key()]


def installed() -> bool:
    """组件文件是否齐全。"""
    d = component_dir()
    return all((d / name).is_file() for name in required_files())


def verify() -> tuple[bool, str]:
    """检查已装文件是否完整（「一键修复」的第一步）。

    installed() 只看文件在不在，看不出截断/换源失败留下的空壳。这里额外要求
    非空，且非 Windows 上 core 保留可执行位（zip 解压/手工拷贝常丢）。
    不比对 sha256: 清单只在下载时取，离线修复场景取不到，硬要求会让
    「文件明明能用」的情况被误判。
    """
    d = component_dir()
    files = required_files()
    missing = [n for n in files if not (d / n).is_file()]
    if missing:
        return False, f"缺少文件: {', '.join(missing)}"
    empty = [n for n in files if (d / n).stat().st_size == 0]
    if empty:
        return False, f"文件损坏: {', '.join(empty)}"
    if platform_key() != "windows":
        core = d / _CORE_NAME[platform_key()]
        if not os.access(core, os.X_OK):
            return False, "核心文件缺少执行权限"
    return True, ""


def _required() -> bool:
    """是否应该提示用户下载 —— 只有「桌面版 + 走网段中心」才需要。

    源码运行 / Docker 部署（自建单机）不弹。桌面版里用户显式配了自己的
    CENTER_URL（直连服务器、不走网段）时组网也用不上，同样不弹 —— 否则
    等于为一个用不到的能力强推 25MB 下载。
    """
    if not getattr(sys, "frozen", False):
        return False
    from app.config import settings

    # 默认中心在网段内（10.144.0.0/16）；非默认地址说明用户自选了直连路径。
    return (settings.center_url or "").startswith("http://10.144.")


def status() -> dict:
    with _STATE_LOCK:
        state = dict(_STATE)
    return {
        "required": _required(),
        "installed": installed(),
        **state,
    }


def ensure_installed() -> tuple[bool, str]:
    """同步确保组件已装好 —— 返回 (是否可用, 失败原因)。

    与 install_async 的区别: 这个不返回, 装完才退出。给开发脚本用 —— 异步下载
    线程是 daemon, 进程一退就跟着没了, 装完立刻建网的流程等不起。
    """
    ok, msg = verify()
    if ok:
        return True, ""
    try:
        _download_and_install()
    except Exception as exc:  # noqa: BLE001 — 失败原因交给调用方显示
        logger.warning("运行组件下载失败: %s", exc)
        return False, str(exc)
    ok, msg = verify()
    return (True, "") if ok else (False, msg)


def install_async() -> bool:
    """后台下载并安装组件。已在下载中返回 False。"""
    with _STATE_LOCK:
        if _STATE["downloading"]:
            return False
        _STATE.update(downloading=True, progress=0, error="")
    threading.Thread(target=_run, name="component-download", daemon=True).start()
    return True


def _run() -> None:
    try:
        _download_and_install()
        with _STATE_LOCK:
            _STATE["progress"] = 100
    except Exception as e:
        logger.exception("运行组件下载失败")
        with _STATE_LOCK:
            _STATE["error"] = str(e) or "下载失败"
        return
    finally:
        with _STATE_LOCK:
            _STATE["downloading"] = False

    # 组件刚装齐: 启动时那次建网必然因缺 core 失败过, 这里补建一次。
    # 前端不需要知道这件事 —— 装完自动接入, 设置页状态自然转成已接入。
    # 建网失败不影响下载结果 (状态已写回), 只记日志。
    try:
        from app.mesh_bootstrap import ensure_mesh_async
        from app.plugins.center.provider import center_token

        token = center_token()
        if token:
            ensure_mesh_async(token)
    except Exception:
        logger.exception("组件安装后自动建网失败")


def _set_progress(pct: int) -> None:
    with _STATE_LOCK:
        _STATE["progress"] = max(0, min(100, pct))


def _download_and_install() -> None:
    import httpx

    from app.config import settings

    base = (settings.update_base_url or "").rstrip("/")
    if not base:
        raise RuntimeError("未配置组件下载地址")

    plat = platform_key()
    want = _REQUIRED[plat]

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    tmp_zip = settings.data_dir / f".components-{plat}.zip"
    try:
        # 先取清单（体积小），拿到 sha256 再下 zip —— 下载中断/被投毒都能挡。
        with httpx.Client(timeout=httpx.Timeout(connect=10, read=30, write=10, pool=10),
                          follow_redirects=True) as client:
            m = client.get(f"{base}/components/mesh-{plat}.json")
            m.raise_for_status()
            manifest = m.json()
            sha_expected = str(manifest.get("sha256") or "")
            size_expected = int(manifest.get("size") or 0)
            if not sha_expected:
                raise RuntimeError("组件清单缺少校验信息")
            # 清单给的是相对基址的路径 (zip 文件名带组件版本, 便于长期缓存)；
            # 缺字段时退回固定名, 兼容手工布置的镜像。
            zip_path = str(manifest.get("path") or f"components/mesh-{plat}.zip")

            h = hashlib.sha256()
            done = 0
            with client.stream("GET", f"{base}/{zip_path}") as r:
                r.raise_for_status()
                total = int(r.headers.get("content-length") or size_expected or 0)
                with tmp_zip.open("wb") as f:
                    for chunk in r.iter_bytes(64 * 1024):
                        f.write(chunk)
                        h.update(chunk)
                        done += len(chunk)
                        if total:
                            # 只分配到 95%：解压安装还要一点时间，100% 留给真正可用
                            _set_progress(int(done * 95 / total))

        if h.hexdigest() != sha_expected:
            raise RuntimeError("组件校验失败，请重试")
        if size_expected and done != size_expected:
            raise RuntimeError("组件下载不完整，请重试")

        # 只提取清单内的文件（不接受 zip 里多余条目，避免路径穿越/夹带）。
        dest = component_dir()
        dest.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(tmp_zip) as z:
            names = {info.filename.replace("\\", "/").split("/")[-1]: info for info in z.infolist()}
            missing = [n for n in want if n not in names]
            if missing:
                raise RuntimeError(f"组件包缺少文件: {', '.join(missing)}")
            for name in want:
                with z.open(names[name]) as src, (dest / name).open("wb") as out:
                    out.write(src.read())
        if plat != "windows":
            os.chmod(dest / _CORE_NAME[plat], 0o755)  # zip 不保留可执行位
        if plat == "macos":
            # Apple Silicon 内核要求所有可执行文件带签名 (ad-hoc 即可)。
            # 下载来的 Mach-O 没有签名, 不补的话进程被内核直接杀掉。
            import subprocess

            subprocess.run(
                ["codesign", "--force", "--sign", "-", str(dest / _CORE_NAME[plat])],
                capture_output=True, timeout=60,
            )
        logger.info("运行组件安装完成: %s", dest)
    finally:
        tmp_zip.unlink(missing_ok=True)
