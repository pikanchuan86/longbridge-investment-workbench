/* v4: trusted observations, symbol-scoped drafts, research and review workflow. */
let RESEARCH_LIBRARY={reports:[],cards:[]}, ACTIVE_DRAFT_SYMBOL='', FLOW_PREVIEW=null, PREVIOUS_VIEW=null;
let WORKSPACE_SYMBOL='', WORKSPACE_DIRTY=false, FLOW_INSPECT=null, FLOW_MAPPING_ACTIVE=false;
const FLOW_MAP_FIELDS=[
  ['occurred_at','时间列（occurred_at）'],['flow_type','类型/摘要列（flow_type）'],
  ['amount','金额列（amount）'],['currency','币种列（currency）'],
  ['source_id','流水号列（source_id）'],['account_key','账户列（account_key）'],
  ['transfer_id','划转号列（transfer_id）'],['fx_rate_to_base','汇率列（fx_rate_to_base）']
];
const DRAFT_FIELDS=['thesis','exitText','referencePrice','decisionSide','emotion','decisionReport','decisionMetrics','decisionDue'];
const CONFIRM_IDS=['circle','exitGate','positionGate'];
const CARD_ACTION_OPTIONS='<option value="WAIT">观察 / 暂不操作</option><option value="RESEARCH">研究中</option><option value="REVIEW">需要复核</option><option value="INVALIDATED">理由已证伪</option>';
const canonicalSymbol=v=>{const s=String(v||'').trim().toUpperCase();return /^\d+\.HK$/.test(s)?(s.slice(0,-3).replace(/^0+(?=\d)/,'')+'.HK'):s;};
const postJson=(url,body,timeout)=>api(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)},timeout);
const resetConfirmations=()=>{for(const id of CONFIRM_IDS)$(id).checked=false;};

let DECISION_DRAFTS={};
try{DECISION_DRAFTS=JSON.parse(localStorage.getItem('workbench.decisionDrafts.v4')||'{}');}catch(e){}
const legacyRender=render, legacyPrepare=$('autoPrepareDecision').onclick;

function rememberDraft(){
  if(!ACTIVE_DRAFT_SYMBOL)return;
  DECISION_DRAFTS[ACTIVE_DRAFT_SYMBOL]=Object.fromEntries(DRAFT_FIELDS.map(id=>[id,$(id).value]));
  try{localStorage.setItem('workbench.decisionDrafts.v4',JSON.stringify(DECISION_DRAFTS));}catch(e){}
}
function switchDraft(symbol,prepare=false){
  symbol=canonicalSymbol(symbol);
  if(symbol!==ACTIVE_DRAFT_SYMBOL){
    rememberDraft();ACTIVE_DRAFT_SYMBOL=symbol;
    const draft=DECISION_DRAFTS[symbol]||{};
    for(const id of DRAFT_FIELDS)$(id).value=draft[id]||({decisionSide:'WAIT',emotion:'平静'})[id]||'';
    resetConfirmations();
    $('autoDecisionSummary').style.display='none';
    $('verdict').textContent='当前草稿：'+symbol+' · 主观确认需重新检查';
  }
  $('decisionSymbol').value=symbol;
  if(prepare&&!$('thesis').value.trim()&&!$('exitText').value.trim())legacyPrepare();
  rememberDraft();
}
prepareHolding=function(symbol){goTab('decision');switchDraft(symbol,true);};

function installV4(){
  document.title='Longbridge × Codex Workbench v4';
  $('decisionSymbol').onchange=()=>switchDraft($('decisionSymbol').value,true);
  $('exitText').insertAdjacentHTML('afterend','<label>关联研报</label><input id="decisionReport" readonly placeholder="从研究库选择，可不关联"><label>监控指标、阈值与频率</label><textarea id="decisionMetrics" placeholder="例如：每季核对毛利率；低于指定阈值即复核投资理由"></textarea><label>下次复盘日期</label><input type="date" id="decisionDue">');
  for(const id of DRAFT_FIELDS)$(id).addEventListener('input',rememberDraft);
  $('autoPrepareDecision').onclick=()=>{switchDraft($('decisionSymbol').value);legacyPrepare();rememberDraft();};
  $('judge').onclick=savePlanV4;
  $('research').querySelector('.grid').insertAdjacentHTML('afterbegin',`<article class="card wide"><h2>研究库 → 投资理由 → 复盘</h2><div class="toolbar"><input id="reportSearch" placeholder="搜索标的或报告标题" aria-label="搜索研究库"><button class="ghost" id="reloadLibrary">刷新研究库</button></div><div id="libraryState" class="sub">正在读取已有报告…</div><div class="scroll"><table><thead><tr><th>标的 / 报告</th><th>生成日期</th><th>正文与时效</th><th>操作</th></tr></thead><tbody id="libraryRows"></tbody></table></div></article><article class="card wide"><h2>当前投资理由卡</h2><div class="guide">把研报中的判断整理成可检查的条件。这里只保存你的研究与计划，不自动认定财报已核验，也不下单。</div><div class="form-grid"><div><label>标的</label><input id="cardSymbol" placeholder="NIO.US"></div><div><label>关联报告</label><input id="cardReport" readonly></div><div><label>当前状态</label><select id="cardAction">${CARD_ACTION_OPTIONS}</select></div><div><label>下次复核日期</label><input type="date" id="cardDue"></div></div><label>当前投资理由</label><textarea id="cardThesis"></textarea><label>什么情况说明理由不再成立</label><textarea id="cardFalsification"></textarea><label>监控指标（数值阈值＋数据来源＋检查频率）</label><textarea id="cardMetrics"></textarea><details><summary>财报人工核验记录（可暂不填）</summary><label>核验日期</label><input type="date" id="cardFilingDate"><label>原始财报链接</label><input id="cardFilingSource" placeholder="https://…"></details><div class="toolbar"><button id="saveCard">保存理由卡</button><button class="ghost" id="cardToPlan">采用理由卡准备计划</button><span id="cardStatus" role="status"></span></div><div id="cardList" class="toolbar"></div></article>`);
  $('reportSearch').oninput=renderLibrary;$('reloadLibrary').onclick=loadLibrary;
  $('cardSymbol').onchange=()=>selectCard($('cardSymbol').value.trim().toUpperCase());
  $('saveCard').onclick=saveResearchCard;$('cardToPlan').onclick=cardToPlan;
  $('orderDetails').parentElement.insertAdjacentHTML('beforebegin','<article class="card wide" id="holdingWorkspaceCard"><h3>持仓单标的复盘工作区</h3><div class="sub">把当前持仓风险、期权到期提醒、最新研报与理由卡合在一处；后台刷新时不会覆盖未保存的编辑。</div><div id="workspaceTabs" class="toolbar workspace-tabs"></div><div id="holdingWorkspace"><div class="sub">正在读取当前持仓…</div></div></article>');
  $('account').querySelector('.grid').insertAdjacentHTML('beforeend',`<article class="card wide"><h3>投资收益与资金流水</h3><div id="performanceSummary" class="guide">正在读取资金流水状态…</div><details class="flow-import"><summary>导入资金流水 / 补齐收益计算（支持 CSV 文件与列映射）</summary><div class="guide">支持直接选择券商导出的 CSV/TSV 文件（自动识别中文/英文表头）或粘贴标准字段。正数为流入，负数为流出；内部划转需相同 transfer_id 的两条相反金额记录。预览不会写入数据。</div><p class="sub">账户标识：<span id="flowAccounts"></span></p><div class="toolbar flow-file-bar"><input type="file" id="flowFile" accept=".csv,.tsv,.txt,text/csv" aria-label="选择资金流水 CSV 文件"><button class="ghost" id="inspectFlows">识别表头与列映射</button><button class="ghost" id="clearFlowMapping" style="display:none">切换回标准字段模式</button><span id="flowFileStatus" class="sub"></span></div><div id="flowMapper" class="flow-mapper" style="display:none"><div class="sub">已识别表头，请核对列映射与默认口径（无对应列可留空）：</div><div id="flowMapFields" class="form-grid"></div><div class="form-grid"><div><label>默认账户（CSV 无账户列时使用）</label><select id="flowDefaultAccount"></select></div><div><label>默认币种（CSV 无币种列时使用）</label><input id="flowDefaultCurrency" placeholder="USD"></div><div><label>导出时区（仅用于无时区日期/时间）</label><select id="flowTimezone"><option value="+08:00">+08:00（北京/香港）</option><option value="UTC">UTC</option><option value="-05:00">-05:00（美东冬令）</option><option value="-04:00">-04:00（美东夏令）</option><option value="">不自动补时区（仅接受 ISO 带时区）</option></select></div><div><label>辅助处理</label><label class="inline-check"><input id="flowNormalizeSigns" type="checkbox" checked>将出金/费用的正数金额规范为负数</label><label class="inline-check"><input id="flowAutoSourceId" type="checkbox" checked>无流水号列时生成稳定去重指纹</label></div></div></div><p class="sub"><a href="/api/cash-flow-template" download="cash-flow-template.csv">下载空白 CSV 模板</a> · flow_type：deposit 入金 / withdrawal 出金 / internal_transfer 内部划转 / dividend 股息 / interest 利息 / fee 费用 / trade 交易。金额带正负号；非基准币需填历史换算率。source_id 使用券商原始流水号，不要每次重造。</p><label>CSV 内容</label><textarea id="flowCsv" rows="7" placeholder="source_id,account_key,occurred_at,currency,amount,flow_type,transfer_id,fx_rate_to_base"></textarea><div class="form-grid"><div><label>完整流水起始日期</label><input type="date" id="flowStart"><div class="sub">覆盖日期按 UTC 整日；标准模式时间需带时区，列映射模式可指定导出时区。</div></div><div><label>完整流水截止日期</label><input type="date" id="flowEnd"></div></div><label class="inline-check"><input id="flowComplete" type="checkbox">我确认上述区间覆盖当前所有账户的完整流水（包括无出入金的情况）</label><div class="toolbar"><button class="ghost" id="previewFlows">校验并预览</button><button id="commitFlows" disabled>确认导入</button></div><div id="flowPreviewSummary" class="sub"></div><div id="flowPreviewTable" class="scroll"></div><pre id="flowResult">尚未导入。没有完整流水时，不展示投资收益率。</pre></details></article>`);
  $('flowMapFields').innerHTML=FLOW_MAP_FIELDS.map(([key,label])=>`<div><label>${label}</label><select id="flowMap_${key}"></select></div>`).join('');
  $('previewFlows').onclick=()=>importFlows(true);$('commitFlows').onclick=()=>importFlows(false);
  $('inspectFlows').onclick=inspectFlowCsv;$('flowFile').addEventListener('change',handleFlowFileChange);
  $('clearFlowMapping').onclick=()=>{FLOW_MAPPING_ACTIVE=false;FLOW_INSPECT=null;$('flowMapper').style.display='none';$('clearFlowMapping').style.display='none';$('flowFileStatus').textContent='已切回标准 CSV 模式';resetFlowPreview();};
  for(const id of ['flowCsv','flowStart','flowEnd','flowComplete','flowDefaultAccount','flowDefaultCurrency','flowTimezone','flowNormalizeSigns','flowAutoSourceId',...FLOW_MAP_FIELDS.map(([k])=>'flowMap_'+k)]){
    $(id)?.addEventListener('input',resetFlowPreview);$(id)?.addEventListener('change',resetFlowPreview);
  }
  $('notificationHealth').insertAdjacentHTML('afterend','<h3>每日本地备份</h3><div id="backupHealth" class="guide" role="status">正在读取备份状态…</div><div class="toolbar"><button class="ghost" id="checkConnections">检查本地连接</button><button class="ghost" id="recoverOpenD">启动 / 恢复富途 OpenD</button></div><pre id="connectionStatus">恢复操作仅启动本地行情账户连接，不登录、不下单。</pre>');
  $('backup').textContent='备份数据库';
  $('backup').onclick=async()=>{const b=$('backup');b.disabled=true;goTab('quality');$('backupHealth').textContent='正在备份并校验恢复…';try{renderBackupStatus(await api('/api/backup',{method:'POST'},150000));}catch(e){$('backupHealth').textContent='备份未确认完成：'+e.message;}finally{b.disabled=false;}};
  $('checkConnections').onclick=async()=>{try{$('connectionStatus').textContent=JSON.stringify(await api('/api/opend-health'),null,2);}catch(e){$('connectionStatus').textContent=e.message;}};
  $('recoverOpenD').onclick=async()=>{try{$('connectionStatus').textContent=JSON.stringify(await api('/api/opend-recover',{method:'POST'}),null,2);}catch(e){$('connectionStatus').textContent=e.message;}};
  const focus=$('tightAccount').parentElement;
  focus.querySelector('h3').textContent='自上次打开后的变化';
  focus.insertAdjacentHTML('beforeend','<div class="sub" id="viewChanges"></div>');
  $('riskBanner').style.display='none';
  try{PREVIOUS_VIEW=JSON.parse(localStorage.getItem('workbench.lastView.v4')||'null');}catch(e){}
}

async function savePlanV4(){
  const symbol=canonicalSymbol($('decisionSymbol').value);
  if(symbol!==ACTIVE_DRAFT_SYMBOL){switchDraft(symbol,true);alert('已切换为该标的独立草稿，请核对后再保存。');return;}
  const thesis=$('thesis').value.trim(),exit=$('exitText').value.trim();
  if(!symbol||!thesis||!exit){alert('请填写标的、投资理由和证伪条件。');return;}
  const ready=CONFIRM_IDS.filter(id=>$(id).checked).length,complete=!thesis.includes('[')&&!exit.includes('['),side=$('decisionSide').value,reasons=decisionRiskReasons(symbol,side);
  const verdict=side==='WAIT'?'已记录：暂不操作':reasons.length?'风险规则提醒：先复核资金与集中度':ready===3&&complete?'计划完整：仍需券商端独立确认':'先不操作：计划或主观确认尚未完成';
  try{
    const saved=await postJson('/api/decisions',{symbol,side,thesis,exit_rule:exit,emotion:$('emotion').value,hard_gate:ready===3&&complete,soft_score:[0,3,5,8][ready],verdict,reference_price:valid($('referencePrice').value)?Number($('referencePrice').value):null,report_name:$('decisionReport').value,monitor_metrics:$('decisionMetrics').value,review_due:$('decisionDue').value});
    $('verdict').textContent=`计划 #${saved.id} 已保存 · ${verdict}`;
    renderDecisions(await api('/api/decisions'));rememberDraft();
  }catch(e){$('verdict').textContent='未保存：'+e.message;}
}

async function loadLibrary(){
  if(location.protocol==='file:'){$('libraryState').textContent='研究库需要打开本地服务。';return;}
  try{RESEARCH_LIBRARY=await api('/api/research-library');renderLibrary();renderCardList();if(D)renderHoldingWorkspace(D);if($('researchState').textContent==='尚未开始')$('researchState').textContent=`已有 ${RESEARCH_LIBRARY.count} 份报告，可从研究库打开`;}
  catch(e){$('libraryState').textContent='研究库读取失败：'+e.message;}
}
function renderLibrary(){
  const query=$('reportSearch').value.trim().toLowerCase(),rows=RESEARCH_LIBRARY.reports.filter(r=>(r.symbol+' '+r.title).toLowerCase().includes(query));
  $('libraryState').textContent=`已有 ${RESEARCH_LIBRARY.count} 份报告 · 当前显示 ${rows.length} 份。正文存在不代表最新财报已核验。`;
  $('libraryRows').innerHTML=rows.map(r=>`<tr><td><b>${esc(r.symbol)}</b><div class="sub">${esc(r.title)}</div></td><td>${esc(r.generated_date)}<div class="sub">${r.age_days} 天前</div></td><td>${esc(r.stage)}<div class="sub">${esc(r.filing_freshness)}</div><div class="sub">${esc(r.valuation_review||'估值待复核')}</div></td><td><button class="ghost" data-report="${esc(r.name)}">打开 / 关联</button></td></tr>`).join('')||empty(4);
  $('libraryRows').querySelectorAll('[data-report]').forEach(b=>b.onclick=()=>openReport(b.dataset.report));
}
async function openReport(name){
  const report=RESEARCH_LIBRARY.reports.find(r=>r.name===name);if(!report)return;
  try{const res=await fetch('/api/research-report?name='+encodeURIComponent(name));if(!res.ok)throw Error('报告读取失败');$('reportPreview').textContent=await res.text();$('researchState').textContent=`${report.symbol} · ${report.stage}`;$('reportMeta').textContent=`${name} · ${report.filing_freshness}`;selectCard(report.symbol,name);}
  catch(e){$('researchState').textContent=e.message;}
}
function selectCard(symbol,reportName=''){
  symbol=canonicalSymbol(symbol);
  const card=RESEARCH_LIBRARY.cards.find(c=>c.symbol===symbol)||{},latest=RESEARCH_LIBRARY.reports.find(r=>r.symbol===symbol);
  $('cardSymbol').value=symbol;$('cardReport').value=reportName||card.report_name||latest?.name||'';
  for(const [id,key] of Object.entries({cardThesis:'thesis',cardFalsification:'falsification',cardMetrics:'metrics',cardDue:'next_review',cardFilingDate:'filing_verified_at',cardFilingSource:'filing_source'}))$(id).value=card[key]||'';
  $('cardAction').value=card.action||'WAIT';$('cardStatus').textContent=card.updated_at?'上次保存 '+timeText(card.updated_at):'尚未保存，需填写自己的判断';
}
const cardPayload=()=>({symbol:canonicalSymbol($('cardSymbol').value),report_name:$('cardReport').value,thesis:$('cardThesis').value,falsification:$('cardFalsification').value,metrics:$('cardMetrics').value,action:$('cardAction').value,next_review:$('cardDue').value,filing_verified_at:$('cardFilingDate').value,filing_source:$('cardFilingSource').value});
async function saveResearchCard(){try{await postJson('/api/research-card',cardPayload());$('cardStatus').textContent='理由卡已保存';await loadLibrary();}catch(e){$('cardStatus').textContent='未保存：'+e.message;}}
function renderCardList(){
  $('cardList').innerHTML=RESEARCH_LIBRARY.cards.map(c=>`<button class="ghost" data-card="${esc(c.symbol)}">${esc(c.symbol)}${c.review_due?' · 已到复核日':' · '+esc(c.next_review||'未设日期')}</button>`).join('');
  $('cardList').querySelectorAll('[data-card]').forEach(b=>b.onclick=()=>selectCard(b.dataset.card));
}
function cardToPlan(){
  const card=cardPayload();if(!card.symbol||!card.thesis||!card.falsification||!card.metrics){$('cardStatus').textContent='先补全标的、理由、证伪条件和监控指标。';return;}
  rememberDraft();
  if(DECISION_DRAFTS[card.symbol]?.thesis&&!confirm(`用这张理由卡替换 ${card.symbol} 的已有决策草稿？`))return;
  switchDraft(card.symbol);$('thesis').value=card.thesis;$('exitText').value=card.falsification;$('decisionMetrics').value=card.metrics;$('decisionReport').value=card.report_name;$('decisionDue').value=card.next_review;$('decisionSide').value='WAIT';
  resetConfirmations();
  $('referencePrice').value=D?.normalized.account.positions.find(p=>p.symbol===card.symbol)?.price??'';
  rememberDraft();goTab('decision');$('verdict').textContent=`已采用 ${card.symbol} 理由卡；尚未保存计划，不代表下单授权`;
}

async function loadPerformance(){
  if(location.protocol==='file:'){$('performanceSummary').textContent='资金流水功能需要本地服务。';return;}
  try{
    const r=await api('/api/performance');
    $('performanceSummary').innerHTML=`${r.start?`<p>实际计算区间：${timeText(r.start)} → ${timeText(r.end)}<br>起始净资产 ${n(r.starting_nav)} → ${n(r.ending_nav)} ${esc(r.base_currency)} · 账户 ${esc((r.account_keys||[]).join('、'))}</p>`:''}<b>${r.available?'资金流调整后收益（估算）：'+pct(r.return_pct):'投资收益率未计算'}</b><br>${esc(r.method_label||r.method||'')}<br>${esc((r.limitations||[]).join(' '))}<details><summary>资金流水与收益分解明细</summary><pre>${esc(JSON.stringify({ledger:r.ledger_status,decomposition:r.decomposition},null,2))}</pre></details>`;
  }catch(e){$('performanceSummary').textContent='收益模块未就绪：'+e.message;}
}
function resetFlowPreview(){FLOW_PREVIEW=null;if($('commitFlows'))$('commitFlows').disabled=true;}
async function handleFlowFileChange(event){
  const file=event.target?.files?.[0];if(!file)return;
  $('flowFileStatus').textContent=`正在读取 ${file.name}…`;
  try{
    const buf=await file.arrayBuffer();
    let text=new TextDecoder('utf-8',{fatal:false}).decode(buf);
    if(text.includes('\ufffd')){try{text=new TextDecoder('gb18030').decode(buf);}catch(e){}}
    $('flowCsv').value=text.replace(/^\ufeff/,'');
    $('flowFileStatus').textContent=`已载入 ${file.name}（${Math.max(1,Math.round(file.size/1024))} KB）`;
    resetFlowPreview();await inspectFlowCsv();
  }catch(e){$('flowFileStatus').textContent='文件读取失败：'+e.message;}
}
async function inspectFlowCsv(){
  const csv=$('flowCsv').value.trim();if(!csv){$('flowFileStatus').textContent='请先选择 CSV 文件或粘贴内容';return;}
  try{
    const info=await postJson('/api/cash-flows/inspect',{csv});
    FLOW_INSPECT=info;
    const headers=info.headers||[],suggested=info.suggested_mapping||{};
    for(const [field] of FLOW_MAP_FIELDS){
      const sel=$('flowMap_'+field);if(!sel)continue;
      sel.innerHTML='<option value="">（不映射 / 使用默认）</option>'+headers.map(h=>`<option value="${esc(h)}">${esc(h)}</option>`).join('');
      sel.value=suggested[field]||'';
    }
    FLOW_MAPPING_ACTIVE=info.preset!=='standard';
    $('flowMapper').style.display='block';$('clearFlowMapping').style.display='inline-block';
    $('flowFileStatus').textContent=`识别到 ${headers.length} 列、${info.row_count} 行（${info.preset==='standard'?'标准字段，已打开映射供核对':'已自动推荐列映射，请核对后预览'}）`;
    resetFlowPreview();
  }catch(e){$('flowFileStatus').textContent='表头识别失败：'+e.message;}
}
function flowPayload(){
  const payload={csv:$('flowCsv').value,base_currency:D?.normalized.account.base_currency||'USD'};
  if(FLOW_MAPPING_ACTIVE){
    payload.column_mapping=Object.fromEntries(FLOW_MAP_FIELDS.map(([f])=>[f,$('flowMap_'+f)?.value]).filter(([,v])=>v));
    payload.defaults={
      account_key:$('flowDefaultAccount')?.value||'',
      currency:($('flowDefaultCurrency')?.value||payload.base_currency||'USD').trim().toUpperCase(),
      timezone:$('flowTimezone')?.value||'',
      normalize_signs:Boolean($('flowNormalizeSigns')?.checked),
      generate_source_id:Boolean($('flowAutoSourceId')?.checked),
      source:'csv_import'
    };
  }
  if($('flowComplete').checked)payload.coverage={start:$('flowStart').value,end:$('flowEnd').value,account_keys:(D?.normalized.account.broker_accounts||[]).map(b=>b.account_key),base_currency:payload.base_currency,complete:true};
  return payload;
}
function renderFlowPreviewTable(result){
  const summary=$('flowPreviewSummary'),box=$('flowPreviewTable');if(!summary||!box)return;
  if(!result.ok){summary.innerHTML=`<span class="pill fail">校验未通过</span> 共 ${(result.errors||[]).length} 项错误，请修正后重新预览。`;box.innerHTML='';return;}
  const rows=result.preview_rows||[];
  summary.innerHTML=`<span class="pill pass">${result.dry_run?'校验通过（未写入）':'已导入完成'}</span> 总计 ${n(result.total_rows??rows.length,0)} 行 · ${result.dry_run?'预计新增 '+n(result.would_import,0):'已导入 '+n(result.imported,0)} 条 · 重复跳过 ${n(result.duplicates,0)} 条 · 已配对划转 ${n(result.paired_transfers,0)} 组`;
  box.innerHTML=rows.length?`<table><thead><tr><th>发生时间（UTC）</th><th>账户</th><th>类型</th><th>原币金额</th><th>基准币金额</th><th>流水号</th></tr></thead><tbody>${rows.slice(0,20).map(r=>`<tr><td>${esc(r.occurred_at)}</td><td>${esc(r.account_key)}</td><td>${esc(r.flow_type)}</td><td>${n(r.amount)} ${esc(r.currency)}</td><td>${n(r.amount_base)}</td><td>${esc(r.source_id)}</td></tr>`).join('')}</tbody></table>${rows.length>20?'<div class="sub">仅展示前 20 行预览。</div>':''}`:'';
}
async function importFlows(dryRun){
  const payload=flowPayload(),serial=JSON.stringify(payload);
  if(!dryRun&&FLOW_PREVIEW!==serial){$('flowResult').textContent='内容已变化，请重新校验预览。';return;}
  try{
    const result=await postJson('/api/cash-flows',{payload,dry_run:dryRun});
    renderFlowPreviewTable(result);$('flowResult').textContent=JSON.stringify(result,null,2);
    FLOW_PREVIEW=dryRun&&result.ok&&!(result.errors||[]).length?serial:null;$('commitFlows').disabled=!FLOW_PREVIEW;
    if(!dryRun&&result.ok)await loadPerformance();
  }catch(e){$('flowResult').textContent='未导入：'+e.message;resetFlowPreview();}
}

const holdingUnderlying=pos=>canonicalSymbol(pos?.option?.underlying||pos?.symbol||'');
function selectWorkspaceSymbol(symbol,{scroll=false,force=false}={}){
  symbol=canonicalSymbol(symbol);if(!symbol)return;
  if(WORKSPACE_DIRTY&&symbol!==WORKSPACE_SYMBOL&&!force&&!confirm(`当前标的有未保存的理由卡修改，确认切换到 ${symbol}？`))return;
  WORKSPACE_SYMBOL=symbol;WORKSPACE_DIRTY=false;
  if(D)renderHoldingWorkspace(D,{preserveDraft:false});
  if(scroll)$('holdingWorkspaceCard')?.scrollIntoView?.({behavior:'smooth',block:'nearest'});
}
function renderHoldingWorkspace(d,{preserveDraft=true}={}){
  const tabs=$('workspaceTabs'),box=$('holdingWorkspace');if(!tabs||!box)return;
  const positions=d.normalized?.account?.positions||[];
  if(!positions.length){tabs.innerHTML='';box.innerHTML='<div class="sub">当前账户无持仓；可在研究库或决策计划中复核观察列表标的。</div>';return;}
  const holdingKeys=positions.map(p=>canonicalSymbol(p.symbol));
  if(!WORKSPACE_SYMBOL||!holdingKeys.includes(WORKSPACE_SYMBOL)){WORKSPACE_SYMBOL=holdingKeys[0];WORKSPACE_DIRTY=false;}
  tabs.innerHTML=positions.map(p=>{const sym=canonicalSymbol(p.symbol);return `<button class="${sym===WORKSPACE_SYMBOL?'':'ghost'}" data-ws-symbol="${esc(sym)}">${esc(sym)} · ${p.asset_type==='option'?'期权':'正股'}</button>`;}).join('');
  tabs.querySelectorAll('[data-ws-symbol]').forEach(b=>b.onclick=()=>selectWorkspaceSymbol(b.dataset.wsSymbol));
  const pos=positions.find(p=>canonicalSymbol(p.symbol)===WORKSPACE_SYMBOL)||positions[0],researchSym=holdingUnderlying(pos);
  const metric=(d.risk?.position_metrics||[]).find(m=>canonicalSymbol(m.symbol)===WORKSPACE_SYMBOL)||(d.risk?.position_metrics||[]).find(m=>canonicalSymbol(m.symbol)===researchSym)||{};
  const optExp=(d.risk?.options||[]).find(o=>canonicalSymbol(o.symbol)===WORKSPACE_SYMBOL);
  const reports=(RESEARCH_LIBRARY.reports||[]).filter(r=>[researchSym,WORKSPACE_SYMBOL].includes(canonicalSymbol(r.symbol))),latestReport=reports[0]||null;
  const card=(RESEARCH_LIBRARY.cards||[]).find(c=>[researchSym,WORKSPACE_SYMBOL].includes(canonicalSymbol(c.symbol)))||{};
  const plans=(d.decisions?.recent||[]).filter(r=>[researchSym,WORKSPACE_SYMBOL].includes(canonicalSymbol(r.symbol))).slice(0,3);
  const pnl=pos.position_pnl_base??pos.unrealized_pnl_base;
  const betaText=valid(metric.beta_spy)?`${n(metric.beta_spy,2)}（${n(metric.beta_spy_sample_count,0)} 交易日，截至 ${esc(metric.beta_spy_last_paired_date||'—')}）`:'未知';
  const savedDraft=preserveDraft&&WORKSPACE_DIRTY?{thesis:$('wsThesis')?.value??'',falsification:$('wsFalsification')?.value??'',metrics:$('wsMetrics')?.value??'',action:$('wsAction')?.value||'WAIT',due:$('wsDue')?.value||''}:null;
  const optBanner=optExp?`<div class="ws-option-alert ${optExp.expiry_warning?'warn':'info'}"><b>期权合约提醒：</b>标的 ${esc(optExp.underlying)} · 行权价 ${n(optExp.strike)} ${optExp.right==='call'?'Call':'Put'} · 到期日 <b>${esc(optExp.expiry)}（剩余 ${optExp.days_to_expiry} 天）</b> · 成本总额 ${n(pos.cost_value_base)} ${esc(pos.currency)} · 名义敞口 ${n(optExp.notional_base)} · ${esc(optExp.coverage||'')} ${pos.valuation_status==='unquoted_option'?'<br><span class="pill warn">当前无实时期权报价</span> 系统不按成本价伪造浮亏，请在券商端核对实时权利金。':''}</div>`:'';
  const reportBlock=latestReport?`<div><b>最新研报：</b>${esc(latestReport.title)}（${esc(latestReport.generated_date)} · ${latestReport.age_days} 天前）<div class="sub">${esc(latestReport.stage)} · ${esc(latestReport.valuation_review||'')} · 共 ${reports.length} 份历史文档</div><div class="toolbar"><button class="ghost table-action" id="wsOpenReport">查看报告正文</button><button class="ghost table-action" id="wsCollectReport">去研究库更新资料</button></div><pre id="wsReportBody" class="ws-report-body" style="display:none"></pre></div>`:`<div class="sub">尚未找到 ${esc(researchSym)} 的本地研报。<button class="ghost table-action" id="wsCollectReport">去研究库采集</button></div>`;
  const plansBlock=plans.length?`<div class="sub"><b>近期计划（${plans.length} 笔）：</b>${plans.map(p=>`#${p.id} ${esc(p.side)}（${esc(p.verdict)}）${p.review_due?' · 复盘 '+esc(p.review_due):''}`).join('；')}</div>`:'<div class="sub">该标的暂无已保存的决策计划。</div>';
  box.innerHTML=`${optBanner}<div class="ws-grid"><section class="ws-panel"><h4>持仓与风险快照 · ${esc(pos.symbol)}</h4><dl class="ws-dl"><dt>账户 / 数量</dt><dd>${esc(pos.broker)} · ${n(pos.quantity,4)}</dd><dt>成本价 / 成本额</dt><dd>${n(pos.cost_price,3)} / ${n(pos.cost_value_base)}</dd><dt>当前价 / 市值</dt><dd>${pos.valuation_status==='unquoted_option'?'无实时报价':n(pos.price,4)+' / '+n(pos.market_value_base)}</dd><dt>持仓盈亏 / 权重</dt><dd class="${valid(pnl)?(pnl<0?'negative':'positive'):''}">${sign(pnl)}（${pct(pos.pnl_pct)}） · 权重 ${pct(pos.weight_pct)}</dd><dt>风险簇 / Beta</dt><dd>${esc(metric.cluster||'—')} · ${betaText}</dd><dt>波动率 / 最大回撤</dt><dd>${pct(metric.volatility_pct)} / ${pct(metric.max_drawdown_pct)}</dd></dl>${reportBlock}${plansBlock}</section><section class="ws-panel"><h4>投资理由卡（关联标的 ${esc(researchSym)}）</h4><div class="form-grid"><div><label>当前判断</label><select id="wsAction">${CARD_ACTION_OPTIONS}</select></div><div><label>下次复核日期</label><input type="date" id="wsDue"></div></div><label>核心投资理由</label><textarea id="wsThesis" rows="2" placeholder="为什么现在持有它？关键驱动是什么？"></textarea><label>证伪条件（什么事实出现说明判断错）</label><textarea id="wsFalsification" rows="2" placeholder="例如：连续两季毛利率低于阈值或核心车型销量失速"></textarea><label>监控指标（阈值＋来源＋频率）</label><textarea id="wsMetrics" rows="2" placeholder="例如：月交付量、单车毛利率；来源：财报/公告；频率：月/季"></textarea><div class="toolbar"><button id="wsSaveCard">保存理由卡</button><button class="ghost" id="wsToPlan">带入决策计划</button><span id="wsStatus" class="sub" role="status"></span></div></section></div>`;
  const vals=savedDraft||{action:card.action||'WAIT',due:card.next_review||(optExp?optExp.expiry:''),thesis:card.thesis||'',falsification:card.falsification||'',metrics:card.metrics||''};
  $('wsAction').value=vals.action;$('wsDue').value=vals.due;$('wsThesis').value=vals.thesis;$('wsFalsification').value=vals.falsification;$('wsMetrics').value=vals.metrics;
  $('wsStatus').textContent=savedDraft?'有未保存修改':(card.updated_at?'上次保存 '+timeText(card.updated_at):'尚未建立理由卡');
  const markDirty=()=>{WORKSPACE_DIRTY=true;$('wsStatus').textContent='有未保存修改';};
  for(const id of ['wsAction','wsDue','wsThesis','wsFalsification','wsMetrics']){$(id).addEventListener('input',markDirty);$(id).addEventListener('change',markDirty);}
  $('wsSaveCard').onclick=async()=>{
    try{await postJson('/api/research-card',{symbol:researchSym,report_name:card.report_name||latestReport?.name||'',thesis:$('wsThesis').value,falsification:$('wsFalsification').value,metrics:$('wsMetrics').value,action:$('wsAction').value,next_review:$('wsDue').value,filing_verified_at:card.filing_verified_at||'',filing_source:card.filing_source||''});WORKSPACE_DIRTY=false;await loadLibrary();$('wsStatus').textContent='理由卡已保存 · '+timeText(new Date().toISOString());}
    catch(e){$('wsStatus').textContent='未保存：'+e.message;}
  };
  $('wsToPlan').onclick=()=>{
    rememberDraft();switchDraft(pos.symbol,true);
    for(const [from,to] of [['wsThesis','thesis'],['wsFalsification','exitText'],['wsMetrics','decisionMetrics'],['wsDue','decisionDue']]){if($(from).value.trim())$(to).value=$(from).value.trim();}
    if(latestReport?.name)$('decisionReport').value=latestReport.name;
    resetConfirmations();rememberDraft();goTab('decision');$('verdict').textContent=`已从持仓工作区带入 ${pos.symbol}；尚未保存计划，不代表下单授权`;
  };
  if($('wsOpenReport')&&latestReport){
    $('wsOpenReport').onclick=async()=>{
      const pre=$('wsReportBody');
      if(pre.style.display==='block'){pre.style.display='none';$('wsOpenReport').textContent='查看报告正文';return;}
      try{const res=await fetch('/api/research-report?name='+encodeURIComponent(latestReport.name));if(!res.ok)throw Error('报告读取失败');pre.textContent=await res.text();pre.style.display='block';$('wsOpenReport').textContent='收起报告正文';}
      catch(e){$('wsStatus').textContent=e.message;}
    };
  }
  if($('wsCollectReport'))$('wsCollectReport').onclick=()=>{$('researchSymbol').value=researchSym;$('reportSearch').value=researchSym;renderLibrary();selectCard(researchSym,latestReport?.name||'');goTab('research');};
}

function holdingChanges(previous,current){
  if(!previous)return [];
  if(!previous.accounts)return ['比较基线已更新；下次打开按账户识别持仓变化'];
  const changes=[],oldAccounts=new Map(previous.accounts.map(a=>[a.key,a])),accounts=new Map(current.accounts.map(a=>[a.key,a]));
  const scopeChanged=oldAccounts.size!==accounts.size||[...oldAccounts.keys()].some(k=>!accounts.has(k));
  if(scopeChanged)changes.push('账户接入范围已变化，新增或移除账户不计为交易；净资产暂不跨范围比较');
  if(previous.base_currency!==current.base_currency)changes.push('基准币种已变化，净资产暂不跨币种比较');
  if(!scopeChanged&&previous.base_currency===current.base_currency&&valid(current.net_assets)&&valid(previous.net_assets))changes.push(`净资产 ${sign(current.net_assets-previous.net_assets)} ${current.base_currency}（含资金流，可能含缓存）`);
  const old=new Map((previous.positions||[]).map(p=>[p.key,p.quantity])),now=new Map(current.positions.map(p=>[p.key,p.quantity])),untrusted=new Set();
  for(const key of new Set([...old.keys(),...now.keys()])){
    const split=key.lastIndexOf(':'),accountKey=key.slice(0,split),symbol=key.slice(split+1),ba=oldAccounts.get(accountKey),aa=accounts.get(accountKey);
    if(!ba||!aa)continue;
    if(ba.status!=='ok'||aa.status!=='ok'){untrusted.add(aa.broker||accountKey);continue;}
    const before=old.get(key),after=now.get(key),label=`${aa.broker||accountKey} · ${symbol}`;
    if((before===undefined||Number(before)===0)&&valid(after)&&Number(after)!==0)changes.push(`${label} 新建仓：${n(after,4)}`);
    else if(valid(before)&&Number(before)!==0&&(after===undefined||Number(after)===0))changes.push(`${label} 已清仓：原数量 ${n(before,4)}`);
    else if(valid(before)&&valid(after)&&Number(before)!==Number(after))changes.push(`${label} 数量 ${sign(Number(after)-Number(before))}`);
  }
  if(untrusted.size)changes.push([...untrusted].join('、')+'含缓存或缺失数据，持仓变动暂不确认');
  return changes;
}

function renderTrustAndFocus(d){
  const a=d.normalized.account,r=d.risk,brokers=a.broker_accounts||[],cached=brokers.filter(b=>b.status!=='ok');
  $('notice').style.display='none';$('riskBanner').style.display='none';
  const trust=({fresh:'账户来源已查询',cached:'风险估算包含缓存',partial:'账户缺失，结果不完整',unverified:'来源时效未核验'})[r.source_trust?.status]||(cached.length?'含缓存或缺失账户':'账户查询已完成');
  $('dataFocus').innerHTML=`<b>${esc(trust)}</b><div class="sub">${brokers.map(b=>`${esc(b.broker)}：${esc(statusText(b.status))} · ${ageText(b.data_as_of)}`).join('<br>')}</div><button class="ghost" id="showQuality">查看来源与差异</button>`;
  $('showQuality').onclick=()=>goTab('quality');
  const view={at:new Date().toISOString(),net_assets:a.net_assets,cash:a.cash,base_currency:a.base_currency,accounts:brokers.map(b=>({key:b.account_key,status:b.status,broker:b.broker})),positions:a.positions.map(p=>({key:p.account_key+':'+p.symbol,quantity:p.quantity}))};
  const changes=holdingChanges(PREVIOUS_VIEW,view);
  $('tightAccount').innerHTML=changes.length?changes.map(c=>`<div>${esc(c)}</div>`).join(''):'首次建立比较基线；下次打开将显示变化';
  $('viewChanges').textContent=PREVIOUS_VIEW?'对比 '+timeText(PREVIOUS_VIEW.at):'只比较看板记录，不代表实际交易收益';
  try{localStorage.setItem('workbench.lastView.v4',JSON.stringify(view));}catch(e){}
  const tasks=[];
  if(cached.length)tasks.push({text:cached.map(b=>b.broker).join('、')+'连接需恢复；风险结果包含旧数据',tab:'quality'});
  for(const w of r.warnings.filter(w=>w.level==='high').slice(0,2))tasks.push({text:w.message,tab:'risk'});
  if(['failed','unconfigured','unverified','unknown'].includes(d.alerts?.status))tasks.push({text:'外部通知未可靠送达，查看通道诊断',tab:'quality'});
  const due=RESEARCH_LIBRARY.cards.filter(c=>c.review_due);if(due.length)tasks.unshift({text:due.map(c=>c.symbol).join('、')+'已到研究复核日',tab:'research'});
  if(!tasks.length)tasks.push({text:'核对持仓理由与下次复盘条件',tab:'decision'});
  $('todayTasks').innerHTML=tasks.slice(0,3).map(t=>`<div class="todo"><span>${esc(t.text)}</span><button class="ghost table-action" data-task-tab="${t.tab}">查看</button></div>`).join('');
  $('todayTasks').querySelectorAll('[data-task-tab]').forEach(b=>b.onclick=()=>goTab(b.dataset.taskTab));
  $('flowAccounts').textContent=brokers.map(b=>`${b.broker} = ${b.account_key}`).join('；');
  if($('flowDefaultAccount')){
    const cur=$('flowDefaultAccount').value;
    $('flowDefaultAccount').innerHTML=brokers.map(b=>`<option value="${esc(b.account_key)}">${esc(b.broker+'（'+b.account_key+'）')}</option>`).join('');
    if(cur&&brokers.some(b=>b.account_key===cur))$('flowDefaultAccount').value=cur;
  }
  if($('flowDefaultCurrency')&&!$('flowDefaultCurrency').value)$('flowDefaultCurrency').value=a.base_currency||'USD';
  $('stresses').innerHTML=`<div class="guide">${esc(trust)}。缺失数据不按零风险处理；价格冲击只是一组情景假设。</div>`+(r.stress_tests||[]).map(s=>`<details class="scenario"><summary><span>${esc(s.name)} · ${esc(({complete:'数据齐全',cached:'含缓存估算',partial:'不完整',unverified:'未核验'})[s.status]||s.status)}</span><b class="negative">${s.status==='partial'?'整体损失未知':sign(s.estimated_pnl)+' / '+pct(s.estimated_nav_change_pct)}</b></summary><small>${esc(s.assumption)}</small><table><thead><tr><th>账户</th><th>状态</th><th>冲击后净资产</th><th>保证金余量</th></tr></thead><tbody>${(s.broker_impacts||[]).map(b=>`<tr><td>${esc(b.broker)}</td><td>${esc(b.status||b.source_status||'未提供')}</td><td>${n(b.net_assets_after)}</td><td>${n(b.maintenance_surplus_after)}</td></tr>`).join('')}</tbody></table></details>`).join('');
  $('navStats').innerHTML=$('navStats').innerHTML.replace('投资收益率未计算：缺少完整出入金与划转记录。','本图不是投资收益率；资金流水与调整后收益见下方。');
  const oldScopes=d.nav_history?.historical_scopes||[];
  $('navScopeHistory')?.remove();
  if(oldScopes.length)$('navStats').insertAdjacentHTML('beforeend',`<details id="navScopeHistory"><summary>历史账户范围（独立保存，不拼接）</summary>${oldScopes.map(h=>`<p>${esc(h.series_scope)} · ${h.points.length} 日 · ${esc(h.points[0]?.day||'')} → ${esc(h.points.at(-1)?.day||'')}</p><details><summary>查看该范围的历史记录</summary><pre>${esc(h.points.map(p=>p.day+'  '+n(p.net_assets)).join('\n'))}</pre></details>`).join('')}</details>`);
  $('positions').querySelectorAll('[data-holding-workspace],[data-holding-research]').forEach(b=>b.remove());
  $('positions').querySelectorAll('[data-review]').forEach(b=>b.insertAdjacentHTML('afterend',` <button class="ghost table-action" data-holding-workspace="${esc(b.dataset.review)}">单标的复盘</button> <button class="ghost table-action" data-holding-research="${esc(b.dataset.review)}">关联研究</button>`));
  $('positions').querySelectorAll('[data-holding-workspace]').forEach(b=>b.onclick=()=>selectWorkspaceSymbol(b.dataset.holdingWorkspace,{scroll:true}));
  $('positions').querySelectorAll('[data-holding-research]').forEach(b=>b.onclick=()=>{
    const pos=(a.positions||[]).find(p=>canonicalSymbol(p.symbol)===canonicalSymbol(b.dataset.holdingResearch)),targetSym=holdingUnderlying(pos)||b.dataset.holdingResearch;
    selectCard(targetSym);$('reportSearch').value=targetSym;renderLibrary();goTab('research');
  });
  renderHoldingWorkspace(d,{preserveDraft:true});
}

function renderBackupStatus(state){
  const el=$('backupHealth');if(!el)return;
  if(location.protocol==='file:'){el.textContent='离线快照不能确认自动备份状态，请打开本地服务。';return;}
  if(!state){el.textContent='备份状态尚未读取，请稍后重试。';return;}
  const success=state.last_success||{};
  el.textContent=`${state.detail||'备份状态待核查'}。${success.verified_at?'最近通过恢复校验：'+timeText(success.verified_at)+'。':''}${state.error?'失败原因：'+state.error+'。':''}${state.retention_policy||'服务运行时每日备份；关机期间下次启动补做。'}`;
}

render=function(d){
  renderBackupStatus(d.backup);
  for(const row of [...(d.normalized.account.positions||[]),...(d.watchlist.quotes||[]),...(d.watchlist.valuation||[])])row.symbol=canonicalSymbol(row.symbol);
  legacyRender(d);renderTrustAndFocus(d);renderSignalTimes(d);collapseUnavailableOptions(d);
};

function renderSignalTimes(d){
  const block=d.stock_opportunities||{},rows=block.candidates||[];
  $('stockOpportunityStatus').innerHTML=`本次查询 ${timeText(block.captured_at)}；<b>查询时间不是成交事件时间。</b><br>${perfText(d.signal_performance?.stock)}`;
  const table=$('stockOpportunityRows');
  for(let i=0;i<rows.length;i++){
    const row=rows[i],cell=table.children[i]?.children[2],last=table.children[i]?.lastElementChild;
    if(cell)cell.insertAdjacentHTML('beforeend',`<div class="sub">事件 ${timeText(row.latest_event_at)}<br>市场交易日 ${esc(row.event_session||'未核验')}<br>报价 ${timeText(row.quote_at)}<br>评估基准逐笔价 ${n(row.entry_price,4)} · ${timeText(row.entry_at)}</div>`);
    if(last&&(row.event_stale||!row.latest_event_at||Date.now()-Date.parse(row.latest_event_at)>3600000))last.innerHTML=`<span class="pill warn">历史事件 / 不可当新信号</span><div class="sub">${esc(row.label||'')}</div>`;
  }
}

function collapseUnavailableOptions(d){
  const available=(d.options||{}).status==='ok';
  $('options').querySelectorAll('.grid > article').forEach((article,i)=>{if(i>0)article.hidden=!available;});
  if(!available)$('optionOverview').insertAdjacentHTML('beforeend','<div class="sub">候选表已折叠，恢复行情后自动显示；不会把空表当作“没有机会”。</div>');
}

installV4();
if(D)render(D);
loadLibrary();loadPerformance();
const previousMonitorResearch=monitorResearch;
monitorResearch=async function(){await previousMonitorResearch();await loadLibrary();};
