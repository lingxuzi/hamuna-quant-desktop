部署内网服务器 10.126.126.18
ssh用户名 hmcz
ssh密码 hmcz1234
项目代码目录 /home/hmcz/hamuna-quant-platform

公网VPS 116.62.181.59
用户名 hmcz
密码 hmcz1234
（sudo 需密码，与登录密码相同）

## 公网 VPS 上的节点控制器 (tracker)

已部署 2026-12-02。镜像 `hquant-tracker:latest`，容器名 `hquant-tracker`，
只监听 `42100/tcp`（ufw 已放行），内存上限 128MB / 0.5 核。

```bash
sudo -S docker ps --filter name=hquant-tracker          # 状态
sudo -S docker logs --tail 50 hquant-tracker            # 日志
. /opt/hquant-tracker/.env && echo $TRACKER_TOKEN       # 取令牌（勿外传）
```

## 中心 serve/ingest 的日常更新

两个容器现在都由 compose 管理（项目名 `hquant-center`），**不要再裸 `docker run`**。
曾经有一个裸起的 `hquant-ingest` 没有 compose 标签，导致 `docker compose up` 一直
报 `Conflict: container name "/hquant-ingest" is already in use`；2026-12-02 已删除重建，
现已归 compose 管理。

```bash
cd data_center && ./deploy.sh up      # 只重启（镜像已 load 好）
cd data_center && ./deploy.sh status  # 容器状态
cd data_center && ./deploy.sh deploy  # 构建+重启 —— 本机/服务器会 OOM，被拦
```

`deploy.sh deploy` 现在默认拒绝执行（`ALLOW_BUILD=1` 才放行）：本机与服务器都只有
8 核/7.7G，构建会与常驻服务抢内存。正常流程是本机
`docker build` → `docker save | gzip` → SFTP → `docker load` → `./deploy.sh up`。

`docker compose` 需要 `DATA_DIR` 与 `CENTER_STATE_DIR`，由 `deploy.sh` 注入；直接手敲
`docker compose up` 会报 `required variable DATA_DIR is missing a value`。

更新 tracker 镜像：本机 `docker build -t hquant-tracker:latest data_center/tracker` →
`docker save | gzip` → SFTP `/tmp` → VPS 上
`sudo -S bash -c 'gunzip -c /tmp/tracker.tar.gz | docker load'` →
`cd /opt/hquant-tracker && sudo -S docker compose --env-file .env up -d --force-recreate`。

tracker 自 2026-12-05 起也归 compose 管理（项目名 `hquant-tracker`，配置在
`/opt/hquant-tracker/docker-compose.yml`），**不要再裸 `docker run` 重起**——
裸起的容器没有 compose 标签，下次 `compose up` 会报名字冲突。
卷名在 compose 里钉死为 `tracker-data`，与裸 run 时代同一个卷，账号库不受影响。

鉴权：**账号库在 tracker**。客户端用登录拿到的 `api_key` 做 Bearer 存取候选、
报心跳；`TRACKER_TOKEN` 是运维令牌，只给中心拉账号镜像和运维 curl 用，
**不要下发给客户端**。账号 key 与运维令牌是两套凭证。

中心需要两个环境变量（`data_center/.env.center`）：

```
CENTER_TRACKER_URL=http://116.62.181.59:42100
CENTER_TRACKER_TOKEN=<与 TRACKER_TOKEN 同一串; 拉账号镜像用>
```

`TRACKER_TOKEN` 为空 = tracker 不鉴权，只能内网自用。

端点：`POST /v1/account/register`、`POST /v1/account/login`、`GET /v1/mesh/config`、
`GET /v1/account/export`（运维）、`POST /v1/node/heartbeat`（须带 `port` 与 `kind`：
中心 `center`，客户端 `slave`）、`GET /v1/candidates`、`GET /v1/stats`、`GET /healthz`。
客户端拉数据走「tracker 候选 → 测延迟 → 验日期 → 下载」，中心的做种端点是
`/v1/files`（带 api_key），客户端之间是 `/api/node/files`（网段门禁）。
详见 `data_center/tracker/README.md`、`docs/client-mesh-onboarding.md`。
注意：VPS **不跑 docker build**（2 核/1.6G，另跑着 1Panel / easyTier / rustfs / zlmediakit）。

## 数据网段 HMCZ-MESH (10.144.0.0/16)

桌面客户端装完自动接入，用户无需执行任何命令，详见 `docs/client-mesh-onboarding.md`。

| 项 | 值 |
| --- | --- |
| VPS relay | `116.62.181.59`，`tcp/udp 12010`、`ws/wg 12011`、`wss 12012` |
| VPS 网段地址 | `10.144.0.1` |
| 中心 | `10.144.0.2:3020` |
| 客户端 | 按「凭证 + 设备标识」哈希分到 `10.144.1.2–255`（同账号多机各拿一个；无设备头退回纯凭证哈希） |

VPS 上的实例是 **systemd 服务**而非容器（与旧网段并存）：

```bash
sudo -S systemctl status easytier@mesh1.service
sudo -S journalctl -u easytier@mesh1.service -n 50 --no-pager   # 含密钥, 勿贴出
sudo -S cat /opt/easytier/config/mesh1.conf
```

密钥只在 VPS `/opt/hquant-tracker/.env` 的 `TRACKER_MESH_SECRET`，客户端通过
`GET /v1/mesh/config`（或登录响应里的 `mesh` 字段）换取，**不打进安装包**。VPS
反代只放行 `/v1/account/*` 与 `/v1/mesh/config` 两个精确路径
（`/opt/1panel/www/sites/10.126.126.1/proxy/root.conf`）；数据面一律只走网段。

中心只持账号**只读镜像**（每 60s 拉 `/v1/account/export`），tracker 挂了数据面
照常鉴权 —— 镜像校验失败沿用上一份，不会把所有人 401。吊销的最坏延迟 = 60s。
