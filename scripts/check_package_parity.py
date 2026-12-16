"""打包产物与源码的资源一致性检查 —— 打包版必须带上 dev 运行时要读的全部文件。

为什么需要: PyInstaller 只把「被 import 的模块」放进 PYZ, 运行时按路径读的
资源 (prompts/ 规范、research 模板、seeds、custom 扩展、插件清单) 必须在
datas 里显式收集。漏收一个, 打包版就静默少一块能力 —— 典型表现是 AI 生成
策略一直失败 (缺 strategy-guide-compact.md, 模型拿不到编写规范)。

用法:
    python scripts/check_package_parity.py                 # 自动找 dist/ 下最新产物
    python scripts/check_package_parity.py --dist backend/dist/HQuantLite

退出码 0 = 一致; 1 = 有缺失 (打印清单)。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_SRC = ROOT / "backend" / "app"
DIST_ROOT = ROOT / "backend" / "dist"

# 这些目录里的 .py 是「按路径读取」的 (不是 import), 必须整目录进包
BY_PATH_DIRS = (
    "custom",
    "strategy/research",
    "strategy/seeds",
)
# 按路径读取的非 .py 资源目录
RESOURCE_DIRS = (
    "strategy/prompts",
    "plugins",
)
# 打包后必须存在的包根文件 (与 dev 读法一一对应)
ROOT_FILES = (
    "package.json",   # app/__init__._load_version (frozen 读 _MEIPASS/package.json)
    "VERSION",        # config_backup._app_version
)
# 托盘图标等运行时资源 (在 brand/ 而非 app/ 下)
BRAND_FILES = ("icon.ico",)
# 回测/数据底座运行时包: 缺了不会报缺文件, 而是悄悄退化成慢路径或直接 ImportError
RUNTIME_PACKAGES = ("numba", "llvmlite", "polars", "duckdb", "pyarrow")
# polars 运行时后端; Windows 安装包同时带 compat, _plr.py 默认优先 compat
POLARS_RUNTIME_DIRS = ("_polars_runtime_32",)


def _missing_runtime_packages(internal: Path) -> list[str]:
    expected = list(RUNTIME_PACKAGES) + list(POLARS_RUNTIME_DIRS)
    if sys.platform == "win32":
        expected.append("_polars_runtime_compat")
    return [name for name in expected if not (internal / name).is_dir()]


def _iter_files(base: Path, rel_root: Path) -> set[str]:
    out: set[str] = set()
    if not base.exists():
        return out
    for path in base.rglob("*"):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts or path.suffix.lower() in {".pyc", ".pyo"}:
            continue
        out.add(path.relative_to(rel_root).as_posix())
    return out


def _expected() -> set[str]:
    expected: set[str] = set()
    # app/ 下所有非 .py 资源 (提示词、yaml、json 等)
    for path in APP_SRC.rglob("*"):
        if not path.is_file() or path.suffix.lower() == ".py":
            continue
        if "__pycache__" in path.parts or path.suffix.lower() in {".pyc", ".pyo"}:
            continue
        expected.add(path.relative_to(APP_SRC).as_posix())
    # 按路径读取的 .py 目录
    for rel in BY_PATH_DIRS:
        base = APP_SRC / rel
        for path in base.rglob("*"):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            if path.suffix.lower() in {".pyc", ".pyo"}:
                continue
            expected.add(path.relative_to(APP_SRC).as_posix())
    return expected


def _pick_dist(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).resolve()
    candidates = sorted(
        (p for p in DIST_ROOT.iterdir() if p.is_dir()) if DIST_ROOT.is_dir() else [],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        raise SystemExit(
            "backend/dist 下没有打包产物; 先跑 pyinstaller packaging/hquant.spec"
        )
    return candidates[0].resolve()


def main() -> int:
    # Windows 控制台默认 cp936/cp1252, 打印中文会 UnicodeEncodeError → 退出码 1。
    # GitHub Actions 的 windows runner 正是这种环境 (步骤 0 秒失败就是它)。
    # 与 app/__init__.py 同一手法: 强制 UTF-8 + 替换不可编码字符。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - 老解释器没有 reconfigure
            pass

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", default="", help="打包产物目录 (默认取 backend/dist 下最新的)")
    args = parser.parse_args()

    dist = _pick_dist(args.dist)
    internal = dist / "_internal"
    app_dir = internal / "app" if (internal / "app").is_dir() else dist / "app"
    print(f"检查目录: {dist}")
    print(f"  _internal 存在: {internal.is_dir()} / app 存在: {app_dir.is_dir()}")
    if not app_dir.is_dir():
        print(f"找不到打包产物的 app 目录: {app_dir}")
        print("dist 下现有目录: " + ", ".join(
            sorted(p.name for p in dist.parent.iterdir() if p.is_dir())
        ) if dist.parent.is_dir() else "dist 父目录不存在")
        return 1

    expected = _expected()
    actual = _iter_files(app_dir, app_dir)

    missing = sorted(expected - actual)
    print(f"app 资源: 期望 {len(expected)} 个, 实到 {len(actual & expected)} 个")
    if missing:
        print(f"缺失 {len(missing)} 个运行时资源 (打包版会少这些能力):")
        for name in missing:
            print("   -", name)
        return 1

    # 包根文件 (VERSION / package.json) 与图标
    root_missing = [name for name in ROOT_FILES if not (internal / name).is_file()]
    brand_missing = [
        name for name in BRAND_FILES if not (internal / "brand" / name).is_file()
    ]
    if root_missing or brand_missing:
        for name in root_missing:
            print("   - 包根缺失:", name)
        for name in brand_missing:
            print("   - 图标缺失:", name)
        return 1

    # 运行时依赖包 (frozen 下漏收不会在资源检查里暴露)
    runtime_missing = _missing_runtime_packages(internal) if internal.is_dir() else []
    if runtime_missing:
        for name in runtime_missing:
            print("   - 运行时包缺失:", name)
        return 1

    print("资源一致: 打包产物包含 dev 运行所需的全部文件")
    return 0


if __name__ == "__main__":
    sys.exit(main())
