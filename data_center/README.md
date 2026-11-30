# 中心数据服务（serve 进程）

读 Python ingest 落好的 parquet，对外用 HTTP 分发。不取数、不写盘、不算指标。

## 为什么是「Python 取数 + Go 分发」

`eltdx` 的取数能力在 Rust core + Python 绑定里（`eltdx-http` 网关）；Go 侧接入要么 cgo 要么再写一层 HTTP 桥。取数每天只跑几次、是串行慢活；分发要抗 5000 QPS。所以两段各用最合适的语言，用 **parquet 目录**当唯一的中间契约——Python 完全不用改。

```
上游(eltdx/同花顺) → Python ingest → data/*.parquet → 本服务(Go, 内存快照) → 客户端插件
```

## 存储结构：镜像客户端已有布局

不引入新格式，一个 `date=YYYY-MM-DD/part.parquet` 就是一个交易日：

| 数据集 | 路径 | 分区 |
| --- | --- | --- |
| instruments | `data/instruments/instruments.parquet` | 单文件 |
| daily | `data/kline_daily/date=*/part.parquet` | 按日 |
| adj_factor | `data/adj_factor/all.parquet` | 单文件 |
| minute / full_minute | `data/kline_minute/date=*/part.parquet` | 按日 |
| depth5 | `data/depth5/date=*/part.parquet` | 按日（日终定版） |
| financial | `data/financials/<table>/part.parquet` | 按表 |

**一个分区一个文件**是硬约束。DuckDB 注册视图的成本与文件数成正比、与行数无关；碎片会让客户端查询从 0.03s 掉到 1.4s。

## 内存快照

启动时全量解码进内存（实测：日线 562 万行 + 分钟 1240 万行 ≈ 1.7GB RSS，首次 16s），之后**只重读 mtime 变了的分区**。改一天的数据，重建 8ms。

读路径全部走 `atomic.Pointer`，请求拿一份不可变快照，无锁。适合「读极多、写极少（每天一次）」的形态。

## 端点

| 端点 | 参数 | 说明 |
| --- | --- | --- |
| `GET /healthz` | — | 无需鉴权，供探活 |
| `GET /v1/partitions` | `dataset`, `since` | 分区日期清单（增量水位） |
| `GET /v1/instruments` | `asset_type`, `limit`, `offset` | 全部标的 |
| `GET /v1/daily` | `symbols`, `start`, `end`, `limit`, `offset` | K 线 |
| `GET /v1/adj_factor` | `symbols`, `start`, `end`, `limit`, `offset` | 除权因子 |
| `GET /v1/minute` | `symbols`, `start`, `end`, `limit`, `offset` | 分钟线 |
| `GET /v1/full_minute` | `symbols`, `date`（或 `start`/`end`）, `limit`, `offset` | 当日全量修复轮；不传日期取最新分区 |
| `GET /v1/financial` | `table`, `symbols`, `limit`, `offset` | 财务表 |
| `GET /v1/depth5` | `symbols` | 反向代理到 Python 实时端点 |
| `GET /v1/realtime` | — | 全市场快照反向代理 |
| `GET /v1/index_realtime` | `symbols` | 指数快照反向代理（全市场快照不含指数） |
| `POST /v1/admin/reload` | — | 立即重建内存快照 |

### 分页契约

单次响应上限 **200000 行**（全市场全历史日线有 562 万行，无上限等于给自己开 DoS 面）。

- `limit` 默认 200000，超过被钳制
- `offset` 跳过前 N 行；负数/非法按 0
- 返回行数 **等于 `limit`** 就表示可能还有，用 `offset` 续取；**少于 `limit`** 即结束
- 无 `symbols` 且无 `start`/`end` 的 daily/minute 请求直接 400 —— 强制调用方缩小范围

**五个历史端点都必须支持 `limit` + `offset` 这一对**。给 limit 不给 offset 会让按
offset 分页的客户端永远拿到同一页 —— 表现为同步卡死或数据缺一半。

`/v1/full_minute` 必须锚到单日：不传 `date` 时取最新分区，绝不退化成全历史
（1240 万行）。它服务的是「当日修复轮」，一次只该拿一天。

`/v1/instruments` 只输出 parquet 里真实存在的列。`limit_up` / `limit_down` 在
Python 侧是未填充的 NULL 列，不输出 —— 免得客户端把「中心没算」当成「中心算过、值为空」。

实测：单日全市场 daily（5581 行）10ms；单票全历史（1071 行）20ms。

## 部署

一键（构建 + 起容器 + 探活；`DATA_DIR` 默认 `../data`）：

```bash
./deploy.sh deploy     # 首跑自动生成 .env.center (含随机令牌)
./deploy.sh status     # 容器状态
./deploy.sh logs       # 跟随日志
./deploy.sh down       # 停容器
```

手动等价：

```bash
docker build -t hquant-center:0.1.0 .

docker run -d --name hquant-center \
  -p 3020:3020 \
  -v /srv/hquant/data:/data:ro \
  -v /srv/hquant/center-state:/state \
  -e CENTER_TOKEN=<随机长串> \
  -e CENTER_ACCOUNTS=/state/accounts.json \
  -e CENTER_INVITE_CODE=<可选邀请码> \
  -e CENTER_REALTIME_URL=http://127.0.0.1:3019 \
  --restart unless-stopped \
  hquant-center:0.1.0

curl localhost:3020/healthz
```

> `/state` 卷的属主必须是运行用户 uid 10001（`chown -R 10001:10001 /state`），
> 否则首次注册写账号库会失败。`deploy.sh` 会自动处理。

`docker-compose.yml` 里 `CENTER_REALTIME_URL` 默认指向
`http://host.docker.internal:3018`——即宿主机上跑着的 H-Quant 后端（它才是
ingest，暴露 `/api/internal/*`）。容器内写 `127.0.0.1:3019` 会指向容器自己，
realtime / index_realtime / depth5 三个端点会恒返回空。

### 配置

| 环境变量 | 默认 | 说明 |
| --- | --- | --- |
| `CENTER_TOKEN` | 空 | 全局管理令牌：拉数 + 管理面/控制台。空=不鉴权（仅限内网自用） |
| `CENTER_REALTIME_URL` | 空 | Python ingest 实时端点，如 `http://127.0.0.1:3019` |
| `CENTER_ACCOUNTS` | 空=账号功能关闭 | 账号库路径（JSON, 0600）。须落在可写卷（如 `/state/accounts.json`） |
| `CENTER_INVITE_CODE` | 空=开放注册 | 非空时注册必须带该邀请码 |

命令行参数 `-addr` / `-data` / `-token` / `-realtime-url` / `-accounts` / `-invite-code`
优先于环境变量。

### 账号与控制台

中心可以自己签发账号，客户端登录即用中心账号认证（不再手工填共享令牌）：

```bash
# 注册（开放时免邀请码）→ 返回明文 api_key，仅此一次
curl -X POST localhost:3020/v1/account/register \
  -H 'Content-Type: application/json' \
  -d '{"username":"alice","password":"secret123","invite_code":"<可选>"}'

# 登录 → 返回同一把 api_key
curl -X POST localhost:3020/v1/account/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"alice","password":"secret123"}'

# 用账号 key 拉数（与全局令牌等价的数据面权限）
curl -H "Authorization: Bearer hqc_..." 'localhost:3020/v1/daily?symbols=600519.SH&limit=1'
```

双通道鉴权：全局 `CENTER_TOKEN` = 管理员（数据面 + 管理面）；账号 `hqc_` key =
普通用户（**仅数据面**，访问 `/v1/admin/*`、`/v1/console/summary` 一律 403）。

内嵌控制台 `GET /console`（公开页面，自身带令牌输入）：输入全局令牌后可看本地
parquet 数据、内存快照、客户端活跃情况和注册账号。管理端点还有
`GET /v1/admin/accounts`（脱敏列表）、`POST /v1/admin/accounts/{name}/revoke|delete`。

限流：登录 5 次失败/5 分钟、注册 5 次/小时，按来源 IP。只有来自回环/内网的请求
才采信 `X-Forwarded-For`。

### 本地开发

```bash
go run . -data ../data -addr :3020
go test ./...
go build -o /tmp/center . && /tmp/center -data ../data
```

压测（自带简易工具，无需 wrk/ab）：

```bash
go run ./stress -url 'http://127.0.0.1:3020/v1/daily?start=2026-11-25&end=2026-11-25' -c 8 -d 5s
```

## 合规红线

`data/` 是运行时数据，不进 Git。本服务只做**内网分发**，不对公网开放、不收费、不接券商下单——上游数据源（eltdx 等）的授权条款由部署方自行确保，本项目不承担再分发责任。

服务内唯一的**写入口**是账号库（`/state/accounts.json`，注册/吊销）与内嵌只读控制台页面；
**数据同步 / 表结构 / 设置**这些写操作仍由 Python ingest 负责，不出现本服务里。
