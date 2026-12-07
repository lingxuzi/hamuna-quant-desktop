"""遗传搜索: 在训练窗上用代理适应度演化因子组合, 与 beam search 并列进候选池。

定位与边界 (写进 PR 与 docs/factor-system-design.md §16):
  - **只吃传进来的训练窗**, 窗外的行不参与适应度计算 (``select_start`` /
    ``select_end`` 可再收窄); 真实评估仍在外层测试窗上做, 泄漏边界由调用方与
    ``_proxy_blocks`` 的过滤共同保证;
  - 晋级仍走同一套 outer 折逐折证据与 ``evaluate_candidate_gate``, GA 不另设门槛;
  - 输出 ``MiningCandidate``, 与 beam 候选同签名、同工件、同去重口径。

不做: 不改折几何、不扩真实回测预算。代理适应度复用 ``_proxy_rank_ic`` —— 它
逐日截面池化, 与 A 股截面场景对应。
"""
from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
import polars as pl

from app.backtest.mining import (
    MAX_COMBINATION_SIZE,
    CancelCheck,
    MiningCandidate,
    _cancelled,
    _factor_candidate,
    _proxy_blocks,
    _proxy_rank_ic,
    _rank_candidates,
)

# 权重网格与 beam 的「单因子加倍」同一批取值, 保证两路搜出的结构可比。
WEIGHT_RUNGS: tuple[float, ...] = (1.0, 2.0)

# 种群与代数: 每代最多 population_size 次适应度评估, 由 max_trials 再收一次。
DEFAULT_POPULATION = 24
DEFAULT_GENERATIONS = 4
# 一轮变异里同时翻方向 / 换权重的概率; 只改因子集就是 beam 的邻域, 不是 GA 的价值。
_MUTATE_PARAM_P = 0.35


@dataclass(frozen=True)
class GeneticSearchResult:
    candidates: tuple[MiningCandidate, ...]
    trials_used: int
    generations_run: int
    cancelled: bool
    budget_exhausted: bool
    elapsed_ms: float


# 基因组 = (因子下标升序元组, 权重元组, 方向元组 ±1), 三者一一对应。
Genome = tuple[tuple[int, ...], tuple[float, ...], tuple[int, ...]]


def _make_genome(
    indices: Sequence[int],
    rng: np.random.Generator,
) -> Genome:
    ordered = tuple(sorted(set(int(i) for i in indices)))
    return (
        ordered,
        tuple(float(WEIGHT_RUNGS[int(rng.integers(len(WEIGHT_RUNGS)))]) for _ in ordered),
        tuple((1 if rng.random() < 0.5 else -1) for _ in ordered),
    )


def _random_genome(
    factor_count: int,
    max_size: int,
    rng: np.random.Generator,
) -> Genome:
    size = int(rng.integers(1, max_size + 1))
    return _make_genome(
        rng.choice(factor_count, size=size, replace=False).tolist(), rng
    )


def _mutate(genome: Genome, factor_count: int, max_size: int,
            rng: np.random.Generator) -> Genome:
    indices, weights, directions = genome
    genes = set(indices)
    if rng.random() < 0.4 and len(genes) < max_size:
        genes.add(int(rng.integers(factor_count)))
    if rng.random() < 0.3 and len(genes) > 1:
        genes.discard(int(rng.choice(sorted(genes))))
    if not genes:
        genes.add(int(rng.integers(factor_count)))

    ordered = tuple(sorted(genes))
    # 沿用父代在重叠因子上的权重与方向; 新增因子随机初始化。
    inherited = dict(zip(indices, zip(weights, directions, strict=True), strict=True))
    new_weights: list[float] = []
    new_directions: list[int] = []
    for index in ordered:
        if index in inherited:
            weight, direction = inherited[index]
            if rng.random() < _MUTATE_PARAM_P:
                weight = float(WEIGHT_RUNGS[int(rng.integers(len(WEIGHT_RUNGS)))])
            if rng.random() < _MUTATE_PARAM_P:
                direction = -direction
        else:
            weight = float(WEIGHT_RUNGS[int(rng.integers(len(WEIGHT_RUNGS)))])
            direction = 1 if rng.random() < 0.5 else -1
        new_weights.append(weight)
        new_directions.append(direction)
    return ordered, tuple(new_weights), tuple(new_directions)


def _crossover(left: Genome, right: Genome, rng: np.random.Generator) -> Genome:
    """单点交叉: 因子集取并集的一半, 参数按来源继承。"""
    pool = sorted(set(left[0]) | set(right[0]))
    if len(pool) <= 1:
        return left
    keep = pool[: max(1, int(np.ceil(len(pool) * 0.5)))]
    if rng.random() < 0.5:
        keep = pool[-len(keep):]
    sources = {**dict(zip(left[0], zip(left[1], left[2], strict=True), strict=True)),
               **dict(zip(right[0], zip(right[1], right[2], strict=True), strict=True))}
    weights = tuple(sources[i][0] for i in keep)
    directions = tuple(sources[i][1] for i in keep)
    return tuple(keep), weights, directions


def genetic_search_factor_combinations(
    panel: pl.DataFrame,
    factor_names: Sequence[str],
    *,
    target_column: str = "_next_return",
    date_column: str = "date",
    select_start: Any | None = None,
    select_end: Any | None = None,
    max_combination_size: int = MAX_COMBINATION_SIZE,
    population_size: int = DEFAULT_POPULATION,
    generations: int = DEFAULT_GENERATIONS,
    max_trials: int = 256,
    seed: int = 7,
    cancel_check: CancelCheck | None = None,
    rank_cache: dict[tuple[int, tuple[int, ...]], tuple[np.ndarray, np.ndarray, int]]
    | None = None,
) -> GeneticSearchResult:
    """在 select 窗上做遗传搜索, 返回按代理适应度排好序的候选。"""
    started = time.perf_counter()
    ordered_names = tuple(sorted(str(name) for name in factor_names))
    if not ordered_names:
        raise ValueError("genetic search requires at least one factor")
    if not 1 <= max_combination_size <= MAX_COMBINATION_SIZE:
        raise ValueError(
            f"max_combination_size must be between 1 and {MAX_COMBINATION_SIZE}"
        )
    if population_size <= 0:
        raise ValueError("population_size must be positive")
    if generations <= 0:
        raise ValueError("generations must be positive")
    if max_trials <= 0:
        raise ValueError("max_trials must be positive")

    _, name_to_column, blocks = _proxy_blocks(
        panel,
        ordered_names,
        target_column=target_column,
        date_column=date_column,
        train_start=select_start,
        train_end=select_end,
    )
    max_size = min(max_combination_size, len(ordered_names))
    rng = np.random.default_rng(seed)
    trials_used = 0
    cancelled = False
    # 基因组 -> 适应度: 同一结构在一代里重复抽到时不重复计费。
    scored: dict[Genome, float] = {}

    def fitness(genome: Genome) -> float | None:
        nonlocal trials_used, cancelled
        if genome in scored:
            return scored[genome]
        if trials_used >= max_trials:
            return None
        if _cancelled(cancel_check):
            cancelled = True
            return None
        trials_used += 1
        indices, weights, directions = genome
        columns = tuple(name_to_column[ordered_names[index]] for index in indices)
        rank_ic, _ir, observations, n_dates = _proxy_rank_ic(
            blocks, columns, weights, directions, rank_cache
        )
        # 方向已在基因里, 这里取原值而不是绝对值: 方向翻错的结构就该被淘汰。
        value = rank_ic if n_dates > 0 and observations >= 3 else 0.0
        scored[genome] = value
        return value

    population = [
        _random_genome(len(ordered_names), max_size, rng)
        for _ in range(population_size)
    ]
    generations_run = 0
    for _generation in range(generations):
        if cancelled or trials_used >= max_trials:
            break
        ranked: list[tuple[float, Genome]] = []
        exhausted = False
        for genome in population:
            value = fitness(genome)
            if value is None:
                exhausted = True
                break
            ranked.append((value, genome))
        if not ranked:
            break
        generations_run += 1
        ranked.sort(key=lambda item: (-item[0], item[1][0]))
        elite = [genome for _v, genome in ranked[: max(2, population_size // 4)]]
        if exhausted:
            break
        offspring: list[Genome] = list(elite)
        while len(offspring) < population_size:
            if len(elite) > 1 and rng.random() < 0.3:
                child = _crossover(
                    elite[int(rng.integers(len(elite)))],
                    elite[int(rng.integers(len(elite)))],
                    rng,
                )
            else:
                child = _mutate(
                    elite[int(rng.integers(len(elite)))],
                    len(ordered_names), max_size, rng,
                )
            offspring.append(child)
        population = offspring

    candidates = [
        _factor_candidate(
            tuple(ordered_names[index] for index in genome[0]),
            genome[1],
            genome[2],
            value,
            0.0,
            0,
            0,
            selector="ga",
        )
        for genome, value in scored.items()
        if value > 0.0
    ]
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return GeneticSearchResult(
        candidates=tuple(_rank_candidates(candidates)),
        trials_used=trials_used,
        generations_run=generations_run,
        cancelled=cancelled,
        budget_exhausted=trials_used >= max_trials,
        elapsed_ms=round(elapsed_ms, 3),
    )
