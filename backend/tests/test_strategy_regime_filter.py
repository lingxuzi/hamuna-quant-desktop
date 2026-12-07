"""发布物自带 REGIME_FILTER 的端到端契约: 渲染 → 加载 → 评估 → 门禁同口径。

背景: 挖掘冠军在无过滤口径下卡回撤时, 同一结构「只在某类行情开仓」才是能上线的
那一版。判据是「门禁评的版本 == 上线后真正跑的版本」, 所以这条链上任何一环漏掉
过滤都会让证据说谎。
"""
from __future__ import annotations

import json
from pathlib import Path

import polars as pl
import pytest

from app.backtest.mining import compute_candidate_signature
from app.services.market_aware import champion_from_run
from app.services.mining_candidates import MiningCandidateService
from app.services.mining_jobs import MiningRunStore
from app.strategy.engine import StrategyEngine
from app.strategy.factor_rank_render import render_factor_rank_strategy

STRONG = {"states": ["strong", "lean_strong"]}

def _render(regime_filter=None, research_only: bool = False) -> str:
    return render_factor_rank_strategy(
        strategy_id="custom_probe",
        name="探针",
        scoring={"turnover_rate": 1.0, "rsi_14": 2.0},
        directions={"turnover_rate": "high", "rsi_14": "low"},
        research_only=research_only,
        regime_filter=regime_filter,
    )

# ── 渲染 ──

def test_render_emits_regime_filter_constant() -> None:
    source = _render(STRONG)
    assert "REGIME_FILTER = {'states': ['strong', 'lean_strong']}" in source

def test_render_omits_regime_filter_when_absent() -> None:
    assert "REGIME_FILTER" not in _render()
    assert "REGIME_FILTER" not in _render({})

def test_render_carries_min_score() -> None:
    assert "'min_score': 55.0" in _render({"min_score": 55})

# ── 加载 ──

def _write_and_load(tmp_path: Path, source: str) -> StrategyEngine:
    custom = tmp_path / "strategies" / "custom"
    custom.mkdir(parents=True)
    (custom / "probe.py").write_text(source, encoding="utf-8")
    return StrategyEngine(strategy_dirs=[custom])

def test_engine_reads_regime_filter(tmp_path: Path) -> None:
    engine = _write_and_load(tmp_path, _render(STRONG))
    assert engine.get("custom_probe").regime_filter == STRONG

def test_engine_ignores_malformed_regime_filter(tmp_path: Path) -> None:
    """结构不对的常量不该让整个策略加载失败 (fail-closed 到无过滤, 由校验层拒)。"""
    source = _render().replace(
        'MAX_HOLD_DAYS = 30',
        'MAX_HOLD_DAYS = 30\nREGIME_FILTER = {"states": "strong"}',
    )
    engine = _write_and_load(tmp_path, source)
    assert engine.get("custom_probe").regime_filter is None

# ── 挖掘侧: 签名与定义校验 ──

def _definition(regime_filter: dict | None = None) -> dict:
    definition = {
        "kind": "factor_rank",
        "factor_names": ["turnover_rate", "rsi_14"],
        "scoring": {"turnover_rate": 1.0, "rsi_14": 2.0},
        "directions": {"turnover_rate": "high", "rsi_14": "low"},
    }
    if regime_filter is not None:
        definition["regime_filter"] = regime_filter
    return definition

def test_signature_distinguishes_regime_variants() -> None:
    """全天候与「只在某类行情开仓」是结构不同的两个候选, 签名不能撞。"""
    base = compute_candidate_signature(_definition())
    strong = compute_candidate_signature(_definition(STRONG))
    assert base != strong
    assert strong == compute_candidate_signature(_definition(STRONG))

def test_validate_regime_definition_accepts_consistent_row() -> None:
    MiningCandidateService._validate_regime_definition(
        {"regime_filter": STRONG}, {"regime_state": "strong"}
    )

def test_validate_regime_definition_rejects_overall_with_filter() -> None:
    with pytest.raises(ValueError, match="must not be labelled overall"):
        MiningCandidateService._validate_regime_definition(
            {"regime_filter": STRONG}, {"regime_state": "overall"}
        )

def test_validate_regime_definition_rejects_filtered_state_without_filter() -> None:
    with pytest.raises(ValueError, match="requires a regime_filter"):
        MiningCandidateService._validate_regime_definition({}, {"regime_state": "strong"})

def test_validate_regime_definition_rejects_empty_filter() -> None:
    with pytest.raises(ValueError, match="empty"):
        MiningCandidateService._validate_regime_definition(
            {"regime_filter": {}}, {"regime_state": "strong"}
        )

# ── 回测兜底: 发布物声明即生效, 显式 config 优先 ──

def _service():
    from app.backtest.strategy import StrategyBacktestService

    return StrategyBacktestService.__new__(StrategyBacktestService)

def _strategy(regime_filter):
    from types import SimpleNamespace

    return SimpleNamespace(regime_filter=regime_filter, meta={"id": "custom_probe"})

def test_backtest_uses_published_regime_filter():
    from app.backtest.strategy import StrategyBacktestConfig

    config = StrategyBacktestConfig(
        strategy_id="custom_probe", symbols=None,
        start=__import__("datetime").date(2025, 1, 1),
        end=__import__("datetime").date(2025, 6, 30),
    )
    merged = _service()._with_strategy_regime(config, _strategy(STRONG))
    assert merged.regime_filter == STRONG
    assert config.regime_filter is None  # 原 config 不被就地改写

def test_backtest_explicit_regime_filter_wins():
    from datetime import date

    from app.backtest.strategy import StrategyBacktestConfig

    explicit = {"states": ["weak"]}
    config = StrategyBacktestConfig(
        strategy_id="custom_probe", symbols=None,
        start=date(2025, 1, 1), end=date(2025, 6, 30), regime_filter=explicit,
    )
    merged = _service()._with_strategy_regime(config, _strategy(STRONG))
    assert merged.regime_filter == explicit

# ── 实时/跟单: 无行情过滤数据时 fail-closed, 有则按 T-1 判定 ──

def _realtime_source() -> str:
    return (
        'import polars as pl\n'
        'META = {"id": "custom_probe", "name": "探针", "asset_types": ["stock"],'
        ' "timeframes": ["1d"], "scoring": {"close": 1.0}}\n'
        'EXECUTION_BACKEND = "polars_expr"\n'
        'REGIME_FILTER = {"states": ["strong", "lean_strong"]}\n'
        'def filter(df, params):\n    return pl.lit(True)\n'
    )

def _write_regime(data_dir: Path, rows: list[tuple[str, str]]) -> None:
    target = data_dir / "regime_history" / "part.parquet"
    target.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"date": [r[0] for r in rows], "state": [r[1] for r in rows],
                  "score": [60.0] * len(rows)}).write_parquet(target)

def _run(engine: StrategyEngine, as_of):
    from datetime import date as _date

    from app.strategy.engine import StrategyDataContext

    current = pl.DataFrame({
        "symbol": ["600000"], "date": [_date(2025, 3, 4)], "close": [10.0],
        "amount": [1e8], "turnover_rate": [3.0], "name": ["浦发银行"],
    })
    return engine.run("custom_probe", StrategyDataContext(
        asset_type="stock", timeframe="1d", as_of=as_of, current=current,
    ))

def test_realtime_blocks_entry_when_prior_regime_disallows(tmp_path: Path) -> None:
    from datetime import date

    custom = tmp_path / "strategies" / "custom"
    custom.mkdir(parents=True)
    (custom / "probe.py").write_text(_realtime_source(), encoding="utf-8")
    _write_regime(tmp_path, [("2025-03-03", "weak")])
    engine = StrategyEngine(strategy_dirs=[custom], data_dir=tmp_path)
    assert _run(engine, date(2025, 3, 4)).rows == []

def test_realtime_allows_entry_when_prior_regime_matches(tmp_path: Path) -> None:
    from datetime import date

    custom = tmp_path / "strategies" / "custom"
    custom.mkdir(parents=True)
    (custom / "probe.py").write_text(_realtime_source(), encoding="utf-8")
    _write_regime(tmp_path, [("2025-03-03", "strong")])
    engine = StrategyEngine(strategy_dirs=[custom], data_dir=tmp_path)
    assert [row["symbol"] for row in _run(engine, date(2025, 3, 4)).rows] == ["600000"]

def test_realtime_fails_closed_without_regime_data(tmp_path: Path) -> None:
    """引擎没配 data_dir 时不能静默按无过滤跑 —— 那会和门禁证据不一致。"""
    from datetime import date

    custom = tmp_path / "strategies" / "custom"
    custom.mkdir(parents=True)
    (custom / "probe.py").write_text(_realtime_source(), encoding="utf-8")
    engine = StrategyEngine(strategy_dirs=[custom])
    with pytest.raises(ValueError, match="REGIME_FILTER"):
        _run(engine, date(2025, 3, 4))

# ── 选冠军: 优先过门禁的行情过滤版本 ──

def _write_candidates(store: MiningRunStore, rows: list[dict]) -> None:
    store.create(
        {
            "factor_names": ["turnover_rate", "rsi_14"],
            "strategy_ids": [],
            "asset_type": "stock",
            "start": "2025-01-01",
            "end": "2026-01-09",
            "budget_profile": "exploratory",
            "commission_pct": 0.0002,
            "stamp_tax_pct": 0.0005,
            "slippage_bps": 5.0,
        },
        {"generation": "test"},
        run_id="run-regime",
    )
    frame_rows: dict[str, list] = {
        "signature": [],
        "name": [],
        "kind": [],
        "factor_names_json": [],
        "strategy_id": [],
        "definition_json": [],
        "regime_state": [],
        "score": [],
        "oos_return": [],
        "oos_sharpe": [],
        "oos_max_drawdown": [],
        "oos_positive_fold_ratio": [],
        "oos_n_trades": [],
        "confidence": [],
        "valid_folds": [],
        "skipped_folds": [],
        "promoted_candidate_id": [],
        "published_strategy_id": [],
    }
    for row in rows:
        definition = _definition(row.pop("regime_filter", None))
        frame_rows["signature"].append(compute_candidate_signature(definition))
        frame_rows["name"].append(row["name"])
        frame_rows["kind"].append("factor_combination")
        frame_rows["factor_names_json"].append(json.dumps(definition["factor_names"]))
        frame_rows["strategy_id"].append(None)
        frame_rows["definition_json"].append(json.dumps(definition, sort_keys=True))
        frame_rows["regime_state"].append(row["regime_state"])
        for key in (
            "score", "oos_return", "oos_sharpe", "oos_max_drawdown",
            "oos_positive_fold_ratio", "oos_n_trades", "confidence",
            "valid_folds", "skipped_folds",
        ):
            frame_rows[key].append(row.get(key))
        frame_rows["promoted_candidate_id"].append(None)
        frame_rows["published_strategy_id"].append(None)
    pl.DataFrame(frame_rows, schema_overrides={
        "strategy_id": pl.String,
        "promoted_candidate_id": pl.String,
        "published_strategy_id": pl.String,
    }).write_parquet(store.artifact_path("run-regime", "candidates"))
    store.register_artifact("run-regime", "candidates")

def test_champion_prefers_gate_passing_regime_variant(tmp_path: Path) -> None:
    """全天候版本分更高但卡回撤; 冠军应取同结构里过门禁的 strong 版本。"""
    store = MiningRunStore(tmp_path)
    common = {
        "oos_return": -0.05, "oos_sharpe": 1.27,
        "oos_positive_fold_ratio": 0.8, "oos_n_trades": 357,
        "confidence": "standard", "valid_folds": 5, "skipped_folds": 0,
    }
    _write_candidates(store, [
        {
            "name": "全天候", "regime_state": "overall", "score": 0.92,
            "oos_max_drawdown": -0.2815, **common,
        },
        {
            "name": "仅 strong", "regime_state": "strong", "score": 0.81,
            "regime_filter": STRONG, "oos_max_drawdown": -0.19,
            "oos_sharpe": 1.92, "oos_positive_fold_ratio": 1.0,
            "oos_n_trades": 243, "confidence": "standard",
            "valid_folds": 5, "skipped_folds": 0, "oos_return": 0.07,
        },
    ])

    champion = champion_from_run(store, "run-regime")
    assert champion["name"] == "仅 strong"
    assert champion["observation_only"] is False
    assert champion["regime_filter"] == STRONG

def test_champion_falls_back_when_no_variant_passes(tmp_path: Path) -> None:
    store = MiningRunStore(tmp_path)
    _write_candidates(store, [{
        "name": "全天候", "regime_state": "overall", "score": 0.92,
        "oos_max_drawdown": -0.2815, "oos_sharpe": 1.27,
        "oos_positive_fold_ratio": 0.8, "oos_n_trades": 357,
        "confidence": "standard", "valid_folds": 5, "skipped_folds": 0,
        "oos_return": -0.05,
    }])
    champion = champion_from_run(store, "run-regime")
    assert champion["observation_only"] is True
    assert champion["regime_filter"] is None

# ── 挖掘工件: 冠军补 strong/range/weak 三档样本外证据 ──

def test_regime_variants_write_filtered_candidate_rows(monkeypatch) -> None:
    from datetime import date

    from app.backtest import mining_runtime as rt
    from app.backtest.mining import CandidateEvaluation, MiningCandidate

    panel = pl.DataFrame({
        "symbol": ["600000", "600000"],
        "date": [date(2024, 1, 16), date(2024, 1, 17)],
        "close": [10.0, 11.0],
    })
    champion = MiningCandidate(
        candidate_id="sig-champion",
        kind="factor_rank",
        factor_names=("turnover_rate", "rsi_14"),
        weights=(1.0, 2.0),
        directions=(1, -1),
    )
    fake_outer = type("Outer", (), {
        "train_start": "2023-12-01", "train_end": "2024-01-15",
        "test_start": "2024-01-16", "test_end": "2024-01-17",
        "test_labels": ("2024-01-16", "2024-01-17"),
    })()

    definitions: list[dict] = []

    class FakeEvaluator:
        data_dir = "/nonexistent"
        def evaluate_test(self, test, definition, **kwargs):
            definitions.append(definition)
            return CandidateEvaluation(
                score=1.0,
                metrics={"total_return": 0.1, "sharpe": 1.5,
                         "max_drawdown": -0.1, "n_trades": 80},
            )

    monkeypatch.setattr(rt, "_regime_date_count", lambda *a, **k: 2)
    fold_rows, candidate_rows = rt._champion_regime_variants(
        panel,
        type("Req", (), {"profile": "balanced"})(),
        [champion],
        [{"candidate_signature": "sig-champion", "fold": 0, "skipped": False}],
        {0: fake_outer},
        FakeEvaluator(),
        None,
    )

    assert [row["regime_state"] for row in candidate_rows] == ["strong", "range", "weak"]
    # 每档的评估定义都带过滤, 且不计入全天候候选的签名
    assert [d["regime_filter"]["states"] for d in definitions] == [
        ["strong", "lean_strong"], ["range"], ["lean_weak", "weak"],
    ]
    assert {
        json.loads(row["definition_json"])["regime_filter"]["states"][0]
        for row in candidate_rows
    } == {"strong", "range", "lean_weak"}
    assert {row["evaluation_kind"] for row in fold_rows} == {"regime"}
    assert all(row["signature"] != "sig-champion" for row in candidate_rows)
    # 变体的逐折证据必须挂在自己的签名上, 否则读取侧按 signature 关联会投影出空 folds
    assert {row["candidate_signature"] for row in fold_rows} == {
        row["signature"] for row in candidate_rows
    }
