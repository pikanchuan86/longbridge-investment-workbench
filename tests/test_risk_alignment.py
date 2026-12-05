"""Offline regressions for Beta's trading-session return intervals."""
import copy
import math
import random
import sys
import unittest
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import risk


CONFIG = {"risk_clusters": {}, "stress_scenarios": [], "risk": {
    "position_warning_pct": 20, "cluster_warning_pct": 40, "cash_floor_pct": 10,
    "margin_buffer_warning_pct": 25, "option_expiry_warning_days": 30}}


def sessions(count=41, start=date(2026, 6, 1), holidays=()):
    result = []
    day = start
    while len(result) < count:
        if day.weekday() < 5 and day not in holidays:
            result.append(day)
        day += timedelta(days=1)
    return result


def history(days, factor=1.0, intercept=0.0, zone="America/New_York"):
    """Known affine returns, encoded as the CLI's naive UTC daily timestamps."""
    close = 100.0
    rows = []
    for i, day in enumerate(days):
        if i:
            market_return = (((i * 17) % 43) - 21) / 1000
            close *= 1 + factor * market_return + intercept
        stamp = datetime.combine(day, time(), ZoneInfo(zone)).astimezone(timezone.utc)
        rows.append({"time": stamp.strftime("%Y-%m-%d %H:%M:%S"), "close": close})
    return rows


def metric(asset, benchmark, symbol="TEST.US"):
    account = {"net_assets": 1000, "cash": 200, "positions": [{
        "symbol": symbol, "asset_type": "equity", "option": None,
        "market_value_base": 800, "weight_pct": 80}]}
    result = risk.portfolio_risk(account, {symbol: asset, "SPY.US": benchmark}, CONFIG)
    return result["position_metrics"][0]


class NumericBetaContractTest(unittest.TestCase):
    def test_equal_aligned_arrays_keep_covariance_behavior(self):
        benchmark = [0.01, -0.02, 0.005] * 10
        asset = [value * 1.5 + .002 for value in benchmark]
        self.assertEqual(risk.beta(asset, benchmark), 1.5)

    def test_unequal_lengths_are_not_truncated_in_either_direction(self):
        values = [0.01, -0.02, 0.005] * 10
        self.assertIsNone(risk.beta(values[:-1], values))
        self.assertIsNone(risk.beta(values, values[:-1]))

    def test_insufficient_or_constant_benchmark_is_unavailable(self):
        values = [i / 1000 for i in range(20)]
        self.assertIsNone(risk.beta(values[:19], values[:19]))
        self.assertEqual(risk.beta(values, values), 1.0)
        self.assertIsNone(risk.beta(values, [0.01] * 20))

    def test_nonfinite_values_are_not_valid_samples(self):
        values = [i / 1000 for i in range(30)]
        for invalid in (float("nan"), float("inf"), -float("inf")):
            damaged = values[:]
            damaged[10] = invalid
            with self.subTest(invalid=invalid):
                self.assertIsNone(risk.beta(damaged, values))
                self.assertIsNone(risk.beta(values, damaged))


class ReturnIntervalTest(unittest.TestCase):
    def setUp(self):
        self.days = sessions(5)
        self.rows = history(self.days)
        self.outer_intervals = {(self.days[0], self.days[1]), (self.days[3], self.days[4])}

    def test_sorting_precedes_return_calculation_without_mutating_input(self):
        rows = [self.rows[i] for i in (3, 0, 4, 1, 2)]
        before = copy.deepcopy(rows)
        actual = risk.return_intervals(rows, "TEST.US")
        expected = {(self.days[i - 1], self.days[i]): (((i * 17) % 43) - 21) / 1000
                    for i in range(1, 5)}
        self.assertEqual(set(actual), set(expected))
        for interval, value in expected.items():
            self.assertAlmostEqual(actual[interval], value)
        self.assertEqual(rows, before)

    def test_invalid_price_blocks_both_neighbors_without_bridging(self):
        for invalid in (None, 0, -1, "bad", "NaN", "Infinity", -float("inf")):
            with self.subTest(invalid=invalid):
                rows = copy.deepcopy(self.rows)
                rows[2]["close"] = invalid
                actual = risk.return_intervals(rows, "TEST.US")
                self.assertEqual(set(actual), self.outer_intervals)
                self.assertTrue(all(math.isfinite(value) for value in actual.values()))

    def test_duplicate_session_blocks_both_neighbors_in_any_order(self):
        for duplicate_close in (self.rows[2]["close"], 999.0, None):
            # Different timestamp formats still denote the same exchange session.
            duplicate = {"timestamp": self.days[2].isoformat(), "close": duplicate_close}
            for reverse in (False, True):
                with self.subTest(close=duplicate_close, reverse=reverse):
                    rows = copy.deepcopy(self.rows) + [duplicate]
                    random.Random(23).shuffle(rows)
                    if reverse:
                        rows.reverse()
                    self.assertEqual(set(risk.return_intervals(rows, "TEST.US")), self.outer_intervals)

    def test_unlocatable_date_refuses_history_instead_of_guessing_neighbors(self):
        for invalid in (None, "", "bad", "2026-02-30", float("nan"), True):
            with self.subTest(invalid=invalid):
                rows = copy.deepcopy(self.rows)
                rows[2]["time"] = invalid
                self.assertEqual(risk.return_intervals(rows, "TEST.US"), {})
        rows = copy.deepcopy(self.rows)
        del rows[2]["time"]
        self.assertEqual(risk.return_intervals(rows, "TEST.US"), {})

    def test_date_only_values_are_exchange_session_labels(self):
        for field in ("time", "timestamp", "date"):
            for symbol in ("TEST.US", "0700.HK"):
                with self.subTest(field=field, symbol=symbol):
                    rows = [{field: day.isoformat(), "close": row["close"]}
                            for day, row in zip(self.days, self.rows)]
                    self.assertEqual(set(risk.return_intervals(rows, symbol)),
                                     set(zip(self.days, self.days[1:])))

    def test_cli_utc_times_resolve_to_each_markets_session_dates(self):
        cases = (
            ("TEST.US", "America/New_York"), ("0700.HK", "Asia/Hong_Kong"),
            ("D05.SG", "Asia/Singapore"), ("600000.SH", "Asia/Shanghai"),
            ("000001.SZ", "Asia/Shanghai"),
        )
        # The US offset changes across this weekend; Asian timestamps are on the prior UTC day.
        days = [date(2026, 3, 6), date(2026, 3, 9), date(2026, 3, 10)]
        for symbol, zone in cases:
            with self.subTest(symbol=symbol):
                actual = risk.return_intervals(history(days, zone=zone), symbol)
                self.assertEqual(set(actual), set(zip(days, days[1:])))

    def test_explicit_offset_and_unix_times_have_the_same_session(self):
        first = datetime(2026, 7, 2, tzinfo=ZoneInfo("Asia/Hong_Kong"))
        second = datetime(2026, 7, 3, tzinfo=ZoneInfo("Asia/Hong_Kong"))
        for encode in (lambda value: value.isoformat(),
                       lambda value: value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                       lambda value: int(value.timestamp()),
                       lambda value: str(int(value.timestamp() * 1000))):
            with self.subTest(first=encode(first)):
                rows = [{"timestamp": encode(first), "close": 100},
                        {"timestamp": encode(second), "close": 110}]
                actual = risk.return_intervals(rows, "0700.HK")
                self.assertEqual(set(actual), {(first.date(), second.date())})
                self.assertAlmostEqual(next(iter(actual.values())), .1)

    def test_nonfinite_calculated_return_is_not_a_sample(self):
        rows = [{"date": "2026-07-02", "close": 1e-300},
                {"date": "2026-07-03", "close": 1e300}]
        self.assertEqual(risk.return_intervals(rows, "TEST.US"), {})


class PortfolioBetaAlignmentTest(unittest.TestCase):
    def setUp(self):
        self.days = sessions()
        self.asset = history(self.days, factor=1.5, intercept=.001)
        self.benchmark = history(self.days)

    def assert_metric(self, actual, samples, last_date, value=1.5):
        self.assertEqual(actual["beta_spy"], value)
        self.assertEqual(actual["beta_spy_sample_count"], samples)
        self.assertEqual(actual["beta_spy_last_paired_date"], last_date.isoformat() if last_date else None)

    def test_complete_history_uses_all_intervals(self):
        self.assert_metric(metric(self.asset, self.benchmark), 40, self.days[-1])

    def test_deleted_latest_candle_uses_matching_earlier_intervals(self):
        for asset, benchmark in ((self.asset[:-1], self.benchmark),
                                 (self.asset, self.benchmark[:-1])):
            with self.subTest(asset_length=len(asset), benchmark_length=len(benchmark)):
                self.assert_metric(metric(asset, benchmark), 39, self.days[-2])

    def test_missing_middle_candle_excludes_both_affected_returns(self):
        for side in ("asset", "benchmark"):
            asset, benchmark = copy.deepcopy((self.asset, self.benchmark))
            del (asset if side == "asset" else benchmark)[10]
            with self.subTest(side=side):
                self.assert_metric(metric(asset, benchmark), 38, self.days[-1])

    def test_invalid_middle_price_cannot_supply_a_multisession_sample(self):
        for side in ("asset", "benchmark"):
            asset, benchmark = copy.deepcopy((self.asset, self.benchmark))
            (asset if side == "asset" else benchmark)[10]["close"] = None
            with self.subTest(side=side):
                self.assert_metric(metric(asset, benchmark), 38, self.days[-1])

    def test_same_end_date_with_different_start_date_is_excluded(self):
        asset, benchmark = copy.deepcopy((self.asset, self.benchmark))
        del asset[10]
        del benchmark[11]
        # The two 2-session returns overlap, but neither has matching endpoints.
        self.assert_metric(metric(asset, benchmark), 37, self.days[-1])

    def test_shared_holiday_gap_matches_but_different_market_holiday_does_not(self):
        holiday = date(2026, 7, 3)
        days = sessions(41, holidays=(holiday,))
        asset, benchmark = history(days, factor=1.5, intercept=.001), history(days)
        self.assertIn((date(2026, 7, 2), date(2026, 7, 6)), risk.return_intervals(asset, "TEST.US"))
        self.assert_metric(metric(asset, benchmark), 40, days[-1])

        # The same ending Monday cannot pair Friday->Monday against Thursday->Monday.
        benchmark = [row for day, row in zip(self.days, self.benchmark) if day != holiday]
        self.assert_metric(metric(self.asset, benchmark), 38, self.days[-1])

    def test_equal_length_histories_on_different_dates_have_no_samples(self):
        benchmark = history([day + timedelta(days=365) for day in self.days])
        self.assert_metric(metric(self.asset, benchmark), 0, None, value=None)

    def test_threshold_is_applied_after_pairing_not_to_raw_history_lengths(self):
        days = sessions(62)
        asset = history(days, factor=1.5, intercept=.001)[:41]
        benchmark = history(days)
        self.assert_metric(metric(asset, benchmark[21:]), 19, days[40], value=None)
        self.assert_metric(metric(asset, benchmark[20:61]), 20, days[40])

    def test_duplicates_and_shuffled_rows_do_not_change_pair_identity(self):
        for duplicate_close in (self.asset[10]["close"], 999.0):
            asset, benchmark = copy.deepcopy((self.asset, self.benchmark))
            asset.append({**asset[10], "close": duplicate_close})
            random.Random(31).shuffle(asset)
            benchmark.reverse()
            before = copy.deepcopy((asset, benchmark))
            with self.subTest(duplicate_close=duplicate_close):
                self.assert_metric(metric(asset, benchmark), 38, self.days[-1])
                self.assertEqual((asset, benchmark), before)

    def test_production_passes_each_symbols_timezone(self):
        days = sessions(41, start=date(2026, 10, 1))
        asset = history(days, factor=1.5, intercept=.001, zone="Asia/Hong_Kong")
        benchmark = history(days)
        self.assert_metric(metric(asset, benchmark, "0700.HK"), 40, days[-1])

    def test_undated_history_has_no_beta_but_preserves_legacy_volatility(self):
        asset = [{"close": row["close"]} for row in self.asset]
        expected_volatility = risk.volatility(risk.daily_returns(asset))
        expected_drawdown = risk.max_drawdown(asset)
        actual = metric(asset, self.benchmark)
        self.assert_metric(actual, 0, None, value=None)
        self.assertIsNotNone(expected_volatility)
        self.assertEqual(actual["volatility_pct"], expected_volatility)
        self.assertEqual(actual["max_drawdown_pct"], expected_drawdown)


if __name__ == "__main__":
    unittest.main()
