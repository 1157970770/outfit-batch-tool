// 在样式加载前确定界面模式，避免新旧版切换时闪屏；仅使用同源脚本以兼容 CSP。
(() => {
  const requested = new URLSearchParams(window.location.search).get('ui');
  let mode = ['modern', 'classic'].includes(requested) ? requested : '';
  if (!mode) {
    try { mode = localStorage.getItem('outfit-ui-mode') || 'modern'; }
    catch (_) { mode = 'modern'; }
  }
  document.documentElement.dataset.ui = mode;
  document.documentElement.dataset.layout = mode === 'modern' ? 'studio' : 'classic';
})();
