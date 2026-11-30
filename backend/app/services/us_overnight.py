"""美股夜盘环境 — 从团队数据中心取 (中心 /v1/us_overnight, ingest 侧用 eltdx.ex 抓并落盘)。

客户端不再直连 eltdx 扩展市场 (7727), 改为向中心要预抓好的 JSON。数据结构与中心
ingest 的 us_overnight.json 逐字一致 (indices/leaders/futures/treasuries/us10y/as_of/source),
中心未产出该文件时 404 → 本函数返回 None, 由 premarket 回退腾讯/新浪。

VIX 不在其中 (中心也不供), 仍走 FRED。腾讯仍负责恒生指数与欧洲股票 ETF。

失败一律返回 None, 由 premarket 回退腾讯/新浪, 绝不抛给调用方。
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

# (代码, 展示名, 地区)
US_INDICES: tuple[tuple[str, str, str], ...] = (
    ("A_SPX", "标普 500", "美国"),
    ("A_IXIC", "纳斯达克综合", "美国"),
    ("A_DJI", "道琼斯", "美国"),
    ("A_NDX", "纳斯达克 100", "美国"),
    ("A_SOX", "费城半导体", "美国"),
    ("A_HXC", "纳指金龙中国", "美国（中概）"),
)

# 龙头股 — 夜盘情绪的实际载体, 指数涨幅被几只大票决定
US_LEADERS: tuple[tuple[str, str], ...] = (
    ("NVDA", "英伟达"),
    ("AAPL", "苹果"),
    ("MSFT", "微软"),
    ("TSLA", "特斯拉"),
    ("META", "Meta"),
    ("GOOGL", "谷歌 A"),
    ("AMZN", "亚马逊"),
)

# 期指连续合约: 比现货更早反映次日方向
FUTURES: tuple[tuple[str, str], ...] = (
    ("CNY0", "富时中国 A50 期指"),
    ("NK0Y", "日经 225 期指"),
)

# 美债收益率 (单位 %, 不是价格)
TREASURIES: tuple[tuple[str, str], ...] = (
    ("8_ATY", "美国 10 年期国债"),
    ("8_ATSY", "美国 2 年期国债"),
)

def close() -> None:
    """兼容既有 shutdown 钩子 (连接已移到中心 ingest, 客户端无需释放)。"""


def fetch_overnight() -> dict | None:
    """向中心取美股夜盘 JSON。中心未产出 (404) 或请求失败返回 None。

    返回结构与中心 ingest 的 us_overnight.json 一致; 调用方 (premarket) 按
    indices/leaders/futures/treasuries/us10y/as_of/source 消费。
    """
    from app.plugins.center.provider import CenterProvider, ProviderRequestError

    try:
        payload = CenterProvider()._get("/v1/us_overnight", {})
    except ProviderRequestError as e:
        logger.debug("中心美股夜盘不可用: %s", e)
        return None
    if not isinstance(payload, dict):
        return None
    return payload
