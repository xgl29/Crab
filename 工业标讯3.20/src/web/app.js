'use strict';
const by = id => document.getElementById(id);
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const href = url => /^https?:\/\//i.test(url || '') ? esc(url) : '#';
const ADAPTER_LABEL = {energy:'国能专用',csg:'南网专用',ccgp:'政采专用',ggzy:'全国发现',generic_html:'通用直采',manual_assist:'人工协同'};
const ENGINE_LABEL = {auto:'自动双引擎',http:'仅HTTP',browser:'浏览器渲染'};
const KIND_LABEL = {captcha:'验证码/安全校验',login:'需登录/会员权限',waf:'403/访问拦截',spa_dynamic:'动态渲染页'};

let offset = 0, requestNumber = 0, pollTimer = null, chartSeconds = 600, countdownTimer = null, currentTab = 'desk';

async function api(url, data) {
  const opts = data === undefined ? {} : {
    method: 'POST',
    headers: {'Content-Type': 'application/json', 'X-Tender-Local': '1'},
    body: JSON.stringify(data),
  };
  const response = await fetch(url, opts);
  const result = await response.json();
  if (!response.ok) throw Error(result.error || '请求未完成');
  return result;
}

function message(text) { by('msg').hidden = false; by('msg').textContent = text; }
function error(err) {
  message(err.message);
  if (by('modal').open) {
    const line = document.createElement('p');
    line.className = 'err'; line.setAttribute('role', 'alert'); line.textContent = err.message;
    by('content').prepend(line);
  }
}
const invoke = fn => (...args) => Promise.resolve().then(() => fn(...args)).catch(error);
function bind(id, fn) { if (by(id)) by(id).onclick = invoke(fn); }
function modal(title, html) { by('modalTitle').textContent = title; by('content').innerHTML = html; if (!by('modal').open) by('modal').showModal(); }
function pills(tags) { return tags && tags.length ? tags.map(t => `<span class="pill">${esc(t)}</span>`).join('') : '<span class="pill gray">待判别</span>'; }

function updateBadges(intervCount, filesCount) {
  if (intervCount !== undefined) { by('intervBadge').textContent = intervCount; by('intervBadge').hidden = !intervCount; }
  if (filesCount !== undefined) { by('filesTotal').textContent = filesCount; by('filesBadge').textContent = filesCount; by('filesBadge').hidden = !filesCount; }
}

async function fileData(file) {
  if (!file) throw Error('请选择文件');
  if (file.size > 15 * 1024 * 1024) throw Error('单文件上限为 15 MB');
  return await new Promise((ok, fail) => {
    const reader = new FileReader();
    reader.onload = () => ok(reader.result.split(',')[1]);
    reader.onerror = () => fail(Error('文件读取失败'));
    reader.readAsDataURL(file);
  });
}

function scoreBadge(score) {
  const cls = score >= 70 ? 'score-hi' : (score >= 40 ? 'score-mid' : 'score-lo');
  const lbl = score >= 70 ? '高吻合' : (score >= 40 ? '中吻合' : '低');
  return `<div class="score-box ${cls}"><span>${score}%</span><small style="font-size:10px;font-weight:500">${lbl}</small></div>`;
}

// --- 10 分钟抓取有效率纯 SVG 柱状图（离线零依赖） ---
function renderEfficiencyChart(series) {
  const el = by('effChart');
  if (!series || !series.length) {
    el.innerHTML = '<p class="muted">暂无抓取记录。启动半自动轮动或单站采集后，每 10 分钟时间片的抓取有效率将自动绘制在此。</p>';
    return;
  }
  const W = 520, H = 195, padL = 36, padR = 12, padT = 20, padB = 34;
  const plotW = W - padL - padR, plotH = H - padT - padB;
  const n = series.length;
  const slotW = plotW / Math.max(n, 1);
  const barW = Math.min(34, Math.max(12, slotW * 0.56));

  let grid = '';
  for (const v of [0, 25, 50, 75, 100]) {
    const y = padT + plotH - (v / 100) * plotH;
    grid += `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="#eceff1" stroke-width="1"/>`;
    grid += `<text x="${padL - 6}" y="${y + 4}" text-anchor="end" fill="#5f6368" font-size="10">${v}%</text>`;
  }

  let bars = '';
  series.forEach((pt, idx) => {
    const pct = Math.max(0, Math.min(100, pt.efficiency_pct || 0));
    const bh = Math.max(2, (pct / 100) * plotH);
    const x = padL + idx * slotW + (slotW - barW) / 2;
    const y = padT + plotH - bh;
    const fill = pct >= 40 ? '#137333' : (pct >= 15 ? '#1a73e8' : '#9aa0a6');
    const lbl = (pt.bucket || '').slice(-5);
    bars += `<g>
      <title>${esc(pt.bucket)}：有效 ${pt.effective} / 详情 ${pt.total_checked}（有效率 ${pct}%）</title>
      <rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${bh.toFixed(1)}" rx="5" fill="${fill}"/>
      <text x="${(x + barW / 2).toFixed(1)}" y="${(y - 5).toFixed(1)}" text-anchor="middle" fill="#202124" font-size="10" font-weight="600">${pct}%</text>
      <text x="${(x + barW / 2).toFixed(1)}" y="${H - 12}" text-anchor="middle" fill="#5f6368" font-size="10">${esc(lbl)}</text>
    </g>`;
  });
  el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="每10分钟抓取有效率柱状图">${grid}${bars}</svg>`;
}

function resetChartCountdown() {
  chartSeconds = 600;
  clearInterval(countdownTimer);
  countdownTimer = setInterval(async () => {
    chartSeconds -= 1;
    if (chartSeconds <= 0) {
      chartSeconds = 600;
      if (currentTab === 'jobs') {
        try {
          const r = await api('/api/rotation/status');
          renderEfficiencyChart(r.efficiency_series);
        } catch {}
      }
    }
    const mm = String(Math.floor(chartSeconds / 60)).padStart(2, '0');
    const ss = String(chartSeconds % 60).padStart(2, '0');
    if (by('chartCountdown')) by('chartCountdown').textContent = `下次刷新 ${mm}:${ss}`;
  }, 1000);
}

// --- 1. 商机确认台账 ---
function deskParams() {
  const p = new URLSearchParams();
  for (const [id, key] of [['query','q'],['sortOrder','sort'],['tag','tag'],['source','source'],['stage','stage'],['review','review'],['deskFrom','date_from'],['deskTo','date_to']]) {
    if (by(id) && by(id).value) p.set(key, by(id).value);
  }
  return p;
}

async function notices() {
  const seq = ++requestNumber, p = deskParams();
  by('download').href = '/export.csv?' + p;
  p.set('offset', offset);
  const r = await api('/api/notices?' + p);
  if (seq !== requestNumber) return;
  if (offset && offset >= r.total) { offset = 0; return notices(); }
  by('all').textContent = r.all;
  by('highMatch').textContent = r.high_match || 0;
  by('matched').textContent = r.matched;
  by('pending').textContent = `${r.pending} / ${r.pending_interventions || 0}`;
  updateBadges(r.pending_interventions || 0, r.files_count || 0);
  by('unmatchedCount').textContent = r.cleanup_count || 0;
  by('purgeUnmatchedBtn').hidden = !r.cleanup_count;
  by('restoreHiddenBtn').hidden = !r.hidden_count;
  by('restoreHiddenBtn').textContent = `恢复已隐藏（${r.hidden_count}）`;

  const curTag = by('tag').value;
  by('tag').innerHTML = '<option value="">全部业务主题</option>' + (r.tags || []).map(t => `<option value="${esc(t)}">${esc(t)}</option>`).join('');
  by('tag').value = curTag;

  const curSrc = by('source').value;
  by('source').innerHTML = '<option value="">全部来源</option>' + (r.sources || []).map(s => `<option value="${esc(s.id)}">${esc(s.name)}</option>`).join('');
  by('source').value = curSrc;

  by('checkAll').checked = false;
  by('rows').innerHTML = r.rows.map(n =>
    `<tr>
      <td><input type="checkbox" class="rowchk" value="${n.id}"></td>
      <td>${scoreBadge(n.match_score || 0)}</td>
      <td>
        <button class="rowtitle" data-id="${n.id}">${esc(n.title)}</button>
        <small class="meta">${esc([n.project_no, n.lot].filter(Boolean).join(' · ') || '未提供编号')}${n.matched_keywords && n.matched_keywords.length ? ' · 命中词：' + esc(n.matched_keywords.join('、')) : ''}</small>
      </td>
      <td>${pills(n.tags)}</td>
      <td>${esc(n.source_name || n.source)}<small class="meta">${esc(n.published || '日期待核')}</small></td>
      <td><span class="pill ${n.review === '跟进' ? 'green' : (n.review === '排除' ? 'gray' : 'warn')}">${esc(n.review)}</span></td>
      <td style="white-space:nowrap">
        <button class="small tonal" data-quickfollow="${n.id}">确认跟进</button>
        <button class="small" data-id="${n.id}">详情${n.public_att_count ? '(' + n.public_att_count + '附件)' : ''}</button>
      </td>
    </tr>`
  ).join('');
  by('empty').hidden = !!r.total;
  by('demo').hidden = !!r.all;
  by('summary').textContent = r.total ? `共 ${r.total} 条 · 本页 ${offset + 1}–${offset + r.rows.length}` : '0 条';
  by('prev').disabled = offset === 0;
  by('next').disabled = offset + 50 >= r.total;
}

async function detail(id) {
  const d = await api('/api/notices/' + id), v = d.versions[0], r = v.record, n = d.related.find(x => x.id === id);
  const dlSet = new Set(d.downloaded_urls || []);
  const evidence = h => `<div class="ev"><b>${esc(h.tag)}</b>${h.keywords && h.keywords.length ? ` <span class="pill gray">命中词：${esc(h.keywords.join('、'))}</span>` : ''} · ${esc(h.lot || '公告级')} · ${h.line ? '第 ' + h.line + ' 行' : '标题'}<p>${esc(h.quote)}</p></div>`;
  modal(r.title,
    `<p class="meta">吻合度：<b>${n.match_score || 0}%</b> · ${esc([n.source_name || r.source, r.project_no, r.buyer, r.published, r.stage].filter(Boolean).join(' · '))}</p>
    <a target="_blank" rel="noopener" href="${href(r.url)}">打开原始来源 ↗</a>
    <h3>命中依据</h3>${v.hits.map(evidence).join('') || '<p class="muted">正文尚无明确主题命中。</p>'}
    ${d.file_evidence.map(f => `<p><b>附件：${esc(f.name)}</b></p>${f.hits.map(evidence).join('')}`).join('')}
    <h3>时间与标包</h3><p>${esc(Object.entries(v.dates).map(([k, ds]) => k + '：' + ds.join(' / ')).join('　') || '本公告未提取到明确时间。')}</p>
    ${d.lot_dates.map(x => `<p class="ev">${esc([x.lot, x.date || '—', x.status, x.event].join(' · '))}</p>`).join('')}
    <details><summary>正文与历史版本（${d.versions.length}）</summary>${d.versions.map(a => `<h4>v${a.rev} · ${esc(a.observed)}</h4><pre>${esc(a.record.body)}</pre>`).join('')}</details>
    <h3>附件与本地归档（URL + SHA256 防重复）</h3>
    ${(r.attachments || []).map(a => {
      const done = dlSet.has(a.url);
      return `<p><a href="${href(a.url)}" target="_blank" rel="noopener">${esc(a.name || '公开附件入口')}</a> ${done ? `<span class="pill green">已关联</span> <button class="small" data-dlatt="${id}" data-url="${esc(a.url)}" data-name="${esc(a.name || '')}" data-refresh="1">重新下载核验</button>` : `<button class="small tonal" data-dlatt="${id}" data-url="${esc(a.url)}" data-name="${esc(a.name || '')}">下载到本地目录</button>`}</p>`;
    }).join('') || '<p class="muted">正文未识别到公开附件链接。</p>'}
    ${d.files.map(f => `<div class="ev"><a href="/api/files/${f.id}"><b>${esc(f.name)}</b></a> · ${Math.ceil(f.size / 1024)} KB${f.local_path ? `<small class="meta">本地路径：${esc(f.local_path)}</small><button class="small mt" data-openpath="${esc(f.local_path)}">打开所在文件夹</button>` : ''}</div>`).join('')}
    <div class="actions mt"><input id="attachment" type="file" accept=".txt,.pdf,.doc,.docx,.xls,.xlsx,.zip,.rar"><button id="upload" class="small">上传保存到本地目录</button></div>
    <h3>人工复核</h3>
    <select id="decision">${['待复核','跟进','排除','已归档'].map(x => `<option${x === n.review ? ' selected' : ''}>${x}</option>`).join('')}</select>
    <textarea id="notes" rows="2" placeholder="跟进意见或排除原因">${esc(n.note)}</textarea>
    <button class="primary" id="saveReview">保存复核</button>`
  );
  bind('saveReview', async () => { await api('/api/review', {id, status: by('decision').value, note: by('notes').value}); by('modal').close(); message('复核已记录'); await notices(); });
  bind('upload', async () => { const f = by('attachment').files[0], data = await fileData(f), res = await api('/api/file', {id, name: f.name, data}); await detail(id); by('modalTitle').textContent = res.message + ' · ' + r.title; await notices(); });
}

function importBox() {
  modal('导入公告',
    `<p>CSV 使用 UTF-8 编码。原文网址、公告标题、正文必填。</p><p><a href="/template.csv">下载 CSV 模板</a></p>
     <div class="actions mt"><input type="file" id="csvfile" accept=".csv"><button id="confirmImport" class="primary">导入文件</button></div>`
  );
  bind('confirmImport', async () => {
    const data = await fileData(by('csvfile').files[0]);
    const r = await api('/api/import', {data});
    by('modal').close(); message(`新增 ${r.added} 条，更新 ${r.changed} 条，重复 ${r.same} 条`); offset = 0; await notices();
  });
}

// --- 2. 半自动轮动采集与站点管理 ---
function renderRotationPanel(rot) {
  if (!rot) return;
  const pill = by('rotStatusPill');
  pill.textContent = rot.status;
  pill.className = 'pill ' + (rot.running ? 'green' : (rot.status === '已完成' ? '' : 'gray'));
  by('startRotBtn').disabled = !!rot.running;
  by('stopRotBtn').disabled = !rot.running;
  by('rotProgressBar').style.width = (rot.progress_pct || 0) + '%';
  by('rotProgressText').textContent = rot.running
    ? `第 ${rot.current_round}/${rot.max_rounds} 轮 · 正在轮动抓取：${rot.current_site_name || '准备中'}（总进度 ${rot.progress_pct}%）`
    : (rot.finished_at ? `${rot.status}（完成于 ${rot.finished_at}）` : '等待启动：程序将按单次小批量轮流抓取所有已启用站点');
  by('rotStatsText').textContent = `已执行 ${rot.completed_steps}/${rot.total_steps} 步 · 已解析详情 ${rot.detail_checked} · 新增 ${rot.added} / 更新 ${rot.changed} / 重复 ${rot.same} / 跳过 ${rot.skipped} / 有效率 ${rot.efficiency_pct}%`;
  const logEl = by('rotLog');
  if (rot.log && rot.log.length) {
    logEl.hidden = false;
    logEl.innerHTML = rot.log.slice().reverse().map(x => `<div>${esc(x)}</div>`).join('');
  }
}

function renderProberPanel(pr) {
  if (!pr) return;
  by('probeAllLiveBtn').disabled = !!pr.running;
  by('probeAllBaseBtn').disabled = !!pr.running;
  by('probeProgressBar').style.width = (pr.progress_pct || 0) + '%';
  by('probeProgressText').textContent = pr.total
    ? `${pr.running ? '正在全测' : '全测完成'}：${pr.done} / ${pr.total}（${pr.progress_pct}%）${pr.message ? ' · ' + pr.message : ''}`
    : '尚未执行探测';
  const cnts = pr.counts || {};
  by('probeCountsPills').innerHTML = Object.entries(cnts).sort().map(([k, v]) =>
    `<span class="pill ${k.startsWith('1-') ? 'green' : (k.startsWith('2-') ? '' : (k.startsWith('4-') ? 'err' : 'gray'))}">${esc(k)}: ${v}</span>`
  ).join('');
}

async function jobView(refreshChart = true) {
  const r = await api('/api/runs');
  if (currentTab !== 'jobs') return;
  if (r.settings) {
    if (!by('crawlFrom').value) by('crawlFrom').value = r.settings.crawl_date_from || '';
    if (!by('crawlTo').value) by('crawlTo').value = r.settings.crawl_date_to || '';
    by('optOnlyMatched').checked = r.settings.only_save_matched !== '0';
    by('optFilterDiscoverJobs').checked = r.settings.filter_on_discover !== '0';
    if (by('optStrictLifecycle')) by('optStrictLifecycle').checked = r.settings.strict_lifecycle_filter !== '0';
    by('optBrowserEngine').value = r.settings.browser_engine || 'auto';
  }
  if (r.browser_status) {
    const b = by('pwStatusBadge');
    b.textContent = r.browser_status.available ? 'Playwright 已安装' : '浏览器引擎未安装';
    b.className = 'pill ' + (r.browser_status.available ? 'green' : 'warn');
  }
  by('activeRulePills').innerHTML = (r.active_rules || []).map(x => `<span class="pill">${esc(x.name)}</span>`).join('') || '<span class="pill err">未启用规则</span>';

  renderRotationPanel(r.rotation);
  renderProberPanel(r.prober);
  if (refreshChart) renderEfficiencyChart(r.efficiency_series);

  by('enabledCount').textContent = r.platforms.length;
  const cardInputs = new Map([...by('cards').querySelectorAll('input[type=number]')].map(input => [input.id, input.value]));
  by('cards').innerHTML = r.platforms.map(p => {
    const qText = r.queue.filter(x => x.source === p.id).map(x => `${x.status} ${x.n}`).join(' · ') || '队列为空';
    const busy = r.active.includes(p.id);
    return `<div class="card">
      <div class="bar" style="margin-bottom:4px">
        <h3 style="margin:0">${esc(p.name)}</h3>
        <span class="pill ${p.probe_category && p.probe_category.startsWith('1-') ? 'green' : ''}">${esc(ENGINE_LABEL[p.engine] || '自动')}</span>
      </div>
      <p class="meta">${esc(p.region)}${p.probe_category ? ' · ' + esc(p.probe_category) : ''}</p>
      <p class="muted">${esc(qText)}</p>
      <label>页数 <input id="pages-${esc(p.id)}" type="number" value="2" min="1" max="20"></label>
      <label>上限 <input id="limit-${esc(p.id)}" type="number" value="10" min="1" max="300"></label>
      <div class="actions">
        <button data-run="${esc(p.id)}" class="tonal small" ${busy ? 'disabled' : ''}>${busy ? '采集中...' : '单站采集'}</button>
        <button data-editplat="${esc(p.id)}" class="small">配置</button>
        <button data-toggleplat="${esc(p.id)}" data-enabled="0" class="small">停用</button>
      </div>
    </div>`;
  }).join('') || '<p class="muted">暂无已启用站点，请点击上方「一键全测 262 站点」自动启用可静态爬取站点。</p>';

  for (const [id, value] of cardInputs) if (by(id)) by(id).value = value;

  by('runs').innerHTML = r.runs.map(x =>
    `<tr><td>${esc(x.start)}<small class="meta">${esc(x.source_name || x.source)}</small></td>
     <td><span class="pill ${x.status === '完成' ? 'green' : (x.status === '待人工处理' ? 'warn' : 'err')}">${esc(x.status)}</span></td>
     <td>${x.found} / ${x.added} / ${x.changed} / ${x.skipped || 0}</td><td>${esc(x.message || '—')}</td></tr>`
  ).join('') || '<tr><td colspan="4" class="muted">暂无运行记录</td></tr>';
  by('failures').innerHTML = r.failed.map(x => `<p><b>${esc(x.source_name)}</b> · ${esc(x.title)} · <span class="err">${esc(x.error)}</span></p>`).join('') || '<p class="muted">暂无失败详情</p>';
  await loadCatalog();
}

async function loadCatalog() {
  const p = new URLSearchParams();
  if (by('platGrade').value) p.set('grade', by('platGrade').value);
  if (by('platCatFilter').value) p.set('probe_category', by('platCatFilter').value);
  if (by('platQuery').value.trim()) p.set('q', by('platQuery').value.trim());
  if (by('platEnabledFilter').value) p.set('enabled', by('platEnabledFilter').value);
  const r = await api('/api/platforms?' + p);
  by('platRows').innerHTML = r.platforms.map(pl =>
    `<tr>
      <td><b>${esc(pl.orig_id)}</b><span class="meta">${pl.probe_category ? `<span class="pill ${pl.probe_category.startsWith('1-') ? 'green' : (pl.probe_category.startsWith('4-') ? 'err' : 'gray')}">${esc(pl.probe_category)}</span>` : `<span class="pill gray">${esc(pl.grade)}类</span>`}</span></td>
      <td><b>${esc(pl.name)}</b><span class="meta">${esc(pl.region)}</span></td>
      <td>${esc(ENGINE_LABEL[pl.engine] || '自动')}<span class="meta">${esc(pl.probe_status || '未探测')}</span></td>
      <td>
        ${pl.entry_url ? `<a href="${href(pl.entry_url)}" target="_blank" rel="noopener">入口 ↗</a>` : '—'}
        ${pl.alt_url ? ` · <a href="${href(pl.alt_url)}" target="_blank" rel="noopener">替代 ↗</a>` : ''}
      </td>
      <td style="white-space:nowrap">
        <button class="small ${pl.enabled ? '' : 'primary'}" data-toggleplat="${esc(pl.id)}" data-enabled="${pl.enabled ? '0' : '1'}">${pl.enabled ? '停用' : '手动启用'}</button>
        <button class="small" data-probeplat="${esc(pl.id)}">探测</button>
        <button class="small" data-editplat="${esc(pl.id)}">配置</button>
      </td>
    </tr>`
  ).join('') || '<tr><td colspan="5" class="muted">没有匹配的站点</td></tr>';
}

async function openEditPlatform(pid) {
  const r = await api('/api/platforms');
  const pl = r.platforms.find(x => x.id === pid);
  if (!pl) return;
  modal('站点配置 · ' + pl.name,
    `<p class="meta">原表ID：${esc(pl.orig_id)} · 自动分类：${esc(pl.probe_category || '未测试')} · 地区：${esc(pl.region)}</p>
     <div class="field"><label>接入适配器</label><select id="epAdapter">${Object.entries(ADAPTER_LABEL).map(([k, v]) => `<option value="${k}"${k === pl.adapter ? ' selected' : ''}>${v}</option>`).join('')}</select></div>
     <div class="field"><label>采集引擎</label><select id="epEngine">${Object.entries(ENGINE_LABEL).map(([k, v]) => `<option value="${k}"${k === (pl.engine || 'auto') ? ' selected' : ''}>${v}</option>`).join('')}</select></div>
     <div class="field"><label>入口网址</label><input type="url" id="epUrl" value="${esc(pl.entry_url)}"></div>
     <div class="field"><label>栏目配置（JSON）</label><textarea id="epScopes" rows="3">${esc(JSON.stringify(pl.scopes || {}, null, 2))}</textarea></div>
     <div class="field"><label>Cookie（${pl.has_cookie ? '已配置' : '未配置'}，留空保留现值）</label><textarea id="epCookie" rows="2"></textarea><label><input id="epClearCookie" type="checkbox">清除现有 Cookie</label></div>
     <div class="actions"><button id="epSave" class="primary">保存配置</button></div>`
  );
  bind('epSave', async () => {
    let scopes; try { scopes = JSON.parse(by('epScopes').value); } catch { throw Error('栏目配置不是合法的 JSON'); }
    await api('/api/platforms/update', {id: pid, adapter: by('epAdapter').value, engine: by('epEngine').value, entry_url: by('epUrl').value.trim(), scopes, cookie: by('epClearCookie').checked ? '' : (by('epCookie').value.trim() || undefined)});
    by('modal').close(); message('站点配置已更新'); await jobView(false);
  });
}

function openAddPlatform() {
  modal('新增自定义站点',
    `<div class="field"><label>站点名称</label><input type="text" id="npName" placeholder="例如：某工业集团招标网"></div>
     <div class="field"><label>地区/行业</label><input type="text" id="npRegion" placeholder="例如：江苏省"></div>
     <div class="field"><label>公告列表入口网址</label><input type="url" id="npUrl" placeholder="https://..."></div>
     <div class="field"><label>采集引擎</label><select id="npEngine"><option value="auto">自动双引擎</option><option value="browser">浏览器渲染</option><option value="http">仅HTTP</option></select></div>
     <div class="actions"><button id="npSave" class="primary">添加并启用</button></div>`
  );
  bind('npSave', async () => {
    await api('/api/platforms/add', {name: by('npName').value.trim(), region: by('npRegion').value.trim(), entry_url: by('npUrl').value.trim(), engine: by('npEngine').value});
    by('modal').close(); message('已新增并启用站点'); await jobView(false);
  });
}

// --- 3. 文件中心 ---
async function filesView() {
  const q = by('fileQuery').value.trim();
  const r = await api('/api/files' + (q ? '?q=' + encodeURIComponent(q) : ''));
  by('filesDirInput').value = r.settings.files_dir || '';
  by('optAutoDownload').checked = r.settings.auto_download_attachments === '1';
  updateBadges(undefined, r.files.length);
  by('fileRows').innerHTML = r.files.map(f =>
    `<tr>
      <td><b>${esc(f.name)}</b><span class="meta">SHA256: ${esc(f.hash)}</span></td>
      <td><button class="rowtitle" data-id="${f.notice_id}">${esc(f.notice_title)}</button><span class="meta">${esc(f.project_no || '无编号')}</span></td>
      <td><span class="meta" style="word-break:break-all">${esc(f.local_path || '仅存数据库')}</span>${f.exists_on_disk ? '<span class="pill green">磁盘原件正常</span>' : ''}</td>
      <td>${Math.ceil(f.size / 1024)} KB<span class="meta">${esc(f.created)}</span></td>
      <td style="white-space:nowrap">
        <a class="btn-link small" href="/api/files/${f.id}">下载</a>
        ${f.local_path ? `<button class="small" data-openpath="${esc(f.local_path)}">打开目录</button>` : ''}
      </td>
    </tr>`
  ).join('') || '<tr><td colspan="5" class="muted">暂无已归档文件。</td></tr>';
}

// --- 4. 人工接管 ---
async function intervView() {
  const r = await api('/api/interventions');
  by('optAutoOpen').checked = r.settings.auto_open_browser === '1';
  updateBadges(r.items.filter(x => x.status === '待处理').length, undefined);
  by('intervList').innerHTML = r.items.map(item =>
    `<div class="paper pad">
      <div class="bar" style="margin-bottom:6px">
        <div><span class="pill ${item.status === '待处理' ? 'err' : 'gray'}">${esc(item.status)}</span><span class="pill warn">${esc(KIND_LABEL[item.kind] || item.kind)}</span> <b>${esc(item.platform_name)}</b></div>
        <span class="muted">${esc(item.created_at)}</span>
      </div>
      <p>${esc(item.reason)}</p>
      <p class="meta">拦截地址：<a href="${href(item.url)}" target="_blank" rel="noopener">${esc(item.url)}</a></p>
      ${item.note ? `<p class="muted">处理记录：${esc(item.note)}</p>` : ''}
      ${item.status === '待处理' ? `<div class="actions mt">
        <button class="primary small" data-openinterv="${item.id}" data-url="${esc(item.url)}">1. 跳转浏览器</button>
        <button class="tonal small" data-cookieinterv="${item.id}">2. 回传 Cookie</button>
        <button class="small" data-htmlinterv="${item.id}" data-url="${esc(item.url)}">3. 导入网页 HTML</button>
        <button class="small" data-resolveinterv="${item.id}">标记已处理</button>
      </div>` : ''}
    </div>`
  ).join('') || '<div class="paper pad"><p class="muted">当前没有待处理的验证或登录任务。</p></div>';
}

function openCookieModal(iid) {
  modal('回传 Cookie 并续采', `<p class="muted">F12 → 网络 → 标头 → 请求标头 → 复制 Cookie: 冒号后整段值。</p><textarea id="ckVal" rows="3"></textarea><div class="actions mt"><button id="ckSubmit" class="primary">保存并续采</button></div>`);
  bind('ckSubmit', async () => { const res = await api('/api/interventions/cookie', {id: iid, cookie: by('ckVal').value.trim(), retry: true}); by('modal').close(); message(res.message); await intervView(); });
}

function openHtmlModal(iid, url) {
  modal('导入已打开网页 HTML', `<div class="field"><label>对应网址</label><input type="url" id="hmUrl" value="${esc(url)}"></div><div class="field"><label>上传 .html 文件</label><input type="file" id="hmFile" accept=".html,.htm,.txt"></div><div class="field"><label>或粘贴 HTML</label><textarea id="hmText" rows="4"></textarea></div><div class="actions"><button id="hmSubmit" class="primary">立即解析入库</button></div>`);
  bind('hmSubmit', async () => {
    const f = by('hmFile').files[0], payload = {id: iid, url: by('hmUrl').value.trim(), html: by('hmText').value};
    if (f) payload.file_b64 = await fileData(f);
    const res = await api('/api/interventions/html', payload);
    by('modal').close(); message(res.message); await intervView();
  });
}

// --- 5. 关键词设置 ---
async function keysView() {
  const r = await api('/api/keywords');
  by('optFilterDiscover').checked = r.settings.filter_on_discover !== '0';
  by('ruleList').innerHTML = r.rules.map(rule =>
    `<div class="paper pad">
      <div class="bar" style="margin-bottom:6px">
        <div><span class="pill ${rule.enabled ? 'green' : 'gray'}">${rule.enabled ? '已启用' : '已停用'}</span> <b>${esc(rule.name)}</b></div>
        <div class="actions"><button class="small" data-editrule="${rule.id}">编辑</button><button class="small danger" data-delrule="${rule.id}">删除</button></div>
      </div>
      <p><b>核心关键词：</b>${esc(rule.must_any)}</p>
      <p class="meta"><b>搭配限定词：</b>${esc(rule.context_any || '不限制')} | <b>排除词：</b>${esc(rule.exclude_any || '无')}</p>
    </div>`
  ).join('');
}

async function openRuleModal(ruleId) {
  let rule = {name:'',enabled:1,must_any:'',context_any:'',exclude_any:'',override_any:''};
  if (ruleId) { const r = await api('/api/keywords'); rule = r.rules.find(x => x.id === ruleId) || rule; }
  modal(ruleId ? '编辑关键词规则' : '新增业务主题',
    `<div class="field"><label>主题名称</label><input type="text" id="krName" value="${esc(rule.name)}"></div>
     <div class="field"><label class="toggle"><input type="checkbox" id="krEnabled" ${rule.enabled ? 'checked' : ''}><span>启用</span></label></div>
     <div class="field"><label>核心关键词（逗号分隔）</label><textarea id="krMust" rows="3">${esc(rule.must_any)}</textarea></div>
     <div class="field"><label>搭配限定词（可选）</label><textarea id="krCtx" rows="2">${esc(rule.context_any)}</textarea></div>
     <div class="field"><label>排除降噪词（可选）</label><textarea id="krExcl" rows="2">${esc(rule.exclude_any)}</textarea></div>
     <div class="field"><label>强命中豁免词（可选）</label><textarea id="krOvr" rows="2">${esc(rule.override_any)}</textarea></div>
     <div class="actions"><button id="krSave" class="primary">保存</button></div>`
  );
  bind('krSave', async () => {
    await api('/api/keywords/save', {id: ruleId || undefined, name: by('krName').value.trim(), enabled: by('krEnabled').checked ? 1 : 0, must_any: by('krMust').value.trim(), context_any: by('krCtx').value.trim(), exclude_any: by('krExcl').value.trim(), override_any: by('krOvr').value.trim()});
    by('modal').close(); message('关键词规则已保存'); await keysView();
  });
}

// --- 导航与事件 ---
function navigate(tab) {
  currentTab = tab;
  for (const [t, navId] of [['desk','navDesk'],['jobs','navJobs'],['filesTab','navFiles'],['interv','navInterv'],['keys','navKeys']]) {
    by(t).hidden = t !== tab;
    by(navId).classList.toggle('selected', t === tab);
  }
  clearInterval(pollTimer);
  if (tab === 'desk') return notices();
  if (tab === 'jobs') {
    pollTimer = setInterval(invoke(async () => {
      const [rot, pr] = await Promise.all([api('/api/rotation/status'), api('/api/prober/status')]);
      renderRotationPanel(rot.rotation);
      renderProberPanel(pr);
      await jobView(false);
    }), 3000);
    return jobView(true);
  }
  if (tab === 'filesTab') return filesView();
  if (tab === 'interv') return intervView();
  if (tab === 'keys') return keysView();
}

document.addEventListener('click', invoke(async e => {
  const b = e.target.closest('button'); if (!b) return;
  if (b.dataset.id) return detail(Number(b.dataset.id));
  if (b.dataset.quickfollow) {
    await api('/api/review', {id: Number(b.dataset.quickfollow), status: '跟进', note: '台账一键确认跟进'});
    message('已标记为「跟进」'); return notices();
  }
  if (b.dataset.dlatt) {
    b.disabled = true; b.textContent = '下载中...';
    const res = await api('/api/files/download', {notice_id: Number(b.dataset.dlatt), url: b.dataset.url, name: b.dataset.name, refresh: b.dataset.refresh === '1'}).catch(err => {
      b.disabled = false;
      b.textContent = '重试下载';
      throw err;
    });
    message(res.message); await detail(Number(b.dataset.dlatt)); return notices();
  }
  if (b.dataset.openpath) { const res = await api('/api/files/open-dir', {path: b.dataset.openpath}); return message(res.message); }
  if (b.dataset.run) {
    const source = b.dataset.run; b.disabled = true;
    try { message((await api('/api/crawl', {source, pages: Number(by('pages-' + source)?.value || 2), limit: Number(by('limit-' + source)?.value || 10), date_from: by('crawlFrom').value || '', date_to: by('crawlTo').value || ''})).message); }
    finally { await jobView(false); }
    return;
  }
  if (b.dataset.toggleplat) {
    await api('/api/platforms/update', {id: b.dataset.toggleplat, enabled: b.dataset.enabled === '1'});
    message(b.dataset.enabled === '1' ? '已手动启用站点' : '已停用站点'); return jobView(false);
  }
  if (b.dataset.probeplat) {
    b.disabled = true; b.textContent = '探测中...';
    try { message((await api('/api/platforms/probe', {id: b.dataset.probeplat})).status); } finally { await jobView(false); }
    return;
  }
  if (b.dataset.editplat) return openEditPlatform(b.dataset.editplat);
  if (b.dataset.openinterv) { await api('/api/interventions/open', {id: Number(b.dataset.openinterv)}); return message('已打开网页'); }
  if (b.dataset.cookieinterv) return openCookieModal(Number(b.dataset.cookieinterv));
  if (b.dataset.htmlinterv) return openHtmlModal(Number(b.dataset.htmlinterv), b.dataset.url);
  if (b.dataset.resolveinterv) { await api('/api/interventions/resolve', {id: Number(b.dataset.resolveinterv), note: '已处理'}); message('已标记为已处理'); return intervView(); }
  if (b.dataset.editrule) return openRuleModal(Number(b.dataset.editrule));
  if (b.dataset.delrule) { await api('/api/keywords/delete', {id: Number(b.dataset.delrule)}); message('已删除规则'); return keysView(); }
}));

by('checkAll').onchange = () => { for (const c of document.querySelectorAll('.rowchk')) c.checked = by('checkAll').checked; };
for (const id of ['sortOrder','stage','tag','review','source','deskFrom','deskTo']) by(id).onchange = invoke(() => { offset = 0; return notices(); });
let debounce; by('query').oninput = () => { clearTimeout(debounce); debounce = setTimeout(invoke(() => { offset = 0; return notices(); }), 180); };
let platDebounce; by('platQuery').oninput = () => { clearTimeout(platDebounce); platDebounce = setTimeout(invoke(loadCatalog), 180); };
let fileDebounce; by('fileQuery').oninput = () => { clearTimeout(fileDebounce); fileDebounce = setTimeout(invoke(filesView), 180); };
for (const id of ['platGrade','platCatFilter','platEnabledFilter']) by(id).onchange = invoke(loadCatalog);

by('optOnlyMatched').onchange = invoke(async () => { await api('/api/settings', {only_save_matched: by('optOnlyMatched').checked ? '1' : '0'}); message('已更新严格入库设置'); });
by('optFilterDiscoverJobs').onchange = invoke(async () => { await api('/api/settings', {filter_on_discover: by('optFilterDiscoverJobs').checked ? '1' : '0'}); message('已更新标题预筛设置'); });
if (by('optStrictLifecycle')) by('optStrictLifecycle').onchange = invoke(async () => { await api('/api/settings', {strict_lifecycle_filter: by('optStrictLifecycle').checked ? '1' : '0'}); message('已更新变更/结果公告严格过滤设置'); });
by('optFilterDiscover').onchange = invoke(async () => { await api('/api/settings', {filter_on_discover: by('optFilterDiscover').checked ? '1' : '0'}); message('已更新标题预筛设置'); });
by('optBrowserEngine').onchange = invoke(async () => { await api('/api/settings', {browser_engine: by('optBrowserEngine').value}); message('已更新采集引擎'); });
by('optAutoOpen').onchange = invoke(async () => { await api('/api/settings', {auto_open_browser: by('optAutoOpen').checked ? '1' : '0'}); message('已更新自动拉起浏览器设置'); });
by('optAutoDownload').onchange = invoke(async () => { await api('/api/settings', {auto_download_attachments: by('optAutoDownload').checked ? '1' : '0'}); message('已更新自动下载附件设置'); });

bind('startRotBtn', async () => {
  const r = await api('/api/rotation/start', {
    date_from: by('crawlFrom').value, date_to: by('crawlTo').value,
    pages_per_turn: Number(by('rotPages').value || 1), batch_limit: Number(by('rotBatch').value || 5),
    interval_sec: Number(by('rotInterval').value ?? 2), max_rounds: Number(by('rotRounds').value || 3), max_workers: Number(by('rotWorkers')?.value || 4),
  });
  message(r.message); renderRotationPanel(r.rotation);
});
bind('stopRotBtn', async () => { const r = await api('/api/rotation/stop', {}); message(r.message); renderRotationPanel(r.rotation); });
bind('refreshChartBtn', async () => { const r = await api('/api/rotation/status'); renderEfficiencyChart(r.efficiency_series); chartSeconds = 600; message('有效率柱状图已刷新'); });
bind('probeAllLiveBtn', async () => { const r = await api('/api/prober/start', {mode: 'live'}); message(r.message); renderProberPanel(r.prober); });
bind('probeAllBaseBtn', async () => { const r = await api('/api/prober/start', {mode: 'baseline'}); message(r.message); renderProberPanel(r.prober); });
bind('saveCrawlRange', async () => { await api('/api/settings', {crawl_date_from: by('crawlFrom').value, crawl_date_to: by('crawlTo').value}); message('已保存默认时间段'); });

bind('batchDlBtn', async () => {
  const ids = [...document.querySelectorAll('.rowchk:checked')].map(c => Number(c.value));
  const r = await api('/api/notices/batch-download', {ids});
  message(r.message);
  if (r.failures?.length) modal('附件处理结果', r.failures.map(line => `<p>${esc(line)}</p>`).join(''));
  await notices();
});
bind('resetDeskFilter', () => { for (const id of ['query','tag','stage','review','source','deskFrom','deskTo']) by(id).value = ''; by('sortOrder').value = 'score'; offset = 0; return notices(); });
bind('purgeUnmatchedBtn', async () => {
  const {rows} = await api('/api/notices/cleanup-preview', {});
  modal('预览将隐藏的公告', `<p>共 ${rows.length} 条。可在台账恢复已隐藏记录。</p>
    <ul>${rows.slice(0, 100).map(row => `<li>${esc(row.title)}</li>`).join('')}</ul>
    ${rows.length > 100 ? '<p>以上显示前 100 条。</p>' : ''}
    <button id="confirmCleanup" class="primary">确认隐藏</button>`);
  bind('confirmCleanup', async () => {
    const r = await api('/api/notices/purge-unmatched', {ids: rows.map(row => row.id)});
    by('modal').close(); message(r.message); offset = 0; await notices();
  });
});
bind('restoreHiddenBtn', async () => {
  const r = await api('/api/notices/restore-hidden', {}); message(r.message); await notices();
});
bind('testBrowserBtn', async () => {
  const button = by('testBrowserBtn'); button.disabled = true;
  try { message((await api('/api/browser/test', {})).message); }
  finally { button.disabled = false; }
});
bind('saveFilesDirBtn', async () => { const r = await api('/api/settings', {files_dir: by('filesDirInput').value.trim()}); by('filesDirInput').value = r.settings.files_dir; message('已保存本地目录：' + r.settings.files_dir); });
bind('openFilesDirBtn', async () => { message((await api('/api/files/open-dir', {})).message); });
bind('refreshFilesBtn', filesView);
bind('prev', () => { offset = Math.max(0, offset - 50); return notices(); });
bind('next', () => { offset += 50; return notices(); });
bind('demo', async () => { const r = await api('/api/demo', {}); message(`已加载 ${r.added} 条示例公告`); await notices(); });
bind('importBtn', importBox);
bind('refresh', () => jobView(true));
bind('addPlatBtn', openAddPlatform);
bind('refreshInterv', intervView);
bind('simIntervBtn', async () => { const r = await api('/api/interventions/simulate', {source: 'ccgp'}); message(r.message); await intervView(); });
bind('addRuleBtn', () => openRuleModal(null));
bind('resetRulesBtn', async () => { message((await api('/api/keywords/reset', {})).message); await keysView(); });
bind('reanalyzeBtn', async () => { message((await api('/api/keywords/reanalyze', {})).message); });
bind('runTestBtn', async () => {
  const res = await api('/api/keywords/test', {text: by('testText').value});
  by('testResult').innerHTML = res.hits.length
    ? `<p><b>综合吻合度：${res.match_score}%</b> &nbsp; 命中主题：${pills(res.tags)}</p>` + res.hits.map(h => `<div class="ev"><b>${esc(h.tag)}</b> · 命中词：${esc((h.keywords || []).join('、'))}<p>${esc(h.quote)}</p></div>`).join('')
    : '<p class="muted">未命中任何已启用规则（吻合度 0%）。</p>';
});

bind('navDesk', () => navigate('desk'));
bind('navJobs', () => navigate('jobs'));
bind('navFiles', () => navigate('filesTab'));
bind('navInterv', () => navigate('interv'));
bind('navKeys', () => navigate('keys'));
bind('close', () => by('modal').close());

resetChartCountdown();
invoke(notices)();
