"""AI 策略生成的「后端自选」契约 — 让跨日需求不再必然生成失败。

回归的是三类真实失败:
1. 请求侧根本不能指定 python_history_legacy → 跨日需求只能被塞进 polars_expr。
2. 修复轮要求「保留原执行后端」→ 唯一一次 LLM 修复机会被浪费在错误后端里。
3. 无需后端偏好的普通需求被默认钉死在 polars_expr。
"""
from __future__ import annotations

import pytest

from app.api.strategy import AIIterateRequest, BuildRequest, _build_execution_backend
from app.strategy.ai_generator import AIStrategyGenerator
from app.strategy.prompt_builder import build_step1

_CROSS_DAY_RULES = "5日线上穿100日线时买入"

# 需要跨日判断却被写成 polars_expr 的代码 (真实失败形态)
_CROSS_DAY_IN_POLARS = '''"""上穿策略 (后端写错)"""
import polars as pl

META = {
    "id": "ai_x",
    "name": "5日线上穿100日线",
    "params": [],
    "scoring": {},
}

EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = []
EXIT_SIGNALS = []

def filter(df: pl.DataFrame, params: dict) -> pl.Expr:
    prev = pl.col("ma5").shift(1).over("symbol")
    return (pl.col("ma5") > pl.col("ma100")) & (prev <= pl.col("ma100").shift(1))
'''


def test_request_models_accept_auto_and_history_backend():
    assert BuildRequest(step=1).execution_backend == "auto"
    assert AIIterateRequest().execution_backend == "auto"
    assert BuildRequest(step=1, execution_backend="python_history_legacy").execution_backend \
        == "python_history_legacy"


def test_auto_prompt_lets_model_choose_backend():
    prompt = build_step1("上穿策略", "5日线上穿100日线", "long", _CROSS_DAY_RULES,
                         execution_backend="auto")
    # 自动选择时必须把判定规则交给模型, 而不是钉死一个后端
    assert "python_history_legacy" in prompt
    assert "自行选择" in prompt
    assert "上穿" in prompt or "多日" in prompt


def test_fixed_prompt_still_locks_backend():
    prompt = build_step1("策略", "描述", "long", "规则",
                         execution_backend="matrix_native")
    assert "matrix_native" in prompt
    assert "不得自行更换" in prompt
    assert "自行选择" not in prompt


def test_step2_update_keeps_existing_code_backend():
    """修改已有策略时后端跟着代码走, 不让 AI 悄悄换后端。"""
    req = BuildRequest(step=2, execution_backend="polars_expr",
                       current_code=_CROSS_DAY_IN_POLARS)
    # 显式传了 polars_expr 但代码里也是 polars_expr → 保持一致
    assert _build_execution_backend(req) == "polars_expr"

    req_auto = BuildRequest(step=2, current_code=_CROSS_DAY_IN_POLARS)
    assert _build_execution_backend(req_auto) == "polars_expr"

    history_code = _CROSS_DAY_IN_POLARS.replace(
        'EXECUTION_BACKEND = "polars_expr"',
        'EXECUTION_BACKEND = "python_history_legacy"\nLOOKBACK_DAYS = 100',
    ).replace("def filter(", "def filter_history(")
    assert _build_execution_backend(
        BuildRequest(step=2, current_code=history_code)
    ) == "python_history_legacy"


def test_auto_qmt_prompt_limits_to_exportable_backends():
    """lite 的「自动判断」: 只在 QMT 可导出的两档里选, 跨日落矩阵而不是历史后端。"""
    prompt = build_step1("上穿策略", "5日线上穿100日线", "long", _CROSS_DAY_RULES,
                         execution_backend="auto_qmt")
    assert "polars_expr" in prompt and "matrix_native" in prompt
    assert "python_history_legacy 不可用" in prompt
    # 不能沿用全仓库 auto 的「多日条件 → python_history_legacy」那条
    assert "python_history_legacy + filter_history()" not in prompt


def test_auto_qmt_rejects_non_exportable_backend():
    gen = AIStrategyGenerator(execution_backend="auto_qmt")
    result = gen.validate_code(_CROSS_DAY_IN_POLARS.replace(
        'EXECUTION_BACKEND = "polars_expr"',
        'EXECUTION_BACKEND = "python_history_legacy"\nLOOKBACK_DAYS = 100',
    ).replace("def filter(", "def filter_history("))
    assert not result["valid"]
    assert "matrix_native 或 polars_expr" in result["error"]
    assert gen.needs_structural_repair(result)


_VALID_HISTORY = '''"""放量突破"""
import polars as pl

META = {
    "id": "ai_h",
    "name": "放量突破",
    "params": [],
    "scoring": {},
}

EXECUTION_BACKEND = "python_history_legacy"
LOOKBACK_DAYS = 8
REQUIRED_FEATURES = {"volume"}

def filter_history(df: pl.DataFrame, params: dict) -> pl.DataFrame:
    if df.is_empty() or "date" not in df.columns:
        return df
    hist = df.sort(["symbol", "date"]).with_columns([
        pl.col("volume").shift(1).over("symbol").alias("_prev_volume"),
    ])
    return hist.filter(pl.col("volume") > pl.col("_prev_volume"))
'''


def test_locked_polars_rejects_history_code():
    """显式锁定 polars_expr 时不能偷偷产出 filter_history —— 否则保存后导不出 QMT。"""
    assert AIStrategyGenerator(execution_backend="auto").validate_code(_VALID_HISTORY)["valid"]
    locked = AIStrategyGenerator(execution_backend="polars_expr").validate_code(_VALID_HISTORY)
    assert not locked["valid"]
    assert "必须保持为 polars_expr" in locked["error"]


@pytest.mark.asyncio
async def test_repair_prompt_allows_switching_backend_on_cross_day_error(monkeypatch):
    """跨日算子被写进 polars_expr 时, 修复提示必须允许换成历史后端。"""
    gen = AIStrategyGenerator(execution_backend="polars_expr")
    captured: dict[str, str] = {}

    async def fake_call(prompt: str, guide: str) -> str:
        captured["prompt"] = prompt
        return "```python\nprint('stub')\n```"

    monkeypatch.setattr(gen, "_call_llm", fake_call)
    error = (
        "策略静态校验失败: polars_expr 的 filter() 每日每标的只有一行, "
        "不能用跨日算子 shift; 需要多日判断请改用 python_history_legacy + filter_history()"
    )
    await gen.repair_code(_CROSS_DAY_IN_POLARS, error)

    prompt = captured["prompt"]
    assert 'python_history_legacy' in prompt
    assert "保留原执行后端" not in prompt


@pytest.mark.asyncio
async def test_repair_prompt_fixes_missing_over_before_switching_backend(monkeypatch):
    """漏 .over 的报错里也含「跨日算子」, 不能误判成该换后端。"""
    gen = AIStrategyGenerator(execution_backend="polars_expr")
    captured: dict[str, str] = {}

    async def fake_call(prompt: str, guide: str) -> str:
        captured["prompt"] = prompt
        return "```python\nprint('stub')\n```"

    monkeypatch.setattr(gen, "_call_llm", fake_call)
    error = (
        "策略静态校验失败: filter() 拿到的是多标的 × 多日窗口, 跨日算子 shift "
        "必须带 .over(\"symbol\") 按标的切窗"
    )
    await gen.repair_code(_CROSS_DAY_IN_POLARS, error)

    prompt = captured["prompt"]
    assert ".over" in prompt
    assert "python_history_legacy" not in prompt


@pytest.mark.asyncio
async def test_auto_qmt_repair_moves_lookback_error_to_matrix(monkeypatch):
    """受限自选里 polars_expr 的 filter() 导不出 QMT: 补 LOOKBACK_DAYS 也救不了, 必须换矩阵。"""
    gen = AIStrategyGenerator(execution_backend="auto_qmt")
    captured: dict[str, str] = {}

    async def fake_call(prompt: str, guide: str) -> str:
        captured["prompt"] = prompt
        return "```python\nprint('stub')\n```"

    monkeypatch.setattr(gen, "_call_llm", fake_call)
    error = "策略静态校验失败: polars_expr 的 filter() 未声明 LOOKBACK_DAYS, 输入只有当日一行"
    await gen.repair_code(_CROSS_DAY_IN_POLARS, error)

    prompt = captured["prompt"]
    assert "matrix_native" in prompt
    assert "补上模块顶层 LOOKBACK_DAYS" not in prompt


@pytest.mark.asyncio
async def test_auto_qmt_repair_moves_export_error_to_matrix(monkeypatch):
    """导出闸门判不过时 (filter 引用了信号之外的列) 必须换矩阵实现。"""
    gen = AIStrategyGenerator(execution_backend="auto_qmt")
    captured: dict[str, str] = {}

    async def fake_call(prompt: str, guide: str) -> str:
        captured["prompt"] = prompt
        return "```python\nprint('stub')\n```"

    monkeypatch.setattr(gen, "_call_llm", fake_call)
    error = (
        "生成结果导不出 QMT: filter() 引用了信号之外的列 close, ma20; "
        "QMT 导出只重算 ENTRY_SIGNALS 里声明的已注册信号"
    )
    await gen.repair_code(_CROSS_DAY_IN_POLARS, error)

    prompt = captured["prompt"]
    assert "matrix_native" in prompt and "MATRIX_STRATEGY" in prompt
    # 骨架必须写出来, 否则模型只会把 EXECUTION_BACKEND 改掉、留着 polars 代码
    assert "compute_signals" in prompt
    assert "补上模块顶层 LOOKBACK_DAYS" not in prompt


# 当日自算条件: 静态校验完全合法, 但 QMT 侧算不出来 —— 导出时才炸。
_SELF_COMPUTED_SAME_DAY = '''"""均线多头+放量"""
import polars as pl

META = {
    "id": "ai_sd",
    "name": "均线多头放量",
    "params": [],
    "scoring": {},
}

EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = []
EXIT_SIGNALS = []

def filter(df: pl.DataFrame, params: dict) -> pl.Expr:
    return (pl.col("ma5") > pl.col("ma20")) & (pl.col("vol_ratio_5d") > 1.5)
'''


def test_auto_qmt_rejects_self_computed_filter():
    """auto_qmt 承诺「生成即可导出」: 自算 filter 必须在生成期就判失败。"""
    result = AIStrategyGenerator(execution_backend="auto_qmt").validate_code(
        _SELF_COMPUTED_SAME_DAY
    )
    assert not result["valid"]
    assert result["error"].startswith("生成结果导不出 QMT: ")
    assert "ma20" in result["error"]
    assert AIStrategyGenerator.needs_structural_repair(result)
    # 普通 auto 没有导出承诺, 同一份代码必须放行
    assert AIStrategyGenerator(execution_backend="auto").validate_code(
        _SELF_COMPUTED_SAME_DAY
    )["valid"]


_DECLARED_SIGNAL_ONLY = _SELF_COMPUTED_SAME_DAY.replace(
    'ENTRY_SIGNALS = []',
    'ENTRY_SIGNALS = ["signal_limit_up"]',
).replace(
    'return (pl.col("ma5") > pl.col("ma20")) & (pl.col("vol_ratio_5d") > 1.5)',
    'return pl.col("signal_limit_up")',
)


def test_auto_qmt_accepts_filter_made_of_declared_signals():
    """只由 ENTRY_SIGNALS 组合而成的 filter() 才是 QMT 可重算的形态。"""
    assert AIStrategyGenerator(execution_backend="auto_qmt").validate_code(
        _DECLARED_SIGNAL_ONLY
    )["valid"]


@pytest.mark.asyncio
async def test_repair_prompt_asks_bounded_window_for_cumulative_ops(monkeypatch):
    """cum_*/ewm_* 在 polars_expr 被禁: 换后端也救不了, 修复提示必须要求改有界窗口。"""
    gen = AIStrategyGenerator(execution_backend="polars_expr")
    captured: dict[str, str] = {}

    async def fake_call(prompt: str, guide: str) -> str:
        captured["prompt"] = prompt
        return "```python\nprint('stub')\n```"

    monkeypatch.setattr(gen, "_call_llm", fake_call)
    error = (
        "策略静态校验失败: polars_expr 不能用无限记忆算子 cum_sum — 取值取决于"
        "窗口从哪天开始, 有限窗口与回测全量 panel 必然不一致"
    )
    await gen.repair_code(_CROSS_DAY_IN_POLARS, error)

    prompt = captured["prompt"]
    assert "rolling_mean" in prompt
    assert "python_history_legacy" not in prompt


@pytest.mark.asyncio
async def test_repair_prompt_keeps_backend_when_error_is_unrelated(monkeypatch):
    """非跨日错误仍然保留原后端, 不制造无谓改动。"""
    gen = AIStrategyGenerator(execution_backend="polars_expr")
    captured: dict[str, str] = {}

    async def fake_call(prompt: str, guide: str) -> str:
        captured["prompt"] = prompt
        return "```python\nprint('stub')\n```"

    monkeypatch.setattr(gen, "_call_llm", fake_call)
    await gen.repair_code(_CROSS_DAY_IN_POLARS, "解析META失败: 找不到 META 字典")

    assert "保留原执行后端" in captured["prompt"]
