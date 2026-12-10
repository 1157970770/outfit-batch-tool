/* 人物库切换（小批量 / 大批量 / 视频库三处共用）
 *
 * 人物库是模板视频的分库维度：A = 秦磊（历史库），B/C/D… = 后续新增的人物。
 * 一个批次/一次小批量只能属于一个人物库（后端强制，混库直接 400）。
 *
 * 这里只做三件事：
 *   1) 保存操作人员当前选中的库（localStorage，跨页面/刷新保持）；
 *   2) 把后端下发的 personas（名称、顺序、停用态、每个库的候选数）渲染成胶囊按钮；
 *   3) 提供 onChange 回调，让各页自己去重新拉候选 / 重新筛列表。
 *
 * 人物库的「新建 / 改名 / 排序 / 停用」不在本文件里，只由视频库页的管理员面板调用接口。
 */
(function () {
  'use strict';
  const STORE_KEY = 'outfit_persona';
  const listeners = new Set();
  let personas = [];
  let counts = {};
  let defaultId = '';
  let enabled = false;

  function cleanId(value) {
    const text = String(value == null ? '' : value).trim().toUpperCase();
    return /^[A-Z]$/.test(text) ? text : '';
  }

  function readStored() {
    try { return cleanId(window.localStorage.getItem(STORE_KEY)); } catch (_) { return ''; }
  }

  function writeStored(id) {
    try { window.localStorage.setItem(STORE_KEY, id); } catch (_) { /* 隐身模式等拿不到存储时忽略 */ }
  }

  function normalize(raw) {
    const list = [];
    for (const item of Array.isArray(raw) ? raw : []) {
      if (!item || typeof item !== 'object') continue;
      const id = cleanId(item.id);
      if (!id) continue;
      list.push({
        id,
        name: String(item.name || '').trim(),
        active: item.active !== false,
        locked: !!item.locked,
      });
    }
    return list;
  }

  /* 后端 bootstrap（service）与视频库 snapshot 用的是同一套字段，两处都吃。 */
  function apply(payload) {
    if (!payload || typeof payload !== 'object') return false;
    const next = normalize(payload.personas);
    // 老服务端没有 personas → 不显示切换器，一切行为保持原样
    enabled = next.length > 0 && payload.persona_enabled !== false;
    personas = next;
    counts = payload.persona_counts && typeof payload.persona_counts === 'object'
      ? payload.persona_counts : {};
    defaultId = cleanId(payload.default_persona) || (personas.length ? personas[0].id : '');
    return enabled;
  }

  function list() { return personas.slice(); }
  function isEnabled() { return enabled && personas.length > 0; }
  function get(id) {
    const pid = cleanId(id);
    return personas.find((item) => item.id === pid) || null;
  }
  function activeList() { return personas.filter((item) => item.active); }
  function current() {
    const stored = readStored();
    const active = activeList();
    if (stored && active.some((item) => item.id === stored)) return stored;
    const dflt = cleanId(defaultId);
    if (dflt && active.some((item) => item.id === dflt)) return dflt;
    return active.length ? active[0].id : '';
  }
  function label(id) {
    const item = get(id);
    if (!item) return '';
    return item.name || `人物 ${item.id}`;
  }
  function chipLabel(id) {
    const item = get(id);
    if (!item) return String(id || '');
    return `${item.id} · ${item.name || '未命名'}`;
  }
  function countsFor(id) {
    const value = counts[cleanId(id)];
    return value && typeof value === 'object' ? value : {};
  }
  function isAdmin() {
    const app = window.OutfitApp;
    const user = app && app.state ? app.state.user : null;
    return !!(user && user.role === 'admin');
  }

  function set(id, opts) {
    const pid = cleanId(id);
    if (!pid) return current();
    writeStored(pid);
    if (!opts || opts.notify !== false) {
      for (const fn of listeners) { try { fn(pid); } catch (err) { console.error(err); } }
    }
    return pid;
  }

  function onChange(fn) {
    if (typeof fn !== 'function') return () => {};
    listeners.add(fn);
    return () => listeners.delete(fn);
  }

  /* 胶囊式切换器。container 为空则跳过（页面没放这个容器时不影响其它逻辑）。
     opts: { value, disabled, includeInactive, onChange(pid) } */
  function render(container, opts) {
    const box = typeof container === 'string' ? document.getElementById(container) : container;
    if (!box) return;
    box.replaceChildren();
    box.classList.toggle('hidden', !isEnabled());
    if (!isEnabled()) return;
    const options = opts || {};
    const selected = cleanId(options.value) || current();
    const wrap = document.createElement('div');
    wrap.className = 'persona-chips';
    for (const item of personas) {
      if (!item.active && !options.includeInactive) continue;
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'persona-chip';
      btn.dataset.persona = item.id;
      btn.classList.toggle('is-on', item.id === selected);
      if (!item.active) btn.classList.add('is-off');
      if (options.disabled) {
        btn.disabled = true;
        btn.title = options.disabledHint || '当前批次已冻结人物库，要换人物请新建批次。';
      } else if (!item.active) {
        btn.disabled = true;
        btn.title = '该人物库已停用，不能用于新任务/新批次。';
      }
      const badge = document.createElement('b');
      badge.className = 'persona-badge';
      badge.textContent = item.id;
      const name = document.createElement('span');
      name.className = 'persona-name';
      name.textContent = item.name || '未命名';
      btn.append(badge, name);
      const count = Number(countsFor(item.id).candidates || 0);
      if (count > 0 || item.active) {
        const num = document.createElement('span');
        num.className = 'persona-count';
        num.textContent = count ? `${count} 条` : '空库';
        num.title = count ? `${count} 个可生成视频（已上传云端）` : '这个人物库还没有视频';
        btn.append(num);
      }
      if (!item.active) {
        const off = document.createElement('span');
        off.className = 'persona-off';
        off.textContent = '已停用';
        btn.append(off);
      } else {
        btn.addEventListener('click', () => {
          if (!item.active) return;
          set(item.id);
          render(box, { ...options, value: item.id });
          if (typeof options.onChange === 'function') options.onChange(item.id);
        });
      }
      wrap.append(btn);
    }
    box.append(wrap);
  }

  /* 下拉版（视频库筛选 / 上传弹窗）：includeAll 时插一项「全部人物」。 */
  function fillSelect(select, opts) {
    const node = typeof select === 'string' ? document.getElementById(select) : select;
    if (!node) return;
    const options = opts || {};
    const wanted = cleanId(options.value) || current();
    node.replaceChildren();
    if (options.includeAll) {
      const all = document.createElement('option');
      all.value = '';
      all.textContent = options.allLabel || '全部人物';
      node.append(all);
    }
    for (const item of personas) {
      if (!item.active && !options.includeInactive) continue;
      const option = document.createElement('option');
      option.value = item.id;
      const count = Number(countsFor(item.id).candidates || 0);
      option.textContent = `${item.id} · ${item.name || '未命名'}${item.active ? '' : '（已停用）'}${count ? ` · ${count} 条` : ''}`;
      option.disabled = !!options.disableInactive && !item.active;
      node.append(option);
    }
    if (options.includeAll && !wanted) node.value = '';
    else if (wanted && get(wanted)) node.value = wanted;
    else node.value = node.options.length ? node.options[0].value : '';
    node.classList.toggle('hidden', !isEnabled());
    return node.value;
  }

  window.PersonaUI = {
    apply, current, set, onChange, list, activeList, get, label, chipLabel,
    countsFor, isEnabled, isAdmin, render, fillSelect, cleanId,
  };
})();
