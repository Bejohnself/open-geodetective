/* GeoDetective · 前端逻辑（无框架，原生 JS） */

const $ = (id) => document.getElementById(id);

const els = {
  dropzone: $('dropzone'),
  fileInput: $('file-input'),
  preview: $('preview'),
  previewImg: $('preview-img'),
  overlay: $('overlay'),
  clues: $('clues'),
  clueCount: $('clue-count'),
  exif: $('exif'),
  exifCount: $('exif-count'),
  exifChips: $('exif-chips'),
  ocrBox: $('ocr-box'),
  lookupNote: $('lookup-note'),
  ocrCount: $('ocr-count'),
  ocrChips: $('ocr-chips'),
  cards: $('cards'),
  flow: $('flow'),
  summary: $('summary'),
  bandNote: $('band-note'),
  warnNote: $('warn-note'),
  zoombox: $('zoombox'),
  zoomImg: $('zoom-img'),
  zoomQuestion: $('zoom-question'),
  zoomAnswer: $('zoom-answer'),
  elapsed: $('elapsed'),
  loader: $('loader'),
  loaderText: $('loader-text'),
  reset: $('btn-reset'),
  btnLandmark: $('btn-landmark'),
  landmarkNote: $('landmark-note'),
  toggles: $('toggles'),
  opts: {
    cache: $('opt-cache'),
    ocr: $('opt-ocr'),
    search: $('opt-search'),
    image_search: $('opt-image-search'),
  },
  fields: {
    model: $('opt-model'),
    search_model: $('opt-search-model'),
    timeout: $('opt-timeout'),
  },
  pingModel: $('ping-model'),
  pingSearch: $('ping-search'),
  badgeStatus: $('badge-status'),
  mockNote: $('mock-note'),
  mapTip: $('map-tip'),
  tabs: $('tabs'),
  paneResult: $('pane-result'),
  paneTrace: $('pane-trace'),
  paneCache: $('pane-cache'),
  cacheList: $('cache-list'),
  cacheNote: $('cache-note'),
  btnCacheClear: $('btn-cache-clear'),
  btnTraceFull: $('btn-trace-full'),
  zoomHint: $('zoom-hint'),
  lightbox: $('lightbox'),
  lbImg: $('lb-img'),
  lbOverlay: $('lb-overlay'),
  lbLegend: $('lb-legend'),
  lbClose: $('lb-close'),
  lbStage: $('lb-stage'),
  btnHideClues: $('btn-hide-clues'),
  overlay: $('overlay'),
};

const state = {
  dataUrl: null,
  landmarkReady: false,   // 服务端有没有配地标识别的 AK/SK
  landmarkBusy: false,
  // 页面开关：没拿到服务端默认值前按「全关」发，避免误开外部调用
  options: { cache: true, ocr: false, search: true, image_search: false },
  models: { model: '', search_model: '', timeout: 180 },
  name: '',
  map: null,
  tileLayer: null,
  markers: [],
  tileErrors: 0,
  busy: false,
  ctrl: null,
  pending: null,
  lastData: null,
  streamError: null,
  cached: false,
  tab: 'result',
};

// 缓存列表里每条记录的开关，回放时按 key 取，取完即删
const CACHE_OPTIONS = {};

const CLUE_LABEL = {
  text: '文字',
  architecture: '建筑',
  road: '道路',
  nature: '自然',
  object: '物体',
};

// 元数据字段 → 中文标签；顺序就是展示顺序
const EXIF_LABEL = {
  gps_lat: '纬度',
  gps_lng: '经度',
  gps_altitude: '海拔',
  gps_date_stamp: 'GPS 日期',
  gps_time_stamp: 'GPS 时间',
  gps_img_direction: '朝向',
  gps_processing_method: '定位方式',
  gps_area_information: '定位区域',
  datetime_original: '拍摄时间',
  datetime: '文件时间',
  camera_make: '厂商',
  camera_model: '机型',
  lens_model: '镜头',
  focal_length: '焦距',
  f_number: '光圈',
  exposure_time: '快门',
  iso: 'ISO',
  flash: '闪光灯',
  orientation: '方向',
  software: '软件',
  artist: '作者',
  copyright: '版权',
  image_description: '描述',
  user_comment: '用户注释',
  xp_comment: '注释',
  xp_keywords: '关键词',
  xp_subject: '主题',
};

/* ---------------- 顶部状态 ---------------- */

async function loadHealth() {
  try {
    const r = await fetch('/api/health');
    const d = await r.json();
    state.models = {
      model: d.model || '',
      search_model: d.search_model || '',
      timeout: d.timeout || 180,
    };
    if (els.fields.model) els.fields.model.placeholder = state.models.model || '模型名';
    if (els.fields.search_model) {
      els.fields.search_model.placeholder = state.models.search_model || '同主模型';
    }
    els.badgeStatus.title = d.model || '模型';
    els.badgeStatus.className = 'badge badge-status ' + (d.mock ? 'mock' : 'live');
    els.badgeStatus.querySelector('span').textContent = d.mock ? 'MOCK' : '就绪';
    els.mockNote.hidden = !d.mock;
    state.landmarkReady = !!d.landmark_ready;
  applyOptions({ cache: !!d.cache, ocr: !!d.ocr, search: !!d.search,
                 image_search: !!d.image_search,
                 model: d.model || '', search_model: d.search_model || '',
                 timeout: d.timeout || 180 });
    mountOptions();
    // 没配 key 的开关点了也只会走降级分支，直接置灰；配了 key 一律可点
    if (els.opts.ocr) els.opts.ocr.disabled = !d.ocr_ready;
    if (els.opts.sr) els.opts.sr.disabled = !d.sr_ready;
  } catch (e) {
    els.badgeStatus.querySelector('span').textContent = '服务未连接';
  }
}

/* ---------------- 分析开关 ---------------- */

// 开关按请求生效：页面点了就带进 options，不改服务端 config.json。
// 服务端 /api/health 给默认值，用户点过的选择存在 localStorage，刷新后仍然生效。
const OPT_KEY = 'gd.options';
const OPT_DEFAULTS_KEY = 'gd.optionDefaults';
let optionsMounted = false;
let gallery = null;   // Gallery.mount 的返回值，启动段最后挂上

// 图搜依赖检索：检索关了就把图搜摘掉并置灰，别让页面看起来还能选
function syncToggleDeps() {
  const search = els.opts.search;
  const image = els.opts.image_search;
  if (!search || !image) return;
  if (!search.checked) image.checked = false;
  image.disabled = !search.checked;
  const label = image.closest && image.closest('label');
  if (label) {
    label.title = search.checked
      ? '检索时同时用图搜找相似图片；检索模型需支持 image_search'
      : '先开启检索，图搜才可用';
  }
}

function applyOptions(serverDefaults) {
  let saved = {};
  let lastDefaults = {};
  try {
    saved = JSON.parse(localStorage.getItem(OPT_KEY) || '{}') || {};
    lastDefaults = JSON.parse(localStorage.getItem(OPT_DEFAULTS_KEY) || '{}') || {};
  } catch (e) {
    saved = {};
    lastDefaults = {};
  }
  Object.keys(els.opts).forEach((k) => {
    const box = els.opts[k];
    if (!box) return;
    const hasSaved = Object.prototype.hasOwnProperty.call(saved, k);
    const hasDefaults = Object.prototype.hasOwnProperty.call(lastDefaults, k);
    // config.json 里的默认值变了就听新的；没变才沿用页面上保存的选择
    const defaultsChanged = hasDefaults && lastDefaults[k] !== serverDefaults[k];
    box.checked = !!(hasSaved && !defaultsChanged ? saved[k] : serverDefaults[k]);
  });
  Object.keys(els.fields).forEach((k) => {
    const field = els.fields[k];
    if (!field) return;
    const hasSaved = Object.prototype.hasOwnProperty.call(saved, k);
    const hasDefaults = Object.prototype.hasOwnProperty.call(lastDefaults, k);
    const defaultsChanged = hasDefaults && lastDefaults[k] !== serverDefaults[k];
    const value = hasSaved && !defaultsChanged ? saved[k] : serverDefaults[k];
    field.value = value == null ? '' : value;
  });
  try {
    localStorage.setItem(OPT_DEFAULTS_KEY, JSON.stringify(serverDefaults));
  } catch (e) {
    // 隐私模式写不进去也不影响本次分析
  }
  syncToggleDeps();
  state.options = readOptions();
}

// 回放缓存时用的开关还原：直接套用那条记录的开关，不写 localStorage
function applyCacheOptions(opts) {
  if (!opts) return;
  Object.keys(els.opts).forEach((k) => {
    if (els.opts[k] && k in opts) els.opts[k].checked = !!opts[k];
  });
  Object.keys(els.fields).forEach((k) => {
    if (els.fields[k] && opts[k] != null) els.fields[k].value = opts[k];
  });
  syncToggleDeps();
  state.options = readOptions();
}

function readOptions() {
  const out = {};
  Object.keys(els.opts).forEach((k) => {
    if (els.opts[k]) out[k] = !!els.opts[k].checked;
  });
  Object.keys(els.fields).forEach((k) => {
    const field = els.fields[k];
    if (!field) return;
    const value = String(field.value == null ? '' : field.value).trim();
    if (!value) return;
    if (k === 'timeout') {
      const n = Number(value);
      if (Number.isFinite(n)) out.timeout = n;
    } else {
      out[k] = value;
    }
  });
  return out;
}

function persistOptions() {
  state.options = readOptions();
  try {
    localStorage.setItem(OPT_KEY, JSON.stringify(state.options));
  } catch (e) {
    // 隐私模式下写不进去也不影响本次分析
  }
}

async function pingModel(kind) {
  const field = els.fields[kind];
  const btn = kind === 'model' ? els.pingModel : els.pingSearch;
  if (!field || !btn) return;
  const model = String(field.value || '').trim() || state.models[kind] || '';
  if (!model) return;
  const timeout = Number((els.fields.timeout && els.fields.timeout.value) || state.models.timeout || 180);
  btn.className = 'ping-btn wait';
  btn.textContent = '…';
  btn.disabled = true;
  btn.title = '测试中…';
  try {
    const r = await fetch('/api/ping', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, timeout }),
    });
    const d = await r.json();
    if (!d.ok) throw new Error(d.error || '模型不通');
    btn.className = 'ping-btn ok';
    btn.textContent = '通';
    btn.title = `${d.model} 可用${d.ms ? ` · ${d.ms} ms` : ''}${d.mocked ? ' · MOCK' : ''}`;
  } catch (err) {
    btn.className = 'ping-btn bad';
    btn.textContent = '断';
    btn.title = String(err.message || err);
    toast(`模型 ${model} 测试失败：${err.message || err}`);
  } finally {
    btn.disabled = false;
  }
}

function mountOptions() {
  if (optionsMounted) return;
  optionsMounted = true;
  Object.keys(els.opts).forEach((k) => {
    const box = els.opts[k];
    if (!box) return;
    box.addEventListener('change', () => {
      syncToggleDeps();
      persistOptions();
    });
  });
  Object.keys(els.fields).forEach((k) => {
    const field = els.fields[k];
    if (!field) return;
    field.addEventListener('input', () => {
      if (k === 'model' || k === 'search_model') {
        const btn = k === 'model' ? els.pingModel : els.pingSearch;
        if (btn) {
          btn.className = 'ping-btn';
          btn.textContent = '测';
          btn.title = '测试连通性';
        }
      }
      persistOptions();
    });
    if (k === 'model' || k === 'search_model') {
      field.addEventListener('change', () => pingModel(k));
    }
  });
  if (els.pingModel) els.pingModel.addEventListener('click', () => pingModel('model'));
  if (els.pingSearch) els.pingSearch.addEventListener('click', () => pingModel('search_model'));
}

/* ---------------- 页签 ---------------- */

function setTab(name, persist = true) {
  state.tab = name;
  els.tabs.querySelectorAll('.tab').forEach((b) => {
    b.classList.toggle('active', b.dataset.tab === name);
  });
  els.paneResult.hidden = name !== 'result';
  els.paneTrace.hidden = name !== 'trace';
  els.paneCache.hidden = name !== 'cache';

  if (persist) localStorage.setItem('gd.tab', name);
  if (name === 'result' && state.map) {
    setTimeout(() => state.map.invalidateSize(), 60);
  }
  if (name === 'trace') TraceView.scrollActive();
  if (name === 'cache') loadCacheList();
}

/* ---------------- 磁盘缓存面板 ---------------- */

function fmtSize(n) {
  if (n == null) return '—';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

function fmtTime(ts) {
  const d = new Date(ts * 1000);
  const p = (x) => String(x).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

// 一条缓存的配置摘要：开关 + 模型 + 检索模型，和 key 的组成一一对应
function cacheOptsText(opts) {
  if (!opts || typeof opts !== 'object') return '';
  const parts = [];
  const onOff = { cache: '缓存', ocr: 'OCR', search: '检索', image_search: '图搜' };
  Object.keys(onOff).forEach((k) => {
    if (k in opts) parts.push(`${onOff[k]}${opts[k] ? '开' : '关'}`);
  });
  if (opts.model) parts.push(`模型 ${opts.model}`);
  if (opts.search_model) parts.push(`检索模型 ${opts.search_model}`);
  return parts.join(' · ');
}

async function loadCacheList() {
  try {
    const r = await fetch('/api/cache');
    const d = await r.json();
    const items = d.items || [];
    if (els.cacheNote) {
      els.cacheNote.textContent = items.length
        ? `${items.length} 条 · 最近写入在前（目录 cache/）`
        : '还没有缓存。分析一张图后，结果会存到这里。';
    }
    if (els.cacheList) {
      items.forEach((it) => {
        CACHE_OPTIONS[it.key] = {
          options: it.options || null, image: it.image || '', name: it.name || '',
        };
      });
      els.cacheList.innerHTML = items.length
        ? items.map((it) => `
        <div class="cache-row" data-key="${it.key}" role="button" tabindex="0"
             title="点击回放这条结果">
          <div class="cache-main">
            <b>${esc(it.name || '未命名')}</b>
            <span class="cache-where">${esc(it.top1 || '—')}</span>
            <span class="cache-sub">${esc(fmtTime(it.ts))} · ${fmtSize(it.size)} · ${esc(it.model || '')}</span>
            <span class="cache-opts">${esc(cacheOptsText(it.options))}</span>
          </div>
          <button class="ghost-btn cache-del" type="button" data-key="${it.key}">删除</button>
        </div>
      `).join('')
        : '<p class="cache-empty">还没有缓存。分析一张图后，结果会存到这里。</p>';
    }
  } catch (e) {
    if (els.cacheNote) els.cacheNote.textContent = `读取缓存失败：${e.message}`;
  }
}

async function deleteCacheEntry(key) {
  const r = await fetch('/api/cache/delete', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(key ? { key } : { all: true }),
  });
  const d = await r.json();
  if (!d.ok) throw new Error(d.error || '删除失败');
  loadCacheList();
}

// 点缓存条目 = 用缓存里的原图重新上传一次：走和上传完全相同的 /api/analyze，
// 服务端按同一套开关算出同一个 key，命中缓存后原地回放。
function openCacheEntry(key) {
  const item = CACHE_OPTIONS[key];
  if (!item || !item.image) {
    toast('这条缓存没有原图，换张图重新分析');
    return Promise.resolve();
  }
  delete CACHE_OPTIONS[key];

  setTab('result');
  applyCacheOptions(item.options);
  state.name = item.name;
  setImage(item.image);
  return analyze();
}

els.cacheList.addEventListener('click', (e) => {
  const btn = e.target.closest('.cache-del');
  if (btn) {
    deleteCacheEntry(btn.dataset.key).catch((err) => alert(err.message));
    return;
  }
  const row = e.target.closest('.cache-row');
  if (row) openCacheEntry(row.dataset.key).catch((err) => toast(err.message));
});
els.cacheList.addEventListener('keydown', (e) => {
  if (e.key !== 'Enter' && e.key !== ' ') return;
  const row = e.target.closest('.cache-row');
  if (row) {
    e.preventDefault();
    openCacheEntry(row.dataset.key).catch((err) => toast(err.message));
  }
});
els.btnCacheClear.addEventListener('click', () => {
  if (confirm('清空全部缓存？删除后要重新调用模型。')) {
    deleteCacheEntry(null).catch((err) => alert(err.message));
  }
});

els.tabs.addEventListener('click', (e) => {
  const btn = e.target.closest('.tab');
  if (btn) setTab(btn.dataset.tab);
});

els.btnTraceFull.addEventListener('click', () => {
  const on = els.paneTrace.classList.toggle('fullscreen');
  els.btnTraceFull.textContent = on ? '退出全屏' : '全屏';
  if (on) TraceView.scrollActive();
});

document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && els.paneTrace.classList.contains('fullscreen')) {
    els.paneTrace.classList.remove('fullscreen');
    els.btnTraceFull.textContent = '全屏';
  }
});

/* ---------------- 文件选择 ---------------- */

// 换图 / 重跑时把「上一张图的结论」全部清掉。
// 这里是唯一入口：以后新增结论行只要在 HTML 上标 data-result，就不用再改清单。
function clearResultBlocks() {
  document.querySelectorAll('[data-result]').forEach((el) => {
    el.hidden = true;
    // 只清纯文本行；zoombox 这类容器里有子元素，清空会把子节点一起删掉
    if (!el.children.length) el.textContent = '';
  });
}

function pickFile(file) {
  if (!file) return;
  if (!file.type.startsWith('image/')) {
    toast('请选择图片文件');
    return;
  }
  if (file.size > 20 * 1024 * 1024) {
    toast('图片太大，请压缩到 20MB 以内');
    return;
  }

  state.name = file.name;
  const reader = new FileReader();
  reader.onload = () => {
    setImage(reader.result);
    analyze();
  };
  reader.readAsDataURL(file);
}

// 把一张图放上页面（上传和缓存回放共用），不触发分析
function setImage(dataUrl) {
  state.dataUrl = dataUrl;
  els.previewImg.src = dataUrl;
  els.dropzone.hidden = true;
  els.preview.hidden = false;
  els.zoomHint.hidden = false;
  els.reset.hidden = false;
  els.btnLandmark.hidden = !state.landmarkReady;
  els.landmarkNote.hidden = true;
  els.overlay.innerHTML = '';
  els.btnHideClues.hidden = true;
  state.lastData = null;   // 换图后大图不能再用上一张的框
  els.clues.innerHTML = '<p class="placeholder">分析后显示</p>';
  els.clueCount.textContent = '';
  els.exif.hidden = true;
  els.exifChips.innerHTML = '';
  els.exifCount.textContent = '';
  els.ocrBox.hidden = true;
  els.ocrChips.innerHTML = '';
  els.ocrCount.textContent = '';
}

els.btnLandmark.addEventListener('click', async () => {
  if (!state.dataUrl || state.landmarkBusy) return;
  state.landmarkBusy = true;
  els.btnLandmark.disabled = true;
  els.landmarkNote.hidden = false;
  els.landmarkNote.textContent = '地标识别中…';
  try {
    const res = await fetch('/api/landmark', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ image: state.dataUrl, name: state.name }),
    });
    const d = await res.json();
    if (!d.ok) throw new Error(d.error || '地标识别失败');
    // 认不出时返回空串：这是正常结果，不是错误
    els.landmarkNote.textContent = d.landmark
      ? `地标识别：${d.landmark} · ${d.ms} ms（只给地名，未校验拍摄地）`
      : `地标识别：没有认出的地标 · ${d.ms} ms`;
  } catch (err) {
    els.landmarkNote.textContent = `地标识别失败：${err.message || err}`;
  } finally {
    state.landmarkBusy = false;
    els.btnLandmark.disabled = false;
  }
});

els.fileInput.addEventListener('change', (e) => pickFile(e.target.files[0]));

['dragenter', 'dragover'].forEach((ev) =>
  els.dropzone.addEventListener(ev, (e) => {
    e.preventDefault();
    els.dropzone.classList.add('dragover');
  })
);
['dragleave', 'drop'].forEach((ev) =>
  els.dropzone.addEventListener(ev, (e) => {
    e.preventDefault();
    els.dropzone.classList.remove('dragover');
  })
);
els.dropzone.addEventListener('drop', (e) => {
  const f = e.dataTransfer.files && e.dataTransfer.files[0];
  pickFile(f);
});

// 整页拖拽也接住
window.addEventListener('dragover', (e) => e.preventDefault());
window.addEventListener('drop', (e) => e.preventDefault());

els.reset.addEventListener('click', () => {
  if (state.ctrl) state.ctrl.abort();
  state.busy = false;
  resetFlow();
  els.fileInput.value = '';
  els.preview.hidden = true;
  els.zoomHint.hidden = true;
  els.dropzone.hidden = false;
  els.reset.hidden = true;
  els.btnLandmark.hidden = true;
  els.landmarkNote.hidden = true;
  clearResultBlocks();
  els.elapsed.textContent = '';
  els.cards.innerHTML = emptyState();
  els.overlay.innerHTML = '';
  els.clues.innerHTML = '<p class="placeholder">上传后显示</p>';
  els.clueCount.textContent = '';
  els.exif.hidden = true;
  els.exifChips.innerHTML = '';
  els.exifCount.textContent = '';
  els.ocrBox.hidden = true;
  els.ocrChips.innerHTML = '';
  els.ocrCount.textContent = '';
  resetMap();
});

/* ---------------- 流程图 ---------------- */


function nodeEl(id) {
  return els.flow.querySelector(`.node[data-id="${id}"]`);
}

function resetFlow() {
  els.flow.querySelectorAll('.node').forEach((n) => {
    n.className = 'node idle';
    n.querySelector('.dot').style.backgroundImage = '';
    n.querySelector('i').textContent = '';
    n.title = '';
  });
  if (window.TraceView) TraceView.begin();
}

function setNode(id, st, ms, msg) {
  const n = nodeEl(id);
  if (!n) return;
  const tip = n.querySelector('i');

  if (st === 'start') {
    n.className = 'node active';
    tip.textContent = '';
  } else if (st === 'done') {
    n.className = 'node done';
    tip.textContent = ms != null ? `${(ms / 1000).toFixed(1)}s` : '';
  } else if (st === 'skip') {
    n.className = 'node skip';
    tip.textContent = '跳过';
  } else if (st === 'warn') {
    n.className = 'node warn';
    tip.textContent = '回退';
  } else if (st === 'error') {
    n.className = 'node error';
    tip.textContent = '失败';
  }
  if (msg) n.title = msg;
}

function failFlow() {
  const active = els.flow.querySelector('.node.active');
  if (active) {
    active.className = 'node error';
    active.querySelector('i').textContent = '失败';
  }
}

/* ---------------- 流式事件 ---------------- */

function handleEvent(ev) {
  if (window.TraceView) TraceView.apply(ev);

  if (ev.ev === 'stage') {
    setNode(ev.id, ev.state, ev.ms, ev.message);
  } else if (ev.ev === 'partial') {
    // 流程还在跑：先把已有结果铺上去，图片区、地图与放大视图都跟着更新
    render(ev.payload, true);
  } else if (ev.ev === 'result') {
    state.pending = ev.payload;
  } else if (ev.ev === 'cached') {
    state.pending = ev.payload;
    state.cached = true;
  } else if (ev.ev === 'retry') {
    // 重试时在节点上给个提示，别让人以为卡住了
    const active = els.flow.querySelector('.node.active');
    if (active) active.querySelector('i').textContent = `重试${ev.attempt}`;
  } else if (ev.ev === 'error') {
    state.streamError = ev.message;
  }
}

async function consumeStream(res) {
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  state.pending = null;
  state.streamError = null;
  state.cached = false;
  let buf = '';

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });

    let cut;
    while ((cut = buf.indexOf('\n\n')) >= 0) {
      const chunk = buf.slice(0, cut);
      buf = buf.slice(cut + 2);
      for (const line of chunk.split('\n')) {
        if (!line.startsWith('data:')) continue;
        try {
          handleEvent(JSON.parse(line.slice(5).trim()));
        } catch (e) {
          /* 单条坏事件不影响整体 */
        }
      }
    }
  }

  if (state.streamError) throw new Error(state.streamError);
  if (!state.pending) throw new Error('没有收到结果，请重试');

  if (state.pending.image) {
    setImage(state.pending.image);
    if (state.pending.name) state.name = state.pending.name;
  }
  render(state.pending);

  // 缓存命中：没有真实阶段事件，把上次的 trace 整段回放，并在流程页签顶部标明「回放」
  if (state.cached) {
    const trace = state.pending.trace;
    if (Array.isArray(trace) && trace.length) {
      if (window.TraceView) TraceView.replay(trace);
    } else if (window.TraceView) {
      ['prep', 'exif', 'ocr', 'observe', 'search', 'infer', 'gate', 'zoom', 'verify', 'final']
        .forEach((id) => setNode(id, 'done', null));
    }
    if (window.TraceView) TraceView.setCached(true);
    const ms = state.pending.meta.elapsed_ms || 0;
    els.elapsed.textContent = `命中缓存 · 首次 ${(ms / 1000).toFixed(1)} s`;
  }
}

/* ---------------- 分析 ---------------- */

async function analyze() {
  if (!state.dataUrl) return;

  if (state.ctrl) state.ctrl.abort();
  const ctrl = new AbortController();
  state.ctrl = ctrl;
  state.busy = true;

  clearResultBlocks();
  resetFlow();
  setLoading(true, '正在分析照片…');

  // 非流式兜底时才会看到这些提示
  const timers = [
    [12000, '正在识别招牌与路标…'],
    [28000, '正在放大复核关键区域…'],
    [50000, '还在处理，这个模型偏慢…'],
  ].map(([t, msg]) => setTimeout(() => {
    if (state.busy) els.loaderText.textContent = msg;
  }, t));

  try {
    const res = await fetch('/api/analyze', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
      body: JSON.stringify({ image: state.dataUrl, name: state.name,
                            options: state.options || {} }),
      signal: ctrl.signal,
    });

    const ctype = res.headers.get('content-type') || '';

    if (res.ok && res.body && ctype.includes('text/event-stream')) {
      // 流程图本身就是进度条，全屏遮罩反而挡住它
      setLoading(false);
      await consumeStream(res);
    } else {
      const data = await res.json();
      if (!data.ok) throw new Error(data.error || '分析失败');
      render(data);
    }
  } catch (err) {
    if (err.name === 'AbortError') return;
    failFlow();
    els.cards.innerHTML = emptyState('分析失败，可以换一张或检查 API Key');
    toast(err.message || String(err));
  } finally {
    if (state.ctrl === ctrl) {
      state.busy = false;
      setLoading(false);
    }
    timers.forEach(clearTimeout);
  }
}

function setLoading(on, text = '') {
  els.loader.hidden = !on;
  if (text) els.loaderText.textContent = text;
}

/* ---------------- 渲染 ---------------- */

function pendingState() {
  return '<div class="empty-state"><div class="es-ring"></div>'
    + '<p>正在推理…</p><span>线索与候选会分批出现，不必等整条流程跑完</span></div>';
}

function emptyState(msg = '等待一张照片', sub = '结果会给出 3 个候选地点与置信度') {
  return `<div class="empty-state"><div class="es-ring"></div><p>${msg}</p><span>${sub}</span></div>`;
}

const HEMI_TEXT = { north: '北半球', south: '南半球', uncertain: '半球不确定' };
const BAND_TEXT = {
  tropical: '热带', subtropical: '亚热带', temperate: '温带',
  subarctic: '亚寒带', polar: '寒带', uncertain: '气候带不确定',
};

function bandText(b) {
  const parts = [HEMI_TEXT[b.hemisphere] || HEMI_TEXT.uncertain];

  parts.push(BAND_TEXT[b.band] || BAND_TEXT.uncertain);
  const r = b.lat_range;
  if (Array.isArray(r) && r.length === 2) {
    const suffix = b.hemisphere === 'north' ? 'N' : (b.hemisphere === 'south' ? 'S' : '');
    parts.push(`${Math.abs(r[0])}°–${Math.abs(r[1])}°${suffix}`);
  }
  let txt = '纬度带：' + parts.join(' · ');
  if (b.cues && b.cues.length) txt += ' ｜ 依据：' + b.cues.join('、');
  return txt;
}

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])
  );
}

function render(data, streaming = false) {
  state.lastData = data;
  // 观察段先推线索（还没有候选），此时没有 result：把线索当成一份只有 clues 的结果来渲染，
  // 图片区的绿框和左侧线索条就能在推断之前出现
  const result = data.result || (Array.isArray(data.clues) ? { clues: data.clues } : {});
  const meta = data.meta || {};
  const list = result.top3 || [];

  // streaming=true 是流程中推来的快照：还没到汇总，别报成最终耗时
  els.elapsed.textContent = streaming
    ? '分析中…'
    : (meta.mock
        ? `示例数据 · ${meta.elapsed_ms} ms`
        : `${meta.calls || 1} 次调用 · ${(meta.elapsed_ms / 1000).toFixed(1)} s`);

  // 纬度带：模型先定半球与气候带，再往下收缩到城市
  const band = result.latitude_band;
  if (band) {
    els.bandNote.hidden = false;
    els.bandNote.textContent = bandText(band);
  } else {
    els.bandNote.hidden = true;
  }

  if (result.summary) {
    els.summary.hidden = false;
    els.summary.textContent = result.summary;
  }

  // 可移动物件冲突：车牌等文字与画面不一致，置信度已下调
  const warnings = data.warnings || [];
  els.warnNote.hidden = !warnings.length;
  els.warnNote.textContent = warnings.length ? warnings.map((w) => w.message).join('；') : '';

  // 证伪循环：每条 falsifier 的结论 + 引用是否对得上工具返回的 URL
  const fals = result.falsifiers || [];
  if (fals.length) {
    const label = { survived: '没被推翻', falsified: '已推翻', inconclusive: '判不了' };
    els.lookupNote.hidden = false;
    els.lookupNote.textContent = '证伪：' + fals
      .map((f) => `${f.cond.slice(0, 18)}… ${label[f.status] || f.status}`)
      .join(' · ');
  } else {
    els.lookupNote.hidden = true;
  }

  els.zoombox.hidden = true;

  // 卡片：流程中还没拿到候选时也不留空白，让人知道它在推进
  els.cards.innerHTML = (!list.length && streaming ? pendingState() : list
    .map((c, i) => {
      const conf = Math.round((c.confidence || 0) * 100);
      const reasons = (c.reasons || [])
        .map((r) => `<li>${esc(r)}</li>`)
        .join('');
      const fals = (c.falsifiers || [])
        .map((f) => `<li class="fals">若${esc(String(f).replace(/^若/, ''))}</li>`)
        .join('');
      const look = c.lookalike && c.lookalike.place
        ? `<p class="look">最像的对手：${esc(c.lookalike.place)}`
          + (c.lookalike.why ? ` · ${esc(c.lookalike.why)}` : '') + '</p>'
        : '';
      return `
        <article class="card" data-i="${i}">
          <div class="card-top">
            <div class="rank">${i + 1}</div>
            <div class="place">
              <div class="city">${esc(c.city || c.country)}</div>
              <div class="country">${esc(c.country)}<em>${esc(c.country_code || '')}</em></div>
            </div>
            <div class="conf"><b>${conf}%</b><span>把握</span></div>
          </div>
          <div class="bar"><i style="width:${Math.max(2, conf)}%"></i></div>
          <ul class="reasons">${reasons}</ul>
          ${look}
          <ul class="falsifiers">${fals}</ul>
        </article>`;
    })
    .join(''));

  els.cards.querySelectorAll('.card').forEach((el) => {
    el.addEventListener('click', () => {
      const i = Number(el.dataset.i);
      els.cards.querySelectorAll('.card').forEach((x) => x.classList.remove('active'));
      el.classList.add('active');
      focusMap(i);
    });
  });

  // 线索
  const clues = result.clues || [];
  els.clueCount.textContent = clues.length ? `· ${clues.length}` : '';
  els.clues.innerHTML = clues.length
    ? clues
        .map((c) => {
          const label = CLUE_LABEL[c.type] || c.type || '线索';
          const cls = c.type === 'text' ? 'ok' : c.box ? 'warn' : '';
          return `<span class="chip ${cls}"><b>${esc(label)}</b>${esc(c.text)}</span>`;
        })
        .join('')
    : `<p class="placeholder">${streaming ? '正在推理，线索稍后出现' : '模型没有提取到明确线索'}</p>`;

  // 元数据：运行时已拼进提示词，这里让人看见到底用了什么
  const exif = data.exif || {};
  const exifKeys = Object.keys(EXIF_LABEL).filter((k) => exif[k] !== undefined && exif[k] !== '');
  const exifExtra = Object.keys(exif).filter((k) => !(k in EXIF_LABEL));
  const exifAll = [...exifKeys, ...exifExtra];
  els.exifCount.textContent = exifAll.length ? `· ${exifAll.length}` : '';
  els.exif.hidden = !exifAll.length;
  els.exifChips.innerHTML = exifAll
    .map((k) => `<span class="chip meta"><b>${esc(EXIF_LABEL[k] || k)}</b>${esc(exif[k])}</span>`)
    .join('');

  // OCR：云端识别的文字，分数低的会误导模型，这里用颜色区分
  const ocrLines = (data.ocr && data.ocr.lines) || [];
  els.ocrCount.textContent = ocrLines.length ? `· ${ocrLines.length}` : '';
  els.ocrBox.hidden = !ocrLines.length;
  els.ocrChips.innerHTML = ocrLines
    .map((l) => {
      const pct = Math.round((l.score || 0) * 100);
      return `<span class="chip ${pct >= 80 ? 'ok' : 'warn'}"><b>${pct}%</b>${esc(l.text)}</span>`;
    })
    .join('');

  // 图上框选：编号与大图图例共用 Gallery，避免两边对不上
  const boxesHtml = window.Gallery ? Gallery.boxHtml(clues, data.zoom) : '';
  els.overlay.innerHTML = boxesHtml;
  // 有框可藏时才给「隐藏线索」按钮：没框的线索不画框，也就不需要按钮
  els.btnHideClues.hidden = !(clues || []).some((c) => c && Array.isArray(c.box) && c.box.length === 4);

  if (list.length) renderMap(list);

  // 大图正开着就刷新一遍：分析在放大过程中跑完，线索框直接盖上去
  if (window.Gallery && Gallery.refresh) Gallery.refresh();

  // 执行图：流式时已经边跑边填过一遍，中途快照再重放会把播放位置打回开头；
  // 非流式 / 缓存回放靠这里把整张图还原出来。
  if (window.TraceView && !streaming) {
    if (Array.isArray(data.trace)) TraceView.replay(data.trace);
    TraceView.setCached(!!(meta && meta.cached));
    // 结果里只保留前 RAW_CAP 字，超了就在展开层里把话说清楚，别让人以为输出断了
    const rawText = (meta && meta.raw) || '';
    const rawCut = meta && meta.raw_chars > rawText.length;
    TraceView.setRaw(rawText, 'infer',
      rawCut ? `…上面只是前 ${rawText.length} 字，原始返回共 ${meta.raw_chars} 字` : '');
  }
}

/* ---------------- 地图 ---------------- */

const TILE_SOURCES = {
  // 高德：国内稳定、有中文地名。底图是浅色，靠 CSS 反色压成深色
  amap: {
    url: 'https://webrd0{s}.is.autonavi.com/appmaptile?lang=zh_cn&size=1&scale=1&style=8&x={x}&y={y}&z={z}',
    opts: {
      subdomains: ['1', '2', '3', '4'],
      maxZoom: 18,
      attribution: '© 高德地图',
      className: 'tiles-invert',
    },
  },
  // 有天地图 token 的话可以换成官方深色底图
  // tianditu: { url: 'https://t{s}.tianditu.gov.cn/...', opts: {...} },
};

function addTiles(kind) {
  if (state.tileLayer) state.map.removeLayer(state.tileLayer);
  state.tileErrors = 0;
  const src = TILE_SOURCES[kind];
  state.tileLayer = L.tileLayer(src.url, src.opts).addTo(state.map);

  state.tileLayer.on('tileerror', () => {
    state.tileErrors += 1;
    if (state.tileErrors < 8) return;
    state.map.removeLayer(state.tileLayer);
    state.tileLayer = null;
    els.mapTip.textContent = '底图加载失败，仅显示候选点位置';
  });
}

function initMap() {
  if (state.map) return true;

  if (typeof L === 'undefined') {
    els.mapTip.textContent = '地图库未加载（无网络）';
    return false;
  }

  state.map = L.map('map', {
    zoomControl: true,
    attributionControl: true,
    worldCopyJump: true,
  }).setView([30, 105], 3);

  addTiles('amap');
  setTimeout(() => state.map.invalidateSize(), 120);
  return true;
}

function renderMap(list) {
  if (!initMap()) return;

  clearMarkers();
  els.mapTip.textContent = '点击候选卡片可定位';

  const pts = [];

  list.forEach((c, i) => {
    if (typeof c.lat !== 'number' || typeof c.lng !== 'number') return;
    const latlng = [c.lat, c.lng];
    pts.push(latlng);

    // 置信度圆：越有把握圈越小
    if (i === 0) {
      L.circle(latlng, {
        radius: 90000 + (1 - (c.confidence || 0)) * 900000,
        color: '#3ddc97',
        weight: 1,
        fillColor: '#3ddc97',
        fillOpacity: 0.07,
      }).addTo(state.map);
    }

    const icon = L.divIcon({
      className: '',
      html: `<div class="pin p${i + 1}">${i + 1}</div>`,
      iconSize: [24, 24],
      iconAnchor: [12, 12],
    });

    const marker = L.marker(latlng, { icon, title: `${c.city} ${c.country}` })
      .addTo(state.map)
      .bindPopup(`<b>${esc(c.city || c.country)}</b><br>${esc(c.country)} · ${Math.round((c.confidence || 0) * 100)}%`);

    state.markers[i] = marker;
  });

  // 主候选到其余候选的虚线，表达"备选"
  if (pts.length > 1) {
    for (let i = 1; i < pts.length; i++) {
      L.polyline([pts[0], pts[i]], {
        color: '#4da3ff',
        weight: 1,
        dashArray: '4 6',
        opacity: 0.35,
      }).addTo(state.map);
    }
  }

  if (pts.length === 1) {
    state.map.setView(pts[0], 8);
  } else if (pts.length > 1) {
    state.map.fitBounds(L.latLngBounds(pts), { padding: [48, 48], maxZoom: 7 });
  }
}

function clearMarkers() {
  if (!state.map) return;
  state.map.eachLayer((layer) => {
    if (layer !== state.tileLayer) state.map.removeLayer(layer);
  });
  state.markers = [];
}

function resetMap() {
  if (!state.map) return;
  clearMarkers();
  if (!state.tileLayer) addTiles('amap');
  state.map.setView([30, 105], 3);
  els.mapTip.textContent = '等待分析结果';
}

function focusMap(i) {
  const m = state.markers[i];
  if (!m || !state.map) return;
  state.map.flyTo(m.getLatLng(), Math.max(state.map.getZoom(), 6), { duration: 0.7 });
  m.openPopup();
}

/* ---------------- 提示 ---------------- */

let toastTimer = null;
function toast(msg) {
  let el = document.querySelector('.toast');
  if (!el) {
    el = document.createElement('div');
    el.className = 'toast';
    document.body.appendChild(el);
  }
  el.textContent = msg;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.remove(), 6000);
}

/* ---------------- 启动 ---------------- */

if (window.Gallery) {
  gallery = Gallery.mount({
    preview: els.previewImg,
    overlay: els.overlay,
    lightbox: els.lightbox,
    lbImg: els.lbImg,
    lbOverlay: els.lbOverlay,
    lbLegend: els.lbLegend,
    closeBtn: els.lbClose,
    stage: els.lbStage,
    labels: CLUE_LABEL,
    getData: () => state.lastData,
    // 按钮跟着开关走：隐藏时只出照片本身，预览区与大图一起藏
    onToggle: (hidden) => {
      els.btnHideClues.textContent = hidden ? '显示线索' : '隐藏线索';
    },
  });
  // 线索框出来之后才给按钮，没框可藏时不摆一个空按钮
  els.btnHideClues.addEventListener('click', () => {
    if (gallery) gallery.toggle();
  });
}

// 给 render 留个出口：可用 DOM 桩跑一遍，防止 undefined 变量这种低级崩
window.__gdRender = render;
window.__gdGallery = () => gallery;
window.__gdSyncOptions = syncToggleDeps;
window.__gdPingModel = pingModel;
window.__gdOpenCache = openCacheEntry;
window.__gdCacheList = loadCacheList;

loadHealth();
window.addEventListener('focus', loadHealth);
initMap();
setTab(localStorage.getItem('gd.tab') === 'trace' ? 'trace' : 'result', false);
els.mapTip.textContent = '等待分析结果';
