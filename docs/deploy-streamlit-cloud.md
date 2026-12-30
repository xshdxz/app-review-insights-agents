# 部署到 Streamlit Community Cloud

免费的公开 demo 托管入口：**无需安装本地环境**，不配置模型密钥也能通过回放运行完整条分析流水线。

## 为什么必须保留 `requirements.txt`

Streamlit Cloud 按固定优先级查找依赖文件：`uv.lock → Pipfile → environment.yml → requirements.txt → pyproject.toml (poetry)`。本仓库采用 `setuptools` + `src/` 布局，根目录的一行 `requirements.txt`（`-e .`）会先于 `pyproject.toml` 被采用并安装可编辑包，依赖清单仍由 `pyproject.toml` 单一维护。

## 部署步骤

1. 登录 <https://share.streamlit.io> → **Create app**。
2. 填写仓库配置：Repository=`xshdxz/app-review-insights-agents`、Branch=`main`、Main file path=`app.py`。
3. 在 **Advanced settings** 将 **Python version** 选为 **3.11**（与 CI 覆盖矩阵对齐）；**Secrets** 公开演示可留空。
4. 点击 **Deploy**；若希望外部访客打开（否则默认跳登录），需在 **Settings → Sharing** 改为 Public（公开示例实例：<https://xsh-review-insights.streamlit.app/>）。

## 两种运行模式

| 模式 | 触发条件（`Settings.demo_replay_active`） | 界面行为与约束 |
|---|---|---|
| **演示回放**（公开部署推荐） | `DEMO_MODE=replay`，或 `DEMO_MODE=auto` 且无可用密钥（未设密钥或 `MODEL_ENABLED=false`），且录制件 `data/recordings/demo-replay.json` 存在 | 顶部显示演示横幅，锁定数据来源为自带样例、锁定目标为 `DEMO_ANALYSIS_GOAL`（禁止 URL 写入查询参数），点击「开始分析」零外部 API 成本跑完 11 个阶段并标注 `mode=recorded_live_run` / `is_live=false`。 |
| **实时模式** | `DEMO_MODE=live`，或 `auto` 下已配置密钥且 `MODEL_ENABLED=true` | 发起真实 DeepSeek 调用；结果不带回放标注；支持普通表单 URL 参数恢复。 |

> **录制件失效条件**：回放通过 `DEMO_ANALYSIS_GOAL`、`data/samples/reviews-sample.json` 与 `llm/prompts.py` 计算签名与命中键；修改三者之一会导致指纹失败或 `ReplayMissError`，须用密钥执行 `.\.venv\Scripts\python scripts/record_demo.py` 重新录制（产生一次真实费用）。演示回放仅覆盖工作台主流水线；Agent/RAG 侧在无密钥时按降级路径运行。

## 配置密钥与预算边界（仅限受控部署）

在 app 的 **Settings → Secrets** 使用 **顶层 TOML 键** 注入环境变量（不能放在 `[section]` 下）：

```toml
DEEPSEEK_API_KEY = "sk-..."
MODEL_BUDGET_USD_PER_RUN = "0.2"
```

- `MODEL_BUDGET_USD_PER_RUN`（单次运行）与 `MODEL_BUDGET_USD_PER_DAY`（UTC 当日累计）均在**每次模型调用前**检查，边界是「超限后不再发起新调用，停在检查点可续跑」（已在途的那一笔仍会计入）。
- Streamlit Cloud 容器磁盘为**非持久存储**，容器重启或休眠后 SQLite 会清空；因此公开部署不建议挂载密钥，应直接停留在免密钥演示模式。

## 常见问题

- **导入报错 / Poetry 解析异常**：确认根目录存在 `requirements.txt`（内容为 `-e .`）；若托管环境禁用 `-e .`，可把 `pyproject.toml` 中的核心依赖直接平铺进 `requirements.txt` 并在 `app.py` 注入 `src` 路径。
- **内存超 1 GB**：勿开启 `EMBEDDING_ENABLED=true` 加载大型本地模型。
- **长时间未访问打开慢**：免费层休眠唤醒通常需约 30 秒，属平台正常行为。

## 相关文件

| 文件 | 作用 |
|---|---|
| `requirements.txt` | Cloud 依赖入口（`-e .`） |
| `pyproject.toml` | 依赖与打包元数据唯一事实来源 |
| `.streamlit/config.toml` | Streamlit 主题配置 |
| `app.py` | 应用主入口 |
