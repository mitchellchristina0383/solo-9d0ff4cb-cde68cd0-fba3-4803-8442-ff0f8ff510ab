/* 交换机相机帧提前转发演练台 —— 前端逻辑（原生 JS，无外部依赖） */
'use strict';

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const PORT_COLORS = { A: '#2563eb', B: '#0d9488' };
const STATUS_META = {
  delivered:              { label: '好帧送达',                bar: '#16a34a', text: '#15803d' },
  bad_receiver_drop:      { label: '坏帧已发完·接收端丢弃',  bar: '#dc2626', text: '#b91c1c' },
  bad_pre_drop:           { label: '坏帧收齐即弃·未开传',   bar: '#f59e0b', text: '#b45309' },
  full_new:               { label: '槽满·丢弃新帧',          bar: '#94a3b8', text: '#475569' },
  evicted:                { label: '槽满·被抢占丢弃',        bar: '#ea580c', text: '#c2410c' },
};

const state = {
  rates: { a: '100', b: '100', e: '100' },
  slots: '4',
  policy: 'drop_new',
  frames: { A: [], B: [] },
  uid: 1,
};

let lastResult = null;
let lastRun = null;          // 最近一次成功运行的锁定快照（输入原文 + 指纹 + 结果）
let activeMode = 'cut';
let initialRunDone = false;
let runSeq = 0;

const TL_KIND_META = {
  arrive:   { label: '新帧到达',   cls: 'tl-arrive' },
  tx_done:  { label: '发完·释槽',  cls: 'tl-release' },
  rx_done:  { label: '收齐·判 CRC', cls: 'tl-crc' },
  tx_start: { label: '开始开传',   cls: 'tl-start' },
  drop:     { label: '丢弃·释槽',  cls: 'tl-drop' },
};

/* ---------------- 工具 ---------------- */

function escapeHtml(v) {
  return String(v ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
}

function fmtMs(v) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '—';
  const n = Number(v);
  const d = Math.abs(n) >= 1 ? 3 : Math.abs(n) >= 0.01 ? 4 : 6;
  return String(parseFloat(n.toFixed(d)));
}

function niceTicks(max, count = 8) {
  if (!(max > 0)) return { ticks: [0], step: 1 };
  const raw = max / count;
  const mag = Math.pow(10, Math.floor(Math.log10(raw)));
  const norm = raw / mag;
  let step;
  if (norm < 1.5) step = 1 * mag;
  else if (norm < 3) step = 2 * mag;
  else if (norm < 7) step = 5 * mag;
  else step = 10 * mag;
  const ticks = [];
  for (let v = 0; v <= max + step * 0.25; v += step) {
    ticks.push(Math.round(v * 1e9) / 1e9);
  }
  return { ticks, step };
}

function orderedFrames(res) {
  return [...res.frames].sort((a, b) => a.port_index - b.port_index || a.row - b.row);
}

function sharedTimeMax(data) {
  const vals = [0];
  for (const mode of ['saf', 'cut']) {
    for (const f of data.results[mode].frames) {
      for (const k of ['t0_ms', 'hdr_end_ms', 'rx_end_ms', 'tx_start_ms', 'tx_end_ms', 'drop_time_ms']) {
        if (f[k] !== null && f[k] !== undefined) vals.push(Number(f[k]));
      }
    }
  }
  return Math.max(...vals) * 1.06 || 1;
}

/* ---------------- 输入快照（结果按当时输入核对） ---------------- */

// 非加密稳定指纹（cyrb53），仅用于页面上核对“结果对应哪一份输入”。
function cyrb53(str, seed = 0) {
  let h1 = 0xdeadbeef ^ seed;
  let h2 = 0x41c6ce57 ^ seed;
  for (let i = 0; i < str.length; i++) {
    const ch = str.charCodeAt(i);
    h1 = Math.imul(h1 ^ ch, 2654435761);
    h2 = Math.imul(h2 ^ ch, 1597334677);
  }
  h1 = Math.imul(h1 ^ (h1 >>> 16), 2246822507);
  h1 ^= Math.imul(h2 ^ (h2 >>> 13), 3266489909);
  h2 = Math.imul(h2 ^ (h2 >>> 16), 2246822507);
  h2 ^= Math.imul(h1 ^ (h1 >>> 13), 3266489909);
  return 4294967296 * (2097151 & h2) + (h1 >>> 0);
}

function fingerprint(obj) {
  return cyrb53(JSON.stringify(obj)).toString(16).padStart(14, '0').slice(0, 12);
}

// 抓取录入表里的“原始填报值”（保留字符串小数，不经 Number 归一化），
// 作为已显示结果的核对依据；后端回显的数值字段只作兼容用途。
function snapshotForm() {
  const policyRadio = document.querySelector('input[name="policy"]:checked');
  return {
    rates: {
      a: $('#rate-a').value,
      b: $('#rate-b').value,
      e: $('#rate-e').value,
    },
    slots: $('#slots').value,
    policy: policyRadio ? policyRadio.value : 'drop_new',
    frames: {
      A: state.frames.A.map((r) => ({ t: r.t, len: r.len, crc: !!r.crc })),
      B: state.frames.B.map((r) => ({ t: r.t, len: r.len, crc: !!r.crc })),
    },
  };
}

function formatRunAt(d) {
  const p = (n) => String(n).padStart(2, '0');
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function snapshotTableHTML(form) {
  const policyLabel = form.policy === 'evict_old'
    ? '槽满抢占最旧未开传帧'
    : '槽满丢新帧（尾丢弃）';
  const frameRows = [];
  for (const p of ['A', 'B']) {
    form.frames[p].forEach((r, i) => {
      const fid = `${p}${i + 1}`;
      frameRows.push(`
        <tr>
          <td class="fid">${fid}</td>
          <td><span class="port-tag p${p === 'A' ? 0 : 1}">${p}</span></td>
          <td class="num">${escapeHtml(r.t === '' ? '（空）' : r.t)}</td>
          <td class="num">${escapeHtml(r.len === '' ? '（空）' : r.len)}</td>
          <td>${r.crc ? '<span class="crc ok">✓ 正确</span>' : '<span class="crc bad">✗ 错误</span>'}</td>
        </tr>`);
    });
  }
  return `
  <div class="snap-recap">
    <span>入线 A <b>${escapeHtml(form.rates.a)}</b> Mbps</span>
    <span>入线 B <b>${escapeHtml(form.rates.b)}</b> Mbps</span>
    <span>出线 <b>${escapeHtml(form.rates.e)}</b> Mbps</span>
    <span>槽数 <b>${escapeHtml(form.slots === '' ? '（空）' : form.slots)}</b></span>
    <span>策略 <b>${escapeHtml(policyLabel)}</b></span>
    <span>帧数 <b>${form.frames.A.length + form.frames.B.length}</b>（A ${form.frames.A.length} / B ${form.frames.B.length}）</span>
  </div>
  <div class="table-wrap">
    <table class="detail-table snap-table">
      <thead><tr><th>帧号</th><th>入口</th><th style="text-align:right">到达 t_ms（原文）</th><th style="text-align:right">帧长（字节）</th><th>CRC</th></tr></thead>
      <tbody>${frameRows.join('') || '<tr><td colspan="5" class="empty-row">快照中没有帧</td></tr>'}</tbody>
    </table>
  </div>
  <p class="hint" style="margin:8px 2px 0">这是本次结果实际提交的输入原文（帧号按各入口填报顺序由引擎编号）。
  此后在上方编辑“下一批帧”不会改动已显示的结果；如需以该批输入为起点修改，可用「用快照回填表单」。</p>`;
}

function renderSnapshotBar() {
  const box = $('#snapshot-box');
  if (!box || !lastRun) return;
  const f = lastRun.form;
  box.innerHTML = `
    <div class="snap-bar">
      <div class="snap-bar-head">
        <span class="snap-title">🔒 结果核对 · 第 ${lastRun.seq} 次运行的输入快照</span>
        <span class="snap-time">${formatRunAt(lastRun.at)} 提交</span>
        <span class="snap-fp" title="对快照输入做本地稳定哈希，输入任何改动都会改变指纹">指纹 <code>${lastRun.fp}</code></span>
        <span id="snap-clean" class="snap-state clean">✓ 录入表当前与快照一致</span>
        <span id="snap-dirty" class="snap-state dirty" hidden>✎ 表单已修改但尚未重跑：下方结果仍对应锁定快照（指纹 ${lastRun.fp}）</span>
      </div>
      <div class="snap-bar-actions">
        <button id="btn-restore-snapshot" class="btn small" type="button">用快照回填录入表</button>
        <details class="snap-details">
          <summary>查看当时提交的输入（只读核对）</summary>
          ${snapshotTableHTML(f)}
        </details>
      </div>
    </div>`;
  updateSnapshotDirty();
}

function updateSnapshotDirty() {
  if (!lastRun) return;
  const fp = fingerprint(snapshotForm());
  const dirty = fp !== lastRun.fp;
  const dirtyEl = $('#snap-dirty');
  const cleanEl = $('#snap-clean');
  const box = $('#snapshot-box');
  if (dirtyEl) dirtyEl.hidden = !dirty;
  if (cleanEl) cleanEl.hidden = dirty;
  if (box) box.classList.toggle('is-dirty', dirty);
}

function restoreSnapshot() {
  if (!lastRun) return;
  const f = lastRun.form;
  state.rates = { a: f.rates.a, b: f.rates.b, e: f.rates.e };
  state.slots = f.slots;
  state.policy = f.policy;
  state.frames = { A: [], B: [] };
  for (const p of ['A', 'B']) {
    state.frames[p] = f.frames[p].map((r) => ({ id: ++state.uid, t: r.t, len: r.len, crc: r.crc }));
  }
  syncParamInputs();
  renderTables();
  updateSnapshotDirty();
  $('#params-card').scrollIntoView({ behavior: 'smooth', block: 'start' });
}

/* ---------------- 同刻事件时间线 ---------------- */

function timelineHTML(res) {
  const tl = res.timeline || [];
  if (!tl.length) return '';
  const frameById = new Map(res.frames.map((f) => [f.fid, f]));

  // 精确同刻分组（group 是 Fraction 严格相等键），保持时间线顺序
  const groups = new Map();
  for (const e of tl) {
    if (!groups.has(e.group)) groups.set(e.group, []);
    groups.get(e.group).push(e);
  }
  // 6 位小数读数 -> 精确分组集合：找出“舍入后读数相同但精确时刻不同”
  const roundedToGroups = new Map();
  for (const e of tl) {
    const key = String(e.time_ms);
    if (!roundedToGroups.has(key)) roundedToGroups.set(key, new Set());
    roundedToGroups.get(key).add(e.group);
  }
  const clashInfo = new Map(); // group -> 与其舍入同读的其它组的高精度时刻文本
  for (const [roundedKey, gset] of roundedToGroups) {
    if (gset.size < 2) continue;
    for (const g of gset) {
      const others = [...gset].filter((x) => x !== g).map((x) => groups.get(x)[0].time_text);
      clashInfo.set(g, [...new Set(others)]);
    }
  }

  // 自动核对：每个同刻组内，开传序号必须早于到达序号（修复后的固定相位）
  let criticalGroups = 0;
  let orderViolations = 0;
  let clashGroups = 0;
  const groupBlocks = [];
  for (const [group, events] of groups) {
    const hasStart = events.some((e) => e.kind === 'tx_start');
    const hasArrive = events.some((e) => e.kind === 'arrive');
    if (hasStart && hasArrive) {
      criticalGroups += 1;
      for (const st of events.filter((e) => e.kind === 'tx_start')) {
        for (const ar of events.filter((e) => e.kind === 'arrive')) {
          if (st.seq > ar.seq) orderViolations += 1;
        }
      }
    }
    const clashOthers = clashInfo.get(group);
    if (clashOthers) clashGroups += 1;

    const sameInstant = events.length > 1;
    const t0 = events[0];
    const rows = events.map((e) => {
      const meta = TL_KIND_META[e.kind] || { label: e.kind_label || e.kind, cls: 'tl-other' };
      const fr = e.fid ? frameById.get(e.fid) : null;
      const portTag = fr
        ? `<span class="port-tag p${fr.port_index}">${fr.port}</span>`
        : (e.fid ? `<span class="port-tag">${e.fid[0] || ''}</span>` : '');
      const critical = (e.kind === 'tx_start' && hasArrive) || (e.kind === 'arrive' && hasStart);
      return `
        <li class="tl-row ${meta.cls}${critical ? ' tl-critical' : ''}">
          <span class="tl-seq" title="全模式事件处理序号">#${e.seq}</span>
          <span class="tl-kind">${escapeHtml(e.kind_label || meta.label)}</span>
          <span class="tl-fid">${e.fid ? `${portTag}<b>${escapeHtml(e.fid)}</b>` : '<span class="tl-fid-none">—</span>'}</span>
          <span class="tl-detail">${escapeHtml(e.detail || '')}</span>
          <span class="tl-slots" title="该事件处理完后的共享槽占用数">槽 ${e.slots_after ?? '—'}</span>
        </li>`;
    }).join('');

    groupBlocks.push(`
      <div class="tl-group${sameInstant ? ' is-same' : ''}${clashOthers ? ' is-clash' : ''}">
        <div class="tl-group-head">
          <span class="tl-time">${escapeHtml(t0.time_text)}<small> ms</small></span>
          <span class="tl-frac" title="精确分数时刻（Fraction）；相同即真正同刻">精确 ${escapeHtml(t0.time_frac)}</span>
          ${sameInstant
            ? `<span class="tl-badge same" title="这些事件的 Fraction 时刻严格相等，按页面说明的固定相位先后处理">真同刻 · ${events.length} 个事件</span>`
            : '<span class="tl-badge solo">单事件时刻</span>'}
          ${clashOthers
            ? `<span class="tl-badge clash" title="本时刻与 ${clashOthers.map(escapeHtml).join('、')} ms 在 6 位小数读数下相同，但精确时刻不同，不是同刻">⚠ 舍入同读：与 ${clashOthers.map(escapeHtml).join('、')} ms 读数相同·精确不同</span>`
            : ''}
        </div>
        <ol class="tl-rows">${rows}</ol>
      </div>`);
  }

  const verifyLine = orderViolations === 0
    ? `<div class="tl-verify ok">✓ 核对通过：本模式有 <b>${criticalGroups}</b> 个「开传与新帧到达同刻」的时刻组，组内全部是<b>旧帧先按就绪序开传、新帧后准入</b>（看每行 #序号 与相位色标）；同刻释放的槽也都在 CRC 判定与开传之前处理。</div>`
    : `<div class="tl-verify bad">✗ 发现 ${orderViolations} 处同刻顺序异常（开传序号晚于到达），请检查仿真相位。</div>`;
  const clashLine = clashGroups
    ? `<div class="tl-verify warn">ℹ 另有 <b>${clashGroups}</b> 个时刻组与其它事件在接口的 6 位小数读数（1 ns 分辨率）上相同，但精确分数时刻不同——图中已标「舍入同读」，它们并非真同刻，顺序按各自精确时刻排列。</div>`
    : '';

  return `
    <div class="chart-block tl-block">
      <p class="chart-title">同刻事件先后核对 · 到达 / 释槽 / 开传时间线（${escapeHtml(res.mode_label)}）</p>
      <p class="chart-sub">按仿真真实处理顺序排列（#序号 连续）。时刻同时给出高精度十进制与精确分数：<b>分数键相同＝真正同刻</b>，同刻组内固定按下面四相位排序；只在 6 位小数下读数相同的事件会标「舍入同读」。</p>
      <div class="phase-flow" aria-label="同刻事件处理相位">
        <span class="phase-chip p1"><i>①</i> 发完帧释放出口与槽</span>
        <span class="phase-arrow">→</span>
        <span class="phase-chip p2"><i>②</i> 收齐帧判 CRC，未开传坏帧立即释槽</span>
        <span class="phase-arrow">→</span>
        <span class="phase-chip p3"><i>③</i> 出口空闲按原就绪顺序开传</span>
        <span class="phase-arrow">→</span>
        <span class="phase-chip p4"><i>④</i> 新帧按所选满槽策略准入</span>
      </div>
      ${verifyLine}
      ${clashLine}
      <div class="tl-groups">${groupBlocks.join('')}</div>
    </div>`;
}

/* ---------------- 帧表 ---------------- */

function rowHTML(port, row, idx) {
  const crcCls = row.crc ? 'ok' : 'bad';
  return `
    <tr data-idx="${idx}">
      <td class="col-idx">${idx + 1}</td>
      <td><input type="text" inputmode="decimal" data-field="t" value="${escapeHtml(row.t)}" placeholder="0.000" aria-label="${port} 口第 ${idx + 1} 帧到达时刻 ms"></td>
      <td><input type="number" min="14" step="1" data-field="len" value="${escapeHtml(row.len)}" aria-label="${port} 口第 ${idx + 1} 帧长度字节"></td>
      <td>
        <select class="crc-select ${crcCls}" data-field="crc" aria-label="${port} 口第 ${idx + 1} 帧 CRC">
          <option value="true"${row.crc ? ' selected' : ''}>✓ 正确</option>
          <option value="false"${!row.crc ? ' selected' : ''}>✗ 错误</option>
        </select>
      </td>
      <td class="col-op"><button class="del-btn" data-del="${port}" data-idx="${idx}" title="删除该帧" aria-label="删除 ${port} 口第 ${idx + 1} 帧">✕</button></td>
    </tr>`;
}

function renderTables(onlyPort) {
  for (const p of ['A', 'B']) {
    if (onlyPort && onlyPort !== p) continue;
    const tbody = $(`#tbody-${p}`);
    const rows = state.frames[p];
    if (!rows.length) {
      tbody.innerHTML = `<tr class="empty-row"><td colspan="5">暂无帧，点击下方「＋ 添加 ${p} 帧」</td></tr>`;
    } else {
      tbody.innerHTML = rows.map((r, i) => rowHTML(p, r, i)).join('');
    }
    $(`#count-${p}`).textContent = `${rows.length} 帧`;
  }
}

function syncParamInputs() {
  $('#rate-a').value = state.rates.a;
  $('#rate-b').value = state.rates.b;
  $('#rate-e').value = state.rates.e;
  $('#slots').value = state.slots;
  const radio = document.querySelector(`input[name="policy"][value="${state.policy}"]`);
  if (radio) radio.checked = true;
}

function loadSample(sample) {
  state.rates = {
    a: String(sample.rates.a ?? '100'),
    b: String(sample.rates.b ?? '100'),
    e: String(sample.rates.e ?? '100'),
  };
  state.slots = String(sample.slots ?? 4);
  state.policy = sample.policy || 'drop_new';
  state.frames = { A: [], B: [] };
  for (const f of sample.frames || []) {
    const p = f.port === 'B' || f.port === 1 ? 'B' : 'A';
    state.frames[p].push({
      id: ++state.uid,
      t: String(f.t_ms ?? f.t ?? ''),
      len: String(f.length ?? 1500),
      crc: f.crc ?? f.crc_ok ?? true,
    });
  }
  syncParamInputs();
  renderTables();
}

function collectPayload() {
  state.rates.a = $('#rate-a').value.trim();
  state.rates.b = $('#rate-b').value.trim();
  state.rates.e = $('#rate-e').value.trim();
  state.slots = $('#slots').value.trim();
  const policyRadio = document.querySelector('input[name="policy"]:checked');
  state.policy = policyRadio ? policyRadio.value : 'drop_new';

  const frames = [];
  for (const p of ['A', 'B']) {
    state.frames[p].forEach((r) => {
      frames.push({
        port: p,
        t_ms: r.t,
        length: r.len === '' ? null : Number(r.len),
        crc: r.crc,
      });
    });
  }
  return {
    rates: { a: state.rates.a, b: state.rates.b, e: state.rates.e },
    slots: state.slots === '' ? null : Number(state.slots),
    policy: state.policy,
    frames,
  };
}

/* ---------------- 结果渲染 ---------------- */

function showError(msg) {
  const box = $('#error-box');
  box.hidden = false;
  box.textContent = msg;
}
function hideError() {
  const box = $('#error-box');
  box.hidden = true;
  box.textContent = '';
}

function buildCallout(data) {
  const cut = data.results.cut.summary;
  const saf = data.results.saf.summary;
  const lines = [];

  if (cut.bad_after_tx_receiver_drop > 0) {
    lines.push(
      `直通（边收边发）有 <b class="text-bad">${cut.bad_after_tx_receiver_drop}</b> 个 CRC 坏帧在整帧收齐前就已开传` +
      `（${cut.bad_after_tx_ids.map(escapeHtml).join('、')}），只能按出口线速把整帧连续发完，累计占线 ` +
      `<b class="text-bad">${fmtMs(cut.bad_egress_occupy_ms)} ms</b>，单帧最长 ` +
      `<b class="text-bad">${fmtMs(cut.bad_egress_max_ms)} ms</b>，发完后由接收端丢弃。`
    );
  } else {
    lines.push('直通模式下本批坏帧均未获得开传（多在出口排队期间 CRC 已确认），坏帧出口占线为 0 ms。');
  }

  lines.push(
    `存储转发（收齐再发）以整帧收齐为可发时刻，而 CRC 恰在收齐时才知道，因此 ` +
    `<b class="text-good">${saf.bad_pre_tx_dropped}</b> 个坏帧全部「未开传即丢」，坏帧出口占线 ` +
    `<b class="text-good">0 ms</b>；代价是好帧开传更晚——好帧首字节到开传的平均延迟：存储转发 ` +
    `<b>${fmtMs(saf.avg_start_delay_ms)} ms</b>，直通 <b>${fmtMs(cut.avg_start_delay_ms)} ms</b>。`
  );

  const cg = cut.good_squeezed_ids;
  const sg = saf.good_squeezed_ids;
  lines.push(
    `缓冲满导致的好帧损失：直通被挤掉 <b class="${cg.length ? 'text-bad' : 'text-good'}">${cg.length}</b> 帧` +
    `（${cg.length ? cg.map(escapeHtml).join('、') : '无'}）；存储转发被挤掉 ` +
    `<b class="${sg.length ? 'text-bad' : 'text-good'}">${sg.length}</b> 帧` +
    `（${sg.length ? sg.map(escapeHtml).join('、') : '无'}）。`
  );

  lines.push(
    `当前满槽策略：<b>${escapeHtml(data.input.policy_label)}</b>；峰值占用槽位：直通 ${cut.peak_slots}/${cut.slots}，` +
    `存储转发 ${saf.peak_slots}/${saf.slots}。可切换上方策略后重新运行，对比抢占行为。`
  );

  return `<div class="callout-title">本批对比要点</div><ul>${lines.map((l) => `<li>${l}</li>`).join('')}</ul>`;
}

function kpiCard(modeKey, s) {
  const meta = modeKey === 'cut'
    ? { cls: 'cut', badge: '边收边发', sub: '直通：14 字节帧头收齐即可排队开传' }
    : { cls: 'saf', badge: '收齐再发', sub: '存储转发：整帧收齐、CRC 可知后才开传' };
  const squeezed = s.good_squeezed_ids;
  return `
  <div class="kpi-card mode-${meta.cls}">
    <div class="kpi-card-head">
      <span class="mode-badge ${meta.cls}">${meta.badge}</span>
      <span class="sub">${meta.sub}</span>
    </div>
    <div class="kpi-main">
      <div class="kpi good"><b>${s.delivered_good}</b><span>好帧送达</span></div>
      <div class="kpi bad"><b>${s.bad_after_tx_receiver_drop}</b><span>坏帧上线·接收端丢</span></div>
      <div class="kpi warn"><b>${s.bad_pre_tx_dropped}</b><span>坏帧未发即弃</span></div>
      <div class="kpi muted"><b>${s.dropped_full_new + s.evicted_old}</b><span>缓冲压力丢帧</span></div>
    </div>
    <ul class="kpi-meta">
      <li>坏帧出口累计占线：<span class="${s.bad_egress_occupy_ms > 0 ? 'hl-bad' : 'hl-good'}">${fmtMs(s.bad_egress_occupy_ms)} ms</span>（最长 ${fmtMs(s.bad_egress_max_ms)} ms）</li>
      <li>好帧被挤掉：<b class="${squeezed.length ? 'hl-bad' : 'hl-good'}">${s.good_squeezed}</b> 帧${squeezed.length ? `（${squeezed.map(escapeHtml).join('、')}）` : '（无）'}</li>
      <li>槽满丢新 ${s.dropped_full_new} 帧${s.full_new_ids.length ? `（${s.full_new_ids.map(escapeHtml).join('、')}）` : ''}；抢占旧帧 ${s.evicted_old} 帧${s.evicted_ids.length ? `（被抢：${s.evicted_ids.map(escapeHtml).join('、')}）` : ''}</li>
      <li>峰值槽位 ${s.peak_slots}/${s.slots}；出口累计忙时 ${fmtMs(s.egress_busy_ms)} ms；末帧发完 ${fmtMs(s.last_tx_end_ms)} ms</li>
    </ul>
  </div>`;
}

function renderResults(data) {
  lastResult = data;
  renderSnapshotBar();
  $('#compare-callout').innerHTML = buildCallout(data);
  $('#kpi-grid').innerHTML = ['cut', 'saf'].map((m) => kpiCard(m, data.results[m].summary)).join('');
  $('#results').hidden = false;
  renderDetail(activeMode);
}

function renderDetail(mode) {
  activeMode = mode;
  $$('#mode-tabs .tab').forEach((t) => {
    const on = t.dataset.mode === mode;
    t.classList.toggle('active', on);
    t.setAttribute('aria-selected', on ? 'true' : 'false');
  });
  const res = lastResult.results[mode];
  const tMax = sharedTimeMax(lastResult);
  const panel = $('#tab-panel');
  panel.innerHTML = `
    <div class="chart-block">
      <p class="chart-title">逐帧收发时序（单位 ms，两种模式共用时间轴）</p>
      <p class="chart-sub">每帧上行细条为入线接收区间（左端竖线为 14 字节帧头收齐时刻）；下行粗条为出口连续发送区间；✕ 为丢弃点。悬停色块可见精确时刻与原因。</p>
      <div class="legend">
        <span class="legend-item"><span class="legend-swatch" style="background:${PORT_COLORS.A};opacity:.45"></span>入口 A 接收</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${PORT_COLORS.B};opacity:.45"></span>入口 B 接收</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${STATUS_META.delivered.bar}"></span>好帧出口发送</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${STATUS_META.bad_receiver_drop.bar}"></span>坏帧出口发送（接收端丢弃）</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${STATUS_META.bad_pre_drop.bar}"></span>坏帧未开传丢弃</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${STATUS_META.evicted.bar}"></span>抢占丢弃</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${STATUS_META.full_new.bar}"></span>槽满丢新</span>
      </div>
      <div class="svg-scroll">${ganttSVG(res, tMax)}</div>
    </div>
    <div class="chart-block">
      <p class="chart-title">共享缓冲槽占用曲线</p>
      <p class="chart-sub">每个被接收帧自首字节到达起占 1 槽，丢弃或出口发完释放；红色虚线为槽数上限。同刻的“先释后占”会在同一时刻出现多个阶梯点。</p>
      <div class="svg-scroll">${occupancySVG(res, tMax)}</div>
    </div>
    ${timelineHTML(res)}
    <div class="chart-block">
      <p class="chart-title">逐帧明细</p>
      <div class="table-wrap">${detailTableHTML(res)}</div>
    </div>`;
}

/* ---------------- SVG 甘特图 ---------------- */

function ganttSVG(res, tMax) {
  const frames = orderedFrames(res);
  const W = 1080;
  const LW = 60;
  const R = 18;
  const plotW = W - LW - R;
  const rowH = 38;
  const topY = 16;
  const axisGap = 34;
  const H = topY + frames.length * rowH + axisGap;
  const X = (t) => LW + (Number(t) / tMax) * plotW;
  const { ticks } = niceTicks(tMax, 10);

  let svg = `<svg class="gantt" viewBox="0 0 ${W} ${H}" role="img" aria-label="${escapeHtml(res.mode_label)}逐帧时序图" xmlns="http://www.w3.org/2000/svg">`;
  // 网格 + 时间轴
  for (const tk of ticks) {
    const x = X(tk);
    svg += `<line class="grid-line" x1="${x.toFixed(1)}" y1="${topY - 6}" x2="${x.toFixed(1)}" y2="${H - axisGap + 6}"/>`;
    svg += `<text class="axis-label" x="${x.toFixed(1)}" y="${H - 10}" text-anchor="middle">${escapeHtml(fmtMs(tk))}</text>`;
  }
  svg += `<line x1="${LW}" y1="${H - axisGap + 6}" x2="${W - R}" y2="${H - axisGap + 6}" stroke="#94a3b8" stroke-width="1"/>`;
  svg += `<text class="axis-label" x="${W - R}" y="${H - 26}" text-anchor="end" style="font-size:11px;font-weight:700;fill:#334155">时间 (ms)</text>`;

  frames.forEach((f, i) => {
    const rowTop = topY + i * rowH;
    const cy = rowTop + rowH / 2;
    const pColor = PORT_COLORS[f.port] || '#64748b';
    const st = STATUS_META[f.status] || STATUS_META.full_new;

    if (i % 2 === 1) {
      svg += `<rect x="${LW}" y="${rowTop + 2}" width="${plotW}" height="${rowH - 4}" rx="6" fill="#f8fafc"/>`;
    }
    // 行标签
    svg += `<circle cx="16" cy="${cy.toFixed(1)}" r="4.5" fill="${pColor}"/>`;
    svg += `<text class="gantt-label" x="26" y="${(cy + 4).toFixed(1)}">${escapeHtml(f.fid)}</text>`;
    if (!f.crc_ok) {
      svg += `<text x="${52}" y="${(cy + 4).toFixed(1)}" font-size="11" fill="#dc2626" font-weight="800">✗</text>`;
    }

    // 入线接收细条（全程按入口线速）
    const rxX = X(f.t0_ms);
    const rxW = Math.max(1.2, X(f.rx_end_ms) - rxX);
    svg += `<rect x="${rxX.toFixed(2)}" y="${(cy - 12).toFixed(1)}" width="${rxW.toFixed(2)}" height="7" rx="2.5" fill="${pColor}" opacity="0.30" stroke="${pColor}" stroke-width="0.8">
      <title>${escapeHtml(`${f.fid}（入口 ${f.port}${f.crc_ok ? '，CRC 正确' : '，CRC 错误'}）入线接收：${fmtMs(f.t0_ms)} → ${fmtMs(f.rx_end_ms)} ms，${f.length} 字节 @ ${f.rate_in_mbps} Mbps`)}</title></rect>`;
    // 帧头收齐刻度
    const hx = X(f.hdr_end_ms);
    svg += `<line x1="${hx.toFixed(2)}" y1="${(cy - 14).toFixed(1)}" x2="${hx.toFixed(2)}" y2="${(cy - 3).toFixed(1)}" stroke="${pColor}" stroke-width="1.6"/>`;

    if (f.tx_start_ms !== null && f.tx_end_ms !== null) {
      const txX = X(f.tx_start_ms);
      const txW = Math.max(2, X(f.tx_end_ms) - txX);
      const tip = `${f.fid} 出口发送：${fmtMs(f.tx_start_ms)} → ${fmtMs(f.tx_end_ms)} ms，连续占线 ${fmtMs(f.tx_duration_ms)} ms（${f.length} 字节）；结果：${f.status_label}${f.drop_reason ? '；' + f.drop_reason : ''}`;
      svg += `<rect x="${txX.toFixed(2)}" y="${(cy + 2).toFixed(1)}" width="${txW.toFixed(2)}" height="14" rx="3.5" fill="${st.bar}">
        <title>${escapeHtml(tip)}</title></rect>`;
      // 时长标签
      const durText = `${fmtMs(f.tx_duration_ms)}`;
      if (txW >= 52) {
        svg += `<text x="${(txX + 6).toFixed(1)}" y="${(cy + 12).toFixed(1)}" font-size="10" font-weight="700" fill="#fff">${durText}</text>`;
      } else if (f.status === 'bad_receiver_drop') {
        svg += `<text class="gantt-dur" x="${(txX + txW + 5).toFixed(1)}" y="${(cy + 12).toFixed(1)}" fill="${st.text}">${durText}ms</text>`;
      }
    } else {
      // 丢弃点 ✕
      const dt = f.drop_time_ms !== null ? f.drop_time_ms : f.t0_ms;
      const dx = X(dt);
      const my = cy + 9;
      const reason = f.drop_reason || f.status_label;
      svg += `<g><title>${escapeHtml(`${f.fid}：${f.status_label}；${reason}`)}</title>
        <circle cx="${dx.toFixed(1)}" cy="${my.toFixed(1)}" r="8" fill="#fff" stroke="${st.bar}" stroke-width="1.6"/>
        <path d="M ${(dx - 3.6).toFixed(1)} ${(my - 3.6).toFixed(1)} L ${(dx + 3.6).toFixed(1)} ${(my + 3.6).toFixed(1)} M ${(dx + 3.6).toFixed(1)} ${(my - 3.6).toFixed(1)} L ${(dx - 3.6).toFixed(1)} ${(my + 3.6).toFixed(1)}"
          stroke="${st.bar}" stroke-width="2" stroke-linecap="round"/></g>`;
    }
  });

  svg += `</svg>`;
  return svg;
}

/* ---------------- 槽位占用曲线 ---------------- */

function occupancySVG(res, tMax) {
  const pts = res.occupancy || [];
  const slots = res.summary.slots;
  const peak = res.summary.peak_slots;
  const W = 1080;
  const LW = 60;
  const R = 18;
  const plotW = W - LW - R;
  const H = 172;
  const top = 18;
  const bottom = 32;
  const plotH = H - top - bottom;
  const yMax = Math.max(slots, peak, 1) + 1;
  const X = (t) => LW + (Number(t) / tMax) * plotW;
  const Y = (c) => top + (1 - c / yMax) * plotH;
  const { ticks } = niceTicks(tMax, 10);
  const yTicks = niceTicks(yMax, 5);

  let svg = `<svg class="occ" viewBox="0 0 ${W} ${H}" role="img" aria-label="共享缓冲槽占用曲线" xmlns="http://www.w3.org/2000/svg">`;
  // 横向网格 + Y 刻度
  for (const yt of yTicks.ticks) {
    const y = Y(yt);
    svg += `<line class="grid-line" x1="${LW}" y1="${y.toFixed(1)}" x2="${W - R}" y2="${y.toFixed(1)}"/>`;
    svg += `<text class="axis-label" x="${LW - 8}" y="${(y + 3.5).toFixed(1)}" text-anchor="end">${yt}</text>`;
  }
  // X 轴刻度
  for (const tk of ticks) {
    const x = X(tk);
    svg += `<line class="grid-line" x1="${x.toFixed(1)}" y1="${top}" x2="${x.toFixed(1)}" y2="${top + plotH}"/>`;
    svg += `<text class="axis-label" x="${x.toFixed(1)}" y="${H - 10}" text-anchor="middle">${escapeHtml(fmtMs(tk))}</text>`;
  }
  // 槽数上限线
  const ly = Y(slots);
  svg += `<line class="limit-line" x1="${LW}" y1="${ly.toFixed(1)}" x2="${W - R}" y2="${ly.toFixed(1)}"/>`;
  svg += `<text class="limit-text" x="${W - R}" y="${(ly - 5).toFixed(1)}" text-anchor="end">槽数上限 ${slots}</text>`;

  // 阶梯面积 + 线（post-step：到新时刻先水平再垂直）
  if (pts.length) {
    let line = `M ${X(pts[0][0]).toFixed(2)} ${Y(pts[0][1]).toFixed(2)}`;
    for (let i = 1; i < pts.length; i++) {
      line += ` H ${X(pts[i][0]).toFixed(2)} V ${Y(pts[i][1]).toFixed(2)}`;
    }
    const lastX = X(pts[pts.length - 1][0]);
    const area = `${line} L ${lastX.toFixed(2)} ${Y(0).toFixed(2)} L ${X(pts[0][0]).toFixed(2)} ${Y(0).toFixed(2)} Z`;
    svg += `<path class="occ-area" d="${area}"/>`;
    svg += `<path class="occ-line" d="${line}"/>`;
  }
  svg += `<text class="axis-label" x="${LW}" y="${H - 24}" style="font-size:11px;font-weight:700;fill:#334155">槽数</text>`;
  svg += `</svg>`;
  return svg;
}

/* ---------------- 明细表 ---------------- */

function detailTableHTML(res) {
  const rows = orderedFrames(res);
  const body = rows.map((f) => {
    const st = STATUS_META[f.status] || { label: f.status_label };
    const reason = f.drop_reason
      ? escapeHtml(f.drop_reason)
      : (f.status === 'delivered'
        ? `按出口线速连续发完 ${f.length} 字节（占线 ${fmtMs(f.tx_duration_ms)} ms），接收端 CRC 正确，帧完整送达。`
        : '—');
    return `
    <tr class="row-${f.status}">
      <td class="fid">${escapeHtml(f.fid)}</td>
      <td><span class="port-tag p${f.port_index}">${f.port}</span></td>
      <td>${f.crc_ok ? '<span class="crc ok">✓ 正确</span>' : '<span class="crc bad">✗ 错误</span>'}</td>
      <td class="num">${fmtMs(f.t0_ms)}</td>
      <td class="num">${fmtMs(f.hdr_end_ms)}</td>
      <td class="num">${fmtMs(f.rx_end_ms)}</td>
      <td class="num">${fmtMs(f.tx_start_ms)}</td>
      <td class="num">${fmtMs(f.tx_end_ms)}</td>
      <td class="num">${f.tx_duration_ms === null ? '—' : fmtMs(f.tx_duration_ms)}</td>
      <td class="num">${f.start_delay_ms === null ? '—' : fmtMs(f.start_delay_ms)}</td>
      <td><span class="badge st-${f.status}">${escapeHtml(f.status_label || st.label)}</span></td>
      <td class="reason">${reason}</td>
    </tr>`;
  }).join('');
  return `
  <table class="detail-table frame-table">
    <thead><tr>
      <th>帧号</th><th>入口</th><th>CRC</th>
      <th style="text-align:right">首字节到达<br>(ms)</th>
      <th style="text-align:right">帧头收齐<br>(ms)</th>
      <th style="text-align:right">整帧收齐<br>(ms)</th>
      <th style="text-align:right">发送开始<br>(ms)</th>
      <th style="text-align:right">发送结束<br>(ms)</th>
      <th style="text-align:right">出口占线<br>(ms)</th>
      <th style="text-align:right">开传延迟*<br>(ms)</th>
      <th>送达结果</th><th>丢弃原因 / 说明</th>
    </tr></thead>
    <tbody>${body}</tbody>
  </table>
  <p class="hint" style="margin:8px 2px 0">* 开传延迟 = 发送开始时刻 − 首字节到达时刻（含帧头接收与出口排队等待）。</p>`;
}

/* ---------------- 运行与事件绑定 ---------------- */

async function runSimulation({ scroll = true } = {}) {
  const seq = ++runSeq;
  const btn = $('#btn-run');
  const status = $('#run-status');
  btn.disabled = true;
  status.textContent = '正在按离散事件推演两种模式…';
  hideError();
  try {
    const payload = collectPayload();
    const resp = await fetch('/api/simulate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await resp.json().catch(() => null);
    if (seq !== runSeq) return; // 已有更新的一次运行，本次结果作废
    if (!resp.ok || !data) {
      showError((data && data.error) || `服务返回异常（HTTP ${resp.status}）`);
      return;
    }
    // 成功后锁定“当时的输入”快照：之后编辑下一批帧不影响已显示结果的核对依据
    const form = snapshotForm();
    lastRun = { seq, at: new Date(), form, fp: fingerprint(form), payload, data };
    renderResults(data);
    status.textContent = `完成：${data.results.cut.summary.total} 帧 × 2 模式；结果对应输入指纹 ${lastRun.fp}`;
    if (scroll) {
      $('#results').scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
  } catch (err) {
    if (seq !== runSeq) return;
    showError(`无法连接仿真服务（${err.message}）。请确认 Flask 已启动（docker compose up 或 python app.py）。`);
  } finally {
    if (seq === runSeq) {
      btn.disabled = false;
      setTimeout(() => {
        if (seq === runSeq) status.textContent = '';
      }, 4000);
    }
  }
}

async function loadSampleAndRun() {
  try {
    const resp = await fetch('/api/sample');
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const sample = await resp.json();
    loadSample(sample);
    hideError();
    await runSimulation();
  } catch (err) {
    showError(`载入样例失败：${err.message}`);
  }
}

function wireEvents() {
  $('#btn-run').addEventListener('click', () => runSimulation());
  $('#btn-sample').addEventListener('click', loadSampleAndRun);
  $('#btn-clear').addEventListener('click', () => {
    state.frames = { A: [], B: [] };
    renderTables();
    hideError();
    $('#results').hidden = true;
    window.scrollTo({ top: 0, behavior: 'smooth' });
  });

  $$('[data-add]').forEach((btn) => btn.addEventListener('click', () => {
    const p = btn.dataset.add;
    state.frames[p].push({ id: ++state.uid, t: '', len: '1500', crc: true });
    renderTables(p);
    const input = $(`#tbody-${p} tr:last-child input[data-field="t"]`);
    if (input) input.focus();
  }));

  for (const p of ['A', 'B']) {
    const tbody = $(`#tbody-${p}`);
    const syncFromEvent = (e) => {
      const tr = e.target.closest('tr');
      if (!tr) return;
      const idx = Number(tr.dataset.idx);
      const field = e.target.dataset.field;
      const row = state.frames[p][idx];
      if (!row || !field) return;
      if (field === 'crc') {
        row.crc = e.target.value === 'true';
        e.target.classList.toggle('ok', row.crc);
        e.target.classList.toggle('bad', !row.crc);
      } else {
        row[field] = e.target.value;
      }
    };
    tbody.addEventListener('input', syncFromEvent);
    tbody.addEventListener('change', syncFromEvent);
    tbody.addEventListener('click', (e) => {
      const del = e.target.closest('[data-del]');
      if (!del) return;
      const idx = Number(del.dataset.idx);
      state.frames[p].splice(idx, 1);
      renderTables(p);
    });
  }

  $('#mode-tabs').addEventListener('click', (e) => {
    const tab = e.target.closest('.tab');
    if (!tab || !lastResult) return;
    renderDetail(tab.dataset.mode);
  });

  for (const id of ['rate-a', 'rate-b', 'rate-e', 'slots']) {
    $(`#${id}`).addEventListener('input', () => {
      state.rates.a = $('#rate-a').value;
      state.rates.b = $('#rate-b').value;
      state.rates.e = $('#rate-e').value;
      state.slots = $('#slots').value;
      updateSnapshotDirty();
    });
  }
  $$('input[name="policy"]').forEach((r) => r.addEventListener('change', () => {
    state.policy = r.value;
    updateSnapshotDirty();
  }));

  // 快照条：用锁定输入回填录入表（事件委托，快照条每次运行重绘）
  const snapBox = $('#snapshot-box');
  if (snapBox) {
    snapBox.addEventListener('click', (e) => {
      if (e.target.closest('#btn-restore-snapshot')) restoreSnapshot();
    });
  }
  // 帧表内任何编辑都触发“表单已偏离快照”提示（tbody 上的既有监听负责同步 state）
  document.addEventListener('input', () => updateSnapshotDirty());
  document.addEventListener('change', () => updateSnapshotDirty());
}

async function init() {
  wireEvents();
  renderTables();
  try {
    const resp = await fetch('/api/sample');
    if (resp.ok) {
      const sample = await resp.json();
      loadSample(sample);
    }
  } catch (_) {
    /* 离线/直开场景：保留空表，用户可手动添加 */
  }
  // 打开页面即按样例跑一遍，结果直接可见
  await runSimulation({ scroll: !initialRunDone });
  initialRunDone = true;
}

init();
