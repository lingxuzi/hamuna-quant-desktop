"""盘前外围 + 跨资产 + 宏观 → ``data/premarket.json``。

四路并发, 总耗时 ≈ FRED 的 3s:
  1. eltdx 扩展行情 0.15s —— 美股 6 指数 / 龙头股 / 期指 / 美债
  2. 腾讯 qt.gtimg.cn GBK —— 兜底 + 恒生/欧洲   [3]=现价 [4]=昨收 [30]=时间 [32]=涨跌%
  3. 新浪 hq.sinajs.cn GBK, **必须带 Referer 否则 403** —— 跨资产兜底
     期货型(15段): [0]=最新 [7]=昨收 [6]=时间 [12]=日期
     汇率型(>=11段): [1]=最新 [5]=昨收 [0]=时间 [10]=涨跌%
  4. FRED fredgraph.csv —— VIX / 10Y / 日经225 (eltdx 只有期指没有指数; VIX 谁都没有)
     对 HTTP/2 偶发 INTERNAL_ERROR, 必须走 httpx 默认协议; curl --http1.1 会挂住。

★ 为什么全搬 ingest: 这些是**外部取数**, 客户端直连会让每个部署实例各打一遍
外网, 且腾讯/新浪在国内边缘节点上的可用性因人而异 —— 中心一份, 全员共享。
客户端 ``premarket.py`` 改成读 ``/v1/premarket`` 原文透传, 不再直连。

★ 与 backend 的口径必须逐字一致 (``health`` 的 key 名、``markets`` 的 key 命名、
``state`` 取值)。这些 field 被前端直接渲染, 改了就是前端白屏。
"""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import httpx

from ingest.clock import cn_now, cn_today
from ingest.live import us_overnight
from ingest.store import write_json

logger = logging.getLogger(__name__)

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
# FRED 对完整浏览器 UA 走慢通道 (实测稳定 10s+ 超时), 短 UA 反而 1-2s 返回。
_FRED_UA = "hquant-premarket/1.0"
SINA_REFERER = "https://finance.sina.com.cn"
_TIMEOUT = 12.0
_FRED_TTL_S = 900.0  # VIX/10Y/日经都是日频, 15 分钟内重抓没有意义
_fred_cache: dict[str, tuple[float, float | None]] = {}

# 腾讯: 只留内置源给不了的两个, 其余作为内置源挂掉时的兜底。
TENCENT_MARKETS = (
    # (腾讯代码, 展示名, 地区, kind)
    ("usINX", "标普 500", "美国", "index"),
    ("usIXIC", "纳斯达克", "美国", "index"),
    ("usDJI", "道琼斯", "美国", "index"),
    ("hkHSI", "恒生指数", "中国香港", "index"),
    ("usVGK", "欧洲股票 ETF", "欧洲（美股代理）", "ETF proxy"),
)

# 内置源代码 → 统一 key。沿用腾讯命名, 前端 _WATCH_KEYS 依赖它。
EASYTDX_INDEX_KEYS = {
    "A_SPX": "usINX", "A_IXIC": "usIXIC", "A_DJI": "usDJI",
    "A_NDX": "usNDX", "A_SOX": "usSOX", "A_HXC": "usHXC",
}

SINA_ASSETS = (
    # (新浪代码, 展示名, role, format)
    ("hf_CHA50CFD", "富时中国 A50 期货", "scored", "future"),
    ("fx_susdcnh", "美元兑离岸人民币", "scored", "fx"),
    ("DINIW", "美元指数", "scored", "fx"),
    ("hf_GC", "COMEX 黄金", "context", "future"),
    ("hf_CL", "WTI 原油", "context", "future"),
)

FRED_SERIES = ("VIXCLS", "DGS10", "NIKKEI225")


# ── 解析 ──────────────────────────────────────────────────────────────

def _fnum(raw) -> float | None:
    try:
        v = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return v if v == v and v not in (float("inf"), float("-inf")) else None


def parse_tencent(text: str) -> list[dict]:
    """腾讯行情文本 → 市场行。字段缺失或价格为 0 的行丢弃。"""
    out: list[dict] = []
    meta = {k: (name, region, kind) for k, name, region, kind in TENCENT_MARKETS}
    for line in text.splitlines():
        key = line.split("=", 1)[0].strip().removeprefix("v_")
        if key not in meta:
            continue
        payload = line.split('="', 1)
        if len(payload) < 2:
            continue
        f = payload[1].rstrip('";\n').split("~")
        close = _fnum(f[3]) if len(f) > 3 else None
        prev = _fnum(f[4]) if len(f) > 4 else None
        if not close:
            continue
        name, region, kind = meta[key]
        pct = _fnum(f[32]) if len(f) > 32 else None
        if pct is None and prev:
            pct = (close / prev - 1) * 100
        out.append({
            "key": key, "name": name, "region": region, "kind": kind,
            "close": close, "previous_close": prev,
            "pct": round(pct, 2) if pct is not None else None,
            "quote_time": (f[30] if len(f) > 30 else None) or None,
            "state": "fresh",
        })
    return out


def parse_sina(text: str) -> list[dict]:
    """新浪行情文本 → 跨资产行。按 format 取不同字段偏移。"""
    out: list[dict] = []
    meta = {k: (name, role, fmt) for k, name, role, fmt in SINA_ASSETS}
    for line in text.splitlines():
        key = line.split("=", 1)[0].strip()
        key = key.removeprefix("var hq_str_h_").removeprefix("var hq_str_")
        if key not in meta:
            continue
        payload = line.split('="', 1)
        if len(payload) < 2:
            continue
        f = payload[1].rstrip('";\n').split(",")
        if len(f) < 8:
            continue
        name, role, fmt = meta[key]
        if fmt == "future":
            close, prev = _fnum(f[0]), _fnum(f[7])
            tstamp, dstr = f[6], f[12] if len(f) > 12 else ""
        else:
            close, prev, tstamp = _fnum(f[1]), _fnum(f[5]), f[0]
            dstr = f[-1] if f[-1][:4].isdigit() else ""
            if len(f) > 10:
                pct_raw = _fnum(f[10])
                if pct_raw is not None:
                    out.append({
                        "key": key, "name": name, "role": role,
                        "close": close, "previous_close": prev,
                        "pct": round(pct_raw, 2),
                        "quote_time": f"{dstr} {tstamp}".strip() or None,
                        "state": "fresh",
                    })
                    continue
        if not close:
            continue
        pct = (close / prev - 1) * 100 if prev else None
        out.append({
            "key": key, "name": name, "role": role,
            "close": close, "previous_close": prev,
            "pct": round(pct, 2) if pct is not None else None,
            "quote_time": f"{dstr} {tstamp}".strip() or None,
            "state": "fresh",
        })
    return out


def parse_fred_csv(text: str) -> float | None:
    """FRED CSV → 最后一个有效数值。缺失值在 CSV 里写作 '.'。"""
    last = None
    for line in text.splitlines()[1:]:
        parts = line.split(",")
        if len(parts) < 2:
            continue
        v = _fnum(parts[1])
        if v is not None:
            last = v
    return last


# ── 抓取 ──────────────────────────────────────────────────────────────

def _get(client: httpx.Client, url: str, referer: str | None = None,
         encoding: str = "utf-8", ua: str | None = None) -> str:
    headers = {"User-Agent": ua or UA}
    if referer:
        headers["Referer"] = referer
    r = client.get(url, headers=headers)
    r.raise_for_status()
    return r.content.decode(encoding, "replace")


def _fetch_fred(client: httpx.Client, series: str) -> float | None:
    t = time.monotonic()
    hit = _fred_cache.get(series)
    if hit and (t - hit[0]) < _FRED_TTL_S:
        return hit[1]
    start = (cn_today() - timedelta(days=40)).isoformat()
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series}&cosd={start}"
    val = parse_fred_csv(_get(client, url, ua=_FRED_UA))
    if val is not None:  # 失败不缓存, 下一轮重试
        _fred_cache[series] = (t, val)
    return val


def _overnight_markets(over: dict) -> list[dict]:
    """内置源结果 → markets 行。key 沿用腾讯命名, 状态标 eltdx。"""
    out: list[dict] = []
    for row in over.get("indices") or []:
        key = EASYTDX_INDEX_KEYS.get(row["code"])
        if not key:
            continue
        out.append({
            "key": key, "name": row["name"], "region": row.get("region") or "美国",
            "kind": "index", "close": row["close"],
            "previous_close": row.get("previous_close"), "pct": row.get("pct"),
            "quote_time": over.get("as_of"), "state": "fresh",
        })
    # 期指也进 markets, 用独立 key 单独展示, 不打分
    for row in over.get("futures") or []:
        out.append({
            "key": f"future:{row['code']}", "name": row["name"], "region": "期指",
            "kind": "future", "close": row["close"],
            "previous_close": row.get("previous_close"), "pct": row.get("pct"),
            "quote_time": over.get("as_of"), "state": "fresh",
        })
    return out


def fetch_all() -> dict:
    """四路并发取数。任一源失败 → 该组为空记 missing, 不抛。

    returns 的 ``health`` key 名 (eltdx/tencent/sina/fred/nikkei) 是前端约定,
    与 backend 逐字一致。
    """
    macro: dict[str, float | None] = {"vix": None, "us10y": None}
    health = {
        "eltdx": "missing", "tencent": "missing", "sina": "missing",
        "fred": "missing", "nikkei": "missing",
    }

    with (
        httpx.Client(timeout=_TIMEOUT, follow_redirects=True) as client,
        ThreadPoolExecutor(max_workers=4) as ex,
    ):
        futs = {
            "tencent": ex.submit(lambda: parse_tencent(_get(
                client,
                f"https://qt.gtimg.cn/q={','.join(k for k, *_ in TENCENT_MARKETS)}",
                encoding="gbk"))),
            "sina": ex.submit(lambda: parse_sina(_get(
                client,
                f"https://hq.sinajs.cn/list={','.join(k for k, *_ in SINA_ASSETS)}",
                SINA_REFERER, "gbk"))),
            "vix": ex.submit(_fetch_fred, client, "VIXCLS"),
            "us10y": ex.submit(_fetch_fred, client, "DGS10"),
            "nikkei": ex.submit(_fetch_fred, client, "NIKKEI225"),
        }
        over = us_overnight.fetch_overnight()
        results: dict[str, object] = {}
        for name, fut in futs.items():
            try:
                results[name] = fut.result()
            except Exception as e:  # noqa: BLE001
                logger.debug("盘前数据源 %s 拉取失败: %s", name, e)
                results[name] = None

    # 美股指数: 内置源行优先, 缺的 key 用腾讯补
    markets = _overnight_markets(over) if over else []
    if over:
        health["eltdx"] = (
            "fresh" if len(over.get("indices") or []) == len(us_overnight.US_INDICES)
            else "partial"
        )
    have = {m["key"] for m in markets}
    tencent_rows = results.get("tencent") or []
    missing = [m for m in tencent_rows if m["key"] not in have]
    if tencent_rows:
        health["tencent"] = (
            "fresh" if len(tencent_rows) == len(TENCENT_MARKETS) else "partial"
        )
    markets = [*markets, *missing]

    cross = results.get("sina") or []
    if cross:
        health["sina"] = "fresh" if len(cross) == len(SINA_ASSETS) else "partial"

    vix, us10y, n225 = results.get("vix"), results.get("us10y"), results.get("nikkei")
    # 美债 10Y: 内置源有就用它 (比 FRED 的日频快得多)
    ez10y = (over or {}).get("us10y")
    macro["vix"] = vix
    macro["us10y"] = ez10y if ez10y is not None else us10y
    macro["nikkei225"] = n225
    if vix is not None and macro["us10y"] is not None:
        health["fred"] = "fresh"
    elif vix is not None or macro["us10y"] is not None:
        health["fred"] = "partial"
    if n225 is not None:
        health["nikkei"] = "fresh"

    if n225 is not None:
        markets = [*markets, {
            "key": "N225", "name": "日经 225", "region": "日本", "kind": "index",
            "close": n225, "previous_close": None, "pct": None,
            "quote_time": None, "state": "stale"}]

    return {
        "markets": markets,
        "cross_assets": cross,
        "macro": macro,
        "health": health,
        "as_of": cn_now().strftime("%Y-%m-%d %H:%M"),
        "us": over,
    }


def run_once(data_dir: Path, previous: dict | None = None) -> dict | None:
    """拉一次并落盘。失败保留上轮文件并标 ``stale`` (客户端拿旧值不拿空)。"""
    try:
        payload = fetch_all()
    except Exception as e:  # noqa: BLE001
        logger.warning("盘前快照拉取失败: %s", e)
        if previous is not None:
            stale = dict(previous)
            stale["stale"] = True
            return stale
        return None
    payload.setdefault("stale", False)
    write_json(payload, data_dir / "premarket.json")
    return payload