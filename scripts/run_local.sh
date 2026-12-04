#!/usr/bin/env bash
# 在没有 Docker 的机器上，用本机 Python 直接启动“样例交换机 + FastAPI 网页”，
# 与 docker-compose.yml 跑的是同一份代码、同一套环境变量（仅端口改为本地高端口）。
#
# 依赖：python3 可 import fastapi/uvicorn/pysnmp（本机已 pip install --user）。
# 用法：scripts/run_local.sh            启动
#       scripts/stop_local.sh           停止
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME="$ROOT/.runtime-data"
LOGS="$RUNTIME/logs"
mkdir -p "$LOGS"

PY="${PYTHON:-python3}"

# 若已在运行，先停掉旧进程
if [[ -f "$RUNTIME/agent.pid" ]]; then
  kill "$(cat "$RUNTIME/agent.pid")" 2>/dev/null || true
fi
if [[ -f "$RUNTIME/web.pid" ]]; then
  kill "$(cat "$RUNTIME/web.pid")" 2>/dev/null || true
fi
sleep 0.5

echo "[run-local] 启动样例 SNMP 代理  udp/127.0.0.1:1161  control http://127.0.0.1:19090"
SNMP_PORT=1161 CONTROL_PORT=19090 AGENT_MAX_RESPONSE_BYTES=1400 \
  nohup "$PY" "$ROOT/snmp-agent/sample_switch.py" \
  > "$LOGS/agent.log" 2>&1 &
echo $! > "$RUNTIME/agent.pid"

echo "[run-local] 启动 FastAPI 网页  http://127.0.0.1:8000"
cd "$ROOT/app"
AGENT_HOST=127.0.0.1 AGENT_SNMP_PORT=1161 \
AGENT_CONTROL_URL=http://127.0.0.1:19090 \
DATA_DIR="$RUNTIME" SNMP_COMMUNITY=public SNMP_TIMEOUT="${SNMP_TIMEOUT:-1.5}" SNMP_INITIAL_REPS=10 \
WEB_PORT=8000 \
  nohup "$PY" -m uvicorn main:app --host 127.0.0.1 --port 8000 \
  > "$LOGS/web.log" 2>&1 &
echo $! > "$RUNTIME/web.pid"

echo "[run-local] 等待服务就绪…"
for i in $(seq 1 40); do
  if curl -fsS -m 2 http://127.0.0.1:8000/api/health >/dev/null 2>&1 \
     && curl -fsS -m 2 http://127.0.0.1:19090/healthz >/dev/null 2>&1; then
    echo "[run-local] 就绪："
    echo "  盘点页      http://127.0.0.1:8000/"
    echo "  代理状态    http://127.0.0.1:19090/control/state"
    echo "  日志        $LOGS/agent.log , $LOGS/web.log"
    echo "  核验脚本1  python3 tests/verify_scenarios.py        # 盘点四场景 28 断言"
    echo "  核验脚本2  python3 tests/verify_cutover.py          # 割接核验 63 断言"
    exit 0
  fi
  sleep 0.5
done

echo "[run-local] 服务未能在 20s 内就绪，最近日志："
tail -n 30 "$LOGS/agent.log" || true
tail -n 30 "$LOGS/web.log" || true
exit 1
