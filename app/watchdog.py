#!/usr/bin/env python3
"""停摆哨兵：独立于工作台进程运行（launchd 每 15 分钟一次）。"""
from __future__ import annotations

from datetime import timezone
import json
import urllib.request

from alerts import enqueue_system_alert, trigger_delivery
from core import DATA_DIR, iso_datetime, load_config, now_utc, read_json_safe, write_json_atomic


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
        generated = iso_datetime(json.loads((DATA_DIR / "latest.json").read_text(encoding="utf-8"))["generated_at"])
        if generated is None:
            raise ValueError("invalid generated_at")
        age_minutes = (now_utc() - generated.astimezone(timezone.utc)).total_seconds() / 60
    except (OSError, TypeError, ValueError, KeyError) as exc:
        return {"healthy": False, "category": "data", "detail": f"latest.json 不可读（{exc}）"}
    if age_minutes > STALE_MINUTES:
        return {"healthy": False, "category": "data", "detail": f"全量数据已 {age_minutes / 60:.1f} 小时未更新"}
    return {"healthy": True, "category": "ok", "detail": "ok"}


def check() -> tuple[bool, str]:
    result = check_detail()
    return result["healthy"], result["detail"]


def main() -> int:
    config, result, state, now = load_config(), check_detail(), read_json_safe(STATE_PATH), now_utc()
    healthy, detail = result["healthy"], result["detail"]
    if healthy:
        if state.get("down_since"):
            enqueue_system_alert("watchdog", "", config, active=False)
            enqueue_system_alert("watchdog-recovered", "工作台服务、数据源和通知状态已恢复正常", config)
            state = {}
    else:
        enqueue_system_alert("watchdog-recovered", "", config, active=False)
        state.setdefault("down_since", now.isoformat())
        state["category"] = result["category"]
        prefix = {"service": "工作台服务异常：", "data": "工作台数据异常：", "notifications": "工作台通知异常："}[result["category"]]
        enqueue_system_alert("watchdog", prefix + detail, config)
    trigger_delivery(config)
    write_json_atomic(STATE_PATH, state)
    print(f"{now.isoformat()} healthy={healthy} {detail}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
