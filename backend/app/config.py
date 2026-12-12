"""全局配置 — 从环境变量 / .env 读取。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# ── 运行环境检测 ──────────────────────────────────────────
# PyInstaller 打包后: __file__ 指向临时解压目录 _MEIPASS, 不能作为路径基准。
# 此时:
#   - 只读资源 (前端 dist) 放在 _MEIPASS 内
#   - 可写用户数据 (data_dir) 放在可执行文件旁的用户目录
# 非 frozen 模式 (开发/Docker): 保持原有 __file__ 推导, 行为完全不变。
_IS_FROZEN = getattr(sys, "frozen", False)

# 产品名 — 打包身份 (macOS 数据目录 / 窗口标题) 的唯一来源。
# lite 版由 packaging/lite_runtime_hook.py 在启动前把 PROFILE=lite 写进环境,
# 这里据此换名, 让 lite 与完整版可以并存安装、各自独立的数据目录。
_APP_DIRNAME = "H-Quant-Lite" if os.environ.get("PROFILE", "").lower() == "lite" else "H-Quant"


def _user_data_root() -> Path:
    """桌面版用户数据根目录。

    定位策略 (按优先级):
      1. 环境变量 DATA_DIR (pydantic-settings 自动注入到 settings.data_dir, 不在此处理)
      2. 打包桌面版:
         - macOS: ~/Library/Application Support/H-Quant —— 必须在 .app 包外。
           升级用新 H-Quant.app 替换旧包时 Finder 会把整个旧包移入废纸篓,
           数据放包内 (≤0.3.6 的 exe 同级 data) 等于每次覆盖安装都被清空;
           App Support 是 mac 用户数据惯例位置, 替换 .app 永不触碰,
           也规避向 /Applications 包内写入的权限问题。包内旧数据由
           KlineRepository._migrate_legacy_data_dir() 首次启动自动搬出。
         - Windows/Linux: exe 同级的 data/ 子目录 (<安装目录>/data/)
           —— 与程序同处一个总目录 (用户选择的安装目录), 视觉直观, 便于备份/迁移。
      3. 非 frozen (开发模式): 项目根 data/

    为什么 Windows 不用 platformdirs 默认 (%LOCALAPPDATA%) 作为主路径:
      - 落在 C 盘系统目录, 用户不易察觉, 占系统盘空间
      - 用户期望「数据跟随程序」(便于备份/迁移)
    为什么放 {app}/data (exe 旁的 data/) 而非 {app} 外的兄弟目录:
      - 用户体验: 用户选了安装目录, 自然期望「程序和数据都在这」, 单一总目录更直观。
      - 数据安全: Inno Setup 覆盖安装(升级)时只往 {app} 写新程序文件, 不会清空
        目录里不在安装清单上的运行时文件 (data/ 即此类), 故覆盖安装不丢数据。
        (注意: 卸载时需在 .iss 中豁免 data/, 见 packaging/hquant.iss 的 [UninstallDelete]。)
    旧版本数据迁移: 见 KlineRepository._migrate_legacy_data_dir(), 老用户首次启动自动搬迁。
    """
    # 打包桌面版
    if _IS_FROZEN:
        # macOS: 数据放 .app 包外 (升级替换 App 不丢数据), 位置为 mac 惯例路径
        if sys.platform == "darwin":
            return Path.home() / "Library" / "Application Support" / _APP_DIRNAME
        # Windows/Linux: exe 同级的 data/ 子目录 (与程序同一总目录, 覆盖安装不丢数据)
        exe_dir = Path(sys.executable).resolve().parent
        return exe_dir / "data"

    # 开发模式: 项目根 data/
    return _PROJECT_ROOT / "data"


def _resource_root() -> Path:
    """只读资源根目录。

    frozen: PyInstaller 解压目录 (_MEIPASS)
    非 frozen: 项目根目录 (源码树)
    """
    if _IS_FROZEN:
        # sys._MEIPASS 是 PyInstaller 注入的解压根
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    return Path(__file__).resolve().parent.parent.parent


def _project_root() -> Path:
    """项目根目录 (非 frozen 用)。"""
    return Path(__file__).resolve().parent.parent.parent


_PROJECT_ROOT = _project_root()
_RESOURCE_ROOT = _resource_root()


def _env_file() -> Path:
    """定位 .env。

    打包版: 优先读 exe 同目录的 .env (安装目录固定, 不依赖启动时的 CWD ——
    从别处双击启动时 CWD 可能是 System32, 读不到 .env 就等于没配 AI 密钥);
    找不到再退回 CWD 相对路径, 保持旧行为可用。
    """
    override = os.environ.get("TICKFLOW_ENV_FILE")
    if override:
        return Path(override)
    if _IS_FROZEN:
        beside = Path(sys.executable).resolve().parent / ".env"
        return beside if beside.is_file() else Path(".env")
    return _RESOURCE_ROOT / ".env"


_ENV_FILE = _env_file()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(_ENV_FILE),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # AI
    ai_provider: str = "openai_compat"
    # OpenAI 系请求协议: chat_completions (兼容面最广) | responses (OpenAI 官方新协议)。
    ai_protocol: str = "chat_completions"
    ai_base_url: str = "https://llm.runninghub.ai/v1"
    ai_api_key: str = ""
    ai_model: str = "openai/gpt-6-astra-saver"
    ai_codex_command: str = "codex"
    ai_codex_reasoning_effort: str = ""
    # 默认浏览器风格 UA,绕过 Cloudflare 等 CDN/WAF 的 Bot 拦截(Issue #8)。
    # 用户可在 AI 设置页按需修改。
    ai_user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    )
    # AI 输出上限 (max_tokens) 与输入上下文窗口上限 (约 token)。
    # 任务级 max_tokens 会被钳制到 ai_max_output_tokens; 输入估算超出上下文窗口时给出明确报错。
    # 钳制仅封顶不放大: 现有任务最多请求 4500, 上调默认值只影响用户自行调高任务上限的场景。
    # 上下文 128000 对齐当前主流模型底线 (GPT/Claude/GLM/DeepSeek/Kimi 均 ≥128k); 可在 AI 设置里调整。
    ai_max_output_tokens: int = 16384
    ai_context_window: int = 128000
    # AI 助手工具轮次检查点: 连续 N 轮工具调用未完成时弹「继续/停止」卡; 0=不检查。
    ai_round_checkpoint: int = 100

    # Server
    host: str = "0.0.0.0"
    port: int = 3018
    log_level: str = "INFO"
    backtest_range_guard: bool = False
    backtest_matrix_disk_cache_enabled: bool = True
    backtest_matrix_cache_max_mb: int = 512
    backtest_matrix_cache_prewarm: bool = True
    backtest_matrix_cache_prewarm_years: int = 5

    # polars collect 并发闸 — polars 共享执行器在多线程并发 collect 下存在死锁
    # (上游 #24448/#25754 同族), 限流并发是社区验证的缓解手段。background 限额
    # 保证预热/增量等后台计算不占满闸位饿死页面读请求。
    polars_collect_permits: int = 4
    polars_collect_background_permits: int = 2

    # 后端自愈看门狗 — 探测 collect 闸与全局写锁, 连续失败即退出交由
    # supervisor 拉起 (见 app/watchdog.py)。误伤防护靠保守阈值。
    watchdog_enabled: bool = True
    watchdog_interval_s: float = 30.0
    watchdog_probe_timeout_s: float = 15.0
    watchdog_failure_threshold: int = 2

    # 策略批量执行 (run_all / 策略页全量跑) 的并发 worker 上限。实测 2026-09-07:
    # polars eager 操作内部已多线程并行, 外层再并发 4 worker 属超订, 41 策略
    # 299.6s 慢于串行 — 默认 1 (串行)。保留开关供配合 POLARS_MAX_THREADS 调优实验。
    strategy_run_all_workers: int = 1

    # run_all 渐进式返回: HTTP 同步等待时限 (秒)。策略按历史耗时升序执行,
    # 到点后已算完的随响应返回, 未算完的转后台继续算并逐个写入策略缓存,
    # 前端轮询 cached-summary 点亮卡片。0 = 关闭 (整段阻塞, 旧行为)。
    strategy_run_all_first_return_s: float = 15.0

    # 同步路由 (def) 线程池容量: Starlette/anyio 默认 40。看板自动刷新 +
    # 多标签页 + 长计算路由并存时 40 容易排队, 调大仅提高上限 (按需创建)。
    api_sync_thread_pool: int = 32

    # DuckDB 资源上限 — 默认 threads=CPU核数、memory_limit≈物理内存80% 是**单进程**
    # 预算, 与本进程的 polars 内存互不知情。同步期间两者叠加会吃满物理内存触发
    # zram 换页, 所有接口一起卡住 (2026-11-12 实测: 15GB 机器 available 仅剩 3GB,
    # zram 已用 11GB)。设为 0 表示交给 DuckDB 默认。
    #
    # memory_limit 留空 = 按整机内存自动给 (min(4GB, 物理内存/4)): DuckDB 默认是
    # 物理内存的 80%, 7GB 机器上就是 5.6GB, 加上本进程自己的 polars 占用, 一次大
    # 扫描就能把整机拖进换页。
    duckdb_threads: int = 4
    duckdb_memory_limit: str = ""
    # parquet 元数据缓存 (文件 footer + 列统计)。开着: 全库 1.5 万个 parquet 的
    # 元数据常驻 ~350-600MB; 关掉: 状态页聚合查询中位 0.97s→0.80s、最慢 1.72s→0.98s
    # (实测, 4 张慢表)。auto = 物理内存 ≥ 8GB 才开 (内存充裕时换这点延迟划算;
    # 小内存机器上 400MB 常驻是真金白银)。
    duckdb_metadata_cache: str = "auto"

    # 中心数据服务 (团队自建的统一取数服务, 见 app/plugins/center)。
    # 客户端以数据中心为唯一内置行情源 (eltdx 已移除)。令牌走 CENTER_TOKEN
    # 环境变量或设置页写入 secrets.json (不放在这里, 避免落进 config 快照)。
    #
    # 默认值只在**打包桌面版**指向 EasyTier 新网段里的中心: 客户端启动时
    # mesh_bootstrap 先建 TUN 接入 10.144.0.0/16, 所以默认值可直接用。
    #
    # 非打包 (开发 / 服务器 / 自建内网) 必须保持空: auth.mode() 以「center_url
    # 是否非空」判定认证模式, 若这里给默认值, 所有自建部署都会被误判成中心模式,
    # 本地密码模式 (AUTH_PASSWORD bootstrap / setup) 全部失效。两者用 CENTER_URL
    # 覆盖 (pydantic-settings 环境变量优先于默认值)。
    center_url: str = "http://10.144.0.2:3020" if _IS_FROZEN else ""

    # 公网节点控制器 (tracker)。客户端向它报心跳、从它拿邻居 IP 列表,
    # 再直连邻居整文件拉分区。与 center_url 是两件事: 中心给数据 (兜底),
    # tracker 只告诉你「谁在线」, 不存数据也不转发数据。
    #
    # 打包版有默认值 (公网 VPS); 源码运行默认空 → 不报心跳、不做种, 只从中心取数,
    # 这样开发机不会在别人的候选列表里冒出来。要联调对等时显式设 TRACKER_URL。
    tracker_url: str = "http://116.62.181.59:42100" if _IS_FROZEN else ""

    # 运行组件下载基址 (R2 公开桶, 与更新清单同域)。
    # 安装包不再内置组网二进制 (约 25MB, 且是杀软误报主因), 首次使用时从
    # 这里按平台下载。源码部署同样指向这个公开桶: 开发机要用 EasyTier 网段
    # (dev.ps1 会显式建网), 没基址就装不上组件。**要不要提示用户下载**由
    # component_download._required() 决定 (桌面版才弹), 源码部署不打扰。
    update_base_url: str = "https://pub-ca588f64114640eba1c795d23d960d13.r2.dev"
    # 已废弃: 客户端恒以 center 为内置源, 不再需要切流开关。保留字段仅为兼容
    # 旧 .env/env 变量不报错, 值不再影响路由。
    center_primary: bool = False

    # Auth — 首次启动时预置访问密码(明文, 仅用于初始化, 详见 services/auth.bootstrap_from_env)
    # 公网服务器部署时免去 SSH 端口转发设密码的麻烦。写入 auth.json(哈希)后即不再读取。
    auth_password: str = ""

    # Data — frozen: exe 同级 data/ 子目录; 非 frozen: 项目根 data/
    # (均可被环境变量 DATA_DIR 覆盖, pydantic-settings 自动注入)
    data_dir: Path = _user_data_root()

    # 静态文件(前端 dist) — frozen: 资源目录的 static/; 非 frozen: frontend_v2/dist
    static_dir: Path = _RESOURCE_ROOT / "static" if _IS_FROZEN else (_PROJECT_ROOT / "frontend_v2" / "dist")

    # 部署档位: full = 全部核心域; lite = 只留策略/回测/QMT 导出/模拟盘
    # (见 app/main.py 的 _LITE_ROUTERS 白名单与 docs/lite-build-plan.md)。
    # lite 只影响「注册哪些 router」与前端 dist, 不改任何数据/落盘口径。
    profile: str = "full"

    # 冷启动自动同步: 盘上还没有日K (新装 / 清空 data/) 时, 启动后自动跑一遍
    # 全量管道, 用户不用先去数据页点「补齐」。有数据就不跑, 不看进程是否重启过。
    cold_start_auto_sync: bool = True

    @model_validator(mode="after")
    def _resolve_paths(self) -> Settings:
        """确保 data_dir 是绝对路径（环境变量传入的相对路径基于项目根目录解析）。"""
        if not self.data_dir.is_absolute():
            # 相对路径基于项目根目录解析，而非 CWD
            self.data_dir = (_PROJECT_ROOT / self.data_dir).resolve()
        if self.backtest_matrix_cache_max_mb <= 0:
            raise ValueError("backtest_matrix_cache_max_mb must be positive")
        if self.backtest_matrix_cache_prewarm_years <= 0:
            raise ValueError("backtest_matrix_cache_prewarm_years must be positive")
        if self.ai_max_output_tokens <= 0:
            raise ValueError("ai_max_output_tokens must be positive")
        if self.ai_context_window <= 0:
            raise ValueError("ai_context_window must be positive")
        if self.polars_collect_permits < 2:
            raise ValueError("polars_collect_permits must be >= 2")
        if not 1 <= self.polars_collect_background_permits < self.polars_collect_permits:
            raise ValueError(
                "polars_collect_background_permits must be in [1, polars_collect_permits)"
            )
        if self.watchdog_interval_s <= 0 or self.watchdog_probe_timeout_s <= 0:
            raise ValueError("watchdog intervals must be positive")
        if self.watchdog_failure_threshold < 1:
            raise ValueError("watchdog_failure_threshold must be >= 1")
        if self.strategy_run_all_workers < 1:
            raise ValueError("strategy_run_all_workers must be >= 1")
        if self.strategy_run_all_first_return_s < 0:
            raise ValueError("strategy_run_all_first_return_s must be >= 0")
        return self


settings = Settings()


def _sanitize_no_proxy() -> None:
    """去掉 NO_PROXY 条目里 IPv6 方括号, 否则 httpx.Client() 构造即崩。

    httpx 0.28.1 把每个 NO_PROXY 条目拼成 URLPattern 匹配用; 带方括号的
    IPv6 (如 ``[::1]``) 不被 ``is_ipv6_hostname`` 识别, 走通配分支拼出非法
    pattern ``all://*[::1]``, 在 ``httpx.Client()`` 构造阶段抛
    ``Invalid port: ':1]'`` —— 还没发出任何请求, 于是所有依赖 httpx 的调用
    (中心行情 / 新闻 / 盘前) 全部"拉取失败"。脱掉方括号后 httpx 正确识别为
    IPv6 并生成合法 pattern, 语义等价。
    """
    for var in ("NO_PROXY", "no_proxy"):
        raw = os.environ.get(var)
        if not raw or "[" not in raw:
            continue
        parts = []
        for entry in raw.split(","):
            item = entry.strip()
            if item.startswith("[") and item.endswith("]"):
                item = item[1:-1]
            parts.append(item)
        os.environ[var] = ",".join(parts)


_sanitize_no_proxy()
