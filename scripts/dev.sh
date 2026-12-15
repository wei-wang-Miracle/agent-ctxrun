#!/usr/bin/env bash
# ==============================================================================
# 脚本职责：agent-ctxrun 本地一键启动、重启、停止与状态检查脚本
# 设计要点：
#   1. 支持 real（真实 Worker + PostgreSQL + MinIO + Gateway + Web）与 mock（Gateway Mock + Web）双模式；
#   2. 重启/启动前自动识别并清理“同类残留进程”（包括其他终端或别的 AI Agent 启动、未登记在本脚本 PID 文件中的本仓库服务），
#      同时严格按进程工作目录（CWD）与命令行特征过滤，绝不误杀本机其他无关项目（如 5173/8000 上的其他服务）；
#   3. 全程不回显 .env、API Key、Cookie Secret 或数据库密码。
# ==============================================================================

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_DIR="$ROOT_DIR/.run"
WORKER_DIR="$ROOT_DIR/services/agent-worker"
CAPABILITY_HUB_DIR="$ROOT_DIR/services/capability-hub"
GATEWAY_DIR="$ROOT_DIR/apps/gateway"
WEB_DIR="$ROOT_DIR/apps/web"

WORKER_PORT="${WORKER_PORT:-8101}"
CAPABILITY_HUB_PORT="${CAPABILITY_HUB_PORT:-${SKILL_HUB_PORT:-8012}}"
GATEWAY_PORT="${GATEWAY_PORT:-8100}"
WEB_PORT="${WEB_PORT:-5178}"
MODE="${MODE:-auto}"

ACTION="start"

usage() {
  cat <<'EOF'
用法: ./scripts/dev.sh [start|restart|stop|status|logs] [选项]

命令:
  start              一键启动服务；若发现同类残留进程（含别的 Agent 启动的），先终止再启动（默认）
  restart            强制终止本仓库既有服务进程并重新启动
  stop               停止本仓库正在运行的 Worker / Gateway / Web 进程
  status             查看三端进程、监听端口及 Docker 依赖容器状态
  logs [服务名]      查看日志（可选: worker | capability-hub | gateway | web；兼容 skill-hub 别名）

选项:
  --mode <real|mock> 指定网关运行模式（auto: 若存在 worker.yaml 与 .env 则用 real，否则用 mock）
  --worker-port <端口>          指定 Agent Worker 监听端口（默认 8101）
  --capability-hub-port <端口>  指定 Capability Hub 监听端口（默认 8012；兼容 --skill-hub-port）
  --gateway-port <端口>         指定 Gateway 监听端口（默认 8100）
  --web-port <端口>             指定 Web Vite 监听端口（默认 5178）
  -h, --help         显示帮助信息
EOF
}

# 第一步：解析命令行动作与参数
if [[ $# -gt 0 && "${1:-}" != -* ]]; then
  ACTION="$1"
  shift
fi

LOG_TARGET="all"
if [[ "$ACTION" == "logs" && $# -gt 0 && "${1:-}" != -* ]]; then
  LOG_TARGET="$1"
  shift
fi

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode)
      MODE="${2:-}"
      shift 2
      ;;
    --worker-port)
      WORKER_PORT="${2:-}"
      shift 2
      ;;
    --capability-hub-port|--skill-hub-port)
      CAPABILITY_HUB_PORT="${2:-}"
      shift 2
      ;;
    --gateway-port)
      GATEWAY_PORT="${2:-}"
      shift 2
      ;;
    --web-port)
      WEB_PORT="${2:-}"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "未知参数: $1" >&2
      usage
      exit 2
      ;;
  esac
done

if [[ "$MODE" == "auto" ]]; then
  if [[ -f "$WORKER_DIR/worker.yaml" && -f "$WORKER_DIR/.env" ]]; then
    MODE="real"
  else
    MODE="mock"
  fi
fi

if [[ "$MODE" != "real" && "$MODE" != "mock" ]]; then
  echo "不支持的 --mode: $MODE（仅支持 real 或 mock）" >&2
  exit 2
fi

mkdir -p "$RUN_DIR"

# 收集当前脚本自身及其祖先进程 PID，防止清理时误杀调用链自身
collect_ancestor_pids() {
  local pid="$$"
  local ancestors=""
  while [[ -n "$pid" && "$pid" != "0" && "$pid" != "1" ]]; do
    ancestors="$ancestors $pid"
    pid="$(ps -p "$pid" -o ppid= 2>/dev/null | tr -d ' ' || true)"
  done
  echo "$ancestors"
}

is_ancestor_pid() {
  local target="$1"
  local ancestors="$2"
  [[ " $ancestors " == *" $target "* ]]
}

# 获取指定 PID 的当前工作目录（macOS/Linux 兼容）
get_pid_cwd() {
  local pid="$1"
  if command -v lsof >/dev/null 2>&1; then
    lsof -a -d cwd -Fn -p "$pid" 2>/dev/null | sed -n 's/^n//p' | head -n 1 || true
  elif [[ -d "/proc/$pid/cwd" ]]; then
    readlink -f "/proc/$pid/cwd" 2>/dev/null || true
  fi
}

# 判断某进程是否属于本仓库的 Worker / Gateway / Web 服务进程
is_repo_service_pid() {
  local pid="$1"
  local cmd cwd
  cmd="$(ps -p "$pid" -o command= 2>/dev/null || true)"
  [[ -z "$cmd" ]] && return 1

  # 仅匹配本项目的服务进程特征，避免误杀在仓库目录下运行的其他无关工具
  if [[ "$cmd" != *"uvicorn"* && "$cmd" != *"ctxrun-gateway"* && "$cmd" != *"ctxrun-capability-hub"* && "$cmd" != *"ctxrun-skill-hub"* && "$cmd" != *"agent-worker"* && "$cmd" != *"capability_hub.bootstrap"* && "$cmd" != *"skill_hub.bootstrap"* && "$cmd" != *"bootstrap.cli"* && "$cmd" != *"bootstrap.gateway"* && "$cmd" != *"bootstrap.composition"* && "$cmd" != *"vite"* ]]; then
    return 1
  fi

  if [[ "$cmd" == *"$ROOT_DIR/"* || "$cmd" == *"ctxrun-gateway"* || "$cmd" == *"ctxrun-capability-hub"* || "$cmd" == *"ctxrun-skill-hub"* ]]; then
    return 0
  fi

  cwd="$(get_pid_cwd "$pid")"
  if [[ -n "$cwd" && ( "$cwd" == "$ROOT_DIR" || "$cwd" == "$ROOT_DIR/"* ) ]]; then
    return 0
  fi

  return 1
}

# 收集所有仍在运行的本仓库同类服务 PID（覆盖 PID 文件 + 别的 Agent 启动的游离进程）
find_existing_service_pids() {
  local ancestors pid port
  local raw_pids=()
  local unique_pids=()
  ancestors="$(collect_ancestor_pids)"

  # 1. 来自 .run/*.pid 的记录（含遗留 skill-hub.pid）
  for pid_file in "$RUN_DIR"/worker.pid "$RUN_DIR"/capability-hub.pid "$RUN_DIR"/skill-hub.pid "$RUN_DIR"/gateway.pid "$RUN_DIR"/web.pid; do
    if [[ -f "$pid_file" ]]; then
      pid="$(tr -d ' \n\r' < "$pid_file" || true)"
      if [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null; then
        raw_pids+=("$pid")
      fi
    fi
  done

  # 2. 按命令行扫描本仓库服务进程（捕获未记录 PID 文件的同类进程）
  while IFS= read -r pid; do
    [[ "$pid" =~ ^[0-9]+$ ]] || continue
    is_ancestor_pid "$pid" "$ancestors" && continue
    if is_repo_service_pid "$pid"; then
      raw_pids+=("$pid")
    fi
  done < <(ps -ax -o pid= -o command= | awk '/uvicorn|ctxrun-gateway|ctxrun-capability-hub|ctxrun-skill-hub|agent-worker|capability_hub\.bootstrap|skill_hub\.bootstrap|bootstrap\.(cli|gateway|composition)|vite/ {print $1}')

  # 3. 检查目标端口监听者；若属于本仓库则纳入清理，若属于外部项目则明确拦截报警
  for port in "$WORKER_PORT" "$CAPABILITY_HUB_PORT" "$GATEWAY_PORT" "$WEB_PORT"; do
    while IFS= read -r pid; do
      [[ "$pid" =~ ^[0-9]+$ ]] || continue
      is_ancestor_pid "$pid" "$ancestors" && continue
      if is_repo_service_pid "$pid"; then
        raw_pids+=("$pid")
      else
        local cmd
        cmd="$(ps -p "$pid" -o command= 2>/dev/null || echo 'unknown')"
        echo "[警告] 端口 $port 被非本仓库进程占用（PID=$pid: $cmd）" >&2
      fi
    done < <(lsof -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null || true)
  done

  # 去重并保持稳定顺序
  for pid in "${raw_pids[@]:-}"; do
    [[ -z "$pid" ]] && continue
    local seen=0 existing
    for existing in "${unique_pids[@]:-}"; do
      if [[ "$existing" == "$pid" ]]; then
        seen=1
        break
      fi
    done
    if [[ "$seen" -eq 0 ]]; then
      unique_pids+=("$pid")
    fi
  done

  if [[ ${#unique_pids[@]} -gt 0 ]]; then
    printf '%s\n' "${unique_pids[@]}"
  fi
}

# 安全终止已知的本仓库服务进程：先 SIGTERM 优雅退出，超时再 SIGKILL
stop_services() {
  local pids=()
  local pid
  while IFS= read -r pid; do
    [[ -n "$pid" ]] && pids+=("$pid")
  done < <(find_existing_service_pids)

  if [[ ${#pids[@]} -eq 0 ]]; then
    echo "[停止] 未发现运行中的本仓库服务进程。"
  else
    echo "[停止] 发现既有同类进程: ${pids[*]}，正在优雅终止..."
    for pid in "${pids[@]}"; do
      kill -TERM "$pid" 2>/dev/null || true
    done

    local i remaining
    for i in $(seq 1 25); do
      remaining=0
      for pid in "${pids[@]}"; do
        if kill -0 "$pid" 2>/dev/null; then
          remaining=1
          break
        fi
      done
      [[ "$remaining" -eq 0 ]] && break
      sleep 0.2
    done

    for pid in "${pids[@]}"; do
      if kill -0 "$pid" 2>/dev/null; then
        echo "[停止] 进程 $pid 未在宽限期内退出，执行强制清理 (SIGKILL)..."
        kill -KILL "$pid" 2>/dev/null || true
      fi
    done
  fi

  rm -f "$RUN_DIR/worker.pid" "$RUN_DIR/capability-hub.pid" "$RUN_DIR/skill-hub.pid" "$RUN_DIR/gateway.pid" "$RUN_DIR/web.pid"
}

# 确认目标端口在启动前空闲（若仍被外部非本仓库进程占用则报错退出）
assert_port_free() {
  local port="$1"
  local label="$2"
  local pid
  pid="$(lsof -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null | head -n 1 || true)"
  if [[ -n "$pid" ]]; then
    local cmd
    cmd="$(ps -p "$pid" -o command= 2>/dev/null || echo 'unknown')"
    echo "[错误] $label 所需端口 $port 仍被占用（PID=$pid: $cmd）。可通过 --${label}-port 指定其他端口。" >&2
    exit 1
  fi
}

# 轮询本地 HTTP 健康端点
wait_for_http() {
  local url="$1"
  local name="$2"
  local pid="$3"
  local log_file="$4"
  local i
  for i in $(seq 1 60); do
    if ! kill -0 "$pid" 2>/dev/null; then
      echo "[错误] $name 进程提前退出，最近日志如下：" >&2
      tail -n 30 "$log_file" >&2 || true
      exit 1
    fi
    if curl -fsS --noproxy 127.0.0.1,localhost "$url" >/dev/null 2>&1; then
      return 0
    fi
    sleep 0.25
  done
  echo "[错误] 等待 $name 就绪超时（$url），最近日志如下：" >&2
  tail -n 30 "$log_file" >&2 || true
  exit 1
}

# 检查并拉起本地 Docker PostgreSQL / MinIO（仅在 real 模式下需要）
ensure_docker_infra() {
  if ! command -v docker >/dev/null 2>&1; then
    echo "[错误] 未找到 docker 命令，无法校验 PostgreSQL/MinIO 容器。" >&2
    exit 1
  fi

  # 确保 PostgreSQL 容器可用
  if ! docker ps --format '{{.Names}}' | grep -qx 'agent-worker-postgres'; then
    if docker ps -a --format '{{.Names}}' | grep -qx 'agent-worker-postgres'; then
      echo "[依赖] 正在启动已有容器 agent-worker-postgres..."
      docker start agent-worker-postgres >/dev/null
    else
      echo "[依赖] 正在创建容器 agent-worker-postgres..."
      docker run -d --name agent-worker-postgres \
        -e POSTGRES_USER=ctxrun -e POSTGRES_PASSWORD=123456 -e POSTGRES_DB=agent_worker \
        -p 127.0.0.1:5432:5432 postgres:17-alpine >/dev/null
    fi
  fi

  local i
  for i in $(seq 1 30); do
    if docker exec agent-worker-postgres pg_isready -h 127.0.0.1 -U ctxrun -d agent_worker >/dev/null 2>&1; then
      break
    fi
    sleep 0.5
  done
  docker exec agent-worker-postgres psql -U ctxrun -d agent_worker -tc "SELECT 1 FROM pg_database WHERE datname = 'agent_gateway'" | grep -q 1 \
    || docker exec agent-worker-postgres psql -U ctxrun -d agent_worker -c "CREATE DATABASE agent_gateway;" >/dev/null
  docker exec agent-worker-postgres psql -U ctxrun -d agent_worker -tc "SELECT 1 FROM pg_database WHERE datname = 'ctxrun'" | grep -q 1 \
    || docker exec agent-worker-postgres psql -U ctxrun -d agent_worker -c "CREATE DATABASE ctxrun;" >/dev/null

  # 若 worker.yaml 启用了 files 段，确保 MinIO 容器与默认 bucket 就绪
  if grep -Eq '^[[:space:]]*files:[[:space:]]*$' "$WORKER_DIR/worker.yaml"; then
    if ! docker ps --format '{{.Names}}' | grep -qx 'agent-worker-minio'; then
      if docker ps -a --format '{{.Names}}' | grep -qx 'agent-worker-minio'; then
        echo "[依赖] 正在启动已有容器 agent-worker-minio..."
        docker start agent-worker-minio >/dev/null
      else
        echo "[依赖] 正在创建容器 agent-worker-minio..."
        docker run -d --name agent-worker-minio \
          -e MINIO_ROOT_USER=minioadmin -e MINIO_ROOT_PASSWORD=minioadmin \
          -p 127.0.0.1:9000:9000 bitnamilegacy/minio:2025.4.22-debian-12-r0 >/dev/null
      fi
      sleep 2
    fi
  fi
}

start_services() {
  # 无论 start 还是 restart，先清理所有既有同类进程，避免端口冲突或旧版本残留
  stop_services

  assert_port_free "$GATEWAY_PORT" "gateway"
  assert_port_free "$WEB_PORT" "web"
  local resolved_capability_hub_token=""
  if [[ "$MODE" == "real" ]]; then
    assert_port_free "$WORKER_PORT" "worker"
    if [[ ! -f "$WORKER_DIR/worker.yaml" || ! -f "$WORKER_DIR/.env" ]]; then
      echo "[错误] real 模式缺少 $WORKER_DIR/worker.yaml 或 .env，请先配置或改用 --mode mock。" >&2
      exit 1
    fi
    ensure_docker_infra

    echo "[启动] 正在启动 Agent Worker (127.0.0.1:$WORKER_PORT)..."
    (
      cd "$WORKER_DIR"
      set -a
      # shellcheck disable=SC1091
      source "$WORKER_DIR/.env"
      set +a
      PYTHONPATH=src nohup "$WORKER_DIR/.venv/bin/python" -c "
import uvicorn
from bootstrap.composition import create_application
from bootstrap.config import load_config
uvicorn.run(create_application(load_config('worker.yaml')), host='127.0.0.1', port=$WORKER_PORT, log_level='info')
" >"$RUN_DIR/worker.log" 2>&1 &
      echo $! >"$RUN_DIR/worker.pid"
    )
    wait_for_http "http://127.0.0.1:$WORKER_PORT/openapi.json" "Agent Worker" "$(cat "$RUN_DIR/worker.pid")" "$RUN_DIR/worker.log"
    echo "[就绪] Agent Worker 已启动 (PID=$(cat "$RUN_DIR/worker.pid"))"

    if [[ -d "$CAPABILITY_HUB_DIR/.venv" ]]; then
      assert_port_free "$CAPABILITY_HUB_PORT" "capability-hub"
      local capability_hub_token_file="$RUN_DIR/capability-hub.token"
      if [[ ! -s "$capability_hub_token_file" ]]; then
        openssl rand -hex 32 >"$capability_hub_token_file"
        chmod 600 "$capability_hub_token_file"
      fi
      resolved_capability_hub_token="$(cat "$capability_hub_token_file")"
      if [[ -f "$CAPABILITY_HUB_DIR/.env" ]]; then
        resolved_capability_hub_token="$(
          set -a
          # shellcheck disable=SC1091
          source "$CAPABILITY_HUB_DIR/.env"
          set +a
          printf '%s' "${CAPABILITY_HUB_TOKEN:-${SKILL_HUB_TOKEN:-$resolved_capability_hub_token}}"
        )"
      fi
      echo "[启动] 正在启动 Capability Hub (127.0.0.1:$CAPABILITY_HUB_PORT)..."
      (
        cd "$CAPABILITY_HUB_DIR"
        set -a
        if [[ -f "$CAPABILITY_HUB_DIR/.env" ]]; then
          # shellcheck disable=SC1091
          source "$CAPABILITY_HUB_DIR/.env"
        fi
        set +a
        export CAPABILITY_HUB_HOST="127.0.0.1"
        export CAPABILITY_HUB_PORT="$CAPABILITY_HUB_PORT"
        export CAPABILITY_HUB_TOKEN="${CAPABILITY_HUB_TOKEN:-${SKILL_HUB_TOKEN:-$resolved_capability_hub_token}}"
        export CAPABILITY_HUB_DATABASE_DSN="${CAPABILITY_HUB_DATABASE_DSN:-${SKILL_HUB_DATABASE_DSN:-postgresql+psycopg://ctxrun:123456@127.0.0.1:5432/ctxrun}}"
        export CAPABILITY_HUB_MINIO_ENDPOINT="${CAPABILITY_HUB_MINIO_ENDPOINT:-${SKILL_HUB_MINIO_ENDPOINT:-127.0.0.1:9000}}"
        export CAPABILITY_HUB_MINIO_BUCKET="${CAPABILITY_HUB_MINIO_BUCKET:-${SKILL_HUB_MINIO_BUCKET:-agent-worker}}"
        export CAPABILITY_HUB_MINIO_PREFIX="${CAPABILITY_HUB_MINIO_PREFIX:-${SKILL_HUB_MINIO_PREFIX:-capability-hub/}}"
        export CAPABILITY_HUB_MINIO_ACCESS_KEY="${CAPABILITY_HUB_MINIO_ACCESS_KEY:-${SKILL_HUB_MINIO_ACCESS_KEY:-minioadmin}}"
        export CAPABILITY_HUB_MINIO_SECRET_KEY="${CAPABILITY_HUB_MINIO_SECRET_KEY:-${SKILL_HUB_MINIO_SECRET_KEY:-minioadmin}}"
        export CAPABILITY_HUB_MINIO_SECURE="${CAPABILITY_HUB_MINIO_SECURE:-${SKILL_HUB_MINIO_SECURE:-false}}"
        PYTHONPATH=src nohup "$CAPABILITY_HUB_DIR/.venv/bin/python" -m capability_hub.bootstrap.cli --config "$CAPABILITY_HUB_DIR/config/capability-hub.example.yaml" >"$RUN_DIR/capability-hub.log" 2>&1 &
        echo $! >"$RUN_DIR/capability-hub.pid"
      )
      wait_for_http "http://127.0.0.1:$CAPABILITY_HUB_PORT/health" "Capability Hub" "$(cat "$RUN_DIR/capability-hub.pid")" "$RUN_DIR/capability-hub.log"
      echo "[就绪] Capability Hub 已启动 (PID=$(cat "$RUN_DIR/capability-hub.pid"))"
    fi
  fi

  # 准备 Gateway 运行时非敏感配置与 Cookie 签名密钥
  local cookie_secret_file="$RUN_DIR/gateway.cookie_secret"
  if [[ ! -s "$cookie_secret_file" ]]; then
    openssl rand -hex 32 >"$cookie_secret_file"
    chmod 600 "$cookie_secret_file"
  fi

  local gateway_cfg="$RUN_DIR/gateway.runtime.yaml"
  cat >"$gateway_cfg" <<EOF
version: 1
host: 127.0.0.1
port: $GATEWAY_PORT
cookie_secret_env: GATEWAY_COOKIE_SECRET
cookie_secure: false
database:
  dsn_env: GATEWAY_DATABASE_DSN
worker:
  mode: $MODE
  base_url: http://127.0.0.1:$WORKER_PORT
EOF

  echo "[启动] 正在启动 Gateway (mode=$MODE, 127.0.0.1:$GATEWAY_PORT)..."
  (
    cd "$GATEWAY_DIR"
    export GATEWAY_COOKIE_SECRET="${GATEWAY_COOKIE_SECRET:-$(cat "$cookie_secret_file")}"
    if [[ -n "$resolved_capability_hub_token" ]]; then
      export CAPABILITY_HUB_URL="http://127.0.0.1:$CAPABILITY_HUB_PORT"
      export CAPABILITY_HUB_TOKEN="$resolved_capability_hub_token"
    fi
    if [[ "$MODE" == "real" ]]; then
      export GATEWAY_DATABASE_DSN="${GATEWAY_DATABASE_DSN:-postgresql+psycopg://ctxrun:123456@127.0.0.1:5432/agent_gateway}"
    else
      export GATEWAY_DATABASE_DSN="${GATEWAY_DATABASE_DSN:-sqlite:///$RUN_DIR/gateway.mock.db}"
    fi
    PYTHONPATH=src nohup "$GATEWAY_DIR/.venv/bin/python" -m bootstrap.gateway --config "$gateway_cfg" >"$RUN_DIR/gateway.log" 2>&1 &
    echo $! >"$RUN_DIR/gateway.pid"
  )
  wait_for_http "http://127.0.0.1:$GATEWAY_PORT/api/system/status" "Gateway" "$(cat "$RUN_DIR/gateway.pid")" "$RUN_DIR/gateway.log"
  echo "[就绪] Gateway 已启动 (PID=$(cat "$RUN_DIR/gateway.pid"))"

  echo "[启动] 正在启动 Web 工作台 (127.0.0.1:$WEB_PORT)..."
  (
    cd "$WEB_DIR"
    nohup npm run dev -- --host 127.0.0.1 --port "$WEB_PORT" --strictPort >"$RUN_DIR/web.log" 2>&1 &
    echo $! >"$RUN_DIR/web.pid"
  )
  wait_for_http "http://127.0.0.1:$WEB_PORT/" "Web" "$(cat "$RUN_DIR/web.pid")" "$RUN_DIR/web.log"
  echo "[就绪] Web 工作台已启动 (PID=$(cat "$RUN_DIR/web.pid"))"

  echo ""
  echo "=========================================="
  echo " agent-ctxrun 启动完成 (模式: $MODE)"
  echo " Web 入口:     http://127.0.0.1:$WEB_PORT/"
  echo " Gateway API:  http://127.0.0.1:$GATEWAY_PORT/api/system/status"
  if [[ "$MODE" == "real" ]]; then
    echo " Worker API:   http://127.0.0.1:$WORKER_PORT/openapi.json"
    if [[ -f "$RUN_DIR/capability-hub.pid" ]]; then
      echo " Capability Hub: http://127.0.0.1:$CAPABILITY_HUB_PORT/health"
    fi
  fi
  echo " 日志目录:     $RUN_DIR/"
  echo "=========================================="
}

show_status() {
  echo "=== 本仓库服务进程状态 ==="
  local pids=()
  local pid
  while IFS= read -r pid; do
    [[ -n "$pid" ]] && pids+=("$pid")
  done < <(find_existing_service_pids)

  if [[ ${#pids[@]} -eq 0 ]]; then
    echo "无运行中的 Worker / Gateway / Web 进程。"
  else
    for pid in "${pids[@]}"; do
      echo "  PID=$pid | $(ps -p "$pid" -o command= 2>/dev/null || true)"
    done
  fi

  echo ""
  echo "=== 端口健康探测 ==="
  for entry in "Worker|$WORKER_PORT|http://127.0.0.1:$WORKER_PORT/openapi.json" \
               "CapabilityHub|$CAPABILITY_HUB_PORT|http://127.0.0.1:$CAPABILITY_HUB_PORT/health" \
               "Gateway|$GATEWAY_PORT|http://127.0.0.1:$GATEWAY_PORT/api/system/status" \
               "Web|$WEB_PORT|http://127.0.0.1:$WEB_PORT/"; do
    IFS='|' read -r name port full_url <<<"$entry"
    if curl -fsS --noproxy 127.0.0.1,localhost "$full_url" >/dev/null 2>&1; then
      echo "  [在线] $name ($full_url)"
    else
      echo "  [离线] $name (port $port)"
    fi
  done

  if command -v docker >/dev/null 2>&1; then
    echo ""
    echo "=== Docker 基础设施容器 ==="
    docker ps -a --filter "name=agent-worker-" --format "  {{.Names}}\t{{.Status}}\t{{.Ports}}"
  fi
}

show_logs() {
  case "$LOG_TARGET" in
    capability-hub|skill-hub)
      tail -n 60 -f "$RUN_DIR/capability-hub.log"
      ;;
    worker|gateway|web)
      tail -n 60 -f "$RUN_DIR/$LOG_TARGET.log"
      ;;
    all)
      tail -n 30 "$RUN_DIR"/*.log 2>/dev/null || echo "暂无日志文件。"
      ;;
    *)
      echo "未知日志目标: $LOG_TARGET（可选 worker / capability-hub / gateway / web；兼容 skill-hub 别名）" >&2
      exit 2
      ;;
  esac
}

case "$ACTION" in
  start|restart)
    start_services
    ;;
  stop)
    stop_services
    ;;
  status)
    show_status
    ;;
  logs)
    show_logs
    ;;
  *)
    echo "未知命令: $ACTION" >&2
    usage
    exit 2
    ;;
esac
