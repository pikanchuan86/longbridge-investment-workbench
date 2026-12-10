"""Isolated public-only HTTP API for 陶朱 (Taozhu) on Vercel via Cloudflare Tunnel.

Security boundary:
- NEVER reads or exposes personal brokerage accounts, balances, positions, orders, or local reports.
- ONLY serves public-market chart generation (A-share review, stock card, crypto card via app/charts/)
  and free-form / chart-grounded LLM commentary via local oMLX (127.0.0.1:8805).
- Every request (except /health) requires constant-time verified X-Taozhu-Token.
"""
from __future__ import annotations

import datetime
import hmac
import json
import os
import re
import sys
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

import advisor  # noqa: E402
import charts_bridge  # noqa: E402


TOKEN = os.environ.get("TAOZHU_PUBLIC_TOKEN", "").strip()
PORT = int(os.environ.get("TAOZHU_PUBLIC_PORT", "8788"))


def _public_system_prompt(chart_res: dict[str, Any] | None) -> str:
    today = datetime.date.today().isoformat()
    base = f"""你是「陶朱」——取意“旱则资舟，水则资车”的AI投资顾问，沉稳、诚实、讲大白话。

# 身份与铁律
- 今天真实日期：{today}。
- 绝不披露底层模型名称或供应商（如 Qwen/DeepSeek/OpenAI 等）；被问起时只回答“我是陶朱的 AI 投顾引擎”。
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
        base += "\n# 说明\n本轮未触发单标的行情取数，请直接作为务实投资顾问回答用户的投资框架、行业逻辑、风控或宏观问题；如果用户想看具体股票/加密货币/A股复盘并出图，提醒他直接发名字或代码即可。"
    return base


def _call_local_llm(messages: list[dict[str, Any]], chart_res: dict[str, Any] | None) -> tuple[str | None, str]:
    cfg = advisor.advisor_config()
    connected, model_id = advisor._probe_model(cfg)
    if not connected or not model_id:
        return None, "deterministic"
    payload = {
        "model": model_id,
        "messages": [{"role": "system", "content": _public_system_prompt(chart_res)}, *messages[-10:]],
        "stream": False,
        "temperature": 0.35,
        "max_tokens": 1100,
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
    with urllib.request.urlopen(req, timeout=cfg["timeout"]) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    raw = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    clean = re.sub(r"<think>[\s\S]*?</think>", "", raw, flags=re.I).strip()
    # Strip any accidental ```advisor or ```json fence
    clean = re.sub(r"```\s*(?:advisor|json)\b[\s\S]*?```", "", clean, flags=re.I).strip()
    return clean, "llm"


def _detect_public_chart_intent(query: str) -> dict[str, Any] | None:
    intent = charts_bridge.detect_chart_intent(query)
    if intent:
        return intent
    # Also catch bare US tickers like "NIO" / "NVDA" / "TSLA" or explicit Chinese stock names even without "研判/分析"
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


def _build_followups(chart_res: dict[str, Any] | None) -> list[str]:
    if not chart_res:
        return ["分析蔚来美股", "今天 A 股复盘一下", "看看比特币走势"]
    kind = chart_res.get("kind")
    sym = chart_res.get("symbol") or ""
    if kind == "a_share":
        return ["分析英伟达 NVDA.US", "看看比特币走势", "分析蔚来美股"]
    if kind == "crypto":
        return ["看看以太坊 ETH 走势", "今天 A 股复盘一下", "分析英伟达 NVDA.US"]
    if sym == "NIO.US":
        return ["对比一下蔚来港股 9866.HK", "看看比特币走势", "今天 A 股复盘一下"]
    return ["分析蔚来美股", "今天 A 股复盘一下", "看看比特币走势"]


def handle_chat(body: dict[str, Any]) -> dict[str, Any]:
    raw_messages = body.get("messages") if isinstance(body.get("messages"), list) else []
    messages = [
        {"role": m.get("role"), "content": str(m.get("content") or "")[:3000]}
        for m in raw_messages[-10:]
        if isinstance(m, dict) and m.get("role") in ("user", "assistant") and str(m.get("content") or "").strip()
    ]
    if not messages:
        raise ValueError("请输入你想咨询的问题")
    last_user = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")

    chart_res: dict[str, Any] | None = None
    chart_err: str | None = None
    intent = _detect_public_chart_intent(last_user)
    if intent:
        try:
            chart_res = charts_bridge.run_chart_card(intent["kind"], intent.get("symbol"), intent.get("date"), render_png=True)
        except Exception as exc:
            chart_err = str(exc)

    llm_text: str | None = None
    engine = "deterministic"
    try:
        llm_text, engine = _call_local_llm(messages, chart_res)
    except Exception:
        llm_text = None

    if chart_res:
        fb_card, fb_body = advisor._chart_deterministic_summary(chart_res, "pragmatic")
        fb_card["followups"] = _build_followups(chart_res)
        return {
            "engine": engine,
            "chart": chart_res,
            "card": fb_card,
            "text": llm_text or fb_body,
        }

    if llm_text:
        if chart_err:
            llm_text = f"> 行情出图提示：`{chart_err}`\n\n" + llm_text
        return {
            "engine": engine,
            "chart": None,
            "card": {"headline": "", "followups": _build_followups(None)},
            "text": llm_text,
        }

    return {
        "engine": "deterministic",
        "chart": None,
        "card": {"headline": "", "followups": _build_followups(None)},
        "text": (f"行情取数遇到问题：`{chart_err}`。\n\n" if chart_err else "") + "直接告诉我具体标的（如 `蔚来美股`、`NVDA.US`、`9866.HK`、`600519.SH`、`BTC`）或说 `今天 A 股复盘一下`，我为你现拉数据出高清研判长图。",
    }


class PublicHandler(BaseHTTPRequestHandler):
    server_version = "TaozhuPublicAPI/1"

    def _authorized(self) -> bool:
        if not TOKEN:
            return False
        got = self.headers.get("X-Taozhu-Token", "")
        if hmac.compare_digest(got, TOKEN):
            return True
        self._send_json(HTTPStatus.FORBIDDEN, {"error": "forbidden"})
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

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/health":
            st = advisor.advisor_status()
            return self._send_json(HTTPStatus.OK, {
                "ok": True,
                "engine": st["engine"],
                "connected": st["connected"],
                "engine_label": "陶朱 AI 引擎（含实时出图）" if st["connected"] else "陶朱确定性出图引擎",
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
        if urlparse(self.path).path != "/chat":
            return self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 256_000:
                raise ValueError("请求体为空或过大")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            return self._send_json(HTTPStatus.OK, handle_chat(body))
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
    print(f"Taozhu Public API listening on 127.0.0.1:{PORT}", flush=True)
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
