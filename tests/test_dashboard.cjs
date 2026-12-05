// DOM contract tests run in Node, without opening a browser or touching broker APIs.
const fs=require('fs'),vm=require('vm'),assert=require('assert'),path=require('path');
const root=path.resolve(__dirname,'..');
const elements=new Map();
class Element{
  constructor(id=''){this.id=id;this.innerHTML='';this.textContent='';this.style={};this.dataset={};this.value='';this.checked=false;this.disabled=false;this.children=[];this.classList={add(){},remove(){}};}
  querySelector(selector){return get(this.id+':'+selector);}
  querySelectorAll(){return [];}
  insertAdjacentHTML(position,html){for(const match of html.matchAll(/id="([^"]+)"/g))get(match[1]);}
  setAttribute(){}
  remove(){}
  addEventListener(){}
  click(){this.onclick?.();}
  get parentElement(){return get(this.id+':parent');}
}
const get=id=>{if(!elements.has(id))elements.set(id,new Element(id));return elements.get(id);};
const html=fs.readFileSync(path.join(root,'dashboard.html'),'utf8');
for(const match of html.matchAll(/id="([^"]+)"/g))get(match[1]);
get('navWindow').value='observed';
const context={document:{getElementById:get,querySelector:get,querySelectorAll(){return[];},addEventListener(){}},
  window:{addEventListener(){}},location:{protocol:'file:'},setInterval(){},setTimeout,clearTimeout,AbortController,performance,
  alert(){},confirm(){return false;},navigator:{},console,URL,URLSearchParams,localStorage:{getItem(){return null;},setItem(){}}};
vm.createContext(context);
vm.runInContext(fs.readFileSync(path.join(root,'dashboard.js'),'utf8'),context);
const payload=JSON.parse(fs.readFileSync(path.join(root,'tests/sample_snapshot.json'),'utf8'));
context.fixture=payload;
vm.runInContext('render(fixture)',context);
assert(get('brokerAccounts').innerHTML.includes('本账户购买力'));
assert(!get('brokerAccounts').innerHTML.includes('实时'));
assert(get('pnlSummary').innerHTML.includes('持仓盈亏合计'));
assert(get('navStats').innerHTML.includes('投资收益率未计算'));
assert(get('navChart').innerHTML.includes('polyline'));
assert(get('optionOverview').innerHTML.includes('无法完成期权筛选'));
get('navWindow').value='year';vm.runInContext('renderNav(fixture)',context);
assert(get('navChart').innerHTML.includes(payload.nav_history.window_start));
const cache=structuredClone(payload);cache.normalized.account.broker_accounts[0].status='fallback';
context.fixture=cache;vm.runInContext('render(fixture)',context);
assert(get('dataFocus').innerHTML.includes('缓存'));
const empty=structuredClone(payload);empty.nav_history.points=[];empty.nav_history.reference_points=[];
context.fixture=empty;vm.runInContext('renderNav(fixture)',context);
assert(get('navStats').textContent.includes('暂无符合条件'));
console.log('PASS: account rendering, P&L, stale-state, option unavailable, NAV observed/year/empty contracts');
vm.runInContext(fs.readFileSync(path.join(root,'dashboard-v4.js'),'utf8'),context);
context.fixture=payload;vm.runInContext('render(fixture)',context);
vm.runInContext("prepareHolding('AAPL.US')",context);
get('thesis').value='AAPL only draft';get('referencePrice').value='210.00';
vm.runInContext("prepareHolding('MSFT.US')",context);
assert(!get('thesis').value.includes('AAPL only draft'));
assert.notEqual(String(get('referencePrice').value),'210.00');
get('thesis').value='MSFT independent draft';
vm.runInContext("prepareHolding('AAPL.US')",context);
assert.equal(get('thesis').value,'AAPL only draft');
assert.equal(String(get('referencePrice').value),'210.00');
assert.equal(get('circle').checked,false);
assert.equal(get('riskBanner').style.display,'none');
assert(get('stockOpportunityStatus').innerHTML.includes('查询时间不是成交事件时间'));
console.log('PASS: symbol-scoped drafts restore safely, confirmations reset, event time disclosure');
const baseline={at:new Date().toISOString(),net_assets:100,base_currency:'USD',accounts:[{key:'a',status:'ok',broker:'长桥'}],positions:[{key:'a:OLD.US',quantity:10}]};
context.oldView=baseline;
context.newView={...structuredClone(baseline),positions:[{key:'a:NEW.US',quantity:5}]};
let changes=vm.runInContext('holdingChanges(oldView,newView)',context).join(' ');
assert(changes.includes('OLD.US 已清仓'));
assert(changes.includes('NEW.US 新建仓'));
context.newView.accounts=[{key:'b',status:'ok',broker:'富途'}];
changes=vm.runInContext('holdingChanges(oldView,newView)',context).join(' ');
assert(changes.includes('账户接入范围已变化'));
assert(!changes.includes('已清仓'));
context.newView={...structuredClone(baseline),accounts:[{key:'a',status:'fallback',broker:'长桥'}],positions:[]};
changes=vm.runInContext('holdingChanges(oldView,newView)',context).join(' ');
assert(changes.includes('变动暂不确认'));
assert(!changes.includes('已清仓'));
console.log('PASS: new/closed positions, account scope changes and stale observations');
context.location.protocol='http:';
context.backupFixture={status:'error',detail:'最近备份失败，将自动重试',error:'disk full',last_success:{verified_at:'2026-10-31T12:00:00Z'}};
vm.runInContext('renderBackupStatus(backupFixture)',context);
assert(get('backupHealth').textContent.includes('disk full'));
assert(get('backupHealth').textContent.includes('最近通过恢复校验'));
const transient=structuredClone(payload);transient.options={status:'degraded',quote_status:{error_kind:'timeout'},limitations:['期权报价超时；5 分钟后可重试']};context.transient=transient;
vm.runInContext('renderOptions(transient)',context);
assert(get('optionOverview').innerHTML.includes('超时'));
assert(!get('optionOverview').innerHTML.includes('开通或续订'));
console.log('PASS: backup failure preserves verification time; option timeout does not request a subscription');
(async()=>{
  context.location.protocol='http:';context.document.visibilityState='visible';
  context.pollFixture=payload;context.requests=[];context.inFlight=0;context.maxInFlight=0;
  vm.runInContext(`
    SNAPSHOT_VERSION='v1';
    loadLibrary=async()=>{};loadPerformance=async()=>{};
    api=async(url)=>{requests.push(url);inFlight++;maxInFlight=Math.max(maxInFlight,inFlight);await new Promise(r=>setTimeout(r,1));inFlight--;return url==='/api/snapshot-version'?{version:'v2'}:{...pollFixture,snapshot_version:'v2'};};
  `,context);
  get('thesis').value='unsaved thesis';get('referencePrice').value='12.34';get('circle').checked=true;
  await vm.runInContext('Promise.all([checkPublishedSnapshot(),checkPublishedSnapshot()])',context);
  assert.equal(context.requests.filter(u=>u==='/api/latest').length,1);
  assert.equal(context.maxInFlight,1);
  assert.equal(get('thesis').value,'unsaved thesis');assert.equal(get('referencePrice').value,'12.34');assert(get('circle').checked);
  await vm.runInContext('checkPublishedSnapshot()',context);
  assert.equal(context.requests.filter(u=>u==='/api/latest').length,1);
  assert(!context.requests.some(u=>u.includes('refresh')));
  const count=context.requests.length;context.document.visibilityState='hidden';
  await vm.runInContext('checkPublishedSnapshot()',context);assert.equal(context.requests.length,count);
  console.log('PASS: version polling updates once, preserves drafts, skips hidden pages and never refreshes brokers');
  // Test unquoted option UI, holding workspace draft preservation, and mapped CSV payload
  const optFix=structuredClone(payload);
  optFix.normalized.account.position_pnl=null;
  optFix.normalized.account.total_pnl=null;
  optFix.normalized.account.known_position_pnl=2500;
  optFix.normalized.account.unquoted_positions=['AAPL270115C250000.US'];
  optFix.normalized.account.positions=optFix.normalized.account.positions.filter(p=>p.symbol!=='AAPL270115C250000.US');
  optFix.normalized.account.positions.push({
    broker:'长桥',account_key:'longbridge',symbol:'AAPL270115C250000.US',asset_type:'option',
    option:{underlying:'AAPL.US',expiry:'2027-01-15',right:'call',strike:250,multiplier:100},
    position_side:'LONG',quantity:2,cost_price:2.5,cost_value_base:500,price:null,
    market_value_base:null,position_pnl_base:null,pnl_pct:null,weight_pct:null,currency:'USD',
    valuation_status:'unquoted_option'
  });
  optFix.risk.implicit_leverage=null;
  optFix.risk.options=[{symbol:'AAPL270115C250000.US',underlying:'AAPL.US',right:'call',strike:250,expiry:'2027-01-15',days_to_expiry:44,notional_base:50000,expiry_warning:false,coverage:'买方'}];
  context.optFix=optFix;
  vm.runInContext('render(optFix)',context);
  assert.equal(get('leverage').textContent,'—');
  assert(get('pnlSummary').innerHTML.includes('已报价持仓盈亏合计'));
  assert(get('positions').innerHTML.includes('无实时报价'));
  assert(!get('positions').innerHTML.includes('-99.0%'));
  vm.runInContext("selectWorkspaceSymbol('AAPL270115C250000.US',{force:true})",context);
  assert(get('holdingWorkspace').innerHTML.includes('期权合约提醒'));
  assert(get('holdingWorkspace').innerHTML.includes('关联标的 AAPL.US'));
  get('wsThesis').value='unsaved workspace thesis';
  vm.runInContext('WORKSPACE_DIRTY=true; renderHoldingWorkspace(optFix,{preserveDraft:true})',context);
  assert.equal(get('wsThesis').value,'unsaved workspace thesis');
  vm.runInContext("FLOW_MAPPING_ACTIVE=true; $('flowMap_amount').value='发生金额'; $('flowDefaultAccount').value='longbridge'; $('flowTimezone').value='+08:00';",context);
  const mapped=vm.runInContext('flowPayload()',context);
  assert.equal(mapped.column_mapping.amount,'发生金额');
  assert.equal(mapped.defaults.account_key,'longbridge');
  assert.equal(mapped.defaults.timezone,'+08:00');
  console.log('PASS: unquoted option display, holding workspace draft preservation, and mapped CSV payload');
})().catch(error=>{console.error(error);process.exitCode=1;});
