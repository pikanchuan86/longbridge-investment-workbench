from __future__ import annotations

from datetime import datetime, timedelta, timezone
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import threading

from core import DATA_DIR, iso_datetime, now_utc, read_json_safe, write_json_atomic
from storage import backup_database


LOGGER = logging.getLogger("workbench.backups")
AUTO_BACKUP_RE = re.compile(r"^workbench-(\d{8}T\d{6}Z)-[A-Za-z0-9_-]+\.sqlite3$")


def _backup_timestamp(path: Path) -> datetime | None:
    if not (match := AUTO_BACKUP_RE.match(path.name)):
        return None
    try:
        return datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).astimezone()
    except ValueError:
        return None


def rotate_backups(destination: Path, *, keep_daily: int = 14, keep_weekly: int = 26, protect_names: set[str] | None = None) -> dict[str, int]:
    """Retain recent daily + older weekly automated backups; never remove manual/pre-* restore points."""
    destination = Path(destination)
    if not destination.exists():
        return {"kept": 0, "removed": 0, "sidecars_cleaned": 0}
    protected = set(protect_names or ())
    sidecars_cleaned = 0
    for suffix in (".sqlite3.partial-shm", ".sqlite3.partial-wal"):
        for sidecar in destination.glob(f"*{suffix}"):
            if not Path(str(sidecar)[:-4]).exists():
                try:
                    sidecar.unlink()
                    sidecars_cleaned += 1
                except OSError:
                    pass
    candidates: list[tuple[datetime, str, Path]] = []
    for path in destination.glob("workbench-*.sqlite3"):
        manifest = path.with_suffix(".json")
        if path.name in protected or path.name.startswith("pre-") or not manifest.is_file():
            continue
        stamp = _backup_timestamp(path)
        if stamp is None:
            continue
        if verified := iso_datetime(read_json_safe(manifest).get("verified_at")):
            stamp = verified.astimezone()
        candidates.append((stamp, stamp.date().isoformat(), path))
    if not candidates:
        return {"kept": 0, "removed": 0, "sidecars_cleaned": sidecars_cleaned}
    candidates.sort(key=lambda item: item[0], reverse=True)
    keep, kept_days, kept_weeks = set(), set(), set()
    for stamp, local_day, path in candidates:
        if len(kept_days) < max(1, int(keep_daily)):
            if local_day not in kept_days:
                kept_days.add(local_day)
                keep.add(path)
            continue
        week_key = stamp.isocalendar()[:2]
        if week_key not in kept_weeks and len(kept_weeks) < max(0, int(keep_weekly)):
            kept_weeks.add(week_key)
            keep.add(path)
    removed = 0
    for _, _, path in candidates:
        if path in keep or path.name in protected:
            continue
        for target in (path, path.with_suffix(".json")):
            try:
                target.unlink(missing_ok=True)
            except OSError:
                continue
        removed += 1
    return {"kept": len(keep), "removed": removed, "sidecars_cleaned": sidecars_cleaned}


class DailyBackups:
    """One verified local backup per local calendar day, shared with manual backups."""

    def __init__(self, data_dir: Path = DATA_DIR, *, keep_daily: int = 14, keep_weekly: int = 26):
        self.data_dir = Path(data_dir)
        self.destination = self.data_dir / "backups"
        self.state_path = self.data_dir / "backup-state.json"
        self.keep_daily = keep_daily
        self.keep_weekly = keep_weekly
        self.unsaved_state = None

    def _load(self) -> dict:
        return dict(self.unsaved_state) if self.unsaved_state is not None else read_json_safe(self.state_path)

    def _save(self, state: dict) -> None:
        self.unsaved_state = dict(state)
        write_json_atomic(self.state_path, state)
        self.unsaved_state = None

    def _in_retry_backoff(self, state: dict) -> bool:
        next_at = iso_datetime(state.get("next_attempt_at"))
        return state.get("status") == "error" and next_at is not None and now_utc() < next_at

    def status(self) -> dict:
        state = self._load()
        success = state.get("last_success") if isinstance(state.get("last_success"), dict) else {}
        target = self.destination / Path(success.get("file") or "missing").name
        try:
            exists = bool(success) and target.is_file() and target.stat().st_size == success.get("size_bytes")
        except OSError:
            exists = False
        today = now_utc().astimezone().date().isoformat()
        status = state.get("status", "missing")
        if status == "ok" and (not exists or success.get("local_day") != today):
            status = "stale"
        elif status == "running":
            attempted = iso_datetime(state.get("last_attempt_at"))
            if attempted is None or (now_utc() - attempted).total_seconds() > 180:
                status = "interrupted"
        detail = {
            "ok": "今日备份已通过隔离恢复校验", "running": "正在备份并校验恢复",
            "error": "最近备份失败，将自动重试", "missing": "尚无自动校验成功的备份",
            "stale": "今日备份待补做，或上次备份文件已不可用", "interrupted": "上次备份未完成，等待重试",
        }
        return {
            **state, "status": status, "detail": detail.get(status, "备份状态待核查"),
            "last_success": success, "backup_exists": exists,
            "retention_policy": f"自动备份保留近 {self.keep_daily} 天每日 + 历史近 {self.keep_weekly} 周每周 1 份；手工与改前恢复点永久保留",
            "schedule": "每日一次；服务启动及每分钟检查，失败后 15 分钟重试",
        }

    def run_if_due(self, force: bool = False) -> dict:
        if not force and self._in_retry_backoff(self._load()):
            return self.status()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(self.data_dir / "backup.lock", os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(lock_fd, "r+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {**self.status(), "status": "running", "detail": "已有备份正在运行"}
            state, current = self._load(), self.status()
            if not force and (current["status"] == "ok" or self._in_retry_backoff(state)):
                return current
            state.update(status="running", last_attempt_at=now_utc().isoformat(), error=None, next_attempt_at=None)
            try:
                self._save(state)
                target = backup_database(self.destination, self.data_dir / "workbench.sqlite3")
                manifest = json.loads(target.with_suffix(".json").read_text(encoding="utf-8"))
                state.update(status="ok", last_success={"file": target.name, "local_day": now_utc().astimezone().date().isoformat(), **manifest})
                self._save(state)
                try:
                    state["retention"] = rotate_backups(self.destination, keep_daily=self.keep_daily, keep_weekly=self.keep_weekly, protect_names={target.name})
                    self._save(state)
                except OSError:
                    LOGGER.exception("Backup rotation failed")
                LOGGER.info("Verified local backup: %s", target.name)
            except Exception as exc:
                state.update(status="error", error=str(exc), next_attempt_at=(now_utc() + timedelta(minutes=15)).isoformat())
                try:
                    self._save(state)
                except OSError:
                    LOGGER.exception("Cannot persist backup failure state")
                LOGGER.error("Local backup failed: %s", exc)
            return self.status()

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.run_if_due()
            except Exception as exc:
                state = self._load()
                state.update(status="error", error=str(exc), last_attempt_at=now_utc().isoformat(),
                             next_attempt_at=(now_utc() + timedelta(minutes=15)).isoformat())
                self.unsaved_state = state
                LOGGER.exception("Backup scheduler failed")
            stop.wait(60)
