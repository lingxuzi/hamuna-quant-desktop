"""中心服务的本机取数端点 —— 只给同机的 Go 分发进程用, 不对外。

Go 侧的 ``/v1/realtime`` 与 ``/v1/depth5`` 反向代理到这里; 历史数据 (daily /
minute / adj_factor / instruments / financial) 由 Go 直接读 parquet, 不走本模块。
所以这里只有「只存在于内存、无法从 parquet 重放」的两个实时快照。

安全两道:
  1. 路径加进 auth 中间件的白名单 —— Go 进程没有会话 cookie, 否则一律 401。
  2. 本模块自己按 peer 地址校验: 非本机/内网访问一律 403。
另: /api/internal 不在 api_gateway 的规则表里, 持 API Token 调用会被 403,
不会进入开放面 (tests/test_openapi_contract.py 的冻结集合也不含它)。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from app.api.auth import _client_ip
from app.services import mirror_source
from app.services.api_gateway import is_local_network

router = APIRouter(prefix="/api/internal", tags=["internal"])


def _local_only(request: Request) -> None:
    if not is_local_network(_client_ip(request)):
        raise HTTPException(status_code=403, detail="该端点仅限本机/内网调用")


@router.get("/quote-raw")
def quote_raw(request: Request) -> list[dict]:
    """全市场实时快照 (provider 契约形状: change_pct/turnover_rate 小数制)。"""
    _local_only(request)
    return mirror_source.read_realtime()


@router.get("/index-quote-raw")
def index_quote_raw(request: Request, symbols: str = "") -> list[dict]:
    """指数实时快照 (全市场快照不含指数, 由源的独立端点补)。"""
    _local_only(request)
    syms = [s.strip() for s in symbols.split(",") if s.strip()]
    return mirror_source.read_index_realtime(syms)

@router.get("/depth-raw")
def depth_raw(request: Request, symbols: str = "") -> dict:
    """五档盘口, 按 symbol 键的字典 (契约同 provider.get_depth_batch)。"""
    _local_only(request)
    syms = [s.strip() for s in symbols.split(",") if s.strip()]
    return mirror_source.read_depth5(syms)
