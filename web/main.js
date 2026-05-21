/* global AMap */
// 成都市 2026 年幼儿园报名地图 — frontend
//
// Loads /data/latest.json (every kindergarten in 成都市, joined with optional
// lottery snapshots), renders color-coded markers + a heatmap, and a left
// sidebar with cascading 行政区 → 街道 → 办园性质 filters.

const AMAP_KEY = __AMAP_KEY__;
const DATA_URL = '/data/latest.json';

// Rough Chengdu bounding box (used as fallback if data hasn't loaded yet).
const CHENGDU_CENTER = [104.066, 30.572];
const DEFAULT_ZOOM = 9;

const OVERSUB_CAP = 5.0;
const HEAT_GRADIENT = {
  0.2: '#2563eb',
  0.5: '#84cc16',
  0.7: '#f97316',
  1.0: '#ef4444',
};

// Marker palettes ------------------------------------------------------------
// Lottery state colors (for schools WITH lottery data — currently 公办 in
// districts that have already published their report).
const COLOR_LOTTERY_HOT = '#ef4444';   // rate < 50% (oversubscribed by 2x+)
const COLOR_LOTTERY_WARM = '#f97316';  // rate 50–75%
const COLOR_LOTTERY_OK = '#84cc16';    // rate 75–99%
const COLOR_LOTTERY_FULL = '#3b82f6';  // notFull / 直录 — capacity filled but no draw

// Pre-lottery / no-lottery palette (per 办园性质).
const COLOR_PUBLIC_PENDING = '#f59e0b';  // amber — 公办 schools whose district hasn't published yet (6月中旬报名)
const COLOR_INCLUSIVE = '#14b8a6';        // teal — 普惠性民办
const COLOR_OTHER = '#94a3b8';            // slate — 其他民办
const COLOR_UNKNOWN = '#52525b';

// Registered-count buckets (for 人数 heat mode color encoding).
const COUNT_BUCKETS = [
  { max: 100, color: COLOR_LOTTERY_OK, label: '< 100 人' },
  { max: 200, color: COLOR_LOTTERY_WARM, label: '100 – 200 人' },
  { max: Infinity, color: COLOR_LOTTERY_HOT, label: '≥ 200 人' },
];

const NATURE_LABEL = {
  '公办园': '公办',
  '普惠性民办园': '普惠民办',
  '其他民办园': '其他民办',
  'unknown': '未分类',
};

// ---------- multi-select dropdown component ----------
// Creates a button-shaped trigger that toggles a fixed-position popover panel
// with checkboxes. Empty selected Set ⇒ "未选" (filter matches nothing).
// All items selected ⇒ "全部" (matches everything). In between ⇒ "N 项 · ...".
//
// host: container element to mount into (we replace its innerHTML)
// allLabel: e.g. "全部 行政区"
// selected: Set<string> — externally owned & mutated
// onChange(selected): called whenever user toggles selection
function createMultiSelect(host, { allLabel, selected, onChange }) {
  let items = [];
  let open = false;
  let panelEl = null;

  host.classList.add('ms');
  host.innerHTML = `
    <button type="button" class="ms__trigger">
      <span class="ms__value">${escapeHtml(allLabel)}</span>
      <span class="ms__caret">▾</span>
    </button>`;
  const triggerEl = host.querySelector('.ms__trigger');
  const valueEl = host.querySelector('.ms__value');

  function summary() {
    const n = selected.size;
    if (n === 0) return { text: '未选 (无结果)', cls: 'ms__value--empty' };
    if (n === items.length && items.length > 0) return { text: allLabel, cls: 'ms__value--all' };
    if (n === 1) {
      const v = [...selected][0];
      const it = items.find((x) => x.value === v);
      return { text: it?.label || v, cls: '' };
    }
    const first2 = [...selected].slice(0, 2)
      .map((v) => items.find((x) => x.value === v)?.label || v).join(', ');
    return { text: `${n} 项 · ${first2}${n > 2 ? '…' : ''}`, cls: '' };
  }

  function refreshLabel() {
    const { text, cls } = summary();
    valueEl.textContent = text;
    valueEl.className = `ms__value ${cls}`;
  }

  function renderPanel() {
    if (!panelEl) return;
    const list = items.map((it) => {
      const checked = selected.has(it.value) ? 'checked' : '';
      const tag = it.tag ? `<span class="ms__item-tag">${escapeHtml(it.tag)}</span>` : '';
      const count = (it.count != null) ? `<span class="ms__item-count">(${it.count})</span>` : '';
      return `
        <label class="ms__item">
          <input type="checkbox" value="${escapeHtml(it.value)}" ${checked} />
          ${tag}<span class="ms__item-label">${escapeHtml(it.label)}</span>${count}
        </label>`;
    }).join('');
    panelEl.querySelector('.ms__list').innerHTML = list;
  }

  function position() {
    if (!panelEl) return;
    const rect = triggerEl.getBoundingClientRect();
    const panelW = Math.max(rect.width, 240);
    let left = rect.left;
    if (left + panelW > window.innerWidth - 8) left = window.innerWidth - 8 - panelW;
    if (left < 8) left = 8;
    panelEl.style.minWidth = `${panelW}px`;
    panelEl.style.left = `${left}px`;
    // Prefer below; if not enough room, place above.
    const spaceBelow = window.innerHeight - rect.bottom - 12;
    if (spaceBelow >= 200) {
      panelEl.style.top = `${rect.bottom + 4}px`;
      panelEl.style.maxHeight = `${Math.min(380, spaceBelow)}px`;
    } else {
      const spaceAbove = rect.top - 12;
      panelEl.style.top = `${rect.top - Math.min(380, spaceAbove) - 4}px`;
      panelEl.style.maxHeight = `${Math.min(380, spaceAbove)}px`;
    }
  }

  function close() {
    if (!open) return;
    open = false;
    host.dataset.open = 'false';
    if (panelEl) { panelEl.remove(); panelEl = null; }
    window.removeEventListener('resize', position);
    window.removeEventListener('scroll', position, true);
    document.removeEventListener('mousedown', onDocDown, true);
    document.removeEventListener('keydown', onKey, true);
  }

  function onDocDown(ev) {
    if (panelEl && (panelEl.contains(ev.target) || triggerEl.contains(ev.target))) return;
    close();
  }
  function onKey(ev) { if (ev.key === 'Escape') close(); }

  function openPanel() {
    if (open) return;
    open = true;
    host.dataset.open = 'true';
    panelEl = document.createElement('div');
    panelEl.className = 'ms__panel';
    panelEl.innerHTML = `
      <div class="ms__actions">
        <button type="button" data-act="all">全选</button>
        <button type="button" data-act="none">清空</button>
      </div>
      <div class="ms__list"></div>`;
    document.body.appendChild(panelEl);
    renderPanel();
    position();

    panelEl.addEventListener('change', (ev) => {
      const cb = ev.target.closest('input[type="checkbox"]');
      if (!cb) return;
      if (cb.checked) selected.add(cb.value); else selected.delete(cb.value);
      refreshLabel();
      onChange(selected);
    });
    panelEl.addEventListener('click', (ev) => {
      const act = ev.target.closest('button[data-act]');
      if (!act) return;
      if (act.dataset.act === 'all') items.forEach((i) => selected.add(i.value));
      else if (act.dataset.act === 'none') selected.clear();
      renderPanel();
      refreshLabel();
      onChange(selected);
    });
    window.addEventListener('resize', position);
    window.addEventListener('scroll', position, true);
    document.addEventListener('mousedown', onDocDown, true);
    document.addEventListener('keydown', onKey, true);
  }

  triggerEl.addEventListener('click', () => { open ? close() : openPanel(); });

  return {
    setItems(newItems) { items = newItems || []; refreshLabel(); if (open) renderPanel(); },
    refreshLabel,
    close,
  };
}

const els = {
  topcard: document.getElementById('topcard'),
  updateLabel: document.getElementById('updateLabel'),
  refreshBtn: document.getElementById('refreshBtn'),
  toggleHeatBtn: document.getElementById('toggleHeatBtn'),
  toggleSidebarBtn: document.getElementById('toggleSidebarBtn'),
  heatModeRatio: document.getElementById('heatModeRatio'),
  heatModeCount: document.getElementById('heatModeCount'),
  sidebar: document.getElementById('sidebar'),
  sidebarResizer: document.getElementById('sidebarResizer'),
  districtMs: document.getElementById('districtMs'),
  streetSelect: document.getElementById('streetSelect'),
  natureMs: document.getElementById('natureMs'),
  sidebarMeta: document.getElementById('sidebarMeta'),
  schoolsBody: document.getElementById('schoolsBody'),
  schoolsTable: document.getElementById('schoolsTable'),
  legend: document.getElementById('legend'),
  status: document.getElementById('status'),
};

const state = {
  map: null,
  infoWindow: null,
  markers: [],
  markerByKey: new Map(),  // composite key = `${district}::${name}`
  heat: null,
  heatVisible: true,
  heatMode: 'ratio',
  highlight: null,
  data: null,
  filters: {
    districts: new Set(),  // empty until data loads; then populated with all districts
    street: '',
    natures: new Set(['公办园', '普惠性民办园', '其他民办园']),
  },
  ms: { district: null, nature: null },  // MultiSelect handles, created in wireUi()
  sort: { key: 'oversubRatio', dir: 'desc' },
  // Popup ("InfoWindow") state. `sticky` means the popup was opened by click
  // (not hover) and should stay open until explicitly closed or replaced.
  // `editingKey` tracks which school is currently being edited (if any).
  popup: { sticky: false, key: null, editingKey: null },
};

// ---------- helpers ----------

function showStatus(message, ms = 6000) {
  if (!els.status) return;
  els.status.textContent = message;
  els.status.hidden = false;
  setTimeout(() => { els.status.hidden = true; }, ms);
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function schoolKey(s) {
  return `${s.district}::${s.name}`;
}

function rateClass(rate) {
  if (rate <= 0.5) return 'hot';
  if (rate <= 0.75) return 'warm';
  if (rate < 1.0) return 'ok';
  return 'cold';
}

function colorForLotteryRate(rate) {
  if (rate < 0.5) return COLOR_LOTTERY_HOT;
  if (rate < 0.75) return COLOR_LOTTERY_WARM;
  if (rate < 1.0) return COLOR_LOTTERY_OK;
  return COLOR_LOTTERY_FULL;
}

function colorForLotteryCount(school) {
  // For schools with notFull = true we have no real registered count (it's a
  // placeholder copy of `planned`), so give them the neutral "full" colour.
  const lot = school.lottery;
  if (!lot || lot.notFull) return COLOR_LOTTERY_FULL;
  for (const b of COUNT_BUCKETS) {
    if (lot.registered < b.max) return b.color;
  }
  return COLOR_LOTTERY_HOT;
}

function colorForNonLottery(school) {
  if (school.nature === '公办园') return COLOR_PUBLIC_PENDING;
  if (school.nature === '普惠性民办园') return COLOR_INCLUSIVE;
  if (school.nature === '其他民办园') return COLOR_OTHER;
  return COLOR_UNKNOWN;
}

function colorForSchool(school, mode) {
  if (!school.lottery) return colorForNonLottery(school);
  return mode === 'count' ? colorForLotteryCount(school) : colorForLotteryRate(school.lottery.lotteryRate);
}

// "Hot" marker = bigger and brighter. We highlight schools whose lottery
// is published and currently oversubscribed; everything else stays normal.
function isHot(school, mode) {
  if (!school.lottery) return false;
  if (mode === 'count') return !school.lottery.notFull;
  return school.lottery.lotteryRate < 1;
}

// ---------- amap loader ----------

function loadAmapScript() {
  return new Promise((resolve, reject) => {
    if (window.AMap) { resolve(window.AMap); return; }
    if (!AMAP_KEY) { reject(new Error('AMAP_API_KEY 未配置 (.env 中缺少 AMAP_API_KEY)')); return; }
    const plugins = ['AMap.HeatMap'].join(',');
    const src = `https://webapi.amap.com/maps?v=2.0&key=${encodeURIComponent(AMAP_KEY)}&plugin=${encodeURIComponent(plugins)}`;
    const s = document.createElement('script');
    s.src = src; s.async = true;
    s.onload = () => window.AMap ? resolve(window.AMap) : reject(new Error('Amap script loaded but window.AMap is undefined'));
    s.onerror = () => reject(new Error('Failed to load Amap JS API — check Web JS key & domain whitelist'));
    document.head.appendChild(s);
  });
}

async function loadData() {
  const res = await fetch(`${DATA_URL}?_=${Date.now()}`, { cache: 'no-store' });
  if (!res.ok) throw new Error(`fetch ${DATA_URL} -> HTTP ${res.status}`);
  const data = await res.json();
  if (!data || !Array.isArray(data.schools)) throw new Error('latest.json shape is invalid (missing schools[])');
  return data;
}

// ---------- popup ----------

// Format an ISO timestamp (or empty string) as a human-readable local time.
function formatTs(iso) {
  if (!iso) return '未知';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

// Whether this school is in a district that has at least one lottery snapshot.
function districtHasSnapshot(school) {
  return new Set(state.data?.districtsWithLottery || []).has(school.district);
}

// Whether this school can be edited (公办园 in a district that has snapshots).
// 民办 / 普惠 schools don't have a registered count to edit.
function isEditable(school) {
  return school.nature === '公办园' && districtHasSnapshot(school);
}

function popupHtml(school, opts = {}) {
  const editing = !!opts.editing;
  const lot = school.lottery;
  const natureLabel = NATURE_LABEL[school.nature] || school.nature;
  const districtStreet = `${escapeHtml(school.district)}${school.street ? ' · ' + escapeHtml(school.street) : ''}`;
  const editable = isEditable(school);
  const key = schoolKey(school);

  let lotterySection;
  if (editing) {
    // Edit mode: registered editable, others read-only. Live-recalculate rate.
    const planned = lot?.planned ?? 0;
    const registered = lot?.registered ?? 0;
    const notFullDefault = lot?.notFull ?? false;
    lotterySection = `
      <table class="popup__edit">
        <tr><th>招生计划</th><td>
          <input type="number" min="0" step="1" id="editPlanned" value="${planned}" />
        </td></tr>
        <tr><th>报名人数</th><td>
          <input type="number" min="0" step="1" id="editRegistered" value="${registered}" autofocus />
        </td></tr>
        <tr><th>未报满</th><td>
          <label class="popup__check"><input type="checkbox" id="editNotFull" ${notFullDefault ? 'checked' : ''}/> 招生未满 (registered = planned)</label>
        </td></tr>
        <tr><th>中签率</th><td><span id="editRate" class="popup__rate">—</span></td></tr>
      </table>
      <div class="popup__edit-actions">
        <button type="button" class="popup__btn popup__btn--cancel" data-act="cancel">取消</button>
        <button type="button" class="popup__btn popup__btn--save" data-act="save" data-key="${escapeHtml(key)}">保存</button>
      </div>
      <small class="popup__hint">保存后将立即更新对应区的快照 JSON 并重新合并。</small>`;
  } else if (lot) {
    const ratePct = (lot.lotteryRate * 100).toFixed(2);
    const cls = `popup__rate--${rateClass(lot.lotteryRate)}`;
    const editBtn = editable
      ? `<button type="button" class="popup__edit-btn" data-act="edit" data-key="${escapeHtml(key)}" title="修改报名人数">✎</button>`
      : '';
    lotterySection = `
      <table>
        <tr><th>招生计划</th><td>${lot.planned}</td></tr>
        <tr><th>报名人数</th><td>${lot.registered}${lot.notFull ? '<span class="popup__rate">未报满</span>' : ''} ${editBtn}</td></tr>
        <tr><th>中签率</th><td>${ratePct}%<span class="popup__rate ${cls}">${lot.lotteryRate < 1 ? '抽签' : '直录'}</span></td></tr>
        <tr><th>超额比</th><td>${lot.oversubRatio.toFixed(2)}x</td></tr>
      </table>
      <small>数据更新: ${escapeHtml(formatTs(lot.lastUpdated))}</small>`;
  } else if (school.nature === '公办园') {
    const editBtn = districtHasSnapshot(school)
      ? `<button type="button" class="popup__edit-btn popup__edit-btn--add" data-act="edit" data-key="${escapeHtml(key)}" title="添加报名数据">＋ 添加报名</button>`
      : '';
    lotterySection = `<div class="popup__note popup__note--pending">公办园 · 待开始报名<br/><small>本区暂未公布报名数据</small>${editBtn ? '<br/>' + editBtn : ''}</div>`;
  } else if (school.nature === '普惠性民办园') {
    lotterySection = `<div class="popup__note popup__note--inclusive">普惠性民办园 · 6月中旬网上报名<br/><small>不参与本次公办摇号</small></div>`;
  } else if (school.nature === '其他民办园') {
    lotterySection = `<div class="popup__note popup__note--other">其他民办园<br/><small>不参与公办摇号，请咨询学校</small></div>`;
  } else {
    lotterySection = `<div class="popup__note">${escapeHtml(natureLabel)}</div>`;
  }

  const phoneRow = school.phone ? `<tr><th>电话</th><td>${escapeHtml(school.phone)}</td></tr>` : '';
  const addressRow = school.address ? `<tr><th>地址</th><td>${escapeHtml(school.address)}</td></tr>` : '';

  return `
    <div class="popup">
      <h4>${escapeHtml(school.name)}<span class="popup__tag popup__tag--${school.nature}">${escapeHtml(natureLabel)}</span></h4>
      <div class="popup__subtitle">${districtStreet}</div>
      ${lotterySection}
      ${addressRow || phoneRow ? `<table class="popup__meta">${addressRow}${phoneRow}</table>` : ''}
    </div>`;
}

// ---------- popup open/close + edit flow ----------

function openSchoolPopup(school, { sticky = false, editing = false } = {}) {
  if (!state.map || !state.infoWindow) return;
  state.popup.sticky = sticky || editing;
  state.popup.key = schoolKey(school);
  state.popup.editingKey = editing ? schoolKey(school) : null;
  state.infoWindow.setContent(popupHtml(school, { editing }));
  state.infoWindow.open(state.map, [school.location.lng, school.location.lat]);
  if (editing) updateEditPreview();
}

function closeSchoolPopup() {
  state.popup.sticky = false;
  state.popup.key = null;
  state.popup.editingKey = null;
  state.infoWindow?.close();
}

// Live recompute the lottery rate as the user types.
function updateEditPreview() {
  const plannedEl = document.getElementById('editPlanned');
  const regEl = document.getElementById('editRegistered');
  const notFullEl = document.getElementById('editNotFull');
  const rateEl = document.getElementById('editRate');
  if (!plannedEl || !regEl || !rateEl) return;
  const planned = Math.max(0, Number(plannedEl.value) || 0);
  let registered = Math.max(0, Number(regEl.value) || 0);
  const notFull = !!notFullEl?.checked;
  if (notFull) registered = planned;
  let rate, label;
  if (notFull || registered === 0) {
    rate = 1;
    label = notFull ? '未报满 / 直录' : '—';
  } else {
    rate = Math.min(planned / registered, 1);
    label = rate >= 1 ? '直录' : '抽签';
  }
  rateEl.textContent = `${(rate * 100).toFixed(2)}%   (${label})`;
  rateEl.className = `popup__rate popup__rate--${rateClass(rate)}`;
}

async function saveEdit(school) {
  const plannedEl = document.getElementById('editPlanned');
  const regEl = document.getElementById('editRegistered');
  const notFullEl = document.getElementById('editNotFull');
  const saveBtn = document.querySelector('.popup__btn--save');
  if (!plannedEl || !regEl || !saveBtn) return;
  const planned = Math.max(0, Math.round(Number(plannedEl.value) || 0));
  const registered = Math.max(0, Math.round(Number(regEl.value) || 0));
  const notFull = !!notFullEl?.checked;
  saveBtn.disabled = true;
  saveBtn.textContent = '保存中…';
  try {
    const res = await fetch('/api/snapshot', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ district: school.district, name: school.name, planned, registered, notFull }),
    });
    const json = await res.json().catch(() => ({}));
    if (!res.ok || !json.ok) throw new Error(json.error || `HTTP ${res.status}`);
    // Reload latest.json and re-render. Preserve filters; reopen popup on the
    // updated school record (now non-editing, sticky so user can review).
    const data = await loadData();
    applyData(data);
    const updated = data.schools.find((s) => schoolKey(s) === schoolKey(school));
    if (updated) openSchoolPopup(updated, { sticky: true, editing: false });
    showStatus('已保存并刷新');
  } catch (e) {
    showStatus(`保存失败: ${e.message}`);
    saveBtn.disabled = false;
    saveBtn.textContent = '保存';
  }
}

function markerStyle(school, mode) {
  const hot = isHot(school, mode);
  const hasLot = !!school.lottery;
  return {
    radius: hot ? 7 : (hasLot ? 5 : 4),
    strokeColor: '#ffffff',
    strokeWeight: hot ? 2 : 1,
    fillColor: colorForSchool(school, mode),
    fillOpacity: hot ? 0.95 : (hasLot ? 0.75 : 0.55),
    zIndex: hot ? 120 : (hasLot ? 100 : 80),
  };
}

// ---------- filter logic ----------

function filteredSchools() {
  if (!state.data) return [];
  const { districts, street, natures } = state.filters;
  return state.data.schools.filter((s) => {
    if (!districts.has(s.district)) return false;
    if (street && s.street !== street) return false;
    if (!natures.has(s.nature)) return false;
    return true;
  });
}

// ---------- convex hull (used to highlight a 街道 footprint) ----------

function convexHull(points) {
  if (points.length < 3) return points.slice();
  const pts = points.slice().sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  const cross = (o, a, b) => (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0]);
  const lower = [];
  for (const p of pts) {
    while (lower.length >= 2 && cross(lower[lower.length - 2], lower[lower.length - 1], p) <= 0) lower.pop();
    lower.push(p);
  }
  const upper = [];
  for (let i = pts.length - 1; i >= 0; i--) {
    const p = pts[i];
    while (upper.length >= 2 && cross(upper[upper.length - 2], upper[upper.length - 1], p) <= 0) upper.pop();
    upper.push(p);
  }
  upper.pop(); lower.pop();
  return lower.concat(upper);
}

function inflateDegenerate(hull) {
  if (hull.length >= 3) return hull;
  if (hull.length === 1) {
    const [lng, lat] = hull[0]; const d = 0.004;
    return [[lng - d, lat], [lng, lat + d], [lng + d, lat], [lng, lat - d]];
  }
  const [a, b] = hull;
  const dx = b[0] - a[0], dy = b[1] - a[1];
  const len = Math.hypot(dx, dy) || 1;
  const nx = -dy / len * 0.004, ny = dx / len * 0.004;
  return [[a[0] + nx, a[1] + ny], [b[0] + nx, b[1] + ny], [b[0] - nx, b[1] - ny], [a[0] - nx, a[1] - ny]];
}

// ---------- map building ----------

function clearMarkers(map) {
  if (state.markers.length) map.remove(state.markers);
  state.markers = []; state.markerByKey.clear();
}
function clearHeat(map) { if (state.heat) { state.heat.setMap(null); state.heat = null; } }
function clearHighlight(map) { if (state.highlight) { map.remove(state.highlight); state.highlight = null; } }

function buildMarkers(map, schools, mode) {
  for (const school of schools) {
    const center = [school.location.lng, school.location.lat];
    const marker = new AMap.CircleMarker({
      center,
      ...markerStyle(school, mode),
      bubble: false,
      cursor: 'pointer',
      extData: school,
    });
    // Hover = quick peek (auto-closes), Click = sticky (stays open for edit).
    marker.on('mouseover', () => { if (!state.popup.sticky) openSchoolPopup(school, { sticky: false }); });
    marker.on('mouseout', () => { if (!state.popup.sticky) state.infoWindow?.close(); });
    marker.on('click', () => openSchoolPopup(school, { sticky: true }));
    state.markers.push(marker);
    state.markerByKey.set(schoolKey(school), marker);
  }
  map.add(state.markers);
}

// notFull schools have registered = planned as a placeholder, so don't let
// them dominate the heatmap in 人数 mode. In 比例 mode they still contribute
// as oversub = 1.0 which is correct.
function heatDataset(schools, mode) {
  if (mode === 'count') {
    const real = schools.filter((s) => s.lottery && !s.lottery.notFull);
    if (!real.length) return { data: [], max: 1 };
    const counts = real.map((s) => s.lottery.registered).sort((a, b) => a - b);
    const p95 = counts[Math.floor(counts.length * 0.95)] || 1;
    return {
      data: real.map((s) => ({ lng: s.location.lng, lat: s.location.lat, count: s.lottery.registered })),
      max: Math.max(p95, 1),
    };
  }
  const withLot = schools.filter((s) => s.lottery);
  return {
    data: withLot.map((s) => ({ lng: s.location.lng, lat: s.location.lat, count: s.lottery.oversubRatio })),
    max: OVERSUB_CAP,
  };
}

function buildHeatmap(map, schools, mode) {
  if (!AMap.HeatMap) { console.warn('[heatmap] AMap.HeatMap plugin not loaded'); return; }
  const { data, max } = heatDataset(schools, mode);
  if (!data.length) return;
  const heat = new AMap.HeatMap(map, { radius: 60, opacity: [0, 0.85], gradient: HEAT_GRADIENT, zIndex: 80 });
  heat.setDataSet({ data, max });
  state.heat = heat;
}

function buildHighlight(map, schools) {
  if (schools.length < 2) return;
  const points = schools.map((s) => [s.location.lng, s.location.lat]);
  const hull = inflateDegenerate(convexHull(points));
  const polygon = new AMap.Polygon({
    path: hull,
    strokeColor: '#0ea5e9',
    strokeWeight: 2,
    strokeOpacity: 0.95,
    strokeStyle: 'dashed',
    strokeDasharray: [10, 6],
    fillColor: '#0ea5e9',
    fillOpacity: 0.06,
    zIndex: 60,
    bubble: true,
  });
  map.add(polygon);
  state.highlight = polygon;
}

// ---------- sidebar (filter + table) ----------

function rateBadge(s) {
  if (!s.lottery) {
    if (s.nature === '公办园') return '<span class="schools__rate schools__rate--pending">待公布</span>';
    if (s.nature === '普惠性民办园') return '<span class="schools__rate schools__rate--inclusive">6月中旬</span>';
    if (s.nature === '其他民办园') return '<span class="schools__rate schools__rate--other">咨询</span>';
    return '<span class="schools__rate">—</span>';
  }
  const lot = s.lottery;
  if (lot.notFull) return '<span class="schools__rate schools__rate--cold">未报满</span>';
  const cls = `schools__rate--${rateClass(lot.lotteryRate)}`;
  return `<span class="schools__rate ${cls}">${(lot.lotteryRate * 100).toFixed(1)}%</span>`;
}

function sortKeyOf(s, key) {
  switch (key) {
    case 'name': return s.name;
    case 'nature': return s.nature || '';
    case 'planned': return s.lottery?.planned ?? -1;
    case 'registered': return s.lottery?.registered ?? -1;
    case 'lotteryRate': {
      // Sort: oversubscribed first (low rate), then full (1.0), then no-lottery
      if (!s.lottery) return 99;  // push to bottom in desc mode (when reversed becomes top in asc)
      return s.lottery.lotteryRate;
    }
    case 'oversubRatio': return s.lottery?.oversubRatio ?? -1;
    default: return 0;
  }
}

function sortSchools(schools) {
  const { key, dir } = state.sort;
  const mul = dir === 'asc' ? 1 : -1;
  return schools.slice().sort((a, b) => {
    const ka = sortKeyOf(a, key);
    const kb = sortKeyOf(b, key);
    if (ka === kb) return a.name.localeCompare(b.name, 'zh');
    if (typeof ka === 'string') return ka.localeCompare(kb, 'zh') * mul;
    return (ka < kb ? -1 : 1) * mul;
  });
}

const MAX_TABLE_ROWS = 500;

function renderTable(schools) {
  const mode = state.heatMode;
  const sorted = sortSchools(schools);
  const truncated = sorted.length > MAX_TABLE_ROWS;
  const shown = truncated ? sorted.slice(0, MAX_TABLE_ROWS) : sorted;
  const rows = shown.map((s) => `
    <tr data-key="${escapeHtml(schoolKey(s))}" title="${escapeHtml(s.name + ' · ' + s.district + (s.street ? ' · ' + s.street : ''))}">
      <td><div class="schools__name"><span class="schools__dot" style="background:${colorForSchool(s, mode)}"></span><span class="schools__name-text">${escapeHtml(s.name)}</span></div></td>
      <td><span class="schools__nature schools__nature--${s.nature}">${escapeHtml(NATURE_LABEL[s.nature] || s.nature)}</span></td>
      <td>${s.lottery ? s.lottery.planned : '—'}</td>
      <td>${s.lottery ? s.lottery.registered : '—'}</td>
      <td>${rateBadge(s)}</td>
    </tr>`).join('');
  const footer = truncated
    ? `<tr><td colspan="5" class="schools__truncated">显示前 ${MAX_TABLE_ROWS} / ${sorted.length} 所 · 加筛选缩小范围</td></tr>`
    : '';
  els.schoolsBody.innerHTML = (rows || `<tr><td colspan="5" style="padding:16px;text-align:center;color:var(--muted)">无符合条件的幼儿园</td></tr>`) + footer;

  els.schoolsTable.querySelectorAll('thead th').forEach((th) => {
    th.classList.toggle('is-sorted', th.dataset.sort === state.sort.key);
    th.classList.toggle('is-asc', th.dataset.sort === state.sort.key && state.sort.dir === 'asc');
  });
}

function buildDistrictItems() {
  // Districts with lottery first (★), others second. Returns items[] for the
  // multi-select component.
  const data = state.data;
  const withLottery = new Set(data.districtsWithLottery || []);
  const all = data.allDistricts || [...new Set(data.schools.map((s) => s.district))];
  const ordered = [
    ...[...withLottery].sort((a, b) => a.localeCompare(b, 'zh')),
    ...all.filter((d) => !withLottery.has(d)).sort((a, b) => a.localeCompare(b, 'zh')),
  ];
  return ordered.map((d) => ({
    value: d,
    label: d,
    count: data.schools.filter((s) => s.district === d).length,
    tag: withLottery.has(d) ? '★' : '',
  }));
}

function buildNatureItems() {
  const data = state.data;
  const order = ['公办园', '普惠性民办园', '其他民办园', 'unknown'];
  const present = new Set(data.schools.map((s) => s.nature));
  return order.filter((n) => present.has(n)).map((n) => ({
    value: n,
    label: NATURE_LABEL[n] || n,
    count: data.schools.filter((s) => s.nature === n).length,
  }));
}

function buildStreetOptions() {
  // Street cascade only makes sense when exactly ONE district is selected.
  const districts = state.filters.districts;
  if (districts.size !== 1) {
    els.streetSelect.disabled = true;
    els.streetSelect.innerHTML = `<option value="">${districts.size === 0 ? '先选行政区' : '(选 1 个区)'}</option>`;
    state.filters.street = '';
    return;
  }
  const [district] = districts;
  els.streetSelect.disabled = false;
  const streets = new Map();
  for (const s of state.data.schools) {
    if (s.district !== district) continue;
    const t = s.street || '未分类';
    streets.set(t, (streets.get(t) || 0) + 1);
  }
  const ordered = [...streets.keys()].sort((a, b) => a.localeCompare(b, 'zh'));
  const total = [...streets.values()].reduce((a, b) => a + b, 0);
  const opts = [`<option value="">全部街道 (${total})</option>`];
  for (const t of ordered) opts.push(`<option value="${escapeHtml(t)}">${escapeHtml(t)} (${streets.get(t)})</option>`);
  els.streetSelect.innerHTML = opts.join('');
  els.streetSelect.value = state.filters.street;
}

function renderMeta(schools) {
  const withLot = schools.filter((s) => s.lottery);
  const oversub = withLot.filter((s) => s.lottery.oversubRatio > 1.0).length;
  const notFull = withLot.filter((s) => s.lottery.notFull).length;
  const totalDistricts = (state.data?.allDistricts || []).length;
  const dsel = state.filters.districts;
  let scopeDistrict;
  if (dsel.size === 0) scopeDistrict = '(未选行政区)';
  else if (dsel.size === totalDistricts) scopeDistrict = '全成都市';
  else if (dsel.size === 1) scopeDistrict = [...dsel][0];
  else scopeDistrict = `${dsel.size} 个区`;
  const scope = [scopeDistrict, state.filters.street].filter(Boolean).join(' · ');
  els.sidebarMeta.textContent =
    `${scope} · ${schools.length} 所 · 已公布 ${withLot.length} · 超额 ${oversub} · 未满 ${notFull}`;
}

function legendHtmlForMode(mode) {
  const lotteryItems = mode === 'count' ? [
    { color: COLOR_LOTTERY_FULL, label: '未满 / 直录' },
    ...COUNT_BUCKETS.map((b) => ({ color: b.color, label: b.label })),
  ] : [
    { color: COLOR_LOTTERY_FULL, label: '= 100% (未满 / 直录)' },
    { color: COLOR_LOTTERY_OK, label: '75% – 100%' },
    { color: COLOR_LOTTERY_WARM, label: '50% – 75%' },
    { color: COLOR_LOTTERY_HOT, label: '< 50% (热门)' },
  ];
  return `
    <div class="legend__section">
      <strong>已公布报名 (公办)</strong>
      <ol>
        ${lotteryItems.map((it) => `<li><span class="dot" style="background:${it.color}"></span>${escapeHtml(it.label)}</li>`).join('')}
      </ol>
    </div>
    <div class="legend__section">
      <strong>未公布 / 民办</strong>
      <ol>
        <li><span class="dot" style="background:${COLOR_PUBLIC_PENDING}"></span>公办 · 待公布</li>
        <li><span class="dot" style="background:${COLOR_INCLUSIVE}"></span>普惠性民办</li>
        <li><span class="dot" style="background:${COLOR_OTHER}"></span>其他民办</li>
      </ol>
    </div>
    <div class="legend__heat">热力源: <span>${mode === 'count' ? '人数 (registered)' : '比例 (oversubRatio)'}</span><br/><small>仅含已公布报名数据的公办园</small></div>`;
}

function renderLegend(mode) {
  if (!els.legend) return;
  els.legend.innerHTML = legendHtmlForMode(mode);
}

// ---------- orchestrator ----------

function applyFilter({ fit = true } = {}) {
  if (!state.map || !state.data) return;
  const map = state.map;
  const schools = filteredSchools();

  clearMarkers(map); clearHeat(map); clearHighlight(map);
  buildMarkers(map, schools, state.heatMode);
  buildHeatmap(map, schools, state.heatMode);
  if (state.heat && !state.heatVisible) state.heat.setMap(null);
  // Highlight footprint when a 街道 is selected (otherwise the convex hull
  // for an entire 区 isn't very meaningful).
  if (state.filters.street) buildHighlight(map, schools);

  buildStreetOptions();
  renderTable(schools);
  renderMeta(schools);

  if (fit && schools.length) {
    const lngs = schools.map((s) => s.location.lng);
    const lats = schools.map((s) => s.location.lat);
    const bounds = new AMap.Bounds([Math.min(...lngs), Math.min(...lats)], [Math.max(...lngs), Math.max(...lats)]);
    map.setBounds(bounds, false, [80, 80, 80, 80]);
  }
}

function applyData(data) {
  state.data = data;
  const total = data.stats.totalSchools;
  const withLot = data.stats.withLottery;
  const oversub = data.stats.oversubscribed;
  els.updateLabel.textContent = `${total} 所幼儿园 · 已公布 ${withLot} · 超额 ${oversub}`;

  // Populate filter sets: default = everything selected (matches previous UX
  // where empty district + all natures checked showed every school).
  const districtItems = buildDistrictItems();
  const natureItems = buildNatureItems();
  // Only seed districts on first load; preserve user selection on refresh.
  if (state.filters.districts.size === 0) {
    districtItems.forEach((it) => state.filters.districts.add(it.value));
  }
  if (state.ms.district) state.ms.district.setItems(districtItems);
  if (state.ms.nature) state.ms.nature.setItems(natureItems);

  buildStreetOptions();
  renderLegend(state.heatMode);
  applyFilter({ fit: true });
}

// ---------- init + UI wiring ----------

async function init() {
  try { await loadAmapScript(); }
  catch (e) { showStatus(`高德地图加载失败: ${e.message}`); return; }
  state.map = new AMap.Map('map', {
    zoom: DEFAULT_ZOOM,
    center: CHENGDU_CENTER,
    viewMode: '2D',
    mapStyle: 'amap://styles/whitesmallow',
  });
  state.infoWindow = new AMap.InfoWindow({
    isCustom: false,
    autoMove: true,
    offset: new AMap.Pixel(0, -10),
    closeWhenClickMap: true,
  });
  // Reset sticky state whenever the InfoWindow is dismissed (e.g. user clicks
  // the X, or clicks elsewhere on the map). Keeps hover behavior consistent.
  state.infoWindow.on('close', () => {
    state.popup.sticky = false;
    state.popup.key = null;
    state.popup.editingKey = null;
  });
  try {
    const data = await loadData();
    applyData(data);
  } catch (e) {
    showStatus(`数据加载失败: ${e.message}`);
    console.error(e);
  }
}

function wireUi() {
  els.refreshBtn?.addEventListener('click', async () => {
    if (!state.map) return;
    els.refreshBtn.disabled = true;
    els.refreshBtn.textContent = '刷新中…';
    try {
      const data = await loadData();
      applyData(data);
      showStatus(`已刷新`);
    } catch (e) { showStatus(`刷新失败: ${e.message}`); }
    finally { els.refreshBtn.disabled = false; els.refreshBtn.textContent = '刷新'; }
  });

  els.toggleHeatBtn?.addEventListener('click', () => {
    state.heatVisible = !state.heatVisible;
    if (state.heat) state.heat.setMap(state.heatVisible ? state.map : null);
    els.toggleHeatBtn.classList.toggle('is-active', state.heatVisible);
  });

  els.toggleSidebarBtn?.addEventListener('click', () => {
    const hidden = els.sidebar.classList.toggle('sidebar--hidden');
    els.toggleSidebarBtn.classList.toggle('is-active', !hidden);
    els.toggleSidebarBtn.setAttribute('aria-expanded', String(!hidden));
  });

  // Sidebar horizontal resize: drag the right edge to adjust width.
  // Persists last width to localStorage; clamps to viewport so it stays usable.
  const SIDEBAR_W_KEY = 'sidebarWidthPx';
  const SIDEBAR_MIN = 260;
  const sidebarMax = () => Math.max(SIDEBAR_MIN, Math.min(900, window.innerWidth - 80));
  const setSidebarWidth = (px) => {
    const w = Math.round(Math.max(SIDEBAR_MIN, Math.min(sidebarMax(), px)));
    document.documentElement.style.setProperty('--sidebar-w', `${w}px`);
    return w;
  };
  const savedW = Number(localStorage.getItem(SIDEBAR_W_KEY));
  if (savedW > 0) setSidebarWidth(savedW);

  if (els.sidebarResizer) {
    let dragging = false;
    const leftGap = 12; // matches .sidebar { left: 12px }
    const onMove = (ev) => {
      if (!dragging) return;
      const x = ev.touches ? ev.touches[0].clientX : ev.clientX;
      setSidebarWidth(x - leftGap);
      ev.preventDefault();
    };
    const onUp = () => {
      if (!dragging) return;
      dragging = false;
      els.sidebar.classList.remove('sidebar--resizing');
      window.removeEventListener('mousemove', onMove);
      window.removeEventListener('mouseup', onUp);
      window.removeEventListener('touchmove', onMove);
      window.removeEventListener('touchend', onUp);
      const cur = parseInt(getComputedStyle(els.sidebar).width, 10);
      if (cur > 0) localStorage.setItem(SIDEBAR_W_KEY, String(cur));
    };
    const onDown = (ev) => {
      dragging = true;
      els.sidebar.classList.add('sidebar--resizing');
      window.addEventListener('mousemove', onMove);
      window.addEventListener('mouseup', onUp);
      window.addEventListener('touchmove', onMove, { passive: false });
      window.addEventListener('touchend', onUp);
      ev.preventDefault();
    };
    els.sidebarResizer.addEventListener('mousedown', onDown);
    els.sidebarResizer.addEventListener('touchstart', onDown, { passive: false });
    els.sidebarResizer.addEventListener('dblclick', () => {
      localStorage.removeItem(SIDEBAR_W_KEY);
      document.documentElement.style.removeProperty('--sidebar-w');
    });
  }

  const setMode = (mode) => {
    if (state.heatMode === mode) return;
    state.heatMode = mode;
    els.heatModeRatio.classList.toggle('is-active', mode === 'ratio');
    els.heatModeCount.classList.toggle('is-active', mode === 'count');
    renderLegend(mode);
    applyFilter({ fit: false });
  };
  els.heatModeRatio?.addEventListener('click', () => setMode('ratio'));
  els.heatModeCount?.addEventListener('click', () => setMode('count'));

  // Multi-select dropdowns: 行政区 (cascades into 街道) + 性质.
  if (els.districtMs) {
    state.ms.district = createMultiSelect(els.districtMs, {
      allLabel: '全部 行政区',
      selected: state.filters.districts,
      onChange: () => {
        state.filters.street = '';  // reset cascade when district changes
        applyFilter({ fit: true });
      },
    });
  }
  if (els.natureMs) {
    state.ms.nature = createMultiSelect(els.natureMs, {
      allLabel: '全部 性质',
      selected: state.filters.natures,
      onChange: () => applyFilter({ fit: false }),
    });
  }
  els.streetSelect?.addEventListener('change', () => {
    state.filters.street = els.streetSelect.value;
    applyFilter({ fit: true });
  });

  els.schoolsTable?.querySelectorAll('thead th[data-sort]').forEach((th) => {
    th.addEventListener('click', () => {
      const key = th.dataset.sort;
      if (state.sort.key === key) {
        state.sort.dir = state.sort.dir === 'asc' ? 'desc' : 'asc';
      } else {
        state.sort.key = key;
        state.sort.dir = (key === 'name' || key === 'nature') ? 'asc' : 'desc';
      }
      renderTable(filteredSchools());
    });
  });

  els.schoolsBody?.addEventListener('click', (ev) => {
    const tr = ev.target.closest('tr[data-key]');
    if (!tr || !state.map) return;
    const key = tr.dataset.key;
    const marker = state.markerByKey.get(key);
    const school = state.data?.schools.find((s) => schoolKey(s) === key);
    if (!marker || !school) return;
    state.map.setZoomAndCenter(Math.max(state.map.getZoom(), 15), [school.location.lng, school.location.lat], false, 250);
    openSchoolPopup(school, { sticky: true });
  });

  // Popup edit interactions (delegated). The InfoWindow renders into the map
  // container, so we attach at document level.
  document.addEventListener('click', (ev) => {
    const btn = ev.target.closest('.popup [data-act]');
    if (!btn) return;
    const act = btn.dataset.act;
    const key = btn.dataset.key || state.popup.key;
    const school = state.data?.schools.find((s) => schoolKey(s) === key);
    if (!school) return;
    if (act === 'edit') openSchoolPopup(school, { editing: true });
    else if (act === 'cancel') openSchoolPopup(school, { sticky: true, editing: false });
    else if (act === 'save') saveEdit(school);
  });
  document.addEventListener('input', () => {
    if (state.popup.editingKey) updateEditPreview();
  });
}

wireUi();
init();
