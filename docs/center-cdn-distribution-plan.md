# 中心数据 CDN 分发方案（R2 + 自定义域）

> 目标：客户端首次全量回补分钟 K 等历史数据时不再逐请求回源中心，而是从
> Cloudflare R2（自定义域）就近下载整分区 parquet 文件。中心只在上传侧工作，
> 读取负载下沉到 CDN 边缘。
>
> 本方案复用仓库**已有的 R2 基础设施**（`release.yml` 的更新通道），不新建云资源。

> **已否决（2026-12-01/02）**：R2 dev 域实测 28KB/s，且 EasyTier 虚拟网内直连中心
> 实测 13.4MB/s。本方案的「客户端读取侧」已由
> [`center-file-distribution-plan.md`](./center-file-distribution-plan.md) 替代
> （中心 `/v1/files` 端点，已上线）。剩余有效内容：整分区为分发单元的判断、index
> 清单模式、按「回补规模」路由的想法。上传侧 / R2 相关段落不再实施。

---

## 1. 结论

- **分发单元 = 整分区 parquet 文件**，不是查询结果。一天一张
  `date=YYYY-MM-DD/part.parquet`，写完即不可变，天然适合边缘长缓存。
- **上传侧**：中心 ingest 盘后把新分区推到 R2 `data/<ds>/date=.../part.parquet`
  （照抄 `release.yml` 的 `aws s3 cp` 模式）。
- **读取侧**：客户端新增「CDN 文件源」，**只用于首次全量回补 / 历史补洞**；增量、
  实时、少量自选查询仍走现有中心 `/v1/minute` API（那里已经有内存快照和分页）。
- **减服务器压力**的本质：全市场首次回补这种「把整段历史搬一遍」的流量全部走 CDN，
  中心不参与；日常增量流量小、走 API 更省事（不必为几行数据拉整块 15MB 文件）。

**为什么不选 P2P**：中心现有接口只发「按 symbol+date 过滤后的 JSON 流」，每个客户端
要的子集各不相同，peer 之间没有可复用的下载单元，P2P 命中率接近 0；且经实测
服务器 CPU 1%、网卡未打满，慢在公网往返延迟与逐请求固定开销，不是带宽被打满。
P2P 解的是「源站带宽扛不住海量同质下载」，与本问题的病根不匹配。CDN 边缘就近 +
整块文件缓存，对症且运维成本低一个量级。

---

## 2. 现状（已实测，2026-12-01）

| 事实 | 数值 / 出处 |
| --- | --- |
| 中心只读查询，无文件下载端点 | `server.go` 仅 `/v1/*` JSON；唯一 `part.parquet` 出现在 `ext_data` 扩展表路径 |
| 单请求固定开销主导 | 单日 50 只 1.29s / 500 只 1.92s（行数 ×10，耗时 ×1.5） |
| 服务器负载 | CPU 1.1%（96% idle）、中心容器 CPU 0.00%、24h rx 286GB |
| 公网形态 | 客户端 ↔ 中心为**公网/跨地域**（用户确认） |
| 分钟分区大小 | 单日 `part.parquet` ≈ 15MB（磁盘），驻留内存 ≈ 154MB |
| 现有 R2 | S3 兼容、公开桶、自定义域（`vars.HQUANT_UPDATE_BASE_URL`）、CI 用 aws-cli |

结论：**瓶颈是公网往返 + 逐请求固定开销，不是中心带宽/CPU**。CDN 把「整段历史」
的搬运从「上千次公网小请求」换成「几十块就近文件下载」，根治跨地域延迟。

---

## 3. 架构

```
                 ┌───────────────── 中心机房（10.126.126.18）─────────────────┐
 provider ──→ ingest ──写──→ data/<ds>/date=.../part.parquet                   │
                 │                    │                                          │
                 │                    └─上传任务─→ aws s3 cp ──→ R2 公开桶        │
                 │                                                  │          │
                 │  serve（只读快照）── /v1/minute JSON ──→ 客户端（增量/实时）    │
                 └──────────────────────────────────────────────────┘          │
                                                                    │
   客户端（首次全量回补）── HTTPS GET ──→ Cloudflare 边缘（自定义域，就近命中） ←─┘
                                          └─ 未命中回源 R2 ─ 只此一次
   客户端下载整分区 parquet → 本地 pl.read_parquet → 按 symbols 过滤 → 落盘
```

关键点：

1. **中心仍是唯一写者**，CDN 只是中心 parquet 的只读镜像。数据真相不变。
2. **文件按日期命名、内容不可变** → `Cache-Control: public, max-age=31536000, immutable`
   （文件名含日期，覆盖写 = 新日期，旧文件永不改）。
3. **客户端两条读取路径并存**，由「回补规模」决定走哪条，不是二选一替换。

---

## 4. 数据契约

### 4.1 R2 对象键（镜像中心存储布局，零转换）

| 数据集 | 本地 | R2 Key |
| --- | --- | --- |
| 分钟 K | `data/kline_minute/date=2026-11-30/part.parquet` | `minute/date=2026-11-30/part.parquet` |
| 日 K | `data/kline_daily/date=.../part.parquet` | `daily/date=.../part.parquet` |
| ETF 分钟 | `data/kline_etf_minute/date=...` | `etf_minute/date=...` |
| 除权因子 | `data/adj_factor/all.parquet` | `adj_factor/all.parquet` |
| 财务 | `data/financials/<table>/part.parquet` | `financials/<table>/part.parquet` |

- **保持 parquet 原样上传，不做任何格式转换**。客户端 `pl.read_parquet` 直接读，
  列契约与 `iter_daily`/`get_minute` 归一化后的帧完全一致（中心 parquet 本就是
  客户端落盘口径）。
- 不压缩改名、不分片：单分区单文件已是 DuckDB 优化过的形态，原样分发最省心。

### 4.2 文件清单 / 索引（避免客户端逐日期探测 404）

R2 不能列目录（公开桶不给 List）。客户端要知道「哪些日期有文件」，需要一个**轻量
清单**：

```
minute/index.json   →  { "max_date": "2026-12-01", "dates": ["2024-01-02", ...] }
```

由上传任务在每次上传后**原子覆盖**更新一份（与 `latest.json` 同模式）。
客户端先拉 `index.json`（几 KB），再按需下日期文件。清单缺失/损坏 → 退回中心 API。

---

## 5. 上传侧设计

### 5.1 在哪跑

**推荐：独立 sidecar 容器**（`hquant-publisher`），不嵌进 ingest 主循环。

理由：
- ingest 的调度循环是单线程串行的，上传 15MB×N 文件会卡死取数调度。
- 上传失败不能影响 ingest 正常取数（fail-isolated）。
- 可独立重启、独立限速（公网出口礼貌）。

sidecar 逻辑（Python，复用 ingest 镜像或独立小镜像）：

```
每 5 分钟：
  for ds in [kline_minute, kline_daily, ...]:
    for date_dir newer than last_uploaded:
      aws s3 cp <part.parquet> s3://<bucket>/<ds_short>/date=.../part.parquet
  重建并上传 <ds_short>/index.json（dates 列表 + max_date）
```

- **增量判断**：本地记 `last_uploaded_manifest.json`（key=路径@mtime），只传新增或
  mtime 变过的分区。mtime 变了 = 中心重算过那天（如分钟重修），重传覆盖即可。
- **幂等安全**：parquet 覆盖写无害（同日期只会被中心的「当日修复轮」改写，重传即同步）。

### 5.2 凭据

复用 `release.yml` 那套：`R2_ACCESS_KEY_ID` / `R2_SECRET_ACCESS_KEY` /
`R2_ENDPOINT_URL` / 桶名。服务器上写成 `.env.publisher`（gitignored），sidecar 读环境变量。
**绝不在仓库/PR 里出现凭据**（与现有 `CENTER_TOKEN` 同规矩）。

### 5.3 首次全量灌桶

分钟 K 30 天 = 30×15MB ≈ 450MB；日 K 8828 分区全灌约数 GB。一次性 `aws s3 sync`
扫全量目录灌一遍，之后增量即可。**这一步单独手动跑一次**，不进定时任务。

---

## 6. 客户端读取侧设计

### 6.1 新增「CDN 文件源」（不改现有 center provider 的 API 路径）

在 `backend/app/plugins/` 下**扩展现有 center provider**（同一插件，多一个能力），
新增方法：

```python
def get_minute_files(self, dates: list[str], asset_type: str) -> Iterator[pl.DataFrame]:
    """按日期拉整分区 parquet，本地过滤。仅用于全量回补。"""
```

内部：

1. `GET {CDN_BASE}/minute/index.json` → 拿可用 dates。
2. 对目标窗口内的每个 date：`GET {CDN_BASE}/minute/date=X/part.parquet`（流式下载到
   `tempfile`，`pl.read_parquet`，按请求的 symbols 过滤）。
3. 失败 / 404 / 校验不过 → **标记该日期走 API 兜底**，不丢数据。

**为什么下载到临时文件而非内存**：`/v1/minute` 走 JSON 进内存是几百 KB/请求；
整分区 15MB parquet 解压后 ~154MB，多日期并发解会 OOM。下载→逐文件读→立即过滤→
释放，内存峰值 = 单文件 + 单请求子集。

### 6.2 路由决策：什么走 CDN，什么走 API

| 场景 | 判定 | 走哪 |
| --- | --- | --- |
| 首次全量回补 / 向前扩展 ≥ N 交易日 | 请求窗口大、不是增量 | **CDN 文件**，失败的日期回退 API |
| 每日增量（缺几天） | 窗口窄 | 中心 API（已有内存快照，快） |
| 实时 / 盘中修复轮 | 当日瞬态 | 中心 `/v1/full_minute` |
| 自选池少量票少量时间 | 小查询 | 中心 API（下载整块反而亏） |

判据落在 `sync_and_persist_minute`：已有 `force_full_days` / `extend_backward` 旗标，
复用它们判定「这是全量回补」→ 走 CDN 文件源；否则维持现状。

> 注：chunk 50→500 的改动（`kline_sync.py:46`）与 CDN 互补——CDN 未启用或某天
> 文件缺失时，API 路径仍因 chunk=500 而比原来快 2.6 倍。二者不冲突。

### 6.3 落盘

CDN 文件读出的帧直接喂现有 `_persist`（`_write_minute_partition`），分区 merge-upsert
逻辑不变。下载的整块已含全市场，过滤后写入与 API 路径产出的行**完全一致**（同一份
中心 parquet），幂等去重照常生效。

---

## 7. 分阶段实施

| 阶段 | 内容 | 验收 |
| --- | --- | --- |
| **P1 灌桶 + 清单** | sidecar 把 minute/daily 分区上传 R2，生成 `index.json`；手动全量灌一次 | R2 上 `minute/date=.../part.parquet` 可匿名 GET；`index.json` 正确 |
| **P2 客户端下载** | center provider 加 `get_minute_files`，单测用合成 R2 布局 | 下载→过滤→落盘字节与 API 路径一致 |
| **P3 路由接入** | 全量回补走 CDN，失败回退 API；加 `CENTER_CDN_BASE` 配置开关 | 全市场首次回补实测耗时/流量对比 |
| **P4 扩表** | 日K / 除权 / 财务同法接入 | 各表回补走 CDN |
| **P5 观测** | 上传失败告警、CDN 命中率、回退率指标 | 控制台可见 |

P1、P2 可并行；P3 是收益兑现点，重点实测**首次全量回补端到端耗时**（对照当前 ~2h）。

---

## 8. 风险与对策

| 风险 | 影响 | 对策 |
| --- | --- | --- |
| **自定义域国内访问速度** | CDN 若不快，收益打折 | 必须先实测自定义域国内下载速率；免费套餐走中国大陆节点慢时，考虑阿里云 OSS/CDN 或 Cloudflare 中国网络（需备案）。**这是 P1 前的前置验证项** |
| R2 出口费用 | 免费额度外按量计费 | R2 出流量本身便宜（无 egress fee 是 R2 卖点）；监控用量 |
| 公开桶被爬 | 数据外泄（非机密，但可控性差） | 桶公开但只读；如需防护加签名 URL 或前置鉴权层（P5 再定） |
| 上传滞后于中心重算 | 客户端下到旧分区 | mtime 变动即重传；客户端 `index.json` 的 `max_date` 滞后时对最新几天回退 API |
| 整块 154MB 解压 OOM | 客户端内存峰值 | 逐文件下载→过滤→释放，禁止并发解多日期；限制 CDN 路径并发为 1 |
| 凭据泄漏 | 安全 | 与 `CENTER_TOKEN` 同规矩：只走 gitignored env，绝不进仓库 |

---

## 9. 与现有基础设施的对照（不重复造）

| 已有 | 本次复用方式 |
| --- | --- |
| R2 桶 + 自定义域 + aws-cli 凭据（`release.yml`） | 同桶同域名，另开 `data/` 前缀；凭据同一套 |
| `latest.json` 原子覆盖 + 公开读模式 | `index.json` 照抄这一模式 |
| center provider 的分页/归一化 | CDN 下载后复用同一归一化，产出一致 |
| `_write_minute_partition` 幂等落盘 | 不变 |

---

## 10. 待你拍板的开放项

1. **自定义域国内速率**（P1 前置）：需要先从一个国内网络实测
   `curl -o /dev/null -w '%{speed_download}` 下载一个 R2 大文件，确认可接受再动工。
2. **公开桶 vs 签名 URL**：数据非机密，倾向公开只读；是否需要基础防爬？
3. **P1 优先级**：是先做 sidecar 灌桶（能看到 R2 上有文件），还是先把 P2 客户端
   下载能力的单测骨架搭起来（不依赖真实 R2，用本地目录模拟）？
