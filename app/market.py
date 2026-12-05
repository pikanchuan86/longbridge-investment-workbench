from __future__ import annotations

import csv
import io
import json
import shutil
import subprocess
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from core import DATA_DIR, decimal, percentile, write_json_atomic


def deviation_series(candles: list[dict[str, Any]], window: int = 200) -> list[dict[str, Any]]:
    rows = [(str(row.get("timestamp") or row.get("time") or ""), decimal(row.get("close"))) for row in candles]
    rows = [(stamp, close) for stamp, close in rows if close is not None]
    result = []
    for i in range(window - 1, len(rows)):
        moving_average = sum(item[1] for item in rows[i - window + 1 : i + 1]) / window
        result.append({"time": rows[i][0], "close": rows[i][1], "deviation": (rows[i][1] / moving_average - 1) * 100})
    return result


def fetch_fred(series_id: str, timeout: int = 20) -> list[dict[str, Any]]:
    cache_path = DATA_DIR / "cache" / f"fred-{series_id}.json"
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
    if cache_path.exists():
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        attempted = cached.get("attempted_at") or cached.get("fetched_at")
        if attempted:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(attempted.replace("Z", "+00:00"))
            cooldown = timedelta(hours=6) if cached.get("error") else timedelta(hours=24)
            if age < cooldown:
                return cached.get("rows", [])
    try:
        curl = shutil.which("curl")
        if curl:
            result = subprocess.run([curl, "-L", "--fail", "--silent", "--show-error", "--max-time", str(timeout), url], capture_output=True, text=True, timeout=timeout + 3)
            if result.returncode != 0:
                raise RuntimeError(result.stderr.strip() or f"curl exit {result.returncode}")
            text = result.stdout
        else:
            request = urllib.request.Request(url, headers={"User-Agent": "Longbridge-Codex-Workbench/2.0"})
            with urllib.request.urlopen(request, timeout=timeout) as response:
                text = response.read().decode("utf-8")
        rows = []
        for row in csv.DictReader(io.StringIO(text)):
            value = decimal(row.get(series_id))
            if value is not None:
                rows.append({"date": row.get("DATE") or row.get("observation_date"), "value": value})
        write_json_atomic(cache_path, {"attempted_at": datetime.now(timezone.utc).isoformat(), "fetched_at": datetime.now(timezone.utc).isoformat(), "source": url, "rows": rows})
        return rows
    except Exception as exc:
        previous = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
        old_rows = previous.get("rows", [])
        write_json_atomic(cache_path, {**previous, "attempted_at": datetime.now(timezone.utc).isoformat(), "source": url, "rows": old_rows, "error": str(exc)})
        if old_rows:
            return old_rows
        raise


def business_days_since(date_text: str, today: date | None = None) -> int:
    start = date.fromisoformat(date_text[:10])
    end = today or date.today()
    if start >= end:
        return 0
    return sum(1 for offset in range(1, (end - start).days + 1) if (start + timedelta(days=offset)).weekday() < 5)


def fetch_treasury_10y(real: bool, timeout: int = 30) -> list[dict[str, Any]]:
    kind = "real" if real else "nominal"
    cache_path = DATA_DIR / "cache" / f"treasury-{kind}-{date.today().year}.json"
    if cache_path.exists():
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        fetched_at = cached.get("fetched_at")
        if fetched_at and datetime.now(timezone.utc) - datetime.fromisoformat(fetched_at.replace("Z", "+00:00")) < timedelta(hours=24):
            return cached.get("rows", [])
    data_name = "daily_treasury_real_yield_curve" if real else "daily_treasury_yield_curve"
    field = "TC_10YEAR" if real else "BC_10YEAR"
    url = f"https://home.treasury.gov/resource-center/data-chart-center/interest-rates/pages/xml?data={data_name}&field_tdr_date_value={date.today().year}"
    curl = shutil.which("curl")
    if not curl:
        raise RuntimeError("Treasury fallback requires curl")
    result = subprocess.run([curl, "-L", "--fail", "--silent", "--show-error", "--max-time", str(timeout), url], capture_output=True, timeout=timeout + 3)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.decode("utf-8", errors="replace").strip() or f"curl exit {result.returncode}")
    root = ET.fromstring(result.stdout)
    rows = []
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] != "properties":
            continue
        values = {child.tag.rsplit("}", 1)[-1]: child.text for child in element}
        value = decimal(values.get(field))
        if values.get("NEW_DATE") and value is not None:
            rows.append({"date": values["NEW_DATE"][:10], "value": value})
    rows.sort(key=lambda row: row["date"])
    write_json_atomic(cache_path, {"fetched_at": datetime.now(timezone.utc).isoformat(), "source": url, "rows": rows})
    return rows


def component(name: str, layer: str, raw: float | None, score: float | None, weight: float, rule: str, source: str) -> dict[str, Any]:
    return {"name": name, "layer": layer, "raw": raw, "score": round(score, 1) if score is not None else None, "weight": weight, "rule": rule, "source": source}


def market_model(markets: dict[str, Any], market_temp: dict[str, Any], rates: dict[str, list[dict[str, Any]]], config: dict[str, Any]) -> dict[str, Any]:
    weights = config["market_score"]["weights"]
    temp_map = {str(row.get("field")): decimal(row.get("value")) for row in market_temp.get("current", [])}
    components = []
    valuation = temp_map.get("Valuation")
    components.append(component("美股估值温度", "valuation", valuation, 100 - valuation if valuation is not None else None, weights["valuation"], "估值温度越低，买点评分越高", "Longbridge market-temp US"))
    us10y = rates.get("us10y", [])[-1]["value"] if rates.get("us10y") else None
    real10y = rates.get("real10y", [])[-1]["value"] if rates.get("real10y") else None
    rate_score = None
    if us10y is not None and real10y is not None:
        rate_score = max(0, min(100, 100 - (us10y - 2.0) * 18 - max(real10y, 0) * 12))
    components.append(component("美债与实际利率", "rates", us10y, rate_score, weights["rates"], "名义/实际利率越高，股票估值承压越大；2% 名义利率作为中性锚", "FRED DGS10 + DFII10"))
    trend_scores = []
    for symbol in ("SPY.US", "QQQ.US"):
        rank = markets.get(symbol, {}).get("trend_deviation_percentile")
        if rank is not None:
            trend_scores.append(100 - rank)
    trend_score = sum(trend_scores) / len(trend_scores) if trend_scores else None
    components.append(component("SPY/QQQ 长期趋势位置", "trend", None, trend_score, weights["trend"], "相对 200 日趋势偏离分位越低，逆向买点评分越高", "Longbridge 800 日复权 K 线"))
    sentiment = temp_map.get("Sentiment")
    vix_rank = markets.get(".VIX.US", {}).get("trend_deviation_percentile")
    sentiment_parts = []
    if sentiment is not None:
        sentiment_parts.append(100 - sentiment)
    if vix_rank is not None:
        sentiment_parts.append(vix_rank)
    sentiment_score = sum(sentiment_parts) / len(sentiment_parts) if sentiment_parts else None
    components.append(component("情绪与 VIX", "sentiment", sentiment, sentiment_score, weights["sentiment"], "情绪越冷、VIX 越极端，逆向买点评分越高", "Longbridge market-temp US + VIX K 线"))
    available = [row for row in components if row["score"] is not None]
    available_weight = sum(row["weight"] for row in available)
    score = round(sum(row["score"] * row["weight"] for row in available) / available_weight, 1) if available_weight else None
    for row in components:
        row["effective_weight"] = round(row["weight"] / available_weight, 4) if row["score"] is not None and available_weight else 0
    label = "数据不足" if score is None else "历史位置偏有利，仍需基本面确认" if score >= 70 else "中性区域，保持选择性" if score >= 40 else "价格/估值环境偏紧，优先控制风险"
    return {"score": score, "label": label, "components": components, "available_weight": round(available_weight, 2), "method": "四层透明规则；缺失层按可用权重重新归一化，不预测短期涨跌。"}


def backtest_score(markets: dict[str, Any], market_temp_history: list[dict[str, Any]], windows: list[int]) -> dict[str, Any]:
    spy = markets.get("SPY.US", {}).get("full_candles", [])
    trend = deviation_series(spy)
    if not trend:
        return {"observations": 0, "buckets": []}
    temp_by_date = {str(row.get("time", ""))[:10]: decimal(row.get("temperature")) for row in market_temp_history}
    observations = []
    deviations = [row["deviation"] for row in trend]
    closes = [row["close"] for row in trend]
    for index, row in enumerate(trend):
        rank = percentile(deviations[: index + 1], row["deviation"])
        date_key = row["time"][:10]
        temp = temp_by_date.get(date_key)
        parts = [100 - rank] if rank is not None else []
        if temp is not None:
            parts.append(100 - temp)
        if not parts:
            continue
        score = sum(parts) / len(parts)
        forward = {}
        for window in windows:
            forward[str(window)] = round((closes[index + window] / closes[index] - 1) * 100, 2) if index + window < len(closes) else None
        observations.append({"date": date_key, "score": round(score, 1), "forward": forward})
    buckets = []
    for low, high, label in ((0, 40, "0–39"), (40, 70, "40–69"), (70, 101, "70–100")):
        rows = [row for row in observations if low <= row["score"] < high]
        summary = {}
        for window in windows:
            values = [row["forward"][str(window)] for row in rows if row["forward"][str(window)] is not None]
            summary[str(window)] = {"count": len(values), "average_return_pct": round(sum(values) / len(values), 2) if values else None, "positive_rate_pct": round(sum(value > 0 for value in values) / len(values) * 100, 1) if values else None}
        buckets.append({"score_bucket": label, "forward": summary})
    return {"observations": len(observations), "buckets": buckets, "model": "trend_temperature_proxy_v1",
            "label": "两因子代理回放", "validates_current_model": False,
            "warning": "本回放仅使用 SPY 趋势与综合温度，不能验证上方四因子评分；样本重叠且未计交易成本，不能当作预测能力。"}
