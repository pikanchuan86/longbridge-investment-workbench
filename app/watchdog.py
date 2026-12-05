#!/usr/bin/env python3
"""停摆哨兵：独立于工作台进程运行（launchd 每 15 分钟一次）。

工作台进程无法报告自己的死亡，所以这个脚本必须保持独立、无重依赖：
检查服务、数据源和通知状态，事件进入统一通知队列。
相同异常最多每 6 小时提醒一次；发送失败遵循通道退避。
"""
from __future__ import annotations

import json
import urllib.request
from datetime import datetime, timezone

from alerts import enqueue_system_alert, trigger_delivery
from core import DATA_DIR, load_config, now_utc, write_json_atomic


STATE_PATH = DATA_DIR / "watchdog-state.json"
STALE_MINUTES = 90


def check_detail() -> dict:
    try:
        with urllib.request.urlopen("http://127.0.0.1:8765/api/health", timeout=5) as resp:
            if resp.status != 200:
                return {"healthy": False, "category": "service", "detail": f"健康接口返回 {resp.status}"}
            health = json.loads(resp.read())
            if health.get("data", {}).get("status") == "degraded":
                return {"healthy": False, "category": "data", "detail": "数据源降级：" + "；".join(health["data"].get("reasons", []))}
            if health.get("notifications", {}).get("status") in ("failed", "unconfigured", "unknown", "unverified"):
                return {"healthy": False, "category": "notifications", "detail": "通知通道不可用，账户看板仍可访问"}
    except (OSError, ValueError) as exc:
        return {"healthy": False, "category": "service", "detail": f"服务无法访问或返回无效状态（{exc}）"}
    try:
        generated_raw = json.loads((DATA_DIR / "latest.json").read_text(encoding="utf-8"))["generated_at"]
        age_minutes = (now_utc() - datetime.fromisoformat(generated_raw).astimezone(timezone.utc)).total_seconds() / 60
    except (OSError, TypeError, ValueError, KeyError) as exc:
        return {"healthy": False, "category": "data", "detail": f"latest.json 不可读（{exc}）"}
    if age_minutes > STALE_MINUTES:
        return {"healthy": False, "category": "data", "detail": f"全量数据已 {age_minutes / 60:.1f} 小时未更新"}
    return {"healthy": True, "category": "ok", "detail": "ok"}


def check() -> tuple[bool, str]:
    result = check_detail()
    return result["healthy"], result["detail"]


def main() -> int:
    config = load_config()
    result = check_detail()
    healthy, detail = result["healthy"], result["detail"]
    try:
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    now = now_utc()
    if healthy:
        if state.get("down_since"):
            enqueue_system_alert("watchdog", "", config, active=False)
            enqueue_system_alert("watchdog-recovered", "工作台服务、数据源和通知状态已恢复正常", config)
            state = {}
    else:
        enqueue_system_alert("watchdog-recovered", "", config, active=False)
        state.setdefault("down_since", now.isoformat())
        state["category"] = result["category"]
        enqueue_system_alert("watchdog", {"service": "工作台服务异常：", "data": "工作台数据异常：", "notifications": "工作台通知异常："}[result["category"]] + detail, config)
    trigger_delivery(config)
    write_json_atomic(STATE_PATH, state)
    print(f"{now.isoformat()} healthy={healthy} {detail}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
