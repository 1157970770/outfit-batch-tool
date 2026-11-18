/**
 * 款号定妆图对照表
 *
 * 数据来自 /api/style-board（只读汇总批次）；图片走 /api/style-board/image/<批次>/<n>，
 * 直接读批次 JSON 里记的绝对路径，所以设计区（8766）也能看运行区的生产批次。
 *
 * 一张表：款号列按组合并（rowspan），后面每行一个批次 —— 批次 / 提示词 / 定妆图 / 细节图。
 * 默认只看「有生产记录」的批次（跑过至少一轮或出过片），草稿可勾掉该过滤后看到。
 */
(function () {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const STALE_MS = 60 * 1000;

  const state = {
    snap: null,
    index: new Map(),
    loading: false,
    error: '',
    loadedAt: 0,
    search: '',
    onlyProduced: true,
    onlyDetail: false,
  };
  let bound = false;
  let searchTimer = 0;

  function api(path, options) {
    if (!window.OutfitApp || !window.OutfitApp.api) throw new Error('页面脚本还没加载完，刷新一下再试。');
    return window.OutfitApp.api(path, options);
  }

  const esc = (value) => String(value ?? '').replace(/[&<>"']/g, (ch) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));

  function fmtTime(epoch) {
    const seconds = Number(epoch);
    if (!seconds) return '';
    const d = new Date(seconds * 1000);
    if (Number.isNaN(d.getTime())) return '';
    const pad = (n) => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function summaryLine(snap) {
    const counts = snap.counts || {};
    const parts = [`${counts.styles || 0} 个款号`, `${counts.batches || 0} 个批次`];
    if (counts.produced) parts.push(`${counts.produced} 个有生产记录`);
    if (counts.images) parts.push(`${counts.images} 张参考图`);
    if (counts.skipped) parts.push(`${counts.skipped} 个文件读取失败`);
    return parts.join(' · ');
  }

  // ---------------------------------------------------------------- 渲染

  function render() {
    const board = $('sb-board');
    const empty = $('sb-empty');
    const warn = $('sb-warning');
    const stats = $('sb-stats');
    if (!board) return;
    const snap = state.snap;

    if (warn) {
      const message = (snap && snap.warning) || state.error || '';
      warn.textContent = message;
      warn.classList.toggle('hidden', !message);
    }
    if (!snap) {
      board.innerHTML = state.error ? '' : '<p class="sb-loading muted">正在读取批次…</p>';
      if (empty) empty.classList.add('hidden');
      if (stats) stats.textContent = '';
      return;
    }

    const source = $('sb-source');
    if (source) {
      const root = snap.source_root || '';
      source.textContent = snap.available
        ? `按款号汇总批次：提示词 + 定妆图 + 细节图（只读）。数据源：${root}${snap.external ? '（运行区生产数据）' : ''}`
        : `数据源目录不可用（${root}）：检查 server/web.json 的 style_board_data_root。`;
    }

    const query = state.search.trim().toLowerCase();
    const groups = [];
    let shown = 0;
    (snap.styles || []).forEach((group) => {
      const entries = (group.entries || []).filter((entry) => {
        if (state.onlyProduced && !entry.produced) return false;
        if (state.onlyDetail && !entry.detail_count) return false;
        if (!query) return true;
        const hay = [group.style, entry.batch_no, entry.title, entry.prompt_title, entry.scene,
          entry.owner, ...Object.values(entry.tags || {})].join(' ').toLowerCase();
        return hay.includes(query) || String(entry.prompt || '').toLowerCase().includes(query);
      });
      if (!entries.length) return;
      groups.push({ group, entries });
      shown += entries.length;
    });

    if (stats) stats.textContent = summaryLine(snap) + (shown === (snap.counts || {}).batches ? '' : ` · 当前显示 ${shown} 个批次`);

    state.index = new Map();
    groups.forEach(({ entries }) => entries.forEach((entry) => state.index.set(entry.batch_id, entry)));

    if (!groups.length) {
      board.innerHTML = '';
      if (empty) empty.classList.remove('hidden');
      return;
    }
    if (empty) empty.classList.add('hidden');

    const rows = [];
    groups.forEach(({ group, entries }) => {
      entries.forEach((entry, order) => {
        const cells = [];
        if (order === 0) {
          const meta = [`${entries.length} 批`];
          if (group.image_count) meta.push(`${group.image_count} 图`);
          if (group.produced < entries.length) meta.push(`${entries.length - group.produced} 无记录`);
          cells.push(`<td class="sb-style" rowspan="${entries.length}">
            <span class="sb-style-no">${esc(group.style)}</span>
            <span class="sb-style-meta">${esc(meta.join(' · '))}</span>
          </td>`);
        }
        cells.push(batchCell(entry), promptCell(entry), mainCell(entry), detailCell(entry));
        rows.push(`<tr>${cells.join('')}</tr>`);
      });
    });

    board.innerHTML = `<table class="sb-table">
      <thead><tr>
        <th class="sb-col-style">款号</th>
        <th class="sb-col-batch">批次 / 场景</th>
        <th class="sb-col-prompt">提示词</th>
        <th class="sb-col-main">定妆图</th>
        <th class="sb-col-detail">细节图</th>
      </tr></thead>
      <tbody>${rows.join('')}</tbody>
    </table>`;
  }

  function stateChip(entry) {
    const state = String(entry.state || '');
    const label = entry.state_label || state || '—';
    return `<span class="sb-chip sb-state-${esc(state)}">${esc(label)}</span>`;
  }

  function batchCell(entry) {
    const chips = [stateChip(entry)];
    if (entry.scene) chips.push(`<span class="sb-chip">场景 ${esc(entry.scene)}</span>`);
    if (entry.category) chips.push(`<span class="sb-chip">${esc(entry.category)}</span>`);
    const numbers = [`${entry.done}/${entry.total} 条`];
    if (entry.runs) numbers.push(`${entry.runs} 轮`);
    if (entry.failed) numbers.push(`失败 ${entry.failed}`);
    const when = entry.created_at ? fmtTime(entry.created_at) : '';
    const no = entry.batch_no || entry.batch_id;
    return `<td class="sb-batch">
      <div class="sb-batch-no" title="${esc(no)}">${esc(no)}</div>
      <div class="sb-chips">${chips.join('')}</div>
      <div class="sb-meta">${esc([when, numbers.join(' · ')].filter(Boolean).join(' · '))}</div>
      <div class="sb-meta sb-meta-quiet">${esc(entry.owner ? `创建人 ${entry.owner}` : '')}</div>
    </td>`;
  }

  function promptCell(entry) {
    const prompt = String(entry.prompt || '');
    const head = [];
    if (entry.prompt_title) head.push(`<span class="sb-chip sb-chip-title">${esc(entry.prompt_title)}</span>`);
    if (entry.prompt_id) head.push(`<span class="sb-meta">${esc(entry.prompt_id)}</span>`);
    if (prompt) head.push(`<span class="sb-meta">${esc(prompt.length)} 字</span>`);
    const actions = prompt
      ? `<div class="sb-prompt-actions">
          <button type="button" class="sb-link sb-more" data-batch="${esc(entry.batch_id)}">展开</button>
          <button type="button" class="sb-link sb-copy" data-batch="${esc(entry.batch_id)}">复制</button>
        </div>`
      : '';
    const body = prompt
      ? `<p class="sb-prompt-body">${esc(prompt)}</p>`
      : '<p class="sb-prompt-body sb-prompt-empty muted">没有保存提示词正文' +
        (entry.prompt_id ? `（模板 ${esc(entry.prompt_id)} 已被改写或删除）` : '') + '</p>';
    return `<td class="sb-prompt" data-batch="${esc(entry.batch_id)}">
      <div class="sb-prompt-head">${head.join('')}</div>
      ${body}${actions}
    </td>`;
  }

  function imageFigure(slot, altPrefix, extraClass) {
    if (!slot || !slot.exists) {
      return `<span class="sb-missing muted" title="原图文件已不在数据源目录里">${slot && slot.name ? esc(slot.name) + '（已失效）' : '—'}</span>`;
    }
    const url = `${slot.url}${slot.v ? `?v=${encodeURIComponent(slot.v)}` : ''}`;
    return `<figure class="sb-figure${extraClass ? ' ' + extraClass : ''}">
      <img src="${esc(url)}" loading="lazy" alt="${esc(`${altPrefix} ${slot.name}`)}" data-full="${esc(url)}" data-name="${esc(slot.name)}">
      <figcaption title="${esc(slot.name)}">${esc(slot.name)}</figcaption>
    </figure>`;
  }

  function mainCell(entry) {
    const main = (entry.images || [])[0];
    return `<td class="sb-main">${main ? imageFigure(main, entry.style, 'sb-main-figure') : '<span class="muted">—</span>'}</td>`;
  }

  function detailCell(entry) {
    const details = (entry.images || []).slice(1);
    if (!details.length) return '<td class="sb-detail"><span class="sb-meta">无</span></td>';
    return `<td class="sb-detail">
      <div class="sb-thumbs">${details.map((slot) => imageFigure(slot, entry.style, 'sb-thumb')).join('')}</div>
      <div class="sb-meta">${details.length} 张</div>
    </td>`;
  }

  // ---------------------------------------------------------------- 数据

  async function load(force) {
    if (state.loading) return;
    state.loading = true;
    try {
      const data = await api('/api/style-board');
      state.snap = data;
      state.error = '';
      state.loadedAt = Date.now();
    } catch (err) {
      state.error = err && err.message ? err.message : '读取失败';
    } finally {
      state.loading = false;
      render();
    }
  }

  function enter() {
    bind();
    if (!state.loadedAt || Date.now() - state.loadedAt > STALE_MS) load(false);
    else render();
  }

  // ---------------------------------------------------------------- 交互

  function openLightbox(src, name) {
    const box = $('sb-lightbox');
    if (!box) return;
    const img = box.querySelector('img');
    const caption = box.querySelector('figcaption');
    img.src = src;
    img.alt = name || '';
    caption.textContent = name || '';
    box.classList.remove('hidden');
    document.body.classList.add('sb-lightbox-open');
  }

  function closeLightbox() {
    const box = $('sb-lightbox');
    if (!box) return;
    box.classList.add('hidden');
    box.querySelector('img').removeAttribute('src');
    document.body.classList.remove('sb-lightbox-open');
  }

  async function copyPrompt(batchId) {
    const entry = state.index.get(batchId);
    if (!entry || !entry.prompt) return;
    const toast = (text) => { if (window.OutfitApp && window.OutfitApp.toast) window.OutfitApp.toast(text); };
    try {
      const shared = window.OutfitApp && window.OutfitApp.copyText;
      if (shared) { await shared(entry.prompt); }
      else {
        // app.js 未加载时的兜底：非安全上下文（局域网 http）没有 clipboard API，退到 execCommand。
        const area = document.createElement('textarea');
        area.value = entry.prompt;
        area.style.position = 'fixed';
        area.style.opacity = '0';
        document.body.appendChild(area);
        area.select();
        let copied = false;
        try { copied = document.execCommand('copy'); } finally { area.remove(); }
        if (!copied) throw new Error('浏览器不允许复制，请手动选中文本');
      }
      toast('提示词已复制');
    } catch (err) {
      // 以前这里无论成败都提示「已复制」，用户以为复制成功、粘贴出来是空的。
      toast(`复制失败：${(err && err.message) || '请手动选中文本'}`);
    }
  }

  function bind() {
    if (bound) return;
    bound = true;

    const search = $('sb-search');
    if (search) search.addEventListener('input', () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => { state.search = search.value; render(); }, 150);
    });
    const produced = $('sb-only-produced');
    if (produced) produced.addEventListener('change', () => { state.onlyProduced = produced.checked; render(); });
    const detail = $('sb-only-detail');
    if (detail) detail.addEventListener('change', () => { state.onlyDetail = detail.checked; render(); });
    const refresh = $('sb-refresh');
    if (refresh) refresh.addEventListener('click', () => load(true));
    const print = $('sb-print');
    if (print) print.addEventListener('click', () => window.print());

    const board = $('sb-board');
    if (board) {
      board.addEventListener('click', (event) => {
        const more = event.target.closest('.sb-more');
        if (more) {
          const cell = more.closest('.sb-prompt');
          const open = cell.classList.toggle('sb-expanded');
          more.textContent = open ? '收起' : '展开';
          return;
        }
        const copy = event.target.closest('.sb-copy');
        if (copy) { copyPrompt(copy.dataset.batch); return; }
        const img = event.target.closest('img[data-full]');
        if (img) openLightbox(img.dataset.full, img.dataset.name);
      });
    }

    const box = document.createElement('div');
    box.id = 'sb-lightbox';
    box.className = 'sb-lightbox hidden';
    box.innerHTML = `<button type="button" class="sb-lb-close" aria-label="关闭">×</button>
      <figure><img alt=""><figcaption></figcaption></figure>`;
    box.addEventListener('click', (event) => {
      if (event.target === box || event.target.closest('.sb-lb-close')) closeLightbox();
    });
    document.body.appendChild(box);
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') closeLightbox();
    });
  }

  window.StyleBoardUI = { enter, load };
})();
