"""ElTdxClient 连接池自愈: 致命连接错误时丢弃坏 client 并重试一次。

回归真实故障: eltdx 3.3.7 原生引擎某次请求后报 "7709 runtime command channel
is closed", epoch 失效, 整池连带日K/分钟/维表/探针一起挂; 旧实现持坏
client 不放, 直到进程重启才恢复。现改为: 连接级致命错误 → 重建 + 重试一次。
"""
from __future__ import annotations

import pytest

from ingest.client import ElTdxClient, ElTdxError


class _BadSub:
    def call(self):
        raise RuntimeError("7709 runtime command channel is closed")


class _OkSub:
    def call(self):
        return "ok"


class _FakeClient:
    def __init__(self, sub):
        self.sub = sub
        self.closed = False

    def close(self):
        self.closed = True


def test_fatal_error_rebuilds_and_retries(monkeypatch):
    """首次连到坏池 (致命错) → 重建 → 第二次用新 client 成功。"""
    created = []

    def fake_conn():
        # 第一次返回坏 client, 之后返回好 client
        if not created:
            created.append("bad")
            return _FakeClient(_BadSub())
        return _FakeClient(_OkSub())

    c = ElTdxClient()
    monkeypatch.setattr(c, "_conn", fake_conn)
    result = c._guard("测试", lambda cl: cl.sub.call)
    assert result == "ok"
    assert created == ["bad"]  # 首次用了坏 client, 重试改用新 client


def test_non_fatal_error_not_retried(monkeypatch):
    """非连接级错误 (单票业务失败) 直接抛 ElTdxError, 不重建不重试。"""
    calls = []

    def make_fn(cl):
        def f(*a, **k):
            calls.append(1)
            raise ValueError("该票无数据")
        return f

    c = ElTdxClient()
    monkeypatch.setattr(c, "_conn", lambda: _FakeClient(_OkSub()))
    with pytest.raises(ElTdxError):
        c._guard("测试", make_fn)
    assert len(calls) == 1  # 只试一次


def test_fatal_error_gives_up_after_one_retry(monkeypatch):
    """两次都致命: 重试一次后仍失败, 抛 ElTdxError, 不死循环。"""
    attempts = []

    def make_fn(cl):
        def f(*a, **k):
            attempts.append(1)
            raise RuntimeError("runtime command channel is closed")
        return f

    c = ElTdxClient()
    monkeypatch.setattr(c, "_conn", lambda: _FakeClient(_OkSub()))
    with pytest.raises(ElTdxError):
        c._guard("测试", make_fn)
    assert len(attempts) == 2  # 原始 + 一次重试
