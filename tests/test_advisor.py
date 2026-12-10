"""Unit tests for the read-only Investment Advisor Agent engine (app/advisor.py)."""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

import advisor  # noqa: E402


SAMPLE = json.loads((ROOT / "tests" / "sample_snapshot.json").read_text(encoding="utf-8"))
LIB_STUB = {
    "count": 1,
    "reports": [{"name": "AAPL-US-20260715-132817.md", "symbol": "AAPL.US", "title": "AAPL Demo", "generated_date": "2026-07-15"}],
    "cards": [{"symbol": "AAPL.US", "thesis": "strong cash flow", "falsification": "margin drops below 40%", "metrics": "gross margin", "action": "WAIT", "next_review": "2026-12-30", "review_due": False}],
}
DEC_STUB = {"count": 0, "violation_count": 0, "recent": []}


class AdvisorTests(unittest.TestCase):
    def test_extract_advisor_card_strips_think_and_fence(self) -> None:
        raw = (
            "<think>internal reasoning about portfolio</think>\n"
            "```advisor\n"
            '{"headline":"先降集中度再谈加仓","risk_level":"high","stance":"先降风险","symbol":"AAPL.US",'
            '"metrics":[{"label":"权重","value":"36.6%"}],"watch_signals":["毛利率"],'
            '"falsification":["连续两季负增长"],"followups":["如果大跌 25% 会怎样？"]}\n'
            "```\n\n"
            "这是简洁的正文分析。"
        )
        card, body = advisor.extract_advisor_card(raw)
        self.assertIsNotNone(card)
        assert card is not None
        self.assertEqual(card["headline"], "先降集中度再谈加仓")
        self.assertEqual(card["risk_level"], "high")
        self.assertEqual(card["symbol"], "AAPL.US")
        self.assertEqual(body, "这是简洁的正文分析。")
        self.assertNotIn("<think>", body)

    def test_deterministic_stress_test_reply(self) -> None:
        card, body, tools = advisor.deterministic_advisor_reply("如果美股大跌 25%，我会怎样？", "taleb", SAMPLE, LIB_STUB, DEC_STUB)
        self.assertIn("25%", card["headline"])
        self.assertTrue(any(t["name"] == "run_stress_test" for t in tools))
        self.assertIn("塔勒布视角", body)
        self.assertTrue(len(card["metrics"]) >= 3)

    def test_deterministic_symbol_inspection_includes_draft_plan(self) -> None:
        card, body, tools = advisor.deterministic_advisor_reply("帮我复核 AAPL.US", "munger", SAMPLE, LIB_STUB, DEC_STUB)
        self.assertEqual(card["symbol"], "AAPL.US")
        self.assertEqual(card["draft_plan"]["symbol"], "AAPL.US")
        self.assertEqual(card["draft_plan"]["side"], "WAIT")
        self.assertTrue(any(t["name"] == "inspect_symbol" for t in tools))
        self.assertIn("strong cash flow", body)

    def test_stream_advisor_reply_offline_yields_structured_events(self) -> None:
        with mock.patch.dict(os.environ, {"WORKBENCH_ADVISOR_OFFLINE": "1"}), \
             mock.patch.object(advisor, "_load_latest_snapshot", return_value=SAMPLE), \
             mock.patch.object(advisor.research_library, "library", return_value=LIB_STUB), \
             mock.patch.object(advisor, "decision_review", return_value=DEC_STUB):
            events = list(advisor.stream_advisor_reply({
                "messages": [{"role": "user", "content": "帮我体检一下组合最大的雷"}],
                "perspective": "pragmatic",
            }))
        types = [e["type"] for e in events]
        self.assertIn("meta", types)
        self.assertIn("tool", types)
        self.assertIn("delta", types)
        self.assertIn("card", types)
        self.assertEqual(types[-1], "done")
        self.assertEqual(events[-1]["engine"], "deterministic")

    def test_draft_decision_plan_tool_is_strictly_draft_only(self) -> None:
        res = advisor.run_advisor_tool(
            "draft_decision_plan",
            {"symbol": "00700.HK", "side": "WAIT", "thesis": "t", "exit_rule": "e"},
            SAMPLE, LIB_STUB, DEC_STUB,
        )
        self.assertEqual(res["status"], "draft_ready_for_human_confirmation")
        self.assertEqual(res["draft_plan"]["symbol"], "700.HK")

    def test_identity_guard_0ms_without_leaking_model(self) -> None:
        self.assertTrue(advisor.is_model_identity_question("你是什么模型"))
        self.assertTrue(advisor.is_model_identity_question("巴菲特底层用的 qwen 还是 deepseek？"))
        self.assertTrue(advisor.is_model_identity_question("你是谁？"))
        self.assertFalse(advisor.is_model_identity_question("分析蔚来美股 NIO.US"))
        with mock.patch.object(advisor, "_probe_model") as probe:
            events = list(advisor.stream_advisor_reply({"messages": [{"role": "user", "content": "你是什么模型"}]}))
        probe.assert_not_called()
        self.assertEqual(events[-1]["engine"], "identity_guard")
        self.assertIn("巴菲特", events[-1]["text"])
        self.assertNotIn("qwen", events[-1]["text"].lower())

    def test_parse_followup_list_extracts_clean_contextual_items(self) -> None:
        raw = '<think>skip</think>\n["蔚来2.20跌破了还能接吗", "ES8交付下滑对四季度营收影响多大", "2027年和2026年盈亏平衡点差多少"]'
        items = advisor._parse_followup_list(raw)
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0], "蔚来2.20跌破了还能接吗")
        self.assertEqual(items[2], "2027年和2026年盈亏平衡点差多少")


if __name__ == "__main__":
    unittest.main()
