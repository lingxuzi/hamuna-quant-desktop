"""激活码 / 令牌 / 每日用量 —— SQLite。

一次性激活码换长期令牌。令牌记录机器 ID (仅用于排查, 换机器可重新激活),
撤销按令牌粒度, 不影响其它客户端。

每次调用传 db 路径而不是复用全局连接: relay 可能多进程, SQLite 的 WAL 与
文件锁由库自己处理。写操作统一 ``BEGIN IMMEDIATE``, 避免同一激活码被兑换两次。
"""
from __future__ import annotations

import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

# 激活码字符集去掉 0/O/1/I/L —— 手工输入不会认错。
_CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS codes (
    code        TEXT PRIMARY KEY,
    created_at  INTEGER NOT NULL,
    used_at     INTEGER,
    used_token  TEXT,
    note        TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS tokens (
    token       TEXT PRIMARY KEY,
    code        TEXT NOT NULL,
    machine_id  TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL,
    revoked_at  INTEGER,
    note        TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS usage (
    token   TEXT NOT NULL,
    day     TEXT NOT NULL,
    count   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (token, day)
);
CREATE TABLE IF NOT EXISTS settings (
    key     TEXT PRIMARY KEY,
    value   TEXT NOT NULL
);
"""


class QuotaExceeded(Exception):
    """当日请求数已达上限。"""


def new_code() -> str:
    """生成 HQ-XXXX-XXXX-XXXX 形式的激活码。"""
    groups = ("".join(secrets.choice(_CODE_ALPHABET) for _ in range(4)) for _ in range(3))
    return "HQ-" + "-".join(groups)


def new_token() -> str:
    return "hq_" + secrets.token_urlsafe(32)


def today() -> str:
    """配额的自然日 —— 固定北京时间 (UTC+8), 与项目其它口径一致。"""
    return (datetime.now(timezone.utc) + timedelta(hours=8)).date().isoformat()


def _connect(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db(db: Path) -> None:
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = _connect(db)
    try:
        conn.executescript(_SCHEMA)
    finally:
        conn.close()


def create_codes(db: Path, count: int, note: str = "") -> list[str]:
    if not 1 <= count <= 500:
        raise ValueError("一次最多生成 500 个激活码")
    now = int(time.time())
    conn = _connect(db)
    try:
        conn.execute("BEGIN IMMEDIATE")
        codes: list[str] = []
        for _ in range(count):
            code = new_code()
            while True:
                try:
                    conn.execute(
                        "INSERT INTO codes(code, created_at, note) VALUES(?,?,?)",
                        (code, now, note),
                    )
                    break
                except sqlite3.IntegrityError:  # 极低概率碰撞, 重新生成
                    code = new_code()
            codes.append(code)
        conn.execute("COMMIT")
        return codes
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def activate(db: Path, code: str, machine_id: str = "") -> str | None:
    """激活码换令牌。码无效或已兑换返回 None。"""
    code = (code or "").strip().upper()
    if not code:
        return None
    now = int(time.time())
    conn = _connect(db)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT 1 FROM codes WHERE code=? AND used_at IS NULL", (code,)
        ).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return None
        token = new_token()
        conn.execute(
            "INSERT INTO tokens(token, code, machine_id, created_at) VALUES(?,?,?,?)",
            (token, code, machine_id, now),
        )
        conn.execute(
            "UPDATE codes SET used_at=?, used_token=? WHERE code=?", (now, token, code)
        )
        conn.execute("COMMIT")
        return token
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def check_token(db: Path, token: str) -> sqlite3.Row | None:
    conn = _connect(db)
    try:
        return conn.execute(
            "SELECT * FROM tokens WHERE token=? AND revoked_at IS NULL", (token,)
        ).fetchone()
    finally:
        conn.close()


def bump_usage(db: Path, token: str, quota: int) -> int:
    """当日用量 +1。超配额抛 QuotaExceeded, 否则返回当日已用次数。"""
    day = today()
    conn = _connect(db)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO usage(token, day, count) VALUES(?,?,0) "
            "ON CONFLICT(token, day) DO NOTHING",
            (token, day),
        )
        cur = conn.execute(
            "UPDATE usage SET count=count+1 WHERE token=? AND day=? AND count<?",
            (token, day, quota),
        )
        if cur.rowcount == 0:
            conn.execute("ROLLBACK")
            raise QuotaExceeded(f"今日请求数已达上限 ({quota})")
        row = conn.execute(
            "SELECT count FROM usage WHERE token=? AND day=?", (token, day)
        ).fetchone()
        conn.execute("COMMIT")
        return int(row["count"])
    except QuotaExceeded:
        raise
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def usage_of(db: Path, token: str) -> int:
    conn = _connect(db)
    try:
        row = conn.execute(
            "SELECT count FROM usage WHERE token=? AND day=?", (token, today())
        ).fetchone()
        return int(row["count"]) if row else 0
    finally:
        conn.close()


def revoke_token(db: Path, token: str) -> bool:
    conn = _connect(db)
    try:
        cur = conn.execute(
            "UPDATE tokens SET revoked_at=? WHERE token=? AND revoked_at IS NULL",
            (int(time.time()), token),
        )
        return cur.rowcount > 0
    finally:
        conn.close()


def list_codes(db: Path, limit: int = 200) -> list[dict]:
    conn = _connect(db)
    try:
        rows = conn.execute(
            "SELECT * FROM codes ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def list_tokens(db: Path, limit: int = 200) -> list[dict]:
    conn = _connect(db)
    try:
        rows = conn.execute(
            "SELECT t.*, "
            "(SELECT count FROM usage u WHERE u.token=t.token AND u.day=?) AS used_today "
            "FROM tokens t ORDER BY created_at DESC LIMIT ?",
            (today(), limit),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_setting(db: Path, key: str, default: str = "") -> str:
    conn = _connect(db)
    try:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default
    finally:
        conn.close()


def set_setting(db: Path, key: str, value: str) -> None:
    conn = _connect(db)
    try:
        conn.execute(
            "INSERT INTO settings(key, value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
    finally:
        conn.close()
