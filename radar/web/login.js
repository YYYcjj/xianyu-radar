const byId = (id) => document.getElementById(id);

function showPanel(name) {
  for (const id of ['loginPanel', 'setupPanel', 'registerPanel']) {
    byId(id).classList.toggle('hidden', id !== name);
  }
  const firstInput = byId(name).querySelector('input');
  if (firstInput) window.setTimeout(() => firstInput.focus(), 50);
}

function setMessage(id, text) {
  const box = byId(id);
  if (!text) {
    box.classList.add('hidden');
    box.textContent = '';
  } else {
    box.textContent = text;
    box.classList.remove('hidden');
  }
}

async function postJson(path, body) {
  const response = await fetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
    body: JSON.stringify(body),
  });
  let data = null;
  try {
    data = await response.json();
  } catch {
    throw new Error(`服务器返回异常（HTTP ${response.status}）`);
  }
  if (!response.ok || (data && data.ok === false)) {
    throw new Error((data && data.error) || `请求失败（HTTP ${response.status}）`);
  }
  return data;
}

function setSubmitting(button, pending, busyText, idleText) {
  button.disabled = pending;
  button.textContent = pending ? busyText : idleText;
}

async function submitCredentials(path, payload, errorId, button, busyText, idleText) {
  setMessage(errorId, '');
  setSubmitting(button, true, busyText, idleText);
  try {
    await postJson(path, payload);
    window.location.href = '/';
  } catch (error) {
    setMessage(errorId, error.message || String(error));
    setSubmitting(button, false, busyText, idleText);
  }
}

function bindForms() {
  byId('loginForm').addEventListener('submit', (event) => {
    event.preventDefault();
    const username = byId('loginUsername').value.trim();
    const password = byId('loginPassword').value;
    if (!username || !password) {
      setMessage('loginError', '请填写用户名和密码。');
      return;
    }
    submitCredentials(
      '/api/auth/login',
      { username, password },
      'loginError',
      byId('loginSubmit'),
      '正在登录…',
      '进入看板'
    );
  });

  byId('setupForm').addEventListener('submit', (event) => {
    event.preventDefault();
    const username = byId('setupUsername').value.trim();
    const password = byId('setupPassword').value;
    const password2 = byId('setupPassword2').value;
    if (!username || !password) {
      setMessage('setupError', '请填写管理员用户名和密码。');
      return;
    }
    if (password.length < 8) {
      setMessage('setupError', '密码至少 8 位。');
      return;
    }
    if (password !== password2) {
      setMessage('setupError', '两次输入的密码不一样。');
      return;
    }
    submitCredentials(
      '/api/auth/setup',
      { username, password },
      'setupError',
      byId('setupSubmit'),
      '正在创建…',
      '创建并进入看板'
    );
  });

  byId('registerForm').addEventListener('submit', (event) => {
    event.preventDefault();
    const username = byId('regUsername').value.trim();
    const password = byId('regPassword').value;
    const inviteCode = byId('regInvite').value.trim();
    if (!username || !password || !inviteCode) {
      setMessage('registerError', '请填写用户名、密码和邀请码。');
      return;
    }
    if (password.length < 8) {
      setMessage('registerError', '密码至少 8 位。');
      return;
    }
    submitCredentials(
      '/api/auth/register',
      { username, password, invite_code: inviteCode },
      'registerError',
      byId('registerSubmit'),
      '正在注册…',
      '注册并进入'
    );
  });

  byId('showRegister').addEventListener('click', () => {
    setMessage('registerError', '');
    showPanel('registerPanel');
  });
  byId('showLogin').addEventListener('click', () => {
    setMessage('loginError', '');
    showPanel('loginPanel');
  });
}

async function init() {
  bindForms();
  try {
    const response = await fetch('/api/auth/status', { headers: { Accept: 'application/json' } });
    const status = await response.json();
    if (!response.ok) throw new Error(status.error || '无法读取站点状态');
    if (status.authenticated) {
      window.location.replace('/');
      return;
    }
    byId('loadingPanel').classList.add('hidden');
    if (status.has_users) {
      showPanel('loginPanel');
    } else {
      showPanel('setupPanel');
    }
  } catch (error) {
    byId('loadingPanel').textContent = '无法读取站点状态：' + (error.message || error);
  }
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', init);
} else {
  init();
}
