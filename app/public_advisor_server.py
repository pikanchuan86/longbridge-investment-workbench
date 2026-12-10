"""Isolated public-only HTTP API for 陶朱 (Taozhu) on Vercel via permanent Cloudflare Tunnel bridge.

Security boundary:
- NEVER reads or exposes personal brokerage accounts, balances, positions, orders, or local reports.
- ONLY serves public-market chart generation (A-share review, stock card, crypto card via app/charts/)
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
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Generator
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

import advisor  # noqa: E402
import charts_bridge  # noqa: E402


TOKEN = os.environ.get("TAOZHU_PUBLIC_TOKEN", "").strip()
PORT = int(os.environ.get("TAOZHU_PUBLIC_PORT", "8788"))


def _public_system_prompt(chart_res: dict[str, Any] | None) -> str:
    today = datetime.date.today().isoformat()
    base = f"""你是「陶朱」——取意“旱则资舟，水则资车”的 AI 投资顾问，沉稳、诚实、讲大白话。

# 身份与铁律（最高优先级）
- 今天真实日期：{today}。
- 绝不披露底层模型名称或供应商（如 Qwen/千问/DeepSeek/OpenAI/GPT/Kimi/Claude 等）；被问起时只回答“我是陶朱”。
- 严禁给买卖指令或预测精确股价；每次分析末尾自然注明“仅为数据复盘，不构成投资建议”。
- 严禁编造行情数字、财报数据或新闻；没有取到的数字就明说“未取到”。
- 回答先给一句加粗的核心结论，再分 3–4 条精炼要点展开（200–420 字），语气像一位经验老道、敢说真话的真人顾问，不要输出 JSON 代码块，也不要输出 `<think>`。
"""
    if chart_res:
        base += (
            "\n# 本轮确定性研判出图事实（唯一数据来源，高清研判长图已同步展示给用户，请严格基于下方数字与近 30 天新闻写点评，点出关键价位、同形态样本局限与风险点）\n"
            + json.dumps(chart_res.get("brief") or chart_res.get("card_data") or {}, ensure_ascii=False)
        )
    else:
        base += (
            "\n# 说明\n本轮未触发单标的行情取数，请直接作为务实投资顾问回答用户的投资框架、行业逻辑、风控、仓位纪律或宏观问题；"
            "如果用户想看具体股票/加密货币/A股复盘并出图，提醒他直接发名字或代码即可。"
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
    stop_words = {"AI", "US", "HK", "SH", "SZ", "PE", "PB", "IV", "MA", "ETF", "GDP", "CPI", "FED", "USD", "HKD", "CNY", "RMB", "FOMO"}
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
) -> Generator[str, None, None]:
    cfg = advisor.advisor_config()
    connected, model_id = advisor._probe_model(cfg)
    if not connected or not model_id:
        return
    full_messages = [{"role": "system", "content": _public_system_prompt(chart_res)}, *messages[-10:]]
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

    # 0ms identity-boundary guard (never hits LLM, never leaks underlying model/provider)
    if advisor.is_model_identity_question(last_user):
        ans = advisor.public_identity_answer()
        elapsed = int((time.monotonic() - t0) * 1000)
        yield {"type": "meta", "engine": "identity_guard"}
        yield {"type": "delta", "text": ans}
        yield {
            "type": "done",
            "engine": "identity_guard",
            "chart": None,
            "card": None,
            "text": ans,
            "meta": {"first_text_ms": elapsed, "duration_ms": elapsed},
        }
        return

    chart_res: dict[str, Any] | None = None
    chart_err: str | None = None
    intent = _detect_public_chart_intent(last_user)
    if intent:
        yield {"type": "status", "text": "正在拉取实时行情并生成高清研判长图…"}
        try:
            chart_res = charts_bridge.run_chart_card(intent["kind"], intent.get("symbol"), intent.get("date"), render_png=True)
            yield {"type": "chart_card", "chart": chart_res}
        except Exception as exc:
            chart_err = str(exc)
    else:
        yield {"type": "status", "text": "陶朱正在思量…"}

    parts: list[str] = []
    first_text_ms: int | None = None
    engine = "deterministic"

    if chart_err and not chart_res:
        prefix = f"> 行情出图提示：`{chart_err}`\n\n"
        parts.append(prefix)
        first_text_ms = int((time.monotonic() - t0) * 1000)
        yield {"type": "delta", "text": prefix}

    try:
        for chunk in _stream_local_llm(messages, chart_res):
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
        fb_card["followups"] = []  # Contextual follow-ups come from /followups, never hardcoded boilerplate
        final_text = full_text or fb_body
        if not full_text:
            yield {"type": "delta", "text": final_text}
        yield {
            "type": "done",
            "engine": engine,
            "chart": chart_res,
            "card": fb_card,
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
            "card": None,
            "text": full_text,
            "meta": {
                "first_text_ms": first_text_ms if first_text_ms is not None else int((time.monotonic() - t0) * 1000),
                "duration_ms": int((time.monotonic() - t0) * 1000),
            },
        }
        return

    fallback_text = (
        (f"行情取数遇到问题：`{chart_err}`。\n\n" if chart_err else "")
        + "直接告诉我具体标的（如 `蔚来美股`、`NVDA.US`、`9866.HK`、`600519.SH`、`BTC`）或说 `今天 A 股复盘一下`，我为你现拉数据出高清研判长图。"
    )
    yield {"type": "delta", "text": fallback_text}
    yield {
        "type": "done",
        "engine": "deterministic",
        "chart": None,
        "card": None,
        "text": fallback_text,
        "meta": {"first_text_ms": int((time.monotonic() - t0) * 1000), "duration_ms": int((time.monotonic() - t0) * 1000)},
    }


def handle_chat(body: dict[str, Any]) -> dict[str, Any]:
    """Non-streaming helper collecting stream_public_chat into a single JSON response."""
    last_done: dict[str, Any] = {}
    chart: dict[str, Any] | None = None
    chunks: list[str] = []
    for ev in stream_public_chat(body):
        et = ev.get("type")
        if et == "error":
            raise ValueError(str(ev.get("error") or "请求无效"))
        if et == "chart_card" and ev.get("chart"):
            chart = ev["chart"]
        elif et == "delta":
            chunks.append(str(ev.get("text") or ""))
        elif et == "done":
            last_done = ev
    return {
        "engine": last_done.get("engine") or "deterministic",
        "chart": last_done.get("chart") or chart,
        "card": last_done.get("card"),
        "text": last_done.get("text") if last_done.get("text") is not None else "".join(chunks),
        "meta": last_done.get("meta") or {},
    }


class PublicHandler(BaseHTTPRequestHandler):
    server_version = "TaozhuPublicAPI/2"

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
                "engine_label": "陶朱本地直连引擎（实时流式 + 高清出图）" if st["connected"] else "陶朱确定性出图引擎",
            })
        if not self._authorized():
            return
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
    print(f"Taozhu Public API v2 listening on 127.0.0.1:{PORT}", flush=True)
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
