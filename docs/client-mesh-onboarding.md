# 客户端零命令接入数据网段

> 用户装完桌面客户端，双击打开即可用。首次启动弹一次系统授权框（Windows UAC /
> macOS 管理员授权 / Linux pkexec），之后每次启动复用规则，不再打扰。

## 为什么需要组网

数据面（`/v1/files` 整分区、`/v1/minute` 增量）只对 EasyTier 网段内的客户端开放，
不开公网端口。客户端必须建 TUN 才能直连中心 `10.144.0.2:3020`。

建 TUN 是内核操作，需要管理员 / root —— 这是操作系统限制，不是实现选择。

## 启动时序

```
桌面客户端启动
  │
  ├─1─ _tun_present()? 本机已有 10.144.x 地址?
  │       是 → 直接进入后端启动（不再提权）
  │
  ├─2─ 找 easytier-core：data/components/easytier/（首次使用从 R2 下载）
  │       → _MEIPASS/easytier/（老版本安装包兼容）→ 开发模式 packaging/easytier/
  │       缺 → 记日志，继续启动；桌面版前端弹「下载必要文件」，
  │             装完由 component_download 自动补建一次
  │
  ├─3─ GET http://116.62.181.59:42100/v1/mesh/config
  │       Authorization: Bearer <api_key>（登录时落盘）
  │       401 → 未登录/账号无效，继续启动
  │       200 → {network_name, network_secret, peers, ipv4, mtu}
  │
  ├─4─ 写临时 toml（0600，落在 data/）→ 提权起 easytier-core
  │       Windows: 路径经 -ArgumentList 传（**不能用环境变量**：UAC 提权会在新
  │                会话执行，环境块按提权令牌重建，调用方的 env 一个都到不了；
  │                只传环境变量会导致进程根本没启动，日志为空、只剩 60s 超时）
  │                经 run.cmd 重定向 stdout → console.log（easytier 立即失败时
  │                文件日志是 0 字节，原因只在 stdout）
  │       macOS:   osascript ... with administrator privileges（路径走 ET_ 环境变量）
  │       Linux:   pkexec（无则 sudo -n，路径走 ET_ 环境变量）
  │
  ├─5─ 轮询等 TUN 出现 10.144.x 地址（60s 预算）
  │       已有 easytier-core 在跑时只等地址，不再起第二个进程
  │
  └─6─ 删除临时 toml
```

启动路径是**后台线程**（`ensure_mesh_async`），窗口不等组网就打开；结果进
`mesh_bootstrap` 的进程级状态，设置页「数据网段」实时显示，成功后自动转为已接入。

失败原因不再只有「超时」：easytier 的 `--file-log-dir` 日志与 stdout 重定向
（`data/logs/easytier/console.log`）尾部会拼进 detail。后者是必需的 —— easytier
的文件日志异步刷盘，进程因建不出 TUN 立刻退出时 `easytier.log` 是 0 字节。

任一步失败只记 warning，**不阻断后端启动**。用户在设置页可以手动填 `CENTER_URL`
走直连（内网部署、已有专线的机器）。

## Windows 提权的两处字节级陷阱

这两处都在「提权进程有没有留下痕迹」之前生效：错了不会有任何报错，只有
「60s 超时 + (无日志)」。

### 1. run.cmd 必须按字节写

`Path.write_text()` 在 Windows 上默认 `newline=None`，会把字符串里**每一个**
`\n` 再翻译成 `os.linesep`。源码里已经写了 `\r\n`，落盘就成了 `\r\r\n`
（源码 155 字节 → 落盘 157 字节）。cmd 按 CRLF 切批处理行，多出来的 CR 让
每行都带尾随字符。

所以批处理正文写成模块级 `bytes` 常量，用 `write_bytes()` 落盘，一个字节都不
让平台插手。`tests/test_mesh_bootstrap.py::test_run_cmd_written_byte_exact`
盯着这个，且只在**原生 Windows** CI 上跑（Linux 上 `write_text` 不会翻倍）。

### 2. `cmd /s /c` 的引号预算

`/s` 的规则是「剥掉整串的首尾两个引号字符，其余原样保留」。所以原始串必须长成：

```
""<脚本>" "<参数1>" ... "<参数N>"
```

前面多一个引号（剥完脚本路径仍带引号），**结尾多一个引号**（剥完最后一个参数
仍带引号）。参数本身已各自包了一对引号，所以结尾那个只能是「一个」——写成两个
就成三连引号，剥完剩 `"<参数N>"`，尾部多一个引号：

- `%~N` 展开成 `D:\...\console.log"`
- 重定向目标成了带引号的文件名 → cmd 打不开 → **那一行整行不执行**
- 结果：`console.log` 和 `easytier.log` 一个都建不出来，现场只剩一句超时

`tests/test_mesh_bootstrap.py::test_spawn_windows_args_survive_cmd_quote_stripping`
用一个模拟 cmd 解析规则的解析器钉死这条：剥完之后每个参数必须还是干净的路径。

## 首次登录为什么不再有死锁

账号库在 **tracker**（公网 VPS，客户端本来就要连它）。新装客户端只配
`TRACKER_URL` 一个地址：

1. `POST /v1/account/register`（或 `login`）→ 返回 `api_key` + 完整入网配置
   （`network_name` / `network_secret` / `peers` / `ipv4` / `mtu`）；
2. `api_key` 落 `secrets.json` 的 `center_api_key`（唯一凭证：数据面 + 心跳 + 候选）；
   该字段落盘加密（AES-256-GCM，主密钥在 `data/user_data/.secret.key`），不备份出去就不会丢；
3. 直接用响应里的配置建 TUN，不再额外打一次 tracker。

登录/注册全程不碰中心 —— 中心在家宽后面、公网不可达，登录阶段本来也用不到它。
入网后数据面才连 `10.144.0.2:3020`。

## 为什么每次启动都弹授权（Windows/macOS）

不会。三个平台的提权方式都会把授权结果记住：

- **Windows**：UAC 对话框的"是"对本次会话有效；重复启动同一受信任路径的程序通常
  不再弹。真正每次都弹的情况是程序路径/签名变了（例如覆盖安装到新目录）。
- **macOS**：第一次 `osascript ... with administrator privileges` 授权后，弹窗里
  可以勾选"始终允许"，之后同一条命令不再询问。
- **Linux**：`pkexec` 对同一可执行文件的授权由 polkit 缓存（默认 5 分钟），
  长期免密需管理员写 `/etc/polkit-1/rules.d/` 规则。

如果用户拒绝授权：网段建不起来，应用仍能打开，但数据面取不到。此时设置页会显示
连不上中心，用户可以手动在那个机器上跑一次提权，或由管理员配置 polkit/计划任务。

## 网段参数

| 项 | 值 |
| --- | --- |
| 网段名 | `HMCZ-MESH` |
| CIDR | `10.144.0.0/16` |
| VPS relay（公网） | `116.62.181.59`，`tcp/udp 12010`、`wg/ws 12011`、`wss 12012` |
| VPS 网段地址 | `10.144.0.1` |
| 中心 | `10.144.0.2` |
| 客户端 | 由 tracker 按「api_key + 设备标识」哈希分配到 `10.144.1.2–255`；老客户端不带 `X-Device-Id` 时退回纯 api_key 哈希，地址不变 |
| MTU | 1380 |

**同账号多台设备**：`api_key` 是账号级的，只按它哈希会让两台机器拿到同一个
`10.144.1.x`，同时在线时路由表里出现两条同 IP 的 DIRECT，回包只到其中一台
（现场表现：进程都在、接口 Up、地址也在，但 ping 时通时断）。所以客户端首次运行
时生成 `data/device-id`（随机 UUID，不绑硬件），登录与 `GET /v1/mesh/config`
都带 `X-Device-Id` 头，tracker 用它参与哈希。老客户端不带这个头，行为与地址
完全不变。

密钥只存在 tracker 的 `TRACKER_MESH_SECRET`，不打进安装包。`GET /v1/mesh/config`
凭 api_key 换（未带凭证 401，tracker 未配网段 503），登录/注册响应里也会直接带一份。

## 与旧网段的关系

旧网段 `HMCZ`（`10.126.126.0/24`）保持运行，是回滚路径。新网段是独立实例
（VPS 上 `easytier@mesh1.service`），两者互不影响。

## 入网之后：对等拉数据

入网不是为了连中心（中心在家宽后面，公网不可达），而是为了**节点之间互拉数据**：

1. 后台线程每 60s 向 `TRACKER_URL`（默认公网 VPS `116.62.181.59:42100`）报心跳
   （`node_id` / 网段 IP / 实际监听端口 / 自己有哪些数据集 / `kind=slave`），
   用登录拿到的 **api_key** 做 `Authorization: Bearer`。中心自己报 `kind=center`。
   账号库就在 tracker，不再有「中心签票、tracker 验签」那一层。
2. 拉数据时先问 tracker 要候选，测延迟排序后按顺序找第一个有这天的节点：
   - `kind=center` → `HEAD /v1/files` + `Authorization: Bearer <api_key>`（探测用
     `/v1/files/index`）；中心也参与排队，网段内直连往往最快；
   - `kind=slave` → `HEAD /api/node/files`（探测用 `/api/node/index`），只靠网段
     地址门禁，不带令牌。
3. 任何一步失败（tracker 不可达 / 没候选 / 哈希不符 / 404）都无声回落中心。

做种是隐式的：本机落盘的分区直接通过 `/api/node/files` 给邻居，无需额外操作。
端点只对 `10.144.*` 和局域网开放，公网地址直接 403。

不做种（或不想让别人拉）时，退出 EasyTier 即可 —— 无 TUN 时心跳和选源都自动跳过，
只从中心取数，功能不受影响。

### 配置项

| 环境变量 | 打包版默认 | 源码运行默认 | 作用 |
| --- | --- | --- | --- |
| `TRACKER_URL` | `http://116.62.181.59:42100` | 空 = 不能登录/入网/不做种 | 账号 + 入网配置 + 节点发现 |
| `CENTER_URL` | `http://10.144.0.2:3020` | 空 = 只做对等取数 | 数据面主力 + 兜底 |

两者是不同角色：**tracker 开户/发配置/告诉你谁在线，中心给数据**。
任一非空即 `auth.mode()=="center"`；两者都空 → 本地密码 + 本地数据源（自建单机）。tracker 挂了或候选全空，
客户端照常从中心取数，只是慢一点；中心挂了 P2P 只能服务已缓存的日期。

客户端只需知道 tracker 地址就能入网拉数据 —— 它不需要预先知道任何邻居 IP，
IP 列表全部从 tracker 现取。`TRACKER_URL` 可直接改环境变量覆盖，换 tracker 不用改代码。

## 相关文件

| 位置 | 作用 |
| --- | --- |
| `backend/app/mesh_bootstrap.py` | 客户端自举逻辑 |
| `backend/app/desktop.py::_bootstrap_mesh` | 启动时调用点 |
| `backend/app/services/node_agent.py` | 心跳上报（网段 IP / 端口 / 数据集） |
| `backend/app/services/peer_source.py` | 候选发现、延迟排序、按日期选源 |
| `backend/app/api/node_files.py` | 做种端点 `/api/node/files`、`/api/node/index` |
| `backend/app/plugins/center/provider.py::_peer_partition` | 对等优先、中心回落 |
| `backend/app/plugins/center/account_client.py` | 登录/注册直连 tracker |
| `data_center/tracker/accounts.go`、`accounts_http.go` | tracker 账号库 + 注册/登录/导出/网段下发 |
| `data_center/tracker/` | 公网 tracker（心跳 / 候选 / 统计 / 账号） |
| `data_center/internal/accountmirror/` | 中心侧只读账号镜像（60s 同步） |
| `data_center/internal/heartbeat/` | 中心以 `kind=center` 报到 tracker |
| `data_center/docker-compose.yml` | `CENTER_TRACKER_URL` / `CENTER_TRACKER_TOKEN` / `CENTER_MESH_IP` |
| `packaging/hquant.spec` | 把 easytier 二进制收进安装包 |
| `packaging/README-easytier.md` | 构建前怎么准备二进制 |
