#!/usr/bin/env bash
# 一键部署中心数据服务 —— serve(Go 分发) + ingest(Python 取数/实时) 两容器。
#
# 用法:
#   ./deploy.sh deploy     # 构建镜像 + 起容器 + 探活 (默认)
#   ./deploy.sh up         # 只起容器 (镜像已存在)
#   ./deploy.sh down       # 停容器
#   ./deploy.sh logs       # 跟随日志
#   ./deploy.sh status     # 容器状态
#
# ingest 内置: 空 data/ 会自动首次回补 (维表→除权→日K→分钟), 不需宿主机另跑后端。
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
COMPOSE=(docker compose -f "$HERE/docker-compose.yml" --project-directory "$HERE")

info() { echo "[deploy] $*"; }
die()  { echo "[deploy] $*" >&2; exit 1; }

# ── 1. 前置检查 ──────────────────────────────────────────
command -v docker >/dev/null 2>&1 || die "docker 未安装"
docker compose version >/dev/null 2>&1 || die "Docker Compose v2 未安装"

DATA_DIR="${DATA_DIR:-$ROOT/data}"
# 空目录是合法的: ingest 容器启动会首次回补。只要求路径存在 (不存在就建)。
[[ -d "$DATA_DIR" ]] || { info "创建数据目录: $DATA_DIR"; mkdir -p "$DATA_DIR"; }

# 账号库落这个目录 (落盘 0600)。serve 以 uid 10001 运行, 宿主机卷默认属主是
# root —— 必须 chown, 否则首次注册写不进 /state。
CENTER_STATE_DIR="${CENTER_STATE_DIR:-$ROOT/data_center/state}"
[[ -d "$CENTER_STATE_DIR" ]] || { info "创建状态目录: $CENTER_STATE_DIR"; mkdir -p "$CENTER_STATE_DIR"; }
if docker run --rm -v "$CENTER_STATE_DIR:/s" alpine:3.21 \
     sh -c '[ "$(stat -c %u /s)" = 10001 ]' >/dev/null 2>&1; then
  : # 属主已是 10001
else
  info "调整状态目录属主为 10001 (容器运行用户)"
  docker run --rm -v "$CENTER_STATE_DIR:/s" alpine:3.21 chown -R 10001:10001 /s
fi

# ── 2. 生成 .env.center (只在缺失时; 现有文件不覆盖) ──────
ENV_FILE="$HERE/.env.center"
if [[ ! -f "$ENV_FILE" ]]; then
  TOKEN="$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  cat > "$ENV_FILE" <<EOF
# 中心服务配置 —— 由 deploy.sh 首次生成, 含令牌, .gitignore 已忽略。
CENTER_TOKEN=$TOKEN
CENTER_PORT=${CENTER_PORT:-3020}
CENTER_REALTIME_URL=${CENTER_REALTIME_URL:-http://host.docker.internal:3018}
CENTER_ACCOUNTS=/state/accounts.json
CENTER_TRACKER_URL=
CENTER_TRACKER_TOKEN=
CENTER_MESH_IP=10.144.0.2
# 扶摇 (财务/榜单/竞价/概念行业/交易日历)。留空则 ingest 跳过这些任务, 行情类不受影响。
CENTER_FUYAO_KEY=
EOF
  chmod 600 "$ENV_FILE"
  info "已生成 .env.center (含随机令牌)"
else
  info "复用已有 .env.center"
fi

# .env.center 含令牌, 不能进 Git
if ! grep -qxF 'data_center/.env.center' "$ROOT/.gitignore" 2>/dev/null; then
  echo "data_center/.env.center" >> "$ROOT/.gitignore"
  info "已把 .env.center 加进 .gitignore"
fi

export DATA_DIR
export CENTER_STATE_DIR
export CENTER_ACCOUNTS="$(grep -E '^CENTER_ACCOUNTS=' "$ENV_FILE" | cut -d= -f2-)"
export CENTER_TRACKER_URL="$(grep -E '^CENTER_TRACKER_URL=' "$ENV_FILE" | cut -d= -f2-)"
export CENTER_TRACKER_TOKEN="$(grep -E '^CENTER_TRACKER_TOKEN=' "$ENV_FILE" | cut -d= -f2-)"
export CENTER_MESH_IP="$(grep -E '^CENTER_MESH_IP=' "$ENV_FILE" | cut -d= -f2-)"
export CENTER_PORT="$(grep -E '^CENTER_PORT=' "$ENV_FILE" | cut -d= -f2-)"
export CENTER_REALTIME_URL="$(grep -E '^CENTER_REALTIME_URL=' "$ENV_FILE" | cut -d= -f2-)"
export CENTER_FUYAO_KEY="$(grep -E '^CENTER_FUYAO_KEY=' "$ENV_FILE" | cut -d= -f2-)"
TOKEN="$(grep -E '^CENTER_TOKEN=' "$ENV_FILE" | cut -d= -f2-)"

# ── 3. 执行 ─────────────────────────────────────────────
case "${1:-deploy}" in
  deploy)
    # 本机/服务器只有 8 核 7.7G 且 swap 常满, docker build 会与常驻服务抢内存
    # 触发 OOM。镜像一律本机构建 → docker save | gzip → 传输 → docker load。
    [[ "${ALLOW_BUILD:-0}" == "1" ]] || die "拒绝在本机构建镜像 (会 OOM)。用 './deploy.sh up'; 真要构建就 ALLOW_BUILD=1 ./deploy.sh deploy"
    info "构建镜像..."
    "${COMPOSE[@]}" build
    info "启动容器..."
    "${COMPOSE[@]}" up -d
    ;;
  up)
    "${COMPOSE[@]}" up -d
    ;;
  down)
    "${COMPOSE[@]}" down
    exit 0
    ;;
  logs)
    "${COMPOSE[@]}" logs -f
    exit 0
    ;;
  status)
    "${COMPOSE[@]}" ps
    exit 0
    ;;
  *)
    die "未知子命令: $1 (可选 deploy|up|down|logs|status)"
    ;;
esac

# ── 4. 探活 ─────────────────────────────────────────────
# /healthz 在快照还没建好时也返回 ok:true (daily_rows=0)。实测冷启动全量解码
# 要 20~25s, 这时端口已监听、探活已通过, 但 /v1/daily 全返回 [] —— 必须等到
# 快照真的装进去 (builds>0) 才算就绪。
PORT="${CENTER_PORT:-3020}"

# 空 data/ → ingest 正在首次回补, serve 的 builds 要等取数落盘后才有值。
if ! compgen -G "$DATA_DIR/kline_daily/date=*/part.parquet" > /dev/null; then
  echo
  info "数据目录为空 —— ingest 正在首次回补 (维表→除权→日K→分钟, 约 5~10 分钟)。"
  info "回补完成后 serve 会自动装载快照; 用 './deploy.sh status' / './deploy.sh logs' 看进度。"
  echo
  echo "控制台: http://<中心内网IP>:$PORT/console  (输入管理令牌)"
  echo "  管理令牌: $TOKEN"
  echo
  echo "客户端 .env 配置 (回补完成后即可用):"
  echo "  CENTER_URL=http://<中心内网IP>:$PORT"
  echo "  首次登录用数据中心账号注册/登录, 自动取得数据凭证"
  echo
  exit 0
fi

info "等待内存快照装好 (上限 180s, 冷启动全量解码实测 20~25s)..."
for _ in $(seq 1 180); do
  body="$(curl -sf --max-time 2 "http://127.0.0.1:$PORT/healthz" 2>/dev/null || true)"
  case "$body" in
    *'"builds":0'*) ;;                       # 还在解码
    *'"builds":'*)                           # 装好了
      echo
      info "中心已就绪: http://<本机内网IP>:$PORT"
      info "快照: $body"
      echo
      echo "控制台: http://<中心内网IP>:$PORT/console  (输入管理令牌)"
      echo "  管理令牌: $TOKEN"
      echo
      echo "客户端 .env 配置:"
      echo "  CENTER_URL=http://<中心内网IP>:$PORT"
      echo "  首次登录用数据中心账号注册/登录, 自动取得数据凭证"
      echo
      echo "配好后到「设置 → 数据源」把 daily/adj_factor/realtime/minute/depth5"
      echo "切到「团队数据服务」。"
      exit 0
      ;;
  esac
  sleep 1
done
die "180s 内快照未装好 —— 看: $0 logs"