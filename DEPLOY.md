# 部署到不依赖 Mac 的服务器

这份文件介绍把网站放到云端的两种方式：**Render 免费版（已部署）** 和自备 Linux 服务器 Docker。家人朋友的手机/电脑从外网打开网址、用成员账号登录即可，**你自己的 Mac 可以关机**。

> 自备服务器需要至少 **2 GB 内存**的 Linux 主机（推荐 Ubuntu 22.04/24.04，2 核 2 GB 起步）和一个可选域名。Render 免费版只有 512MB，所以使用「按需打开、检查完关闭浏览器」的策略，见下文。

## Render 免费版（当前已部署）

当前线上：<https://xianyu-radar.onrender.com>。仓库根目录的 `render.yaml` + `Dockerfile` 就是完整部署配置；把本仓库推到 GitHub 的 `main` 后 Render 会自动部署。

1. Render Dashboard → **New → Blueprint** → 选 `YYYcjj/xianyu-radar`，分支 `main`，蓝图路径留空（默认 `render.yaml`）。也可以直接打开 <https://render.com/deploy?repo=https://github.com/YYYcjj/xianyu-radar>。
2. Blueprint 会让你填写两个 `sync: false` 变量：
   - `XR_BACKUP_REPO`：私有数据快照仓库，形如 `YYYcjj/xianyu-radar-data`。
   - `XR_BACKUP_TOKEN`：有 `repo` 权限的 GitHub token（只填在 Render 控制台，**不要写进仓库**）。
3. 点 **Deploy Blueprint**。首次构建要装 Playwright Chromium，约 2–4 分钟。
4. 新数据库第一次打开会要求创建管理员账号；创建后登录，进入首页点「打开闲鱼登录窗口」，等下方出现二维码后用闲鱼 App 扫码，再点「我已登录，验证一下」。
5. 登录验证成功的 cookies 存到 `data/browser-state.json` 并在下一次备份周期前立即写入私有快照；之后每次检查前会用 cookies 自动重开浏览器。

### 512MB 免费实例的关键设置

- **只用 headless**：`XIANYU_HEADLESS=1`。有头 Chromium 在这台免费实例上会因超过 512MB 被 Render 杀掉；代码中还会把 headless 的 UA 伪装成正常 Chrome，否则闲鱼会返回「非法访问」。
- **按需关闭浏览器**：`XR_RECYCLE_BROWSER=1`。等待扫码最多 150 秒（`XR_LOGIN_WAIT_TTL`），超时会关闭浏览器释放内存；登录成功后或每轮检查完也会关闭，下一次自动检查时再用 cookies 自动打开。因此 UI 会经常显示「云端待命」，不是坏了。
- **持久化**：免费实例没有持久盘；`XR_BACKUP_REPO` / `XR_BACKUP_TOKEN` 没配置的话，重启/重新部署会丢账号、任务和闲鱼登录态。备份由应用每 `XR_BACKUP_INTERVAL`（默认 300 秒）上传一次，登录成功后立即上传。
- **保活**：应用会读取 Render 自动注入的 `RENDER_EXTERNAL_URL`，每 9 分钟请求自己的 `/api/health`，避免免费实例 15 分钟空闲休眠。如果平台重启实例，启动时会从 GitHub 快照恢复。
- `XIANYU_BROWSER_ARGS=--no-sandbox --disable-gpu` 是 Linux 容器的 Chromium 参数；`PORT=10000` 由 `render.yaml` 指定。
- 免费实例为 0.1 CPU / 512MB，首次生成二维码大概要 30–60 秒，之后每次重新打开浏览器也一样慢，请耐心等页面刷新。想更快更稳，可在 Render 把实例升到 2GB 内存的付费档。

## 方式 A：本地 Docker + Cloudflare 临时隧道（没有域名）

1. 准备一台 Ubuntu 服务器（阿里云轻量、腾讯云轻量、VPS 都行），安装 Docker 与 compose 插件：

   ```bash
   # 以 Ubuntu 官方的方式安装 Docker Engine + compose plugin
   curl -fsSL https://get.docker.com | sudo sh
   sudo usermod -aG docker "$USER"
   # 退出并重新 SSH 登录一次，让 docker 组生效
   docker compose version
   ```

2. 把你的 `xianyu-radar` 文件夹上传到服务器（在 Mac 上执行）：

   ```bash
   scp -r /path/to/xianyu-radar user@你的服务器IP:~/xianyu-radar
   ```

3. SSH 到服务器，构建并启动：

   ```bash
   cd ~/xianyu-radar
   docker compose --profile tunnel up -d --build
   ```

   第一次构建会安装 Playwright 的 Chromium 和系统依赖，可能要 3–8 分钟。

4. 拿到临时公网地址：

   ```bash
   docker compose logs tunnel | grep trycloudflare.com
   ```

   打开它，第一次访问会让你创建管理员账号；登录后，在设置里查看邀请码，把地址 + 邀请码发给家人朋友，让他们注册自己的成员账号。

5. 进入看板后按「打开闲鱼登录窗口」。服务器上没有显示器，但网页会显示闲鱼的扫码登录画面（服务端截的登录 iframe 图），用手机闲鱼扫它即可。扫码后点「我已登录，验证一下」。

> 如果 `docker compose logs tunnel` 里出现 `quick tunnel provisioning failed with status 429`，说明 Cloudflare 的临时隧道暂时分配不到地址。可以重试，或直接用方式 B 的「域名 + Caddy」；也可以在服务器上另装 Node.js / Tunnelmole 把 `http://127.0.0.1:8787` 开出去（与本机 `start-public.sh` 同理由，但更推荐域名方案）。

数据保存在 Docker 卷 `radar-data` 里；重建容器不会丢。升级代码时：

```bash
docker compose --profile tunnel up -d --build
```

## 方式 B：有域名 —— 正式一点

1. 在域名服务商把 `radar.example.com` 解析到服务器 IP（Cloudflare 开启代理也可以）。
2. 先按方式 A 的第 1–3 步启动 radar（不启动 tunnel profile）：

   ```bash
   docker compose up -d --build
   ```

   此时应用只在服务器的 `127.0.0.1:8787` 上监听。
3. 用 Caddy 自动申请 HTTPS 证书（Ubuntu 示例）：

   ```bash
   sudo apt install -y caddy
   sudo tee /etc/caddy/Caddyfile >/dev/null <<'EOF'
   radar.example.com {
       reverse_proxy 127.0.0.1:8787
   }
   EOF
   sudo systemctl reload caddy
   ```

   把 `radar.example.com` 换成你的域名。Caddy 会自动申请/续期 Let's Encrypt 证书。
4. 打开 `https://radar.example.com/` 创建管理员，后面的步骤同方式 A。

也可以使用 Cloudflare 的具名 Tunnel（有域名和 Cloudflare 账号时）代替 Caddy。只要最终把 HTTPS 流量转到 `http://127.0.0.1:8787` 即可。

## 服务器上会跑什么

`docker compose` 里有两个服务：

- `radar`：Python 服务 + SQLite，加上一个 **Xvfb 虚拟显示器里的 Chromium**（Playwright）。容器里设置 `headless=False`，通过 Xvfb 显示，尽量避免闲鱼对无头浏览器的识别。
- `tunnel`（profile `tunnel` 时）：官方 `cloudflare/cloudflared` 镜像，把 `http://radar:8787` 映射成一个 `https://*.trycloudflare.com` 临时地址。

数据卷：`radar-data` → 容器里的 `/app/data`，包含 `radar.db`、浏览器登录态 `browser-profile/`、`radar.log`。**不要公开备份这个卷**，它相当于闲鱼登录态。

## 需要知道的风险

- **Linux 上没在真机验证过**：这份 Dockerfile 和 compose 是按 Playwright 官方 Linux 依赖写的；我当前只有这台 Mac，没能实际起 Linux 容器跑完整流程。第一次部署如果浏览器起不来，先看 `docker compose logs radar`。
- **云服务器 IP 可能更容易触发闲鱼风控**：第一次登录和扫描请慢慢来，保持默认 90 秒间隔。被要求验证时先暂停、手动处理。
- **这台服务器是「小圈子共用」版**：所有成员用各自的站点账号登录，但**共用同一份监控条件、发现和闲鱼登录**。任何成员都能修改条件/设置，请只邀请信任的人；不要公开邀请码。被移除的成员会立刻失去登录状态，但已经共享的数据不会分账。
- **长期不登录会过期**：闲鱼网页登录 Cookie 过期后，需要再次扫码；网页会显示扫码画面。人不在服务器旁边也可以扫（登录画面会发到网页里）。
- **成本**：2 核 2 GB 的轻量服务器通常一个月几十元人民币；域名另算。Cloudflare 免费隧道/免费套餐可能限速或调整政策。
- **稳定性**：非官方、网页自动化仍可能被闲鱼改版或风控影响；备份 `data/radar.db`，不要在服务器上运行自动抢拍。

## 不想用 Docker 的裸机安装（Ubuntu）

```bash
sudo apt update
sudo apt install -y python3-venv python3-pip xvfb \
  libnss3 libnspr4 libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 \
  libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libgbm1 libasound2
cd xianyu-radar
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m playwright install chromium
xvfb-run -a .venv/bin/python app.py --host 127.0.0.1 --port 8787 --no-open
```

然后按照方式 B 用 Caddy 反代。更推荐 Docker：依赖和浏览器版本都在镜像里。

## 完成之后

要从你的 Mac 彻底停止转发，只需关掉 `start-public.sh` 那个终端；服务器方案不需要你的 Mac 参与，也不要在 Mac 上再开一个实例去连同一个数据库。
