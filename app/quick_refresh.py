from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
from typing import Any

from core import DATA_DIR, load_config, now_utc, write_json_atomic, write_text_atomic, broker_enabled, scoped_account
from futu_client import FutuError, fetch_futu_account
from longbridge_client import LongbridgeClient, LongbridgeError
from normalize import data_quality, normalize_account, module_time
from freshness import sync_summary
from risk import portfolio_risk
from storage import nav_history, record_nav
from publishing import publish_snapshot


ACCOUNT_MODULES = {
    "assets", "portfolio", "orders", "exchange_rates", "futu_account",
}
ACCOUNT_CHECKS = {
    "持仓市值对账", "净资产粗对账", "汇率覆盖", "分券商持仓对账",
    "券商账户时效", "数据接口完整性", "账户数据回退", "持仓盈亏对账", "期权合约识别",
}
UI_KEYS = (
    "schema_version", "generated_at", "account_refreshed_at", "normalized",
    "quality", "risk", "watchlist", "market_score", "market_backtest",
    "stock_opportunities", "options", "decisions", "signal_performance",
    "nav_history", "lineage", "errors", "alerts", "sync_summary", "nav_record", "account_attempted_at",
)


def _usable(module: str, value: Any) -> bool:
    if module == "portfolio":
        return isinstance(value, dict) and bool(value.get("overview"))
    return bool(value)


def _preserve_market_metrics(current: dict[str, Any], previous: dict[str, Any]) -> None:
    old_by_symbol: dict[str, dict[str, Any]] = {}
    for row in previous.get("position_metrics", []):
        old_by_symbol.setdefault(str(row.get("symbol")), row)
    for row in current.get("position_metrics", []):
        old = old_by_symbol.get(str(row.get("symbol")))
        if not old:
            continue
        for field in ("beta_spy", "beta_spy_sample_count", "beta_spy_last_paired_date", "volatility_pct", "max_drawdown_pct"):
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
    if volatile_symbols and account.get("net_assets") and account["net_assets"] > 0:
        value = sum(abs(row.get("market_value_base") or 0) for row in account["positions"] if row["symbol"] in volatile_symbols)
        risk["risk_factors"].append({"name": "高历史波动（年化超过 100%）", "weight_pct": round(value / account["net_assets"] * 100, 2)})

    account_quality = data_quality(account, {"errors": errors})
    preserved_checks = [
        row for row in payload.get("quality", {}).get("checks", [])
        if row.get("name") not in ACCOUNT_CHECKS
    ]
    checks = account_quality["checks"] + preserved_checks
    if raw_account.get("fallbacks"):
        checks.append({
            "name": "账户数据回退", "status": "warn",
            "actual": raw_account["fallbacks"],
            "formula": "快速刷新失败时沿用最近一次已审计账户快照，并明确标记时间",
        })
    statuses = [row.get("status") for row in checks]

    old_errors = [
        row for row in payload.get("errors", [])
        if row.get("module") not in ACCOUNT_MODULES
    ]
    old_lineage = [
        row for row in payload.get("lineage", [])
        if row.get("module") not in ACCOUNT_MODULES
    ]
    payload["raw"]["account"] = raw_account
    payload["normalized"]["account"] = account
    payload["risk"] = risk
    payload["quality"] = {
        "status": "fail" if "fail" in statuses else "warn" if "warn" in statuses else "pass",
        "checks": checks,
    }
    payload["errors"] = old_errors + errors
    payload["lineage"] = old_lineage + lineage
    payload["account_refreshed_at"] = account.get("data_as_of")
    payload["account_attempted_at"] = refreshed_at
    payload["sync_summary"] = sync_summary(payload)
    return payload


def quick_refresh() -> dict[str, Any]:
    """Refresh broker account facts only; designed for automatic page reloads."""
    latest_path = DATA_DIR / "latest.json"
    if not latest_path.exists():
        raise RuntimeError("尚无全量快照，请先执行一次全量刷新")

    lock_path = DATA_DIR / "refresh.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_handle = lock_path.open("w")
    try:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("全量刷新正在运行，本次沿用其结果") from exc

        config = load_config()
        payload = json.loads(latest_path.read_text(encoding="utf-8"))
        previous = payload.get("raw", {}).get("account", {})
        started = now_utc()
        client = LongbridgeClient(timeout=min(15, config["operations"]["request_timeout_seconds"]))
        errors: list[dict[str, str]] = []
        lineage: list[dict[str, Any]] = []

        jobs = {
            "assets": lambda: client.run("assets"),
            "portfolio": lambda: client.run("portfolio"),
            "orders": lambda: client.run("order"),
            "exchange_rates": lambda: client.run("exchange-rate"),
        }
        results: dict[str, Any] = {}
        with ThreadPoolExecutor(max_workers=5) as pool:
            futures = {name: pool.submit(fn) for name, fn in jobs.items()}
            futu_future = pool.submit(fetch_futu_account) if broker_enabled(config, "futu") else None
            for name, future in futures.items():
                try:
                    results[name] = future.result()
                    lineage.append({"module": name, "source": "Longbridge CLI/OpenAPI", "captured_at": now_utc().isoformat(), "status": "ok"})
                except (LongbridgeError, OSError, ValueError) as exc:
                    errors.append({"module": name, "error": str(exc)})
                    results[name] = None
                    lineage.append({"module": name, "source": "Longbridge CLI/OpenAPI", "captured_at": now_utc().isoformat(), "status": "error", "error": str(exc)})
            if futu_future is not None:
                try:
                    results["futu"] = futu_future.result()
                    write_json_atomic(DATA_DIR / "cache" / "futu-account.json", results["futu"])
                    lineage.append({"module": "futu_account", "source": "Futu OpenAPI (read-only)", "captured_at": results["futu"]["captured_at"], "status": "ok"})
                except (FutuError, OSError, ValueError) as exc:
                    errors.append({"module": "futu_account", "error": str(exc)})
                    results["futu"] = None
                    lineage.append({"module": "futu_account", "source": "Futu OpenAPI (read-only)", "captured_at": now_utc().isoformat(), "status": "error", "error": str(exc)})

        previous = scoped_account(previous, config)
        raw_account = dict(previous)
        raw_account["captured_at"] = started.isoformat()
        raw_account["attempted_at"] = started.isoformat()
        raw_account["module_success_at"] = {module: module_time(previous, module) for module in ("portfolio", "assets", "exchange_rates", "orders")}
        for module, value in results.items():
            if (module == "orders" and value is not None) or (module != "orders" and _usable(module, value)):
                raw_account["module_success_at"][module] = next((row["captured_at"] for row in lineage if row.get("module") == module), started.isoformat())
        fallbacks: list[dict[str, Any]] = []
        for module in ("portfolio", "assets", "exchange_rates"):
            if _usable(module, results.get(module)):
                raw_account[module] = results[module]
            elif _usable(module, previous.get(module)):
                fallbacks.append({"module": module, "captured_at": module_time(previous, module), "source": "previous account snapshot"})
        raw_account["orders"] = results.get("orders") if results.get("orders") is not None else previous.get("orders", [])
        if results.get("futu"):
            raw_account["futu"] = results["futu"]
        elif previous.get("futu"):
            raw_account["futu"] = dict(previous["futu"])
            raw_account["futu"]["status"] = "fallback"
            fallbacks.append({"module": "futu", "captured_at": previous["futu"].get("captured_at"), "source": "previous account snapshot"})
        if results.get("orders") is None:
            fallbacks.append({"module": "orders", "captured_at": module_time(previous, "orders"), "source": "previous account snapshot"})
        raw_account["fallbacks"] = fallbacks
        for item in fallbacks:
            lineage.append({**item, "status": "fallback", "attempted_at": started.isoformat()})

        finished = now_utc().isoformat()
        payload = merge_account_payload(payload, raw_account, errors, lineage, config, finished)
        nav_snapshot = dict(payload)
        nav_snapshot["generated_at"] = finished
        payload["nav_record"] = record_nav(nav_snapshot)
        payload["nav_history"] = nav_history(current_account=payload["normalized"]["account"])

        publish_snapshot(payload, "complete", DATA_DIR)
        return {
            "account_refreshed_at": payload.get("account_refreshed_at"),
            "sync_summary": payload.get("sync_summary"),
            "elapsed_ms": round((now_utc() - started).total_seconds() * 1000),
            "quality": payload["quality"]["status"],
            "errors": errors,
        }
    finally:
        lock_handle.close()
