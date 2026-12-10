"""Service bridge for read-only Earnings Straddle Kelly v2 audit & local paper-trade report.

Strictly read-only: NEVER places orders, NEVER accesses personal brokerage accounts/balances.
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

KELLY_DIR = Path(__file__).resolve().parent / "kelly"
if str(KELLY_DIR) not in sys.path:
    sys.path.insert(0, str(KELLY_DIR))

import kellylib as K  # noqa: E402

_KELLY_TRIGGER_RE = re.compile(
    r"财报双买|双买|跨式|straddle|kelly|凯利|财报期权赔率|财报跨式",
    re.IGNORECASE,
)
_PAPER_REPORT_RE = re.compile(r"模拟盘|paper\s*report|结算统计|自存\s*straddle", re.IGNORECASE)

_US_ALIASES: list[tuple[str, str]] = [
    ("英伟达", "NVDA"), ("博通", "AVGO"), ("特斯拉", "TSLA"), ("苹果", "AAPL"),
    ("微软", "MSFT"), ("谷歌", "GOOGL"), ("亚马逊", "AMZN"), ("拼多多", "PDD"),
    ("台积电", "TSM"), ("蔚来", "NIO"), ("好市多", "COST"), ("露露乐蒙", "LULU"),
    ("甲骨文", "ORCL"), ("美光", "MU"), ("奈飞", "NFLX"), ("超微", "AMD"),
]
_STOP_WORDS = {"AI", "US", "HK", "SH", "SZ", "PE", "PB", "IV", "MA", "ETF", "OI", "EV", "ATM", "OTM", "ITM", "USD", "FRED", "CPI", "PCE", "VIX"}


def detect_kelly_intent(query: str) -> dict[str, Any] | None:
    text = (query or "").strip()
    if not text or not _KELLY_TRIGGER_RE.search(text):
        return None
    if _PAPER_REPORT_RE.search(text):
        return {"kind": "paper_report"}
    up = text.upper()
    m = re.search(r"\b([A-Z]{1,5})\.US\b", up)
    if m:
        return {"kind": "straddle_eval", "ticker": m.group(1)}
    for alias, ticker in _US_ALIASES:
        if alias in text:
            return {"kind": "straddle_eval", "ticker": ticker}
    bare = [w for w in re.findall(r"\b([A-Z]{2,5})\b", up) if w not in _STOP_WORDS]
    if bare:
        return {"kind": "straddle_eval", "ticker": bare[0]}
    return None


def _load_prior() -> dict[str, Any] | None:
    candidates = [
        Path(K.kelly_dir()) / "history.json",
    ]
    for p in candidates:
        if not p.exists():
            continue
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            hist = raw.get("history") if isinstance(raw, dict) else {}
            if not isinstance(hist, dict):
                continue
            lists = []
            for v in hist.values():
                rows = v.get("rows", []) if isinstance(v, dict) else [[None, x[0], x[1]] for x in v]
                lists.append(K.ratios([tuple(x) for x in rows]))
            prior = K.shrink_params(lists)
            if prior:
                return prior
        except Exception:
            continue
    return None


def evaluate_ticker_straddle(ticker: str, *, bankroll: float = 3000.0) -> dict[str, Any]:
    """Run full Kelly v2 audit on one US stock: ApexVol history + empirical-Bayes shrinkage + live Longbridge straddle."""
    t = re.sub(r"\.US$", "", str(ticker or "").strip().upper())
    if not re.fullmatch(r"[A-Z]{1,5}", t):
        raise ValueError("请提供合法美股代码（如 NVDA / AVGO / TSLA / COST）")

    apx = K.apex(t)
    rows = apx.get("rows") or []
    em_pct = apx.get("expected_move_pct")
    if len(rows) < K.MIN_N:
        raise RuntimeError(f"{t} 在 ApexVol 历史财报样本仅 {len(rows)} 期（< {K.MIN_N}），不足以计算凯利赔率")
    if em_pct is None:
        raise RuntimeError(f"{t} 在 ApexVol 暂无当前财报预期波动（expected move），无法换算实际成本赔率")

    xs = K.ratios(rows)
    prior = _load_prior()
    xs_s, shrink_w, m_shrunk = K.shrink(xs, prior)
    m_raw = sum(xs) / len(xs)

    now_et = K.et_now().date()
    tds = K.us_trading_days(now_et.isoformat(), (now_et + timedelta(days=14)).isoformat())
    next_td = next((d for d in tds if d > now_et.isoformat()), (now_et + timedelta(days=1)).isoformat())
    expiry = K.pick_expiry(t, next_td)
    if not expiry:
        raise RuntimeError(f"{t}.US 未找到到期日 ≥ {next_td} 的期权链")
    snap = K.straddle_snapshot(t, expiry)
    if "ask_sum" not in snap or "bid_sum" not in snap:
        raise RuntimeError(f"{t}.US 期权双腿买卖盘不完整，无法按真实价差测算")

    half_spread = (snap["ask_sum"] - snap["bid_sum"]) / 2
    comm = 4 * K.COMMISSION_PER_CONTRACT  # 两腿 × 进出
    rs = [K.payoff(x, em_pct, snap["spot"], snap["strike"], snap["ask_sum"], half_spread, comm) for x in xs_s]
    mean_r = sum(rs) / len(rs)
    p0 = K.p_mean_le0(rs)
    fk = K.log_kelly(rs)
    frac = K.fraction_for(len(rs))
    f_used = min(fk * frac, K.MAX_SINGLE)
    cost_per_pair = round(snap["ask_sum"] * 100 + comm / 2, 2)
    alloc_usd = round(bankroll * f_used, 2)
    pairs = int(alloc_usd // cost_per_pair) if cost_per_pair > 0 else 0
    d_ok = K.depth_ok(snap)

    reasons: list[str] = []
    if not d_ok:
        reasons.append(f"深度不达标（要求两腿 OI ≥ {K.MIN_OI} 且单腿价差 ≤ {K.MAX_SPREAD_PCT}%）")
    if mean_r <= 0:
        reasons.append("扣真实 ask/价差/佣金并向基准收缩后，期望收益 ≤ 0")
    elif p0 >= K.GATE_P:
        reasons.append(f"统计门槛未过：bootstrap 下平均收益 ≤ 0 的概率达 {p0:.0%}（门槛 < {K.GATE_P:.0%}）")
    executable = (not reasons) and f_used > 0 and pairs >= 1
    if not reasons and f_used > 0 and pairs == 0:
        reasons.append(f"按参考预算建议额仅占一组成本的 {alloc_usd / cost_per_pair:.0%}，按凯利下不了")

    verdict = "pass" if executable else "no_bet"
    return {
        "ok": True,
        "kind": "kelly_straddle",
        "ticker": t,
        "symbol": f"{t}.US",
        "title": f"{t}.US 财报双买 Kelly v2 审计",
        "taken_bj": snap["taken_bj"],
        "verdict": verdict,
        "verdict_label": "通过门槛（仍须人工核验财报日）" if verdict == "pass" else "别下注（未通过 Kelly v2 硬门）",
        "reasons": reasons,
        "spot": snap["spot"],
        "expiry": expiry,
        "strike": snap["strike"],
        "expected_move_pct": em_pct,
        "straddle_mid_pct": snap.get("mid_pct_of_spot"),
        "cost_vs_apex_priced": round((snap.get("mid_pct_of_spot") or 0) / em_pct, 2) if em_pct else None,
        "cost_per_pair_usd": cost_per_pair,
        "n_quarters": len(xs),
        "last_report_date": rows[-1][0],
        "mean_ratio_raw": round(m_raw, 3),
        "mean_ratio_shrunk": round(m_shrunk, 3),
        "shrink_weight": round(shrink_w, 2),
        "prior_used": bool(prior),
        "prior_tickers": prior["n_tickers"] if prior else 0,
        "mean_r_net_pct": round(mean_r * 100, 1),
        "p_mean_le0": round(p0, 3),
        "kelly_log_full_pct": round(fk * 100, 1),
        "kelly_fraction_label": "1/4 凯利（样本 < 20）" if len(xs) < K.LARGE_N else "半凯利（样本 ≥ 20）",
        "f_used_pct": round(f_used * 100, 2),
        "depth_ok": d_ok,
        "legs": {
            s: {
                "symbol": snap["legs"][s]["symbol"],
                "bid": snap["legs"][s]["bid"],
                "ask": snap["legs"][s]["ask"],
                "oi": snap["legs"][s]["oi"],
                "iv": round(snap["legs"][s]["iv"] * 100, 1) if snap["legs"][s]["iv"] else None,
                "spread_pct": snap["legs"][s]["spread_pct"],
            }
            for s in ("C", "P")
        },
        "commission_assumption": f"${K.COMMISSION_PER_CONTRACT}/张/单边（四边共 ${comm:.2f}）",
        "note": "仅做只读期权赔率与小样本凯利审计，绝不下单，不构成投资建议。",
    }


def format_kelly_markdown(res: dict[str, Any]) -> str:
    v_tag = "✅ 通过门槛" if res["verdict"] == "pass" else "⛔ 别下注"
    reasons = "；".join(res.get("reasons") or []) or "全部硬门通过"
    c_leg, p_leg = res["legs"]["C"], res["legs"]["P"]
    return (
        f"**{res['symbol']} 财报双买 Kelly v2 实时审计：{v_tag}**\n\n"
        f"- **实际成本 vs 定价**：现价 `{res['spot']}`，最近到期 `{res['expiry']}` ATM 行权价 `{res['strike']}`，一组 Straddle 真实 ask 成本约 `${res['cost_per_pair_usd']}`（中间价占股价 `{res['straddle_mid_pct']}%`，为 ApexVol 定价 `±{res['expected_move_pct']}%` 的 **{res['cost_vs_apex_priced']}×**）。\n"
        f"- **小样本收缩与净期望**：历史 `{res['n_quarters']}` 季移动/定价均值 `{res['mean_ratio_raw']}` → 收缩后 `{res['mean_ratio_shrunk']}`；扣真实买卖价差与双边佣金后，每单位权利金净期望 **`{res['mean_r_net_pct']:+.1f}%`**，Bootstrap `p(期望≤0)` = **`{res['p_mean_le0']:.1%}`**。\n"
        f"- **凯利仓位结论**：对数最优全凯利 `{res['kelly_log_full_pct']}%`，按 **{res['kelly_fraction_label']}** 建议仓位 **`{res['f_used_pct']}%`**。判定原因：{reasons}。\n"
        f"- **盘口深度**：Call `{c_leg['bid']}/{c_leg['ask']}`（OI `{c_leg['oi']}`，价差 `{c_leg['spread_pct']}%`）；Put `{p_leg['bid']}/{p_leg['ask']}`（OI `{p_leg['oi']}`，价差 `{p_leg['spread_pct']}%`）。\n\n"
        f"> 仅只读赔率审计，绝不下单，不构成投资建议。"
    )
