# EasyTier 组网组件（运行时按需下载）

桌面客户端用 `backend/app/mesh_bootstrap.py` 拉起 EasyTier 建 TUN，接入数据网段后
直连中心。**组件不再打进安装包**：约 25MB 的无签名 PE + Npcap 组件（`Packet.dll`）
会让整个 Setup.exe 被杀软重点扫描/误报，且多数用户用不到组网。改为客户端首次
使用时由 `app/services/component_download.py` 从 R2 下载到
`data/components/easytier/`。

## 发布链路（CI 自动，无需手工备料）

`release.yml` 的 manifest 作业：

1. 从官方 release 下载三平台 zip（版本钉死在 workflow 的 `ET_VERSION`，现为 v2.6.4）
2. 只挑必要文件打成 `components/mesh-{windows,macos,linux}-{ver}.zip`
3. 生成固定名清单 `components/mesh-{plat}.json`（`path` / `size` / `sha256`）
4. 上传 R2，并公网自检清单与 zip 均可读

| 平台 | 包 | 打进组件 zip 的文件 |
| --- | --- | --- |
| Windows x64 | `easytier-windows-x86_64-vX.Y.Z.zip` | `easytier-core.exe`、`wintun.dll`、`Packet.dll` |
| macOS arm64 | `easytier-macos-aarch64-vX.Y.Z.zip` | `easytier-core` |
| Linux x64 | `easytier-linux-x86_64-vX.Y.Z.zip` | `easytier-core` |

> **`Packet.dll` 不能省**：它是 `easytier-core.exe` 的**静态导入**（PE 导入表里
> 有 `PacketOpenAdapter` 等 11 个符号，没有延迟加载表），缺了它 Windows 加载器
> 在进程启动时就失败，客户端提示「找不到 packet.dll」、建网全线失败。
> v0.3.38 为了降杀软误报删掉它，直接导致建网不可用。

> **`WinDivert64.sys` 不要带**：它不在导入表里，只在 `faketcp` 隧道运行时按需加载，
> 我们走 UDP + `tcp://` peer 用不到；而它是内核驱动、被大量恶意软件滥用，
> 是杀软启发式扫描的头号目标。移除它是唯一安全的减误报措施。

> **macOS 可执行位与签名**：zip 不保留可执行位，客户端安装后补 `chmod +x`；
> 并做 ad-hoc `codesign --force --sign -` —— Apple Silicon 内核会直接杀掉
> 没有签名的 Mach-O。

## 版本约束

网段里各节点版本越接近越稳（现网 = 2.6.4）。升级时三方一起升：VPS `/opt/easytier`、
中心 `/opt/easytier`、以及 release.yml 的 `ET_VERSION`。不要只升客户端。

## 本地开发

开发模式 `_bundle_root()` 读仓库根 `packaging/easytier/`（仍被 `.gitignore` 忽略）。
需要本地验证时按上表手工解压到该目录；或直接在设置里把 `UPDATE_BASE_URL` 指向
R2 让 `component_download` 走真实下载（开发模式 `required=False` 不弹窗，需手动
`POST /api/mesh/component/install`）。

## 运行期行为

- `mesh_bootstrap.ensure_mesh()` 先查本机是否已有 `10.144.x` 地址；有就直接返回，
  不再提权。
- core 按优先级找：`data/components/easytier/`（按需下载）→ `_MEIPASS/easytier/`
  （老版本安装包兼容）→ 开发模式仓库 `packaging/easytier/`。
- 没有则凭登录拿到的 api_key 打 tracker `/v1/mesh/config` 换配置，写一份
  0600 临时 toml，提权起 `easytier-core -c <toml>`，等 TUN 出现地址（60s 超时），
  最后删临时文件。
- 提权方式：Windows `Start-Process -Verb RunAs`（UAC）、macOS `osascript ... with
  administrator privileges`（`nohup` 防被 shell 回收）、Linux `pkexec` 起
  `setsid ... &`（无则 `sudo -n`）。easytier-core 无 daemon 参数，必须显式后台化。
- 组件下载完成时若已登录，会自动补建一次网段，不需要用户再点重试。
- 失败不阻断启动：用户仍可在设置页重试或手填中心地址。
