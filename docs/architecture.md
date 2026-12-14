# 架构

## 流水线总览

```text
Streamlit 用户界面
  → 编排器（AnalysisOrchestrator）/ RunRepository（SQLite 检查点）
  → 采集器（Apple RSS）或导入器（JSON/CSV）
  → 清洗（规范化 / 语言检测 / 精确+近似去重 / ID 冲突处理）
  → 分批（数量 + 字符数）
  → DeepSeek 结构化分析（逐批主题发现 + 每条评论中文摘要）
  → 跨批次归并（模型）
  → 逐条证据语义审计（模型）
  → 确定性证据校验（引用存在性 / 计数 / 置信度 / 假设标记）
  → PRD 需求生成（模型）+ 确定性优先级评分
  → 测试用例生成（模型）+ 继承式追溯
  → 追溯校验（确定性）→ 导出 / 下载
```

每个阶段都在下一阶段开始前把输出持久化到 SQLite。UI 重新运行时只读取已持久化的输出，绝不隐式重复调用模型；`Stage.ANALYZE_BATCHES` 还保存批次边界清单（`batch_review_indices`），续跑时按原边界恢复批次，避免配置变化导致已完成的批次结果错位。

## 模块职责

| 模块 | 职责 |
|---|---|
| `ui/main.py`、`ui/components.py` | Streamlit 单页工作台：输入表单、运行状态、结果标签页、下载、离线演示档案。不含业务逻辑。 |
| `pipeline/orchestrator.py` | 同步状态机编排器：阶段推进、检查点读写、`start`/`resume`、事件记录。 |
| `pipeline/analyze.py` | 批次分析、归并、证据审计的模型调用与 Prompt 组装。 |
| `pipeline/validate.py` | 确定性证据校验：删除虚构引用、重算计数与置信度、Assumption/Validated/Rejected 判定。 |
| `pipeline/planning.py` | 需求草拟（模型）与确定性优先级评分、版本建议。 |
| `pipeline/test_generation.py` | 测试用例草拟（模型），评论来源从需求继承。 |
| `pipeline/traceability.py` | 全链路追溯校验：ID 唯一、引用存在、来源完整继承、每需求 2–4 条用例。 |
| `cleaning.py` | 规范化、语言检测、去重、ID 冲突稳定重命名。 |
| `batching.py` | 按数量与字符数分批，超长单条评论独占一批。 |
| `collectors/app_store.py` | Apple RSS 采集适配器（httpx，支持任意区号），与 `app-store-scraper` 的旧依赖冲突隔离。 |
| `collectors/google_play.py` | Google Play 评论采集（尽力而为，getreviews 端点）。 |
| `collectors/social.py` | 社交舆情采集：Reddit 搜索完整实现；X 需要可配置端点。社交语料标记 `platform="social"`，与评论语料分离。 |
| `input_parsing.py` | App 链接解析（任意区）与 JSON/CSV 导入。 |
| `factory.py` | 依赖装配单一入口：`build_pipeline_services`（流水线）与 `build_agent_stack`（Agent 栈）、`index_run_cleaned`（语料索引助手）。 |
| `agent/` | Planner（规划）/ Reviewer（复核）/ 工具注册表 / 编排器 / 人工审批；模型失败逐级回退默认计划或纯确定性。 |
| `rag/` | FTS5 + 可选向量混合检索；单 App 与跨 App 问答；引用存在性校验。 |
| `monitor/` | APScheduler 定时任务；飞书/钉钉/企业微信/Slack Webhook；Markdown 报告与变化摘要。 |
| `storage/agent_repository.py` | Agent 运行、监控任务、报告、语料（FTS5）、向量 的 SQLite 仓库。 |
| `llm/provider.py` | DeepSeek 客户端：JSON Schema 校验、有限重试、`max_tokens` 上限、错误脱敏。 |
| `llm/prompts.py` | 各阶段 Prompt 与评论渲染。 |
| `llm/schemas.py` | 模型草稿 Schema（Pydantic）。 |
| `storage/repository.py` | SQLite 检查点仓库（runs / stage_outputs / events / model_usage / stage_timings / 队列与取消），`BEGIN IMMEDIATE` 原子占坑与接管 |
| `storage/agent_repository.py` | Agent 运行、监控任务、报告、语料（FTS5）、向量的 SQLite 仓库 |
| `storage/sqlite.py`、`storage/migrations.py` | SQLite 统一连接入口（WAL + `busy_timeout`）与版本化 Schema 迁移 |
| `storage/lease.py` | 运行租约：持有者身份（`host:pid:token`）、进程存活判定、"能否接管"的规则。进程被硬杀后靠它立即恢复；判不出来时退回心跳窗口 |
| `storage/cache.py` | 离线演示档案加载（`historical_cache_demo` / `is_live=false`）、`DEMO_ANALYSIS_GOAL` 与导出构造 |
| `api/` | 可选 HTTP 契约层（FastAPI）：9 个端点、令牌鉴权、队列背压（429）与 SSE 事件流 |
| `monitor/worker.py`、`monitor/queue_executor.py`、`monitor/health.py` | 常驻 worker：定时调度、队列执行者、数据维护循环及 `/healthz` `/readyz` `/metrics` 端点 |
| `tracing.py`、`logging_setup.py`、`maintenance.py` | 可选三层 OpenTelemetry 追踪、JSON Lines 结构化日志（带 `run_id` / `stage`）与数据清理/VACUUM |
| `export.py` | 证据链 CSV / JSON 下载内容构造（含 CSV 公式注入中和） |

## 状态机

运行状态：`pending → running → waiting_for_model / failed / partial / completed`。

阶段顺序：`scope → collect → clean → analyze_batches → consolidate → audit_evidence → validate_findings → plan → generate_tests → validate_traceability → complete`。

- `waiting_for_model`：模型阶段抛 `RecoverableModelError`，保存检查点，可沿用同一 `run_id` 续跑。
- `running` **但持有者进程已不存在**（崩溃、容器重启）：同样可以接管续跑——这是 `storage/lease.py`
  的判定，界面与编排器共用它。`waiting_for_model` 的运行不受租约限制，随时可续。
  崩溃一致性的实测证据见 `docs/reliability.md`。
- `failed`：采集失败等不可恢复错误。
- `partial`：追溯校验未通过，结果不可作为正式交付物。
- `completed`：追溯链有效，所有阶段输出齐全。

## 数据流与不可变性

1. 采集/导入的原始评论存 `Stage.COLLECT`，清洗结果存 `Stage.CLEAN`（含统计与冲突披露）。
2. 批次分析结果按 `(run_id, stage, batch_index)` 存储；续跑时先读检查点。
3. 发现、需求、测试用例均保存模型草稿经确定性校验后的最终对象。
4. 证据链校验通过后，UI 才允许下载交付物。

## Agent 编排与降级机制

### 编排循环

```text
目标(goal) + App 链接
  → Planner Agent（LLM 生成工具调用计划，并锚定 app_url / review_limit；失败回退默认计划）
  → 工具执行（run_analysis / query_corpus / get_latest_report）
  → Reviewer Agent（确定性追溯校验优先，LLM 抽查目标覆盖；失败降级为纯确定性）
  → 未通过且上游流水线已完成、轮数 < AGENT_MAX_REVIEW_ROUNDS：反馈并入目标重新分析
  → 通过 → 需审批则停在 WAITING_APPROVAL，否则 COMPLETED
```

### 与确定性核心的边界

- 证据生成（采集/清洗/分析/校验/PRD/用例/追溯）100% 在既有流水线内，Agent 层只通过工具调用触发。
- Agent 层中间产物（计划、反馈、运行状态、监控任务、报告与语料）持久化在 `data/agent/agent.sqlite3`，与流水线检查点（`data/runs/`）分离。

### 降级矩阵

| 故障 | 行为 |
|---|---|
| Planner 模型失败 / 计划或参数无效 | 回退默认计划（仅 `run_analysis`） |
| 补充工具失败（如 `query_corpus`） | 记录错误事件并继续，不抹掉主分析结果 |
| Reviewer 模型失败 | 仅确定性复核（追溯校验） |
| 复核不通过达上限 / 上游流水线未完成 | `AgentRun` 置 `FAILED`，停止无效重做并保留 `feedback` 供人工查看 |
| Webhook 未配置 / 失败 | 报告入库不推送，UI 可手动推送 |
| RAG 模型失败 | 返回检索结果 + 明确 `limitation`，引用校验仍生效 |
| Embedding 初始化或生成失败 | 语料仍入库（FTS5 可用），自动降级为纯 FTS5 检索 |

## 技术栈

Python 3.11+、Streamlit 1.61+、Pydantic v2、pydantic-settings、OpenAI 兼容协议的 DeepSeek 客户端、httpx、Apple RSS JSON、Google Play getreviews、Reddit search.json、pandas、rapidfuzz、langdetect、APScheduler、SQLite（FTS5）、pytest、Ruff。
