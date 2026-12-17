"""AI 策略生成器 — 读取策略开发文档 + 调用 LLM 生成策略代码。

职责: 接收用户自然语言描述 → 读取 prompts/strategy-guide.md → 调用 LLM → 返回策略代码。
不知道: 引擎内部、API、前端、配置持久化、回测。
"""
from __future__ import annotations

import ast
import hashlib
import importlib
import json
import logging
import math
import re
import sys
import types
from collections import OrderedDict
from pathlib import Path

from app.config import settings
from app.indicators.pipeline import ENRICHED_COLUMNS
from app.strategy import custom_signals
from app.strategy.ai_spec_check import AI_SPEC_ERROR_PREFIX, validate_ai_strategy_spec
from app.strategy.column_guard import _registered_signal_columns, check_strategy_source
from app.strategy.feature_deps import collect_referenced_columns
from app.strategy.matrix_api_check import (
    API_ERROR_PREFIX,
    api_error_message,
    check_matrix_api_calls,
)
from app.strategy.scoring import VIRTUAL_SCORING_DEPENDENCIES

logger = logging.getLogger(__name__)

# 策略开发精简指南路径 (随 backend/app 打包进 Docker, 避免 .dockerignore 排除 docs/ 导致运行时缺失)
GUIDE_PATH = Path(__file__).resolve().parent / "prompts" / "strategy-guide-compact.md"


def _resolve_guide_path() -> Path | None:
    """定位精简指南; frozen 下 __file__ 指向 PYZ, 额外兜底 _MEIPASS。

    打包漏收 prompts/ 时返回 None —— 调用方必须明确报错 (缺规范生成的策略必被拒),
    不能静默用空规范继续生成。
    """
    candidates = [GUIDE_PATH]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "app" / "strategy" / "prompts" / GUIDE_PATH.name)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None

# QMT 可导出的后端白名单 —— 与 app/services/qmt_export.py 的 _supported() 同源。
# 受限自选 (auto_qmt) 只在这几档之间挑, 保证生成的策略都能导出 QMT 脚本。
_QMT_EXPORTABLE_BACKENDS = frozenset({"polars_expr", "matrix_native", "minute_filter"})

# 分钟策略导出只重算声明过的 csgi_ 盘中信号; 这些是 filter_minute_history
# 聚合输出需要的载体列, 不算「自算条件」(不会让 QMT 侧比回测多买)。
_MINUTE_PASSTHROUGH_COLUMNS = frozenset({
    "symbol", "date", "datetime", "open", "high", "low", "close", "volume", "amount",
})

_SYSTEM_PREFIX = """你是A股量化策略设计专家。根据用户描述的需求，参考下方的《策略开发指南》生成一个完整的策略Python文件。

文件与范围铁律（不可违反）:
1. 只创建这一个策略文件：只生成一个 .py 文件，绝不创建多文件、不拆分模块、不跨文件引用
2. 绝不触碰项目源码：不要写任何会修改 backend/、docs/、frontend/ 等现有文件的代码；不要 import os/sys/pathlib 等文件系统模块
3. 策略只落在自己的目录：AI 生成的策略只属于 data/strategies/ai/，文件名/ID 用 ai_ 前缀；不要引用 app/strategy/ 下的任何项目文件
4. Polars/历史/分钟策略只 import polars 和 datetime；matrix_native 策略只允许 import numpy 以及 from app.backtest.matrix import 所需矩阵协议和算子
5. 不要臆造 API 参数名：矩阵 API（make_signal_matrix / matrix_feature / valid_*）的参数名与顺序照抄指南里的签名；打分由 META["scoring"] 决定，不要自己传 scoring_features/scoring 这类不存在的参数

要求:
1. 用户可能调整的策略阈值通过 META["params"] 暴露，每项使用 id/label/type/default/min/max/step（type 支持 float/int/bool/select/date/string）；公式常数、固定窗口边界、布尔开关不必强行参数化
2. 遵循指南中的文件结构，但优先贴合用户规则，不要为了套模板歪曲策略含义
3. ENTRY_SIGNALS/EXIT_SIGNALS 根据策略逻辑自行选择匹配的信号列，不要照搬示例
4. scoring 必须是扁平的 {"字段名": 权重} 字典（禁止嵌套成 {"features": {...}} / {"weights": {...}}），权重根据策略核心逻辑定制，总和 = 1.0；日线键使用真实数值字段或 ma20_bias，分钟键只能使用盘中特征列（见指南，不能用 filter_minute_history 自造的列，QMT 导出只重算盘中特征），不得创造未输出的评分列
5. 按策略规则选择执行后端：filter() 能只用已注册信号拼出时才用 polars_expr，需要自算均线/量比/RSI/多日条件时必须用 matrix_native；minute_filter 的 ENTRY_SIGNALS 只能填文末「当前可用信号」里已存在的 csgi_*，不得编造未注册的 csgi_ 信号，规则需要日线指标计算时改用 matrix_native；禁止用无关的已注册信号或模板示例充当 filter；META.params 声明的每个参数必须在代码中实际读取并参与计算，不得留死参数或死赋值；不得照抄指南里的示例名称/描述/RULES/signal_limit_up 表达式
6. 直接输出Python代码，不要输出其他内容
7. 元数据必须使用模块顶层的 META = {...} 或 META: dict = {...}，不得省略或改名；并且必须定义所选执行后端要求的策略入口

--- 策略开发指南 ---

"""

_META_NAMES = ("META", "STRATEGY_META", "meta")
_FENCED_CODE_RE = re.compile(
    r"```(?P<language>[^\n`]*)\r?\n(?P<code>.*?)```",
    re.DOTALL,
)
_POLARS_ENTRYPOINT_ERROR = "找不到策略入口函数 filter() 或 filter_history()"
_POLARS_EXTRA_HISTORY_ERROR = "polars_expr 策略只能定义 filter()，不能定义 filter_history()"
_MATRIX_ENTRYPOINT_ERROR = "找不到 Matrix 策略入口 MATRIX_STRATEGY"
_MATRIX_EXTRA_ENTRYPOINT_ERROR = (
    "matrix_native strategy must not declare filter/filter_history/filter_minute_history"
)
# MatrixStrategy 是 runtime_checkable Protocol: isinstance 对「类对象」只查属性在不在,
# 于是 MATRIX_STRATEGY = MyStrategy (漏了括号) 能通过引擎的 isinstance 检查, 直到
# 调用 required_fields() 才炸 "missing 1 required positional argument: 'self'"。
_MATRIX_INSTANCE_ERROR = (
    "MATRIX_STRATEGY 必须是实例: 写成 MATRIX_STRATEGY = <类名>()，不能直接写类名"
)
_MINUTE_ENTRYPOINT_ERROR = "分钟策略必须只定义 filter_minute_history() 入口"
_HISTORY_ENTRYPOINT_ERROR = (
    "python_history_legacy 策略必须定义 filter_history() 入口, 且不能同时定义 filter()"
)
_SOURCE_CHECK_ERROR_PREFIX = "策略静态校验失败: "
_EMPTY_FILTER_ERROR = "选股逻辑为空: "
_QMT_EXPORT_ERROR_PREFIX = "生成结果导不出 QMT: "
_SIGNAL_MISMATCH_ERROR_PREFIX = "选股信号与规则不匹配: "
_UNUSED_PARAM_ERROR_PREFIX = "参数未使用: "
# 撮合层直接消费的风控参数键名 (与回测 overrides / 策略顶层常量同名)。
# 策略在 META.params 里声明这些 id 后由框架统一读取, 不需要在 compute_signals 里再引用。
_FRAMEWORK_RISK_PARAM_IDS = frozenset({
    "stop_loss",
    "take_profit",
    "exit_on_profit_open",
    "trailing_stop",
    "trailing_take_profit_activate",
    "trailing_take_profit_drawdown",
    "max_hold_days",
})
_PLACEHOLDER_META_ERROR_PREFIX = "模板占位元数据: "

# RULES/META 里出现这些指标族关键字时, filter() 用的已注册信号必须至少命中一个同族;
# 完全不相交 = 模型用无关信号凑数 (例如 RSI 规则填 signal_boll_breakdown_lower)。
_RULE_FAMILY_PATTERNS = {
    "ma": re.compile(
        r"均线|金叉|死叉|上穿|下穿|多头排列|空头排列|(?<![a-z])ma\d+|(?<![a-z])ma(?![a-z])",
        re.IGNORECASE,
    ),
    "macd": re.compile(r"macd", re.IGNORECASE),
    "boll": re.compile(r"boll|布林", re.IGNORECASE),
    "volume": re.compile(r"放量|缩量|量比|成交量|量能|volume", re.IGNORECASE),
    "breakout": re.compile(r"新高|新低|最高价|最低价", re.IGNORECASE),
    "limit": re.compile(r"涨停|跌停|连板|limit[_ ]?up|limit[_ ]?down", re.IGNORECASE),
    # 下面这些指标族没有对应已注册信号: 规则提到它们时, 任何已注册信号都算不匹配,
    # 正确出路是 matrix_native 自算。
    "rsi": re.compile(r"rsi", re.IGNORECASE),
    "kdj": re.compile(r"kdj", re.IGNORECASE),
    "atr": re.compile(r"\batr\b", re.IGNORECASE),
    "change": re.compile(r"涨幅|涨跌幅|change_pct", re.IGNORECASE),
}
_SIGNAL_FAMILY_PREFIXES = (
    ("signal_ma", "ma"),
    ("signal_macd", "macd"),
    ("signal_boll", "boll"),
    ("signal_volume", "volume"),
    ("signal_n_day", "breakout"),
    ("signal_limit", "limit"),
    ("signal_broken_limit", "limit"),
)


def _signal_family(signal: str) -> str | None:
    for prefix, family in _SIGNAL_FAMILY_PREFIXES:
        if signal.startswith(prefix):
            return family
    return None


def _referenced_filter_columns(code: str, tree: ast.Module) -> tuple[set[str], bool]:
    """只收集 filter() 及其调用的本文件辅助函数引用的列。"""
    filter_node = next(
        (node for node in tree.body
         if isinstance(node, ast.FunctionDef) and node.name == "filter"),
        None,
    )
    if filter_node is None:
        return set(), False
    module_functions = {
        node.name: node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    segments: list[str] = []
    visited: set[str] = set()
    stack = [filter_node]
    while stack:
        current = stack.pop()
        if current.name in visited:
            continue
        visited.add(current.name)
        segment = ast.get_source_segment(code, current)
        if segment:
            segments.append(segment)
        for child in ast.walk(current):
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Name):
                callee = module_functions.get(child.func.id)
                if callee is not None and callee.name not in visited:
                    stack.append(callee)
    return collect_referenced_columns(segments)


def _strip_unfenced_reasoning(content: str) -> str:
    """模型偶尔漏写 ``` 代码围栏, 直接把思考过程接在代码前面。

    从第一个顶层 Python 语句行 (import/from/META/class/def) 截起, 丢掉前面的
    自然语言推理; 找不到就原样返回, 交给语法校验报错。
    """
    lines = content.splitlines()
    for index, line in enumerate(lines):
        if re.match(
            r"^(?:import\s|from\s|META\s*[:=]|class\s|def\s|@\w|[A-Z][A-Z0-9_]*\s*=)",
            line,
        ):
            return "\n".join(lines[index:]).strip()
    return content.strip()

_POLARS_SCORING_FIELDS = frozenset(
    name
    for name in ENRICHED_COLUMNS
    if name not in {"symbol", "date", "name"} and not name.startswith("signal_")
) | frozenset(VIRTUAL_SCORING_DEPENDENCIES)
# 矩阵与 polars 拿到的是同一批 enriched 列, 评分字段可用范围也就该一致 ——
# 之前矩阵这张表是手写的短名单, 把 macd_hist / macd_dif 这类真实列判成「不可用」,
# 模型于是把明明存在的字段换成编造的 price_trend / trend_strength。
_MATRIX_SCORING_FIELDS = _POLARS_SCORING_FIELDS


# ================================================================
# 策略安全校验辅助 (GH #475: 静态黑名单可被别名/拼接/模块命名空间绕过)
# ================================================================
_DUNDER_RE = re.compile(r"__[A-Za-z0-9_]*__")
# dunder 名字/字符串白名单: `if __name__ == "__main__"` 常见且无害
_BENIGN_DUNDER_NAMES = frozenset({"__name__"})
_BENIGN_DUNDER_TEXTS = frozenset({"__name__", "__main__"})

# 危险内建: 任何引用 (Load) 都拒绝, 不只直接调用 —
# `g = getattr` 是纯赋值 (无 Call 节点), 调用 g(...) 时 func.id 也不是 getattr。
_FORBIDDEN_REF_NAMES = frozenset({
    "open", "exec", "eval", "compile", "__import__",
    "globals", "locals", "vars", "dir", "getattr",
    "setattr", "delattr", "type", "input", "breakpoint",
    "memoryview", "exit", "quit",
})

# 危险属性名: 按属性名匹配任意接收者 (x.system() 也拦)。收录进程/命令执行、
# 文件读写原语与常见模块命名空间句柄;
# 不能收录 open/type/dir 等 — market.open 是合法行情列名。
_FORBIDDEN_ATTR_NAMES = frozenset({
    # 进程与命令执行
    "system", "popen", "Popen", "spawn", "spawnl", "spawnle", "spawnlp",
    "spawnlpe", "spawnv", "spawnve", "spawnvp", "spawnvpe", "posix_spawn",
    "posix_spawnp", "fork", "forkpty", "execv", "execve", "execvp", "execvpe",
    "execl", "execle", "execlp", "execlpe", "check_call", "check_output",
    "getoutput", "getstatusoutput", "startfile", "kill", "killpg",
    # 模块命名空间句柄 (点进去即拿到 os/sys/subprocess 等)
    "os", "sys", "io", "importlib", "builtins", "subprocess", "ctypes",
    "ctypeslib", "pickle", "marshal", "shutil", "socket", "runpy", "pathlib",
    "posix", "nt", "ntpath", "posixpath", "genericpath", "platform",
    "sysconfig", "types", "typing", "dataclasses", "contextlib", "contextvars",
    "weakref", "multiprocessing", "asyncio", "threading", "webbrowser",
    "inspect", "faulthandler", "atexit", "distutils", "setuptools",
    "pkg_resources", "pip",
    # 文件读写原语 (polars / numpy 命名空间可直接调用)
    "write_csv", "write_parquet", "write_json", "write_ndjson", "write_ipc",
    "write_database", "write_excel", "sink_parquet", "sink_csv", "sink_ndjson",
    "sink_ipc", "savetxt", "savez", "savez_compressed", "tofile", "fromfile",
    "read_csv", "read_parquet", "read_json", "read_ndjson", "read_ipc",
    "read_excel", "read_database", "scan_csv", "scan_parquet", "scan_ndjson",
    "scan_ipc", "loadtxt", "genfromtxt", "memmap", "load_module", "save",
    "load", "loads",
    # 类型对象句柄 (构造任意可调用/代码对象的原料)
    "Path", "PurePath", "ModuleType", "CodeType", "FunctionType", "MethodType",
    "BuiltinFunctionType", "LambdaType", "MappingProxyType",
})

_MODULE_ATTR_CACHE: dict[str, frozenset[str]] = {}
# 允许探测的模块根: 已加载的直接探测; 未加载时只对框架/科学计算库 import,
# 不对策略代码点名的任意模块名做 import (避免校验本身成为执行路径)。
_INTROSPECTABLE_ROOTS = frozenset({"polars", "numpy", "app", "datetime", "__future__"})


def _module_attr_names(module_path: str) -> frozenset[str]:
    """模块命名空间里的「模块对象」属性名 (os / shutil / json 等句柄)。

    策略拿到任意模块对象即可绕道任意代码执行 (pl.os.system / np.lib /
    np.ctypeslib...), 因此白名单模块的模块类型属性一律不可访问、不可 from
    导入。按模块动态探测 (跟随库版本自更新), 探测失败返回空集合 — 常见危险
    名仍由 _FORBIDDEN_ATTR_NAMES 兜住, 不因探测失败放行已知逃逸。
    """
    cached = _MODULE_ATTR_CACHE.get(module_path)
    if cached is not None:
        return cached
    try:
        module = sys.modules.get(module_path)
        if module is None:
            if module_path.split(".", 1)[0] not in _INTROSPECTABLE_ROOTS:
                raise ImportError(module_path)
            module = importlib.import_module(module_path)
        names = frozenset(
            name
            for name, value in vars(module).items()
            if isinstance(value, types.ModuleType)
        )
    except Exception:  # noqa: BLE001 — 探测失败不阻断校验, 走静态兜底
        names = frozenset()
    _MODULE_ATTR_CACHE[module_path] = names
    return names


def _is_dunder(name: str) -> bool:
    return bool(_DUNDER_RE.fullmatch(name))


def _fold_string(node: ast.AST) -> str | None:
    """尽量折叠字符串常量拼接 (`"__imp" + "ort__"`), 供 dunder 检查使用。

    非全常量表达式 (含 f-string 插值、变量) 返回 None, 不误判。
    """
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _fold_string(node.left)
        right = _fold_string(node.right) if left is not None else None
        if left is None or right is None:
            return None
        return left + right
    return None


def _dotted_name(node: ast.AST) -> str | None:
    """把 `a.b.c` 形式的属性链还原成点分字符串; 非纯名字链返回 None。"""
    parts: list[str] = []
    current = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return None
    parts.append(current.id)
    return ".".join(reversed(parts))


def _top_level_assignment(
    tree: ast.Module,
    name: str,
) -> tuple[ast.Name, ast.expr | None] | None:
    for node in tree.body:
        if isinstance(node, ast.Assign):
            target = next(
                (item for item in node.targets
                 if isinstance(item, ast.Name) and item.id == name),
                None,
            )
            if target is not None:
                return target, node.value
        elif isinstance(node, ast.AnnAssign) \
                and isinstance(node.target, ast.Name) \
                and node.target.id == name:
            return node.target, node.value
    return None


def find_meta_assignment(code: str) -> tuple[ast.Name, ast.Dict] | None:
    """Find a supported module-level META assignment without executing code."""
    tree = ast.parse(code)
    for name in _META_NAMES:
        found = _top_level_assignment(tree, name)
        if found is not None:
            target, value = found
            if not isinstance(value, ast.Dict):
                raise ValueError(f"{name} 必须是字面量字典")
            return target, value
    return None


def _replace_meta_value(code: str, key: str, value_repr: str) -> str:
    """把 META 里某个键的值整段替换为给定源码 (按 AST 字节偏移切, 支持多行)。"""
    found = find_meta_assignment(code)
    if found is None:
        return code
    _target, meta_node = found
    for key_node, value_node in zip(meta_node.keys, meta_node.values, strict=True):
        if not isinstance(key_node, ast.Constant) or key_node.value != key:
            continue
        lines = code.splitlines(keepends=True)
        start = value_node.lineno - 1
        end = (value_node.end_lineno or value_node.lineno) - 1
        start_col = value_node.col_offset
        end_col = value_node.end_col_offset or value_node.col_offset
        first = lines[start].encode("utf-8")
        if start == end:
            lines[start] = (
                first[:start_col] + value_repr.encode("utf-8") + first[end_col:]
            ).decode("utf-8")
        else:
            last = lines[end].encode("utf-8")
            lines[start:end + 1] = [
                (first[:start_col] + value_repr.encode("utf-8") + last[end_col:]).decode("utf-8")
            ]
        return "".join(lines)
    return code


def flatten_single_wrapper_scoring(code: str, meta: dict) -> tuple[str, dict]:
    """把 ``{"features": {字段: 权重}}`` / ``{"weights": {...}}`` 展平为扁平评分。

    模型偶尔会把评分包一层 features/weights。单层包装且内层是合法权重时形状
    无歧义, 直接改写源码; 其它嵌套形状原样返回, 交给校验报错并回炉。
    """
    scoring = meta.get("scoring")
    if not isinstance(scoring, dict) or len(scoring) != 1:
        return code, meta
    wrapper, inner = next(iter(scoring.items()))
    if wrapper not in {"features", "weights"} or not isinstance(inner, dict) or not inner:
        return code, meta
    if not all(
        isinstance(weight, (int, float)) and not isinstance(weight, bool)
        and math.isfinite(float(weight)) and weight >= 0
        for weight in inner.values()
    ):
        return code, meta
    if not math.isclose(
        sum(float(weight) for weight in inner.values()), 1.0, rel_tol=0.0, abs_tol=1e-6
    ):
        return code, meta
    flat = {str(name): float(weight) for name, weight in inner.items()}
    new_code = _replace_meta_value(code, "scoring", repr(flat))
    if new_code == code:
        return code, meta
    return new_code, AIStrategyGenerator._extract_meta(new_code)


def _strategy_execution_backend(tree: ast.Module, meta: dict | None = None) -> str:
    found = _top_level_assignment(tree, "EXECUTION_BACKEND")
    if found is not None:
        try:
            value = ast.literal_eval(found[1])
        except (ValueError, SyntaxError):
            value = None
        if isinstance(value, str):
            return value
    if isinstance(meta, dict) and isinstance(meta.get("execution_backend"), str):
        return meta["execution_backend"]
    if any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "filter_history"
        for node in tree.body
    ):
        return "python_history_legacy"
    return "polars_expr"


def _strategy_entrypoint_error(code: str, meta: dict | None = None) -> str | None:
    tree = ast.parse(code)
    backend = _strategy_execution_backend(tree, meta)
    entry_names = {
        node.name for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    if backend == "matrix_native":
        found = _top_level_assignment(tree, "MATRIX_STRATEGY")
        if found is None:
            return _MATRIX_ENTRYPOINT_ERROR
        # 必须是调用 (实例化)。裸类名会让 Protocol 的 isinstance 误判通过,
        # 报错拖到回测/导出时才出现, 那时用户已经以为生成成功了。
        if not isinstance(found[1], ast.Call):
            return _MATRIX_INSTANCE_ERROR
        if entry_names & {"filter", "filter_history", "filter_minute_history"}:
            return _MATRIX_EXTRA_ENTRYPOINT_ERROR
        return None
    if backend == "minute_filter":
        if (meta or {}).get("timeframes") != ["1m"]:
            return '分钟策略 META.timeframes 必须为 ["1m"]'
        asset_types = (meta or {}).get("asset_types")
        if asset_types is not None and list(asset_types) != ["stock"]:
            return '分钟策略 META.asset_types 必须为 ["stock"] (分钟回测/导出当前仅支持 A 股)'
        if "filter_minute_history" not in entry_names or entry_names & {"filter", "filter_history"} \
                or _top_level_assignment(tree, "MATRIX_STRATEGY"):
            return _MINUTE_ENTRYPOINT_ERROR
        return None
    if backend == "python_history_legacy":
        # 引擎加载期要求 python_history_legacy 只定义 filter_history ——
        # 生成期就拦, 否则代码过了校验却在加载时被拒 (smoke 只能报 unknown strategy)。
        if "filter_history" not in entry_names or "filter" in entry_names:
            return _HISTORY_ENTRYPOINT_ERROR
        return None
    # polars_expr: 引擎加载期要求只定义 filter, 不能混入 filter_history。
    if "filter_history" in entry_names:
        return _POLARS_EXTRA_HISTORY_ERROR
    if "filter" not in entry_names:
        return _POLARS_ENTRYPOINT_ERROR
    return None


def _qmt_export_problem(code: str, meta: dict | None = None) -> str | None:
    """auto_qmt 的生成期闸门: polars_expr 的 filter() 必须只吃 ENTRY_SIGNALS 里的信号。

    QMT 侧没有 polars, 导出时丢掉 filter()、只重算声明过的已注册信号
    (app/services/qmt_export.py 的 _filter_equivalence_error)。任何自算条件
    (close > ma20、量比阈值、多日比较) 导出后都会消失 → 脚本买得比回测多。
    这类策略只有在**导出那一步**才报错, 生成阶段的静态校验完全看不出来:
    用户看到的是「生成成功、回测成功、导出失败」。

    所以在这里提前拦: 生成期就判不过, 回炉走 matrix_native。
    """
    backend = (
        _strategy_execution_backend(ast.parse(code), meta)
        if meta is not None else "polars_expr"
    )
    if backend == "minute_filter":
        return _minute_export_problem(code)
    if backend != "polars_expr":
        return None
    tree = ast.parse(code)
    found = _top_level_assignment(tree, "ENTRY_SIGNALS")
    signals: set[str] = set()
    if found is not None:
        try:
            value = ast.literal_eval(found[1])
        except (ValueError, SyntaxError):
            return None  # 非字面量: 交给导出侧的运行期真值表校验, 这里不猜
        if isinstance(value, (list, tuple)):
            signals = {str(item) for item in value}
    referenced, uninferable = collect_referenced_columns([code])
    if uninferable:
        return None  # 动态列名无法静态证明, 同样交给导出侧
    extra = sorted(referenced - signals)
    if not extra and signals:
        return None
    detail = (
        "filter() 引用了信号之外的列 " + ", ".join(extra) if extra
        else "filter() 没引用任何信号, 而 ENTRY_SIGNALS 为空"
    )
    return _QMT_EXPORT_ERROR_PREFIX + (
        detail + "; QMT 导出只重算 ENTRY_SIGNALS 里声明的已注册信号, "
        "自算条件在 QMT 侧不存在 (导出后会买得比回测多)。"
        "改用 matrix_native + MATRIX_STRATEGY 实现同样的条件"
    )


def _signal_list(tree: ast.Module, name: str) -> set[str] | None:
    """顶层 NAME = [...] 字面量 → 集合; 非字面量返回 None (交给导出侧运行期校验)。"""
    found = _top_level_assignment(tree, name)
    if found is None:
        return set()
    try:
        value = ast.literal_eval(found[1])
    except (ValueError, SyntaxError):
        return None
    if not isinstance(value, (list, tuple)):
        return None
    return {str(item) for item in value}


def _minute_export_problem(code: str) -> str | None:
    """分钟策略的生成期闸门: 入场必须是声明过的 csgi_ 盘中信号。

    QMT 侧没有 polars, 导出时丢掉 filter_minute_history(), 只用 ENTRY_SIGNALS /
    EXIT_SIGNALS 里的盘中信号在 1 分钟 K 上重算并取上升沿。函数里任何
    「特征阈值 / 价格比较」导出后都会消失 → 买得比回测多, 所以生成期就拦。
    """
    tree = ast.parse(code)
    try:
        meta = AIStrategyGenerator._extract_meta(code)
    except ValueError:
        meta = {}
    if int(meta.get("daily_history_bars") or 0) > 0:
        return _QMT_EXPORT_ERROR_PREFIX + (
            "分钟策略不能用 daily_history_bars 依赖日线历史; "
            "QMT 导出只重算 csgi_ 盘中信号, 日线上下文导出后不存在"
        )
    entry = _signal_list(tree, "ENTRY_SIGNALS")
    exit_ = _signal_list(tree, "EXIT_SIGNALS")
    if entry is None or exit_ is None:
        return None
    signals = entry | exit_
    non_csgi = sorted(name for name in signals if not name.startswith("csgi_"))
    if non_csgi:
        return _QMT_EXPORT_ERROR_PREFIX + (
            "分钟策略的信号必须是盘中信号 csgi_*: " + ", ".join(non_csgi)
            + "; 请先在「自定义信号」里创建 timeframe=intraday 的信号再引用"
        )
    if not entry:
        return _QMT_EXPORT_ERROR_PREFIX + (
            "分钟策略必须把入场条件写成盘中信号 csgi_* 并列入 ENTRY_SIGNALS; "
            "QMT 导出只重算这些声明, filter_minute_history 里的自算条件会丢失"
        )
    referenced, uninferable = collect_referenced_columns([code])
    if uninferable:
        return None
    extra = sorted(referenced - signals - _MINUTE_PASSTHROUGH_COLUMNS)
    if extra:
        return _QMT_EXPORT_ERROR_PREFIX + (
            "filter_minute_history() 引用了信号之外的列 " + ", ".join(extra)
            + "; QMT 导出只重算 ENTRY_SIGNALS/EXIT_SIGNALS 里声明的盘中信号, "
            "这些条件导出后不存在 (买得比回测多)。请把条件写成盘中信号"
        )
    if not (referenced & entry):
        return _QMT_EXPORT_ERROR_PREFIX + (
            "filter_minute_history() 没有使用 ENTRY_SIGNALS 里的任何信号; "
            "入场必须由声明的盘中信号驱动"
        )
    return None


# 生成链路要求同一策略重复生成得到同一代码; 部分推理网关即便 temperature=0
# 也不稳定, 因此按「完整提示词 + 模型/供应商」缓存原始输出。
# ponytail: 进程内 LRU (64 条)。上限是重启/多 worker 后缓存不共享;
# 需要跨进程确定性时, 换服务端固定 seed 或把该缓存落到 data/ 下。
_LLM_CACHE_MAX = 64
_LLM_CACHE: OrderedDict[str, str] = OrderedDict()


def _llm_cache_key(messages: list[dict]) -> str:
    from app.services import ai_provider

    try:
        model = ai_provider.current_ai_model()
        provider = ai_provider.current_ai_provider()
        base_url = ai_provider.secrets_store.get_ai_config(
            "ai_base_url", settings.ai_base_url
        )
    except Exception:  # noqa: BLE001 — 无法读取配置时仅按消息区分
        model = provider = base_url = ""
    payload = json.dumps(
        {"messages": messages, "model": model, "provider": provider, "base_url": base_url},
        ensure_ascii=False, sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _llm_cache_get(key: str) -> str | None:
    value = _LLM_CACHE.get(key)
    if value is not None:
        _LLM_CACHE.move_to_end(key)
    return value


def _llm_cache_put(key: str, value: str) -> None:
    _LLM_CACHE[key] = value
    _LLM_CACHE.move_to_end(key)
    while len(_LLM_CACHE) > _LLM_CACHE_MAX:
        _LLM_CACHE.popitem(last=False)


class AIStrategyGenerator:
    """AI 策略生成器"""

    def __init__(
        self, *, execution_backend: str | None = None, data_dir: Path | None = None
    ) -> None:
        self._guide_cache: str | None = None
        self._data_dir = data_dir if data_dir is not None else settings.data_dir
        # AI 生成的策略一律要求导得进 QMT —— 用户拿到的代码要能直接回测 → 导出 →
        # 上 QMT 实盘。python_history_legacy 在 QMT 侧没有等价物, 生成出来只能
        # 停在回测, 所以整条生成链路不再提供。白名单恒生效。
        self._allowed_backends: frozenset[str] = _QMT_EXPORTABLE_BACKENDS
        if execution_backend in (None, "", "auto", "auto_qmt"):
            # 由模型在可导出后端里自选 (它们之间可以互相改写, 不失语义)。
            self._execution_backend = None
        elif execution_backend in _QMT_EXPORTABLE_BACKENDS:
            self._execution_backend = execution_backend
        else:
            raise ValueError(
                "AI 策略生成只支持可导出 QMT 的后端 "
                f"{sorted(_QMT_EXPORTABLE_BACKENDS)}, 收到 {execution_backend!r}"
            )

    def _get_guide(self) -> str:
        if self._guide_cache is None:
            path = _resolve_guide_path()
            if path is None:
                # 打包漏收 prompts/ 时, 模型只拿到系统前缀、没有文件结构与字段规范,
                # 生成的策略必然被校验拒绝; 静默降级只会让用户看到一连串莫名报错。
                raise RuntimeError(
                    "策略编写规范缺失 (prompts/strategy-guide-compact.md); "
                    "当前安装包不完整, 请重新安装或升级到最新版本"
                )
            self._guide_cache = path.read_text(encoding="utf-8")
        columns = self._signal_columns()
        catalog = "\n".join(f"- `{column}`" for column in columns)
        return self._guide_cache + "\n\n## 当前可用信号\n\n" + (
            catalog or "当前信号库为空，ENTRY_SIGNALS 和 EXIT_SIGNALS 应设为 []。"
        )

    def _signal_columns(self) -> list[str]:
        columns = set(_registered_signal_columns(self._data_dir))
        try:
            signals = custom_signals.load_all(self._data_dir)
            columns.update(custom_signals.build_intraday_expressions(signals))
        except Exception as exc:  # noqa: BLE001 — 盘中信号注册表不可用时不影响日线生成
            logger.debug("ai_generator: 盘中信号注册表不可用: %s", exc)
        return sorted(
            column for column in columns
            if column.startswith(("signal_", "csg_", "csgi_"))
        )

    async def generate(self, user_prompt: str) -> dict:
        """根据用户描述生成策略代码

        Returns: {"code": str, "meta": dict, "valid": bool, "error": str | None}
        """
        guide = self._get_guide()

        # 调用 LLM
        code = await self._call_llm(user_prompt, guide)
        result = self.validate_code(code)
        if self.needs_structural_repair(result):
            return await self.repair_code(result["code"], result["error"])
        return result

    async def stream(self, user_prompt: str):
        """Yield generated strategy code deltas from the configured AI provider."""
        from app.services.ai_provider import STRATEGY_GENERATION_SEED, stream_ai_text

        guide = self._get_guide()
        messages = [
            {"role": "system", "content": _SYSTEM_PREFIX + guide},
            {"role": "user", "content": user_prompt},
        ]
        key = _llm_cache_key(messages)
        cached = _llm_cache_get(key)
        if cached is not None:
            yield cached
            return
        chunks: list[str] = []
        async for chunk in stream_ai_text(
            messages,
            temperature=0.0,
            # None = 不传上限: 策略代码较长, 推理模型思考 token 计入预算会截断代码
            max_tokens=None,
            seed=STRATEGY_GENERATION_SEED,
        ):
            chunks.append(chunk)
            yield chunk
        _llm_cache_put(key, "".join(chunks))

    def validate_code(self, code: str) -> dict:
        code = self._extract_code_block(code)

        # 验证
        try:
            self._validate_safety(code)
        except SyntaxError as e:
            return {
                "code": code,
                "meta": {},
                "valid": False,
                "error": f"Python 语法错误: {e.msg}",
            }
        except ValueError as e:
            return {
                "code": code,
                "meta": {},
                "valid": False,
                "error": str(e),
            }

        # 试加载获取 META
        try:
            meta = self._extract_meta(code)
        except Exception as e:
            return {
                "code": code,
                "meta": {},
                "valid": False,
                "error": f"解析META失败: {e}",
            }

        # 单层 features/weights 包装的评分形状无歧义, 先展平再校验。
        code, meta = flatten_single_wrapper_scoring(code, meta)

        backend = _strategy_execution_backend(ast.parse(code), meta)
        if self._execution_backend is not None and backend != self._execution_backend:
            return {"code": code, "meta": meta, "valid": False,
                    "error": f"生成结果执行后端必须保持为 {self._execution_backend}"}
        if backend not in self._allowed_backends:
            return {"code": code, "meta": meta, "valid": False,
                    "error": "生成结果执行后端必须是 "
                             + " 或 ".join(sorted(self._allowed_backends))
                             + " (只有这几档能导出 QMT, 生成的策略要能走到实盘)"}
        entrypoint_error = _strategy_entrypoint_error(code, meta)
        if entrypoint_error:
            return {
                "code": code,
                "meta": meta,
                "valid": False,
                "error": entrypoint_error,
            }

        try:
            self._validate_meta_semantics(code, meta)
        except ValueError as e:
            return {
                "code": code,
                "meta": meta,
                "valid": False,
                "error": str(e),
            }

        try:
            self._validate_signals(code, backend)
            self._validate_source_columns(code, meta, self._data_dir)
        except ValueError as e:
            return {
                "code": code,
                "meta": meta,
                "valid": False,
                "error": str(e),
            }

        try:
            self._validate_filter_has_logic(code, meta)
            self._validate_polars_rule_alignment(code, meta)
        except ValueError as e:
            return {
                "code": code,
                "meta": meta,
                "valid": False,
                "error": str(e),
            }

        export_problem = _qmt_export_problem(code, meta)
        if export_problem:
            return {
                "code": code,
                "meta": meta,
                "valid": False,
                "error": export_problem,
            }

        # 矩阵 API 的参数名必须与真实签名一致: 模型常把「想要的功能」写成不存在的
        # 参数 (实测 scoring_features=), 静态校验看不出来, 到回测时才炸。
        api_problems = check_matrix_api_calls(code)
        if api_problems:
            return {
                "code": code,
                "meta": meta,
                "valid": False,
                "error": api_error_message(api_problems),
            }

        # 后端专属 import / 入口签名 / 矩阵静态契约 / RULES 等规范闸。
        try:
            validate_ai_strategy_spec(code, meta, backend)
        except ValueError as e:
            return {
                "code": code,
                "meta": meta,
                "valid": False,
                "error": str(e),
            }

        try:
            self._validate_params_used(code, meta)
        except ValueError as e:
            return {
                "code": code,
                "meta": meta,
                "valid": False,
                "error": str(e),
            }

        return {
            "code": code,
            "meta": meta,
            "valid": True,
            "error": None,
        }

    @staticmethod
    def needs_structural_repair(result: dict) -> bool:
        error = result.get("error") or ""
        return error.startswith("解析META失败:") or error in {
            _POLARS_ENTRYPOINT_ERROR,
            _POLARS_EXTRA_HISTORY_ERROR,
            _MATRIX_ENTRYPOINT_ERROR,
            _MATRIX_INSTANCE_ERROR,
            _MATRIX_EXTRA_ENTRYPOINT_ERROR,
            _MINUTE_ENTRYPOINT_ERROR,
            _HISTORY_ENTRYPOINT_ERROR,
        } or error.startswith((
            "META.params", "META.scoring", "生成结果执行后端", "分钟策略 META.timeframes",
            "ENTRY_SIGNALS", "EXIT_SIGNALS",
            # filter() 一个列都没引用 = 选全市场: 交回模型写出真正的选股条件。
            _EMPTY_FILTER_ERROR,
            _SIGNAL_MISMATCH_ERROR_PREFIX,
            _UNUSED_PARAM_ERROR_PREFIX,
            _PLACEHOLDER_META_ERROR_PREFIX,
            # 矩阵 API 参数名不合法 (臆造参数): 交回模型按真实签名改一遍。
            API_ERROR_PREFIX,
            # auto_qmt 的导出闸门: 自算条件的 polars_expr 在 QMT 侧跑不起来,
            # 让模型改走 matrix_native, 而不是等用户点导出时才失败。
            _QMT_EXPORT_ERROR_PREFIX,
            # 语法错误多半是输出被截断, 让模型重写一次完整文件比直接报错强。
            "Python 语法错误",
            _SOURCE_CHECK_ERROR_PREFIX,
            # 安全白名单拦截 (禁止 import/引用/访问...): 模型常顺手 import 越界模块,
            # 直接报错给用户不如让模型自己改一遍。
            "禁止",
            # AI 规范闸 (后端 import / 入口签名 / 矩阵契约 / RULES/params 等)。
            AI_SPEC_ERROR_PREFIX,
        ))

    def _validate_signals(self, code: str, execution_backend: str) -> None:
        """ENTRY_SIGNALS/EXIT_SIGNALS 只能引用当前可用信号 (polars 尤其要拦)。

        静态列校验放行 csg_/csgi_ 前缀, 但 ENTRY_SIGNALS 里的拼错/旧名信号列
        会在 QMT 导出或实跑时才暴露; 这里按文末信号清单前置拦截。
        """
        tree = ast.parse(code)
        columns = set(self._signal_columns())
        allowed = columns | {
            column.removeprefix("signal_")
            for column in columns if column.startswith("signal_")
        }
        unknown: set[str] = set()
        for name in ("ENTRY_SIGNALS", "EXIT_SIGNALS"):
            found = _top_level_assignment(tree, name)
            if found is None or found[1] is None:
                continue
            try:
                signals = ast.literal_eval(found[1])
            except (SyntaxError, ValueError) as exc:
                raise ValueError(f"{name} 必须为信号 ID 的字面量列表") from exc
            if not isinstance(signals, (list, tuple)) or any(
                not isinstance(signal, str) or not signal for signal in signals
            ):
                raise ValueError(f"{name} 必须为信号 ID 的列表，无匹配项可用 []")
            unknown.update(set(signals) - allowed)
        if unknown:
            hint = (
                "分钟策略只能引用「自定义信号」里已注册的 csgi_* 盘中信号，"
                "不能编造未注册的 csgi_ 名字；若规则需要日线指标计算，"
                "请改用 matrix_native + MATRIX_STRATEGY。"
                if execution_backend == "minute_filter"
                else "请使用文末「当前可用信号」里的信号列名，无匹配项设为 []。"
            )
            raise ValueError(
                "ENTRY_SIGNALS/EXIT_SIGNALS 引用了信号库中不可用的信号: "
                f"{sorted(unknown)}。" + hint
            )

    @staticmethod
    def _validate_source_columns(
        code: str, meta: dict, data_dir: Path | None = None
    ) -> None:
        """静态校验引用的列与后端匹配 (生成期与保存期共用)。"""
        backend = _strategy_execution_backend(ast.parse(code), meta)
        problems = check_strategy_source(code, backend, meta, data_dir=data_dir)
        if problems:
            raise ValueError(_SOURCE_CHECK_ERROR_PREFIX + "; ".join(problems))

    @staticmethod
    def _validate_filter_has_logic(code: str, meta: dict) -> None:
        """polars 策略的 filter() 必须真的在选票 —— 一个数据列都不引用 = 选全市场。

        照抄模板里的 ``pl.lit(True)`` 生成的策略, 回测结果与其它「全市场」策略
        完全一样 (用户看到的现象: 每个策略回测都一样, 却查不出原因)。生成期直接
        拦下并说清要写什么, 让模型重写一遍。
        """
        backend = _strategy_execution_backend(ast.parse(code), meta)
        if backend != "polars_expr":
            return
        tree = ast.parse(code)
        filter_node = next(
            (node for node in tree.body
             if isinstance(node, ast.FunctionDef) and node.name == "filter"),
            None,
        )
        if filter_node is None:
            return  # 入口缺失由 _strategy_entrypoint_error 负责
        # 只扫 filter() 及其调用的本文件辅助函数: 其它函数里的 pl.col 不能掩盖
        # filter 返回 pl.lit(True)。辅助函数递归收集, 避免把合法委托误判为空壳。
        referenced, uninferable = _referenced_filter_columns(code, tree)
        if uninferable or referenced:
            return
        raise ValueError(
            _EMPTY_FILTER_ERROR
            + "filter() 一个数据列都没引用 (多半是照抄了模板里的 pl.lit(True)) —— "
            "那等于选全市场, 回测结果和别的空策略没有区别。"
            "请按策略描述写出真正的条件表达式 (引用 close / ma20 / signal_* 等列)。"
        )

    @staticmethod
    def _validate_polars_rule_alignment(code: str, meta: dict) -> None:
        """polars_expr 的 filter() 信号族必须和规则描述对得上。

        强制/默认 polars 时模型常拿一个无关的已注册信号冒充规则 (RSI -> 布林信号),
        代码能跑、回测有结果, 但和用户描述毫无关系。规则提到了可识别的指标族,
        而 filter() 引用的信号全都不属于这些族时直接判失败。
        """
        backend = _strategy_execution_backend(ast.parse(code), meta)
        if backend != "polars_expr":
            return
        tree = ast.parse(code)
        found_rules = _top_level_assignment(tree, "RULES")
        rules_text = ""
        if found_rules is not None:
            try:
                value = ast.literal_eval(found_rules[1])
                if isinstance(value, str):
                    rules_text = value
            except (ValueError, SyntaxError):
                pass
        rule_text = " ".join(
            str(part) for part in (
                rules_text, meta.get("name", ""), meta.get("description", ""),
            ) if part
        ).lower()
        required_families = {
            family for family, pattern in _RULE_FAMILY_PATTERNS.items()
            if pattern.search(rule_text)
        }
        if not required_families:
            return
        referenced, uninferable = _referenced_filter_columns(code, tree)
        if uninferable:
            return
        signals = {
            column for column in referenced
            if column.startswith("signal_") or column.startswith("csg")
        }
        if not signals:
            return  # 非信号列的条件由导出闸门拦截
        families: set[str] = set()
        for signal in signals:
            family = _signal_family(signal)
            if family is None:
                return  # 自定义 csg_ 信号无法归类, 不猜
            families.add(family)
        if families & required_families:
            return
        raise ValueError(
            _SIGNAL_MISMATCH_ERROR_PREFIX
            + f"策略规则描述的是 {sorted(required_families)}，"
            f"但 filter() 只引用了 {sorted(signals)} (属于 {sorted(families)})。"
            "不得用无关的已注册信号或模板示例冒充规则；"
            "若需自算指标/多日条件，改用 matrix_native + MATRIX_STRATEGY 实现。"
        )

    @staticmethod
    def _validate_params_used(code: str, meta: dict) -> None:
        """META.params 声明的每个参数必须在函数里被真正读取并参与计算。

        只统计函数体内、不是死赋值右侧、不是 docstring 的字符串常量:
        ``_buy_mode = params.get("buy_mode")`` 之后从不读取 ``_buy_mode``
        不算使用; 把参数名写进 RULES/注释也不算。
        """
        params = meta.get("params", [])
        if not isinstance(params, (list, tuple)) or not params:
            return
        ids = [
            str(item.get("id")) for item in params
            if isinstance(item, dict) and str(item.get("id") or "").strip()
        ]
        if not ids:
            return
        tree = ast.parse(code)
        used_strings: set[str] = set()
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            loads = {
                node.id for node in ast.walk(fn)
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
            }
            dead_values: set[int] = set()
            for node in ast.walk(fn):
                if isinstance(node, ast.Assign):
                    targets, value = node.targets, node.value
                elif isinstance(node, ast.AnnAssign) and node.value is not None:
                    targets, value = [node.target], node.value
                else:
                    continue
                if all(
                    isinstance(target, ast.Name) and target.id not in loads
                    for target in targets
                ):
                    dead_values.add(id(value))

            stack: list[ast.AST] = [fn]
            while stack:
                node = stack.pop()
                if id(node) in dead_values:
                    continue
                if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) \
                        and isinstance(node.value.value, str):
                    continue  # docstring / 裸字符串语句
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    used_strings.add(node.value)
                stack.extend(ast.iter_child_nodes(node))
        unused = [
            param_id for param_id in ids
            if param_id not in used_strings and param_id not in _FRAMEWORK_RISK_PARAM_IDS
        ]
        if unused:
            raise ValueError(
                _UNUSED_PARAM_ERROR_PREFIX
                + f"META.params 声明的 {unused} 在策略代码里从未被读取使用。"
                "每个参数都必须在 filter()/compute_signals() 中实际读取并参与计算"
                "（框架风控键名除外），不得只赋值给从不读取的局部变量；"
                "不再需要的参数请从 META.params 删除。"
            )

    @staticmethod
    def _validate_meta_semantics(code: str, meta: dict) -> None:
        name = str(meta.get("name") or "").strip()
        description = str(meta.get("description") or "").strip()
        tags = [str(tag) for tag in (meta.get("tags") or []) if isinstance(tag, str)]
        if (
            "占位" in name
            or name in {"策略中文名", "策略名称", "placeholder", "Placeholder"}
            or "占位" in description
            or "请根据实际需求修改" in description
            or any(tag.lower() == "placeholder" for tag in tags)
        ):
            raise ValueError(
                _PLACEHOLDER_META_ERROR_PREFIX
                + "META.name/description/tags 仍是指南模板里的占位值，"
                "请按实际策略填写中文名称、一句话说明和真实标签。"
            )
        params = meta.get("params", [])
        if isinstance(params, (list, tuple)):
            for index, item in enumerate(params):
                if isinstance(item, dict) and not str(item.get("id") or "").strip():
                    raise ValueError(f"META.params[{index}] 缺少非空 id")

        scoring = meta.get("scoring", {})
        if not isinstance(scoring, dict):
            raise ValueError("META.scoring 必须是字典")
        if not scoring:
            return

        for name, weight in scoring.items():
            if not isinstance(name, str) or not name:
                raise ValueError(
                    "META.scoring 字段名必须是非空字符串; "
                    '正确形状是扁平的 {"字段名": 权重}, 例如 {"amount": 1.0}；字段按策略规则选择，不要默认追高评分'
                )
            if isinstance(weight, bool) or not isinstance(weight, (int, float)) \
                    or not math.isfinite(float(weight)) or weight < 0:
                raise ValueError(
                    f"META.scoring[{name!r}] 权重必须是非负有限数值; "
                    '正确形状是扁平的 {"字段名": 权重} (不要嵌套 features/weights), '
                    '例如 {"amount": 1.0}'
                )
        total_weight = sum(float(weight) for weight in scoring.values())
        if not math.isclose(total_weight, 1.0, rel_tol=0.0, abs_tol=1e-6):
            raise ValueError("META.scoring 权重总和必须为 1.0")

        backend = _strategy_execution_backend(ast.parse(code), meta)
        if backend == "python_history_legacy":
            return
        if backend == "minute_filter":
            # 导出侧要在 QMT 里重算同一套分钟特征, 评分字段必须落在特征白名单内。
            from app.strategy.intraday_features import INTRADAY_FEATURES

            unknown = sorted(set(scoring) - set(INTRADAY_FEATURES))
            if unknown:
                raise ValueError(
                    f"META.scoring 引用了分钟帧没有的字段: {unknown}; "
                    "分钟评分只能用盘中特征列(" + ", ".join(INTRADAY_FEATURES) + ")"
                )
            return
        allowed = _MATRIX_SCORING_FIELDS if backend == "matrix_native" else _POLARS_SCORING_FIELDS
        unknown = sorted(set(scoring) - set(allowed))
        if unknown:
            raise ValueError(
                f"META.scoring 引用了不可用字段: {unknown}; "
                "请使用真实数值字段或受控虚拟字段 ma20_bias; "
                f"可用字段: {sorted(allowed)}"
            )

    async def repair_code(self, code: str, error: str, *, context: str = "结构校验") -> dict:
        """Ask the model once for a complete replacement after a structural error."""
        try:
            tree = ast.parse(code)
            try:
                meta = self._extract_meta(code)
            except ValueError:
                meta = None
            backend = _strategy_execution_backend(tree, meta)
        except SyntaxError:
            backend = "polars_expr"
        if self._execution_backend == "matrix_native":
            backend = self._execution_backend
        # 生成链路恒为「只许可导出 QMT 的后端」(见 __init__), 所以下面这些
        # polars_expr 修不了的错误一律落到矩阵实现。
        original_backend = backend
        # polars_expr 现在也能做跨日: 声明 LOOKBACK_DAYS 后引擎会喂历史窗口。
        # 只声明缺失 / 窗口不足时, 修法是补声明, 不是换后端。
        needs_lookback = backend == "polars_expr" and "LOOKBACK_DAYS" in error
        # 无限记忆算子 (cum_*/ewm_*) 换后端也没用: filter_history 在回测与实盘
        # 拿到的窗口起点同样不同。唯一修法是换成有界窗口。
        needs_bounded_window = backend == "polars_expr" and "无限记忆算子" in error
        # 漏了 .over("symbol"): 补一句就行, 换后端只会把同一个错误换个地方犯。
        needs_over = backend == "polars_expr" and "按标的切窗" in error
        cross_day_blocked = backend == "polars_expr" and "跨日算子" in error
        # 导出闸门判不过: filter() 里有 QMT 侧算不出来的自算条件。补声明、补 .over
        # 都救不了, 只能换成矩阵实现。
        export_blocked = backend == "polars_expr" and _QMT_EXPORT_ERROR_PREFIX in error
        # 信号与规则不匹配: polars 只能引用已注册信号, 对不上规则就说明该用矩阵自算。
        mismatch_blocked = (
            backend == "polars_expr" and _SIGNAL_MISMATCH_ERROR_PREFIX in error
        )
        # 分钟策略编造了未注册的 csgi_ 盘中信号: 模型把没算过的指标当成现成信号。
        # 未锁定时改走矩阵自算; 锁定 minute_filter 时只能改为引用已注册的 csgi_。
        minute_signal_blocked = (
            backend == "minute_filter"
            and "信号库中不可用的信号" in error
            and self._execution_backend != "minute_filter"
        )
        # 受限自选 (auto_qmt) 里 polars_expr 的 filter() 导不出 QMT —— 导出要求
        # filter() 等价于 ENTRY_SIGNALS 的 OR, 任何自算的跨日条件都不满足。所以
        # 跨日/窗口类错误一律落到矩阵后端, 不能靠「补 LOOKBACK_DAYS」蒙混过去。
        # 窗口不足的报错不含「跨日算子」字样, 要单独认 (needs_lookback)。
        # 换后端只解决「polars_expr 表达不了 / 表达出来导不出 QMT」的错:
        # 跨日算子、缺 LOOKBACK_DAYS、导出闸门判不过。漏 .over 与无限记忆算子
        # 换到矩阵还是同一个错 (矩阵里对应 valid_shift / valid_rolling_*),
        # 挪后端只会让模型把同一个错误换个写法, 必须原地改表达式。
        # 用户显式锁定 polars_expr 时不能擅自换后端, 否则 validate_code 必报
        # 「执行后端必须保持为 polars_expr」; 此时让模型原地改成已注册信号组合。
        if (
            self._execution_backend != "polars_expr"
            and (backend not in self._allowed_backends or cross_day_blocked
                 or needs_lookback or export_blocked or mismatch_blocked
                 or minute_signal_blocked)
        ):
            backend = "matrix_native"
        elif self._execution_backend == "polars_expr" and (
            cross_day_blocked or needs_lookback or export_blocked or mismatch_blocked
        ):
            backend = "polars_expr"
        if self._execution_backend == "polars_expr" and (
            cross_day_blocked or needs_lookback or export_blocked or mismatch_blocked
        ):
            entrypoint_requirement = (
                '保留 EXECUTION_BACKEND = "polars_expr" 与 filter()，'
                "把过滤逻辑改成只引用文末「当前可用信号」里与策略规则同一指标族的已注册信号列，"
                "并把所用信号写入 ENTRY_SIGNALS（最多 8 个），不得保留自算条件或无关信号"
            )
        elif backend == "matrix_native":
            verb = "保留" if original_backend == "matrix_native" else "改为"
            # 只写「定义 MATRIX_STRATEGY」时, 模型常把 polars 版代码原样留着、
            # 只把常量改成 matrix_native, 于是撞「找不到 Matrix 策略入口」。
            # 把最小骨架直接给出来, 比让它从指南里自己拼一遍可靠。
            entrypoint_requirement = (
                f'{verb} EXECUTION_BACKEND = "matrix_native"，并重写为矩阵实现：'
                "删除 filter()/filter_history()，导入 "
                "`from app.backtest.matrix import make_signal_matrix, matrix_feature, "
                "valid_shift`，定义一个类（required_fields / required_warmup_bars / "
                "compute_signals 三个方法），最后一行写 "
                "`MATRIX_STRATEGY = <该类>()`。矩阵轴序是 (交易日 × 标的)；只有 OHLCV 是"
                "属性 market.close/open/high/low/volume（没有 market.data），其它列一律 "
                'matrix_feature(market, "change_pct")；有效掩码写 '
                "valid = np.isfinite(market.close)（没有 valid 特征）；valid_shift 返回 "
                "float32，布尔序列平移后要 shift(b, 1) > 0.5 再取反（直接 ~ 会报 ufunc invert）"
            )
        elif backend == "minute_filter":
            entrypoint_requirement = (
                '保留 EXECUTION_BACKEND = "minute_filter" 和 META.timeframes=["1m"]，'
                "只定义 filter_minute_history(df, params)。入场必须由已注册的盘中信号驱动: "
                "ENTRY_SIGNALS 只能填文末「当前可用信号」里实际存在的 csgi_* 列，"
                "不得编造 csgi_ 名字（如 csgi_jjj_trigger）；函数里只做 "
                "pl.col(\"csgi_xxx\") 过滤 + symbol/datetime/close 等聚合，"
                "不要写价格、量比、涨跌幅这类自算条件（QMT 导出会丢掉它们）。"
                "若规则需要日线指标计算而清单里没有对应盘中信号，"
                "不要用假信号冒充，改走 matrix_native 实现"
            )
        elif needs_bounded_window:
            entrypoint_requirement = (
                '保留 EXECUTION_BACKEND = "polars_expr" 与 filter()，'
                "把 cum_sum/cum_*/ewm_* 改成 rolling_mean/rolling_sum 等有界窗口"
                '（带 .over("symbol")），并声明 LOOKBACK_DAYS = <窗口大小>'
            )
        elif needs_over:
            # 必须先于 cross_day_blocked: 切窗报错里也含「跨日算子」字样,
            # 否则会被误判成「该换后端」, 把一句 .over 修成一次无谓的后端迁移。
            entrypoint_requirement = (
                '保留 EXECUTION_BACKEND = "polars_expr" 与 filter()，'
                '给所有跨日算子补上 .over("symbol") 按标的切窗'
            )
        elif needs_lookback:
            entrypoint_requirement = (
                '保留 EXECUTION_BACKEND = "polars_expr" 与 filter()，'
                "补上模块顶层 LOOKBACK_DAYS = <用到的最大滚动窗口>；"
                '所有跨日算子必须带 .over("symbol")'
            )
        elif error.startswith(_EMPTY_FILTER_ERROR):
            if self._execution_backend == "polars_expr":
                entrypoint_requirement = (
                    '保留 EXECUTION_BACKEND = "polars_expr" 与 filter()，写出真正的选股条件：'
                    "只能使用 ENTRY_SIGNALS 中声明的信号列，信号必须来自文末「当前可用信号」，"
                    "同步写入 ENTRY_SIGNALS（最多 8 个）；"
                    '返回信号列的布尔表达式（如 pl.col("signal_limit_up").fill_null(False)），'
                    "不得返回 pl.lit(True)、不得保留 TODO/NotImplementedError。"
                    "若规则必须自算均线/量比等且清单里没有对应信号，改写为 matrix_native + MATRIX_STRATEGY"
                )
            else:
                entrypoint_requirement = (
                    "保留原执行后端，把入口函数改成真正的选股条件："
                    "polars_expr 的 filter() 必须引用 ENTRY_SIGNALS 中已注册的信号列，"
                    "不得返回 pl.lit(True) 或保留 TODO/NotImplementedError；"
                    "matrix_native 在 compute_signals 中实现规则"
                )
        else:
            if self._execution_backend == "polars_expr":
                entrypoint_requirement = (
                    '保留原执行后端（polars_expr），保留 EXECUTION_BACKEND = "polars_expr" 与 filter()，'
                    "把过滤条件改写成只引用文末「当前可用信号」里的信号列，"
                    "并把这些信号列写入 ENTRY_SIGNALS（最多 8 个）"
                )
            else:
                entrypoint_requirement = (
                    "保留原执行后端，并定义对应的入口函数 (polars_expr 定义 filter()，"
                    "matrix_native 定义 MATRIX_STRATEGY，minute_filter 定义 filter_minute_history())"
                )
        # 模型常把评分写成 {"features": {...}} / {"weights": {...}}; 只说
        # 「权重必须是非负数值」它未必知道该展平成什么, 这里直接给目标形状。
        scoring_requirement = ""
        if error.startswith("META.scoring"):
            scoring_requirement = (
                '\nMETA.scoring 必须直接写成扁平字典 {"字段名": 权重}，例如 '
                '{"amount": 1.0}；不要写成 {"features": {...}} 或 {"weights": {...}}。'
            )
        if error.startswith(_UNUSED_PARAM_ERROR_PREFIX):
            scoring_requirement += (
                "\nMETA.params 声明的每个参数都必须在 filter()/compute_signals() 中"
                "实际读取并参与计算；不得写成 _buy_mode = params.get(\"buy_mode\") "
                "这类从未读取的死赋值，不再需要的参数从 META.params 删除。"
            )
        if error.startswith(_SIGNAL_MISMATCH_ERROR_PREFIX):
            scoring_requirement += (
                "\nfilter() 不能引用与规则无关的已注册信号或照抄示例；"
                "若没有与规则同族的已注册信号，必须改用 matrix_native 自算条件。"
            )
        if error.startswith(AI_SPEC_ERROR_PREFIX) and "不存在的字段" in error:
            scoring_requirement += (
                "\n只能使用指南「日线常用字段」/「矩阵内置计算字段」里列出的真实字段，"
                "不得编造字段名（如 is_margin_tradable）；两融标的/融资余额/北向/财务/"
                "股东/龙虎榜等数据未接入，不要用近似指标冒充规则；"
                "若规则依赖这类数据，在 RULES 中如实注明该条件因数据未接入未实现。"
            )
        prompt = f"""上一次生成的策略代码未通过{context}。

校验错误：{error}

请输出修复后的完整策略 Python 文件。必须保留原策略意图和参数，使用模块顶层
META = {{...}}，{entrypoint_requirement}。{scoring_requirement}只输出完整 Python 代码。

上一次代码：
```python
{code}
```"""
        repaired = await self._call_llm(prompt, self._get_guide())
        return self.validate_code(repaired)

    async def _call_llm(self, user_prompt: str, guide: str) -> str:
        """Call the configured AI provider and return generated strategy code."""
        from app.services.ai_provider import STRATEGY_GENERATION_SEED, generate_ai_text

        messages = [
            {"role": "system", "content": _SYSTEM_PREFIX + guide},
            {"role": "user", "content": user_prompt},
        ]
        key = _llm_cache_key(messages)
        cached = _llm_cache_get(key)
        if cached is not None:
            return self._extract_code_block(cached)
        content = await generate_ai_text(
            messages,
            temperature=0.0,
            # None = 不传上限: 策略代码较长, 推理模型思考 token 计入预算会截断代码
            max_tokens=None,
            seed=STRATEGY_GENERATION_SEED,
        )
        _llm_cache_put(key, content)
        return self._extract_code_block(content)

    @staticmethod
    def _extract_code_block(content: str) -> str:
        blocks = list(_FENCED_CODE_RE.finditer(content))
        for match in blocks:
            candidate = match.group("code").strip()
            try:
                found = find_meta_assignment(candidate)
                if found is not None:
                    meta = ast.literal_eval(found[1])
                    if isinstance(meta, dict) and _strategy_entrypoint_error(candidate, meta) is None:
                        return candidate
            except (SyntaxError, ValueError):
                continue
        for match in blocks:
            if match.group("language").strip().lower() in {"python", "py"}:
                return match.group("code").strip()
        if blocks:
            return blocks[0].group("code").strip()
        return _strip_unfenced_reasoning(content)

    # import 白名单: Polars 与矩阵策略只开放执行协议所需模块。
    # 白名单而非黑名单 — 黑名单挡不住 ctypes/importlib/builtins/pickle 等未列出的危险模块。
    _ALLOWED_IMPORT_MODULES = frozenset({
        "polars",
        "numpy",
        "app.backtest.matrix",
        "app.strategy.research.factor_rank_research",
        "app.strategy.builtin.factor_rank_research",  # 旧策略使用的同一受控实现转发路径。
        "app.strategy.market_data",   # 新增: 策略可读取指数/ETF 日K
        "datetime",
        "math",     # 纯数值函数库 (sqrt/log), 模型写 RSI/ATR 时常顺手 import
        "__future__",
    })

    @classmethod
    def _validate_safety(
        cls,
        code: str,
        *,
        extra_allowed_import_modules: frozenset[str] = frozenset(),
        extra_allowed_calls: frozenset[str] = frozenset(),
    ) -> None:
        """AST 级安全检查: import 白名单 + 危险引用/属性/字符串拦截。

        注意: AST 名单不是真正的沙箱, 只能拦截已知攻击模式。真正的隔离需要
        在受限子进程里执行策略 (后续 P0)。此处按逃逸手法逐类封堵 (GH #475):
        - 危险内建 (getattr/eval/__import__...) 的任何引用, 含别名赋值右值
        - 任意 dunder 名字 / dunder 属性 / 含 dunder 的字符串 (含拼接折叠)
        - 白名单模块的模块类型属性 (pl.os / np.ctypeslib / np.lib ...) 与 from 导入
        - 进程执行与文件读写原语属性名 (x.system / x.write_csv ...)
        """
        tree = ast.parse(code)

        allowed_import_modules = cls._ALLOWED_IMPORT_MODULES | extra_allowed_import_modules
        forbidden_names = _FORBIDDEN_REF_NAMES - extra_allowed_calls

        def _module_allowed(module: str) -> bool:
            return (
                module in allowed_import_modules
                or module.split(".", 1)[0] in allowed_import_modules
            )

        def _path_allowed(path: str) -> bool:
            """点分路径是否指向白名单模块本体或它的祖先包。"""
            return path in allowed_import_modules or any(
                allowed.startswith(f"{path}.") for allowed in allowed_import_modules
            )

        # `import X as Y` 的绑定: 用于识别「模块对象的属性访问」。
        module_aliases: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        module_aliases[alias.asname] = alias.name
                    else:
                        root = alias.name.split(".", 1)[0]
                        module_aliases[root] = root

        def _reject_dunder_text(text: str, where: str) -> None:
            matches = _DUNDER_RE.findall(text)
            if matches and any(m not in _BENIGN_DUNDER_TEXTS for m in matches):
                raise ValueError(
                    f"禁止{where} {text[:40]!r} (策略不允许 dunder 遍历逃逸)"
                )

        # 模块/函数文档字符串不参与执行, 说明性文字里的 dunder 提法不拦。
        docstrings: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                body = getattr(node, "body", None) or []
                if body and isinstance(body[0], ast.Expr) \
                        and isinstance(body[0].value, ast.Constant) \
                        and isinstance(body[0].value.value, str):
                    docstrings.add(id(body[0].value))

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if not _module_allowed(alias.name):
                        raise ValueError(f"禁止 import {alias.name} (不在策略安全白名单)")
            if isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if not _module_allowed(mod):
                    raise ValueError(f"禁止 from {node.module} import (不在策略安全白名单)")
                module_attrs = _module_attr_names(mod)
                for alias in node.names:
                    if alias.name == "*":
                        raise ValueError(f"禁止 from {mod} import * (通配导入绕过白名单)")
                    if alias.name in forbidden_names or alias.name in _FORBIDDEN_ATTR_NAMES:
                        raise ValueError(f"禁止导入 {mod}.{alias.name} (策略不允许的危险符号)")
                    if alias.name in module_attrs:
                        raise ValueError(
                            f"禁止导入 {mod}.{alias.name} (模块对象可绕道执行任意命令)"
                        )
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                if node.id in forbidden_names:
                    raise ValueError(f"禁止引用 {node.id} (策略不允许的执行/内省入口)")
                if _is_dunder(node.id) and node.id not in _BENIGN_DUNDER_NAMES:
                    raise ValueError(f"禁止引用 {node.id} (策略不允许 dunder 逃逸入口)")
            if isinstance(node, ast.Attribute):
                if _is_dunder(node.attr):
                    raise ValueError(f"禁止访问属性 {node.attr} (策略不允许 dunder 遍历逃逸)")
                dotted = _dotted_name(node)
                root = dotted.split(".", 1)[0] if dotted else None
                if dotted is not None and root in module_aliases:
                    # 模块链上的属性: 拦截模块命名空间逃逸 (pl.os / np.lib ...)
                    resolved = module_aliases[root] + dotted[len(root):]
                    if _path_allowed(resolved):
                        continue
                    if node.attr in _FORBIDDEN_ATTR_NAMES:
                        raise ValueError(
                            f"禁止访问 {resolved} (模块/进程/文件句柄, 可绕道执行任意命令)"
                        )
                    parent = resolved.rsplit(".", 1)[0]
                    if _path_allowed(parent) and node.attr in _module_attr_names(parent):
                        raise ValueError(
                            f"禁止访问 {resolved} (模块对象可绕道执行任意命令)"
                        )
                    continue
                if node.attr in _FORBIDDEN_ATTR_NAMES:
                    raise ValueError(f"禁止访问属性 {node.attr} (策略不允许的进程/文件原语)")
            if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                    and id(node) not in docstrings:
                _reject_dunder_text(node.value, "字符串常量")
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
                folded = _fold_string(node)
                if folded is not None:
                    _reject_dunder_text(folded, "拼接字符串")
            if isinstance(node, ast.Subscript):
                folded = _fold_string(node.slice)
                if folded is not None:
                    _reject_dunder_text(folded, "下标访问")

    @staticmethod
    def _extract_meta(code: str) -> dict:
        """从代码字符串中提取 META 字典（不执行代码, 仅接受字面量）

        兼容两种声明: META = {...} (Assign) 和 META: dict = {...} (AnnAssign)。
        与 api.strategy._find_meta_dict 保持同一套匹配逻辑。
        """
        found = find_meta_assignment(code)
        if found is None:
            raise ValueError("找不到 META 字典")
        _, value = found
        try:
            meta = ast.literal_eval(value)
        except (ValueError, SyntaxError) as e:
            raise ValueError(f"META 必须是纯字面量字典: {e}") from e
        if not isinstance(meta, dict):
            raise ValueError("META 必须是纯字面量字典")
        return meta
