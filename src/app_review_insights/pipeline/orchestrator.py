import inspect
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from app_review_insights import tracing
from app_review_insights.batching import make_review_batches
from app_review_insights.cleaning import CleaningResult, clean_reviews
from app_review_insights.errors import (
    CollectionError,
    ConcurrentRunError,
    InputDataError,
    RecoverableModelError,
    RunCancelled,
    RunDeadlineExceeded,
    sanitize_error,
)
from app_review_insights.llm.prompts import prompt_fingerprint, prompt_version
from app_review_insights.llm.recording import RECORDING_MODE
from app_review_insights.llm.schemas import (
    BatchAnalysisResult,
    ConsolidationResult,
    EvidenceAuditResult,
)
from app_review_insights.llm.usage import current_run_id, current_stage
from app_review_insights.models import (
    LIVE_RUN_MODE,
    AnalysisRequest,
    Finding,
    Requirement,
    Review,
    RunRecord,
    RunStatus,
    SourceType,
    Stage,
    StageEvent,
    TestCase,
    ValidationReport,
)
from app_review_insights.pipeline.analyze import apply_review_summaries
from app_review_insights.pipeline.traceability import validate_traceability
from app_review_insights.pipeline.validate import validate_finding_drafts
from app_review_insights.storage.lease import make_owner
from app_review_insights.storage.repository import RunRepository

BatchAnalyzer = Callable[[list[Review], str], BatchAnalysisResult]
Consolidator = Callable[..., ConsolidationResult]
EvidenceAuditor = Callable[[list[Any], list[Review], str], EvidenceAuditResult]
FindingValidator = Callable[..., tuple[list[Finding], ValidationReport]]
RequirementBuilder = Callable[[list[Finding], str, int], list[Requirement]]
TestCaseBuilder = Callable[[list[Requirement]], list[TestCase]]
TraceabilityValidator = Callable[
    [set[str], list[Finding], list[Requirement], list[TestCase]], ValidationReport
]
EventCallback = Callable[[StageEvent], None]

logger = logging.getLogger("ari-pipeline")


@dataclass
class PipelineServices:
    repository: RunRepository
    batch_analyzer: BatchAnalyzer
    collector: Any | None = None
    consolidator: Consolidator | None = None
    evidence_auditor: EvidenceAuditor | None = None
    finding_validator: FindingValidator | None = None
    requirement_builder: RequirementBuilder | None = None
    test_case_builder: TestCaseBuilder | None = None
    traceability_validator: TraceabilityValidator | None = None
    batch_size: int = 100
    batch_max_characters: int = 60_000
    #: 本次装配是否以回放方式跑（由 factory 按 DEMO_MODE 判定）。置位时新建的运行
    #: 记录带 mode=recorded_live_run / is_live=false，结果视图与下载产物据此标注。
    replay_run: bool = False
    #: 运行租约的兜底超时；只在判不出持有者进程存活与否时才用得上。见 config 的派生规则。
    lease_timeout_seconds: float = 300.0


class AnalysisOrchestrator:
    def __init__(
        self,
        services: PipelineServices,
        on_event: EventCallback | None = None,
        max_duration_seconds: float | None = None,
    ) -> None:
        self.services = services
        self.repository = services.repository
        self.on_event = on_event
        #: 本次编排的租约身份。按进程缓存（见 storage/lease.make_owner），
        #: 同一个进程里新建的编排器仍是同一个持有者。
        self.owner = make_owner()
        self.lease_timeout_seconds = services.lease_timeout_seconds
        #: 整轮运行的墙钟上限；None 表示不限制
        self.max_duration_seconds = max_duration_seconds
        self._deadline: float | None = None
        #: 当前正在计时的阶段：(阶段, 开始时刻, 单调时钟读数)。换阶段或结束时结算并落盘。
        self._stage_timing: tuple[Stage, datetime, float] | None = None
        #: 当前阶段的追踪 span（未启用追踪时为 None）。与耗时同生共死。
        self._stage_span: Any = None

    def _create_run(
        self,
        request: AnalysisRequest,
        *,
        imported_reviews: list[Review] | None = None,
        allow_concurrent: bool = False,
        lease_owner: str | None = None,
        heartbeat_at: datetime | None = None,
    ) -> RunRecord:
        """原子地校验并发互斥并创建运行记录。"""
        now = heartbeat_at or datetime.now(UTC)
        run = RunRecord(
            run_id=str(uuid4()),
            request=request,
            current_stage=Stage.SCOPE,
            status=RunStatus.PENDING,
            # 来源标注在运行**创建时**定格，之后不再依赖当前页面配置：产物与运行记录
            # 无论何时被读取，都能自证是不是回放（含换配置后重新打开旧运行的场景）。
            mode=RECORDING_MODE if self.services.replay_run else LIVE_RUN_MODE,
            is_live=not self.services.replay_run,
            lease_owner=lease_owner,
            heartbeat_at=heartbeat_at,
            prompt_version=prompt_version(),
            prompt_fingerprint=prompt_fingerprint(),
            created_at=now,
            updated_at=now,
        )
        # 同一 App 并发分析只是把同一份结论算两遍并双倍计费。判定与写入在同一个
        # 立即事务里完成，避免"检查通过之后、写入之前"被另一个进程插进来。
        if not allow_concurrent and request.app_url:
            acquired = self.repository.acquire_run(
                run, timeout_seconds=self.lease_timeout_seconds, now=now
            )
            if acquired is None:
                active = self.repository.find_active_run(
                    request.app_url,
                    stale_after_minutes=self.lease_timeout_seconds / 60,
                    now=now,
                )
                detail = (
                    f"run_id={active.run_id}，状态 {active.status.value}"
                    if active is not None
                    else "另一进程刚刚开始了同一 App 的分析"
                )
                raise ConcurrentRunError(
                    f"该 App 已有进行中的运行（{detail}）。并发分析会重复消耗模型额度；"
                    "请等待其结束，或先续跑/放弃该运行后再试。"
                )
        else:
            self.repository.save_run(run)
        if imported_reviews:
            self.repository.save_inputs(run.run_id, self._dump_models(imported_reviews))
        self._add_event(run, "Analysis run created")
        return run

    def enqueue(
        self,
        request: AnalysisRequest,
        imported_reviews: list[Review] | None = None,
        allow_concurrent: bool = False,
    ) -> RunRecord:
        """提交一次分析：只落一条**排队中**的运行记录，不执行任何阶段。

        与 `start()` 的唯一区别是不做最后那步执行。拆开的意义是"谁提交"与"谁执行"
        从此可以是两个进程——浏览器标签页关掉不该让一次运行死掉。排队中的运行
        **不带租约**：没有执行者，才可能被任意执行者认领（见 storage/lease.py）。

        给了 `imported_reviews` 就同时落盘：执行者可能是另一个进程，也可能几小时后
        才接手，"评论还在调用者的内存里"这种假设在队列里不成立。
        """
        return self._create_run(
            request,
            imported_reviews=imported_reviews,
            allow_concurrent=allow_concurrent,
            lease_owner=None,
            heartbeat_at=None,
        )

    def execute(
        self,
        run_id: str,
        imported_reviews: list[Review] | None = None,
    ) -> RunRecord:
        """认领并执行一个已经提交的运行。

        认领不到（别人正持有、或运行已终结）就**原样返回、绝不开工**：两个执行者写同一份
        检查点会把结果搅坏——宁可不干，也不能重复干。
        没传评论时由 `_run_in_context` 从库里读提交时落盘的那批（见 `enqueue`）。
        """
        return self._claim_and_run(run_id, imported_reviews)

    def run_claimed(self, run: RunRecord) -> RunRecord:
        """执行一条**调用方已经认领**的运行。

        与 `execute()` 的分工：那个负责"确认没人持有 → 接管"，这个假定认领已经完成
        （队列执行者刚用 `claim_next_run` 拿到它）。两者分开，是为了不让"我持有它"与
        "同进程的另一个线程持有它"混为一谈——租约按进程判定，区分不了线程，
        再判一次只会把"我自己刚认领的"误判成"别人在写"。
        """
        if self.repository.cancel_requested(run.run_id):
            # 排队期间就被请求取消：拿到它就直接了结，一次模型调用都不发
            return self._stop(
                self._update_run(run, status=RunStatus.RUNNING, last_error=None),
                status=RunStatus.CANCELLED,
                error=None,
                message="Run cancelled before it started",
            )
        run = self._update_run(run, status=RunStatus.RUNNING, last_error=None)
        self._add_event(run, "Analysis run claimed")
        return self._run_in_context(run)

    def cancel(self, run_id: str) -> bool:
        """请求取消一次运行；返回是否被受理。

        只是**请求**：执行者在下一个阶段边界看到它才会停（见 `_begin_stage`）。
        立即终止要么得跨进程杀进程，要么丢掉"已完成阶段不重做"的保证——两者都比
        "多等一个阶段"更糟。已经停下来或已终结的运行不受理。
        """
        accepted = self.repository.request_cancel(run_id)
        if accepted:
            self._add_event(self.repository.get_run(run_id), "Cancel requested")
        return accepted

    def _load_imported_reviews(self, run_id: str) -> list[Review] | None:
        """提交时落盘的那批评论；没有就返回 None，由采集阶段按来源去取。"""
        payload = self.repository.get_inputs(run_id)
        if not payload:
            return None
        return [Review.model_validate(item) for item in payload]

    def start(
        self,
        request: AnalysisRequest,
        imported_reviews: list[Review] | None = None,
        allow_concurrent: bool = False,
    ) -> RunRecord:
        """提交并**立刻在本进程执行**（本机工作台与云端演示走的仍是这条路）。

        创建时即写入本进程租约，防止在创建与执行之间被同主机 worker 的队列执行者抢走。
        """
        now = datetime.now(UTC)
        run = self._create_run(
            request,
            imported_reviews=imported_reviews,
            allow_concurrent=allow_concurrent,
            lease_owner=self.owner,
            heartbeat_at=now,
        )
        run = self._update_run(run, status=RunStatus.RUNNING, last_error=None)
        return self._run_in_context(run, imported_reviews=imported_reviews)

    def resume(
        self,
        run_id: str,
        imported_reviews: list[Review] | None = None,
    ) -> RunRecord:
        """从检查点续跑。

        `imported_reviews` 用于「采集阶段尚未完成就中断」的情形（超时或首次失败
        发生在 collect 之前）：此时检查点里没有评论，必须重新提供导入文件才能继续。
        采集已完成时会直接读检查点，该参数被忽略。
        """
        return self._claim_and_run(
            run_id,
            imported_reviews,
            event_message="Analysis run resumed",
            clear_cancel=True,
        )

    def _claim_and_run(
        self,
        run_id: str,
        imported_reviews: list[Review] | None = None,
        *,
        event_message: str | None = None,
        clear_cancel: bool = False,
    ) -> RunRecord:
        """认领一个无人持有的运行并执行它——`execute` 与 `resume` 共用的那一段。

        超时停止的运行同样可接管——它们都停在检查点上。进程被硬杀留下的 running
        运行，只要确认持有者进程已经不在，同样可以接管：这是崩溃恢复的唯一入口。
        """
        run = self.repository.get_run(run_id)
        if not self.repository.can_resume(run, timeout_seconds=self.lease_timeout_seconds):
            return run

        taken = self.repository.take_over(
            run_id, owner=self.owner, timeout_seconds=self.lease_timeout_seconds
        )
        if taken is None:
            # 竞态：另一个进程刚好抢先接管了。它活着，所以这里必须就此打住——
            # 两个执行者写同一份检查点会把结果搅坏。
            return self.repository.get_run(run_id)

        if self.repository.cancel_requested(run_id) and not clear_cancel:
            # 排队期间就被请求取消：执行者拿到它时应当直接了结，而不是"先跑起来再说"
            return self._stop(
                self._update_run(taken, status=RunStatus.RUNNING, last_error=None),
                status=RunStatus.CANCELLED,
                error=None,
                message="Run cancelled before it started",
            )
        if clear_cancel:
            # 人明确要求继续，旧的取消意图必须让路，否则续跑会立刻又把自己停掉
            self.repository.clear_cancel(run_id)
        run = self._update_run(taken, status=RunStatus.RUNNING, last_error=None)
        if event_message:
            self._add_event(run, event_message)
        return self._run_in_context(run, imported_reviews=imported_reviews)

    def _run_in_context(
        self,
        run: RunRecord,
        imported_reviews: list[Review] | None = None,
    ) -> RunRecord:
        """在带 run_id / stage 上下文的范围内执行，结束后**必定还原**。

        这两个 contextvar 供 provider 归集模型用量。若不还原，值会泄漏到运行
        之外的调用（例如流水线跑完后 Agent 侧再发起的模型调用），把成本记到
        一个已经结束的运行上。
        """
        if imported_reviews is None:
            # 三条执行入口（start / resume / run_claimed）共用的兜底：评论没在手上，
            # 就从提交时落盘的那份读——执行者可能是另一个进程，甚至在几天之后。
            imported_reviews = self._load_imported_reviews(run.run_id)
        self._deadline = (
            None
            if self.max_duration_seconds is None
            else time.monotonic() + self.max_duration_seconds
        )
        run_token = current_run_id.set(run.run_id)
        stage_token = current_stage.set(None)
        try:
            with tracing.span(
                "analysis.run",
                **{"run.id": run.run_id, "run.mode": run.mode, "run.is_live": run.is_live},
            ):
                return self._execute(run, imported_reviews=imported_reviews)
        except RunCancelled:
            # 与超时同构：停在检查点上，已完成阶段全部保留，随时可续跑
            return self._stop(
                self.repository.get_run(run.run_id),
                status=RunStatus.CANCELLED,
                error=None,
                message="Run cancelled at a stage boundary",
            )
        except RunDeadlineExceeded as exc:
            # 停在检查点上：已完成阶段全部保留，调高上限即可续跑
            return self._stop(
                self.repository.get_run(run.run_id),
                status=RunStatus.TIMED_OUT,
                error=str(exc),
                message="Run exceeded the configured max duration",
            )
        except Exception as exc:
            # 未预期异常：把运行从 RUNNING 落盘为 FAILED，避免活着的进程 PID 永久锁住 App
            try:
                current = self.repository.get_run(run.run_id)
                self._stop(
                    current,
                    status=RunStatus.FAILED,
                    error=self._safe_error(exc, imported_reviews),
                    message="Unexpected execution failure",
                )
            except Exception:
                logger.warning("异常收尾失败 run_id=%s", run.run_id, exc_info=True)
            raise
        except BaseException:
            # 非 Exception 中断（如 Streamlit StopException / KeyboardInterrupt）：释放租约
            try:
                current = self.repository.get_run(run.run_id)
                if current.status is RunStatus.RUNNING:
                    self._update_run(current, lease_owner=None, heartbeat_at=None)
            except Exception:
                logger.warning("中断后释放租约失败 run_id=%s", run.run_id, exc_info=True)
            raise
        finally:
            if self._stage_span is not None:
                tracing.end_span(self._stage_span)
                self._stage_span = None
            self._stage_timing = None
            self._deadline = None
            current_stage.reset(stage_token)
            current_run_id.reset(run_token)

    def _execute(
        self,
        run: RunRecord,
        imported_reviews: list[Review] | None = None,
    ) -> RunRecord:
        collected_output = self.repository.get_output(run.run_id, Stage.COLLECT)
        if collected_output is None:
            run = self._begin_stage(run, Stage.COLLECT)
            try:
                reviews = self._collect_reviews(run.request, imported_reviews)
            except (CollectionError, InputDataError) as exc:
                return self._stop(
                    run,
                    status=RunStatus.FAILED,
                    error=self._safe_error(exc),
                    message="Review collection failed",
                )
            self.repository.save_output(
                run.run_id,
                Stage.COLLECT,
                {"reviews": self._dump_models(reviews)},
            )
            self._add_event(
                run,
                "Review collection completed",
                {"review_count": len(reviews)},
            )
        else:
            reviews = self._load_models(collected_output, "reviews", Review)

        cleaned_output = self.repository.get_output(run.run_id, Stage.CLEAN)
        if cleaned_output is None:
            run = self._begin_stage(run, Stage.CLEAN)
            cleaning_result = clean_reviews(reviews)
            cleaned_reviews = cleaning_result.reviews
            self.repository.save_output(
                run.run_id,
                Stage.CLEAN,
                cleaning_result.model_dump(mode="json"),
            )
            self._add_event(
                run,
                "Review cleaning completed",
                {
                    "input_count": cleaning_result.stats.input_count,
                    "output_count": cleaning_result.stats.output_count,
                },
            )
        else:
            cleaning_result = CleaningResult.model_validate(cleaned_output)
            cleaned_reviews = cleaning_result.reviews

        batch_results, run = self._analyze_batches(run, cleaned_reviews)
        cleaned_reviews = apply_review_summaries(cleaned_reviews, batch_results)
        cleaning_result = cleaning_result.model_copy(update={"reviews": cleaned_reviews})
        self.repository.save_output(
            run.run_id,
            Stage.CLEAN,
            cleaning_result.model_dump(mode="json"),
        )
        if run.status == RunStatus.WAITING:
            return run

        consolidation_output = self.repository.get_output(run.run_id, Stage.CONSOLIDATE)
        if consolidation_output is None:
            run = self._begin_stage(run, Stage.CONSOLIDATE)
            try:
                consolidated = self._consolidate(
                    batch_results,
                    run.request.analysis_goal,
                    cleaned_reviews,
                )
            except RecoverableModelError as exc:
                return self._wait(run, exc, cleaned_reviews)
            self.repository.save_output(
                run.run_id,
                Stage.CONSOLIDATE,
                consolidated.model_dump(mode="json"),
            )
            self._add_event(
                run,
                "Finding consolidation completed",
                {"finding_count": len(consolidated.findings)},
            )
        else:
            consolidated = ConsolidationResult.model_validate(consolidation_output)

        evidence_audit: EvidenceAuditResult | None = None
        if self.services.evidence_auditor is not None:
            audit_output = self.repository.get_output(
                run.run_id,
                Stage.AUDIT_EVIDENCE,
            )
            if audit_output is None:
                run = self._begin_stage(run, Stage.AUDIT_EVIDENCE)
                try:
                    evidence_audit = self._audit_evidence(
                        consolidated,
                        cleaned_reviews,
                        run.request.analysis_goal,
                    )
                except RecoverableModelError as exc:
                    return self._wait(run, exc, cleaned_reviews)
                self.repository.save_output(
                    run.run_id,
                    Stage.AUDIT_EVIDENCE,
                    evidence_audit.model_dump(mode="json"),
                )
                self._add_event(
                    run,
                    "Finding evidence audit completed",
                    {"finding_count": len(evidence_audit.findings)},
                )
            else:
                evidence_audit = EvidenceAuditResult.model_validate(audit_output)

        validation_output = self.repository.get_output(run.run_id, Stage.VALIDATE_FINDINGS)
        if validation_output is None:
            run = self._begin_stage(run, Stage.VALIDATE_FINDINGS)
            findings, finding_report = self._validate_findings(
                consolidated,
                cleaned_reviews,
                evidence_audit,
            )
            self.repository.save_output(
                run.run_id,
                Stage.VALIDATE_FINDINGS,
                {
                    "findings": self._dump_models(findings),
                    "report": finding_report.model_dump(mode="json"),
                },
            )
            self._add_event(
                run,
                "Finding validation completed",
                {
                    "finding_count": len(findings),
                    "valid": finding_report.valid,
                },
            )
        else:
            findings = self._load_models(validation_output, "findings", Finding)

        planning_output = self.repository.get_output(run.run_id, Stage.PLAN)
        if planning_output is None:
            run = self._begin_stage(run, Stage.PLAN)
            try:
                requirements = self._build_requirements(
                    findings,
                    run.request.analysis_goal,
                    len(cleaned_reviews),
                )
            except RecoverableModelError as exc:
                return self._wait(run, exc, cleaned_reviews)
            self.repository.save_output(
                run.run_id,
                Stage.PLAN,
                {
                    "requirements": self._dump_models(requirements),
                    "quantity_notice": (
                        "可验证证据不足，因此本次输出少于 5 个核心需求。"
                        if len(requirements) < 5
                        else None
                    ),
                },
            )
            self._add_event(
                run,
                "Product planning completed",
                {"requirement_count": len(requirements)},
            )
        else:
            requirements = self._load_models(
                planning_output,
                "requirements",
                Requirement,
            )

        tests_output = self.repository.get_output(run.run_id, Stage.GENERATE_TESTS)
        if tests_output is None:
            run = self._begin_stage(run, Stage.GENERATE_TESTS)

            def _refresh_heartbeat() -> None:
                nonlocal run
                run = self._update_run(run)

            try:
                test_cases = self._build_test_cases(
                    requirements,
                    on_progress=_refresh_heartbeat,
                )
            except RecoverableModelError as exc:
                return self._wait(run, exc, cleaned_reviews)
            self.repository.save_output(
                run.run_id,
                Stage.GENERATE_TESTS,
                {"test_cases": self._dump_models(test_cases)},
            )
            self._add_event(
                run,
                "Test generation completed",
                {"test_case_count": len(test_cases)},
            )
        else:
            test_cases = self._load_models(tests_output, "test_cases", TestCase)

        traceability_output = self.repository.get_output(
            run.run_id,
            Stage.VALIDATE_TRACEABILITY,
        )
        if traceability_output is None:
            run = self._begin_stage(run, Stage.VALIDATE_TRACEABILITY)
            traceability_report = self._validate_traceability(
                {review.review_id for review in cleaned_reviews},
                findings,
                requirements,
                test_cases,
            )
            self.repository.save_output(
                run.run_id,
                Stage.VALIDATE_TRACEABILITY,
                traceability_report.model_dump(mode="json"),
            )
            self._add_event(
                run,
                "Traceability validation completed",
                {
                    "valid": traceability_report.valid,
                    "issue_count": len(traceability_report.issues),
                },
            )
        else:
            traceability_report = ValidationReport.model_validate(traceability_output)

        if not traceability_report.valid:
            run = self._update_run(
                run,
                current_stage=Stage.VALIDATE_TRACEABILITY,
                status=RunStatus.PARTIAL,
                coverage_ratio=min(run.coverage_ratio, 0.99),
                last_error=None,
            )
            self._add_event(
                run,
                "Traceability validation found unresolved issues",
                {"valid": False, "issue_count": len(traceability_report.issues)},
            )
            return run

        run = self._update_run(
            run,
            current_stage=Stage.COMPLETE,
            status=RunStatus.COMPLETED,
            coverage_ratio=1,
            last_error=None,
        )
        self._add_event(run, "Analysis run completed", {"valid": True})
        return run

    def _analyze_batches(
        self,
        run: RunRecord,
        reviews: list[Review],
    ) -> tuple[list[BatchAnalysisResult], RunRecord]:
        manifest = self.repository.get_output(
            run.run_id,
            Stage.ANALYZE_BATCHES,
        )
        if manifest is None:
            batches = make_review_batches(
                reviews,
                max_reviews=self.services.batch_size,
                max_characters=self.services.batch_max_characters,
            )
            manifest = self._make_batch_manifest(batches)
            self.repository.save_output(
                run.run_id,
                Stage.ANALYZE_BATCHES,
                manifest,
            )
        else:
            batches = self._restore_batches(manifest, reviews)

        saved_outputs = [
            self.repository.get_output(
                run.run_id,
                Stage.ANALYZE_BATCHES,
                batch_index=index,
            )
            for index in range(len(batches))
        ]
        completed_count = sum(output is not None for output in saved_outputs)
        analysis_incomplete = not manifest.get("completed", False) or completed_count < len(batches)
        if analysis_incomplete:
            run = self._begin_stage(
                run,
                Stage.ANALYZE_BATCHES,
                current_batch=self._first_missing(saved_outputs),
                total_batches=len(batches),
                coverage_ratio=self._batch_coverage(
                    completed_count,
                    len(batches),
                ),
            )
        else:
            run = self._update_run(
                run,
                current_batch=len(batches),
                total_batches=len(batches),
                coverage_ratio=self._batch_coverage(
                    completed_count,
                    len(batches),
                ),
            )

        results: list[BatchAnalysisResult] = []
        for index, batch in enumerate(batches):
            saved = saved_outputs[index]
            if saved is not None:
                results.append(BatchAnalysisResult.model_validate(saved))
                continue

            run = self._update_run(run, current_batch=index)
            try:
                if self.services.batch_analyzer is None:
                    raise RecoverableModelError(
                        "模型未配置：请先配置 DEEPSEEK_API_KEY 后从检查点继续"
                    )
                result = BatchAnalysisResult.model_validate(
                    self.services.batch_analyzer(
                        batch,
                        run.request.analysis_goal,
                    )
                )
            except RecoverableModelError as exc:
                run = self._update_run(
                    run,
                    current_stage=Stage.ANALYZE_BATCHES,
                    status=RunStatus.WAITING,
                    current_batch=index,
                    total_batches=len(batches),
                    coverage_ratio=self._batch_coverage(
                        completed_count,
                        len(batches),
                    ),
                    last_error=self._safe_error(exc, reviews),
                )
                self._add_event(
                    run,
                    "Batch analysis paused for retry",
                    {
                        "batch_index": index,
                        "completed_batches": completed_count,
                        "total_batches": len(batches),
                    },
                )
                return results, run

            self.repository.save_output(
                run.run_id,
                Stage.ANALYZE_BATCHES,
                result.model_dump(mode="json"),
                batch_index=index,
            )
            results.append(result)
            completed_count += 1
            run = self._update_run(
                run,
                current_batch=index + 1,
                total_batches=len(batches),
                coverage_ratio=self._batch_coverage(
                    completed_count,
                    len(batches),
                ),
            )
            self._add_event(
                run,
                "Batch analysis completed",
                {
                    "batch_index": index,
                    "completed_batches": completed_count,
                    "total_batches": len(batches),
                },
            )

        if analysis_incomplete:
            completed_manifest = dict(manifest)
            completed_manifest["completed"] = True
            self.repository.save_output(
                run.run_id,
                Stage.ANALYZE_BATCHES,
                completed_manifest,
            )
            self._add_event(
                run,
                "All review batches analyzed",
                {"total_batches": len(batches)},
            )
        return results, run

    def _collect_reviews(
        self,
        request: AnalysisRequest,
        imported_reviews: list[Review] | None,
    ) -> list[Review]:
        if request.source_type == SourceType.ONLINE:
            if self.services.collector is None:
                raise CollectionError("online collection requires a collector")
            if not request.app_url:
                raise CollectionError("online collection requires an app URL")
            collected = self.services.collector.collect(
                request.app_url,
                request.review_limit,
            )
            return [Review.model_validate(review) for review in collected]

        if imported_reviews is None:
            raise CollectionError("imported reviews are required for this source")
        return [Review.model_validate(review) for review in imported_reviews]

    def _consolidate(
        self,
        batch_results: list[BatchAnalysisResult],
        goal: str,
        reviews: list[Review],
    ) -> ConsolidationResult:
        if self.services.consolidator is None:
            return ConsolidationResult(
                findings=[finding for result in batch_results for finding in result.findings]
            )
        parameters = inspect.signature(self.services.consolidator).parameters
        if len(parameters) >= 3:
            result = self.services.consolidator(batch_results, goal, reviews)
        else:
            result = self.services.consolidator(batch_results, goal)
        return ConsolidationResult.model_validate(result)

    def _validate_findings(
        self,
        consolidated: ConsolidationResult,
        reviews: list[Review],
        audit: EvidenceAuditResult | None = None,
    ) -> tuple[list[Finding], ValidationReport]:
        validator = self.services.finding_validator or validate_finding_drafts
        if audit is None:
            findings, report = validator(consolidated.findings, reviews)
        else:
            findings, report = validator(consolidated.findings, reviews, audit)
        return (
            [Finding.model_validate(finding) for finding in findings],
            ValidationReport.model_validate(report),
        )

    def _audit_evidence(
        self,
        consolidated: ConsolidationResult,
        reviews: list[Review],
        goal: str,
    ) -> EvidenceAuditResult:
        if self.services.evidence_auditor is None:
            return EvidenceAuditResult()
        return EvidenceAuditResult.model_validate(
            self.services.evidence_auditor(
                consolidated.findings,
                reviews,
                goal,
            )
        )

    def _build_requirements(
        self,
        findings: list[Finding],
        goal: str,
        total_reviews: int,
    ) -> list[Requirement]:
        if self.services.requirement_builder is None:
            return []
        return [
            Requirement.model_validate(requirement)
            for requirement in self.services.requirement_builder(
                findings,
                goal,
                total_reviews,
            )
        ]

    def _build_test_cases(
        self,
        requirements: list[Requirement],
        on_progress: Callable[[], None] | None = None,
    ) -> list[TestCase]:
        if self.services.test_case_builder is None:
            return []
        parameters = inspect.signature(self.services.test_case_builder).parameters
        if on_progress is not None and (
            "on_progress" in parameters
            or any(param.kind == inspect.Parameter.VAR_KEYWORD for param in parameters.values())
        ):
            raw_cases = self.services.test_case_builder(requirements, on_progress=on_progress)
        else:
            raw_cases = self.services.test_case_builder(requirements)
        return [TestCase.model_validate(test_case) for test_case in raw_cases]

    def _validate_traceability(
        self,
        review_ids: set[str],
        findings: list[Finding],
        requirements: list[Requirement],
        test_cases: list[TestCase],
    ) -> ValidationReport:
        validator = self.services.traceability_validator or validate_traceability
        return ValidationReport.model_validate(
            validator(review_ids, findings, requirements, test_cases)
        )

    def _begin_stage(
        self,
        run: RunRecord,
        stage: Stage,
        **updates: Any,
    ) -> RunRecord:
        # 取消只在**阶段边界**生效：同阶段内的批次不半途而废，已完成的阶段也不需要重做
        if self.repository.cancel_requested(run.run_id):
            raise RunCancelled(
                "运行已被请求取消，已在检查点停止；已完成的阶段全部保留，可随时续跑。"
            )
        if self._deadline is not None and time.monotonic() > self._deadline:
            raise RunDeadlineExceeded(
                f"运行超过最长时长限制（{self.max_duration_seconds:.0f} 秒），已在检查点停止；"
                "调高 RUN_MAX_DURATION_SECONDS 后可用同一 run_id 续跑。"
            )
        run = self._update_run(
            run,
            current_stage=stage,
            status=RunStatus.RUNNING,
            last_error=None,
            **updates,
        )
        self._add_event(run, f"Stage started: {stage.value}")
        # 成本按阶段归集，便于定位开销大头
        current_stage.set(stage.value)
        self._start_stage_timing(run.run_id, stage)
        return run

    def _start_stage_timing(self, run_id: str, stage: Stage) -> None:
        """开启一个阶段的计时，先把上一个阶段结算掉。"""
        self._finish_stage_timing(run_id)
        self._stage_timing = (stage, datetime.now(UTC), time.monotonic())
        # stage 的 span 挂在 run 的 span 下面；model 调用再挂在 stage 下面（三层嵌套）
        self._stage_span = tracing.start_span("pipeline.stage", **{"stage": stage.value})

    def _finish_stage_timing(self, run_id: str) -> None:
        """结算当前阶段耗时并落盘；没有正在计时的阶段就什么都不做。

        指标绝不能反过来搞挂主流程：写失败只留痕（与模型用量计量的处理方式一致）。
        """
        if self._stage_timing is None:
            return
        stage, started_at, started_monotonic = self._stage_timing
        self._stage_timing = None
        tracing.end_span(self._stage_span)
        self._stage_span = None
        ended_at = datetime.now(UTC)
        try:
            self.repository.record_stage_timing(
                run_id,
                stage,
                (time.monotonic() - started_monotonic) * 1000,
                started_at=started_at,
                ended_at=ended_at,
            )
        except Exception:
            logger.warning("阶段耗时记录失败（不影响主流程）stage=%s", stage.value, exc_info=True)

    def _wait(
        self,
        run: RunRecord,
        error: RecoverableModelError,
        reviews: list[Review],
    ) -> RunRecord:
        return self._stop(
            run,
            status=RunStatus.WAITING,
            error=self._safe_error(error, reviews),
            message="Model stage paused for retry",
        )

    def _stop(
        self,
        run: RunRecord,
        status: RunStatus,
        error: str | None,
        message: str,
    ) -> RunRecord:
        run = self._update_run(run, status=status, last_error=error)
        self._add_event(
            run,
            message,
            {"error_type": "recoverable" if status == RunStatus.WAITING else "failure"},
        )
        return run

    def _update_run(self, run: RunRecord, **updates: Any) -> RunRecord:
        updates["updated_at"] = datetime.now(UTC)
        # 每写一次运行就顺带刷心跳：租约的"持有者还活着"判定依赖它，而运行记录
        # 本来每个阶段/批次都会写一次，等于零额外成本。
        updates.setdefault("heartbeat_at", updates["updated_at"])
        # 状态一旦离开"运行中"，当前阶段就结束了——在**唯一的写入口**统一结算，
        # 而不是在每条终止路径上各补一次调用：漏掉一条，那一段耗时永远不进指标
        # （开发时就漏过 _analyze_batches 里直接写 WAITING 的那条）。
        if updates.get("status") is not None and updates["status"] is not RunStatus.RUNNING:
            self._finish_stage_timing(run.run_id)
        updated = run.model_copy(update=updates)
        self.repository.save_run(updated)
        return updated

    def _add_event(
        self,
        run: RunRecord,
        message: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        event = StageEvent(
            stage=run.current_stage,
            status=run.status,
            message=message,
            payload=payload or {},
            created_at=datetime.now(UTC),
        )
        self.repository.add_event(run.run_id, event)
        if self.on_event is not None:
            self.on_event(event)

    @staticmethod
    def _dump_models(models: list[Any]) -> list[dict[str, Any]]:
        return [model.model_dump(mode="json") for model in models]

    @staticmethod
    def _load_models(
        output: dict[str, Any],
        key: str,
        model_type: type[Any],
    ) -> list[Any]:
        return [model_type.model_validate(value) for value in output.get(key, [])]

    @staticmethod
    def _first_missing(outputs: list[dict[str, Any] | None]) -> int:
        return next(
            (index for index, output in enumerate(outputs) if output is None),
            len(outputs),
        )

    @staticmethod
    def _make_batch_manifest(
        batches: list[list[Review]],
    ) -> dict[str, Any]:
        batch_review_indices: list[list[int]] = []
        next_index = 0
        for batch in batches:
            batch_review_indices.append(list(range(next_index, next_index + len(batch))))
            next_index += len(batch)
        return {
            "batch_review_indices": batch_review_indices,
            "completed": False,
        }

    @staticmethod
    def _restore_batches(
        manifest: dict[str, Any],
        reviews: list[Review],
    ) -> list[list[Review]]:
        raw_boundaries = manifest.get("batch_review_indices")
        if not isinstance(raw_boundaries, list):
            raise ValueError("saved batch manifest is invalid")

        try:
            boundaries = [[int(index) for index in batch] for batch in raw_boundaries]
        except (TypeError, ValueError) as exc:
            raise ValueError("saved batch manifest is invalid") from exc

        expected_indices = list(range(len(reviews)))
        actual_indices = [index for batch in boundaries for index in batch]
        if actual_indices != expected_indices:
            raise ValueError("saved batch manifest does not match cleaned reviews")
        return [[reviews[index] for index in batch] for batch in boundaries]

    @staticmethod
    def _batch_coverage(completed: int, total: int) -> float:
        if total == 0:
            return 0
        return min(completed / total, 0.99)

    @staticmethod
    def _safe_error(error: Exception, reviews: list[Review] | None = None) -> str:
        return sanitize_error(error, reviews=reviews)
