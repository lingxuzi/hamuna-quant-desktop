"""记录每个上游分区在下载时被校验过的 sha256 —— 同步完只比指纹, 不必再读本地数据。

背景: 分区下载时中心已经给了 ``X-Content-SHA256``, 客户端边下边算过一遍并比对过
(传输截断/中心改写会被当场挡下)。那一份「被校验过的内容」就是本地副本的来源,
之后不必再把本地 parquet 读一遍逐行验完整性 —— 记下当时的 sha256, 同步完只要
问中心「这一天的分区现在还是不是同一份」, 一样就说明本地那份就是当初校验过的内容。

存哪儿: ``<data_dir>/.digests/<dataset>.json`` —— 每个 dataset 一个 {日期: sha256}。
为什么不在分区目录里放 sidecar: 那是数据目录, 任何按目录扫分区的逻辑都会看到它。
"""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()


def _dir(data_dir: Path) -> Path:
    return Path(data_dir) / ".digests"


def record(data_dir: Path, dataset: str, date: str, sha256: str) -> None:
    """记下这个分区下载时校验过的 sha256 (失败只影响省一次校验, 不影响同步)。"""
    if not dataset or not date or not sha256:
        return
    path = _dir(data_dir) / f"{dataset}.json"
    try:
        with _LOCK:
            try:
                current = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(current, dict):
                    current = {}
            except (OSError, json.JSONDecodeError):
                current = {}
            current[date] = sha256
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(current, ensure_ascii=False, sort_keys=True), encoding="utf-8")
            tmp.replace(path)
    except OSError as exc:
        logger.debug("记录分区指纹失败 (ignored): %s", exc)


def recorded(data_dir: Path, dataset: str) -> dict[str, str]:
    """读回这个 dataset 记过的 {日期: sha256}。"""
    path = _dir(data_dir) / f"{dataset}.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return {str(k): str(v) for k, v in payload.items() if isinstance(v, str) and v}
