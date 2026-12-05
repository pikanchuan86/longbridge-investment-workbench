import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from core import percentile, now_utc
from market import backtest_score, deviation_series, market_model
from normalize import data_quality, exchange_map, normalize_account, parse_option_symbol
from futu_client import longbridge_symbol
from opportunities import average_daily_turnover, anomaly_symbol, capital_large_buy_share, large_trade_analysis, opportunity_score
from risk import beta, portfolio_risk
from research import dcf_scenarios
from refresh import long_call_expiry_math, long_call_timing, realized_volatility, straddle_expiry_math, tenbagger_expiry_math
from quick_refresh import merge_account_payload


class CoreTest(unittest.TestCase):
    def test_percentile(self):
        self.assertEqual(percentile([1, 2, 3, 4], 3), 75.0)

    def test_option_symbol(self):
        parsed = parse_option_symbol("NVDA261218P150000.US")
        self.assertEqual(parsed["underlying"], "NVDA.US")
        self.assertEqual(parsed["strike"], 150)
        self.assertEqual(parsed["right"], "put")

    def test_exchange_map(self):
        rates = exchange_map({"exchanges": [{"base_currency": "USD", "other_currency": "HKD", "average_rate": 0.128}]}, "USD")
        self.assertEqual(rates["HKD"], 0.128)


class NormalizeTest(unittest.TestCase):
    def raw(self):
        return {
            "captured_at": now_utc().isoformat(),
            "exchange_rates": {"exchanges": []},
            "portfolio": {"overview": {"currency": "USD", "total_asset": "1000", "total_cash": "200", "market_cap": "800", "total_today_pl": "5"}, "holdings": [{"symbol": "AAPL.US", "quantity": "4", "market_price": "200", "cost_price": "150", "market_value": "800", "market_value_usd": "800", "currency": "USD"}]},
            "orders": [],
        }

    def test_normalize_and_reconcile(self):
        account = normalize_account(self.raw(), "USD")
        self.assertEqual(account["positions"][0]["weight_pct"], 80)
        self.assertEqual(account["positions"][0]["position_pnl_base"], 200)
        self.assertAlmostEqual(account["positions"][0]["pnl_pct"], 33.3333, places=4)
        quality = data_quality(account, {"errors": []})
        self.assertEqual(quality["status"], "pass")

    def test_futu_positions_are_merged_and_converted(self):
        raw = self.raw()
        raw["exchange_rates"] = {"exchanges": [{"base_currency": "USD", "other_currency": "HKD", "average_rate": ".125"}]}
        raw["futu"] = {
            "captured_at": "2026-01-01T00:00:01+00:00", "status": "ok",
            "accounts": [{"currency": "HKD", "total_assets": 800, "cash": 400, "market_val": 400}],
            "positions": [{"symbol": "DEMO.US", "name": "DEMO", "quantity": 10, "cost_price": 6, "market_price": 5, "market_value": 50, "unrealized_pnl": -10, "pnl_pct": -16.67, "currency": "USD"}],
        }
        account = normalize_account(raw, "USD")
        self.assertEqual(account["net_assets"], 1100)
        self.assertEqual(account["positions"][1]["broker"], "富途")
        self.assertEqual(account["positions"][1]["position_pnl_base"], -10)
        self.assertEqual(len(account["broker_accounts"]), 2)

    def test_futu_symbol_conversion(self):
        self.assertEqual(longbridge_symbol("US.DEMO"), "DEMO.US")
        self.assertEqual(longbridge_symbol("US.PDD260828P85000"), "PDD260828P085000.US")

    def test_quick_refresh_preserves_slow_modules(self):
        raw = self.raw()
        payload = {
            "generated_at": "2026-01-01T00:00:00+00:00",
            "raw": {"account": raw}, "normalized": {"account": normalize_account(raw, "USD")},
            "risk": {"position_metrics": []},
            "quality": {"status": "pass", "checks": [{"name": "市场评分层覆盖", "status": "pass"}]},
            "market_score": {"score": 77}, "errors": [], "lineage": [],
        }
        config = {
            "base_currency": "USD", "risk_clusters": {},
            "risk": {"position_warning_pct": 20, "cluster_warning_pct": 40, "cash_floor_pct": 10, "margin_buffer_warning_pct": 25, "option_expiry_warning_days": 30},
            "stress_scenarios": [],
        }
        result = merge_account_payload(payload, raw, [], [], config, "2026-01-01T00:00:01+00:00")
        self.assertEqual(result["generated_at"], "2026-01-01T00:00:00+00:00")
        self.assertEqual(result["market_score"]["score"], 77)
        self.assertEqual(result["account_refreshed_at"], raw["captured_at"])
        self.assertEqual(result["account_attempted_at"], "2026-01-01T00:00:01+00:00")


class RiskTest(unittest.TestCase):
    def test_beta(self):
        bench = [0.01, -0.02, 0.005] * 10
        asset = [x * 1.5 for x in bench]
        self.assertAlmostEqual(beta(asset, bench), 1.5, places=2)

    def test_stress_and_clusters(self):
        account = {"net_assets": 1000, "cash": 200, "positions": [{"symbol": "NVDA.US", "asset_type": "equity", "option": None, "market_value_base": 800, "weight_pct": 80}]}
        config = {"risk_clusters": {"AI": ["NVDA.US"]}, "risk": {"position_warning_pct": 20, "cluster_warning_pct": 40, "cash_floor_pct": 10, "margin_buffer_warning_pct": 25, "option_expiry_warning_days": 30}, "stress_scenarios": [{"name": "test", "default_shock": -0.1, "cluster_shocks": {"AI": -0.2}}]}
        result = portfolio_risk(account, {"NVDA.US": [], "SPY.US": []}, config)
        self.assertEqual(result["stress_tests"][0]["estimated_pnl"], -160)
        self.assertEqual(result["clusters"][0]["cluster"], "AI")


class MarketTest(unittest.TestCase):
    def candles(self, count=260):
        return [{"timestamp": f"2025-01-{(i % 28) + 1:02d}", "close": str(100 + i)} for i in range(count)]

    def test_deviation(self):
        self.assertEqual(len(deviation_series(self.candles(), 200)), 61)

    def test_missing_weight_renormalizes(self):
        markets = {"SPY.US": {"trend_deviation_percentile": 20}, "QQQ.US": {"trend_deviation_percentile": 40}, ".VIX.US": {"trend_deviation_percentile": 80}}
        config = {"market_score": {"weights": {"valuation": .3, "rates": .2, "trend": .25, "sentiment": .25}}}
        model = market_model(markets, {"current": [{"field": "Sentiment", "value": "20"}]}, {}, config)
        self.assertAlmostEqual(model["available_weight"], .5)
        self.assertIsNotNone(model["score"])


class ResearchTest(unittest.TestCase):
    def test_three_dcf_scenarios_are_ordered(self):
        rows = dcf_scenarios(100, 10, [
            {"scenario": "熊市", "growth": .08, "discount_rate": .12, "terminal_growth": .025},
            {"scenario": "基准", "growth": .15, "discount_rate": .10, "terminal_growth": .03},
            {"scenario": "牛市", "growth": .22, "discount_rate": .09, "terminal_growth": .035},
        ])
        self.assertEqual([row["scenario"] for row in rows], ["熊市", "基准", "牛市"])
        self.assertLess(rows[0]["value_per_share_before_net_cash"], rows[2]["value_per_share_before_net_cash"])


class OptionRadarTest(unittest.TestCase):
    def test_tenbagger_call_expiry_target(self):
        result = tenbagger_expiry_math("C", 120, 2, 100)
        self.assertEqual(result["target_underlying"], 140)
        self.assertEqual(result["required_move_pct"], 40)

    def test_tenbagger_put_impossible_below_zero(self):
        result = tenbagger_expiry_math("P", 20, 3, 25)
        self.assertFalse(result["mathematically_possible"])

    def test_value_call_exposes_capital_and_time_cost(self):
        result = long_call_expiry_math(80, 25, 100, delta=.75, theta=-.02)
        self.assertEqual(result["break_even"], 105)
        self.assertEqual(result["extrinsic_pct"], 5)
        self.assertEqual(result["capital_used_pct"], 25)
        self.assertEqual(result["max_loss_per_contract"], 2500)

    def test_value_call_timing_exposes_pullback_without_claiming_mispricing(self):
        candles = [{"close": str(100 + i)} for i in range(60)]
        result = long_call_timing(candles, spot=130)
        self.assertLess(result["drawdown_60d_pct"], -10)
        self.assertLess(result["return_20d_pct"], 0)

    def test_straddle_uses_both_premiums_for_breakevens(self):
        result = straddle_expiry_math(100, 4, 5, 100, days=45, average_iv=.30)
        self.assertEqual(result["combined_entry"], 9)
        self.assertEqual(result["upper_break_even"], 109)
        self.assertEqual(result["lower_break_even"], 91)
        self.assertEqual(result["max_loss_per_pair"], 900)

    def test_realized_volatility_requires_21_closes(self):
        self.assertIsNone(realized_volatility([{"close": str(100 + i)} for i in range(20)]))
        self.assertIsNotNone(realized_volatility([{"close": str(100 + i)} for i in range(21)]))


class StockOpportunityTest(unittest.TestCase):
    def test_anomaly_symbol(self):
        self.assertEqual(anomaly_symbol("ST/US/NVDA"), "NVDA.US")
        self.assertEqual(anomaly_symbol("ETF/US/QQQ"), "QQQ.US")

    def test_split_prints_are_grouped_into_large_buy(self):
        trades = [
            {"time": "2026-01-01 14:30:00", "price": "100", "volume": "600", "direction": "Up"},
            {"time": "2026-01-01 14:30:00", "price": "100", "volume": "500", "direction": "Up"},
            {"time": "2026-01-01 14:30:01", "price": "99", "volume": "100", "direction": "Down"},
        ]
        result = large_trade_analysis(trades, 100_000, .5)
        self.assertEqual(result["large_buy_count"], 1)
        self.assertEqual(result["large_buy_notional"], 110_000)
        self.assertEqual(result["large_buy_share_pct"], 100)

    def test_average_daily_turnover_excludes_latest_partial_session(self):
        candles = [{"turnover": str(value)} for value in range(1, 22)]
        self.assertEqual(average_daily_turnover(candles, 20), 10.5)

    def test_adv_ratio_can_raise_large_order_threshold(self):
        trades = [{"time": "2026-01-01 14:30:00", "price": "100", "volume": "6000", "direction": "Up"}]
        result = large_trade_analysis(trades, 100_000, .5, adv20_turnover=2_000_000_000, adv_ratio=.0005)
        self.assertEqual(result["large_notional_threshold"], 1_000_000)
        self.assertEqual(result["large_buy_count"], 0)
        self.assertEqual(result["adv_ratio_pct"], .05)

    def test_capital_share_and_score(self):
        share = capital_large_buy_share({"capital_in": {"large": "60"}, "capital_out": {"large": "40"}})
        self.assertEqual(share, 60)
        score = opportunity_score(2, {"large_buy_count": 2, "large_buy_share_pct": 70}, share, 2)
        self.assertGreater(score, 50)




class AlertTest(unittest.TestCase):
    @staticmethod
    def payload(buffer_pct=9.5, highs=(), quality="pass", options_status="ok"):
        return {
            "risk": {"margin_buffer_pct": buffer_pct, "warnings": [{"level": "high", "message": m} for m in highs]},
            "quality": {"status": quality},
            "options": {"status": options_status},
        }

    @staticmethod
    def config(expires=None):
        cfg = {"alerts": {"enabled": True, "remind_hours": 24, "margin_buffer_critical_pct": 10}, "risk": {"margin_buffer_warning_pct": 25}, "options": {}}
        if expires:
            cfg["options"]["opra_openapi_expires"] = expires
        return cfg

    def test_critical_buffer_fires_once_within_window(self):
        from alerts import evaluate_alerts
        messages, state = evaluate_alerts(self.payload(), self.config(), {})
        self.assertTrue(any("维持保证金缓冲" in m for m in messages))
        again, _ = evaluate_alerts(self.payload(), self.config(), state)
        self.assertFalse(any("保证金安全垫" in m for m in again))

    def test_worsening_crossing_forces_push(self):
        from alerts import evaluate_alerts
        _, state = evaluate_alerts(self.payload(buffer_pct=20), self.config(), {})
        messages, _ = evaluate_alerts(self.payload(buffer_pct=9.0), self.config(), state)
        self.assertTrue(any("低于临界值" in m for m in messages))

    def test_new_high_warning_pushes_and_dedups(self):
        from alerts import evaluate_alerts
        messages, state = evaluate_alerts(self.payload(buffer_pct=30, highs=("A 仓位 120%",)), self.config(), {})
        self.assertTrue(any("新增高风险" in m for m in messages))
        again, _ = evaluate_alerts(self.payload(buffer_pct=30, highs=("A 仓位 120%",)), self.config(), state)
        self.assertEqual(again, [])

    def test_opra_milestone_fires_once(self):
        from alerts import evaluate_alerts
        from datetime import datetime, timedelta, timezone
        now = datetime(2026, 8, 9, tzinfo=timezone.utc)
        messages, state = evaluate_alerts(self.payload(buffer_pct=30), self.config(expires="2026-08-14"), {}, now=now)
        self.assertTrue(any("OPRA" in m for m in messages))
        again, _ = evaluate_alerts(self.payload(buffer_pct=30), self.config(expires="2026-08-14"), state, now=now + timedelta(days=1))
        self.assertFalse(any("OPRA" in m for m in again))


class ForwardReturnTest(unittest.TestCase):
    def test_returns_use_closes_after_signal(self):
        from opportunities import forward_returns
        candles = [
            {"time": "2026-07-20 04:00:00", "close": "100"},  # 信号前收盘（北京时间）
            {"time": "2026-07-21 04:00:00", "close": "110"},
            {"time": "2026-07-22 04:00:00", "close": "120"},
        ]
        fwd = forward_returns(candles, "2026-07-20 10:00:00+00:00", 100.0, horizons=(1, 2, 5))
        self.assertEqual(fwd[1], 10.0)
        self.assertEqual(fwd[2], 20.0)
        self.assertIsNone(fwd[5])

    def test_missing_price_returns_none(self):
        from opportunities import forward_returns
        self.assertEqual(forward_returns([], "2026-07-20 10:00:00+00:00", None), {1: None, 5: None, 20: None})


if __name__ == "__main__":
    unittest.main()
