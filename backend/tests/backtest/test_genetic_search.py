"""遗传搜索契约: 只在 select 窗上搜索、输出可进候选池的 MiningCandidate。"""
from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

import numpy as np
import polars as pl
import pytest

from app.backtest.genetic_search import genetic_search_factor_combinations
from app.backtest.mining import (
    FactorMetric,
    MiningBudget,
    MiningRequest,
    MiningService,
    NestedValidationConfig,
    _factor_candidate,
    _phase_allowances,
    compute_candidate_signature,
)


def _panel(days: int = 60, assets: int = 40, seed: int = 11) -> pl.DataFrame:
    """f0/f1 带真实信号, f2/f3 是噪声 —— GA 应把前两者权重搜上来。"""
    rng = np.random.default_rng(seed)
    rows = []
    start = date(2024, 1, 2)
    for day in range(days):
        current = start + timedelta(days=day)
        for asset in range(assets):
            values = {f"f{i}": float(rng.normal()) for i in range(4)}
            target = 0.8 * values["f0"] - 0.6 * values["f1"] + float(rng.normal()) * 0.3
            rows.append({"symbol": f"{asset:06d}.SZ", "date": current,
                         **values, "_next_return": target})
    return pl.DataFrame(rows)


def test_ga_finds_signal_and_returns_ranked_candidates():
    panel = _panel()
    result = genetic_search_factor_combinations(
        panel, ("f0", "f1", "f2", "f3"),
        max_combination_size=2, population_size=16, generations=5, max_trials=200,
    )
    assert result.candidates
    assert result.trials_used <= 200
    # 排名第一的候选必须包含真实信号因子, 而不是噪声
    assert "f0" in result.candidates[0].factor_names or "f1" in result.candidates[0].factor_names
    # 方向是搜出来的: f1 与 target 负相关, 直方图里应出现 low
    signs = {name: d for name, d in zip(
        result.candidates[0].factor_names, result.candidates[0].directions, strict=True)}
    if "f1" in signs:
        assert signs["f1"] == -1


def test_ga_respects_trial_budget():
    panel = _panel(days=40, assets=30)
    result = genetic_search_factor_combinations(
        panel, ("f0", "f1", "f2", "f3"),
        population_size=32, generations=10, max_trials=20,
    )
    assert result.trials_used <= 20
    assert result.budget_exhausted is True


def test_ga_selection_window_excludes_outside_dates():
    """select 窗之外的数据完全不能影响结果 (泄漏边界)。"""
    panel = _panel()
    labels = sorted(str(v)[:10] for v in panel["date"].unique().to_list())
    start, end = labels[0], labels[len(labels) // 2]

    baseline = genetic_search_factor_combinations(
        panel, ("f0", "f1", "f2", "f3"), select_start=start, select_end=end,
        population_size=12, generations=3, max_trials=120, seed=3,
    )
    # 把 select 窗之后的收益全翻成噪声: 结果必须完全一致
    inside = pl.col("date").cast(pl.Utf8).str.slice(0, 10)
    tampered = panel.with_columns(
        pl.when(inside > end).then(-pl.col("_next_return") * 1000.0)
        .otherwise(pl.col("_next_return")).alias("_next_return")
    )
    again = genetic_search_factor_combinations(
        tampered, ("f0", "f1", "f2", "f3"), select_start=start, select_end=end,
        population_size=12, generations=3, max_trials=120, seed=3,
    )
    assert baseline.candidates == again.candidates


def test_ga_candidates_carry_valid_signatures():
    """GA 候选要能进同一份 candidates 工件: 签名必须可计算且不碰撞。"""
    panel = _panel()
    result = genetic_search_factor_combinations(
        panel, ("f0", "f1", "f2", "f3"),
        max_combination_size=3, population_size=16, generations=4, max_trials=200,
    )
    signatures = [c.candidate_id for c in result.candidates]
    assert len(signatures) == len(set(signatures))
    for candidate in result.candidates:
        assert candidate.candidate_id == compute_candidate_signature(candidate.definition())


def test_ga_rejects_bad_inputs():
    panel = _panel(days=20)
    with pytest.raises(ValueError, match="at least one factor"):
        genetic_search_factor_combinations(panel, ())
    with pytest.raises(ValueError, match="max_trials"):
        genetic_search_factor_combinations(panel, ("f0",), max_trials=0)


# --- 与 MiningService 的合流契约 -------------------------------------------------


def test_phase_allowances_give_ga_its_own_budget_channel():
    """GA 单独一条通道: 切 beam 的额度正是要修的那个根因。"""
    budget = MiningBudget(max_proxy_trials=192, ga_proxy_trials=96)
    beam, ga = _phase_allowances(budget, proxy_used=0, ga_used=0, phases_left=8)
    assert beam == 24
    assert ga == 12
    # 剩余不够一个种群时 GA 直接不跑, 免得退化成正的随机抽样
    _, starved = _phase_allowances(budget, proxy_used=0, ga_used=90, phases_left=8)
    assert starved == 0


def test_ga_structure_survives_outer_retraining(monkeypatch):
    """GA 在内层选出的结构必须能在外层重训里被复现, 否则 GA 白搜。

    内层只让 GA 返回一个固定结构 (beam 返回空), 外层重训走同一套两路搜索;
    若外层只跑 beam, 这个用例会以「没有可评候选」失败。
    """
    import app.backtest.genetic_search as ga_module

    panel = (
        pl.DataFrame({
            "symbol": [f"{a:03d}.SZ" for a in range(6)] * 12,
            "date": [date(2024, 1, 2) + timedelta(days=d) for d in range(12) for _ in range(6)],
        })
        .with_columns([
            (pl.col("symbol").str.slice(0, 3).cast(pl.Int32)
             + pl.col("date").dt.day()).alias("f0"),
            (pl.col("date").dt.day() * 2.0).alias("f1"),
        ])
        .with_columns((pl.col("f0") * 0.5 - pl.col("f1") * 0.25).alias("_next_return"))
    )
    ga_candidate = _factor_candidate(("f0",), (1.0,), (1,), 0.9, 0.5, 50, 12)

    def fake_ga(*_args, **_kwargs):
        return SimpleNamespace(
            candidates=(ga_candidate,),
            trials_used=1,
            generations_run=1,
            cancelled=False,
            budget_exhausted=False,
            elapsed_ms=0.0,
        )

    monkeypatch.setattr(
        ga_module, "genetic_search_factor_combinations", fake_ga
    )
    monkeypatch.setattr(
        "app.backtest.mining.beam_search_factor_combinations",
        lambda *_a, **_k: SimpleNamespace(
            candidates=(), trials_used=0, cancelled=False,
            budget_exhausted=False, elapsed_ms=0.0,
        ),
    )

    class Evaluator:
        def __init__(self):
            self.calls: list[dict] = []

        def evaluate_candidate(self, _train, _test, definition):
            self.calls.append(dict(definition))
            return {"score": 1.0}

    request = MiningRequest(
        factor_names=("f0", "f1"),
        budget=MiningBudget(
            max_combination_size=1,
            max_proxy_trials=32,
            ga_proxy_trials=64,
            max_trials=4,
        ),
        validation=NestedValidationConfig(
            outer_train_bars=8,
            outer_test_bars=2,
            outer_step_bars=2,
            inner_train_bars=4,
            inner_test_bars=2,
            inner_step_bars=2,
            purge_bars=0,
            embargo_bars=0,
            min_train_bars=4,
        ),
        profile="exploratory",
    )
    evaluator = Evaluator()
    result = MiningService().run(
        panel,
        request,
        metric_provider=lambda _train, _names: (
            FactorMetric("f0", 1.0, 1.0, 1.0, 0.1),
            FactorMetric("f1", 0.5, 0.5, 1.0, 0.1),
        ),
        evaluator=evaluator,
    )
    fold = result.folds[0]
    assert fold.selected_candidate_id == ga_candidate.candidate_id, fold.error
    assert evaluator.calls, "外层重训没有产出可评候选"
    assert ga_candidate.candidate_id in {
        candidate.candidate_id for candidate in fold.candidates
    }
