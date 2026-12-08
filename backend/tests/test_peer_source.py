"""对等选源: 候选过滤、延迟排序、按序校验日期、缓存拆分。

不依赖真实 tracker/网络 —— 全部在 httpx 层打桩。
"""
from __future__ import annotations

import httpx
import pytest

from app.services import peer_source as ps

NODES = [
    {"ip": "10.144.1.10", "port": 3018, "ds_caps": ["daily"]},
    {"ip": "10.144.1.11", "port": 3018, "ds_caps": ["daily", "minute"]},
    {"ip": "10.144.1.12", "port": 3018, "ds_caps": []},
]


@pytest.fixture(autouse=True)
def _clear_cache(monkeypatch):
    """模块级缓存跨用例残留会让结果依赖执行顺序。

    默认把所有 HTTP 打桩成「拿不到」: 单元测试不碰网络, 清单走不通 → 落回
    HEAD 探测分支。用例要测清单分支时自己再打桩 `_node_dates` / `_http_get`。
    """
    ps._cand_cache = None
    ps._rank_cache.clear()
    ps._dates_cache.clear()
    ps._node_map.clear()
    ps._slow_until.clear()
    ps._speed_cache.clear()
    monkeypatch.setattr(ps, "_http_get", lambda *a, **k: _Resp(404, {}))
    monkeypatch.setattr(ps, "_http_head", lambda *a, **k: _Resp(404, {}))
    yield
    ps._cand_cache = None
    ps._rank_cache.clear()
    ps._dates_cache.clear()
    ps._node_map.clear()
    ps._slow_until.clear()
    ps._speed_cache.clear()


class _Resp:
    def __init__(self, status=200, data=None):
        self.status_code = status
        self._data = data or {}

    def json(self):
        return self._data


class _Stream:
    """模拟 httpx 流式响应: 上下文管理器 + iter_bytes。"""

    def __init__(self, status=200, body=b"", headers=None, tick=None, n=1 << 20):
        self.status_code = status
        self.headers = headers or {}
        self._body = body
        self._tick = tick
        self._n = n

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_bytes(self, n=1 << 20):
        n = self._n
        for i in range(0, len(self._body), n):
            if self._tick:
                self._tick()
            yield self._body[i:i + n]


def test_candidates_returns_list(monkeypatch):
    monkeypatch.setattr(ps, "tracker_url", lambda: "http://tracker.test")
    monkeypatch.setattr(ps, "_http_get", lambda *a, **k: _Resp(200, {"nodes": NODES}))
    assert ps._fetch_candidates() == NODES


def test_candidates_empty_when_tracker_unconfigured(monkeypatch):
    """源码运行默认无 TRACKER_URL → 不做对等消费, 也不该发请求。"""
    monkeypatch.setattr(ps, "tracker_url", lambda: "")
    called = []
    monkeypatch.setattr(ps, "_http_get", lambda *a, **k: called.append(1) or _Resp(200, {}))
    assert ps._fetch_candidates() == []
    assert called == []


def test_candidates_failure_returns_empty(monkeypatch):
    def boom(*a, **k):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(ps, "_http_get", boom)
    assert ps._fetch_candidates() == []


def test_pick_peer_returns_none_without_candidates(monkeypatch):
    monkeypatch.setattr(ps, "_candidates", lambda: [])
    assert ps.pick_peer("daily", "2026-12-01") is None


def test_pick_peer_excludes_self(monkeypatch):
    monkeypatch.setattr(ps, "mesh_ip", lambda: "10.144.1.10")
    monkeypatch.setattr(ps, "_candidates", lambda: [NODES[0]])
    assert ps.pick_peer("daily", "2026-12-01") is None


def test_pick_peer_keeps_nodes_with_unknown_caps(monkeypatch):
    """ds_caps 为空 = 未知, 不能据此排除; ds_caps 明确不含才筛掉。"""
    minute_only = {"ip": "10.144.1.11", "port": 3018, "ds_caps": ["minute"]}
    unknown = {"ip": "10.144.1.12", "port": 3018, "ds_caps": []}
    monkeypatch.setattr(ps, "mesh_ip", lambda: "10.144.0.2")
    monkeypatch.setattr(ps, "_candidates", lambda: [minute_only, unknown])
    probed = []

    def _probe(base, *a):
        probed.append(base)
        return base.endswith(".12:3018")  # 只有 ds_caps 为空那台有

    monkeypatch.setattr(ps, "_has_partition", _probe)
    monkeypatch.setattr(ps, "_latency", lambda *a: 0.01)
    assert ps.pick_peer("daily", "2026-12-01") == "http://10.144.1.12:3018"
    # .11 明确声明只有 minute, 不该被探测
    assert not any(".11:3018" in b for b in probed)


def test_pick_peer_prefers_faster_node_among_hits(monkeypatch):
    """两台都有这天时取更快的, 与并发返回顺序无关。"""
    monkeypatch.setattr(ps, "mesh_ip", lambda: "10.144.0.2")
    monkeypatch.setattr(ps, "_candidates", lambda: NODES[:2])
    # .10 快, .11 慢
    monkeypatch.setattr(ps, "_latency", lambda b, *a: 0.05 if b.endswith(".10:3018") else 0.5)
    monkeypatch.setattr(ps, "_has_partition", lambda *a: True)
    assert ps.pick_peer("daily", "2026-12-01") == "http://10.144.1.10:3018"


def test_pick_peer_falls_to_slower_node_when_fastest_lacks_date(monkeypatch):
    monkeypatch.setattr(ps, "mesh_ip", lambda: "10.144.0.2")
    monkeypatch.setattr(ps, "_candidates", lambda: NODES[:2])
    monkeypatch.setattr(ps, "_latency", lambda b, *a: 0.05 if b.endswith(".10:3018") else 0.5)
    monkeypatch.setattr(ps, "_has_partition", lambda b, *a: b.endswith(".11:3018"))
    assert ps.pick_peer("daily", "2026-12-01") == "http://10.144.1.11:3018"


def test_off_mesh_returns_none_without_probing(monkeypatch):
    """没建 TUN 时对等地址都不可达, 不该每分区白等超时。"""
    monkeypatch.setattr(ps, "mesh_ip", lambda: "")
    monkeypatch.setattr(ps, "_candidates", lambda: NODES)
    called = []

    def _lat(*a):
        called.append(a)
        return 0.01

    monkeypatch.setattr(ps, "_latency", _lat)
    monkeypatch.setattr(ps, "_has_partition", _lat)
    assert ps.pick_peer("daily", "2026-12-01") is None
    assert called == []


def test_pick_peer_none_when_no_node_has_partition(monkeypatch):
    monkeypatch.setattr(ps, "mesh_ip", lambda: "10.144.0.2")
    monkeypatch.setattr(ps, "_candidates", lambda: NODES[:2])
    monkeypatch.setattr(ps, "_latency", lambda *a: 0.01)
    monkeypatch.setattr(ps, "_has_partition", lambda *a: False)
    assert ps.pick_peer("daily", "2026-12-01") is None


def test_ranking_cached_but_date_still_verified(monkeypatch):
    """排序缓存命中后, 另一天仍要 HEAD 验证 —— 否则会拿到没有该天的节点。"""
    monkeypatch.setattr(ps, "mesh_ip", lambda: "10.144.0.2")
    monkeypatch.setattr(ps, "_candidates", lambda: NODES[:2])
    monkeypatch.setattr(ps, "_latency", lambda b, *a: 0.01 if b.endswith(".10:3018") else 0.5)
    calls = {"latency": 0}

    def _lat(base, *a):
        calls["latency"] += 1
        return 0.01 if base.endswith(".10:3018") else 0.5

    monkeypatch.setattr(ps, "_latency", _lat)
    present = {"2026-12-01": ".10", "2026-12-02": ".11"}

    def _probe(base, _ds, date):
        return base.endswith(present[date] + ":3018")

    monkeypatch.setattr(ps, "_has_partition", _probe)

    assert ps.pick_peer("daily", "2026-12-01") == "http://10.144.1.10:3018"
    n_after_first = calls["latency"]
    # 第二天: 排序应复用缓存, 不再测延迟
    assert ps.pick_peer("daily", "2026-12-02") == "http://10.144.1.11:3018"
    assert calls["latency"] == n_after_first


def test_candidates_cached_across_picks(monkeypatch):
    """回补上千个分区时不能每个分区都问一次 tracker。"""
    calls = {"n": 0}

    def _fetch():
        calls["n"] += 1
        return list(NODES[:2])

    monkeypatch.setattr(ps, "_fetch_candidates", _fetch)
    monkeypatch.setattr(ps, "mesh_ip", lambda: "10.144.0.2")
    monkeypatch.setattr(ps, "_latency", lambda *a: 0.01)
    monkeypatch.setattr(ps, "_has_partition", lambda *a: True)

    ps.pick_peer("daily", "2026-12-01")
    ps.pick_peer("daily", "2026-12-02")
    assert calls["n"] == 1


def test_pick_peer_includes_center_by_latency(monkeypatch):
    """中心参与排队: 延迟最低就选它, 用 /v1/files + api_key 探测。"""
    center = {"ip": "10.144.0.2", "port": 3020, "kind": "center", "ds_caps": ["daily"]}
    client = {"ip": "10.144.1.11", "port": 3018, "kind": "slave", "ds_caps": ["daily"]}
    monkeypatch.setattr(ps, "mesh_ip", lambda: "10.144.1.9")
    monkeypatch.setattr(ps, "_candidates", lambda: [center, client])
    # 中心近 (同网段家宽), 从属节点绕远
    monkeypatch.setattr(ps, "_latency", lambda b, *a: 0.01 if ":3020" in b else 0.5)
    seen = []

    def _probe(base, tag):
        seen.append((base, tag))
        return True

    from app.plugins.center import provider as center_provider

    monkeypatch.setattr(center_provider, "center_token", lambda: "hqc_k")

    def _head(url, headers=None, **kw):
        seen.append((url, headers or {}))
        return type("R", (), {"status_code": 200})()

    monkeypatch.setattr(ps, "_http_head", _head)
    assert ps.pick_peer("daily", "2026-12-01") == "http://10.144.0.2:3020"
    paths = [u for u, _ in seen if isinstance(u, str)]
    assert any(u.endswith("/v1/files") for u in paths)
    auths = [h for u, h in seen if isinstance(h, dict)]
    assert any(h.get("Authorization") == "Bearer hqc_k" for h in auths)

def test_slave_nodes_have_no_bearer(monkeypatch):
    """从属节点走 /api/node/files, 不加 Authorization (网段地址即门禁)。"""
    node = {"ip": "10.144.1.11", "port": 3018, "kind": "slave"}
    monkeypatch.setattr(ps, "_candidates", lambda: [node])
    seen = {}

    def _head(url, headers=None, **kw):
        seen["url"], seen["headers"] = url, headers or {}
        return type("R", (), {"status_code": 200})()

    monkeypatch.setattr(ps, "_http_head", _head)
    assert ps._has_partition("http://10.144.1.11:3018", "daily", "2026-12-01")
    assert seen["url"].endswith("/api/node/files")
    assert "Authorization" not in seen["headers"]


def test_tracker_auth_headers_follow_stored_token(monkeypatch):
    from app.services import node_agent

    monkeypatch.setattr(node_agent, "tracker_token", lambda: "v1.1.abc")
    assert node_agent._auth_headers() == {"Authorization": "Bearer v1.1.abc"}
    monkeypatch.setattr(node_agent, "tracker_token", lambda: "")
    assert node_agent._auth_headers() == {}


def test_heartbeat_sends_kind_slave_and_api_key(monkeypatch):
    from app.services import node_agent

    monkeypatch.setattr(node_agent, "tracker_url", lambda: "http://tracker.test")
    monkeypatch.setattr(node_agent, "mesh_ip", lambda: "10.144.1.18")
    monkeypatch.setattr(node_agent, "_ds_caps", lambda: ["daily"])
    monkeypatch.setattr(node_agent, "tracker_token", lambda: "v1.1.abc")
    seen = {}

    class _R:
        status_code = 200

    def _post(url, **kw):
        seen.update(kw)
        return _R()

    monkeypatch.setattr(node_agent.httpx, "post", _post)
    assert node_agent._send_once() is True
    assert seen["json"]["kind"] == "slave"
    assert seen["headers"] == {"Authorization": "Bearer v1.1.abc"}


def test_node_agent_mesh_ip_rejects_non_mesh(monkeypatch):
    from app.services import node_agent

    class _Sock:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def settimeout(self, _):
            pass

        def connect(self, _):
            pass

        def getsockname(self):
            return ("192.168.1.21", 12345)

    monkeypatch.setattr(node_agent.socket, "socket", lambda *a, **k: _Sock())
    assert node_agent.mesh_ip() == ""


def test_node_agent_mesh_ip_accepts_mesh(monkeypatch):
    from app.services import node_agent

    class _Sock:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def settimeout(self, _):
            pass

        def connect(self, _):
            pass

        def getsockname(self):
            return ("10.144.1.18", 12345)

    monkeypatch.setattr(node_agent.socket, "socket", lambda *a, **k: _Sock())
    assert node_agent.mesh_ip() == "10.144.1.18"


def test_send_once_skips_when_tracker_unconfigured(monkeypatch):
    """没配 TRACKER_URL 时不该发心跳 —— 开发机不该出现在别人的候选列表里。"""
    from app.services import node_agent

    monkeypatch.setattr(node_agent, "tracker_url", lambda: "")
    called = []
    monkeypatch.setattr(node_agent.httpx, "post", lambda *a, **k: called.append(1))
    assert node_agent._send_once() is False
    assert called == []


def test_send_once_posts_to_configured_tracker(monkeypatch):
    from app.services import node_agent

    monkeypatch.setattr(node_agent, "tracker_url", lambda: "http://tracker.test")
    monkeypatch.setattr(node_agent, "mesh_ip", lambda: "10.144.1.18")
    monkeypatch.setattr(node_agent, "_ds_caps", lambda: ["daily"])
    seen = {}

    class _R:
        status_code = 200

    def _post(url, **kw):
        seen["url"] = url
        seen["body"] = kw.get("json")
        return _R()

    monkeypatch.setattr(node_agent.httpx, "post", _post)
    node_agent.configure(3042)
    assert node_agent._send_once() is True
    assert seen["url"] == "http://tracker.test/v1/node/heartbeat"
    assert seen["body"]["port"] == 3042
    assert seen["body"]["ip"] == "10.144.1.18"

def test_fetch_partition_dispatches_by_kind(monkeypatch):
    """下载也按 kind 走两条路: 中心带 Bearer, 从属不带。"""
    center = {"ip": "10.144.0.2", "port": 3020, "kind": "center"}
    slave = {"ip": "10.144.1.11", "port": 3018, "kind": "slave"}
    monkeypatch.setattr(ps, "_candidates", lambda: [center, slave])
    from app.plugins.center import provider as center_provider

    monkeypatch.setattr(center_provider, "center_token", lambda: "hqc_k")
    seen = []

    def _stream(url, headers=None, **kw):
        seen.append((url, headers or {}))
        return _Stream(200)

    monkeypatch.setattr(ps, "_http_stream", _stream)
    ps.fetch_partition("http://10.144.0.2:3020", "daily", "2026-12-01")
    ps.fetch_partition("http://10.144.1.11:3018", "daily", "2026-12-01")
    assert seen[0][0].endswith("/v1/files")
    assert seen[0][1].get("Authorization") == "Bearer hqc_k"
    assert seen[1][0].endswith("/api/node/files")
    assert "Authorization" not in seen[1][1]


# ── 日期清单代替逐分区 HEAD ──────────────────────────────────────
def test_has_partition_uses_node_date_list(monkeypatch):
    """清单已知时本地查表, 不发 HEAD —— 逐分区 HEAD 是回补慢的主因之一。"""
    monkeypatch.setattr(ps, "_node_dates", lambda base, ds: {"2026-12-01"})
    monkeypatch.setattr(
        ps, "_http_head", lambda *a, **k: pytest.fail("清单已知时不该再发 HEAD"),
    )
    assert ps._has_partition("http://10.144.1.11:3018", "daily", "2026-12-01")
    assert not ps._has_partition("http://10.144.1.11:3018", "daily", "2026-12-02")


def test_node_dates_fetched_once_per_dataset(monkeypatch):
    """清单拉一次缓存 30s, 之后每个分区本地查表。"""
    node = {"ip": "10.144.1.11", "port": 3018, "kind": "slave"}
    monkeypatch.setattr(ps, "_candidates", lambda: [node])
    calls = {"n": 0}

    def _get(url, params=None, **kw):
        calls["n"] += 1
        assert url.endswith("/api/node/index")
        return _Resp(200, {"dataset": params["dataset"], "dates": ["2026-12-01"]})

    monkeypatch.setattr(ps, "_http_get", _get)
    assert ps._node_dates("http://10.144.1.11:3018", "daily") == {"2026-12-01"}
    assert ps._node_dates("http://10.144.1.11:3018", "daily") == {"2026-12-01"}
    assert calls["n"] == 1
    ps._node_dates("http://10.144.1.11:3018", "minute")
    assert calls["n"] == 2  # 不同数据集另算一份


def test_node_dates_unavailable_falls_back_to_head(monkeypatch):
    """清单端点挂了 → 返回 None, 调用方回退 HEAD 探测 (不能打死选源)。"""
    node = {"ip": "10.144.1.11", "port": 3018, "kind": "slave"}
    monkeypatch.setattr(ps, "_candidates", lambda: [node])
    monkeypatch.setattr(ps, "_http_get", lambda *a, **k: _Resp(404, {}))
    assert ps._node_dates("http://10.144.1.11:3018", "daily") is None


def test_pick_peer_prefers_faster_node_by_date_list(monkeypatch):
    """清单路径下同样按延迟取最快的那台, 且不再发任何 HEAD。"""
    monkeypatch.setattr(ps, "mesh_ip", lambda: "10.144.0.2")
    monkeypatch.setattr(ps, "_candidates", lambda: NODES[:2])
    monkeypatch.setattr(ps, "_latency", lambda b, *a: 0.05 if b.endswith(".10:3018") else 0.5)
    monkeypatch.setattr(
        ps, "_node_dates",
        lambda base, ds: {"2026-12-01"} if base.endswith(".10:3018") else set(),
    )
    monkeypatch.setattr(
        ps, "_http_head", lambda *a, **k: pytest.fail("清单已知时不该再发 HEAD"),
    )
    assert ps.pick_peer("daily", "2026-12-01") == "http://10.144.1.10:3018"
    assert ps.pick_peer("daily", "2026-12-02") is None


def test_fetch_partition_uses_tight_read_timeout(monkeypatch):
    """整分区下载的 read 超时要收紧 —— 节点假死时每个分区不能白等一分钟。"""
    node = {"ip": "10.144.1.11", "port": 3018, "kind": "slave"}
    monkeypatch.setattr(ps, "_candidates", lambda: [node])
    seen = {}

    def _stream(url, params=None, headers=None, timeout=None, **kw):
        seen["timeout"] = timeout
        return _Stream(200)

    monkeypatch.setattr(ps, "_http_stream", _stream)
    ps.fetch_partition("http://10.144.1.11:3018", "daily", "2026-12-01")
    assert seen["timeout"].read == 15.0


# ── 吞吐量判据: 延迟低不等于能下动 ──────────────────────────────
def test_fetch_partition_rejects_trickle_node(monkeypatch):
    """延迟低但只有 25KB/s 的节点: 下完也要判慢 —— 否则 16MB 分区要十几分钟。"""
    node = {"ip": "10.144.1.126", "port": 3018, "kind": "slave"}
    monkeypatch.setattr(ps, "_candidates", lambda: [node])
    clock = {"t": 0.0}
    monkeypatch.setattr(ps.time, "monotonic", lambda: clock["t"])
    body = b"x" * (512 * 1024)

    def _tick():
        clock["t"] += 1.0  # 每 64KB 花 1s → 64KB/s

    monkeypatch.setattr(
        ps, "_http_stream",
        lambda *a, **k: _Stream(200, body, tick=_tick, n=64 * 1024),
    )
    assert ps.fetch_partition("http://10.144.1.126:3018", "minute", "2026-12-04") is None
    assert ps._is_slow("http://10.144.1.126:3018")


def test_fetch_partition_accepts_fast_node(monkeypatch):
    """同体积、几十毫秒下完的节点正常返回, 不能被速率判据误杀。"""
    node = {"ip": "10.144.1.130", "port": 3018, "kind": "slave"}
    monkeypatch.setattr(ps, "_candidates", lambda: [node])
    clock = {"t": 0.0}
    monkeypatch.setattr(ps.time, "monotonic", lambda: clock["t"])

    def _tick():
        clock["t"] += 0.005

    body = b"x" * (512 * 1024)
    monkeypatch.setattr(
        ps, "_http_stream",
        lambda *a, **k: _Stream(200, body, tick=_tick, n=64 * 1024),
    )
    r = ps.fetch_partition("http://10.144.1.130:3018", "minute", "2026-12-04")
    assert r is not None and r.content == body
    assert not ps._is_slow("http://10.144.1.130:3018")


def test_fetch_partition_rejects_download_past_deadline(monkeypatch):
    """单次读都不超时, 但总时长超上限也要掐断 —— httpx 的 read 是单次读超时。

    构造「速度够快 (3MB/s, 速率判据放行) 但分区太大下不完」的场景, 确认走的
    是 deadline 分支而不是速率分支。
    """
    node = {"ip": "10.144.1.126", "port": 3018, "kind": "slave"}
    monkeypatch.setattr(ps, "_candidates", lambda: [node])
    monkeypatch.setattr(ps, "_DOWNLOAD_DEADLINE_S", 1.0)
    clock = {"t": 0.0}
    monkeypatch.setattr(ps.time, "monotonic", lambda: clock["t"])

    def _tick():
        clock["t"] += 0.6  # 每 2MB 花 0.6s → ~3.3MB/s, 速率永远合格

    monkeypatch.setattr(
        ps, "_http_stream",
        lambda *a, **k: _Stream(200, b"z" * (6 << 20), tick=_tick, n=2 << 20),
    )
    assert ps.fetch_partition("http://10.144.1.126:3018", "minute", "2026-12-04") is None
    assert ps._is_slow("http://10.144.1.126:3018")


def test_pick_peer_skips_node_in_slow_cooldown(monkeypatch):
    """冷却中的节点即使排名第一也不该再被选中。"""
    monkeypatch.setattr(ps, "mesh_ip", lambda: "10.144.0.2")
    monkeypatch.setattr(ps, "_candidates", lambda: NODES[:2])
    monkeypatch.setattr(ps, "_latency", lambda b, *a: 0.05 if b.endswith(".10:3018") else 0.5)
    monkeypatch.setattr(ps, "_has_partition", lambda *a: True)
    ps._mark_slow("http://10.144.1.10:3018", "test")
    assert ps.pick_peer("daily", "2026-12-01") == "http://10.144.1.11:3018"


def test_slow_cooldown_expires(monkeypatch):
    monkeypatch.setattr(ps.time, "monotonic", lambda: 1000.0)
    ps._mark_slow("http://10.144.1.10:3018", "test")
    assert ps._is_slow("http://10.144.1.10:3018")
    monkeypatch.setattr(ps.time, "monotonic", lambda: 1000.0 + ps._SLOW_TTL_S + 1)
    assert not ps._is_slow("http://10.144.1.10:3018")


def test_http_client_is_reused_within_thread():
    """同线程复用同一个连接池 —— 模块级 httpx.get 每次都新建 TCP 连接。"""
    assert ps._client() is ps._client()


def test_http_client_shared_across_threads():
    """跨线程共用一个连接池。

    回补每按年切一段就新建一个 32 线程的 executor; 若 client 是线程局部的,
    每个线程各建一个且随线程销毁不可回收 —— 10 年回补攒下几百个未关闭连接池。
    """
    import threading as _t

    seen: list[object] = []
    threads = [_t.Thread(target=lambda: seen.append(ps._client())) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len({id(c) for c in seen}) == 1

# ── 吞吐测速 ───────────────────────────────────────────────────────────

class _CountingStream(_Stream):
    """记录实际被读走的字节数, 用来证明「读够 1MB 就断开」。"""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.read = 0

    def iter_bytes(self, n=1 << 20):
        for chunk in super().iter_bytes(n):
            self.read += len(chunk)
            yield chunk

def test_measure_speed_ranges_first_probe_bytes_only(monkeypatch):
    """测速只拉 1MB: 服务端不认 Range 回整包时, 读够也要立刻断开。"""
    seen: dict = {}
    stream = _CountingStream(body=b"x" * (4 * 1024 * 1024))

    def _stream(url, **kw):
        seen.update(kw)
        return stream

    monkeypatch.setattr(ps, "_http_stream", _stream)
    monkeypatch.setattr(ps, "_node_dates", lambda b, d: {"2026-11-30", "2026-12-01"})

    assert ps._measure_speed("http://10.144.1.10:3018", "daily") > 0
    assert seen["headers"]["Range"] == "bytes=0-1048575"
    # 取清单里最新的一天, 不是随便一天
    assert seen["params"] == {"dataset": "daily", "date": "2026-12-01"}
    assert stream.read == ps._SPEED_PROBE_BYTES

def test_measure_speed_zero_when_no_dates(monkeypatch):
    monkeypatch.setattr(ps, "_node_dates", lambda b, d: None)
    monkeypatch.setattr(ps, "_http_stream", lambda *a, **k: _Stream(body=b"x"))
    assert ps._measure_speed("http://10.144.1.10:3018", "daily") == 0.0

def test_measure_speed_zero_on_http_error(monkeypatch):
    def boom(*a, **k):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(ps, "_node_dates", lambda b, d: {"2026-12-01"})
    monkeypatch.setattr(ps, "_http_stream", boom)
    assert ps._measure_speed("http://10.144.1.10:3018", "daily") == 0.0

def test_ranking_weights_throughput_over_pure_latency(monkeypatch):
    """40ms 但只有 20KB/s 的节点不该排在 200ms / 10MB/s 的前面。

    按典型 16MB 分区折算: 前者 ~800s, 后者 ~1.8s —— 延迟差距可忽略。
    """
    monkeypatch.setattr(ps, "mesh_ip", lambda: "10.144.0.2")
    monkeypatch.setattr(ps, "_candidates", lambda: NODES[:2])
    slow_link = "http://10.144.1.10:3018"
    monkeypatch.setattr(ps, "_latency", lambda b, *a: 0.04 if b == slow_link else 0.2)
    monkeypatch.setattr(
        ps, "_measure_speed", lambda b, *a: 0.02 if b == slow_link else 10.0
    )
    assert ps._ranked(NODES[:2], "daily") == ["http://10.144.1.11:3018", slow_link]

def test_ranking_falls_back_to_latency_when_speed_unknown(monkeypatch):
    """吞吐测不出 (老节点/没分区) 时退回纯延迟排序, 不能把节点全判死。"""
    monkeypatch.setattr(ps, "mesh_ip", lambda: "10.144.0.2")
    monkeypatch.setattr(ps, "_candidates", lambda: NODES[:2])
    monkeypatch.setattr(ps, "_latency", lambda b, *a: 0.05 if b.endswith(".10:3018") else 0.5)
    monkeypatch.setattr(ps, "_measure_speed", lambda b, *a: 0.0)
    assert ps._ranked(NODES[:2], "daily") == ["http://10.144.1.10:3018",
                                              "http://10.144.1.11:3018"]

def test_speeds_cached_within_ttl(monkeypatch):
    calls: list[str] = []

    def _measure(base, dataset):
        calls.append(base)
        return 1.0

    monkeypatch.setattr(ps, "_measure_speed", _measure)
    bases = ["http://10.144.1.10:3018", "http://10.144.1.11:3018"]
    assert ps._speeds(bases, "daily") == {b: 1.0 for b in bases}
    assert ps._speeds(bases, "daily") == {b: 1.0 for b in bases}
    assert calls == bases

def test_ranking_estimates_unknown_speed_at_median(monkeypatch):
    """测不出吞吐的老节点按已测中位数估速, 不该被涓流节点挤到后面。"""
    monkeypatch.setattr(ps, "mesh_ip", lambda: "10.144.0.2")
    monkeypatch.setattr(ps, "_candidates", lambda: NODES)
    trickle = "http://10.144.1.10:3018"
    fast = "http://10.144.1.11:3018"
    monkeypatch.setattr(ps, "_latency", lambda b, *a: {
        trickle: 0.04, fast: 0.2,
    }.get(b, 0.3))
    # .12 没有清单 → _measure_speed 返回 0 (未知); 已测值是 0.001 与 10 MB/s。
    monkeypatch.setattr(ps, "_measure_speed", lambda b, *a: {
        trickle: 0.001, fast: 10.0,
    }.get(b, 0.0))
    ranked = ps._ranked(NODES, "daily")
    assert ranked[0] == fast
    assert ranked[-1] == trickle
