#!/usr/bin/env python3
"""个股研判卡：取数 → JSON → (+投顾点评) → 长图 PNG。A 股 / 港股 / 美股通用。

用法（在 workspace 根目录）：
  python3 -I scripts/charts/stock_card.py NVDA.US                 # 最近一个已收盘交易日
  python3 -I scripts/charts/stock_card.py 9866.HK --date 2026-12-08
  python3 -I scripts/charts/stock_card.py NVDA.US --notes notes.json   # 带点评出图
  加 --data-only 只出 JSON；--data 复用已生成的 JSON 只换点评。

只读：长桥 quote / kline / static / calc-index / financial-report / valuation / consensus /
institution-rating。没有任何下单代码。
"""
import argparse
import datetime as dt
import json
import math
import os
import re
import site
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.append(site.getusersitepackages())

import common as C  # noqa: E402

HORIZON = 10          # 三剧本窗口（交易日）
FWD = (20, 120)       # 同类形态回测的两个窗口
EXCH = {"NASD": "纳斯达克", "NYSE": "纽交所", "AMEX": "美交所", "SEHK": "港交所", "SSE": "上交所",
        "SZSE": "深交所", "ARCA": "NYSE Arca"}
CCY = {"USD": "美元", "HKD": "港元", "CNY": "元"}


def money(x, ccy):
    if x is None:
        return "—"
    unit = CCY.get(ccy, ccy or "")
    a = abs(x)
    if a >= 1e12:
        return "%.2f 万亿%s" % (x / 1e12, unit)
    if a >= 1e8:
        return "%s 亿%s" % (("%.0f" if a >= 1e11 else "%.1f") % (x / 1e8), unit)
    if a >= 1e4:
        return "%.0f 万%s" % (x / 1e4, unit)
    return "%.0f %s" % (x, unit)


def fin_quarterly(symbol):
    d = C.lb("financial-report", symbol, "--kind", "IS", "--report", "qf")
    if not d:
        return None
    acc = {}
    for ind in d.get("list", {}).get("IS", {}).get("indicators", []):
        for a in ind.get("accounts", []):
            acc[a["field"]] = a.get("values") or []
    return acc


def ttm(vals):
    xs = [C.f(v.get("value")) for v in vals[:4]]
    return sum(xs) if len(xs) == 4 and None not in xs else None


def fundamentals(symbol, ccy):
    out = {"src": "长桥 financial-report（季度）"}
    acc = fin_quarterly(symbol)
    if not acc:
        return out
    rev, np_ = acc.get("OperatingRevenue", []), acc.get("NetProfit", [])
    if rev:
        q = rev[0]
        out["rev_q"] = {"period": q.get("period"), "value": C.f(q.get("value")), "yoy": C.r(C.f(q.get("yoy")), 1),
                        "text": money(C.f(q.get("value")), ccy)}
        if len(rev) > 1 and C.f(rev[1].get("value")):
            out["rev_q"]["qoq"] = C.r(C.pct(C.f(q.get("value")), C.f(rev[1].get("value"))), 1)
    gm = acc.get("GrossMgn", [])
    if gm:
        out["gross_margin"] = C.r(C.f(gm[0].get("value")), 1)
    t_np, t_rev = ttm(np_), ttm(rev)
    out["np_ttm"] = t_np
    out["np_ttm_text"] = money(t_np, ccy)
    out["net_margin_ttm"] = C.r(100 * t_np / t_rev, 1) if t_np is not None and t_rev else None
    out["periods_ttm"] = [v.get("period") for v in np_[:4]]
    return out


def consensus_next(symbol, ccy, last_rev):
    d = C.lb("consensus", symbol)
    if not d or not d.get("list"):
        return None
    for it in reversed(d["list"]):
        det = {x["key"]: x for x in it.get("details", [])}
        rv = det.get("revenue")
        if rv and not rv.get("actual") and C.f(rv.get("estimate")):
            est = C.f(rv["estimate"])
            eps = C.f((det.get("eps") or {}).get("estimate"))
            return {"period": it.get("period_text"), "revenue": est, "revenue_text": money(est, d.get("currency") or ccy),
                    "qoq": C.r(C.pct(est, last_rev), 1) if last_rev else None, "eps": C.r(eps, 2) if eps is not None else None,
                    "src": "长桥一致预期"}
    return None


def ratings(symbol):
    d = C.lb("institution-rating", symbol)
    try:
        ev = d["analyst"]["evaluate"]
        tg = d["analyst"]["target"]
    except (TypeError, KeyError):
        return None
    if not ev or not ev.get("total"):  # 无机构覆盖的小票：评级为空
        return None
    tg = tg or {}
    buy = (ev.get("buy") or 0) + (ev.get("over") or 0)
    return {"total": ev.get("total"), "buy": buy, "hold": ev.get("hold"), "sell": (ev.get("sell") or 0) + (ev.get("under") or 0),
            "target_low": C.f(tg.get("lowest_price")), "target_high": C.f(tg.get("highest_price")), "src": "长桥机构评级"}


def pe_block(symbol, last_price, eps_ttm):
    ci = C.lb("calc-index", symbol, "--fields", "pe,pb,mktcap")
    pe = pb = mcap = None
    if ci:
        pe, pb, mcap = C.f(ci[0].get("pe")), C.f(ci[0].get("pb")), C.f(ci[0].get("mktcap"))
    hist = C.lb("valuation", symbol, "--history", "--range", "10")
    pct_cheaper = n = years = None
    try:
        lst = [C.f(x["value"]) for x in hist["metrics"]["pe"]["list"]]
        ts = [int(x["timestamp"]) for x in hist["metrics"]["pe"]["list"]]
        lst = [x for x in lst if x is not None and x > 0]
        if pe and pe > 0 and lst:
            pct_cheaper = C.r(100 * sum(1 for x in lst if x > pe) / len(lst), 1)
            n = len(lst)
            years = C.r((max(ts) - min(ts)) / 86400 / 365.25, 1)
    except (TypeError, KeyError):
        pass
    if pe is None:
        tag = "未取到"
    elif pe <= 0:
        tag = ""
    elif pct_cheaper is None:
        tag = ""
    elif pct_cheaper >= 90:
        tag = "历史低位"
    elif pct_cheaper >= 70:
        tag = "历史偏低"
    elif pct_cheaper > 30:
        tag = "历史中位"
    elif pct_cheaper > 10:
        tag = "历史偏高"
    else:
        tag = "历史高位"
    return {"pe": C.r(pe, 2), "pb": C.r(pb, 2), "mktcap": mcap, "pct_cheaper": pct_cheaper, "hist_n": n,
            "hist_years": years, "tag": tag, "src": "长桥 calc-index / valuation"}


def vol_block(s, i):
    def ann(j):
        sg = s.sigma(20, j + 1)
        return sg * math.sqrt(252) if sg else None
    v = ann(i)
    hist = [ann(j) for j in range(max(21, i - 750), i)]
    hist = [x for x in hist if x]
    p = 100 * sum(1 for x in hist if x < v) / len(hist) if hist and v else None
    if p is None:
        tag = ""
    elif p >= 90:
        tag = "极端"
    elif p >= 70:
        tag = "偏高"
    elif p >= 30:
        tag = "正常"
    else:
        tag = "偏低"
    amp = (s.h[i] - s.l[i]) / s.c[i - 1] * 100
    return {"ann20": C.r(v * 100, 1) if v else None, "pctile_3y": C.r(p, 0), "tag": tag, "amp": C.r(amp, 2)}


def prefetch_many(symbols):
    """多只一起取数：支持多代码的命令（quote / calc-index / static）合并成一次请求，
    其余命令和 K 线全部并发发出（总速率由 common.lb 的限速器控制）。后面的串行代码直接命中进程内缓存。"""
    syms = list(dict.fromkeys(symbols))
    multi = [("quote",), ("calc-index", "--fields", "pe,pb,mktcap")]

    def batch(cmd):
        args = (cmd[0], *syms, *cmd[1:])
        rows = C.lb(*args) or []
        by = {r.get("symbol"): r for r in rows if isinstance(r, dict)}
        for sy in syms:
            if sy in by:
                C.seed((cmd[0], sy, *cmd[1:]), [by[sy]])

    def static_batch():  # static 按天缓存，单独一条命令拿全部
        rows = C.lb("static", *syms, "--lang", "zh-CN") or []
        by = {r.get("symbol"): r for r in rows if isinstance(r, dict)}
        for sy in syms:
            if sy in by:
                C.seed(("static", sy, "--lang", "zh-CN"), [by[sy]])

    per = []
    for sy in syms:
        per += [("financial-report", sy, "--kind", "IS", "--report", "qf"), ("consensus", sy),
                ("institution-rating", sy), ("valuation", sy, "--history", "--range", "10"),
                ("news", sy, "--lang", "zh-CN")]
    C.par(*([lambda m=m: batch(m) for m in multi] + [static_batch]
            + [(lambda sy=sy: C.ratio_bars(sy)) for sy in syms]
            + [(lambda b=b: C.daily_bars(b, adjust="none")) for b in {C.benchmark_of(sy)[0] for sy in syms}]
            + [(lambda a=a: C.lb(*a)) for a in per]), workers=16)


def prefetch(symbol):
    prefetch_many([symbol])


def news_titles(symbol, d, days=30, n=6):
    raw = C.lb("news", symbol, "--lang", "zh-CN") or []
    end = dt.datetime.fromisoformat(d) + dt.timedelta(days=1)
    out = []
    for x in raw if isinstance(raw, list) else []:
        try:
            t = dt.datetime.fromtimestamp(int(x.get("published_at")), C.BJ).replace(tzinfo=None)
        except (TypeError, ValueError):
            continue
        if end - dt.timedelta(days=days) <= t <= end:
            out.append({"date": t.strftime("%m-%d"), "title": x.get("title")})
    return out[:n]


def build(symbol, date_iso=None):
    symbol = symbol.upper()
    market = C.market_of(symbol)
    prefetch(symbol)
    st = (C.lb("static", symbol, "--lang", "zh-CN") or [{}])[0]
    ccy = st.get("currency")
    bars = C.ratio_bars(symbol)
    full = list(bars)
    bs, intraday = C.cut_bars(bars, symbol, date_iso)
    d = bs[-1]["d"]
    q = (C.lb("quote", symbol) or [None])[0]
    later = [b for b in full if b["d"] > d]
    close_src = "kline(比例复权)"
    if q:
        if not later and not intraday:
            bs[-1]["c"] = C.f(q["last"]); close_src = "quote.last"
        elif len(later) == 1:
            bs[-1]["c"] = C.f(q["prev_close"]); close_src = "quote.prev_close"
    s = C.Series(bs)
    i = len(bs) - 1
    c, pc = s.c[i], s.c[i - 1]
    year0 = d[:4] + "-01-01"
    yi = [j for j in range(len(bs)) if bs[j]["d"] >= year0]
    jh = max(yi, key=lambda j: s.h[j])
    streak, k = 0, i
    while k > 0 and s.c[k] < s.c[k - 1]:
        streak += 1
        k -= 1
    streak_pct = C.pct(s.c[i], s.c[i - streak]) if streak else None
    ytd_drawdown = C.pct(c, s.h[jh])
    if ytd_drawdown > -3:
        dd_tag = "贴近高点"
    elif ytd_drawdown > -10:
        dd_tag = "小幅回撤"
    elif ytd_drawdown > -25:
        dd_tag = "回调"
    elif ytd_drawdown > -45:
        dd_tag = "深度回调"
    else:
        dd_tag = "腰斩"
    price = {"last": c, "prev_close": pc, "high": s.h[i], "low": s.l[i], "chg_pct": C.r(C.pct(c, pc), 2), "close_src": close_src,
             "ytd_high": s.h[jh], "ytd_high_date": bs[jh]["d"], "ytd_drawdown": C.r(ytd_drawdown, 1), "dd_tag": dd_tag,
             "streak_down": streak, "streak_pct": C.r(streak_pct, 1)}
    fund = fundamentals(symbol, ccy)
    last_rev = (fund.get("rev_q") or {}).get("value")
    up, dn_all, meta = C.key_levels(s, i, 3, 10)
    dn = dn_all[:3]
    sg1 = s.sigma(20, i) or 0.02
    stops = [x for x in dn_all if abs(x["dist_pct"]) >= 100 * sg1][:2]
    for x in stops:
        x["why"] = "first" if x is stops[0] else "second"
    if not stops:  # 下方没有离开 1 倍日波动的结构位：用波动率给一个
        p2 = c * (1 - 2 * sg1)
        stops = [{"price": p2, "labels": ["2 倍日波动"], "dist_pct": C.r(-200 * sg1, 2), "why": "vol"}]
    ma_dist = [{"n": n, "dist": C.r(C.pct(c, s.ma(n, i)), 1)} for _, n in C.LAYERS_STOCK]
    start = 260
    level, idx = C.find_samples(s, i, start, max(FWD))
    pool = C.eligible(start, i, max(FWD))       # 基准率样本池：同一段历史、不限形态
    sg = s.sigma(20, i) or 0.02
    min_dist = 0.5 * sg * HORIZON ** 0.5
    t_up, t_dn = C.pick_target(up, c, min_dist), C.pick_target(dn, c, min_dist)
    sc = None
    if t_up and t_dn:
        sc = C.scenarios(s, idx, HORIZON, t_up["price"] / c - 1, 1 - t_dn["price"] / c)
        sc.update({"up_target": t_up["price"], "down_target": t_dn["price"], "min_dist_pct": C.r(min_dist * 100, 2)})
        sc.update(C.scenarios_ci(s, idx, HORIZON, t_up["price"] / c - 1, 1 - t_dn["price"] / c, pool))
    bsym, bname = C.benchmark_of(symbol)
    try:
        beta = C.beta_vs(bs, C.daily_bars(bsym, adjust="none"), d)
    except Exception as e:  # noqa: BLE001
        beta = None
        C.errors.append({"src": "%s 对比指数 %s" % (symbol, bsym), "err": str(e)[:120]})
    if beta:
        beta.update({"bench": bsym, "bench_name": bname})
    now = C.now_bj()
    close_local = C.MARKET_CLOSE_LOCAL.get(market, "")
    qt = "%s %s 收盘" % (d[5:], close_local)
    if market == "US":
        bj_close = (dt.datetime.fromisoformat(d) + dt.timedelta(days=1)).strftime("%m-%d")
        qt = "%s 美股收盘（北京 %s 05:00）" % (d[5:], bj_close)
    data = {
        "tool": "stock_card", "symbol": symbol, "name": st.get("name") or symbol, "exchange": st.get("exchange"),
        "exchange_cn": EXCH.get(st.get("exchange"), st.get("exchange") or market), "currency": ccy,
        "date": d, "weekday": C.weekday_cn(d), "intraday": intraday, "bars_total": len(bs), "first_date": bs[0]["d"],
        "generated_at": now.isoformat(timespec="seconds"), "generated_hm": now.strftime("%H:%M"), "quote_time": qt,
        "price": price, "valuation": pe_block(symbol, c, C.f(st.get("eps_ttm"))), "vol": vol_block(s, i),
        "fund": fund, "consensus": consensus_next(symbol, ccy, last_rev), "ratings": ratings(symbol),
        "layers": C.layers(s, i, C.LAYERS_STOCK), "levels_up": up, "levels_down": dn, "levels_meta": meta, "stops": stops, "ma_dist": ma_dist,
        "scenarios": sc, "history": {"n": len(idx), "level": level, "low_sample": len(idx) < C.MIN_SAMPLES,
                                      "fwd": [C.fwd_stats_ci(s, idx, h, pool) for h in FWD]},
        "beta": beta,
        "params": {"horizon": HORIZON, "fwd": FWD, "min_samples": C.MIN_SAMPLES},
        "news": news_titles(symbol, d),
        "errors": [e for e in C.errors if symbol in e.get("src", "")],
    }
    data["auto"] = auto_text(data)
    return data


def auto_text(dd):
    L = dd["layers"]
    same = len({x["dir"] for x in L}) == 1
    if same:
        lay = "四层同为" + L[0]["dir_short"]
    else:
        cnt = [("向下", sum(x["dir"] == "down" for x in L)), ("向上", sum(x["dir"] == "up" for x in L)),
               ("方向交错", sum(x["dir"] in ("rebound", "pullback") for x in L))]
        lay = "、".join("%d 层%s" % (n, t) for t, n in cnt if n)
    md = "、".join("%d 日 %+.1f%%" % (x["n"], x["dist"]) for x in dd["ma_dist"] if x["dist"] is not None)
    layer = "全历史 %d 根日 K 按同一规则判定，%s。收盘相对均线：%s。" % (dd["bars_total"], lay, md)
    h = dd["history"]
    bt = ""
    if h["n"]:
        f20, f120 = h["fwd"]
        parts = []
        for x in h["fwd"]:
            seg = "后 %d 日中位 %+.1f%%、上涨概率 %.0f%%" % (x["h"], x["median"], x["up_prob"])
            if x.get("ci_note"):
                br = x.get("base_rate")
                seg += "（%s%s）" % (x["ci_note"], "，全历史基准 %.0f%%" % br["up_prob"] if br else "")
            elif x.get("up_ci"):
                seg += "（%d%% 区间 %.0f–%.0f%%" % (round(C.CI_LEVEL * 100), x["up_ci"][0], x["up_ci"][1])
                br = x.get("base_rate")
                seg += "，全历史基准 %.0f%%）" % br["up_prob"] if br else "）"
            parts.append(seg)
        blocks = (h["fwd"][0].get("blocks") if h["fwd"] else None)
        bt = "同类形态回测 %d 次%s：%s。" % (h["n"], "（约 %d 段独立行情）" % blocks if blocks else "", "；".join(parts))
    b = dd.get("beta")
    if b:
        layer += " 相对%s（%d 日）：beta %.2f，个股 %+.1f%%、指数 %+.1f%%，超额 %+.1f%%。" % (
            b["bench_name"], b["n"], b["beta"], b["stock_ret"], b["bench_ret"], b["excess"])
    return {"layer": layer, "backtest": bt}


def rich(text):
    """点评里的 **重点** → 高亮；其余转义。"""
    import html as H
    t = H.escape(text or "")
    return re.sub(r"\*\*(.+?)\*\*", r"<b class='hl'>\1</b>", t)


def ctx(dd, notes):
    import render as R
    from markupsafe import Markup
    notes = notes or {}
    p, v, val, fu = dd["price"], dd["vol"], dd["valuation"], dd["fund"]
    ref = p["last"]
    fmt = lambda x: "—" if x is None else ("%.2f" % x if ref < 10000 else "%.0f" % x)  # noqa: E731
    cards = []
    rq = fu.get("rev_q")
    if rq:
        sub = "%s %s" % (rq["period"], rq["text"])
        if fu.get("gross_margin") is not None:
            sub += " · 毛利率 %.1f%%" % fu["gross_margin"]
        cards.append({"t": "营收同比 %s%%" % ("%+.0f" % rq["yoy"] if rq.get("yoy") is not None else "—"), "s": sub})
    else:
        cards.append({"t": "营收：未取到", "s": "长桥财报接口无数据"})
    cs = dd.get("consensus")
    if cs:
        sub = "较上季 %+.1f%%" % cs["qoq"] if cs.get("qoq") is not None else ""
        if cs.get("eps") is not None:
            sub += " · EPS 预期 %.2f" % cs["eps"]
        cards.append({"t": "%s 预期营收 %s" % (cs["period"], cs["revenue_text"]), "s": sub + " · 一致预期"})
    else:
        cards.append({"t": "一致预期：未取到", "s": "长桥 consensus 无下一期数据"})
    rk = notes.get("risk")
    rt = dd.get("ratings")
    if rk:
        cards.append({"t": rk.get("title", "风险点"), "s": rk.get("sub", "")})
    elif auto_risk(dd):
        ar = auto_risk(dd)
        cards.append({"t": ar["title"], "s": ar["sub"]})
    elif rt:
        cards.append({"t": "机构评级 %d 买 / %d 持 / %d 卖" % (rt["buy"], rt["hold"] or 0, rt["sell"]),
                      "s": "目标价 %s ~ %s" % (fmt(rt["target_low"]), fmt(rt["target_high"]))})
    else:
        cards.append({"t": "风险点：待补", "s": "由点评补充"})
    sc = dd.get("scenarios")
    scen = []
    def ci_line(k):
        ci, br = (sc.get("ci") or {}).get(k), sc.get("base_rate")
        bits = []
        if ci:
            bits.append("区间 %.0f–%.0f%%" % (ci[0], ci[1]))
        elif sc.get("ci_note"):
            bits.append("段数太少不给区间")
        if br:
            bits.append("基准 %d%%" % br[k])
        return " · ".join(bits)
    if sc and sc.get("n"):
        u, dn = sc["up_target"], sc["down_target"]
        scen = [
            {"k": "强势", "tone": "up", "t": "收盘站上 %s" % fmt(u), "p": sc["up"], "df": "+%.1f%%" % ((u / ref - 1) * 100), "ci": ci_line("up")},
            {"k": "基准", "tone": "base", "t": "%s ~ %s 区间反复" % (fmt(dn), fmt(u)), "p": sc["base"], "df": "%d 日内两边都没收到" % HORIZON, "ci": ci_line("base")},
            {"k": "弱势", "tone": "down", "t": "收盘跌破 %s" % fmt(dn), "p": sc["down"], "df": "%.1f%%" % ((dn / ref - 1) * 100), "ci": ci_line("down")},
        ]
    def chain(levels):
        return [{"p": fmt(x["price"]), "lab": x["labels"][0], "dist": x["dist_pct"]} for x in levels]
    dnl = dd["levels_down"]
    why = {"first": "收盘跌破：短线结构转弱", "second": "收盘跌破：本轮支撑失效", "vol": "下方结构位都在 1 倍日波动内，按 2 倍日波动给"}
    stop = [{"p": fmt(x["price"]), "t": why[x["why"]], "lab": x["labels"][0], "dist": x["dist_pct"]} for x in dd.get("stops", [])]
    h = dd["history"]
    srcs = "长桥 OpenAPI 全历史日 K（%s 起 %d 根，比例复权）· quote · 财报 · 一致预期 · 估值" % (dd["first_date"], dd["bars_total"])
    return {
        "d": dd, "p": p, "v": v, "val": val, "fu": fu, "cards": cards, "scen": scen, "hist": h,
        "up_chain": chain(dd["levels_up"]), "dn_chain": chain(dnl), "stop": stop, "fmt": fmt,
        "layer_text": Markup(rich(notes.get("layer_comment") or "")) if notes.get("layer_comment") else "",
        "layer_auto": dd["auto"]["layer"], "core": Markup(rich(notes.get("core") or "")) if notes.get("core") else "",
        "backtest": dd["auto"]["backtest"], "srcs": srcs, "money": money,
        "wm": R.watermark_svg("巴菲特 · 个股研判 · 非投资建议 · 出图 %s" % dd["generated_hm"]),
    }


def auto_risk(dd):
    """没写点评时第三张卡的兜底：按固定规则从数字里挑风险点，最多两条。"""
    fu, v, p, rt = dd["fund"], dd["vol"], dd["price"], dd.get("ratings")
    items = []
    if fu.get("np_ttm") is not None and fu["np_ttm"] < 0:
        items.append(("持续亏损", "TTM 净利 %s，净利率 %.1f%%" % (fu["np_ttm_text"], fu.get("net_margin_ttm") or 0)))
    rq = fu.get("rev_q") or {}
    if rq.get("yoy") is not None and rq["yoy"] <= -20:
        items.append(("营收下滑", "%s 营收同比 %+.0f%%" % (rq["period"], rq["yoy"])))
    if v.get("tag") in ("极端", "偏高"):
        items.append(("高波动", "20 日年化 %.0f%%，近 3 年 %.0f 分位" % (v["ann20"], v["pctile_3y"])))
    if p["ytd_drawdown"] is not None and p["ytd_drawdown"] <= -45:
        items.append(("腰斩", "距年内高点 %.1f%%" % p["ytd_drawdown"]))
    if rt and rt["sell"] and rt["sell"] >= rt["buy"]:
        items.append(("机构偏空", "%d 卖 / %d 买" % (rt["sell"], rt["buy"])))
    if not items:
        return None
    return {"title": "风险点：" + " + ".join(t for t, _ in items[:2]), "sub": "；".join(s for _, s in items[:2])}


def brief(dd):
    """给投顾写点评用的摘要：一屏看完一只票的关键数字和近 30 天新闻标题。"""
    p, fu, v, val = dd["price"], dd["fund"], dd["vol"], dd["valuation"]
    rq = fu.get("rev_q") or {}
    f = lambda x: None if x is None else round(x, 2)  # noqa: E731
    return {
        "symbol": dd["symbol"], "name": dd["name"], "date": dd["date"],
        "price": [f(p["last"]), p["chg_pct"], "昨收", f(p["prev_close"]), "高", f(p["high"]), "低", f(p["low"])],
        "ytd": [p["ytd_drawdown"], p["ytd_high_date"], f(p["ytd_high"])],
        "pe": val["pe"], "mktcap": val["mktcap"], "rev_q": [rq.get("period"), rq.get("text"), rq.get("yoy")],
        "np_ttm": fu.get("np_ttm_text"), "net_margin_ttm": fu.get("net_margin_ttm"),
        "vol": [v["ann20"], v["pctile_3y"], v["tag"]],
        "layers": ["%s%s/%s" % (l["name"], l["dir_short"], l["pos_text"][2:]) for l in dd["layers"]],
        "up": [(f(x["price"]), x["labels"][0]) for x in dd["levels_up"]],
        "down": [(f(x["price"]), x["labels"][0]) for x in dd["levels_down"]],
        "beta": dd.get("beta"),
        "scen": dd["scenarios"] and {
            k: dd["scenarios"].get(k)
            for k in ("n", "up", "base", "down", "up_target", "down_target", "base_rate", "ci", "ci_note", "blocks")
        },
        "hist": [dd["history"]["n"], dd["history"]["level"]["code"]] + [
            {
                "h": x.get("h"),
                "med": x.get("median"),
                "up": x.get("up_prob"),
                "up_ci": x.get("up_ci"),
                "base_up": (x.get("base_rate") or {}).get("up_prob"),
            }
            for x in dd["history"]["fwd"]
        ],
        "ratings": dd.get("ratings") and [dd["ratings"]["buy"], dd["ratings"]["hold"], dd["ratings"]["sell"]],
        "news": ["%s %s" % (x["date"], x["title"]) for x in dd.get("news", [])],
        "auto_risk": auto_risk(dd), "errors": dd["errors"],
    }


def load_notes(path, symbol):
    """notes 文件可以是单只的点评，也可以是 {代码: 点评} 的批量文件。"""
    if not path:
        return None
    n = json.load(open(path, encoding="utf-8"))
    if isinstance(n, dict) and symbol in n and isinstance(n[symbol], dict):
        return n[symbol]
    if isinstance(n, dict) and any(k in n for k in ("core", "risk", "layer_comment")):
        return n
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("symbols", nargs="*", help="一只或多只，例如 NVDA.US 9866.HK 600519.SH")
    ap.add_argument("--date")
    ap.add_argument("--notes", help="点评 JSON：单只 {core, risk{title,sub}, layer_comment}，或批量 {代码: {...}}")
    ap.add_argument("--data", nargs="*", help="复用已生成的数据 JSON（可多个），只换点评重出图")
    ap.add_argument("--data-only", action="store_true", help="只取数，打印每只的摘要（brief）")
    ap.add_argument("--out", help="只出一只时可指定 PNG 路径")
    a = ap.parse_args()
    t0 = time.time()
    if a.data:
        dds = [json.load(open(p, encoding="utf-8")) for p in a.data]
    else:
        if not a.symbols:
            ap.error("需要代码，例如 NVDA.US / 9866.HK / 600519.SH")
        syms = [x.upper() for x in a.symbols]
        prefetch_many(syms)
        dds = C.par(*[(lambda s=s: build(s, a.date)) for s in syms], workers=6)
    jpaths = []
    for dd in dds:
        name = "%s-%s研判" % (dd["date"], dd["symbol"])
        jpaths.append(C.dump(dd, os.path.join(C.OUT_DIR, name + ".json")))
    t1 = time.time()
    if a.data_only:
        print(json.dumps({"seconds": round(t1 - t0, 1), "data": jpaths, "brief": [brief(d) for d in dds]},
                         ensure_ascii=False, indent=1))
        return
    import render as R
    now = C.now_bj()  # 出图时刻 = 渲染时刻（复用旧 JSON 时取数时刻仍在 data_at）
    jobs = []
    for dd in dds:
        dd.setdefault("data_at", dd["generated_at"])
        dd["generated_at"], dd["generated_hm"] = now.isoformat(timespec="seconds"), now.strftime("%H:%M")
        name = "%s-%s研判" % (dd["date"], dd["symbol"])
        out = a.out if (a.out and len(dds) == 1) else os.path.join(C.OUT_DIR, name + ".png")
        jobs.append((R.render_html("stock.html", ctx(dd, load_notes(a.notes, dd["symbol"]))), out,
                     os.path.join(C.CACHE_DIR, name + ".html")))
    checks = R.screenshot_many(jobs, width=860)
    res = []
    for dd, (_, out, _), chk in zip(dds, jobs, checks):
        res.append({"symbol": dd["symbol"], "png": out, "check": chk + data_check(dd), "errors": dd["errors"]})
    print(json.dumps({"seconds": {"data": round(t1 - t0, 1), "render": round(time.time() - t1, 1)}, "cards": res},
                     ensure_ascii=False, indent=1))


def data_check(dd):
    """数字层面的自检：收盘价是否来自长桥 quote、关键字段是否缺失。"""
    out = []
    if not dd["price"]["close_src"].startswith("quote"):
        out.append("收盘价未与长桥 quote 对上（用的 %s）" % dd["price"]["close_src"])
    if not dd.get("scenarios") or not dd["scenarios"].get("n"):
        out.append("三剧本未算出")
    if dd["history"]["low_sample"]:
        out.append("同形态样本少于 30")
    if dd.get("scenarios") and dd["scenarios"].get("n") and not dd["scenarios"].get("base_rate"):
        out.append("三剧本基准率未算出")
    if dd["history"]["n"] and not all((x.get("up_ci") or x.get("ci_note")) and x.get("base_rate") for x in dd["history"]["fwd"]):
        out.append("同形态置信区间或基准率未算出")
    if dd["tool"] == "stock_card" and not dd.get("beta"):
        out.append("相对指数 beta 未算出")
    return out


if __name__ == "__main__":
    main()
