from __future__ import annotations

from pathlib import Path

import pytest

from app.config import Settings


def test_settings_reads_server_and_auth_values_from_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    for name in ("HOST", "PORT", "LOG_LEVEL", "AUTH_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    env_path = tmp_path / ".env"
    env_path.write_text(
        "HOST=127.0.0.1\n"
        "PORT=4318\n"
        "LOG_LEVEL=DEBUG\n"
        "AUTH_PASSWORD=config-secret\n",
        encoding="utf-8",
    )

    configured = Settings(_env_file=env_path)

    assert configured.host == "127.0.0.1"
    assert configured.port == 4318
    assert configured.log_level == "DEBUG"
    assert configured.auth_password == "config-secret"


def test_sanitize_no_proxy_strips_ipv6_brackets(monkeypatch: pytest.MonkeyPatch) -> None:
    """带方括号的 IPv6 会让 httpx.Client() 构造即崩 (Invalid port: ':1]')。

    环境 (如容器 / systemd 生成的 NO_PROXY) 常写成 ``[::1]``, httpx 0.28.1 不认
    这种形式, 拼出非法 pattern ``all://*[::1]``。sanitize 需脱方括号成 ``::1``。
    """
    from app.config import _sanitize_no_proxy

    monkeypatch.setenv(
        "NO_PROXY", "localhost,127.0.0.1,::1,[::1],[fe80::1]"
    )
    monkeypatch.delenv("no_proxy", raising=False)
    _sanitize_no_proxy()

    val = __import__("os").environ["NO_PROXY"]
    assert "[::1]" not in val
    assert "::1" in val
    assert "fe80::1" in val

    # 归一后 httpx.Client() 可正常构造 (之前必抛 Invalid port)
    import httpx

    httpx.Client().close()
