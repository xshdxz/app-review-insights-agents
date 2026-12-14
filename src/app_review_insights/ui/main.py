from __future__ import annotations

import hashlib
import hmac
import logging
import os
import threading
from collections.abc import Callable
from pathlib import Path

import streamlit as st

from app_review_insights.config import Settings, load_settings
from app_review_insights.errors import (
    AppReviewInsightsError,
    ConcurrentRunError,
    InputDataError,
)
from app_review_insights.factory import (
    build_pipeline_services as _build_pipeline_services,
)
from app_review_insights.input_parsing import import_reviews, parse_app_store_url
from app_review_insights.llm.recording import load_recording, verify_input_fingerprint
from app_review_insights.models import (
    AnalysisRequest,
    RunRecord,
    RunStatus,
    SourceType,
    Stage,
    StageEvent,
)
from app_review_insights.monitor.health import HealthState, start_health_server
from app_review_insights.monitor.queue_executor import HEARTBEAT_INTERVAL_SECONDS
from app_review_insights.pipeline.orchestrator import (
    AnalysisOrchestrator,
    PipelineServices,
)
from app_review_insights.storage import RunRepository
from app_review_insights.storage.cache import (
    DEMO_ANALYSIS_GOAL,
    SAMPLE_PATH,
    build_demo_downloads,
    build_downloads,
    load_demo_run,
)
from app_review_insights.tracing import configure_tracing
from app_review_insights.ui.components import (
    format_event_message,
    render_model_status,
    render_provenance_legend,
    render_result_payloads,
    render_result_tabs,
    render_run_status,
)

EventWriter = Callable[[object], None]

_SOURCE_OPTIONS = ("在线采集", "JSON 导入", "CSV 导入")
_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_DEMO_PATH = _PROJECT_ROOT / "data" / "cache" / "demo-run.json"
_UPLOAD_DIR = _PROJECT_ROOT / "data" / "uploads"


class _RecoveredUpload:
    """Upload-like object restored from a saved file after a page reload."""

    def __init__(self, path: Path):
        self._path = path
        self.name = path.name

    def getvalue(self) -> bytes:
        return self._path.read_bytes()


_RESTORED_MARK = "_restored_from_params"


def _restore_inputs_from_query_params() -> None:
    """Restore input widgets from URL query params after a browser reload.

    Runs exactly once per session (a reload creates a fresh session); later
    reruns keep the user's current input untouched. Using a marker instead of
    per-key checks guarantees the mode is forced back even if some stale
    session values survive a reload.
    """
    if st.session_state.get(_RESTORED_MARK):
        return
    st.session_state[_RESTORED_MARK] = True
    params = st.query_params
    if "url" in params:
        st.session_state["input-app-url"] = params["url"]
    if "goal" in params:
        st.session_state["input-goal"] = params["goal"]
    if "mode" in params and params["mode"] in _SOURCE_OPTIONS:
        st.session_state["source-mode"] = params["mode"]
    if "limit" in params and params["limit"].isdigit():
        mode = st.session_state.get("source-mode", "在线采集")
        clamped = max(100, min(1000, int(params["limit"])))
        st.session_state[f"review-limit-{mode}"] = clamped
    if "upload" in params:
        raw_name = Path(str(params["upload"])).name
        if raw_name:
            upload_root = _UPLOAD_DIR.resolve()
            saved = (upload_root / raw_name).resolve()
            if saved.parent == upload_root and saved.is_file():
                st.session_state["restored-upload"] = str(saved)


def _sync_inputs_to_query_params(
    source_label: str,
    app_url: str,
    goal: str,
    review_limit: int,
    upload,
    *,
    demo_replay: bool = False,
) -> None:
    """把当前输入写进 URL 查询参数，用于浏览器刷新后恢复。

    三种情况下不写：
    - 演示模式：输入被锁定为样例，恢复机制没有意义；带参数进来的访客（例如别人分享
      的普通模式链接）会把参数继续挂在地址栏上外传，所以就地清干净；
    - 空值：空参数只让链接变长，url= 这类空值尤其容易被误读为「有一个地址」；
    - 条件写入的键在条件不成立时**删除**而不仅仅是不写：旧值留在键里会让用户已经
      清空的内容在刷新后复活，分享出去的链接也仍然带着他已经删掉的内容。
    """
    params = st.query_params
    if demo_replay:
        params.clear()
        return
    params["mode"] = source_label
    if source_label == "在线采集" and app_url:
        params["url"] = app_url
    else:
        params.pop("url", None)
    if goal:
        params["goal"] = goal
    else:
        params.pop("goal", None)
    params["limit"] = str(review_limit)
    restored = st.session_state.get("restored-upload")
    upload_name = Path(restored).name if restored else None
    if not upload_name and upload is not None and upload.name:
        upload_name = upload.name
    # upload 只属于导入模式。`restored-upload` 由上传动作写入且从不清理，只看它不看
    # 当前来源模式的话，从导入切到在线采集后文件名仍会被写回地址栏、刷新时再被种回去
    # ——与分享链接泄漏是同一族问题，只是换了条触发路径。
    if upload_name and source_label in ("JSON 导入", "CSV 导入"):
        params["upload"] = upload_name
    else:
        params.pop("upload", None)


def _persist_upload(upload) -> None:
    """Save an uploaded file so it survives a browser reload."""
    if upload is None or not getattr(upload, "name", ""):
        return
    restored = st.session_state.get("restored-upload")
    if restored and Path(restored).name == upload.name:
        return
    _UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    raw_bytes = upload.getvalue()
    digest = hashlib.sha256(raw_bytes).hexdigest()[:12]
    safe_name = Path(upload.name).name
    target = _UPLOAD_DIR / f"{digest}_{safe_name}"
    if not target.exists():
        target.write_bytes(raw_bytes)
    st.session_state["restored-upload"] = str(target)


#: 健康端点只启动一次。Streamlit 每次交互都会重跑脚本，不防就会起一堆服务器。
_health_server_started = False
_health_server_lock = threading.Lock()


def _ensure_health_server(settings: Settings, repository: RunRepository) -> None:
    """web 进程的健康/指标端点（best-effort，**默认不作为 Prometheus 抓取目标**）。

    生命周期是它的关键：Streamlit 的脚本**按会话执行**，没人打开页面时这段代码根本不会跑，
    端点也就不存在。因此 ops/prometheus.yml 只抓常驻的 worker——阶段耗时写在共享 SQLite 里，
    worker 读的是同一份数据，不抓 web 也不丢信息（见 D-14）。
    留着它是为了在页面对着的时候排查 web 进程自身。
    绑定失败只留痕：观测能力不能反过来拦住应用启动。

    **标志位只在启动成功后才置真**：端口被占用是暂时的（占用者可能退出），一次失败就被
    永久钉死会让该进程内所有后续重跑静默 return——连那条 warning 都不再有痕迹。
    """
    global _health_server_started
    if _health_server_started:
        return
    with _health_server_lock:
        if _health_server_started:
            return
        state = HealthState(
            duration_stats=lambda: {
                "stage": repository.stage_timing_summary(),
                "model": repository.model_latency_summary(),
            },
            # web 进程答不了「有没有执行者」（不消费队列），传 None 避免输出假零
            queue_stats=None,
        )
        try:
            start_health_server(state, host=settings.web_health_host, port=settings.web_health_port)
        except Exception:
            logging.getLogger("ari-web").warning(
                "web 健康端点启动失败（不影响应用）", exc_info=True
            )
            return
        state.set_ready(True)
        _health_server_started = True


#: 追踪同样只装配一次。
_tracing_configured = False
_tracing_lock = threading.Lock()


def _ensure_tracing(endpoint: str | None = None) -> None:
    """装配三层追踪（可选依赖；没装就是 no-op，不影响任何行为）。"""
    global _tracing_configured
    if _tracing_configured:
        return
    with _tracing_lock:
        if _tracing_configured:
            return
        _tracing_configured = True
        configure_tracing(endpoint=endpoint)


def build_services(use_fake_provider: bool = False) -> PipelineServices:
    return _build_pipeline_services(load_settings(), use_fake_provider=use_fake_provider)


def _build_services_or_degrade() -> tuple[PipelineServices, str | None]:
    """装配失败不抛到 UI：退化成无模型的流水线，由页面说明原因。

    配置错误（例如 DEMO_MODE=live 却没密钥）是用户能在页面上看懂并修好的，
    不该以整页 traceback 的形式呈现——这是设计约束「降级不崩溃」的直接落实。
    """
    try:
        return build_services(), None
    except AppReviewInsightsError as exc:
        fallback = _build_pipeline_services(load_settings(), use_fake_provider=True)
        return fallback, str(exc)


def _initialize_session_state(repository: RunRepository) -> None:
    if "run_id" not in st.session_state:
        runs = repository.list_runs()
        st.session_state["run_id"] = runs[0].run_id if runs else None


def _model_config_fingerprint(settings: Settings) -> str:
    payload = "\x1f".join(
        (
            settings.effective_model_api_key,
            settings.model_provider,
            settings.model_name,
            settings.model_base_url,
        )
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _model_state(settings: Settings, session_state=None) -> str:
    state = st.session_state if session_state is None else session_state
    if not settings.model_enabled:
        return "disabled"
    if not settings.effective_model_api_key:
        return "missing"
    verified_fingerprint = state.get("model_verified_fingerprint")
    if verified_fingerprint and hmac.compare_digest(
        verified_fingerprint,
        _model_config_fingerprint(settings),
    ):
        return "verified"
    return "configured"


def _model_key_source(settings: Settings) -> str | None:
    if not settings.effective_model_api_key:
        return None
    if os.environ.get("DEEPSEEK_API_KEY"):
        return "进程环境变量"
    return "项目 .env"


def _record_model_success(
    repository: RunRepository,
    run_id: str,
    settings: Settings,
    session_state=None,
) -> None:
    if repository.get_output(run_id, Stage.ANALYZE_BATCHES, batch_index=0) is not None:
        state = st.session_state if session_state is None else session_state
        state["model_verified_fingerprint"] = _model_config_fingerprint(settings)


_MODEL_KEY_CHECK = "model_key_check"


def _validate_model_key(settings: Settings, session_state=None) -> str | None:
    """One-shot lightweight key validation (cached per session).

    Returns "valid", "invalid" (authentication failure) or "unavailable"
    (network/service issue), or None when no validation is needed.
    """
    from app_review_insights.errors import RecoverableModelError
    from app_review_insights.llm.provider import DeepSeekProvider
    from app_review_insights.llm.schemas import BatchAnalysisResult

    state = st.session_state if session_state is None else session_state
    cached = state.get(_MODEL_KEY_CHECK)
    if cached:
        return cached
    if not settings.model_enabled or not settings.effective_model_api_key:
        return None

    try:
        provider = DeepSeekProvider.from_settings(settings)
        provider.max_retries = 0
        provider.retry_delays = ()
        provider.generate(
            "你是连通性测试助手。只输出空结果，不解释。",
            "返回空结果。",
            BatchAnalysisResult,
        )
        result = "valid"
    except RecoverableModelError as exc:
        message = str(exc)
        if "401" in message or "Authentication" in message or "invalid" in message.lower():
            result = "invalid"
        else:
            result = "unavailable"
    except Exception:
        result = "unavailable"
    state[_MODEL_KEY_CHECK] = result
    return result


def _source_type(source_label: str, upload_name: str | None) -> SourceType:
    if source_label == "在线采集":
        return SourceType.ONLINE
    if upload_name is None:
        raise InputDataError("请选择与导入模式对应的 JSON 或 CSV 评论文件。")

    suffix = upload_name.lower().rsplit(".", maxsplit=1)[-1]
    expected_suffix = "json" if source_label == "JSON 导入" else "csv"
    if suffix != expected_suffix:
        raise InputDataError(f"当前选择了 {source_label}，请上传 .{expected_suffix} 文件。")
    return SourceType.JSON if suffix == "json" else SourceType.CSV


def _build_request(
    source_label: str,
    app_url: str,
    analysis_goal: str,
    review_limit: int,
    upload_name: str | None,
    *,
    demo_replay: bool = False,
) -> AnalysisRequest:
    if demo_replay:
        # 演示模式没有数据来源可选（表单里被锁成「演示样例」），走 JSON 分支：
        # 录制脚本就是用 SourceType.JSON 录的，评论集由 _prepare_imported_reviews
        # 直接读样例，不再经过上传校验。
        return AnalysisRequest(
            source_type=SourceType.JSON,
            app_url=None,
            analysis_goal=analysis_goal.strip(),
            review_limit=review_limit,
        )
    source_type = _source_type(source_label, upload_name)
    normalized_url = app_url.strip()
    if source_type == SourceType.ONLINE:
        if not normalized_url:
            raise InputDataError("在线采集需要填写 App Store URL。")
        parse_app_store_url(normalized_url)
    return AnalysisRequest(
        source_type=source_type,
        app_url=normalized_url or None,
        analysis_goal=analysis_goal.strip(),
        review_limit=review_limit,
    )


def _max_duration_seconds() -> float | None:
    """整轮运行上限；0 或未配置表示不限制。"""
    return load_settings().run_max_duration_seconds or None


def _run_analysis(
    services: PipelineServices,
    request: AnalysisRequest,
    imported_reviews,
    event_writer: EventWriter | None = None,
) -> RunRecord:
    return AnalysisOrchestrator(
        services,
        on_event=event_writer,
        max_duration_seconds=_max_duration_seconds(),
    ).start(
        request,
        imported_reviews=imported_reviews,
    )


def _resume_analysis(
    services: PipelineServices,
    run_id: str,
    event_writer: EventWriter | None = None,
    imported_reviews=None,
) -> RunRecord:
    return AnalysisOrchestrator(
        services,
        on_event=event_writer,
        max_duration_seconds=_max_duration_seconds(),
    ).resume(run_id, imported_reviews=imported_reviews)


def _enqueue_analysis(
    services: PipelineServices,
    request: AnalysisRequest,
    imported_reviews,
) -> RunRecord:
    """队列模式：只提交，执行交给 worker。

    与 `_run_analysis` 的唯一区别就是**不在这里跑**——这正是"关掉标签页、运行照样跑完"
    的实现方式，也是队列模式存在的全部理由。
    """
    return AnalysisOrchestrator(services).enqueue(request, imported_reviews=imported_reviews)


def _render_queue_state(services: PipelineServices, run: RunRecord) -> None:
    """队列模式下"排队中 / 正在跑"的状态，含一句关于执行者在不在的实话。

    这是队列模式带给界面的新问题：**没人消费队列时，运行会一直停在排队中**，而界面
    此前无从知道。宁可直说"现在没有执行者"，也不要让用户对着一个"运行中"干等。
    """
    if run.status is RunStatus.PENDING:
        st.caption(f"已入队，等待执行者接手（运行 ID：`{run.run_id}`）。")
    else:
        st.caption(f"执行者正在运行（运行 ID：`{run.run_id}`）。")
    if services.repository.executor_seen_within(HEARTBEAT_INTERVAL_SECONDS * 3):
        st.caption("执行者在线。")
    else:
        st.warning(
            "最近没有检测到队列执行者，这条运行不会被接手。请启动 worker"
            "（`python -m app_review_insights.monitor.worker`，或确认 compose 里"
            "worker 容器在跑），或把 EXECUTION_MODE 改回 inline。",
            icon=":material/hourglass_disabled:",
        )
    if st.button("刷新状态", icon=":material/refresh:", width="stretch"):
        st.rerun()


def _prepare_imported_reviews(
    request: AnalysisRequest,
    upload,
    *,
    demo_replay: bool = False,
):
    if demo_replay:
        # 演示模式忽略上传与 URL：录制件是在仓库样例上录的，
        # 也**不能**按 review_limit 截断——回放靠输入指纹一致才命中。
        reviews = import_reviews(SAMPLE_PATH.read_bytes(), SAMPLE_PATH.name, app_id="demo")
        # 回放前先确认录制件与本次输入是同一份。校验放在这里而不是装配期：
        # factory 装配时还看不到本次输入，只有这里才知道「这次要回放的到底是哪份输入」。
        # 放在 _run_analysis 之前，因此失败时连运行记录都不会创建，更不会有阶段输出落盘。
        verify_input_fingerprint(load_recording(load_settings().demo_replay_path), reviews)
        return reviews
    if request.source_type == SourceType.ONLINE:
        return None
    if upload is None:
        raise InputDataError("请选择与导入模式对应的评论文件。")
    reviews = import_reviews(upload.getvalue(), upload.name, app_id="imported")
    return reviews[: request.review_limit]


def _reviews_for_resume(
    services: PipelineServices,
    run: RunRecord,
    upload,
    *,
    demo_replay: bool = False,
):
    """续跑前按需重新提供输入评论。

    中断发生在采集完成**之前**时，检查点里根本没有评论，续跑必须重新拿到输入——
    `orchestrator.resume()` 的 docstring 一直这么要求，但界面此前从不传这个参数，
    于是 JSON/CSV 来源的运行在采集前中断后，续跑只会以 CollectionError 收场。

    COLLECT 已经有输出 ⇒ 评论就存在检查点里，直接用，不需要也不该重新导入。
    """
    if services.repository.get_output(run.run_id, Stage.COLLECT) is not None:
        return None
    if run.request.source_type == SourceType.ONLINE:
        # 在线来源可以重新采集，不需要文件
        return None
    if upload is None and not demo_replay:
        raise InputDataError(
            "这次运行在评论采集完成之前就中断了，检查点里还没有评论。"
            "请重新选择同一份评论文件后再点继续。"
        )
    return _prepare_imported_reviews(run.request, upload, demo_replay=demo_replay)


def _update_live_status(status, run: RunRecord) -> None:
    if run.status == RunStatus.COMPLETED:
        status.update(label="分析完成", state="complete", expanded=False)
    elif run.status == RunStatus.WAITING:
        status.update(label="进度已保存，等待模型恢复", state="error", expanded=True)
    elif run.status in (RunStatus.FAILED, RunStatus.PARTIAL):
        status.update(label="运行未完整完成，请查看状态与限制", state="error")
    else:
        status.update(label="运行已保存", state="complete", expanded=False)


def _render_input_form(settings: Settings, model_ready: bool, *, demo_replay: bool = False):
    with st.container(border=True):
        st.subheader("新建审阅档案", anchor=False)
        app_url = ""
        upload = None
        if demo_replay:
            # 演示模式锁死数据来源：回放命中的前提是输入与录制时逐字一致
            st.selectbox(
                "数据来源",
                ["演示样例"],
                disabled=True,
                help="演示模式回放的是样例上的运行结果；换成别的输入将无法命中录制。",
                key="source-mode-locked",
            )
            st.caption(f"样例文件：{SAMPLE_PATH.name}")
            source_label = "演示样例"
        else:
            source_label = st.segmented_control(
                "数据来源",
                _SOURCE_OPTIONS,
                default="在线采集",
                required=True,
                width="stretch",
                key="source-mode",
            )
        # 控件直接渲染（带 key 即时写入 session_state），
        # 页面刷新后输入保持，避免回到默认表单。
        if source_label == "在线采集":
            app_url = st.text_input(
                "App 地址（URL）",
                placeholder="https://apps.apple.com/us/app/example/id123456789",
                help="在线采集支持任意区 App Store（区域取自链接中的区号，如 /us/、/gb/）。",
                key="input-app-url",
            )
        if demo_replay:
            # 分析目标同样进 prompt：锁成录制时那一句，且用独立 key——
            # 否则 URL 参数（input-goal）能把它改成别的值，回放就全量未命中了。
            analysis_goal = st.text_area(
                "分析目标",
                value=DEMO_ANALYSIS_GOAL,
                height=100,
                disabled=True,
                help="演示模式回放的是这句话下的运行结果；改动目标将无法命中录制。",
                key="goal-locked",
            )
        else:
            analysis_goal = st.text_area(
                "分析目标",
                value=DEMO_ANALYSIS_GOAL,
                height=100,
                key="input-goal",
            )
        maximum_limit = 1000
        review_limit = st.slider(
            "评论数量",
            min_value=100,
            max_value=maximum_limit,
            value=min(settings.default_review_limit, maximum_limit),
            step=1,
            # 演示模式锁死：回放不按 review_limit 截断，能拖动却什么都不发生的控件
            # 比禁用的控件更糟——它会教访客「这个应用会忽略我的输入」。
            disabled=demo_replay,
            help=(
                "演示模式回放的是录制时那一次运行，评论条数不参与回放，因此锁定。"
                if demo_replay
                else (
                    "在线采集与文件导入统一支持 100–1000 条；"
                    "在线采集实际条数以 Apple 接口为准，不足部分会在运行局限中披露。"
                )
            ),
            key=f"review-limit-{source_label}",
        )
        if source_label in ("JSON 导入", "CSV 导入"):
            suffix = "json" if source_label == "JSON 导入" else "csv"
            upload = st.file_uploader(
                f"{suffix.upper()} 评论文件",
                type=[suffix],
                help="字段格式沿用项目的数据格式约定，并兼容页面导出的中文表头。",
                key=f"review-upload-{suffix}",
            )
            _persist_upload(upload)
            if upload is None and st.session_state.get("restored-upload"):
                restored = Path(st.session_state["restored-upload"])
                if restored.is_file():
                    st.info(f"已恢复上传文件：{restored.name}")
                    upload = _RecoveredUpload(restored)
                else:
                    st.session_state.pop("restored-upload", None)
        submitted = st.button(
            "开始分析",
            type="primary",
            icon=":material/play_arrow:",
            disabled=not model_ready,
            width="stretch",
            key="start-analysis",
        )
    _sync_inputs_to_query_params(
        source_label, app_url, analysis_goal, review_limit, upload, demo_replay=demo_replay
    )
    return submitted, source_label, app_url, analysis_goal, review_limit, upload


def _render_downloads(downloads: dict[str, bytes], *, key_prefix: str) -> None:
    st.subheader("下载交付物", anchor=False)
    with st.container(horizontal=True, gap="small"):
        st.download_button(
            "下载清洗评论 JSON",
            downloads["cleaned_reviews"],
            "cleaned-reviews.json",
            mime="application/json",
            icon=":material/download:",
            on_click="ignore",
            key=f"{key_prefix}-cleaned",
        )
        st.download_button(
            "下载产品需求（PRD）JSON",
            downloads["prd"],
            "prd.json",
            mime="application/json",
            icon=":material/download:",
            on_click="ignore",
            key=f"{key_prefix}-prd",
        )
        st.download_button(
            "下载测试用例 CSV",
            downloads["test_cases"],
            "test-cases.csv",
            mime="text/csv",
            icon=":material/download:",
            on_click="ignore",
            key=f"{key_prefix}-tests",
        )
        st.download_button(
            "下载证据链 CSV",
            downloads["traceability"],
            "traceability.csv",
            mime="text/csv",
            icon=":material/download:",
            on_click="ignore",
            key=f"{key_prefix}-traceability",
        )


def _render_demo_archive() -> None:
    try:
        demo = load_demo_run(_DEMO_PATH)
        run = RunRecord.model_validate(demo["run"])
        events = [StageEvent.model_validate(item) for item in demo.get("events", [])]
    except (KeyError, OSError, ValueError) as exc:
        st.error(f"无法读取历史演示缓存：{exc}", icon=":material/database_off:")
        return

    st.warning(
        "当前展示历史缓存演示，不是本次实时分析；结果仅用于离线演示界面与证据链。",
        icon=":material/history:",
    )
    left, right = st.columns([3, 1], gap="large", vertical_alignment="top")
    with left:
        with st.container(border=True):
            st.subheader("历史审阅档案", anchor=False)
            st.caption(
                f"生成时间：{demo['collected_at']} · 模型：{demo.get('model_name', '未记录')}"
            )
            st.caption("数据方式：人工样例 JSON（非 App Store 实时采集）")
            st.write(f"参考 App（仅作为演示上下文）：{demo.get('source_app_url', '未记录')}")
        render_result_payloads(run, demo["result"], "historical-demo", events)
        _render_downloads(build_demo_downloads(demo), key_prefix="demo")

    with right:
        with st.container(border=True):
            st.subheader("演示状态", anchor=False)
            st.badge("历史缓存", color="orange", icon=":material/history:")
            st.badge("非实时", color="gray", icon=":material/cloud_off:")
            st.caption(f"运行 ID：`{run.run_id}`")
            st.write("实时模型调用：`未执行`")
            st.write("缓存标签校验：`已通过`")


def _load_run_or_clear(repository: RunRepository, run_id: str | None) -> RunRecord | None:
    if not run_id:
        return None
    try:
        return repository.get_run(run_id)
    except KeyError:
        st.session_state.pop("run_id", None)
        st.session_state.pop("pending_resume", None)
        return None


def main() -> None:
    st.set_page_config(
        page_title="证据审阅工作台 · App Review Insights",
        page_icon=":material/fact_check:",
        layout="wide",
        initial_sidebar_state="collapsed",
    )

    settings = load_settings()
    services, wiring_error = _build_services_or_degrade()
    # 计划书规定：按钮禁用条件 = 显式禁用 或 未配置密钥；
    # 密钥已填写（无论有效无效）即可开始，无效密钥在模型环节失败后
    # 保留检查点，换回有效密钥后同一 run_id 续跑。
    # 演示模式（回放）同样可以开始——这是无密钥部署的默认形态。
    # 装配失败（wiring_error）时流水线是无模型的降级形态：此时即使 model_available
    # 为真（例如 DEMO_MODE=replay 但录制件缺失），点下去也只会停在
    # 「请先配置 DEEPSEEK_API_KEY」，而真因在横幅里——按钮必须禁用。
    demo_replay = settings.demo_replay_active and settings.demo_replay_path.exists()
    model_ready = (settings.model_available or demo_replay) and wiring_error is None
    _initialize_session_state(services.repository)
    _ensure_health_server(settings, services.repository)
    # 追踪未启用（没装可选 extra）时这里什么都不做
    _ensure_tracing(endpoint=settings.otel_exporter_otlp_endpoint)
    # 浏览器刷新会清空 session_state：从 URL 参数恢复输入，保持中断前的页面。
    _restore_inputs_from_query_params()
    model_state = _model_state(settings)

    if wiring_error:
        st.warning(f"模型装配未完成：{wiring_error}", icon=":material/key_off:")

    st.title("证据审阅工作台", anchor=False)
    st.caption(
        "编辑部档案 · 将 App Store 评论整理为可核验的问题发现、产品需求（PRD）、测试用例与证据链"
    )
    render_provenance_legend()
    render_model_status(
        model_state,
        _model_key_source(settings),
    )
    if demo_replay:
        st.warning(
            "演示模式：回放一次真实运行的模型输出，不调用外部 API，输入固定为仓库自带样例；"
            "点「开始分析」可在样例上跑完整条流水线。",
            icon=":material/replay:",
        )
    demo_mode = st.toggle(
        "查看历史缓存演示",
        help="无需模型密钥；始终明确标记为历史缓存和非实时结果。",
        key="demo-mode",
    )
    if demo_mode:
        _render_demo_archive()
        return

    # 已配置密钥但未验证时，做一次轻量连通性验证：
    # 无效密钥立即提示，而不是等到分析时才暴露；按钮保持可点
    # （计划书：无效密钥进入等待恢复后可续跑）。
    if model_state == "configured":
        key_check = _validate_model_key(settings)
        if key_check == "valid":
            st.session_state["model_verified_fingerprint"] = _model_config_fingerprint(settings)
        elif key_check == "invalid":
            st.warning(
                "模型状态：DeepSeek 密钥无效（认证失败）。"
                "开始分析后流程会在模型环节暂停并保留进度；"
                "修正 .env 中的 DEEPSEEK_API_KEY 后，点击“继续分析”完成运行。",
                icon=":material/key_off:",
            )
        elif key_check == "unavailable":
            st.warning(
                "模型状态：暂时无法连接模型服务。仍可尝试分析，失败后可从检查点继续。",
                icon=":material/cloud_off:",
            )

    left, right = st.columns([3, 1], gap="large", vertical_alignment="top")
    with left:
        submitted, source_label, app_url, goal, limit, upload = _render_input_form(
            settings, model_ready, demo_replay=demo_replay
        )
        st.download_button(
            "下载样例评论 JSON",
            SAMPLE_PATH.read_bytes(),
            "reviews-sample.json",
            mime="application/json",
            icon=":material/download:",
            on_click="ignore",
            key="sample-reviews-download",
        )
        if submitted:
            if not model_ready:
                st.error("实时模型不可用，请先配置 MODEL_API_KEY。")
            else:
                try:
                    request = _build_request(
                        source_label,
                        app_url,
                        goal,
                        limit,
                        upload.name if upload else None,
                        demo_replay=demo_replay,
                    )
                    imported_reviews = _prepare_imported_reviews(
                        request, upload, demo_replay=demo_replay
                    )
                except (InputDataError, ConcurrentRunError, ValueError) as exc:
                    st.error(str(exc), icon=":material/input:")
                else:
                    if settings.execution_mode == "queued":
                        # 提交即撒手：执行者是另一个进程，页面关掉也不影响这次运行
                        try:
                            queued = _enqueue_analysis(services, request, imported_reviews)
                        except (InputDataError, ConcurrentRunError, ValueError) as exc:
                            st.error(str(exc), icon=":material/warning:")
                        else:
                            st.session_state["run_id"] = queued.run_id
                            st.rerun()
                    else:
                        live_status = st.status("正在执行分析工作流", expanded=True)
                        run = _run_analysis(
                            services,
                            request,
                            imported_reviews,
                            event_writer=lambda event: live_status.write(
                                format_event_message(event.message)
                            ),
                        )
                        st.session_state["run_id"] = run.run_id
                        _record_model_success(services.repository, run.run_id, settings)
                        _update_live_status(live_status, run)

        run_id = st.session_state.get("run_id")
        run = _load_run_or_clear(services.repository, run_id)
        if run is not None:
            events = services.repository.list_events(run.run_id)
            st.subheader("当前档案", anchor=False)
            if not run.is_live:
                # 结果视图沿用同一套 is_live/mode 标注（设计文档 §7）：回放跑出来的结果
                # 与实时结果在页面上要分得开，下载下来的四件产物也带同一组标注。
                st.badge("回放运行", color="orange", icon=":material/replay:")
                st.badge("非实时", color="gray", icon=":material/cloud_off:")
            render_result_tabs(services.repository, run.run_id, events)
            _render_downloads(
                build_downloads(services.repository, run.run_id),
                key_prefix=f"run-{run.run_id}",
            )
        else:
            with st.container(border=True):
                st.subheader("当前档案", anchor=False)
                st.caption("尚未创建分析运行。点击“开始分析”后，各阶段输出会保存在档案库中。")

    with right:
        run_id = st.session_state.get("run_id")
        run = _load_run_or_clear(services.repository, run_id)
        if run is not None:
            events = services.repository.list_events(run.run_id)
            pending = st.session_state.get("pending_resume")
            # 与编排器共用同一个判定（storage/lease.can_resume）：此前界面和编排器
            # 各写一份状态元组，两边一旦漂移就会出现"按钮能点、点下去什么都不做"。
            resumable = services.repository.can_resume(
                run, timeout_seconds=settings.lease_timeout_seconds
            )
            if pending == run.run_id and resumable:
                if settings.execution_mode == "queued":
                    # 队列模式下的「继续」＝重新入队：本进程不执行，交给执行者。
                    # 与 inline 的区别正在这里——运行不再绑在这个浏览器会话上。
                    requeued = services.repository.requeue(
                        run.run_id, timeout_seconds=settings.lease_timeout_seconds
                    )
                    st.session_state.pop("pending_resume", None)
                    if requeued is None:
                        st.error(
                            "这条运行仍被执行者持有，稍后再试。",
                            icon=":material/hourglass_top:",
                        )
                    else:
                        st.rerun()
                else:
                    # 从检查点继续：不展示旧的失败状态与错误文本。
                    try:
                        imported = _reviews_for_resume(
                            services, run, upload, demo_replay=demo_replay
                        )
                    except (InputDataError, FileNotFoundError) as exc:
                        st.session_state.pop("pending_resume", None)
                        st.error(str(exc), icon=":material/input:")
                    else:
                        resume_status = st.status("正在从检查点继续…", expanded=True)
                        st.caption(f"运行 ID：`{run.run_id}`")
                        try:
                            resumed = _resume_analysis(
                                services,
                                run.run_id,
                                event_writer=lambda event: resume_status.write(
                                    format_event_message(event.message)
                                ),
                                imported_reviews=imported,
                            )
                        except (ConcurrentRunError, KeyError, InputDataError) as exc:
                            st.session_state.pop("pending_resume", None)
                            resume_status.update(label="无法继续运行", state="error")
                            st.error(str(exc), icon=":material/warning:")
                        else:
                            st.session_state.pop("pending_resume", None)
                            st.session_state["run_id"] = resumed.run_id
                            _record_model_success(services.repository, resumed.run_id, settings)
                            _update_live_status(resume_status, resumed)
                            st.rerun()
            else:
                render_run_status(
                    run,
                    events,
                    usage=services.repository.model_usage_summary(run_id=run.run_id),
                )
                if settings.execution_mode == "queued" and run.status in (
                    RunStatus.PENDING,
                    RunStatus.RUNNING,
                ):
                    # 队列模式下"排队中"是正常状态，不是崩溃——不该显示「继续分析」
                    _render_queue_state(services, run)
                # 超时停止、模型失败、以及进程被硬杀（租约持有者已不存在）都停在
                # 检查点上，共用 can_resume 这一个判定。
                elif resumable:
                    if run.status in (RunStatus.PENDING, RunStatus.RUNNING):
                        st.caption(
                            "上一次运行的进程已经不在了（崩溃或重启），检查点完好；"
                            "点继续即可从断点接上。"
                        )
                    resume = st.button(
                        "继续分析",
                        type="primary",
                        icon=":material/resume:",
                        disabled=not model_ready,
                        width="stretch",
                    )
                    if not model_ready:
                        st.caption("配置模型密钥后，可沿用同一运行 ID 从检查点继续。")
                    if resume:
                        st.session_state["pending_resume"] = run.run_id
                        st.rerun()
        else:
            with st.container(border=True):
                st.subheader("运行状态", anchor=False)
                st.caption("创建运行后，这里会显示覆盖率、阶段、批次、事件和错误。")
