"""Validated, idempotent cash-flow ledger and explicitly estimated performance.

No broker calls. Rows use signed cash amounts: inflows positive, outflows negative.
Complete-flow coverage is an explicit user assertion, never inferred from a file.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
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
FLOW_TYPE_ALIASES = {
    "deposit": "deposit", "cash in": "deposit", "cash_in": "deposit", "wire in": "deposit", "transfer in": "deposit",
    "入金": "deposit", "存入": "deposit", "存款": "deposit", "转入": "deposit", "银证转入": "deposit", "资金存入": "deposit", "入金到账": "deposit",
    "withdrawal": "withdrawal", "withdraw": "withdrawal", "cash out": "withdrawal", "cash_out": "withdrawal", "wire out": "withdrawal", "transfer out": "withdrawal",
    "出金": "withdrawal", "取出": "withdrawal", "提取": "withdrawal", "转出": "withdrawal", "银证转出": "withdrawal", "资金提取": "withdrawal", "出金划扣": "withdrawal",
    "internal_transfer": "internal_transfer", "internal transfer": "internal_transfer", "账户互转": "internal_transfer", "内部划转": "internal_transfer", "跨账户划转": "internal_transfer",
    "dividend": "dividend", "cash dividend": "dividend", "股息": "dividend", "派息": "dividend", "分红": "dividend", "红利": "dividend", "现金股息": "dividend", "股息派发": "dividend",
    "interest": "interest", "margin interest": "interest", "cash interest": "interest", "利息": "interest", "融资利息": "interest", "存款利息": "interest", "结息": "interest", "利息归本": "interest",
    "fee": "fee", "commission": "fee", "tax": "fee", "withholding tax": "fee", "dividend tax": "fee", "adr fee": "fee",
    "费用": "fee", "手续费": "fee", "佣金": "fee", "税费": "fee", "股息税": "fee", "预扣税": "fee", "平台费": "fee", "托管费": "fee", "融资费": "fee",
    "trade": "trade", "buy": "trade", "sell": "trade", "交易": "trade", "买入": "trade", "卖出": "trade", "成交": "trade", "证券买入": "trade", "证券卖出": "trade",
    "other": "other", "其他": "other",
}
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
        # Individual DDL statements avoid executescript's implicit transaction commit.
        for statement in SCHEMA.split(";"):
            if statement.strip():
                connection.execute(statement)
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
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        if dialect.delimiter in (",", ";", "\t"):
            return dialect.delimiter
    except csv.Error:
        pass
    first = sample.splitlines()[0]
    counts = {delim: first.count(delim) for delim in (",", "\t", ";")}
    best = max(counts, key=counts.get)
    return best if counts[best] > 0 else ","


def _clean_header(name: str) -> str:
    return re.sub(r"[\s_\-()（）]+", "", str(name or "").strip().lower())


def suggest_cash_flow_mapping(headers: list[str]) -> dict[str, str]:
    cleaned = [(header, _clean_header(header)) for header in headers if str(header or "").strip()]
    mapping: dict[str, str] = {}
    used: set[str] = set()
    for field, aliases in CSV_FIELD_ALIASES.items():
        alias_norm = [_clean_header(item) for item in aliases]
        for target in alias_norm:
            hit = next((raw for raw, norm in cleaned if raw not in used and norm == target), None)
            if hit:
                mapping[field] = hit
                used.add(hit)
                break
        if field in mapping:
            continue
        for target in alias_norm:
            if len(target) < 2:
                continue
            hit = next((raw for raw, norm in cleaned if raw not in used and target in norm), None)
            if hit:
                mapping[field] = hit
                used.add(hit)
                break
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
    samples: list[dict[str, str]] = []
    row_count = 0
    for row in reader:
        if not any(str(v or "").strip() for v in row.values()):
            continue
        row_count += 1
        if len(samples) < 5:
            samples.append({h: str(row.get(h) or "").strip() for h in headers})
    suggested = suggest_cash_flow_mapping(headers)
    standard_keys = {"source_id", "account_key", "occurred_at", "currency", "amount", "flow_type"}
    preset = "standard" if standard_keys.issubset({h.strip() for h in headers}) else "mapped"
    return {
        "headers": headers,
        "delimiter": delimiter,
        "row_count": row_count,
        "sample_rows": samples,
        "suggested_mapping": suggested,
        "preset": preset,
    }


def _parse_tz(value: Any):
    text = str(value or "").strip()
    if not text:
        return None
    if text.upper() in ("Z", "UTC"):
        return timezone.utc
    match = re.fullmatch(r"([+-])(\d{2}):?(\d{2})", text)
    if match:
        sign = 1 if match.group(1) == "+" else -1
        hours, minutes = int(match.group(2)), int(match.group(3))
        if hours <= 14 and minutes < 60:
            return timezone(timedelta(minutes=sign * (hours * 60 + minutes)))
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
    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1].strip()
    text = re.sub(r"(?i)^(us\$|hk\$|cny|usd|hkd|rmb|[$¥￥€£])\s*", "", text)
    text = text.replace(",", "").replace(" ", "").replace("\u00a0", "")
    parsed = decimal(text)
    if parsed is None:
        return None
    return -abs(parsed) if negative else parsed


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
            parsed = datetime.strptime(normalized, fmt).replace(tzinfo=default_tz)
            return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds")
        except ValueError:
            continue
    raise ValueError("无法解析时间格式：" + text)


def _normalize_flow_type(value: Any) -> str:
    raw = str(value or "").strip()
    low = raw.lower()
    if low in FLOW_TYPES:
        return low
    if raw in FLOW_TYPE_ALIASES:
        return FLOW_TYPE_ALIASES[raw]
    if low in FLOW_TYPE_ALIASES:
        return FLOW_TYPE_ALIASES[low]
    # Substring match only for unambiguous Chinese broker descriptions
    for keyword, mapped in (("银证转入", "deposit"), ("入金", "deposit"), ("存入", "deposit"),
                            ("银证转出", "withdrawal"), ("出金", "withdrawal"), ("提取", "withdrawal"),
                            ("内部划转", "internal_transfer"), ("账户互转", "internal_transfer"),
                            ("股息税", "fee"), ("预扣税", "fee"), ("手续费", "fee"), ("佣金", "fee"), ("平台费", "fee"),
                            ("股息", "dividend"), ("派息", "dividend"), ("分红", "dividend"),
                            ("利息", "interest"), ("买入", "trade"), ("卖出", "trade")):
        if keyword in raw:
            return mapped
    return low


def _map_csv_records(csv_text: str, mapping: dict[str, str], defaults: dict[str, Any]) -> list[dict[str, Any]]:
    text = str(csv_text or "").lstrip("\ufeff").strip()
    if not text:
        return []
    delimiter = _detect_delimiter(text)
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    tz = _parse_tz(defaults.get("timezone")) if defaults.get("timezone") else None
    default_account = str(defaults.get("account_key") or "").strip()
    default_currency = str(defaults.get("currency") or "").strip().upper()
    default_source = str(defaults.get("source") or "csv_import").strip() or "csv_import"
    normalize_signs = bool(defaults.get("normalize_signs", False))
    generate_source_id = bool(defaults.get("generate_source_id", False))
    seen_fingerprints: dict[str, int] = {}
    records: list[dict[str, Any]] = []
    for raw_row in reader:
        if not any(str(v or "").strip() for v in raw_row.values()):
            continue
        def pick(field: str) -> Any:
            col = mapping.get(field)
            if col:
                return raw_row.get(col)
            return raw_row.get(field)

        raw_type = pick("flow_type")
        flow_type = _normalize_flow_type(raw_type)
        amount = _parse_amount_value(pick("amount"))
        if normalize_signs and amount is not None:
            if flow_type in ("withdrawal", "fee") and amount > 0:
                amount = -abs(amount)
        raw_time = pick("occurred_at")
        row_error = None
        if tz is not None:
            try:
                occurred_at = _parse_flexible_timestamp(raw_time, tz)
            except ValueError as exc:
                occurred_at = raw_time
                row_error = str(exc)
        else:
            occurred_at = raw_time
        account_key = str(pick("account_key") or "").strip() or default_account
        currency = str(pick("currency") or "").strip().upper() or default_currency
        source_id = str(pick("source_id") or "").strip()
        if not source_id and generate_source_id:
            basis = json.dumps([account_key, str(occurred_at or ""), currency, amount, flow_type, str(raw_type or "").strip()], ensure_ascii=False)
            occ = seen_fingerprints.get(basis, 0) + 1
            seen_fingerprints[basis] = occ
            source_id = "auto-" + hashlib.sha256(f"{basis}#{occ}".encode("utf-8")).hexdigest()[:16]
        records.append({
            "source_id": source_id,
            "account_key": account_key,
            "occurred_at": occurred_at,
            "currency": currency,
            "amount": amount,
            "flow_type": flow_type,
            "transfer_id": str(pick("transfer_id") or "").strip(),
            "fx_rate_to_base": _parse_amount_value(pick("fx_rate_to_base")) if str(pick("fx_rate_to_base") or "").strip() else None,
            "source": default_source,
            **({"_row_error": row_error} if row_error else {}),
        })
    return records


def _decode(payload: Any) -> dict[str, Any]:
    if isinstance(payload, str):
        text = payload.lstrip("\ufeff").strip()
        if text.startswith(("[", "{")):
            return _decode(json.loads(text))
        return {"records": list(csv.DictReader(io.StringIO(text), delimiter=_detect_delimiter(text)))}
    if isinstance(payload, list):
        return {"records": payload}
    if isinstance(payload, dict):
        if "csv" in payload:
            csv_text = str(payload["csv"]).lstrip("\ufeff")
            mapping = payload.get("column_mapping")
            defaults = payload.get("defaults")
            if isinstance(mapping, dict) or isinstance(defaults, dict):
                records = _map_csv_records(csv_text, mapping or {}, defaults or {})
            else:
                records = list(csv.DictReader(io.StringIO(csv_text), delimiter=_detect_delimiter(csv_text)))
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
    if kind in ("deposit", "dividend") and amount < 0 or kind in ("withdrawal", "fee") and amount > 0:
        raise ValueError("amount 正负号与 flow_type 不一致")
    rate = 1.0 if currency == base else decimal(row.get("fx_rate_to_base"))
    if rate is None or rate <= 0:
        raise ValueError("非基准币流水必须提供当时 fx_rate_to_base，不能使用当前汇率")
    amount_base = decimal(amount * rate)
    if amount_base is None:
        raise ValueError("基准币金额溢出，检查 amount 与 fx_rate_to_base")
    transfer = str(row.get("transfer_id") or "").strip() or None
    if kind == "internal_transfer" and not transfer:
        raise ValueError("内部划转必须提供 transfer_id 以匹配两端")
    if kind != "internal_transfer" and transfer:
        raise ValueError("只有内部划转可以填写 transfer_id")
    source = str(row.get("source") or "manual").strip()
    entry_key = hashlib.sha256(json.dumps([source, account, source_id], ensure_ascii=False).encode()).hexdigest()
    cleaned = {"entry_key": entry_key, "source": source, "source_id": source_id, "account_key": account,
               "occurred_at": _stamp(row.get("occurred_at")), "currency": currency, "amount": amount,
               "base_currency": base, "fx_rate_to_base": rate, "amount_base": round(amount_base, 8),
               "flow_type": kind, "transfer_id": transfer}
    return cleaned


def _coverage(value: Any, base: str) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict) or value.get("complete") is not True:
        raise ValueError("coverage.complete 必须明确为 true；仅确认完整流水后填写")
    keys = value.get("account_keys")
    if not isinstance(keys, list) or not keys or any(not isinstance(key, str) or not key.strip() for key in keys):
        raise ValueError("coverage.account_keys 必须列明完整覆盖的账户")
    if value.get("base_currency", base) != base:
        raise ValueError("覆盖区间基准币与导入基准币不一致")
    start = _stamp(value.get("start"), allow_date=True)
    end = _stamp(value.get("end"), allow_date=True, end_of_day=True)
    if start >= end:
        raise ValueError("覆盖区间 start 必须早于 end")
    return {"start": start, "end": end, "account_keys": sorted(set(keys)), "base_currency": base}


def _transfer_status(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if row["flow_type"] == "internal_transfer":
            groups.setdefault(row["transfer_id"], []).append(row)
    result = []
    for transfer_id, legs in groups.items():
        reason = None
        if len(legs) != 2:
            reason = "内部划转需要恰好两端"
        elif len({row["account_key"] for row in legs}) != 2:
            reason = "内部划转两端必须属于不同账户"
        elif len({row["base_currency"] for row in legs}) != 1 or legs[0]["amount_base"] * legs[1]["amount_base"] >= 0:
            reason = "划转两端币种或金额方向不匹配"
        elif abs(sum(row["amount_base"] for row in legs)) > 0.02:
            reason = "划转两端基准币金额不相等；费用须另列"
        result.append({"transfer_id": transfer_id, "status": "pending" if reason else "paired", "reason": reason,
                       "entry_keys": [row["entry_key"] for row in legs]})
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
        for index, row in enumerate(rows, 1):
            try:
                cleaned.append(_normalize_row(row, base))
            except ValueError as exc:
                errors.append({"row": index, "error": str(exc)})
    except (ValueError, TypeError) as exc:
        return {"ok": False, "imported": 0, "duplicates": 0, "errors": [{"error": str(exc)}]}
    if errors:
        return {"ok": False, "imported": 0, "duplicates": 0, "errors": errors}
    with _db(connection) as db:
        existing = {row["entry_key"]: dict(row) for row in db.execute("SELECT * FROM cash_flow_ledger")}
        pending, duplicates = {}, 0
        for index, row in enumerate(cleaned, 1):
            canonical = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            previous = pending.get(row["entry_key"]) or existing.get(row["entry_key"])
            if previous:
                if previous["canonical_json"] != canonical:
                    errors.append({"row": index, "error": "同一 source/account/source_id 已有不同内容，拒绝覆盖"})
                else:
                    duplicates += 1
            else:
                pending[row["entry_key"]] = {**row, "canonical_json": canonical}
        transfers = _transfer_status(list(existing.values()) + list(pending.values()))
        touched_transfers = {row["transfer_id"] for row in pending.values() if row["transfer_id"]}
        for transfer in transfers:
            if transfer["transfer_id"] in touched_transfers and transfer["status"] != "paired" and len(transfer["entry_keys"]) >= 2:
                errors.append({"error": transfer["transfer_id"] + ": " + transfer["reason"]})
        if errors:
            return {"ok": False, "imported": 0, "duplicates": duplicates, "errors": errors}
        imported = 0
        if not dry_run:
            try:
                with db:
                    for row in pending.values():
                        cursor = db.execute("INSERT OR IGNORE INTO cash_flow_ledger VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                                   (row["entry_key"], row["source_id"], row["account_key"], row["occurred_at"], row["currency"], row["amount"],
                                    row["base_currency"], row["amount_base"], row["flow_type"], row["transfer_id"], row["canonical_json"], now_utc().isoformat()))
                        if cursor.rowcount:
                            imported += 1
                        else:
                            saved = db.execute("SELECT canonical_json FROM cash_flow_ledger WHERE entry_key=?", (row["entry_key"],)).fetchone()
                            if saved[0] != row["canonical_json"]:
                                raise ValueError("并发导入存在同一流水的不同内容；本批已回滚")
                            duplicates += 1
                    # Recheck transfer pairs under the write lock; another import
                    # may have supplied a leg between validation and this transaction.
                    locked_transfers = _transfer_status([dict(row) for row in db.execute("SELECT * FROM cash_flow_ledger")])
                    for transfer in locked_transfers:
                        if transfer["transfer_id"] in touched_transfers and transfer["status"] != "paired" and len(transfer["entry_keys"]) >= 2:
                            raise ValueError("并发导入导致划转不匹配；本批已回滚")
                    transfers = locked_transfers
                    if coverage:
                        key = hashlib.sha256(json.dumps(coverage, sort_keys=True).encode()).hexdigest()
                        db.execute("INSERT OR IGNORE INTO cash_flow_coverage VALUES(?,?,?,?,?,?)",
                                   (key, coverage["start"], coverage["end"], json.dumps(coverage["account_keys"]), base, now_utc().isoformat()))
            except ValueError as exc:
                return {"ok": False, "imported": 0, "duplicates": duplicates, "errors": [{"error": str(exc)}]}
        preview_rows = [
            {key: row[key] for key in ("occurred_at", "account_key", "flow_type", "currency", "amount", "amount_base", "source_id", "transfer_id")}
            for row in cleaned[:50]
        ]
        return {"ok": True, "dry_run": dry_run, "imported": imported, "would_import": len(pending),
                "total_rows": len(cleaned), "preview_rows": preview_rows,
                "duplicates": duplicates, "errors": [], "coverage": coverage,
                "pending_transfers": [row for row in transfers if row["status"] != "paired"],
                "paired_transfers": sum(row["status"] == "paired" for row in transfers)}


def performance_summary(*, connection=None, start=None, end=None, base_currency: str = "USD") -> dict[str, Any]:
    """Modified Dietz estimate over valid, same-account NAV endpoints, never TWR."""
    result = {"available": False, "method": "modified_dietz", "method_label": "Modified Dietz 资金时间加权估算（非 TWR）",
              "return_pct": None, "base_currency": base_currency, "limitations": [],
              "decomposition": {"realized_pnl": None, "unrealized_pnl": None, "fx_pnl": None}}
    try:
        lower = _stamp(start, allow_date=True) if start else None
        upper = _stamp(end, allow_date=True, end_of_day=True) if end else None
    except ValueError as exc:
        result["limitations"].append(str(exc))
        return result
    with _db(connection) as db:
        ledger = [dict(row) for row in db.execute("SELECT * FROM cash_flow_ledger ORDER BY occurred_at")]
        coverages = [dict(row) for row in db.execute("SELECT * FROM cash_flow_coverage")]
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='nav_snapshots'").fetchone()
        snapshots = list(db.execute("SELECT generated_at,payload_json FROM nav_snapshots ORDER BY generated_at")) if exists else []
    result["ledger_status"] = {"records": len(ledger), "coverage_intervals": len(coverages),
                               "pending_transfers": [row for row in _transfer_status(ledger) if row["status"] != "paired"]}
    if start is None and end is None:
        candidates = [row for row in coverages if row["base_currency"] == base_currency]
        if candidates:
            chosen = max(candidates, key=lambda row: (row["end_at"], row["start_at"]))
            lower, upper = chosen["start_at"], chosen["end_at"]
    from storage import nav_validity
    valid = []
    for row in snapshots:
        try:
            stamp = _stamp(row["generated_at"])
            account = json.loads(row["payload_json"])
            brokers = account.get("broker_accounts", [])
            keys = tuple(sorted(b["account_key"] for b in brokers))
            if not keys or len(keys) != len(set(keys)) or not all(keys):
                continue
            # Stable IDs alone are insufficient: do not splice a reused key
            # from another broker or a changed account-currency convention.
            identity = tuple(sorted((b["broker"], b["account_key"], b["currency"]) for b in brokers))
            if not all(all(part for part in item) for item in identity):
                continue
            if (lower and stamp < lower) or (upper and stamp > upper) or account.get("base_currency") != base_currency:
                continue
            if nav_validity(account)[0]:
                valid.append((stamp, decimal(account["net_assets"]), keys, identity))
        except (KeyError, TypeError, ValueError):
            continue
    # The persisted ISO strings can contain different timezone offsets; only
    # normalized UTC timestamps are safe for chronological endpoint selection.
    valid.sort(key=lambda row: row[0])
    if len(valid) < 2:
        result["limitations"].append("至少需要两个来源完整、账户身份明确的同口径净资产快照")
        return result
    scope = valid[-1][2]
    if any(row[3] != valid[-1][3] for row in valid):
        result["limitations"].append("所选区间账户范围变化；请选择同一账户范围的区间")
        return result
    first, last = valid[0], valid[-1]
    result.update(start=first[0], end=last[0], account_keys=list(scope), starting_nav=first[1], ending_nav=last[1],
                  account_scope=[{"broker": b, "account_key": k, "currency": c} for b, k, c in first[3]])
    covered = any(row["base_currency"] == base_currency and row["start_at"] <= first[0] and row["end_at"] >= last[0]
                  and tuple(json.loads(row["account_keys_json"])) == scope for row in coverages)
    if not covered:
        result["limitations"].append("缺少覆盖全部账户和完整区间的资金流水确认；不得把未导入流水当作零")
        return result
    relevant = [row for row in ledger if row["account_key"] in scope and first[0] < row["occurred_at"] <= last[0]]
    if any(row["base_currency"] != base_currency for row in relevant):
        result["limitations"].append("区间内存在其他基准币流水，须统一历史换算口径")
        return result
    transfer_groups = {row["transfer_id"]: row for row in _transfer_status(ledger)}
    for row in relevant:
        if row["flow_type"] == "internal_transfer":
            status = transfer_groups[row["transfer_id"]]
            legs = [item for item in relevant if item["entry_key"] in status["entry_keys"]]
            if status["status"] != "paired" or len(legs) != 2:
                result["limitations"].append("区间内有未成对或跨区间/账户边界的内部划转，收益暂不可计算")
                return result
    if any(row["flow_type"] == "other" for row in relevant):
        result["limitations"].append("存在尚未分类的 other 流水，需确认是否为外部资金流")
        return result
    elapsed = (datetime.fromisoformat(last[0]) - datetime.fromisoformat(first[0])).total_seconds()
    if elapsed <= 0 or first[1] <= 0:
        result["limitations"].append("区间长度或起始净资产非正，收益率不适用")
        return result
    external = [row for row in relevant if row["flow_type"] in ("deposit", "withdrawal")]
    net_external = sum(row["amount_base"] for row in external)
    weighted = sum(row["amount_base"] * (datetime.fromisoformat(last[0]) - datetime.fromisoformat(row["occurred_at"])).total_seconds() / elapsed for row in external)
    denominator = first[1] + weighted
    pnl = last[1] - first[1] - net_external
    if denominator <= 0:
        result["limitations"].append("资金时间加权分母非正，不能给出有效收益率")
        return result
    components = {kind: round(sum(row["amount_base"] for row in relevant if row["flow_type"] == kind), 6)
                  for kind in ("dividend", "interest", "fee")}
    result.update(available=True, return_pct=round(pnl / denominator * 100, 6),
                  net_external_flow=round(net_external, 6), investment_pnl=round(pnl, 6), denominator=round(denominator, 6),
                  internal_transfers_excluded=len({row["transfer_id"] for row in relevant if row["flow_type"] == "internal_transfer"}))
    result["decomposition"].update(components, net_external_flow=round(net_external, 6), investment_pnl=round(pnl, 6),
                                   residual=round(pnl - sum(components.values()), 6),
                                   residual_note="剩余项包含市场价格、汇率、未单列费用及其他影响，不能称作已实现交易盈亏")
    result["limitations"].extend(["Modified Dietz 按资金发生时刻加权，是区间收益估算；没有每笔资金流前后的估值，不能计算精确 TWR",
                                  "已实现/未实现及汇率损益缺少完整成交与成本账本，分别显示未获取到"])
    return result
