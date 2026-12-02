# tracker —— 节点控制器

P2P 方案 §3.3 的实现：节点心跳 + 候选列表。部署在**公网 VPS**，与中心（家宽）解耦。

## 端点

| 端点 | 说明 |
| --- | --- |
| `POST /v1/node/heartbeat` | `{node_id, ip, isp, region, ds_caps, version}`，60s 一次 |
| `GET /v1/candidates?isp=&region=&limit=` | 同桶活节点，最近心跳优先，默认 20 / 上限 100 |
| `GET /v1/stats` | 存活节点数 + 按桶分布（运维看板用） |
| `GET /healthz` | 探活 |

- 存活判定：`NodeTTL = 3min`，60s 心跳连续 3 次未上报即淘汰。
- `isp` / `region` 留空表示该维度不限。
- `TRACKER_TOKEN` 为空 = 不鉴权（内网自用）；设了则所有 `/v1/*` 要 `Authorization: Bearer`。
- **不记录节点持有哪个分区**，也不分发 manifest —— 见 `main.go` 顶部注释。

## 部署

```bash
# 本机构建（VPS 上别 build，尤其小内存机型）
docker build -t hquant-tracker:latest .
docker save hquant-tracker:latest | gzip -1 | ssh <vps> 'gunzip -c | docker load'

# VPS 上
export TRACKER_TOKEN=$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')
cd tracker && docker compose up -d
```

端口：默认 `:42100`。防火墙只开这一个 TCP 口；EasyTier 自身用 UDP，与本服务无关。

## 验证

```bash
curl -XPOST :42100/v1/node/heartbeat \
  -H "Authorization: Bearer $TOKEN" \
  -d '{"node_id":"n1","ip":"10.126.126.30","isp":"联通","region":"北方","ds_caps":["minute"]}'
curl ':42100/v1/candidates?isp=联通&region=北方' -H "Authorization: Bearer $TOKEN"
```

## 测试

```bash
go test ./...    # 桶隔离 / TTL 淘汰 / 鉴权 / 元数据不被心跳覆盖
```
