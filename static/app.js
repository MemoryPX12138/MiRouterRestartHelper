/* 小米 Mesh 定时重启 · 设置面板前端
 * 纯原生 JS，无构建步骤、无第三方依赖。
 * 认证走 HttpOnly Cookie，所有写请求带 X-MMH 头防 CSRF。
 */

(() => {
  'use strict';

  const $ = (sel) => document.querySelector(sel);
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));

  // ═══════════════ HTTP ═══════════════
  async function api(path, { method = 'GET', body } = {}) {
    const headers = {};
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    if (method !== 'GET') headers['X-MMH'] = '1';

    const res = await fetch(path, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    let data = {};
    try { data = await res.json(); } catch { /* 忽略非 JSON 响应 */ }

    if (res.status === 401 && data.needs_login) {
      showAuth('login');
      throw new Error('登录已失效，请重新登录');
    }
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  // ═══════════════ 视图切换 ═══════════════
  function showAuth(mode) {
    $('#auth-view').hidden = false;
    $('#app-view').hidden = true;
    $('#modal-pwd').hidden = true;
    $('#form-login').hidden = mode !== 'login';
    $('#form-setup').hidden = mode !== 'setup';
    $('#auth-sub').textContent = mode === 'setup' ? '首次使用 · 创建管理员账号' : '请登录后使用';
    $('#auth-msg').textContent = '';
    const focus = mode === 'setup' ? '#setup-code' : '#login-user';
    setTimeout(() => $(focus)?.focus(), 50);
  }

  function showApp(username) {
    $('#auth-view').hidden = true;
    $('#app-view').hidden = false;
    $('#badge-user').textContent = '👤 ' + (username || '');
  }

  function authMsg(text) {
    $('#auth-msg').textContent = text;
  }

  // ═══════════════ 登录 / 首次设置 ═══════════════
  $('#form-login').addEventListener('submit', async (e) => {
    e.preventDefault();
    const btn = e.target.querySelector('button[type=submit]');
    btn.disabled = true;
    authMsg('登录中…');
    try {
      const res = await api('/api/login', {
        method: 'POST',
        body: { username: $('#login-user').value.trim(), password: $('#login-pwd').value },
      });
      $('#login-pwd').value = '';
      showApp(res.username);
      await loadAll();
    } catch (err) {
      authMsg(err.message);
    } finally {
      btn.disabled = false;
    }
  });

  $('#form-setup').addEventListener('submit', async (e) => {
    e.preventDefault();
    const btn = e.target.querySelector('button[type=submit]');
    if ($('#setup-pwd').value !== $('#setup-pwd2').value) {
      authMsg('两次输入的密码不一致');
      return;
    }
    btn.disabled = true;
    authMsg('创建中…');
    try {
      const res = await api('/api/setup', {
        method: 'POST',
        body: {
          setup_code: $('#setup-code').value.trim(),
          username: $('#setup-user').value.trim(),
          password: $('#setup-pwd').value,
        },
      });
      ['#setup-code', '#setup-user', '#setup-pwd', '#setup-pwd2'].forEach((s) => { $(s).value = ''; });
      showApp(res.username);
      await loadAll();
    } catch (err) {
      authMsg(err.message);
    } finally {
      btn.disabled = false;
    }
  });

  $('#btn-logout').addEventListener('click', async () => {
    try { await api('/api/logout', { method: 'POST', body: {} }); } catch { /* 忽略 */ }
    showAuth('login');
  });

  // ── 改面板密码 ──
  $('#btn-change-pwd').addEventListener('click', () => {
    $('#modal-pwd').hidden = false;
    $('#pwd-msg').textContent = '';
    $('#pwd-old').value = '';
    $('#pwd-new').value = '';
    setTimeout(() => $('#pwd-old').focus(), 50);
  });
  $('#pwd-cancel').addEventListener('click', () => { $('#modal-pwd').hidden = true; });
  $('#pwd-ok').addEventListener('click', async () => {
    const btn = $('#pwd-ok');
    btn.disabled = true;
    $('#pwd-msg').textContent = '';
    try {
      await api('/api/account/password', {
        method: 'POST',
        body: { old_password: $('#pwd-old').value, new_password: $('#pwd-new').value },
      });
      $('#pwd-old').value = '';
      $('#pwd-new').value = '';
      $('#modal-pwd').hidden = true;
      showAuth('login');
      authMsg('密码已修改，请用新密码重新登录。');
    } catch (err) {
      // api() 遇到 401 会自己跳登录页，这里不要再往已隐藏的弹窗里写字
      if (!$('#modal-pwd').hidden) $('#pwd-msg').textContent = err.message;
    } finally {
      btn.disabled = false;
    }
  });

  // ═══════════════ 状态 ═══════════════
  let nodes = [];          // 可编辑的设备列表（唯一数据源）
  let liveStatus = {};     // ip -> 探测结果
  let discovered = { devices: [], topology: {}, order: [], gateway: null };  // 最近一次扫描结果
  let polling = null;

  // ═══════════════ 渲染设备表 ═══════════════
  function renderNodes() {
    const body = $('#node-body');
    body.innerHTML = '';
    $('#node-empty').hidden = nodes.length > 0;

    nodes.forEach((node, index) => {
      const tr = document.createElement('tr');
      tr.dataset.ip = node.ip;
      tr.innerHTML = `
        <td class="muted">${index + 1}</td>
        <td>
          <input class="ip" type="text" value="${esc(node.ip)}" data-field="ip"
                 spellcheck="false" autocomplete="off">
          <span class="ip-note muted"></span>
        </td>
        <td><input type="text" value="${esc(node.name || '')}" data-field="name"
                   placeholder="例如：二楼子路由" autocomplete="off"></td>
        <td class="cell-model muted">—</td>
        <td class="cell-firmware muted">—</td>
        <td class="cell-algo">—</td>
        <td style="text-align:center">
          <input type="checkbox" data-field="gateway" ${node.gateway ? 'checked' : ''}>
        </td>
        <td>
          <div class="row-actions">
            <button class="icon-btn" data-act="up" title="上移">↑</button>
            <button class="icon-btn" data-act="down" title="下移">↓</button>
            <button class="icon-btn" data-act="reboot" title="只重启这一台">重启</button>
            <button class="icon-btn danger" data-act="del" title="删除">✕</button>
          </div>
        </td>`;
      body.appendChild(tr);
    });
    paintStatus();
  }

  function paintStatus() {
    document.querySelectorAll('#node-body tr').forEach((tr) => {
      const info = liveStatus[tr.dataset.ip];
      const modelCell = tr.querySelector('.cell-model');
      const fwCell = tr.querySelector('.cell-firmware');
      const algoCell = tr.querySelector('.cell-algo');
      if (!info) {
        modelCell.innerHTML = '<span class="dot off"></span>未探测';
        fwCell.textContent = '—';
        algoCell.innerHTML = '—';
        return;
      }
      const note = tr.querySelector('.ip-note');
      if (note) {
        if (info.ip_moved && info.current_ip) {
          note.textContent = `现在 ${info.current_ip}`;
          note.className = 'ip-note chip sha1';
          note.title = 'DHCP 重新分配了地址。点「预检设备」或「扫描网段」可自动修正配置。';
        } else {
          note.textContent = '';
          note.className = 'ip-note muted';
        }
      }
      if (!info.online) {
        modelCell.innerHTML = '<span class="dot bad"></span><span class="muted">离线</span>';
        fwCell.textContent = '—';
        algoCell.innerHTML = '—';
        return;
      }
      modelCell.innerHTML = `<span class="dot on"></span>${esc(info.model || '?')}`;
      fwCell.textContent = info.firmware || '?';
      const algo = info.algorithm || '?';
      algoCell.innerHTML = `<span class="chip ${algo === 'SHA1' ? 'sha1' : ''}">${esc(algo)}</span>`;
    });
  }

  // ═══════════════ 顶栏徽标 ═══════════════
  function paintBadges(status) {
    const online = status.online ?? 0;
    const total = status.total ?? 0;
    const bOnline = $('#badge-online');
    bOnline.textContent = `${online}/${total} 在线`;
    bOnline.className = 'badge ' + (total && online === total ? 'ok' : online ? 'warn' : 'bad');

    $('#badge-schedule').textContent = `每天 ${status.schedule || '—'}`;

    const timer = status.timer || {};
    const bTimer = $('#badge-timer');
    if (timer.installed) {
      const next = timer.next ? new Date(timer.next).toLocaleString('zh-CN', { hour12: false }) : '—';
      // 区分内置调度器（Docker）和 systemd 定时器，避免用户以为没生效
      const kind = timer.source === 'builtin' ? '内置调度' : '定时器';
      bTimer.textContent = `${kind} · 下次 ${next}`;
      bTimer.className = 'badge ok';
      bTimer.title = timer.source === 'builtin'
        ? '由 panel.py --schedule 提供的进程内调度器（容器里没有 systemd）'
        : '由系统 systemd timer 驱动';
    } else {
      bTimer.textContent = '定时器未安装';
      bTimer.className = 'badge warn';
    }

    const bPwd = $('#badge-pwd');
    bPwd.textContent = status.router_password_set ? '路由器密码已设' : '路由器密码未设';
    bPwd.className = 'badge ' + (status.router_password_set ? 'ok' : 'bad');
  }

  // ═══════════════ 加载 ═══════════════
  async function loadConfig() {
    const cfg = await api('/api/config');
    nodes = (cfg.nodes || []).map((n) => ({ ip: n.ip, name: n.name || '', gateway: !!n.gateway }));
    $('#in-schedule').value = cfg.schedule || '06:00';
    $('#in-driver').value = cfg.notify?.driver || 'fnos';
    $('#in-on-success').checked = cfg.notify?.on_success !== false;
    $('#in-on-failure').checked = cfg.notify?.on_failure !== false;
    $('#in-webhook').value = cfg.notify?.webhook_url || '';
    $('#footer-path').textContent = cfg.config_path || '';
    syncDriverUI();
    renderNodes();
    return cfg;
  }

  async function loadStatus() {
    try {
      const status = await api('/api/status');
      liveStatus = {};
      (status.nodes || []).forEach((n) => { liveStatus[n.ip] = n; });
      paintBadges(status);
      paintStatus();
      setBusy(!!status.busy);
    } catch (err) {
      console.error(err);
      $('#badge-online').textContent = '探测失败';
      $('#badge-online').className = 'badge bad';
    }
  }

  async function loadLog() {
    try {
      const { lines } = await api('/api/log?lines=300');
      $('#file-log').textContent = lines.length ? lines.join('\n') : '（暂无日志）';
      $('#file-log').scrollTop = $('#file-log').scrollHeight;
    } catch (err) {
      $('#file-log').textContent = '读取日志失败：' + err.message;
    }
  }

  async function loadAll() {
    try {
      await loadConfig();
      await loadStatus();
      await loadLog();
    } catch (err) {
      alert('加载失败：' + err.message);
    }
  }

  // ═══════════════ 交互：设备表 ═══════════════
  $('#node-body').addEventListener('input', (e) => {
    const tr = e.target.closest('tr');
    if (!tr) return;
    const index = [...tr.parentNode.children].indexOf(tr);
    const field = e.target.dataset.field;
    if (!field || index < 0) return;
    if (field === 'gateway') nodes[index].gateway = e.target.checked;
    else nodes[index][field] = e.target.value;
    if (field === 'ip') tr.dataset.ip = e.target.value;
  });

  $('#node-body').addEventListener('click', async (e) => {
    const btn = e.target.closest('button[data-act]');
    if (!btn) return;
    const tr = btn.closest('tr');
    const index = [...tr.parentNode.children].indexOf(tr);
    const act = btn.dataset.act;

    if (act === 'up' && index > 0) {
      [nodes[index - 1], nodes[index]] = [nodes[index], nodes[index - 1]];
      renderNodes();
    } else if (act === 'down' && index < nodes.length - 1) {
      [nodes[index + 1], nodes[index]] = [nodes[index], nodes[index + 1]];
      renderNodes();
    } else if (act === 'del') {
      if (!confirm(`删除设备 ${nodes[index].ip}？\n（只是从配置里移除，不会重启它）`)) return;
      nodes.splice(index, 1);
      renderNodes();
    } else if (act === 'reboot') {
      const node = nodes[index];
      const label = `${node.name || ''} ${node.ip}`.trim();
      if (!confirm(`只重启这一台：\n\n${label}\n\n它会在几秒后掉线，1~3 分钟后自动回线。继续？`)) return;
      await runJob('reboot', { only: [node.ip] });
    }
  });

  $('#btn-add').addEventListener('click', () => {
    nodes.push({ ip: '', name: '', gateway: false });
    renderNodes();
    const rows = document.querySelectorAll('#node-body tr');
    rows[rows.length - 1]?.querySelector('input[data-field="ip"]')?.focus();
  });

  $('#btn-sort').addEventListener('click', () => {
    const key = (ip) => ip.split('.').map((x) => String(x).padStart(3, '0')).join('.');
    nodes.sort((a, b) => key(a.ip).localeCompare(key(b.ip)));
    renderNodes();
  });

  // ═══════════════ 交互：网段扫描 ═══════════════
  function renderDiscovered() {
    const box = $('#discover-box');
    const body = $('#discover-body');
    const devices = discovered.devices || [];
    if (!devices.length) {
      box.hidden = true;
      return;
    }
    const known = new Set(nodes.map((n) => n.ip));
    const fresh = devices.filter((d) => !known.has(d.ip));
    const topo = discovered.topology || {};
    $('#discover-summary').textContent = Object.keys(topo).length
      ? `共 ${devices.length} 台，${fresh.length} 台未加入 · 已解析 mesh 拓扑`
      : `共 ${devices.length} 台，${fresh.length} 台未加入 · 未解析拓扑（需路由器密码）`;

    body.innerHTML = '';
    devices.forEach((item) => {
      const isKnown = known.has(item.ip);
      const info = topo[item.ip];
      const parent = item.gateway ? '—' : (info ? info.parent : '?');
      const depth = item.gateway ? '网关' : (info ? `第 ${info.depth} 层` : '?');
      const tr = document.createElement('tr');
      if (isKnown) tr.className = 'is-known';
      tr.innerHTML = `
        <td><input type="checkbox" data-ip="${esc(item.ip)}"
                   ${isKnown ? 'disabled' : 'checked'}></td>
        <td><span class="mono">${esc(item.ip)}</span></td>
        <td>${esc(item.name)}${item.gateway ? ' <span class="chip">网关</span>' : ''}</td>
        <td class="mono muted">${esc(parent)}</td>
        <td class="muted">${esc(depth)}</td>
        <td class="muted">${esc(item.firmware || '?')}</td>
        <td><span class="chip ${item.algorithm === 'SHA1' ? 'sha1' : ''}">${esc(item.algorithm)}</span></td>
        <td class="muted">${isKnown ? '已在配置' : '★ 新发现'}</td>`;
      body.appendChild(tr);
    });
    box.hidden = false;
  }

  $('#btn-discover').addEventListener('click', async () => {
    $('#btn-discover').disabled = true;
    try {
      await runJob('discover');
    } finally {
      $('#btn-discover').disabled = false;
    }
  });

  $('#btn-discover-close').addEventListener('click', () => {
    $('#discover-box').hidden = true;
    discovered = { devices: [], topology: {}, order: [], gateway: null };
  });

  // 按 mesh 上下级关系重排：深的先重启、浅的后重启、网关最后
  $('#btn-discover-sort').addEventListener('click', () => {
    const order = discovered.order || [];
    if (!order.length) {
      alert('没有拓扑信息。需要先填好「路由器管理密码」，扫描时才能读出上下级关系。');
      return;
    }
    const rank = new Map(order.map((ip, i) => [ip, i]));
    nodes.sort((x, y) => {
      const rx = rank.has(x.ip) ? rank.get(x.ip) : 9999;
      const ry = rank.has(y.ip) ? rank.get(y.ip) : 9999;
      return rx - ry;
    });
    const gw = discovered.gateway;
    if (gw) nodes.forEach((n) => { n.gateway = (n.ip === gw); });
    renderNodes();
    const state = $('#save-state');
    state.textContent = '已按拓扑排序，记得点「保存设置」';
    setTimeout(() => { state.textContent = ''; }, 8000);
  });

  $('#btn-discover-add').addEventListener('click', () => {
    const known = new Set(nodes.map((n) => n.ip));
    const picked = [...document.querySelectorAll('#discover-body input[type=checkbox]')]
      .filter((cb) => cb.checked && !cb.disabled)
      .map((cb) => cb.dataset.ip);
    if (!picked.length) {
      alert('没有勾选任何设备');
      return;
    }
    let added = 0;
    (discovered.devices || []).forEach((item) => {
      if (!picked.includes(item.ip) || known.has(item.ip)) return;
      nodes.push({ ip: item.ip, name: item.name, gateway: !!item.gateway });
      known.add(item.ip);
      added += 1;
    });
    renderNodes();
    renderDiscovered();
    if (added) {
      const state = $('#save-state');
      state.textContent = `已加入 ${added} 台，记得点「保存设置」`;
      setTimeout(() => { state.textContent = ''; }, 8000);
    }
  });

  // ═══════════════ 交互：设置 ═══════════════
  function syncDriverUI() {
    $('#field-webhook').hidden = $('#in-driver').value !== 'webhook';
  }
  $('#in-driver').addEventListener('change', syncDriverUI);

  $('#btn-save').addEventListener('click', async () => {
    const state = $('#save-state');
    state.textContent = '保存中…';
    try {
      await api('/api/config', {
        method: 'POST',
        body: {
          schedule: $('#in-schedule').value,
          nodes: nodes.map((n) => ({ ip: n.ip.trim(), name: n.name.trim(), gateway: !!n.gateway })),
          notify: {
            driver: $('#in-driver').value,
            on_success: $('#in-on-success').checked,
            on_failure: $('#in-on-failure').checked,
            webhook_url: $('#in-webhook').value.trim(),
          },
        },
      });
      state.textContent = '✓ 已保存';
      await loadConfig();
      await loadStatus();
      setTimeout(() => { state.textContent = ''; }, 3000);
    } catch (err) {
      state.textContent = '✗ ' + err.message;
    }
  });

  $('#btn-save-pwd').addEventListener('click', async () => {
    const input = $('#in-password');
    if (!input.value) return;
    const state = $('#save-state');
    try {
      await api('/api/router-password', {
        method: 'POST',
        body: { password: input.value },
      });
      input.value = '';
      state.textContent = '✓ 路由器密码已保存';
      await loadStatus();
      setTimeout(() => { state.textContent = ''; }, 3000);
    } catch (err) {
      state.textContent = '✗ ' + err.message;
    }
  });

  // ═══════════════ 交互：任务 ═══════════════
  const RUN_LABELS = {
    'probe': '预检设备',
    'dry-run': '试登录',
    'notify-test': '测试通知',
    'install-timer': '安装定时器',
    'reboot': '重启路由',
    'discover': '扫描网段',
  };

  function setBusy(busy) {
    // 单台重启按钮也要一起禁用：否则一个任务在跑的时候还能再点，只会收到 409
    document.querySelectorAll('[data-run], #btn-reboot-all, #btn-save, #node-body button[data-act="reboot"]')
      .forEach((b) => { b.disabled = !!busy; });
  }

  document.querySelectorAll('[data-run]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const kind = btn.dataset.run;
      if (kind === 'reboot') {
        if (!confirm(`⚠️ 即将重启全部 ${nodes.length} 台设备\n\n全家会断网约 2~3 分钟。\n\n确定现在执行？`)) return;
        if (prompt('请输入「重启」两个字确认：') !== '重启') {
          alert('已取消');
          return;
        }
      }
      await runJob(kind);
    });
  });

  async function runJob(kind, params = {}) {
    try {
      const { job } = await api(`/api/run/${kind}`, { method: 'POST', body: params });
      showJob(job, kind);
      pollJob(job);
    } catch (err) {
      alert('启动失败：' + err.message);
    }
  }

  function showJob(jobId, kind) {
    $('#card-job').hidden = false;
    $('#job-kind').textContent = RUN_LABELS[kind] || kind;
    $('#job-log').textContent = '';
    $('#job-dot').className = 'status-dot running';
    $('#job-state').textContent = '执行中…';
    $('#card-job').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  }

  function pollJob(jobId) {
    clearInterval(polling);
    setBusy(true);
    polling = setInterval(async () => {
      try {
        const job = await api(`/api/job/${jobId}`);
        $('#job-log').textContent = (job.lines || []).join('\n');
        $('#job-log').scrollTop = $('#job-log').scrollHeight;
        $('#job-state').textContent = `${job.status} · ${job.elapsed}s`;

        if (job.status !== 'running') {
          clearInterval(polling);
          polling = null;
          setBusy(false);
          $('#job-dot').className = 'status-dot ' + job.status;
          if (job.kind === 'discover') {
            discovered = job.data || { devices: [], topology: {}, order: [], gateway: null };
            if (!discovered.devices) discovered = { devices: [], topology: {}, order: [], gateway: null };
            renderDiscovered();
          }
          await loadStatus();
          await loadLog();
        }
      } catch (err) {
        clearInterval(polling);
        polling = null;
        setBusy(false);
        $('#job-state').textContent = '轮询失败：' + err.message;
      }
    }, 1000);
  }

  $('#btn-log-refresh').addEventListener('click', loadLog);
  $('#btn-refresh').addEventListener('click', async () => {
    await loadStatus();
    await loadLog();
  });

  // ═══════════════ 启动 ═══════════════
  (async () => {
    try {
      const session = await (await fetch('/api/session')).json();
      if (session.needs_setup) {
        showAuth('setup');
        return;
      }
      if (!session.authenticated) {
        showAuth('login');
        return;
      }
      showApp(session.username);
      await loadAll();
    } catch (err) {
      showAuth('login');
      authMsg('无法连接面板服务：' + err.message);
    }
  })();
})();
