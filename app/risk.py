from __future__ import annotations

from datetime import date, datetime
import math
from typing import Any
from zoneinfo import ZoneInfo

from core import decimal, round_or_none
from normalize import account_source_trust, current_margin_accounts, to_base
from opportunities import signal_timestamp
from signal_store import market_timezone


def daily_returns(candles: list[dict[str, Any]]) -> list[float]:
    clean = [v for row in candles if (v := decimal(row.get("close"))) is not None and v > 0]
    return [clean[i] / clean[i - 1] - 1 for i in range(1, len(clean))]


def _session_date(row: dict[str, Any], zone: ZoneInfo) -> date | None:
    value = next((row[k] for k in ("time", "timestamp", "date") if row.get(k) not in (None, "")), None)
    if isinstance(value, bool):
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, str) and len(value.strip()) == 10:
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            pass
    stamp = signal_timestamp(value, "UTC")
    try:
        return stamp.astimezone(zone).date() if stamp is not None else None
    except (OverflowError, ValueError):
        return None


def return_intervals(candles: list[dict[str, Any]], symbol: str) -> dict[tuple[date, date], float]:
    """Returns keyed by both endpoint sessions, reserved for date-aligned Beta."""
    zone = ZoneInfo(market_timezone(symbol))
    closes: dict[date, float | None] = {}
    for row in candles:
        session = _session_date(row, zone)
        if session is None:
            return {}
        close = decimal(row.get("close"))
        closes[session] = None if session in closes or close is None or close <= 0 else close
    ordered = sorted(closes)
    returns = {}
    for start, end in zip(ordered, ordered[1:]):
        sc, ec = closes[start], closes[end]
        if sc is not None and ec is not None and math.isfinite(val := ec / sc - 1):
            returns[(start, end)] = val
    return returns


def beta(asset: list[float], benchmark: list[float]) -> float | None:
    """Covariance Beta for equal-length, already aligned finite observations."""
    size = len(asset)
    if size != len(benchmark) or size < 20 or not all(math.isfinite(x) for seq in (benchmark, asset) for x in seq) or min(benchmark) == max(benchmark):
        return None
    mx, my = sum(benchmark) / size, sum(asset) / size
    variance = sum((x - mx) ** 2 for x in benchmark) / (size - 1)
    if variance == 0:
        return None
    return round(sum((benchmark[i] - mx) * (asset[i] - my) for i in range(size)) / (size - 1) / variance, 3)


def volatility(returns: list[float]) -> float | None:
    if len(returns) < 20:
        return None
    mean = sum(returns) / len(returns)
    return round(math.sqrt(sum((x - mean) ** 2 for x in returns) / (len(returns) - 1)) * math.sqrt(252) * 100, 2)


def max_drawdown(candles: list[dict[str, Any]]) -> float | None:
    clean = [v for row in candles if (v := decimal(row.get("close"))) is not None and v > 0]
    if not clean:
        return None
    peak, worst = clean[0], 0.0
    for val in clean:
        peak = max(peak, val)
        worst = min(worst, val / peak - 1)
    return round(worst * 100, 2)


def cluster_for(symbol: str, clusters: dict[str, list[str]]) -> str:
    return next((name for name, syms in clusters.items() if symbol in syms), f"{symbol} 单股")


def _build_stresses(positions: list[dict[str, Any]], account: dict[str, Any], trust: dict[str, Any],
                    clusters: dict[str, list[str]], config: dict[str, Any], accounts_complete: bool, net_assets: float) -> list[dict[str, Any]]:
    underlyings = list(dict.fromkeys((r.get("option") or {}).get("underlying", r["symbol"]) for r in positions))
    scenarios = (
        list(config.get("stress_scenarios", []))
        + [{"name": f"当前持仓整体下跌 {int(abs(s) * 100)}%", "default_shock": s} for s in (-0.1, -0.2, -0.3)]
        + [{"name": f"{sym} 单独下跌 20%", "default_shock": 0, "symbol_shocks": {sym: -0.2}} for sym in underlyings[:8]]
    )
    broker_accounts = account.get("broker_accounts", [])
    known_broker_keys = {b.get("account_key") for b in broker_accounts}
    has_unassigned = any(r.get("account_key") not in known_broker_keys for r in positions)
    source_status_by_key = {s.get("account_key"): s["status"] for s in trust["sources"]}
    stresses = []
    for scenario in scenarios:
        loss, breakdown = 0.0, []
        for row in positions:
            sym = (row.get("option") or {}).get("underlying", row["symbol"])
            cluster = cluster_for(sym, clusters)
            shock = scenario.get("symbol_shocks", {}).get(sym, scenario.get("cluster_shocks", {}).get(cluster, scenario["default_shock"]))
            if row.get("option") or row.get("asset_type") == "unknown_derivative" or row.get("market_value_base") is None:
                breakdown.append({"symbol": row["symbol"], "account_key": row.get("account_key"), "cluster": cluster,
                                  "shock_pct": round(shock * 100, 1), "impact": None, "reason": "缺少期权重估数据，未纳入即时压力合计"})
            else:
                impact = (row.get("market_value_base") or 0) * shock
                loss += impact
                breakdown.append({"symbol": row["symbol"], "account_key": row.get("account_key"), "cluster": cluster, "shock_pct": round(shock * 100, 1), "impact": round(impact, 2)})
        partial = not accounts_complete or any(r["impact"] is None for r in breakdown)
        broker_impacts = []
        for broker in broker_accounts:
            key = broker.get("account_key")
            items = [r for r in breakdown if r.get("account_key") == key]
            known = not has_unassigned and broker.get("status") != "unavailable" and broker.get("net_assets") is not None and all(r["impact"] is not None for r in items)
            b_impact = sum(r["impact"] for r in items) if known else None
            nav_after = broker["net_assets"] + b_impact if broker.get("net_assets") is not None and b_impact is not None else None
            margin = broker.get("maintenance_margin")
            src_state = source_status_by_key.get(key, "unverified")
            broker_impacts.append({
                "broker": broker["broker"], "account_key": key, "source_status": broker.get("status"),
                "status": "partial" if not known else "complete" if src_state == "fresh" else "cached",
                "estimated_pnl": b_impact, "net_assets_after": nav_after,
                "maintenance_surplus_after": nav_after - margin if nav_after is not None and margin is not None else None,
            })
        stresses.append({
            "name": scenario["name"], "status": "partial" if partial else "complete" if trust["fresh"] else trust["status"],
            "source_trust": trust, "estimated_pnl": None if partial else round(loss, 2), "known_equity_pnl": round(loss, 2),
            "estimated_nav_change_pct": round(loss / net_assets * 100, 2) if net_assets > 0 and not partial else None,
            "breakdown": breakdown, "broker_impacts": broker_impacts,
            "assumption": "价格冲击假设，非预测；维持保证金固定为当前值，不代表真实强平阈值",
        })
    return stresses


def portfolio_risk(account: dict[str, Any], histories: dict[str, list[dict[str, Any]]], config: dict[str, Any]) -> dict[str, Any]:
    net_assets = account.get("net_assets") or 0
    positions = account.get("positions", [])
    trust = account_source_trust(account)
    accounts_complete = trust["amounts_complete"] if account.get("broker_accounts") else account.get("net_assets") is not None
    exposure_complete = accounts_complete and account.get("net_assets") is not None and all(r.get("market_value_base") is not None and r.get("asset_type") != "unknown_derivative" for r in positions)
    clusters = config.get("risk_clusters", {})
    benchmark_returns = return_intervals(histories.get("SPY.US", []), "SPY.US")
    cluster_values: dict[str, float] = {}
    symbol_values: dict[str, float] = {}
    option_exposure: list[dict[str, Any]] = []
    metrics: list[dict[str, Any]] = []
    today = date.today()

    for row in positions:
        symbol = row["symbol"]
        abs_val = abs(row.get("market_value_base") or 0)
        underlying = (row.get("option") or {}).get("underlying", symbol)
        cluster = cluster_for(underlying, clusters)
        cluster_values[cluster] = cluster_values.get(cluster, 0) + abs_val
        symbol_values[symbol] = symbol_values.get(symbol, 0) + abs_val
        candles = histories.get(symbol, [])
        dated = return_intervals(candles, symbol)
        paired = sorted(dated.keys() & benchmark_returns.keys())
        metrics.append({
            "symbol": symbol, "cluster": cluster, "weight_pct": row.get("weight_pct"),
            "beta_spy": beta([dated[k] for k in paired], [benchmark_returns[k] for k in paired]),
            "beta_spy_sample_count": len(paired), "beta_spy_last_paired_date": paired[-1][1].isoformat() if paired else None,
            "volatility_pct": volatility(daily_returns(candles)), "max_drawdown_pct": max_drawdown(candles),
        })
        if option := row.get("option"):
            qty = row.get("quantity") or 0
            days = (date.fromisoformat(option["expiry"]) - today).days
            option_exposure.append({
                "symbol": symbol, "underlying": option["underlying"], "right": option["right"], "quantity": qty,
                "multiplier": option["multiplier"], "strike": option["strike"], "expiry": option["expiry"], "days_to_expiry": days,
                "short": qty < 0, "account_key": row.get("account_key"), "broker": row.get("broker"),
                "notional_base": to_base(abs(qty) * option["strike"] * option["multiplier"], row.get("currency", account.get("base_currency", "USD")), account.get("rates", {"USD": 1})),
                "cost_value_base": row.get("cost_value_base"), "market_value_base": row.get("market_value_base"),
                "valuation_status": row.get("valuation_status", "quoted"),
                "expiry_warning": days <= config["risk"]["option_expiry_warning_days"],
            })

    gross_mv = sum(symbol_values.values())
    concentration = sorted(
        ({"cluster": n, "value": round(v, 2), "weight_pct": round(v / net_assets * 100, 2) if net_assets > 0 else None} for n, v in cluster_values.items()),
        key=lambda r: r["value"], reverse=True,
    )
    hhi = round(sum((v / gross_mv) ** 2 for v in symbol_values.values()) * 10000, 1) if gross_mv else None
    stresses = _build_stresses(positions, account, trust, clusters, config, accounts_complete, net_assets)
    put_amounts = [o["notional_base"] for o in option_exposure if o["short"] and o["right"] == "put"]
    short_put_assignment = sum(put_amounts) if all(v is not None for v in put_amounts) and not any(r.get("asset_type") == "unknown_derivative" for r in positions) else None
    implicit_leverage = round((gross_mv + (short_put_assignment or 0)) / net_assets, 3) if net_assets > 0 and exposure_complete and short_put_assignment is not None else None

    warnings: list[dict[str, Any]] = []
    if trust["status"] in ("cached", "partial"):
        warnings.append({"level": "high" if trust["status"] == "partial" else "medium",
                         "message": "账户来源不完整，风险合计不可确认" if trust["status"] == "partial" else "风险估算含缓存或过期账户数据，请恢复连接后复核"})
    if account.get("net_assets") is not None and net_assets <= 0:
        warnings.append({"level": "high", "message": "净资产非正，百分比与杠杆不适用；请立即核对账户资金"})
    if not exposure_complete:
        unquoted = [r["symbol"] for r in positions if r.get("valuation_status") == "unquoted_option"]
        other_missing = [r["symbol"] for r in positions if (r.get("market_value_base") is None or r.get("asset_type") == "unknown_derivative") and r.get("valuation_status") != "unquoted_option"]
        if unquoted and not other_missing and accounts_complete and account.get("net_assets") is not None:
            warnings.append({"level": "medium", "message": f"期权持仓缺少实时报价（{'、'.join(unquoted)}），总敞口与杠杆暂不合并估算"})
        else:
            warnings.append({"level": "high", "message": "部分持仓市值或合约类型未知，敞口与压力测试不完整"})
    for opt in option_exposure:
        if opt.get("expiry_warning"):
            warnings.append({"level": "high" if opt["days_to_expiry"] <= 14 else "medium", "symbol": opt["symbol"],
                             "message": f"期权 {opt['symbol']} 将于 {opt['expiry']} 到期（剩余 {opt['days_to_expiry']} 天）"})
    for sym, val in symbol_values.items():
        if (w := (val / net_assets * 100 if net_assets else 0)) >= config["risk"]["position_warning_pct"]:
            warnings.append({"level": "high", "symbol": sym, "message": f"{sym} 合计敞口占净资产 {w:.1f}%"})
    for row in concentration:
        if not row["cluster"].endswith(" 单股") and (row.get("weight_pct") or 0) >= config["risk"]["cluster_warning_pct"]:
            warnings.append({"level": "high", "message": f"{row['cluster']} 风险簇 {row['weight_pct']:.1f}%"})
    cash_pct = round(account["cash"] / net_assets * 100, 2) if net_assets > 0 and account.get("cash") is not None else None
    if cash_pct is not None and cash_pct < config["risk"]["cash_floor_pct"]:
        warnings.append({"level": "medium", "message": f"现金比例 {cash_pct:.1f}% 低于下限"})

    broker_margin = account.get("broker_accounts", [])
    current_margin = current_margin_accounts(broker_margin, config)
    margin_account = min(current_margin, key=lambda r: r["margin_buffer_pct"]) if current_margin else None
    fresh_keys = {s["account_key"] for s in trust["sources"] if s["status"] == "fresh"}
    for broker in broker_margin:
        if broker.get("account_key") not in fresh_keys:
            continue
        label = broker["broker"] + (" " + broker["account_key"][-4:] if sum(b["broker"] == broker["broker"] for b in broker_margin) > 1 else "")
        key = broker.get("account_key")
        if broker.get("buy_power") is not None and broker["buy_power"] < 0:
            warnings.append({"level": "high", "account_key": key, "message": f"{label} 购买力为负 {broker['buy_power']:,.2f}，其他券商资金不能抵用"})
        if (broker.get("margin_call") or 0) > 0:
            warnings.append({"level": "high", "message": f"{label} 券商追加保证金要求 {broker['margin_call']:,.2f}"})
        if (broker.get("initial_margin_gap") or 0) > 0:
            warnings.append({"level": "high", "account_key": key, "message": f"{label} 初始保证金缺口 {broker['initial_margin_gap']:,.2f}"})
        if broker.get("margin_buffer_pct") is not None and broker["margin_buffer_pct"] < config["risk"]["margin_buffer_warning_pct"]:
            warnings.append({"level": "high", "account_key": key, "message": f"{label} 维持保证金缓冲 {broker['margin_buffer_pct']:.1f}%"})
        if broker.get("maintenance_margin") is None:
            warnings.append({"level": "medium", "message": f"{label} 维持保证金未获取到，不能判断资金安全"})

    known_broker_keys = {b.get("account_key") for b in broker_margin}
    shares = {(k, s): sum(max(r.get("quantity") or 0, 0) for r in positions if not r.get("option") and r.get("account_key") == k and r["symbol"] == s)
              for k, s in {(r.get("account_key"), r["symbol"]) for r in positions if not r.get("option")}}
    cash_available = {r.get("account_key"): max(r.get("cash") or 0, 0) for r in broker_margin}
    for opt in sorted(option_exposure, key=lambda r: r["expiry"]):
        if not opt["short"]:
            opt["coverage"] = "买方：最大权利金损失需按成本复核"
            continue
        key = opt["account_key"]
        if key not in known_broker_keys:
            opt["coverage"] = "账户归属未核验，不能认定覆盖"
            warnings.append({"level": "high", "message": f"{opt['symbol']}：账户归属未核验"})
            continue
        if opt["right"] == "call":
            sk = (key, opt["underlying"])
            req = abs(opt["quantity"]) * opt["multiplier"]
            cov = min(req, shares.get(sk, 0))
            shares[sk] = shares.get(sk, 0) - cov
            opt["covered_units"], opt["uncovered_units"] = cov, req - cov
            opt["coverage"] = "同账户正股足额覆盖" if cov == req else f"未覆盖正股义务 {req - cov:g} 股"
        else:
            req = opt["notional_base"]
            cov = min(req, cash_available.get(key, 0)) if req is not None else 0
            cash_available[key] = cash_available.get(key, 0) - cov
            opt["coverage"] = "同账户现金足额担保" if req is not None and cov == req else "同账户现金不足或名义额未知"
        if "足额" not in opt["coverage"]:
            warnings.append({"level": "high", "message": f"{opt['symbol']}：{opt['coverage']}"})

    vol_by_sym = {m["symbol"]: m.get("volatility_pct") or 0 for m in metrics}
    factor_values: dict[str, float] = {}
    for row in positions:
        labels = [cluster_for((row.get("option") or {}).get("underlying", row["symbol"]), clusters)]
        if row.get("price") is not None and 0 < row["price"] < 1 and not row.get("option"):
            labels.append("低价股（参考价低于 1）")
        if vol_by_sym.get(row["symbol"], 0) >= 100:
            labels.append("高历史波动（年化超过 100%）")
        for label in labels:
            factor_values[label] = factor_values.get(label, 0) + abs(row.get("market_value_base") or 0)
    factors = [{"name": k, "weight_pct": round(v / net_assets * 100, 2) if net_assets > 0 else None} for k, v in factor_values.items()]

    return {
        "cash_pct": cash_pct, "gross_exposure": round(gross_mv, 2) if exposure_complete else None,
        "known_gross_exposure": round(gross_mv, 2), "hhi": hhi if exposure_complete else None,
        "implicit_leverage": implicit_leverage, "margin_buffer_pct": margin_account["margin_buffer_pct"] if margin_account else None,
        "margin_buffer_basis": "最紧独立账户（仅有效未过期数据）", "broker_margin": broker_margin,
        "margin_buffer_account": {k: margin_account.get(k) for k in ("broker", "account_key", "data_as_of")} if margin_account else None,
        "source_trust": trust,
        "margin_amounts_complete": accounts_complete and bool(broker_margin) and all(r.get("margin_buffer_pct") is not None for r in broker_margin),
        "margin_data_complete": trust["fresh"] and bool(broker_margin) and all(r.get("margin_buffer_pct") is not None for r in broker_margin),
        "position_metrics": metrics, "clusters": concentration, "risk_factors": factors,
        "options": sorted(option_exposure, key=lambda r: r["days_to_expiry"]),
        "short_put_assignment_notional": round_or_none(short_put_assignment), "stress_tests": stresses, "warnings": warnings,
    }
