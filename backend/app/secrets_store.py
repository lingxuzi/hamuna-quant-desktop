"""Key / 凭据本地存储(§14)。

存储位置:`data/user_data/secrets.json`,权限 0600。
优先级:secrets.json > .env > 空(Free 模式)。

UI 改 Key 时只动这个文件,不动 .env。

**密钥字段落盘加密**(见 `app/services/secret_box.py`): 名字像密钥的字段
(`*_key` / `*_secret` / `*_password` / `*_token`) 写盘前加密, 读时解密到内存;
`load()` 对外仍返回明文 (调用方不需要知道存储形态)。旧版明文文件原样可读,
下次写入自动转成密文。非密钥字段 (地址/模型) 保持明文, 用户可以直接用编辑器改。
"""
from __future__ import annotations

import copy
import json
import logging
import os
from pathlib import Path

from app.services.fs_utils import atomic_write_text

logger = logging.getLogger(__name__)

# (mtime_ns, size) 签名缓存 — 与 preferences.load 同模式。
# 实时行情每轮的 webhook/邮件判定会多次读 secrets, 避免每次全文件读+JSON 解析。
_cache: dict | None = None
_cache_sig: tuple[int, int] | None = None

# 名字像密钥的字段才加密; 地址/模型这类要留给用户手改编辑器。
_SECRET_SUFFIXES = ("_key", "_secret", "_password", "_token")

# 解不开的字段名 (主密钥被换/文件损坏)。save 时从磁盘原样搬回,
# 否则一次「读不到 → 合并写回」就会把用户唯一的密钥抹成空。
_broken: set[str] = set()


def _is_secret_field(name: str) -> bool:
    return name.endswith(_SECRET_SUFFIXES)


def _decrypt_fields(raw: dict) -> tuple[dict, set[str]]:
    """把密文形式的密钥字段解密成明文; 解不开的键删掉并记进 _broken。"""
    from app.services import secret_box

    broken = {
        k for k, v in raw.items()
        if _is_secret_field(k) and isinstance(v, str) and secret_box.is_encrypted(v)
    }
    out = dict(raw)
    for k in list(broken):
        val = secret_box.decrypt(out[k])
        if val:
            out[k] = val
            broken.discard(k)
        else:
            out.pop(k, None)
    return out, broken


def _encrypt_fields(data: dict) -> dict:
    """写盘前把密钥字段加密。空值保持空 (清空就是清空)。"""
    from app.services import secret_box

    return {
        k: (secret_box.encrypt(v) if _is_secret_field(k) and isinstance(v, str) else v)
        for k, v in data.items()
    }


def _write(data: dict) -> None:
    """加密落盘。_broken 里的字段从磁盘原样搬回, 不解不覆写。"""
    payload = _encrypt_fields(data)
    if _broken:
        try:
            disk = json.loads(_path().read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 读不到就当没这回事
            disk = {}
        for k in _broken:
            if k not in data and k in disk:
                payload[k] = disk[k]
    atomic_write_text(
        _path(), json.dumps(payload, indent=2, ensure_ascii=False), mode=0o600,
    )


def _path() -> Path:
    from app.config import settings
    p = settings.data_dir / "user_data" / "secrets.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def file_path() -> Path:
    """secrets.json 绝对路径 (设置页展示用)。

    该文件是 AI 与数据源 Key 的统一配置源, 支持用户用编辑器直接修改;
    load() 按 mtime 签名缓存失效, 外部保存后下一次请求即读取最新内容,
    无需重启。
    """
    return _path()


def load() -> dict:
    """读取 secrets.json (带 mtime 签名缓存)。返回深拷贝, 调用方可自由修改。"""
    global _cache, _cache_sig, _broken
    p = _path()
    try:
        sig = (p.stat().st_mtime_ns, p.stat().st_size)
    except OSError:
        return {}
    if _cache is not None and sig == _cache_sig:
        return copy.deepcopy(_cache)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as e:  # noqa: BLE001
        logger.warning("secrets.json malformed: %s", e)
        return {}
    if not isinstance(data, dict):
        logger.warning("secrets.json 顶层不是对象, 忽略")
        return {}
    data, _broken = _decrypt_fields(data)
    _cache = data
    _cache_sig = sig
    return copy.deepcopy(_cache)


def save(updates: dict) -> dict:
    """合并写入(不会清掉未提及的字段)。返回新内容。"""
    current = load()
    current.update({k: v for k, v in updates.items() if v is not None})
    _write(current)
    return current


def clear(*keys: str) -> dict:
    """清掉指定字段(留空清全部)。"""
    p = _path()
    if not p.exists():
        return {}
    if not keys:
        p.unlink()
        return {}
    current = load()
    for k in keys:
        current.pop(k, None)
        # 显式清空时不该被「解不开就原样保留」救回来。
        _broken.discard(k)
    _write(current)
    return current



def get_ai_key() -> str:
    """取当前 AI Key:secrets.json 优先,否则 .env。"""
    val = load().get("ai_api_key")
    if val:
        return val
    from app.config import settings
    return settings.ai_api_key or ""


def get_ai_config(key: str, default: str = "") -> str:
    """取 AI 配置项:secrets.json 优先,否则 config。"""
    val = load().get(key)
    if val:
        return val
    from app.config import settings
    return getattr(settings, key, default) or default


def get_ai_config_int(key: str, default: int) -> int:
    """取 AI 数值配置项 (如 ai_max_output_tokens): secrets.json 优先,否则 config。"""
    val = load().get(key)
    if val is not None:
        try:
            return int(val)
        except (TypeError, ValueError):
            logger.warning("ai config %s is not an int: %r", key, val)
    from app.config import settings
    return int(getattr(settings, key, default) or default)


def get_custom_webhook_secret() -> str:
    """Return the optional HMAC secret for the generic outbound webhook."""
    return str(load().get("custom_webhook_secret") or "")


def set_custom_webhook_secret(secret: str) -> str:
    """Persist or clear the generic outbound webhook HMAC secret."""
    value = (secret or "").strip()
    if value:
        save({"custom_webhook_secret": value})
    else:
        clear("custom_webhook_secret")
    return value


def get_email_smtp_password() -> str:
    """Return the SMTP password used by the email notification channel."""
    return str(load().get("email_smtp_password") or "")


def set_email_smtp_password(password: str) -> str:
    """Persist or clear the SMTP password used by email notifications."""
    value = password or ""
    if value:
        save({"email_smtp_password": value})
    else:
        clear("email_smtp_password")
    return value


def get_env_backed_secret(field: str, env_name: str) -> str:
    """取环境变量后备的密钥(插件 API Key 等):secrets.json 优先,否则环境变量。

    secrets.json 优先: UI 写入 secrets.json 后即覆盖环境变量后备值。
    """
    val = load().get(field)
    if val:
        return str(val).strip()
    return os.environ.get(env_name, "").strip()


def mask(key: str, prefix: int = 4, suffix: int = 4) -> str:
    """脱敏显示。"""
    if not key:
        return ""
    if len(key) <= prefix + suffix:
        return "•" * len(key)
    return f"{key[:prefix]}{'•' * 6}{key[-suffix:]}"
