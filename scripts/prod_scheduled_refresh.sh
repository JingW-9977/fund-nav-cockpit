#!/usr/bin/env bash


set -u
URL="${FC_REFRESH_URL:-http://127.0.0.1:8766/internal/refresh}"
TIMEOUT="${FC_REFRESH_TIMEOUT_SECONDS:-600}"
case "$TIMEOUT" in ''|0*|*[!0-9]*) TIMEOUT=600 ;; esac
tmp=$(mktemp) || exit 1
trap 'rm -f "$tmp"' EXIT
# -k:兼容自签证书拓扑(默认 http 直连时无效但无害);-m:整轮(全部用户串行)上限。
code=$(curl -sk -m "$TIMEOUT" -o "$tmp" -w "%{http_code}" "$URL" 2>/dev/null) || code="000"
# 响应只含汇总计数(见 web/routes/ops_routes.py::internal_refresh),截断防异常大 body 刷屏。
summary=$(head -c 300 "$tmp" | tr -d '\n')
echo "$(date '+%F %T') refresh http=${code} body=${summary:-<empty>}"
[ "$code" = "200" ]
