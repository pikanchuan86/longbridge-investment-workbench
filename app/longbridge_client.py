from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any, Iterable


READ_ONLY_COMMANDS = {
    "assets",
    "portfolio",
    "positions",
    "order",
    "profit-analysis",
    "quote",
    "depth",
    "trades",
    "capital",
    "anomaly",
    "kline",
    "calc-index",
    "option",
    "market-temp",
    "market-status",
    "exchange-rate",
    "financial-report",
    "institution-rating",
    "forecast-eps",
    "valuation",
    "news",
    "filing",
    "company",
    "operating",
}

# Longbridge OpenAPI currently caps this account at 10 concurrent connections.
# Keep headroom for the broker app and short-lived socket teardown between CLI calls.
CONNECTION_SLOTS = threading.BoundedSemaphore(6)
# A semaphore limits concurrency, but it does not stop several worker threads
# from opening their CLI processes in the same millisecond.  Longbridge also
# enforces a minimum gap between request starts.
REQUEST_START_LOCK = threading.Lock()
LAST_REQUEST_START = 0.0
MIN_REQUEST_INTERVAL_SECONDS = 0.05


def wait_for_request_slot() -> None:
    global LAST_REQUEST_START
    with REQUEST_START_LOCK:
        delay = MIN_REQUEST_INTERVAL_SECONDS - (time.monotonic() - LAST_REQUEST_START)
        if delay > 0:
            time.sleep(delay)
        LAST_REQUEST_START = time.monotonic()


@dataclass
class LongbridgeError(RuntimeError):
    command: list[str]
    message: str

    def __str__(self) -> str:
        return f"longbridge {' '.join(self.command)}: {self.message}"

    @property
    def code(self) -> str | None:
        match = re.search(r'''["']?\bcode["']?(?:\s*[:=]\s*|\s+)["']?(\d+)\b''', self.message, re.IGNORECASE)
        return match.group(1) if match else None

    @property
    def kind(self) -> str:
        if self.code == "301604":
            return "permission_denied"
        message = self.message.lower()
        if self.code == "401102" or ("access token" in message and any(word in message for word in ("revoked", "expired", "invalid"))):
            return "auth_error"
        if self.code == "301607" or "symbol count out of limit" in message or "out of limit" in message:
            return "quota_exceeded"
        if self.code == "301603" or "quote not found" in message:
            return "not_found"
        if self.code in ("429002", "429003") or "rate limit" in message or "connections limitation" in message:
            return "rate_limit"
        if "超时" in message or "timeout" in message or "timed out" in message:
            return "timeout"
        if any(word in message for word in ("connection", "network", "websocket", "dns", "网络")):
            return "network_error"
        return "request_error"


READ_ONLY_ORDER_SUBCOMMANDS = frozenset({"executions", "list", "history", "detail"})

FORBIDDEN_ORDER_TOKENS = frozenset({
    "submit", "place", "create", "buy", "sell", "cancel", "replace",
    "modify", "amend", "withdraw", "deposit", "transfer",
})


def _validate_read_only_invocation(command: str, arg_list: list[str]) -> None:
    if command not in READ_ONLY_COMMANDS:
        raise LongbridgeError([command], "命令未进入只读白名单")
    if command == "order":
        positionals = [a.lower() for a in arg_list if not a.startswith("-")]
        if positionals:
            if positionals[0] not in READ_ONLY_ORDER_SUBCOMMANDS:
                raise LongbridgeError([command, *arg_list], "订单子命令未进入只读白名单")
        for token in positionals:
            if token in FORBIDDEN_ORDER_TOKENS:
                raise LongbridgeError([command, *arg_list], "订单写操作被只读边界禁止")


class LongbridgeClient:
    """Narrow, read-only wrapper around the Longbridge CLI JSON interface."""

    def __init__(self, binary: str = "longbridge", timeout: int = 45):
        resolved = shutil.which(binary)
        if not resolved:
            raise LongbridgeError([], "CLI 未安装或不在 PATH")
        self.binary = resolved
        self.timeout = timeout

    def run(self, command: str, args: Iterable[str] = ()) -> Any:
        arg_list = [str(item) for item in args]
        _validate_read_only_invocation(command, arg_list)
        argv = [self.binary, command, *arg_list, "--format", "json"]
        # 429002 is the broader rate limit; 429003 is the minimum-start-gap
        # limit. Both are transient and safe to retry for read-only calls.
        for attempt in range(3):
            try:
                with CONNECTION_SLOTS:
                    wait_for_request_slot()
                    result = subprocess.run(
                        argv,
                        check=False,
                        capture_output=True,
                        text=True,
                        timeout=self.timeout,
                    )
            except subprocess.TimeoutExpired as exc:
                raise LongbridgeError(argv[1:], f"超时（{self.timeout}s）") from exc
            if result.returncode == 0:
                break
            message = (result.stderr or result.stdout or "未知错误").strip()
            if attempt < 2 and ("429002" in message or "429003" in message):
                time.sleep(2.5 if "429002" in message else 0.15 * (attempt + 1))
                continue
            raise LongbridgeError(argv[1:], message)
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise LongbridgeError(argv[1:], "返回值不是有效 JSON") from exc
