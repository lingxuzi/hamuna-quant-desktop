"""AI 策略 QMT 链路端到端探针 — 生成 → 实跑 → 回测 → 导出 QMT 脚本。

与 ai_strategy_stability.py 的差别: 那个只验「生成 + 实盘口径实跑」, 后端自由
(auto)。这里锁定 auto_qmt (只许 QMT 可导出后端), 并把之后两步也跑通:
真实回测 + build_qmt_script 导出与 qmt_lint 自检。

方向矩阵从「当日快照」到「状态机」逐级加难, 覆盖两条后端路径:
  polars_expr  (声明式信号, filter() 只做信号 OR)
  matrix_native (多日比较 → numpy 矩阵)

用法:
  cd backend && uv run python scripts/ai_qmt_e2e.py
  cd backend && uv run python scripts/ai_qmt_e2e.py --only same_day ma_cross
  cd backend && uv run python scripts/ai_qmt_e2e.py --json /tmp/qmt_e2e.json

退出码 0 = 每个方向的生成/实跑/回测/导出四步都通过。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.api.strategy import _normalize_strategy_meta
from app.backtest.strategy import BacktestEngine, StrategyBacktestConfig, StrategyBacktestService
from app.data_providers.repository import DataStore, KlineRepository
from app.strategy.ai_generator import AIStrategyGenerator
from app.strategy.ai_verify import verify_and_repair
from app.strategy.engine import StrategyEngine
from app.strategy.prompt_builder import build_step1

START, END = date(2024, 1, 1), date(2026, 12, 5)

_BASIC_FILTER = {
    "price_min": 3, "price_max": 300,
    "amount_min": 5e7, "turnover_min": 0.5, "exclude_st": True,
    "boards": ["沪主板", "深主板", "创业板"],
}

DIRECTIONS: list[dict] = [
    {
        "key": "same_day", "level": "简单",
        "name": "均线多头排列放量",
        "description": "MA5>MA20>MA60 且量比大于1.5 的股票买入",
        "rules": (
            "1. ma5 > ma20 且 ma20 > ma60\n"
            "2. 量比 vol_ratio_5d > 1.5\n"
            "3. 收盘价跌破 ma20 卖出, 止损 -6%, 最长持有 10 个交易日"
        ),
    },
    {
        "key": "ma_cross", "level": "中等",
        "name": "5日线上穿10日线",
        "description": "MA5 上穿 MA10 买入, 下穿卖出",
        "rules": (
            "1. MA5 上穿 MA10 (金叉) 当日买入\n"
            "2. MA5 下穿 MA10 (死叉) 当日卖出\n"
            "3. 最长持有 20 个交易日, 止损 -6%"
        ),
    },
    {
        "key": "new_high_60d", "level": "中等",
        "name": "创60日新高放量",
        "description": "收盘价创60日新高且成交量放大时买入",
        "rules": (
            "1. 收盘价创过去 60 个交易日新高\n"
            "2. 当日成交量 > 过去5日均量的 1.5 倍\n"
            "3. 跌破 ma20 卖出, 止损 -6%, 最长持有 20 个交易日"
        ),
    },
    {
        "key": "limit_pullback", "level": "复杂",
        "name": "涨停后缩量回踩",
        "description": "最近5日内有涨停, 之后缩量回踩5日线",
        "rules": (
            "1. 最近 5 个交易日内至少出现一次涨停\n"
            "2. 今日收盘价距 5 日均线不超过 2%\n"
            "3. 今日成交量小于昨日成交量\n"
            "4. 止损 -5%, 最长持有 5 个交易日"
        ),
    },
    {
        "key": "state_machine", "level": "复杂",
        "name": "首次站上年线不破",
        "description": "首次收盘站上250日均线后连续3日不跌破, 且期间回调不超过5%",
        "rules": (
            "1. 计算 250 日均线作为年线\n"
            "2. 找首次收盘价站上年线的交易日\n"
            "3. 首次站上之后的连续 3 个交易日收盘价都不低于年线\n"
            "4. 这 3 日内最高收盘到最低收盘的回调不超过 5%\n"
            "5. 满足条件的第 3 日买入, 止损 -7%, 最长持有 15 个交易日"
        ),
    },
]


def _run_backtest(engine: StrategyEngine, repo, strategy_id: str) -> dict:
    config = StrategyBacktestConfig(
        strategy_id=strategy_id, symbols=None, start=START, end=END,
        max_positions=10, holding_days=10,
    )
    service = StrategyBacktestService(BacktestEngine(repo), engine)
    result = service.run(config)
    if result.error:
        return {"ok": False, "error": result.error}
    stats = result.stats or {}
    return {
        "ok": True,
        "trades": len(result.trades or []),
        "total_return": stats.get("total_return"),
        "max_drawdown": stats.get("max_drawdown"),
        "win_rate": stats.get("win_rate"),
    }


def _export_qmt(engine: StrategyEngine, data_dir: Path, strategy_id: str) -> dict:
    from app.services.qmt_export import QmtExportError, build_qmt_script

    try:
        payload, filename = build_qmt_script(
            engine=engine, data_dir=data_dir, strategy_id=strategy_id, config={},
        )
    except QmtExportError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "file": filename, "bytes": len(payload)}


async def _probe(direction: dict, repo, data_dir: Path) -> dict:
    key, strategy_id = direction["key"], f"ai_qmt_{direction['key']}"
    record: dict = {"key": key, "level": direction["level"], "name": direction["name"]}

    prompt = build_step1(
        direction["name"], direction["description"], "long", direction["rules"],
        strategy_id=strategy_id, execution_backend="auto_qmt",
        basic_filter=_BASIC_FILTER,
    )
    generator = AIStrategyGenerator(execution_backend="auto_qmt")
    # 记录每次回炉的原因: 生成链路一失败就只知道「最后那句报错」, 看不到是哪一
    # 轮、因为什么触发的。探针要把这个过程留痕, 否则修不动的失败无法复现。
    repairs: list[str] = []
    original_repair = generator.repair_code

    async def traced_repair(code: str, error: str, **kwargs) -> dict:
        repairs.append(error)
        return await original_repair(code, error, **kwargs)

    generator.repair_code = traced_repair  # type: ignore[method-assign]
    result = await generator.generate(prompt)
    record["repairs"] = repairs
    record["valid"] = bool(result.get("valid"))
    record["error"] = result.get("error")
    if not record["valid"]:
        record["code"] = result.get("code") or ""
        return record

    result = await verify_and_repair(generator, result, repo=repo)
    record["repaired"] = int(result.get("verify_rounds") or 0) > 0
    record["repair_error"] = result.get("repair_error")
    smoke = result.get("smoke") or {}
    record["smoke_ok"] = bool(smoke.get("ok"))
    record["smoke_issues"] = [
        str(i.get("message") or i.get("code") or "") for i in (smoke.get("issues") or [])
    ]

    code = _normalize_strategy_meta(result["code"], strategy_id,
                                   direction["name"], direction["description"])
    record["code"] = code
    with tempfile.TemporaryDirectory() as tmp:
        draft = Path(tmp) / "ai"
        draft.mkdir(parents=True, exist_ok=True)
        (draft / f"{strategy_id}.py").write_text(code, encoding="utf-8")
        engine = StrategyEngine(strategy_dirs=[draft], data_dir=data_dir)
        record["backend"] = engine.get(strategy_id).execution_backend
        record["backtest"] = _run_backtest(engine, repo, strategy_id)
        record["qmt"] = _export_qmt(engine, data_dir, strategy_id)
    return record


def _status(record: dict) -> str:
    if not record.get("valid"):
        return "FAIL-生成"
    if not record.get("smoke_ok"):
        return "FAIL-实跑"
    if not (record.get("backtest") or {}).get("ok"):
        return "FAIL-回测"
    if not (record.get("qmt") or {}).get("ok"):
        return "FAIL-导出"
    return "PASS"


async def main_async(args: argparse.Namespace) -> int:
    directions = DIRECTIONS
    if args.only:
        wanted = set(args.only)
        directions = [d for d in DIRECTIONS if d["key"] in wanted]
        if not directions:
            print(f"没有匹配的方向: {sorted(wanted)}", file=sys.stderr)
            return 2

    store = DataStore()
    repo = KlineRepository(store)
    data_dir = store.data_dir

    records = []
    for direction in directions:
        print(f"== {direction['key']} [{direction['level']}] ({direction['name']}) ==",
              flush=True)
        try:
            record = await _probe(direction, repo, data_dir)
        except Exception as exc:  # noqa: BLE001 — 单个方向失败不该中断整轮
            record = {"key": direction["key"], "level": direction["level"],
                      "name": direction["name"], "valid": False,
                      "error": f"{type(exc).__name__}: {exc}"}
        records.append(record)
        print(f"   {_status(record)}  backend={record.get('backend')} "
              f"repaired={record.get('repaired')}", flush=True)
        for label in ("error", "repair_error"):
            if record.get(label):
                print(f"   {label}: {record[label]}", flush=True)
        for round_no, reason in enumerate(record.get("repairs") or [], 1):
            print(f"   回炉{round_no}: {reason}", flush=True)
        for issue in record.get("smoke_issues") or []:
            print(f"   smoke: {issue}", flush=True)
        bt = record.get("backtest") or {}
        if bt:
            print("   回测: " + (bt.get("error") if not bt.get("ok") else
                                f"{bt['trades']} 笔, 收益 {bt['total_return']}, "
                                f"回撤 {bt['max_drawdown']}"), flush=True)
        qmt = record.get("qmt") or {}
        if qmt:
            print("   导出: " + (f"{qmt['file']} ({qmt['bytes']} B)"
                                if qmt.get("ok") else qmt.get("error", "")), flush=True)

    passed = sum(1 for r in records if _status(r) == "PASS")
    print(f"\n=== 汇总: {len(records)} 个方向 | 四步全通 {passed} ===")
    for r in records:
        if _status(r) != "PASS":
            reason = (r.get("error") or r.get("repair_error")
                      or "; ".join(r.get("smoke_issues") or [])
                      or (r.get("backtest") or {}).get("error")
                      or (r.get("qmt") or {}).get("error") or _status(r))
            print(f"  {_status(r)} {r['key']}: {reason}")

    if args.json:
        Path(args.json).write_text(
            json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"明细已写入 {args.json}")
    return 0 if passed == len(records) else 1


def main() -> None:
    parser = argparse.ArgumentParser(description="AI 策略 QMT 端到端探针")
    parser.add_argument("--only", nargs="*", help="只跑指定方向 key")
    parser.add_argument("--json", help="把明细写到该路径")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main_async(args)))


if __name__ == "__main__":
    main()
