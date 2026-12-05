"""密钥落盘加密 + secrets_store 的读写形态。"""
from __future__ import annotations

import json

import pytest


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    (tmp_path / "user_data").mkdir()
    import app.secrets_store as ss

    ss._cache = None
    ss._cache_sig = None
    ss._broken = set()
    return tmp_path


def test_roundtrip(data_dir):
    from app.services import secret_box

    tok = secret_box.encrypt("sk-roundtrip")
    assert tok.startswith("enc:v1:")
    assert "sk-roundtrip" not in tok
    assert secret_box.decrypt(tok) == "sk-roundtrip"


def test_empty_is_empty(data_dir):
    from app.services import secret_box

    assert secret_box.encrypt("") == ""
    assert secret_box.decrypt("") == ""
    assert secret_box.is_encrypted("") is False


def test_plaintext_is_not_treated_as_ciphertext(data_dir):
    from app.services import secret_box

    # 旧版明文 key 不能解密成空, 否则升级即丢 key。
    assert secret_box.decrypt("sk-plain-old") == ""
    assert secret_box.is_encrypted("sk-plain-old") is False


def test_ciphertext_is_not_reused_across_purposes(data_dir):
    from app.services import secret_box

    tok = secret_box.encrypt("x", aad=b"ai_api_key:v1")
    assert secret_box.decrypt(tok, aad=b"other:v1") == ""


def test_tampered_ciphertext_returns_empty(data_dir):
    from app.services import secret_box

    tok = secret_box.encrypt("sk-tamper")
    broken = tok[:-4] + ("AAAA" if not tok.endswith("AAAA") else "BBBB")
    assert secret_box.decrypt(broken) == ""


def test_master_key_is_created_once_and_0600(data_dir):
    from app.services import secret_box

    secret_box.encrypt("a")
    keyf = data_dir / "user_data" / ".secret.key"
    assert keyf.stat().st_mode & 0o777 == 0o600
    assert len(keyf.read_bytes()) == 32
    before = keyf.read_bytes()
    secret_box.encrypt("b")
    assert keyf.read_bytes() == before


def test_secrets_file_has_no_plaintext_key(data_dir):
    import app.secrets_store as ss

    ss.save({"ai_api_key": "sk-must-not-leak", "ai_model": "gpt-x", "fuyao_api_key": "fy-1"})
    raw = (data_dir / "user_data" / "secrets.json").read_text(encoding="utf-8")
    assert "sk-must-not-leak" not in raw
    assert "fy-1" not in raw
    # 非密钥字段保持明文, 用户能用编辑器直接改。
    assert json.loads(raw)["ai_model"] == "gpt-x"

    assert ss.get_ai_key() == "sk-must-not-leak"
    assert ss.get_env_backed_secret("fuyao_api_key", "FUYAO_API_KEY") == "fy-1"


def test_legacy_plaintext_file_still_reads(data_dir):
    import app.secrets_store as ss

    (data_dir / "user_data" / "secrets.json").write_text(
        json.dumps({"ai_api_key": "sk-legacy"}), encoding="utf-8",
    )
    assert ss.get_ai_key() == "sk-legacy"
    # 下一次写入自动转密文
    ss.save({"ai_model": "m"})
    raw = (data_dir / "user_data" / "secrets.json").read_text(encoding="utf-8")
    assert "sk-legacy" not in raw
    assert ss.get_ai_key() == "sk-legacy"


def test_undecryptable_key_survives_unrelated_save(data_dir, monkeypatch):
    """主密钥换了/文件坏了: 不能因为一次无关写入就把用户仅有的 key 抹掉。"""
    import app.secrets_store as ss
    from app.config import settings

    monkeypatch.setattr(settings, "ai_api_key", "", raising=False)

    path = data_dir / "user_data" / "secrets.json"
    path.write_text(
        json.dumps({"ai_api_key": "enc:v1:bm90LXJlYWxseS1jaXBoZXJ0ZXh0"}),
        encoding="utf-8",
    )
    assert ss.get_ai_key() == ""          # 解不开 = 未配置
    ss.save({"ai_model": "m"})            # 无关写入
    assert "enc:v1:bm90LXJlYWxseS1jaXBoZXJ0ZXh0" in path.read_text(encoding="utf-8")

    ss.clear("ai_api_key")                # 显式清空才真的删
    assert "bm90LXJlYWxseS1jaXBoZXJ0ZXh0" not in path.read_text(encoding="utf-8")


def test_backup_export_never_contains_ciphertext(data_dir, monkeypatch):
    """备份里的密钥要么是明文 (显式导出密钥), 要么没有; 不能是换机解不开的密文。"""
    import app.secrets_store as ss
    from app.services import config_backup

    ss.save({"ai_api_key": "sk-backup"})
    monkeypatch.setattr(
        config_backup, "_collect_backup_files", lambda data_dir: [],
    )
    data, _ = config_backup.build_backup(categories={"secrets"})
    import io
    import zipfile

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        payload = zf.read("user_data/secrets.json").decode("utf-8")
    saved = json.loads(payload)
    assert saved["ai_api_key"] == "sk-backup"
    assert "enc:v1:" not in payload


def test_legacy_rescue_carries_master_key(tmp_path):
    """旧目录整体迁移被跳过时, 单独捞 secrets.json 必须连主密钥一起捞。"""
    from app.data_providers.repository import _rescue_legacy_user_data
    from app.services import secret_box

    legacy, new = tmp_path / "legacy", tmp_path / "new"
    for d in (legacy, new):
        (d / "user_data").mkdir(parents=True)
    # 在旧目录里生成主子钥并写一份密文
    import app.config as cfg

    orig = cfg.settings.data_dir
    cfg.settings.data_dir = legacy
    try:
        (legacy / "user_data" / "secrets.json").write_text(
            json.dumps({"ai_api_key": secret_box.encrypt("sk-legacy-enc")}),
            encoding="utf-8",
        )
    finally:
        cfg.settings.data_dir = orig

    _rescue_legacy_user_data(legacy, new)

    assert (new / "user_data" / ".secret.key").read_bytes() == (
        legacy / "user_data" / ".secret.key"
    ).read_bytes()
    import app.secrets_store as ss

    ss._cache = None
    cfg.settings.data_dir = new
    try:
        assert ss.get_ai_key() == "sk-legacy-enc"
    finally:
        cfg.settings.data_dir = orig
        ss._cache = None
