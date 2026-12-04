"""节点做种端点: 只对网段开放、路径映射、HEAD 探测、条件请求。

真实网络/真实 parquet 不依赖 —— 用 tmp 数据目录 + TestClient。
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import node_files


def _write_partition(root: Path, dataset_dir: str, date: str) -> Path:
    d = root / dataset_dir / f"date={date}"
    d.mkdir(parents=True)
    p = d / "part.parquet"
    pq.write_table(pa.table({"symbol": ["600036.SH"], "close": [1.0]}), p)
    return p


@pytest.fixture
def client(tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    app = FastAPI()
    app.include_router(node_files.router)
    return TestClient(app), tmp_path


def test_rejects_non_mesh_source(client):
    c, _ = client
    # TestClient 的 peer 是 testclient, 非网段内 → 403
    r = c.get("/api/node/files", params={"dataset": "daily", "date": "2026-12-01"})
    assert r.status_code == 403


def test_serves_partition_from_mesh(client, monkeypatch):
    c, root = client
    p = _write_partition(root, "kline_daily", "2026-12-01")
    monkeypatch.setattr(node_files, "_from_mesh", lambda _host: True)

    r = c.get("/api/node/files", params={"dataset": "daily", "date": "2026-12-01"})
    assert r.status_code == 200
    assert r.content == p.read_bytes()
    assert r.headers["X-Content-SHA256"] == hashlib.sha256(p.read_bytes()).hexdigest()
    assert "immutable" in r.headers["Cache-Control"]


def test_head_reports_presence_without_body(client, monkeypatch):
    c, root = client
    _write_partition(root, "kline_daily", "2026-12-01")
    monkeypatch.setattr(node_files, "_from_mesh", lambda _host: True)

    r = c.head("/api/node/files", params={"dataset": "daily", "date": "2026-12-01"})
    assert r.status_code == 200
    # 探测阶段不该算哈希 (要读满整个分区), 只有 GET 才给
    assert "X-Content-SHA256" not in r.headers
    assert c.head("/api/node/files", params={"dataset": "daily", "date": "2026-12-02"}).status_code == 404


def test_xff_not_trusted_from_untrusted_peer(client):
    """公网直连 + 自报 XFF=10.144.x 不得放行 —— 否则网段闸门可被伪造绕过。"""
    c, root = client
    _write_partition(root, "kline_daily", "2026-12-01")
    r = c.get(
        "/api/node/files",
        params={"dataset": "daily", "date": "2026-12-01"},
        headers={"X-Forwarded-For": "10.144.1.2"},
    )
    # TestClient 的直连 peer 是 "testclient", 既非内网也非网段 → 不采信 XFF → 403
    assert r.status_code == 403


def test_unknown_dataset_404(client, monkeypatch):
    c, _ = client
    monkeypatch.setattr(node_files, "_from_mesh", lambda _host: True)
    r = c.get("/api/node/files", params={"dataset": "financial", "date": "2026-12-01"})
    assert r.status_code == 404


def test_rejects_path_traversal_date(client, monkeypatch):
    c, _ = client
    monkeypatch.setattr(node_files, "_from_mesh", lambda _host: True)
    r = c.get("/api/node/files", params={"dataset": "daily", "date": "../../etc"})
    assert r.status_code == 404


def test_if_none_match_returns_304(client, monkeypatch):
    c, root = client
    _write_partition(root, "kline_daily", "2026-12-01")
    monkeypatch.setattr(node_files, "_from_mesh", lambda _host: True)
    r = c.get("/api/node/files", params={"dataset": "daily", "date": "2026-12-01"})
    etag = r.headers["ETag"]
    r2 = c.get(
        "/api/node/files",
        params={"dataset": "daily", "date": "2026-12-01"},
        headers={"If-None-Match": etag},
    )
    assert r2.status_code == 304


def test_index_lists_dates(client, monkeypatch):
    c, root = client
    _write_partition(root, "kline_daily", "2026-12-01")
    _write_partition(root, "kline_daily", "2026-11-30")
    # 空目录 (没有 part.parquet) 不应出现
    (root / "kline_daily" / "date=2026-11-29").mkdir()
    monkeypatch.setattr(node_files, "_from_mesh", lambda _host: True)

    body = c.get("/api/node/index", params={"dataset": "daily"}).json()
    assert body["dates"] == ["2026-11-30", "2026-12-01"]


def test_index_answers_head_for_latency_probe(client, monkeypatch):
    """peer_source 用 HEAD /api/node/index 排序。GET-only 路由会回 405,
    把所有候选判成不可达 —— 这正是实测踩到的坑。"""
    c, root = client
    _write_partition(root, "kline_daily", "2026-12-01")
    monkeypatch.setattr(node_files, "_from_mesh", lambda _host: True)

    assert c.head("/api/node/index", params={"dataset": "daily"}).status_code == 200
    # 完全没这个数据集目录 → 404, 排序阶段就该排到最后
    assert c.head("/api/node/index", params={"dataset": "minute"}).status_code == 404


def test_seeds_etf_and_index_partitions(client, monkeypatch):
    """ETF/指数分区用中心内部 dataset 名 (daily_etf/minute_etf/daily_index) 做种,
    与 /v1/files resolvePartition 同一套词汇, 两种 P2P 协议因此能对上。"""
    c, root = client
    _write_partition(root, "kline_etf_daily", "2026-12-01")
    _write_partition(root, "kline_etf_minute", "2026-12-01")
    _write_partition(root, "kline_index_daily", "2026-12-01")
    monkeypatch.setattr(node_files, "_from_mesh", lambda _host: True)

    for ds in ("daily_etf", "minute_etf", "daily_index"):
        assert c.get(
            "/api/node/files", params={"dataset": ds, "date": "2026-12-01"}
        ).status_code == 200, ds
        assert c.get("/api/node/index", params={"dataset": ds}).json()["dates"] == [
            "2026-12-01"
        ]


def test_legacy_dataset_names_no_longer_seeded(client, monkeypatch):
    """旧名 (etf_daily/index_daily) 已统一到中心内部名, 不再做种 —— 防止客户端
    按旧名请求时静默 404 或被误当成某资产。"""
    c, root = client
    _write_partition(root, "kline_etf_daily", "2026-12-01")
    monkeypatch.setattr(node_files, "_from_mesh", lambda _host: True)
    assert c.get(
        "/api/node/files", params={"dataset": "etf_daily", "date": "2026-12-01"}
    ).status_code == 404
