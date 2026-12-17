# ResearchArtifact 结构化研究产物

`ResearchArtifact` 是报告的结构化版本，用于后续 Dashboard、个股研究页、监控中心、自选股和 Copilot 复用同一份研究结论。

## 目标

首版解决三个问题：

- 把报告结论沉淀为 `thesis`，而不是只依赖 Markdown。
- 每份结构化报告必须带 `invalidation_conditions`，明确什么时候需要推翻或重新评估。
- 证据项统一带 `freshness` 与 `quality_level`，让页面能展示数据新鲜度和可信度。

## 字段

顶层结构：

- `schema_version`：固定为 `research-artifact-v1`。
- `artifact_id`：稳定产物 id，优先使用 `report:<source_report_id>`；尚未持久化时使用 `report:<stock_code>:<query_id>`，避免批量分析中多个股票共享 query id 造成碰撞；无 query id 时回退为 `report:<stock_code>`。
- `source_report_id`：历史报告主键。
- `source_query_id`：分析任务 query id。
- `created_at`：报告创建时间。
- `subject`：标的。
- `thesis`：结构化观点。
- `evidence`：证据列表。
- `invalidation_conditions`：失效条件，至少一条。
- `next_actions`：下一步动作。
- `data_quality`：输入质量摘要。
- `metadata`：低敏扩展字段。

## Thesis

`thesis` 包含：

- `direction`：`bullish` / `bearish` / `neutral` / `unknown`。
- `summary`：核心观点。
- `confidence`：由情绪分换算的置信度。
- `score`：原始情绪分。
- `action` / `action_label`：结构化建议动作。
- `reasons`：支持理由。
- `risks`：主要风险。

## Evidence

`evidence` 包含：

- `source_type`：例如 `analysis_context`、`news`、`fundamental`、`market_structure`。
- `freshness`：`fresh` / `stale` / `unknown`。
- `quality_level`：`good` / `usable` / `limited` / `poor` / `unknown`。
- `source`、`as_of`、`url`、`metadata` 等低敏扩展字段。

时间与新鲜度边界：

- `as_of` 仅来自显式 `provider_timestamp`，保留上游时区；不会用报告创建时间或抓取时间代替行情观测时间。
- `metadata.context_timestamp` 保留 context block 的原始时间语义，`metadata.fetched_at` 单独记录抓取时间。两者都不证明数据是最新的。
- 上游明确 `stale` 时保留 `stale`；仅有 `available`、`fallback`、`partial`、`estimated` 或 `ok` 时，freshness 为 `unknown`，质量状态仍按原逻辑计算。没有统一 TTL，也不把股票交易日规则套用于 24/7 市场。
- 旧报告没有时间字段时继续兼容。当前适配器不根据读取时的时钟重新判断历史证据，也不冻结完整证据快照。

首版适配器会从 `analysis_context_pack_overview.blocks`、新闻摘要、财报、分红和市场结构中提取证据。

## Invalidation

每份 `ResearchArtifact` 必须包含至少一条 `invalidation_conditions`。

首版默认来源：

- `strategy.stop_loss` 生成价格失效条件。
- `strategy.take_profit` 生成止盈复核条件。
- 数据质量限制生成 `data_quality` 失效条件。
- 新闻缺失披露生成 `evidence` 失效条件。
- 如果没有显式条件，生成 `manual:thesis_reassessment` 兜底复核条件。

## 兼容边界

`AnalysisReport` 新增可选字段：

```text
structured_report?: ResearchArtifact | null
```

旧报告可以继续不返回该字段；Web 类型和后端 schema 都按可选字段处理。

当前 Stock Profile API 会从历史详情动态构建该产物；报告生成时冻结并持久化完整 `structured_report` 仍是后续范围。

## 实现入口

后端：

- Schema：`api/v1/schemas/research_artifact.py`
- Helper：`src/services/research_artifact_service.py`
- 测试：`tests/test_research_artifact_service.py`

Web：

- 类型：`apps/dsa-web/src/types/researchArtifact.ts`
- `AnalysisReport.structuredReport`：可选消费入口

## 后续接入

1. 报告生成链路在持久化时写入 `structured_report`。
2. 个股研究页直接读取 `thesis`、`evidence` 和 `invalidation_conditions`。
3. 监控中心把失效条件转成可编辑规则。
4. Dashboard 的 What Changed 可以比较两份 `ResearchArtifact` 的 thesis 与 evidence 差异。

## GitHub Actions 美股日报读取协议

本节适用于 `.github/workflows/00-daily-analysis.yml` 上传的 ZIP，使用数字 `schema_version=1`。前文的 `research-artifact-v1` 属于应用内研究页，两者分开解析。

### 外部读取顺序

1. 通过有 Actions 读取权限的连接请求 `GET /repos/{owner}/{repo}/actions/runs?branch=main&status=completed&per_page=5&page=1`。从第 1 页开始，按需递增 `page`。不要依赖连接器可能拒绝的工作流专属 runs 端点。
2. 精确筛选 `path=.github/workflows/00-daily-analysis.yml`、`head_branch=main`、`event=schedule`、`status=completed`。按 `created_at` 选最新正式运行，不过滤 `conclusion`。手动结果单独展示。记录 `id`、`run_number`、`run_attempt`、`head_sha` 和 `run_started_at`。如有疑问，用 `GET /repos/{owner}/{repo}/actions/runs/{id}` 再核对 attempt。去掉 completed 过滤可以排查排队中的运行。
3. 请求 `GET /repos/{owner}/{repo}/actions/runs/{id}/artifacts`，只选同一 run 的未过期 `analysis-reports-{run_number}`。匹配不到、出现歧义、已过期或权限不足时明确报告原因。不要按体积或列表首项选择。用连接器的附件下载工具或 `GET /repos/{owner}/{repo}/actions/artifacts/{artifact_id}/zip` 读取，若有 SHA-256 digest 则核对。下载重定向不要转发授权头。
4. 先读 `reports/latest/run.json`。核对版本、`workflow`、`source_branch`、`workflow_run_id`、`workflow_run_attempt` 和 `head_sha`（旧版用 `commit_sha`），数字 ID 可转字符串比较。核对 `status`、`issues`、`skip_reason`。即使 GitHub 成功也可能未分析。若需回溯，分别列出最新运行与上次可用报告的身份、日期和陈旧性，绝不把旧数据当作本期。
5. 完整 `full` 还需非空的 `reports/latest/summary.json`、`report.md`、`market_review.md` 和本版本的 `market_review.json`。按 `files` 把每个别名与 ZIP 内 `reports/<日期文件名>` 对照。核对各 JSON 运行身份、生成时间和交易日，不能拼接不同 attempt。原始日期文件的文件名可为次日 UTC 日期。
6. 独立检查新鲜度。用读取时刻的 XNYS 日历确定应到期的交易日，区分未到计划时间、运行中、已逾期无记录和报告陈旧。核对 `target_session_date`、`trading_session_date`、`quote_session_dates`、逐股 `quote.quote_session_date`、大盘 `date` 和指数 `quote_date`。单看文件生成日期不足以确认行情日期。
7. 独立核对覆盖。以读取方预期股票池对照 `expected_codes`、`requested_codes`、`analyzed_codes`、`failed_codes`、`stocks[].code` 与 `counts`。各列表须无重复，成功与失败无交集且并集等于请求集合。完整分析要求全部预期代码都有成功记录、失败数为零且 `issues=[]`。不要只比较数量。

### 调度、去重与状态

- 纽约周一到周五 18:30。先核对事件 cron、分支和当前运行身份。GitHub 未提供可验证的原计划时间戳，`scheduled_at` 是根据原始 `run_created_at` 和纽约 cron 推算的最近日历日时段，`schedule_basis` 记录依据。无法判别跨多个周期的投递延迟。重跑不重新推算到今天。
- `run_started_at` 记录 GitHub 定时运行的启动时刻，`reference_time` 为实际预检时刻，`market_phase` 为当时真实阶段，`generated_at` 为各文件生成时刻。候选日只允许当天傍晚或次日常规开盘前（次日休市则截止纽约 09:30）。不向前扫描周末或假日。目标必须是 XNYS 已收盘的交易日，按日历记录常规收盘时间 `regular_close_at`（含提前收盘），并与 `latest_completed_session` 一致。休市时 `target_session_date` 为空。
- 并发组串行处理。预检以只读 Actions API 查询同仓库 main、同工作流定时运行的 `us-session-YYYY-MM-DD`，再在分析前上传同名领取标记，保留 7 天，覆盖补跑窗口。不要删除窗口内的运行或标记。已领取后即使取消、失败或部分成功也不自动重试。此机制依赖 GitHub 可见性，无法补发 GitHub 从未创建的运行。手动模式独立，不占定时名额。
- `complete` 表示相应模式通过文件、身份和覆盖验收。全量模式必须有大盘复盘，明确关闭复盘时应选 `stocks-only`。`partial` 表示仅部分股票失败，失败代码与类别见 `summary.json`。`skipped` 表示休市、已领取或手动交易日过滤，没有新的分析结果。`failed` 表示全部失败、异常跳过、元数据无法核实、文件缺失或内容校验失败。预检失败及结构性失败会返回非零退出码。环境安装失败、取消或超时可能根本没有附件。
- `stocks[].quote` 保留来源、行情日期、`provider_timestamp`、`fetched_at`、币种、时段、价格、昨收、涨跌幅、`data_quality`、`missing_fields`、`freshness` 与 `is_stale`。定时分析拒绝明确早于常规收盘的时间戳。只有交易日期的日线标为 `daily`，未知时间保留 null。抓取时间不能代替报价时间。分析覆盖完整仍可能存在字段缺失或财务事实未核实。涨跌幅复算容差 0.1 个百分点，仅用于表内一致性检查。
- Actions 优先使用非空 Variables，再读取同名 Secrets。默认 `REPORT_TYPE=full`、`MARKET_REVIEW_REGION=us`、`REPORT_LANGUAGE=zh`。请设置 `STOCK_LIST`。报告附件保留 30 天，仅打包报告清单内的文件，运行日志留在 Actions，不另行打包。不得把账户数据、凭据或私人提示词写入报告、分支、Pages 或 Release。上游更新请通过合并和审查保留本仓库的工作流与脚本，避免强制覆盖。
