"""财务因子: 基于本地财务快照的点时 (point-in-time) 无未来函数接入。

数据契约:
- 输入为 data/financials/metrics/part.parquet, 每行一份报告期指标;
- ``announce_date`` 是公告日。因子只在 **严格晚于公告日的交易日** 才有值
  (公告多在盘后发布, 保守取 T+1 生效), 此前保持 null;
- 财报历史按 (symbol, period_end) 累积 (见 services/financial_sync.py),
  同一期以最新公告为准;
- metrics 历史期覆盖不全时, 用 income / balance_sheet / cash_flow 三大报表
  按当期口径重算历史指标兜底 (metrics 非空值优先); 估值 TTM 每股序列同样
  由报表 + 历史总股本现算, 覆盖完整历史区间而非最新一期;
- 上游历史行的 announce_date 会被写成下一年同期公告日, 读取时按披露滞后
  还原真实公告日 (见 _apply_effective_announce_dates);
- 无财务数据的标的/日期一律为 null, 绝不填 0 (填 0 会污染截面排名,
  例如资产负债率 0 会被当成最优杠杆)。下游 IC/分层/评分对 null 自动剔除。

性能:
- 财务表约数千行, join_asof 按 symbol 分组回填, 对百万行面板的代价是
  毫秒级; 矩阵路径每个因子只物化一张 float32 TxN 矩阵 (T~900, N~5500
  约 20MB), 且仅在策略/挖掘请求该因子时才构建。
"""
from __future__ import annotations

import logging
from pathlib import Path
from types import MappingProxyType
from typing import Any

import numpy as np
import polars as pl

logger = logging.getLogger(__name__)

# 财务因子名 -> (metrics 表列名, 是否需要除以收盘价)
# pb_latest 单列声明为 bps 倒数口径: 因子值 = close / bps。
FUNDAMENTAL_FACTORS: dict[str, dict[str, Any]] = {
    "pb_latest": {"column": "bps", "price_ratio": True},
    "roe_latest": {"column": "roe", "price_ratio": False},
    "gross_margin_latest": {"column": "gross_margin", "price_ratio": False},
    "net_margin_latest": {"column": "net_margin", "price_ratio": False},
    "revenue_yoy_latest": {"column": "revenue_yoy", "price_ratio": False},
    "net_income_yoy_latest": {"column": "net_income_yoy", "price_ratio": False},
    "debt_ratio_latest": {"column": "debt_to_asset_ratio", "price_ratio": False},
    # 质量/杠杆/经营效率: metrics 表原始列, 单位为百分数 (turnover 类除外)
    "roa_latest": {"column": "roa", "price_ratio": False},
    "current_ratio_latest": {"column": "current_ratio", "price_ratio": False},
    "quick_ratio_latest": {"column": "quick_ratio", "price_ratio": False},
    "cash_ratio_latest": {"column": "cash_ratio", "price_ratio": False},
    "cash_content_latest": {"column": "net_profit_cash_content", "price_ratio": False},
    "ocf_to_revenue_latest": {"column": "operating_cash_to_revenue", "price_ratio": False},
    "asset_turnover_latest": {"column": "total_assets_turnover_ratio", "price_ratio": False},
    "assets_growth_latest": {"column": "total_assets_growth_ratio", "price_ratio": False},
    "operating_profit_yoy_latest": {
        "column": "calculate_operating_profit_yoy_growth_ratio", "price_ratio": False,
    },
    "lt_debt_to_equity_latest": {"column": "long_term_debt_equity_ratio", "price_ratio": False},
    # 估值: 由 income/cash_flow/shares 现算的每股 TTM 值, 再除不复权收盘价
    # (pe = 收盘价 / 每股收益TTM; ps / pcf 同理, 亏损或负值一律为空)
    "pe_ttm_latest": {"column": "eps_ttm", "price_ratio": True},
    "ps_ttm_latest": {"column": "revenue_ps_ttm", "price_ratio": True},
    "pcf_ttm_latest": {"column": "ocf_ps_ttm", "price_ratio": True},
}

# 由 income / cash_flow / shares 现算的派生列 (metrics 表里没有)
_DERIVED_COLUMNS = ("eps_ttm", "revenue_ps_ttm", "ocf_ps_ttm")

FUNDAMENTAL_FACTOR_NAMES = frozenset(FUNDAMENTAL_FACTORS)

_PRICE_RATIO_FACTORS = frozenset(
    name for name, spec in FUNDAMENTAL_FACTORS.items() if spec["price_ratio"]
)


def requires_raw_close(names: Any) -> bool:
    """所请求财务因子中是否有「价格 ÷ 财务量」类 (pb_latest), 需要未复权价。

    调用方据此把 raw_close 加进面板/矩阵的加载列; 不加载就回退到复权 close,
    PB 会被系统性低估 (见下方 attach / build 两处注释)。
    """
    return any(str(name) in _PRICE_RATIO_FACTORS for name in names)


def _read_table(data_dir: Path, table: str) -> pl.DataFrame | None:
    path = data_dir / "financials" / table / "part.parquet"
    if not path.exists():
        return None
    try:
        return pl.read_parquet(path)
    except Exception as exc:
        logger.warning("读取财务表 %s 失败: %s", table, exc)
        return None


def _date_expr(column: str) -> pl.Expr:
    return pl.col(column).cast(pl.Utf8).str.slice(0, 10).str.to_date(strict=False)


# 上游历史行的 announce_date 会被写成下一年同期的公告日 (fuyao report_date_ms
# 在次年同期作为比较期出现时刷新), 正常披露滞后 0~180 天; 超出区间视为错位。
_ANNOUNCE_ROLLOVER_LAG_DAYS = 180

# 可由三大报表重算的历史指标 (与 metrics 表列名、单位一致)。
# 不可历史还原的列: bps (归母净资产口径与报表 total_equity 差少数股东权益,
# 反推误差可达 2 倍)、current_ratio / quick_ratio / cash_ratio (缺流动负债
# 与存货明细)、long_term_debt_equity_ratio (缺非流动负债明细)。
_STATEMENT_METRIC_COLUMNS = (
    "gross_margin",
    "net_margin",
    "roe",
    "roa",
    "debt_to_asset_ratio",
    "revenue_yoy",
    "net_income_yoy",
    "calculate_operating_profit_yoy_growth_ratio",
    "net_profit_cash_content",
    "operating_cash_to_revenue",
    "total_assets_turnover_ratio",
    "total_assets_growth_ratio",
)


def _ratio_expr(numerator: pl.Expr, denominator: pl.Expr, scale: float = 1.0) -> pl.Expr:
    return (
        pl.when(
            numerator.is_not_null()
            & denominator.is_not_null()
            & (denominator != 0)
        )
        .then(numerator / denominator * scale)
        .otherwise(pl.lit(None, dtype=pl.Float64))
    )


def _apply_effective_announce_dates(frame: pl.DataFrame) -> pl.DataFrame:
    """修正历史报告期 announce_date 被写成下一年同期公告日的错位。

    frame 需含 symbol / _pe (报告期 Date) / _announce (原始公告日 Date)。
    正常披露滞后 0~180 天, 超出视为错位: 优先用「上一年同期行的原始公告日」
    还原原始披露日 (该行的公告日即本期真实披露日), 缺失时退到法定披露截止日
    (一季报 4-30, 中报 8-31, 三季报 10-31, 年报次年 4-30), 且不早于报告期。
    """
    if frame.is_empty() or not {"symbol", "_pe", "_announce"} <= set(frame.columns):
        return frame
    base = frame.with_row_index("_row_id").with_columns(
        pl.col("_pe").dt.year().alias("_year"),
        pl.col("_pe").dt.month().alias("_month"),
        (pl.col("_announce") - pl.col("_pe")).dt.total_days().alias("_lag"),
    )
    prior = (
        base.select(
            "symbol",
            pl.col("_pe").dt.offset_by("1y").alias("_pe"),
            pl.col("_announce").alias("_prior_announce"),
        )
        .filter(pl.col("_pe").is_not_null())
        .unique(subset=["symbol", "_pe"], keep="last")
    )
    base = base.join(prior, on=["symbol", "_pe"], how="left")
    deadline = (
        pl.when(pl.col("_month") == 3).then(pl.date(pl.col("_year"), 4, 30))
        .when(pl.col("_month") == 6).then(pl.date(pl.col("_year"), 8, 31))
        .when(pl.col("_month") == 9).then(pl.date(pl.col("_year"), 10, 31))
        .when(pl.col("_month") == 12).then(pl.date(pl.col("_year") + 1, 4, 30))
        .otherwise(pl.col("_pe"))
    )
    suspect = (
        pl.col("_announce").is_not_null()
        & pl.col("_pe").is_not_null()
        & (
            (pl.col("_lag") < 0)
            | (pl.col("_lag") > _ANNOUNCE_ROLLOVER_LAG_DAYS)
        )
    )
    recovered = (
        pl.when(
            pl.col("_prior_announce").is_not_null()
            & (pl.col("_prior_announce") >= pl.col("_pe"))
        )
        .then(pl.col("_prior_announce"))
        .otherwise(deadline)
    )
    out = base.with_columns(
        pl.when(suspect).then(recovered).otherwise(pl.col("_announce")).alias("_announce")
    )
    return out.sort("_row_id").drop(
        "_row_id", "_year", "_month", "_lag", "_prior_announce"
    )


def _normalize_announce_dates(frame: pl.DataFrame) -> pl.DataFrame:
    """把 frame 的 announce_date 修正为真实披露日 (保持字符串列不变)。"""
    if "period_end" not in frame.columns or "announce_date" not in frame.columns:
        return frame
    enriched = frame.with_columns(
        _date_expr("period_end").alias("_pe"),
        _date_expr("announce_date").alias("_announce"),
    )
    corrected = _apply_effective_announce_dates(enriched)
    return corrected.with_columns(
        pl.coalesce(
            pl.col("_announce").cast(pl.Utf8),
            pl.col("announce_date").cast(pl.Utf8),
        ).alias("announce_date")
    ).drop("_pe", "_announce")


def _statement_base(
    frame: pl.DataFrame | None,
    value_columns: tuple[str, ...],
) -> pl.DataFrame | None:
    """单张报表规范为 (symbol, _pe, _announce, 数值列), 并修正公告日。"""
    if frame is None or not {"symbol", "period_end", "announce_date"} <= set(frame.columns):
        return None
    present = [c for c in value_columns if c in frame.columns]
    if not present:
        return None
    base = (
        frame.select(
            pl.col("symbol").cast(pl.Utf8),
            _date_expr("period_end").alias("_pe"),
            _date_expr("announce_date").alias("_announce"),
            *[pl.col(c).cast(pl.Float64, strict=False).alias(c) for c in present],
        )
        .filter(
            pl.col("symbol").is_not_null()
            & pl.col("_pe").is_not_null()
            & pl.col("_announce").is_not_null()
        )
        .sort(["symbol", "_pe", "_announce"])
        .unique(subset=["symbol", "_pe"], keep="last")
    )
    if base.is_empty():
        return None
    return _apply_effective_announce_dates(base)


def _statement_metrics(data_dir: Path) -> pl.DataFrame | None:
    """从 income / balance_sheet / cash_flow 重算历史财务指标。

    metrics 表的历史期覆盖不全 (中心指标接口配额受限, 多数标的只有最近一期),
    但三大报表有完整多期历史。这里按 metrics 表口径与单位重算:
    - 利润率/周转/现金含量类按累计口径直接计算 (metrics 表同口径为累计值);
    - ROE / ROA 分母用「期初 (上年末) 与期末平均」, 缺上年末时为空, 不近似;
    - 同比分母口径同 metrics: 对上年同期值取绝对值后计算。
    ROE 归属母公司口径与 metrics 披露值可能有小数级差异, 合并时 metrics
    非空值优先, 此处仅作历史兜底。
    返回列: symbol, _pe, announce_date (Utf8), 以及可计算的指标列。
    """
    income = _statement_base(
        _read_table(data_dir, "income"),
        (
            "revenue",
            "operating_cost",
            "net_income",
            "net_income_attributable",
            "operating_profit",
        ),
    )
    balance = _statement_base(
        _read_table(data_dir, "balance_sheet"),
        ("total_assets", "total_liabilities", "total_equity"),
    )
    cash_flow = _statement_base(
        _read_table(data_dir, "cash_flow"),
        ("net_operating_cash_flow",),
    )
    parts = [
        (name, base)
        for name, base in (("income", income), ("balance", balance), ("cash", cash_flow))
        if base is not None
    ]
    if not parts:
        return None
    announce_names: list[str] = []
    merged: pl.DataFrame | None = None
    for name, base in parts:
        announce_name = f"_announce_{name}"
        announce_names.append(announce_name)
        part = base.rename({"_announce": announce_name})
        merged = (
            part if merged is None
            else merged.join(part, on=["symbol", "_pe"], how="full", coalesce=True)
        )
    assert merged is not None
    merged = merged.with_columns(
        pl.max_horizontal(*announce_names).alias("_announce")
    )

    yoy_columns = [
        c for c in ("revenue", "net_income_attributable", "operating_profit")
        if c in merged.columns
    ]
    if yoy_columns:
        prior = (
            merged.select(
                "symbol",
                pl.col("_pe").dt.offset_by("1y").alias("_pe"),
                *[pl.col(c).alias(f"{c}__prev") for c in yoy_columns],
            )
            .filter(pl.col("_pe").is_not_null())
            .unique(subset=["symbol", "_pe"], keep="last")
        )
        merged = merged.join(prior, on=["symbol", "_pe"], how="left")

    ye_columns = [
        c for c in ("total_assets", "total_equity") if c in merged.columns
    ]
    if ye_columns:
        year_end = (
            merged.filter(pl.col("_pe").dt.month() == 12)
            .select(
                "symbol",
                (pl.col("_pe").dt.year() + 1).alias("_ye_year"),
                *[pl.col(c).alias(f"{c}__ye") for c in ye_columns],
            )
            .unique(subset=["symbol", "_ye_year"], keep="last")
        )
        merged = merged.with_columns(
            pl.col("_pe").dt.year().alias("_year")
        ).join(
            year_end,
            left_on=["symbol", "_year"],
            right_on=["symbol", "_ye_year"],
            how="left",
        )

    cols = set(merged.columns)
    expressions: dict[str, pl.Expr] = {}
    if {"revenue", "operating_cost"} <= cols:
        expressions["gross_margin"] = _ratio_expr(
            pl.col("revenue") - pl.col("operating_cost"), pl.col("revenue"), 100.0
        )
    if {"net_income", "revenue"} <= cols:
        expressions["net_margin"] = _ratio_expr(
            pl.col("net_income"), pl.col("revenue"), 100.0
        )
    if {"total_liabilities", "total_assets"} <= cols:
        expressions["debt_to_asset_ratio"] = _ratio_expr(
            pl.col("total_liabilities"), pl.col("total_assets"), 100.0
        )
    avg_assets = None
    if {"total_assets", "total_assets__ye"} <= cols:
        avg_assets = (
            pl.col("total_assets") + pl.col("total_assets__ye")
        ) / 2.0
    if avg_assets is not None and "net_income" in cols:
        expressions["roa"] = _ratio_expr(pl.col("net_income"), avg_assets, 100.0)
    if avg_assets is not None and "revenue" in cols:
        expressions["total_assets_turnover_ratio"] = _ratio_expr(
            pl.col("revenue"), avg_assets
        )
    if {"total_assets", "total_assets__ye"} <= cols:
        expressions["total_assets_growth_ratio"] = _ratio_expr(
            pl.col("total_assets") - pl.col("total_assets__ye"),
            pl.col("total_assets__ye"),
            100.0,
        )
    if {"total_equity", "total_equity__ye", "net_income_attributable"} <= cols:
        avg_equity = (
            pl.col("total_equity") + pl.col("total_equity__ye")
        ) / 2.0
        expressions["roe"] = _ratio_expr(
            pl.col("net_income_attributable"), avg_equity, 100.0
        )
    if {"revenue", "revenue__prev"} <= cols:
        expressions["revenue_yoy"] = _ratio_expr(
            pl.col("revenue") - pl.col("revenue__prev"),
            pl.col("revenue__prev").abs(),
            100.0,
        )
    if {"net_income_attributable", "net_income_attributable__prev"} <= cols:
        expressions["net_income_yoy"] = _ratio_expr(
            pl.col("net_income_attributable") - pl.col("net_income_attributable__prev"),
            pl.col("net_income_attributable__prev").abs(),
            100.0,
        )
    if {"operating_profit", "operating_profit__prev"} <= cols:
        expressions["calculate_operating_profit_yoy_growth_ratio"] = _ratio_expr(
            pl.col("operating_profit") - pl.col("operating_profit__prev"),
            pl.col("operating_profit__prev").abs(),
            100.0,
        )
    if {"net_operating_cash_flow", "net_income_attributable"} <= cols:
        expressions["net_profit_cash_content"] = _ratio_expr(
            pl.col("net_operating_cash_flow"),
            pl.col("net_income_attributable"),
            100.0,
        )
    if {"net_operating_cash_flow", "revenue"} <= cols:
        expressions["operating_cash_to_revenue"] = _ratio_expr(
            pl.col("net_operating_cash_flow"), pl.col("revenue"), 100.0
        )
    if not expressions:
        return None
    out = merged.with_columns(
        [expr.alias(name) for name, expr in expressions.items()]
    )
    return out.select(
        "symbol",
        "_pe",
        pl.col("_announce").cast(pl.Utf8).alias("announce_date"),
        *[pl.col(name).alias(name) for name in expressions],
    )


def _merge_derived_metrics(
    frame: pl.DataFrame,
    derived: pl.DataFrame | None,
) -> pl.DataFrame:
    """把报表重算的历史指标并进 metrics 快照。

    - metrics 缺整期时补行 (让历史区间有财务因子);
    - 同期行 metrics 指标为空时用重算值兜底, metrics 非空值优先。
    """
    if derived is None or derived.is_empty() or "period_end" not in frame.columns:
        return frame
    derived_columns = [c for c in _STATEMENT_METRIC_COLUMNS if c in derived.columns]
    if not derived_columns:
        return frame
    base = frame.with_columns(_date_expr("period_end").alias("_pe"))
    missing_cols = [c for c in derived_columns if c not in base.columns]
    if missing_cols:
        base = base.with_columns([
            pl.lit(None, dtype=pl.Float64).alias(c) for c in missing_cols
        ])
    missing_rows = derived.join(
        base.select("symbol", "_pe").unique(), on=["symbol", "_pe"], how="anti"
    )
    if not missing_rows.is_empty():
        extra = missing_rows.with_columns(
            pl.col("_pe").cast(pl.Utf8).alias("period_end")
        ).drop("_pe")
        base = pl.concat([base, extra], how="diagonal_relaxed")
    fill = derived.select(
        "symbol",
        "_pe",
        *[pl.col(c).alias(f"_{c}_derived") for c in derived_columns],
    )
    joined = base.join(fill, on=["symbol", "_pe"], how="left")
    return joined.with_columns([
        pl.coalesce(pl.col(c), pl.col(f"_{c}_derived")).alias(c)
        for c in derived_columns
    ]).drop([f"_{c}_derived" for c in derived_columns] + ["_pe"])


def _ttm_frame(frame: pl.DataFrame, value_columns: list[str]) -> pl.DataFrame:
    """累计口径 (YTD) 报表列 → TTM。

    A 股财报是年初至今累计: Q3 = 前三季度。TTM = 本期累计 + 上一年年报 - 上年同期累计;
    年报期 (12 月) 本身就是 TTM。缺任一分量时结果为空, 不近似。
    """
    base = frame.with_columns(
        _date_expr("period_end").alias("_pe"),
        _date_expr("announce_date").alias("_announce"),
    ).filter(
        pl.col("symbol").is_not_null()
        & pl.col("_pe").is_not_null()
        & pl.col("_announce").is_not_null()
    )
    if base.is_empty():
        return base
    base = _apply_effective_announce_dates(base)
    base = base.with_columns(
        pl.col("_pe").dt.year().alias("_year"),
        pl.col("_pe").dt.month().alias("_month"),
    )
    annual = (
        base.filter(pl.col("_month") == 12)
        .select(
            "symbol",
            (pl.col("_year") + 1).alias("_year"),
            *[
                pl.col(c).cast(pl.Float64, strict=False).alias(f"_{c}_annual")
                for c in value_columns
            ],
        )
        .unique(subset=["symbol", "_year"], keep="last")
    )
    prev_same = (
        base.select(
            "symbol",
            (pl.col("_year") + 1).alias("_year"),
            pl.col("_month"),
            *[
                pl.col(c).cast(pl.Float64, strict=False).alias(f"_{c}_prev")
                for c in value_columns
            ],
        )
        .unique(subset=["symbol", "_year", "_month"], keep="last")
    )
    out = base.join(annual, on=["symbol", "_year"], how="left").join(
        prev_same, on=["symbol", "_year", "_month"], how="left"
    )
    for column in value_columns:
        value = pl.col(column).cast(pl.Float64, strict=False)
        out = out.with_columns(
            pl.when(pl.col("_month") == 12)
            .then(value)
            .otherwise(value + pl.col(f"_{column}_annual") - pl.col(f"_{column}_prev"))
            .alias(f"_{column}_ttm")
        )
    return out


def _share_counts(data_dir: Path) -> pl.DataFrame | None:
    """历史总股本 (公告日可用), 用于把 TTM 金额换成每股口径。"""
    shares = _read_table(data_dir, "shares")
    if shares is None or not {"symbol", "period_end", "total_shares"} <= set(shares.columns):
        return None
    available = (
        _date_expr("announce_date") if "announce_date" in shares.columns
        else _date_expr("period_end")
    )
    history = (
        shares.select(
            pl.col("symbol").cast(pl.Utf8),
            available.alias("_share_available"),
            pl.col("total_shares").cast(pl.Float64, strict=False).alias("_total_shares"),
        )
        .filter(
            pl.col("symbol").is_not_null()
            & pl.col("_share_available").is_not_null()
            & (pl.col("_total_shares") > 0)
        )
        .sort(["symbol", "_share_available"])
        .unique(subset=["symbol", "_share_available"], keep="last")
        .sort(["symbol", "_share_available"])
    )
    return history if not history.is_empty() else None


def _valuation_snapshot(data_dir: Path) -> pl.DataFrame:
    """用 income / cash_flow / shares 现算的 TTM 每股序列 (symbol, _pe, _announce, ...)。

    这条时间线与 metrics 表无关: metrics 只有最近几期, 估值因子要覆盖完整回测历史。
    """
    income = _read_table(data_dir, "income")
    if income is None or not {"symbol", "period_end", "announce_date"} <= set(income.columns):
        return pl.DataFrame()
    value_columns = [c for c in ("revenue", "net_income_attributable") if c in income.columns]
    if not value_columns:
        return pl.DataFrame()
    frame = income.select(
        [c for c in ("symbol", "period_end", "announce_date", *value_columns) if c in income.columns]
    )
    ttm = _ttm_frame(frame, value_columns)
    if ttm.is_empty():
        return pl.DataFrame()

    cash_flow = _read_table(data_dir, "cash_flow")
    if (
        cash_flow is not None
        and {"symbol", "period_end", "announce_date", "net_operating_cash_flow"} <= set(cash_flow.columns)
    ):
        cf = _ttm_frame(
            cash_flow.select(
                "symbol", "period_end", "announce_date", "net_operating_cash_flow"
            ),
            ["net_operating_cash_flow"],
        )
        if not cf.is_empty():
            ttm = ttm.join(
                cf.select(
                    "symbol", "_pe",
                    pl.col("_announce").alias("_cf_announce"),
                    pl.col("_net_operating_cash_flow_ttm"),
                ),
                on=["symbol", "_pe"],
                how="left",
            ).with_columns(
                pl.max_horizontal("_announce", "_cf_announce").alias("_announce")
            )

    shares = _share_counts(data_dir)
    if shares is not None:
        ttm = ttm.sort(["symbol", "_announce"]).join_asof(
            shares, left_on="_announce", right_on="_share_available",
            by="symbol", strategy="backward", check_sortedness=False,
        )

    per_share: dict[str, pl.Expr] = {}
    if shares is not None and "_total_shares" in ttm.columns:
        if "_net_income_attributable_ttm" in ttm.columns:
            per_share["eps_ttm"] = pl.col("_net_income_attributable_ttm") / pl.col("_total_shares")
        if "_revenue_ttm" in ttm.columns:
            per_share["revenue_ps_ttm"] = pl.col("_revenue_ttm") / pl.col("_total_shares")
        if "_net_operating_cash_flow_ttm" in ttm.columns:
            per_share["ocf_ps_ttm"] = pl.col("_net_operating_cash_flow_ttm") / pl.col("_total_shares")
    if not per_share:
        return pl.DataFrame()
    out = ttm.with_columns([
        expr.alias(name) for name, expr in per_share.items()
    ])
    return out.select(
        "symbol", "_pe", "_announce",
        *[
            pl.col(name) if name in out.columns else pl.lit(None, dtype=pl.Float64).alias(name)
            for name in _DERIVED_COLUMNS
        ],
    ).unique(subset=["symbol", "_pe"], keep="last")


def _with_valuation_columns(frame: pl.DataFrame, data_dir: Path) -> pl.DataFrame:
    """把 TTM 估值列并进 metrics 快照; 任一侧缺失时保留原行, 派生列为空。"""
    null_columns = [pl.lit(None, dtype=pl.Float64).alias(c) for c in _DERIVED_COLUMNS]
    valuation = _valuation_snapshot(data_dir)
    if valuation.is_empty() or "period_end" not in frame.columns:
        return frame.with_columns(null_columns)
    base = (
        frame.with_columns(_date_expr("period_end").alias("_pe"))
        .filter(pl.col("_pe").is_not_null())
        .unique(subset=["symbol", "_pe"], keep="last")
    )
    merged = base.join(
        valuation.rename({"_announce": "_valuation_announce"}),
        on=["symbol", "_pe"],
        how="full",
        coalesce=True,
    ).with_columns(
        pl.coalesce(
            pl.col("announce_date").cast(pl.Utf8),
            pl.col("_valuation_announce").cast(pl.Utf8),
        ).alias("announce_date"),
        pl.coalesce(pl.col("period_end").cast(pl.Utf8), pl.col("_pe").cast(pl.Utf8)).alias("period_end"),
    )
    return merged.drop("_valuation_announce")


def load_fundamental_snapshot(data_dir: Path | None) -> pl.DataFrame | None:
    """读取财务指标快照; 文件缺失或无有效行时返回 None。

    返回列: symbol, _announce (Date), 以及各因子对应的 metrics 列。
    估值三列 (eps_ttm / revenue_ps_ttm / ocf_ps_ttm) 由 income/cash_flow/shares
    现算; 缺失数据源时该三列整列为空, 不影响其他因子。
    """
    if data_dir is None:
        return None
    path = data_dir / "financials" / "metrics" / "part.parquet"
    if not path.exists():
        return None
    try:
        frame = pl.read_parquet(path)
    except Exception as exc:
        logger.warning("读取财务指标快照失败: %s", exc)
        return None
    # 只强制 symbol + announce_date: 老快照/部分数据源缺某指标列时该因子为空,
    # 不能因此把整份快照判成不可用 (否则所有财务因子一起失效)。
    if not {"symbol", "announce_date"} <= set(frame.columns):
        logger.warning("财务指标快照缺少 symbol/announce_date 列")
        return None
    frame = _normalize_announce_dates(frame)
    frame = _merge_derived_metrics(frame, _statement_metrics(data_dir))
    frame = _with_valuation_columns(frame, data_dir)
    needed = {"symbol", "announce_date"} | {
        spec["column"] for spec in FUNDAMENTAL_FACTORS.values()
    }
    missing = sorted(needed - set(frame.columns))
    if missing:
        logger.info("财务指标快照缺少列 (因子置空): %s", missing)
        frame = frame.with_columns([
            pl.lit(None, dtype=pl.Float64).alias(name) for name in missing
        ])
    snapshot = (
        frame.with_columns(
            pl.col("period_end").cast(pl.Utf8)
            if "period_end" in frame.columns else pl.lit(None, dtype=pl.Utf8).alias("period_end")
        )
        .select(sorted(needed | {"period_end"}))
        .filter(
            pl.col("symbol").is_not_null()
            & pl.col("announce_date").is_not_null()
        )
        .with_columns(
            pl.col("announce_date").cast(pl.Utf8).str.slice(0, 10).str.to_date().alias("_announce")
        )
        # 同一天公告多期时保留较新报告期 (年报 + 一季报同日发布); 按输入顺序
        # 取最后一行会让估值行 (无 metrics 列) 遮蔽当期的质量指标。
        .sort(["symbol", "_announce", "period_end"])
        .unique(subset=["symbol", "_announce"], keep="last")
        .drop("period_end")
    )
    if snapshot.is_empty():
        return None
    return snapshot


def attach_fundamental_factors(
    panel: pl.DataFrame,
    snapshot: pl.DataFrame | None,
    names: Any,
) -> pl.DataFrame:
    """把财务因子列按公告日门控地并入日频面板。

    - snapshot 为 None (本地无财务数据): 产出全 null 列, 保持面板形状,
      由上层决定是否报"无财务数据"错误;
    - 面板必须已按 (symbol, date) 排序 (存储与挖掘路径均满足)。
    """
    requested = [str(name) for name in names if str(name) in FUNDAMENTAL_FACTOR_NAMES]
    missing_columns = [name for name in requested if name not in panel.columns]
    if not missing_columns:
        return panel

    if snapshot is None:
        return panel.with_columns([
            pl.lit(None, dtype=pl.Float64).alias(name)
            for name in missing_columns
        ])

    columns = sorted(
        {FUNDAMENTAL_FACTORS[name]["column"] for name in missing_columns}
    )
    # asof 键取生效日 (公告日次日) 而非公告日: 直接用公告日回看会在换报告期的
    # 公告当日取到「尚未生效」的新一期并被门控置 null, 打断上一期的前向填充,
    # 与矩阵路径 (searchsorted side="right") 不一致。
    right = (
        snapshot.select(["symbol", "_announce", *columns])
        .with_columns(pl.col("_announce").dt.offset_by("1d").alias("_effective"))
        .sort(["symbol", "_effective"])
    )
    joined = panel.join_asof(
        right,
        left_on="date",
        right_on="_effective",
        by="symbol",
        strategy="backward",
        check_sortedness=False,  # 双侧均已按 (symbol, key) 排序, 免除逐组检查开销
    )
    announced = pl.col("_announce").is_not_null() & (pl.col("date") > pl.col("_announce"))
    expressions = []
    for name in missing_columns:
        spec = FUNDAMENTAL_FACTORS[name]
        source = pl.col(spec["column"])
        if spec["price_ratio"]:
            # PB / PCF 这类「真实价格 ÷ 财务量」必须用 raw_close (未复权)。
            # close 是前复权价, 复权因子在比值里不会与财务量抵消 → 历史 PB 系统性
            # 偏低 (全市场 2023-06-30 均值 -8.6%, 单票最大 -33%)。
            price = pl.col("raw_close") if "raw_close" in panel.columns else pl.col("close")
            value = (
                pl.when(source > 0)
                .then(price / source)
                .otherwise(None)
            )
        else:
            value = source
        expressions.append(
            pl.when(announced).then(value).otherwise(None).alias(name)
        )
    return joined.with_columns(expressions).drop("_effective")


def build_fundamental_matrices(
    market: Any,
    snapshot: pl.DataFrame | None,
    names: Any,
) -> dict[str, np.ndarray]:
    """为 MarketDataMatrix 构建财务因子 TxN float32 字段。

    与 attach_fundamental_factors 同一口径: 公告日次一交易日起前向填充,
    无数据为 NaN。pb 类因子在矩阵侧用 close / bps 现算。
    """
    requested = [str(name) for name in names if str(name) in FUNDAMENTAL_FACTOR_NAMES]
    if not requested:
        return {}

    shape = market.shape
    result: dict[str, np.ndarray] = {}
    if snapshot is None:
        for name in requested:
            result[name] = np.full(shape, np.nan, dtype=np.float32)
        return result

    asset_index = {symbol: index for index, symbol in enumerate(market.symbols)}
    labels = market.timestamp_labels
    label_dates = np.array([label[:10] for label in labels], dtype="datetime64[D]")

    raw_columns = {
        FUNDAMENTAL_FACTORS[name]["column"]: np.full(shape, np.nan, dtype=np.float32)
        for name in requested
    }
    announce_text = snapshot["announce_date"].str.slice(0, 10)
    for row_index, symbol in enumerate(snapshot["symbol"].to_list()):
        column_index = asset_index.get(symbol)
        if column_index is None:
            continue
        announce = announce_text[row_index]
        if announce is None:
            continue
        # 公告日之后 (严格大于) 的首个时间行索引
        start = int(np.searchsorted(label_dates, np.datetime64(announce, "D"), side="right"))
        if start >= shape[0]:
            continue
        for column, target in raw_columns.items():
            value = snapshot[column][row_index]
            numeric = float("nan") if value is None else float(value)
            # 新一期该指标为空时必须覆盖旧值为 NaN: 跳过写入会让同一行混用两期
            # 报告 (bps 取新期、roe 停在上一期), 与 polars 侧 join_asof 只认
            # 最新一期整行的口径不一致。
            target[start:, column_index] = numeric if np.isfinite(numeric) else np.nan

    for name in requested:
        spec = FUNDAMENTAL_FACTORS[name]
        source = raw_columns[spec["column"]]
        if spec["price_ratio"]:
            # 同 polars 侧: 用 raw_close, 复权价会系统性低估 PB
            price = market.fields.get("raw_close")
            if price is None:
                price = market.close
            with np.errstate(divide="ignore", invalid="ignore"):
                matrix = (price / source).astype(np.float32)
            matrix[~(source > 0)] = np.nan
            matrix[np.isinf(matrix)] = np.nan
        else:
            matrix = source
        result[name] = matrix
    return result


def attach_matrix_fundamental_fields(market: Any, data_dir: Path | None, names: Any, *, evidence=None) -> Any:
    """把财务因子作为 matrix fields 附加到 (frozen) MarketDataMatrix 副本。"""
    import dataclasses

    requested = [str(name) for name in names if str(name) in FUNDAMENTAL_FACTOR_NAMES]
    if not requested:
        return market
    snapshot = load_fundamental_snapshot(data_dir)
    if evidence is not None and snapshot is not None:
        evidence.record_frame("financial_announcements", snapshot)
    extra = build_fundamental_matrices(market, snapshot, requested)
    if not extra:
        return market
    merged = {**dict(market.fields), **extra}
    for array in extra.values():
        array.flags.writeable = False
    return dataclasses.replace(market, fields=MappingProxyType(merged))
