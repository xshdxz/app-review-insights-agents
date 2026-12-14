"""定时调度器：把 monitor_jobs 表中的 cron 任务注册进 APScheduler。

web 进程默认不启动（SCHEDULER_ENABLED=false）；worker 进程启动。
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app_review_insights.errors import sanitize_error
from app_review_insights.storage.agent_repository import AgentRepository

logger = logging.getLogger("agent-scheduler")
_REFRESH_JOB_ID = "_ari_refresh_jobs"


class MonitorScheduler:
    def __init__(
        self,
        agent_repository: AgentRepository,
        run_job_fn: Callable[..., Any],
        timezone: str = "UTC",
        on_job_result: Callable[[Any, Any, str | None], None] | None = None,
    ):
        self.agent_repository = agent_repository
        self.run_job_fn = run_job_fn
        # (保存前的任务, 保存后的任务, 错误文本) -> None，用于失败/恢复告警
        self.on_job_result = on_job_result
        self._scheduler = BackgroundScheduler(timezone=timezone)

    def start(self) -> None:
        self.refresh()
        self._scheduler.add_job(
            self.refresh,
            trigger=IntervalTrigger(seconds=60),
            id=_REFRESH_JOB_ID,
            replace_existing=True,
            max_instances=1,
        )
        if not self._scheduler.running:
            self._scheduler.start()

    def refresh(self) -> None:
        """按当前任务表重建全部定时任务（保留内部周期刷新任务）。"""
        for job in self._scheduler.get_jobs():
            if job.id != _REFRESH_JOB_ID:
                job.remove()
        for job in self.agent_repository.list_jobs():
            if not job.enabled:
                continue
            try:
                trigger = CronTrigger.from_crontab(job.cron)
            except ValueError:
                continue
            self._scheduler.add_job(
                self._run_job,
                trigger=trigger,
                id=f"job-{job.job_id}",
                replace_existing=True,
                misfire_grace_time=3600,
                args=[job.job_id],
            )

    def _invoke_run_job(self, job: Any) -> None:
        parameters = inspect.signature(self.run_job_fn).parameters
        if "review_limit" in parameters or any(
            param.kind == inspect.Parameter.VAR_KEYWORD for param in parameters.values()
        ):
            self.run_job_fn(
                job.goal,
                job.app_url,
                job.require_approval,
                review_limit=job.review_limit,
            )
        else:
            self.run_job_fn(job.goal, job.app_url, job.require_approval)

    def _run_job(self, job_id: str) -> None:
        try:
            job = self.agent_repository.get_job(job_id)
        except KeyError:
            logger.warning("监控任务 %s 已不存在，跳过本次调度", job_id)
            return
        previous = job
        error_text: str | None = None
        try:
            self._invoke_run_job(job)
            status = "completed"
        except Exception as exc:
            # 必须带 traceback 记录：只写 last_status="failed" 会让故障原因彻底丢失，
            # 线上将无法判断是采集、模型还是校验环节出错。
            status = "failed"
            error_text = sanitize_error(exc)
            logger.exception(
                "监控任务执行失败 job_id=%s app_url=%s goal=%s",
                job_id,
                job.app_url,
                job.goal,
            )
        try:
            latest = self.agent_repository.get_job(job_id)
        except KeyError:
            logger.warning("监控任务 %s 运行期间被删除，放弃写回状态", job_id)
            return
        now = datetime.now(UTC)
        updated = latest.model_copy(
            update={
                "last_run_at": now,
                "last_status": status,
                "updated_at": now,
            }
        )
        self.agent_repository.save_job(updated)
        self._notify_job_result(previous, updated, error_text)

    def _notify_job_result(self, previous, updated, error_text: str | None) -> None:
        """通知状态跃迁（失败/恢复）；回调故障不影响调度。"""
        if self.on_job_result is None:
            return
        try:
            self.on_job_result(previous, updated, error_text)
        except Exception:
            logger.warning("任务结果回调失败（不影响调度）", exc_info=True)

    def shutdown(self, wait: bool = True) -> None:
        """停止调度器。

        默认 `wait=True`：不再接受新任务，但等正在执行的任务跑完，
        避免进程退出把进行中的分析拦腰砍断（流水线虽有检查点可续跑，
        但被动中断会留下 `running` 状态的孤儿运行）。
        """
        if self._scheduler.running:
            self._scheduler.shutdown(wait=wait)
