"""并发写 preferences.json 不得互相覆盖。

preferences.save 的 docstring 记着这个坑: "FastAPI 同步端点跑线程池, 并行 PUT
各自基于旧快照写盘会互相覆盖", 所以 read-modify-write 整段在 _SAVE_LOCK 里。
所有 setter (含 set_realtime_quote_interval) 都必须走 save(); 自己 load +
write_text 的 setter 会在锁外拿旧快照, 把并发写入的另一个偏好整体覆盖。
"""
from __future__ import annotations

import json
import threading

import pytest

from app.services import preferences

_OTHER_KEY = "realtime_quotes_enabled"


@pytest.fixture
def prefs_path(tmp_path, monkeypatch):
    path = tmp_path / "preferences.json"
    monkeypatch.setattr(preferences, "_path", lambda: path)
    preferences._invalidate_cache()
    yield path
    preferences._invalidate_cache()


def _read(path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_interval_setter_does_not_clobber_a_concurrent_save(prefs_path, monkeypatch):
    """轮询间隔写入与另一个偏好写入并发时, 两个键都要留下。

    用一个会在第一次调用时挂起的 _read_disk 替身制造交错: 间隔 setter 拿到
    磁盘快照后停住, 另一个 save 进来, 然后间隔 setter 继续写盘。没有
    _SAVE_LOCK 时后写者会用旧快照覆盖前写者; 有锁时第二个 save 一直等到
    setter 写完, 它的 _read_disk 才看到新值。
    """
    preferences.save({_OTHER_KEY: False})

    first_read_entered = threading.Event()
    release_first_read = threading.Event()
    other_save_done = threading.Event()
    read_calls = []
    real_read_disk = preferences._read_disk

    def _read_pausing_on_first_call() -> dict:
        snapshot = real_read_disk()
        read_calls.append(1)
        if len(read_calls) == 1:
            first_read_entered.set()
            release_first_read.wait(10)
        return snapshot

    monkeypatch.setattr(preferences, "_read_disk", _read_pausing_on_first_call)

    def _set_interval() -> None:
        preferences.set_realtime_quote_interval(9.0)

    def _save_other() -> None:
        preferences.save({_OTHER_KEY: True})
        other_save_done.set()

    interval_thread = threading.Thread(target=_set_interval, name="set-interval")
    interval_thread.start()
    assert first_read_entered.wait(10), "间隔 setter 没有进入 _read_disk"

    other_thread = threading.Thread(target=_save_other, name="save-other")
    other_thread.start()
    # 有锁时另一个 save 会一直等到间隔 setter 写完 (这里超时是预期的);
    # 无锁时它会立刻写完, 随后被间隔 setter 的旧快照覆盖。
    other_save_done.wait(0.5)
    release_first_read.set()

    interval_thread.join(10)
    other_thread.join(10)
    assert not interval_thread.is_alive() and not other_thread.is_alive()

    monkeypatch.setattr(preferences, "_read_disk", real_read_disk)
    preferences._invalidate_cache()
    stored = _read(prefs_path)
    assert stored["realtime_quote_interval"] == 9.0
    assert stored[_OTHER_KEY] is True, "并发的偏好写入被间隔 setter 的旧快照覆盖了"


def test_interval_setter_keeps_existing_keys(prefs_path):
    """顺序场景: 写间隔不能丢掉文件里已有的其它偏好。"""
    preferences.save({_OTHER_KEY: True, "minute_sync_enabled": True})

    preferences.set_realtime_quote_interval(3.0)

    stored = _read(prefs_path)
    assert stored == {
        _OTHER_KEY: True,
        "minute_sync_enabled": True,
        "realtime_quote_interval": 3.0,
    }


def test_interval_setter_returns_value_and_refreshes_cache(prefs_path):
    """返回值与缓存失效行为保持不变。"""
    assert preferences.set_realtime_quote_interval(12.5) == 12.5
    assert preferences.get_realtime_quote_interval() == 12.5
