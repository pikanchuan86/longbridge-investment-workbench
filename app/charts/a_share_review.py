#!/usr/bin/env python3
"""A 股盘后复盘 & 走势判断：取数 → JSON → (+投顾点评) → 长图 PNG。

用法（在 workspace 根目录）：
  python3 -I scripts/charts/a_share_review.py                     # 最近一个已收盘交易日，先出数据 JSON
  python3 -I scripts/charts/a_share_review.py --date 2026-12-08   # 回放某天
  python3 -I scripts/charts/a_share_review.py --date 2026-12-08 --notes notes.json   # 带点评出图
  加 --data-only 只出 JSON 不出图；不给 --notes 时图上用脚本生成的事实句兜底。

只读：长桥 quote / kline；东方财富公开行情与涨停池。没有任何下单代码。
"""
import argparse
import json
import os
import site
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)  # -I 模式下手动加入本目录（只含自写代码）
sys.path.append(site.getusersitepackages())  # jinja2 / playwright 装在用户目录

import common as C  # noqa: E402
import breadth as B  # noqa: E402

INDICES = [("000001.SH", "上证"), ("399001.SZ", "深成"), ("399006.SZ", "创业板"), ("000688.SH", "科创50")]
MAIN = "000001.SH"
SAMPLE_START = "1997-01-01"   # 1996-12-16 起实行 10% 涨跌停，之前的形态不可比
HORIZON = 5                   # 三剧本与「5 日后」统计的窗口
BREADTH_MA = 10               # 「站上短期均线」的均线长度
EM_UT = "7eea3edcaed734bea9cbfc24409ed989"


# ---------------------------------------------------------------- 指数

def index_block(date_iso):
    quotes = {q["symbol"]: q for q in (C.lb("quote", *[s for s, _ in INDICES]) or [])}
    rows, series = [], {}
    for sym, name in INDICES:
        bars = C.daily_bars(sym, adjust="none")
        full = list(bars)
        bs, intraday = C.cut_bars(bars, sym, date_iso)
        d = bs[-1]["d"]
        # 收盘价以长桥 quote 为准（kline 指数收盘偶有 0.01 的舍入差）
        q = quotes.get(sym)
        close_src = "kline"
        if q:
            later = [b for b in full if b["d"] > d]
            if not later and not intraday:
                bs[-1]["c"] = C.f(q["last"]); close_src = "quote.last"
            elif len(later) == 1 and later[0]["d"] > d:
                bs[-1]["c"] = C.f(q["prev_close"]); close_src = "quote.prev_close"
        s = C.Series(bs)
        i = len(bs) - 1
        hi, lo, c, pc = s.h[i], s.l[i], s.c[i], s.c[i - 1]
        rp = (c - lo) / (hi - lo) if hi > lo else 0.5
        shape = "收在上沿" if rp >= 2 / 3 else ("收在中位" if rp >= 1 / 3 else "收在下沿")
        rows.append({"symbol": sym, "name": name, "date": d, "close": C.r(c, 2), "prev_close": C.r(pc, 2),
                     "chg_pct": C.r(C.pct(c, pc), 2), "high": C.r(hi, 2), "low": C.r(lo, 2),
                     "range_pos": C.r(rp * 100, 1), "shape": shape, "close_src": close_src,
                     "layers": C.layers(s, i, C.LAYERS_INDEX), "intraday": intraday})
        series[sym] = s
    return rows, series


def main_index_stats(s):
    i = len(s.c) - 1
    amt = [b["amt"] for b in s.bars]
    avg20 = sum(amt[i - 20:i]) / 20 if i >= 20 else None
    vol_ratio = amt[i] / avg20 if avg20 else None
    up, dn, meta = C.key_levels(s, i, 3, 2)
    start = next(j for j, b in enumerate(s.bars) if b["d"] >= SAMPLE_START)
    start = max(start, 260)
    level, idx = C.find_samples(s, i, start, HORIZON)
    sg = s.sigma(20, i) or 0.01
    min_dist = 0.5 * sg * HORIZON ** 0.5
    c = s.c[i]
    t_up = C.pick_target(up, c, min_dist)
    t_dn = C.pick_target(dn, c, min_dist)
    sc = None
    if t_up and t_dn:
        sc = C.scenarios(s, idx, HORIZON, t_up["price"] / c - 1, 1 - t_dn["price"] / c)
        sc.update({"up_target": C.r(t_up["price"], 2), "down_target": C.r(t_dn["price"], 2),
                   "min_dist_pct": C.r(min_dist * 100, 2)})
    hist = {"n": len(idx), "level": level, "next1": C.fwd_stats(s, idx, 1), "next5": C.fwd_stats(s, idx, HORIZON),
            "low_sample": len(idx) < C.MIN_SAMPLES, "since": s.bars[start]["d"]}
    return {"amount": amt[i], "amount_avg20": avg20, "vol_ratio": C.r(vol_ratio, 2),
            "levels_up": up, "levels_down": dn, "levels_meta": meta, "scenarios": sc, "history": hist,
            "sigma20_pct": C.r(sg * 100, 2)}


# ---------------------------------------------------------------- 全市场

def market_turnover(date_iso):
    """沪深两市成交额 = 上证综指成交额 + 深证综指(399106)成交额，长桥日 K。"""
    tot = {}
    for sym in ("000001.SH", "399106.SZ"):
        bs = [b for b in C.daily_bars(sym, start="2024-01-01", adjust="none") if b["d"] <= date_iso]
        if len(bs) < 2 or bs[-1]["d"] != date_iso:
            return None
        tot[sym] = (bs[-1]["amt"], bs[-2]["amt"])
    t = sum(v[0] for v in tot.values())
    y = sum(v[1] for v in tot.values())
    return {"amount": t, "amount_prev": y, "amount_chg_pct": C.r(C.pct(t, y), 1)}


def em_pool(kind, date_iso, sort):
    u = ("https://push2ex.eastmoney.com/%s?ut=%s&dpt=wz.ztzt&Pageindex=0&pagesize=10000&sort=%s&date=%s"
         % (kind, EM_UT, sort, date_iso.replace("-", "")))
    d = C.http_json(u, src="东财 " + kind)
    if d is None:
        return None
    return (d.get("data") or {}).get("pool") or []


def limit_stats(date_iso):
    zt, zb, dtp, yzt = C.par(lambda: em_pool("getTopicZTPool", date_iso, "fbt:asc"),
                             lambda: em_pool("getTopicZBPool", date_iso, "fbt:asc"),
                             lambda: em_pool("getTopicDTPool", date_iso, "fund:asc"),
                             lambda: em_pool("getYesterdayZTPool", date_iso, "zs:desc"))
    if zt is None or (not zt and not zb):
        return None  # 东财涨停池只保留近一段时间；查不到不编
    out = {"zt": len(zt), "zb": len(zb) if zb is not None else None, "dt": len(dtp) if dtp is not None else None}
    if zb is not None and (len(zt) + len(zb)):
        out["fail_rate"] = C.r(100 * len(zb) / (len(zt) + len(zb)), 1)
    if yzt:
        ztc = {x["c"] for x in zt}
        again = sum(1 for x in yzt if x["c"] in ztc)
        out.update({"yzt": len(yzt), "yzt_again": again, "yzt_again_pct": C.r(100 * again / len(yzt), 1),
                    "yzt_avg_chg": C.r(sum(x["zdp"] for x in yzt) / len(yzt), 2)})
    out["max_lbc"] = max((x.get("lbc") or 1 for x in zt), default=None)
    return out


# ---------------------------------------------------------------- 组装

def build(date_iso=None, no_backfill=False):
    # 先并发更新五个指数的日 K 和指数 quote，定下交易日；再把宽度、涨停池、成交额、指数计算一起并发跑
    C.par(*[(lambda s=s: C.daily_bars(s, adjust="none")) for s in [x for x, _ in INDICES] + ["399106.SZ"]],
          lambda: C.lb("quote", *[s for s, _ in INDICES]))
    d = date_iso or C.cut_bars(C.daily_bars(MAIN, adjust="none"), MAIN)[0][-1]["d"]
    log = lambda m: print(m, file=sys.stderr, flush=True)  # noqa: E731
    (rows, series), br, to, lim = C.par(lambda: index_block(d),
                                        lambda: B.compute(d, BREADTH_MA, allow_backfill=not no_backfill, log=log),
                                        lambda: market_turnover(d), lambda: limit_stats(d))
    if any(x["date"] != d for x in rows):
        raise SystemExit("四个指数最新交易日不一致：%s" % [(x["name"], x["date"]) for x in rows])
    main = main_index_stats(series[MAIN])
    sh = rows[0]
    now = C.now_bj()
    data = {"tool": "a_share_review", "date": d, "weekday": C.weekday_cn(d), "generated_at": now.isoformat(timespec="seconds"),
            "generated_hm": now.strftime("%H:%M"), "quote_time": "%s %s" % (d[5:], C.MARKET_CLOSE_LOCAL["SH"]),
            "intraday": sh["intraday"], "indices": rows, "main": main, "breadth": br, "turnover": to, "limits": lim,
            "errors": C.errors, "params": {"horizon": HORIZON, "breadth_ma": BREADTH_MA, "sample_start": SAMPLE_START,
                                             "min_samples": C.MIN_SAMPLES}}
    data["auto"] = auto_text(data)
    return data


def auto_text(dd):
    """脚本生成的事实句：没给点评时兜底，也给投顾当素材。只陈述数字，不下判断。"""
    sh = dd["indices"][0]
    br, lim, m = dd["breadth"], dd["limits"], dd["main"]
    ups = sum(1 for x in dd["indices"] if (x["chg_pct"] or 0) > 0)
    if br and br["traded"]:
        share = br["up"] / br["traded"]
        tag = "普涨" if share >= 0.7 else ("普跌" if share <= 0.3 else "涨跌分化")
    else:
        tag = "四大指数 %d 涨 %d 跌" % (ups, 4 - ups)
    lay = sh["layers"]
    head = "上证 %+.2f%%，%s；大方向%s，中期%s，当下%s。" % (
        sh["chg_pct"], sh["shape"], lay[0]["dir_short"], lay[1]["dir_short"], lay[2]["dir_short"])
    parts = []
    if br:
        parts.append("涨 %d / 跌 %d，中位 %+.2f%%" % (br["up"], br["down"], br["median_chg_pct"] or 0))
        if br["above_ma_pct"] is not None:
            parts.append("站上 %d 日线比例 %.1f%%（前一日 %.1f%%）" % (br["ma"], br["above_ma_pct"], br["above_ma_prev_pct"]))
    if m["vol_ratio"]:
        parts.append("上证成交额为近 20 日均值的 %.2f 倍" % m["vol_ratio"])
    summary = "；".join(parts) + "。" if parts else ""
    concl = ""
    h = m["history"]
    if h["n"]:
        concl = "同形态过去 %d 次，次日上涨概率 %.0f%%、中位 %+.2f%%；%d 日后上涨概率 %.0f%%、中位 %+.2f%%。" % (
            h["n"], h["next1"]["up_prob"], h["next1"]["median"], HORIZON, h["next5"]["up_prob"], h["next5"]["median"])
    return {"tag": tag, "headline": head, "summary": summary, "conclusion": concl}


# ---------------------------------------------------------------- 渲染上下文

def ctx(dd, notes):
    import render as R
    sh = dd["indices"][0]
    br, lim, m = dd["breadth"], dd["limits"], dd["main"]
    notes = notes or {}
    auto = dd["auto"]
    items = []
    rp = sh["range_pos"]
    t1 = "收盘位置偏强" if rp >= 67 else ("收盘位置居中" if rp >= 33 else "收盘位置偏弱")
    items.append({"title": t1, "body": "上证收在当日区间（%s ~ %s）的 %.0f%% 位置，%s。" % (
        C.fmt_price(sh["low"]), C.fmt_price(sh["high"]), rp, sh["shape"])})
    to = dd.get("turnover")
    bparts = []
    if to:
        bparts.append("沪深两市成交 %.2f 万亿，比前一日%s %.1f%%" % (
            to["amount"] / 1e12, "多" if (to["amount_chg_pct"] or 0) >= 0 else "少", abs(to["amount_chg_pct"] or 0)))
    if m["vol_ratio"]:
        bparts.append("上证自身成交额是近 20 日均值的 %.2f 倍" % m["vol_ratio"])
    body = "；".join(bparts) + "。" if bparts else "成交额未取到。"
    if br:
        items.append({"title": "涨 %d 只 / 跌 %d 只，中位 %+.2f%%" % (br["up"], br["down"], br["median_chg_pct"]),
                      "body": body})
    else:
        items.append({"title": "涨跌家数：未取到", "body": "个股行情接口本次没有返回足够数据，不做估算。" + body})
    if lim:
        t = "涨停 %d 家 / 跌停 %s 家" % (lim["zt"], lim["dt"] if lim["dt"] is not None else "未取到")
        b = []
        if lim.get("fail_rate") is not None:
            b.append("封板失败率 %.1f%%（炸板 %d 家）" % (lim["fail_rate"], lim["zb"]))
        if lim.get("yzt"):
            b.append("昨日涨停 %d 家今天再封 %d 家（%.1f%%），平均 %+.2f%%" % (
                lim["yzt"], lim["yzt_again"], lim["yzt_again_pct"], lim["yzt_avg_chg"]))
        if lim.get("max_lbc"):
            b.append("最高 %d 连板" % lim["max_lbc"])
        items.append({"title": t, "body": "，".join(b) + "。"})
    else:
        items.append({"title": "涨停生态：未取到", "body": "东方财富涨停池没有该日数据（只保留近期）。"})
    if br and br["above_ma_pct"] is not None:
        dlt = br["above_ma_pct"] - br["above_ma_prev_pct"]
        items.append({"title": "站上 %d 日线的股票 %.1f%%" % (br["ma"], br["above_ma_pct"]),
                      "body": "全市场收在 %d 日均线上方的比例，前一日 %.1f%%，今天 %.1f%%，%s %.1f 个百分点。" % (
                          br["ma"], br["above_ma_prev_pct"], br["above_ma_pct"], "上升" if dlt >= 0 else "下降", abs(dlt))})
    else:
        items.append({"title": "均线占比：未取到", "body": "个股日 K 未取全，不做估算。"})

    lv_notes = notes.get("level_notes") or {}
    levels = []
    for x in m["levels_up"][::-1]:
        levels.append({"price": x["price"], "side": "up", "dist": x["dist_pct"], "src": " · ".join(x["labels"]),
                       "note": lv_notes.get(C.fmt_price(x["price"], sh["close"]), "")})
    for k, x in enumerate(m["levels_down"]):
        levels.append({"price": x["price"], "side": "key" if k == 0 else "down", "dist": x["dist_pct"],
                       "src": " · ".join(x["labels"]), "note": lv_notes.get(C.fmt_price(x["price"], sh["close"]), "")})
    sc = m["scenarios"]
    sn = notes.get("scenario_notes") or {}
    scen = []
    if sc and sc.get("n"):
        up_t, dn_t = C.fmt_price(sc["up_target"]), C.fmt_price(sc["down_target"])
        scen = [
            {"key": "base", "title": "%s ~ %s 之间来回" % (dn_t, up_t), "p": sc["base"], "tone": "base",
             "def": "%d 日内收盘两边都没到" % HORIZON, "note": sn.get("base", "")},
            {"key": "down", "title": "收盘跌破 %s" % dn_t, "p": sc["down"], "tone": "down",
             "def": "%d 日内先收在 %s 以下（%.1f%%）" % (HORIZON, dn_t, (sc["down_target"] / sh["close"] - 1) * 100),
             "note": sn.get("down", "")},
            {"key": "up", "title": "收盘站上 %s" % up_t, "p": sc["up"], "tone": "up",
             "def": "%d 日内先收在 %s 以上（+%.1f%%）" % (HORIZON, up_t, (sc["up_target"] / sh["close"] - 1) * 100),
             "note": sn.get("up", "")},
        ]
    h = m["history"]
    srcs = ["长桥 OpenAPI（指数日 K、quote）"]
    if br:
        srcs.append("新浪行情中心（%d 只 A 股）" % br["traded"])
    if lim:
        srcs.append("东方财富涨停/跌停/炸板池")
    return {
        "d": dd, "sh": sh, "items": items, "levels": levels, "scen": scen, "hist": h,
        "tag": notes.get("tag") or auto["tag"],
        "headline": notes.get("headline") or auto["headline"],
        "summary": notes.get("summary") or auto["summary"],
        "conclusion": notes.get("conclusion") or "",
        "conclusion_auto": auto["conclusion"],
        "has_notes": bool(notes),
        "date_cn": "%s 年 %s" % (dd["date"][:4], dd["date"][5:]),
        "sources": " · ".join(srcs),
        "wm": R.watermark_svg("巴菲特 · A股复盘 · 非投资建议 · 出图 %s" % dd["generated_hm"]),
        "fmt": C.fmt_price,
    }


def brief(dd):
    """给投顾写点评用的一屏摘要。"""
    m, br, lim, to = dd["main"], dd["breadth"], dd["limits"], dd.get("turnover")
    return {
        "date": dd["date"], "auto": dd["auto"],
        "indices": ["%s %.2f %+.2f%% %s %s" % (x["name"], x["close"], x["chg_pct"], x["shape"],
                    "/".join(l["dir_short"] for l in x["layers"])) for x in dd["indices"]],
        "breadth": br and [br["up"], br["down"], br["median_chg_pct"], br["above_ma_pct"], br["above_ma_prev_pct"]],
        "turnover": to and [round(to["amount"] / 1e12, 2), to["amount_chg_pct"]], "vol_ratio": m["vol_ratio"],
        "limits": lim and [lim["zt"], lim.get("zb"), lim.get("dt"), lim.get("fail_rate"), lim.get("yzt_again_pct")],
        "up": [(round(x["price"], 2), x["labels"][0]) for x in m["levels_up"]],
        "down": [(round(x["price"], 2), x["labels"][0]) for x in m["levels_down"]],
        "scen": m["scenarios"] and {k: m["scenarios"][k] for k in ("n", "up", "base", "down", "up_target", "down_target")},
        "errors": dd["errors"],
    }


def data_check(dd):
    out = []
    for x in dd["indices"]:
        if not x["close_src"].startswith("quote"):
            out.append("%s 收盘价未与长桥 quote 对上" % x["name"])
    for k, t in (("breadth", "涨跌家数/均线占比"), ("limits", "涨停池"), ("turnover", "两市成交额")):
        if not dd.get(k):
            out.append(t + "未取到")
    if dd["main"]["history"]["low_sample"]:
        out.append("同形态样本少于 30")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date")
    ap.add_argument("--notes", help="投顾点评 JSON：headline/summary/conclusion/scenario_notes/level_notes")
    ap.add_argument("--data", help="复用已生成的数据 JSON（只换点评重出图）")
    ap.add_argument("--data-only", action="store_true")
    ap.add_argument("--no-backfill", action="store_true", help="本地库缺历史时不逐只回补，宽度写「未取到」")
    ap.add_argument("--out")
    a = ap.parse_args()
    t0 = time.time()
    if a.data:
        dd = json.load(open(a.data, encoding="utf-8"))
    else:
        dd = build(a.date, a.no_backfill)
    name = "%s-A股复盘" % dd["date"]
    jpath = C.dump(dd, os.path.join(C.OUT_DIR, name + ".json")) if not a.data else a.data
    t1 = time.time()
    if a.data_only:
        print(json.dumps({"seconds": round(t1 - t0, 1), "data": jpath, "brief": brief(dd), "check": data_check(dd)},
                         ensure_ascii=False, indent=1))
        return
    notes = json.load(open(a.notes, encoding="utf-8")) if a.notes else None
    now = C.now_bj()  # 出图时刻 = 渲染时刻（复用旧 JSON 时取数时刻仍在 data_at）
    dd.setdefault("data_at", dd["generated_at"])
    dd["generated_at"], dd["generated_hm"] = now.isoformat(timespec="seconds"), now.strftime("%H:%M")
    import render as R
    html_text = R.render_html("a_share.html", ctx(dd, notes))
    out = a.out or os.path.join(C.OUT_DIR, name + ".png")
    probs = R.screenshot(html_text, out, width=860, html_path=os.path.join(C.CACHE_DIR, name + ".html"))
    print(json.dumps({"seconds": {"data": round(t1 - t0, 1), "render": round(time.time() - t1, 1)}, "png": out,
                      "data": jpath, "check": probs + data_check(dd), "errors": dd["errors"]}, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
