/* GeoDetective · 提示词与原始返回（右侧抽屉）
 *
 * 为什么是抽屉而不是卡片内展开：演示时流程图要一直露着，展开会把下面的卡片
 * 顶出视口；抽屉钉在右侧，原图、结论、流程图都不动。
 *
 * 分工：trace.js 持有事件状态，按「一次调用一条」整理好传进来；这里只负责排版、
 * 等待秒表和「回放缓存」标记。两边都不重复解析事件，免得状态打架。
 *
 * shortcut: 原始返回是整段落地的，没有逐字流式；等 /responses 支持增量再说。
 * 等待期靠秒表说明「还在跑」，不是假装在输出。
 */
window.RawView = (function () {
  const TICK_MS = 250;
  // 拖动边界：太窄看不清原文，太宽就变回全屏；右侧留 64px 页面当提示
  const MIN_W = 320;
  const MAX_W = 920;
  const KEEP = 64;

  let shell = null;
  let titleEl = null;
  let cacheEl = null;
  let bodyEl = null;
  let listEl = null;
  let openId = null;
  let calls = [];
  let states = [];
  let ticker = null;

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, (c) =>
      ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }

  function ensure() {
    if (shell) return;
    shell = document.createElement('aside');
    shell.className = 'raw-drawer';
    shell.id = 'raw-drawer';
    shell.hidden = true;
    shell.innerHTML = '<div class="rw-grip" title="拖动改变宽度，双击复位"></div>'
      + '<div class="rw-head">'
      + '<b class="rw-title"></b>'
      + '<span class="rw-cache" hidden>缓存回放</span>'
      + '<button class="rw-close" type="button" title="关闭（Esc）">×</button>'
      + '</div><div class="rw-body"><div class="rw-list"></div></div>';
    document.body.appendChild(shell);
    titleEl = shell.querySelector('.rw-title');
    cacheEl = shell.querySelector('.rw-cache');
    bodyEl = shell.querySelector('.rw-body');
    listEl = shell.querySelector('.rw-list');
    shell.querySelector('.rw-close').addEventListener('click', close);
    attachDrag();
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') close();
    });
  }

  // 用 pointer 事件 + 抓取：拖到窗口外也不丢，松手即停
  function attachDrag() {
    const grip = shell.querySelector('.rw-grip');
    let dragging = false;
    let startX = 0;
    let startW = 0;

    function clamp(w) {
      const max = Math.max(MIN_W, Math.min(MAX_W, window.innerWidth - KEEP));
      return Math.min(max, Math.max(MIN_W, w));
    }

    grip.addEventListener('pointerdown', (e) => {
      dragging = true;
      startX = e.clientX;
      startW = shell.getBoundingClientRect().width;
      if (grip.setPointerCapture && e.pointerId != null) grip.setPointerCapture(e.pointerId);
      shell.classList.add('rw-drag');
      e.preventDefault();
    });
    grip.addEventListener('pointermove', (e) => {
      if (!dragging) return;
      shell.style.width = clamp(startW + (startX - e.clientX)) + 'px';
    });
    const stop = () => {
      dragging = false;
      shell.classList.remove('rw-drag');
    };
    grip.addEventListener('pointerup', stop);
    grip.addEventListener('pointercancel', stop);
    // 双击复位：拖乱了不用去找原宽度
    grip.addEventListener('dblclick', () => { shell.style.width = ''; });
  }

  function stateText(c) {
    if (c.raw) return '完成' + (c.ms != null ? ` · ${(c.ms / 1000).toFixed(1)}s` : '');
    if (c.pending) return '等待返回';
    return '没有返回';
  }

  function callHtml(c) {
    const parts = [];
    const waiting = !c.raw && c.pending;
    parts.push('<div class="rw-callhead">'
      + `<span class="rw-no">${c.n ? `调用 #${c.n}` : '原始返回'}</span>`
      + `<span class="rw-state${waiting ? ' wait' : ''}" data-n="${c.n}">${esc(stateText(c))}</span>`
      + '</div>');
    if (c.system) parts.push(`<div class="rw-label">系统提示</div><pre class="rw-pre">${esc(c.system)}</pre>`);
    if (c.user) parts.push(`<div class="rw-label">用户消息</div><pre class="rw-pre">${esc(c.user)}</pre>`);
    if (c.raw) {
      const cut = c.chars > c.raw.length ? `（前 ${c.raw.length} 字，共 ${c.chars} 字）` : '';
      parts.push(`<div class="rw-label">模型原始返回${cut}</div><pre class="rw-pre rw-out">${esc(c.raw)}</pre>`);
    } else if (waiting) {
      parts.push('<div class="rw-label">模型原始返回</div>'
        + '<p class="rw-empty">已发出，等模型返回…（秒表在走，不是卡住）</p>');
    }
    if (c.note) parts.push(`<p class="rw-empty">${esc(c.note)}</p>`);
    return `<div class="rw-call">${parts.join('')}</div>`;
  }

  function tick() {
    const now = Date.now();
    states.forEach((el) => {
      const n = Number(el.dataset && el.dataset.n);
      const c = calls.find((x) => x.n === n);
      if (!c || c.raw || !c.pending || !c.startedAt) return;
      el.textContent = `等待返回 · ${((now - c.startedAt) / 1000).toFixed(1)}s`;
    });
    const waiting = calls.some((c) => !c.raw && c.pending && c.startedAt);
    if (waiting && !ticker) ticker = setInterval(tick, TICK_MS);
    if (!waiting && ticker) {
      clearInterval(ticker);
      ticker = null;
    }
  }

  function render(data) {
    calls = data.calls || [];
    titleEl.textContent = data.title || '提示词与原始返回';
    cacheEl.hidden = !data.cached;
    // 用户往上翻看提示词时别把他拽回底部
    const atBottom = bodyEl.scrollHeight - bodyEl.scrollTop - bodyEl.clientHeight < 60;
    listEl.innerHTML = calls.length
      ? calls.map(callHtml).join('')
      : '<p class="rw-empty">这一步没有调用模型</p>';
    states = listEl.querySelectorAll ? Array.prototype.slice.call(listEl.querySelectorAll('.rw-state')) : [];
    if (atBottom) bodyEl.scrollTop = bodyEl.scrollHeight;
    tick();
  }

  function show(data) {
    if (!data || !data.calls || !data.calls.length) return;
    ensure();
    openId = data.id;
    shell.hidden = false;
    render(data);
  }

  function sync(data) {
    if (!shell || !openId || !data || data.id !== openId) return;
    render(data);
  }

  function close() {
    if (ticker) {
      clearInterval(ticker);
      ticker = null;
    }
    openId = null;
    if (shell) shell.hidden = true;
  }

  return { show, sync, close, current: () => openId };
})();