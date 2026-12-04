# 中心数据服务方案

> 状态：**已实施并端到端跑通**（2026-11-26）。Go 中心 `data_center/`、客户端 provider
> `backend/app/plugins/center/`、ingest 侧 `/api/internal/*` 均已落地；8 个数据集的
> 客户端拉取 + 落盘逐列核对通过。本文保留为设计依据与后续变更的参照。
> 未实现项：`revised` 字段、ETag/304。
> 2026-11-26 补充：新增 `GET /v1/index_realtime` —— 全市场快照不含指数，缺这条
> 链路时客户端指数缓存恒空（盘中侧栏指数退化成上一交易日收盘，指数监控与偏离值失效）。
> 2026-11-30 补充：**账号体系已接入**（`internal/account/store.go` → `/v1/account/*`
> 注册/登录、双通道鉴权、`/v1/admin/accounts` 管理端点），并新增内嵌控制台 `GET /console`
> + `GET /v1/console/summary`；客户端登录改为委托中心账号认证（`CENTER_URL` 未配时降级本地密码）。
> 目标：一台服务器统一取数，多台客户端只拉增量，不再各自打通达信上游。

## 1. 结论

中心服务拆成两个进程，职责不重叠：

| 进程 | 语言 | 职责 | 不做 |
| --- | --- | --- | --- |
| ingest | Python | 调 eltdx 取数 → 归一 → parquet 落盘 → 能力路由 → 调度 | 不做对外分发 |
| serve | Go | 读 parquet → 内存快照 → HTTP 分发；实时端点反向代理 | 不碰上游协议，不写 parquet |

客户端是完整 H-Quant，只多一个插件 YAML（`data/data_sources/center.yaml`）指向 serve。客户端的同步管道、enriched 计算、前端全部原样保留。

**关键取舍**：中心只提供 8 个原始数据集，不提供 enriched / regime / mainline。派生数据依赖客户端本地标的池与自选股，中心算出来不可复用，且 enriched 有 272MB。

## 2. 架构

```
eltdx (Rust core, 7709/7615)          扶摇 REST (仅股票日K兜底)
    ↓ Python ingest: 调度 + 归一 + 复权口径 + 停牌过滤 + 原子写
parquet (data/<dataset>/...)
    ↓ Go serve: 目录 mtime 轮询 → 分区索引 → Arrow 内存快照
HTTP (gzip / ETag)
    ↓ 客户端插件 center.yaml
客户端 H-Quant: kline_sync → 本地 parquet → enriched → 前端
```

两个进程同机 Docker 部署。ingest 暴露 `127.0.0.1:3019`（仅本机），serve 暴露 `0.0.0.0:3020`（内网）。客户端只连 serve。

**股票日K兜底**：eltdx 对极少数标的返回错位价，这类行过不了客户端完整性自检。
有 `CENTER_FUYAO_KEY` 时，中心把 eltdx 判坏/缺失的股票日K行用扶摇
`prices/historical` 补齐，只补缺口不覆写。

判据只有数学不变量（非正价、`low <= open/close <= high` 不成立），**不设振幅阈值**：
一切以上游为准，新股首日无涨跌幅限制、科创板 ±20%，任何「涨太多」的推断都可能
误杀真实行情。与客户端 `data_integrity._daily_validation` 严格同口径。
覆盖边界（2026-12-03 实测）：扶摇**没有** ETF（`510300.SH` → `Unknown thscode`）
和 880 板块指数（目录只有 881/884/885/886/882 前缀），这两类缺失如实上报，不伪造。
指数日K也不参与兜底 —— 扶摇指数 `volume` 与 eltdx 口径差万倍量级。

**880 段统计量不进标的池**（2026-12-03）：eltdx 的 `codes.all_indices()` 把通达信
的「涨跌家数 / 停板家数」这类**统计量**混在指数号段里，OHLC 列装的是家数而不是价格
（`880005` 涨跌家数 `open=1959 high=5583 low=186 close=3431`）。它们数学自洽、过得了
完整性判据，所以任何校验都拦不住，只能从标的池剔除。实测 1678 只指数按振幅中位数
分档：**1668 只 < 1.5，仅这 10 只 ≥ 21.8**（`880005/06/15/16/35/36/45/46/75/76`），
分离度极大。同号段的 `880001 总市值` / `880003 平均股价` / `880008 全Ａ等权` 振幅恒为
1.0x，是连续价格序列，保留。

两道防线：`instruments.STAT_INDEX_EXCLUDE` 让新同步不再收录；`ingest/purge.py`
清掉已落盘的历史行（merge-upsert 只加不删，光过滤新行的话旧行会永远留着继续分发）。
`ingest/purge.py` 同时认 `date=*` 分区表和单文件表，带备份与 dry-run。

## 3. 数据契约

8 个数据集，全部返回**扁平 JSON 数组**（`GenericHTTPProvider.extract_rows` 要求；dict 会被当成单行）。

| dataset | 端点 | 参数 | 响应 | 传输策略 |
| --- | --- | --- | --- | --- |
| instruments | `GET /v1/instruments` | `asset_type` | 数组，13 列 | 全量 + ETag |
| daily | `GET /v1/daily` | `symbols,start,end` | 数组，8 列 | 增量 |
| adj_factor | `GET /v1/adj_factor` | `symbols,start,end` | 数组，8 列 | 增量 |
| minute | `GET /v1/minute` | `symbols,start,end` | 数组，8 列 | 增量 |
| full_minute | `GET /v1/full_minute` | `symbols,date` | 数组，7 列 | 增量 |
| realtime | `GET /v1/realtime` | — | 数组，全市场 | 6s 轮询 + gzip + ETag |
| index_realtime | `GET /v1/index_realtime` | `symbols` | 数组，按需 | 随 realtime 3s TTL |
| depth5 | `GET /v1/depth5` | `symbols` | 对象，按 symbol 键 | 按需 + 3s TTL |
| financial | `GET /v1/financial` | `table,symbols` | 数组 | 全量 + ETag |

单位口径（客户端零换算）：

- daily / minute `volume` = **手**；`amount` = 元
- daily `date` = `YYYY-MM-DD`；minute `datetime` = 北京墙钟 naive `YYYY-MM-DD HH:MM:SS`
- realtime `change_pct` / `turnover_rate` = **小数制**（0.05 = 5%）
- adj_factor 是**单事件因子**，非累积链；累积由客户端 pipeline 构建
- minute 是**前复权**口径（复刻当前本地 `.raw_basis` 缺失状态），客户端原样接收

## 4. 存储布局

沿用现有布局，零迁移：

| 数据集 | 布局 | 理由 |
| --- | --- | --- |
| daily / minute / depth5 | `data/<ds>/date=YYYY-MM-DD/part.parquet` | 追加型，按日增量；单分区单文件（DuckDB 视图注册成本 ∝ 文件数） |
| adj_factor / instruments | `data/<ds>/all.parquet` | 312KB / 140KB，整表替换更省 |
| financial | `data/financials/<table>.parquet` | 5 张表，各自全量 |

Go 侧只读，不写。所有写入仍走 `repository.py` 的原子写。

## 5. Go 服务设计

三个组件，约 1200 行：

1. **watcher**：每 5s 扫 `data/<ds>/` 目录名与 mtime，维护 `(dataset, date) → mtime` 索引。发现新分区或 mtime 变化 → 通知 snapshot。
2. **snapshot**：`arc-swap` 持有的只读 Arrow 表。daily/minute 全量驻内存（254MB parquet 展开约 1-1.5GB）；小表全量。按分区粒度追加或替换，整表原子 swap。
3. **http**：`axum`。历史端点查内存快照；realtime/depth5 反向代理到 `127.0.0.1:3019`，gzip 结果按 ETag 缓存（ETag 不变直接 304）。

**为什么 realtime/depth5 走反向代理而不是 Go 直连上游**：Go 调 Rust 需要 cgo 或 HTTP 桥，都是额外故障点；Python 侧 `quote_service` / `depth_service` 已有内存缓存和轮询，直接复用。Go 只做「统一入口 + 缓存」。

**容量**：全市场快照 gzip 后约 60-80KB，N 个客户端拿到的字节完全相同，Go 只序列化一次。6s 轮询 × 100 客户端 ≈ 17 QPS，CPU < 5%。5000 QPS 需要 3 万并发客户端，届时瓶颈在网卡不在 Go。

## 6. 客户端改动

最终实现与初稿的差异：**不用 YAML 自定义源，用专用 Provider 类**。

`GenericHTTPProvider` 的模型是「按 symbols 分批发请求、每批一次 HTTP」，而中心是
「按日期分区 + 单次 20 万行上限」。全市场一天 5580 行，`batch: 500` 一批要发 12 个
请求，合计 5580 行没问题；但把 symbols 设成全市场再取 6 天就超上限了 —— 更糟的是
中心撞上限时会**按上限截断并返回 200**，客户端看到「同步成功」而数据缺一半。这个
静默截断的组合不能靠 YAML 开关补，只能用 offset 分页。

所以：

1. **专用 Provider 类** `backend/app/plugins/center/provider.py`（约 370 行）：
   实现 `iter_daily` / `get_adj_factors` / `get_minute` / `get_intraday_batch` /
   `get_realtime` / `get_realtime_indices` / `get_depth_batch` / `get_financials` /
   `get_instruments`。
   分页统一走 `_pages()`：请求带 `limit=200000&offset=N`，某页返回行数 `< limit` 即结束。
   内部 `_CenterConfig` shim 提供 `datasets` 字段，让 `provider_has_dataset` 认得它。
2. **插件清单** `backend/app/plugins/center/plugin.yaml`：`runtime: none`，元数据 +
   `check` 指向 `availability()`（只查 `CENTER_URL` 是否配置，不做网络探测）。
   `registry.py` 收录 `"center": CenterProvider`，与其他内置源同一真相源。
3. **本机取数端点** `backend/app/api/internal_raw.py`：`/api/internal/quote-raw`、
   `/api/internal/index-quote-raw?symbols=A,B`、`/api/internal/depth-raw?symbols=A,B`。
   这几个快照只存在于内存、无法从 parquet 重放，Go 侧 `/v1/realtime`、
   `/v1/index_realtime`、`/v1/depth5` 反向代理到这里。
   **指数必须走独立端点**：全市场快照 (A 股分类列表) 里根本没有指数代码，
   多数源还要用 `get_realtime_indices` 单独拉。少了这条链路，客户端
   `quote_service` 的指数缓存恒空 —— 盘中侧栏指数退化成上一交易日收盘，
   `kline_index_enriched` 也不再更新（指数监控规则与偏离值列随之失效）。
4. **配置**：`Settings.center_url`（`.env` 的 `CENTER_URL`）+ `CENTER_TOKEN`
   （或设置页写 secrets.json）。

客户端 `quote_service`、`minute_refresh`、`depth_service` 的 provider 全部指向 center
插件，代码零改动。

### 分页契约（两端必须一致）

| 参数 | 语义 |
| --- | --- |
| `limit` | 默认且最大 200000；`<=0` 或超限按上限处理 |
| `offset` | 跳过前 N 行；`<0` 或非法按 0 处理 |

返回行数 `== limit` 表示「可能还有」，`< limit` 表示「取完了」。**四个历史端点
（daily / minute / adj_factor / financial）与 instruments 都必须实现这一对参数** ——
只给 limit 不给 offset，客户端会永远拿到同一页。

### `/api/internal/*` 的安全面

- 路径在 auth 中间件白名单里（`_AUTH_WHITELIST_PREFIX`），否则同机 Go 进程无
  session cookie 会被 401 —— 但端点自己用 `is_local_network(_client_ip(request))`
  校验 peer，非本机/内网 403。
- `/api/internal` 不在 `api_gateway._RULES` 里，持 API Token 调用被 403，也不进
  `tests/test_openapi_contract.py` 的冻结快照 —— 不是开放面。

## 7. 增量与历史修正

### 已实现

```
GET /v1/partitions?dataset=daily&since=2026-11-20
→ {"dataset": "daily", "dates": ["2026-11-21", ...], "latest": "2026-11-25"}
```

`since` 是纯日期字符串过滤（`d > since`），客户端拿回本地缺的日期清单后逐日拉取。

**只对 date 分区型数据集有效**（daily / minute / full_minute / depth5）。单文件型
（adj_factor / instruments / financial）返回空 `dates` —— 它们没有分区可增量，
同步时整表拉。这一点在客户端 provider 里也一致：`get_adj_factors` /
`get_instruments` / `get_financials` 不分页设日期区间，走一次 `_rows()`。

### 未实现（阶段 3 之后）

`revised` 字段**尚不存在**。它要覆盖三类会改写历史的操作（除权回填让 adj_factor
整表变、分钟基准迁移 `.raw_basis` 切换、`repair_daily` / `integrity_check` 数据修复），
需要 Go 侧记录每个分区最近一次的 content hash 或 mtime，客户端再拿本地记录比对。
当前只按日期差集拉取，**改写过的历史日期不会自动重拉** —— 全量重同步可以覆盖。

调度由中心统一，客户端不自治：09:10 维表 / 15:02 五档定版 / 15:35 盘后管道 / 6s 实时 / 分钟刷新循环。客户端保留手动触发按钮，走同一端点。

## 8. 分阶段实施

| 阶段 | 内容 | 工期 | 交付判据 |
| --- | --- | --- | --- |
| 1 | Python 契约扩展 + `/api/internal/*` + 专用 `CenterProvider` | 3-4 天 | 单客户端跑通全 8 数据集，enriched 与本地直连一致 |
| 2 | Go serve（watcher + snapshot + http） | 1-2 周 | 历史端点 P99 < 50ms，100 并发压测通过 |
| 3 | realtime / depth5 反向代理 + ETag 缓存 | 3-5 天 | 6s 轮询下上游只有 1 个消费者 |
| 4 | eltdx 替换 easytdx（Python 侧） | 1-2 周 | 8 数据集输出与本地方案逐字段比对无差异 |
| 5 | 快照导入 + 前端入口 | 3 天 | 空库装机 < 10 分钟完成全量同步 |

阶段 1 与阶段 2 各自独立可用：只有 Python 中心时，客户端用 `CENTER_URL` 指向那台
机器也能跑通（Go 只是吞吐优化）；Go 起来后地址换到 `:3020`，客户端代码零改动。

## 9. 风险

**许可**：eltdx 采用「非商业学习与数据研究」许可，明确禁止 production service / 自动化交易服务。本方案限定团队内网、不对外、不收费、不接券商下单，并在 README 声明。解释权在许可方，风险不为零。

**单点**：中心挂了全线挂。缓解是客户端本地有完整 parquet，中心不可达时客户端仍能读历史，只是不更新。

**分钟复权**：中心存前复权意味着每次除权事件后，受影响个股的分钟历史要重算。按票重算（单票全历史约 48 万行，秒级），不做全市场重算。

**未验证**：5000 QPS 是设计目标不是实测；eltdx 的 Rust beta 版本（v3.4.0-beta.2）稳定性未经本项目验证。

## 10. 阶段 2 实测结果（2026-11-26）

`data_center/` 已实现并跑通。真实数据：日线 562 万行 / 1158 分区，分钟 1240 万行 / 80 分区，除权因子 21725 行，五档 839 行。

| 项 | 结果 |
| --- | --- |
| 首次全量解码 | 16.3s（容器内 30.3s），RSS ≈ 1.8GB |
| **增量重建（改一天）** | **8ms**（16.258s → 8ms） |
| 单日全市场 daily（5581 行 / 1MB） | 10ms |
| 单票全历史 daily（1071 行 / 180KB） | 20ms |
| 单日全市场 minute（134 万行，limit 20 万） | 230ms / 37MB |
| healthz（纯路由） | c=200 时 60690 QPS，p99 18ms |

**5000 QPS 的判断修正**：大响应（1MB+）的吞吐受 JSON 序列化 CPU 限制，单核约 120 QPS，8 核实测 300～700 QPS；healthz 级别才到 6 万。所以 5000 QPS 只在「小响应」上成立。真实场景里客户端是 6s 轮询增量 + 每天一次全量，实际并发峰值在几十，300+ QPS 有 10 倍余量。**结论：够用，但「5000 QPS」这个数字应从验收判据里去掉，改为「100 并发下 P99 < 1s」。**

三处实测缺陷已修：全市场全历史无上限（918MB/11.9s）→ 400 拒绝 + 20 万行上限 + offset 分页；gzip 默认级别比不压缩还慢 → BestSpeed + `sync.Pool` + Flush；日期过滤无索引（1.97s）→ 按分区组织的 `Vec.Walk`，裁剪在分区粒度完成。

## 11. 存储结构：为什么选「镜像现有布局」

考虑过三个方向：

| 方向 | 取舍 |
| --- | --- |
| **镜像现有 parquet 布局**（选定） | Python 零改动，客户端零改动，parquet 目录就是唯一契约；代价是 Go 侧要自己维护内存索引 |
| 统一转 DuckDB 单库文件 | 查询快、支持 SQL 下推；但 Python ingest 要改写盘路径、客户端要换读取实现，改动面大且与「客户端数据结构不变」冲突 |
| ClickHouse / 时序库 | 为分发场景过重，运维成本高，且失去「一份 parquet 客户端可直读」的降级能力 |

关键约束来自 CLAUDE.md 的存储层规则：**一个分区一个文件**，写 parquet 用原子替换。镜像布局天然满足，Go 侧只需只读扫描。

内部结构按分区组织（`Vec[T]`：`[]*partEntry[T]`），而不是一条大切片。这样增量重建只换掉变化的分区指针，不重新拼接 560 万行、不重建全局 symbol 映射——这就是 8ms 的来源。

## 12. 变更记录（2026-11-30）：ETF 分钟 + 管理员手动同步

需求：「云端需要同步所有数据，包括股票/ETF 分钟线，云端工作台管理员可以手动同步」。

此前两处缺口：

1. 中心侧 `kline_etf_minute` 表已注册，但 ingest 从未产出（`sync_history` 只写股票）。
   ETF 分钟只能由客户端直连上游，与「客户端不再直连、中心是唯一源」矛盾。
2. 同步时刻全由 ingest 调度表固定（盘后 15:35 / 16:15 …），上游晚到只能干等。

改动：

| 位置 | 改动 |
| --- | --- |
| `ingest/fetchers/minute.py` | `sync_history(..., asset="stock"\|"etf")` → `kline_minute` / `kline_etf_minute`；`sync_intraday` 增加 ETF 瞬态 |
| `ingest/store.py` `contract.py` | 注册 `etf_intraday_minute`（瞬态目录 `.etf_intraday_minute`，点开头硬约束不变） |
| `ingest/main.py` | 新任务 `minute_history`（股票 + ETF 一次跑）；bootstrap 改调它 |
| `ingest/main.py` | `start_job` / `job_status`：后台 daemon 线程、同任务互斥、状态含 queued/running/succeeded/failed |
| `ingest/live/quotesrv.py` | `GET /api/internal/jobs`、`POST /api/internal/jobs`（新增 `do_POST`） |
| Go `store/schema.go` `catalog.go` `snapshot` `watcher` | 新数据集 `etf_intraday_minute`；`ResolveDataset("full_minute", "etf")` |
| Go `api/server.go` | `/v1/full_minute?asset=etf` 与股票同构（瞬态优先、正式兜底）；`/v1/healthz` 加 ETF 瞬态行数 |
| Go `api/adminjobs.go` | `GET /v1/admin/jobs`、`POST /v1/admin/jobs/{task}`（adminGuard，直连 ingest、5s 超时、透传状态码） |
| 控制台 `console.html` | 「手动同步」区块：按服务端 `allowed` 渲染按钮，运行中轮询，不另抄任务清单 |
| `docker-compose.yml` `deploy.sh` | ingest 透传 `CENTER_FUYAO_KEY`（空 = 扶摇类任务跳过，行情类不受影响） |
| 前端 | 财务默认源从 fuyao 改 center；fuyao/同花顺 文案统一改「团队数据中心」 |

为什么不把任务状态放 Go 侧：任务队列、互斥、eltdx 连接都在 ingest 进程里，两边各存一份
状态必然漂移。Go 只做「管理入口 + 透传」，状态只有一个来源。

为什么 `minute_intraday` 不在手动清单：它依赖 9:25–15:05 窗口，全时段手动触发只会拿到
半截数据；要补当日分钟应该等收盘，或用正式分区的 `minute_history`。
