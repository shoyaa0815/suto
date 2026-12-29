import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from assistant.conversations.store import ConversationStore
from assistant.conversations.summaries import SessionSummaryStore
from assistant.identity.store import IdentityStore
from assistant.tasks.store import TaskStore
from ..models import (
    ActionType,
    ApprovalEvent,
    ApprovalRequest,
    ApprovalStatus,
    Automation,
    AutomationVersion,
    ChangeEvent,
    CommandEvent,
    Job,
    JobAttempt,
    JobResult,
    JobEvent,
    JobStatus,
    JobStep,
    MissedRunPolicy,
    Schedule,
    ScheduleKind,
    ScheduledAutomationSnapshot,
    Skill,
    SkillVersion,
    StepStatus,
    ToolEvent,
    TriggerEvent,
    TriggerStatus,
)
from ..errors import ErrorCode, SAFE_MESSAGES, WorkflowError, tag_error, normalize_error_code
from .redaction import redact_text, redact_value
from .runs import RunStore
from .migrations import initialize_database
from .operations import OperationsStore
from ..runtime.options import validate_options, validate_selection_options
from mcp_integration.job_policy import revalidate_selection
from .subtasks import SubtaskStore
from .knowledge import KnowledgeStore
from .skill_proposals import SkillProposalStore
from ..library.definitions import (
    reject_detectable_secrets,
    render_prompt,
    validate_parameters,
    validate_name,
    validate_parameter_schema,
    validate_prompt_template,
    validate_skill_instructions,
    validate_workspace,
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


SCHEDULE_WITH_SNAPSHOT = """
SELECT schedules.*, snapshots.automation_name AS snapshot_name,
 snapshots.automation_version_id AS snapshot_version_id,
 snapshots.automation_version AS snapshot_version,
 snapshots.parameters AS snapshot_parameters,
 snapshots.skill_version_ids AS snapshot_skill_version_ids,
 snapshots.workspace AS snapshot_workspace,
 snapshots.allow_write AS snapshot_allow_write,
 snapshots.allow_command AS snapshot_allow_command,
 snapshots.options AS snapshot_options
FROM schedules
LEFT JOIN schedule_automation_snapshots AS snapshots ON snapshots.schedule_id = schedules.id
"""


class JobStore(
    RunStore,
    OperationsStore,
    SubtaskStore,
    KnowledgeStore,
    SkillProposalStore,
    IdentityStore,
    ConversationStore,
    SessionSummaryStore,
    TaskStore,
):
    def __init__(self, path: str | Path = "data/suto.db") -> None:
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        initialize_database(self)

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.create_function('canonical_workspace', 1, lambda path: str(Path(path).expanduser().resolve()))
        try:
            with connection:
                yield connection
        except sqlite3.IntegrityError as error:
            if str(error) in {"job queue quota reached", "job submission rate limit reached"}:
                tag_error(error, ErrorCode.QUOTA_EXCEEDED)
            raise
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    prompt TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    source TEXT NOT NULL,
                    source_ref TEXT,
                    workspace TEXT NOT NULL DEFAULT '.',
                    allow_write INTEGER NOT NULL DEFAULT 0,
                    allow_command INTEGER NOT NULL DEFAULT 0,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    result TEXT,
                    error TEXT,
                    error_code TEXT,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT
                );

                CREATE INDEX IF NOT EXISTS jobs_status_created_idx
                    ON jobs(status, created_at);

                CREATE TABLE IF NOT EXISTS job_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    elapsed_seconds REAL NOT NULL,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS job_events_job_id_idx
                    ON job_events(job_id, id);

                CREATE TABLE IF NOT EXISTS tool_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    arguments TEXT NOT NULL,
                    status TEXT NOT NULL,
                    elapsed_seconds REAL NOT NULL,
                    result_size INTEGER NOT NULL DEFAULT 0,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS tool_events_job_id_idx
                    ON tool_events(job_id, id);

                CREATE TABLE IF NOT EXISTS change_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    path TEXT NOT NULL,
                    diff TEXT NOT NULL,
                    before_sha256 TEXT,
                    after_sha256 TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS change_events_job_id_idx
                    ON change_events(job_id, id);

                CREATE TABLE IF NOT EXISTS job_steps (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    position INTEGER NOT NULL,
                    description TEXT NOT NULL,
                    status TEXT NOT NULL,
                    result TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE,
                    UNIQUE(job_id, position)
                );

                CREATE INDEX IF NOT EXISTS job_steps_job_id_idx
                    ON job_steps(job_id, position);

                CREATE TABLE IF NOT EXISTS command_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    command TEXT NOT NULL,
                    status TEXT NOT NULL,
                    exit_code INTEGER,
                    stdout TEXT NOT NULL,
                    stderr TEXT NOT NULL,
                    elapsed_seconds REAL NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS command_events_job_id_idx
                    ON command_events(job_id, id);

                CREATE TABLE IF NOT EXISTS approval_requests (
                    id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    action_digest TEXT NOT NULL,
                    action_summary TEXT NOT NULL,
                    preview TEXT NOT NULL,
                    status TEXT NOT NULL,
                    requested_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    decided_at TEXT,
                    decided_by TEXT,
                    consumed_at TEXT,
                    FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS approval_requests_job_id_idx
                    ON approval_requests(job_id, requested_at);

                CREATE TABLE IF NOT EXISTS approval_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    approval_id TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(approval_id) REFERENCES approval_requests(id)
                        ON DELETE CASCADE,
                    FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS approval_events_job_id_idx
                    ON approval_events(job_id, id);

                CREATE TABLE IF NOT EXISTS schedules (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    expression TEXT NOT NULL,
                    timezone TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    workspace TEXT NOT NULL,
                    allow_write INTEGER NOT NULL DEFAULT 0,
                    allow_command INTEGER NOT NULL DEFAULT 0,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    missed_run_policy TEXT NOT NULL DEFAULT 'run_once',
                    retry_limit INTEGER NOT NULL DEFAULT 0,
                    retry_delay_seconds INTEGER NOT NULL DEFAULT 60,
                    next_run_at TEXT,
                    last_run_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS schedules_due_idx
                    ON schedules(enabled, next_run_at);

                CREATE TABLE IF NOT EXISTS trigger_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    schedule_id TEXT NOT NULL,
                    scheduled_for TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    attempt INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL,
                    job_id TEXT,
                    detail TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(schedule_id) REFERENCES schedules(id)
                        ON DELETE CASCADE,
                    FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE SET NULL,
                    UNIQUE(schedule_id, scheduled_for, attempt)
                );

                CREATE INDEX IF NOT EXISTS trigger_history_schedule_idx
                    ON trigger_history(schedule_id, id);

                CREATE TABLE IF NOT EXISTS automations (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    current_version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS automation_versions (
                    id TEXT PRIMARY KEY,
                    automation_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    prompt_template TEXT NOT NULL,
                    parameter_schema TEXT NOT NULL DEFAULT '{}',
                    workspace TEXT NOT NULL,
                    allow_write INTEGER NOT NULL DEFAULT 0,
                    allow_command INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(automation_id) REFERENCES automations(id)
                        ON DELETE CASCADE,
                    UNIQUE(automation_id, version)
                );

                CREATE INDEX IF NOT EXISTS automation_versions_automation_idx
                    ON automation_versions(automation_id, version);

                CREATE TABLE IF NOT EXISTS skills (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    current_version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS skill_versions (
                    id TEXT PRIMARY KEY,
                    skill_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    instructions TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(skill_id) REFERENCES skills(id) ON DELETE CASCADE,
                    UNIQUE(skill_id, version)
                );

                CREATE TABLE IF NOT EXISTS automation_version_skills (
                    automation_version_id TEXT NOT NULL,
                    skill_version_id TEXT NOT NULL,
                    position INTEGER NOT NULL,
                    PRIMARY KEY(automation_version_id, skill_version_id),
                    UNIQUE(automation_version_id, position),
                    FOREIGN KEY(automation_version_id)
                        REFERENCES automation_versions(id) ON DELETE CASCADE,
                    FOREIGN KEY(skill_version_id)
                        REFERENCES skill_versions(id) ON DELETE RESTRICT
                );
                """
            )
            columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(jobs)")
            }
            if "workspace" not in columns:
                connection.execute(
                    "ALTER TABLE jobs ADD COLUMN workspace TEXT NOT NULL DEFAULT '.'"
                )
            if "allow_write" not in columns:
                connection.execute(
                    "ALTER TABLE jobs ADD COLUMN allow_write "
                    "INTEGER NOT NULL DEFAULT 0"
                )
            if "allow_command" not in columns:
                connection.execute(
                    "ALTER TABLE jobs ADD COLUMN allow_command "
                    "INTEGER NOT NULL DEFAULT 0"
                )
            if "attempt_count" not in columns:
                connection.execute(
                    "ALTER TABLE jobs ADD COLUMN attempt_count "
                    "INTEGER NOT NULL DEFAULT 0"
                )
            if "retry_count" not in columns:
                connection.execute(
                    "ALTER TABLE jobs ADD COLUMN retry_count "
                    "INTEGER NOT NULL DEFAULT 0"
                )

    @staticmethod
    def _to_job(row: sqlite3.Row | None) -> Job | None:
        if row is None:
            return None
        code = row["error_code"] if "error_code" in row.keys() else None
        return Job(
            id=row["id"],
            prompt=row["prompt"],
            mode=row["mode"],
            status=JobStatus(row["status"]),
            source=row["source"],
            source_ref=row["source_ref"],
            workspace=row["workspace"],
            allow_write=bool(row["allow_write"]),
            allow_command=bool(row["allow_command"]),
            attempt_count=int(row["attempt_count"]),
            retry_count=int(row["retry_count"]),
            result=row["result"],
            error=row["error"],
            prompt_tokens=row["prompt_tokens"],
            output_tokens=row["output_tokens"],
            created_at=row["created_at"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            parent_id=row["parent_id"],
            options=json.loads(row["options"]),
            attempt_id=row["attempt_id"],
            error_code=normalize_error_code(code).value if code else None,
        )

    @staticmethod
    def _to_attempt(row: sqlite3.Row | None) -> JobAttempt | None:
        if row is None:
            return None
        code = row["error_code"] if "error_code" in row.keys() else None
        message = row["safe_error_message"] if "safe_error_message" in row.keys() else None
        return JobAttempt(
            id=row["id"],
            job_id=row["job_id"],
            ordinal=int(row["ordinal"]),
            status=JobStatus(row["status"]),
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            error_code=normalize_error_code(code).value if code else None,
            safe_error_message=SAFE_MESSAGES[normalize_error_code(code)] if code or message else None,
        )

    @staticmethod
    def _to_automation(row: sqlite3.Row | None) -> Automation | None:
        if row is None:
            return None
        return Automation(
            id=row["id"],
            name=row["name"],
            current_version=int(row["current_version"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _to_automation_version(
        row: sqlite3.Row | None,
    ) -> AutomationVersion | None:
        if row is None:
            return None
        return AutomationVersion(
            id=row["id"],
            automation_id=row["automation_id"],
            version=int(row["version"]),
            description=row["description"],
            prompt_template=row["prompt_template"],
            parameter_schema=json.loads(row["parameter_schema"]),
            options=json.loads(row["options"]) if "options" in row.keys() else {},
            workspace=row["workspace"],
            allow_write=bool(row["allow_write"]),
            allow_command=bool(row["allow_command"]),
            created_at=row["created_at"],
        )

    @staticmethod
    def _to_skill(row: sqlite3.Row | None) -> Skill | None:
        if row is None:
            return None
        return Skill(
            id=row["id"],
            name=row["name"],
            current_version=int(row["current_version"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _to_skill_version(row: sqlite3.Row | None) -> SkillVersion | None:
        if row is None:
            return None
        return SkillVersion(
            id=row["id"],
            skill_id=row["skill_id"],
            version=int(row["version"]),
            instructions=row["instructions"],
            created_at=row["created_at"],
        )

    @staticmethod
    def _to_event(row: sqlite3.Row | None) -> JobEvent | None:
        if row is None:
            return None
        return JobEvent(
            id=row["id"],
            job_id=row["job_id"],
            event_type=row["event_type"],
            detail=row["detail"],
            elapsed_seconds=row["elapsed_seconds"],
            total_tokens=row["total_tokens"],
            created_at=row["created_at"],
            run_id=row["run_id"],
        )

    @staticmethod
    def _to_tool_event(row: sqlite3.Row | None) -> ToolEvent | None:
        if row is None:
            return None
        return ToolEvent(
            id=row["id"],
            job_id=row["job_id"],
            tool_name=row["tool_name"],
            arguments=row["arguments"],
            status=row["status"],
            elapsed_seconds=row["elapsed_seconds"],
            result_size=row["result_size"],
            error=row["error"],
            created_at=row["created_at"],
            run_id=row["run_id"],
            tool_call_id=row["tool_call_id"],
        )

    @staticmethod
    def _to_change_event(row: sqlite3.Row | None) -> ChangeEvent | None:
        if row is None:
            return None
        return ChangeEvent(
            id=row["id"],
            job_id=row["job_id"],
            path=row["path"],
            diff=row["diff"],
            before_sha256=row["before_sha256"],
            after_sha256=row["after_sha256"],
            created_at=row["created_at"],
        )

    @staticmethod
    def _to_step(row: sqlite3.Row | None) -> JobStep | None:
        if row is None:
            return None
        return JobStep(
            id=row["id"],
            job_id=row["job_id"],
            position=row["position"],
            description=row["description"],
            status=StepStatus(row["status"]),
            result=row["result"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _to_command_event(row: sqlite3.Row | None) -> CommandEvent | None:
        if row is None:
            return None
        return CommandEvent(
            id=row["id"],
            job_id=row["job_id"],
            command=row["command"],
            status=row["status"],
            exit_code=row["exit_code"],
            stdout=row["stdout"],
            stderr=row["stderr"],
            elapsed_seconds=row["elapsed_seconds"],
            created_at=row["created_at"],
        )

    @staticmethod
    def _to_approval(row: sqlite3.Row | None) -> ApprovalRequest | None:
        if row is None:
            return None
        return ApprovalRequest(
            id=row["id"],
            job_id=row["job_id"],
            action_type=ActionType(row["action_type"]),
            action_digest=row["action_digest"],
            action_summary=row["action_summary"],
            preview=row["preview"],
            status=ApprovalStatus(row["status"]),
            requested_at=row["requested_at"],
            expires_at=row["expires_at"],
            decided_at=row["decided_at"],
            decided_by=row["decided_by"],
            consumed_at=row["consumed_at"],
        )

    @staticmethod
    def _to_approval_event(row: sqlite3.Row | None) -> ApprovalEvent | None:
        if row is None:
            return None
        return ApprovalEvent(
            id=row["id"],
            approval_id=row["approval_id"],
            job_id=row["job_id"],
            event_type=row["event_type"],
            actor=row["actor"],
            detail=row["detail"],
            created_at=row["created_at"],
        )

    @staticmethod
    def _to_schedule(row: sqlite3.Row | None) -> Schedule | None:
        if row is None:
            return None
        snapshot = None
        if row["prompt"] == "" and row["snapshot_version_id"] is None:
            raise ValueError("scheduled automation snapshot is missing")
        if "snapshot_version_id" in row.keys() and row["snapshot_version_id"] is not None:
            snapshot = ScheduledAutomationSnapshot(
                automation_name=row["snapshot_name"],
                automation_version_id=row["snapshot_version_id"],
                automation_version=row["snapshot_version"],
                parameters=json.loads(row["snapshot_parameters"]),
                skill_version_ids=tuple(json.loads(row["snapshot_skill_version_ids"])),
                workspace=row["snapshot_workspace"],
                allow_write=bool(row["snapshot_allow_write"]),
                allow_command=bool(row["snapshot_allow_command"]),
                options=json.loads(row["snapshot_options"]),
            )
        return Schedule(
            id=row["id"],
            kind=ScheduleKind(row["kind"]),
            expression=row["expression"],
            timezone=row["timezone"],
            prompt=row["prompt"],
            workspace=row["workspace"],
            allow_write=bool(row["allow_write"]),
            allow_command=bool(row["allow_command"]),
            enabled=bool(row["enabled"]),
            missed_run_policy=MissedRunPolicy(row["missed_run_policy"]),
            retry_limit=int(row["retry_limit"]),
            retry_delay_seconds=int(row["retry_delay_seconds"]),
            next_run_at=row["next_run_at"],
            last_run_at=row["last_run_at"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            automation=snapshot,
            options=json.loads(row["options"]) if "options" in row.keys() else {},
        )

    @staticmethod
    def _to_trigger(row: sqlite3.Row | None) -> TriggerEvent | None:
        if row is None:
            return None
        return TriggerEvent(
            id=int(row["id"]),
            schedule_id=row["schedule_id"],
            scheduled_for=row["scheduled_for"],
            idempotency_key=row["idempotency_key"],
            attempt=int(row["attempt"]),
            status=TriggerStatus(row["status"]),
            job_id=row["job_id"],
            detail=row["detail"],
            created_at=row["created_at"],
        )

    def create_job(
        self,
        prompt: str,
        mode: str = "agent",
        source: str = "tui",
        source_ref: str | None = None,
        workspace: str = ".",
        allow_write: bool = False,
        allow_command: bool = False,
        options: dict | None = None,
    ) -> Job:
        if mode != "agent":
            raise WorkflowError(ErrorCode.INVALID_INPUT, "only agent mode is supported")
        if not isinstance(prompt, str) or not prompt.strip():
            raise WorkflowError(ErrorCode.INVALID_INPUT, "job requires a task")
        try:
            options = validate_options(options)
        except ValueError as error:
            raise tag_error(error, ErrorCode.INVALID_INPUT)
        options.setdefault("sandbox", "process")
        revalidate_selection(options, workspace)
        job_id = f"job_{uuid4().hex[:8]}"
        created_at = _now()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO jobs (
                    id, prompt, mode, status, source, source_ref,
                    workspace, allow_write, allow_command, created_at, options
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    redact_text(prompt),
                    mode,
                    JobStatus.QUEUED,
                    source,
                    source_ref,
                    workspace,
                    int(allow_write),
                    int(allow_command),
                    created_at,
                    json.dumps(options, sort_keys=True),
                ),
            )
        job = self.get_job(job_id)
        if job is None:
            raise RuntimeError(f"failed to create job: {job_id}")
        return job

    def get_job(self, job_id: str) -> Job | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
        return self._to_job(row)

    def get_job_result(self, job_id: str) -> JobResult | None:
        """Read one consistent result snapshot from existing durable job state."""
        with self._connect() as connection:
            row = connection.execute(
                """SELECT jobs.*, parameters.automation_version_id,
                   (SELECT id FROM trigger_history WHERE job_id=jobs.id
                    ORDER BY id DESC LIMIT 1) AS trigger_id
                   FROM jobs LEFT JOIN automation_run_parameters AS parameters
                     ON parameters.job_id=jobs.id WHERE jobs.id=?""",
                (job_id,),
            ).fetchone()
        if row is None:
            return None
        code = normalize_error_code(row["error_code"]) if row["error_code"] else None
        summary = " ".join(redact_text(row["result"]).split()) if row["result"] else None
        if summary and len(summary) > 200:
            summary = summary[:197] + "..."
        return JobResult(
            job_id=row["id"], attempt_id=row["attempt_id"], status=JobStatus(row["status"]),
            result_summary=summary, error_code=code.value if code else None,
            safe_error_message=SAFE_MESSAGES[code or ErrorCode.INTERNAL_ERROR]
            if code or row["error"] else None,
            created_at=row["created_at"], started_at=row["started_at"], finished_at=row["finished_at"],
            automation_version_id=row["automation_version_id"],
            schedule_id=row["source_ref"] if row["source"] == "schedule" else None,
            trigger_id=row["trigger_id"], retry_count=row["retry_count"],
        )

    def list_job_attempts(self, job_id: str) -> list[JobAttempt]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM job_attempts WHERE job_id = ? ORDER BY ordinal",
                (job_id,),
            ).fetchall()
        return [attempt for row in rows if (attempt := self._to_attempt(row)) is not None]

    def list_jobs(self, limit: int = 20, *, exclude_source: str | None = None) -> list[Job]:
        safe_limit = min(max(int(limit), 1), 100)
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM jobs WHERE (? IS NULL OR source IS NOT ?) ORDER BY created_at DESC LIMIT ?",
                (exclude_source, exclude_source, safe_limit),
            ).fetchall()
        return [job for row in rows if (job := self._to_job(row)) is not None]

    def get_job_trigger_id(self, job_id: str) -> int | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id FROM trigger_history WHERE job_id = ? ORDER BY id DESC LIMIT 1",
                (job_id,),
            ).fetchone()
        return row["id"] if row is not None else None

    def schedule_retry_count(self, job_id: str) -> int:
        with self._connect() as connection:
            count = connection.execute(
                "SELECT COUNT(*) FROM trigger_history WHERE job_id = ?",
                (job_id,),
            ).fetchone()[0]
        return max(0, count - 1)

    def claim_next_job(self) -> Job | None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT id FROM jobs AS candidate
                WHERE status = ? AND
                (SELECT COUNT(*) FROM jobs AS active WHERE active.status='running') <
                  (SELECT value FROM runtime_settings WHERE key='concurrency') AND
                (SELECT COUNT(*) FROM jobs AS active WHERE active.status='running' AND canonical_workspace(active.workspace)=canonical_workspace(candidate.workspace)) <
                  (SELECT value FROM runtime_settings WHERE key='workspace_concurrency') AND
                COALESCE((SELECT tokens FROM daily_usage WHERE day=date('now')),0) <
                  (SELECT value FROM runtime_settings WHERE key='daily_token_quota')
                ORDER BY created_at ASC
                LIMIT 1
                """,
                (JobStatus.QUEUED,),
            ).fetchone()
            if row is None:
                connection.commit()
                return None
            started_at = _now()
            attempt_id = f"attempt_{uuid4().hex}"
            connection.execute(
                """
                UPDATE jobs
                SET status = ?, started_at = ?, finished_at = NULL, error = NULL, error_code = NULL,
                    attempt_count = attempt_count + 1, attempt_id = ?
                WHERE id = ? AND status = ?
                """,
                (
                    JobStatus.RUNNING,
                    started_at,
                    attempt_id,
                    row["id"],
                    JobStatus.QUEUED,
                ),
            )
            claimed = connection.execute(
                "SELECT * FROM jobs WHERE id = ?",
                (row["id"],),
            ).fetchone()
            connection.execute(
                """INSERT INTO job_attempts
                   (id, job_id, ordinal, status, started_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (attempt_id, row["id"], claimed["attempt_count"],
                 JobStatus.RUNNING, started_at),
            )
            connection.commit()
        return self._to_job(claimed)

    def add_event(self, job_id: str, update: dict) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO job_events (
                    job_id, event_type, detail, elapsed_seconds,
                    total_tokens, created_at, run_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    str(update.get("activity", "progress")),
                    redact_text(update.get("detail", "")),
                    float(update.get("elapsed_seconds", 0)),
                    int(update.get("total_tokens", 0)),
                    _now(),
                    update.get("run_id"),
                ),
            )

    def add_run_event(self, event) -> None:
        """Persist the runtime's safe metadata without copying prompts or observations."""
        safe_keys = {"iteration", "prompt_tokens", "output_tokens", "tool_calls", "status", "tool_name", "error_type", "child_run_id", "child_role", "duration_ms"}
        data = {key: value for key, value in event.data.items() if key in safe_keys}
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO run_events(event_id,run_id,job_id,session_id,parent_run_id,"
                "tool_call_id,event_type,data,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    event.event_id, event.run_id, event.job_id, event.session_id,
                    event.parent_run_id, event.tool_call_id, event.type,
                    json.dumps(redact_value(data), ensure_ascii=False, sort_keys=True),
                    event.timestamp.isoformat(),
                ),
            )

    def list_run_events(self, run_id: str) -> list[dict]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM run_events WHERE run_id=? ORDER BY rowid", (run_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    def list_run_tree_events(self, run_id: str) -> list[dict]:
        """Read the persisted parent trace and its bounded child trace in order."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM run_events WHERE run_id=? OR parent_run_id=? ORDER BY rowid",
                (run_id, run_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_tool_activity_events(self, owner_id: str, *, job: bool = False) -> list[dict]:
        scope = "job_id=?" if job else "run_id=?"
        with self._connect() as connection:
            rows = connection.execute(
                f"""SELECT run_id, tool_call_id, event_type, data FROM run_events
                WHERE {scope}
                AND event_type IN (
                    'tool.started', 'tool.completed', 'tool.failed',
                    'agent.completed', 'agent.failed', 'agent.cancelled', 'agent.waiting_for_approval'
                )
                ORDER BY rowid DESC LIMIT 240""",
                (owner_id,),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def latest_run_id(self, job_id: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT run_id FROM run_events WHERE job_id=? ORDER BY rowid DESC LIMIT 1",
                (job_id,),
            ).fetchone()
        return row["run_id"] if row is not None else None

    def list_events(self, job_id: str, limit: int = 50) -> list[JobEvent]:
        safe_limit = min(max(int(limit), 1), 200)
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM job_events
                WHERE job_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (job_id, safe_limit),
            ).fetchall()
        return [
            event for row in rows if (event := self._to_event(row)) is not None
        ]

    def latest_event(self, job_id: str) -> JobEvent | None:
        events = self.list_events(job_id, limit=1)
        return events[0] if events else None

    def add_tool_event(self, job_id: str, event: dict) -> None:
        arguments = json.dumps(
            redact_value(event.get("arguments") or {}),
            ensure_ascii=False,
            sort_keys=True,
        )
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO tool_events (
                    job_id, tool_name, arguments, status, elapsed_seconds,
                    result_size, error, created_at, run_id, tool_call_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    str(event.get("tool_name", "unknown")),
                    arguments,
                    str(event.get("status", "unknown")),
                    float(event.get("elapsed_seconds", 0)),
                    int(event.get("result_size", 0)),
                    redact_text(event["error"]) if event.get("error") else None,
                    _now(),
                    event.get("run_id"),
                    event.get("tool_call_id"),
                ),
            )

    def list_tool_events(self, job_id: str, limit: int = 50) -> list[ToolEvent]:
        safe_limit = min(max(int(limit), 1), 200)
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM tool_events
                WHERE job_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (job_id, safe_limit),
            ).fetchall()
        return [
            event
            for row in rows
            if (event := self._to_tool_event(row)) is not None
        ]

    def latest_tool_event(self, job_id: str) -> ToolEvent | None:
        events = self.list_tool_events(job_id, limit=1)
        return events[0] if events else None

    def tool_event_count(self, job_id: str) -> int:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS count FROM tool_events WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        return int(row["count"])

    def add_change_event(self, job_id: str, event: dict) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO change_events (
                    job_id, path, diff, before_sha256, after_sha256, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    str(event["path"]),
                    redact_text(event["diff"]),
                    event.get("before_sha256"),
                    str(event["after_sha256"]),
                    _now(),
                ),
            )

    def list_change_events(
        self,
        job_id: str,
        limit: int = 50,
    ) -> list[ChangeEvent]:
        safe_limit = min(max(int(limit), 1), 200)
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM change_events
                WHERE job_id = ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (job_id, safe_limit),
            ).fetchall()
        return [
            event
            for row in rows
            if (event := self._to_change_event(row)) is not None
        ]

    def changed_file_count(self, job_id: str) -> int:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COUNT(DISTINCT path) AS count "
                "FROM change_events WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        return int(row["count"])

    def change_event_count(self, job_id: str) -> int:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS count FROM change_events WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        return int(row["count"])

    def latest_changes_by_path(self, job_id: str) -> list[ChangeEvent]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT current.* FROM change_events AS current
                INNER JOIN (
                    SELECT path, MAX(id) AS latest_id
                    FROM change_events WHERE job_id = ? GROUP BY path
                ) AS latest ON current.id = latest.latest_id
                ORDER BY current.path ASC
                """,
                (job_id,),
            ).fetchall()
        return [
            event
            for row in rows
            if (event := self._to_change_event(row)) is not None
        ]

    def has_changed_path(self, job_id: str, path: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM change_events WHERE job_id = ? AND path = ? LIMIT 1",
                (job_id, path),
            ).fetchone()
        return row is not None

    def create_plan(self, job_id: str, descriptions: list[str]) -> list[JobStep]:
        """Create the first plan for a job without replacing an existing one."""
        return self._write_plan(job_id, descriptions, replace=False)

    def revise_plan(self, job_id: str, descriptions: list[str]) -> list[JobStep]:
        """Atomically replace the current plan while the job is running."""
        return self._write_plan(job_id, descriptions, replace=True)

    def _write_plan(
        self,
        job_id: str,
        descriptions: list[str],
        replace: bool,
    ) -> list[JobStep]:
        normalized = [redact_text(" ".join(str(item).split())) for item in descriptions]
        if not normalized or any(not item for item in normalized):
            raise ValueError("a plan requires at least one non-empty step")
        if len(normalized) > 20:
            raise ValueError("a plan cannot contain more than 20 steps")

        timestamp = _now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute(
                "SELECT status FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            if job is None:
                raise ValueError(f"job not found: {job_id}")
            if JobStatus(job["status"]) != JobStatus.RUNNING:
                raise ValueError("plans can be changed only while a job is running")

            existing = connection.execute(
                "SELECT 1 FROM job_steps WHERE job_id = ? LIMIT 1",
                (job_id,),
            ).fetchone()
            if existing is not None and not replace:
                raise ValueError("a plan already exists; use revise_plan")
            if replace:
                connection.execute("DELETE FROM job_steps WHERE job_id = ?", (job_id,))

            connection.executemany(
                """
                INSERT INTO job_steps (
                    job_id, position, description, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        job_id,
                        position,
                        description,
                        StepStatus.PENDING,
                        timestamp,
                        timestamp,
                    )
                    for position, description in enumerate(normalized, start=1)
                ],
            )
        return self.list_steps(job_id)

    def list_steps(self, job_id: str) -> list[JobStep]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM job_steps WHERE job_id = ? ORDER BY position ASC",
                (job_id,),
            ).fetchall()
        return [step for row in rows if (step := self._to_step(row)) is not None]

    def update_step(
        self,
        job_id: str,
        position: int,
        status: str | StepStatus,
        result: str | None = None,
    ) -> JobStep:
        try:
            step_status = StepStatus(status)
        except ValueError as error:
            choices = ", ".join(item.value for item in StepStatus)
            raise ValueError(f"invalid step status; choose one of: {choices}") from error
        if position < 1:
            raise ValueError("step position must be at least 1")

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute(
                "SELECT status FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            if job is None:
                raise ValueError(f"job not found: {job_id}")
            if JobStatus(job["status"]) != JobStatus.RUNNING:
                raise ValueError("steps can be updated only while a job is running")
            if step_status == StepStatus.IN_PROGRESS:
                connection.execute(
                    """
                    UPDATE job_steps SET status = ?, updated_at = ?
                    WHERE job_id = ? AND status = ? AND position != ?
                    """,
                    (
                        StepStatus.PENDING,
                        _now(),
                        job_id,
                        StepStatus.IN_PROGRESS,
                        position,
                    ),
                )
            cursor = connection.execute(
                "SELECT status FROM job_steps WHERE job_id = ? AND position = ?",
                (job_id, position),
            ).fetchone()
            if cursor is None:
                raise ValueError(f"step not found: {position}")
            if (
                StepStatus(cursor["status"]) == StepStatus.COMPLETED
                and step_status != StepStatus.COMPLETED
            ):
                raise ValueError(
                    "a completed step cannot be reopened; revise the plan instead"
                )
            cursor = connection.execute(
                """
                UPDATE job_steps SET status = ?, result = ?, updated_at = ?
                WHERE job_id = ? AND position = ?
                """,
                (
                    step_status,
                    redact_text(result) if result is not None else None,
                    _now(),
                    job_id,
                    position,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"step not found: {position}")
            row = connection.execute(
                "SELECT * FROM job_steps WHERE job_id = ? AND position = ?",
                (job_id, position),
            ).fetchone()
        step = self._to_step(row)
        if step is None:
            raise RuntimeError(f"failed to update step: {position}")
        return step

    def current_step(self, job_id: str) -> JobStep | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM job_steps
                WHERE job_id = ? AND status IN (?, ?)
                ORDER BY CASE status WHEN ? THEN 0 ELSE 1 END, position ASC
                LIMIT 1
                """,
                (
                    job_id,
                    StepStatus.IN_PROGRESS,
                    StepStatus.PENDING,
                    StepStatus.IN_PROGRESS,
                ),
            ).fetchone()
        return self._to_step(row)

    def add_command_event(self, job_id: str, event: dict) -> None:
        command = json.dumps(
            redact_value(event.get("command") or []),
            ensure_ascii=False,
        )
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO command_events (
                    job_id, command, status, exit_code, stdout, stderr,
                    elapsed_seconds, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    command,
                    str(event.get("status", "unknown")),
                    event.get("exit_code"),
                    redact_text(event.get("stdout", "")),
                    redact_text(event.get("stderr", "")),
                    float(event.get("elapsed_seconds", 0)),
                    _now(),
                ),
            )

    def list_command_events(
        self,
        job_id: str,
        limit: int = 20,
    ) -> list[CommandEvent]:
        safe_limit = min(max(int(limit), 1), 100)
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM command_events
                WHERE job_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (job_id, safe_limit),
            ).fetchall()
        return [
            event
            for row in rows
            if (event := self._to_command_event(row)) is not None
        ]

    def latest_command_event(self, job_id: str) -> CommandEvent | None:
        events = self.list_command_events(job_id, limit=1)
        return events[0] if events else None

    def command_event_count(self, job_id: str) -> int:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS count FROM command_events WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        return int(row["count"])

    @staticmethod
    def action_digest(action_type: str | ActionType, action: dict) -> str:
        kind = ActionType(action_type)
        canonical = json.dumps(
            {"action_type": kind.value, "action": action},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _add_approval_event(
        connection: sqlite3.Connection,
        approval_id: str,
        job_id: str,
        event_type: str,
        actor: str,
        detail: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO approval_events (
                approval_id, job_id, event_type, actor, detail, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                approval_id,
                job_id,
                event_type,
                redact_text(actor),
                redact_text(detail),
                _now(),
            ),
        )

    def request_or_consume_approval(
        self,
        job_id: str,
        action_type: str | ActionType,
        action: dict,
        summary: str,
        preview: str,
        ttl_seconds: int = 600,
    ) -> tuple[bool, ApprovalRequest]:
        """Consume an exact approval or persist a request and pause the job."""
        kind = ActionType(action_type)
        if kind == ActionType.READ:
            raise ValueError("read actions do not require approval")
        digest = self.action_digest(kind, action)
        timestamp = datetime.now(UTC)
        now = timestamp.isoformat()
        expires_at = (timestamp + timedelta(seconds=max(int(ttl_seconds), 1))).isoformat()

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute(
                "SELECT status FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if job is None:
                raise ValueError(f"job not found: {job_id}")
            if JobStatus(job["status"]) != JobStatus.RUNNING:
                raise ValueError("approval can be requested only while a job is running")

            active_rows = connection.execute(
                """
                SELECT * FROM approval_requests
                WHERE job_id = ? AND status IN (?, ?)
                ORDER BY requested_at DESC
                """,
                (job_id, ApprovalStatus.PENDING, ApprovalStatus.APPROVED),
            ).fetchall()
            matching = None
            for row in active_rows:
                if datetime.fromisoformat(row["expires_at"]) <= timestamp:
                    connection.execute(
                        "UPDATE approval_requests SET status = ? WHERE id = ?",
                        (ApprovalStatus.EXPIRED, row["id"]),
                    )
                    self._add_approval_event(
                        connection,
                        row["id"],
                        job_id,
                        "expired",
                        "system",
                        "approval expired before action execution",
                    )
                    continue
                if row["action_digest"] == digest and matching is None:
                    matching = row
                    continue
                connection.execute(
                    "UPDATE approval_requests SET status = ? WHERE id = ?",
                    (ApprovalStatus.INVALIDATED, row["id"]),
                )
                self._add_approval_event(
                    connection,
                    row["id"],
                    job_id,
                    "invalidated",
                    "system",
                    "a different action was proposed",
                )

            if (
                matching is not None
                and ApprovalStatus(matching["status"]) == ApprovalStatus.APPROVED
            ):
                connection.execute(
                    """
                    UPDATE approval_requests
                    SET status = ?, consumed_at = ?
                    WHERE id = ? AND status = ?
                    """,
                    (
                        ApprovalStatus.CONSUMED,
                        now,
                        matching["id"],
                        ApprovalStatus.APPROVED,
                    ),
                )
                self._add_approval_event(
                    connection,
                    matching["id"],
                    job_id,
                    "consumed",
                    "system",
                    "exact approved action authorized for one execution",
                )
                row = connection.execute(
                    "SELECT * FROM approval_requests WHERE id = ?",
                    (matching["id"],),
                ).fetchone()
                approval = self._to_approval(row)
                if approval is None:
                    raise RuntimeError("failed to consume approval")
                return True, approval

            if matching is None:
                approval_id = f"approval_{uuid4().hex[:10]}"
                connection.execute(
                    """
                    INSERT INTO approval_requests (
                        id, job_id, action_type, action_digest, action_summary,
                        preview, status, requested_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        approval_id,
                        job_id,
                        kind,
                        digest,
                        redact_text(summary),
                        redact_text(preview),
                        ApprovalStatus.PENDING,
                        now,
                        expires_at,
                    ),
                )
                self._add_approval_event(
                    connection,
                    approval_id,
                    job_id,
                    "requested",
                    "agent",
                    f"requested approval for {kind.value} action {digest}",
                )
            else:
                approval_id = matching["id"]

            connection.execute(
                """
                UPDATE jobs
                SET status = ?, error = NULL, finished_at = NULL
                WHERE id = ? AND status = ?
                """,
                (JobStatus.WAITING_APPROVAL, job_id, JobStatus.RUNNING),
            )
            row = connection.execute(
                "SELECT * FROM approval_requests WHERE id = ?",
                (approval_id,),
            ).fetchone()
        approval = self._to_approval(row)
        if approval is None:
            raise RuntimeError("failed to create approval request")
        return False, approval

    def list_approvals(self, job_id: str, limit: int = 50) -> list[ApprovalRequest]:
        safe_limit = min(max(int(limit), 1), 200)
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM approval_requests WHERE job_id = ?
                ORDER BY requested_at DESC LIMIT ?
                """,
                (job_id, safe_limit),
            ).fetchall()
        return [item for row in rows if (item := self._to_approval(row)) is not None]

    def latest_approval(self, job_id: str) -> ApprovalRequest | None:
        approvals = self.list_approvals(job_id, limit=1)
        return approvals[0] if approvals else None

    def get_approval(self, approval_id: str) -> ApprovalRequest | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM approval_requests WHERE id = ?", (approval_id,)
            ).fetchone()
        return self._to_approval(row)

    def list_pending_approvals(self, limit: int = 50) -> list[ApprovalRequest]:
        safe_limit = min(max(int(limit), 1), 200)
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT * FROM approval_requests WHERE status = ?
                   ORDER BY requested_at DESC LIMIT ?""",
                (ApprovalStatus.PENDING, safe_limit),
            ).fetchall()
        return [item for row in rows if (item := self._to_approval(row)) is not None]

    def list_approval_events(self, job_id: str) -> list[ApprovalEvent]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM approval_events WHERE job_id = ? ORDER BY id ASC",
                (job_id,),
            ).fetchall()
        return [
            item for row in rows if (item := self._to_approval_event(row)) is not None
        ]

    def decide_approval(
        self,
        job_id: str,
        approve: bool,
        actor: str = "cli",
        approval_id: str | None = None,
    ) -> tuple[bool, str]:
        timestamp = datetime.now(UTC)
        now = timestamp.isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute(
                "SELECT status FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if job is None:
                return False, f"job not found: {job_id}"
            if JobStatus(job["status"]) != JobStatus.WAITING_APPROVAL:
                return False, "job is not waiting for approval"
            row = connection.execute(
                """
                SELECT * FROM approval_requests
                WHERE job_id = ? AND status = ?
                ORDER BY requested_at DESC LIMIT 1
                """,
                (job_id, ApprovalStatus.PENDING),
            ).fetchone()
            if row is None:
                return False, "no pending approval request"
            if approval_id is not None and row["id"] != approval_id:
                return False, "approval is no longer pending for this job"
            if datetime.fromisoformat(row["expires_at"]) <= timestamp:
                connection.execute(
                    "UPDATE approval_requests SET status = ? WHERE id = ?",
                    (ApprovalStatus.EXPIRED, row["id"]),
                )
                self._add_approval_event(
                    connection,
                    row["id"],
                    job_id,
                    "expired",
                    actor,
                    "approval decision arrived after expiry",
                )
                connection.execute(
                    """
                    UPDATE jobs SET status = ?, error = 'Approval expired; a new approval is required.',
                        error_code = ?, started_at = NULL, finished_at = NULL
                    WHERE id = ? AND status = ?
                    """,
                    (JobStatus.QUEUED, ErrorCode.APPROVAL_EXPIRED.value, job_id, JobStatus.WAITING_APPROVAL),
                )
                return False, "approval expired; job queued to request a new approval"

            decision = ApprovalStatus.APPROVED if approve else ApprovalStatus.REJECTED
            connection.execute(
                """
                UPDATE approval_requests
                SET status = ?, decided_at = ?, decided_by = ?
                WHERE id = ? AND status = ?
                """,
                (decision, now, redact_text(actor), row["id"], ApprovalStatus.PENDING),
            )
            self._add_approval_event(
                connection,
                row["id"],
                job_id,
                decision.value,
                actor,
                f"{decision.value} {row['action_type']} action {row['action_digest']}",
            )
            if approve:
                connection.execute(
                    """
                    UPDATE jobs
                    SET status = ?, error = NULL, error_code = NULL, started_at = NULL, finished_at = NULL
                    WHERE id = ? AND status = ?
                    """,
                    (JobStatus.QUEUED, job_id, JobStatus.WAITING_APPROVAL),
                )
                return True, f"approved {row['id']}; job queued"
            connection.execute(
                """
                UPDATE jobs SET status = ?, error = ?, error_code = ?, finished_at = ?
                WHERE id = ? AND status = ?
                """,
                (
                    JobStatus.BLOCKED,
                    redact_text(f"approval rejected by {actor}: {row['action_summary']}"),
                    ErrorCode.APPROVAL_DENIED.value,
                    now,
                    job_id,
                    JobStatus.WAITING_APPROVAL,
                ),
            )
            return True, f"rejected {row['id']}; job blocked"

    def has_successful_verification_after_last_change(self, job_id: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT created_at FROM change_events "
                "WHERE job_id = ? ORDER BY id DESC LIMIT 1",
                (job_id,),
            ).fetchone()
        if row is None:
            return True
        last_change_at = row["created_at"]
        for event in self.list_command_events(job_id, limit=100):
            if (
                event.created_at < last_change_at
                or event.status != "completed"
                or event.exit_code != 0
            ):
                continue
            try:
                command = json.loads(event.command)
            except (TypeError, json.JSONDecodeError):
                continue
            if not command:
                continue
            if command[0] in {"pytest", "ruff"}:
                return True
            if (
                command[0] in {"python", "python3"}
                and len(command) >= 3
                and command[1] == "-m"
                and command[2] in {"pytest", "compileall"}
            ):
                return True
        return False

    def complete_job(
        self,
        job_id: str,
        result: str,
        prompt_tokens: int,
        output_tokens: int,
    ) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE jobs
                SET status = ?, result = ?, error = NULL, error_code = NULL,
                    prompt_tokens = ?, output_tokens = ?, finished_at = ?
                WHERE id = ? AND status = ?
                """,
                (
                    JobStatus.COMPLETED,
                    redact_text(result),
                    prompt_tokens,
                    output_tokens,
                    _now(),
                    job_id,
                    JobStatus.RUNNING,
                ),
            )
        return cursor.rowcount == 1

    def fail_job(
        self,
        job_id: str,
        error: str,
        prompt_tokens: int = 0,
        output_tokens: int = 0,
        *,
        retry_exhausted: bool = False,
        error_code: ErrorCode | str = ErrorCode.INTERNAL_ERROR,
    ) -> bool:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            retry_exhausted = retry_exhausted or bool(connection.execute(
                """SELECT 1 FROM trigger_history AS history
                   JOIN schedules ON schedules.id=history.schedule_id
                   JOIN jobs ON jobs.id=history.job_id
                   WHERE jobs.id=? AND jobs.source='schedule' AND history.status='created'
                     AND history.attempt > schedules.retry_limit
                     AND (schedules.retry_limit > 0 OR jobs.retry_count > 0)
                   LIMIT 1""", (job_id,),
            ).fetchone())
            cursor = connection.execute(
                """
                UPDATE jobs
                SET status = ?, error = ?, error_code = ?, prompt_tokens = ?,
                    output_tokens = ?, finished_at = ?
                WHERE id = ? AND status = ?
                """,
                (
                    JobStatus.FAILED,
                    redact_text(error),
                    normalize_error_code(ErrorCode.RETRY_EXHAUSTED if retry_exhausted else error_code).value,
                    prompt_tokens,
                    output_tokens,
                    _now(),
                    job_id,
                    JobStatus.RUNNING,
                ),
            )
            if cursor.rowcount == 1 and retry_exhausted:
                connection.execute(
                    """UPDATE notifications SET kind = 'retry_exhausted'
                       WHERE id = (SELECT MAX(id) FROM notifications WHERE job_id = ?)
                         AND status = 'failed'""",
                    (job_id,),
                )
        return cursor.rowcount == 1

    def block_job(
        self,
        job_id: str,
        reason: str,
        prompt_tokens: int = 0,
        output_tokens: int = 0,
        *,
        error_code: ErrorCode | str = ErrorCode.INTERNAL_ERROR,
    ) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE jobs
                SET status = ?, error = ?, error_code = ?, prompt_tokens = ?,
                    output_tokens = ?, finished_at = ?
                WHERE id = ? AND status = ?
                """,
                (
                    JobStatus.BLOCKED,
                    redact_text(reason),
                    normalize_error_code(error_code).value,
                    prompt_tokens,
                    output_tokens,
                    _now(),
                    job_id,
                    JobStatus.RUNNING,
                ),
            )
        return cursor.rowcount == 1

    def update_job_usage(
        self,
        job_id: str,
        prompt_tokens: int,
        output_tokens: int,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE jobs SET prompt_tokens = ?, output_tokens = ?
                WHERE id = ? AND status IN (?, ?, ?, ?)
                """,
                (
                    prompt_tokens,
                    output_tokens,
                    job_id,
                    JobStatus.RUNNING,
                    JobStatus.WAITING_APPROVAL,
                    JobStatus.QUEUED,
                    JobStatus.WAITING_CHILDREN,
                ),
            )

    def record_retry(
        self,
        job_id: str,
        reason: str,
        delay_seconds: float,
        prompt_tokens: int,
        output_tokens: int,
    ) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE jobs
                SET retry_count = retry_count + 1,
                    prompt_tokens = ?, output_tokens = ?
                WHERE id = ? AND status = ?
                """,
                (prompt_tokens, output_tokens, job_id, JobStatus.RUNNING),
            )
        if cursor.rowcount == 1:
            self.add_event(
                job_id,
                {
                    "activity": "retry",
                    "detail": (
                        f"retrying after transient error in {delay_seconds:g}s: "
                        f"{redact_text(reason)}"
                    ),
                    "elapsed_seconds": 0,
                    "total_tokens": prompt_tokens + output_tokens,
                },
            )
            return True
        return False

    def interrupt_job(self, job_id: str, reason: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE jobs SET status = ?, error = ?, error_code = ?, finished_at = ?
                WHERE id = ? AND status = ?
                """,
                (
                    JobStatus.INTERRUPTED,
                    redact_text(reason),
                    ErrorCode.INTERRUPTED.value,
                    _now(),
                    job_id,
                    JobStatus.RUNNING,
                ),
            )
            if cursor.rowcount == 1:
                connection.execute(
                    """
                    UPDATE job_steps SET status = ?, updated_at = ?
                    WHERE job_id = ? AND status = ?
                    """,
                    (
                        StepStatus.PENDING,
                        _now(),
                        job_id,
                        StepStatus.IN_PROGRESS,
                    ),
                )
        return cursor.rowcount == 1

    def resume_job(self, job_id: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE jobs
                SET status = ?, error = NULL, error_code = NULL, started_at = NULL, finished_at = NULL
                WHERE id = ? AND status IN (?, ?)
                """,
                (JobStatus.QUEUED, job_id, JobStatus.INTERRUPTED, JobStatus.BLOCKED),
            )
        return cursor.rowcount == 1

    def cancel_job(self, job_id: str) -> bool:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            def cancel_one(target_id: str) -> bool:
                cursor = connection.execute(
                    """
                    UPDATE jobs
                    SET status = ?, error = 'Request cancelled.', error_code = ?, finished_at = ?
                    WHERE id = ? AND status IN (?, ?, ?, ?, ?)
                    """,
                    (
                        JobStatus.CANCELLED,
                        ErrorCode.CANCELLED.value,
                        _now(),
                        target_id,
                        JobStatus.QUEUED,
                        JobStatus.RUNNING,
                        JobStatus.WAITING_APPROVAL,
                        JobStatus.WAITING_CHILDREN,
                        JobStatus.INTERRUPTED,
                    ),
                )
                if cursor.rowcount != 1:
                    return False
                approvals = connection.execute(
                    """
                    SELECT id FROM approval_requests
                    WHERE job_id = ? AND status IN (?, ?)
                    """,
                    (target_id, ApprovalStatus.PENDING, ApprovalStatus.APPROVED),
                ).fetchall()
                for approval in approvals:
                    connection.execute(
                        "UPDATE approval_requests SET status = ? WHERE id = ?",
                        (ApprovalStatus.INVALIDATED, approval["id"]),
                    )
                    self._add_approval_event(
                        connection,
                        approval["id"],
                        target_id,
                        "invalidated",
                        "system",
                        "job was cancelled",
                    )
                return True

            if not cancel_one(job_id):
                return False
            descendants = connection.execute(
                """
                WITH RECURSIVE descendants(id) AS (
                    SELECT id FROM jobs WHERE parent_id = ?
                    UNION
                    SELECT jobs.id FROM jobs
                    JOIN descendants ON jobs.parent_id = descendants.id
                )
                SELECT id FROM descendants WHERE id != ?
                """,
                (job_id, job_id),
            ).fetchall()
            for descendant in descendants:
                cancel_one(descendant["id"])
        return True

    def recover_interrupted_jobs(self) -> int:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE job_steps SET status = ?, updated_at = ?
                WHERE status = ? AND job_id IN (
                    SELECT id FROM jobs WHERE status = ?
                )
                """,
                (
                    StepStatus.PENDING,
                    _now(),
                    StepStatus.IN_PROGRESS,
                    JobStatus.RUNNING,
                ),
            )
            cursor = connection.execute(
                """
                UPDATE jobs
                SET status = ?, error = ?, error_code = ?, finished_at = ?
                WHERE status = ?
                """,
                (
                    JobStatus.INTERRUPTED,
                    "worker stopped before job completed; safe resume is available",
                    ErrorCode.INTERRUPTED.value,
                    _now(),
                    JobStatus.RUNNING,
                ),
            )
        return cursor.rowcount

    def create_schedule(
        self,
        *,
        kind: str | ScheduleKind,
        expression: str,
        timezone: str,
        prompt: str,
        workspace: str = ".",
        allow_write: bool = False,
        allow_command: bool = False,
        missed_run_policy: str | MissedRunPolicy = MissedRunPolicy.RUN_ONCE,
        retry_limit: int = 0,
        retry_delay_seconds: int = 60,
        next_run_at: str,
        options: dict | None = None,
    ) -> Schedule:
        options = validate_selection_options(options)
        revalidate_selection(options, workspace)
        schedule_id = f"sch_{uuid4().hex[:8]}"
        timestamp = _now()
        schedule_kind = ScheduleKind(kind)
        missed_policy = MissedRunPolicy(missed_run_policy)
        if retry_limit < 0 or retry_limit > 10:
            raise ValueError("retry limit must be between 0 and 10")
        if retry_delay_seconds < 1 or retry_delay_seconds > 86_400:
            raise ValueError("retry delay must be between 1 and 86400 seconds")
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO schedules (
                    id, kind, expression, timezone, prompt, workspace,
                    allow_write, allow_command, enabled, missed_run_policy,
                    retry_limit, retry_delay_seconds, next_run_at,
                    created_at, updated_at, options
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    schedule_id,
                    schedule_kind,
                    expression,
                    timezone,
                    redact_text(prompt),
                    workspace,
                    int(allow_write),
                    int(allow_command),
                    missed_policy,
                    retry_limit,
                    retry_delay_seconds,
                    next_run_at,
                    timestamp,
                    timestamp,
                    json.dumps(options, sort_keys=True),
                ),
            )
        schedule = self.get_schedule(schedule_id)
        if schedule is None:
            raise RuntimeError(f"failed to create schedule: {schedule_id}")
        return schedule

    def create_automation_schedule(
        self,
        *,
        automation_name: str,
        parameters: dict | None,
        kind: str | ScheduleKind,
        expression: str,
        timezone: str,
        next_run_at: str,
        missed_run_policy: str | MissedRunPolicy = MissedRunPolicy.RUN_ONCE,
        retry_limit: int = 0,
        retry_delay_seconds: int = 60,
    ) -> Schedule:
        """Pin a saved version and its execution inputs in one transaction."""
        schedule_kind = ScheduleKind(kind)
        missed_policy = MissedRunPolicy(missed_run_policy)
        if retry_limit < 0 or retry_limit > 10:
            raise ValueError("retry limit must be between 0 and 10")
        if retry_delay_seconds < 1 or retry_delay_seconds > 86_400:
            raise ValueError("retry delay must be between 1 and 86400 seconds")
        schedule_id = f"sch_{uuid4().hex[:8]}"
        timestamp = _now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            snapshot = self._prepare_automation_snapshot(
                connection, automation_name, "latest", parameters,
            )
            connection.execute(
                """INSERT INTO schedules (
                   id, kind, expression, timezone, prompt, workspace,
                   allow_write, allow_command, enabled, missed_run_policy,
                   retry_limit, retry_delay_seconds, next_run_at, created_at, updated_at
                   ) VALUES (?, ?, ?, ?, '', ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)""",
                (schedule_id, schedule_kind, expression, timezone, snapshot[5],
                 snapshot[6], snapshot[7], missed_policy,
                 retry_limit, retry_delay_seconds, next_run_at, timestamp, timestamp),
            )
            self._insert_automation_snapshot(connection, schedule_id, snapshot)
        schedule = self.get_schedule(schedule_id)
        if schedule is None:
            raise RuntimeError(f"failed to create schedule: {schedule_id}")
        return schedule

    @staticmethod
    def _prepare_automation_snapshot(
        connection: sqlite3.Connection, name: str, target_version: str | int,
        parameters: dict | None,
    ) -> tuple:
        row = connection.execute(
            """SELECT versions.*, automations.name AS automation_name
               FROM automation_versions AS versions
               JOIN automations ON automations.id = versions.automation_id
               WHERE automations.name = ? COLLATE NOCASE
                 AND versions.version = CASE WHEN ? = 'latest'
                     THEN automations.current_version ELSE ? END""",
            (name, str(target_version), target_version),
        ).fetchone()
        version = JobStore._to_automation_version(row)
        if version is None:
            exists = connection.execute(
                "SELECT 1 FROM automations WHERE name=? COLLATE NOCASE", (name,)
            ).fetchone()
            raise WorkflowError(
                ErrorCode.AUTOMATION_VERSION_NOT_FOUND if exists else ErrorCode.AUTOMATION_NOT_FOUND,
                f"automation version not found: {name} {target_version}",
            )
        try:
            values = validate_parameters(version.parameter_schema, parameters)
        except ValueError as error:
            raise WorkflowError(ErrorCode.INVALID_PARAMETER, str(error)) from error
        try:
            reject_detectable_secrets(values, field="automation parameters")
        except ValueError as error:
            raise tag_error(error, ErrorCode.INVALID_PARAMETER)
        workspace = validate_workspace(version.workspace)
        if workspace != version.workspace:
            raise WorkflowError(ErrorCode.WORKSPACE_INVALID, "automation workspace has changed")
        skill_rows = connection.execute(
            """SELECT links.skill_version_id, skills.id AS existing_skill
               FROM automation_version_skills AS links
               LEFT JOIN skill_versions AS skills ON skills.id = links.skill_version_id
               WHERE links.automation_version_id = ? ORDER BY links.position""",
            (version.id,),
        ).fetchall()
        if any(item["existing_skill"] is None for item in skill_rows):
            raise WorkflowError(ErrorCode.SKILL_NOT_FOUND, "automation skill reference is invalid")
        revalidate_selection(version.options, workspace)
        return (
            row["automation_name"], version.id, version.version,
            json.dumps(values, ensure_ascii=False, sort_keys=True, allow_nan=False),
            json.dumps([item["skill_version_id"] for item in skill_rows]),
            workspace, int(version.allow_write), int(version.allow_command),
            json.dumps({"sandbox": "process", **version.options}, sort_keys=True),
        )

    @staticmethod
    def _insert_automation_snapshot(
        connection: sqlite3.Connection, schedule_id: str, snapshot: tuple,
    ) -> None:
        connection.execute(
            """INSERT INTO schedule_automation_snapshots (
               schedule_id, automation_name, automation_version_id,
               automation_version, parameters, skill_version_ids, workspace,
               allow_write, allow_command, options
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (schedule_id, *snapshot),
        )

    def upgrade_automation_schedule(
        self, schedule_id: str, target_version: str | int,
        parameters: dict | None = None,
    ) -> Schedule:
        """Explicitly replace a schedule's snapshot without changing its timing."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            old = connection.execute(
                "SELECT * FROM schedule_automation_snapshots WHERE schedule_id = ?",
                (schedule_id,),
            ).fetchone()
            if old is None:
                raise ValueError(f"automation schedule not found: {schedule_id}")
            snapshot = self._prepare_automation_snapshot(
                connection, old["automation_name"], target_version,
                json.loads(old["parameters"]) if parameters is None else parameters,
            )
            if snapshot[2] <= old["automation_version"]:
                raise ValueError("upgrade requires a newer automation version")
            connection.execute(
                "DELETE FROM schedule_automation_snapshots WHERE schedule_id = ?",
                (schedule_id,),
            )
            self._insert_automation_snapshot(connection, schedule_id, snapshot)
            connection.execute(
                """UPDATE schedules SET workspace = ?, allow_write = ?,
                   allow_command = ?, updated_at = ? WHERE id = ?""",
                (snapshot[5], snapshot[6], snapshot[7], _now(), schedule_id),
            )
        return self.get_schedule(schedule_id)

    def get_schedule(self, schedule_id: str) -> Schedule | None:
        with self._connect() as connection:
            row = connection.execute(
                SCHEDULE_WITH_SNAPSHOT + " WHERE schedules.id = ?", (schedule_id,)
            ).fetchone()
        return self._to_schedule(row)

    def list_schedules(self, limit: int = 100) -> list[Schedule]:
        safe_limit = min(max(int(limit), 1), 500)
        with self._connect() as connection:
            rows = connection.execute(
                SCHEDULE_WITH_SNAPSHOT + " ORDER BY schedules.created_at DESC LIMIT ?",
                (safe_limit,),
            ).fetchall()
        return [
            schedule
            for row in rows
            if (schedule := self._to_schedule(row)) is not None
        ]

    def list_due_schedules(self, now: str) -> list[Schedule]:
        with self._connect() as connection:
            rows = connection.execute(
                SCHEDULE_WITH_SNAPSHOT + """
                WHERE schedules.enabled = 1 AND schedules.next_run_at IS NOT NULL
                  AND schedules.next_run_at <= ?
                ORDER BY schedules.next_run_at ASC
                """, (now,),
            ).fetchall()
        return [
            schedule
            for row in rows
            if (schedule := self._to_schedule(row)) is not None
        ]

    def set_schedule_enabled(self, schedule_id: str, enabled: bool) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE schedules SET enabled = ?, updated_at = ? WHERE id = ?",
                (int(enabled), _now(), schedule_id),
            )
        return cursor.rowcount == 1

    @staticmethod
    def _insert_scheduled_job(
        connection: sqlite3.Connection,
        schedule: sqlite3.Row,
    ) -> str:
        options = validate_options(json.loads(schedule["options"]))
        revalidate_selection(options, schedule["workspace"])
        job_id = f"job_{uuid4().hex[:8]}"
        schedule_id = (
            schedule["schedule_row_id"]
            if "schedule_row_id" in schedule.keys()
            else schedule["id"]
        )
        connection.execute(
            """
            INSERT INTO jobs (
                id, prompt, mode, status, source, source_ref, workspace,
                allow_write, allow_command, created_at, options
            ) VALUES (?, ?, 'agent', ?, 'schedule', ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                schedule["prompt"],
                JobStatus.QUEUED,
                schedule_id,
                schedule["workspace"],
                schedule["allow_write"],
                schedule["allow_command"],
                _now(),
                json.dumps(options, sort_keys=True),
            ),
        )
        return job_id

    def fire_schedule(
        self,
        schedule_id: str,
        scheduled_for: str,
        next_run_at: str | None,
        *,
        skip_detail: str | None = None,
    ) -> TriggerEvent | None:
        """Atomically materialize one occurrence and advance its schedule."""
        key_source = f"{schedule_id}:{scheduled_for}:1"
        idempotency_key = hashlib.sha256(key_source.encode()).hexdigest()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            schedule = connection.execute(
                "SELECT * FROM schedules WHERE id = ?", (schedule_id,)
            ).fetchone()
            if (
                schedule is None
                or not schedule["enabled"]
                or schedule["next_run_at"] != scheduled_for
            ):
                return None
            snapshot = connection.execute(
                "SELECT * FROM schedule_automation_snapshots WHERE schedule_id = ?",
                (schedule_id,),
            ).fetchone()
            if snapshot is None and schedule["prompt"] == "":
                raise ValueError("scheduled automation snapshot is missing")

            existing = connection.execute(
                "SELECT * FROM trigger_history WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing is not None:
                return self._to_trigger(existing)

            detail = skip_detail or "created scheduled job"
            status = TriggerStatus.SKIPPED if skip_detail else TriggerStatus.CREATED
            job_id = None
            if not skip_detail:
                active = connection.execute(
                    """
                    SELECT 1 FROM trigger_history AS trigger
                    JOIN jobs ON jobs.id = trigger.job_id
                    WHERE trigger.schedule_id = ?
                      AND jobs.status IN (?, ?, ?, ?, ?)
                    LIMIT 1
                    """,
                    (
                        schedule_id,
                        JobStatus.QUEUED,
                        JobStatus.RUNNING,
                        JobStatus.WAITING_APPROVAL,
                        JobStatus.WAITING_CHILDREN,
                        JobStatus.INTERRUPTED,
                    ),
                ).fetchone()
                if active is not None:
                    status = TriggerStatus.SKIPPED
                    detail = "skipped because a previous run is still active"
                else:
                    if snapshot is None:
                        job_id = self._insert_scheduled_job(connection, schedule)
                    else:
                        version_row = connection.execute(
                            """SELECT versions.*, automations.name AS automation_name
                               FROM automation_versions AS versions
                               JOIN automations ON automations.id = versions.automation_id
                               WHERE versions.id = ?""",
                            (snapshot["automation_version_id"],),
                        ).fetchone()
                        version = self._to_automation_version(version_row)
                        if (version is None
                                or version.version != snapshot["automation_version"]
                                or version_row["automation_name"] != snapshot["automation_name"]):
                            raise ValueError("scheduled automation version is invalid")
                        skill_ids = [row["skill_version_id"] for row in connection.execute(
                            """SELECT skill_version_id FROM automation_version_skills
                               WHERE automation_version_id = ? ORDER BY position""",
                            (version.id,),
                        )]
                        if skill_ids != json.loads(snapshot["skill_version_ids"]):
                            raise ValueError("scheduled automation skill references changed")
                        values = json.loads(snapshot["parameters"])
                        if validate_parameters(version.parameter_schema, values) != values:
                            raise ValueError("scheduled automation parameters changed")
                        if (snapshot["workspace"] != version.workspace
                                or snapshot["allow_write"] != int(version.allow_write)
                                or snapshot["allow_command"] != int(version.allow_command)):
                            raise ValueError("scheduled automation execution ceiling changed")
                        if json.loads(snapshot["options"]) != {"sandbox": "process", **version.options}:
                            raise ValueError("scheduled automation sandbox is invalid")
                        revalidate_selection(json.loads(snapshot["options"]), snapshot["workspace"])
                        job_id = f"job_{uuid4().hex[:8]}"
                        prompt = render_prompt(version.prompt_template, version.parameter_schema, values)
                        connection.execute(
                            """INSERT INTO jobs (id, prompt, mode, status, source, source_ref,
                               workspace, allow_write, allow_command, created_at, options)
                               VALUES (?, ?, 'agent', ?, 'schedule', ?, ?, ?, ?, ?, ?)""",
                            (job_id, redact_text(prompt), JobStatus.QUEUED, schedule_id,
                             snapshot["workspace"], snapshot["allow_write"],
                             snapshot["allow_command"], _now(), snapshot["options"]),
                        )
                        connection.execute(
                            "INSERT INTO automation_run_parameters VALUES (?, ?, ?)",
                            (job_id, version.id, snapshot["parameters"]),
                        )
                        detail = f"created scheduled automation version {version.version}"

            connection.execute(
                """
                INSERT INTO trigger_history (
                    schedule_id, scheduled_for, idempotency_key, attempt,
                    status, job_id, detail, created_at
                ) VALUES (?, ?, ?, 1, ?, ?, ?, ?)
                """,
                (
                    schedule_id,
                    scheduled_for,
                    idempotency_key,
                    status,
                    job_id,
                    detail,
                    _now(),
                ),
            )
            connection.execute(
                """
                UPDATE schedules
                SET next_run_at = ?, last_run_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (next_run_at, scheduled_for, _now(), schedule_id),
            )
            row = connection.execute(
                "SELECT * FROM trigger_history WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        return self._to_trigger(row)

    def list_trigger_history(
        self, schedule_id: str, limit: int = 50
    ) -> list[TriggerEvent]:
        safe_limit = min(max(int(limit), 1), 200)
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM trigger_history WHERE schedule_id = ?
                ORDER BY id DESC LIMIT ?
                """,
                (schedule_id, safe_limit),
            ).fetchall()
        return [
            trigger
            for row in rows
            if (trigger := self._to_trigger(row)) is not None
        ]

    def list_retryable_triggers(self, now: str) -> list[TriggerEvent]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT trigger.* FROM trigger_history AS trigger
                JOIN schedules ON schedules.id = trigger.schedule_id
                JOIN jobs ON jobs.id = trigger.job_id
                WHERE schedules.enabled = 1
                  AND trigger.status = ?
                  AND jobs.status = ?
                  AND trigger.attempt <= schedules.retry_limit
                  AND datetime(
                      jobs.finished_at,
                      '+' || schedules.retry_delay_seconds || ' seconds'
                  )
                      <= datetime(?)
                  AND NOT EXISTS (
                      SELECT 1 FROM trigger_history AS newer
                      WHERE newer.schedule_id = trigger.schedule_id
                        AND newer.scheduled_for = trigger.scheduled_for
                        AND newer.attempt = trigger.attempt + 1
                  )
                ORDER BY jobs.finished_at ASC
                """,
                (TriggerStatus.CREATED, JobStatus.FAILED, now),
            ).fetchall()
        return [
            trigger
            for row in rows
            if (trigger := self._to_trigger(row)) is not None
        ]

    def retry_trigger(self, trigger_id: int, now: str | None = None) -> TriggerEvent | None:
        current = datetime.fromisoformat(now or _now())
        if current.tzinfo is None:
            raise ValueError("retry time must include a timezone")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = connection.execute(
                """
                SELECT trigger.*, jobs.status AS job_status,
                       jobs.finished_at, schedules.enabled,
                       schedules.retry_limit, schedules.retry_delay_seconds
                FROM trigger_history AS trigger
                JOIN jobs ON jobs.id = trigger.job_id
                JOIN schedules ON schedules.id = trigger.schedule_id
                WHERE trigger.id = ?
                """,
                (trigger_id,),
            ).fetchone()
            if (
                previous is None
                or not previous["enabled"]
                or previous["job_status"] != JobStatus.FAILED
                or previous["attempt"] > previous["retry_limit"]
                or previous["finished_at"] is None
                or datetime.fromisoformat(previous["finished_at"])
                   + timedelta(seconds=previous["retry_delay_seconds"]) > current
            ):
                return None
            attempt = int(previous["attempt"]) + 1
            key_source = (
                f"{previous['schedule_id']}:{previous['scheduled_for']}:{attempt}"
            )
            key = hashlib.sha256(key_source.encode()).hexdigest()
            existing = connection.execute(
                "SELECT * FROM trigger_history WHERE idempotency_key = ?", (key,)
            ).fetchone()
            if existing is not None:
                return None
            active = connection.execute(
                """
                SELECT 1 FROM trigger_history AS trigger
                JOIN jobs ON jobs.id = trigger.job_id
                WHERE trigger.schedule_id = ? AND jobs.status IN (?, ?, ?, ?, ?)
                LIMIT 1
                """,
                (
                    previous["schedule_id"],
                    JobStatus.QUEUED,
                    JobStatus.RUNNING,
                    JobStatus.WAITING_APPROVAL,
                    JobStatus.WAITING_CHILDREN,
                    JobStatus.INTERRUPTED,
                ),
            ).fetchone()
            if active is not None:
                return None
            at_capacity = connection.execute(
                """
                SELECT (SELECT COUNT(*) FROM jobs WHERE status = ?) >=
                       (SELECT value FROM runtime_settings WHERE key = 'max_queued_jobs')
                """,
                (JobStatus.QUEUED,),
            ).fetchone()[0]
            if at_capacity:
                return None
            updated = connection.execute(
                """
                UPDATE jobs SET status = ?, retry_count = retry_count + 1,
                    result = NULL, error = NULL, error_code = NULL, started_at = NULL,
                    finished_at = NULL
                WHERE id = ? AND status = ?
                """,
                (JobStatus.QUEUED, previous["job_id"], JobStatus.FAILED),
            )
            if updated.rowcount != 1:
                return None
            connection.execute(
                """
                INSERT INTO trigger_history (
                    schedule_id, scheduled_for, idempotency_key, attempt,
                    status, job_id, detail, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    previous["schedule_id"],
                    previous["scheduled_for"],
                    key,
                    attempt,
                    TriggerStatus.CREATED,
                    previous["job_id"],
                    f"queued retry attempt {attempt}",
                    _now(),
                ),
            )
            row = connection.execute(
                "SELECT * FROM trigger_history WHERE idempotency_key = ?", (key,)
            ).fetchone()
        return self._to_trigger(row)

    def create_skill(self, name: str, instructions: str) -> Skill:
        name = validate_name(name, "skill name")
        instructions = redact_text(validate_skill_instructions(instructions))
        try:
            with self._connect() as connection:
                self._insert_skill(connection, name, instructions, _now())
        except sqlite3.IntegrityError as error:
            raise ValueError(f"skill already exists: {name}") from error
        skill = self.get_skill(name)
        if skill is None:
            raise RuntimeError(f"failed to create skill: {name}")
        return skill

    @staticmethod
    def _insert_skill(connection: sqlite3.Connection, name: str, instructions: str,
                      timestamp: str) -> None:
        skill_id = f"skill_{uuid4().hex[:8]}"
        connection.execute(
            "INSERT INTO skills (id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (skill_id, name, timestamp, timestamp),
        )
        connection.execute(
            "INSERT INTO skill_versions (id, skill_id, version, instructions, created_at) "
            "VALUES (?, ?, 1, ?, ?)",
            (f"skv_{uuid4().hex[:8]}", skill_id, instructions, timestamp),
        )

    def revise_skill(self, name: str, instructions: str) -> SkillVersion:
        name = validate_name(name, "skill name")
        instructions = redact_text(validate_skill_instructions(instructions))
        timestamp = _now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            skill = connection.execute(
                "SELECT * FROM skills WHERE name = ? COLLATE NOCASE", (name,)
            ).fetchone()
            if skill is None:
                raise WorkflowError(ErrorCode.SKILL_NOT_FOUND, f"skill not found: {name}")
            version = int(skill["current_version"]) + 1
            version_id = f"skv_{uuid4().hex[:8]}"
            connection.execute(
                "INSERT INTO skill_versions "
                "(id, skill_id, version, instructions, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (version_id, skill["id"], version, instructions, timestamp),
            )
            connection.execute(
                "UPDATE skills SET current_version = ?, updated_at = ? WHERE id = ?",
                (version, timestamp, skill["id"]),
            )
        result = self.get_skill_version(version_id)
        if result is None:
            raise RuntimeError(f"failed to revise skill: {name}")
        return result

    def get_skill(self, name_or_id: str) -> Skill | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM skills WHERE id = ? OR name = ? COLLATE NOCASE",
                (name_or_id, name_or_id),
            ).fetchone()
        return self._to_skill(row)

    def list_skills(self) -> list[Skill]:
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM skills ORDER BY name").fetchall()
        return [item for row in rows if (item := self._to_skill(row)) is not None]

    def get_skill_version(self, version_id: str) -> SkillVersion | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM skill_versions WHERE id = ?", (version_id,)
            ).fetchone()
        return self._to_skill_version(row)

    def get_current_skill_version(self, name_or_id: str) -> SkillVersion | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT versions.* FROM skill_versions AS versions
                JOIN skills ON skills.id = versions.skill_id
                WHERE (skills.id = ? OR skills.name = ? COLLATE NOCASE)
                  AND versions.version = skills.current_version
                """,
                (name_or_id, name_or_id),
            ).fetchone()
        return self._to_skill_version(row)

    def create_automation(
        self,
        name: str,
        prompt_template: str,
        workspace: str | Path,
        parameter_schema: dict | None = None,
        description: str = "",
        allow_write: bool = False,
        allow_command: bool = False,
        skill_names: list[str] | None = None,
        options: dict | None = None,
    ) -> Automation:
        reject_detectable_secrets({"description": description, "prompt_template": prompt_template}, field="definition")
        if isinstance(parameter_schema, dict):
            for rule in parameter_schema.values():
                reject_detectable_secrets(rule, field="parameter schema")
        if type(allow_write) is not bool or type(allow_command) is not bool:
            raise ValueError("permission ceiling must be boolean")
        name = validate_name(name, "automation name")
        schema = validate_parameter_schema(parameter_schema)
        template = validate_prompt_template(prompt_template, schema)
        workspace = validate_workspace(workspace)
        automation_id = f"auto_{uuid4().hex[:8]}"
        version_id = f"av_{uuid4().hex[:8]}"
        options = validate_selection_options(options)
        revalidate_selection(options, workspace)
        timestamp = _now()
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                skill_ids = self._resolve_skill_versions(connection, skill_names or [])
                connection.execute(
                    "INSERT INTO automations (id, name, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    (automation_id, name, timestamp, timestamp),
                )
                self._insert_automation_version(
                    connection,
                    version_id,
                    automation_id,
                    1,
                    description,
                    template,
                    schema,
                    workspace,
                    allow_write,
                    allow_command,
                    skill_ids,
                    timestamp,
                    options,
                )
        except sqlite3.IntegrityError as error:
            raise ValueError(f"automation already exists: {name}") from error
        automation = self.get_automation(name)
        if automation is None:
            raise RuntimeError(f"failed to create automation: {name}")
        return automation

    def revise_automation(
        self,
        name: str,
        prompt_template: str,
        workspace: str | Path,
        parameter_schema: dict | None = None,
        description: str = "",
        allow_write: bool = False,
        allow_command: bool = False,
        skill_names: list[str] | None = None,
        options: dict | None = None,
    ) -> AutomationVersion:
        reject_detectable_secrets({"description": description, "prompt_template": prompt_template}, field="definition")
        if isinstance(parameter_schema, dict):
            for rule in parameter_schema.values():
                reject_detectable_secrets(rule, field="parameter schema")
        if type(allow_write) is not bool or type(allow_command) is not bool:
            raise ValueError("permission ceiling must be boolean")
        name = validate_name(name, "automation name")
        schema = validate_parameter_schema(parameter_schema)
        template = validate_prompt_template(prompt_template, schema)
        workspace = validate_workspace(workspace)
        options = validate_selection_options(options)
        revalidate_selection(options, workspace)
        timestamp = _now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            automation = connection.execute(
                "SELECT * FROM automations WHERE name = ? COLLATE NOCASE", (name,)
            ).fetchone()
            if automation is None:
                raise WorkflowError(ErrorCode.AUTOMATION_NOT_FOUND, f"automation not found: {name}")
            version = int(automation["current_version"]) + 1
            version_id = f"av_{uuid4().hex[:8]}"
            skill_ids = self._resolve_skill_versions(connection, skill_names or [])
            self._insert_automation_version(
                connection,
                version_id,
                automation["id"],
                version,
                description,
                template,
                schema,
                workspace,
                allow_write,
                allow_command,
                skill_ids,
                timestamp,
                options,
            )
            connection.execute(
                "UPDATE automations SET current_version = ?, updated_at = ? "
                "WHERE id = ?",
                (version, timestamp, automation["id"]),
            )
        result = self.get_automation_version(version_id)
        if result is None:
            raise RuntimeError(f"failed to revise automation: {name}")
        return result

    @staticmethod
    def _resolve_skill_versions(
        connection: sqlite3.Connection, skill_names: list[str]
    ) -> list[str]:
        if len(set(skill_names)) != len(skill_names):
            raise ValueError("an automation cannot include the same skill twice")
        resolved = []
        for raw_name in skill_names:
            name = validate_name(raw_name, "skill name")
            row = connection.execute(
                """
                SELECT versions.id FROM skill_versions AS versions
                JOIN skills ON skills.id = versions.skill_id
                WHERE skills.name = ? COLLATE NOCASE
                  AND versions.version = skills.current_version
                """,
                (name,),
            ).fetchone()
            if row is None:
                raise WorkflowError(ErrorCode.SKILL_NOT_FOUND, f"skill not found: {name}")
            resolved.append(row["id"])
        return resolved

    @staticmethod
    def _insert_automation_version(
        connection: sqlite3.Connection,
        version_id: str,
        automation_id: str,
        version: int,
        description: str,
        template: str,
        schema: dict,
        workspace: str,
        allow_write: bool,
        allow_command: bool,
        skill_version_ids: list[str],
        timestamp: str,
        options: dict,
    ) -> None:
        connection.execute(
            """
            INSERT INTO automation_versions (
                id, automation_id, version, description, prompt_template,
                parameter_schema, workspace, allow_write, allow_command, created_at, options
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                version_id,
                automation_id,
                version,
                redact_text(str(description).strip()),
                redact_text(template),
                json.dumps(schema, ensure_ascii=False, sort_keys=True),
                workspace,
                int(allow_write),
                int(allow_command),
                timestamp,
                json.dumps(options, sort_keys=True),
            ),
        )
        connection.executemany(
            "INSERT INTO automation_version_skills "
            "(automation_version_id, skill_version_id, position) VALUES (?, ?, ?)",
            [
                (version_id, skill_version_id, position)
                for position, skill_version_id in enumerate(skill_version_ids, start=1)
            ],
        )

    def get_automation(self, name_or_id: str) -> Automation | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM automations WHERE id = ? OR name = ? COLLATE NOCASE",
                (name_or_id, name_or_id),
            ).fetchone()
        return self._to_automation(row)

    def list_automations(self) -> list[Automation]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM automations ORDER BY name"
            ).fetchall()
        return [
            item for row in rows if (item := self._to_automation(row)) is not None
        ]

    def get_automation_version(self, version_id: str) -> AutomationVersion | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM automation_versions WHERE id = ?", (version_id,)
            ).fetchone()
        return self._to_automation_version(row)

    def get_current_automation_version(
        self, name_or_id: str
    ) -> AutomationVersion | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT versions.* FROM automation_versions AS versions
                JOIN automations ON automations.id = versions.automation_id
                WHERE (automations.id = ? OR automations.name = ? COLLATE NOCASE)
                  AND versions.version = automations.current_version
                """,
                (name_or_id, name_or_id),
            ).fetchone()
        return self._to_automation_version(row)

    def list_automation_skill_versions(
        self, automation_version_id: str
    ) -> list[tuple[str, SkillVersion]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT skills.name AS skill_name, versions.*
                FROM automation_version_skills AS links
                JOIN skill_versions AS versions ON versions.id = links.skill_version_id
                JOIN skills ON skills.id = versions.skill_id
                WHERE links.automation_version_id = ?
                ORDER BY links.position
                """,
                (automation_version_id,),
            ).fetchall()
        return [
            (row["skill_name"], item)
            for row in rows
            if (item := self._to_skill_version(row)) is not None
        ]

    def list_automation_jobs(self, automation_id: str, limit: int = 20) -> list[Job]:
        safe_limit = min(max(int(limit), 1), 100)
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT jobs.* FROM jobs
                JOIN automation_versions AS versions ON versions.id = jobs.source_ref
                WHERE jobs.source = 'automation' AND versions.automation_id = ?
                ORDER BY jobs.created_at DESC LIMIT ?
                """,
                (automation_id, safe_limit),
            ).fetchall()
        return [job for row in rows if (job := self._to_job(row)) is not None]

    def create_automation_job(
        self, name: str, parameters: dict | None = None,
    ) -> tuple[Job, AutomationVersion]:
        """Resolve, validate, and pin a run within one SQLite transaction."""
        job_id = f"job_{uuid4().hex[:8]}"
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """SELECT versions.* FROM automation_versions AS versions
                   JOIN automations ON automations.id = versions.automation_id
                   WHERE automations.name = ? COLLATE NOCASE
                     AND versions.version = automations.current_version""",
                (name,),
            ).fetchone()
            version = self._to_automation_version(row)
            if version is None:
                exists = connection.execute(
                    "SELECT 1 FROM automations WHERE name=? COLLATE NOCASE", (name,)
                ).fetchone()
                raise WorkflowError(
                    ErrorCode.AUTOMATION_VERSION_NOT_FOUND if exists else ErrorCode.AUTOMATION_NOT_FOUND,
                    f"automation not found: {name}",
                )
            try:
                values = validate_parameters(version.parameter_schema, parameters)
            except ValueError as error:
                raise WorkflowError(ErrorCode.INVALID_PARAMETER, str(error)) from error
            try:
                reject_detectable_secrets(values, field="automation parameters")
            except ValueError as error:
                raise tag_error(error, ErrorCode.INVALID_PARAMETER)
            workspace = validate_workspace(version.workspace)
            if workspace != version.workspace:
                raise WorkflowError(ErrorCode.WORKSPACE_INVALID, "automation workspace has changed")
            skills = connection.execute(
                """SELECT COUNT(*) FROM automation_version_skills AS links
                   JOIN skill_versions AS versions ON versions.id = links.skill_version_id
                   WHERE links.automation_version_id = ?""",
                (version.id,),
            ).fetchone()[0]
            expected = connection.execute(
                "SELECT COUNT(*) FROM automation_version_skills WHERE automation_version_id = ?",
                (version.id,),
            ).fetchone()[0]
            if skills != expected:
                raise WorkflowError(ErrorCode.SKILL_NOT_FOUND, "automation skill reference is invalid")
            if type(version.allow_write) is not bool or type(version.allow_command) is not bool:
                raise ValueError("invalid permission ceiling")
            revalidate_selection(version.options, workspace)
            prompt = render_prompt(version.prompt_template, version.parameter_schema, values)
            timestamp = _now()
            connection.execute(
                """INSERT INTO jobs (id, prompt, mode, status, source, source_ref,
                   workspace, allow_write, allow_command, created_at, options)
                   VALUES (?, ?, 'agent', ?, 'automation', ?, ?, ?, ?, ?, ?)""",
                (job_id, redact_text(prompt), JobStatus.QUEUED, version.id,
                 workspace, int(version.allow_write), int(version.allow_command),
                 timestamp, json.dumps({"sandbox": "process", **version.options}, sort_keys=True)),
            )
            connection.execute(
                "INSERT INTO automation_run_parameters VALUES (?, ?, ?)",
                (job_id, version.id, json.dumps(values, ensure_ascii=False, sort_keys=True)),
            )
        job = self.get_job(job_id)
        if job is None:
            raise RuntimeError("failed to create automation job")
        return job, version

    def get_automation_run_parameters(self, job_id: str) -> dict | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT parameters FROM automation_run_parameters WHERE job_id = ?", (job_id,)
            ).fetchone()
        return json.loads(row["parameters"]) if row is not None else None

    def get_job_automation_version_id(self, job_id: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT automation_version_id FROM automation_run_parameters WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        return row["automation_version_id"] if row is not None else None
