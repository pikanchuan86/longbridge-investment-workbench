from __future__ import annotations

from collections import defaultdict
from typing import Any

from core import decimal


def quantile(values: list[float], probability: float) -> float | None:
    clean = sorted(value for value in values if value >= 0)
    if not clean:
        return None
    probability = min(1.0, max(0.0, probability))
    position = (len(clean) - 1) * probability
    lower = int(position)
    upper = min(lower + 1, len(clean) - 1)
    weight = position - lower
    return clean[lower] * (1 - weight) + clean[upper] * weight


def anomaly_symbol(counter_id: Any) -> str | None:
    parts = str(counter_id or "").split("/")
    if len(parts) != 3 or parts[1] not in {"US", "HK", "SG", "SH", "SZ"} or not parts[2]:
        return None
    return f"{parts[2]}.{parts[1]}"


def average_daily_turnover(candles: list[dict[str, Any]], lookback_days: int = 20) -> float | None:
    """Average prior-session turnover, excluding the latest possibly incomplete candle."""
    if lookback_days <= 0:
        return None
    completed = candles[:-1] if len(candles) > lookback_days else candles
    values = [value for row in completed[-lookback_days:] if (value := decimal(row.get("turnover"))) is not None and value > 0]
    if not values:
        return None
    return sum(values) / len(values)


def large_trade_analysis(
    trades: list[dict[str, Any]],
    min_notional: float,
    dynamic_percentile: float,
    adv20_turnover: float | None = None,
    adv_ratio: float = 0.0005,
    super_adv_ratio: float = 0.001,
    exceptional_adv_ratio: float = 0.0025,
) -> dict[str, Any]:
    raw_notionals = []
    grouped: dict[tuple[str, float, str], dict[str, Any]] = defaultdict(lambda: {"volume": 0.0, "notional": 0.0})
    for row in trades:
        price = decimal(row.get("price"))
        volume = decimal(row.get("volume"))
        direction = str(row.get("direction") or "").title()
        if price is None or volume is None or price <= 0 or volume <= 0:
            continue
        notional = price * volume
        raw_notionals.append(notional)
        if direction not in {"Up", "Down"}:
            continue
        key = (str(row.get("time") or ""), price, direction)
        grouped[key]["volume"] += volume
        grouped[key]["notional"] += notional

    percentile_notional = quantile(raw_notionals, dynamic_percentile) or 0.0
    adv_threshold = max(0.0, float(adv20_turnover or 0)) * max(0.0, adv_ratio)
    threshold = max(float(min_notional), percentile_notional, adv_threshold)
    super_threshold = max(threshold, max(0.0, float(adv20_turnover or 0)) * max(0.0, super_adv_ratio))
    exceptional_threshold = max(super_threshold, max(0.0, float(adv20_turnover or 0)) * max(0.0, exceptional_adv_ratio))
    large = [
        {"time": key[0], "price": key[1], "direction": key[2], **values}
        for key, values in grouped.items()
        if values["notional"] >= threshold
    ]
    buys = [row for row in large if row["direction"] == "Up"]
    sells = [row for row in large if row["direction"] == "Down"]
    super_buys = [row for row in buys if row["notional"] >= super_threshold] if adv20_turnover is not None else []
    exceptional_buys = [row for row in buys if row["notional"] >= exceptional_threshold] if adv20_turnover is not None else []
    buy_notional = sum(row["notional"] for row in buys)
    sell_notional = sum(row["notional"] for row in sells)
    directional = buy_notional + sell_notional
    return {
        "sample_trades": len(trades),
        "large_notional_threshold": round(threshold, 2),
        "sample_pctl_notional": round(percentile_notional, 2),
        "adv20_turnover": round(adv20_turnover, 2) if adv20_turnover is not None else None,
        "adv_ratio_pct": round(adv_ratio * 100, 4),
        "adv_notional_threshold": round(adv_threshold, 2) if adv20_turnover is not None else None,
        "super_notional_threshold": round(super_threshold, 2) if adv20_turnover is not None else None,
        "exceptional_notional_threshold": round(exceptional_threshold, 2) if adv20_turnover is not None else None,
        "large_buy_count": len(buys),
        "large_sell_count": len(sells),
        "super_large_buy_count": len(super_buys) if adv20_turnover is not None else None,
        "exceptional_large_buy_count": len(exceptional_buys) if adv20_turnover is not None else None,
        "large_buy_notional": round(buy_notional, 2),
        "large_sell_notional": round(sell_notional, 2),
        "large_buy_share_pct": round(buy_notional / directional * 100, 1) if directional else None,
        "latest_large_buy_at": max((row["time"] for row in buys), default=None),
    }


def capital_large_buy_share(capital: dict[str, Any]) -> float | None:
    capital_in = decimal((capital.get("capital_in") or {}).get("large"))
    capital_out = decimal((capital.get("capital_out") or {}).get("large"))
    if capital_in is None or capital_out is None or capital_in + capital_out <= 0:
        return None
    return round(capital_in / (capital_in + capital_out) * 100, 1)


def opportunity_score(anomaly_count: int, trade_analysis: dict[str, Any], capital_share_pct: float | None, change_pct: float | None) -> float:
    verified = int(trade_analysis.get("large_buy_count") or 0)
    dominance = decimal(trade_analysis.get("large_buy_share_pct"))
    score = min(anomaly_count, 2) * 10 + min(verified, 3) * 8
    if dominance is not None:
        score += max(0.0, min(25.0, (dominance - 50) / 30 * 25))
    if capital_share_pct is not None:
        score += max(0.0, min(20.0, (capital_share_pct - 50) / 20 * 20))
    if change_pct is not None:
        score += max(0.0, min(11.0, change_pct / 3 * 11))
    return round(min(100.0, score), 1)


def signal_timestamp(value: Any, naive_timezone: str = "UTC"):
    """Parse a timestamp without interpreting naive provider times as local-machine time."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    if value is None or value == "":
        return None
    try:
        if isinstance(value, (int, float)) or str(value).isdigit():
            number = float(value)
            return datetime.fromtimestamp(number / 1000 if number > 1e11 else number, timezone.utc)
        result = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if result.tzinfo is None:
            result = result.replace(tzinfo=ZoneInfo(naive_timezone))
        return result.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def latest_trade_entry(trades: list[dict[str, Any]], *, now=None, max_age_seconds: int = 900) -> dict[str, Any]:
    """Timestamped last-trade proxy, not a fill or a bid/ask executable quote.

    Verified against longbridge-terminal v0.19.1 src/cli/quote.rs cmd_trades:
    fmt_datetime only drops the offset; SDK commit 7c5154b's Trade::try_from
    constructs timestamps with OffsetDateTime::from_unix_timestamp (UTC).
    https://github.com/longbridge/longbridge-terminal/blob/v0.19.1/src/cli/output.rs
    https://github.com/longbridge/openapi/blob/7c5154bdf76f252107ecea200ed9d24b210ed8af/rust/src/quote/types.rs
    """
    from datetime import datetime, timezone

    current = signal_timestamp(now) or datetime.now(timezone.utc)
    valid = []
    for row in trades:
        stamp = signal_timestamp(row.get("time") or row.get("timestamp"), "UTC")
        price = decimal(row.get("price"))
        if stamp is not None and price is not None and price > 0 and stamp <= current:
            valid.append((stamp, price))
    latest = max(valid, key=lambda item: item[0]) if valid else None
    if latest is None or (current - latest[0]).total_seconds() > max_age_seconds:
        return {"price": None, "quote_at": None, "price_source": "Longbridge trades v0.19.1 UTC",
                "status": "unavailable", "reason": "missing_or_stale_timestamped_trade"}
    return {"price": latest[1], "quote_at": latest[0].isoformat(), "status": "verified",
            "price_source": "Longbridge trades v0.19.1 UTC；最新逐笔成交参考价，非实测成交/可成交报价"}


def forward_return_details(
    candles: list[dict[str, Any]], signal_created_at: str, base_price: float | None,
    horizons: tuple[int, ...] = (1, 5, 20), *, now=None,
    candle_timezone: str = "UTC", market_timezone: str = "America/New_York",
    candle_timestamp_role: str = "session_start",
    price_basis: str = "unadjusted", candle_basis: str = "unadjusted",
) -> dict[str, Any]:
    """Count actual completed daily closes after the observable entry, not refresh dates.

    A preceding bar is required to prove a rolling history response includes the
    signal's start. Never silently label the first remaining bar as forward day 1.
    No exchange-calendar assumptions are made for unavailable future windows.
    """
    from datetime import datetime, time, timedelta, timezone
    from zoneinfo import ZoneInfo

    current = signal_timestamp(now) or datetime.now(timezone.utc)
    start = signal_timestamp(signal_created_at)
    price = decimal(base_price)
    empty = {n: None for n in horizons}
    result = {"returns": empty, "windows": {}, "completed_closes": 0, "latest_evaluated_session": None,
              "basis": "信号交易日之后第 N 个已结束交易日收盘的标的价格变化，不是期权收益"}
    failure = "invalid_entry" if start is None or price is None or price <= 0 else None
    if price_basis != candle_basis:
        failure = "price_basis_mismatch"
    if failure:
        result["windows"] = {str(n): {"status": "unavailable", "reason": failure} for n in horizons}
        return result
    by_session = {}
    entry_day = start.astimezone(ZoneInfo(market_timezone)).date()
    for row in candles:
        timestamp = signal_timestamp(row.get("close_time") or row.get("time") or row.get("timestamp"), candle_timezone)
        close = decimal(row.get("close"))
        # v0.19.1 day timestamps are exchange-midnight in UTC, NOT close timestamps.
        # SDK candlesticks/market.rs sets local Time::MIDNIGHT, then converts to UTC.
        if timestamp is None or timestamp > current or close is None or close <= 0 or row.get("is_confirmed") is False:
            continue
        session_day = timestamp.astimezone(ZoneInfo(market_timezone)).date()
        session = session_day.isoformat()
        if candle_timestamp_role == "session_start":
            close_hour = {"America/New_York": 16, "Asia/Hong_Kong": 16, "Asia/Singapore": 17,
                          "Asia/Shanghai": 15}.get(market_timezone)
            if close_hour is None:
                continue
            # Half sessions wait until normal close conservatively. Actual bars,
            # not weekdays or invented holidays, determine the N-session count.
            effective_close = datetime.combine(session_day, time(close_hour), ZoneInfo(market_timezone)).astimezone(timezone.utc)
            if current < effective_close + timedelta(minutes=15):
                continue
        else:
            effective_close = timestamp
        if session not in by_session or effective_close > by_session[session][0]:
            by_session[session] = (effective_close, close, session)
    ordered = sorted(by_session.values())
    if not ordered or (ordered[0][2] > entry_day.isoformat() if candle_timestamp_role == "session_start" else ordered[0][0] > start):
        reason = "history_start_missing" if ordered else "no_completed_history"
        result["windows"] = {str(n): {"status": "unavailable", "reason": reason} for n in horizons}
        return result
    closes = [row for row in ordered if (row[2] > entry_day.isoformat() if candle_timestamp_role == "session_start" else row[0] > start)]
    result["completed_closes"] = len(closes)
    result["latest_evaluated_session"] = closes[-1][2] if closes else None
    for n in horizons:
        if len(closes) >= n:
            timestamp, close, session = closes[n - 1]
            result["returns"][n] = round((close / price - 1) * 100, 2)
            result["windows"][str(n)] = {"status": "complete", "reason": None, "session": session, "close_at": timestamp.isoformat()}
        else:
            result["windows"][str(n)] = {"status": "pending", "reason": "completed_closes_not_available",
                                           "observed_closes": len(closes), "required_closes": n}
    return result


def forward_returns(candles: list[dict[str, Any]], signal_created_at: str, base_price: float | None,
                    horizons: tuple[int, ...] = (1, 5, 20), **kwargs) -> dict[int, float | None]:
    """Compatibility wrapper; return only verified completed-close windows."""
    return forward_return_details(candles, signal_created_at, base_price, horizons, **kwargs)["returns"]
