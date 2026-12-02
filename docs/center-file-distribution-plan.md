# 整分区文件分发（中心端点 + 客户端契约）

> 客户端首次全量回补 / 向前补历史时，不再逐日打 `/v1/minute` JSON（每请求约 1.2s
> 固定开销），改为直接拉 `date=YYYY-MM-DD/part.parquet` 原文件，本地
> `pl.read_parquet` → 按 symbols 过滤 → 落盘。
>
> 分发通道 = **EasyTier 虚拟网内直连中心**（实测 联通↔移动 DIRECT 13.4MB/s）。
> 不做 CDN（R2 实测 28KB/s，2026-12-01），不做分块做种（见
> `p2p-mesh-distribution-plan.md`，那是上量后的扩展）。

---

## 1. 现状（已实现，2026-12-02 上线）

| 项 | 值 |
| --- | --- |
| 端点 | `GET/HEAD /v1/files`、`GET /v1/files/index` |
| 鉴权 | 现有 Bearer token / 账号 key；无 token 401 |
| sha256 | 响应头 `X-Content-SHA256`，懒算 + 按 mtime/size 缓存 |
| gzip | `/v1/files` 跳过（parquet 自压缩，再压会破坏 Range 与校验） |
| 实测（本机经 EasyTier 拉 14.7MB 分钟分区） | **1.08s，13.65MB/s，sha256 一致** |
| 分钟分区数 | 167（2024…2026-12-02） |

代码：`data_center/internal/api/files.go`，测试 `files_test.go`。

---

## 2. 端点契约

### 2.1 拉整分区

```
GET  /v1/files?dataset=minute&date=2026-08-17
HEAD 同上
```

| 参数 | 说明 |
| --- | --- |
| `dataset` | 语义名（`minute` / `daily` / `adj_factor` / `instruments` …），与 `/v1/partitions` 一致 |
| `asset` | 可选，`stock`(默认) / `index` / `etf`，翻译规则同 `ResolveDataset` |
| `date` | `YYYY-MM-DD`，正则校验 + Catalog 白名单查表，不接受任何路径片段 |

响应：

| 头 | 值 |
| --- | --- |
| `Content-Type` | `application/octet-stream` |
| `X-Content-SHA256` | 文件 sha256（小写 hex） |
| `Cache-Control` | `public, max-age=31536000, immutable` |
| `Content-Length` / `Last-Modified` / `Accept-Ranges` | `http.ServeContent` 提供，支持 Range |

错误：`401` 未鉴权 / `404` 分区不存在 / `400` 参数非法。

### 2.2 日期清单

```
GET /v1/files/index?dataset=minute
```

```json
{ "dataset": "minute", "dates": ["2024-01-02", "..."], "latest": "2026-12-02",
  "sha256": { "2026-08-17": "<已缓存过的 hex>" } }
```

- `sha256` 只含服务端已计算过的日期（此前被 GET/HEAD 触发过）；**未算过的不会编造**。
  客户端校验以 GET 响应头为准，不依赖这里。
- 用途：客户端决定「本地还缺哪些天」，避免逐日 404 探测。

---

## 3. 客户端契约

### 3.1 新增方法

在现有 center provider 上加一个能力（不改原有 `/v1/*` 路径）：

```python
def iter_minute_files(
    self, dates: list[str], asset_type: str = "stock",
) -> Iterator[tuple[str, pl.DataFrame]]:
    """按日期拉整分区 parquet，本地过滤。仅用于全量回补 / 补洞。"""
```

返回 `(date, frame)`，调用方逐日消费、逐日落盘，避免一次性堆在内存。

### 3.2 实现要点

1. `GET /v1/files/index?dataset=minute` 拿 `dates`，与本地已有日期求差集。
2. 逐日 `GET /v1/files?dataset=minute&date=X`：
   - 流式下载到 `tempfile.NamedTemporaryFile`（**不读进内存再解析**）；
   - 边下边算 sha256，与 `X-Content-SHA256` 比对，不符 → 丢弃该日。
3. `pl.read_parquet(tmp)` → `.filter(pl.col("symbol").is_in(symbols))` → yield。
4. 失败 / 404 / 校验不过 → 该日标记为「回退 API」，由上层用现有 `/v1/minute` 补。
5. `date >= cutoff_date`（近 7 天，分区仍在重算）**不走本路径**，直接走 API。

**并发**：默认串行（内存峰值 = 单文件 + 单日过滤结果）。要并发时上限 2–3，
不能再高——单分区解压后约 150MB。

**为什么不复用 `/v1/minute` 的归一化**：中心 parquet 就是客户端落盘口径
（`ENRICHED_STORAGE_COLS`），列名一致，无需二次映射。若列名漂移，`read_parquet`
后按 schema 断言失败，走回退路径，不静默降级。

### 3.3 路由决策

| 场景 | 走哪 |
| --- | --- |
| 首次全量回补 / 向前扩展 ≥ N 交易日 | **整文件**，失败日回退 API |
| 每日增量（缺几天） | 中心 `/v1/minute`（内存快照，够快） |
| 实时 / 盘中修复轮 | 中心 `/v1/full_minute` |
| 自选池少量票少量时间 | 中心 `/v1/minute`（拉整块反而不划算） |

判据复用 `sync_and_persist_minute` 已有的 `force_full_days` / `extend_backward`。

### 3.4 落盘

读出的帧直接喂现有 `_persist` / `_write_minute_partition`，merge-upsert 与去重逻辑
不变。整块含全市场，过滤后与 API 路径产出的行完全一致（同源 parquet）。

---

## 4. 分阶段

| 阶段 | 内容 | 验收 | 状态 |
| --- | --- | --- | --- |
| **P1 中心端点** | `/v1/files` + `/v1/files/index` + sha 缓存 | 本机 curl 拉分区 sha 一致 | ✅ 2026-12-02 |
| **P2 客户端读取** | `iter_minute_files`，临时文件 + 流式 sha | 单测 + 真机：与 `/v1/minute` 产出逐行一致 | ✅ 2026-12-02 |
| **P3 路由接入** | 全量回补走整文件，失败回退 API | 见下方实测 | ✅ 2026-12-02 |
| **P4 扩表** | 日K / 除权 / 财务同法 | 各表回补走本路径 | ✅ 2026-12-02 |
| **P5 观测** | 回退率、失败日期、单日耗时指标 | 日志 / 控制台可见 | ✅ 2026-12-02 |

### P3 实测与路由闸（重要）

整文件路径**不是无条件更快**。同样走 EasyTier 直连（13.65MB/s），实测两端：

| 场景 | `/v1/minute` | `/v1/files` | 结论 |
| --- | --- | --- | --- |
| 25 天 × **50 只**（覆盖率 0.9%） | **4.7s** | 30.9s | 整文件慢 6 倍 |
| 10 天 × **5226 只**（覆盖率 100%） | 322.1s | **12.7s** | **整文件快 25.3 倍** |

行数完全一致（12,483,600 行），产出同源。

原因：整文件永远是**全市场**一块 16MB，取 50 只时下载的 99% 是用不上的数据；
API 只按符号窄读这 50 只（约 2MB）。成本对覆盖率线性，对窗口长度近似无关。

归一到同一窗口长度后打平点约 **8% 覆盖率**，路由闸取 10% 留一倍边际：

```
force_full_days || extend_backward
  && 窗口 >= 20 自然日
  && 请求标的覆盖率 >= 10%（请求标的数 / 该资产全部标的数）
```

覆盖率读不到维表时按 0 处理，保守走 API。常量在
`backend/app/services/kline_sync.py:56`。

---

## 5. 风险

| 风险 | 对策 |
| --- | --- |
| 中心单点（家宽掉线 / 换 IP） | 客户端失败进回退队列，恢复后重试；不丢数据 |
| 近 7 天分区在变 | cutoff 之前才走整文件；近期走 API |
| 客户端内存峰值 | 串行下载 + 逐日释放；并发上限 2–3 |
| 列名漂移（中心改了 parquet schema） | `read_parquet` 后断言必需列，失败即回退，不静默 |
| 上游文件被重算（mtime 变） | sha 随之变；客户端校验失败即重下，不会写坏分区 |
| 中心掉线 / 家宽换 IP | 单日下载 120s 无进展即判该日失败，回落 API，不挂住整轮 |

---

## 5.1 观测（P5）

四组计数器进 `app/services/workload.py`，随 `/api/data/workload` 的 `groups` 一起暴露：

| 组 | 事件 | 含义 |
| --- | --- | --- |
| `bulk.files.minute` | `request` / `completed` / `fallback` | 整文件分钟尝试次数、成功次数、一天都没成而回落 API 的次数 |
| `bulk.files.daily` | 同上 | 日K 同口径 |
| `bulk.files.adj` | 同上 | 除权单文件 |
| `bulk.files.financial` | 同上 | 财务单文件 |

回退率 = `fallback / request`。每条都带 `total_ms` / `max_ms`（单次整段耗时），
单日耗时由日志里的逐日 warning 定位（`center 整文件 %s 失败, 回退 API: %s`）。

---

## 6. 与已有设施

- `/v1/*` JSON API：保留给增量 / 实时 / 小查询与组网失败兜底，不替代。
- R2 更新通道：仍只发版，不碰数据。
- `/v1/files` 不经 `center-8core-minute-gate`（静态吞吐，不占 CPU 闸）。
- 多节点做种（tracker / 用户互传）见 `p2p-mesh-distribution-plan.md`，在 P3 之后按需启动。
