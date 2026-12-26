/* ===========================================================================
 *  公共脚本：主界面与设置页共用
 *  ---------------------------------------------------------------------------
 *  这里放「两页都要用」的底层能力：环境解析、API 调用、toast、转义、
 *  以及**设置面板的渲染与采集**（设置页是它的主战场，主界面也可能用到）。
 *
 *  设计约定：
 *  - 不依赖任何页面的具体 DOM（除了 toast 节点，取不到就静默降级）
 *  - 不引入框架：保持和原项目一致的零依赖风格
 * =========================================================================== */

/* ---------- 环境 ---------- */
// Electron 模式由 preload 注入 __WCS__（含服务端口与 token）；
// 浏览器模式（python backend/server.py）下 __WCS__ 不存在，走同源 + 不校验。
const WCS = window.__WCS__ || null;
const API_BASE = (WCS && WCS.baseUrl) ? WCS.baseUrl : '';
const API_TOKEN = (WCS && WCS.token) ? WCS.token : '';

/* ---------- 小工具 ---------- */
function $(id){ return document.getElementById(id); }

function escapeHtml(s){
  return (s == null ? '' : String(s)).replace(/[&<>"']/g,
    c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function toast(msg){
  const t = $('toast');
  if(!t) return;                       // 页面没放 toast 节点时静默降级
  t.textContent = msg;
  t.classList.add('show');
  clearTimeout(t._h);
  t._h = setTimeout(() => t.classList.remove('show'), 2400);
}

async function api(path, opts){
  opts = opts || {};
  const headers = Object.assign({}, opts.headers || {});
  if(API_TOKEN) headers['X-Token'] = API_TOKEN;
  const r = await fetch(API_BASE + path, Object.assign({}, opts, {headers}));
  const j = await r.json().catch(() => ({}));
  if(!r.ok){
    const err = new Error(j.error || ('HTTP ' + r.status));
    err.status = r.status;
    err.data = j;
    throw err;
  }
  return j;
}

/* 周一到周日（设置页的「投放日」勾选用，主界面预览也会用） */
const WEEKDAYS = [['mon','周一'],['tue','周二'],['wed','周三'],['thu','周四'],
                  ['fri','周五'],['sat','周六'],['sun','周日']];

/* ---------- 深/浅色液态玻璃主题 ---------- */
function getSavedTheme(){
  try{
    const saved = typeof localStorage !== 'undefined' ? localStorage.getItem('wcs_theme') : '';
    if(saved === 'dark' || saved === 'light') return saved;
  }catch(_){}
  try{
    if(typeof window !== 'undefined' && typeof window.matchMedia === 'function'){
      if(window.matchMedia('(prefers-color-scheme: light)').matches) return 'light';
    }
  }catch(_){}
  return 'dark';
}

function applyTheme(theme, persist){
  const t = theme === 'light' ? 'light' : 'dark';
  try{
    if(typeof document !== 'undefined' && document.documentElement && typeof document.documentElement.setAttribute === 'function'){
      document.documentElement.setAttribute('data-theme', t);
    }
  }catch(_){}
  try{
    if(persist !== false && typeof localStorage !== 'undefined') localStorage.setItem('wcs_theme', t);
  }catch(_){}
  try{
    if(typeof document !== 'undefined' && typeof document.querySelectorAll === 'function'){
      document.querySelectorAll('[data-theme-toggle]').forEach(btn => {
        btn.textContent = t === 'light' ? '☾ 深色玻璃' : '☀ 浅色玻璃';
        btn.setAttribute('aria-pressed', t === 'light' ? 'true' : 'false');
        btn.setAttribute('title', t === 'light' ? '切换到深色夜景玻璃模式' : '切换到浅色日光玻璃模式');
      });
    }
  }catch(_){}
  return t;
}

function toggleTheme(){
  let cur = 'dark';
  try{
    if(typeof document !== 'undefined' && document.documentElement && typeof document.documentElement.getAttribute === 'function'){
      cur = document.documentElement.getAttribute('data-theme') || getSavedTheme();
    }
  }catch(_){}
  return applyTheme(cur === 'light' ? 'dark' : 'light');
}

(function initTheme(){
  applyTheme(getSavedTheme());
  try{
    if(typeof document !== 'undefined' && typeof document.addEventListener === 'function'){
      document.addEventListener('DOMContentLoaded', () => {
        applyTheme(getSavedTheme());
        if(typeof document.querySelectorAll === 'function'){
          document.querySelectorAll('[data-theme-toggle]').forEach(btn => {
            btn.addEventListener('click', toggleTheme);
          });
        }
      });
    }
    if(typeof window !== 'undefined' && typeof window.addEventListener === 'function'){
      window.addEventListener('storage', (ev) => {
        if(ev && ev.key === 'wcs_theme' && (ev.newValue === 'light' || ev.newValue === 'dark')){
          applyTheme(ev.newValue);
        }
      });
    }
  }catch(_){}
})();

/* ---------- 兼容模式（界面渲染异常时的自救开关） ----------
 * 背景：部分电脑的旧显卡 / 旧 WebView2 运行时下，界面会整页空白。
 * 这里做两层：
 *   1) 前端立刻切成朴素浅色样式（关毛玻璃、关入场动画）——立即生效；
 *   2) 同步写入设置 compat_mode，下次启动由原生侧改用软件渲染——需重启。
 * ------------------------------------------------------------------ */
function getCompat(){
  try{
    if(typeof localStorage !== 'undefined' && localStorage.getItem('wcs_compat') === '1') return true;
  }catch(_){}
  try{
    const w = window.__WCS__;
    if(w && w.compat) return true;
  }catch(_){}
  return false;
}

async function saveCompatSetting(on){
  try{
    await api('/api/settings', {method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({compat_mode: !!on})});
    return true;
  }catch(_){ return false; }
}

function applyCompat(on, persist){
  const v = !!on;
  try{
    if(typeof document !== 'undefined' && document.documentElement && typeof document.documentElement.setAttribute === 'function'){
      if(v) document.documentElement.setAttribute('data-compat','1');
      else document.documentElement.removeAttribute('data-compat');
    }
  }catch(_){}
  try{
    if(typeof localStorage !== 'undefined'){
      if(v) localStorage.setItem('wcs_compat','1');
      else localStorage.removeItem('wcs_compat');
    }
  }catch(_){}
  try{
    if(typeof document !== 'undefined' && typeof document.querySelectorAll === 'function'){
      document.querySelectorAll('[data-compat-toggle]').forEach(btn => {
        btn.textContent = v ? '兼容模式 · 已开' : '兼容模式';
        btn.setAttribute('aria-pressed', v ? 'true' : 'false');
        btn.setAttribute('title', v
          ? '兼容模式已开启（朴素样式）。软件渲染需重启程序生效。'
          : '界面空白 / 显示异常时点这里，改用朴素样式');
      });
    }
  }catch(_){}
  if(v) applyTheme('light', false);   // 兼容模式统一浅色，且不覆盖用户的主题偏好
  if(persist) saveCompatSetting(v);
  return v;
}

function toggleCompat(){
  return applyCompat(!getCompat(), true);
}

(function initCompat(){
  // 立即应用，不依赖 DOMContentLoaded：
  // 该事件在本页的时序下并不总是可靠（曾出现监听注册了却不回调），
  // 而 __WCS__.compat / localStorage 在脚本执行时就已经确定。
  applyCompat(getCompat(), false);
  const bindToggle = () => {
    try{
      if(typeof document.querySelectorAll === 'function'){
        document.querySelectorAll('[data-compat-toggle]').forEach(btn => {
          if(btn.__wcsCompatBound) return;
          btn.__wcsCompatBound = true;
          btn.addEventListener('click', toggleCompat);
        });
      }
    }catch(_){}
  };
  bindToggle();
  try{
    if(typeof document !== 'undefined' && typeof document.addEventListener === 'function'){
      document.addEventListener('DOMContentLoaded', () => {
        applyCompat(getCompat(), false);
        bindToggle();
      });
    }
  }catch(_){}
})();

/* ---------- 设置面板 ---------- */
let settingsSchema = [];

function settingsField(s){
  const id = 'set_' + s.key;
  const tipText = s.desc || s.help || '';
  const qbadge = tipText
    ? `<span class="qtip" tabindex="0" aria-label="说明">?<span class="qpop">${escapeHtml(tipText)}</span></span>`
    : '';
  const help = s.help ? `<div class="k" style="margin-top:2px">${escapeHtml(s.help)}</div>` : '';
  let ctl = '';
  if(s.type === 'bool'){
    ctl = `<label class="chk"><input type="checkbox" id="${id}" data-key="${s.key}"
      data-type="bool" ${s.value ? 'checked' : ''}><span>启用</span></label>`;
  }else if(s.type === 'number'){
    const isInt = Boolean(s.integer || s.step === 1);
    const stepAttr = isInt ? '1' : (s.step ?? 'any');
    const inputModeAttr = isInt ? ' inputmode="numeric"' : '';
    ctl = `<input type="number" id="${id}" data-key="${s.key}" data-type="number"
      value="${s.value}" min="${s.min ?? ''}" max="${s.max ?? ''}"
      step="${stepAttr}"${inputModeAttr} style="width:130px">`;
  }else if(s.type === 'time'){
    ctl = `<input type="time" id="${id}" data-key="${s.key}" data-type="time"
      value="${s.value}" style="width:130px">`;
  }else if(s.type === 'weekdays'){
    const on = s.value || [];
    ctl = WEEKDAYS.map(([k,cn]) => `<label class="chk" style="margin:0 10px 0 0">
      <input type="checkbox" data-key="${s.key}" data-type="weekdays" data-day="${k}"
        ${on.includes(k) ? 'checked' : ''}><span>${cn}</span></label>`).join('');
  }else if(s.type === 'list'){
    ctl = `<textarea id="${id}" data-key="${s.key}" data-type="list" rows="3"
      style="width:100%">${escapeHtml((s.value || []).join('\n'))}</textarea>`;
  }else if(s.key === 'wechat_db_dir'){
    ctl = `<div class="row" style="gap:8px;align-items:center">
      <input type="text" id="${id}" data-key="${s.key}" data-type="text"
        value="${escapeHtml(s.value)}" placeholder="留空自动查找，或点右侧选择目录"
        style="flex:1;min-width:190px">
      <button class="btn" type="button" data-pick-dir="${id}">选择文件夹…</button>
    </div>`;
  }else{
    ctl = `<input type="text" id="${id}" data-key="${s.key}" data-type="text"
      value="${escapeHtml(s.value)}" style="width:190px">`;
  }
  return `<div class="srow">
    <div class="slabel"><div class="slabel-row"><span>${escapeHtml(s.label)}</span>${qbadge}</div>${help}</div>
    <div class="sctl">${ctl}</div></div>`;
}

function renderSettings(d){
  settingsSchema = [];
  (d.groups || []).forEach(g => g.items.forEach(s => settingsSchema.push(s)));
  const box = $('settingsBox');
  if(!box) return;
  const groups = d.groups || [];
  const primary = groups.filter(g => g.primary !== false);
  const secondary = groups.filter(g => g.primary === false);
  const renderPrimary = g => `
    <div class="sgroup">
      <div class="sgtitle">${escapeHtml(g.name)}</div>
      ${g.items.map(settingsField).join('')}
    </div>`;
  const renderSecondary = g => `
    <details class="sgroup">
      <summary><span>${escapeHtml(g.name)}</span><span class="smeta">${g.items.length} 项设置 · 点击展开</span></summary>
      ${g.items.map(settingsField).join('')}
    </details>`;
  let html = primary.map(renderPrimary).join('');
  if(secondary.length){
    html += `<div class="ssec-head">次要与高级设置（默认折叠，按需展开）</div>`;
    html += secondary.map(renderSecondary).join('');
  }
  box.innerHTML = html;
  const msg = $('settingsMsg');
  if(msg) msg.textContent = `共 ${settingsSchema.length} 项设置`;
}

function collectSettings(){
  const patch = {};
  document.querySelectorAll('#settingsBox [data-key]').forEach(el => {
    const key = el.dataset.key, type = el.dataset.type;
    if(type === 'weekdays'){
      if(!patch[key]) patch[key] = [];
      if(el.checked) patch[key].push(el.dataset.day);
    }else if(type === 'bool'){
      patch[key] = el.checked;
    }else if(type === 'number'){
      if(el.value !== '') patch[key] = Number(el.value);
    }else if(type === 'list'){
      patch[key] = el.value.split('\n').map(x => x.trim()).filter(Boolean);
    }else{
      patch[key] = el.value;
    }
  });
  return patch;
}

async function loadSettingsInto(boxId){
  const r = await api('/api/settings');
  if(boxId && $('settingsBox') !== $(boxId)){
    // 允许调用方指定容器（目前两页都用 settingsBox，留个口子）
    const tmp = document.createElement('div');
    tmp.id = 'settingsBox';
    tmp.innerHTML = '';
  }
  renderSettings(r);
  return r;
}

async function saveSettingsPatch(patch){
  const r = await api('/api/settings', {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify(patch)});
  renderSettings(r);
  return r;
}
