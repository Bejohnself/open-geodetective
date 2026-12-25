/* 大图查看：双击放大，线索框随图缩放，右侧给出图例。
 *
 * 纯字符串构建（boxHtml / legendHtml）和一层 DOM 挂载分开写，
 * 这样编号与图例能在 Node 里直接断言，不用浏览器。
 */
window.Gallery = (function () {
  const MIN_SCALE = 1;
  const MAX_SCALE = 5;
  const ZOOM_STEP = 1.12;

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, (c) =>
      ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }

  // 相邻线索框尽量用不同颜色与虚实组合，叠在一起时还能靠编号和边框分辨
  const BOX_COLORS = ['#3ddc97', '#4da3ff', '#ff6ad5', '#b392f0', '#ff6b6b', '#22d3ee'];
  const BOX_STYLES = ['solid', 'dashed', 'dotted'];

  function boxStyle(no) {
    const i = Math.max(0, (no || 1) - 1);
    return {
      color: BOX_COLORS[i % BOX_COLORS.length],
      dash: BOX_STYLES[i % BOX_STYLES.length],
    };
  }

  // 只给有 box 的线索编号；编号用原始下标 +1，和图上框一一对应
  function boxedClues(clues) {
    return (clues || [])
      .map((c, i) => ({ c, no: i + 1 }))
      .filter((x) => x.c && Array.isArray(x.c.box) && x.c.box.length === 4);
  }

  // 快照有两种形状：跑完的整包（result.clues）和观察段先推的（顶层 clues）。
  // 大图只在跑完时才取框，双击就会空着——所以统一从这里取
  function cluesOf(data) {
    const result = (data && data.result) || {};
    return result.clues || (data && data.clues) || [];
  }

  function boxHtml(clues, zoom) {
    let html = '';
    // 放大框先画：后画的线索框会压在它上面，编号才不会被虚线框盖住
    if (zoom && Array.isArray(zoom.box) && zoom.box.length === 4) {
      const [zx, zy, zw, zh] = zoom.box;
      const top = zy * 100;
      const labelPos = top < 6 ? 'top:1px;' : '';
      html += `<div class="box zbox" style="left:${zx * 100}%;top:${top}%;width:${zw * 100}%;height:${zh * 100}%;">`
            + `<span style="${labelPos}">放大</span></div>`;
    }
    return html + boxedClues(clues)
      .map(({ c, no }) => {
        const [x, y, w, h] = c.box;
        const top = y * 100;
        const labelPos = top < 6 ? 'top:1px;' : '';
        const st = boxStyle(no);
        return `<div class="box" style="left:${x * 100}%;top:${top}%;width:${w * 100}%;height:${h * 100}%;`
             + `--box-color:${st.color};border-style:${st.dash};">`
             + `<span style="${labelPos}">${no}</span></div>`;
      })
      .join('');
  }

  function legendHtml(clues, zoom, labels) {
    // 没框的线索也列出来：只显示有框的，面板会整片空白，看起来像坏了
    const rows = ((clues || [])
      .map((c, i) => ({ c, no: i + 1 }))
      .filter((x) => x.c && x.c.text))
      .map(({ c, no }) => {
        const label = (labels && labels[c.type]) || c.type || '线索';
        const boxed = Array.isArray(c.box) && c.box.length === 4;
        if (!boxed) {
          return `<li><i class="lb-dot dim"></i><b class="lb-nobox">—</b>${esc(label)} · ${esc(c.text)}</li>`;
        }
        const st = boxStyle(no);
        return `<li><i class="lb-dot" style="--box-color:${st.color};--box-style:${st.dash};"></i>`
             + `<b style="--box-color:${st.color};">${no}</b>${esc(label)} · ${esc(c.text)}</li>`;
      });
    if (zoom && Array.isArray(zoom.box) && zoom.box.length === 4) {
      rows.push(`<li class="lb-zoom"><i class="lb-dot warn"></i><b>放大</b>${esc(zoom.question || '模型申请复核的区域')}</li>`);
    }
    if (!rows.length) {
      return '<p class="lb-empty">分析还在跑，线索会在完成后自动出现</p>';
    }
    return '<h3>图例</h3><ol>' + rows.join('') + '</ol>'
         + '<p class="lb-note">彩色框/虚实边框 = 模型看到的线索（与编号对应）</p>';
  }

  function clampScale(scale) {
    return Math.min(MAX_SCALE, Math.max(MIN_SCALE, scale));
  }

  function mount(opts) {
    const { preview, overlay, lightbox, lbImg, lbOverlay, lbLegend, closeBtn, labels, getData, stage, onToggle } = opts;

    // 线索隐藏：只出照片本身，预览区、大图的框架和大图图例一起藏；
    // 跑完后的 refresh 会把框和图例重新画出来，applyHidden 负责再压住
    let hidden = false;

    function applyHidden() {
      if (overlay) overlay.hidden = hidden;
      lbOverlay.hidden = hidden;
      lbLegend.hidden = hidden;
      if (onToggle) onToggle(hidden);
    }

    function toggle() {
      hidden = !hidden;
      if (hidden) {
        lbLegend.innerHTML = '';
      } else {
        // 隐藏期间图例已置空，恢复时按当前数据重画
        const data = getData();
        const clues = cluesOf(data);
        lbLegend.innerHTML = legendHtml(clues, data && data.zoom, labels);
      }
      applyHidden();
      return hidden;
    }

    // 滚轮缩放：以光标为原点，焦点不会跑掉；撑满后拖拽平移
    let scale = MIN_SCALE;
    let panX = 0;
    let panY = 0;
    let drag = null;

    function apply() {
      stage.style.transform = `translate(${panX}px, ${panY}px) scale(${scale})`;
      stage.classList.toggle('zoomed', scale > 1.001);
      if (scale <= 1.001) {
        panX = 0;
        panY = 0;
        stage.style.transformOrigin = 'center center';
      }
    }

    function resetZoom() {
      scale = MIN_SCALE;
      panX = 0;
      panY = 0;
      drag = null;
      stage.style.transform = '';
      stage.style.transformOrigin = 'center center';
      stage.classList.remove('zoomed', 'dragging');
    }

    function onWheel(e) {
      if (lightbox.hidden) return;
      e.preventDefault();
      const rect = stage.getBoundingClientRect();
      const ox = rect.width ? ((e.clientX - rect.left) / rect.width) * 100 : 50;
      const oy = rect.height ? ((e.clientY - rect.top) / rect.height) * 100 : 50;
      scale = clampScale(scale * (e.deltaY < 0 ? ZOOM_STEP : 1 / ZOOM_STEP));
      if (scale > 1.001) stage.style.transformOrigin = `${ox}% ${oy}%`;
      apply();
    }

    function onDown(e) {
      if (scale <= 1.001) return;
      drag = { x: e.clientX, y: e.clientY, px: panX, py: panY };
      stage.classList.add('dragging');
      e.preventDefault();
    }

    function onMove(e) {
      if (!drag) return;
      panX = drag.px + (e.clientX - drag.x);
      panY = drag.py + (e.clientY - drag.y);
      apply();
    }

    function onUp() {
      drag = null;
      stage.classList.remove('dragging');
    }

    // 长图/慢模型要跑几十秒，中途也想凑近看，所以 open 不再要求结果已经到
    function paint(data) {
      const clues = cluesOf(data);
      lbOverlay.innerHTML = boxHtml(clues, data && data.zoom);
      // 隐藏时图例整栏置空，不是留一条空白边栏
      lbLegend.innerHTML = hidden ? '' : legendHtml(clues, data && data.zoom, labels);
      applyHidden();
    }

    function open() {
      if (!preview.src) return;
      lbImg.src = preview.src;
      paint(getData());
      resetZoom();
      lightbox.hidden = false;
      document.body.classList.add('lb-open');
    }

    // 分析跑完时如果大图正开着，直接把线索框覆盖上去，不用重新双击
    function refresh() {
      if (lightbox.hidden) return;
      paint(getData());
    }

    function close() {
      lightbox.hidden = true;
      document.body.classList.remove('lb-open');
      resetZoom();
    }

    stage.addEventListener('wheel', onWheel, { passive: false });
    stage.addEventListener('mousedown', onDown);
    window.addEventListener('mousemove', onMove);
    window.addEventListener('mouseup', onUp);
    preview.addEventListener('dblclick', open);
    closeBtn.addEventListener('click', close);
    lightbox.addEventListener('click', (e) => {
      if (e.target === lightbox) close();
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && !lightbox.hidden) close();
    });
    return { open, close, refresh, toggle, isHidden: () => hidden };
  }

  return { cluesOf, boxHtml, legendHtml, clampScale, mount };
})();
