"""Deterministic Wealth Day, Reverse-PE implied growth, and Mind-the-Gap (XIRR vs same-date index) engine.

Inspired by Noah (@antibearthesis)'s "One-Page Personal Wealth Operating Manual":
- Reverse-PE math: expose what 10-year profit CAGR a stock's current P/E already prices in.
- Wealth Day diagnostics: freedom months, savings rate, 50% drawdown stress, Honesty Mirror classification.
- Mind-the-Gap audit (local workbench only): compares actual cash-flow XIRR against investing identical
  amounts on identical dates into a broad index (e.g. SPY.US). Strictly read-only.
"""
from __future__ import annotations

import math
import re
from datetime import date, datetime
from typing import Any

_WEALTH_DAY_RE = re.compile(
    r"财富日|wealth\s*day|诚实镜子|自由月数|足够宣言|一页(?:纸)?(?:个人)?(?:财富)?操作手册|归零审计|崩盘信",
    re.IGNORECASE,
)
_MIND_GAP_RE = re.compile(
    r"收益落差|行为落差|mind\s*the\s*gap|同日定投|对比.*(?:标普|指数|spy)",
    re.IGNORECASE,
)


def detect_wealth_day_intent(query: str) -> bool:
    text = (query or "").strip()
    return bool(text and _WEALTH_DAY_RE.search(text))


def detect_mind_gap_intent(query: str) -> bool:
    text = (query or "").strip()
    return bool(text and _MIND_GAP_RE.search(text))


def compute_reverse_pe(
    pe: float | None,
    *,
    horizon_years: int = 10,
    target_cagr: float = 0.10,
    exit_pe: float = 20.0,
    stress_growth: float = 0.12,
) -> dict[str, Any]:
    """Reverse-engineer implied 10-year profit CAGR from current P/E (Chapter 5 'Company X' math)."""
    if pe is None or not isinstance(pe, (int, float)) or not math.isfinite(pe):
        return {
            "available": False,
            "pe": None,
            "verdict": "无有效 PE 数据（无法做 PE 反推，需改看营收增速、毛利率与自由现金流拐点）",
        }
    pe_val = float(pe)
    if pe_val <= 0:
        return {
            "available": False,
            "pe": round(pe_val, 2),
            "verdict": "当前亏损或负 PE（不适用 PE 估值反推，核心看减亏路径、现金跑道与经营拐点）",
        }
    if pe_val > 500:
        return {
            "available": False,
            "pe": round(pe_val, 1),
            "verdict": f"PE 高达 {pe_val:.0f} 倍（微利基数失真，请改用 EV/Sales 或正常化利润率评估）",
        }

    # If current PE is already below exit_pe (e.g. 12x), use min(exit_pe, pe_val) for conservative exit too
    used_exit_pe = exit_pe if pe_val >= exit_pe else round(pe_val, 1)
    target_mult = (1.0 + target_cagr) ** horizon_years
    req_profit_mult = target_mult * (pe_val / used_exit_pe)
    req_cagr_pct = (req_profit_mult ** (1.0 / horizon_years) - 1.0) * 100.0

    # At 12% healthy annual profit growth, what annual return does the investor actually get?
    end_mult_at_12 = ((1.0 + stress_growth) ** horizon_years) * (used_exit_pe / pe_val)
    investor_cagr_at_12_pct = (end_mult_at_12 ** (1.0 / horizon_years) - 1.0) * 100.0

    if req_cagr_pct >= 20.0:
        tag = "高预期透支"
        verdict = f"当前 {pe_val:.1f} 倍 PE 若 {horizon_years} 年后回落至 {used_exit_pe:.0f} 倍，需连续 {horizon_years} 年利润年化 +{req_cagr_pct:.1f}% 才能拿到 10% 年化；若按健康 12% 增长，到手仅约 {investor_cagr_at_12_pct:+.1f}%/年（警惕好公司配烂价格）。"
    elif req_cagr_pct >= 13.0:
        tag = "偏乐观定价"
        verdict = f"当前 {pe_val:.1f} 倍 PE 按 {used_exit_pe:.0f} 倍退出测算，需未来 {horizon_years} 年利润年化 +{req_cagr_pct:.1f}% 才够 10% 年化；若保持 12% 增长，对应年化约 {investor_cagr_at_12_pct:+.1f}%。"
    elif req_cagr_pct >= 8.0:
        tag = "合理预期"
        verdict = f"当前 {pe_val:.1f} 倍 PE 隐含 {horizon_years} 年利润年化增速约 +{req_cagr_pct:.1f}%（按 {used_exit_pe:.0f} 倍退出）；若利润年增 12%，对应年化约 {investor_cagr_at_12_pct:+.1f}%。"
    else:
        tag = "低预期 / 需排雷"
        verdict = f"当前 {pe_val:.1f} 倍 PE 隐含预期较低（维持 {used_exit_pe:.0f} 倍退出需年增 +{req_cagr_pct:.1f}%）；低估值不自动等于安全边际，须重点排查基本面恶化或价值陷阱。"

    return {
        "available": True,
        "pe": round(pe_val, 2),
        "horizon_years": horizon_years,
        "target_cagr_pct": round(target_cagr * 100, 1),
        "exit_pe": round(used_exit_pe, 1),
        "req_profit_mult": round(req_profit_mult, 2),
        "req_cagr_pct": round(req_cagr_pct, 1),
        "stress_growth_pct": round(stress_growth * 100, 1),
        "investor_cagr_at_12_pct": round(investor_cagr_at_12_pct, 1),
        "tag": tag,
        "verdict": verdict,
    }


def xirr(cashflows: list[tuple[date, float]]) -> float | None:
    """Compute exact date-weighted Money-Weighted Return (XIRR) via Newton-Raphson + bisection fallback."""
    if len(cashflows) < 2:
        return None
    ordered = sorted(cashflows, key=lambda x: x[0])
    d0 = ordered[0][0]
    days = [(d - d0).days for d, _ in ordered]
    if days[-1] < 14:
        return None
    has_pos = any(amt > 0 for _, amt in ordered)
    has_neg = any(amt < 0 for _, amt in ordered)
    if not (has_pos and has_neg):
        return None

    def npv(rate: float) -> float:
        if rate <= -0.9999:
            return float("inf")
        return sum(amt / ((1.0 + rate) ** (t / 365.0)) for t, (_, amt) in zip(days, ordered))

    def dnpv(rate: float) -> float:
        return sum(-(t / 365.0) * amt / ((1.0 + rate) ** (t / 365.0 + 1.0)) for t, (_, amt) in zip(days, ordered))

    r = 0.08
    for _ in range(60):
        f = npv(r)
        df = dnpv(r)
        if not math.isfinite(f) or not math.isfinite(df) or abs(df) < 1e-12:
            break
        nxt = r - f / df
        if nxt <= -0.99 or nxt > 50.0:
            break
        if abs(nxt - r) < 1e-7:
            return round(nxt * 100.0, 2)
        r = nxt

    # Bisection fallback on [-0.95, 5.0]
    lo, hi = -0.95, 5.0
    flo, fhi = npv(lo), npv(hi)
    if flo * fhi > 0:
        return None
    for _ in range(80):
        mid = (lo + hi) / 2.0
        fmid = npv(mid)
        if abs(fmid) < 1e-7 or (hi - lo) < 1e-7:
            return round(mid * 100.0, 2)
        if flo * fmid <= 0:
            hi, fhi = mid, fmid
        else:
            lo, flo = mid, fmid
    return round(((lo + hi) / 2.0) * 100.0, 2)


def _price_on_or_before(price_series: list[tuple[str, float]], target_day: str) -> float | None:
    best = None
    for d, px in price_series:
        if d <= target_day:
            best = px
        else:
            break
    return best


def compute_mind_the_gap(
    cash_flows: list[dict[str, Any]],
    current_nav: float | None,
    as_of_day: str,
    benchmark_series: list[tuple[str, float]],
    benchmark_name: str = "SPY.US",
) -> dict[str, Any]:
    """Compare actual portfolio XIRR against investing identical cash flows on identical dates into benchmark."""
    if current_nav is None or current_nav <= 0:
        return {"available": False, "reason": "缺少有效的当前账户净资产"}
    if not cash_flows:
        return {"available": False, "reason": "尚未导入历史出入金流水（请先在本地工作台导入现金流 CSV，系统绝不凭空编造收益率）"}

    ordered_bench = sorted(benchmark_series, key=lambda x: x[0])
    if len(ordered_bench) < 5:
        return {"available": False, "reason": f"缺少足够的基准指数 {benchmark_name} 历史价格序列"}

    end_px = _price_on_or_before(ordered_bench, as_of_day) or ordered_bench[-1][1]
    actual_cf: list[tuple[date, float]] = []
    bench_cf: list[tuple[date, float]] = []
    bench_shares = 0.0
    net_invested = 0.0

    for row in sorted(cash_flows, key=lambda r: str(r.get("occurred_at") or "")):
        raw_day = str(row.get("occurred_at") or "")[:10]
        try:
            d = datetime.strptime(raw_day, "%Y-%m-%d").date()
        except ValueError:
            continue
        amt = row.get("amount_base") if row.get("amount_base") is not None else row.get("amount")
        try:
            val = float(amt)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(val) or abs(val) < 1e-6:
            continue
        flow_type = str(row.get("flow_type") or "").lower()
        if "transfer" in flow_type:
            continue
        # Convention: deposit (+val) is money leaving investor pocket (-val for XIRR)
        cf_sign = -val
        actual_cf.append((d, cf_sign))
        net_invested += val

        px = _price_on_or_before(ordered_bench, raw_day) or ordered_bench[0][1]
        if px and px > 0:
            bench_shares += val / px
            bench_cf.append((d, cf_sign))

    if not actual_cf:
        return {"available": False, "reason": "现金流记录中没有有效的外部出入金流水"}

    end_date = datetime.strptime(as_of_day[:10], "%Y-%m-%d").date()
    span_days = (end_date - actual_cf[0][0]).days
    if span_days < 30:
        return {
            "available": False,
            "reason": f"流水跨度仅 {span_days} 天（不足 30 天），年化对比失真，暂不计算收益落差",
            "span_days": span_days,
        }

    actual_cf.append((end_date, float(current_nav)))
    bench_end_val = max(0.0, bench_shares * end_px)
    bench_cf.append((end_date, bench_end_val))

    actual_xirr = xirr(actual_cf)
    bench_xirr = xirr(bench_cf)
    gap_pct = round(actual_xirr - bench_xirr, 2) if (actual_xirr is not None and bench_xirr is not None) else None
    dollar_gap = round(float(current_nav) - bench_end_val, 2)

    return {
        "available": True,
        "benchmark": benchmark_name,
        "span_days": span_days,
        "flow_count": len(actual_cf) - 1,
        "net_invested": round(net_invested, 2),
        "actual_end_nav": round(float(current_nav), 2),
        "benchmark_end_nav": round(bench_end_val, 2),
        "actual_xirr_pct": actual_xirr,
        "benchmark_xirr_pct": bench_xirr,
        "gap_pct": gap_pct,
        "dollar_gap": dollar_gap,
        "verdict": (
            f"跑赢同日定投 {benchmark_name} {gap_pct:+.2f} 个百分点（多赚 {dollar_gap:+,.1f}）"
            if (gap_pct is not None and gap_pct >= 0)
            else (
                f"落后同日定投 {benchmark_name} {abs(gap_pct):.2f} 个百分点（落差 {dollar_gap:+,.1f}）"
                if gap_pct is not None
                else "已按同日现金流完成期末净值对照"
            )
        ),
        "note": "按同一批真实出入金日期与金额模拟买入基准指数（未计股息再投和税费），仅作行为落差自查，不构成投资建议。",
    }


def local_mind_the_gap_report(snapshot: dict[str, Any], benchmark: str = "SPY.US") -> dict[str, Any]:
    """Read-only local workbench audit: compare local cash_flow_ledger XIRR against same-date SPY.US."""
    import sqlite3
    import sys
    from pathlib import Path
    import core

    acct = (snapshot.get("normalized") or {}).get("account") or {}
    nav = core.decimal(acct.get("net_assets"))
    as_of = str(acct.get("data_as_of") or snapshot.get("generated_at") or date.today().isoformat())[:10]

    rows: list[dict[str, Any]] = []
    if core.DB_PATH.exists():
        try:
            conn = sqlite3.connect(str(core.DB_PATH))
            conn.row_factory = sqlite3.Row
            cur = conn.execute(
                "SELECT occurred_at, amount_base, flow_type FROM cash_flow_ledger WHERE flow_type IN ('deposit', 'withdrawal') ORDER BY occurred_at ASC"
            )
            rows = [dict(r) for r in cur.fetchall()]
            conn.close()
        except Exception:
            rows = []

    if not rows:
        return {
            "available": False,
            "benchmark": benchmark,
            "reason": "本地现金流账本暂无 deposit/withdrawal 记录（请先在看板导入出入金 CSV，即可自动对比同日定投 SPY.US 的收益落差）",
        }

    # Fetch benchmark history via cached chart-tools (read-only)
    bench_series: list[tuple[str, float]] = []
    try:
        charts_dir = str(Path(__file__).resolve().parent / "charts")
        if charts_dir not in sys.path:
            sys.path.insert(0, charts_dir)
        import common as C  # noqa: E402
        bars = C.fetch_bars(benchmark)
        bench_series = [(b["d"], float(b["c"])) for b in bars if b.get("d") and b.get("c")]
    except Exception:
        bench_series = []

    return compute_mind_the_gap(rows, nav, as_of, bench_series, benchmark_name=benchmark)

