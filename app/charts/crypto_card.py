#!/usr/bin/env python3
"""加密货币研判卡：Binance 公开日 K（UTC 日界）→ 与个股卡同一套规则 → 长图 PNG。

长桥账户没有加密货币行情权限（BTCUSD.HAS 报 no quote access），所以行情走 Binance 公开接口，
不登录、不用 key。版式复用 templates/stock.html；估值/财报几格换成加密货币适用的数字。

用法（在 workspace 根目录）：
  python3 -I scripts/charts/crypto_card.py BTC ETH --data-only     # 打印摘要
  python3 -I scripts/charts/crypto_card.py BTC --notes notes.json  # 出图；notes 格式同个股卡
  --closed 只用已收完的日线（默认包含当前 UTC 日内这根，图上标「日内」）
"""
import argparse
import datetime as dt
import json
import math
import os
import site
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.append(site.getusersitepackages())

import common as C  # noqa: E402
import stock_card as S  # noqa: E402

NAMES = {"BTC": "比特币", "ETH": "以太坊", "SOL": "Solana", "BNB": "BNB", "XRP": "XRP", "DOGE": "狗狗币"}
API = "https://api.binance.com/api/v3/"


def binance_bars(base):
    bars, start = [], 1500000000000
    while True:
        d = C.http_json(API + "klines?symbol=%sUSDT&interval=1d&limit=1000&startTime=%d" % (base, start),
                        src="Binance %sUSDT 日 K" % base)
        if not d:
            break
        for k in d:
            bars.append({"d": dt.datetime.utcfromtimestamp(k[0] / 1000).date().isoformat(), "o": float(k[1]),
                         "h": float(k[2]), "l": float(k[3]), "c": float(k[4]), "v": float(k[5]),
                         "amt": float(k[7]), "close_ms": k[6]})
        if len(d) < 1000:
            break
        start = d[-1][0] + 1
    return bars


def vol_block(s, i):
    def ann(j):
        sg = s.sigma(20, j + 1)
        return sg * math.sqrt(365) if sg else None  # 7×24 交易，年化用 365
    v = ann(i)
    hist = [x for x in (ann(j) for j in range(max(21, i - 1095), i)) if x]
    p = 100 * sum(1 for x in hist if x < v) / len(hist) if hist and v else None
    tag = "" if p is None else ("极端" if p >= 90 else "偏高" if p >= 70 else "正常" if p >= 30 else "偏低")
    return {"ann20": C.r(v * 100, 1) if v else None, "pctile_3y": C.r(p, 0), "tag": tag,
            "amp": C.r((s.h[i] - s.l[i]) / s.c[i - 1] * 100, 2)}


def build(base, closed_only=False):
    base = base.upper().replace("USDT", "")
    raw = binance_bars(base)
    if len(raw) < 300:
        raise SystemExit("Binance 没有 %sUSDT 足够的日 K（%d 根）" % (base, len(raw)))
    now_ms = time.time() * 1000
    intraday = raw[-1]["close_ms"] > now_ms
    bs = raw[:-1] if (intraday and closed_only) else raw
    intraday = intraday and not closed_only
    s = C.Series(bs)
    i = len(bs) - 1
    c, pc = s.c[i], s.c[i - 1]
    d = bs[-1]["d"]
    yi = [j for j in range(len(bs)) if bs[j]["d"] >= d[:4] + "-01-01"]
    jh = max(yi, key=lambda j: s.h[j])
    ja = max(range(len(bs)), key=lambda j: s.h[j])
    streak, k = 0, i
    while k > 0 and s.c[k] < s.c[k - 1]:
        streak += 1
        k -= 1
    ytd_dd = C.pct(c, s.h[jh])
    dd_tag = ("贴近高点" if ytd_dd > -3 else "小幅回撤" if ytd_dd > -10 else "回调" if ytd_dd > -25
              else "深度回调" if ytd_dd > -45 else "腰斩")
    price = {"last": c, "prev_close": pc, "high": s.h[i], "low": s.l[i], "chg_pct": C.r(C.pct(c, pc), 2),
             "close_src": "quote.binance" if not intraday else "quote.binance(日内)",
             "ytd_high": s.h[jh], "ytd_high_date": bs[jh]["d"], "ytd_drawdown": C.r(ytd_dd, 1), "dd_tag": dd_tag,
             "streak_down": streak, "streak_pct": C.r(C.pct(s.c[i], s.c[i - streak]), 1) if streak else None}
    up, dn_all, meta = C.key_levels(s, i, 3, 10)
    dn = dn_all[:3]
    sg = s.sigma(20, i) or 0.03
    stops = [x for x in dn_all if abs(x["dist_pct"]) >= 100 * sg][:2]
    for x in stops:
        x["why"] = "first" if x is stops[0] else "second"
    if not stops:
        stops = [{"price": c * (1 - 2 * sg), "labels": ["2 倍日波动"], "dist_pct": C.r(-200 * sg, 2), "why": "vol"}]
    level, idx = C.find_samples(s, i, 260, max(S.FWD))
    md = 0.5 * sg * S.HORIZON ** 0.5
    tu, td = C.pick_target(up, c, md), C.pick_target(dn, c, md)
    sc = None
    if tu and td:
        sc = C.scenarios(s, idx, S.HORIZON, tu["price"] / c - 1, 1 - td["price"] / c)
        sc.update({"up_target": tu["price"], "down_target": td["price"], "min_dist_pct": C.r(md * 100, 2)})
        sc.update(C.scenarios_ci(s, idx, S.HORIZON, tu["price"] / c - 1, 1 - td["price"] / c, C.eligible(260, i, max(S.FWD))))
    now = C.now_bj()
    amt24 = bs[-1]["amt"] if not intraday else sum(b["amt"] for b in bs[-1:])
    crypto = {"ath": s.h[ja], "ath_date": bs[ja]["d"], "ath_dd": C.r(C.pct(c, s.h[ja]), 1),
              "chg7": C.r(C.pct(c, s.c[i - 7]), 1), "chg30": C.r(C.pct(c, s.c[i - 30]), 1),
              "chg90": C.r(C.pct(c, s.c[i - 90]), 1), "amt": amt24,
              "amt20": sum(b["amt"] for b in bs[i - 20:i]) / 20}
    qt = ("UTC %s 日内（北京 %s 取数）" % (d[5:], now.strftime("%m-%d %H:%M")) if intraday
          else "UTC %s 收盘（北京 %s 08:00）" % (d[5:], (dt.date.fromisoformat(d) + dt.timedelta(days=1)).strftime("%m-%d")))
    data = {
        "tool": "crypto_card", "crypto": crypto, "symbol": base + ".CRYPTO", "name": NAMES.get(base, base),
        "exchange": "Binance", "exchange_cn": "Binance %s/USDT" % base, "currency": "USDT",
        "date": d, "weekday": C.weekday_cn(d), "intraday": intraday, "bars_total": len(bs), "first_date": bs[0]["d"],
        "generated_at": now.isoformat(timespec="seconds"), "generated_hm": now.strftime("%H:%M"), "quote_time": qt,
        "price": price, "valuation": {"pe": None, "pct_cheaper": None, "tag": "", "mktcap": None}, "vol": vol_block(s, i),
        "fund": {}, "consensus": None, "ratings": None,
        "layers": C.layers(s, i, C.LAYERS_STOCK), "levels_up": up, "levels_down": dn, "levels_meta": meta,
        "stops": stops, "ma_dist": [{"n": n, "dist": C.r(C.pct(c, s.ma(n, i)), 1)} for _, n in C.LAYERS_STOCK],
        "scenarios": sc, "history": {"n": len(idx), "level": level, "low_sample": len(idx) < C.MIN_SAMPLES,
                                      "fwd": [C.fwd_stats_ci(s, idx, h, C.eligible(260, i, max(S.FWD))) for h in S.FWD]},
        "params": {"horizon": S.HORIZON, "fwd": S.FWD, "min_samples": C.MIN_SAMPLES}, "news": [],
        "errors": C.errors,
    }
    data["auto"] = S.auto_text(data)
    return data


def money(x):
    return "%.1f 亿美元" % (x / 1e8) if x >= 1e8 else "%.0f 万美元" % (x / 1e4)


def ctx(dd, notes):
    cx = S.ctx(dd, notes)
    k = dd["crypto"]
    cards = [
        {"t": "近 7 日 %+.1f%% · 30 日 %+.1f%%" % (k["chg7"], k["chg30"]), "s": "近 90 日 %+.1f%%" % k["chg90"]},
        {"t": "距历史高点 %+.1f%%" % k["ath_dd"], "s": "%s 高点 %s" % (k["ath_date"], cx["fmt"](k["ath"]))},
    ]
    rk = (notes or {}).get("risk") or S.auto_risk(dd)
    cards.append({"t": rk["title"], "s": rk.get("sub", "")} if rk else {"t": "风险点：待补", "s": "由点评补充"})
    cx["cards"] = cards
    cx["crypto"] = k
    cx["crypto_amt"] = money(k["amt"])
    cx["crypto_amt_ratio"] = k["amt"] / k["amt20"] if k["amt20"] else None
    import render as R
    cx["wm"] = R.watermark_svg("巴菲特 · 加密货币研判 · 非投资建议 · 出图 %s" % dd["generated_hm"])
    cx["srcs"] = "Binance 公开日 K（%s/USDT，%s 起 %d 根，UTC 日界）" % (dd["symbol"].split(".")[0], dd["first_date"], dd["bars_total"])
    return cx


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("symbols", nargs="*", default=["BTC"])
    ap.add_argument("--closed", action="store_true", help="只用已收完的日线")
    ap.add_argument("--notes")
    ap.add_argument("--data", nargs="*")
    ap.add_argument("--data-only", action="store_true")
    a = ap.parse_args()
    t0 = time.time()
    dds = ([json.load(open(p, encoding="utf-8")) for p in a.data] if a.data
           else C.par(*[(lambda b=b: build(b, a.closed)) for b in a.symbols]))
    for dd in dds:
        C.dump(dd, os.path.join(C.OUT_DIR, "%s-%s研判.json" % (dd["date"], dd["symbol"])))
    t1 = time.time()
    if a.data_only:
        print(json.dumps({"seconds": round(t1 - t0, 1), "brief": [S.brief(d) for d in dds]}, ensure_ascii=False, indent=1))
        return
    import render as R
    now = C.now_bj()
    jobs = []
    for dd in dds:
        dd.setdefault("data_at", dd["generated_at"])
        dd["generated_at"], dd["generated_hm"] = now.isoformat(timespec="seconds"), now.strftime("%H:%M")
        name = "%s-%s研判" % (dd["date"], dd["symbol"])
        jobs.append((R.render_html("stock.html", ctx(dd, S.load_notes(a.notes, dd["symbol"]))),
                     os.path.join(C.OUT_DIR, name + ".png"), os.path.join(C.CACHE_DIR, name + ".html")))
    checks = R.screenshot_many(jobs, width=860)
    res = [{"symbol": dd["symbol"], "png": j[1], "check": chk, "errors": dd["errors"]} for dd, j, chk in zip(dds, jobs, checks)]
    print(json.dumps({"seconds": {"data": round(t1 - t0, 1), "render": round(time.time() - t1, 1)}, "cards": res},
                     ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
