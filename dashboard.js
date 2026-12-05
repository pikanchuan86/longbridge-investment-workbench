
const $=id=>document.getElementById(id),valid=v=>v!==null&&v!==undefined&&v!==''&&Number.isFinite(Number(v)),n=(v,d=2)=>valid(v)?Number(v).toLocaleString('zh-CN',{maximumFractionDigits:d}):'—',pct=v=>valid(v)?`${n(v,1)}%`:'—',sign=v=>valid(v)?`${Number(v)>=0?'+':''}${n(v)}`:'—';let D=null;function color(el,v){el.classList.remove('positive','negative');if(valid(v))el.classList.add(Number(v)>=0?'positive':'negative')}
function renderLegacy(d){D=d;const a=d.normalized.account,r=d.risk;updateStamp();$('nav').textContent=n(a.net_assets);$('base').textContent=`${a.base_currency} · 长桥 + 富途合并口径`;$('cash').textContent=n(a.cash);$('cashPct').textContent=pct(r.cash_pct);$('todayPnl').textContent=sign(a.today_pnl);color($('todayPnl'),a.today_pnl);$('leverage').textContent=a.net_assets&&valid(r.implicit_leverage)?n(r.implicit_leverage,2)+'×':'—';$('brokerAccounts').innerHTML=(a.broker_accounts||[]).map(x=>`<span class="pill ${x.status==='fallback'?'warn':'pass'}">${x.broker}：净资产 ${n(x.net_assets)} · 现金 ${n(x.cash)} · ${x.status==='fallback'?'缓存 '+new Date(x.data_as_of).toLocaleString():'实时'}</span>`).join('');$('positions').innerHTML=a.positions.map(x=>`<tr><td>${x.broker||'长桥'}</td><td>${x.symbol}</td><td>${x.asset_type}</td><td>${n(x.quantity,4)}</td><td>${n(x.cost_price,3)}</td><td>${n(x.price,3)}</td><td class="${Number(x.position_pnl_base)>=0?'positive':'negative'}">${sign(x.position_pnl_base)}</td><td class="${Number(x.pnl_pct)>=0?'positive':'negative'}">${pct(x.pnl_pct)}</td><td>${n(x.market_value_base)}</td><td>${pct(x.weight_pct)}</td><td>${x.currency}</td></tr>`).join('')||empty(11);$('orders').innerHTML=a.orders.map(x=>`<tr><td>${x.symbol}</td><td>${x.side}</td><td>${n(x.quantity,4)}</td><td>${orderStatus(x.status)}</td></tr>`).join('')||empty(4);renderNav(d);const urgent=r.warnings.filter(x=>x.level==='high').map(x=>x.message),rb=$('riskBanner');rb.style.display=urgent.length?'block':'none';rb.innerHTML=urgent.length?`<strong>当前组合有 ${urgent.length} 项高风险，新增任何期权多头前先处理资金与集中度。</strong>${urgent.slice(0,3).join('；')}`:'';
$('hhi').textContent=n(r.hhi,0);$('assignment').textContent=n(r.short_put_assignment_notional);$('warnings').innerHTML=r.warnings.map(x=>`<div class="row"><span class="pill ${x.level}">${x.level}</span> ${x.message}</div>`).join('')||'<div class="empty">当前规则无告警</div>';$('clusters').innerHTML=r.clusters.map(x=>`<div class="row">${x.cluster}<strong>${pct(x.weight_pct)}</strong></div>`).join('');$('riskMetrics').innerHTML=r.position_metrics.map(x=>`<tr><td>${x.symbol}</td><td>${x.cluster}</td><td>${n(x.beta_spy,2)}</td><td>${pct(x.volatility_pct)}</td><td>${pct(x.max_drawdown_pct)}</td></tr>`).join('')||empty(5);$('stresses').innerHTML=r.stress_tests.map(x=>`<div class="row">${x.name}<strong class="negative">${sign(x.estimated_pnl)} / ${pct(x.estimated_nav_change_pct)}</strong></div>`).join('');
const m=d.market_score;$('marketScore').textContent=m.score??'—';$('marketMeter').style.width=`${m.score||0}%`;$('marketLabel').textContent=m.label;$('marketMethod').textContent=m.method;$('marketComponents').innerHTML=m.components.map(x=>`<div class="row">${x.layer} · ${x.name}<span class="pill">权重 ${pct(x.effective_weight*100)}</span><strong>${x.score==null?'缺失':n(x.score,1)}</strong><div class="sub">${x.rule} · ${x.source}</div></div>`).join('');const win=['21','63','126','252'];$('backtest').innerHTML=d.market_backtest.buckets.map(b=>`<tr><td>${b.score_bucket}</td>${win.map(w=>{const x=b.forward[w];return `<td>${x.average_return_pct==null?'—':pct(x.average_return_pct)+' / '+pct(x.positive_rate_pct)} <span class="sub">n=${x.count}</span></td>`}).join('')}</tr>`).join('');$('backtestWarning').textContent='两因子代理回放，不能验证当前四因子评分。'+(d.market_backtest.warning||'');
const so=d.stock_opportunities||{status:'disabled',definition:{},candidates:[],limitations:['旧快照没有个股机会数据，请刷新。']},sd=so.definition||{},sc=so.candidates||[],confirmed=sc.filter(x=>x.signal==='confirmed').length;$('stockOpportunityDefinition').innerHTML=`<b>大单定义：</b>${sd.large_order||'未获取到'}。固定门槛 $${n(sd.min_notional,0)}，动态分位 ${pct(valid(sd.dynamic_percentile)?sd.dynamic_percentile*100:null)}。<br><b>买入识别：</b>${sd.buy_proxy||'未获取到'}。<br><b>确认规则：</b>${sd.confirmation||'未获取到'}。`;$('stockOpportunityStatus').innerHTML=`<span class="pill ${confirmed?'pass':'warn'}">${confirmed} 个已确认</span> 共复核 ${sc.length} 个近期大笔买入异动${so.captured_at?` · 数据时间 ${new Date(so.captured_at).toLocaleTimeString()}（${ageText(so.captured_at)}）`:''}。分数只衡量买盘强度，不是买入评分。<br>${perfText((d.signal_performance||{}).stock)}`;$('stockOpportunityRows').innerHTML=sc.map(x=>{const klass=x.signal==='confirmed'?'pass':x.signal==='watch'?'warn':'fail';return `<tr><td><b>${x.symbol}</b><div class="sub">${x.name||''}</div></td><td>${n(x.price,3)}<div class="sub ${Number(x.change_pct)>=0?'positive':'negative'}">${pct(x.change_pct)}</div></td><td>${n(x.anomaly_count,0)} 次<div class="sub">${(x.event_sizes||[]).join('、')||'—'}</div></td><td>$${n(x.large_notional_threshold,0)}<div class="sub">ADV20 $${n(x.adv20_turnover,0)} × ${valid(x.adv_ratio_pct)?n(x.adv_ratio_pct,2)+'%':'—'}</div><div class="sub">样本Pctl $${n(x.sample_pctl_notional,0)}</div></td><td>${n(x.large_buy_count,0)} / ${n(x.large_sell_count,0)}<div class="sub">超大 ${n(x.super_large_buy_count,0)} · 异常 ${n(x.exceptional_large_buy_count,0)}</div><div class="sub">最近 ${n(x.sample_trades,0)} 笔</div></td><td>${pct(x.large_buy_share_pct)}</td><td>${pct(x.large_capital_buy_share_pct)}</td><td><span class="pill ${klass}">${x.label}</span><div class="sub">强度 ${n(x.signal_score,1)}/100</div></td></tr>`}).join('')||empty(8);$('stockOpportunityLimit').textContent=(so.limitations||[]).join(' ');
	renderOptions(d);
renderDecisions(d.decisions);renderDecisionSymbols(d);renderQuality(d.quality);$('lineageCount').textContent=`展开 ${d.lineage.length} 条原始数据来源`;$('lineage').innerHTML=d.lineage.map(x=>`<tr><td>${x.module}</td><td>${x.source}</td><td>${x.captured_at?new Date(x.captured_at).toLocaleString():'—'}</td><td><span class="pill ${x.status==='ok'||x.status==='cached'?'pass':x.status}">${x.status==='ok'?'正常':x.status==='cached'?'缓存（正常）':x.status}</span></td></tr>`).join('');const errs=d.errors||[];$('notice').style.display=errs.length?'block':'none';$('notice').textContent=errs.length?`${errs.length} 个模块降级：${[...new Set(errs.map(e=>e.module))].join('、')}。系统没有填充或猜测。`:''}
const qualityGuide={
'持仓市值对账':{check:'把每个持仓按当前价格和汇率相加，再与券商给出的证券总市值比较。',why:'如果两者差很多，持仓权重、集中度和风险计算都会失真。'},
'分券商持仓对账':{check:'分别核对长桥和富途的持仓市值，再进行账户合并。',why:'分开核对能避免一家多算、另一家少算后在合计数中互相抵消。'},
'券商账户时效':{check:'确认长桥和富途都是本轮实时数据；断连时显示最后成功快照时间。',why:'缓存持仓仍可用于查看，但不能当作实时价格和实时盈亏。'},
'净资产粗对账':{check:'比较“现金 + 证券市值”和券商净资产。融资利息、其他负债可能造成小差异。',why:'确认系统没有漏掉大额资产或负债。'},
'汇率覆盖':{check:'确认每一种持仓货币都能换算成账户基准币种。',why:'缺少汇率时，不同市场的仓位不能放在一起比较。'},
'数据接口完整性':{check:'统计 Longbridge、FRED 等数据接口本次是否报错。',why:'接口错误会导致部分模块使用不了或显示旧数据。'},
'市场评分层覆盖':{check:'确认估值、利率、趋势、情绪四个市场维度都有数据。',why:'缺少某一层时，市场总分虽然会重算权重，但参考价值会下降。'},
'利率数据时效':{check:'检查 10 年美债、10 年实际利率和高收益债利差的最新日期。',why:'利率数据过旧会误导估值和市场环境判断。'},
'期权行情权限':{check:'确认能取得 OPRA 报价、Greeks、持仓量和盘口。',why:'没有这些数据时，期权流动性和收益率筛选不可靠。'},
'期权行情数据':{check:'确认能取得 OPRA 报价、Greeks、持仓量和盘口，并区分权限拒绝与临时查询故障。',why:'没有实时期权报价时，不输出候选，也不把超时或限流误判成无权限。'},
'券商登录令牌':{check:'核验 Longbridge OpenAPI 访问令牌是否仍有效。',why:'令牌失效时立即停止下游请求，避免重复刷错并保留上次成功快照。'},
'历史 K 线配额':{check:'核验月度历史 K 线唯一标的配额是否接近或达到 1,000 上限（301607）。',why:'防止异动雷达回填耗尽配额，挤占持仓风控与研究的历史数据。'},
'个股机会数据':{check:'确认能取得美股大笔买入异动、最近逐笔成交和大单资金分布。',why:'缺少任一层时，不能把平台异动复核成可解释的大单买入信号。'}};
function qualityResult(x){if(x.name==='持仓市值对账'&&x.detail)return esc(x.detail);if(x.name==='持仓市值对账'||x.name==='净资产粗对账')return `系统计算 ${n(x.actual)}；券商口径 ${n(x.expected)}；相差 ${n(x.difference)}，允许误差 ${n(x.tolerance)}。`;if(x.name==='分券商持仓对账')return (x.actual||[]).map(v=>`${v.broker}：持仓合计 ${n(v.calculated)}，券商口径 ${n(v.stated)}，相差 ${n(v.difference)}（容差 ${n(v.tolerance)}）`).join('<br>');if(x.name==='券商账户时效')return (x.actual||[]).map(v=>`${v.broker}：${v.status==='ok'?'实时':'缓存'}，数据时间 ${new Date(v.data_as_of).toLocaleString()}`).join('<br>');if(x.name==='汇率覆盖')return x.missing?.length?`缺少这些币种的汇率：${x.missing.join('、')}`:'所有持仓币种都已成功换算。';if(x.name==='数据接口完整性')return x.error_count?`本次有 ${x.error_count} 个接口错误，页面顶部会列出受影响模块。`:'本次所有必要接口均成功返回。';if(x.name==='市场评分层覆盖')return `已取得 ${x.actual}/${x.expected} 个评分维度。`;if(x.name==='利率数据时效')return Object.entries(x.actual||{}).map(([k,v])=>`${({us10y:'10年美债',real10y:'10年实际利率',high_yield_spread:'高收益债利差'})[k]||k}：${v.source}，${v.last_date}，距今 ${v.business_days_old} 个交易日`).join('<br>');if(x.name==='期权行情权限')return x.actual==='ok'?'OPRA OpenAPI 行情、Greeks 和流动性数据可用。':`当前状态：${x.actual||'未知'}。`;if(x.name==='个股机会数据')return x.actual==='ok'?'异动、逐笔成交和大单资金分布已完成采集。':`当前状态：${x.actual||'未知'}。`;if(x.detail)return esc(x.detail);return x.formula||'已完成检查。'}
function renderQualityBase(q){const labels={pass:'正常',warn:'注意',fail:'异常'},overall={pass:['数据可用','所有关键检查通过，可以使用当前数据。'],warn:['谨慎使用','部分数据存在提醒；先看右侧黄色项目，再决定是否使用相关模块。'],fail:['暂勿决策','关键数据异常，不应使用当前结果做投资判断。']};const state=overall[q.status]||['状态未知','请重新刷新数据。'];$('qualityStatus').textContent=state[0];$('qualityStatus').className=`score ${q.status==='pass'?'good':q.status==='fail'?'bad':'warn'}`;$('qualityMeaning').textContent=state[1];$('checks').innerHTML=q.checks.map(x=>{const g=qualityGuide[x.name]||{check:x.formula||'检查该数据是否可用。',why:'避免使用错误或不完整的数据。'};const action=x.status==='pass'?'你不需要处理。':x.status==='warn'?'先刷新一次；如果仍然提醒，只谨慎使用受影响模块。':'停止使用相关结果，修复数据源后再判断。';return `<div class="quality-item"><h4><span class="pill ${x.status}">${labels[x.status]||x.status}</span> ${x.name}</h4><p><b>检查什么：</b>${g.check}</p><p><b>当前结果：</b>${qualityResult(x)}</p><p><b>为什么重要：</b>${g.why}</p><p class="action"><b>你要做什么：</b>${action}</p></div>`}).join('')}
function renderDecisions(x){const action={BUY:'买入/加仓',SELL:'减仓/卖出',WAIT:'暂不操作'};$('decisionStats').innerHTML=`<div class="guide">已记录 <b>${x.count}</b> 笔计划，其中 <b>${x.violation_count}</b> 笔事后标记为没有遵守原计划。${x.average_return_pct==null?'样本还不足以计算计划后的平均涨跌。':`有价格数据的计划，平均变动为 <b>${pct(x.average_return_pct)}</b>。`}这里重点看是否守规，不用一次赚亏判断计划好坏。</div>`;$('decisionRows').innerHTML=x.recent.map(r=>`<tr><td>${r.id}</td><td>${new Date(r.created_at).toLocaleString()}</td><td><b>${r.symbol}</b><br>${action[r.side]||r.side}${r.reference_price?` @ ${n(r.reference_price)}`:''}</td><td>${r.thesis||'—'}</td><td>${r.exit_rule||'—'}</td><td>${r.verdict}<br><span class="sub">情绪：${r.emotion}</span></td><td>${r.followed_rules==null?'尚未复盘':r.followed_rules?`按计划执行${r.notes?`：${r.notes}`:''}`:`未按计划${r.notes?`：${r.notes}`:''}`}</td></tr>`).join('')||empty(7)}
function renderDecisionSymbols(d){const held=new Set(d.normalized.account.positions.map(x=>x.symbol)),symbols=[...new Set([...held,...d.watchlist.quotes.map(x=>x.symbol)])].sort();$('decisionSymbolOptions').innerHTML=symbols.map(s=>`<option value="${s}">${held.has(s)?'当前持仓':'观察列表'}</option>`).join('')}
function decisionRiskReasons(symbol,side){if(side!=='BUY'||!D)return[];return D.risk.warnings.filter(w=>w.level==='high'&&(w.message.includes(symbol)||w.message.includes('保证金')||w.message.includes('风险簇')||w.message.includes('购买力'))).map(w=>w.message)}
function orderStatus(x){return({VarietiesNotReported:'券商未回报最终状态',FilledStatus:'已成交',CanceledStatus:'已撤单',PendingStatus:'处理中'})[x]||x||'—'}
function renderOptionsBase(d){const op=d.options||{status:'degraded',limitations:['旧快照没有新策略数据']},vc=op.value_call_candidates||[],method=op.value_call_method||{},ss=op.straddle_candidates||[],tb=op.tenbagger_candidates||[],income=op.opportunities||[],uni=op.universe||{},stamp=op.captured_at?` · ${new Date(op.captured_at).toLocaleTimeString()}（${ageText(op.captured_at)}）`:'';
const vcPass=vc.filter(x=>x.candidate_pass).length,ssPass=ss.filter(x=>x.candidate_pass).length,tbPass=tb.filter(x=>x.candidate_pass).length;$('optionOverview').innerHTML=`<span class="pill ${op.status==='ok'?'pass':'warn'}">行情${op.status==='ok'?'正常':'降级'}</span><span class="pill ${vcPass?'pass':'warn'}">价值&投资 ${vcPass}/${vc.length}</span><span class="pill ${ssPass?'pass':'warn'}">双买 ${ssPass}/${ss.length}</span><span class="pill">收权利金 ${income.length}</span><span class="pill fail">10x ${tbPass}/${tb.length}</span><span class="sub">扫描 ${uni.contracts_scanned??'—'} 张合约，盘口复核 ${uni.depth_contracts??'—'} 张${stamp}</span>`;
const vcLinks=[...(method.author_profile?[`<a href="${method.author_profile}" target="_blank" rel="noreferrer">参考主页</a>`]:[]),...(method.primary_sources||[]).map((u,i)=>`<a href="${u}" target="_blank" rel="noreferrer">证据${i+1}</a>`)].join(' · ');
$('valueCallStatus').innerHTML=`<span class="pill ${vcPass?'pass':'warn'}">${vcPass} 个进入人工复核</span> ${method.coverage||''}<details class="strategy-details"><summary>查看策略规则与自动化边界</summary><div class="guide" style="margin-top:8px">${(method.author_rules||[]).map((r,i)=>`${i+1}. ${r}`).join('<br>')}<br><b>系统代理：</b>${method.system_proxies||'旧快照未提供'}${vcLinks?'<br>'+vcLinks:''}</div></details>`;$('valueCallRows').innerHTML=vc.map(x=>{const klass=x.execution_ready?'pass':x.candidate_pass?'warn':'fail';return `<tr><td><b>${x.underlying}</b><div class="sub">${x.contract}</div></td><td>${pct(x.drawdown_60d_pct)}<div class="sub">20日 ${pct(x.return_20d_pct)}</div></td><td>${x.expiry}<div class="sub">${x.days} 天 · K ${n(x.strike)} (${pct(x.strike_ratio==null?null:(x.strike_ratio-1)*100)}) · Δ ${n(x.delta,3)}</div></td><td>${n(x.spot)} → ${n(x.break_even)}<div class="sub">需上涨 ${pct(x.break_even_upside_pct)}</div></td><td>${n(x.entry_price)}<div class="sub">最多亏 $${n(x.max_loss_per_contract)}</div></td><td>${pct(x.capital_used_pct)}<div class="sub">Delta杠杆 ${n(x.effective_leverage,2)}×</div></td><td>${pct(x.extrinsic_pct)}<div class="sub">日Theta ${pct(x.theta_cost_daily_pct)}</div></td><td>${n(x.open_interest,0)} / ${x.spread_pct==null?'待开盘':pct(x.spread_pct)}</td><td><span class="pill ${klass}">${x.risk_label}</span><div class="sub">仍须确认基本面未坏且市场误判；正股:期权约 10:1</div></td></tr>`}).join('')||empty(9);
$('straddleStatus').innerHTML=`<span class="pill ${ssPass?'pass':'warn'}">${ssPass} 个结构通过</span> “待催化确认”不是小字提醒：没有到期前事件或波动论据，就不进入决策。`;$('straddleRows').innerHTML=ss.map(x=>{const klass=x.execution_ready?'pass':x.candidate_pass?'warn':'fail';return `<tr><td><b>${x.underlying}</b><div class="sub">C ${x.call_contract}<br>P ${x.put_contract}</div></td><td>${x.expiry}<div class="sub">${x.days} 天 · K ${n(x.strike)}</div></td><td>${n(x.combined_entry)}<div class="sub">最多亏 $${n(x.max_loss_per_pair)}</div></td><td>${n(x.lower_break_even)} / ${n(x.upper_break_even)}</td><td>${pct(x.premium_move_pct)} / ${pct(x.expected_move_pct)}<div class="sub">门槛÷预期 ${n(x.premium_to_expected_move,2)}×</div></td><td>${n(x.net_delta,3)}<div class="sub">${n(x.theta_daily,3)} / 日，${pct(x.theta_cost_daily_pct)}</div></td><td>${pct(x.average_iv==null?null:x.average_iv*100)} / ${pct(x.realized_volatility_20d==null?null:x.realized_volatility_20d*100)}<div class="sub">IV÷实波 ${n(x.iv_rv_ratio,2)}× · ${x.underlying_iv_percentile!=null?`IV分位 ${n(x.underlying_iv_percentile,0)}%`:`分位积累 ${x.iv_history_days||0}/20 天`}</div></td><td>${n(x.minimum_open_interest,0)} / ${x.combined_spread_pct==null?'待开盘':pct(x.combined_spread_pct)}</td><td><span class="pill ${klass}">${x.risk_label}</span><div class="sub">筛选分 ${n(x.structure_score,0)}</div></td></tr>`}).join('')||empty(9);
const researchable=tbPass,executable=tb.filter(x=>x.execution_ready).length;$('tenbaggerStatus').innerHTML=`<span class="pill ${executable?'pass':'warn'}">${researchable} 个研究候选</span> ${executable} 个已有实时盘口。筛选分不代表成功概率。<br>${perfText((d.signal_performance||{}).tenbagger)}`;$('tenbaggerRows').innerHTML=tb.map(x=>{const live=x.price_source==='ask',direction=x.option_right==='C'?'看涨 Call':'看跌 Put',move=x.option_right==='C'?'上涨':'下跌',klass=x.execution_ready?'pass':x.candidate_pass?'warn':'fail';return `<tr><td>${x.contract}<div class="sub">${x.underlying} · 行权 ${n(x.strike)}</div></td><td>${direction}</td><td>${x.expiry}<div class="sub">${x.days} 天</div></td><td>${n(x.spot)} → ${n(x.target_underlying)}</td><td>${n(x.entry_price)}<div class="sub">${live?'实时 Ask':'昨收估算'}</div></td><td>$${n(x.max_loss_per_contract)}</td><td class="negative">需${move} ${pct(x.required_move_pct)}</td><td>${n(x.delta,3)} / ${pct(x.iv==null?null:x.iv*100)}</td><td>${n(x.open_interest,0)} / ${x.spread_pct==null?'待开盘':pct(x.spread_pct)}</td><td><span class="pill ${klass}">${x.risk_label}</span></td></tr>`}).join('')||empty(10);
$('optionStatus').innerHTML=`<span class="pill ${op.status==='ok'?'pass':'warn'}">${op.status==='ok'?'正常':'降级'}</span>${stamp} ${(op.limitations||[]).join(' ')}`;$('optionRows').innerHTML=income.map(x=>`<tr><td>${x.contract}</td><td>${x.strategy==='covered_call'?'备兑 Call':'现金担保 Put'}</td><td>${x.expiry}</td><td>${n(x.strike)}</td><td>${n(x.bid)}/${n(x.ask)}</td><td>${pct(x.spread_pct)}</td><td>${pct(x.iv==null?null:x.iv*100)}</td><td>${n(x.delta,3)}</td><td>${n(x.open_interest,0)}</td><td>${pct(x.annualized_premium_pct)}</td><td>${x.liquidity_pass?'通过':'未通过/缺失'}</td></tr>`).join('')||empty(11)}
function empty(c){return `<tr><td colspan="${c}" class="empty">暂无数据</td></tr>`}
async function load(){try{const r=await fetch('/api/latest',{cache:'no-store'});if(!r.ok)throw Error((await r.json()).error);render(await r.json())}catch(e){$('notice').style.display='block';$('notice').textContent=e.message}}$('backup').onclick=async()=>{const r=await fetch('/api/backup',{method:'POST'}),x=await r.json();alert(x.backup||x.error)};document.querySelectorAll('.tab').forEach(b=>b.onclick=()=>{document.querySelectorAll('.tab').forEach(x=>{x.classList.remove('active');x.setAttribute('aria-selected','false')});document.querySelectorAll('.page').forEach(x=>x.classList.remove('active'));b.classList.add('active');b.setAttribute('aria-selected','true');$(b.dataset.tab).classList.add('active')});
$('autoPrepareDecision').onclick=()=>{if(!D){alert('数据还未加载完成');return}const symbol=$('decisionSymbol').value.trim().toUpperCase();if(!symbol){alert('先选择一个标的');return}$('decisionSymbol').value=symbol;const p=D.normalized.account.positions.find(x=>x.symbol===symbol),q=D.watchlist.quotes.find(x=>x.symbol===symbol),v=D.watchlist.valuation.find(x=>x.symbol===symbol),rm=D.risk.position_metrics.find(x=>x.symbol===symbol),price=Number(q?.last??p?.price),facts=[];if(!p&&!q&&!v){alert('当前快照没有这个标的，请先把它加入观察列表并刷新数据');return}facts.push(`账户最后成功查询：${new Date(D.normalized.account.data_as_of).toLocaleString()}；行情时间以各来源为准`);if(Number.isFinite(price)){$('referencePrice').value=price;facts.push(`现价 ${n(price,3)}`)}if(p)facts.push(`当前持仓 ${n(p.quantity,4)} 股，占净资产 ${pct(p.weight_pct)}，成本价 ${n(p.cost_price,3)}`);else facts.push('当前没有持仓');if(v)facts.push(`PE ${n(v.pe,2)}，PB ${n(v.pb,2)}，年初至今 ${pct(v.ytd_change_rate)}`);if(rm)facts.push(`Beta ${n(rm.beta_spy,2)}，年化波动 ${pct(rm.volatility_pct)}，历史最大回撤 ${pct(rm.max_drawdown_pct)}`);facts.push(`市场环境 ${n(D.market_score.score,1)}/100：${D.market_score.label}`);const riskNotes=D.risk.warnings.filter(w=>w.level==='high'||w.level==='medium').slice(0,4).map(w=>w.message),reasons=decisionRiskReasons(symbol,$('decisionSide').value);if(!$('thesis').value.trim())$('thesis').value=`客观事实：\n- ${facts.join('\n- ')}\n\n我的核心判断：[请补充为什么这些事实形成机会，以及未来哪个指标会验证]`;if(!$('exitText').value.trim())$('exitText').value=`组合风险基线：${riskNotes.join('；')||'当前规则无组合告警'}\n公司级证伪条件：[请补充一个可验证的经营或财务条件]\n价格/仓位处理规则：[请补充何时减仓，以及最多能承受多少损失]`;const s=$('autoDecisionSummary');s.style.display='block';s.innerHTML=`<b>已自动完成：</b>参考价、持仓、估值、波动和组合风险。<br><b>仍需你完成：</b>替换草稿中的方括号，并亲自确认右侧三项。${reasons.length?`<br><span class="bad"><b>新增风险提醒：</b>${reasons.join('；')}</span>`:''}`;$('verdict').textContent=reasons.length?'系统风险规则提醒：当前不适合新增风险；先补全草稿并考虑减仓/等待':'事实已准备：请补全方括号并完成三项确认'};
$('judge').onclick=async()=>{const symbol=$('decisionSymbol').value.trim().toUpperCase(),thesis=$('thesis').value.trim(),exitRule=$('exitText').value.trim();if(!symbol||!thesis||!exitRule){alert('请先填写标的、为什么做，以及什么情况说明自己错了');return}const confirmations=[$('circle').checked,$('exitGate').checked,$('positionGate').checked],ready=confirmations.filter(Boolean).length,draftComplete=!thesis.includes('[')&&!exitRule.includes('['),hard=ready===3&&draftComplete,score=[0,3,5,8][ready],side=$('decisionSide').value,riskReasons=decisionRiskReasons(symbol,side);const verdict=side==='WAIT'?'已记录：暂不操作':riskReasons.length?`风险规则提醒：当前不适合新增风险（${riskReasons.join('；')}）`:!draftComplete?'先不操作：草稿中的方括号还没有补完':hard?'计划完整：可以进入券商端独立确认':'先不操作：还有下单前事项没有确认';$('verdict').textContent=verdict;const payload={symbol,side,hard_gate:hard,soft_score:score,verdict,thesis,exit_rule:exitRule,emotion:$('emotion').value,reference_price:Number($('referencePrice').value)||null};const r=await fetch('/api/decisions',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)}),x=await r.json();if(!r.ok){alert(x.error);return}const q=await fetch('/api/decisions');renderDecisions(await q.json())};$('saveReview').onclick=async()=>{const id=Number($('reviewId').value);if(!id){alert('请从下方表格找到并输入计划 ID');return}const r=await fetch(`/api/decisions/${id}`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({followed_rules:$('followedRules').value==='true',notes:$('reviewNotes').value})}),x=await r.json();if(!r.ok){alert(x.error);return}const q=await fetch('/api/decisions');renderDecisions(await q.json())};
async function monitorResearch(){const b=$('runResearch');try{while(true){const s=await (await fetch('/api/research-status',{cache:'no-store'})).json();if(s.status==='running'){$('researchState').textContent=`正在采集 ${s.symbol} 的资料…`;await new Promise(resolve=>setTimeout(resolve,800));continue}if(s.status==='error')throw Error(s.error);if(s.status==='complete'){const report=await fetch(`/api/research-report?name=${encodeURIComponent(s.report_name)}`);if(!report.ok)throw Error('研报已生成，但预览读取失败');$('reportPreview').textContent=await report.text();$('researchState').textContent=`${s.symbol} 底稿已生成`;$('reportMeta').textContent=`文件：reports/${s.report_name}；采集接口提醒 ${s.errors.length} 项。`;$('codexTask').value=`使用 $longbridge-investment-workbench 完成 ${s.report}：核验最新财报正文，补齐最强多空论据、行业特定估值、证伪条件、监控指标和最终行动判断。只生成研究结论，不下单。`;$('copyResearchTask').disabled=false;break}break}}catch(e){$('researchState').textContent=`生成失败：${e.message}`}finally{b.disabled=false;b.textContent='开始生成'}}
$('runResearch').onclick=async()=>{const symbol=$('researchSymbol').value.trim().toUpperCase();if(!symbol){alert('请输入标的，例如 NVDA.US');return}const b=$('runResearch');b.disabled=true;b.textContent='正在启动…';$('researchState').textContent='正在启动后台采集…';try{const r=await fetch('/api/research',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({symbol})}),x=await r.json();if(!r.ok)throw Error(x.error);monitorResearch()}catch(e){$('researchState').textContent=`无法启动：${e.message}`;b.disabled=false;b.textContent='开始生成'}};$('copyResearchTask').onclick=async()=>{const t=$('codexTask');try{await navigator.clipboard.writeText(t.value);$('copyResearchTask').textContent='已复制';setTimeout(()=>$('copyResearchTask').textContent='复制 Codex 任务',1200)}catch(e){t.focus();t.select();alert('已选中任务文字，请按 ⌘C 复制')}};


function perfText(perf){if(!perf||!perf.total)return'信号追踪：今天起开始积累，满 1/5/20 个交易日后自动回填标的前瞻收益。';
const parts=Object.entries(perf.by_signal||{}).filter(([,v])=>v.fwd5_samples>0).map(([k,v])=>`${k}：${v.fwd5_samples} 个满5日样本，平均 ${v.avg_fwd5_pct>=0?'+':''}${v.avg_fwd5_pct}%，胜率 ${v.win5_rate_pct}%`);
return`信号追踪：累计 ${perf.total} 条${parts.length?'；'+parts.join('；')+'（标的价口径，Put 已按方向修正）':'，收益回填积累中'}。`}

const esc = value => String(value ?? '').replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
const timeText = iso => iso && Number.isFinite(new Date(iso).getTime()) ? new Date(iso).toLocaleString('zh-CN',{hour12:false}) : '未提供';
const statusText = status => ({ok:'查询成功',pass:'正常',cached:'缓存',fallback:'回退缓存',unavailable:'未获取到',degraded:'部分不可用',disabled:'已关闭',ready:'可用',unverified:'尚未验证',unknown:'状态未知',failed:'发送失败',unconfigured:'未配置',warn:'需要复核'})[status] || status || '未知';
let LAST_ACCOUNT_REFRESH_SECONDS=null, ACCOUNT_REFRESHING=false, REFRESH_IN_FLIGHT=null;
let LAST_SYNC_MESSAGE='账户自动同步；页面每 30 秒检查后台是否发布新快照。';
let SNAPSHOT_VERSION=null, SNAPSHOT_CHECK=null;
function ageText(iso){
  if(!iso || !Number.isFinite(new Date(iso).getTime())) return '成功时间未知';
  const mins=Math.max(0,Math.floor((Date.now()-new Date(iso).getTime())/60000));
  return mins<1?'1 分钟内':mins<60?mins+' 分钟前':mins<1440?Math.floor(mins/60)+' 小时前':Math.floor(mins/1440)+' 天前';
}
function installDashboard(){
  $('account').querySelector('.grid').insertAdjacentHTML('afterbegin',
    '<article class="card wide focus-strip"><div><h3>资金最紧的账户</h3><div id="tightAccount">读取中</div></div><div><h3>这次数据是否可用</h3><div id="dataFocus">读取中</div></div><div><h3>现在要核对什么</h3><div id="todayTasks">读取中</div></div></article>');
  $('brokerAccounts').className='broker-grid';
  $('brokerAccounts').parentElement.insertAdjacentHTML('beforeend','<div class="pnl-summary" id="pnlSummary"></div>');
  $('quality').querySelector('.grid').insertAdjacentHTML('afterbegin',
    '<article class="card wide"><h2>每个模块更新了什么</h2><div class="guide">成功查询时间不等于交易所行情时间。未提供的行情时间会标为未知；使用缓存时保留原始时间。</div><div class="scroll"><table><thead><tr><th>模块</th><th>状态</th><th>数据日期 / 行情时间</th><th>最后成功查询</th><th>最近尝试</th><th>包含内容</th></tr></thead><tbody id="syncTable"></tbody></table></div><div id="notificationHealth" class="guide"></div></article>');
  document.querySelector('.tabs').insertAdjacentHTML('afterend','<div class="sync-message" id="syncMessage" role="status" aria-live="polite"></div>');
  $('decision').querySelector('.grid').insertAdjacentHTML('afterbegin','<article class="card wide"><h3>从当前持仓开始复核</h3><div id="decisionShortcuts" class="toolbar"></div><div class="sub">只准备草稿，不保存、不勾选主观确认、不下单。</div></article>');
  $('navWindow').onchange=()=>{if(D){renderNav(D);if(typeof renderTrustAndFocus==='function')renderTrustAndFocus(D);}};
  $('navReference').onchange=()=>{if(D){renderNav(D);if(typeof renderTrustAndFocus==='function')renderTrustAndFocus(D);}};
}
function goTab(name){
  document.querySelector('.tab[data-tab="'+name+'"]')?.click();
}
function prepareHolding(symbol){
  goTab('decision');
  $('decisionSymbol').value=symbol;
  $('decisionSide').value='WAIT';
  // Preserve a user's unsaved draft instead of silently overwriting it.
  if($('thesis').value.trim() || $('exitText').value.trim()){
    $('autoDecisionSummary').style.display='block';
    $('autoDecisionSummary').textContent='已选择 '+symbol+'；已有草稿已保留。确认内容属于该标的后再保存，或清空文本后点击自动准备。';
    return;
  }
  $('autoPrepareDecision').click();
}
function render(d){
  renderLegacy(d);
  renderAccount(d);
  renderRiskDetails(d);
  renderSync(d);
  renderOptions(d);
  updateStamp();
}
function renderAccount(d){
  const a=d.normalized.account,brokers=a.broker_accounts||[],r=d.risk;
  $('base').textContent=a.base_currency+' · '+[...new Set(brokers.map(b=>b.broker))].join(' + ');
  $('brokerAccounts').innerHTML=brokers.map(b=>{
    const atRisk=(b.buy_power!=null&&b.buy_power<0)||(b.initial_margin_gap||0)>0;
    const label=b.broker+(brokers.filter(x=>x.broker===b.broker).length>1?' · '+b.account_key.slice(-4):'');
    return '<section class="broker-card '+(atRisk?'at-risk':'')+'"><h4>'+esc(label)+' <span class="pill '+(b.status==='ok'?'pass':'warn')+'">'+statusText(b.status)+'</span></h4><dl>'+
      [['净资产',b.net_assets],['现金',b.cash],['本账户购买力',b.buy_power],['初始保证金缺口',b.initial_margin_gap],['维持保证金余量',b.maintenance_surplus]].map(([name,value])=>'<dt>'+name+'</dt><dd class="'+(value!=null&&((name==='初始保证金缺口'&&value>0)||(name!=='初始保证金缺口'&&value<0))?'negative':'')+'">'+n(value)+'</dd>').join('')+
      '<dt>维持保证金缓冲</dt><dd>'+pct(b.margin_buffer_pct)+'</dd></dl><div class="sub">最后成功查询 '+timeText(b.data_as_of)+'<br>金额已折算 '+esc(a.base_currency)+'；不能与其他账户互相抵充</div></section>';
  }).join('');
  const unquoted=a.unquoted_positions||[];
  const knownOnly=a.position_pnl==null&&valid(a.known_position_pnl)&&unquoted.length>0;
  const shownPnl=knownOnly?a.known_position_pnl:(a.position_pnl??a.total_pnl);
  $('pnlSummary').innerHTML='<b>'+(knownOnly?'已报价持仓盈亏合计：':'持仓盈亏合计：')+'<span class="'+(valid(shownPnl)?(shownPnl<0?'negative':'positive'):'')+'">'+sign(shownPnl)+'</span> '+esc(a.base_currency)+'</b>'+(knownOnly?' <span class="pill warn">不含 '+unquoted.length+' 个无实时报价期权</span>':'')+'<div class="sub">按各券商持仓成本口径合计。富途为摊薄成本，长桥为持仓接口成本；不等同统一平均成本未实现盈亏。</div><details><summary>查看其他盈亏口径</summary><div class="metric-inline">平均成本未实现盈亏：'+sign(a.unrealized_pnl_average)+' · 已实现盈亏：'+sign(a.realized_pnl)+'<br>“—”表示未获取到，不按零计算。今日盈亏含长桥账户值和富途当前持仓值；已清仓的富途当日盈亏可能未包含。</div></details>';
  $('todayPnl').parentElement.querySelector('h3').textContent='今日盈亏（部分口径）';
  const optByKey=new Map((r.options||[]).map(o=>[(o.account_key||'')+':'+o.symbol,o]));
  $('positions').innerHTML=a.positions.map(x=>{
    const pnl=x.position_pnl_base??x.unrealized_pnl_base,pnlClass=valid(pnl)?(pnl<0?'negative':'positive'):'';
    const opt=optByKey.get((x.account_key||'')+':'+x.symbol);
    const unquotedOpt=x.valuation_status==='unquoted_option',adjOpt=x.valuation_status==='multiplier_adjusted';
    const typeSub=(x.position_side==='SHORT'?'空头':'多头')+(opt?' · '+opt.days_to_expiry+' 天到期':'');
    const priceCell=unquotedOpt?'<span class="pill warn">无实时报价</span><div class="sub">暂不计市值与浮亏</div>':n(x.price,4)+'<div class="sub">'+(adjOpt?'已按合约乘数 '+(x.option?.multiplier||100)+' 校正':'行情时间：'+timeText(x.quote_at))+'</div>';
    const mvCell=unquotedOpt?'—<div class="sub">成本总额 '+n(x.cost_value_base)+'</div>':n(x.market_value_base);
    return '<tr><td>'+esc(x.broker)+'</td><td><b>'+esc(x.symbol)+'</b><br><button class="ghost table-action" data-review="'+esc(x.symbol)+'">复核计划</button></td><td>'+(x.asset_type==='option'?'期权':'股票')+'<div class="sub'+(opt?.expiry_warning?' negative':'')+'">'+esc(typeSub)+'</div></td><td>'+n(x.quantity,4)+'</td><td>'+n(x.cost_price,3)+'<div class="sub">'+esc(x.cost_basis||'券商成本')+'</div></td><td>'+priceCell+'</td><td class="'+pnlClass+'">'+sign(pnl)+'</td><td class="'+pnlClass+'">'+pct(x.pnl_pct)+'</td><td>'+mvCell+'</td><td>'+pct(x.weight_pct)+'</td><td>'+esc(x.currency)+'</td></tr>';
  }).join('')||empty(11);
  document.querySelectorAll('[data-review]').forEach(b=>b.onclick=()=>prepareHolding(b.dataset.review));
  $('orderDetails').querySelector('summary').textContent='今日订单（长桥·只读） · '+a.orders.length+' 笔'+(!a.orders.length?'，点击展开':'');
  const tight=[...brokers].sort((x,y)=>(x.buy_power<0?-1:0)-(y.buy_power<0?-1:0)||(x.margin_buffer_pct??Infinity)-(y.margin_buffer_pct??Infinity))[0];
  $('tightAccount').innerHTML=tight?'<p><b>'+esc(tight.broker)+'</b> · 购买力 <span class="'+(tight.buy_power<0?'negative':'')+'">'+n(tight.buy_power)+'</span></p><div class="sub">初始保证金缺口 '+n(tight.initial_margin_gap)+'；维持保证金缓冲 '+pct(tight.margin_buffer_pct)+'</div>':'账户信息未获取到';
  const stale=brokers.filter(b=>b.status!=='ok');
  $('dataFocus').innerHTML='<p>'+(stale.length?esc(stale.map(b=>b.broker).join('、'))+'正在使用缓存或不可用':'账户查询已完成；不代表参考价为实时行情')+'</p><div class="sub">最旧账户成功时间：'+timeText(a.data_as_of)+'</div><button class="ghost" id="showQuality">查看数据详情</button>';
  $('showQuality').onclick=()=>goTab('quality');
  const tasks=[];
  if(brokers.some(b=>(b.initial_margin_gap||0)>0||b.buy_power<0))tasks.push('核对资金最紧账户的购买力与保证金');
  if((d.options||{}).status!=='ok')tasks.push('期权无法筛选：核对 OpenAPI 行情权限');
  if(['failed','unconfigured','unverified','unknown'].includes((d.alerts||{}).status))tasks.push('外部通知'+statusText(d.alerts.status)+'：看板内提醒仍有效');
  if(stale.length)tasks.push('账户使用缓存：恢复连接后刷新账户');
  if(!tasks.length&&r.warnings.length)tasks.push(r.warnings[0].message);
  if(!tasks.length)tasks.push('当前规则无紧急告警，可继续复核持仓逻辑');
  $('todayTasks').innerHTML=tasks.slice(0,3).map(text=>'<div class="todo">'+esc(text)+'</div>').join('');
  $('decisionShortcuts').innerHTML=a.positions.map(x=>'<button class="ghost" data-symbol="'+esc(x.symbol)+'">'+esc(x.symbol)+' · 暂不操作 / 复核</button>').join('')||'<span class="sub">当前无持仓，可从观察列表选择标的。</span>';
  $('decisionShortcuts').querySelectorAll('button').forEach(b=>b.onclick=()=>prepareHolding(b.dataset.symbol));
  const urgent=r.warnings.filter(w=>w.level==='high');
  $('riskBanner').style.display=urgent.length?'block':'none';
  $('riskBanner').innerHTML=urgent.length?'<strong>有 '+urgent.length+' 项风险需要复核</strong>'+urgent.slice(0,2).map(x=>esc(x.message)).join('；')+'。详细金额见各账户卡片。':'';
}
function renderRiskDetails(d){
  const r=d.risk;
  $('warnings').innerHTML=r.warnings.map(w=>'<div class="row"><span class="pill '+w.level+'">'+(w.level==='high'?'优先复核':'持续观察')+'</span> '+esc(w.message)+'</div>').join('')||'<div class="empty">当前规则无告警</div>';
  $('clusters').innerHTML=(r.risk_factors||r.clusters.map(x=>({name:x.cluster,weight_pct:x.weight_pct}))).map(x=>'<div class="row">'+esc(x.name)+'<strong>'+pct(x.weight_pct)+'</strong></div>').join('')+'<div class="sub">多标签可能重叠，不能相加当成总仓位；权重以净资产为分母，融资时可超过 100%。</div>';
  $('stresses').innerHTML=r.stress_tests.map(s=>'<details class="scenario"><summary><span>'+esc(s.name)+'</span><b class="negative">'+(s.status==='partial'?'期权影响未知，结果不完整':sign(s.estimated_pnl)+' / '+pct(s.estimated_nav_change_pct))+'</b></summary><small>'+esc(s.assumption)+'</small><table><thead><tr><th>账户</th><th>冲击后净资产</th><th>冲击后保证金余量</th></tr></thead><tbody>'+(s.broker_impacts||[]).map(b=>'<tr><td>'+esc(b.broker)+'</td><td>'+n(b.net_assets_after)+'</td><td class="'+(b.maintenance_surplus_after<0?'negative':'')+'">'+n(b.maintenance_surplus_after)+'</td></tr>').join('')+'</tbody></table></details>').join('');
}
function renderSync(d){
  $('syncMessage').textContent=LAST_SYNC_MESSAGE;
  $('syncTable').innerHTML=(d.sync_summary||[]).map(x=>'<tr><td>'+esc(x.name)+'</td><td>'+statusText(x.status)+'</td><td>'+esc(x.data_at||'未提供')+'</td><td>'+timeText(x.last_success_at)+'</td><td>'+timeText(x.attempted_at)+'</td><td>'+esc(x.detail)+'</td></tr>').join('')||empty(6);
  const a=d.alerts||{};
  $('notificationHealth').innerHTML='<b>通知状态：'+esc(statusText(a.status||(a.enabled?'unknown':'disabled')))+'</b> · 待发送 '+n(a.pending??0,0)+' 条 · 最近成功发送 '+timeText(a.last_success_at)+'<br>'+esc(a.error||'看板内风险提醒始终可见；不以“文件已更新”推断通知发送成功。');
}
function renderOptions(d){
  renderOptionsBase(d);
  const op=d.options||{};
  if(op.status==='ok')return;
  const expiry=(d.quality.checks||[]).find(x=>x.name==='OPRA 权限有效期');
  const detail=op.status==='disabled'?'当前已关闭期权筛选。':'本轮无法完成期权筛选；空列表不代表没有机会。';
  const reason=esc((op.limitations||[]).join(' '));
  const denied=op.quote_status?.error_code==='301604';
  const guidance=denied?'已确认接口拒绝报价权限；仅 App 的 OPRA 订阅不等于 OpenAPI 权限。':'查询未完成；按上方失败原因等待重试或检查连接，不据此判断需要续订。';
  $('optionOverview').innerHTML='<div class="guide"><b>'+detail+'</b><br>'+reason+(expiry?'<br>配置记录的有效期：'+esc(expiry.actual)+'（仅作提醒，实际以接口权限为准）':'')+'<br>'+guidance+' 不会购买权限或下单。<button class="ghost" id="verifyOptions">重新核验期权数据</button></div>';
  $('verifyOptions').onclick=()=>runRefresh('full',true);
  for(const id of ['valueCallStatus','straddleStatus','tenbaggerStatus','optionStatus'])$(id).innerHTML='<span class="pill warn">无法筛选</span> '+reason;
  for(const [id,cols] of [['valueCallRows',9],['straddleRows',9],['tenbaggerRows',10],['optionRows',11]])$(id).innerHTML='<tr><td colspan="'+cols+'" class="empty">数据未获取到，暂不提供候选结论。</td></tr>';
}
function renderQuality(q){
  renderQualityBase({...q,checks:[]});
  const item=x=>{
    const guide=qualityGuide[x.name]||{check:x.formula||'核验相关数据。',why:'避免错误数据影响判断。'};
    let result=qualityResult(x),action=x.status==='pass'?'无需处理。':'查看来源与时间，恢复受影响数据后再使用该模块。';
    if(x.name==='持仓盈亏对账')result=x.detail?esc(x.detail):'持仓合计 '+n(x.actual)+'；账户合计 '+n(x.expected)+'；差额 '+n(x.difference)+'。';
    if(x.name==='OPRA 权限有效期'){result=esc(x.actual)+'。这是本地记录，实际权限以查询结果为准。';action='核对 Longbridge OpenAPI 行情订阅；续订后在期权页重新核验，不是反复刷新网页。';}
    if(['期权行情权限','期权行情数据'].includes(x.name)){if(x.detail)result=esc(x.detail);if(x.status!=='pass')action='去期权页查看具体失败原因及重试时间；临时查询失败不代表无权限。';}
    if(x.name==='券商登录令牌'){if(x.detail)result=esc(x.detail);action='在本机重新登录 Longbridge CLI 刷新访问令牌，然后点击手动刷新。';}
    if(x.name==='历史 K 线配额'){if(x.detail)result=esc(x.detail);action=x.status==='pass'?'已自动预留配额，无需处理。':'本月历史 K 线配额已满，信号回填已自动暂停至下月重置。';}
    if(x.name==='券商账户时效')result=(x.actual||[]).map(b=>esc(b.broker)+'：'+statusText(b.status)+'，最后成功查询 '+timeText(b.data_as_of)).join('<br>')+'<br>查询成功不保证行情为实时。';
    if(x.name==='持仓盈亏对账'&&x.status!=='pass')action='按账户与持仓逐项对账，缺失字段显示未知，不通过凑数消除差额。';
    return '<article class="quality-item '+x.status+'"><h4><span class="pill '+x.status+'">'+({pass:'正常',warn:'注意',fail:'异常'})[x.status]+'</span> '+esc(x.name)+'</h4><p><b>当前结果：</b>'+result+'</p><p class="action"><b>你要做什么：</b>'+action+'</p><details><summary>为什么检查这一项</summary><p>'+esc(guide.check)+'</p><p>'+esc(guide.why)+'</p></details></article>';
  };
  const issues=q.checks.filter(x=>x.status!=='pass'),passed=q.checks.filter(x=>x.status==='pass');
  $('checks').innerHTML=issues.map(item).join('')+'<details><summary>已通过 '+passed.length+' 项检查，点击查看</summary>'+passed.map(item).join('')+'</details>';
}
function renderNav(d){
  const h=d.nav_history||{},p=(h.points||[]).filter(x=>valid(x.net_assets)),ref=$('navReference').checked?(h.reference_points||[]).filter(x=>valid(x.net_assets)):[],all=[...p,...ref];
  if(!all.length){$('navStats').textContent='暂无符合条件的净值记录；缺失或缓存账户不写入新净值点。';$('navChart').innerHTML='';return;}
  const dates=all.map(x=>Date.parse(x.day+'T00:00:00Z')),year=$('navWindow').value==='year';
  let start=year?Date.parse(h.window_start+'T00:00:00Z'):Math.min(...dates),end=year?Date.parse(h.window_end+'T00:00:00Z'):Math.max(...dates);
  if(start===end){start-=43200000;end+=43200000;}
  const values=all.map(x=>Number(x.net_assets)),min=Math.min(...values),max=Math.max(...values),pad=(max-min)*0.12||Math.max(1,Math.abs(max)*.02),lo=min-pad,hi=max+pad;
  const x=row=>75+(Date.parse(row.day+'T00:00:00Z')-start)/(end-start)*805,y=row=>175-(row.net_assets-lo)/(hi-lo)*160;
  const line=(rows,color,dash)=>rows.length>1?'<polyline points="'+rows.map(row=>x(row).toFixed(1)+','+y(row).toFixed(1)).join(' ')+'" fill="none" stroke="'+color+'" stroke-width="2.5" '+(dash?'stroke-dasharray="5 4"':'')+'/>':'';
  let markup=[lo,(lo+hi)/2,hi].map(value=>{const yy=y({net_assets:value});return '<line x1="75" x2="880" y1="'+yy+'" y2="'+yy+'" stroke="#d8d6cc"/><text x="68" y="'+(yy+4)+'" text-anchor="end" font-size="12" fill="#69716d">'+n(value,0)+'</text>';}).join('');
  markup+=line(ref,'#919993',true)+line(p,'#23505d',false)+p.map(row=>'<circle cx="'+x(row)+'" cy="'+y(row)+'" r="3" fill="#23505d"><title>'+row.day+' · '+n(row.net_assets)+'</title></circle>').join('');
  markup+='<text x="75" y="200" font-size="12">'+new Date(start).toISOString().slice(0,10)+'</text><text x="880" y="200" text-anchor="end" font-size="12">'+new Date(end).toISOString().slice(0,10)+'</text>';
  $('navChart').innerHTML=markup;
  const first=p[0]?.net_assets,last=p[p.length-1]?.net_assets,change=p.length>1&&first>0?(last/first-1)*100:null;
  $('navStats').innerHTML=esc(h.series_scope||'账户')+' · 实际记录 '+(h.observed_start||p[0]?.day||'—')+' → '+(h.observed_end||p[p.length-1]?.day||'—')+' · '+p.length+' 日<br>净资产变化 '+pct(change)+' · 净资产峰值回撤 '+pct(h.current_drawdown_pct)+'（均包含出入金影响）<br><b>投资收益率未计算：缺少完整出入金与划转记录。</b> 已排除 '+(h.excluded_count||0)+' 条不完整或回退快照；一年视图不会补造历史。'+(ref.length?'<br>'+esc(h.reference_note):'');
}
function updateStamp(){
  if(!D)return;
  const a=D.normalized.account;
  $('stamp').textContent='账户最后成功查询 '+ageText(a.data_as_of)+' · 市场 / 策略上次运行 '+ageText(D.generated_at)+(ACCOUNT_REFRESHING?' · 正在同步…':'')+' · '+(D.quality.status==='pass'?'数据检查通过':'部分数据需复核');
}
async function api(url,options={},timeout=10000){
  const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),timeout);
  try{
    const response=await fetch(url,{...options,cache:'no-store',signal:controller.signal});
    const result=await response.json();
    if(!response.ok)throw Error(result.error||'请求失败');
    return result;
  }catch(e){if(e.name==='AbortError')throw Error('请求超时，保留最后成功快照');throw e;}
  finally{clearTimeout(timer);}
}
async function load(){
  try{
    const data=await api('/api/latest');
    render(data);SNAPSHOT_VERSION=data.snapshot_version||null;
    if(typeof loadPerformance==='function')await loadPerformance();
    return true;
  }catch(e){$('notice').style.display='block';$('notice').textContent='读取快照失败：'+e.message;return false;}
}
async function checkPublishedSnapshot(){
  if(location.protocol==='file:'||document.visibilityState==='hidden'||ACCOUNT_REFRESHING||SNAPSHOT_CHECK)return;
  SNAPSHOT_CHECK=(async()=>{
    try{
      const current=await api('/api/snapshot-version');
      if(typeof renderBackupStatus==='function'&&current.backup)renderBackupStatus(current.backup);
      if(current.version!==SNAPSHOT_VERSION){
        if(await load()){
          if(typeof loadLibrary==='function')await loadLibrary();
          if(D&&typeof renderTrustAndFocus==='function')renderTrustAndFocus(D);
          LAST_SYNC_MESSAGE='已载入后台新快照；未保存的草稿已保留。';$('syncMessage').textContent=LAST_SYNC_MESSAGE;
        }
      }
    }catch(e){$('syncMessage').textContent='自动检查暂未完成：'+e.message+'；保留最后成功快照。';}
    finally{SNAPSHOT_CHECK=null;}
  })();
  return SNAPSHOT_CHECK;
}
async function waitForJob(job){
  const end=Date.now()+215000;
  while(Date.now()<end){
    const state=await api('/api/refresh-job?id='+encodeURIComponent(job.job_id));
    if(['complete','degraded'].includes(state.status))return state;
    if(['error','timeout','interrupted','not_found'].includes(state.status))throw Error(state.error||'刷新任务已结束或不存在');
    LAST_SYNC_MESSAGE=(state.status==='queued'?'正在等待账户同步完成，随后执行全量刷新。':(state.kind==='full'?'全量':'账户')+'同步中…')+'任务结果会自动载入，旧快照仍可查看。';
    $('syncMessage').textContent=LAST_SYNC_MESSAGE;
    await new Promise(resolve=>setTimeout(resolve,350));
  }
  throw Error('等待更新已超时，保留最后成功快照；可稍后重试');
}
async function runRefresh(kind='quick',verifyOptions=false){
  if(REFRESH_IN_FLIGHT)return REFRESH_IN_FLIGHT;
  if(location.protocol==='file:'){LAST_SYNC_MESSAGE='静态快照无法刷新，请打开 http://127.0.0.1:8765/';$('syncMessage').textContent=LAST_SYNC_MESSAGE;return;}
  const started=performance.now();
  ACCOUNT_REFRESHING=true;$('reload').disabled=true;$('refresh').disabled=true;updateStamp();
  REFRESH_IN_FLIGHT=(async()=>{
    try{
      const job=await api('/api/'+(kind==='full'?'refresh':'quick-refresh')+(verifyOptions?'?verify_options=1':''),{method:'POST'});
      const result=await waitForJob(job);
      await load();
      const seconds=((performance.now()-started)/1000).toFixed(1);
      const fallback=(D?.normalized.account.broker_accounts||[]).filter(x=>x.status!=='ok').map(x=>x.broker);
      LAST_SYNC_MESSAGE=(result.kind==='full'?'全量任务已结束':'账户同步已结束')+' · '+seconds+' 秒。'+(fallback.length?fallback.join('、')+'未成功更新，保留原时间缓存。':'账户已载入本次查询结果。')+(result.kind==='quick'?' 市场、FRED、个股机会与期权仍为上次全量结果。':' 各模块是否成功请看数据详情。');
      if(result.status==='degraded')LAST_SYNC_MESSAGE+=' 部分接口失败，不代表所有数据已更新。';
    }catch(e){LAST_SYNC_MESSAGE='同步未完成：'+e.message+'。页面保留最后成功快照。';}
    finally{
      ACCOUNT_REFRESHING=false;REFRESH_IN_FLIGHT=null;$('reload').disabled=false;$('refresh').disabled=false;
      $('reload').textContent='刷新账户';$('refresh').textContent='全量刷新';$('syncMessage').textContent=LAST_SYNC_MESSAGE;updateStamp();
    }
  })();
  return REFRESH_IN_FLIGHT;
}
function quickAccountRefresh(){return runRefresh('quick');}
installDashboard();
$('reload').onclick=()=>runRefresh('quick');
$('refresh').onclick=()=>runRefresh('full');
setInterval(()=>{updateStamp();checkPublishedSnapshot();},30000);
document.addEventListener('visibilitychange',()=>{if(document.visibilityState!=='hidden')checkPublishedSnapshot();});
window.addEventListener('focus',()=>checkPublishedSnapshot());
if(location.protocol==='file:'){
  if(window.WORKBENCH_DATA)render(window.WORKBENCH_DATA);
  LAST_SYNC_MESSAGE='静态只读快照；同步数据请打开 http://127.0.0.1:8765/';$('syncMessage').textContent=LAST_SYNC_MESSAGE;
}else{
  if(window.WORKBENCH_DATA)render(window.WORKBENCH_DATA);
  load().then(()=>runRefresh('quick'));
  monitorResearch();
}
