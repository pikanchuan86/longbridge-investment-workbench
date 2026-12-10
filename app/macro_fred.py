"""Read-only FRED US macro data engine (zero API key, parallel curl fetch, cached).

Fetches official FRED public CSV endpoints (fred.stlouisfed.org/graph/fredgraph.csv?id=...)
using system curl (--http1.1) because Python urllib/browser UAs stall on FRED.
Cache TTL: 6h for daily series, 24h for monthly series. Falls back to stale cache with explicit notes.
"""
from __future__ import annotations

import concurrent.futures as cf
import csv
import io
import os
import re
import subprocess
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import core

URL_TEMPLATE = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={id}&cosd={start}"

# id -> (Chinese label, unit, frequency, transform)
SERIES: dict[str, tuple[str, str, str, str]] = {
    "FEDFUNDS": ("联邦基金有效利率", "%", "M", "level"),
    "DGS2": ("美债 2 年收益率", "%", "D", "level"),
    "DGS10": ("美债 10 年收益率", "%", "D", "level"),
    "CPIAUCSL": ("CPI 同比", "%", "M", "yoy"),
    "PCEPILFE": ("核心 PCE 同比", "%", "M", "yoy"),
    "UNRATE": ("美国失业率", "%", "M", "level"),
    "DTWEXBGS": ("美元指数（广义贸易加权）", "指数", "D", "level"),
    "VIXCLS": ("VIX 恐慌指数", "点", "D", "level"),
}

TTL: dict[str, int] = {"D": 6 * 3600, "M": 24 * 3600}

_MACRO_INTENT_RE = re.compile(
    r"\bFRED\b|\bCPI\b|\bPCE\b|\bVIX\b|\bFEDFUNDS\b|\bDGS10\b|\bDGS2\b|"
    r"宏观数据|美国宏观|美债收益率|美债利率|收益率曲线|10年美债|十年美债|2年美债|"
    r"联邦基金利率|美联储利率|核心通胀|美国通胀|美国失业率|美元指数|恐慌指数",
    re.IGNORECASE,
)


def macro_cache_dir() -> Path:
    base = Path(os.environ.get("WORKBENCH_MACRO_DIR") or (core.DATA_DIR / "macro"))
    cache = base / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    return cache


def detect_macro_intent(query: str) -> bool:
    text = (query or "").strip()
    if not text or len(text) > 220:
        return False
    return bool(_MACRO_INTENT_RE.search(text))


def _fetch_series(sid: str, refresh: bool) -> tuple[list[tuple[str, float]] | None, str | None, str | None]:
    cache_dir = macro_cache_dir()
    path = cache_dir / f"{sid}.csv"
    freq = SERIES.get(sid, ("", "", "D", "level"))[2]
    fresh = path.exists() and (time.time() - path.stat().st_mtime) < TTL[freq]
    err_msg: str | None = None

    if not fresh or refresh:
        start = (date.today() - timedelta(days=800)).isoformat()
        try:
            proc = subprocess.run(
                ["curl", "-sS", "--http1.1", "--fail", "--retry", "1", "-m", "15", URL_TEMPLATE.format(id=sid, start=start)],
                capture_output=True,
                text=True,
                timeout=22,
            )
            if proc.returncode != 0:
                raise RuntimeError(proc.stderr.strip() or f"curl 退出码 {proc.returncode}")
            body = proc.stdout
            if not body.startswith("observation_date"):
                raise ValueError("返回的不是 FRED CSV")
            tmp = path.with_suffix(".csv.tmp")
            tmp.write_text(body, encoding="utf-8")
            os.replace(tmp, path)
        except Exception as exc:
            if not path.exists():
                return None, None, f"{sid} 下载失败且无缓存：{str(exc)[:100]}"
            age_h = (time.time() - path.stat().st_mtime) / 3600
            err_msg = f"{sid} 下载失败，使用 {age_h:.0f} 小时前缓存"

    rows: list[tuple[str, float]] = []
    try:
        raw = path.read_text(encoding="utf-8")
        for r in csv.reader(io.StringIO(raw)):
            if len(r) == 2 and r[0][:2] == "20" and r[1] not in ("", "."):
                rows.append((r[0], float(r[1])))
    except Exception as exc:
        return None, None, f"{sid} 解析失败：{str(exc)[:100]}"

    fetched = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc) + timedelta(hours=8)
    return rows, fetched.strftime("%Y-%m-%d %H:%M"), err_msg


def _value_at_or_before(rows: list[tuple[str, float]], day: str) -> tuple[str, float] | None:
    best = None
    for d, v in rows:
        if d <= day:
            best = (d, v)
        else:
            break
    return best


def summarize_series(sid: str, rows: list[tuple[str, float]], fetched: str) -> dict[str, Any]:
    name, unit, freq, tf = SERIES.get(sid, (sid, "", "D", "level"))
    if not rows:
        return {"id": sid, "name": name, "error": "无数据"}
    if tf == "yoy":
        last_d, last_v = rows[-1]
        y = int(last_d[:4]) - 1
        prev = _value_at_or_before(rows, f"{y}{last_d[4:]}")
        if not prev:
            return {"id": sid, "name": name, "error": "不足一年数据"}
        val = (last_v / prev[1] - 1) * 100
        prior_val = None
        if len(rows) >= 2:
            prior_d = rows[-2][0]
            prev2 = _value_at_or_before(rows, f"{int(prior_d[:4]) - 1}{prior_d[4:]}")
            if prev2:
                prior_val = (rows[-2][1] / prev2[1] - 1) * 100
        out: dict[str, Any] = {
            "value": round(val, 2),
            "prior": round(prior_val, 2) if prior_val is not None else None,
            "yoy_base": prev[0],
        }
        if prev[0][:7] != f"{y}{last_d[4:7]}":
            out["note"] = f"去年同月 {y}{last_d[4:7]} 缺失，基期用 {prev[0][:7]}（非严格同比）"
    else:
        last_d, last_v = rows[-1]
        d = datetime.strptime(last_d, "%Y-%m-%d").date()
        m1 = _value_at_or_before(rows, (d - timedelta(days=30)).isoformat())
        y1 = _value_at_or_before(rows, (d - timedelta(days=365)).isoformat())
        out = {
            "value": round(last_v, 3),
            "chg_1m": round(last_v - m1[1], 3) if m1 else None,
            "chg_1y": round(last_v - y1[1], 3) if y1 else None,
        }
    return {
        "id": sid,
        "name": name,
        "unit": unit,
        "freq": freq,
        "as_of": last_d,
        "fetched_bj": fetched,
        "source": f"FRED {sid}",
        **out,
    }


def fetch_macro_snapshot(ids: list[str] | None = None, refresh: bool = False) -> dict[str, Any]:
    target_ids = [x for x in (ids or list(SERIES)) if x in SERIES] or list(SERIES)
    results_by_id: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    with cf.ThreadPoolExecutor(max_workers=min(8, len(target_ids))) as pool:
        futs = {pool.submit(_fetch_series, sid, refresh): sid for sid in target_ids}
        for fut in cf.as_completed(futs):
            sid = futs[fut]
            try:
                rows, fetched, err = fut.result()
            except Exception as exc:
                rows, fetched, err = None, None, f"{sid} 获取异常：{str(exc)[:100]}"
            if err:
                errors.append(err)
            if rows and fetched:
                results_by_id[sid] = summarize_series(sid, rows, fetched)
            else:
                results_by_id[sid] = {"id": sid, "name": SERIES[sid][0], "error": "无数据"}

    items = [results_by_id[sid] for sid in target_ids]
    derived: dict[str, Any] = {}
    d10, d2 = results_by_id.get("DGS10") or {}, results_by_id.get("DGS2") or {}
    if "value" in d10 and "value" in d2:
        spread_bp = round((d10["value"] - d2["value"]) * 100)
        derived["spread_10y_2y_bp"] = spread_bp
        derived["curve_label"] = "正斜率（正常）" if spread_bp > 15 else ("平坦" if spread_bp >= -10 else "倒挂")

    return {
        "ok": any("value" in x for x in items),
        "kind": "macro_fred",
        "title": "美国宏观快照 · FRED 公开数据",
        "generated_bj": (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M"),
        "series": items,
        "derived": derived,
        "errors": errors,
        "source_note": "美联储圣路易斯分行 FRED 公开 CSV（免密钥，只读）",
    }


def format_macro_markdown(snap: dict[str, Any]) -> str:
    lines = [f"**美国宏观实时快照（FRED · {snap.get('generated_bj')} 北京取数）**\n"]
    for s in snap.get("series") or []:
        if "error" in s:
            lines.append(f"- **{s['name']}**：{s['error']}")
        elif "prior" in s:
            tail = f"（上期 `{s['prior']}%`）" if s.get("prior") is not None else ""
            note = f"；注：{s['note']}" if s.get("note") else ""
            lines.append(f"- **{s['name']}**：`{s['value']}%`{tail}（数据期 {s['as_of']}{note}）")
        else:
            u = "" if s.get("unit") == "指数" else s.get("unit", "")
            chg1m = s.get("chg_1m")
            if chg1m is None:
                c1m = "—"
            elif s["id"] == "UNRATE":
                c1m = f"{chg1m:+.1f} 个百分点"
            elif s.get("unit") == "%":
                c1m = f"{chg1m * 100:+.0f}bp"
            else:
                c1m = f"{chg1m:+.2f}"
            lines.append(f"- **{s['name']}**：`{s['value']}{u}`（近 1 月 {c1m}，数据日 {s['as_of']}）")
    derived = snap.get("derived") or {}
    if "spread_10y_2y_bp" in derived:
        lines.append(f"- **10Y−2Y 收益率曲线利差**：`{derived['spread_10y_2y_bp']:+d}bp`（{derived.get('curve_label', '')}）")
    if snap.get("errors"):
        lines.append("\n> 数据提示：" + "；".join(snap["errors"]))
    lines.append("\n> 数据源：FRED 公开 CSV，仅为宏观数据复盘，不构成投资建议。")
    return "\n".join(lines)
