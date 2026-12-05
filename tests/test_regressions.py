import copy
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import alerts
import quick_refresh as quick
import refresh
import storage
from core import now_utc, load_config
from normalize import normalize_account, parse_option_symbol, data_quality, module_time
from risk import portfolio_risk
from refresh_jobs import RefreshJobs
from freshness import health_summary
import test_workbench


def raw_fixture():
    raw = test_workbench.NormalizeTest().raw()
    raw["assets"] = [{"currency": "USD", "buy_power": -50, "init_margin": 1100, "maintenance_margin": 800}]
    return raw


def futu_summary(key="futu-0", value=100):
    return {"account_key": key, "currency": "USD", "total_assets": value,
            "cash": 0, "market_val": value, "buy_power": 100, "initial_margin": 50,
            "maintenance_margin": 40, "unrealized_pl": None}


def futu_position(key="futu-0", **kwargs):
    return {"account_key": key, "symbol": "DEMO.US", "currency": "USD", "quantity": 10,
            "market_price": 10, "market_value": 100, "cost_price": 12,
            "position_pnl": -20, "today_pnl": 0, **kwargs}


class AccountingRegression(unittest.TestCase):
    def test_separate_buy_power_and_gap(self):
        raw = raw_fixture()
        raw["futu"] = {"status": "ok", "captured_at": raw["captured_at"],
                       "accounts": [futu_summary()], "positions": [futu_position()]}
        account = normalize_account(raw, "USD")
        self.assertIsNone(account["buy_power"])
        self.assertEqual(account["broker_accounts"][0]["buy_power"], -50)
        self.assertEqual(account["broker_accounts"][0]["initial_margin_gap"], 100)
        self.assertEqual(account["position_pnl"], 180)
        self.assertIsNone(account["unrealized_pnl_average"])

    def test_zero_and_empty_are_not_old_data(self):
        raw = raw_fixture()
        raw["portfolio"]["holdings"] = []
        raw["positions"] = [{"symbol": "OLD.US"}]
        raw["assets"][0]["buy_power"] = 0
        raw["portfolio"]["overview"]["credit_limit"] = 900
        account = normalize_account(raw, "USD")
        self.assertEqual(account["positions"], [])
        self.assertEqual(account["broker_accounts"][0]["buy_power"], 0)

    def test_missing_fx_does_not_become_zero_nav(self):
        raw = raw_fixture()
        raw["futu"] = {"accounts": [{"currency": "EUR", "total_assets": 900}], "status": "ok"}
        self.assertIsNone(normalize_account(raw, "USD")["net_assets"])

    def test_cost_basis_and_validity_are_separate(self):
        raw = raw_fixture()
        raw["futu"] = {"accounts": [futu_summary()], "positions": [futu_position(
            position_pnl=400, unrealized_pl=200, average_cost=10, diluted_cost=8)]}
        position = normalize_account(raw, "USD")["positions"][-1]
        self.assertEqual(position["position_pnl_base"], 400)
        self.assertEqual(position["unrealized_pnl_base"], 200)
        raw["futu"]["positions"][0]["pl_val_valid"] = False
        self.assertIsNone(normalize_account(raw, "USD")["position_pnl"])

    def test_multiple_accounts_reconcile_independently(self):
        raw = raw_fixture()
        raw["futu"] = {"status": "ok", "captured_at": raw["captured_at"],
            "accounts": [futu_summary("a"), futu_summary("b",200)],
            "positions": [futu_position("a"), futu_position("b", market_value=200)]}
        account = normalize_account(raw, "USD")
        check = next(x for x in data_quality(account, {})["checks"] if x["name"] == "分券商持仓对账")
        self.assertEqual(check["status"], "pass")

    def test_option_short_code_and_invalid_date(self):
        self.assertEqual(parse_option_symbol("NIO260102C7000.US")["strike"], 7)
        self.assertIsNone(parse_option_symbol("NIO261302C7000.US"))
        self.assertIsNone(parse_option_symbol("700260102C7000.HK"))

    def test_side_long_overrides_negative_raw_quantity(self):
        raw = raw_fixture()
        raw["futu"] = {"accounts": [futu_summary()], "positions": [futu_position(quantity=-1, position_side="LONG")]}
        row = normalize_account(raw,"USD")["positions"][-1]
        self.assertEqual(row["quantity"], 1)
        self.assertTrue(row["direction_conflict"])

    def test_unknown_multiact_cache_pnl_stays_unknown(self):
        raw=raw_fixture()
        row=futu_position()
        del row["account_key"]
        raw["futu"]={"accounts":[futu_summary("a"),futu_summary("b")],"positions":[row]}
        self.assertIsNone(normalize_account(raw,"USD")["position_pnl"])


class RiskRegression(unittest.TestCase):
    def risk(self, account):
        return portfolio_risk(account, {}, load_config())

    def test_missing_value_is_partial(self):
        account=normalize_account(raw_fixture(),"USD")
        account["positions"][0]["market_value_base"]=None
        result=self.risk(account)
        self.assertIsNone(result["gross_exposure"])
        self.assertIsNone(result["implicit_leverage"])
        self.assertTrue(all(s["status"]=="partial" for s in result["stress_tests"]))

    def test_hhi_aggregates_same_security(self):
        account=normalize_account(raw_fixture(),"USD")
        row=copy.deepcopy(account["positions"][0])
        account["positions"].append(row)
        self.assertEqual(self.risk(account)["hhi"],10000)

    def test_cross_account_call_is_not_covered(self):
        account=normalize_account(raw_fixture(),"USD")
        account["positions"][0].update(symbol="NIO.US",quantity=100)
        account["positions"].append({"symbol":"NIO270115C7000.US","asset_type":"option",
            "option":parse_option_symbol("NIO270115C7000.US"),"quantity":-1,"market_value_base":-100,
            "account_key":"unassigned","currency":"USD"})
        result=self.risk(account)
        self.assertIn("归属未核验",result["options"][0]["coverage"])
        self.assertTrue(all(s["estimated_pnl"] is None for s in result["stress_tests"]))

    def test_nonpositive_nav_explicit_warning(self):
        account=normalize_account(raw_fixture(),"USD")
        account["net_assets"]=-1
        risk=self.risk(account)
        self.assertIsNone(risk["implicit_leverage"])
        self.assertTrue(any("净资产非正" in w["message"] for w in risk["warnings"]))


class FreshnessRegression(unittest.TestCase):
    def test_cached_call_preserves_original_time(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(refresh,"DATA_DIR",Path(folder)):
            stamp=(now_utc()-timedelta(hours=3)).isoformat()
            path=Path(folder)/"cache"/"lb-demo.json"
            path.parent.mkdir()
            path.write_text(json.dumps({"fetched_at":stamp,"data":[1]}))
            lineage=[]
            self.assertEqual(refresh.cached_call([],lineage,"demo",20000,lambda: self.fail("cache miss"),[]),[1])
            self.assertEqual(lineage[0]["captured_at"],stamp)

    def test_repeated_empty_results_preserve_true_time(self):
        with tempfile.TemporaryDirectory() as folder:
            directory=Path(folder)
            raw=raw_fixture()
            stamp=(now_utc()-timedelta(days=3)).isoformat()
            raw["captured_at"]=stamp
            payload={"raw":{"account":raw},"normalized":{"account":normalize_account(raw,"USD")},
                     "risk":{},"quality":{"checks":[]},"errors":[],"lineage":[],"generated_at":stamp}
            (directory/"latest.json").write_text(json.dumps(payload))
            with patch.object(quick,"DATA_DIR",directory), patch.object(quick.LongbridgeClient,"run",return_value={}), \
                 patch.object(quick,"fetch_futu_account",side_effect=quick.FutuError("offline")), \
                 patch.object(quick,"record_nav",return_value={"recorded":False}),patch.object(quick,"nav_history",return_value={}):
                for _ in range(3):
                    quick.quick_refresh()
                    current=json.loads((directory/"latest.json").read_text())["raw"]["account"]
                    self.assertEqual(module_time(current,"portfolio"),stamp)

    def test_health_does_not_trust_fresh_file(self):
        a=normalize_account(raw_fixture(),"USD")
        a["broker_accounts"][0]["status"]="fallback"
        result=health_summary({"normalized":{"account":a},"generated_at":now_utc().isoformat()}, {"status":"complete"})
        self.assertEqual(result["data"]["status"],"degraded")

    def test_rate_lineage_uses_cache_time(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/"fred.json"
            path.write_text(json.dumps({"fetched_at":"2026-01-01T00:00:00+00:00","rows":[{"date":"2025-12-31"}]}))
            self.assertEqual(refresh.rate_lineage("x","FRED",path)["captured_at"],"2026-01-01T00:00:00+00:00")


class NavRegression(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.directory=Path(self.temp.name)
        self.p1=patch.object(storage,"DATA_DIR",self.directory);self.p1.start()
        self.p2=patch.object(storage,"DB_PATH",self.directory/"test.sqlite");self.p2.start()
    def tearDown(self):
        self.p2.stop();self.p1.stop();self.temp.cleanup()
    def snapshot(self,value,at=None):
        account=normalize_account(raw_fixture(),"USD")
        account["net_assets"]=value
        account["broker_accounts"][0]["net_assets"]=value
        return {"generated_at":at or now_utc().isoformat(),"normalized":{"account":account}}
    def test_fallback_not_recorded(self):
        snapshot=self.snapshot(100)
        snapshot["normalized"]["account"]["broker_accounts"][0]["status"]="fallback"
        self.assertFalse(storage.record_nav(snapshot)["recorded"])
        self.assertEqual(storage.nav_history()["days"],0)
    def test_current_point_visible_and_not_return(self):
        storage.record_nav(self.snapshot(100))
        h=storage.nav_history()
        self.assertEqual(h["points"][-1]["net_assets"],100)
        self.assertFalse(h["performance_available"])
    def test_filter_before_daily_latest(self):
        good=self.snapshot(100,(now_utc()-timedelta(minutes=3)).isoformat())
        storage.record_nav(good)
        bad=self.snapshot(900)
        bad["normalized"]["account"]["broker_accounts"][0]["status"]="fallback"
        with storage.connect() as db:
            db.execute("INSERT INTO nav_snapshots VALUES(?,?,?,?,?)",
                (bad["generated_at"],900,0,"USD",json.dumps(bad["normalized"]["account"],ensure_ascii=False)))
        h=storage.nav_history()
        self.assertEqual(h["points"][-1]["net_assets"],100)
        self.assertEqual(h["excluded_count"],1)


class JobRegression(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
    def tearDown(self):
        if hasattr(self,"jobs"): self.jobs.shutdown()
        self.temp.cleanup()
    def create(self,delay=.08,timeout=2):
        def command(state,path):
            code="import time,json,pathlib;time.sleep("+str(delay)+");pathlib.Path("+repr(str(path))+").write_text(json.dumps({'kind':"+repr(state["kind"])+",'errors':[]}))"
            return [sys.executable,"-c",code]
        self.jobs=RefreshJobs(self.temp.name,{"quick":timeout,"full":timeout},command)
        return self.jobs
    def wait(self,job):
        deadline=time.monotonic()+4
        while time.monotonic()<deadline:
            result=self.jobs.snapshot(job["job_id"])
            if result["status"] not in ("running","queued"):return result
            time.sleep(.01)
        self.fail("job stuck")
    def test_full_is_reused_for_quick(self):
        jobs=self.create()
        first=jobs.start("full")
        self.assertEqual(first["job_id"],jobs.start("quick")["job_id"])
        self.assertEqual(self.wait(first)["status"],"complete")
    def test_full_queued_once_behind_quick(self):
        jobs=self.create()
        quick_job=jobs.start("quick");full=jobs.start("full")
        self.assertEqual(full["status"],"queued")
        self.assertEqual(full["job_id"],jobs.start("full")["job_id"])
        self.wait(quick_job);self.wait(full)
        self.assertEqual(jobs.snapshot(quick_job["job_id"])["kind"],"quick")
    def test_timeout_terminates_and_unlocks_queue(self):
        jobs=self.create(delay=.3,timeout=.05)
        first=jobs.start("quick")
        self.assertEqual(self.wait(first)["status"],"timeout")
        second=jobs.start("quick")
        self.assertNotEqual(first["job_id"],second["job_id"])
        self.wait(second)
    def test_latest_snapshot_not_always_full(self):
        jobs=self.create()
        first=jobs.start("full");self.wait(first)
        second=jobs.start("quick");self.wait(second)
        self.assertEqual(jobs.snapshot()["job_id"],second["job_id"])


class NotificationRegression(unittest.TestCase):
    def test_failed_delivery_stays_pending_until_success(self):
        config={"alerts":{"enabled":True,"target":"mock"},"risk":{}}
        payload={"risk":{"warnings":[{"level":"high","message":"fixture risk"}]}}
        with tempfile.TemporaryDirectory() as folder,patch.object(alerts,"ALERT_STATE_PATH",Path(folder)/"alerts.json"),patch.dict(os.environ,{"WORKBENCH_DISABLE_NOTIFICATIONS":"0"}):
            with patch.object(alerts,"push_telegram",return_value=False):
                first=alerts.process_alerts(payload,config)
                second=alerts.process_alerts(payload,config)
            self.assertEqual(first["pending"],1)
            self.assertEqual(second["pending"],1)
            with patch.object(alerts,"push_telegram",return_value=False):
                failed=alerts.dispatch_alerts(config)
            self.assertEqual(failed["pending"],1)
            with patch.object(alerts,"push_telegram",return_value=True):
                third=alerts.dispatch_alerts(config,now=now_utc()+timedelta(minutes=2))
            self.assertEqual(third["pending"],0)
            self.assertEqual(third["status"],"ready")


if __name__=="__main__":
    unittest.main()
