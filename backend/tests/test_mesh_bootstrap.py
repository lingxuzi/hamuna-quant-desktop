"""网段自举：只测纯逻辑（配置写入、就绪判定、失败语义、提权分发）。

真实 TUN / 提权弹窗无法在 CI 里跑；这些分支靠 mock 覆盖调用契约。
"""
from __future__ import annotations

import os
import re

from app import mesh_bootstrap as mb
from app.plugins.center.account_client import MeshConfig

CFG = {
    "network_name": "HMCZ-MESH",
    "network_secret": "s3cret-value",
    "peers": ["tcp://1.2.3.4:12010"],
    "ipv4": "10.144.1.18/16",
    "mtu": 1380,
}


def _as_platform(monkeypatch, platform: str) -> None:
    """把被测模块看到的 sys.platform 换成指定值, 不动真 sys。

    直接 monkeypatch 真 sys 模块的 platform 属性 = 改掉整个进程的平台判断
    (pytest / pathlib / subprocess 都读它)。在原生 Windows 上把 sys.platform
    改成 "linux" 会让测试自己跑歪 —— Linux 上是空操作, 恰好掩盖了这个问题。
    这里换成一个只覆盖 platform 的代理对象, 其余属性转发给真 sys。
    """
    real = mb.sys

    class _SysProxy:
        def __init__(self, real_sys):
            self._real = real_sys
            self.platform = platform

        def __getattr__(self, name):
            return getattr(self._real, name)

    monkeypatch.setattr(mb, "sys", _SysProxy(real))


def _fake_core(monkeypatch) -> None:
    """假装 easytier-core 已就位且静态依赖齐全。

    Windows 上 _missing_deps 看的是 core 同目录下有没有 Packet.dll /
    wintun.dll; 用例里的假路径旁边当然没有 → ensure_mesh 直接短路成
    「运行组件缺少文件」, 后面每条断言都歪。依赖一并挡掉。
    """
    monkeypatch.setattr(mb, "_core_binary", lambda: mb.Path("/bin/true"))
    monkeypatch.setattr(mb, "_missing_deps", lambda _core: [])


def _cmd_parse_argv(arg_str: str) -> list[str]:
    """模拟 cmd.exe 对 `cmd /s /c <串>` 的解析, 返回它实际切出的参数。

    /s: 剥掉整串的首尾两个引号字符, 其余原样保留。
    之后按 cmd 的引号规则切参数 —— 引号内的 "" 折成一个字面量引号,
    没闭合的引号一路吃到行尾。
    """
    body = arg_str.split("/c ", 1)[1]
    assert body.startswith('"') and body.endswith('"'), body
    body = body[1:-1]
    argv: list[str] = []
    cur: list[str] = []
    in_q = False
    i = 0
    while i < len(body):
        c = body[i]
        if c == '"':
            if in_q and body[i + 1:i + 2] == '"':
                cur.append('"')
                i += 2
                continue
            in_q = not in_q
        elif c == " " and not in_q:
            argv.append("".join(cur))
            cur = []
        else:
            cur.append(c)
        i += 1
    if cur:
        argv.append("".join(cur))
    return argv


def _arg_str_from_ps(ps: str) -> str:
    """从 PowerShell 命令里抠出传给 cmd.exe 的那条 /s /c 参数串。"""
    m = re.search(r"-ArgumentList '([^']*)'", ps)
    assert m, ps
    return m.group(1)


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

    # 钉死走系统命令分支: 本机真有 10.144.x 时 psutil 会直接返回 True,
    # 不屏蔽就测不到解析逻辑。
    # 还要钉死平台: Windows 分支解析的是 Get-NetIPAddress 的纯 IP 列表,
    # 不认 "inet" 字段。不钉平台的话这条用例只在 Linux 上成立, 挪到
    # 原生 Windows 的 CI 作业里必挂。
    _as_platform(monkeypatch, "linux")
    monkeypatch.setattr(mb, "_tun_via_psutil", lambda: None)
    monkeypatch.setattr(mb.subprocess, "run", lambda *a, **k: R())
    monkeypatch.setattr(mb.shutil, "which", lambda _: "/usr/sbin/ip")
    assert mb._tun_present() is True


def test_tun_present_parses_windows_ip_list(monkeypatch):
    """Windows 走 Get-NetIPAddress: 输出是一行一个纯 IP, 没有 inet 字段。"""
    class R:
        stdout = "192.168.1.2\n10.144.1.18\n"

    _as_platform(monkeypatch, "win32")
    monkeypatch.setattr(mb, "_tun_via_psutil", lambda: None)
    monkeypatch.setattr(mb.subprocess, "run", lambda *a, **k: R())
    assert mb._tun_present() is True


def test_tun_absent(monkeypatch):
    class R:
        stdout = "1: lo inet 127.0.0.1/8\n2: eth0 inet 192.168.1.2/24\n"

    _as_platform(monkeypatch, "linux")
    monkeypatch.setattr(mb, "_tun_via_psutil", lambda: None)
    monkeypatch.setattr(mb.subprocess, "run", lambda *a, **k: R())
    monkeypatch.setattr(mb.shutil, "which", lambda _: "/usr/sbin/ip")
    assert mb._tun_present() is False


def test_tun_uses_psutil_fast_path(monkeypatch):
    """psutil 可用时不走子进程 (Windows 上起 PowerShell 要 1s)。"""
    called = []
    monkeypatch.setattr(mb, "_tun_via_psutil", lambda: True)
    monkeypatch.setattr(mb.subprocess, "run", lambda *a, **k: called.append(a))
    assert mb._tun_present() is True
    assert called == []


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
    # detail 会原样显示在设置页, 文案不得出现组件名
    assert not r.ok and "运行组件" in r.detail and "easytier" not in r.detail.lower()


def test_missing_deps_reports_static_import_libs(monkeypatch, tmp_path):
    """Windows 缺 Packet.dll / wintun.dll 时提前报出文件名, 不落到 60s 超时。

    Packet.dll 是 easytier-core.exe 的静态导入 (PE 导入表实测), 缺了它
    Windows 加载器直接弹框退出 —— 轮询只能看到「超时」, 现场无从判断。
    """
    _as_platform(monkeypatch, "win32")
    core = tmp_path / "easytier-core.exe"
    core.write_bytes(b"MZ")
    assert mb._missing_deps(core) == ["Packet.dll", "wintun.dll"]

    (tmp_path / "Packet.dll").write_bytes(b"MZ")
    assert mb._missing_deps(core) == ["wintun.dll"]

    (tmp_path / "wintun.dll").write_bytes(b"MZ")
    assert mb._missing_deps(core) == []


def test_ensure_mesh_missing_dlls_before_spawn(monkeypatch, tmp_path):
    """缺依赖时不得 spawn 提权进程, 直接返回缺哪个文件。"""
    _as_platform(monkeypatch, "win32")
    core = tmp_path / "easytier-core.exe"
    core.write_bytes(b"MZ")
    spawned = []
    monkeypatch.setattr(mb, "_tun_present", lambda: False)
    monkeypatch.setattr(mb, "_core_binary", lambda: core)
    monkeypatch.setattr(mb, "_spawn_elevated", lambda *a: spawned.append(a) or True)
    r = mb.ensure_mesh("key", CFG)
    assert not r.ok and "Packet.dll" in r.detail
    assert spawned == []


def test_ensure_mesh_no_key(monkeypatch):
    monkeypatch.setattr(mb, "_tun_present", lambda: False)
    _fake_core(monkeypatch)
    r = mb.ensure_mesh("")
    assert not r.ok and "未登录" in r.detail


def test_ensure_mesh_config_failure(monkeypatch):
    monkeypatch.setattr(mb, "_tun_present", lambda: False)
    _fake_core(monkeypatch)
    monkeypatch.setattr(mb, "_fetch_config", lambda _k: None)
    r = mb.ensure_mesh("key")
    assert not r.ok and "无法获取网段配置" in r.detail


def test_ensure_mesh_elevation_cancelled(monkeypatch):
    monkeypatch.setattr(mb, "_tun_present", lambda: False)
    _fake_core(monkeypatch)
    monkeypatch.setattr(mb, "_fetch_config", lambda _k: CFG)
    monkeypatch.setattr(mb, "_core_running", lambda: False)
    monkeypatch.setattr(mb, "_spawn_elevated", lambda *a: False)
    r = mb.ensure_mesh("key")
    assert not r.ok and "授权" in r.detail


def test_ensure_mesh_success(monkeypatch):
    state = {"n": 0}
    _fake_core(monkeypatch)
    monkeypatch.setattr(mb, "_fetch_config", lambda _k: CFG)
    monkeypatch.setattr(mb, "_core_running", lambda: False)
    monkeypatch.setattr(mb, "_spawn_elevated", lambda *a: True)
    # 两次前置检查（锁外 + 锁内）+ 一次轮询: 第 3 次才就绪
    monkeypatch.setattr(mb, "_tun_present", lambda: state.__setitem__("n", state["n"] + 1) or state["n"] > 2)
    r = mb.ensure_mesh("key")
    assert r.ok and "10.144.1.18/16" in r.detail


def test_ensure_mesh_reuses_running_core(monkeypatch):
    """已有 easytier-core 在跑时不再 spawn —— 两个进程抢同一个 dev_name 会互相踩死。"""
    spawned = []
    monkeypatch.setattr(mb, "_tun_present", lambda: False)
    _fake_core(monkeypatch)
    monkeypatch.setattr(mb, "_fetch_config", lambda _k: CFG)
    monkeypatch.setattr(mb, "_core_running", lambda: True)
    monkeypatch.setattr(mb, "_spawn_elevated", lambda *a: spawned.append(a) or True)
    monkeypatch.setattr(mb, "_MESH_READY_TIMEOUT_S", 0.01)
    monkeypatch.setattr(mb, "_MESH_POLL_INTERVAL_S", 0.005)

    r = mb.ensure_mesh("key")
    assert not r.ok
    assert spawned == []
    assert "已在运行" in r.detail


def test_ensure_mesh_async_does_not_block(monkeypatch):
    """登录路径调它: 立刻返回, 建网在后台线程。"""
    import threading
    done = threading.Event()
    monkeypatch.setattr(mb, "ensure_mesh", lambda _k, _c=None: done.set() or mb.MeshResult(True, "ok"))
    mb.ensure_mesh_async("key")
    assert done.wait(2.0), "后台线程未在 2s 内执行"


def test_ensure_mesh_timeout(monkeypatch):
    _fake_core(monkeypatch)
    monkeypatch.setattr(mb, "_fetch_config", lambda _k: CFG)
    # 开发机上可能真有 easytier-core 常驻, 不钉死会走「复用已在跑的进程」分支。
    monkeypatch.setattr(mb, "_core_running", lambda: False)
    monkeypatch.setattr(mb, "_spawn_elevated", lambda *a: True)
    monkeypatch.setattr(mb, "_tun_present", lambda: False)
    monkeypatch.setattr(mb, "_MESH_READY_TIMEOUT_S", 0.05)
    monkeypatch.setattr(mb, "_MESH_POLL_INTERVAL_S", 0.01)
    r = mb.ensure_mesh("key")
    assert not r.ok and "超时" in r.detail


def test_timeout_without_any_log_says_process_never_started(monkeypatch, tmp_path):
    """一行日志都没有 = 提权进程根本没起来, 不能说成普通「超时」。

    日志有内容是「跑起来但连不上」, 一行没有是「压根没启动」(提权被拒 / 参数
    没传进提权进程)。两者处置完全不同, 混成一句超时现场无法判断。
    """
    _fake_core(monkeypatch)
    monkeypatch.setattr(mb, "_fetch_config", lambda _k: CFG)
    monkeypatch.setattr(mb, "_core_running", lambda: False)
    monkeypatch.setattr(mb, "_spawn_elevated", lambda *a: True)
    monkeypatch.setattr(mb, "_tun_present", lambda: False)
    monkeypatch.setattr(mb, "_log_tail", lambda limit=8: "")
    monkeypatch.setattr(mb, "_probe_tail", lambda: "")
    monkeypatch.setattr(mb, "_MESH_READY_TIMEOUT_S", 0.05)
    monkeypatch.setattr(mb, "_MESH_POLL_INTERVAL_S", 0.01)

    r = mb.ensure_mesh("key")
    assert not r.ok
    assert "未能启动" in r.detail
    # 不能把「日志: xxx」拼上 (那意味着有日志内容可读)
    assert "— 日志:" not in r.detail


def test_timeout_surfaces_probe_when_batch_ran(monkeypatch):
    """批处理跑过 (probe 有回显) 时, 直接把收到的参数与退出码报出来。

    这是最容易判错的一档: 进程确实启动了但参数不对 / easytier 立刻退出,
    只有 probe 能看出「参数传成了什么」。
    """
    _fake_core(monkeypatch)
    monkeypatch.setattr(mb, "_fetch_config", lambda _k: CFG)
    monkeypatch.setattr(mb, "_core_running", lambda: False)
    monkeypatch.setattr(mb, "_spawn_elevated", lambda *a: True)
    monkeypatch.setattr(mb, "_tun_present", lambda: False)
    monkeypatch.setattr(mb, "_log_tail", lambda limit=8: "")
    monkeypatch.setattr(
        mb, "_probe_tail",
        lambda: '[1]"C:\\x\\easytier-core.exe" [2]"" [3]"C:\\x\\logs" CORE_EXISTS=no',
    )
    monkeypatch.setattr(mb, "_MESH_READY_TIMEOUT_S", 0.05)
    monkeypatch.setattr(mb, "_MESH_POLL_INTERVAL_S", 0.01)

    r = mb.ensure_mesh("key")
    assert not r.ok
    assert "启动回显" in r.detail and "CORE_EXISTS=no" in r.detail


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
    _fake_core(monkeypatch)
    monkeypatch.setattr(mb, "_fetch_config", lambda _k: CFG)
    monkeypatch.setattr(mb, "_core_running", lambda: False)
    monkeypatch.setattr(mb, "_spawn_elevated", lambda *a: False)  # 失败分支
    r = mb.ensure_mesh("key")
    assert not r.ok
    assert created and not created[0].exists()


def test_log_tail_prefers_console_log(monkeypatch, tmp_path):
    """console.log 优先: easytier 的文件日志异步刷盘, 启动即退时是 0 字节。"""
    (tmp_path / "console.log").write_text(
        "ERROR CORE::INSTANCE: tun device error Operation not permitted\n",
        encoding="utf-8",
    )
    (tmp_path / "easytier.log").write_text("INFO nothing useful\n", encoding="utf-8")
    monkeypatch.setattr(mb, "_log_dir", lambda: tmp_path)

    tail = mb._log_tail()
    assert "Operation not permitted" in tail
    assert "nothing useful" not in tail


def test_log_tail_skips_bind_addr_noise(monkeypatch, tmp_path):
    """多网卡 bind fail 是上游噪音, 不能把真正的握手错误挤出尾部。"""
    (tmp_path / "console.log").write_text(
        "\n".join(
            f'ERROR easytier::tunnel::tcp: bind addr fail bind_addr=169.254.1.{i}:0 '
            f'addr=172.29.0.1:12030'
            for i in range(1, 20)
        )
        + "\nERROR CORE::INSTANCE: tun device error Operation not permitted\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(mb, "_log_dir", lambda: tmp_path)

    tail = mb._log_tail()
    assert "Operation not permitted" in tail
    assert "bind addr fail" not in tail


def test_log_tail_ignores_previous_run(monkeypatch, tmp_path):
    """console.log.1 是上一次运行的输出, easytier 自己的日志优先于它。"""
    (tmp_path / "console.log.1").write_text("ERROR stale from last run\n", encoding="utf-8")
    (tmp_path / "easytier.log").write_text("ERROR fresh this run\n", encoding="utf-8")
    monkeypatch.setattr(mb, "_log_dir", lambda: tmp_path)

    tail = mb._log_tail()
    assert "fresh this run" in tail
    assert "stale" not in tail


def test_console_log_rotates_when_oversized(monkeypatch, tmp_path):
    """console.log 超 1MB 才轮转; 未超时保留 (否则每次启动都丢现场)。"""
    log = tmp_path / "console.log"
    log.write_text("x" * (mb._CONSOLE_LOG_MAX_BYTES + 1), encoding="utf-8")

    mb._rotate_console_log(log)
    assert not log.exists()
    assert (tmp_path / "console.log.1").exists()

    small = tmp_path / "console.log"
    small.write_text("keep me", encoding="utf-8")
    mb._rotate_console_log(small)
    assert small.exists()


def test_spawn_windows_passes_paths_as_command_line(monkeypatch, tmp_path):
    """Windows 必须把路径塞进命令行参数, 不能依赖环境变量。

    Start-Process -Verb RunAs 走 ShellExecute, 提权进程由 AppInfo 在新会话里
    重建环境块, 调用方的 env= 一个都传不过去。曾用 %HQUANT_ET_CORE% 取路径,
    提权后取到空串 → cmd 执行 "" 立刻退出 → 没有 console.log → 现场只剩
    「60s 超时 + (无日志)」。
    """
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        seen["env"] = kw.get("env") or {}

        class R:
            returncode = 0
            stderr = ""
            stdout = ""

        return R()

    _as_platform(monkeypatch, "win32")
    monkeypatch.setattr(mb.subprocess, "run", fake_run)
    monkeypatch.setattr(mb, "_console_log", lambda: tmp_path / "console.log")

    # 含空格的安装路径 —— 真实安装位置就是 C:\Program Files\...
    core = tmp_path / "Program Files" / "hquant" / "easytier-core.exe"
    ok = mb._spawn_elevated(core, tmp_path / "a b.toml", tmp_path)
    assert ok

    ps = seen["cmd"][-1]
    # 核心: 路径出现在 PowerShell 命令里, 不靠环境变量传递
    assert str(core) in ps
    assert str(tmp_path / "a b.toml") in ps
    assert str(tmp_path / "console.log") in ps
    # 不能再出现「从环境变量取路径」的旧写法
    assert "HQUANT_ET_CORE" not in ps
    # 含空格路径必须被双引号包住, 否则提权进程收到的是两截路径
    assert f'"{core}"' in ps
    # cmd 的首尾引号剥离坑: 必须 /s /c "" ... "" 双层引号
    assert '/s /c ""' in ps
    # 结尾恰好两个引号: 最后一个参数的收尾引号 + 包裹层的收尾引号。
    # 写成三个 (参数自带一个 + 包裹两个) → cmd 剥掉最外层一对后剩一个尾引号,
    # %~N 展开成 D:\...\console.log", 重定向目标成了带引号的文件名, cmd
    # 打不开直接报错不执行 → console.log / easytier.log 一个都没有。
    assert f'{tmp_path / "probe.log"}""' in ps
    assert f'{tmp_path / "probe.log"}"""' not in ps

    # .cmd 正文保持纯 ASCII (中文安装路径写进批处理会按代码页变乱码),
    # 且参数只通过 %~N 取
    script = (tmp_path / "run.cmd").read_text(encoding="ascii")
    for n in ("%~1", "%~2", "%~3", "%~4", "%~5"):
        assert n in script
    assert str(core) not in script
    # 第一行就必须回显参数: 进程没起来时只有这里能留下证据
    first_action = [ln for ln in script.splitlines() if ln.strip()][1]
    assert '"%~5"' in first_action and "echo" in first_action


def test_spawn_windows_args_survive_cmd_quote_stripping(monkeypatch, tmp_path):
    """cmd /s /c 会剥掉整串首尾引号, 剥完每个参数必须还是干净的路径。

    这就是「60s 超时 + (无日志)」的根因: 尾部多一个引号时, 剥完最后一个参数
    带上尾引号, run.cmd 里 %~4 展开成 D:\\...\\console.log", 重定向目标成了
    带引号的文件名 → cmd 打不开 → 那一行整行不执行 → console.log 与
    easytier.log 都建不出来, 现场只剩一句超时。
    """
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd

        class R:
            returncode = 0
            stderr = ""
            stdout = ""

        return R()

    _as_platform(monkeypatch, "win32")
    monkeypatch.setattr(mb.subprocess, "run", fake_run)
    monkeypatch.setattr(mb, "_console_log", lambda: tmp_path / "console.log")

    core = tmp_path / "Program Files" / "hquant" / "easytier-core.exe"
    conf = tmp_path / "a b.toml"
    assert mb._spawn_elevated(core, conf, tmp_path)

    argv = _cmd_parse_argv(_arg_str_from_ps(seen["cmd"][-1]))
    assert argv == [
        str(tmp_path / "run.cmd"),
        str(core),
        str(conf),
        str(tmp_path),
        str(tmp_path / "console.log"),
        str(tmp_path / "probe.log"),
    ]


def test_run_cmd_written_byte_exact(monkeypatch, tmp_path):
    """批处理必须按字节落盘, 且行尾是单 CRLF。

    write_text 在 Windows 上默认 newline=None, 会把字符串里已有的 "\\r\\n"
    再翻成 "\\r\\r\\n" (源码 155 字节 → 落盘 157 字节)。cmd 按 CRLF 切行,
    多出来的 CR 让每行都带尾随字符, 重定向那行的目标名也跟着变形。
    """
    assert isinstance(mb._WIN_RUN_CMD, bytes)
    assert b"\r\r\n" not in mb._WIN_RUN_CMD
    assert mb._WIN_RUN_CMD.count(b"\r\n") == mb._WIN_RUN_CMD.count(b"\n")

    _as_platform(monkeypatch, "win32")
    monkeypatch.setattr(
        mb.subprocess, "run",
        lambda *a, **k: type("R", (), {"returncode": 0, "stderr": "", "stdout": ""})(),
    )
    monkeypatch.setattr(mb, "_console_log", lambda: tmp_path / "console.log")

    core = tmp_path / "easytier-core.exe"
    mb._spawn_elevated(core, tmp_path / "c.toml", tmp_path)

    raw = (tmp_path / "run.cmd").read_bytes()
    assert raw == mb._WIN_RUN_CMD
    assert b"\r\r\n" not in raw
    assert raw.count(b"\r\n") == raw.count(b"\n")


def test_spawn_passes_paths_via_env(monkeypatch, tmp_path):
    """Unix 路径走 ET_ 环境变量: pkexec / osascript 都会丢环境变量, 必须显式带上。"""
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        seen["env"] = kw.get("env") or {}

        class R:
            returncode = 0
            stderr = ""
            stdout = ""

        return R()

    _as_platform(monkeypatch, "linux")
    monkeypatch.setattr(mb.shutil, "which", lambda _: "/usr/bin/pkexec")
    monkeypatch.setattr(mb.subprocess, "run", fake_run)
    monkeypatch.setattr(mb, "_console_log", lambda: tmp_path / "console.log")

    ok = mb._spawn_elevated(mb.Path("/opt/et/easytier-core"),
                            tmp_path / "a b.toml", tmp_path)
    assert ok
    shell_cmd = seen["cmd"][-1]
    assert "ET_CONFIG_FILE=" in shell_cmd
    assert "ET_FILE_LOG_DIR=" in shell_cmd
    # 文件日志默认 OFF, 不显式给 info 就永远没有「连上了没有」的记录
    assert "ET_FILE_LOG_LEVEL=info" in shell_cmd
    assert "console.log" in shell_cmd
    # 含空格路径必须被引号包住, 否则 shell 拆成两个参数。
    # 断的是「路径本身带引号」, 不是「路径以 /tmp 开头」—— Windows 上 tmp_path
    # 是 C:\Users\..., 按前缀断言会在原生 Windows 上必挂。
    assert f"ET_CONFIG_FILE='{tmp_path / 'a b.toml'}'" in shell_cmd


def test_timeout_detail_carries_easytier_log(monkeypatch, tmp_path):
    """超时必须带上 easytier 自己的日志 —— 提权进程的 stderr 我们拿不到。

    没有这段, 现场只有一句「超时」, 分不清是 secret 错、peer 不通还是 TUN 没建。
    """
    log_dir = tmp_path / "easytier"
    log_dir.mkdir()
    (log_dir / "easytier.log").write_text(
        "INFO CORE: Starting easytier\n"
        "WARN CONN: connect peer tcp://1.2.3.4:12010 failed\n"
        "ERROR TUN: create device hquant0 failed\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(mb, "_log_dir", lambda: log_dir)
    _fake_core(monkeypatch)
    monkeypatch.setattr(mb, "_fetch_config", lambda _k: CFG)
    monkeypatch.setattr(mb, "_core_running", lambda: False)
    monkeypatch.setattr(mb, "_spawn_elevated", lambda *a: True)
    monkeypatch.setattr(mb, "_tun_present", lambda: False)
    monkeypatch.setattr(mb, "_MESH_READY_TIMEOUT_S", 0.01)
    monkeypatch.setattr(mb, "_MESH_POLL_INTERVAL_S", 0.005)

    r = mb.ensure_mesh("key")
    assert not r.ok
    assert "超时" in r.detail
    assert "create device hquant0 failed" in r.detail, r.detail


def test_async_thread_exception_is_recorded(monkeypatch):
    """后台建网线程抛异常必须落进 last_result —— console=False 下没人看得到 traceback。"""
    import threading

    def boom(_k, _c=None):
        raise RuntimeError("simulated")

    done = threading.Event()
    monkeypatch.setattr(mb, "ensure_mesh", boom)
    monkeypatch.setattr(mb, "_set_last", lambda r: done.set() or r)

    mb.ensure_mesh_async("key")
    assert done.wait(2.0), "异常分支未写回状态"
    assert mb.last_result() is not None


def test_ensure_mesh_records_last_result(monkeypatch):
    monkeypatch.setattr(mb, "_tun_present", lambda: True)
    r = mb.ensure_mesh("key")
    assert r.ok
    assert mb.last_result() == r
