from __future__ import annotations

from datetime import timezone
import hashlib
import json
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
from typing import Any

from core import DATA_DIR, decimal, file_lock, iso_datetime, now_utc, read_json_safe, write_json_atomic


FUTU_OPTION_RE = re.compile(r"^(?P<market>US)\.(?P<underlying>[A-Z0-9]+)(?P<expiry>\d{6})(?P<right>[CP])(?P<strike>\d+)$")
FUTU_STATE_PATH = DATA_DIR / "futu-connection.json"
FUTU_RECOVERY_PATH = DATA_DIR / "futu-recovery.json"


class FutuError(ValueError):
    def __init__(self, message, code=None):
        self.code = code or classify_futu_error(message)
        super().__init__(message)


def classify_futu_error(message):
    text = str(message).lower()
    for code, terms in (
        ("login_required", ("未登录", "未登陆", "重新登录", "重新登陆", "登录失效", "login", "log in", "session expired", "auth")),
        ("sdk_missing", ("未安装", "sdk unavailable", "no module")),
        ("network_error", ("超时", "timeout", "timed out", "network", "网络", "connection reset")),
        ("account_unavailable", ("没有可读取的有效实盘账户",)),
    ):
        if any(term in text for term in terms):
            return code
    return "query_error"


def _opend_process_running():
    try:
        result = subprocess.run(["ps", "-axo", "comm="], capture_output=True, text=True, timeout=2)
        return any(Path(line.strip()).name in ("Futu_OpenD", "FutuOpenD") for line in result.stdout.splitlines())
    except (OSError, subprocess.TimeoutExpired):
        return None


def _is_port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.25):
            return True
    except OSError:
        return False


def opend_health(host="127.0.0.1", port=11111):
    """Inspect local transport/process plus last SDK result; never launch or log in."""
    running = _opend_process_running() if host in ("127.0.0.1", "localhost", "::1") else None
    listening = _is_port_open(host, port)
    previous = read_json_safe(FUTU_STATE_PATH)
    if not listening:
        code = "process_missing" if running is False else "process_not_ready" if running else "connection_unavailable"
        detail = "Futu OpenD 当前未运行；不会自动重新打开。需要更新富途数据时，请打开 OpenD 并保持运行" if running is False else "OpenD 尚未监听行情端口，请检查进程或连接设置"
    else:
        code = previous.get("code") if previous.get("code") in ("login_required", "network_error", "account_unavailable") else "transport_ready"
        detail = {
            "login_required": "请在 OpenD 中手动完成登录，然后刷新账户",
            "network_error": "OpenD 已运行，上次券商查询网络异常，可重试账户同步",
            "account_unavailable": "OpenD 已连接，但没有可读取的实盘账户",
        }.get(code, "OpenD 端口已连接；账户权限以本次查询为准")
    return {
        "status": code, "process_running": running, "listening": listening, "checked_at": now_utc().isoformat(),
        "detail": detail, "last_query_at": previous.get("checked_at"), "last_query_status": previous.get("code"),
        "can_start": code == "process_missing", "recovery": read_json_safe(FUTU_RECOVERY_PATH),
    }


def recover_opend(cooldown_seconds=300):
    """Explicit recovery action: one background launch only when OpenD is absent."""
    with file_lock(FUTU_RECOVERY_PATH.with_suffix(".lock")):
        health = opend_health()
        if not health["can_start"]:
            return {**health, "started": False, "action": "manual_login" if health["status"] == "login_required" else "already_running_or_unknown"}
        last = iso_datetime(read_json_safe(FUTU_RECOVERY_PATH).get("attempted_at"))
        now = now_utc()
        remaining = max(0, int(max(30, cooldown_seconds) - (now - last.astimezone(timezone.utc)).total_seconds())) if last else 0
        if remaining:
            return {**health, "started": False, "action": "cooldown", "retry_after_seconds": remaining}
        attempt = {"attempted_at": now.isoformat(), "status": "starting"}
        write_json_atomic(FUTU_RECOVERY_PATH, attempt)
        try:
            success = subprocess.run(["open", "-gja", "Futu_OpenD"], capture_output=True, timeout=3).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            success = False
        attempt["status"] = "launch_requested" if success else "launch_failed"
        write_json_atomic(FUTU_RECOVERY_PATH, attempt)
        return {
            "status": attempt["status"], "started": success, "action": "wait_then_refresh" if success else "open_manually",
            "detail": "已发送启动请求，尚未确认端口就绪；请稍后检查连接，如需登录请在 OpenD 中完成" if success else "OpenD 启动失败，请手动打开应用",
            "recovery": attempt,
        }


def _record_query(code):
    try:
        write_json_atomic(FUTU_STATE_PATH, {"code": code, "checked_at": now_utc().isoformat()})
    except OSError:
        pass


def longbridge_symbol(code: Any) -> str:
    """Convert Futu market-first symbols to the workbench market-last form."""
    value = str(code or "").upper()
    if option := FUTU_OPTION_RE.match(value):
        raw = option.groupdict()
        return f"{raw['underlying']}{raw['expiry']}{raw['right']}{raw['strike'].zfill(6)}.{raw['market']}"
    if "." not in value:
        return value
    market, symbol = value.split(".", 1)
    if market == "HK":
        symbol = symbol.lstrip("0") or "0"
    return f"{symbol}.{market}"


def _valid(value: Any) -> bool:
    return value is not None and str(value).lower() in ("true", "1", "1.0")


def _text(value: Any) -> str | None:
    result = str(value or "").strip()
    return result if result and result.lower() != "nan" else None


def _fetch_futu_account(host: str = "127.0.0.1", port: int = 11111) -> dict[str, Any]:
    """Read active real-account assets and positions. This module has no trade calls."""
    if not _is_port_open(host, port):
        code = "process_missing" if _opend_process_running() is False else "process_not_ready"
        raise FutuError(f"Futu OpenD 未连接（{host}:{port}）", code)
    try:
        from futu import RET_OK, OpenSecTradeContext, SecurityFirm, TrdEnv, TrdMarket  # type: ignore
    except ImportError as exc:
        raise FutuError("未安装 Futu OpenAPI Python SDK") from exc
    try:
        context = OpenSecTradeContext(filter_trdmarket=TrdMarket.US, host=host, port=port, security_firm=SecurityFirm.FUTUSECURITIES)
    except Exception as exc:
        raise FutuError(f"无法连接 Futu OpenD {host}:{port}: {exc}") from exc

    try:
        ret, accounts = context.get_acc_list()
        if ret != RET_OK:
            raise FutuError(f"富途账户列表读取失败: {accounts}")
        active = accounts[(accounts["trd_env"] == TrdEnv.REAL) & (accounts["acc_status"].astype(str) == "ACTIVE")]
        if active.empty:
            raise FutuError("富途没有可读取的有效实盘账户")
        summaries, positions = [], []
        for _, account in active.iterrows():
            account_id = int(account["acc_id"])
            account_key = "futu-" + hashlib.sha256(str(account_id).encode()).hexdigest()[:12]
            info_ret, info = context.accinfo_query(trd_env=TrdEnv.REAL, acc_id=account_id, refresh_cache=True)
            if info_ret != RET_OK or info.empty:
                raise FutuError(f"富途账户资产读取失败: {info}")
            item = info.iloc[0]
            summaries.append({
                "account_key": account_key, "currency": _text(item.get("currency")),
                "total_assets": decimal(item.get("total_assets")), "cash": decimal(item.get("cash")),
                "market_val": decimal(item.get("market_val")), "buy_power": decimal(item.get("power")),
                "initial_margin": decimal(item.get("initial_margin")), "maintenance_margin": decimal(item.get("maintenance_margin")),
                "unrealized_pl": decimal(item.get("unrealized_pl")), "realized_pl": decimal(item.get("realized_pl")),
                "risk_level": _text(item.get("exposure_level")) or _text(item.get("risk_status")),
                "margin_call_requirement": decimal(item.get("margin_call_margin")),
            })
            position_ret, rows = context.position_list_query(trd_env=TrdEnv.REAL, acc_id=account_id, refresh_cache=True)
            if position_ret != RET_OK:
                raise FutuError(f"富途持仓读取失败: {rows}")
            for _, row in rows.iterrows():
                qty = decimal(row.get("qty"))
                if not qty:
                    continue
                pl_valid = _valid(row.get("pl_val_valid"))
                pl_val = decimal(row.get("pl_val")) if pl_valid else None
                positions.append({
                    "account_key": account_key, "symbol": longbridge_symbol(row.get("code")),
                    "futu_code": _text(row.get("code")), "name": _text(row.get("stock_name")),
                    "quantity": qty, "available_quantity": decimal(row.get("can_sell_qty")),
                    "cost_price": decimal(row.get("cost_price")), "market_price": decimal(row.get("nominal_price")),
                    "market_value": decimal(row.get("market_val")), "position_pnl": pl_val, "unrealized_pnl": pl_val,
                    "unrealized_pl": decimal(row.get("unrealized_pl")), "realized_pl": decimal(row.get("realized_pl")),
                    "average_cost": decimal(row.get("average_cost")), "diluted_cost": decimal(row.get("diluted_cost")),
                    "cost_price_valid": _valid(row.get("cost_price_valid")), "pl_val_valid": pl_valid,
                    "pl_ratio_valid": _valid(row.get("pl_ratio_valid")), "pnl_pct": decimal(row.get("pl_ratio")),
                    "today_pnl": decimal(row.get("today_pl_val")), "currency": _text(row.get("currency")),
                    "position_side": _text(row.get("position_side")),
                })
        return {"captured_at": now_utc().isoformat(), "status": "ok", "accounts": summaries, "positions": positions}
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
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout, check=False)
        except subprocess.TimeoutExpired as exc:
            _record_query("network_error")
            raise FutuError(f"富途账户查询超过 {timeout:g} 秒，保留最后成功快照", "network_error") from exc
        result = read_json_safe(result_path)
        if not result:
            _record_query("query_error")
            raise FutuError("富途查询进程未返回有效结果")
        if result.get("error"):
            error = FutuError(result["error"], result.get("code"))
            _record_query(error.code)
            raise error
        _record_query("ok")
        return result["data"]


if __name__ == "__main__":
    try:
        result = {"data": _fetch_futu_account(sys.argv[1], int(sys.argv[2]))}
    except Exception as exc:
        result = {"error": str(exc), "code": getattr(exc, "code", classify_futu_error(exc))}
    write_json_atomic(Path(sys.argv[3]), result)
