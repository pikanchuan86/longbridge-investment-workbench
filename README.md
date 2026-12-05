# Longbridge Investment Workbench

本地、只读、可审计的个人美港股投资分析与复盘工作台。核心运行仅依赖 **Python 3.9+ 标准库** 与原生 HTML/CSS/JavaScript，无重型后端或前端构建链。

> **免责声明 / Disclaimer**：本项目仅用于个人账户数据整理、风险量化与研究复盘，**不提供任何投资建议，不包含任何下单、改单、撤单或交易解锁能力**。所有估值假设、风险模型与筛选指标均为确定性计算工具，投资风险由使用者自行承担。

---

## 核心特性

### 1. 严格只读与本机安全边界
- **只读白名单**：Longbridge CLI 包装器（`app/longbridge_client.py`）仅放行查询类只读命令，绝不调用交易接口。
- **本机同源防护**：HTTP 服务仅监听 `127.0.0.1:8765`，严格校验 `Host`、`Origin` 与 `Sec-Fetch-Site`，设置 `Cross-Origin-Resource-Policy: same-origin`、`CSP`、`X-Frame-Options: DENY`，且在 HTTP 模式下禁止暴露离线嵌入脚本 `embedded.js`。
- **缺失不填零、口径透明**：账户来源时间与交易所行情时间分离；无实时报价的美股期权不会回退成本价或漏乘合约乘数伪造浮亏；多券商保证金不互相抵充；净资产变化绝不冒充投资收益率。

### 2. 账户对账、风险量化与日期对齐 Beta
- **逐券商对账**：分别核对持仓市值、净资产、汇率覆盖与盈亏口径，对无实时报价期权明确拆出券商端隐含估值残差。
- **日期对齐 Beta**：`app/risk.py` 保留每段收益的起止交易日期，仅配对完全一致的收益区间，输出有效配对样本数与最后配对日；缺价、停牌或重复日期绝不跨日拼接。
- **组合风险与压力测试**：风险簇集中度、HHI、空头期权指派名义额、期权到期倒计时告警（≤30 天 / ≤14 天）以及多情景压力测试。

### 3. 持仓单标的复盘、研究库与资金流水 CSV 导入
- **持仓单标的复盘工作区**：在账户页直接聚合持仓风险、期权到期提醒、最新研报正文预览、理由卡（核心论据/证伪条件/监控指标/复核日期）与一键带入决策计划；后台 30 秒快照轮询自动保留未保存草稿。
- **研报采集与严格估值适用性**：DCF 与市销率仅在明确配置参数、依据、币种与财报期间且现金流为正时计算；负 FCF 拒绝套用持续增长模型。
- **券商资金流水 CSV 文件导入**：支持直接上传 `.csv/.tsv/.txt`（UTF-8 / GB18030 自动识别）、自动检测中英文券商表头与交互式列映射、显式导出时区换算、稳定去重指纹、表格预览，并在确认完整区间后计算 **Modified Dietz** 资金流调整后收益率。

### 4. 可靠性与存储治理
- **每日自动备份与隔离恢复校验**：通过 SQLite online backup API 每日自动生成一致性单文件备份（`0600` 权限），复制到临时目录校验 `integrity_check`、`foreign_key_check`、全表行数与 SHA-256 后原子发布，并按“近 14 天每日 + 历史近 26 周每周 1 份”自动轮转（不删手工及 `pre-*` 恢复点）。
- **K 线配额保护与鉴权熔断**：月度历史 K 线信号回填默认上限 `250` 个唯一标的，命中 `301607` 自动暂停至下月重置；遇 `401102` 令牌失效立即熔断下游调用，避免重复刷错。
- **无损压缩与自动清理**：历史快照以 `.json.gz` 原子归档；单轮刷新去重写入精简 `nav_snapshots`；自动清理过期缓存与已完成任务文件。

---

## 快速体验（无需券商账号）

只需 Python 3.9+，即可用内置虚构演示数据启动完整交互式看板（写入均在临时目录，不访问外部网络）：

```bash
python3 tests/serve_fixture.py
```

随后在浏览器打开：<http://127.0.0.1:8876>

---

## 接入真实账户（只读模式）

1. **安装并登录只读 Longbridge CLI**（确保 `longbridge` 在 `PATH` 中，凭证由 CLI 自身管理，本项目不保存任何密钥）。
2. **创建个人配置**（`config/settings.json` 已被 `.gitignore` 忽略，不会被提交）：

```bash
cp config/settings.example.json config/settings.json
```

3. **首次全量刷新并启动本地服务**：

```bash
./start.sh
```

在浏览器打开：<http://127.0.0.1:8765>

> 如需后台常驻（仅启动 Web 服务并由内部定时每 30 分钟只读刷新），可使用 `./launchd-start.sh`。

### 可选外部通知钩子
默认 `alerts.enabled` 为 `false`（仅在页面内展示告警）。如需接入自定义通知 CLI，可通过环境变量配置，不在源码中写死任何本机路径或群组 ID：

- `WORKBENCH_NOTIFY_CMD`：自定义发送命令模板，或配合 `WORKBENCH_HERMES_PYTHON` / `WORKBENCH_HERMES_HOME` / `WORKBENCH_HERMES_PROFILE` 使用。

---

## 目录结构

```text
app/
  core.py                # 路径、配置加载、原子写入（含 gzip）
  longbridge_client.py   # 只读 Longbridge CLI 白名单包装器与错误分类
  futu_client.py         # 可选只读 Futu OpenD 适配（默认关闭）
  normalize.py           # 账户归一化、美股期权乘数/无报价校验与数据质量对账
  risk.py                # 日期对齐 Beta、波动率、集中度、期权风险与压力测试
  market.py              # 四层市场评分、FRED/美国财政部利率源与两因子代理回放
  opportunities.py       # 异动大单拆单识别与前瞻收益计算
  signal_store.py        # 信号审计入库与回填队列
  research.py            # 研报资料采集与严格估值适用条件引擎
  research_library.py    # 研报索引、状态识别与理由卡存储
  performance.py         # 资金流水 CSV 列映射导入与 Modified Dietz 收益核算
  storage.py             # SQLite 模式、精简净值历史、备份校验与 TTL 清理
  backups.py             # 每日自动备份调度与日/周轮转
  refresh.py             # 分阶段全量刷新、K 线配额保护与鉴权熔断
  quick_refresh.py       # 轻量账户刷新
  refresh_jobs.py        # 串行可终止刷新任务队列
  publishing.py          # 快照原子发布（latest / ui-latest / embedded）
  server.py              # 本机同源 HTTP 服务与全部只读/工作流 API
  alerts.py / notification_queue.py / watchdog.py
dashboard.html / dashboard.css / dashboard.js / dashboard-v4.js / dashboard-bootstrap.js
config/settings.example.json
tests/                   # Python 单元测试、Node DOM 契约测试与 Playwright 浏览器验收
```

---

## 运行测试

所有测试均使用隔离临时目录与合成数据，不依赖实盘数据也不调用真实券商接口：

```bash
# Python 全套单元测试（200+ 项）
python3 -B -m unittest discover -s tests -p 'test_*.py'

# 前端 DOM 契约测试（需 Node.js 18+）
node tests/test_dashboard.cjs
```

---

## License

[MIT](LICENSE)
