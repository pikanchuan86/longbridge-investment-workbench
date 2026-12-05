from __future__ import annotations

import os
import sys
from pathlib import Path

from core import now_utc, write_json_atomic
from storage import finish_run, start_run


if __name__ == "__main__":
    kind, job_id, destination = sys.argv[1:4]
    os.environ["WORKBENCH_JOB_ID"] = job_id
    os.environ["WORKBENCH_JOB_KIND"] = kind
    if len(sys.argv) > 4 and sys.argv[4] == "1":
        os.environ["WORKBENCH_VERIFY_OPTIONS"] = "1"
    run_id = None
    try:
        if kind == "quick":
            from quick_refresh import quick_refresh
            run_id = start_run(now_utc().isoformat())
            result = quick_refresh()
            finish_run(run_id, "degraded" if result.get("errors") else "ok", result.get("errors", []))
        else:
            from refresh import refresh
            data = refresh()
            result = {"generated_at": data["generated_at"], "account_refreshed_at": data.get("account_refreshed_at"),
                      "quality": data["quality"]["status"], "errors": data.get("errors", []), "sync_summary": data.get("sync_summary", {})}
        write_json_atomic(Path(destination), result)
    except Exception as exc:
        if run_id:
            finish_run(run_id, "error", [{"module": kind, "error": str(exc)}])
        write_json_atomic(Path(destination), {"error": str(exc)})
        raise SystemExit(1)
