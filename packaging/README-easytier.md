# EasyTier 组网组件（打包用）

桌面客户端启动时用 `backend/app/mesh_bootstrap.py` 拉起 EasyTier 建 TUN，接入
数据网段后直连中心。**二进制不入 Git**（每个 20–25MB，且随版本变），构建前解压到
`packaging/easytier/`，PyInstaller 会整体装到 `_internal/easytier/`。

## 准备（构建机执行，按目标平台）

从 <https://github.com/EasyTier/EasyTier/releases> 下载对应 zip 并只保留需要的文件：

| 平台 | 包 | 放到 `packaging/easytier/` |
| --- | --- | --- |
| Windows x64 | `easytier-windows-x86_64-vX.Y.Z.zip` | `easytier-core.exe`、`wintun.dll`、`Packet.dll` |
| macOS arm64 / x64 | `easytier-macos-{aarch64,x86_64}-vX.Y.Z.zip` | `easytier-core`（`chmod +x`） |
| Linux x64 | `easytier-linux-x86_64-vX.Y.Z.zip` | `easytier-core`（`chmod +x`） |

> **`Packet.dll` 不能省**：它是 `easytier-core.exe` 的**静态导入**（PE 导入表里
> 有 `PacketOpenAdapter` 等 11 个符号，没有延迟加载表），缺了它 Windows 加载器
> 在进程启动时就失败，客户端提示「找不到 packet.dll」、建网全线失败。
> v0.3.38 为了降杀软误报删掉它，直接导致建网不可用。

> **`WinDivert64.sys` 不要带**：它不在导入表里，只在 `faketcp` 隧道运行时按需加载，
> 我们走 UDP + `tcp://` peer 用不到；而它是内核驱动、被大量恶意软件滥用，
> 是杀软启发式扫描的头号目标。移除它是唯一安全的减误报措施。

```bash
V=v2.6.4
mkdir -p packaging/easytier
# 以 Linux 为例
curl -sL -o /tmp/et.zip "https://github.com/EasyTier/EasyTier/releases/download/$V/easytier-linux-x86_64-$V.zip"
unzip -j -o /tmp/et.zip '*/easytier-core' -d packaging/easytier
chmod +x packaging/easytier/easytier-core
```

`.gitignore` 已忽略 `packaging/easytier/`。

> ⚠️ **发版前检查**：`packaging/easytier/` 当前只有 Linux 二进制。Windows / macOS
> 构建机会各读各的目录，所以三个平台都要在各自构建机上准备。缺了不会构建失败
> （spec 只打警告），但那个平台的客户端装完连不上网段——只能手填 CENTER_URL。

## 版本约束

网段里各节点版本越接近越稳（现网 = 2.6.4）。升级时三方一起升：VPS `/opt/easytier`、
中心 `/opt/easytier`、本目录。不要只升客户端。

## 运行期行为

- `mesh_bootstrap.ensure_mesh()` 先查本机是否已有 `10.144.x` 地址；有就直接返回，
  不再提权。
- 没有则凭登录拿到的 api_key 打 tracker `/v1/mesh/config` 换配置，写一份
  0600 临时 toml，提权起 `easytier-core -c <toml>`，等 TUN 出现地址（25s 超时），
  最后删临时文件。
- 提权方式：Windows `Start-Process -Verb RunAs`（UAC）、macOS `osascript ... with
  administrator privileges`（`nohup` 防被 shell 回收）、Linux `pkexec` 起
  `setsid ... &`（无则 `sudo -n`）。easytier-core 无 daemon 参数，必须显式后台化。
- 首次安装时启动阶段还没有账号 key，网段建不起来；登录成功后 `ensure_mesh_async`
  在后台线程补建一次，不阻塞登录响应。
- 失败不阻断启动：用户仍可在设置页手填中心地址。
