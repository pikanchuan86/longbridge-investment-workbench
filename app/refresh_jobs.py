from __future__ import annotations

import json
import fcntl
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import timedelta
from pathlib import Path

from core import DATA_DIR, now_utc, write_json_atomic
from storage import finish_job_runs, recover_running_runs


class RefreshJobs:
    """One serialized, killable queue for both browser and scheduled refreshes."""

    def __init__(self, directory=None, deadlines=None, command_factory=None):
        self.directory = Path(directory or DATA_DIR / "jobs")
        self.deadlines = deadlines or {"quick": 25, "full": 180}
        self.command_factory = command_factory
        self.lock = threading.RLock()
        self.jobs = {}
        self.active = None
        self.pending_full = None
        self.latest = {"quick": None, "full": None}
        self.processes = {}
        self.stopping = False

    def recover(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        for path in self.directory.glob("*.state.json"):
            try:
                state = json.loads(path.read_text())
                if state.get("status") in ("running", "queued"):
                    pid = state.get("worker_pid")
                    if pid:
                        command = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True, timeout=2).stdout
                        if state["job_id"] in command and "refresh_worker.py" in command:
                            try:
                                if os.getpgid(pid) == pid:
                                    os.killpg(pid, signal.SIGTERM)
                                    time.sleep(0.1)
                                    os.killpg(pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                    state.update(status="interrupted", finished_at=now_utc().isoformat(), error="服务重启，未完成任务已结束；保留最后成功快照")
                    write_json_atomic(path, state)
                if state.get("job_id") and state.get("kind") in self.latest:
                    self.jobs[state["job_id"]] = state
                    previous = self.jobs.get(self.latest[state["kind"]], {})
                    if state.get("requested_at", "") >= previous.get("requested_at", ""):
                        self.latest[state["kind"]] = state["job_id"]
            except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
                continue
        recent = sorted(self.jobs, key=lambda key: self.jobs[key].get("requested_at", ""))[-60:]
        self.jobs = {key: value for key, value in self.jobs.items() if key in recent or key in self.latest.values()}
        # A separate read-only CLI refresh may still own the file lock.
        with (DATA_DIR / "refresh.lock").open("a") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            recover_running_runs()

    def _save(self, state):
        try:
            write_json_atomic(self.directory / f"{state['job_id']}.state.json", state)
        except OSError as exc:
            state["persistence_error"] = "任务状态持久化失败"
            logging.getLogger("workbench").warning("job state persistence failed: %s", exc)

    def start(self, kind="full", verify_options=False):
        if kind not in self.deadlines:
            raise ValueError("未知刷新类型")
        with self.lock:
            if self.stopping:
                raise RuntimeError("服务正在停止，请稍后重试")
            if self.active:
                active = self.jobs[self.active]
                if kind == "quick" or (active["kind"] == "full" and (not verify_options or active.get("verify_options"))):
                    return {**active, "started": False, "reused": True}
                if self.pending_full:
                    if verify_options:
                        self.jobs[self.pending_full]["verify_options"] = True
                        self._save(self.jobs[self.pending_full])
                    return {**self.jobs[self.pending_full], "started": False, "reused": True}
            job_id = uuid.uuid4().hex
            state = {"job_id": job_id, "kind": kind, "status": "queued", "requested_at": now_utc().isoformat(),
                     "started_at": None, "finished_at": None, "deadline_at": None, "error": None, "verify_options": verify_options}
            self.jobs[job_id] = state
            self.latest[kind] = job_id
            if self.active:
                self.pending_full = job_id
                self._save(state)
            else:
                self._launch(job_id)
            return {**state, "started": True, "reused": False}

    def _launch(self, job_id):
        state = self.jobs[job_id]
        now = now_utc()
        state.update(status="running", started_at=now.isoformat(), deadline_at=(now + timedelta(seconds=self.deadlines[state["kind"]])).isoformat())
        self.active = job_id
        self._save(state)
        threading.Thread(target=self._run, args=(job_id,), daemon=True, name="refresh-" + state["kind"]).start()

    def _run(self, job_id):
        state = self.jobs[job_id]
        result_path = self.directory / f"{job_id}.result.json"
        command = (self.command_factory(state, result_path) if self.command_factory else
                   [sys.executable, str(Path(__file__).with_name("refresh_worker.py")), state["kind"], job_id, str(result_path), "1" if state.get("verify_options") else "0"])
        process = None
        final = {}
        try:
            with self.lock:
                if self.stopping:
                    raise RuntimeError("服务正在停止")
                process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                self.processes[job_id] = process
                state["worker_pid"] = process.pid
                self._save(state)
            try:
                process.wait(timeout=self.deadlines[state["kind"]])
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=2)
                # Also stop grandchildren if the main worker exited first.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                raise TimeoutError("刷新超过总时限，已终止；仍显示最后成功快照")
            result = json.loads(result_path.read_text())
            if process.returncode or result.get("error"):
                raise RuntimeError(result.get("error") or "刷新进程异常退出")
            final = {"status": "degraded" if result.get("errors") else "complete", **result}
        except Exception as exc:
            final = {"status": "timeout" if isinstance(exc, TimeoutError) else "error", "error": str(exc)}
        finally:
            with self.lock:
                state.update(final, finished_at=now_utc().isoformat())
                self._save(state)
                if not self.command_factory:
                    try:
                        finish_job_runs(job_id, state["status"], state.get("error"))
                    except Exception as exc:
                        state["persistence_error"] = "刷新日志收尾失败"
                        logging.getLogger("workbench").warning("job DB finalization failed: %s", exc)
                self.processes.pop(job_id, None)
                self.active = None
                if self.pending_full and not self.stopping:
                    next_job, self.pending_full = self.pending_full, None
                    self._launch(next_job)
                # Bounded in-memory history; durable records remain inspectable.
                for key in list(self.jobs)[:-60]:
                    if key != self.active and key not in self.latest.values():
                        self.jobs.pop(key, None)

    def snapshot(self, job_id=None, kind=None):
        with self.lock:
            if job_id:
                key = job_id
            elif kind:
                key = self.latest.get(kind)
            else:
                key = self.active or max(self.jobs, key=lambda key: self.jobs[key].get("requested_at", ""), default=None)
            if key in self.jobs:
                return self._with_progress(self.jobs[key])
            if job_id and len(job_id) == 32 and all(c in "0123456789abcdef" for c in job_id):
                try:
                    return self._with_progress(json.loads((self.directory / f"{job_id}.state.json").read_text()))
                except (OSError, ValueError):
                    pass
            return {"status": "not_found" if job_id else "idle", "job_id": job_id, "kind": kind}

    def _with_progress(self, state):
        result = dict(state)
        job_id = result.get("job_id", "")
        if len(job_id) != 32 or any(c not in "0123456789abcdef" for c in job_id):
            return result
        try:
            progress = json.loads((self.directory / f"{job_id}.progress.json").read_text())
            if isinstance(progress, dict):
                result["progress"] = progress
        except (OSError, ValueError):
            pass
        return result

    def shutdown(self):
        with self.lock:
            self.stopping = True
            processes = list(self.processes.values())
            if self.pending_full:
                pending = self.jobs[self.pending_full]
                pending.update(status="interrupted", finished_at=now_utc().isoformat(), error="服务停止，排队任务未执行")
                self._save(pending)
                self.pending_full = None
        for process in processes:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=2)
            except ProcessLookupError:
                pass
