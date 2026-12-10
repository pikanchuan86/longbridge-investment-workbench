#!/usr/bin/env python3
"""v1 vs v2 用历史数据对比（2026-12-10）。只读本地文件，不联网。

A. 滚动样本外：每只票用前 j 期（j ≥ 8）做判断，看第 j+1 期实际结果；v1 规则 vs v2 规则。
   历史上没有逐期的实际 straddle 报价，成本用代理：实际 straddle 中间价 = ApexVol 定价 × K，
   单腿价差占中间价 SPREAD（进出各付一半）。K 取今天实测的 3 个值（AVGO 1.28、LULU 1.37、COST 1.27）附近。
   v2 的收缩基准只用其他票的「前 j 期」估，避免用到未来。
B. 回放 2026-12-09 那次扫描：用当时存下的 AVGO / LULU 实际报价，按 v2 重算。

用法：python3 -I scripts/kelly/validate.py
"""
import json
import os
import statistics as st
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kellylib as K  # noqa: E402

KDIR = K.kelly_dir()


def load_rows():
    h = json.load(open(os.path.join(KDIR, 'history.json'), encoding='utf-8'))['history']
    out = {}
    for t, v in h.items():
        rows = v['rows'] if isinstance(v, dict) else [[None, p, m] for p, m in v]
        rows = [(d, p, m) for d, p, m in rows]
        if len(rows) >= 12:
            out[t] = rows[-12:]
    return out


def v1_f(rows):
    w = [(m - p) / p for _, p, m in rows if m > p]
    l = [(p - m) / p for _, p, m in rows if m <= p]
    if not w or not l or sum(l) == 0:
        return None
    pr = len(w) / len(rows)
    b = (sum(w) / len(w)) / (sum(l) / len(l))
    return (b * pr - (1 - pr)) / b


def realized(m, p, k, spread):
    mid = p * k
    return K.payoff(m / p, p, 100, 100, mid * (1 + spread / 2), mid * spread / 2, 0)


def walk(H, k, spread, start=8):
    v1, v2, allq = [], [], []
    for j in range(start, 12):
        prior = K.shrink_params([K.ratios(r[:j]) for r in H.values()])
        for t, rows in H.items():
            past, (_, p, m) = rows[:j], rows[j]
            r_real = realized(m, p, k, spread)
            allq.append(r_real)
            f1 = v1_f(past)
            if f1 is not None and f1 > 0.10:
                v1.append((t, j, r_real, f1))
            xs_s, _, _ = K.shrink(K.ratios(past), prior)
            mid = p * k
            rs = [K.payoff(x, p, 100, 100, mid * (1 + spread / 2), mid * spread / 2, 0) for x in xs_s]
            if st.mean(rs) > 0 and K.p_mean_le0(rs) < K.GATE_P and K.log_kelly(rs) > 0:
                v2.append((t, j, r_real, K.log_kelly(rs) * K.fraction_for(len(rs))))
    return v1, v2, allq


def summ(sel):
    if not sel:
        return '0 笔'
    rs = [x[2] for x in sel]
    return f"{len(rs)} 笔，命中 {sum(r > 0 for r in rs) / len(rs):.0%}，平均每单位权利金 {st.mean(rs):+.1%}，最差 {min(rs):+.0%}"


def main():
    H = load_rows()
    print(f'历史表：{len(H)} 只票 × 12 期；滚动检验第 9–12 期（每只票 4 期，共 {len(H) * 4} 个样本外季度）\n')
    print('A. 滚动样本外（每笔 1 单位权利金等权）')
    for k, spread in ((1.0, 0.0), (1.0, 0.08), (1.25, 0.08), (1.30, 0.10)):
        v1, v2, allq = walk(H, k, spread)
        print(f'  成本 = 定价×{k}，单腿价差 {spread:.0%}：全部季度平均 {st.mean(allq):+.1%}')
        print(f'    v1（f*>10% 即强信号）：{summ(v1)}')
        print(f'    v2（扣成本+收缩+门槛）：{summ(v2)}')
    print('\nB. 回放 2026-12-09 扫描（当时存下的实际报价）')
    s = json.load(open(os.path.join(KDIR, 'scan-2026-12-09.json'), encoding='utf-8'))
    allr = {t: K.ratios(r) for t, r in H.items()}
    prior = K.shrink_params(list(allr.values()))
    for it in s['strong'] + s['grey']:
        d = it.get('depth')
        t = it['ticker']
        if not d or 'legs' not in d or t not in allr:
            print(f"  {t}：v1 f*={it['f_star_pct']}%，无报价可回放")
            continue
        L = d['legs']
        if not (L['C']['bid'] and L['P']['bid']):
            ask = L['C']['ask'] + L['P']['ask']
            note = '（有一腿没有买价，按 v2 直接判深度不达标）'
        else:
            note = ''
        ask = L['C']['ask'] + L['P']['ask']
        bid = L['C']['bid'] + L['P']['bid']
        xs_s, w, m_s = K.shrink(allr[t], prior)
        rs = [K.payoff(x, it['expected_move_pct'], d['spot'], d['strike'], ask, (ask - bid) / 2, 4 * K.COMMISSION_PER_CONTRACT) for x in xs_s]
        print(f"  {t}：v1 f*={it['f_star_pct']}% → v2 成本/ApexVol 定价 {d['straddle_pct_of_spot'] / it['expected_move_pct']:.2f}，"
              f"收缩后平均倍数 {m_s:.2f}（原 {st.mean(allr[t]):.2f}），扣成本期望 {st.mean(rs):+.1%}，"
              f"平均 ≤0 概率 {K.p_mean_le0(rs):.0%}，对数凯利 {K.log_kelly(rs):.1%}{note}")


if __name__ == '__main__':
    main()
