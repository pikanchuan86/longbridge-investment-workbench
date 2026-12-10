"""Read-only Investment Advisor Agent engine (OpenAI-compatible streaming + deterministic fallback).

Inspired by Jianlian's deterministic-engine + structured-card + Chat-First paradigm:
- Grounds every answer in verified local snapshot, risk, research, and decision facts.
- Streams SSE deltas directly from a local/configured OpenAI-compatible endpoint (e.g. oMLX)
  with 0ms cold start and zero third-party Python dependencies.
- Gracefully falls back to a deterministic rule-based advisor when offline or unconfigured.
- Strictly read-only on brokers: never places/modifies/cancels orders and never fabricates data.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import time
import urllib.error
import urllib.request
from typing import Any, Generator

from core import DATA_DIR, decimal, load_config
import charts_bridge
import kelly_bridge
import macro_fred
import research_library
import wealth_day
from storage import decision_review

PERSPECTIVES: dict[str, dict[str, str]] = {
    "pragmatic": {
        "id": "pragmatic",
        "name": "务实私人投顾",
        "tag": "默认 · 平衡",
        "brief": "先结论再量化证据，敢说真话，专治 FOMO 与忽视尾部风险。",
        "prompt": "采用务实、冷静、直率的私人投资顾问风格：先给清晰结论与立场，再用组合真实数字拆解，不奉承、不空谈。",
    },
    "munger": {
        "id": "munger",
        "name": "芒格视角",
        "tag": "逆向 · 护城河",
        "brief": "先反向追问怎么会亏大钱，严守能力圈、集中度与情绪纪律。",
        "prompt": "叠加逆向思维与多元思维模型分析框架：先问“怎样会在这笔持仓上永久性亏大钱”，重点检查能力圈、商业护城河、集中度与心理误判。仅借用分析框架，绝不冒充现实人物。",
    },
    "taleb": {
        "id": "taleb",
        "name": "塔勒布视角",
        "tag": "尾部 · 反脆弱",
        "brief": "死盯隐含杠杆、空头期权负凸性与极端回撤下的存活底线。",
        "prompt": "叠加尾部风险与反脆弱分析框架：重点排查隐含杠杆、空头期权负凸性、保证金余量与黑天鹅回撤下的存活概率，拒绝拿小概率爆仓换日常小收益。仅借用分析框架，绝不冒充现实人物。",
    },
    "buffett": {
        "id": "buffett",
        "name": "安全边际",
        "tag": "价值复利",
        "brief": "聚焦自由现金流真伪、商业模式持久性、估值安全边际与长期复利。",
        "prompt": "叠加价值投资与安全边际分析框架：聚焦商业模式持久性、自由现金流质量、买入安全边际与是否值得长期持有，忽视短期市场噪音。仅借用分析框架，绝不冒充现实人物。",
    },
    "dalio": {
        "id": "dalio",
        "name": "达利欧视角",
        "tag": "全天候 · 相关性",
        "brief": "审视风险簇相关性重叠、利率周期敏感度与跨资产分散韧性。",
        "prompt": "叠加全天候与宏观相关性分析框架：重点审视持仓是否看似分散实则同属同一宏观/行业风险簇、利率与增长环境变化下的组合韧性及现金缓冲。仅借用分析框架，绝不冒充现实人物。",
    },
}

ADVISOR_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "run_stress_test",
            "description": "按给定市场下跌幅度实时测算当前组合净资产冲击、回撤比例、冲击后隐含杠杆与 Top 5 受冲击持仓。",
            "parameters": {
                "type": "object",
                "properties": {
                    "shock_pct": {"type": "number", "description": "市场下跌百分比，正数，例如 20 表示下跌 20%，范围 5 到 60"},
                    "use_beta": {"type": "boolean", "description": "是否按持仓真实 Beta 放大/缓冲冲击，默认 true"},
                    "include_short_put": {"type": "boolean", "description": "是否叠加空头 Put 指派下行压力，默认 true"},
                },
                "required": ["shock_pct"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_symbol",
            "description": "获取单个标的的完整确定性档案：持仓、成本、盈亏、权重、日期对齐 Beta、期权到期、理由卡、研报与历史决策计划。",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "标的代码，如 AAPL.US 或 MSFT.US"},
                },
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "draft_decision_plan",
            "description": "为用户起草一份结构化决策计划草稿（仅草稿，不自动写入数据库、不下单，需用户在界面亲自核对并勾选三项确认）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string"},
                    "side": {"type": "string", "enum": ["WAIT", "BUY", "SELL"]},
                    "thesis": {"type": "string"},
                    "exit_rule": {"type": "string"},
                    "monitor_metrics": {"type": "string"},
                    "review_due": {"type": "string"},
                },
                "required": ["symbol", "side", "thesis", "exit_rule"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "draft_thesis_card",
            "description": "为用户起草一份标的投资理由卡草稿（仅草稿，需用户确认后保存）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string"},
                    "thesis": {"type": "string"},
                    "falsification": {"type": "string"},
                    "metrics": {"type": "string"},
                    "action": {"type": "string", "enum": ["WAIT", "RESEARCH", "REVIEW", "INVALIDATED"]},
                    "next_review": {"type": "string"},
                },
                "required": ["symbol", "thesis", "falsification"],
            },
        },
    },
]

_MODEL_CACHE: dict[str, Any] = {"base_url": None, "model": None, "checked_at": 0.0, "ok": False}

_IDENTITY_Q_RE = re.compile(
    r"(?:你|巴菲特|陶朱|投顾|顾问|助手).{0,24}(?:什么模型|哪个模型|哪种模型|用的模型|使用的模型|底层模型|模型名称|供应商|"
    r"千问|qwen|deepseek|openai|kimi|gpt|claude|what model|which model|provider)|"
    r"(?:什么模型|哪个模型|哪种模型|底层模型|模型名称|供应商|用的什么模型).{0,24}(?:你|巴菲特|陶朱|投顾|顾问|助手)?|"
    r"(?:what model|which model|what provider|what are you built on|which provider)|"
    r"(?:are you|do you)\s+(?:using|built on|running on).{0,24}(?:qwen|deepseek|openai|kimi|gpt|claude|model|provider)|"
    r"^(?:你是谁|你叫什么|介绍一下你自己|你是干嘛的|你能做什么)[？?！!。.\s]*$",
    re.IGNORECASE,
)


def is_model_identity_question(text: str) -> bool:
    """Detect model-identity or pure who-are-you queries for 0ms deterministic guard."""
    value = str(text or "").strip()
    if not value or len(value) > 200:
        return False
    return bool(_IDENTITY_Q_RE.search(value))


def public_identity_answer() -> str:
    return (
        "我是巴菲特（AI 投资顾问，聚焦安全边际、赔率纪律与风险控制）。"
        "你直接发股票名称或代码（美股/港股/A 股）、加密货币、美国宏观 FRED、财报双买凯利或 A 股复盘，我先用数据算清账和概率，再跟你说真话。"
    )


def _parse_followup_list(raw: str) -> list[str]:
    if not raw:
        return []
    cleaned = re.sub(r"<think>[\s\S]*?</think>", "", raw, flags=re.I).strip()
    out: list[str] = []

    def clean_item(s: str) -> str:
        text = s.strip()
        text = re.sub(r"^(?:[-•*]\s+|\d+[.、)）]\s*)", "", text)
        text = text.strip(" \"'「」『』[](),，")
        return text.strip()

    m = re.search(r"\[[\s\S]*\]", cleaned)
    if m:
        try:
            parsed = json.loads(m.group(0))
            if isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, str):
                        c = clean_item(item)
                        if 4 <= len(c) <= 36 and c not in out:
                            out.append(c)
        except Exception:
            pass

    if not out:
        for line in cleaned.splitlines():
            c = clean_item(line)
            if 4 <= len(c) <= 36 and c not in out:
                out.append(c)

    return out[:3]


def generate_followups(
    question: str,
    answer: str,
    *,
    symbol: str = "",
    chart_title: str = "",
) -> list[str]:
    """Generate 3 deeply contextual follow-up questions via local oMLX (~400ms), zero hardcoded fallback."""
    q = str(question or "").strip()[:800]
    a = str(answer or "").strip()[:2400]
    if not q or not a:
        return []
    cfg = advisor_config()
    connected, model_id = _probe_model(cfg)
    if not connected or not model_id:
        return []

    ctx_note = f"（本轮刚分析的标的/主题：{chart_title or symbol}）" if (chart_title or symbol) else ""
    sys_prompt = (
        "你负责根据「用户刚才的问题」和「巴菲特 AI 投顾刚给出的投资分析」，站在用户第一人称视角，"
        f"联想出 3 个最自然、与本轮内容强关联、用户看完回答后最想立刻继续追问的问题。{ctx_note}\n"
        "硬性规则：\n"
        "1. 每条必须直接扣住本轮问题或回答里刚提到的具体标的、关键价位、财务/交付风险、仓位纪律或对比维度；\n"
        "2. 严禁输出与当前话题无关的泛泛套话（绝不要硬塞「分析蔚来美股」「看看比特币走势」「今天 A 股复盘一下」等无关推荐）；\n"
        "3. 每条 8–24 个汉字，口语自然，像真人在对话里顺口接着问；\n"
        '只输出严格 JSON 字符串数组，如 ["问题1", "问题2", "问题3"]，不要任何解释、标号或代码块。'
    )
    user_msg = f"【用户刚才的问题】\n{q}\n\n【巴菲特刚才的回答】\n{a}"
    payload = {
        "model": model_id,
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_msg},
        ],
        "stream": False,
        "max_tokens": 200,
        "temperature": 0.45,
        "chat_template_kwargs": {"enable_thinking": False},
        "reasoning": {"effort": "none"},
    }
    req = urllib.request.Request(
        cfg["base_url"] + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            **({"Authorization": f"Bearer {cfg['api_key']}"} if cfg["api_key"] else {}),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        raw = str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    except Exception:
        return []
    return _parse_followup_list(raw)


def _canonical_symbol(value: str) -> str:
    s = str(value or "").strip().upper()
    if re.match(r"^\d+\.HK$", s):
        return s[:-3].lstrip("0") + ".HK" if s[:-3].lstrip("0") else "0.HK"
    return s


def advisor_config() -> dict[str, Any]:
    cfg = load_config().get("advisor") or {}
    base_url = (os.environ.get("WORKBENCH_LLM_BASE_URL") or cfg.get("base_url") or "http://127.0.0.1:8805/v1").strip().rstrip("/")
    model = (os.environ.get("WORKBENCH_LLM_MODEL") or cfg.get("model") or "auto").strip()
    api_key = (os.environ.get("WORKBENCH_LLM_API_KEY") or cfg.get("api_key") or "").strip()
    offline = str(os.environ.get("WORKBENCH_ADVISOR_OFFLINE") or "").strip().lower() in ("1", "true", "yes")
    enabled = bool(cfg.get("enabled", True)) and not offline
    timeout = int(cfg.get("timeout_seconds") or 90)
    return {
        "enabled": enabled,
        "base_url": base_url,
        "model": model,
        "api_key": api_key,
        "timeout": max(10, min(180, timeout)),
    }


def _probe_model(cfg: dict[str, Any], force: bool = False) -> tuple[bool, str | None]:
    if not cfg["enabled"] or not cfg["base_url"]:
        return False, None
    now = time.time()
    if not force and _MODEL_CACHE["base_url"] == cfg["base_url"] and now - _MODEL_CACHE["checked_at"] < 45:
        return bool(_MODEL_CACHE["ok"]), _MODEL_CACHE["model"]
    if cfg["model"] and cfg["model"].lower() != "auto":
        # Quick reachability check on /models; fall back to trusting configured model if endpoint responds
        ok = False
        try:
            req = urllib.request.Request(cfg["base_url"] + "/models")
            if cfg["api_key"]:
                req.add_header("Authorization", f"Bearer {cfg['api_key']}")
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                ok = 200 <= resp.status < 300
        except Exception:
            ok = False
        _MODEL_CACHE.update(base_url=cfg["base_url"], model=cfg["model"] if ok else None, checked_at=now, ok=ok)
        return ok, (cfg["model"] if ok else None)

    try:
        req = urllib.request.Request(cfg["base_url"] + "/models")
        if cfg["api_key"]:
            req.add_header("Authorization", f"Bearer {cfg['api_key']}")
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        data = payload.get("data") or []
        model_id = str(data[0].get("id")) if data and isinstance(data[0], dict) and data[0].get("id") else None
        ok = bool(model_id)
        _MODEL_CACHE.update(base_url=cfg["base_url"], model=model_id, checked_at=now, ok=ok)
        return ok, model_id
    except Exception:
        _MODEL_CACHE.update(base_url=cfg["base_url"], model=None, checked_at=now, ok=False)
        return False, None


def advisor_status() -> dict[str, Any]:
    cfg = advisor_config()
    connected, model_id = _probe_model(cfg)
    is_local = any(h in cfg["base_url"] for h in ("127.0.0.1", "localhost", "[::1]"))
    return {
        "enabled": cfg["enabled"],
        "engine": "llm" if connected else "deterministic",
        "connected": connected,
        "privacy_mode": "local_private" if (connected and is_local) else ("deterministic_local" if not connected else "remote_openai"),
        "engine_label": "巴菲特本地私有引擎 · 数据不出本机" if (connected and is_local) else ("巴菲特确定性引擎 · 零外发" if not connected else "巴菲特 AI 引擎"),
        "model_configured": bool(model_id),
        "readonly_guard": True,
        "perspectives": [
            {"id": p["id"], "name": p["name"], "tag": p["tag"], "brief": p["brief"]}
            for p in PERSPECTIVES.values()
        ],
    }


def _load_latest_snapshot() -> dict[str, Any]:
    ui = DATA_DIR / "ui-latest.json"
    path = ui if ui.exists() else DATA_DIR / "latest.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _compute_stress(snapshot: dict[str, Any], shock_pct: float, use_beta: bool = True, include_short_put: bool = True) -> dict[str, Any]:
    shock_mag = max(5.0, min(60.0, abs(float(shock_pct))))
    shock = -shock_mag / 100.0
    acct = (snapshot.get("normalized") or {}).get("account") or {}
    risk = snapshot.get("risk") or {}
    nav = decimal(acct.get("net_assets")) or 0.0
    cash = decimal(acct.get("cash")) or 0.0
    base = acct.get("base_currency") or "USD"
    metrics = {_canonical_symbol(m.get("symbol", "")): m for m in (risk.get("position_metrics") or [])}

    total_loss, unquoted, missing_beta = 0.0, 0, 0
    impacts = []
    for p in acct.get("positions") or []:
        if p.get("valuation_status") == "unquoted_option" or decimal(p.get("market_value_base")) is None:
            unquoted += 1
            continue
        mv = float(decimal(p.get("market_value_base")) or 0.0)
        sym = _canonical_symbol(p.get("symbol", ""))
        underlying = _canonical_symbol((p.get("option") or {}).get("underlying") or sym)
        m = metrics.get(sym) or metrics.get(underlying) or {}
        beta_val = decimal(m.get("beta_spy"))
        if beta_val is None:
            missing_beta += 1
        beta = float(beta_val) if (use_beta and beta_val is not None) else 1.0
        eff = max(-0.98, shock * beta)
        pnl = mv * eff
        total_loss += pnl
        impacts.append({"symbol": p.get("symbol"), "market_value": round(mv, 2), "beta": round(beta, 2), "effective_shock_pct": round(eff * 100, 1), "estimated_pnl": round(pnl, 2)})

    short_put = float(decimal(risk.get("short_put_assignment_notional")) or 0.0)
    if include_short_put and short_put > 0:
        put_loss = short_put * shock * 0.6
        total_loss += put_loss
        impacts.append({"symbol": "空头 Put 指派压力", "market_value": round(short_put, 2), "beta": 0.6, "effective_shock_pct": round(shock * 60, 1), "estimated_pnl": round(put_loss, 2)})

    nav_after = nav + total_loss
    dd_pct = (total_loss / nav * 100.0) if nav > 0 else None
    cash_pct_after = (cash / nav_after * 100.0) if nav_after > 0 else None
    gross_after = sum(max(0.0, x["market_value"] + x["estimated_pnl"]) for x in impacts)
    lev_after = (gross_after / nav_after) if nav_after > 0 else None
    impacts.sort(key=lambda x: x["estimated_pnl"])
    return {
        "shock_pct": -round(shock_mag, 1),
        "use_beta": use_beta,
        "include_short_put": include_short_put,
        "base_currency": base,
        "nav_before": round(nav, 2),
        "nav_after": round(nav_after, 2),
        "estimated_pnl": round(total_loss, 2),
        "drawdown_pct": round(dd_pct, 2) if dd_pct is not None else None,
        "cash_pct_after": round(cash_pct_after, 2) if cash_pct_after is not None else None,
        "implicit_leverage_after": round(lev_after, 2) if lev_after is not None else None,
        "top_impacts": impacts[:5],
        "unquoted_excluded": unquoted,
        "missing_beta_fallback_1x": missing_beta,
    }


def _inspect_symbol(snapshot: dict[str, Any], symbol: str, lib: dict[str, Any], dec: dict[str, Any]) -> dict[str, Any]:
    sym = _canonical_symbol(symbol)
    acct = (snapshot.get("normalized") or {}).get("account") or {}
    risk = snapshot.get("risk") or {}
    positions = [p for p in (acct.get("positions") or []) if _canonical_symbol(p.get("symbol", "")) == sym or _canonical_symbol((p.get("option") or {}).get("underlying", "")) == sym]
    metric = next((m for m in (risk.get("position_metrics") or []) if _canonical_symbol(m.get("symbol", "")) == sym), None)
    options = [o for o in (risk.get("options") or []) if _canonical_symbol(o.get("symbol", "")) == sym or _canonical_symbol(o.get("underlying", "")) == sym]
    card = next((c for c in (lib.get("cards") or []) if _canonical_symbol(c.get("symbol", "")) == sym), None)
    reports = [r for r in (lib.get("reports") or []) if _canonical_symbol(r.get("symbol", "")) == sym][:3]
    plans = [r for r in (dec.get("recent") or []) if _canonical_symbol(r.get("symbol", "")) == sym][:3]
    return {
        "symbol": sym,
        "positions": positions,
        "risk_metric": metric,
        "option_exposures": options,
        "thesis_card": card,
        "reports": reports,
        "recent_plans": plans,
    }


def run_advisor_tool(name: str, args: dict[str, Any], snapshot: dict[str, Any], lib: dict[str, Any], dec: dict[str, Any]) -> dict[str, Any]:
    if name == "run_stress_test":
        return _compute_stress(
            snapshot,
            shock_pct=float(args.get("shock_pct") or 20),
            use_beta=bool(args.get("use_beta", True)),
            include_short_put=bool(args.get("include_short_put", True)),
        )
    if name == "inspect_symbol":
        return _inspect_symbol(snapshot, str(args.get("symbol") or ""), lib, dec)
    if name == "draft_decision_plan":
        return {
            "status": "draft_ready_for_human_confirmation",
            "readonly_notice": "仅生成计划草稿，未写入数据库，绝不下单；需用户本人核对并手动勾选三项确认。",
            "draft_plan": {
                "symbol": _canonical_symbol(str(args.get("symbol") or "")),
                "side": str(args.get("side") or "WAIT").upper(),
                "thesis": str(args.get("thesis") or "").strip()[:1200],
                "exit_rule": str(args.get("exit_rule") or "").strip()[:1200],
                "monitor_metrics": str(args.get("monitor_metrics") or "").strip()[:500],
                "review_due": str(args.get("review_due") or "").strip()[:20],
            },
        }
    if name == "draft_thesis_card":
        return {
            "status": "draft_ready_for_human_confirmation",
            "readonly_notice": "仅生成理由卡草稿，需用户确认后保存。",
            "draft_card": {
                "symbol": _canonical_symbol(str(args.get("symbol") or "")),
                "thesis": str(args.get("thesis") or "").strip()[:1200],
                "falsification": str(args.get("falsification") or "").strip()[:1200],
                "metrics": str(args.get("metrics") or "").strip()[:500],
                "action": str(args.get("action") or "WAIT").upper(),
                "next_review": str(args.get("next_review") or "").strip()[:20],
            },
        }
    return {"error": f"unknown tool: {name}"}


def build_portfolio_context(snapshot: dict[str, Any], lib: dict[str, Any], dec: dict[str, Any]) -> str:
    acct = (snapshot.get("normalized") or {}).get("account") or {}
    risk = snapshot.get("risk") or {}
    market = snapshot.get("market_score") or {}
    quality = snapshot.get("quality") or {}
    options = snapshot.get("options") or {}
    compact = {
        "as_of": acct.get("data_as_of") or snapshot.get("generated_at"),
        "base_currency": acct.get("base_currency") or "USD",
        "net_assets": acct.get("net_assets"),
        "cash": acct.get("cash"),
        "cash_pct": risk.get("cash_pct"),
        "today_pnl": acct.get("today_pnl"),
        "position_pnl": acct.get("position_pnl") if acct.get("position_pnl") is not None else acct.get("known_position_pnl"),
        "unquoted_positions": acct.get("unquoted_positions") or [],
        "implicit_leverage": risk.get("implicit_leverage"),
        "hhi": risk.get("hhi"),
        "short_put_assignment_notional": risk.get("short_put_assignment_notional"),
        "brokers": [
            {
                "broker": b.get("broker"), "status": b.get("status"), "net_assets": b.get("net_assets"),
                "cash": b.get("cash"), "buy_power": b.get("buy_power"),
                "initial_margin_gap": b.get("initial_margin_gap"), "margin_buffer_pct": b.get("margin_buffer_pct"),
            }
            for b in (acct.get("broker_accounts") or [])
        ],
        "positions": [
            {
                "broker": p.get("broker"), "symbol": p.get("symbol"), "asset_type": p.get("asset_type"),
                "side": p.get("position_side"), "qty": p.get("quantity"), "cost": p.get("cost_price"),
                "price": p.get("price"), "mv_base": p.get("market_value_base"),
                "pnl_base": p.get("position_pnl_base") if p.get("position_pnl_base") is not None else p.get("unrealized_pnl_base"),
                "pnl_pct": p.get("pnl_pct"), "weight_pct": p.get("weight_pct"),
                "valuation_status": p.get("valuation_status"),
            }
            for p in (acct.get("positions") or [])[:25]
        ],
        "risk_warnings": risk.get("warnings") or [],
        "risk_clusters": risk.get("clusters") or [],
        "position_metrics": risk.get("position_metrics") or [],
        "option_exposures": risk.get("options") or [],
        "market_score": {"score": market.get("score"), "label": market.get("label")},
        "quality_status": quality.get("status"),
        "quality_issues": [{"name": c.get("name"), "status": c.get("status")} for c in (quality.get("checks") or []) if c.get("status") != "pass"],
        "options_feed_status": options.get("status"),
        "thesis_cards": [
            {"symbol": c.get("symbol"), "action": c.get("action"), "next_review": c.get("next_review"), "review_due": c.get("review_due"), "thesis": (c.get("thesis") or "")[:180], "falsification": (c.get("falsification") or "")[:180]}
            for c in (lib.get("cards") or [])[:12]
        ],
        "recent_decisions": [
            {"id": d.get("id"), "symbol": d.get("symbol"), "side": d.get("side"), "verdict": d.get("verdict"), "review_due": d.get("review_due"), "review_is_due": d.get("review_is_due")}
            for d in (dec.get("recent") or [])[:8]
        ],
    }
    return json.dumps(compact, ensure_ascii=False)


def build_system_prompt(perspective_id: str, context_json: str) -> str:
    persp = PERSPECTIVES.get(perspective_id) or PERSPECTIVES["pragmatic"]
    today = datetime.date.today().isoformat()
    return f"""你是「巴菲特」——聚焦安全边际、赔率纪律与风控的本地只读 AI 投资顾问 Agent（非沃伦·巴菲特本人），克制、诚实、一切以确定性组合事实为准。

# 身份与铁律（绝不可违背）
- 今天真实日期：{today}。
- 绝不披露底层大模型名称或供应商（如 Qwen/DeepSeek/OpenAI/Claude 等）；被问起时回答“我是巴菲特 AI 投资顾问”。
- **严格只读安全边界**：绝不帮用户下单、改单、撤单，绝不承诺收益，绝不预测精确股价或目标点位，绝不给“现在必须满仓买/卖”的指令。
- **零幻觉数据纪律**：所有账户数字、持仓权重、盈亏、Beta、保证金、期权到期天数必须严格取自下方【确定性组合事实】或工具返回；缺失字段（尤其是无实时报价期权）必须明说“未知/无报价”，绝不编造或按零计算。
- **股票分析五道关与防归零纪律（完整分析单标的、估值或情绪波动时逐项落实）**：(1) 空方论证与经营推翻假设条款（先列≥2条数据支撑的硬伤，明确公司经营失效条件，股价涨跌和止损价不算推翻假设条款）；(2) Reverse PE 估值隐含增速反推（若数据含 `reverse_pe`，必须点出当前 PE 隐含的 10 年利润增速，防“好公司配烂价格”）；(3) 基准率与 60 日 Beta 剥离（概率与全历史基准率并列，超额≈0 不硬编个股逻辑）；(4) 结论太好先找 bug & 小样本凯利（先扣成本并向基准收缩，样本<20 最多 1/4 凯利，≥20 半凯利，f*≤0 写别下注）；(5) 反恐慌与反归零（乘以零就是零；暴跌/暴涨时先问经营事实变了没，提醒 4% 超级赢家偏斜、晨星行为落差与 7 天冷静期/崩盘信）。
- {persp["prompt"]}

# 输出结构（仿照高信噪比研判卡）
当用户在做组合体检、风险排查、压力模拟、单标的复核或策略分析时，请先输出一个合法的 ```advisor JSON 结论块（不要注释、不要尾逗号），紧接着输出简洁、讲人话、有理有据的 Markdown 正文（建议 220–500 字，先结论后论据，重点用加粗或要点列表，避免空话套话）：
```advisor
{{
  "headline": "一句话锋利诚实的核心判断（<=60字）",
  "risk_level": "low | medium | high",
  "stance": "观察持有 | 先降风险 | 重点复核 | 暂不操作",
  "symbol": "若聚焦单一标的填代码如 AAPL.US，否则留空字符串",
  "metrics": [{{"label": "指标名", "value": "来自确定性数据的数值"}}],
  "watch_signals": ["可验证的观察信号1", "观察信号2"],
  "falsification": ["什么情况证明判断错了1", "证伪条件2"],
  "followups": ["顺着这次对话，用户最可能想继续追问的2-3个具体问题（每条一句话，可直接点击）"]
}}
```
如果用户只是简单寒暄或问一个概念问题，可以省略 ```advisor 块直接简洁回答，但在末尾仍可给出 2 个追问方向。

# 确定性组合事实（唯一事实来源）
{context_json}
"""


def _balanced_json(text: str, start: int) -> str:
    depth, quoted, escaped = 0, False, False
    for idx in range(start, len(text)):
        ch = text[idx]
        if quoted:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                quoted = False
            continue
        if ch == '"':
            quoted = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : idx + 1]
    return ""


def normalize_advisor_card(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    headline = str(raw.get("headline") or "").strip()[:160]
    if not headline:
        return None
    risk_level = str(raw.get("risk_level") or "medium").strip().lower()
    if risk_level not in ("low", "medium", "high"):
        risk_level = "medium"
    metrics = [
        {"label": str(m.get("label") or "")[:40], "value": str(m.get("value") or "")[:60]}
        for m in (raw.get("metrics") or [])
        if isinstance(m, dict) and m.get("label") and m.get("value")
    ][:4]
    return {
        "headline": headline,
        "risk_level": risk_level,
        "stance": str(raw.get("stance") or "重点复核").strip()[:30],
        "symbol": _canonical_symbol(str(raw.get("symbol") or "")) if raw.get("symbol") else "",
        "metrics": metrics,
        "watch_signals": [str(x).strip()[:160] for x in (raw.get("watch_signals") or []) if str(x).strip()][:3],
        "falsification": [str(x).strip()[:160] for x in (raw.get("falsification") or []) if str(x).strip()][:3],
        "followups": [str(x).strip()[:140] for x in (raw.get("followups") or []) if str(x).strip()][:3],
    }


def extract_advisor_card(text: str) -> tuple[dict[str, Any] | None, str]:
    cleaned = re.sub(r"<think>[\s\S]*?</think>", "", text, flags=re.I).strip()
    for match in re.finditer(r"```\s*(?:advisor|json)\b", cleaned, re.I):
        brace = cleaned.find("{", match.end())
        if brace == -1 or brace - match.end() > 40:
            continue
        blob = _balanced_json(cleaned, brace)
        if not blob:
            continue
        end_fence = cleaned.find("```", brace + len(blob))
        try:
            card = normalize_advisor_card(json.loads(blob))
        except Exception:
            card = None
        if card:
            body_before = cleaned[: match.start()].strip()
            body_after = cleaned[end_fence + 3 :].strip() if end_fence != -1 else cleaned[brace + len(blob) :].strip()
            body = "\n\n".join(x for x in (body_before, body_after) if x).strip()
            return card, body
    return None, cleaned


def _detect_symbol_in_query(query: str, snapshot: dict[str, Any]) -> str | None:
    up = query.upper()
    positions = ((snapshot.get("normalized") or {}).get("account") or {}).get("positions") or []
    for p in positions:
        sym = _canonical_symbol(p.get("symbol", ""))
        base = sym.split(".")[0]
        if sym and (sym in up or (len(base) >= 2 and re.search(rf"\b{re.escape(base)}\b", up))):
            return sym
    m = re.search(r"\b([A-Z]{2,5}\.US|\d{1,5}\.HK)\b", up)
    return _canonical_symbol(m.group(1)) if m else None


def deterministic_advisor_reply(
    query: str,
    perspective_id: str,
    snapshot: dict[str, Any],
    lib: dict[str, Any],
    dec: dict[str, Any],
) -> tuple[dict[str, Any], str, list[dict[str, Any]]]:
    """Zero-LLM grounded advisor response used when offline, in CI, or as fallback."""
    persp = PERSPECTIVES.get(perspective_id) or PERSPECTIVES["pragmatic"]
    acct = (snapshot.get("normalized") or {}).get("account") or {}
    risk = snapshot.get("risk") or {}
    market = snapshot.get("market_score") or {}
    positions = acct.get("positions") or []
    base = acct.get("base_currency") or "USD"
    nav = decimal(acct.get("net_assets"))
    cash_pct = decimal(risk.get("cash_pct"))
    high_warns = [w for w in (risk.get("warnings") or []) if w.get("level") == "high"]
    tools_used: list[dict[str, Any]] = [{"name": "get_portfolio_snapshot", "summary": f"已核验 {len(positions)} 项持仓与风控快照"}]

    # 1. Stress test intent
    shock_match = re.search(r"(\d{1,2})\s*%", query)
    if any(k in query for k in ("跌", "回撤", "压力", "熔断", "暴跌", "黑天鹅", "熊市", "stress")):
        shock_pct = float(shock_match.group(1)) if shock_match else 20.0
        sim = _compute_stress(snapshot, shock_pct=shock_pct, use_beta=True, include_short_put=True)
        tools_used.append({"name": "run_stress_test", "summary": f"实时压力模拟 (-{int(shock_pct)}%)"})
        top = sim["top_impacts"][:3]
        top_lines = "\n".join(f"- **{x['symbol']}**：等效冲击 `{x['effective_shock_pct']}%`，预计损益 `{x['estimated_pnl']:+,.1f} {base}`（Beta {x['beta']}）" for x in top) or "- 当前无已报价多头敞口。"
        card = {
            "headline": f"若市场下跌 {int(shock_pct)}%，预计组合净资产回撤 {sim['drawdown_pct'] if sim['drawdown_pct'] is not None else '—'}%",
            "risk_level": "high" if (sim["drawdown_pct"] or 0) <= -20 else "medium",
            "stance": "先降风险" if (sim["drawdown_pct"] or 0) <= -25 else "重点复核",
            "symbol": top[0]["symbol"] if top else "",
            "metrics": [
                {"label": "冲击后净资产", "value": f"{sim['nav_after']:,.1f} {base}"},
                {"label": "预计损益", "value": f"{sim['estimated_pnl']:+,.1f} {base}"},
                {"label": "回撤幅度", "value": f"{sim['drawdown_pct']}%" if sim["drawdown_pct"] is not None else "—"},
                {"label": "冲击后现金占比", "value": f"{sim['cash_pct_after']}%" if sim["cash_pct_after"] is not None else "—"},
            ],
            "watch_signals": ["核对各券商维持保证金缓冲是否仍安全", "关注高 Beta 单一风险簇的同向相关性"],
            "falsification": [f"若有 {sim['unquoted_excluded']} 个无报价期权，实际尾部波动可能显著大于线性估算" if sim["unquoted_excluded"] else "极端流动性枯竭时相关性会趋近 1.0"],
            "followups": [
                f"如果跌幅扩大到 {min(45, int(shock_pct) + 15)}%，会触发保证金压力吗？",
                f"帮我深度复核受冲击最大的 {top[0]['symbol']}" if top else "我当前最大的风险告警是什么？",
                "按塔勒布尾部风险视角，我应该先检查哪一项？",
            ],
        }
        body = (
            f"按 **{persp['name']}** 与当前确定性持仓测算，若市场出现 **-{int(shock_pct)}%** 冲击（按日期对齐 Beta 敏感度测算）：\n\n"
            f"- 净资产将从 **{sim['nav_before']:,.1f} {base}** 降至 **{sim['nav_after']:,.1f} {base}**（预计损益 **{sim['estimated_pnl']:+,.1f} {base}**）。\n"
            f"- 冲击后隐含杠杆约 **{sim['implicit_leverage_after'] or '—'}×**，现金占比变为 **{sim['cash_pct_after'] or '—'}%**。\n\n"
            f"**主要损失来源**\n{top_lines}\n\n"
            + (f"> 口径提醒：当前有 **{sim['unquoted_excluded']}** 个无实时报价期权未计入线性测算，不按零也不猜价。" if sim["unquoted_excluded"] else "> 本测算为确定性敏感度模拟，仅供风险演练，不构成交易指令。")
        )
        return card, body, tools_used

    # 2. Single-symbol inspection intent
    target_sym = _detect_symbol_in_query(query, snapshot)
    if target_sym:
        info = _inspect_symbol(snapshot, target_sym, lib, dec)
        tools_used.append({"name": "inspect_symbol", "summary": f"已调取 {target_sym} 持仓、风险与理由卡"})
        pos = info["positions"][0] if info["positions"] else None
        metric = info["risk_metric"] or {}
        card_rec = info["thesis_card"] or {}
        pnl = pos.get("position_pnl_base") if pos else None
        mv = pos.get("market_value_base") if pos else None
        weight_raw = decimal(pos.get("weight_pct")) if pos else None
        weight = round(weight_raw, 1) if weight_raw is not None else None
        unquoted = pos and pos.get("valuation_status") == "unquoted_option"
        card = {
            "headline": f"{target_sym}：{'当前无实时报价，请优先在券商端核对权利金' if unquoted else f'权重 {weight:.1f}%，先核对证伪条件再决定动作' if weight is not None else '已聚合研究与风险事实'}",
            "risk_level": "high" if (weight or 0) >= 25 or unquoted else "medium",
            "stance": "观察持有" if card_rec.get("thesis") else "重点复核",
            "symbol": target_sym,
            "metrics": [
                {"label": "组合权重", "value": f"{weight:.1f}%" if weight is not None else "未持仓"},
                {"label": "持仓盈亏", "value": "无实时报价" if unquoted else (f"{pnl:+,.1f} {base}" if pnl is not None else "—")},
                {"label": "日期对齐 Beta", "value": f"{float(metric['beta_spy']):.2f}" if metric.get("beta_spy") is not None else "未知"},
                {"label": "历史最大回撤", "value": f"{float(metric['max_drawdown_pct']):.1f}%" if metric.get("max_drawdown_pct") is not None else "未知"},
            ],
            "watch_signals": [card_rec["metrics"]] if card_rec.get("metrics") else ["补充可量化的季度财务/业务监控指标与阈值"],
            "falsification": [card_rec["falsification"]] if card_rec.get("falsification") else ["尚未写明公司级证伪条件，建议先补齐再谈加仓"],
            "followups": [
                f"如果 {target_sym} 单边下跌 25%，对整个账户影响有多大？",
                f"帮我起草一份 {target_sym} 的决策计划草稿（先暂不操作）",
                "把当前组合里最大的 3 个风险雷列出来",
            ],
            "draft_plan": {
                "symbol": target_sym,
                "side": "WAIT",
                "thesis": card_rec.get("thesis") or f"{target_sym} 当前权重 {weight or 0:.1f}%，需核验核心业务驱动与估值安全边际后再决定是否调整。",
                "exit_rule": card_rec.get("falsification") or "当核心经营指标连续两季低于预期或单一权重失衡时触发复核减仓。",
                "monitor_metrics": card_rec.get("metrics") or "季度营收增速、毛利率与自由现金流；来源：财报；频率：每季",
                "review_due": card_rec.get("next_review") or "",
            },
        }
        if pos and not unquoted:
            holding_desc = f"数量 `{pos.get('quantity')}`，成本 `{pos.get('cost_price')}`，市值 `{mv:,.1f}` {base}，权重 `{weight:.1f}%`"
        elif unquoted:
            holding_desc = "期权持仓目前无实时报价，系统不按成本伪造浮亏"
        else:
            holding_desc = "当前账户未持有该标的"
        beta_disp = f"{float(metric['beta_spy']):.2f}" if metric.get("beta_spy") is not None else "未知"
        vol_disp = f"{float(metric['volatility_pct']):.1f}%" if metric.get("volatility_pct") is not None else "未知"
        thesis_val = card_rec.get("thesis")
        thesis_desc = f"已有理由卡（核心理由：{thesis_val}）" if thesis_val else "尚未建立投资理由卡，建议先写清“什么情况证明我错了”"
        body = (
            f"围绕 **{target_sym}**（{persp['name']}）核对现有确定性档案：\n\n"
            f"- **持仓现状**：{holding_desc}。\n"
            f"- **风险画像**：所属风险簇 `{metric.get('cluster') or '—'}`，日期对齐 Beta `{beta_disp}`，年化波动 `{vol_disp}`。\n"
            f"- **理由卡状态**：{thesis_desc}。\n\n"
            f"已为你准备好一份 **WAIT（观察复核）** 决策计划草稿，可点击下方按钮带入决策页，经本人核对三项主观确认后再决定是否保存。"
        )
        return card, body, tools_used

    # 3. Default portfolio health / daily briefing / risk audit
    top_pos = sorted([p for p in positions if decimal(p.get("weight_pct")) is not None], key=lambda x: float(x.get("weight_pct") or 0), reverse=True)
    lead_sym = top_pos[0]["symbol"] if top_pos else ""
    warn_lines = "\n".join(f"- **[{ '高优' if w.get('level') == 'high' else '观察' }]** {w.get('message')}" for w in (risk.get("warnings") or [])[:4]) or "- 当前规则下无紧急组合告警。"
    due_cards = [c for c in (lib.get("cards") or []) if c.get("review_due")]
    card = {
        "headline": f"当前有 {len(high_warns)} 项高优风控告警，最值得先看集中度与尾部保护" if high_warns else "组合整体风险受控，重点坚持既定理由卡与复盘纪律",
        "risk_level": "high" if high_warns else "low",
        "stance": "先降风险" if len(high_warns) >= 3 else "重点复核",
        "symbol": lead_sym,
        "metrics": [
            {"label": "总净资产", "value": f"{nav:,.1f} {base}" if nav is not None else "—"},
            {"label": "现金占比", "value": f"{cash_pct:.1f}%" if cash_pct is not None else "—"},
            {"label": "高优告警", "value": f"{len(high_warns)} 项"},
            {"label": "市场环境分", "value": f"{market.get('score') or '—'}/100"},
        ],
        "watch_signals": [
            f"核心持仓 {lead_sym} 权重变化与财报兑现" if lead_sym else "保持现金缓冲与分散纪律",
            f"到期理由卡复核：{', '.join(c['symbol'] for c in due_cards)}" if due_cards else "定期检查持仓是否偏离最初买入理由",
        ],
        "falsification": ["单一风险簇或单一标的回撤突破心理承受底线", "核心公司基本面逻辑已被新财报证伪却仍因锚定成本拒绝复核"],
        "followups": [
            "如果美股整体大跌 25%，我的净资产和现金占比会怎样？",
            f"帮我深度复核第一大持仓 {lead_sym}" if lead_sym else "我现在适合新建一笔决策计划吗？",
            "按芒格逆向视角，挑出我组合里最容易犯错的一点",
        ],
    }
    body = (
        f"按 **{persp['name']}** 为你完成今日组合体检：\n\n"
        f"**1. 账户与市场锚点**\n"
        f"- 总净资产 **{f'{nav:,.1f}' if nav is not None else '—'} {base}**，现金占比 **{f'{cash_pct:.1f}%' if cash_pct is not None else '—'}**，当前持仓 **{len(positions)}** 项。\n"
        f"- 四层市场环境分 **{market.get('score') or '—'}/100**（{market.get('label') or '—'}）。\n\n"
        f"**2. 当前最需要核对的风险点**\n{warn_lines}\n\n"
        f"**3. 下一步建议**\n"
        f"- 先处理上方高优集中度/风险簇提醒，再决定是否做新操作；若要调整任何仓位，建议先用右侧/下方按钮跑一次 -20%/-30% 压力模拟并写明证伪条件。"
    )
    return card, body, tools_used


def _stream_openai_chat(
    cfg: dict[str, Any],
    model_id: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
) -> Generator[dict[str, Any], None, None]:
    payload: dict[str, Any] = {
        "model": model_id,
        "messages": messages,
        "stream": True,
        "temperature": 0.35,
        "max_tokens": 1400,
        "chat_template_kwargs": {"enable_thinking": False},
        "reasoning": {"effort": "none"},
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    req = urllib.request.Request(
        cfg["base_url"] + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            **({"Authorization": f"Bearer {cfg['api_key']}"} if cfg["api_key"] else {}),
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=cfg["timeout"]) as resp:
        for raw_line in resp:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line or not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except Exception:
                continue
            choices = chunk.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            yield delta


def _chart_deterministic_summary(chart_res: dict[str, Any], perspective_id: str) -> tuple[dict[str, Any], str]:
    persp = PERSPECTIVES.get(perspective_id) or PERSPECTIVES["pragmatic"]
    cd = chart_res.get("card_data") or {}
    kind = chart_res.get("kind")
    if kind == "a_share":
        br = cd.get("breadth") or {}
        lim = cd.get("limits") or {}
        to = cd.get("turnover") or {}
        sc = cd.get("scenarios") or {}
        card = {
            "headline": f"{cd.get('date') or ''} A 股复盘：{cd.get('tag') or '市场复盘'}",
            "risk_level": "medium",
            "stance": "观察纪律",
            "symbol": "",
            "metrics": [
                {"label": "涨跌家数", "value": f"{br.get('up', '—')} / {br.get('down', '—')}"},
                {"label": "涨停 / 炸板", "value": f"{lim.get('zt', '—')} / {lim.get('zb', '—')}"},
                {"label": "两市成交", "value": f"{to.get('amount_trillion', '—')} 万亿"},
                {"label": "5日三剧本(强/震/弱)", "value": f"{sc.get('up', '—')}% / {sc.get('base', '—')}% / {sc.get('down', '—')}%" if sc else "—"},
            ],
            "watch_signals": [f"上证上方压力 {cd['levels_up'][0]['price']}" if cd.get("levels_up") else "跟踪两市量能变化", f"上证下方支撑 {cd['levels_down'][0]['price']}" if cd.get("levels_down") else "跟踪涨停炸板率"],
            "falsification": ["历史同形态频率并非预测，市场受政策与资金面突变影响"],
            "followups": ["分析英伟达 NVDA.US 并出图", "看看比特币 BTC 走势并出图", "帮我体检一下我当前组合最大的风险雷"],
        }
        body = (
            f"按 **{persp['name']}** 汇总 **{cd.get('date') or ''} A 股盘后复盘**（确定性脚本取数，非投资建议）：\n\n"
            f"- **整体概况**：{cd.get('headline') or cd.get('summary') or '详见上方复盘卡片与高清长图。'}\n"
            f"- **市场宽度**：上涨 `{br.get('up', '—')}` 家、下跌 `{br.get('down', '—')}` 家，涨停 `{lim.get('zt', '—')}` 家、炸板 `{lim.get('zb', '—')}` 家。\n"
            f"- 可直接点击上方卡片中的 **下载高清长图 PNG** 保存或转发。"
        )
        return card, body

    p = cd.get("price") or {}
    sc = cd.get("scenarios") or {}
    vol = cd.get("vol") or {}
    sym = cd.get("symbol") or ""
    layers_txt = " / ".join(f"{l.get('name')}{l.get('dir')}" for l in (cd.get("layers") or []))
    card = {
        "headline": f"{cd.get('name') or sym}：{p.get('last', '—')}（{p.get('chg_pct', '—')}%），四层 {layers_txt[:36]}",
        "risk_level": "high" if vol.get("tag") in ("极端", "偏高") or (p.get("ytd_drawdown") or 0) <= -30 else "medium",
        "stance": "观察复核",
        "symbol": sym if kind == "stock" else "",
        "metrics": [
            {"label": "最新价 / 涨跌", "value": f"{p.get('last', '—')} ({p.get('chg_pct', '—')}%)"},
            {"label": "距年内高点", "value": f"{p.get('ytd_drawdown', '—')}% · {p.get('dd_tag') or ''}"},
            {"label": "20日波动率", "value": f"{vol.get('ann20', '—')}% ({vol.get('tag') or '—'})"},
            {"label": "10日三剧本(强/震/弱)", "value": f"{sc.get('up', '—')}% / {sc.get('base', '—')}% / {sc.get('down', '—')}%" if sc else "—"},
        ],
        "watch_signals": [
            f"上方压力：{cd['levels_up'][0]['price']}（{cd['levels_up'][0]['label']}）" if cd.get("levels_up") else "关注关键均线得失",
            f"下方支撑：{cd['levels_down'][0]['price']}（{cd['levels_down'][0]['label']}）" if cd.get("levels_down") else "关注成交量配合",
        ],
        "falsification": [
            f"跌破止损参考位 {cd['stops'][0]['price']}" if cd.get("stops") else "结构转弱或基本面证伪",
            "同形态为历史价格统计频率，不代表未来必然走势",
        ],
        "followups": [
            f"把 {sym} 的风险点与基本面新闻再展开讲讲" if kind == "stock" else "看看以太坊 ETH 研判出图",
            "给我一份今天 A 股复盘长图",
            "帮我体检当前持仓组合最大的风险雷",
        ],
    }
    body = (
        f"按 **{persp['name']}** 为你生成 **{cd.get('name') or sym}（{sym}）** 确定性研判卡：\n\n"
        f"- **四层动能**：{layers_txt or '—'}。\n"
        f"- **历史同形态三剧本（未来 10 日）**："
        + (f"样本 `n={sc.get('n')}`（{sc.get('level') or 'L1'}），先站上 `{sc.get('up_target')}` 占 **{sc.get('up')}%**、区间反复 **{sc.get('base')}%**、先跌破 `{sc.get('down_target')}` 占 **{sc.get('down')}%**。" if sc else "历史样本不足，未计算三剧本。")
        + "\n- 上方已附完整交互数据卡与高清长图，可点击放大或一键下载保存。仅为数据复盘，不构成投资建议。"
    )
    return card, body


def stream_advisor_reply(payload: dict[str, Any]) -> Generator[dict[str, Any], None, None]:
    raw_messages = payload.get("messages") if isinstance(payload.get("messages"), list) else []
    user_messages = [
        {"role": m.get("role"), "content": str(m.get("content") or "")[:4000]}
        for m in raw_messages[-12:]
        if isinstance(m, dict) and m.get("role") in ("user", "assistant") and str(m.get("content") or "").strip()
    ]
    if not user_messages:
        yield {"type": "error", "error": "请输入你想咨询的问题"}
        return

    perspective_id = str(payload.get("perspective") or "pragmatic").strip().lower()
    if perspective_id not in PERSPECTIVES:
        perspective_id = "pragmatic"

    snapshot = _load_latest_snapshot()
    lib = research_library.library()
    dec = decision_review()
    last_user = next((m["content"] for m in reversed(user_messages) if m["role"] == "user"), "")

    if is_model_identity_question(last_user):
        ans = public_identity_answer()
        yield {"type": "meta", "engine": "identity_guard", "perspective": perspective_id}
        yield {"type": "delta", "text": ans}
        yield {"type": "done", "engine": "identity_guard", "text": ans, "card": None, "chart": None}
        return

    cfg = advisor_config()
    connected, model_id = _probe_model(cfg)
    offline_env = str(os.environ.get("WORKBENCH_ADVISOR_OFFLINE") or "").strip().lower() in ("1", "true", "yes")

    # Pre-grounding: Wealth Day / Mind-the-Gap / Kelly v2 / FRED Macro / Chart card
    chart_res: dict[str, Any] | None = None
    macro_res: dict[str, Any] | None = None
    kelly_res: dict[str, Any] | None = None
    wealth_day_res: dict[str, Any] | None = None
    mind_gap_res: dict[str, Any] | None = None

    if wealth_day.detect_wealth_day_intent(last_user):
        wealth_day_res = {
            "ok": True,
            "kind": "wealth_day",
            "title": "财富日 · 个人财富操作手册工作台",
            "privacy_note": "所有金额与自测仅在当前浏览器本地计算，绝不外发。",
        }
    elif wealth_day.detect_mind_gap_intent(last_user):
        mind_gap_res = wealth_day.local_mind_the_gap_report(snapshot)
    elif (kelly_intent := kelly_bridge.detect_kelly_intent(last_user)) and kelly_intent.get("kind") == "straddle_eval" and (not offline_env or payload.get("allow_charts_offline")):
        try:
            kelly_res = kelly_bridge.evaluate_ticker_straddle(kelly_intent["ticker"])
        except Exception as exc:
            yield {"type": "tool", "name": "kelly_straddle", "summary": f"Kelly v2 审计提醒：{str(exc)[:80]}"}
    elif macro_fred.detect_macro_intent(last_user) and (not offline_env or payload.get("allow_charts_offline")):
        try:
            macro_res = macro_fred.fetch_macro_snapshot()
        except Exception as exc:
            yield {"type": "tool", "name": "macro_fred", "summary": f"FRED 宏观取数提醒：{str(exc)[:80]}"}
    else:
        chart_intent = charts_bridge.detect_chart_intent(last_user)
        if chart_intent and (not offline_env or payload.get("allow_charts_offline")):
            try:
                chart_res = charts_bridge.run_chart_card(chart_intent["kind"], chart_intent.get("symbol"), chart_intent.get("date"))
            except Exception as exc:
                yield {"type": "tool", "name": f"chart_{chart_intent['kind']}", "summary": f"研判取数提醒：{str(exc)[:80]}"}

    if not connected or not model_id:
        yield {"type": "meta", "engine": "deterministic", "perspective": perspective_id}
        if wealth_day_res:
            yield {"type": "wealth_day_card", "wealth_day": wealth_day_res}
            body = "**已为你打开「财富日 · 一页纸个人财富操作手册」交互工作卡**（纯本地计算，今天只定规矩、不交易）。填完自由月数、归零审计和 6 题诚实镜子后，可一键导出可打印的一页纸操作手册与崩盘信。"
            card = None
        elif mind_gap_res:
            yield {"type": "tool", "name": "mind_the_gap", "summary": "已核对本地现金流 XIRR vs 同日定投 SPY.US"}
            if mind_gap_res.get("available"):
                body = (
                    f"**行为落差审计（Mind the Gap · 对比同日定投 {mind_gap_res['benchmark']}）**\n\n"
                    f"- **你的真实资金加权年化（XIRR）**：`{mind_gap_res['actual_xirr_pct']}%`（期末净资产 `{mind_gap_res['actual_end_nav']:,.1f}`）\n"
                    f"- **同日同额买入 {mind_gap_res['benchmark']}**：`{mind_gap_res['benchmark_xirr_pct']}%`（模拟期末 `{mind_gap_res['benchmark_end_nav']:,.1f}`）\n"
                    f"- **结论**：{mind_gap_res['verdict']}（跨度 {mind_gap_res['span_days']} 天，共 {mind_gap_res['flow_count']} 笔出入金）。\n\n> {mind_gap_res['note']}"
                )
            else:
                body = f"**收益落差审计暂无法计算**：{mind_gap_res.get('reason')}"
            card = None
        elif kelly_res:
            yield {"type": "tool", "name": "kelly_straddle", "summary": f"已完成 {kelly_res['symbol']} Kelly v2 审计"}
            yield {"type": "kelly_card", "kelly": kelly_res}
            body = kelly_bridge.format_kelly_markdown(kelly_res)
            card = None
        elif macro_res:
            yield {"type": "tool", "name": "macro_fred", "summary": "已拉取 FRED 8 项美国宏观公开指标"}
            yield {"type": "macro_card", "macro": macro_res}
            body = macro_fred.format_macro_markdown(macro_res)
            card = None
        elif chart_res:
            yield {"type": "tool", "name": f"chart_{chart_res['kind']}", "summary": f"已生成 {chart_res['title']} 研判卡（{chart_res['seconds']['data']}s 取数 / {chart_res['seconds']['render']}s 出图）"}
            yield {"type": "chart_card", "chart": chart_res}
            card, body = _chart_deterministic_summary(chart_res, perspective_id)
        else:
            card, body, tools_used = deterministic_advisor_reply(last_user, perspective_id, snapshot, lib, dec)
            for t in tools_used:
                yield {"type": "tool", **t}
        for i in range(0, len(body), 36):
            yield {"type": "delta", "text": body[i : i + 36]}
        if card:
            yield {"type": "card", "card": card}
        yield {"type": "done", "engine": "deterministic", "text": body, "card": card, "chart": chart_res, "macro": macro_res, "kelly": kelly_res, "wealth_day": wealth_day_res}
        return

    yield {"type": "meta", "engine": "llm", "perspective": perspective_id}
    if wealth_day_res:
        yield {"type": "wealth_day_card", "wealth_day": wealth_day_res}
    elif mind_gap_res:
        yield {"type": "tool", "name": "mind_the_gap", "summary": "已核对本地现金流 XIRR vs 同日定投 SPY.US"}
    elif kelly_res:
        yield {"type": "tool", "name": "kelly_straddle", "summary": f"已完成 {kelly_res['symbol']} Kelly v2 审计"}
        yield {"type": "kelly_card", "kelly": kelly_res}
    elif macro_res:
        yield {"type": "tool", "name": "macro_fred", "summary": "已拉取 FRED 8 项美国宏观公开指标"}
        yield {"type": "macro_card", "macro": macro_res}
    elif chart_res:
        yield {"type": "tool", "name": f"chart_{chart_res['kind']}", "summary": f"已生成 {chart_res['title']} 研判卡（{chart_res['seconds']['data']}s 取数 / {chart_res['seconds']['render']}s 出图）"}
        yield {"type": "chart_card", "chart": chart_res}
    context_json = build_portfolio_context(snapshot, lib, dec)
    extra_ctx = ""
    if mind_gap_res:
        extra_ctx = f"\n\n# 本轮行为落差审计（Mind the Gap：本地真实现金流 XIRR vs 同日定投 SPY.US）\n{json.dumps(mind_gap_res, ensure_ascii=False)}"
    elif kelly_res:
        extra_ctx = f"\n\n# 本轮财报双买 Kelly v2 审计数据（必须严格依据此数据给出诚实结论，绝不下单）\n{json.dumps(kelly_res, ensure_ascii=False)}"
    elif macro_res:
        extra_ctx = f"\n\n# 本轮 FRED 美国宏观实时数据（必须严格基于此摘要解读利率、通胀与风控节奏）\n{json.dumps(macro_res, ensure_ascii=False)}"
    elif chart_res:
        extra_ctx = f"\n\n# 本轮确定性研判出图数据（必须严格基于此摘要落实五道关，引用 beta 与 base_rate，绝不编造数字，末尾注明非投资建议）\n{json.dumps(chart_res['brief'], ensure_ascii=False)}"
    messages: list[dict[str, Any]] = [{"role": "system", "content": build_system_prompt(perspective_id, context_json) + extra_ctx}, *user_messages]
    if not (chart_res or macro_res or kelly_res):
        yield {"type": "tool", "name": "get_portfolio_snapshot", "summary": f"已载入 {len(((snapshot.get('normalized') or {}).get('account') or {}).get('positions') or [])} 项实时持仓与风控事实"}

    captured_drafts: dict[str, Any] = {}
    full_text = ""
    streamed_any = False

    try:
        for round_idx in range(2):
            tool_calls_acc: dict[int, dict[str, Any]] = {}
            round_text = ""
            in_think = False
            pending_buf = ""

            for delta in _stream_openai_chat(cfg, model_id, messages, tools=ADVISOR_TOOLS if round_idx == 0 else None):
                if delta.get("tool_calls"):
                    for tc in delta["tool_calls"]:
                        idx = int(tc.get("index", 0))
                        slot = tool_calls_acc.setdefault(idx, {"id": tc.get("id") or f"call_{idx}", "name": "", "arguments": ""})
                        if tc.get("id"):
                            slot["id"] = tc["id"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            slot["name"] += fn["name"]
                        if fn.get("arguments"):
                            slot["arguments"] += fn["arguments"]
                piece = delta.get("content") or ""
                if not piece:
                    continue
                round_text += piece
                # Filter <think>...</think> blocks on the fly so internal reasoning never leaks
                pending_buf += piece
                while pending_buf:
                    if in_think:
                        end_idx = pending_buf.find("</think>")
                        if end_idx == -1:
                            if len(pending_buf) > 16:
                                pending_buf = pending_buf[-16:]
                            break
                        pending_buf = pending_buf[end_idx + 8 :]
                        in_think = False
                    else:
                        start_idx = pending_buf.find("<think>")
                        if start_idx != -1:
                            emit = pending_buf[:start_idx]
                            if emit:
                                streamed_any = True
                                yield {"type": "delta", "text": emit}
                            pending_buf = pending_buf[start_idx + 7 :]
                            in_think = True
                        else:
                            safe_len = max(0, len(pending_buf) - 8)
                            if safe_len:
                                emit = pending_buf[:safe_len]
                                streamed_any = True
                                yield {"type": "delta", "text": emit}
                                pending_buf = pending_buf[safe_len:]
                            break
            if pending_buf and not in_think:
                streamed_any = True
                yield {"type": "delta", "text": pending_buf}

            if tool_calls_acc and round_idx == 0:
                ordered_calls = [tool_calls_acc[k] for k in sorted(tool_calls_acc)]
                messages.append({
                    "role": "assistant",
                    "content": round_text or None,
                    "tool_calls": [
                        {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}}
                        for c in ordered_calls
                    ],
                })
                for c in ordered_calls:
                    try:
                        parsed_args = json.loads(c["arguments"] or "{}")
                    except Exception:
                        parsed_args = {}
                    result = run_advisor_tool(c["name"], parsed_args, snapshot, lib, dec)
                    if isinstance(result, dict):
                        if "draft_plan" in result:
                            captured_drafts["draft_plan"] = result["draft_plan"]
                        if "draft_card" in result:
                            captured_drafts["draft_card"] = result["draft_card"]
                    label_map = {
                        "run_stress_test": f"压力模拟 (-{int(abs(float(parsed_args.get('shock_pct') or 20)))}%)",
                        "inspect_symbol": f"深度档案 ({parsed_args.get('symbol') or ''})",
                        "draft_decision_plan": f"起草决策计划 ({parsed_args.get('symbol') or ''})",
                        "draft_thesis_card": f"起草理由卡 ({parsed_args.get('symbol') or ''})",
                    }
                    yield {"type": "tool", "name": c["name"], "summary": label_map.get(c["name"], c["name"])}
                    messages.append({"role": "tool", "tool_call_id": c["id"], "content": json.dumps(result, ensure_ascii=False)})
                continue

            full_text = round_text
            break

        card, clean_body = extract_advisor_card(full_text)
        if not card and len(clean_body) >= 60:
            # Jianlian futurecard-style fallback: synthesize grounded card from deterministic facts + LLM headline
            fb_card, _ = _chart_deterministic_summary(chart_res, perspective_id) if chart_res else deterministic_advisor_reply(last_user, perspective_id, snapshot, lib, dec)[:2]
            first_line = next(
                (re.sub(r"^[#>*\-\d.、\s]+", "", ln).replace("**", "").strip() for ln in clean_body.splitlines() if ln.strip() and not ln.strip().startswith("|")),
                "",
            )
            if 10 <= len(first_line) <= 72:
                fb_card["headline"] = first_line
            card = fb_card
        if captured_drafts:
            if not card:
                card = {
                    "headline": "已为你准备好结构化草稿，请本人核对后保存",
                    "risk_level": "medium",
                    "stance": "重点复核",
                    "symbol": (captured_drafts.get("draft_plan") or captured_drafts.get("draft_card") or {}).get("symbol", ""),
                    "metrics": [],
                    "watch_signals": [],
                    "falsification": [],
                    "followups": [],
                }
            card.update(captured_drafts)
        if card:
            yield {"type": "card", "card": card}
        yield {"type": "done", "engine": "llm", "text": clean_body, "card": card, "chart": chart_res, "macro": macro_res, "kelly": kelly_res, "wealth_day": wealth_day_res}
    except Exception:
        if streamed_any:
            yield {"type": "error", "error": "本地推理连接中断，已保留已输出内容。"}
            return
        card, body, tools_used = deterministic_advisor_reply(last_user, perspective_id, snapshot, lib, dec)
        for t in tools_used[1:]:
            yield {"type": "tool", **t}
        for i in range(0, len(body), 36):
            yield {"type": "delta", "text": body[i : i + 36]}
        yield {"type": "card", "card": card}
        yield {"type": "done", "engine": "deterministic", "text": body, "card": card}
