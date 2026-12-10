#!/usr/bin/env python3
"""财报双买 Kelly 扫描 v2（2026-12-10 全面修；v1 留底在 legacy/scan_v1_20261208.py）。

只读：长桥 CLI 只调 finance-calendar / trading / quote / option chain|quote / depth / kline；
网页只读 ApexVol 公开页和 Nasdaq 财报日历接口。没有任何下单代码，也不会调用交易接口。

时间口径（全部按美东）：
  入场日 E（美东交易日）：当天盘后发财报的，以及下一交易日盘前发财报的，都在 E 收盘前入场。
  出场日 X = E 之后的下一个交易日（与 ApexVol "moved … by the next close" 同口径）。
  合约：最近一个到期日 ≥ X 的 ATM straddle（修 v1 的 >= 财报日 bug：盘后财报当天到期的合约会被排除）。

赔率与仓位：见 kellylib.py 顶部说明（实际 ask 成本 + 半个价差 + 佣金、收缩、对数最优、1/4 或 1/2 凯利）。

用法：
  python3 -I scripts/kelly/scan.py                     # 入场日默认：今天美东（收盘后运行则取下一交易日）
  python3 -I scripts/kelly/scan.py --entry-date 2026-12-10
  python3 -I scripts/kelly/scan.py --paper             # 同时：结算到期的虚拟仓位、记录 straddle 快照、开新虚拟仓位
  python3 -I scripts/kelly/scan.py --no-snapshots      # 不记 straddle 快照（只算信号）
输出：stdout 一行 JSON；写 开放目标/kelly/scan-<E>.json；追加 scan-log.md 一行。
退出码：0 正常；2 有数据源失败或 ApexVol 疑似失效（看 errors，不静默）。
"""
import argparse
import concurrent.futures as cf
import json
import math
import os
import re
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kellylib as K  # noqa: E402

KDIR = K.kelly_dir()
HIST = os.path.join(KDIR, 'history.json')
BANKROLL = float(os.environ.get('WORKBENCH_KELLY_BANKROLL') or 3000.0)               # 期权预算基准（默认参考预算，可通过 WORKBENCH_KELLY_BANKROLL 覆盖）
CACHE_MAX_DAYS = 100            # ApexVol 表缓存超过这么多天视为过期，不再用来算仓位
APEX_FAIL_ALARM = 0.5           # 一次扫描里 ApexVol 抓取失败/无表比例超过一半 → 报错

errors = []


# ------------------------------------------------------------------ 缓存
def load_cache():
    try:
        c = json.load(open(HIST, encoding='utf-8'))
    except Exception:
        return {'v': 2, 'history': {}, 'no_table': {}}
    if c.get('v') != 2:  # v1：{'history': {t: [[priced, moved], ...]}}，没有日期 → 标成旧缓存
        c = {'v': 2, 'no_table': c.get('no_table', {}),
             'history': {t: {'rows': [[None, p, m] for p, m in rows], 'fetched': '2026-12-08', 'legacy': True}
                         for t, rows in c.get('history', {}).items()}}
    return c


def cache_age_days(entry, today):
    try:
        return (datetime.strptime(today, '%Y-%m-%d') - datetime.strptime(entry['fetched'], '%Y-%m-%d')).days
    except Exception:
        return 9999


# ------------------------------------------------------------------ 日历
def calendar(entry, next_td):
    """返回 {ticker: {name, report_day, timing, srcs}}，只保留 E 盘后 和 X 盘前。"""
    out = {}

    def add(t, name, rday, timing, src, cap=None):
        if (rday, timing) not in ((entry, 'after'), (next_td, 'before')):
            return
        v = out.setdefault(t, {'name': name, 'report_day': rday, 'timing': timing, 'srcs': []})
        if v['timing'] != timing or v['report_day'] != rday:
            v['conflict'] = f"{src}: {rday} {timing}"
        if cap is not None:
            v['cap'] = cap
        v['srcs'].append(src)

    try:  # 长桥：--start/--end 是北京日期，事件带 ext.local_date（美东）和 market_time
        bj0 = entry
        bj1 = (datetime.strptime(next_td, '%Y-%m-%d') + timedelta(days=1)).strftime('%Y-%m-%d')
        d = K.lb('finance-calendar', 'report', '--market', 'US', '--start', bj0, '--end', bj1, '--count', '500')
        for blk in d.get('list', []):
            for it in blk.get('infos', []):
                cid = it.get('counter_id', '')
                if not cid.startswith('ST/US/'):
                    continue
                ext = it.get('ext') or {}
                fr = ext.get('financial_report') or {}
                timing = fr.get('market_time') or it.get('financial_market_time')
                rday = ext.get('local_date')
                if timing in ('after', 'before') and rday:
                    add(cid.split('/')[-1], it.get('counter_name'), rday, timing, 'longbridge')
    except Exception as e:
        errors.append(f'长桥财报日历取不到：{e}')

    for day, want in ((entry, 'time-after-hours'), (next_td, 'time-pre-market')):
        try:  # Nasdaq：date 参数是美东日期
            dd = json.loads(K.http_get(f'https://api.nasdaq.com/api/calendar/earnings?date={day}', accept='application/json'))
            for r in ((dd.get('data') or {}).get('rows') or []):
                if r.get('time') != want:
                    continue
                cap = float(re.sub(r'[^\d.]', '', r.get('marketCap') or '') or 0)
                add(r['symbol'], r.get('name'), day, 'after' if want == 'time-after-hours' else 'before', 'nasdaq', cap)
        except Exception as e:
            errors.append(f'Nasdaq 财报日历 {day} 取不到：{e}')
    return out


# ------------------------------------------------------------------ 主流程
def default_entry():
    now = K.et_now()
    day = now.date().isoformat()
    tds = K.us_trading_days(day, (now.date() + timedelta(days=10)).isoformat())
    if day in tds and now.hour < 16:
        return day, tds
    return next(d for d in tds if d > day), tds


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--entry-date', help='美东入场日 E；默认今天（美东收盘后运行则取下一交易日）')
    ap.add_argument('--min-cap', type=float, default=2e9, help='只来自 Nasdaq 的标的按市值过滤')
    ap.add_argument('--paper', action='store_true', help='结算到期虚拟仓位 + 记 straddle 快照 + 开新虚拟仓位')
    ap.add_argument('--no-snapshots', action='store_true')
    a = ap.parse_args()

    if a.entry_date:
        entry = a.entry_date
        tds = K.us_trading_days(entry, (datetime.strptime(entry, '%Y-%m-%d') + timedelta(days=10)).strftime('%Y-%m-%d'))
        if entry not in tds:
            print(json.dumps({'error': f'{entry} 不是美股交易日'}, ensure_ascii=False))
            return 2
    else:
        entry, tds = default_entry()
    exit_day = next(d for d in tds if d > entry)
    os.makedirs(KDIR, exist_ok=True)
    cache = load_cache()

    settled = []
    if a.paper:
        import paper
        settled, perr = paper.settle(K.et_now().date().isoformat())   # 按今天（美东）结算，不按入场日
        errors.extend(perr)

    cal = calendar(entry, exit_day)

    def wanted(t, v):
        if not re.fullmatch(r'[A-Z]{1,5}', t):
            return False
        if 'cap' in v and 'longbridge' not in v['srcs']:
            return v['cap'] >= a.min_cap
        return True
    scan = sorted(t for t, v in cal.items() if wanted(t, v))

    # ---- ApexVol：抓取，失败要报出来
    apx = {}
    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(K.apex, t): t for t in scan if cache.get('no_table', {}).get(t) != entry}
        for f in cf.as_completed(futs):
            t = futs[f]
            try:
                apx[t] = f.result()
            except Exception as e:
                apx[t] = {'rows': [], 'error': str(e)[:120], 'page_ok': False}
    tried = len(apx)
    broken = [t for t, r in apx.items() if r.get('error') or not r.get('page_ok')]
    if tried and (len(broken) == tried or (tried >= 4 and len(broken) / tried > APEX_FAIL_ALARM)):
        errors.append(f'ApexVol 疑似失效或改版：{len(broken)}/{tried} 个页面抓取失败或结构不对（{", ".join(broken[:6])}…）')
    lost = [t for t, r in apx.items() if r.get('page_ok') and not r['rows'] and t in cache['history']]
    if lost:
        errors.append(f'ApexVol 页面正常但表格解析为空，而缓存里有数据：{", ".join(lost[:6])}（可能改版，正则要更新）')

    for t, r in apx.items():
        if len(r['rows']) >= K.MIN_N:
            cache['history'][t] = {'rows': [list(x) for x in r['rows']], 'fetched': entry}
        elif r.get('page_ok') and not r.get('error'):
            cache.setdefault('no_table', {})[t] = entry

    prior = K.shrink_params([K.ratios([tuple(x) for x in h['rows']]) for h in cache['history'].values()])
    if not prior:
        errors.append('缓存票数不足 10 只，无法估跨样本基准，不做收缩')

    items, notable = [], []
    for t in scan:
        r = apx.get(t, {'rows': []})
        rows, src, stale = r['rows'], 'ApexVol 实时页', None
        if len(rows) < K.MIN_N and t in cache['history']:
            h = cache['history'][t]
            age = cache_age_days(h, entry)
            rows, src = [tuple(x) for x in h['rows']], f"本地缓存（{h['fetched']} 抓取）"
            if age > CACHE_MAX_DAYS or h.get('legacy'):
                stale = f'缓存已 {age} 天' if not h.get('legacy') else 'v1 旧缓存，无日期，可能缺最近几期'
        base = {'ticker': t, 'name': cal[t].get('name'), 'report_day': cal[t]['report_day'], 'timing': cal[t]['timing'],
                'calendar': cal[t]['srcs'], 'expected_move_pct': r.get('expected_move_pct'), 'data_source': src}
        if cal[t].get('conflict'):
            base['calendar_conflict'] = cal[t]['conflict']
        xs = K.ratios(rows)
        if len(xs) < K.MIN_N:
            notable.append({**base, 'reason': r.get('error') or f'历史样本 {len(xs)} 期 < {K.MIN_N}'})
            continue
        if r.get('expected_move_pct') is None:
            notable.append({**base, 'reason': 'ApexVol 今天没给预期移动，无法换算到今天成本'})
            continue
        xs_s, w, m_s = K.shrink(xs, prior)
        base.update({'n': len(xs), 'mean_ratio_raw': round(sum(xs) / len(xs), 3), 'mean_ratio_shrunk': round(m_s, 3),
                     'shrink_weight': round(w, 2), 'last_report_in_sample': rows[-1][0]})
        if stale:
            base['stale'] = stale
        items.append((base, xs_s))

    # ---- 每只候选取今天实际 straddle 报价（同时就是「自存 straddle 价」的入场快照）
    snaps = {}

    def snap_one(t):
        exp = K.pick_expiry(t, exit_day)
        if not exp:
            raise RuntimeError(f'没有 ≥ {exit_day} 的到期日')
        return K.straddle_snapshot(t, exp)
    with cf.ThreadPoolExecutor(max_workers=3) as ex:
        futs = {ex.submit(snap_one, b['ticker']): b['ticker'] for b, _ in items}
        for f in cf.as_completed(futs):
            t = futs[f]
            try:
                snaps[t] = f.result()
            except Exception as e:
                snaps[t] = {'error': str(e)[:150]}

    cands = []
    for base, xs_s in items:
        t = base['ticker']
        sp = snaps.get(t, {})
        if 'ask_sum' not in sp:
            notable.append({**base, 'reason': f"期权报价不全：{sp.get('error', '缺买卖价')}"})
            continue
        half_spread = (sp['ask_sum'] - sp['bid_sum']) / 2
        comm = 4 * K.COMMISSION_PER_CONTRACT   # 两腿 × 进出
        rs = [K.payoff(x, base['expected_move_pct'], sp['spot'], sp['strike'], sp['ask_sum'], half_spread, comm) for x in xs_s]
        mean_r = sum(rs) / len(rs)
        p0 = K.p_mean_le0(rs)
        fk = K.log_kelly(rs)
        frac = K.fraction_for(len(rs))
        f_used = min(fk * frac, K.MAX_SINGLE)
        base.update({
            'expiry': sp['expiry'], 'strike': sp['strike'], 'spot': sp['spot'],
            'straddle_mid_pct_of_spot': sp['mid_pct_of_spot'],
            'cost_vs_apex_priced': round(sp['mid_pct_of_spot'] / base['expected_move_pct'], 2),
            'leg_spread_pct': {s: sp['legs'][s]['spread_pct'] for s in 'CP'}, 'leg_oi': {s: sp['legs'][s]['oi'] for s in 'CP'},
            'cost_per_pair_usd': round(sp['ask_sum'] * 100 + comm / 2),
            'mean_r_net': round(mean_r * 100, 1), 'p_mean_le0': round(p0, 3),
            'kelly_log_full_pct': round(fk * 100, 1), 'kelly_fraction': frac, 'f_pct': round(f_used * 100, 2),
            'depth_ok': K.depth_ok(sp),
        })
        reasons = []
        if not base['depth_ok']:
            reasons.append(f'深度不达标（OI ≥ {K.MIN_OI}、单腿价差 ≤ {K.MAX_SPREAD_PCT}%）')
        if mean_r <= 0:
            reasons.append('扣成本并收缩后期望 ≤ 0')
        elif p0 >= K.GATE_P:
            reasons.append(f'统计门槛没过：平均收益 ≤ 0 的概率 {p0:.0%} ≥ {K.GATE_P:.0%}')
        if base.get('stale'):
            reasons.append(f"历史表{base['stale']}")
        base['verdict'] = 'pass' if not reasons and f_used > 0 else 'no_bet'
        base['reasons'] = reasons
        cands.append(base)

    # ---- 同一入场日多注：1/√n，合计 ≤ 单注最大 × 1.5，再看能不能下一组
    passed = sorted([c for c in cands if c['verdict'] == 'pass'], key=lambda c: -c['f_pct'])
    n = len(passed)
    if n:
        scaled = [c['f_pct'] / 100 / math.sqrt(n) for c in passed]
        cap = K.NIGHT_TOTAL_MULT * max(c['f_pct'] / 100 for c in passed)
        k = min(1.0, cap / sum(scaled)) if sum(scaled) > 0 else 0
        for c, s in zip(passed, scaled):
            c['f_alloc_pct'] = round(s * k * 100, 2)
            alloc = BANKROLL * s * k
            c['alloc_usd'] = round(alloc)
            c['pairs'] = int(alloc // c['cost_per_pair_usd'])
            if c['pairs'] == 0:
                c['executable'] = False
                c['note'] = f"建议额只有一组成本的 {alloc / c['cost_per_pair_usd']:.0%}，按凯利下不了，不推"
            else:
                c['executable'] = True
    pushable = [c for c in passed if c.get('executable')]

    if a.paper:
        import paper
        if not a.no_snapshots:
            paper.record_snapshots(entry, exit_day, [s for s in snaps.values() if 'legs' in s], phase='pre')
        paper.open_positions(entry, exit_day, cands, BANKROLL)

    json.dump(cache, open(HIST, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    out = {'version': 2, 'entry_date_et': entry, 'exit_date_et': exit_day, 'generated_at_bj': K.bj_now_str(),
           'calendar_count': len(cal), 'scanned': len(scan), 'bankroll_usd': BANKROLL,
           'prior': {k2: round(v, 4) if isinstance(v, float) else v for k2, v in (prior or {}).items()},
           'pushable': pushable, 'passed_but_not_executable': [c for c in passed if not c.get('executable')],
           'no_bet': [c for c in cands if c['verdict'] != 'pass'], 'no_kelly': notable,
           'settled_paper': settled, 'errors': errors}
    with open(os.path.join(KDIR, f'scan-{entry}.json'), 'w', encoding='utf-8') as fh:
        json.dump(out, fh, ensure_ascii=False, indent=1)
    with open(os.path.join(KDIR, 'scan-log.md'), 'a', encoding='utf-8') as fh:
        fh.write(f"{out['generated_at_bj']} | v2 | 入场 {entry} 出场 {exit_day} | 日历 {len(cal)} / 扫描 {len(scan)} / 有报价 {len(cands)} | "
                 f"pushable: {', '.join(c['ticker'] for c in pushable) or '无'} | "
                 f"过门槛但下不了: {', '.join(c['ticker'] for c in out['passed_but_not_executable']) or '无'} | "
                 f"errors: {len(errors)}\n")
    print(json.dumps(out, ensure_ascii=False))
    return 2 if errors else 0


if __name__ == '__main__':
    sys.exit(main())
