(() => {
  const $ = (id) => document.getElementById(id);
  const state = { user: null, service: {}, prompts: [], templates: [], filteredTemplates: [], tagCategories: [], tagValues: {}, tagFilters: {}, upload: null, jobs: [], selectedJob: null, detailStatus: null, timer: null, detailTimer: null, picked: new Set(), showAll: false, submitting: false, rerunDupWarnOnce: false, ownerFilter: '', adminUsers: [], usageOwner: '', usageRows: [], usageTotal: 0, styleUsed: {}, styleUsedTop: '', styleUsedTimer: 0, audioRefs: [], detailFocus: null };
  const statusText = { queued: '等待中', running: '正在生成', succeeded: '已完成', partial: '部分失败', failed: '未完成', canceled: '已取消', interrupted: '已中断', invalid: '无效', expired: '过期', unknown: '结果未知', timeout: '等待超时', success: '成功' };
  const esc = (s) => String(s ?? '');
  // 6 栏位款号标签：读取容器内 [data-tag-slot]，返回 {top:...} 形式（空值丢弃）。
  const TAG_LABELS = { top: '上衣', lining: '内衬', pants: '裤子', shoes: '鞋子', scene: '场景', note: '特殊备注' };
  function collectTagSlots(containerId) {
    const root = $(containerId);
    if (!root) return {};
    const tags = {};
    root.querySelectorAll('input[data-tag-slot]').forEach(input => {
      const value = input.value.trim();
      if (value) tags[input.dataset.tagSlot] = value;
    });
    return tags;
  }
  function fillTagSlots(containerId, tags) {
    const root = $(containerId);
    if (!root) return;
    const source = tags && typeof tags === 'object' ? tags : {};
    root.querySelectorAll('input[data-tag-slot]').forEach(input => {
      input.value = String(source[input.dataset.tagSlot] ?? '');
    });
  }
  // 列表/详情里的一行标签摘要：上衣 AX111 · 内衬 BX222 …（旧数据只有 style_no 也兼容）。
  function tagSummaryText(tags, styleNo) {
    const source = tags && typeof tags === 'object' ? tags : {};
    const parts = Object.entries(source).filter(([slot, value]) => value && TAG_LABELS[slot])
      .map(([slot, value]) => `${TAG_LABELS[slot]} ${value}`);
    if (!parts.length && styleNo) parts.push(`上衣 ${styleNo}`);
    return parts.join(' · ');
  }
  async function api(path, options = {}) {
    const res = await fetch(path, { credentials: 'same-origin', ...options, headers: { ...(options.body ? { 'Content-Type': 'application/json' } : {}), ...(options.headers || {}) } });
    const data = res.status === 204 ? {} : await res.json().catch(() => ({}));
    if (res.status === 401 && path !== '/api/login') showLogin();
    // err.status / err.data 供调用方按状态码分支（如批次删除要区分 403/404/409）。
    // 只是往 Error 上挂两个字段，message 口径不变，老调用方不受影响。
    if (!res.ok) { const err = new Error(data.error || `请求失败（${res.status}）`); err.status = res.status; err.data = data; throw err; }
    return data;
  }
  function toast(text) { const el = $('toast'); el.textContent = text; el.classList.remove('hidden'); clearTimeout(el._timer); el._timer = setTimeout(() => el.classList.add('hidden'), 3200); }
  // 首屏占位在 session 判定后立刻撤掉，登录页/主界面才有机会显示
  function hideBoot() { const el = $('boot-view'); if (el) el.classList.add('hidden'); }
  function showLogin() { hideBoot(); $('app-view').classList.add('hidden'); $('login-view').classList.remove('hidden'); state.user = null; state.showAll = false; clearInterval(state.timer); }
  function showApp() { hideBoot(); $('login-view').classList.add('hidden'); $('app-view').classList.remove('hidden'); state.showAll = false; state.ownerFilter = ''; $('owner-filter').value = ''; $('owner-filter').classList.add('hidden'); $('jobs-heading').textContent = '历史任务'; $('scope-toggle').textContent = '查看全部用户'; $('welcome-user').textContent = state.user.username; $('admin-tab').classList.toggle('hidden', state.user.role !== 'admin'); $('styleboard-tab').classList.toggle('hidden', state.user.role !== 'admin'); $('scope-toggle').classList.toggle('hidden', state.user.role !== 'admin'); restoreView(); }
  // 管理员"查看全部"时的账户维度：scope=all 再加 owner 过滤，普通账号永远只看自己。
  function scopeQuery() {
    if (!(state.user && state.user.role === 'admin' && state.showAll)) return 'mine';
    return state.ownerFilter ? `all&owner=${encodeURIComponent(state.ownerFilter)}` : 'all';
  }
  async function fillOwnerFilter() {
    const select = $('owner-filter');
    const adminAll = state.user && state.user.role === 'admin' && state.showAll;
    select.classList.toggle('hidden', !adminAll);
    // 分组方式对所有账号都有用（按日期 / 按批次），只有「按账户」需要管理员看全部用户。
    const groupBy = $('history-group-by');
    if (groupBy) groupBy.classList.remove('hidden');
    if (!adminAll) { state.ownerFilter = ''; select.value = ''; return; }
    if (!state.adminUsers.length) {
      try { const data = await api('/api/admin/users'); state.adminUsers = data.users || []; } catch (_) { /* 取不到就只留"全部账户" */ }
    }
    const current = state.ownerFilter;
    select.replaceChildren(new Option('全部账户', ''));
    state.adminUsers.forEach(u => select.append(new Option(u.username, u.username)));
    select.value = current;
    if (select.value !== current) state.ownerFilter = '';
  }
  const VIEW_KEY = 'outfit.view';
  // 素材检索是另一个局域网服务（192.168.10.179:8700），内嵌在 tab 里：
  // 首次进入才挂 src（登录首屏不拉外部页面），之后切走再切回保留 iframe 状态。
  function mountMaterialFrame() {
    const frame = $('material-frame');
    if (!frame || frame.getAttribute('src')) return;
    frame.src = frame.dataset.src;
  }
  const materialReload = $('material-reload');
  if (materialReload) materialReload.addEventListener('click', () => {
    const frame = $('material-frame');
    if (frame) frame.src = frame.dataset.src; // 同一地址重新赋值即强制重载
  });
  function switchView(id) {
    document.querySelectorAll('.tab[data-view]').forEach(b => b.classList.toggle('active', b.dataset.view === id));
    document.querySelectorAll('.view').forEach(v => v.classList.toggle('active-view', v.id === id));
    try { localStorage.setItem(VIEW_KEY, id); } catch (_) { /* 隐私模式下存不了，忽略 */ }
    if (id === 'history-view') refreshJobs();
    if (id === 'admin-view') refreshAdmin();
    if (id === 'batch-view' && window.BatchUI) window.BatchUI.enter();
    if (id === 'tag-view' && window.TagUI) window.TagUI.enter();
    if (id === 'material-view') mountMaterialFrame();
    if (id === 'ps-view' && window.PsUI) window.PsUI.enter();
    if (id === 'imagegen-view' && window.ImageGenUI) window.ImageGenUI.enter();
    if (id === 'videogen-view' && window.VideoGenUI) window.VideoGenUI.enter();
    if (id === 'styleboard-view' && window.StyleBoardUI) window.StyleBoardUI.enter();
    if (id !== 'canvas-view' && window.CanvasUI) window.CanvasUI.leave();
    if (id === 'canvas-view' && window.CanvasUI) window.CanvasUI.enter();
  }
  // 回到上次看的页：只在 create/history/admin/tag/material/ps/imagegen/canvas 之间恢复。
  // 批次页有自己的状态机（进入即加载批次），刷新时自动跳过去容易让人以为"上次的任务还在"。
  function restoreView() {
    let saved = '';
    try { saved = localStorage.getItem(VIEW_KEY) || ''; } catch (_) { return; }
    if (!['create-view', 'history-view', 'admin-view', 'tag-view', 'material-view', 'ps-view', 'imagegen-view', 'videogen-view', 'styleboard-view', 'canvas-view'].includes(saved)) return;
    const tab = document.querySelector(`.tab[data-view="${saved}"]`);
    if (!tab || tab.classList.contains('hidden')) return;
    if (!document.getElementById(saved)) return;
    switchView(saved);
  }
  document.querySelectorAll('.tab[data-view]').forEach(b => b.addEventListener('click', () => switchView(b.dataset.view)));

  $('login-form').addEventListener('submit', async (event) => {
    event.preventDefault(); $('login-error').classList.add('hidden');
    try { const data = await api('/api/login', { method: 'POST', body: JSON.stringify({ username: $('login-name').value.trim(), password: $('login-password').value }) }); state.user = data.user; await bootstrap(); }
    catch (err) { $('login-error').textContent = err.message; $('login-error').classList.remove('hidden'); }
  });
  $('logout-btn').addEventListener('click', async () => { try { await api('/api/logout', { method: 'POST' }); } catch (_) {} showLogin(); });

  // 开发版标记：登录页靠 /healthz、登录后靠 /api/bootstrap，两处都调用这里
  function markDev(isDev) {
    const on = Boolean(isDev);
    document.querySelectorAll('.dev-badge').forEach(el => el.classList.toggle('hidden', !on));
    document.title = on ? '换装视频工作台（开发版）' : '换装视频工作台';
  }

  // 提示词模板下拉：bootstrap 与管理页保存后共用，避免两处各写一遍。
  function applyPrompts(prompts) {
    state.prompts = Array.isArray(prompts) ? prompts : [];
    const promptSelect = $('prompt-select');
    const previous = promptSelect.value;
    promptSelect.replaceChildren();
    for (const p of state.prompts) {
      const o = document.createElement('option');
      o.value = p.id; o.textContent = p.title; o.dataset.body = p.body || '';
      promptSelect.append(o);
    }
    if (previous && [...promptSelect.options].some(o => o.value === previous)) promptSelect.value = previous;
    $('prompt-body').value = promptSelect.selectedOptions[0]?.dataset.body || '';
    updatePromptCount();
    if (window.BatchUI && window.BatchUI.refreshPrompts) window.BatchUI.refreshPrompts();
  }

  async function refreshPrompts() {
    const data = await api('/api/bootstrap');
    applyPrompts(data.prompts || []);
  }

  /* ---------------- 参考音源库（管理页上传 / 试跑页选择） ----------------
     列表来自 /api/bootstrap 的 service.audio_refs；上传/删除后返回新列表，
     两处视图共用这一个渲染入口，避免「传完了下拉框还是旧的」。 */
  function audioRefUrl(id) { return `/api/audio-refs/${encodeURIComponent(id)}/file`; }
  function formatAudioSize(size) {
    const n = Number(size) || 0;
    return n >= 1024 * 1024 ? `${(n / (1024 * 1024)).toFixed(1)} MB` : `${Math.max(1, Math.round(n / 1024))} KB`;
  }
  function playAudioRef(id) {
    const player = $('audio-ref-player');
    if (!player || !id) return;
    if (player.dataset.refId === id && !player.paused) { player.pause(); return; }
    if (player.dataset.refId !== id) { player.src = audioRefUrl(id); player.dataset.refId = id; }
    player.currentTime = 0;
    player.play().catch(err => toast(`试听失败：${err.message || err}`));
  }
  function applyAudioRefs(items) {
    state.audioRefs = Array.isArray(items) ? items : [];
    const select = $('audio-ref-select');
    if (select) {
      const previous = select.value;
      select.replaceChildren();
      const none = document.createElement('option');
      none.value = ''; none.textContent = state.audioRefs.length ? '不使用参考音源' : '（音源库为空）';
      select.append(none);
      state.audioRefs.forEach(item => {
        const option = document.createElement('option');
        option.value = item.id;
        option.textContent = `${item.name || '未命名'}（${formatAudioSize(item.size)}）`;
        select.append(option);
      });
      select.disabled = !state.audioRefs.length;
      if (previous && state.audioRefs.some(item => item.id === previous)) select.value = previous;
    }
    const hint = $('audio-ref-hint');
    if (hint) hint.textContent = state.audioRefs.length
      ? `音源库共 ${state.audioRefs.length} 条；选中的音源随任务一起提交，生成的声音会参考它。`
      : '音源库为空时，请管理员到「管理 → 参考音源库」上传。';
    if ($('audio-ref-play')) $('audio-ref-play').disabled = !select || !select.value;
    renderAdminAudioRefs();
    if (typeof updateSummary === 'function') updateSummary();
  }
  function renderAdminAudioRefs() {
    const root = $('audio-refs-list');
    if (!root) return;
    root.replaceChildren();
    if (!state.audioRefs.length) {
      const empty = document.createElement('p');
      empty.className = 'muted';
      empty.textContent = '音源库还是空的：选一个 MP3 / WAV 上传后，试跑页就能选它了。';
      root.append(empty);
      return;
    }
    for (const item of state.audioRefs) {
      const row = document.createElement('div');
      row.className = 'audio-ref-item';
      const name = document.createElement('b');
      name.textContent = item.name || '未命名';
      const info = document.createElement('span');
      info.className = 'muted';
      const when = item.created_at ? new Date(item.created_at * 1000).toLocaleString('zh-CN') : '';
      info.textContent = `${formatAudioSize(item.size)}${when ? ` · ${when}` : ''}${item.owner ? ` · ${item.owner}` : ''}`;
      const play = document.createElement('button');
      play.type = 'button'; play.className = 'quiet btn-sm'; play.textContent = '试听';
      play.addEventListener('click', () => playAudioRef(item.id));
      const del = document.createElement('button');
      del.type = 'button'; del.className = 'quiet btn-sm'; del.textContent = '删除';
      del.addEventListener('click', async () => {
        if (!confirm(`删除音源「${item.name || '未命名'}」？\n\n文件会从 COS 一起删掉；已经在跑的任务不受影响。`)) return;
        try {
          const result = await api(`/api/audio-refs/${encodeURIComponent(item.id)}`, { method: 'DELETE' });
          applyAudioRefs(result.items || []);
          toast('音源已删除。');
        } catch (err) { toast(err.message); }
      });
      const actions = document.createElement('div');
      actions.className = 'audio-ref-actions';
      actions.append(play, del);
      row.append(name, info, actions);
      root.append(row);
    }
  }
  function readAudioAsDataUrl(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || ''));
      reader.onerror = () => reject(new Error('读取音频失败，请重新选择。'));
      reader.readAsDataURL(file);
    });
  }

  async function bootstrap() {
    const data = await api('/api/bootstrap'); state.user = data.user; state.service = data.service; state.prompts = data.prompts || []; showApp();
    // 图片槽位上限以后端为准（官方 reference_image 上限 10），前端不硬编码。
    if (window.ImageSlots) {
      window.ImageSlots.configure({ max: Number(data.service.max_images) || 10 });
      if (typeof renderImageSlots === 'function') renderImageSlots();
    }
    const ready = Number(data.service.source_ready_templates || 0);
    $('service-status').textContent = data.service.templates_error ? '视频场景暂不可用'
      : `${data.service.templates_count} 个${data.service.tag_filter_enabled ? '已标注视频场景' : '视频场景'}已就绪${data.service.templates_count ? `（${ready} 个可生成）` : ''}`;
    $('server-summary').textContent = `${data.service.provider || 'Wan3'} · 本机服务`;
    // 开发版标记由后端下发（web.json → dev_mode），生产环境永远不亮
    markDev(data.service.dev_mode);
    if (data.service.notice) { $('notice').textContent = data.service.notice; $('notice').classList.remove('hidden'); }
    else if (data.service.manifest_warning) { $('notice').textContent = `${data.service.manifest_warning}；页面按上一次可用的索引展示，后端稍后会自动重试。`; $('notice').classList.remove('hidden'); }
    if (data.service.templates_error) { $('notice').textContent = '视频场景暂时无法加载，请联系管理员。'; $('notice').classList.remove('hidden'); }
    else if (!data.service.manifest_warning && data.service.templates_count && !ready) { $('notice').textContent = `${data.service.templates_count} 个场景已标注标签，但都还没上传到云端模板库：现在可以按标签筛选和预览，生成功能要等上传完成。`; $('notice').classList.remove('hidden'); }
    $('count-select').querySelectorAll('option').forEach(o => { if (Number(o.value) > data.service.max_items) o.disabled = true; });
    applyPrompts(state.prompts);
    applyAudioRefs(data.service.audio_refs || []);
    // 人物库：A=秦磊（历史库），B/C…=后续新增人物。切换后模板与标签都按库重新拉。
    if (window.PersonaUI) { PersonaUI.apply(data.service); renderPersonaSwitch(); }
    // 视频模型选择器：选项来自后端（wan_api.VIDEO_MODELS），页面不写死模型名。
    fillVideoModelSelect('model-select');
    await loadTemplates(); updateSummary(); await refreshJobs();
    clearInterval(state.timer); state.timer = setInterval(() => { if (!document.hidden) refreshJobs(); }, 3500);
  }
  /* ---------- 人物库（小批量页） ----------
     人物库是模板视频的分库维度，后端按 persona 下发候选与标签取值；切库等于换一套模板，
     所以切完要清掉上一库的标签勾选与已选模板，避免「A 库勾的场景 + B 库的模板」混用。 */
  function personaId() {
    return (window.PersonaUI && PersonaUI.isEnabled()) ? PersonaUI.current() : '';
  }
  function renderPersonaSwitch() {
    if (!window.PersonaUI) return;
    PersonaUI.render('create-persona', {
      onChange: (id) => {
        state.picked.clear();
        state.tagFilters = {};
        document.querySelectorAll('.tag-filter-input').forEach(input => { input.checked = false; });
        loadTemplates();
        toast(`已切换到人物库 ${PersonaUI.chipLabel(id)}，候选已重新加载。`);
      },
    });
  }

  async function loadTemplates() {
    try {
      const persona = personaId();
      const data = await api(`/api/templates${persona ? `?persona=${encodeURIComponent(persona)}` : ''}`);
      state.templates = data.items || [];
      state.tagCategories = data.categories || [];
      state.tagValues = data.tag_values || {};
      // /api/templates 也带 personas + 每个库的候选数：上传/停用后切回小批量页数字要跟着变。
      if (window.PersonaUI) { PersonaUI.apply(data); renderPersonaSwitch(); }
      renderTagFilters();
      refreshFilteredTemplates();
    } catch (err) { $('notice').textContent = err.message; $('notice').classList.remove('hidden'); }
    if (window.BatchUI && window.BatchUI.onTemplates) window.BatchUI.onTemplates();
  }

  function collectTagFilters() {
    const filters = {};
    document.querySelectorAll('.tag-filter-input:checked').forEach(input => {
      const category = input.dataset.category;
      (filters[category] ||= []).push(input.value);
    });
    return filters;
  }

  function matchesTagFilters(template, filters) {
    return Object.entries(filters).every(([category, selected]) =>
      selected.some(tag => (template.tags || []).includes(tag) && (template.tag_categories || {})[tag] === category)
    );
  }

  // 款号-模板防重标记：按上衣款号查已用模板（批次生产才记账，小批量不计入）。
  // 挑选网格由 renderPickGrid 重建，已用过的场景自动挂【已用】徽标。
  function paintTemplateUsed() {
    renderPickGrid();
  }
  async function refreshStyleUsed() {
    const top = collectTagSlots('style-tags').top || '';
    state.styleUsedTop = top;
    if (!top) { state.styleUsed = {}; paintTemplateUsed(); return; }
    try {
      const data = await api(`/api/style-usage?top=${encodeURIComponent(top)}`);
      if (state.styleUsedTop !== top) return;   // 输入又变了，丢弃过期结果
      state.styleUsed = data.used || {};
    } catch { state.styleUsed = {}; }
    paintTemplateUsed();
  }
  function scheduleStyleUsed() {
    clearTimeout(state.styleUsedTimer);
    state.styleUsedTimer = setTimeout(refreshStyleUsed, 400);
  }
  // 该款号已用过的候选模板数量（提交前确认用）。
  function usedCount(ids) {
    return (ids || []).filter(id => state.styleUsed[id]).length;
  }

  function renderTagFilters() {
    const card = $('tag-filter-card');
    const root = $('tag-filter-groups');
    root.replaceChildren();
    const categories = state.tagCategories.length ? state.tagCategories : Object.keys(state.tagValues);
    const hasAny = categories.some(category => (state.tagValues[category] || []).length);
    card.classList.toggle('hidden', !hasAny);
    if (!hasAny) return;
    for (const category of categories) {
      const tags = state.tagValues[category] || [];
      if (!tags.length) continue;
      const group = document.createElement('fieldset');
      group.className = 'tag-filter-group';
      const legend = document.createElement('legend');
      legend.textContent = category;
      group.append(legend);
      const options = document.createElement('div');
      options.className = 'tag-filter-options';
      for (const tag of tags) {
        const label = document.createElement('label');
        label.className = 'tag-filter-option';
        const input = document.createElement('input');
        input.type = 'checkbox'; input.className = 'tag-filter-input';
        input.dataset.category = category; input.value = tag;
        input.addEventListener('change', refreshFilteredTemplates);
        const text = document.createElement('span'); text.textContent = tag;
        label.append(input, text); options.append(label);
      }
      group.append(options); root.append(group);
    }
  }

  function refreshFilteredTemplates() {
    state.tagFilters = collectTagFilters();
    state.filteredTemplates = state.templates.filter(template => matchesTagFilters(template, state.tagFilters));
    // 挑选网格跟着筛选走：已不在筛选结果里的选中项剔除
    const validIds = new Set(state.filteredTemplates.map(template => String(template.id)));
    for (const id of [...state.picked]) if (!validIds.has(id)) state.picked.delete(id);
    renderPickGrid();
    const count = state.filteredTemplates.length;
    const readyCount = state.filteredTemplates.filter(template => template.ready).length;
    const filterActive = Object.keys(state.tagFilters).length > 0;
    $('tag-filter-summary').textContent = filterActive
      ? `匹配 ${count} / ${state.templates.length} 个场景${count && !readyCount ? '（均未上传云端）' : ''}`
      : `${state.templates.length} 个可用场景${state.templates.length && !readyCount ? '（均未上传云端）' : ''}`;
    const cap = Math.min(Number(state.service.max_items || 20), count);
    const countSelect = $('count-select');
    [...countSelect.options].forEach(option => { option.disabled = Number(option.value) > cap; });
    if (count > 0 && Number(countSelect.value) > cap) {
      const fallback = [...countSelect.options].find(option => !option.disabled);
      if (fallback) countSelect.value = fallback.value;
    }
    updateTemplatePreview();
    updateSummary();
    syncCountButtons();
    paintTemplateUsed();
  }

  /* 我来挑选：从筛选结果里点选，最多 3 个（与生成数量上限一致，1–3 条走快速通道）。
     未上传云端的场景置灰不可选；款号用过的挂【已用】徽标提醒但不拦。 */
  const PICK_MAX = 3;

  /* 模板编号转数字用于兜底排序（'051' → 51；非纯数字给 -1 沉底），保证同批上传的按编号稳定排列。 */
  function pickIdNum(value) {
    const n = Number(String(value || '').trim());
    return Number.isFinite(n) ? n : -1;
  }

  /* 新上传的排最前：上传时间倒序；没记录上传时间的（历史导入 = 0）垫底，同时间按编号倒序。
     编号是随上传递增的，所以老数据即使没有时间戳，编号大的也基本更晚进库。 */
  function sortPickNewest(list) {
    return [...list].sort((a, b) => {
      const ua = Number(a.uploaded_at || 0);
      const ub = Number(b.uploaded_at || 0);
      if (ua !== ub) return ub - ua;
      return pickIdNum(b.id) - pickIdNum(a.id);
    });
  }

  /* 只在 hover 时露出的上传日期，帮使用者确认「这条是不是新传的」；没记录就说没记录，别编。 */
  function pickUploadText(template) {
    const ts = Number(template.uploaded_at || 0);
    if (!ts) return '上传日期未知';
    const d = new Date(ts * 1000);
    const pad = (n) => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())} 上传`;
  }

  function renderPickGrid() {
    const root = $('template-pick');
    if (!root) return;
    root.replaceChildren();
    if (!state.filteredTemplates.length) {
      const empty = document.createElement('span');
      empty.className = 'muted';
      empty.textContent = '当前筛选没有匹配的视频场景。';
      root.append(empty);
      return;
    }
    for (const template of sortPickNewest(state.filteredTemplates)) {
      const id = String(template.id);
      const item = document.createElement('button');
      item.type = 'button';
      item.className = 'template-pick-item';
      item.dataset.id = id;
      item.textContent = `${template.name}（${id}）`;
      const uploadText = pickUploadText(template);
      if (!template.ready) {
        item.classList.add('is-unready');
        item.disabled = true;
        item.title = `尚未上传云端，不能生成。${uploadText}`;
      } else {
        if (state.styleUsed[id]) { item.classList.add('is-used'); item.title = `${template.name}（${id}）\n款号已用过该模板（仅提醒，可重复使用）\n${uploadText}`; }
        else item.title = `${template.name}（${id}）\n${uploadText}`;
        item.setAttribute('aria-pressed', state.picked.has(id) ? 'true' : 'false');
        item.addEventListener('click', () => {
          if (state.picked.has(id)) state.picked.delete(id);
          else {
            if (state.picked.size >= PICK_MAX) return toast(`一次最多挑 ${PICK_MAX} 个视频场景，先取消一个再选。`);
            state.picked.add(id);
          }
          root.querySelectorAll('.template-pick-item').forEach((node) => {
            const on = state.picked.has(node.dataset.id);
            node.classList.toggle('is-on', on);
            node.setAttribute('aria-pressed', on ? 'true' : 'false');
          });
          updateTemplatePreview();
          updateSummary();
        });
      }
      item.classList.toggle('is-on', state.picked.has(id));
      root.append(item);
    }
  }

  $('clear-tag-filter').addEventListener('click', () => {
    document.querySelectorAll('.tag-filter-input').forEach(input => { input.checked = false; });
    refreshFilteredTemplates();
  });

  document.querySelectorAll('input[name="selection"]').forEach(r => r.addEventListener('change', () => {
    const selected = document.querySelector('input[name="selection"]:checked').value === 'selected';
    $('template-wrap').classList.toggle('hidden', !selected); $('count-wrap').classList.toggle('hidden', selected);
    updateTemplatePreview(); updateSummary();
  }));
  ['count-select','resolution','duration','opt-audio','model-select'].forEach(id => $(id).addEventListener('change', updateSummary));
  // 换模型时说明文字跟着换（HappyWan 的时长口径不同），摘要由上面的 change 同步。
  $('model-select').addEventListener('change', () => updateVideoModelHint('model-select'));
  // 参考音源下拉：换了选择要同步按钮可用态与摘要里的「参考音源 xxx」。
  $('audio-ref-select').addEventListener('change', () => {
    if ($('audio-ref-play')) $('audio-ref-play').disabled = !$('audio-ref-select').value;
    updateSummary();
  });
  $('audio-ref-play').addEventListener('click', () => {
    const id = $('audio-ref-select').value;
    if (!id) return toast('先选一条参考音源再试听。');
    playAudioRef(id);
  });
  // 数量用小分段控件代替下拉：值仍写进隐藏的 #count-select，
  // 这样上限裁剪、可用场景不足时的禁用逻辑都还能复用原来的 options.disabled。
  function syncCountButtons() {
    const select = $('count-select');
    document.querySelectorAll('#count-buttons button').forEach(btn => {
      const option = [...select.options].find(o => o.value === btn.dataset.count);
      const active = btn.dataset.count === select.value;
      btn.disabled = !option || option.disabled;
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    });
  }
  $('count-buttons').addEventListener('click', (event) => {
    const btn = event.target.closest('button[data-count]');
    if (!btn || btn.disabled) return;
    $('count-select').value = btn.dataset.count;
    $('count-select').dispatchEvent(new Event('change'));
  });
  $('prompt-select').addEventListener('change', () => { $('prompt-body').value = $('prompt-select').selectedOptions[0]?.dataset.body || ''; updatePromptCount(); updateSummary(); });
  $('prompt-body').addEventListener('input', () => { updatePromptCount(); updateSummary(); });
  document.querySelectorAll('#style-tags input[data-tag-slot]').forEach(input => input.addEventListener('input', () => { updateSummary(); scheduleStyleUsed(); }));
  function updatePromptCount() { $('prompt-length').textContent = `${$('prompt-body').value.length} / 4000`; }
  function templateLabel(id) {
    const template = state.templates.find(item => String(item.id) === id);
    return template ? template.name : id;
  }
  /* 「我来挑选」最多 3 个场景，每个都要在左栏看到画面。
     复用已有 cell：增删一个场景时其它视频不重建、不重新加载，也不会跳回开头。 */
  function updateTemplatePreview() {
    const selected = document.querySelector('input[name="selection"]:checked').value === 'selected';
    const wrap = $('image-preview-wrap');
    const root = $('template-preview-list');
    if (!wrap || !root) return;
    const ids = selected ? [...state.picked] : [];
    if (!ids.length) {
      for (const cell of root.querySelectorAll('.template-preview-cell')) {
        const video = cell.querySelector('video');
        if (video) { video.pause(); video.removeAttribute('src'); if (video.load) video.load(); }
        cell.remove();
      }
      wrap.classList.add('hidden');
      return;
    }
    wrap.classList.remove('hidden');
    const keep = new Set(ids);
    for (const cell of [...root.querySelectorAll('.template-preview-cell')]) {
      if (keep.has(cell.dataset.id)) continue;
      const video = cell.querySelector('video');
      if (video) { video.pause(); video.removeAttribute('src'); if (video.load) video.load(); }
      cell.remove();
    }
    ids.forEach((id, index) => {
      let cell = [...root.querySelectorAll('.template-preview-cell')].find(node => node.dataset.id === id);
      if (!cell) {
        cell = document.createElement('figure');
        cell.className = 'template-preview-cell';
        cell.dataset.id = id;
        cell.setAttribute('role', 'listitem');
        const video = document.createElement('video');
        video.className = 'template-preview';
        video.controls = true;
        video.loop = true;
        video.muted = true;
        video.playsInline = true;
        video.preload = 'metadata';
        video.src = `/api/templates/${encodeURIComponent(id)}/preview`;
        // 选中场景即自动播放 + 循环：muted 是浏览器允许自动播放的前提（模板视频本身无音轨）。
        // 被浏览器策略拦下时不报错，控制条仍在，用户手点一次即可。
        const started = video.play();
        if (started && typeof started.catch === 'function') started.catch(() => {});
        const caption = document.createElement('figcaption');
        caption.className = 'template-preview-caption';
        cell.append(video, caption);
      }
      const caption = cell.querySelector('.template-preview-caption');
      const name = templateLabel(id);
      caption.textContent = `场景 ${index + 1} · ${name}`;
      caption.title = `${name}（${id}）`;
      if (root.children[index] !== cell) root.insertBefore(cell, root.children[index] || null);
    });
  }
  function selectedCount() {
    return document.querySelector('input[name="selection"]:checked').value === 'selected'
      ? state.picked.size : Number($('count-select').value);
  }
  function videoModels() { return (state.service && state.service.video_models) || []; }
  function videoModelLabel(value) {
    const key = String(value || '');
    if (!key) return '';
    const item = videoModels().find(model => model.value === key);
    return item ? item.label : key;
  }
  // 视频模型下拉：选项与说明都来自后端 bootstrap（video_models），空值时落服务端默认。
  function fillVideoModelSelect(id, preferred) {
    const node = $(id);
    if (!node) return;
    const models = videoModels();
    if (!models.length) { node.classList.add('hidden'); return; }
    node.replaceChildren(...models.map(model => new Option(model.label, model.value)));
    const fallback = (state.service && state.service.default_video_model) || models[0].value;
    const wanted = preferred || fallback;
    node.value = models.some(model => model.value === wanted) ? wanted : models[0].value;
    updateVideoModelHint(id);
  }
  function updateVideoModelHint(id) {
    const node = $(id);
    if (!node) return;
    const hint = $(id === 'model-select' ? 'model-hint' : 'batch-model-hint');
    if (!hint) return;
    const item = videoModels().find(model => model.value === node.value);
    hint.textContent = item ? (item.hint || '') : '';
  }

  function updateSummary() {
    const count = selectedCount(); const prompt = state.prompts.find(p => p.id === $('prompt-select').value);
    const selectedPreset = $('prompt-select').selectedOptions[0];
    const edited = selectedPreset && $('prompt-body').value.trim() !== (selectedPreset.dataset.body || '').trim();
    const available = state.filteredTemplates.length;
    const readyAvailable = state.filteredTemplates.filter(template => template.ready).length;
    $('summary-title').textContent = available ? `准备生成 ${count} 条视频` : '当前标签筛选没有匹配的视频';
    const style = collectTagSlots('style-tags').top || '';
    const withAudio = $('opt-audio') && $('opt-audio').checked;
    const refSelect = $('audio-ref-select');
    const refItem = refSelect && refSelect.value
      ? state.audioRefs.find(item => item.id === refSelect.value) : null;
    const refLabel = refItem ? ` · 参考音源 ${refItem.name || '未命名'}` : '';
    const setting = `${videoModelLabel($('model-select').value) ? `${videoModelLabel($('model-select').value)} · ` : ''}${$('resolution').value} · ${$('duration').value === '-1' ? '跟随场景时长' : `${$('duration').value} 秒`}${withAudio ? ' · 带声音' : ''}${refLabel} · ${prompt ? prompt.title : '标准换装'}${style ? ` · 上衣 ${style}` : ''}${edited ? ' · 已微调提示词' : ''}`;
    const persona = (window.PersonaUI && PersonaUI.isEnabled()) ? ` · 人物库 ${PersonaUI.chipLabel(PersonaUI.current())}` : '';
    $('summary-detail').textContent = `${setting}${persona} · 筛选后 ${available} 个场景${available && !readyAvailable ? ' · 尚未上传云端，暂不能生成' : ''}`;
    $('submit-btn').disabled = state.submitting || !available || !readyAvailable || !count || count > available;
    // 数量是分段按钮：值改了还要把高亮同步过去，否则点了没反应（值其实变了）
    syncCountButtons();
  }

  // 多图槽位：定妆图 = 槽位 1，细节图 = 槽位 2–10，删除后自动左移（图N 不错位）。
  const fileInput = $('image-file');
  const imageSlots = window.ImageSlots;
  state.images = imageSlots.createSlotState();
  const maxImages = Number((state.service || {}).max_images);
  if (Number.isFinite(maxImages) && maxImages > 0) imageSlots.configure({ max: maxImages });
  const renderImageSlots = () => {
    // 事件委托由 bindSlotEvents 持有；这里只重建 DOM + 更新说明文字。
    // inputId 让空槽渲染成 <label for="image-file">，点击即可原生打开文件选择器。
    imageSlots.renderSlots($('image-slots'), state.images, { inputId: 'image-file' });
    $('image-info').classList.remove('is-warn');
    $('image-info').textContent = state.images.length
      ? `已选 ${state.images.length} / ${imageSlots.maxSlots} 张 · 槽位 1 是定妆图，其余依次为图2…图${state.images.length}`
      : '槽位 1 必填：定妆图；细节图可选，最多 9 张。';
  };
  imageSlots.bindSlotEvents($('image-slots'), fileInput, state.images, {
    onChange: renderImageSlots,
    // 被拒的图必须显眼：灰字太小，用户会以为「点了没反应」
    onError: (text) => {
      $('image-info').textContent = text;
      $('image-info').classList.add('is-warn');
      toast(text);
    },
  });
  // 局域网 http 不是安全上下文，navigator.clipboard 不可用；即使可用也可能因文档
  // 未聚焦 / 权限被拒（NotAllowedError）而 reject。两条路都兜住，全站复制都走这里。
  async function copyText(text) {
    const value = String(text ?? '');
    if (navigator.clipboard && window.isSecureContext) {
      try { await navigator.clipboard.writeText(value); return; }
      catch (_) { /* 落到下面的 execCommand 兜底 */ }
    }
    const area = document.createElement('textarea');
    area.value = value;
    area.setAttribute('readonly', '');
    // 不能只靠 top:-1000px：部分浏览器把移出视口的元素当不可见，select() 选不中，copy 直接返回 false。
    area.style.cssText = 'position:fixed;top:0;left:0;width:1px;height:1px;padding:0;border:0;opacity:0';
    const active = document.activeElement;
    document.body.append(area);
    area.select();
    area.setSelectionRange(0, value.length);
    let copied = false;
    try { copied = document.execCommand('copy'); } finally {
      area.remove();
      if (active && typeof active.focus === 'function') active.focus();
    }
    if (!copied) throw new Error('浏览器不允许复制，请手动选中文本');
  }
  $('copy-prompt').addEventListener('click', async () => {
    const text = $('prompt-body').value.trim();
    if (!text) { toast('提示词是空的。'); return; }
    try {
      await copyText(text);
      toast('提示词已复制，可直接粘贴到 RunningHub。');
    } catch (err) {
      toast(`复制失败：${err.message}`);
    }
  });

  $('submit-btn').addEventListener('click', async () => {
    // 重跑带进来的槽位只有 uploadId（图已在服务器上），没有本地 File，同样算已就绪。
    if (!state.images.length || !(state.images[0].file || state.images[0].uploadId))
      return showCreateError('请先在槽位 1 上传定妆图。');
    const selection = document.querySelector('input[name="selection"]:checked').value; const count = selectedCount();
    const pickedIds = [...state.picked];
    const promptBody = $('prompt-body').value.trim();
    if (!state.filteredTemplates.length) return showCreateError('当前标签筛选没有匹配的视频场景，请清除或调整筛选条件。');
    if (selection === 'selected' && !pickedIds.length) return showCreateError('请先在「视频场景」里点选 1–3 个场景。');
    if (!count || count > state.filteredTemplates.length) return showCreateError(`当前筛选只有 ${state.filteredTemplates.length} 个视频场景，请减少生成数量。`);
    if (!promptBody) return showCreateError('提示词不能为空，请选择模板或填写内容。');
    if (promptBody.length > 4000) return showCreateError('提示词最多 4000 个字符。');
    // 同款号防重（软拦截）：上衣款号已用过的模板再提交，弹确认让使用者自己定夺。
    const topNow = collectTagSlots('style-tags').top || '';
    // 「重跑」本来就是明确要再做同一个场景，不再弹「款号已用过」的软提醒。
    if (topNow && state.styleUsedTop === topNow && !state.rerunDupWarnOnce) {
      const chosen = selection === 'selected' ? pickedIds : state.filteredTemplates.map(t => String(t.id));
      const reused = usedCount(chosen);
      if (reused && !confirm(`款号 ${topNow} 有 ${reused} 个候选视频模板在之前的批次里用过。\n\n确定要重复使用吗？（历史记录只为防重提醒，不影响归档）`)) return;
    }
    if (!confirm(`将提交 ${count} 条生成任务，标签筛选后有 ${state.filteredTemplates.length} 个候选视频。已提交的任务不能撤回。是否继续？`)) return;
    const tags = collectTagSlots('style-tags');
    if (!tags.top) return showCreateError('请填写「上衣」款号（云端归档路径按它命名）。');
    const btn = $('submit-btn'); state.submitting = true; btn.disabled = true; btn.textContent = '正在上传…'; showCreateError('');
    try {
      // 只上传还没拿到 upload_id 的格子：上一轮失败重试时不会重复传已成功的图。
      const upload = await imageSlots.uploadImages(state.images, {
        concurrency: 3,
        onProgress: (info) => {
          btn.textContent = `正在上传 ${info.done}/${info.total} 张…`;
          renderImageSlots();
        },
      });
      renderImageSlots();
      if (!upload.ok) {
        const first = upload.failures[0];
        throw new Error(`第 ${first.index} 张图片（${first.name}）上传失败：${first.message}；其余已上传的图会保留，可直接重试。`);
      }
      btn.textContent = '正在提交…';
      const ids = upload.uploadIds;
      const body = { upload_ids: ids, upload_id: ids[0], selection, count, template_id: pickedIds.join(','),
        tag_filters: state.tagFilters, prompt_id: $('prompt-select').value, prompt: promptBody,
        resolution: $('resolution').value, duration: Number($('duration').value),
        // 视频模型：操作人员可选（Wan 3.0 / HappyWan），随任务冻结、重试透传。
        model: $('model-select').value, confirmed: true,
        // 人物库：一个任务只属于一个人物库，后端会校验模板必须都在这个库里。
        persona: personaId(),
        // 生成声音（配音）：默认关，勾选后随任务下发到引擎 parameters.audio。
        audio: !!($('opt-audio') && $('opt-audio').checked),
        // 参考音源：只传 id，服务端现查 Key 并签 URL（不信任客户端给的路径）。
        audio_ref_id: ($('audio-ref-select') && $('audio-ref-select').value) || '',
        tags };
      const result = await api('/api/jobs', { method: 'POST', body: JSON.stringify(body) });
      toast('任务已提交，正在排队。');
      imageSlots.resetSlots(state.images);
      fileInput.value = '';
      renderImageSlots();
      switchView('history-view'); await refreshJobs(result.job.id);
    } catch (err) { showCreateError(err.message); }
    finally { state.submitting = false; state.rerunDupWarnOnce = false; btn.textContent = '确认提交'; updateSummary(); }
  });
  function showCreateError(text) { const el = $('create-error'); el.textContent = text; el.classList.toggle('hidden', !text); }

  $('refresh-btn').addEventListener('click', () => refreshJobs());
  function refreshBatchIfVisible() {
    const view = $('batch-view');
    if (view && view.classList.contains('active-view') && window.BatchUI) window.BatchUI.refresh();
  }
  $('scope-toggle').addEventListener('click', async () => { state.showAll = !state.showAll; $('scope-toggle').textContent = state.showAll ? '只看我的任务' : '查看全部用户'; $('jobs-heading').textContent = state.showAll ? '全部用户任务' : '历史任务'; await fillOwnerFilter(); await refreshJobs(); refreshBatchIfVisible(); });
  $('owner-filter').addEventListener('change', async (e) => { state.ownerFilter = e.target.value; $('jobs-heading').textContent = state.ownerFilter ? `${state.ownerFilter} 的任务` : '全部用户任务'; await refreshJobs(); refreshBatchIfVisible(); });
  async function refreshJobs(openId = '') {
    if (!state.user) return;
    if (window.BatchUI && window.BatchUI.refreshHistory) return window.BatchUI.refreshHistory(openId);
    return refreshFlatJobs(openId);
  }
  // 旧版平铺任务列表：分组接口不可用时兜底，避免整页空白。
  async function refreshFlatJobs(openId = '') {
    if (!state.user) return;
    try {
      const scope = scopeQuery();
      const data = await api(`/api/jobs?scope=${scope}`); state.jobs = data.jobs || []; renderJobs();
      if (openId) openJob(openId); else if (state.selectedJob) { const current = state.jobs.find(j => j.id === state.selectedJob); if (current && (['queued','running'].includes(current.status) || current.status !== state.detailStatus)) renderDetail(current); }
    } catch (_) { /* 轮询失败时保留当前画面，下次重试 */ }
  }
  function renderJobs() {
    const root = $('jobs-list'); root.replaceChildren();
    if (!state.jobs.length) { const empty = document.createElement('div'); empty.className = 'empty'; empty.textContent = '暂无任务。开始新建一个试试。'; root.append(empty); return; }
    state.jobs.forEach(job => {
      const card = document.createElement('article'); card.className = 'job-card'; card.addEventListener('click', () => openJob(job.id));
      const left = document.createElement('div'); const title = document.createElement('div'); title.className = 'job-title'; title.textContent = `换装视频 · ${job.template_ids?.length || job.total || 0} 条`;
      const meta = document.createElement('div'); meta.className = 'job-meta'; meta.textContent = `${new Date(job.created_at * 1000).toLocaleString()} · ${job.resolution}${videoModelLabel(job.model) ? ` · ${videoModelLabel(job.model)}` : ''} · ${job.duration === -1 ? '跟随场景' : `${job.duration}秒`}${job.lane === 'small' ? ' · 快速通道' : ''}${state.user.role === 'admin' ? ` · ${job.owner}` : ''}`;
      left.append(title, meta); const prog = document.createElement('div'); prog.className = 'progress'; const fill = document.createElement('span'); fill.style.width = `${job.total ? Math.min(100, job.done / job.total * 100) : 0}%`; prog.append(fill); left.append(prog);
      const actions = document.createElement('div'); actions.className = 'job-actions'; const badge = document.createElement('span'); badge.className = `status ${job.status}`; badge.textContent = statusText[job.status] || job.status; actions.append(badge);
      if (job.status === 'queued' || job.status === 'running') { const cancel = document.createElement('button'); cancel.className = 'quiet'; cancel.textContent = '取消'; cancel.addEventListener('click', async e => { e.stopPropagation(); if (confirm('取消任务？已提交给云端的任务可能仍在继续。')) { try { await api(`/api/jobs/${job.id}/cancel`, { method: 'POST', body: '{}' }); await refreshJobs(); } catch (err) { toast(err.message); } } }); actions.append(cancel); }
      card.append(left, actions); root.append(card);
    });
  }
  // focus（可选）：{ templateId, recordId }。历史页「任务详情」按单条记录打开时传进来，
  // 同一个任务里点了不同记录也能滚到并高亮那一条 —— 否则一批 20 条共用一个 job，
  // 点哪条都是同一屏，看起来像「详情卡住不切换」。
  async function openJob(id, focus) {
    state.selectedJob = id;
    state.detailFocus = focus && (focus.templateId || focus.recordId) ? focus : null;
    stopDetailPoll();
    try { const data = await api(`/api/jobs/${id}`); renderDetail(data.job); scheduleDetailPoll(id, data.job && data.job.status, isRechecking(data.job)); } catch (err) { toast(err.message); }
  }
  /* 任务详情的运行中轮询：排队/生成中每 3.5s 重拉一次详情，
     单条视频完成状态就能自动跳成「成功」，不用手动刷新。跑完/关面板/切任务即停。
     复查超时（P0）也在轮询：后台线程查云端 + 补下载时，面板要跟着刷新。 */
  const DETAIL_ACTIVE = ['queued', 'running'];
  const isRechecking = (job) => !!(job && job.recheck && job.recheck.running);
  // 面板内容签名：状态 + 每条记录的状态。轮询时签名没变就不重渲染，
  // 避免把面板里正在播放的视频播放器每 3.5 秒重建一次。
  const detailSig = (job) => `${job && job.status}|${isRechecking(job) ? `R${(job.recheck || {}).checked || 0}` : ''}|${((job && job.records) || []).map((r) => `${r.id}:${r.status}`).join(',')}`;
  function stopDetailPoll() { if (state.detailTimer) { clearInterval(state.detailTimer); state.detailTimer = null; } }
  function scheduleDetailPoll(jobId, status, rechecking = false) {
    stopDetailPoll();
    if (!DETAIL_ACTIVE.includes(String(status || '')) && !rechecking) return;
    state.detailTimer = setInterval(async () => {
      if (document.hidden) return;
      // 面板已关 / 已切到别的任务：这轮定时器作废
      if (state.selectedJob !== jobId) { stopDetailPoll(); return; }
      const root = $('job-detail');
      if (!root || root.classList.contains('hidden')) { stopDetailPoll(); return; }
      try {
        const data = await api(`/api/jobs/${encodeURIComponent(jobId)}`);
        if (state.selectedJob !== jobId) { stopDetailPoll(); return; }
        if (detailSig(data.job) !== state.detailSig) renderDetail(data.job);
        if (!DETAIL_ACTIVE.includes(String(data.job && data.job.status)) && !isRechecking(data.job)) stopDetailPoll();
      } catch (_) { /* 轮询失败保留当前画面，下一轮再试 */ }
    }, 3500);
  }
  function renderDetail(job) {
    state.detailStatus = job.status;
    state.detailSig = detailSig(job);
    // 定位目标要在这里就取好：下面「已定位」提示要先用，记录行循环才用它高亮。
    const focus = state.detailFocus || null;
    const focusTid = focus ? String(focus.templateId || '') : '';
    const focusRid = focus ? String(focus.recordId || '') : '';
    const root = $('job-detail'); const wasHidden = root.classList.contains('hidden'); root.classList.remove('hidden'); root.replaceChildren();
    // 窄屏没有右侧栏：详情会落到列表下面，打开时主动滚过去；宽屏右侧直接可见，不打扰。
    if (wasHidden && window.matchMedia('(max-width:1179px)').matches) root.scrollIntoView({ block: 'start', behavior: 'smooth' });
    const head = document.createElement('div'); head.className = 'detail-head'; const left = document.createElement('div'); const h = document.createElement('h3'); h.textContent = `任务 ${job.id}`; const p = document.createElement('p'); p.className = 'muted'; p.textContent = [job.batch_no ? `批次 ${job.batch_no}` : (job.batch_id ? `批次 ${job.batch_id}` : ''), job.message || statusText[job.status]].filter(Boolean).join(' · '); left.append(h, p); const badge = document.createElement('span'); badge.className = `status ${job.status}`; badge.textContent = statusText[job.status] || job.status;
    const side = document.createElement('div'); side.className = 'job-actions';
    const close = document.createElement('button'); close.className = 'quiet btn-sm'; close.type = 'button'; close.textContent = '关闭';
    close.addEventListener('click', () => { root.classList.add('hidden'); state.selectedJob = null; state.detailStatus = null; });
    side.append(badge, close); head.append(left, side); root.append(head);
    const meta = document.createElement('p'); meta.className = 'job-meta'; meta.textContent = `${job.done || 0} / ${job.total || 0} 条完成 · ${job.resolution}${videoModelLabel(job.model) ? ` · ${videoModelLabel(job.model)}` : ''} · ${job.duration === -1 ? '跟随场景时长' : `${job.duration} 秒`}${job.lane === 'small' ? ' · 快速通道' : ''}`; root.append(meta);
    // 点的是这一条：面板顶部就写清定位到哪一条，避免「标题还是同一个任务」造成的误会。
    if (focusTid || focusRid) {
      const hint = document.createElement('p');
      hint.className = 'detail-focus';
      hint.textContent = `已定位：场景 ${focusTid || '—'}${focusRid ? ` · 视频 ID ${focusRid}` : ''}`;
      root.append(hint);
    }
    // 这条任务提交时用的提示词（快照）：批次锁定后改提示词只影响之后的轮次，
    // 所以这里显示的是「当时那份」，不是批次当前的那份。默认折叠，长正文不占屏。
    const runInfo = job.batch_run && job.batch_run.no ? ` · 第 ${job.batch_run.no}/${job.batch_run.total} 批` : '';
    const changed = job.batch_run && job.batch_run.prompt_changed ? ' · 这批改过提示词' : '';
    const promptBox = document.createElement('details'); promptBox.className = 'detail-prompt';
    const promptSum = document.createElement('summary');
    promptSum.textContent = `提示词${job.prompt_id ? ` ${job.prompt_id}` : ''}${runInfo}${changed}`;
    const promptBody = document.createElement('pre'); promptBody.className = 'detail-prompt-body';
    promptBody.textContent = job.prompt || '（这条任务没有记录提示词）';
    // 复制走 copyText：这里以前直接调 navigator.clipboard，局域网 http（非安全上下文）
    // 下该 API 不存在，点一次就报「复制失败」；空格子里的占位文案也不该被复制走。
    const promptCopy = document.createElement('button'); promptCopy.className = 'quiet btn-sm'; promptCopy.type = 'button'; promptCopy.textContent = '复制提示词';
    promptCopy.title = '复制这段提示词，方便粘贴到 RunningHub 复查';
    promptCopy.addEventListener('click', async () => {
      const text = String(job.prompt || '').trim();
      if (!text) { toast('这条任务没有记录提示词。'); return; }
      try {
        await copyText(text);
        promptCopy.textContent = '已复制';
        setTimeout(() => { promptCopy.textContent = '复制提示词'; }, 1500);
      } catch (err) { toast(`复制失败：${err.message || '请手动选中文本'}`); }
    });
    promptBox.append(promptSum, promptBody, promptCopy);
    root.append(promptBox);
    // 1 定妆 + 9 细节：只展示可访问的缩略 URL（后端 public() 不下发服务器路径）。
    const urls = Array.isArray(job.image_urls) ? job.image_urls : [];
    if (urls.length) {
      const strip = document.createElement('div');
      strip.className = 'detail-slots';
      urls.forEach((url, index) => {
        const link = document.createElement('a');
        link.className = 'detail-slot';
        link.href = url;
        link.target = '_blank';
        link.rel = 'noopener';
        link.title = (job.image_names && job.image_names[index]) || `图${index + 1}`;
        const img = document.createElement('img');
        img.src = url;
        img.alt = `图${index + 1}`;
        img.loading = 'lazy';
        const badge = document.createElement('span');
        badge.className = `slot-badge${index === 0 ? ' is-primary' : ''}`;
        badge.textContent = index === 0 ? '定妆' : `图${index + 1}`;
        // 老任务的 uploads 可能已被清理：给一块「图片已失效」占位，不要留破图。
        img.addEventListener('error', () => {
          const fallback = document.createElement('span');
          fallback.className = 'detail-slot-fallback';
          fallback.textContent = '图片已失效';
          link.replaceChildren(fallback, badge);
        });
        link.append(img, badge);
        strip.append(link);
      });
      root.append(strip);
    }
    // 批次中途换过定妆图时，详情里要能看出「什么时候、谁换的」，与历史页同源。
    const changes = Array.isArray(job.image_changes) ? job.image_changes : [];
    if (changes.length) {
      const log = document.createElement('details');
      log.className = 'detail-image-changes';
      const sum = document.createElement('summary');
      sum.textContent = `定妆图更换记录（${changes.length} 次）`;
      const ul = document.createElement('ul');
      changes.slice().reverse().forEach(change => {
        const li = document.createElement('li');
        const when = change.at ? new Date(change.at * 1000).toLocaleString() : '';
        li.textContent = `${when} · ${change.by || '—'} 更换（此前已生产 ${change.runs_before || 0} 轮）`;
        ul.append(li);
      });
      log.append(sum, ul);
      root.append(log);
    }
    if (job.status === 'succeeded' || job.status === 'partial') { const dl = document.createElement('a'); dl.className = 'link-btn'; dl.href = job.download_all; dl.textContent = '下载已完成视频和报告（ZIP）'; root.append(dl); const first = (job.records || []).find(r => r.status === 'success' && r.download_url); if (first) { const player = document.createElement('video'); player.controls = true; player.preload = 'metadata'; player.className = 'preview-video'; player.src = first.download_url; root.append(player); } }
    // 等待超时 / 下载失败（P0）：先按原 taskId 复查云端——云端大多已出片并计费，
    // 下载失败更是「已扣费、只差文件」。直接点「重试」会重新提交、二次扣费。
    // 所以复查按钮放在重试按钮**前面**。
    const recheckable = (job.records || []).filter(r => r.status === 'timeout' || r.download_failed);
    const timeoutCount = recheckable.length;
    const dlCount = recheckable.filter(r => r.download_failed).length;
    const recheck = job.recheck && typeof job.recheck === 'object' ? job.recheck : null;
    if (timeoutCount || (recheck && recheck.running)) {
      const btn = document.createElement('button'); btn.className = 'quiet'; btn.type = 'button';
      if (recheck && recheck.running) {
        btn.textContent = `复查中 ${recheck.checked || 0}/${recheck.total || timeoutCount}`;
        btn.disabled = true;
      } else {
        btn.textContent = `复查补下载（${timeoutCount} 条）`;
        btn.title = '按原 taskId 查询云端：已出片的直接补下载，不重新提交、不二次计费';
        btn.addEventListener('click', async () => {
          if (!confirm(`按原 taskId 复查这 ${timeoutCount} 条记录（其中 ${dlCount} 条是云端已出片、只是下载失败）？\n\n只查询、不重新提交：云端已出片的会直接补下载；云端确实失败的才转成「失败」，那时再重试不会二次计费。`)) return;
          try { const data = await api(`/api/jobs/${job.id}/recheck`, { method: 'POST', body: '{}' }); toast('已开始复查，结果会自动刷新。'); state.selectedJob = job.id; renderDetail(data.job); scheduleDetailPoll(job.id, data.job && data.job.status, true); } catch (err) { toast(err.message); }
        });
      }
      root.append(btn);
    }
    const failedCount = (job.records || []).filter(r => ['failed','invalid','expired','canceled','unknown','timeout','skipped'].includes(r.status)).length;
    // 启动阶段就失败的任务（0 条记录：图片没传完 / 任务起不来）：没有「失败的 N 条」可点，
    // 但模板清单提交时就定了，整单重新提交才是对的操作；不然详情面板只剩一句日志。
    if (!(job.records || []).length && ['failed','canceled','interrupted'].includes(job.status)
        && (Array.isArray(job.templates) ? job.templates : []).length) {
      const again = document.createElement('button'); again.className = 'quiet';
      again.textContent = '重新提交整个任务';
      again.title = '这次任务在开始生成前就中断了，云端没有提交任何任务（不计费）。按原模板清单、原图、原提示词重新提交一次。';
      again.addEventListener('click', async () => {
        const n = job.templates.length;
        if (!confirm(`这个任务在启动阶段就断了，云端没有提交任何任务（不计费）。\n按原清单（${n} 条）整单重新提交？会重新生成并重新计费。`)) return;
        try { const data = await api(`/api/jobs/${job.id}/retry`, { method: 'POST', body: '{}' }); toast('已按原清单重新提交。'); await refreshJobs(data.job.id); } catch (err) { toast(err.message); }
      });
      root.append(again);
    }
    if (failedCount && ['partial','failed','canceled'].includes(job.status)) { const retry = document.createElement('button'); retry.className = 'quiet'; retry.textContent = `只重试失败的 ${failedCount} 条`; retry.title = dlCount ? `其中 ${dlCount} 条是「云端已出片、只是下载失败」：重试会二次计费，请先「复查补下载」` : timeoutCount ? '其中含等待超时的条目：建议先「复查补下载」，直接重试会二次计费' : ''; retry.addEventListener('click', async () => { const warn = timeoutCount ? `\n\n注意：其中 ${timeoutCount} 条是等待超时/下载失败——云端可能已出片并计费，直接重试会二次提交。\n建议先点「复查补下载」。` : ''; const skip = dlCount ? `\n其中 ${dlCount} 条「云端已出片、只是下载失败」会被跳过。` : ''; if (!confirm(`只重试失败的 ${failedCount} 条？${warn}${skip}`)) return; try { const data = await api(`/api/jobs/${job.id}/retry`, { method: 'POST', body: '{}' }); const skipped = Number(data.skipped_download_failed) || 0; toast(skipped ? `已重新排队；${skipped} 条「云端已出片、只是下载失败」已跳过（请点「复查补下载」）。` : '失败项已重新排队。'); await refreshJobs(data.job.id); } catch (err) { toast(err.message); } }); root.append(retry); }
    const list = document.createElement('div'); list.className = 'record-list';
    // 单条记录定位（历史页「任务详情」）：同一批里各条共用一个 job，靠 template/record id 认出点的是哪条。
    let focusedRow = null;
    (job.records || []).forEach(rec => { const row = document.createElement('div'); row.className = 'record';
      row.dataset.tid = String(rec.id == null ? '' : rec.id);
      row.dataset.rid = String(rec.record_id || '');
      if ((focusTid && row.dataset.tid === focusTid) || (focusRid && row.dataset.rid === focusRid)) {
        row.classList.add('is-focused');
        if (!focusedRow) focusedRow = row;
      } const id = document.createElement('b'); id.textContent = `场景 ${rec.id}`; const info = document.createElement('div'); const stateLine = document.createElement('span'); stateLine.textContent = statusText[rec.status] || rec.status; info.append(stateLine); if (rec.template_name) { const nm = document.createElement('small'); nm.className = 'record-name'; nm.textContent = rec.template_name; info.append(nm); } if (rec.record_id) { const uid = document.createElement('small'); uid.className = 'record-id'; uid.textContent = `视频 ID ${rec.record_id}`; uid.title = '这条视频的唯一 ID，跨任务、跨批次不会重复'; info.append(uid); } const verifyWarn = rec.verify && typeof rec.verify === 'object' ? String(rec.verify.warn || '') : ''; const small = document.createElement('small'); small.textContent = [rec.error || rec.archive_warning, verifyWarn, rec.seconds ? `用时 ${rec.seconds} 秒` : ''].filter(Boolean).join(' · '); info.append(small); row.append(id, info); if (rec.download_url) { const a = document.createElement('a'); a.className = 'link-btn'; a.href = rec.download_url; a.textContent = '下载'; row.append(a); } else row.append(document.createElement('span')); list.append(row); });
    // 排队中的任务 records 还是空的：按提交时的模板清单补「等待中」行。否则详情面板里
    // 这个任务一条都没有、只剩一句「任务日志将在这里显示」，看着像任务丢了。
    if (!(job.records || []).length && job.status === 'queued') {
      const tpls = Array.isArray(job.templates) && job.templates.length
        ? job.templates
        : (job.template_ids || []).map(tplId => ({ id: tplId, name: '' }));
      tpls.forEach(tpl => {
        const row = document.createElement('div'); row.className = 'record is-waiting';
        const scene = document.createElement('b'); scene.textContent = `场景 ${tpl.id || ''}`;
        const info = document.createElement('div');
        const stateLine = document.createElement('span'); stateLine.textContent = statusText.queued || '等待中';
        info.append(stateLine);
        const hint = document.createElement('small');
        hint.textContent = [tpl.name, job.queue_position ? `排队第 ${job.queue_position} 位` : '', '还没开始生成，开始前可取消'].filter(Boolean).join(' · ');
        info.append(hint);
        row.append(scene, info, document.createElement('span'));
        list.append(row);
      });
    }
    root.append(list);
    // 滚到这条记录：换一条记录再点「任务详情」时，视线立刻落到对应的那一行。
    if (focusedRow) { try { focusedRow.scrollIntoView({ block: 'center' }); } catch (_) { /* 不支持参数对象就保持原位 */ } }
    const logs = document.createElement('div'); logs.className = 'log-box'; logs.textContent = (job.log_tail || []).slice(-60).join('\n') || '任务日志将在这里显示。'; root.append(logs);
  }

  // ------------------------------------------------------------ 小批量试跑历史
  // 两处入口共用同一套渲染：小批量页的「历史」子页、历史页的「小批量」分段。
  const SMALL_PAGE = 20;
  function createSmallHistory(listId, moreId) {
    const list = $(listId);
    const more = $(moreId);
    const st = { rows: [], total: 0, scope: 'mine', busy: false };

    function card(job) {
      const node = document.createElement('article');
      node.className = 'job-card';
      const left = document.createElement('div');
      const title = document.createElement('div');
      title.className = 'job-title';
      title.textContent = `试跑 · ${job.total || 0} 条`;
      const meta = document.createElement('div');
      meta.className = 'job-meta';
      const when = job.created_at ? new Date(job.created_at * 1000).toLocaleString() : '';
      const dur = job.duration === -1 ? '跟随场景' : `${job.duration} 秒`;
      meta.textContent = [when, job.resolution, videoModelLabel(job.model), dur, tagSummaryText(job.tags, job.style_no),
        state.user && state.user.role === 'admin' ? job.owner : ''].filter(Boolean).join(' · ');
      left.append(title, meta);
      const actions = document.createElement('div');
      actions.className = 'job-actions';
      const badge = document.createElement('span');
      badge.className = `status ${job.status}`;
      badge.textContent = statusText[job.status] || job.status;
      actions.append(badge);
      node.append(left, actions);
      node.addEventListener('click', () => {
        if (!$('history-view').classList.contains('active-view')) switchView('history-view');
        openJob(job.id);
      });
      return node;
    }

    function render() {
      list.replaceChildren();
      if (!st.rows.length) {
        const empty = document.createElement('div');
        empty.className = 'empty';
        empty.textContent = '还没有试跑记录。上传一张定妆图，试做 1 条就会出现在这里。';
        list.append(empty);
      } else {
        const fragment = document.createDocumentFragment();
        st.rows.forEach(job => fragment.append(card(job)));
        list.append(fragment);
      }
      more.classList.toggle('hidden', !st.rows.length || st.rows.length >= st.total);
      more.disabled = st.busy;
      more.textContent = st.busy ? '加载中…' : '加载更多';
    }

    async function load(reset, scope) {
      if (st.busy) return;
      st.busy = true;
      if (scope) st.scope = scope;
      if (reset) st.rows = [];
      render();
      try {
        const data = await api(`/api/jobs?scope=${st.scope}&lane=small&offset=${reset ? 0 : st.rows.length}&limit=${SMALL_PAGE}`);
        const items = Array.isArray(data.jobs) ? data.jobs : [];
        st.rows = reset ? items : st.rows.concat(items);
        st.total = Number(data.total || st.rows.length);
      } catch (err) { toast(err.message); }
      finally { st.busy = false; render(); }
    }

    more.addEventListener('click', () => load(false));
    return {
      reload: (scope) => load(true, scope),
      loadMore: () => load(false),
    };
  }
  // 历史任务页的「小批量」已并入统一分组视图，这里只剩小批量试跑页自己的历史子页。
  const smallHistories = {
    create: createSmallHistory('create-history-list', 'create-history-more'),
  };

  let createPane = 'make';
  function setCreatePane(pane) {
    createPane = pane === 'history' ? 'history' : 'make';
    document.querySelectorAll('#create-tabs button').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.pane === createPane);
    });
    $('create-pane-make').classList.toggle('hidden', createPane !== 'make');
    $('create-pane-history').classList.toggle('hidden', createPane !== 'history');
    $('create-view').classList.toggle('console-history', createPane === 'history');
    if (createPane === 'history') smallHistories.create.reload('mine');
  }
  document.querySelectorAll('#create-tabs button').forEach(btn => {
    btn.addEventListener('click', () => {
      // 试跑历史只在「历史任务 → 小批量」里维护一份，避免两处列表口径不同。
      if (btn.dataset.pane === 'history' && window.BatchUI && window.BatchUI.showSmallHistory) {
        window.BatchUI.showSmallHistory();
        return;
      }
      setCreatePane(btn.dataset.pane);
    });
  });

  /* ------------------------------------------------ 历史「重跑」配置回填
     由 batch.js 的历史行按钮调用：把那一条当时的图片 / 提示词 / 模板视频 /
     款号标签 / 画质时长原样带回本页，然后停下来等使用者修改，绝不自动提交。
     图片只填 upload_id（文件已在服务器上传目录里），提交仍走原有 /api/jobs，
     不会重新上传，也不会凭空多生成一条。 */
  function applyRerun(raw) {
    const c = raw || {};
    const tid = String(c.template_id || '');
    // 后端 selected 模式会校验「场景必须在当前标签筛选结果里」，所以先清筛选。
    document.querySelectorAll('.tag-filter-input').forEach(input => { input.checked = false; });
    state.picked.clear();
    const radio = document.querySelector('input[name="selection"][value="selected"]');
    if (radio) { radio.checked = true; radio.dispatchEvent(new Event('change')); }
    $('count-select').value = '1';
    refreshFilteredTemplates();
    const known = state.filteredTemplates.some(t => String(t.id) === tid);
    if (tid && known) state.picked.add(tid);
    renderPickGrid();

    // 只预填「前缀连续可用」的图：中间缺一张就把后面的全丢掉，
    // 否则图3 会被悄悄顶成图2，模型收到的 imageUrls 顺序就变了。
    const allImages = Array.isArray(c.images) ? c.images : [];
    const usable = [];
    for (const slot of allImages) {
      if (!slot || !slot.available || !slot.upload_id) break;
      usable.push(slot);
    }
    const dropped = allImages.length - usable.length;
    imageSlots.resetSlots(state.images);
    for (const slot of usable) {
      state.images.push({
        file: null, name: slot.name || '定妆图', sizeMb: 0,
        uploadId: slot.upload_id, status: 'done', progress: 100, error: '',
        previewUrl: '', url: slot.url || `/api/uploads/${slot.upload_id}`,
      });
    }
    renderImageSlots();

    const promptSelect = $('prompt-select');
    const promptId = String(c.prompt_id || '');
    if ([...promptSelect.options].some(option => option.value === promptId)) promptSelect.value = promptId;
    $('prompt-body').value = String(c.prompt || promptSelect.selectedOptions[0]?.dataset.body || '');
    updatePromptCount();

    const tags = Object.assign({}, c.tags || {});
    if (!tags.top && c.style_no) tags.top = c.style_no;   // 老任务只有 style_no
    fillTagSlots('style-tags', tags);
    const setSelect = (id, value) => {
      if (value === undefined || value === null || value === '') return;
      const node = $(id), wanted = String(value);
      if (![...node.options].some(option => option.value === wanted)) {
        // 大批量固定 7 秒，而小批量默认只给「5 秒 / 跟随场景」：临时补一个
        // 「原任务」选项，别把 7 秒静默改成 5 秒（那等于换了一条视频）。
        if (id !== 'duration' || !/^\d+$/.test(wanted)) return;
        const option = document.createElement('option');
        option.value = wanted;
        option.textContent = `${wanted} 秒（原任务）`;
        node.append(option);
      }
      node.value = wanted;
    };
    setSelect('resolution', c.resolution);
    setSelect('duration', c.duration);
    // 重跑沿用原任务的模型；原任务没有（老任务）就落服务端默认。
    setSelect('model-select', c.model);
    updateVideoModelHint('model-select');

    updateTemplatePreview();
    updateSummary();
    scheduleStyleUsed();
    state.rerunDupWarnOnce = true;   // 重跑就是明确要重复该场景，免掉一次软提醒

    switchView('create-view');
    setCreatePane('make');
    showCreateError('');

    const notes = [];
    if (!tid || !known) notes.push('原场景已不在候选里，请重新点选一个');
    if (!usable.length) notes.push('原图片已失效，请在槽位 1 重新上传定妆图');
    else if (dropped) notes.push(`另有 ${dropped} 张细节图已失效，需要时请补上`);
    // 管理员跨账户重跑：配置能带过来，但新任务算在当前账号名下，必须说清楚。
    const crossNote = c.cross_account && c.owner
      ? `注意：原任务属于 ${c.owner}，本次将以你自己的账号重新提交（图片沿用原图）。` : '';
    $('image-info').textContent = [
      `重跑预填：${usable.length} 张原图 · 场景 ${tid || '未指定'} · 上次的提示词与参数已带入。`,
      '可以替换图片、改提示词或改场景，确认后点「确认提交」。',
      ...(crossNote ? [crossNote] : []),
      ...notes,
    ].join(' ');
    toast(notes.length ? `已带入上次配置，但${notes.join('；')}`
      : '已带入上次的图片、提示词和场景，修改后点「确认提交」即可重跑。');
    try { window.scrollTo({ top: 0, behavior: 'smooth' }); } catch (_) { /* 老浏览器忽略 */ }
  }

  function renderUsage(data) {
    const root = $('usage-table'); root.replaceChildren();
    const accounts = data.accounts || [];
    if (!accounts.length) { const empty = document.createElement('div'); empty.className = 'empty'; empty.textContent = '暂无用量。'; root.append(empty); return; }
    const table = document.createElement('table');
    const thead = document.createElement('thead'); const hr = document.createElement('tr');
    ['账户', '任务', '条数', '成功', '失败', '计费秒', '预估金额', '最近活跃'].forEach(label => {
      const th = document.createElement('th'); th.textContent = label; hr.append(th);
    });
    thead.append(hr); table.append(thead);
    const tbody = document.createElement('tbody');
    accounts.forEach(row => {
      const tr = document.createElement('tr');
      tr.title = '点击查看该账户跑了哪些视频、各花了多少';
      tr.addEventListener('click', () => openAccount(row.owner));
      const cells = [row.owner, row.jobs, row.items, row.success, row.failed,
        Number(row.billable_seconds || 0) ? Number(row.billable_seconds).toFixed(1) : '—',
        Number(row.estimated_cost || 0) ? `¥${Number(row.estimated_cost).toFixed(2)}` : '—',
        row.last_at ? new Date(row.last_at * 1000).toLocaleDateString() : '—'];
      cells.forEach(value => {
        const td = document.createElement('td'); td.textContent = String(value); tr.append(td);
      });
      tbody.append(tr);
    });
    table.append(tbody);
    const totals = data.totals || {};
    const sum = document.createElement('p'); sum.className = 'muted';
    sum.textContent = `合计 ${totals.items || 0} 条 · 成功 ${totals.success || 0} · 失败 ${totals.failed || 0} · ${Number(totals.billable_seconds || 0).toFixed(1)} 计费秒 · 预估 ¥${Number(totals.estimated_cost || 0).toFixed(2)}`;
    root.append(table, sum);
  }

  // 按任务分类汇总：与上面按账户的表同一批 job、同一口径，只是分组维度不同，
  // 老任务/试跑任务归「未分类」（后端 usage_for 统一折算，这里不再判断）。
  function renderUsageCategories(categories) {
    const root = $('usage-category-table'); if (!root) return;
    root.replaceChildren();
    const rows = Array.isArray(categories) ? categories : [];
    if (!rows.length) { const empty = document.createElement('div'); empty.className = 'empty'; empty.textContent = '这个时间范围内还没有分类用量。'; root.append(empty); return; }
    const table = document.createElement('table');
    const thead = document.createElement('thead'); const hr = document.createElement('tr');
    ['任务分类', '任务', '条数', '成功', '失败', '超时', '计费秒', '预估金额'].forEach(label => {
      const th = document.createElement('th'); th.textContent = label; hr.append(th);
    });
    thead.append(hr); table.append(thead);
    const tbody = document.createElement('tbody');
    const totals = rows.reduce((acc, row) => {
      ['jobs', 'items', 'success', 'failed', 'timeout'].forEach(key => { acc[key] += Number(row[key] || 0); });
      acc.billable_seconds += Number(row.billable_seconds || 0);
      acc.estimated_cost += Number(row.estimated_cost || 0);
      return acc;
    }, { jobs: 0, items: 0, success: 0, failed: 0, timeout: 0, billable_seconds: 0, estimated_cost: 0 });
    rows.forEach(row => {
      const tr = document.createElement('tr');
      const cells = [row.category || '未分类', row.jobs, row.items, row.success, row.failed,
        Number(row.timeout || 0) || '—',
        Number(row.billable_seconds || 0) ? Number(row.billable_seconds).toFixed(1) : '—',
        Number(row.estimated_cost || 0) ? `¥${Number(row.estimated_cost).toFixed(2)}` : '—'];
      cells.forEach(value => { const td = document.createElement('td'); td.textContent = String(value); tr.append(td); });
      tbody.append(tr);
    });
    const tr = document.createElement('tr');
    tr.className = 'usage-total';
    ['合计', totals.jobs, totals.items, totals.success, totals.failed, totals.timeout || '—',
      totals.billable_seconds.toFixed(1), `¥${totals.estimated_cost.toFixed(2)}`].forEach(value => {
      const td = document.createElement('td'); td.textContent = String(value); tr.append(td);
    });
    tbody.append(tr);
    table.append(tbody);
    root.append(table);
  }

  const ACCOUNT_PAGE = 100;
  function accountQuery(extra = {}) {
    const params = new URLSearchParams();
    const from = $('account-from').value; if (from) params.set('from', from);
    const to = $('account-to').value; if (to) params.set('to', to);
    const status = $('account-status').value; if (status) params.set('status', status);
    Object.entries(extra).forEach(([key, value]) => params.set(key, value));
    return params;
  }
  async function openAccount(owner) {
    state.usageOwner = owner; state.usageRows = []; state.usageTotal = 0;
    $('account-detail').classList.remove('hidden');
    $('account-title').textContent = `${owner} · 工作明细`;
    $('account-sub').textContent = '逐条列出该账户跑了哪些视频、计费秒与预估金额。';
    await loadAccount(true);
    $('account-detail').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  }
  async function loadAccount(reset) {
    if (!state.usageOwner) return;
    const params = accountQuery({ offset: reset ? 0 : state.usageRows.length, limit: ACCOUNT_PAGE });
    try {
      const data = await api(`/api/admin/accounts/${encodeURIComponent(state.usageOwner)}/work?${params}`);
      state.usageRows = reset ? (data.items || []) : state.usageRows.concat(data.items || []);
      state.usageTotal = Number(data.total || 0);
      renderAccount(data);
    } catch (err) { toast(err.message); }
  }
  function renderAccount(data) {
    $('account-summary').textContent = `共 ${data.total || 0} 条 · 成功 ${data.success || 0} · 失败 ${data.failed || 0} · 进行中 ${data.unfinished || 0} · ${Number(data.total_billable_seconds || 0).toFixed(1)} 计费秒 · 预估 ¥${Number(data.total_cost || 0).toFixed(2)}`;
    const csv = accountQuery();
    $('account-csv').href = `/api/admin/accounts/${encodeURIComponent(state.usageOwner)}/work.csv?${csv}`;

    const root = $('account-table'); root.replaceChildren();
    if (!state.usageRows.length) {
      const empty = document.createElement('div'); empty.className = 'empty'; empty.textContent = '这个时间范围内没有记录。';
      root.append(empty);
    } else {
      const table = document.createElement('table');
      const thead = document.createElement('thead'); const hr = document.createElement('tr');
      ['时间', '批次号', '任务分类', '视频', '状态', '计费秒', '金额'].forEach(label => {
        const th = document.createElement('th'); th.textContent = label; hr.append(th);
      });
      thead.append(hr); table.append(thead);
      const tbody = document.createElement('tbody');
      state.usageRows.forEach(item => {
        const tr = document.createElement('tr');
        const when = item.created_at ? new Date(item.created_at * 1000).toLocaleString() : '—';
        const video = item.template_name ? `${item.template_name}（${item.template_id}）` : item.template_id;
        const cells = [when, item.batch_no || '未分组', item.category || '未分类', video,
          statusText[item.status] || item.status || '—',
          item.billable_seconds != null ? Number(item.billable_seconds).toFixed(1) : '—',
          item.estimated_cost != null ? `¥${Number(item.estimated_cost).toFixed(2)}` : '—'];
        cells.forEach(value => { const td = document.createElement('td'); td.textContent = String(value); tr.append(td); });
        tbody.append(tr);
      });
      table.append(tbody); root.append(table);
    }
    const more = $('account-more');
    more.classList.toggle('hidden', state.usageRows.length >= state.usageTotal);
  }

  /* ---------- 管理端 · 提示词模板库 ---------- */
  state.promptAdmin = [];
  state.promptEditId = '';

  async function loadAdminPrompts() {
    const root = $('prompt-admin-list');
    if (!root) return;
    try {
      const data = await api('/api/admin/prompts');
      state.promptAdmin = data.prompts || [];
      renderAdminPrompts(data);
    } catch (err) { root.textContent = err.message; }
  }

  function renderAdminPrompts(data) {
    const root = $('prompt-admin-list');
    root.replaceChildren();
    if (!state.promptAdmin.length) {
      const empty = document.createElement('div'); empty.className = 'empty';
      empty.textContent = '还没有提示词模板。';
      root.append(empty); return;
    }
    state.promptAdmin.forEach(prompt => {
      const row = document.createElement('div'); row.className = 'prompt-admin-row';
      const info = document.createElement('div');
      const title = document.createElement('b'); title.textContent = prompt.title;
      const meta = document.createElement('small'); meta.className = 'muted';
      meta.textContent = `${prompt.id} · ${prompt.chars} 字${prompt.selectable ? '' : ' · 不在视频页展示'}`;
      const body = document.createElement('p'); body.className = 'muted';
      body.textContent = prompt.body.length > 90 ? `${prompt.body.slice(0, 90)}…` : prompt.body;
      info.append(title, meta, body);
      const edit = document.createElement('button'); edit.className = 'quiet btn-sm'; edit.type = 'button';
      edit.textContent = '修改'; edit.addEventListener('click', () => openPromptForm(prompt));
      row.append(info, edit); root.append(row);
    });
  }

  function openPromptForm(prompt) {
    state.promptEditId = prompt ? prompt.id : '';
    $('prompt-admin-form').classList.remove('hidden');
    $('prompt-admin-title').textContent = prompt ? '修改模板' : '新增模板';
    $('prompt-admin-id').textContent = prompt ? prompt.id : '';
    $('prompt-admin-name').value = prompt ? prompt.title : '';
    $('prompt-admin-body').value = prompt ? prompt.body : '';
    updatePromptAdminCount();
    $('prompt-admin-name').focus();
  }

  function closePromptForm() {
    state.promptEditId = '';
    $('prompt-admin-form').classList.add('hidden');
  }

  function updatePromptAdminCount() {
    const body = $('prompt-admin-body').value || '';
    $('prompt-admin-count').textContent = `${body.length} / 4000`;
  }

  $('prompt-new-btn').addEventListener('click', () => openPromptForm(null));
  $('prompt-admin-cancel').addEventListener('click', closePromptForm);
  $('prompt-admin-body').addEventListener('input', updatePromptAdminCount);
  $('prompt-admin-form').addEventListener('submit', async e => {
    e.preventDefault();
    const name = $('prompt-admin-name').value.trim();
    const body = $('prompt-admin-body').value.trim();
    if (!name) return toast('请填写模板名称。');
    if (!body) return toast('请填写提示词正文。');
    const id = state.promptEditId;
    const url = id ? `/api/admin/prompts/${encodeURIComponent(id)}` : '/api/admin/prompts';
    const btn = e.currentTarget.querySelector('button[type=submit]');
    btn.disabled = true; btn.textContent = '保存中…';
    try {
      const data = await api(url, { method: 'POST', body: JSON.stringify({ title: name, body }) });
      toast(id ? '模板已更新。' : '模板已新增。');
      closePromptForm();
      state.promptAdmin = data.prompts || [];
      renderAdminPrompts(data);
      // 下拉框立即用上新模板（已提交的任务仍用它们各自的提示词快照）。
      await refreshPrompts();
    } catch (err) { toast(err.message); }
    finally { btn.disabled = false; btn.textContent = '保存'; }
  });

  async function refreshAdmin() {
    if (state.user?.role !== 'admin') return;
    try {
      const data = await api('/api/admin/status'); const root = $('admin-status'); root.replaceChildren();
      [[data.templates, '可用视频场景'], [data.queued, '排队任务'], [data.active, '正在运行'], [`${data.free_gb} GB`, '主机剩余空间']].forEach(([value,label]) => { const box = document.createElement('div'); box.className = 'stat'; const b = document.createElement('b'); b.textContent = value; const s = document.createElement('small'); s.textContent = label; box.append(b,s); root.append(box); });
      await loadAdminPrompts();
      const userData = await api('/api/admin/users'); const usersRoot = $('users-list'); usersRoot.replaceChildren();
      (userData.users || []).forEach(account => { const row = document.createElement('div'); row.className = 'record'; const name = document.createElement('b'); name.textContent = account.username;
        const quota = Number(account.quota) || 0; const used = Number(account.used) || 0;
        const info = document.createElement('div'); info.textContent = `${account.role === 'admin' ? '管理员' : '普通使用者'} · ${account.enabled ? '启用' : '已停用'} · 已生成 ${used} 条 / ${quota ? `上限 ${quota}` : '不限'}`; const actions = document.createElement('div'); actions.className = 'record-actions';
        const quotaBtn = document.createElement('button'); quotaBtn.className = 'quiet'; quotaBtn.textContent = '限额'; quotaBtn.title = '设置该账户可生成的视频数量上限';
        quotaBtn.addEventListener('click', async () => { const input = prompt(`为 ${account.username} 设置生成数量上限（条）。\n0 或留空 = 不限。\n\n当前：${quota ? `上限 ${quota} 条` : '不限'} · 已用 ${used} 条`, quota || 0); if (input === null) return; const value = Math.max(0, Math.floor(Number(input) || 0)); try { const res = await api(`/api/admin/users/${encodeURIComponent(account.username)}/quota`, { method: 'POST', body: JSON.stringify({ quota: value }) }); toast(res.note || '上限已更新。'); await refreshAdmin(); } catch (err) { toast(err.message); } });
        actions.append(quotaBtn);
        const reset = document.createElement('button'); reset.className = 'quiet'; reset.textContent = '重置密码'; reset.addEventListener('click', async () => { const password = prompt(`为 ${account.username} 设置新密码（至少 8 位）：`); if (!password) return; try { await api(`/api/admin/users/${encodeURIComponent(account.username)}/reset`, { method: 'POST', body: JSON.stringify({ password }) }); toast('密码已重置，该用户需重新登录。'); } catch (err) { toast(err.message); } }); actions.append(reset);
        if (account.username !== state.user.username) { const toggle = document.createElement('button'); toggle.className = 'quiet'; toggle.textContent = account.enabled ? '停用' : '启用'; toggle.addEventListener('click', async () => { if (account.enabled && !confirm(`停用账号 ${account.username}？`)) return; try { await api(`/api/admin/users/${encodeURIComponent(account.username)}/${account.enabled ? 'disable' : 'enable'}`, { method: 'POST', body: '{}' }); toast(account.enabled ? '账号已停用。' : '账号已启用。'); await refreshAdmin(); } catch (err) { toast(err.message); } }); actions.append(toggle);
          const del = document.createElement('button'); del.className = 'quiet'; del.textContent = '删除'; del.addEventListener('click', async () => { if (!confirm(`确定删除账号 ${account.username}？\n\n删除后该账号无法登录且不可恢复（与其相关的历史任务保留）。`)) return; try { await api(`/api/admin/users/${encodeURIComponent(account.username)}`, { method: 'DELETE' }); toast(`账号 ${account.username} 已删除。`); await refreshAdmin(); } catch (err) { toast(err.message); } }); actions.append(del); }
        row.append(name, info, actions); usersRoot.append(row); });
      state.adminUsers = userData.users || [];
      const usageData = await api('/api/admin/usage');
      renderUsageCategories(usageData.categories);
      renderUsage(usageData);
      if (state.usageOwner && !$('account-detail').classList.contains('hidden')) await loadAccount(true);
    } catch (err) { toast(err.message); }
  }
  $('reload-templates').addEventListener('click', async () => { try { const result = await api('/api/admin/reload-templates', { method: 'POST', body: '{}' }); toast(`已加载 ${result.count} 个视频场景`); await bootstrap(); } catch (err) { toast(err.message); } });
  $('add-user-form').addEventListener('submit', async e => { e.preventDefault(); const form = e.currentTarget; const f = new FormData(form); try { await api('/api/admin/users', { method: 'POST', body: JSON.stringify({ username: f.get('username'), password: f.get('password'), role: f.get('role') }) }); form.reset(); toast('账号已添加。'); await refreshAdmin(); } catch (err) { toast(err.message); } });

  /* 管理端 · 参考音源库：选文件 → base64 → COS；上传/删除都返回整份新列表。 */
  $('audio-upload-btn').addEventListener('click', async () => {
    const input = $('audio-file');
    const file = input.files && input.files[0];
    if (!file) return toast('请先选择一个 MP3 或 WAV 文件。');
    if (file.size > 15 * 1024 * 1024) return toast('音频超过 15MB 上限，请先压缩。');
    const btn = $('audio-upload-btn');
    btn.disabled = true; btn.textContent = '上传中…';
    try {
      const data = await readAudioAsDataUrl(file);
      const result = await api('/api/audio-refs', {
        method: 'POST',
        body: JSON.stringify({ filename: file.name, name: $('audio-name').value.trim(), data }),
      });
      applyAudioRefs(result.items || []);
      input.value = ''; $('audio-name').value = '';
      toast('参考音源已上传到 COS。');
    } catch (err) { toast(err.message); }
    finally { btn.disabled = false; btn.textContent = '上传到音源库'; }
  });

  ['account-from', 'account-to', 'account-status'].forEach(id => $(id).addEventListener('change', () => loadAccount(true)));
  $('account-more').addEventListener('click', () => loadAccount(false));
  $('account-close').addEventListener('click', () => {
    $('account-detail').classList.add('hidden');
    state.usageOwner = ''; state.usageRows = []; state.usageTotal = 0;
  });
  /* ---------- 管理端 · 云端归档检索与分享 ---------- */
  state.archiveEntries = []; state.archiveLinks = [];
  async function searchArchive() {
    const style = $('archive-style').value.trim();
    if (!style) return toast('请输入款号');
    const btn = $('archive-search-btn');
    btn.disabled = true; btn.textContent = '搜索中…';
    try {
      const data = await api(`/api/admin/archive-search?style=${encodeURIComponent(style)}`);
      state.archiveEntries = data.entries || [];
      renderArchive(data);
    } catch (err) { toast(err.message); }
    finally { btn.disabled = false; btn.textContent = '搜索'; }
  }
  function renderArchive(data) {
    const result = $('archive-result');
    const root = $('archive-table');
    root.replaceChildren();
    $('archive-actions').classList.add('hidden');
    $('archive-copy-btn').classList.add('hidden');
    $('archive-zip-note').textContent = '';
    state.archiveLinks = [];
    if (!state.archiveEntries.length) { result.textContent = `云端没有找到与「${data.style}」相关的归档视频。`; return; }
    const src = data.source === 'cos' ? '（按云端路径匹配）' : '';
    result.textContent = `找到 ${state.archiveEntries.length} 个归档视频${src}，默认全选。`;
    const table = document.createElement('table');
    const thead = document.createElement('thead'); const hr = document.createElement('tr');
    ['', '时间', '批次号', '视频文件', '上传者'].forEach(label => { const th = document.createElement('th'); th.textContent = label; hr.append(th); });
    thead.append(hr); table.append(thead);
    const tbody = document.createElement('tbody');
    state.archiveEntries.forEach(entry => {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      const box = document.createElement('input'); box.type = 'checkbox'; box.checked = true; box.dataset.key = entry.key;
      td.append(box); tr.append(td);
      [entry.created_at ? new Date(entry.created_at * 1000).toLocaleString() : '—',
        entry.batch_no || '—', entry.key.split('/').pop(), entry.owner || '—'].forEach(value => {
        const c = document.createElement('td'); c.textContent = String(value); c.title = entry.key; tr.append(c);
      });
      tbody.append(tr);
    });
    table.append(tbody); root.append(table);
    $('archive-actions').classList.remove('hidden');
  }
  $('archive-search-btn').addEventListener('click', searchArchive);
  $('archive-style').addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); searchArchive(); } });
  // 勾选的归档对象 key：表格每次重建，checkbox 也跟着换，所以每次现取。
  function checkedArchiveKeys() {
    return [...$('archive-table').querySelectorAll('input[type="checkbox"]:checked')].map(box => box.dataset.key);
  }
  function humanSize(bytes) {
    const n = Number(bytes) || 0;
    if (n >= 1024 ** 3) return `${(n / 1024 ** 3).toFixed(1)} GB`;
    if (n >= 1024 ** 2) return `${Math.max(1, Math.round(n / 1024 ** 2))} MB`;
    return `${Math.max(1, Math.round(n / 1024))} KB`;
  }
  // 打包好后交给浏览器自己的下载器（有进度、可续传），不把整包读进前端内存。
  function triggerDownload(url) {
    const a = document.createElement('a');
    a.href = url; a.download = ''; a.style.display = 'none';
    document.body.append(a); a.click(); a.remove();
  }
  // 打包在服务端后台跑：这里只轮询进度，打完再发一次 GET 下载。
  $('archive-zip-btn').addEventListener('click', async () => {
    const keys = checkedArchiveKeys();
    if (!keys.length) return toast('请先勾选视频');
    const btn = $('archive-zip-btn'); const note = $('archive-zip-note');
    btn.disabled = true; btn.textContent = '正在打包…';
    note.textContent = `${keys.length} 条排队中，从云端取回要一会儿…`;
    try {
      const started = await api('/api/admin/archive-zip', { method: 'POST', body: JSON.stringify({ keys, style: $('archive-style').value.trim() }) });
      const token = started.token;
      const deadline = Date.now() + 15 * 60 * 1000;
      let info = started;
      while (info.state === 'building' && Date.now() < deadline) {
        note.textContent = `正在打包 ${info.done}/${info.total}${info.bytes ? ` · 已取回 ${humanSize(info.bytes)}` : ''}…`;
        await new Promise(resolve => setTimeout(resolve, 1500));
        info = await api(`/api/admin/archive-zip/${encodeURIComponent(token)}/status`);
      }
      if (info.state !== 'ready') throw new Error(info.error || '打包超时，请稍后重试。');
      triggerDownload(`/api/admin/archive-zip/${encodeURIComponent(token)}`);
      const failed = (info.failed || []).length;
      note.textContent = `已打包 ${info.done} 条 · ${humanSize(info.bytes)}`;
      toast(failed ? `已打包 ${info.done} 条，${failed} 条取回失败（已跳过）。` : `已打包 ${info.done} 条，开始下载…`);
    } catch (err) { toast(err.message); note.textContent = ''; }
    finally { btn.disabled = false; btn.textContent = '打包下载 ZIP'; }
  });
  $('archive-sign-btn').addEventListener('click', async () => {
    const keys = checkedArchiveKeys();
    if (!keys.length) return toast('请先勾选视频');
    const btn = $('archive-sign-btn');
    btn.disabled = true; btn.textContent = '正在生成…';
    try {
      const data = await api('/api/admin/archive-sign', { method: 'POST', body: JSON.stringify({ keys }) });
      state.archiveLinks = data.links || [];
      if ((data.failed || []).length) toast(`${data.failed.length} 个生成失败，其余已生成。`);
      else toast(`已生成 ${state.archiveLinks.length} 条链接，7 天内有效。`);
      $('archive-copy-btn').classList.toggle('hidden', !state.archiveLinks.length);
    } catch (err) { toast(err.message); }
    finally { btn.disabled = false; btn.textContent = '生成下载链接（7 天有效）'; }
  });
  $('archive-copy-btn').addEventListener('click', async () => {
    const text = state.archiveLinks.map(link => link.url).join('\n');
    try { await copyText(text); toast(`已复制 ${state.archiveLinks.length} 条链接。`); }
    catch (_) { toast('复制失败，请手动选择链接文本。'); }
  });

  // 供 batch.js 复用：同一套 api 封装、共享 state、同一个详情面板。
  // copyText 一并暴露：其它页面（款号对照表等）别再各写一套 clipboard 逻辑。
  window.OutfitApp = { api, toast, state, switchView, openJob, refreshFlatJobs, statusText, copyText,
    smallHistory: (id) => smallHistories[id], setCreatePane, applyRerun,
    collectTagSlots, fillTagSlots, tagSummaryText, TAG_LABELS,
    // 标签页改完标签/弃用后要刷新小批量页的模板下拉，否则仍能选到已弃用的场景
    reloadTemplates: loadTemplates,
    // 管理页保存提示词后，小批量/大批量两处下拉都要立刻同步
    refreshPrompts, applyPrompts,
    // 大批量页复用同一套 10 槽位组件与并发上传
    imageSlots: window.ImageSlots,
    // 视频模型下拉：小批量/大批量共用同一份清单与说明（批量页还要据此冻结表单）
    videoModels, videoModelLabel, fillVideoModelSelect, updateVideoModelHint };
  // Esc：先关任务详情，再关账户明细，符合"从最上层开始退"的直觉。
  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape') return;
    const detail = $('job-detail');
    if (detail && !detail.classList.contains('hidden')) {
      detail.classList.add('hidden'); state.selectedJob = null; state.detailStatus = null; return;
    }
    const account = $('account-detail');
    if (account && !account.classList.contains('hidden')) $('account-close').click();
  });
  async function init() { fetch('/healthz', { cache: 'no-store' }).then(r => r.ok ? r.json() : null).then(d => { if (d && d.dev) markDev(true); }).catch(() => {}); try { const data = await api('/api/me'); state.user = data.user; await bootstrap(); } catch (_) { showLogin(); } }
  init();
})();
