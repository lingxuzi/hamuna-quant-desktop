"""每任务的「自动调度」开关 —— 关闭后只停「按日程自动跑」，手动按钮仍可用。

为什么用一个小 JSON 而不是环境变量: 开关要能在控制台热切换、且重启后保持；
环境变量改一次得重启容器，控制台就失去意义。

状态落 ``data/.ingest_auto.json`` 的 ``{"disabled": [任务名...]}``。
文件缺失 / 损坏 / 无该键一律视为「全部启用」—— 默认全自动，误删文件不该让中心断更。
"""

from __future__ import annotations

import json
from pathlib import Path

_FILENAME = ".ingest_auto.json"


def _path(data_dir: Path) -> Path:
    return Path(data_dir) / _FILENAME


def load_disabled(data_dir: Path) -> set[str]:
    """已关闭自动调度的任务名集合。任何读取问题都退化为空集（全启用）。"""
    try:
        data = json.loads(_path(data_dir).read_text(encoding="utf-8"))
        return {str(x) for x in data.get("disabled", [])}
    except Exception:  # noqa: BLE001 — 缺失/损坏都按「全启用」处理
        return set()


def save_disabled(data_dir: Path, disabled: set[str]) -> None:
    p = _path(data_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps({"disabled": sorted(disabled)}, ensure_ascii=False)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(p)


class AutoState:
    """带 mtime 缓存的开关读取器，供 1s 调度循环免每次读盘。"""

    def __init__(self, data_dir: Path) -> None:
        self._dir = Path(data_dir)
        self._mtime: int | None = None
        self._disabled: set[str] = set()

    def disabled(self) -> set[str]:
        try:
            mt = _path(self._dir).stat().st_mtime_ns
        except FileNotFoundError:
            self._mtime, self._disabled = None, set()
            return self._disabled
        if mt != self._mtime:
            self._mtime = mt
            self._disabled = load_disabled(self._dir)
        return self._disabled
