// 在样式加载前确定界面模式，避免新旧版切换时闪屏；仅使用同源脚本以兼容 CSP。
// 服务端在 <html data-ui-default> 上注入本实例的默认模式：
//   studio  = 开发版（设计区 8766）：可用「新版 / 旧版」、Alt+M、?ui= 自由切换；
//   classic = 生产版（运行区 8765）：强制旧版，URL 参数与本地存储一律不生效。
// 这样新版页面只留在开发区，生产不受未验收界面影响，也不必再靠人去点「旧版」。
(() => {
  const root = document.documentElement;
  const canSwitch = root.dataset.uiDefault === 'studio';
  const fallback = canSwitch ? 'modern' : 'classic';
  let mode = '';
  if (canSwitch) {
    const requested = new URLSearchParams(window.location.search).get('ui');
    if (['modern', 'classic'].includes(requested)) mode = requested;
    if (!mode) {
      try { mode = localStorage.getItem('outfit-ui-mode') || ''; }
      catch (_) { mode = ''; }
    }
  }
  mode = ['modern', 'classic'].includes(mode) ? mode : fallback;
  root.dataset.ui = mode;
  root.dataset.layout = mode === 'modern' ? 'studio' : 'classic';
})();
