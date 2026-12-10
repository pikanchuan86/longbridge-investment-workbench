"""Unit tests for Reverse PE, Wealth Day intent, and Mind-the-Gap XIRR engine (app/wealth_day.py)."""
from __future__ import annotations

import sys
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

import wealth_day  # noqa: E402


class WealthDayTests(unittest.TestCase):
    def test_reverse_pe_matches_company_x_chapter_5_math(self) -> None:
        # 50x PE exiting at 20x in 10 years for 10% CAGR requires ~20.6% profit CAGR; at 12% growth yields ~2.2%
        r = wealth_day.compute_reverse_pe(50.0)
        self.assertTrue(r["available"])
        self.assertAlmostEqual(r["req_cagr_pct"], 20.6, delta=0.2)
        self.assertAlmostEqual(r["investor_cagr_at_12_pct"], 2.2, delta=0.2)
        self.assertEqual(r["tag"], "高预期透支")

    def test_reverse_pe_handles_loss_or_missing_gracefully(self) -> None:
        self.assertFalse(wealth_day.compute_reverse_pe(None)["available"])
        self.assertFalse(wealth_day.compute_reverse_pe(-15.2)["available"])
        self.assertFalse(wealth_day.compute_reverse_pe(999.0)["available"])

    def test_xirr_and_mind_the_gap_same_date_benchmark(self) -> None:
        # Deposit $10,000 on 2025-01-01 when SPY=500 -> 20 shares; on 2026-01-01 SPY=550 -> benchmark=$11,000 (+10%)
        flows = [{"occurred_at": "2025-01-01", "amount_base": 10000.0, "flow_type": "deposit"}]
        bench = [
            ("2024-12-30", 498.0), ("2025-01-01", 500.0), ("2025-06-01", 525.0),
            ("2025-10-01", 540.0), ("2026-01-01", 550.0),
        ]
        res = wealth_day.compute_mind_the_gap(flows, 10600.0, "2026-01-01", bench, benchmark_name="SPY.US")
        self.assertTrue(res["available"])
        self.assertAlmostEqual(res["actual_xirr_pct"], 6.0, delta=0.1)
        self.assertAlmostEqual(res["benchmark_xirr_pct"], 10.0, delta=0.1)
        self.assertAlmostEqual(res["gap_pct"], -4.0, delta=0.1)
        self.assertAlmostEqual(res["dollar_gap"], -400.0, delta=1.0)

    def test_xirr_returns_none_for_invalid_series(self) -> None:
        self.assertIsNone(wealth_day.xirr([(date(2026, 1, 1), -1000.0)]))
        self.assertIsNone(wealth_day.xirr([(date(2026, 1, 1), -1000.0), (date(2026, 1, 5), 1010.0)]))

    def test_intents(self) -> None:
        self.assertTrue(wealth_day.detect_wealth_day_intent("做一次财富日体检（生成操作手册）"))
        self.assertTrue(wealth_day.detect_wealth_day_intent("帮我照一下诚实镜子"))
        self.assertTrue(wealth_day.detect_mind_gap_intent("算一下我的收益落差对比标普500"))
        self.assertFalse(wealth_day.detect_wealth_day_intent("分析英伟达 NVDA.US"))


if __name__ == "__main__":
    unittest.main()
