"""把 pytest 失败摘要转成 GitHub Actions 的 error annotation。

CI 的 job 日志接口对没有 admin 权限的客户端返回 403, 拿不到失败输出;
但 check-run 的 annotations 是公开可读的。把「哪条用例挂了」塞进 annotation,
排查就不用翻整份流水线日志, 也不必在 CI 里重跑一遍。

用法:
    python3 scripts/ci_pytest_annotations.py <pytest输出文件>

输出格式是 GitHub 的 workflow command: 每行 `::error title=...::正文`。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

MAX_ANNOTATIONS = 30
# pytest 的失败摘要行形如:
#   FAILED tests/test_x.py::test_y - AssertionError: ...
#   ERROR tests/test_x.py::test_y
# 收集阶段就炸时不会有 FAILED 行, 那种情况走日志尾部兜底。
FAIL_RE = re.compile(r"^(FAILED|ERROR)\s+(\S+?)(?:\s+-\s+(.*))?$")


def _escape(text: str) -> str:
    """workflow command 里 % 和换行是保留字符, 必须转义。"""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _emit(title: str, message: str) -> None:
    print(f"::error title={_escape(title)}::{_escape(message)}")


def collect_failures(text: str) -> list[str]:
    hits: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if FAIL_RE.match(line):
            hits.append(line)
    return hits


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("用法: ci_pytest_annotations.py <pytest输出文件>", file=sys.stderr)
        return 2
    path = Path(argv[1])
    text = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    hits = collect_failures(text)
    if hits:
        for line in hits[:MAX_ANNOTATIONS]:
            _emit("pytest", line)
        if len(hits) > MAX_ANNOTATIONS:
            _emit("pytest", f"... 另有 {len(hits) - MAX_ANNOTATIONS} 条失败未列出")
        return 0
    # 没有 FAILED 行: 多半是收集阶段就炸了, 或整条命令没跑起来。
    tail = [ln.strip() for ln in text.splitlines() if ln.strip()][-25:]
    if not tail:
        _emit("pytest", "pytest 输出为空 —— 命令可能没跑起来")
        return 0
    _emit("pytest", "未匹配到 FAILED 行, 日志尾部如下")
    for line in tail:
        _emit("pytest", line[:500])
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
