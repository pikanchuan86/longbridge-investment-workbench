"""Validated, idempotent cash-flow ledger and explicitly estimated performance.

No broker calls. Rows use signed cash amounts: inflows positive, outflows negative.
Complete-flow coverage is an explicit user assertion, never inferred from a file.
"""
from __future__ import annotations

from contextlib import contextmanager
import csv
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import re
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from core import decimal, now_utc


FLOW_TYPES = {"deposit", "withdrawal", "internal_transfer", "dividend", "interest", "fee", "trade", "other"}
CSV_FIELD_ALIASES = {
    "source_id": ["source_id", "流水号", "业务流水号", "交易编号", "编号", "单号", "订单号", "id", "reference", "ref", "transaction_id", "tx_id", "order_id"],
    "account_key": ["account_key", "账户标识", "账户", "券商账户", "资金账号", "账号", "account", "account_id"],
    "occurred_at": ["occurred_at", "发生时间", "交易时间", "结算时间", "成交时间", "时间", "日期", "交易日期", "结算日期", "date", "time", "datetime", "timestamp", "settle_date", "trade_date"],
    "currency": ["currency", "币种", "货币", "结算币种", "ccy"],
    "amount": ["amount", "金额", "发生金额", "变动金额", "净额", "现金变动", "现金流", "变动", "net_amount", "amount_change", "cash_change", "cash"],
    "flow_type": ["flow_type", "流水类型", "业务类型", "类型", "摘要", "说明", "项目", "交易类型", "type", "category", "description", "action", "activity"],
    "transfer_id": ["transfer_id", "划转号", "划转编号", "内部划转号", "transfer"],
    "fx_rate_to_base": ["fx_rate_to_base", "汇率", "换算率", "折算汇率", "fx_rate", "exchange_rate", "rate"],
}
_FLOW_ALIAS_GROUPS = {
    "deposit": ("deposit", "cash in", "cash_in", "wire in", "transfer in", "入金", "存入", "存款", "转入", "银证转入", "资金存入", "入金到账"),
    "withdrawal": ("withdrawal", "withdraw", "cash out", "cash_out", "wire out", "transfer out", "出金", "取出", "提取", "转出", "银证转出", "资金提取", "出金划扣"),
    "internal_transfer": ("internal_transfer", "internal transfer", "账户互转", "内部划转", "跨账户划转"),
    "dividend": ("dividend", "cash dividend", "股息", "派息", "分红", "红利", "现金股息", "股息派发"),
    "interest": ("interest", "margin interest", "cash interest", "利息", "融资利息", "存款利息", "结息", "利息归本"),
    "fee": ("fee", "commission", "tax", "withholding tax", "dividend tax", "adr fee", "费用", "手续费", "佣金", "税费", "股息税", "预扣税", "平台费", "托管费", "融资费"),
    "trade": ("trade", "buy", "sell", "交易", "买入", "卖出", "成交", "证券买入", "证券卖出"),
    "other": ("other", "其他"),
}
FLOW_TYPE_ALIASES = {alias: canonical for canonical, aliases in _FLOW_ALIAS_GROUPS.items() for alias in aliases}
_FLOW_SUBSTRINGS = (
    ("银证转入", "deposit"), ("入金", "deposit"), ("存入", "deposit"),
    ("银证转出", "withdrawal"), ("出金", "withdrawal"), ("提取", "withdrawal"),
    ("内部划转", "internal_transfer"), ("账户互转", "internal_transfer"),
    ("股息税", "fee"), ("预扣税", "fee"), ("手续费", "fee"), ("佣金", "fee"), ("平台费", "fee"),
    ("股息", "dividend"), ("派息", "dividend"), ("分红", "dividend"),
    ("利息", "interest"), ("买入", "trade"), ("卖出", "trade"),
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS cash_flow_ledger (
  entry_key TEXT PRIMARY KEY, source_id TEXT NOT NULL, account_key TEXT NOT NULL,
  occurred_at TEXT NOT NULL, currency TEXT NOT NULL, amount REAL NOT NULL,
  base_currency TEXT NOT NULL, amount_base REAL NOT NULL, flow_type TEXT NOT NULL,
  transfer_id TEXT, canonical_json TEXT NOT NULL, imported_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cash_flow_time ON cash_flow_ledger(occurred_at);
CREATE TABLE IF NOT EXISTS cash_flow_coverage (
  coverage_key TEXT PRIMARY KEY, start_at TEXT NOT NULL, end_at TEXT NOT NULL,
  account_keys_json TEXT NOT NULL, base_currency TEXT NOT NULL, confirmed_at TEXT NOT NULL
);
"""


@contextmanager
def _db(connection=None):
    owned = connection is None
    if owned:
        from storage import connect
        connection = connect()
    connection.row_factory = sqlite3.Row
    try:
        for stmt in SCHEMA.split(";"):
            if stmt.strip():
                connection.execute(stmt)
        yield connection
    finally:
        if owned:
            connection.close()


def _stamp(value: Any, *, end_of_day: bool = False, allow_date: bool = False) -> str:
    text = str(value or "").strip()
    if allow_date and len(text) == 10:
        text += "T23:59:59.999999+00:00" if end_of_day else "T00:00:00+00:00"
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("时间必须为 ISO 8601 格式") from exc
    if parsed.tzinfo is None:
        raise ValueError("流水时间必须带时区，例如 2026-10-04T12:00:00+08:00")
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _detect_delimiter(text: str) -> str:
    sample = "\n".join(line for line in text.splitlines()[:10] if line.strip())
    if not sample:
        return ","
    try:
        if (delim := csv.Sniffer().sniff(sample, delimiters=",;\t").delimiter) in (",", ";", "\t"):
            return delim
    except csv.Error:
        pass
    first = sample.splitlines()[0]
    best = max((",", "\t", ";"), key=first.count)
    return best if first.count(best) > 0 else ","


def _clean_header(name: str) -> str:
    return re.sub(r"[\s_\-()（）]+", "", str(name or "").strip().lower())


def suggest_cash_flow_mapping(headers: list[str]) -> dict[str, str]:
    cleaned = [(h, _clean_header(h)) for h in headers if str(h or "").strip()]
    mapping: dict[str, str] = {}
    used: set[str] = set()
    for field, aliases in CSV_FIELD_ALIASES.items():
        targets = [_clean_header(a) for a in aliases]
        hit = (
            next((raw for t in targets for raw, norm in cleaned if raw not in used and norm == t), None)
            or next((raw for t in targets if len(t) >= 2 for raw, norm in cleaned if raw not in used and t in norm), None)
        )
        if hit:
            mapping[field] = hit
            used.add(hit)
    return mapping


def inspect_cash_flow_csv(csv_text: str) -> dict[str, Any]:
    text = str(csv_text or "").lstrip("\ufeff").strip()
    if not text:
        raise ValueError("CSV 内容为空")
    delimiter = _detect_delimiter(text)
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    headers = [h for h in (reader.fieldnames or []) if h is not None and str(h).strip()]
    if not headers:
        raise ValueError("未识别到有效的 CSV 表头")
    samples, row_count = [], 0
    for row in reader:
        if any(str(v or "").strip() for v in row.values()):
            row_count += 1
            if len(samples) < 5:
                samples.append({h: str(row.get(h) or "").strip() for h in headers})
    standard_keys = {"source_id", "account_key", "occurred_at", "currency", "amount", "flow_type"}
    return {
        "headers": headers, "delimiter": delimiter, "row_count": row_count, "sample_rows": samples,
        "suggested_mapping": suggest_cash_flow_mapping(headers),
        "preset": "standard" if standard_keys.issubset({h.strip() for h in headers}) else "mapped",
    }


def _parse_tz(value: Any):
    text = str(value or "").strip()
    if not text:
        return None
    if text.upper() in ("Z", "UTC"):
        return timezone.utc
    if match := re.fullmatch(r"([+-])(\d{2}):?(\d{2})", text):
        hours, minutes = int(match.group(2)), int(match.group(3))
        if hours <= 14 and minutes < 60:
            return timezone(timedelta(minutes=(1 if match.group(1) == "+" else -1) * (hours * 60 + minutes)))
    try:
        return ZoneInfo(text)
    except ZoneInfoNotFoundError as exc:
        raise ValueError("无效时区：" + text) from exc


def _parse_amount_value(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return decimal(value)
    text = str(value or "").strip()
    if not text:
        return None
    negative = text.startswith("(") and text.endswith(")")
    if negative:
        text = text[1:-1].strip()
    text = re.sub(r"(?i)^(us\$|hk\$|cny|usd|hkd|rmb|[$¥￥€£])\s*", "", text).replace(",", "").replace(" ", "").replace("\u00a0", "")
    parsed = decimal(text)
    return None if parsed is None else (-abs(parsed) if negative else parsed)


def _parse_flexible_timestamp(value: Any, default_tz: Any = None) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError("时间不能为空")
    try:
        return _stamp(text)
    except ValueError:
        if default_tz is None:
            raise
    normalized = text.replace("/", "-")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(normalized, fmt).replace(tzinfo=default_tz).astimezone(timezone.utc).isoformat(timespec="microseconds")
        except ValueError:
            continue
    raise ValueError("无法解析时间格式：" + text)


def _normalize_flow_type(value: Any) -> str:
    raw = str(value or "").strip()
    low = raw.lower()
    if low in FLOW_TYPES:
        return low
    if hit := FLOW_TYPE_ALIASES.get(raw) or FLOW_TYPE_ALIASES.get(low):
        return hit
    return next((mapped for kw, mapped in _FLOW_SUBSTRINGS if kw in raw), low)


def _map_csv_records(csv_text: str, mapping: dict[str, str], defaults: dict[str, Any]) -> list[dict[str, Any]]:
    text = str(csv_text or "").lstrip("\ufeff").strip()
    if not text:
        return []
    reader = csv.DictReader(io.StringIO(text), delimiter=_detect_delimiter(text))
    tz = _parse_tz(defaults.get("timezone")) if defaults.get("timezone") else None
    default_account = str(defaults.get("account_key") or "").strip()
    default_currency = str(defaults.get("currency") or "").strip().upper()
    default_source = str(defaults.get("source") or "csv_import").strip() or "csv_import"
    normalize_signs, generate_source_id = bool(defaults.get("normalize_signs")), bool(defaults.get("generate_source_id"))
    seen_fp: dict[str, int] = {}
    records: list[dict[str, Any]] = []
    for raw_row in reader:
        if not any(str(v or "").strip() for v in raw_row.values()):
            continue
        pick = lambda f: raw_row.get(mapping.get(f) or f)
        raw_type = pick("flow_type")
        flow_type = _normalize_flow_type(raw_type)
        amount = _parse_amount_value(pick("amount"))
        if normalize_signs and amount is not None and flow_type in ("withdrawal", "fee") and amount > 0:
            amount = -abs(amount)
        raw_time, row_error = pick("occurred_at"), None
        if tz is not None:
            try:
                occurred_at = _parse_flexible_timestamp(raw_time, tz)
            except ValueError as exc:
                occurred_at, row_error = raw_time, str(exc)
        else:
            occurred_at = raw_time
        account_key = str(pick("account_key") or "").strip() or default_account
        currency = str(pick("currency") or "").strip().upper() or default_currency
        source_id = str(pick("source_id") or "").strip()
        if not source_id and generate_source_id:
            basis = json.dumps([account_key, str(occurred_at or ""), currency, amount, flow_type, str(raw_type or "").strip()], ensure_ascii=False)
            seen_fp[basis] = seen_fp.get(basis, 0) + 1
            source_id = "auto-" + hashlib.sha256(f"{basis}#{seen_fp[basis]}".encode()).hexdigest()[:16]
        fx_raw = pick("fx_rate_to_base")
        records.append({
            "source_id": source_id, "account_key": account_key, "occurred_at": occurred_at,
            "currency": currency, "amount": amount, "flow_type": flow_type,
            "transfer_id": str(pick("transfer_id") or "").strip(),
            "fx_rate_to_base": _parse_amount_value(fx_raw) if str(fx_raw or "").strip() else None,
            "source": default_source, **({"_row_error": row_error} if row_error else {}),
        })
    return records


def _decode(payload: Any) -> dict[str, Any]:
    if isinstance(payload, str):
        text = payload.lstrip("\ufeff").strip()
        return _decode(json.loads(text)) if text.startswith(("[", "{")) else {"records": list(csv.DictReader(io.StringIO(text), delimiter=_detect_delimiter(text)))}
    if isinstance(payload, list):
        return {"records": payload}
    if isinstance(payload, dict):
        if "csv" in payload:
            csv_text = str(payload["csv"]).lstrip("\ufeff")
            mapping, defaults = payload.get("column_mapping"), payload.get("defaults")
            records = _map_csv_records(csv_text, mapping or {}, defaults or {}) if isinstance(mapping, dict) or isinstance(defaults, dict) else list(csv.DictReader(io.StringIO(csv_text), delimiter=_detect_delimiter(csv_text)))
            return {**payload, "records": records}
        return payload
    raise ValueError("导入内容须为 JSON 对象/数组或 CSV 文本")


def _normalize_row(row: Any, base: str) -> dict[str, Any]:
    if not isinstance(row, dict):
        raise ValueError("流水必须为对象")
    if row.get("_row_error"):
        raise ValueError(str(row["_row_error"]))
    source_id, account = str(row.get("source_id") or "").strip(), str(row.get("account_key") or "").strip()
    if not source_id or not account or len(source_id) > 200 or len(account) > 200:
        raise ValueError("source_id 和 account_key 必填且不得超过 200 字符")
    kind = str(row.get("flow_type") or "").strip().lower()
    if kind not in FLOW_TYPES:
        raise ValueError("flow_type 不支持：" + kind)
    currency = str(row.get("currency") or "").strip().upper()
    if len(currency) != 3 or not currency.isalpha():
        raise ValueError("currency 必须是三字母币种")
    amount = decimal(row.get("amount"))
    if amount is None or amount == 0:
        raise ValueError("amount 必须是非零有限数值，入金为正、出金为负")
    if (kind in ("deposit", "dividend") and amount < 0) or (kind in ("withdrawal", "fee") and amount > 0):
        raise ValueError("amount 正负号与 flow_type 不一致")
    rate = 1.0 if currency == base else decimal(row.get("fx_rate_to_base"))
    if rate is None or rate <= 0:
        raise ValueError("非基准币流水必须提供当时 fx_rate_to_base，不能使用当前汇率")
    amount_base = decimal(amount * rate)
    if amount_base is None:
        raise ValueError("基准币金额溢出，检查 amount 与 fx_rate_to_base")
    transfer = str(row.get("transfer_id") or "").strip() or None
    if (kind == "internal_transfer") != bool(transfer):
        raise ValueError("内部划转必须提供 transfer_id 以匹配两端" if kind == "internal_transfer" else "只有内部划转可以填写 transfer_id")
    source = str(row.get("source") or "manual").strip()
    entry_key = hashlib.sha256(json.dumps([source, account, source_id], ensure_ascii=False).encode()).hexdigest()
    return {
        "entry_key": entry_key, "source": source, "source_id": source_id, "account_key": account,
        "occurred_at": _stamp(row.get("occurred_at")), "currency": currency, "amount": amount,
        "base_currency": base, "fx_rate_to_base": rate, "amount_base": round(amount_base, 8),
        "flow_type": kind, "transfer_id": transfer,
    }


def _coverage(value: Any, base: str) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict) or value.get("complete") is not True:
        raise ValueError("coverage.complete 必须明确为 true；仅确认完整流水后填写")
    keys = value.get("account_keys")
    if not isinstance(keys, list) or not keys or any(not isinstance(k, str) or not k.strip() for k in keys):
        raise ValueError("coverage.account_keys 必须列明完整覆盖的账户")
    if value.get("base_currency", base) != base:
        raise ValueError("覆盖区间基准币与导入基准币不一致")
    start, end = _stamp(value.get("start"), allow_date=True), _stamp(value.get("end"), allow_date=True, end_of_day=True)
    if start >= end:
        raise ValueError("覆盖区间 start 必须早于 end")
    return {"start": start, "end": end, "account_keys": sorted(set(keys)), "base_currency": base}


def _transfer_status(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if row["flow_type"] == "internal_transfer":
            groups.setdefault(row["transfer_id"], []).append(row)
    result = []
    for tid, legs in groups.items():
        reason = (
            "内部划转需要恰好两端" if len(legs) != 2
            else "内部划转两端必须属于不同账户" if len({r["account_key"] for r in legs}) != 2
            else "划转两端币种或金额方向不匹配" if len({r["base_currency"] for r in legs}) != 1 or legs[0]["amount_base"] * legs[1]["amount_base"] >= 0
            else "划转两端基准币金额不相等；费用须另列" if abs(sum(r["amount_base"] for r in legs)) > 0.02
            else None
        )
        result.append({"transfer_id": tid, "status": "pending" if reason else "paired", "reason": reason, "entry_keys": [r["entry_key"] for r in legs]})
    return result


def import_cash_flows(payload: Any, *, connection=None, dry_run: bool = False) -> dict[str, Any]:
    """Validate an entire batch before an atomic, idempotent import."""
    errors, cleaned = [], []
    try:
        decoded = _decode(payload)
        base = str(decoded.get("base_currency", "USD")).upper()
        if len(base) != 3 or not base.isalpha():
            raise ValueError("base_currency 无效")
        rows = decoded.get("records", decoded.get("rows", []))
        if not isinstance(rows, list) or len(rows) > 10000:
            raise ValueError("records 必须是最多 10000 行的数组")
        coverage = _coverage(decoded.get("coverage"), base)
        for idx, row in enumerate(rows, 1):
            try:
                cleaned.append(_normalize_row(row, base))
            except ValueError as exc:
                errors.append({"row": idx, "error": str(exc)})
    except (ValueError, TypeError) as exc:
        return {"ok": False, "imported": 0, "duplicates": 0, "errors": [{"error": str(exc)}]}
    if errors:
        return {"ok": False, "imported": 0, "duplicates": 0, "errors": errors}

    with _db(connection) as db:
        existing = {r["entry_key"]: dict(r) for r in db.execute("SELECT * FROM cash_flow_ledger")}
        pending, duplicates = {}, 0
        for idx, row in enumerate(cleaned, 1):
            canonical = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            prev = pending.get(row["entry_key"]) or existing.get(row["entry_key"])
            if prev:
                if prev["canonical_json"] != canonical:
                    errors.append({"row": idx, "error": "同一 source/account/source_id 已有不同内容，拒绝覆盖"})
                else:
                    duplicates += 1
            else:
                pending[row["entry_key"]] = {**row, "canonical_json": canonical}
        transfers = _transfer_status(list(existing.values()) + list(pending.values()))
        touched = {r["transfer_id"] for r in pending.values() if r["transfer_id"]}
        for t in transfers:
            if t["transfer_id"] in touched and t["status"] != "paired" and len(t["entry_keys"]) >= 2:
                errors.append({"error": t["transfer_id"] + ": " + t["reason"]})
        if errors:
            return {"ok": False, "imported": 0, "duplicates": duplicates, "errors": errors}

        imported = 0
        if not dry_run:
            try:
                with db:
                    for row in pending.values():
                        cur = db.execute("INSERT OR IGNORE INTO cash_flow_ledger VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                                         (row["entry_key"], row["source_id"], row["account_key"], row["occurred_at"], row["currency"], row["amount"],
                                          row["base_currency"], row["amount_base"], row["flow_type"], row["transfer_id"], row["canonical_json"], now_utc().isoformat()))
                        if cur.rowcount:
                            imported += 1
                        else:
                            if db.execute("SELECT canonical_json FROM cash_flow_ledger WHERE entry_key=?", (row["entry_key"],)).fetchone()[0] != row["canonical_json"]:
                                raise ValueError("并发导入存在同一流水的不同内容；本批已回滚")
                            duplicates += 1
                    locked_transfers = _transfer_status([dict(r) for r in db.execute("SELECT * FROM cash_flow_ledger")])
                    if any(t["transfer_id"] in touched and t["status"] != "paired" and len(t["entry_keys"]) >= 2 for t in locked_transfers):
                        raise ValueError("并发导入导致划转不匹配；本批已回滚")
                    transfers = locked_transfers
                    if coverage:
                        key = hashlib.sha256(json.dumps(coverage, sort_keys=True).encode()).hexdigest()
                        db.execute("INSERT OR IGNORE INTO cash_flow_coverage VALUES(?,?,?,?,?,?)",
                                   (key, coverage["start"], coverage["end"], json.dumps(coverage["account_keys"]), base, now_utc().isoformat()))
            except ValueError as exc:
                return {"ok": False, "imported": 0, "duplicates": duplicates, "errors": [{"error": str(exc)}]}
        preview_rows = [{k: r[k] for k in ("occurred_at", "account_key", "flow_type", "currency", "amount", "amount_base", "source_id", "transfer_id")} for r in cleaned[:50]]
        return {
            "ok": True, "dry_run": dry_run, "imported": imported, "would_import": len(pending),
            "total_rows": len(cleaned), "preview_rows": preview_rows, "duplicates": duplicates, "errors": [],
            "coverage": coverage, "pending_transfers": [t for t in transfers if t["status"] != "paired"],
            "paired_transfers": sum(t["status"] == "paired" for t in transfers),
        }


def performance_summary(*, connection=None, start=None, end=None, base_currency: str = "USD") -> dict[str, Any]:
    """Modified Dietz estimate over valid, same-account NAV endpoints, never TWR."""
    result: dict[str, Any] = {
        "available": False, "method": "modified_dietz", "method_label": "Modified Dietz 资金时间加权估算（非 TWR）",
        "return_pct": None, "base_currency": base_currency, "limitations": [],
        "decomposition": {"realized_pnl": None, "unrealized_pnl": None, "fx_pnl": None},
    }
    try:
        lower = _stamp(start, allow_date=True) if start else None
        upper = _stamp(end, allow_date=True, end_of_day=True) if end else None
    except ValueError as exc:
        result["limitations"].append(str(exc))
        return result

    with _db(connection) as db:
        ledger = [dict(r) for r in db.execute("SELECT * FROM cash_flow_ledger ORDER BY occurred_at")]
        coverages = [dict(r) for r in db.execute("SELECT * FROM cash_flow_coverage")]
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='nav_snapshots'").fetchone()
        snapshots = list(db.execute("SELECT generated_at,payload_json FROM nav_snapshots ORDER BY generated_at")) if exists else []

    result["ledger_status"] = {"records": len(ledger), "coverage_intervals": len(coverages),
                               "pending_transfers": [r for r in _transfer_status(ledger) if r["status"] != "paired"]}
    if start is None and end is None:
        if cands := [r for r in coverages if r["base_currency"] == base_currency]:
            chosen = max(cands, key=lambda r: (r["end_at"], r["start_at"]))
            lower, upper = chosen["start_at"], chosen["end_at"]

    from storage import nav_validity
    valid = []
    for row in snapshots:
        try:
            stamp, account = _stamp(row["generated_at"]), json.loads(row["payload_json"])
            brokers = account.get("broker_accounts", [])
            keys = tuple(sorted(b["account_key"] for b in brokers))
            identity = tuple(sorted((b["broker"], b["account_key"], b["currency"]) for b in brokers))
            if not keys or len(keys) != len(set(keys)) or not all(keys) or not all(all(item) for item in identity):
                continue
            if (lower and stamp < lower) or (upper and stamp > upper) or account.get("base_currency") != base_currency:
                continue
            if nav_validity(account)[0]:
                valid.append((stamp, decimal(account["net_assets"]), keys, identity))
        except (KeyError, TypeError, ValueError):
            continue
    valid.sort(key=lambda r: r[0])

    def fail(msg: str) -> dict[str, Any]:
        result["limitations"].append(msg)
        return result

    if len(valid) < 2:
        return fail("至少需要两个来源完整、账户身份明确的同口径净资产快照")
    if any(r[3] != valid[-1][3] for r in valid):
        return fail("所选区间账户范围变化；请选择同一账户范围的区间")
    first, last, scope = valid[0], valid[-1], valid[-1][2]
    result.update(start=first[0], end=last[0], account_keys=list(scope), starting_nav=first[1], ending_nav=last[1],
                  account_scope=[{"broker": b, "account_key": k, "currency": c} for b, k, c in first[3]])
    if not any(r["base_currency"] == base_currency and r["start_at"] <= first[0] and r["end_at"] >= last[0] and tuple(json.loads(r["account_keys_json"])) == scope for r in coverages):
        return fail("缺少覆盖全部账户和完整区间的资金流水确认；不得把未导入流水当作零")

    relevant = [r for r in ledger if r["account_key"] in scope and first[0] < r["occurred_at"] <= last[0]]
    if any(r["base_currency"] != base_currency for r in relevant):
        return fail("区间内存在其他基准币流水，须统一历史换算口径")
    t_groups = {r["transfer_id"]: r for r in _transfer_status(ledger)}
    for r in relevant:
        if r["flow_type"] == "internal_transfer":
            st = t_groups[r["transfer_id"]]
            if st["status"] != "paired" or sum(item["entry_key"] in st["entry_keys"] for item in relevant) != 2:
                return fail("区间内有未成对或跨区间/账户边界的内部划转，收益暂不可计算")
    if any(r["flow_type"] == "other" for r in relevant):
        return fail("存在尚未分类的 other 流水，需确认是否为外部资金流")

    elapsed = (datetime.fromisoformat(last[0]) - datetime.fromisoformat(first[0])).total_seconds()
    if elapsed <= 0 or first[1] <= 0:
        return fail("区间长度或起始净资产非正，收益率不适用")
    external = [r for r in relevant if r["flow_type"] in ("deposit", "withdrawal")]
    net_ext = sum(r["amount_base"] for r in external)
    weighted = sum(r["amount_base"] * (datetime.fromisoformat(last[0]) - datetime.fromisoformat(r["occurred_at"])).total_seconds() / elapsed for r in external)
    denom, pnl = first[1] + weighted, last[1] - first[1] - net_ext
    if denom <= 0:
        return fail("资金时间加权分母非正，不能给出有效收益率")
    comps = {k: round(sum(r["amount_base"] for r in relevant if r["flow_type"] == k), 6) for k in ("dividend", "interest", "fee")}
    result.update(
        available=True, return_pct=round(pnl / denom * 100, 6), net_external_flow=round(net_ext, 6),
        investment_pnl=round(pnl, 6), denominator=round(denom, 6),
        internal_transfers_excluded=len({r["transfer_id"] for r in relevant if r["flow_type"] == "internal_transfer"}),
    )
    result["decomposition"].update(comps, net_external_flow=round(net_ext, 6), investment_pnl=round(pnl, 6),
                                   residual=round(pnl - sum(comps.values()), 6),
                                   residual_note="剩余项包含市场价格、汇率、未单列费用及其他影响，不能称作已实现交易盈亏")
    result["limitations"].extend(["Modified Dietz 按资金发生时刻加权，是区间收益估算；没有每笔资金流前后的估值，不能计算精确 TWR",
                                  "已实现/未实现及汇率损益缺少完整成交与成本账本，分别显示未获取到"])
    return result
