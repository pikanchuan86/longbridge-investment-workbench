#!/usr/bin/env python3
"""财报双买：自存 straddle 价 + 模拟盘（2026-12-10）。绝不下单：这里只有长桥行情查询和本地文件读写。

数据文件（都在 开放目标/kelly/）：
  straddle-log.jsonl   每行一个快照：财报前（phase=pre，入场时）和财报后（phase=post，出场时）的
                       两腿 bid/ask/mid/OI/IV、现价、行权价、到期日、取数时间。逐步替代 ApexVol 的历史表。
  paper.json           虚拟仓位：open / closed。
                         kind=position：假如按 scan 建议真买（组数 ≥ 1 的 pushable），按组数算盈亏；
                         kind=signal：每只有报价的候选都按 1 组记一笔（不管过没过门槛），用来检验信号本身。
                       入场按 ask 买，出场按 bid 卖，两边扣佣金。

用法：
  python3 -I scripts/kelly/paper.py report            # 累计统计（命中率、平均每单位权利金收益、最大回撤）
  python3 -I scripts/kelly/paper.py report --if-settled-today   # 今天没有结算就什么都不打印（静默）
  python3 -I scripts/kelly/paper.py settle            # 只结算（scan.py --paper 已经会先结算）
"""
import argparse
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kellylib as K  # noqa: E402

KDIR = K.kelly_dir()
LOG = os.path.join(KDIR, 'straddle-log.jsonl')
PAPER = os.path.join(KDIR, 'paper.json')
START_EQUITY = float(os.environ.get('WORKBENCH_KELLY_BANKROLL') or 3000.0)


def load():
    try:
        return json.load(open(PAPER, encoding='utf-8'))
    except Exception:
        return {'open': [], 'closed': []}


def save(p):
    tmp = PAPER + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(p, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, PAPER)


def record_snapshots(entry, exit_day, snaps, phase):
    with open(LOG, 'a', encoding='utf-8') as fh:
        for s in snaps:
            fh.write(json.dumps({'phase': phase, 'entry_et': entry, 'exit_et': exit_day, **s}, ensure_ascii=False) + '\n')


def open_positions(entry, exit_day, cands, bankroll):
    p = load()
    have = {(o['ticker'], o['entry_et'], o['kind']) for o in p['open'] + p['closed']}
    comm_leg = K.COMMISSION_PER_CONTRACT
    for c in cands:
        sym = {'expiry': c['expiry'], 'strike': c['strike']}
        common = {'ticker': c['ticker'], 'entry_et': entry, 'exit_et': exit_day, 'report_day': c['report_day'],
                  'timing': c['timing'], **sym, 'spot_entry': c['spot'], 'expected_move_pct': c['expected_move_pct'],
                  'entry_cost_per_pair': c['cost_per_pair_usd'], 'verdict': c['verdict'], 'f_pct': c['f_pct'],
                  'mean_r_net_pred': c['mean_r_net'], 'opened_bj': K.bj_now_str()}
        if (c['ticker'], entry, 'signal') not in have:
            p['open'].append({'kind': 'signal', 'pairs': 1, **common})
        if c.get('executable') and (c['ticker'], entry, 'position') not in have:
            p['open'].append({'kind': 'position', 'pairs': c['pairs'], 'alloc_usd': c['alloc_usd'], **common})
    p.setdefault('meta', {})['commission_per_contract'] = comm_leg
    save(p)


_SNAP = {}


def _exit_value_per_pair(o, today, errs):
    """返回 (每组净退出价值, 说明, 快照)。到期前按当前 bid，到期后按到期日收盘内在价值。"""
    if today > o['expiry']:
        close = K.kline_close(f"{o['ticker']}.US", o['expiry'])
        if close is None:
            raise RuntimeError('到期日收盘价取不到')
        v = abs(close - o['strike']) * 100
        return v, f"已过到期日，按 {o['expiry']} 收盘 {close} 的内在价值结算", None
    key = (o['ticker'], o['expiry'], o['strike'])
    if key not in _SNAP:
        _SNAP[key] = K.straddle_snapshot(*key)
    snap = _SNAP[key]
    if 'bid_sum' not in snap:
        raise RuntimeError('出场时缺买卖价')
    v = snap['bid_sum'] * 100 - 2 * K.COMMISSION_PER_CONTRACT
    late = '' if today == o['exit_et'] else f"（应在 {o['exit_et']} 结算，晚了，按 {today} 报价）"
    return v, f'按 bid 卖出{late}', snap


def settle(today):
    p = load()
    errs, done, keep, post = [], [], [], []
    for o in p['open']:
        if o['exit_et'] > today:
            keep.append(o)
            continue
        try:
            v, how, snap = _exit_value_per_pair(o, today, errs)
        except Exception as e:
            errs.append(f"{o['ticker']} 模拟盘结算失败，留到下次：{str(e)[:120]}")
            keep.append(o)
            continue
        if snap and o['kind'] == 'signal':
            post.append(snap)
        cost = o['entry_cost_per_pair']
        r = v / cost - 1
        spot_exit = snap['spot'] if snap else None
        move = abs(spot_exit / o['spot_entry'] - 1) * 100 if spot_exit else None
        o.update({'settled_et': today, 'settled_bj': K.bj_now_str(), 'exit_value_per_pair': round(v, 2),
                  'r_per_unit': round(r, 4), 'pnl_usd': round((v - cost) * o['pairs'], 2), 'settle_note': how,
                  'spot_exit': spot_exit, 'actual_move_pct': round(move, 2) if move is not None else None,
                  'move_vs_priced': round(move / o['expected_move_pct'], 3) if move and o.get('expected_move_pct') else None})
        done.append(o)
    if post:
        record_snapshots(None, today, post, phase='post')
    p['open'] = keep
    p['closed'].extend(done)
    save(p)
    return [{k: o[k] for k in ('ticker', 'kind', 'pairs', 'r_per_unit', 'pnl_usd', 'settle_note')} for o in done], errs


def stats(rows, equity_based):
    if not rows:
        return {'n': 0}
    rs = [o['r_per_unit'] for o in rows]
    out = {'n': len(rows), 'hit_rate_pct': round(100 * sum(1 for r in rs if r > 0) / len(rs), 1),
           'avg_r_per_unit_pct': round(100 * sum(rs) / len(rs), 1)}
    rows = sorted(rows, key=lambda o: (o['settled_et'], o['ticker']))
    if equity_based:   # 真金额曲线：按组数的盈亏累加
        eq, peak, mdd = START_EQUITY, START_EQUITY, 0.0
        for o in rows:
            eq += o['pnl_usd']
            peak = max(peak, eq)
            mdd = min(mdd, eq / peak - 1)
        out['equity_end_vs_start_pct'] = round((eq / START_EQUITY - 1) * 100, 1)
    else:              # 信号曲线：每笔按 1 单位权利金等权，累计收益单位
        cum, peak, mdd = 0.0, 0.0, 0.0
        for o in rows:
            cum += o['r_per_unit']
            peak = max(peak, cum)
            mdd = min(mdd, cum - peak)
        out['cum_units'] = round(cum, 2)
    out['max_drawdown'] = round(mdd * 100, 1) if equity_based else round(mdd, 2)
    out['max_drawdown_unit'] = '% 资金' if equity_based else '单位权利金'
    return out


def report(if_settled_today=False):
    p = load()
    closed = p['closed']
    today = K.et_now().date().isoformat()
    if if_settled_today and not any(o['settled_et'] == today for o in closed):
        return None
    pos = [o for o in closed if o['kind'] == 'position']
    sig = [o for o in closed if o['kind'] == 'signal']
    out = {'as_of_bj': K.bj_now_str(), 'open': len(p['open']),
           'positions': stats(pos, True),
           'signals_all': stats(sig, False),
           'signals_pass': stats([o for o in sig if o['verdict'] == 'pass'], False),
           'signals_no_bet': stats([o for o in sig if o['verdict'] != 'pass'], False)}
    calib = [o['move_vs_priced'] for o in sig if o.get('move_vs_priced') is not None]
    if calib:
        out['actual_move_vs_priced_mean'] = round(sum(calib) / len(calib), 3)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('cmd', choices=['report', 'settle'])
    ap.add_argument('--if-settled-today', action='store_true')
    a = ap.parse_args()
    if a.cmd == 'settle':
        done, errs = settle(K.et_now().date().isoformat())
        print(json.dumps({'settled': done, 'errors': errs}, ensure_ascii=False))
        return 2 if errs else 0
    r = report(a.if_settled_today)
    if r is not None:
        print(json.dumps(r, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
