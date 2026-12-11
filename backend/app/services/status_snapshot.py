"""数据页统计的磁盘快照 —— 让重启后的首屏不必再扫一遍全部分区。

统计口径是 count(*) + min/max(date) + distinct(symbol)，单表约 1~2 秒（2400 个
分区的 parquet footer 全要打开）。这份结果在**同一批磁盘文件**上不会变，所以
按"廉价签名"落盘：下次启动签名一致就直接复用，省掉整轮扫描。

签名不能只数分区个数 —— 盘中实时合并会重写当天分区而数量不变。取
(分区数, 最新分区名, 最新分区 mtime) 即可覆盖两类变化：新增历史分区、重写今天。
旧分区被回填重写而个数/最新不变的情况极罕见，这类偏差会被 TTL 后的正常刷新纠正。
"""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

FILE = ".data_status.json"

# 需要持久化的表 → 分区目录 (与 api/data.py 的慢统计键一致)
DIRS: dict[str, str] = {
    "daily": "kline_daily",
    "enriched": "kline_daily_enriched",
    "index_daily": "kline_index_daily",
    "index_enriched": "kline_index_enriched",
    "index_instruments": "instruments_index",
    "etf_daily": "kline_etf_daily",
    "etf_enriched": "kline_etf_enriched",
    "etf_instruments": "instruments_etf",
    "minute": "kline_minute",
    "adj_factor": "adj_factor",
}


def signature(data_dir: Path, table: str) -> str | None:
    """目录内容的廉价签名; 目录不存在返回 None (表示无法用快照)。"""
    sub = DIRS.get(table)
    if sub is None:
        return None
    root = data_dir / sub
    try:
        names = sorted(p.name for p in root.iterdir() if p.name.startswith("date="))
    except OSError:
        return None
    newest_mtime = ""
    if names:
        part = root / names[-1]
        # 优先看 part.parquet 本身: 盘中重写当天分区时目录项 mtime 未必变,
        # 文件 mtime 一定变
        for candidate in (part / "part.parquet", part):
            try:
                newest_mtime = str(candidate.stat().st_mtime_ns)
                break
            except OSError:
                continue
    raw = f"{sub}|{len(names)}|{names[-1] if names else ''}|{newest_mtime}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _path(data_dir: Path) -> Path:
    return data_dir / FILE


def load(data_dir: Path) -> dict[str, dict]:
    try:
        raw = json.loads(_path(data_dir).read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data_dir: Path, snap: dict[str, dict]) -> None:
    path = _path(data_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except OSError as e:  # 落盘失败只影响下次启动速度
        logger.debug("data status snapshot save failed: %s", e)


def usable(data_dir: Path, tables: set[str] | None = None) -> dict[str, object]:
    """签名仍一致的表 → 上次统计结果 (含 None: 空表也是有效结论)。"""
    snap = load(data_dir)
    out: dict[str, object] = {}
    for table, entry in snap.items():
        if tables is not None and table not in tables:
            continue
        if not isinstance(entry, dict) or "sig" not in entry:
            continue
        if signature(data_dir, table) == entry["sig"]:
            out[table] = entry.get("value")
    return out


def remember(data_dir: Path, table: str, value) -> None:
    """统计完成后落盘 (签名一起存, 读的时候用它判断还作不作数)。"""
    sig = signature(data_dir, table)
    if sig is None:
        return
    snap = load(data_dir)
    snap[table] = {"sig": sig, "value": value}
    _save(data_dir, snap)
