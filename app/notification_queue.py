"""Bounded event outbox; network delivery runs independently from data collection."""
from __future__ import annotations

from datetime import timedelta
import os
import subprocess
import sys
import threading
from pathlib import Path

import alerts
from core import file_lock, iso_datetime, load_config, now_utc, write_json_atomic


def stamp(value):
    return iso_datetime(value, assume_utc=True)


def state_lock():
    return file_lock(alerts.ALERT_STATE_PATH.with_suffix(".lock"))


def limits(config):
    cfg = config.get("alerts", {})
    return max(1, min(200, int(cfg.get("max_pending_events", 100)))), max(1, min(168, float(cfg.get("event_ttl_hours", 24))))


def pending(state, now):
    return [row for row in state.get("outbox", []) if isinstance(row, dict) and row.get("event_id") and (stamp(row.get("expires_at")) or now) > now]


def _ordered_outbox(rows: dict, maximum: int | None = None) -> list[dict]:
    ordered = sorted(rows.values(), key=lambda r: (r.get("priority", 9), r.get("created_at", "")))
    return ordered[:maximum] if maximum is not None else ordered


def _upsert_event(rows: dict, key: str, event: dict, now, ttl_hours: float) -> None:
    prev = rows.get(key, {})
    rows[key] = {
        **event, "event_id": key,
        "created_at": prev.get("created_at", now.isoformat()),
        "updated_at": now.isoformat(),
        "expires_at": prev.get("expires_at", (now + timedelta(hours=ttl_hours)).isoformat()),
    }


def status(state, config, now=None):
    now = now or now_utc()
    enabled = bool(config.get("alerts", {}).get("enabled"))
    verified = state.get("delivery_receipt_verified") is True
    delivery_status = state.get("delivery_status", "unverified")
    if delivery_status == "ready" and not verified:
        delivery_status = "unverified"
    return {
        "enabled": enabled, "status": delivery_status if enabled else "disabled",
        "pending": len(pending(state, now)) + sum(isinstance(row, str) for row in state.get("outbox", [])),
        "pushed": 0, "last_success_at": state.get("last_success_at") if verified else None,
        "delivery_receipt_verified": verified, "unverified_previous_delivery": state.get("unverified_previous_delivery"),
        "repair_required": not verified and bool(state.get("last_success_at")),
        "last_attempt_at": state.get("last_attempt_at"), "next_attempt_at": state.get("next_attempt_at"),
        "consecutive_failures": state.get("consecutive_failures", 0), "error": state.get("delivery_error"),
        "diagnostic_code": state.get("diagnostic_code"), "expired_events": state.get("expired_events", 0),
        "resolved_events": state.get("resolved_events", 0), "compacted_legacy_events": state.get("compacted_legacy_events", 0),
        "overflow_events": state.get("overflow_events", 0),
    }


def notification_status(config=None):
    return status(alerts.load_state(), config or load_config())


def disabled(config):
    return not config.get("alerts", {}).get("enabled") or os.environ.get("WORKBENCH_DISABLE_NOTIFICATIONS") == "1"


def repair_unverified_delivery(config=None, now=None):
    """One-time local migration; preserve uncertain history and requeue only known active events."""
    config, now = config or load_config(), now or now_utc()
    with state_lock():
        state = alerts.load_state()
        if state.get("delivery_receipt_verified") is True or not (state.get("last_success_at") or state.get("delivery_status") == "ready"):
            return {**status(state, config, now), "repaired": False}
        archive = alerts.ALERT_STATE_PATH.with_name(f"alert-state.unverified-{now.strftime('%Y%m%dT%H%M%S%fZ')}.json")
        write_json_atomic(archive, state)
        maximum, ttl = limits(config)
        rows = {row["event_id"]: row for row in pending(state, now)}
        for key, event in state.get("active_events", {}).items():
            if isinstance(event, dict) and event.get("message"):
                _upsert_event(rows, key, event, now, ttl)
        state["outbox"] = _ordered_outbox(rows, maximum)
        state["unverified_previous_delivery"] = {"last_success_at": state.get("last_success_at"),
                                                 "system_delivered": state.get("system_delivered", {}),
                                                 "archive": archive.name, "delivery_outcome": "unknown"}
        state.update(last_success_at=None, system_delivered={}, delivery_receipt_verified=False,
                     delivery_status="unverified", diagnostic_code="legacy_receipt_unverified",
                     delivery_error="旧版送达状态未经消息回执核验；结果未知，已恢复当前风险事件，延后 6 小时避免立即重复发送",
                     next_attempt_at=(now + timedelta(hours=6)).isoformat(), receipt_repaired_at=now.isoformat())
        alerts.save_state(state)
        return {**status(state, config, now), "repaired": True}


def enqueue_alerts(payload, config, now=None):
    now = now or now_utc()
    if disabled(config):
        return {**status(alerts.load_state(), config, now), "verification_mode": "本轮未入队或发送通知"}
    with state_lock():
        old = alerts.load_state()
        legacy = [row for row in old.get("outbox", []) if isinstance(row, str)]
        if legacy:
            write_json_atomic(alerts.ALERT_STATE_PATH.with_name(f"alert-state.legacy-{now.strftime('%Y%m%dT%H%M%S%fZ')}.json"), old)
        _, state = alerts.evaluate_alerts(payload, config, old, now)
        maximum, ttl = limits(config)
        active = state["active_events"]
        rows = {row["event_id"]: row for row in pending(old, now)}
        expired = sum(isinstance(row, dict) and row.get("event_id") not in rows for row in old.get("outbox", []))
        resolved = [k for k, r in rows.items() if r.get("source") == "dashboard" and k not in active]
        for key in resolved:
            rows.pop(key)
        due = set(state.pop("due_event_ids", [])) | (set(active) if legacy else set())
        for key, event in active.items():
            if key in rows or key in due:
                _upsert_event(rows, key, event, now, ttl)
        ordered = _ordered_outbox(rows)
        state.update(
            outbox=ordered[:maximum], schema_version=4,
            expired_events=int(old.get("expired_events", 0)) + expired,
            resolved_events=int(old.get("resolved_events", 0)) + len(resolved),
            overflow_events=int(old.get("overflow_events", 0)) + max(0, len(ordered) - maximum),
            compacted_legacy_events=int(old.get("compacted_legacy_events", 0)) + len(legacy),
        )
        if not config.get("alerts", {}).get("target"):
            state.update(delivery_status="unconfigured", delivery_error="未配置通知接收目标", diagnostic_code="target_missing")
        alerts.save_state(state)
        return status(state, config, now)


def enqueue_system_alert(event_id, message, config, active=True, now=None):
    """Watchdog conditions use the same channel, queue and retry policy."""
    now = now or now_utc()
    if disabled(config):
        return notification_status(config)
    with state_lock():
        state = alerts.load_state()
        rows = {row["event_id"]: row for row in pending(state, now)}
        key, (maximum, ttl) = "system:" + event_id, limits(config)
        if active:
            delivered = stamp(state.get("system_delivered", {}).get(key))
            if key in rows or not delivered or (now - delivered).total_seconds() >= 6 * 3600:
                _upsert_event(rows, key, {"source": "system", "message": message[:900], "priority": 0}, now, ttl)
        else:
            rows.pop(key, None)
        state["outbox"] = _ordered_outbox(rows, maximum)
        alerts.save_state(state)
        return status(state, config, now)


def dispatch_alerts(config=None, now=None):
    """At most one batch; never hold the enqueue lock across network I/O."""
    config, now = config or load_config(), now or now_utc()
    if disabled(config):
        return notification_status(config)
    try:
        lock_ctx = file_lock(alerts.ALERT_STATE_PATH.with_suffix(".delivery.lock"), blocking=False)
        with lock_ctx:
            with state_lock():
                state = alerts.load_state()
                due = stamp(state.get("next_attempt_at"))
                if due and due > now:
                    return status(state, config, now)
                rows = sorted(pending(state, now), key=lambda r: (r.get("priority", 9), r.get("created_at", "")))
                state["outbox"] = rows
                batch, chars = [], 0
                for row in rows:
                    if len(batch) >= 8 or chars + len(row["message"]) + 3 > 3000:
                        break
                    batch.append(row)
                    chars += len(row["message"]) + 3
                if not batch:
                    alerts.save_state(state)
                    return status(state, config, now)
                state["last_attempt_at"] = now.isoformat()
                alerts.save_state(state)

            code, error = None, None
            target = str(config.get("alerts", {}).get("target") or "")
            try:
                if not target:
                    raise alerts.NotificationDeliveryError("target_missing", "未配置通知接收目标")
                body = "⚠️ 工作台当前风险\n" + "\n".join("· " + r["message"] for r in batch) + "\nhttp://127.0.0.1:8765/"
                if not alerts.push_telegram(body, target):
                    raise alerts.NotificationDeliveryError("delivery_failed", "通知发送失败，当前事件已保留")
            except alerts.NotificationDeliveryError as exc:
                code, error = exc.code, str(exc)
            except FileNotFoundError:
                code, error = "sender_missing", "通知发送程序不可用"
            except subprocess.TimeoutExpired:
                code, error = "timeout", "通知通道响应超时"
            except Exception:
                code, error = "sender_error", "通知发送异常，当前事件已保留"

            with state_lock():
                state = alerts.load_state()
                if error:
                    failures = int(state.get("consecutive_failures", 0)) + 1
                    unconfigured = code in ("target_missing", "channel_unconfigured", "sender_missing")
                    delay = 6 * 3600 if unconfigured else min(6 * 3600, 60 * 2 ** min(failures - 1, 9))
                    state.update(delivery_status="unconfigured" if unconfigured else "failed",
                                 delivery_error=error, diagnostic_code=code, consecutive_failures=failures,
                                 next_attempt_at=(now + timedelta(seconds=delay)).isoformat())
                else:
                    delivered = {r["event_id"]: r for r in batch}
                    state["outbox"] = [r for r in pending(state, now) if r["event_id"] not in delivered or r["message"] != delivered[r["event_id"]]["message"]]
                    sys_deliv = {k: v for k, v in state.get("system_delivered", {}).items() if (stamp(v) or now) > now - timedelta(days=7)}
                    sys_deliv.update({r["event_id"]: now.isoformat() for r in batch if r.get("source") == "system"})
                    state.update(delivery_status="ready", delivery_error=None, diagnostic_code=None, consecutive_failures=0,
                                 last_success_at=now.isoformat(), delivery_receipt_verified=True,
                                 next_attempt_at=(now + timedelta(seconds=10)).isoformat(), system_delivered=sys_deliv)
                alerts.save_state(state)
                return {**status(state, config, now), "pushed": 0 if error else len(batch)}
    except BlockingIOError:
        return {**notification_status(config), "delivery_running": True}


def trigger_delivery(config=None):
    config = config or load_config()
    if disabled(config):
        return False
    with state_lock():
        state, now = alerts.load_state(), now_utc()
        due, launched = stamp(state.get("next_attempt_at")), stamp(state.get("dispatcher_started_at"))
        if not pending(state, now) or (due and due > now) or (launched and (now - launched).total_seconds() < 20):
            return False
        state["dispatcher_started_at"] = now.isoformat()
        alerts.save_state(state)
    try:
        process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--dispatch"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        threading.Thread(target=process.wait, daemon=True, name="notification-delivery").start()
        return True
    except OSError:
        with state_lock():
            state = alerts.load_state()
            state.update(delivery_status="failed", delivery_error="通知后台进程无法启动", diagnostic_code="worker_start_failed")
            alerts.save_state(state)
        return False


if __name__ == "__main__" and "--dispatch" in sys.argv:
    dispatch_alerts()
