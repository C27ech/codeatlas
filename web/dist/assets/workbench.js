/**
 * CodeAtlas 实用代码索引工作台（原生 ES 模块，零前端编译依赖）
 *
 * 所有浏览与查询均直接走后端 SQLite 按需索引接口：
 * - GET  /api/index/status
 * - GET  /api/index/files
 * - GET  /api/index/entities
 * - GET  /api/index/source
 * - POST /api/query   (v = "ca-index-1": locate / inspect / trace / compare)
 */

const OWNERSHIP_NAV_STORAGE_PREFIX = 'codeatlas.ownership.nav.v1';

const state = {
  snapshotId: null,
  currentSnapshotId: null,
  snapshots: [],
  leftTab: 'files',      // 'files' | 'symbols'
  rightTab: 'inspect',   // 'inspect' | 'trace' | 'compare' | 'graph'
  files: [],
  filesTotal: 0,
  symbols: [],
  currentFile: null,     // { path, language, content, entities, operations }
  activeLine: null,
  selectedTarget: '',    // 当前检查器锁定的实体 ID 或符号名
  selectedEntity: null,  // 最近一次 inspect 到的实体信息
  compareAnchor: '',     // 设为对比左项的函数 ID/名称
  traceFilter: { kind: '', module: '', shape: '', detailOffset: 0 },
  compareFilter: { kind: '', peer: '', detailOffset: 0 },
  inspectData: null,
  traceData: null,
  compareData: null,
  ownershipOverview: null,
};

const $ = (id) => document.getElementById(id);

function esc(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function showBanner(msg, isError = false) {
  const bar = $('status-bar');
  if (!msg) {
    bar.classList.add('hidden');
    bar.textContent = '';
    return;
  }
  bar.textContent = msg;
  bar.classList.toggle('is-error', Boolean(isError));
  bar.classList.remove('hidden');
}

async function apiGet(path, params = {}) {
  const sp = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== null && v !== '') sp.set(k, String(v));
  }
  const url = sp.toString() ? `${path}?${sp}` : path;
  const resp = await fetch(url, { headers: { Accept: 'application/json' }, cache: 'no-store' });
  const data = await resp.json().catch(() => null);
  if (!resp.ok) {
    throw new Error(data?.error?.message || `请求失败 (${resp.status})`);
  }
  return data;
}

async function apiPost(path, body) {
  const resp = await fetch(path, {
    method: 'POST',
    headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const data = await resp.json().catch(() => null);
  if (!resp.ok) {
    throw new Error(data?.error?.message || `请求失败 (${resp.status})`);
  }
  return data;
}

async function queryIndex(op, args) {
  if (!state.snapshotId) throw new Error('当前尚无可用快照，请先点击右上角构建索引');
  const cleanArgs = {};
  for (const [k, v] of Object.entries(args)) {
    if (v !== undefined && v !== null && v !== '') cleanArgs[k] = v;
  }
  const res = await apiPost('/api/query', {
    v: 'ca-index-1',
    snapshot: state.snapshotId,
    op,
    args: cleanArgs,
  });
  if (res.status !== 'ok') {
    throw new Error(res.message || res.error || '查询未成功');
  }
  return res;
}

function kindTagClass(kind) {
  if (kind === 'write') return 'wb-tag wb-tag--write';
  if (kind === 'read') return 'wb-tag wb-tag--read';
  if (kind === 'call') return 'wb-tag wb-tag--call';
  return 'wb-tag wb-tag--branch';
}

function kindShort(kind) {
  return { write: '写', read: '读', call: '调', branch: '支', function: 'fn', field: '字段', type: '类型' }[kind] || kind || '·';
}

/* ---------------- 初始化与快照切换 ---------------- */

async function loadWorkspace(snapshotId = null) {
  showBanner('');
  try {
    const status = await apiGet('/api/index/status', { snapshot_id: snapshotId });
    state.currentSnapshotId = status.current_snapshot_id;
    state.snapshotId = status.snapshot_id || status.current_snapshot_id;
    state.snapshots = status.snapshots || [];

    $('ws-root').textContent = status.workspace?.root_name || status.workspace?.name || '工作区';
    $('ws-root').title = status.workspace?.root || '';

    const sel = $('snapshot-select');
    sel.innerHTML = '';
    if (!state.snapshots.length) {
      const opt = document.createElement('option');
      opt.value = '';
      opt.textContent = '无快照';
      sel.appendChild(opt);
      $('ws-stats').textContent = '未建库';
      return;
    }
    for (const s of state.snapshots) {
      const opt = document.createElement('option');
      opt.value = s.id;
      const mark = s.id === state.currentSnapshotId ? '当前' : '历史';
      opt.textContent = `S${s.seq} (${mark}) · ${s.label || s.id.slice(0, 14)}`;
      if (s.id === state.snapshotId) opt.selected = true;
      sel.appendChild(opt);
    }

    const st = status.snapshot?.stats || {};
    $('ws-stats').textContent = `文件 ${st.files ?? 0} · 函数 ${st.functions ?? 0} · 字段 ${st.fields ?? 0} · 操作 ${st.operations ?? 0}`;

    await Promise.all([
      loadFileList($('left-filter').value),
      loadInitialSymbols(),
      checkOwnershipManifest(),
    ]);

    if (state.files.length && (!state.currentFile || !state.files.some((f) => f.path === state.currentFile.path))) {
      await openSourceFile(state.files[0].path);
    } else if (state.currentFile) {
      await openSourceFile(state.currentFile.path, state.activeLine);
    }
  } catch (err) {
    showBanner(`加载索引状态失败：${err.message}`, true);
  }
}

async function loadFileList(q = '') {
  if (!state.snapshotId) return;
  const res = await apiGet('/api/index/files', { snapshot_id: state.snapshotId, q, limit: 300 });
  state.files = res.files || [];
  state.filesTotal = res.total ?? state.files.length;
  $('count-files').textContent = String(state.filesTotal);
  if (state.leftTab === 'files') renderLeftList();
}

async function loadInitialSymbols(path = null) {
  if (!state.snapshotId) return;
  const res = await apiGet('/api/index/entities', {
    snapshot_id: state.snapshotId,
    path: path || undefined,
    limit: 150,
  });
  state.symbols = res.entities || [];
  $('count-symbols').textContent = String(state.symbols.length + (res.has_more ? '+' : ''));
  if (state.leftTab === 'symbols') renderLeftList();
}

/* ---------------- 左栏渲染 ---------------- */

function renderLeftList() {
  const box = $('left-list');
  if (state.leftTab === 'files') {
    if (!state.files.length) {
      box.innerHTML = '<div class="wb-empty">无匹配文件。</div>';
      return;
    }
    box.innerHTML = state.files.map((f) => {
      const active = state.currentFile?.path === f.path ? ' is-active' : '';
      return `
        <button type="button" class="wb-list-item${active}" data-open-file="${esc(f.path)}">
          <div class="wb-list-top">
            <span class="wb-list-name mono">${esc(f.path)}</span>
            <span class="wb-tag">${esc(f.language || 'src')}</span>
          </div>
          <div class="wb-list-sub">符号 ${f.entities} · 操作 ${f.operations}</div>
        </button>`;
    }).join('');
    box.querySelectorAll('[data-open-file]').forEach((btn) => {
      btn.addEventListener('click', () => openSourceFile(btn.getAttribute('data-open-file')));
    });
    return;
  }

  if (!state.symbols.length) {
    box.innerHTML = '<div class="wb-empty">无匹配符号。可在上方过滤框输入名称或词元按回车执行 locate。</div>';
    return;
  }
  box.innerHTML = state.symbols.map((s) => {
    const active = state.selectedTarget === s.id ? ' is-active' : '';
    const loc = s.path ? `${s.path}:${s.line || 1}` : (s.language || '');
    const matchInfo = s.matched_by ? ` · ${s.matched_by}` : '';
    return `
      <button type="button" class="wb-list-item${active}" data-select-entity="${esc(s.id)}" data-path="${esc(s.path || '')}" data-line="${s.line || 1}">
        <div class="wb-list-top">
          <span class="wb-list-name mono">${esc(s.qualified || s.name)}</span>
          <span class="wb-tag">${esc(kindShort(s.kind))}</span>
        </div>
        <div class="wb-list-sub mono">${esc(loc)}${esc(matchInfo)}</div>
      </button>`;
  }).join('');
  box.querySelectorAll('[data-select-entity]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const eid = btn.getAttribute('data-select-entity');
      const path = btn.getAttribute('data-path');
      const line = Number(btn.getAttribute('data-line') || 1);
      if (path) await openSourceFile(path, line);
      await selectEntity(eid, 'inspect');
    });
  });
}

/* ---------------- 中栏：源码加载与行级标记 ---------------- */

async function openSourceFile(path, highlightLine = null) {
  if (!path || !state.snapshotId) return;
  try {
    if (!state.currentFile || state.currentFile.path !== path) {
      const src = await apiGet('/api/index/source', { snapshot_id: state.snapshotId, path });
      state.currentFile = src;
    }
    state.activeLine = highlightLine;
    renderSourceFile();
    if (state.leftTab === 'files') renderLeftList();
  } catch (err) {
    showBanner(`读取文件 ${path} 失败：${err.message}`, true);
  }
}

function renderSourceFile() {
  const file = state.currentFile;
  const body = $('source-body');
  if (!file) {
    body.innerHTML = '<div class="wb-empty">未选择文件</div>';
    return;
  }
  $('src-path').textContent = file.path;
  $('src-info').textContent = `${file.language || 'text'} · ${file.lines} 行 · ${(file.entities || []).length} 个定义 · ${(file.operations || []).length} 处操作`;

  const outline = $('src-outline');
  outline.innerHTML = '<option value="">文件内符号跳转…</option>' + (file.entities || []).map((e) => (
    `<option value="${esc(e.id)}" data-line="${e.line || 1}">L${e.line || 1} [${esc(kindShort(e.kind))}] ${esc(e.qualified || e.name)}</option>`
  )).join('');

  const opsByLine = new Map();
  for (const op of file.operations || []) {
    if (!op.line) continue;
    if (!opsByLine.has(op.line)) opsByLine.set(op.line, []);
    opsByLine.get(op.line).push(op);
  }
  const entByLine = new Map();
  for (const ent of file.entities || []) {
    if (ent.line && !entByLine.has(ent.line)) entByLine.set(ent.line, ent);
  }

  const lines = (file.content || '').split('\n');
  const rowsHtml = lines.map((text, idx) => {
    const ln = idx + 1;
    const ops = opsByLine.get(ln) || [];
    const ent = entByLine.get(ln);
    const activeCls = state.activeLine === ln ? ' is-active' : '';
    const badges = ops.slice(0, 3).map((op) => (
      `<button type="button" class="wb-op-dot ${kindTagClass(op.kind)}" data-op-id="${esc(op.id)}" data-caller="${esc(op.caller || '')}" title="${esc(op.kind)}: ${esc(op.label || op.shape || op.id)}">${esc(kindShort(op.kind))}</button>`
    )).join('');
    const defAttr = ent ? ` data-ent-id="${esc(ent.id)}"` : '';
    return `<tr class="wb-code-row${activeCls}" id="src-L${ln}" data-line="${ln}"${defAttr}>
      <td class="wb-code-ln">${ln}</td>
      <td class="wb-code-ops">${badges}</td>
      <td class="wb-code-text">${esc(text) || ' '}</td>
    </tr>`;
  }).join('');

  body.innerHTML = `<table class="wb-code-table"><tbody>${rowsHtml}</tbody></table>`;

  body.querySelectorAll('[data-op-id]').forEach((btn) => {
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      const opId = btn.getAttribute('data-op-id');
      selectEntity(opId, 'inspect');
    });
  });

  body.querySelectorAll('.wb-code-row').forEach((row) => {
    row.addEventListener('click', () => {
      const ln = Number(row.getAttribute('data-line'));
      state.activeLine = ln;
      body.querySelectorAll('.wb-code-row.is-active').forEach((el) => el.classList.remove('is-active'));
      row.classList.add('is-active');
      const eid = row.getAttribute('data-ent-id');
      if (eid) {
        selectEntity(eid, state.rightTab);
      } else {
        const lineOps = opsByLine.get(ln);
        if (lineOps && lineOps.length) selectEntity(lineOps[0].caller || lineOps[0].id, 'inspect');
      }
    });
  });

  if (state.activeLine) {
    const row = document.getElementById(`src-L${state.activeLine}`);
    if (row) row.scrollIntoView({ block: 'center' });
  }
}

/* ---------------- 右栏：inspect / trace / compare / graph ---------------- */

async function selectEntity(target, tab = 'inspect') {
  if (!target) return;
  state.selectedTarget = target;
  state.rightTab = tab;
  syncRightTabs();
  if (state.leftTab === 'symbols') renderLeftList();
  await refreshRightPane();
}

function syncRightTabs() {
  document.querySelectorAll('[data-right-tab]').forEach((btn) => {
    btn.classList.toggle('is-active', btn.getAttribute('data-right-tab') === state.rightTab);
  });
}

async function refreshRightPane() {
  const box = $('right-body');
  const target = state.selectedTarget;
  if (!target) {
    box.innerHTML = '<div class="wb-empty">未选择符号或查询目标。</div>';
    return;
  }
  box.innerHTML = '<div class="wb-empty">正在查询 SQLite 索引…</div>';
  try {
    // 始终拉取轻量 inspect 作为头部定位与关系图数据源（单目标时）
    if (!state.compareFilter.peer || state.rightTab !== 'compare') {
      state.inspectData = await queryIndex('inspect', {
        target,
        limit: 30,
      });
      state.selectedEntity = (state.inspectData.rows || [])[0] || null;
    }

    if (state.rightTab === 'trace') {
      state.traceData = await queryIndex('trace', {
        target,
        kind: state.traceFilter.kind || undefined,
        module: state.traceFilter.module || undefined,
        shape: state.traceFilter.shape || undefined,
        detail_offset: state.traceFilter.detailOffset || 0,
        limit: 25,
      });
    } else if (state.rightTab === 'compare') {
      if (state.compareFilter.peer) {
        state.compareData = await queryIndex('compare', {
          target,
          peer_target: state.compareFilter.peer,
        });
      } else {
        state.compareData = await queryIndex('compare', {
          target,
          kind: state.compareFilter.kind || undefined,
          detail_offset: state.compareFilter.detailOffset || 0,
          limit: 25,
        });
      }
    }

    renderInspectorHeader();
    if (state.rightTab === 'inspect') renderInspectView();
    else if (state.rightTab === 'trace') renderTraceView();
    else if (state.rightTab === 'compare') renderCompareView();
    else if (state.rightTab === 'graph') renderGraphView();

    syncOwnershipWithSelection();
  } catch (err) {
    box.innerHTML = `<div class="wb-empty">查询失败：${esc(err.message)}</div>`;
  }
}

function renderInspectorHeader() {
  const head = $('insp-header');
  const ent = state.selectedEntity;
  if (!ent) {
    head.innerHTML = `<span class="wb-insp-name mono">${esc(state.selectedTarget)}</span>`;
    return;
  }
  const title = ent.qualified || ent.name || ent.label || ent.id;
  const isFn = ent.kind === 'function';
  let compareBtns = '';
  if (isFn) {
    const isAnchor = state.compareAnchor === ent.id;
    compareBtns += `<button type="button" class="wb-btn wb-btn--xs" id="btn-set-anchor" title="将该函数设为双函数结构对比的左侧基准">${isAnchor ? '已设为基准' : '设为对比基准'}</button>`;
    if (state.compareAnchor && state.compareAnchor !== ent.id) {
      compareBtns += `<button type="button" class="wb-btn wb-btn--xs wb-btn--primary" id="btn-diff-anchor" title="与已设基准函数进行结构对比">与基准对比</button>`;
    }
  }
  head.innerHTML = `
    <span class="wb-insp-name mono" title="${esc(ent.id)}">
      <span class="${kindTagClass(ent.kind)}">${esc(kindShort(ent.kind))}</span>
      ${esc(title)}
    </span>
    <div class="wb-insp-btns">${compareBtns}</div>
  `;
  const btnAnchor = $('btn-set-anchor');
  if (btnAnchor) {
    btnAnchor.addEventListener('click', () => {
      state.compareAnchor = ent.id;
      showBanner(`已将 ${title} 设为对比基准；再选择另一个函数点击“与基准对比”即可查看结构差异。`);
      renderInspectorHeader();
    });
  }
  const btnDiff = $('btn-diff-anchor');
  if (btnDiff) {
    btnDiff.addEventListener('click', () => {
      const leftTarget = state.compareAnchor;
      state.selectedTarget = leftTarget;
      state.compareFilter.peer = ent.id;
      $('query-op').value = 'compare';
      $('query-target').value = leftTarget;
      $('query-peer').value = ent.id;
      $('query-peer').classList.remove('hidden');
      state.rightTab = 'compare';
      syncRightTabs();
      refreshRightPane();
    });
  }
}

function renderInspectView() {
  const box = $('right-body');
  const rows = state.inspectData?.rows || [];
  if (!rows.length) {
    box.innerHTML = '<div class="wb-empty">索引中未找到该目标。</div>';
    return;
  }
  box.innerHTML = rows.map((r) => {
    const loc = r.path ? `${r.path}:${r.line || 1}` : '无源码坐标';
    const counts = r.counts || [];
    const edges = r.edges || [];
    const countsHtml = counts.length
      ? `<div class="wb-chips">${counts.map((c) => (
          `<button type="button" class="wb-chip mono" data-drill-module="${esc(c.module)}" data-drill-kind="${esc(c.kind)}" title="点击在追踪明细中展开">${esc(c.module)} · ${esc(c.kind)} ×${c.n}</button>`
        )).join('')}</div>`
      : '<span class="wb-muted">无关联操作统计</span>';

    const edgesHtml = edges.length
      ? edges.map((e) => {
          const isOut = e.src === r.id;
          const peer = isOut ? e.dst : e.src;
          const dir = isOut ? '→' : '←';
          const ploc = e.peer_location?.path ? `${e.peer_location.path}:${e.peer_location.line || 1}` : '';
          const guards = (e.guards && e.guards.length) ? `<div class="wb-muted mono">条件: ${esc(e.guards.join(' && '))}</div>` : '';
          return `<div class="wb-card">
            <div class="wb-card-top">
              <span class="mono"><span class="wb-tag">${esc(e.kind)}</span> ${dir} <button type="button" class="wb-link mono" data-jump-entity="${esc(peer)}" data-jump-path="${esc(e.peer_location?.path || '')}" data-jump-line="${e.peer_location?.line || 1}">${esc(peer)}</button></span>
              <span class="wb-muted">${esc(e.certainty || '')}</span>
            </div>
            ${ploc ? `<div class="wb-muted mono">${esc(ploc)}</div>` : ''}
            ${guards}
          </div>`;
        }).join('')
      : '<div class="wb-muted">无直接关联边</div>';

    return `
      <div class="wb-section">
        <div class="wb-section-title">定义与身份</div>
        <div class="wb-kv">
          <div>位置：<button type="button" class="wb-link mono" data-open-loc="${esc(r.path || '')}" data-open-line="${r.line || 1}">${esc(loc)}</button></div>
          ${r.owner_type ? `<div>所属类型：<span class="mono">${esc(r.owner_type)}</span></div>` : ''}
          ${r.caller ? `<div>所属函数：<button type="button" class="wb-link mono" data-jump-entity="${esc(r.caller)}">${esc(r.caller)}</button></div>` : ''}
          ${r.shape ? `<div>参数化骨架：<span class="mono">${esc(r.shape)}</span></div>` : ''}
          <div class="wb-muted mono">ID: ${esc(r.id)}</div>
        </div>
        ${r.source_line ? `<pre class="wb-snippet">${esc(r.source_line.trim())}</pre>` : ''}
      </div>
      <div class="wb-section">
        <div class="wb-section-title">模块 × 操作分布（点击下钻到追踪明细）</div>
        ${countsHtml}
      </div>
      ${Array.isArray(r.peers) && r.peers.length ? `
      <div class="wb-section">
        <div class="wb-section-title">平行实现候选 (${r.peers.length})</div>
        ${r.peers.map((p) => `
          <div class="wb-card">
            <div class="wb-card-top">
              <button type="button" class="wb-link mono" data-jump-entity="${esc(p.id)}" data-jump-path="${esc(p.path || '')}" data-jump-line="${p.line || 1}">${esc(p.qualified || p.name)}</button>
              <button type="button" class="wb-btn wb-btn--xs wb-btn--primary" data-quick-compare-left="${esc(r.id)}" data-quick-compare-right="${esc(p.id)}">与它对比</button>
            </div>
            <div class="wb-muted mono">${esc(p.path || '')}:${p.line || 1} · ${esc(p.basis || '')}</div>
          </div>
        `).join('')}
      </div>` : ''}
      <div class="wb-section">
        <div class="wb-section-title">直接关系边 (${edges.length}${r.more_edges ? '+' : ''})</div>
        ${edgesHtml}
      </div>
    `;
  }).join('');

  bindJumpHandlers(box);
  box.querySelectorAll('[data-quick-compare-right]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const leftId = btn.getAttribute('data-quick-compare-left');
      const rightId = btn.getAttribute('data-quick-compare-right');
      state.selectedTarget = leftId;
      state.compareFilter.peer = rightId;
      $('query-op').value = 'compare';
      $('query-target').value = leftId;
      $('query-peer').value = rightId;
      $('query-peer').classList.remove('hidden');
      state.rightTab = 'compare';
      syncRightTabs();
      refreshRightPane();
    });
  });
  box.querySelectorAll('[data-drill-module]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.traceFilter.module = btn.getAttribute('data-drill-module') || '';
      state.traceFilter.kind = btn.getAttribute('data-drill-kind') || '';
      state.traceFilter.shape = '';
      state.traceFilter.detailOffset = 0;
      state.rightTab = 'trace';
      syncRightTabs();
      refreshRightPane();
    });
  });
}

function renderTraceView() {
  const box = $('right-body');
  const rows = state.traceData?.rows || [];
  const kinds = ['', 'write', 'read', 'call', 'branch'];
  const filterBar = `
    <div class="wb-section">
      <div class="wb-chips">
        ${kinds.map((k) => (
          `<button type="button" class="wb-chip${state.traceFilter.kind === k ? ' is-active' : ''}" data-trace-kind="${k}">${k || '全部类型'}</button>`
        )).join('')}
        ${state.traceFilter.module ? `<button type="button" class="wb-chip is-active mono" id="clear-trace-mod">目录:${esc(state.traceFilter.module)} ×</button>` : ''}
        ${state.traceFilter.shape ? `<button type="button" class="wb-chip is-active mono" id="clear-trace-shape" title="${esc(state.traceFilter.shape)}">骨架过滤 ×</button>` : ''}
      </div>
    </div>
  `;

  if (!rows.length) {
    box.innerHTML = filterBar + '<div class="wb-empty">无匹配的追踪目标。</div>';
    bindTraceFilterEvents(box);
    return;
  }

  const bodyHtml = rows.map((r) => {
    const ops = r.operations || [];
    const listHtml = ops.length
      ? ops.map((op) => {
          const loc = `${op.path || '?'}:${op.line || 1}`;
          const guards = (op.guards && op.guards.length) ? `<div class="wb-muted mono">条件: ${esc(op.guards.join(' && '))}</div>` : '';
          return `<div class="wb-card">
            <div class="wb-card-top">
              <span><span class="${kindTagClass(op.kind)}">${esc(op.kind)}</span> <button type="button" class="wb-link mono" data-open-loc="${esc(op.path || '')}" data-open-line="${op.line || 1}">${esc(loc)}</button></span>
              ${op.caller ? `<button type="button" class="wb-link mono" data-jump-entity="${esc(op.caller)}" title="查看调用方函数">${esc(op.caller.split(':').pop())}</button>` : ''}
            </div>
            <pre class="wb-snippet">${esc((op.source_line || op.label || '').trim())}</pre>
            ${op.shape ? `<div class="wb-muted mono">结构: ${esc(op.shape)}</div>` : ''}
            ${guards}
          </div>`;
        }).join('')
      : '<div class="wb-muted">当前筛选条件下无操作记录。</div>';

    const pager = `
      <div style="display:flex;gap:6px;margin-top:6px;">
        ${state.traceFilter.detailOffset > 0 ? '<button type="button" class="wb-btn wb-btn--xs" id="trace-prev">上一页</button>' : ''}
        ${r.more_operations ? '<button type="button" class="wb-btn wb-btn--xs" id="trace-next">下一页</button>' : ''}
      </div>`;

    return `<div class="wb-section">
      <div class="wb-section-title"><span>${esc(r.qualified || r.name)} 操作位置</span><span>偏移 ${state.traceFilter.detailOffset}</span></div>
      ${listHtml}
      ${pager}
    </div>`;
  }).join('');

  box.innerHTML = filterBar + bodyHtml;
  bindTraceFilterEvents(box);
  bindJumpHandlers(box);
}

function bindTraceFilterEvents(box) {
  box.querySelectorAll('[data-trace-kind]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.traceFilter.kind = btn.getAttribute('data-trace-kind') || '';
      state.traceFilter.detailOffset = 0;
      refreshRightPane();
    });
  });
  $('clear-trace-mod')?.addEventListener('click', () => {
    state.traceFilter.module = '';
    state.traceFilter.detailOffset = 0;
    refreshRightPane();
  });
  $('clear-trace-shape')?.addEventListener('click', () => {
    state.traceFilter.shape = '';
    state.traceFilter.detailOffset = 0;
    refreshRightPane();
  });
  $('trace-prev')?.addEventListener('click', () => {
    state.traceFilter.detailOffset = Math.max(0, state.traceFilter.detailOffset - 25);
    refreshRightPane();
  });
  $('trace-next')?.addEventListener('click', () => {
    state.traceFilter.detailOffset += 25;
    refreshRightPane();
  });
}

function renderCompareView() {
  const box = $('right-body');
  const rows = state.compareData?.rows || [];
  if (!rows.length) {
    box.innerHTML = '<div class="wb-empty">无结构聚类或对比结果。</div>';
    return;
  }

  const first = rows[0];
  // 双类 / 双文件批量对比模式
  if (first.mode === 'container_pair' && Array.isArray(first.paired_functions)) {
    const c = first.counts || {};
    const leftLabel = first.left?.qualified || first.left?.name || first.left?.path || '左侧';
    const rightLabel = first.right?.qualified || first.right?.name || first.right?.path || '右侧';
    const pairsHtml = first.paired_functions.map((pf) => {
      const lf = pf.left_function || {};
      const rf = pf.right_function || {};
      const dc = pf.diff?.counts || {};
      return `<div class="wb-card">
        <div class="wb-card-top">
          <span class="mono"><span class="wb-tag${pf.has_differences ? ' wb-tag--rare' : ''}">${pf.has_differences ? '有差异' : '骨架一致'}</span> ${esc(pf.name)}</span>
          <button type="button" class="wb-btn wb-btn--xs" data-drill-pair-left="${esc(lf.id)}" data-drill-pair-right="${esc(rf.id)}">查看明细</button>
        </div>
        <div class="wb-muted mono">左 ${esc(lf.path)}:${lf.line} ↔ 右 ${esc(rf.path)}:${rf.line} · 共享 ${dc.shared ?? 0} / 仅左 ${dc.left_only ?? 0} / 仅右 ${dc.right_only ?? 0}</div>
      </div>`;
    }).join('') || '<div class="wb-muted">无同名配对函数</div>';

    box.innerHTML = `
      <div class="wb-section">
        <div class="wb-section-title">
          <span>双类 / 双文件批量对比</span>
          <button type="button" class="wb-btn wb-btn--xs" id="btn-exit-peer">退出对比</button>
        </div>
        <div class="wb-kv">
          <div><span class="mono">${esc(leftLabel)}</span>  ↔  <span class="mono">${esc(rightLabel)}</span></div>
          <div class="wb-muted">配对 ${c.paired ?? 0} 对 · 存在差异 ${c.changed_pairs ?? 0} 对 · 骨架一致 ${c.identical_skeleton_pairs ?? 0} 对 · 仅左侧 ${c.left_only_functions ?? 0} 个 · 仅右侧 ${c.right_only_functions ?? 0} 个</div>
        </div>
      </div>
      <div class="wb-section">
        <div class="wb-section-title">同名函数配对结果</div>
        ${pairsHtml}
      </div>
      ${(first.left_only_functions || []).length ? `<div class="wb-section"><div class="wb-section-title">仅左侧函数</div>${first.left_only_functions.map((f) => `<div class="mono wb-kv">${esc(f.qualified || f.name)} @ ${esc(f.path)}:${f.line}</div>`).join('')}</div>` : ''}
      ${(first.right_only_functions || []).length ? `<div class="wb-section"><div class="wb-section-title">仅右侧函数</div>${first.right_only_functions.map((f) => `<div class="mono wb-kv">${esc(f.qualified || f.name)} @ ${esc(f.path)}:${f.line}</div>`).join('')}</div>` : ''}
    `;
    $('btn-exit-peer')?.addEventListener('click', () => {
      state.compareFilter.peer = '';
      $('query-peer').value = '';
      refreshRightPane();
    });
    box.querySelectorAll('[data-drill-pair-left]').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.selectedTarget = btn.getAttribute('data-drill-pair-left');
        state.compareFilter.peer = btn.getAttribute('data-drill-pair-right');
        $('query-target').value = state.selectedTarget;
        $('query-peer').value = state.compareFilter.peer;
        refreshRightPane();
      });
    });
    return;
  }

  // 双函数结构对比模式
  if (first.left && first.right && Array.isArray(first.shared)) {
    const c = first.counts || {};
    const leftName = first.left.qualified || first.left.name;
    const rightName = first.right.qualified || first.right.name;

    const renderSideOp = (op) => `
      <div class="wb-card">
        <div class="wb-card-top">
          <span class="${kindTagClass(op.kind)}">${esc(op.kind)}</span>
          <button type="button" class="wb-link mono" data-open-loc="${esc(op.path || '')}" data-open-line="${op.line || 1}">${esc(op.path)}:${op.line || 1}</button>
        </div>
        <pre class="wb-snippet">${esc((op.source_line || op.label || '').trim())}</pre>
        ${op.shape ? `<div class="wb-muted mono">结构: ${esc(op.shape)}</div>` : ''}
      </div>`;

    const sharedHtml = first.shared.length
      ? first.shared.map((item) => {
          const slotDiffs = (item.slot_differences || []).map((s) => `${s.slot}: ${s.left ?? '∅'} ≠ ${s.right ?? '∅'}`).join('；');
          return `<div class="wb-card">
            <div class="wb-card-top">
              <span><span class="${kindTagClass(item.kind)}">${esc(item.kind)}</span> #${item.left_position} ↔ #${item.right_position}</span>
              <span>
                <button type="button" class="wb-link mono" data-open-loc="${esc(item.left.path)}" data-open-line="${item.left.line}">左 L${item.left.line}</button> ·
                <button type="button" class="wb-link mono" data-open-loc="${esc(item.right.path)}" data-open-line="${item.right.line}">右 L${item.right.line}</button>
              </span>
            </div>
            <div class="mono" style="font-size:11px;">${esc(item.shape)}</div>
            <div class="wb-muted mono">${esc(slotDiffs || '槽位完全一致')}</div>
          </div>`;
        }).join('')
      : '<div class="wb-muted">无共享操作骨架。</div>';

    box.innerHTML = `
      <div class="wb-section">
        <div class="wb-section-title">
          <span>双函数结构对比</span>
          <button type="button" class="wb-btn wb-btn--xs" id="btn-exit-peer">退出双函数对比</button>
        </div>
        <div class="wb-kv">
          <div>左：<button type="button" class="wb-link mono" data-open-loc="${esc(first.left.path)}" data-open-line="${first.left.line}">${esc(leftName)} (${esc(first.left.path)}:${first.left.line})</button></div>
          <div>右：<button type="button" class="wb-link mono" data-open-loc="${esc(first.right.path)}" data-open-line="${first.right.line}">${esc(rightName)} (${esc(first.right.path)}:${first.right.line})</button></div>
          <div class="wb-muted">左侧 ${c.left} 项 · 右侧 ${c.right} 项 · 共享 ${c.shared} 项 · 仅左 ${c.left_only} 项 · 仅右 ${c.right_only} 项 · 次序变化: ${first.shared_order_changed ? '是' : '否'}</div>
        </div>
      </div>
      <div class="wb-section">
        <div class="wb-section-title">仅左侧独有 (${(first.left_only || []).length})</div>
        ${(first.left_only || []).map(renderSideOp).join('') || '<div class="wb-muted">无</div>'}
      </div>
      <div class="wb-section">
        <div class="wb-section-title">仅右侧独有 (${(first.right_only || []).length})</div>
        ${(first.right_only || []).map(renderSideOp).join('') || '<div class="wb-muted">无</div>'}
      </div>
      <div class="wb-section">
        <div class="wb-section-title">共享结构骨架与参数槽位差异 (${first.shared.length})</div>
        ${sharedHtml}
      </div>
    `;
    $('btn-exit-peer')?.addEventListener('click', () => {
      state.compareFilter.peer = '';
      $('query-peer').value = '';
      refreshRightPane();
    });
    bindJumpHandlers(box);
    return;
  }

  // 单目标：按参数化结构骨架折叠（少见异类优先）
  box.innerHTML = rows.map((r) => {
    const groups = r.groups || [];
    const groupsHtml = groups.length
      ? groups.map((g) => {
          const ex = g.example || {};
          const rareCls = g.count === 1 ? ' wb-tag--rare' : '';
          return `<div class="wb-card">
            <div class="wb-card-top">
              <span>
                <span class="${kindTagClass(g.kind)}">${esc(g.kind)}</span>
                <span class="wb-tag${rareCls}">×${g.count} 处</span>
              </span>
              ${ex.shape ? `<button type="button" class="wb-btn wb-btn--xs" data-expand-shape="${esc(ex.shape)}" data-expand-kind="${esc(g.kind)}">展开全部 ${g.count} 处</button>` : ''}
            </div>
            <div class="mono" style="font-size:11px;word-break:break-all;">${esc(ex.shape || '(未提取骨架，独立保留)')}</div>
            <div class="wb-muted">代表位置：<button type="button" class="wb-link mono" data-open-loc="${esc(ex.path || '')}" data-open-line="${ex.line || 1}">${esc(ex.path)}:${ex.line || 1}</button></div>
            <pre class="wb-snippet">${esc((ex.source_line || ex.label || '').trim())}</pre>
          </div>`;
        }).join('')
      : '<div class="wb-muted">无结构聚类记录。</div>';

    return `<div class="wb-section">
      <div class="wb-section-title"><span>${esc(r.qualified || r.name)} · 结构分组（少见优先）</span></div>
      ${groupsHtml}
    </div>`;
  }).join('');

  bindJumpHandlers(box);
  box.querySelectorAll('[data-expand-shape]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.traceFilter.shape = btn.getAttribute('data-expand-shape') || '';
      state.traceFilter.kind = btn.getAttribute('data-expand-kind') || '';
      state.traceFilter.module = '';
      state.traceFilter.detailOffset = 0;
      state.rightTab = 'trace';
      syncRightTabs();
      refreshRightPane();
    });
  });
}

function renderGraphView() {
  const box = $('right-body');
  const ent = state.selectedEntity;
  if (!ent) {
    box.innerHTML = '<div class="wb-empty">请先选择一个实体以绘制局部关系图。</div>';
    return;
  }
  const edges = ent.edges || [];
  const incoming = [];
  const outgoing = [];
  const seenIn = new Set();
  const seenOut = new Set();
  for (const e of edges) {
    if (e.dst === ent.id && !seenIn.has(e.src)) {
      seenIn.add(e.src);
      incoming.push({ id: e.src, kind: e.kind, loc: e.peer_location });
    } else if (e.src === ent.id && !seenOut.has(e.dst)) {
      seenOut.add(e.dst);
      outgoing.push({ id: e.dst, kind: e.kind, loc: e.peer_location });
    }
  }

  const shortId = (raw) => {
    const s = String(raw || '');
    const tail = s.split(':').pop() || s;
    return tail.length > 20 ? tail.slice(0, 19) + '…' : tail;
  };

  const maxSide = Math.max(incoming.length, outgoing.length, 1);
  const rowH = 38;
  const height = Math.max(220, maxSide * rowH + 40);
  const centerY = Math.round(height / 2);

  let svgEdges = '';
  let svgNodes = '';

  incoming.forEach((n, i) => {
    const y = Math.round(((i + 1) * height) / (incoming.length + 1));
    svgEdges += `<line x1="136" y1="${y}" x2="176" y2="${centerY}" stroke="#94a3b8" stroke-width="1.2" />`;
    svgNodes += `
      <g class="wb-gnode" data-jump-entity="${esc(n.id)}" data-jump-path="${esc(n.loc?.path || '')}" data-jump-line="${n.loc?.line || 1}" style="cursor:pointer">
        <rect x="8" y="${y - 14}" width="128" height="28" rx="4" fill="#f8fafc" stroke="#cbd5e1" />
        <text x="14" y="${y + 4}" font-size="11" font-family="monospace" fill="#1e293b">${esc(shortId(n.id))}</text>
      </g>`;
  });

  outgoing.forEach((n, i) => {
    const y = Math.round(((i + 1) * height) / (outgoing.length + 1));
    svgEdges += `<line x1="296" y1="${centerY}" x2="336" y2="${y}" stroke="#94a3b8" stroke-width="1.2" />`;
    svgNodes += `
      <g class="wb-gnode" data-jump-entity="${esc(n.id)}" data-jump-path="${esc(n.loc?.path || '')}" data-jump-line="${n.loc?.line || 1}" style="cursor:pointer">
        <rect x="336" y="${y - 14}" width="128" height="28" rx="4" fill="#f8fafc" stroke="#cbd5e1" />
        <text x="342" y="${y + 4}" font-size="11" font-family="monospace" fill="#1e293b">${esc(shortId(n.id))}</text>
      </g>`;
  });

  const centerNode = `
    <g>
      <rect x="176" y="${centerY - 18}" width="120" height="36" rx="5" fill="#eff6ff" stroke="#1d4ed8" stroke-width="1.6" />
      <text x="236" y="${centerY + 4}" text-anchor="middle" font-size="11" font-weight="600" font-family="monospace" fill="#1e3a8a">${esc(shortId(ent.qualified || ent.name || ent.id))}</text>
    </g>
  `;

  box.innerHTML = `
    <div class="wb-section">
      <div class="wb-section-title"><span>一跳局部邻接图（左：上游入边 ${incoming.length} · 右：下游出边 ${outgoing.length}）</span></div>
      <div class="wb-muted">点击任一节点即可重聚焦并定位到对应源码行。</div>
    </div>
    <div class="wb-graph-wrap">
      <svg class="wb-graph-svg" viewBox="0 0 472 ${height}">
        ${svgEdges}
        ${centerNode}
        ${svgNodes}
      </svg>
    </div>
  `;
  bindJumpHandlers(box);
}

function bindJumpHandlers(container) {
  container.querySelectorAll('[data-open-loc]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const path = btn.getAttribute('data-open-loc');
      const line = Number(btn.getAttribute('data-open-line') || 1);
      if (path) openSourceFile(path, line);
    });
  });
  container.querySelectorAll('[data-jump-entity]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const eid = btn.getAttribute('data-jump-entity');
      const path = btn.getAttribute('data-jump-path');
      const line = Number(btn.getAttribute('data-jump-line') || 1);
      if (path) await openSourceFile(path, line);
      await selectEntity(eid, state.rightTab === 'graph' ? 'graph' : 'inspect');
    });
  });
}

/* ---------------- 归属清单多路径导航（仅当工程定义了 ownership_files 时显示） ---------------- */

function reconcileOwnershipNav(stored, paths) {
  const sameEdges = (a, b) => Array.isArray(a) && Array.isArray(b) && a.length === b.length && a.every((v, i) => String(v) === String(b[i]));
  const findPath = (ref) => {
    if (!ref) return null;
    return paths.find((p) => p.path_key === ref.path_key) || paths.find((p) => sameEdges(p.edge_ids, ref.edge_ids)) || null;
  };
  let selectedPathKey = null;
  const expandedPathKeys = [];
  if (stored) {
    const sel = findPath(stored.selection);
    if (sel) selectedPathKey = sel.path_key;
    for (const item of stored.expanded || []) {
      const p = findPath(item);
      if (p && !expandedPathKeys.includes(p.path_key)) expandedPathKeys.push(p.path_key);
    }
  }
  return { selectedPathKey, expandedPathKeys };
}

async function checkOwnershipManifest() {
  const slot = $('ownership-slot');
  if (!state.snapshotId) {
    slot.classList.add('hidden');
    return;
  }
  try {
    const res = await apiGet('/api/ownership', { snapshot_id: state.snapshotId });
    if (res.status === 'recorded' && Array.isArray(res.members) && res.members.length > 0) {
      state.ownershipOverview = res;
      await renderOwnershipPanel(res.members[0].id, res.views?.[0]?.id || 'function_map');
    } else {
      state.ownershipOverview = null;
      slot.classList.add('hidden');
      slot.innerHTML = '';
    }
  } catch {
    state.ownershipOverview = null;
    slot.classList.add('hidden');
  }
}

function syncOwnershipWithSelection() {
  const ov = state.ownershipOverview;
  const ent = state.selectedEntity;
  if (!ov || !ent) return;
  if ((ov.members || []).some((m) => m.id === ent.id)) {
    renderOwnershipPanel(ent.id, ov.views?.[0]?.id || 'function_map');
  }
}

async function renderOwnershipPanel(memberId, viewId) {
  const slot = $('ownership-slot');
  try {
    const ctx = await apiGet('/api/ownership', {
      snapshot_id: state.snapshotId,
      member_id: memberId,
      view_id: viewId,
    });
    const paths = ctx.paths || [];
    if (!paths.length) {
      slot.classList.add('hidden');
      return;
    }
    const storageKey = `${OWNERSHIP_NAV_STORAGE_PREFIX}:${memberId}:${viewId || '*'}`;
    let stored = null;
    try {
      stored = JSON.parse(window.localStorage.getItem(storageKey) || 'null');
    } catch {
      stored = null;
    }
    const rec = reconcileOwnershipNav(stored, paths);
    let selectedKey = rec.selectedPathKey || paths[0].path_key;
    let expandedSet = new Set(rec.expandedPathKeys.length ? rec.expandedPathKeys : [paths[0].path_key]);
    const restoredNote = stored ? '（已按关系编号跨快照核对）' : '';

    const paint = () => {
      slot.classList.remove('hidden');
      slot.innerHTML = `
        <details open>
          <summary class="wb-section-title" style="cursor:pointer;margin:0;">归属多路径 (${paths.length}) ${esc(restoredNote)}</summary>
          ${paths.map((p) => {
            const expanded = expandedSet.has(p.path_key);
            const selected = selectedKey === p.path_key;
            const titles = (p.nodes || []).map((n) => n.title || n.id).join(' / ');
            return `<div class="ownership-path${selected ? ' is-selected' : ''}" data-path-key="${esc(p.path_key)}">
              <div style="display:flex;justify-content:space-between;gap:6px;">
                <button type="button" class="wb-link mono" data-own-select="${esc(p.path_key)}" aria-expanded="${expanded}">${esc(titles)}</button>
                <button type="button" class="wb-btn wb-btn--xs" data-own-toggle="${esc(p.path_key)}">${expanded ? '收起' : '展开'}</button>
              </div>
              ${expanded ? `<div class="ownership-path__body mono">关系边: ${esc((p.edge_ids || []).join(' → '))}</div>` : ''}
            </div>`;
          }).join('')}
        </details>
      `;
      const persist = () => {
        const selObj = paths.find((x) => x.path_key === selectedKey);
        const expObjs = paths.filter((x) => expandedSet.has(x.path_key));
        try {
          window.localStorage.setItem(storageKey, JSON.stringify({
            version: 1,
            snapshot_id: state.snapshotId,
            member_id: memberId,
            view_id: viewId,
            selection: selObj ? { path_key: selObj.path_key, edge_ids: selObj.edge_ids } : undefined,
            expanded: expObjs.map((x) => ({ path_key: x.path_key, edge_ids: x.edge_ids })),
          }));
        } catch {
          /* ignore */
        }
      };
      slot.querySelectorAll('[data-own-select]').forEach((b) => {
        b.addEventListener('click', () => {
          selectedKey = b.getAttribute('data-own-select');
          persist();
          paint();
        });
      });
      slot.querySelectorAll('[data-own-toggle]').forEach((b) => {
        b.addEventListener('click', () => {
          const k = b.getAttribute('data-own-toggle');
          if (expandedSet.has(k)) expandedSet.delete(k);
          else expandedSet.add(k);
          persist();
          paint();
        });
      });
    };
    paint();
  } catch {
    slot.classList.add('hidden');
  }
}

/* ---------------- 顶部查询与交互绑定 ---------------- */

function bindUI() {
  // 切换快照
  $('snapshot-select').addEventListener('change', (e) => {
    loadWorkspace(e.target.value || null);
  });

  // 查询类型切换：compare 时显示可选对比函数输入框
  $('query-op').addEventListener('change', () => {
    const isCompare = $('query-op').value === 'compare';
    $('query-peer').classList.toggle('hidden', !isCompare);
  });

  // 顶部统一查询提交
  $('query-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const op = $('query-op').value;
    const target = $('query-target').value.trim();
    const kind = $('query-kind').value;
    const peer = $('query-peer').value.trim();
    if (!target) {
      showBanner('请输入要查询的函数、字段或词元名称。', true);
      return;
    }
    showBanner('');
    try {
      if (op === 'locate') {
        const res = await queryIndex('locate', { target, limit: 50 });
        state.symbols = res.rows || [];
        $('count-symbols').textContent = String(state.symbols.length);
        state.leftTab = 'symbols';
        document.querySelectorAll('[data-left-tab]').forEach((b) => {
          b.classList.toggle('is-active', b.getAttribute('data-left-tab') === 'symbols');
        });
        renderLeftList();
        if (state.symbols.length) {
          const top = state.symbols[0];
          if (top.path) await openSourceFile(top.path, top.line || 1);
          await selectEntity(top.id, 'inspect');
        } else {
          showBanner(`未找到与 "${target}" 匹配的符号。`);
        }
      } else if (op === 'trace') {
        state.traceFilter = { kind, module: '', shape: '', detailOffset: 0 };
        await selectEntity(target, 'trace');
        const firstOp = state.traceData?.rows?.[0]?.operations?.[0];
        const ent = state.traceData?.rows?.[0];
        if (ent?.path) await openSourceFile(ent.path, ent.line || 1);
        else if (firstOp?.path) await openSourceFile(firstOp.path, firstOp.line || 1);
      } else if (op === 'compare') {
        state.compareFilter = { kind, peer, detailOffset: 0 };
        await selectEntity(target, 'compare');
      }
    } catch (err) {
      showBanner(`查询失败：${err.message}`, true);
    }
  });

  // 左栏 Tab 切换与实时过滤
  document.querySelectorAll('[data-left-tab]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.leftTab = btn.getAttribute('data-left-tab');
      document.querySelectorAll('[data-left-tab]').forEach((b) => {
        b.classList.toggle('is-active', b === btn);
      });
      renderLeftList();
    });
  });

  let filterTimer = null;
  $('left-filter').addEventListener('input', (e) => {
    const q = e.target.value.trim();
    clearTimeout(filterTimer);
    filterTimer = setTimeout(async () => {
      if (state.leftTab === 'files') {
        await loadFileList(q);
      } else if (!q) {
        await loadInitialSymbols();
      } else {
        try {
          const res = await queryIndex('locate', { target: q, limit: 50 });
          state.symbols = res.rows || [];
          $('count-symbols').textContent = String(state.symbols.length);
          renderLeftList();
        } catch {
          /* ignore transient query error */
        }
      }
    }, 150);
  });

  // 中栏文件内定义跳转
  $('src-outline').addEventListener('change', async (e) => {
    const eid = e.target.value;
    if (!eid) return;
    const opt = e.target.selectedOptions[0];
    const line = Number(opt?.getAttribute('data-line') || 1);
    state.activeLine = line;
    renderSourceFile();
    await selectEntity(eid, 'inspect');
  });

  // 右栏 Tab 切换
  document.querySelectorAll('[data-right-tab]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.rightTab = btn.getAttribute('data-right-tab');
      syncRightTabs();
      if (state.selectedTarget) refreshRightPane();
    });
  });

  // 重建按钮
  const runRebuild = async (mode) => {
    const incBtn = $('btn-rebuild-inc');
    const fullBtn = $('btn-rebuild-full');
    incBtn.disabled = true;
    fullBtn.disabled = true;
    showBanner(`正在执行${mode === 'full' ? '全量' : '增量'}重建…`);
    try {
      const res = await apiPost('/api/rebuild', { mode });
      showBanner(`已发布新快照 ${res.snapshot_id}`);
      state.currentFile = null;
      await loadWorkspace(res.snapshot_id);
    } catch (err) {
      showBanner(`重建失败：${err.message}`, true);
    } finally {
      incBtn.disabled = false;
      fullBtn.disabled = false;
    }
  };
  $('btn-rebuild-inc').addEventListener('click', () => runRebuild('incremental'));
  $('btn-rebuild-full').addEventListener('click', () => runRebuild('full'));
}

bindUI();
loadWorkspace();
