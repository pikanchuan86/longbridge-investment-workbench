from __future__ import annotations

import math
import fcntl
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path
import re
import socket
from typing import Any

from core import DATA_DIR, now_utc, write_json_atomic
from datetime import datetime, timezone


FUTU_OPTION_RE = re.compile(
    r"^(?P<market>US)\.(?P<underlying>[A-Z0-9]+)(?P<expiry>\d{6})(?P<right>[CP])(?P<strike>\d+)$"
)


class FutuError(ValueError):
    def __init__(self, message, code=None):
        self.code = code or classify_futu_error(message)
        super().__init__(message)


FUTU_STATE_PATH = DATA_DIR / "futu-connection.json"
FUTU_RECOVERY_PATH = DATA_DIR / "futu-recovery.json"


def classify_futu_error(message):
    text = str(message).lower()
    if any(term in text for term in ("未登录", "未登陆", "重新登录", "重新登陆", "登录失效", "login", "log in", "session expired", "auth")):
        return "login_required"
    if any(term in text for term in ("未安装", "sdk unavailable", "no module")):
        return "sdk_missing"
    if any(term in text for term in ("超时", "timeout", "timed out", "network", "网络", "connection reset")):
        return "network_error"
    if "没有可读取的有效实盘账户" in text:
        return "account_unavailable"
    return "query_error"


def _read_state(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _opend_process_running():
    try:
        result = subprocess.run(["ps", "-axo", "comm="], capture_output=True, text=True, timeout=2)
        return any(Path(line.strip()).name in ("Futu_OpenD", "FutuOpenD") for line in result.stdout.splitlines())
    except (OSError, subprocess.TimeoutExpired):
        return None


def opend_health(host="127.0.0.1", port=11111):
    """Inspect local transport/process plus last SDK result; never launch or log in."""
    running = _opend_process_running() if host in ("127.0.0.1", "localhost", "::1") else None
    try:
        with socket.create_connection((host, port), timeout=0.25):
            pass
        listening = True
    except OSError:
        listening = False
    previous = _read_state(FUTU_STATE_PATH)
    if not listening:
        code = "process_missing" if running is False else "process_not_ready" if running else "connection_unavailable"
        detail = "Futu OpenD 当前未运行；不会自动重新打开。需要更新富途数据时，请打开 OpenD 并保持运行" if running is False else "OpenD 尚未监听行情端口，请检查进程或连接设置"
    else:
        code = previous.get("code") if previous.get("code") in ("login_required", "network_error", "account_unavailable") else "transport_ready"
        detail = {"login_required": "请在 OpenD 中手动完成登录，然后刷新账户", "network_error": "OpenD 已运行，上次券商查询网络异常，可重试账户同步", "account_unavailable": "OpenD 已连接，但没有可读取的实盘账户"}.get(code, "OpenD 端口已连接；账户权限以本次查询为准")
    return {"status": code, "process_running": running, "listening": listening, "checked_at": now_utc().isoformat(),
            "detail": detail, "last_query_at": previous.get("checked_at"), "last_query_status": previous.get("code"),
            "can_start": code == "process_missing", "recovery": _read_state(FUTU_RECOVERY_PATH)}


def recover_opend(cooldown_seconds=300):
    """Explicit recovery action: one background launch only when OpenD is absent."""
    FUTU_RECOVERY_PATH.parent.mkdir(parents=True, exist_ok=True)
    with FUTU_RECOVERY_PATH.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        health = opend_health()
        if not health["can_start"]:
            return {**health, "started": False, "action": "manual_login" if health["status"] == "login_required" else "already_running_or_unknown"}
        previous = _read_state(FUTU_RECOVERY_PATH)
        now = now_utc()
        try:
            last = datetime.fromisoformat(previous["attempted_at"]).astimezone(timezone.utc)
            remaining = max(0, int(max(30, cooldown_seconds) - (now - last).total_seconds()))
        except (KeyError, ValueError, TypeError):
            remaining = 0
        if remaining:
            return {**health, "started": False, "action": "cooldown", "retry_after_seconds": remaining}
        attempt = {"attempted_at": now.isoformat(), "status": "starting"}
        write_json_atomic(FUTU_RECOVERY_PATH, attempt)
        try:
            result = subprocess.run(["open", "-gja", "Futu_OpenD"], capture_output=True, timeout=3)
            success = result.returncode == 0
            attempt["status"] = "launch_requested" if success else "launch_failed"
        except (OSError, subprocess.TimeoutExpired):
            success = False
            attempt["status"] = "launch_failed"
        write_json_atomic(FUTU_RECOVERY_PATH, attempt)
        return {"status": attempt["status"], "started": success, "action": "wait_then_refresh" if success else "open_manually",
                "detail": "已发送启动请求，尚未确认端口就绪；请稍后检查连接，如需登录请在 OpenD 中完成" if success else "OpenD 启动失败，请手动打开应用", "recovery": attempt}


def _record_query(code):
    try:
        write_json_atomic(FUTU_STATE_PATH, {"code": code, "checked_at": now_utc().isoformat()})
    except OSError:
        pass


def longbridge_symbol(code: Any) -> str:
    """Convert Futu market-first symbols to the workbench market-last form."""
    value = str(code or "").upper()
    option = FUTU_OPTION_RE.match(value)
    if option:
        raw = option.groupdict()
        return f"{raw['underlying']}{raw['expiry']}{raw['right']}{raw['strike'].zfill(6)}.{raw['market']}"
    if "." not in value:
        return value
    market, symbol = value.split(".", 1)
    if market == "HK":
        symbol = symbol.lstrip("0") or "0"
    return f"{symbol}.{market}"


def _number(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _valid(value: Any) -> bool:
    # Explicit SDK validity flags take precedence over numeric placeholders.
    return value is not None and str(value).lower() in ("true", "1", "1.0")


def _text(value: Any) -> str | None:
    result = str(value or "").strip()
    return result if result and result.lower() != "nan" else None


def _fetch_futu_account(host: str = "127.0.0.1", port: int = 11111) -> dict[str, Any]:
    """Read active real-account assets and positions. This module has no trade calls."""
    # The Futu SDK retries a refused connection for a long time. A short local
    # socket preflight lets the dashboard fall back immediately when OpenD is
    # closed instead of leaving a page refresh spinning indefinitely.
    try:
        with socket.create_connection((host, port), timeout=0.25):
            pass
    except OSError as exc:
        code = "process_missing" if _opend_process_running() is False else "process_not_ready"
        raise FutuError(f"Futu OpenD 未连接（{host}:{port}）", code) from exc
    try:
        from futu import (  # type: ignore
            RET_OK,
            OpenSecTradeContext,
            SecurityFirm,
            TrdEnv,
            TrdMarket,
        )
    except ImportError as exc:
        raise FutuError("未安装 Futu OpenAPI Python SDK") from exc

    try:
        context = OpenSecTradeContext(
            filter_trdmarket=TrdMarket.US,
            host=host,
            port=port,
            security_firm=SecurityFirm.FUTUSECURITIES,
        )
    except Exception as exc:  # SDK exposes several connection exception types
        raise FutuError(f"无法连接 Futu OpenD {host}:{port}: {exc}") from exc

    try:
        ret, accounts = context.get_acc_list()
        if ret != RET_OK:
            raise FutuError(f"富途账户列表读取失败: {accounts}")
        active = accounts[
            (accounts["trd_env"] == TrdEnv.REAL)
            & (accounts["acc_status"].astype(str) == "ACTIVE")
        ]
        if active.empty:
            raise FutuError("富途没有可读取的有效实盘账户")

        summaries: list[dict[str, Any]] = []
        positions: list[dict[str, Any]] = []
        for _, account in active.iterrows():
            account_id = int(account["acc_id"])
            account_key = "futu-" + hashlib.sha256(str(account_id).encode()).hexdigest()[:12]
            info_ret, info = context.accinfo_query(
                trd_env=TrdEnv.REAL, acc_id=account_id, refresh_cache=True
            )
            if info_ret != RET_OK or info.empty:
                raise FutuError(f"富途账户资产读取失败: {info}")
            item = info.iloc[0]
            summaries.append({
                "account_key": account_key,
                "currency": _text(item.get("currency")),
                "total_assets": _number(item.get("total_assets")),
                "cash": _number(item.get("cash")),
                "market_val": _number(item.get("market_val")),
                "buy_power": _number(item.get("power")),
                "initial_margin": _number(item.get("initial_margin")),
                "maintenance_margin": _number(item.get("maintenance_margin")),
                "unrealized_pl": _number(item.get("unrealized_pl")),
                "realized_pl": _number(item.get("realized_pl")),
                "risk_level": _text(item.get("exposure_level")) or _text(item.get("risk_status")),
                "margin_call_requirement": _number(item.get("margin_call_margin")),
            })

            position_ret, rows = context.position_list_query(
                trd_env=TrdEnv.REAL, acc_id=account_id, refresh_cache=True
            )
            if position_ret != RET_OK:
                raise FutuError(f"富途持仓读取失败: {rows}")
            for _, row in rows.iterrows():
                quantity = _number(row.get("qty"))
                if not quantity:
                    continue
                positions.append({
                    "account_key": account_key,
                    "symbol": longbridge_symbol(row.get("code")),
                    "futu_code": _text(row.get("code")),
                    "name": _text(row.get("stock_name")),
                    "quantity": quantity,
                    "available_quantity": _number(row.get("can_sell_qty")),
                    "cost_price": _number(row.get("cost_price")),
                    "market_price": _number(row.get("nominal_price")),
                    "market_value": _number(row.get("market_val")),
                    "position_pnl": _number(row.get("pl_val")) if _valid(row.get("pl_val_valid")) else None,
                    "unrealized_pnl": _number(row.get("pl_val")) if _valid(row.get("pl_val_valid")) else None,
                    "unrealized_pl": _number(row.get("unrealized_pl")),
                    "realized_pl": _number(row.get("realized_pl")),
                    "average_cost": _number(row.get("average_cost")),
                    "diluted_cost": _number(row.get("diluted_cost")),
                    "cost_price_valid": _valid(row.get("cost_price_valid")),
                    "pl_val_valid": _valid(row.get("pl_val_valid")),
                    "pl_ratio_valid": _valid(row.get("pl_ratio_valid")),
                    "pnl_pct": _number(row.get("pl_ratio")),
                    "today_pnl": _number(row.get("today_pl_val")),
                    "currency": _text(row.get("currency")),
                    "position_side": _text(row.get("position_side")),
                })
        return {
            "captured_at": now_utc().isoformat(),
            "status": "ok",
            "accounts": summaries,
            "positions": positions,
        }
    except FutuError:
        raise
    except Exception as exc:
        raise FutuError(f"富途只读查询失败: {exc}") from exc
    finally:
        context.close()


def fetch_futu_account(host: str = "127.0.0.1", port: int = 11111, timeout: float = 6) -> dict[str, Any]:
    """A killable read-only SDK worker; timeout never leaves a background query."""
    with tempfile.TemporaryDirectory(prefix="workbench-futu-") as folder:
        result_path = Path(folder) / "result.json"
        try:
            subprocess.run([sys.executable, str(Path(__file__).resolve()), host, str(port), str(result_path)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=timeout, check=False)
        except subprocess.TimeoutExpired as exc:
            _record_query("network_error")
            raise FutuError(f"富途账户查询超过 {timeout:g} 秒，保留最后成功快照", "network_error") from exc
        try:
            result = json.loads(result_path.read_text())
        except (OSError, ValueError) as exc:
            _record_query("query_error")
            raise FutuError("富途查询进程未返回有效结果") from exc
        if result.get("error"):
            error = FutuError(result["error"], result.get("code"))
            _record_query(error.code)
            raise error
        _record_query("ok")
        return result["data"]


if __name__ == "__main__":
    from core import write_json_atomic
    try:
        result = {"data": _fetch_futu_account(sys.argv[1], int(sys.argv[2]))}
    except Exception as exc:
        result = {"error": str(exc), "code": getattr(exc, "code", classify_futu_error(exc))}
    write_json_atomic(Path(sys.argv[3]), result)
