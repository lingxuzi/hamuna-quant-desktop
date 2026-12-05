"""本机凭据加密 —— 上游下发的 AI Key 不在磁盘上留明文。

威胁模型 (决定这套东西该做到什么程度):
  - **防的是**「拿到磁盘文件的人」: 备份/同步目录被拷贝、误打包、日志与工单
    贴出去、repo 里误提交。这几类都只拿到静态文件。
  - **不防**「已经能在本机执行代码的人」: 密钥要能用就必须能在本进程里被解出来,
    同机同用户的攻击者读进程内存同样拿得到。这条线任何本地加密都跨不过去,
    不做假承诺。

做法: AES-256-GCM, 主密钥 32 字节随机存在 ``data/user_data/.secret.key``
(0600, 首次用时生成)。密文带 ``enc:v1:`` 前缀就地存回原字段 (见
``app/secrets_store.py``), 关联数据绑定「用途名」—— 不同用途的密文互换会直接
解密失败。明文只在本进程内存里存在。

主密钥丢了/被换 = 那批密文永久解不开 (调用方按「未配置」处理, 不报错)。
迁移整个 data/ 目录时要把 .secret.key 一起带走, 见 repository 的 legacy rescue。

为什么要显式密钥而不是 DPAPI/Keychain: 后端要跨 Windows/macOS/Linux 且
PyInstaller 打包, 引入平台绑定 API 会多三条只在某一平台才跑得到的分支。
"""
from __future__ import annotations

import base64
import logging
import os
import secrets
from pathlib import Path

logger = logging.getLogger(__name__)

# 用途名写进 AAD: 同一主密钥下, AI Key 的密文不能被当成别的凭据用。
_AI_KEY_AAD = b"ai_api_key:v1"

# 密文前缀。有了它, 读盘时不必猜「这串是旧明文还是密文」—— 旧版 secrets.json
# 里的明文没有前缀, 原样当明文用, 下次写入自动转成密文。没有前缀的猜测式迁移
# 在「用户 key 恰好是合法 base64」时会静默丢 key。
_PREFIX = "enc:v1:"


def _key_path() -> Path:
    from app.config import settings

    return settings.data_dir / "user_data" / ".secret.key"


def _master_key() -> bytes:
    """读或生成本机主密钥。0600, 32 字节。"""
    p = _key_path()
    try:
        raw = p.read_bytes()
        if len(raw) == 32:
            return raw
        logger.warning("主密钥长度异常 (%d 字节), 重新生成", len(raw))
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.warning("主密钥读取失败, 重新生成: %s", e)

    key = secrets.token_bytes(32)
    p.parent.mkdir(parents=True, exist_ok=True)
    # O_EXCL 保证「只创建不覆盖」: 两个进程同时首次生成时, 后到的会拿到
    # FileExistsError 并改用先到的钥匙 —— 用 os.replace 会静默覆盖, 先写的那份
    # 密文从此解不开。语义就是注释说的那个, 不能换成原子 rename。
    try:
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return p.read_bytes()
    except OSError as e:
        logger.warning("主密钥落盘失败: %s", e)
        raise
    with os.fdopen(fd, "wb") as f:
        f.write(key)
    return key


def is_encrypted(token: str) -> bool:
    return bool(token) and token.startswith(_PREFIX)


def encrypt(plaintext: str, *, aad: bytes = _AI_KEY_AAD) -> str:
    """加密并返回 ``enc:v1:base64( nonce || 密文 )``, 空串返回空串。"""
    if not plaintext:
        return ""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = secrets.token_bytes(12)
    ct = AESGCM(_master_key()).encrypt(nonce, plaintext.encode("utf-8"), aad)
    return _PREFIX + base64.b64encode(nonce + ct).decode("ascii")


def decrypt(token: str, *, aad: bytes = _AI_KEY_AAD) -> str:
    """解密 encrypt() 的结果。不是密文、坏数据、换过主密钥都返回空串。

    调用方按「未配置」处理; 判断「是不是密文」用 is_encrypted()。
    """
    if not is_encrypted(token):
        return ""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    try:
        raw = base64.b64decode(token[len(_PREFIX):], validate=True)
        if len(raw) < 13:
            return ""
        return AESGCM(_master_key()).decrypt(raw[:12], raw[12:], aad).decode("utf-8")
    except Exception as e:  # noqa: BLE001 - 解密失败一律当未配置
        logger.warning("凭据解密失败 (主密钥变更或文件损坏): %s", e)
        return ""
