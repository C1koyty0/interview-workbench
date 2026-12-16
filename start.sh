#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="$ROOT_DIR/.venv/bin/python"
VITE="$ROOT_DIR/frontend/node_modules/vite/bin/vite.js"

if [[ ! -x "$PYTHON" ]]; then
  echo "缺少 Python 虚拟环境；请先按 README 安装依赖。" >&2
  exit 1
fi
if [[ ! -f "$VITE" ]] || ! command -v node >/dev/null 2>&1; then
  echo "缺少前端依赖或 Node.js；请先在 frontend 目录运行 npm install。" >&2
  exit 1
fi

FRONTEND_LOG="$(mktemp "${TMPDIR:-/tmp}/interview-workbench-vite.XXXXXX")"
BACKEND_PID=""
FRONTEND_PID=""

cleanup() {
  trap - EXIT INT TERM
  for pid in "$FRONTEND_PID" "$BACKEND_PID"; do
    if [[ -n "$pid" ]]; then
      kill "$pid" 2>/dev/null || true
      wait "$pid" 2>/dev/null || true
    fi
  done
  rm -f "$FRONTEND_LOG"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

cd "$ROOT_DIR"
PHOENIX_ENABLED="$("$PYTHON" -c 'from backend.config import settings; print(str(settings.phoenix_enabled).lower())')"
if [[ "$PHOENIX_ENABLED" == "true" ]]; then
  if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
    echo "正在启动 Phoenix（首次运行需要下载镜像）…"
    if docker compose -f "$ROOT_DIR/deploy/compose.phoenix.yml" up -d --wait --wait-timeout 90 phoenix; then
      # Check the Compose instance even when application settings point elsewhere.
      if INTERVIEW_WORKBENCH_PHOENIX_REGISTRY_URL=http://127.0.0.1:6006 \
         INTERVIEW_WORKBENCH_PHOENIX_REGISTRY_KEY="" \
         "$PYTHON" -m backend.prompts.registry check; then
        echo "Phoenix 提示词校验通过，跳过初始化。"
      elif [[ $? -ne 3 ]]; then
        echo "Phoenix 提示词校验失败，请检查服务连接与 production 契约。" >&2
        exit 1
      elif ! docker compose -f "$ROOT_DIR/deploy/compose.phoenix.yml" run --build --rm --no-deps prompt-init; then
        echo "提示词初始化或校验失败；请检查模型配置与 Phoenix 发布标签。" >&2
        exit 1
      fi
      echo "Phoenix：http://localhost:6006（项目 interview-workbench）"
    else
      echo "Phoenix 启动失败，请检查 Docker 与 .env 配置。" >&2
      exit 1
    fi
  else
    echo "Docker 未运行或不可用，请先启动 Docker，或显式关闭 Phoenix 启动步骤。" >&2
    exit 1
  fi
fi
"$PYTHON" -m uvicorn backend.api:app --host 127.0.0.1 --port 8000 &
BACKEND_PID=$!
(cd "$ROOT_DIR/frontend" && exec node "$VITE" --host 127.0.0.1 --port 5173 --strictPort) >"$FRONTEND_LOG" 2>&1 &
FRONTEND_PID=$!

echo "前端：http://localhost:5173"
echo "后端：http://localhost:8000（日志如下；按 Ctrl+C 退出应用；Phoenix 容器保留运行）"

while true; do
  if ! kill -0 "$BACKEND_PID" 2>/dev/null; then
    wait "$BACKEND_PID" || true
    echo "后端进程已退出。" >&2
    exit 1
  fi
  if ! kill -0 "$FRONTEND_PID" 2>/dev/null; then
    wait "$FRONTEND_PID" || true
    echo "前端进程已退出，日志：" >&2
    cat "$FRONTEND_LOG" >&2
    exit 1
  fi
  sleep 1
done
