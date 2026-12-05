"""运行组件按需下载 —— 只测纯逻辑 (安装判定、清单校验、只取白名单文件)。

真实下载走 R2, CI 里用本地 http.server 模拟 zip + 清单的完整链路。
"""
from __future__ import annotations

import hashlib
import json
import zipfile
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from app.services import component_download as cd


@pytest.fixture()
def served_dir(tmp_path):
    """起一个只服务 tmp 目录的本地 HTTP 服务, 模拟 R2 公开桶。"""
    root = tmp_path / "www"
    root.mkdir()

    class Quiet(SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass

    handler = partial(Quiet, directory=str(root))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    import threading

    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield root, f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def _publish(root: Path, plat: str, files: dict[str, bytes], *, zip_name: str | None = None) -> None:
    comp = root / "components"
    comp.mkdir(exist_ok=True)
    zip_name = zip_name or f"mesh-{plat}-v2.6.4.zip"
    zpath = comp / zip_name
    with zipfile.ZipFile(zpath, "w") as z:
        # 故意套一层目录: 发布侧 zip 内层目录名随组件版本变
        for name, data in files.items():
            z.writestr(f"easytier-{plat}-v2.6.4/{name}", data)
    data = zpath.read_bytes()
    (comp / f"mesh-{plat}.json").write_text(
        json.dumps({"path": f"components/{zip_name}", "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest()}),
        encoding="utf-8",
    )


def test_installed_requires_all_files(monkeypatch, tmp_path):
    monkeypatch.setattr(cd.sys, "platform", "win32")
    monkeypatch.setattr(cd, "component_dir", lambda: tmp_path / "c")
    assert not cd.installed()
    d = tmp_path / "c"
    d.mkdir()
    (d / "easytier-core.exe").write_bytes(b"MZ")
    (d / "wintun.dll").write_bytes(b"MZ")
    assert not cd.installed()  # 还缺 Packet.dll, 半装不算装
    (d / "Packet.dll").write_bytes(b"MZ")
    assert cd.installed()


def test_required_only_for_frozen(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "center_url", "http://10.144.0.2:3020", raising=False)
    monkeypatch.setattr(cd.sys, "frozen", False, raising=False)
    assert cd.status()["required"] is False
    monkeypatch.setattr(cd.sys, "frozen", True, raising=False)
    assert cd.status()["required"] is True


def test_required_false_when_center_overridden(monkeypatch):
    """用户配了直连中心 (不走网段) → 组网用不上, 不为它强推 25MB 下载。"""
    from app.config import settings

    monkeypatch.setattr(cd.sys, "frozen", True, raising=False)
    monkeypatch.setattr(settings, "center_url", "https://quant.example.com", raising=False)
    assert cd.status()["required"] is False


def test_download_and_install_end_to_end(monkeypatch, tmp_path, served_dir):
    root, base = served_dir
    monkeypatch.setattr(cd.sys, "platform", "linux")
    monkeypatch.setattr(cd, "component_dir", lambda: tmp_path / "dest")
    _publish(root, "linux", {"easytier-core": b"\x7fELF core", "easytier-cli": b"junk"})

    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path, raising=False)
    monkeypatch.setattr(settings, "update_base_url", base, raising=False)

    cd._download_and_install()

    dest = tmp_path / "dest"
    assert (dest / "easytier-core").read_bytes() == b"\x7fELF core"
    # 白名单之外的文件不进安装目录
    assert not (dest / "easytier-cli").exists()
    assert (dest / "easytier-core").stat().st_mode & 0o111  # zip 不带 x 位, 要补
    assert cd.installed()
    # 临时 zip 已清理
    assert not list(tmp_path.glob(".components-*.zip"))


def test_sha_mismatch_rejects(monkeypatch, tmp_path, served_dir):
    root, base = served_dir
    monkeypatch.setattr(cd.sys, "platform", "linux")
    monkeypatch.setattr(cd, "component_dir", lambda: tmp_path / "dest")
    _publish(root, "linux", {"easytier-core": b"payload"})
    # 篡改清单里的 sha256 —— 模拟下载被投毒/损坏
    man = root / "components" / "mesh-linux.json"
    m = json.loads(man.read_text())
    m["sha256"] = "0" * 64
    man.write_text(json.dumps(m), encoding="utf-8")

    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path, raising=False)
    monkeypatch.setattr(settings, "update_base_url", base, raising=False)

    with pytest.raises(RuntimeError, match=r"校验失败"):
        cd._download_and_install()
    assert not (tmp_path / "dest" / "easytier-core").exists()


def test_missing_file_in_zip_rejects(monkeypatch, tmp_path, served_dir):
    """清单齐但 zip 里缺 Packet.dll —— Windows 上装完也起不来, 必须拦。"""
    root, base = served_dir
    monkeypatch.setattr(cd.sys, "platform", "win32")
    monkeypatch.setattr(cd, "component_dir", lambda: tmp_path / "dest")
    _publish(root, "windows", {"easytier-core.exe": b"MZ", "wintun.dll": b"MZ"})

    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path, raising=False)
    monkeypatch.setattr(settings, "update_base_url", base, raising=False)

    with pytest.raises(RuntimeError, match=r"Packet\.dll"):
        cd._download_and_install()


def test_no_base_url_is_clear_error(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "update_base_url", "", raising=False)
    with pytest.raises(RuntimeError, match="未配置"):
        cd._download_and_install()


def test_install_async_dedup(monkeypatch):
    """下载中重复点「立即下载」不得起第二个线程。"""
    import threading

    started = threading.Event()
    release = threading.Event()

    def slow():
        started.set()
        release.wait(5)

    monkeypatch.setattr(cd, "_download_and_install", slow)
    cd._STATE.update(downloading=False, progress=0, error="")
    assert cd.install_async() is True
    assert started.wait(2)
    assert cd.install_async() is False  # 已在下载中
    release.set()
    # 等线程收尾, 避免污染其他用例
    for _ in range(100):
        if not cd.status()["downloading"]:
            break
        import time

        time.sleep(0.02)
    assert cd.status()["downloading"] is False


def test_verify_flags_truncated_and_missing(monkeypatch, tmp_path):
    """verify 是「一键修复」的判据: 文件在但为空 / 缺执行位都要能判出来。"""
    monkeypatch.setattr(cd.sys, "platform", "linux")
    monkeypatch.setattr(cd, "component_dir", lambda: tmp_path / "c")
    d = tmp_path / "c"
    d.mkdir()

    ok, reason = cd.verify()
    assert not ok and "缺少文件" in reason

    core = d / "easytier-core"
    core.write_bytes(b"")  # 下载中断留下的空壳
    ok, reason = cd.verify()
    assert not ok and "文件损坏" in reason

    core.write_bytes(b"\x7fELF")
    core.chmod(0o644)  # zip 解压常见: 丢了可执行位
    ok, reason = cd.verify()
    assert not ok and "执行权限" in reason

    core.chmod(0o755)
    assert cd.verify() == (True, "")
