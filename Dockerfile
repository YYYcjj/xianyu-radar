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

# Chromium 需要虚拟显示；Render 免费版设 XIANYU_HEADLESS=1 以降内存，
# 本地默认有头（headless=False）。
# Render 会注入 PORT；本地 Docker 没设时用 8787。
CMD ["sh", "-c", "xvfb-run -a -s '-screen 0 1440x1000x24' python app.py --host 0.0.0.0 --port ${PORT:-8787} --no-open"]
