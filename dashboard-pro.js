/* Institutional Decision Cockpit layer: theme, briefing, allocation, drawer, Cmd+K,
   interactive NAV/drawdown crosshair, live stress simulator, and option payoff lab. */
(function () {
  if (typeof document === 'undefined' || !document.body) return;

  const PALETTE_COLORS = ['#194d42', '#2f7a68', '#b07d2b', '#336699', '#6d597a', '#b55644', '#4f7d57', '#7f7264'];
  const TAB_META = [
    ['account', '账户总览', '净资产、券商对账、持仓与净值曲线'],
    ['risk', '风险与压力测试', 'HHI、Beta、风险簇与实时压力模拟器'],
    ['market', '市场环境评分', '四层透明评分与历史代理回放'],
    ['stocks', '个股机会雷达', '大单买入异动与资金流复核'],
    ['options', '期权策略与盈亏图', '策略筛选与到期盈亏曲线实验室'],
    ['decision', '决策与复盘纪律', '三门禁决策计划与事后纪律复盘'],
    ['quality', '数据质量与来源', '对账检查、同步状态与每日本地备份'],
    ['research', '研究库与理由卡', '研报底稿生成、检索与投资理由卡'],
  ];

  const PRO = {
    theme: 'light',
    allocMode: 'symbol',
    navMode: 'nav',
    posFilter: 'all',
    posSort: 'default',
    posQuery: '',
    stressShock: 20,
    stressUseBeta: true,
    stressIncludeShortPut: true,
    drawerSymbol: null,
    paletteOpen: false,
    paletteIndex: 0,
    paletteItems: [],
    payoff: {
      strategy: 'long_call',
      symbol: 'AAPL.US',
      spot: 200,
      strike: 210,
      premium: 8.5,
      contracts: 1,
      dte: 90,
      iv: 32,
    },
    payoffTouched: false,
    lastNavSeries: [],
  };

  function getTheme() {
    try { return localStorage.getItem('workbench.theme') === 'dark' ? 'dark' : 'light'; } catch (e) { return 'light'; }
  }
  function applyTheme(theme) {
    PRO.theme = theme === 'dark' ? 'dark' : 'light';
    document.documentElement.classList.add('pro-no-transition');
    document.documentElement.dataset.theme = PRO.theme;
    void document.documentElement.offsetHeight;
    requestAnimationFrame(() => document.documentElement.classList.remove('pro-no-transition'));
    try { localStorage.setItem('workbench.theme', PRO.theme); } catch (e) {}
    const btn = $('proThemeToggle');
    if (btn) btn.innerHTML = PRO.theme === 'dark' ? '☀ 浅色' : '☾ 深色';
    if (D) {
      renderNavPro(D);
      renderPayoffLab();
    }
  }

  /* ---------- Header & Global Chrome ---------- */
  function installChrome() {
    document.title = 'Longbridge × Codex · 投资决策驾驶舱';
    const brand = document.querySelector('.brand');
    const stamp = $('stamp');
    if (brand && stamp && !brand.querySelector('.brand-mark')) {
      brand.innerHTML = `<span class="brand-mark" aria-hidden="true">LC</span><span class="brand-copy"><span class="brand-title-row"><span>Longbridge × Codex</span><span class="brand-badge">Read-Only</span></span></span>`;
      brand.querySelector('.brand-copy').appendChild(stamp);
    }

    const actions = document.querySelector('.bar > div:last-child');
    if (actions && !$('proCmdTrigger')) {
      actions.insertAdjacentHTML(
        'afterbegin',
        `<button type="button" class="pro-cmd-btn" id="proCmdTrigger" aria-label="打开快捷命令面板"><span>搜索标的 / 功能</span><span class="kbd">⌘K</span></button><button type="button" class="pro-icon-btn" id="proThemeToggle" aria-label="切换深浅主题">☾ 深色</button>`
      );
      $('proCmdTrigger').onclick = openPalette;
      $('proThemeToggle').onclick = () => applyTheme(PRO.theme === 'dark' ? 'light' : 'dark');
    }

    // Inject Morning Briefing + Allocation Strip on Account tab
    const accountGrid = $('account')?.querySelector('.grid');
    if (accountGrid && !$('proBriefingCard')) {
      accountGrid.insertAdjacentHTML(
        'afterbegin',
        `<article class="card wide pro-briefing" id="proBriefingCard"><div><div class="pro-briefing-head"><span class="pro-eyebrow">DAILY DECISION COCKPIT</span></div><h2 class="pro-briefing-title" id="proBriefTitle">正在汇总今日投资简报…</h2><div class="sub" id="proBriefSub">聚合账户风险、临期期权、研究复核与数据质量。</div><div class="pro-briefing-meta" id="proBriefMeta"></div></div><div class="pro-briefing-list" id="proBriefList"></div></article>`
      );
    }

    const positionsCard = $('positions')?.closest('.card');
    if (positionsCard && !$('proAllocationCard')) {
      positionsCard.insertAdjacentHTML(
        'beforebegin',
        `<article class="card wide" id="proAllocationCard"><div class="pro-alloc-header"><div><h3 style="margin:0">组合敞口分布图谱</h3><div class="sub" id="proAllocSub" style="margin-top:2px">点击色块或标签可直达单标的深度抽屉或筛选持仓</div></div><div class="pro-segmented" id="proAllocModes" role="group" aria-label="分布维度"><button type="button" class="active" data-alloc="symbol">按标的</button><button type="button" data-alloc="broker">按券商</button><button type="button" data-alloc="cluster">按风险簇</button><button type="button" data-alloc="asset">按资产</button></div></div><div class="pro-alloc-bar" id="proAllocBar"></div><div class="pro-alloc-legend" id="proAllocLegend"></div></article>`
      );
      $('proAllocModes').querySelectorAll('button').forEach((btn) => {
        btn.onclick = () => {
          PRO.allocMode = btn.dataset.alloc;
          $('proAllocModes').querySelectorAll('button').forEach((b) => b.classList.toggle('active', b === btn));
          if (D) renderAllocation(D);
        };
      });
    }

    // Smart Positions Toolbar
    if (positionsCard && !$('proPosToolbar')) {
      const scrollEl = positionsCard.querySelector('.scroll');
      scrollEl.insertAdjacentHTML(
        'beforebegin',
        `<div class="pro-table-toolbar" id="proPosToolbar"><div class="pro-table-controls"><input type="search" id="proPosSearch" class="pro-search-input" placeholder="筛选代码 / 券商…" aria-label="筛选持仓"><div class="pro-filter-pills" id="proPosFilters"><button type="button" class="active" data-pf="all">全部</button><button type="button" data-pf="gain">盈利</button><button type="button" data-pf="loss">亏损</button><button type="button" data-pf="option">期权</button></div></div><div class="pro-table-controls"><select id="proPosSort" class="pro-sort-select" aria-label="持仓排序"><option value="default">排序：默认</option><option value="mv_desc">市值：高 → 低</option><option value="weight_desc">权重：高 → 低</option><option value="pnl_desc">盈亏额：高 → 低</option><option value="pnl_asc">盈亏额：低 → 高</option><option value="pct_desc">收益率：高 → 低</option><option value="pct_asc">收益率：低 → 高</option></select><span class="sub" id="proPosCount" style="margin:0"></span></div></div>`
      );
      $('proPosSearch').addEventListener('input', (e) => { PRO.posQuery = e.target.value.trim().toLowerCase(); applyPositionView(); });
      $('proPosSort').addEventListener('change', (e) => { PRO.posSort = e.target.value; applyPositionView(); });
      $('proPosFilters').querySelectorAll('button').forEach((btn) => {
        btn.onclick = () => {
          PRO.posFilter = btn.dataset.pf;
          $('proPosFilters').querySelectorAll('button').forEach((b) => b.classList.toggle('active', b === btn));
          applyPositionView();
        };
      });
    }

    // Interactive NAV Chart wrapper + mode toggle
    const navSvg = $('navChart');
    if (navSvg && !navSvg.parentElement.classList.contains('pro-chart-wrap')) {
      const wrap = document.createElement('div');
      wrap.className = 'pro-chart-wrap';
      navSvg.parentElement.insertBefore(wrap, navSvg);
      wrap.appendChild(navSvg);
      wrap.insertAdjacentHTML('beforeend', '<div class="pro-chart-tooltip" id="proNavTooltip"></div>');
      const toolbar = navSvg.closest('.card')?.querySelector('.chart-toolbar');
      if (toolbar && !$('proNavModeToggle')) {
        toolbar.insertAdjacentHTML(
          'beforeend',
          `<div class="pro-segmented" id="proNavModeToggle" role="group" aria-label="净值图表模式"><button type="button" class="active" data-nav-mode="nav">净值曲线</button><button type="button" data-nav-mode="dd">回撤深度</button></div>`
        );
        $('proNavModeToggle').querySelectorAll('button').forEach((btn) => {
          btn.onclick = () => {
            PRO.navMode = btn.dataset.navMode;
            $('proNavModeToggle').querySelectorAll('button').forEach((b) => b.classList.toggle('active', b === btn));
            if (D) renderNavPro(D);
          };
        });
      }
      bindNavCrosshair();
    }

    // Interactive Stress Simulator on Risk Tab
    const riskGrid = $('risk')?.querySelector('.grid');
    if (riskGrid && !$('proStressSimCard')) {
      riskGrid.insertAdjacentHTML(
        'afterbegin',
        `<article class="card wide pro-stress-sim" id="proStressSimCard"><div class="pro-alloc-header"><div><h2 style="margin:0 0 4px">实时组合压力测试模拟器</h2><div class="sub" style="margin:0">拖动下方市场冲击滑块，实时测算净资产回撤、现金安全垫与核心受冲击持仓（确定性线性/Beta 敏感度测算，不伪造缺失期权报价）。</div></div><div class="pro-filter-pills" id="proStressPresets"><button type="button" data-shock="10">温和回调 -10%</button><button type="button" class="active" data-shock="20">科技熊市 -20%</button><button type="button" data-shock="30">熔断冲击 -30%</button><button type="button" data-shock="40">极端黑天鹅 -40%</button></div></div><div class="pro-slider-row"><input type="range" id="proStressSlider" class="pro-range" min="5" max="45" step="1" value="20" aria-label="市场下跌冲击幅度"><div class="pro-shock-readout" id="proStressReadout">-20%</div></div><div class="toolbar" style="margin:4px 0 8px"><label class="inline-check" style="margin:0;display:flex;gap:6px;align-items:center"><input type="checkbox" id="proStressBeta" checked>按持仓真实 Beta 放大/缓冲（无 Beta 标的按 1.0×）</label><label class="inline-check" style="margin:0;display:flex;gap:6px;align-items:center"><input type="checkbox" id="proStressPut" checked>叠加空头 Put 指派下行压力</label></div><div class="pro-sim-kpis" id="proStressKpis"></div><div class="pro-impact-bars" id="proStressBars"></div><div class="sub" id="proStressNote"></div></article>`
      );
      const syncStress = () => {
        PRO.stressShock = Number($('proStressSlider').value);
        PRO.stressUseBeta = $('proStressBeta').checked;
        PRO.stressIncludeShortPut = $('proStressPut').checked;
        $('proStressReadout').textContent = `-${PRO.stressShock}%`;
        $('proStressPresets').querySelectorAll('button').forEach((b) => b.classList.toggle('active', Number(b.dataset.shock) === PRO.stressShock));
        if (D) renderStressSimulator(D);
      };
      $('proStressSlider').addEventListener('input', syncStress);
      $('proStressBeta').addEventListener('change', syncStress);
      $('proStressPut').addEventListener('change', syncStress);
      $('proStressPresets').querySelectorAll('button').forEach((btn) => {
        btn.onclick = () => { $('proStressSlider').value = btn.dataset.shock; syncStress(); };
      });
    }

    // Interactive Option Expiry Payoff Lab on Options Tab
    const optionsGrid = $('options')?.querySelector('.grid');
    if (optionsGrid && !$('proPayoffCard')) {
      const firstCard = optionsGrid.querySelector('article');
      firstCard.insertAdjacentHTML(
        'afterend',
        `<article class="card wide pro-payoff-lab" id="proPayoffCard"><div class="pro-alloc-header"><div><h2 style="margin:0 0 4px">期权到期盈亏曲线实验室</h2><div class="sub" style="margin:0">可视化盈亏平衡点、最大亏损、±1σ 隐含波动区间与任意到期价收益（纯数学到期模拟，不考虑提前行权与手续费）。</div></div><div class="pro-segmented" id="proPayoffPresets"><button type="button" class="active" data-strat="long_call">Long Call</button><button type="button" data-strat="long_put">Long Put</button><button type="button" data-strat="straddle">双买 Straddle</button><button type="button" data-strat="covered_call">备兑 Call</button><button type="button" data-strat="csp">现金担保 Put</button></div></div><div class="pro-payoff-grid"><div class="pro-payoff-inputs"><div class="full"><label>从持仓快速载入参考价</label><select id="proPayoffSymbolSelect"><option value="">手动输入参数</option></select></div><div><label>标的现价 ($)</label><input type="number" id="proPayoffSpot" step="0.1" value="200"></div><div><label>行权价 K ($)</label><input type="number" id="proPayoffStrike" step="0.5" value="210"></div><div><label id="proPayoffPremLabel">权利金 ($/股)</label><input type="number" id="proPayoffPrem" step="0.1" value="8.5"></div><div><label>张数（×100股）</label><input type="number" id="proPayoffQty" min="1" step="1" value="1"></div><div><label>剩余天数 DTE</label><input type="number" id="proPayoffDte" min="1" step="1" value="90"></div><div><label>参考 IV (%)</label><input type="number" id="proPayoffIv" min="5" max="300" step="1" value="32"></div></div><div><div class="pro-sim-kpis" id="proPayoffKpis" style="margin-top:0"></div><div class="pro-payoff-svg-wrap"><svg id="proPayoffSvg" viewBox="0 0 760 250" role="img" aria-label="期权到期盈亏曲线"></svg><div class="pro-chart-tooltip" id="proPayoffTooltip"></div></div></div></div></article>`
      );
      $('proPayoffPresets').querySelectorAll('button').forEach((btn) => {
        btn.onclick = () => {
          PRO.payoff.strategy = btn.dataset.strat;
          PRO.payoffTouched = true;
          $('proPayoffPresets').querySelectorAll('button').forEach((b) => b.classList.toggle('active', b === btn));
          $('proPayoffPremLabel').textContent = PRO.payoff.strategy === 'straddle' ? '双腿总权利金 ($/股)' : '权利金 ($/股)';
          renderPayoffLab();
        };
      });
      $('proPayoffSymbolSelect').addEventListener('change', (e) => {
        const sym = e.target.value;
        if (!sym || !D) return;
        const pos = (D.normalized?.account?.positions || []).find((p) => canonicalSymbol(p.symbol) === sym);
        const q = (D.watchlist?.quotes || []).find((x) => canonicalSymbol(x.symbol) === sym);
        const spot = Number(pos?.price || q?.last);
        if (Number.isFinite(spot) && spot > 0) {
          PRO.payoff.symbol = sym;
          PRO.payoff.spot = Number(spot.toFixed(2));
          PRO.payoff.strike = Number((spot * (PRO.payoff.strategy === 'long_call' || PRO.payoff.strategy === 'covered_call' ? 1.05 : PRO.payoff.strategy === 'straddle' ? 1.0 : 0.95)).toFixed(1));
          PRO.payoff.premium = Number(Math.max(0.5, spot * (PRO.payoff.strategy === 'straddle' ? 0.08 : 0.045)).toFixed(2));
          PRO.payoffTouched = true;
          syncPayoffInputsFromState();
          renderPayoffLab();
        }
      });
      for (const [id, key] of [['proPayoffSpot', 'spot'], ['proPayoffStrike', 'strike'], ['proPayoffPrem', 'premium'], ['proPayoffQty', 'contracts'], ['proPayoffDte', 'dte'], ['proPayoffIv', 'iv']]) {
        $(id).addEventListener('input', () => {
          const val = Number($(id).value);
          if (Number.isFinite(val) && val > 0) {
            PRO.payoff[key] = val;
            PRO.payoffTouched = true;
            renderPayoffLab();
          }
        });
      }
      bindPayoffCrosshair();
    }

    // Slide-Over Symbol Command Drawer
    if (!$('proDrawer')) {
      document.body.insertAdjacentHTML(
        'beforeend',
        `<div class="pro-drawer-backdrop" id="proDrawerBackdrop"></div><aside class="pro-drawer" id="proDrawer" aria-hidden="true" aria-label="单标的深度透视"><div class="pro-drawer-header"><div><div class="pro-eyebrow" id="proDrawerSub">POSITION DOSSIER</div><h2 id="proDrawerTitle" style="margin:2px 0 0">—</h2></div><button type="button" class="ghost" id="proDrawerClose">关闭 Esc</button></div><div class="pro-drawer-body" id="proDrawerBody"></div><div class="pro-drawer-footer" id="proDrawerFooter"></div></aside>`
      );
      $('proDrawerBackdrop').onclick = closeDrawer;
      $('proDrawerClose').onclick = closeDrawer;
    }

    // Global Cmd+K Command Palette
    if (!$('proPaletteBackdrop')) {
      document.body.insertAdjacentHTML(
        'beforeend',
        `<div class="pro-palette-backdrop" id="proPaletteBackdrop" role="dialog" aria-modal="true" aria-label="全局命令面板"><div class="pro-palette"><div class="pro-palette-input-wrap"><span style="color:var(--muted);font-weight:700">⌘</span><input type="text" id="proPaletteInput" placeholder="输入股票代码、功能模块或操作（如 AAPL / 压力测试 / 期权 / 深色）…"><span class="kbd">Esc</span></div><div class="pro-palette-list" id="proPaletteList"></div><div class="pro-palette-foot"><span>↑↓ 选择 · Enter 执行</span><span>快捷键：⌘K 搜索 · 1-8 切页</span></div></div></div>`
      );
      $('proPaletteBackdrop').onclick = (e) => { if (e.target === $('proPaletteBackdrop')) closePalette(); };
      $('proPaletteInput').addEventListener('input', () => { PRO.paletteIndex = 0; renderPaletteList(); });
      $('proPaletteInput').addEventListener('keydown', (e) => {
        if (e.key === 'ArrowDown') { e.preventDefault(); PRO.paletteIndex = Math.min(PRO.paletteItems.length - 1, PRO.paletteIndex + 1); renderPaletteList(); }
        else if (e.key === 'ArrowUp') { e.preventDefault(); PRO.paletteIndex = Math.max(0, PRO.paletteIndex - 1); renderPaletteList(); }
        else if (e.key === 'Enter') { e.preventDefault(); const item = PRO.paletteItems[PRO.paletteIndex]; if (item) { closePalette(); item.run(); } }
        else if (e.key === 'Escape') { e.preventDefault(); closePalette(); }
      });
    }

    // Global Keyboard Shortcuts
    document.addEventListener('keydown', (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        PRO.paletteOpen ? closePalette() : openPalette();
        return;
      }
      if (e.key === 'Escape') {
        if (PRO.paletteOpen) { closePalette(); return; }
        if (PRO.drawerSymbol) { closeDrawer(); return; }
      }
      const tag = (e.target?.tagName || '').toLowerCase();
      if (tag === 'input' || tag === 'textarea' || tag === 'select' || e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key >= '1' && e.key <= '8') {
        const idx = Number(e.key) - 1;
        if (TAB_META[idx]) goTab(TAB_META[idx][0]);
      }
    });
  }

  /* ---------- Tab Badges & Morning Briefing ---------- */
  function renderTabBadges(d) {
    const setBadge = (tab, text, cls) => {
      const btn = document.querySelector(`.tab[data-tab="${tab}"]`);
      if (!btn) return;
      let badge = btn.querySelector('.tab-badge');
      if (!text) { badge?.remove(); return; }
      if (!badge) { badge = document.createElement('span'); btn.appendChild(badge); }
      badge.className = `tab-badge ${cls || ''}`;
      badge.textContent = text;
    };
    const posCount = (d.normalized?.account?.positions || []).length;
    const highWarn = (d.risk?.warnings || []).filter((w) => w.level === 'high').length;
    const allWarn = (d.risk?.warnings || []).length;
    const qIssues = (d.quality?.checks || []).filter((c) => c.status !== 'pass').length;
    const duePlans = (d.decisions?.recent || []).filter((r) => r.review_is_due).length;
    setBadge('account', posCount ? String(posCount) : '', '');
    setBadge('risk', highWarn ? String(highWarn) : allWarn ? String(allWarn) : '', highWarn ? 'danger' : allWarn ? 'warn' : '');
    setBadge('quality', qIssues ? String(qIssues) : '✓', qIssues ? 'warn' : 'ok');
    setBadge('decision', duePlans ? `${duePlans} 待复盘` : '', duePlans ? 'warn' : '');
  }

  function renderBriefing(d) {
    const a = d.normalized?.account || {}, r = d.risk || {}, m = d.market_score || {}, q = d.quality || {};
    const positions = a.positions || [];
    const hour = new Date().getHours();
    const greeting = hour < 12 ? '早安' : hour < 18 ? '午安' : '晚安';
    const highWarnings = (r.warnings || []).filter((w) => w.level === 'high');
    const expOptions = (r.options || []).filter((o) => Number(o.days_to_expiry) <= 30);
    const dueCards = (RESEARCH_LIBRARY.cards || []).filter((c) => c.review_due);
    const unquoted = a.unquoted_positions || [];
    const staleBrokers = (a.broker_accounts || []).filter((b) => b.status !== 'ok');

    const headline = highWarnings.length
      ? `${greeting} · 有 ${highWarnings.length} 项高优先级风险需先复核`
      : expOptions.length
        ? `${greeting} · 组合整体可控，有 ${expOptions.length} 张期权 30 天内到期`
        : `${greeting} · 组合状态清晰，适合按纪律复核持仓逻辑`;
    $('proBriefTitle').textContent = headline;
    $('proBriefSub').textContent = `总净资产 ${n(a.net_assets)} ${a.base_currency || 'USD'} · 现金占比 ${pct(r.cash_pct)} · 持仓 ${positions.length} 项 · 市场环境 ${m.score ?? '—'}/100（${m.label || '—'}）`;
    $('proBriefMeta').innerHTML = [
      `<span class="pill ${q.status === 'pass' ? 'pass' : q.status === 'fail' ? 'fail' : 'warn'}">数据质量：${q.status === 'pass' ? '可用' : q.status === 'fail' ? '异常' : '注意'}</span>`,
      `<span class="pill ${highWarnings.length ? 'high' : 'pass'}">高优告警 ${highWarnings.length}</span>`,
      `<span class="pill">市场分 ${m.score ?? '—'}</span>`,
      unquoted.length ? `<span class="pill warn">无实时报价期权 ${unquoted.length}</span>` : '',
    ].join('');

    const items = [];
    for (const o of expOptions.slice(0, 1)) {
      items.push({
        level: Number(o.days_to_expiry) <= 14 ? 'high' : 'warn',
        title: `期权临期：${o.symbol}（剩 ${o.days_to_expiry} 天）`,
        detail: `标的 ${o.underlying} · 行权价 ${n(o.strike)} · 到期 ${o.expiry}`,
        cta: '透视合约',
        run: () => openDrawer(o.symbol),
      });
    }
    for (const w of highWarnings.slice(0, 2)) {
      items.push({
        level: 'high',
        title: '高优风控提醒',
        detail: w.message,
        cta: '去压力模拟',
        run: () => { goTab('risk'); $('proStressSimCard')?.scrollIntoView?.({ behavior: 'smooth', block: 'start' }); },
      });
    }
    if (dueCards.length) {
      items.push({
        level: 'warn',
        title: `研究理由卡到期复核：${dueCards.map((c) => c.symbol).join('、')}`,
        detail: '核对核心论据与证伪条件是否依然成立',
        cta: '打开理由卡',
        run: () => openDrawer(dueCards[0].symbol),
      });
    }
    if (staleBrokers.length) {
      items.push({
        level: 'warn',
        title: `${staleBrokers.map((b) => b.broker).join('、')} 当前使用缓存数据`,
        detail: '查看数据质量页了解连接状态与原始时间',
        cta: '检查来源',
        run: () => goTab('quality'),
      });
    }
    if (!items.length) {
      const topPos = [...positions].sort((x, y) => Number(y.weight_pct || 0) - Number(x.weight_pct || 0))[0];
      items.push({
        level: 'ok',
        title: topPos ? `抽查第一大持仓：${topPos.symbol}（权重 ${pct(topPos.weight_pct)}）` : '当前无紧急告警',
        detail: topPos ? '打开单标的指挥抽屉，核对理由卡、Beta 风险与下跌冲击' : '可从研究库或决策页规划下一笔研究',
        cta: topPos ? '深度透视' : '去决策页',
        run: () => (topPos ? openDrawer(topPos.symbol) : goTab('decision')),
      });
      items.push({
        level: 'ok',
        title: '做一次 20% 市场下跌压力演练',
        detail: '提前看清极端回撤时的净资产与保证金余量，比盘中恐慌有效得多',
        cta: '启动模拟',
        run: () => { goTab('risk'); $('proStressSimCard')?.scrollIntoView?.({ behavior: 'smooth', block: 'start' }); },
      });
    }
    const list = $('proBriefList');
    const chosen = items.slice(0, 3);
    list.innerHTML = chosen.map((it, idx) => `<div class="pro-brief-item"><div class="pro-brief-copy"><span class="pro-brief-dot ${it.level}" style="margin-top:6px"></span><div><strong>${esc(it.title)}</strong><span>${esc(it.detail)}</span></div></div><button type="button" class="ghost table-action" data-brief-idx="${idx}">${esc(it.cta)}</button></div>`).join('');
    list.querySelectorAll('[data-brief-idx]').forEach((btn) => {
      btn.onclick = () => chosen[Number(btn.dataset.briefIdx)]?.run();
    });
  }

  /* ---------- Portfolio Allocation Strip ---------- */
  function renderAllocation(d) {
    const a = d.normalized?.account || {}, positions = a.positions || [], r = d.risk || {};
    const bar = $('proAllocBar'), legend = $('proAllocLegend'), sub = $('proAllocSub');
    if (!bar || !legend) return;
    let slices = [];
    if (PRO.allocMode === 'symbol') {
      const quoted = positions.filter((p) => valid(p.market_value_base) && Number(p.market_value_base) > 0);
      const total = quoted.reduce((s, p) => s + Math.abs(Number(p.market_value_base)), 0) + Math.max(0, Number(a.cash || 0));
      const sorted = [...quoted].sort((x, y) => Math.abs(Number(y.market_value_base)) - Math.abs(Number(x.market_value_base)));
      const head = sorted.slice(0, 6);
      const restVal = sorted.slice(6).reduce((s, p) => s + Math.abs(Number(p.market_value_base)), 0);
      slices = head.map((p) => ({ label: p.symbol, value: Math.abs(Number(p.market_value_base)), pct: total > 0 ? Math.abs(Number(p.market_value_base)) / total * 100 : 0, symbol: p.symbol }));
      if (restVal > 0) slices.push({ label: `其余 ${sorted.length - 6} 项`, value: restVal, pct: total > 0 ? restVal / total * 100 : 0 });
      if (Number(a.cash) > 0) slices.push({ label: '现金', value: Number(a.cash), pct: total > 0 ? Number(a.cash) / total * 100 : 0 });
      sub.textContent = '按已报价持仓市值 + 现金展示占比；点击任意标的标签打开深度透视抽屉。';
    } else if (PRO.allocMode === 'broker') {
      const brokers = (a.broker_accounts || []).filter((b) => valid(b.net_assets) && Number(b.net_assets) > 0);
      const total = brokers.reduce((s, b) => s + Number(b.net_assets), 0);
      slices = brokers.map((b) => ({ label: b.broker, value: Number(b.net_assets), pct: total > 0 ? Number(b.net_assets) / total * 100 : 0, query: b.broker }));
      sub.textContent = '按各券商净资产占比展示；点击券商标签可一键筛选下方持仓表。';
    } else if (PRO.allocMode === 'cluster') {
      const factors = (r.clusters || []).filter((c) => valid(c.weight_pct) && Number(c.weight_pct) > 0);
      const total = factors.reduce((s, c) => s + Number(c.weight_pct), 0);
      slices = factors.slice(0, 7).map((c) => ({ label: c.cluster, value: null, pct: total > 0 ? Number(c.weight_pct) / total * 100 : 0, rawWeight: c.weight_pct }));
      sub.textContent = '按风险簇敞口分布展示（融资时原始权重合计可超过 100%）。';
    } else {
      const byType = new Map();
      for (const p of positions) {
        const k = p.asset_type === 'option' ? '期权' : '正股';
        byType.set(k, (byType.get(k) || 0) + Math.abs(Number(p.market_value_base || p.cost_value_base || 0)));
      }
      if (Number(a.cash) > 0) byType.set('现金', Number(a.cash));
      const total = [...byType.values()].reduce((s, v) => s + v, 0);
      slices = [...byType.entries()].map(([label, value]) => ({ label, value, pct: total > 0 ? value / total * 100 : 0, filter: label === '期权' ? 'option' : 'all' }));
      sub.textContent = '按正股 / 期权 / 现金资产结构展示（无报价期权按成本额估算敞口）。';
    }
    if (!slices.length) {
      bar.innerHTML = '';
      legend.innerHTML = '<span class="sub">暂无足够数据绘制分布图。</span>';
      return;
    }
    bar.innerHTML = slices.map((s, i) => `<div class="pro-alloc-seg" style="width:${Math.max(2, s.pct).toFixed(2)}%;background:${PALETTE_COLORS[i % PALETTE_COLORS.length]}" title="${esc(s.label)} · ${pct(s.rawWeight ?? s.pct)}" data-slice-idx="${i}"></div>`).join('');
    legend.innerHTML = slices.map((s, i) => `<button type="button" class="pro-alloc-chip" data-slice-idx="${i}"><span class="pro-alloc-swatch" style="background:${PALETTE_COLORS[i % PALETTE_COLORS.length]}"></span><span>${esc(s.label)}</span><b>${pct(s.rawWeight ?? s.pct)}</b>${s.value != null ? `<span class="sub" style="margin:0">${n(s.value, 0)}</span>` : ''}</button>`).join('');
    const handleClick = (el) => {
      const s = slices[Number(el.dataset.sliceIdx)];
      if (!s) return;
      if (s.symbol) openDrawer(s.symbol);
      else if (s.query) { $('proPosSearch').value = s.query; PRO.posQuery = s.query.toLowerCase(); applyPositionView(); $('proPosToolbar')?.scrollIntoView?.({ behavior: 'smooth', block: 'nearest' }); }
      else if (s.filter) { PRO.posFilter = s.filter; $('proPosFilters').querySelectorAll('button').forEach((b) => b.classList.toggle('active', b.dataset.pf === s.filter)); applyPositionView(); }
    };
    bar.querySelectorAll('[data-slice-idx]').forEach((el) => (el.onclick = () => handleClick(el)));
    legend.querySelectorAll('[data-slice-idx]').forEach((el) => (el.onclick = () => handleClick(el)));
  }

  /* ---------- Smart Positions Table Enhancement ---------- */
  function enhancePositions(d) {
    const tbody = $('positions');
    const positions = d.normalized?.account?.positions || [];
    if (!tbody || !positions.length) {
      if ($('proPosCount')) $('proPosCount').textContent = '0 项持仓';
      return;
    }
    const rows = [...tbody.querySelectorAll('tr')];
    rows.forEach((tr, idx) => {
      const p = positions[idx];
      if (!p) return;
      const pnl = p.position_pnl_base ?? p.unrealized_pnl_base;
      tr.classList.add('pro-clickable-row');
      tr.dataset.proIdx = String(idx);
      tr.dataset.proSym = canonicalSymbol(p.symbol);
      tr.dataset.proSearch = `${p.symbol} ${p.broker} ${p.asset_type} ${p.currency}`.toLowerCase();
      tr.dataset.proAsset = p.asset_type || 'stock';
      tr.dataset.proPnl = valid(pnl) ? String(Number(pnl)) : '';
      tr.dataset.proPct = valid(p.pnl_pct) ? String(Number(p.pnl_pct)) : '';
      tr.dataset.proMv = valid(p.market_value_base) ? String(Number(p.market_value_base)) : '';
      tr.dataset.proWeight = valid(p.weight_pct) ? String(Number(p.weight_pct)) : '';

      // Add inline weight bar to column 9 (weight)
      const weightCell = tr.children[9];
      if (weightCell && valid(p.weight_pct) && !weightCell.querySelector('.pro-weight-bar')) {
        const w = Math.max(2, Math.min(100, Math.abs(Number(p.weight_pct))));
        weightCell.insertAdjacentHTML('beforeend', `<div class="pro-weight-bar"><i style="width:${w.toFixed(1)}%"></i></div>`);
      }
      // Subtle pill styling for PnL % cell
      const pctCell = tr.children[7];
      if (pctCell && valid(p.pnl_pct) && !pctCell.querySelector('.pro-pnl-badge')) {
        const cls = Number(p.pnl_pct) < 0 ? 'negative' : 'positive';
        pctCell.innerHTML = `<span class="pro-pnl-badge ${cls}">${pctCell.textContent}</span>`;
      }
      // Add "深度透视" quick drawer button cleanly without duplicating data-review
      const symCell = tr.children[1];
      if (symCell && !symCell.querySelector('[data-open-drawer]')) {
        symCell.insertAdjacentHTML('beforeend', ` <button type="button" class="ghost table-action" data-open-drawer="${esc(p.symbol)}">深度透视</button>`);
        symCell.querySelector('[data-open-drawer]').onclick = (e) => { e.stopPropagation(); openDrawer(p.symbol); };
      }
      tr.onclick = (e) => {
        if (e.target.closest('button, a, input, select')) return;
        openDrawer(p.symbol);
      };
    });
    applyPositionView();
  }

  function applyPositionView() {
    const tbody = $('positions');
    if (!tbody) return;
    const rows = [...tbody.querySelectorAll('tr[data-pro-idx]')];
    if (!rows.length) return;
    const num = (tr, key) => (tr.dataset[key] === '' ? -Infinity : Number(tr.dataset[key]));
    const sorters = {
      default: (a, b) => Number(a.dataset.proIdx) - Number(b.dataset.proIdx),
      mv_desc: (a, b) => num(b, 'proMv') - num(a, 'proMv'),
      weight_desc: (a, b) => num(b, 'proWeight') - num(a, 'proWeight'),
      pnl_desc: (a, b) => num(b, 'proPnl') - num(a, 'proPnl'),
      pnl_asc: (a, b) => (a.dataset.proPnl === '' ? Infinity : Number(a.dataset.proPnl)) - (b.dataset.proPnl === '' ? Infinity : Number(b.dataset.proPnl)),
      pct_desc: (a, b) => num(b, 'proPct') - num(a, 'proPct'),
      pct_asc: (a, b) => (a.dataset.proPct === '' ? Infinity : Number(a.dataset.proPct)) - (b.dataset.proPct === '' ? Infinity : Number(b.dataset.proPct)),
    };
    rows.sort(sorters[PRO.posSort] || sorters.default);
    let shown = 0;
    for (const tr of rows) {
      const pnlVal = tr.dataset.proPnl === '' ? null : Number(tr.dataset.proPnl);
      const matchQuery = !PRO.posQuery || tr.dataset.proSearch.includes(PRO.posQuery);
      const matchFilter =
        PRO.posFilter === 'all' ||
        (PRO.posFilter === 'gain' && pnlVal !== null && pnlVal > 0) ||
        (PRO.posFilter === 'loss' && pnlVal !== null && pnlVal < 0) ||
        (PRO.posFilter === 'option' && tr.dataset.proAsset === 'option');
      tr.hidden = !(matchQuery && matchFilter);
      if (!tr.hidden) shown++;
      tbody.appendChild(tr);
    }
    if ($('proPosCount')) $('proPosCount').textContent = `显示 ${shown} / ${rows.length} 项`;
  }

  /* ---------- Interactive Crosshair NAV & Drawdown Chart ---------- */
  function renderNavPro(d) {
    const h = d.nav_history || {}, pts = (h.points || []).filter((x) => valid(x.net_assets));
    const ref = $('navReference')?.checked ? (h.reference_points || []).filter((x) => valid(x.net_assets)) : [];
    const svg = $('navChart');
    if (!svg || !pts.length) { PRO.lastNavSeries = []; return; }

    const dark = PRO.theme === 'dark';
    const gridColor = dark ? '#243430' : '#e2dfd5';
    const labelColor = dark ? '#8a9b94' : '#66736e';
    const lineColor = PRO.navMode === 'dd' ? (dark ? '#f06a63' : '#be342d') : (dark ? '#38a88d' : '#194d42');
    const year = $('navWindow')?.value === 'year';
    const all = [...pts, ...ref];
    const dates = all.map((x) => Date.parse(x.day + 'T00:00:00Z'));
    let start = year && h.window_start ? Date.parse(h.window_start + 'T00:00:00Z') : Math.min(...dates);
    let end = year && h.window_end ? Date.parse(h.window_end + 'T00:00:00Z') : Math.max(...dates);
    if (start === end) { start -= 43200000; end += 43200000; }

    let peak = -Infinity;
    const firstVal = Number(pts[0].net_assets);
    const enriched = pts.map((r) => {
      const v = Number(r.net_assets);
      peak = Math.max(peak, v);
      const dd = peak > 0 ? (v / peak - 1) * 100 : 0;
      const chg = firstVal > 0 ? (v / firstVal - 1) * 100 : 0;
      return { day: r.day, net_assets: v, dd, chg };
    });

    const isDd = PRO.navMode === 'dd';
    const vals = isDd ? enriched.map((r) => r.dd) : [...enriched.map((r) => r.net_assets), ...ref.map((r) => Number(r.net_assets))];
    let min = Math.min(...vals), max = Math.max(...vals);
    if (isDd) { max = 0; min = Math.min(min, -1); }
    const pad = isDd ? Math.abs(min) * 0.14 : ((max - min) * 0.14 || Math.max(1, Math.abs(max) * 0.02));
    const lo = min - pad, hi = isDd ? 0.5 : max + pad;
    const xOf = (day) => 75 + ((Date.parse(day + 'T00:00:00Z') - start) / (end - start)) * 805;
    const yOf = (val) => 176 - ((val - lo) / (hi - lo)) * 158;

    PRO.lastNavSeries = enriched.map((r) => ({ ...r, cx: xOf(r.day), cy: yOf(isDd ? r.dd : r.net_assets) }));
    const ptsAttr = PRO.lastNavSeries.map((r) => `${r.cx.toFixed(1)},${r.cy.toFixed(1)}`).join(' ');
    const baseY = isDd ? yOf(0) : 176;
    const areaAttr = PRO.lastNavSeries.length > 1
      ? `${PRO.lastNavSeries[0].cx.toFixed(1)},${baseY.toFixed(1)} ${ptsAttr} ${PRO.lastNavSeries.at(-1).cx.toFixed(1)},${baseY.toFixed(1)}`
      : '';
    const refLine = !isDd && ref.length > 1
      ? `<polyline points="${ref.map((r) => `${xOf(r.day).toFixed(1)},${yOf(Number(r.net_assets)).toFixed(1)}`).join(' ')}" fill="none" stroke="${labelColor}" stroke-width="1.6" stroke-dasharray="5 4" opacity="0.7"/>`
      : '';

    const ticks = isDd ? [min, min / 2, 0] : [lo, (lo + hi) / 2, hi];
    svg.innerHTML =
      `<defs><linearGradient id="proNavGrad" x1="0" x2="0" y1="0" y2="1"><stop offset="0%" stop-color="${lineColor}" stop-opacity="${isDd ? '0.06' : '0.24'}"/><stop offset="100%" stop-color="${lineColor}" stop-opacity="${isDd ? '0.24' : '0.02'}"/></linearGradient></defs>` +
      ticks.map((v) => {
        const yy = yOf(v);
        return `<line x1="75" x2="880" y1="${yy.toFixed(1)}" y2="${yy.toFixed(1)}" stroke="${gridColor}" stroke-dasharray="${v === 0 ? '' : '3 3'}"/><text x="68" y="${(yy + 4).toFixed(1)}" text-anchor="end" font-size="11.5" fill="${labelColor}">${isDd ? pct(v) : n(v, 0)}</text>`;
      }).join('') +
      (areaAttr ? `<polygon points="${areaAttr}" fill="url(#proNavGrad)"/>` : '') +
      refLine +
      (PRO.lastNavSeries.length > 1 ? `<polyline points="${ptsAttr}" fill="none" stroke="${lineColor}" stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round"/>` : '') +
      PRO.lastNavSeries.map((r) => `<circle cx="${r.cx.toFixed(1)}" cy="${r.cy.toFixed(1)}" r="3.2" fill="${lineColor}"><title>${r.day} · ${n(r.net_assets)}</title></circle>`).join('') +
      `<line id="proNavCrossX" x1="0" x2="0" y1="16" y2="176" stroke="${lineColor}" stroke-width="1.2" stroke-dasharray="3 3" style="display:none"/>` +
      `<circle id="proNavCrossDot" cx="0" cy="0" r="5.5" fill="var(--paper)" stroke="${lineColor}" stroke-width="2.6" style="display:none"/>` +
      `<text x="75" y="200" font-size="11.5" fill="${labelColor}">${new Date(start).toISOString().slice(0, 10)}</text>` +
      `<text x="880" y="200" text-anchor="end" font-size="11.5" fill="${labelColor}">${new Date(end).toISOString().slice(0, 10)}</text>`;
  }

  function bindNavCrosshair() {
    const svg = $('navChart');
    if (!svg) return;
    const handleMove = (clientX) => {
      const tip = $('proNavTooltip');
      if (!PRO.lastNavSeries.length || !tip) return;
      const rect = svg.getBoundingClientRect();
      if (!rect.width) return;
      const svgX = ((clientX - rect.left) / rect.width) * 900;
      let best = PRO.lastNavSeries[0], bestDist = Infinity;
      for (const pt of PRO.lastNavSeries) {
        const dist = Math.abs(pt.cx - svgX);
        if (dist < bestDist) { bestDist = dist; best = pt; }
      }
      const line = $('proNavCrossX'), dot = $('proNavCrossDot');
      if (line && dot) {
        line.setAttribute('x1', best.cx.toFixed(1));
        line.setAttribute('x2', best.cx.toFixed(1));
        line.style.display = 'block';
        dot.setAttribute('cx', best.cx.toFixed(1));
        dot.setAttribute('cy', best.cy.toFixed(1));
        dot.style.display = 'block';
      }
      const base = D?.normalized?.account?.base_currency || 'USD';
      tip.innerHTML = `<div style="color:var(--muted);margin-bottom:4px">${esc(best.day)}</div><div>净资产：<b>${n(best.net_assets)} ${esc(base)}</b></div><div>区间变化：<b class="${best.chg >= 0 ? 'positive' : 'negative'}">${sign(best.chg)}%</b></div><div>峰值回撤：<b class="${best.dd < 0 ? 'negative' : ''}">${pct(best.dd)}</b></div>`;
      tip.style.display = 'block';
      const pctX = best.cx / 900;
      tip.style.left = pctX > 0.65 ? 'auto' : `${Math.min(72, Math.max(8, pctX * 100 + 2))}%`;
      tip.style.right = pctX > 0.65 ? `${Math.min(72, Math.max(4, (1 - pctX) * 100 + 2))}%` : 'auto';
    };
    const hide = () => {
      if ($('proNavTooltip')) $('proNavTooltip').style.display = 'none';
      if ($('proNavCrossX')) $('proNavCrossX').style.display = 'none';
      if ($('proNavCrossDot')) $('proNavCrossDot').style.display = 'none';
    };
    svg.addEventListener('mousemove', (e) => handleMove(e.clientX));
    svg.addEventListener('touchmove', (e) => { if (e.touches[0]) handleMove(e.touches[0].clientX); }, { passive: true });
    svg.addEventListener('mouseleave', hide);
    svg.addEventListener('touchend', hide);
  }

  /* ---------- Interactive Stress Simulator (Risk Tab) ---------- */
  function renderStressSimulator(d) {
    const kpis = $('proStressKpis'), bars = $('proStressBars'), note = $('proStressNote');
    if (!kpis || !bars) return;
    const a = d.normalized?.account || {}, r = d.risk || {}, positions = a.positions || [];
    const nav = Number(a.net_assets || 0), cash = Number(a.cash || 0), base = a.base_currency || 'USD';
    const shock = -PRO.stressShock / 100;
    const metricBySym = new Map((r.position_metrics || []).map((m) => [canonicalSymbol(m.symbol), m]));

    let totalLoss = 0, unquotedCount = 0, missingBeta = 0;
    const impacts = [];
    for (const p of positions) {
      if (p.valuation_status === 'unquoted_option' || !valid(p.market_value_base)) {
        unquotedCount++;
        continue;
      }
      const mv = Number(p.market_value_base);
      const m = metricBySym.get(canonicalSymbol(p.symbol)) || metricBySym.get(holdingUnderlying(p));
      const hasBeta = valid(m?.beta_spy);
      if (!hasBeta) missingBeta++;
      const beta = PRO.stressUseBeta ? (hasBeta ? Number(m.beta_spy) : 1.0) : 1.0;
      const effShock = Math.max(-0.98, shock * beta);
      const pnl = mv * effShock;
      totalLoss += pnl;
      impacts.push({ symbol: p.symbol, mv, beta, effShockPct: effShock * 100, pnl });
    }
    const shortPutNotional = Number(r.short_put_assignment_notional || 0);
    if (PRO.stressIncludeShortPut && shortPutNotional > 0) {
      const putLoss = shortPutNotional * shock * 0.6;
      totalLoss += putLoss;
      impacts.push({ symbol: '空头 Put 指派压力', mv: shortPutNotional, beta: 0.6, effShockPct: shock * 60, pnl: putLoss });
    }

    const navAfter = nav + totalLoss;
    const ddPct = nav > 0 ? (totalLoss / nav) * 100 : null;
    const cashPctAfter = navAfter > 0 ? (cash / navAfter) * 100 : null;
    const grossExposureAfter = impacts.reduce((s, x) => s + Math.max(0, x.mv + x.pnl), 0);
    const levAfter = navAfter > 0 ? grossExposureAfter / navAfter : null;

    kpis.innerHTML = [
      ['冲击后预计净资产', `${n(navAfter)} ${base}`, navAfter < nav * 0.75 ? 'negative' : ''],
      ['预计组合损益', `${sign(totalLoss)} ${base}`, totalLoss < 0 ? 'negative' : 'positive'],
      ['净资产回撤幅度', pct(ddPct), 'negative'],
      ['冲击后隐含杠杆 / 现金占比', `${levAfter != null ? n(levAfter, 2) + '×' : '—'} · ${pct(cashPctAfter)}`, levAfter != null && levAfter > 1.5 ? 'negative' : ''],
    ].map(([label, val, cls]) => `<div class="pro-mini-tile"><span>${esc(label)}</span><strong class="${cls}">${esc(val)}</strong></div>`).join('');

    const topLoss = impacts.filter((x) => x.pnl < 0).sort((x, y) => x.pnl - y.pnl).slice(0, 5);
    const maxAbs = Math.max(1, ...topLoss.map((x) => Math.abs(x.pnl)));
    bars.innerHTML = topLoss.length
      ? `<div class="sub" style="margin:0 0 4px"><b>受冲击最大的前 ${topLoss.length} 项敞口</b></div>` + topLoss.map((x) => `<div class="pro-impact-row"><div><b>${esc(x.symbol)}</b><div class="sub" style="margin:0">等效 ${pct(x.effShockPct)}</div></div><div class="pro-impact-track"><div class="pro-impact-fill" style="width:${Math.max(4, Math.abs(x.pnl) / maxAbs * 100).toFixed(1)}%"></div></div><div class="negative" style="text-align:right;font-family:var(--font-mono);font-weight:650">${sign(x.pnl)}</div></div>`).join('')
      : '<div class="sub">当前无已报价多头风险敞口。</div>';
    note.textContent = `口径说明：基于当前已报价持仓做线性敏感度测算${PRO.stressUseBeta ? `（启用真实 Beta；${missingBeta} 项无 Beta 按 1.0× 估算）` : '（统一按 1.0× 冲击）'}${unquotedCount ? `；另有 ${unquotedCount} 个无实时报价期权未纳入，实际波动可能更大` : ''}。`;
  }

  /* ---------- Interactive Option Expiry Payoff Lab (Options Tab) ---------- */
  function syncPayoffInputsFromState() {
    $('proPayoffSpot').value = PRO.payoff.spot;
    $('proPayoffStrike').value = PRO.payoff.strike;
    $('proPayoffPrem').value = PRO.payoff.premium;
    $('proPayoffQty').value = PRO.payoff.contracts;
    $('proPayoffDte').value = PRO.payoff.dte;
    $('proPayoffIv').value = PRO.payoff.iv;
    $('proPayoffPremLabel').textContent = PRO.payoff.strategy === 'straddle' ? '双腿总权利金 ($/股)' : '权利金 ($/股)';
    $('proPayoffPresets')?.querySelectorAll('button').forEach((b) => b.classList.toggle('active', b.dataset.strat === PRO.payoff.strategy));
  }

  function populatePayoffSymbols(d) {
    const sel = $('proPayoffSymbolSelect');
    if (!sel) return;
    const stocks = (d.normalized?.account?.positions || []).filter((p) => p.asset_type !== 'option' && valid(p.price));
    const cur = sel.value;
    sel.innerHTML = '<option value="">手动输入参数</option>' + stocks.map((p) => `<option value="${esc(canonicalSymbol(p.symbol))}">${esc(p.symbol)} · 现价 ${n(p.price, 2)}</option>`).join('');
    if (cur && stocks.some((p) => canonicalSymbol(p.symbol) === cur)) sel.value = cur;
    if (!PRO.payoffTouched && stocks.length) {
      const p = stocks[0];
      PRO.payoff.symbol = canonicalSymbol(p.symbol);
      PRO.payoff.spot = Number(Number(p.price).toFixed(2));
      PRO.payoff.strike = Number((PRO.payoff.spot * 1.05).toFixed(1));
      PRO.payoff.premium = Number(Math.max(0.5, PRO.payoff.spot * 0.045).toFixed(2));
      sel.value = PRO.payoff.symbol;
      syncPayoffInputsFromState();
    }
  }

  function payoffAtExpiry(price) {
    const { strategy, spot, strike, premium, contracts } = PRO.payoff;
    const mult = 100 * contracts;
    if (strategy === 'long_call') return (Math.max(0, price - strike) - premium) * mult;
    if (strategy === 'long_put') return (Math.max(0, strike - price) - premium) * mult;
    if (strategy === 'straddle') return (Math.abs(price - strike) - premium) * mult;
    if (strategy === 'covered_call') return ((price - spot) - Math.max(0, price - strike) + premium) * mult;
    if (strategy === 'csp') return (premium - Math.max(0, strike - price)) * mult;
    return 0;
  }

  function renderPayoffLab() {
    const svg = $('proPayoffSvg'), kpis = $('proPayoffKpis');
    if (!svg || !kpis) return;
    const { strategy, spot, strike, premium, contracts, dte, iv } = PRO.payoff;
    const mult = 100 * contracts;
    const dark = PRO.theme === 'dark';
    const green = dark ? '#38c993' : '#0a7b55';
    const red = dark ? '#f06a63' : '#be342d';
    const gold = dark ? '#dca64b' : '#a97727';
    const muted = dark ? '#8a9b94' : '#66736e';
    const grid = dark ? '#263632' : '#dedbd0';

    const span = Math.max(spot * 0.42, Math.abs(strike - spot) * 1.8, premium * 3.2);
    const minP = Math.max(0.01, spot - span), maxP = spot + span;
    const steps = 80;
    const pts = [];
    for (let i = 0; i <= steps; i++) {
      const price = minP + ((maxP - minP) * i) / steps;
      pts.push({ price, pnl: payoffAtExpiry(price) });
    }
    const pnls = pts.map((p) => p.pnl);
    const minY = Math.min(0, ...pnls), maxY = Math.max(0, ...pnls);
    const padY = (maxY - minY) * 0.14 || 100;
    const loY = minY - padY, hiY = maxY + padY;
    const xOf = (p) => 66 + ((p - minP) / (maxP - minP)) * 670;
    const yOf = (v) => 210 - ((v - loY) / (hiY - loY)) * 186;
    const zeroY = yOf(0);

    const breakevens = [];
    if (strategy === 'long_call') breakevens.push(strike + premium);
    else if (strategy === 'long_put') breakevens.push(Math.max(0, strike - premium));
    else if (strategy === 'straddle') breakevens.push(Math.max(0, strike - premium), strike + premium);
    else if (strategy === 'covered_call') breakevens.push(Math.max(0, spot - premium));
    else if (strategy === 'csp') breakevens.push(Math.max(0, strike - premium));

    const maxLossText = strategy === 'long_call' || strategy === 'long_put' || strategy === 'straddle'
      ? `-$${n(premium * mult, 0)}`
      : strategy === 'covered_call'
        ? `-$${n(Math.max(0, spot - premium) * mult, 0)}`
        : `-$${n(Math.max(0, strike - premium) * mult, 0)}`;
    const maxProfitText = strategy === 'long_call' || strategy === 'straddle'
      ? '理论上不封顶'
      : strategy === 'long_put'
        ? `+$${n(Math.max(0, strike - premium) * mult, 0)}`
        : strategy === 'covered_call'
          ? `+$${n((strike - spot + premium) * mult, 0)}`
          : `+$${n(premium * mult, 0)}`;
    const movePct = breakevens.length === 1 ? ((breakevens[0] / spot - 1) * 100) : (premium / spot * 100);
    const sigmaMove = spot * (iv / 100) * Math.sqrt(dte / 365);

    kpis.innerHTML = [
      ['最大潜在收益', maxProfitText, 'positive'],
      ['最大潜在亏损', maxLossText, 'negative'],
      ['盈亏平衡价', breakevens.map((b) => '$' + n(b, 2)).join(' / '), ''],
      [breakevens.length > 1 ? '双向回本振幅' : '回本所需涨跌', `${breakevens.length > 1 ? '±' : ''}${pct(movePct)}`, ''],
    ].map(([l, v, c]) => `<div class="pro-mini-tile"><span>${esc(l)}</span><strong class="${c}" style="font-size:15px">${esc(v)}</strong></div>`).join('');

    const polyProfit = pts.map((p) => `${xOf(p.price).toFixed(1)},${yOf(Math.max(0, p.pnl)).toFixed(1)}`).join(' ');
    const polyLoss = pts.map((p) => `${xOf(p.price).toFixed(1)},${yOf(Math.min(0, p.pnl)).toFixed(1)}`).join(' ');
    const linePts = pts.map((p) => `${xOf(p.price).toFixed(1)},${yOf(p.pnl).toFixed(1)}`).join(' ');
    const bandL = Math.max(minP, spot - sigmaMove), bandR = Math.min(maxP, spot + sigmaMove);

    PRO.payoffCurve = { minP, maxP, xOf, yOf };
    svg.innerHTML =
      `<rect x="${xOf(bandL).toFixed(1)}" y="22" width="${Math.max(0, xOf(bandR) - xOf(bandL)).toFixed(1)}" height="188" fill="${gold}" opacity="0.09"/>` +
      [loY, 0, hiY].map((v) => `<line x1="66" x2="736" y1="${yOf(v).toFixed(1)}" y2="${yOf(v).toFixed(1)}" stroke="${v === 0 ? muted : grid}" stroke-dasharray="${v === 0 ? '5 4' : '2 3'}"/><text x="58" y="${(yOf(v) + 4).toFixed(1)}" text-anchor="end" font-size="11" fill="${muted}">${v === 0 ? '$0' : sign(v)}</text>`).join('') +
      `<polygon points="66,${zeroY.toFixed(1)} ${polyProfit} 736,${zeroY.toFixed(1)}" fill="${green}" opacity="0.16"/>` +
      `<polygon points="66,${zeroY.toFixed(1)} ${polyLoss} 736,${zeroY.toFixed(1)}" fill="${red}" opacity="0.16"/>` +
      `<polyline points="${linePts}" fill="none" stroke="var(--focus)" stroke-width="2.6" stroke-linejoin="round"/>` +
      `<line x1="${xOf(spot).toFixed(1)}" x2="${xOf(spot).toFixed(1)}" y1="22" y2="210" stroke="${muted}" stroke-width="1.3" stroke-dasharray="4 3"/>` +
      `<text x="${xOf(spot).toFixed(1)}" y="16" text-anchor="middle" font-size="11" fill="${muted}">现价 $${n(spot, 1)} (±1σ ${n(sigmaMove / spot * 100, 1)}%)</text>` +
      breakevens.filter((b) => b >= minP && b <= maxP).map((b, i, arr) => {
        const anchor = arr.length > 1 ? (i === 0 ? 'end' : 'start') : 'middle';
        const dx = arr.length > 1 ? (i === 0 ? -7 : 7) : 0;
        return `<circle cx="${xOf(b).toFixed(1)}" cy="${zeroY.toFixed(1)}" r="4.8" fill="${gold}" stroke="var(--paper)" stroke-width="2"/><text x="${(xOf(b) + dx).toFixed(1)}" y="${(zeroY - 10).toFixed(1)}" text-anchor="${anchor}" font-size="10.5" fill="${gold}">BE $${n(b, 1)}</text>`;
      }).join('') +
      `<line id="proPayCrossX" x1="0" x2="0" y1="22" y2="210" stroke="var(--focus)" stroke-width="1.2" stroke-dasharray="3 3" style="display:none"/>` +
      `<circle id="proPayCrossDot" cx="0" cy="0" r="5" fill="var(--paper)" stroke="var(--focus)" stroke-width="2.5" style="display:none"/>` +
      `<text x="66" y="234" font-size="11" fill="${muted}">$${n(minP, 1)}</text><text x="401" y="234" text-anchor="middle" font-size="11" fill="${muted}">到期标的价</text><text x="736" y="234" text-anchor="end" font-size="11" fill="${muted}">$${n(maxP, 1)}</text>`;
  }

  function bindPayoffCrosshair() {
    const svg = $('proPayoffSvg');
    if (!svg) return;
    const handleMove = (clientX) => {
      const tip = $('proPayoffTooltip'), c = PRO.payoffCurve;
      if (!tip || !c) return;
      const rect = svg.getBoundingClientRect();
      if (!rect.width) return;
      const svgX = Math.max(66, Math.min(736, ((clientX - rect.left) / rect.width) * 760));
      const price = c.minP + ((svgX - 66) / 670) * (c.maxP - c.minP);
      const pnl = payoffAtExpiry(price);
      const move = (price / PRO.payoff.spot - 1) * 100;
      const line = $('proPayCrossX'), dot = $('proPayCrossDot');
      if (line && dot) {
        line.setAttribute('x1', svgX.toFixed(1)); line.setAttribute('x2', svgX.toFixed(1)); line.style.display = 'block';
        dot.setAttribute('cx', svgX.toFixed(1)); dot.setAttribute('cy', c.yOf(pnl).toFixed(1)); dot.style.display = 'block';
      }
      tip.innerHTML = `<div style="color:var(--muted)">到期价 <b>$${n(price, 2)}</b>（${sign(move)}%）</div><div>到期盈亏：<b class="${pnl >= 0 ? 'positive' : 'negative'}">${sign(pnl)} USD</b></div>`;
      tip.style.display = 'block';
      const frac = (svgX - 66) / 670;
      tip.style.left = frac > 0.6 ? 'auto' : `${Math.min(68, Math.max(10, frac * 100 + 4))}%`;
      tip.style.right = frac > 0.6 ? `${Math.min(68, Math.max(4, (1 - frac) * 100 + 4))}%` : 'auto';
    };
    const hide = () => {
      if ($('proPayoffTooltip')) $('proPayoffTooltip').style.display = 'none';
      if ($('proPayCrossX')) $('proPayCrossX').style.display = 'none';
      if ($('proPayCrossDot')) $('proPayCrossDot').style.display = 'none';
    };
    svg.addEventListener('mousemove', (e) => handleMove(e.clientX));
    svg.addEventListener('touchmove', (e) => { if (e.touches[0]) handleMove(e.touches[0].clientX); }, { passive: true });
    svg.addEventListener('mouseleave', hide);
    svg.addEventListener('touchend', hide);
  }

  /* ---------- Slide-Over Symbol Command Drawer ---------- */
  function openDrawer(symbol) {
    if (!D || !symbol) return;
    symbol = canonicalSymbol(symbol);
    const positions = D.normalized?.account?.positions || [];
    const pos = positions.find((p) => canonicalSymbol(p.symbol) === symbol);
    const researchSym = pos ? holdingUnderlying(pos) : symbol;
    const metric = (D.risk?.position_metrics || []).find((m) => canonicalSymbol(m.symbol) === symbol)
      || (D.risk?.position_metrics || []).find((m) => canonicalSymbol(m.symbol) === researchSym) || {};
    const optExp = (D.risk?.options || []).find((o) => canonicalSymbol(o.symbol) === symbol || canonicalSymbol(o.underlying) === symbol);
    const card = (RESEARCH_LIBRARY.cards || []).find((c) => [symbol, researchSym].includes(canonicalSymbol(c.symbol))) || {};
    const report = (RESEARCH_LIBRARY.reports || []).find((r) => [symbol, researchSym].includes(canonicalSymbol(r.symbol)));
    const plans = (D.decisions?.recent || []).filter((r) => [symbol, researchSym].includes(canonicalSymbol(r.symbol))).slice(0, 3);
    const pnl = pos ? (pos.position_pnl_base ?? pos.unrealized_pnl_base) : null;
    const mv = valid(pos?.market_value_base) ? Number(pos.market_value_base) : null;
    const nav = Number(D.normalized?.account?.net_assets || 0);
    const base = D.normalized?.account?.base_currency || 'USD';

    PRO.drawerSymbol = symbol;
    $('proDrawerSub').textContent = pos ? `${pos.broker} · ${pos.asset_type === 'option' ? '期权合约' : '正股持仓'} · ${pos.currency}` : '标的深度透视';
    $('proDrawerTitle').textContent = symbol;

    const shockRows = mv != null
      ? [-10, -20, -30].map((s) => {
          const loss = mv * (s / 100);
          return `<tr><td>标的 ${s}%</td><td class="negative">${sign(loss)} ${esc(base)}</td><td class="negative">${nav > 0 ? pct(loss / nav * 100) : '—'}</td></tr>`;
        }).join('')
      : `<tr><td colspan="3" class="sub">无实时市值，暂不测算单标的冲击。</td></tr>`;

    $('proDrawerBody').innerHTML = `
      <div class="pro-drawer-tiles">
        <div class="pro-mini-tile"><span>持仓市值 (${esc(base)})</span><strong>${pos?.valuation_status === 'unquoted_option' ? '无报价' : n(mv)}</strong></div>
        <div class="pro-mini-tile"><span>组合权重</span><strong>${pct(pos?.weight_pct)}</strong></div>
        <div class="pro-mini-tile"><span>持仓盈亏</span><strong class="${valid(pnl) ? (pnl < 0 ? 'negative' : 'positive') : ''}">${sign(pnl)}</strong></div>
        <div class="pro-mini-tile"><span>成本价 / 参考价</span><strong>${n(pos?.cost_price, 2)} / ${pos?.valuation_status === 'unquoted_option' ? '—' : n(pos?.price, 2)}</strong></div>
        <div class="pro-mini-tile"><span>日期对齐 Beta</span><strong>${n(metric.beta_spy, 2)}</strong></div>
        <div class="pro-mini-tile"><span>年化波动 / 最大回撤</span><strong>${pct(metric.volatility_pct)} / ${pct(metric.max_drawdown_pct)}</strong></div>
      </div>
      ${optExp ? `<div class="ws-option-alert ${optExp.expiry_warning ? 'warn' : ''}"><b>期权到期提醒：</b>${esc(optExp.symbol)} · 行权价 ${n(optExp.strike)} · 到期 ${esc(optExp.expiry)}（剩余 <b>${optExp.days_to_expiry}</b> 天）· 名义敞口 ${n(optExp.notional_base)}</div>` : ''}
      <section class="pro-drawer-section">
        <h4>单标的下跌情景冲击</h4>
        <table><thead><tr><th>情景</th><th>预计损益</th><th>对总净资产影响</th></tr></thead><tbody>${shockRows}</tbody></table>
      </section>
      <section class="pro-drawer-section">
        <h4>投资理由卡（关联 ${esc(researchSym)}）</h4>
        <label style="margin-top:4px">核心理由</label>
        <textarea id="proDrawerThesis" rows="2" placeholder="为什么持有它？">${esc(card.thesis || '')}</textarea>
        <label>证伪条件</label>
        <textarea id="proDrawerFalsify" rows="2" placeholder="什么事实出现说明我错了？">${esc(card.falsification || '')}</textarea>
        <div class="toolbar"><button type="button" id="proDrawerSaveCard">保存理由卡</button><span id="proDrawerCardMsg" class="sub" style="margin:0">${card.updated_at ? '上次保存 ' + timeText(card.updated_at) : '尚未建立理由卡'}</span></div>
      </section>
      <section class="pro-drawer-section">
        <h4>关联研报与近期计划</h4>
        <div class="sub" style="margin-top:0">${report ? `<b>研报：</b>${esc(report.title)}（${esc(report.generated_date)} · ${esc(report.stage)}）` : `尚无 ${esc(researchSym)} 本地研报。`}</div>
        <div class="sub">${plans.length ? `<b>近期计划：</b>` + plans.map((p) => `#${p.id} ${esc(p.side)} · ${esc(p.verdict)}`).join('；') : '暂无已保存的决策计划。'}</div>
      </section>`;

    $('proDrawerSaveCard').onclick = async () => {
      try {
        await api('/api/research-card', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            symbol: researchSym,
            report_name: card.report_name || report?.name || '',
            thesis: $('proDrawerThesis').value,
            falsification: $('proDrawerFalsify').value,
            metrics: card.metrics || '',
            action: card.action || 'WAIT',
            next_review: card.next_review || '',
            filing_verified_at: card.filing_verified_at || '',
            filing_source: card.filing_source || '',
          }),
        });
        $('proDrawerCardMsg').textContent = '已保存 · ' + timeText(new Date().toISOString());
        await loadLibrary();
      } catch (e) {
        $('proDrawerCardMsg').textContent = '未保存：' + e.message;
      }
    };

    $('proDrawerFooter').innerHTML = `
      <button type="button" id="proDrawerAsk">问投顾分析</button>
      <button type="button" class="ghost" id="proDrawerPlan">发起决策计划</button>
      <button type="button" class="ghost" id="proDrawerWs">在工作区打开</button>
      <button type="button" class="ghost" id="proDrawerOpt">期权盈亏推演</button>
      <button type="button" class="ghost" id="proDrawerRes">去研究库</button>`;
    $('proDrawerAsk').onclick = () => {
      closeDrawer();
      if (typeof window.openAdvisorWithPrompt === 'function') {
        window.openAdvisorWithPrompt(`帮我深度复核 ${symbol} 的当前仓位、风险、理由卡与下跌情景，并给出证伪条件建议。`);
      }
    };
    $('proDrawerPlan').onclick = () => { closeDrawer(); prepareHolding(symbol); };
    $('proDrawerWs').onclick = () => { closeDrawer(); goTab('account'); selectWorkspaceSymbol(symbol, { scroll: true }); };
    $('proDrawerOpt').onclick = () => {
      closeDrawer();
      goTab('options');
      if (valid(pos?.price)) {
        PRO.payoff.symbol = researchSym;
        PRO.payoff.spot = Number(Number(pos.price).toFixed(2));
        PRO.payoff.strike = Number((PRO.payoff.spot * 1.05).toFixed(1));
        PRO.payoff.premium = Number(Math.max(0.5, PRO.payoff.spot * 0.045).toFixed(2));
        PRO.payoffTouched = true;
        syncPayoffInputsFromState();
        renderPayoffLab();
      }
      $('proPayoffCard')?.scrollIntoView?.({ behavior: 'smooth', block: 'start' });
    };
    $('proDrawerRes').onclick = () => {
      closeDrawer();
      selectCard(researchSym, report?.name || '');
      if ($('reportSearch')) { $('reportSearch').value = researchSym; renderLibrary(); }
      goTab('research');
    };

    $('proDrawerBackdrop').classList.add('open');
    $('proDrawer').classList.add('open');
    $('proDrawer').setAttribute('aria-hidden', 'false');
  }

  function closeDrawer() {
    PRO.drawerSymbol = null;
    $('proDrawerBackdrop')?.classList.remove('open');
    $('proDrawer')?.classList.remove('open');
    $('proDrawer')?.setAttribute('aria-hidden', 'true');
  }

  /* ---------- Global Cmd+K Command Palette ---------- */
  function buildPaletteItems(query) {
    const q = query.trim().toLowerCase();
    const items = [];
    for (const p of (D?.normalized?.account?.positions || [])) {
      const pnl = p.position_pnl_base ?? p.unrealized_pnl_base;
      items.push({
        label: `${p.symbol} · ${p.broker}`,
        meta: `${p.asset_type === 'option' ? '期权' : '持仓'} · 权重 ${pct(p.weight_pct)} · 盈亏 ${sign(pnl)}`,
        keywords: `${p.symbol} ${p.broker} 持仓 position`,
        run: () => openDrawer(p.symbol),
      });
    }
    for (const [id, title, desc] of TAB_META) {
      items.push({
        label: `前往：${title}`,
        meta: desc,
        keywords: `${id} ${title} ${desc}`,
        run: () => goTab(id),
      });
    }
    items.push(
      { label: '前往：投资顾问 Agent 对话主屏', meta: '与私人投顾实时对话、组合体检与多视角拆解', keywords: 'advisor chat 投顾 顾问 对话', run: () => { if (typeof window.setAdvisorMode === 'function') window.setAdvisorMode('advisor'); } },
      { label: '启动：实时组合压力测试模拟器', meta: '拖动下跌冲击滑块测算净资产与杠杆', keywords: 'stress 压力测试 风险 回撤', run: () => { goTab('risk'); $('proStressSimCard')?.scrollIntoView?.({ behavior: 'smooth', block: 'start' }); } },
      { label: '启动：期权到期盈亏曲线实验室', meta: '可视化 Long Call / Straddle / CSP 到期盈亏', keywords: 'option payoff 期权 盈亏', run: () => { goTab('options'); $('proPayoffCard')?.scrollIntoView?.({ behavior: 'smooth', block: 'start' }); } },
      { label: `切换主题：${PRO.theme === 'dark' ? '浅色暖纸模式' : '深色终端模式'}`, meta: '私人银行浅色 / 专业深色一键切换', keywords: 'theme dark light 深色 浅色 主题', run: () => applyTheme(PRO.theme === 'dark' ? 'light' : 'dark') },
      { label: '执行：刷新账户（轻量）', meta: '只刷新账户与持仓，保留市场和期权缓存', keywords: 'refresh quick 刷新账户', run: () => runRefresh('quick') },
      { label: '执行：全量刷新', meta: '依次更新账户、市场评分、个股机会与期权', keywords: 'refresh full 全量刷新', run: () => runRefresh('full') },
      { label: '执行：立即备份并校验数据库', meta: '隔离恢复验证 SQLite 完整性', keywords: 'backup 备份 数据库', run: () => $('backup')?.click() },
    );
    return q ? items.filter((it) => (it.label + ' ' + it.meta + ' ' + it.keywords).toLowerCase().includes(q)) : items;
  }

  function renderPaletteList() {
    const list = $('proPaletteList');
    if (!list) return;
    PRO.paletteItems = buildPaletteItems($('proPaletteInput')?.value || '');
    if (PRO.paletteIndex >= PRO.paletteItems.length) PRO.paletteIndex = 0;
    list.innerHTML = PRO.paletteItems.length
      ? PRO.paletteItems.map((it, idx) => `<button type="button" class="pro-palette-item ${idx === PRO.paletteIndex ? 'selected' : ''}" data-pal-idx="${idx}"><span><b>${esc(it.label)}</b><div class="sub" style="margin:0">${esc(it.meta)}</div></span><span class="kbd">↵</span></button>`).join('')
      : '<div class="empty" style="padding:18px;text-align:center">没有匹配的结果</div>';
    list.querySelectorAll('[data-pal-idx]').forEach((btn) => {
      btn.onclick = () => { const item = PRO.paletteItems[Number(btn.dataset.palIdx)]; closePalette(); item?.run(); };
    });
  }

  function openPalette() {
    PRO.paletteOpen = true;
    PRO.paletteIndex = 0;
    $('proPaletteBackdrop')?.classList.add('open');
    if ($('proPaletteInput')) { $('proPaletteInput').value = ''; $('proPaletteInput').focus(); }
    renderPaletteList();
  }
  function closePalette() {
    PRO.paletteOpen = false;
    $('proPaletteBackdrop')?.classList.remove('open');
  }

  /* ---------- Hook into v4 Render Lifecycle ---------- */
  installChrome();
  applyTheme(getTheme());

  const prevRender = render;
  render = function (d) {
    prevRender(d);
    // Keep Option Payoff Lab always visible even when OPRA live quotes are unavailable
    if ($('proPayoffCard')) $('proPayoffCard').hidden = false;
    renderTabBadges(d);
    renderBriefing(d);
    renderAllocation(d);
    enhancePositions(d);
    renderNavPro(d);
    renderStressSimulator(d);
    populatePayoffSymbols(d);
    enhanceOptionRows(d);
    renderPayoffLab();
  };

  function enhanceOptionRows(d) {
    const op = d.options || {};
    if (op.status !== 'ok') return;
    const attach = (tbodyId, rows, mapFn) => {
      const tb = $(tbodyId);
      if (!tb || !rows?.length) return;
      [...tb.querySelectorAll('tr')].forEach((tr, i) => {
        const item = rows[i];
        const cell = tr.lastElementChild;
        if (!item || !cell || cell.querySelector('[data-load-payoff]')) return;
        cell.insertAdjacentHTML('beforeend', `<div style="margin-top:4px"><button type="button" class="ghost table-action" data-load-payoff="1">推演盈亏图</button></div>`);
        cell.querySelector('[data-load-payoff]').onclick = () => {
          Object.assign(PRO.payoff, mapFn(item));
          PRO.payoffTouched = true;
          syncPayoffInputsFromState();
          renderPayoffLab();
          $('proPayoffCard')?.scrollIntoView?.({ behavior: 'smooth', block: 'start' });
        };
      });
    };
    attach('valueCallRows', op.value_call_candidates, (x) => ({
      strategy: 'long_call', symbol: x.underlying || '', spot: Number(x.spot) || 100,
      strike: Number(x.strike) || 105, premium: Number(x.entry_price) || 5,
      contracts: 1, dte: Number(x.days) || 90, iv: Math.round((Number(x.iv) || 0.35) * 100),
    }));
    attach('straddleRows', op.straddle_candidates, (x) => ({
      strategy: 'straddle', symbol: x.underlying || '', spot: Number(x.spot || x.strike) || 100,
      strike: Number(x.strike) || 100, premium: Number(x.combined_entry) || 10,
      contracts: 1, dte: Number(x.days) || 45, iv: Math.round((Number(x.average_iv) || 0.4) * 100),
    }));
    attach('optionRows', op.opportunities, (x) => ({
      strategy: x.strategy === 'covered_call' ? 'covered_call' : 'csp',
      symbol: x.underlying || '', spot: Number(x.spot || x.strike) || 100,
      strike: Number(x.strike) || 100, premium: Number(x.bid || x.ask) || 2,
      contracts: 1, dte: Number(x.days) || 30, iv: Math.round((Number(x.iv) || 0.35) * 100),
    }));
  }

  const prevRenderNav = renderNav;
  renderNav = function (d) {
    prevRenderNav(d);
    renderNavPro(d);
  };

  // Re-render briefing once research library finishes loading
  const prevLoadLibrary = loadLibrary;
  loadLibrary = async function () {
    await prevLoadLibrary();
    if (D) renderBriefing(D);
  };

  if (D) render(D);
})();
