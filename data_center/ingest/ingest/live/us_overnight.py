"""美股夜盘 → ``data/us_overnight.json``。

走 eltdx 扩展市场通道 (``eltdx.ex.MacExClient``, 端口 7727), 一次全量 0.15s。
比腾讯+新浪快一个数量级, 且能拿到腾讯没有的费城半导体与纳指金龙中国。

★ 频度: 每 30s 一轮。夜盘数字几分钟才变一次, 30s 是「客户端刷新感知 +
上游负载」的折中。落盘走 ``write_json`` 的内容比对 —— 内容没变不写文件,
中心才不会每 30s 因为 mtime 变化白重建一次快照。

★ 失败返回 None, 保留上一次成功的 JSON (客户端拿到的是「旧但可用」而不是空)。
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path

from ingest.clock import cn_now
from ingest.store import write_json

logger = logging.getLogger(__name__)

# (代码, 展示名, 地区)
US_INDICES = (
    ("A_SPX", "标普 500", "美国"),
    ("A_IXIC", "纳斯达克综合", "美国"),
    ("A_DJI", "道琼斯", "美国"),
    ("A_NDX", "纳斯达克 100", "美国"),
    ("A_SOX", "费城半导体", "美国"),
    ("A_HXC", "纳指金龙中国", "美国（中概）"),
)

# 龙头股 —— 夜盘情绪的实际载体, 指数涨幅被几只大票决定
US_LEADERS = (
    ("NVDA", "英伟达"), ("AAPL", "苹果"), ("MSFT", "微软"), ("TSLA", "特斯拉"),
    ("META", "Meta"), ("GOOGL", "谷歌 A"), ("AMZN", "亚马逊"),
)

# 期指连续合约: 比现货更早反映次日方向
FUTURES = (("CNY0", "富时中国 A50 期指"), ("NK0Y", "日经 225 期指"))

# 美债收益率 (单位 %, 不是价格)
TREASURIES = (("8_ATY", "美国 10 年期国债"), ("8_ATSY", "美国 2 年期国债"))

_lock = threading.Lock()
_client = None


def _get_client():
    global _client
    if _client is not None:
        return _client
    from eltdx.ex.mac_client import MacExClient

    client = MacExClient.from_best_host()
    client.connect()
    _client = client
    return client


def close() -> None:
    global _client
    with _lock:
        if _client is not None:
            try:
                _client.close()
            except Exception as e:  # noqa: BLE001
                logger.debug("eltdx.ex 关闭异常: %s", e)
            _client = None


def _pct(close: float | None, prev: float | None) -> float | None:
    # close<=0 是「当期尚未成交」的哨兵值, 不能当价格用
    if close is None or close <= 0 or not prev:
        return None
    return round((close / prev - 1) * 100, 2)


def _rows(client, market: str, specs) -> list[dict]:
    """批量报价 → 归一化行。价格缺失的标的跳过。

    eltdx.ex 形状: goods_quotes 收 [(int market, code)], 返回 MacQuoteField,
    价格在 ``.fields`` 字典里 (键名 pre_close/open/high/low/close)。
    """
    from eltdx.ex.enums import ExMarket

    mkt = int(getattr(ExMarket, market))
    quotes = client.goods_quotes([(mkt, code) for code, *_ in specs])
    if not quotes:
        return []
    by_code = {q.code: q for q in quotes}
    out: list[dict] = []
    for spec in specs:
        code, name = spec[0], spec[1]
        q = by_code.get(code)
        f = getattr(q, "fields", None) if q is not None else None
        # close<=0 = 该指数当期无成交 (上游仍回 pre_close, 拿它算涨跌会得 -100%)
        if not f or not f.get("close") or f["close"] <= 0:
            continue
        out.append({
            "code": code, "name": name,
            "close": float(f["close"]), "previous_close": f.get("pre_close"),
            "open": f.get("open"), "high": f.get("high"), "low": f.get("low"),
            "pct": _pct(f.get("close"), f.get("pre_close")),
        })
    return out


def fetch_overnight() -> dict | None:
    """一次拿全美股夜盘。任一环节失败返回 None (保留上一轮落盘文件)。"""
    with _lock:
        try:
            client = _get_client()
            indices = _rows(client, "INTL_INDEX", US_INDICES)
            for row in indices:
                for code, _name, region in US_INDICES:
                    if code == row["code"]:
                        row["region"] = region
                        break
            leaders = _rows(client, "US_STOCK", US_LEADERS)
            futures = _rows(client, "INTL_INDEX", FUTURES)
            treasuries = _rows(client, "MACRO_INDICATOR", TREASURIES)
        except Exception as e:  # noqa: BLE001
            logger.debug("eltdx 美股夜盘拉取失败: %s", e)
            global _client
            _client = None  # 连接可能已坏, 下次重建
            return None

    us10y = next((t["close"] for t in treasuries if t["code"] == "8_ATY"), None)
    return {
        "indices": indices,
        "leaders": leaders,
        "futures": futures,
        "treasuries": treasuries,
        "us10y": us10y,
        "as_of": cn_now().strftime("%Y-%m-%d %H:%M"),
        "source": "eltdx",
    }


def run_once(data_dir: Path) -> bool:
    """拉一次并落盘。返回是否写入了新内容。"""
    payload = fetch_overnight()
    if payload is None:
        return False
    out = data_dir / "us_overnight.json"
    before = out.stat().st_mtime_ns if out.exists() else 0
    write_json(payload, out)
    changed = (out.stat().st_mtime_ns if out.exists() else 0) != before
    if changed:
        logger.info("us_overnight: %d 指数 / %d 龙头", len(payload["indices"]), len(payload["leaders"]))
    return changed