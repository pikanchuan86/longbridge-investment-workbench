/* Jianlian-inspired Chat-First Investment Advisor Agent UI.
   Defaults to Chat-First mode on '/' (or '?view=cockpit' for full 8-tab cockpit),
   streams SSE tokens from /api/advisor/chat, renders structured Verdict Cards,
   clickable follow-ups, multi-session history, perspective frameworks, and
   1-click bi-directional handoff into the Decision Cockpit & Symbol Drawer. */
(function () {
  if (typeof document === 'undefined' || !document.body) return;

  const STORAGE_KEY = 'workbench.advisor.chats.v1';
  const PERSPECTIVES_FALLBACK = [
    { id: 'pragmatic', name: '务实投顾', tag: '默认', brief: '先结论再量化证据，敢说真话' },
    { id: 'munger', name: '芒格视角', tag: '逆向', brief: '逆向排查大亏路径、能力圈与情绪纪律' },
    { id: 'taleb', name: '塔勒布视角', tag: '尾部', brief: '死盯隐含杠杆、空头期权负凸性与存活底线' },
    { id: 'buffett', name: '安全边际', tag: '价值', brief: '商业模式持久性、现金流与估值安全边际' },
    { id: 'dalio', name: '达利欧视角', tag: '全天候', brief: '风险簇相关性重叠、利率周期与分散韧性' },
  ];

  const ADV = {
    mode: 'advisor',
    perspective: 'pragmatic',
    perspectives: PERSPECTIVES_FALLBACK,
    status: { engine: 'deterministic', engine_label: '确定性投顾引擎 · 零外发', connected: false },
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
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(ADV.chats.slice(0, 40)));
    } catch (e) {}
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

  function openAdvisorWithPrompt(promptText, perspective) {
    if (perspective) {
      ADV.perspective = perspective;
      renderPerspectives();
    }
    setMode('advisor');
    if (!activeChat() || activeChat().messages.length > 0) createNewChat();
    sendMessage(promptText);
  }
  window.openAdvisorWithPrompt = openAdvisorWithPrompt;

  // Hook goTab so switching to any cockpit tab smoothly leaves Chat-First mode
  const prevGoTab = goTab;
  goTab = function (name) {
    if (ADV.mode === 'advisor') setMode('cockpit');
    prevGoTab(name);
  };

  /* ---------- Safe Markdown + Symbol Linking ---------- */
  function stripStreamingFence(raw) {
    // Hide in-progress ```advisor ... ``` block while streaming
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
    for (const line of lines) {
      const t = line.trim();
      if (!t) { closeList(); continue; }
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

  /* ---------- UI Mount ---------- */
  function installAdvisorShell() {
    // 1. Add mode switch in sticky header
    const actions = document.querySelector('.bar > div:last-child');
    if (actions && !$('advModeSwitch')) {
      actions.insertAdjacentHTML(
        'afterbegin',
        `<div class="adv-mode-switch" id="advModeSwitch" role="tablist" aria-label="工作模式切换"><button type="button" class="active" id="advModeAdvisor">投顾顾问</button><button type="button" id="advModeCockpit">专业驾驶舱</button></div>`
      );
      $('advModeAdvisor').onclick = () => setMode('advisor');
      $('advModeCockpit').onclick = () => setMode('cockpit');
    }

    // 2. Mount Chat-First Shell right before <main>
    const mainEl = document.querySelector('main');
    if (mainEl && !$('advShell')) {
      mainEl.insertAdjacentHTML(
        'beforebegin',
        `<div class="adv-side-backdrop" id="advSideBackdrop"></div>
        <section class="adv-shell" id="advShell" aria-label="投资顾问工作台">
          <aside class="adv-sidebar" id="advSidebar">
            <button type="button" class="adv-new-btn" id="advNewChat">＋ 开启新咨询</button>
            <div class="adv-pulse" id="advPulse">
              <div class="adv-pulse-head"><span class="pro-eyebrow" style="margin:0">LIVE PORTFOLIO</span><button type="button" class="ghost table-action" id="advOpenCockpitSide" style="margin:0">驾驶舱 →</button></div>
              <div class="adv-pulse-grid" id="advPulseGrid"><div class="sub">读取组合中…</div></div>
            </div>
            <div class="adv-history-head">咨询记录</div>
            <div class="adv-history" id="advHistory"></div>
          </aside>
          <div class="adv-stage">
            <div class="adv-stage-bar">
              <div class="adv-stage-left">
                <button type="button" class="ghost table-action adv-mobile-menu" id="advMobileMenu" style="margin:0">☰ 历史</button>
                <div class="adv-persp-bar" id="advPerspBar" role="group" aria-label="分析视角框架"></div>
              </div>
              <span class="adv-engine-pill" id="advEnginePill"><span class="adv-engine-dot det"></span><span>投顾引擎就绪</span></span>
            </div>
            <div class="adv-stream" id="advStream">
              <div class="adv-stream-inner" id="advMessages"></div>
            </div>
            <div class="adv-composer-dock">
              <div class="adv-composer-inner">
                <div class="adv-quick-bar" id="advQuickBar">
                  <button type="button" class="adv-quick-chip" data-quick-prompt="给我一份今天 A 股复盘长图">A 股复盘出图</button>
                  <button type="button" class="adv-quick-chip" data-quick-prompt="分析英伟达 NVDA.US 并出图">研判英伟达</button>
                  <button type="button" class="adv-quick-chip" data-quick-prompt="看看比特币 BTC 走势并出图">研判比特币</button>
                  <button type="button" class="adv-quick-chip" data-quick-prompt="帮我体检一下当前组合最大的 3 个风险雷">组合体检</button>
                  <button type="button" class="adv-quick-chip" data-quick-prompt="如果美股大跌 25%，我的净资产和主要持仓会怎样？">压力测试 -25%</button>
                </div>
                <div class="adv-composer-box">
                  <textarea id="advInput" rows="1" placeholder="问陶朱：体检组合风险、测算大跌 25% 回撤、复核持仓理由或起草决策计划…"></textarea>
                  <button type="button" class="adv-send-btn" id="advSendBtn">发送</button>
                </div>
                <div class="adv-composer-foot">
                  <span>陶朱 AI 投顾（严格只读）· 旱则资舟，水则资车 · 绝不下单、绝不编造缺失报价</span>
                  <span>Enter 发送 · Shift+Enter 换行</span>
                </div>
              </div>
            </div>
          </div>
        </section>`
      );

      $('advNewChat').onclick = () => { createNewChat(); closeMobileSidebar(); };
      $('advOpenCockpitSide').onclick = () => { closeMobileSidebar(); setMode('cockpit'); };
      $('advMobileMenu').onclick = () => { $('advSidebar').classList.toggle('open'); $('advSideBackdrop').classList.toggle('open'); };
      $('advSideBackdrop').onclick = closeMobileSidebar;

      const input = $('advInput');
      input.addEventListener('input', () => {
        input.style.height = 'auto';
        input.style.height = Math.min(150, input.scrollHeight) + 'px';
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
      $('advQuickBar')?.querySelectorAll('[data-quick-prompt]').forEach((btn) => {
        btn.onclick = () => sendMessage(btn.dataset.quickPrompt);
      });
    }
    if (!$('advLightbox')) {
      document.body.insertAdjacentHTML(
        'beforeend',
        `<div class="adv-lightbox" id="advLightbox" role="dialog" aria-modal="true" aria-label="高清研判长图"><img id="advLightboxImg" alt="研判长图"><div class="toolbar"><a id="advLightboxDownload" download class="pill" style="padding:8px 14px;background:var(--focus);color:#fff;border-color:var(--focus)">下载高清长图 PNG</a><button type="button" class="ghost" id="advLightboxClose">关闭 Esc</button></div></div>`
      );
      const closeLb = () => $('advLightbox')?.classList.remove('open');
      $('advLightboxClose').onclick = closeLb;
      $('advLightbox').onclick = (e) => { if (e.target === $('advLightbox')) closeLb(); };
      document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeLb(); });
    }
  }

  function openLightbox(url, filename) {
    if (!url || !$('advLightbox')) return;
    $('advLightboxImg').src = url;
    $('advLightboxDownload').href = url;
    $('advLightboxDownload').setAttribute('download', filename || 'taozhu-card.png');
    $('advLightbox').classList.add('open');
  }

  function closeMobileSidebar() {
    $('advSidebar')?.classList.remove('open');
    $('advSideBackdrop')?.classList.remove('open');
  }

  function createNewChat() {
    const chat = { id: uid(), title: '向陶朱咨询', updatedAt: new Date().toISOString(), perspective: ADV.perspective, messages: [] };
    ADV.chats.unshift(chat);
    ADV.activeId = chat.id;
    saveChats();
    renderHistory();
    renderMessages();
    $('advInput')?.focus();
    return chat;
  }

  function renderPerspectives() {
    const bar = $('advPerspBar');
    if (!bar) return;
    bar.innerHTML = ADV.perspectives.map((p) => `<button type="button" class="adv-persp-btn ${p.id === ADV.perspective ? 'active' : ''}" data-persp="${esc(p.id)}" title="${esc(p.brief)}">${esc(p.name)}</button>`).join('');
    bar.querySelectorAll('[data-persp]').forEach((btn) => {
      btn.onclick = () => {
        ADV.perspective = btn.dataset.persp;
        const c = activeChat();
        if (c) { c.perspective = ADV.perspective; saveChats(); }
        renderPerspectives();
      };
    });
  }

  function renderEngineStatus() {
    const pill = $('advEnginePill');
    if (!pill) return;
    const isLlm = ADV.status?.engine === 'llm';
    pill.innerHTML = `<span class="adv-engine-dot ${isLlm ? '' : 'det'}"></span><span>${esc(ADV.status?.engine_label || '确定性投顾引擎 · 零外发')}</span>`;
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
      box.innerHTML = '<div class="sub" style="padding:6px 4px">暂无历史记录，发一句问题即可开始。</div>';
      return;
    }
    box.innerHTML = ADV.chats.map((c) => `<div class="adv-chat-item ${c.id === ADV.activeId ? 'active' : ''}" data-chat-id="${esc(c.id)}" role="button" tabindex="0"><span class="adv-chat-title">${esc(c.title || '投资咨询')}</span><button type="button" class="adv-chat-del" data-del-chat="${esc(c.id)}" aria-label="删除会话">×</button></div>`).join('');
    box.querySelectorAll('[data-chat-id]').forEach((el) => {
      el.onclick = (e) => {
        if (e.target.closest('[data-del-chat]')) return;
        ADV.activeId = el.dataset.chatId;
        const c = activeChat();
        if (c?.perspective) { ADV.perspective = c.perspective; renderPerspectives(); }
        renderHistory();
        renderMessages();
        closeMobileSidebar();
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

  function buildDynamicStarters() {
    const positions = D?.normalized?.account?.positions || [];
    const top = [...positions].sort((a, b) => Number(b.weight_pct || 0) - Number(a.weight_pct || 0))[0];
    const topSym = top?.symbol || 'AAPL.US';
    const highCount = (D?.risk?.warnings || []).filter((w) => w.level === 'high').length;
    return [
      { title: 'A 股今日复盘出图', desc: '全市场宽度、涨停炸板梯队、上证四层动能与 5 日三剧本高清长图', prompt: '给我一份今天 A 股复盘长图' },
      { title: '个股研判出图：NVDA.US', desc: '美港A股通用：四层均线、历史同形态 90% 置信区间、三剧本与关键位', prompt: '分析英伟达 NVDA.US 并出图' },
      { title: '加密货币研判出图：BTC', desc: 'BTC/ETH/SOL 四层动能、历史同形态三剧本、波动率分位与止损参考', prompt: '看看比特币 BTC 走势并出图' },
      { title: '组合深度体检 · 找最大的雷', desc: highCount ? `当前有 ${highCount} 项高优风控提醒，拆解优先级与应对` : '汇总集中度、风险簇、现金缓冲与市场环境', prompt: '帮我体检一下当前组合最大的 3 个风险雷，给出优先排查顺序。' },
      { title: '压力演练：若美股暴跌 25%', desc: '按日期对齐 Beta 与空头 Put 测算净资产回撤与安全垫', prompt: '如果美股大跌 25%，我的净资产、隐含杠杆和主要持仓分别会怎样？' },
      { title: `持仓单标的复核：${topSym}`, desc: '结合仓位权重、风险指标、理由卡与证伪条件给诚实判断', prompt: `帮我深度复核 ${topSym} 的当前仓位、风险与理由卡，并起草一份观察复核计划。` },
    ];
  }

  function renderChartCard(chart) {
    if (!chart || !chart.card_data) return '';
    const cd = chart.card_data;
    const pngBlock = chart.image_url
      ? `<img class="adv-png-thumb" src="${esc(chart.image_url)}" alt="${esc(chart.title || '研判长图')}" data-zoom-img="${esc(chart.image_url)}" data-zoom-name="${esc(chart.image_name || 'taozhu-card.png')}"><div class="adv-png-preview"><span class="sub" style="margin:0">高清长图已生成（${esc(chart.seconds?.data ?? '—')}s 取数 · ${esc(chart.seconds?.render ?? '—')}s 出图）</span><div class="toolbar" style="margin:0"><button type="button" class="ghost table-action" style="margin:0" data-zoom-img="${esc(chart.image_url)}" data-zoom-name="${esc(chart.image_name || 'taozhu-card.png')}">全屏查看长图</button><a class="pill" style="padding:5px 11px;background:var(--focus);color:#fff;border-color:var(--focus)" href="${esc(chart.image_url)}" download="${esc(chart.image_name || 'taozhu-card.png')}">下载高清 PNG</a></div></div>`
      : '';

    if (cd.kind === 'a_share') {
      const br = cd.breadth || {}, lim = cd.limits || {}, to = cd.turnover || {}, sc = cd.scenarios;
      const idxHtml = (cd.indices || []).map((x) => `<div class="pro-mini-tile"><span>${esc(x.name)}</span><strong>${n(x.close, 2)} <small class="${Number(x.chg_pct) >= 0 ? 'bad' : 'good'}">${sign(x.chg_pct)}%</small></strong><span class="sub" style="margin:2px 0 0">${esc((x.layers || []).join('/'))}</span></div>`).join('');
      const scenHtml = sc ? `<div class="adv-scen-grid"><div class="adv-scen-tile up"><span class="sub" style="margin:0">强势 · 站上 ${n(sc.up_target, 2)}</span><div class="adv-scen-prob bad">${n(sc.up, 0)}%</div></div><div class="adv-scen-tile base"><span class="sub" style="margin:0">区间反复</span><div class="adv-scen-prob">${n(sc.base, 0)}%</div></div><div class="adv-scen-tile down"><span class="sub" style="margin:0">弱势 · 跌破 ${n(sc.down_target, 2)}</span><div class="adv-scen-prob good">${n(sc.down, 0)}%</div></div></div>` : '';
      return `<article class="adv-chart-card"><div class="adv-chart-head"><div class="adv-chart-title-wrap"><span class="adv-seal">复</span><div><h3 class="adv-chart-title">${esc(cd.date || '')} A 股盘后复盘</h3><div class="sub" style="margin:2px 0 0">${esc(cd.tag || '')} · 概率语言 · 非投资建议</div></div></div><div class="pro-sim-kpis" style="margin:0;grid-template-columns:repeat(3,auto)"><div class="pro-mini-tile"><span>涨 / 跌家数</span><strong>${br.up ?? '—'} / ${br.down ?? '—'}</strong></div><div class="pro-mini-tile"><span>涨停 / 炸板</span><strong>${lim.zt ?? '—'} / ${lim.zb ?? '—'}</strong></div><div class="pro-mini-tile"><span>两市成交</span><strong>${to.amount_trillion ?? '—'} 万亿</strong></div></div></div><div class="adv-card-metrics">${idxHtml}</div>${scenHtml}${pngBlock}</article>`;
    }

    const p = cd.price || {}, vol = cd.vol || {}, sc = cd.scenarios;
    const layersHtml = (cd.layers || []).map((l) => `<div class="adv-layer-tile ${esc(l.tone || '')}"><span>${esc(l.name)}</span><strong>${esc(l.dir)}</strong><small>${esc(l.pos || '')}</small></div>`).join('');
    const scenHtml = sc ? `<div class="adv-scen-grid"><div class="adv-scen-tile up"><span class="sub" style="margin:0">强势 · 收盘站上 ${n(sc.up_target, 2)}</span><div class="adv-scen-prob bad">${n(sc.up, 0)}%</div><span class="sub" style="margin:0">${sc.up_ci ? `90% 区间 ${sc.up_ci[0]}–${sc.up_ci[1]}% · ` : ''}基准 ${sc.base_rate?.up ?? '—'}%</span></div><div class="adv-scen-tile base"><span class="sub" style="margin:0">基准 · ${n(sc.down_target, 2)} ~ ${n(sc.up_target, 2)}</span><div class="adv-scen-prob">${n(sc.base, 0)}%</div><span class="sub" style="margin:0">样本 n=${sc.n ?? '—'}（${esc(sc.level || 'L1')}${sc.regimes ? ` · ${sc.regimes} 段` : ''}）</span></div><div class="adv-scen-tile down"><span class="sub" style="margin:0">弱势 · 收盘跌破 ${n(sc.down_target, 2)}</span><div class="adv-scen-prob good">${n(sc.down, 0)}%</div><span class="sub" style="margin:0">${sc.down_ci ? `90% 区间 ${sc.down_ci[0]}–${sc.down_ci[1]}% · ` : ''}基准 ${sc.base_rate?.down ?? '—'}%</span></div></div>` : '';
    const lvBox = (title, rows) => `<div class="adv-level-box"><b>${title}</b>${(rows || []).map((r) => `<div class="adv-level-row"><span>${n(r.price, 2)} <small style="color:var(--muted)">${esc(r.label || '')}</small></span><span>${sign(r.dist_pct)}%</span></div>`).join('') || '<span class="sub">—</span>'}</div>`;
    return `<article class="adv-chart-card"><div class="adv-chart-head"><div class="adv-chart-title-wrap"><span class="adv-seal">研</span><div><h3 class="adv-chart-title">${esc(cd.name || cd.symbol)} <span style="font-family:var(--font-mono);font-size:15px;color:var(--muted)">${esc(cd.symbol || '')}</span></h3><div class="sub" style="margin:2px 0 0">${esc(cd.exchange || '')} · ${esc(cd.quote_time || cd.date || '')} · 概率语言 · 非投资建议</div></div></div><div class="adv-chart-price"><strong>${n(p.last, 2)}</strong> <span class="${Number(p.chg_pct) >= 0 ? 'bad' : 'good'}" style="font-weight:700">${sign(p.chg_pct)}%</span><div class="sub" style="margin:2px 0 0">距年内高点 ${pct(p.ytd_drawdown)} · 波动率 ${pct(vol.ann20)} (${esc(vol.tag || '—')})</div></div></div><div class="adv-layers-grid">${layersHtml}</div>${scenHtml}<div class="adv-levels-grid">${lvBox('压力位（由近到远）', cd.levels_up)}${lvBox('支撑位（由近到远）', cd.levels_down)}${lvBox('止损参考', cd.stops)}</div>${pngBlock}</article>`;
  }

  function renderVerdictCard(card, turnIdx) {
    if (!card || !card.headline) return '';
    const riskCls = card.risk_level === 'high' ? 'risk-high' : card.risk_level === 'low' ? 'risk-low' : 'risk-medium';
    const riskLabel = card.risk_level === 'high' ? '高优警惕' : card.risk_level === 'low' ? '风险可控' : '需重点关注';
    const riskPill = card.risk_level === 'high' ? 'high' : card.risk_level === 'low' ? 'pass' : 'warn';
    const metricsHtml = (card.metrics || []).length
      ? `<div class="adv-card-metrics">${card.metrics.map((m) => `<div class="pro-mini-tile"><span>${esc(m.label)}</span><strong style="font-size:15px">${esc(m.value)}</strong></div>`).join('')}</div>`
      : '';
    const sigHtml = (card.watch_signals?.length || card.falsification?.length)
      ? `<div class="adv-card-signals"><div class="adv-signal-box"><b>可观察信号</b><ul>${(card.watch_signals || ['持续跟踪基本面与仓位占比']).map((s) => `<li>${esc(s)}</li>`).join('')}</ul></div><div class="adv-signal-box"><b>证伪 / 认错条件</b><ul>${(card.falsification || ['核心逻辑失效或单笔风险超限']).map((s) => `<li>${esc(s)}</li>`).join('')}</ul></div></div>`
      : '';
    const sym = card.symbol || card.draft_plan?.symbol || card.draft_card?.symbol || '';
    const actions = [];
    if (card.draft_plan || sym) actions.push(`<button type="button" class="table-action" data-card-plan="${turnIdx}" style="margin:0">一键带入决策计划</button>`);
    if (card.draft_card) actions.push(`<button type="button" class="ghost table-action" data-card-thesis="${turnIdx}" style="margin:0">载入投资理由卡</button>`);
    if (sym) actions.push(`<button type="button" class="ghost table-action" data-adv-sym="${esc(sym)}" style="margin:0">深度透视 ${esc(sym)}</button>`);
    actions.push(`<button type="button" class="ghost table-action" data-card-stress="1" style="margin:0">打开压力模拟器</button>`);
    actions.push(`<button type="button" class="ghost table-action" data-card-copy="${turnIdx}" style="margin:0">复制研判</button>`);
    return `<article class="adv-card ${riskCls}"><div class="adv-card-top"><div><span class="pill ${riskPill}">${riskLabel}</span><span class="pill">${esc(card.stance || '重点复核')}</span>${sym ? `<button type="button" class="adv-sym-link" data-adv-sym="${esc(sym)}">${esc(sym)}</button>` : ''}</div><span class="pro-eyebrow" style="margin:0">陶朱研判</span></div><h3 class="adv-card-headline">${esc(card.headline)}</h3>${metricsHtml}${sigHtml}<div class="adv-card-actions">${actions.join('')}</div></article>`;
  }

  function renderMessages() {
    const box = $('advMessages');
    if (!box) return;
    const chat = activeChat();
    if (!chat || !chat.messages.length) {
      const a = D?.normalized?.account || {}, r = D?.risk || {}, m = D?.market_score || {};
      const starters = buildDynamicStarters();
      box.innerHTML = `<div class="adv-welcome"><div class="adv-welcome-badge">陶朱 · 旱则资舟，水则资车</div><h1>今天先核对哪笔风险，还是拆解哪只持仓？</h1><p>已直连你的确定性组合与风控引擎（当前 <b>${(a.positions || []).length}</b> 项持仓 · 净资产 <b>${n(a.net_assets, 0)} ${esc(a.base_currency || 'USD')}</b> · 现金占比 <b>${pct(r.cash_pct)}</b> · 市场分 <b>${m.score ?? '—'}</b>）。严格只读，绝不下单、绝不编造数字。</p><div class="adv-starters">${starters.map((s, i) => `<button type="button" class="adv-starter" data-starter-idx="${i}"><b>${esc(s.title)}</b><span>${esc(s.desc)}</span></button>`).join('')}</div></div>`;
      box.querySelectorAll('[data-starter-idx]').forEach((btn) => {
        btn.onclick = () => {
          const st = starters[Number(btn.dataset.starterIdx)];
          if (st.perspective) { ADV.perspective = st.perspective; renderPerspectives(); }
          sendMessage(st.prompt);
        };
      });
      return;
    }

    box.innerHTML = chat.messages.map((msg, idx) => {
      if (msg.role === 'user') {
        return `<div class="adv-turn user"><div class="adv-user-bubble">${esc(msg.content)}</div></div>`;
      }
      const toolsHtml = (msg.tools || []).length
        ? `<div class="adv-tools-trail">${msg.tools.map((t) => `<span class="adv-tool-pill">✓ ${esc(t.summary || t.name)}</span>`).join('')}</div>`
        : '';
      const cardHtml = msg.card ? renderVerdictCard(msg.card, idx) : '';
      const chartHtml = msg.chart ? renderChartCard(msg.chart) : '';
      const bodyHtml = renderAdvisorMarkdown(msg.content);
      const pendingHint = msg.streaming && !bodyHtml && !chartHtml ? '<div class="sub">正在结合确定性引擎取数推演并整理研判卡…</div>' : '';
      const errHtml = msg.error ? `<div class="notice" style="display:block;margin:0">${esc(msg.error)}</div>` : '';
      const isLast = idx === chat.messages.length - 1;
      const followups = isLast && !msg.streaming && (msg.card?.followups || []).length
        ? `<div class="adv-followups">${msg.card.followups.map((q) => `<button type="button" class="adv-followup-btn" data-adv-followup="${esc(q)}">${esc(q)} →</button>`).join('')}</div>`
        : '';
      return `<div class="adv-turn assistant"><div class="adv-assistant-wrap">${toolsHtml}${chartHtml}${cardHtml}${bodyHtml ? `<div class="adv-md">${bodyHtml}</div>` : ''}${pendingHint}${errHtml}${followups}</div></div>`;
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
        // Open Slide-Over Symbol Drawer right over the chat!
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
        $('verdict').textContent = `已从投顾建议载入 ${sym} 决策草稿；三项主观确认尚未勾选，不代表下单授权`;
      };
    });
    box.querySelectorAll('[data-card-thesis]').forEach((btn) => {
      btn.onclick = () => {
        const msg = chat.messages[Number(btn.dataset.cardThesis)];
        const dc = msg?.card?.draft_card;
        if (!dc?.symbol) return;
        goTab('research');
        selectCard(dc.symbol);
        if (dc.thesis) $('cardThesis').value = dc.thesis;
        if (dc.falsification) $('cardFalsification').value = dc.falsification;
        if (dc.metrics) $('cardMetrics').value = dc.metrics;
        if (dc.action) $('cardAction').value = dc.action;
        if (dc.next_review) $('cardDue').value = dc.next_review;
        $('cardStatus').textContent = '已载入投顾草稿，请核对后点击「保存理由卡」';
      };
    });
    box.querySelectorAll('[data-card-copy]').forEach((btn) => {
      btn.onclick = async () => {
        const msg = chat.messages[Number(btn.dataset.cardCopy)];
        const txt = `${msg?.card?.headline || ''}\n\n${stripStreamingFence(msg?.content || '')}`.trim();
        try { await navigator.clipboard.writeText(txt); btn.textContent = '已复制'; setTimeout(() => (btn.textContent = '复制研判'), 1200); } catch (e) {}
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
    if (!chat.messages.length) chat.title = text.slice(0, 22) + (text.length > 22 ? '…' : '');
    chat.updatedAt = new Date().toISOString();
    chat.messages.push({ role: 'user', content: text });
    const assistantMsg = { role: 'assistant', content: '', card: null, chart: null, tools: [], streaming: true, error: '' };
    chat.messages.push(assistantMsg);
    ADV.streaming = true;
    ADV.abortCtrl = new AbortController();
    $('advSendBtn').textContent = '■ 停止';
    renderHistory();
    renderMessages();

    const apiMessages = chat.messages.slice(0, -1).map((m) => ({ role: m.role, content: m.content }));
    try {
      const res = await fetch('/api/advisor/chat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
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
        if (data.tools) assistantMsg.tools = data.tools;
        if (data.chart) assistantMsg.chart = data.chart;
        if (data.card) assistantMsg.card = data.card;
        assistantMsg.content = data.text || data.content || '';
      }
    } catch (e) {
      if (e.name !== 'AbortError') assistantMsg.error = e.message || '投顾连接失败';
    } finally {
      assistantMsg.streaming = false;
      ADV.streaming = false;
      ADV.abortCtrl = null;
      $('advSendBtn').textContent = '发送';
      saveChats();
      renderMessages();
    }
  }

  function applyStreamEvent(ev, msg) {
    if (ev.type === 'tool') msg.tools.push({ name: ev.name, summary: ev.summary });
    else if (ev.type === 'chart_card' && ev.chart) msg.chart = ev.chart;
    else if (ev.type === 'delta') msg.content += ev.text || '';
    else if (ev.type === 'card' && ev.card) msg.card = ev.card;
    else if (ev.type === 'done') {
      if (ev.text != null) msg.content = ev.text;
      if (ev.card) msg.card = ev.card;
      if (ev.chart) msg.chart = ev.chart;
    } else if (ev.type === 'error') msg.error = ev.error || '发生错误';
  }

  async function loadAdvisorStatus() {
    if (location.protocol === 'file:') return;
    try {
      const s = await api('/api/advisor/status');
      ADV.status = s;
      if (Array.isArray(s.perspectives) && s.perspectives.length) ADV.perspectives = s.perspectives;
      renderPerspectives();
      renderEngineStatus();
    } catch (e) {
      renderEngineStatus();
    }
  }

  /* ---------- Bootstrap & Lifecycle Hooks ---------- */
  installAdvisorShell();
  ADV.chats = loadChats();
  ADV.activeId = ADV.chats[0]?.id || null;
  renderPerspectives();
  renderEngineStatus();
  renderHistory();

  // Default to Chat-First Advisor unless '?view=cockpit' is requested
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
