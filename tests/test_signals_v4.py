import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from opportunities import forward_return_details, forward_returns, latest_trade_entry
from signal_store import (pending_signal_rows, record_signal_batch, record_signals,
                          signal_performance, update_signal_evaluation)


class SignalStoreV4Test(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "signals.sqlite3"
        self.now = datetime(2026, 10, 2, 19, 51, tzinfo=timezone.utc)
        with self.connect() as db:
            db.execute("""CREATE TABLE signal_history
                (id INTEGER PRIMARY KEY,day TEXT,kind TEXT,symbol TEXT,created_at TEXT,fwd5_pct REAL)""")
            db.execute("INSERT INTO signal_history VALUES(1,'2026-10-04','stock','AAPL.US','2026-10-03T16:08:00+00:00',99)")

    def tearDown(self):
        self.temp.cleanup()

    def connect(self):
        return sqlite3.connect(self.path)

    def row(self, symbol="AAPL.US", **changes):
        result = {"kind": "stock", "symbol": symbol, "signal": "confirmed", "price": 100,
                  "event_at": "2026-10-02T19:49:00+00:00", "quote_at": "2026-10-02T19:50:00+00:00",
                  "observed_at": self.now.isoformat()}
        result.update(changes)
        return result

    def add(self, rows=None, now=None):
        return record_signal_batch("2026-10-03", rows or [self.row()], connect_factory=self.connect, now=now or self.now)

    def query(self, sql):
        with self.connect() as db:
            return db.execute(sql).fetchall()

    def test_exchange_day_not_machine_day_and_event_dedup(self):
        self.assertEqual(self.add()["inserted"], 1)
        self.assertEqual(self.add()["duplicates"], 1)
        data = self.query("SELECT day,event_at,observed_at,quote_at,evaluation_at FROM signal_events_v4")[0]
        self.assertEqual(data[0], "2026-10-02")  # Saturday in China, Friday in New York.
        self.assertNotEqual(data[1], data[2])
        self.assertEqual(data[2], data[4])
        self.assertEqual(record_signals("wrong", [self.row()], connect_factory=self.connect, now=self.now), 0)

    def test_weekend_refresh_cannot_generate_another_signal(self):
        self.add()
        weekend = datetime(2026, 10, 3, 16, 8, tzinfo=timezone.utc)
        result = self.add([self.row(observed_at=weekend.isoformat())], now=weekend)
        self.assertEqual(result["reasons"], {"stale_event": 1})
        self.assertEqual(self.query("SELECT count(*) FROM signal_events_v4")[0][0], 1)

    def test_first_qualifying_event_per_symbol_session_is_the_sample(self):
        self.add()
        result = self.add([self.row(event_at="2026-10-02T19:50:00+00:00", price=101)])
        self.assertEqual(result["duplicates"], 1)
        self.assertEqual(self.query("SELECT price FROM signal_events_v4")[0][0], 100)

    def test_missing_quote_is_not_replaced_with_fetch_time(self):
        result = self.add([self.row(quote_at=None)])
        self.assertEqual(result["reasons"], {"missing_quote_time": 1})
        self.assertEqual(self.query("SELECT count(*) FROM signal_events_v4")[0][0], 0)
        self.assertEqual(self.add()["inserted"], 1)  # A rejection cannot block a later valid sample.

    def test_future_and_stale_quote_rejected(self):
        future = self.row(quote_at="2026-10-02T21:00:00+00:00")
        old = self.row("MSFT.US", quote_at="2026-10-02T18:00:00+00:00")
        self.assertEqual(self.add([future, old])["rejected"], 2)

    def test_legacy_is_audited_not_deleted_or_used_as_performance(self):
        perf = signal_performance(connect_factory=self.connect, now=self.now)
        self.assertEqual(perf["audit"]["legacy_unverified"], 1)
        self.assertEqual(perf["stock"]["total"], 0)
        self.assertEqual(self.query("SELECT fwd5_pct FROM signal_history"), [(99.0,)])
        self.assertEqual(self.query("SELECT status FROM signal_legacy_audit"), [("legacy_unverified",)])

    def test_queue_leasing_and_round_robin_prevent_starvation(self):
        self.add([self.row(f"S{n}.US") for n in range(18)])
        first = pending_signal_rows(connect_factory=self.connect, now=self.now)
        second = pending_signal_rows(connect_factory=self.connect, now=self.now)
        self.assertEqual(len(first), 8)
        self.assertEqual(len(second), 8)
        self.assertTrue(set(row["symbol"] for row in first).isdisjoint(row["symbol"] for row in second))
        after_lease = pending_signal_rows(connect_factory=self.connect, now=self.now + timedelta(minutes=6))
        self.assertEqual([row["symbol"] for row in after_lease][:2], ["S8.US", "S9.US"])

    def test_no_history_backs_off_without_deleting_sample(self):
        self.add()
        row = pending_signal_rows(connect_factory=self.connect, now=self.now)[0]
        result = update_signal_evaluation(row["id"], [], connect_factory=self.connect, now=self.now, error="fixture error")
        self.assertFalse(result["completed"])
        self.assertEqual(result["windows"]["5"]["status"], "unavailable")
        self.assertEqual(pending_signal_rows(connect_factory=self.connect, now=self.now + timedelta(minutes=6)), [])
        self.assertEqual(len(pending_signal_rows(connect_factory=self.connect, now=self.now + timedelta(hours=3))), 1)

    def test_evaluation_freezes_returns_and_reports_coverage(self):
        self.add()
        row = pending_signal_rows(connect_factory=self.connect, now=self.now)[0]
        candles = [{"time": "2026-10-02 04:00:00", "close": 98},
                   {"time": "2026-10-05 04:00:00", "close": 110}]
        later = self.now + timedelta(days=4)
        result = update_signal_evaluation(row["id"], candles, connect_factory=self.connect, now=later)
        self.assertEqual(result["returns"][1], 10)
        candles[-1]["close"] = 999
        result = update_signal_evaluation(row["id"], candles, connect_factory=self.connect, now=later)
        self.assertEqual(result["returns"][1], 10)
        perf = signal_performance(connect_factory=self.connect, now=later)
        self.assertEqual(perf["stock"]["windows"]["1"]["coverage_pct"], 100)
        self.assertEqual(perf["stock"]["latest_evaluated_session"], "2026-10-05")
        self.assertIsNone(perf["stock"]["by_signal"]["confirmed"]["win5_rate_pct"])

    def test_many_contracts_do_not_consume_other_symbols_row_budget(self):
        rows = [self.row("AAPL.US", kind="tenbagger", contract=f"C{n}") for n in range(30)]
        rows.append(self.row("MSFT.US"))
        self.add(rows)
        pending = pending_signal_rows(connect_factory=self.connect, now=self.now, limit_symbols=2, limit_records=10)
        self.assertEqual(sum(row["symbol"] == "AAPL.US" for row in pending), 5)
        self.assertEqual(sum(row["symbol"] == "MSFT.US" for row in pending), 1)

    def test_completed_windows_leave_queue_and_low_coverage_hides_headline(self):
        self.add([self.row(f"S{n}.US") for n in range(20)])
        # Fixture-only direct state represents fully evaluated samples; no broker data.
        with self.connect() as db:
            db.execute("UPDATE signal_events_v4 SET fwd1_pct=1,fwd5_pct=2,fwd20_pct=3,completed=1 WHERE id<=15")
        perf = signal_performance(connect_factory=self.connect, now=self.now)
        bucket = perf["stock"]["by_signal"]["confirmed"]
        self.assertEqual(bucket["fwd5_coverage_pct"], 75)
        self.assertFalse(bucket["performance_reliable"])
        self.assertIsNone(bucket["win5_rate_pct"])
        self.assertEqual(bucket["sample_win5_rate_pct"], 100)
        pending = pending_signal_rows(connect_factory=self.connect, now=self.now)
        self.assertEqual(len(pending), 5)
        self.assertTrue(all(row["id"] > 15 for row in pending))

    def test_tail_statistics_include_losses_without_filtering_negative_values(self):
        self.add([self.row(f"S{n}.US") for n in range(5)])
        with self.connect() as db:
            db.executemany("UPDATE signal_events_v4 SET fwd5_pct=? WHERE id=?", [(value, n + 1) for n, value in enumerate([-20, -10, 0, 10, 20])])
        bucket = signal_performance(connect_factory=self.connect, now=self.now)["stock"]["by_signal"]["confirmed"]
        self.assertEqual(bucket["sample_median_fwd5_pct"], 0)
        self.assertEqual(bucket["sample_p10_fwd5_pct"], -16)
        self.assertEqual(bucket["sample_worst_fwd5_pct"], -20)

    def test_timestamped_entry_price_separate_from_display_price(self):
        self.add([self.row(price=900, entry_price=100, entry_at="2026-10-02T19:50:00Z", quote_at=None)])
        self.assertEqual(self.query("SELECT price FROM signal_events_v4")[0][0], 100)

    def test_benchmark_and_cost_are_explicit_not_imputed(self):
        self.add()
        row = pending_signal_rows(connect_factory=self.connect, now=self.now)[0]
        candles = [{"time": "2026-10-02 04:00:00", "close": 100}] + [
            {"time": f"2026-10-{day:02d} 04:00:00", "close": 110} for day in range(5, 10)]
        benchmark = [{**item, "close": 204} for item in candles]
        later = datetime(2026, 10, 9, 23, tzinfo=timezone.utc)
        missing = update_signal_evaluation(row["id"], candles, benchmark_candles=benchmark, connect_factory=self.connect, now=later)
        self.assertEqual(missing["returns"][5], 10)
        self.assertIsNone(missing["benchmark_fwd5_pct"])
        self.assertIsNone(missing["net_fwd5_pct"])
        evaluated = update_signal_evaluation(row["id"], candles, benchmark_candles=benchmark,
            benchmark_entry_price=200, benchmark_entry_at="2026-10-02T19:50:00Z", roundtrip_cost_bps=25,
            connect_factory=self.connect, now=later)
        self.assertEqual(evaluated["benchmark_fwd5_pct"], 2)
        self.assertEqual(evaluated["benchmark_excess5_pct"], 8)
        self.assertEqual(evaluated["net_fwd5_pct"], 9.75)
        self.assertEqual(evaluated["comparison_status"]["cost"], "assumed_not_measured")

    def test_benchmark_same_day_close_cannot_be_entry(self):
        self.add([self.row(benchmark_entry_price=200, benchmark_entry_at="2026-10-02T20:00:00Z")])
        self.assertIsNone(self.query("SELECT benchmark_entry_price FROM signal_events_v4")[0][0])


class ForwardReturnV4Test(unittest.TestCase):
    def setUp(self):
        self.start = "2026-07-20T14:00:00+00:00"
        self.now = "2026-07-23T22:00:00+00:00"

    def test_sort_dedup_future_and_unconfirmed_bars(self):
        candles = [
            {"time": "2026-07-22T20:00:00Z", "close": 130},
            {"time": "2026-07-17T20:00:00Z", "close": 99},
            {"time": "2026-07-20T20:00:00Z", "close": 110},
            {"time": "2026-07-20T20:00:00Z", "close": 110},
            {"time": "2026-07-21T20:00:00Z", "close": 120},
            {"time": "2026-07-23T20:00:00Z", "close": 140, "is_confirmed": False},
            {"time": "2026-07-24T20:00:00Z", "close": 150},
        ]
        result = forward_return_details(candles, self.start, 100, (1, 2, 3, 4), now=self.now)
        self.assertEqual(result["returns"], {1: 20, 2: 30, 3: None, 4: None})
        self.assertEqual(result["windows"]["4"]["status"], "pending")

    def test_truncated_rolling_window_does_not_relabel_later_close_day_one(self):
        result = forward_return_details([{"time": "2026-07-22T20:00:00Z", "close": 130}], self.start, 100, now=self.now)
        self.assertIsNone(result["returns"][1])
        self.assertEqual(result["windows"]["1"]["reason"], "history_start_missing")

    def test_timezone_aware_timestamps_not_shifted_twice(self):
        candles = [{"time": "2026-07-20 04:00:00", "close": 99},
                   {"time": "2026-07-21T12:00:00+08:00", "close": 110}]
        self.assertEqual(forward_returns(candles, self.start, 100, now=self.now)[1], 10)

    def test_daily_midnight_stamp_is_not_a_completed_close(self):
        candles = [{"time": "2026-07-20 04:00:00", "close": 100},
                   {"time": "2026-07-21 04:00:00", "close": 110}]
        midday = forward_returns(candles, self.start, 100, now="2026-07-21T17:00:00Z")
        self.assertIsNone(midday[1])
        finished = forward_returns(candles, self.start, 100, now="2026-07-21T20:16:00Z")
        self.assertEqual(finished[1], 10)

    def test_new_york_dst_changes_close_utc_hour(self):
        candles = [{"time": "2026-10-30 04:00:00", "close": 100},
                   {"time": "2026-11-02 05:00:00", "close": 110}]
        self.assertIsNone(forward_returns(candles, "2026-10-30T19:00:00Z", 100, now="2026-11-02T20:30:00Z")[1])
        self.assertEqual(forward_returns(candles, "2026-10-30T19:00:00Z", 100, now="2026-11-02T21:16:00Z")[1], 10)

    def test_latest_trade_entry_is_verified_utc_not_local_machine_timezone(self):
        result = latest_trade_entry([
            {"time": "2026-10-02 19:50:00", "price": "101"},
            {"time": "2026-10-02 20:50:00", "price": "999"},
            {"time": "2026-10-02 19:50:01", "price": "-1"},
        ], now="2026-10-02T19:51:00Z")
        self.assertEqual(result["price"], 101)
        self.assertEqual(result["quote_at"], "2026-10-02T19:50:00+00:00")
        self.assertIsNone(latest_trade_entry([{"time": "2026-10-02 19:50:00", "price": 101}], now="2026-10-04T12:00:00Z")["price"])

    def test_adjusted_history_must_not_compare_with_unadjusted_entry(self):
        result = forward_return_details([], self.start, 100, now=self.now, candle_basis="forward")
        self.assertEqual(result["windows"]["1"]["reason"], "price_basis_mismatch")

    def test_missing_price_and_malformed_time_are_unavailable(self):
        result = forward_return_details([], "bad time", 100, now=self.now)
        self.assertEqual(result["windows"]["1"]["reason"], "invalid_entry")
        self.assertEqual(forward_returns([], self.start, None), {1: None, 5: None, 20: None})


if __name__ == "__main__":
    unittest.main()
