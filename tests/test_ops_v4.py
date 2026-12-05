import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import alerts
import notification_queue as queue
import futu_client as futu
import watchdog
from refresh_jobs import RefreshJobs


class NotificationQueueTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "alert-state.json"
        self.patches = [patch.object(alerts, "ALERT_STATE_PATH", self.path), patch.dict(os.environ, {"WORKBENCH_DISABLE_NOTIFICATIONS": "0"})]
        for item in self.patches:
            item.start()
        self.now = datetime(2026, 10, 4, 12, tzinfo=timezone.utc)
        self.config = {"alerts": {"enabled": True, "target": "mock", "remind_hours": 24}, "risk": {}}

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def payload(self, value=100, key="longbridge"):
        return {"risk": {"warnings": [{"level": "high", "account_key": key, "message": f"长桥 购买力为负 -{value}，其他券商资金不能抵用"}]}, "options": {"status": "ok"}}

    def test_numeric_changes_update_one_event(self):
        for value in range(100, 120):
            result = alerts.enqueue_alerts(self.payload(value), self.config, self.now)
        self.assertEqual(result["pending"], 1)
        row = alerts.load_state()["outbox"][0]
        self.assertIn("119", row["message"])
        self.assertEqual(len(alerts.load_state()["sent"]), 1)

    def test_resolved_condition_is_removed(self):
        alerts.enqueue_alerts(self.payload(), self.config, self.now)
        result = alerts.enqueue_alerts({"risk": {"warnings": []}}, self.config, self.now)
        self.assertEqual(result["pending"], 0)
        self.assertEqual(result["resolved_events"], 1)

    def test_legacy_backlog_is_archived_and_compacted(self):
        self.path.write_text(json.dumps({"outbox": [f"old risk {value}" for value in range(1110)]}))
        result = alerts.enqueue_alerts(self.payload(), self.config, self.now)
        self.assertEqual(result["pending"], 1)
        self.assertEqual(result["compacted_legacy_events"], 1110)
        archive = list(Path(self.temp.name).glob("alert-state.legacy-*.json"))
        self.assertEqual(len(archive), 1)
        self.assertEqual(len(json.loads(archive[0].read_text())["outbox"]), 1110)

    def test_expired_events_are_not_delivered(self):
        alerts.enqueue_alerts(self.payload(), self.config, self.now)
        with patch.object(alerts, "push_telegram") as sender:
            result = alerts.dispatch_alerts(self.config, self.now + timedelta(hours=25))
        sender.assert_not_called()
        self.assertEqual(result["pending"], 0)

    def test_queue_and_message_batch_are_bounded(self):
        self.config["alerts"]["max_pending_events"] = 12
        payload = {"risk": {"warnings": [self.payload(100, str(index))["risk"]["warnings"][0] for index in range(30)]}}
        result = alerts.enqueue_alerts(payload, self.config, self.now)
        self.assertEqual(result["pending"], 12)
        with patch.object(alerts, "push_telegram", return_value=True) as sender:
            delivered = alerts.dispatch_alerts(self.config, self.now)
        self.assertEqual(delivered["pushed"], 8)
        self.assertEqual(delivered["pending"], 4)
        self.assertLess(len(sender.call_args.args[0]), 3200)

    def test_failure_backoff_and_recovery(self):
        alerts.enqueue_alerts(self.payload(), self.config, self.now)
        with patch.object(alerts, "push_telegram", return_value=False) as sender:
            first = alerts.dispatch_alerts(self.config, self.now)
            second = alerts.dispatch_alerts(self.config, self.now + timedelta(seconds=30))
        self.assertEqual(sender.call_count, 1)
        self.assertEqual(first["pending"], 1)
        self.assertEqual(second["consecutive_failures"], 1)
        with patch.object(alerts, "push_telegram", return_value=True):
            third = alerts.dispatch_alerts(self.config, self.now + timedelta(seconds=61))
        self.assertEqual(third["status"], "ready")
        self.assertEqual(third["pending"], 0)

    def test_unconfigured_channel_is_diagnosed_with_long_backoff(self):
        alerts.enqueue_alerts(self.payload(), self.config, self.now)
        with patch.object(alerts, "push_telegram", side_effect=alerts.NotificationDeliveryError("channel_unconfigured", "尚未配置")):
            result = alerts.dispatch_alerts(self.config, self.now)
        self.assertEqual(result["status"], "unconfigured")
        self.assertEqual(result["diagnostic_code"], "channel_unconfigured")
        self.assertEqual(queue.stamp(result["next_attempt_at"]), self.now + timedelta(hours=6))

    def test_enqueue_never_sends_or_starts_process(self):
        with patch.object(alerts, "push_telegram") as sender, patch.object(queue.subprocess, "Popen") as spawn:
            result = alerts.process_alerts(self.payload(), self.config)
        self.assertEqual(result["pending"], 1)
        sender.assert_not_called()
        spawn.assert_not_called()

    def test_changed_event_survives_inflight_send(self):
        alerts.enqueue_alerts(self.payload(100), self.config, self.now)
        def send(*_):
            alerts.enqueue_alerts(self.payload(200), self.config, self.now + timedelta(seconds=1))
            return True
        with patch.object(alerts, "push_telegram", side_effect=send):
            result = alerts.dispatch_alerts(self.config, self.now)
        self.assertEqual(result["pending"], 1)
        self.assertIn("200", alerts.load_state()["outbox"][0]["message"])

    def test_disabled_verification_never_spawns(self):
        with patch.dict(os.environ, {"WORKBENCH_DISABLE_NOTIFICATIONS": "1"}), patch.object(queue.subprocess, "Popen") as spawn:
            self.assertFalse(alerts.trigger_delivery(self.config))
            alerts.enqueue_alerts(self.payload(), self.config)
        spawn.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_exit_zero_business_failure_does_not_confirm_delivery(self):
        for payload in ({"success": False}, {"error": "Platform telegram is not configured"}, {"success": True, "skipped": True, "reason": "cron_auto_delivery_duplicate_target"}, {"success": True, "partial_success": True}, {}):
            with self.subTest(payload=payload), patch.object(alerts.subprocess, "run", return_value=MagicMock(returncode=0, stdout=json.dumps(payload), stderr="")):
                with self.assertRaises(alerts.NotificationDeliveryError):
                    alerts.push_telegram("mock only", "telegram")

    def test_invalid_empty_or_unreceipted_success_is_not_delivery(self):
        for output in ("", "not json", "null", '{"success": true}', '{"success": "true", "platform":"telegram", "message_id":"123"}'):
            with self.subTest(output=output), patch.object(alerts.subprocess, "run", return_value=MagicMock(returncode=0, stdout=output, stderr="")):
                with self.assertRaises(alerts.NotificationDeliveryError):
                    alerts.push_telegram("mock only", "telegram")

    def test_confirmed_telegram_receipt_is_recorded_without_content(self):
        receipt = {"success": True, "platform": "telegram", "message_id": "12345", "chat_id": "private"}
        with patch.object(alerts.subprocess, "run", return_value=MagicMock(returncode=0, stdout=json.dumps(receipt), stderr="")):
            self.assertTrue(alerts.push_telegram("mock sensitive content", "telegram"))
        saved = json.loads(self.path.with_name("notification-last-receipt.json").read_text())
        self.assertEqual(saved["message_id"], "12345")
        self.assertNotIn("private", json.dumps(saved))
        self.assertNotIn("sensitive", json.dumps(saved))

    def test_skipped_upstream_result_keeps_event_pending(self):
        alerts.enqueue_alerts(self.payload(), self.config, self.now)
        self.config["alerts"]["target"] = "telegram"
        with patch.object(alerts.subprocess, "run", return_value=MagicMock(returncode=0, stdout=json.dumps({"success": True, "skipped": True}), stderr="")):
            result = alerts.dispatch_alerts(self.config, self.now)
        self.assertEqual(result["pending"], 1)
        self.assertEqual(result["diagnostic_code"], "delivery_skipped")
        self.assertIsNone(result["last_success_at"])

    def test_historical_ready_is_unverified_without_receipt_flag(self):
        self.path.write_text(json.dumps({"delivery_status": "ready", "last_success_at": self.now.isoformat()}))
        result = alerts.notification_status(self.config)
        self.assertEqual(result["status"], "unverified")
        self.assertIsNone(result["last_success_at"])
        self.assertTrue(result["repair_required"])

    def test_repair_requeues_known_events_without_sending_and_preserves_unknown_history(self):
        alerts.enqueue_alerts(self.payload(), self.config, self.now)
        state = alerts.load_state()
        state.update(outbox=[], delivery_status="ready", last_success_at=self.now.isoformat(), system_delivered={"system:watchdog": self.now.isoformat()})
        alerts.save_state(state)
        with patch.object(alerts, "push_telegram") as send, patch.object(queue.subprocess, "Popen") as spawn:
            result = alerts.repair_unverified_delivery(self.config, self.now)
            again = alerts.repair_unverified_delivery(self.config, self.now)
        send.assert_not_called()
        spawn.assert_not_called()
        self.assertTrue(result["repaired"])
        self.assertFalse(again["repaired"])
        self.assertEqual(result["pending"], 1)
        self.assertEqual(result["status"], "unverified")
        self.assertIsNone(result["last_success_at"])
        self.assertEqual(result["unverified_previous_delivery"]["delivery_outcome"], "unknown")
        self.assertEqual(result["unverified_previous_delivery"]["last_success_at"], self.now.isoformat())
        self.assertEqual(queue.stamp(result["next_attempt_at"]), self.now + timedelta(hours=6))
        self.assertEqual(len(list(Path(self.temp.name).glob("alert-state.unverified-*.json"))), 1)

    def test_verified_delivery_is_not_repaired(self):
        alerts.enqueue_alerts(self.payload(), self.config, self.now)
        with patch.object(alerts, "push_telegram", return_value=True):
            sent = alerts.dispatch_alerts(self.config, self.now)
        self.assertTrue(sent["delivery_receipt_verified"])
        self.assertFalse(alerts.repair_unverified_delivery(self.config, self.now)["repaired"])


class RecoveryAndStatusTest(unittest.TestCase):
    def test_futu_error_classification(self):
        self.assertEqual(futu.FutuError("请重新登录 OpenD").code, "login_required")
        self.assertEqual(futu.FutuError("网络超时").code, "network_error")
        self.assertEqual(futu.FutuError("未安装 Futu SDK").code, "sdk_missing")

    def test_recovery_cooldown_prevents_duplicate_launches(self):
        missing = {"can_start": True, "status": "process_missing"}
        with tempfile.TemporaryDirectory() as folder, patch.object(futu, "FUTU_RECOVERY_PATH", Path(folder) / "recovery.json"), patch.object(futu, "opend_health", return_value=missing), patch.object(futu.subprocess, "run", return_value=MagicMock(returncode=0)) as launch:
            first, second = futu.recover_opend(), futu.recover_opend()
        self.assertTrue(first["started"])
        self.assertEqual(second["action"], "cooldown")
        launch.assert_called_once()
        self.assertEqual(launch.call_args.args[0], ["open", "-gja", "Futu_OpenD"])

    def test_running_or_login_required_never_launches(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(futu, "FUTU_RECOVERY_PATH", Path(folder) / "recovery.json"), patch.object(futu, "opend_health", return_value={"can_start": False, "status": "login_required"}), patch.object(futu.subprocess, "run") as launch:
            result = futu.recover_opend()
        self.assertEqual(result["action"], "manual_login")
        launch.assert_not_called()

    def test_health_is_read_only_and_classifies_missing_process(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(futu, "FUTU_STATE_PATH", Path(folder) / "state.json"), patch.object(futu, "FUTU_RECOVERY_PATH", Path(folder) / "recovery.json"), patch.object(futu, "_opend_process_running", return_value=False), patch.object(futu.socket, "create_connection", side_effect=OSError), patch.object(futu.subprocess, "run") as launch:
            result = futu.opend_health()
            self.assertEqual(list(Path(folder).iterdir()), [])
        self.assertEqual(result["status"], "process_missing")
        launch.assert_not_called()

    def test_quick_status_does_not_impersonate_full(self):
        with tempfile.TemporaryDirectory() as folder:
            jobs = RefreshJobs(folder)
            jobs.jobs["f" * 32] = {"job_id": "f" * 32, "kind": "full", "status": "complete"}
            jobs.latest["full"] = "f" * 32
            self.assertEqual(jobs.snapshot(kind="quick")["status"], "idle")
            self.assertEqual(jobs.snapshot(kind="full")["kind"], "full")

    def test_progress_does_not_change_running_state(self):
        with tempfile.TemporaryDirectory() as folder:
            jobs, key = RefreshJobs(folder), "f" * 32
            jobs.jobs[key] = {"job_id": key, "kind": "full", "status": "running"}
            Path(folder, key + ".progress.json").write_text(json.dumps({"stage": "account", "published_at": "now"}))
            state = jobs.snapshot(job_id=key)
            self.assertEqual(state["status"], "running")
            self.assertEqual(state["progress"]["stage"], "account")
            Path(folder, key + ".progress.json").write_text("invalid")
            self.assertNotIn("progress", jobs.snapshot(job_id=key))

    def test_watchdog_distinguishes_data_degradation(self):
        response = MagicMock(status=200)
        response.read.return_value = json.dumps({"data": {"status": "degraded", "reasons": ["富途使用缓存"]}}).encode()
        response.__enter__.return_value = response
        with patch.object(watchdog.urllib.request, "urlopen", return_value=response):
            result = watchdog.check_detail()
        self.assertEqual(result["category"], "data")
        self.assertNotIn("停摆", result["detail"])


if __name__ == "__main__":
    unittest.main()
