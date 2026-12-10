# 精简版前端 (frontend_lite) 的一键启动 —— 等价于 $env:FRONTEND_APP='lite'; .\dev.ps1
#
# 用法:
#   .\dev-lite.ps1                 # backend:3018 + frontend_lite:3013
#   .\dev-lite.ps1 -BackendPort 8000
#   .\dev-lite.ps1 -FrontendPort 5173
#
# 其余参数 / Ctrl-C 行为完全同 dev.ps1 (它负责端口清理、等后端就绪、双端关闭)。
#
# If you see "running scripts is disabled":
#   Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned

[CmdletBinding()]
param(
    [int]$BackendPort  = 0,
    [int]$FrontendPort = 0,
    [switch]$Force,
    [switch]$NoReload
)

$env:FRONTEND_APP = 'lite'
& (Join-Path $PSScriptRoot 'dev.ps1') `
    -BackendPort  $BackendPort  `
    -FrontendPort $FrontendPort `
    -Force:$Force `
    -NoReload:$NoReload
