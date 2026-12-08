from __future__ import annotations

import re
from datetime import date
from typing import Any

from core import broker_enabled, decimal, iso_datetime, now_utc, parse_timestamp, round_or_none
from symbols import canonical_symbol

# Longbridge uses variable-width strike encodings; Futu is normalized here too.
OPTION_RE = re.compile(r"^(?P<underlying>[A-Z0-9]+)(?P<expiry>\d{6})(?P<right>[CP])(?P<strike>\d{1,8})\.(?P<market>US)$")


def exchange_map(raw: Any, base_currency: str) -> dict[str, float]:
    rates = {base_currency: 1.0}
    rows = raw.get("exchanges", []) if isinstance(raw, dict) else raw or []
    for row in rows:
        base, other = str(row.get("base_currency", "")), str(row.get("other_currency", ""))
        rate = decimal(row.get("average_rate"))
        if rate is not None and rate > 0:
            if base == base_currency:
                rates[other] = rate
            elif other == base_currency:
                rates[base] = 1 / rate
    return rates


def to_base(amount: Any, currency: str, rates: dict[str, float]) -> float | None:
    value, rate = decimal(amount), rates.get(currency)
    return round(value * rate, 6) if value is not None and rate is not None else None


def complete_sum(values: list[Any]) -> float | None:
    parsed = [decimal(value) for value in values]
    return round(sum(parsed), 6) if all(value is not None for value in parsed) else None


def _age_seconds(iso_value: Any) -> float | None:
    stamp = iso_datetime(iso_value)
    return (now_utc() - stamp).total_seconds() if stamp is not None else None


def _asset_type(symbol: str, option: dict[str, Any] | None) -> str:
    return "option" if option else "unknown_derivative" if re.search(r"\d{6}[CP]\d+\.", symbol) else "equity"


def account_source_trust(account: dict[str, Any], max_age_seconds: int = 5400) -> dict[str, Any]:
    """Keep amount completeness distinct from the freshness of its sources."""
    brokers = account.get("broker_accounts") or []
    keys = {row.get("account_key") for row in brokers if row.get("account_key")}
    unassigned = [row.get("symbol") for row in account.get("positions", []) if brokers and row.get("account_key") not in keys]
    sources = []
    for broker in brokers:
        age = _age_seconds(broker.get("data_as_of"))
        status = broker.get("status", "unknown")
        if status == "ok":
            status = "fresh" if age is not None and 0 <= age <= max_age_seconds else "stale"
        elif status in ("fallback", "cached"):
            status = "cached"
        sources.append({"broker": broker.get("broker"), "account_key": broker.get("account_key"),
                        "status": status, "data_as_of": broker.get("data_as_of"), "age_seconds": age})
    amounts_complete = bool(brokers) and not unassigned and all(
        row.get("status") != "unavailable" and all(row.get(f) is not None for f in ("net_assets", "cash", "market_value"))
        for row in brokers
    )
    status = "partial" if brokers and not amounts_complete else "fresh" if sources and all(r["status"] == "fresh" for r in sources) else "cached" if sources else "unverified"
    return {
        "status": status, "amounts_complete": amounts_complete, "fresh": status == "fresh",
        "sources": sources, "unassigned_positions": unassigned,
        "note": "缓存金额仅供参考；数据齐全不代表本轮成功同步" if status != "fresh" else "全部账户本轮来源有效；查询时间仍不等于行情时间",
    }


def current_margin_accounts(brokers, config=None):
    """Only live, timestamp-verified accounts may define a CURRENT margin alert."""
    fresh = {s["account_key"] for s in account_source_trust({"broker_accounts": brokers})["sources"] if s["status"] == "fresh"}
    return [
        b for b in brokers
        if b.get("account_key") in fresh and decimal(b.get("margin_buffer_pct")) is not None
        and not ((b.get("broker") == "富途" or str(b.get("account_key", "")).startswith("futu-")) and not broker_enabled(config or {}, "futu"))
    ]


def parse_option_symbol(symbol: str) -> dict[str, Any] | None:
    match = OPTION_RE.fullmatch(symbol)
    if not match:
        return None
    raw = match.groupdict()
    expiry = f"20{raw['expiry'][:2]}-{raw['expiry'][2:4]}-{raw['expiry'][4:6]}"
    try:
        date.fromisoformat(expiry)
    except ValueError:
        return None
    return {
        "underlying": f"{raw['underlying']}.{raw['market']}", "expiry": expiry,
        "right": "call" if raw["right"] == "C" else "put",
        "strike": int(raw["strike"]) / 1000, "multiplier": 100,
        "multiplier_source": "标准美股合约假设；调整合约须核验",
    }


def module_time(raw: dict[str, Any], module: str) -> str | None:
    times = raw.get("module_success_at", {})
    if module in times:
        return times[module]
    fallback = next((row for row in raw.get("fallbacks", []) if row.get("module") == module), None)
    return fallback.get("captured_at") if fallback else raw.get("captured_at")


def normalize_account(raw: dict[str, Any], base_currency: str) -> dict[str, Any]:
    portfolio = raw.get("portfolio") or {}
    overview = portfolio.get("overview") or {}
    rates = exchange_map(raw.get("exchange_rates"), base_currency)
    overview_currency = str(overview.get("currency") or base_currency)
    assets = (raw.get("assets") or [{}])[0]
    asset_currency = str(assets.get("currency") or overview_currency)
    holdings = portfolio.get("holdings") if isinstance(portfolio.get("holdings"), list) else (raw.get("positions") or [])
    lb_time = module_time(raw, "portfolio")
    positions: list[dict[str, Any]] = []

    for row in holdings:
        currency = str(row.get("currency") or overview_currency)
        symbol = canonical_symbol(row.get("symbol"))
        option = parse_option_symbol(symbol)
        quantity, cost = decimal(row.get("quantity")), decimal(row.get("cost_price"))
        raw_price, prev_close, raw_value = decimal(row.get("market_price")), decimal(row.get("prev_close")), decimal(row.get("market_value"))
        raw_value_base = decimal(row.get("market_value_usd")) if base_currency == "USD" else None
        multiplier = option["multiplier"] if option else 1
        cost_value = cost * quantity * multiplier if cost is not None and quantity is not None else None
        price, value = raw_price, raw_value
        value_base = raw_value_base if raw_value_base is not None else to_base(value, currency, rates)
        valuation_status, price_basis = "quoted", "券商持仓参考价；计价时段未提供"
        if option and multiplier > 1:
            per_share = quantity * raw_price if quantity and raw_price is not None and raw_price > 0 else None
            missing_mult = bool(
                raw_value is not None and per_share is not None
                and abs(abs(raw_value) - abs(per_share)) <= max(0.05, abs(per_share) * 0.01)
                and abs(abs(raw_value) - abs(per_share * multiplier)) > max(1.0, abs(per_share))
            )
            unquoted = raw_price is None or raw_price <= 0 or (prev_close is None and cost is not None and abs(raw_price - cost) <= 1e-6 and (raw_value is None or missing_mult))
            if unquoted:
                valuation_status, price, value, value_base = "unquoted_option", None, None, None
                price_basis = "券商持仓接口无期权实时报价（原始字段回退为成本价且未乘合约乘数），暂不计持仓市值与浮亏"
            elif missing_mult:
                valuation_status = "multiplier_adjusted"
                value = round(raw_value * multiplier, 6)
                value_base = round(raw_value_base * multiplier, 6) if raw_value_base is not None else to_base(value, currency, rates)
                price_basis = f"券商期权参考价 × 合约乘数 {multiplier:g}（CLI 原始市值未乘乘数）"
        pnl = value - cost_value if value is not None and cost_value is not None else None
        pos_row = {
            "symbol": symbol, "source_symbol": row.get("symbol"), "name": row.get("name"),
            "asset_type": _asset_type(symbol, option), "option": option, "broker": "长桥", "account_key": "longbridge",
            "quantity": quantity, "position_side": "SHORT" if quantity is not None and quantity < 0 else "LONG",
            "available_quantity": decimal(row.get("available_quantity", row.get("available"))),
            "price": price, "cost_price": cost, "cost_basis": "长桥持仓成本",
            "cost_value": cost_value, "cost_value_base": to_base(cost_value, currency, rates),
            "position_pnl": pnl, "position_pnl_base": to_base(pnl, currency, rates),
            "unrealized_pnl": None, "unrealized_pnl_base": None, "unrealized_pnl_average_base": None, "realized_pnl_base": None,
            "pnl_pct": round(pnl / abs(cost_value) * 100, 4) if pnl is not None and cost_value else None,
            "market_value": value, "market_value_base": value_base, "currency": currency,
            "valuation_status": valuation_status, "data_as_of": lb_time, "quote_at": row.get("timestamp"),
            "price_basis": price_basis, "source": "Longbridge portfolio",
        }
        if valuation_status != "quoted":
            pos_row.update(raw_market_value=raw_value, raw_price=raw_price)
        positions.append(pos_row)

    last_attempt = raw.get("attempted_at") or raw.get("captured_at")
    lb_fallbacks = [r for r in raw.get("fallbacks", []) if r.get("module") in ("portfolio", "assets", "exchange_rates")]
    broker_accounts = [{
        "broker": "长桥", "account_key": "longbridge",
        "status": "fallback" if lb_fallbacks else "ok" if overview else "unavailable",
        "currency": base_currency, "original_currency": overview_currency,
        "net_assets": to_base(overview.get("total_asset"), overview_currency, rates),
        "cash": to_base(overview.get("total_cash"), overview_currency, rates),
        "market_value": to_base(overview.get("market_cap"), overview_currency, rates),
        "buy_power": to_base(assets.get("buy_power"), asset_currency, rates),
        "initial_margin": to_base(assets.get("init_margin"), asset_currency, rates),
        "maintenance_margin": to_base(assets.get("maintenance_margin"), asset_currency, rates),
        "today_pnl": to_base(overview.get("total_today_pl"), overview_currency, rates),
        "reported_total_pnl": to_base(overview.get("total_pl"), overview_currency, rates),
        "unrealized_pnl_average": None, "realized_pnl": None,
        "risk_level": assets.get("risk_level") or overview.get("risk_level"),
        "margin_call": to_base(overview.get("margin_call"), overview_currency, rates),
        "data_as_of": min([t for t in (lb_time, module_time(raw, "assets")) if t], default=None),
        "last_attempt_at": last_attempt,
    }]

    futu = raw.get("futu") or {}
    for i, s in enumerate(futu.get("accounts") or []):
        ccy = str(s.get("currency") or base_currency)
        broker_accounts.append({
            "broker": "富途", "account_key": s.get("account_key") or f"futu-{i}",
            "status": futu.get("status", "ok"), "currency": base_currency, "original_currency": ccy,
            "net_assets": to_base(s.get("total_assets"), ccy, rates), "cash": to_base(s.get("cash"), ccy, rates),
            "market_value": to_base(s.get("market_val"), ccy, rates), "buy_power": to_base(s.get("buy_power"), ccy, rates),
            "initial_margin": to_base(s.get("initial_margin"), ccy, rates), "maintenance_margin": to_base(s.get("maintenance_margin"), ccy, rates),
            "reported_total_pnl": None, "unrealized_pnl_average": to_base(s.get("unrealized_pl"), ccy, rates),
            "realized_pnl": to_base(s.get("realized_pl"), ccy, rates), "risk_level": s.get("risk_level"),
            "margin_call": None, "margin_call_requirement": to_base(s.get("margin_call_requirement"), ccy, rates),
            "data_as_of": futu.get("captured_at"), "last_attempt_at": last_attempt,
        })
    if futu.get("status") == "unavailable" and not futu.get("accounts"):
        broker_accounts.append({"broker": "富途", "account_key": "futu-unavailable", "status": "unavailable", "currency": base_currency, "data_as_of": None})

    for row in futu.get("positions") or []:
        ccy, symbol = str(row.get("currency") or base_currency), canonical_symbol(row.get("symbol"))
        option = parse_option_symbol(symbol)
        orig_qty = decimal(row.get("quantity"))
        side = str(row.get("position_side", "")).upper().rsplit(".", 1)[-1]
        short = side == "SHORT" if side in ("LONG", "SHORT") else orig_qty is not None and orig_qty < 0
        qty = (-abs(orig_qty) if short else abs(orig_qty)) if orig_qty is not None else None
        value = decimal(row.get("market_value"))
        if short and value is not None:
            value = -abs(value)
        pnl = None if row.get("pl_val_valid") is False else decimal(row.get("position_pnl", row.get("unrealized_pnl")))
        cost = decimal(row.get("cost_price")) if row.get("cost_price_valid") is not False else None
        cost_value = value - pnl if value is not None and pnl is not None else None
        key = row.get("account_key") or ("futu-0" if len(futu.get("accounts", [])) == 1 else "futu-unknown")
        upl_base = to_base(row.get("unrealized_pl"), ccy, rates)
        positions.append({
            "symbol": symbol, "source_symbol": row.get("symbol"), "name": row.get("name"), "broker": "富途", "account_key": key,
            "asset_type": _asset_type(symbol, option), "option": option, "quantity": qty,
            "position_side": "SHORT" if short else "LONG", "original_quantity": orig_qty,
            "direction_conflict": orig_qty is not None and side == "LONG" and orig_qty < 0,
            "original_market_value": row.get("market_value"), "available_quantity": decimal(row.get("available_quantity")),
            "price": decimal(row.get("market_price")), "cost_price": cost, "cost_basis": "富途摊薄成本",
            "average_cost": decimal(row.get("average_cost")), "diluted_cost": decimal(row.get("diluted_cost")),
            "cost_value": cost_value, "cost_value_base": to_base(cost_value, ccy, rates),
            "position_pnl": pnl, "position_pnl_base": to_base(pnl, ccy, rates),
            "unrealized_pnl": decimal(row.get("unrealized_pl")), "unrealized_pnl_base": upl_base,
            "unrealized_pnl_average_base": upl_base, "realized_pnl_base": to_base(row.get("realized_pl"), ccy, rates),
            "pnl_pct": decimal(row.get("pnl_pct")) if row.get("pl_ratio_valid") is not False else None,
            "today_pnl_base": to_base(row.get("today_pnl"), ccy, rates),
            "market_value": value, "market_value_base": to_base(value, ccy, rates), "currency": ccy,
            "data_as_of": futu.get("captured_at"), "quote_at": None,
            "price_basis": "Futu nominal_price；计价时段未提供", "source": "Futu OpenAPI",
        })

    known_keys = {row["account_key"] for row in broker_accounts}
    unassigned = [row for row in positions if row["account_key"] not in known_keys]
    for broker in broker_accounts:
        rows = [r for r in positions if r["account_key"] == broker["account_key"]]
        avail = broker["status"] != "unavailable" and not any(r["broker"] == broker["broker"] for r in unassigned)
        known_pnls = [r["position_pnl_base"] for r in rows if r.get("position_pnl_base") is not None]
        broker["position_pnl"] = complete_sum([r["position_pnl_base"] for r in rows]) if avail else None
        broker["known_position_pnl"] = round(sum(known_pnls), 6) if avail and known_pnls else (0.0 if avail and not rows else None)
        broker["unquoted_positions"] = [r["symbol"] for r in rows if r.get("valuation_status") == "unquoted_option"]
        if broker["broker"] == "富途":
            broker["today_pnl"] = complete_sum([r["today_pnl_base"] for r in rows]) if avail else None
        nav, init_m, maint_m = broker.get("net_assets"), broker.get("initial_margin"), broker.get("maintenance_margin")
        broker["initial_margin_gap"] = round(max(init_m - nav, 0), 6) if nav is not None and init_m is not None else None
        broker["maintenance_surplus"] = round(nav - maint_m, 6) if nav is not None and maint_m is not None else None
        broker["margin_buffer_pct"] = round((nav - maint_m) / nav * 100, 2) if nav and nav > 0 and maint_m is not None else None

    total = lambda field: complete_sum([r.get(field) for r in broker_accounts])
    net_assets = total("net_assets")
    for row in positions:
        row["weight_pct"] = round(row["market_value_base"] / net_assets * 100, 4) if row["market_value_base"] is not None and net_assets and net_assets > 0 else None
    times = [r.get("data_as_of") for r in broker_accounts]
    known_pnl_vals = [r["position_pnl_base"] for r in positions if r.get("position_pnl_base") is not None]
    result = {
        "base_currency": base_currency, "rates": rates, "broker_accounts": broker_accounts,
        "net_assets": net_assets, "cash": total("cash"), "market_value": total("market_value"),
        "buy_power": None, "buy_power_note": "购买力与保证金仅按独立账户使用，不跨券商相抵",
        "initial_margin": total("initial_margin"), "maintenance_margin": total("maintenance_margin"),
        "remaining_finance_amount": to_base(assets.get("remaining_finance_amount"), asset_currency, rates),
        "margin_call": to_base(overview.get("margin_call"), overview_currency, rates),
        "leverage_ratio": decimal(overview.get("leverage_ratio")), "risk_level": broker_accounts[0].get("risk_level"),
        "accounting_version": 4, "today_pnl_scope": "mixed_partial" if futu.get("accounts") else "longbridge_account",
        "today_pnl": total("today_pnl"), "total_pnl": total("position_pnl"), "position_pnl": total("position_pnl"),
        "known_position_pnl": round(sum(known_pnl_vals), 6) if known_pnl_vals else (0.0 if not positions else None),
        "unquoted_positions": [r["symbol"] for r in positions if r.get("valuation_status") == "unquoted_option"],
        "pnl_basis": "各券商持仓成本口径合计，不等同统一平均成本未实现盈亏",
        "unrealized_pnl_average": total("unrealized_pnl_average"), "realized_pnl": total("realized_pnl"),
        "positions": positions,
        "orders": [{"order_id": r.get("order_id"), "symbol": canonical_symbol(r.get("symbol")), "source_symbol": r.get("symbol"), "side": r.get("side"),
                    "quantity": decimal(r.get("quantity")), "executed_quantity": decimal(r.get("executed_quantity")),
                    "price": decimal(r.get("price")), "executed_price": decimal(r.get("executed_price")),
                    "status": r.get("status"), "created_at": parse_timestamp(r.get("created_at"))} for r in raw.get("orders", [])],
        "executions": [{"trade_id": r.get("trade_id"), "order_id": r.get("order_id"), "symbol": canonical_symbol(r.get("symbol")), "source_symbol": r.get("symbol"),
                        "side": r.get("side"), "quantity": decimal(r.get("quantity")), "price": decimal(r.get("price")),
                        "time": parse_timestamp(r.get("time"))} for r in raw.get("executions", [])],
        "data_as_of": min(times) if times and all(times) else None,
    }
    result["source_trust"] = account_source_trust(result)
    return result


def _reconcile_market_value(rows: list[dict[str, Any]], stated: float | None, *, unavailable: bool = False) -> dict[str, Any]:
    unquoted = [r["symbol"] for r in rows if r.get("valuation_status") == "unquoted_option"]
    adjusted = [r["symbol"] for r in rows if r.get("valuation_status") == "multiplier_adjusted"]
    calc = None if unavailable else complete_sum([r.get("market_value_base") for r in rows])
    quoted = None if unavailable else complete_sum([r.get("market_value_base") for r in rows if r.get("valuation_status") != "unquoted_option"])
    diff = abs(calc - stated) if stated is not None and calc is not None else None
    implied = round(stated - quoted, 2) if unquoted and stated is not None and quoted is not None else None
    return {
        "unquoted": unquoted, "adjusted": adjusted, "calculated": calc, "quoted": quoted,
        "diff": diff, "implied": implied, "tolerance": max(1.0, abs(stated or 0) * 0.005),
    }


def data_quality(account: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    all_positions = account.get("positions", [])
    stated_market = account.get("market_value")
    mv = _reconcile_market_value(all_positions, stated_market)
    market_check: dict[str, Any] = {
        "name": "持仓市值对账", "status": "pass" if mv["diff"] is not None and mv["diff"] <= 0.02 else "warn",
        "actual": round_or_none(mv["calculated"]), "expected": stated_market,
        "difference": round_or_none(mv["diff"]) if mv["diff"] is not None else (abs(mv["implied"]) if mv["implied"] is not None else None),
        "tolerance": 0.02, "materiality_threshold": round(mv["tolerance"], 2),
        "formula": "Σ持仓市值 vs 账户市值；超过舍入差异须解释，百分比容差不代表一致",
    }
    if mv["unquoted"]:
        market_check.update(
            quoted_actual=round_or_none(mv["quoted"]), unquoted_options=mv["unquoted"], implied_unquoted_market_value=mv["implied"],
            detail=f"含 {len(mv['unquoted'])} 个无实时报价期权（{'、'.join(mv['unquoted'])}），已排除在持仓市值合计外；账户总市值残差 {mv['implied']} 为券商端隐含期权估值（非逐笔行情价）",
        )
    elif mv["adjusted"] and mv["diff"] is not None and mv["diff"] > 0.02:
        market_check.update(
            multiplier_adjusted_options=mv["adjusted"],
            detail=f"已对 {'、'.join(mv['adjusted'])} 补乘合约乘数 100；与券商概览残差可能源于最新成交价与盯市价口径差异",
        )
    checks.append(market_check)

    nav_expected = complete_sum([account.get("cash"), stated_market])
    nav_diff = abs(nav_expected - account["net_assets"]) if account.get("net_assets") is not None and nav_expected is not None else None
    checks.append({
        "name": "净资产粗对账", "status": "pass" if nav_diff is not None and nav_diff <= 0.02 else "warn",
        "actual": account.get("net_assets"), "expected": round_or_none(nav_expected), "difference": round_or_none(nav_diff),
        "tolerance": 0.02, "materiality_threshold": round(max(1.0, abs(account.get("net_assets") or 0) * 0.01), 2),
        "formula": "现金 + 证券市值（其他资产/负债须由券商明细解释）",
    })

    rates, base_ccy = account.get("rates") or {}, account.get("base_currency")
    missing_rates = sorted({
        r["currency"] for r in all_positions
        if (r.get("market_value") is not None and r.get("market_value_base") is None)
        or (r.get("currency") and r.get("currency") != base_ccy and r.get("currency") not in rates)
    })
    checks.append({"name": "汇率覆盖", "status": "pass" if not missing_rates else "fail", "missing": missing_rates, "formula": "所有持仓币种可换算至基准币种"})

    broker_reconciliation = []
    for broker in account.get("broker_accounts", []):
        stated = broker.get("market_value")
        rows = [r for r in all_positions if r.get("account_key") == broker.get("account_key")]
        rec = _reconcile_market_value(rows, stated, unavailable=broker.get("status") == "unavailable")
        if rec["unquoted"] and broker.get("status") != "unavailable":
            state_label = "unquoted_option_gap"
            explanation = (f"含 {len(rec['unquoted'])} 个无实时报价期权（{'、'.join(rec['unquoted'])}），未按成本价或漏乘乘数伪造市值；"
                           f"已报价持仓合计与券商概览总市值差额 {rec['implied']} {base_ccy or ''} 为券商端隐含期权估值（反推残差，非逐笔实时行情）")
            row_diff, signed_diff = (abs(rec["implied"]) if rec["implied"] is not None else None), rec["implied"]
        elif rec["diff"] is None:
            state_label, explanation, row_diff, signed_diff = "missing", "未获取到足够明细解释差异；可能涉及计价时点、汇率或其他资产/负债，原因尚未核验", None, None
        elif rec["diff"] <= 0.02:
            state_label, explanation, row_diff, signed_diff = "matched", "舍入范围内一致", round(rec["diff"], 2), round(stated - rec["calculated"], 6)
        else:
            state_label = "unexplained_material" if rec["diff"] > rec["tolerance"] else "unexplained_difference"
            explanation = (f"已对期权 {'、'.join(rec['adjusted'])} 补乘合约乘数 100；残差可能涉及期权最新价与券商盯市价口径差异，原因待核验"
                           if rec["adjusted"] else "未获取到足够明细解释差异；可能涉及计价时点、汇率或其他资产/负债，原因尚未核验")
            row_diff, signed_diff = round(rec["diff"], 2), round(stated - rec["calculated"], 6)
        bridge: dict[str, Any] = {
            "cash": broker.get("cash"), "reported_market_value": stated, "position_market_value": rec["calculated"],
            "reported_net_assets": broker.get("net_assets"), "positions_plus_cash": complete_sum([rec["calculated"], broker.get("cash")]),
        }
        if rec["unquoted"]:
            bridge.update(quoted_position_market_value=round_or_none(rec["quoted"]), unquoted_options=rec["unquoted"], implied_unquoted_market_value=rec["implied"])
        broker_reconciliation.append({
            "broker": broker.get("broker"), "account_key": broker.get("account_key"),
            "calculated": round_or_none(rec["calculated"]), "quoted_calculated": round_or_none(rec["quoted"]),
            "stated": stated, "difference": row_diff, "signed_difference": signed_diff,
            "unquoted_options": rec["unquoted"], "implied_unquoted_market_value": rec["implied"],
            "tolerance": 0.02, "materiality_threshold": round(rec["tolerance"], 2),
            "status": "pass" if rec["diff"] is not None and rec["diff"] <= 0.02 else "warn",
            "reconciliation_state": state_label, "explanation": explanation, "bridge": bridge,
        })
    checks.append({
        "name": "分券商持仓对账",
        "status": "pass" if broker_reconciliation and all(r["status"] == "pass" for r in broker_reconciliation) else "warn",
        "actual": broker_reconciliation, "formula": "分别核对长桥、富途持仓市值，避免合并后相互抵消误差",
    })

    broker_sources = [{"broker": r.get("broker"), "status": r.get("status"), "data_as_of": r.get("data_as_of"), "age_seconds": _age_seconds(r.get("data_as_of"))}
                      for r in account.get("broker_accounts", [])]
    checks.append({
        "name": "券商账户时效",
        "status": "pass" if broker_sources and all(r["status"] == "ok" and r["age_seconds"] is not None and 0 <= r["age_seconds"] <= 5400 for r in broker_sources) else "warn",
        "actual": broker_sources, "formula": "检查账户查询是否成功；查询时间不等于行情时间，缓存保留原始成功时间",
    })

    pnl_sum, stated_pnl = complete_sum([r.get("position_pnl_base") for r in all_positions]), account.get("position_pnl")
    pnl_diff = abs(pnl_sum - stated_pnl) if pnl_sum is not None and stated_pnl is not None else None
    pnl_check: dict[str, Any] = {
        "name": "持仓盈亏对账", "status": "pass" if pnl_diff is not None and pnl_diff <= 0.02 else "warn",
        "actual": pnl_sum, "expected": stated_pnl, "difference": pnl_diff, "tolerance": 0.02,
        "formula": "各持仓盈亏合计 = 各账户持仓盈亏合计；不同成本口径明确标注，不与已实现盈亏混算",
    }
    if mv["unquoted"] and pnl_sum is None:
        pnl_check.update(known_actual=account.get("known_position_pnl"), unquoted_options=mv["unquoted"],
                         detail=f"含 {len(mv['unquoted'])} 个无实时报价期权（{'、'.join(mv['unquoted'])}），总持仓盈亏暂不合计；已报价持仓盈亏为 {account.get('known_position_pnl')}")
    checks.append(pnl_check)

    uncertain = [r["symbol"] for r in all_positions if r.get("asset_type") == "unknown_derivative" or r.get("direction_conflict")]
    checks.append({"name": "期权合约识别", "status": "warn" if uncertain else "pass", "actual": uncertain, "formula": "仅自动解析标准美股格式；未知合约或方向冲突需要在券商核验"})
    error_count = len(raw.get("errors", []))
    checks.append({"name": "数据接口完整性", "status": "pass" if error_count == 0 else "warn", "error_count": error_count})
    statuses = [r["status"] for r in checks]
    return {"status": "fail" if "fail" in statuses else "warn" if "warn" in statuses else "pass", "checks": checks}
