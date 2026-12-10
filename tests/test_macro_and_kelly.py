"""Unit tests for FRED macro engine (app/macro_fred.py) and Kelly v2 audit bridge (app/kelly_bridge.py)."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

import kelly_bridge  # noqa: E402
import macro_fred  # noqa: E402
from kelly import kellylib as K  # noqa: E402


class MacroFredTests(unittest.TestCase):
    def test_detect_macro_intent(self) -> None:
        self.assertTrue(macro_fred.detect_macro_intent("看看美国宏观数据 FRED"))
        self.assertTrue(macro_fred.detect_macro_intent("美债 10 年收益率和 CPI 现在多少？"))
        self.assertTrue(macro_fred.detect_macro_intent("VIX 恐慌指数"))
        self.assertFalse(macro_fred.detect_macro_intent("分析蔚来美股 NIO.US"))

    def test_summarize_yoy_flags_missing_prior_year_month(self) -> None:
        rows = [("2025-09-01", 310.0), ("2026-09-01", 321.5), ("2026-10-01", 322.6)]
        s = macro_fred.summarize_series("CPIAUCSL", rows, "2026-12-10 11:30")
        self.assertIn("note", s)
        self.assertIn("2025-10", s["note"])
        self.assertAlmostEqual(s["value"], round((322.6 / 310.0 - 1) * 100, 2))


class KellyV2Tests(unittest.TestCase):
    def test_detect_kelly_intent(self) -> None:
        self.assertEqual(kelly_bridge.detect_kelly_intent("测算 NVDA 财报双买凯利"), {"kind": "straddle_eval", "ticker": "NVDA"})
        self.assertEqual(kelly_bridge.detect_kelly_intent("看看博通财报跨式赔率"), {"kind": "straddle_eval", "ticker": "AVGO"})
        self.assertEqual(kelly_bridge.detect_kelly_intent("看看凯利模拟盘统计"), {"kind": "paper_report"})
        self.assertIsNone(kelly_bridge.detect_kelly_intent("分析蔚来美股"))

    def test_small_sample_quarter_kelly_and_negative_ev_zero(self) -> None:
        self.assertEqual(K.fraction_for(12), 0.25)
        self.assertEqual(K.fraction_for(20), 0.50)
        self.assertEqual(K.log_kelly([-0.2, -0.1, -0.05]), 0.0)
        self.assertGreater(K.log_kelly([0.6, 0.4, -0.2, 0.5]), 0.0)

    def test_shrinkage_pulls_toward_prior_mean(self) -> None:
        all_lists = [[0.8 + (i % 3) * 0.05 + j * 0.01 for j in range(12)] for i in range(12)]
        prior = K.shrink_params(all_lists)
        self.assertIsNotNone(prior)
        xs = [1.4, 1.5, 1.3, 1.6, 1.2, 1.4, 1.5, 1.3, 1.4, 1.5, 1.2, 1.6]
        _, w, m_s = K.shrink(xs, prior)
        self.assertLess(m_s, sum(xs) / len(xs))
        self.assertGreater(m_s, prior["mu0"])
        self.assertTrue(0 < w < 1)

    def test_readonly_longbridge_whitelist_blocks_trading(self) -> None:
        with self.assertRaises(RuntimeError):
            K.lb("order", "submit", "NVDA.US")
        with self.assertRaises(RuntimeError):
            K.lb("option", "buy", "NVDA.US")


if __name__ == "__main__":
    unittest.main()
