import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app_review_insights.llm.usage import ModelUsage
from app_review_insights.models import RunRecord, RunStatus, Stage, StageEvent
from app_review_insights.observability import summarize
from app_review_insights.storage import lease
from app_review_insights.storage.migrations import RUNS_MIGRATIONS, apply_migrations
from app_review_insights.storage.sqlite import connect


class RunRepository:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        return connect(self.path)

    @contextmanager
    def _session(self):
        """Yield a connection that commits on success and always closes."""
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    @contextmanager
    def _immediate_session(self):
        """立即事务：进入即取写锁，供"检查 + 占用"这类不能有竞态的路径使用。

        `BEGIN IMMEDIATE` 必须是本会话的**第一条**语句：此前跑过 DML 的话 sqlite3
        已经隐式开了事务，再发它会抛 "cannot start a transaction within a transaction"
        （Step 0 的 S-1b 实测）。因此这里自开连接、不走 `_session`。
        """
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
            except BaseException:
                connection.rollback()
                raise
            connection.commit()
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._session() as connection:
            apply_migrations(connection, RUNS_MIGRATIONS)

    def save_run(self, run: RunRecord) -> None:
        with self._session() as connection:
            connection.execute(
                """
                INSERT INTO runs(run_id, payload_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (run.run_id, run.model_dump_json(), run.updated_at.isoformat()),
            )

    def get_run(self, run_id: str) -> RunRecord:
        with self._session() as connection:
            row = connection.execute(
                "SELECT payload_json FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        if row is None:
            raise KeyError(run_id)
        return RunRecord.model_validate_json(row["payload_json"])

    def list_runs(self) -> list[RunRecord]:
        with self._session() as connection:
            rows = connection.execute(
                "SELECT payload_json FROM runs ORDER BY updated_at DESC"
            ).fetchall()
        return [RunRecord.model_validate_json(row["payload_json"]) for row in rows]

    def save_output(
        self,
        run_id: str,
        stage: Stage,
        payload: dict[str, Any],
        batch_index: int = -1,
    ) -> None:
        payload_json = json.dumps(payload, ensure_ascii=False)
        with self._session() as connection:
            connection.execute(
                """
                INSERT INTO stage_outputs(run_id, stage, batch_index, payload_json)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(run_id, stage, batch_index) DO UPDATE SET
                    payload_json = excluded.payload_json
                """,
                (run_id, stage.value, batch_index, payload_json),
            )

    def acquire_run(
        self,
        run: RunRecord,
        *,
        timeout_seconds: float,
        now: datetime | None = None,
    ) -> RunRecord | None:
        """原子地"确认该 App 没有活跃运行 + 写入新运行"。

        检查与写入必须在同一个 `BEGIN IMMEDIATE` 事务里完成：此前的写法是
        `find_active_run()` 之后再 `save_run()`，两步之间的空档里另一个进程可以
        插进来，于是同一个 App 被分析两遍、模型额度烧两份。

        返回新写入的运行；已有活跃运行则返回 `None`。
        """
        moment = now or datetime.now(UTC)
        with self._immediate_session() as connection:
            rows = connection.execute(
                "SELECT payload_json FROM runs "
                "WHERE json_extract(payload_json, '$.status') "
                "IN ('pending', 'running', 'waiting_for_model') "
                "ORDER BY updated_at DESC"
            ).fetchall()
            for row in rows:
                existing = RunRecord.model_validate_json(row["payload_json"])
                if existing.request.app_url != run.request.app_url:
                    continue
                if lease.blocks_new_run(existing, moment, timeout_seconds):
                    return None
            connection.execute(
                """
                INSERT INTO runs(run_id, payload_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (run.run_id, run.model_dump_json(), run.updated_at.isoformat()),
            )
        return run

    def take_over(
        self,
        run_id: str,
        *,
        owner: str,
        timeout_seconds: float,
        now: datetime | None = None,
    ) -> RunRecord | None:
        """原子地把一个**无人持有**的运行接管过来；仍被活着的进程持有则返回 `None`。

        返回 `None` 是正常的竞态结果（另一个进程刚好抢先接管），调用方应当就此打住，
        绝不能继续跑——两个执行者写同一份检查点会把结果搅坏。
        """
        moment = now or datetime.now(UTC)
        with self._immediate_session() as connection:
            row = connection.execute(
                "SELECT payload_json FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is None:
                raise KeyError(run_id)
            record = RunRecord.model_validate_json(row["payload_json"])
            if not lease.can_resume(record, moment, timeout_seconds):
                return None
            taken = record.model_copy(
                update={"lease_owner": owner, "heartbeat_at": moment, "updated_at": moment}
            )
            connection.execute(
                "UPDATE runs SET payload_json = ?, updated_at = ? WHERE run_id = ?",
                (taken.model_dump_json(), moment.isoformat(), run_id),
            )
        return taken

    def claim_next_run(
        self,
        *,
        owner: str,
        timeout_seconds: float,
        now: datetime | None = None,
    ) -> RunRecord | None:
        """认领队列里最早的一条运行；没有可认领的就返回 `None`。

        选中与写入必须在这**同一个立即事务**里完成——这是整个队列的安全底线：
        先查后写会让两个执行者同时拿到同一条运行，而两个执行者写同一份检查点会把
        结果搅坏，比"这次没跑"严重得多。

        按 `updated_at` 出队（提交顺序）。代价是全表扫描后逐条判状态：单机工作台这个
        量级完全够用，真换成独立队列时这里才是第一个该改的地方。
        """
        moment = now or datetime.now(UTC)
        with self._immediate_session() as connection:
            rows = connection.execute(
                "SELECT payload_json FROM runs ORDER BY updated_at ASC"
            ).fetchall()
            for row in rows:
                record = RunRecord.model_validate_json(row["payload_json"])
                if record.status is not RunStatus.PENDING:
                    continue
                if lease.is_held(record, moment, timeout_seconds):
                    continue
                taken = record.model_copy(
                    update={"lease_owner": owner, "heartbeat_at": moment, "updated_at": moment}
                )
                connection.execute(
                    "UPDATE runs SET payload_json = ?, updated_at = ? WHERE run_id = ?",
                    (taken.model_dump_json(), moment.isoformat(), taken.run_id),
                )
                return taken
        return None

    def request_cancel(self, run_id: str, *, now: datetime | None = None) -> bool:
        """记下"请求取消"；返回是否被受理。

        **刻意不写运行记录**：运行记录的合法写者只有流水线自己。请求方去改它，会被执行者
        的下一次写入整体覆盖——开发时实测，批次边界的一次心跳就把标志冲掉了（丢更新）。
        所以请求放在独立的表里，执行者在阶段边界查它。

        只受理 `PENDING` / `RUNNING`：只有这两种状态下才有"正在进行的执行"可以被打断；
        对 `WAITING` 之类置标志只会留下一个没人消费的悬空请求。
        """
        moment = now or datetime.now(UTC)
        with self._immediate_session() as connection:
            row = connection.execute(
                "SELECT payload_json FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is None:
                raise KeyError(run_id)
            status = RunRecord.model_validate_json(row["payload_json"]).status
            if status not in (RunStatus.PENDING, RunStatus.RUNNING):
                return False
            connection.execute(
                """
                INSERT INTO run_cancellations(run_id, requested_at) VALUES (?, ?)
                ON CONFLICT(run_id) DO NOTHING
                """,
                (run_id, moment.isoformat()),
            )
        return True

    def cancel_requested(self, run_id: str) -> bool:
        """这条运行是否被请求过取消。执行者在每个阶段边界查一次。"""
        with self._session() as connection:
            row = connection.execute(
                "SELECT 1 FROM run_cancellations WHERE run_id = ?", (run_id,)
            ).fetchone()
        return row is not None

    def clear_cancel(self, run_id: str) -> None:
        """清掉取消请求——人明确要求续跑时，旧的取消意图必须让路。"""
        with self._session() as connection:
            connection.execute("DELETE FROM run_cancellations WHERE run_id = ?", (run_id,))

    def fail_run(self, run_id: str, *, error: str, now: datetime | None = None) -> RunRecord:
        """把一条运行直接判为失败——用于"认领了却没能开始"的情形。

        刻意**不让它退回 `PENDING`**：那会让一条必然失败（密钥缺失、装配报错…）的运行被
        反复重试，变成毒丸——日志刷屏、每一轮都白占一个执行者。失败就如实失败，
        错误写进 `last_error`，用户看得见，也能重新提交。
        """
        moment = now or datetime.now(UTC)
        with self._immediate_session() as connection:
            row = connection.execute(
                "SELECT payload_json FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is None:
                raise KeyError(run_id)
            record = RunRecord.model_validate_json(row["payload_json"])
            failed = record.model_copy(
                update={"status": RunStatus.FAILED, "last_error": error, "updated_at": moment}
            )
            connection.execute(
                "UPDATE runs SET payload_json = ?, updated_at = ? WHERE run_id = ?",
                (failed.model_dump_json(), moment.isoformat(), run_id),
            )
        return failed

    def requeue(
        self,
        run_id: str,
        *,
        timeout_seconds: float,
        now: datetime | None = None,
    ) -> RunRecord | None:
        """把一条停在检查点上的运行放回队列，交给任意一个执行者接手。

        队列模式下的"继续"不是在本进程里跑，而是重新入队。两件事必须一起做干净：
        **清租约**（留着旧租约的 PENDING 会被认领方判成"仍有人在写"而跳过）与
        **清取消请求**（人明确要求继续，旧的取消意图必须让路）。
        仍被活着的执行者持有时返回 `None`——那时候重新入队等于制造第二个执行者。
        """
        moment = now or datetime.now(UTC)
        with self._immediate_session() as connection:
            row = connection.execute(
                "SELECT payload_json FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is None:
                raise KeyError(run_id)
            record = RunRecord.model_validate_json(row["payload_json"])
            if not lease.can_resume(record, moment, timeout_seconds):
                return None
            requeued = record.model_copy(
                update={
                    "status": RunStatus.PENDING,
                    "lease_owner": None,
                    "heartbeat_at": None,
                    "updated_at": moment,
                }
            )
            connection.execute(
                "UPDATE runs SET payload_json = ?, updated_at = ? WHERE run_id = ?",
                (requeued.model_dump_json(), moment.isoformat(), run_id),
            )
            connection.execute("DELETE FROM run_cancellations WHERE run_id = ?", (run_id,))
        return requeued

    def queue_depth(self) -> int:
        """排队中的运行条数（`PENDING`）。背压与队列指标共用同一个口径。

        与 `claim_next_run` 一样是逐条判状态而不是 SQL 过滤：状态在 JSON 负载里，
        数据库层面过滤不了。单机工作台的量级够用，见那里的说明。
        """
        with self._session() as connection:
            rows = connection.execute("SELECT payload_json FROM runs").fetchall()
        return sum(
            1
            for row in rows
            if RunRecord.model_validate_json(row["payload_json"]).status is RunStatus.PENDING
        )

    def oldest_pending_seconds(self, *, now: datetime | None = None) -> float:
        """排队中最久的那条已经等了多久（秒）；队列空则为 0。

        使用 `updated_at`（入队与重新入队都会刷新它），避免把昨天暂停后今天重新入队的
        运行误算成在队列里干等了 24 小时。
        """
        moment = now or datetime.now(UTC)
        with self._session() as connection:
            rows = connection.execute("SELECT payload_json FROM runs").fetchall()
        waits = [
            max(0.0, (moment - record.updated_at).total_seconds())
            for row in rows
            if (record := RunRecord.model_validate_json(row["payload_json"])).status
            is RunStatus.PENDING
        ]
        return max(waits, default=0.0)

    def record_executor_heartbeat(self, owner: str, *, now: datetime | None = None) -> None:
        """执行者报个到。

        界面据此回答一个否则无解的问题：**现在到底有没有人在消费队列？**
        queued 模式下没人消费时，提交上去的运行会一直停在排队中，界面必须能说实话，
        而不是让用户对着「运行中」干等。
        """
        moment = now or datetime.now(UTC)
        with self._session() as connection:
            connection.execute(
                """
                INSERT INTO queue_executor_heartbeats(owner, heartbeat_at) VALUES (?, ?)
                ON CONFLICT(owner) DO UPDATE SET heartbeat_at = excluded.heartbeat_at
                """,
                (owner, moment.isoformat()),
            )

    def executor_seen_within(self, seconds: float, *, now: datetime | None = None) -> bool:
        """最近这么多秒内有没有执行者报到过。"""
        moment = now or datetime.now(UTC)
        cutoff = (moment - timedelta(seconds=seconds)).isoformat()
        with self._session() as connection:
            row = connection.execute(
                "SELECT 1 FROM queue_executor_heartbeats WHERE heartbeat_at >= ? LIMIT 1",
                (cutoff,),
            ).fetchone()
        return row is not None

    def save_inputs(self, run_id: str, payload: list[dict[str, Any]]) -> None:
        """把提交时的评论落盘。

        执行者可能是另一个进程、也可能几小时后才接手，"评论还在调用者的内存里"
        这种假设在队列里不成立。
        """
        with self._session() as connection:
            connection.execute(
                """
                INSERT INTO run_inputs(run_id, payload_json, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET payload_json = excluded.payload_json
                """,
                (run_id, json.dumps(payload, ensure_ascii=False), datetime.now(UTC).isoformat()),
            )

    def get_inputs(self, run_id: str) -> list[dict[str, Any]] | None:
        with self._session() as connection:
            row = connection.execute(
                "SELECT payload_json FROM run_inputs WHERE run_id = ?", (run_id,)
            ).fetchone()
        return json.loads(row["payload_json"]) if row else None

    def can_resume(
        self,
        run: RunRecord,
        *,
        timeout_seconds: float,
        now: datetime | None = None,
    ) -> bool:
        """这个运行现在能不能接管续跑（UI 的按钮条件与编排器共用同一判定）。"""
        return lease.can_resume(run, now or datetime.now(UTC), timeout_seconds)

    def get_output(self, run_id: str, stage: Stage, batch_index: int = -1) -> dict[str, Any] | None:
        with self._session() as connection:
            row = connection.execute(
                """
                SELECT payload_json FROM stage_outputs
                WHERE run_id = ? AND stage = ? AND batch_index = ?
                """,
                (run_id, stage.value, batch_index),
            ).fetchone()
        return json.loads(row["payload_json"]) if row else None

    def add_event(self, run_id: str, event: StageEvent) -> None:
        with self._session() as connection:
            connection.execute(
                "INSERT INTO events(run_id, payload_json) VALUES (?, ?)",
                (run_id, event.model_dump_json()),
            )

    def record_model_usage(self, usage: ModelUsage) -> None:
        """记一笔模型调用账目（token 与估算费用）。"""
        with self._session() as connection:
            connection.execute(
                """
                INSERT INTO model_usage(
                    run_id, stage, model, prompt_tokens, completion_tokens,
                    total_tokens, latency_ms, estimated_cost_usd, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    usage.run_id,
                    usage.stage,
                    usage.model,
                    usage.prompt_tokens,
                    usage.completion_tokens,
                    usage.total_tokens,
                    usage.latency_ms,
                    usage.estimated_cost_usd,
                    usage.created_at.isoformat(),
                ),
            )

    def model_usage_summary(
        self,
        run_id: str | None = None,
        since: datetime | None = None,
    ) -> dict[str, Any]:
        """汇总调用次数、token 与估算费用。

        `run_id` 为空时不限运行；`since` 为空时不限时间（日预算传当日 00:00 UTC）。
        """
        since_iso = since.isoformat() if since is not None else None
        with self._session() as connection:
            row = connection.execute(
                """
                SELECT COUNT(*) AS calls,
                       COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                       COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                       COALESCE(SUM(total_tokens), 0) AS total_tokens,
                       COALESCE(SUM(estimated_cost_usd), 0.0) AS estimated_cost_usd
                FROM model_usage
                WHERE (? IS NULL OR run_id = ?)
                  AND (? IS NULL OR created_at >= ?)
                """,
                (run_id, run_id, since_iso, since_iso),
            ).fetchone()
        return {
            "calls": row["calls"],
            "prompt_tokens": row["prompt_tokens"],
            "completion_tokens": row["completion_tokens"],
            "total_tokens": row["total_tokens"],
            "estimated_cost_usd": row["estimated_cost_usd"],
        }

    def record_stage_timing(
        self,
        run_id: str,
        stage: Stage,
        duration_ms: float,
        *,
        started_at: datetime,
        ended_at: datetime,
    ) -> None:
        """记一条阶段耗时。指标端点据此算 P50/P95——没有它，"慢在哪一段"只能靠猜。"""
        with self._session() as connection:
            connection.execute(
                """
                INSERT INTO stage_timings(run_id, stage, duration_ms, started_at, ended_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    stage.value,
                    float(duration_ms),
                    started_at.isoformat(),
                    ended_at.isoformat(),
                ),
            )

    def stage_timing_summary(
        self,
        since: datetime | None = None,
    ) -> dict[str, dict[str, float]]:
        """按阶段汇总耗时（count / p50 / p95 / max，毫秒）。"""
        since_iso = since.isoformat() if since is not None else None
        with self._session() as connection:
            rows = connection.execute(
                """
                SELECT stage, duration_ms FROM stage_timings
                WHERE (? IS NULL OR started_at >= ?)
                """,
                (since_iso, since_iso),
            ).fetchall()
        grouped: dict[str, list[float]] = {}
        for row in rows:
            grouped.setdefault(row["stage"], []).append(float(row["duration_ms"]))
        return {stage: summarize(values) for stage, values in grouped.items()}

    def model_latency_summary(
        self,
        since: datetime | None = None,
    ) -> dict[str, dict[str, float]]:
        """按阶段汇总模型调用耗时——与阶段耗时一起看，能分清"慢在模型"还是"慢在别处"。"""
        since_iso = since.isoformat() if since is not None else None
        with self._session() as connection:
            rows = connection.execute(
                """
                SELECT COALESCE(stage, 'unknown') AS stage, latency_ms FROM model_usage
                WHERE (? IS NULL OR created_at >= ?)
                """,
                (since_iso, since_iso),
            ).fetchall()
        grouped: dict[str, list[float]] = {}
        for row in rows:
            grouped.setdefault(row["stage"], []).append(float(row["latency_ms"]))
        return {stage: summarize(values) for stage, values in grouped.items()}

    def model_usage_by_stage(self, run_id: str | None = None) -> dict[str, dict[str, Any]]:
        """按阶段拆解开销，用于定位成本大头。"""
        with self._session() as connection:
            rows = connection.execute(
                """
                SELECT COALESCE(stage, 'unknown') AS stage,
                       COUNT(*) AS calls,
                       COALESCE(SUM(total_tokens), 0) AS total_tokens,
                       COALESCE(SUM(estimated_cost_usd), 0.0) AS estimated_cost_usd
                FROM model_usage
                WHERE (? IS NULL OR run_id = ?)
                GROUP BY COALESCE(stage, 'unknown')
                """,
                (run_id, run_id),
            ).fetchall()
        return {
            row["stage"]: {
                "calls": row["calls"],
                "total_tokens": row["total_tokens"],
                "estimated_cost_usd": row["estimated_cost_usd"],
            }
            for row in rows
        }

    #: 未终结的运行还可以续跑，任何保留策略都不得删除它们。
    RESUMABLE_STATUSES = (
        RunStatus.PENDING.value,
        RunStatus.RUNNING.value,
        RunStatus.WAITING.value,
        RunStatus.TIMED_OUT.value,
    )

    def find_active_run(
        self,
        app_url: str,
        stale_after_minutes: int = 60,
        now: datetime | None = None,
    ) -> RunRecord | None:
        """返回该 App 上仍在进行中的运行；没有则返回 `None`。返回最近更新的一条。

        判定走 `lease.blocks_new_run`：有租约时看**持有者进程是否还活着**，判不出来
        才退回"最近一次更新是否在窗口内"。原先只看 `updated_at` 的写法有个语义漏洞——
        更新得早不等于没人拥有它；而一次崩溃留下的孤儿运行也确实不能永久卡死这个 App。
        """
        moment = now or datetime.now(UTC)
        timeout_seconds = stale_after_minutes * 60
        with self._session() as connection:
            rows = connection.execute(
                "SELECT payload_json FROM runs "
                "WHERE json_extract(payload_json, '$.status') "
                "IN ('pending', 'running', 'waiting_for_model') "
                "ORDER BY updated_at DESC"
            ).fetchall()
        for row in rows:
            run = RunRecord.model_validate_json(row["payload_json"])
            if run.request.app_url != app_url:
                continue
            if lease.blocks_new_run(run, moment, timeout_seconds):
                return run
        return None

    def prune_events(self, keep_per_run: int = 50) -> int:
        """每个运行只保留最近 `keep_per_run` 条事件，返回删除条数。

        events 表每推进一个阶段就写一条，是最容易无限增长的一张表。
        """
        if keep_per_run < 0:
            raise ValueError("keep_per_run must be non-negative")
        with self._session() as connection:
            cursor = connection.execute(
                """
                DELETE FROM events WHERE id IN (
                    SELECT id FROM (
                        SELECT id,
                               ROW_NUMBER() OVER (
                                   PARTITION BY run_id ORDER BY id DESC
                               ) AS rn
                        FROM events
                    ) WHERE rn > ?
                )
                """,
                (keep_per_run,),
            )
            return cursor.rowcount

    def prune_runs(self, older_than_days: int = 90, now: datetime | None = None) -> int:
        """删除超过保留期的**终态**运行及其阶段输出、事件与用量记录。

        `pending` / `running` / `waiting_for_model` 一律保留——它们还能续跑，
        删掉等于丢掉用户还没取回的工作。
        """
        if older_than_days < 0:
            raise ValueError("older_than_days must be non-negative")
        cutoff = ((now or datetime.now(UTC)) - timedelta(days=older_than_days)).isoformat()
        with self._immediate_session() as connection:
            rows = connection.execute(
                "SELECT run_id, payload_json FROM runs WHERE updated_at < ?", (cutoff,)
            ).fetchall()
            victims = [
                row["run_id"]
                for row in rows
                if RunRecord.model_validate_json(row["payload_json"]).status.value
                not in self.RESUMABLE_STATUSES
            ]
            for run_id in victims:
                connection.execute("DELETE FROM stage_outputs WHERE run_id = ?", (run_id,))
                connection.execute("DELETE FROM events WHERE run_id = ?", (run_id,))
                connection.execute("DELETE FROM model_usage WHERE run_id = ?", (run_id,))
                # 阶段耗时同样跟着运行走，否则它就是一个只涨不跌的表
                connection.execute("DELETE FROM stage_timings WHERE run_id = ?", (run_id,))
                # 提交时落盘的评论与取消请求同理
                connection.execute("DELETE FROM run_inputs WHERE run_id = ?", (run_id,))
                connection.execute("DELETE FROM run_cancellations WHERE run_id = ?", (run_id,))
                connection.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))
            # Agent/RAG 侧没有 run_id 的用量行也按保留期清理
            connection.execute(
                "DELETE FROM model_usage WHERE run_id IS NULL AND created_at < ?",
                (cutoff,),
            )
            # 心跳不跟运行走，按时间清理：死掉的执行者会留下一个永远不会更新的 owner
            stale = ((now or datetime.now(UTC)) - timedelta(days=1)).isoformat()
            connection.execute(
                "DELETE FROM queue_executor_heartbeats WHERE heartbeat_at < ?", (stale,)
            )
        return len(victims)

    def vacuum(self) -> None:
        """回收已删除数据的磁盘空间。

        `VACUUM` 不能在事务内执行，因此这里自己开连接而不是走 `_session`。
        """
        connection = self._connect()
        try:
            connection.execute("VACUUM")
        finally:
            connection.close()

    def list_events(self, run_id: str) -> list[StageEvent]:
        with self._session() as connection:
            rows = connection.execute(
                "SELECT payload_json FROM events WHERE run_id = ? ORDER BY id",
                (run_id,),
            ).fetchall()
        return [StageEvent.model_validate_json(row["payload_json"]) for row in rows]
