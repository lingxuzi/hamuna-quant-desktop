"""生成期校验: 代码调用的矩阵 API 参数名必须与真实签名一致。

模型常把「想要的功能」写成不存在的参数 —— 实测: 生成的策略写
``make_signal_matrix(market.shape, entry=..., scoring_features={...})``,
而真实签名里只有 ``entry/exit/score/entry_signal_code/...``。这种错能过静态
校验、能存盘, 到回测时才炸 (``make_signal_matrix() got an unexpected keyword
argument 'scoring_features'``), 用户只能在跑回测时才发现。

这里用**真实签名**做一次反射校验, 把这类错挡在生成期 (走既有的自动修复流程)
与保存期 (走既有的实跑闸)。校验只认参数名与个数, 不执行生成的代码。
"""
from __future__ import annotations

import ast
import inspect

from app.backtest import matrix as matrix_api

# 指南公开、模型会直接调用的矩阵 API。签名一律从 app.backtest.matrix 现取,
# 不在这里抄一份 —— 抄的会过期, 过期的签名会把对的代码判成错的。
CHECKED_FUNCS = (
    "make_signal_matrix",
    "matrix_feature",
    "valid_shift",
    "valid_rolling_mean",
    "valid_rolling_max",
    "valid_rolling_min",
    "valid_rolling_std",
    "valid_rolling_sum",
    "valid_ewm_adjust_false",
)

# 错误前缀: 让 needs_structural_repair 认出来 → 交回模型自动改一遍
API_ERROR_PREFIX = "矩阵 API 调用不合法: "


def _real_signature(name: str) -> inspect.Signature | None:
    func = getattr(matrix_api, name, None)
    if func is None or not callable(func):
        return None
    try:
        return inspect.signature(func)
    except (TypeError, ValueError):  # pragma: no cover - C 扩展无签名
        return None


def _local_aliases(tree: ast.Module) -> dict[str, str]:
    """本地名字 → 真实 API 名 (from app.backtest.matrix import X as Y)。"""
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("app.backtest.matrix"):
            for alias in node.names:
                if alias.name in CHECKED_FUNCS:
                    aliases[alias.asname or alias.name] = alias.name
    return aliases


def _called_name(node: ast.AST, aliases: dict[str, str]) -> str | None:
    """取出这次调用对应的真实 API 名 (支持 import 别名与模块属性调用)。"""
    if isinstance(node, ast.Name):
        return aliases.get(node.id)
    if isinstance(node, ast.Attribute) and node.attr in CHECKED_FUNCS:
        # `from app.backtest import matrix` 后的 matrix.make_signal_matrix(...)
        base = node.value
        if isinstance(base, ast.Name) and base.id in {"matrix", "matrix_api", "backtest_matrix"}:
            return node.attr
        if isinstance(base, ast.Attribute) and base.attr == "matrix":
            return node.attr
    return None


def _describe(sig: inspect.Signature) -> str:
    return f"({', '.join(str(p) for p in sig.parameters.values())})"


def check_matrix_api_calls(code: str) -> list[str]:
    """检查代码里对矩阵 API 的调用是否与真实签名相符。

    Returns: 问题描述列表 (空 = 全部合法)。
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []  # 语法错误由别的校验负责报
    aliases = _local_aliases(tree)
    problems: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _called_name(node.func, aliases)
        if name is None:
            continue
        sig = _real_signature(name)
        if sig is None:
            continue
        params = sig.parameters
        accepts_kwargs = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        keyword_names = {kw.arg for kw in node.keywords if kw.arg}
        if not accepts_kwargs:
            for kw in keyword_names:
                if kw not in params:
                    problems.append(
                        f"{name}() 不接受参数 {kw!r}, 真实签名是 "
                        f"{name}{_describe(sig)}"
                    )
        # 必填参数 (无默认值) 必须给到
        given_positional = len(node.args)
        positional_params = [
            p for p in params.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        accepts_var_positional = any(
            p.kind is inspect.Parameter.VAR_POSITIONAL for p in params.values()
        )
        if not accepts_var_positional and given_positional > len(positional_params):
            problems.append(
                f"{name}() 最多接受 {len(positional_params)} 个位置参数, 传了 "
                f"{given_positional} 个 (其余参数必须按名字传); 真实签名是 {name}{_describe(sig)}"
            )
        for pname, param in params.items():
            if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
                continue
            if param.default is not inspect.Parameter.empty:
                continue
            if pname in keyword_names:
                continue
            if pname in params and list(params).index(pname) < given_positional:
                continue
            problems.append(
                f"{name}() 缺少必填参数 {pname!r}, 真实签名是 {name}{_describe(sig)}"
            )
    # 去重且保持顺序
    seen: set[str] = set()
    unique: list[str] = []
    for p in problems:
        if p not in seen:
            seen.add(p)
            unique.append(p)
    return unique


def api_error_message(problems: list[str]) -> str:
    """把问题列表压成给模型看的一句话。"""
    return API_ERROR_PREFIX + "; ".join(problems)


__all__ = [
    "API_ERROR_PREFIX",
    "CHECKED_FUNCS",
    "api_error_message",
    "check_matrix_api_calls",
]
