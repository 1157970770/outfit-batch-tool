/*
 * 大批量生产 + 历史任务分组（原生 JS，无框架）
 * 依赖 app.js 暴露的 window.OutfitApp：{ api, toast, state, switchView, openJob, refreshFlatJobs, statusText }
 *
 * 口径说明：
 * - 输出时长：`duration` 就是输出秒数，固定档恒传 7；新加的「自适应」由 `duration_mode`
 *   表达，引擎按模板逐条解析（≥7s 按 7s、4–7s 跟随模板、<4s 按 4s）。
 *   后端 web 层与 wan_api 统一为 `duration_ok()`（-1 或 2–30），7 合法且是默认值。
 * - 视频模型：批次级冻结（wan3.0-video / happywan），建批次时选定、随批次与每轮生产快照落盘；
 *   选项与说明来自 bootstrap.video_models（文案由后端给，页面不写死模型名）。
 * - 本页不展示任何金额/费用信息；花费统一在「管理 → 账户用量」里按账户核算。
 *   生产按钮的档位仍由后端 cost_estimate.options[i].count 决定（配置改了上限也能跟上），
 *   只是不再读取 amount。
 */
(() => {
  'use strict';
  const App = window.OutfitApp;
  if (!App) return;
  const { api, toast } = App;
  const $ = (id) => document.getElementById(id);

  const BATCH_DURATION_PARAM = 7;    // 固定档的输出秒数；自适应时由后端逐条解析
  // duration_mode 的展示文案：fixed 沿用历史叫法，adaptive 就是「输出时长」里新加的选项。
  const DURATION_MODE_TEXT = { fixed: '输出 7 秒（固定）', adaptive: '输出自适应（≤7 秒，短模板跟随）' };
  const DURATION_MODE_OF = (batch) => (txt(batch.duration_mode) === 'adaptive' ? 'adaptive' : 'fixed');
  const PRODUCE_STEPS = [5, 10, 20, 50, 100];
  // 最小生成单位：档位下限（服务端 produce_min 优先）。低于它只有一种情况放行——清单就剩这么多。
  const PRODUCE_MIN_FALLBACK = 5;
  // 候选分页：每页条数 = 实测容量（列数 × 能完整放下的行数），**保底 50**。
  // 候选区现在与右列等高（见 batch.css），实测 1920×880 候选网格约 654px 高 · 6 列 × 14 行 = 84 条/页，
  // 1920×990 是 6 × 16 = 96 条/页 —— 一页正好填满整块区域，不再有「分页条下面空 280px」的观感。
  // 保底 50 是为了手机/平板（那里候选区交回页面滚动，无法量容量）和极端矮屏不至于每页只剩几条。
  // 一次把筛选结果全拉到前端（接口 limit 上限 1000），翻页纯本地切片，不再发请求。
  const CAND_PAGE_MIN = 50;
  const CAND_FETCH_LIMIT = 500;
  const ITEM_PAGE = 60;
  const HISTORY_PAGE = 200;
  const POLL_MS = 4000;

  const ITEM_STATE_TEXT = { pending: '待生产', producing: '生产中', done: '已完成', failed: '失败' };
  const BATCH_STATE_TEXT = { draft: '草稿', locked: '已锁定', closed: '已关闭' };

  const b = {
    mode: 'list',            // list | new | view
    batches: [], listLoaded: false,
    current: null, items: [],
    candidates: [], selected: new Set(), candTotal: 0, candReady: 0,
    // 生产清单：selected 是本地乐观集合，selectionNames 存 id→名称，服务端草稿是最终真源。
    // 串行队列保证「连点多个 +」不会并发覆盖；seq 用来丢弃过期响应。
    selectionNames: new Map(), selectionPending: 0, selectionSeq: 0,
    selectionQueue: Promise.resolve(), selectionNeedsReload: false, pickedSig: '',
    selectionActiveBatch: '',
    // 评分筛选 / 排序：candRatingMin=0 不过滤；candSort='' 默认顺序、'rating' 评分高→低
    candRatingMin: 0, candSort: '',
    // 隐藏已用：本款号在之前批次里生产过的模板不进候选（服务端按款号-模板账本筛）。
    // usedSkipped 是这次被筛掉的条数，只用于提示，不参与筛选判断。
    hideUsed: false, usedSkipped: 0,
    // 排除标签：服务端黑名单筛掉的条数，只用于提示（标签面板的三态才是条件本身）。
    excludeSkipped: 0,
    candTagFilter: new Set(), onlySelected: false, candPage: 1, candPageItems: [], candPageBackup: 0,
    // 每页条数由 candCapacity() 实测写入（列数 × 行数，保底 CAND_PAGE_MIN），页面尺寸变了就重算
    candPageSize: CAND_PAGE_MIN, candObserver: null,
    tagFilters: {}, tagExcludes: {}, tagPanelOpen: false, formOpen: true,
    // 人物库：建批次时选定并整批冻结（batch.persona）。新建表单里可切，建好只能换批次。
    persona: '',
    previewId: '', resizeRaf: 0,
    itemFilter: 'all', itemLimit: ITEM_PAGE, itemsSignature: '',
    busy: false, pollTimer: null, activeJob: null,
    // 复查超时条目的轮询窗口（毫秒时间戳，0=不轮询）：点击复查后撑 3 分钟，
    // 等后台线程把「云端已出片」的条目补下载并翻成已完成。
    recheckPoll: 0,
    // 批次内快捷重跑：勾选的模板号集合。按 template_id 存（不是 DOM 勾选状态），
    // 4 秒轮询重建条目卡、切状态筛选、翻「加载更多」都不会丢勾选。
    rerunSelected: new Set(),
    // 右侧 9:16 预览栏当前展示的模板号（空=没点开）。按 template_id 记，
    // 轮询重建卡片、切筛选都不会把预览关掉；条目消失时 renderItemPanel 会自动收起。
    detailTid: '',
    // 建批次时的 10 槽位本地状态；锁定后追加细节图时的错误文案（轮询重渲染不丢）
    slots: [], slotBusy: false, slotError: '',
    // 分批生产页换定妆图：上传中标记与错误文案（4 秒轮询重渲染不丢）
    imageBusy: false, imageError: '',
    promptEditing: false,    // 锁定摘要里「修改提示词」的编辑态；切批次/退出时复位
    promptDraft: '',         // 编辑中的草稿文本（与 batch.prompt 分离，避免误覆盖）
    promptOpen: false,       // 提示词是否展开全文（默认折叠两行，页面更紧凑；4 秒轮询重渲染也靠它保持）
    groups: [], openGroups: new Set(), groupDetails: new Map(), groupSig: new Map(),
    emptyBatches: 0, historyMode: 'groups', flatWarned: false,
    styleUsed: {},           // 当前批次上衣款号已用过的模板（{id: {batch_no,...}}），防重标记
  };

  /* ---------- 小工具 ---------- */
  const num = (value, fallback = 0) => { const n = Number(value); return Number.isFinite(n) ? n : fallback; };
  const txt = (value) => (value === undefined || value === null ? '' : String(value));
  const Slots = window.ImageSlots;

  /* ---------- 多图槽位：定妆图=槽位1，细节图=槽位2–10 ----------
     界面编号「图N」= upload_ids[N-1] = 模型 imageUrls[N-1]，删除后自动左移。 */
  function batchSlotEntries(batch) {
    const urls = Array.isArray(batch && batch.image_urls) ? batch.image_urls : [];
    const names = Array.isArray(batch && batch.image_names) ? batch.image_names : [];
    const single = txt(batch && batch.image_url);
    const list = urls.length ? urls : (single ? [single] : []);
    return list.map((url, index) => ({
      url, previewUrl: '', file: null,
      name: names[index] || txt(batch && batch.image_name) || `图${index + 1}`,
      uploadId: String(url).split('/').pop() || '',
      status: 'done', progress: 100, error: '',
    }));
  }
  function renderFormSlots() {
    if (b.slotBind) { b.slotBind.refresh(); return; }
    Slots.renderSlots($('batch-image-slots'), b.slots, {
      inputId: 'batch-image-file', readonly: b.mode !== 'new',
    });
  }
  function slotInfoText() {
    $('batch-image-info').classList.remove('is-warn');
    $('batch-image-info').textContent = b.slots.length
      ? `已选 ${b.slots.length} / ${Slots.maxSlots} 张 · 槽位 1 是定妆图，其余依次为图2…图${b.slots.length}`
      : '槽位 1 = 定妆图（整批共用，必填），其余为可选细节图。';
  }
  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }
  function fmtTime(ts) {
    const n = Number(ts);
    return Number.isFinite(n) && n > 0 ? new Date(n * 1000).toLocaleString() : '—';
  }
  // 档位与上限以 /api/bootstrap 的 service 为准（max_batch_items / max_batch_run_items / produce_choices），
  // 这里的常量只在服务端没给时兜底。
  function serviceLimits() {
    const svc = App.state.service || {};
    const choices = Array.isArray(svc.produce_choices)
      ? svc.produce_choices.map((value) => Number(value)).filter((value) => Number.isFinite(value) && value > 0)
      : [];
    return {
      choices: choices.length ? choices : PRODUCE_STEPS,
      maxBatchItems: Math.min(1000, num(svc.max_batch_items, 500) || 500),
      maxRunItems: num(svc.max_batch_run_items, PRODUCE_STEPS[PRODUCE_STEPS.length - 1]) || PRODUCE_STEPS[PRODUCE_STEPS.length - 1],
      produceMin: Math.max(1, num(svc.produce_min, PRODUCE_MIN_FALLBACK) || PRODUCE_MIN_FALLBACK),
    };
  }
  // 任务分类：以 /api/bootstrap 的 service.task_categories 为准（后端 TASK_CATEGORIES 是唯一真源）；
  // 服务端没下发时退回这两条业务线，保证页面还能用。
  const TASK_CATEGORY_FALLBACK = ['服装换装', '项链手串'];
  function taskCategories() {
    const svc = App.state.service || {};
    const list = Array.isArray(svc.task_categories)
      ? svc.task_categories.map((value) => txt(value).trim()).filter(Boolean)
      : [];
    return list.length ? list : TASK_CATEGORY_FALLBACK;
  }
  // 老批次没有分类：给一个占位项（value=''），不要假装它当时就属于「服装换装」。
  // 分类在建批次时冻结，查看已有批次只读（setFormFrozen 会一起禁用）。
  function fillCategoryOptions(selected) {
    const select = $('batch-category');
    if (!select) return;
    const current = selected === undefined || selected === null ? select.value : txt(selected);
    const values = taskCategories();
    select.replaceChildren();
    if (!current || !values.includes(current)) {
      const label = current ? `${current}（已停用）` : '未分类（老批次）';
      select.append(new Option(label, current));
    }
    values.forEach((value) => select.append(new Option(value, value)));
    select.value = current;
  }
  // 生产条数的合法区间：上限同时受「单次上限」与「清单剩余」钳制；
  // 剩余不足最小单位时下限降到 1（否则零头永远提交不出去）。
  function produceRange(batch) {
    const limits = serviceLimits();
    if (!batch) return { pending: 0, cap: 0, min: limits.produceMin };
    const total = num(batch.total_items, b.items.length);
    const pending = Math.max(0, num(batch.pending, total - num(batch.done) - num(batch.failed)));
    const cap = Math.min(limits.maxRunItems, pending);
    const min = cap < limits.produceMin ? Math.min(1, cap) : limits.produceMin;
    return { pending, cap, min };
  }
  // 生产按钮的档位：优先后端 cost_estimate.options 的 count（配置改了单次上限也能跟上），
  // 没有时就退回本地三档。本页不展示金额，只取档位。
  function produceCounts(batch) {
    const est = batch && batch.cost_estimate;
    if (est && Array.isArray(est.options) && est.options.length) {
      const counts = est.options
        .filter((option) => num(option.count) > 0)
        .map((option) => num(option.count));
      if (counts.length) return { source: 'server', counts };
    }
    return { source: 'local', counts: serviceLimits().choices };
  }
  function scopeParam() {
    const user = App.state.user;
    if (!(user && user.role === 'admin' && App.state.showAll)) return 'mine';
    // 管理员"查看全部"时再叠加账户维度；普通账号永远只能看到自己。
    const owner = App.state.ownerFilter ? `&owner=${encodeURIComponent(App.state.ownerFilter)}` : '';
    return `all${owner}`;
  }
  /* 按批次整批下载：只给真实的大批量批次用（小批量试跑 / 未分组都没有批次）。
     打包在服务端后台线程里跑（几十条视频要几十秒），这里只负责「建任务 → 轮询进度 →
     打完再交给浏览器原生下载」；不直接 <a href=zip>，是因为打包期间没有响应头，
     页面上什么都看不到，用户会以为没点上。 */
  const ZIP_POLL_MS = 800;
  const zipJobs = new Map();   // token → 进度面板上的一个条目

  function fmtBytes(n) {
    const v = Math.max(0, Number(n) || 0);
    if (v >= 1024 ** 3) return `${(v / 1024 ** 3).toFixed(2)} GB`;
    if (v >= 1024 ** 2) return `${(v / 1024 ** 2).toFixed(0)} MB`;
    if (v >= 1024) return `${(v / 1024).toFixed(0)} KB`;
    return `${v} B`;
  }

  function zipPanel() {
    let panel = $('zip-progress');
    if (!panel) {
      panel = el('div', 'zip-progress');
      panel.id = 'zip-progress';
      panel.setAttribute('aria-live', 'polite');
      document.body.append(panel);
    }
    return panel;
  }

  function zipStatusText(data) {
    if (data.state === 'ready') return `打包完成 · 共 ${num(data.total)} 个 · ${fmtBytes(data.bytes)}`;
    if (data.state === 'failed') return txt(data.error) || '打包失败。';
    const done = num(data.done), total = num(data.total);
    const size = num(data.total_bytes) ? ` · ${fmtBytes(data.bytes)} / ${fmtBytes(data.total_bytes)}` : '';
    return `已打包 ${done} / ${total}${size}`;
  }

  function zipEtaText(entry) {
    const data = entry.data;
    if (!data || data.state !== 'building') return '';
    const done = num(data.done), total = num(data.total);
    const elapsed = (Date.now() - entry.startedAt) / 1000;
    if (!done || !total || elapsed < 1.5 || done >= total) return '打包中…';
    const eta = Math.max(1, Math.round(elapsed / done * (total - done)));
    return `约剩 ${eta} 秒`;
  }

  function renderZipJob(entry) {
    const data = entry.data;
    const pct = data.state === 'ready' ? 100
      : num(data.total) ? Math.min(100, Math.round(num(data.done) / num(data.total) * 100)) : 0;
    entry.root.classList.toggle('is-ready', data.state === 'ready');
    entry.root.classList.toggle('is-failed', data.state === 'failed');
    entry.fill.style.width = `${pct}%`;
    entry.text.textContent = zipStatusText(data);
    entry.eta.textContent = data.state === 'building'
      ? `${pct}% · ${zipEtaText(entry)}` : (data.state === 'ready' ? '已开始下载' : '');
    entry.actions.replaceChildren();
    if (data.state === 'ready') {
      const again = el('button', 'quiet btn-sm', '再次下载');
      again.type = 'button';
      again.title = '成品 zip 在服务器上保留 6 小时';
      again.addEventListener('click', () => zipDownload(entry.batchId, data.token));
      entry.actions.append(again);
    }
    if (Array.isArray(data.failed) && data.failed.length) {
      const warn = el('small', 'zip-job-warn', `${data.failed.length} 条没能打包（文件可能已被清理）`);
      entry.actions.append(warn);
    }
  }

  function zipDownload(batchId, token) {
    const a = document.createElement('a');
    a.href = `/api/batches/${encodeURIComponent(batchId)}/files.zip/jobs/${encodeURIComponent(token)}`;
    a.rel = 'noopener';
    document.body.append(a);
    a.click();
    a.remove();
  }

  function createZipEntry(data, batchId, panel) {
    const root = el('div', 'zip-job');
    const head = el('div', 'zip-job-head');
    const title = el('b', null, `${txt(data.label) || '批次'} · ${num(data.total)} 个视频`);
    const close = el('button', 'zip-job-close', '×');
    close.type = 'button';
    close.title = '关闭这条提示（打包在后台继续，可稍后在历史里重新下载）';
    head.append(title, close);
    const bar = el('div', 'zip-job-bar');
    const fill = el('i');
    bar.append(fill);
    const text = el('div', 'zip-job-text', '准备中…');
    const eta = el('div', 'zip-job-eta', '');
    const actions = el('div', 'zip-job-actions');
    root.append(head, bar, text, eta, actions);
    const entry = { token: txt(data.token), batchId: txt(batchId), data, root, fill, text, eta,
      actions, timer: 0, startedAt: Date.now(), autoDone: false };
    close.addEventListener('click', () => {
      clearTimeout(entry.timer);
      root.remove();
      zipJobs.delete(entry.token);
      if (zipJobs.size === 0) panel.classList.add('hidden');
    });
    panel.classList.remove('hidden');
    panel.append(root);
    zipJobs.set(entry.token, entry);
    return entry;
  }

  function pollZipJob(entry) {
    clearTimeout(entry.timer);
    const url = `/api/batches/${encodeURIComponent(entry.batchId)}/files.zip/jobs/`
      + `${encodeURIComponent(entry.token)}/status`;
    api(url).then(data => {
      if (!zipJobs.has(entry.token)) return;
      entry.data = data;
      renderZipJob(entry);
      if (data.state === 'ready') {
        if (!entry.autoDone) { entry.autoDone = true; zipDownload(entry.batchId, entry.token); }
        return;
      }
      if (data.state === 'failed') { toast(`整批下载失败：${txt(data.error) || '打包失败'}`); return; }
      entry.timer = setTimeout(() => pollZipJob(entry), ZIP_POLL_MS);
    }).catch(err => {
      if (!zipJobs.has(entry.token)) return;
      // 轮询偶发失败（重启/网络抖动）不该立刻报错：再试几次，避免用户白等。
      entry.pollErrors = (entry.pollErrors || 0) + 1;
      if (entry.pollErrors >= 4) {
        entry.data = { ...entry.data, state: 'failed', error: `进度查询失败：${err.message}` };
        renderZipJob(entry);
        return;
      }
      entry.timer = setTimeout(() => pollZipJob(entry), ZIP_POLL_MS * 2);
    });
  }

  async function downloadBatchZip(batchId, button, runNo) {
    const id = txt(batchId);
    const run = num(runNo);
    if (!id || (button && button.disabled)) return;
    const label = button ? button.textContent : '';
    if (button) { button.disabled = true; button.textContent = '准备中…'; }
    try {
      // run 为空 = 整批（老行为）；带 run = 只打这一轮，后端按轮次号取该轮 job 的成片。
      const data = await api(`/api/batches/${encodeURIComponent(id)}/files.zip/jobs`,
        { method: 'POST', body: JSON.stringify(run ? { run } : {}) });
      let entry = zipJobs.get(txt(data.token));
      // 同一批次同一范围只留最新一条：清单变了（又出了新片）以后，服务端会作废旧 token，
      // 旧面板留着只会轮询出一条假的「打包任务不存在」，让人以为下载坏了。
      for (const [oldToken, old] of [...zipJobs]) {
        if (oldToken === txt(data.token)) continue;
        if (old.batchId !== id) continue;
        if (txt((old.data || {}).scope || 'batch') !== txt(data.scope || 'batch')) continue;
        clearTimeout(old.timer);
        old.root.remove();
        zipJobs.delete(oldToken);
      }
      if (!entry) entry = createZipEntry(data, id, zipPanel());
      entry.data = data;
      renderZipJob(entry);
      if (data.state === 'ready') {
        if (!entry.autoDone) { entry.autoDone = true; zipDownload(id, data.token); }
      } else {
        toast(`已开始打包 ${num(data.total)} 个视频，右下角显示进度。`);
        pollZipJob(entry);
      }
    } catch (err) {
      toast(`${run ? `下载第 ${run} 批` : '整批下载'}失败：${err.message}`);
    } finally {
      if (button && button.isConnected) {
        button.disabled = false;
        button.textContent = label || '下载整批视频';
      }
    }
  }
  /* 批次永久档案：款号 / 提示词 / 提示词历史 / 全部参考图的本地副本。
     先 probe 拿数量，再走浏览器原生下载；老批次第一次下载由后端补档，可能要等几秒。 */
  async function downloadBatchArchive(batchId, button) {
    const id = txt(batchId);
    if (!id || (button && button.disabled)) return;
    const label = button ? button.textContent : '';
    if (button) { button.disabled = true; button.textContent = '准备档案…'; }
    try {
      const probe = await api(`/api/batches/${encodeURIComponent(id)}/archive.zip?probe=1`);
      const count = num(probe.count);
      const a = document.createElement('a');
      a.href = probe.download_url
        || `/api/batches/${encodeURIComponent(id)}/archive.zip`;
      a.rel = 'noopener';
      document.body.append(a);
      a.click();
      a.remove();
      toast(count
        ? `正在下载批次档案（含 ${count} 张参考图）…`
        : '正在下载批次档案…');
    } catch (err) {
      toast(`档案下载失败：${err.message}`);
    } finally {
      if (button && button.isConnected) {
        button.disabled = false;
        button.textContent = label || '下载档案（ZIP）';
      }
    }
  }

  function openJobDetail(jobId, templateId) {
    if (!jobId) return;
    App.switchView('history-view');
    App.openJob(jobId, templateId ? { templateId: txt(templateId) } : null);
  }

  /* ---------- 步骤条与面板显隐 ---------- */
  function renderStepper(active) {
    document.querySelectorAll('.batch-step').forEach((node, index) => {
      node.classList.toggle('is-done', active >= 0 && index < active);
      node.classList.toggle('is-active', index === active);
      if (index === active) node.setAttribute('aria-current', 'step');
      else node.removeAttribute('aria-current');
    });
  }
  function show(panelId, visible) { $(panelId).classList.toggle('hidden', !visible); }

  function renderBatch() {
    const batch = b.current;
    if (b.mode === 'list' || (!batch && b.mode !== 'new')) {
      show('batch-work', false);
      $('batch-list').classList.remove('hidden');
      renderStepper(-1);
      renderBatchList();
      updateExitButton();
      return;
    }
    $('batch-list').classList.add('hidden');
    show('batch-work', true);

    const creating = b.mode === 'new';
    const batchState = txt(batch && batch.state) || 'draft';
    const locked = !creating && (batchState === 'locked' || batchState === 'closed');

    show('batch-step-a', true);
    show('batch-step-b', !creating && !locked);
    show('batch-step-c', locked);
    show('batch-step-d', locked);
    setFormFrozen(!creating);
    renderBatchPersona();
    renderBatchPersonaNote();
    setBatchFormOpen(creating ? true : b.formOpen);
    updateExitButton();
    if (creating) {
      renderStepper(0);
    } else {
      fillBatchForm(batch);
      if (locked) {
        renderStepper(3);
        renderSummary(batch);
        renderSlotManage(batch);
        renderProduce(batch);
        renderItems();
      } else {
        renderStepper(1);
        updateBatchCounts();
      }
    }
    // 面板刚显隐完，等一帧再量高度（候选区高度跟着页头/步骤条/工具条的实际高度走），
    // 顺带核一遍每页条数：面板从隐藏变可见时网格才第一次有真实高度
    queueCandLayout();
  }

  /* ---------- 人物库（大批量） ----------
     后端把人物库存成 batch.persona，建批次那一刻冻结（候选、提示词、模板快照都只对它负责）。
     草稿态也不允许换人物——候选是按库下发的，换库等于换整批素材；要换只能新建批次。
     表单里没建批次时可以切，切完清掉候选缓存并回到「还没拉候选」的状态。 */
  function renderBatchPersona() {
    const box = $('batch-persona');
    const hint = $('batch-persona-hint');
    if (!box) return;
    if (!window.PersonaUI || !PersonaUI.isEnabled()) {
      box.classList.add('hidden');
      if (hint) hint.classList.add('hidden');
      return;
    }
    const frozenId = txt(b.current && b.current.persona);
    const creating = b.mode === 'new' && !b.current;
    const value = frozenId || b.persona || PersonaUI.current();
    box.classList.remove('hidden');
    if (hint) {
      hint.classList.remove('hidden');
      hint.textContent = frozenId
        ? `本批人物库已冻结为 ${PersonaUI.chipLabel(frozenId)}；要换人物请新建批次。`
        : '一个批次只能属于一个人物库；建好后整批冻结，换人物请新建批次。';
    }
    PersonaUI.render(box, {
      value,
      disabled: !creating,
      disabledHint: '批次已建好，人物库整批冻结；要换人物请新建批次。',
      onChange: (id) => {
        b.persona = id;
        b.candTotal = 0; b.candReady = 0;
        resetCandidates();
        renderBatchPersona();
      },
    });
  }

  /* 步骤 2 工具条上的「本批人物库」标识：看一眼就知道这批是 A 还是 B 的素材。 */
  function renderBatchPersonaNote() {
    const note = $('batch-persona-note');
    if (!note) return;
    const pid = txt(b.current && b.current.persona);
    const visible = !!pid && !!window.PersonaUI && PersonaUI.isEnabled();
    note.classList.toggle('hidden', !visible);
    if (visible) note.textContent = `人物库 ${PersonaUI.chipLabel(pid)}`;
  }

  /* ---------- 退出批次（界面导航，不动服务端数据） ----------
     草稿态：步骤 1 卡片上的「退出当前批次计划」——把界面退回批次列表，批次仍是 draft，
     冻结的设置、定妆图、提示词、生产清单都在服务端草稿里；下次从列表点「继续筛选」会恢复清单。
     已锁定/已关闭：步骤 3 / 4 卡片上的「退出批次」——同样是纯界面导航，清单和进度都保留。 */
  function updateExitButton() {
    const draftBtn = $('batch-exit-btn');
    const state = txt(b.current && b.current.state) || 'draft';
    const draftVisible = b.mode === 'view' && !!b.current && !!b.current.id && state === 'draft';
    if (draftBtn) {
      draftBtn.classList.toggle('hidden', !draftVisible);
      draftBtn.disabled = !draftVisible || b.busy;
    }
    // 锁定/关闭态的退出按钮：与草稿同款交互，只是文案不带「计划」，也不清本地勾选
    const viewVisible = b.mode === 'view' && !!b.current && !!b.current.id && state !== 'draft';
    for (const id of ['batch-c-exit-btn', 'batch-d-exit-btn']) {
      const btn = $(id);
      if (!btn) continue;
      btn.classList.toggle('hidden', !viewVisible);
      btn.disabled = !viewVisible || b.busy;
    }
    // 「关闭批次」：锁定态才有意义；还有任务在跑时置灰（后端也会 409，这里先拦住）。
    const closeBtn = $('batch-d-close-btn');
    if (closeBtn) {
      const closable = b.mode === 'view' && !!b.current && !!b.current.id && state === 'locked';
      const running = !!(b.current && b.current.active_job_id);
      closeBtn.classList.toggle('hidden', !closable);
      closeBtn.disabled = !closable || b.busy || running;
      closeBtn.title = running
        ? '还有生产任务在跑，等它跑完才能关闭批次'
        : '关闭后不能再提交生产；清单、记录与已出的视频都保留';
    }
    // 整批下载：只有已锁定/已关闭、且确实出过片的大批量批次才给入口。
    // 草稿态、小批量试跑页不渲染；后端另有一道「非试跑」资格校验。
    const dlBtn = $('batch-download-all');
    if (dlBtn) {
      const done = num(b.current && b.current.done);
      const canDownload = b.mode === 'view' && !!txt(b.current && b.current.id)
        && state !== 'draft' && done > 0;
      dlBtn.classList.toggle('hidden', !canDownload);
      dlBtn.disabled = !canDownload || b.busy;
      dlBtn.title = canDownload
        ? `打包下载本批次全部已出片视频（清单已完成 ${done} 条；`
          + '重跑版与原片一起下载，已有原片的重跑版文件名带 CP- 前缀）' : '';
    }
    // 永久档案：只要批次存在就给入口（草稿也能下，档案里已有款号/提示词/当前图片）；
    // 老批次第一次下载时由后端补复制图片，不阻塞页面。
    const archiveBtn = $('batch-archive-download');
    if (archiveBtn) {
      const canArchive = b.mode === 'view' && !!txt(b.current && b.current.id);
      archiveBtn.classList.toggle('hidden', !canArchive);
      archiveBtn.disabled = !canArchive || b.busy;
      archiveBtn.title = canArchive
        ? `下载永久档案：款号、提示词、提示词历史与全部参考图（批次 ${txt(b.current.batch_no) || b.current.id}）` : '';
    }
  }
  function exitBatch() {
    if (b.mode !== 'view' || !b.current || b.busy) return;
    const state = txt(b.current.state) || 'draft';
    b.mode = 'list';
    b.current = null;
    b.items = [];
    b.itemsSignature = '';
    b.activeJob = null;
    b.recheckPoll = 0;                       // 离开批次：复查轮询窗口作废
    b.promptEditing = false;                 // 编辑态不跨批次残留
    stopPoll();
    resetCandidates();
    resetItemsView();
    renderBatch();
    loadBatches(true);
    window.scrollTo(0, 0);
    toast(state === 'draft'
      ? '已退出这个批次，草稿仍然保留；点「继续筛选」可以接着做。'
      : '已退回批次列表，批次数据不变。');
  }

  /* 关闭批次：状态机 draft → locked → closed 的最后一步。
     只改批次本身，不动清单、不删视频、不碰已产出的 job —— 关闭后历史分组里仍能看到。 */
  async function closeBatch() {
    const batch = b.current;
    if (!batch || !batch.id || b.busy) return;
    if ((txt(batch.state) || 'draft') !== 'locked') return;
    if (txt(batch.active_job_id)) { toast('还有生产任务在跑，等它跑完再关闭。'); return; }
    if (!confirm(`关闭批次 ${txt(batch.batch_no) || batch.id}？\n\n关闭后不能再提交生产，清单与已产出的视频都保留；历史里随时能查。`)) return;
    b.busy = true;
    updateExitButton();
    try {
      await api(`/api/batches/${encodeURIComponent(batch.id)}/close`, { method: 'POST', body: '{}' });
      toast('批次已关闭。');
      b.busy = false;
      await refreshBatch(false);
    } catch (err) {
      b.busy = false;
      toast(err.message);
      updateExitButton();
    }
  }

  /* ---------- 步骤 A：建批次 ---------- */
  function setFormFrozen(frozen) {
    ['batch-no', 'batch-title', 'batch-image-file', 'batch-prompt-select', 'batch-prompt-body', 'batch-resolution', 'batch-model', 'batch-duration', 'batch-category'].forEach((id) => {
      const node = $(id);
      if (node) node.disabled = frozen;
    });
    // 6 栏位标签随批次冻结：整排一起禁用/解禁
    document.querySelectorAll('#batch-tags input[data-tag-slot]').forEach((input) => { input.disabled = frozen; });
    $('batch-create-btn').disabled = frozen;
    $('batch-image-slots').classList.toggle('is-frozen', frozen);
    $('batch-a-hint').textContent = frozen
      ? '批次级设置已冻结：任务分类、画质、时长、视频模型、定妆图建立后不可改；细节图可在步骤 3 追加，提示词在步骤 4「分批生产」里可改（只影响之后的生产）。'
      : '任务分类、画质、时长、视频模型、定妆图在批次级冻结；提示词建好后仍可在分批生产阶段修改。';
  }
  // 已有批次：折叠冻结的建批次表单（省下一整屏）；新建批次时必须是展开的。
  function setBatchFormOpen(open) {
    const card = $('batch-step-a');
    const body = $('batch-a-body');
    const btn = $('batch-a-toggle');
    const summary = $('batch-a-summary');
    if (!card || !body || !btn) return;
    const collapsible = b.mode !== 'new';
    const collapsed = collapsible && !open;
    b.formOpen = !collapsed;
    card.classList.toggle('is-collapsed', collapsed);
    body.classList.toggle('hidden', collapsed);
    if (summary) summary.classList.toggle('hidden', !collapsed);
    btn.classList.toggle('hidden', !collapsible);
    btn.textContent = collapsed ? '展开设置' : '收起设置';
    btn.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
    queueCandLayout();
  }
  function fillBatchForm(batch) {
    $('batch-no').value = txt(batch.batch_no);
    fillCategoryOptions(txt(batch.category));
    // 6 栏位标签：老批次只有 style_no 时映射到「上衣」栏位显示。
    const legacy = !batch.tags && txt(batch.style_no) ? { top: txt(batch.style_no) } : batch.tags;
    App.fillTagSlots('batch-tags', legacy || {});
    $('batch-title').value = txt(batch.title);
    if (txt(batch.resolution)) $('batch-resolution').value = txt(batch.resolution);
    // 视频模型：老批次没有该字段 → 落服务端默认；选项来自 bootstrap（不写死模型名）。
    App.fillVideoModelSelect('batch-model', txt(batch.model));
    // 输出时长：老批次没有 duration_mode，一律回落到「固定」（按 duration 显示）。
    $('batch-duration').value = DURATION_MODE_OF(batch);
    // 生成声音：老批次没有该字段，按「关」显示（与改动前的换装不出声一致）。
    if ($('batch-audio')) $('batch-audio').checked = !!batch.audio;
    const promptId = txt(batch.prompt_id);
    if (promptId && [...$('batch-prompt-select').options].some((option) => option.value === promptId)) {
      $('batch-prompt-select').value = promptId;
    }
    if (txt(batch.prompt)) $('batch-prompt-body').value = txt(batch.prompt);
    updateBatchPromptCount();
    const imageName = txt(batch.image_name);
    const imageUrls = Array.isArray(batch.image_urls) ? batch.image_urls : [];
    const slotCount = imageUrls.length || (txt(batch.image_url) ? 1 : 0);
    $('batch-image-info').textContent = slotCount
      ? `图片 ${slotCount} 张 · 槽位 1 定妆图：${imageName || '—'}`
      : '这个批次还没有绑定定妆图。';
    const durationValue = batch.duration === null || batch.duration === undefined ? BATCH_DURATION_PARAM : num(batch.duration, BATCH_DURATION_PARAM);
    const durationText = DURATION_MODE_TEXT[DURATION_MODE_OF(batch)]
      || (durationValue > 0 ? `输出 ${durationValue} 秒` : '输出跟随素材时长');
    // 收起状态下这一行就是「这个批次是什么」的全部信息
    $('batch-a-summary').textContent = [
      txt(batch.batch_no) || '未命名批次',
      txt(batch.category) || '未分类',
      App.tagSummaryText(batch.tags, txt(batch.style_no)) || '',
      txt(batch.title) || '',
      txt(batch.resolution) || '—',
      App.videoModelLabel(batch.model) || '',
      durationText,
      batch.audio ? '带声音' : '',
      slotCount ? `图片 ${slotCount} 张` : '未绑定定妆图',
    ].filter(Boolean).join(' · ');
    // 查看已有批次：槽位只读，缩略图走 /api/uploads/{id}（后端只给 owner/admin 看）。
    // 必须就地替换内容：bindSlotEvents 持有的是同一个数组引用。
    const entries = batchSlotEntries(batch);
    b.slots.length = 0;
    for (const entry of entries) b.slots.push(entry);
    renderFormSlots();
  }
  function resetBatchForm() {
    $('batch-no').value = '';
    fillCategoryOptions(taskCategories()[0] || '');
    App.fillTagSlots('batch-tags', {});
    $('batch-title').value = '';
    $('batch-prompt-body').value = '';
    // 新建批次默认「自适应」：短模板跟随、长模板封顶 7 秒，仍可在下拉里改回固定 7 秒。
    $('batch-duration').value = 'adaptive';
    // 视频模型默认跟随服务端（bootstrap.default_video_model），换批次时复位。
    App.fillVideoModelSelect('batch-model');
    // 生成声音默认关：新建批次时显式复位，避免沿用上一条记录的勾选状态。
    if ($('batch-audio')) $('batch-audio').checked = false;
    Slots.resetSlots(b.slots);
    $('batch-image-file').value = '';
    b.slotError = '';
    slotInfoText();
    renderFormSlots();
    const promptSelect = $('batch-prompt-select');
    if (promptSelect && promptSelect.options.length) {
      promptSelect.selectedIndex = 0;
      $('batch-prompt-body').value = promptSelect.selectedOptions[0]?.dataset.body || '';
    }
    updateBatchPromptCount();
    clearBatchError();
    setFormFrozen(false);
  }
  function updateBatchPromptCount() {
    $('batch-prompt-length').textContent = `${$('batch-prompt-body').value.length} / 4000`;
  }
  function showBatchError(text) {
    const node = $('batch-create-error');
    node.textContent = text;
    node.classList.toggle('hidden', !text);
  }
  function clearBatchError() { showBatchError(''); }

  async function createBatch() {
    if (b.busy) return;
    const batchNo = $('batch-no').value.trim();
    const category = $('batch-category').value;
    const title = $('batch-title').value.trim();
    const promptBody = $('batch-prompt-body').value.trim();
    const promptId = $('batch-prompt-select').value;
    const resolution = $('batch-resolution').value;
    clearBatchError();
    if (batchNo.length < 1 || batchNo.length > 40) { showBatchError('批次号必填，1–40 个字符。'); $('batch-no').focus(); return; }
    if (!category) { showBatchError('请选择任务分类（服装换装 / 项链手串）。'); $('batch-category').focus(); return; }
    if (!b.slots.length || !b.slots[0].file) { showBatchError('请先在槽位 1 上传定妆图。'); return; }
    if (!promptId) { showBatchError('请选择提示词模板。'); return; }
    if (!promptBody) { showBatchError('提示词不能为空，请选择模板或填写内容。'); return; }
    if (promptBody.length > 4000) { showBatchError('提示词最多 4000 个字符。'); return; }

    // 人物库：一个批次只能一个人（后端也校验），建批次时冻结进 batch.persona。
    const persona = b.persona || (window.PersonaUI ? PersonaUI.current() : '');
    if (window.PersonaUI && PersonaUI.isEnabled() && !persona) {
      showBatchError('请先选择人物库（一个新批次只能属于一个人物库）。'); return;
    }
    const tags = App.collectTagSlots('batch-tags');
    if (!tags.top) { showBatchError('请填写「上衣」款号（云端归档路径按它命名）。'); return; }
    const btn = $('batch-create-btn');
    b.busy = true; btn.disabled = true; btn.textContent = '正在上传图片…';
    try {
      // 提交时并发上传 3 张；已成功的格子不会重传（失败后可整体重试）
      const upload = await Slots.uploadImages(b.slots, {
        concurrency: 3,
        onProgress: (info) => { btn.textContent = `正在上传 ${info.done}/${info.total} 张…`; renderFormSlots(); },
      });
      renderFormSlots();
      if (!upload.ok) {
        const first = upload.failures[0];
        throw new Error(`第 ${first.index} 张图片（${first.name}）上传失败：${first.message}`);
      }
      const ids = upload.uploadIds;
      btn.textContent = '正在创建批次…';
      const payload = { batch_no: batchNo, category, title, tags, prompt_id: promptId, prompt: promptBody, resolution, model: $('batch-model').value, duration: BATCH_DURATION_PARAM, duration_mode: $('batch-duration').value || 'adaptive', audio: !!($('batch-audio') && $('batch-audio').checked), upload_ids: ids, upload_id: ids[0], persona };
      const data = await api('/api/batches', { method: 'POST', body: JSON.stringify(payload) });
      if (!data.batch || !data.batch.id) throw new Error('服务端没有返回批次信息，请刷新后重试。');
      Slots.resetSlots(b.slots);          // 上传用的 object URL 用完即释放
      b.current = data.batch;
      b.persona = txt(data.batch.persona) || persona;
      b.mode = 'view';
      b.formOpen = false;   // 建好就收起冻结的设置，直接看候选
      resetCandidates();
      toast(`批次 ${txt(b.current.batch_no) || batchNo} 已建好，接着筛候选。`);
      renderBatch();
      await fetchCandidates();
    } catch (err) {
      showBatchError(err.message);
      toast(err.message);
    } finally {
      b.busy = false;
      btn.disabled = false;
      btn.textContent = '创建批次';
      renderBatch();
    }
  }

  /* ---------- 批次图片槽位（建批次时编辑，查看已有批次时只读） ---------- */
  function bindDropZone() {
    const input = $('batch-image-file');
    const root = $('batch-image-slots');
    b.slotBind = Slots.bindSlotEvents(root, input, b.slots, {
      // 步骤 A 在「新建」模式可编辑；查看已有批次（表单冻结）只读
      isReadonly: () => b.mode !== 'new' || b.busy || b.slotBusy,
      onChange: () => {
        slotInfoText();
        // 只重建 DOM，事件委托保持不变；inputId 让空槽直接用原生 label 打开选择器
        Slots.renderSlots(root, b.slots, {
          inputId: 'batch-image-file',
          readonly: b.mode !== 'new' || b.busy || b.slotBusy,
        });
      },
      onError: (text) => {
        $('batch-image-info').textContent = text;
        $('batch-image-info').classList.add('is-warn');
        toast(text);
      },
    });
  }

  /* ---------- 提示词 ---------- */
  function fillPromptSelect() {
    const select = $('batch-prompt-select');
    if (!select) return;
    const prompts = App.state.prompts || [];
    const previous = select.value;
    select.replaceChildren();
    for (const prompt of prompts) {
      const option = document.createElement('option');
      option.value = prompt.id;
      option.textContent = prompt.title;
      option.dataset.body = prompt.body || '';
      select.append(option);
    }
    if (previous && [...select.options].some((option) => option.value === previous)) select.value = previous;
    if (b.mode === 'new') {
      const first = select.selectedOptions[0];
      $('batch-prompt-body').value = first ? (first.dataset.body || '') : '';
    }
    updateBatchPromptCount();
  }

  // 管理页新增/修改模板后由 app.js 调用：只重建下拉，不打断当前页其它输入。
  function refreshPrompts() { fillPromptSelect(); }

  /* ---------- 步骤 B：标签筛选与候选 ---------- */
  /* 每个标签三态循环：不选 → 包含（同色描边）→ 排除（红色划线）→ 不选。
     包含沿用原来的「同类 OR、跨类 AND」；排除是黑名单，命中任一排除标签即剔除。 */
  const TAG_STATE_NEXT = { '': 'include', include: 'exclude', exclude: '' };
  const TAG_STATE_MARK = { '': '', include: '✓', exclude: '✕' };
  function tagStateOf(category, tag) {
    if ((b.tagExcludes[category] || []).includes(tag)) return 'exclude';
    if ((b.tagFilters[category] || []).includes(tag)) return 'include';
    return '';
  }
  function paintTagChip(chip, state) {
    chip.dataset.state = state;
    chip.setAttribute('aria-pressed', state ? 'true' : 'false');
    const mark = chip.querySelector('.tag-filter-mark');
    if (mark) mark.textContent = TAG_STATE_MARK[state] || '';
  }
  function renderBatchTagFilters() {
    const root = $('batch-tag-groups');
    if (!root) return;
    const st = App.state;
    const categories = (st.tagCategories && st.tagCategories.length) ? st.tagCategories : Object.keys(st.tagValues || {});
    const tagValues = st.tagValues || {};
    const hasAny = categories.some((category) => (tagValues[category] || []).length);
    // 标签面板默认收起：候选区要靠这一百多像素挤进一屏，展开交给「标签筛选」按钮。
    $('batch-tag-card').dataset.hasTags = hasAny ? '1' : '0';
    if (!hasAny) b.tagPanelOpen = false;
    applyTagPanel();
    root.replaceChildren();
    if (!hasAny) return;
    for (const category of categories) {
      const tags = tagValues[category] || [];
      if (!tags.length) continue;
      const group = el('fieldset', 'tag-filter-group');
      group.append(el('legend', null, category));
      const wrap = el('div', 'tag-filter-options');
      for (const tag of tags) {
        // 用 button 而不是 checkbox：三态（包含/排除/取消）用 data-state 表达，点击即循环。
        const chip = el('button', 'tag-filter-option');
        chip.type = 'button';
        chip.dataset.category = category;
        chip.dataset.tag = tag;
        chip.title = `${category} · ${tag}\n点击切换：包含 → 排除 → 取消`;
        chip.append(el('span', 'tag-filter-mark', ''), el('span', null, tag));
        paintTagChip(chip, tagStateOf(category, tag));
        chip.addEventListener('click', () => {
          paintTagChip(chip, TAG_STATE_NEXT[chip.dataset.state] || '');
          const picked = collectBatchTagSelection();
          b.tagFilters = picked.filters;
          b.tagExcludes = picked.excludes;
          scheduleCandidatesRefresh();
        });
        wrap.append(chip);
      }
      group.append(wrap);
      root.append(group);
    }
  }
  function collectBatchTagSelection() {
    const filters = {};
    const excludes = {};
    document.querySelectorAll('#batch-tag-groups .tag-filter-option').forEach((chip) => {
      const state = chip.dataset.state;
      if (state !== 'include' && state !== 'exclude') return;
      const bucket = state === 'include' ? filters : excludes;
      const category = chip.dataset.category;
      (bucket[category] || (bucket[category] = [])).push(chip.dataset.tag);
    });
    return { filters, excludes };
  }
  function syncTagInputs() {
    document.querySelectorAll('#batch-tag-groups .tag-filter-option').forEach((chip) => {
      paintTagChip(chip, tagStateOf(chip.dataset.category, chip.dataset.tag));
    });
  }
  // 标签面板开合：收起时只留工具条上的按钮，候选区就能多吃几行。
  function applyTagPanel() {
    const card = $('batch-tag-card');
    const btn = $('batch-tag-toggle');
    if (!card || !btn) return;
    const hasTags = card.dataset.hasTags === '1';
    const open = hasTags && b.tagPanelOpen;
    card.classList.toggle('hidden', !open);
    btn.disabled = !hasTags;
    btn.classList.toggle('is-on', open);
    btn.setAttribute('aria-expanded', open ? 'true' : 'false');
    btn.title = hasTags ? (open ? '收起标签筛选' : '展开标签筛选') : '模板还没有标签可选';
    queueCandLayout();
  }
  function toggleTagPanel() {
    b.tagPanelOpen = !b.tagPanelOpen;
    applyTagPanel();
  }
  function resetCandidates() {
    b.candidates = [];
    b.selected = new Set();
    b.selectionNames = new Map();
    b.selectionSeq += 1;              // 丢弃上一个批次还在飞的清单响应
    b.selectionNeedsReload = false;
    b.selectionActiveBatch = '';
    b.pickedSig = '';
    b.candTagFilter.clear();
    b.onlySelected = false;
    b.candPage = 1;
    b.candPageItems = [];
    b.candPageBackup = 0;
    b.candTotal = 0; b.candReady = 0; b.usedSkipped = 0;
    if ($('batch-only-selected')) $('batch-only-selected').checked = false;
    clearPreview();
    renderCandChips();
    renderCandidates();
    $('batch-tag-summary').textContent = '';
    $('batch-cand-note').classList.add('hidden');
  }

  /* ---------- 生产清单（服务端草稿持久化） ----------
     勾选不再是「本页内存状态」：每次加入/移出都串行 POST 到 /selection，
     服务端草稿是最终真源。刷新标签只会重拉候选，不会动 selected。 */
  function applyServerSelection(batch) {
    const rows = Array.isArray(batch && batch.draft_selection) ? batch.draft_selection : [];
    b.selected = new Set();
    b.selectionNames = new Map();
    for (const row of rows) {
      const id = txt(row && (row.id || row.template_id));
      if (!id) continue;
      b.selected.add(id);
      b.selectionNames.set(id, txt(row.name) || id);
    }
    b.pickedSig = '';
    renderPickedTray();
    paintSelection();
  }

  function selectionName(id) {
    return b.selectionNames.get(id) || id;
  }

  function renderPickedTray() {
    const root = $('batch-picked');
    if (!root) return;
    const ids = [...b.selected];
    const wasHidden = root.classList.contains('hidden');
    root.classList.toggle('hidden', !ids.length);
    // 托盘出现/消失会改变候选网格高度，每页条数要重新实测，否则最后一页会多出一截滚动。
    if (wasHidden !== !ids.length) queueCandLayout();
    const sig = ids.map((id) => `${id}\u0001${selectionName(id)}`).join('\u0002');
    if (b.pickedSig === sig) return;
    b.pickedSig = sig;
    const count = $('batch-picked-count');
    if (count) count.textContent = ids.length ? `已加入 ${ids.length} 条` : '';
    const list = $('batch-picked-list');
    if (!list) return;
    const fragment = document.createDocumentFragment();
    for (const id of ids) {
      const chip = el('span', 'batch-picked-item');
      const name = el('span', 'batch-picked-name', selectionName(id));
      name.title = `${selectionName(id)}（${id}）`;
      const remove = el('button', 'batch-picked-remove', '×');
      remove.type = 'button';
      remove.title = `从清单移出 ${selectionName(id)}`;
      remove.setAttribute('aria-label', `从清单移出 ${selectionName(id)}`);
      remove.addEventListener('click', () => removeSelection([id]));
      chip.append(name, remove);
      fragment.append(chip);
    }
    list.replaceChildren(fragment);
  }

  function addToSelection(items) {
    const max = serviceLimits().maxBatchItems;
    const added = [];
    let overflow = false;
    for (const item of items) {
      const id = txt(item && item.id);
      if (!id || b.selected.has(id)) continue;
      if (b.selected.size >= max) { overflow = true; break; }
      b.selected.add(id);
      b.selectionNames.set(id, txt(item.name) || id);
      added.push(id);
    }
    if (overflow) {
      toast(added.length
        ? `单批最多 ${max} 条，超出部分没有加入清单。`
        : `单批最多 ${max} 条，清单已经满了。`);
    }
    return added;
  }

  function paintSelection() {
    document.querySelectorAll('#batch-cand-grid .batch-cand[data-id]').forEach((tile) => {
      const id = txt(tile.dataset.id);
      const on = b.selected.has(id);
      const ready = tile.dataset.ready !== '0';
      tile.classList.toggle('is-selected', on);
      tile.setAttribute('aria-pressed', on ? 'true' : 'false');
      const add = tile.querySelector('.batch-cand-add');
      if (!add) return;
      add.textContent = on ? '✓' : '+';
      add.setAttribute('aria-pressed', on ? 'true' : 'false');
      add.disabled = !ready && !on;
      add.title = on ? '已在清单，点击移出' : (ready ? '加入生产清单' : '未上传云端，不能加入');
      add.setAttribute('aria-label', on ? `从清单移出 ${selectionName(id)}` : `加入清单 ${selectionName(id)}`);
    });
    updateBatchCounts();
  }

  function queueSelection(op, ids) {
    const batchId = txt(b.current && b.current.id);
    if (!batchId) return Promise.resolve();
    const seq = ++b.selectionSeq;
    b.selectionActiveBatch = batchId;
    const payload = { op };
    if (op !== 'clear') payload.template_ids = [...new Set((ids || []).map(txt).filter(Boolean))];
    if (op === 'add') {
      payload.tag_filters = b.tagFilters;
      payload.tag_excludes = b.tagExcludes;
    }
    b.selectionPending += 1;
    b.selectionQueue = b.selectionQueue.then(async () => {
      try {
        const data = await api(`/api/batches/${encodeURIComponent(batchId)}/selection`, {
          method: 'POST',
          body: JSON.stringify(payload),
        });
        if (seq === b.selectionSeq && data.batch && b.current && txt(b.current.id) === batchId) {
          applyServerSelection(data.batch);
        }
      } catch (err) {
        if (seq === b.selectionSeq) {
          b.selectionNeedsReload = true;
          toast(err.message);
        }
      } finally {
        b.selectionPending = Math.max(0, b.selectionPending - 1);
        // 即使这里已经切到别的批次，也要刷新计数，否则旧请求的 pending 会把新批次的
        // 锁定按钮一直卡在 disabled。
        updateBatchCounts();
        if (seq === b.selectionSeq && b.selectionNeedsReload && b.selectionPending === 0) {
          b.selectionNeedsReload = false;
          loadBatchDetail(true).catch(() => {});
        }
      }
    });
    updateBatchCounts();
    return b.selectionQueue;
  }

  function removeSelection(ids) {
    const removed = [];
    for (const id of ids || []) {
      const key = txt(id);
      if (key && b.selected.delete(key)) { b.selectionNames.delete(key); removed.push(key); }
    }
    if (!removed.length) return [];
    paintSelection();
    if (b.onlySelected) renderCandidates();
    queueSelection('remove', removed);
    return removed;
  }

  function addManyToSelection(items) {
    const added = addToSelection(items || []);
    if (!added.length) return [];
    paintSelection();
    queueSelection('add', added);
    return added;
  }

  function clearSelection() {
    if (!b.selected.size) return;
    b.selected = new Set();
    b.selectionNames = new Map();
    b.pickedSig = '';
    paintSelection();
    queueSelection('clear');
  }

  function toggleSelection(item, tile) {
    if (!item || !item.id) return;
    if (b.selected.has(item.id)) { removeSelection([item.id]); return; }
    if (!item.ready) { previewCandidate(item, tile); return; }
    const added = addToSelection([item]);
    if (!added.length) { previewCandidate(item, tile); return; }
    paintSelection();
    queueSelection('add', added);
  }

  async function refreshStyleUsed(batch) {
    const top = txt((batch && batch.tags && batch.tags.top) || (batch && batch.style_no) || '');
    if (!top) { b.styleUsed = {}; return; }
    try {
      const data = await api(`/api/style-usage?top=${encodeURIComponent(top)}`);
      b.styleUsed = data.used || {};
    } catch { b.styleUsed = {}; }
  }

  async function fetchCandidates() {
    const batch = b.current;
    if (!batch || !batch.id) return;
    await refreshStyleUsed(batch);   // 先查该款号已用模板，候选行才能挂「已用」标记
    const btn = $('batch-candidates-btn');   // 按钮已移除，保留空值兜底以兼容旧调用点
    const picked = collectBatchTagSelection();
    b.tagFilters = picked.filters;
    b.tagExcludes = picked.excludes;
    if (btn) { btn.disabled = true; btn.textContent = '正在筛选…'; }
    $('batch-tag-summary').textContent = '正在匹配候选…';
    try {
      const data = await api(`/api/batches/${encodeURIComponent(batch.id)}/candidates`, {
        method: 'POST',
        body: JSON.stringify({
          tag_filters: b.tagFilters,
          tag_excludes: b.tagExcludes,
          limit: CAND_FETCH_LIMIT,
          rating_min: b.candRatingMin,
          sort: b.candSort,
          hide_used: !!b.hideUsed,
        }),
      });
      const items = Array.isArray(data.items) ? data.items : [];
      b.candidates = items.map((item) => ({
        id: txt(item.id),
        name: txt(item.name) || `场景 ${txt(item.id)}`,
        tags: Array.isArray(item.tags) ? item.tags.map(txt) : [],
        ready: item.ready !== false,
        rating: Math.min(5, Math.max(0, num(item.rating, 0))),
        // 上传时间（epoch 秒，0 = 历史导入没记录）：服务端已按它倒序，这里只给 tooltip 用
        uploaded_at: num(item.uploaded_at, 0),
      }));
      // filtered_total 是「筛选命中总数」（可能大于本次返回条数），total 只是这一批的条数。
      b.candTotal = num(data.filtered_total, num(data.total, b.candidates.length));
      b.candReady = num(data.ready_count, b.candidates.filter((item) => item.ready).length);
      // 服务端按款号-模板账本筛掉的条数：只用于说清「为什么候选变少了」
      b.usedSkipped = num(data.used_skipped);
      // 排除标签筛掉的条数：同样只用于提示，候选本身已经不含被排除的模板。
      b.excludeSkipped = num(data.exclude_skipped);
      // 生产清单保存在服务端草稿：刷新标签、翻页、隐藏已用只影响候选展示，
      // 不会清空已加入的条目；要移出请点卡片上的 ✓ 或清单托盘里的 ×。
      b.candTagFilter.clear();
      b.onlySelected = false;
      $('batch-only-selected').checked = false;
      b.candPage = 1;              // 换了筛选条件就回到第 1 页
      b.candPageBackup = 0;
      const matched = b.candTotal || b.candidates.length;
      // 「隐藏已用」筛掉多少条要说出来，否则用户只会觉得候选突然变少了
      const skipped = b.hideUsed && b.usedSkipped ? ` · 已隐藏 ${b.usedSkipped} 条本款号用过的` : '';
      const excluded = b.excludeSkipped ? ` · 排除标签筛掉 ${b.excludeSkipped} 条` : '';
      $('batch-tag-summary').textContent = `匹配 ${matched} 个场景 · 可生产 ${b.candReady} 个${excluded}${skipped}`;
      if (!b.candidates.length && b.excludeSkipped) {
        showCandNote(`排除标签筛掉了 ${b.excludeSkipped} 条候选，没有剩余结果；放宽排除条件再试。`);
      } else if (!b.candidates.length && b.hideUsed && b.usedSkipped) {
        showCandNote(`本款号的模板已经用完了：筛掉 ${b.usedSkipped} 条用过的之后没有剩余候选；关掉「隐藏已用」可以看全部。`);
      } else if (b.candidates.length < matched) {
        showCandNote(`服务端只返回了前 ${b.candidates.length} 条候选（共 ${matched} 条），分页只覆盖返回的这批，请再用标签收窄范围。`);
      } else if (!b.candReady) {
        showCandNote('候选都还没上传到云端，现在只能预览，不能锁定生产。');
      } else {
        showCandNote('');
      }
      renderCandChips();
      renderCandidates();
      if (!b.candidates.length) {
        toast(b.excludeSkipped
          ? `排除标签筛掉了 ${b.excludeSkipped} 条候选，没有剩余结果；放宽排除条件再试。`
          : b.hideUsed && b.usedSkipped
            ? `本款号能用的模板已经用完了（筛掉 ${b.usedSkipped} 条用过的）；关掉「隐藏已用」可以看全部。`
            : '当前筛选没有匹配的场景，换一组标签试试。');
      }
    } catch (err) {
      b.candidates = [];
      renderCandChips();
      renderCandidates();
      $('batch-tag-summary').textContent = err.message;
      showCandNote(err.message);
      toast(err.message);
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = '刷新候选'; }
    }
  }

  /* 标签筛选改动后自动重匹配：300ms 去抖，连点多个标签只发一次请求 */
  let candRefreshTimer = null;
  function scheduleCandidatesRefresh() {
    clearTimeout(candRefreshTimer);
    candRefreshTimer = setTimeout(() => { fetchCandidates().catch(() => {}); }, 300);
  }

  /* 标签 → 大类。服务端 filter_items() 的语义是「同一大类内命中任一标签即可（OR）、
     跨大类必须全部命中（AND）」，本地快筛必须照抄；否则同一大类勾两个标签
     （例如 近景 + 中景）会被当成「必须同时包含」，候选瞬间变 0 条。 */
  function tagCategoryOf() {
    const st = (App && App.state) || {};
    const values = st.tagValues || {};
    const map = new Map();
    for (const category of Object.keys(values)) {
      for (const tag of values[category] || []) {
        if (!map.has(tag)) map.set(tag, category);
      }
    }
    return map;
  }

  /* 当前筛选命中的候选（只受标签快筛影响，不受「只看已选」影响）。
     「全选全部 N 条」的 N 就取这里的长度 —— 是筛选后的真实条数，不是 500 这个拉取上限。 */
  function candidateMatched() {
    let list = b.candidates;
    if (b.candTagFilter.size) {
      const categoryOf = tagCategoryOf();
      // 认不出大类的标签各自成组（退化为「必须同时包含」），不静默放宽条件。
      const groups = new Map();
      for (const tag of b.candTagFilter) {
        const key = categoryOf.get(tag) || `\u0000${tag}`;
        if (!groups.has(key)) groups.set(key, []);
        groups.get(key).push(tag);
      }
      const wanted = [...groups.values()];
      list = list.filter((item) => wanted.every((tags) => tags.some((tag) => item.tags.includes(tag))));
    }
    return list;
  }
  function candidateVisible() {
    const list = candidateMatched();
    return b.onlySelected ? list.filter((item) => b.selected.has(item.id)) : list;
  }
  function candPageCount(total, size) {
    const per = Math.max(1, num(size, b.candPageSize) || CAND_PAGE_MIN);
    return total > 0 ? Math.ceil(total / per) : 1;
  }

  /* ---------- 每页条数：按候选网格的实测容量算 ----------
     列数从 getComputedStyle(grid).gridTemplateColumns 解析（auto-fill 解析完就是一串 px 轨道）；
     行数 = floor((可用高 + 行距) / (卡片高 + 行距))；卡片高优先量现存卡片，
     一张卡都没有时造一张同结构的隐藏探针卡，量完即删 —— 不写死 39px，字号/内距改了也不会错。
     ≤900px（手机/平板）候选网格交给页面滚动，没有「一屏内放几行」这回事，按保底条数分页。 */
  function candColumnCount(grid, style) {
    const raw = String(style.gridTemplateColumns || '').trim();
    const tracks = raw ? raw.split(/\s+/) : [];
    if (tracks.length && tracks.every((track) => /\d(px|%)?$/.test(track))) return tracks.length;
    // 兜底：解析不出轨道就按「容器宽 / 最小列宽」估，190px 是桌面 auto-fill 的下限
    const gap = parseFloat(style.columnGap) || 5;
    return Math.max(1, Math.floor((grid.clientWidth + gap) / (190 + gap)));
  }
  function candCardHeight(grid, width) {
    const existing = grid.querySelector('.batch-cand');
    if (existing) {
      const measured = existing.getBoundingClientRect().height;
      if (measured > 0) return measured;
    }
    // 探针卡：结构与真卡完全一致（同一个 candidateTile），绝对定位到网格外，量完立刻删，不参与布局
    const probe = candidateTile({ id: '__probe__', name: '探针卡片', tags: ['探针'], ready: true });
    probe.setAttribute('aria-hidden', 'true');
    probe.style.cssText = `position:absolute;left:-9999px;top:0;visibility:hidden;pointer-events:none;width:${Math.max(40, width)}px`;
    grid.append(probe);
    const measured = probe.getBoundingClientRect().height;
    probe.remove();
    return measured;
  }
  function candCapacity() {
    const grid = $('batch-cand-grid');
    if (!grid) return CAND_PAGE_MIN;
    if (window.innerWidth <= 900) return CAND_PAGE_MIN;
    const style = getComputedStyle(grid);
    const gap = parseFloat(style.rowGap) || 0;
    const cols = candColumnCount(grid, style);
    const paddingY = (parseFloat(style.paddingTop) || 0) + (parseFloat(style.paddingBottom) || 0);
    const avail = grid.clientHeight - paddingY;
    // 列宽只用来给探针定宽；卡片高与宽度无关（文件名/标签都单行省略），不必精确到亚像素
    const cardH = candCardHeight(grid, grid.clientWidth / cols);
    if (!(avail > 0) || !(cardH > 0)) return CAND_PAGE_MIN;
    const rows = Math.max(1, Math.floor((avail + gap) / (cardH + gap)));
    return Math.max(CAND_PAGE_MIN, cols * rows);
  }

  /* 候选网格：本地分页，一次渲染一整页（条数 = 实测容量，保底 50 条）。
     **顺序不能反**：先定高度 → 再算容量 → 再切片（容量是按网格实际高度算出来的）。
     翻页不重建整份列表，只换这一页的卡片；b.selected 是跨页唯一的选中事实来源。 */
  function renderCandidates(settling) {
    const grid = $('batch-cand-grid');
    // 1) 高度：候选区已被 CSS 拉伸到与右列等高，这里只把「至少到视口底部」写进 --batch-cand-h 当下限
    syncCandHeight();
    // 2) 容量：网格实际高度 + 卡片实际高度 → 这一页放得下几条
    const size = candCapacity();
    b.candPageSize = size;
    const visible = candidateVisible();
    const pageCount = candPageCount(visible.length, size);
    // 筛选 / 反选 / 取消选中 / 视口变高都会让页数变少：夹住页码，别停在一页空网格上
    b.candPage = Math.min(Math.max(1, num(b.candPage, 1)), pageCount);
    const start = (b.candPage - 1) * size;
    const slice = visible.slice(start, start + size);
    b.candPageItems = slice;
    const fragment = document.createDocumentFragment();
    for (const item of slice) fragment.append(candidateTile(item));
    grid.replaceChildren(fragment);
    if (!visible.length) {
      grid.append(el('div', 'empty batch-cand-empty',
        b.candidates.length ? '当前过滤条件下没有候选，清掉「只看已选」或标签定位试试。' : '还没有候选，选好标签后会自动匹配。'));
    }
    renderCandPager(visible.length, pageCount, start, slice.length, size);
    updateBatchCounts();
    ensurePreview();
    // 探针量与真卡可能有亚像素差：有真卡后复核一次容量，不同就再排一次（只重排一次，不递归）
    if (!settling && slice.length && candCapacity() !== size) renderCandidates(true);
  }

  function renderCandPager(total, pageCount, start, shown, size) {
    const pager = $('batch-cand-pager');
    if (!pager) return;
    const empty = total === 0;
    pager.classList.toggle('hidden', empty);
    // 「加入全部 N 条」的数字跟着筛选走，按钮文案就是点下去会加入的范围
    const matched = candidateMatched();
    const readyMatched = matched.filter((item) => item.ready).length;
    const allBtn = $('batch-select-all');
    const label = `加入全部 ${matched.length} 条`;
    if (allBtn.textContent !== label) allBtn.textContent = label;
    allBtn.disabled = !readyMatched;
    allBtn.title = readyMatched < matched.length
      ? `当前筛选共 ${matched.length} 条，其中 ${readyMatched} 条已上传云端可加入清单；未上传的 ${matched.length - readyMatched} 条加不了。`
      : `把当前筛选下全部 ${matched.length} 条加入清单（跨 ${candPageCount(matched.length, size)} 页）；已加入的不会重复。`;
    if (empty) return;
    $('batch-page-prev').disabled = b.candPage <= 1;
    $('batch-page-next').disabled = b.candPage >= pageCount;
    const info = $('batch-page-info');
    info.textContent = `第 ${b.candPage} / ${pageCount} 页`;
    info.title = `本页显示第 ${start + 1}–${start + shown} 条（每页 ${size} 条），共 ${total} 条`;
  }

  function goCandPage(page) {
    const pageCount = candPageCount(candidateVisible().length, b.candPageSize);
    const next = Math.min(Math.max(1, page), pageCount);
    if (!Number.isFinite(next) || next === b.candPage) return;
    b.candPage = next;
    renderCandidates();
    scrollCandTop();
  }

  /* 翻页后把视线带回候选区顶部。桌面候选网格自己滚（改 scrollTop 即可），
     平板/手机是整页滚动，得把窗口拉回候选区。
     桌面一页正好一屏、页面本身不该有滚动条，这时绝不能动窗口 —— 一滚就把候选区推到视口上方，
     底下留出一大片空白（这正是之前那个 bug 的现场）。 */
  function scrollCandTop() {
    const grid = $('batch-cand-grid');
    const main = document.querySelector('.batch-cand-main');
    if (grid) grid.scrollTop = 0;
    if (!main) return;
    const maxScroll = Math.max(0, document.documentElement.scrollHeight - window.innerHeight);
    if (maxScroll <= 0) return;   // 页面不可滚（桌面固定高度模式），交给网格自己
    const rect = main.getBoundingClientRect();
    if (rect.top >= 0 && rect.top < window.innerHeight * 0.5) return;
    const top = rect.top + (window.scrollY || window.pageYOffset || 0) - 8;
    window.scrollTo(0, Math.min(maxScroll, Math.max(0, Math.round(top))));
  }

  /* 候选 tooltip 里的上传日期：服务端已按上传时间倒序排好，这里只是让使用者确认哪条是新传的。
     老模板没有上传时间（历史导入），照实说「未知」，不拿编号编日期。 */
  function candUploadText(item) {
    const ts = num(item.uploaded_at, 0);
    if (!ts) return '上传日期未知（历史导入的模板）';
    const d = new Date(ts * 1000);
    const pad = (n) => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())} 上传`;
  }

  /* 密集候选行：一行「加入清单」钮 + 文件名，二行标签单行省略；整卡可点 = 加入 + 预览。
     未上传的候选不能加入清单（服务端锁定会拒），但仍然可以点开看，才知道为什么不能用。 */
  function candidateTile(item) {
    const selected = b.selected.has(item.id);
    const tile = el('div', `batch-cand${selected ? ' is-selected' : ''}${item.ready ? '' : ' is-unready'}`);
    tile.dataset.id = item.id;
    tile.dataset.ready = item.ready ? '1' : '0';
    tile.tabIndex = 0;
    tile.setAttribute('role', 'button');
    tile.setAttribute('aria-pressed', selected ? 'true' : 'false');
    tile.setAttribute('aria-label', item.ready
      ? `加入清单并预览 ${item.name}`
      : `预览 ${item.name}（未上传云端，不能加入清单）`);
    tile.title = item.ready
      ? `${item.name}（${item.id}）\n${candUploadText(item)}\n点击加入生产清单并在右侧预览；点 + 加入，点 ✓ 移出`
      : `${item.name}（${item.id}）\n${candUploadText(item)}\n还没有上传到云端，只能预览、不能加入清单`;

    const add = el('button', 'batch-cand-add', selected ? '✓' : '+');
    add.type = 'button';
    add.disabled = !item.ready && !selected;
    add.setAttribute('aria-pressed', selected ? 'true' : 'false');
    add.setAttribute('aria-label', selected ? `从清单移出 ${item.name}` : `加入清单 ${item.name}`);
    add.title = selected ? '已在清单，点击移出' : (item.ready ? '加入生产清单' : '未上传云端，不能加入');
    add.addEventListener('click', (event) => {
      event.stopPropagation();
      toggleSelection(item, tile);
    });

    const line = el('span', 'batch-cand-line');
    const name = el('span', 'batch-cand-name', item.name);
    name.title = item.name;
    line.append(name);
    // 评分徽标：标签库打的分（1-5 星），没打分不显示，不占格子
    if (item.rating > 0) line.append(el('span', 'batch-cand-badge batch-cand-badge-rating', `★${item.rating}`));
    if (!item.ready) line.append(el('span', 'batch-cand-badge', '未上传'));
    const usedInfo = b.styleUsed[item.id];
    if (usedInfo) {
      line.append(el('span', 'batch-cand-badge batch-cand-badge-used',
        `已用${txt(usedInfo.batch_no) ? `·${txt(usedInfo.batch_no)}` : ''}`));
      tile.title += `\n款号已在批次「${txt(usedInfo.batch_no) || txt(usedInfo.batch_id) || '未知'}」用过该模板`;
    }
    // 标签全部展示：>5 个缩字号（is-dense），>12 个再缩一档（is-tiny），换行铺开不截断
    const tagCount = item.tags.length;
    const tags = item.tags.join(' / ');
    const meta = el('div', 'batch-cand-meta', `${item.id}${tags ? ` · ${tags}` : ''}`);
    if (tagCount > 12) meta.classList.add('is-tiny');
    else if (tagCount > 5) meta.classList.add('is-dense');
    meta.title = tagCount ? item.tags.join(' / ') : item.id;
    tile.append(add, line, meta);

    const activate = () => {
      if (item.ready && !b.selected.has(item.id)) {
        // 点卡片是「加入」，不做反选：预览一圈不该把清单里的条目悄悄移出
        const added = addToSelection([item]);
        if (added.length) {
          paintSelection();
          queueSelection('add', added);
          if (b.onlySelected) { renderCandidates(); return; }
        }
      }
      previewCandidate(item, tile);
    };
    tile.addEventListener('click', activate);
    tile.addEventListener('keydown', (event) => {
      if (event.target !== tile) return;
      if (event.key !== 'Enter' && event.key !== ' ' && event.key !== 'Spacebar') return;
      event.preventDefault();
      activate();
    });
    return tile;
  }

  const PREVIEW_PLACEHOLDER = '进入候选后会在这里自动播放第一条，点任意候选即可切换（整页只有一个播放器）。';

  function showPreviewNote(text, isError) {
    const node = $('batch-preview-note');
    if (!node) return;
    // 真实的加载失败优先：别被后面姗姗来迟的「自动播放被拦」提示盖掉
    const hasError = node.classList.contains('is-error') && !node.classList.contains('hidden');
    if (hasError && text && !isError) return;
    node.textContent = txt(text);
    node.classList.toggle('is-error', !!text && !!isError);
    node.classList.toggle('hidden', !text);
  }
  function clearPreview() {
    const video = $('batch-preview-video');
    b.previewId = '';
    if (video) {
      video.removeAttribute('src');
      video.muted = false;
      video.classList.add('is-empty');
      if (video.load) video.load();
    }
    $('batch-preview-name').textContent = PREVIEW_PLACEHOLDER;
    showPreviewNote('');
    document.querySelectorAll('.batch-cand.is-previewing').forEach((node) => node.classList.remove('is-previewing'));
  }
  // 整页只有这一个 <video>：切候选只改 src，绝不按候选数量建 video 标签。
  function previewCandidate(item, tile) {
    const video = $('batch-preview-video');
    if (!video || !item || !item.id) return;
    document.querySelectorAll('.batch-cand.is-previewing').forEach((node) => node.classList.remove('is-previewing'));
    if (tile) tile.classList.add('is-previewing');
    $('batch-preview-name').textContent = `${item.name}（${item.id}）`;
    if (!item.ready) {
      // 未上传的候选云端没有文件，/preview 只会 404 —— 与其给一块黑屏，不如直接说原因
      b.previewId = '';
      video.removeAttribute('src');
      video.muted = false;
      video.classList.add('is-empty');
      if (video.load) video.load();
      showPreviewNote('这条候选还没上传到云端，云端没有可播放的预览；上传后重新筛选就能勾选进清单。');
      return;
    }
    const src = `/api/templates/${encodeURIComponent(item.id)}/preview`;
    const changed = video.getAttribute('src') !== src;
    b.previewId = item.id;
    if (changed) {
      showPreviewNote('');
      video.classList.remove('is-empty');
      video.src = src;
      if (video.load) video.load();
    }
    if (changed) tryPlay(video);
  }
  function tryPlay(video) {
    let promise;
    try { promise = video.play(); } catch (_) {
      showPreviewNote('浏览器拦住了自动播放，点一下播放键即可查看。');
      return;
    }
    if (!promise || typeof promise.then !== 'function') return;
    promise.catch(() => {
      // 多数浏览器只允许静音自动播放：先静音再试一次，仍被拦就提示手动点（原生控件一直在）
      if (!video.muted) {
        video.muted = true;
        const retry = video.play();
        if (retry && typeof retry.then === 'function') {
          retry.catch(() => showPreviewNote('浏览器拦住了自动播放，点一下播放键即可查看。'));
        }
        return;
      }
      showPreviewNote('浏览器拦住了自动播放，点一下播放键即可查看。');
    });
  }
  // 进入候选（或翻到某一页）后自动把这一页第一条可用候选送进播放器（用户已手动选过就不打扰）
  function ensurePreview() {
    const panel = $('batch-step-b');
    const video = $('batch-preview-video');
    if (!panel || !video || panel.classList.contains('hidden')) return;
    if (b.previewId) return;
    const all = candidateVisible();
    const pageReady = (b.candPageItems || []).filter((item) => item.ready);
    const first = pageReady[0] || all.find((item) => item.ready) || all[0];
    if (!first) return;
    previewCandidate(first, tileById(first.id));
  }
  function tileById(id) {
    const grid = $('batch-cand-grid');
    if (!grid) return null;
    return [...grid.children].find((node) => node.dataset && node.dataset.id === id) || null;
  }

  /* 候选区高度：候选区现在**跟着右列（播放器）等高**，实际高度由 CSS 的 grid 行高决定。
     这里的实测值只作为**下限**写进 --batch-cand-h，含义是「候选区至少长到视口底部（再留 12px）」，
     防止在右列比视口还矮的极端屏上候选区缩成一条。它**不参与**决定播放器高度 ——
     播放器只认 .batch-preview-video 的 clamp(320px,72vh,760px)，一个像素都不许动。
     于是整页仍会被右列撑出纵向滚动，这是播放器面积的代价，不是 bug。 */
  const CAND_BOTTOM_GAP = 12;   // 候选区底边到视口底部留的空隙，与 .shell 的 12px 同口径
  const CAND_MIN_H = 240;

  function candPanelVisible() {
    const panel = $('batch-step-b');
    const work = $('batch-work');
    return !!panel && !!work && !panel.classList.contains('hidden') && !work.classList.contains('hidden');
  }

  function syncCandHeight() {
    const main = document.querySelector('.batch-cand-main');
    const layout = document.querySelector('.batch-cand-layout');
    if (!main || !layout) return;
    // 变量写在候选区与右列的**共同父级**上，便于统一调试/取值
    const host = layout;
    if (!candPanelVisible() || window.innerWidth <= 900) {
      host.style.removeProperty('--batch-cand-h');
      return;
    }
    const scrollY = window.scrollY || window.pageYOffset || 0;
    const topInDoc = main.getBoundingClientRect().top + scrollY;
    const height = Math.max(CAND_MIN_H, Math.round(window.innerHeight - topInDoc - CAND_BOTTOM_GAP));
    host.style.setProperty('--batch-cand-h', `${height}px`);
  }

  /* 视口 / 表单开合 / 标签面板开合 / 提示行显隐 → 候选网格高度变了 → 每页条数得重算。
     rAF 合并连续 resize；只有容量真的变了才重建这一页（页码由 renderCandidates 夹取）。 */
  function queueCandLayout() {
    if (b.resizeRaf) cancelAnimationFrame(b.resizeRaf);
    b.resizeRaf = requestAnimationFrame(() => {
      b.resizeRaf = 0;
      syncCandHeight();
      if (!candPanelVisible()) return;
      if (candCapacity() !== b.candPageSize) renderCandidates();
    });
  }
  function showCandNote(text) {
    const node = $('batch-cand-note');
    if (!node) return;
    node.textContent = txt(text);
    node.classList.toggle('hidden', !text);
    queueCandLayout();
  }
  function updateBatchCounts() {
    const chosen = b.selected.size;
    const syncing = b.selectionPending > 0
      && b.selectionActiveBatch === txt(b.current && b.current.id);
    $('batch-count-label').textContent = `清单 ${chosen} / 候选 ${b.candidates.length}`;
    // 锁定条在候选区底部，标题只说数量；完整提示跟在数量后面，窄屏可换行。
    $('batch-lock-count').textContent = chosen ? `已加入清单 ${chosen} 条` : '清单还是空的';
    $('batch-lock-btn').disabled = !chosen || b.busy || syncing;
    $('batch-lock-hint').textContent = chosen
      ? (syncing ? '正在把清单同步到服务端…' : '筛选只影响候选展示，不会移出已加入的清单条目；锁定后清单不可更改。')
      : '在候选卡片点 + 加入生产清单。';
    renderPickedTray();
  }
  function renderCandChips() {
    const root = $('batch-cand-chips');
    root.replaceChildren();
    const counts = new Map();
    for (const item of b.candidates) for (const tag of item.tags) counts.set(tag, (counts.get(tag) || 0) + 1);
    const tags = [...counts.entries()].sort((left, right) => right[1] - left[1]).slice(0, 24);
    if (!tags.length) return;
    root.append(el('span', 'batch-chips-label', '按标签快速定位（同类任一、跨类全部）：'));
    for (const [tag, count] of tags) {
      const chip = el('button', `batch-chip${b.candTagFilter.has(tag) ? ' is-on' : ''}`, `${tag} ${count}`);
      chip.type = 'button';
      chip.setAttribute('aria-pressed', b.candTagFilter.has(tag) ? 'true' : 'false');
      chip.addEventListener('click', () => {
        if (b.candTagFilter.has(tag)) b.candTagFilter.delete(tag);
        else b.candTagFilter.add(tag);
        b.candPage = 1;   // 筛选条件变了，回第 1 页
        renderCandChips();
        renderCandidates();
      });
      root.append(chip);
    }
  }

  async function lockBatch() {
    const batch = b.current;
    if (!batch || !batch.id || b.busy) return;
    // 清单写服务端是串行的：等最后一次 add/remove 落盘，避免锁到旧快照。
    await b.selectionQueue;
    const ids = [...b.selected];
    if (!ids.length) { toast('清单还是空的，先在候选卡片点 + 加入。'); return; }
    // 同款号防重（软拦截）：清单里有该款号已用过的模板，弹确认让使用者自己定夺。
    const reused = ids.filter((id) => b.styleUsed[id]);
    if (reused.length && !confirm(`当前款号有 ${reused.length} 条清单条目在之前的批次里用过。\n\n确定要重复使用吗？（历史记录只为防重提醒，不影响归档）`)) return;
    if (!confirm(`锁定清单中的 ${ids.length} 条为待生产清单？\n\n锁定后不能再增删条目，也不能换定妆图；要改只能新建批次。`)) return;
    const btn = $('batch-lock-btn');
    b.busy = true; btn.disabled = true; btn.textContent = '正在锁定…';
    $('batch-lock-error').classList.add('hidden');
    try {
      await api(`/api/batches/${encodeURIComponent(batch.id)}/lock`, {
        method: 'POST',
        // 不传 template_ids：服务端按草稿里的生产清单锁定；显式传仍兼容旧调用。
        body: JSON.stringify({
          tag_filters: b.tagFilters, tag_excludes: b.tagExcludes, confirmed: true,
        }),
      });
      b.selected = new Set();
      b.selectionNames = new Map();
      b.pickedSig = '';
      toast(`已锁定 ${ids.length} 条清单，可以开始分批生产。`);
      await refreshBatch(false);
    } catch (err) {
      toast(err.message);
      const node = $('batch-lock-error');
      node.textContent = err.message;
      node.classList.remove('hidden');
    } finally {
      b.busy = false;
      btn.textContent = '锁定清单';
      renderBatch();
    }
  }

  /* ---------- 步骤 C / D：锁定摘要、分批生产 ---------- */
  // 摘要收成一条横条：左边定妆图缩略（48px），右边一排 chip。
  // 原来 8 个格子铺满整行、被定妆图撑到 200px 高，是这页最占地方的一块。
  /* ---------- 锁定后追加/删除细节图 ----------
     主图（槽位 1）不可换；删除细节图后面的会左移，所以界面上的「图N」始终
     等于传给模型的 imageUrls[N-1]，用户写提示词时不用心算空槽。 */
  function renderSlotManage(batch) {
    const box = $('batch-slot-manage');
    if (!box) return;
    const editable = txt(batch.state) !== 'closed' && !b.busy && !b.slotBusy;
    box.classList.toggle('hidden', !b.current || b.mode !== 'view');
    const entries = batchSlotEntries(batch);
    // hideEmpty：这页只复盘「已经绑定了哪些图」，空槽不占位；要加图点右上「追加细节图」。
    Slots.renderSlots($('batch-slot-grid'), entries, {
      compact: true, hideEmpty: true, readonly: !editable,
      onRemove: editable ? (index) => removeDetailImage(index) : null,
    });
    $('batch-slot-hint').textContent = entries.length
      ? `已绑定 ${entries.length} / ${Slots.maxSlots} 张（只显示已上传的图） · 定妆图可在「分批生产」里更换，追加只影响之后的生产`
      : '还没有绑定图片。';
    $('batch-slot-add').disabled = !editable || entries.length >= Slots.maxSlots;
    const error = $('batch-slot-error');
    error.textContent = b.slotError;
    error.classList.toggle('hidden', !b.slotError);
  }

  async function addDetailImages(files) {
    if (b.slotBusy || !b.current || !b.current.id) return;
    const slots = [];
    const result = Slots.appendFiles(slots, files, { replaceIndex: 0 });
    if (result.errors.length) { b.slotError = result.errors.join(' '); renderSlotManage(b.current); return; }
    if (!slots.length) return;
    b.slotBusy = true; b.busy = true; b.slotError = '';     // 暂停 4 秒轮询，避免上传中被重渲染
    renderSlotManage(b.current);
    const btn = $('batch-slot-add');
    try {
      const upload = await Slots.uploadImages(slots, { concurrency: 3,
        onProgress: (info) => { btn.textContent = `上传 ${info.done}/${info.total}…`; } });
      if (!upload.ok) throw new Error(`第 ${upload.failures[0].index} 张图片上传失败：${upload.failures[0].message}`);
      const data = await api(`/api/batches/${encodeURIComponent(txt(b.current.id))}/images`, {
        method: 'POST',
        body: JSON.stringify({ op: 'add', upload_ids: upload.uploadIds }),
      });
      b.current = data.batch;
      toast(`已追加 ${upload.uploadIds.length} 张，共 ${(data.batch.image_urls || []).length} 张。`);
    } catch (err) {
      b.slotError = err.message;
      toast(err.message);
    } finally {
      Slots.resetSlots(slots);
      b.slotBusy = false; b.busy = false;
      btn.textContent = '追加细节图';
      await loadBatchDetail(true);
    }
  }

  async function removeDetailImage(index) {
    if (b.slotBusy || !b.current || !b.current.id) return;
    if (!confirm(`删除第 ${index} 张细节图？\n\n后面的图片序号会前移，请核对提示词里的「图N」指代。\n只影响之后的生产，已生成的视频不变。`)) return;
    b.slotBusy = true; b.busy = true; b.slotError = '';
    try {
      const data = await api(`/api/batches/${encodeURIComponent(txt(b.current.id))}/images`, {
        method: 'POST', body: JSON.stringify({ op: 'remove', index }),
      });
      b.current = data.batch;
      toast('已删除，后面的图片序号已前移。');
    } catch (err) {
      b.slotError = err.message;
      toast(err.message);
    } finally {
      b.slotBusy = false; b.busy = false;
      await loadBatchDetail(true);
    }
  }

  function renderSummary(batch) {
    const root = $('batch-summary');
    root.replaceChildren();
    const total = num(batch.total_items, b.items.length);
    const done = num(batch.done);
    const failed = num(batch.failed);
    const durationValue = batch.duration === null || batch.duration === undefined
      ? BATCH_DURATION_PARAM : num(batch.duration, BATCH_DURATION_PARAM);
    // 新批次可能是「自适应」；老批次没有 duration_mode，仍按 duration 文案（-1 = 跟随素材）。
    const durationText = DURATION_MODE_TEXT[DURATION_MODE_OF(batch)]
      || (durationValue > 0 ? `输出 ${durationValue} 秒` : '跟随素材时长');
    const prompt = txt(batch.prompt);
    // 标签快照：包含条件与原格式一致；有排除条件时追加「排除 …」，
    // 老批次没有 tag_excludes 字段（undefined），不会多出一段。
    const tagText = (raw) => {
      if (!raw || typeof raw !== 'object') return '';
      return Object.entries(raw)
        .filter(([, values]) => (Array.isArray(values) ? values.length : Boolean(values)))
        .map(([category, values]) => `${category}: ${Array.isArray(values) ? values.join('/') : txt(values)}`)
        .join('；');
    };
    const includeText = tagText(batch.tag_filters);
    const excludeText = tagText(batch.tag_excludes);
    const filterText = [includeText ? `包含 ${includeText}` : '',
                        excludeText ? `排除 ${excludeText}` : ''].filter(Boolean).join(' · ');
    const rows = [
      ['批次号', txt(batch.batch_no) || '—'],
      ['状态', BATCH_STATE_TEXT[txt(batch.state)] || txt(batch.state) || '—'],
      // 固定档恒为 duration=7；「自适应」由 duration_mode 表达；-1 只可能来自接口直建的老批次。
      ['画质 / 时长', `${txt(batch.resolution) || '—'} · ${durationText}${batch.audio ? ' · 带声音' : ''}`],
      ['视频模型', App.videoModelLabel(batch.model) || '服务端默认'],
      ['清单', `${total} 条`],
      ['进度', `已结束 ${done + failed} / ${total}（成功 ${done} · 失败 ${failed}）`],
      ['锁定时间', fmtTime(batch.locked_at)],
      ['标签快照', filterText || '锁定前未选标签'],
    ];

    const bar = el('div', 'batch-sum-bar');
    // 图片缩略条：1 定妆 + N 细节，顺序即「图N」；点开看原图
    const urls = Array.isArray(batch.image_urls) && batch.image_urls.length
      ? batch.image_urls : (txt(batch.image_url) ? [txt(batch.image_url)] : []);
    const names = Array.isArray(batch.image_names) ? batch.image_names : [];
    if (urls.length) {
      const strip = el('div', 'batch-sum-slots');
      urls.forEach((url, index) => {
        const link = el('a', 'batch-sum-slot');
        link.href = url;
        link.target = '_blank';
        link.rel = 'noopener';
        link.title = `查看图${index + 1}：${names[index] || txt(batch.image_name) || '—'}`;
        const img = el('img');
        img.src = url;
        img.alt = `图${index + 1}`;
        img.loading = 'lazy';
        const badge = el('span', `slot-badge${index === 0 ? ' is-primary' : ''}`,
          index === 0 ? '定妆' : `图${index + 1}`);
        link.append(img, badge);
        strip.append(link);
      });
      bar.append(strip);
    }

    const chips = el('div', 'batch-sum-chips');
    for (const [label, value] of rows) {
      const chip = el('span', 'batch-sum-chip');
      chip.append(el('small', null, label), el('b', null, value));
      chips.append(chip);
    }
    if (urls.length) {
      const chip = el('span', 'batch-sum-chip');
      chip.append(el('small', null, '图片'),
        el('b', null, `${urls.length} 张 · ${names[0] || txt(batch.image_name) || '—'}`));
      chips.append(chip);
    }
    bar.append(chips);
    root.append(bar);

    // 提示词在这里只读：编辑入口在步骤 4「分批生产」里（生产时就地改，正在跑也能改，
    // 保存后下一轮生效）。这里保留全文方便核对，默认折叠两行。
    root.append(buildPromptBlock(batch, prompt, { editable: false }));
    root.append(el('p', 'muted batch-summary-hint',
      '清单已锁定：条目不可增删；定妆图可在下方「分批生产」里更换（只影响之后的生产并留记录），提示词也在那里改。'));
  }

  function buildPromptBlock(batch, prompt, opts) {
    const options = opts || {};
    const block = el('div', 'batch-prompt-block');
    const head = el('div', 'batch-prompt-head');
    head.append(el('small', null, `提示词 · ${prompt.length} 字`));
    // 批次关闭后整批不再变化；运行中允许改，因为改的是「下一轮」用的提示词
    const editable = options.editable !== false && txt(batch.state) !== 'closed';
    const running = !!txt(batch.active_job_id);
    if (b.promptEditing && editable) {
      const body = el('textarea', 'batch-prompt-edit');
      body.rows = 2;
      body.maxLength = 4000;
      body.spellcheck = false;
      body.value = b.promptDraft;
      body.setAttribute('aria-label', '编辑批次提示词');
      // 高度跟内容走：点「修改提示词」进来时和点「展开」看到的全文一样高，
      // 而不是固定 6 行的框（短提示词空一大块、长提示词又得滚动看）。
      // 上限 70vh，超长的提示词在框内滚动，不把页面顶下去。
      body.style.resize = 'none';
      const growEdit = () => {
        const cap = Math.max(220, Math.round(window.innerHeight * 0.7));
        body.style.height = 'auto';
        const needed = body.scrollHeight + 2;
        body.style.height = `${Math.min(needed, cap)}px`;
        body.style.overflowY = needed > cap ? 'auto' : 'hidden';
      };
      const count = el('span', 'muted batch-prompt-count', `${body.value.length} / 4000`);
      body.addEventListener('input', () => {
        b.promptDraft = body.value;   // 4 秒轮询会重渲染，草稿必须实时落回状态，否则输入被冲掉
        count.textContent = `${body.value.length} / 4000`;
        growEdit();
      });
      const actions = el('div', 'batch-prompt-actions');
      const save = el('button', 'primary btn-sm', '保存提示词');
      save.type = 'button';
      const cancel = el('button', 'quiet btn-sm', '取消');
      cancel.type = 'button';
      cancel.addEventListener('click', () => {
        b.promptEditing = false;
        b.promptDraft = '';
        renderSummary(batch);
        renderProduce(batch);
      });
      save.addEventListener('click', async () => {
        const next = body.value.trim();
        if (!next) { toast('提示词不能为空。'); return; }
        if (next.length > 4000) { toast('提示词最多 4000 个字符。'); return; }
        save.disabled = true; cancel.disabled = true;
        try {
          await api(`/api/batches/${encodeURIComponent(txt(batch.id))}/prompt`, {
            method: 'POST',
            body: JSON.stringify({ prompt: next }),
          });
          b.promptEditing = false;
          b.promptDraft = '';
          toast(running
            ? '已保存：本轮已提交不受影响，下一轮生产用新提示词。'
            : '提示词已更新，之后的分批生产会用新提示词。');
          await loadBatchDetail(true);          // 拉回最新 batch.prompt 并重渲染
        } catch (err) {
          save.disabled = false; cancel.disabled = false;
          toast(err.message || '保存失败，请稍后重试');
        }
      });
      actions.append(save, cancel, count);
      block.append(head, body, actions);
      // 等元素真正挂进页面后再量 scrollHeight，否则量出来是 0
      requestAnimationFrame(growEdit);
    } else {
      const tools = el('div', 'batch-prompt-tools');
      // 折叠/展开：默认只露两行，长提示词不再把页面顶下去
      const toggle = el('button', 'quiet btn-sm batch-prompt-toggle', b.promptOpen ? '收起' : '展开');
      toggle.type = 'button';
      toggle.setAttribute('aria-expanded', b.promptOpen ? 'true' : 'false');
      toggle.title = b.promptOpen ? '收起提示词' : '展开看完整提示词';
      toggle.addEventListener('click', () => {
        b.promptOpen = !b.promptOpen;
        renderSummary(batch);
        renderProduce(batch);
      });
      if (editable) {
        const edit = el('button', 'quiet btn-sm batch-prompt-edit-btn', '修改提示词');
        edit.type = 'button';
        edit.title = running
          ? '本轮已提交，改完从下一轮生效'
          : '改完只影响之后的分批生产';
        edit.addEventListener('click', () => {
          b.promptDraft = txt(batch.prompt);
          b.promptEditing = true;
          renderSummary(batch);
          renderProduce(batch);
          // 聚焦本块的编辑框（页面上下各有一个提示词块，别抢到另一个上去），光标落末尾
          const body = block.querySelector('.batch-prompt-edit');
          if (body) { body.focus(); body.setSelectionRange(body.value.length, body.value.length); }
        });
        tools.append(toggle, edit);
      } else {
        tools.append(toggle);
      }
      head.append(tools);
      const text = el('p', 'batch-prompt-text' + (b.promptOpen ? '' : ' is-clamped'), prompt || '—');
      block.append(head, text);
      if (editable && running) {
        block.append(el('p', 'muted batch-prompt-note',
          '当前这一轮已经提交，这里改的是下一轮的提示词；本轮已生成的视频不受影响。'));
      }
    }
    return block;
  }

  function renderProduce(batch) {
    if (!batch) return;
    const total = num(batch.total_items, b.items.length);
    const done = num(batch.done);
    const failed = num(batch.failed);
    const pending = Math.max(0, num(batch.pending, total - done - failed));
    const activeId = txt(batch.active_job_id);
    const closed = txt(batch.state) === 'closed';

    // 提示词：分批生产阶段就地可改，正在跑也允许（保存后下一轮生效）。
    // 编辑中不重建 DOM —— 否则 4 秒轮询会把光标和输入冲掉。
    const promptBox = $('batch-produce-prompt');
    if (promptBox && !(b.promptEditing && promptBox.dataset.editing === '1')) {
      promptBox.dataset.editing = b.promptEditing ? '1' : '0';
      promptBox.replaceChildren(buildPromptBlock(batch, txt(batch.prompt), { editable: true }));
    }

    // 定妆图：分批生产阶段可换；换图只影响之后的生产，记录写进批次 image_changes。
    renderProduceImages(batch);

    const counters = $('batch-counters');
    counters.replaceChildren();
    for (const [value, label] of [[pending, '待生产'], [done, '已生产'], [failed, '失败']]) {
      const box = el('div', 'stat');
      box.append(el('b', null, String(value)), el('small', null, label));
      counters.append(box);
    }

    const finished = done + failed;
    $('batch-progress-fill').style.width = `${total ? Math.min(100, (finished / total) * 100) : 0}%`;
    const job = b.activeJob;
    let progressText = total ? `已完成 ${finished} / 总数 ${total} · 剩余待生产 ${pending}` : '清单为空';
    if (activeId) {
      const jobDone = num(job && job.done);
      const jobTotal = num(job && job.total);
      progressText += jobTotal ? ` · 当前批次 ${jobDone}/${jobTotal}` : ' · 当前批次正在排队';
    } else if (pending === 0 && total) {
      progressText += ' · 全部跑完了';
    }
    $('batch-progress-text').textContent = progressText;

    const actions = $('batch-produce-actions');
    actions.replaceChildren();
    const plan = produceCounts(batch);
    // 服务端给了档位就按它的渲染（配置可能把单次上限调到小于 100），否则用本地三档。
    const limits = serviceLimits();
    const counts = plan.source === 'server' && plan.counts.length ? plan.counts : limits.choices;
    // 按钮按"实际会提交多少条"来显示：档位大于剩余待生产时截断为剩余数。
    // 例如选了 54 条：显示 生产 20 / 生产 50 / 生产剩余 54；
    // 点完 20 再剩 34：显示 生产 20 / 生产 34（50 和 100 截断后都是 34，只留一个按钮）。
    // 这样按钮永远不会虚报数量，也不会出现几个一模一样的按钮。
    const seen = new Set();
    for (const tier of counts) {
      const count = Math.min(tier, pending);
      if (count <= 0) continue;
      if (seen.has(count)) continue;
      seen.add(count);
      const clamped = count < tier;
      const btn = el('button', 'primary batch-produce-btn');
      btn.type = 'button';
      btn.textContent = clamped ? `生产剩余 ${count} 条` : `生产 ${count} 条`;
      btn.disabled = b.busy || !!activeId || closed || pending === 0;
      btn.title = activeId ? '当前批次还有任务在跑，跑完再点下一批'
        : closed ? '批次已关闭'
        : clamped ? `清单只剩 ${pending} 条，本次会把剩余的全部提交`
        : '点下去会立刻提交，不可撤回';
      btn.addEventListener('click', () => produce(count, batch));
      actions.append(btn);
    }
    renderProduceCustom(pending, activeId, closed);

    // 失败条目给一个重试入口（接口 #9），否则 failed 条目在页面上就是死路。
    const retryBox = $('batch-retry');
    retryBox.replaceChildren();
    // 超时 / 下载失败条目（P0）：先按原 taskId 复查一次云端，出片就补下载，**不要直接重试**——
    // 直接重试会重新提交，而上一次云端大概率已经出片并计费了。
    const timeoutJobs = Array.isArray(batch.timeout_jobs) ? batch.timeout_jobs : [];
    const dlFailed = Number(batch.download_failed_items) || 0;
    if (timeoutJobs.length) {
      const recheck = el('button', 'primary', `复查补下载（${timeoutJobs.length} 个任务）`);
      recheck.type = 'button';
      recheck.disabled = b.busy;
      recheck.title = '按原 taskId 查询云端：已出片/已计费的直接补下载，不重新提交、不二次计费';
      recheck.addEventListener('click', () => recheckBatch(batch));
      retryBox.append(recheck, el('span', 'muted',
        `有 ${timeoutJobs.length} 个任务含等待超时/下载失败的条目；先复查，确认云端真失败再重试。`));
      retryBox.classList.remove('hidden');
    }
    if (failed > 0) {
      const retryCount = Math.min(failed, 100);
      const retry = el('button', 'quiet', `重试失败的 ${retryCount} 条`);
      retry.type = 'button';
      retry.disabled = b.busy || !!activeId || closed;
      retry.title = activeId ? '当前批次还有任务在跑'
        : timeoutJobs.length ? '其中含等待超时/下载失败的条目：建议先点「复查补下载」，直接重试会二次计费'
        : '只重跑失败条目，不改清单';
      retry.addEventListener('click', () => retryFailed(batch, retryCount));
      retryBox.append(retry, el('span', 'muted',
        dlFailed ? `只重跑失败条目；其中 ${dlFailed} 条是「云端已出片、只是下载失败」，会被跳过，请用「复查补下载」补回来。`
          : '只重跑失败条目，已完成的不会重复提交。'));
      retryBox.classList.remove('hidden');
    }
    if (!retryBox.childNodes.length) retryBox.classList.add('hidden');
    renderRerunBar();
  }

  /* ---------- 分批生产页：更换定妆图 ----------
     为什么允许：跑了几轮才发现定妆图选错/要换角度时，整批重开成本太高。
     每轮生产在 _start_run 里已把 images 快照进 job，所以换图不会改到已生成的视频；
     每次更换写进 batch.image_changes，历史页与任务详情都能追溯「谁在第几轮前换的」。 */
  function renderProduceImages(batch) {
    const box = $('batch-produce-images');
    if (!box) return;
    box.classList.toggle('hidden', !batch || b.mode !== 'view');
    if (!batch || b.mode !== 'view') return;
    const closed = txt(batch.state) === 'closed';
    const running = !!txt(batch.active_job_id);
    const urls = Array.isArray(batch.image_urls) && batch.image_urls.length
      ? batch.image_urls : (txt(batch.image_url) ? [txt(batch.image_url)] : []);
    const names = Array.isArray(batch.image_names) ? batch.image_names : [];
    const changes = Array.isArray(batch.image_changes) ? batch.image_changes : [];
    box.replaceChildren();
    const head = el('div', 'batch-produce-images-head');
    head.append(el('b', null, '定妆图'));
    head.append(el('span', 'muted', running
      ? '当前这一轮已提交，换图从下一轮生效；已生成的视频不受影响。'
      : '分批生产阶段可以更换；只影响之后的生产，每次更换都会记入历史。'));
    if (!closed) {
      const file = el('input', 'slot-file-input');
      file.type = 'file';
      file.accept = 'image/*,.jpg,.jpeg,.png,.webp,.bmp';
      const btn = el('button', 'quiet btn-sm', b.imageBusy ? '上传中…' : '更换定妆图');
      btn.type = 'button';
      btn.disabled = b.imageBusy || b.busy;
      btn.title = running ? '当前这一轮已提交，换图从下一轮生效' : '只影响之后的生产，已生成的视频不变';
      btn.addEventListener('click', () => file.click());
      file.addEventListener('change', () => replacePrimaryImage(file.files));
      head.append(file, btn);
    } else {
      head.append(el('span', 'muted', '批次已关闭，定妆图不可再换。'));
    }
    box.append(head);
    const strip = el('div', 'batch-produce-image-strip');
    if (urls.length) {
      const link = el('a', 'batch-produce-image');
      link.href = urls[0]; link.target = '_blank'; link.rel = 'noopener';
      const img = el('img'); img.src = urls[0]; img.alt = names[0] || '定妆图'; img.loading = 'lazy';
      link.append(img, el('span', 'slot-badge is-primary', '定妆'));
      strip.append(link);
    } else {
      strip.append(el('span', 'muted', '还没有定妆图'));
    }
    if (changes.length) {
      const log = el('details', 'batch-image-changes');
      log.append(el('summary', null, `定妆图更换记录（${changes.length} 次）`));
      const list = el('ul');
      changes.slice().reverse().forEach(change => {
        const when = change.at ? new Date(num(change.at) * 1000).toLocaleString() : '';
        list.append(el('li', null, `${when} · ${txt(change.by) || '—'} 更换（此前已生产 ${num(change.runs_before)} 轮）`));
      });
      log.append(list);
      strip.append(log);
    }
    if (b.imageError) strip.append(el('p', 'error', b.imageError));
    box.append(strip);
  }

  async function replacePrimaryImage(files) {
    if (b.imageBusy || b.busy || !files || !files.length || !b.current || !b.current.id) return;
    // 这里只是借 Slots 做本地「选图 + 上传」，slots 初始为空；
    // replaceIndex=1 会要求已有槽位，必然报「要替换的槽位不存在」。
    // 先按追加收进临时槽位，上传完再走后端 op=replace 替换槽位 1。
    const slots = [];
    const result = Slots.appendFiles(slots, files);
    if (result.errors.length) { b.imageError = result.errors.join(' '); renderProduceImages(b.current); return; }
    if (!slots.length) return;
    b.imageBusy = true; b.busy = true; b.imageError = '';
    renderProduceImages(b.current);
    try {
      const upload = await Slots.uploadImages(slots, { concurrency: 1 });
      if (!upload.ok) throw new Error(`定妆图上传失败：${upload.failures[0].message}`);
      const data = await api(`/api/batches/${encodeURIComponent(txt(b.current.id))}/images`, {
        method: 'POST',
        body: JSON.stringify({ op: 'replace', upload_id: upload.uploadIds[0] }),
      });
      b.current = data.batch;
      toast(data.changed ? '定妆图已更换，只影响之后的生产，记录已保存。' : '与当前定妆图相同，未做修改。');
    } catch (err) {
      b.imageError = err.message;
      toast(err.message);
    } finally {
      Slots.resetSlots(slots);
      b.imageBusy = false; b.busy = false;
      await loadBatchDetail(true);
    }
  }

  /* ---------- 自定条数（档位之外的可变粒度：7、13、33 都行） ----------
     渲染只改 min/max/disabled 与提示文案，**不重写输入框的值**：
     这里每 4 秒被轮询重渲染一次，用户正敲「12」时被硬改成 5 是最难受的体验。
     越界纠正放到提交那一刻（produceCustom 里），用户能看懂为什么被改。 */
  function renderProduceCustom(pending, activeId, closed) {
    const input = $('batch-produce-count');
    const btn = $('batch-produce-apply');
    const hint = $('batch-produce-hint');
    if (!input || !btn) return;
    const limits = serviceLimits();
    const range = produceRange(b.current);
    const disabled = b.busy || !!activeId || closed || pending === 0;
    input.min = String(range.min);
    input.max = String(Math.max(range.min, range.cap));
    input.title = range.cap >= limits.produceMin
      ? `可填 ${limits.produceMin}–${range.cap} 之间的任意整数（7、13、33 都行）`
      : `清单只剩 ${range.cap} 条，可一次提交`;
    input.disabled = disabled;
    btn.disabled = disabled;
    if (hint) {
      hint.textContent = pending === 0 ? '清单已跑完'
        : range.cap < limits.produceMin ? `只剩 ${range.cap} 条`
          : `${limits.produceMin}–${range.cap} 任意整数`;
    }
  }

  function produceCustom() {
    const batch = b.current;
    if (b.busy || !batch || !batch.id) return;
    const input = $('batch-produce-count');
    const typed = Math.trunc(num(input && input.value, 0));
    if (!typed) {
      toast('先在「自定」里填要生产的条数。');
      if (input) input.focus();
      return;
    }
    const range = produceRange(batch);
    if (range.pending === 0) { toast('清单里已经没有待生产的条目了。'); return; }
    if (typed < range.min) {
      toast(range.min > 1
        ? `本次最少生产 ${range.min} 条；清单只剩 ${range.pending} 条时可一次提交全部剩余。`
        : `清单只剩 ${range.cap} 条，最多只能提交这么多。`);
      return;
    }
    const count = Math.min(typed, range.cap);
    if (input) input.value = String(count);   // 纠正后的值回显，避免以为提交了 typed 条
    if (count < typed) toast(`清单只剩 ${count} 条，本次按 ${count} 条提交。`);
    produce(count, batch);
  }

  async function retryFailed(batch, count) {
    if (b.busy || !batch || !batch.id) return;
    const timeoutJobs = Array.isArray(batch.timeout_jobs) ? batch.timeout_jobs : [];
    const dlFailed = Number(batch.download_failed_items) || 0;
    const warn = timeoutJobs.length
      ? `\n\n注意：这批里还有等待超时/下载失败的条目（${timeoutJobs.length} 个任务）。\n超时/下载失败的含义是「云端很可能已经出片并计费，只是本机没拿到」——\n直接重试会让同一条模板二次提交、二次计费。\n建议先点「复查补下载」。`
      : '';
    const skipNote = dlFailed ? `\n\n其中 ${dlFailed} 条是「云端已出片、只是下载失败」，本次会跳过。` : '';
    if (!confirm(`重试失败的 ${count} 条？${warn}${skipNote}\n\n提交后不能撤回。`)) return;
    b.busy = true;
    renderProduce(batch);
    try {
      const data = await api(`/api/batches/${encodeURIComponent(batch.id)}/retry-failed`, {
        method: 'POST',
        body: JSON.stringify({ count }),
      });
      const skippedDl = Number(data.skipped_download_failed) || 0;
      toast(skippedDl
        ? `已重新排入 ${num(data.taken, count)} 条；${skippedDl} 条「云端已出片、只是下载失败」已跳过（请点「复查补下载」）。`
        : `已重新排入 ${num(data.taken, count)} 条失败条目。`);
      b.busy = false;
      await refreshBatch(false);
    } catch (err) {
      b.busy = false;
      toast(err.message);
      const node = $('batch-produce-error');
      node.textContent = err.message;
      node.classList.remove('hidden');
      renderProduce(batch);
    }
  }

  /* 复查超时条目（P0）：只查询、不重新提交。
     一个批次可能对应多个 job（多轮生产），服务端逐个 job 起后台线程去问云端，
     所以这里不能等结果——先把「复查中」的轮询窗口打开，出片补下载后批次条目会
     由服务端 _heal_items 自动从「失败」变成「已完成」。 */
  async function recheckBatch(batch) {
    if (b.busy || !batch || !batch.id) return;
    if (!confirm('把这一批里等待超时 / 下载失败的条目按原 taskId 问一次云端？\n\n只查询、不重新提交：云端已出片（已计费）的会直接补下载；\n云端确实失败的才转成「失败」，那时再重试不会二次计费。')) return;
    b.busy = true;
    renderProduce(batch);
    try {
      const data = await api(`/api/batches/${encodeURIComponent(batch.id)}/recheck`, {
        method: 'POST',
        body: '{}',
      });
      const started = Array.isArray(data.jobs) ? data.jobs.length : 0;
      const skipped = Array.isArray(data.skipped) ? data.skipped.length : 0;
      toast(started
        ? `已开始复查 ${started} 个任务的超时/下载失败条目${skipped ? `（${skipped} 个已在复查中，跳过）` : ''}，稍后刷新看结果。`
        : '没有可复查的超时/下载失败条目。');
      b.busy = false;
      // 复查是后台线程：3 分钟内保持轮询，等补下载把条目翻成已完成。
      b.recheckPoll = Date.now() + 180000;
      startPoll();
      await refreshBatch(false);
    } catch (err) {
      b.busy = false;
      renderProduce(batch);
      toast(err.message);
    }
  }

  async function produce(count, batch) {
    if (b.busy || !batch || !batch.id) return;
    if (!confirm(`将立刻提交 ${count} 条生产任务。\n\n提交后不能撤回。是否继续？`)) return;
    b.busy = true;
    renderProduce(batch);
    $('batch-produce-error').classList.add('hidden');
    try {
      const data = await api(`/api/batches/${encodeURIComponent(batch.id)}/produce`, {
        method: 'POST',
        body: JSON.stringify({ count }),
      });
      const taken = num(data.taken, count);
      const blocked = Array.isArray(data.blocked) ? data.blocked.length : 0;
      const message = [taken < count ? `本批只剩 ${taken} 条，已全部提交。` : `已提交 ${taken} 条，正在生产。`];
      if (blocked) message.push(`${blocked} 条模板已不可用，已标为失败`);
      toast(message.join(' '));
      b.busy = false;
      await refreshBatch(false);
    } catch (err) {
      b.busy = false;
      toast(err.message);
      const node = $('batch-produce-error');
      node.textContent = err.message;
      node.classList.remove('hidden');
      renderProduce(batch);
    }
  }

  /* ---------- 批次内快捷重跑：勾选条目 → 直接重跑所选模板 ----------
     和「重试失败的 N 条」的区别：这里不看条目状态，用户勾了哪条就重跑哪条，
     所以「已完成」的条目也能再跑一次（模型出的片不满意时最常用）。
     代价同样是二次计费，所以提交前必须确认；传给服务端的是模板号，
     不是 job_id —— 服务端按模板号重新解析条目，前端拿过期条目也不会提交错东西。 */
  function rerunPickable(item) {
    return !!txt(item.template_id) && txt(item.state) !== 'producing' && !item.download_failed;
  }

  function renderRerunBar() {
    const bar = $('batch-rerun-bar');
    if (!bar) return;
    const batch = b.current;
    const items = Array.isArray(b.items) ? b.items : [];
    // 已不在清单里的勾选顺手丢掉（服务端删过条目），免得提交时报「找不到模板」
    const alive = new Set(items.map((item) => txt(item.template_id)));
    for (const tid of Array.from(b.rerunSelected)) if (!alive.has(tid)) b.rerunSelected.delete(tid);
    const pickable = items.filter(rerunPickable);
    const count = pickable.filter((item) => b.rerunSelected.has(txt(item.template_id))).length;
    const locked = !!batch && b.mode === 'view' && txt(batch.state) === 'locked';
    const activeId = txt(batch && batch.active_job_id);
    const closed = txt(batch && batch.state) === 'closed';
    // 没有可重跑的条目时整条收起，不占清单上方的高度
    bar.classList.toggle('hidden', !locked || !pickable.length);

    const label = $('batch-rerun-count');
    if (label) label.textContent = count ? `已选 ${count} 条` : `未选（可重跑 ${pickable.length} 条）`;
    const apply = $('batch-rerun-apply');
    if (apply) {
      apply.textContent = count ? `重跑选中 ${count} 条` : '重跑选中';
      apply.disabled = b.busy || !!activeId || closed || count === 0;
      apply.title = activeId ? '本批次有任务在跑，等结束后再重跑'
        : closed ? '批次已关闭，不能再重跑'
        : count ? '按勾选的模板重新提交一次（会再次计费）'
        : '先在条目上勾选要重跑的模板';
    }
    const all = $('batch-rerun-all');
    if (all) {
      all.textContent = `全选可重跑（${pickable.length}）`;
      all.disabled = b.busy || !!activeId || closed || !pickable.length;
    }
    const clear = $('batch-rerun-clear');
    if (clear) clear.disabled = b.busy || count === 0;
    const hint = $('batch-rerun-hint');
    if (hint) {
      hint.textContent = activeId ? '本轮任务在跑，跑完再重跑'
        : '重跑＝按所选模板重新提交一次，会再次计费；已完成条目会变回生产中';
    }
  }

  function toggleRerunPick(tid, checked) {
    if (!tid) return;
    if (checked) b.rerunSelected.add(tid); else b.rerunSelected.delete(tid);
    // 只改这一张卡的高亮，不重建列表：避免把正在悬停的视频预览收掉
    for (const card of $('batch-item-list').querySelectorAll('.batch-item-card')) {
      if (txt(card.dataset.tid) === tid) { card.classList.toggle('is-picked', checked); break; }
    }
    renderRerunBar();
  }

  // 全选/清空：直接改勾选框状态（不重建整张卡，避免正在悬停的预览被收起）
  function syncPickBoxes() {
    const root = $('batch-item-list');
    if (!root) return;
    for (const card of root.querySelectorAll('.batch-item-card')) {
      const on = b.rerunSelected.has(txt(card.dataset.tid));
      const box = card.querySelector('.batch-item-pick input');
      if (box && !box.disabled) box.checked = on;
      card.classList.toggle('is-picked', on && !!box && !box.disabled);
    }
  }

  function rerunSelectAll(checked) {
    if (checked) {
      b.rerunSelected = new Set((b.items || []).filter(rerunPickable).map((item) => txt(item.template_id)));
    } else {
      b.rerunSelected.clear();
    }
    syncPickBoxes();
    renderRerunBar();
  }

  async function rerunSelected() {
    const batch = b.current;
    if (b.busy || !batch || !batch.id) return;
    const picked = (b.items || []).filter((item) => b.rerunSelected.has(txt(item.template_id)));
    if (!picked.length) { toast('先在条目上勾选要重跑的模板。'); return; }
    const ids = picked.map((item) => txt(item.template_id)).filter(Boolean);
    // 确认框把「二次计费」和「待生产的那部分只是正常生产」分开说清楚
    const again = picked.filter((item) => ['done', 'failed'].includes(txt(item.state))).length;
    const fresh = picked.length - again;
    const lines = [`重跑选中的 ${picked.length} 条模板？`];
    if (again) lines.push(`\n\n· 已完成 / 失败 ${again} 条：会重新生成，二次计费`);
    if (fresh) lines.push(`\n· 待生产 ${fresh} 条：按正常生产提交`);
    lines.push('\n\n提交后不能撤回。是否继续？');
    if (!confirm(lines.join(''))) return;
    b.busy = true;
    renderProduce(batch);
    renderRerunBar();
    $('batch-produce-error').classList.add('hidden');
    try {
      const data = await api(`/api/batches/${encodeURIComponent(batch.id)}/rerun`, {
        method: 'POST',
        body: JSON.stringify({ template_ids: ids }),
      });
      const taken = num(data.taken, ids.length);
      const blocked = Array.isArray(data.blocked) ? data.blocked.length : 0;
      const message = [taken < ids.length ? `本批只剩 ${taken} 条，已全部提交。` : `已提交 ${taken} 条重跑任务，正在生产。`];
      if (blocked) message.push(`${blocked} 条模板已不可用，已标为失败`);
      toast(message.join(' '));
      b.rerunSelected.clear();
      b.busy = false;
      await refreshBatch(false);
    } catch (err) {
      b.busy = false;
      toast(err.message);
      const node = $('batch-produce-error');
      node.textContent = err.message;
      node.classList.remove('hidden');
      renderProduce(batch);
      renderRerunBar();
    }
  }

  function renderItems() {
    const root = $('batch-item-list');
    renderRerunBar();   // 勾选条跟着条目一起刷（busy/active/closed 由 renderProduce 也会刷一次）
    // 轮询每 4 秒来一次：条目状态没变就不重建 DOM，避免用户正在看的列表被刷掉。
    const signature = `${b.itemFilter}|${b.itemLimit}|${b.items.length}|`
      + b.items.map((item) => `${txt(item.template_id)}:${txt(item.state)}:${txt(item.job_id)}:${txt(item.error) ? 1 : 0}:${txt(item.verify_warn) ? 1 : 0}`).join(',');
    if (signature === b.itemsSignature && root.childElementCount) return;
    b.itemsSignature = signature;
    root.replaceChildren();
    const filtered = b.itemFilter === 'all' ? b.items : b.items.filter((item) => txt(item.state) === b.itemFilter);
    if (!b.items.length) {
      root.append(el('div', 'empty', '清单还没有条目。'));
      $('batch-items-more').classList.add('hidden');
      closeItemPanel();
      return;
    }
    const slice = filtered.slice(0, b.itemLimit);
    if (!slice.length) {
      root.append(el('div', 'empty', '该状态下没有条目。'));
    } else {
      const fragment = document.createDocumentFragment();
      for (const item of slice) fragment.append(itemCard(item));
      root.append(fragment);
    }
    const more = $('batch-items-more');
    const rest = Math.max(0, filtered.length - slice.length);
    more.classList.toggle('hidden', rest === 0);
    more.textContent = `加载更多条目（还有 ${rest} 条）`;
    // 条目状态变了（比如生产中→已完成）：右侧预览栏跟着换片/换状态说明
    if (b.detailTid) renderItemPanel();
  }
  /** 这条条目已生产成片的预览地址；没有成片（待生产/生产中/下载失败）返回空串。 */
  function producedPreviewUrl(item, tid) {
    if (!tid || (txt(item.state) || 'pending') !== 'done' || item.download_failed) return '';
    const jobId = txt(item.job_id);
    if (!jobId) return '';
    return `/api/jobs/${encodeURIComponent(jobId)}/download/${encodeURIComponent(tid)}?play=1`;
  }

  /** 没得预览时，右侧预览栏里写清楚为什么，别只留一个空框。 */
  function itemStateWhy(item) {
    const state = txt(item.state) || 'pending';
    const err = txt(item.error);
    if (item.download_failed) return '成片已经在云端出好，只是上次下载失败：点「复查补下载」按原任务号补回来就行，别重跑（会二次计费）。';
    if (state === 'producing') return '这一条正在生产，出片后就能在这里播放。';
    if (state === 'failed') return err ? `这一条没出片：${err}` : '这一条没出片，可以在「重试失败的条目」里再跑一次。';
    if (state === 'done') return '成片还在往本机落，稍等几秒再点；如果一直这样，可能文件已被清理。';
    return '待生产：还没提交给模型，出片后才能在这里播放。';
  }

  /** 右侧预览栏当前展示的那条（按 template_id 找，轮询换掉 items 也不会丢）。 */
  function detailItem() {
    if (!b.detailTid) return null;
    return (b.items || []).find((it) => txt(it.template_id) === b.detailTid) || null;
  }

  function closeItemPanel() {
    b.detailTid = '';
    const video = $('batch-item-panel-video');
    if (video) {
      try { video.pause(); } catch (_) { /* 已释放 */ }
      video.removeAttribute('src');
      video.dataset.src = '';
      if (video.load) video.load();
    }
    const panel = $('batch-item-panel');
    if (panel) panel.classList.add('hidden');
    const wb = $('batch-workbench');
    if (wb) wb.classList.remove('has-panel');
    document.querySelectorAll('.batch-item-card.is-open').forEach((c) => c.classList.remove('is-open'));
  }

  function openItemPanel(item) {
    const tid = txt(item && item.template_id);
    if (!tid) return;
    b.detailTid = tid;
    renderItemPanel();
  }

  /** 右侧 9:16 预览栏：内容只跟 b.detailTid 走，条目消失就自动收起。 */
  function renderItemPanel() {
    const panel = $('batch-item-panel');
    const wb = $('batch-workbench');
    if (!panel || !wb) return;
    const item = detailItem();
    if (!item) { closeItemPanel(); return; }
    const tid = txt(item.template_id);
    const name = txt(item.name) || tid;
    const state = txt(item.state) || 'pending';
    const idx = (b.items || []).indexOf(item);
    const title = $('batch-item-panel-title');
    title.textContent = `${idx >= 0 ? `第 ${idx + 1} 条 · ` : ''}${tid}`;
    title.title = name;

    const video = $('batch-item-panel-video');
    const note = $('batch-item-panel-note');
    const url = producedPreviewUrl(item, tid);
    if (url) {
      note.classList.add('hidden');
      video.classList.remove('hidden');
      if (video.dataset.src !== url) {
        video.dataset.src = url;
        video.src = url;
        const promise = video.play();
        if (promise && typeof promise.catch === 'function') promise.catch(() => { /* 首次点开被拦就再点一次播放 */ });
      }
    } else {
      try { video.pause(); } catch (_) { /* 已释放 */ }
      video.removeAttribute('src');
      video.dataset.src = '';
      if (video.load) video.load();
      video.classList.add('hidden');
      note.textContent = itemStateWhy(item);
      note.classList.remove('hidden');
    }

    // 副标题：名称 · 状态 · 任务号 · 质量提示，把这条的来龙去脉一次说清
    const bits = [name, ITEM_STATE_TEXT[state] || state];
    const jobId = txt(item.job_id);
    if (jobId) bits.push(`任务 ${jobId}`);
    const warn = txt(item.verify_warn);
    if (warn) bits.push(`质量提示：${warn}`);
    if (item.download_failed) bits.push('云端已出片，待补下载');
    const sub = $('batch-item-panel-sub');
    sub.textContent = bits.join(' · ');
    sub.title = sub.textContent;

    // 操作：下载成片 + 任务详情（卡片上不再放按钮）
    const actions = $('batch-item-panel-actions');
    actions.replaceChildren();
    const downloadUrl = txt(item.download_url) || (state === 'done' && jobId && tid
      ? `/api/jobs/${encodeURIComponent(jobId)}/download/${encodeURIComponent(tid)}`
      : '');
    if (downloadUrl) {
      const link = el('a', 'link-btn btn-sm', '下载成片');
      link.href = downloadUrl;
      actions.append(link);
    }
    if (jobId) {
      const btn = el('button', 'quiet btn-sm', '任务详情');
      btn.type = 'button';
      btn.addEventListener('click', () => openJobDetail(jobId, tid));
      actions.append(btn);
    }
    if (!actions.childNodes.length) actions.append(el('span', 'muted', '暂无可操作项'));

    panel.classList.remove('hidden');
    wb.classList.add('has-panel');
    document.querySelectorAll('.batch-item-card').forEach((c) => c.classList.toggle('is-open', c.dataset.tid === tid));
  }

  function itemCard(item) {
    const state = txt(item.state) || 'pending';
    const tid = txt(item.template_id);
    const name = txt(item.name) || tid || '未命名场景';
    const card = el('article', 'batch-item-card');
    card.dataset.state = state;
    card.dataset.tid = tid;
    card.tabIndex = 0;
    card.classList.toggle('is-open', !!tid && tid === b.detailTid);
    const stateText = ITEM_STATE_TEXT[state] || state;
    card.title = `${name}${tid ? ` · ${tid}` : ''}｜${stateText}｜点一下在右侧预览这条的成片`;
    // 勾选框：批次内快捷重跑用。生产中、「云端已出片只是下载失败」的条目不能勾
    // （后者重跑会二次计费，只能走「复查补下载」）。
    const pickable = state !== 'producing' && !item.download_failed && !!tid;
    const picked = !!tid && b.rerunSelected.has(tid);
    card.classList.toggle('is-picked', picked);
    const pick = el('label', `batch-item-pick${pickable ? '' : ' is-off'}`);
    const pickBox = el('input');
    pickBox.type = 'checkbox';
    pickBox.checked = picked;
    pickBox.disabled = !pickable || b.busy;
    pickBox.setAttribute('aria-label', `选择重跑 ${name}`);
    pickBox.addEventListener('change', () => toggleRerunPick(tid, pickBox.checked));
    pick.title = pickable ? '勾选后点「重跑选中」重新生产这个模板'
      : state === 'producing' ? '这条正在生产，等本轮结束再重跑'
      : '这条是「云端已出片、只是下载失败」：请用「复查补下载」，重跑会二次计费';
    pick.append(pickBox);

    const media = el('div', 'batch-item-media');
    const previewUrl = producedPreviewUrl(item, tid);
    if (previewUrl) {
      // ▶ 只是「这条有成片」的视觉提示：卡片不再自动预览，点卡片才在右侧放大播
      const play = el('button', 'batch-item-play', '▶');
      play.type = 'button';
      play.tabIndex = -1;
      play.setAttribute('aria-hidden', 'true');
      play.title = '点卡片在右侧放大看';
      media.append(play);
    } else if (tid) {
      // 没有成片就不预览（模板视频不再当代替），只用一个短标签说明为什么没得看
      const why = state === 'producing' ? '生产中，出片后可预览'
        : state === 'failed' ? '这一条没出片'
        : item.download_failed ? '成片在云端，待补下载'
        : '待生产';
      media.append(el('span', 'batch-item-media-note', why));
    } else {
      media.append(el('span', 'batch-item-media-note', '无素材编号'));
    }

    // 卡面只留「模板号 + 状态点」：名称、错误、按钮都搬进右侧预览栏
    const foot = el('div', 'batch-item-foot');
    foot.append(el('b', null, tid || '—'));
    const dot = el('span', 'batch-item-dot');
    dot.title = item.download_failed ? `${stateText}（云端已出片，待补下载）` : stateText;
    foot.append(dot);

    card.append(media, foot, pick);
    card.addEventListener('click', (ev) => {
      if (ev.target.closest('.batch-item-pick')) return;  // 点勾选框不算点卡片
      openItemPanel(item);
    });
    card.addEventListener('keydown', (ev) => {
      if (ev.key !== 'Enter' && ev.key !== ' ') return;
      ev.preventDefault();
      openItemPanel(item);
    });
    return card;
  }

  /* ---------- 批次详情与轮询 ---------- */
  async function loadBatchDetail(silent = false) {
    const batch = b.current;
    if (!batch || !batch.id) return;
    try {
      const data = await api(`/api/batches/${encodeURIComponent(batch.id)}`);
      if (data.batch) {
        b.current = data.batch;
        // 草稿详情带 draft_selection：服务端才是清单真源，刷新页面/退出再进都能恢复。
        // 只有「当前批次自己的清单请求」还在飞时才先不覆盖；切到别的批次要立刻用它自己的清单。
        const pendingHere = b.selectionPending > 0
          && b.selectionActiveBatch === txt(b.current.id);
        if (!pendingHere && (txt(b.current.state) || 'draft') === 'draft') {
          applyServerSelection(b.current);
        }
      }
      b.items = Array.isArray(data.items) ? data.items : [];
      renderBatch();
      maybePoll();
    } catch (err) {
      if (/不存在|404|Not Found/i.test(err.message)) {
        b.current = null; b.items = []; b.mode = 'list';
        renderBatch();
        loadBatches();
        toast('这个批次已不存在，已回到批次列表。');
        return;
      }
      if (!silent) toast(err.message);
    }
  }
  async function refreshBatch(silent = true) {
    if (!b.current || !b.current.id) { loadBatches(); return; }
    await loadBatchDetail(silent);
    const activeId = txt(b.current && b.current.active_job_id);
    if (activeId) {
      try {
        const data = await api(`/api/jobs/${encodeURIComponent(activeId)}`);
        b.activeJob = data.job || null;
      } catch (_) { b.activeJob = null; }
    } else {
      b.activeJob = null;
    }
    if (b.current) renderProduce(b.current);
    // 复查窗口内继续轮询；批次里已经没有超时条目了就把窗口关掉，别一直空转。
    const timeoutJobs = Array.isArray(b.current && b.current.timeout_jobs) ? b.current.timeout_jobs : [];
    if (!timeoutJobs.length) b.recheckPoll = 0;
  }
  function maybePoll() {
    if (txt(b.current && b.current.active_job_id)) { startPoll(); return; }
    if (b.recheckPoll && Date.now() < b.recheckPoll) { startPoll(); return; }
    b.recheckPoll = 0;
    stopPoll();
  }
  function startPoll() {
    if (b.pollTimer) return;
    b.pollTimer = setInterval(() => {
      if (document.hidden) return;
      // 离开大批量页就停表，回来时 enter() 会重新起表。
      if (!$('batch-view').classList.contains('active-view')) { stopPoll(); return; }
      if (b.busy) return;
      refreshBatch(true);
    }, POLL_MS);
  }
  function stopPoll() {
    if (b.pollTimer) { clearInterval(b.pollTimer); b.pollTimer = null; }
  }

  /* ---------- 批次列表 ---------- */
  async function loadBatches(silent = false) {
    try {
      const data = await api(`/api/batches?scope=${scopeParam()}`);
      b.batches = Array.isArray(data.batches) ? data.batches : [];
      b.listLoaded = true;
      renderBatchList();
    } catch (err) {
      b.batches = [];
      b.listLoaded = true;
      renderBatchList(err.message);
      if (!silent) toast(err.message);
    }
  }
  function renderBatchList(error) {
    const root = $('batch-list');
    root.replaceChildren();
    if (error) {
      root.append(el('div', 'empty', `批次列表暂时不可用：${error}`));
      return;
    }
    if (!b.batches.length) {
      root.append(el('div', 'empty', b.listLoaded ? '还没有批次。点右上角「新建批次」开始。' : '正在加载批次…'));
      return;
    }
    const fragment = document.createDocumentFragment();
    for (const batch of b.batches) fragment.append(batchCard(batch));
    root.append(fragment);
  }
  function batchCard(batch) {
    const total = num(batch.total_items);
    const done = num(batch.done);
    const failed = num(batch.failed);
    const pending = num(batch.pending, Math.max(0, total - done - failed));
    const state = txt(batch.state) || 'draft';
    const running = !!txt(batch.active_job_id);
    const card = el('article', 'card batch-card');
    const main = el('div', 'batch-card-main');
    const title = el('div', 'batch-card-title');
    title.append(el('b', null, txt(batch.batch_no) || '未命名批次'));
    // 任务分类：批次列表一眼看出这批属于哪条业务线（老批次没有分类就不显示）。
    if (txt(batch.category)) title.append(el('span', 'chip batch-category', txt(batch.category)));
    title.append(el('span', `status ${running ? 'batch-producing' : `batch-${state}`}`, running ? '生产中' : (BATCH_STATE_TEXT[state] || state)));
    main.append(title);
    const meta = [fmtTime(batch.created_at), `已结束 ${done + failed} / ${total}`, `待生产 ${pending}`];
    if (state === 'draft' && num(batch.selection_count) > 0) meta.push(`草稿清单 ${num(batch.selection_count)} 条`);
    if (failed) meta.push(`失败 ${failed}`);
    if (App.state.user && App.state.user.role === 'admin' && txt(batch.owner)) meta.push(txt(batch.owner));
    main.append(el('div', 'job-meta', meta.join(' · ')));
    const progress = el('div', 'progress');
    const fill = document.createElement('span');
    fill.style.width = `${total ? Math.min(100, ((done + failed) / total) * 100) : 0}%`;
    progress.append(fill);
    main.append(progress);
    const side = el('div', 'batch-card-side');
    // 删除放在「继续筛选/打开」左边：次要动作靠左、主操作靠右，不抢视觉。
    const del = el('button', 'quiet batch-card-del', '删除');
    del.type = 'button';
    del.setAttribute('aria-label', `删除批次 ${txt(batch.batch_no) || txt(batch.id)}`);
    del.addEventListener('click', () => deleteBatch(batch, del));
    const open = el('button', 'quiet', state === 'draft' ? '继续筛选' : '打开');
    open.type = 'button';
    open.addEventListener('click', () => openBatch(txt(batch.id)));
    const actions = [del];
    // 批次列表也是「按批次下载」的入口：只有真的出过片才出现，试跑没有批次。
    if (done > 0) {
      const dl = el('button', 'quiet btn-sm', '下载整批');
      dl.type = 'button';
      dl.title = '打包下载本批次全部已出片视频（ZIP）';
      dl.addEventListener('click', () => downloadBatchZip(txt(batch.id), dl));
      actions.push(dl);
    }
    actions.push(open);
    side.append(...actions);
    card.append(main, side);
    return card;
  }
  // 删除批次：只删批次记录，不碰已生成的视频。二次确认文案与「锁定清单」同一套 confirm 模式。
  async function deleteBatch(batch, button) {
    const id = txt(batch && batch.id);
    if (!id) return;
    if (button && button.disabled) return;       // 请求进行中，忽略二次点击
    const label = txt(batch.batch_no) || id;
    const ask = `确定删除批次「${label}」？\n\n删除后批次记录不可恢复；已生成的视频不受影响，仍可在历史任务中下载。`;
    if (!confirm(ask)) return;
    if (button) { button.disabled = true; button.setAttribute('aria-busy', 'true'); }
    try {
      await api(`/api/batches/${encodeURIComponent(id)}`, { method: 'DELETE' });
      // 删掉的正好是当前打开的批次：退回列表态，避免后续轮询 404。
      if (b.current && txt(b.current.id) === id) {
        stopPoll();
        b.current = null; b.items = []; b.activeJob = null; b.mode = 'list';
      }
      // 从 b.batches 里摘掉再渲染，列表立刻少一张卡；再拉一次接口对齐后端真实数据。
      b.batches = b.batches.filter((item) => txt(item.id) !== id);
      renderBatchList();
      toast('批次已删除');
      await loadBatches(true);                   // silent：失败提示由这里统一给，不重复弹
    } catch (err) {
      const status = Number(err && err.status) || 0;
      const backend = txt(err && err.message);
      if (status === 403) {
        toast('只有创建者或管理员能删除');
      } else if (status === 409) {
        // 生产中的批次由后端给出具体原因，直接原样展示，不自己编文案。
        toast(backend || '批次正在生产中，请等待生产结束或取消任务后再删除');
      } else if (status === 404) {
        toast(backend || '批次不存在，可能已被删除');
        b.batches = b.batches.filter((item) => txt(item.id) !== id);
        renderBatchList();
        await loadBatches(true);
      } else if (!status) {
        toast('删除失败，请检查网络后重试');
      } else {
        toast(backend || '删除失败，请稍后重试');
      }
    } finally {
      // 卡片可能已被重绘掉，按钮还在 DOM 里才需要恢复。
      if (button && button.isConnected) { button.disabled = false; button.removeAttribute('aria-busy'); }
    }
  }
  async function openBatch(id) {
    if (!id) return;
    b.mode = 'view';
    b.formOpen = false;   // 打开已有批次默认收起冻结的设置表单，把高度留给候选
    b.promptEditing = false;
    b.promptDraft = '';
    b.current = b.batches.find((item) => txt(item.id) === id) || { id };
    b.items = [];
    b.recheckPoll = 0;    // 换批次：上一个批次的复查轮询窗口不带过来
    resetCandidates();
    resetItemsView();
    stopPoll();
    renderBatch();
    await loadBatchDetail();
    if (b.current && (txt(b.current.state) || 'draft') === 'draft') {
      const snapshot = b.current.tag_filters;
      b.tagFilters = snapshot && typeof snapshot === 'object' ? snapshot : {};
      const excluded = b.current.tag_excludes;
      b.tagExcludes = excluded && typeof excluded === 'object' ? excluded : {};
      syncTagInputs();
      await fetchCandidates();
    }
  }
  function resetItemsView() {
    b.itemFilter = 'all';
    b.itemLimit = ITEM_PAGE;
    b.rerunSelected.clear();  // 换批次/新建：上一个批次的勾选不带过来
    b.detailTid = '';         // 右侧预览也一起收掉，别让上一个批次的条目留在栏里
    closeItemPanel();
    b.promptOpen = false;     // 换批次时提示词回到折叠态
    if ($('batch-item-filter')) $('batch-item-filter').value = 'all';
  }
  function newBatch() {
    b.mode = 'new';
    b.current = null;
    // 新建默认跟随操作人员在小批量页/上次选中的人物库；建好后冻结进批次。
    b.persona = window.PersonaUI ? PersonaUI.current() : '';
    b.formOpen = true;    // 新建时必须填表
    b.items = [];
    resetCandidates();
    resetItemsView();
    stopPoll();
    b.activeJob = null;
    resetBatchForm();
    renderBatch();
    const no = $('batch-no');
    if (no) no.focus();
  }

  /* ---------- 历史任务：按批次分组 ---------- */
  function groupSignature(group) {
    // state_sig 是后端按「每条记录的状态」算的指纹：running→终态、或两条记录
    // 状态互换导致计数互相抵消时，已展开的分组明细也能跟着刷新。
    const counts = [group.job_count, group.total, group.success, group.failed,
      group.unfinished, group.last_at].map(value => num(value)).join('|');
    return `${txt(group.state_sig) || 'none'}|${counts}`;
  }
  // 历史范围：全部 / 大批量 / 小批量，三个栏共用同一套分组卡片与明细行。
  // 以前「小批量」单独走 /api/jobs 平铺列表，分组方式对它完全不生效，多个账户的
  // 试跑挤成一条流水；现在统一接到 /api/history/groups，只靠 lane 参数区分范围。
  let historyScope = 'all';
  // 每个范围各记一套分组方式：试跑没有 batch_ref、普通账号也只有一个账户，
  // 只有按日期才能把小批量拆成可读的分类；管理员看全部用户时可切到按账户。
  const GROUP_BY_DEFAULT = { all: 'owner', big: 'owner', small: 'day' };
  const VALID_GROUP_BY = ['day', 'owner', 'batch'];
  // 记的是「用户偏好」，不是本次生效值：管理员从「只看我的」切回「查看全部用户」
  // 时，之前选的按账户分组要能自动回来，不能被权限降级永久覆盖。
  const historyGroupBy = Object.create(null);
  function adminAllUsers() {
    return !!(App.state.user && App.state.user.role === 'admin' && App.state.showAll);
  }
  function currentGroupBy() {
    const preferred = historyGroupBy[historyScope] || GROUP_BY_DEFAULT[historyScope] || 'batch';
    // 只有一个账户时按账户拆不出组，临时降级，但偏好保留。
    if (!adminAllUsers() && preferred === 'owner') {
      return historyScope === 'small' ? 'day' : 'batch';
    }
    return preferred;
  }
  function laneParam() {
    return historyScope === 'small' ? 'small' : historyScope === 'big' ? 'big' : '';
  }
  function clearGroupCaches() {
    b.openGroups.clear(); b.groupDetails.clear(); b.groupSig.clear();
  }
  // 同一个分组 key 在不同范围 / 维度 / 账户筛选下明细不同（「未分组」里既有试跑
  // 也有老任务）；查询指纹一变就把展开态与明细缓存作废，避免串出另一通道的记录。
  let groupQueryKey = '';
  function syncGroupQuery(groupBy, lane) {
    const key = [historyScope, groupBy, lane, adminAllUsers() ? 'all' : 'mine',
      App.state.ownerFilter || ''].join('|');
    if (groupQueryKey !== key) { clearGroupCaches(); groupQueryKey = key; }
  }
  function syncGroupByUI() {
    const select = $('history-group-by');
    if (!select) return;
    const ownerOption = select.querySelector('option[value="owner"]');
    if (ownerOption) {
      ownerOption.disabled = !adminAllUsers();
      ownerOption.title = adminAllUsers() ? '' : '点「查看全部用户」后可按账户拆组';
    }
    if (select.value !== currentGroupBy()) select.value = currentGroupBy();
  }
  function setHistoryScope(scope, silent) {
    historyScope = ['all', 'big', 'small'].includes(scope) ? scope : 'all';
    document.querySelectorAll('#history-scope button').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.scope === historyScope);
    });
    syncGroupByUI();
    if (!silent) refreshHistory();
  }
  document.querySelectorAll('#history-scope button').forEach(btn => {
    btn.addEventListener('click', () => setHistoryScope(btn.dataset.scope));
  });
  const groupBySelect = $('history-group-by');
  if (groupBySelect) {
    groupBySelect.addEventListener('change', () => {
      historyGroupBy[historyScope] = VALID_GROUP_BY.includes(groupBySelect.value)
        ? groupBySelect.value : 'batch';
      refreshHistory();
    });
  }

  async function refreshHistory(openId = '') {
    if (!App.state.user) return;
    // 不在历史页时不发请求：切回历史页时 switchView 会再调一次。
    if (!$('history-view').classList.contains('active-view')) return;
    syncGroupByUI();
    const groupBy = currentGroupBy();
    const lane = laneParam();
    syncGroupQuery(groupBy, lane);
    try {
      const data = await api(`/api/history/groups?scope=${scopeParam()}&group_by=${encodeURIComponent(groupBy)}&lane=${encodeURIComponent(lane)}`);
      b.groups = Array.isArray(data.groups) ? data.groups : [];
      b.emptyBatches = num(data.empty_batches);
      b.historyMode = 'groups';
      $('jobs-list').classList.add('hidden');
      $('history-groups').classList.remove('hidden');
      renderGroups();
      const openKeys = [...b.openGroups];
      for (const key of openKeys) {
        const group = b.groups.find((item) => txt(item.key) === key);
        const signature = group ? groupSignature(group) : '';
        if (!b.groupDetails.has(key) || b.groupSig.get(key) !== signature) await loadGroupDetail(key, true);
        b.groupSig.set(key, signature);
      }
      if (openId) App.openJob(openId);
    } catch (err) {
      // 分组接口还没上线/不可用：退回旧的平铺任务列表，绝不白屏。
      b.historyMode = 'flat';
      $('history-groups').classList.add('hidden');
      $('jobs-list').classList.remove('hidden');
      if (!b.flatWarned) {
        b.flatWarned = true;
        toast(`批次分组暂不可用（${err.message}），已回退到任务列表。`);
      }
      await App.refreshFlatJobs(openId);
    }
  }
  function renderGroups() {
    const root = $('history-groups');
    root.replaceChildren();
    // 后端已按 lane 过滤，这里不再二次剔除，否则「小批量」栏会把所有组误删。
    const groups = b.groups;
    if (!groups.length) {
      const hint = historyScope === 'big'
        ? '还没有大批量任务。到「大批量生产」建一个批次试试。'
        : historyScope === 'small'
          ? '还没有试跑记录。到「小批量试跑」提交一次就会出现在这里。'
          : '暂无任务记录。先去「小批量试跑」或「大批量生产」提交一次。';
      root.append(el('div', 'empty', hint));
      return;
    }
    const fragment = document.createDocumentFragment();
    // 空批次提示与小批量无关，别在试跑栏里冒出一句「另有 N 个批次」。
    if (num(b.emptyBatches) && historyScope !== 'small') {
      fragment.append(el('p', 'muted history-empty-note',
        `另有 ${num(b.emptyBatches)} 个批次还没有生产记录，可在「大批量生产」里查看。`));
    }
    for (const group of groups) fragment.append(groupCard(group));
    root.append(fragment);
  }
  function localDay(date) {
    return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`;
  }
  function dayGroupTitle(group) {
    const day = txt(group.day);
    if (!/^\d{4}-\d{2}-\d{2}$/.test(day)) return '日期未知 · 提交记录';
    const today = new Date();
    const yesterday = new Date(today.getTime() - 86400000);
    const label = day === localDay(today) ? `今天 ${day}`
      : day === localDay(yesterday) ? `昨天 ${day}` : day;
    return `${label} · 提交记录`;
  }
  // 只有真实的大批量批次分组能整批下载：未分组 / 按账户 / 按日期都是虚拟组，
  // 「小批量」栏本身也不含批次，一律不给按钮。
  function canBatchDownload(group) {
    return group.group_kind === 'batch' && !group.is_ungrouped
      && laneParam() !== 'small' && num(group.success) > 0 && !!txt(group.key);
  }
  function batchDownloadBar(group) {
    const bar = el('div', 'history-group-tools');
    const btn = el('button', 'quiet btn-sm', '下载本批次全部视频（ZIP）');
    btn.type = 'button';
    btn.title = '按批次打包下载全部已出片视频；试跑与未分组任务不提供整批下载';
    btn.addEventListener('click', () => downloadBatchZip(txt(group.key), btn));
    bar.append(btn);
    return bar;
  }
  function groupCard(group) {
    const key = txt(group.key);
    const isUngrouped = key === '__ungrouped__' || group.is_ungrouped === true;
    const isOwnerGroup = group.group_kind === 'owner';
    const isDayGroup = group.group_kind === 'day';
    const open = b.openGroups.has(key);
    const card = el('article', 'card history-group');
    card.dataset.key = key;
    const head = el('button', 'history-group-head');
    head.type = 'button';
    head.setAttribute('aria-expanded', open ? 'true' : 'false');
    const titleWrap = el('div', 'history-group-title');
    const title = isDayGroup
      ? dayGroupTitle(group)
      : isOwnerGroup
        // 账户卡收的是该账户的全部任务：批次任务 + 试跑，标题不再说「未分组」。
        ? `${txt(group.owner) || '未知账户'} · ${historyScope === 'small'
          ? '小批量试跑' : historyScope === 'big' ? '大批量任务' : '全部任务'}`
        : (isUngrouped ? '未分组（试跑与老任务）' : (txt(group.batch_no) || '未命名批次'));
    titleWrap.append(el('b', null, title));
    // 数字统一按「记录条数」口径；排队中的条目（records 还没建，按模板清单算出来）
    // 已计入 total，这里单独标「等待中」，「进行中」要减掉它们，避免同一批条目数两遍。
    const waitingCount = num(group.waiting);
    const runningCount = Math.max(0, num(group.unfinished) - waitingCount);
    const parts = [`${num(group.total)} 条记录`, `成功 ${num(group.success)}`,
      `失败 ${num(group.failed)}`, `进行中 ${runningCount}`,
      ...(waitingCount ? [`等待中 ${waitingCount}`] : []),
      `${num(group.job_count)} 个任务`];
    if (App.state.user && App.state.user.role === 'admin' && group.owner && !isOwnerGroup) parts.unshift(`账户 ${group.owner}`);
    // 组里有几轮是勾选重跑：同一条模板会因此出现两次、条数比清单多，卡片先说清楚。
    if (num(group.rerun_runs)) parts.push(`含重跑 ${num(group.rerun_runs)} 轮`);
    titleWrap.append(el('small', null, `${parts.join(' · ')} · ${fmtTime(group.first_at)} → ${fmtTime(group.last_at)}`));
    const side = el('div', 'history-group-side');
    // 标题里已有失败数，右侧只保留需要一眼看到的动态徽标。
    if (runningCount) side.append(el('span', 'status running', `进行中 ${runningCount}`));
    if (waitingCount) side.append(el('span', 'status queued', `等待中 ${waitingCount}`));
    const chevron = el('span', 'history-chevron', open ? '收起' : '展开');
    side.append(chevron);
    head.append(titleWrap, side);
    const body = el('div', 'history-group-body');
    if (!open) body.classList.add('hidden');
    head.addEventListener('click', async () => {
      if (b.openGroups.has(key)) {
        b.openGroups.delete(key);
        body.classList.add('hidden');
        head.setAttribute('aria-expanded', 'false');
        chevron.textContent = '展开';
        return;
      }
      b.openGroups.add(key);
      body.classList.remove('hidden');
      head.setAttribute('aria-expanded', 'true');
      chevron.textContent = '收起';
      if (!b.groupDetails.has(key)) await loadGroupDetail(key, false);
      else renderGroupBody(key, body);
    });
    card.append(...(canBatchDownload(group) ? [head, batchDownloadBar(group), body] : [head, body]));
    if (open) {
      renderGroupBody(key, body);
      if (!b.groupDetails.has(key)) loadGroupDetail(key, false);
    }
    return card;
  }
  function groupBody(key) {
    const cards = $('history-groups').querySelectorAll('.history-group');
    for (const card of cards) if (card.dataset.key === key) return card.querySelector('.history-group-body');
    return null;
  }
  async function loadGroupDetail(key, silent) {
    const body = groupBody(key);
    try {
      // scope 里已含 owner；lane 必须与列表同口径，否则「未分组」展开会混进另一通道的记录。
      const data = await api(`/api/history/groups/${encodeURIComponent(key)}?offset=0&limit=${HISTORY_PAGE}&scope=${scopeParam()}&lane=${encodeURIComponent(laneParam())}`);
      b.groupDetails.set(key, {
        items: Array.isArray(data.items) ? data.items : [],
        total: num(data.total, (data.items || []).length),
        batchNo: txt(data.batch_no),
        // 轮次：一个批次按 N 条一批生产了几次（账户/日期/未分组组没有，后端给空数组）。
        runs: Array.isArray(data.runs) ? data.runs : [],
        // 定妆图与更换记录：批次组才下发，展开时直接显示，不用再请求批次详情。
        imageChanges: Array.isArray(data.image_changes) ? data.image_changes : [],
        imageUrls: Array.isArray(data.image_urls) ? data.image_urls : [],
        imageNames: Array.isArray(data.image_names) ? data.image_names : [],
      });
      if (body) renderGroupBody(key, body);
    } catch (err) {
      if (!silent) toast(err.message);
      if (body) body.replaceChildren(el('p', 'error', err.message));
    }
  }
  async function loadMoreGroup(key, detail) {
    try {
      const data = await api(`/api/history/groups/${encodeURIComponent(key)}?offset=${detail.items.length}&limit=${HISTORY_PAGE}&scope=${scopeParam()}&lane=${encodeURIComponent(laneParam())}`);
      const more = Array.isArray(data.items) ? data.items : [];
      detail.items = detail.items.concat(more);
      detail.total = num(data.total, detail.items.length);
      const body = groupBody(key);
      if (body) renderGroupBody(key, body);
    } catch (err) { toast(err.message); }
  }
  /* 轮次条：一个批次按 N 条一批生产了几次，每轮用的提示词是否改过都在这里看。
     提示词默认折叠 —— 同一批次 5 轮、每段 2000 字，全展开会把明细推到屏幕外。
     每一轮自带「下载本批」：只打这一轮的成片，省得整批几个 GB 下完再挑。 */
  function runStrip(runs, batchId) {
    const strip = el('div', 'history-runs');
    strip.append(el('b', 'history-runs-title', `本批次共 ${runs.length} 批生产`));
    runs.forEach((run, index) => {
      const isRerun = txt(run.kind) === 'rerun';
      const line = el('div', `history-run${isRerun ? ' is-rerun' : ''}`);
      const head = el('div', 'history-run-head');
      head.append(el('b', null, `第 ${num(run.no)} 批`));
      const meta = [`${num(run.count)} 条`];
      if (num(run.success)) meta.push(`成功 ${num(run.success)}`);
      if (num(run.failed)) meta.push(`失败 ${num(run.failed)}`);
      if (num(run.started_at)) meta.push(fmtTime(run.started_at));
      head.append(el('small', null, meta.join(' · ')));
      // 重跑轮（批次页勾选模板直接再提交）：与正常生产分开标，免得看着像重复提交
      if (isRerun) {
        const badge = el('span', 'history-run-badge history-rerun-badge', '重跑');
        badge.title = '这一轮是勾选模板后直接重跑的：同一条模板可能已经出过片，是二次提交';
        head.append(badge);
      }
      if (run.prompt_changed) {
        const badge = el('span', 'history-run-badge', '提示词已改');
        badge.title = '这一批用的提示词与上一批不同：同批次里的视频可能不是同一段提示词生成的';
        head.append(badge);
      }
      // 这一轮用的定妆图与上一轮不同：历史里必须能一眼看出是哪一轮换的。
      const previousImage = index > 0 ? txt(runs[index - 1].image_upload_id) : '';
      if (txt(run.image_upload_id) && txt(run.image_upload_id) !== previousImage) {
        const badge = el('span', 'history-run-badge', '定妆图已换');
        badge.title = `这一批用的定妆图：${txt(run.image_name) || '（未命名）'}`;
        head.append(badge);
      }
      // 单独下载这一轮：只打包本轮成功出片的条目，不牵连别的轮次。
      if (txt(batchId) && txt(run.job_id)) {
        const dl = el('button', 'quiet btn-sm history-run-dl', '下载本批');
        dl.type = 'button';
        dl.disabled = !num(run.success);
        dl.title = num(run.success)
          ? `只下载第 ${num(run.no)} 批成功出片的 ${num(run.success)} 条视频（ZIP），打包进度在右下角`
          : '这一批没有成功出片的视频，没有可下载的内容';
        dl.addEventListener('click', () => downloadBatchZip(batchId, dl, num(run.no)));
        head.append(dl);
      }
      line.append(head);
      if (txt(run.prompt)) {
        const toggle = el('button', 'quiet btn-sm', '看该批提示词');
        toggle.type = 'button';
        const full = el('pre', 'history-run-prompt hidden');
        full.textContent = txt(run.prompt);
        toggle.addEventListener('click', () => {
          const closed = full.classList.toggle('hidden');
          toggle.textContent = closed ? '看该批提示词' : '收起提示词';
        });
        line.append(toggle, full);
      } else {
        line.append(el('small', 'muted', '这轮任务已不存在，提示词无法还原'));
      }
      strip.append(line);
    });
    return strip;
  }
  /* 批次组的定妆图与更换记录：展开历史组就能看到「这批复用了哪张图、中途换过几次」，
     与任务详情里的 image_changes 同源（都来自 batch.image_changes）。 */
  function historyImageBlock(detail) {
    const box = el('div', 'history-images');
    if (detail.imageUrls.length) {
      const link = el('a', 'history-image');
      link.href = detail.imageUrls[0]; link.target = '_blank'; link.rel = 'noopener';
      const img = el('img');
      img.src = detail.imageUrls[0];
      img.alt = detail.imageNames[0] || '定妆图';
      img.loading = 'lazy';
      link.append(img, el('span', 'slot-badge is-primary', '定妆'));
      box.append(link);
      box.append(el('div', 'history-images-info',
        `当前定妆图${detail.imageNames[0] ? ` · ${detail.imageNames[0]}` : ''}`));
    }
    if (detail.imageChanges.length) {
      const log = el('details', 'history-image-changes');
      log.append(el('summary', null, `定妆图更换记录（${detail.imageChanges.length} 次）`));
      const list = el('ul');
      detail.imageChanges.slice().reverse().forEach(change => {
        const when = change.at ? fmtTime(change.at) : '';
        list.append(el('li', null,
          `${when} · ${txt(change.by) || '—'} 更换（此前已生产 ${num(change.runs_before)} 轮）`));
      });
      log.append(list);
      box.append(log);
    }
    return box;
  }

  function renderGroupBody(key, body) {
    const detail = b.groupDetails.get(key);
    body.replaceChildren();
    if (!detail) { body.append(el('p', 'muted', '正在加载明细…')); return; }
    if (!detail.items.length) { body.append(el('div', 'empty', '这一组没有明细。')); return; }
    // 后端会直接下发 run_kind / rerun_of；老后端（或还没重启的进程）没有这两个字段时，
    // 从本组轮次条里的 job_id → kind 自己算，保证重跑标记不会因为没重启就消失。
    const kindByJob = new Map();
    const rerunNos = new Set();
    (detail.runs || []).forEach(run => {
      const kind = txt(run.kind) === 'rerun' ? 'rerun' : 'produce';
      if (txt(run.job_id)) kindByJob.set(txt(run.job_id), kind);
      if (kind === 'rerun' && num(run.no)) rerunNos.add(num(run.no));
    });
    if (kindByJob.size) {
      for (const item of detail.items) {
        const kind = txt(item.run_kind) || kindByJob.get(txt(item.job_id)) || '';
        if (kind) item.run_kind = kind;
        if (!Array.isArray(item.rerun_nos)) {
          const nos = (Array.isArray(item.run_nos) ? item.run_nos : []).filter(no => rerunNos.has(num(no)));
          item.rerun_nos = nos;
          if (kind === 'rerun' && !num(item.rerun_of)) {
            const earlier = (Array.isArray(item.run_nos) ? item.run_nos : [])
              .map(no => num(no)).filter(no => no && no < num(item.run_no));
            item.rerun_of = earlier.length ? Math.min(...earlier) : 0;
          }
        }
      }
    }
    // 只生产过一轮的批次不必多一条轮次条：那只是把「第 1/1 批」重复一遍。
    if (detail.runs.length > 1 || detail.runs.some(run => run.prompt_changed)) {
      body.append(runStrip(detail.runs, key));
    }
    if (detail.imageUrls.length || detail.imageChanges.length) {
      body.append(historyImageBlock(detail));
    }
    const list = el('div', 'record-list');
    const fragment = document.createDocumentFragment();
    for (const item of detail.items) fragment.append(historyRow(item, key, detail.batchNo));
    list.append(fragment);
    body.append(list);
    const rest = detail.total - detail.items.length;
    if (rest > 0) {
      const more = el('button', 'quiet history-more', `加载更多（还有 ${rest} 条）`);
      more.type = 'button';
      more.addEventListener('click', () => loadMoreGroup(key, detail));
      body.append(more);
    }
    body.append(el('p', 'muted history-group-foot', `共 ${detail.total} 条${detail.batchNo ? ` · 批次 ${detail.batchNo}` : ''}`));
  }
  /* 历史行「重跑」：向后端取这一条当时的原始配置，交给小批量页填表。
     只是预填，不提交 —— 使用者通常要换张图或改两句提示词。 */
  async function rerunHistoryItem(item, button) {
    const jobId = txt(item.job_id);
    if (!jobId || typeof App.applyRerun !== 'function') { toast('重跑功能未就绪，请刷新页面。'); return; }
    if (button) { button.disabled = true; button.textContent = '读取中…'; }
    try {
      const query = `?template_id=${encodeURIComponent(txt(item.template_id))}`;
      const data = await api(`/api/jobs/${encodeURIComponent(jobId)}/rerun-config${query}`);
      App.applyRerun(data.config || {});
    } catch (err) {
      toast(`重跑配置读取失败：${err.message}`);
    } finally {
      if (button && button.isConnected) { button.disabled = false; button.textContent = '重跑'; }
    }
  }

  function historyRow(item, groupKey, batchNo) {
    const status = txt(item.status);
    const adminAll = !!(App.state.user && App.state.user.role === 'admin' && App.state.showAll);
    const inOwnerGroup = String(groupKey || '').startsWith('__ungrouped__:');
    const row = el('div', `history-record${adminAll ? ' is-admin' : ''}`);
    const nameCell = el('div', 'history-record-name');
    nameCell.append(el('b', null, txt(item.template_name) || txt(item.template_id) || '未命名场景'), el('small', null, txt(item.template_id)));
    if (txt(item.record_id)) {
      const uid = el('small', 'history-record-uid', `视频 ID ${txt(item.record_id)}`);
      uid.title = '这条视频的唯一 ID：跨任务、跨批次都不会重复';
      nameCell.append(uid);
    }
    // 「第几批 20 条」：按批次分组时后端给出 run_nos / run_total；重试过的条目会列出全部轮次。
    // 勾选重跑出来的条目单独标「重跑」：它是同一条模板的再次提交，不是新的清单条目，
    // 历史里同一条模板会出现两次，标清楚才不会被当成「重复计数」。
    const runNos = Array.isArray(item.run_nos) ? item.run_nos.filter(no => num(no)) : [];
    const isRerun = txt(item.run_kind) === 'rerun';
    const rerunNos = Array.isArray(item.rerun_nos)
      ? item.rerun_nos.filter(no => num(no)) : [];
    if (runNos.length && num(item.run_total)) {
      const label = isRerun
        ? `重跑 · 第 ${num(item.run_no) || runNos[0]}/${num(item.run_total)} 批`
        : runNos.length === 1
          ? `第 ${runNos[0]}/${num(item.run_total)} 批`
          : `第 ${runNos.join('、')} 批 · 共 ${num(item.run_total)} 批`;
      const tag = el('span', `history-run-tag${isRerun ? ' is-rerun' : ''}`, label);
      tag.title = isRerun
        ? `这一条是勾选模板后直接重跑的（第 ${num(item.run_no) || runNos[0]} 批，整批共 ${num(item.run_total)} 批）`
        : '这一条是在第几批（每批 N 条）生产出来的';
      nameCell.append(tag);
    }
    if (isRerun) {
      const badge = el('span', 'history-run-badge history-rerun-badge', '重跑');
      badge.title = num(item.rerun_of)
        ? `这条模板首次出现在第 ${num(item.rerun_of)} 批，这一条是之后的再次提交（会二次计费）`
        : '这条模板之前已经生产过，这一条是再次提交（会二次计费）';
      nameCell.append(badge);
    } else if (rerunNos.length) {
      // 正常轮次，但这条模板后来被重跑过：让人知道后面还有一份更新的成片。
      const badge = el('span', 'history-run-badge history-rerun-badge is-soft',
        `已被重跑 ×${rerunNos.length}`);
      badge.title = `这条模板后来在第 ${rerunNos.join('、')} 批被重跑过，那几轮各有一份成片`;
      nameCell.append(badge);
    }
    // 12 位任务 ID 不常驻占宽：管理员要看归属与时间，ID 收进悬停提示。
    nameCell.title = `任务 ${txt(item.job_id)}${txt(item.batch_no) ? ` · ${txt(item.batch_no)}` : ''}`;
    const statusCell = el('div', 'history-record-state');
    const statusText = App.statusText || {};
    // 排队中的条目：records 还没建（job 还是 queued），状态写死「等待中」；
    // status 仍给 queued，好复用现成的琥珀色徽标。
    // 启动阶段就失败的条目：一样没有记录，但原因是「图没传完 / 任务起不来」，
    // 直说「启动失败」——写「失败」会被当成「云端出片失败」，排查方向完全相反。
    statusCell.append(el('span', `status ${status}`,
      item.waiting ? '等待中' : (item.startup_failed ? '启动失败'
        : (statusText[status] || status || '—'))));
    if (item.startup_failed) statusCell.title = '任务在开始生成前就中断了，云端没有提交任何任务，不会计费';
    const infoCell = el('div', 'history-record-info');
    const parts = [];
    // 按账户拆出来的组标题已经写了账户，行内不再重复一遍。
    if (adminAll && !inOwnerGroup && txt(item.owner)) parts.push(`账户 ${txt(item.owner)}`);
    if (adminAll && num(item.created_at)) parts.push(fmtTime(item.created_at));
    if (num(item.seconds)) parts.push(`用时 ${num(item.seconds)} 秒`);
    if (txt(item.archive_warning)) parts.push(txt(item.archive_warning));
    // 排队中的条目：点明「还没开始」，免得看见状态却不知道要等到什么时候。
    if (item.waiting) parts.push('还没开始生成，开始前可取消');
    if (parts.length) infoCell.append(el('small', null, parts.join(' · ')));
    // 启动失败的条目：把任务级错误原样带出来（TLS 被掐 / 图片不存在 / 签名失败…）。
    if (item.startup_failed && txt(item.error)) {
      infoCell.append(el('small', 'history-startup-error', `原因：${txt(item.error)}`));
    }
    // 这一条所在那一批换了提示词：同一批次里前后的视频可能不是同一段提示词生成的。
    if (item.run_prompt_changed) {
      const badge = el('span', 'history-run-badge', '提示词已改');
      badge.title = '这一批用的提示词与上一批不同，可展开批次查看每批的提示词';
      infoCell.append(badge);
    }
    // 与批次条目同口径：done 的质量提示，状态徽标仍是 success/done
    const warn = txt(item.verify_warn);
    if (warn) infoCell.append(el('small', 'history-verify-warn', `质量提示：${warn}`));
    const actions = el('div', 'record-actions');
    const success = status === 'success' && txt(item.download_url);
    // 排队中的条目还没跑过：不摆「重跑」（会重复提交同一条），只留「任务详情」。
    if (txt(item.job_id) && !item.waiting) {
      const rerun = el('button', 'quiet rerun-btn', item.startup_failed ? '重新提交' : '重跑');
      rerun.type = 'button';
      rerun.title = item.startup_failed
        ? '这次整条任务在启动阶段就中断了：按原模板清单、原图、原提示词整单重新提交（会重新计费）'
        : '把这条的图片、提示词和模板视频带入「小批量试跑」，修改后再提交';
      rerun.addEventListener('click', () => rerunHistoryItem(item, rerun));
      actions.append(rerun);
    }
    if (success) {
      // 对比 / 下载只有成功出片才有意义；进行中和失败条目不摆一堆灰按钮。
      const cmp = el('button', 'quiet', '对比');
      cmp.type = 'button';
      cmp.title = '同屏对比定妆图、生成的视频与模板视频';
      cmp.addEventListener('click', () => openCompare(item, groupKey, batchNo));
      actions.append(cmp);
      const link = el('a', 'link-btn', '下载');
      link.href = txt(item.download_url);
      actions.append(link);
    }
    if (txt(item.job_id)) {
      const btn = el('button', 'quiet', '任务详情');
      btn.type = 'button';
      btn.addEventListener('click', () => App.openJob(txt(item.job_id), { templateId: txt(item.template_id), recordId: txt(item.record_id) }));
      actions.append(btn);
    }
    row.append(nameCell, statusCell, infoCell, actions);
    return row;
  }

  /* ---------- 历史对比：定妆图 / 生成的视频 / 模板视频 同屏 ----------
     全页只建一个覆盖层；打开时才设 src 并自动静音循环播放，关闭即停并清 src。
     定妆图优先用接口给的 item.image_url（= 这条记录所属 job 自己的素材图），
     拿不到再退回分组批次级定妆图；两者都没有就把图面板整块移出布局。
     三个面板 flex:1 平分宽度 —— 图面板隐藏后剩下两个自动变宽，不会留空列。 */
  const compareView = {
    root: null, title: null, grid: null, imgPane: null, img: null, gen: null, tpl: null,
    tplFallback: null, seq: 0, imgCache: new Map(),
  };

  function ensureCompareView() {
    if (compareView.root) return;
    const c = compareView;
    const root = el('div', 'compare-overlay hidden');
    root.setAttribute('role', 'dialog');
    root.setAttribute('aria-modal', 'true');
    root.setAttribute('aria-label', '生成结果对比');
    const head = el('div', 'compare-head');
    c.title = el('div', 'compare-title');
    const close = el('button', 'quiet compare-close', '关闭 ×');
    close.type = 'button';
    close.addEventListener('click', hideCompareView);
    head.append(c.title, close);
    const grid = el('div', 'compare-grid');

    const makePane = (label) => {
      const pane = el('div', 'compare-pane');
      pane.append(el('div', 'compare-label', label));
      return pane;
    };
    c.imgPane = makePane('定妆图');
    c.img = document.createElement('img');
    c.img.alt = '定妆图';
    // 图挂了（会话过期/文件被清理）就整块收起，不留破图、也不留空列
    c.img.addEventListener('error', () => { if (c.img.getAttribute('src')) setCompareImage(''); });
    c.imgPane.append(c.img);
    const genPane = makePane('生成的视频');
    c.gen = document.createElement('video');
    c.gen.controls = true; c.gen.loop = true; c.gen.muted = true; c.gen.playsInline = true; c.gen.preload = 'auto';
    genPane.append(c.gen);
    const tplPane = makePane('模板视频');
    c.tpl = document.createElement('video');
    c.tpl.controls = true; c.tpl.loop = true; c.tpl.muted = true; c.tpl.playsInline = true; c.tpl.preload = 'auto';
    tplPane.append(c.tpl);
    // 云端预览偶发 502 / 模板已下架：给出明确提示与重试入口，别只留一个黑框。
    const fallback = el('div', 'compare-fallback hidden');
    fallback.append(el('span', null, '模板视频暂时加载失败（云端预览不可用）'));
    const retry = el('button', 'quiet', '重试');
    retry.type = 'button';
    retry.addEventListener('click', () => {
      const tid = c.tpl.dataset.templateId || '';
      if (!tid) return;
      fallback.classList.add('hidden');
      c.tpl.src = `/api/templates/${encodeURIComponent(tid)}/preview?allow_deprecated=1&t=${Date.now()}`;
      const promise = c.tpl.play();
      if (promise && typeof promise.catch === 'function') promise.catch(() => {});
    });
    fallback.append(retry);
    tplPane.append(fallback);
    c.tplFallback = fallback;
    c.tpl.addEventListener('error', () => fallback.classList.remove('hidden'));
    c.tpl.addEventListener('loadeddata', () => fallback.classList.add('hidden'));

    grid.append(c.imgPane, genPane, tplPane);
    c.grid = grid;
    root.append(head, grid);
    document.body.append(root);
    c.root = root;
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape') hideCompareView(); });
    // 点空白处（遮罩/网格缝隙）也能关，面板内点击不关
    root.addEventListener('click', (e) => { if (e.target === root || e.target === grid) hideCompareView(); });
  }

  function setCompareImage(url) {
    const c = compareView;
    if (!url) {
      c.img.removeAttribute('src');
      c.imgPane.classList.add('hidden');
      return;
    }
    c.img.src = url;
    c.imgPane.classList.remove('hidden');
  }

  // 批次级定妆图：按批次 id 缓存（含空结果，避免每条记录都白跑一次请求）
  async function batchImageUrl(batchId) {
    const c = compareView;
    if (!batchId) return '';
    if (c.imgCache.has(batchId)) return c.imgCache.get(batchId);
    let url = '';
    try {
      const data = await api(`/api/batches/${encodeURIComponent(batchId)}`);
      url = txt(data.batch && data.batch.image_url);
    } catch { url = ''; }
    c.imgCache.set(batchId, url);
    return url;
  }

  async function openCompare(item, groupKey, batchNo) {
    ensureCompareView();
    const c = compareView;
    const seq = ++c.seq;
    const name = txt(item.template_name) || txt(item.template_id) || '未命名场景';
    const tid = txt(item.template_id);
    const batchLabel = batchNo && batchNo !== '未分组' ? ` · 批次 ${batchNo}` : '';
    c.title.textContent = `${name}（${tid}）${batchLabel}`;
    // 虚拟分组 key（未分组 / 按账户 / 按日期）都不是批次 id，别拿去查批次级定妆图。
    const gk = String(groupKey || '');
    const batchId = gk && !gk.startsWith('__') ? gk : '';
    // 先把视频和覆盖层亮出来，图再异步补 —— 不让图片请求拖着整个对比层不出现。
    c.gen.src = txt(item.download_url);
    // 历史任务用的模板可能已被标记弃用：不带 allow_deprecated 会直接 404，
    // 对比层第三栏就永远是空的。标签页预览一直带这个参数，这里要一致。
    c.tpl.dataset.templateId = tid;
    c.tpl.src = tid ? `/api/templates/${encodeURIComponent(tid)}/preview?allow_deprecated=1` : '';
    if (c.tplFallback) c.tplFallback.classList.add('hidden');
    const direct = txt(item.image_url);
    setCompareImage(direct);
    c.root.classList.remove('hidden');
    for (const video of [c.gen, c.tpl]) {
      if (!video.getAttribute('src')) continue;
      const promise = video.play();
      if (promise && typeof promise.catch === 'function') promise.catch(() => { /* 静音被拦极罕见，手动点控件即可 */ });
    }
    if (direct) return;
    const fallback = await batchImageUrl(batchId);
    // 等请求回来时用户可能已经关了或换了一条，别把旧图塞进新面板
    if (seq !== c.seq || !fallback || c.root.classList.contains('hidden')) return;
    setCompareImage(fallback);
  }

  function hideCompareView() {
    const c = compareView;
    if (!c.root || c.root.classList.contains('hidden')) return;
    c.seq += 1;   // 作废还没回来的图片请求
    for (const video of [c.gen, c.tpl]) {
      try { video.pause(); } catch (_) { /* 已释放时 pause 可能抛错 */ }
      video.removeAttribute('src');
      if (video.load) video.load();
    }
    c.img.removeAttribute('src');
    c.imgPane.classList.add('hidden');
    if (c.tplFallback) c.tplFallback.classList.add('hidden');
    c.root.classList.add('hidden');
  }

  /* ---------- 事件绑定与入口 ---------- */
  function bindEvents() {
    bindDropZone();
    const dlAll = $('batch-download-all');
    if (dlAll) dlAll.addEventListener('click', () => downloadBatchZip(txt(b.current && b.current.id), dlAll));
    const archiveDl = $('batch-archive-download');
    if (archiveDl) archiveDl.addEventListener('click', () => downloadBatchArchive(txt(b.current && b.current.id), archiveDl));
    // 追加细节图：锁定之后仍可用（只影响之后的生产）
    $('batch-slot-add').addEventListener('click', () => { $('batch-slot-file').value = ''; $('batch-slot-file').click(); });
    $('batch-slot-file').addEventListener('change', () => {
      const files = Array.from($('batch-slot-file').files || []);
      if (files.length) addDetailImages(files);
    });
    $('batch-new-btn').addEventListener('click', newBatch);
    $('batch-refresh-btn').addEventListener('click', async () => {
      if (b.mode === 'view' && b.current && b.current.id) await refreshBatch(false);
      else await loadBatches();
    });
    $('batch-create-btn').addEventListener('click', createBatch);
    // 视频模型说明跟随选择变化（HappyWan 的时长口径不同，提醒在批次级冻结前看到）
    $('batch-model').addEventListener('change', () => App.updateVideoModelHint('batch-model'));
    $('batch-a-toggle').addEventListener('click', () => setBatchFormOpen(!b.formOpen));
    $('batch-exit-btn').addEventListener('click', exitBatch);
    // 锁定/关闭态的「退出批次」：步骤 3 / 4 卡片头各一个，同一个处理函数
    for (const id of ['batch-c-exit-btn', 'batch-d-exit-btn']) {
      const btn = $(id);
      if (btn) btn.addEventListener('click', exitBatch);
    }
    const closeBtn = $('batch-d-close-btn');
    if (closeBtn) closeBtn.addEventListener('click', closeBatch);
    $('batch-prompt-select').addEventListener('change', () => {
      $('batch-prompt-body').value = $('batch-prompt-select').selectedOptions[0]?.dataset.body || '';
      updateBatchPromptCount();
    });
    $('batch-prompt-body').addEventListener('input', updateBatchPromptCount);
    $('batch-tag-toggle').addEventListener('click', toggleTagPanel);
    $('batch-clear-tags').addEventListener('click', () => {
      document.querySelectorAll('#batch-tag-groups .tag-filter-option').forEach((chip) => {
        paintTagChip(chip, '');
      });
      b.tagFilters = {};
      b.tagExcludes = {};
      b.excludeSkipped = 0;
      scheduleCandidatesRefresh();
    });
    // 清单按钮 —— 清单跨页累计，「本页」的改动绝不碰其它页。
    // 加入本页：只加当前页的已就绪候选
    $('batch-select-page').addEventListener('click', () => {
      addManyToSelection(b.candPageItems.filter((item) => item.ready));
    });
    // 移出本页：只移当前页里已在清单的条目
    $('batch-invert').addEventListener('click', () => {
      const ids = b.candPageItems.filter((item) => item.ready && b.selected.has(item.id)).map((item) => item.id);
      if (ids.length) removeSelection(ids);
    });
    // 加入全部 N 条：N 是当前筛选命中总数，跨所有页；已加入不重复
    $('batch-select-all').addEventListener('click', () => {
      addManyToSelection(candidateMatched().filter((item) => item.ready));
    });
    $('batch-picked-clear').addEventListener('click', clearSelection);
    $('batch-only-selected').addEventListener('change', (event) => {
      const on = event.target.checked;
      // 打开「只看已选」从第 1 页看起；关掉时回到打开前的页码（页数变了，renderCandidates 会夹住）
      if (on) { b.candPageBackup = b.candPage; b.candPage = 1; }
      else { b.candPage = b.candPageBackup || 1; b.candPageBackup = 0; }
      b.onlySelected = on;
      renderCandidates();
    });
    // 评分筛选 / 排序：走服务端重拉（和标签筛选一个待遇），换条件后回到第 1 页由 fetchCandidates 复位
    $('batch-rating-filter').addEventListener('change', (event) => {
      b.candRatingMin = Math.min(5, Math.max(0, num(event.target.value, 0)));
      fetchCandidates().catch(() => {});
    });
    $('batch-rating-sort').addEventListener('change', (event) => {
      b.candSort = event.target.value === 'rating' ? 'rating' : '';
      fetchCandidates().catch(() => {});
    });
    // 隐藏已用：服务端按款号-模板账本筛掉本款号生产过的模板，和评分/排序一样重拉。
    // 清单独立保存，筛掉看不见的条目仍留在清单里（托盘里可移除），不会悄悄丢掉。
    $('batch-hide-used').addEventListener('change', (event) => {
      b.hideUsed = !!event.target.checked;
      fetchCandidates().catch(() => {});
    });
    $('batch-page-prev').addEventListener('click', () => goCandPage(b.candPage - 1));
    $('batch-page-next').addEventListener('click', () => goCandPage(b.candPage + 1));
    $('batch-lock-btn').addEventListener('click', lockBatch);
    $('batch-item-filter').addEventListener('change', (event) => {
      b.itemFilter = event.target.value || 'all';
      b.itemLimit = ITEM_PAGE;
      renderItems();
    });
    $('batch-items-more').addEventListener('click', () => { b.itemLimit += ITEM_PAGE; renderItems(); });
    // 批次内快捷重跑：勾选条目 → 重跑所选模板（与「生产 N 条」「重试失败」并列的第三个入口）
    const rerunApply = $('batch-rerun-apply');
    if (rerunApply) rerunApply.addEventListener('click', rerunSelected);
    const rerunAll = $('batch-rerun-all');
    if (rerunAll) rerunAll.addEventListener('click', () => rerunSelectAll(true));
    const rerunClear = $('batch-rerun-clear');
    if (rerunClear) rerunClear.addEventListener('click', () => rerunSelectAll(false));
    // 右侧 9:16 预览栏：× 收起；Esc 也能收（输入框里按 Esc 不抢）
    const panelClose = $('batch-item-panel-close');
    if (panelClose) panelClose.addEventListener('click', closeItemPanel);
    document.addEventListener('keydown', (event) => {
      if (event.key !== 'Escape' || !b.detailTid) return;
      const tag = (event.target && event.target.tagName || '').toLowerCase();
      if (tag === 'input' || tag === 'textarea' || tag === 'select') return;
      closeItemPanel();
    });
    // 自定条数：点「生产」或输入框回车都走同一条校验（下限/剩余/上限）
    const applyBtn = $('batch-produce-apply');
    if (applyBtn) applyBtn.addEventListener('click', produceCustom);
    const countInput = $('batch-produce-count');
    if (countInput) {
      countInput.addEventListener('keydown', (event) => {
        if (event.key === 'Enter') { event.preventDefault(); produceCustom(); }
      });
      // 失焦时把明显越界的值收拢到合法区间，让输入框里看到的就等于会提交的
      countInput.addEventListener('blur', () => {
        const range = produceRange(b.current);
        const typed = Math.trunc(num(countInput.value, 0));
        if (!typed) return;
        const fixed = Math.max(range.min, Math.min(typed, Math.max(range.min, range.cap)));
        if (fixed !== typed) countInput.value = String(fixed);
      });
    }

    // 预览播放器：失败要有交代，成功/被拦各有提示，绝不留一块黑屏
    const video = $('batch-preview-video');
    video.addEventListener('error', () => {
      if (!video.getAttribute('src')) return;
      showPreviewNote('这条候选的视频加载失败（模板可能已下架或文件缺失），换一条试试。', true);
    });
    video.addEventListener('loadeddata', () => showPreviewNote(''));
    video.addEventListener('playing', () => showPreviewNote(''));
    window.addEventListener('resize', queueCandLayout);
    // 悬浮预览小窗跟着鼠标走：页面滚动（含内层容器）或窗口缩放时直接收起
    watchCandGrid();
  }

  /* 候选网格的「盒子」尺寸一变就重核每页条数。
     只靠 window.resize 不够：等高之后候选区高度是被右列带着走的 —— 提示行出现、播放器文件名换行、
     字体回流、表单/标签面板开合都可能让网格变高变矮，而这些都不触发窗口事件。
     不补这一层就会出现「网格高了 20px 但一页还是 13 行，底下留一条空」的滞后。
     回调统一走 queueCandLayout（rAF 合并），且只在容量真的变了才重建，不会和 ResizeObserver 互相触发。 */
  function watchCandGrid() {
    const grid = $('batch-cand-grid');
    if (!grid || typeof ResizeObserver !== 'function' || b.candObserver) return;
    b.candObserver = new ResizeObserver(() => queueCandLayout());
    b.candObserver.observe(grid);
  }

  let initialized = false;
  function init() {
    if (initialized) return;
    initialized = true;
    bindEvents();
    fillPromptSelect();
    renderBatchTagFilters();
    renderBatch();
  }
  function onTemplates() {
    if (!initialized) fillPromptSelect();
    renderBatchTagFilters();
    if (b.mode === 'view' && b.current) renderBatch();
  }
  function enter() {
    init();
    // 切回大批量页时视口/页头可能变了，重新量一次候选区高度与每页条数
    queueCandLayout();
    if (b.mode === 'list') loadBatches();
    else refreshBatch(true);
  }

  window.BatchUI = {
    enter,
    onTemplates,
    refreshHistory,
    refreshPrompts,
    // 小批量试跑页的「历史」入口：并到统一的历史任务页，只留一套列表与口径。
    showSmallHistory: () => {
      setHistoryScope('small', true);
      if (window.OutfitApp && window.OutfitApp.switchView) window.OutfitApp.switchView('history-view');
    },
    // 供调试/外部刷新使用
    refresh: () => (b.mode === 'list' ? loadBatches() : refreshBatch(false)),
  };
})();
