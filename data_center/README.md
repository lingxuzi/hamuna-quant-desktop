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
| minute?asset=etf | `data/kline_etf_minute/date=*/part.parquet` | 按日 |
| 盘中瞬态分钟 | `data/.intraday_minute/` `.index_minute/` `.etf_intraday_minute/` | 收盘清理 |
| depth5 | `data/depth5/date=*/part.parquet` | 按日（日终定版） |
| financial | `data/financials/<table>/part.parquet` | 按表 |

**一个分区一个文件**是硬约束。DuckDB 注册视图的成本与文件数成正比、与行数无关；碎片会让客户端查询从 0.03s 掉到 1.4s。

## 内存快照

磁盘上的窗口取满（日K 24 年、分钟 ≈97 个交易日），但**行数据不常驻**。分区只存元信息（日期 / 路径 / 行数，行数读 parquet footer），行在**第一次被 `Walk` 到才解码**，进入全局 **LRU**（预算默认 2GB，`CENTER_SNAPSHOT_BUDGET_MB` 调），超出预算按最久未用淘汰。

为什么必须淘汰：全量常驻 = 分钟行 115B/行 + 日K 188B/行。服务器实测 `kline_minute` 1.09 亿行、`kline_daily` 1715 万行，常驻要 ≈15.8GB，而机器只有 7.6GB，内核直接 oom-kill 过。按需解码后：重建只扫 footer（本机 1161 日K + 89 分钟分区，毫秒级，heap 23MB）；冷分区解码一次（分钟单分区 129 万行 ≈922ms / 147MB，日K 5578 行 13ms），热分区留在 LRU 里。

读路径全部走 `atomic.Pointer`，请求拿一份不可变快照，无锁；淘汰只丢引用，正在遍历的切片仍有效。重建以 `TryLock` 串行化，并发调用直接跳过。适合「读极多、写极少（每天一次）」的形态。

## 端点

| 端点 | 参数 | 说明 |
| --- | --- | --- |
| `GET /healthz` | — | 无需鉴权，供探活 |
| `GET /v1/partitions` | `dataset`, `since` | 分区日期清单（增量水位） |
| `GET /v1/instruments` | `asset_type`, `limit`, `offset` | 全部标的 |
| `GET /v1/daily` | `symbols`, `start`, `end`, `limit`, `offset` | K 线 |
| `GET /v1/adj_factor` | `symbols`, `start`, `end`, `limit`, `offset` | 除权因子 |
| `GET /v1/minute` | `symbols`, `start`, `end`, `asset`, `limit`, `offset` | 分钟线；`asset=stock\|etf\|index` |
| `GET /v1/full_minute` | `symbols`, `date`（或 `start`/`end`）, `asset`, `limit`, `offset` | 当日全量修复轮；不传日期取最新分区 |
| `GET /v1/financial` | `table`, `symbols`, `limit`, `offset` | 财务表 |
| `GET /v1/depth5` | `symbols` | 反向代理到 Python 实时端点 |
| `GET /v1/realtime` | — | 全市场快照反向代理 |
| `GET /v1/index_realtime` | `symbols` | 指数快照反向代理（全市场快照不含指数） |
| `POST /v1/admin/reload` | — | 立即重建内存快照 |
| `GET /v1/admin/jobs` | — | 手动同步任务的可用清单与状态 |
| `POST /v1/admin/jobs/{task}` | — | 立即触发一次同步（任务在 ingest 进程后台跑） |

### 分页契约

单次响应上限 **200000 行**（全市场全历史日线 562 万行、分钟 1.09 亿行，无上限等于给自己开 DoS 面）。

- `limit` 默认 200000，超过被钳制
- `offset` 跳过前 N 行；负数/非法按 0
- 返回行数 **等于 `limit`** 就表示可能还有，用 `offset` 续取；**少于 `limit`** 即结束
- 无 `symbols` 且无 `start`/`end` 的 daily/minute 请求直接 400 —— 强制调用方缩小范围

**五个历史端点都必须支持 `limit` + `offset` 这一对**。给 limit 不给 offset 会让按
offset 分页的客户端永远拿到同一页 —— 表现为同步卡死或数据缺一半。

`/v1/full_minute` 必须锚到单日：不传 `date` 时取最新分区，绝不退化成全历史
（全历史分钟）。它服务的是「当日修复轮」，一次只该拿一天。

`/v1/full_minute?asset=stock|etf` 走「当日瞬态优先、正式分区兜底」：盘中 ingest
把当日分钟写进 `.intraday_minute` / `.etf_intraday_minute`，收盘清理；正式分区
永远到昨天为止。`asset=index` 没有两段式（瞬态目录就是全部）。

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
| `CENTER_FUYAO_KEY`（ingest） | 空 | 特色数据源密钥（财务/龙虎榜/竞价/概念行业/交易日历）。空=这些任务跳过，行情类不受影响 |
| `CENTER_SNAPSHOT_BUDGET_MB`（serve） | 2048 | 分区行数据 LRU 内存预算（MB）；超出按最久未用淘汰。服务器多容器共存可下调 |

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
parquet 数据、内存快照、客户端活跃情况、注册账号，并**手动触发一次同步**。管理端点还有
`GET /v1/admin/accounts`（脱敏列表）、`POST /v1/admin/accounts/{name}/revoke|delete`。

### 手动同步

数据同步正常由 ingest 的调度表按时刻自动跑（盘后日K、盘中分钟、盘后榜单…）。
控制台上的「手动同步」按钮和下面的接口是补这个口子：上游晚到、想立刻补一轮时不用等下一班。

```bash
# 看有哪些任务、各自什么状态
curl -H 'Authorization: Bearer <CENTER_TOKEN>' localhost:3020/v1/admin/jobs
# {"allowed":["daily_pipeline","minute_history",...],"jobs":{"daily_pipeline":{"state":"succeeded",...}}}

# 立即触发（202 已受理，409 同一任务已在跑）
curl -X POST -H 'Authorization: Bearer <CENTER_TOKEN>' localhost:3020/v1/admin/jobs/minute_history
```

- 任务在 ingest 进程里后台线程跑，HTTP 立即返回；状态轮询 `GET /v1/admin/jobs`。
- 同一任务同时只允许一个在跑（重复点只是被拒，不会叠加上游压力），任务之间可并行。
- 只认全局 `CENTER_TOKEN`（账号 key 403）。`minute_intraday` 不在手动清单里 ——
  它依赖盘中窗口，全天任何时刻点都会拿到半截数据。
- 可用任务：`instruments` `daily_pipeline` `depth_finalize` `minute_history`
  `trading_calendar` `premarket` `us_overnight` `financial` `dragon_tiger`
  `auction_benchmark` `board_membership`。

**全量同步 = `instruments` → `daily_pipeline` → `minute_history`**。`minute_history`
一次补股票 + ETF 两条分钟表（`kline_minute` / `kline_etf_minute`），受上游深度限制
约 97 个交易日。空仓首次启动 ingest 会自动跑这套 bootstrap，不用手点。

窗口一律取上游深度上限（日K ≈24 年、分钟 ≈97 个交易日），**没有「只同步最近一年」
的开关**：中心是客户端唯一的数据源，中心少取一段，客户端就补不回来。落盘走
`.staging` 流式暂存，每个日期收尾时只 merge 一次（逐批 upsert 会把整份旧分区
反复读回，实测读写放大 14 倍）；取数按并发窗口滚动提交，内存峰值与标的总数无关。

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

服务内的写入口只有三类：账号库（`/state/accounts.json`，注册/吊销）、内嵌控制台页面、
以及「触发一次 ingest 同步」的管理端点（只转发命令，真正的取数与落盘仍在 Python ingest 进程）。
**表结构 / 设置 / 调度时刻**这些仍由 ingest 自己的调度表决定，本服务改不了。
