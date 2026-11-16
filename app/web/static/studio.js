/* V1 Studio DOM 组织：只移动既有节点、增加预览，不改业务状态与提交字段。 */
(() => {
  'use strict';
  if (document.documentElement.dataset.layout !== 'studio') return;

  const $ = (id) => document.getElementById(id);
  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  };

  function initCreateStudio() {
    const grid = $('create-pane-make');
    const media = grid && grid.querySelector('.panel-media');
    const scene = grid && grid.querySelector('.panel-scene');
    const prompt = grid && grid.querySelector('.panel-prompt');
    const pick = $('template-pick');
    if (!grid || !media || !scene || !prompt || !pick || grid.dataset.studioReady) return;
    grid.dataset.studioReady = 'true';

    const stage = el('article', 'panel studio-template-stage');
    const stageHead = el('div', 'studio-stage-head');
    stageHead.append(el('b', '', '模板视频预览'));
    const mode = el('span', 'studio-stage-mode');
    stageHead.append(mode);
    const screen = el('div', 'studio-stage-screen');
    const caption = el('div', 'studio-stage-caption');
    const captionName = el('strong');
    const captionId = el('span');
    caption.append(captionName, captionId);
    stage.append(stageHead, screen, caption);

    const operations = el('div', 'studio-operations');
    grid.append(stage, operations);
    operations.append(scene, prompt);
    const submit = prompt.querySelector('.submit-block');
    if (submit) grid.append(submit);

    const video = document.createElement('video');
    video.controls = true;
    video.loop = true;
    video.muted = true;
    video.playsInline = true;
    video.preload = 'metadata';
    video.setAttribute('aria-label', '当前模板 9 比 16 视频预览');
    let currentId = '';

    const isSelectedMode = () => document.querySelector('input[name="selection"]:checked')?.value === 'selected';
    const candidates = () => [...pick.querySelectorAll('.template-pick-item:not(:disabled)')];

    function emptyStage(message) {
      currentId = '';
      video.pause();
      video.removeAttribute('src');
      video.load();
      video.remove();
      screen.replaceChildren(el('div', 'studio-stage-empty', message));
      captionName.textContent = '未选择模板';
      captionId.textContent = '9:16';
    }

    function setPreview(item) {
      if (!item) {
        emptyStage('当前筛选没有可预览的已上传模板。调整标签后再试。');
        return;
      }
      const id = String(item.dataset.id || '');
      if (!id) return;
      currentId = id;
      const name = item.dataset.studioName || item.textContent.trim();
      mode.textContent = isSelectedMode() ? '手动挑选 · 点击候选切换' : '自动推荐 · 预览不改变生成清单';
      captionName.textContent = name;
      captionName.title = name;
      captionId.textContent = `模板 ${id} · 9:16`;
      pick.querySelectorAll('.template-pick-item').forEach((node) => {
        node.classList.toggle('is-preview', node === item);
      });
      if (video.dataset.templateId === id && screen.contains(video)) return;
      video.dataset.templateId = id;
      screen.replaceChildren(video);
      video.src = `/api/templates/${encodeURIComponent(id)}/preview`;
      video.load();
    }

    function enhanceCandidates() {
      pick.querySelectorAll('.template-pick-item').forEach((item) => {
        if (item.dataset.studioEnhanced) return;
        item.dataset.studioEnhanced = 'true';
        item.dataset.studioName = item.textContent.trim();
        item.title = `${item.dataset.studioName}\n点击选择；悬停可预览`;
        item.prepend(el('span', 'studio-candidate-art', '9:16'));
      });
    }

    function syncPreview(preferPicked = false) {
      enhanceCandidates();
      const items = candidates();
      const picked = items.filter((item) => item.classList.contains('is-on'));
      const current = items.find((item) => item.dataset.id === currentId);
      const next = (preferPicked && picked[0]) || picked[0] || current || items[0];
      setPreview(next);
    }

    pick.addEventListener('mouseover', (event) => {
      const item = event.target.closest('.template-pick-item');
      if (item && pick.contains(item) && !item.disabled) setPreview(item);
    });
    pick.addEventListener('focusin', (event) => {
      const item = event.target.closest('.template-pick-item');
      if (item && !item.disabled) setPreview(item);
    });
    pick.addEventListener('click', (event) => {
      if (!event.target.closest('.template-pick-item')) return;
      requestAnimationFrame(() => syncPreview(true));
    });
    document.querySelectorAll('input[name="selection"]').forEach((radio) => {
      radio.addEventListener('change', () => requestAnimationFrame(() => syncPreview(true)));
    });
    const observer = new MutationObserver(() => syncPreview());
    observer.observe(pick, { childList: true });
    syncPreview();
  }

  function initWorkspaceMeta() {
    const title = document.querySelector('.ui-top-context strong');
    if (title) title.textContent = '单屏工作区';
    const tabs = document.querySelector('.tabs');
    if (!tabs) return;
    const sync = () => {
      const active = tabs.querySelector('.tab.active[data-view]');
      if (active) document.body.dataset.studioView = active.dataset.view.replace('-view', '');
    };
    const observer = new MutationObserver(sync);
    observer.observe(tabs, { subtree: true, attributes: true, attributeFilter: ['class'] });
    sync();
  }

  function initVideoDefaults() {
    const ratio = $('vg-ratio');
    if (!ratio) return;
    const apply = () => {
      if (ratio.value !== '16:9') return;
      const vertical = [...ratio.options].find((option) => option.value === '9:16');
      if (!vertical) return;
      ratio.value = '9:16';
      ratio.dispatchEvent(new Event('change', { bubbles: true }));
      observer.disconnect();
    };
    const observer = new MutationObserver(apply);
    observer.observe(ratio, { childList: true });
    apply();
  }

  initVideoDefaults();
  initWorkspaceMeta();
  initCreateStudio();
})();
