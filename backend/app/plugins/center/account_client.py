"""数据中心账号客户端 —— 客户端登录页转发到中心 ``/v1/account/*``。

为什么单独一个模块而不是复用 provider 的连接池: 登录/注册是低频、短超时、
要拿到明确的错误分类 (密码错 vs 中心不可达要区分给用户看), 而 provider 的
连接池是「大响应 + 长超时」的数据面。

返回: 成功返回中心下发的明文 API Key。调用方负责落盘 (secrets_store)。
错误: 统一抛 CenterAuthError, kind 决定 HTTP 状态映射。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx

from app.plugins.center.provider import center_url

logger = logging.getLogger(__name__)

# 登录是人在等, 5s 足够; 超时说明中心不可达, 越快失败越好。
_TIMEOUT = httpx.Timeout(connect=3.0, read=6.0, write=6.0, pool=3.0)

# kind → 语义。客户端 api 层据此选状态码, 不泄露中心内部错误串。
KIND_UNAUTHORIZED = "unauthorized"   # 账号/密码错
KIND_REVOKED = "revoked"             # 账号被吊销
KIND_RATE_LIMITED = "rate_limited"   # 中心限流
KIND_UNAVAILABLE = "unavailable"     # 连不上中心
KIND_BAD_RESPONSE = "bad_response"   # 中心返回了非预期结构


class CenterAuthError(Exception):
    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message


@dataclass
class CenterAccount:
    username: str
    api_key: str


def _call(path: str, payload: dict) -> CenterAccount:
    base = center_url()
    if not base:
        raise CenterAuthError(KIND_UNAVAILABLE, "未配置数据中心地址 (CENTER_URL)")
    try:
        with httpx.Client(timeout=_TIMEOUT, follow_redirects=True) as client:
            resp = client.post(base + path, json=payload)
    except httpx.HTTPError as e:
        # 不把底层异常串直接回给前端, 但日志留全貌便于排查
        logger.warning("数据中心账号请求失败 %s: %s", path, e)
        raise CenterAuthError(KIND_UNAVAILABLE, "数据中心不可达, 请稍后重试") from e

    if resp.status_code == 200 or resp.status_code == 201:
        try:
            body = resp.json()
            username = str(body["username"])
            api_key = str(body["api_key"])
        except (ValueError, KeyError, TypeError) as e:
            raise CenterAuthError(KIND_BAD_RESPONSE, "数据中心响应格式异常") from e
        if not api_key:
            raise CenterAuthError(KIND_BAD_RESPONSE, "数据中心未下发凭证")
        return CenterAccount(username=username, api_key=api_key)

    # 错误响应解析: 中心统一 {"error": "..."}; 但登录/注册的 401 是「账号或密码错」
    if resp.status_code == 401:
        raise CenterAuthError(KIND_UNAUTHORIZED, "账号或密码错误")
    if resp.status_code == 403:
        # 区分吊销 / 邀请码 / 管理面拒绝 —— 中心在 error 文案里已经指明
        msg = _error_text(resp) or "访问被拒绝"
        if "吊销" in msg:
            raise CenterAuthError(KIND_REVOKED, msg)
        raise CenterAuthError(KIND_UNAUTHORIZED, msg)
    if resp.status_code == 429:
        raise CenterAuthError(KIND_RATE_LIMITED, "尝试过于频繁, 请稍后再试")
    if resp.status_code == 503:
        raise CenterAuthError(KIND_UNAVAILABLE, "数据中心账号功能未启用")
    raise CenterAuthError(KIND_BAD_RESPONSE, f"数据中心返回 {resp.status_code}")


def _error_text(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return ""
    if isinstance(body, dict):
        return str(body.get("error") or "")
    return ""


def login(username: str, password: str) -> CenterAccount:
    return _call("/v1/account/login", {"username": username, "password": password})


def register(username: str, password: str, invite_code: str = "") -> CenterAccount:
    return _call("/v1/account/register", {
        "username": username, "password": password, "invite_code": invite_code or "",
    })