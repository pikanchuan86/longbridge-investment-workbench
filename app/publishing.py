"""Serialized snapshot publication; slow modules never hide an account update."""
from __future__ import annotations

import json
import os

from core import DATA_DIR, now_utc, write_json_atomic, write_text_atomic

UI_KEYS = (
    "schema_version", "generated_at", "account_refreshed_at", "normalized",
    "quality", "risk", "watchlist", "market_score", "market_backtest",
    "stock_opportunities", "options", "decisions", "signal_performance",
    "nav_history", "lineage", "errors", "alerts", "sync_summary", "nav_record",
    "account_attempted_at", "publication", "signal_ingest",
)


def publish_snapshot(payload, stage="complete", directory=None):
    directory = directory or DATA_DIR
    published = now_utc().isoformat()
    payload["publication"] = {"stage": stage, "published_at": published,
                              "job_id": os.environ.get("WORKBENCH_JOB_ID"),
                              "account_refreshed_at": payload.get("account_refreshed_at")}
    ui = {key: payload[key] for key in UI_KEYS if key in payload}
    write_json_atomic(directory / "latest.json", payload)
    write_json_atomic(directory / "ui-latest.json", ui)
    write_text_atomic(directory / "embedded.js", "window.WORKBENCH_DATA = " + json.dumps(ui, ensure_ascii=False) + ";\n")
    job_id = os.environ.get("WORKBENCH_JOB_ID")
    if job_id:
        write_json_atomic(directory / "jobs" / f"{job_id}.progress.json", payload["publication"])
    return ui


def empty_snapshot():
    return {"schema_version": 4, "generated_at": None, "raw": {"account": {}},
            "normalized": {"account": {}}, "risk": {}, "quality": {"checks": []},
            "watchlist": {"quotes": [], "valuation": []},
            "market_score": {"score": None, "label": "等待市场数据", "method": "", "components": []},
            "market_backtest": {"buckets": [], "warning": "尚未完成市场刷新"},
            "stock_opportunities": {"status": "unavailable", "candidates": []},
            "options": {"status": "unavailable", "limitations": ["尚未完成期权刷新"]},
            "decisions": {"count": 0, "violation_count": 0, "recent": []},
            "signal_performance": {}, "nav_history": {}, "lineage": [], "errors": []}
