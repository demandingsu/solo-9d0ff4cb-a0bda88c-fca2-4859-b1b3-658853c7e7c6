#!/usr/bin/env bash
# 交付前自测：单元/集成测试 + 启动真实 HTTP 服务 + 冒烟（含并发争用与旧回执）。
# 用法：PYTHON=/path/to/python bash scripts/selftest.sh [PORT]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="${PYTHON:-python3}"
PORT="${1:-${PORT:-8011}}"
DB="/tmp/railway-selftest-$$.db"
SERVER_LOG="/tmp/railway-selftest-server-$$.log"

echo "=========================================================="
echo " 微缩铁路展通行牌系统 · 交付自测"
echo " 项目目录: $ROOT"
echo " Python  : $($PYTHON_BIN --version 2>&1)"
echo " 端口     : $PORT   数据库: $DB"
echo "=========================================================="

cd "$ROOT"

echo
echo "== [1/3] 单元 / 服务 / API / 并发测试 =="
"$PYTHON_BIN" -m unittest discover -s tests -v

echo
echo "== [2/3] 以 python -m app 启动 HTTP 服务（threaded） =="
RAILWAY_DB="$DB" PORT="$PORT" "$PYTHON_BIN" -m app >"$SERVER_LOG" 2>&1 &
SRV_PID=$!

cleanup() {
  kill "$SRV_PID" 2>/dev/null || true
  wait "$SRV_PID" 2>/dev/null || true
  rm -f "$DB" "$DB-wal" "$DB-shm"
}
trap cleanup EXIT

ready=0
for _ in $(seq 1 60); do
  if curl -fsS "http://127.0.0.1:${PORT}/healthz" >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 0.5
done
if [ "$ready" != "1" ]; then
  echo "服务未能就绪，服务器日志如下："
  cat "$SERVER_LOG"
  exit 1
fi
echo "healthz OK"

echo
echo "== [3/3] HTTP 冒烟：两端并发争用 / 对开 / 单线等待 / 旧回执 =="
"$PYTHON_BIN" "$ROOT/scripts/http_smoke.py" "http://127.0.0.1:${PORT}"

echo
echo "=========================================================="
echo " ALL SELFTESTS PASSED"
echo " 服务器日志: $SERVER_LOG"
echo "=========================================================="
