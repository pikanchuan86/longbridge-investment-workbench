"""财报双买 Kelly v2 共用函数（严格只读，绝不下单）。

只读：长桥 CLI 只允许 finance-calendar / quote / option(chain|quote) / depth / kline / trading；
网页只读 ApexVol 公开页和 Nasdaq 财报日历。没有任何下单代码。

口径：
- 历史样本 x = |实际次日收盘移动| / 当时期权定价移动（ApexVol 表，"moved … by the next close"）。
- 先把每只票的 x 均值向全体票的基准收缩（经验贝叶斯，正态-正态）。
- 再按「今天实际要付的 straddle」把 x 换成每单位权利金的净收益 r：
  预测移动 M = x × 今天 ApexVol 预期移动；退出价值 ≈ straddle 在 S(1±M) 的内在价值均值（偏保守）；
  买在 ask、卖时再付半个价差、两边佣金。r = 净退出 / (ask 成本+佣金) − 1。
- 仓位：对 r 样本求对数最优 f（非二元公式），样本 < 20 乘 1/4，≥ 20 乘 1/2，单笔上限 25%。
"""
from __future__ import annotations

import html
import json
import math
import os
import random
import re
import shutil
import statistics as st
import subprocess
import urllib.request
from datetime import datetime, timedelta, timezone

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
ALLOWED_LB = {"finance-calendar", "quote", "option", "depth", "kline", "trading"}
ALLOWED_OPTION_SUB = {"chain", "quote"}
LONGBRIDGE = shutil.which("longbridge") or os.path.expanduser("~/.local/bin/longbridge")

# ---- 可调参数 ----
COMMISSION_PER_CONTRACT = 0.65   # 美元/张/单边，可按实际券商费率调整
FRACTION_SMALL = 0.25            # 样本 < 20：1/4 凯利
FRACTION_LARGE = 0.50            # 样本 ≥ 20：半凯利
LARGE_N = 20
MAX_SINGLE = 0.25                # 单笔占期权预算上限
NIGHT_TOTAL_MULT = 1.5           # 同一入场日合计 ≤ 单注最大仓位 × 1.5
MAX_SPREAD_PCT = 8.0             # 单腿价差 / 中间价
MIN_OI = 200
MIN_N = 8                        # 少于 8 期不算
GATE_P = 0.10                    # bootstrap 下平均 r ≤ 0 的概率需 < 10%
BOOT = 2000


def kelly_dir() -> str:
    env_dir = os.environ.get("WORKBENCH_KELLY_DIR")
    if env_dir:
        return env_dir
    ws = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    return os.path.join(ws, "data", "kelly")


def lb(*args, timeout: int = 40):
    if args[0] not in ALLOWED_LB or (args[0] == "option" and args[1] not in ALLOWED_OPTION_SUB):
        raise RuntimeError(f"blocked longbridge command: {args[:2]}")
    p = subprocess.run([LONGBRIDGE, *args, "--format", "json"], capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout).strip()[:200])
    return json.loads(p.stdout)


def http_get(url: str, timeout: int = 20, accept: str | None = None) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, **({"Accept": accept} if accept else {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="ignore")


def et_offset(u: datetime) -> int:
    y = u.year

    def nth_sunday(month: int, n: int) -> datetime:
        d = datetime(y, month, 1, tzinfo=timezone.utc)
        d += timedelta(days=(6 - d.weekday()) % 7)
        return d + timedelta(weeks=n - 1)

    dst_start = nth_sunday(3, 2) + timedelta(hours=7)
    dst_end = nth_sunday(11, 1) + timedelta(hours=6)
    return -4 if dst_start <= u < dst_end else -5


def et_now() -> datetime:
    u = datetime.now(timezone.utc)
    return u + timedelta(hours=et_offset(u))


def bj_now_str() -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M")


def us_trading_days(start: str, end: str) -> list[str]:
    d = lb("trading", "days", "US", "--start", start, "--end", end)
    return sorted(set(d.get("trading_days", [])) | set(d.get("half_trading_days", [])))


PAT = re.compile(r"(\d{4}-\d{2}-\d{2}): moved ([+\-−]?[\d.]+)%, priced ±([\d.]+)%")


def apex(t: str) -> dict:
    """返回 {'rows': [(date, priced%, |moved|%)] 按日期从旧到新, 'expected_move_pct', 'page_ok'}。"""
    s = http_get(f"https://apexvol.com/earnings/{t}")
    s = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", " ", s)
    txt = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s)))
    rows = sorted({(d, float(p), abs(float(m.replace("−", "-")))) for d, m, p in PAT.findall(txt)})
    em = re.search(r"move of about ±([\d.]+)%", txt)
    return {
        "rows": rows[-12:],
        "expected_move_pct": float(em.group(1)) if em else None,
        "page_ok": "Last 12 reports" in txt or "moves after the last" in txt,
    }


def ratios(rows) -> list[float]:
    return [m / p for _, p, m in rows if p > 0]


def shrink_params(all_ratio_lists) -> dict | None:
    """全体票的基准：总均值 mu0 与票间真实方差 tau2（扣掉抽样噪声）。"""
    lists = [x for x in all_ratio_lists if len(x) >= MIN_N]
    if len(lists) < 10:
        return None
    means = [st.mean(x) for x in lists]
    se2 = [st.variance(x) / len(x) for x in lists]
    mu0 = st.mean(means)
    tau2 = max(st.variance(means) - st.mean(se2), 1e-6)
    return {"mu0": mu0, "tau2": tau2, "n_tickers": len(lists)}


def shrink(xs: list[float], prior: dict | None):
    m = st.mean(xs)
    if not prior:
        return xs, 1.0, m
    se2 = st.variance(xs) / len(xs)
    w = prior["tau2"] / (prior["tau2"] + se2)
    m_s = prior["mu0"] + w * (m - prior["mu0"])
    return [x - (m - m_s) for x in xs], w, m_s


def payoff(x: float, em_pct: float, spot: float, strike: float, ask_sum: float, half_spread_sum: float, comm: float) -> float:
    """单个历史样本映射到今天这笔 straddle 的每单位成本净收益。"""
    move = max(x, 0.0) * em_pct / 100
    v = 0.5 * (abs(spot * (1 + move) - strike) + abs(spot * (1 - move) - strike))
    cost = ask_sum * 100 + comm
    net = max(v - half_spread_sum, 0.0) * 100 - comm
    return net / cost - 1


def log_kelly(rs: list[float]) -> float:
    if not rs or st.mean(rs) <= 0:
        return 0.0

    def g(f: float) -> float:
        return sum(math.log(max(1 + f * r, 1e-12)) for r in rs) / len(rs)

    lo, hi = 0.0, 0.999
    for _ in range(100):
        a, b = lo + (hi - lo) / 3, hi - (hi - lo) / 3
        if g(a) < g(b):
            lo = a
        else:
            hi = b
    return (lo + hi) / 2


def p_mean_le0(rs: list[float], seed: int = 0) -> float:
    rnd = random.Random(seed)
    n = len(rs)
    hits = sum(1 for _ in range(BOOT) if sum(rnd.choice(rs) for _ in range(n)) <= 0)
    return hits / BOOT


def fraction_for(n: int) -> float:
    return FRACTION_SMALL if n < LARGE_N else FRACTION_LARGE


def pick_expiry(t: str, exit_day: str) -> str | None:
    exps = sorted(e["expiry_date"] for e in lb("option", "chain", f"{t}.US"))
    ok = [e for e in exps if e >= exit_day]
    return ok[0] if ok else None


def straddle_snapshot(t: str, expiry: str, strike: float | None = None) -> dict:
    """ATM（或给定行权价）straddle 的实时报价：两腿 bid/ask/mid/OI/IV，现价。只取数。"""
    q = lb("quote", f"{t}.US")[0]
    spot = float(q["last"])
    if strike is None:
        chain = lb("option", "chain", f"{t}.US", "--date", expiry)
        strike = float(min(chain, key=lambda r: abs(float(r["strike"]) - spot))["strike"])
    yymmdd = expiry[2:4] + expiry[5:7] + expiry[8:10]
    legs = {}
    for side in ("C", "P"):
        sym = f"{t}{yymmdd}{side}{int(round(strike * 1000))}.US"
        oqs = lb("option", "quote", sym)
        if not oqs:
            raise RuntimeError(f"{sym} 无报价")
        oq = oqs[0]
        dp = lb("depth", sym)
        bid = float(dp["bids"][0]["price"]) if dp.get("bids") else 0.0
        ask = float(dp["asks"][0]["price"]) if dp.get("asks") else 0.0
        mid = (bid + ask) / 2 if bid and ask else None
        legs[side] = {
            "symbol": sym,
            "bid": bid,
            "ask": ask,
            "mid": mid,
            "last": float(oq.get("last") or 0),
            "oi": int(oq.get("open_interest") or 0),
            "iv": float(oq.get("implied_volatility") or 0),
            "quote_ts": oq.get("timestamp"),
            "spread_pct": round((ask - bid) / mid * 100, 2) if mid else None,
        }
    snap = {
        "ticker": t,
        "expiry": expiry,
        "strike": strike,
        "spot": spot,
        "spot_ts": q.get("timestamp"),
        "taken_bj": bj_now_str(),
        "legs": legs,
    }
    if all(l["mid"] for l in legs.values()):
        snap["mid_sum"] = round(legs["C"]["mid"] + legs["P"]["mid"], 4)
        snap["ask_sum"] = round(legs["C"]["ask"] + legs["P"]["ask"], 4)
        snap["bid_sum"] = round(legs["C"]["bid"] + legs["P"]["bid"], 4)
        snap["mid_pct_of_spot"] = round(snap["mid_sum"] / spot * 100, 3)
    return snap


def depth_ok(snap: dict) -> bool:
    return all(
        l["oi"] >= MIN_OI and l["spread_pct"] is not None and l["spread_pct"] <= MAX_SPREAD_PCT
        for l in snap["legs"].values()
    )


def kline_close(symbol: str, day: str) -> float | None:
    d = datetime.strptime(day, "%Y-%m-%d").date()
    rows = lb("kline", "history", symbol, "--start", (d - timedelta(days=3)).isoformat(), "--end", (d + timedelta(days=3)).isoformat())
    for r in rows:
        if r["time"][:10] == day:
            return float(r["close"])
    return None
