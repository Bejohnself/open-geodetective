// 缓存分页的方向键逻辑：纯函数 + 键位判定，不碰 DOM，可单独自检。
// 列表顺序约定：最近写入在前（下标 0 = 最新），与 /api/cache 的返回一致。
window.CacheKeys = (function () {
  // 左箭头 → 更旧的一张，右箭头 → 更新的一张，首尾成环。
  function step(index, count, delta) {
    if (!count || count < 1) return -1;
    if (index == null || index < 0 || index >= count) return -1;
    return ((index + delta) % count + count) % count;
  }

  // 哪些 keydown 该切缓存图：
  // - 只看左右箭头，且没有按修饰键（不然会抢走 Alt+← 后退之类的浏览器快捷键）
  // - 焦点在输入框/文本框里时不接管（用户可能正在改模型名）
  // - 大图灯箱开着时不接管，让大图自己优先
  function shouldHandle(e, opts = {}) {
    if (!e) return false;
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return false;
    if (e.altKey || e.ctrlKey || e.metaKey) return false;
    if (opts.inEditable) return false;
    if (opts.lightboxOpen) return false;
    return true;
  }

  function delta(key) {
    // 列表 0 = 最新：左箭头往旧走（下标 +1），右箭头往新走（下标 -1）
    return key === 'ArrowLeft' ? 1 : (key === 'ArrowRight' ? -1 : 0);
  }

  return { step, shouldHandle, delta };
})();
