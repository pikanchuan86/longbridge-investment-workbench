from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from typing import Any

from core import (
    DATA_DIR, broker_enabled, file_lock, is_usable_account_module,
    load_config, now_utc, scoped_account, write_json_atomic,
)
from freshness import sync_summary
from futu_client import FutuError, fetch_futu_account
from longbridge_client import LongbridgeClient, LongbridgeError
from normalize import data_quality, module_time, normalize_account
from publishing import publish_snapshot
from risk import portfolio_risk
from storage import nav_history, record_nav


ACCOUNT_MODULES = {"assets", "portfolio", "orders", "exchange_rates", "futu_account"}
ACCOUNT_CHECKS = {
    "持仓市值对账", "净资产粗对账", "汇率覆盖", "分券商持仓对账",
    "券商账户时效", "数据接口完整性", "账户数据回退", "持仓盈亏对账", "期权合约识别",
}
_MARKET_METRIC_FIELDS = ("beta_spy", "beta_spy_sample_count", "beta_spy_last_paired_date", "volatility_pct", "max_drawdown_pct")


def _preserve_market_metrics(current: dict[str, Any], previous: dict[str, Any]) -> None:
    old_by_symbol = {str(row.get("symbol")): row for row in reversed(previous.get("position_metrics", []))}
    for row in current.get("position_metrics", []):
        if old := old_by_symbol.get(str(row.get("symbol"))):
            for field in _MARKET_METRIC_FIELDS:
                row[field] = old.get(field)


def merge_account_payload(
    payload: dict[str, Any], raw_account: dict[str, Any], errors: list[dict[str, str]],
    lineage: list[dict[str, Any]], config: dict[str, Any], refreshed_at: str,
) -> dict[str, Any]:
    """Replace only account-derived fields; keep slow market research modules intact."""
    raw_account = scoped_account(raw_account, config)
    account = normalize_account(raw_account, config["base_currency"])
    risk = portfolio_risk(account, {}, config)
    _preserve_market_metrics(risk, payload.get("risk", {}))
    volatile_symbols = {row["symbol"] for row in risk["position_metrics"] if (row.get("volatility_pct") or 0) >= 100}
    if volatile_symbols and (account.get("net_assets") or 0) > 0:
        value = sum(abs(row.get("market_value_base") or 0) for row in account["positions"] if row["symbol"] in volatile_symbols)
        risk["risk_factors"].append({"name": "高历史波动（年化超过 100%）", "weight_pct": round(value / account["net_assets"] * 100, 2)})

    checks = data_quality(account, {"errors": errors})["checks"] + [
        row for row in payload.get("quality", {}).get("checks", []) if row.get("name") not in ACCOUNT_CHECKS
    ]
    if raw_account.get("fallbacks"):
        checks.append({
            "name": "账户数据回退", "status": "warn", "actual": raw_account["fallbacks"],
            "formula": "快速刷新失败时沿用最近一次已审计账户快照，并明确标记时间",
        })
    statuses = [row.get("status") for row in checks]
    payload["raw"]["account"] = raw_account
    payload["normalized"]["account"] = account
    payload["risk"] = risk
    payload["quality"] = {"status": "fail" if "fail" in statuses else "warn" if "warn" in statuses else "pass", "checks": checks}
    payload["errors"] = [r for r in payload.get("errors", []) if r.get("module") not in ACCOUNT_MODULES] + errors
    payload["lineage"] = [r for r in payload.get("lineage", []) if r.get("module") not in ACCOUNT_MODULES] + lineage
    payload["account_refreshed_at"] = account.get("data_as_of")
    payload["account_attempted_at"] = refreshed_at
    payload["sync_summary"] = sync_summary(payload)
    return payload


def quick_refresh() -> dict[str, Any]:
    """Refresh broker account facts only; designed for automatic page reloads."""
    latest_path = DATA_DIR / "latest.json"
    if not latest_path.exists():
        raise RuntimeError("尚无全量快照，请先执行一次全量刷新")

    with file_lock(DATA_DIR / "refresh.lock", blocking=False, error_message="全量刷新正在运行，本次沿用其结果", mode="w"):
        config = load_config()
        payload = json.loads(latest_path.read_text(encoding="utf-8"))
        previous = scoped_account(payload.get("raw", {}).get("account", {}), config)
        started = now_utc()
        client = LongbridgeClient(timeout=min(15, config["operations"]["request_timeout_seconds"]))
        errors: list[dict[str, str]] = []
        lineage: list[dict[str, Any]] = []
        results: dict[str, Any] = {}

        tasks: list[tuple[str, str, str, Any, tuple[type[Exception], ...]]] = [
            ("assets", "assets", "Longbridge CLI/OpenAPI", lambda: client.run("assets"), (LongbridgeError, OSError, ValueError)),
            ("portfolio", "portfolio", "Longbridge CLI/OpenAPI", lambda: client.run("portfolio"), (LongbridgeError, OSError, ValueError)),
            ("orders", "orders", "Longbridge CLI/OpenAPI", lambda: client.run("order"), (LongbridgeError, OSError, ValueError)),
            ("exchange_rates", "exchange_rates", "Longbridge CLI/OpenAPI", lambda: client.run("exchange-rate"), (LongbridgeError, OSError, ValueError)),
        ]
        if broker_enabled(config, "futu"):
            tasks.append(("futu", "futu_account", "Futu OpenAPI (read-only)", fetch_futu_account, (FutuError, OSError, ValueError)))

        with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
            submitted = [(key, mod, source, pool.submit(fn), exc_types) for key, mod, source, fn, exc_types in tasks]
            for key, mod, source, future, exc_types in submitted:
                try:
                    value = future.result()
                    results[key] = value
                    if key == "futu":
                        write_json_atomic(DATA_DIR / "cache" / "futu-account.json", value)
                    captured = value["captured_at"] if key == "futu" else now_utc().isoformat()
                    lineage.append({"module": mod, "source": source, "captured_at": captured, "status": "ok"})
                except exc_types as exc:
                    errors.append({"module": mod, "error": str(exc)})
                    results[key] = None
                    lineage.append({"module": mod, "source": source, "captured_at": now_utc().isoformat(), "status": "error", "error": str(exc)})

        raw_account = {
            **previous,
            "captured_at": started.isoformat(),
            "attempted_at": started.isoformat(),
            "module_success_at": {m: module_time(previous, m) for m in ("portfolio", "assets", "exchange_rates", "orders")},
        }
        for mod, value in results.items():
            if (mod == "orders" and value is not None) or (mod != "orders" and is_usable_account_module(mod, value)):
                raw_account["module_success_at"][mod] = next((r["captured_at"] for r in lineage if r.get("module") == mod), started.isoformat())

        fallbacks: list[dict[str, Any]] = []
        for mod in ("portfolio", "assets", "exchange_rates"):
            if is_usable_account_module(mod, results.get(mod)):
                raw_account[mod] = results[mod]
            elif is_usable_account_module(mod, previous.get(mod)):
                fallbacks.append({"module": mod, "captured_at": module_time(previous, mod), "source": "previous account snapshot"})
        raw_account["orders"] = results["orders"] if results.get("orders") is not None else previous.get("orders", [])
        if results.get("orders") is None:
            fallbacks.append({"module": "orders", "captured_at": module_time(previous, "orders"), "source": "previous account snapshot"})
        if results.get("futu"):
            raw_account["futu"] = results["futu"]
        elif previous.get("futu"):
            raw_account["futu"] = {**previous["futu"], "status": "fallback"}
            fallbacks.append({"module": "futu", "captured_at": previous["futu"].get("captured_at"), "source": "previous account snapshot"})

        raw_account["fallbacks"] = fallbacks
        lineage.extend({**item, "status": "fallback", "attempted_at": started.isoformat()} for item in fallbacks)

        finished = now_utc().isoformat()
        payload = merge_account_payload(payload, raw_account, errors, lineage, config, finished)
        payload["nav_record"] = record_nav({**payload, "generated_at": finished})
        payload["nav_history"] = nav_history(current_account=payload["normalized"]["account"])
        publish_snapshot(payload, "complete", DATA_DIR)
        return {
            "account_refreshed_at": payload.get("account_refreshed_at"),
            "sync_summary": payload.get("sync_summary"),
            "elapsed_ms": round((now_utc() - started).total_seconds() * 1000),
            "quality": payload["quality"]["status"],
            "errors": errors,
        }
