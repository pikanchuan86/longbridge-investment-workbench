from __future__ import annotations

import json
import logging
import os
import subprocess
import hashlib
import re
from datetime import date, datetime
from typing import Any

from core import DATA_DIR, now_utc, write_json_atomic


LOGGER = logging.getLogger("workbench")

ALERT_STATE_PATH = DATA_DIR / "alert-state.json"
NOTIFY_PYTHON = os.environ.get("WORKBENCH_NOTIFY_PYTHON", "")
NOTIFY_HOME = os.environ.get("WORKBENCH_NOTIFY_HOME", "")
NOTIFY_PROFILE = os.environ.get("WORKBENCH_NOTIFY_PROFILE", "")


def warning_event_id(warning):
    if warning.get("event_id"):
        return str(warning["event_id"])
    message = str(warning.get("message", ""))
    metric = next((key for key in ("购买力为负", "初始保证金缺口", "维持保证金缓冲", "追加保证金要求", "合计敞口占净资产", "风险簇") if key in message), None)
    subject = str(warning.get("account_key") or warning.get("symbol") or "")
    template = re.sub(r"[+-]?\d[\d,]*(?:\.\d+)?", "#", message)
    identity = f"{subject}:{metric or template}" if subject else template
    return "risk:" + hashlib.sha256(identity.encode()).hexdigest()[:20]


def load_state(path=None) -> dict[str, Any]:
    path = path or ALERT_STATE_PATH
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(state: dict[str, Any], path=None) -> None:
    write_json_atomic(path or ALERT_STATE_PATH, state)


def evaluate_alerts(payload: dict[str, Any], config: dict[str, Any], state: dict[str, Any], now: datetime | None = None) -> tuple[list[str], dict[str, Any]]:
    """Pure transition logic: compare current payload with previous alert state.

    Returns (messages_to_push, new_state). Re-reminds persisting conditions only
    after `remind_hours`; never pushes an unchanged condition twice inside that window.
    """
    now = now or now_utc()
    alert_config = config.get("alerts", {})
    remind_hours = float(alert_config.get("remind_hours", 24))
    state = dict(state)
    sent: dict[str, str] = dict(state.get("sent", {}))
    messages: list[str] = []
    active_events = {}
    due_event_ids = []

    def due(key: str) -> bool:
        last = sent.get(key)
        if not last:
            return True
        try:
            return (now - datetime.fromisoformat(last)).total_seconds() >= remind_hours * 3600
        except ValueError:
            return True

    def fire(key: str, message: str, force: bool = False, once: bool = False) -> None:
        active_events[key] = {"event_id": key, "message": message[:900], "priority": 0 if key in ("quality_fail", "margin_buffer") else 3 if key.startswith("opra") or key == "options_degraded" else 1, "source": "dashboard"}
        if once and key in sent:
            return
        if force or once or due(key):
            messages.append(message)
            due_event_ids.append(key)
            sent[key] = now.isoformat()

    risk = payload.get("risk", {})
    quality = payload.get("quality", {})
    options = payload.get("options", {})

    # 1. 保证金安全垫：只在向下穿越阈值时告警（数值抖动不刷屏）
    buffer_pct = risk.get("margin_buffer_pct")
    margin_source = None
    if "broker_margin" in risk:
        from normalize import current_margin_accounts
        candidates = current_margin_accounts(risk["broker_margin"], config)
        margin_source = min(candidates, key=lambda b: b["margin_buffer_pct"]) if candidates else None
        buffer_pct = margin_source["margin_buffer_pct"] if margin_source else None
    critical = float(alert_config.get("margin_buffer_critical_pct", 10))
    warning = float(config.get("risk", {}).get("margin_buffer_warning_pct", 25))
    previous_buffer = state.get("margin_buffer_pct")
    source_key = margin_source.get("account_key") if margin_source else None
    if source_key and source_key != state.get("margin_buffer_account_key"):
        previous_buffer = None  # A different account/scope is not the previous observation.
    if buffer_pct is not None:
        level = "critical" if buffer_pct < critical else "warn" if buffer_pct < warning else "ok"
        previous_level = state.get("margin_buffer_level") or "ok"
        rank = {"ok": 0, "warn": 1, "critical": 2}
        label = f"{margin_source['broker']}账户" if margin_source else "最紧账户"
        message = f"{label}维持保证金缓冲 {buffer_pct}%（{'低于临界值' if level == 'critical' else '低于警戒线'} {critical if level == 'critical' else warning}%，工作台自设，非券商强平线），上次同账户记录 {previous_buffer if previous_buffer is not None else '—'}%"
        if margin_source:
            message += f"；数据时间 {margin_source.get('data_as_of')}"
        if level != "ok" and rank[level] > rank.get(previous_level, 0):
            fire("margin_buffer", message, force=True)  # 恶化跨级：立即推送，不受静默窗口约束
        elif level != "ok":
            fire("margin_buffer", message)  # 持续危险：按提醒间隔重发
        state["margin_buffer_level"] = level
        state["margin_buffer_pct"] = buffer_pct
        state["margin_buffer_account_key"] = source_key
    else:
        state.pop("margin_buffer_level", None)
        state.pop("margin_buffer_pct", None)
        state.pop("margin_buffer_account_key", None)

    # 2. 新出现的 high 级告警（按消息去重）
    current_highs = {warning_event_id(w): w.get("message", "") for w in risk.get("warnings", []) if w.get("level") == "high"}
    previous_highs = state.get("active_events", {})
    for key, message in current_highs.items():
        fire(key, f"新增高风险告警：{message}", force=key not in previous_highs)
    state["high_warnings"] = list(current_highs)

    # 3. 数据质量 fail（进入即告警；持续则按提醒间隔重发）
    if quality.get("status") == "fail":
        fire("quality_fail", "数据质量 FAIL：关键账户数据异常，当前结果不应用于投资判断")
    else:
        sent.pop("quality_fail", None)

    # 4. 期权行情降级（OPRA 权限丢失的运行时信号）
    if options.get("status") == "degraded":
        fire("options_degraded", "期权行情已降级：OpenAPI 实时报价不可用（检查 OPRA 权限是否到期）")
    else:
        sent.pop("options_degraded", None)

    # 5. OPRA 到期倒计时（7 天与 1 天两个里程碑）
    expires_raw = config.get("options", {}).get("opra_openapi_expires")
    if expires_raw:
        try:
            days_left = (date.fromisoformat(str(expires_raw)) - now.date()).days
            for milestone in (1, 7):  # 取能匹配的最小里程碑，各推一次
                if 0 <= days_left <= milestone:
                    fire(f"opra_expiry:{expires_raw}:{milestone}d", f"OPRA 美股期权行情（OpenAPI）将于 {expires_raw} 到期，剩余 {days_left} 天；到期后期权雷达将降级", once=True)
                    break
        except ValueError:
            pass

    state["sent"] = {key: value for key, value in sent.items() if key in active_events}
    state["active_events"] = active_events
    state["due_event_ids"] = due_event_ids
    state["evaluated_at"] = now.isoformat()
    return messages, state


class NotificationDeliveryError(RuntimeError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def push_telegram(message: str, target: str, timeout: int = 15) -> bool:
    python_bin = os.environ.get("WORKBENCH_NOTIFY_PYTHON") or NOTIFY_PYTHON or "hermes-notify"
    notify_home = os.environ.get("WORKBENCH_NOTIFY_HOME") or NOTIFY_HOME
    profile = os.environ.get("WORKBENCH_NOTIFY_PROFILE") or NOTIFY_PROFILE
    env = os.environ.copy()
    if notify_home:
        env["HERMES_HOME"] = notify_home
    env.setdefault("PYTHONIOENCODING", "utf-8")
    command = [python_bin, "-m", "hermes_cli.main"]
    if profile:
        command.extend(["--profile", profile])
    command.extend(["send", "--to", target, message, "--json"])
    try:
        proc = subprocess.run(command, env=env, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise NotificationDeliveryError("channel_unconfigured", "通知通道尚未配置：请设置 WORKBENCH_NOTIFY_PYTHON 或保持 alerts.enabled=false") from exc
    try:
        receipt = json.loads(proc.stdout or "")
    except (ValueError, TypeError):
        receipt = None
    if proc.returncode != 0 or (isinstance(receipt, dict) and receipt.get("error")):
        output = ((proc.stderr or "") + (proc.stdout or "")).lower()
        if "not configured" in output or "credentials" in output:
            raise NotificationDeliveryError("channel_unconfigured", "通知通道尚未配置，请完成 Telegram 连接")
        raise NotificationDeliveryError("delivery_rejected", "通知通道拒绝发送，请检查连接与接收目标")
    if not isinstance(receipt, dict):
        raise NotificationDeliveryError("delivery_unverified", "通知程序未返回有效送达回执；保留待发送事件")
    # Hermes treats cron duplicate-target skips as CLI success; this standalone
    # sender has no scheduler auto-delivery, so a skipped send is not delivery.
    if receipt.get("skipped"):
        raise NotificationDeliveryError("delivery_skipped", "通知被上游跳过，未确认送达；保留待发送事件")
    if receipt.get("partial_success"):
        raise NotificationDeliveryError("delivery_incomplete", "通知仅部分发送，未确认完整送达；保留待发送事件")
    message_id = receipt.get("message_id")
    expected_platform = target.split(":", 1)[0].lower()
    if receipt.get("success") is not True or receipt.get("platform") != expected_platform or not isinstance(message_id, (str, int)) or isinstance(message_id, bool) or str(message_id).strip().lower() in ("", "0", "none", "null"):
        raise NotificationDeliveryError("delivery_unverified", "通知回执缺少明确成功状态或消息编号；保留待发送事件")
    # Retain bounded, non-content evidence for later audits. A receipt-log failure
    # must not cause a duplicate send after the provider confirmed delivery.
    try:
        write_json_atomic(ALERT_STATE_PATH.with_name("notification-last-receipt.json"), {
            "confirmed_at": now_utc().isoformat(), "platform": receipt["platform"],
            "message_id": str(message_id), "message_sha256": hashlib.sha256(message.encode()).hexdigest(),
        })
    except OSError:
        LOGGER.warning("notification delivered but receipt audit could not be saved")
    return True


def process_alerts(payload: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """Compatibility API: enqueue only; dispatch after the snapshot is published."""
    return enqueue_alerts(payload, config)


def enqueue_alerts(payload, config, now=None):
    from notification_queue import enqueue_alerts as enqueue
    return enqueue(payload, config, now)


def dispatch_alerts(config=None, now=None):
    from notification_queue import dispatch_alerts as dispatch
    return dispatch(config, now)


def trigger_delivery(config=None):
    from notification_queue import trigger_delivery as trigger
    return trigger(config)


def notification_status(config=None):
    from notification_queue import notification_status as status
    return status(config)


def repair_unverified_delivery(config=None, now=None):
    from notification_queue import repair_unverified_delivery as repair
    return repair(config, now)


def enqueue_system_alert(event_id, message, config, active=True, now=None):
    from notification_queue import enqueue_system_alert as enqueue
    return enqueue(event_id, message, config, active, now)
