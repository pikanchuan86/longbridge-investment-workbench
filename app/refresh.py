from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import fcntl
import json
import logging
import math
import os
import re
from logging.handlers import RotatingFileHandler
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from core import DATA_DIR, decimal, load_config, now_utc, parse_timestamp, percentile, read_json_maybe_gz, write_json_atomic, write_json_gz_atomic, write_text_atomic
from longbridge_client import LongbridgeClient, LongbridgeError
from futu_client import FutuError, fetch_futu_account
from market import backtest_score, business_days_since, deviation_series, fetch_fred, fetch_treasury_10y, market_model
from normalize import data_quality, normalize_account, module_time
from freshness import sync_summary
from alerts import process_alerts
from opportunities import average_daily_turnover, anomaly_symbol, capital_large_buy_share, forward_returns, large_trade_analysis, opportunity_score
from opportunities import signal_timestamp, latest_trade_entry
from signal_store import defer_signal_evaluations, record_signal_batch, pending_signal_rows, update_signal_evaluation, signal_performance, market_timezone
from zoneinfo import ZoneInfo
from risk import portfolio_risk
from publishing import publish_snapshot, empty_snapshot
from quick_refresh import merge_account_payload
from storage import (
    decision_review, finish_run, iv_series_map, nav_history, prune_cache, prune_jobs, prune_snapshots,
    record_iv, record_nav, start_run,
)


LOGGER = logging.getLogger("workbench")


def rate_lineage(module: str, source: str, path: Path) -> dict[str, Any]:
    try:
        cached = json.loads(path.read_text())
    except (OSError, ValueError):
        cached = {}
    return {"module": module, "source": source, "captured_at": cached.get("fetched_at"),
            "attempted_at": cached.get("attempted_at") or now_utc().isoformat(),
            "status": "fallback" if cached.get("error") else "cached" if cached.get("fetched_at") else "missing",
            "data_at": (cached.get("rows") or [{}])[-1].get("date")}


def configure_logging() -> None:
    if LOGGER.handlers:
        return
    (DATA_DIR / "logs").mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(DATA_DIR / "logs" / "refresh.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOGGER.addHandler(handler)
    LOGGER.setLevel(logging.INFO)


def safe_call(errors: list[dict[str, str]], lineage: list[dict[str, Any]], name: str, fn: Callable[[], Any], default: Any) -> Any:
    started = now_utc()
    # 名称带 "_" 前缀的调用只做保护，不记血缘：内部的 cached_call/safe_call 已经记录过同一模块
    silent = name.startswith("_")
    try:
        value = fn()
        if not silent:
            lineage.append({"module": name, "source": "Longbridge CLI/OpenAPI", "captured_at": now_utc().isoformat(), "status": "ok", "elapsed_ms": round((now_utc() - started).total_seconds() * 1000)})
        return value
    except (LongbridgeError, OSError, ValueError) as exc:
        error = {"module": name.lstrip("_"), "error": str(exc)}
        if isinstance(exc, LongbridgeError):
            error.update(error_code=exc.code, error_kind=exc.kind)
        elif isinstance(exc, OSError):
            error["error_kind"] = "timeout" if isinstance(exc, TimeoutError) else "network_error"
        else:
            error["error_kind"] = "request_error"
        errors.append(error)
        if not silent:
            lineage.append({"module": name, "source": "Longbridge CLI/OpenAPI", "captured_at": now_utc().isoformat(), "status": "error", "error": str(exc)})
        LOGGER.warning("%s failed: %s", name, exc)
        return default


def parallel_safe_calls(errors: list[dict[str, str]], lineage: list[dict[str, Any]], jobs: dict[str, tuple[str, Callable[[], Any], Any]], max_workers: int = 4) -> dict[str, Any]:
    output: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=min(max_workers, max(1, len(jobs)))) as pool:
        futures = {pool.submit(safe_call, errors, lineage, name, fn, default): key for key, (name, fn, default) in jobs.items()}
        for future in as_completed(futures):
            output[futures[future]] = future.result()
    return output


def cached_call(errors: list[dict[str, str]], lineage: list[dict[str, Any]], name: str, ttl_seconds: int, fn: Callable[[], Any], default: Any, *, cache_not_found_seconds: int = 0) -> Any:
    cache_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", name)
    path = DATA_DIR / "cache" / f"lb-{cache_name}.json"
    if path.exists():
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
            fetched_at = cached.get("fetched_at")
            item_ttl = int(cached.get("ttl_seconds") or ttl_seconds)
            if fetched_at and (now_utc() - datetime.fromisoformat(fetched_at.replace("Z", "+00:00"))).total_seconds() < item_ttl:
                lineage.append({"module": name, "source": "local TTL cache", "captured_at": fetched_at, "attempted_at": now_utc().isoformat(), "status": cached.get("status", "cached"), "elapsed_ms": 0})
                return cached.get("data", default)
        except (OSError, ValueError, TypeError):
            pass
    before = len(errors)
    value = safe_call(errors, lineage, name, fn, default)
    if len(errors) == before:
        write_json_atomic(path, {"fetched_at": now_utc().isoformat(), "data": value})
    elif cache_not_found_seconds > 0 and any(row.get("error_kind") == "not_found" for row in errors[before:]):
        write_json_atomic(path, {"fetched_at": now_utc().isoformat(), "data": default, "status": "not_found_cached", "ttl_seconds": cache_not_found_seconds})
    return value


def next_month_utc_reset(current: datetime | None = None) -> datetime:
    now = current or now_utc()
    year, month = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
    return datetime(year, month, 1, 0, 5, tzinfo=timezone.utc)


def kline_quota_status(current: datetime | None = None) -> dict[str, Any]:
    now = current or now_utc()
    path = DATA_DIR / "cache" / "kline-quota.json"
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        reset_at = datetime.fromisoformat(str(state["reset_after"]).replace("Z", "+00:00"))
        if state.get("status") == "exhausted" and now < reset_at:
            return {**state, "active": True}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {"status": "ok", "active": False}


def record_kline_quota_exhausted(error_message: str, current: datetime | None = None) -> dict[str, Any]:
    now = current or now_utc()
    state = {
        "status": "exhausted",
        "error_code": "301607",
        "checked_at": now.isoformat(),
        "month": now.strftime("%Y-%m"),
        "reset_after": next_month_utc_reset(now).isoformat(),
        "error": str(error_message)[:400],
    }
    write_json_atomic(DATA_DIR / "cache" / "kline-quota.json", state)
    return {**state, "active": True}


def load_signal_kline_budget(current: datetime | None = None) -> tuple[str, set[str]]:
    month = (current or now_utc()).strftime("%Y-%m")
    path = DATA_DIR / "cache" / "signal-kline-budget.json"
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if state.get("month") == month and isinstance(state.get("symbols"), list):
            return month, {str(item) for item in state["symbols"] if item}
    except (OSError, ValueError, TypeError):
        pass
    return month, set()


def save_signal_kline_budget(month: str, symbols: set[str]) -> None:
    write_json_atomic(DATA_DIR / "cache" / "signal-kline-budget.json", {
        "month": month, "count": len(symbols), "symbols": sorted(symbols), "updated_at": now_utc().isoformat(),
    })


def last_good_account_module(module: str) -> tuple[Any, str | None]:
    """Return the newest usable account module without inventing missing data."""
    candidates = [DATA_DIR / "latest.json"]
    snapshots = DATA_DIR / "snapshots"
    if snapshots.exists():
        snapshot_files = list(snapshots.glob("*.json.gz")) + list(snapshots.glob("*.json"))
        candidates.extend(sorted(snapshot_files, key=lambda p: p.name, reverse=True)[:12])
    for path in candidates:
        if not path.exists():
            continue
        try:
            payload = read_json_maybe_gz(path)
            account = payload.get("raw", {}).get("account", {})
            value = account.get(module)
            usable = bool(value.get("overview")) if module == "portfolio" and isinstance(value, dict) else bool(value)
            if usable:
                return value, module_time(account, module)
        except (OSError, ValueError, TypeError):
            continue
    return None, None


def market_snapshot(client: LongbridgeClient, symbols: list[str], count: int, cache_seconds: int, errors: list[dict[str, str]], lineage: list[dict[str, Any]]) -> dict[str, Any]:
    jobs = {symbol: (f"_market:{symbol}", lambda symbol=symbol: cached_call(errors, lineage, f"market:{symbol}", cache_seconds, lambda: client.run("kline", [symbol, "--period", "day", "--count", str(count), "--adjust", "forward"]), []), []) for symbol in symbols}
    candle_sets = parallel_safe_calls(errors, lineage, jobs)
    result: dict[str, Any] = {}
    for symbol, candles in candle_sets.items():
        deviations = deviation_series(candles)
        current = deviations[-1]["deviation"] if deviations else None
        ranks = [row["deviation"] for row in deviations]
        result[symbol] = {
            "full_candles": candles,
            "candles": candles[-260:],
            "trend_deviation_pct": round(current, 2) if current is not None else None,
            "trend_deviation_percentile": percentile(ranks, current) if current is not None else None,
            "source": "Longbridge adjusted daily K-line",
        }
    return result


def tenbagger_expiry_math(option_right: str, strike: float | None, ask: float | None, spot: float | None, multiple: float = 10) -> dict[str, float | bool | None]:
    """Expiration intrinsic-value approximation; not a price forecast."""
    if strike is None or ask is None or spot is None or strike <= 0 or ask <= 0 or spot <= 0:
        return {"target_option_price": None, "target_underlying": None, "required_move_pct": None, "mathematically_possible": False}
    target_option_price = ask * multiple
    target_underlying = strike + target_option_price if option_right == "C" else strike - target_option_price
    possible = target_underlying > 0
    required_move = ((target_underlying / spot - 1) * 100) if option_right == "C" else ((1 - target_underlying / spot) * 100)
    return {
        "target_option_price": round(target_option_price, 4),
        "target_underlying": round(target_underlying, 4),
        "required_move_pct": round(required_move, 2),
        "mathematically_possible": possible,
    }


def long_call_expiry_math(strike: float | None, entry_price: float | None, spot: float | None, delta: float | None = None, theta: float | None = None) -> dict[str, float | None]:
    """Transparent expiry/capital math for a long call; not a return forecast."""
    if strike is None or entry_price is None or spot is None or strike <= 0 or entry_price <= 0 or spot <= 0:
        return {"break_even": None, "break_even_upside_pct": None, "intrinsic_value": None, "extrinsic_value": None, "extrinsic_pct": None, "capital_used_pct": None, "delta_adjusted_capital_pct": None, "effective_leverage": None, "theta_cost_daily_pct": None, "max_loss_per_contract": None}
    intrinsic = max(spot - strike, 0)
    extrinsic = max(entry_price - intrinsic, 0)
    break_even = strike + entry_price
    effective_leverage = delta * spot / entry_price if delta is not None and delta > 0 else None
    return {
        "break_even": round(break_even, 4),
        "break_even_upside_pct": round((break_even / spot - 1) * 100, 2),
        "intrinsic_value": round(intrinsic, 4),
        "extrinsic_value": round(extrinsic, 4),
        "extrinsic_pct": round(extrinsic / spot * 100, 2),
        "capital_used_pct": round(entry_price / spot * 100, 2),
        "delta_adjusted_capital_pct": round(entry_price / (delta * spot) * 100, 2) if delta is not None and delta > 0 else None,
        "effective_leverage": round(effective_leverage, 2) if effective_leverage is not None else None,
        "theta_cost_daily_pct": round(abs(theta) / entry_price * 100, 3) if theta is not None else None,
        "max_loss_per_contract": round(entry_price * 100, 2),
    }


def long_call_timing(candles: list[dict[str, Any]], spot: float | None = None) -> dict[str, float | None]:
    """Observable pullback proxies for the author's qualitative 'large drop/mispricing' trigger."""
    closes = [decimal(row.get("close")) for row in candles]
    closes = [value for value in closes if value is not None and value > 0]
    current = spot if spot is not None and spot > 0 else (closes[-1] if closes else None)
    if current is None or not closes:
        return {"drawdown_60d_pct": None, "return_20d_pct": None}
    recent = closes[-60:]
    high_60d = max(recent)
    base_20d = closes[-21] if len(closes) >= 21 else None
    return {
        "drawdown_60d_pct": round((current / high_60d - 1) * 100, 2) if high_60d else None,
        "return_20d_pct": round((current / base_20d - 1) * 100, 2) if base_20d else None,
    }


def straddle_expiry_math(strike: float | None, call_entry: float | None, put_entry: float | None, spot: float | None, days: int | None = None, average_iv: float | None = None) -> dict[str, float | None]:
    """Expiry breakevens and implied-move hurdle for one long call plus one long put."""
    if strike is None or call_entry is None or put_entry is None or spot is None or strike <= 0 or call_entry <= 0 or put_entry <= 0 or spot <= 0:
        return {"combined_entry": None, "upper_break_even": None, "lower_break_even": None, "premium_move_pct": None, "expected_move_pct": None, "premium_to_expected_move": None, "max_loss_per_pair": None}
    debit = call_entry + put_entry
    expected_move_pct = average_iv * math.sqrt(days / 365) * 100 if average_iv is not None and days is not None and days > 0 else None
    return {
        "combined_entry": round(debit, 4),
        "upper_break_even": round(strike + debit, 4),
        "lower_break_even": round(max(0, strike - debit), 4),
        "premium_move_pct": round(debit / spot * 100, 2),
        "expected_move_pct": round(expected_move_pct, 2) if expected_move_pct is not None else None,
        "premium_to_expected_move": round((debit / spot * 100) / expected_move_pct, 2) if expected_move_pct else None,
        "max_loss_per_pair": round(debit * 100, 2),
    }


def realized_volatility(candles: list[dict[str, Any]], window: int = 20) -> float | None:
    closes = [decimal(row.get("close")) for row in candles]
    closes = [value for value in closes if value is not None and value > 0]
    if len(closes) < window + 1:
        return None
    returns = [math.log(closes[index] / closes[index - 1]) for index in range(len(closes) - window, len(closes))]
    mean = sum(returns) / len(returns)
    variance = sum((value - mean) ** 2 for value in returns) / max(1, len(returns) - 1)
    return round(math.sqrt(variance) * math.sqrt(252), 4)


def stock_opportunity_radar(client: LongbridgeClient, config: dict[str, Any], errors: list[dict[str, str]], lineage: list[dict[str, Any]]) -> dict[str, Any]:
    radar = config.get("stock_opportunities", {})
    adv_ratio = float(radar.get("large_order_adv_ratio", 0.0005))
    definition = {
        "large_order": f"单笔或同秒同价同方向拆单金额 ≥ max(固定门槛, 最近逐笔成交金额动态分位数, 前20个完整交易日平均日成交额的{adv_ratio * 100:g}%)",
        "buy_proxy": "逐笔成交 direction=Up；这是上涨成交代理，不等于已识别真实买方账户",
        "confirmation": "Longbridge 大笔买入异动 + 买方大单占比 + 大单资金流入占比三重确认",
        "min_notional": radar.get("min_large_notional", 100_000),
        "dynamic_percentile": radar.get("dynamic_percentile", 0.95),
        "adv_lookback_days": radar.get("adv_lookback_days", 20),
        "adv_ratio": radar.get("large_order_adv_ratio", 0.0005),
        "super_adv_ratio": radar.get("super_order_adv_ratio", 0.001),
        "exceptional_adv_ratio": radar.get("exceptional_order_adv_ratio", 0.0025),
    }
    if not radar.get("enabled", False):
        return {"status": "disabled", "definition": definition, "candidates": [], "limitations": ["settings.json 中已关闭"]}

    ttl = int(radar.get("cache_seconds", 60))
    market = str(radar.get("market", "US"))
    anomaly_data = cached_call(
        errors, lineage, f"stock_opportunities:anomaly:{market}", ttl,
        lambda: client.run("anomaly", ["--market", market, "--count", str(radar.get("anomaly_count", 100))]), {},
    )
    changes = anomaly_data.get("changes", []) if isinstance(anomaly_data, dict) else anomaly_data if isinstance(anomaly_data, list) else []
    seeds: dict[str, dict[str, Any]] = {}
    for row in changes:
        if row.get("alert_type") != 5 and row.get("alert_name") != "大笔买入":
            continue
        if not str(row.get("counter_id") or "").startswith("ST/"):
            continue
        symbol = anomaly_symbol(row.get("counter_id"))
        if not symbol:
            continue
        item = seeds.setdefault(symbol, {"symbol": symbol, "name": row.get("name") or symbol, "anomaly_count": 0, "event_sizes": [], "latest_event_at": None})
        item["anomaly_count"] += 1
        item["event_sizes"].extend(row.get("change_values") or [])
        event_at = parse_timestamp(row.get("alert_time"))
        item["latest_event_at"] = max(str(item["latest_event_at"] or ""), str(event_at or "")) or None

    symbols = list(seeds)[:int(radar.get("max_candidates", 12))]
    if not symbols:
        return {"status": "ok", "definition": definition, "candidates": [], "limitations": ["当前异动窗口未出现 Longbridge 大笔买入事件；这不是无机会的证明。"]}

    # Re-query the event feed, but don't resample closed-session ticks/capital
    # for unchanged historical events. Retain provider timestamps unchanged.
    if all(not signal_timestamp(seeds[s].get("latest_event_at")) or
           (now_utc() - signal_timestamp(seeds[s]["latest_event_at"])).total_seconds() > 3600 for s in symbols):
        try:
            old = json.loads((DATA_DIR / "latest.json").read_text())["stock_opportunities"]
            retained = [dict(row, event_stale=True, label="历史买盘事件·非新机会") for row in old.get("candidates", [])
                        if row.get("symbol") in seeds and row.get("latest_event_at") == seeds[row["symbol"]]["latest_event_at"]]
            if retained:
                return {**old, "status": "historical", "captured_at": now_utc().isoformat(),
                        "definition": definition, "candidates": retained,
                        "limitations": ["当前只有历史事件，未重复采样旧成交；下次出现新事件后再复核。历史事件不计为本日新机会。"]}
        except (OSError, ValueError, KeyError):
            pass

    quotes = safe_call(errors, lineage, "stock_opportunities:quotes", lambda: client.run("quote", symbols), [])
    quote_map = {row.get("symbol"): row for row in quotes}
    eligible = []
    for symbol in symbols:
        quote = quote_map.get(symbol, {})
        price = decimal(quote.get("last") or quote.get("last_done"))
        turnover = decimal(quote.get("turnover"))
        if price is not None and turnover is not None and price >= float(radar.get("min_price", 3)) and turnover >= float(radar.get("min_session_turnover", 5_000_000)):
            eligible.append(symbol)

    jobs = {}
    for symbol in eligible:
        jobs[f"trades:{symbol}"] = (
            f"_stock_opportunities:trades:{symbol}",
            lambda symbol=symbol: cached_call(errors, lineage, f"stock_opportunities:trades:{symbol}", ttl, lambda: client.run("trades", [symbol, "--count", str(radar.get("trade_count", 1000))]), []),
            [],
        )
        jobs[f"capital:{symbol}"] = (
            f"_stock_opportunities:capital:{symbol}",
            lambda symbol=symbol: cached_call(errors, lineage, f"stock_opportunities:capital:{symbol}", ttl, lambda: client.run("capital", [symbol]), {}),
            {},
        )
        lookback = int(radar.get("adv_lookback_days", 20))
        jobs[f"turnover:{symbol}"] = (
            f"_stock_opportunities:turnover:{symbol}",
            lambda symbol=symbol, lookback=lookback: cached_call(errors, lineage, f"stock_opportunities:turnover:{symbol}", int(config["operations"]["history_cache_minutes"]) * 60, lambda: client.run("kline", [symbol, "--period", "day", "--count", str(lookback + 1), "--adjust", "forward"]), []),
            [],
        )
    if eligible:
        jobs["benchmark:SPY.US"] = ("_stock_opportunities:benchmark", lambda: cached_call(
            errors, lineage, "stock_opportunities:benchmark:SPY.US", 30,
            lambda: client.run("trades", ["SPY.US", "--count", "10"]), []), [])
    live = parallel_safe_calls(errors, lineage, jobs, max_workers=4) if jobs else {}
    benchmark_entry = latest_trade_entry(live.get("benchmark:SPY.US", []))
    candidates = []
    for symbol in eligible:
        quote = quote_map[symbol]
        price = decimal(quote.get("last") or quote.get("last_done"))
        previous = decimal(quote.get("prev_close"))
        change_pct = (price / previous - 1) * 100 if price is not None and previous else None
        adv20 = average_daily_turnover(live.get(f"turnover:{symbol}", []), int(radar.get("adv_lookback_days", 20)))
        analysis = large_trade_analysis(
            live.get(f"trades:{symbol}", []),
            float(radar.get("min_large_notional", 100_000)),
            float(radar.get("dynamic_percentile", 0.95)),
            adv20,
            float(radar.get("large_order_adv_ratio", 0.0005)),
            float(radar.get("super_order_adv_ratio", 0.001)),
            float(radar.get("exceptional_order_adv_ratio", 0.0025)),
        )
        capital_share = capital_large_buy_share(live.get(f"capital:{symbol}", {}))
        buy_share = decimal(analysis.get("large_buy_share_pct"))
        confirmed = bool(
            analysis["large_buy_count"] >= int(radar.get("min_verified_large_buys", 1))
            and buy_share is not None and buy_share >= float(radar.get("min_large_buy_share_pct", 60))
            and capital_share is not None and capital_share >= float(radar.get("min_large_capital_share_pct", 52))
        )
        watch = analysis["large_buy_count"] > 0 or (capital_share is not None and capital_share >= 50)
        score = opportunity_score(seeds[symbol]["anomaly_count"], analysis, capital_share, change_pct)
        event_stamp = signal_timestamp(seeds[symbol].get("latest_event_at"))
        event_stale = not event_stamp or (now_utc() - event_stamp).total_seconds() > 3600
        quote_stamp = signal_timestamp(quote.get("timestamp") or quote.get("time"))
        entry = latest_trade_entry(live.get(f"trades:{symbol}", []), now=now_utc().isoformat())
        candidates.append({
            **seeds[symbol], **analysis,
            "price": price,
            "quote_at": quote_stamp.isoformat() if quote_stamp else None,
            "entry_price": entry.get("price"), "entry_at": entry.get("quote_at"),
            "entry_price_source": entry.get("price_source"), "entry_status": entry.get("status"),
            "benchmark_entry_price": benchmark_entry.get("price"), "benchmark_entry_at": benchmark_entry.get("quote_at"),
            "benchmark_symbol": "SPY.US", "roundtrip_cost_bps": radar.get("evaluation_roundtrip_cost_bps"),
            "event_session": event_stamp.astimezone(ZoneInfo(market_timezone(symbol))).date().isoformat() if event_stamp else None,
            "event_stale": event_stale,
            "change_pct": round(change_pct, 2) if change_pct is not None else None,
            "session_turnover": decimal(quote.get("turnover")),
            "large_capital_buy_share_pct": capital_share,
            "signal_score": score,
            "signal": "confirmed" if confirmed else "watch" if watch else "noise",
            "label": "历史买盘事件·非新机会" if event_stale else "大单买入已确认" if confirmed else "等待更多确认" if watch else "疑似噪声",
            "warning": "资金流信号只说明短线买盘异常，不代表基本面低估或可直接买入。",
        })
    candidates.sort(key=lambda row: (row["signal"] == "confirmed", row["signal_score"]), reverse=True)
    return {
        "status": "ok",
        "captured_at": now_utc().isoformat(),
        "definition": definition,
        "candidates": candidates[:int(radar.get("max_results", 8))],
        "limitations": ["只覆盖当前 Longbridge 美股异动窗口；逐笔 Up/Down 是价格方向代理，不能识别交易者身份；信号必须再经过基本面、估值和仓位检查。"],
    }


def option_radar(client: LongbridgeClient, config: dict[str, Any], errors: list[dict[str, str]], lineage: list[dict[str, Any]], spot_prices: dict[str, float] | None = None) -> dict[str, Any]:
    option_config = config["options"]
    value_call_method = {
        "name": "长期 LEAPS Long Call 研究模板",
        "coverage": "通用中长期买方 Call 筛选模板；仅量化回撤、期限、行权价与流动性代理条件，基本面与仓位须人工确认。",
        "author_rules": [
            "长期核心回报仍以正股为主，Long Call 仅作为小仓位中短期辅助工具（建议严格限制权利金敞口）。",
            "只在熟悉且基本面未破坏的标的经历明显回调时分批观察，不一次打满仓位。",
            "偏好 6 个月至 2 年期的轻度虚值或平值长期 Call，避免临近到期的高 Theta 损耗。",
            "上涨后分批止盈，优先收回权利金成本并处理近月或涨幅较大的合约。",
            "不追高、不满仓期权、不赌单一财报事件，并持续保留现金缓冲。",
        ],
        "system_proxies": "8% 的 60 日回撤或 5% 的 20 日跌幅、行权价/现价 0.98–1.15、OI 与价差门槛是可配置的自动化研究代理，不是固定交易规则。",
        "primary_sources": [],
    }
    if not option_config.get("enabled"):
        return {"status": "disabled", "value_call_method": value_call_method, "opportunities": [], "value_call_candidates": [], "straddle_candidates": [], "tenbagger_candidates": [], "limitations": ["settings.json 中已关闭"]}
    permission_cache = DATA_DIR / "cache" / "option-permission.json"
    if permission_cache.exists() and os.environ.get("WORKBENCH_VERIFY_OPTIONS") != "1":
        try:
            cached = json.loads(permission_cache.read_text(encoding="utf-8"))
            checked = datetime.fromisoformat(cached["checked_at"].replace("Z", "+00:00"))
            age = (now_utc() - checked).total_seconds()
            denied = cached.get("status") == "denied" and cached.get("error_code") == "301604"
            failed = cached.get("status") in ("denied", "error")
            if failed and 0 <= age < (86400 if denied else 300):
                reason = "当前 Longbridge OpenAPI 无期权实时报价权限；24 小时内不重复探测。" if denied else "上次期权查询未完成，5 分钟冷却后可随刷新重试；尚不能确认权限状态。"
                return {"status": "degraded", "quote_status": cached, "value_call_method": value_call_method, "opportunities": [], "value_call_candidates": [], "straddle_candidates": [], "tenbagger_candidates": [], "limitations": [reason]}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass  # Invalid or unclassified old cache is not evidence of a permission denial.
    today = date.today()
    spot_prices = spot_prices or {}
    chain_cache_seconds = int(config["operations"]["option_chain_cache_minutes"]) * 60

    income_symbols = list(option_config.get("symbols", []))
    tenbagger_symbols = list(income_symbols)
    if option_config.get("tenbagger_use_watchlist"):
        tenbagger_symbols.extend(symbol for symbol in config.get("watchlist", []) if symbol not in tenbagger_symbols)
    value_call_symbols = list(option_config.get("value_call_symbols", [])) if option_config.get("value_call_enabled", True) else []
    straddle_symbols = list(option_config.get("straddle_symbols", [])) if option_config.get("straddle_enabled", True) else []
    scan_symbols = list(dict.fromkeys(income_symbols + tenbagger_symbols + value_call_symbols + straddle_symbols))

    def build_symbol_candidates(symbol: str) -> list[dict[str, Any]]:
        expiries = cached_call(errors, lineage, f"options:{symbol}:expiries", chain_cache_seconds, lambda: client.run("option", ["chain", symbol]), [])
        future = sorted(date.fromisoformat(row["expiry_date"]) for row in expiries if row.get("expiry_date") and row["expiry_date"] >= today.isoformat())
        spot = spot_prices.get(symbol)
        if spot is None:
            quote = safe_call(errors, lineage, f"options:{symbol}:underlying", lambda: client.run("quote", [symbol]), [])
            spot = decimal(quote[0].get("last")) if quote else None
        if spot is None:
            return []
        rows = []
        seen_contracts: set[str] = set()
        chain_by_expiry: dict[date, list[dict[str, Any]]] = {}

        def chain_for(expiry: date) -> list[dict[str, Any]]:
            if expiry not in chain_by_expiry:
                chain_by_expiry[expiry] = cached_call(errors, lineage, f"options:{symbol}:{expiry}", chain_cache_seconds, lambda: client.run("option", ["chain", symbol, "--date", expiry.isoformat()]), [])
            return chain_by_expiry[expiry]

        def add_contract(candidate_type: str, strategy: str, option_right: str, expiry: date, chain_row: dict[str, Any], **extra: Any) -> None:
            strike = decimal(chain_row.get("strike"))
            contract = chain_row.get("call_symbol" if option_right == "C" else "put_symbol")
            if not contract and strike is not None:
                code, market = symbol.split(".", 1)
                contract = f"{code}{expiry.strftime('%y%m%d')}{option_right}{int(round(strike * 1000)):06d}.{market}"
            if contract and contract not in seen_contracts:
                seen_contracts.add(contract)
                rows.append({"underlying": symbol, "candidate_type": candidate_type, "strategy": strategy, "option_right": option_right, "contract": contract, "spot": spot, "expiry": expiry, "strike": strike, **extra})

        targets = [("covered_call", "C", option_config["short_call_days"], spot * option_config["call_strike_ratio"]), ("cash_secured_put", "P", option_config["long_put_days"], spot * option_config["put_strike_ratio"])] if symbol in income_symbols else []
        for strategy, option_right, target_days, target_strike in targets:
            expiry = next((item for item in future if item >= today + timedelta(days=target_days)), None)
            if not expiry:
                continue
            chain = chain_for(expiry)
            if not chain:
                continue
            chain_row = min(chain, key=lambda item: abs((decimal(item.get("strike")) or 0) - target_strike))
            add_contract("income", strategy, option_right, expiry, chain_row)

        if symbol in value_call_symbols:
            minimum = int(option_config.get("value_call_min_days", 180))
            maximum = int(option_config.get("value_call_max_days", 730))
            target = int(option_config.get("value_call_target_days", 365))
            eligible = [item for item in future if minimum <= (item - today).days <= maximum]
            if eligible:
                expiry = min(eligible, key=lambda item: abs((item - today).days - target))
                chain = chain_for(expiry)
                if chain:
                    target_strike = spot * float(option_config.get("value_call_strike_ratio", 1.05))
                    chain_row = min(chain, key=lambda item: abs((decimal(item.get("strike")) or 0) - target_strike))
                    add_contract("value_call", "value_investment_tactical_long_call", "C", expiry, chain_row)

        if symbol in straddle_symbols:
            minimum = int(option_config.get("straddle_min_days", 30))
            maximum = int(option_config.get("straddle_max_days", 75))
            target = int(option_config.get("straddle_target_days", 45))
            eligible = [item for item in future if minimum <= (item - today).days <= maximum]
            if eligible:
                expiry = min(eligible, key=lambda item: abs((item - today).days - target))
                chain = chain_for(expiry)
                if chain:
                    chain_row = min(chain, key=lambda item: abs((decimal(item.get("strike")) or 0) - spot))
                    pair_id = f"{symbol}:{expiry.isoformat()}:{decimal(chain_row.get('strike'))}"
                    add_contract("straddle_leg", "long_straddle", "C", expiry, chain_row, pair_id=pair_id, leg="call")
                    add_contract("straddle_leg", "long_straddle", "P", expiry, chain_row, pair_id=pair_id, leg="put")

        if option_config.get("tenbagger_enabled") and symbol in tenbagger_symbols:
            convex_targets = [("long_call_10x", "C", ratio) for ratio in option_config.get("tenbagger_call_strike_ratios", [1.1, 1.2])]
            convex_targets += [("long_put_10x", "P", ratio) for ratio in option_config.get("tenbagger_put_strike_ratios", [0.9, 0.8])]
            selected_expiries = []
            for target_days in option_config.get("tenbagger_days", [60, 120]):
                expiry = next((item for item in future if item >= today + timedelta(days=int(target_days))), None)
                if expiry and expiry not in selected_expiries:
                    selected_expiries.append(expiry)
            for expiry in selected_expiries:
                chain = chain_for(expiry)
                if not chain:
                    continue
                for strategy, option_right, ratio in convex_targets:
                    target_strike = spot * ratio
                    chain_row = min(chain, key=lambda item: abs((decimal(item.get("strike")) or 0) - target_strike))
                    add_contract("tenbagger", strategy, option_right, expiry, chain_row)
        return rows

    with ThreadPoolExecutor(max_workers=min(4, max(1, len(scan_symbols)))) as pool:
        candidates = [row for rows in pool.map(build_symbol_candidates, scan_symbols) for row in rows]
    contracts = list(dict.fromkeys(row["contract"] for row in candidates))
    universe = {"income_symbols": income_symbols, "value_call_symbols": value_call_symbols, "straddle_symbols": straddle_symbols, "tenbagger_symbols": tenbagger_symbols, "contracts_scanned": len(contracts)}
    if not contracts:
        return {"status": "ok", "captured_at": now_utc().isoformat(), "universe": universe, "value_call_method": value_call_method, "opportunities": [], "value_call_candidates": [], "straddle_candidates": [], "tenbagger_candidates": [], "limitations": ["未找到符合到期日规则的合约"]}
    live_errors: list[dict[str, Any]] = []
    live_lineage: list[dict[str, Any]] = []
    live_jobs = {
        "quotes": ("options:batch_quote", lambda: client.run("option", ["quote", *contracts]), []),
        "metrics": ("options:batch_metrics", lambda: client.run("calc-index", [*contracts, "--fields", "delta,gamma,theta,vega,iv,oi,exp,strike"]), []),
    }
    history_ttl = int(config["operations"]["history_cache_minutes"]) * 60
    for symbol in value_call_symbols:
        live_jobs[f"value_history:{symbol}"] = (f"_options:value_history:{symbol}", lambda symbol=symbol: cached_call(live_errors, live_lineage, f"options:value_history:{symbol}", history_ttl, lambda: client.run("kline", [symbol, "--period", "day", "--count", "65", "--adjust", "forward"]), []), [])
    for symbol in straddle_symbols:
        live_jobs[f"history:{symbol}"] = (f"_options:straddle_history:{symbol}", lambda symbol=symbol: cached_call(live_errors, live_lineage, f"options:straddle_history:{symbol}", history_ttl, lambda: client.run("kline", [symbol, "--period", "day", "--count", "40", "--adjust", "forward"]), []), [])
    live = parallel_safe_calls(live_errors, live_lineage, live_jobs, max_workers=4)
    errors.extend(live_errors)
    lineage.extend(live_lineage)
    quote_rows, metric_rows = live.get("quotes", []), live.get("metrics", [])
    quote_error = next((row for row in live_errors if row["module"] == "options:batch_quote"), None)
    quote_status = {"checked_at": now_utc().isoformat(), "status": "ok"}
    if quote_error or not quote_rows:
        kind = quote_error.get("error_kind", "request_error") if quote_error else "empty_response"
        denied = kind == "permission_denied" and quote_error.get("error_code") == "301604"
        quote_status.update(status="denied" if denied else "error", error_kind=kind,
                            error_code=quote_error.get("error_code") if quote_error else None,
                            error=quote_error.get("error") if quote_error else "期权报价返回空数据",
                            next_attempt_at=(now_utc() + timedelta(hours=24) if denied else now_utc() + timedelta(minutes=5)).isoformat())
        write_json_atomic(permission_cache, quote_status)
        reason = "当前 Longbridge OpenAPI 无期权实时报价权限（301604）；24 小时内不重复探测。" if denied else {
            "timeout": "期权报价超时", "rate_limit": "期权查询触发限流或连接数限制",
            "network_error": "期权行情连接失败", "empty_response": "期权报价返回空数据"
        }.get(kind, "期权报价查询失败") + "；5 分钟冷却后可随刷新重试，未认定为无权限。"
        return {"status": "degraded", "captured_at": quote_status["checked_at"], "quote_status": quote_status,
                "universe": universe, "value_call_method": value_call_method, "opportunities": [],
                "value_call_candidates": [], "straddle_candidates": [], "tenbagger_candidates": [], "limitations": [reason]}
    write_json_atomic(permission_cache, quote_status)
    quote_map = {row.get("symbol"): row for row in quote_rows}
    metric_map = {row.get("symbol"): row for row in metric_rows}

    def build_row(candidate: dict[str, Any], depth: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        contract = candidate["contract"]
        q, m = quote_map.get(contract, {}), metric_map.get(contract, {})
        bid = decimal((depth.get("bids") or [{}])[0].get("price"))
        ask = decimal((depth.get("asks") or [{}])[0].get("price"))
        last = decimal(q.get("last") or q.get("last_done"))
        mid = (bid + ask) / 2 if bid is not None and ask is not None else last
        entry_price = ask if ask is not None else mid
        price_source = "ask" if ask is not None else "last_close" if entry_price is not None else "missing"
        spread_pct = (ask - bid) / mid * 100 if bid is not None and ask is not None and mid else None
        days = (candidate["expiry"] - today).days
        strike = candidate["strike"] or decimal(m.get("strike"))
        capital = candidate["spot"] if candidate["strategy"] == "covered_call" else (strike or candidate["spot"])
        annualized = mid / capital * 365 / days * 100 if mid is not None and capital and days > 0 else None
        delta = decimal(m.get("delta"))
        gamma = decimal(m.get("gamma"))
        theta = decimal(m.get("theta"))
        vega = decimal(m.get("vega"))
        oi = decimal(m.get("oi") or q.get("open_interest"))
        iv_raw = m.get("iv")
        iv = decimal(str(iv_raw).rstrip("%")) / 100 if iv_raw is not None and str(iv_raw).endswith("%") else decimal(iv_raw or q.get("implied_volatility"))
        liquidity_pass = spread_pct is not None and spread_pct <= option_config["max_bid_ask_spread_pct"] and oi is not None and oi >= option_config["min_open_interest"]
        common = {
            **candidate, "expiry": candidate["expiry"].isoformat(), "days": days, "bid": bid, "ask": ask, "mid": mid,
            "quote_at": parse_timestamp(q.get("timestamp") or q.get("time")),
            "spread_pct": round(spread_pct, 2) if spread_pct is not None else None, "iv": iv, "iv_percentile": None,
            "delta": delta, "gamma": gamma, "theta": theta, "vega": vega, "open_interest": oi, "liquidity_pass": liquidity_pass,
            "event_risk_checked": False, "warning": "收益率不是预期收益；财报事件、尾部风险及保证金变化需另行检查。",
        }
        if candidate.get("candidate_type") == "tenbagger":
            math = tenbagger_expiry_math(candidate["option_right"], strike, entry_price, candidate["spot"])
            abs_delta = abs(delta) if delta is not None else None
            delta_pass = abs_delta is not None and option_config["tenbagger_min_abs_delta"] <= abs_delta <= option_config["tenbagger_max_abs_delta"]
            move_pass = math["required_move_pct"] is not None and 0 < math["required_move_pct"] <= option_config["tenbagger_max_required_move_pct"]
            oi_pass = oi is not None and oi >= option_config["min_open_interest"]
            liquidity_precheck = bool(oi_pass and (spread_pct is None or spread_pct <= option_config["max_bid_ask_spread_pct"]))
            candidate_pass = bool(liquidity_precheck and delta_pass and move_pass and math["mathematically_possible"])
            move_score = max(0.0, 35 * (1 - (math["required_move_pct"] or 100) / option_config["tenbagger_max_required_move_pct"]))
            score = (35 if liquidity_pass else 25 if liquidity_precheck else 0) + (20 if delta_pass else 0) + move_score + (10 if 45 <= days <= 180 else 0)
            label = "待开盘确认" if candidate_pass and spread_pct is None else "可研究" if candidate_pass else "流动性差" if not liquidity_precheck else "纯彩票" if not move_pass or not math["mathematically_possible"] else "高风险"
            return "tenbagger", {
                **common, **math, "entry_price": entry_price, "price_source": price_source,
                "max_loss_per_contract": round(entry_price * 100, 2) if entry_price is not None else None,
                "break_even": round(strike + entry_price, 4) if strike is not None and entry_price is not None and candidate["option_right"] == "C" else round(strike - entry_price, 4) if strike is not None and entry_price is not None else None,
                "abs_delta": abs_delta, "delta_range_pass": delta_pass, "required_move_pass": move_pass,
                "open_interest_pass": oi_pass, "liquidity_precheck": liquidity_precheck, "execution_ready": liquidity_pass,
                "candidate_pass": candidate_pass, "convexity_score": round(score, 1), "risk_label": label,
                "warning": "10x 为到期内在价值近似，不是收益预测；期权可能损失全部权利金。",
            }
        if candidate.get("candidate_type") == "value_call":
            math_row = long_call_expiry_math(strike, entry_price, candidate["spot"], delta, theta)
            timing = long_call_timing(live.get(f"value_history:{candidate['underlying']}", []), candidate["spot"])
            drawdown_limit = -abs(float(option_config.get("value_call_proxy_drawdown_60d_pct", 8)))
            return_limit = -abs(float(option_config.get("value_call_proxy_return_20d_pct", 5)))
            pullback_pass = bool(
                (timing["drawdown_60d_pct"] is not None and timing["drawdown_60d_pct"] <= drawdown_limit)
                or (timing["return_20d_pct"] is not None and timing["return_20d_pct"] <= return_limit)
            )
            strike_ratio = strike / candidate["spot"] if strike is not None and candidate.get("spot") else None
            strike_pass = strike_ratio is not None and float(option_config.get("value_call_min_strike_ratio", .98)) <= strike_ratio <= float(option_config.get("value_call_max_strike_ratio", 1.15))
            dte_pass = int(option_config.get("value_call_min_days", 180)) <= days <= int(option_config.get("value_call_max_days", 730))
            oi_pass = oi is not None and oi >= float(option_config.get("value_call_min_open_interest", 100))
            spread_limit = float(option_config.get("value_call_max_spread_pct", 8))
            liquidity_precheck = bool(oi_pass and (spread_pct is None or spread_pct <= spread_limit))
            contract_pass = bool(pullback_pass and strike_pass and dte_pass and liquidity_precheck)
            score = (30 if pullback_pass else 0) + (20 if strike_pass else 0) + (25 if liquidity_precheck else 0) + (25 if dte_pass else 0)
            label = "出现大跌·待误判确认" if contract_pass and spread_pct is not None else "待开盘确认" if contract_pass else "还没等到大跌" if not pullback_pass else "行权价不保守" if not strike_pass else "流动性不足"
            return "value_call", {
                **common, **math_row, "entry_price": entry_price, "price_source": price_source,
                **timing, "strike_ratio": round(strike_ratio, 4) if strike_ratio is not None else None,
                "pullback_proxy_pass": pullback_pass, "strike_proxy_pass": strike_pass, "dte_pass": dte_pass,
                "liquidity_precheck": liquidity_precheck, "execution_ready": liquidity_pass and contract_pass,
                "candidate_pass": contract_pass, "contract_score": score, "risk_label": label,
                "thesis_gate": "必须人工确认：这是熟悉且长期看好的公司，基本面未坏，本轮下跌属于市场误判；系统不能自动判断。",
                "position_rule": "作者披露约正股:期权=10:1；Long Call 亏完也不能影响睡眠。此处不自动计算下单数量。",
                "exit_rule": "上涨后分批卖，先回本、再争取负成本；优先卖期限近和涨得高的合约，通常不动核心正股。",
                "warning": "Long Call 是小仓位中短期杠杆，最大损失为全部权利金；不追高、不满仓、不赌财报。",
            }
        if candidate.get("candidate_type") == "straddle_leg":
            return "straddle_leg", {**common, "entry_price": entry_price, "price_source": price_source}
        return "income", {
            **common, "annualized_premium_pct": round(annualized, 2) if annualized is not None else None,
            "probability_proxy_pct": round((1 - abs(delta)) * 100, 1) if delta is not None else None,
        }

    def build_straddles(legs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        pairs: dict[str, dict[str, dict[str, Any]]] = {}
        for leg in legs:
            pairs.setdefault(leg["pair_id"], {})[leg["leg"]] = leg
        output = []
        for pair_id, pair in pairs.items():
            call, put = pair.get("call"), pair.get("put")
            if not call or not put:
                continue
            average_iv = (call["iv"] + put["iv"]) / 2 if call.get("iv") is not None and put.get("iv") is not None else call.get("iv") or put.get("iv")
            rv20 = realized_volatility(live.get(f"history:{call['underlying']}", []), 20)
            iv_rv_ratio = average_iv / rv20 if average_iv is not None and rv20 else None
            math_row = straddle_expiry_math(call["strike"], call.get("entry_price"), put.get("entry_price"), call["spot"], call["days"], average_iv)
            combined_mid = (call.get("mid") or 0) + (put.get("mid") or 0)
            spread_value = sum((leg["ask"] - leg["bid"]) for leg in (call, put) if leg.get("ask") is not None and leg.get("bid") is not None)
            both_spreads_live = all(leg.get("ask") is not None and leg.get("bid") is not None for leg in (call, put))
            combined_spread_pct = spread_value / combined_mid * 100 if both_spreads_live and combined_mid else None
            net_delta = (call.get("delta") or 0) + (put.get("delta") or 0) if call.get("delta") is not None and put.get("delta") is not None else None
            theta_daily = (call.get("theta") or 0) + (put.get("theta") or 0) if call.get("theta") is not None and put.get("theta") is not None else None
            theta_cost_daily_pct = abs(theta_daily) / math_row["combined_entry"] * 100 if theta_daily is not None and math_row["combined_entry"] else None
            minimum_oi = min(call.get("open_interest") or 0, put.get("open_interest") or 0)
            oi_pass = minimum_oi >= float(option_config.get("straddle_min_open_interest", 200))
            spread_limit = float(option_config.get("straddle_max_combined_spread_pct", 8))
            liquidity_precheck = bool(oi_pass and (combined_spread_pct is None or combined_spread_pct <= spread_limit))
            atm_distance_pct = abs(call["strike"] / call["spot"] - 1) * 100 if call.get("strike") and call.get("spot") else None
            atm_pass = atm_distance_pct is not None and atm_distance_pct <= float(option_config.get("straddle_max_strike_distance_pct", 2))
            delta_pass = net_delta is not None and abs(net_delta) <= float(option_config.get("straddle_max_abs_net_delta", .15))
            move_ratio = math_row["premium_to_expected_move"]
            premium_pass = move_ratio is not None and move_ratio <= float(option_config.get("straddle_max_premium_to_expected_move", 1.25))
            candidate_pass = bool(liquidity_precheck and atm_pass and delta_pass and premium_pass)
            execution_ready = bool(candidate_pass and combined_spread_pct is not None and combined_spread_pct <= spread_limit)
            score = (30 if liquidity_precheck else 0) + (20 if atm_pass else 0) + (20 if delta_pass else 0) + (30 if premium_pass else 0)
            label = "结构合格·待催化确认" if execution_ready else "待开盘确认" if candidate_pass else "权利金门槛高" if not premium_pass else "两腿不对称" if not delta_pass or not atm_pass else "流动性不足"
            output.append({
                "pair_id": pair_id, "underlying": call["underlying"], "candidate_type": "straddle", "strategy": "long_straddle",
                "expiry": call["expiry"], "days": call["days"], "spot": call["spot"], "strike": call["strike"],
                "call_contract": call["contract"], "put_contract": put["contract"], "call_entry": call.get("entry_price"), "put_entry": put.get("entry_price"),
                "price_source": "ask" if call.get("price_source") == put.get("price_source") == "ask" else "last_close",
                **math_row, "combined_spread_pct": round(combined_spread_pct, 2) if combined_spread_pct is not None else None,
                "average_iv": average_iv, "net_delta": round(net_delta, 4) if net_delta is not None else None,
                "realized_volatility_20d": rv20, "iv_rv_ratio": round(iv_rv_ratio, 2) if iv_rv_ratio is not None else None,
                "theta_daily": round(theta_daily, 4) if theta_daily is not None else None,
                "theta_cost_daily_pct": round(theta_cost_daily_pct, 3) if theta_cost_daily_pct is not None else None,
                "gamma": round((call.get("gamma") or 0) + (put.get("gamma") or 0), 6), "vega": round((call.get("vega") or 0) + (put.get("vega") or 0), 6),
                "minimum_open_interest": minimum_oi, "atm_distance_pct": round(atm_distance_pct, 2) if atm_distance_pct is not None else None,
                "liquidity_precheck": liquidity_precheck, "execution_ready": execution_ready, "candidate_pass": candidate_pass,
                "structure_score": score, "risk_label": label, "event_risk_checked": False,
                "warning": "双买需要标的在到期前产生足以覆盖两腿权利金的波动；若标的不动且 IV 回落，Theta 会持续侵蚀两腿。",
            })
        output.sort(key=lambda row: (row["candidate_pass"], row["structure_score"]), reverse=True)
        return output

    def sort_rows(opportunities: list[dict[str, Any]], value_calls: list[dict[str, Any]], tenbagger_candidates: list[dict[str, Any]]) -> None:
        opportunities.sort(key=lambda row: row.get("annualized_premium_pct") if row.get("annualized_premium_pct") is not None else -1, reverse=True)
        value_calls.sort(key=lambda row: (row["candidate_pass"], row["contract_score"]), reverse=True)
        tenbagger_candidates.sort(key=lambda row: (row["candidate_pass"], row["convexity_score"]), reverse=True)

    # 第一阶段：只用批量报价/Greeks 给全部合约打分；第二阶段：仅对排名靠前的合约拉盘口，
    # 把 depth 请求数与扫描宇宙大小解耦（观察列表扩容后依旧 ≤ 收租数 + 10x 上限）。
    opportunities, value_calls, straddle_legs, tenbagger_candidates = [], [], [], []
    for candidate in candidates:
        kind, row = build_row(candidate, {})
        {"income": opportunities, "value_call": value_calls, "straddle_leg": straddle_legs, "tenbagger": tenbagger_candidates}[kind].append(row)
    sort_rows(opportunities, value_calls, tenbagger_candidates)
    straddles = build_straddles(straddle_legs)
    tenbagger_max = int(option_config.get("tenbagger_max_results", 12))
    value_call_max = int(option_config.get("value_call_max_results", 6))
    straddle_max = int(option_config.get("straddle_max_results", 6))
    depth_contracts = [row["contract"] for row in opportunities]
    depth_contracts += [row["contract"] for row in value_calls[:int(option_config.get("value_call_depth_results", 4))]]
    for row in straddles[:int(option_config.get("straddle_depth_results", 3))]:
        depth_contracts.extend([row["call_contract"], row["put_contract"]])
    depth_contracts += [row["contract"] for row in tenbagger_candidates[:int(option_config.get("tenbagger_depth_results", 6))]]
    depth_contracts = list(dict.fromkeys(depth_contracts))
    universe["depth_contracts"] = len(depth_contracts)
    depths: dict[str, Any] = {}
    if depth_contracts:
        depth_cache_seconds = int(option_config.get("depth_cache_seconds", 120))
        depth_jobs = {contract: (f"_options:{contract}:depth", lambda contract=contract: cached_call(errors, lineage, f"options:{contract}:depth", depth_cache_seconds, lambda: client.run("depth", [contract]), {}, cache_not_found_seconds=600), {}) for contract in depth_contracts}
        depths = parallel_safe_calls(errors, lineage, depth_jobs, max_workers=4)
    opportunities, value_calls, straddle_legs, tenbagger_candidates = [], [], [], []
    for candidate in candidates:
        kind, row = build_row(candidate, depths.get(candidate["contract"], {}) or {})
        {"income": opportunities, "value_call": value_calls, "straddle_leg": straddle_legs, "tenbagger": tenbagger_candidates}[kind].append(row)
    sort_rows(opportunities, value_calls, tenbagger_candidates)
    straddles = build_straddles(straddle_legs)
    value_calls = value_calls[:value_call_max]
    straddles = straddles[:straddle_max]
    tenbagger_candidates = tenbagger_candidates[:tenbagger_max]
    captured_at = now_utc().isoformat()
    limitations = ["所有策略仅做研究筛选，不会下单；价值&投资 Long Call 仍需人工确认公司基本面与市场误判，双买仍需核验到期前催化剂；IV 分位需要积累每日快照。"]
    if live_errors:
        limitations.insert(0, "期权报价已获取，但指标或历史数据未完整获取，不能完成筛选；报价权限未被标记为拒绝。")
    return {"status": "degraded" if live_errors else "ok", "captured_at": captured_at, "quote_status": quote_status, "universe": universe, "value_call_method": value_call_method, "opportunities": opportunities, "value_call_candidates": value_calls, "straddle_candidates": straddles, "tenbagger_candidates": tenbagger_candidates, "limitations": limitations}


def collect_futu_account(raw_account, config, errors, lineage):
    from core import broker_enabled
    if not broker_enabled(config, "futu"):
        raw_account.pop("futu", None)
        return
    futu_cache = DATA_DIR / "cache" / "futu-account.json"
    try:
        raw_account["futu"] = fetch_futu_account()
        write_json_atomic(futu_cache, raw_account["futu"])
        lineage.append({"module": "futu_account", "source": "Futu OpenAPI (read-only)", "captured_at": raw_account["futu"]["captured_at"], "status": "ok"})
    except (FutuError, OSError, ValueError) as exc:
        errors.append({"module": "futu_account", "error": str(exc)})
        LOGGER.warning("futu_account failed: %s", exc)
        if futu_cache.exists():
            raw_account["futu"] = json.loads(futu_cache.read_text(encoding="utf-8"))
            raw_account["futu"]["status"] = "fallback"
            lineage.append({"module": "futu_account", "source": "local Futu snapshot", "captured_at": raw_account["futu"].get("captured_at"), "status": "fallback", "error": str(exc)})
        else:
            raw_account["futu"] = {"status": "unavailable", "accounts": [], "positions": []}
            lineage.append({"module": "futu_account", "source": "Futu OpenAPI (read-only)", "captured_at": now_utc().isoformat(), "status": "error", "error": str(exc)})


def refresh() -> dict[str, Any]:
    configure_logging()
    config = load_config()
    lock_path = DATA_DIR / "refresh.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_handle = lock_path.open("w")
    try:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        lock_handle.close()
        raise RuntimeError("已有刷新任务正在运行") from exc
    run_id = None
    try:
        started = now_utc()
        run_id = start_run(started.isoformat())
        errors: list[dict[str, str]] = []
        lineage: list[dict[str, Any]] = []
        client = LongbridgeClient(timeout=config["operations"]["request_timeout_seconds"])
        ytd_start = date.today().replace(month=1, day=1).isoformat()
        account_jobs = {
            "assets": ("assets", lambda: client.run("assets"), []),
            "portfolio": ("portfolio", lambda: client.run("portfolio"), {}),
            "orders": ("orders", lambda: client.run("order"), []),
            "exchange_rates": ("exchange_rates", lambda: client.run("exchange-rate"), {}),
        }
        raw_account = {"captured_at": started.isoformat(), "attempted_at": started.isoformat(), **parallel_safe_calls(errors, lineage, account_jobs, max_workers=4)}
        raw_account["module_success_at"] = {row["module"]: row.get("captured_at") for row in lineage if row.get("status") == "ok"}
        collect_futu_account(raw_account, config, errors, lineage)
        # A transient broker rate limit must not turn a usable dashboard into a
        # page of em-dashes. Reuse only an audited local snapshot and label it as
        # stale; the original API error remains visible in data quality.
        account_fallbacks: list[dict[str, Any]] = []
        for module in ("portfolio", "assets", "exchange_rates"):
            current = raw_account.get(module)
            usable = bool(current.get("overview")) if module == "portfolio" and isinstance(current, dict) else bool(current)
            if usable:
                continue
            previous, captured_at = last_good_account_module(module)
            if previous is None:
                continue
            raw_account[module] = previous
            raw_account["module_success_at"][module] = captured_at
            fallback = {"module": module, "captured_at": captured_at, "source": "local audited snapshot"}
            account_fallbacks.append(fallback)
            lineage.append({"module": module, "source": "local audited snapshot", "captured_at": captured_at, "status": "fallback"})
        raw_account["fallbacks"] = account_fallbacks
        normalized_account = normalize_account(raw_account, config["base_currency"])
        # Publish account facts immediately. Slow radar/history/network work below
        # may fail or time out, but must not conceal a completed account update.
        try:
            previous_payload = json.loads((DATA_DIR / "latest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            previous_payload = empty_snapshot()
        previous_raw = previous_payload.get("raw", {}).get("account", {})
        for key in ("executions", "pnl_ytd", "positions"):
            if key in previous_raw:
                raw_account[key] = previous_raw[key]
        raw_account["history_status"] = "未在账户阶段刷新，保留上次历史"
        account_stage = merge_account_payload(previous_payload, raw_account, errors.copy(), lineage.copy(), config, now_utc().isoformat())
        account_stage["schema_version"] = 4
        nav_stage = {**account_stage, "generated_at": now_utc().isoformat()}
        account_stage["nav_record"] = record_nav(nav_stage)
        account_stage["nav_history"] = nav_history(current_account=account_stage["normalized"]["account"])
        publish_snapshot(account_stage, "account", DATA_DIR)
        auth_error = next((row for row in errors if row.get("error_kind") == "auth_error" or row.get("error_code") == "401102"), None)
        if auth_error is not None:
            LOGGER.warning("Longbridge auth failed (%s); short-circuiting downstream calls", auth_error.get("error_code") or "auth_error")
            account_stage["quality"]["checks"] = [
                row for row in account_stage["quality"].get("checks", []) if row.get("name") != "券商登录令牌"
            ]
            account_stage["quality"]["checks"].append({
                "name": "券商登录令牌", "status": "fail", "actual": auth_error.get("error_code") or "auth_error",
                "detail": "Longbridge 访问令牌已失效或被吊销（401102），已熔断本轮其余券商查询以避免重复报错；请重新登录后再刷新",
                "formula": "长桥 OpenAPI 访问令牌有效；失效时立即停止下游请求并保留上次成功快照",
            })
            account_stage["quality"]["status"] = "fail"
            account_stage["errors"] = errors
            account_stage["lineage"] = lineage
            publish_snapshot(account_stage, "complete", DATA_DIR)
            finish_run(run_id, "degraded", errors)
            return account_stage
        raw_account.update(parallel_safe_calls(errors, lineage, {
            "positions": ("positions", lambda: client.run("positions"), []),
            "executions": ("executions_ytd", lambda: client.run("order", ["executions", "--history", "--start", ytd_start]), []),
            "pnl_ytd": ("pnl_ytd", lambda: client.run("profit-analysis", ["--start", ytd_start]), {}),
        }, max_workers=3))
        raw_account["history_status"] = "部分历史查询失败" if any(e["module"] in ("executions_ytd", "pnl_ytd", "positions") for e in errors) else "本轮历史查询完成"
        normalized_account = normalize_account(raw_account, config["base_currency"])
        symbols = sorted({row["symbol"] for row in normalized_account["positions"] if row["asset_type"] == "equity"} | {"SPY.US"})
        history_cache_seconds = int(config["operations"]["history_cache_minutes"]) * 60
        history_jobs = {symbol: (f"_risk_history:{symbol}", lambda symbol=symbol: cached_call(errors, lineage, f"risk_history:{symbol}", history_cache_seconds, lambda: client.run("kline", [symbol, "--period", "day", "--count", "260", "--adjust", "forward"]), []), []) for symbol in symbols}
        histories = parallel_safe_calls(errors, lineage, history_jobs, max_workers=4)
        watchlist = config["watchlist"]
        watchlist_data = parallel_safe_calls(errors, lineage, {
            "quotes": ("watchlist_quotes", lambda: client.run("quote", watchlist), []),
            "valuation": ("watchlist_valuation", lambda: client.run("calc-index", [*watchlist, "--fields", "pe,pb,dps_rate,mktcap,ytd_change_rate"]), []),
        }, max_workers=2)
        markets = market_snapshot(client, config["market_benchmarks"], config["market_score"]["lookback_days"], history_cache_seconds, errors, lineage)
        # Longbridge rejects ranges longer than three years.
        start_history = (date.today() - timedelta(days=1090)).isoformat()
        market_temp = parallel_safe_calls(errors, lineage, {
            "current": ("market_temp_current", lambda: client.run("market-temp", ["US"]), []),
            "history": ("_market_temp_history", lambda: cached_call(errors, lineage, "market_temp_history", history_cache_seconds, lambda: client.run("market-temp", ["US", "--history", "--start", start_history, "--end", date.today().isoformat()]), []), []),
        }, max_workers=2)
        rates = {}
        fred_series = config["market_score"]["fred_series"]
        with ThreadPoolExecutor(max_workers=len(fred_series)) as pool:
            futures = {pool.submit(fetch_fred, series_id, 20): (key, series_id) for key, series_id in fred_series.items()}
            for future in as_completed(futures):
                key, series_id = futures[future]
                try:
                    rates[key] = future.result()
                    lineage.append(rate_lineage(f"fred:{series_id}", f"FRED {series_id}", DATA_DIR / "cache" / f"fred-{series_id}.json"))
                except Exception as exc:
                    errors.append({"module": f"fred:{series_id}", "error": str(exc)})
                    rates[key] = []
        rate_health = {}
        treasury_keys = {"us10y": False, "real10y": True}
        for key, series_id in fred_series.items():
            rows = rates.get(key, [])
            source = f"FRED {series_id}"
            last_date = rows[-1]["date"] if rows else None
            age = business_days_since(last_date) if last_date else None
            if key in treasury_keys and (not rows or age is None or age > 2):
                try:
                    fallback = fetch_treasury_10y(treasury_keys[key])
                    fallback_date = fallback[-1]["date"] if fallback else None
                    if fallback and (not last_date or fallback_date > last_date):
                        rates[key] = fallback
                        rows, last_date, source = fallback, fallback_date, "U.S. Treasury"
                        age = business_days_since(last_date)
                        lineage.append(rate_lineage(f"treasury:{key}", source, DATA_DIR / "cache" / f"treasury-{'real' if treasury_keys[key] else 'nominal'}-{date.today().year}.json"))
                except Exception as exc:
                    lineage.append({"module": f"treasury:{key}", "source": "U.S. Treasury", "captured_at": now_utc().isoformat(), "status": "error", "error": str(exc)})
            rate_health[key] = {"source": source, "series_id": series_id, "last_date": last_date, "business_days_old": age, "status": "pass" if age is not None and age <= 2 else "warn"}
        model = market_model(markets, market_temp, rates, config)
        backtest = backtest_score(markets, market_temp["history"], config["market_score"]["forward_windows"])
        quotes_map = {row["symbol"]: decimal(row.get("last")) for row in watchlist_data["quotes"] if row.get("symbol")}
        # The opportunity and option radars are independent and dominate manual-refresh latency.
        # Run them together; both remain read-only and keep their own TTL caches.
        radar_data = parallel_safe_calls(errors, lineage, {
            "stock_opportunities": (
                "stock_opportunities",
                lambda: stock_opportunity_radar(client, config, errors, lineage),
                {"status": "degraded", "definition": {}, "candidates": [], "limitations": ["个股机会刷新失败"]},
            ),
            "options": (
                "options",
                lambda: option_radar(client, config, errors, lineage, {key: value for key, value in quotes_map.items() if value is not None}),
                {"status": "degraded", "opportunities": [], "value_call_candidates": [], "straddle_candidates": [], "tenbagger_candidates": [], "limitations": ["期权刷新失败"]},
            ),
        }, max_workers=2)
        today_utc = date.today().isoformat()
        option_rows = (
            radar_data["options"].get("opportunities", [])
            + radar_data["options"].get("value_call_candidates", [])
            + radar_data["options"].get("straddle_candidates", [])
            + radar_data["options"].get("tenbagger_candidates", [])
        )
        # IV 快照积累：每标的取当日候选 IV 中位数入库，样本满 20 天后给出本地 IV 分位
        iv_by_symbol: dict[str, float] = {}
        for symbol in {row["underlying"] for row in option_rows}:
            ivs = sorted(row["iv"] for row in option_rows if row["underlying"] == symbol and row.get("iv") is not None)
            if ivs:
                iv_by_symbol[symbol] = float(ivs[len(ivs) // 2])
        try:
            record_iv(today_utc, iv_by_symbol)
            iv_map = iv_series_map()
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("iv history failed: %s", exc)
            iv_map = {}
        for row in option_rows:
            series = iv_map.get(row["underlying"], [])
            row["iv_history_days"] = len(series)
            row["underlying_iv_percentile"] = percentile(series, iv_by_symbol[row["underlying"]]) if len(series) >= 20 and row["underlying"] in iv_by_symbol else None
            if row.get("candidate_type") == "straddle":
                iv_percentile = row["underlying_iv_percentile"]
                row["iv_percentile_pass"] = iv_percentile is None or iv_percentile <= float(config["options"].get("straddle_max_iv_percentile", 60))
                if iv_percentile is not None and not row["iv_percentile_pass"]:
                    row["risk_label"] = "IV 偏贵·等待回落"
                    row["candidate_pass"] = False
                    row["execution_ready"] = False
        # 信号落库（当日首见为准）+ 对已满窗口的历史信号回填前瞻收益
        signal_rows = [
            {"kind": "stock", "symbol": row["symbol"], "signal": row["signal"], "score": row.get("signal_score"), "price": row.get("price"),
             "entry_price": row.get("entry_price"), "entry_at": row.get("entry_at"),
             "entry_price_source": row.get("entry_price_source"), "benchmark_entry_price": row.get("benchmark_entry_price"),
             "benchmark_entry_at": row.get("benchmark_entry_at"), "benchmark_symbol": "SPY.US",
             "roundtrip_cost_bps": row.get("roundtrip_cost_bps"),
             "event_at": row.get("latest_event_at"), "quote_at": row.get("quote_at"), "observed_at": radar_data["stock_opportunities"].get("captured_at")}
            for row in radar_data["stock_opportunities"].get("candidates", []) if row.get("signal") in ("confirmed", "watch")
        ] + [
            {"kind": "tenbagger", "symbol": row["underlying"], "contract": row["contract"], "signal": row.get("risk_label", "可研究"),
             "score": row.get("convexity_score"), "option_right": row.get("option_right"), "price": row.get("spot"),
             "event_at": row.get("quote_at"), "quote_at": row.get("spot_quote_at"), "observed_at": radar_data["options"].get("captured_at")}
            for row in radar_data["options"].get("tenbagger_candidates", []) if row.get("candidate_pass")
        ]
        quota_info = kline_quota_status()
        budget_month, used_signal_symbols = load_signal_kline_budget()
        monthly_signal_cap = max(0, int(config.get("stock_opportunities", {}).get("signal_backfill_monthly_symbol_cap", 250)))
        budget_capped = False
        try:
            signal_ingest = record_signal_batch(today_utc, signal_rows)
            if quota_info["active"]:
                signal_ingest["backfill_status"] = "paused_quota_exhausted"
                signal_ingest["quota_reset_after"] = quota_info.get("reset_after")
            else:
                pending = pending_signal_rows(today_utc)
                pending_by_symbol: dict[str, list[dict[str, Any]]] = {}
                for row in pending:
                    pending_by_symbol.setdefault(row["symbol"], []).append(row)
                eligible_symbols: list[str] = []
                deferred_budget_ids: list[int] = []
                for symbol, symbol_rows in pending_by_symbol.items():
                    if symbol in used_signal_symbols or len(used_signal_symbols) + len([s for s in eligible_symbols if s not in used_signal_symbols]) < monthly_signal_cap:
                        eligible_symbols.append(symbol)
                    else:
                        budget_capped = True
                        deferred_budget_ids.extend(row["id"] for row in symbol_rows)
                if deferred_budget_ids:
                    defer_signal_evaluations(deferred_budget_ids, next_month_utc_reset().isoformat(), "monthly_signal_kline_budget_capped")
                benchmark_candles = None
                if eligible_symbols and any(row.get("benchmark_entry_price") is not None for symbol in eligible_symbols for row in pending_by_symbol[symbol]):
                    benchmark_start = (date.fromisoformat(min(row["day"] for symbol in eligible_symbols for row in pending_by_symbol[symbol])) - timedelta(days=7)).isoformat()
                    benchmark_end = now_utc().date().isoformat()
                    benchmark_candles = cached_call(errors, lineage, f"signal_benchmark_v4:{benchmark_start}:{benchmark_end}", history_cache_seconds,
                        lambda: client.run("kline", ["history", "SPY.US", "--period", "day", "--start", benchmark_start, "--end", benchmark_end, "--adjust", "none"]), [])
                for index, symbol in enumerate(eligible_symbols):
                    start_day = (date.fromisoformat(min(row["day"] for row in pending_by_symbol[symbol])) - timedelta(days=7)).isoformat()
                    end_day = now_utc().date().isoformat()
                    before_errors = len(errors)
                    candles = cached_call(errors, lineage, f"signal_returns_v4:{symbol}:{start_day}:{end_day}", history_cache_seconds, lambda symbol=symbol, start_day=start_day: client.run("kline", ["history", symbol, "--period", "day", "--start", start_day, "--end", end_day, "--adjust", "none"]), [])
                    new_errors = errors[before_errors:]
                    quota_hit = next((item for item in new_errors if item.get("error_kind") == "quota_exceeded" or item.get("error_code") == "301607"), None)
                    if quota_hit is not None:
                        quota_info = record_kline_quota_exhausted(quota_hit.get("error", "301607"))
                        remaining_ids = [row["id"] for rest in eligible_symbols[index:] for row in pending_by_symbol[rest]]
                        defer_signal_evaluations(remaining_ids, quota_info["reset_after"], "kline_quota_301607")
                        signal_ingest["backfill_status"] = "paused_quota_exhausted"
                        signal_ingest["quota_reset_after"] = quota_info["reset_after"]
                        break
                    if not new_errors:
                        used_signal_symbols.add(symbol)
                    for row in pending_by_symbol[symbol]:
                        update_signal_evaluation(row["id"], candles, candle_basis="unadjusted", benchmark_candles=benchmark_candles,
                                                 error="行情查询失败" if new_errors else None)
                save_signal_kline_budget(budget_month, used_signal_symbols)
                if budget_capped and "backfill_status" not in signal_ingest:
                    signal_ingest["backfill_status"] = "budget_capped"
                signal_ingest["monthly_kline_symbols_used"] = len(used_signal_symbols)
                signal_ingest["monthly_kline_symbol_cap"] = monthly_signal_cap
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("signal tracking failed: %s", exc)
            signal_ingest = {"error": str(exc)}
        payload = {
            "schema_version": 4,
            "generated_at": now_utc().isoformat(),
            "config": config,
            "raw": {"account": raw_account, "market_temperature": market_temp, "rates": rates, "rate_health": rate_health},
            "normalized": {"account": normalized_account},
            "quality": {},
            "risk": portfolio_risk(normalized_account, histories, config),
            "watchlist": watchlist_data,
            "markets": markets,
            "market_score": model,
            "market_backtest": backtest,
            "stock_opportunities": radar_data["stock_opportunities"],
            "options": radar_data["options"],
            "decisions": decision_review({key: value for key, value in quotes_map.items() if value is not None}, normalized_account["executions"]),
            "signal_performance": signal_performance(),
            "signal_ingest": signal_ingest,
            "nav_history": {},
            "lineage": lineage,
            "errors": errors,
        }
        payload["quality"] = data_quality(normalized_account, {"errors": errors})
        if account_fallbacks:
            payload["quality"]["checks"].append({
                "name": "账户数据回退",
                "status": "warn",
                "actual": account_fallbacks,
                "formula": "实时接口失败时沿用最近一次已审计快照，并明确标记时间",
            })
        available_layers = sum(row.get("score") is not None for row in model["components"])
        payload["quality"]["checks"].append({"name": "市场评分层覆盖", "status": "pass" if available_layers == 4 else "warn", "actual": available_layers, "expected": 4, "formula": "估值、利率、趋势、情绪四层均有数据"})
        stale_rates = [key for key, row in rate_health.items() if row["status"] != "pass"]
        payload["quality"]["checks"].append({"name": "利率数据时效", "status": "pass" if not stale_rates else "warn", "actual": rate_health, "formula": "最新值距今不超过两个交易日", "stale": stale_rates})
        payload["quality"]["checks"].append({"name": "期权行情数据", "status": "pass" if payload["options"]["status"] == "ok" else "warn", "actual": payload["options"]["status"], "detail": "；".join(payload["options"].get("limitations", [])), "formula": "实时报价、Greeks 与流动性可取得；查询失败类型分别记录"})
        payload["quality"]["checks"].append({"name": "个股机会数据", "status": "pass" if payload["stock_opportunities"]["status"] == "ok" else "warn", "actual": payload["stock_opportunities"]["status"], "formula": "大笔买入异动、逐笔成交与大单资金分布可取得"})
        if quota_info.get("active"):
            payload["quality"]["checks"].append({
                "name": "历史 K 线配额", "status": "warn", "actual": "exhausted",
                "detail": f"Longbridge 月度历史 K 线标的配额已达上限（301607），信号回填已自动暂停至 {quota_info.get('reset_after')}，避免与持仓风控抢占配额",
                "formula": "长桥 OpenAPI 单月历史 K 线标的数量限制；触发 301607 后自动停用雷达回填直至下月重置",
            })
        elif budget_capped:
            payload["quality"]["checks"].append({
                "name": "历史 K 线配额", "status": "pass", "actual": f"{len(used_signal_symbols)}/{monthly_signal_cap}",
                "detail": f"本月信号回填已使用 {len(used_signal_symbols)}/{monthly_signal_cap} 个标的预算，其余配额已预留给持仓风控与研究",
                "formula": "限制雷达回填的月度唯一标的数，防止耗尽长桥 1000 标的总配额",
            })
        opra_expires = config["options"].get("opra_openapi_expires")
        if opra_expires:
            days_left = (date.fromisoformat(str(opra_expires)) - date.today()).days
            if days_left >= 0:
                payload["quality"]["checks"].append({"name": "OPRA 权限有效期", "status": "warn" if days_left <= 7 else "pass", "actual": f"{opra_expires}（剩余 {days_left} 天）", "formula": "OpenAPI 期权行情权限剩余 > 7 天；到期后期权雷达降级"})
        statuses = [row["status"] for row in payload["quality"]["checks"]]
        payload["quality"]["status"] = "fail" if "fail" in statuses else "warn" if "warn" in statuses else "pass"
        payload["alerts"] = process_alerts(payload, config)
        payload["account_refreshed_at"] = normalized_account.get("data_as_of")
        payload["account_attempted_at"] = started.isoformat()
        payload["sync_summary"] = sync_summary(payload)
        same_account_stage = (
            account_stage.get("nav_record", {}).get("recorded")
            and normalized_account.get("data_as_of") == account_stage["normalized"]["account"].get("data_as_of")
            and normalized_account.get("net_assets") == account_stage["normalized"]["account"].get("net_assets")
        )
        payload["nav_record"] = account_stage["nav_record"] if same_account_stage else record_nav(payload)
        payload["nav_history"] = nav_history(current_account=normalized_account)
        timestamp = now_utc().strftime("%Y%m%dT%H%M%SZ")
        publish_snapshot(payload, "complete", DATA_DIR)
        from alerts import trigger_delivery
        trigger_delivery(config)
        write_json_gz_atomic(DATA_DIR / "snapshots" / f"{timestamp}.json.gz", payload)
        removed = prune_snapshots(config["operations"]["snapshot_retention_days"])
        removed_cache = prune_cache(int(config["operations"].get("cache_retention_days", 14)))
        removed_jobs = prune_jobs(int(config["operations"].get("job_retention_days", 7)))
        finish_run(run_id, "ok" if not errors else "degraded", errors)
        LOGGER.info("refresh complete errors=%d pruned_snapshots=%d pruned_cache=%d pruned_jobs=%d", len(errors), removed, removed_cache, removed_jobs)
        return payload
    except BaseException as exc:
        if run_id is not None:
            finish_run(run_id, "error", [{"module": "refresh", "error": str(exc)}])
        raise
    finally:
        lock_handle.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="刷新 Longbridge 只读投资工作台数据")
    parser.parse_args()
    result = refresh()
    print(json.dumps({"schema_version": result["schema_version"], "generated_at": result["generated_at"], "quality": result["quality"]["status"], "errors": result["errors"]}, ensure_ascii=False, indent=2))
