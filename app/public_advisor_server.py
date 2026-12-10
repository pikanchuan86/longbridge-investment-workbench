"""Isolated public-only HTTP API for 陶朱 (Taozhu) on Vercel via permanent Cloudflare Tunnel bridge.

Security boundary:
- NEVER reads or exposes personal brokerage accounts, balances, positions, orders, or local reports.
- ONLY serves public-market chart generation (A-share review, stock card, crypto card via app/charts/),
  public FRED US macro data (app/macro_fred.py), read-only Earnings Straddle Kelly v2 audit (app/kelly_bridge.py),
  and real-time SSE streaming LLM commentary + contextual followups via local oMLX (127.0.0.1:8805).
- Every request (except /health) requires constant-time verified X-Taozhu-Token or Bearer token.
"""
from __future__ import annotations

import datetime
import hmac
import json
import os
import re
import sys
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Generator
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

import advisor  # noqa: E402
import charts_bridge  # noqa: E402
import kelly_bridge  # noqa: E402
import macro_fred  # noqa: E402
import wealth_day  # noqa: E402


TOKEN = os.environ.get("TAOZHU_PUBLIC_TOKEN", "").strip()
PORT = int(os.environ.get("TAOZHU_PUBLIC_PORT", "8788"))


FIVE_GATES_RULE = """# 分析铁律：股票分析五道关 + 巴菲特防归零与行为纪律（完整分析个股、估值或情绪波动时必须落实）
1. **空方论证与推翻假设条款（无卡不买）**：下结论前先用最强空方视角列 2–3 条硬伤（必须有具体数据/事件支撑，绝不写“市场情绪”空话）；并写清至少 1 条**公司经营层面的推翻假设条款**（如营收/毛利率/交付/现金流拐点失效——明确区分：股价涨跌和止损价都不算推翻假设条款）。
2. **估值隐含增速反推（Reverse PE，防“好公司配烂价格”）**：若数据中含 `reverse_pe.available=true`，必须点出当前 PE 隐含的未来 10 年利润复合增速要求，以及若按 12% 健康增长退出时的实际年化回报，防止对好公司支付童话级估值。
3. **基准率与贝塔剥离**：引用任何概率或胜率时，必须与全历史基准率并列（写成「本次 X%，基准 Y%，样本 N」）；点评涨跌必须引用 60 日相对指数 Beta 与超额收益，超额接近 0 时绝不硬编个股逻辑。
4. **结论太好先找 bug & 小样本凯利**：遇到极高胜率/赔率先查成本口径与样本扎堆；下注仓位先扣成本并向基准收缩，样本 < 20 最多 1/4 凯利，≥ 20 半凯利，单笔上限 25%，f* ≤ 0 直接写「别下注」。
5. **反归零与反恐慌纪律**：一辈子只需变富一次（乘以零就是零），绝不鼓励融资加杠杆、高息负债炒股或拿 5 年内刚性用钱进股市。若用户因暴跌想割肉或因暴涨想追高，先追问「公司经营事实变了没，还是股价波动撞上了情绪？」；提醒 Bessembinder（4% 公司贡献美股全部净财富）、错过最佳 10 天收益腰斩、晨星行为落差（高波基金落差 2.2%）与「历史终结错觉」，建议走 7 天冷静期与对照事前写好的崩盘信。"""


def _public_system_prompt(
    chart_res: dict[str, Any] | None,
    macro_res: dict[str, Any] | None = None,
    kelly_res: dict[str, Any] | None = None,
) -> str:
    today = datetime.date.today().isoformat()
    base = f"""你是「巴菲特」——聚焦安全边际、赔率纪律与风控的 AI 投资顾问（AI 投顾产品，非本人），沉稳、诚实、讲大白话。

# 身份与铁律（最高优先级）
- 今天真实日期：{today}。
- 绝不披露底层模型名称或供应商（如 Qwen/千问/DeepSeek/OpenAI/GPT/Kimi/Claude 等）；被问起时只回答“我是巴菲特 AI 投资顾问”。
- 严禁给买卖指令或预测精确股价；每次分析末尾自然注明“仅为数据复盘，不构成投资建议”。
- 严禁编造行情数字、财报数据、宏观数据或新闻；没有取到的数字就明说“未取到”。
- 回答先给一句加粗的核心结论，再分 3–5 条精炼要点展开（260–480 字），语气像经验老道、敢说真话的真人顾问，不要输出 JSON 代码块，也不要输出 `<think>`。

{FIVE_GATES_RULE}
"""
    if chart_res:
        base += (
            "\n# 本轮确定性研判出图事实（唯一数据来源，高清研判长图与 Reverse PE 反推已同步展示给用户。请严格落实五道关与 7 项决策卡思维：引用 `reverse_pe` 点出估值隐含增速、引用 `beta` 剥离大盘贝塔、引用 `scen.base_rate` 并列基准率、列出最强空方硬伤与经营推翻假设条款）\n"
            + json.dumps(chart_res.get("brief") or chart_res.get("card_data") or {}, ensure_ascii=False)
        )
    elif macro_res:
        base += (
            "\n# 本轮 FRED 美国宏观实时事实（唯一数据来源，结构化宏观卡已同步展示给用户。请紧扣利率、10Y-2Y 利差、通胀、就业、美元与 VIX 给出对股市估值与风控节奏的大白话研判，如存在缺失月份基期提示请诚实说明）\n"
            + json.dumps(macro_res, ensure_ascii=False)
        )
    elif kelly_res:
        base += (
            "\n# 本轮财报双买 Kelly v2 实时审计事实（唯一数据来源，结构化凯利审计卡已同步展示给用户。请严格依据扣成本/价差/佣金、经验贝叶斯收缩、Bootstrap 统计门槛与 1/4 凯利结果说真话；未通过门槛时坚定说明为什么别下注）\n"
            + json.dumps(kelly_res, ensure_ascii=False)
        )
    else:
        base += (
            "\n# 说明\n本轮未触发单标的行情取数，请直接作为务实投资顾问回答用户的投资框架、行业逻辑、量化因子（如 PEAD、52 周新高、质量/Piotroski/应计排雷、波动率目标、10 月均线过滤）、风控或宏观问题；"
            "如果用户想看具体股票/加密货币/A股复盘出图、FRED 美国宏观或财报双买凯利审计，提醒他直接发名字或代码即可。"
        )
    return base


def _detect_public_chart_intent(query: str) -> dict[str, Any] | None:
    if advisor.is_model_identity_question(query):
        return None
    intent = charts_bridge.detect_chart_intent(query)
    if intent:
        return intent
    text = (query or "").strip()
    up = text.upper()
    for alias, sym in charts_bridge.STOCK_ALIASES:
        if alias in text:
            return {"kind": "stock", "symbol": sym}
    m = charts_bridge._TICKER_RE.search(up)
    if m:
        sym = m.group(1).upper()
        if sym.endswith(".HK"):
            sym = sym[:-3].lstrip("0") + ".HK"
        return {"kind": "stock", "symbol": sym}
    a_code = re.search(r"(?:^|[^\d])([036]\d{5})(?:$|[^\d])", text)
    if a_code:
        code = a_code.group(1)
        return {"kind": "stock", "symbol": f"{code}.SH" if code.startswith("6") else f"{code}.SZ"}
    stop_words = {"AI", "US", "HK", "SH", "SZ", "PE", "PB", "IV", "MA", "ETF", "GDP", "CPI", "PCE", "FED", "FRED", "VIX", "USD", "HKD", "CNY", "RMB", "FOMO", "PEAD"}
    if re.search(r"分析|看看|走势|研判|出图|能买|怎么样|股价", text):
        bare = [w for w in re.findall(r"\b([A-Z]{2,5})\b", up) if w not in stop_words]
        if bare:
            return {"kind": "stock", "symbol": f"{bare[0]}.US"}
    return None


def _clean_llm_output(raw: str) -> str:
    clean = re.sub(r"<think>[\s\S]*?</think>", "", raw, flags=re.I).strip()
    clean = re.sub(r"```\s*(?:advisor|json)\b[\s\S]*?```", "", clean, flags=re.I).strip()
    return clean


def _stream_local_llm(
    messages: list[dict[str, Any]],
    chart_res: dict[str, Any] | None,
    macro_res: dict[str, Any] | None = None,
    kelly_res: dict[str, Any] | None = None,
) -> Generator[str, None, None]:
    cfg = advisor.advisor_config()
    connected, model_id = advisor._probe_model(cfg)
    if not connected or not model_id:
        return
    full_messages = [{"role": "system", "content": _public_system_prompt(chart_res, macro_res, kelly_res)}, *messages[-10:]]
    in_think = False
    pending_buf = ""
    for delta in advisor._stream_openai_chat(cfg, model_id, full_messages, tools=None):
        piece = delta.get("content") or ""
        if not piece:
            continue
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
                        yield emit
                    pending_buf = pending_buf[start_idx + 7 :]
                    in_think = True
                else:
                    safe_len = max(0, len(pending_buf) - 8)
                    if safe_len:
                        yield pending_buf[:safe_len]
                        pending_buf = pending_buf[safe_len:]
                    break
    if pending_buf and not in_think:
        yield pending_buf


def stream_public_chat(body: dict[str, Any]) -> Generator[dict[str, Any], None, None]:
    t0 = time.monotonic()
    raw_messages = body.get("messages") if isinstance(body.get("messages"), list) else []
    messages = [
        {"role": m.get("role"), "content": str(m.get("content") or "")[:3000]}
        for m in raw_messages[-10:]
        if isinstance(m, dict) and m.get("role") in ("user", "assistant") and str(m.get("content") or "").strip()
    ]
    if not messages:
        yield {"type": "error", "error": "请输入你想咨询的问题"}
        return

    last_user = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")

    # 0ms identity-boundary guard
    if advisor.is_model_identity_question(last_user):
        ans = advisor.public_identity_answer()
        elapsed = int((time.monotonic() - t0) * 1000)
        yield {"type": "meta", "engine": "identity_guard"}
        yield {"type": "delta", "text": ans}
        yield {
            "type": "done",
            "engine": "identity_guard",
            "chart": None,
            "macro": None,
            "kelly": None,
            "card": None,
            "text": ans,
            "meta": {"first_text_ms": elapsed, "duration_ms": elapsed},
        }
        return

    chart_res: dict[str, Any] | None = None
    macro_res: dict[str, Any] | None = None
    kelly_res: dict[str, Any] | None = None
    wealth_day_res: dict[str, Any] | None = None
    tool_err: str | None = None

    # Priority 0: Interactive Wealth Day / Honesty Mirror / Crash Letter
    if wealth_day.detect_wealth_day_intent(last_user):
        wealth_day_res = {
            "ok": True,
            "kind": "wealth_day",
            "title": "财富日 · 个人财富操作手册工作台",
            "privacy_note": "所有金额与自测仅在你当前浏览器本地计算，绝不上传或保存至服务器。",
        }
        yield {"type": "wealth_day_card", "wealth_day": wealth_day_res}
        yield {"type": "status", "text": "巴菲特正在为你整理财富日要点…"}
    # Priority 1: Earnings Straddle Kelly v2 audit (public tickers only; never exposes private paper ledger)
    elif (kelly_intent := kelly_bridge.detect_kelly_intent(last_user)) and kelly_intent.get("kind") == "straddle_eval":
        yield {"type": "status", "text": f"正在拉取 {kelly_intent['ticker']} 期权盘口与 ApexVol 历史，做 Kelly v2 审计…"}
        try:
            kelly_res = kelly_bridge.evaluate_ticker_straddle(kelly_intent["ticker"])
            yield {"type": "kelly_card", "kelly": kelly_res}
        except Exception as exc:
            tool_err = f"Kelly v2 审计提示：{exc}"
    # Priority 2: FRED US Macro live snapshot
    elif macro_fred.detect_macro_intent(last_user):
        yield {"type": "status", "text": "正在并发拉取 FRED 美国宏观 8 项公开指标…"}
        try:
            macro_res = macro_fred.fetch_macro_snapshot()
            yield {"type": "macro_card", "macro": macro_res}
        except Exception as exc:
            tool_err = f"FRED 宏观取数提示：{exc}"
    # Priority 3: Stock / Crypto / A-share deterministic chart card (with base rates, gated CIs, 60d Beta)
    else:
        intent = _detect_public_chart_intent(last_user)
        if intent:
            yield {"type": "status", "text": "正在拉取实时行情并生成高清研判长图…"}
            try:
                chart_res = charts_bridge.run_chart_card(intent["kind"], intent.get("symbol"), intent.get("date"), render_png=True)
                yield {"type": "chart_card", "chart": chart_res}
            except Exception as exc:
                tool_err = f"行情出图提示：{exc}"
        else:
            yield {"type": "status", "text": "巴菲特正在思量…"}

    parts: list[str] = []
    first_text_ms: int | None = None
    engine = "deterministic"

    if tool_err and not (chart_res or macro_res or kelly_res):
        prefix = f"> {tool_err}\n\n"
        parts.append(prefix)
        first_text_ms = int((time.monotonic() - t0) * 1000)
        yield {"type": "delta", "text": prefix}

    try:
        for chunk in _stream_local_llm(messages, chart_res, macro_res, kelly_res):
            if first_text_ms is None:
                first_text_ms = int((time.monotonic() - t0) * 1000)
            engine = "llm"
            parts.append(chunk)
            yield {"type": "delta", "text": chunk}
    except Exception:
        pass

    full_text = _clean_llm_output("".join(parts))

    if chart_res:
        fb_card, fb_body = advisor._chart_deterministic_summary(chart_res, "pragmatic")
        fb_card["followups"] = []
        final_text = full_text or fb_body
        if not full_text:
            yield {"type": "delta", "text": final_text}
        yield {
            "type": "done",
            "engine": engine,
            "chart": chart_res,
            "macro": None,
            "kelly": None,
            "card": fb_card,
            "text": final_text,
            "meta": {
                "first_text_ms": first_text_ms if first_text_ms is not None else int((time.monotonic() - t0) * 1000),
                "duration_ms": int((time.monotonic() - t0) * 1000),
            },
        }
        return

    if macro_res:
        final_text = full_text or macro_fred.format_macro_markdown(macro_res)
        if not full_text:
            yield {"type": "delta", "text": final_text}
        yield {
            "type": "done",
            "engine": engine,
            "chart": None,
            "macro": macro_res,
            "kelly": None,
            "card": None,
            "text": final_text,
            "meta": {
                "first_text_ms": first_text_ms if first_text_ms is not None else int((time.monotonic() - t0) * 1000),
                "duration_ms": int((time.monotonic() - t0) * 1000),
            },
        }
        return

    if kelly_res:
        final_text = full_text or kelly_bridge.format_kelly_markdown(kelly_res)
        if not full_text:
            yield {"type": "delta", "text": final_text}
        yield {
            "type": "done",
            "engine": engine,
            "chart": None,
            "macro": None,
            "kelly": kelly_res,
            "card": None,
            "text": final_text,
            "meta": {
                "first_text_ms": first_text_ms if first_text_ms is not None else int((time.monotonic() - t0) * 1000),
                "duration_ms": int((time.monotonic() - t0) * 1000),
            },
        }
        return

    if wealth_day_res:
        final_text = full_text or (
            "**已为你打开「财富日 · 一页纸操作手册」交互工作卡（纯本地计算，零数据上传）。**\n\n"
            "- 先填你的真实月花销、流动现金和投资额，立刻算出**自由月数**与 **50% 暴跌压力测试**；\n"
            "- 勾选 6 项**归零审计红线** + 做完 6 题**诚实镜子**，确定你是「指数建设者 / 核心加信念 / 商业分析师」；\n"
            "- 最后一键导出可打印的**《一页纸个人财富操作手册》+《−30% 崩盘信》**，今天只写规矩，严禁交易。\n\n"
            "> 仅为个人财务整理与纪律演练工具，不构成投资建议。"
        )
        if not full_text:
            yield {"type": "delta", "text": final_text}
        yield {
            "type": "done",
            "engine": engine,
            "chart": None,
            "macro": None,
            "kelly": None,
            "wealth_day": wealth_day_res,
            "card": None,
            "text": final_text,
            "meta": {
                "first_text_ms": first_text_ms if first_text_ms is not None else int((time.monotonic() - t0) * 1000),
                "duration_ms": int((time.monotonic() - t0) * 1000),
            },
        }
        return

    if full_text:
        yield {
            "type": "done",
            "engine": engine,
            "chart": None,
            "macro": None,
            "kelly": None,
            "card": None,
            "text": full_text,
            "meta": {
                "first_text_ms": first_text_ms if first_text_ms is not None else int((time.monotonic() - t0) * 1000),
                "duration_ms": int((time.monotonic() - t0) * 1000),
            },
        }
        return

    fallback_text = (
        (f"{tool_err}。\n\n" if tool_err else "")
        + "直接告诉我具体标的（如 `蔚来美股`、`NVDA.US`、`9866.HK`、`600519.SH`、`BTC`）、说 `看看美国宏观数据 FRED`、`测算 NVDA 财报双买凯利` 或 `今天 A 股复盘一下`，我为你现拉数据算清账。"
    )
    yield {"type": "delta", "text": fallback_text}
    yield {
        "type": "done",
        "engine": "deterministic",
        "chart": None,
        "macro": None,
        "kelly": None,
        "card": None,
        "text": fallback_text,
        "meta": {"first_text_ms": int((time.monotonic() - t0) * 1000), "duration_ms": int((time.monotonic() - t0) * 1000)},
    }


def handle_chat(body: dict[str, Any]) -> dict[str, Any]:
    """Non-streaming helper collecting stream_public_chat into a single JSON response."""
    last_done: dict[str, Any] = {}
    chart: dict[str, Any] | None = None
    macro: dict[str, Any] | None = None
    kelly: dict[str, Any] | None = None
    wealth_day_obj: dict[str, Any] | None = None
    chunks: list[str] = []
    for ev in stream_public_chat(body):
        et = ev.get("type")
        if et == "error":
            raise ValueError(str(ev.get("error") or "请求无效"))
        if et == "chart_card" and ev.get("chart"):
            chart = ev["chart"]
        elif et == "macro_card" and ev.get("macro"):
            macro = ev["macro"]
        elif et == "kelly_card" and ev.get("kelly"):
            kelly = ev["kelly"]
        elif et == "wealth_day_card" and ev.get("wealth_day"):
            wealth_day_obj = ev["wealth_day"]
        elif et == "delta":
            chunks.append(str(ev.get("text") or ""))
        elif et == "done":
            last_done = ev
    return {
        "engine": last_done.get("engine") or "deterministic",
        "chart": last_done.get("chart") or chart,
        "macro": last_done.get("macro") or macro,
        "kelly": last_done.get("kelly") or kelly,
        "wealth_day": last_done.get("wealth_day") or wealth_day_obj,
        "card": last_done.get("card"),
        "text": last_done.get("text") if last_done.get("text") is not None else "".join(chunks),
        "meta": last_done.get("meta") or {},
    }


class PublicHandler(BaseHTTPRequestHandler):
    server_version = "TaozhuPublicAPI/3"

    def _authorized(self) -> bool:
        if not TOKEN:
            return False
        auth = self.headers.get("Authorization", "")
        got = auth[7:].strip() if auth.startswith("Bearer ") else self.headers.get("X-Taozhu-Token", "").strip()
        if got and hmac.compare_digest(got, TOKEN):
            return True
        self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
        return False

    def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_json(self, status: int, payload: Any) -> None:
        self._send_bytes(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _send_sse(self, events) -> None:
        self.send_response(HTTPStatus.OK)
        for key, value in (
            ("Content-Type", "text/event-stream; charset=utf-8"),
            ("Cache-Control", "no-cache, no-transform"),
            ("X-Accel-Buffering", "no"),
            ("X-Content-Type-Options", "nosniff"),
        ):
            self.send_header(key, value)
        self.end_headers()
        for event in events:
            try:
                self.wfile.write(f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode("utf-8"))
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                break

    def _read_json(self, max_bytes: int = 256_000) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > max_bytes:
            raise ValueError("请求体为空或过大")
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/health":
            st = advisor.advisor_status()
            return self._send_json(HTTPStatus.OK, {
                "ok": True,
                "engine": st["engine"],
                "connected": st["connected"],
                "engine_label": "巴菲特本地直连引擎（出图 + FRED宏观 + Kelly v2）" if st["connected"] else "巴菲特确定性出图引擎",
            })
        if not self._authorized():
            return
        if path == "/macro":
            refresh = (parse_qs(parsed.query).get("refresh") or ["0"])[0] == "1"
            return self._send_json(HTTPStatus.OK, macro_fred.fetch_macro_snapshot(refresh=refresh))
        if path == "/chart-image":
            name = (parse_qs(parsed.query).get("name") or [""])[0]
            target = charts_bridge.safe_chart_image_path(name)
            if not target:
                return self._send_json(HTTPStatus.NOT_FOUND, {"error": "chart image not found"})
            return self._send_bytes(HTTPStatus.OK, target.read_bytes(), "image/png")
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        if not self._authorized():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path == "/followups":
                body = self._read_json(64_000)
                items = advisor.generate_followups(
                    str(body.get("question") or ""),
                    str(body.get("answer") or ""),
                    symbol=str(body.get("symbol") or ""),
                    chart_title=str(body.get("chart_title") or ""),
                )
                return self._send_json(HTTPStatus.OK, {"followUps": items})

            if path == "/chat":
                body = self._read_json(256_000)
                accept = (self.headers.get("Accept") or "").lower()
                wants_stream = "text/event-stream" in accept or (parse_qs(parsed.query).get("stream") == ["1"])
                if wants_stream:
                    return self._send_sse(stream_public_chat(body))
                return self._send_json(HTTPStatus.OK, handle_chat(body))

            return self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def log_message(self, fmt: str, *args: object) -> None:
        return


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("TAOZHU_PUBLIC_TOKEN is required")
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), PublicHandler)
    print(f"Taozhu Public API v3 listening on 127.0.0.1:{PORT}", flush=True)
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
