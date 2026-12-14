# 文档导航

> 这一页回答一个问题：**我要找的东西在哪一篇里。**
> 项目门面是根目录的 [`README.md`](../README.md)（功能全览、快速开始、完整配置表、目录结构）；
> 这里是 **9 篇核心说明文档**的深入入口：

## 想跑起来 / 想看懂整体

| 文档 | 什么时候看 |
|---|---|
| [`../README.md`](../README.md) | 第一次接触：它解决什么问题、30 秒怎么跑、有哪些配置项与目录分工 |
| [`architecture.md`](architecture.md) | 流水线阶段、模块职责、状态机、数据流，以及 Agent 编排循环与降级矩阵 |
| [`data-format.md`](data-format.md) | 要导入自己的数据：JSON / CSV 的必需字段、别名与示例 |
| [`deploy-streamlit-cloud.md`](deploy-streamlit-cloud.md) | 想部署在线 demo：`requirements.txt`、无密钥演示回放、密钥与预算真实边界 |

## 质量与评测（"凭什么信它的输出"）

| 文档 | 什么时候看 |
|---|---|
| [`defect-list.md`](defect-list.md) | 想看真实的翻车与修法：**20 条缺陷**（17 修复 / 2 保留观察 / 1 环境），每条都有证据与根因 |
| [`retrieval-eval.md`](retrieval-eval.md) | 想评估检索质量：21 条查询的评测集、recall@k / MRR / precision@k 口径、修复对照、混合检索实测与未测部分 |
| [`model-and-prompts.md`](model-and-prompts.md) | 模型与 Prompt 的职责边界、30 用例黄金集与历史评测复盘 |

## 运维与可靠性（"线上会不会安静地坏"）

| 文档 | 什么时候看 |
|---|---|
| [`slo.md`](slo.md) | 9 条 SLI 各自**怎么算**（PromQL / SQL）、SLO 目标与错误预算分档 |
| [`runbook.md`](runbook.md) | 出问题照做：12 个场景的「症状 → 先看什么 → 处置 → 怎么确认好了」（含第 12 节备份与恢复演练） |
| [`reliability.md`](reliability.md) | 崩溃一致性：真子进程硬杀的 22 项测试矩阵、实测结果、反向验收与已知边界 |

## 素材与数据（不在 docs/ 下）

| 位置 | 内容 |
|---|---|
| [`images/`](images/) | 2 张核心截图（工作台主界面、Grafana 概览看板），被根 README 引用 |
| [`../data/samples/`](../data/samples/) | 20 条样例评论（JSON / CSV）：离线演示与导入示例 |
| [`../data/recordings/`](../data/recordings/) | 演示模式的回放录制件（一次真实运行，零外部调用即可跑完整条流水线） |
| [`../evals/`](../evals/) | 评测黄金集（30 例 / 120 条评论 + 21 条检索查询）与历史评测结果 |
| [`../ops/`](../ops/) | 告警规则与 Grafana 看板（**即代码**，规则引用的每个指标都由测试核对存在） |

---

**改文档后请跑一次 `ruff format .`**：`docs/*.md` 里的 Python 代码块也在格式化管辖内；同理，改完文档记得跑全量测试，确认没有测试引用或文档门禁被破坏。
