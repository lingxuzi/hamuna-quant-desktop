"""账号客户端 —— 客户端登录/注册直接打公网 tracker (它自带账号库)。

为什么不再经过中心: 中心在家宽后面, 新装客户端还没入网时根本连不上它;
tracker 在公网、本来就要连 (心跳/候选), 账号面放一起少一条 bootstrap 链路、
少一处「中心不可达」的失败模式。中心只镜像账号库做数据面鉴权。

返回: 成功返回 api_key + 入网配置 (mesh)。调用方负责落盘 (secrets_store)。
错误: 统一抛 CenterAuthError, kind 决定 HTTP 状态映射。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

import httpx

logger = logging.getLogger(__name__)

# 登录是人在等, 5s 足够; 超时说明 tracker 不可达, 越快失败越好。
_TIMEOUT = httpx.Timeout(connect=3.0, read=6.0, write=6.0, pool=3.0)

# kind → 语义。客户端 api 层据此选状态码, 不泄露内部错误串。
KIND_UNAUTHORIZED = "unauthorized"   # 账号/密码错
KIND_REVOKED = "revoked"             # 账号被吊销
KIND_RATE_LIMITED = "rate_limited"   # tracker 限流
KIND_UNAVAILABLE = "unavailable"     # 连不上 tracker
KIND_BAD_RESPONSE = "bad_response"   # tracker 返回了非预期结构


class CenterAuthError(Exception):
    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message


@dataclass
class MeshConfig:
    network_name: str
    network_secret: str
    peers: list[str] = field(default_factory=list)
    ipv4: str = ""
    mtu: int = 1380


@dataclass
class CenterAccount:
    username: str
    api_key: str
    # 登录响应里带的入网配置; 兼容「tracker 未配网段」时为空。
    mesh: MeshConfig | None = None


def tracker_url() -> str:
    """账号面的地址: 客户端配置的 tracker 地址。

    与数据面是两件事 —— tracker 只开户/发配置, 数据仍从中心/对等节点拉。
    """
    from app.services.node_agent import tracker_url as _tracker_url

    return _tracker_url()


def device_id() -> str:
    """本机稳定的设备标识 (随机 UUID, 首次调用时生成并落盘)。

    tracker 按「api_key + 设备」分网段地址: api_key 是账号级的, 同一账号在
    两台机器登录会拿到同一个 10.144.1.x, 两台同时进网段时路由互相打架,
    表现为进程都在但 ping 时通时断。UUID 不绑硬件 (换网卡/克隆系统不会变),
    也不用主机名 (Windows 默认名可能重复)。
    """
    import uuid

    from app.config import settings

    p = settings.data_dir / "device-id"
    try:
        d = p.read_text(encoding="utf-8").strip()
    except OSError:
        d = ""
    if d:
        return d
    d = str(uuid.uuid4())
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(d, encoding="utf-8")
    except OSError as e:
        # 落盘失败只影响地址稳定性 (每次启动会换 IP), 不该阻断登录。
        logger.warning("设备标识落盘失败: %s", e)
    return d


def _device_headers() -> dict[str, str]:
    return {"X-Device-Id": device_id()}


def _call(path: str, payload: dict) -> CenterAccount:
    base = tracker_url()
    if not base:
        raise CenterAuthError(KIND_UNAVAILABLE, "未配置节点控制器地址 (TRACKER_URL)")
    try:
        with httpx.Client(timeout=_TIMEOUT, follow_redirects=True) as client:
            resp = client.post(base + path, json=payload, headers=_device_headers())
    except httpx.HTTPError as e:
        logger.warning("tracker 账号请求失败 %s: %s", path, e)
        raise CenterAuthError(KIND_UNAVAILABLE, "节点控制器不可达, 请稍后重试") from e

    if resp.status_code in (200, 201):
        try:
            body = resp.json()
            username = str(body["username"])
            api_key = str(body["api_key"])
        except (ValueError, KeyError, TypeError) as e:
            raise CenterAuthError(KIND_BAD_RESPONSE, "节点控制器响应格式异常") from e
        if not api_key:
            raise CenterAuthError(KIND_BAD_RESPONSE, "节点控制器未下发凭证")
        return CenterAccount(
            username=username, api_key=api_key, mesh=_parse_mesh(body.get("mesh")),
        )

    if resp.status_code == 401:
        raise CenterAuthError(KIND_UNAUTHORIZED, "账号或密码错误")
    if resp.status_code == 403:
        msg = _error_text(resp) or "访问被拒绝"
        if "吊销" in msg:
            raise CenterAuthError(KIND_REVOKED, msg)
        raise CenterAuthError(KIND_UNAUTHORIZED, msg)
    if resp.status_code == 409:
        raise CenterAuthError(KIND_UNAUTHORIZED, _error_text(resp) or "账号已存在")
    if resp.status_code == 429:
        raise CenterAuthError(KIND_RATE_LIMITED, "尝试过于频繁, 请稍后再试")
    if resp.status_code == 503:
        raise CenterAuthError(KIND_UNAVAILABLE, "节点控制器账号功能未启用")
    raise CenterAuthError(KIND_BAD_RESPONSE, f"节点控制器返回 {resp.status_code}")


def _parse_mesh(raw: object) -> MeshConfig | None:
    if not isinstance(raw, dict):
        return None
    secret = str(raw.get("network_secret") or "")
    peers = [str(p) for p in (raw.get("peers") or []) if p]
    if not secret or not peers:
        return None
    try:
        mtu = int(raw.get("mtu") or 1380)
    except (TypeError, ValueError):
        mtu = 1380
    return MeshConfig(
        network_name=str(raw.get("network_name") or ""),
        network_secret=secret,
        peers=peers,
        ipv4=str(raw.get("ipv4") or ""),
        mtu=mtu,
    )


def fetch_mesh(api_key: str) -> MeshConfig | None:
    """凭已落盘的 key 换一份网段配置 (TUN 掉线/重装后自愈用)。失败返回 None。"""
    base = tracker_url()
    if not base or not api_key:
        return None
    try:
        resp = httpx.get(
            base + "/v1/mesh/config",
            headers={"Authorization": f"Bearer {api_key}", **_device_headers()},
            timeout=_TIMEOUT,
        )
    except httpx.HTTPError as e:
        logger.warning("网段配置换取失败: %s", e)
        return None
    if resp.status_code != 200:
        logger.warning("网段配置换取失败: HTTP %d", resp.status_code)
        return None
    try:
        return _parse_mesh(resp.json())
    except ValueError:
        return None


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
