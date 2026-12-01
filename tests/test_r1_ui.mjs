import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, '..');
const require = createRequire(import.meta.url);
const WcsMsel = require(path.join(ROOT, 'frontend', 'msel.js'));

// ---------------------------------------------------------------------------
// 轻量 DOM / 事件桩（用于驱动真实的 frontend/msel.js 控制器）
// ---------------------------------------------------------------------------
function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (...cls) => cls.forEach(c => set.add(c)),
    remove: (...cls) => cls.forEach(c => set.delete(c)),
    contains: (c) => set.has(c),
    toggle: (c, force) => {
      if (force === undefined) {
        if (set.has(c)) { set.delete(c); return false; }
        set.add(c); return true;
      }
      if (force) set.add(c); else set.delete(c);
      return !!force;
    },
    toArray: () => Array.from(set)
  };
}

function makeEventTarget() {
  const listeners = new Map(); // type -> [{fn, capture}]
  return {
    addEventListener(type, fn, capture = false) {
      const cap = Boolean(capture);
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push({ fn, capture: cap });
    },
    removeEventListener(type, fn, capture = false) {
      const cap = Boolean(capture);
      const arr = listeners.get(type);
      if (!arr) return;
      listeners.set(type, arr.filter(x => !(x.fn === fn && x.capture === cap)));
    },
    dispatchEvent(evt, phaseOnly) {
      const arr = (listeners.get(evt.type) || []).slice();
      for (const entry of arr) {
        if (phaseOnly === 'capture' && !entry.capture) continue;
        if (phaseOnly === 'bubble' && entry.capture) continue;
        if (evt._stopped) break;
        entry.fn.call(this, evt);
      }
    }
  };
}

function makeElement(tag = 'div', id = '') {
  const et = makeEventTarget();
  const el = {
    tagName: tag.toUpperCase(),
    id,
    className: '',
    classList: makeClassList(),
    style: {},
    dataset: {},
    children: [],
    parentNode: null,
    textContent: '',
    value: '',
    checked: false,
    disabled: false,
    type: '',
    scrollTop: 0,
    scrollLeft: 0,
    scrollWidth: 320,
    scrollHeight: 600,
    _html: '',
    _rect: { left: 0, top: 0, right: 320, bottom: 290, width: 320, height: 290 },
    addEventListener: et.addEventListener,
    removeEventListener: et.removeEventListener,
    dispatchEvent: et.dispatchEvent,
    getBoundingClientRect() { return Object.assign({}, el._rect); },
    focus() {},
    contains(other) {
      if (other === el) return true;
      for (const ch of el.children) {
        if (ch.contains && ch.contains(other)) return true;
      }
      return false;
    },
    appendChild(child) {
      child.parentNode = el;
      el.children.push(child);
      return child;
    },
    removeChild(child) {
      el.children = el.children.filter(x => x !== child);
      child.parentNode = null;
      return child;
    },
    closest(sel) {
      if (sel.startsWith('.')) {
        const cls = sel.slice(1);
        if (el.classList.contains(cls) || el.className.split(/\s+/).includes(cls)) return el;
      } else if (sel.startsWith('[data-action=')) {
        const val = sel.match(/="([^"]+)"/)?.[1];
        if (el.getAttribute('data-action') === val) return el;
      }
      return null;
    },
    getAttribute(k) {
      if (k === 'data-key') return el.dataset.key;
      if (k === 'data-findable') return el.dataset.findable;
      if (k === 'data-action') return el.dataset.action;
      return el['_' + k] ?? null;
    },
    querySelectorAll(sel) {
      if (sel === '.msel-item') return el._parsedItems || [];
      if (sel === '.msel-item.in-marquee') return (el._parsedItems || []).filter(i => i.classList.contains('in-marquee'));
      if (sel === 'input[type=checkbox]') return el._parsedCheckboxes || [];
      return [];
    }
  };
  Object.defineProperty(el, 'innerHTML', {
    configurable: true,
    get() { return el._html; },
    set(v) { el._html = String(v || ''); }
  });
  return el;
}

function parseMselListHtml(listEl, rowHeight = 36) {
  const html = listEl.innerHTML;
  const items = [];
  const cbs = [];
  const labelRe = /<label class="([^"]+)" data-key="([^"]+)" data-findable="([01])"[^>]*><input type="checkbox" data-key="([^"]+)"\s*(checked)?\s*(disabled)?>/g;
  let m;
  let idx = 0;
  while ((m = labelRe.exec(html)) !== null) {
    const [, cls, key, findable, cbKey, checked, disabled] = m;
    const item = makeElement('label');
    item.className = cls;
    item.classList = makeClassList(cls.split(/\s+/));
    item.dataset.key = key;
    item.dataset.findable = findable;
    // 基于 listEl.scrollTop 动态算视口矩形，真实模拟滚动后的 getBoundingClientRect()
    const contentTop = idx * rowHeight;
    const contentBottom = contentTop + rowHeight;
    item.getBoundingClientRect = () => ({
      left: listEl._rect.left,
      right: listEl._rect.right,
      top: listEl._rect.top + contentTop - listEl.scrollTop,
      bottom: listEl._rect.top + contentBottom - listEl.scrollTop,
      width: listEl._rect.width,
      height: rowHeight
    });

    const cb = makeElement('input');
    cb.type = 'checkbox';
    cb.dataset.key = cbKey;
    cb.checked = Boolean(checked);
    cb.disabled = Boolean(disabled);
    items.push(item);
    cbs.push(cb);
    idx++;
  }
  listEl._parsedItems = items;
  listEl._parsedCheckboxes = cbs;
  listEl.scrollHeight = Math.max(listEl._rect.height, idx * rowHeight);
}

function createMockHarness() {
  const docTarget = makeEventTarget();
  const doc = {
    addEventListener: docTarget.addEventListener.bind(docTarget),
    removeEventListener: docTarget.removeEventListener.bind(docTarget),
    createElement: (tag) => makeElement(tag),
    dispatchEvent(evt) {
      docTarget.dispatchEvent(evt, 'capture');
      if (!evt._stopped) docTarget.dispatchEvent(evt, 'bubble');
    }
  };

  const rootEl = makeElement('div', 'msel');
  const btnEl = makeElement('button', 'mselBtn');
  const panelEl = makeElement('div', 'mselPanel');
  const textEl = makeElement('span', 'mselText');
  const searchEl = makeElement('input', 'mselSearch');
  const listEl = makeElement('div', 'mselList');
  listEl._rect = { left: 100, top: 100, right: 420, bottom: 390, width: 320, height: 290 };
  const chipsEl = makeElement('div', 'chips');
  const mGroupsEl = makeElement('div', 'mGroups');
  const mFriendsEl = makeElement('div', 'mFriends');
  const mSelectedEl = makeElement('div', 'mSelected');
  const selAllBtn = makeElement('button', 'selAll');
  const selAllGroupsBtn = makeElement('button', 'selAllGroups');
  const selNoneBtn = makeElement('button', 'selNone');
  const warnEl = makeElement('div', 'selWarn');

  rootEl.contains = (t) => t === rootEl || t === btnEl || t === panelEl || t === listEl;

  // 在每次 listEl.innerHTML 被更新时自动重建虚拟行矩形
  let rawHtml = '';
  Object.defineProperty(listEl, 'innerHTML', {
    get() { return rawHtml; },
    set(v) {
      rawHtml = String(v || '');
      parseMselListHtml(listEl);
    }
  });

  const toasts = [];
  const selected = new Map();
  let curAccount = 'wxid_acc_1';

  const ctrl = WcsMsel.createMselController({
    rootEl, btnEl, panelEl, textEl, searchEl, listEl, chipsEl,
    mGroupsEl, mFriendsEl, mSelectedEl, selAllBtn, selAllGroupsBtn, selNoneBtn, warnEl,
    selected,
    toastFn: (msg) => toasts.push(msg),
    getAccountFn: () => curAccount,
    doc
  });

  function makeEvent(type, extra = {}) {
    const evt = Object.assign({
      type,
      button: 0,
      clientX: 0,
      clientY: 0,
      ctrlKey: false,
      metaKey: false,
      altKey: false,
      target: listEl,
      _stopped: false,
      preventDefault() {},
      stopPropagation() { evt._stopped = true; }
    }, extra);
    return evt;
  }

  return {
    doc, rootEl, btnEl, panelEl, textEl, searchEl, listEl, chipsEl,
    mGroupsEl, mFriendsEl, mSelectedEl, selAllBtn, selAllGroupsBtn, selNoneBtn, warnEl,
    selected, toasts, ctrl, makeEvent,
    setAccount: (a) => { curAccount = a; }
  };
}

// ---------------------------------------------------------------------------
// 测试组 1：HTML / CSP 静态完整性
// ---------------------------------------------------------------------------
describe('HTML & CSP static integrity', () => {
  const html = fs.readFileSync(path.join(ROOT, 'frontend', 'index.html'), 'utf8');
  const commonJs = fs.readFileSync(path.join(ROOT, 'frontend', 'common.js'), 'utf8');

  it('preserves strict CSP meta, loads msel.js, and includes required controls without inline onclick', () => {
    assert.match(html, /http-equiv="Content-Security-Policy"[^>]*script-src 'self' 'unsafe-inline'/);
    assert.match(html, /<script src="common\.js"><\/script>\s*<script src="msel\.js"><\/script>/);
    for (const id of ['selAll', 'selAllGroups', 'selNone', 'mselList', 'mselSearch', 'chips', 'selWarn']) {
      assert.ok(html.includes(`id="${id}"`), `missing #${id}`);
    }
    assert.equal(/\sonclick\s*=/i.test(html), false, 'must not introduce inline onclick handlers');
    assert.match(html, /<option value="\$\{escapeHtml\(a\.account\)\}">\$\{escapeHtml\(label\)\}<\/option>/);
    assert.match(commonJs, /err\.status\s*=\s*r\.status/);
    assert.match(commonJs, /err\.data\s*=\s*j/);
  });
});

// ---------------------------------------------------------------------------
// 测试组 2：空搜索渲染、分页加载与 Chips 上限
// ---------------------------------------------------------------------------
describe('Empty search rendering, pagination & chip capping', () => {
  it('renders both groups and first 200 friends on empty query, expands via .msel-more, and caps #chips at MAX_CHIPS', () => {
    const h = createMockHarness();
    const groups = [
      { kind: 'group', username: '1@chatroom', name: '核心群1', member_count: 10, findable: true },
    ];
    const friends = Array.from({ length: 650 }, (_, i) => ({
      kind: 'friend',
      username: `wxid_f_${i}`,
      name: `好友${i}`,
      findable: true,
    }));

    h.ctrl.setContacts(groups, friends, { group_count: 1, friend_count: 650 });
    assert.equal(h.listEl._parsedItems.length, 1 + WcsMsel.FRIEND_PAGE_SIZE);
    assert.ok(h.listEl.innerHTML.includes('msel-more'));

    // 点击「显示更多好友」应再加载 +200
    const moreBtn = makeElement('button');
    moreBtn.classList = makeClassList(['btn', 'msel-more']);
    h.listEl.dispatchEvent(h.makeEvent('click', { target: moreBtn }));
    assert.equal(h.listEl._parsedItems.length, 1 + WcsMsel.FRIEND_PAGE_SIZE * 2);

    // 全选 651 项时，state.selected 与 #mSelected 为精确 651，#chips DOM 截断至 MAX_CHIPS + 汇总胶囊
    h.selAllBtn.dispatchEvent(h.makeEvent('click', { target: h.selAllBtn }));
    assert.equal(h.selected.size, 651);
    assert.equal(h.mSelectedEl.textContent, 651);
    const chipCount = (h.chipsEl.innerHTML.match(/class="chip /g) || []).length;
    assert.equal(chipCount, WcsMsel.MAX_CHIPS + 1);
    assert.ok(h.chipsEl.innerHTML.includes(`还有 ${651 - WcsMsel.MAX_CHIPS} 个已选`));
  });
});

// ---------------------------------------------------------------------------
// 测试组 3：全选 / 全选群 / 清空与不可定位联系人过滤
// ---------------------------------------------------------------------------
describe('Select-All, Select-All-Groups, Clear & Findability exclusion', () => {
  it('selects all matching findable contacts across pages while skipping findable=false', () => {
    const h = createMockHarness();
    const groups = [
      { kind: 'group', username: 'g1@chatroom', name: '可定位群', member_count: 5, findable: true },
      { kind: 'group', username: 'g2@chatroom', name: '不可定位群', member_count: 3, findable: false, findable_reason: '不在会话列表中' },
    ];
    const friends = [
      ...Array.from({ length: 240 }, (_, i) => ({
        kind: 'friend',
        username: `wxid_ok_${i}`,
        name: `可发好友${i}`,
        findable: true,
      })),
      { kind: 'friend', username: 'wxid_bad_1', name: '不可定位好友', findable: false, findable_reason: '不在会话列表中' },
    ];

    h.ctrl.setContacts(groups, friends);

    // 1) 不可定位项应带 disabled 且勾选被拒
    const badCb = h.listEl._parsedCheckboxes.find(c => c.dataset.key === 'group::g2@chatroom');
    assert.equal(badCb.disabled, true);
    badCb.checked = true;
    h.listEl.dispatchEvent(h.makeEvent('change', { target: badCb }));
    assert.equal(h.selected.has('group::g2@chatroom'), false);

    // 2) 全选群：仅选可定位群
    h.selAllGroupsBtn.dispatchEvent(h.makeEvent('click', { target: h.selAllGroupsBtn }));
    assert.equal(h.selected.size, 1);
    assert.ok(h.selected.has('group::g1@chatroom'));
    assert.match(h.toasts.at(-1), /跳过 1 个不可定位群聊/);

    // 3) 清空
    h.selNoneBtn.dispatchEvent(h.makeEvent('click', { target: h.selNoneBtn }));
    assert.equal(h.selected.size, 0);

    // 4) 全选（覆盖未渲染分页里的第 201~240 个好友，同时跳过 2 个不可定位项）
    h.selAllBtn.dispatchEvent(h.makeEvent('click', { target: h.selAllBtn }));
    assert.equal(h.selected.size, 241);
    assert.equal(h.selected.has('group::g2@chatroom'), false);
    assert.equal(h.selected.has('friend::wxid_bad_1'), false);
    assert.match(h.toasts.at(-1), /跳过 2 个不可定位联系人/);

    // 5) 按备注搜索后再全选，仅全选匹配项
    h.selNoneBtn.dispatchEvent(h.makeEvent('click', { target: h.selNoneBtn }));
    h.searchEl.value = 'wxid_ok_12';
    h.searchEl.dispatchEvent(h.makeEvent('input', { target: h.searchEl }));
    h.selAllBtn.dispatchEvent(h.makeEvent('click', { target: h.selAllBtn }));
    // 匹配 wxid_ok_12 以及 wxid_ok_120..129 共 11 项
    assert.equal(h.selected.size, 11);

    // 6) 搜索无匹配群聊时点击「全选群」，不得回退到全部群聊
    h.selNoneBtn.dispatchEvent(h.makeEvent('click', { target: h.selNoneBtn }));
    h.searchEl.value = 'wxid_ok_12';
    h.searchEl.dispatchEvent(h.makeEvent('input', { target: h.searchEl }));
    h.selAllGroupsBtn.dispatchEvent(h.makeEvent('click', { target: h.selAllGroupsBtn }));
    assert.equal(h.selected.size, 0);
    assert.equal(h.toasts.at(-1), '没有可定位的群聊可选');
  });
});

// ---------------------------------------------------------------------------
// 测试组 4：框选（Marquee）几何与交互语义
// ---------------------------------------------------------------------------
describe('Marquee box-selection (框选) geometry & pointer interactions', () => {
  function setupMarqueeFixture() {
    const h = createMockHarness();
    const groups = [
      { kind: 'group', username: 'g1@chatroom', name: '群1', findable: true },
    ];
    const friends = Array.from({ length: 10 }, (_, i) => ({
      kind: 'friend',
      username: `wxid_m_${i}`,
      name: `联系人${i}`,
      findable: i !== 2, // 第 4 行（索引 2 的好友）不可定位
    }));
    h.ctrl.setContacts(groups, friends);
    h.panelEl.classList.add('open');
    h.btnEl.classList.add('open');
    return h;
  }

  it('ignores < 4px movement so normal click remains untouched', () => {
    const h = setupMarqueeFixture();
    h.listEl.dispatchEvent(h.makeEvent('mousedown', { clientX: 120, clientY: 115 }));
    h.doc.dispatchEvent(h.makeEvent('mousemove', { clientX: 122, clientY: 117 }));
    h.doc.dispatchEvent(h.makeEvent('mouseup', { clientX: 122, clientY: 117 }));
    assert.equal(h.selected.size, 0);
    assert.equal(h.listEl.children.length, 0);
  });

  it('selects intersecting findable rows >= 4px, skips unfindable, supports shrink-back & scroll offset', () => {
    const h = setupMarqueeFixture();
    // 行高 36px，listEl.top = 100：
    // row0(group::g1)=0..36, row1(f0)=36..72, row2(f1)=72..108, row3(f2 disabled)=108..144, row4(f3)=144..180
    h.listEl.dispatchEvent(h.makeEvent('mousedown', { clientX: 110, clientY: 110 })); // y=10 (row0)
    // 先拖到 y=160 (clientY=260)，覆盖 row0..row4
    h.doc.dispatchEvent(h.makeEvent('mousemove', { clientX: 250, clientY: 260 }));
    assert.equal(h.selected.size, 4); // row0, row1, row2, row4 (跳过 row3)

    // 松手前缩回至 y=60 (clientY=160)，只剩 row0 与 row1
    h.doc.dispatchEvent(h.makeEvent('mousemove', { clientX: 250, clientY: 160 }));
    h.doc.dispatchEvent(h.makeEvent('mouseup', { clientX: 250, clientY: 160 }));
    assert.deepEqual(Array.from(h.selected.keys()), ['group::g1@chatroom', 'friend::wxid_m_0']);

    // 滚动 scrollTop=120 后再框选：clientY 110..160 -> contentY 130..180 (命中 row4=144..180)
    h.listEl.scrollTop = 120;
    h.listEl.dispatchEvent(h.makeEvent('mousedown', { clientX: 110, clientY: 110 }));
    h.doc.dispatchEvent(h.makeEvent('mousemove', { clientX: 220, clientY: 160 }));
    h.doc.dispatchEvent(h.makeEvent('mouseup', { clientX: 220, clientY: 160 }));
    // 平拖为加选（additive），保留已选的 g1 与 m_0，新增 m_3
    assert.ok(h.selected.has('group::g1@chatroom'));
    assert.ok(h.selected.has('friend::wxid_m_0'));
    assert.ok(h.selected.has('friend::wxid_m_3'));
  });

  it('supports Ctrl toggle, Alt subtract, and prevents outside mouseup click from closing #mselPanel', () => {
    const h = setupMarqueeFixture();
    h.listEl.dispatchEvent(h.makeEvent('mousedown', { clientX: 110, clientY: 110 }));
    h.doc.dispatchEvent(h.makeEvent('mousemove', { clientX: 200, clientY: 150 })); // row0 + row1
    h.doc.dispatchEvent(h.makeEvent('mouseup', { clientX: 200, clientY: 150 }));
    assert.equal(h.selected.size, 2);

    // Ctrl 框选 row1..row2：row1 被反选去掉，row2 被加入
    h.listEl.dispatchEvent(h.makeEvent('mousedown', { clientX: 110, clientY: 145 })); // y=45 (row1)
    h.doc.dispatchEvent(h.makeEvent('mousemove', { clientX: 200, clientY: 185, ctrlKey: true })); // y=85 (row2)
    h.doc.dispatchEvent(h.makeEvent('mouseup', { clientX: 200, clientY: 185, ctrlKey: true }));
    assert.ok(h.selected.has('group::g1@chatroom'));
    assert.equal(h.selected.has('friend::wxid_m_0'), false);
    assert.ok(h.selected.has('friend::wxid_m_1'));

    // Alt 框选 row0，在面板外释放并触发 synthetic click：row0 被减去，且 #mselPanel 保持打开
    const outsideEl = makeElement('div', 'outside');
    h.listEl.dispatchEvent(h.makeEvent('mousedown', { clientX: 110, clientY: 105 }));
    h.doc.dispatchEvent(h.makeEvent('mousemove', { clientX: 500, clientY: 120, altKey: true }));
    h.doc.dispatchEvent(h.makeEvent('mouseup', { clientX: 500, clientY: 120, altKey: true, target: outsideEl }));
    h.doc.dispatchEvent(h.makeEvent('click', { clientX: 500, clientY: 120, target: outsideEl }));

    assert.equal(h.selected.has('group::g1@chatroom'), false);
    assert.ok(h.selected.has('friend::wxid_m_1'));
    assert.equal(h.panelEl.classList.contains('open'), true);
  });
});

// ---------------------------------------------------------------------------
// 测试组 5：重名联系人区分与提交前预检拦截/一键移除
// ---------------------------------------------------------------------------
describe('Duplicate names, preflight validation & invalid target removal', () => {
  it('keeps duplicate-named contacts distinct with username and blocks/cleans invalid targets via #selWarn', async () => {
    const h = createMockHarness();
    const dup1 = { kind: 'friend', username: 'wxid_dup_1', name: '张三', duplicate_name: true, findable: true };
    const dup2 = { kind: 'friend', username: 'wxid_dup_2', name: '张三', duplicate_name: true, findable: true };
    const bad = { kind: 'friend', username: 'wxid_bad', name: '已隐藏', findable: false, findable_reason: '不在当前会话列表中' };

    h.ctrl.setContacts([], [dup1, dup2, bad]);
    h.selected.set(WcsMsel.keyOf(dup1), dup1);
    h.selected.set(WcsMsel.keyOf(dup2), dup2);
    h.selected.set(WcsMsel.keyOf(bad), bad);

    // 1) 本地发现 findable=false 直接拦截
    let apiCalls = 0;
    const pre1 = await WcsMsel.preflightValidateTargets({
      selected: h.selected,
      account: 'acc1',
      apiFn: async () => { apiCalls++; return { ok: true }; }
    });
    assert.equal(pre1.ok, false);
    assert.equal(apiCalls, 0);
    assert.equal(pre1.invalid.length, 1);

    h.ctrl.showWarn(pre1.invalid, pre1.error);
    assert.equal(h.warnEl.style.display, 'block');
    assert.ok(h.warnEl.innerHTML.includes('已隐藏'));

    // 2) 点「移除不可定位目标」后仅剩两个不同 wxid 的张三
    const rmBtn = makeElement('button');
    rmBtn.dataset.action = 'remove-invalid';
    h.warnEl.dispatchEvent(h.makeEvent('click', { target: rmBtn }));
    assert.equal(h.selected.size, 2);
    assert.equal(h.warnEl.style.display, 'none');

    // 3) 服务端校验拦截 -> 再成功放行，并完整保留两个同名目标各自的 username
    const preServerBad = await WcsMsel.preflightValidateTargets({
      selected: h.selected,
      account: 'acc1',
      apiFn: async () => ({
        ok: false,
        summary: 'wxid_dup_2 已离开会话',
        invalid: [{ target: '张三', username: 'wxid_dup_2', reason: '不在会话列表', code: 'NOT_IN_SESSION_LIST' }]
      })
    });
    assert.equal(preServerBad.ok, false);

    const preOk = await WcsMsel.preflightValidateTargets({
      selected: h.selected,
      account: 'acc1',
      apiFn: async (_path, opts) => {
        const body = JSON.parse(opts.body);
        assert.deepEqual(body.targets.map(t => t.username), ['wxid_dup_1', 'wxid_dup_2']);
        return { ok: true, valid: body.targets, invalid: [] };
      }
    });
    assert.equal(preOk.ok, true);
    assert.deepEqual(preOk.validTargets.map(t => t.username), ['wxid_dup_1', 'wxid_dup_2']);
  });
});

// ---------------------------------------------------------------------------
// 测试组 6：onSelectionChange 回调与双微信 DOM 锚点完整性 (v2.0.6)
// ---------------------------------------------------------------------------
describe('onSelectionChange callback & dual-WeChat UI DOM anchors', () => {
  it('invokes onSelectionChange across selectAll, selectAllGroups, marquee drag, checkbox, chip remove, removeInvalid, clearAll', () => {
    const docTarget = makeEventTarget();
    const doc = {
      addEventListener: docTarget.addEventListener.bind(docTarget),
      removeEventListener: docTarget.removeEventListener.bind(docTarget),
      createElement: (tag) => makeElement(tag),
      dispatchEvent(evt) {
        docTarget.dispatchEvent(evt, 'capture');
        if (!evt._stopped) docTarget.dispatchEvent(evt, 'bubble');
      }
    };
    const rootEl = makeElement('div', 'msel');
    const btnEl = makeElement('button', 'mselBtn');
    const panelEl = makeElement('div', 'mselPanel');
    const textEl = makeElement('span', 'mselText');
    const searchEl = makeElement('input', 'mselSearch');
    const listEl = makeElement('div', 'mselList');
    listEl._rect = { left: 100, top: 100, right: 420, bottom: 390, width: 320, height: 290 };
    const chipsEl = makeElement('div', 'chips');
    const mGroupsEl = makeElement('div', 'mGroups');
    const mFriendsEl = makeElement('div', 'mFriends');
    const mSelectedEl = makeElement('div', 'mSelected');
    const selAllBtn = makeElement('button', 'selAll');
    const selAllGroupsBtn = makeElement('button', 'selAllGroups');
    const selNoneBtn = makeElement('button', 'selNone');
    const warnEl = makeElement('div', 'selWarn');
    rootEl.contains = (t) => t === rootEl || t === btnEl || t === panelEl || t === listEl;

    let rawHtml = '';
    Object.defineProperty(listEl, 'innerHTML', {
      get() { return rawHtml; },
      set(v) { rawHtml = String(v || ''); parseMselListHtml(listEl); }
    });

    const selected = new Map();
    const changeSizes = [];
    const ctrl = WcsMsel.createMselController({
      rootEl, btnEl, panelEl, textEl, searchEl, listEl, chipsEl,
      mGroupsEl, mFriendsEl, mSelectedEl, selAllBtn, selAllGroupsBtn, selNoneBtn, warnEl,
      selected,
      toastFn: () => {},
      getAccountFn: () => 'accA',
      onSelectionChange: (selMap) => changeSizes.push(selMap.size),
      doc
    });

    const makeEvent = (type, extra = {}) => Object.assign({
      type, button: 0, clientX: 0, clientY: 0, ctrlKey: false, metaKey: false, altKey: false,
      target: listEl, _stopped: false, preventDefault() {}, stopPropagation() { this._stopped = true; }
    }, extra);

    const g1 = { kind: 'group', username: 'g1@chatroom', name: '群1', findable: true };
    const f1 = { kind: 'friend', username: 'wxid_1', name: '友1', findable: true };
    const f2 = { kind: 'friend', username: 'wxid_2', name: '友2', findable: true };
    ctrl.setContacts([g1], [f1, f2]);
    assert.equal(changeSizes.length, 0);

    // 1) checkbox change
    const cb1 = listEl._parsedCheckboxes.find(c => c.dataset.key === 'friend::wxid_1');
    cb1.checked = true;
    listEl.dispatchEvent(makeEvent('change', { target: cb1 }));
    assert.deepEqual(changeSizes, [1]);

    // 2) selectAllGroups
    selAllGroupsBtn.dispatchEvent(makeEvent('click', { target: selAllGroupsBtn }));
    assert.deepEqual(changeSizes, [1, 2]);

    // 3) clearAll
    selNoneBtn.dispatchEvent(makeEvent('click', { target: selNoneBtn }));
    assert.deepEqual(changeSizes, [1, 2, 0]);

    // 4) marquee < 4px should NOT fire onSelectionChange; >= 4px MUST fire
    listEl.dispatchEvent(makeEvent('mousedown', { clientX: 110, clientY: 110 }));
    doc.dispatchEvent(makeEvent('mousemove', { clientX: 111, clientY: 111 }));
    doc.dispatchEvent(makeEvent('mouseup', { clientX: 111, clientY: 111 }));
    assert.deepEqual(changeSizes, [1, 2, 0]);

    listEl.dispatchEvent(makeEvent('mousedown', { clientX: 110, clientY: 110 }));
    doc.dispatchEvent(makeEvent('mousemove', { clientX: 250, clientY: 165 }));
    doc.dispatchEvent(makeEvent('mouseup', { clientX: 250, clientY: 165 }));
    assert.deepEqual(changeSizes, [1, 2, 0, 2]);

    // 5) chip remove
    const xEl = makeElement('span');
    xEl.classList = makeClassList(['x']);
    xEl.dataset.key = 'group::g1@chatroom';
    chipsEl.dispatchEvent(makeEvent('click', { target: xEl }));
    assert.deepEqual(changeSizes, [1, 2, 0, 2, 1]);

    // 6) selectAll
    selAllBtn.dispatchEvent(makeEvent('click', { target: selAllBtn }));
    assert.deepEqual(changeSizes, [1, 2, 0, 2, 1, 3]);

    // 7) removeInvalid
    const removed = ctrl.removeInvalid([{ username: 'wxid_2' }]);
    assert.equal(removed, 1);
    assert.deepEqual(changeSizes, [1, 2, 0, 2, 1, 3, 2]);
  });

  it('includes v2.0.6 dual-WeChat control DOM anchors in frontend/index.html', () => {
    const html = fs.readFileSync(path.join(ROOT, 'frontend', 'index.html'), 'utf8');
    for (const id of [
      'accountSel', 'instPanel', 'instList', 'startDualBtn', 'startBtn',
      'stopCurBtn', 'acctProgressBox', 'logs', 'saveDualAutoBtn'
    ]) {
      assert.ok(html.includes(`id="${id}"`), `missing #${id}`);
    }
    assert.ok(html.includes('id="autoTargetSummary"'), 'missing #autoTargetSummary');
    assert.ok(html.includes('inst-switch-btn'), 'missing .inst-switch-btn');
    assert.ok(html.includes('inst-stop-btn'), 'missing .inst-stop-btn');
    assert.ok(html.includes('id="selAllFriends"'), 'missing #selAllFriends');
    assert.ok(html.includes('id="mselTabs"'), 'missing #mselTabs');
    assert.ok(html.includes('data-kind="group"') && html.includes('data-kind="friend"'), 'missing group/friend tabs');
    assert.ok(html.includes('id="devModeChk"') && html.includes('id="devPanel"'), 'missing Developer Mode controls');
    assert.ok(html.includes('redactDevText'), 'missing redactDevText PII redactor');
  });

  it('supports selectAllFriends, kind filter tabs (group/friend/all), and distinct .tag.f / .chip.f styling', () => {
    const docTarget = makeEventTarget();
    const doc = {
      addEventListener: docTarget.addEventListener.bind(docTarget),
      removeEventListener: docTarget.removeEventListener.bind(docTarget),
      createElement: (tag) => makeElement(tag),
    };
    const listEl = makeElement('div', 'mselList');
    const chipsEl = makeElement('div', 'chips');
    const selAllBtn = makeElement('button', 'selAll');
    const selAllGroupsBtn = makeElement('button', 'selAllGroups');
    const selAllFriendsBtn = makeElement('button', 'selAllFriends');
    const selNoneBtn = makeElement('button', 'selNone');
    const searchEl = makeElement('input', 'mselSearch');
    const tabAll = makeElement('button'); tabAll.dataset = { kind: 'all' }; tabAll.classList = makeClassList(['msel-tab', 'active']);
    const tabGroup = makeElement('button'); tabGroup.dataset = { kind: 'group' }; tabGroup.classList = makeClassList(['msel-tab']);
    const tabFriend = makeElement('button'); tabFriend.dataset = { kind: 'friend' }; tabFriend.classList = makeClassList(['msel-tab']);
    const cntAll = makeElement('span'); const cntGroup = makeElement('span'); const cntFriend = makeElement('span');
    tabAll.querySelector = () => cntAll;
    tabGroup.querySelector = () => cntGroup;
    tabFriend.querySelector = () => cntFriend;
    const tabsEl = makeElement('div', 'mselTabs');
    tabsEl.querySelectorAll = () => [tabAll, tabGroup, tabFriend];

    const selected = new Map();
    const ctrl = WcsMsel.createMselController({
      listEl, chipsEl, searchEl, selAllBtn, selAllGroupsBtn, selAllFriendsBtn, selNoneBtn, tabsEl,
      selected, toastFn: () => {}, doc
    });
    ctrl.setContacts(
      [{ kind: 'group', username: 'g1@chatroom', name: '测试群1', member_count: 10, findable: true }],
      [
        { kind: 'friend', username: 'wxid_f1', name: '好友A', findable: true },
        { kind: 'friend', username: 'wxid_f2', name: '不可定位好友', findable: false },
        { kind: 'friend', username: 'wxid_f3', name: '好友B', findable: true },
      ]
    );

    assert.equal(cntAll.textContent, '4');
    assert.equal(cntGroup.textContent, '1');
    assert.equal(cntFriend.textContent, '3');
    assert.ok(listEl.innerHTML.includes('class="tag f">私聊</span>'));
    assert.ok(listEl.innerHTML.includes('class="tag g">群 10</span>'));

    // 全选私聊：仅选中 2 个可定位好友，不选群聊和不可定位好友
    selAllFriendsBtn.dispatchEvent({ type: 'click', target: selAllFriendsBtn });
    assert.deepEqual(Array.from(selected.keys()), ['friend::wxid_f1', 'friend::wxid_f3']);
    assert.ok(chipsEl.innerHTML.includes('class="chip f"'));

    // 切到「群聊」标签页：列表仅渲染群聊；再点「全选」应把群聊加选进来
    ctrl.setKindFilter('group');
    assert.equal(ctrl.getKindFilter(), 'group');
    assert.ok(listEl.innerHTML.includes('测试群1'));
    assert.ok(!listEl.innerHTML.includes('好友A'));
    assert.ok(tabGroup.classList.contains('active'));
    assert.ok(!tabAll.classList.contains('active'));

    ctrl.clearAll();
    selAllBtn.dispatchEvent({ type: 'click', target: selAllBtn });
    assert.deepEqual(Array.from(selected.keys()), ['group::g1@chatroom']);

    // 切到「私聊（好友）」标签页：列表仅渲染好友；再点「全选」仅选可定位好友
    ctrl.setKindFilter('friend');
    assert.ok(!listEl.innerHTML.includes('测试群1'));
    assert.ok(listEl.innerHTML.includes('好友A'));
    ctrl.clearAll();
    selAllBtn.dispatchEvent({ type: 'click', target: selAllBtn });
    assert.deepEqual(Array.from(selected.keys()), ['friend::wxid_f1', 'friend::wxid_f3']);
  });
});
