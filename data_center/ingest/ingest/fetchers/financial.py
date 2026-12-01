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

# 扶摇「当日配额用尽」信封码。撞上它后续请求都会被拒, 继续跑毫无意义 ——
# 中止本轮并报告, 由调用方次日重置后再续 (``skip_done`` 断点避免重拉已完成的票)。
_QUOTA_CODE = 4001


def _is_quota(err: fuyao.FuyaoError) -> bool:
    return getattr(err, "code", None) == _QUOTA_CODE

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
    """拉取全市场最近 1 期报表 (日常增量路径), 映射为 canonical 列。"""
    return _statements(client, stmt, symbols, limit=1)

def _statements(
    client: fuyao.FuyaoClient, stmt: str, symbols: list[str], *, limit: int,
) -> pl.DataFrame:
    """拉取报表并映射为 canonical 列。limit 期/只 (扶摇硬钳 20)。"""
    field_map = _FIELD_MAPS[stmt]
    rows_out: list[dict] = []
    for i, sym in enumerate(symbols):
        if i:
            time.sleep(THROTTLE_S)
        try:
            rows = client.financial_statements(stmt, sym, limit=limit)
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

def _statements_stats(
    client: fuyao.FuyaoClient, stmt: str, symbols: list[str], *, limit: int,
) -> tuple[pl.DataFrame, dict]:
    """同 ``_statements`` 但返回 (df, stats) 并撞配额即止 (供历史回补汇报用)。

    三表单次调用即拿多期, 故配额中止以「票」为粒度; 已拿到的行照常返回落盘。
    """
    field_map = _FIELD_MAPS[stmt]
    stats = {"ok": 0, "quota": 0, "failed": 0}
    rows_out: list[dict] = []
    for i, sym in enumerate(symbols):
        if i:
            time.sleep(THROTTLE_S)
        try:
            rows = client.financial_statements(stmt, sym, limit=limit)
        except fuyao.FuyaoError as e:
            if _is_quota(e):
                stats["quota"] += 1
                logger.warning("扶摇历史 %s %s 起配额用尽, 中止本表 (已补 %d 只)",
                               stmt, sym, stats["ok"])
                break
            stats["failed"] += 1
            logger.warning("扶摇财务 %s %s 失败: %s", stmt, sym, e)
            continue
        stats["ok"] += 1
        for r in rows:
            row: dict = {
                "symbol": sym,
                "period_end": fuyao.iso_of_ms(r.get("period_end_ms")),
                "announce_date": fuyao.iso_of_ms(r.get("report_date_ms")),
            }
            for src, dst in field_map.items():
                row[dst] = fuyao.to_float(r.get(src))
            for src, value in r.items():
                if src not in field_map and src not in row and isinstance(value, (int, float)):
                    row[src] = value
            rows_out.append(row)
    df = pl.DataFrame(rows_out, infer_schema_length=None) if rows_out else pl.DataFrame()
    return df, stats

def _latest_metrics(client: fuyao.FuyaoClient, symbols: list[str]) -> pl.DataFrame:
    """日常增量: 每只票最新 1 期指标 (bps 仅最新期有效)。"""
    return _metrics(client, symbols, limit=1)[0]

def _metrics(
    client: fuyao.FuyaoClient, symbols: list[str], *, limit: int,
    skip_done: set[str] | None = None,
) -> tuple[pl.DataFrame, dict]:
    """指标表: 每只票拉 limit 期利润表, 逐期调 indicators 映射成指标行。

    节流按票 (每票一次 sleep, 票内连发 1 income + limit indicators)。扶摇实测
    200+ 连发不限频, 故票内连发安全; limit=1 时 cadence 与旧版逐字一致。

    bps 只填每只票**最新期**: 估值快照 pb_mrq 是点时值, 反推来的 bps 只对该
    最新期成立。历史期 bps 留空 —— 扶摇指标接口无 bps、三表无归母权益,
    total_equity/total_shares 含少数股东 (实测偏 ~3%), 反推是伪造, 不如不填。
    eps_basic 来自利润表行本身的 basic_eps, 各期皆有。

    ``skip_done`` 中的 symbol 视为已补满、直接跳过 (断点续补用, 不重复烧配额)。
    撞 ``_QUOTA_CODE`` 立即中止并返回已累积行 —— 配额耗尽后继续只会全被拒。

    返回 ``(df, stats)``; stats 记 ok/quota/failed/skipped 四计数。``_derive_bps``
    只对未跳过的票查快照 (浪费配额)。
    """
    skip_done = skip_done or set()
    stats = {"ok": 0, "quota": 0, "failed": 0, "skipped": 0}
    todo = [s for s in symbols if s not in skip_done]
    stats["skipped"] = len(symbols) - len(todo)
    if not todo:
        return pl.DataFrame(), stats
    bps_by_sym = _derive_bps(client, todo)
    rows_out: list[dict] = []
    for i, sym in enumerate(todo):
        if i:
            time.sleep(THROTTLE_S)
        try:
            stmt_rows = client.financial_statements("income", sym, limit=limit)
        except fuyao.FuyaoError as e:
            if _is_quota(e):
                stats["quota"] += 1
                logger.warning("扶摇指标 %s 起配额用尽, 中止本轮 (已补 %d 只/%d)", sym,
                               stats["ok"], len(todo))
                break
            stats["failed"] += 1
            logger.warning("扶摇财务 income %s 失败: %s", sym, e)
            continue
        if not stmt_rows:
            stats["failed"] += 1
            continue
        latest_pe = fuyao.iso_of_ms(stmt_rows[0].get("period_end_ms"))
        for r in stmt_rows:
            period_end = fuyao.iso_of_ms(r.get("period_end_ms"))
            quarter = _report_quarter(r.get("fiscal_period"))
            report = f"{r.get('fiscal_year')}-{quarter}" if quarter else None
            row: dict = {
                "symbol": sym,
                "period_end": period_end,
                "announce_date": fuyao.iso_of_ms(r.get("report_date_ms")),
                "eps_basic": fuyao.to_float(r.get("basic_eps")),
                "bps": bps_by_sym.get(sym) if period_end == latest_pe else None,
            }
            if report:
                try:
                    abilities = client.financial_indicators(sym, report)
                except fuyao.FuyaoError as e:
                    if _is_quota(e):
                        # 中途撞配额: 收下已拿到的期, 停止本票与后续。
                        logger.warning("扶摇指标 %s %s 配额用尽, 中止本轮", sym, report)
                        row["_quota_cut"] = True
                        rows_out.append(row)
                        stats["quota"] += 1
                        return (
                            pl.DataFrame(rows_out, infer_schema_length=None).drop("_quota_cut"),
                            stats,
                        )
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
        stats["ok"] += 1
    return pl.DataFrame(rows_out, infer_schema_length=None) if rows_out else pl.DataFrame(), stats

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
    existing = None
    if out.exists():
        try:
            existing = pl.read_parquet(out)
        except Exception as e:  # noqa: BLE001
            logger.warning("读取 %s 失败, 覆盖写: %s", out, e)
            existing = None
    # 无论新增还是合并都过一遍 _merge_report_rows: 统一去重 + 排序, 保证
    # 相同内容幂等 (首写与二次写产出逐字一致, .equals 才能命中跳过 mtime)。
    frames = [f for f in (existing, df) if f is not None and not f.is_empty()]
    merged = _merge_report_rows(pl.concat(frames, how="diagonal_relaxed"))
    # 内容未变不动 mtime: 中心按 mtime 判重读, 每日重抓同一批期不该触发
    # watcher 全量重建 + 前端 query 失效 (与 store.upsert_partition 同款)。
    if existing is not None and not existing.is_empty() and existing.equals(merged):
        return merged.height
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

# 历史回补天花板: 扶摇 financial_statements limit 硬钳 20 期 (~5 年季报), 无翻页。
_HISTORY_PERIODS = 20


def _filled_symbols(data_dir, table: str, *, min_periods: int) -> set[str]:
    """metrics 表里已至少有 min_periods 期的 symbol (断点续补: 跳过这些票)。

    只看当前 part.parquet 的期数, 不查上游, 零配额成本。
    """
    path = data_dir / "financials" / table / "part.parquet"
    if not path.exists():
        return set()
    try:
        df = pl.read_parquet(path, columns=["symbol", "period_end"])
    except Exception as e:  # noqa: BLE001
        logger.warning("读取 %s 失败, 不跳过任何票: %s", path, e)
        return set()
    if df.is_empty():
        return set()
    counts = df.group_by("symbol").agg(pl.col("period_end").n_unique().alias("n"))
    return set(counts.filter(pl.col("n") >= min_periods)["symbol"].to_list())


def sync_financials_history(
    fuyao_client: fuyao.FuyaoClient, data_dir, symbols: list[str],
    periods: int = _HISTORY_PERIODS, *, resume: bool = True,
) -> dict:
    """一次性历史回补: 三表 + 指标各拉到扶摇上限 (~20 期/~5 年)。

    ★ 只手动一次性跑 (``--once financial_history``), 不进日常日程 —— 指标按历史
      各期逐期调 indicators, 全市场约 11 万次请求 (~3.7h), 塞进 16:45 单线程 cron
      会卡死调度循环并饿死后续任务。日常 ``sync_financials`` 仍只拉最新期。

    三表拉 ``limit=periods`` 与 ``limit=1`` 请求数相同 (一次调用返回多期), 零额外成本。
    ``_merge_write`` 幂等去重 + 内容未变不刷 mtime, 重复跑安全。

    ★ 配额是 ``daily_limited``: 一轮跑不完很正常, 会中途撞 4001。故:
      - 返回 ``{"rows": {table: rows}, "summary": {table: {ok/failed/quota/...}}}``,
        不再用「退码 0」冒充成功 —— 撞配额本轮提前结束但结果如实汇报;
      - ``resume`` 时 metrics 跳过已满 ``periods`` 期的票, 次日续补只跑缺口,
        不重复烧配额 (三表一次拿多期, 重拉代价低, 不跳过)。
      - 某表本轮全空 (整表撞配额) 不写盘, 保持原分区不被空帧覆盖。
    """
    out: dict[str, int] = {}
    summary: dict[str, dict] = {}
    progress.plan(len(_STATEMENTS) + 1)

    for stmt in _STATEMENTS:
        progress.step(f"财务历史 {stmt} ({len(symbols)} 只 ×{periods} 期)")
        df, st = _statements_stats(fuyao_client, stmt, symbols, limit=periods)
        out[stmt] = _merge_write(data_dir, stmt, df)
        summary[stmt] = st

    skip = _filled_symbols(data_dir, "metrics", min_periods=periods) if resume else set()
    progress.step(
        f"财务历史指标 ({len(symbols)} 只 ×{periods} 期, 已满跳过 {len(skip)})")
    metrics, m_st = _metrics(fuyao_client, symbols, limit=periods, skip_done=skip)
    out["metrics"] = _merge_write(data_dir, "metrics", metrics)
    summary["metrics"] = m_st

    for table, st in summary.items():
        logger.info("财务历史汇总 %s: ok=%d failed=%d quota=%d skipped=%d%s",
                    table, st["ok"], st["failed"], st["quota"], st.get("skipped", 0),
                    "  ⚠ 配额用尽, 待次日续补" if st["quota"] else "")
    return {"rows": out, "summary": summary}