#!/bin/bash
# 临时公网入口：本地 app + Tunnelmole 免费 HTTPS 隧道
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -x ".venv/bin/python" ]; then
  echo "还没有 Python 环境，请先运行一次 ./start.sh。"
  exit 1
fi
exec .venv/bin/python public.py "$@"
