"""财务 fetcher: 扶摇财务三表 + 指标 → data/financials/<table>/part.parquet。

列口径与 backend ``financial_sync.FINANCIAL_TABLES`` 完全一致:
  symbol / period_end / announce_date / <canonical 指标列>,
客户端 center provider 的 ``get_financials`` 读回后可直接喂给财务页与回测。

★ 为什么在中心抓而不是客户端抓: 每只股票 4 张表 × 全市场 = 上万次请求,
  每台客户端各抓一遍会撞上游限频。中心抓一次, 其余客户端拉增量。

★ shares 表扶摇无接口 → 恒不产出。客户端保留存量即可, 缺失不报错。

★ 增量策略: 每轮只拉最新 1 期 (latest_only)。季报频率, 每日重抓最新期
  就能覆盖新披露; 历史各期靠 merge 写在 part.parquet 里累积。
"""

from __future__ import annotations

import logging
import time

import polars as pl

from ingest import fuyao, progress
from ingest.store import atomic_write_parquet

logger = logging.getLogger(__name__)

THROTTLE_S = 0.12  # 单标的请求节流 (实测 200+ 连发未触发 4001 限频)

# 财务报表类型 → 扶摇 client 的 stmt key
_STATEMENTS = ("income", "balance_sheet", "cash_flow")

# 扶摇原始字段 → 项目 canonical 列名 (与 backend provider 映射逐字一致)。
_INCOME_FIELD_MAP = {
    "operating_income": "revenue",
    "operating_costs": "operating_cost",
    "sales_fee": "selling_expense",
    "manage_fee": "admin_expense",
    "research_and_development_expenses": "rd_expense",
    "operating_profit": "operating_profit",
    "interest_expenses": "financial_expense",
    "profit_total": "total_profit",
    "income_tax_expense": "income_tax",
    "net_profit": "net_income",
    "parent_holder_net_profit": "net_income_attributable",
    "basic_eps": "basic_eps",
}
_BALANCE_FIELD_MAP = {
    "assets_total": "total_assets",
    "total_current_assets": "total_current_assets",
    "non_current_nets_total": "total_non_current_assets",
    "cash": "cash_and_equivalents",
    "accounts_receivable": "accounts_receivable",
    "total_debt": "total_liabilities",
    "holder_equity_total": "total_equity",
}
_CASHFLOW_FIELD_MAP = {
    "act_cash_flow_net": "net_operating_cash_flow",
    "invest_cash_flow_net": "net_investing_cash_flow",
    "financing_cash_flow_net": "net_financing_cash_flow",
    "pay_fixed_assets_etc_cash": "capex",
    "cash_equivalents_net_addition": "net_cash_change",
}
_METRICS_FIELD_MAP = {
    "index_weighted_avg_roe": "roe",
    "total_assets_net_ratio": "roa",
    "sale_gross_margin": "gross_margin",
    "sale_net_interest_ratio": "net_margin",
    "assets_debt_ratio": "debt_to_asset_ratio",
    "calculate_operating_income_yoy_growth_ratio": "revenue_yoy",
    "calculate_parent_holder_net_profit_yoy_growth_ratio": "net_income_yoy",
    "operating_cash_flow_net_divide_income": "operating_cash_to_revenue",
    "inventory_turnover_ratio": "inventory_turnover",
}

_FIELD_MAPS = {
    "income": _INCOME_FIELD_MAP,
    "balance_sheet": _BALANCE_FIELD_MAP,
    "cash_flow": _CASHFLOW_FIELD_MAP,
}

def _latest_statements(
    client: fuyao.FuyaoClient, stmt: str, symbols: list[str],
) -> pl.DataFrame:
    """拉取全市场最近 1 期报表, 映射为 canonical 列。"""
    field_map = _FIELD_MAPS[stmt]
    rows_out: list[dict] = []
    for i, sym in enumerate(symbols):
        if i:
            time.sleep(THROTTLE_S)
        try:
            rows = client.financial_statements(stmt, sym, limit=1)
        except fuyao.FuyaoError as e:
            logger.warning("扶摇财务 %s %s 失败: %s", stmt, sym, e)
            continue
        for r in rows:
            row: dict = {
                "symbol": sym,
                "period_end": fuyao.iso_of_ms(r.get("period_end_ms")),
                "announce_date": fuyao.iso_of_ms(r.get("report_date_ms")),
            }
            for src, dst in field_map.items():
                row[dst] = fuyao.to_float(r.get(src))
            # 扶摇独有字段以原名透传 (canonical 之外的增量信息)
            for src, value in r.items():
                if src not in field_map and src not in row and isinstance(value, (int, float)):
                    row[src] = value
            rows_out.append(row)
    # infer_schema_length=None: 稀疏列前 100 行可能全空, 默认采样式会推断成
    # Null 列导致后续 append 失败 (backend 同修)。
    return pl.DataFrame(rows_out, infer_schema_length=None) if rows_out else pl.DataFrame()

def _latest_metrics(client: fuyao.FuyaoClient, symbols: list[str]) -> pl.DataFrame:
    """指标表: 先用利润表 limit=1 反查最新披露期, 再拉该期指标。

    bps 由估值快照 pb_mrq 反推 (扶摇无直接 bps 接口)。
    """
    latest: dict[str, dict] = {}
    for i, sym in enumerate(symbols):
        if i:
            time.sleep(THROTTLE_S)
        try:
            rows = client.financial_statements("income", sym, limit=1)
        except fuyao.FuyaoError as e:
            logger.warning("扶摇财务 income %s 失败: %s", sym, e)
            continue
        if rows:
            latest[sym] = rows[0]
    if not latest:
        return pl.DataFrame()

    bps_by_sym = _derive_bps(client, sorted(latest))
    rows_out: list[dict] = []
    for sym, r in latest.items():
        quarter = _report_quarter(r.get("fiscal_period"))
        report = f"{r.get('fiscal_year')}-{quarter}" if quarter else None
        row: dict = {
            "symbol": sym,
            "period_end": fuyao.iso_of_ms(r.get("period_end_ms")),
            "announce_date": fuyao.iso_of_ms(r.get("report_date_ms")),
            "eps_basic": fuyao.to_float(r.get("basic_eps")),
            "bps": bps_by_sym.get(sym),
        }
        if report:
            try:
                abilities = client.financial_indicators(sym, report)
            except fuyao.FuyaoError as e:
                logger.warning("扶摇指标 %s %s 失败: %s", sym, report, e)
                abilities = []
            for ability in abilities:
                for ind in ability.get("indicators") or []:
                    index_id = ind.get("index_id")
                    if not index_id:
                        continue
                    value = fuyao.to_float(ind.get("value"))
                    if value is not None:
                        row[_METRICS_FIELD_MAP.get(index_id, index_id)] = value
        rows_out.append(row)
    return pl.DataFrame(rows_out, infer_schema_length=None) if rows_out else pl.DataFrame()

def _report_quarter(fiscal_period) -> int | None:
    """fiscal_period(Q1..Q4/FY) → 季号 N(1..4)。"""
    if not fiscal_period:
        return None
    text = str(fiscal_period).strip().upper()
    if text == "FY":
        return 4
    try:
        return int(text.lstrip("Q"))
    except ValueError:
        return None

_VALUATION_BATCH = 100

def _derive_bps(client: fuyao.FuyaoClient, symbols: list[str]) -> dict[str, float]:
    """bps = 最新价 / pb_mrq。两种快照同源同刻, 接口失败只影响 bps 列, 不致命。"""
    pb: dict[str, float] = {}
    price: dict[str, float] = {}
    for i in range(0, len(symbols), _VALUATION_BATCH):
        if i:
            time.sleep(THROTTLE_S)
        batch = symbols[i : i + _VALUATION_BATCH]
        for fetch, store in ((client.valuations_snapshot, pb), (client.price_snapshot_batch, price)):
            time.sleep(THROTTLE_S)
            try:
                for r in fetch(batch):
                    code = r.get("thscode")
                    value = fuyao.to_float(r.get("pb_mrq" if store is pb else "last_price"))
                    if code and value is not None and value != 0:
                        store[code] = value
            except fuyao.FuyaoError as e:
                logger.warning("扶摇 bps 推导快照失败(%d 只): %s", len(batch), e)
    return {
        sym: price[sym] / pb[sym]
        for sym in symbols
        if sym in pb and pb[sym] and sym in price
    }

def _merge_write(data_dir, table: str, df: pl.DataFrame) -> int:
    """按 (symbol, period_end) 逐列取公告日最新的非空值, 合并进 part.parquet。

    与 backend ``_merge_report_history`` 同义: 新行有值覆盖, 缺列由旧行补齐,
    多源共存。分区不可变, 合并不会引入过期数据。
    """
    if df.is_empty():
        return 0
    out = data_dir / "financials" / table / "part.parquet"
    if out.exists():
        try:
            existing = pl.read_parquet(out)
        except Exception as e:  # noqa: BLE001
            logger.warning("读取 %s 失败, 覆盖写: %s", out, e)
            existing = None
        if existing is not None and not existing.is_empty():
            merged = pl.concat([existing, df], how="diagonal_relaxed")
            merged = _merge_report_rows(merged)
        else:
            merged = df
    else:
        merged = df
    atomic_write_parquet(merged, out)
    return merged.height

def _merge_report_rows(merged: pl.DataFrame) -> pl.DataFrame:
    """按 (symbol, period_end) 合并: 每列取 announce_date 最新的非空值。"""
    if not {"symbol", "period_end"} <= set(merged.columns):
        return merged
    merged = merged.filter(
        pl.col("symbol").is_not_null() & pl.col("period_end").is_not_null()
    )
    sort_keys = ["symbol", "period_end"] + (
        ["announce_date"] if "announce_date" in merged.columns else []
    )
    # 公告日为空排最前: 排最后会让「公告日未知」的旧行在逐列 last() 时胜出。
    merged = merged.sort(sort_keys, nulls_last=False)
    value_cols = [c for c in merged.columns if c not in ("symbol", "period_end")]
    return merged.group_by(["symbol", "period_end"], maintain_order=True).agg(
        pl.col(c).drop_nulls().last().alias(c) for c in value_cols
    )

def sync_financials(fuyao_client: fuyao.FuyaoClient, data_dir, symbols: list[str]) -> dict:
    """全量财务同步一轮 (latest_only)。返回 {table: rows_written}。"""
    out: dict[str, int] = {}
    stats: dict[str, int] = {}
    progress.plan(len(_STATEMENTS) + 1)
    for stmt in _STATEMENTS:
        progress.step(f"财务 {stmt} ({len(symbols)} 只)")
        df = _latest_statements(fuyao_client, stmt, symbols)
        stats[stmt] = _merge_write(data_dir, stmt, df)
    progress.step(f"财务指标 ({len(symbols)} 只)")
    metrics = _latest_metrics(fuyao_client, symbols)
    stats["metrics"] = _merge_write(data_dir, "metrics", metrics)
    # shares 扶摇无接口, 不写 (客户端保留存量)
    out.update(stats)
    return out