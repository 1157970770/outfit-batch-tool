/* ============================================================
   自由视频 tab（通用 wan3.0）
   ------------------------------------------------------------
   · 选项（模式 / 分辨率 / 比例 / 时长 / 上限）全部来自
     /api/bootstrap 的 service.videogen，前端不复制官方规则。
   · 参考图走 /api/uploads（拿 upload_id）；参考视频走 /api/videogen/upload
     （原始字节流，单文件最大 100MB）；参考音频不再现场上传，改为从
     「参考音源库」（/api/audio-refs，由管理页维护）里挑（2026-12-11）。
   · 生成在服务端独立队列里跑，这里只轮询记录；离开页面不影响出片。
   ============================================================ */
(function () {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const POLL_MS = 4000;
  const IMG_SUFFIX = /\.(jpe?g|png|webp|bmp)$/i;
  const VIDEO_SUFFIX = /\.(mp4|mov|m4v)$/i;
  const AUDIO_SUFFIX = /\.(wav|mp3)$/i;
  const ACTIVE_STATUSES = ['排队中', '生成中'];

  const state = {
    bound: false,
    options: null,
    images: [],   // { upload_id, name, preview, size_mb }
    videos: [],   // { upload_id, name, size_mb, duration }
    audios: [],   // { ref_id, name, size_mb, url }   ← 音源库条目
    audioRefs: [],// 音源库列表（/api/audio-refs）
    audioRefsLoaded: false,
    tasks: [],
    historyShown: 8,
    timer: null,
    uploading: 0,
    submitting: false,
    durationBeforeLock: 5,
  };

  // ------------------------------------------------------------ 小工具

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  }

  function api(path, options) {
    if (window.OutfitApp && window.OutfitApp.api) return window.OutfitApp.api(path, options);
    throw new Error('页面脚本未加载完成，请刷新后重试。');
  }

  function toast(text) {
    if (window.OutfitApp && window.OutfitApp.toast) window.OutfitApp.toast(text);
  }

  function isAdmin() {
    const user = window.OutfitApp && window.OutfitApp.state && window.OutfitApp.state.user;
    return !!(user && user.role === 'admin');
  }

  function showError(text) {
    const box = $('vg-error');
    if (!box) return;
    if (!text) { box.textContent = ''; box.classList.add('hidden'); return; }
    box.textContent = text;
    box.classList.remove('hidden');
  }

  function fmtTime(text) {
    if (!text) return '';
    const date = new Date(String(text).replace(' ', 'T'));
    if (Number.isNaN(date.getTime())) return String(text);
    const pad = (n) => String(n).padStart(2, '0');
    return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
  }

  function badgeClass(status) {
    if (status === '排队中') return 'is-wait';
    if (status === '生成中') return 'is-run';
    if (status === '已完成') return 'is-ok';
    if (status === '部分完成' || status === '已取消') return 'is-warn';
    return 'is-bad';
  }

  function readAsDataURL(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || ''));
      reader.onerror = () => reject(new Error(`读取「${file.name}」失败，请重新选择。`));
      reader.readAsDataURL(file);
    });
  }

  function fmtSize(mb) {
    const value = Number(mb);
    if (!value) return '';
    return value >= 1 ? `${value.toFixed(1)} MB` : `${Math.round(value * 1024)} KB`;
  }

  // ------------------------------------------------------------ 选项

  function limits() {
    const spec = modelSpec();
    return (spec && spec.limits) || (state.options && state.options.limits) || {};
  }

  // 当前选中的模型能力（下拉没建好时回落到第一个 / 顶层 limits）。
  function modelSpec() {
    const options = state.options || {};
    const list = options.models || [];
    const select = $('vg-model');
    const value = (select && select.value)
      || (options.defaults && options.defaults.model)
      || (list[0] && list[0].value)
      || '';
    return list.find((item) => item.value === value) || list[0] || null;
  }

  function supports(key) {
    const spec = modelSpec();
    return !!(spec && spec.supports && spec.supports[key]);
  }

  function hintText() {
    const options = state.options || {};
    const spec = modelSpec() || {};
    const lim = limits();
    const parts = [];
    const total = Number(lim.video_max_seconds) || 0;
    const io = Number(lim.video_input_plus_output) || 0;
    if (io) parts.push(`参考视频 + 输出合计最多 ${io} 秒`);
    else if (total) parts.push(`参考视频合计最多 ${total} 秒`);
    parts.push(`一条最多 ${lim.max_count || 4} 个分镜（分别计费）。`);
    if (spec.supports && !spec.supports.seed) parts.push('这个模型不支持随机种子 / 反向提示词。');
    if (options.cos_enabled === false) {
      parts.push('未启用 COS：只能传参考图（走 Base64）；参考视频 / 音频需要 COS。');
    }
    return parts.join(' ');
  }

  function applyOptions(options) {
    state.options = options || null;
    const submit = $('vg-submit');
    if (!options) {
      $('vg-hint').textContent = '视频配置读取失败，请刷新页面重试。';
      if (submit) submit.disabled = true;
      return;
    }

    const modelSelect = $('vg-model');
    const hasModelList = !!(options.models && options.models.length);
    const models = hasModelList
      ? options.models
      : [{ value: (options.defaults && options.defaults.model) || 'wan3.0-video',
           label: options.model || 'Wan 3.0', limits: options.limits,
           hint: '服务端未下发模型列表：多半是后台进程还在跑旧代码，重启服务后再刷新本页。',
           supports: { seed: true, negative_prompt: true, prompt_extend: true } }];
    modelSelect.replaceChildren();
    models.forEach((item) => {
      const option = new Option(item.label || item.value, item.value);
      if (item.hint) option.title = item.hint;
      modelSelect.append(option);
    });
    modelSelect.value = (options.defaults && options.defaults.model) || models[0].value;

    const mode = $('vg-mode');
    mode.replaceChildren();
    (options.modes || []).forEach((item) => mode.append(new Option(item.label || item.value, item.value)));

    const resolution = $('vg-resolution');
    resolution.replaceChildren();
    (options.resolutions || []).forEach((item) => resolution.append(new Option(item.label || item.value, item.value)));

    const ratio = $('vg-ratio');
    ratio.replaceChildren();
    (options.ratios || []).forEach((item) => ratio.append(new Option(item.label || item.value, item.value)));

    fillDurationInput();

    const maxCount = Math.max(1, Math.min(8, Number(limits().max_count) || 4));
    const count = $('vg-count');
    count.replaceChildren();
    for (let i = 1; i <= maxCount; i += 1) count.append(new Option(`${i} 条`, String(i)));

    const defaults = options.defaults || {};
    if (defaults.mode) mode.value = defaults.mode;
    if (defaults.resolution) resolution.value = defaults.resolution;
    if (defaults.ratio) ratio.value = defaults.ratio;
    const duration = $('vg-duration');
    if (duration && defaults.duration != null) duration.value = String(defaults.duration);
    count.value = String(defaults.count || 1);
    $('vg-audio').checked = !!defaults.audio;
    $('vg-prompt-extend').checked = defaults.prompt_extend !== false;
    $('vg-watermark').checked = !!defaults.watermark;

    const configured = !!options.configured;
    submit.disabled = !configured;
    $('vg-hint').textContent = configured
      ? hintText()
      : (options.reason || '自由视频未配置：检查 server/config.json 的 wan.api_key / wan.model。');
    if (!configured) showError(options.reason || '');
    applyModelUi();
    syncMode();
  }

  // 时长范围（2026-12-11）：由服务端按模型下发，前端只做数字输入 + 夹取，
  // 不再维护「每模型有哪些选项」的写死列表。
  function durationSpec() {
    const spec = modelSpec() || {};
    const info = spec.duration || {};
    // 服务端还没下发 duration（旧进程未重启）时按模型官方上限兜底；
    // 正常情况一律以 models[].duration 为准。
    const fallbackMax = spec.value === 'happywan' ? 45 : 30;
    return {
      min: Number(info.min) || 2,
      max: Number(info.max) || fallbackMax,
      def: Number(info.default) || 5,
      auto: info.auto_value == null ? -1 : Number(info.auto_value),
    };
  }

  // 数字输入框随模型切换：更新 min/max、夹取旧值、刷新提示文案。
  function fillDurationInput() {
    const input = $('vg-duration');
    if (!input) return;
    const range = durationSpec();
    input.min = String(range.min);
    input.max = String(range.max);
    input.step = '1';
    const happywan = (modelSpec() || {}).value === 'happywan';
    const hint = $('vg-duration-hint');
    if (hint) {
      hint.textContent = happywan
        ? `可填 ${range.min}–${range.max} 的整数；-1 = 自动（模型决定时长）`
        : `可填 ${range.min}–${range.max} 的整数；-1 = 自动（视频编辑智能时长）`;
    }
    let value = Number(input.value);
    if (!Number.isFinite(value) || value === 0) value = range.def;
    if (value !== range.auto) value = Math.min(Math.max(value, range.min), range.max);
    input.value = String(value);
    applyDurationUi();
  }

  // HappyWan 视频编辑固定自动时长（官方要求 -1），其它情况允许手动填。
  function applyDurationUi() {
    const input = $('vg-duration');
    if (!input) return;
    const happywan = (modelSpec() || {}).value === 'happywan';
    const mode = ($('vg-mode') || {}).value;
    const editing = mode === 'edit' || (mode === 'auto' && state.videos.length > 0);
    if (happywan && editing) {
      if (!input.disabled) state.durationBeforeLock = Number(input.value);
      input.value = String(durationSpec().auto);
      input.disabled = true;
      input.title = 'HappyWan 视频编辑固定智能时长';
      if ($('vg-duration-hint')) $('vg-duration-hint').textContent = 'HappyWan 视频编辑固定智能时长（-1）';
    } else {
      input.disabled = false;
      input.title = '';
      if (input.value === String(durationSpec().auto) && state.durationBeforeLock) {
        input.value = String(state.durationBeforeLock);
      }
    }
  }

  // 提交前把输入框读成整数；空值用默认值，越界直接拦下。
  function readDuration() {
    const input = $('vg-duration');
    const range = durationSpec();
    const text = input ? String(input.value).trim() : '';
    const value = text === '' ? range.def : Number(text);
    if (!Number.isInteger(value)) throw new Error('时长需要填写整数。');
    if (value === range.auto) return value;
    if (value < range.min || value > range.max) {
      throw new Error(`时长需在 ${range.min}–${range.max} 秒之间；-1 表示自动时长。`);
    }
    return value;
  }

  // 模型能力映射到控件：不支持的能力直接禁用/清空，避免用户白填。
  function applyModelUi() {
    const spec = modelSpec() || {};
    const lim = limits();
    const hint = $('vg-model-hint');
    // 服务端已按 50 张下发（2026-12-08 重启后生效），这里不再做旧文案替换与调试前缀。
    if (hint) hint.textContent = String(spec.hint || '');

    if ($('vg-image-limit')) {
      const cap = Number(lim.max_images) || 50;
      const official = Number(lim.max_images_official) || cap;
      // 标签只写本页上限，官方更小的额度放 title，避免被误读成“只能传 10 张”
      $('vg-image-limit').textContent = `最多 ${cap} 张`;
      $('vg-image-limit').title = official < cap
        ? `${spec.label} 官方上限 ${official} 张，超出会由 API 拒绝`
        : `${spec.label} 上限 ${cap} 张`;
    }
    if ($('vg-video-limit')) {
      const total = Number(lim.video_max_seconds) || 0;
      const seg = total ? `，合计 ≤${total} 秒` : '';
      $('vg-video-limit').textContent = `≤${lim.max_videos || 5} 段${seg}`;
    }
    if ($('vg-audio-limit')) $('vg-audio-limit').textContent = `≤${lim.max_audios || 5} 段`;

    const prompt = $('vg-prompt');
    prompt.maxLength = Number(lim.prompt_limit) || 20000;

    const negative = $('vg-negative');
    const supportsNegative = supports('negative_prompt');
    negative.disabled = !supportsNegative;
    negative.placeholder = supportsNegative
      ? '不希望出现的内容，例如：模糊、文字、多余手指'
      : '这个模型不支持反向提示词';
    if (!supportsNegative) negative.value = '';

    const seed = $('vg-seed');
    const supportsSeed = supports('seed');
    seed.disabled = !supportsSeed;
    if (!supportsSeed) {
      seed.value = '';
      seed.placeholder = '这个模型不支持种子';
    } else {
      seed.placeholder = '随机';
    }

    const extend = $('vg-prompt-extend');
    const supportsExtend = supports('prompt_extend');
    extend.disabled = !supportsExtend;
    if (!supportsExtend) extend.checked = false;

    updateCount();
    if (state.options && state.options.configured) {
      $('vg-hint').textContent = hintText();
    }
  }

  function onModelChange() {
    fillDurationInput();
    applyModelUi();
    syncMode();
  }

  async function ensureOptions() {
    if (state.options) return;
    const appState = window.OutfitApp && window.OutfitApp.state;
    const cached = appState && appState.service && appState.service.videogen;
    if (cached) { applyOptions(cached); return; }
    try {
      const boot = await api('/api/bootstrap');
      applyOptions((boot.service && boot.service.videogen) || null);
    } catch (err) {
      applyOptions(null);
      showError(err && err.message ? err.message : '视频配置读取失败。');
    }
  }

  // 「自动」在有参考视频时按编辑走，所以 adaptive 只在确定是编辑时才可选。
  // HappyWan 的编辑链路官方要求固定「跟随参考视频比例」+「智能时长」。
  function syncMode() {
    const mode = $('vg-mode');
    const ratio = $('vg-ratio');
    const duration = $('vg-duration');
    if (!mode || !ratio) return;
    const choice = mode.value;
    const hasVideo = state.videos.length > 0;
    const editing = choice === 'edit' || (choice === 'auto' && hasVideo);
    const happywan = (modelSpec() || {}).value === 'happywan';

    const adaptive = Array.from(ratio.options).find((item) => item.value === 'adaptive');
    if (adaptive) adaptive.disabled = !editing;
    Array.from(ratio.options).forEach((item) => {
      item.disabled = item === adaptive ? !editing : (happywan && editing);
    });
    if (!editing && ratio.value === 'adaptive') ratio.value = '16:9';
    if (happywan && editing) ratio.value = 'adaptive';

    if (duration) applyDurationUi();

    const spec = ((state.options || {}).modes || []).find((item) => item.value === choice);
    $('vg-hint').textContent = state.options && state.options.configured
      ? `${spec && spec.hint ? spec.hint + '。' : ''}${hintText()}`
      : ($('vg-hint').textContent || '');
  }

  // ------------------------------------------------------------ 参考图

  function renderImages() {
    const host = $('vg-refs');
    host.replaceChildren();
    state.images.forEach((item, index) => {
      const box = el('div', 'vg-ref');
      const img = el('img', 'vg-ref-thumb');
      img.src = item.preview;
      img.alt = item.name || `参考图 ${index + 1}`;
      const badge = el('span', 'vg-ref-index', `图${index + 1}`);
      const remove = el('button', 'vg-ref-remove', '×');
      remove.type = 'button';
      remove.title = '移除这张参考图';
      remove.addEventListener('click', () => {
        state.images.splice(index, 1);
        renderImages();
        syncMode();
      });
      box.append(img, badge, remove, el('span', 'vg-ref-name', item.name || ''));
      host.append(box);
    });
    if (state.uploading > 0) host.append(el('span', 'muted', `上传中…（${state.uploading}）`));
  }

  async function addImages(files) {
    const list = Array.from(files || []);
    if (!list.length) return;
    const limit = Math.max(1, Number(limits().max_images) || 10);
    const room = limit - state.images.length - state.uploading;
    if (room <= 0) { showError(`参考图最多 ${limit} 张，先移除几张再添加。`); return; }
    showError('');
    const accepted = list.slice(0, room);
    if (list.length > room) showError(`参考图最多 ${limit} 张，已忽略多出的 ${list.length - room} 张。`);
    const maxMb = Number(limits().image_max_mb) || 20;

    for (const file of accepted) {
      if (!IMG_SUFFIX.test(file.name || '')) {
        showError(`「${file.name}」不是支持的图片格式（JPG / PNG / WebP / BMP）。`);
        continue;
      }
      if (file.size > maxMb * 1024 * 1024) {
        showError(`「${file.name}」超过 ${maxMb}MB，请压缩后再传。`);
        continue;
      }
      state.uploading += 1;
      renderImages();
      try {
        const dataUrl = await readAsDataURL(file);
        const data = await api('/api/uploads', {
          method: 'POST',
          body: JSON.stringify({ filename: file.name, data: dataUrl }),
        });
        state.images.push({
          upload_id: data.upload_id,
          name: data.name || file.name,
          preview: dataUrl,
          size_mb: data.size_mb,
        });
      } catch (err) {
        showError(err && err.message ? err.message : `「${file.name}」上传失败。`);
      } finally {
        state.uploading -= 1;
        renderImages();
      }
    }
  }

  // ------------------------------------------------------------ 参考视频/音频

  function refList(key) {
    return key === 'video' ? state.videos : state.audios;
  }

  function renderRefFiles(kind) {
    const host = $(kind === 'video' ? 'vg-video-list' : 'vg-audio-list');
    if (!host) return;
    host.replaceChildren();
    refList(kind).forEach((item, index) => {
      const row = el('div', 'vg-file');
      row.append(el('span', 'vg-file-name', `${kind === 'video' ? '视频' : '音频'}${index + 1} · ${item.name || ''}`));
      const meta = [item.duration ? `${Number(item.duration).toFixed(1)}s` : '', fmtSize(item.size_mb)].filter(Boolean).join(' · ');
      if (meta) row.append(el('span', 'vg-file-meta', meta));
      if (kind === 'audio' && item.url) {
        // 音源库条目自带现签 URL：列表里直接试听，不必先跑一遍生成。
        const play = el('a', 'vg-file-play', '试听');
        play.href = item.url;
        play.target = '_blank';
        play.rel = 'noopener noreferrer';
        row.append(play);
      }
      const remove = el('button', 'vg-file-drop', '移除');
      remove.type = 'button';
      remove.addEventListener('click', () => {
        refList(kind).splice(index, 1);
        renderRefFiles(kind);
        syncMode();
      });
      row.append(remove);
      host.append(row);
    });
    if (state.uploading > 0) host.append(el('span', 'muted', `上传中…（${state.uploading}）`));
  }

  // 原始字节流上传：不能用 OutfitApp.api（它会强制 JSON Content-Type）。
  async function uploadRef(file, kind) {
    const headers = {
      'X-Kind': kind,
      'X-File-Name': encodeURIComponent(file.name || ''),
    };
    const res = await fetch('/api/videogen/upload', {
      method: 'POST',
      credentials: 'same-origin',
      headers,
      body: file,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const err = new Error(data.error || `上传失败（${res.status}）`);
      err.status = res.status;
      throw err;
    }
    return data.upload;
  }

  async function addRefFiles(files, kind) {
    const list = Array.from(files || []);
    if (!list.length) return;
    const isVideo = kind === 'video';
    const max = Number(isVideo ? limits().max_videos : limits().max_audios) || 5;
    const maxMb = Number(isVideo ? limits().video_max_mb : limits().audio_max_mb) || (isVideo ? 100 : 15);
    const suffixRe = isVideo ? VIDEO_SUFFIX : AUDIO_SUFFIX;
    const current = refList(kind);
    const room = max - current.length - state.uploading;
    if (room <= 0) { showError(`参考${isVideo ? '视频' : '音频'}最多 ${max} 段，先移除再添加。`); return; }
    showError('');
    const accepted = list.slice(0, room);
    if (list.length > room) showError(`参考${isVideo ? '视频' : '音频'}最多 ${max} 段，已忽略多出的 ${list.length - room} 段。`);

    for (const file of accepted) {
      if (!suffixRe.test(file.name || '')) {
        showError(isVideo ? '参考视频只支持 mp4 / mov / m4v。' : '参考音频只支持 wav / mp3。');
        continue;
      }
      if (file.size > maxMb * 1024 * 1024) {
        showError(`「${file.name}」超过 ${maxMb}MB 上限。`);
        continue;
      }
      state.uploading += 1;
      renderRefFiles(kind);
      try {
        const item = await uploadRef(file, kind);
        current.push(item);
      } catch (err) {
        showError(err && err.message ? err.message : `「${file.name}」上传失败。`);
      } finally {
        state.uploading -= 1;
        renderRefFiles(kind);
        syncMode();
      }
    }
  }

  // ------------------------------------------------------------ 参考音源库
  // 参考音频不再现场上传（2026-12-11）：统一从「管理 → 参考音源库」维护的
  // 公共素材里挑，任务里只存 ref_id，Key/名称由服务端现查。

  async function loadAudioRefs(force) {
    if (state.audioRefsLoaded && !force) return;
    const appState = window.OutfitApp && window.OutfitApp.state;
    const cached = appState && appState.service && appState.service.audio_refs;
    if (Array.isArray(cached)) {
      state.audioRefs = cached;
      state.audioRefsLoaded = true;
      renderAudioOptions();
      return;
    }
    try {
      const data = await api('/api/audio-refs');
      state.audioRefs = (data && data.items) || [];
      state.audioRefsLoaded = true;
    } catch (err) {
      $('vg-audio-hint').textContent = (err && err.message) || '音源库读取失败，请刷新页面重试。';
    }
    renderAudioOptions();
  }

  function renderAudioOptions() {
    const select = $('vg-audio-select');
    const add = $('vg-audio-add');
    if (!select) return;
    const chosen = new Set(state.audios.map((item) => item.ref_id));
    select.replaceChildren();
    if (!state.audioRefs.length) {
      select.append(new Option('音源库还没有音频', ''));
      if (add) add.disabled = true;
      $('vg-audio-hint').textContent = '音源库为空：请管理员到「管理 → 参考音源库」上传，再回来选。';
      return;
    }
    if (add) add.disabled = false;
    $('vg-audio-hint').textContent = `共 ${state.audioRefs.length} 段可选；选好后点「加入」。`;
    select.append(new Option('选择音源…', ''));
    state.audioRefs.forEach((item) => {
      const taken = chosen.has(item.id);
      const label = `${item.name || item.filename || item.id}${taken ? '（已加入）' : ''}`;
      const option = new Option(label, item.id);
      option.disabled = taken;
      select.append(option);
    });
  }

  function addLibraryAudio() {
    const select = $('vg-audio-select');
    const refId = select && select.value;
    if (!refId) { showError('先在音源库里选一段音频，再点「加入」。'); return; }
    const item = state.audioRefs.find((row) => row.id === refId);
    if (!item) { showError('所选音源已不存在，请刷新页面后重选。'); return; }
    const max = Number(limits().max_audios) || 5;
    if (state.audios.length >= max) { showError(`参考音频最多 ${max} 段，先移除再添加。`); return; }
    if (state.audios.some((row) => row.ref_id === refId)) { showError('这段音源已经在列表里了。'); return; }
    showError('');
    state.audios.push({
      ref_id: item.id,
      name: item.name || item.filename || '',
      size_mb: Number(item.size || 0) / 1024 / 1024,
      url: item.url || '',
    });
    select.value = '';
    renderAudioOptions();
    renderRefFiles('audio');
  }

  function playAudioRef() {
    const select = $('vg-audio-select');
    const refId = select && select.value;
    if (!refId) { showError('先在音源库里选一段音频再试听。'); return; }
    const item = state.audioRefs.find((row) => row.id === refId);
    const player = $('vg-audio-player');
    if (!item || !item.url || !player) {
      showError('这段音源暂时没有可播放的地址（多半是未启用 COS）。');
      return;
    }
    player.src = item.url;
    player.classList.remove('hidden');
    const playing = player.play();
    if (playing && playing.catch) playing.catch(() => showError('浏览器拦截了播放，请再点一次「试听」。'));
  }

  // ------------------------------------------------------------ 提交

  function updateCount() {
    const limit = Number(limits().prompt_limit) || 20000;
    $('vg-prompt-count').textContent = `${$('vg-prompt').value.length} / ${limit}`;
  }

  async function submit() {
    if (state.submitting) return;
    const prompt = $('vg-prompt').value.trim();
    if (!prompt) { showError('先写提示词再生成。'); $('vg-prompt').focus(); return; }
    if (!state.options || !state.options.configured) {
      showError((state.options && state.options.reason) || '自由视频未配置。');
      return;
    }
    if (state.uploading > 0) { showError('素材还在上传，等上传完成再提交。'); return; }
    if (state.options.cos_enabled === false && (state.videos.length || state.audios.length)) {
      showError('参考视频 / 音频需要开启 COS（官方不支持 Base64）；可以先只传参考图。');
      return;
    }

    let durationValue;
    try {
      durationValue = readDuration();
    } catch (err) {
      showError(err && err.message ? err.message : '时长填写不正确。');
      return;
    }

    const seedText = $('vg-seed').value.trim();
    const payload = {
      model: $('vg-model').value,
      prompt,
      negative_prompt: supports('negative_prompt') ? $('vg-negative').value.trim() : '',
      mode: $('vg-mode').value,
      resolution: $('vg-resolution').value,
      ratio: $('vg-ratio').value,
      duration: durationValue,
      count: Number($('vg-count').value) || 1,
      seed: supports('seed') && seedText !== '' ? Number(seedText) : null,
      audio: $('vg-audio').checked,
      prompt_extend: supports('prompt_extend') && $('vg-prompt-extend').checked,
      watermark: $('vg-watermark').checked,
      upload_ids: state.images.map((item) => item.upload_id),
      video_ids: state.videos.map((item) => item.upload_id),
      // 参考音频统一走音源库：只传 ref_id，服务端现查 Key 并拷进任务目录，
      // 避免客户端伪造 COS 路径（2026-12-11）。
      audio_ref_ids: state.audios.map((item) => item.ref_id),
    };

    state.submitting = true;
    const button = $('vg-submit');
    button.disabled = true;
    button.textContent = '提交中…';
    showError('');
    try {
      const data = await api('/api/videogen/tasks', {
        method: 'POST',
        body: JSON.stringify(payload),
      });
      state.images = [];
      renderImages();
      toast(data.task && data.task.active ? '已提交，正在生成…' : '已提交');
      await refresh();
    } catch (err) {
      showError(err && err.message ? err.message : '提交失败，请重试。');
    } finally {
      state.submitting = false;
      button.textContent = '开始生成';
      button.disabled = !(state.options && state.options.configured);
    }
  }

  function clearComposer() {
    $('vg-prompt').value = '';
    $('vg-negative').value = '';
    $('vg-seed').value = '';
    state.images = [];
    state.videos = [];
    state.audios = [];
    renderImages();
    renderRefFiles('video');
    renderRefFiles('audio');
    renderAudioOptions();
    updateCount();
    syncMode();
    showError('');
  }

  // ------------------------------------------------------------ 记录

  function modeLabel(value) {
    const spec = ((state.options || {}).modes || []).find((item) => item.value === value);
    return spec ? spec.label : (value || '');
  }

  // 记录分区（2026-12-11）：进行中的排最上面单独一组，已结束的归「历史」，
  // 历史默认只铺最近几条，剩下的点「展开更早」再放出来。
  function renderTaskGroup(title, shown, total) {
    const box = el('section', 'vg-group');
    const head = el('div', 'vg-group-head');
    head.append(el('h3', '', title));
    head.append(el('span', 'muted', `${total} 条`));
    box.append(head);
    shown.forEach((task) => box.append(renderTask(task)));
    return box;
  }

  function renderTasks() {
    const host = $('vg-tasks');
    if (!host) return;
    host.replaceChildren();
    const tasks = state.tasks || [];
    $('vg-empty').classList.toggle('hidden', tasks.length > 0);
    const active = tasks.filter((task) => task.active);
    const history = tasks.filter((task) => !task.active);
    $('vg-status').textContent = active.length
      ? `${active.length} 个进行中 · 共 ${tasks.length} 条`
      : (tasks.length ? `共 ${tasks.length} 条记录` : '');
    if (active.length) {
      const box = renderTaskGroup('生产中', active, active.length);
      box.classList.add('is-active');
      host.append(box);
    }
    if (history.length) {
      const shown = history.slice(0, state.historyShown);
      host.append(renderTaskGroup('历史', shown, history.length));
      const rest = history.length - shown.length;
      if (rest > 0) {
        const more = el('button', 'quiet vg-more', `展开更早的 ${rest} 条`);
        more.type = 'button';
        more.addEventListener('click', () => {
          state.historyShown += 20;
          renderTasks();
        });
        const wrap = el('div', 'vg-more-wrap');
        wrap.append(more);
        host.append(wrap);
      }
    }
  }

  function renderTask(task) {
    const admin = isAdmin();
    const card = el('article', 'vg-task');

    const head = el('div', 'vg-task-head');
    head.append(el('span', `vg-badge ${badgeClass(task.status)}`, task.status || ''));
    head.append(el('span', 'vg-task-time', fmtTime(task.created_at)));
    if (task.progress) head.append(el('span', 'muted', `${task.progress} 条`));
    if (admin && task.owner) head.append(el('span', 'muted', task.owner));
    card.append(head);

    card.append(el('p', 'vg-task-prompt', task.prompt || ''));

    const modelItem = ((state.options || {}).models || []).find((item) => item.value === task.model);
    const metaParts = [
      modelItem ? modelItem.label : (task.model || ''),
      modeLabel(task.mode_choice) || task.mode,
      task.resolution,
      task.ratio,
      task.duration === -1 ? '时长自动' : (task.duration ? `${task.duration} 秒` : ''),
      `共 ${task.count || 1} 条`,
      task.seed != null && task.seed !== -1 ? `seed ${task.seed}` : '',
      task.audio ? '带配音' : '',
      task.prompt_extend ? '扩写' : '',
      task.watermark ? '水印' : '',
    ].filter(Boolean);
    card.append(el('div', 'vg-task-meta', metaParts.join(' · ')));

    const refs = task.refs || {};
    const chips = [];
    ['images', 'videos', 'audios'].forEach((kind) => {
      (refs[kind] || []).forEach((ref) => {
        const label = kind === 'images' ? `图${ref.index}` : kind === 'videos' ? `视频${ref.index}` : `音频${ref.index}`;
        const link = el('a', '', label);
        link.href = ref.url;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        link.title = ref.name || label;
        chips.push(link);
      });
    });
    if (chips.length) {
      const box = el('div', 'vg-refs-inline');
      chips.forEach((chip) => box.append(chip));
      card.append(box);
    }

    const shots = el('div', 'vg-shots');
    (task.shots || []).forEach((shot) => {
      const box = el('div', 'vg-shot');
      if (shot.url) {
        const video = el('video');
        video.controls = true;
        video.preload = 'metadata';
        video.playsInline = true;
        video.src = shot.url;
        box.append(video);
        const bar = el('div', 'vg-shot-bar');
        bar.append(el('span', '', `第 ${shot.index} 条${shot.seconds ? ` · ${shot.seconds}s` : ''}`));
        const link = el('a', '', '下载');
        link.href = shot.download_url;
        bar.append(link);
        box.append(bar);
      } else {
        const holder = el('div', 'vg-shot-placeholder');
        holder.append(el('strong', '', `第 ${shot.index} 条`));
        holder.append(el('span', '', shot.status || ''));
        if (shot.error) holder.append(el('span', 'vg-shot-error', shot.error));
        box.append(holder);
      }
      shots.append(box);
    });
    if (shots.childElementCount) card.append(shots);

    if (task.message && task.status !== '已完成') {
      card.append(el('p', 'muted', task.message));
    }

    const actions = el('div', 'vg-task-actions');
    if (task.active) {
      const cancel = el('button', 'quiet', task.cancel_requested ? '正在取消…' : '取消');
      cancel.type = 'button';
      cancel.disabled = !!task.cancel_requested;
      cancel.addEventListener('click', () => doCancel(task, cancel));
      actions.append(cancel);
    } else {
      const remove = el('button', 'quiet', '删除记录');
      remove.type = 'button';
      remove.addEventListener('click', () => doDelete(task, remove));
      actions.append(remove);
    }
    card.append(actions);
    return card;
  }

  async function doCancel(task, button) {
    if (!window.confirm('取消这个任务？已经提交到云端的那一条无法撤回，仍会计费。')) return;
    button.disabled = true;
    try {
      await api(`/api/videogen/tasks/${task.id}/cancel`, { method: 'POST' });
      toast('已请求取消');
      await refresh();
    } catch (err) {
      showError(err && err.message ? err.message : '取消失败。');
      button.disabled = false;
    }
  }

  async function doDelete(task, button) {
    if (!window.confirm('删除这条记录和本机成品视频？云端任务不受影响。')) return;
    button.disabled = true;
    try {
      await api(`/api/videogen/tasks/${task.id}`, { method: 'DELETE' });
      toast('已删除');
      await refresh();
    } catch (err) {
      showError(err && err.message ? err.message : '删除失败。');
      button.disabled = false;
    }
  }

  async function refresh() {
    try {
      const data = await api('/api/videogen/tasks?limit=60');
      state.tasks = data.items || [];
      if (data.configured === false && state.options) {
        state.options = Object.assign({}, state.options, { configured: false, reason: data.reason || '' });
        $('vg-submit').disabled = true;
        $('vg-hint').textContent = data.reason || '自由视频未配置。';
      }
      renderTasks();
      schedule();
    } catch (err) {
      $('vg-status').textContent = '记录刷新失败';
      showError(err && err.message ? err.message : '记录刷新失败。');
    }
  }

  // 只在本页可见且确实有任务在跑时轮询；切走就停，回来由 enter() 拉起。
  function schedule() {
    window.clearTimeout(state.timer);
    state.timer = null;
    const view = $('videogen-view');
    if (!view || !view.classList.contains('active-view')) return;
    if (!(state.tasks || []).some((task) => task.active)) return;
    state.timer = window.setTimeout(refresh, POLL_MS);
  }

  // ------------------------------------------------------------ 绑定

  function bind() {
    if (state.bound) return;
    state.bound = true;

    $('vg-prompt').addEventListener('input', updateCount);
    $('vg-model').addEventListener('change', onModelChange);
    $('vg-mode').addEventListener('change', syncMode);
    $('vg-files').addEventListener('change', (event) => {
      addImages(event.target.files);
      event.target.value = '';
    });
    $('vg-videos').addEventListener('change', (event) => {
      addRefFiles(event.target.files, 'video');
      event.target.value = '';
    });
    // 参考音频：从音源库「选 + 加入」，不再有文件选择框。
    if ($('vg-audio-add')) $('vg-audio-add').addEventListener('click', addLibraryAudio);
    if ($('vg-audio-play')) $('vg-audio-play').addEventListener('click', playAudioRef);

    const drop = document.querySelector('.vg-drop');
    if (drop) {
      ['dragenter', 'dragover'].forEach((name) => drop.addEventListener(name, (event) => {
        event.preventDefault();
        drop.classList.add('drag');
      }));
      ['dragleave', 'dragend'].forEach((name) => drop.addEventListener(name, () => drop.classList.remove('drag')));
      drop.addEventListener('drop', (event) => {
        event.preventDefault();
        drop.classList.remove('drag');
        if (event.dataTransfer && event.dataTransfer.files) addImages(event.dataTransfer.files);
      });
    }

    $('vg-submit').addEventListener('click', submit);
    $('vg-clear').addEventListener('click', clearComposer);
    $('vg-refresh').addEventListener('click', refresh);

    updateCount();
  }

  // 版面兜底（2026-12-08）：浏览器若还缓存着旧版 videogen.css，三列会按内容
  // 定宽（“视频编辑”比“9:16 竖屏”长，列宽就一列比一列窄），模型下拉也会铺满
  // 整行。这里用内联样式把关系钉死，不依赖 CSS 是否命中缓存；新 CSS 下这些值与
  // 样式表一致，等于重复设置一次，没有副作用。
  function normalizeLayout() {
    document.querySelectorAll('.vg-grid-3').forEach((grid) => {
      grid.style.display = 'flex';
      grid.style.flexWrap = 'wrap';
      grid.style.gap = '10px';
      Array.from(grid.children).forEach((field) => {
        field.style.flex = '1 1 0';
        field.style.minWidth = '0';
      });
      grid.querySelectorAll('select, input').forEach((control) => {
        control.style.width = '100%';
        control.style.boxSizing = 'border-box';
        control.style.height = '36px';
        control.style.padding = '0 10px';
        control.style.lineHeight = 'normal';
      });
    });
    const modelField = document.querySelector('.vg-field-model');
    if (modelField) {
      modelField.style.display = 'grid';
      modelField.style.gridTemplateColumns = 'minmax(0, 1fr)';
      modelField.style.alignItems = 'start';
      modelField.style.gap = '6px';
      const modelSelect = modelField.querySelector('select');
      if (modelSelect) {
        modelSelect.style.width = '100%';
        modelSelect.style.maxWidth = '320px';
        modelSelect.style.height = '36px';
        modelSelect.style.padding = '0 10px';
        modelSelect.style.lineHeight = 'normal';
        modelSelect.style.boxSizing = 'border-box';
      }
    }
    const modelRow = document.querySelector('.vg-model-row');
    if (modelRow) modelRow.style.overflow = 'visible';
    const modelHint = $('vg-model-hint');
    if (modelHint) {
      modelHint.style.margin = '0';
      modelHint.style.maxWidth = '100%';
      modelHint.style.whiteSpace = 'normal';
      modelHint.style.overflowWrap = 'normal';
      modelHint.style.lineHeight = '1.5';
    }
  }

  function enter() {
    bind();
    ensureOptions();
    normalizeLayout();
    loadAudioRefs();
    if (!state.tasks.length) updateCount();
    refresh();
  }

  window.VideoGenUI = {
    enter,
    refresh,
    leave: schedule,
  };
})();
