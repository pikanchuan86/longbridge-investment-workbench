"""Tests for charts_bridge intent routing, path safety, and advisor chart_card integration."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

import advisor  # noqa: E402
import charts_bridge  # noqa: E402


SAMPLE = json.loads((ROOT / "tests" / "sample_snapshot.json").read_text(encoding="utf-8"))


class ChartsBridgeTests(unittest.TestCase):
    def test_detect_chart_intent_routes_stock_crypto_ashare_accurately(self) -> None:
        self.assertEqual(charts_bridge.detect_chart_intent("给我一份今天 A 股复盘长图")["kind"], "a_share")
        self.assertEqual(charts_bridge.detect_chart_intent("看看比特币"), {"kind": "crypto", "symbol": "BTC"})
        self.assertEqual(charts_bridge.detect_chart_intent("ETH 怎么样"), {"kind": "crypto", "symbol": "ETH"})
        self.assertEqual(charts_bridge.detect_chart_intent("分析英伟达"), {"kind": "stock", "symbol": "NVDA.US"})
        self.assertEqual(charts_bridge.detect_chart_intent("研判 09866.HK"), {"kind": "stock", "symbol": "9866.HK"})
        self.assertEqual(charts_bridge.detect_chart_intent("看看蔚来美股走势"), {"kind": "stock", "symbol": "NIO.US"})
        # Portfolio stress test must NOT be hijacked by stock chart intent
        self.assertIsNone(charts_bridge.detect_chart_intent("如果美股大跌 25%，我的净资产和主要持仓会怎样？"))
        self.assertIsNone(charts_bridge.detect_chart_intent("帮我体检当前组合最大的 3 个风险雷"))

    def test_safe_chart_image_path_blocks_traversal_and_non_png(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            out.mkdir(parents=True)
            png = out / "demo.png"
            png.write_bytes(b"\x89PNG\r\n\x1a\n")
            txt = out / "demo.json"
            txt.write_text("{}", encoding="utf-8")
            with mock.patch.dict(os.environ, {"WORKBENCH_CHART_DIR": tmp}):
                self.assertEqual(charts_bridge.safe_chart_image_path("demo.png"), png.resolve())
                self.assertIsNone(charts_bridge.safe_chart_image_path("../demo.png"))
                self.assertIsNone(charts_bridge.safe_chart_image_path("demo.json"))
                self.assertIsNone(charts_bridge.safe_chart_image_path("missing.png"))

    def test_stream_advisor_emits_chart_card_event_when_chart_triggered(self) -> None:
        fake_chart = {
            "ok": True,
            "kind": "crypto",
            "symbol": "BTC.CRYPTO",
            "title": "比特币 BTC.CRYPTO",
            "date": "2026-12-10",
            "seconds": {"data": 0.4, "render": 0.6},
            "image_name": "2026-12-10-BTC.CRYPTO研判.png",
            "image_url": "/api/charts/image?name=2026-12-10-BTC.CRYPTO%E7%A0%94%E5%88%A4.png",
            "check": [],
            "errors": [],
            "brief": {"symbol": "BTC.CRYPTO"},
            "card_data": {
                "kind": "crypto", "symbol": "BTC.CRYPTO", "name": "比特币",
                "price": {"last": 50000, "chg_pct": 3.2, "ytd_drawdown": -48.0, "dd_tag": "腰斩"},
                "vol": {"ann20": 85.0, "tag": "极端"},
                "layers": [{"name": "大方向", "dir": "方向向下", "pos": "位置偏低", "tone": "down"}],
                "scenarios": {"n": 120, "level": "L1", "up": 25, "base": 55, "down": 20, "up_target": 54000, "down_target": 46000},
                "levels_up": [{"price": 54000, "dist_pct": 8.0, "label": "整数关"}],
                "levels_down": [{"price": 46000, "dist_pct": -8.0, "label": "整数关"}],
                "stops": [{"price": 44000, "dist_pct": -12.0, "label": "整数关"}],
            },
        }
        with mock.patch.dict(os.environ, {"WORKBENCH_ADVISOR_OFFLINE": "1"}), \
             mock.patch.object(advisor, "_load_latest_snapshot", return_value=SAMPLE), \
             mock.patch.object(advisor.research_library, "library", return_value={"count": 0, "reports": [], "cards": []}), \
             mock.patch.object(advisor, "decision_review", return_value={"count": 0, "violation_count": 0, "recent": []}), \
             mock.patch.object(charts_bridge, "run_chart_card", return_value=fake_chart):
            events = list(advisor.stream_advisor_reply({
                "messages": [{"role": "user", "content": "看看比特币"}],
                "perspective": "pragmatic",
                "allow_charts_offline": True,
            }))
        types = [e["type"] for e in events]
        self.assertIn("chart_card", types)
        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual(events[-1]["chart"]["symbol"], "BTC.CRYPTO")


if __name__ == "__main__":
    unittest.main()
