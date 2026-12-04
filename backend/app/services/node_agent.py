"""节点 agent —— 向公网 tracker 报到, 让其它客户端能发现本机持有哪些数据。

只做三件事:
  1. 算出本机在 EasyTier 网段内的地址 (10.144.x.y)
  2. 读本机有哪些数据集分区 (只读目录, 不扫内容)
  3. 每 60s 向 tracker 发一次心跳; tracker 3 分钟无心跳即淘汰

为什么不做「谁有哪个分区」的清单: 方案 §3.3 —— 客户端对候选发 HEAD 探测是实时
准确的, tracker 维护清单只会引入过期状态。心跳只报「我活着 + 我有什么数据集」。

失败语义: tracker 不可达是常态 (公网抖动 / VPS 重启), 只记日志不重试不阻塞。
客户端照常从中心拉数据, 只是暂时不被别人发现。
"""
from __future__ import annotations

import logging
import os
import socket
import threading
from pathlib import Path

import httpx

from app import config

logger = logging.getLogger(__name__)

# tracker 地址由 settings.tracker_url 提供 (打包版默认公网 VPS, 源码运行默认空
# = 不做种)。运行时读而不是模块级常量, 便于设置页/环境变量改后立即生效。
_HEARTBEAT_INTERVAL_S = 60.0
_TIMEOUT = 5.0
_MESH_PREFIX = "10.144."

# 数据集 → 目录。与 api/node_files.py 的 _SEED_DIRS 保持一致; dataset 名用
# 中心内部名, 心跳 ds_caps 才能和中心 /v1/files 的 dataset 词汇对上, 否则
# peer_source 按 ds_caps 粗筛时会把 ETF/指数邻居全漏掉。
_SEED_DIRS = {
    "daily": ("kline_daily",),
    "minute": ("kline_minute",),
    "daily_etf": ("kline_etf_daily",),
    "minute_etf": ("kline_etf_minute",),
    "daily_index": ("kline_index_daily",),
}

# 进程内单例, 重复 start() 不会起第二个线程。
_started = False
_lock = threading.Lock()
_stop = threading.Event()

# 本机做种端点端口。桌面版是动态端口 (desktop.py 的 _find_free_port),
# 由它调 configure() 注入; 服务器版默认 settings.port。
_port: int = config.settings.port


def configure(port: int) -> None:
    """注入实际监听端口。必须在 start() 之前调用 (桌面版拿到的动态端口)。"""
    global _port
    _port = int(port)


def node_port() -> int:
    return _port


def mesh_ip() -> str:
    """本机在网段内的地址; 不在网段内返回空串。

    只认 10.144.x, 别的地址 (局域网 / 回环) 说明 TUN 没建起来或用户走直连,
    报给 tracker 的地址必须是对其它节点可达的那个。
    """
    try:
        # 不真正发包: 连一个不可达地址只是为了拿到内核选出的源地址。
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(0.3)
            s.connect(("10.144.0.1", 9))
            ip = s.getsockname()[0]
        return ip if ip.startswith(_MESH_PREFIX) else ""
    except OSError:
        return ""


def _ds_caps() -> list[str]:
    """本机持有非空分区的数据集。只 stat 目录, 不读 parquet。"""
    out: list[str] = []
    root = Path(config.settings.data_dir)
    for name, (sub,) in _SEED_DIRS.items():
        d = root / sub
        if not d.is_dir():
            continue
        for entry in os.scandir(d):
            if (
                entry.is_dir()
                and entry.name.startswith("date=")
                and os.path.isfile(os.path.join(entry.path, "part.parquet"))
            ):
                out.append(name)
                break
    return out


def _node_id() -> str:
    """稳定节点标识: 主机名 + 网段 IP。同机换 IP 视为新节点。"""
    return f"{socket.gethostname()}-{mesh_ip() or 'offline'}"


def tracker_url() -> str:
    """当前生效的 tracker 地址; 空 = 不做种也不做对等消费。

    登录/注册/入网配置/心跳全打这个地址; 空 = 不做种、不做对等消费、也不能登录。
    打包版有内置默认值, 自建部署显式设 TRACKER_URL。
    """
    return (config.settings.tracker_url or "").strip().rstrip("/")


def tracker_token() -> str:
    """节点的唯一凭证 = 登录拿到的 api_key。空 = tracker 开着鉴权时无法报到。

    tracker 自己就是账号库, 不再有「中心签票、tracker 无状态验签」那一层。
    """
    from app.secrets_store import load

    return str(load().get("center_api_key") or "").strip()


def _auth_headers() -> dict[str, str]:
    tok = tracker_token()
    return {"Authorization": f"Bearer {tok}"} if tok else {}


def _send_once() -> bool:
    base = tracker_url()
    if not base:
        return False  # 未配置 tracker → 不做种, 也不当消费者
    ip = mesh_ip()
    if not ip:
        return False
    body = {
        "node_id": _node_id(),
        "ip": ip,
        "port": _port,  # 桌面版动态端口, 邻居按这个连
        "kind": "slave",  # 中心自己报 "center"; 其余节点都是 slave (从属节点)
        "ds_caps": _ds_caps(),
        "version": _version(),
    }
    try:
        resp = httpx.post(
            base + "/v1/node/heartbeat", json=body,
            headers=_auth_headers(), timeout=_TIMEOUT,
        )
    except httpx.HTTPError as e:
        logger.debug("tracker 心跳失败: %s", e)
        return False
    if resp.status_code != 200:
        logger.debug("tracker 心跳返回 %d", resp.status_code)
        return False
    return True


def _version() -> str:
    try:
        from app import __version__

        return __version__
    except Exception:  # noqa: BLE001
        return ""


def _loop() -> None:
    while not _stop.is_set():
        try:
            _send_once()
        except Exception:
            logger.exception("tracker 心跳异常")
        _stop.wait(_HEARTBEAT_INTERVAL_S)


def start() -> None:
    """启动后台上报线程。桌面版与服务器版都调; 重复调用无副作用。"""
    global _started
    with _lock:
        if _started:
            return
        _started = True
    # 即使当前没配 tracker_url 也起线程: _send_once 每轮重读配置, 之后若
    # settings.tracker_url 被赋值 (测试/运行时改配置) 自然开始上报。
    t = threading.Thread(target=_loop, name="node-heartbeat", daemon=True)
    t.start()
    if tracker_url():
        logger.info("节点心跳已启动, tracker=%s", tracker_url())
    else:
        logger.info("未配置 TRACKER_URL, 不做种 (只从中心取数)")


def stop() -> None:
    _stop.set()
