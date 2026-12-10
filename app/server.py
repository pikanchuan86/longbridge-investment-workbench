from __future__ import annotations

import json
import os
import signal
import sys
import threading
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
from advisor import advisor_status, generate_followups, stream_advisor_reply  # noqa: E402
from alerts import notification_status  # noqa: E402
from backups import DailyBackups  # noqa: E402
from charts_bridge import list_recent_cards, run_chart_card, safe_chart_image_path  # noqa: E402
from core import DATA_DIR, decimal, load_config, read_json_safe  # noqa: E402
from freshness import health_summary  # noqa: E402
from futu_client import opend_health, recover_opend  # noqa: E402
from macro_fred import fetch_macro_snapshot  # noqa: E402
from wealth_day import local_mind_the_gap_report  # noqa: E402
from performance import import_cash_flows, inspect_cash_flow_csv, performance_summary  # noqa: E402
from refresh_jobs import RefreshJobs  # noqa: E402
from research import generate as generate_research  # noqa: E402
import research_library  # noqa: E402
from research_library import library, report_preview, save_card  # noqa: E402
from storage import add_decision, decision_review, update_decision  # noqa: E402


REFRESH_JOBS = RefreshJobs()
DAILY_BACKUPS = DailyBackups()
STATIC_ASSETS = {"/dashboard.js", "/dashboard-v4.js", "/dashboard-pro.js", "/dashboard-advisor.js", "/dashboard-bootstrap.js", "/dashboard.css"}
CASH_FLOW_TEMPLATE = b"source_id,account_key,occurred_at,currency,amount,flow_type,transfer_id,fx_rate_to_base\n"


class ResearchCoordinator:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.state = {"status": "idle", "symbol": None, "started_at": None, "finished_at": None, "error": None}

    def start(self, symbol: str) -> bool:
        symbol = symbol.strip().upper()
        if not symbol or len(symbol) > 32 or "." not in symbol:
            raise ValueError("请输入带市场后缀的标的，例如 NVDA.US")
        with self.lock:
            if self.state["status"] == "running":
                return False
            self.state = {"status": "running", "symbol": symbol, "started_at": datetime.now(timezone.utc).isoformat(), "finished_at": None, "error": None}
        threading.Thread(target=self._run, args=(symbol,), name="research-report", daemon=True).start()
        return True

    def _run(self, symbol: str) -> None:
        started = self.state["started_at"]
        try:
            final = {"status": "complete", "symbol": symbol, "started_at": started, "finished_at": datetime.now(timezone.utc).isoformat(), "error": None, **generate_research(symbol)}
        except Exception as exc:
            final = {"status": "error", "symbol": symbol, "started_at": started, "finished_at": datetime.now(timezone.utc).isoformat(), "error": str(exc)}
        with self.lock:
            self.state = final

    def snapshot(self) -> dict:
        with self.lock:
            return dict(self.state)


RESEARCH_COORDINATOR = ResearchCoordinator()


class Handler(BaseHTTPRequestHandler):
    server_version = "LongbridgeCodexWorkbench/4"

    def common_headers(self, content_type: str, length: int) -> None:
        for key, value in (
            ("Content-Type", content_type), ("Content-Length", str(length)), ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"),
            ("Cross-Origin-Resource-Policy", "same-origin"), ("Referrer-Policy", "no-referrer"),
            ("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"),
        ):
            self.send_header(key, value)

    def send_bytes(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.common_headers(content_type, len(body))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_json(self, status: int, payload: object) -> None:
        self.send_bytes(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def send_sse(self, events) -> None:
        self.send_response(HTTPStatus.OK)
        for key, value in (
            ("Content-Type", "text/event-stream; charset=utf-8"),
            ("Cache-Control", "no-store"),
            ("X-Accel-Buffering", "no"),
            ("X-Content-Type-Options", "nosniff"),
            ("X-Frame-Options", "DENY"),
            ("Cross-Origin-Resource-Policy", "same-origin"),
            ("Referrer-Policy", "no-referrer"),
        ):
            self.send_header(key, value)
        self.end_headers()
        for event in events:
            try:
                self.wfile.write(f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode("utf-8"))
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                break

    def read_json(self, max_bytes: int = 64_000) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > max_bytes:
            raise ValueError(f"请求体为空或超过 {max_bytes // 1000}KB")
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def allowed_request(self, write: bool = False) -> bool:
        port = self.server.server_port
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"} | ({"127.0.0.1", "localhost", "[::1]"} if port == 80 else set())
        supplied = self.headers.get_all("Host", [])
        host = supplied[0].lower() if len(supplied) == 1 else ""
        origin, site = self.headers.get("Origin"), self.headers.get("Sec-Fetch-Site")
        valid = (host in hosts and self.path.startswith("/") and not self.path.startswith("//")
                 and site in (None, "none", "same-origin")
                 and (origin is None or origin == "http://" + host)
                 and (not write or origin is not None))
        if not valid:
            self.send_json(HTTPStatus.FORBIDDEN, {"error": "仅允许受信任的本机同源请求"})
        return valid

    def latest_path(self) -> Path:
        ui = DATA_DIR / "ui-latest.json"
        return ui if ui.exists() else DATA_DIR / "latest.json"

    @staticmethod
    def snapshot_version(stat) -> str:
        return f"{stat.st_mtime_ns}-{stat.st_size}-{stat.st_ino}"

    def current_decision_review(self) -> dict:
        latest = DATA_DIR / "latest.json"
        if not latest.exists():
            return decision_review()
        payload = json.loads(latest.read_text(encoding="utf-8"))
        quotes = {r.get("symbol"): decimal(r.get("last")) for r in payload.get("watchlist", {}).get("quotes", []) if r.get("symbol")}
        return decision_review(quotes, payload.get("normalized", {}).get("account", {}).get("executions", []))

    def _health_payload(self) -> dict:
        payload = read_json_safe(DATA_DIR / "ui-latest.json")
        payload["alerts"] = notification_status(load_config())
        health = health_summary(payload, REFRESH_JOBS.snapshot())
        health["backup"] = DAILY_BACKUPS.status()
        if health["backup"]["status"] != "ok":
            health["status"] = "degraded"
        return {**health, "version": 4, "latest_exists": bool(payload),
                "refresh": REFRESH_JOBS.snapshot(kind="full"), "quick_refresh": REFRESH_JOBS.snapshot(kind="quick")}

    def do_GET(self) -> None:
        if not self.allowed_request():
            return
        parsed = urlparse(self.path)
        path, q = parsed.path, lambda k, d="": (parse_qs(parsed.query).get(k) or [d])[0]
        if path in ("/", "/dashboard.html"):
            return self.send_bytes(HTTPStatus.OK, (ROOT / "dashboard.html").read_bytes(), "text/html; charset=utf-8")
        if path in STATIC_ASSETS:
            target = ROOT / path.lstrip("/")
            if not target.exists():
                return self.send_json(HTTPStatus.NOT_FOUND, {"error": "文件不存在"})
            return self.send_bytes(HTTPStatus.OK, target.read_bytes(), "text/css; charset=utf-8" if path.endswith(".css") else "application/javascript; charset=utf-8")
        if path == "/api/cash-flow-template":
            return self.send_bytes(HTTPStatus.OK, CASH_FLOW_TEMPLATE, "text/csv; charset=utf-8")
        if path in ("/api/latest", "/api/snapshot-version"):
            latest = self.latest_path()
            if not latest.exists():
                return self.send_json(HTTPStatus.NOT_FOUND, {"error": "尚未刷新数据"})
            if path == "/api/snapshot-version":
                return self.send_json(HTTPStatus.OK, {"version": self.snapshot_version(latest.stat()), "backup": DAILY_BACKUPS.status()})
            with latest.open(encoding="utf-8") as handle:
                payload = json.load(handle)
                payload["snapshot_version"] = self.snapshot_version(os.fstat(handle.fileno()))
            payload.update(alerts=notification_status(load_config()), backup=DAILY_BACKUPS.status())
            return self.send_json(HTTPStatus.OK, payload)
        if path == "/api/charts/image":
            target = safe_chart_image_path(q("name"))
            if not target:
                return self.send_json(HTTPStatus.NOT_FOUND, {"error": "研判图片不存在"})
            return self.send_bytes(HTTPStatus.OK, target.read_bytes(), "image/png")
        if path == "/api/research-report":
            name = q("name")
            reports = research_library.REPORTS.resolve()
            target = (reports / Path(name).name).resolve()
            if not name or target.parent != reports or target.suffix != ".md" or not target.exists():
                return self.send_json(HTTPStatus.NOT_FOUND, {"error": "研报不存在"})
            return self.send_bytes(HTTPStatus.OK, report_preview(target).encode("utf-8"), "text/markdown; charset=utf-8")

        json_routes = {
            "/api/advisor/status": advisor_status,
            "/api/macro/fred": lambda: fetch_macro_snapshot(refresh=q("refresh") == "1"),
            "/api/wealth-day/gap": lambda: local_mind_the_gap_report(read_json_safe(self.latest_path())),
            "/api/charts/recent": lambda: {"items": list_recent_cards()},
            "/api/backup-status": DAILY_BACKUPS.status,
            "/api/decisions": self.current_decision_review,
            "/api/health": self._health_payload,
            "/api/research-library": lambda: library(q("q")),
            "/api/performance": lambda: performance_summary(base_currency=load_config()["base_currency"]),
            "/api/opend-health": opend_health,
            "/api/refresh-job": lambda: REFRESH_JOBS.snapshot(job_id=q("id")),
            "/api/refresh-status": lambda: REFRESH_JOBS.snapshot(kind="full"),
            "/api/quick-refresh-status": lambda: REFRESH_JOBS.snapshot(kind="quick"),
            "/api/research-status": RESEARCH_COORDINATOR.snapshot,
        }
        if handler := json_routes.get(path):
            return self.send_json(HTTPStatus.OK, handler())
        self.send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        if not self.allowed_request(write=True):
            return
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path == "/api/advisor/chat":
                return self.send_sse(stream_advisor_reply(self.read_json(256_000)))
            if path == "/api/advisor/followups":
                body = self.read_json(64_000)
                items = generate_followups(
                    str(body.get("question") or ""),
                    str(body.get("answer") or ""),
                    symbol=str(body.get("symbol") or ""),
                    chart_title=str(body.get("chart_title") or ""),
                )
                return self.send_json(HTTPStatus.OK, {"followUps": items})
            if path == "/api/backup":
                state = DAILY_BACKUPS.run_if_due(force=True)
                if state["status"] == "ok":
                    return self.send_json(HTTPStatus.CREATED, {"backup": str(DAILY_BACKUPS.destination / state["last_success"]["file"]), **state})
                status = HTTPStatus.CONFLICT if state["status"] == "running" else HTTPStatus.INTERNAL_SERVER_ERROR
                return self.send_json(status, {**state, "error": state.get("error") or state["detail"]})
            if path.startswith("/api/decisions/"):
                return self.send_json(HTTPStatus.OK, update_decision(int(path.rsplit("/", 1)[-1]), self.read_json()))
            post_routes = {
                "/api/charts/run": (HTTPStatus.OK, lambda: (lambda b: run_chart_card(str(b.get("kind", "")), b.get("symbol"), b.get("date")))(self.read_json())),
                "/api/research-card": (HTTPStatus.OK, lambda: save_card(self.read_json())),
                "/api/cash-flows/inspect": (HTTPStatus.OK, lambda: inspect_cash_flow_csv(str(self.read_json(2_000_000).get("csv", "")))),
                "/api/cash-flows": (HTTPStatus.OK, lambda: (lambda b: import_cash_flows(b.get("payload", b), dry_run=bool(b.get("dry_run", True))))(self.read_json(2_000_000))),
                "/api/opend-recover": (HTTPStatus.OK, recover_opend),
                "/api/refresh": (HTTPStatus.ACCEPTED, lambda: REFRESH_JOBS.start("full", verify_options=(parse_qs(parsed.query).get("verify_options") or ["0"])[0] == "1")),
                "/api/quick-refresh": (HTTPStatus.ACCEPTED, lambda: REFRESH_JOBS.start("quick")),
                "/api/research": (HTTPStatus.ACCEPTED, lambda: {"started": RESEARCH_COORDINATOR.start(str(self.read_json().get("symbol", ""))), **RESEARCH_COORDINATOR.snapshot()}),
                "/api/decisions": (HTTPStatus.CREATED, lambda: add_decision(self.read_json())),
            }
            if entry := post_routes.get(path):
                return self.send_json(entry[0], entry[1]())
            self.send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
        except (ValueError, json.JSONDecodeError) as exc:
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:
            self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def log_message(self, fmt: str, *args: object) -> None:
        return


def background_refresh(stop: threading.Event) -> None:
    """Refresh inside the local process; never creates Codex sessions."""
    interval = max(1, int(load_config()["operations"]["refresh_minutes"])) * 60
    while not stop.wait(interval):
        REFRESH_JOBS.start("full")


if __name__ == "__main__":
    address = ("127.0.0.1", 8765)
    print(f"Longbridge Codex Workbench v4: http://{address[0]}:{address[1]}")
    stop_event = threading.Event()
    server = ThreadingHTTPServer(address, Handler)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: (REFRESH_JOBS.shutdown(), sys.exit(0)))
    REFRESH_JOBS.recover()
    threading.Thread(target=background_refresh, args=(stop_event,), name="workbench-refresh", daemon=True).start()
    threading.Thread(target=DAILY_BACKUPS.run, args=(stop_event,), name="workbench-backups", daemon=True).start()
    REFRESH_JOBS.start("full")
    try:
        server.serve_forever()
    finally:
        stop_event.set()
        REFRESH_JOBS.shutdown()
        server.server_close()
