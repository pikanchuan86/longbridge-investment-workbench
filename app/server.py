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
from core import DATA_DIR, decimal, load_config  # noqa: E402
from refresh_jobs import RefreshJobs  # noqa: E402
from freshness import health_summary  # noqa: E402
from research import generate as generate_research  # noqa: E402
from storage import add_decision, decision_review, update_decision  # noqa: E402
from backups import DailyBackups
import research_library
from research_library import library, report_preview, save_card
from performance import import_cash_flows, inspect_cash_flow_csv, performance_summary
from futu_client import opend_health, recover_opend
from alerts import notification_status


REFRESH_JOBS = RefreshJobs()
DAILY_BACKUPS = DailyBackups()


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
        try:
            result = generate_research(symbol)
            final = {"status": "complete", "symbol": symbol, "started_at": self.state["started_at"], "finished_at": datetime.now(timezone.utc).isoformat(), "error": None, **result}
        except Exception as exc:
            final = {"status": "error", "symbol": symbol, "started_at": self.state["started_at"], "finished_at": datetime.now(timezone.utc).isoformat(), "error": str(exc)}
        with self.lock:
            self.state = final

    def snapshot(self) -> dict:
        with self.lock:
            return dict(self.state)


RESEARCH_COORDINATOR = ResearchCoordinator()


class Handler(BaseHTTPRequestHandler):
    server_version = "LongbridgeCodexWorkbench/4"

    def common_headers(self, content_type: str, length: int) -> None:
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")

    def send_bytes(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.common_headers(content_type, len(body))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # A browser reload may abandon an in-flight response; the service is healthy.
            pass

    def send_json(self, status: int, payload: object) -> None:
        self.send_bytes(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def read_json(self, max_bytes: int = 64_000) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > max_bytes:
            raise ValueError(f"请求体为空或超过 {max_bytes // 1000}KB")
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def allowed_request(self, write=False) -> bool:
        port = self.server.server_port
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
        if port == 80:
            hosts |= {"127.0.0.1", "localhost", "[::1]"}
        supplied = self.headers.get_all("Host", [])
        host = supplied[0].lower() if len(supplied) == 1 else ""
        origin = self.headers.get("Origin")
        site = self.headers.get("Sec-Fetch-Site")
        valid = (host in hosts and self.path.startswith("/") and not self.path.startswith("//")
                 and site in (None, "none", "same-origin"))
        if origin is not None:
            valid = valid and origin == "http://" + host
        if write and origin is None:
            valid = False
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
        quotes = {row.get("symbol"): decimal(row.get("last")) for row in payload.get("watchlist", {}).get("quotes", []) if row.get("symbol")}
        executions = payload.get("normalized", {}).get("account", {}).get("executions", [])
        return decision_review(quotes, executions)

    def do_GET(self) -> None:
        if not self.allowed_request():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ("/", "/dashboard.html"):
            body = (ROOT / "dashboard.html").read_bytes()
            self.send_bytes(HTTPStatus.OK, body, "text/html; charset=utf-8")
            return
        if path in ("/dashboard.js", "/dashboard-v4.js", "/dashboard-bootstrap.js", "/dashboard.css"):
            target = ROOT / path.lstrip("/")
            if target.exists():
                self.send_bytes(HTTPStatus.OK, target.read_bytes(), "text/css; charset=utf-8" if path.endswith(".css") else "application/javascript; charset=utf-8")
            else:
                self.send_json(HTTPStatus.NOT_FOUND, {"error": "文件不存在"})
            return
        if path in ("/api/latest", "/api/snapshot-version"):
            latest = self.latest_path()
            if not latest.exists():
                self.send_json(HTTPStatus.NOT_FOUND, {"error": "尚未刷新数据"})
                return
            if path == "/api/snapshot-version":
                self.send_json(HTTPStatus.OK, {"version": self.snapshot_version(latest.stat()), "backup": DAILY_BACKUPS.status()})
                return
            with latest.open(encoding="utf-8") as handle:
                payload = json.load(handle)
                version = self.snapshot_version(os.fstat(handle.fileno()))
            payload["snapshot_version"] = version
            payload["alerts"] = notification_status(load_config())
            payload["backup"] = DAILY_BACKUPS.status()
            self.send_json(HTTPStatus.OK, payload)
            return
        if path == "/api/backup-status":
            self.send_json(HTTPStatus.OK, DAILY_BACKUPS.status())
            return
        if path == "/api/decisions":
            self.send_json(HTTPStatus.OK, self.current_decision_review())
            return
        if path == "/api/health":
            try:
                payload = json.loads((DATA_DIR / "ui-latest.json").read_text())
            except (OSError, ValueError):
                payload = {}
            payload["alerts"] = notification_status(load_config())
            health = health_summary(payload, REFRESH_JOBS.snapshot())
            health["backup"] = DAILY_BACKUPS.status()
            if health["backup"]["status"] != "ok":
                health["status"] = "degraded"
            self.send_json(HTTPStatus.OK, {**health, "version": 4, "latest_exists": bool(payload), "refresh": REFRESH_JOBS.snapshot(kind="full"), "quick_refresh": REFRESH_JOBS.snapshot(kind="quick")})
            return
        if path == "/api/research-library":
            self.send_json(HTTPStatus.OK, library((parse_qs(parsed.query).get("q") or [""])[0]))
            return
        if path == "/api/performance":
            self.send_json(HTTPStatus.OK, performance_summary(base_currency=load_config()["base_currency"]))
            return
        if path == "/api/cash-flow-template":
            self.send_bytes(HTTPStatus.OK, b"source_id,account_key,occurred_at,currency,amount,flow_type,transfer_id,fx_rate_to_base\n", "text/csv; charset=utf-8")
            return
        if path == "/api/opend-health":
            self.send_json(HTTPStatus.OK, opend_health())
            return
        if path == "/api/refresh-job":
            job_id = (parse_qs(parsed.query).get("id") or [""])[0]
            self.send_json(HTTPStatus.OK, REFRESH_JOBS.snapshot(job_id=job_id))
            return
        if path == "/api/refresh-status":
            self.send_json(HTTPStatus.OK, REFRESH_JOBS.snapshot(kind="full"))
            return
        if path == "/api/quick-refresh-status":
            self.send_json(HTTPStatus.OK, REFRESH_JOBS.snapshot(kind="quick"))
            return
        if path == "/api/research-status":
            self.send_json(HTTPStatus.OK, RESEARCH_COORDINATOR.snapshot())
            return
        if path == "/api/research-report":
            name = (parse_qs(parsed.query).get("name") or [""])[0]
            reports = research_library.REPORTS.resolve()
            target = (reports / Path(name).name).resolve()
            if not name or target.parent != reports or target.suffix != ".md" or not target.exists():
                self.send_json(HTTPStatus.NOT_FOUND, {"error": "研报不存在"})
                return
            self.send_bytes(HTTPStatus.OK, report_preview(target).encode("utf-8"), "text/markdown; charset=utf-8")
            return
        self.send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        if not self.allowed_request(write=True):
            return
        path = urlparse(self.path).path
        try:
            if path == "/api/research-card":
                self.send_json(HTTPStatus.OK, save_card(self.read_json()))
                return
            if path == "/api/cash-flows/inspect":
                body = self.read_json(max_bytes=2_000_000)
                self.send_json(HTTPStatus.OK, inspect_cash_flow_csv(str(body.get("csv", ""))))
                return
            if path == "/api/cash-flows":
                body = self.read_json(max_bytes=2_000_000)
                self.send_json(HTTPStatus.OK, import_cash_flows(body.get("payload", body), dry_run=bool(body.get("dry_run", True))))
                return
            if path == "/api/opend-recover":
                self.send_json(HTTPStatus.OK, recover_opend())
                return
            if path == "/api/refresh":
                verify = (parse_qs(urlparse(self.path).query).get("verify_options") or ["0"])[0] == "1"
                self.send_json(HTTPStatus.ACCEPTED, REFRESH_JOBS.start("full", verify_options=verify))
                return
            if path == "/api/quick-refresh":
                self.send_json(HTTPStatus.ACCEPTED, REFRESH_JOBS.start("quick"))
                return
            if path == "/api/research":
                body = self.read_json()
                started = RESEARCH_COORDINATOR.start(str(body.get("symbol", "")))
                self.send_json(HTTPStatus.ACCEPTED, {"started": started, **RESEARCH_COORDINATOR.snapshot()})
                return
            if path == "/api/decisions":
                self.send_json(HTTPStatus.CREATED, add_decision(self.read_json()))
                return
            if path.startswith("/api/decisions/"):
                decision_id = int(path.rsplit("/", 1)[-1])
                self.send_json(HTTPStatus.OK, update_decision(decision_id, self.read_json()))
                return
            if path == "/api/backup":
                state = DAILY_BACKUPS.run_if_due(force=True)
                if state["status"] == "ok":
                    self.send_json(HTTPStatus.CREATED, {"backup": str(DAILY_BACKUPS.destination / state["last_success"]["file"]), **state})
                else:
                    self.send_json(HTTPStatus.CONFLICT if state["status"] == "running" else HTTPStatus.INTERNAL_SERVER_ERROR,
                                   {**state, "error": state.get("error") or state["detail"]})
                return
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
    worker = threading.Thread(target=background_refresh, args=(stop_event,), name="workbench-refresh", daemon=True)
    backup_worker = threading.Thread(target=DAILY_BACKUPS.run, args=(stop_event,), name="workbench-backups", daemon=True)
    server = ThreadingHTTPServer(address, Handler)
    def handle_stop(signum, frame):
        REFRESH_JOBS.shutdown()
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, handle_stop)
    signal.signal(signal.SIGINT, handle_stop)
    REFRESH_JOBS.recover()
    worker.start()
    backup_worker.start()
    REFRESH_JOBS.start("full")
    try:
        server.serve_forever()
    finally:
        stop_event.set()
        REFRESH_JOBS.shutdown()
        server.server_close()
