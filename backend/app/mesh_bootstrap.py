"""网段自举 —— 桌面客户端零命令接入 EasyTier 新网段。

流程（Windows/macOS/Linux 同一套）：
  1. 读安装包里随附的 easytier-core 与配套库（Windows 需要 wintun.dll 与
     Packet.dll —— 后者是 easytier-core.exe 的静态导入，缺了进程起不来）
  2. 从 tracker 换入网配置（凭登录拿到的 api_key），拿到 network_secret / peers / IPv4
  3. 弹窗提权（Windows UAC / macOS 授权框 / Linux pkexec）起 easytier-core
  4. 等本机 TUN 出现 10.144.x 地址，返回给 desktop.py 再去连中心

为什么必须提权：建 TUN 设备需要 CAP_NET_ADMIN / 管理员。这是操作系统层面的
限制，不是实现偷懒。用户看到一次弹窗，之后每次启动都复用已通过的规则（Windows
的计划任务 / macOS 的 launchd 项 / Linux 的 polkit 规则）。

失败语义：任何一步失败都不抛异常到主流程，返回 MeshResult(ok=False, detail=原因)；
调用方继续起后端，用户在设置页手动填中心地址即可 —— 不让组网把整个应用拖死。

可诊断性：easytier-core 是提权后的独立进程，父进程拿不到它的 stderr。所以启动
时做两件事：`--file-log-dir` 让它自己落日志，console 输出重定向到
data/logs/easytier/console.log。失败时把日志尾部拼进 detail —— 否则「进程起来了
但没连上」永远只剩一句「超时」，现场无从判断是 secret 错、peer 不通还是 TUN
没建起来。console.log 是必需的：easytier 的文件日志异步刷盘，进程因建不出 TUN
立刻退出时 easytier.log 是 0 字节，真正的原因只在 stdout。
"""
from __future__ import annotations

import logging
import os
import platform
import shlex
import shutil
import socket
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
# 60s 而不是 25s: Windows 首次运行要先装 wintun 驱动再建适配器, 实测这一步
# 在冷启动 + 杀软扫描下能吃掉二三十秒; UAC 授权框的等待时间也计入这里。
# 超时不再等于失败 —— 提权进程还活着时它会继续启动, 状态端点会自动转成已接入。
_MESH_READY_TIMEOUT_S = 60.0
_MESH_POLL_INTERVAL_S = 0.5
# easytier 自写日志的尾部最多带多少行到失败原因里 (够看出握手/TUN 哪步断的)
_LOG_TAIL_LINES = 8
# console.log 单份上限, 超了 spawn 前挪成 .1 (只留上一份)。
_CONSOLE_LOG_MAX_BYTES = 1024 * 1024
# 多网卡机器 (WSL/Docker/VMware/APIPA) 上 easytier 会为每个本地地址试连每个
# peer, 绑不上的都记一条 ERROR —— 上游设计噪音, 不代表会话失败 (握手往往已经
# 成功)。拼进失败原因时滤掉, 否则真正的 TUN/握手错误会被挤出尾部。
_LOG_NOISE = ("bind addr fail",)

# Windows 提权批处理正文, 按字节写死。
#
# 必须用 bytes + write_bytes: Path.write_text 在 Windows 上默认 newline=None,
# 会把字符串里每个 "\n" 再翻译成 os.linesep —— 源码里已经写了 "\r\n", 落盘
# 就成了 "\r\r\n"。多出来的那个 CR 让 cmd.exe 解析批处理行时行为异常,
# 整份 run.cmd 一行都没执行 (连 console.log 的重定向都没建出来), 现场只剩
# 「60s 超时 + (无日志)」。实测: 源码 155 字节 → 落盘 157 字节。
#
# 行尾必须是真 CRLF: cmd.exe 按 CRLF 切批处理行, 纯 LF 会把后续行并进上一行。
# 正文保持纯 ASCII (路径全靠 %~N 取), 中文安装路径按代码页会变乱码。
_WIN_RUN_CMD = (
    b"@echo off\r\n"
    b'>"%~5" echo [1]"%~1" [2]"%~2" [3]"%~3" [4]"%~4"\r\n'
    b'if exist "%~1" (>>"%~5" echo CORE_EXISTS=yes) '
    b'else (>>"%~5" echo CORE_EXISTS=no)\r\n'
    b'"%~1" --config-file "%~2" --file-log-dir "%~3" '
    b"--console-log-level warn --file-log-level info "
    b"--file-log-size 1 --file-log-count 5 "
    b'>"%~4" 2>&1\r\n'
    b'>>"%~5" echo EXIT_CODE=%ERRORLEVEL%\r\n'
)

# 最近一次建网结果, 供 /api/mesh/status 与设置页展示。
# 进程级单例: 登录路径 (后台线程) 写, 状态端点读。
_LAST: MeshResult | None = None
_LAST_LOCK = threading.Lock()


class MeshResult(NamedTuple):
    ok: bool
    detail: str


def last_result() -> MeshResult | None:
    """最近一次建网结果; 进程启动后从未尝试过则 None。"""
    with _LAST_LOCK:
        return _LAST


def _set_last(result: MeshResult) -> MeshResult:
    global _LAST
    with _LAST_LOCK:
        _LAST = result
    return result


def _bundle_root() -> Path:
    """easytier 组件所在目录，按优先级找。

    1. ``data/components/easytier/`` —— 首次使用按需下载到这里（主路径）。
       安装包不再内置约 25MB 的组网二进制：它是杀软误报的主因（Packet.dll
       是 Npcap 组件、easytier-core 无签名），而且多数用户环境用不到组网。
    2. PyInstaller 内置目录 —— 老版本安装包的兼容路径（_MEIPASS/easytier）。
    3. 开发模式: 仓库根 packaging/easytier/。

    ``_core_binary`` 按顺序取第一个真实存在 core 的目录。
    """
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "easytier"  # type: ignore[attr-defined]
    return Path(__file__).resolve().parents[2] / "packaging" / "easytier"


def _component_root() -> Path:
    """按需下载的组件目录（用户数据目录下，覆盖安装不丢）。"""
    from app.config import settings

    return settings.data_dir / "components" / "easytier"


def _core_binary() -> Path | None:
    name = "easytier-core.exe" if sys.platform == "win32" else "easytier-core"
    for root in (_component_root(), _bundle_root()):
        p = root / name
        if p.exists():
            return p
    return None


# Windows 上 easytier-core.exe 启动时必须同目录就位的库。
# Packet.dll 是 exe 的静态导入 (PE 导入表实测 11 个符号, 无延迟加载表):
# 缺了它 Windows 加载器在进 main 之前就弹系统错误框, 我们只能看到超时 ——
# 所以要在 spawn 前自己检查, 把「缺哪个文件」直接还给用户。
_WIN_REQUIRED_DLLS = ("Packet.dll", "wintun.dll")


def _missing_deps(core: Path) -> list[str]:
    """返回 easytier-core 缺失的必需库名 (仅 Windows 有额外依赖)。"""
    if sys.platform != "win32":
        return []
    return [d for d in _WIN_REQUIRED_DLLS if not (core.parent / d).exists()]


def _log_dir() -> Path:
    """easytier-core 自写日志目录 (data/logs/easytier/)。

    easytier 要求目录已存在, 不会自己建。
    """
    from app.config import settings

    d = settings.data_dir / "logs" / "easytier"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _console_log() -> Path:
    """提权进程的 stdout/stderr 落点。

    easytier 的文件日志是异步缓冲的: 进程因 TUN 建不起来立刻退出时, 它的
    easytier.log 是 0 字节, 真正的原因 (「Operation not permitted」) 只出现在
    stdout 上。所以 Windows 上额外把 console 输出重定向到这个文件。
    """
    return _log_dir() / "console.log"


def _read_tail(path: Path, limit: int) -> str:
    """读文件最后 limit 个非空、非噪音行, 拼成一行; 读不到返回空串。

    先过滤再截断: console.log 在多网卡机器上可能整段都是 bind fail, 先截断
    会把仅剩的一条真错误挤掉。
    """
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    tail = [
        ln.strip()
        for ln in lines
        if ln.strip() and not any(n in ln for n in _LOG_NOISE)
    ]
    return " | ".join(tail[-limit:])

def _rotate_console_log(path: Path) -> None:
    """console.log 超过 1MB 就挪成 .1（只留上一份）。

    必须 spawn 前做: 提权进程活着时持有句柄, Windows 上改名/截断都不行。
    spawn 时的 `>` 本来会把旧文件直接截断清空 —— 先挪走, 上一次运行涨大的
    现场至少留了一份。跨进程不会累积; 单次运行内的上限由 console 级别
    (warn) 和 easytier 自身的文件轮转控制。
    """
    try:
        if path.exists() and path.stat().st_size > _CONSOLE_LOG_MAX_BYTES:
            os.replace(path, path.with_name(path.name + ".1"))
    except OSError:
        pass


def _spawn_debug_log() -> Path:
    """把本次发给提权进程的原始命令与 PowerShell 的报错记下来。

    这一份是唯一能回答「PowerShell 那一步到底发生了什么」的证据:
    提权进程没留下任何痕迹时, 原因只可能是 PowerShell 层 (UAC 被拒 / 命令拼错 /
    Start-Process 抛错), 而它的 stderr 只在 subprocess 返回值里, 线程一结束就丢。
    """
    return _log_dir() / "spawn.log"


def _write_spawn_debug(ps: str, result: subprocess.CompletedProcess | None,
                       error: str = "") -> None:
    try:
        lines = ["# PowerShell 命令", ps, ""]
        if error:
            lines += ["# subprocess 异常", error, ""]
        if result is not None:
            lines += [
                f"# returncode={result.returncode}",
                "# stdout:", (result.stdout or "").strip() or "(空)",
                "# stderr:", (result.stderr or "").strip() or "(空)",
            ]
        _spawn_debug_log().write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        pass


def _probe_tail() -> str:
    """提权批处理回显的参数与退出码 (Windows 专用, 其它平台为空)。

    这条比 easytier 自己的日志更早: 它在 easytier 启动之前就写下了「我收到了
    什么参数」。进程根本没起来时只有它会有内容。
    """
    return _read_tail(_log_dir() / "probe.log", _LOG_TAIL_LINES)


def _spawn_debug_tail() -> str:
    """PowerShell 那一层的报错尾部 (只在提权进程没留下痕迹时才需要)。"""
    try:
        lines = _spawn_debug_log().read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    keep = [
        ln.strip() for ln in lines
        if ln.strip() and not ln.startswith("# PowerShell 命令")
        and not ln.startswith("try {")
    ]
    return " | ".join(keep[-_LOG_TAIL_LINES:])


def _log_tail(limit: int = _LOG_TAIL_LINES) -> str:
    """读 easytier 日志尾部, 失败原因里带上它。

    优先 console.log (含启动即退出的致命错误), 它为空再退到 easytier 自写的
    *.log。Windows 上那个文件名带 .exe 后缀 (easytier-core.exe.log), 平台间
    不一致, 所以按目录取最新的。
    """
    tail = _read_tail(_console_log(), limit)
    if tail:
        return tail
    try:
        # *.log* 兼容 easytier 自己轮转出的历史文件; 排除 console.log.1 ——
        # 那是上一次运行的输出, 读进来会把旧错误算到这次失败头上。
        logs = sorted(
            (p for p in _log_dir().glob("*.log*") if not p.name.startswith("console.log")),
            key=lambda p: p.stat().st_mtime, reverse=True,
        )
    except OSError:
        return ""
    return _read_tail(logs[0], limit) if logs else ""


def _tun_via_psutil() -> bool | None:
    """psutil 探测; None = 不可用 (未安装/权限受限), 调用方退回系统命令。

    Windows 上起 PowerShell 要 0.5-1s, 而建网轮询是 0.5s 一次 —— 走子进程会把
    轮询变成串行的 1.5s/次, 60s 预算内只能探几十次。
    """
    try:
        import psutil

        for addrs in psutil.net_if_addrs().values():
            for a in addrs:
                if a.family == socket.AF_INET and (a.address or "").startswith(_MESH_PREFIX):
                    return True
        return False
    except Exception:  # noqa: BLE001
        return None


def _tun_present() -> bool:
    """本机是否已有网段地址（TUN 已建且路由就绪）。"""
    quick = _tun_via_psutil()
    if quick is not None:
        return quick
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
    """把配置写成 easytier-core 的 toml（0600，含密钥）。

    落在 data/ 而不是系统 Temp: easytier-core 是提权后的另一个安全上下文,
    跨用户提权 (UAC 输入管理员凭据) 时用户 Temp 可能读不到; data/ 是应用
    自己的目录, 两个上下文权限一致。
    """
    from app.config import settings

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    fd, path = tempfile.mkstemp(
        prefix=".hquant-mesh-", suffix=".toml", dir=settings.data_dir
    )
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


def _ps_literal(value: str) -> str:
    """PowerShell 单引号字面量（双引号在里面不需要转义）。"""
    return "'" + str(value).replace("'", "''") + "'"


def _win_arg_string(paths: tuple[str, ...]) -> str:
    """把若干路径拼成传给提权进程的一条参数串, 每个都用双引号包住。

    Windows 路径不能含双引号, 所以只要包起来就不会被空格拆开;
    目标 .cmd 用 %~N 取, 自动去掉这层引号。
    """
    return " ".join(f'"{p}"' for p in paths)


def _spawn_elevated(core: Path, conf: Path, log_dir: Path) -> bool:
    """以提权方式启动 easytier-core（后台常驻）。返回是否成功发起。

    两个日志参数都是必需的:
      - --file-log-dir 让 easytier 自己落盘 (正常运行时能看到握手/TUN 全过程)
      - console 输出重定向到 console.log, 因为 easytier 的文件日志是异步缓冲的:
        进程因建不出 TUN 立刻退出时 easytier.log 是 0 字节, 真正的错误只在
        stdout。两者缺一个, 现场就只剩一句「超时」。
    """
    console_log = _console_log()
    _rotate_console_log(console_log)
    # macOS 的 do shell script 与 Linux 的 pkexec 都会丢环境变量, 显式带上;
    # Unix 上没有引号拼接的坑, 用 shlex.quote 拼进 env 前缀即可。
    #
    # 日志旋钮: warn 级够用 —— 启动即退的致命错误都是 ERROR, info 级会把上千行
    # 握手日志塞进重定向文件, 拼进失败原因时反而把关键那行挤掉。
    # 文件日志默认空 → easytier 不建文件层, 连上/握手成功全程不落盘, 「连上了
    # 没有」在日志里永远看不到; info 才有 connect peer ok 这类行。
    # 每份 1MB × 5 份 = 5MB 上限, 轮转交给 easytier 自己做 (运行中也生效;
    # console.log 的轮转只能发生在 spawn 前, 进程活着时句柄改不了名)。
    # Windows 的 run.cmd 把同样五个参数写成了命令行形式 (那里不能用环境变量)。
    et_env = {
        "ET_CONFIG_FILE": str(conf),
        "ET_FILE_LOG_DIR": str(log_dir),
        "ET_CONSOLE_LOG_LEVEL": "warn",
        "ET_FILE_LOG_LEVEL": "info",
        "ET_FILE_LOG_SIZE": "1",
        "ET_FILE_LOG_COUNT": "5",
    }

    if sys.platform == "win32":
        # Start-Process -Verb RunAs 触发 UAC。窗口隐藏，进程独立于桌面应用。
        #
        # !! 环境变量传不过 UAC !!  -Verb 走 ShellExecute, 提权进程由 AppInfo
        # 服务在新的登录会话里创建, 环境块按提权令牌重建 —— 调用方的 env= 与
        # 继承来的进程环境变量一个都到不了对面。曾把路径放进 ET_ 环境变量、让
        # run.cmd 用 %VAR% 去取: 提权后取到空串, cmd 执行 "" 立刻退出, 连重定向
        # 文件都建不出来 → 现场只剩「60s 超时 + (无日志)」。
        # 唯一能穿过 UAC 的是命令行参数, 所以路径全部经 -ArgumentList 传。
        #
        # 仍沿用 .cmd 而不是直接起 easytier-core: 建 TUN 失败的进程会立刻退出,
        # 此时 easytier.log 是 0 字节, 真正的原因 ("Operation not permitted",
        # 缺 DLL, secret 错) 只在 stdout —— 必须由 cmd 做 > file 2>&1 重定向。
        #
        # .cmd 正文保持纯 ASCII、路径全靠 %~N 取: cmd.exe 按系统代码页解析
        # 批处理正文, 含中文的安装路径写死在里面会变乱码; 参数来自命令行,
        # cmd 内部按 Unicode 处理, 不受代码页影响。
        # 批处理第一行先把收到的参数回显到 probe.log (路径经 %~5 传, 不写死正文,
        # 中文用户目录不受代码页影响)。进程没起来 / 引号被剥 / 路径传成空串,
        # 三种情况在这里就能分开, 不用再靠「(无日志)」猜。
        # probe.log 由 cmd 自己创建, 不依赖 easytier 是否成功启动。
        probe_log = log_dir / "probe.log"
        # 上一次的探测记录必须清掉, 否则会把旧结果算到这次头上。
        probe_log.unlink(missing_ok=True)
        script = log_dir / "run.cmd"
        script.write_bytes(_WIN_RUN_CMD)
        args = _win_arg_string((str(core), str(conf), str(log_dir),
                                str(console_log), str(probe_log)))
        # 用 cmd.exe /s /c 显式包一层, 而不是直接把 .cmd 交给 ShellExecute。
        # ShellExecute 起 .cmd 等价于 `cmd /c "脚本" 参数...`, 而 cmd 对 /c 后面
        # 的引号有「首尾引号剥离」规则: 引号数不等于 2 时它会砍掉第一个和最后
        # 一个引号, 含空格的路径当场断成两截 (C:\Program Files 的经典坑)。
        # /s 把规则钉死为「剥掉最外层一对引号」。
        #
        # !! 引号预算: 剥掉的是最外层一对, 所以原始串必须是
        #    ""<脚本>" "<参数1>" ... "<参数N>"
        # 前面多一个引号 (剥完脚本路径仍带引号), 结尾多一个引号 (剥完最后一个
        # 参数仍带引号)。参数本身已被 _win_arg_string 各自包了一对引号, 所以
        # 结尾那个引号只能是「一个」—— 写成两个就成了三连引号, 剥完剩
        # `"<参数N>"` 多出一个尾引号: %~N 展开成 C:\...\console.log", 重定向
        # 目标成了带引号的文件名, cmd 打不开直接报错不执行 → console.log 与
        # easytier.log 一个都建不出来 → 现场只剩「60s 超时 + (无日志)」。
        #
        # -ArgumentList 传单个字符串: 数组会被 PowerShell 用空格拼起来、把每个
        # 元素的引号吃掉, 含空格路径就散了。
        arg_str = f'/s /c ""{script}" {args}"'
        # 不能加 -Wait: easytier 是常驻进程, 等它退出就把调用方挂死了。
        # UAC 被取消时 Start-Process 报的是非终止错误, 不加 -ErrorAction Stop
        # 就落不进 catch, 调用方会把「用户点了取消」当成启动成功, 白等 60s。
        ps = (
            f"try {{ Start-Process -FilePath 'cmd.exe' "
            f"-Verb RunAs -WindowStyle Hidden -ErrorAction Stop "
            f"-ArgumentList {_ps_literal(arg_str)} | Out-Null }} "
            f"catch {{ Write-Error $_; exit 1 }}"
        )
        try:
            r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                               capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            # UAC 框一直没人点。进程可能已经起来了, 交给 TUN 轮询去判断。
            _write_spawn_debug(ps, None, "subprocess 超时 (UAC 未响应)")
            logger.warning("easytier 提权启动等待超时 (UAC 未响应)")
            return False
        except OSError as e:
            _write_spawn_debug(ps, None, f"无法执行 powershell: {e}")
            logger.warning("easytier 提权启动失败: %s", e)
            return False
        _write_spawn_debug(ps, r)
        if r.returncode != 0:
            logger.warning("easytier 提权启动失败: %s", (r.stderr or r.stdout or "").strip()[:500])
        return r.returncode == 0

    # macOS 的 do shell script 与 Linux 的 pkexec 都会丢环境变量, 显式带上。
    env_prefix = " ".join(f"{k}={shlex.quote(v)}" for k, v in et_env.items())
    redirect = f"> {shlex.quote(str(console_log))} 2>&1"
    if sys.platform == "darwin":
        # osascript 管理员授权，后台不占终端。nohup 防 shell 退出时把子进程带走。
        script = (f'do shell script "nohup env {env_prefix} {shlex.quote(str(core))} '
                  f'{redirect} &" with administrator privileges')
        r = subprocess.run(["osascript", "-e", script],
                           capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            logger.warning("easytier 提权启动失败: %s", (r.stderr or r.stdout or "").strip()[:500])
        return r.returncode == 0
    # Linux: 优先 pkexec（图形授权框），否则 sudo -n（已配免密时可用）。
    # 必须 setsid + 后台: easytier-core 无 daemon 参数, 前台跑会一直阻塞调用方
    # 且随父进程退出被回收。setsid 脱离会话后与桌面应用生命周期解耦。
    cmd = f"setsid env {env_prefix} {shlex.quote(str(core))} {redirect} < /dev/null &"
    if shutil.which("pkexec"):
        r = subprocess.run(["pkexec", "/bin/sh", "-c", cmd],
                           capture_output=True, text=True, timeout=120)
    else:
        r = subprocess.run(["sudo", "-n", "/bin/sh", "-c", cmd],
                           capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        logger.warning("easytier 提权启动失败: %s", (r.stderr or r.stdout or "").strip()[:500])
    return r.returncode == 0


def _core_running() -> bool:
    """本机是否已有 easytier-core 在跑。

    提权进程和我们没有父子关系, 只能按进程名找。重试接入时必须先看这个:
    第一次的进程还活着 (可能正慢慢装 wintun 驱动), 再 spawn 一个会抢同一个
    dev_name, 两个都建不出 TUN。
    """
    try:
        import psutil

        for p in psutil.process_iter(["name"]):
            name = (p.info.get("name") or "").lower()
            if name in ("easytier-core", "easytier-core.exe"):
                return True
    except Exception:  # noqa: BLE001
        return False
    return False


def _join_mesh(api_key: str, cfg: dict | None = None) -> MeshResult:
    """实际建立网段连接。调用方负责去重 (见 ensure_mesh 的 _JOIN_LOCK)。

    cfg 由调用方从登录响应直接传入时省一次 tracker 往返; 缺省则凭 key 现取。
    """
    core = _core_binary()
    if core is None:
        return MeshResult(False, "缺少运行组件（首次启动会自动下载）")

    missing = _missing_deps(core)
    if missing:
        # 缺静态导入库时 Windows 只弹一个系统错误框然后进程消失, 重试多少次
        # 都一样。提前报出文件名, 否则现场看到的永远只是 60s 超时。
        return MeshResult(False, f"运行组件缺少文件: {', '.join(missing)}，请在设置页重新下载")

    if cfg is None:
        cfg = _fetch_config(api_key)
    if cfg is None:
        return MeshResult(False, "无法获取网段配置（检查网络或登录状态）")

    # 已有进程在跑就别再起一个: 重试时第一个进程往往还活着 (Windows 首次
    # 建 TUN 要装驱动, 几十秒), 两个进程抢同一个 dev_name 会互相踩死。
    if _core_running():
        return _wait_for_tun(cfg, spawned=False)

    conf_path = _write_conf(cfg)
    try:
        log_dir = _log_dir()
        if not _spawn_elevated(core, conf_path, log_dir):
            return MeshResult(False, "用户取消了授权，或系统拒绝提权启动")
        return _wait_for_tun(cfg, spawned=True)
    finally:
        # 配置只在启动时用一次；进程已把内容读进内存，删掉不留密钥残片。
        # 必须等轮询结束再删: Start-Process 是异步的, 提权进程可能在轮询
        # 开始后才真正读文件 —— 提前删会让它拿着空配置起不来。
        conf_path.unlink(missing_ok=True)


def _wait_for_tun(cfg: dict, *, spawned: bool) -> MeshResult:
    """等 TUN 上出现网段地址。超时不等于失败 —— 进程还活着就继续连。"""
    deadline = time.monotonic() + _MESH_READY_TIMEOUT_S
    while time.monotonic() < deadline:
        if _tun_present():
            logger.info("网段就绪: %s", cfg["ipv4"])
            return MeshResult(True, f"已接入 {cfg['ipv4']}")
        time.sleep(_MESH_POLL_INTERVAL_S)

    tail = _log_tail()
    probe = _probe_tail()
    if not spawned:
        detail = "连接进程已在运行，但网段地址仍未出现"
        if probe:
            detail += f" — 启动回显: {probe}"
    elif probe:
        # 批处理跑过了, 回显能直接看出参数全不全 / 退出码是多少。
        detail = (
            f"网段连接超时（{int(_MESH_READY_TIMEOUT_S)}s 内未获得地址）"
            f" — 启动回显: {probe}"
        )
    elif not tail:
        # probe 也没有 = 提权进程连批处理第一行都没执行到 (UAC 被拒 / 参数没传进
        # 提权进程)。有日志才是「跑起来但连不上」, 两者处置完全不同。
        # 这时唯一有信息量的是 PowerShell 层的报错。
        detail = (
            f"网段连接超时（{int(_MESH_READY_TIMEOUT_S)}s 内未获得地址），"
            "且提权进程未留下任何痕迹 —— 未能启动"
        )
        spawn_err = _spawn_debug_tail()
        if spawn_err:
            detail += f" — 提权调用报错: {spawn_err}"
    else:
        detail = f"网段连接超时（{int(_MESH_READY_TIMEOUT_S)}s 内未获得地址） — 日志: {tail}"
    logger.warning(
        "网段未就绪, probe=%s easytier 日志尾部=%s", probe or "(无)", tail or "(无日志)",
    )
    return MeshResult(False, detail)


# 同一时刻只允许一个建网流程：启动时一次 + 首次登录成功后一次，两者可能撞车。
# 否则会弹两次授权、起两个 easytier-core 抢同一个 TUN 名。
_JOIN_LOCK = threading.Lock()


def ensure_mesh(api_key: str, cfg: dict | None = None) -> MeshResult:
    """确保本机在网段里。已就绪直接返回；否则换配置 → 提权起进程 → 等 IP。"""
    if _tun_present():
        return _set_last(MeshResult(True, "已在网段内"))
    if not api_key:
        return _set_last(MeshResult(False, "未登录，无法换取网段配置"))
    with _JOIN_LOCK:
        # 等锁期间另一个流程可能已经建好网。
        if _tun_present():
            return _set_last(MeshResult(True, "已在网段内"))
        return _set_last(_join_mesh(api_key, cfg))


def ensure_mesh_async(api_key: str, cfg: dict | None = None) -> None:
    """后台建网，不阻塞调用方（登录响应和桌面窗口都不能等 60s 的 TUN 轮询）。"""

    def _run() -> None:
        try:
            result = ensure_mesh(api_key, cfg)
        except Exception:
            # 线程内未捕获异常不会冒到任何调用方 —— 桌面版 console=False,
            # 连 traceback 都看不到。必须自己落盘并记进状态。
            logger.exception("网段建网线程异常")
            _set_last(MeshResult(False, "建网线程异常，详见 data/logs/desktop.log"))
            return
        if not result.ok:
            logger.warning("网段未接入: %s", result.detail)

    threading.Thread(target=_run, name="mesh-bootstrap", daemon=True).start()


def main() -> int:
    """命令行入口: ``python -m app.mesh_bootstrap`` —— 建网后退出 (开发脚本用)。

    打包版由 desktop.py 在启动时建网; 开发机 (dev.ps1) 走同一套, 否则没有
    EasyTier 网段就连不上中心, 没法测。进程跑完就退 —— easytier-core 是独立
    提权进程, 不依赖本进程存活。
    """
    # 命令行独立进程: app.main 的日志配置没跑, 这里自己兜一份, 否则
    # dev.ps1 重定向到 data/logs/mesh.log 的输出是空的。
    if not logging.getLogger().handlers:
        # 日志走 stdout: dev.ps1 把 stdout 重定向到 data/logs/mesh.log,
        # stderr 留给真正的错误。
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stdout)

    from app.plugins.center.provider import center_token

    token = center_token()
    if not token:
        logger.info("网段: 未登录, 跳过 (登录成功后会补建)")
        return 0
    # 组网二进制不在安装包里 (25MB 且是杀软重点目标), 开发机第一次用要现装。
    from app.services import component_download

    ok, reason = component_download.ensure_installed()
    if not ok:
        logger.warning("网段: 运行组件不可用: %s", reason)
        return 1
    result = ensure_mesh(token)
    logger.info("网段: %s", result.detail)
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
