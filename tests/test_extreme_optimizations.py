from __future__ import annotations

import gzip
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

import backups
import core
import longbridge_client
import normalize
import performance
import refresh
import risk
import server
import signal_store
import storage


def _raw_account_with_option(option_holding: dict, *, market_cap: float = 21500.0, net_assets: float = 31500.0) -> dict:
    return {
        "captured_at": "2026-12-02T09:22:06+00:00",
        "attempted_at": "2026-12-02T09:22:06+00:00",
        "module_success_at": {"portfolio": "2026-12-02T09:22:06+00:00", "assets": "2026-12-02T09:22:06+00:00"},
        "exchange_rates": {"rates": [{"from": "USD", "to": "USD", "rate": "1"}]},
        "assets": [{"currency": "USD", "net_assets": str(net_assets), "total_cash": "10000.00",
                    "buy_power": "20000.00", "init_margin": "8000.00", "maintenance_margin": "6000.00"}],
        "portfolio": {
            "overview": {"currency": "USD", "total_asset": str(net_assets), "market_cap": str(market_cap),
                         "total_cash": "10000.00", "total_pl": "1000.00", "total_today_pl": "0", "margin_call": "0"},
            "holdings": [
                {"symbol": "AAPL.US", "name": "Apple Inc", "currency": "USD", "quantity": "100",
                 "available_quantity": "100", "cost_price": "190.000", "market_price": "200.000",
                 "market_value": "20000.000", "market_value_usd": "20000.000", "prev_close": "198.000"},
                option_holding,
            ],
        },
        "orders": [],
        "executions": [],
        "fallbacks": [],
    }


class OptionValuationAndReconciliationTest(unittest.TestCase):
    def test_unquoted_option_fallback_never_fabricates_minus_99_pct(self):
        raw = _raw_account_with_option({
            "symbol": "AAPL270115C250000.US", "name": "AAPL 270115 250 Call", "currency": "USD",
            "quantity": "10", "available_quantity": "10", "cost_price": "2.000",
            "market_price": "2.000", "market_value": "20.000", "market_value_usd": "20.000", "prev_close": None,
        })
        account = normalize.normalize_account(raw, "USD")
        opt = next(p for p in account["positions"] if p["symbol"] == "AAPL270115C250000.US")
        self.assertEqual(opt["valuation_status"], "unquoted_option")
        self.assertIsNone(opt["price"])
        self.assertIsNone(opt["market_value"])
        self.assertIsNone(opt["market_value_base"])
        self.assertIsNone(opt["position_pnl_base"])
        self.assertIsNone(opt["pnl_pct"])
        self.assertIsNone(opt["weight_pct"])
        self.assertEqual(opt["cost_value_base"], 2000.0)
        self.assertEqual(opt["raw_market_value"], 20.0)
        self.assertIsNone(account["position_pnl"])
        self.assertEqual(account["known_position_pnl"], 1000.0)
        self.assertEqual(account["unquoted_positions"], ["AAPL270115C250000.US"])

        quality = normalize.data_quality(account, {"errors": []})
        fx_check = next(c for c in quality["checks"] if c["name"] == "汇率覆盖")
        self.assertEqual(fx_check["status"], "pass")
        self.assertEqual(fx_check["missing"], [])
        broker_check = next(c for c in quality["checks"] if c["name"] == "分券商持仓对账")
        lb = broker_check["actual"][0]
        self.assertEqual(lb["reconciliation_state"], "unquoted_option_gap")
        self.assertEqual(lb["quoted_calculated"], 20000.0)
        self.assertEqual(lb["implied_unquoted_market_value"], 1500.0)
        self.assertIn("AAPL270115C250000.US", lb["explanation"])
        pnl_check = next(c for c in quality["checks"] if c["name"] == "持仓盈亏对账")
        self.assertEqual(pnl_check["known_actual"], 1000.0)

    def test_quoted_option_missing_100x_multiplier_is_adjusted(self):
        raw = _raw_account_with_option({
            "symbol": "AAPL270115C250000.US", "name": "AAPL 270115 250 Call", "currency": "USD",
            "quantity": "10", "available_quantity": "10", "cost_price": "2.000",
            "market_price": "2.370", "market_value": "23.700", "market_value_usd": "23.700", "prev_close": "2.500",
        }, market_cap=22370.0)
        account = normalize.normalize_account(raw, "USD")
        opt = next(p for p in account["positions"] if p["symbol"] == "AAPL270115C250000.US")
        self.assertEqual(opt["valuation_status"], "multiplier_adjusted")
        self.assertEqual(opt["price"], 2.37)
        self.assertEqual(opt["market_value_base"], 2370.0)
        self.assertEqual(opt["cost_value_base"], 2000.0)
        self.assertEqual(opt["position_pnl_base"], 370.0)
        self.assertEqual(opt["pnl_pct"], 18.5)
        quality = normalize.data_quality(account, {"errors": []})
        self.assertEqual(next(c for c in quality["checks"] if c["name"] == "持仓市值对账")["status"], "pass")

    def test_already_scaled_option_is_not_double_multiplied(self):
        raw = _raw_account_with_option({
            "symbol": "AAPL270115C250000.US", "name": "AAPL 270115 250 Call", "currency": "USD",
            "quantity": "10", "available_quantity": "10", "cost_price": "2.000",
            "market_price": "2.370", "market_value": "2370.000", "market_value_usd": "2370.000", "prev_close": "2.500",
        }, market_cap=22370.0)
        account = normalize.normalize_account(raw, "USD")
        opt = next(p for p in account["positions"] if p["symbol"] == "AAPL270115C250000.US")
        self.assertEqual(opt["valuation_status"], "quoted")
        self.assertEqual(opt["market_value_base"], 2370.0)
        self.assertEqual(opt["position_pnl_base"], 370.0)

    def test_short_option_missing_multiplier_preserves_sign(self):
        raw = _raw_account_with_option({
            "symbol": "AAPL270115P150000.US", "name": "AAPL Put", "currency": "USD",
            "quantity": "-10", "available_quantity": "-10", "cost_price": "3.000",
            "market_price": "2.500", "market_value": "-25.000", "market_value_usd": "-25.000", "prev_close": "2.800",
        }, market_cap=17500.0)
        account = normalize.normalize_account(raw, "USD")
        opt = next(p for p in account["positions"] if p["symbol"] == "AAPL270115P150000.US")
        self.assertEqual(opt["valuation_status"], "multiplier_adjusted")
        self.assertEqual(opt["market_value_base"], -2500.0)
        self.assertEqual(opt["cost_value_base"], -3000.0)
        self.assertEqual(opt["position_pnl_base"], 500.0)

    def test_risk_emits_option_expiry_and_unquoted_warnings(self):
        soon = (date.today() + timedelta(days=10)).strftime("%y%m%d")
        sym = f"AAPL{soon}C250000.US"
        raw = _raw_account_with_option({
            "symbol": sym, "name": "AAPL Soon Call", "currency": "USD",
            "quantity": "10", "available_quantity": "10", "cost_price": "2.000",
            "market_price": "2.000", "market_value": "20.000", "market_value_usd": "20.000", "prev_close": None,
        })
        account = normalize.normalize_account(raw, "USD")
        rk = risk.portfolio_risk(account, {}, core.load_config())
        msgs = [w["message"] for w in rk["warnings"]]
        self.assertTrue(any(sym in m and "到期" in m for m in msgs))
        self.assertTrue(any("缺少实时报价" in m and sym in m for m in msgs))
        self.assertIsNone(rk["implicit_leverage"])


class QuotaAuthAndErrorParsingTest(unittest.TestCase):
    def test_error_code_and_kind_classification(self):
        e_space = longbridge_client.LongbridgeError(["assets"], "Error: API error (code 401102): the access token has been revoked")
        self.assertEqual(e_space.code, "401102")
        self.assertEqual(e_space.kind, "auth_error")

        e_eq = longbridge_client.LongbridgeError(["pnl"], "Error: openapi error: code=401102: the access token has been revoked")
        self.assertEqual(e_eq.code, "401102")
        self.assertEqual(e_eq.kind, "auth_error")

        e_quota = longbridge_client.LongbridgeError(["kline"], "Error: WebSocket error (status=7, code=301607): history candlestick symbol count out of limit, requested:1000/limit:1000")
        self.assertEqual(e_quota.code, "301607")
        self.assertEqual(e_quota.kind, "quota_exceeded")

        e_nf = longbridge_client.LongbridgeError(["depth"], "Error: WebSocket error (status=7, code=301603): quote not found")
        self.assertEqual(e_nf.code, "301603")
        self.assertEqual(e_nf.kind, "not_found")

    def test_kline_quota_state_resets_next_month(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            with patch.object(refresh, "DATA_DIR", data_dir):
                nov = datetime(2026, 11, 6, 20, 0, tzinfo=timezone.utc)
                st = refresh.record_kline_quota_exhausted("code=301607 limit", nov)
                self.assertTrue(st["active"])
                self.assertTrue(refresh.kline_quota_status(datetime(2026, 11, 30, 23, 0, tzinfo=timezone.utc))["active"])
                self.assertFalse(refresh.kline_quota_status(datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc))["active"])

    def test_cached_call_caches_301603_not_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            calls = {"n": 0}
            def failing():
                calls["n"] += 1
                raise longbridge_client.LongbridgeError(["depth", "X"], "Error: WebSocket error (status=7, code=301603): quote not found")
            with patch.object(refresh, "DATA_DIR", data_dir):
                errors, lineage = [], []
                refresh.cached_call(errors, lineage, "options:X:depth", 120, failing, {}, cache_not_found_seconds=600)
                refresh.cached_call(errors, lineage, "options:X:depth", 120, failing, {}, cache_not_found_seconds=600)
                self.assertEqual(calls["n"], 1)
                self.assertEqual(len(errors), 1)
                self.assertEqual(lineage[-1]["status"], "not_found_cached")

    def test_pending_signal_rows_prioritize_confirmed_and_defer_preserves_attempts(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test.sqlite3"
            factory = lambda: sqlite3.connect(db_path)
            now = datetime(2026, 11, 10, 22, 0, tzinfo=timezone.utc)
            signal_store.record_signal_batch("2026-11-05", [
                {"kind": "stock", "symbol": "AAA.US", "signal": "watch", "price": 10.0,
                 "event_at": "2026-11-05T15:00:00Z", "quote_at": "2026-11-05T15:00:10Z", "observed_at": "2026-11-05T15:00:15Z"},
                {"kind": "stock", "symbol": "ZZZ.US", "signal": "confirmed", "price": 20.0,
                 "event_at": "2026-11-05T15:00:00Z", "quote_at": "2026-11-05T15:00:10Z", "observed_at": "2026-11-05T15:00:15Z"},
            ], connect_factory=factory, now=now)
            rows = signal_store.pending_signal_rows(connect_factory=factory, now=now, limit_symbols=1)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["symbol"], "ZZZ.US")
            deferred = signal_store.defer_signal_evaluations([rows[0]["id"]], "2026-12-01T00:05:00+00:00", "kline_quota_301607", connect_factory=factory, now=now)
            self.assertEqual(deferred, 1)
            with sqlite3.connect(db_path) as db:
                attempts, err, nxt = db.execute("SELECT attempts, last_error, next_attempt_at FROM signal_events_v4 WHERE id=?", (rows[0]["id"],)).fetchone()
            self.assertEqual(attempts, 0)
            self.assertEqual(err, "kline_quota_301607")
            self.assertEqual(nxt, "2026-12-01T00:05:00+00:00")

    def test_auth_401102_short_circuits_refresh_downstream_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            db_path = data_dir / "workbench.sqlite3"
            calls = []
            class FakeClient:
                def __init__(self, timeout=45):
                    pass
                def run(self, command, args=()):
                    calls.append(command)
                    raise longbridge_client.LongbridgeError([command], "Error: API error (code 401102): the access token has been revoked")
            with patch.object(core, "DATA_DIR", data_dir), patch.object(core, "DB_PATH", db_path), \
                 patch.object(storage, "DATA_DIR", data_dir), patch.object(storage, "DB_PATH", db_path), \
                 patch.object(refresh, "DATA_DIR", data_dir), patch.object(refresh, "LongbridgeClient", FakeClient):
                result = refresh.refresh()
            # Only the initial 4 account jobs run; no positions, kline, quote, anomaly, option, etc.
            self.assertEqual(set(calls), {"assets", "portfolio", "order", "exchange-rate"})
            self.assertEqual(result["quality"]["status"], "fail")
            self.assertTrue(any(c["name"] == "券商登录令牌" and c["status"] == "fail" for c in result["quality"]["checks"]))


class StorageCompressionAndBackupRotationTest(unittest.TestCase):
    def test_gzip_snapshot_roundtrip_and_fallback_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            snap = data_dir / "snapshots" / "20261202T100000Z.json.gz"
            payload = {"raw": {"account": {"module_success_at": {"portfolio": "2026-12-02T10:00:00+00:00"},
                                           "portfolio": {"overview": {"total_asset": "100"}}}}}
            core.write_json_gz_atomic(snap, payload)
            self.assertEqual(snap.stat().st_mode & 0o777, 0o600)
            self.assertEqual(core.read_json_maybe_gz(snap), payload)
            with patch.object(refresh, "DATA_DIR", data_dir):
                val, ts = refresh.last_good_account_module("portfolio")
            self.assertEqual(val["overview"]["total_asset"], "100")
            self.assertEqual(ts, "2026-12-02T10:00:00+00:00")

    def test_prune_snapshots_cache_and_jobs_respect_protections(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            old_ts = (core.now_utc() - timedelta(days=30)).timestamp()
            # Snapshots (.json and .json.gz)
            sdir = data_dir / "snapshots"; sdir.mkdir()
            old_j = sdir / "old.json"; old_j.write_text("{}")
            old_g = sdir / "old.json.gz"; core.write_json_gz_atomic(old_g, {})
            new_g = sdir / "new.json.gz"; core.write_json_gz_atomic(new_g, {})
            os.utime(old_j, (old_ts, old_ts)); os.utime(old_g, (old_ts, old_ts))
            # Cache (protected vs ephemeral)
            cdir = data_dir / "cache"; cdir.mkdir()
            ephemeral = cdir / "lb-signal_returns_old.json"; ephemeral.write_text("{}")
            perm = cdir / "option-permission.json"; perm.write_text("{}")
            quota = cdir / "kline-quota.json"; quota.write_text("{}")
            fred = cdir / "fred-DGS10.json"; fred.write_text("{}")
            for f in (ephemeral, perm, quota, fred):
                os.utime(f, (old_ts, old_ts))
            # Jobs (old completed vs old running vs recent)
            jdir = data_dir / "jobs"; jdir.mkdir()
            old_done = jdir / "aaa.state.json"; old_done.write_text(json.dumps({"status": "complete"}))
            old_res = jdir / "aaa.result.json"; old_res.write_text("{}")
            old_run = jdir / "bbb.state.json"; old_run.write_text(json.dumps({"status": "running"}))
            recent = jdir / "ccc.state.json"; recent.write_text(json.dumps({"status": "complete"}))
            for f in (old_done, old_res, old_run):
                os.utime(f, (old_ts, old_ts))
            with patch.object(storage, "DATA_DIR", data_dir):
                self.assertEqual(storage.prune_snapshots(10), 2)
                self.assertTrue(new_g.exists())
                self.assertEqual(storage.prune_cache(14), 1)
                self.assertFalse(ephemeral.exists())
                self.assertTrue(perm.exists() and quota.exists() and fred.exists())
                self.assertEqual(storage.prune_jobs(7, keep_recent=1), 2)
                self.assertFalse(old_done.exists())
                self.assertTrue(old_run.exists() and recent.exists())

    def test_compact_nav_payload_works_with_nav_history_and_performance(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            db_path = data_dir / "workbench.sqlite3"
            with patch.object(core, "DATA_DIR", data_dir), patch.object(core, "DB_PATH", db_path), \
                 patch.object(storage, "DATA_DIR", data_dir), patch.object(storage, "DB_PATH", db_path):
                raw1 = _raw_account_with_option({"symbol": "AAPL.US", "currency": "USD", "quantity": "1", "cost_price": "10", "market_price": "10", "market_value": "10", "market_value_usd": "10"}, market_cap=100, net_assets=1000)
                raw2 = _raw_account_with_option({"symbol": "AAPL.US", "currency": "USD", "quantity": "1", "cost_price": "10", "market_price": "10", "market_value": "10", "market_value_usd": "10"}, market_cap=200, net_assets=1100)
                acc1 = normalize.normalize_account(raw1, "USD")
                acc2 = normalize.normalize_account(raw2, "USD")
                acc1["orders"] = [{"order_id": "huge"}] * 20
                storage.record_nav({"generated_at": "2026-11-01T00:00:00+00:00", "normalized": {"account": acc1}})
                storage.record_nav({"generated_at": "2026-11-10T00:00:00+00:00", "normalized": {"account": acc2}})
                with storage.connect() as db:
                    raw_pj = db.execute("SELECT payload_json FROM nav_snapshots LIMIT 1").fetchone()[0]
                    self.assertNotIn("orders", json.loads(raw_pj))
                    self.assertNotIn("positions", json.loads(raw_pj))
                    performance.import_cash_flows({"records": [], "coverage": {"complete": True, "start": "2026-11-01", "end": "2026-11-10", "account_keys": ["longbridge"], "base_currency": "USD"}}, connection=db)
                    perf = performance.performance_summary(connection=db, base_currency="USD")
                self.assertTrue(perf["available"])
                self.assertEqual(perf["return_pct"], 10.0)
                hist = storage.nav_history(current_account=acc2)
                self.assertEqual(len(hist["points"]), 2)

    def test_backup_database_leaves_no_partial_shm_and_rotation_preserves_manual(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            db_path = data_dir / "workbench.sqlite3"
            bdir = data_dir / "backups"
            with patch.object(core, "DATA_DIR", data_dir), patch.object(core, "DB_PATH", db_path), \
                 patch.object(storage, "DATA_DIR", data_dir), patch.object(storage, "DB_PATH", db_path):
                with storage.connect() as db:
                    db.execute("PRAGMA journal_mode=WAL")
                created = storage.backup_database(bdir, db_path)
                self.assertTrue(created.exists())
                self.assertEqual(list(bdir.glob("*.partial*")), [])
            # Seed 25 automated daily backups + manual/pre-* backups + orphan sidecar
            manual = bdir / "workbench-20261004T133448Z.sqlite3"; manual.write_bytes(b"manual")
            pre = bdir / "pre-extreme-opt-20261202-175156.sqlite3"; pre.write_bytes(b"pre")
            orphan = bdir / "workbench-20261101T160000Z-abc12345.sqlite3.partial-shm"; orphan.write_bytes(b"x")
            base_day = datetime(2026, 12, 1, 16, 0, tzinfo=timezone.utc)
            for i in range(25):
                dt = base_day - timedelta(days=i)
                name = f"workbench-{dt.strftime('%Y%m%dT%H%M%SZ')}-tok{i:05d}.sqlite3"
                (bdir / name).write_bytes(b"db")
                (bdir / name).with_suffix(".json").write_text(json.dumps({"verified_at": dt.isoformat()}))
            rot = backups.rotate_backups(bdir, keep_daily=14, keep_weekly=26, protect_names={created.name})
            self.assertTrue(manual.exists())
            self.assertTrue(pre.exists())
            self.assertTrue(created.exists())
            self.assertFalse(orphan.exists())
            self.assertEqual(rot["sidecars_cleaned"], 1)
            # 14 daily + 2 older weekly buckets = 16 kept from the 25 synthetic + created protected
            self.assertGreaterEqual(rot["removed"], 8)
            self.assertGreaterEqual(rot["kept"], 15)


class CashFlowCsvAdapterTest(unittest.TestCase):
    def test_inspect_and_import_chinese_broker_csv_idempotently(self):
        csv_text = (
            "\ufeff交易时间,业务类型,币种,发生金额,说明\n"
            "2026/11/02 10:30:00,银证转入,USD,\"10,000.00\",银行转入\n"
            "2026/11/05 14:00:00,出金,USD,2500.00,提现\n"
            "2026/11/08 09:00:00,股息税,USD,(15.50),预扣税\n"
            "2026/11/08 09:00:00,现金股息,USD,$50.00,分红\n"
        )
        info = performance.inspect_cash_flow_csv(csv_text)
        self.assertEqual(info["preset"], "mapped")
        self.assertEqual(info["row_count"], 4)
        self.assertEqual(info["suggested_mapping"]["occurred_at"], "交易时间")
        self.assertEqual(info["suggested_mapping"]["flow_type"], "业务类型")
        self.assertEqual(info["suggested_mapping"]["amount"], "发生金额")
        self.assertEqual(info["suggested_mapping"]["currency"], "币种")

        db = sqlite3.connect(":memory:")
        payload = {
            "csv": csv_text,
            "base_currency": "USD",
            "column_mapping": info["suggested_mapping"],
            "defaults": {
                "account_key": "longbridge",
                "currency": "USD",
                "timezone": "+08:00",
                "normalize_signs": True,
                "generate_source_id": True,
            },
            "coverage": {"complete": True, "start": "2026-11-01", "end": "2026-11-15",
                         "account_keys": ["longbridge"], "base_currency": "USD"},
        }
        preview = performance.import_cash_flows(payload, connection=db, dry_run=True)
        self.assertTrue(preview["ok"], preview)
        self.assertEqual(preview["would_import"], 4)
        self.assertEqual(len(preview["preview_rows"]), 4)
        # Withdrawal normalized to negative, fee kept negative, timestamps converted from +08:00 to UTC
        amounts = {row["flow_type"]: row["amount"] for row in preview["preview_rows"]}
        self.assertEqual(amounts["deposit"], 10000.0)
        self.assertEqual(amounts["withdrawal"], -2500.0)
        self.assertEqual(amounts["fee"], -15.5)
        self.assertEqual(amounts["dividend"], 50.0)
        self.assertEqual(preview["preview_rows"][0]["occurred_at"], "2026-11-02T02:30:00.000000+00:00")

        committed = performance.import_cash_flows(payload, connection=db, dry_run=False)
        self.assertTrue(committed["ok"])
        self.assertEqual(committed["imported"], 4)
        again = performance.import_cash_flows(payload, connection=db, dry_run=False)
        self.assertTrue(again["ok"])
        self.assertEqual(again["imported"], 0)
        self.assertEqual(again["duplicates"], 4)

    def test_mapped_csv_reports_row_level_timestamp_and_unknown_type_errors(self):
        csv_text = "时间,类型,币种,金额\nnot-a-date,入金,USD,100\n2026-11-02 10:00:00,神秘操作,USD,50\n"
        db = sqlite3.connect(":memory:")
        res = performance.import_cash_flows({
            "csv": csv_text, "base_currency": "USD",
            "column_mapping": {"occurred_at": "时间", "flow_type": "类型", "currency": "币种", "amount": "金额"},
            "defaults": {"account_key": "longbridge", "timezone": "+08:00", "generate_source_id": True},
        }, connection=db, dry_run=True)
        self.assertFalse(res["ok"])
        rows_with_errs = {e.get("row") for e in res["errors"]}
        self.assertEqual(rows_with_errs, {1, 2})

    def test_http_inspect_endpoint_enforces_same_origin_and_supports_large_csv(self):
        class FakeSocket:
            def __init__(self, raw_req: bytes):
                self.raw_req = raw_req
                self.output = io.BytesIO()
            def makefile(self, *args, **kwargs):
                return io.BytesIO(self.raw_req)
            def sendall(self, data: bytes):
                self.output.write(data)
        class FakeServer:
            server_port = 8876

        def send(raw_req: bytes):
            sock = FakeSocket(raw_req)
            server.Handler(sock, ("127.0.0.1", 50000), FakeServer())
            raw = sock.output.getvalue().decode("utf-8", errors="replace")
            head, body = raw.split("\r\n\r\n", 1)
            status = int(head.splitlines()[0].split()[1])
            return status, json.loads(body)

        # Missing Origin -> 403
        body = json.dumps({"csv": "时间,金额\n2026-11-01,100"}).encode("utf-8")
        req_bad = f"POST /api/cash-flows/inspect HTTP/1.1\r\nHost: 127.0.0.1:8876\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
        status, _ = send(req_bad)
        self.assertEqual(status, 403)

        # Large CSV (>64KB) with valid same-origin -> 200
        big_csv = "时间,类型,币种,金额\n" + ("2026-11-01 10:00:00,入金,USD,100\n" * 2500)
        big_body = json.dumps({"csv": big_csv}).encode("utf-8")
        self.assertGreater(len(big_body), 64_000)
        req_ok = (
            f"POST /api/cash-flows/inspect HTTP/1.1\r\nHost: 127.0.0.1:8876\r\n"
            f"Origin: http://127.0.0.1:8876\r\nContent-Length: {len(big_body)}\r\n\r\n"
        ).encode() + big_body
        status, data = send(req_ok)
        self.assertEqual(status, 200)
        self.assertEqual(data["row_count"], 2500)


if __name__ == "__main__":
    unittest.main()
