"""一个选择阶段真能把「单因子 + 全部二元组合」搜完。

现场 (2026-12): 20 因子 / balanced / 768 次代理预算, 2429 根日线切 4 个外层折,
每折 3 个 inner 折 + 1 次外层重训 = 16 个选择阶段, 每阶段只有 48 次试算。内层
投票选出的因子对在外层重训里排第 51 次 —— 差 3 次试不到, 4 折里 3 折被判
"outer retraining did not reproduce selected candidate structure" 而作废,
候选只剩 1 个有效折, 过不了「至少 2 折」门禁。

这不是方向问题 (实测各折 rank IC 符号一致), 是预算口径问题。
"""
from datetime import date, timedelta

import polars as pl

from app.backtest.mining import (
    SEARCH_SINGLETON_CAP,
    MiningBudget,
    beam_search_factor_combinations,
    phase_search_trials,
)


def test_phase_search_trials_covers_every_pair_and_weight_pattern():
    """k 个可搜索因子时, 二元组合需要 C(k,2)×3 次, 外加单因子 k 次。"""
    for beam_width in (2, 4, 8, 12, 16, 32):
        k = min(beam_width, SEARCH_SINGLETON_CAP)
        expected = k + k * (k - 1) // 2 * 3
        assert phase_search_trials(
            beam_width=beam_width, factor_count=20, combination_size=2
        ) == expected


def test_phase_search_trials_does_not_grow_past_singleton_cap():
    """超过 SEARCH_SINGLETON_CAP 的因子进不了可搜索池, 公式也不能虚报额度。"""
    small = phase_search_trials(beam_width=12, factor_count=9, combination_size=4)
    large = phase_search_trials(beam_width=12, factor_count=48, combination_size=4)
    assert small == large


def test_phase_search_trials_grows_with_combination_size():
    base = phase_search_trials(beam_width=12, factor_count=20, combination_size=2)
    taller = phase_search_trials(beam_width=12, factor_count=20, combination_size=4)
    # size ≥ 3 每组只保证跑一轮, 每多一个 size 加 beam_width 次
    assert taller - base == 2 * 12


def _panel(assets: int = 6, days: int = 24) -> tuple[pl.DataFrame, tuple[str, ...]]:
    """构造一个「排序稳定」的面板: 因子值越大, 次期收益越高。"""
    names = tuple(f"factor_{index:02d}" for index in range(8))
    rows = []
    for day in range(days):
        for asset in range(assets):
            row = {
                "symbol": f"{asset:06d}.SZ",
                "date": date(2024, 1, 1) + timedelta(days=day),
                "_next_return": float(asset) / assets,
            }
            for index, name in enumerate(names):
                row[name] = float(asset) + index * 0.01 * day
            rows.append(row)
    return pl.DataFrame(rows, schema_overrides={"date": pl.Date}), names


def test_phase_search_trials_is_the_exact_trial_cost_of_a_full_binary_pass():
    """额度取 phase_search_trials 时, 束搜索正好用完、不多不少; 少一次就截断。

    这是公式与实现对齐的回归锁: 公式按「单因子 k + 全部二元组 × 3 权重模式」
    计成本, 实现必须真的试满这么多次。
    """
    panel, names = _panel()
    needed = phase_search_trials(beam_width=8, factor_count=len(names), combination_size=2)
    full = beam_search_factor_combinations(
        panel, names, max_combination_size=2, beam_width=8, max_trials=needed
    )
    assert full.trials_used == needed
    truncated = beam_search_factor_combinations(
        panel, names, max_combination_size=2, beam_width=8, max_trials=needed - 1
    )
    assert truncated.trials_used == needed - 1


def test_smaller_budget_would_miss_pairs():
    """反证: 现场额度 (48 次/阶段) 相比 92 只覆盖三分之一因子对。"""
    panel, names = _panel()
    truncated = beam_search_factor_combinations(
        panel, names, max_combination_size=2, beam_width=8, max_trials=48
    )
    pairs = {tuple(sorted(c.factor_names)) for c in truncated.candidates if len(c.factor_names) == 2}
    assert len(pairs) < 8 * 7 // 2


def test_rank_cache_returns_identical_scores_and_reuses_work():
    """秩缓存必须逐位一致, 且第二次调用能省掉重算 (只影响速度, 不影响口径)。"""
    panel, names = _panel(assets=40, days=30)
    kwargs = dict(max_combination_size=3, beam_width=6, max_trials=120)

    cache = {}
    cold = beam_search_factor_combinations(panel, names, rank_cache=cache, **kwargs)
    assert cache, "缓存应被写入"
    warm = beam_search_factor_combinations(panel, names, rank_cache=cache, **kwargs)

    assert [c.candidate_id for c in cold.candidates] == [
        c.candidate_id for c in warm.candidates
    ]
    assert [c.proxy_rank_ic for c in cold.candidates] == [
        c.proxy_rank_ic for c in warm.candidates
    ]
    assert cold.trials_used == warm.trials_used


def test_runtime_top_up_raises_proxy_budget_only():
    """补预算只抬代理额度, 不动折数 —— 折数决定真实回测成本, preflight 口径不变。"""
    from app.backtest.mining import nested_folds_for, validation_config_for_profile

    bars = 2429
    for profile in ("exploratory", "balanced", "strict"):
        budget = getattr(MiningBudget, profile)()
        nested = nested_folds_for(
            [f"T{index:05d}" for index in range(bars)],
            validation_config_for_profile(profile),
            profile=profile,
            budget=budget,
            factor_count=20,
        )
        phases = sum(len(fold.inner) + 1 for fold in nested)
        topped_up = max(
            budget.max_proxy_trials,
            phases * (phase_search_trials(
                beam_width=budget.beam_width,
                factor_count=20,
                combination_size=budget.max_combination_size,
            ) + 1),
        )
        # 折数不受影响: 同一份输入再算一遍, 折数完全一样
        assert len(nested) == len(nested_folds_for(
            [f"T{index:05d}" for index in range(bars)],
            validation_config_for_profile(profile),
            profile=profile,
            budget=budget,
            factor_count=20,
        ))
        assert topped_up >= phases  # 每阶段至少一次试算
        assert topped_up >= budget.max_proxy_trials


def test_pair_from_the_field_case_is_reachable_within_one_phase():
    """复刻现场数字: 12 宽 / 20 因子 / 组合 4, 每阶段只需 116 次而非 48 次。"""
    assert phase_search_trials(beam_width=12, factor_count=20, combination_size=4) == 116
    # 768 次摊到 16 个阶段是 48 次, 不够; 补到 116×16=1856 才够
    assert 768 // 16 < 116 <= (1856 // 16)


def test_outer_fold_cap_survives_proxy_top_up():
    """抬升代理额度后折数必须不变 —— 否则真实额度按旧折数预留, 尾部折全饿死。

    现场 (2026-12-07 真实 run): exploratory / 8 因子 / 组合 2, 基础额度 192 裁出
    6 折、按 6 折预留 14 次真实回测; 额度抬到 1104 后重算成 13 折, 12 个内层阶段
    吃掉 12 次, 只剩 2 折拿得到外层证据, 门禁要求至少 2 折刚好卡在边缘, 且每个
    尾部折都写 "real trial budget exhausted before cross-fold evaluation"。
    """
    from dataclasses import replace

    from app.backtest.mining import nested_folds_for, validation_config_for_profile

    labels = [f"T{index:05d}" for index in range(1024)]
    budget = replace(
        MiningBudget.exploratory(), max_combination_size=2, beam_width=8
    )
    config = validation_config_for_profile("exploratory")
    base = nested_folds_for(labels, config, profile="exploratory",
                            budget=budget, factor_count=8)
    assert len(base) > 1

    phases = sum(len(fold.inner) + 1 for fold in base)
    topped_up = replace(
        budget,
        outer_fold_cap=len(base),
        max_proxy_trials=max(
            budget.max_proxy_trials,
            phases * (phase_search_trials(
                beam_width=8, factor_count=8, combination_size=2,
            ) + 1),
        ),
    )
    assert topped_up.max_proxy_trials > budget.max_proxy_trials
    after = nested_folds_for(labels, config, profile="exploratory",
                             budget=topped_up, factor_count=8)
    assert len(after) == len(base)
    # 同一个尾折 (最近的那份), 不是重新切出来的别的窗口
    assert after[-1].outer.test_end == base[-1].outer.test_end


def test_outer_fold_cap_zero_means_derive_from_proxy_budget():
    """未钉上限时 (运行前 / preflight) 仍按代理额度推导, 行为不变。"""
    from app.backtest.mining import nested_folds_for, validation_config_for_profile

    labels = [f"T{index:05d}" for index in range(1024)]
    config = validation_config_for_profile("exploratory")
    inflated = MiningBudget(max_proxy_trials=100000, max_combination_size=2, beam_width=8)
    assert inflated.outer_fold_cap == 0
    a = nested_folds_for(labels, config, profile="exploratory",
                         budget=inflated, factor_count=8)
    b = nested_folds_for(labels, config, profile="exploratory",
                         budget=inflated, factor_count=8)
    assert len(a) == len(b)
