"""云端 LLM 托管 —— 激活码换令牌, 之后所有 AI 请求走中转。

托管开启后 (拿到令牌), 上游 API Key 不再存在于客户端, 用户也看不到:
``get_ai_key`` 返回的是中转令牌, ``ai_base_url`` 指向中转地址。

托管的优先级最高 —— 高于 secrets.json 里用户手填的 ai_api_key/ai_base_url。
这是「管理员配置、用户不用配置」的结构保证, 否则用户本地一改就绕过了。
"""
from __future__ import annotations

import logging

import httpx

logger = logging.getLogger(__name__)

# 激活/模型清单都是低频操作, 超时给宽一点 (用户可能在弱网下输激活码)。
_TIMEOUT = 20.0


class CloudError(Exception):
    """激活失败 / 中转不可达 —— 消息直接给用户看。"""


def relay_url() -> str:
    """中转地址。留空 = 未启用云端托管 (用户自行配置上游)。"""
    from app.config import settings

    return (settings.cloud_relay_url or "").strip().rstrip("/")


def _stored() -> dict:
    from app import secrets_store

    return secrets_store.load()


def token() -> str:
    return str(_stored().get("ai_cloud_token") or "")


def is_managed() -> bool:
    """是否处于云端托管。需要同时有中转地址和令牌。"""
    return bool(relay_url() and token())


def models() -> list[str]:
    raw = _stored().get("ai_cloud_models")
    if isinstance(raw, list):
        return [str(m) for m in raw if str(m).strip()]
    return []


def default_model() -> str:
    return str(_stored().get("ai_cloud_default_model") or "")


def current_model() -> str:
    """托管下用户选的模型; 不在允许集合里 (如管理员下调了白名单) 回退默认。"""
    allowed = models()
    chosen = str(_stored().get("ai_model") or "")
    if allowed and chosen not in allowed:
        return default_model() or (allowed[0] if allowed else "")
    return chosen or default_model()


def base_url() -> str:
    """OpenAI SDK 需要带版本段。中转挂在 /v1 下。"""
    return f"{relay_url()}/v1"


def mask_token() -> str:
    tok = token()
    return f"{tok[:8]}…{tok[-4:]}" if len(tok) > 14 else ("已激活" if tok else "")


async def _post(path: str, payload: dict, headers: dict | None = None) -> dict:
    url = f"{relay_url()}{path}"
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            res = await client.post(url, json=payload, headers=headers or {})
    except httpx.HTTPError as exc:
        raise CloudError(f"无法连接云端服务: {exc}") from exc

    body = {}
    try:
        body = res.json()
    except ValueError:
        pass
    if res.status_code >= 400:
        message = ""
        if isinstance(body, dict):
            err = body.get("error")
            message = err.get("message", "") if isinstance(err, dict) else str(err or "")
            message = message or str(body.get("detail") or "")
        # 403 是激活码问题 (用户能自己解决), 5xx 是服务端问题, 分开说
        if res.status_code == 403:
            raise CloudError(message or "激活码无效或已被使用")
        raise CloudError(message or f"云端服务返回 {res.status_code}")
    if not isinstance(body, dict):
        raise CloudError("云端服务返回了无法解析的内容")
    return body


def machine_id() -> str:
    """给管理员排查用的机器标识 —— 不是鉴权凭据, 不追求唯一。"""
    import hashlib
    import platform
    import uuid

    seed = f"{platform.node()}|{uuid.getnode()}|{platform.machine()}"
    return hashlib.sha256(seed.encode()).hexdigest()[:32]


async def activate(code: str) -> dict:
    """激活码 → 令牌 + 模型集合, 落盘并切换为托管模式。"""
    if not relay_url():
        raise CloudError("当前版本未启用云端服务")
    code = (code or "").strip()
    if not code:
        raise CloudError("请输入激活码")

    from app import secrets_store

    body = await _post(
        "/v1/activation", {"code": code, "machine_id": machine_id()}
    )
    tok = str(body.get("token") or "")
    if not tok:
        raise CloudError("云端服务未返回令牌")
    allowed = [str(m) for m in (body.get("models") or []) if str(m).strip()]
    default = str(body.get("default_model") or "") or (allowed[0] if allowed else "")

    secrets_store.save({
        "ai_cloud_token": tok,
        "ai_cloud_models": allowed,
        "ai_cloud_default_model": default,
        "ai_provider": "openai_compat",
        "ai_base_url": base_url(),
        # 模型选择落 ai_model, 与未托管时的字段一致, 下游无需分支
        "ai_model": default,
    })
    logger.info("云端 AI 已激活, 可选模型 %d 个", len(allowed))
    return {"token": tok, "models": allowed, "default_model": default}


async def refresh_models() -> list[str]:
    """用已有令牌重拉模型清单 (管理员改了白名单后客户端能自己跟上)。"""
    if not is_managed():
        raise CloudError("尚未激活云端服务")
    from app import secrets_store

    body = await _post(
        "/v1/models", {}, headers={"Authorization": f"Bearer {token()}"}
    )
    allowed = [
        str(item.get("id"))
        for item in (body.get("data") or [])
        if isinstance(item, dict) and item.get("id")
    ]
    if allowed:
        stored = _stored()
        updates: dict = {"ai_cloud_models": allowed}
        if stored.get("ai_model") not in allowed:
            updates["ai_model"] = allowed[0]
        secrets_store.save(updates)
    return allowed


def deactivate() -> None:
    """解绑 —— 清掉令牌, 回到用户自配模式。"""
    from app import secrets_store

    secrets_store.clear(
        "ai_cloud_token",
        "ai_cloud_models",
        "ai_cloud_default_model",
        "ai_base_url",
        "ai_model",
    )
