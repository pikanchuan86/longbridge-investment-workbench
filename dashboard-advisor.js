/* 巴菲特 — One Person, One Chat Box.
   Minimalist Chat-First Investment Advisor interface. All cockpit modules,
   theme controls, refresh/backup, and multi-session history remain 1 click away
   inside the slide-over menu or full Cockpit view (?view=cockpit). */
(function () {
  if (typeof document === 'undefined' || !document.body) return;

  const STORAGE_KEY = 'workbench.advisor.chats.v1';
  const ADV = {
    mode: 'advisor',
    perspective: 'pragmatic',
    status: { engine: 'deterministic', engine_label: '巴菲特确定性引擎', connected: false },
    chats: [],
    activeId: null,
    streaming: false,
    abortCtrl: null,
  };

  function loadChats() {
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      const parsed = raw ? JSON.parse(raw) : [];
      return Array.isArray(parsed) ? parsed : [];
    } catch (e) {
      return [];
    }
  }
  function saveChats() {
    try { localStorage.setItem(STORAGE_KEY, JSON.stringify(ADV.chats.slice(0, 40))); } catch (e) {}
  }
  function uid() {
    return 'adv-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 6);
  }
  function activeChat() {
    return ADV.chats.find((c) => c.id === ADV.activeId) || null;
  }

  function setMode(mode) {
    ADV.mode = mode === 'cockpit' ? 'cockpit' : 'advisor';
    document.body.classList.toggle('adv-chat-mode', ADV.mode === 'advisor');
    $('advModeAdvisor')?.classList.toggle('active', ADV.mode === 'advisor');
    $('advModeCockpit')?.classList.toggle('active', ADV.mode === 'cockpit');
    if (ADV.mode === 'advisor') {
      renderPulse();
      renderMessages();
    }
  }
  window.setAdvisorMode = setMode;

  function openAdvisorWithPrompt(promptText) {
    setMode('advisor');
    if (!activeChat() || activeChat().messages.length > 0) createNewChat();
    sendMessage(promptText);
  }
  window.openAdvisorWithPrompt = openAdvisorWithPrompt;

  const prevGoTab = goTab;
  goTab = function (name) {
    if (ADV.mode === 'advisor') setMode('cockpit');
    prevGoTab(name);
  };

  /* ---------- Safe Markdown + Symbol Linking ---------- */
  function stripStreamingFence(raw) {
    let text = String(raw || '').replace(/<think>[\s\S]*?(?:<\/think>|$)/gi, '');
    text = text.replace(/```\s*(?:advisor|json)\b[\s\S]*?```/gi, '').trim();
    const openIdx = text.search(/```\s*(?:advisor|json)\b/i);
    if (openIdx !== -1) text = text.slice(0, openIdx).trim();
    return text;
  }

  function linkKnownSymbols(escapedHtml) {
    const syms = new Set((D?.normalized?.account?.positions || []).map((p) => canonicalSymbol(p.symbol)));
    if (!syms.size) return escapedHtml;
    return escapedHtml.replace(/\b([A-Z]{2,5}\.US|\d{1,5}\.HK|[A-Z]{2,5}\d{6}[CP]\d+\.US)\b/g, (m) => {
      const canon = canonicalSymbol(m);
      return syms.has(canon) ? `<button type="button" class="adv-sym-link" data-adv-sym="${esc(canon)}">${esc(m)}</button>` : m;
    });
  }

  function inlineMd(text) {
    let s = esc(text);
    s = s.replace(/`([^`]+)`/g, '<code>$1</code>');
    s = s.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    return linkKnownSymbols(s);
  }

  function renderAdvisorMarkdown(rawText) {
    const text = stripStreamingFence(rawText);
    if (!text) return '';
    const lines = text.split(/\r?\n/);
    const out = [];
    let listType = null;
    const closeList = () => { if (listType) { out.push(`</${listType}>`); listType = null; } };
    for (let i = 0; i < lines.length; i++) {
      const t = lines[i].trim();
      if (!t) { closeList(); continue; }
      if (/^[-*_]{3,}$/.test(t)) { closeList(); out.push('<hr>'); continue; }
      if (t.startsWith('|') && t.endsWith('|') && i + 1 < lines.length && /^\|[\s:-]+(?:\|[\s:-]+)+\|?$/.test(lines[i + 1].trim())) {
        closeList();
        const parseCells = (row) => row.replace(/^\|/, '').replace(/\|$/, '').split('|').map((c) => inlineMd(c.trim()));
        const headers = parseCells(t);
        i += 2;
        const rows = [];
        while (i < lines.length && lines[i].trim().startsWith('|')) {
          rows.push(parseCells(lines[i].trim()));
          i++;
        }
        i--;
        out.push(`<div class="adv-table-wrap"><table><thead><tr>${headers.map((h) => `<th>${h}</th>`).join('')}</tr></thead><tbody>${rows.map((r) => `<tr>${headers.map((_, idx) => `<td>${r[idx] || ''}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`);
        continue;
      }
      const h = t.match(/^#{1,4}\s+(.+)$/);
      if (h) { closeList(); out.push(`<h4>${inlineMd(h[1])}</h4>`); continue; }
      const bq = t.match(/^>\s*(.+)$/);
      if (bq) { closeList(); out.push(`<blockquote>${inlineMd(bq[1])}</blockquote>`); continue; }
      const ul = t.match(/^[-*•]\s+(.+)$/);
      if (ul) {
        if (listType !== 'ul') { closeList(); out.push('<ul>'); listType = 'ul'; }
        out.push(`<li>${inlineMd(ul[1])}</li>`);
        continue;
      }
      const ol = t.match(/^\d+[.、]\s+(.+)$/);
      if (ol) {
        if (listType !== 'ol') { closeList(); out.push('<ol>'); listType = 'ol'; }
        out.push(`<li>${inlineMd(ol[1])}</li>`);
        continue;
      }
      closeList();
      out.push(`<p>${inlineMd(t)}</p>`);
    }
    closeList();
    return out.join('');
  }

  /* ---------- Minimal Shell Mount ---------- */
  function installAdvisorShell() {
    // Keep cockpit header toggle so returning from Cockpit to 巴菲特 is always 1 click
    const actions = document.querySelector('.bar > div:last-child');
    if (actions && !$('advModeSwitch')) {
      actions.insertAdjacentHTML(
        'afterbegin',
        `<div class="adv-mode-switch" id="advModeSwitch" role="tablist" aria-label="工作模式切换"><button type="button" class="active" id="advModeAdvisor">巴菲特对话</button><button type="button" id="advModeCockpit">数据看板</button></div>`
      );
      $('advModeAdvisor').onclick = () => setMode('advisor');
      $('advModeCockpit').onclick = () => setMode('cockpit');
    }

    const mainEl = document.querySelector('main');
    if (mainEl && !$('advShell')) {
      mainEl.insertAdjacentHTML(
        'beforebegin',
        `<div class="adv-side-backdrop" id="advSideBackdrop"></div>
        <section class="adv-shell" id="advShell" aria-label="巴菲特对话">
          <aside class="adv-sidebar" id="advSidebar">
            <button type="button" class="adv-new-btn" id="advNewChat">＋ 新对话</button>
            <div class="adv-pulse" id="advPulse">
              <div class="adv-pulse-head"><span class="pro-eyebrow" style="margin:0">我的账户</span><button type="button" class="ghost table-action" id="advOpenCockpitSide" style="margin:0">看板 →</button></div>
              <div class="adv-pulse-grid" id="advPulseGrid"><div class="sub">读取中…</div></div>
            </div>
            <div class="adv-history-head">历史对话</div>
            <div class="adv-history" id="advHistory"></div>
            <div class="adv-side-tools">
              <button type="button" class="ghost" id="advSideTheme">切换深色 / 浅色</button>
              <button type="button" class="ghost" id="advSideRefresh">刷新账户数据</button>
              <div class="sub" id="advEngineNote" style="margin:2px 4px 0">巴菲特 · AI 只读分析</div>
            </div>
          </aside>
          <div class="adv-stage">
            <div class="adv-minimal-bar">
              <button type="button" class="adv-min-btn" id="advMenuBtn" aria-label="打开菜单与历史">☰</button>
              <div class="adv-person-id"><span class="adv-person-seal" aria-hidden="true">巴</span><span>巴菲特</span></div>
              <div style="display:flex;align-items:center;gap:4px">
                <button type="button" class="adv-min-btn" id="advTopNew" aria-label="开启新对话">＋</button>
                <button type="button" class="adv-min-btn" id="advTopCockpit">看板</button>
              </div>
            </div>
            <div class="adv-stream" id="advStream">
              <div class="adv-stream-inner" id="advMessages"></div>
            </div>
            <div class="adv-composer-dock">
              <div class="adv-composer-inner">
                <div class="adv-composer-box">
                  <textarea id="advInput" rows="1" placeholder="跟巴菲特说…"></textarea>
                  <button type="button" class="adv-send-btn" id="advSendBtn" aria-label="发送">↑</button>
                </div>
                <div class="adv-composer-foot">
                  <span>巴菲特 AI 投资顾问 · 安全边际与赔率纪律 · 非本人，不构成投资建议</span>
                </div>
              </div>
            </div>
          </div>
        </section>`
      );

      const toggleSidebar = () => { $('advSidebar').classList.toggle('open'); $('advSideBackdrop').classList.toggle('open'); };
      $('advMenuBtn').onclick = toggleSidebar;
      $('advSideBackdrop').onclick = closeSidebar;
      $('advNewChat').onclick = () => { createNewChat(); closeSidebar(); };
      $('advTopNew').onclick = () => createNewChat();
      $('advTopCockpit').onclick = () => setMode('cockpit');
      $('advOpenCockpitSide').onclick = () => { closeSidebar(); setMode('cockpit'); };
      $('advSideTheme').onclick = () => { $('proThemeToggle')?.click(); closeSidebar(); };
      $('advSideRefresh').onclick = () => { closeSidebar(); $('reload')?.click(); };

      const input = $('advInput');
      input.addEventListener('input', () => {
        input.style.height = 'auto';
        input.style.height = Math.min(140, input.scrollHeight) + 'px';
      });
      input.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
          e.preventDefault();
          handleSubmit();
        }
      });
      $('advSendBtn').onclick = () => {
        if (ADV.streaming) { ADV.abortCtrl?.abort(); return; }
        handleSubmit();
      };
    }

    if (!$('advLightbox')) {
      document.body.insertAdjacentHTML(
        'beforeend',
        `<div class="adv-lightbox" id="advLightbox" role="dialog" aria-modal="true" aria-label="高清研判长图"><img id="advLightboxImg" alt="研判长图"><div class="toolbar"><a id="advLightboxDownload" download class="pill" style="padding:8px 14px;background:var(--focus);color:#fff;border-color:var(--focus)">下载高清长图 PNG</a><button type="button" class="ghost" id="advLightboxClose">关闭 Esc</button></div></div>`
      );
      const closeLb = () => $('advLightbox')?.classList.remove('open');
      $('advLightboxClose').onclick = closeLb;
      $('advLightbox').onclick = (e) => { if (e.target === $('advLightbox')) closeLb(); };
      document.addEventListener('keydown', (e) => { if (e.key === 'Escape') { closeLb(); closeSidebar(); } });
    }
  }

  function openLightbox(url, filename) {
    if (!url || !$('advLightbox')) return;
    $('advLightboxImg').src = url;
    $('advLightboxDownload').href = url;
    $('advLightboxDownload').setAttribute('download', filename || 'buffett-card.png');
    $('advLightbox').classList.add('open');
  }

  function closeSidebar() {
    $('advSidebar')?.classList.remove('open');
    $('advSideBackdrop')?.classList.remove('open');
  }

  function createNewChat() {
    const chat = { id: uid(), title: '向巴菲特咨询', updatedAt: new Date().toISOString(), messages: [] };
    ADV.chats.unshift(chat);
    ADV.activeId = chat.id;
    saveChats();
    renderHistory();
    renderMessages();
    $('advInput')?.focus();
    return chat;
  }

  function renderPulse() {
    const grid = $('advPulseGrid');
    if (!grid || !D) return;
    const a = D.normalized?.account || {}, r = D.risk || {}, m = D.market_score || {};
    const highWarn = (r.warnings || []).filter((w) => w.level === 'high').length;
    grid.innerHTML = [
      ['净资产', `${n(a.net_assets, 0)} ${a.base_currency || 'USD'}`, ''],
      ['现金占比', pct(r.cash_pct), ''],
      ['高优告警', `${highWarn} 项`, highWarn ? 'negative' : 'positive'],
      ['市场评分', `${m.score ?? '—'}/100`, ''],
    ].map(([l, v, c]) => `<div class="adv-pulse-item"><span>${esc(l)}</span><strong class="${c}">${esc(v)}</strong></div>`).join('');
  }

  function renderHistory() {
    const box = $('advHistory');
    if (!box) return;
    if (!ADV.chats.length) {
      box.innerHTML = '<div class="sub" style="padding:6px 4px">还没有对话记录</div>';
      return;
    }
    box.innerHTML = ADV.chats.map((c) => `<div class="adv-chat-item ${c.id === ADV.activeId ? 'active' : ''}" data-chat-id="${esc(c.id)}" role="button" tabindex="0"><span class="adv-chat-title">${esc(c.title || '向巴菲特咨询')}</span><button type="button" class="adv-chat-del" data-del-chat="${esc(c.id)}" aria-label="删除对话">×</button></div>`).join('');
    box.querySelectorAll('[data-chat-id]').forEach((el) => {
      el.onclick = (e) => {
        if (e.target.closest('[data-del-chat]')) return;
        ADV.activeId = el.dataset.chatId;
        renderHistory();
        renderMessages();
        closeSidebar();
      };
    });
    box.querySelectorAll('[data-del-chat]').forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        ADV.chats = ADV.chats.filter((c) => c.id !== btn.dataset.delChat);
        if (ADV.activeId === btn.dataset.delChat) ADV.activeId = ADV.chats[0]?.id || null;
        saveChats();
        renderHistory();
        renderMessages();
      };
    });
  }

  function renderChartCard(chart) {
    if (!chart || !chart.card_data) return '';
    const rpe = chart.card_data?.reverse_pe;
    const rpeStrip = rpe && rpe.available
      ? `<div class="adv-rpe-strip"><b>Reverse PE 估值反推</b><span>${esc(rpe.tag || '')}：当前 <code>${esc(String(rpe.pe))}x</code>（${esc(String(rpe.horizon_years))}年按 ${esc(String(rpe.exit_pe))}x 退出）拿 10% 年化需利润年增 <strong>+${esc(String(rpe.req_cagr_pct))}%</strong>；若按 12% 增长，到手约 <strong>${rpe.investor_cagr_at_12_pct >= 0 ? '+' : ''}${esc(String(rpe.investor_cagr_at_12_pct))}%/年</strong></span></div>`
      : (rpe && rpe.verdict ? `<div class="adv-rpe-strip"><b>Reverse PE 估值反推</b><span>${esc(rpe.verdict)}</span></div>` : '');
    // When the real 1720px retina PNG card is rendered, display it cleanly as the visual hero (no duplicate HTML boxes!)
    if (chart.image_url) {
      const fn = chart.image_name || 'buffett-card.png';
      return `<article class="adv-chart-card" style="padding:10px;border-top-width:1px;border-top-color:var(--line-strong)"><img class="adv-png-thumb" style="max-height:none" src="${esc(chart.image_url)}" alt="${esc(chart.title || '研判长图')}" data-zoom-img="${esc(chart.image_url)}" data-zoom-name="${esc(fn)}">${rpeStrip}<div class="adv-png-preview" style="margin-top:8px"><span class="sub" style="margin:0">${esc(chart.title || '研判长图')} · ${esc(chart.seconds?.data ?? '—')}s 取数 / ${esc(chart.seconds?.render ?? '—')}s 出图</span><div class="toolbar" style="margin:0"><button type="button" class="ghost table-action" style="margin:0" data-zoom-img="${esc(chart.image_url)}" data-zoom-name="${esc(fn)}">全屏放大</button><a class="pill" style="padding:5px 11px;background:var(--focus);color:#fff;border-color:var(--focus)" href="${esc(chart.image_url)}" download="${esc(fn)}">保存高清 PNG</a></div></div></article>`;
    }
    const cd = chart.card_data;
    const pngBlock = '';

    if (cd.kind === 'a_share') {
      const br = cd.breadth || {}, lim = cd.limits || {}, to = cd.turnover || {}, sc = cd.scenarios;
      const idxHtml = (cd.indices || []).map((x) => `<div class="pro-mini-tile"><span>${esc(x.name)}</span><strong>${n(x.close, 2)} <small class="${Number(x.chg_pct) >= 0 ? 'bad' : 'good'}">${sign(x.chg_pct)}%</small></strong><span class="sub" style="margin:2px 0 0">${esc((x.layers || []).join('/'))}</span></div>`).join('');
      const scenHtml = sc ? `<div class="adv-scen-grid"><div class="adv-scen-tile up"><span class="sub" style="margin:0">强势 · 站上 ${n(sc.up_target, 2)}</span><div class="adv-scen-prob bad">${n(sc.up, 0)}%</div></div><div class="adv-scen-tile base"><span class="sub" style="margin:0">区间反复</span><div class="adv-scen-prob">${n(sc.base, 0)}%</div></div><div class="adv-scen-tile down"><span class="sub" style="margin:0">弱势 · 跌破 ${n(sc.down_target, 2)}</span><div class="adv-scen-prob good">${n(sc.down, 0)}%</div></div></div>` : '';
      return `<article class="adv-chart-card"><div class="adv-chart-head"><div class="adv-chart-title-wrap"><span class="adv-seal">复</span><div><h3 class="adv-chart-title">${esc(cd.date || '')} A 股盘后复盘</h3><div class="sub" style="margin:2px 0 0">${esc(cd.tag || '')}</div></div></div><div class="pro-sim-kpis" style="margin:0;grid-template-columns:repeat(3,auto)"><div class="pro-mini-tile"><span>涨 / 跌</span><strong>${br.up ?? '—'} / ${br.down ?? '—'}</strong></div><div class="pro-mini-tile"><span>涨停 / 炸板</span><strong>${lim.zt ?? '—'} / ${lim.zb ?? '—'}</strong></div><div class="pro-mini-tile"><span>成交额</span><strong>${to.amount_trillion ?? '—'}万亿</strong></div></div></div><div class="adv-card-metrics">${idxHtml}</div>${scenHtml}${pngBlock}</article>`;
    }

    const p = cd.price || {}, vol = cd.vol || {}, sc = cd.scenarios;
    const layersHtml = (cd.layers || []).map((l) => `<div class="adv-layer-tile ${esc(l.tone || '')}"><span>${esc(l.name)}</span><strong>${esc(l.dir)}</strong><small>${esc(l.pos || '')}</small></div>`).join('');
    const scenHtml = sc ? `<div class="adv-scen-grid"><div class="adv-scen-tile up"><span class="sub" style="margin:0">强势 · 站上 ${n(sc.up_target, 2)}</span><div class="adv-scen-prob bad">${n(sc.up, 0)}%</div><span class="sub" style="margin:0">${sc.up_ci ? `区间 ${sc.up_ci[0]}–${sc.up_ci[1]}% · ` : ''}基准 ${sc.base_rate?.up ?? '—'}%</span></div><div class="adv-scen-tile base"><span class="sub" style="margin:0">区间反复</span><div class="adv-scen-prob">${n(sc.base, 0)}%</div><span class="sub" style="margin:0">样本 n=${sc.n ?? '—'}（${esc(sc.level || 'L1')}）</span></div><div class="adv-scen-tile down"><span class="sub" style="margin:0">弱势 · 跌破 ${n(sc.down_target, 2)}</span><div class="adv-scen-prob good">${n(sc.down, 0)}%</div><span class="sub" style="margin:0">${sc.down_ci ? `区间 ${sc.down_ci[0]}–${sc.down_ci[1]}% · ` : ''}基准 ${sc.base_rate?.down ?? '—'}%</span></div></div>` : '';
    const lvBox = (title, rows) => `<div class="adv-level-box"><b>${title}</b>${(rows || []).map((r) => `<div class="adv-level-row"><span>${n(r.price, 2)} <small style="color:var(--muted)">${esc(r.label || '')}</small></span><span>${sign(r.dist_pct)}%</span></div>`).join('') || '<span class="sub">—</span>'}</div>`;
    return `<article class="adv-chart-card"><div class="adv-chart-head"><div class="adv-chart-title-wrap"><span class="adv-seal">研</span><div><h3 class="adv-chart-title">${esc(cd.name || cd.symbol)} <span style="font-family:var(--font-mono);font-size:14px;color:var(--muted)">${esc(cd.symbol || '')}</span></h3><div class="sub" style="margin:2px 0 0">${esc(cd.exchange || '')} · ${esc(cd.quote_time || cd.date || '')}</div></div></div><div class="adv-chart-price"><strong>${n(p.last, 2)}</strong> <span class="${Number(p.chg_pct) >= 0 ? 'bad' : 'good'}" style="font-weight:700">${sign(p.chg_pct)}%</span><div class="sub" style="margin:2px 0 0">距高点 ${pct(p.ytd_drawdown)} · 波动 ${pct(vol.ann20)}</div></div></div><div class="adv-layers-grid">${layersHtml}</div>${scenHtml}<div class="adv-levels-grid">${lvBox('压力位', cd.levels_up)}${lvBox('支撑位', cd.levels_down)}${lvBox('止损参考', cd.stops)}</div>${pngBlock}</article>`;
  }

  function renderMacroCard(macro) {
    if (!macro || !Array.isArray(macro.series)) return '';
    const d = macro.derived || {};
    const spreadBadge = d.spread_10y_2y_bp != null
      ? `<span class="pill ${d.spread_10y_2y_bp < 0 ? 'high' : 'pass'}">10Y−2Y ${d.spread_10y_2y_bp >= 0 ? '+' : ''}${d.spread_10y_2y_bp}bp · ${esc(d.curve_label || '')}</span>`
      : '';
    const tiles = macro.series.map((s) => {
      if (s.error) return `<div class="pro-mini-tile"><span>${esc(s.name)}</span><strong>—</strong><small class="sub" style="margin:2px 0 0">${esc(s.error)}</small></div>`;
      const u = s.unit === '指数' ? '' : (s.unit || '');
      let sub = '';
      if (s.prior != null) sub = `上期 ${s.prior}% · ${s.as_of || ''}`;
      else if (s.chg_1m != null) {
        const chg = s.id === 'UNRATE' ? `${s.chg_1m >= 0 ? '+' : ''}${s.chg_1m.toFixed(1)}pp`
          : (s.unit === '%' ? `${s.chg_1m >= 0 ? '+' : ''}${Math.round(s.chg_1m * 100)}bp` : `${s.chg_1m >= 0 ? '+' : ''}${s.chg_1m.toFixed(2)}`);
        sub = `1月 ${chg} · ${s.as_of || ''}`;
      } else {
        sub = s.as_of || '';
      }
      return `<div class="pro-mini-tile"><span>${esc(s.name)}</span><strong>${esc(String(s.value))}${esc(u)}</strong><small class="sub" style="margin:2px 0 0">${esc(sub)}</small></div>`;
    }).join('');
    const notes = macro.series.filter((s) => s.note).map((s) => `${s.name}：${s.note}`).concat(macro.errors || []);
    const noteHtml = notes.length ? `<div class="sub" style="margin:8px 0 0">口径说明：${esc(notes.join('；'))}</div>` : '';
    return `<article class="adv-chart-card"><div class="adv-chart-head"><div class="adv-chart-title-wrap"><span class="adv-seal">宏</span><div><h3 class="adv-chart-title">${esc(macro.title || '美国宏观快照 · FRED')}</h3><div class="sub" style="margin:2px 0 0">取数 ${esc(macro.generated_bj || '')} 北京 · 免密钥公开 CSV</div></div></div><div>${spreadBadge}</div></div><div class="adv-card-metrics">${tiles}</div>${noteHtml}</article>`;
  }

  function renderKellyCard(k) {
    if (!k || !k.symbol) return '';
    const isPass = k.verdict === 'pass';
    const badgeCls = isPass ? 'pass' : 'high';
    const legs = k.legs || {};
    const legRow = (side, label) => {
      const l = legs[side] || {};
      return `<tr><td><strong>${label}</strong></td><td><code>${esc(l.symbol || '—')}</code></td><td>${l.bid ?? '—'} / ${l.ask ?? '—'}</td><td>${l.spread_pct != null ? `${l.spread_pct}%` : '—'}</td><td>${l.oi ?? '—'}</td><td>${l.iv != null ? `${l.iv}%` : '—'}</td></tr>`;
    };
    const reasonsHtml = (k.reasons || []).length
      ? `<div class="sub" style="margin:8px 0 0">判定依据：${esc(k.reasons.join('；'))}</div>`
      : '';
    return `<article class="adv-chart-card"><div class="adv-chart-head"><div class="adv-chart-title-wrap"><span class="adv-seal">凯</span><div><h3 class="adv-chart-title">${esc(k.symbol)} 财报双买 Kelly v2 审计</h3><div class="sub" style="margin:2px 0 0">现价 ${esc(String(k.spot ?? '—'))} · 到期 ${esc(k.expiry || '—')} · ATM ${esc(String(k.strike ?? '—'))} · ${esc(k.kelly_fraction_label || '')}</div></div></div><div><span class="pill ${badgeCls}">${esc(isPass ? '通过硬门' : '别下注')}</span></div></div><div class="adv-card-metrics"><div class="pro-mini-tile"><span>一组真实 Ask 成本</span><strong>$${esc(String(k.cost_per_pair_usd ?? '—'))}</strong><small class="sub" style="margin:2px 0 0">占股价 ${k.straddle_mid_pct ?? '—'}%（定价 ${k.cost_vs_apex_priced ?? '—'}×）</small></div><div class="pro-mini-tile"><span>扣成本收缩后净期望</span><strong class="${(k.mean_r_net_pct ?? 0) > 0 ? 'good' : 'bad'}">${k.mean_r_net_pct != null ? `${k.mean_r_net_pct >= 0 ? '+' : ''}${k.mean_r_net_pct}%` : '—'}</strong><small class="sub" style="margin:2px 0 0">${k.n_quarters ?? '—'}季均值 ${k.mean_ratio_raw ?? '—'} → ${k.mean_ratio_shrunk ?? '—'}</small></div><div class="pro-mini-tile"><span>Bootstrap p(r≤0)</span><strong class="${(k.p_mean_le0 ?? 1) < 0.1 ? 'good' : 'bad'}">${k.p_mean_le0 != null ? `${(k.p_mean_le0 * 100).toFixed(1)}%` : '—'}</strong><small class="sub" style="margin:2px 0 0">门槛 &lt; 10% · 跨样本先验 ${k.prior_tickers || 0} 只</small></div><div class="pro-mini-tile"><span>建议仓位 f</span><strong>${k.f_used_pct ?? 0}%</strong><small class="sub" style="margin:2px 0 0">对数全凯利 ${k.kelly_log_full_pct ?? 0}%</small></div></div><div class="adv-table-wrap"><table><thead><tr><th>腿</th><th>合约</th><th>买/卖</th><th>价差</th><th>OI</th><th>IV</th></tr></thead><tbody>${legRow('C', 'Call')}${legRow('P', 'Put')}</tbody></table></div>${reasonsHtml}</article>`;
  }

  const WD_STORAGE_KEY = 'buffett.wealth_day.v1';
  const WD_DEFAULTS = {
    unit: '万元', income: 3.0, expense: 1.5, cash: 9.0, invest: 50.0, highDebt: 0,
    freedomYears: 10, crashPct: 30, coolDays: 7,
    risks: { leverage: false, debt: false, lowRunway: false, shortMoney: false, concentrated: false, forcedSell: false },
    mirror: [1, 1, 1, 1, 1, 1],
  };
  const WD_MIRROR_QS = [
    ['过去≥3年扣费后选股跑赢同日定投指数吗？', '没有/不知道 (0)', '差不多打平 (1)', '明确跑赢 (2)'],
    ['上一次市场暴跌时你实际干了什么？', '恐慌卖出 (0)', '僵住/空仓 (1)', '照计划/逆势加仓 (2)'],
    ['每周花几小时研究公司基本面（盯盘不算）？', '< 1 小时 (0)', '1–4 小时 (1)', '≥ 5 小时 (2)'],
    ['能为手里每只股写一句话的经营卖出条件吗？', '完全不能 (0)', '部分能 (1)', '全部能 (2)'],
    ['能讲清每家持仓公司护城河与赚钱逻辑吗？', '不能 (0)', '部分能 (1)', '全部能 (2)'],
    ['平时多久刷一次股价行情？', '一天好几次 (0)', '每天一次 (1)', '每周≤1次 (2)'],
  ];
  const WD_RISK_ITEMS = [
    ['leverage', '有融资、杠杆基金或没彻底搞懂的期权'],
    ['debt', '存在高息负债（如信用卡分期/消费贷）'],
    ['lowRunway', '纯现金安全垫不足 3–6 个月真实开销'],
    ['shortMoney', '把 5 年内刚性要用的钱放进了股市'],
    ['concentrated', '单一股票或雇主公司超可投资产 10%'],
    ['forcedSell', '存在会逼你在谷底清仓的突发刚性支出'],
  ];

  function loadWD() {
    try {
      const saved = JSON.parse(localStorage.getItem(WD_STORAGE_KEY) || 'null');
      if (saved && typeof saved === 'object') {
        return {
          ...WD_DEFAULTS,
          ...saved,
          risks: { ...WD_DEFAULTS.risks, ...(saved.risks || {}) },
          mirror: Array.isArray(saved.mirror) && saved.mirror.length === 6 ? saved.mirror : WD_DEFAULTS.mirror.slice(),
        };
      }
    } catch (e) {}
    return { ...WD_DEFAULTS, risks: { ...WD_DEFAULTS.risks }, mirror: WD_DEFAULTS.mirror.slice() };
  }
  function saveWD(st) { try { localStorage.setItem(WD_STORAGE_KEY, JSON.stringify(st)); } catch (e) {} }

  function computeWD(st) {
    const inc = Math.max(0, Number(st.income) || 0);
    const exp = Math.max(0.01, Number(st.expense) || 0.01);
    const cash = Math.max(0, Number(st.cash) || 0);
    const inv = Math.max(0, Number(st.invest) || 0);
    const debt = Math.max(0, Number(st.highDebt) || 0);
    const years = Math.max(1, Number(st.freedomYears) || 10);
    const netMonthly = inc - exp;
    const savingsRate = inc > 0 ? (netMonthly / inc) * 100 : 0;
    const runway = cash / exp;
    const freedomMonths = (cash + inv) / exp;
    const enoughTarget = exp * 12 * years;
    const stress50 = inv * 0.5;
    const score = st.mirror.reduce((a, b) => a + (Number(b) || 0), 0);
    const panicDowngrade = Number(st.mirror[1]) === 0 && score >= 6;
    let tier = '指数建设者', sleeveCap = '0%（全宽基指数核心）', singleCap = '0%';
    if (score >= 10 && !panicDowngrade) { tier = '商业分析师'; sleeveCap = '自主设定（5–10 家集中持仓，严守归零线）'; singleCap = '须写明理由与经营推翻条款'; }
    else if (score >= 6 && !panicDowngrade) { tier = '核心加信念型'; sleeveCap = '≤ 15%（可投资产上限 10%–20%）'; singleCap = '≤ 5%'; }
    else if (panicDowngrade) { tier = '指数建设者（暴跌恐慌降档保护）'; sleeveCap = '0%（先验证大跌拿得住再升级）'; singleCap = '0%'; }
    const activeRisks = WD_RISK_ITEMS.filter(([k]) => st.risks[k]).map(([, label]) => label);
    if (debt > 0 && !st.risks.debt) activeRisks.unshift(`存在高息负债 ${debt} ${st.unit}（优先还清 = 锁定无风险高回报）`);
    if (runway < 3 && !st.risks.lowRunway) activeRisks.push(`纯现金安全垫仅 ${runway.toFixed(1)} 个月（低于 3 个月底线）`);
    return { inc, exp, cash, inv, debt, years, netMonthly, savingsRate, runway, freedomMonths, enoughTarget, stress50, score, panicDowngrade, tier, sleeveCap, singleCap, activeRisks };
  }

  function buildWDManualText(st, c) {
    const u = st.unit || '万元';
    const today = new Date().toISOString().slice(0, 10);
    return `# 我的《一页纸个人财富操作手册》\n生成日期：${today}（财富日 · 当天严禁交易）\n\n## 1. 足够宣言与底账\n- 足够宣言：对我而言，「足够」是 ${c.years} 年自由，按今日购买力约需 ${c.enoughTarget.toFixed(1)} ${u}。\n- 当前自由月数：${c.freedomMonths.toFixed(1)} 个月（纯现金安全垫 ${c.runway.toFixed(1)} 个月，储蓄率 ${c.savingsRate.toFixed(1)}%，月结余 ${c.netMonthly.toFixed(2)} ${u}）。\n- 50% 腰斩压力测试：若投资额 ${c.inv} ${u} 跌去一半至 ${c.stress50.toFixed(1)} ${u}，我能否不割肉？（若扛不住，立刻调低仓位/加厚安全垫）。\n\n## 2. 归零审计铁律\n- 当前标红隐患：${c.activeRisks.length ? c.activeRisks.join('；') : '暂无（保持零杠杆、零高息债、现金安全垫达标）'}。\n- 硬红线：绝不碰融资与看不懂的衍生品；先清高息债；5 年内刚性用钱不进股市。\n\n## 3. 投资者定级与四层蓝图\n- 诚实镜子得分：${c.score}/12 → **${c.tier}**。\n- 四层顺序：安全垫（3–6 月现金）→ 宽基低费率指数核心 → 信念卫星仓（${c.sleeveCap}，单股 ${c.singleCap}）→ 可选干火药。\n- 铁律：无卡不买（每只个股须填完 7 项决策卡：故事 / 世界前提 / 生意本质 / Reverse PE 隐含增速 / 盈亏比 / 经营推翻假设条款[股价不算] / 仓位）。\n\n## 4. 崩盘信（组合回撤 -${st.crashPct}% 时拆封）\n写给未来惊慌失措的自己：\n1. 先问一句：是公司经营基本面被推翻了，还是单纯股价波动撞上了情绪？\n2. 记住：美股 90 年全部净财富来自 4% 的公司，错过最好的 10 天收益腰斩，且 6 天紧挨最惨 10 天前后两周。\n3. 卖出核心仓位前，必须强制等待 ${st.coolDays} 天冷静期并重读本页手册（仅财务造假、紧急现金刚需或经营推翻假设条款触发除外）。\n4. 下次财富日：明年今日。\n`;
  }

  function buildWDManualHtml(st, c) {
    const u = esc(st.unit || '万元');
    const today = new Date().toISOString().slice(0, 10);
    const risksHtml = c.activeRisks.length
      ? `<ul>${c.activeRisks.map((r) => `<li>${esc(r)}</li>`).join('')}</ul>`
      : '<p>当前未勾选归零红线隐患，请继续守住零杠杆、零高息债与现金安全垫底线。</p>';
    return `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>个人财富操作手册 · 财富日 ${today}</title><style>body{font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Noto Sans SC",sans-serif;background:#f5f2eb;color:#1b1f24;margin:0;padding:24px 16px;line-height:1.65}.page{max-width:760px;margin:0 auto;background:#fff;border:1px solid #dfd8ca;border-radius:14px;padding:28px 30px;box-shadow:0 8px 28px rgba(0,0,0,.05)}h1{margin:0 0 6px;font-size:24px;font-family:Georgia,"Songti SC",serif}h2{margin:20px 0 8px;font-size:15px;border-left:3px solid #166534;padding-left:10px}.sub{color:#666;font-size:13px}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:10px;margin:14px 0}.kpi{background:#faf8f3;border:1px solid #e7e1d5;border-radius:10px;padding:10px 12px}.kpi span{display:block;font-size:12px;color:#666}.kpi b{font-size:18px;font-family:ui-monospace,monospace}.box{background:#faf8f3;border:1px dashed #c8bfa9;border-radius:10px;padding:14px 16px;margin-top:8px}ul{margin:6px 0;padding-left:20px}.foot{margin-top:20px;padding-top:12px;border-top:1px solid #eee;font-size:12px;color:#777;display:flex;justify-content:space-between;flex-wrap:wrap;gap:8px}@media print{body{background:#fff;padding:0}.page{box-shadow:none;border:0}}</style></head><body><div class="page"><h1>个人财富操作手册（一页纸）</h1><div class="sub">财富日：${today} · 巴菲特 AI 投资顾问（纯本地生成，当天严禁交易）</div><div class="grid"><div class="kpi"><span>自由月数</span><b>${c.freedomMonths.toFixed(1)} 个月</b></div><div class="kpi"><span>现金安全垫</span><b>${c.runway.toFixed(1)} 个月</b></div><div class="kpi"><span>真实储蓄率</span><b>${c.savingsRate.toFixed(1)}%</b></div><div class="kpi"><span>「足够」目标 (${c.years}年)</span><b>${c.enoughTarget.toFixed(1)} ${u}</b></div><div class="kpi"><span>50% 压力测试剩余</span><b>${c.stress50.toFixed(1)} ${u}</b></div><div class="kpi"><span>诚实镜子 (${c.score}/12)</span><b>${esc(c.tier)}</b></div></div><h2>1. 足够宣言</h2><p>对我而言，「足够」是 <b>${c.years} 年</b>自由，按今日购买力约需 <b>${c.enoughTarget.toFixed(1)} ${u}</b>；超过此线后核心任务切换为「绝不亏回去」。</p><h2>2. 归零审计与整改红线</h2>${risksHtml}<h2>3. 四层配置蓝图与「无卡不买」铁律</h2><ul><li>顺序：纯现金安全垫（3–6 个月）→ 低费率宽基指数核心 → 信念卫星仓（<b>${esc(c.sleeveCap)}</b>，单股 <b>${esc(c.singleCap)}</b>）→ 可选干火药。</li><li>无卡不买：每只个股须写明故事、世界前提、护城河、Reverse PE 隐含增速、盈亏比、<b>经营推翻假设条款（股价涨跌不算）</b>与仓位上限。</li></ul><h2>4. 崩盘信（组合回撤 -${st.crashPct}% 时拆封）</h2><div class="box"><p><b>写给未来惊慌失措的自己：</b></p><ul><li>先问清楚：是公司经营事实变了（触发推翻假设条款），还是单纯股价波动撞上了情绪？</li><li>记住数据：美股 90 年全部净财富来自 4% 公司；错过 20 年最佳 10 天收益腰斩，且 6 天紧挨最惨 10 天前后两周；高波动基金基民行为落差达 2.2%/年。</li><li>铁律：卖出核心仓位前强制等待 <b>${st.coolDays} 天冷静期</b>并重读本页手册（仅财务造假、紧急现金刚需或经营推翻条款触发除外）。</li></ul></div><div class="foot"><span>下次财富日：明年今日</span><span>仅为个人纪律手册，不构成投资建议</span></div></div></body></html>`;
  }

  function renderWealthDayCard() {
    const st = loadWD();
    const c = computeWD(st);
    const numInput = (key, label, val, step = '0.5') => `<label class="adv-wd-field"><span>${esc(label)}</span><input type="number" step="${step}" min="0" data-wd-num="${key}" value="${esc(String(val))}"></label>`;
    const risksHtml = WD_RISK_ITEMS.map(([k, lbl]) => `<label class="adv-wd-check"><input type="checkbox" data-wd-risk="${k}" ${st.risks[k] ? 'checked' : ''}><span>${esc(lbl)}</span></label>`).join('');
    const mirrorHtml = WD_MIRROR_QS.map((q, i) => `<div class="adv-wd-q"><span>${i + 1}. ${esc(q[0])}</span><div class="adv-wd-opts">${[0, 1, 2].map((v) => `<button type="button" class="adv-wd-opt ${Number(st.mirror[i]) === v ? 'active' : ''}" data-wd-mirror="${i}" data-wd-val="${v}">${esc(q[v + 1])}</button>`).join('')}</div></div>`).join('');
    return `<article class="adv-chart-card adv-wd-card" id="advWealthDayCard">
      <div class="adv-chart-head">
        <div class="adv-chart-title-wrap"><span class="adv-seal">富</span><div><h3 class="adv-chart-title">财富日 · 一页纸个人财富操作手册</h3><div class="sub" style="margin:2px 0 0">纯本地浏览器计算，绝不上传服务器 · 今天只定规矩，严禁交易</div></div></div>
        <span class="pill ${c.activeRisks.length ? 'warn' : 'pass'}">${esc(c.tier)} · ${c.score}/12</span>
      </div>
      <div class="adv-wd-kpis" id="advWdKpis">
        <div class="pro-mini-tile"><span>自由月数</span><strong>${c.freedomMonths.toFixed(1)} 月</strong><small class="sub" style="margin:2px 0 0">现金垫 ${c.runway.toFixed(1)} 月</small></div>
        <div class="pro-mini-tile"><span>真实储蓄率</span><strong>${c.savingsRate.toFixed(1)}%</strong><small class="sub" style="margin:2px 0 0">月结余 ${c.netMonthly.toFixed(1)} ${esc(st.unit)}</small></div>
        <div class="pro-mini-tile"><span>「足够」目标</span><strong>${c.enoughTarget.toFixed(0)} ${esc(st.unit)}</strong><small class="sub" style="margin:2px 0 0">${c.years} 年购买力自由</small></div>
        <div class="pro-mini-tile"><span>50% 压力测试</span><strong class="bad">${c.stress50.toFixed(1)} ${esc(st.unit)}</strong><small class="sub" style="margin:2px 0 0">投资腰斩后剩余</small></div>
      </div>
      <div class="adv-wd-sec"><b>① 底账与自由月数（单位：${esc(st.unit)}）</b><div class="adv-wd-grid">${numInput('income', '月税后收入', st.income)}${numInput('expense', '月真实开销', st.expense)}${numInput('cash', '一周可取现金', st.cash)}${numInput('invest', '应税可投资产', st.invest)}${numInput('highDebt', '高息负债', st.highDebt)}${numInput('freedomYears', '目标自由年数', st.freedomYears, '1')}</div></div>
      <div class="adv-wd-sec"><b>② 归零审计（勾出你当前命中的红线）</b><div class="adv-wd-checks">${risksHtml}</div></div>
      <div class="adv-wd-sec"><b>③ 诚实镜子（6 题自测，决定你的卫星仓上限）</b><div class="adv-wd-mirror">${mirrorHtml}</div><div class="sub" id="advWdTierHint" style="margin:6px 0 0">定级：<strong>${esc(c.tier)}</strong> · 卫星仓上限 ${esc(c.sleeveCap)} · 单股上限 ${esc(c.singleCap)}</div></div>
      <div class="adv-wd-actions">
        <button type="button" class="pill" style="padding:7px 14px;background:var(--focus);color:#fff;border-color:var(--focus)" data-wd-export="html">下载一页纸操作手册 + 崩盘信（可打印 HTML）</button>
        <button type="button" class="ghost table-action" style="margin:0" data-wd-export="copy">复制纯文本</button>
      </div>
    </article>`;
  }

  function renderVerdictCard(card, turnIdx) {
    if (!card || !card.headline) return '';
    const riskCls = card.risk_level === 'high' ? 'risk-high' : card.risk_level === 'low' ? 'risk-low' : 'risk-medium';
    const riskLabel = card.risk_level === 'high' ? '高优警惕' : card.risk_level === 'low' ? '风险可控' : '需关注';
    const riskPill = card.risk_level === 'high' ? 'high' : card.risk_level === 'low' ? 'pass' : 'warn';
    const metricsHtml = (card.metrics || []).length
      ? `<div class="adv-card-metrics">${card.metrics.map((m) => `<div class="pro-mini-tile"><span>${esc(m.label)}</span><strong style="font-size:15px">${esc(m.value)}</strong></div>`).join('')}</div>`
      : '';
    const sigHtml = (card.watch_signals?.length || card.falsification?.length)
      ? `<div class="adv-card-signals"><div class="adv-signal-box"><b>观察信号</b><ul>${(card.watch_signals || []).map((s) => `<li>${esc(s)}</li>`).join('')}</ul></div><div class="adv-signal-box"><b>证伪条件</b><ul>${(card.falsification || []).map((s) => `<li>${esc(s)}</li>`).join('')}</ul></div></div>`
      : '';
    const sym = card.symbol || card.draft_plan?.symbol || card.draft_card?.symbol || '';
    const actions = [];
    if (card.draft_plan || sym) actions.push(`<button type="button" class="table-action" data-card-plan="${turnIdx}" style="margin:0">带入决策计划</button>`);
    if (sym) actions.push(`<button type="button" class="ghost table-action" data-adv-sym="${esc(sym)}" style="margin:0">查看 ${esc(sym)}</button>`);
    actions.push(`<button type="button" class="ghost table-action" data-card-stress="1" style="margin:0">压力模拟</button>`);
    return `<article class="adv-card ${riskCls}"><div class="adv-card-top"><div><span class="pill ${riskPill}">${riskLabel}</span><span class="pill">${esc(card.stance || '复核')}</span>${sym ? `<button type="button" class="adv-sym-link" data-adv-sym="${esc(sym)}">${esc(sym)}</button>` : ''}</div><span class="pro-eyebrow" style="margin:0">巴菲特研判</span></div><h3 class="adv-card-headline">${esc(card.headline)}</h3>${metricsHtml}${sigHtml}<div class="adv-card-actions">${actions.join('')}</div></article>`;
  }

  function renderMessages() {
    const box = $('advMessages');
    if (!box) return;
    const chat = activeChat();
    if (!chat || !chat.messages.length) {
      const prompts = [
        '分析蔚来美股',
        '看看美国宏观数据 FRED',
        '测算 NVDA 财报双买凯利',
        '做一次财富日体检（生成操作手册）',
        '今天 A 股复盘一下',
      ];
      box.innerHTML = `<div class="adv-welcome-pure"><div class="adv-avatar-hero" aria-hidden="true">巴</div><h1>我是巴菲特</h1><p>把你的持仓、股票、宏观或期权告诉我。<br>我先算清安全边际与概率，再跟你说真话。</p><div class="adv-prompts-quiet">${prompts.map((q) => `<button type="button" class="adv-prompt-pill" data-starter-q="${esc(q)}">${esc(q)}</button>`).join('')}</div></div>`;
      box.querySelectorAll('[data-starter-q]').forEach((btn) => {
        btn.onclick = () => sendMessage(btn.dataset.starterQ);
      });
      return;
    }

    box.innerHTML = chat.messages.map((msg, idx) => {
      if (msg.role === 'user') {
        return `<div class="adv-turn user"><div class="adv-user-bubble">${esc(msg.content)}</div></div>`;
      }
      const chartHtml = msg.chart ? renderChartCard(msg.chart) : '';
      const macroHtml = msg.macro ? renderMacroCard(msg.macro) : '';
      const kellyHtml = msg.kelly ? renderKellyCard(msg.kelly) : '';
      const wdHtml = msg.wealth_day ? renderWealthDayCard() : '';
      // Avoid stacking a duplicate verdict card when a rich data/chart card is already shown
      const cardHtml = !(msg.chart || msg.macro || msg.kelly || msg.wealth_day) && msg.card ? renderVerdictCard(msg.card, idx) : '';
      const bodyHtml = renderAdvisorMarkdown(msg.content);
      const pendingHint = msg.streaming && !bodyHtml && !chartHtml && !macroHtml && !kellyHtml && !wdHtml ? `<div class="sub">${esc(msg.statusText || '巴菲特正在取数算账…')}</div>` : '';
      const errHtml = msg.error ? `<div class="notice" style="display:block;margin:0">${esc(msg.error)}</div>` : '';
      const isLast = idx === chat.messages.length - 1;
      const resolvedFollowups = Array.isArray(msg.followups) && msg.followups.length
        ? msg.followups
        : (msg.engine !== 'llm' && msg.engine !== 'identity_guard' && Array.isArray(msg.card?.followups) ? msg.card.followups : []);
      const followups = isLast && !msg.streaming && msg.followupsLoading
        ? '<div class="adv-followups" aria-label="生成衍生追问中"><span class="adv-followup-skel"></span><span class="adv-followup-skel"></span><span class="adv-followup-skel"></span></div>'
        : (isLast && !msg.streaming && resolvedFollowups.length
          ? `<div class="adv-followups">${resolvedFollowups.map((q) => `<button type="button" class="adv-followup-btn" data-adv-followup="${esc(q)}">${esc(q)}</button>`).join('')}</div>`
          : '');
      return `<div class="adv-turn assistant"><div class="adv-assistant-wrap"><div class="adv-speaker-row"><span class="adv-person-seal" style="width:22px;height:22px;font-size:11px" aria-hidden="true">巴</span><b>巴菲特</b></div>${chartHtml}${macroHtml}${kellyHtml}${wdHtml}${cardHtml}${bodyHtml ? `<div class="adv-md">${bodyHtml}</div>` : ''}${pendingHint}${errHtml}${followups}</div></div>`;
    }).join('');

    bindMessageActions(box, chat);
    const stream = $('advStream');
    if (stream) stream.scrollTop = stream.scrollHeight;
  }

  function bindMessageActions(box, chat) {
    box.querySelectorAll('[data-zoom-img]').forEach((el) => {
      el.onclick = () => openLightbox(el.dataset.zoomImg, el.dataset.zoomName);
    });
    box.querySelectorAll('[data-adv-sym]').forEach((btn) => {
      btn.onclick = () => {
        const sym = btn.dataset.advSym;
        const drawerBtn = document.querySelector(`[data-open-drawer="${CSS.escape(sym)}"]`);
        if (drawerBtn) drawerBtn.click();
        else { goTab('account'); selectWorkspaceSymbol(sym, { scroll: true }); }
      };
    });
    box.querySelectorAll('[data-adv-followup]').forEach((btn) => {
      btn.onclick = () => sendMessage(btn.dataset.advFollowup);
    });
    box.querySelectorAll('[data-card-stress]').forEach((btn) => {
      btn.onclick = () => { goTab('risk'); $('proStressSimCard')?.scrollIntoView?.({ behavior: 'smooth', block: 'start' }); };
    });
    const wdCard = box.querySelector('#advWealthDayCard');
    if (wdCard) {
      const refreshWDCard = () => {
        const st = loadWD();
        const c = computeWD(st);
        const kpis = wdCard.querySelector('#advWdKpis');
        if (kpis) {
          kpis.innerHTML = `<div class="pro-mini-tile"><span>自由月数</span><strong>${c.freedomMonths.toFixed(1)} 月</strong><small class="sub" style="margin:2px 0 0">现金垫 ${c.runway.toFixed(1)} 月</small></div><div class="pro-mini-tile"><span>真实储蓄率</span><strong>${c.savingsRate.toFixed(1)}%</strong><small class="sub" style="margin:2px 0 0">月结余 ${c.netMonthly.toFixed(1)} ${esc(st.unit)}</small></div><div class="pro-mini-tile"><span>「足够」目标</span><strong>${c.enoughTarget.toFixed(0)} ${esc(st.unit)}</strong><small class="sub" style="margin:2px 0 0">${c.years} 年购买力自由</small></div><div class="pro-mini-tile"><span>50% 压力测试</span><strong class="bad">${c.stress50.toFixed(1)} ${esc(st.unit)}</strong><small class="sub" style="margin:2px 0 0">投资腰斩后剩余</small></div>`;
        }
        const hint = wdCard.querySelector('#advWdTierHint');
        if (hint) hint.innerHTML = `定级：<strong>${esc(c.tier)}</strong> · 卫星仓上限 ${esc(c.sleeveCap)} · 单股上限 ${esc(c.singleCap)}`;
        const pill = wdCard.querySelector('.adv-chart-head .pill');
        if (pill) {
          pill.textContent = `${c.tier} · ${c.score}/12`;
          pill.className = `pill ${c.activeRisks.length ? 'warn' : 'pass'}`;
        }
      };
      wdCard.querySelectorAll('[data-wd-num]').forEach((inp) => {
        inp.oninput = () => {
          const st = loadWD();
          st[inp.dataset.wdNum] = Number(inp.value) || 0;
          saveWD(st);
          refreshWDCard();
        };
      });
      wdCard.querySelectorAll('[data-wd-risk]').forEach((cb) => {
        cb.onchange = () => {
          const st = loadWD();
          st.risks[cb.dataset.wdRisk] = cb.checked;
          saveWD(st);
          refreshWDCard();
        };
      });
      wdCard.querySelectorAll('[data-wd-mirror]').forEach((btn) => {
        btn.onclick = () => {
          const idx = Number(btn.dataset.wdMirror);
          const val = Number(btn.dataset.wdVal);
          const st = loadWD();
          st.mirror[idx] = val;
          saveWD(st);
          wdCard.querySelectorAll(`[data-wd-mirror="${idx}"]`).forEach((b) => b.classList.toggle('active', Number(b.dataset.wdVal) === val));
          refreshWDCard();
        };
      });
      wdCard.querySelectorAll('[data-wd-export]').forEach((btn) => {
        btn.onclick = () => {
          const st = loadWD();
          const c = computeWD(st);
          if (btn.dataset.wdExport === 'html') {
            const blob = new Blob([buildWDManualHtml(st, c)], { type: 'text/html;charset=utf-8' });
            const a = document.createElement('a');
            a.href = URL.createObjectURL(blob);
            a.download = `buffett-wealth-manual-${new Date().toISOString().slice(0, 10)}.html`;
            a.click();
            setTimeout(() => URL.revokeObjectURL(a.href), 2000);
          } else {
            const txt = buildWDManualText(st, c);
            navigator.clipboard?.writeText(txt).then(() => { btn.textContent = '已复制 ✓'; setTimeout(() => { btn.textContent = '复制纯文本'; }, 1600); }).catch(() => {});
          }
        };
      });
    }
    box.querySelectorAll('[data-card-plan]').forEach((btn) => {
      btn.onclick = () => {
        const msg = chat.messages[Number(btn.dataset.cardPlan)];
        const c = msg?.card || {}, dp = c.draft_plan || {};
        const sym = dp.symbol || c.symbol || (D?.normalized?.account?.positions?.[0]?.symbol || '');
        if (!sym) { goTab('decision'); return; }
        goTab('decision');
        prepareHolding(sym);
        if (dp.side) $('decisionSide').value = dp.side;
        if (dp.thesis) $('thesis').value = dp.thesis;
        else if (c.headline) $('thesis').value = c.headline + '\n\n' + stripStreamingFence(msg.content).slice(0, 400);
        if (dp.exit_rule) $('exitText').value = dp.exit_rule;
        else if (c.falsification?.length) $('exitText').value = c.falsification.join('\n');
        if (dp.monitor_metrics) $('decisionMetrics').value = dp.monitor_metrics;
        else if (c.watch_signals?.length) $('decisionMetrics').value = c.watch_signals.join('；');
        if (dp.review_due) $('decisionDue').value = dp.review_due;
        $('verdict').textContent = `已从巴菲特建议载入 ${sym} 决策草稿；三项主观确认尚未勾选，不代表下单授权`;
      };
    });
  }

  /* ---------- Streaming Send Loop ---------- */
  function handleSubmit() {
    const input = $('advInput');
    const text = (input?.value || '').trim();
    if (!text || ADV.streaming) return;
    input.value = '';
    input.style.height = 'auto';
    sendMessage(text);
  }

  async function sendMessage(text) {
    if (!text || ADV.streaming) return;
    let chat = activeChat();
    if (!chat) chat = createNewChat();
    if (!chat.messages.length) chat.title = text.slice(0, 20) + (text.length > 20 ? '…' : '');
    chat.updatedAt = new Date().toISOString();
    chat.messages.push({ role: 'user', content: text });
    const assistantMsg = { role: 'assistant', content: '', card: null, chart: null, macro: null, kelly: null, wealth_day: null, engine: '', statusText: '', followups: [], followupsLoading: false, streaming: true, error: '' };
    chat.messages.push(assistantMsg);
    ADV.streaming = true;
    ADV.abortCtrl = new AbortController();
    $('advSendBtn').textContent = '■';
    renderHistory();
    renderMessages();

    const apiMessages = chat.messages.slice(0, -1).map((m) => ({ role: m.role, content: m.content }));
    try {
      const res = await fetch('/api/advisor/chat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream, application/json' },
        body: JSON.stringify({ messages: apiMessages, perspective: ADV.perspective }),
        signal: ADV.abortCtrl.signal,
      });
      if (!res.ok) {
        const errObj = await res.json().catch(() => ({}));
        throw Error(errObj.error || `请求失败 (${res.status})`);
      }
      const ctype = res.headers.get('content-type') || '';
      if (ctype.includes('text/event-stream') && res.body) {
        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buf = '';
        while (true) {
          const { value, done } = await reader.read();
          if (done) break;
          buf += decoder.decode(value, { stream: true });
          const frames = buf.split('\n\n');
          buf = frames.pop() || '';
          for (const frame of frames) {
            const line = frame.split('\n').find((l) => l.startsWith('data:'));
            if (!line) continue;
            let ev;
            try { ev = JSON.parse(line.slice(5).trim()); } catch (e) { continue; }
            applyStreamEvent(ev, assistantMsg);
          }
          renderMessages();
        }
      } else {
        const data = await res.json();
        if (data.engine) assistantMsg.engine = data.engine;
        if (data.chart) assistantMsg.chart = data.chart;
        if (data.macro) assistantMsg.macro = data.macro;
        if (data.kelly) assistantMsg.kelly = data.kelly;
        if (data.wealth_day) assistantMsg.wealth_day = data.wealth_day;
        if (data.card) assistantMsg.card = data.card;
        assistantMsg.content = data.text || data.content || '';
      }
    } catch (e) {
      if (e.name !== 'AbortError') assistantMsg.error = e.message || '连接中断';
    } finally {
      assistantMsg.streaming = false;
      assistantMsg.statusText = '';
      ADV.streaming = false;
      ADV.abortCtrl = null;
      $('advSendBtn').textContent = '↑';
      saveChats();
      renderMessages();
      const cleanAnswer = stripStreamingFence(assistantMsg.content);
      if (!assistantMsg.error && cleanAnswer && assistantMsg.engine !== 'identity_guard' && location.protocol !== 'file:') {
        fetchContextualFollowups(chat, assistantMsg, text, cleanAnswer);
      }
    }
  }

  async function fetchContextualFollowups(chat, msg, question, answer) {
    msg.followupsLoading = true;
    renderMessages();
    try {
      const res = await fetch('/api/advisor/followups', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          question,
          answer: answer.slice(0, 2400),
          symbol: msg.chart?.symbol || msg.kelly?.symbol || msg.card?.symbol || '',
          chart_title: msg.chart?.title || msg.kelly?.title || msg.macro?.title || '',
        }),
      });
      if (res.ok) {
        const data = await res.json();
        if (Array.isArray(data.followUps) && data.followUps.length) {
          msg.followups = data.followUps.slice(0, 3);
        }
      }
    } catch (e) {
    } finally {
      msg.followupsLoading = false;
      saveChats();
      if (activeChat()?.id === chat.id) renderMessages();
    }
  }

  function applyStreamEvent(ev, msg) {
    if (ev.type === 'meta' && ev.engine) msg.engine = ev.engine;
    else if (ev.type === 'status' && ev.text) msg.statusText = ev.text;
    else if (ev.type === 'chart_card' && ev.chart) msg.chart = ev.chart;
    else if (ev.type === 'macro_card' && ev.macro) msg.macro = ev.macro;
    else if (ev.type === 'kelly_card' && ev.kelly) msg.kelly = ev.kelly;
    else if (ev.type === 'wealth_day_card' && ev.wealth_day) msg.wealth_day = ev.wealth_day;
    else if (ev.type === 'delta') msg.content += ev.text || '';
    else if (ev.type === 'card' && ev.card) msg.card = ev.card;
    else if (ev.type === 'done') {
      if (ev.engine) msg.engine = ev.engine;
      if (ev.text != null) msg.content = ev.text;
      if (ev.card) msg.card = ev.card;
      if (ev.chart) msg.chart = ev.chart;
      if (ev.macro) msg.macro = ev.macro;
      if (ev.kelly) msg.kelly = ev.kelly;
      if (ev.wealth_day) msg.wealth_day = ev.wealth_day;
    } else if (ev.type === 'error') msg.error = ev.error || '发生错误';
  }

  async function loadAdvisorStatus() {
    if (location.protocol === 'file:') return;
    try {
      const s = await api('/api/advisor/status');
      ADV.status = s;
      if ($('advEngineNote')) $('advEngineNote').textContent = s.engine_label || '巴菲特 · AI 只读分析';
    } catch (e) {}
  }

  installAdvisorShell();
  ADV.chats = loadChats();
  ADV.activeId = ADV.chats[0]?.id || null;
  renderHistory();

  const params = new URLSearchParams(location.search || '');
  setMode(params.get('view') === 'cockpit' ? 'cockpit' : 'advisor');

  const prevRender = render;
  render = function (d) {
    prevRender(d);
    renderPulse();
    if (ADV.mode === 'advisor' && (!activeChat() || !activeChat().messages.length)) renderMessages();
  };

  loadAdvisorStatus();
  if (D) { renderPulse(); renderMessages(); }
})();
