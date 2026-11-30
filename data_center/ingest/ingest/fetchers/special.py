"""特色数据 fetcher: 龙虎榜 / 短线风向标 / 概念行业 → 中心 JSON 落盘。

这三类数据客户端不落 parquet、不参与能力路由, 而是复盘页/AI 上下文的
一次性 JSON。中心做法与 premarket/us_overnight 相同: 原样吐 JSON,
客户端 ``services.dragon_tiger`` 等直接消费 data 容器。

★ 与 backend 的分工: backend 的 services 层只做「按交易日回退 / 缓存 /
  收益 enrich」; 原始榜单抓取搬到中心, 客户端不再持有扶摇凭据。
"""

from __future__ import annotations

import logging
from datetime import date

from ingest import fuyao
from ingest.store import write_json

logger = logging.getLogger(__name__)

_BOARDS = ("all", "org", "hot_money")

def sync_dragon_tiger(client: fuyao.FuyaoClient, data_dir, day: date | None = None) -> dict:
    """三榜取齐 → data/dragon_tiger.json。任一榜失败整轮失败(不留半套)。"""
    payload: dict[str, dict] = {}
    for bt in _BOARDS:
        payload[bt] = client.dragon_tiger_list(bt, day.isoformat() if day else None)
    out = {"trade_date": payload["all"].get("trade_date"), **payload}
    write_json(out, data_dir / "dragon_tiger.json")
    return out

def sync_auction_benchmark(client: fuyao.FuyaoClient, data_dir, day: date | None = None) -> dict:
    """短线风向标 → data/auction_benchmark.json。"""
    payload = client.short_term_benchmark(day.isoformat() if day else None)
    write_json(payload, data_dir / "auction_benchmark.json")
    return payload

_TAG_BOARD = {"ext_gn_ths": ("cn_concept", ";"), "ext_hy_ths": ("industry", "-")}

def sync_board_membership(client: fuyao.FuyaoClient, data_dir) -> dict[str, int]:
    """概念/行业成分股 → data/ext_data/{id}/part.parquet (snapshot 模式)。

    反向聚合: 扶摇接口是「板块→股票」, 扩展表要「股票→板块名清单」,
    所以逐板块拉成分股后按股票聚合, 多个板块以分隔符拼接。
    列结构与 backend ``ext_presets`` 的出厂配方一致。
    """
    import polars as pl

    from ingest.store import atomic_write_parquet

    out: dict[str, int] = {}
    for cfg_id, (tag, sep) in _TAG_BOARD.items():
        col = "所属概念" if cfg_id == "ext_gn_ths" else "所属同花顺行业"
        boards = client.board_catalog(tag)
        names_by_symbol: dict[str, str] = {}
        label_by_symbol: dict[str, str] = {}
        for b in boards:
            thscode = str(b.get("thscode") or "")
            board_name = str(b.get("name") or "")
            if not thscode or not board_name:
                continue
            try:
                members = client.board_constituents(thscode)
            except fuyao.FuyaoError as e:
                logger.warning("板块 %s 成分股拉取失败: %s", thscode, e)
                continue
            for m in members:
                code = str(m.get("thscode") or "")
                if not code:
                    continue
                label_by_symbol.setdefault(code, str(m.get("name") or ""))
                prev = names_by_symbol.get(code)
                names_by_symbol[code] = f"{prev}{sep}{board_name}" if prev else board_name
        rows = [
            {
                "symbol": code,
                "code": code.split(".")[0],
                "股票代码": code,
                "股票简称": label_by_symbol.get(code, ""),
                col: names,
            }
            for code, names in names_by_symbol.items()
        ]
        if rows:
            atomic_write_parquet(pl.DataFrame(rows), data_dir / "ext_data" / cfg_id / "part.parquet")
        out[cfg_id] = len(rows)
    return out