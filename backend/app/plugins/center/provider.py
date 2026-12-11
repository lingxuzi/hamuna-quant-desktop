"""中心数据服务的客户端 provider —— 从团队自建的 Go 分发服务拉数。

为什么不用 YAML 自定义源 (``GenericHTTPProvider``): 它是「按 symbols 分批发
请求」, 而中心是「按日期分区 + 单次 20 万行上限」。全市场一天 5580 行, 分批
请求一旦合计超限, 服务端会按上限截断而后返回 200 —— 同步报成功、数据缺一半。
所以这里用专用类: 请求带 ``offset``, 直到某页返回行数少于 limit 为止。

契约 (与中心 ``data_center/README.md`` 一致):
  - 全部响应是扁平 JSON 数组 (depth5 是按 symbol 键的对象)
  - daily 是原始价; 前复权由客户端 ``indicators.pipeline`` 用本地因子链计算
  - minute 是中心侧已定口径的序列, 客户端原样接收
  - daily/minute ``volume`` 单位手, ``amount`` 元; realtime 的
    ``change_pct`` / ``turnover_rate`` 是小数制
"""

from __future__ import annotations

import hashlib
import logging
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import httpx
import polars as pl

from app.data_providers.base import ProviderRequestError
from app.data_providers.normalizer import normalize_daily
from app.secrets_store import get_env_backed_secret

logger = logging.getLogger(__name__)

_DATASETS = (
    "daily", "adj_factor", "realtime", "minute",
    "depth5", "full_minute", "financial", "instruments",
)

# 非路由的特色数据 (龙虎榜/竞价/概念行业)。不是能力数据集, 不进 _DATASETS:
# 它们没有对应能力项, 只被 services 层按名取原始容器。
_SPECIAL_DATASETS = ("dragon_tiger", "auction_benchmark", "ext_board")

# 与中心 maxRows 对齐: 单页取满即视为「可能还有」, 继续用 offset 续取。
_PAGE_SIZE = 200_000
# 中心按符号查询仍遍历日期区间内每张全市场分钟分区 (单分区解码 ~1.2s)。即便客户端
# 按 segment_trading_days 折段, 单段仍可能触及 ~20 个分区 (实测 2 只 31 天 36s),
# 60s 对全量补齐的长尾分区偏紧。提到 120s 留足余量; 真正的病根 (整分区解码) 在
# 中心侧, 此处只保证不误杀正常请求。
_TIMEOUT = 120.0
# 分页之间的最小间隔: 中心是我们自己的服务, 不需要压测式的连发。
_PAGE_INTERVAL_S = 0.05
# 单请求最多带多少个标的: 全市场 5584 只拼成一个查询串约 56KB, 服务端拒收
# ("URL component 'query' too long"), 按批切开。
_SYMBOLS_PER_REQ = 1000

# 中心分钟并发闸满载时回 503 + Retry-After。客户端最多重试几次、每次退避多久。
_BUSY_MAX_RETRY = 6
_BUSY_BASE_DELAY_S = 0.5  # 退避基数, 实际 = base * 2^attempt, 上限 capped

# 中心分区日期清单的缓存时长。清单几分钟内不会变, 短到能跟进中心的新分区。
_DATES_TTL_S = 30.0


def _busy_retry_delay(resp: httpx.Response, attempt: int) -> float:
    """503 退避时长: 优先用响应 Retry-After 头, 否则指数退避 (封顶 8s)。"""
    try:
        return min(float(resp.headers.get("Retry-After", "")), 8.0)
    except (ValueError, TypeError):
        return min(_BUSY_BASE_DELAY_S * (2 ** attempt), 8.0)

_ADJ_SCHEMA = {
    "symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64,
    "dividend": pl.Float64, "bonus": pl.Float64, "allot": pl.Float64,
    "allot_price": pl.Float64, "prev_close": pl.Float64,
}


def center_url() -> str:
    """中心地址 (Settings.center_url)。留空 = 未部署中心。"""
    from app.config import settings

    return (settings.center_url or "").strip().rstrip("/")


def center_token() -> str:
    """鉴权令牌: 设置页写入的 secrets.json 优先, .env 的 CENTER_TOKEN 兜底。"""
    return get_env_backed_secret("center_api_key", "CENTER_TOKEN")


def availability() -> tuple[bool, str]:
    """插件可用性: 只查地址是否配置, 不做网络探测 (冷启动不该等 TCP 超时)。"""
    if not center_url():
        return False, "未配置中心地址, 在 .env 设置 CENTER_URL"
    return True, "ok"


@dataclass
class _CenterConfig:
    """轻量 config shim, 让 custom loader 的 provider_has_dataset 能识别本 provider。"""

    name: str = "center"
    display_name: str = "团队数据服务"
    datasets: dict = field(default_factory=lambda: dict.fromkeys(_DATASETS))
    path: None = None
    builtin: bool = True


class CenterProvider:
    """中心分发服务的客户端。历史数据按分区 + offset 分页取, 实时原样透传。"""

    name = "center"
    builtin = True

    def __init__(self) -> None:
        self.config = _CenterConfig()
        # 线程局部 httpx.Client: provider 是全局单例, 回补并发时多线程共享同一
        # 实例。httpx.Client 的连接池不保证跨线程安全 —— 每线程各自一个 client
        # (独立连接池) 即可安全并发, 无需把 provider 复制成每线程一份。
        self._local = threading.local()
        self._clients: list[httpx.Client] = []
        self._clients_lock = threading.Lock()
        # 测试注入点: _http() 优先用这个 (MockTransport), 否则走线程局部。
        self._client: httpx.Client | None = None
        # 数据集 → 中心分区日期清单的 TTL 缓存。
        self._dates_cache: dict[str, tuple[float, set[str] | None]] = {}
        self._dates_lock = threading.Lock()

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None
        with self._clients_lock:
            for c in self._clients:
                c.close()
            self._clients.clear()

    # ---- 传输 ----
    def _http(self) -> httpx.Client:
        # 测试注入 (MockTransport) 优先: 单实例单 client, 不走线程局部。
        if self._client is not None:
            return self._client
        client = getattr(self._local, "client", None)
        if client is None:
            client = httpx.Client(timeout=_TIMEOUT, follow_redirects=True)
            self._local.client = client
            with self._clients_lock:
                self._clients.append(client)  # 记录以便 close() 统一关闭
        return client

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}  # 无 token 时中心按 open 模式放行
        token = center_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def available_dates(self, dataset: str, timeout: float | None = None) -> set[str] | None:
        """中心该数据集已发布的分区日期; 拿不到返回 None。

        数据状态页用它判断「本地是否真的落后上游」: 分钟K 是盘后定稿入库,
        日K 当日盘中就有 —— 两个数据集新鲜度不能共用日K日期当参照。
        timeout 供调用方给短超时 (状态页不该等一个挂掉的中心 120s)。
        """
        return self._available_dates(dataset, timeout=timeout)

    def _available_dates(self, dataset: str, *, timeout: float | None = None) -> set[str] | None:
        """中心现有分区日期清单 (`/v1/files/index`); 拿不到返回 None。

        整文件回补前先问一次「你到底有哪些天」: 中心没有的日期逐日发 HEAD+GET
        全是 404, 一天的浪费是 2 次请求, 一年就是 730 次。索引一次请求就换掉。

        按数据集缓存 30s: 回补按年切段, 每段都会调 `iter_daily_files` → 每段
        重下一份同样的清单 (日K 量级 300KB), 10 年回补要下 300+ 次, 实测占
        整轮回补 12%。清单几分钟内不会变, 缓存 30s 足够。

        返回 None 表示索引不可用 (旧版中心 / 网络问题), 调用方退回盲发 ——
        这个优化不能成为正确性依赖。
        """
        now = time.monotonic()
        with self._dates_lock:
            hit = self._dates_cache.get(dataset)
            if hit and now - hit[0] < _DATES_TTL_S:
                return hit[1]
            # 取数在锁内: 回补是 32 线程并发, 锁外取数会让冷启动打出 32 发
            # 同样的清单请求。
            dates = self._fetch_available_dates(dataset, timeout=timeout)
            self._dates_cache[dataset] = (now, dates)
        return dates

    def _fetch_available_dates(
        self, dataset: str, *, timeout: float | None = None,
    ) -> set[str] | None:
        try:
            resp = self._request("/v1/files/index", {"dataset": dataset}, timeout=timeout)
            if resp.status_code != 200:
                return None
            body = resp.json()
        except Exception as e:  # noqa: BLE001 - 索引失败不影响主流程
            logger.debug("center 索引 %s 不可用, 整文件盲发: %s", dataset, e)
            return None
        if not isinstance(body, dict):
            return None
        dates = body.get("dates")
        if not isinstance(dates, list):
            return None
        return {str(d) for d in dates}

    def _request(
        self, path: str, params: dict, *, timeout: float | None = None,
    ) -> httpx.Response:
        """发一次 GET, 只对 /v1/minute 的并发闸 503 做退避重试, 返回原始响应。

        中心对「重分钟请求」有并发闸 (concurrency.go): 满载时快速回 503 + Retry-After。
        只有 /v1/minute 会触发该闸 —— 仅对它重试, 其它端点 (实时快照/日K/财务…) 的
        503 是真实故障, 必须立即失败而非等待 ~23s (否则实时行情遇瞬时 503 会卡住半分钟)。
        另两个调用方 (下文的 json 解析与 `iter_minute_files` 的流式下载) 共用同一套
        鉴权与重试, 不各写一份。
        """
        base = center_url()
        if not base:
            raise ProviderRequestError("中心地址未配置 (CENTER_URL)")
        headers = self._headers()
        retry_busy = path == "/v1/minute"
        tries = _BUSY_MAX_RETRY if retry_busy else 1
        extra = {"timeout": timeout} if timeout is not None else {}
        for attempt in range(tries):
            try:
                resp = self._http().get(
                    base + path, params=params, headers=headers, **extra,
                )
            except httpx.HTTPError as e:
                raise ProviderRequestError(f"中心请求失败 {path}: {e}") from e
            if resp.status_code != 503 or attempt == tries - 1:
                return resp
            time.sleep(_busy_retry_delay(resp, attempt))
        return resp  # pragma: no cover - 循环必然 return

    def _get(self, path: str, params: dict) -> object:
        resp = self._request(path, params)
        if resp.status_code == 401:
            raise ProviderRequestError("中心拒绝了令牌, 检查 CENTER_TOKEN")
        if resp.status_code != 200:
            # 明确失败必须抛, 不能退化成「空数据」骗上层同步成功
            raise ProviderRequestError(
                f"中心返回 {resp.status_code} {path}: {resp.text[:200]}",
            )
        try:
            return resp.json()
        except ValueError as e:
            raise ProviderRequestError(f"中心返回了非 JSON: {path}") from e

    def _pages(self, path: str, params: dict) -> Iterator[list[dict]]:
        """按 offset 分页取, 某页不足 limit 即结束。

        ``symbols`` 会自动切成多批: 全市场 5584 只拼成一个查询串约 56KB, 服务端
        直接 414/400 (实测 httpx 报 "URL component 'query' too long")。切成多批
        再分页, 各批标的互不重叠, 结果并集与原语义一致。
        """
        params = dict(params)
        symbols = params.pop("symbols", None)
        chunks = _split_symbols(symbols) if symbols else [None]
        for chunk in chunks:
            page_params = params if chunk is None else {**params, "symbols": chunk}
            offset = 0
            while True:
                body = self._get(path, {**page_params, "limit": _PAGE_SIZE, "offset": offset})
                if not isinstance(body, list):
                    raise ProviderRequestError(
                        f"中心 {path} 应返回数组, 实际 {type(body).__name__}")
                yield body
                if len(body) < _PAGE_SIZE:
                    break
                offset += len(body)
                time.sleep(_PAGE_INTERVAL_S)

    def _rows(self, path: str, params: dict) -> list[dict]:
        rows: list[dict] = []
        for page in self._pages(path, params):
            rows.extend(page)
        return rows

    # ---- daily ----
    def iter_daily(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        on_chunk_done=None,
    ) -> Iterator[pl.DataFrame]:
        """按日期分区逐页产出日K帧 (raw 原始价)。

        进度语义与逐标的源不同: 中心不知道自己有多少页, 所以 (done, total) 用
        递增页号表示「第 N 批」, 进度条只会单调前进、不会停在 50%。
        """
        if not symbols:
            if on_chunk_done:
                on_chunk_done(0, 0)
            return
        params = {"symbols": ",".join(symbols), **_asset_param(asset_type)}
        if start_time is not None:
            params["start"] = start_time.date().isoformat()
        if end_time is not None:
            params["end"] = end_time.date().isoformat()
        page_no = 0
        for page in self._pages("/v1/daily", params):
            page_no += 1
            if on_chunk_done:
                on_chunk_done(page_no, page_no + 1)
            df = self._daily_frame(page)
            if not df.is_empty():
                yield df
        logger.info(
            "center daily: %d 只 / %s~%s → %d 页",
            len(symbols), params.get("start"), params.get("end"), page_no,
        )

    def get_daily(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        on_chunk_done=None,
    ) -> pl.DataFrame:
        frames = [
            df for df in self.iter_daily(
                symbols, start_time, end_time, asset_type, on_chunk_done=on_chunk_done,
            )
            if not df.is_empty()
        ]
        return pl.concat(frames, how="diagonal_relaxed") if frames else pl.DataFrame()

    def _daily_frame(self, rows: list[dict]) -> pl.DataFrame:
        if not rows:
            return pl.DataFrame()
        df = normalize_daily(rows, source=self.name)
        if df.is_empty():
            return df
        # 存储契约: 日K volume 是整数手 (中心 parquet 同口径), 别让 float 漏进分区
        return (
            df.with_columns(pl.col("volume").cast(pl.Int64, strict=False))
            if "volume" in df.columns else df
        )

    # ---- adj_factor ----
    def get_adj_factors(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        on_chunk_done=None,
    ) -> pl.DataFrame:
        """单事件除权因子 (非累积链; 累积由 indicators.pipeline 构建)。"""
        if not symbols:
            return pl.DataFrame(schema=_ADJ_SCHEMA)
        params = {"symbols": ",".join(symbols), **_asset_param(asset_type)}
        if start_time is not None:
            params["start"] = start_time.date().isoformat()
        if end_time is not None:
            params["end"] = end_time.date().isoformat()
        # 先试整文件 (一张表 212KB), 失败再逐页 JSON。整文件是全量超集,
        # 本地按 symbols + start/end 过滤, 语义与 /v1/adj_factor 一致。
        from app.services.workload import workload

        workload.record("bulk.files.adj", "request")
        df = self._adj_from_file(symbols, start_time, end_time, asset_type)
        workload.record("bulk.files.adj", "completed" if df is not None else "fallback")
        if df is None:
            rows = self._rows("/v1/adj_factor", params)
            df = pl.DataFrame(rows) if rows else pl.DataFrame(schema=_ADJ_SCHEMA)
        if on_chunk_done:
            on_chunk_done(1, 1)
        if df.is_empty() or "trade_date" not in df.columns:
            return pl.DataFrame(schema=_ADJ_SCHEMA)
        # 中心返回 JSON 数值/字符串, 这里显式定类型 —— 全 null 列会被推成 Null dtype,
        # 直接写分区可能和已有 schema 冲突。
        for col in _ADJ_SCHEMA:
            if col == "symbol":
                continue
            if col not in df.columns:
                continue
            target = pl.Date if col == "trade_date" else pl.Float64
            df = df.with_columns(pl.col(col).cast(target, strict=False))
        keep = [c for c in _ADJ_SCHEMA if c in df.columns]
        return df.select(keep)

    def _adj_from_file(
        self, symbols: list[str], start_time, end_time, asset_type: str,
    ) -> pl.DataFrame | None:
        """整文件取除权因子并按 symbols / 时间窗过滤; 任何失败返回 None。"""
        ds = "adj_factor" if asset_type != "etf" else "adj_factor_etf"
        df = self._fetch_single_file(ds)
        if df is None:
            return None
        if df.is_empty() or "trade_date" not in df.columns:
            return pl.DataFrame(schema=_ADJ_SCHEMA)
        df = df.filter(pl.col("symbol").is_in(set(symbols)))
        if df.schema["trade_date"] != pl.Date:
            df = df.with_columns(pl.col("trade_date").cast(pl.Date, strict=False))
        if start_time is not None:
            df = df.filter(pl.col("trade_date") >= start_time.date())
        if end_time is not None:
            df = df.filter(pl.col("trade_date") <= end_time.date())
        return df

    # ---- minute / full_minute ----
    def iter_minute_files(
        self,
        dates: list[str],
        symbols: list[str],
        asset_type: str = "stock",
        on_day_done=None,
    ) -> Iterator[tuple[str, pl.DataFrame]]:
        """按日期拉整分区 parquet 并本地过滤。仅用于全量回补 / 补洞。

        对比 `get_minute`: 后者按 symbol 查询, 中心要为过滤遍历窗口内每张全市场
        分区 (单分区解码 ~1.2s, 后端再叠加), 补齐百来天要几分钟到几十分钟。这里是
        一次 GET 拿整块 16MB 文件 (实测 13.4MB/s, 单日约 1.2s), 本地 read_parquet
        过滤, 与 `/v1/minute` 同一份中心 parquet, 产出行完全一致。

        失败语义: 单日失败 (404 / 校验不过 / 解析不了) **不抛**, 该日不出现在结果里;
        调用方拿返回的日期集合与请求求差, 差集走 API 回退。唯一例外是鉴权失败 ——
        那是配置错误, 继续循环只会把每一天都失败一遍, 直接抛。
        """
        if not symbols:
            return
        wanted = set(symbols)
        available = self._available_dates(_canonical_dataset("minute", asset_type))
        for d in dates:
            # 中心没有这一天就别发请求了 —— 盲发是每天 2 次 404 (HEAD + GET)。
            # 索引不可用 (available is None) 时保持原行为, 照常尝试。
            if available is not None and d not in available:
                if on_day_done:
                    on_day_done(d, False)
                continue
            try:
                df = self._fetch_minute_partition(d, asset_type)
            except ProviderRequestError:
                raise
            except Exception as e:  # noqa: BLE001 - 单日失败一律回退 API, 不中断整轮
                logger.warning("center 分钟整文件 %s 失败, 回退 API: %s", d, e)
                continue
            if df is None:
                continue
            if not df.is_empty():
                df = df.filter(pl.col("symbol").is_in(wanted))
            if on_day_done:
                on_day_done(d, not df.is_empty())
            if not df.is_empty():
                yield d, df

    def iter_daily_files(
        self,
        days: list[str],
        symbols: list[str],
        asset_type: str = "stock",
        on_day_done=None,
    ) -> Iterator[tuple[str, pl.DataFrame]]:
        """按日期拉整分区日K parquet 并本地过滤。仅用于长历史回补。

        中心日K 分区就是存储口径 (symbol/date/open/.../volume Int64), 不做二次
        归一化 —— 与 `iter_minute_files` 同一套失败语义: 单日失败不抛, 该日不出现
        在结果里, 由上层拿差集回退 `/v1/daily`。
        """
        if not symbols:
            return
        wanted = set(symbols)
        available = self._available_dates(_canonical_dataset("daily", asset_type))
        for d in days:
            if available is not None and d not in available:
                if on_day_done:
                    on_day_done(d, False)
                continue
            try:
                df = self._fetch_partition("daily", d, asset_type)
            except ProviderRequestError:
                raise
            except Exception as e:  # noqa: BLE001 - 单日失败一律回退 API
                logger.warning("center 日K整文件 %s 失败, 回退 API: %s", d, e)
                continue
            if df is None:
                continue
            if not df.is_empty():
                missing = {"symbol", "date", "open", "high", "low", "close"} - set(df.columns)
                if missing:
                    # 中心改了 parquet schema: 回退 API, 不静默产出缺列的帧
                    logger.warning("center 日K整文件 %s 缺列 %s, 回退 API", d, sorted(missing))
                    continue
                df = df.filter(pl.col("symbol").is_in(wanted))
                if "volume" in df.columns:
                    df = df.with_columns(pl.col("volume").cast(pl.Int64, strict=False))
            if on_day_done:
                on_day_done(d, not df.is_empty())
            if not df.is_empty():
                yield d, df

    def _fetch_minute_partition(
        self, d: str, asset_type: str,
    ) -> pl.DataFrame | None:
        return self._fetch_partition("minute", d, asset_type)

    def _fetch_single_file(
        self, dataset: str, table: str | None = None,
    ) -> pl.DataFrame | None:
        """拉单文件数据集 (除权 / 财务表) 的全量 parquet。

        这些表上游只有全量、没有按日切片: 除权 212KB、财务每表几 MB。走整文件
        一次拿完再本地过滤, 比 `/v1/*` 逐页 JSON 便宜一个量级。
        失败一律返回 None 由调用方回落 API, 只有鉴权失败上抛。
        """
        params = {"dataset": dataset}
        if table:
            params["table"] = table
        resp = self._request("/v1/files", params)
        if resp.status_code == 401:
            raise ProviderRequestError("中心拒绝了令牌, 检查 CENTER_TOKEN")
        if resp.status_code != 200:
            logger.warning("center 整文件 %s%s 返回 %d, 回退 API",
                           dataset, f"/{table}" if table else "", resp.status_code)
            return None
        expect = resp.headers.get("X-Content-SHA256", "").lower()
        h = hashlib.sha256()
        with tempfile.NamedTemporaryFile(suffix=".parquet", delete=True) as tmp:
            for chunk in resp.iter_bytes(1 << 20):
                h.update(chunk)
                tmp.write(chunk)
            tmp.flush()
            if expect and h.hexdigest() != expect:
                logger.warning("center 整文件 %s sha256 不符, 回退 API", dataset)
                return None
            tmp.seek(0)
            try:
                return pl.read_parquet(tmp.name)
            except Exception as e:  # noqa: BLE001
                logger.warning("center 整文件 %s 解析失败, 回退 API: %s", dataset, e)
                return None

    def _peer_partition(
        self, dataset: str, d: str, asset_type: str,
    ) -> pl.DataFrame | None:
        """从最快的对等节点拉分区。任何问题都返回 None, 由调用方回落中心。

        dataset 已经过 `_canonical_dataset` 规范化 (daily/minute/daily_etf/
        minute_etf/daily_index), 只处理「按日期分区」的历史数据集。单文件表
        (除权/财务/维表) 与实时类不走这里, 直接中心。
        """
        if dataset not in ("daily", "minute", "daily_etf", "minute_etf", "daily_index"):
            return None
        try:
            from app.services.peer_source import pick_peer
        except Exception:  # noqa: BLE001 - 选源模块出问题不该影响数据获取
            return None
        from app.services.peer_source import fetch_partition

        base = pick_peer(dataset, d)
        if not base:
            return None
        # 协议分派 (中心 /v1/files vs 从属 /api/node/files) 放在 peer_source。
        resp = fetch_partition(base, dataset, d)
        if resp is None or resp.status_code != 200:
            return None
        df = self._parquet_from_response(resp, dataset, d)
        if df is not None:
            from app.services.workload import workload

            workload.record("peer.files.hit", "completed")
        return df

    def _parquet_from_response(
        self, resp: httpx.Response, dataset: str, d: str,
    ) -> pl.DataFrame | None:
        """校验 sha256 → 落临时文件 → read_parquet。对等与中心两条路共用。"""
        expect = resp.headers.get("X-Content-SHA256", "").lower()
        h = hashlib.sha256()
        with tempfile.NamedTemporaryFile(suffix=".parquet", delete=True) as tmp:
            for chunk in resp.iter_bytes(1 << 20):
                h.update(chunk)
                tmp.write(chunk)
            tmp.flush()
            got = h.hexdigest()
            if expect and got != expect:
                logger.warning("%s 整文件 %s sha256 不符 (%s… != %s…), 回落中心",
                               dataset, d, got[:12], expect[:12])
                return None
            # 记下这份「被校验过的内容」: 之后完整性核对只需比指纹, 不用再读本地数据
            if expect:
                from app.config import settings
                from app.services.partition_digests import record as record_digest

                record_digest(settings.data_dir, dataset, d, got)
            tmp.seek(0)
            try:
                return pl.read_parquet(tmp.name)
            except Exception as e:  # noqa: BLE001
                logger.warning("%s 整文件 %s 解析失败, 回落中心: %s", dataset, d, e)
                return None

    def _fetch_partition(
        self, dataset: str, d: str, asset_type: str,
    ) -> pl.DataFrame | None:
        """下一整块分区到临时文件, 边下边校验 sha256, 再 read_parquet。

        为什么要落临时文件: 16MB 压缩 parquet 解压后约 150MB, 多日并发读进内存会
        撑爆客户端。下载→单文件解析→释放, 内存峰值 = 单文件。

        选源顺序: 对等节点 (同网段的其它客户端, 往往同运营商更快) → 中心。
        对等节点拿不到、校验不过、解析失败, 一律无声回落中心 —— 加速层不能
        成为正确性依赖。

        parquet 路径用规范 dataset 名 (daily_etf/minute_etf/daily_index),
        **不用 asset 参数**: 这两条协议 (中心 /v1/files 与从属 /api/node/files)
        都以内部名为准, 传 asset 会让对等请求拿到错资产的分区 (串数据)。
        """
        ds = _canonical_dataset(dataset, asset_type)
        peer = self._peer_partition(ds, d, asset_type)
        if peer is not None:
            return peer

        params = {"dataset": ds, "date": d}
        resp = self._request("/v1/files", params)
        if resp.status_code == 401:
            # 唯一必须上抛的：配置错误，继续循环只会把每一天都失败一遍。
            raise ProviderRequestError("中心拒绝了令牌, 检查 CENTER_TOKEN")
        if resp.status_code == 404:
            return None  # 中心没有这一天; 不是错误
        if resp.status_code != 200:
            logger.warning("center 整文件 %s/%s 返回 %d, 回退 API",
                           ds, d, resp.status_code)
            return None

        # 坏块 (传输截断 / 中心正在改写该分区) → 返回 None 走回退, 不写坏数据。
        return self._parquet_from_response(resp, ds, d)

    def partition_digests(self, dataset: str, *, timeout: float | None = None) -> dict[str, str]:
        """上游各分区当前的 sha256 (中心已缓存的)。

        完整性核对用: 本地记下的是下载时校验过的那一份, 与这里的当前值一致 →
        本地副本就是被校验过的内容, 不必再读本地 parquet 逐行验。
        """
        resp = self._request("/v1/files/index", {"dataset": dataset}, timeout=timeout)
        if resp.status_code != 200:
            return {}
        try:
            body = resp.json()
        except ValueError:
            return {}
        shas = body.get("sha256") if isinstance(body, dict) else None
        if not isinstance(shas, dict):
            return {}
        return {str(k): str(v) for k, v in shas.items() if isinstance(v, str) and v}

    def get_minute(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        freq: str = "1m",
        on_chunk_done=None,
    ) -> pl.DataFrame:
        if not symbols or freq != "1m":
            if on_chunk_done:
                on_chunk_done(0, 0)
            return pl.DataFrame()
        params = {"symbols": ",".join(symbols), **_asset_param(asset_type)}
        if start_time is not None:
            params["start"] = start_time.date().isoformat()
        if end_time is not None:
            params["end"] = end_time.date().isoformat()
        rows = self._rows("/v1/minute", params)
        if on_chunk_done:
            on_chunk_done(1, 1)
        return self._minute_frame(rows)

    def get_intraday_batch(
        self, symbols: list[str], count: int = 300, asset_type: str = "stock",
    ) -> pl.DataFrame:
        """全量分钟修复轮: 当日窗口。count 由中心按日期决定, 这里不参与请求。"""
        if not symbols:
            return pl.DataFrame()
        from app.market_time import cn_now

        today = cn_now().date().isoformat()
        rows = self._rows("/v1/full_minute", {
            "symbols": ",".join(symbols), "date": today, **_asset_param(asset_type),
        })
        if not rows:
            # 空结果本身不是错误 (中心可能还没跑当日管道), 但静默空轮会让
            # 「修复轮每天什么都没做」看起来像成功 —— 至少留一条可检索的日志。
            logger.warning(
                "center full_minute: %s 在中心无分钟数据 (%d 只标的), 本轮为空",
                today, len(symbols),
            )
            return pl.DataFrame()
        return self._minute_frame(rows)

    @staticmethod
    def _minute_frame(rows: list[dict]) -> pl.DataFrame:
        """复用通用源的分钟归一化 (datetime 解析 + canonical 列裁剪), 不另写一份。

        函数内 import: custom.provider → custom.loader → registry → 本模块,
        模块级 import 会成环 (registry 收录 CenterProvider)。
        """
        if not rows:
            return pl.DataFrame()
        from app.data_providers.custom.provider import GenericHTTPProvider

        return GenericHTTPProvider._normalize_minute(pl.DataFrame(rows))

    # ---- realtime / depth5 ----
    def get_realtime(self) -> list[dict]:
        """全市场实时快照 (中心侧缓存, 契约形状已是 decimal 小数制)。"""
        body = self._get("/v1/realtime", {})
        if not isinstance(body, list):
            raise ProviderRequestError("中心 /v1/realtime 应返回数组")
        return body

    def get_realtime_indices(self, symbols: list[str]) -> list[dict] | None:
        """指数实时快照。全市场快照不含指数, 中心走独立端点转上游的指数端点。

        必须实现: quote_service 用 ``getattr(provider, "get_realtime_indices")``
        鸭子类型探测, 缺这个方法时指数缓存恒空 —— 盘中侧栏指数退化成上一交易日
        收盘, kline_index_enriched 也不再更新 (指数监控规则与偏离值列随之失效)。

        返回 None 与 [] 语义不同: None = 拉取失败, 上层保留上轮缓存; [] = 确实没
        数据。中心 503 (上游未配置) 属前者。
        """
        wanted = [s for s in symbols if s]
        if not wanted:
            return []
        try:
            body = self._get("/v1/index_realtime", {"symbols": ",".join(wanted)})
        except ProviderRequestError as e:
            logger.warning("center 指数实时快照失败, 保留上轮缓存: %s", e)
            return None
        if not isinstance(body, list):
            logger.warning("center /v1/index_realtime 应返回数组, 实际 %s", type(body).__name__)
            return None
        return body

    def get_depth_batch(self, symbols: list[str]) -> dict[str, dict]:
        """五档盘口, 按 symbol 键。把上游两种形状统一成 asks/bids + 量序列。"""
        if not symbols:
            return {}
        body = self._get("/v1/depth5", {"symbols": ",".join(symbols)})
        if not isinstance(body, dict):
            raise ProviderRequestError("中心 /v1/depth5 应返回对象")
        out: dict[str, dict] = {}
        for symbol, raw in body.items():
            if not isinstance(raw, dict):
                continue
            # 内置源给 bid_prices/ask_prices 分开的平铺价, 通用 HTTP 源给
            # [[价,量],...]; 两种都收, 统一成同一形状给 depth_service。
            asks = raw.get("asks") or _zipped(raw.get("ask_prices"), raw.get("ask_volumes"))
            bids = raw.get("bids") or _zipped(raw.get("bid_prices"), raw.get("bid_volumes"))
            entry = {
                "asks": asks,
                "bids": bids,
                "ask_volumes": raw.get("ask_volumes") or [lv[1] for lv in asks],
                "bid_volumes": raw.get("bid_volumes") or [lv[1] for lv in bids],
            }
            if raw.get("timestamp") is not None:
                entry["timestamp"] = raw["timestamp"]
            out[str(symbol)] = entry
        return out

    # ---- financial ----
    def get_financials(
        self, table: str, symbols: list[str], latest_only: bool = True,
    ) -> pl.DataFrame:
        """财务表。中心存全量历史, latest_only 不参与请求 —— 多返回是超集, 不失真。

        ponytail: 中心不按报告期裁剪; 客户端只写表不依赖行数上限。若将来表变大
        到影响同步耗时, 在中心侧加 periods 参数, 而不是在这里过滤。
        """
        if not symbols:
            return pl.DataFrame()
        # 先试整文件 (每表几 MB), 失败再逐页 JSON。
        from app.services.workload import workload

        workload.record("bulk.files.financial", "request")
        df = self._fetch_single_file("financial", table=table)
        workload.record(
            "bulk.files.financial", "completed" if df is not None else "fallback",
        )
        if df is not None:
            if df.is_empty() or "symbol" not in df.columns:
                return pl.DataFrame()
            return df.filter(pl.col("symbol").is_in(set(symbols)))
        rows = self._rows("/v1/financial", {"table": table, "symbols": ",".join(symbols)})
        if not rows:
            return pl.DataFrame()
        # infer_schema_length=None: 财务表宽且稀疏, 某指标列在前 100 行可能全是 null,
        # 默认采样式会推断成 Null dtype, 之后出现数值就抛
        # "could not append value ... to the builder" 整表丢弃 (metrics 因此恒为 0 行)。
        return pl.DataFrame(rows, infer_schema_length=None)

    # ---- instruments ----
    _INSTRUMENT_EXT = (
        "listing_date", "total_shares", "float_shares", "tick_size",
        "limit_up", "limit_down",
    )
    # 数值列: 中心用 Go 的 json.Marshal 序列化 float64, 整数值会输出成 "96730934"
    # (没有小数点), 客户端 json 解析成 int → polars 把整列推断成 Int64 →
    # 股本小数点被截断 (19405684418.186436 → 19405684418), 且列类型和既有
    # instruments.parquet (DOUBLE) 不一致。这里显式定型。
    _INSTRUMENT_NUM = frozenset({"total_shares", "float_shares", "tick_size",
                                 "limit_up", "limit_down"})

    def get_instruments(self, asset_type: str = "stock") -> list[dict]:
        """标的维表。中心扁平 13 列 → provider 契约的 ext 嵌套形状。

        只搬中心真实给出的字段: limit_up/limit_down 在中心 parquet 里是未填充的
        NULL 列, 不搬 —— 免得下游把「中心没算」当成「中心算过、值为空」。

        可空列 (listing_date / tick_size / 股本) 中心侧 NULL 就不在 JSON 里出现,
        这里也不能补空值: instrument_sync._preserve_share_fields 只补「缺失」,
        补成 ""/0 会覆盖本地已有值 —— 本机维表 listing_date 有 2655 行、tick_size
        有 2910 行本来就是 NULL, 中心不该把它们说成不存在。
        """
        rows = self._rows("/v1/instruments", {"asset_type": asset_type})
        out: list[dict] = []
        for row in rows:
            ext = {}
            for k in self._INSTRUMENT_EXT:
                v = row.get(k)
                # 空字符串同样是「没有」—— 有的源拿空串表示未知
                if v is None or v == "":
                    continue
                ext[k] = float(v) if k in self._INSTRUMENT_NUM else v
            out.append({
                "symbol": row.get("symbol"),
                "name": row.get("name"),
                "code": row.get("code"),
                "exchange": row.get("exchange"),
                "region": row.get("region"),
                # 指数/ETF 窄表只有 asset_type，没有 type 列；回填让下游 _flatten 拿到正确类型。
                "type": row.get("type") or row.get("asset_type"),
                "ext": ext,
            })
        return out

    # ---- 设置页试拉 / 裸代码补全 / 交易日 ----
    def test_dataset(self, dataset: str, symbols: list[str] | None = None) -> dict:
        """设置页「试拉」：真连中心取一小段，把行数/列/预览回给 UI。"""
        from app.market_time import cn_now

        syms = [s for s in (symbols or [])][:3] or ["600519.SH"]
        try:
            if dataset == "realtime":
                recs = self.get_realtime()
                return {"provider": self.name, "dataset": dataset, "rows": len(recs),
                        "columns": list(recs[0].keys()) if recs else [],
                        "preview": recs[:5],
                        **({} if recs else {"error": "中心实时快照 0 条"})}
            if dataset == "instruments":
                rows = self.get_instruments("stock")
                return {"provider": self.name, "dataset": dataset, "rows": len(rows),
                        "columns": list(rows[0].keys()) if rows else [], "preview": rows[:5]}
            if dataset == "daily":
                df = self.get_daily(syms, cn_now() - timedelta(days=30), cn_now())
            elif dataset == "adj_factor":
                df = self.get_adj_factors(syms, cn_now() - timedelta(days=365), cn_now())
            elif dataset == "minute":
                end = cn_now()
                df = self.get_minute(syms, end - timedelta(days=3), end)
            elif dataset == "full_minute":
                df = self.get_intraday_batch(syms, count=3)
            else:
                return {"provider": self.name, "dataset": dataset, "rows": 0,
                        "error": f"中心未接入 {dataset} 数据集"}
        except ProviderRequestError as e:
            return {"provider": self.name, "dataset": dataset, "rows": 0, "error": str(e)}
        head = df.head(5).to_dicts()
        for row in head:  # date/datetime → ISO，保证 JSON 可序列化
            for k, v in list(row.items()):
                if isinstance(v, (date, datetime)):
                    row[k] = v.isoformat()
        return {"provider": self.name, "dataset": dataset, "rows": df.height,
                "columns": df.columns, "preview": head}

    def resolve_symbols(self, codes: list[str]) -> dict[str, str]:
        """裸代码（600519）→ 带后缀符号（600519.SH）。

        中心不提供代码表别名解析接口；用股票维表（symbol 已是带后缀）建
        「纯数字 code → symbol」映射。取不到维表返回 {}，调用方按「补全失败」跳过。
        """
        want = {str(c) for c in codes if c and "." not in str(c)}
        if not want:
            return {}
        out: dict[str, str] = {}
        for row in self.get_instruments("stock"):
            sym = row.get("symbol") or ""
            code = row.get("code") or ""
            if code in want and sym:
                out.setdefault(code, sym)
        return out

    def trading_days(self) -> set | None:
        """近一年交易日集合 —— 读中心 /v1/trading_calendar 的 ``days``。

        中心 ingest 每日落一份整年日历; 拿不到就返回 None, 让调用方走分钟 K /
        工作日近似兜底, 不臆造一份日历。
        """
        try:
            body = self._get("/v1/trading_calendar", {})
        except ProviderRequestError:
            return None
        if not isinstance(body, dict):
            return None
        days = body.get("days")
        if isinstance(days, list) and days:
            try:
                return {date.fromisoformat(str(d)) for d in days}
            except ValueError:
                pass
        today = body.get("today")
        verdict = body.get("is_trading_day")
        if not today or verdict is None:
            return None
        # 契约是「近期交易日集合」，调用方用 `now.date() in days` 判定。
        # 中心只有今天一天的判定：交易日 → {今天}；非交易日 → 一个绝不含今天的
        # 哨兵（不能返回空集，否则调用方 `if days else None` 会误判成「未知」）。
        return {date.fromisoformat(today)} if verdict else {date(1970, 1, 1)}

    # ---- 特色数据 (非路由) ----
    def dragon_tiger(self, board_type: str = "all", date: str | None = None) -> dict:
        """龙虎榜原始容器 —— 读中心预抓好的 /v1/dragon_tiger。

        中心已按交易日盘后抓三榜并存一份, 这里不再带 board_type/date 参数
        (中心只保留最近一份)。返回结构与扶摇 data 容器一致。
        """
        body = self._get("/v1/dragon_tiger", {})
        return body if isinstance(body, dict) else {}

    def short_term_benchmark(self, date: str | None = None) -> dict:
        """短线风向标竞价基准 —— 读中心 /v1/auction_benchmark。"""
        body = self._get("/v1/auction_benchmark", {})
        return body if isinstance(body, dict) else {}

    def ext_board(self, board_id: str) -> list[dict]:
        """概念/行业成分表 —— 读中心 /v1/ext_board?id=...。"""
        body = self._get("/v1/ext_board", {"id": board_id})
        return body if isinstance(body, list) else []


def _split_symbols(symbols: str | list[str]) -> list[str]:
    """把标的串切成每批不超过 _SYMBOLS_PER_REQ 个的查询串。

    上限按 URL 长度定: 一个代码 9 字符 + 逗号, 1500 个约 15KB, 远低于常见
    8KB~32KB 的请求行限制里最保守的一档之外 —— 实际取 1000 个(~10KB)更稳,
    同时 5584 只全市场只需 6 个请求, 不会把中心打成小请求风暴。
    """
    seq = symbols.split(",") if isinstance(symbols, str) else list(symbols)
    return [
        ",".join(seq[i:i + _SYMBOLS_PER_REQ])
        for i in range(0, len(seq), _SYMBOLS_PER_REQ)
    ]


def _asset_param(asset_type: str | None) -> dict:
    """asset_type → 中心查询参数。stock 缺省不传（保持旧客户端行为不变）。

    非 stock 的资产编码进 URL 的 ``asset=`` —— 中心把资产维度翻译成内部数据集名，
    `daily?asset=index` 走指数量、`adj_factor?asset=etf` 走 ETF 因子。传一个中心
    不支持的资产会 400（fail-closed），不会静默回落到股票。
    """
    if not asset_type or asset_type == "stock":
        return {}
    return {"asset": asset_type}


def _canonical_dataset(dataset: str, asset_type: str | None) -> str:
    """(dataset, asset_type) → 中心内部规范数据集名。

    整分区路径 (中心 /v1/files 与从属 /api/node/files) 都以内部名为准:
    ETF 日K = daily_etf, ETF 分钟 = minute_etf, 指数日K = daily_index。
    其余 (stock 日K/分钟、指数分钟) 原样。指数分钟是中心按 symbol 现拉的瞬态
    数据, 没有全市场日期分区, 这里保持 "minute_index" 无对应做种目录, 由调用方
    的 404 自然回落 — 不会串到股票分钟。
    """
    a = asset_type or "stock"
    if a == "stock":
        return dataset
    if dataset == "daily":
        return {"etf": "daily_etf", "index": "daily_index"}.get(a, dataset)
    if dataset == "minute":
        return {"etf": "minute_etf", "index": "minute_index"}.get(a, dataset)
    return dataset


def _zipped(prices, volumes) -> list[list[float]]:
    """两个平行数组 → [[价, 量], ...]; 任一缺失或长度不齐按较短的一端截断。"""
    if not isinstance(prices, (list, tuple)) or not isinstance(volumes, (list, tuple)):
        return []
    return [[p, v] for p, v in zip(prices, volumes, strict=False)]
