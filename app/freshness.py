from __future__ import annotations

from datetime import datetime

from core import now_utc


def sync_summary(payload):
    account = payload.get("normalized", {}).get("account", {})
    raw = payload.get("raw", {}).get("account", {})
    rows = []
    for broker in account.get("broker_accounts", []):
        rows.append({"module": broker.get("account_key"), "name": broker["broker"] + "账户",
                     "status": broker.get("status", "unavailable"), "last_success_at": broker.get("data_as_of"),
                     "attempted_at": broker.get("last_attempt_at") or raw.get("attempted_at"),
                     "data_at": None, "detail": "账户、持仓、成本与盈亏；券商未提供持仓参考价的行情时间"})
    lineage = payload.get("lineage", [])
    for name, prefix, detail in (("市场行情", "watchlist_quotes", "观察列表价格；风险历史可使用日线缓存"),
                                 ("个股机会", "stock_opportunities", "异动与逐笔成交复核"),
                                 ("期权筛选", "options", "期权报价、流动性与策略筛选")):
        source = next((row for row in reversed(lineage) if row.get("module") == prefix), {})
        block = payload.get(prefix, {})
        rows.append({"module": prefix, "name": name, "status": block.get("status") or source.get("status", "unavailable"),
                     "last_success_at": source.get("captured_at") if source.get("status") in ("ok", "cached") and block.get("status", "ok") == "ok" else None,
                     "attempted_at": source.get("attempted_at") or payload.get("generated_at"),
                     "data_at": block.get("data_at"), "detail": detail})
    for key, row in payload.get("raw", {}).get("rate_health", {}).items():
        source = next((item for item in reversed(lineage) if item.get("module") in ("fred:" + str(row.get("series_id")), "treasury:" + key)), {})
        rows.append({"module": "rate:" + key, "name": row.get("source", key), "status": row.get("status"),
                     "last_success_at": source.get("captured_at"), "attempted_at": payload.get("generated_at"),
                     "data_at": row.get("last_date"), "detail": "官方日频数据，不随网页刷新生成新观测"})
    return rows


def health_summary(payload, refresh):
    account = payload.get("normalized", {}).get("account", {})
    brokers = account.get("broker_accounts", [])
    reasons = []
    ages = []
    for broker in brokers:
        try:
            stamp = datetime.fromisoformat(broker["data_as_of"].replace("Z", "+00:00"))
            age = (now_utc() - stamp).total_seconds()
            ages.append(age)
            if age > 5400:
                reasons.append(broker["broker"] + "账户超过 90 分钟未成功同步")
        except (KeyError, AttributeError, TypeError, ValueError):
            reasons.append(broker["broker"] + "账户成功时间未知")
        if broker.get("status") != "ok":
            reasons.append(broker["broker"] + "使用缓存或不可用")
    if not brokers:
        reasons.append("账户数据尚未生成")
    if refresh.get("status") in ("timeout", "error", "interrupted"):
        reasons.append("最近刷新未完成")
    alerts = payload.get("alerts", {})
    notification_status = alerts.get("status", "unknown" if alerts.get("enabled") else "disabled")
    degraded = bool(reasons) or notification_status in ("failed", "unconfigured", "unknown", "unverified")
    return {"status": "degraded" if degraded else "ok", "service": {"status": "ok"},
            "data": {"status": "degraded" if reasons else "ok", "reasons": reasons,
                     "oldest_success_at": account.get("data_as_of"), "age_seconds": round(max(ages)) if ages else None},
            "notifications": {"status": notification_status, "pending": alerts.get("pending", 0),
                              "last_success_at": alerts.get("last_success_at"), "error": alerts.get("error")}}
