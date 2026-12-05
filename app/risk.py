from __future__ import annotations

import math
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from core import decimal
from normalize import to_base, account_source_trust
from opportunities import signal_timestamp
from signal_store import market_timezone


def daily_returns(candles: list[dict[str, Any]]) -> list[float]:
    closes = [decimal(row.get("close")) for row in candles]
    clean = [value for value in closes if value is not None and value > 0]
    return [clean[i] / clean[i - 1] - 1 for i in range(1, len(clean))]


def _session_date(row: dict[str, Any], zone: ZoneInfo) -> date | None:
    value = next((row[key] for key in ("time", "timestamp", "date")
                  if row.get(key) is not None and row.get(key) != ""), None)
    if isinstance(value, bool):
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    # A date-only value already labels an exchange session; midnight UTC would
    # incorrectly move US date labels to the previous trading day.
    if isinstance(value, str) and len(value.strip()) == 10:
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            pass
    # CLI v0.19.1 kline "time" is naive UTC. Daily bars start at exchange
    # midnight (see opportunities.forward_return_details), not at UTC midnight.
    stamp = signal_timestamp(value, "UTC")
    try:
        return stamp.astimezone(zone).date() if stamp is not None else None
    except (OverflowError, ValueError):
        return None


def return_intervals(candles: list[dict[str, Any]], symbol: str) -> dict[tuple[date, date], float]:
    """Returns keyed by both endpoint sessions, reserved for date-aligned Beta.

    Sort before computing returns. Duplicate sessions and invalid prices remain
    barriers, so dropping a bad close never creates a new return across it. An
    unparseable date makes the history unavailable: in unordered data we cannot
    know which interval that row would interrupt. Missing bars/market holidays
    retain their actual endpoint dates, never an assumed one-day duration.
    """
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
        start_close, end_close = closes[start], closes[end]
        if start_close is not None and end_close is not None:
            value = end_close / start_close - 1
            if math.isfinite(value):
                returns[(start, end)] = value
    return returns


def beta(asset: list[float], benchmark: list[float]) -> float | None:
    """Covariance Beta for equal-length, already aligned finite observations."""
    size = len(asset)
    if size != len(benchmark) or size < 20:
        return None
    x, y = benchmark, asset
    if not all(math.isfinite(item) for values in (x, y) for item in values):
        return None
    # A constant benchmark has no variance even when summation roundoff moves
    # its computed mean away from the repeated value.
    if min(x) == max(x):
        return None
    mean_x, mean_y = sum(x) / size, sum(y) / size
    variance = sum((item - mean_x) ** 2 for item in x) / (size - 1)
    if variance == 0:
        return None
    covariance = sum((x[i] - mean_x) * (y[i] - mean_y) for i in range(size)) / (size - 1)
    return round(covariance / variance, 3)


def volatility(returns: list[float]) -> float | None:
    if len(returns) < 20:
        return None
    mean = sum(returns) / len(returns)
    variance = sum((item - mean) ** 2 for item in returns) / (len(returns) - 1)
    return round(math.sqrt(variance) * math.sqrt(252) * 100, 2)


def max_drawdown(candles: list[dict[str, Any]]) -> float | None:
    closes = [decimal(row.get("close")) for row in candles]
    clean = [value for value in closes if value is not None and value > 0]
    if not clean:
        return None
    peak = clean[0]
    worst = 0.0
    for value in clean:
        peak = max(peak, value)
        worst = min(worst, value / peak - 1)
    return round(worst * 100, 2)


def cluster_for(symbol: str, clusters: dict[str, list[str]]) -> str:
    for name, symbols in clusters.items():
        if symbol in symbols:
            return name
    return f"{symbol} 单股"


def portfolio_risk(account: dict[str, Any], histories: dict[str, list[dict[str, Any]]], config: dict[str, Any]) -> dict[str, Any]:
    net_assets = account.get("net_assets") or 0
    positions = account.get("positions", [])
    trust = account_source_trust(account)
    # Legacy callers without source metadata remain explicitly unverified.
    accounts_complete = trust["amounts_complete"] if account.get("broker_accounts") else account.get("net_assets") is not None
    exposure_complete = accounts_complete and account.get("net_assets") is not None and all(row.get("market_value_base") is not None and row.get("asset_type") != "unknown_derivative" for row in positions)
    clusters = config.get("risk_clusters", {})
    cluster_values: dict[str, float] = {}
    option_exposure: list[dict[str, Any]] = []
    benchmark_returns = return_intervals(histories.get("SPY.US", []), "SPY.US")
    metrics: list[dict[str, Any]] = []
    today = date.today()
    for row in positions:
        symbol = row["symbol"]
        value = row.get("market_value_base") or 0
        cluster = cluster_for(row.get("option", {}).get("underlying", symbol) if row.get("option") else symbol, clusters)
        cluster_values[cluster] = cluster_values.get(cluster, 0) + abs(value)
        candles = histories.get(symbol, [])
        returns = daily_returns(candles)
        dated_returns = return_intervals(candles, symbol)
        paired = sorted(dated_returns.keys() & benchmark_returns.keys())
        metrics.append({"symbol": symbol, "cluster": cluster, "weight_pct": row.get("weight_pct"),
                        "beta_spy": beta([dated_returns[key] for key in paired], [benchmark_returns[key] for key in paired]),
                        "beta_spy_sample_count": len(paired),
                        "beta_spy_last_paired_date": paired[-1][1].isoformat() if paired else None,
                        "volatility_pct": volatility(returns), "max_drawdown_pct": max_drawdown(candles)})
        option = row.get("option")
        quantity = row.get("quantity") or 0
        if option:
            notional = abs(quantity) * option["strike"] * option["multiplier"]
            days = (date.fromisoformat(option["expiry"]) - today).days
            option_exposure.append({
                "symbol": symbol, "underlying": option["underlying"], "right": option["right"], "quantity": quantity,
                "multiplier": option["multiplier"], "strike": option["strike"], "expiry": option["expiry"], "days_to_expiry": days,
                "short": quantity < 0, "account_key": row.get("account_key"), "broker": row.get("broker"),
                "notional_base": to_base(notional, row.get("currency", account.get("base_currency", "USD")), account.get("rates", {"USD": 1})),
                "cost_value_base": row.get("cost_value_base"), "market_value_base": row.get("market_value_base"),
                "valuation_status": row.get("valuation_status", "quoted"),
                "expiry_warning": days <= config["risk"]["option_expiry_warning_days"],
            })
    concentration = sorted(({"cluster": name, "value": round(value, 2), "weight_pct": round(value / net_assets * 100, 2) if net_assets > 0 else None} for name, value in cluster_values.items()), key=lambda row: row["value"], reverse=True)
    gross_market_value = sum(abs(row.get("market_value_base") or 0) for row in positions)
    symbol_values: dict[str, float] = {}
    for row in positions:
        symbol_values[row["symbol"]] = symbol_values.get(row["symbol"], 0) + abs(row.get("market_value_base") or 0)
    equity_weights = [value / gross_market_value for value in symbol_values.values() if gross_market_value]
    hhi = round(sum(weight ** 2 for weight in equity_weights) * 10000, 1) if equity_weights else None
    stresses = []
    scenarios = list(config.get("stress_scenarios", []))
    scenarios += [{"name": f"当前持仓整体下跌 {int(abs(shock)*100)}%", "default_shock": shock} for shock in (-0.1, -0.2, -0.3)]
    underlyings = list(dict.fromkeys((row.get("option") or {}).get("underlying", row["symbol"]) for row in positions))
    scenarios += [{"name": f"{symbol} 单独下跌 20%", "default_shock": 0, "symbol_shocks": {symbol: -0.2}} for symbol in underlyings[:8]]
    for scenario in scenarios:
        loss = 0.0
        breakdown = []
        for row in positions:
            symbol = row.get("option", {}).get("underlying", row["symbol"]) if row.get("option") else row["symbol"]
            cluster = cluster_for(symbol, clusters)
            shock = scenario.get("symbol_shocks", {}).get(symbol, scenario.get("cluster_shocks", {}).get(cluster, scenario["default_shock"]))
            if row.get("option") or row.get("asset_type") == "unknown_derivative" or row.get("market_value_base") is None:
                breakdown.append({"symbol": row["symbol"], "account_key": row.get("account_key"), "cluster": cluster,
                                  "shock_pct": round(shock * 100, 1), "impact": None, "reason": "缺少期权重估数据，未纳入即时压力合计"})
                continue
            impact = (row.get("market_value_base") or 0) * shock
            loss += impact
            breakdown.append({"symbol": row["symbol"], "account_key": row.get("account_key"), "cluster": cluster, "shock_pct": round(shock * 100, 1), "impact": round(impact, 2)})
        partial = not accounts_complete or any(row["impact"] is None for row in breakdown)
        broker_impacts = []
        for broker in account.get("broker_accounts", []):
            items = [row for row in breakdown if row.get("account_key") == broker.get("account_key")]
            known = broker.get("status") != "unavailable" and broker.get("net_assets") is not None and all(row["impact"] is not None for row in items)
            if any(row.get("account_key") not in {b.get("account_key") for b in account.get("broker_accounts", [])} for row in positions):
                known = False
            impact = sum(row["impact"] for row in items) if known else None
            nav_after = broker["net_assets"] + impact if broker.get("net_assets") is not None and impact is not None else None
            margin = broker.get("maintenance_margin")
            source_state = next((row["status"] for row in trust["sources"] if row.get("account_key") == broker.get("account_key")), "unverified")
            broker_impacts.append({"broker": broker["broker"], "account_key": broker.get("account_key"), "source_status": broker.get("status"),
                                   "status": "partial" if not known else "complete" if source_state == "fresh" else "cached", "estimated_pnl": impact,
                                   "net_assets_after": nav_after, "maintenance_surplus_after": nav_after - margin if nav_after is not None and margin is not None else None})
        stresses.append({"name": scenario["name"], "status": "partial" if partial else "complete" if trust["fresh"] else trust["status"],
                         "source_trust": trust,
                         "estimated_pnl": None if partial else round(loss, 2), "known_equity_pnl": round(loss, 2),
                         "estimated_nav_change_pct": round(loss / net_assets * 100, 2) if net_assets > 0 and not partial else None,
                         "breakdown": breakdown, "broker_impacts": broker_impacts,
                         "assumption": "价格冲击假设，非预测；维持保证金固定为当前值，不代表真实强平阈值"})
    put_amounts = [row["notional_base"] for row in option_exposure if row["short"] and row["right"] == "put"]
    short_put_assignment = sum(put_amounts) if all(value is not None for value in put_amounts) and not any(row.get("asset_type") == "unknown_derivative" for row in positions) else None
    implicit_leverage = round((sum(abs(row.get("market_value_base") or 0) for row in positions) + (short_put_assignment or 0)) / net_assets, 3) if net_assets > 0 and exposure_complete and short_put_assignment is not None else None
    warnings = []
    if trust["status"] in ("cached", "partial"):
        warnings.append({"level": "high" if trust["status"] == "partial" else "medium",
                         "message": "账户来源不完整，风险合计不可确认" if trust["status"] == "partial" else "风险估算含缓存或过期账户数据，请恢复连接后复核"})
    if account.get("net_assets") is not None and net_assets <= 0:
        warnings.append({"level": "high", "message": "净资产非正，百分比与杠杆不适用；请立即核对账户资金"})
    if not exposure_complete:
        unquoted = [row["symbol"] for row in positions if row.get("valuation_status") == "unquoted_option"]
        other_missing = [row["symbol"] for row in positions if (row.get("market_value_base") is None or row.get("asset_type") == "unknown_derivative") and row.get("valuation_status") != "unquoted_option"]
        if unquoted and not other_missing and accounts_complete and account.get("net_assets") is not None:
            warnings.append({"level": "medium", "message": f"期权持仓缺少实时报价（{'、'.join(unquoted)}），总敞口与杠杆暂不合并估算"})
        else:
            warnings.append({"level": "high", "message": "部分持仓市值或合约类型未知，敞口与压力测试不完整"})
    for option in option_exposure:
        if option.get("expiry_warning"):
            warnings.append({
                "level": "high" if option["days_to_expiry"] <= 14 else "medium",
                "symbol": option["symbol"],
                "message": f"期权 {option['symbol']} 将于 {option['expiry']} 到期（剩余 {option['days_to_expiry']} 天）",
            })
    for symbol, value in symbol_values.items():
        weight = value / net_assets * 100 if net_assets else 0
        if weight >= config["risk"]["position_warning_pct"]:
            warnings.append({"level": "high", "symbol": symbol, "message": f"{symbol} 合计敞口占净资产 {weight:.1f}%"})
    for row in concentration:
        if not row["cluster"].endswith(" 单股") and (row.get("weight_pct") or 0) >= config["risk"]["cluster_warning_pct"]:
            warnings.append({"level": "high", "message": f"{row['cluster']} 风险簇 {row['weight_pct']:.1f}%"})
    cash_pct = round(account["cash"] / net_assets * 100, 2) if net_assets > 0 and account.get("cash") is not None else None
    if cash_pct is not None and cash_pct < config["risk"]["cash_floor_pct"]:
        warnings.append({"level": "medium", "message": f"现金比例 {cash_pct:.1f}% 低于下限"})
    broker_margin = account.get("broker_accounts", [])
    from normalize import current_margin_accounts
    current_margin = current_margin_accounts(broker_margin, config)
    margin_account = min(current_margin, key=lambda row: row["margin_buffer_pct"]) if current_margin else None
    margin_buffer_pct = margin_account["margin_buffer_pct"] if margin_account else None
    fresh_keys = {s["account_key"] for s in trust["sources"] if s["status"] == "fresh"}
    for broker in broker_margin:
        if broker.get("account_key") not in fresh_keys:
            continue  # Cached numbers are reference data, not current account alarms.
        label = broker["broker"] + (" " + broker["account_key"][-4:] if sum(b["broker"] == broker["broker"] for b in broker_margin) > 1 else "")
        if broker.get("buy_power") is not None and broker["buy_power"] < 0:
            warnings.append({"level": "high", "account_key": broker.get("account_key"), "message": f"{label} 购买力为负 {broker['buy_power']:,.2f}，其他券商资金不能抵用"})
        if (broker.get("margin_call") or 0) > 0:
            warnings.append({"level": "high", "message": f"{label} 券商追加保证金要求 {broker['margin_call']:,.2f}"})
        if (broker.get("initial_margin_gap") or 0) > 0:
            warnings.append({"level": "high", "account_key": broker.get("account_key"), "message": f"{label} 初始保证金缺口 {broker['initial_margin_gap']:,.2f}"})
        if broker.get("margin_buffer_pct") is not None and broker["margin_buffer_pct"] < config["risk"]["margin_buffer_warning_pct"]:
            warnings.append({"level": "high", "account_key": broker.get("account_key"), "message": f"{label} 维持保证金缓冲 {broker['margin_buffer_pct']:.1f}%"})
        if broker.get("maintenance_margin") is None:
            warnings.append({"level": "medium", "message": f"{label} 维持保证金未获取到，不能判断资金安全"})
    # Allocate covered shares once and only inside the same account.
    shares = {(key, symbol): sum(max(row.get("quantity") or 0, 0) for row in positions if not row.get("option") and row.get("account_key") == key and row["symbol"] == symbol)
              for key, symbol in {(row.get("account_key"), row["symbol"]) for row in positions if not row.get("option")}}
    cash_available = {row.get("account_key"): max(row.get("cash") or 0, 0) for row in broker_margin}
    for option in sorted(option_exposure, key=lambda row: row["expiry"]):
        if not option["short"]:
            option["coverage"] = "买方：最大权利金损失需按成本复核"
            continue
        key = option["account_key"]
        if key not in {b.get("account_key") for b in broker_margin}:
            option["coverage"] = "账户归属未核验，不能认定覆盖"
            warnings.append({"level": "high", "message": f"{option['symbol']}：账户归属未核验"})
            continue
        if option["right"] == "call":
            share_key = (key, option["underlying"])
            required = abs(option["quantity"]) * option["multiplier"]
            covered = min(required, shares.get(share_key, 0))
            shares[share_key] = shares.get(share_key, 0) - covered
            option["covered_units"], option["uncovered_units"] = covered, required - covered
            option["coverage"] = "同账户正股足额覆盖" if covered == required else f"未覆盖正股义务 {required-covered:g} 股"
        else:
            required = option["notional_base"]
            covered = min(required, cash_available.get(key, 0)) if required is not None else 0
            cash_available[key] = cash_available.get(key, 0) - covered
            option["coverage"] = "同账户现金足额担保" if required is not None and covered == required else "同账户现金不足或名义额未知"
        if "足额" not in option["coverage"]:
            warnings.append({"level": "high", "message": f"{option['symbol']}：{option['coverage']}"})
    factors = []
    factor_values: dict[str, float] = {}
    for row in positions:
        labels = [cluster_for((row.get("option") or {}).get("underlying", row["symbol"]), clusters)]
        if row.get("price") is not None and 0 < row["price"] < 1 and not row.get("option"):
            labels.append("低价股（参考价低于 1）")
        metric = next((m for m in metrics if m["symbol"] == row["symbol"]), {})
        if (metric.get("volatility_pct") or 0) >= 100:
            labels.append("高历史波动（年化超过 100%）")
        for label in labels:
            factor_values[label] = factor_values.get(label, 0) + abs(row.get("market_value_base") or 0)
    for label, value in factor_values.items():
        factors.append({"name": label, "weight_pct": round(value / net_assets * 100, 2) if net_assets > 0 else None})
    return {"cash_pct": cash_pct, "gross_exposure": round(gross_market_value, 2) if exposure_complete else None,
            "known_gross_exposure": round(gross_market_value, 2), "hhi": hhi if exposure_complete else None,
            "implicit_leverage": implicit_leverage, "margin_buffer_pct": margin_buffer_pct,
            "margin_buffer_basis": "最紧独立账户（仅有效未过期数据）", "broker_margin": broker_margin,
            "margin_buffer_account": {k: margin_account.get(k) for k in ("broker", "account_key", "data_as_of")} if margin_account else None,
            "source_trust": trust,
            "margin_amounts_complete": accounts_complete and bool(broker_margin) and all(row.get("margin_buffer_pct") is not None for row in broker_margin),
            "margin_data_complete": trust["fresh"] and bool(broker_margin) and all(row.get("margin_buffer_pct") is not None for row in broker_margin),
            "position_metrics": metrics, "clusters": concentration, "risk_factors": factors,
            "options": sorted(option_exposure, key=lambda row: row["days_to_expiry"]),
            "short_put_assignment_notional": round(short_put_assignment, 2) if short_put_assignment is not None else None, "stress_tests": stresses, "warnings": warnings}
