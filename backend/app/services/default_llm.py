"""默认 AI 端点 —— 从 tracker 拉管理员下发的默认值。

用户没自己配过 ai_base_url / ai_model 时, 用 tracker 下发的值作为默认。一旦
用户通过设置页写过其一 (secrets.json 里出现该键), 就不再覆盖 —— 用户的选择
优先于远端默认。

下发值只写进运行期 ``settings``, 不落 secrets.json:
  - secrets.json 是「用户配置」, 把远端默认混进去会让「用户配过没有」判断失效,
    下一次下发就再也写不进来了。
  - 代价是每次启动要拉一次; 拉不到就退回 config 里的内置默认, 不影响可用性。
"""
from __future__ import annotations

import logging

import httpx

logger = logging.getLogger(__name__)

_TIMEOUT = httpx.Timeout(connect=3.0, read=5.0, write=5.0, pool=3.0)

# 用户可能自定义的键; 任一出现即视为「用户已接管」。
_USER_KEYS = ("ai_base_url", "ai_model")


def apply_from_tracker(token: str) -> bool:
    """拉取并应用默认端点。返回是否真的改写了默认值。

    token 为空时直接返回: 未登录拿不到下发端点, 也不必打一次 401。
    """
    if not token:
        return False

    from app.config import settings
    from app.secrets_store import load
    from app.services.node_agent import tracker_url

    base = tracker_url()
    if not base:
        return False

    user_cfg = load()
    if any(user_cfg.get(k) for k in _USER_KEYS):
        logger.info("默认 AI 端点: 用户已自定义, 不应用下发值")
        return False

    try:
        resp = httpx.get(
            base + "/v1/llm/default",
            headers={"Authorization": f"Bearer {token}"},
            timeout=_TIMEOUT,
        )
    except httpx.HTTPError as e:
        logger.info("默认 AI 端点拉取失败 (忽略): %s", e)
        return False
    if resp.status_code != 200:
        logger.info("默认 AI 端点拉取失败: HTTP %d", resp.status_code)
        return False

    try:
        body = resp.json()
    except ValueError:
        return False
    if not isinstance(body, dict) or not body.get("enabled"):
        return False

    changed = False
    for key in _USER_KEYS:
        val = str(body.get(key) or "").strip()
        # 只覆盖有值的项: tracker 允许只配模型不配地址, 空值不该抹掉内置默认。
        if val and getattr(settings, key, "") != val:
            setattr(settings, key, val)
            changed = True
    if changed:
        logger.info(
            "默认 AI 端点已应用: base_url=%s model=%s",
            settings.ai_base_url, settings.ai_model,
        )
    return changed


def sync_async(token: str) -> None:
    """后台应用, 不阻塞启动/登录响应。失败只记日志。"""
    import threading

    threading.Thread(
        target=_safe_apply, args=(token,), name="default-llm-sync", daemon=True,
    ).start()


def _safe_apply(token: str) -> None:
    try:
        apply_from_tracker(token)
    except Exception:
        logger.exception("默认 AI 端点应用失败 (忽略)")
