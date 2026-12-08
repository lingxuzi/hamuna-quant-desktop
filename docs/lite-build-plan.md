# Lite 版构建方案（策略 + 回测 + QMT 导出 + 模拟盘）

> 目标：同一后端，另起一份前端 `frontend_lite/`，只保留策略、回测、QMT 导出、
> 模拟盘四块能力，UI 走单页工作台（与 `frontend_v2` 完全不同的形态）。
> 数据仍由现有 scheduler 自动同步，lite 前端只读状态。

---

## 1. 边界（先定死，不然后面一定漂）

**lite 做的**：
- 新目录 `frontend_lite/`，独立 `package.json` + `vite.config.ts`，产物 `dist-lite/`
- 复用同一个 FastAPI 后端（`STATIC_DIR` 指向 `frontend_lite/dist-lite`）
- 单页工作台 UI：左策略列表 / 中回测结果 / 右参数与 QMT 导出，模拟盘独立一页

**lite 不做的**：
- 不碰 `backend/app/services/kline_sync.py`、`data_providers/repository.py` 任何一行
- 不做 P2P 节点、不做种、不接 tracker（见 §5）
- 不复制 `frontend_v2/src/lib/api.ts`，只从中挑调用，见 §3 的取舍
- 不新增后端 router；只裁剪注册，见 §2

---

## 2. 后端：`PROFILE=lite` ✅ 已实现

> 环境变量名是 `PROFILE`，不是 `HQUANT_PROFILE` —— `Settings` 没有 `env_prefix`，
> 字段名即变量名。`settings.profile` 默认 `full`。

`backend/app/main.py` 的 router 注册改成 `_ROUTERS` 字典 + `_LITE_ROUTERS` 白名单：

```python
_LITE_ROUTERS = frozenset({
    "core", "auth", "kline", "watchlist", "screener", "backtest", "factors",
    "definitions", "paper", "data", "settings", "strategy", "signals",
    "position_policies", "pipeline", "task_registry", "upgrade_guard",
    "config_backup", "events",
})
```

**白名单不是猜的**——每一项都是回测页或模拟盘页实际调用过的：

| 接口 | 为什么必须留 |
| --- | --- |
| `watchlist` | `StrategyBacktest.tsx:816` 挂载即查，**无 enabled 守卫** |
| `position_policies` | 同上 `:1000`，持仓策略下拉 |
| `factors` / `backtest/factor/columns` | 同上 `:1081-1082`，因子归因 |
| `kline` | `instrument-search` 股票搜索 + K 线图 |
| `screener` | 策略列表走 `GET /api/screener/strategies`，不是 `/api/strategies` |
| `definitions` | 自定义信号 + 因子定义，策略依赖闭包要读 |
| `data` / `settings` / `auth` | 数据状态条、设置页、登录 |
| `events` / `pipeline` / `task_registry` | SSE、长任务、任务进度 |

**实测**：388 → 243 条路由。

扩展发现（`configure_backend_extensions`）在 lite 下带 `only=frozenset({"paper_execution"})`，
**只装「绑定策略自动跟单」一个扩展**，其余一律不发现：

| 扩展 | lite | 说明 |
| --- | --- | --- |
| `paper_execution` | ✅ 保留 | 模拟盘四块功能之一 |
| `assistant` | ❌ | AI 对话助手，lite 用不到 |
| `source_packages` | ❌ | 外部数据源包安装，lite 不承诺扩展契约 |

**为什么 `paper_execution` 能留在 lite**：它的依赖全在 lite 已保留的模块里
（`screener` / `definitions` / `strategy` / `resource_bundle` / `quote_service`），
不碰任何被裁掉的 router。`quote_service` 在 lifespan 里无条件创建，也不受裁剪影响。

**唯一代价**：`paper_execution` 的路由路径在 `/api/custom/paper-execution/*`，
与「lite 不开放扩展面」的表述有出入。但这 5 个端点是内部实现，不承诺给二开方，
只是恰好走扩展机制注册的。

**测试**：`backend/tests/test_lite_profile.py`，33 个用例锁双向契约
（白名单内必须在、白名单外必须消失）。已验证能抓住误删和误加。

**不加**：`openapi.json` 契约快照测试（`tests/test_openapi_contract.py`）现在锁的是
full 档。lite 档不写快照，否则每次 full 加端点都要同步改 lite 快照，维护成本翻倍。

---

## 3. 前端：`frontend_lite/`

### 3.1 复用策略：抄契约，不抄实现

`api.ts` 有 197KB、约 500 个端点。lite 只需要其中约 25 个。三种可选：

| 方案 | 代价 |
| --- | --- |
| 复制 `api.ts` 再删 | 197KB 里删掉 95%，且以后后端改契约要同步两处 |
| 新建精简 `api.ts`，手写 25 个函数 | 约 250 行，契约变化时只改用到的部分 |
| 把 `api.ts` 拆成 `api-core.ts` + 各域文件 | 动 v2 现有代码，回归面大 |

**选第二种**：`frontend_lite/src/lib/api.ts` 手写所需端点，类型定义从
`frontend_v2/src/lib/api.ts` 里**复制接口声明**（`StrategyDetail` / `StrategyBacktestResult`
/ `PaperOverview` 等，约 300 行类型）。类型是纯声明，不存在实现分叉；后端契约一变
`frontend_v2` 先报错，lite 参考着改。

### 3.2 需要的端点清单（约 25 个）

| 域 | 端点 |
| --- | --- |
| 认证 | `authStatus` / `login` / `logout` |
| 数据状态 | `dataStatus`（只读，不调同步） |
| 策略 | `screenerStrategies` / `strategyGet` / `strategySaveConfig` / `strategyDelete` |
| 策略构建 | `strategyBuildStream` / `strategyCodeSave` / `strategyAiStatus` |
| 信号/因子 | `customSignalsList` / `customSignalsOptions` / `factorColumns` |
| 回测 | `strategyBacktestRun` / `backtestStatus` |
| QMT | `strategyQmtExport`（`GET /api/strategies/{id}/qmt`，返回 blob） |
| 模拟盘 | `paperAccounts` / `paperOverview` / `paperOrderCreate` / `paperOrders` / `paperOrderCancel` / `paperTrades` / `paperNav` / `paperStats` / `paperRounds` |
| 设置 | `settingsGet` / `settingsAiUpdate`（AI 生成策略必需） |

### 3.3 策略编辑器：只保留可导出 QMT 的形式

QMT 导出只支持 `matrix_native`、`polars_expr` 和 `minute_filter`（见 `services/qmt_export.py`）。
lite 的策略编辑器必须**把执行后端锁死在这两种**：

- 新建策略时 `execution_backend` 只给 `polars_expr` / `matrix_native` 两个选项
- 不提供 `composite`（叠加策略无法整体导出）
- 不提供 `factor_rank` / `minute_filter` / `python_history_legacy`
- 已有策略若不是这两种，列表里置灰并标注「不支持 QMT 导出」

`BuildRequest.execution_backend` 已经支持显式指定（`strategy.py:618`），前端传死即可，
后端不用改。

### 3.4 源码扩展 / 页面插件：lite 下关闭

`ext_source_import.frontend_root()` 取 `settings.static_dir.parent`，
`pages_admin` 取 `static_dir.parent / "src" / "custom"`。`STATIC_DIR=frontend_lite/dist-lite`
时父目录是 `frontend_lite/`，没有 `src/custom/`。

**行为**：lite 下这两条路径自然返回「无扩展」，不会报错。但必须在 lite 前端**不渲染**
「设置 → 页面插件」入口，否则用户看到空列表会困惑。设置页在 lite 里只保留 AI 配置。

---

## 4. UI：单页工作台

```
┌──────────────────────────────────────────────────────────────────┐
│  H-Quant Lite          数据 ● 就绪    [模拟盘]  [设置]           │
├────────────┬────────────────────────────────┬────────────────────┤
│ 策略        │  回测曲线 + 指标条               │  参数 / 交易明细 /  │
│ ─────────  │                                │  QMT 导出          │
│ 均线突破 ▸  │  ┌──────────────────────────┐  │                    │
│ 放量回踩    │  │                          │  │  起始日 ____        │
│ 新高缩量    │  │      equity curve        │  │  结束日 ____        │
│            │  │                          │  │  持仓数 ____        │
│ [+ 新建]   │  └──────────────────────────┘  │  ─────────────     │
│ [AI 生成]  │  收益 年化 回撤 夏普 胜率        │  [运行回测]        │
│            │  ────────────────────────────  │  [导出 QMT]        │
│            │  交易明细表                     │                    │
└────────────┴────────────────────────────────┴────────────────────┘
```

技术栈与 `frontend_v2` 一致（React18 + Vite + TS + TanStack Query + Tailwind + ECharts），
但**不引** framer-motion / react-grid-layout / lightweight-charts / dnd-kit，
lite 不需要拖拽布局和分时图。UI 规范走 `oil-ui` skill。

---

## 5. 与 P2P 方案的关系（必须写进代码注释）

P2P 计划（`docs/p2p-mesh-distribution-plan.md`）P5 阶段改的是
「客户端下载分区 → 复用 `_persist` / `_write_minute_partition` 落盘」。

lite 的数据同步走 `services/kline_sync.py` → `data_providers/repository.py` 落盘。
**两者是同一条写入路径**。约定：

1. lite 只**调用**已有同步函数，不修改落盘实现 —— P2P 改落盘时不影响 lite
2. P2P 也只**调用** `_persist`，不改它 —— lite 不因为 P2P 上线而需要改代码
3. lite **不做种**：lite 用户机器不上传分区。做种是完整版节点的能力，见 P2P §3.3

如果将来 lite 要支持从邻居拉数据，那也应该复用 P2P 的客户端模块，而不是自己写一套。

---

## 6. 构建与分发

- `frontend_lite/` 独立 `pnpm build`，产物进 `dist-lite/`
- Dockerfile 增加一个 `lite` 构建阶段（约 15 行），用 `ARG FRONTEND=lite` 切换
- `dev.sh` 增加 `FRONTEND_APP=lite` 分支
- lite 镜像体积目标：比完整镜像小（不装 assistant / codex 等）

---

## 7. 分阶段

| 阶段 | 内容 | 验收 | 估时 |
| --- | --- | --- | --- |
| L1 ✅ | 后端 `PROFILE=lite` + 白名单 + 只装 paper_execution | 388→243 路由，`test_lite_profile.py` 38 用例 | 已完成 |
| L2 | `frontend_lite/` 骨架 + 精简 api.ts | 能登录、能列策略 | 1 天 |
| L3 | 单页工作台：策略列表 + 回测跑通 | 跑一次回测看到曲线和指标 | 2 天 |
| L4 | QMT 导出 + 参数面板 | 导出脚本与完整版一致 | 半天 |
| L5 | 模拟盘页 | 下单 / 持仓 / 净值 / 回合 | 1 天 |
| L6 | 策略编辑 + AI 生成（锁 QMT 后端） | 新建的策略能导出 | 1 天 |
| L7 | 构建接入 dev.sh / Dockerfile | 一个镜像跑起来 | 半天 |

合计约 6.5 人日。L3 完成即可内部试用。
