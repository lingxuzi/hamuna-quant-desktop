"""扶摇(同花顺金融数据 API) HTTP 客户端 —— ingest 侧唯一第三方取数入口。

与 backend ``app/plugins/fuyao/client.py`` 同口径 (信封解包、时间戳换算),
但**只保留中心要抓的 4 类非行情数据**:
  财务五表 / 龙虎榜 / 短线风向标 / 概念行业成分股。

行情 (日K/实时/分钟/除权) 仍走 eltdx, 不在此文件。

★ 依赖 CENTER_FUYAO_KEY 环境变量。未配置时所有方法抛 FuyaoError,
  调度层据此跳过任务并记一次告警 —— 中心不必因为没配 key 就起不来。

时间口径: 所有 *ms 字段均为北京时间零点对应的 epoch ms (= UTC 前一日 16:00),
由调用方提供 ``_date_of_ms`` / ``_ms_of_date`` 换算。
"""

from __future__ import annotations

import calendar
import logging
import os
from datetime import date, datetime, timezone

import httpx

logger = logging.getLogger(__name__)

BASE_URL = "https://fuyao.aicubes.cn"
_SH_MS = 8 * 3600 * 1000
UTC = timezone.utc

class FuyaoError(RuntimeError):
    """扶摇调用失败 (未配 key / 网络 / 信封 code != 0)。

    ``code`` 为上游信封 code (4001 = 当日配额用尽 daily_limited), 调用方可据此
    区分「配额耗尽」与「其它失败」, 后者值得重试、前者只能等次日重置。
    """

    def __init__(self, message: str, *, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code

def _api_key() -> str:
    return (os.environ.get("CENTER_FUYAO_KEY") or "").strip()

def configured() -> bool:
    return bool(_api_key())

class FuyaoClient:
    """扶摇 REST 客户端。线程安全 (httpx.Client 可并发复用)。"""

    def __init__(self, base_url: str = BASE_URL, timeout: float = 20.0) -> None:
        key = _api_key()
        if not key:
            raise FuyaoError("未配置 CENTER_FUYAO_KEY")
        self._http = httpx.Client(
            base_url=base_url,
            headers={"X-api-key": key},
            timeout=timeout,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> FuyaoClient:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ---- 内部 ----
    def _get(self, path: str, params: dict) -> dict:
        try:
            resp = self._http.get(path, params=params)
        except httpx.HTTPError as e:
            raise FuyaoError(f"网络请求失败: {e}") from e
        if resp.status_code != 200:
            raise FuyaoError(f"HTTP {resp.status_code}: {path}")
        try:
            payload = resp.json()
        except ValueError as e:
            raise FuyaoError(f"响应不是 JSON: {path}") from e
        code = payload.get("code")
        if code not in (0, "0", None):
            raise FuyaoError(
                f"扶摇接口错误 code={code}: {payload.get('message', '')} ({path})",
                code=int(code) if str(code).lstrip("-").isdigit() else None,
            )
        return payload.get("data") or {}

    # ---- 财务 ----
    _STATEMENT_ENDPOINTS = {
        "income": "income-statements",
        "balance_sheet": "balance-sheets",
        "cash_flow": "cash-flow-statements",
    }

    def financial_statements(self, stmt: str, thscode: str, limit: int = 1) -> list[dict]:
        """单标的财务报表多期序列。stmt: income | balance_sheet | cash_flow。"""
        endpoint = self._STATEMENT_ENDPOINTS.get(stmt)
        if endpoint is None:
            raise FuyaoError(f"未知财务报表类型: {stmt}")
        data = self._get(
            f"/api/a-share/financials/{endpoint}",
            {"thscode": thscode, "period": "quarterly", "limit": max(1, min(20, limit))},
        )
        rows = data.get("item")
        return rows if isinstance(rows, list) else []

    def financial_indicators(self, thscode: str, report: str) -> list[dict]:
        """单标的单报告期财务指标 (report 格式 yyyy-N)。"""
        data = self._get(
            "/api/a-share/financials/indicators",
            {"thscode": thscode, "report": report},
        )
        abilities = data.get("abilities")
        return abilities if isinstance(abilities, list) else []

    def valuations_snapshot(self, thscodes: list[str]) -> list[dict]:
        """批量估值快照 (pe_ttm/pb_mrq 等)。服务端单次上限 100 只。"""
        data = self._get("/api/a-share/valuations/snapshot", {"thscodes": ",".join(thscodes[:100])})
        rows = data.get("item")
        return rows if isinstance(rows, list) else []

    def price_snapshot_batch(self, thscodes: list[str]) -> list[dict]:
        """按 thscodes 批量行情快照 (最新价)。"""
        data = self._get("/api/a-share/prices/snapshot", {"thscodes": ",".join(thscodes[:100])})
        rows = data.get("item")
        return rows if isinstance(rows, list) else []

    # ---- 特色数据 ----
    def dragon_tiger_list(self, board_type: str = "all", date: str | None = None) -> dict:
        """龙虎榜榜单。board_type: all | org | hot_money。返回 data 原始容器。"""
        params: dict = {"board_type": board_type}
        if date:
            params["date"] = date
        return self._get("/api/a-share/special-data/dragon-tiger-list", params)

    def short_term_benchmark(self, date: str | None = None) -> dict:
        """短线风向标竞价基准。返回 data 原始容器 {date, date_ms, item[]}。"""
        params: dict = {}
        if date:
            params["date"] = date
        return self._get("/api/a-share/auction/short-term-benchmark", params)

    # ---- 板块 (概念/行业) ----
    def board_catalog(self, tag: str) -> list[dict]:
        """板块清单。tag: cn_concept | industry。返回 data.item [{thscode, name}]。"""
        data = self._get(
            "/api/a-share-index/catalog/ths-index-list", {"tag": tag},
        )
        rows = data.get("item")
        return rows if isinstance(rows, list) else []

    def board_constituents(self, thscode: str) -> list[dict]:
        """板块成分股。返回 data.item [{thscode, name}]。"""
        data = self._get(
            "/api/a-share-index/constituents/ths-stock-list", {"thscode": thscode},
        )
        rows = data.get("item")
        return rows if isinstance(rows, list) else []

# ---- 时间换算 (与 backend provider 同口径) ----

def to_float(value) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None

def date_of_ms(value) -> date | None:
    """扶摇 *ms (上海零点) → 交易日。None/非法值返回 None, 不伪造。"""
    if value is None:
        return None
    try:
        ms = int(value)
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp((ms + _SH_MS) // 1000, tz=UTC).date()

def iso_of_ms(value) -> str | None:
    d = date_of_ms(value)
    return d.isoformat() if d is not None else None

def ms_of_date(d: date) -> int:
    """交易日 → 扶摇入参口径 ms (该日上海零点的 epoch ms)。"""
    return (calendar.timegm(d.timetuple()) - 28_800) * 1000