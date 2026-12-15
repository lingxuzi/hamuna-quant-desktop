# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置 — 桌面客户端 (onedir 模式)。

为什么 onedir 而非 onefile:
  - onefile 每次启动都解压到临时 _MEIxxxxx, 与 APScheduler/多线程冲突
  - onedir 启动更快, 调试更方便 (可看到目录结构), 原生库直接在目录里
  - 体积差异通过压缩安装包弥补 (CI 里 zip 打包)

入口: backend/app/desktop.py (桌面版入口, 含 uvicorn + pywebview)

构建 (在项目根目录):
  cd frontend_v2 && pnpm build                  # 先构建前端到 frontend_v2/dist
  pyinstaller packaging/hquant.spec                # 产物在 dist/HQuant/
  HQUANT_FRONTEND=lite 时改打 frontend_lite/dist-lite (精简版: 策略+回测+QMT+模拟盘)
"""
import json
import os
import sys
from importlib.util import find_spec
from pathlib import Path

from PyInstaller.utils.hooks import (
    collect_all,
    collect_submodules,
    collect_data_files,
    copy_metadata,
)

_IS_MACOS = sys.platform == "darwin"

block_cipher = None

# ── 资源路径基准: 项目根 (spec 文件在 packaging/ 下) ──────────────────
ROOT = Path(SPECPATH).parent
# HQUANT_FRONTEND=lite 打包前端精简版; 未设置时与原来完全一致
_FRONTEND = os.environ.get("HQUANT_FRONTEND", "v2").lower()
_IS_LITE = _FRONTEND == "lite"
FRONTEND_DIST = str(ROOT / ("frontend_lite/dist-lite" if _IS_LITE else "frontend_v2/dist"))
# 产物目录名 = 安装身份。lite 用 HQuantLite 而非 HQuant: 两者要能并存安装
# (Inno 的 {app} 目录、macOS .app 名、开始菜单项都按它区分), 也让 PyInstaller
# 的 COLLECT 输出目录不互相覆盖。lite_runtime_hook.py 在进程启动前设
# PROFILE=lite, 后端据此走 router 白名单。
_APP_DIR = "HQuantLite" if _IS_LITE else "HQuant"
_LITE_HOOK = str(ROOT / "packaging" / "lite_runtime_hook.py")
RESEARCH_TEMPLATE = str(ROOT / "backend" / "app" / "strategy" / "research")
# 内置策略种子目录 (strategy_seeds 按路径读文本, frozen 下需落盘, 同 research)
# 图标按平台选: Windows 用 brand/icon.ico, macOS 用 brand/icon.icns —
# 两者均由 packaging/generate_icon.py 生成 (赭石白文印 -> H), 生成脚本是唯一来源;
# 改图形改脚本后重跑, 不要手工改 png/ico/icns。
APP_ICON = str((ROOT / "brand" / "icon.icns") if _IS_MACOS else (ROOT / "brand" / "icon.ico"))

# 版本号唯一权威 = frontend_v2/package.json (与 app/__init__._load_version 同源)。
# 早先只在 macOS 分支读它, Windows 侧 EXE 因此没有任何版本资源 —— 资源管理器
# 里"属性→详细信息"全空, 且无签名的空元数据 PE 是杀软启发式的加分项。
_pkg = json.loads((ROOT / "frontend_v2" / "package.json").read_text(encoding="utf-8"))
APP_VERSION = _pkg["version"]
# VSVersionInfo 由 PyInstaller 的 win32 工具生成; 该模块依赖 pefile, 只在
# Windows 构建机上存在。必须按 win32 判断而不是 not _IS_MACOS —— Linux 构建
# 也会走到这里, import 会直接崩。
_version_file = None
if sys.platform == "win32":
    from PyInstaller.utils.win32.versioninfo import (
        FixedFileInfo, StringFileInfo, StringStruct, StringTable,
        VarFileInfo, VarStruct, VSVersionInfo,
    )
    # FixedFileInfo 要 4 段; package.json 可能是 "0.3.38" 也可能是 "0.3.38.1" 或 "1.0"
    _ver = tuple(int(x) for x in APP_VERSION.split("."))[:4]
    _ver = _ver + (0,) * (4 - len(_ver))
    _desc = "H-Quant Lite 量化交易终端" if _IS_LITE else "H-Quant 量化交易终端"
    _version_file = VSVersionInfo(
        ffi=FixedFileInfo(filevers=_ver, prodvers=_ver, mask=0x3F, flags=0x0,
                          OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
        kids=[
            StringFileInfo([StringTable("080404B0", [
                StringStruct("CompanyName", "H-Quant"),
                StringStruct("FileDescription", _desc),
                StringStruct("FileVersion", APP_VERSION),
                StringStruct("InternalName", _APP_DIR),
                StringStruct("OriginalFilename", f"{_APP_DIR}.exe"),
                StringStruct("ProductName", _APP_DIR),
                StringStruct("ProductVersion", APP_VERSION),
                StringStruct("LegalCopyright", "Copyright (C) H-Quant"),
            ])]),
            VarFileInfo([VarStruct("Translation", [2052, 1200])]),
        ],
    )

# ── 收集带原生库的依赖 (.libs/ 目录必须完整, 否则启动崩) ─────────────
# polars / pyarrow / duckdb / fastexcel 都自带共享库子目录
datas = []
binaries = []
hiddenimports = []

for pkg in ("polars", "pyarrow", "duckdb", "fastexcel"):
    d, b, h = collect_all(pkg)
    datas += d
    binaries += b
    hiddenimports += h

# Polars 的发行包名为 polars-runtime-32 / polars-runtime-compat, 但实际
# Python 导入包带前导下划线。release.yml 安装 legacy-cpu 后必须收集二者，
# 否则 onedir 产物无法在没有 AVX2/FMA 的旧 CPU 上加载兼容内核。
for pkg in ("_polars_runtime_32", "_polars_runtime_compat"):
    if find_spec(pkg) is not None:
        rt_d, rt_b, rt_h = collect_all(pkg)
        datas += rt_d
        binaries += rt_b
        hiddenimports += rt_h

# Polars 新 ABI 运行时由加载器选择，需显式收集子模块。
hiddenimports += collect_submodules("polars")

# ── 内置插件清单 (app/plugins/*/plugin.yaml) ─────────────────────────
# loader._load_builtin_plugins() 是扫磁盘目录 + 读 plugin.yaml 来发现内置源的,
# 对 PyInstaller 静态分析完全不可见。center 的 provider 走 registry 静态导入
# (无需 hiddenimports), 但**清单文件必须落盘** —— 少了它 frozen 包里
# plugins_dir() 扫不到任何子目录, 内置源不会注册, 客户端取不到数。
datas += [
    (str(ROOT / "backend" / "app" / "plugins" / "center" / "plugin.yaml"), "app/plugins/center"),
]

# 其他按清单动态加载的插件 (entry 是 importlib 字符串) 须在此双声明:
# datas 落 yaml + hiddenimports 落 provider/client。

# ── 后端源码扩展 (app/custom/*) ──────────────────────────────────────
# extensions/loader.py 运行时用 importlib.import_module + pkgutil.iter_modules
# 发现 app/custom/* — 与插件同样对静态分析不可见, 必须双声明 (issue #459:
# 未声明时冻结包里扩展静默消失, 助手路由未注册 → 请求落到 GET-only SPA 兜底
# 返回 405):
#   datas 落盘到 _internal/app/custom — frozen 下 app.__path__ 解析到
#     _internal/app, 保 pkgutil 枚举与磁盘可见性;
#   hiddenimports 进 PYZ — 保 importlib.import_module 可导入。
datas += [(str(ROOT / "backend" / "app" / "custom"), "app/custom")]
hiddenimports += collect_submodules("app.custom")

# ── pywebview 平台后端 (动态导入, PyInstaller 默认抓不到) ────────────
hiddenimports += collect_submodules("webview")
hiddenimports += collect_submodules("webview.platforms")
# pywebview 运行时依赖链 (webview/__init__ 顶层 import proxy_tools, Windows 端
# 还要 bottle/clr_loader/pythonnet)。显式声明为金丝雀: 构建环境缺这些包时
# PyInstaller 直接报错, 而不是静默产出启动即崩的包 (曾因 venv 缺 proxy_tools
# 发布过启动崩溃版本)。
hiddenimports += ["proxy_tools", "bottle", "clr_loader", "pythonnet"]

# ── 凭据落盘加密 (app/services/secret_box.py) ─────────────────────────
# AESGCM 是函数内延迟 import, 静态分析扫得到; 显式再声明一次当金丝雀:
# 构建环境少装 cryptography 时直接报错, 而不是产出一个「配了 Key 才崩」的包。
hiddenimports += ["cryptography.hazmat.primitives.ciphers.aead"]

# ── 系统托盘 (app/desktop_tray.py) ───────────────────────────────────
# pystray 顶层按平台动态 import 后端 (_win32/_darwin/_xorg/...), 只声明当前
# 平台那个 —— 别用 collect_submodules: 它 import 全部后端, Linux 构建机上
# 缺 gi 会炸。图标在运行时按路径读, 必须落 datas。
hiddenimports += [
    "pystray",
    {"win32": "pystray._win32", "darwin": "pystray._darwin"}.get(
        sys.platform, "pystray._xorg"
    ),
]
datas += [(str(ROOT / "brand" / "icon.ico"), "brand")]

# ── 系统通知后端 (winotify/plyer 按平台动态导入) ─────────────────────
if sys.platform == "win32":
    hiddenimports += collect_submodules("winotify")
hiddenimports += collect_submodules("plyer")
hiddenimports += collect_submodules("plyer.platforms")

# ── uvicorn 动态导入的模块 (loop/protocol/logging 按字符串加载) ──────
hiddenimports += [
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
]

# ── fastapi / pydantic 元数据 (版本检测用) ───────────────────────────
# 注意: 任何用 importlib.metadata.version() 读版本的包, 都必须 copy_metadata,
# 否则 frozen 后报 PackageNotFoundError。
# 用容错写法: 不存在的包跳过, 避免不同环境 (有无装某依赖) 导致构建失败。
def _safe_metadata(pkg):
    """收集包元数据, 包不存在时静默跳过。"""
    try:
        return copy_metadata(pkg)
    except Exception:
        return []

for pkg in (
    "fastapi", "pydantic", "pydantic_settings", "starlette", "anyio",
    "uvicorn", "polars", "duckdb", "pyarrow", "httpx", "numpy", "pandas",
    "openai", "platformdirs", "winotify", "plyer", "apscheduler",
    "python-dotenv", "fastexcel",
):
    datas += _safe_metadata(pkg)

# ── 随包资源 (只读, 放进 _MEIPASS) ────────────────────────────────────
# 前端 dist → static/ (config.py frozen 模式读 _MEIPASS/static)
datas += [(FRONTEND_DIST, "static")]
# frontend_v2/package.json → 包根 (app/__init__.py frozen 模式读 _MEIPASS/package.json,
# __version__ 与安装包 AppVersion / 页面显示同源, 版本号只改 package.json 一处)
datas += [(str(ROOT / "frontend_v2" / "package.json"), ".")]
# VERSION → 包根 (config_backup 的 manifest 记来源版本; dev 读仓库根 VERSION)
datas += [(str(ROOT / "VERSION"), ".")]
# 研究模板 → app/strategy/research/ (importlib 动态加载, 不能进 PYZ; 挖掘功能依赖)
datas += [(RESEARCH_TEMPLATE, "app/strategy/research")]
# 策略种子 → app/strategy/seeds/ (启动时按路径读取种入 custom, 不进 PYZ)
datas += [(str(ROOT / "backend" / "app" / "strategy" / "seeds"), "app/strategy/seeds")]
# AI 策略编写规范 → app/strategy/prompts/ (ai_generator / prompt_builder / 助手
# 都按 __file__ 相对路径读取)。漏收时生成链路只拿到系统前缀、没有文件结构/
# 字段/矩阵 API 规范, 模型产出的策略必被校验拒绝 —— 必须落盘。
_PROMPTS_DIR = ROOT / "backend" / "app" / "strategy" / "prompts"
if not (_PROMPTS_DIR / "strategy-guide-compact.md").is_file():
    raise SystemExit(
        "打包失败: 缺少 backend/app/strategy/prompts/strategy-guide-compact.md; "
        "AI 策略生成依赖该规范, 不能产出不完整的安装包"
    )
datas += [(str(_PROMPTS_DIR), "app/strategy/prompts")]

# 组网组件不再打进安装包: 约 25MB 的无签名 PE + Npcap 组件 (Packet.dll) 会让
# 整个 Setup.exe 被杀软重点扫描/误报, 且多数用户用不到组网。改为首次使用时
# 由 app/services/component_download.py 从 R2 下载到 data/components/easytier/。
# mesh_bootstrap 先找该目录, 再退回 _MEIPASS/easytier (老版本安装包的兼容路径)。

# ── 排除不需要的重型依赖 (只排除 vectorbt 绘图/交互栈) ───────────────
# numba/llvmlite 不进 excludes: 回测引擎与矩阵内核直接依赖, 排除后冻包内
# 只会走纯 Python 兜底或直接 ImportError (见 tests/test_packaging_spec.py)。
excludes = [
    "vectorbt",
    "matplotlib",
    "plotly",
    "ipywidgets",
    "nbformat",
    "nbconvert",
    "jupyter",
    "IPython",
    "pytest",
    "pytest_asyncio",
    "ruff",
    "mypy",
]

a = Analysis(
    [str(ROOT / "backend" / "app" / "desktop.py")],
    pathex=[str(ROOT / "backend")],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[_LITE_HOOK] if _IS_LITE else [],
    excludes=excludes,
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=_APP_DIR,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,           # UPX 压缩原生库常导致崩溃, 关闭
    console=False,       # 桌面应用: 不显示控制台窗口 (_guard_streams 守护 stdout/stderr)
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=APP_ICON,      # 应用图标 (与 favicon/logo 一致)
    # Windows 版本资源: 资源管理器能显示产品名/版本/版权, 也让 PE 看起来像
    # 正规发布的软件而不是裸编译产物 (杀软启发式会参考元数据完整性)。
    version=_version_file,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name=_APP_DIR,
)

# ── macOS: 封装成 .app 包 ────────────────────────────────────────────
# Windows/Linux: 上面 COLLECT 产出的 onedir 目录即是最终产物。
# macOS: 额外加 BUNDLE, 把目录包装成标准 .app (Contents/MacOS/...),
# 这样 Dock/Finder 能识别, 用户可双击启动, 并显示自定义 .icns 图标。
# BUNDLE 必须引用上面的 COLLECT (coll), 它会把 coll 的产物搬进 .app。
#
# PyInstaller 6 BUNDLE 关键参数 (见 building/osx.py):
#   - version:            → CFBundleShortVersionString (默认 0.0.0, 必须显式传)
#   - info_plist (单数!):  用户自定义键, update 合并进默认 plist, 可覆盖任意字段
if _IS_MACOS:
    app = BUNDLE(
        coll,
        name=f"{_APP_DIR}.app",
        icon=APP_ICON,
        # bundle_identifier 必须与完整版不同, 否则 LaunchServices 认为同一个应用,
        # 两者不能并存安装。
        bundle_identifier="com.tickflow.stockpanel.lite" if _IS_LITE else "com.tickflow.stockpanel",
        version=APP_VERSION,   # → CFBundleShortVersionString / CFBundleVersion
        info_plist={
            "CFBundleName": "Tick Stock Panel Lite" if _IS_LITE else "Tick Stock Panel",
            "CFBundleDisplayName": _APP_DIR,
            "CFBundleVersion": APP_VERSION,
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "10.13",
        },
    )
