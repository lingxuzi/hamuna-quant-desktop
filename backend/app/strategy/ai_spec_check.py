"""AI 生成策略的规范闸 — 把引擎契约在生成/保存期静态对齐。

与 ``ai_generator._validate_meta_semantics`` 的分工: 那里校验运行时必须成立的
META 语义 (评分字段/权重); 这里校验 AI 规范里写明、但引擎只在加载/运行期才
检查的部分: 后端专属 import、入口函数签名、矩阵静态契约、RULES/params/
asset_types/timeframes、信号数量上限。

只用于 AI 生成/保存 (target_source=ai), 不改变手写策略的既有行为。
"""
from __future__ import annotations

import ast
from typing import Any

from app.indicators.pipeline import ENRICHED_COLUMNS, ENRICHED_STORAGE_COLS
from app.strategy.scoring import VIRTUAL_SCORING_DEPENDENCIES

AI_SPEC_ERROR_PREFIX = "AI 策略规范校验失败: "

_ALLOWED_ASSET_TYPES = frozenset({"stock", "etf", "index"})
_PARAM_TYPES = frozenset({"float", "int", "bool", "select", "date", "string"})
_NUMERIC_PARAM_TYPES = frozenset({"float", "int"})

# 各后端允许 import 的模块 (与精简指南一致; 全局白名单更宽, 这里按后端收紧)。
_BACKEND_IMPORTS: dict[str, frozenset[str]] = {
    "polars_expr": frozenset({"polars", "datetime", "math", "__future__"}),
    "minute_filter": frozenset({"polars", "datetime", "math", "__future__"}),
    "python_history_legacy": frozenset({"polars", "datetime", "math", "__future__"}),
    "matrix_native": frozenset({
        "numpy", "app.backtest.matrix", "datetime", "math", "__future__",
    }),
    "composite": frozenset({"__future__"}),
}

# MarketDataMatrix 的公开属性; market.data / market.valid 这类臆造属性直接拦。
_MARKET_ATTRS = frozenset({
    "open", "high", "low", "close", "volume", "tradable",
    "limit_up_locked", "limit_down_locked",
    "timestamps", "timestamp_labels", "session_ids", "symbols", "names",
    "fields", "shape", "field", "valid_bars", "nbytes",
    "cache_status", "cache_path", "vector_fields", "cache_timing_ms",
})

_ROLLING_FUNCS = frozenset({
    "valid_rolling_mean", "valid_rolling_max", "valid_rolling_min",
    "valid_rolling_std", "valid_rolling_sum",
})


def _fail(message: str) -> None:
    raise ValueError(AI_SPEC_ERROR_PREFIX + message)


def _annotation_name(node: ast.expr | None) -> str:
    if node is None:
        return ""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _annotation_name(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    if isinstance(node, ast.Subscript):
        return _annotation_name(node.value)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return ""


def _check_return_annotation(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    allowed: tuple[str, ...],
    label: str,
) -> None:
    text = _annotation_name(node.returns)
    if not text:
        return
    if any(name in text for name in allowed):
        return
    _fail(f"{label} 返回类型应为 {' / '.join(allowed)}，当前注解是 {text}")


def _accepts_positional(node: ast.FunctionDef | ast.AsyncFunctionDef, count: int) -> bool:
    args = node.args
    params = [*args.posonlyargs, *args.args]
    if len(params) < count and args.vararg is None:
        return False
    for param in params[count:]:
        if param.default is None:
            return False
    return all(default is not None for default in args.kw_defaults)


def _check_signature(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    count: int,
    label: str,
    return_allowed: tuple[str, ...] = ("Any",),
) -> None:
    if not _accepts_positional(node, count):
        _fail(f"{label} 必须能接受 {count} 个位置参数")
    _check_return_annotation(node, return_allowed, label)


def _top_level_value(tree: ast.Module, name: str) -> ast.expr | None:
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) \
                and node.target.id == name:
            return node.value
    return None


def _literal(node: ast.expr | None) -> Any:
    if node is None:
        return None
    try:
        return ast.literal_eval(node)
    except (ValueError, SyntaxError):
        return None


def _literal_str_set(node: ast.expr | None) -> set[str] | None:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
            and node.func.id in {"frozenset", "set"} and node.args:
        node = node.args[0]
    value = _literal(node)
    if isinstance(value, (set, list, tuple)) and all(isinstance(item, str) for item in value):
        return set(value)
    return None


def _function_defs(tree: ast.Module) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    return {
        node.name: node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _validate_imports(tree: ast.Module, backend: str) -> None:
    allowed = _BACKEND_IMPORTS.get(backend)
    if allowed is None:
        return
    for node in ast.walk(tree):
        modules: list[str] = []
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                continue
            modules = [node.module or ""]
        for module in modules:
            if not module:
                continue
            root = module.split(".", 1)[0]
            if module in allowed or root in allowed or any(
                module.startswith(f"{item}.") for item in allowed
            ):
                continue
            _fail(
                f"{backend} 后端不允许 import {module!r}; "
                f"只允许 {sorted(allowed)}"
            )


def _validate_entrypoint_signatures(
    tree: ast.Module, backend: str, meta: dict
) -> None:
    functions = _function_defs(tree)
    if backend == "polars_expr":
        node = functions.get("filter")
        if node is not None:
            _check_signature(node, 2, "filter()", ("Expr", "Any"))
        return
    if backend == "minute_filter":
        node = functions.get("filter_minute_history")
        if node is not None:
            _check_signature(node, 2, "filter_minute_history()", ("DataFrame", "Any"))
            if int(meta.get("daily_history_bars") or 0) > 0:
                args = node.args
                names = {
                    arg.arg for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]
                }
                if args.vararg is not None:
                    names.add(args.vararg.arg)
                if args.kwarg is not None:
                    names.add(args.kwarg.arg)
                if "daily" not in names:
                    _fail("minute_filter 声明了 daily_history_bars, filter_minute_history() 必须接受 daily 关键字")
        return
    if backend == "python_history_legacy":
        node = functions.get("filter_history")
        if node is not None:
            _check_signature(node, 2, "filter_history()", ("DataFrame", "Any"))


def _call_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def _const_str(node: ast.expr) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _int_arg(node: ast.Call, index: int, keyword: str) -> int | None:
    if len(node.args) > index:
        value = _literal(node.args[index])
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    for kw in node.keywords:
        if kw.arg == keyword:
            value = _literal(kw.value)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
    return None


def _matrix_feature_supported(name: str) -> bool:
    from app.backtest.matrix import _MATRIX_COMPUTED_FEATURES

    return (
        name in _MATRIX_COMPUTED_FEATURES
        or (name.startswith("ma") and name.endswith("_bias") and name[2:-5].isdigit())
        or (name.startswith("ema") and name.endswith("_bias") and name[3:-5].isdigit())
        or (name.startswith("ma") and name[2:].isdigit())
        or (name.startswith("ema") and name[3:].isdigit())
        or (name.startswith("rsi_") and name[4:].isdigit())
        or (name.startswith("momentum_") and name.endswith("d"))
    )


# 模型常按常识杜撰这些字段; 明确告诉它属于「未接入的数据」, 避免回炉时继续瞎猜新字段名。
_UNAVAILABLE_FIELD_CATEGORIES = (
    (("margin", "rzrq", "融资", "融券"), "两融标的资格/融资融券余额"),
    (("north", "hsgt", "沪股通", "深股通", "北向"), "北向/沪深股通持股"),
    (("fund_flow", "money_flow", "资金流", "main_net"), "资金流向"),
    (("finance", "财务", "pe_", "pb_", "roe", "revenue", "profit"), "财务指标"),
    (("holder", "股东", "龙虎", "lhb", "dragon"), "股东户数/龙虎榜"),
    (("concept", "概念", "industry", "行业", "sector"), "概念/行业成分"),
    (("suspend", "停牌", "trade_status"), "停复牌状态"),
)


def _unavailable_field_hint(name: str) -> str:
    lowered = name.lower()
    for tokens, label in _UNAVAILABLE_FIELD_CATEGORIES:
        if any(token in lowered for token in tokens):
            return label
    return ""


def _feature_window(name: str) -> int:
    if name.startswith(("ma", "ema", "rsi_", "momentum_")):
        digits = "".join(ch for ch in name if ch.isdigit())
        return int(digits) if digits else 1
    if name.startswith("macd_"):
        return 35
    if name.startswith("boll_"):
        return 20
    if name in {"position_240d", "distance_to_high_240d"}:
        return 240
    for suffix, window in (("_240d", 240), ("_60d", 60), ("_20d", 20), ("_10d", 10), ("_5d", 5)):
        if name.endswith(suffix):
            return window
    if "_60" in name or "_5_60" in name or "_20_60" in name:
        return 60
    if name in {"atr_14"}:
        return 14
    return 1


def _matrix_fields(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str] | None:
    for child in ast.walk(node):
        if isinstance(child, ast.Return) and child.value is not None:
            return _literal_str_set(child.value)
    return None


def _market_param(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    params = [*node.args.posonlyargs, *node.args.args]
    return params[1].arg if len(params) >= 2 else None


def _matrix_field_used(
    node: ast.expr,
    market_param: str,
) -> str | None:
    """取 ``market.field("x")`` / ``market.fields["x"]`` 的字段名。"""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
            and node.func.attr == "field" \
            and isinstance(node.func.value, ast.Name) and node.func.value.id == market_param \
            and node.args:
        return _const_str(node.args[0])
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) \
            and node.value.attr == "fields" \
            and isinstance(node.value.value, ast.Name) and node.value.value.id == market_param:
        return _const_str(node.slice)
    return None


def _validate_matrix_spec(tree: ast.Module, meta: dict) -> None:
    found = _top_level_value(tree, "MATRIX_STRATEGY")
    if not isinstance(found, ast.Call) or not isinstance(found.func, ast.Name):
        return  # 入口形状由 _strategy_entrypoint_error 负责
    class_name = found.func.id
    class_node = next(
        (node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == class_name),
        None,
    )
    if class_node is None:
        _fail(f"MATRIX_STRATEGY 必须是本文件定义的类实例; 找不到类 {class_name!r}")
    methods = {
        node.name: node for node in class_node.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    required = methods.get("required_fields")
    warmup = methods.get("required_warmup_bars")
    compute = methods.get("compute_signals")
    for name, node in (("required_fields", required), ("required_warmup_bars", warmup),
                       ("compute_signals", compute)):
        if node is None:
            _fail(f"matrix_native 策略类必须实现 {name}()")
    _check_signature(required, 1, "required_fields()", ("frozenset", "set", "Any"))
    _check_signature(warmup, 2, "required_warmup_bars()", ("int", "Any"))
    _check_signature(compute, 3, "compute_signals()", ("SignalMatrix", "Any"))

    market_param = _market_param(compute)
    if market_param is None:
        return
    declared_fields = _matrix_fields(required)
    allowed_fields = (
        set(ENRICHED_COLUMNS) | set(ENRICHED_STORAGE_COLS) | set(VIRTUAL_SCORING_DEPENDENCIES)
    )
    if declared_fields is not None:
        bad = sorted(
            name for name in declared_fields
            if name not in allowed_fields
            and not _matrix_feature_supported(name)
            and not name.startswith(("signal_", "csg_", "csgi_", "ext_"))
        )
        if bad:
            hints = sorted({hint for name in bad if (hint := _unavailable_field_hint(name))})
            suffix = f"（{', '.join(hints)}属于未接入策略的外部数据，不能作为策略字段）" if hints else ""
            _fail(
                f"required_fields() 引用了不存在的字段: {bad}{suffix}; "
                "只能使用指南里列出的真实 enriched 字段或矩阵内置计算字段"
            )

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) \
                and node.value.id == market_param and node.attr not in _MARKET_ATTRS:
            _fail(
                f"MarketDataMatrix 没有属性 {market_param}.{node.attr}; "
                "OHLCV 用属性, 其它字段用 matrix_feature()"
            )
        if isinstance(node, ast.Call):
            call_name = _call_name(node)
            feature: str | None = None
            if call_name == "matrix_feature" and len(node.args) >= 2:
                feature = _const_str(node.args[1])
            else:
                feature = _matrix_field_used(node, market_param)
            if not feature:
                continue
            if not _matrix_feature_supported(feature) \
                    and feature not in allowed_fields \
                    and not feature.startswith(("signal_", "csg_", "csgi_", "ext_")):
                hint = _unavailable_field_hint(feature)
                suffix = f"（{hint}属于未接入策略的外部数据，不能作为策略字段）" if hint else ""
                _fail(
                    f"matrix_feature() 引用了不存在的字段 {feature!r}{suffix}; "
                    "只能使用指南「日线常用字段」/「矩阵内置计算字段」里的真实字段，不得编造字段名"
                )
            if declared_fields is not None and feature not in declared_fields \
                    and feature not in {"open", "high", "low", "close", "volume"} \
                    and not _matrix_feature_supported(feature):
                _fail(
                    f"matrix_feature() 引用了 {feature!r}, 但 required_fields() 没有声明它; "
                    "未声明的 enriched 列不会加载到矩阵里"
                )

    declared_warmup = None
    for child in ast.walk(warmup):
        if isinstance(child, ast.Return) and child.value is not None:
            value = _literal(child.value)
            if isinstance(value, int) and not isinstance(value, bool):
                declared_warmup = value
            break
    if declared_warmup is None:
        return
    required_warmup = 1
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        call_name = _call_name(node)
        if call_name in _ROLLING_FUNCS:
            window = _int_arg(node, 2, "window")
            if window:
                required_warmup = max(required_warmup, window)
        elif call_name == "valid_shift":
            periods = _int_arg(node, 1, "periods")
            required_warmup = max(required_warmup, (periods or 1) + 1)
        elif call_name == "matrix_feature" and len(node.args) >= 2:
            feature = _const_str(node.args[1])
            if feature:
                required_warmup = max(required_warmup, _feature_window(feature))
    if declared_warmup < required_warmup:
        _fail(
            f"required_warmup_bars() 返回 {declared_warmup}, "
            f"但策略用到了 {required_warmup} 个交易日的窗口; 声明值必须 ≥ 最大窗口"
        )


def _validate_params(params: Any) -> None:
    if not isinstance(params, list):
        _fail("META.params 必须是 list")
    for index, item in enumerate(params):
        if not isinstance(item, dict):
            _fail(f"META.params[{index}] 必须是 dict")
        if not str(item.get("id") or "").strip():
            _fail(f"META.params[{index}] 缺少非空 id")
        if not str(item.get("label") or "").strip():
            _fail(f"META.params[{index}] 缺少非空 label")
        ptype = item.get("type")
        if ptype not in _PARAM_TYPES:
            _fail(f"META.params[{index}] type 必须是 {sorted(_PARAM_TYPES)} 之一")
        if "default" not in item:
            _fail(f"META.params[{index}] 缺少 default")
        if ptype in _NUMERIC_PARAM_TYPES:
            for key in ("min", "max", "step"):
                value = item.get(key)
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    _fail(f"META.params[{index}] ({ptype}) 必须提供数值 {key}")
        elif ptype == "select":
            options = item.get("options")
            if not isinstance(options, list) or not options \
                    or not all(isinstance(option, str) for option in options):
                _fail(f"META.params[{index}] (select) 必须提供非空 options 字符串列表")


def _validate_meta_spec(tree: ast.Module, meta: dict, backend: str) -> None:
    rules = _literal(_top_level_value(tree, "RULES"))
    if not isinstance(rules, str):
        _fail("必须定义模块顶层 RULES 字符串")
    if sum(1 for line in rules.splitlines() if line.strip()) < 3:
        _fail("RULES 至少需要 3 条非空规则")

    _validate_params(meta.get("params", []))

    asset_types = meta.get("asset_types")
    if not isinstance(asset_types, list) or not asset_types \
            or not all(isinstance(item, str) for item in asset_types) \
            or not set(asset_types).issubset(_ALLOWED_ASSET_TYPES):
        _fail(f"META.asset_types 必须是非空列表, 取值 {sorted(_ALLOWED_ASSET_TYPES)}")
    timeframes = meta.get("timeframes")
    expected_timeframes = ["1m"] if backend == "minute_filter" else ["1d"]
    if timeframes != expected_timeframes:
        _fail(f"META.timeframes 必须为 {expected_timeframes}")

    order_by = meta.get("order_by")
    if order_by is not None:
        if not isinstance(order_by, str) or not order_by:
            _fail("META.order_by 必须是非空字符串")
        if order_by != "score" and order_by not in ENRICHED_COLUMNS \
                and order_by not in VIRTUAL_SCORING_DEPENDENCIES:
            _fail(f"META.order_by 引用了不存在的字段 {order_by!r}")
    if "descending" in meta and not isinstance(meta["descending"], bool):
        _fail("META.descending 必须是布尔值")
    limit = meta.get("limit")
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0):
        _fail("META.limit 必须是正整数")

    entry = _literal(_top_level_value(tree, "ENTRY_SIGNALS"))
    exit_ = _literal(_top_level_value(tree, "EXIT_SIGNALS"))
    for name, value in (("ENTRY_SIGNALS", entry), ("EXIT_SIGNALS", exit_)):
        if value is not None and (
            not isinstance(value, (list, tuple))
            or not all(isinstance(item, str) for item in value)
        ):
            _fail(f"{name} 必须是字符串列表")
    if backend == "polars_expr":
        if not isinstance(entry, (list, tuple)):
            _fail("polars_expr 必须定义 ENTRY_SIGNALS 列表")
        if len(entry) > 8:
            _fail("ENTRY_SIGNALS 最多 8 个 (QMT 导出真值表校验上限)")
    elif backend == "minute_filter":
        if not isinstance(entry, (list, tuple)) or not entry:
            _fail("minute_filter 必须定义非空 ENTRY_SIGNALS")
        if not all(str(item).startswith("csgi_") for item in entry):
            _fail("minute_filter 的 ENTRY_SIGNALS 必须全部是 csgi_* 盘中信号")
        if len(entry) > 6:
            _fail("分钟策略 ENTRY_SIGNALS 最多 6 个 (QMT 导出真值表校验上限)")


def validate_ai_strategy_spec(
    code: str, meta: dict, backend: str, *, strict_meta: bool = True
) -> None:
    """校验 AI 生成策略与各后端运行期契约的对应关系; 失败抛 ValueError。

    strict_meta=False 只校验运行期契约 (入口/导入/矩阵), 跳过 RULES/params/
    asset_types 等新规范 —— 用于更新历史 AI 策略, 避免旧文件无法再保存。
    """
    if backend not in {"polars_expr", "matrix_native", "minute_filter"}:
        _fail(
            f"AI 策略只允许可导出 QMT 的三档后端 (polars_expr / matrix_native / "
            f"minute_filter)，当前是 {backend!r}"
        )
    tree = ast.parse(code)
    _validate_imports(tree, backend)
    _validate_entrypoint_signatures(tree, backend, meta)
    if backend == "matrix_native":
        _validate_matrix_spec(tree, meta)
    if strict_meta:
        _validate_meta_spec(tree, meta, backend)
