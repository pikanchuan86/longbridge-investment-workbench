from __future__ import annotations

import argparse
import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from core import ROOT, decimal, load_config, now_utc, write_json_atomic
from longbridge_client import LongbridgeClient, LongbridgeError


def find_indicator(report: dict[str, Any], field: str) -> list[dict[str, Any]]:
    found = []
    statement_groups = (report.get("list") or {}).values()
    for statement in statement_groups:
        for indicator in statement.get("indicators", []):
            for account in indicator.get("accounts", []):
                if account.get("field") == field:
                    for row in account.get("values", []):
                        value = decimal(row.get("value"))
                        if value is not None:
                            found.append({"period": row.get("period"), "year": row.get("year"), "value": value,
                                          "currency": indicator.get("currency"), "period_end": row.get("fp_end")})
    return found


def dcf_scenarios(fcf: float | None, shares: float | None, assumptions=None) -> list[dict[str, Any]]:
    fcf, shares = decimal(fcf), decimal(shares)
    if fcf is None or fcf <= 0 or shares is None or shares <= 0 or not assumptions:
        return []
    output = []
    for row in assumptions:
        growth, discount, terminal_growth = (decimal(row.get(key)) for key in ("growth", "discount_rate", "terminal_growth"))
        if (not row.get("scenario") or any(v is None for v in (growth, discount, terminal_growth))
                or growth <= -1 or terminal_growth <= -1 or discount <= 0 or discount <= terminal_growth):
            return []
        try:
            projected = fcf
            present_value = 0.0
            for year in range(1, 6):
                projected *= 1 + growth
                present_value += projected / ((1 + discount) ** year)
            terminal = projected * (1 + terminal_growth) / (discount - terminal_growth)
            value = present_value + terminal / ((1 + discount) ** 5)
            if decimal(value) is None or decimal(value / shares) is None:
                return []
        except (OverflowError, ZeroDivisionError):
            return []
        output.append({"scenario": row["scenario"], "fcf_growth_5y": growth, "discount_rate": discount,
                       "terminal_growth": terminal_growth, "equity_value_before_net_cash": round(value, 2),
                       "value_per_share_before_net_cash": round(value / shares, 2)})
    return output


def valuation_status(spec, financial, currency, shares):
    if not spec or not spec.get("basis") or not spec.get("applicability"):
        return "未建模：缺少该标的的适用性说明、参数依据与情景假设。"
    try:
        verified = date.fromisoformat(spec.get("verified_at", ""))
    except (TypeError, ValueError):
        return "未建模：缺少有效的假设核验日期。"
    if not 0 <= (now_utc().date() - verified).days <= 120:
        return "未建模：假设核验日期为未来或已超过 120 天，需重新确认。"
    if not financial or not shares or shares <= 0:
        return "未建模：财务数据或股数不足。"
    if not currency or financial.get("currency") != currency or spec.get("currency") != currency:
        return "未建模：财务、估值假设与报价币种未核对一致。"
    if not financial.get("period") or spec.get("financial_period") != financial["period"]:
        return "未建模：假设未匹配当前财务期间。"
    return None


def valuation_models(symbol, sources, config):
    report = sources["financial_report"]
    fcf_history = find_indicator(report, "NetFreeCashFlow")
    revenue_history = find_indicator(report, "OperatingRevenue")
    quote = sources["quote"][0] if sources["quote"] else {}
    indices = sources["calculated_indices"][0] if sources["calculated_indices"] else {}
    price, market_cap = decimal(quote.get("last")), decimal(indices.get("mktcap"))
    shares = market_cap / price if market_cap and market_cap > 0 and price and price > 0 else None
    currency = quote.get("currency") or indices.get("currency")
    configured = config.get("research", {}).get("valuation_assumptions", {}).get(symbol, {})
    fcf, revenue = (fcf_history or [{}])[0], (revenue_history or [{}])[0]
    dcf_spec, ps_spec = configured.get("dcf", {}), configured.get("ps", {})
    dcf_reason = valuation_status(dcf_spec, fcf, currency, shares)
    if fcf.get("value") is not None and fcf["value"] <= 0:
        dcf_reason = "不适用：自由现金流非正，需要显式扭亏路径，不能套用持续增长 DCF。"
    dcf = [] if dcf_reason else dcf_scenarios(fcf.get("value"), shares, dcf_spec.get("scenarios"))
    if not dcf and not dcf_reason:
        dcf_reason = "未建模：DCF 情景缺失或参数无效，折现率必须高于永续增长率。"
    ps_reason = valuation_status(ps_spec, revenue, currency, shares)
    if revenue.get("value") is not None and revenue["value"] <= 0:
        ps_reason = "不适用：营收非正，不能计算市销率估值。"
    ps_rows = []
    if not ps_reason:
        for row in ps_spec.get("scenarios", []):
            multiple = decimal(row.get("target_ps"))
            if not row.get("scenario") or multiple is None or multiple <= 0:
                ps_rows = []
                break
            value = decimal(revenue["value"] * multiple / shares)
            if value is None:
                ps_rows = []
                break
            ps_rows.append({"scenario": row["scenario"], "target_ps": multiple, "value_per_share": round(value, 2)})
        if not ps_rows:
            ps_reason = "未建模：缺少有效的市销率情景倍数。"
    current_ps = (market_cap / revenue["value"] if market_cap and revenue.get("value", 0) > 0
                  and currency and revenue.get("currency") == currency else None)
    return {
        "valuation_version": 2, "currency": currency, "estimated_shares": shares,
        "shares_basis": "市值÷报价推算，未独立核验稀释股数",
        "revenue_history": revenue_history[:10], "net_profit_history": find_indicator(report, "NetProfit")[:10],
        "fcf_history": fcf_history[:10], "net_margin_history": find_indicator(report, "NetProfitMargin")[:10],
        "dcf": dcf, "dcf_status": dcf_reason or "假设敏感性，待人工核验，不是目标价",
        "dcf_assumptions": dcf_spec,
        "revenue_multiple": {"current_ps": current_ps, "scenarios": ps_rows,
                             "status": ps_reason or "假设敏感性，待人工核验，不是目标价", "assumptions": ps_spec},
        "dcf_warning": "简化现金流敏感性；FCFF/FCFE 口径、净现金、股权激励、周期性与股数尚需独立核验，不直接代表股权价值。",
    }


def call(client: LongbridgeClient, errors: list[dict[str, str]], command: str, args: list[str], default: Any) -> Any:
    try:
        return client.run(command, args)
    except LongbridgeError as exc:
        errors.append({"module": command, "error": str(exc)})
        return default


def collect(symbol: str) -> dict[str, Any]:
    symbol = symbol.strip().upper()
    client = LongbridgeClient(timeout=60)
    errors: list[dict[str, str]] = []
    quote = call(client, errors, "quote", [symbol], [])
    indices = call(client, errors, "calc-index", [symbol, "--fields", "pe,pb,dps_rate,mktcap,ytd_change_rate"], [])
    report = call(client, errors, "financial-report", [symbol, "--kind", "ALL", "--report", "af"], {})
    rating = call(client, errors, "institution-rating", [symbol], {})
    payload = {
        "schema_version": 1,
        "symbol": symbol,
        "generated_at": now_utc().isoformat(),
        "sources": {
            "quote": quote,
            "calculated_indices": indices,
            "financial_report": report,
            "institution_rating": rating,
            "eps_forecast": call(client, errors, "forecast-eps", [symbol], {}),
            "valuation": call(client, errors, "valuation", [symbol], {}),
            "company": call(client, errors, "company", [symbol], {}),
            "operating": call(client, errors, "operating", [symbol], {}),
            "news": call(client, errors, "news", [symbol, "--count", "12"], []),
            "filings": call(client, errors, "filing", [symbol, "--count", "12"], []),
        },
        "errors": errors,
    }
    payload["model"] = valuation_models(symbol, payload["sources"], load_config())
    return payload


def markdown(payload: dict[str, Any]) -> str:
    s = payload["sources"]
    quote = s["quote"][0] if s["quote"] else {}
    indices = s["calculated_indices"][0] if s["calculated_indices"] else {}
    company = s["company"][0] if isinstance(s["company"], list) and s["company"] else s["company"] or {}
    rating = (s["institution_rating"] or {}).get("analyst", {})
    lines = [
        f"# {payload['symbol']} 九章研究底稿",
        "",
        f"> 数据时间：{payload['generated_at']}。本文件由确定性数据流水线生成；`我的判断` 部分留给 Codex 基于证据完成。不是投资建议。",
        "",
        "## 1. 一页结论",
        "",
        "- 估值判断：待完成（低估 / 合理 / 高估）",
        "- 行动判断：待完成（买入 / 观望 / 规避）",
        f"- 现价：{quote.get('last', '未获取到')}；年初至今：{indices.get('ytd_change_rate', '未获取到')}%（来源：Longbridge，数据时间同上）",
        "- 我的判断：待基于下列事实完成。",
        "",
        "## 2. 生意与护城河",
        "",
        f"- 公司：{company.get('company_name') or company.get('name') or '未获取到'}",
        f"- 行业：{company.get('category') or (company.get('sector') if company.get('sector') not in (0, '0') else None) or '未获取到'}；简介：{company.get('profile', '未获取到')}",
        "- 我的判断：待补充客户、竞争优势及可持续性。",
        "",
        "## 3. 行业与竞争",
        "",
        "- 事实：Longbridge 公司资料与估值同行数据已保存在同名 `.json` 原始底稿。",
        "- 我的判断：待完成市场结构、周期和竞争者分析。",
        "",
        "## 4. 财务质量",
        "",
        "| 指标 | 最新历史值 | 期间 |",
        "|---|---:|---|",
    ]
    for label, key in (("营收", "revenue_history"), ("净利润", "net_profit_history"), ("自由现金流", "fcf_history"), ("净利率", "net_margin_history")):
        values = payload["model"][key]
        row = values[0] if values else {}
        lines.append(f"| {label} | {row.get('value', '未获取到')} | {row.get('period', '—')} |")
    lines += [
        "",
        "## 5. 最新季度与预期差",
        "",
        "- 年度财务历史已采集；最新季度需要 Codex 从最新财报/公告正文核验后补充，禁止只凭新闻摘要。",
        "",
        "## 6. 三种估值",
        "",
        f"- 相对估值：PE {indices.get('pe', '未获取到')}；PB {indices.get('pb', '未获取到')}（Longbridge）",
        "- DCF 状态：" + payload["model"].get("dcf_status", "历史模型待复核"),
        "- 计价币种：" + str(payload["model"].get("currency") or "未核对") + "；股数：" + payload["model"].get("shares_basis", "未核对"),
        "- DCF 适用条件与依据：" + json.dumps(payload["model"].get("dcf_assumptions", {}), ensure_ascii=False),
        "",
        "| 情景 | 5 年 FCF 增长 | 折现率 | 永续增长 | 每股价值（未调净现金） |",
        "|---|---:|---:|---:|---:|",
    ]
    for row in payload["model"]["dcf"]:
        lines.append(f"| {row['scenario']} | {row['fcf_growth_5y']:.1%} | {row['discount_rate']:.1%} | {row['terminal_growth']:.1%} | {row['value_per_share_before_net_cash']} |")
    if not payload["model"]["dcf"]:
        lines.append("| 不计算：适用条件或参数未满足 | — | — | — | — |")
    lines += ["", f"- 市销率状态：{payload['model']['revenue_multiple'].get('status', '历史模型待复核')}。",
              f"- 当前 P/S：{payload['model']['revenue_multiple']['current_ps'] or '未核对币种或数据不足'}。",
              "- 市销率适用条件与依据：" + json.dumps(payload['model']['revenue_multiple'].get('assumptions', {}), ensure_ascii=False)]
    for row in payload["model"]["revenue_multiple"]["scenarios"]:
        lines.append(f"  - {row['scenario']}：目标 P/S {row['target_ps']}×，对应每股 {row['value_per_share']}。")
    target = rating.get("target") or {}
    lines += [
        "",
        f"- 卖方目标价分布：{target.get('lowest_price', '未获取到')}–{target.get('highest_price', '未获取到')}，仅作第三种交叉参考。",
        f"- 限制：{payload['model']['dcf_warning']}",
        "",
        "## 7. 多空对照",
        "",
        "- 最强多头论据：待从财报和经营数据提炼。",
        "- 最强空头论据：待从证伪条件和估值风险提炼。",
        "- 我的判断：待完成关键分歧。",
        "",
        "## 8. 催化剂与风险",
        "",
    ]
    for item in s["news"][:8]:
        stamp = datetime.fromtimestamp(int(item.get("published_at", 0)), tz=timezone.utc).date() if item.get("published_at") else "—"
        lines.append(f"- {stamp} [{item.get('title', '无标题')}]({item.get('url', '')})")
    lines += ["", "最新监管文件：", ""]
    for item in s["filings"][:8]:
        url = (item.get("file_urls") or [""])[0]
        lines.append(f"- [{item.get('title', '无标题')}]({url})")
    lines += [
        "",
        "## 9. 决策与监控",
        "",
        "- 如果今天这是一笔现金，我会买吗：待完成。",
        "- 3–5 个可验证指标：待完成。",
        "- 证伪条件：待完成。",
        "",
        "## 数据冲突与缺失",
        "",
    ]
    if payload["errors"]:
        lines += [f"- {row['module']}：未获取到（{row['error']}）" for row in payload["errors"]]
    else:
        lines.append("- 本次采集接口无错误；不同来源的口径仍需在形成投资结论前人工复核。")
    return "\n".join(lines) + "\n"


def generate(symbol: str) -> dict[str, Any]:
    """Generate a report for the CLI and the local dashboard."""
    normalized = symbol.strip().upper()
    if not normalized or len(normalized) > 32 or "." not in normalized:
        raise ValueError("请输入带市场后缀的标的，例如 NVDA.US")
    if not all(char.isalnum() or char in ".-_" for char in normalized):
        raise ValueError("标的格式无效")
    payload = collect(normalized)
    stamp = now_utc().strftime("%Y%m%d-%H%M%S")
    reports = ROOT / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    base = reports / f"{payload['symbol'].replace('.', '-')}-{stamp}"
    evidence = base.with_suffix(".json")
    report = base.with_suffix(".md")
    write_json_atomic(evidence, payload)
    report.write_text(markdown(payload), encoding="utf-8")
    report.chmod(0o600)
    return {
        "symbol": payload["symbol"],
        "report": str(report),
        "report_name": report.name,
        "evidence": str(evidence),
        "evidence_name": evidence.name,
        "errors": payload["errors"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="生成九章个股研究底稿和原始证据包")
    parser.add_argument("symbol")
    args = parser.parse_args()
    print(json.dumps(generate(args.symbol), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
