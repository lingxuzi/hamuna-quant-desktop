"""对等节点发现与选源 —— 问 tracker 要候选, 测链路延迟挑最快的那台。

流程 (P2P 方案 §4):
  1. GET  tracker /v1/candidates  → 同网段的活节点
  2. 按链路延迟排序 (HEAD /api/node/index, 不需要有效日期)
  3. 按顺序查「谁有这一天」, 第一个命中就是选源
  4. 返回那台的 base URL, 调用方从它拉整分区

协议分派: 中心 (kind=center) 的做种端点是 /v1/files + api_key; 从属节点
(kind=slave, 老版本无 kind 视同) 是 /api/node/files。中心也参与排队 —— 网段内
直连通常比公网回源快, 不再无条件跳过。

设计取舍:
  - **排序与选源分开缓存**: 链路快慢几分钟内不变 → 按 dataset + 候选指纹缓存 30s;
    「谁有这一天」每个分区都不同 → 用节点自己的日期清单本地查表, 不跨分区缓存
    结论。旧的单一缓存会返回「有别的日期但没有这天」的节点, 拿 404 回落中心,
    等于缓存让对等失效。
  - **用节点清单代替逐分区 HEAD**: 中心和从属节点都有「我有哪些天」的端点
    (中心 /v1/files/index, 从属 /api/node/index), 拉一次缓存 30s, 之后本地查表。
    逐分区 HEAD 意味着每个分区多一次往返 —— 10 年指数回补 2400 个分区就是
    2400 次额外 RTT, 实测占整轮回补 1/3 耗时。清单拿不到才回退 HEAD (老节点)。
  - **连接池**: 对等层是加速层, 传输不能比直连中心还差。模块级 httpx.get 每次
    新建 client + 新建 TCP 连接, 实测 40 次请求 5.29s vs 连接池 2.58s (2x)。
  - **候选列表也缓存**: 全量回补要拉上千个分区, 每个分区都问一次 tracker 是纯浪费。
  - 排序用 HEAD 延迟而不是读首块字节: 探测阶段拿不到某个确定存在的日期,
    而 HEAD 对不存在的分区同样能反映链路。
  - 失败一律返回 None, 调用方回落中心。对等网络是加速层, 不是正确性依赖。
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import httpx

from app.services.node_agent import _TIMEOUT, _auth_headers, mesh_ip, tracker_url

logger = logging.getLogger(__name__)

# 测延迟/探测的并发数。HEAD 很快, 并发高一点无妨。
_PROBE_CONCURRENCY = 8
# 每次选源最多对几台 HEAD 探测。前 3 台都没有, 基本说明这天谁都没有。
_PROBE_TOP_N = 3
_PROBE_TIMEOUT = 3.0
# 拉日期清单的超时。中心的清单带 sha256, 日K 量级 300KB, 给 10s。
_INDEX_TIMEOUT = 10.0

# 下载整分区的超时。最大 16MB 压缩 parquet, 局域网 5MB/s 也就 3s;
# 之前 read 给 60s, 节点假死时每个分区白等一分钟才回落中心。
_PEER_TIMEOUT = httpx.Timeout(connect=3.0, read=15.0, write=10.0, pool=3.0)

# 缓存 TTL。全量回补一次要拉上千个分区, 每个分区都问 tracker + 全候选测延迟会
# 把回补拖慢一个量级; 而节点集合和链路速度在几分钟内不会变。
# 30s: 短到能跟进节点上下线, 长到能让一整轮回补复用。
_TTL_S = 30.0

_cand_cache: tuple[float, list[dict]] | None = None
_cand_lock = threading.Lock()

# base URL -> 候选节点。随候选列表一起刷新, 免得每次探测都反查一遍。
_node_map: dict[str, dict] = {}

# key = f"{dataset}|{候选指纹}", value = (写入时刻, 按延迟升序的 base URL)
_rank_cache: dict[str, tuple[float, list[str]]] = {}
_rank_lock = threading.Lock()

# key = f"{base}|{dataset}", value = (写入时刻, 日期集合; None = 清单拿不到)
_dates_cache: dict[str, tuple[float, set[str] | None]] = {}
_dates_lock = threading.Lock()

# 进程级共享 httpx.Client。httpx 的 Client (及其连接池) 可跨线程安全共享
# (见 httpx 文档 "Concurrency")。不用线程局部: 回补每按年切一段就新建一个
# 32 线程的 ThreadPoolExecutor, 线程局部的 client 会随线程销毁而不可回收,
# 10 年回补攒下几百个未关闭的连接池。
_client_singleton: httpx.Client | None = None
_client_lock = threading.Lock()


def _client() -> httpx.Client:
    """进程级连接池 client。"""
    global _client_singleton
    c = _client_singleton
    if c is None:
        with _client_lock:
            c = _client_singleton
            if c is None:
                c = httpx.Client(timeout=_PEER_TIMEOUT, follow_redirects=True)
                _client_singleton = c
    return c


def _http_get(url: str, **kw) -> httpx.Response:
    """走连接池的 GET。测试打桩点。"""
    return _client().get(url, **kw)


def _http_head(url: str, **kw) -> httpx.Response:
    """走连接池的 HEAD。测试打桩点。"""
    return _client().head(url, **kw)


def _fetch_candidates() -> list[dict]:
    """问 tracker 要活节点。失败返回空列表 (调用方回落中心)。"""
    base = tracker_url()
    if not base:
        return []
    try:
        resp = _http_get(base + "/v1/candidates", headers=_auth_headers(), timeout=_TIMEOUT)
        if resp.status_code != 200:
            return []
        return list(resp.json().get("nodes") or [])
    except (httpx.HTTPError, ValueError) as e:
        logger.debug("tracker 候选获取失败: %s", e)
        return []


def _candidates() -> list[dict]:
    """带 TTL 的候选列表。回补期间一个 tracker 响应复用 30s。

    取数在锁内做: 回补是 16 线程并发, 锁外取数会让冷启动时打出 16 发 tracker 请求
    (惊群)。锁内串行化的代价只是首次那一下, 之后就都是缓存命中了。
    """
    global _cand_cache
    now = time.monotonic()
    with _cand_lock:
        hit = _cand_cache
        if hit and now - hit[0] < _TTL_S:
            return hit[1]
        nodes = _fetch_candidates()
        _cand_cache = (now, nodes)
        _node_map.clear()
        _node_map.update({_base_url(n): n for n in nodes})
    return nodes


def _is_center(node: dict) -> bool:
    return str(node.get("kind") or "").strip() == "center"


def _base_url(node: dict) -> str:
    # 两个端点都认 dataset/date, 只是路径不同; 端口取心跳上报值 —— 桌面版是
    # 动态端口 (3018 起找空闲), 写死会连不上。中心端口兜底 3020。
    port = node.get("port") or (3020 if _is_center(node) else 3018)
    return f"http://{node['ip']}:{port}"


def _files_path(node: dict) -> str:
    """按 kind 选做种端点: 中心 /v1/files, 从属节点 /api/node/files。"""
    return "/v1/files" if _is_center(node) else "/api/node/files"


def _auth_for(node: dict) -> dict[str, str]:
    """中心要 api_key; 从属节点只靠网段地址门禁。"""
    if not _is_center(node):
        return {}
    from app.plugins.center.provider import center_token

    tok = center_token()
    return {"Authorization": f"Bearer {tok}"} if tok else {}


def _node_of(base: str) -> dict:
    """把 base URL 还原成候选节点。探测函数保持单参签名便于打桩。"""
    hit = _node_map.get(base)
    if hit is not None:
        return hit
    for n in _candidates():
        if _base_url(n) == base:
            return n
    return {"ip": "", "port": 3018}


def _fetch_node_dates(base: str, node: dict, dataset: str) -> set[str] | None:
    """拉节点上该数据集的日期清单。拿不到返回 None (调用方回退 HEAD 探测)。"""
    try:
        r = _http_get(
            f"{base}{_index_path(node)}",
            params={"dataset": dataset},
            headers=_auth_for(node),
            timeout=_INDEX_TIMEOUT,
        )
    except httpx.HTTPError as e:
        logger.debug("节点 %s 清单获取失败: %s", base, e)
        return None
    if r.status_code != 200:
        return None
    try:
        body = r.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    dates = body.get("dates")
    if not isinstance(dates, list):
        return None
    return {str(d) for d in dates}


def _node_dates(base: str, dataset: str) -> set[str] | None:
    """节点上该数据集有哪些日期 (TTL 30s); 拿不到返回 None。

    中心和从属节点都有清单端点: 中心 /v1/files/index, 从属 /api/node/index。
    拉一次缓存 30s, 之后每个分区本地查表 —— 省掉逐分区一次 HEAD 往返。
    """
    key = f"{base}|{dataset}"
    now = time.monotonic()
    with _dates_lock:
        hit = _dates_cache.get(key)
        if hit and now - hit[0] < _TTL_S:
            return hit[1]
        # 取数在锁内: 32 个回补线程同时首次命中时, 只该发一发清单请求。
        dates = _fetch_node_dates(base, _node_of(base), dataset)
        # 键里含 base, 节点换端口就是新键; 顺手清掉过期的免得无限增长。
        for k in [k for k, (t, _) in _dates_cache.items() if now - t >= _TTL_S]:
            del _dates_cache[k]
        _dates_cache[key] = (now, dates)
    return dates


def _has_partition(base: str, dataset: str, date: str) -> bool:
    """节点有没有这一天的分区。

    清单已知 → 本地查表, 不发网络请求; 清单拿不到 (老节点没有清单端点) →
    回退 HEAD 探测。
    """
    dates = _node_dates(base, dataset)
    if dates is not None:
        return date in dates
    node = _node_of(base)
    try:
        r = _http_head(
            f"{base}{_files_path(node)}",
            params={"dataset": dataset, "date": date},
            headers=_auth_for(node),
            timeout=_PROBE_TIMEOUT,
        )
        return r.status_code == 200
    except httpx.HTTPError:
        return False


def _index_path(node: dict) -> str:
    """索引端点路径。中心是 /v1/files/index, 从属节点 /api/node/index —
    两边都回 200 (HEAD 不校验日期), 适合做纯链路测速; GET 则回日期清单。"""
    return "/v1/files/index" if _is_center(node) else "/api/node/index"


def _latency(base: str, dataset: str) -> float:
    """HEAD 索引端点的耗时 (秒)。失败返回 inf。

    用 index 而不是具体日期: 排序阶段还没有目标日期, 而且 index 对任何支持的
    数据集都回 200, 不会因为「没这天」白打一发。
    """
    node = _node_of(base)
    start = time.monotonic()
    try:
        r = _http_head(
            f"{base}{_index_path(node)}",
            params={"dataset": dataset},
            headers=_auth_for(node),
            timeout=_PROBE_TIMEOUT,
        )
    except httpx.HTTPError:
        return float("inf")
    if r.status_code != 200:
        return float("inf")
    return time.monotonic() - start


def pick_peer(dataset: str, date: str) -> str | None:
    """挑一台最快且有该分区的对等节点, 返回 base URL; 没有可用节点返回 None。

    排除本机: 自己有这一天就不该从对等拉 (调用方通常也不会问, 但防御性处理)。

    「谁有这一天」并发查前 N 台而不是串行: 串行在「这天谁都没有」时每分区要付
    N 个 RTT, 上千分区回补就是几分钟的纯等待。并发只付一个 RTT, 再按排名取
    第一个命中的。查本身多数时候只是查本地缓存的日期清单, 不打网络。
    """
    nodes = _candidates()
    top = _ranked(nodes, dataset)[:_PROBE_TOP_N]
    if not top:
        return None
    with ThreadPoolExecutor(max_workers=len(top)) as pool:
        futures = {pool.submit(_has_partition, b, dataset, date): i for i, b in enumerate(top)}
        hits = sorted(futures[f] for f in as_completed(futures) if f.result())
    return top[hits[0]] if hits else None


def fetch_partition(base: str, dataset: str, date: str) -> httpx.Response | None:
    """按节点协议拉整分区。调用方校验 sha256 并解析 parquet。

    协议差异集中在这里: 中心 /v1/files + Bearer, 从属节点 /api/node/files。
    """
    node = _node_of(base)
    try:
        return _http_get(
            f"{base}{_files_path(node)}",
            params={"dataset": dataset, "date": date},
            headers=_auth_for(node),
            timeout=_PEER_TIMEOUT,
        )
    except httpx.HTTPError as e:
        logger.warning("节点 %s 下载失败: %s", base, e)
        return None


def _fingerprint(nodes: list[dict]) -> str:
    """候选集合的稳定摘要。节点上下线/换端口 → 指纹变 → 缓存自然失效。"""
    return ",".join(sorted(
        f"{n.get('ip', '')}:{n.get('port', '')}:{n.get('kind', '')}" for n in nodes
    ))


def _ranked(nodes: list[dict], dataset: str) -> list[str]:
    """按链路延迟升序的候选 base URL。命中缓存直接返回, 否则现场测。

    同 _candidates: 测延迟在锁内做, 避免并发回补时对同一批节点重复测 N 次。
    """
    if not nodes:
        return []
    key = f"{dataset}|{_fingerprint(nodes)}"
    now = time.monotonic()
    with _rank_lock:
        hit = _rank_cache.get(key)
        if hit and now - hit[0] < _TTL_S:
            return hit[1]
        ranked = _rank_uncached(nodes, dataset)
        # 指纹会随节点上下线不断变化, 不清掉旧键字典会无限增长。
        for k in [k for k, (t, _) in _rank_cache.items() if now - t >= _TTL_S]:
            del _rank_cache[k]
        _rank_cache[key] = (now, ranked)
    return ranked


def _rank_uncached(nodes: list[dict], dataset: str) -> list[str]:
    me = mesh_ip()
    # 本机不在 EasyTier 网段内 → 所有对等地址都不可达, 探测只会白等超时。
    # 回补上千个分区时每分区白等一次 3s 会把回补拖垮, 所以这里一刀切掉。
    if not me:
        return []
    nodes = [n for n in nodes if n.get("ip") and n.get("ip") != me]
    # 按数据集能力粗筛, 减少无谓测延迟。ds_caps 为空表示该节点还没上报或老版本,
    # 不能据此排除 —— 留到 HEAD 探测再判断 (宁可多探一次, 不漏掉能用的节点)。
    nodes = [n for n in nodes if not n.get("ds_caps") or dataset in n["ds_caps"]]
    bases = [_base_url(n) for n in nodes]
    if not bases:
        return []
    with ThreadPoolExecutor(max_workers=min(len(bases), _PROBE_CONCURRENCY)) as pool:
        futures = {pool.submit(_latency, b, dataset): b for b in bases}
        timed = [(f.result(), futures[f]) for f in as_completed(futures)]
    timed.sort(key=lambda x: x[0])
    ok = [b for t, b in timed if t != float("inf")]
    if ok:
        logger.info(
            "对等候选排序: %s",
            ", ".join(
                f"{b}({t * 1000:.0f}ms)" for t, b in timed[:_PROBE_TOP_N] if t != float("inf")
            ),
        )
    return ok
