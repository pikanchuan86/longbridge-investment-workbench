from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import time
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from typing import Any

from core import DATA_DIR, DB_PATH, decimal, now_utc, write_json_atomic


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at TEXT NOT NULL,
  symbol TEXT NOT NULL,
  hard_gate INTEGER NOT NULL,
  soft_score INTEGER NOT NULL,
  verdict TEXT NOT NULL,
  thesis TEXT NOT NULL,
  exit_rule TEXT NOT NULL,
  emotion TEXT NOT NULL,
  reference_price REAL,
  followed_rules INTEGER,
  notes TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS refresh_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  status TEXT NOT NULL,
  error_count INTEGER NOT NULL DEFAULT 0,
  details_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS nav_snapshots (
  generated_at TEXT PRIMARY KEY,
  net_assets REAL,
  cash REAL,
  currency TEXT,
  payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_decisions_symbol_created ON decisions(symbol, created_at);
CREATE TABLE IF NOT EXISTS iv_history (
  day TEXT NOT NULL,
  symbol TEXT NOT NULL,
  iv REAL NOT NULL,
  PRIMARY KEY(day, symbol)
);
CREATE TABLE IF NOT EXISTS signal_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  day TEXT NOT NULL,
  kind TEXT NOT NULL,
  symbol TEXT NOT NULL,
  contract TEXT NOT NULL DEFAULT '',
  signal TEXT NOT NULL,
  score REAL,
  option_right TEXT,
  price REAL,
  created_at TEXT NOT NULL,
  fwd1_pct REAL,
  fwd5_pct REAL,
  fwd20_pct REAL,
  UNIQUE(day, kind, symbol, contract)
);
CREATE INDEX IF NOT EXISTS idx_signal_history_day ON signal_history(day);
"""


def connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(DB_PATH), timeout=10)
    try:
        DB_PATH.chmod(0o600)
    except FileNotFoundError:
        pass
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    columns = {row[1] for row in db.execute("PRAGMA table_info(decisions)")}
    if "side" not in columns:
        db.execute("ALTER TABLE decisions ADD COLUMN side TEXT NOT NULL DEFAULT 'BUY'")
    for column in ("report_name", "monitor_metrics", "review_due"):
        if column not in columns:
            db.execute(f"ALTER TABLE decisions ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
    run_columns = {row[1] for row in db.execute("PRAGMA table_info(refresh_runs)")}
    for column in ("job_id", "kind"):
        if column not in run_columns:
            db.execute(f"ALTER TABLE refresh_runs ADD COLUMN {column} TEXT")
    return db


def add_decision(payload: dict[str, Any]) -> dict[str, Any]:
    required = ["symbol", "hard_gate", "soft_score", "verdict", "thesis", "exit_rule", "emotion"]
    missing = [key for key in required if key not in payload]
    if missing:
        raise ValueError(f"缺少字段: {', '.join(missing)}")
    from symbols import canonical_symbol
    symbol = canonical_symbol(payload["symbol"])
    if not symbol or len(symbol) > 32:
        raise ValueError("标的格式无效")
    score = int(payload["soft_score"])
    if score < 0 or score > 8:
        raise ValueError("软分必须在 0–8")
    created_at = str(payload.get("created_at") or now_utc().isoformat())
    from research_library import validate_report
    validate_report(str(payload.get("report_name") or ""), symbol)
    review_due = str(payload.get("review_due") or "")
    if review_due:
        from datetime import date
        date.fromisoformat(review_due)
    with connect() as db:
        cursor = db.execute(
            """INSERT INTO decisions
            (created_at,symbol,hard_gate,soft_score,verdict,thesis,exit_rule,emotion,reference_price,followed_rules,notes,side,report_name,monitor_metrics,review_due)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (created_at, symbol, int(bool(payload["hard_gate"])), score, str(payload["verdict"]),
             str(payload["thesis"]), str(payload["exit_rule"]), str(payload["emotion"]),
             payload.get("reference_price"), payload.get("followed_rules"), str(payload.get("notes", "")), str(payload.get("side", "BUY")).upper(),
             str(payload.get("report_name") or ""), str(payload.get("monitor_metrics") or ""), review_due),
        )
        row_id = cursor.lastrowid
    return {"id": row_id, "created_at": created_at, "symbol": symbol}


def decision_review(current_quotes: dict[str, float] | None = None, executions: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    current_quotes = current_quotes or {}
    executions = executions or []
    with connect() as db:
        rows = [dict(row) for row in db.execute("SELECT * FROM decisions ORDER BY created_at DESC LIMIT 500")]
    for row in rows:
        row["review_is_due"] = bool(row.get("review_due") and row["review_due"] <= now_utc().date().isoformat() and row.get("followed_rules") is None)
        current = current_quotes.get(row["symbol"])
        matching = [item for item in executions if item.get("symbol") == row["symbol"] and item.get("time") and item["time"] >= row["created_at"]]
        execution = matching[0] if matching else None
        reference = row.get("reference_price") or (execution or {}).get("price")
        row["current_price"] = current
        direction = -1 if row.get("side") == "SELL" else 1
        row["matched_execution"] = execution
        row["return_since_pct"] = round((current / reference - 1) * 100 * direction, 2) if current and reference else None
    violations = [row for row in rows if row.get("followed_rules") == 0]
    returns = [row["return_since_pct"] for row in rows if row.get("return_since_pct") is not None]
    violation_returns = [row["return_since_pct"] for row in violations if row.get("return_since_pct") is not None]
    by_emotion: dict[str, dict[str, Any]] = {}
    for row in rows:
        bucket = by_emotion.setdefault(row["emotion"], {"count": 0, "returns": []})
        bucket["count"] += 1
        if row.get("return_since_pct") is not None:
            bucket["returns"].append(row["return_since_pct"])
    return {
        "count": len(rows),
        "violation_count": len(violations),
        "average_return_pct": round(sum(returns) / len(returns), 2) if returns else None,
        "violation_average_return_pct": round(sum(violation_returns) / len(violation_returns), 2) if violation_returns else None,
        "by_emotion": {key: {"count": value["count"], "average_return_pct": round(sum(value["returns"]) / len(value["returns"]), 2) if value["returns"] else None} for key, value in by_emotion.items()},
        "recent": rows[:50],
    }


def update_decision(decision_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    followed = payload.get("followed_rules")
    if followed not in (True, False, 1, 0):
        raise ValueError("followed_rules 必须是布尔值")
    with connect() as db:
        cursor = db.execute("UPDATE decisions SET followed_rules=?,notes=? WHERE id=?", (int(bool(followed)), str(payload.get("notes", "")), decision_id))
        if cursor.rowcount != 1:
            raise ValueError("决策记录不存在")
    return {"id": decision_id, "updated": True}


def nav_validity(account: dict[str, Any]) -> tuple[bool, str]:
    brokers = account.get("broker_accounts") or []
    if not brokers:
        return False, "旧快照缺少券商同步元信息"
    if account.get("base_currency") is None or decimal(account.get("net_assets")) is None:
        return False, "净资产或币种缺失"
    for broker in brokers:
        if broker.get("status") != "ok" or not broker.get("data_as_of"):
            return False, "账户使用缓存、回退或不可用"
        if decimal(broker.get("net_assets")) is None:
            return False, "券商净资产缺失"
    if abs(sum(float(row["net_assets"]) for row in brokers) - account["net_assets"]) > 0.02:
        return False, "合并净资产与账户明细不一致"
    return True, "全部账户成功查询"


def _compact_nav_account(normalized: dict[str, Any]) -> dict[str, Any]:
    """Keep NAV scope, balances, and source timestamps without repeating full orders/executions/positions."""
    broker_keys = ("broker", "account_key", "status", "currency", "original_currency",
                   "net_assets", "cash", "market_value", "maintenance_margin", "margin_buffer_pct", "data_as_of")
    compact = {
        "base_currency": normalized.get("base_currency"),
        "net_assets": normalized.get("net_assets"),
        "cash": normalized.get("cash"),
        "market_value": normalized.get("market_value"),
        "data_as_of": normalized.get("data_as_of"),
        "broker_accounts": [
            {key: broker[key] for key in broker_keys if key in broker}
            for broker in normalized.get("broker_accounts") or []
        ],
    }
    return compact


def record_nav(snapshot: dict[str, Any]) -> dict[str, Any]:
    normalized = snapshot.get("normalized", {}).get("account", {})
    valid, reason = nav_validity(normalized)
    if not valid:
        return {"recorded": False, "reason": reason}
    compact = _compact_nav_account(normalized)
    with connect() as db:
        db.execute(
            "INSERT OR REPLACE INTO nav_snapshots(generated_at,net_assets,cash,currency,payload_json) VALUES(?,?,?,?,?)",
            (snapshot["generated_at"], compact.get("net_assets"), compact.get("cash"),
             compact.get("base_currency"), json.dumps(compact, ensure_ascii=False, separators=(",", ":"))),
        )
    return {"recorded": True, "reason": reason}


def nav_scope(account: dict[str, Any]) -> tuple:
    return (account.get("base_currency"), tuple(sorted(
        (b["broker"], b.get("account_key") or "legacy_unknown", b.get("currency") or account.get("base_currency") or "unknown")
        for b in account.get("broker_accounts", []))))


def nav_history(limit_days: int = 365, current_account: dict[str, Any] | None = None) -> dict[str, Any]:
    """Filter invalid observations before daily selection; never splice broker scopes."""
    window_end = now_utc().date()
    window_start = window_end - timedelta(days=limit_days)
    with connect() as db:
        rows = [dict(row) for row in db.execute(
            "SELECT generated_at,net_assets,cash,payload_json FROM nav_snapshots WHERE substr(generated_at,1,10) >= ? AND substr(generated_at,1,10) <= ? ORDER BY generated_at",
            (window_start.isoformat(), window_end.isoformat()))]
        # Current account identity selects the curve; historical scopes stay separate.
    by_scope: dict[tuple, dict[str, dict]] = {}
    scope_latest: dict[tuple, str] = {}
    references: dict[str, dict] = {}
    excluded: dict[str, int] = {}
    for row in rows:
        try:
            account = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            excluded["历史快照不可解析"] = excluded.get("历史快照不可解析", 0) + 1
            continue
        day = row["generated_at"][:10]
        brokers = account.get("broker_accounts") or []
        lb = next((b for b in brokers if b.get("broker") == "长桥"), None)
        if lb and lb.get("status") == "ok" and decimal(lb.get("net_assets")) is not None:
            references[day] = {"day": day, "net_assets": lb["net_assets"]}
        elif not brokers and decimal(row.get("net_assets")) is not None:
            references[day] = {"day": day, "net_assets": row["net_assets"], "legacy_unverified": True}
        valid, reason = nav_validity(account)
        if not valid:
            excluded[reason] = excluded.get(reason, 0) + 1
            continue
        # broker count prevents joining historical one-account and multi-account
        # totals; account keys are available in new schema, old scope is retained.
        scope = nav_scope(account)
        by_scope.setdefault(scope, {})[day] = {"day": day, "net_assets": account["net_assets"]}
        scope_latest[scope] = max(scope_latest.get(scope, ""), row["generated_at"])
    scope = nav_scope(current_account) if current_account is not None else max(by_scope, key=lambda key: scope_latest[key], default=())
    points = sorted(by_scope.get(scope, {}).values(), key=lambda row: row["day"])
    scope_names = sorted({b[0] for b in scope[1]}) if scope else []
    # A reference is only meaningful for a combined curve, never spliced into it.
    reference = sorted(references.values(), key=lambda row: row["day"]) if len(scope_names) > 1 else []
    historical_scopes = [{"account_scope": key, "series_scope": " + ".join(sorted({b[0] for b in key[1]})),
                          "points": sorted(days.values(), key=lambda row: row["day"])}
                         for key, days in by_scope.items() if key != scope]
    values = [row["net_assets"] for row in points]
    peak = max(values) if values else None
    drawdown = round((values[-1] / peak - 1) * 100, 2) if peak is not None and peak > 0 and len(values) > 1 else None
    change = round((values[-1] / values[0] - 1) * 100, 2) if len(values) > 1 and values[0] > 0 else None
    return {"window_days": limit_days, "window_start": window_start.isoformat(), "window_end": window_end.isoformat(),
            "points": points, "reference_points": reference, "series_scope": " + ".join(scope_names) or "当前账户",
            "account_scope": scope, "historical_scopes": historical_scopes,
            "peak": peak, "current_drawdown_pct": drawdown, "asset_change_pct": change,
            "days": len(points), "reference_days": len(reference),
            "observed_start": points[0]["day"] if points else None, "observed_end": points[-1]["day"] if points else None,
            "excluded_count": sum(excluded.values()), "excluded_reasons": excluded,
            "performance_available": False, "performance_reason": "缺少完整出入金与划转记录；资产变化不是投资收益",
            "reference_note": "长桥历史仅作独立参考，不与合并账户拼接；旧数据同步状态无法复核"}


def record_iv(day: str, iv_by_symbol: dict[str, float]) -> None:
    if not iv_by_symbol:
        return
    with connect() as db:
        db.executemany(
            "INSERT OR REPLACE INTO iv_history(day,symbol,iv) VALUES(?,?,?)",
            [(day, symbol, float(iv)) for symbol, iv in iv_by_symbol.items() if iv is not None],
        )


def iv_series_map(limit_days: int = 252) -> dict[str, list[float]]:
    with connect() as db:
        rows = db.execute("SELECT day, symbol, iv FROM iv_history ORDER BY day ASC")
        result: dict[str, list[float]] = {}
        for row in rows:
            result.setdefault(row["symbol"], []).append(row["iv"])
    return {symbol: series[-limit_days:] for symbol, series in result.items()}


def record_signals(day: str, rows: list[dict[str, Any]]) -> int:
    """Keep the first sighting per (day, kind, symbol, contract); later refreshes are ignored."""
    inserted = 0
    with connect() as db:
        for row in rows:
            cursor = db.execute(
                """INSERT OR IGNORE INTO signal_history(day,kind,symbol,contract,signal,score,option_right,price,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (day, row["kind"], row["symbol"], row.get("contract") or "", row["signal"],
                 row.get("score"), row.get("option_right"), row.get("price"), now_utc().isoformat()),
            )
            inserted += cursor.rowcount
    return inserted


def pending_signal_rows(before_day: str) -> list[dict[str, Any]]:
    with connect() as db:
        return [dict(row) for row in db.execute(
            "SELECT * FROM signal_history WHERE day < ? AND (fwd1_pct IS NULL OR fwd5_pct IS NULL OR fwd20_pct IS NULL) ORDER BY day ASC LIMIT 200",
            (before_day,))]


def update_signal_returns(row_id: int, fwd1: float | None, fwd5: float | None, fwd20: float | None) -> None:
    with connect() as db:
        db.execute(
            "UPDATE signal_history SET fwd1_pct=COALESCE(?,fwd1_pct), fwd5_pct=COALESCE(?,fwd5_pct), fwd20_pct=COALESCE(?,fwd20_pct) WHERE id=?",
            (fwd1, fwd5, fwd20, row_id))


def signal_performance() -> dict[str, Any]:
    """Aggregate forward returns; put-direction moves are sign-adjusted to 'favorable %'."""
    with connect() as db:
        rows = [dict(row) for row in db.execute("SELECT * FROM signal_history")]
    result: dict[str, Any] = {}
    for kind in ("stock", "tenbagger"):
        subset = [row for row in rows if row["kind"] == kind]
        buckets: dict[str, Any] = {}
        for signal in sorted({row["signal"] for row in subset}):
            group = [row for row in subset if row["signal"] == signal]

            def favorable(row: dict[str, Any], field: str) -> float | None:
                value = row.get(field)
                if value is None:
                    return None
                return -value if row.get("option_right") == "P" else value

            fwd5 = [favorable(row, "fwd5_pct") for row in group]
            fwd5 = [value for value in fwd5 if value is not None]
            buckets[signal] = {
                "count": len(group),
                "fwd5_samples": len(fwd5),
                "avg_fwd5_pct": round(sum(fwd5) / len(fwd5), 2) if fwd5 else None,
                "win5_rate_pct": round(sum(value > 0 for value in fwd5) / len(fwd5) * 100, 1) if fwd5 else None,
            }
        result[kind] = {"total": len(subset), "by_signal": buckets}
    return result


def start_run(started_at: str) -> int:
    with connect() as db:
        cursor = db.execute("INSERT INTO refresh_runs(started_at,status,job_id,kind) VALUES(?,?,?,?)", (started_at, "running", os.environ.get("WORKBENCH_JOB_ID"), os.environ.get("WORKBENCH_JOB_KIND", "full")))
        return int(cursor.lastrowid)


def finish_run(run_id: int, status: str, errors: list[dict[str, str]]) -> None:
    with connect() as db:
        db.execute("UPDATE refresh_runs SET finished_at=?,status=?,error_count=?,details_json=? WHERE id=? AND status=\'running\'", (now_utc().isoformat(), status, len(errors), json.dumps(errors, ensure_ascii=False), run_id))


PROTECTED_CACHE_FILES = {
    "option-permission.json",
    "kline-quota.json",
    "signal-kline-budget.json",
    "futu-account.json",
}


def prune_snapshots(retention_days: int) -> int:
    cutoff = now_utc() - timedelta(days=retention_days)
    folder = DATA_DIR / "snapshots"
    removed = 0
    if not folder.exists():
        return 0
    for pattern in ("*.json", "*.json.gz"):
        for path in folder.glob(pattern):
            try:
                if path.stat().st_mtime < cutoff.timestamp():
                    path.unlink()
                    removed += 1
            except OSError:
                continue
    return removed


def prune_cache(max_age_days: int = 14) -> int:
    """Remove expired ephemeral cache files while preserving persistent state & rate fallbacks."""
    cutoff = (now_utc() - timedelta(days=max(1, int(max_age_days)))).timestamp()
    folder = DATA_DIR / "cache"
    removed = 0
    if not folder.exists():
        return 0
    for path in folder.iterdir():
        if not path.is_file():
            continue
        name = path.name
        if name in PROTECTED_CACHE_FILES or name.startswith(("fred-", "treasury-")):
            continue
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def prune_jobs(max_age_days: int = 7, keep_recent: int = 80) -> int:
    """Prune old finished refresh job files while keeping recent and active jobs intact."""
    cutoff = (now_utc() - timedelta(days=max(1, int(max_age_days)))).timestamp()
    folder = DATA_DIR / "jobs"
    if not folder.exists():
        return 0
    groups: dict[str, list[Path]] = {}
    for path in folder.iterdir():
        if not path.is_file():
            continue
        for suffix in (".state.json", ".result.json", ".progress.json"):
            if path.name.endswith(suffix):
                job_id = path.name[:-len(suffix)]
                groups.setdefault(job_id, []).append(path)
                break
    ranked: list[tuple[float, str, list[Path]]] = []
    for job_id, files in groups.items():
        try:
            newest = max(f.stat().st_mtime for f in files)
        except OSError:
            continue
        ranked.append((newest, job_id, files))
    ranked.sort(key=lambda item: item[0], reverse=True)
    removed = 0
    for newest, job_id, files in ranked[max(0, int(keep_recent)):]:
        if newest >= cutoff:
            continue
        state_file = folder / f"{job_id}.state.json"
        if state_file.exists():
            try:
                state = json.loads(state_file.read_text(encoding="utf-8"))
                if state.get("status") in ("running", "queued"):
                    continue
            except (OSError, ValueError):
                pass
        for path in files:
            try:
                path.unlink()
                removed += 1
            except OSError:
                continue
    return removed


def backup_database(destination: Path, source_path: Path | None = None) -> Path:
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    source_path = Path(source_path or DB_PATH).resolve()
    deadline = time.monotonic() + 120

    def progress(*_):
        if time.monotonic() > deadline:
            raise TimeoutError("数据库备份或恢复校验超过 120 秒")

    def inspect(path: Path) -> dict[str, int]:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("备份数据库完整性校验失败")
            if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise ValueError("备份数据库外键校验失败")
            tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
            if not {"decisions", "nav_snapshots", "refresh_runs"}.issubset(tables):
                raise ValueError("备份数据库缺少工作台核心表")
            return {name: db.execute('SELECT COUNT(*) FROM "' + name.replace('"', '""') + '"').fetchone()[0] for name in tables}

    fd, name = tempfile.mkstemp(prefix=f"workbench-{now_utc().strftime('%Y%m%dT%H%M%SZ')}-", suffix=".sqlite3.partial", dir=destination)
    os.close(fd)
    pending = Path(name)
    target = pending.with_suffix("")
    try:
        # Read the live WAL through SQLite; never copy an open database file directly.
        with closing(sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True, timeout=1)) as source, closing(sqlite3.connect(pending)) as dest:
            source.backup(dest, pages=256, progress=progress, sleep=0.05)
            dest.execute("PRAGMA journal_mode=DELETE")
        expected = inspect(pending)
        digest = hashlib.sha256(pending.read_bytes()).hexdigest()
        with tempfile.TemporaryDirectory(prefix="restore-check-", dir=destination) as folder:
            restored = Path(folder) / "restored.sqlite3"
            shutil.copyfile(pending, restored)
            restored.chmod(0o600)
            if hashlib.sha256(restored.read_bytes()).hexdigest() != digest or inspect(restored) != expected:
                raise ValueError("隔离恢复后的数据库与备份不一致")
        progress()
        with pending.open("rb") as handle:
            os.fsync(handle.fileno())
        os.replace(pending, target)
        write_json_atomic(target.with_suffix(".json"), {"verified_at": now_utc().isoformat(), "integrity_check": "ok",
                          "restore_check": "ok", "table_rows": expected, "sha256": digest, "size_bytes": target.stat().st_size})
        with target.with_suffix(".json").open("rb") as handle:
            os.fsync(handle.fileno())
        directory_fd = os.open(destination, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return target
    finally:
        # Only remove this attempt's unpublished scratch file and SQLite sidecars, never previous backups.
        pending.unlink(missing_ok=True)
        Path(str(pending) + "-shm").unlink(missing_ok=True)
        Path(str(pending) + "-wal").unlink(missing_ok=True)


def finish_job_runs(job_id: str, status: str, error: str | None = None) -> None:
    with connect() as db:
        db.execute("UPDATE refresh_runs SET status=?,finished_at=?,error_count=?,details_json=? WHERE job_id=? AND status='running'",
                   (status, now_utc().isoformat(), int(bool(error)), json.dumps({"error": error}, ensure_ascii=False), job_id))


def recover_running_runs() -> None:
    # Called once at service startup; retain evidence rather than deleting rows.
    with connect() as db:
        db.execute("UPDATE refresh_runs SET status='interrupted',finished_at=?,details_json=? WHERE status='running'",
                   (now_utc().isoformat(), json.dumps({"reason": "服务重启前任务未收尾"}, ensure_ascii=False)))
