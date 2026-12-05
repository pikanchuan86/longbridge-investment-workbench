"""Auditable signal samples. Legacy records are retained, never silently repaired.

All public functions accept ``connect_factory`` for isolated fixtures. Production
uses storage.connect lazily, so storage may delegate its compatibility API here.
"""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from datetime import timedelta
from typing import Any
from zoneinfo import ZoneInfo

from core import decimal, now_utc
from opportunities import forward_return_details, signal_timestamp


SCHEMA = """
CREATE TABLE IF NOT EXISTS signal_events_v4 (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  day TEXT NOT NULL, kind TEXT NOT NULL, symbol TEXT NOT NULL,
  contract TEXT NOT NULL DEFAULT '', signal TEXT NOT NULL,
  score REAL, option_right TEXT, price REAL NOT NULL,
  created_at TEXT NOT NULL, event_at TEXT NOT NULL, observed_at TEXT NOT NULL,
  quote_at TEXT NOT NULL, evaluation_at TEXT NOT NULL, event_key TEXT NOT NULL UNIQUE,
  market_timezone TEXT NOT NULL, price_basis TEXT NOT NULL DEFAULT 'unadjusted',
  validity_status TEXT NOT NULL DEFAULT 'verified',
  fwd1_pct REAL, fwd5_pct REAL, fwd20_pct REAL,
  windows_json TEXT NOT NULL DEFAULT '{}', latest_evaluated_session TEXT,
  last_attempt_at TEXT, next_attempt_at TEXT, attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT, completed INTEGER NOT NULL DEFAULT 0,
  entry_price_source TEXT, benchmark_entry_price REAL, benchmark_entry_at TEXT,
  benchmark_symbol TEXT, benchmark_fwd5_pct REAL, benchmark_excess5_pct REAL,
  roundtrip_cost_bps REAL, net_fwd5_pct REAL, comparison_status_json TEXT NOT NULL DEFAULT '{}',
  UNIQUE(day,kind,symbol,contract)
);
CREATE INDEX IF NOT EXISTS idx_signal_v4_pending ON signal_events_v4(completed,next_attempt_at,last_attempt_at);
CREATE TABLE IF NOT EXISTS signal_legacy_audit (
  legacy_id INTEGER PRIMARY KEY, status TEXT NOT NULL, reason TEXT NOT NULL,
  audited_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS signal_ingest_audit (
  event_key TEXT NOT NULL, reason TEXT NOT NULL, symbol TEXT, event_at TEXT,
  first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
  PRIMARY KEY(event_key, reason)
);
"""


def _clock(now=None):
    return signal_timestamp(now) or now_utc()


@contextmanager
def _database(connect_factory=None, now=None):
    if connect_factory is None:
        from storage import connect
        connect_factory = connect
    db = connect_factory()
    import sqlite3
    db.row_factory = sqlite3.Row
    try:
        with db:
            db.executescript(SCHEMA)
            columns = {row[1] for row in db.execute("PRAGMA table_info(signal_events_v4)")}
            extra_columns = {"entry_price_source": "TEXT", "benchmark_entry_price": "REAL", "benchmark_entry_at": "TEXT",
                             "benchmark_symbol": "TEXT", "benchmark_fwd5_pct": "REAL", "benchmark_excess5_pct": "REAL",
                             "roundtrip_cost_bps": "REAL", "net_fwd5_pct": "REAL", "comparison_status_json": "TEXT NOT NULL DEFAULT '{}'"}
            for name, definition in extra_columns.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE signal_events_v4 ADD COLUMN {name} {definition}")
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='signal_history' AND type='table'").fetchone():
                db.execute(
                    """INSERT OR IGNORE INTO signal_legacy_audit(legacy_id,status,reason,audited_at)
                       SELECT id,'legacy_unverified','缺少原始事件时间和报价时间，可能跨日重复；不纳入有效性统计',?
                       FROM signal_history""", (_clock(now).isoformat(),))
            yield db
    finally:
        db.close()


def market_timezone(symbol: str) -> str:
    market = symbol.rsplit(".", 1)[-1].upper()
    return {"US": "America/New_York", "HK": "Asia/Hong_Kong", "SG": "Asia/Singapore",
            "SH": "Asia/Shanghai", "SZ": "Asia/Shanghai"}.get(market, "UTC")


def record_signal_batch(day: str, rows: list[dict[str, Any]], *, connect_factory=None, now=None,
                        max_event_age_seconds: int = 3600, max_quote_age_seconds: int = 900) -> dict[str, Any]:
    """Store first observable sample per exchange session, with cross-day event dedup.

    ``day`` is accepted for old callers but is NOT the sample day. Event time must
    come from the provider and quote_at must be a quote timestamp, never fetch time.
    Quote-based performance starts at first observation, not retroactively at event.
    Invalid rows are preserved in an audit table but never become performance samples.
    """
    current = _clock(now)
    report = {"inserted": 0, "duplicates": 0, "rejected": 0, "reasons": {}}
    with _database(connect_factory, current) as db:
        for row in rows:
            symbol, kind, contract = str(row.get("symbol") or ""), str(row.get("kind") or "stock"), str(row.get("contract") or "")
            event = signal_timestamp(row.get("event_at") or row.get("latest_event_at"))
            observed = signal_timestamp(row.get("observed_at") or row.get("captured_at")) or current
            quote = signal_timestamp(row.get("entry_at") or row.get("quote_at"))
            price = decimal(row.get("entry_price") if row.get("entry_price") is not None else row.get("price"))
            zone = market_timezone(symbol)
            day_at_market = event.astimezone(ZoneInfo(zone)).date() if event else None
            # Include the originating event, not mutable scores or refresh times.
            identity = [kind, symbol, contract, event.isoformat() if event else str(row.get("event_at") or "missing")]
            event_key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
            reason = None
            if not symbol or event is None:
                reason = "missing_event_time"
            elif quote is None:
                reason = "missing_quote_time"
            elif price is None or price <= 0:
                reason = "invalid_price"
            elif observed > current + timedelta(seconds=60) or event > observed + timedelta(seconds=60) or quote > observed + timedelta(seconds=60):
                reason = "future_timestamp"
            elif (observed - event).total_seconds() > max_event_age_seconds:
                reason = "stale_event"
            elif (observed - quote).total_seconds() > max_quote_age_seconds or quote < event - timedelta(seconds=60):
                reason = "stale_or_pre_event_quote"
            elif zone != "UTC" and day_at_market.weekday() >= 5:
                reason = "event_outside_weekday_session"
            if reason:
                report["rejected"] += 1
                report["reasons"][reason] = report["reasons"].get(reason, 0) + 1
                db.execute("""INSERT INTO signal_ingest_audit(event_key,reason,symbol,event_at,first_seen_at,last_seen_at)
                              VALUES(?,?,?,?,?,?) ON CONFLICT(event_key,reason) DO UPDATE SET last_seen_at=excluded.last_seen_at""",
                           (event_key, reason, symbol, event.isoformat() if event else None, current.isoformat(), current.isoformat()))
                continue
            entry = max(observed, quote, event)
            benchmark_price = decimal(row.get("benchmark_entry_price"))
            benchmark_at = signal_timestamp(row.get("benchmark_entry_at"))
            if benchmark_price is None or benchmark_price <= 0 or benchmark_at is None or abs((benchmark_at - quote).total_seconds()) > 60 or benchmark_at > observed:
                benchmark_price, benchmark_at = None, None
            cost_bps = decimal(row.get("roundtrip_cost_bps"))
            if cost_bps is not None and not 0 <= cost_bps <= 10000:
                cost_bps = None
            cursor = db.execute("""INSERT OR IGNORE INTO signal_events_v4
                (day,kind,symbol,contract,signal,score,option_right,price,created_at,event_at,observed_at,quote_at,
                 evaluation_at,event_key,market_timezone,price_basis,entry_price_source,benchmark_entry_price,
                 benchmark_entry_at,benchmark_symbol,roundtrip_cost_bps)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (day_at_market.isoformat(), kind, symbol, contract, str(row.get("signal") or "watch"),
                 decimal(row.get("score")), row.get("option_right"), price, observed.isoformat(), event.isoformat(),
                 observed.isoformat(), quote.isoformat(), entry.isoformat(), event_key, zone, row.get("price_basis") or "unadjusted",
                 row.get("entry_price_source") or row.get("price_source"), benchmark_price,
                 benchmark_at.isoformat() if benchmark_at else None, row.get("benchmark_symbol") or "SPY.US", cost_bps))
            report["inserted" if cursor.rowcount else "duplicates"] += 1
    return report


def record_signals(day: str, rows: list[dict[str, Any]], **kwargs) -> int:
    return record_signal_batch(day, rows, **kwargs)["inserted"]


def pending_signal_rows(before_day: str | None = None, *, connect_factory=None, now=None,
                        limit_symbols: int = 8, limit_records: int = 500) -> list[dict[str, Any]]:
    """Fair queue with a short lease; actual completed bars determine maturity.

    Legacy before_day is intentionally not used: a local midnight is not a market
    close. Leasing selection also prevents a failed fetch from monopolizing slots.
    """
    current = _clock(now)
    with _database(connect_factory, current) as db:
        symbols = [row[0] for row in db.execute("""SELECT symbol FROM signal_events_v4
            WHERE completed=0 AND validity_status='verified' AND (next_attempt_at IS NULL OR next_attempt_at<=?)
            AND evaluation_at<=? GROUP BY symbol
            ORDER BY MIN(CASE WHEN signal='confirmed' THEN 0 ELSE 1 END), MIN(COALESCE(last_attempt_at,'')), MIN(observed_at), symbol LIMIT ?""",
            (current.isoformat(), current.isoformat(), max(1, int(limit_symbols))))]
        if not symbols:
            return []
        # Bound per symbol too: many option contracts on one underlying must not
        # consume every row in an otherwise fair eight-symbol batch.
        per_symbol = max(1, int(limit_records) // len(symbols))
        rows = []
        for symbol in symbols:
            rows.extend(dict(row) for row in db.execute("""SELECT * FROM signal_events_v4 WHERE symbol=?
                AND completed=0 AND validity_status='verified' AND (next_attempt_at IS NULL OR next_attempt_at<=?)
                AND evaluation_at<=? ORDER BY COALESCE(last_attempt_at,''),observed_at,id LIMIT ?""",
                (symbol, current.isoformat(), current.isoformat(), per_symbol)))
        db.executemany("UPDATE signal_events_v4 SET last_attempt_at=?,next_attempt_at=? WHERE id=?",
                       [(current.isoformat(), (current + timedelta(minutes=5)).isoformat(), row["id"]) for row in rows])
        return rows


def update_signal_evaluation(row_id: int, candles: list[dict[str, Any]], *, connect_factory=None, now=None,
                             candle_timezone: str = "UTC", candle_basis: str = "unadjusted",
                             candle_timestamp_role: str = "session_start",
                             benchmark_candles: list[dict[str, Any]] | None = None,
                             benchmark_entry_price: float | None = None, benchmark_entry_at: str | None = None,
                             roundtrip_cost_bps: float | None = None,
                             error: str | None = None) -> dict[str, Any]:
    current = _clock(now)
    with _database(connect_factory, current) as db:
        found = db.execute("SELECT * FROM signal_events_v4 WHERE id=?", (row_id,)).fetchone()
        if found is None:
            raise ValueError("信号样本不存在（旧样本只保留审计，不回填）")
        row = dict(found)
        details = forward_return_details(candles, row["evaluation_at"], row["price"], now=current,
                                         candle_timezone=candle_timezone, market_timezone=row["market_timezone"],
                                         candle_timestamp_role=candle_timestamp_role,
                                         price_basis=row["price_basis"], candle_basis=candle_basis)
        old_windows = json.loads(row["windows_json"])
        # Freeze each verified Nth close once recorded; rolling history must not
        # overwrite an earlier day-1/5 return with a later available bar.
        merged = dict(details["windows"])
        values = {}
        progress = False
        for horizon in (1, 5, 20):
            old = row[f"fwd{horizon}_pct"]
            values[horizon] = old if old is not None else details["returns"].get(horizon)
            if old is not None:
                merged[str(horizon)] = old_windows.get(str(horizon), {"status": "complete", "reason": None})
            elif values[horizon] is not None:
                progress = True
            elif error:
                merged[str(horizon)] = {"status": "unavailable", "reason": "provider_error"}
        complete = all(value is not None for value in values.values())
        attempts = 0 if progress else row["attempts"] + 1
        # Unresolved/dead symbols remain visible but cannot starve recent samples.
        delay_hours = min(168, 2 ** min(attempts, 8))
        reasons = sorted({item.get("reason") for item in merged.values() if item.get("reason")})
        next_attempt = None if complete else (current + timedelta(hours=delay_hours)).isoformat()
        benchmark_price = decimal(benchmark_entry_price if benchmark_entry_price is not None else row.get("benchmark_entry_price"))
        benchmark_at = signal_timestamp(benchmark_entry_at or row.get("benchmark_entry_at"))
        entry_quote = signal_timestamp(row["quote_at"])
        observed = signal_timestamp(row["observed_at"])
        comparison = {"benchmark": "missing_entry_price", "cost": "not_configured", "cost_basis": "显式假设，不是实测费用/滑点"}
        benchmark_return, excess = row.get("benchmark_fwd5_pct"), row.get("benchmark_excess5_pct")
        if benchmark_price is not None and benchmark_price > 0 and benchmark_at is not None and abs((benchmark_at - entry_quote).total_seconds()) <= 60 and benchmark_at <= observed:
            comparison["benchmark"] = "missing_matching_completed_history"
            if benchmark_candles is not None:
                benchmark = forward_return_details(benchmark_candles, row["evaluation_at"], benchmark_price, now=current,
                    candle_timezone=candle_timezone, market_timezone=row["market_timezone"],
                    candle_timestamp_role=candle_timestamp_role, candle_basis=candle_basis, price_basis=row["price_basis"])
                asset_session = merged.get("5", {}).get("session")
                benchmark_session = benchmark["windows"].get("5", {}).get("session")
                if values[5] is not None and benchmark["returns"].get(5) is not None and asset_session == benchmark_session:
                    if benchmark_return is None:
                        benchmark_return = benchmark["returns"][5]
                        excess = round(values[5] - benchmark_return, 2)
                    comparison["benchmark"] = "available"
        else:
            benchmark_price, benchmark_at = None, None
        if benchmark_return is not None:
            comparison["benchmark"] = "available"
        cost = decimal(roundtrip_cost_bps if roundtrip_cost_bps is not None else row.get("roundtrip_cost_bps"))
        net_return = None
        if cost is not None and 0 <= cost <= 10000:
            comparison["cost"] = "assumed_not_measured"
            direction = -1 if str(row.get("option_right")).upper() in ("P", "PUT") else 1
            net_return = round(direction * values[5] - cost / 100, 2) if values[5] is not None else None
        else:
            cost = None
        db.execute("""UPDATE signal_events_v4 SET fwd1_pct=?,fwd5_pct=?,fwd20_pct=?,windows_json=?,
            latest_evaluated_session=?,last_attempt_at=?,next_attempt_at=?,attempts=?,last_error=?,completed=?,
            benchmark_entry_price=?,benchmark_entry_at=?,benchmark_fwd5_pct=?,benchmark_excess5_pct=?,
            roundtrip_cost_bps=?,net_fwd5_pct=?,comparison_status_json=? WHERE id=?""",
            (values[1], values[5], values[20], json.dumps(merged, ensure_ascii=False),
             details.get("latest_evaluated_session") or row.get("latest_evaluated_session"), current.isoformat(), next_attempt,
             attempts, error or ",".join(reasons) or None, int(complete), benchmark_price,
             benchmark_at.isoformat() if benchmark_at else None, benchmark_return, excess, cost, net_return,
             json.dumps(comparison, ensure_ascii=False), row_id))
        return {**details, "returns": values, "windows": merged, "completed": complete, "next_attempt_at": next_attempt,
                "benchmark_fwd5_pct": benchmark_return, "benchmark_excess5_pct": excess,
                "net_fwd5_pct": net_return, "comparison_status": comparison}


def defer_signal_evaluations(row_ids: list[int], next_attempt_at: str, reason: str, *, connect_factory=None, now=None) -> int:
    """Defer pending signal evaluations without burning retry attempts (e.g. monthly kline quota)."""
    if not row_ids:
        return 0
    current = _clock(now)
    with _database(connect_factory, current) as db:
        db.executemany(
            "UPDATE signal_events_v4 SET last_attempt_at=?, next_attempt_at=?, last_error=? WHERE id=? AND completed=0",
            [(current.isoformat(), next_attempt_at, reason, row_id) for row_id in row_ids],
        )
        return len(row_ids)


def update_signal_returns(row_id: int, fwd1: float | None, fwd5: float | None, fwd20: float | None,
                          *, connect_factory=None, now=None) -> None:
    """Compatibility only; integration should use update_signal_evaluation instead."""
    current = _clock(now)
    with _database(connect_factory, current) as db:
        db.execute("""UPDATE signal_events_v4 SET fwd1_pct=COALESCE(fwd1_pct,?),fwd5_pct=COALESCE(fwd5_pct,?),
            fwd20_pct=COALESCE(fwd20_pct,?),last_attempt_at=?,next_attempt_at=? WHERE id=?""",
            (fwd1, fwd5, fwd20, current.isoformat(), (current + timedelta(hours=2)).isoformat(), row_id))
        db.execute("UPDATE signal_events_v4 SET completed=1,next_attempt_at=NULL WHERE id=? AND fwd1_pct IS NOT NULL AND fwd5_pct IS NOT NULL AND fwd20_pct IS NOT NULL", (row_id,))


def _distribution(values: list[float]) -> dict[str, Any]:
    values = sorted(values)
    def percentile(probability):
        position = (len(values) - 1) * probability
        lower = int(position)
        upper = min(lower + 1, len(values) - 1)
        return round(values[lower] + (values[upper] - values[lower]) * (position - lower), 2)
    return {"samples": len(values), "median_pct": percentile(.5) if values else None,
            "p10_pct": percentile(.1) if values else None, "worst_pct": values[0] if values else None,
            "method": "线性插值分位数；仅已回填子样本，不代表总体/未来尾部"}


def signal_performance(*, connect_factory=None, now=None) -> dict[str, Any]:
    current = _clock(now)
    with _database(connect_factory, current) as db:
        rows = [dict(row) for row in db.execute("SELECT * FROM signal_events_v4 WHERE validity_status='verified'")]
        legacy = int(db.execute("SELECT count(*) FROM signal_legacy_audit").fetchone()[0])
        legacy_by_kind = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='signal_history' AND type='table'").fetchone():
            legacy_by_kind = {row[0]: row[1] for row in db.execute("""SELECT h.kind,count(*) FROM signal_history h
                JOIN signal_legacy_audit a ON h.id=a.legacy_id GROUP BY h.kind""")}
        rejected = {row[0]: row[1] for row in db.execute("SELECT reason,count(*) FROM signal_ingest_audit GROUP BY reason")}
    result = {"audit": {"version": 4, "legacy_unverified": legacy, "rejected_events": sum(rejected.values()),
                         "rejection_reasons": rejected, "legacy_note": "旧样本保留审计；事件/报价时间无法复核，已排除胜率统计",
                         "as_of": current.isoformat()}}
    for kind in ("stock", "tenbagger"):
        subset = [row for row in rows if row["kind"] == kind]
        buckets = {}
        for signal in sorted({row["signal"] for row in subset}):
            group = [row for row in subset if row["signal"] == signal]
            fwd5 = [(-1 if str(row.get("option_right")).upper() in ("P", "PUT") else 1) * row["fwd5_pct"]
                    for row in group if row["fwd5_pct"] is not None]
            coverage = round(len(fwd5) / len(group) * 100, 1)
            distribution = _distribution(fwd5)
            excess = [(-1 if str(row.get("option_right")).upper() in ("P", "PUT") else 1) * row["benchmark_excess5_pct"]
                      for row in group if row.get("benchmark_excess5_pct") is not None]
            net = [row["net_fwd5_pct"] for row in group if row.get("net_fwd5_pct") is not None]
            # Do not headline a stale/selective subset as current strategy performance.
            reliable = len(fwd5) >= 20 and coverage >= 80
            buckets[signal] = {"count": len(group), "fwd5_samples": len(fwd5), "fwd5_coverage_pct": coverage,
                               "performance_reliable": reliable,
                               "avg_fwd5_pct": round(sum(fwd5) / len(fwd5), 2) if reliable else None,
                               "win5_rate_pct": round(sum(value > 0 for value in fwd5) / len(fwd5) * 100, 1) if reliable else None,
                               "sample_avg_fwd5_pct": round(sum(fwd5) / len(fwd5), 2) if fwd5 else None,
                               "sample_win5_rate_pct": round(sum(value > 0 for value in fwd5) / len(fwd5) * 100, 1) if fwd5 else None,
                               "sample_median_fwd5_pct": distribution["median_pct"],
                               "sample_p10_fwd5_pct": distribution["p10_pct"],
                               "sample_worst_fwd5_pct": distribution["worst_pct"],
                               "sample_fwd5_distribution": distribution,
                               "benchmark": {"symbol": "SPY.US", "matched_samples": len(excess),
                                             "avg_excess5_pct": round(sum(excess) / len(excess), 2) if excess else None,
                                             "distribution": _distribution(excess),
                                             "status": "matched_samples_only" if excess else "missing_synchronized_entry_or_history",
                                             "basis": "需真实同期基准入场价；不得用当日收盘回填入场价"},
                               "cost_adjusted": {"samples": len(net), "avg_net5_pct": round(sum(net) / len(net), 2) if net else None,
                                                 "distribution": _distribution(net),
                                                 "roundtrip_cost_bps_values": sorted({row["roundtrip_cost_bps"] for row in group if row.get("roundtrip_cost_bps") is not None}),
                                                 "status": "explicit_assumption_not_measured" if net else "not_configured_or_not_matured"}}
        windows = {}
        for horizon in (1, 5, 20):
            completed = sum(row[f"fwd{horizon}_pct"] is not None for row in subset)
            unavailable = sum(json.loads(row["windows_json"]).get(str(horizon), {}).get("status") == "unavailable" for row in subset)
            windows[str(horizon)] = {"complete": completed, "unavailable": unavailable,
                                     "pending_or_not_checked": len(subset) - completed - unavailable,
                                     "coverage_pct": round(completed / len(subset) * 100, 1) if subset else None}
        result[kind] = {"total": len(subset), "by_signal": buckets, "windows": windows,
                        "latest_evaluated_session": max((row["latest_evaluated_session"] for row in subset if row["latest_evaluated_session"]), default=None),
                        "latest_signal_day": max((row["day"] for row in subset), default=None),
                        "legacy_excluded": legacy_by_kind.get(kind, 0),
                        "limitations": ["仅统计事件与报价时间可验证的新样本；历史样本没有删除",
                                        "信号交易日之后第 N 个已结束交易日的标的变动，不是期权收益；Put按方向修正，覆盖率包含待成熟窗口",
                                        "日线UTC时间为交易日零点标记；按市场本地正常收盘+15分钟保守确认，半日市也等待正常收盘时间",
                                        "基准必须有同期实测入场价；费用仅接受显式往返bps假设，不表示实际成交/滑点成本",
                                        "有效 5 收盘样本少于 20 或覆盖不足 80% 时不展示总体胜率"]}
    return result
