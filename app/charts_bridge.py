"""Service bridge integrating deterministic A-share review, stock card, and crypto card engines."""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import core
import wealth_day

CHARTS_DIR = Path(__file__).resolve().parent / "charts"
_RUN_LOCK = threading.Lock()

CRYPTO_ALIASES: dict[str, str] = {
    "比特币": "BTC", "大饼": "BTC", "BTC": "BTC", "BTCUSDT": "BTC",
    "以太坊": "ETH", "以太": "ETH", "ETH": "ETH", "ETHUSDT": "ETH",
    "SOL": "SOL", "SOLANA": "SOL", "索拉纳": "SOL",
    "BNB": "BNB", "XRP": "XRP", "瑞波": "XRP",
    "DOGE": "DOGE", "狗狗币": "DOGE", "ADA": "ADA", "AVAX": "AVAX", "LINK": "LINK",
}

STOCK_ALIASES: list[tuple[str, str]] = [
    ("蔚来美股", "NIO.US"), ("蔚来港股", "9866.HK"), ("蔚来", "9866.HK"),
    ("多点数智", "2586.HK"), ("英伟达", "NVDA.US"), ("苹果", "AAPL.US"),
    ("微软", "MSFT.US"), ("特斯拉", "TSLA.US"), ("谷歌", "GOOGL.US"),
    ("亚马逊", "AMZN.US"), ("拼多多", "PDD.US"), ("台积电", "TSM.US"),
    ("博通", "AVGO.US"), ("腾讯", "700.HK"), ("阿里巴巴", "9988.HK"), ("阿里", "9988.HK"),
    ("美团", "3690.HK"), ("小米", "1810.HK"), ("泡泡玛特", "9992.HK"),
    ("小鹏", "9868.HK"), ("理想", "2015.HK"), ("贵州茅台", "600519.SH"), ("茅台", "600519.SH"),
    ("宁德时代", "300750.SZ"), ("比亚迪", "002594.SZ"), ("中芯国际", "981.HK"),
    ("中兴通讯", "000063.SZ"), ("寒武纪", "688256.SH"),
]

_A_SHARE_RE = re.compile(r"(?:A\s*股|大盘|沪深|两市|今天|今日|盘后).{0,6}复盘|复盘.{0,6}(?:A\s*股|大盘|沪深)", re.I)
_CHART_TRIGGER_RE = re.compile(r"研判|出图|画图|三剧本|同形态|四层|看看|分析|走势|趋势|支撑|压力|技术面|形态", re.I)
_TICKER_RE = re.compile(r"\b(\d{6}\.(?:SH|SZ)|\d{1,5}\.HK|[A-Z]{1,5}\.US)\b", re.I)


def chart_dirs() -> tuple[Path, Path]:
    base = Path(os.environ.get("WORKBENCH_CHART_DIR") or (core.DATA_DIR / "chart-tools"))
    out_dir = base / "out"
    cache_dir = base / "cache"
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    return out_dir, cache_dir


def safe_chart_image_path(name: str) -> Path | None:
    if not name or "/" in name or "\\" in name or ".." in name or Path(name).name != name:
        return None
    out_dir, _ = chart_dirs()
    resolved_dir = out_dir.resolve()
    target = (resolved_dir / name).resolve()
    if target.parent != resolved_dir or target.suffix.lower() != ".png" or not target.exists():
        return None
    return target


def detect_chart_intent(query: str) -> dict[str, Any] | None:
    text = (query or "").strip()
    if not text:
        return None
    if _A_SHARE_RE.search(text):
        date_m = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", text)
        return {"kind": "a_share", "symbol": "A_SHARE", "date": date_m.group(1) if date_m else None}

    up = text.upper()
    for alias, coin in CRYPTO_ALIASES.items():
        if alias.isascii():
            if re.search(rf"\b{re.escape(alias)}\b", up):
                return {"kind": "crypto", "symbol": coin}
        elif alias in text:
            return {"kind": "crypto", "symbol": coin}

    if _CHART_TRIGGER_RE.search(text):
        tm = _TICKER_RE.search(up)
        if tm:
            sym = tm.group(1).upper()
            if sym.endswith(".HK"):
                sym = sym[:-3].lstrip("0") + ".HK"
            return {"kind": "stock", "symbol": sym}
        for alias, sym in STOCK_ALIASES:
            if alias in text:
                return {"kind": "stock", "symbol": sym}
    return None


def _ensure_charts_imports():
    charts_str = str(CHARTS_DIR)
    if charts_str not in sys.path:
        sys.path.insert(0, charts_str)
    import common as C  # noqa: E402
    out_dir, cache_dir = chart_dirs()
    C.OUT_DIR = str(out_dir)
    C.CACHE_DIR = str(cache_dir)
    C.errors[:] = []
    return C


def _compact_stock_or_crypto_card(dd: dict[str, Any], kind: str) -> dict[str, Any]:
    price = dd.get("price") or {}
    sc = dd.get("scenarios") or {}
    hist = dd.get("history") or {}
    vol = dd.get("vol") or {}
    fund = dd.get("fund") or {}
    val = dd.get("valuation") or {}
    layers = [
        {"name": l.get("name"), "dir": l.get("dir"), "pos": l.get("pos"), "tone": l.get("tone")}
        for l in (dd.get("layers") or [])
    ]
    fwd = [
        {
            "h": f.get("h"),
            "up_pct": f.get("up_pct"),
            "med": f.get("med"),
            "up_ci": f.get("up_ci"),
            "ci_note": f.get("ci_note"),
            "base_up": (f.get("base_rate") or {}).get("up_pct"),
        }
        for f in (hist.get("fwd") or [])
    ]
    return {
        "kind": kind,
        "symbol": dd.get("symbol"),
        "name": dd.get("name"),
        "exchange": dd.get("exchange_cn") or dd.get("exchange"),
        "currency": dd.get("currency"),
        "date": dd.get("date"),
        "quote_time": dd.get("quote_time"),
        "price": {
            "last": price.get("last"),
            "chg_pct": price.get("chg_pct"),
            "ytd_drawdown": price.get("ytd_drawdown"),
            "dd_tag": price.get("dd_tag"),
            "high": price.get("high"),
            "low": price.get("low"),
        },
        "vol": {"ann20": vol.get("ann20"), "pctile_3y": vol.get("pctile_3y"), "tag": vol.get("tag")},
        "beta": dd.get("beta"),
        "valuation": {"pe": val.get("pe"), "tag": val.get("tag"), "pct_cheaper": val.get("pct_cheaper")},
        "reverse_pe": wealth_day.compute_reverse_pe(val.get("pe")) if kind == "stock" else None,
        "crypto": dd.get("crypto") if kind == "crypto" else None,
        "fund_summary": {
            "rev_yoy": (fund.get("latest") or {}).get("rev_yoy") if isinstance(fund.get("latest"), dict) else None,
            "gross_margin": (fund.get("latest") or {}).get("gm") if isinstance(fund.get("latest"), dict) else None,
        } if kind == "stock" else None,
        "layers": layers,
        "scenarios": {
            "n": sc.get("n"),
            "level": hist.get("level"),
            "low_sample": hist.get("low_sample"),
            "up": sc.get("up"),
            "base": sc.get("base"),
            "down": sc.get("down"),
            "up_target": sc.get("up_target"),
            "down_target": sc.get("down_target"),
            "up_ci": sc.get("up_ci"),
            "base_ci": sc.get("base_ci"),
            "down_ci": sc.get("down_ci"),
            "base_rate": sc.get("base_rate"),
            "regimes": sc.get("regimes"),
        } if sc else None,
        "levels_up": [{"price": x.get("price"), "dist_pct": x.get("dist_pct"), "label": (x.get("labels") or [""])[0]} for x in (dd.get("levels_up") or [])[:3]],
        "levels_down": [{"price": x.get("price"), "dist_pct": x.get("dist_pct"), "label": (x.get("labels") or [""])[0]} for x in (dd.get("levels_down") or [])[:3]],
        "stops": [{"price": x.get("price"), "dist_pct": x.get("dist_pct"), "label": (x.get("labels") or [""])[0]} for x in (dd.get("stops") or [])[:2]],
        "fwd": fwd,
        "news": [{"title": n.get("title"), "date": n.get("date")} for n in (dd.get("news") or [])[:5]],
    }


def _compact_a_share_card(dd: dict[str, Any]) -> dict[str, Any]:
    main = dd.get("main") or {}
    sc = main.get("scenarios") or {}
    br = dd.get("breadth") or {}
    lim = dd.get("limits") or {}
    to = dd.get("turnover") or {}
    auto = dd.get("auto") or {}
    return {
        "kind": "a_share",
        "symbol": "A_SHARE",
        "name": "A 股盘后复盘",
        "date": dd.get("date"),
        "tag": auto.get("tag") or "市场复盘",
        "headline": auto.get("headline") or "",
        "summary": auto.get("summary") or "",
        "indices": [
            {
                "name": x.get("name"),
                "close": x.get("close"),
                "chg_pct": x.get("chg_pct"),
                "shape": x.get("shape"),
                "layers": [l.get("dir_short") for l in (x.get("layers") or [])],
            }
            for x in (dd.get("indices") or [])
        ],
        "breadth": {"up": br.get("up"), "down": br.get("down"), "median_chg_pct": br.get("median_chg_pct"), "above_ma_pct": br.get("above_ma_pct")} if br else None,
        "limits": {"zt": lim.get("zt"), "zb": lim.get("zb"), "dt": lim.get("dt"), "fail_rate": lim.get("fail_rate")} if lim else None,
        "turnover": {"amount_trillion": round(to["amount"] / 1e12, 2) if to.get("amount") else None, "chg_pct": to.get("amount_chg_pct")} if to else None,
        "scenarios": {
            "n": sc.get("n"),
            "up": sc.get("up"),
            "base": sc.get("base"),
            "down": sc.get("down"),
            "up_target": sc.get("up_target"),
            "down_target": sc.get("down_target"),
        } if sc else None,
        "levels_up": [{"price": x.get("price"), "dist_pct": x.get("dist_pct"), "label": (x.get("labels") or [""])[0]} for x in (main.get("levels_up") or [])[:3]],
        "levels_down": [{"price": x.get("price"), "dist_pct": x.get("dist_pct"), "label": (x.get("labels") or [""])[0]} for x in (main.get("levels_down") or [])[:3]],
    }


def _try_render_png(template: str, ctx: dict[str, Any], name: str, out_dir: Path, cache_dir: Path) -> tuple[str | None, list[str]]:
    if str(os.environ.get("WORKBENCH_CHARTS_NO_PNG") or "").lower() in ("1", "true", "yes"):
        return None, []
    try:
        import render as R  # noqa: E402
        html_text = R.render_html(template, ctx)
        png_path = out_dir / f"{name}.png"
        html_path = cache_dir / f"{name}.html"
        probs = R.screenshot(html_text, str(png_path), width=860, html_path=str(html_path))
        return png_path.name if png_path.exists() else None, probs
    except Exception as exc:
        return None, [f"PNG 渲染跳过：{exc}"]


def run_chart_card(kind: str, symbol: str | None = None, date: str | None = None, render_png: bool = True) -> dict[str, Any]:
    kind = (kind or "").strip().lower()
    if kind not in ("stock", "crypto", "a_share"):
        raise ValueError("不支持的出图类型，请使用 stock / crypto / a_share")

    with _RUN_LOCK:
        t0 = time.time()
        C = _ensure_charts_imports()
        out_dir, cache_dir = chart_dirs()

        if kind == "crypto":
            import crypto_card as CC  # noqa: E402
            import stock_card as S  # noqa: E402
            coin = (symbol or "BTC").strip().upper().replace(".CRYPTO", "").replace("USDT", "")
            dd = CC.build(coin, closed_only=False)
            name = f"{dd['date']}-{dd['symbol']}研判"
            C.dump(dd, str(out_dir / f"{name}.json"))
            t1 = time.time()
            png_name, probs = _try_render_png("stock.html", CC.ctx(dd, {}), name, out_dir, cache_dir) if render_png else (None, [])
            brief_obj = S.brief(dd)
            card_data = _compact_stock_or_crypto_card(dd, "crypto")
            checks = probs
            title = f"{dd.get('name')} {dd.get('symbol')}"
        elif kind == "stock":
            import stock_card as S  # noqa: E402
            raw_sym = (symbol or "").strip().upper()
            if not raw_sym:
                raise ValueError("请提供带市场后缀的股票代码，例如 NVDA.US / 9866.HK / 600519.SH")
            if "." not in raw_sym:
                for alias, mapped in STOCK_ALIASES:
                    if alias == (symbol or "").strip():
                        raw_sym = mapped
                        break
            S.prefetch_many([raw_sym])
            dd = S.build(raw_sym, date)
            name = f"{dd['date']}-{dd['symbol']}研判"
            C.dump(dd, str(out_dir / f"{name}.json"))
            t1 = time.time()
            png_name, probs = _try_render_png("stock.html", S.ctx(dd, {}), name, out_dir, cache_dir) if render_png else (None, [])
            brief_obj = S.brief(dd)
            brief_obj["reverse_pe"] = wealth_day.compute_reverse_pe((dd.get("valuation") or {}).get("pe"))
            card_data = _compact_stock_or_crypto_card(dd, "stock")
            checks = probs + S.data_check(dd)
            title = f"{dd.get('name')} {dd.get('symbol')}"
        else:
            import a_share_review as AR  # noqa: E402
            dd = AR.build(date, no_backfill=True)
            name = f"{dd['date']}-A股复盘"
            C.dump(dd, str(out_dir / f"{name}.json"))
            t1 = time.time()
            png_name, probs = _try_render_png("a_share.html", AR.ctx(dd, None), name, out_dir, cache_dir) if render_png else (None, [])
            brief_obj = AR.brief(dd)
            card_data = _compact_a_share_card(dd)
            checks = probs + AR.data_check(dd)
            title = f"{dd.get('date')} A 股复盘"

        return {
            "ok": True,
            "kind": kind,
            "symbol": dd.get("symbol") or "A_SHARE",
            "title": title,
            "date": dd.get("date"),
            "seconds": {"data": round(t1 - t0, 2), "render": round(time.time() - t1, 2)},
            "image_name": png_name,
            "image_url": f"/api/charts/image?name={quote(png_name)}" if png_name else None,
            "check": checks,
            "errors": list(dd.get("errors") or []),
            "brief": brief_obj,
            "card_data": card_data,
        }


def list_recent_cards(limit: int = 12) -> list[dict[str, Any]]:
    out_dir, _ = chart_dirs()
    items = []
    for path in sorted(out_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]:
        try:
            dd = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        png = path.with_suffix(".png")
        tool = dd.get("tool") or ("a_share_review" if "A股复盘" in path.name else "stock_card")
        kind = "crypto" if tool == "crypto_card" else ("a_share" if tool == "a_share_review" else "stock")
        items.append({
            "kind": kind,
            "symbol": dd.get("symbol") or "A_SHARE",
            "title": f"{dd.get('name') or 'A 股复盘'} {dd.get('symbol') or dd.get('date') or ''}".strip(),
            "date": dd.get("date"),
            "generated_at": dd.get("generated_at"),
            "image_url": f"/api/charts/image?name={quote(png.name)}" if png.exists() else None,
        })
    return items
