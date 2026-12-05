"""Local report index and user-owned, reviewable investment theses. No broker writes."""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone
from pathlib import Path

from core import ROOT, now_utc
from storage import connect
from symbols import canonical_symbol

REPORTS = ROOT / "reports"
SCHEMA = """CREATE TABLE IF NOT EXISTS research_cards (
 symbol TEXT PRIMARY KEY, report_name TEXT NOT NULL DEFAULT '',
 thesis TEXT NOT NULL DEFAULT '', falsification TEXT NOT NULL DEFAULT '',
 metrics TEXT NOT NULL DEFAULT '', action TEXT NOT NULL DEFAULT 'WAIT',
 next_review TEXT NOT NULL DEFAULT '', filing_verified_at TEXT NOT NULL DEFAULT '',
 filing_source TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL
);"""


def report_status(content):
    unfinished = bool(re.search(r"(?:估值判断|行动判断|我的判断|证伪条件|最强多头论据|最强空头论据|可验证指标|我会买吗)[：:]\s*待|待\s*Codex|\[请", content))
    return {"stage_code": "draft" if unfinished else "review_required",
            "stage": "待补充底稿" if unfinished else "已有正文·完成度待确认",
            "completion_verified": False}


def valuation_review(path):
    try:
        evidence = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
        model = evidence.get("model", {})
    except (OSError, ValueError, AttributeError):
        model = {}
    if isinstance(model, dict) and model.get("valuation_version") == 2:
        return "估值适用性已检查；是否建模及假设见正文"
    return "历史估值待复核：可能含统一倍数或不适用 DCF，不据此采用目标价；原文保留"


def report_preview(path):
    content = path.read_text(encoding="utf-8")
    return "> " + report_status(content)["stage"] + "；" + valuation_review(path) + "。\n\n" + content


def report_index(query=""):
    rows = []
    for path in REPORTS.glob("*.md"):
        match = re.match(r"(.+)-(US|HK|SH|SZ)-(\d{8})-(\d{4}(?:\d{2})?)$", path.stem)
        if not match:
            continue
        symbol = canonical_symbol(match[1] + "." + match[2])
        try:
            content = path.read_text(encoding="utf-8")
            # Both the legacy HHMM and current HHMMSS filenames use UTC.
            time_format = "%Y%m%d%H%M" if len(match[4]) == 4 else "%Y%m%d%H%M%S"
            generated = datetime.strptime(match[3]+match[4], time_format).replace(tzinfo=timezone.utc)
            modified = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
        except (OSError, UnicodeError, ValueError):
            # One incomplete or malformed report must not break the whole library.
            continue
        title = next((line.lstrip("# ") for line in content.splitlines() if line.startswith("# ")), path.stem)
        if query and query.lower() not in (symbol + title + content[:1000]).lower() and canonical_symbol(query) != symbol:
            continue
        # The report creation time is not the date of the latest filing.
        rows.append({"name": path.name, "symbol": symbol, "title": title,
                     "generated_at": generated.isoformat(),
                     "generated_date": generated.date().isoformat(),
                     "modified_at": modified,
                     "age_days": (now_utc().date()-generated.date()).days,
                     **report_status(content), "valuation_review": valuation_review(path),
                     "filing_freshness": "未自动核验最新财报"})
    return sorted(rows, key=lambda r: (r["generated_at"], r["name"]), reverse=True)


def validate_report(name, symbol):
    if not name:
        return
    row = next((r for r in report_index() if r["name"] == name), None)
    if not row or row["symbol"] != canonical_symbol(symbol):
        raise ValueError("关联研报不存在或不属于当前标的")


def cards():
    with connect() as db:
        db.executescript(SCHEMA)
        rows = [dict(r) for r in db.execute("SELECT * FROM research_cards ORDER BY updated_at DESC")]
    today = date.today().isoformat()
    merged = {}
    compared_fields = ("report_name", "thesis", "falsification", "metrics", "action", "next_review", "filing_verified_at", "filing_source")
    for row in rows:
        original = row["symbol"]
        row["symbol"] = canonical_symbol(original)
        if row["symbol"] in merged:
            current = merged[row["symbol"]]
            current["legacy_alias_symbols"].append(original)
            current["legacy_alias_conflict"] |= any(current[field] != row[field] for field in compared_fields)
            continue
        row["review_due"] = bool(row["next_review"] and row["next_review"] <= today)
        row["legacy_alias_symbols"] = [original]
        row["legacy_alias_conflict"] = False
        merged[row["symbol"]] = row
    # Original rows remain untouched, so old alias versions are recoverable.
    return list(merged.values())


def save_card(payload):
    symbol = canonical_symbol(payload.get("symbol"))
    if not re.fullmatch(r"[A-Z0-9._-]{1,24}\.(US|HK|SH|SZ)", symbol):
        raise ValueError("请填写带市场后缀的标的")
    fields = ("report_name", "thesis", "falsification", "metrics", "action", "next_review", "filing_verified_at", "filing_source")
    values = {key: str(payload.get(key) or "").strip() for key in fields}
    if any(len(v) > 6000 for v in values.values()):
        raise ValueError("单字段不能超过 6000 字")
    if values["action"] not in ("WAIT", "RESEARCH", "REVIEW", "INVALIDATED"):
        raise ValueError("未知研究状态")
    for key in ("next_review", "filing_verified_at"):
        if values[key]:
            date.fromisoformat(values[key])
    if values["filing_verified_at"] and not values["filing_source"].startswith("https://"):
        raise ValueError("填写财报核验日期时，请同时提供 HTTPS 原始财报来源")
    if values["filing_verified_at"] > date.today().isoformat():
        raise ValueError("财报核验日期不能是未来")
    validate_report(values["report_name"], symbol)
    if not values["thesis"] or not values["falsification"] or not values["metrics"]:
        raise ValueError("请补全投资理由、证伪条件、监控指标（含阈值与频率）")
    with connect() as db:
        db.executescript(SCHEMA)
        db.execute("INSERT OR REPLACE INTO research_cards VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (symbol, *(values[key] for key in fields), now_utc().isoformat()))
    return next(row for row in cards() if row["symbol"] == symbol)


def library(query=""):
    reports = report_index(query)
    return {"reports": reports, "count": len(reports), "cards": cards(),
            "note": "正文存在不代表最新财报已核验；核验日期与来源由人确认。"}
