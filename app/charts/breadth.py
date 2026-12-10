"""全市场宽度：涨跌家数、中位涨幅、站上 N 日均线占比（沪深 A 股，不含北交所/B 股）。

取数分两路，都不登录、不用 key：
1. 快路：新浪行情中心 hs_a 快照（约 56 次请求，十几秒）。只能拿到「最近一个交易日」，
   含收盘价和交易所给的昨收（已按除权调整），涨跌家数用它最准。
2. 慢路：新浪个股日 K（不复权），每只一次请求，限速约 8 次/秒，全市场约 10 分钟。
   只在本地库缺某几天时才走，拉一次把最近 lmt 天都存下来。

本地库 data/chart-tools/cache/breadth/closes.json：{date: {code: close}}，
快照日另存 prev（交易所昨收）。均线占比用库里该日及之前的 N 个交易日收盘价计算（不复权：
窗口内除权的个股会有偏差，每天影响几只，README 有说明）。

2026-12-09 实测：东财 push2/push2his、腾讯 ifzq 在短时间几千次请求后会被 WAF 封，
所以这里只用新浪，并且限速。
"""
import concurrent.futures as cf
import json
import os
import threading
import time

import common as C

STORE = os.path.join(C.CACHE_DIR, "breadth", "closes.json")
SINA_REF = {"Referer": "https://finance.sina.com.cn"}
RATE = 8.0          # 慢路每秒最多请求数
KEEP_DAYS = 40      # 库里保留最近多少个交易日


def _load():
    if os.path.exists(STORE):
        try:
            return json.load(open(STORE, encoding="utf-8"))
        except ValueError:
            pass
    return {"close": {}, "prev": {}}


def _save(db):
    days = sorted(db["close"])[-KEEP_DAYS:]
    db["close"] = {d: db["close"][d] for d in days}
    db["prev"] = {d: v for d, v in db["prev"].items() if d in db["close"]}
    C.dump(db, STORE)


def snapshot():
    """新浪 hs_a 快照：返回 (codes, {code: (trade, settlement, volume)})。北交所剔除。
    先问总数，再按页并发拉（每页最多 100 只，约 56 页）。"""
    base = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center."
    cnt = C.http_json(base + "getHQNodeStockCount?node=hs_a", headers=SINA_REF, src="新浪 A 股快照")
    try:
        pages = int(cnt) // 100 + 2
    except (TypeError, ValueError):
        return None, None

    def page(k):
        return C.http_json(base + "getHQNodeData?page=%d&num=100&sort=symbol&asc=1&node=hs_a" % k,
                           headers=SINA_REF, src="新浪 A 股快照")
    with cf.ThreadPoolExecutor(8) as ex:
        res = list(ex.map(page, range(1, pages + 1)))
    if any(d is None for d in res) or res[-1]:  # 有页失败，或最后一页还有数据（总数变了）
        return None, None
    rows = {}
    for d in res:
        for x in d:
            if x["symbol"][:2] in ("sh", "sz"):
                rows[x["symbol"]] = (C.f(x.get("trade")), C.f(x.get("settlement")), C.f(x.get("volume")))
    return sorted(rows), rows


class Limiter:
    def __init__(self, rate):
        self.gap, self.lock, self.next = 1.0 / rate, threading.Lock(), 0.0

    def wait(self):
        with self.lock:
            now = time.time()
            t = max(now, self.next)
            self.next = t + self.gap
        time.sleep(max(0.0, t - now))


def sina_kline(code, n, lim):
    lim.wait()
    u = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData"
         "?symbol=%s&scale=240&ma=no&datalen=%d" % (code, n))
    d = C.http_json(u, retries=3, headers=SINA_REF)
    if d is None:
        return None
    return [(x["day"], float(x["close"])) for x in d] if isinstance(d, list) else []


def backfill(codes, n, log=None):
    """慢路：逐只拉最近 n 根日 K，写进本地库。返回失败只数。"""
    db = _load()
    lim = Limiter(RATE)
    failed = 0
    t0 = time.time()
    with cf.ThreadPoolExecutor(4) as ex:
        for k, (code, rows) in enumerate(zip(codes, ex.map(lambda c: sina_kline(c, n, lim), codes))):
            if rows is None:
                failed += 1
                continue
            for d, c in rows:
                db["close"].setdefault(d, {})[code] = c
            if log and k % 500 == 0:
                log("backfill %d/%d %.0fs" % (k, len(codes), time.time() - t0))
    _save(db)
    return failed


def compute(date_iso, ma=10, allow_backfill=True, log=None):
    """返回该日宽度 dict；取不到返回 None（并写 C.errors）。"""
    db = _load()
    if date_iso in db["prev"] and db["close"].get(date_iso):
        # 该日收盘后的快照已经存过：直接用库里的，不再请求
        codes, snap = sorted(db["close"][date_iso]), None
    else:
        codes, snap = snapshot()
    if snap:
        # 快照日 = 快照里最多股票的交易日；新浪 hs_a 只给最新一天，用上证日 K 的最后交易日对齐
        last = [b for b in C.daily_bars("000001.SH", start="2024-01-01", adjust="none")][-1]["d"]
        if C.session_complete(last, "SH"):
            db["close"][last] = {c: v[0] for c, v in snap.items() if v[0] and v[2]}
            db["prev"][last] = {c: v[1] for c, v in snap.items() if v[0] and v[2] and v[1]}
            _save(db)
    if not codes:
        C.errors.append({"src": "新浪 A 股快照", "error": "列表未取到"})
        return None
    days = sorted(d for d in db["close"] if d <= date_iso)
    need = ma + 1
    have = days[-need:] if days and days[-1] == date_iso else []
    covered = len(have) == need and all(len(db["close"][d]) > 0.9 * len(codes) for d in have)
    if not covered and allow_backfill:
        if log:
            log("本地库缺 %s 前 %d 个交易日，逐只回补（约 %d 分钟）" % (date_iso, need, len(codes) / RATE / 60 + 1))
        # datalen 从今天往回数，要覆盖到 date_iso 之前 need 天
        trade_days = [b["d"] for b in C.daily_bars("000001.SH", start="2024-01-01", adjust="none")]
        back = len([d for d in trade_days if d > date_iso]) + need + 2
        failed = backfill(codes, back, log)
        if failed > 0.02 * len(codes):
            C.errors.append({"src": "新浪个股日 K", "error": "%d/%d 只取数失败" % (failed, len(codes))})
        db = _load()
        days = sorted(d for d in db["close"] if d <= date_iso)
        have = days[-need:] if days and days[-1] == date_iso else []
    if len(have) < 2 or have[-1] != date_iso:
        C.errors.append({"src": "全市场宽度", "error": "本地库没有 %s 的全市场收盘价" % date_iso})
        return None
    today, yday = db["close"][have[-1]], db["close"][have[-2]]
    prev = db["prev"].get(date_iso) or {}
    up = dn = flat = 0
    chg = []
    for code, c1 in today.items():
        c0 = prev.get(code) or yday.get(code)
        if not c0 or not c1:
            continue
        chg.append(c1 / c0 - 1)
        if round(c1, 2) > round(c0, 2):
            up += 1
        elif round(c1, 2) < round(c0, 2):
            dn += 1
        else:
            flat += 1

    def above(window):
        if len(window) < ma:
            return None
        tot = ab = 0
        for code, c in db["close"][window[-1]].items():
            xs = [db["close"][d].get(code) for d in window[-ma:]]
            if None in xs:
                continue
            tot += 1
            ab += c > sum(xs) / ma
        return C.r(100 * ab / tot, 1) if tot else None

    a_t = above(have)
    a_y = above(have[:-1])
    return {"date": date_iso, "universe": len(codes), "traded": up + dn + flat, "up": up, "down": dn, "flat": flat,
            "median_chg_pct": C.r(C.median(chg) * 100, 2) if chg else None, "ma": ma,
            "above_ma_pct": a_t, "above_ma_prev_pct": a_y,
            "updown_src": "新浪快照（交易所昨收）" if prev else "新浪日 K（不复权）",
            "src": "新浪行情中心"}
