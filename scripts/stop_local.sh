#!/usr/bin/env bash
# 停止 scripts/run_local.sh 启动的本地进程
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME="$ROOT/.runtime-data"

for name in web agent; do
  pidfile="$RUNTIME/$name.pid"
  if [[ -f "$pidfile" ]]; then
    pid="$(cat "$pidfile")"
    if kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null || true
      echo "[stop-local] stopped $name (pid $pid)"
    fi
    rm -f "$pidfile"
  fi
done

# 兜底：按端口清理（uvicorn 可能派生了子进程）
for port in 8000 1161 19090; do
  pids="$(ss -lptn "sport = :$port" 2>/dev/null | grep -oE 'pid=[0-9]+' | cut -d= -f2 | sort -u || true)"
  for p in $pids; do kill "$p" 2>/dev/null || true; done
done
echo "[stop-local] done"
