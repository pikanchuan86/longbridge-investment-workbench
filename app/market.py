from __future__ import annotations

import csv
from datetime import date, timedelta
import io
import shutil
import subprocess
from typing import Any
import urllib.request
import xml.etree.ElementTree as ET

from core import DATA_DIR, decimal, iso_datetime, now_utc, percentile, read_json_safe, round_or_none, write_json_atomic


def deviation_series(candles: list[dict[str, Any]], window: int = 200) -> list[dict[str, Any]]:
    rows = [(str(r.get("timestamp") or r.get("time") or ""), v) for r in candles if (v := decimal(r.get("close"))) is not None]
    return [
        {"time": rows[i][0], "close": rows[i][1], "deviation": (rows[i][1] / (sum(x[1] for x in rows[i - window + 1 : i + 1]) / window) - 1) * 100}
        for i in range(window - 1, len(rows))
    ]


def _curl_or_urllib(url: str, timeout: int, *, allow_urllib: bool = True, binary: bool = False) -> str | bytes:
    if curl := shutil.which("curl"):
        res = subprocess.run([curl, "-L", "--fail", "--silent", "--show-error", "--max-time", str(timeout), url],
                             capture_output=True, text=not binary, timeout=timeout + 3)
        if res.returncode != 0:
            err = res.stderr.decode("utf-8", errors="replace") if binary else res.stderr
            raise RuntimeError(err.strip() or f"curl exit {res.returncode}")
        return res.stdout
    if not allow_urllib:
        raise RuntimeError("Treasury fallback requires curl")
    req = urllib.request.Request(url, headers={"User-Agent": "Longbridge-Codex-Workbench/2.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        return raw if binary else raw.decode("utf-8")


def fetch_fred(series_id: str, timeout: int = 20) -> list[dict[str, Any]]:
    cache_path = DATA_DIR / "cache" / f"fred-{series_id}.json"
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
    cached = read_json_safe(cache_path)
    if attempted := iso_datetime(cached.get("attempted_at") or cached.get("fetched_at")):
        if now_utc() - attempted < timedelta(hours=6 if cached.get("error") else 24):
            return cached.get("rows", [])
    try:
        text = str(_curl_or_urllib(url, timeout, allow_urllib=True))
        rows = [{"date": r.get("DATE") or r.get("observation_date"), "value": v}
                for r in csv.DictReader(io.StringIO(text)) if (v := decimal(r.get(series_id))) is not None]
        stamp = now_utc().isoformat()
        write_json_atomic(cache_path, {"attempted_at": stamp, "fetched_at": stamp, "source": url, "rows": rows})
        return rows
    except Exception as exc:
        old_rows = cached.get("rows", [])
        write_json_atomic(cache_path, {**cached, "attempted_at": now_utc().isoformat(), "source": url, "rows": old_rows, "error": str(exc)})
        if old_rows:
            return old_rows
        raise


def business_days_since(date_text: str, today: date | None = None) -> int:
    start, end = date.fromisoformat(date_text[:10]), today or date.today()
    return 0 if start >= end else sum(1 for d in range(1, (end - start).days + 1) if (start + timedelta(days=d)).weekday() < 5)


def fetch_treasury_10y(real: bool, timeout: int = 30) -> list[dict[str, Any]]:
    cache_path = DATA_DIR / "cache" / f"treasury-{'real' if real else 'nominal'}-{date.today().year}.json"
    cached = read_json_safe(cache_path)
    if (fetched := iso_datetime(cached.get("fetched_at"))) and now_utc() - fetched < timedelta(hours=24):
        return cached.get("rows", [])
    data_name, field = ("daily_treasury_real_yield_curve", "TC_10YEAR") if real else ("daily_treasury_yield_curve", "BC_10YEAR")
    url = f"https://home.treasury.gov/resource-center/data-chart-center/interest-rates/pages/xml?data={data_name}&field_tdr_date_value={date.today().year}"
    root = ET.fromstring(_curl_or_urllib(url, timeout, allow_urllib=False, binary=True))
    rows = []
    for elem in root.iter():
        if elem.tag.rsplit("}", 1)[-1] == "properties":
            vals = {child.tag.rsplit("}", 1)[-1]: child.text for child in elem}
            if vals.get("NEW_DATE") and (v := decimal(vals.get(field))) is not None:
                rows.append({"date": vals["NEW_DATE"][:10], "value": v})
    rows.sort(key=lambda row: row["date"])
    write_json_atomic(cache_path, {"fetched_at": now_utc().isoformat(), "source": url, "rows": rows})
    return rows


def component(name: str, layer: str, raw: float | None, score: float | None, weight: float, rule: str, source: str) -> dict[str, Any]:
    return {"name": name, "layer": layer, "raw": raw, "score": round_or_none(score, 1), "weight": weight, "rule": rule, "source": source}


def market_model(markets: dict[str, Any], market_temp: dict[str, Any], rates: dict[str, list[dict[str, Any]]], config: dict[str, Any]) -> dict[str, Any]:
    weights = config["market_score"]["weights"]
    temp_map = {str(r.get("field")): decimal(r.get("value")) for r in market_temp.get("current", [])}
    val = temp_map.get("Valuation")
    us10y = rates.get("us10y", [])[-1]["value"] if rates.get("us10y") else None
    real10y = rates.get("real10y", [])[-1]["value"] if rates.get("real10y") else None
    rate_score = max(0, min(100, 100 - (us10y - 2.0) * 18 - max(real10y, 0) * 12)) if us10y is not None and real10y is not None else None
    trend_parts = [100 - rank for s in ("SPY.US", "QQQ.US") if (rank := markets.get(s, {}).get("trend_deviation_percentile")) is not None]
    sent = temp_map.get("Sentiment")
    vix_rank = markets.get(".VIX.US", {}).get("trend_deviation_percentile")
    sent_parts = ([100 - sent] if sent is not None else []) + ([vix_rank] if vix_rank is not None else [])
    components = [
        component("美股估值温度", "valuation", val, 100 - val if val is not None else None, weights["valuation"], "估值温度越低，买点评分越高", "Longbridge market-temp US"),
        component("美债与实际利率", "rates", us10y, rate_score, weights["rates"], "名义/实际利率越高，股票估值承压越大；2% 名义利率作为中性锚", "FRED DGS10 + DFII10"),
        component("SPY/QQQ 长期趋势位置", "trend", None, sum(trend_parts) / len(trend_parts) if trend_parts else None, weights["trend"], "相对 200 日趋势偏离分位越低，逆向买点评分越高", "Longbridge 800 日复权 K 线"),
        component("情绪与 VIX", "sentiment", sent, sum(sent_parts) / len(sent_parts) if sent_parts else None, weights["sentiment"], "情绪越冷、VIX 越极端，逆向买点评分越高", "Longbridge market-temp US + VIX K 线"),
    ]
    available = [r for r in components if r["score"] is not None]
    avail_w = sum(r["weight"] for r in available)
    score = round(sum(r["score"] * r["weight"] for r in available) / avail_w, 1) if avail_w else None
    for row in components:
        row["effective_weight"] = round(row["weight"] / avail_w, 4) if row["score"] is not None and avail_w else 0
    label = "数据不足" if score is None else "历史位置偏有利，仍需基本面确认" if score >= 70 else "中性区域，保持选择性" if score >= 40 else "价格/估值环境偏紧，优先控制风险"
    return {"score": score, "label": label, "components": components, "available_weight": round(avail_w, 2), "method": "四层透明规则；缺失层按可用权重重新归一化，不预测短期涨跌。"}


def backtest_score(markets: dict[str, Any], market_temp_history: list[dict[str, Any]], windows: list[int]) -> dict[str, Any]:
    trend = deviation_series(markets.get("SPY.US", {}).get("full_candles", []))
    if not trend:
        return {"observations": 0, "buckets": []}
    temp_by_date = {str(r.get("time", ""))[:10]: decimal(r.get("temperature")) for r in market_temp_history}
    deviations, closes, observations = [r["deviation"] for r in trend], [r["close"] for r in trend], []
    for i, row in enumerate(trend):
        rank, temp = percentile(deviations[: i + 1], row["deviation"]), temp_by_date.get(row["time"][:10])
        parts = ([100 - rank] if rank is not None else []) + ([100 - temp] if temp is not None else [])
        if parts:
            observations.append({
                "date": row["time"][:10], "score": round(sum(parts) / len(parts), 1),
                "forward": {str(w): round((closes[i + w] / closes[i] - 1) * 100, 2) if i + w < len(closes) else None for w in windows},
            })
    buckets = []
    for low, high, label in ((0, 40, "0–39"), (40, 70, "40–69"), (70, 101, "70–100")):
        rows = [r for r in observations if low <= r["score"] < high]
        summary = {}
        for w in windows:
            vals = [r["forward"][str(w)] for r in rows if r["forward"][str(w)] is not None]
            summary[str(w)] = {"count": len(vals), "average_return_pct": round(sum(vals) / len(vals), 2) if vals else None,
                               "positive_rate_pct": round(sum(v > 0 for v in vals) / len(vals) * 100, 1) if vals else None}
        buckets.append({"score_bucket": label, "forward": summary})
    return {
        "observations": len(observations), "buckets": buckets, "model": "trend_temperature_proxy_v1",
        "label": "两因子代理回放", "validates_current_model": False,
        "warning": "本回放仅使用 SPY 趋势与综合温度，不能验证上方四因子评分；样本重叠且未计交易成本，不能当作预测能力。",
    }
