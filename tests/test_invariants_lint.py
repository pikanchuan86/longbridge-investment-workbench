"""Executable architecture, safety, and schema invariants.

Replaces prose-only rules previously documented in SKILL.md and references/*.md
with deterministic AST, static, and behavioral checks enforced by unittest.
"""
from __future__ import annotations

import ast
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

import longbridge_client  # noqa: E402
import research  # noqa: E402
import risk  # noqa: E402


FORBIDDEN_CLI_VERBS = {
    "submit", "buy", "sell", "cancel", "replace", "modify", "amend",
    "place-order", "submit-order", "cancel-order", "replace-order",
    "withdraw", "deposit", "transfer", "fund-transfer",
}

FORBIDDEN_HTTP_MUTATION_ROUTES = (
    "/api/order",
    "/api/orders/submit",
    "/api/orders/cancel",
    "/api/orders/replace",
    "/api/trade",
    "/api/execute",
    "/api/transfer",
    "/api/withdraw",
)


class InvariantsLintTests(unittest.TestCase):
    def test_cli_whitelist_has_no_trading_or_funding_commands(self) -> None:
        overlap = longbridge_client.READ_ONLY_COMMANDS & FORBIDDEN_CLI_VERBS
        self.assertEqual(overlap, set(), f"Forbidden write commands in READ_ONLY_COMMANDS: {overlap}")
        sys.path.insert(0, str(ROOT / "app" / "charts"))
        import common as charts_common  # noqa: E402
        chart_overlap = charts_common.READ_ONLY & FORBIDDEN_CLI_VERBS
        self.assertEqual(chart_overlap, set(), f"Forbidden write commands in charts READ_ONLY: {chart_overlap}")

    def test_order_command_rejects_write_subcommands_without_spawning_subprocess(self) -> None:
        client = object.__new__(longbridge_client.LongbridgeClient)
        client.binary = "/usr/bin/false"
        client.timeout = 5
        with mock.patch.object(longbridge_client.subprocess, "run") as run_mock:
            for bad_args in (
                ["submit", "NVDA.US", "--side", "buy", "--qty", "1"],
                ["cancel", "12345"],
                ["replace", "12345", "--price", "100"],
                ["buy", "NVDA.US"],
                ["sell", "NVDA.US"],
                ["executions", "cancel"],
            ):
                with self.assertRaises(longbridge_client.LongbridgeError):
                    client.run("order", bad_args)
            run_mock.assert_not_called()

    def test_server_exposes_no_broker_order_or_funding_endpoints(self) -> None:
        server_src = (ROOT / "app" / "server.py").read_text(encoding="utf-8")
        tree = ast.parse(server_src)
        string_literals = {
            node.value.lower()
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        }
        for route in FORBIDDEN_HTTP_MUTATION_ROUTES:
            self.assertNotIn(route, string_literals, f"Forbidden broker mutation route detected: {route}")

    def test_server_enforces_security_headers_and_localhost_only_guard(self) -> None:
        server_src = (ROOT / "app" / "server.py").read_text(encoding="utf-8")
        for required_header in (
            "X-Frame-Options",
            "DENY",
            "Cross-Origin-Resource-Policy",
            "same-origin",
            "Content-Security-Policy",
            "X-Content-Type-Options",
            "nosniff",
            "Referrer-Policy",
            "no-referrer",
        ):
            self.assertIn(required_header, server_src)
        self.assertIn("127.0.0.1", server_src)

    def test_snapshot_schema_version_is_consistent_v4(self) -> None:
        for rel in ("app/publishing.py", "app/refresh.py", "app/quick_refresh.py", "app/notification_queue.py"):
            src = (ROOT / rel).read_text(encoding="utf-8")
            versions = set(re.findall(r'"schema_version"\]?\s*[:=]\s*(\d+)', src))
            if versions:
                self.assertEqual(versions, {"4"}, f"Unexpected snapshot schema_version in {rel}: {versions}")

    def test_no_personal_home_paths_or_raw_tokens_in_tracked_sources(self) -> None:
        scan_files = list((ROOT / "app").glob("*.py"))
        if (ROOT / "README.md").is_file():
            scan_files.append(ROOT / "README.md")
        for path in scan_files:
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"/(?:Users|home)/[A-Za-z0-9._-]+/", f"Personal home path leaked in {path}")
            self.assertNotRegex(text, r"(?i)(?:sk-[a-z0-9]{20,}|ghp_[a-zA-Z0-9]{20,}|gho_[a-zA-Z0-9]{20,})")

    def test_no_fabricated_risk_metrics_for_insufficient_or_corrupt_data(self) -> None:
        self.assertIsNone(risk.beta([0.01] * 19, [0.01] * 19))
        self.assertIsNone(risk.volatility([0.01] * 19))
        self.assertEqual(
            risk.return_intervals([{"time": "not-a-date", "close": 100}, {"time": "2026-01-02", "close": 101}], "NVDA.US"),
            {},
        )

    def test_valuation_refuses_dcf_for_non_positive_fcf_or_unverified_assumptions(self) -> None:
        sources = {
            "quote": [{"last": 100.0, "currency": "USD"}],
            "calculated_indices": [{"mktcap": 1_000_000_000.0, "currency": "USD"}],
            "financial_report": {
                "list": {
                    "cf": {
                        "currency": "USD",
                        "indicators": [{
                            "currency": "USD",
                            "accounts": [{
                                "field": "NetFreeCashFlow",
                                "values": [{"period": "2025-FY", "year": 2025, "value": -50_000.0}],
                            }, {
                                "field": "OperatingRevenue",
                                "values": [{"period": "2025-FY", "year": 2025, "value": 500_000.0}],
                            }],
                        }],
                    }
                }
            },
        }
        model = research.valuation_models("TEST.US", sources, config={})
        self.assertEqual(model["dcf"], [])
        self.assertIn("不适用", model["dcf_status"])
        self.assertEqual(model["revenue_multiple"]["scenarios"], [])
        self.assertIn("未建模", model["revenue_multiple"]["status"])


    def test_storage_decision_journal_has_no_order_execution_imports(self) -> None:
        for rel in ("storage.py", "advisor.py"):
            src = (ROOT / "app" / rel).read_text(encoding="utf-8")
            tree = ast.parse(src)
            imported = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported.update(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported.add(node.module)
            self.assertNotIn("longbridge_client", imported, f"{rel} must not import longbridge_client")
            self.assertNotIn("subprocess", imported, f"{rel} must not import subprocess")


if __name__ == "__main__":
    unittest.main()
