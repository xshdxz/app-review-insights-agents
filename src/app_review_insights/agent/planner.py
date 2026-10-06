from __future__ import annotations

from typing import Any

from app_review_insights.agent.prompts import PLANNER_SYSTEM_PROMPT, render_planner_user_prompt
from app_review_insights.agent.schemas import AgentPlan, ToolCall
from app_review_insights.agent.tools import ToolRegistry

_DEFAULT_TOOL = "run_analysis"
# Planner 能排进计划的工具集合。**必须与 PLANNER_SYSTEM_PROMPT 里提到的一致**：
# 广告给模型的工具集大于这里，模型就会选到注定被拒的工具，白花一次规划调用。
_PLANNER_ALLOWED_TOOLS = frozenset({"run_analysis", "query_corpus", "get_latest_report"})


def default_plan(app_url: str, goal: str, review_limit: int = 200) -> AgentPlan:
    return AgentPlan(
        rationale="模型不可用或计划无效，回退到默认标准分析流程。",
        tool_calls=[
            ToolCall(
                tool=_DEFAULT_TOOL,
                arguments={
                    "app_url": app_url,
                    "goal": goal,
                    "review_limit": review_limit,
                },
            )
        ],
    )


class Planner:
    """规划 Agent：LLM 生成工具调用计划，任何失败都回退默认计划。"""

    def __init__(self, provider: Any, registry: ToolRegistry):
        self.provider = provider
        self.registry = registry

    def advertised_schemas(self) -> dict:
        """只广告**会被 `_is_valid` 接受**的工具。

        注册表里还有 collect_reviews / send_report（由调度与页面直接调用，模型不得排进计划）。
        把它们的 schema 也塞进 prompt，等于给模型递上一个选了就会被整份驳回的选项：
        计划被静默回退成默认计划，而这次规划调用的钱已经花掉了。
        """
        return {
            name: schema
            for name, schema in self.registry.schemas().items()
            if name in _PLANNER_ALLOWED_TOOLS
        }

    def plan(self, goal: str, app_url: str, review_limit: int = 200) -> AgentPlan:
        if self.provider is None:
            return default_plan(app_url, goal, review_limit)
        try:
            plan = self.provider.generate(
                PLANNER_SYSTEM_PROMPT,
                render_planner_user_prompt(goal, app_url, self.advertised_schemas()),
                AgentPlan,
            )
        except Exception:  # noqa: BLE001 - 规划失败一律回退默认计划（离线演示永不失效）
            return default_plan(app_url, goal, review_limit)
        if plan is None or not self._is_valid(plan):
            return default_plan(app_url, goal, review_limit)
        return plan

    def _is_valid(self, plan: AgentPlan) -> bool:
        if not plan.tool_calls:
            return False
        known = set(self.registry.names())
        if not all(call.tool in known for call in plan.tool_calls):
            return False
        if not all(call.tool in _PLANNER_ALLOWED_TOOLS for call in plan.tool_calls):
            return False
        run_analysis_calls = [call for call in plan.tool_calls if call.tool == _DEFAULT_TOOL]
        if len(run_analysis_calls) != 1:
            return False
        for call in run_analysis_calls:
            args = call.arguments
            if not args.get("app_url") or not args.get("goal"):
                return False
        return True
