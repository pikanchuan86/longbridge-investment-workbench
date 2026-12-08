from __future__ import annotations

from datetime import date, datetime
import hashlib
import json
import logging
import os
import re
import subprocess
from typing import Any

from core import DATA_DIR, iso_datetime, now_utc, read_json_safe, write_json_atomic


LOGGER = logging.getLogger("workbench")

ALERT_STATE_PATH = DATA_DIR / "alert-state.json"
NOTIFY_PYTHON = os.environ.get("WORKBENCH_NOTIFY_PYTHON", "")
NOTIFY_HOME = os.environ.get("WORKBENCH_NOTIFY_HOME", "")
NOTIFY_PROFILE = os.environ.get("WORKBENCH_NOTIFY_PROFILE", "")


def warning_event_id(warning):
    if warning.get("event_id"):
        return str(warning["event_id"])
    message = str(warning.get("message", ""))
    metric = next((k for k in ("购买力为负", "初始保证金缺口", "维持保证金缓冲", "追加保证金要求", "合计敞口占净资产", "风险簇") if k in message), None)
    subject = str(warning.get("account_key") or warning.get("symbol") or "")
    template = re.sub(r"[+-]?\d[\d,]*(?:\.\d+)?", "#", message)
    identity = f"{subject}:{metric or template}" if subject else template
    return "risk:" + hashlib.sha256(identity.encode()).hexdigest()[:20]


def load_state(path=None) -> dict[str, Any]:
    return read_json_safe(path or ALERT_STATE_PATH)


def save_state(state: dict[str, Any], path=None) -> None:
    write_json_atomic(path or ALERT_STATE_PATH, state)


def evaluate_alerts(payload: dict[str, Any], config: dict[str, Any], state: dict[str, Any], now: datetime | None = None) -> tuple[list[str], dict[str, Any]]:
    """Pure transition logic: compare current payload with previous alert state."""
    now = now or now_utc()
    alert_config = config.get("alerts", {})
    remind_hours = float(alert_config.get("remind_hours", 24))
    state, sent = dict(state), dict(state.get("sent", {}))
    messages, active_events, due_event_ids = [], {}, []

    def due(key: str) -> bool:
        last = iso_datetime(sent.get(key))
        return True if last is None else (now - last).total_seconds() >= remind_hours * 3600

    def fire(key: str, message: str, force: bool = False, once: bool = False) -> None:
        prio = 0 if key in ("quality_fail", "margin_buffer") else 3 if key.startswith("opra") or key == "options_degraded" else 1
        active_events[key] = {"event_id": key, "message": message[:900], "priority": prio, "source": "dashboard"}
        if once and key in sent:
            return
        if force or once or due(key):
            messages.append(message)
            due_event_ids.append(key)
            sent[key] = now.isoformat()

    risk, quality, options = payload.get("risk", {}), payload.get("quality", {}), payload.get("options", {})

    # 1. 保证金安全垫：只在向下穿越阈值时告警（数值抖动不刷屏）
    buffer_pct, margin_source = risk.get("margin_buffer_pct"), None
    if "broker_margin" in risk:
        from normalize import current_margin_accounts
        candidates = current_margin_accounts(risk["broker_margin"], config)
        margin_source = min(candidates, key=lambda b: b["margin_buffer_pct"]) if candidates else None
        buffer_pct = margin_source["margin_buffer_pct"] if margin_source else None
    critical = float(alert_config.get("margin_buffer_critical_pct", 10))
    warning = float(config.get("risk", {}).get("margin_buffer_warning_pct", 25))
    source_key = margin_source.get("account_key") if margin_source else None
    previous_buffer = None if (source_key and source_key != state.get("margin_buffer_account_key")) else state.get("margin_buffer_pct")
    if buffer_pct is not None:
        level = "critical" if buffer_pct < critical else "warn" if buffer_pct < warning else "ok"
        rank = {"ok": 0, "warn": 1, "critical": 2}
        label = f"{margin_source['broker']}账户" if margin_source else "最紧账户"
        threshold_text = f"低于临界值 {critical}%" if level == "critical" else f"低于警戒线 {warning}%"
        msg = f"{label}维持保证金缓冲 {buffer_pct}%（{threshold_text}，工作台自设，非券商强平线），上次同账户记录 {previous_buffer if previous_buffer is not None else '—'}%"
        if margin_source:
            msg += f"；数据时间 {margin_source.get('data_as_of')}"
        if level != "ok":
            fire("margin_buffer", msg, force=rank[level] > rank.get(state.get("margin_buffer_level") or "ok", 0))
        state.update(margin_buffer_level=level, margin_buffer_pct=buffer_pct, margin_buffer_account_key=source_key)
    else:
        for k in ("margin_buffer_level", "margin_buffer_pct", "margin_buffer_account_key"):
            state.pop(k, None)

    # 2. 新出现的 high 级告警（按消息去重）
    current_highs = {warning_event_id(w): w.get("message", "") for w in risk.get("warnings", []) if w.get("level") == "high"}
    previous_highs = state.get("active_events", {})
    for key, msg in current_highs.items():
        fire(key, f"新增高风险告警：{msg}", force=key not in previous_highs)
    state["high_warnings"] = list(current_highs)

    # 3-4. 数据质量 fail & 期权行情降级
    for active, key, msg in (
        (quality.get("status") == "fail", "quality_fail", "数据质量 FAIL：关键账户数据异常，当前结果不应用于投资判断"),
        (options.get("status") == "degraded", "options_degraded", "期权行情已降级：OpenAPI 实时报价不可用（检查 OPRA 权限是否到期）"),
    ):
        if active:
            fire(key, msg)
        else:
            sent.pop(key, None)

    # 5. OPRA 到期倒计时（7 天与 1 天两个里程碑）
    if expires_raw := config.get("options", {}).get("opra_openapi_expires"):
        try:
            days_left = (date.fromisoformat(str(expires_raw)) - now.date()).days
            for milestone in (1, 7):
                if 0 <= days_left <= milestone:
                    fire(f"opra_expiry:{expires_raw}:{milestone}d", f"OPRA 美股期权行情（OpenAPI）将于 {expires_raw} 到期，剩余 {days_left} 天；到期后期权雷达将降级", once=True)
                    break
        except ValueError:
            pass

    state.update(sent={k: v for k, v in sent.items() if k in active_events},
                 active_events=active_events, due_event_ids=due_event_ids, evaluated_at=now.isoformat())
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
    command = [python_bin, "-m", "hermes_cli.main", *(["--profile", profile] if profile else []), "send", "--to", target, message, "--json"]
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
    if receipt.get("skipped"):
        raise NotificationDeliveryError("delivery_skipped", "通知被上游跳过，未确认送达；保留待发送事件")
    if receipt.get("partial_success"):
        raise NotificationDeliveryError("delivery_incomplete", "通知仅部分发送，未确认完整送达；保留待发送事件")
    message_id = receipt.get("message_id")
    if receipt.get("success") is not True or receipt.get("platform") != target.split(":", 1)[0].lower() or not isinstance(message_id, (str, int)) or isinstance(message_id, bool) or str(message_id).strip().lower() in ("", "0", "none", "null"):
        raise NotificationDeliveryError("delivery_unverified", "通知回执缺少明确成功状态或消息编号；保留待发送事件")
    try:
        write_json_atomic(ALERT_STATE_PATH.with_name("notification-last-receipt.json"), {
            "confirmed_at": now_utc().isoformat(), "platform": receipt["platform"],
            "message_id": str(message_id), "message_sha256": hashlib.sha256(message.encode()).hexdigest(),
        })
    except OSError:
        LOGGER.warning("notification delivered but receipt audit could not be saved")
    return True


def _delegate(name: str):
    def wrapper(*args, **kwargs):
        import notification_queue
        return getattr(notification_queue, name)(*args, **kwargs)
    return wrapper


enqueue_alerts = _delegate("enqueue_alerts")
process_alerts = enqueue_alerts
dispatch_alerts = _delegate("dispatch_alerts")
trigger_delivery = _delegate("trigger_delivery")
notification_status = _delegate("notification_status")
repair_unverified_delivery = _delegate("repair_unverified_delivery")
enqueue_system_alert = _delegate("enqueue_system_alert")
