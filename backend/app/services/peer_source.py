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
  - **延迟低不等于吞吐够**: HEAD 只测往返, 实测某节点 40ms 延迟却只有
    14~25KB/s, 16MB 分区要拖十几分钟, 而中心 1s 下完。httpx 的 read 超时是
    「单次读」超时, 慢速涓流永不触发。所以 (a) 排序时对延迟前 N 台用 Range
    真拉 1MB 分区测吞吐, 把「拉一个典型分区要多久」折算进排序键; (b) 下载仍按
    整包总时长掐断, 超时的节点记入慢节点表 5 分钟内不再入选。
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

# 单分区下载的总时长上限。httpx 的 read 是「单次读」超时 —— 每来一块就重置,
# 14~25KB/s 的涓流永远不触发它, 16MB 分区能拖十几分钟。20s 够最慢的正经节点
# (16MB @ 1MB/s) 下完, 再久就是在涓流。
_DOWNLOAD_DEADLINE_S = 20.0
# 下完但均速低于此值同样判慢。中心实测 ~17MB/s, 低于 512KB/s 的对等节点比
# 回源还慢, 留着只会让整轮回补更慢。传输时间从收到响应头开始算 (不含建连)。
# ponytail: 阈值是内网实测经验值, 换公网/慢速骨干节点时按实测调。
_MIN_BYTES_PER_S = 512 * 1024
# 均速从第几秒开始判。给快节点一个豁免期: 小分区几十毫秒就下完, 算出来的速率
# 是噪声; 而涓流节点 3s 只到 75KB, 一次判慢的代价从 20s 降到 3s。
_DOWNLOAD_GRACE_S = 3.0
# 流式读的块大小。判据每块查一次, 块越小掐得越早: 25KB/s 的节点读 64KB 要 2.5s,
# 读 1MB 要 40s —— 用 1MB 的话 20s 上限要等这一块读完才生效 (实测 35s 才断)。
_DOWNLOAD_CHUNK = 64 * 1024
# 慢节点冷却时间。整轮回补要拉上千分区, 30s 的排序缓存不够用。
# 判慢一次要付上面那段探测的时间 (实测 4.4s), 冷却期越长, 一小时回补白试的
# 次数越少 (120s → 30 次; 300s → 12 次)。误判代价很小 —— 回落中心本来就更快。
# ponytail: 节点修好后最多 5 分钟才会被重新采用; 内网可接受, 公网节点需调短。
_SLOW_TTL_S = 300.0

# 缓存 TTL。全量回补一次要拉上千个分区, 每个分区都问 tracker + 全候选测延迟会
# 把回补拖慢一个量级; 而节点集合和链路速度在几分钟内不会变。
# 30s: 短到能跟进节点上下线, 长到能让一整轮回补复用。
_TTL_S = 30.0

# ── 吞吐测速 (排序权重) ────────────────────────────────────────────────
# 延迟只测一次往返, 判不出 40ms / 25KB/s 这种涓流节点。这里对延迟排名前 N 台
# 真拉一小段分区 (Range 1MB) 测速率, 排序键改成「延迟 + 拉一个典型分区的耗时」,
# 与延迟同量纲。只当排序权重: pick_peer 仍从前 3 台里按「谁有这天」取第一个,
# 多点容错不因测速锁定单台。
_SPEED_PROBE_BYTES = 1024 * 1024
# 只测延迟前 5 台: pick_peer 只用前 3 台, 再多测是给永远不会入选的节点白拉 1MB。
_SPEED_PROBE_N = 5
# 吞吐是链路属性, 十分钟内不变; 长 TTL 让一整轮回补只付一次探测成本。
_SPEED_TTL_S = 600.0
# 读超时给 10s: 1MB @ 100KB/s 正好 10s, 更慢的节点本来就不该入选。
_SPEED_TIMEOUT = httpx.Timeout(connect=_PROBE_TIMEOUT, read=10.0, write=10.0, pool=3.0)
# 折算用的典型分区大小 (压缩 parquet)。只影响排序, 不参与任何正确性判断。
_TYPICAL_PARTITION_BYTES = 16 * 1024 * 1024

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

# base URL -> 冷却到期时刻。下载超时或均速过低的节点, 一段时间内不再入选。
_slow_until: dict[str, float] = {}
_slow_lock = threading.Lock()

# base URL -> (写入时刻, 吞吐 MB/s)。0 = 测不出 (没分区/探测失败), 排序时回落延迟。
_speed_cache: dict[str, tuple[float, float]] = {}
_speed_lock = threading.Lock()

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


def _http_stream(url: str, **kw):
    """走连接池的流式 GET (返回上下文管理器)。测试打桩点。

    整分区不能用 _http_get: 它会先把 resp 建好再交给调用方 iter_bytes, 期间
    没有任何总时长上限, 慢节点能拖十几分钟。流式读才能在每块之后掐表。
    """
    return _client().stream("GET", url, **kw)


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


def _mark_slow(base: str, why: str) -> None:
    """把节点记入冷却表, 一段时间内不再入选。"""
    with _slow_lock:
        _slow_until[base] = time.monotonic() + _SLOW_TTL_S
    logger.warning("对等节点 %s 过慢 (%s), %ds 内不再选用", base, why, int(_SLOW_TTL_S))


def _is_slow(base: str) -> bool:
    now = time.monotonic()
    with _slow_lock:
        until = _slow_until.get(base)
        if until is None:
            return False
        if until <= now:
            del _slow_until[base]
            return False
        return True


def _measure_speed(base: str, dataset: str) -> float:
    """真下一段分区测吞吐 (MB/s)。测不出返回 0。

    优先 Range 只要前 1MB; 服务端不认 Range (回 200 整包) 也不会整包拉下来 ——
    流式读够 1MB 就 break, with 退出即断开。日期取节点清单里最新的那天:
    测的是「拉一个真实分区」的速率, 不是空响应。
    """
    dates = _node_dates(base, dataset)
    if not dates:
        return 0.0
    node = _node_of(base)
    headers = {**_auth_for(node), "Range": f"bytes=0-{_SPEED_PROBE_BYTES - 1}"}
    got = 0
    try:
        with _http_stream(
            f"{base}{_files_path(node)}",
            params={"dataset": dataset, "date": max(dates)},
            headers=headers,
            timeout=_SPEED_TIMEOUT,
        ) as r:
            if r.status_code not in (200, 206):
                return 0.0
            # 计时从响应头到手开始: 建连/往返已经由 _latency 计过, 不重复算。
            start = time.monotonic()
            for chunk in r.iter_bytes():
                got += len(chunk)
                if got >= _SPEED_PROBE_BYTES:
                    break
            elapsed = time.monotonic() - start
    except httpx.HTTPError as e:
        logger.debug("节点 %s 吞吐探测失败: %s", base, e)
        return 0.0
    if elapsed <= 0:
        return 0.0
    # 分区本身不足 1MB 也照实折算, 不按 1MB 补齐 (那会把全局对象存储报成超高速)。
    return got / elapsed / (1024 * 1024)


def _speeds(bases: list[str], dataset: str) -> dict[str, float]:
    """批量取吞吐, 带 TTL 缓存; 未命中的并发现测。"""
    now = time.monotonic()
    out: dict[str, float] = {}
    missing: list[str] = []
    with _speed_lock:
        for b in bases:
            hit = _speed_cache.get(b)
            if hit and now - hit[0] < _SPEED_TTL_S:
                out[b] = hit[1]
            else:
                missing.append(b)
    if not missing:
        return out
    with ThreadPoolExecutor(max_workers=min(len(missing), _PROBE_CONCURRENCY)) as pool:
        futures = {b: pool.submit(_measure_speed, b, dataset) for b in missing}
        measured = {b: f.result() for b, f in futures.items()}
    now = time.monotonic()
    with _speed_lock:
        for k in [k for k, (t, _) in _speed_cache.items() if now - t >= _SPEED_TTL_S]:
            del _speed_cache[k]
        for b, v in measured.items():
            _speed_cache[b] = (now, v)
    out.update(measured)
    return out


def pick_peer(dataset: str, date: str) -> str | None:
    """挑一台最快且有该分区的对等节点, 返回 base URL; 没有可用节点返回 None。

    排除本机: 自己有这一天就不该从对等拉 (调用方通常也不会问, 但防御性处理)。

    「谁有这一天」并发查前 N 台而不是串行: 串行在「这天谁都没有」时每分区要付
    N 个 RTT, 上千分区回补就是几分钟的纯等待。并发只付一个 RTT, 再按排名取
    第一个命中的。查本身多数时候只是查本地缓存的日期清单, 不打网络。

    这里还要再筛一次慢节点: 排序缓存 30s, 而冷却 300s —— 某节点刚被测出涓流时,
    缓存里的排名仍可能把它排在前 N。
    """
    nodes = _candidates()
    top = [b for b in _ranked(nodes, dataset) if not _is_slow(b)][:_PROBE_TOP_N]
    if not top:
        return None
    with ThreadPoolExecutor(max_workers=len(top)) as pool:
        futures = {pool.submit(_has_partition, b, dataset, date): i for i, b in enumerate(top)}
        hits = sorted(futures[f] for f in as_completed(futures) if f.result())
    return top[hits[0]] if hits else None


def fetch_partition(base: str, dataset: str, date: str) -> httpx.Response | None:
    """按节点协议拉整分区。调用方校验 sha256 并解析 parquet。

    协议差异集中在这里: 中心 /v1/files + Bearer, 从属节点 /api/node/files。

    用流式读并自己掐总时长: 延迟低但吞吐差的节点 (实测 40ms / 25KB/s) 下 16MB
    分区要十几分钟, 而 httpx 的 read 超时按单次读算, 涓流永远不触发。超时或
    均速过低的节点记入冷却表并返回 None, 由调用方回落中心。返回的 Response
    带完整 body, 调用方接口不变。
    """
    node = _node_of(base)
    try:
        with _http_stream(
            f"{base}{_files_path(node)}",
            params={"dataset": dataset, "date": date},
            headers=_auth_for(node),
            timeout=_PEER_TIMEOUT,
        ) as r:
            if r.status_code != 200:
                return httpx.Response(r.status_code, headers=dict(r.headers))
            # 计时从拿到响应头开始: 链路延迟已经由 _latency 测过, 这里只判吞吐。
            start = time.monotonic()
            chunks: list[bytes] = []
            total = 0
            for chunk in r.iter_bytes(_DOWNLOAD_CHUNK):
                chunks.append(chunk)
                total += len(chunk)
                elapsed = time.monotonic() - start
                if elapsed > _DOWNLOAD_DEADLINE_S:
                    _mark_slow(
                        base,
                        f"{total / 1024:.0f}KB / {_DOWNLOAD_DEADLINE_S:.0f}s 未下完",
                    )
                    return None
                # 过豁免期就按当前均速判, 不等整包下完 —— 涓流节点 3s 内就能认出来,
                # 而不是陪它耗到 20s 上限才回落中心。中途判慢的包都很小, 误杀风险
                # 只在「前 3s 慢、之后变快」, 这种节点本来也不该留着。
                if elapsed > _DOWNLOAD_GRACE_S and total / elapsed < _MIN_BYTES_PER_S:
                    _mark_slow(base, f"均速 {total / elapsed / 1024:.0f}KB/s")
                    return None
            return httpx.Response(200, headers=dict(r.headers), content=b"".join(chunks))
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
    latency = {b: t for t, b in timed if t != float("inf")}
    ok = [b for t, b in timed if t != float("inf")]
    if not ok:
        return []
    # 延迟前 N 台再测吞吐, 排序键 = 延迟 + 拉一个典型分区的耗时。40ms/25KB/s
    # 的节点折算成 640s, 远慢于 300ms/20MB/s 的节点 (1.1s) —— 这才是用户实际
    # 感知的「快」。测不出吞吐的 (老节点没清单 / 探测失败) 按已测得的中位数
    # 估速: 它们是「未知」而非「慢」, 不能因此被一个测出来只有几 KB/s 的节点挤掉。
    speeds = _speeds(ok[:_SPEED_PROBE_N], dataset)
    known = sorted(v for v in speeds.values() if v > 0)
    median = known[len(known) // 2] if known else 0.0

    def _cost(base: str) -> tuple[float, float]:
        mbps = speeds.get(base) or median
        if mbps <= 0:
            return (latency[base], 0.0)
        return (latency[base] + _TYPICAL_PARTITION_BYTES / (mbps * 1024 * 1024),
                latency[base])

    ok.sort(key=_cost)
    logger.info(
        "对等候选排序: %s",
        ", ".join(
            f"{b}({latency[b] * 1000:.0f}ms/{(speeds.get(b) or median):.1f}MB/s)"
            for b in ok[:_PROBE_TOP_N]
        ),
    )
    return ok
