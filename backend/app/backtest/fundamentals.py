"""财务因子: 基于本地财务快照的点时 (point-in-time) 无未来函数接入。

数据契约:
- 输入为 data/financials/metrics/part.parquet, 每行一份报告期指标;
- ``announce_date`` 是公告日。因子只在 **严格晚于公告日的交易日** 才有值
  (公告多在盘后发布, 保守取 T+1 生效), 此前保持 null;
- 财报历史按 (symbol, period_end) 累积 (见 services/financial_sync.py),
  同一期以最新公告为准;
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
