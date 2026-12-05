import copy
import json
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from core import now_utc
from normalize import normalize_account, data_quality
from performance import import_cash_flows, performance_summary
from risk import portfolio_risk


CONFIG = {"risk_clusters": {}, "stress_scenarios": [], "risk": {
    "position_warning_pct": 20, "cluster_warning_pct": 40, "cash_floor_pct": 10,
    "margin_buffer_warning_pct": 25, "option_expiry_warning_days": 30}}


class SourceTrustTest(unittest.TestCase):
    def raw(self):
        return {"captured_at": now_utc().isoformat(), "portfolio": {
            "overview": {"currency": "USD", "total_asset": 1000, "total_cash": 200, "market_cap": 800},
            "holdings": [{"symbol": "AAPL.US", "quantity": 4, "cost_price": 150, "market_value": 800, "currency": "USD"}]},
            "assets": [{"currency": "USD", "init_margin": 400, "maintenance_margin": 300, "buy_power": 0}]}

    def test_cache_propagates_to_all_risk_results(self):
        raw = self.raw()
        raw["futu"] = {"status": "fallback", "captured_at": now_utc().isoformat(),
                       "accounts": [{"account_key": "futu-a", "currency": "USD", "total_assets": 500,
                                     "cash": 500, "market_val": 0, "initial_margin": 0, "maintenance_margin": 0}], "positions": []}
        account = normalize_account(raw, "USD")
        risk = portfolio_risk(account, {}, CONFIG)
        self.assertEqual(account["net_assets"], 1500)
        self.assertEqual(risk["source_trust"]["status"], "cached")
        self.assertTrue(risk["margin_amounts_complete"])
        self.assertFalse(risk["margin_data_complete"])
        self.assertTrue(all(row["status"] == "cached" for row in risk["stress_tests"]))

    def test_missing_account_is_not_zero_in_stress(self):
        raw = self.raw()
        raw["futu"] = {"status": "unavailable", "accounts": [], "positions": []}
        account = normalize_account(raw, "USD")
        risk = portfolio_risk(account, {}, CONFIG)
        self.assertIsNone(account["net_assets"])
        self.assertIsNone(risk["gross_exposure"])
        self.assertEqual(risk["stress_tests"][0]["status"], "partial")
        self.assertIsNone(risk["stress_tests"][0]["estimated_pnl"])
        self.assertIsNone(risk["stress_tests"][0]["broker_impacts"][1]["estimated_pnl"])

    def test_missing_value_does_not_pass_reconciliation(self):
        raw = self.raw()
        raw["portfolio"]["holdings"][0]["market_value"] = None
        account = normalize_account(raw, "USD")
        check = data_quality(account, {})["checks"][0]
        self.assertIsNone(check["actual"])
        self.assertEqual(check["status"], "warn")
        self.assertEqual(portfolio_risk(account, {}, CONFIG)["stress_tests"][0]["status"], "partial")

    def test_small_unexplained_difference_no_longer_passes(self):
        raw = self.raw()
        raw["portfolio"]["overview"]["market_cap"] = 801
        account = normalize_account(raw, "USD")
        check = next(row for row in data_quality(account, {})["checks"] if row["name"] == "分券商持仓对账")
        self.assertEqual(check["status"], "warn")
        self.assertEqual(check["actual"][0]["signed_difference"], 1)
        self.assertEqual(check["actual"][0]["reconciliation_state"], "unexplained_difference")

    def test_cleared_account_stays_empty(self):
        raw = self.raw()
        raw["positions"] = copy.deepcopy(raw["portfolio"]["holdings"])
        raw["portfolio"]["holdings"] = []
        raw["portfolio"]["overview"]["market_cap"] = 0
        self.assertEqual(normalize_account(raw, "USD")["positions"], [])


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.execute("CREATE TABLE nav_snapshots(generated_at TEXT, payload_json TEXT)")

    def tearDown(self):
        self.db.close()

    def flow(self, source_id="d1", **kwargs):
        return {"source_id": source_id, "account_key": "a", "occurred_at": "2026-01-06T00:00:00Z",
                "currency": "USD", "amount": 100, "flow_type": "deposit", **kwargs}

    def coverage(self, keys=None):
        return {"start": "2026-01-01", "end": "2026-01-11", "account_keys": keys or ["a"],
                "base_currency": "USD", "complete": True}

    def nav(self, stamp, value, keys=None, status="ok"):
        keys = keys or ["a"]
        account = {"base_currency": "USD", "net_assets": value, "cash": 0,
                   "broker_accounts": [{"broker": key, "account_key": key, "currency": "USD", "status": status,
                                        "data_as_of": stamp, "net_assets": value / len(keys)} for key in keys]}
        self.db.execute("INSERT INTO nav_snapshots VALUES (?,?)", (stamp, json.dumps(account)))

    def test_dry_run_and_idempotency(self):
        preview = import_cash_flows([self.flow()], connection=self.db, dry_run=True)
        self.assertEqual(preview["would_import"], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM cash_flow_ledger").fetchone()[0], 0)
        self.assertEqual(import_cash_flows([self.flow()], connection=self.db)["imported"], 1)
        duplicate = import_cash_flows([self.flow()], connection=self.db)
        self.assertEqual(duplicate["duplicates"], 1)
        self.assertEqual(duplicate["imported"], 0)

    def test_conflict_and_bad_batch_are_atomic(self):
        import_cash_flows([self.flow()], connection=self.db)
        conflict = import_cash_flows([self.flow(amount=101), self.flow("d2")], connection=self.db)
        self.assertFalse(conflict["ok"])
        invalid = import_cash_flows([self.flow("d3"), self.flow("bad", amount=-1)], connection=self.db)
        self.assertFalse(invalid["ok"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM cash_flow_ledger").fetchone()[0], 1)

    def test_csv_fx_and_timezone_validation(self):
        csv = "source_id,account_key,occurred_at,currency,amount,flow_type,fx_rate_to_base\nh1,a,2026-01-06T00:00:00+08:00,HKD,780,deposit,0.128\n"
        self.assertTrue(import_cash_flows({"csv": csv}, connection=self.db)["ok"])
        amount = self.db.execute("SELECT amount_base FROM cash_flow_ledger").fetchone()[0]
        self.assertAlmostEqual(amount, 99.84)
        self.assertFalse(import_cash_flows([self.flow("h2", currency="HKD")], connection=self.db)["ok"])
        self.assertFalse(import_cash_flows([self.flow("t2", occurred_at="2026-01-06T00:00:00")], connection=self.db)["ok"])

    def test_missing_coverage_blocks_return(self):
        self.nav("2026-01-01T00:00:00Z", 1000)
        self.nav("2026-01-11T00:00:00Z", 1210)
        import_cash_flows([self.flow()], connection=self.db)
        self.assertFalse(performance_summary(connection=self.db)["available"])

    def test_modified_dietz_with_timed_flow(self):
        self.nav("2026-01-01T00:00:00Z", 1000)
        self.nav("2026-01-11T00:00:00Z", 1210)
        import_cash_flows({"rows": [self.flow()], "coverage": self.coverage()}, connection=self.db)
        summary = performance_summary(connection=self.db)
        self.assertTrue(summary["available"])
        self.assertAlmostEqual(summary["return_pct"], 110 / 1050 * 100, places=5)
        self.assertEqual(summary["method"], "modified_dietz")
        self.assertIsNone(summary["decomposition"]["realized_pnl"])

    def test_paired_internal_transfer_cancels(self):
        self.nav("2026-01-01T00:00:00Z", 1000, ["a", "b"])
        self.nav("2026-01-11T00:00:00Z", 1100, ["a", "b"])
        legs = [self.flow("out", amount=-100, flow_type="internal_transfer", transfer_id="x"),
                self.flow("in", account_key="b", amount=100, flow_type="internal_transfer", transfer_id="x")]
        first = import_cash_flows([legs[0]], connection=self.db)
        self.assertEqual(len(first["pending_transfers"]), 1)
        import_cash_flows({"records": [legs[1]], "coverage": self.coverage(["a", "b"])}, connection=self.db)
        summary = performance_summary(connection=self.db)
        self.assertTrue(summary["available"])
        self.assertEqual(summary["return_pct"], 10)
        self.assertEqual(summary["net_external_flow"], 0)
        self.assertEqual(summary["internal_transfers_excluded"], 1)

    def test_unmatched_or_invalid_transfer_blocks(self):
        self.nav("2026-01-01T00:00:00Z", 1000, ["a", "b"])
        self.nav("2026-01-11T00:00:00Z", 1100, ["a", "b"])
        row = self.flow("out", amount=-100, flow_type="internal_transfer", transfer_id="x")
        import_cash_flows({"records": [row], "coverage": self.coverage(["a", "b"])}, connection=self.db)
        self.assertFalse(performance_summary(connection=self.db)["available"])
        bad_leg = self.flow("in", account_key="b", amount=99, flow_type="internal_transfer", transfer_id="x")
        self.assertFalse(import_cash_flows([bad_leg], connection=self.db)["ok"])

    def test_paired_transfer_outside_window_is_not_silently_removed(self):
        self.nav("2026-01-01T00:00:00Z", 1000, ["a", "b"])
        self.nav("2026-01-11T00:00:00Z", 1100, ["a", "b"])
        legs = [self.flow("out", amount=-100, flow_type="internal_transfer", transfer_id="x"),
                self.flow("in", account_key="b", occurred_at="2026-01-12T00:00:00Z", flow_type="internal_transfer", transfer_id="x")]
        import_cash_flows({"records": legs, "coverage": self.coverage(["a", "b"])}, connection=self.db)
        self.assertFalse(performance_summary(connection=self.db)["available"])

    def test_same_account_transfer_and_overflow_rejected(self):
        legs = [self.flow("out", amount=-100, flow_type="internal_transfer", transfer_id="x"),
                self.flow("in", flow_type="internal_transfer", transfer_id="x")]
        self.assertFalse(import_cash_flows(legs, connection=self.db)["ok"])
        self.assertFalse(import_cash_flows([self.flow(currency="HKD", amount=1e308, fx_rate_to_base=1e308)], connection=self.db)["ok"])

    def test_decomposition_and_other(self):
        self.nav("2026-01-01T00:00:00Z", 1000)
        self.nav("2026-01-11T00:00:00Z", 1100)
        rows = [self.flow("fee", amount=-2, flow_type="fee"), self.flow("div", amount=12, flow_type="dividend")]
        import_cash_flows({"records": rows, "coverage": self.coverage()}, connection=self.db)
        summary = performance_summary(connection=self.db)
        self.assertEqual(summary["decomposition"]["residual"], 90)
        import_cash_flows([self.flow("unknown", flow_type="other")], connection=self.db)
        self.assertFalse(performance_summary(connection=self.db)["available"])

    def test_unknown_identity_or_cached_endpoint_excluded(self):
        self.nav("2026-01-01T00:00:00Z", 1000)
        self.nav("2026-01-11T00:00:00Z", 1100, status="fallback")
        import_cash_flows({"records": [], "coverage": self.coverage()}, connection=self.db)
        self.assertFalse(performance_summary(connection=self.db)["available"])

    def test_scope_change_does_not_join_returns(self):
        self.nav("2026-01-01T00:00:00Z", 1000, ["a"])
        self.nav("2026-01-11T00:00:00Z", 1100, ["b"])
        import_cash_flows({"records": [], "coverage": self.coverage(["b"])}, connection=self.db)
        self.assertFalse(performance_summary(connection=self.db)["available"])

    def test_account_currency_change_does_not_join_returns(self):
        self.nav("2026-01-01T00:00:00Z", 1000)
        self.nav("2026-01-11T00:00:00Z", 1100)
        row = self.db.execute("SELECT payload_json FROM nav_snapshots ORDER BY generated_at DESC LIMIT 1").fetchone()
        account = json.loads(row[0])
        account["broker_accounts"][0]["currency"] = "HKD"
        self.db.execute("UPDATE nav_snapshots SET payload_json=? WHERE generated_at=?",
                        (json.dumps(account), "2026-01-11T00:00:00Z"))
        import_cash_flows({"records": [], "coverage": self.coverage()}, connection=self.db)
        result = performance_summary(connection=self.db)
        self.assertFalse(result["available"])
        self.assertIn("账户范围变化", result["limitations"][0])

    def test_nav_endpoint_order_uses_utc_not_raw_iso_text(self):
        self.nav("2026-01-01T08:00:00+08:00", 1000)
        self.nav("2026-01-01T01:00:00+00:00", 1100)
        import_cash_flows({"records": [], "coverage": self.coverage()}, connection=self.db)
        result = performance_summary(connection=self.db)
        self.assertTrue(result["available"])
        self.assertEqual(result["return_pct"], 10)
        self.assertEqual(result["starting_nav"], 1000)
        self.assertEqual(result["account_scope"], [{"broker": "a", "account_key": "a", "currency": "USD"}])


if __name__ == "__main__":
    unittest.main()
