/* B 方向：云端工作台。仅重组导航 DOM，不接触业务状态与接口。 */
(() => {
  const MODE_KEY = 'outfit-ui-mode';
  const root = document.documentElement;
  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');

  function currentMode() {
    return root.dataset.ui === 'classic' ? 'classic' : 'modern';
  }

  function switchMode() {
    const next = currentMode() === 'modern' ? 'classic' : 'modern';
    try { localStorage.setItem(MODE_KEY, next); } catch (_) { /* 无存储权限时仅本次生效 */ }
    const url = new URL(window.location.href);
    url.searchParams.set('ui', next);
    window.location.replace(url.toString());
  }

  function makeModeButton(extraClass = '') {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = `quiet btn-sm ui-mode-switch ${extraClass}`.trim();
    const modern = currentMode() === 'modern';
    button.textContent = modern ? '旧版' : '新版';
    button.title = modern ? '切回旧版界面（Alt+M）' : '切换到现代化界面（Alt+M）';
    button.setAttribute('aria-label', button.title);
    button.addEventListener('click', switchMode);
    return button;
  }

  function mountModeSwitch() {
    const actions = document.querySelector('.topbar .top-actions');
    if (actions && !actions.querySelector('.ui-mode-switch')) {
      actions.insertBefore(makeModeButton(), document.getElementById('logout-btn'));
    }
    const loginCard = document.querySelector('.login-card');
    if (loginCard && !loginCard.querySelector('.ui-login-mode')) {
      loginCard.append(makeModeButton('ui-login-mode'));
    }
  }

  // 新版只在开发版（data-ui-default="studio"）提供切换入口；生产锁定经典版，
  // 既不注入「新版 / 旧版」按钮，也不响应 Alt+M，避免误切到未验收界面。
  if (root.dataset.uiDefault === 'studio') {
    mountModeSwitch();
    document.addEventListener('keydown', (event) => {
      if (event.altKey && !event.ctrlKey && !event.metaKey && event.key.toLowerCase() === 'm') {
        event.preventDefault();
        switchMode();
      }
    });
  }

  if (currentMode() !== 'modern') return;

  // 保留原按钮与其事件，只移动品牌并为导航增加图标/标签层。
  const icons = {
    'create-view': '试',
    'batch-view': '批',
    'history-view': '历',
    'admin-view': '管',
    'tag-view': '库',
    'styleboard-view': '款',
    'material-view': '索',
    'ps-view': 'PS',
    'imagegen-view': '图',
    'videogen-view': '视',
    'canvas-view': '布',
    external: '↗',
  };
  function makeIcon(glyph) {
    const span = document.createElement('span');
    span.className = 'ui-nav-icon';
    span.setAttribute('aria-hidden', 'true');
    span.textContent = glyph;
    return span;
  }

  const nav = document.querySelector('.tabs');
  const topbar = document.querySelector('.topbar');
  const brand = topbar?.querySelector('.brand');
  if (nav && brand) {
    nav.prepend(brand);
    brand.classList.add('ui-sidebar-brand');
  }
  if (topbar && !topbar.querySelector('.ui-top-context')) {
    const context = document.createElement('div');
    context.className = 'ui-top-context';
    const title = document.createElement('strong');
    title.textContent = '视频生产工作区';
    const sub = document.createElement('small');
    sub.className = 'ui-current-view';
    context.append(title, sub);
    topbar.prepend(context);
  }
  if (nav && !nav.querySelector('.ui-sidebar-note')) {
    const note = document.createElement('div');
    note.className = 'ui-sidebar-note';
    const strong = document.createElement('b');
    strong.textContent = '云端工作台';
    const small = document.createElement('small');
    small.textContent = 'Alt+M 切回旧版';
    note.append(strong, small);
    nav.append(note);
  }

  const allTabs = [...document.querySelectorAll('.tab')];
  for (const tab of allTabs) {
    if (tab.querySelector('.ui-nav-label')) continue;
    const label = tab.textContent.trim();
    tab.textContent = '';
    const text = document.createElement('span');
    text.className = 'ui-nav-label';
    text.textContent = label;
    tab.append(makeIcon(icons[tab.dataset.view] || icons.external), text);
    tab.setAttribute('aria-label', label);
    if (!tab.title) tab.title = label;
  }

  const tabs = [...document.querySelectorAll('.tab[data-view]')];
  function syncTabState() {
    let current = '';
    for (const tab of tabs) {
      const active = tab.classList.contains('active');
      if (active) {
        tab.setAttribute('aria-current', 'page');
        current = tab.querySelector('.ui-nav-label')?.textContent || '';
      } else tab.removeAttribute('aria-current');
    }
    const currentNode = document.querySelector('.ui-current-view');
    if (currentNode) currentNode.textContent = current ? `当前位置 / ${current}` : '当前位置';
  }
  for (const tab of tabs) {
    tab.addEventListener('click', () => {
      if (window.innerWidth > 760 || !nav || nav.scrollWidth <= nav.clientWidth) return;
      const left = tab.offsetLeft - (nav.clientWidth - tab.offsetWidth) / 2;
      nav.scrollTo({ left, behavior: reducedMotion.matches ? 'auto' : 'smooth' });
    });
  }
  syncTabState();
  const tabObserver = new MutationObserver(syncTabState);
  for (const tab of tabs) tabObserver.observe(tab, { attributes: true, attributeFilter: ['class'] });

  const notice = document.getElementById('notice');
  const serviceStatus = document.getElementById('service-status');
  const toast = document.getElementById('toast');
  if (notice) notice.setAttribute('aria-live', 'polite');
  if (serviceStatus) serviceStatus.setAttribute('aria-live', 'polite');
  if (toast) toast.setAttribute('aria-atomic', 'true');

  // 动态记录图片按需加载，上传槽位与首屏主图保持原策略。
  const lazyImageSelector = [
    '.ig-shot img', '.ig-refs-row img', '.detail-slot img',
    '.history-image img', '.batch-sum-slot img', '.vg-refs-inline img',
  ].join(',');
  function enhanceMedia(node) {
    if (!(node instanceof Element)) return;
    const images = node.matches('img') ? [node] : [...node.querySelectorAll('img')];
    for (const image of images) {
      if (!image.hasAttribute('decoding')) image.decoding = 'async';
      if (image.matches(lazyImageSelector) && !image.hasAttribute('loading')) image.loading = 'lazy';
    }
    const videos = node.matches('video') ? [node] : [...node.querySelectorAll('video')];
    for (const video of videos) {
      if (!video.hasAttribute('preload')) video.preload = 'metadata';
    }
  }
  enhanceMedia(document.body);
  let mediaFrame = 0;
  const pendingNodes = new Set();
  const mediaObserver = new MutationObserver((records) => {
    for (const record of records) {
      for (const node of record.addedNodes) {
        if (node.nodeType === Node.ELEMENT_NODE) pendingNodes.add(node);
      }
    }
    if (!pendingNodes.size || mediaFrame) return;
    mediaFrame = requestAnimationFrame(() => {
      for (const node of pendingNodes) enhanceMedia(node);
      pendingNodes.clear();
      mediaFrame = 0;
    });
  });
  mediaObserver.observe(document.body, { childList: true, subtree: true });

  const backTop = document.createElement('button');
  backTop.type = 'button';
  backTop.className = 'ui-back-top hidden';
  backTop.textContent = '↑';
  backTop.title = '回到顶部';
  backTop.setAttribute('aria-label', '回到顶部');
  backTop.addEventListener('click', () => {
    window.scrollTo({ top: 0, behavior: reducedMotion.matches ? 'auto' : 'smooth' });
  });
  document.body.append(backTop);
  let scrollFrame = 0;
  function syncBackTop() {
    backTop.classList.toggle('hidden', window.scrollY < 480);
    scrollFrame = 0;
  }
  window.addEventListener('scroll', () => {
    if (!scrollFrame) scrollFrame = requestAnimationFrame(syncBackTop);
  }, { passive: true });
  syncBackTop();
})();
