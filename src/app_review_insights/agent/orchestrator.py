"""Agent 编排器：规划 → 执行工具 → Reviewer 复核 →（重做循环）→ 定稿。

运行过程中发射 AgentEvent（JSON Lines），路径见 settings.agent_db_path 的同目录。
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from app_review_insights.agent.reviewer import Reviewer
from app_review_insights.agent.schemas import AgentEvent
from app_review_insights.agent.tools import ToolRegistry
from app_review_insights.errors import sanitize_error
from app_review_insights.models import AgentRun, AgentRunStatus, RunStatus
from app_review_insights.storage.agent_repository import AgentRepository

logger = logging.getLogger("ari-agent")


def _event_path(agent_repository: AgentRepository) -> Path:
    return agent_repository.path.parent / "agent_events.jsonl"


def _log_event(path: Path, event: AgentEvent) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(event.model_dump_json() + "\n")


class AgentOrchestrator:
    def __init__(
        self,
        planner: Any,
        registry: ToolRegistry,
        reviewer: Reviewer,
        agent_repository: AgentRepository,
        max_review_rounds: int = 2,
        on_event: Any | None = None,
    ):
        self.planner = planner
        self.registry = registry
        self.reviewer = reviewer
        self.agent_repository = agent_repository
        self.max_review_rounds = max(1, max_review_rounds)
        self.on_event = on_event

    def _emit_event(self, log_path: Path, event: AgentEvent) -> None:
        """写 JSONL 文件 + 通知 on_event 回调（UI 实时可见性）。"""
        try:
            _log_event(log_path, event)
        except OSError as exc:
            logger.warning("写入 Agent 事件日志失败（%s）：%s", log_path, exc)
        if self.on_event is not None:
            try:
                self.on_event(event)
            except Exception as exc:  # noqa: BLE001 - 回调不应阻断编排流程
                logger.warning("Agent 事件回调执行失败：%s", exc)

    def run(
        self,
        goal: str,
        app_url: str,
        require_approval: bool = False,
        review_limit: int = 200,
    ) -> AgentRun:
        now = datetime.now(UTC)
        agent_run = AgentRun(
            run_id=str(uuid4()),
            goal=goal,
            app_url=app_url,
            status=AgentRunStatus.RUNNING,
            require_approval=require_approval,
            created_at=now,
            updated_at=now,
        )
        self.agent_repository.save_agent_run(agent_run)
        log_path = _event_path(self.agent_repository)

        try:
            agent_run, analysis_run_id = self._execute_plan(
                agent_run,
                goal,
                app_url,
                review_limit,
                log_path,
            )
            agent_run = self._review_loop(
                agent_run,
                goal,
                app_url,
                analysis_run_id,
                require_approval,
                review_limit,
                log_path,
            )
            return agent_run
        except Exception as exc:  # noqa: BLE001 - 编排器兜底
            safe_error = sanitize_error(exc, max_length=500)
            self._emit_event(
                log_path,
                AgentEvent(
                    run_id=agent_run.run_id,
                    step="error",
                    detail={"error": safe_error},
                    timestamp=datetime.now(UTC),
                ),
            )
            agent_run = self._update(
                agent_run,
                status=AgentRunStatus.FAILED,
                error=safe_error,
            )
            return agent_run

    def _execute_plan(
        self,
        agent_run: AgentRun,
        goal: str,
        app_url: str,
        review_limit: int,
        log_path: Path,
    ) -> tuple[AgentRun, str]:
        """规划并逐步执行工具，返回 (更新后的 agent_run, analysis_run_id)。"""
        t0 = time.monotonic()
        plan = self.planner.plan(goal, app_url, review_limit)
        agent_run = self._update(agent_run, plan_summary=plan.rationale)
        self._emit_event(
            log_path,
            AgentEvent(
                run_id=agent_run.run_id,
                step="plan",
                detail={"rationale": plan.rationale, "tools": [c.tool for c in plan.tool_calls]},
                timestamp=datetime.now(UTC),
                duration_s=round(time.monotonic() - t0, 3),
            ),
        )

        analysis_run_id: str | None = None
        for call in plan.tool_calls:
            tc = time.monotonic()
            if call.tool == "run_analysis":
                result = self.registry.invoke(call.tool, **call.arguments)
            else:
                try:
                    result = self.registry.invoke(call.tool, **call.arguments)
                except Exception as exc:  # noqa: BLE001 - 补充工具失败不应抹掉已产出的主分析
                    safe_tool_error = sanitize_error(exc, max_length=300)
                    logger.warning(
                        "补充工具 %s 执行失败（继续后续流程）：%s", call.tool, safe_tool_error
                    )
                    result = {"error": safe_tool_error}
            result_summary = (
                {k: str(v)[:100] for k, v in result.items()}
                if isinstance(result, dict)
                else str(result)[:200]
            )
            self._emit_event(
                log_path,
                AgentEvent(
                    run_id=agent_run.run_id,
                    step="tool_call",
                    detail={
                        "tool": call.tool,
                        "arguments": {k: str(v)[:200] for k, v in call.arguments.items()},
                        "result_summary": result_summary,
                    },
                    timestamp=datetime.now(UTC),
                    duration_s=round(time.monotonic() - tc, 3),
                ),
            )
            if call.tool == "run_analysis" and isinstance(result, dict):
                analysis_run_id = result.get("run_id") or analysis_run_id
        if analysis_run_id is None:
            raise RuntimeError("计划执行后未获得分析运行 ID")
        agent_run = self._update(agent_run, analysis_run_id=analysis_run_id)
        return agent_run, analysis_run_id

    def _review_loop(
        self,
        agent_run: AgentRun,
        goal: str,
        app_url: str,
        analysis_run_id: str,
        require_approval: bool,
        review_limit: int,
        log_path: Path,
    ) -> AgentRun:
        """Reviewer 复核循环：通过 → 定稿，未通过 → 重做直到上限。"""
        current_goal = goal
        for round_index in range(self.max_review_rounds):
            tr = time.monotonic()
            verdict = self.reviewer.review(current_goal, analysis_run_id)
            self._emit_event(
                log_path,
                AgentEvent(
                    run_id=agent_run.run_id,
                    step="review",
                    detail={
                        "round": round_index + 1,
                        "approved": verdict.approved,
                        "feedback": verdict.feedback[:500],
                    },
                    timestamp=datetime.now(UTC),
                    duration_s=round(time.monotonic() - tr, 3),
                ),
            )
            agent_run = self._update(
                agent_run,
                review_rounds=round_index + 1,
                feedback=(
                    [*agent_run.feedback, verdict.feedback]
                    if verdict.feedback
                    else agent_run.feedback
                ),
            )
            if verdict.approved:
                self._emit_event(
                    log_path,
                    AgentEvent(
                        run_id=agent_run.run_id,
                        step="finalize",
                        detail={"outcome": "approved"},
                        timestamp=datetime.now(UTC),
                    ),
                )
                return self._update(
                    agent_run,
                    status=(
                        AgentRunStatus.WAITING_APPROVAL
                        if require_approval
                        else AgentRunStatus.COMPLETED
                    ),
                )
            if round_index + 1 >= self.max_review_rounds:
                self._emit_event(
                    log_path,
                    AgentEvent(
                        run_id=agent_run.run_id,
                        step="finalize",
                        detail={"outcome": "failed", "reason": verdict.feedback[:200]},
                        timestamp=datetime.now(UTC),
                    ),
                )
                return self._update(
                    agent_run,
                    status=AgentRunStatus.FAILED,
                    error=f"复核未通过（已达最大轮数）：{verdict.feedback}",
                )
            pipeline_status = self._analysis_status(analysis_run_id)
            if pipeline_status is not None and pipeline_status != RunStatus.COMPLETED:
                reason = f"上游分析未完成（状态：{pipeline_status.value}），停止重做"
                self._emit_event(
                    log_path,
                    AgentEvent(
                        run_id=agent_run.run_id,
                        step="finalize",
                        detail={"outcome": "failed", "reason": reason},
                        timestamp=datetime.now(UTC),
                    ),
                )
                return self._update(
                    agent_run,
                    status=AgentRunStatus.FAILED,
                    error=f"复核未通过（{reason}）：{verdict.feedback}",
                )
            # 重做：把反馈并入目标，重新分析
            self._emit_event(
                log_path,
                AgentEvent(
                    run_id=agent_run.run_id,
                    step="redo",
                    detail={"feedback": verdict.feedback[:300]},
                    timestamp=datetime.now(UTC),
                ),
            )
            if verdict.feedback:
                current_goal = f"{current_goal}\n评审反馈：{verdict.feedback}"
            redo = self.registry.invoke(
                "run_analysis",
                app_url=app_url,
                goal=current_goal,
                review_limit=review_limit,
            )
            if not isinstance(redo, dict) or not redo.get("run_id"):
                raise RuntimeError("重做分析未获得运行 ID")
            analysis_run_id = redo["run_id"]
            agent_run = self._update(agent_run, analysis_run_id=analysis_run_id)
        return self._update(
            agent_run,
            status=AgentRunStatus.FAILED,
            error="复核循环意外结束",
        )

    def _analysis_status(self, analysis_run_id: str) -> RunStatus | None:
        repository = getattr(self.reviewer, "repository", None)
        if repository is None:
            return None
        try:
            return repository.get_run(analysis_run_id).status
        except KeyError:
            return None

    def _update(self, agent_run: AgentRun, **updates: Any) -> AgentRun:
        updates["updated_at"] = datetime.now(UTC)
        updated = agent_run.model_copy(update=updates)
        self.agent_repository.save_agent_run(updated)
        return updated
