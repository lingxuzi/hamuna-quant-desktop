"""sync_versions.py 自检 —— 在临时目录里造一份假仓库跑同步。

跑法: python3 scripts/test_sync_versions.py

重点验两件事:
1. 五处伴生标记 (VERSION / pyproject / _FALLBACK_VERSION / lite package.json /
   release.yml 的发版输入默认值) 都被写成权威版本号 —— 漏掉 release.yml
   就是发版直接失败的那次。
2. release.yml 里另外两个 input 的默认值 (platforms='windows', prerelease=False)
   不能被误伤 —— 只按 "以 v 开头的 default" 命中。
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from sync_versions import sync  # noqa: E402

RELEASE_YML = """\
name: 桌面客户端发布
on:
  workflow_dispatch:
    inputs:
      version:
        description: '版本号'
        required: True
        default: 'v0.3.17'
      platforms:
        description: '要构建的平台'
        required: True
        default: 'windows'
      prerelease:
        description: '是否为预发布'
        type: boolean
        default: False
jobs:
  prepare:
    runs-on: ubuntu-latest
    steps: []
"""


def _make_repo(root: Path) -> None:
    (root / "VERSION").write_text("v0.3.17\n", encoding="utf-8")
    (root / "frontend_lite").mkdir()
    (root / "frontend_lite" / "package.json").write_text(
        '{\n  "name": "hquant-frontend-lite",\n  "private": true,\n'
        '  "version": "0.1.0",\n  "type": "module"\n}\n',
        encoding="utf-8",
    )
    (root / "backend" / "app").mkdir(parents=True)
    (root / "backend" / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "0.3.17"\n', encoding="utf-8"
    )
    (root / "backend" / "app" / "__init__.py").write_text(
        '_FALLBACK_VERSION = "0.3.17"\n', encoding="utf-8"
    )
    (root / ".github" / "workflows").mkdir(parents=True)
    (root / ".github" / "workflows" / "release.yml").write_text(RELEASE_YML, encoding="utf-8")


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _make_repo(root)

        changed = sync("0.3.31", root=root)
        assert sorted(changed) == sorted([
            ".github/workflows/release.yml",
            "VERSION",
            "backend/app/__init__.py",
            "backend/pyproject.toml",
            "frontend_lite/package.json",
        ]), changed

        assert (root / "VERSION").read_text() == "v0.3.31\n"
        assert 'version = "0.3.31"' in (root / "backend" / "pyproject.toml").read_text()
        assert '_FALLBACK_VERSION = "0.3.31"' in (root / "backend" / "app" / "__init__.py").read_text()
        lite_pkg = (root / "frontend_lite" / "package.json").read_text()
        assert '"version": "0.3.31"' in lite_pkg, lite_pkg
        # 只动 version 那一行, name/private/type 原样
        assert '"name": "hquant-frontend-lite"' in lite_pkg, lite_pkg
        assert '"private": true' in lite_pkg, lite_pkg

        wf = (root / ".github" / "workflows" / "release.yml").read_text()
        assert "default: 'v0.3.31'" in wf, wf
        # 另外两个 input 的默认值不能被动
        assert "default: 'windows'" in wf, wf
        assert "default: False" in wf, wf
        assert "default: 'v0.3.17'" not in wf, wf

        # 幂等: 再跑一次没有变更
        assert sync("0.3.31", root=root) == []
        # --check 模式只报告不写
        # 顺序即 targets 声明顺序, 不用排序断言
        assert sync("0.3.99", root=root, check=True) == [
            "VERSION",
            "backend/pyproject.toml",
            "backend/app/__init__.py",
            "frontend_lite/package.json",
            ".github/workflows/release.yml",
        ]
        assert (root / "VERSION").read_text() == "v0.3.31\n"

    print("sync_versions 自检通过: 五处标记同步 + 幂等 + check 模式")
    return 0


if __name__ == "__main__":
    sys.exit(main())


def test_next_patch():
    from sync_versions import next_patch

    assert next_patch("0.3.40") == "0.3.41"
    assert next_patch("1.0.0") == "1.0.1"
    assert next_patch("0.9.99") == "0.9.100"
    for bad in ("0.3", "v0.3.40", "0.3.40-rc1", "0.3.x"):
        try:
            next_patch(bad)
        except SystemExit:
            continue
        raise AssertionError(f"应拒绝 {bad!r}")
