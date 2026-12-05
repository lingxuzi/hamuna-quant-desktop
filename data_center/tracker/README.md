# tracker —— 节点控制器

P2P 方案 §3.3 的实现：节点心跳 + 候选列表。部署在**公网 VPS**，与中心（家宽）解耦。

## 端点

| 端点 | 说明 |
| --- | --- |
| `POST /v1/account/register` | `{username, password}` → `{api_key, mesh, nodes}` |
| `POST /v1/account/login` | 同上, 已存在账号 |
| `GET /v1/mesh/config` | 凭 `Authorization: Bearer <api_key>` 换网段配置 |
| `GET /v1/llm/default` | 凭 `Authorization: Bearer <api_key>` 拉默认 AI 端点（`{enabled, ai_base_url, ai_model, ai_api_key}`） |
| `GET /v1/account/export` | 全量账号镜像（含哈希），只认运维令牌；中心每 60s 拉一次 |
| `POST /v1/node/heartbeat` | `{node_id, ip, port, isp, region, ds_caps, kind, version}`，60s 一次 |
| `GET /v1/candidates?isp=&region=&limit=` | 同桶活节点，最近心跳优先，默认 20 / 上限 100 |
| `GET /v1/stats` | 存活节点数 + 按桶分布（运维看板用） |
| `GET /console` | 运维监控台（单文件 HTML，内嵌二进制）：在线/离线节点 + 用户管理 |
| `POST /console/login` | `{password}` 监控台登录，种 HttpOnly Cookie |
| `GET /console/nodes` | 监控台数据：全量在线/离线节点（只认监控台密码/Cookie） |
| `GET /console/users` | 账号列表（只露掩码 key，不含哈希） |
| `POST /console/users/revoke` | `{username, revoked}` 吊销/恢复账号，立即生效 |
| `GET /console/llm` | 读当前默认 AI 端点 |
| `POST /console/llm` | `{ai_base_url, ai_model, ai_api_key}` 写默认端点；`{clear:true}` 清空 |
| `GET /healthz` | 探活 |

- 存活判定：`NodeTTL = 3min`，60s 心跳连续 3 次未上报即淘汰。
- `port` 是节点做种端点的实际监听端口。桌面版从 3018 起找空闲端口，**必须上报**；
  缺省（老版本）兜底 3018。候选响应会原样带回，客户端据此拼 `http://<ip>:<port>`。
- `isp` / `region` 留空表示该维度不限。
- `kind`: `center`（中心）/ `slave`（客户端）。老版本上报的 `client` 在入库时归一成 `slave`。
- 鉴权: 运维令牌 **或** 有效账号 `api_key` 二者其一。两者都空 = 不鉴权（内网自用）。
- 账号库: `/data/accounts.json`（命名卷, 0600），bcrypt 存密码、明文存 api_key（同机多端登录需原样下发）。
- 默认 AI 端点: `/data/llm.json`（同卷, 0600, **含上游 `ai_api_key`**），监控台「默认 AI 端点」区块可改。
  客户端启动/登录时拉一次, 只有用户没在设置页填过 `ai_base_url`/`ai_model` 才应用;
  用户自定义后不再覆盖。监控台读取一律回脱敏值, 前端原样回传占位时保留原密钥。
- **`ai_api_key` 会随端点一起下发, 所以 `/v1/llm/default` 的调用方就等于拿到了它。**
  该端点对所有有效账号开放; 注册开放时, 任何新注册账号都能拿去用。
  要下发密钥就应设 `TRACKER_NO_REGISTER=1`, 只给自己人开户。
- tracker 侧不加密这把 key: 解密在客户端, 而每台客户端主密钥不同, tracker
  拿不到「能只让指定客户端解开」的密钥; 写死一把共享密钥等于连密钥一起发。
  客户端收到后按本机主密钥 AES-256-GCM 加密落盘（`enc:v1:` 前缀），明文只在内存。
- **不记录节点持有哪个分区**，也不分发 manifest —— 见 `main.go` 顶部注释。
- 监控台：浏览器打开 `/console` 输密码即进，服务端种 HttpOnly Cookie，之后 12 小时
  免登录。密码来自 `TRACKER_CONSOLE_PASSWORD`（缺省 `hmcz1234`），显式设空则禁用。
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

注册开放：客户端直接在 tracker 注册，无需邀请码；`TRACKER_NO_REGISTER=1` 会把注册
整个关掉，只在「全部账号已就绪、不再加人」时用。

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
