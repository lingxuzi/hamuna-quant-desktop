"""云端 LLM 中转 —— OpenAI 兼容端点, 上游 Key 只存在服务端。

客户端 (桌面版) 把它当普通 OpenAI 兼容服务用:
    AsyncOpenAI(api_key=<令牌>, base_url="https://relay.example.com/v1")

这里负责三件事, 别的都不做:
1. 激活码换令牌 (一次性码 → 长期令牌)
2. 令牌校验 + 每日配额
3. 请求体里 model 必须在白名单内, 然后原样转发到上游并流式回吐

不做计费、不做 prompt 改写、不做响应缓存 —— 目前没有需求, 加了是负债。
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import time
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from cloud_relay import store

logger = logging.getLogger("cloud_relay")

DB_PATH = Path(os.environ.get("RELAY_DB", "relay.db"))
UPSTREAM_BASE = os.environ.get("RELAY_UPSTREAM_BASE", "").rstrip("/")
UPSTREAM_KEY = os.environ.get("RELAY_UPSTREAM_KEY", "")
ADMIN_TOKEN = os.environ.get("RELAY_ADMIN_TOKEN", "")
DEFAULT_MODEL = os.environ.get("RELAY_DEFAULT_MODEL", "")
ALLOWED_MODELS = [m.strip() for m in os.environ.get("RELAY_ALLOWED_MODELS", "").split(",") if m.strip()]
DAILY_QUOTA = int(os.environ.get("RELAY_DAILY_QUOTA", "500"))
# 单次请求的输出上限。客户端可以传 max_tokens, 但不能超过这里 —— 否则一个
# 参数写错就能把一次调用烧掉几十万 token。
MAX_OUTPUT_TOKENS = int(os.environ.get("RELAY_MAX_OUTPUT_TOKENS", "16384"))
UPSTREAM_TIMEOUT = float(os.environ.get("RELAY_UPSTREAM_TIMEOUT", "300"))


def _validate_env() -> None:
    missing = [k for k, v in {
        "RELAY_UPSTREAM_BASE": UPSTREAM_BASE,
        "RELAY_UPSTREAM_KEY": UPSTREAM_KEY,
        "RELAY_ADMIN_TOKEN": ADMIN_TOKEN,
    }.items() if not v]
    if missing:
        raise RuntimeError(f"缺少必需环境变量: {', '.join(missing)}")


@contextlib.asynccontextmanager
async def _lifespan(_app: FastAPI):
    _validate_env()
    store.init_db(DB_PATH)
    logger.info(
        "relay 就绪 db=%s upstream=%s 模型=%d 日配额=%d",
        DB_PATH, UPSTREAM_BASE, len(_models()), DAILY_QUOTA,
    )
    yield


app = FastAPI(title="H-Quant LLM Relay", docs_url=None, redoc_url=None, lifespan=_lifespan)


def _err(status: int, message: str, etype: str = "invalid_request_error") -> JSONResponse:
    """OpenAI 兼容的错误体 —— 客户端 SDK 按这个结构解析。"""
    return JSONResponse(
        status_code=status, content={"error": {"message": message, "type": etype}}
    )


def _models() -> list[str]:
    """白名单: 数据库里的覆盖环境变量, 便于不重启改模型。"""
    raw = store.get_setting(DB_PATH, "allowed_models", "")
    if raw:
        try:
            value = json.loads(raw)
        except ValueError:
            value = []
        if isinstance(value, list):
            return [str(v) for v in value if str(v).strip()]
    return ALLOWED_MODELS


def _default_model(models: list[str]) -> str:
    stored = store.get_setting(DB_PATH, "default_model", "")
    if stored and (not models or stored in models):
        return stored
    if DEFAULT_MODEL and (not models or DEFAULT_MODEL in models):
        return DEFAULT_MODEL
    return models[0] if models else ""


def require_token(authorization: str = Header(default="")) -> str:
    if not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "缺少令牌")
    token = authorization[7:].strip()
    row = store.check_token(DB_PATH, token) if token else None
    if row is None:
        raise HTTPException(401, "令牌无效或已撤销")
    try:
        used = store.bump_usage(DB_PATH, token, DAILY_QUOTA)
    except store.QuotaExceeded as exc:
        raise HTTPException(429, str(exc)) from exc
    logger.info("relay %s… 第 %d 次", token[:10], used)
    return token


def require_admin(x_admin_token: str = Header(default="")) -> None:
    if not ADMIN_TOKEN:
        raise HTTPException(503, "未配置 RELAY_ADMIN_TOKEN, 管理面不可用")
    # 定长比较, 避免按字节探测
    import hmac

    if not hmac.compare_digest(x_admin_token, ADMIN_TOKEN):
        raise HTTPException(403, "管理令牌不正确")


# ── 客户端面 ────────────────────────────────────────────────────────────


class ActivateBody(BaseModel):
    code: str = Field(max_length=64)
    machine_id: str = Field(default="", max_length=128)


@app.post("/v1/activation")
def activate(body: ActivateBody) -> dict:
    """激活码 → 令牌 + 模型清单。客户端只需调这一次。"""
    token = store.activate(DB_PATH, body.code, body.machine_id)
    if token is None:
        raise HTTPException(403, "激活码无效或已被使用")
    models = _models()
    return {"token": token, "models": models, "default_model": _default_model(models)}


@app.get("/v1/models")
def models(_: str = Depends(require_token)) -> dict:
    return {
        "object": "list",
        "data": [{"id": m, "object": "model", "owned_by": "hquant"} for m in _models()],
    }


def _prepare_body(raw: bytes) -> bytes | JSONResponse:
    """校验并钳制请求体, 返回要发给上游的字节。"""
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        return _err(400, "请求体不是合法 JSON")
    if not isinstance(body, dict):
        return _err(400, "请求体必须是 JSON 对象")

    allowed = _models()
    model = body.get("model")
    if allowed and model not in allowed:
        return _err(
            400,
            f"模型 {model!r} 不在允许列表内; 可选: {', '.join(allowed)}",
        )

    for key in ("max_tokens", "max_output_tokens", "max_completion_tokens"):
        value = body.get(key)
        if isinstance(value, int) and value > MAX_OUTPUT_TOKENS:
            body[key] = MAX_OUTPUT_TOKENS
    return json.dumps(body, ensure_ascii=False).encode()


async def _forward(path: str, raw: bytes, stream: bool):
    headers = {"Authorization": f"Bearer {UPSTREAM_KEY}", "Content-Type": "application/json"}
    url = f"{UPSTREAM_BASE}{path}"
    client = httpx.AsyncClient(timeout=httpx.Timeout(UPSTREAM_TIMEOUT, connect=15.0))
    try:
        if not stream:
            resp = await client.post(url, content=raw, headers=headers)
            return JSONResponse(
                status_code=resp.status_code, content=_safe_json(resp)
            )
        req = client.build_request("POST", url, content=raw, headers=headers)
        resp = await client.send(req, stream=True)
        if resp.status_code >= 400:
            # 上游报错时一般是 JSON; 流式响应要读完才能解析
            await resp.aread()
            payload = _safe_json(resp)
            await resp.aclose()
            await client.aclose()
            return JSONResponse(status_code=resp.status_code, content=payload)

        async def pump():
            try:
                async for chunk in resp.aiter_raw():
                    yield chunk
            finally:
                await resp.aclose()
                await client.aclose()

        return StreamingResponse(
            pump(),
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "text/event-stream"),
            headers={"cache-control": "no-cache", "x-accel-buffering": "no"},
        )
    except Exception:
        await client.aclose()
        raise


def _safe_json(resp: httpx.Response) -> dict:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {"error": {"message": str(data)}}
    except Exception:  # noqa: BLE001 — 上游非 JSON 时不要 500
        return {"error": {"message": resp.text[:2000] or "上游返回空响应"}}


@app.post("/v1/chat/completions")
async def chat_completions(request: Request, _: str = Depends(require_token)):
    raw = await request.body()
    prepared = _prepare_body(raw)
    if isinstance(prepared, JSONResponse):
        return prepared
    try:
        body = json.loads(prepared)
    except ValueError:
        body = {}
    return await _forward("/chat/completions", prepared, bool(body.get("stream")))


@app.post("/v1/responses")
async def responses(request: Request, _: str = Depends(require_token)):
    raw = await request.body()
    prepared = _prepare_body(raw)
    if isinstance(prepared, JSONResponse):
        return prepared
    try:
        body = json.loads(prepared)
    except ValueError:
        body = {}
    return await _forward("/responses", prepared, bool(body.get("stream")))


# ── 管理面 ──────────────────────────────────────────────────────────────


class CodesBody(BaseModel):
    count: int = Field(default=1, ge=1, le=500)
    note: str = Field(default="", max_length=200)


class ConfigBody(BaseModel):
    models: list[str]
    default_model: str = ""


@app.post("/admin/codes", dependencies=[Depends(require_admin)])
def admin_create_codes(body: CodesBody) -> dict:
    return {"codes": store.create_codes(DB_PATH, body.count, body.note)}


@app.get("/admin/codes", dependencies=[Depends(require_admin)])
def admin_list_codes() -> dict:
    return {"codes": store.list_codes(DB_PATH)}


@app.get("/admin/tokens", dependencies=[Depends(require_admin)])
def admin_list_tokens() -> dict:
    return {"tokens": store.list_tokens(DB_PATH), "quota": DAILY_QUOTA}


@app.post("/admin/tokens/{token}/revoke", dependencies=[Depends(require_admin)])
def admin_revoke(token: str) -> dict:
    return {"ok": store.revoke_token(DB_PATH, token)}


@app.get("/admin/config", dependencies=[Depends(require_admin)])
def admin_config() -> dict:
    return {"models": _models(), "default_model": _default_model(_models()), "quota": DAILY_QUOTA}


@app.post("/admin/config", dependencies=[Depends(require_admin)])
def admin_set_config(body: ConfigBody) -> dict:
    models = [m.strip() for m in body.models if m.strip()]
    if not models:
        raise HTTPException(400, "模型列表不能为空")
    default = body.default_model.strip() or models[0]
    if default not in models:
        raise HTTPException(400, f"默认模型 {default!r} 不在列表中")
    store.set_setting(DB_PATH, "allowed_models", json.dumps(models, ensure_ascii=False))
    store.set_setting(DB_PATH, "default_model", default)
    return {"ok": True, "models": models, "default_model": default}


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True, "upstream": bool(UPSTREAM_BASE and UPSTREAM_KEY), "ts": time.time()}
