FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    TZ=Asia/Shanghai \
    XIANYU_BROWSER_ARGS="--no-sandbox --disable-gpu"

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends xvfb xauth ca-certificates tzdata libatomic1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && python -m playwright install --with-deps chromium

COPY . .

EXPOSE 8787
VOLUME ["/app/data"]

# 有头 Chromium 在 Linux 服务器上需要一个虚拟显示（Xvfb）；
# 闲鱼对无头浏览器更敏感，所以用 xvfb-run + headless=False。
# Render 会注入 PORT；本地 Docker 没设时用 8787。
CMD ["sh", "-c", "if [ \"${XIANYU_HEADLESS:-0}\" = \"1\" ]; then exec python app.py --host 0.0.0.0 --port ${PORT:-8787} --no-open; else exec xvfb-run -a -s '-screen 0 1440x1000x24' python app.py --host 0.0.0.0 --port ${PORT:-8787} --no-open; fi"]
