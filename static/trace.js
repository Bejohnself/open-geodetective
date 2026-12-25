/* GeoDetective · 全量执行图
 *
 * 画的是流程图，不是日志列表：节点是代码里的步骤，箭头是真实的控制流，
 * 没走到的分支照样画出来（灰虚线 + 未走），说明另有一条路。
 *
 * - 布局：CSS Grid 一行三个，奇数行反向，走出 S 形；窄屏自动降成两列、一列
 * - 每个节点常显：输入、输出、关键数字、设计意图一句话
 * - 折叠两层：细则与判断 → 完整提示词与原始返回（点开进右侧抽屉，不挤占流程图）
 * - 骨架写死，运行时只填事实、给边走色
 *
 * 卡片交给 Grid 排版，只由浏览器算高度：手工绝对定位时卡片高度是写死的，
 * 展开的折叠层会被下一行的卡片盖住，看起来就是"点了没反应"。
 */
window.TraceView = (function () {
  const NODES = [
    { id: 'prep', no: '01', name: '预处理', sub: '摆正 · 缩放 · 压 JPEG',
      io: ['原始图片字节', 'data URL（JPEG q88）'],
      fail: '图片无法解码 → 整条流程中止' },
    { id: 'exif', no: '02', name: 'EXIF', sub: '时间 · 相机 · GPS',
      io: ['原图字节', '时间 / 机型 / GPS 事实'],
      fail: '读不到 → 静默跳过，不影响主流程' },
    { id: 'ocr', no: '03', name: 'OCR', sub: '云端识别 · 招牌文字（弱线索）',
      io: ['原图字节（不缩放）', '文字行 + 文字圈'],
      fail: '超时 / 限流 / 未配置 → 降级为纯视觉' },
    { id: 'observe', no: '04', name: '观察', sub: '只看画面 · 线索 + 框 + 纬度带', calls: '1 次',
      io: ['缩图（data URL）', '线索列表 + 位置框 + 纬度带，不含任何地点'],
      fail: 'JSON 非法 → 续一次「只要 JSON」，仍失败则中止' },
    { id: 'search', no: '05', name: '检索', sub: '把线索翻成检索词 · 只找来源', calls: '1 次',
      io: ['线索清单 + EXIF / OCR', '检索词 + 工具真实返回的来源'],
      fail: '检索关 / 不可达 → 整段跳过，推断只剩画面' },
    { id: 'infer', no: '06', name: '推断', sub: '只读证据 · 不给工具', calls: '1 次',
      io: ['线索 + 上一步的来源（不重传图）', 'top3 + 证伪条件 + 最像的对手'],
      fail: 'JSON 非法 → 续一次「只要 JSON」，仍失败则中止' },
    { id: 'gate', no: '07', name: '判定门', sub: '要不要进证伪循环 · 纯本地规则', gate: true,
      io: ['推断 JSON + 配置', '进循环，或直接汇总'],
      fail: '不调模型，不会失败' },
    { id: 'zoom', no: '08', name: '检索证伪', sub: '每轮一条 falsifier + 引用校验', calls: '每轮 1 次',
      io: ['一条证伪条件 + 上文（不重传图）', '判定 + 采信 / 丢弃的引用'],
      fail: '调用失败 / 搜索不可达 → 保留结论，标 warn 收尾' },
    { id: 'verify', no: '09', name: '证伪结论', sub: '本地汇总 · 每条落到 survived/falsified',
      io: ['各轮判定', '台账 + 是否被推翻'],
      fail: '循环没跑 → 标跳过，不假装有结论' },
    { id: 'final', no: '10', name: '汇总', sub: '排序 · clamp · 车牌降权',
      io: ['最新的那份 JSON', '排序后的 top3 + 警告'],
      fail: '没有任何候选 → 报错' },
  ];
  const NODE = Object.fromEntries(NODES.map((n) => [n.id, n]));
  const CHAIN = NODES.map((n) => n.id);

  // 端口只列真的会发出来的分支：后端 gate 只发 model（进循环）与 skip（跳过），
  // 留一条永远亮不起来的端口，观众会以为流程少走了一步
  const GATE_PORTS = [
    { kind: 'model', to: 'zoom', label: '有证伪条件 → 进循环' },
    { kind: 'skip', to: 'final', label: '无证伪条件 / 检索关 / 预算 0 → 跳过' },
  ];

  // 中止不是节点：卡片上写「流程中止」，别把裸 id abort 甩给观众
  const TERMINAL = { abort: '流程中止' };

  const STATUS_TEXT = {
    idle: '待执行', start: '进行中', done: '完成',
    skip: '跳过', warn: '回退', error: '失败',
  };

  // 卡片里只放预览：全文去右侧抽屉看，否则每次事件重建卡片都要重排上万字
  const RAW_PREVIEW = 300;

  let root = null;
  let grid = null;
  let svg = null;
  let st = {};
  // 旧 trace 里只有一份全局 raw（按节点 id 存），新 trace 按调用号存在 s.raws
  let raws = {};
  let rawnotes = {};
  // 刚走完的节点：先画一条流光沿出边滑到下一框，动画跑完就撤掉
  let flash = {};
  const flashTimers = {};
  const FLOW_MS = 900;
  let dom = {};
  let follow = true;
  let replaying = false;
  let cached = false;
  let pending = false;
  let dirty = new Set();

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, (c) =>
      ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }

  function blank() {
    return {
      status: 'idle', ms: null, facts: [], decisions: [], notes: [],
      calls: {}, prompts: {}, raws: {}, branches: {}, fallbacks: [], retries: [], err: '',
    };
  }

  /* ---------------- 骨架 ---------------- */

  function build() {
    if (!root) return;
    root.innerHTML = '';
    dom = {};

    grid = document.createElement('div');
    grid.className = 'flow-grid';

    svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('class', 'flow-edges');
    svg.innerHTML = `<defs>
      <marker id="farrow-on" viewBox="0 0 8 8" refX="8" refY="4" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L8,4 L0,8 z" fill="#3ddc97"/></marker>
      <marker id="farrow-off" viewBox="0 0 8 8" refX="8" refY="4" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L8,4 L0,8 z" fill="#2c3a4c"/></marker>
      <marker id="farrow-warn" viewBox="0 0 8 8" refX="8" refY="4" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L8,4 L0,8 z" fill="#e0a54a"/></marker>
      <marker id="farrow-err" viewBox="0 0 8 8" refX="8" refY="4" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L8,4 L0,8 z" fill="#b4453f"/></marker>
      <marker id="farrow-loop" viewBox="0 0 8 8" refX="8" refY="4" markerWidth="4.2" markerHeight="4.2" orient="auto"><path d="M0,0 L8,4 L0,8 z" fill="#3ddc97"/></marker>
    </defs><g class="flanes"></g>`;
    grid.appendChild(svg);

    NODES.forEach((n) => {
      const el = document.createElement('article');
      el.className = 'fnode st-idle';
      el.dataset.id = n.id;
      grid.appendChild(el);
      dom[n.id] = { el };
    });

    root.appendChild(grid);

    // 图上没有的两件事，用一行小字说清，别让观众以为漏画了：
    // 缓存回放看起来和真跑一模一样，地标识别是另一条按钮触发的链路
    dom.cache = document.createElement('div');
    dom.cache.className = 'fcache';
    dom.cache.hidden = !cached;
    dom.cache.textContent = '回放缓存：本次没有调用模型，节点状态来自上一次的分析';
    root.appendChild(dom.cache);

    dom.hint = document.createElement('div');
    dom.hint.className = 'fhint';
    dom.hint.textContent = '地标识别是标题栏按钮触发的一次独立调用，不在这条链上';
    root.appendChild(dom.hint);
  }

  /* ---------------- 事件 -> 状态 ---------------- */

  function apply(ev) {
    const s = st[ev.id];
    if (!s) return;

    if (ev.ev === 'stage') {
      s.status = ev.state;
      if (ev.ms != null) s.ms = ev.ms;
      if (ev.message) s.err = ev.message;
      if (ev.state === 'start') s.err = '';
    } else if (ev.ev === 'detail') {
      (ev.facts || []).forEach(([k, v]) => {
        const hit = s.facts.find((f) => f[0] === k);
        if (hit) hit[1] = v;
        else s.facts.push([k, v]);
      });
    } else if (ev.ev === 'note') {
      if (ev.text && s.notes.indexOf(ev.text) < 0) s.notes.push(ev.text);
    } else if (ev.ev === 'prompt') {
      s.prompts[ev.n] = { system: ev.system || '', user: ev.user || '' };
    } else if (ev.ev === 'call') {
      s.calls[ev.n] = Object.assign(s.calls[ev.n] || {}, ev);
      // 只在发出时记一次本地时间：抽屉的等待秒表从这里起算
      if (ev.phase === 'start') s.calls[ev.n].t0 = Date.now();
    } else if (ev.ev === 'raw') {
      s.raws[ev.n] = { text: ev.text || '', chars: ev.chars || 0 };
    } else if (ev.ev === 'decision') {
      const hit = s.decisions.find((d) => d.key === ev.key);
      const item = { key: ev.key, q: ev.q, value: ev.value, ok: ev.ok };
      if (hit) Object.assign(hit, item);
      else s.decisions.push(item);
    } else if (ev.ev === 'branch') {
      s.branches[ev.kind] = { to: ev.to, label: ev.label };
    } else if (ev.ev === 'fallback') {
      if (!s.fallbacks.some((f) => f.to === ev.to && f.reason === ev.reason)) {
        s.fallbacks.push({ to: ev.to, reason: ev.reason });
      }
    } else if (ev.ev === 'retry') {
      if (!s.retries.some((r) => r.attempt === ev.attempt && r.reason === ev.reason)) {
        s.retries.push(ev);
      }
    } else {
      return;
    }

    // 抽屉正开着这个节点时跟着更新：等待 → 完成 → 原文
    syncRaw(ev.id);

    // 只有实时跑才有"流动"可言：回放/缓存命中时不该满屏同时闪光
    if (!replaying && ev.ev === 'stage'
        && ['done', 'skip', 'warn', 'error'].indexOf(ev.state) >= 0) {
      flash[ev.id] = true;
      clearTimeout(flashTimers[ev.id]);
      flashTimers[ev.id] = setTimeout(() => {
        flash[ev.id] = false;
        schedule(ev.id);
      }, FLOW_MS);
    }

    schedule(ev.id);
    if (ev.ev === 'stage' && ev.state === 'start') focus(ev.id);
  }

  /* ---------------- 渲染：卡片 ---------------- */

  function statText(s) {
    let txt = STATUS_TEXT[s.status] || s.status;
    if (s.ms != null && s.ms >= 100 && ['done', 'warn', 'error'].indexOf(s.status) >= 0) {
      txt += ` · ${(s.ms / 1000).toFixed(1)}s`;
    }
    return txt;
  }

  function renderCard(id) {
    const n = NODE[id];
    const s = st[id];
    const d = dom[id];
    if (!d || !s) return;

    d.el.className = 'fnode st-' + s.status + (n.gate ? ' gate' : '');

    const open = {};
    d.el.querySelectorAll('details').forEach((x) => {
      if (x.open) open[x.className] = true;
    });

    // 卡片头只放预览：超长的证据在展开层里是全文，这里截短加省略号，别撑破卡片
    const chips = s.facts.slice(0, 3).map(([k, v]) =>
      `<span class="fchip"><b>${esc(k)}</b>${esc(clip(v, 120))}</span>`).join('');

    const notes = s.notes.map((t) => `<div class="fnote">${esc(t)}</div>`).join('');
    const toolTags = callTools(s);

    const ports = n.gate ? `<div class="fports">` + GATE_PORTS.map((p) => {
      const taken = !!s.branches[p.kind];
      const label = taken ? s.branches[p.kind].label : p.label;
      return `<div class="fport ${taken ? 'on ' + p.kind : 'off'}">
                <i></i><span>${esc(label)}</span><em>${taken ? '已走' : '未走'}</em>
              </div>`;
    }).join('') + `</div>` : '';

    const branchRows = !n.gate && Object.keys(s.branches).length
      ? '<div class="fports">' + Object.keys(s.branches).map((k) => {
        const br = s.branches[k];
        const to = NODE[br.to] ? NODE[br.to].name : (TERMINAL[br.to] || br.to);
        return `<div class="fport on ${k}"><i></i><span>${esc(br.label)} → ${esc(to)}</span><em>已走</em></div>`;
      }).join('') + '</div>'
      : '';

    d.el.innerHTML = `
      <div class="fhead">
        <span class="fno">${n.no}</span>
        <span class="fname">${esc(n.name)}</span>
        ${n.calls ? `<span class="fcall">调用 ${n.calls}</span>` : ''}
        <span class="fstat">${esc(statText(s))}</span>
      </div>
      <div class="fsub">${esc(n.sub)}</div>
      ${toolTags.length ? `<div class="ftools">${toolTags.map((t) => `<span class="ftool">${esc(t)}</span>`).join('')}</div>` : ''}
      <div class="fio">
        <div><i>输入</i><span>${esc(n.io[0])}</span></div>
        <div><i>输出</i><span>${esc(n.io[1])}</span></div>
      </div>
      ${chips ? `<div class="fchips">${chips}</div>` : ''}
      ${notes}
      ${ports}${branchRows}
      ${s.err ? `<div class="ferr">${esc(s.err)} · 流程中止</div>`
        : (s.status === 'idle' ? `<div class="ffail">失败时：${esc(n.fail)}</div>` : '')}
      ${moreBody(id, s)}
      ${promptBody(id, s)}
    `;
    // 事件一到就重建卡片，用户正展开的那层不能被合上
    d.el.querySelectorAll('details').forEach((x) => {
      if (open[x.className]) x.open = true;
    });
  }

  function callTools(s) {
    const seen = [];
    Object.keys(s.calls).map(Number).sort((a, b) => a - b).forEach((k) => {
      const tools = s.calls[k].tools;
      if (!Array.isArray(tools)) return;
      tools.forEach((t) => { if (t && seen.indexOf(t) < 0) seen.push(t); });
    });
    return seen;
  }

  function moreBody(id, s) {
    const n = NODE[id];
    const out = [];

    Object.keys(s.calls).map(Number).sort((a, b) => a - b).forEach((k) => {
      const c = s.calls[k];
      if (c.phase === 'start') {
        out.push(`<div class="fcallrow live">调用 #${k} · 发出中…${c.mocked ? ' · MOCK' : ''}</div>`);
        return;
      }
      const bits = [`调用 #${k}`, `${((c.ms || 0) / 1000).toFixed(1)}s`];
      if (c.model) bits.push(c.model);
      if (Array.isArray(c.tools) && c.tools.length) bits.push(c.tools.join(' + '));
      if (c.mocked) bits.push('MOCK');
      else if (c.retries) bits.push(`${c.retries} 次重试`);
      else if (c.attempts) bits.push(`${c.attempts} 次 HTTP`);
      const statuses = (c.statuses || []).join(' → ');
      if (statuses) bits.push(statuses);
      out.push(`<div class="fcallrow">${esc(bits.join(' · '))}</div>`);
    });

    if (s.facts.length) {
      out.push('<div class="ffacts">' + s.facts.map(([k, v]) =>
        `<div class="ff"><span>${esc(k)}</span><div>${esc(v)}</div></div>`).join('') + '</div>');
    }

    if (s.decisions.length) {
      out.push('<div class="fdecs">' + s.decisions.map((d) =>
        `<div class="fdec ${d.ok ? 'ok' : 'no'}"><span>${esc(d.q)}</span><b>${esc(d.value)}</b></div>`
      ).join('') + '</div>');
    }

    if (s.status !== 'idle' && !s.err) {
      out.push(`<div class="ffail">失败时：${esc(n.fail)}</div>`);
    }

    if (s.retries.length) {
      out.push('<div class="fside-h">重试</div>' + s.retries.map((r) =>
        `<div class="fretry">第 ${r.attempt} 次 · ${esc(r.reason)} · 等 ${r.wait}s</div>`).join(''));
    }

    if (s.fallbacks.length) {
      out.push('<div class="fside-h warn">回退</div>' + s.fallbacks.map((f) =>
        `<div class="ffb">↩ 回到 ${esc(NODE[f.to] ? NODE[f.to].name : f.to)}：${esc(f.reason)}</div>`).join(''));
    }

    if (!out.length) return '';
    return `<details class="fmore"><summary>细节 · 判断 · 调用</summary><div class="fmore-b">${out.join('')}</div></details>`;
  }

  function promptBody(id, s) {
    const ns = Object.keys(s.prompts).map(Number).sort((a, b) => a - b);
    const chunks = [];
    ns.forEach((k) => {
      const p = s.prompts[k];
      if (p.system) chunks.push(`<b>调用 #${k} · 系统提示</b>\n${esc(p.system)}`);
      if (p.user) chunks.push(`<b>调用 #${k} · 用户消息</b>\n${esc(p.user)}`);
      const r = s.raws[k];
      if (!r || !r.text) return;
      const cut = r.chars > r.text.length
        ? `\n…上面只是前 ${r.text.length} 字，原始返回共 ${r.chars} 字，全文点开右侧看`
        : '\n全文点开右侧看';
      chunks.push(`<b>调用 #${k} · 模型原始返回</b>\n${esc(clip(r.text, RAW_PREVIEW))}${esc(cut)}`);
    });
    // 旧 trace 只有一份全局 raw：没有按调用分开的 raw 事件时才退回它
    const perCall = ns.some((k) => s.raws[k] && s.raws[k].text);
    if (!chunks.length) {
      const compact = firstCompact(s);
      if (compact) chunks.push(`<b>提示词开头（旧版 trace 只存了前 240 字）</b>\n${esc(compact)}…`);
    }
    const legacy = raws[id] || '';
    if (!perCall && legacy) {
      const cut = rawnotes[id] ? `\n\n${rawnotes[id]}` : '';
      chunks.push(`<b>模型原始返回</b>\n${esc(legacy)}${esc(cut)}`);
    }
    if (!chunks.length) return '';
    return `<details class="fprompt"><summary>提示词与原始返回 · 侧栏看全文</summary><pre class="fpre">${chunks.join('\n\n')}</pre></details>`;
  }

  function firstCompact(s) {
    const n = Object.keys(s.calls).map(Number).sort((a, b) => a - b)[0];
    return n ? (s.calls[n].prompt || '') : '';
  }

  /* ---------------- 抽屉：提示词与原始返回 ---------------- */

  // 整理成「一次调用一条」交给 rawview.js：它只管排版与计时，不再解析事件
  function drawerData(id) {
    const s = st[id];
    if (!s) return null;
    const meta = NODE[id];
    const title = (meta ? meta.name + ' · ' : '') + '提示词与原始返回';
    const ns = Object.keys(s.prompts).map(Number).sort((a, b) => a - b);
    const calls = ns.map((k) => {
      const p = s.prompts[k] || {};
      const r = s.raws[k] || {};
      const c = s.calls[k] || {};
      return {
        n: k,
        system: p.system || '',
        user: p.user || '',
        raw: r.text || '',
        chars: r.chars || 0,
        pending: !r.text && c.phase === 'start',
        startedAt: c.t0 || 0,
        ms: c.ms != null ? c.ms : null,
      };
    });
    if (!calls.length && !raws[id]) return null;
    // 旧 trace：没有 prompt 事件，只有一份全局 raw
    if (!calls.length) {
      calls.push({ n: 0, raw: raws[id], chars: raws[id].length, pending: false,
                   startedAt: 0, ms: null, note: rawnotes[id] || '' });
    }
    return { id, title, cached, calls };
  }

  function openRaw(id) {
    const data = drawerData(id);
    if (!data || !window.RawView) return;
    window.RawView.show(data);
  }

  function syncRaw(id) {
    if (!window.RawView || id == null) return;
    if (window.RawView.current() !== id) return;
    const data = drawerData(id);
    if (data) window.RawView.sync(data);
  }

  /* ---------------- 渲染：网格与边 ---------------- */

  // 一行三个；窄了退两个、一个，宁可换行也不让用户横向滚
  function columns(w) {
    if (w >= 720) return 3;
    if (w >= 470) return 2;
    return 1;
  }

  function schedule(id) {
    if (id) dirty.add(id);
    if (pending) return;
    pending = true;
    requestAnimationFrame(() => {
      pending = false;
      flush();
    });
  }

  function flush() {
    if (!root) return;
    dirty.forEach((id) => renderCard(id));
    dirty.clear();
    place();
    drawEdges();
  }

  // 只排格子，不碰卡片内容：展开折叠层时高度由浏览器自己撑开
  function place() {
    if (!grid) return;
    const cols = columns(root.clientWidth || 760);
    grid.style.setProperty('--cols', cols);
    const lastRow = Math.floor((CHAIN.length - 1) / cols);
    const lonely = CHAIN.length % cols === 1 && cols > 1; // 末行只有一格
    CHAIN.forEach((id, i) => {
      const row = Math.floor(i / cols);
      const back = row % 2 === 1; // 奇数行反向走，连线就是一条 S
      const col = (lonely && row === lastRow)
        ? Math.floor(cols / 2)   // 单独一步居中，别吊在行首看着像漏画
        : (back ? cols - 1 - (i % cols) : i % cols);
      dom[id].el.style.gridRow = String(row + 1);
      dom[id].el.style.gridColumn = String(col + 1);
    });
  }

  // 证伪是按轮推进的：每轮一条 falsifier，事实里记成「第 N 轮」。图上用自环表达这份重复
  function loopRounds() {
    if (!st.zoom) return [];
    return (st.zoom.facts || [])
      .filter(([k]) => /^第 \d+ 轮$/.test(String(k)))
      .map(([k, v]) => `${k}：${v}`);
  }

  function drawEdges() {
    if (!svg || !grid) return;
    const g = svg.querySelector('.flanes');
    g.innerHTML = '';

    const base = grid.getBoundingClientRect();
    const width = grid.clientWidth;
    const pos = {};
    NODES.forEach((n) => {
      const el = dom[n.id].el;
      const r = el.getBoundingClientRect();
      pos[n.id] = { x: r.left - base.left, y: r.top - base.top, w: r.width || el.offsetWidth, h: r.height || el.offsetHeight };
    });
    svg.setAttribute('width', width);
    svg.setAttribute('height', grid.scrollHeight || grid.offsetHeight);

    const edges = [];
    // 主干：相邻两步。判定门选了「跳过」时，第 7→8→9 步这段没走
    const bypass = !!st.gate.branches.skip;
    for (let i = 0; i < CHAIN.length - 1; i += 1) {
      const a = CHAIN[i];
      const b = CHAIN[i + 1];
      const cut = bypass && (a === 'gate' || a === 'zoom');
      edges.push({
        a, b, kind: 'main', on: st[b].status !== 'idle' && !cut,
        flow: !!flash[a] && st[b].status !== 'idle' && !cut,
      });
    }
    edges.push({
      a: 'gate', b: 'final', kind: 'skip', side: true,
      on: !!st.gate.branches.skip,
      label: st.gate.branches.skip ? st.gate.branches.skip.label : '跳过第 8、9 步',
    });
    NODES.forEach((n) => {
      st[n.id].fallbacks.forEach((f) => edges.push({
        a: n.id, b: f.to, kind: 'fallback', side: true, on: true, label: f.reason,
      }));
    });
    const rounds = loopRounds();
    if (rounds.length) {
      edges.push({
        a: 'zoom', b: 'zoom', kind: 'loop', on: true,
        label: `循环 ${rounds.length} 轮`, detail: rounds.join('\n'),
      });
    }

    const boxes = [];
    edges.forEach((e) => {
      const A = pos[e.a];
      const B = pos[e.b];
      if (!A || !B) return;
      if (e.a === e.b && e.kind !== 'loop') return;

      const route = e.kind === 'loop' ? selfRoute(A)
        : (e.side ? sideRoute(A, B) : mainRoute(A, B));
      const labelled = e.side || e.kind === 'loop';
      if (labelled && e.label) route.label = e.label;

      const stroke = e.on ? (e.kind === 'fallback' ? 'warn'
        : e.kind === 'skip' ? 'skip' : 'on') : 'off';
      const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
      path.setAttribute('d', route.d);
      path.setAttribute('class', 'fedge ' + stroke + (e.kind === 'main' ? ' thin' : '')
        + (e.kind === 'loop' ? ' loop' : ''));
      // 自环的弧很短，7 倍线宽的箭头会显得又大又钝，单独给一个小号箭头
      path.setAttribute('marker-end', e.kind === 'loop'
        ? 'url(#farrow-loop)'
        : `url(#farrow-${stroke === 'skip' ? 'on' : stroke})`);
      if (e.detail) {
        const t = document.createElementNS('http://www.w3.org/2000/svg', 'title');
        t.textContent = e.detail;
        path.appendChild(t);
      }
      g.appendChild(path);

      // pathLength=100 让 dasharray 用百分比，不依赖真实路径长度
      if (e.flow) {
        const fly = document.createElementNS('http://www.w3.org/2000/svg', 'path');
        fly.setAttribute('d', route.d);
        fly.setAttribute('class', 'fedge on fflow');
        fly.setAttribute('pathLength', '100');
        g.appendChild(fly);
      }

      if (labelled && route.label) {
        const tx = document.createElementNS('http://www.w3.org/2000/svg', 'text');
        tx.setAttribute('class', 'felabel ' + (e.on ? stroke : 'off'));
        tx.textContent = clip(route.label, 16);
        const title = document.createElementNS('http://www.w3.org/2000/svg', 'title');
        title.textContent = route.label;
        tx.appendChild(title);
        g.appendChild(tx);
        placeLabel(tx, route.lx, route.ly, width, boxes);
      }
    });
  }

  // 自环：底边出、底边回，整条弧都在卡片下方——边层在卡片下面，切进卡片就会被盖住
  function selfRoute(A) {
    const y0 = A.y + A.h;
    const sx = A.x + A.w * 0.30;
    const ex = A.x + A.w * 0.62;
    const dy = 16;
    const tip = y0 + 3;   // 收在卡片下沿外侧：贴到边上会被卡片盖掉半个箭头，看着像倒着指
    return {
      d: `M ${sx} ${y0} C ${sx} ${y0 + dy}, ${ex} ${y0 + dy}, ${ex} ${tip}`,
      lx: ex + 6,
      // 标签压在弧顶上方一行：行间空隙只有 40px，和「跳过第 8、9 步」挤同一行会重叠
      ly: y0 + 10,
    };
  }

  // 主干：同排走横线，换排在同一列竖着下来
  function mainRoute(A, B) {
    const sameRow = Math.abs(A.y - B.y) < 1;
    if (sameRow) {
      const rightward = B.x > A.x;
      const cy = A.y + 34;
      const sx = rightward ? A.x + A.w : A.x;
      const ex = rightward ? B.x - 1 : B.x + B.w + 1;
      return { d: `M ${sx} ${cy} H ${ex}` };
    }
    // 换排又换列：先竖着下到行间空隙，再横过去，最后落进下一行的卡片顶边。
    // 末行居中时（汇总不在上一列下面）必须走这条，否则箭头会插进邻列的空地
    const acx = A.x + A.w / 2;
    const bcx = B.x + B.w / 2;
    const midY = (A.y + A.h + B.y) / 2;
    return { d: `M ${acx} ${A.y + A.h} V ${midY} H ${bcx} V ${B.y - 1}` };
  }

  // 支线：不占轨道，直接画一条圆角曲线；标签落在曲线中段
  function sideRoute(A, B) {
    const acx = A.x + A.w / 2;
    const bcx = B.x + B.w / 2;
    if (B.y > A.y + 8) {
      // 目标在下方：底边出、顶边进
      const sx = A.x + A.w * 0.64;
      const tx = B.x + B.w * 0.36;
      const my = (A.y + A.h + B.y) / 2;
      return {
        d: `M ${sx} ${A.y + A.h} C ${sx} ${my}, ${tx} ${my}, ${tx} ${B.y - 1}`,
        lx: (sx + tx) / 2 + 6,
        ly: my + 14,   // 让开自环标签那一行
      };
    }
    if (B.y < A.y - 8) {
      // 往上回退：顶边出，从行间空隙绕到目标底边
      const sx = A.x + A.w * 0.6;
      const tx = B.x + B.w * 0.4;
      const my = (A.y + B.y + B.h) / 2;
      return {
        d: `M ${sx} ${A.y} C ${sx} ${my}, ${tx} ${my}, ${tx} ${B.y + B.h + 1}`,
        lx: (sx + tx) / 2 + 6,
        ly: my + 4,
      };
    }
    // 同一排：贴着底边兜一个小弧
    const dip = Math.max(A.y + A.h, B.y + B.h) + 22;
    return {
      d: `M ${acx} ${A.y + A.h} C ${acx} ${dip}, ${bcx} ${dip}, ${bcx} ${B.y + B.h + 1}`,
      lx: (acx + bcx) / 2 + 6,
      ly: dip + 4,
    };
  }

  // 标签互相压住时往下挪一行，挪到不重叠为止，最后夹在容器里
  function placeLabel(tx, x, y, width, boxes) {
    tx.setAttribute('x', x);
    tx.setAttribute('y', y);
    let b = tx.getBBox();
    for (let step = 0; step < 12; step += 1) {
      const hit = boxes.some((p) => !(b.x + b.width < p.x || p.x + p.width < b.x
        || b.y + b.height < p.y || p.y + p.height < b.y));
      if (!hit) break;
      tx.setAttribute('y', Number(tx.getAttribute('y')) + 15);
      b = tx.getBBox();
    }
    const over = b.x + b.width - (width - 4);
    if (over > 0) {
      tx.setAttribute('x', Number(tx.getAttribute('x')) - over);
      b = tx.getBBox();
    }
    boxes.push(b);
  }

  function clip(s, n) {
    const t = String(s || '');
    return t.length > n ? t.slice(0, n - 1) + '…' : t;
  }

  /* ---------------- 对外接口 ---------------- */

  function begin() {
    root = document.getElementById('trace');
    if (!root) return;
    // 图重画 = 新的一次分析，旧的抽屉留着只会显示上一张图的提示词
    if (window.RawView) window.RawView.close();
    st = {};
    NODES.forEach((n) => { st[n.id] = blank(); });
    raws = {};
    rawnotes = {};
    flash = {};
    follow = true;
    cached = false;
    dirty.clear();
    build();
    NODES.forEach((n) => renderCard(n.id));
    place();
    drawEdges();
    if (!document.hidden) {
      const el = document.getElementById('pane-trace');
      if (el && !el.hidden) scrollTop();
    }
  }

  function replay(events) {
    if (!Array.isArray(events) || !root) return;
    replaying = true;
    try {
      events.forEach(apply);
    } finally {
      replaying = false;
    }
  }

  function setRaw(text, id = 'infer', note = '') {
    raws[id] = text || '';
    rawnotes[id] = note || '';
    schedule(id);
  }

  // 缓存回放要一眼看出来：否则整张图瞬间全绿，看着像真的跑了一遍
  function setCached(on) {
    cached = !!on;
    if (dom.cache) dom.cache.hidden = !cached;
    // 抽屉开着时补一句「回放」：否则整段原文看着像刚跑出来的
    if (window.RawView) syncRaw(window.RawView.current());
  }

  function focus(id) {
    if (!follow || replaying) return;
    const pane = document.getElementById('pane-trace');
    if (!pane || pane.hidden) return;
    const d = dom[id];
    if (!d) return;
    const box = root.getBoundingClientRect();
    const el = d.el.getBoundingClientRect();
    if (el.top < box.top || el.bottom > box.bottom) {
      d.el.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
    }
  }

  function scrollActive() {
    if (!root) return;
    // 页签切过来时页面才可见，宽度量得准，先重排一次
    place();
    drawEdges();
    const active = root.querySelector('.fnode.st-start');
    if (active) active.scrollIntoView({ block: 'center', inline: 'center', behavior: 'smooth' });
  }

  function scrollTop() {
    if (!root) return;
    root.scrollTop = 0;
    root.scrollLeft = 0;
  }

  function init() {
    root = document.getElementById('trace');
    if (!root) return;

    // 展开折叠层、窗口变宽变窄都会改尺寸：只重画边，不重建卡片
    const redraw = () => requestAnimationFrame(() => { place(); drawEdges(); });
    root.addEventListener('toggle', (e) => {
      if (e.target && e.target.tagName === 'DETAILS') redraw();
    }, true);
    root.addEventListener('scroll', () => {
      follow = root.scrollHeight - root.scrollTop - root.clientHeight < 80;
    });

    // 折叠层在卡片里只放预览：点开改走右侧抽屉，别在卡片里再展开一份
    root.addEventListener('click', (e) => {
      const t = e.target;
      if (!t || !t.closest || !window.RawView) return;
      const sum = t.closest('details.fprompt > summary');
      if (!sum) return;
      e.preventDefault();
      const card = sum.closest('.fnode');
      if (card && card.dataset) openRaw(card.dataset.id);
    });

    begin();

    if (window.ResizeObserver) {
      const ro = new window.ResizeObserver(redraw);
      ro.observe(root);
      if (grid) ro.observe(grid);   // 折叠层展开撑高的是 grid，不是 root
    } else {
      window.addEventListener('resize', redraw);
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }

  return { begin, apply, replay, setRaw, setCached, openRaw, scrollActive, scrollTop };
})();
