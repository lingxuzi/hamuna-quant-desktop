# tracker —— 节点控制器

P2P 方案 §3.3 的实现：节点心跳 + 候选列表。部署在**公网 VPS**，与中心（家宽）解耦。

## 端点

| 端点 | 说明 |
| --- | --- |
| `POST /v1/account/register` | `{username, password, invite_code}` → `{api_key, mesh, nodes}` |
| `POST /v1/account/login` | 同上, 已存在账号 |
| `GET /v1/mesh/config` | 凭 `Authorization: Bearer <api_key>` 换网段配置 |
| `GET /v1/account/export` | 全量账号镜像（含哈希），只认运维令牌；中心每 60s 拉一次 |
| `POST /v1/node/heartbeat` | `{node_id, ip, port, isp, region, ds_caps, kind, version}`，60s 一次 |
| `GET /v1/candidates?isp=&region=&limit=` | 同桶活节点，最近心跳优先，默认 20 / 上限 100 |
| `GET /v1/stats` | 存活节点数 + 按桶分布（运维看板用） |
| `GET /console?token=` | 运维监控台（单文件 HTML，内嵌二进制）：在线/离线节点 + 用户管理 |
| `GET /console/nodes` | 监控台数据：全量在线/离线节点（只认运维令牌/Cookie） |
| `GET /console/users` | 账号列表（只露掩码 key，不含哈希） |
| `POST /console/users/revoke` | `{username, revoked}` 吊销/恢复账号，立即生效 |
| `GET /healthz` | 探活 |

- 存活判定：`NodeTTL = 3min`，60s 心跳连续 3 次未上报即淘汰。
- `port` 是节点做种端点的实际监听端口。桌面版从 3018 起找空闲端口，**必须上报**；
  缺省（老版本）兜底 3018。候选响应会原样带回，客户端据此拼 `http://<ip>:<port>`。
- `isp` / `region` 留空表示该维度不限。
- `kind`: `center`（中心）/ `slave`（客户端）。老版本上报的 `client` 在入库时归一成 `slave`。
- 鉴权: 运维令牌 **或** 有效账号 `api_key` 二者其一。两者都空 = 不鉴权（内网自用）。
- 账号库: `/data/accounts.json`（命名卷, 0600），bcrypt 存密码、明文存 api_key（同机多端登录需原样下发）。
- **不记录节点持有哪个分区**，也不分发 manifest —— 见 `main.go` 顶部注释。
- 监控台：访问 `/console?token=<TRACKER_TOKEN>` 一次，服务端种 HttpOnly Cookie
  后重定向到 `/console`，之后 12 小时免带参。必须配 `TRACKER_TOKEN`，否则 503。
  账号 `api_key` **不能**访问监控台（能看到他人节点与全部账号，属越权）。
- 离线判定：超时淘汰的节点不直接丢弃，挪进墓碑列表给监控台展示，上限 200 条；
  节点重新心跳即从墓碑移回在线。

## 部署

```bash
# 本机构建（VPS 上别 build，尤其小内存机型）
docker build -t hquant-tracker:latest .
docker save hquant-tracker:latest | gzip -1 | ssh <vps> 'gunzip -c | docker load'

# VPS 上: .env 里至少有运维令牌与网段密钥 (后者不打进包)
export TRACKER_TOKEN=$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')
export TRACKER_MESH_SECRET=...   # 与 easytier mesh1.conf 的 network_secret 同一串
cd tracker && docker compose up -d
```

端口：默认 `:42100`。防火墙只开这一个 TCP 口；EasyTier 自身用 UDP，与本服务无关。
账号库挂在命名卷 `tracker-data` 上；首次迁移可设
`TRACKER_MIGRATE_FROM=/migrate/accounts.json` 并从中心旧库只读挂载, 文件已存在后自动跳过。
迁移源会被容器内 `tracker` 用户 (uid 10001) 读取, 宿主侧要先 `chown 10001:10001`
并给 `640` —— 只 `chmod 600` 会让 tracker 启动即 `permission denied` 退出。

公网部署必须设 `TRACKER_INVITE_CODE`：注册要开着（客户端直接在 tracker 注册），
而登录/注册响应会下发网段密钥，无邀请码等于把 `HMCZ-MESH` 公开。
`TRACKER_NO_REGISTER=1` 会把注册整个关掉，只在「全部账号已就绪、不再加人」时用。

## 验证

```bash
curl -XPOST :42100/v1/node/heartbeat \
  -H "Authorization: Bearer $TOKEN" \
  -d '{"node_id":"n1","ip":"10.144.1.30","port":3018,"isp":"联通","region":"北方","ds_caps":["minute"]}'
curl ':42100/v1/candidates?isp=联通&region=北方' -H "Authorization: Bearer $TOKEN"

# 客户端节点用登录拿到的 api_key 做 Bearer, 不是上面的运维令牌。
# api_key 同时用于心跳/取候选和中心数据面鉴权 —— 单一凭证。
```

## 测试

```bash
go test ./...    # 桶隔离 / TTL 淘汰 / 鉴权 / 元数据不被心跳覆盖
```
