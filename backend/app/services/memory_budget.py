"""Process-visible memory budget, including Linux cgroup ancestors.

System counters keep their psutil semantics; admission and batch sizing use the
smaller container budget. No cgroup files are written by this module.

Windows 上多一路: psutil 只给物理内存, 分配上限其实是「提交量」(物理内存 +
页面文件)。页面文件将满时物理还宽裕, 但申请已经在失败 —— 所以可用量取
物理可用与提交余量里更紧的那个 (见 windows_commit_bytes)。
"""
from __future__ import annotations

import ctypes
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import psutil

_PROC_SELF = Path("/proc/self")


@dataclass(frozen=True)
class MemoryBudget:
    total_bytes: int
    available_bytes: int
    # 物理口径 (不含页面文件余量): 准入闸判断「新分配会不会全进页面文件」用它。
    # compare=False —— 它是同一次读取的旁证, 不参与预算的身份比较。
    physical_available_bytes: int = field(default=0, compare=False)


class _WindowsMemoryStatusEx(ctypes.Structure):
    """GlobalMemoryStatusEx 的入参结构 (提交上限 = 物理 + 页面文件)。"""

    _fields_ = [
        # DWORD 恒为 4 字节; 用 c_uint32 而不是 ctypes.wintypes.DWORD —— 后者
        # 只在 Windows 可导入, 而本模块要在 Linux 上也能 import。
        ("dwLength", ctypes.c_uint32),
        ("dwMemoryLoad", ctypes.c_uint32),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def windows_commit_bytes() -> tuple[int, int] | None:
    """Windows 提交量 (总提交上限, 剩余提交余量), 非 Windows 返回 None。

    psutil 的 virtual_memory() 在 Windows 上只返回物理内存, 提交上限和提交余量
    被直接丢弃; 页面文件将满时物理还宽裕, 但新的内存申请已经开始失败 ——
    只看物理可用内存会把注定失败的作业放进重任务队列。
    """
    if not sys.platform.startswith("win"):
        return None
    try:
        status = _WindowsMemoryStatusEx()
        status.dwLength = ctypes.sizeof(_WindowsMemoryStatusEx)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return None
    except (AttributeError, OSError):
        return None
    return int(status.ullTotalPageFile), int(status.ullAvailPageFile)


def allocatable_memory() -> tuple[int, int]:
    """(还能再分配多少, 可分配上限) —— 物理内存 + 虚拟内存的总和口径。

    Windows: 提交余量 / 提交上限 (GlobalMemoryStatusEx 的 ullAvailPageFile /
    ullTotalPageFile)。提交上限 = 物理内存 + 页面文件, 所以「还能再分配多少」
    已经把虚拟内存算进去了 —— 只盯物理内存会把「页面文件还能顶」的任务误判成
    内存不足, 白白杀掉一个本来跑得完的回测。

    其它平台 (Linux/容器): 物理可用 / 物理总量 (cgroup 上限已并入)。
    """
    if sys.platform.startswith("win"):
        commit = windows_commit_bytes()
        if commit is not None:
            return commit[1], commit[0]
    budget = memory_budget()
    return budget.available_bytes, budget.total_bytes


def _read_int(path: Path) -> int | None:
    try:
        value = int(path.read_text().strip())
        return value if value >= 0 else None
    except (OSError, ValueError):
        return None


def _unescape(value: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), value)


def _memory_groups() -> list[tuple[Path, Path, bool]]:
    try:
        membership = _PROC_SELF.joinpath("cgroup").read_text().splitlines()
        mounts = _PROC_SELF.joinpath("mountinfo").read_text().splitlines()
    except OSError:
        return []
    groups = []
    for line in membership:
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        unified = parts[0] == "0" and not parts[1]
        if not unified and "memory" not in parts[1].split(","):
            continue
        member = Path(_unescape(parts[2]))
        # 用 anchor 而不是 is_absolute(): Windows 上 Path("/parent/job").is_absolute()
        # 是 False (没有盘符), 但它显然是绝对路径 —— 按 anchor 判, Linux 语义不变。
        if not member.anchor or ".." in member.parts:
            continue
        for mount in mounts:
            before, sep, after = mount.partition(" - ")
            fields, filesystem = before.split(), after.split()
            if not sep or len(fields) < 5 or len(filesystem) < 3:
                continue
            if filesystem[0] != ("cgroup2" if unified else "cgroup"):
                continue
            if not unified and "memory" not in filesystem[2].split(","):
                continue
            root, point = Path(_unescape(fields[3])), Path(_unescape(fields[4]))
            try:
                relative = member.relative_to(root)
            except ValueError:
                continue
            groups.append((point / relative, point, unified))
    return groups


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _parse_counter(text: str | None, key: str) -> int | None:
    """从 "key value" 文本里取计数 (memory.events / memory.oom_control 都是这格式)。"""
    if not text:
        return None
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == key:
            try:
                return int(parts[1])
            except ValueError:
                return None
    return None


def cgroup_oom_kill_count() -> int | None:
    """本进程所在 cgroup 的 oom_kill 计数 (读不到时 None)。

    cgroup v2 用 memory.events, v1 用 memory.oom_control。进程被 OOM killer
    (系统的或 cgroup 自己的) 杀掉时计数 +1 —— 这是「内核杀了我」的确凿证据,
    比退出码 -9 本身有用得多。计数是 cgroup 本地的 (不含子 cgroup), 所以只读
    进程自己那一层: 被杀的 worker 与 API 进程同属一层, 计数得到。
    """
    for leaf, _mount, unified in _memory_groups():
        counter = _parse_counter(
            _read_text(leaf / ("memory.events" if unified else "memory.oom_control")),
            "oom_kill",
        )
        if counter is not None:
            return counter
    return None


def memory_budget(vm=None) -> MemoryBudget:
    vm = psutil.virtual_memory() if vm is None else vm
    total = int(getattr(vm, "total", vm.available))
    available = int(vm.available)
    physical = int(vm.available)
    # Windows: 「还能再分配多少」= **提交余量**(物理内存 + 页面文件), 不是物理可用。
    # 物理可用只说明有多少常驻内存, 页面文件能顶的量同样算数 —— 准入只看物理
    # 会把「页面文件还有 20GB」的作业白白挡在门外。非 Windows 无页面文件概念。
    commit = windows_commit_bytes()
    if commit is not None:
        # 提交余量可以超过物理总量 (页面文件顶的那部分) —— 所以下面不能拿 total
        # 去夹它 (total 是「RAM 有多大」, 用来判内存充裕度, 不是分配上限)。
        available = commit[1]
    for leaf, mount, unified in _memory_groups():
        current = leaf
        while True:
            usage = _read_int(current / ("memory.current" if unified else "memory.usage_in_bytes"))
            names = ("memory.max", "memory.high") if unified else ("memory.limit_in_bytes",)
            for name in names:
                limit = _read_int(current / name)
                # 'max', unreadable controls and v1's huge unlimited sentinel
                # cannot tighten the host budget. Include ancestor usage because
                # sibling processes consume the same parent allocation.
                if limit is not None and limit < int(getattr(vm, "total", vm.available)):
                    total = min(total, limit)
                    if usage is not None:
                        available = min(available, max(0, limit - usage))
                        # cgroup 限额就是容器里的物理边界, 物理口径同样受它约束
                        physical = min(physical, max(0, limit - usage))
            if current == mount:
                break
            current = current.parent
    return MemoryBudget(total, max(0, available), min(physical, total))
