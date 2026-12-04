"""节点做种端点 —— 把本机已落盘的分区原样服务给网段内的其它客户端。

P2P 方案 §3.1: 落盘即做种, 不需要「下载完成后注册」。这里只做两件事：
按 dataset/date 找到本地 parquet, 用与中心 `/v1/files` 相同的响应头下发。

为什么不复用中心那份 Go 代码: 中心是 Go + 只读数据目录; 客户端是 Python,
数据目录就是 repository 落盘的那个, 且要跟本地同步流程共享同一把写锁
(正在写的分区不能半截发出去)。

安全: 只对 EasyTier 网段 (10.144.0.0/16) 开放。不校验令牌 —— 网段本身
就是信任边界 (方案 §3.1 的选择), 但必须挡住非网段来源, 否则公网直接扫。
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response

from app.config import settings
from app.services.api_gateway import is_local_network

logger = logging.getLogger(__name__)

# include_in_schema=False: 这是节点间内部协议, 不是二开契约面。进了 OpenAPI 就会
# 触发 test_openapi_contract 快照变更, 并让外部调用方以为它是可依赖的稳定接口。
router = APIRouter(prefix="/api/node", tags=["node"], include_in_schema=False)

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# 可做种的数据集 → 相对 data_dir 的目录。dataset 名用中心内部名
# (daily/minute/daily_etf/minute_etf/daily_index), 与 /v1/files 的
# resolvePartition 及 ds_caps 全链路同一套词汇 —— 两种协议因此能对上。
# 只列「按日期分区」的; 全量单文件表 (除权/财务) 数据量小, 走中心直连更省事。
_SEED_DIRS = {
    "daily": ("kline_daily",),
    "minute": ("kline_minute",),
    "daily_etf": ("kline_etf_daily",),
    "minute_etf": ("kline_etf_minute",),
    "daily_index": ("kline_index_daily",),
}

# 仅网段内可访问。EasyTier 给客户端分的是 10.144.1.x, 中心 10.144.0.2。
_MESH_PREFIX = "10.144."


def _from_mesh(host: str | None) -> bool:
    return bool(host) and host.startswith(_MESH_PREFIX)


def _client_ip(request: Request) -> str | None:
    """取真实来源 IP。

    与 auth._client_ip 同一条规则: 只有当直连 peer 本身可信 (回环/内网) 时才采信
    X-Forwarded-For。反代场景下 request.client.host 是 127.0.0.1, 不还原就会把
    网段内的邻居误判成非网段而 403; 反过来无条件采信 XFF, 公网就能自报 `10.144.1.2`
    绕过网段闸门 —— 所以在网段判定这条信任边界上必须两条都成立。
    """
    direct = request.client.host if request.client else ""
    xff = request.headers.get("x-forwarded-for")
    if xff and direct and is_local_network(direct):
        return xff.split(",")[0].strip()
    return direct or None


def _partition_path(dataset: str, date: str) -> Path | None:
    dirs = _SEED_DIRS.get(dataset)
    if not dirs or not _DATE_RE.match(date):
        return None
    p = Path(settings.data_dir) / dirs[0] / f"date={date}" / "part.parquet"
    return p if p.is_file() else None


_hash_cache: dict[tuple[str, int, int], str] = {}


def _sha256(p: Path, st: os.stat_result) -> str:
    """分区内容哈希。按 (mtime, size) 缓存 —— 同一分区被多个邻居拉取时只读一遍。"""
    key = (str(p), st.st_mtime_ns, st.st_size)
    hit = _hash_cache.get(key)
    if hit:
        return hit
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    digest = h.hexdigest()
    _hash_cache.clear()  # 只留最新一个, 防止长期运行堆积路径
    _hash_cache[key] = digest
    return digest


@router.api_route("/files", methods=["GET", "HEAD"], include_in_schema=False)
def node_files(request: Request, dataset: str, date: str):
    """下发本机某数据集某日的整分区 parquet。

    HEAD 只回 200/404 + ETag，供客户端在候选节点上探测「有没有这天」。
    HEAD 不返回 X-Content-SHA256: 算哈希要读满整个分区，探测阶段每台候选都这么
    干一次，既慢又是纯 IO 浪费。哈希只在真正下载 (GET) 时给。
    """
    client = _client_ip(request)
    if not _from_mesh(client) and not is_local_network(client):
        raise HTTPException(status_code=403, detail="仅限网段内访问")

    p = _partition_path(dataset, date)
    if p is None:
        raise HTTPException(status_code=404, detail="本机没有该分区")

    st = p.stat()
    etag = f'"{st.st_mtime_ns}-{st.st_size}"'
    headers = {"ETag": etag, "Cache-Control": "public, max-age=86400, immutable"}
    if request.method == "HEAD":
        return FileResponse(p, media_type="application/octet-stream", headers=headers)

    # 条件请求: 同一天的分区内容不可变, 客户端已经校验过就直接 304 (不必算哈希)。
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})

    headers["X-Content-SHA256"] = _sha256(p, st)
    return FileResponse(p, media_type="application/octet-stream", headers=headers)


@router.api_route("/index", methods=["GET", "HEAD"], include_in_schema=False)
def node_index(request: Request, dataset: str):
    """本机有哪些日期。客户端用它减少无谓的 HEAD 探测。

    普通路由不会自动响应 HEAD (Starlette 只对显式 methods 生效, 测试实测 405),
    而 peer_source 的延迟排序正是用 HEAD 打这个端点 —— 必须显式声明。

    只回日期, 不回 sha256: 计算全部分区哈希要读满整个数据集, 探测阶段代价太高。
    """
    client = _client_ip(request)
    if not _from_mesh(client) and not is_local_network(client):
        raise HTTPException(status_code=403, detail="仅限网段内访问")

    dirs = _SEED_DIRS.get(dataset)
    if not dirs:
        raise HTTPException(status_code=404, detail="不支持的数据集")
    root = Path(settings.data_dir) / dirs[0]

    # HEAD 只用于测链路延迟, 不需要真扫目录 —— 支持该数据集且有目录就算活着。
    if request.method == "HEAD":
        if not root.is_dir():
            raise HTTPException(status_code=404, detail="本机没有该数据集")
        return Response(status_code=200)
    dates: list[str] = []
    if root.is_dir():
        for entry in os.scandir(root):
            if not entry.is_dir() or not entry.name.startswith("date="):
                continue
            d = entry.name[5:]
            if _DATE_RE.match(d) and os.path.isfile(os.path.join(entry.path, "part.parquet")):
                dates.append(d)
    dates.sort()
    return {"dataset": dataset, "dates": dates}
