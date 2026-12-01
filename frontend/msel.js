/* ===========================================================================
 *  多选联系人与可查性保障模块（UMD：浏览器 <script src="msel.js"> + Node 测试共用）
 *  ---------------------------------------------------------------------------
 *  提供：
 *    1. 群聊与好友分页渲染（FRIEND_PAGE_SIZE = 200）、大列表 O(1) 查找与事件委托
 *    2. 「全选」「全选群」「清空」及不可定位联系人自动跳过/置灰
 *    3. 鼠标拖拽「框选」（marquee）：>= 4px 阈值、滚动坐标映射、加选/反选/减选、
 *       释放鼠标防误关面板与防 <label> 二次切换
 *    4. 选中目标序列化与提交前预检（buildTargetPayloads / preflightValidateTargets）
 * =========================================================================== */
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.WcsMsel = api;
  }
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  const FRIEND_PAGE_SIZE = 200;
  const MAX_CHIPS = 80;
  const DRAG_THRESHOLD_PX = 4;

  function escapeHtml(s) {
    return (s == null ? '' : String(s)).replace(/[&<>"']/g, function (c) {
      return ({
        '&': '&amp;',
        '<': '&lt;',
        '>': '&gt;',
        '"': '&quot;',
        "'": '&#39;'
      })[c];
    });
  }

  function keyOf(x) {
    if (!x) return 'item::';
    const kind = x.kind || 'item';
    const id = x.username || x.name || '';
    return kind + '::' + id;
  }

  function isFindable(x) {
    return Boolean(x && x.findable !== false);
  }

  function matchesQuery(item, kw) {
    if (!kw) return true;
    const q = String(kw).trim().toLowerCase();
    if (!q) return true;
    const fields = [
      item && item.name,
      item && item.nick_name,
      item && item.remark,
      item && item.alias,
      item && item.username
    ];
    for (let i = 0; i < fields.length; i++) {
      const val = fields[i];
      if (val && String(val).toLowerCase().includes(q)) return true;
    }
    return false;
  }

  function filterContacts(groups, friends, kw) {
    const q = String(kw || '').trim().toLowerCase();
    const gs = (groups || []).filter(function (x) { return matchesQuery(x, q); });
    const fs = (friends || []).filter(function (x) { return matchesQuery(x, q); });
    return { groups: gs, friends: fs };
  }

  function computeMarqueeRect(startPt, curPt, bounds) {
    let left = Math.min(startPt.x, curPt.x);
    let top = Math.min(startPt.y, curPt.y);
    let right = Math.max(startPt.x, curPt.x);
    let bottom = Math.max(startPt.y, curPt.y);
    if (bounds) {
      const maxW = Math.max(0, Number(bounds.width) || 0);
      const maxH = Math.max(0, Number(bounds.height) || 0);
      left = Math.max(0, Math.min(left, maxW));
      right = Math.max(0, Math.min(right, maxW));
      top = Math.max(0, Math.min(top, maxH));
      bottom = Math.max(0, Math.min(bottom, maxH));
    }
    return {
      left: left,
      top: top,
      right: right,
      bottom: bottom,
      width: Math.max(0, right - left),
      height: Math.max(0, bottom - top)
    };
  }

  function rectsIntersect(a, b) {
    if (!a || !b) return false;
    return !(a.right <= b.left || a.left >= b.right || a.bottom <= b.top || a.top >= b.bottom);
  }

  function getItemContentRect(itemEl, listEl) {
    if (!itemEl || !listEl || typeof itemEl.getBoundingClientRect !== 'function' ||
        typeof listEl.getBoundingClientRect !== 'function') {
      return { left: 0, top: 0, right: 0, bottom: 0 };
    }
    const lr = listEl.getBoundingClientRect();
    const ir = itemEl.getBoundingClientRect();
    const sl = listEl.scrollLeft || 0;
    const st = listEl.scrollTop || 0;
    return {
      left: ir.left - lr.left + sl,
      top: ir.top - lr.top + st,
      right: ir.right - lr.left + sl,
      bottom: ir.bottom - lr.top + st
    };
  }

  function applyBoxSelection(baseKeys, hitKeys, mode) {
    const base = baseKeys instanceof Set ? baseKeys : new Set(baseKeys || []);
    const hit = hitKeys instanceof Set ? hitKeys : new Set(hitKeys || []);
    const out = new Set(base);
    if (mode === 'toggle') {
      hit.forEach(function (k) {
        if (out.has(k)) out.delete(k);
        else out.add(k);
      });
      return out;
    }
    if (mode === 'subtract') {
      hit.forEach(function (k) { out.delete(k); });
      return out;
    }
    // 默认 'add'（框选加选）
    hit.forEach(function (k) { out.add(k); });
    return out;
  }

  function selectAllFindable(items, selectedMap) {
    const targetMap = selectedMap instanceof Map ? selectedMap : new Map();
    let selectedCount = 0;
    let newlyAdded = 0;
    let skipped = 0;
    for (let i = 0; i < (items || []).length; i++) {
      const item = items[i];
      if (!isFindable(item)) {
        skipped++;
        continue;
      }
      const k = keyOf(item);
      if (!targetMap.has(k)) newlyAdded++;
      targetMap.set(k, item);
      selectedCount++;
    }
    return {
      added: selectedCount,
      newlyAdded: newlyAdded,
      skipped: skipped,
      selected: targetMap
    };
  }

  function buildTargetPayloads(selectedMap) {
    const validTargets = [];
    const invalidTargets = [];
    const invalidKeys = [];
    const values = selectedMap instanceof Map ? Array.from(selectedMap.values()) : Array.from(selectedMap || []);
    for (let i = 0; i < values.length; i++) {
      const x = values[i];
      if (!x) continue;
      if (!isFindable(x)) {
        const k = keyOf(x);
        invalidKeys.push(k);
        invalidTargets.push({
          key: k,
          target: x.name || x.username || '',
          username: x.username || '',
          reason: x.findable_reason || '不在当前微信会话列表中或缺少可用显示名',
          code: x.has_display_name === false ? 'MISSING_DISPLAY_NAME' : 'NOT_IN_SESSION_LIST'
        });
      } else {
        validTargets.push({
          name: x.name || '',
          username: x.username || '',
          kind: x.kind || ''
        });
      }
    }
    return {
      validTargets: validTargets,
      invalidTargets: invalidTargets,
      invalidKeys: invalidKeys
    };
  }

  async function preflightValidateTargets(opts) {
    const selected = opts && opts.selected;
    const account = opts && opts.account ? String(opts.account) : '';
    const apiFn = opts && opts.apiFn;
    const built = buildTargetPayloads(selected);
    const total = built.validTargets.length + built.invalidTargets.length;
    if (!total) {
      return {
        ok: false,
        empty: true,
        error: '请先选择至少一个目标',
        invalid: [],
        validTargets: []
      };
    }
    if (built.invalidTargets.length > 0) {
      const first = built.invalidTargets[0];
      return {
        ok: false,
        empty: false,
        error: built.invalidTargets.length + ' 个已选联系人不可定位：' + first.target + '（' + first.reason + '）',
        invalid: built.invalidTargets,
        validTargets: built.validTargets
      };
    }
    if (typeof apiFn === 'function') {
      const res = await apiFn('/api/contacts/validate', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ account: account, targets: built.validTargets })
      });
      if (!res || !res.ok) {
        return {
          ok: false,
          empty: false,
          error: (res && res.summary) || '存在不可定位联系人，请先处理',
          invalid: (res && res.invalid) || [],
          validTargets: built.validTargets
        };
      }
      const verified = Array.isArray(res.valid) && res.valid.length
        ? res.valid.map(function (v) {
            return { name: v.name, username: v.username || '', kind: v.kind || '' };
          })
        : built.validTargets;
      return {
        ok: true,
        empty: false,
        error: '',
        invalid: [],
        validTargets: verified
      };
    }
    return {
      ok: true,
      empty: false,
      error: '',
      invalid: [],
      validTargets: built.validTargets
    };
  }

  function itemHtml(x, kind, selectedMap) {
    const key = keyOf(x);
    const escKey = escapeHtml(key);
    const findable = isFindable(x);
    const on = selectedMap && selectedMap.has(key) ? 'checked' : '';
    const disAttr = findable ? '' : 'disabled';
    const cls = 'msel-item' + (findable ? '' : ' disabled');
    const reason = !findable
      ? (x.findable_reason || '不在当前微信会话列表中或缺少可用显示名')
      : (x.duplicate_name ? ('重名联系人（wxid: ' + (x.username || '') + '），将按 wxid 精确发送') : '');
    const titleAttr = reason ? ' title="' + escapeHtml(reason) + '"' : '';
    const tag = kind === 'group'
      ? '<span class="tag g">群 ' + (x.member_count || 0) + '</span>'
      : '<span class="tag f">私聊</span>';
    const dupTag = x.duplicate_name
      ? '<span class="subid">' + escapeHtml(x.username || '') + '</span>'
        + '<span class="tag dup-tag" title="存在重名联系人，将按 wxid 精确发送">重名</span>'
      : '';
    const warnTag = !findable
      ? '<span class="tag warn-tag" title="' + escapeHtml(reason) + '">不可定位</span>'
      : '';
    const nm = escapeHtml(x.name || x.username || '');
    return '<label class="' + cls + '" data-key="' + escKey + '" data-findable="' + (findable ? '1' : '0') + '"' + titleAttr + '>'
      + '<input type="checkbox" data-key="' + escKey + '" ' + on + ' ' + disAttr + '>'
      + '<span class="nm">' + nm + '</span>'
      + dupTag + warnTag + tag
      + '</label>';
  }

  function createMselController(opts) {
    opts = opts || {};
    const doc = opts.doc || (typeof document !== 'undefined' ? document : null);
    const selected = opts.selected instanceof Map ? opts.selected : new Map();
    const toastFn = typeof opts.toastFn === 'function' ? opts.toastFn : function () {};
    const getAccountFn = typeof opts.getAccountFn === 'function' ? opts.getAccountFn : function () { return ''; };
    const onSelectionChange = typeof opts.onSelectionChange === 'function' ? opts.onSelectionChange : null;

    function notifySelectionChange() {
      if (onSelectionChange) {
        try { onSelectionChange(selected); } catch (_) {}
      }
    }

    const mselEl = opts.rootEl;
    const btnEl = opts.btnEl;
    const panelEl = opts.panelEl;
    const textEl = opts.textEl;
    const searchEl = opts.searchEl;
    const listEl = opts.listEl;
    const chipsEl = opts.chipsEl;
    const mGroupsEl = opts.mGroupsEl;
    const mFriendsEl = opts.mFriendsEl;
    const mSelectedEl = opts.mSelectedEl;
    const selAllBtn = opts.selAllBtn;
    const selAllGroupsBtn = opts.selAllGroupsBtn;
    const selAllFriendsBtn = opts.selAllFriendsBtn;
    const selNoneBtn = opts.selNoneBtn;
    const tabsEl = opts.tabsEl;
    const warnEl = opts.warnEl;

    let groups = [];
    let friends = [];
    let byKey = new Map();
    let friendLimit = FRIEND_PAGE_SIZE;
    let kindFilter = 'all';
    let lastInvalid = [];

    let isPointerDown = false;
    let hasDragged = false;
    let justDragged = false;
    let startClientX = 0;
    let startClientY = 0;
    let startPt = { x: 0, y: 0 };
    let baseSelection = new Set();
    let baseItems = new Map();
    let marqueeEl = null;

    function rebuildIndex() {
      byKey = new Map();
      for (let i = 0; i < groups.length; i++) byKey.set(keyOf(groups[i]), groups[i]);
      for (let i = 0; i < friends.length; i++) byKey.set(keyOf(friends[i]), friends[i]);
    }

    function setContacts(newGroups, newFriends, meta) {
      groups = Array.isArray(newGroups) ? newGroups.slice() : [];
      friends = Array.isArray(newFriends) ? newFriends.slice() : [];
      friendLimit = FRIEND_PAGE_SIZE;
      rebuildIndex();
      if (mGroupsEl) mGroupsEl.textContent = (meta && meta.group_count != null) ? meta.group_count : groups.length;
      if (mFriendsEl) mFriendsEl.textContent = (meta && meta.friend_count != null) ? meta.friend_count : friends.length;
      clearWarn();
      renderList();
      renderChips();
    }

    function getFiltered() {
      const kw = searchEl ? searchEl.value : '';
      return filterContacts(groups, friends, kw);
    }

    function updateTabCounts(filtered) {
      if (!tabsEl || typeof tabsEl.querySelectorAll !== 'function') return;
      const gCnt = filtered.groups.length;
      const fCnt = filtered.friends.length;
      const counts = { all: gCnt + fCnt, group: gCnt, friend: fCnt };
      const tabs = tabsEl.querySelectorAll('[data-kind]');
      for (let i = 0; i < tabs.length; i++) {
        const tb = tabs[i];
        const k = tb.dataset ? tb.dataset.kind : (tb.getAttribute && tb.getAttribute('data-kind'));
        const active = k === kindFilter;
        if (tb.classList && typeof tb.classList.toggle === 'function') {
          tb.classList.toggle('active', active);
        }
        if (typeof tb.setAttribute === 'function') {
          tb.setAttribute('aria-selected', active ? 'true' : 'false');
        }
        const cntEl = typeof tb.querySelector === 'function' ? tb.querySelector('.cnt') : null;
        if (cntEl && Object.prototype.hasOwnProperty.call(counts, k)) {
          cntEl.textContent = String(counts[k]);
        }
      }
    }

    function setKindFilter(kind) {
      kindFilter = (kind === 'group' || kind === 'friend') ? kind : 'all';
      friendLimit = FRIEND_PAGE_SIZE;
      renderList();
    }

    function renderList() {
      if (!listEl) return;
      const filtered = getFiltered();
      updateTabCounts(filtered);
      const gs = kindFilter === 'friend' ? [] : filtered.groups;
      const allFs = kindFilter === 'group' ? [] : filtered.friends;
      const fs = allFs.slice(0, friendLimit);
      let html = '';
      if (gs.length) {
        html += '<div class="msel-group g">群聊 · ' + gs.length + '</div>';
        html += gs.map(function (g) { return itemHtml(g, 'group', selected); }).join('');
      }
      if (allFs.length) {
        const more = allFs.length - fs.length;
        html += '<div class="msel-group f">私聊（好友） · ' + allFs.length
          + (more > 0 ? ('（已显示前 ' + fs.length + ' 个）') : '') + '</div>';
        html += fs.map(function (f) { return itemHtml(f, 'friend', selected); }).join('');
        if (more > 0) {
          const step = Math.min(FRIEND_PAGE_SIZE, more);
          html += '<button class="btn msel-more" type="button">显示更多私聊好友（已显示 '
            + fs.length + ' / ' + allFs.length + '，点击加载 +' + step + '）</button>';
        }
      }
      if (!html) {
        const emptyText = kindFilter === 'group'
          ? '没有匹配的群聊'
          : (kindFilter === 'friend' ? '没有匹配的私聊（好友）' : '没有匹配项');
        html = '<div class="msel-empty">' + emptyText + '</div>';
      }
      listEl.innerHTML = html;
    }

    function renderChips() {
      const arr = Array.from(selected.values());
      if (mSelectedEl) mSelectedEl.textContent = arr.length;
      if (textEl) textEl.textContent = arr.length ? ('已选 ' + arr.length + ' 个目标') : '点击选择群聊或私聊好友…';
      if (!chipsEl) return;
      if (!arr.length) {
        chipsEl.innerHTML = '';
        return;
      }
      const shown = arr.slice(0, MAX_CHIPS);
      let html = shown.map(function (x) {
        const k = escapeHtml(keyOf(x));
        const dup = x.duplicate_name && x.username ? ' (' + escapeHtml(x.username) + ')' : '';
        const chipCls = x.kind === 'group' ? 'g' : 'f';
        return '<span class="chip ' + chipCls + '">'
          + escapeHtml(x.name || x.username) + dup
          + ' <span class="x" data-key="' + k + '">×</span></span>';
      }).join('');
      if (arr.length > MAX_CHIPS) {
        html += '<span class="chip more">还有 ' + (arr.length - MAX_CHIPS) + ' 个已选…</span>';
      }
      chipsEl.innerHTML = html;
    }

    function clearWarn() {
      lastInvalid = [];
      if (warnEl) {
        warnEl.style.display = 'none';
        warnEl.innerHTML = '';
      }
    }

    function showWarn(invalidList, title) {
      lastInvalid = Array.isArray(invalidList) ? invalidList.slice() : [];
      if (!warnEl) return;
      if (!lastInvalid.length) {
        clearWarn();
        return;
      }
      const head = escapeHtml(title || ('检测到 ' + lastInvalid.length + ' 个不可定位/存在冲突的目标：'));
      const lines = lastInvalid.slice(0, 6).map(function (it) {
        const nm = escapeHtml(it.target || it.username || '(未知)');
        const rs = escapeHtml(it.reason || it.code || '不可定位');
        return '<li><b>' + nm + '</b>：' + rs + '</li>';
      }).join('');
      const more = lastInvalid.length > 6 ? ('<li>… 另有 ' + (lastInvalid.length - 6) + ' 项</li>') : '';
      warnEl.innerHTML = '<div><b>' + head + '</b></div>'
        + '<ul style="margin:6px 0 8px 18px;padding:0">' + lines + more + '</ul>'
        + '<button class="btn" type="button" data-action="remove-invalid">移除不可定位目标</button>';
      warnEl.style.display = 'block';
    }

    function removeInvalid(invalidList) {
      const list = Array.isArray(invalidList) && invalidList.length ? invalidList : lastInvalid;
      let removed = 0;
      const badUsernames = new Set();
      const badNames = new Set();
      for (let i = 0; i < list.length; i++) {
        const it = list[i];
        if (!it) continue;
        if (it.key && selected.has(it.key)) {
          selected.delete(it.key);
          removed++;
          continue;
        }
        if (it.username) badUsernames.add(String(it.username));
        else if (it.target) badNames.add(String(it.target));
      }
      selected.forEach(function (val, k) {
        if (!isFindable(val)) {
          selected.delete(k);
          removed++;
          return;
        }
        if (val.username && badUsernames.has(String(val.username))) {
          selected.delete(k);
          removed++;
          return;
        }
        if (!val.username && val.name && badNames.has(String(val.name))) {
          selected.delete(k);
          removed++;
        }
      });
      clearWarn();
      renderList();
      renderChips();
      if (removed > 0) {
        notifySelectionChange();
        toastFn('已移除 ' + removed + ' 个不可定位目标');
      }
      return removed;
    }

    function selectAll() {
      const filtered = getFiltered();
      const pool = kindFilter === 'group'
        ? filtered.groups
        : (kindFilter === 'friend' ? filtered.friends : filtered.groups.concat(filtered.friends));
      const res = selectAllFindable(pool, selected);
      renderList();
      renderChips();
      clearWarn();
      notifySelectionChange();
      if (res.added === 0) {
        toastFn('没有可定位的联系人可选');
      } else if (res.skipped > 0) {
        toastFn('已全选 ' + res.added + ' 个可定位目标（跳过 ' + res.skipped + ' 个不可定位联系人）');
      } else {
        toastFn('已全选 ' + res.added + ' 个可定位目标');
      }
      return res;
    }

    function selectAllGroups() {
      const filtered = getFiltered();
      const pool = filtered.groups;
      const res = selectAllFindable(pool, selected);
      renderList();
      renderChips();
      clearWarn();
      notifySelectionChange();
      if (res.added === 0) {
        toastFn('没有可定位的群聊可选');
      } else if (res.skipped > 0) {
        toastFn('已全选 ' + res.added + ' 个可定位群聊（跳过 ' + res.skipped + ' 个不可定位群聊）');
      } else {
        toastFn('已全选 ' + res.added + ' 个可定位群聊');
      }
      return res;
    }

    function selectAllFriends() {
      const filtered = getFiltered();
      const pool = filtered.friends;
      const res = selectAllFindable(pool, selected);
      renderList();
      renderChips();
      clearWarn();
      notifySelectionChange();
      if (res.added === 0) {
        toastFn('没有可定位的私聊（好友）可选');
      } else if (res.skipped > 0) {
        toastFn('已全选 ' + res.added + ' 个可定位私聊（跳过 ' + res.skipped + ' 个不可定位好友）');
      } else {
        toastFn('已全选 ' + res.added + ' 个可定位私聊（好友）');
      }
      return res;
    }

    function clearAll() {
      selected.clear();
      clearWarn();
      renderList();
      renderChips();
      notifySelectionChange();
    }

    function onDocumentMouseMove(e) {
      if (!isPointerDown || !listEl) return;
      const dx = e.clientX - startClientX;
      const dy = e.clientY - startClientY;
      if (!hasDragged) {
        if (Math.hypot(dx, dy) < DRAG_THRESHOLD_PX) return;
        hasDragged = true;
        baseSelection = new Set(selected.keys());
        baseItems = new Map(selected);
        if (listEl.classList) listEl.classList.add('dragging');
        if (doc && typeof doc.createElement === 'function') {
          marqueeEl = doc.createElement('div');
          marqueeEl.className = 'msel-marquee';
          listEl.appendChild(marqueeEl);
        }
      }

      const lr = typeof listEl.getBoundingClientRect === 'function'
        ? listEl.getBoundingClientRect()
        : { left: 0, top: 0, width: 0, height: 0 };
      const curPt = {
        x: e.clientX - lr.left + (listEl.scrollLeft || 0),
        y: e.clientY - lr.top + (listEl.scrollTop || 0)
      };
      const bounds = {
        width: Math.max(listEl.scrollWidth || 0, lr.width || 0),
        height: Math.max(listEl.scrollHeight || 0, lr.height || 0)
      };
      const mRect = computeMarqueeRect(startPt, curPt, bounds);
      if (marqueeEl && marqueeEl.style) {
        marqueeEl.style.left = mRect.left + 'px';
        marqueeEl.style.top = mRect.top + 'px';
        marqueeEl.style.width = Math.max(2, mRect.width) + 'px';
        marqueeEl.style.height = Math.max(2, mRect.height) + 'px';
      }

      const mode = (e.ctrlKey || e.metaKey) ? 'toggle' : (e.altKey ? 'subtract' : 'add');
      const hitKeys = new Set();
      const itemNodes = typeof listEl.querySelectorAll === 'function'
        ? listEl.querySelectorAll('.msel-item')
        : [];
      for (let i = 0; i < itemNodes.length; i++) {
        const it = itemNodes[i];
        const k = it.dataset ? it.dataset.key : (it.getAttribute && it.getAttribute('data-key'));
        const fFlag = it.dataset ? it.dataset.findable : (it.getAttribute && it.getAttribute('data-findable'));
        const findable = fFlag !== '0';
        if (!k || !findable) continue;
        const ir = getItemContentRect(it, listEl);
        const hit = rectsIntersect(mRect, ir);
        if (it.classList) it.classList.toggle('in-marquee', hit);
        if (hit) hitKeys.add(k);
      }

      const nextSet = applyBoxSelection(baseSelection, hitKeys, mode);
      selected.clear();
      nextSet.forEach(function (k) {
        const obj = byKey.get(k) || baseItems.get(k);
        if (obj && isFindable(obj)) selected.set(k, obj);
      });

      const cbs = typeof listEl.querySelectorAll === 'function'
        ? listEl.querySelectorAll('input[type=checkbox]')
        : [];
      for (let i = 0; i < cbs.length; i++) {
        const cb = cbs[i];
        if (cb.disabled) continue;
        const ck = cb.dataset ? cb.dataset.key : (cb.getAttribute && cb.getAttribute('data-key'));
        cb.checked = selected.has(ck);
      }
    }

    function onDocumentMouseUp() {
      if (!isPointerDown) return;
      isPointerDown = false;
      if (doc && doc.removeEventListener) {
        doc.removeEventListener('mousemove', onDocumentMouseMove);
        doc.removeEventListener('mouseup', onDocumentMouseUp);
      }
      if (listEl && listEl.classList) listEl.classList.remove('dragging');
      if (marqueeEl && marqueeEl.parentNode) {
        marqueeEl.parentNode.removeChild(marqueeEl);
      }
      marqueeEl = null;
      if (listEl && typeof listEl.querySelectorAll === 'function') {
        const items = listEl.querySelectorAll('.msel-item.in-marquee');
        for (let i = 0; i < items.length; i++) {
          if (items[i].classList) items[i].classList.remove('in-marquee');
        }
      }
      if (hasDragged) {
        hasDragged = false;
        justDragged = true;
        setTimeout(function () { justDragged = false; }, 0);
        renderChips();
        clearWarn();
        notifySelectionChange();
      }
    }

    function bindEvents() {
      if (btnEl && panelEl && btnEl.addEventListener) {
        btnEl.addEventListener('click', function () {
          panelEl.classList.toggle('open');
          btnEl.classList.toggle('open');
          if (panelEl.classList.contains('open') && searchEl && searchEl.focus) {
            searchEl.focus();
          }
        });
      }

      if (doc && doc.addEventListener) {
        doc.addEventListener('click', function (e) {
          if (justDragged) {
            justDragged = false;
            if (e && e.preventDefault) e.preventDefault();
            if (e && e.stopPropagation) e.stopPropagation();
          }
        }, true);

        doc.addEventListener('click', function (e) {
          if (mselEl && typeof mselEl.contains === 'function' && !mselEl.contains(e.target)) {
            if (panelEl && panelEl.classList) panelEl.classList.remove('open');
            if (btnEl && btnEl.classList) btnEl.classList.remove('open');
          }
        });
      }

      if (searchEl && searchEl.addEventListener) {
        searchEl.addEventListener('input', function () {
          friendLimit = FRIEND_PAGE_SIZE;
          renderList();
        });
      }

      if (selAllBtn && selAllBtn.addEventListener) {
        selAllBtn.addEventListener('click', selectAll);
      }
      if (selAllGroupsBtn && selAllGroupsBtn.addEventListener) {
        selAllGroupsBtn.addEventListener('click', selectAllGroups);
      }
      if (selAllFriendsBtn && selAllFriendsBtn.addEventListener) {
        selAllFriendsBtn.addEventListener('click', selectAllFriends);
      }
      if (selNoneBtn && selNoneBtn.addEventListener) {
        selNoneBtn.addEventListener('click', clearAll);
      }
      if (tabsEl && tabsEl.addEventListener) {
        tabsEl.addEventListener('click', function (e) {
          const target = e && e.target;
          const btn = target && typeof target.closest === 'function'
            ? target.closest('[data-kind]')
            : (target && target.dataset && target.dataset.kind ? target : null);
          if (!btn) return;
          const k = btn.dataset ? btn.dataset.kind : (btn.getAttribute && btn.getAttribute('data-kind'));
          if (k) setKindFilter(k);
        });
      }

      if (listEl && listEl.addEventListener) {
        listEl.addEventListener('change', function (e) {
          const cb = e && e.target;
          if (!cb || cb.type !== 'checkbox') return;
          const key = cb.dataset ? cb.dataset.key : (cb.getAttribute && cb.getAttribute('data-key'));
          const obj = byKey.get(key);
          if (!obj || !isFindable(obj)) {
            cb.checked = false;
            if (key) selected.delete(key);
            toastFn((obj && obj.findable_reason) || '该联系人不可定位，无法选择');
            return;
          }
          if (cb.checked) selected.set(key, obj);
          else selected.delete(key);
          clearWarn();
          renderChips();
          notifySelectionChange();
        });

        listEl.addEventListener('click', function (e) {
          const target = e && e.target;
          const moreBtn = target && typeof target.closest === 'function'
            ? target.closest('.msel-more')
            : (target && target.classList && target.classList.contains('msel-more') ? target : null);
          if (moreBtn) {
            friendLimit += FRIEND_PAGE_SIZE;
            renderList();
          }
        });

        listEl.addEventListener('mousedown', function (e) {
          if (e && e.button !== undefined && e.button !== 0) return;
          const target = e && e.target;
          if (target && typeof target.closest === 'function' && target.closest('button, a, .msel-more')) {
            return;
          }
          const lr = typeof listEl.getBoundingClientRect === 'function'
            ? listEl.getBoundingClientRect()
            : { left: 0, top: 0 };
          isPointerDown = true;
          hasDragged = false;
          startClientX = e.clientX;
          startClientY = e.clientY;
          startPt = {
            x: e.clientX - lr.left + (listEl.scrollLeft || 0),
            y: e.clientY - lr.top + (listEl.scrollTop || 0)
          };
          if (doc && doc.addEventListener) {
            doc.addEventListener('mousemove', onDocumentMouseMove);
            doc.addEventListener('mouseup', onDocumentMouseUp);
          }
        });
      }

      if (chipsEl && chipsEl.addEventListener) {
        chipsEl.addEventListener('click', function (e) {
          const target = e && e.target;
          const xEl = target && typeof target.closest === 'function'
            ? target.closest('.x')
            : (target && target.classList && target.classList.contains('x') ? target : null);
          if (!xEl) return;
          const key = xEl.dataset ? xEl.dataset.key : (xEl.getAttribute && xEl.getAttribute('data-key'));
          if (key) selected.delete(key);
          clearWarn();
          renderChips();
          renderList();
          notifySelectionChange();
        });
      }

      if (warnEl && warnEl.addEventListener) {
        warnEl.addEventListener('click', function (e) {
          const target = e && e.target;
          const btn = target && typeof target.closest === 'function'
            ? target.closest('[data-action="remove-invalid"]')
            : (target && target.getAttribute && target.getAttribute('data-action') === 'remove-invalid' ? target : null);
          if (btn) removeInvalid();
        });
      }
    }

    bindEvents();

    return {
      setContacts: setContacts,
      renderList: renderList,
      renderChips: renderChips,
      selectAll: selectAll,
      selectAllGroups: selectAllGroups,
      selectAllFriends: selectAllFriends,
      setKindFilter: setKindFilter,
      getKindFilter: function () { return kindFilter; },
      clearAll: clearAll,
      showWarn: showWarn,
      clearWarn: clearWarn,
      removeInvalid: removeInvalid,
      getSelectedTargets: function () { return buildTargetPayloads(selected); },
      getFriendLimit: function () { return friendLimit; },
      getAccount: getAccountFn
    };
  }

  return {
    FRIEND_PAGE_SIZE: FRIEND_PAGE_SIZE,
    MAX_CHIPS: MAX_CHIPS,
    DRAG_THRESHOLD_PX: DRAG_THRESHOLD_PX,
    escapeHtml: escapeHtml,
    keyOf: keyOf,
    isFindable: isFindable,
    matchesQuery: matchesQuery,
    filterContacts: filterContacts,
    computeMarqueeRect: computeMarqueeRect,
    rectsIntersect: rectsIntersect,
    getItemContentRect: getItemContentRect,
    applyBoxSelection: applyBoxSelection,
    selectAllFindable: selectAllFindable,
    buildTargetPayloads: buildTargetPayloads,
    preflightValidateTargets: preflightValidateTargets,
    itemHtml: itemHtml,
    createMselController: createMselController
  };
});
