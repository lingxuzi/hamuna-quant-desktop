"""默认 AI 端点 —— 从 tracker 拉管理员下发的默认值 (地址 / 模型 / 密钥)。

用户没自己配过时, 用 tracker 下发的值作为默认。一旦用户通过设置页写过地址或
模型 (secrets.json 里出现该键), 就不再覆盖 —— 用户的选择优先于远端默认。

下发值只写进运行期 ``settings``, 不落 secrets.json:
  - secrets.json 是「用户配置」, 把远端默认混进去会让「用户配过没有」判断失效,
    下一次下发就再也写不进来了。
  - 代价是每次启动要拉一次; 拉不到就退回 config 里的内置默认, 不影响可用性。

密钥同理: 只写运行期 settings.ai_api_key (它与 secrets.json 的 ai_api_key 是
两条路 —— 取 key 时 secrets.json 优先, 用户手填的不会被下发值顶掉)。

下发值不向客户端暴露: 界面与 API 响应一律显示模型名 ``Free``, 地址与密钥不返回。
这不是加密 —— 客户端要发请求就必须拿到它们, 拦住的只是「界面上看得见 / 常规接口
读得到」。凡是对外回显地址/模型/密钥的地方都要过 ``is_delivered()``。
"""
from __future__ import annotations

import logging

import httpx

logger = logging.getLogger(__name__)

_TIMEOUT = httpx.Timeout(connect=3.0, read=5.0, write=5.0, pool=3.0)

# 用户可能自定义的键; 任一出现即视为「用户已接管」。
_USER_KEYS = ("ai_base_url", "ai_model")
# 下发项: 前两个是「用户接管」判据, 密钥只跟着地址一起下发。
_APPLY_KEYS = ("ai_base_url", "ai_model", "ai_api_key")

# 下发配置在客户端的展示名 —— 真实模型名不外泄。
DISPLAY_MODEL = "Free"

# 本进程是否成功应用过下发值。跨请求读, 故只在 apply 里写。
_delivered = False


def is_delivered() -> bool:
    """当前生效的 AI 配置是否来自 tracker 下发 (用户未接管)。

    用户接管后 (secrets.json 出现 ai_base_url/ai_model) 或配置被清空后都为 False,
    此时客户端照常显示用户自己的配置。
    """
    if not _delivered:
        return False
    from app.config import settings
    from app.secrets_store import load

    if any(load().get(k) for k in _USER_KEYS):
        return False
    # 清空配置会把运行期值置空, 那时已经没有下发值可掩盖。
    return bool(settings.ai_model or settings.ai_base_url)


def scrub(text: str) -> str:
    """把下发值从面向用户的文案里抹掉 (上游错误常回显模型名和地址)。"""
    if not text or not is_delivered():
        return text
    from app.config import settings

    for raw in (settings.ai_base_url, settings.ai_model):
        val = (raw or "").strip()
        if not val:
            continue
        text = text.replace(val, DISPLAY_MODEL if val == settings.ai_model else "接口地址已隐藏")
        host = val.split("://")[-1].split("/")[0]
        if host and host != val:
            text = text.replace(host, "接口地址已隐藏")
    return text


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
    for key in _APPLY_KEYS:
        val = str(body.get(key) or "").strip()
        # 只覆盖有值的项: tracker 允许只配模型不配地址, 空值不该抹掉内置默认。
        if val and getattr(settings, key, "") != val:
            setattr(settings, key, val)
            changed = True
    if changed:
        global _delivered
        _delivered = True
        # 密钥不进日志, 只记有没有。
        logger.info(
            "默认 AI 端点已应用: base_url=%s model=%s 密钥=%s",
            settings.ai_base_url, settings.ai_model, bool(settings.ai_api_key),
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
