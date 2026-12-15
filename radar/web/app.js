const $ = (id) => document.getElementById(id);

const state = {
  data: null,
  bootstrapped: false,
  knownHitIds: new Set(),
  feed: 'all',
  sort: 'newest',
  query: '',
  editingTaskId: null,
  lastSig: '',
  lastRenderedAt: 0,
  modal: null,
  connected: true,
  monitorBusy: false,
  taskSaving: false,
  settingsSaving: false,
  parsing: false,
};

let audioCtx = null;

/* ------------------------------------------------------------------ utils */

function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, (ch) => {
    return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch];
  });
}

function safeUrl(value) {
  if (!value) return '';
  try {
    const url = new URL(String(value), window.location.origin);
    return url.protocol === 'http:' || url.protocol === 'https:' ? url.href : '';
  } catch {
    return '';
  }
}

function formatPrice(value) {
  if (value === null || value === undefined || value === '' || Number.isNaN(Number(value))) {
    return null;
  }
  return Number(value).toLocaleString('zh-CN', { maximumFractionDigits: 2 });
}

function taskProfit(task, price) {
  if (!task || price === null || price === undefined || price === '') return null;
  const resaleRaw = task.resale_price;
  if (resaleRaw === null || resaleRaw === undefined || resaleRaw === '') return null;
  const buy = Number(price);
  const resale = Number(resaleRaw);
  const extra = Number(task.extra_cost || 0);
  if (!Number.isFinite(buy) || !Number.isFinite(resale) || !Number.isFinite(extra)) return null;
  const profit = resale - buy - extra;
  return { profit, roi: buy > 0 ? (profit / buy) * 100 : null, resale, extra };
}

function hitProfit(hit) {
  return taskProfit(findTask(hit.task_id), hit.price);
}

function parseDate(value) {
  if (!value) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}

function timeAgo(value) {
  const date = parseDate(value);
  if (!date) return '—';
  const diff = Math.max(0, Date.now() - date.getTime());
  const minute = 60 * 1000;
  const hour = 60 * minute;
  const day = 24 * hour;
  if (diff < 45 * 1000) return '刚刚';
  if (diff < hour) return `${Math.max(1, Math.round(diff / minute))} 分钟前`;
  if (diff < day) return `${Math.max(1, Math.round(diff / hour))} 小时前`;
  if (diff < 2 * day) return '昨天';
  if (diff < 7 * day) return `${Math.round(diff / day)} 天前`;
  return date.toLocaleDateString('zh-CN', { month: 'numeric', day: 'numeric' });
}

function shortDateTime(value) {
  const date = parseDate(value);
  if (!date) return '—';
  return date.toLocaleString('zh-CN', {
    month: 'numeric',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  });
}

function splitTerms(value) {
  const seen = new Set();
  return String(value || '')
    .split(/[,，、;；\n]+/)
    .map((item) => item.trim())
    .filter((item) => {
      if (!item || seen.has(item)) return false;
      seen.add(item);
      return true;
    });
}

async function api(path, options = {}) {
  const method = options.method || 'GET';
  const init = { method, headers: { Accept: 'application/json' } };
  if (method !== 'GET' || options.body !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(options.body ?? {});
  }
  const response = await fetch(path, init);
  let data = null;
  try {
    data = await response.json();
  } catch {
    throw new Error(`服务器返回了奇怪的内容（HTTP ${response.status}）`);
  }
  if (response.status === 401) {
    window.location.href = '/login';
    throw new Error('请先登录');
  }
  if (!response.ok || data && data.ok === false) {
    throw new Error((data && data.error) || `请求失败（HTTP ${response.status}）`);
  }
  return data;
}

function radarArt(size = 30) {
  return `<svg width="${size}" height="${size}" viewBox="0 0 32 32" fill="none" aria-hidden="true">
    <circle cx="15.5" cy="16.5" r="10.5" stroke="currentColor" stroke-width="1.8"/>
    <circle cx="15.5" cy="16.5" r="5.5" stroke="currentColor" stroke-width="1.5" opacity=".55"/>
    <path d="M15.5 16.5 24 10" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>
    <circle cx="15.5" cy="16.5" r="2.1" fill="currentColor"/>
    <circle cx="24" cy="10" r="2.4" fill="currentColor"/>
  </svg>`;
}

function showToast(message, kind = 'info', options = {}) {
  const root = $('toastRoot');
  if (!root) return;
  while (root.children.length >= 4) root.firstElementChild.remove();
  const toast = document.createElement('div');
  toast.className = `toast ${kind}`;
  const text = document.createElement('span');
  text.textContent = message;
  toast.append(text);
  if (options.action) {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = options.action.label;
    button.addEventListener('click', () => {
      toast.remove();
      options.action.run && options.action.run();
    });
    toast.append(button);
  }
  root.append(toast);
  const duration = options.duration || 4200;
  window.setTimeout(() => {
    toast.style.transition = 'opacity .22s ease, transform .22s ease';
    toast.style.opacity = '0';
    toast.style.transform = 'translateY(6px)';
    window.setTimeout(() => toast.remove(), 240);
  }, duration);
}

function ensureAudio() {
  try {
    if (!audioCtx && (window.AudioContext || window.webkitAudioContext)) {
      const AudioCtor = window.AudioContext || window.webkitAudioContext;
      audioCtx = new AudioCtor();
    }
    if (audioCtx && audioCtx.state === 'suspended') audioCtx.resume().catch(() => {});
  } catch {
    /* ignore */
  }
}

function chime() {
  if (!audioCtx) return;
  try {
    const now = audioCtx.currentTime;
    const oscillator = audioCtx.createOscillator();
    const gain = audioCtx.createGain();
    oscillator.type = 'sine';
    oscillator.frequency.setValueAtTime(880, now);
    oscillator.frequency.setValueAtTime(1174.66, now + 0.13);
    gain.gain.setValueAtTime(0.0001, now);
    gain.gain.exponentialRampToValueAtTime(0.075, now + 0.02);
    gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.34);
    oscillator.connect(gain).connect(audioCtx.destination);
    oscillator.start(now);
    oscillator.stop(now + 0.36);
  } catch {
    /* ignore */
  }
}

/* --------------------------------------------------------------- data load */

function stateSignature(data) {
  return JSON.stringify({
    engine: data.engine,
    tasks: data.tasks,
    hits: data.hits,
    stats: data.stats,
    settings: data.settings,
    user: data.user,
    admin: data.admin,
  });
}

async function refresh() {
  try {
    const data = await api('/api/state');
    const wasDisconnected = state.connected === false;
    if (!state.bootstrapped) {
      state.knownHitIds = new Set(data.hits.map((hit) => hit.id));
      state.bootstrapped = true;
      state.data = data;
      state.lastSig = '';
      render(true);
    } else {
      const fresh = data.hits.filter((hit) => !state.knownHitIds.has(hit.id));
      state.knownHitIds = new Set(data.hits.map((hit) => hit.id));
      state.data = data;
      if (fresh.length) handleFreshHits(fresh);
      render(wasDisconnected);
    }
    state.connected = true;
    if (wasDisconnected) {
      showToast('重新连上本地服务了', 'success');
    }
  } catch (error) {
    state.connected = false;
    const pill = $('enginePill');
    if (pill) {
      pill.textContent = '连接断开，重试中…';
      pill.dataset.tone = 'error';
      pill.title = String(error.message || error);
    }
  }
}

function handleFreshHits(freshHits) {
  const notable = freshHits.filter((hit) => hit.status === 'new' && !hit.is_baseline);
  if (!notable.length) return;
  chime();
  if ('Notification' in window && Notification.permission === 'granted') {
    for (const hit of notable.slice(0, 3)) {
      try {
        const note = new Notification('闲鱼发现符合条件的新品', {
          body: `${formatPrice(hit.price) === null ? '面议' : '¥' + formatPrice(hit.price)} · ${hit.title}`,
          tag: `xianyu-hit-${hit.id}`,
        });
        note.onclick = () => {
          window.focus();
          const url = safeUrl(hit.url);
          if (url) window.open(url, '_blank', 'noopener,noreferrer');
          note.close();
        };
      } catch {
        /* browser may block; macOS notification / in-page toast still work */
      }
    }
  }
  showToast(`发现 ${notable.length} 件新商品`, 'success', {
    duration: 7000,
    action: { label: '查看新提醒', run: () => setFeed('new') },
  });
}

/* --------------------------------------------------------------- rendering */

function render(force = false) {
  if (!state.data) return;
  const sig = stateSignature(state.data);
  const now = Date.now();
  if (!force && sig === state.lastSig && now - state.lastRenderedAt < 30000) return;
  state.lastSig = sig;
  state.lastRenderedAt = now;
  renderTopbar();
  renderBanner();
  renderSessionBar();
  renderStats();
  renderFeed();
  renderTasks();
  renderActivity();
  updateBrowserNotifyUI();
}

function enginePillInfo(data) {
  const engine = data.engine;
  const settings = data.settings;
  if (engine.browser === 'error') return ['浏览器异常', 'error'];
  if (engine.busy) return ['处理中…', 'busy'];
  if (engine.browser === 'starting') return ['启动浏览器…', 'busy'];
  if (!engine.logged_in) return [engine.browser === 'running' ? '等待登录' : '未登录', 'idle'];
  if (!settings.monitor_enabled) return ['已暂停', 'idle'];
  if (engine.browser === 'running') return ['监控中', 'ok'];
  if (engine.cloud_recycle) return ['云端待命', 'ok'];
  return ['待启动', 'warn'];
}

function renderTopbar() {
  const data = state.data;
  const [text, tone] = enginePillInfo(data);
  const pill = $('enginePill');
  pill.textContent = text;
  pill.dataset.tone = tone;
  pill.title = data.engine.message || '';
  const toggle = $('monitorToggle');
  toggle.setAttribute('aria-checked', data.settings.monitor_enabled ? 'true' : 'false');
  toggle.disabled = state.monitorBusy;
  const user = data.user;
  const userChip = $('userChip');
  const logout = $('btnLogout');
  userChip.textContent = user ? user.username : '';
  userChip.title = user ? (user.is_admin ? '管理员账号' : '成员账号') : '';
  userChip.classList.toggle('hidden', !user);
  logout.classList.toggle('hidden', !user);
}

function renderBanner() {
  const data = state.data;
  const engine = data.engine;
  const logged = Boolean(engine.logged_in);
  const running = engine.browser === 'running';
  const starting = engine.browser === 'starting';
  const banner = $('loginBanner');
  const sessionBar = $('sessionBar');
  sessionBar.classList.toggle('hidden', !(logged && running));
  const showBanner = !(logged && running);
  banner.classList.toggle('hidden', !showBanner);

  const qrBox = $('loginQrBox');
  const qrImage = $('loginQrImg');
  const showQr = Boolean(
    !logged && engine.login_window_open && engine.login_screen_at && !starting
  );
  qrBox.classList.toggle('hidden', !showQr);
  if (showQr) {
    const qrUrl = `/api/login/screen?v=${encodeURIComponent(engine.login_screen_at)}`;
    if (qrImage.dataset.src !== qrUrl) {
      qrImage.dataset.src = qrUrl;
      qrImage.src = qrUrl;
    }
  }
  if (!showBanner) return;

  const eyebrow = $('loginEyebrow');
  const title = $('loginTitle');
  const intro = $('loginIntro');
  const steps = $('loginSteps');
  const openBtn = $('btnOpenLogin');
  const verifyBtn = $('btnVerifyLogin');
  const hint = $('loginHint');

  if (starting) {
    eyebrow.textContent = '请稍候';
    title.textContent = '正在打开监控浏览器…';
    intro.textContent = engine.cloud_recycle
      ? '正在启动云端浏览器并加载闲鱼官网，通常需要 30–90 秒，请稍候。不要重复点按钮。'
      : '浏览器窗口很快就会弹出来。如果没看到，请看一下程序坞里的浏览器。';
    steps.classList.add('hidden');
    openBtn.classList.add('hidden');
    verifyBtn.classList.add('hidden');
    hint.textContent = '';
    return;
  }
  if (!logged) {
    eyebrow.textContent = '开始前只有一步';
    title.textContent = '先把闲鱼登录起来';
    intro.textContent = engine.cloud_recycle
      ? '点右侧按钮打开闲鱼官网的登录弹窗，等下方二维码出现后用手机闲鱼 App 扫码，并在手机上点确认登录，然后点「我已登录，验证一下」。二维码约两分钟有效，过期重新打开即可。'
      : '点右侧按钮会打开闲鱼登录窗口：可以扫窗口里的二维码；看不到窗口时，下方也会显示登录画面。监控期间窗口可以最小化，但请不要关闭。';
    steps.classList.remove('hidden');
    openBtn.classList.remove('hidden');
    verifyBtn.classList.remove('hidden');
    openBtn.textContent = engine.browser === 'error' ? '重试打开登录窗口' : '打开闲鱼登录窗口';
    verifyBtn.textContent = '我已登录，验证一下';
    let hintText = engine.cloud_recycle
      ? '登录状态保存在云端，重启后会自动恢复。'
      : '登录状态只保存在这台电脑上。';
    if (engine.busy) hintText = '正在验证登录状态，请稍候…';
    else if (engine.browser === 'error') hintText = engine.message || '浏览器启动失败，详情见 data/radar.log';
    else if (engine.browser === 'running' && engine.login_window_open) {
      if (!engine.login_screen_at) {
        hintText = engine.cloud_recycle
          ? '正在加载闲鱼官网的登录页，首张二维码约需 30–60 秒，请稍候…'
          : '正在打开闲鱼登录窗口，请稍候…';
      } else {
        hintText = engine.cloud_recycle
          ? '二维码已生成：用手机闲鱼 App 扫下面显示的登录画面，并在手机上点确认登录，完成后点「我已登录，验证一下」。'
          : '登录窗口已打开：扫码登录，完成后点「我已登录，验证一下」。';
      }
    } else if (engine.message) hintText = engine.message;
    hint.textContent = hintText;
    openBtn.disabled = Boolean(engine.busy);
    verifyBtn.disabled = Boolean(engine.busy);
    return;
  }

  if (engine.cloud_recycle) {
    eyebrow.textContent = '云端按需监控';
    title.textContent = '登录已保存，云浏览器休眠中';
    intro.textContent =
      '云端实例内存有限。为了稳定运行，云端浏览器只在需要时自动打开，检查完成后自动关闭，无需你操作。';
    steps.classList.add('hidden');
    // 已登录时绝不再显示会打开登录页的按钮：上次就是它让刚登录的会话又跳到
    // 闲鱼登录页，用户被迫重新扫码并触发了风控。
    openBtn.classList.add('hidden');
    verifyBtn.classList.add('hidden');
    hint.textContent = engine.message || '下一次自动检查时会自动重新打开云端浏览器。';
    return;
  }
  // 已登录，但监控浏览器没有跑起来
  eyebrow.textContent = engine.browser === 'error' ? '浏览器出了问题' : '监控窗口没开着';
  title.textContent = engine.browser === 'error' ? '浏览器没能启动' : '重新打开监控浏览器';
  intro.textContent =
    engine.browser === 'error'
      ? engine.message || '浏览器启动失败。可以稍后重试，详情在终端日志 data/radar.log。'
      : '登录状态已保存，但监控浏览器没有运行。重新打开它就会继续检查；如果登录过期，再扫码一次即可。';
  steps.classList.add('hidden');
  openBtn.classList.remove('hidden');
  verifyBtn.classList.add('hidden');
  openBtn.textContent = engine.browser === 'error' ? '重试打开监控浏览器' : '打开监控浏览器';
  openBtn.disabled = false;
  hint.textContent = engine.message || '';
}

function renderSessionBar() {
  const data = state.data;
  const engine = data.engine;
  const loggedAndRunning = engine.logged_in && engine.browser === 'running';
  if (!loggedAndRunning) return;
  $('sessionState').textContent = data.settings.monitor_enabled ? '已登录' : '已登录 · 自动检查已暂停';
  $('lastCheckInline').textContent = engine.last_poll_at
    ? `上次检查：${timeAgo(engine.last_poll_at)}`
    : '还没有检查';
  $('engineMessageInline').textContent = engine.message || '';
  $('engineMessageInline').title = engine.message || '';
  $('btnCheckAll').disabled = Boolean(engine.busy);
}

function renderStats() {
  const data = state.data;
  const stats = data.stats;
  const engine = data.engine;
  $('statNew').textContent = String(stats.new);
  $('statTasksActive').textContent = String(stats.tasks_enabled);
  $('statTasksTotal').textContent = String(stats.tasks_total);
  $('statToday').textContent = String(stats.today_new);
  $('statLastChecked').textContent = engine.last_poll_at ? timeAgo(engine.last_poll_at) : '—';
  $('statLastHint').textContent = engine.last_poll_at
    ? `${shortDateTime(engine.last_poll_at)} 完成检查`
    : '等待第一轮检查';
}

function filteredHits() {
  let hits = state.data.hits || [];
  if (state.feed === 'new') hits = hits.filter((hit) => hit.status === 'new' && !hit.is_baseline);
  else if (state.feed === 'starred') hits = hits.filter((hit) => hit.status === 'starred');
  const query = state.query.trim().toLowerCase();
  if (query) {
    hits = hits.filter((hit) =>
      [hit.title, hit.area, hit.seller, hit.task_name, hit.task_keyword, ...(hit.tags || [])]
        .join(' ')
        .toLowerCase()
        .includes(query)
    );
  }
  if (state.sort === 'spread' || state.sort === 'roi') {
    const field = state.sort;
    hits = hits.slice().sort((a, b) => {
      const pa = hitProfit(a);
      const pb = hitProfit(b);
      const va = pa ? (field === 'spread' ? pa.profit : pa.roi) : null;
      const vb = pb ? (field === 'spread' ? pb.profit : pb.roi) : null;
      if (va === null && vb === null) return 0;
      if (va === null) return 1;
      if (vb === null) return -1;
      return vb - va;
    });
  }
  return hits;
}

function emptyFeedHtml() {
  const data = state.data;
  const hasTasks = data.tasks.length > 0;
  const query = state.query.trim();
  let heading = '还没有符合条件的商品';
  let body = '在右侧新建一个监控条件。第一次检查会把当前在售的商品收进列表，但不会推送；之后新出现的才会提醒。';
  let button = '';
  if (state.feed === 'new') {
    heading = '现在没有新提醒';
    body = '后出现且符合条件的新商品才会出现在这里；首次建档时已有的在售商品在「全部」标签里。';
  } else if (state.feed === 'starred') {
    heading = '收藏夹还是空的';
    body = '在商品卡片上点「☆ 收藏」，回头想联系卖家时就能很快找到。';
  } else if (hasTasks) {
    heading = '暂时没有发现';
    body = '还没有商品通过你设置的全部条件。可以放宽价格、减少排除词，或者换一个更短的关键词再试。';
    button = `<button class="btn btn-sm btn-outline" type="button" data-action="open-add-task">再加一个条件</button>`;
  } else {
    heading = '先建一个监控条件';
    body = '比如「iPhone 14 Pro 256G，预算 4000 以内，不要拆修」——用一句话描述就可以自动填表。';
    button = `<button class="btn btn-sm btn-accent" type="button" data-action="open-add-task">＋ 新建第一个监控</button>`;
  }
  if (query) {
    heading = `没搜到「${query}」`;
    body = '换个词试试，或者切到「全部」。这里只搜索已经发现并符合条件的商品，不会去闲鱼实时搜索。';
    button = '';
  }
  return `<div class="empty-state">
    <div class="empty-art">${radarArt(33)}</div>
    <h3>${esc(heading)}</h3>
    <p>${esc(body)}</p>
    ${button}
  </div>`;
}

function hitCardHtml(hit) {
  const isBaseline = Boolean(hit.is_baseline);
  const showNew = hit.status === 'new' && !isBaseline;
  const isStarred = hit.status === 'starred';
  const url = safeUrl(hit.url);
  const imageUrl = safeUrl(hit.image_url);
  const title = hit.title || '（无标题）';
  const price = formatPrice(hit.price);
  const priceHtml =
    price === null
      ? '<span class="hit-price">面议</span>'
      : `<span class="hit-price"><span class="currency">¥</span>${esc(price)}</span>`;
  const profit = hitProfit(hit);
  let profitHtml = '';
  if (profit) {
    const sign = profit.profit >= 0 ? '+' : '−';
    const roi = profit.roi === null ? '' : `<span>回报率 ${sign}${Math.abs(profit.roi).toFixed(1)}%</span>`;
    profitHtml = `<div class="hit-profit ${profit.profit >= 0 ? 'is-profit' : 'is-loss'}" title="预计卖价 ¥${esc(
      formatPrice(profit.resale)
    )} − 买入价 ¥${esc(formatPrice(hit.price))} − 其他成本 ¥${esc(formatPrice(profit.extra))}">
      <span>预估净差价</span><strong>${sign}¥${esc(formatPrice(Math.abs(profit.profit)))}</strong>${roi}
    </div>`;
  }
  const taskName = hit.task_name || hit.task_keyword || '';
  const badges = [];
  if (showNew) badges.push('<span class="badge badge-new">新提醒</span>');
  if (isBaseline) badges.push('<span class="badge badge-baseline" title="第一次检查时已经在售，不会推送">首次建档</span>');
  if (isStarred) badges.push('<span class="badge badge-star">★ 已收藏</span>');
  if (taskName) {
    badges.push(`<span class="badge badge-task" title="来自这个监控条件">${esc(taskName)}</span>`);
  }
  const tags = (hit.tags || [])
    .filter(Boolean)
    .slice(0, 3)
    .map((tag) => `<span class="badge badge-tag">${esc(tag)}</span>`)
    .join('');

  const metaParts = [];
  if (hit.area) metaParts.push(`<span>${esc(hit.area)}</span>`);
  if (hit.seller) metaParts.push(`<span>卖家 ${esc(hit.seller)}</span>`);
  if (hit.published_at) metaParts.push(`<span>发布于 ${timeAgo(hit.published_at)}</span>`);
  metaParts.push(`<span>发现于 ${timeAgo(hit.found_at)}</span>`);
  const metaHtml = metaParts.join('<span class="meta-sep">·</span>');

  const titleHtml = url
    ? `<a class="hit-title" href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(title)}</a>`
    : `<div class="hit-title">${esc(title)}</div>`;
  const actions = [];
  if (url) {
    actions.push(
      `<a class="btn btn-sm btn-ink" href="${esc(url)}" target="_blank" rel="noopener noreferrer">去闲鱼看看 ↗</a>`
    );
  }
  actions.push(
    `<button class="btn btn-sm btn-ghost" type="button" data-action="hit-status" data-id="${hit.id}" data-status="${
      isStarred ? 'seen' : 'starred'
    }">${isStarred ? '★ 已收藏' : '☆ 收藏'}</button>`
  );
  if (hit.status === 'new') {
    actions.push(
      `<button class="btn btn-sm btn-ghost" type="button" data-action="hit-status" data-id="${hit.id}" data-status="seen">标为已看</button>`
    );
  }
  const thumb = imageUrl
    ? `<div class="hit-thumb-wrap"><span class="hit-thumb-ph">闲鱼</span><img class="hit-thumb" src="${esc(
        imageUrl
      )}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.style.display='none'"></div>`
    : `<div class="hit-thumb-wrap"><span class="hit-thumb-ph">闲鱼</span></div>`;
  return `<article class="hit-card ${showNew ? 'is-new' : ''} ${isBaseline ? 'is-baseline' : ''}" data-hit-id="${hit.id}">
    ${thumb}
    <div class="hit-body">
      ${titleHtml}
      <div class="hit-price-row">
        ${priceHtml}
        <div class="hit-badges">${badges.join('')}</div>
      </div>
      ${profitHtml}
      <div class="hit-meta">${metaHtml}</div>
      ${tags ? `<div class="hit-badges">${tags}</div>` : ''}
      <div class="hit-actions">${actions.join('')}</div>
    </div>
  </article>`;
}

function renderFeed() {
  if (!state.data) return;
  const stats = state.data.stats;
  const allHits = state.data.hits || [];
  const visible = filteredHits();
  $('tabAllCount').textContent = String(stats.total);
  $('tabNewCount').textContent = String(stats.new);
  $('tabStarCount').textContent = String(stats.starred);
  for (const button of document.querySelectorAll('#feedTabs button')) {
    const active = button.dataset.feed === state.feed;
    button.classList.toggle('active', active);
    button.setAttribute('aria-selected', active ? 'true' : 'false');
  }
  const notes = {
    all: stats.total ? `共 ${stats.total} 件符合条件 · 显示最近 ${allHits.length} 件` : '还没有符合条件的商品',
    new: `还没看过的新提醒 · 首次建档的已有商品不算`,
    starred: '你收藏的商品',
  };
  let subtitle = notes[state.feed] || notes.all;
  if (state.query.trim()) subtitle += ` · 搜「${state.query.trim()}」有 ${visible.length} 条`;
  if (state.sort === 'spread') subtitle += ' · 按预估净差价从高到低';
  else if (state.sort === 'roi') subtitle += ' · 按预估回报率从高到低';
  $('feedSub').textContent = subtitle;
  $('hitList').innerHTML = visible.length ? visible.map(hitCardHtml).join('') : emptyFeedHtml();
  $('btnReadAll').disabled = stats.new === 0;
}

function taskSummaryChips(task) {
  const chips = [];
  const low = task.min_price;
  const high = task.max_price;
  if (low !== null && low !== undefined && high !== null && high !== undefined) {
    chips.push(`<span class="chip chip-price">¥${esc(formatPrice(low))} – ¥${esc(formatPrice(high))}</span>`);
  } else if (high !== null && high !== undefined) {
    chips.push(`<span class="chip chip-price">≤ ¥${esc(formatPrice(high))}</span>`);
  } else if (low !== null && low !== undefined) {
    chips.push(`<span class="chip chip-price">≥ ¥${esc(formatPrice(low))}</span>`);
  }
  if (task.include_terms && task.include_terms.length) {
    chips.push(`<span class="chip chip-include">含 ${esc(task.include_terms.join('、'))}</span>`);
  }
  if (task.exclude_terms && task.exclude_terms.length) {
    chips.push(`<span class="chip chip-exclude">排除 ${esc(task.exclude_terms.join('、'))}</span>`);
  }
  if (task.require_free_shipping) chips.push('<span class="chip chip-price">只看包邮</span>');
  if (task.resale_price !== null && task.resale_price !== undefined && task.resale_price !== '') {
    const resale = Number(task.resale_price);
    if (Number.isFinite(resale)) {
      let label = `预计卖 ¥${formatPrice(resale)}`;
      const extra = Number(task.extra_cost || 0);
      if (Number.isFinite(extra) && extra > 0) label += ` · 成本 ¥${formatPrice(extra)}`;
      if (task.min_spread !== null && task.min_spread !== undefined && task.min_spread !== '') {
        label += ` · 净差≥¥${formatPrice(task.min_spread)}`;
      }
      chips.push(`<span class="chip chip-profit">${esc(label)}</span>`);
    }
  }
  if (task.area_terms && task.area_terms.length) {
    chips.push(`<span class="chip">地区 ${esc(task.area_terms.join('、'))}</span>`);
  }
  if (!chips.length) chips.push('<span class="chip">关键词命中就提醒</span>');
  return chips.join('');
}

function taskCardHtml(task) {
  const data = state.data;
  const engine = data.engine;
  const isOff = !task.enabled;
  const isError = task.last_status === 'error';
  const name = task.name && task.name !== task.keyword ? `<div class="task-name">${esc(task.name)}</div>` : '';
  const description = task.description
    ? `<div class="task-desc" title="${esc(task.description)}">“${esc(task.description)}”</div>`
    : '';
  let status = '';
  let statusClass = '';
  if (!task.enabled) {
    status = '已暂停';
  } else if (engine.busy && engine.current_task && engine.current_task === (task.name || task.keyword)) {
    status = '正在检查…';
  } else if (!task.baseline_done) {
    status = '等待第一次检查，会先建立当前在售的基线';
  } else if (isError) {
    status = `上次检查出错：${task.last_error || '未知错误'}`;
    statusClass = ' error';
  } else if (task.last_checked_at) {
    status = `上次检查：${timeAgo(task.last_checked_at)}`;
    if (task.last_new_count > 0) status += ` · 发现 ${task.last_new_count} 件新品`;
  } else {
    status = '已启用，等待检查';
  }
  return `<article class="task-card ${isOff ? 'is-off' : ''} ${isError ? 'has-error' : ''}">
    <div class="task-top">
      <div class="task-heading">
        ${name}
        <div class="task-keyword">${esc(task.keyword)}</div>
      </div>
      <button class="mini-switch" type="button" role="switch" aria-checked="${task.enabled ? 'true' : 'false'}"
        aria-label="${task.enabled ? '暂停' : '启用'}监控 ${esc(task.keyword)}"
        data-action="toggle-task" data-id="${task.id}"><span></span></button>
    </div>
    <div class="task-chips">${taskSummaryChips(task)}</div>
    ${description}
    <div class="task-status${statusClass}">${esc(status)}</div>
    <div class="task-actions">
      <button class="btn btn-sm btn-ghost" type="button" data-action="check-task" data-id="${task.id}">立即检查</button>
      <button class="btn btn-sm btn-ghost" type="button" data-action="edit-task" data-id="${task.id}">编辑</button>
      <button class="btn btn-sm btn-ghost btn-danger-ghost" type="button" data-action="delete-task" data-id="${task.id}">删除</button>
    </div>
  </article>`;
}

function renderTasks() {
  const tasks = state.data.tasks || [];
  const enabled = tasks.filter((task) => task.enabled).length;
  $('taskSub').textContent = tasks.length
    ? `${tasks.length} 个条件 · ${enabled} 个启用`
    : '还没有监控条件';
  if (!tasks.length) {
    $('taskList').innerHTML = `<div class="empty-state" style="padding:24px 8px 20px">
      <h3 style="font-size:14px">还没有监控条件</h3>
      <p>写下你想找的东西，我用一句话帮你变成筛选条件。</p>
      <button class="btn btn-sm btn-accent" type="button" data-action="open-add-task">＋ 新建监控</button>
    </div>`;
    return;
  }
  $('taskList').innerHTML = tasks.map(taskCardHtml).join('');
}

function renderActivity() {
  const activity = state.data.engine.activity || [];
  if (!activity.length) {
    $('activityList').innerHTML = '<li class="activity-empty">暂时没有动态。登录、检查或发现新品时会记录在这里。</li>';
    return;
  }
  $('activityList').innerHTML = activity
    .slice(0, 6)
    .map(
      (entry) => `<li data-level="${esc(entry.level || 'info')}">
        <span class="activity-dot" aria-hidden="true"></span>
        <span class="activity-text">${esc(entry.text)}</span>
        <span class="activity-time">${esc(timeAgo(entry.at))}</span>
      </li>`
    )
    .join('');
}

/* -------------------------------------------------------------- browser notify */

function updateBrowserNotifyUI() {
  const label = $('browserNotifyState');
  const button = $('btnEnableBrowserNotify');
  if (!label || !button) return;
  if (!('Notification' in window)) {
    label.textContent = '此浏览器不支持';
    button.disabled = true;
    button.textContent = '不可用';
    return;
  }
  const permission = Notification.permission;
  if (permission === 'granted') {
    label.textContent = '已开启';
    button.disabled = true;
    button.textContent = '已开启';
  } else if (permission === 'denied') {
    label.textContent = '已被浏览器拒绝';
    button.disabled = false;
    button.textContent = '重试';
  } else {
    label.textContent = '未开启';
    button.disabled = false;
    button.textContent = '开启';
  }
}

async function enableBrowserNotify() {
  if (!('Notification' in window)) {
    showToast('这个浏览器不支持系统通知，可以改用 macOS 通知或 Bark', 'warning');
    return;
  }
  try {
    const permission = await Notification.requestPermission();
    updateBrowserNotifyUI();
    if (permission === 'granted') {
      new Notification('闲鱼上新雷达', { body: '浏览器通知已开启。发现新品时会在这里提醒你。' });
      showToast('浏览器通知已开启', 'success');
    } else if (permission === 'denied') {
      showToast('浏览器拒绝了通知权限。可以在地址栏左侧的网站设置里重新允许。', 'warning');
    } else {
      showToast('还没有允许通知。再点一次「开启」并选择允许。', 'info');
    }
  } catch (error) {
    showToast('打开浏览器通知失败：' + (error.message || error), 'error');
  }
}

/* ------------------------------------------------------------------ modals */

function openModal(id) {
  const layer = $(id);
  if (!layer) return;
  layer.classList.remove('hidden');
  layer.setAttribute('aria-hidden', 'false');
  document.body.classList.add('modal-open');
  state.modal = id;
}

function closeModal(id) {
  const targetId = id || state.modal;
  if (!targetId) return;
  const layer = $(targetId);
  if (!layer) return;
  layer.classList.add('hidden');
  layer.setAttribute('aria-hidden', 'true');
  if (targetId === 'taskModal') state.editingTaskId = null;
  const stillOpen = document.querySelector('.modal-layer:not(.hidden)');
  if (!stillOpen) {
    document.body.classList.remove('modal-open');
    state.modal = null;
  } else {
    state.modal = stillOpen.id;
  }
}

function setTaskFormError(message) {
  const box = $('taskFormError');
  if (!message) {
    box.classList.add('hidden');
    box.textContent = '';
  } else {
    box.textContent = message;
    box.classList.remove('hidden');
  }
}

function setSettingsError(message) {
  const box = $('settingsError');
  if (!message) {
    box.classList.add('hidden');
    box.textContent = '';
  } else {
    box.textContent = message;
    box.classList.remove('hidden');
  }
}

function openTaskModal(task = null) {
  if (!state.data) return;
  state.editingTaskId = task ? task.id : null;
  $('taskModalTitle').textContent = task ? '编辑监控' : '新建监控';
  $('taskForm').reset();
  $('btnSaveTask').textContent = task ? '保存修改' : '保存并开始监控';
  setTaskFormError('');
  $('parseNotes').classList.add('hidden');
  $('parseNotes').innerHTML = '';
  if (task) {
    $('fDescription').value = task.description || '';
    $('fKeyword').value = task.keyword || '';
    $('fMin').value = task.min_price ?? '';
    $('fMax').value = task.max_price ?? '';
    $('fResale').value = task.resale_price ?? '';
    $('fExtraCost').value = task.extra_cost ?? 0;
    $('fMinSpread').value = task.min_spread ?? '';
    $('fInclude').value = (task.include_terms || []).join('、');
    $('fExclude').value = (task.exclude_terms || []).join('、');
    $('fArea').value = (task.area_terms || []).join('、');
    $('fFreeShipping').checked = Boolean(task.require_free_shipping);
    $('fEnabled').checked = Boolean(task.enabled);
    $('fName').value = task.name || '';
  } else {
    $('fEnabled').checked = true;
  }
  openModal('taskModal');
  window.setTimeout(() => {
    (task ? $('fKeyword') : $('fDescription')).focus();
  }, 70);
}

function openSettingsModal() {
  if (!state.data) return;
  const settings = state.data.settings;
  const interval = $('sInterval');
  interval.value = String(settings.poll_interval);
  if (interval.value !== String(settings.poll_interval)) {
    const option = document.createElement('option');
    option.value = String(settings.poll_interval);
    option.textContent = `每 ${settings.poll_interval} 秒（当前）`;
    interval.append(option);
    interval.value = String(settings.poll_interval);
  }
  $('sMonitor').checked = Boolean(settings.monitor_enabled);
  const budget = (state.data.engine && state.data.engine.search_budget) || {};
  const budgetLine = $('searchBudgetLine');
  if (budgetLine) {
    const gapMinutes = Math.round(Number(budget.min_gap_seconds || 0) / 60);
    const last = budget.last_search_at ? shortDateTime(budget.last_search_at) : '尚未查询';
    budgetLine.textContent =
      `硬限制：今日已查询 ${budget.count_today ?? 0} / ${budget.daily_limit ?? '—'} 次；` +
      `两次查询至少间隔 ${gapMinutes} 分钟；最近一次：${last}。`;
  }
  $('sMac').checked = Boolean(settings.notify_macos);
  $('sBark').value = settings.bark_url || '';
  $('sFeishu').value = settings.feishu_webhook || '';
  $('sWecom').value = settings.wecom_webhook || '';
  setSettingsError('');
  throwTestResultsAway();
  $('pwOld').value = '';
  $('pwNew').value = '';
  renderMembersArea();
  updateBrowserNotifyUI();
  openModal('settingsModal');
  window.setTimeout(() => $('sInterval').focus(), 70);
}

function throwTestResultsAway() {
  $('testResults').classList.add('hidden');
  $('testResults').innerHTML = '';
}

function renderMembersArea() {
  const box = $('membersArea');
  if (!state.data || !state.data.user) {
    box.innerHTML = '';
    return;
  }
  const user = state.data.user;
  const admin = state.data.admin;
  let html = `<div class="members-hint">当前登录：<strong>${esc(user.username)}</strong>${
    user.is_admin ? ' · 管理员' : ''
  }。所有成员共用同一份监控条件和发现。</div>`;
  if (user.is_admin && admin) {
    html += `<div class="invite-row">
      <span class="invite-label">邀请码</span>
      <code class="invite-code" id="inviteCodeText">${esc(admin.invite_code || '')}</code>
      <button class="btn btn-sm btn-outline" type="button" id="btnCopyInvite">复制</button>
      <button class="btn btn-sm btn-ghost" type="button" id="btnRotateInvite">换一个</button>
    </div>
    <div class="members-hint">把邀请码发给家人朋友：让他们在登录页点「注册成员账号」。</div>`;
    for (const member of admin.users || []) {
      html += `<div class="member-row">
        <div><span class="member-name">${esc(member.username)}</span>${
          member.is_admin ? '<span class="member-badge">管理员</span>' : ''
        }</div>
        ${
          member.id === user.id
            ? ''
            : `<button class="member-remove" type="button" data-member-remove="${member.id}" data-member-name="${esc(
                member.username
              )}">移除</button>`
        }
      </div>`;
    }
  } else {
    html += '<div class="members-hint">只有管理员可以查看邀请码和移除成员。</div>';
  }
  box.innerHTML = html;
}

async function copyInviteCode() {
  const text = state.data?.admin?.invite_code || '';
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    showToast('邀请码已复制', 'success');
  } catch {
    window.prompt('复制这个邀请码：', text);
  }
}

async function rotateInviteCode() {
  if (!state.data?.admin) return;
  if (!window.confirm('换一个邀请码？旧的邀请码马上失效，已经注册的成员不受影响。')) return;
  try {
    const result = await api('/api/auth/invite/rotate', { method: 'POST', body: {} });
    if (state.data.admin) state.data.admin.invite_code = result.invite_code;
    showToast('邀请码已更换', 'success');
    await refresh();
    renderMembersArea();
  } catch (error) {
    showToast(error.message || String(error), 'error');
  }
}

async function removeMember(memberId, memberName) {
  if (!window.confirm(`把成员「${memberName}」移出这个看板？对方会立刻失去登录状态。`)) return;
  try {
    await api(`/api/auth/users/${memberId}`, { method: 'DELETE' });
    showToast(`已移除成员「${memberName}」`, 'success');
    await refresh();
    renderMembersArea();
  } catch (error) {
    showToast(error.message || String(error), 'error');
  }
}

async function changePassword() {
  const oldPassword = $('pwOld').value;
  const newPassword = $('pwNew').value;
  if (!oldPassword || !newPassword) {
    setSettingsError('请填写当前密码和新密码。');
    return;
  }
  if (newPassword.length < 8) {
    setSettingsError('新密码至少 8 位。');
    return;
  }
  const button = $('btnChangePassword');
  button.disabled = true;
  try {
    await api('/api/auth/change-password', {
      method: 'POST',
      body: { old_password: oldPassword, new_password: newPassword },
    });
    $('pwOld').value = '';
    $('pwNew').value = '';
    setSettingsError('');
    showToast('密码已更新；其他设备上的登录已退出。', 'success');
  } catch (error) {
    setSettingsError(error.message || String(error));
  } finally {
    button.disabled = false;
  }
}

async function logout() {
  try {
    await api('/api/auth/logout', { method: 'POST', body: {} });
  } catch {
    /* even if the request fails, go to the login screen */
  }
  window.location.href = '/login';
}

function collectSettingsForm() {
  return {
    poll_interval: Number($('sInterval').value),
    monitor_enabled: $('sMonitor').checked,
    notify_macos: $('sMac').checked,
    bark_url: $('sBark').value.trim(),
    feishu_webhook: $('sFeishu').value.trim(),
    wecom_webhook: $('sWecom').value.trim(),
  };
}

async function saveSettingsFromForm() {
  const payload = collectSettingsForm();
  try {
    await api('/api/settings', { method: 'POST', body: payload });
    return true;
  } catch (error) {
    setSettingsError(error.message || String(error));
    return false;
  }
}

function showTestResults(results) {
  const box = $('testResults');
  const names = {
    macos: 'macOS 系统通知',
    bark: 'Bark 推送',
    feishu: '飞书机器人',
    wecom: '企业微信机器人',
  };
  box.innerHTML = '';
  box.classList.remove('hidden');
  if (!results || !results.length) {
    const row = document.createElement('div');
    row.className = 'test-result-row fail';
    row.textContent = '还没有启用任何提醒渠道：先勾选 macOS 通知，或填写一个推送地址。';
    box.append(row);
    return;
  }
  for (const result of results) {
    const row = document.createElement('div');
    row.className = `test-result-row ${result.ok ? 'ok' : 'fail'}`;
    row.textContent = result.ok
      ? `✓ ${names[result.channel] || result.channel}：已发出`
      : `✗ ${names[result.channel] || result.channel}：${result.error || '发送失败'}`;
    box.append(row);
  }
}

function showParseNotes(parsed) {
  const box = $('parseNotes');
  const notes = parsed.notes || [];
  const warnings = parsed.warnings || [];
  const rows = [];
  for (const note of notes) {
    rows.push(`<div class="parse-note">✓ ${esc(note)}</div>`);
  }
  for (const warning of warnings) {
    rows.push(`<div class="parse-note warn">提示：${esc(warning)}</div>`);
  }
  if (!rows.length) rows.push('<div class="parse-note">没有识别出结构化条件，请手动填写。</div>');
  box.innerHTML = rows.join('');
  box.classList.remove('hidden');
}

/* ------------------------------------------------------------- actions */

function findTask(id) {
  return (state.data?.tasks || []).find((task) => Number(task.id) === Number(id));
}

function setFeed(filter) {
  if (!['all', 'new', 'starred'].includes(filter)) return;
  state.feed = filter;
  renderFeed();
}

async function openLoginWindow() {
  const button = $('btnOpenLogin');
  button.disabled = true;
  try {
    await api('/api/login/open', { method: 'POST', body: {} });
    $('loginHint').textContent = state.data && state.data.engine.cloud_recycle
      ? '正在启动云端浏览器，首张二维码约需 30–60 秒，请稍候…'
      : '正在打开浏览器窗口…请稍等，扫码后回来点「我已登录，验证一下」。';
    window.setTimeout(refresh, 900);
  } catch (error) {
    showToast(error.message || String(error), 'error');
  } finally {
    window.setTimeout(() => {
      button.disabled = false;
    }, 900);
  }
}

async function verifyLogin() {
  const button = $('btnVerifyLogin');
  button.disabled = true;
  $('loginHint').textContent = '正在验证登录，可能需要十几秒…';
  try {
    await api('/api/login/verify', { method: 'POST', body: {} });
    window.setTimeout(refresh, 700);
  } catch (error) {
    showToast(error.message || String(error), 'error');
  } finally {
    window.setTimeout(() => {
      button.disabled = false;
    }, 1000);
  }
}

async function toggleMonitor() {
  if (!state.data || state.monitorBusy) return;
  state.monitorBusy = true;
  $('monitorToggle').disabled = true;
  const next = !state.data.settings.monitor_enabled;
  try {
    await api('/api/settings', { method: 'POST', body: { monitor_enabled: next } });
    await refresh();
    if (next && !state.data.engine.logged_in) {
      showToast('已开启自动检查。登录闲鱼后就会开始。', 'success');
    } else {
      showToast(next ? '已开启自动检查' : '已暂停自动检查', 'success');
    }
  } catch (error) {
    showToast(error.message || String(error), 'error');
  } finally {
    state.monitorBusy = false;
    $('monitorToggle').disabled = false;
    if (state.data) render(true);
  }
}

async function checkAll() {
  if (!state.data?.engine.logged_in) {
    showToast('先把闲鱼登录起来，再立即检查。', 'warning');
    return;
  }
  try {
    await api('/api/check_all', { method: 'POST', body: {} });
    showToast('已排队，会按防风控间隔逐步检查。', 'info');
  } catch (error) {
    showToast(error.message || String(error), 'error');
  }
}

async function checkTask(taskId) {
  if (!state.data?.engine.logged_in) {
    showToast('先把闲鱼登录起来，再检查这个条件。', 'warning');
    return;
  }
  try {
    await api(`/api/tasks/${taskId}/check`, { method: 'POST', body: {} });
    showToast('已排队，会按防风控间隔逐步检查。', 'info');
  } catch (error) {
    showToast(error.message || String(error), 'error');
  }
}

async function toggleTask(taskId) {
  const task = findTask(taskId);
  if (!task) return;
  try {
    await api(`/api/tasks/${taskId}`, { method: 'PUT', body: { enabled: !task.enabled } });
    await refresh();
    showToast(task.enabled ? `已暂停「${task.keyword}」` : `已启用「${task.keyword}」`, 'success');
  } catch (error) {
    showToast(error.message || String(error), 'error');
  }
}

async function editTask(taskId) {
  const task = findTask(taskId);
  if (task) openTaskModal(task);
}

async function deleteTask(taskId) {
  const task = findTask(taskId);
  if (!task) return;
  if (!window.confirm(`删除「${task.keyword}」这个监控条件？\n它已经发现的商品记录也会一起删除。`)) return;
  try {
    await api(`/api/tasks/${taskId}`, { method: 'DELETE' });
    await refresh();
    showToast('监控条件已删除', 'success');
  } catch (error) {
    showToast(error.message || String(error), 'error');
  }
}

async function setHitStatus(hitId, status) {
  try {
    await api(`/api/hits/${hitId}/status`, { method: 'POST', body: { status } });
    await refresh();
  } catch (error) {
    showToast(error.message || String(error), 'error');
  }
}

async function saveTaskForm(event) {
  event.preventDefault();
  if (state.taskSaving) return;
  setTaskFormError('');
  const keyword = $('fKeyword').value.trim();
  if (!keyword) {
    setTaskFormError('请填写搜索关键词。可以先在上面写一句话，再点「识别并填表」。');
    $('fKeyword').focus();
    return;
  }
  const minRaw = $('fMin').value.trim();
  const maxRaw = $('fMax').value.trim();
  const minPrice = minRaw === '' ? null : Number(minRaw);
  const maxPrice = maxRaw === '' ? null : Number(maxRaw);
  if (minPrice !== null && (!Number.isFinite(minPrice) || minPrice < 0)) {
    setTaskFormError('最低价需要是不小于 0 的数字。');
    return;
  }
  if (maxPrice !== null && (!Number.isFinite(maxPrice) || maxPrice < 0)) {
    setTaskFormError('最高价需要是不小于 0 的数字。');
    return;
  }
  if (minPrice !== null && maxPrice !== null && minPrice > maxPrice) {
    setTaskFormError('最低价不能高于最高价。');
    return;
  }
  const resaleRaw = $('fResale').value.trim();
  const extraRaw = $('fExtraCost').value.trim();
  const minSpreadRaw = $('fMinSpread').value.trim();
  const resalePrice = resaleRaw === '' ? null : Number(resaleRaw);
  const extraCost = extraRaw === '' ? 0 : Number(extraRaw);
  const minSpread = minSpreadRaw === '' ? null : Number(minSpreadRaw);
  if (resalePrice !== null && (!Number.isFinite(resalePrice) || resalePrice <= 0)) {
    setTaskFormError('预计卖出价需要是大于 0 的数字。');
    return;
  }
  if (!Number.isFinite(extraCost) || extraCost < 0) {
    setTaskFormError('其他成本需要是不小于 0 的数字。');
    return;
  }
  if (minSpread !== null && (!Number.isFinite(minSpread) || minSpread < 0)) {
    setTaskFormError('最低净差价需要是不小于 0 的数字。');
    return;
  }
  if (minSpread !== null && resalePrice === null) {
    setTaskFormError('填写最低净差价前，请先填写预计卖出价。');
    return;
  }
  const payload = {
    keyword,
    name: $('fName').value.trim() || keyword,
    description: $('fDescription').value.trim(),
    min_price: minPrice,
    max_price: maxPrice,
    include_terms: splitTerms($('fInclude').value),
    exclude_terms: splitTerms($('fExclude').value),
    area_terms: splitTerms($('fArea').value),
    require_free_shipping: $('fFreeShipping').checked,
    resale_price: resalePrice,
    extra_cost: extraCost,
    min_spread: minSpread,
    enabled: $('fEnabled').checked,
  };
  state.taskSaving = true;
  $('btnSaveTask').disabled = true;
  try {
    if (state.editingTaskId) {
      await api(`/api/tasks/${state.editingTaskId}`, { method: 'PUT', body: payload });
      closeModal('taskModal');
      showToast('已保存。条件有改动时，下一轮会重新建档，不会把旧商品当新提醒。', 'success', {
        duration: 6000,
      });
    } else {
      await api('/api/tasks', { method: 'POST', body: payload });
      closeModal('taskModal');
      const loggedIn = state.data?.engine?.logged_in;
      showToast(
        loggedIn ? '已保存，马上开始第一次检查。' : '已保存。登录闲鱼后就会开始第一次检查。',
        'success'
      );
    }
    window.setTimeout(refresh, 500);
  } catch (error) {
    setTaskFormError(error.message || String(error));
  } finally {
    state.taskSaving = false;
    $('btnSaveTask').disabled = false;
  }
}

async function parseDescription() {
  if (state.parsing) return;
  const text = $('fDescription').value.trim();
  if (!text) {
    showToast('先写一句你想收什么，比如「iPhone 14 Pro 256G，预算 4000 以内」。', 'warning');
    $('fDescription').focus();
    return;
  }
  state.parsing = true;
  const button = $('btnParse');
  button.disabled = true;
  button.textContent = '识别中…';
  try {
    const result = await api('/api/parse', { method: 'POST', body: { text } });
    const parsed = result.parsed;
    if (parsed.keyword) $('fKeyword').value = parsed.keyword;
    $('fMin').value = parsed.min_price === null || parsed.min_price === undefined ? '' : String(parsed.min_price);
    $('fMax').value = parsed.max_price === null || parsed.max_price === undefined ? '' : String(parsed.max_price);
    $('fInclude').value = (parsed.include_terms || []).join('、');
    $('fExclude').value = (parsed.exclude_terms || []).join('、');
    $('fArea').value = (parsed.area_terms || []).join('、');
    $('fFreeShipping').checked = Boolean(parsed.require_free_shipping);
    showParseNotes(parsed);
    if (parsed.keyword) {
      showToast('已根据描述填入条件，请检查一下再保存。', 'success');
    } else {
      showToast('识别结果需要你补充关键词，请检查后再保存。', 'warning');
    }
  } catch (error) {
    showToast(error.message || String(error), 'error');
  } finally {
    state.parsing = false;
    button.disabled = false;
    button.textContent = '识别并填表';
  }
}

async function saveSettings(event) {
  event.preventDefault();
  if (state.settingsSaving) return;
  state.settingsSaving = true;
  setSettingsError('');
  const ok = await saveSettingsFromForm();
  state.settingsSaving = false;
  if (!ok) return;
  try {
    await refresh();
  } catch {
    /* ignore */
  }
  closeModal('settingsModal');
  showToast('设置已保存', 'success');
}

async function testNotify() {
  setSettingsError('');
  const ok = await saveSettingsFromForm();
  if (!ok) return;
  const button = $('btnTestNotify');
  button.disabled = true;
  button.textContent = '发送中…';
  try {
    const result = await api('/api/settings/test_notify', { method: 'POST', body: {} });
    showTestResults(result.results || []);
    await refresh();
    const failed = (result.results || []).some((item) => !item.ok);
    showToast(failed ? '测试通知有失败项，详情看下面的结果。' : '测试通知已发出。', failed ? 'warning' : 'success');
  } catch (error) {
    setSettingsError(error.message || String(error));
  } finally {
    button.disabled = false;
    button.textContent = '发一条测试通知';
  }
}

/* --------------------------------------------------------------- listeners */

function bindEvents() {
  $('btnSettings').addEventListener('click', openSettingsModal);
  $('btnLogout').addEventListener('click', logout);
  $('btnChangePassword').addEventListener('click', changePassword);
  $('membersArea').addEventListener('click', (event) => {
    if (event.target.closest('#btnCopyInvite')) {
      copyInviteCode();
      return;
    }
    if (event.target.closest('#btnRotateInvite')) {
      rotateInviteCode();
      return;
    }
    const removeButton = event.target.closest('[data-member-remove]');
    if (removeButton) {
      removeMember(Number(removeButton.dataset.memberRemove), removeButton.dataset.memberName || '');
    }
  });
  $('btnAddTask').addEventListener('click', () => openTaskModal());
  $('btnOpenLogin').addEventListener('click', openLoginWindow);
  $('btnVerifyLogin').addEventListener('click', verifyLogin);
  $('btnCheckAll').addEventListener('click', checkAll);
  $('monitorToggle').addEventListener('click', toggleMonitor);
  $('btnEnableBrowserNotify').addEventListener('click', enableBrowserNotify);
  $('btnParse').addEventListener('click', parseDescription);
  $('taskForm').addEventListener('submit', saveTaskForm);
  $('settingsForm').addEventListener('submit', saveSettings);
  $('btnTestNotify').addEventListener('click', testNotify);
  $('feedSearch').addEventListener('input', (event) => {
    state.query = event.target.value;
    renderFeed();
  });
  $('feedSort').addEventListener('change', (event) => {
    state.sort = event.target.value;
    renderFeed();
  });
  $('btnReadAll').addEventListener('click', async () => {
    if (!state.data || state.data.stats.new === 0) {
      showToast('现在没有未读的新提醒。', 'info');
      return;
    }
    try {
      const result = await api('/api/hits/read-all', { method: 'POST', body: {} });
      await refresh();
      showToast(`已把 ${result.count} 条新提醒标为已看`, 'success');
    } catch (error) {
      showToast(error.message || String(error), 'error');
    }
  });

  document.addEventListener('click', async (event) => {
    const feedButton = event.target.closest('#feedTabs [data-feed]');
    if (feedButton) {
      setFeed(feedButton.dataset.feed);
      return;
    }
    const closeButton = event.target.closest('[data-close]');
    if (closeButton) {
      closeModal(closeButton.dataset.close);
      return;
    }
    const actionEl = event.target.closest('[data-action]');
    if (!actionEl) return;
    const action = actionEl.dataset.action;
    const id = actionEl.dataset.id;
    if (action === 'open-add-task') openTaskModal();
    else if (action === 'hit-status') await setHitStatus(Number(id), actionEl.dataset.status);
    else if (action === 'check-task') await checkTask(Number(id));
    else if (action === 'toggle-task') await toggleTask(Number(id));
    else if (action === 'edit-task') await editTask(Number(id));
    else if (action === 'delete-task') await deleteTask(Number(id));
  });

  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && state.modal) closeModal(state.modal);
  });

  document.addEventListener('pointerdown', ensureAudio, { passive: true });
}

async function bootstrap() {
  bindEvents();
  await refresh();
  window.setInterval(() => {
    if (!document.hidden) refresh();
  }, 3000);
  window.setInterval(() => {
    if (!document.hidden && state.data) {
      state.lastRenderedAt = 0;
      render();
    }
  }, 30000);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) refresh();
  });
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', bootstrap);
} else {
  bootstrap();
}
