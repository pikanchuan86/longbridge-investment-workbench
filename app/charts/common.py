"""按需出图工具的共用部分（只读取数 + 固定口径的计算）。

- 行情：本机 longbridge CLI，只允许只读子命令（见 READ_ONLY），脚本里没有任何下单代码。
- 公开接口：东方财富 push2 / push2his / push2ex，不登录、不用 key。
- 所有口径（四层、关键位、同形态、三剧本）写死在这里，README 有逐条说明。
"""
import concurrent.futures as cf
import datetime as dt
import hashlib
import json
import math
import os
import shutil
import statistics
import subprocess
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
WORKSPACE = os.path.normpath(os.path.join(HERE, "..", ".."))
TOOL_DIR = os.environ.get("WORKBENCH_CHART_DIR") or os.path.join(WORKSPACE, "data", "chart-tools")
OUT_DIR = os.path.join(TOOL_DIR, "out")
CACHE_DIR = os.path.join(TOOL_DIR, "cache")
BJ = dt.timezone(dt.timedelta(hours=8))
LONGBRIDGE = shutil.which("longbridge") or os.path.expanduser("~/.local/bin/longbridge")

READ_ONLY = {"quote", "kline", "static", "calc-index", "financial-report", "valuation",
             "consensus", "institution-rating", "trading", "news"}
# 一天内基本不变的数据：按北京日期落盘缓存，同一天第二次出图不再请求
DAILY = {"static", "financial-report", "valuation", "consensus", "institution-rating", "news"}
LB_CONCURRENCY = 8          # 同时在跑的长桥子进程上限

# kline 的 time 字段是 UTC；加上这个偏移得到交易日（与 scripts/portfolio/report.py 同口径）
MARKET_OFFSET_H = {"US": -4, "HK": 8, "SH": 8, "SZ": 8}
# 收盘完成时刻（UTC 时:分）。晚于这个时刻，当天 K 线才算完整
MARKET_CLOSE_UTC = {"US": (21, 5), "HK": (8, 15), "SH": (7, 5), "SZ": (7, 5)}
MARKET_CLOSE_LOCAL = {"US": "16:00 ET", "HK": "16:00", "SH": "15:00", "SZ": "15:00"}

errors = []


def now_bj():
    return dt.datetime.now(BJ)


def market_of(symbol):
    return symbol.rsplit(".", 1)[-1].upper()


# ---------------------------------------------------------------- longbridge

_lb_sem = threading.Semaphore(LB_CONCURRENCY)
_memo, _memo_lock = {}, threading.Lock()
LB_RATE = 8          # 长桥每秒最多发起的请求数（实测 > 10/秒 返回 429002）
_rate_lock, _rate_hist = threading.Lock(), []


def _rate_wait():
    while True:
        with _rate_lock:
            now = time.time()
            while _rate_hist and now - _rate_hist[0] >= 1.0:
                _rate_hist.pop(0)
            if len(_rate_hist) < LB_RATE:
                _rate_hist.append(now)
                return
            wait = 1.0 - (now - _rate_hist[0]) + 0.01
        time.sleep(wait)


def _lb_raw(args, timeout):
    cmd = [LONGBRIDGE, *args, "--format", "json"]
    err = None
    for attempt in range(4):
        rate_limited = False
        try:
            with _lb_sem:
                _rate_wait()
                out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except Exception as e:  # noqa: BLE001
            err = str(e)
        else:
            if out.returncode == 0:
                try:
                    return json.loads(out.stdout), None
                except ValueError:
                    err = "non-json output: " + out.stdout.strip()[:200]
            else:
                err = (out.stderr or out.stdout).strip()[:300]
                rate_limited = "429" in err
        time.sleep(0.5 if rate_limited else 1.5 * (attempt + 1))
    return None, err


def seed(args, val):
    """把批量请求拆出的单只结果预先放进进程内缓存，后面的 lb(*args) 直接命中。"""
    with _memo_lock:
        if tuple(args) not in _memo:
            ev = threading.Event()
            ev.set()
            _memo[tuple(args)] = {"event": ev, "val": val}


def lb(*args, timeout=90):
    """长桥只读调用。进程内同参数只请求一次；DAILY 里的命令按北京日期落盘缓存。可多线程并发调用。"""
    if not args or args[0] not in READ_ONLY:
        raise RuntimeError("refusing non-read-only longbridge command: %r" % (args,))
    key = tuple(args)
    with _memo_lock:
        ev = _memo.get(key)
        owner = ev is None
        if owner:
            ev = _memo[key] = {"event": threading.Event(), "val": None}
    if not owner:
        ev["event"].wait()
        return ev["val"]
    val = None
    disk = None
    try:
        if args[0] in DAILY:
            h = hashlib.sha1(json.dumps(key, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]
            disk = os.path.join(CACHE_DIR, "lb", now_bj().date().isoformat(), h + ".json")
            if os.path.exists(disk):
                try:
                    val = json.load(open(disk, encoding="utf-8"))
                except ValueError:
                    val = None
        if val is None:
            val, err = _lb_raw(args, timeout)
            if val is None:
                errors.append({"src": "longbridge " + " ".join(args), "error": err})
            elif disk:
                os.makedirs(os.path.dirname(disk), exist_ok=True)
                tmp = disk + ".%d.tmp" % threading.get_ident()
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(val, fh, ensure_ascii=False)
                os.replace(tmp, disk)
    finally:
        ev["val"] = val
        ev["event"].set()
    return val


def par(*thunks, workers=12):
    """并发跑若干无参函数，按顺序返回结果；任何一个抛异常就原样抛出。"""
    with cf.ThreadPoolExecutor(min(workers, max(1, len(thunks)))) as ex:
        futs = [ex.submit(t) for t in thunks]
        return [fu.result() for fu in futs]


def f(x):
    if x is None or x == "":
        return None
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def trade_date(kline_time, market):
    t = dt.datetime.strptime(kline_time, "%Y-%m-%d %H:%M:%S")
    return (t + dt.timedelta(hours=MARKET_OFFSET_H.get(market, 8))).date().isoformat()


def session_complete(date_iso, market, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    hh, mm = MARKET_CLOSE_UTC.get(market, (7, 5))
    d = dt.date.fromisoformat(date_iso)
    close_utc = dt.datetime(d.year, d.month, d.day, hh, mm, tzinfo=dt.timezone.utc)
    return now >= close_utc


def last_close_ts(market, now=None):
    """最近一个「可能的」收盘时刻（不看节假日：今天已过收盘点取今天，否则取昨天）。
    只用来判断缓存够不够新：缓存写于这个时刻之后，就不可能再有新的已收盘 K 线。"""
    now = now or dt.datetime.now(dt.timezone.utc)
    hh, mm = MARKET_CLOSE_UTC.get(market, (7, 5))
    day = now.date() if market != "US" else (now - dt.timedelta(hours=4)).date()
    t = dt.datetime(day.year, day.month, day.day, hh, mm, tzinfo=dt.timezone.utc)
    if market == "US":
        t = dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc) + dt.timedelta(hours=hh, minutes=mm)
    if t > now:
        t -= dt.timedelta(days=1)
    return t.timestamp() + 600  # 收盘后 10 分钟，给数据落库留余量


def _parse_bars(raw, market):
    out = []
    for k in raw or []:
        c = f(k.get("close"))
        if c is None:
            continue
        out.append({"d": trade_date(k["time"], market), "o": f(k.get("open")), "h": f(k.get("high")),
                    "l": f(k.get("low")), "c": c, "v": f(k.get("volume")) or 0.0,
                    "amt": f(k.get("turnover")) or 0.0})
    return out


_bars_memo, _bars_locks, _bars_lock = {}, {}, threading.Lock()


def daily_bars(symbol, start="1990-01-01", adjust="forward"):
    """全历史日线，分段拉取（长桥单次上限 1000 根），本地缓存增量更新。
    进程内同一 (symbol, adjust) 只更新一次；总是缓存全历史（start 参数仅保留兼容，不再截断）。"""
    key = (symbol, adjust)
    with _bars_lock:
        lk = _bars_locks.setdefault(key, threading.Lock())
    with lk:
        if key not in _bars_memo:
            _bars_memo[key] = _daily_bars(symbol, adjust)
        return list(_bars_memo[key])


def _daily_bars(symbol, adjust, start="1990-01-01"):
    market = market_of(symbol)
    os.makedirs(os.path.join(CACHE_DIR, "kline"), exist_ok=True)
    path = os.path.join(CACHE_DIR, "kline", "%s.%s.json" % (symbol, adjust))
    today = now_bj().date()
    cached = []
    if os.path.exists(path):
        try:
            cached = json.load(open(path, encoding="utf-8"))
        except ValueError:
            cached = []

    def fetch(a, b):
        res = []
        cur = a
        while cur <= b:
            end = min(cur + dt.timedelta(days=1300), b)
            raw = lb("kline", "history", symbol, "--period", "day", "--start", cur.isoformat(),
                     "--end", end.isoformat(), "--adjust", adjust)
            if raw is None:
                raise RuntimeError("longbridge kline history failed for %s" % symbol)
            res.extend(_parse_bars(raw, market))
            cur = end + dt.timedelta(days=1)
        return res

    if cached and os.path.getmtime(path) >= last_close_ts(market):
        return cached  # 缓存写于最近一个可能的收盘时刻之后：不会有新 K 线，免请求
    bars = None
    if cached:
        last = dt.date.fromisoformat(cached[-1]["d"])
        tail = fetch(last - dt.timedelta(days=20), today + dt.timedelta(days=1))
        overlap = {b["d"]: b["c"] for b in tail}
        same = all(abs(overlap[b["d"]] - b["c"]) <= 1e-6 * max(1, b["c"]) + 1e-4
                   for b in cached[-10:] if b["d"] in overlap)
        if same:  # 复权因子没变：增量合并
            keep = [b for b in cached if b["d"] < tail[0]["d"]] if tail else cached
            bars = keep + tail
    if bars is None:
        bars = fetch(dt.date.fromisoformat(start), today + dt.timedelta(days=1))
    dedup = {}
    for b in bars:
        dedup[b["d"]] = b
    bars = [dedup[k] for k in sorted(dedup)]
    tmp = path + ".%d.tmp" % threading.get_ident()
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(bars, fh)
    os.replace(tmp, path)
    return bars


def ratio_bars(symbol):
    """比例复权（后复权到最新价，含分红再投）日线。

    长桥的 forward 复权是「拆股乘、分红减」的分段线性：fwd = a·u + b（u 为不复权价）。
    分红大的老股（如茅台）早年 fwd 会变成负数，直接拿来算收益率是错的。
    这里逐日求真实收益：普通日 r = u_t/u_{t-1} - 1；事件日（fwd 与 u 的映射在 t-1→t 变了）
    用 r = u_t / (u_t - Δfwd/a) - 1，a 取 t 之后 20 个交易日 Δfwd/Δu 的中位数。
    再从最新收盘往回连乘得到正数价格序列；高开低按当日 收盘/不复权收盘 的比例缩放。"""
    raw, fwd_bars = par(lambda: daily_bars(symbol, adjust="none"), lambda: daily_bars(symbol, adjust="forward"))
    fwd = {b["d"]: b["c"] for b in fwd_bars}
    u = [b for b in raw if b["d"] in fwd and b["c"] > 0]
    n = len(u)
    if n < 2:
        return u
    fu = [fwd[b["d"]] for b in u]
    uc = [b["c"] for b in u]
    q = [None] * n
    for t in range(1, n):
        du = uc[t] - uc[t - 1]
        if abs(du) > 0.004 * uc[t - 1]:
            q[t] = (fu[t] - fu[t - 1]) / du
    rets = [0.0] * n
    events = []
    for t in range(1, n):
        ahead = [x for x in q[t + 1:t + 21] if x is not None and x > 0]
        a = statistics.median(ahead) if ahead else (q[t] if q[t] and q[t] > 0 else 1.0)
        df, du = fu[t] - fu[t - 1], uc[t] - uc[t - 1]
        tol = 0.003 * abs(a) * uc[t - 1] + 0.015
        r_plain = uc[t] / uc[t - 1] - 1
        if abs(df - a * du) > tol:
            prev_eq = uc[t] - df / a
            r = uc[t] / prev_eq - 1 if prev_eq > 0 else r_plain
            if not (-0.6 < r < 1.5):
                r = r_plain
            events.append(u[t]["d"])
        else:
            r = r_plain
        rets[t] = r
    out = [None] * n
    c = uc[-1]
    for t in range(n - 1, -1, -1):
        k = c / uc[t]
        b = u[t]
        out[t] = {"d": b["d"], "o": b["o"] * k if b["o"] else None, "h": b["h"] * k if b["h"] else None,
                  "l": b["l"] * k if b["l"] else None, "c": c, "v": b["v"], "amt": b["amt"]}
        if t:
            c = c / (1 + rets[t])
    return out


def cut_bars(bars, symbol, date_iso=None, allow_intraday=False):
    """截到指定交易日；不指定时取最近一根已收盘的 K 线。返回 (bars, intraday_flag)。"""
    market = market_of(symbol)
    if date_iso:
        bs = [b for b in bars if b["d"] <= date_iso]
        if not bs or bs[-1]["d"] != date_iso:
            raise SystemExit("%s 在 %s 没有日 K（非交易日或尚无数据），最近一根是 %s"
                             % (symbol, date_iso, bs[-1]["d"] if bs else "无"))
    else:
        bs = list(bars)
    intraday = not session_complete(bs[-1]["d"], market)
    if intraday and not allow_intraday and not date_iso:
        bs = bs[:-1]
        intraday = False
    return bs, intraday


# ---------------------------------------------------------------- 公开接口

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}


def http_json(url, timeout=15, retries=3, src=None, headers=None):
    err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=dict(UA, **(headers or {})))
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            err = str(e)
            time.sleep(0.8 * (attempt + 1))
    if src:
        errors.append({"src": src, "error": err})
    return None


# ---------------------------------------------------------------- 计算工具

def r(x, n=2):
    return None if x is None else round(x, n)


def pct(a, b):
    return None if a is None or not b else (a / b - 1) * 100


def median(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def _rolling_pstdev(ret, n):
    """tab[i] = pstdev(ret[i-n:i])，i 取 0..len(ret)（i=len 即含最后一天的窗口）；i-n < 1 处为 NaN。"""
    import numpy as np
    from numpy.lib.stride_tricks import sliding_window_view
    r = np.array([np.nan if x is None else x for x in ret], dtype=float)
    out = np.full(len(r) + 1, np.nan)
    if len(r) >= n + 1:
        w = sliding_window_view(r[1:], n)          # w[k] = r[1+k : 1+k+n]，对应 i = 1+k+n
        out[n + 1:] = w.std(axis=1)
    return out


class Series:
    """对一组日线做前缀和，O(1) 取任意窗口均线。"""

    def __init__(self, bars):
        self.bars = bars
        self.c = [b["c"] for b in bars]
        self.h = [b["h"] if b["h"] is not None else b["c"] for b in bars]
        self.l = [b["l"] if b["l"] is not None else b["c"] for b in bars]
        self.ps = [0.0]
        for x in self.c:
            self.ps.append(self.ps[-1] + x)
        self.ret = [None] + [self.c[i] / self.c[i - 1] - 1 for i in range(1, len(self.c))]
        self._sig = {}

    def ma(self, n, i):
        if i - n + 1 < 0:
            return None
        return (self.ps[i + 1] - self.ps[i - n + 1]) / n

    def sigma(self, n, i):
        """i 之前 n 个交易日（不含 i）的日收益总体标准差。按 n 一次性算出全序列（numpy 两遍法），之后 O(1)。"""
        if i - n < 1:
            return None
        tab = self._sig.get(n)
        if tab is None:
            tab = self._sig[n] = _rolling_pstdev(self.ret, n)
        v = tab[i]
        return None if v != v else float(v)


# 四层：窗口长度与 MA 斜率回看
LAYERS_INDEX = [("大方向", 250), ("中期", 60), ("当下", 20)]
LAYERS_STOCK = [("大方向", 250), ("中期", 60), ("当下", 20), ("短线", 5)]


def layer_dir(s, n, i):
    """方向：收盘相对 MA_n 的位置 + MA_n 斜率（与 k=max(1,n//5) 天前比）。
    up=收盘在均线上且均线上行；down=收盘在均线下且均线下行；
    rebound=均线下行但收盘站上（下行中反弹）；pullback=均线上行但收盘跌破（上行中回调）。"""
    k = max(1, n // 5)
    ma, ma0 = s.ma(n, i), s.ma(n, i - k)
    if ma is None or ma0 is None:
        return None
    c = s.c[i]
    rising = ma >= ma0
    if c >= ma and rising:
        return "up"
    if c < ma and not rising:
        return "down"
    if c >= ma:
        return "rebound"
    return "pullback"


DIR_TEXT = {"up": "方向向上", "down": "方向向下", "rebound": "下行中反弹", "pullback": "上行中回调", None: "数据不足"}
DIR_SHORT = {"up": "向上", "down": "向下", "rebound": "下行中反弹", "pullback": "上行中回调", None: "—"}
DIR_TONE = {"up": "up", "down": "down", "rebound": "mixed", "pullback": "mixed", None: "na"}


def layer_pos(s, n, i):
    lo = min(s.l[max(0, i - n + 1):i + 1])
    hi = max(s.h[max(0, i - n + 1):i + 1])
    if hi <= lo:
        return None, None
    p = (s.c[i] - lo) / (hi - lo)
    if p < 0.15:
        t = "很低"
    elif p < 0.35:
        t = "偏低"
    elif p < 0.65:
        t = "居中"
    elif p < 0.85:
        t = "偏高"
    else:
        t = "很高"
    return p, t


def layers(s, i, spec):
    out = []
    for name, n in spec:
        d = layer_dir(s, n, i)
        p, pt = layer_pos(s, n, i)
        out.append({"name": name, "window": n, "dir": d, "dir_text": DIR_TEXT[d], "dir_short": DIR_SHORT[d],
                    "tone": DIR_TONE[d], "pos": r(p, 3) if p is not None else None,
                    "pos_text": ("位置" + pt) if pt else "—", "ma": r(s.ma(n, i), 4)})
    return out


def z_bucket(s, i):
    """当日涨跌按前 20 日波动率标准化后分 5 档。"""
    sg = s.sigma(20, i)
    if not sg or s.ret[i] is None:
        return None
    z = s.ret[i] / sg
    if z < -1.5:
        return -2
    if z < -0.5:
        return -1
    if z <= 0.5:
        return 0
    if z <= 1.5:
        return 1
    return 2


Z_TEXT = {-2: "大跌(< -1.5σ)", -1: "下跌(-1.5σ~-0.5σ)", 0: "平(±0.5σ)", 1: "上涨(0.5σ~1.5σ)", 2: "大涨(> 1.5σ)"}

PATTERN_LEVELS = [
    ("L1", "大方向+中期+当下方向一致，且当日涨跌同档", (250, 60, 20)),
    ("L2", "中期+当下方向一致，且当日涨跌同档", (60, 20)),
    ("L3", "当下方向一致，且当日涨跌同档", (20,)),
]
MIN_SAMPLES = 30


def pattern_key(s, i, windows):
    zb = z_bucket(s, i)
    if zb is None:
        return None
    ds = []
    for n in windows:
        d = layer_dir(s, n, i)
        if d is None:
            return None
        ds.append(d)
    return tuple(ds) + (zb,)


def find_samples(s, i, start_index, max_h):
    """返回 (level_info, [历史样本下标])。从最严格的 L1 开始，样本不足 30 再放宽。
    只用 t+max_h 有数据的历史日（今天本身不算）。"""
    chosen = None
    for code, desc, windows in PATTERN_LEVELS:
        key = pattern_key(s, i, windows)
        if key is None:
            continue
        idx = [j for j in range(start_index, i - max_h + 1 if max_h else i)
               if j + max_h < i + 1 and pattern_key(s, j, windows) == key]
        chosen = ({"code": code, "desc": desc, "key": [DIR_SHORT.get(k, k) for k in key[:-1]] + [Z_TEXT[key[-1]]]}, idx)
        if len(idx) >= MIN_SAMPLES:
            break
    return chosen or ({"code": "-", "desc": "无可用形态", "key": []}, [])


def fwd_stats(s, idx, h):
    rets = [s.c[j + h] / s.c[j] - 1 for j in idx if j + h < len(s.c)]
    if not rets:
        return {"h": h, "n": 0, "up_prob": None, "median": None}
    return {"h": h, "n": len(rets), "up_prob": r(100 * sum(1 for x in rets if x > 0) / len(rets), 1),
            "median": r(100 * median(rets), 2)}


def scenarios(s, idx, h, d_up, d_dn):
    """三剧本：未来 h 个交易日内，按收盘价先触及哪一侧来分。
    强势=先收盘 ≥ 收盘×(1+d_up)；弱势=先收盘 ≤ 收盘×(1-d_dn)；基准=h 日内两边都没收到。"""
    up = dn = base = 0
    for j in idx:
        c0 = s.c[j]
        res = "base"
        for k in range(1, h + 1):
            if j + k >= len(s.c):
                break
            c = s.c[j + k]
            if c >= c0 * (1 + d_up):
                res = "up"
                break
            if c <= c0 * (1 - d_dn):
                res = "down"
                break
        if res == "up":
            up += 1
        elif res == "down":
            dn += 1
        else:
            base += 1
    n = up + dn + base
    if not n:
        return {"n": 0}
    pu, pd = round(100 * up / n), round(100 * dn / n)
    return {"n": n, "up": pu, "down": pd, "base": 100 - pu - pd, "raw": {"up": up, "down": dn, "base": base}}


# ---------------------------------------------------------------- 基准率 / 置信区间 / beta（2026-12-10 加）

BOOT_REPS = 1000
CI_LEVEL = 0.90
MIN_BLOCKS = 8        # 独立行情段少于这么多时，自助区间会假窄（如只有 2 段），不给区间


def scenario_outcomes(s, idx, h, d_up, d_dn):
    """与 scenarios() 同规则，逐个样本返回 'up' / 'down' / 'base'。"""
    out = []
    for j in idx:
        c0, res = s.c[j], "base"
        for k in range(1, h + 1):
            if j + k >= len(s.c):
                break
            c = s.c[j + k]
            if c >= c0 * (1 + d_up):
                res = "up"
                break
            if c <= c0 * (1 - d_dn):
                res = "down"
                break
        out.append(res)
    return out


def eligible(start_index, i, max_h):
    """基准率的样本池：与 find_samples 同一段历史（之后有满 max_h 日数据，今天不算），不限形态。"""
    return list(range(start_index, i - max_h + 1))


def _blocks(idx, gap):
    """同形态样本常连续出现、彼此不独立：相邻样本间隔 ≤ gap 个交易日的归为一块，按块重抽。"""
    blocks, cur, prev = [], [], None
    for pos, j in enumerate(sorted(idx)):
        if prev is not None and j - prev > gap:
            blocks.append(cur)
            cur = []
        cur.append(pos)
        prev = j
    if cur:
        blocks.append(cur)
    return blocks


def block_ci(idx, values, gap, stat="mean", seed=7):
    """块自助法置信区间（CI_LEVEL 双侧）。values 与 sorted(idx) 一一对应。
    stat: mean（0/1 序列即概率）或 median。返回 (lo, hi, 块数)。"""
    import random
    if not idx:
        return None, None, 0
    order = sorted(range(len(idx)), key=lambda k: idx[k])
    vals = [values[k] for k in order]
    blocks = _blocks([idx[k] for k in order], gap)
    rnd = random.Random(seed)
    res = []
    for _ in range(BOOT_REPS):
        pick = []
        while len(pick) < len(vals):
            pick.extend(vals[p] for p in rnd.choice(blocks))
        pick = pick[:len(vals)]
        res.append(sum(pick) / len(pick) if stat == "mean" else statistics.median(pick))
    res.sort()
    a = (1 - CI_LEVEL) / 2
    return res[int(a * BOOT_REPS)], res[min(BOOT_REPS - 1, int((1 - a) * BOOT_REPS))], len(blocks)


def fwd_stats_ci(s, idx, h, pool, gap=None):
    """fwd_stats 加：同形态上涨概率与中位涨幅的块自助区间，以及全样本池（不限形态）的基准率。"""
    base = fwd_stats(s, idx, h)
    gap = gap or h
    ok = [j for j in idx if j + h < len(s.c)]
    rets = [s.c[j + h] / s.c[j] - 1 for j in ok]
    if rets:
        nb = len(_blocks(ok, gap))
        base["blocks"] = nb
        if nb >= MIN_BLOCKS:
            lo, hi, _ = block_ci(ok, [1.0 if x > 0 else 0.0 for x in rets], gap)
            mlo, mhi, _ = block_ci(ok, rets, gap, stat="median")
            base.update({"up_ci": [r(100 * lo, 0), r(100 * hi, 0)], "median_ci": [r(100 * mlo, 1), r(100 * mhi, 1)]})
        else:
            base["ci_note"] = "独立行情段只有 %d 段，不给区间" % nb
    allr = [s.c[j + h] / s.c[j] - 1 for j in pool if j + h < len(s.c)]
    if allr:
        base["base_rate"] = {"n": len(allr), "up_prob": r(100 * sum(1 for x in allr if x > 0) / len(allr), 1),
                             "median": r(100 * median(allr), 2)}
    return base


def scenarios_ci(s, idx, h, d_up, d_dn, pool, gap=None):
    """三剧本每一档的块自助区间，以及全样本池同距离的基准频率。"""
    gap = gap or h
    outs = scenario_outcomes(s, idx, h, d_up, d_dn)
    nb = len(_blocks(idx, gap)) if idx else 0
    ci = {}
    for k in ("up", "base", "down"):
        lo, hi, _ = block_ci(idx, [1.0 if o == k else 0.0 for o in outs], gap) if nb >= MIN_BLOCKS else (None, None, nb)
        ci[k] = [r(100 * lo, 0), r(100 * hi, 0)] if lo is not None else None
    allo = scenario_outcomes(s, pool, h, d_up, d_dn)
    n = len(allo)
    br = None
    if n:
        pu, pd = round(100 * allo.count("up") / n), round(100 * allo.count("down") / n)
        br = {"n": n, "up": pu, "down": pd, "base": 100 - pu - pd}
    out = {"ci": ci, "blocks": nb, "base_rate": br}
    if nb < MIN_BLOCKS:
        out["ci_note"] = "独立行情段只有 %d 段，不给区间" % nb
    return out


def benchmark_of(symbol):
    """个股对比的指数：美股标普 500；港股恒生指数；科创板科创 50；创业板创业板指；其余 A 股沪深 300。"""
    code, mkt = symbol.rsplit(".", 1)
    mkt = mkt.upper()
    if mkt == "US":
        return ".SPX.US", "标普500"
    if mkt == "HK":
        return "HSI.HK", "恒生指数"
    if code.startswith("688"):
        return "000688.SH", "科创50"
    if code.startswith(("300", "301")):
        return "399006.SZ", "创业板指"
    return "000300.SH", "沪深300"


def beta_vs(bars, bench_bars, d, n=60):
    """截至交易日 d 的最近 n 个共同交易日：beta（日收益回归斜率）、相关系数、区间涨跌与超额。"""
    bc = {b["d"]: b["c"] for b in bench_bars}
    common = [(b["d"], b["c"], bc[b["d"]]) for b in bars if b["d"] <= d and b["d"] in bc]
    if len(common) < n + 1:
        return None
    w = common[-(n + 1):]
    rs = [w[k][1] / w[k - 1][1] - 1 for k in range(1, len(w))]
    rb = [w[k][2] / w[k - 1][2] - 1 for k in range(1, len(w))]
    mb, ms = sum(rb) / n, sum(rs) / n
    cov = sum((a - ms) * (b - mb) for a, b in zip(rs, rb)) / n
    vb = sum((b - mb) ** 2 for b in rb) / n
    vs = sum((a - ms) ** 2 for a in rs) / n
    if vb <= 0:
        return None
    beta = cov / vb
    stock_ret = w[-1][1] / w[0][1] - 1
    bench_ret = w[-1][2] / w[0][2] - 1
    return {"n": n, "start": w[0][0], "end": w[-1][0], "beta": r(beta, 2),
            "corr": r(cov / math.sqrt(vs * vb), 2) if vs > 0 else None,
            "stock_ret": r(100 * stock_ret, 1), "bench_ret": r(100 * bench_ret, 1),
            "excess": r(100 * (stock_ret - bench_ret), 1),
            "alpha": r(100 * (stock_ret - beta * bench_ret), 1)}


# ---------------------------------------------------------------- 关键位

def nice_step(price):
    target = price * 0.03
    best = None
    for k in range(-3, 7):
        for m in (1, 2, 5):
            v = m * 10 ** k
            if best is None or abs(math.log(v / target)) < abs(math.log(best / target)):
                best = v
    return best


PRIO = {"swing": 3, "today": 3, "52w": 3, "ma": 2, "round": 1}


def key_levels(s, i, n_up=3, n_dn=3):
    """候选：今日高低、近 120 日摆动高低点（左右各 5 根）、52 周高低、MA5/10/20/60/120/250、整数关。
    相距 < max(0.2%, 0.35×日波动率) 的候选合并为一档，取优先级最高者的价位。"""
    bars = s.bars
    c = s.c[i]
    cand = [(s.h[i], "today", "今日高点"), (s.l[i], "today", "今日低点")]
    lo_i = max(0, i - 120)
    for j in range(lo_i, i):
        a, b = max(0, j - 5), min(i, j + 5)
        if s.h[j] == max(s.h[a:b + 1]):
            cand.append((s.h[j], "swing", "前高 %s" % bars[j]["d"][5:]))
        if s.l[j] == min(s.l[a:b + 1]):
            cand.append((s.l[j], "swing", "前低 %s" % bars[j]["d"][5:]))
    w0 = max(0, i - 249)
    h52, l52 = max(s.h[w0:i + 1]), min(s.l[w0:i + 1])
    cand.append((h52, "52w", "52 周高点"))
    cand.append((l52, "52w", "52 周低点"))
    for n in (5, 10, 20, 60, 120, 250):
        m = s.ma(n, i)
        if m:
            cand.append((m, "ma", "%d 日均线" % n))
    step = nice_step(c)
    base = math.floor(c / step) * step
    for k in range(-3, 5):
        v = base + k * step
        if v > 0:
            cand.append((v, "round", "整数关"))
    sg = s.sigma(20, i) or 0.01
    tol = max(0.002, 0.35 * sg)
    cand.sort(key=lambda x: x[0])
    clusters = []
    for p, kind, label in cand:
        if clusters and p <= clusters[-1]["anchor"] * (1 + tol):
            clusters[-1]["members"].append((p, kind, label))
        else:
            clusters.append({"anchor": p, "members": [(p, kind, label)]})
    out = []
    for cl in clusters:
        ms = sorted(cl["members"], key=lambda m: (-PRIO[m[1]], abs(m[0] - c)))
        labels = []
        for m in ms:
            if m[2] not in labels:
                labels.append(m[2])
        out.append({"price": ms[0][0], "kind": ms[0][1], "labels": labels[:3]})
    gap = 0.0015
    above = [x for x in out if x["price"] > c * (1 + gap)]
    below = [x for x in out if x["price"] < c * (1 - gap)][::-1]
    for x in above:
        x["dist_pct"] = r(pct(x["price"], c), 2)
    for x in below:
        x["dist_pct"] = r(pct(x["price"], c), 2)
    return above[:n_up], below[:n_dn], {"tol_pct": r(tol * 100, 2), "round_step": step}


def pick_target(levels, c, min_dist):
    for x in levels:
        if abs(x["price"] / c - 1) >= min_dist:
            return x
    return levels[-1] if levels else None


def fmt_price(p, ref=None):
    ref = ref if ref is not None else p
    if p is None:
        return "—"
    if ref >= 1000:
        return "%.0f" % p
    if ref >= 100:
        return "%.1f" % p
    return "%.2f" % p


WEEK = "一二三四五六日"


def weekday_cn(date_iso):
    return "周" + WEEK[dt.date.fromisoformat(date_iso).weekday()]


def dump(obj, path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=1)
    return path
