#!/bin/bash
# 闲鱼上新雷达 · 一键启动
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -x ".venv/bin/python" ]; then
  echo "首次运行：正在创建 Python 环境并安装 Playwright，请稍等…"
  python3 -m venv .venv
  .venv/bin/python -m pip install --quiet --upgrade pip
  .venv/bin/python -m pip install --quiet -r requirements.txt
fi

if [ ! -d "/Applications/Microsoft Edge.app" ] && [ ! -d "/Applications/Google Chrome.app" ]; then
  echo "没有找到 Edge 或 Chrome，尝试下载 Playwright 的 Chromium 浏览器…"
  .venv/bin/python -m playwright install chromium || true
fi

exec .venv/bin/python app.py "$@"
