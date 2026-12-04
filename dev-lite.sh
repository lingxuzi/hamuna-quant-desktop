#!/usr/bin/env bash
# 精简版前端 (frontend_lite) 的一键启动 —— 等价于 FRONTEND_APP=lite ./dev.sh
#
# 用法:
#   ./dev-lite.sh                 # backend:3018 + frontend_lite:3013
#   BACKEND_PORT=8000 ./dev-lite.sh
#   FRONTEND_PORT=5173 ./dev-lite.sh
#
# 其余参数 / Ctrl-C 行为完全同 dev.sh (它负责端口清理、等后端就绪、双端关闭)。
exec env FRONTEND_APP=lite "$(dirname "${BASH_SOURCE[0]}")/dev.sh" "$@"
