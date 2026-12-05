"""访问认证 — 两套模式。

模式由是否配置了团队数据面 (CENTER_URL 或 TRACKER_URL) 决定:

  - ``center``: 登录/注册委托 tracker 账号体系 (它自带账号库)。用户名 + 密码 →
    api_key (数据面 + 心跳 + 入网共用) 落盘 secrets.json, 同时建本地会话。
    登录响应还带入网配置, 直接交给 mesh_bootstrap。
  - ``local``: 两者都未配置时降级回本地单用户密码 (离线/自建单机)。

会话机制两模式共用:
  - 本地密码用 PBKDF2-HMAC-SHA256 哈希(标准库 hashlib, 无新依赖) + 随机 salt。
  - 会话用随机 token(token_urlsafe), 内存 + 文件双存(支持多进程/重启不丢失)。
  - 存储: data/user_data/auth.json (chmod 0600), 仿 secrets_store 模式。

安全要点:
  - 设密码/注册接口必须限制本机/内网(见 auth router), 防黑客抢占域名。
  - 登录限流: 错5次锁5分钟(见 auth router 内存计数)。
  - 不做多租户/数据隔离: 一只客户端只服务一个用户, 账号只决定「谁在登录」。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets as _secrets
import threading
import time
from pathlib import Path

from app.services.fs_utils import atomic_write_text

logger = logging.getLogger(__name__)

# PBKDF2 参数(NIST 推荐, 单次校验 ~100ms, 兼顾安全与响应)
_PBKDF2_ITER = 200_000
_SALT_LEN = 16
_TOKEN_BYTES = 32

# 会话有效期: 30 天(自托管单用户, 长一点减少重登频率)
SESSION_TTL = 30 * 24 * 3600

_lock = threading.Lock()
# 内存中的有效会话: { token: expire_ts }。进程重启后从磁盘恢复。
_sessions: dict[str, float] = {}

# 「是否已设密码」缓存: 每个 /api/ 请求都要判定, auth_middleware 原先每次 read_text
# 磁盘 (阻塞事件循环)。此处懒加载缓存, set_password 后失效重算 (仍返回最新真值)。
_configured_cache: bool | None = None


def _path() -> Path:
    from app.config import settings
    p = settings.data_dir / "user_data" / "auth.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _load() -> dict:
    p = _path()
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            logger.warning("auth.json malformed: %s", e)
    return {}


def _save(data: dict) -> None:
    p = _path()
    atomic_write_text(
        p, json.dumps(data, indent=2, ensure_ascii=False), mode=0o600,
    )


def _hash_password(password: str, salt: bytes | None = None) -> tuple[str, str]:
    """返回 (salt_hex, hash_hex)。salt 为 None 时生成新 salt。"""
    if salt is None:
        salt = os.urandom(_SALT_LEN)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PBKDF2_ITER)
    return salt.hex(), dk.hex()


def _verify_password(password: str, salt_hex: str, hash_hex: str) -> bool:
    """恒定时间比较, 防时序攻击。"""
    try:
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
    except ValueError:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PBKDF2_ITER)
    return _secrets.compare_digest(actual, expected)


# ================================================================
# 密码管理
# ================================================================

def invalidate_runtime_caches() -> None:
    """auth.json 被外部写入后 (配置备份导入) 失效进程内缓存。

    密码判定缓存 + 会话内存态都基于旧文件; 导入覆盖后必须重读,
    否则新设备恢复的密码/会话在本进程内不可见。
    """
    global _configured_cache
    _configured_cache = None
    _restore_sessions()


def mode() -> str:
    """认证模式: "center" (委托团队账号体系) | "local" (本地密码)。

    判据只看「是否配置了团队数据面」: 打包版恒指向网段内中心, 账号在 tracker。
    自建单机部署两者都为空 → local, 保留本地密码/首次 setup。
    """
    from app.plugins.center.provider import center_url
    from app.services.node_agent import tracker_url

    return "center" if (center_url() or tracker_url()) else "local"


def is_configured() -> bool:
    """是否已设置访问密码 (带缓存)。

    center 模式恒 True: 账号由中心管理, 本机无需先设本地密码, 否则前端会误判成
    「首次部署」而逼用户设一个永远用不上的本地密码。
    """
    if mode() == "center":
        return True
    global _configured_cache
    if _configured_cache is None:
        d = _load()
        _configured_cache = bool(d.get("password_hash"))
    return _configured_cache


def set_password(password: str) -> None:
    """设置/修改访问密码。清空所有现有会话(强制重新登录)。"""
    global _configured_cache
    if len(password) < 6:
        raise ValueError("密码至少 6 位")
    salt_hex, hash_hex = _hash_password(password)
    with _lock:
        _sessions.clear()  # 改密码 = 旧会话全部失效
        _save({
            "password_hash": hash_hex,
            "password_salt": salt_hex,
            "updated_at": int(time.time()),
            "sessions": {},  # 清空持久化会话
        })
    _configured_cache = None  # 失效缓存, 下次 is_configured 重读最新真值
    logger.info("access password set")


def bootstrap_from_env() -> bool:
    """首次初始化: 若环境变量 AUTH_PASSWORD 已配置且尚未设过密码, 则用它设密码。

    公网服务器部署场景: 避免每次都要 SSH 端口转发才能设首个密码。
    明文密码只在内存/配置中, 经 set_password() 哈希后写入 auth.json (chmod 0600)。
    一旦设置成功, 后续重启不再覆盖 (用户改密码走 UI, 不受环境变量影响)。

    Returns:
        True 表示本次用环境变量初始化了密码; False 表示无需初始化。
    """
    from app.config import _ENV_FILE, settings

    if mode() == "center":
        # 集中认证模式下 AUTH_PASSWORD 无意义 (本地密码被中心账号取代), 跳过。
        return False

    pwd = (settings.auth_password or "").strip()
    # Compose 会对 env_file 中未加单引号的 $VAR 做插值。Docker 部署时同时
    # 只读挂载原始 .env,首次初始化密码直接按 dotenv 语义读取,避免特殊字符被截断。
    if _ENV_FILE.is_file():
        from dotenv import dotenv_values

        raw_pwd = dotenv_values(_ENV_FILE, encoding="utf-8", interpolate=False).get("AUTH_PASSWORD")
        if isinstance(raw_pwd, str) and raw_pwd.strip():
            pwd = raw_pwd.strip()
    if not pwd:
        return False
    if is_configured():
        # 已设过密码, 不覆盖 (避免环境变量反复重置用户在 UI 改的密码)
        return False
    try:
        set_password(pwd)
        logger.info("access password bootstrapped from AUTH_PASSWORD env (one-time)")
        return True
    except ValueError as e:
        # 密码不合规 (< 6 位), 记日志但不阻断启动
        logger.warning("AUTH_PASSWORD bootstrap skipped: %s", e)
        return False


def create_session() -> str:
    """只生成并持久化一个会话 token, 不做任何密码/账号校验。

    给已通过外部认证 (中心登录) 的路径复用 —— 认证怎么做的由调用方负责,
    会话生命周期由这里统一管理。
    """
    token = _secrets.token_urlsafe(_TOKEN_BYTES)
    expire = time.time() + SESSION_TTL
    with _lock:
        _sessions[token] = expire
        _persist_sessions_locked()
    return token


def verify_and_create_session(password: str) -> str | None:
    """验证本地密码, 成功则创建会话并返回 token, 失败返回 None。"""
    d = _load()
    if not d.get("password_hash"):
        return None
    if not _verify_password(password, d.get("password_salt", ""), d["password_hash"]):
        return None
    return create_session()


def mesh_cfg_dict(acct) -> dict | None:
    """把登录响应里的 MeshConfig 转成 mesh_bootstrap 吃的 dict。"""
    m = getattr(acct, "mesh", None)
    if m is None or not m.network_secret or not m.peers:
        return None
    return {
        "network_name": m.network_name,
        "network_secret": m.network_secret,
        "peers": list(m.peers),
        "ipv4": m.ipv4,
        "mtu": m.mtu,
    }

def login_with_center(username: str, password: str) -> str:
    """用数据中心账号登录: 校验通过 → 把 API Key 落盘 → 返回本地会话 token。

    写 secrets.json 的 center_api_key 后, provider.center_token() 自动改用它拉数
    (secrets.json 优先于 CENTER_TOKEN 环境变量), 所以无需改动 provider。

    失败抛 CenterAuthError (由 api 层映射状态码)。日志不记录密码/Key。
    """
    from app.mesh_bootstrap import ensure_mesh_async
    from app.plugins.center import account_client
    from app.secrets_store import save

    acct = account_client.login(username, password)
    # 先落盘 Key 再建会话: Key 写失败时不能给用户一个「登录成功但拉不到数」的会话。
    # api_key 是唯一凭证: 数据面 (中心镜像校验) 与 tracker 心跳/候选都用它。
    save({"center_api_key": acct.api_key})
    logger.info("center login ok: %s", acct.username)
    # 首次安装时启动阶段没有 Key, 网段建不起来; 这里拿到 Key 后补建一次。
    # 登录响应已带网段配置, 直接传下去省一次往返; 后台线程不阻塞响应。
    ensure_mesh_async(acct.api_key, mesh_cfg_dict(acct))
    # 默认 AI 端点: 启动时通常还没登录, 这里拿到 Key 后补拉一次 (用户自定义则不覆盖)。
    from app.services import default_llm

    default_llm.sync_async(acct.api_key)
    return create_session()


def revoke_session(token: str) -> None:
    """注销会话(登出)。"""
    with _lock:
        _sessions.pop(token, None)
        _persist_sessions_locked()


def is_valid_session(token: str) -> bool:
    """检查会话是否有效(存在且未过期)。过期则清理。

    center 模式额外要求 center_api_key 仍在: 中心吊销/删除账号后 key 被清,
    旧会话必须随之作废, 否则会拿不到数据却仍显示已登录(是集中认证的语义缺口)。
    """
    if not token:
        return False
    with _lock:
        expire = _sessions.get(token)
        if expire is None:
            return False
        if time.time() > expire:
            _sessions.pop(token, None)
            _persist_sessions_locked()
            return False
    if mode() == "center":
        from app import secrets_store

        if not (secrets_store.load().get("center_api_key") or "").strip():
            return False
    return True


def _persist_sessions_locked() -> None:
    """把当前内存会话写回 auth.json(需持锁调用)。"""
    d = _load()
    d["sessions"] = {t: exp for t, exp in _sessions.items()}
    _save(d)


def _restore_sessions() -> None:
    """启动时从 auth.json 恢复未过期会话(支持进程重启不丢登录态)。"""
    with _lock:
        d = _load()
        now = time.time()
        saved = d.get("sessions") or {}
        for token, expire in saved.items():
            if isinstance(expire, (int, float)) and expire > now:
                _sessions[token] = expire
        if len(_sessions) != len(saved):
            # 有过期会话被清理, 落盘一次
            _persist_sessions_locked()


# 模块加载时恢复会话
try:
    _restore_sessions()
except Exception as e:  # noqa: BLE001
    logger.warning("restore sessions failed: %s", e)
