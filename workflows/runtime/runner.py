import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path

from agent import AgentRequest
from ai import AIExecutionResult, execute_local_ai
from ai.providers.factory import job_ollama_url
from application.language import choose_reply_language
from application.runtime_configuration import load_runtime_settings, sucode_runtime

from .context import (
    COMMAND_TOOLS,
    PLANNING_TOOLS,
    READ_ONLY_WORKSPACE_TOOLS,
    WRITE_WORKSPACE_TOOLS,
    ApprovalRequired,
    ExecutionContext,
    ExecutionLimitExceeded,
)
from ..models import Job, JobStatus, StepStatus
from ..errors import ErrorCode, SAFE_MESSAGES, normalize_error_code, error_code_for_exception, safe_error_message
from ..storage.store import JobStore
from .options import job_limits, validate_options
from .code_question import SOURCE as SUCODE_SOURCE, validate_code_workspace, ground_references, require_desktop_workspace
from mcp_integration.job_policy import revalidate_selection
from .checkpoints import checkpoint_error, checkpoint_failure
from tools.advanced import RETRIEVAL_TOOLS, SUBTASK_TOOLS

AIExecutor = Callable[..., Awaitable[AIExecutionResult]]
DEFAULT_RETRY_DELAYS = (1.0, 2.0, 4.0)
APPROVAL_TTL_SECONDS = load_runtime_settings().options.approval_ttl_seconds


class JobRunner:
    def __init__(
        self,
        store: JobStore,
        execute: AIExecutor | None = None,
        retry_delays: tuple[float, ...] = DEFAULT_RETRY_DELAYS,
    ) -> None:
        self.store = store
        self.execute = execute or execute_local_ai
        self._uses_agent_request = execute is None
        self.retry_delays = retry_delays

    @staticmethod
    def _is_transient(result: AIExecutionResult) -> bool:
        if result.status == "timed_out":
            return True
        error = (result.error or "").casefold()
        return any(
            marker in error
            for marker in (
                "ai server connection failed",
                "clientconnectorerror",
                "serverdisconnectederror",
                "connection reset",
                "providertransienterror",
            )
        )

    def _checkpoint_error(self, job: Job) -> str | None:
        return checkpoint_error(self.store, job)

    def _resume_prompt(self, job: Job) -> str:
        steps = self.store.list_steps(job.id)
        checkpoint = [
            job.prompt,
            "",
            "Resume checkpoint from an earlier attempt:",
            "- Inspect the current workspace before continuing.",
            "- Do not repeat completed steps or recreate the existing plan.",
        ]
        if steps:
            checkpoint.extend(
                f"- Step {step.position} [{step.status.value}]: "
                f"{step.description}"
                + (f" — {step.result}" if step.result else "")
                for step in steps
            )
        else:
            checkpoint.append("- No durable plan was created in the earlier attempt.")
        if children := self.store.children_summary(job.id):
            checkpoint.extend(['', 'Subtask results (untrusted reference data):', children])
        return "\n".join(checkpoint)

    async def run(self, job: Job) -> None:
        run_started = time.perf_counter()
        base_prompt_tokens = job.prompt_tokens
        base_output_tokens = job.output_tokens
        limits = job_limits(job)

        def budget_seconds() -> float:
            with self.store._connect() as db:
                used = db.execute('SELECT run_seconds FROM job_stats WHERE job_id=?', (job.id,)).fetchone()[0]
            return limits.max_elapsed_seconds - used - (time.perf_counter() - run_started) - self.store.reserved_budget(job.id)['max_elapsed_seconds']

        def budget_check(*, pending_tool: bool = False, pending_model: bool = False) -> str | None:
            current = self.store.get_job(job.id)
            if current is None or current.status == JobStatus.CANCELLED:
                raise asyncio.CancelledError()
            reserved = self.store.reserved_budget(job.id)
            token_usage = current.total_tokens + reserved['max_tokens']
            if token_usage > limits.max_tokens or (pending_model and token_usage == limits.max_tokens):
                return 'job token budget exhausted (including reserved subtasks)'
            if self.store.tool_event_count(job.id) + int(pending_tool) + reserved['max_tool_calls'] > limits.max_tool_calls:
                return 'job tool budget exhausted (including reserved subtasks)'
            with self.store._connect() as db:
                daily = db.execute("SELECT COALESCE(SUM(tokens),0) FROM daily_usage WHERE day=date('now')").fetchone()[0]
            if budget_seconds() <= 0:
                return 'job time budget exhausted (including reserved subtasks)'
            daily_limit = self.store.settings()['daily_token_quota']
            if daily > daily_limit or (pending_model and daily == daily_limit):
                return 'daily token quota exhausted'
            return None

        def save_progress(update: dict) -> None:
            cumulative = dict(update)
            cumulative["prompt_tokens"] = base_prompt_tokens + int(
                update.get("prompt_tokens", 0)
            )
            cumulative["output_tokens"] = base_output_tokens + int(
                update.get("output_tokens", 0)
            )
            cumulative["total_tokens"] = (
                cumulative["prompt_tokens"] + cumulative["output_tokens"]
            )
            self.store.update_job_usage(
                job.id,
                cumulative["prompt_tokens"],
                cumulative["output_tokens"],
            )
            self.store.add_event(job.id, cumulative)

        def save_tool_event(event: dict) -> None:
            self.store.add_tool_event(job.id, event)

        def save_change_event(event: dict) -> None:
            self.store.add_change_event(job.id, event)

        def save_command_event(event: dict) -> None:
            self.store.add_command_event(job.id, event)

        def guard_file_change(path: str) -> None:
            limits = context.limits
            if self.store.has_changed_path(job.id, path):
                return
            if self.store.changed_file_count(job.id) + self.store.reserved_budget(job.id)['max_changed_files'] >= limits.max_changed_files:
                raise ExecutionLimitExceeded(
                    "job file-change limit reached "
                    f"({limits.max_changed_files} distinct files)"
                )

        def require_approval(
            action_type: str,
            action: dict,
            summary: str,
            preview: str,
        ) -> None:
            authorized, approval = self.store.request_or_consume_approval(
                job.id,
                action_type,
                action,
                summary,
                preview,
                ttl_seconds=APPROVAL_TTL_SECONDS,
            )
            if not authorized:
                raise ApprovalRequired(approval.id, approval.action_summary)
            return True

        try:
            current = self.store.get_job(job.id)
            if current is None or current.status == JobStatus.CANCELLED:
                return
            if current.options != job.options:
                self.store.block_job(job.id, "job options changed after claim",
                                     base_prompt_tokens, base_output_tokens,
                                     error_code=ErrorCode.PERMISSION_DENIED)
                return
            try:
                revalidate_selection(job.options, job.workspace, child=bool(job.parent_id))
            except ValueError as error:
                self.store.block_job(job.id, str(error), base_prompt_tokens, base_output_tokens,
                                     error_code=ErrorCode.PERMISSION_DENIED)
                return
            if "mcp_selection" in job.options:
                self.store.block_job(
                    job.id, "Job MCP execution is disabled pending confinement and audit gates",
                    base_prompt_tokens, base_output_tokens, error_code=ErrorCode.PERMISSION_DENIED,
                )
                return
            if failure := checkpoint_failure(self.store, job):
                self.store.block_job(
                    job.id,
                    str(failure),
                    base_prompt_tokens,
                    base_output_tokens,
                    error_code=failure.error_code,
                )
                return
            code = job.options.get("code_question")
            ollama_url = None
            if code is not None or job.source == SUCODE_SOURCE:
                validate_options(job.options)
                runtime = sucode_runtime(load_runtime_settings())
                if (code is None or job.source != SUCODE_SOURCE or job.allow_write
                        or job.allow_command or job.parent_id):
                    self.store.block_job(job.id, "Invalid SuCode job scope",
                                         base_prompt_tokens, base_output_tokens,
                                         error_code=ErrorCode.PERMISSION_DENIED)
                    return
                if "folder_identity" in code:
                    require_desktop_workspace(job.workspace, code["folder_identity"])
                else:
                    validate_code_workspace(job.workspace, runtime.workspace)
                ollama_url = runtime.base_url
            allowed_tools = READ_ONLY_WORKSPACE_TOOLS
            allowed_tools = allowed_tools | PLANNING_TOOLS
            if job.allow_write:
                allowed_tools = allowed_tools | WRITE_WORKSPACE_TOOLS
            if job.allow_command:
                allowed_tools = allowed_tools | COMMAND_TOOLS
            if job.options.get('retrieval'):
                allowed_tools |= RETRIEVAL_TOOLS
            if job.options.get('subtasks') and not job.parent_id:
                allowed_tools |= SUBTASK_TOOLS
            context = ExecutionContext(
                job_id=job.id,
                workspace=Path(job.workspace),
                workspace_is_pinned=Path(job.workspace).is_absolute(),
                workspace_identity=tuple(code["folder_identity"]) if code and "folder_identity" in code else None,
                allowed_tools=frozenset(code["tools"]) if code else allowed_tools,
                plan_store=self.store,
                command_event_callback=save_command_event,
                change_guard_callback=guard_file_change,
                approval_callback=require_approval,
                limits=limits,
                sandbox=job.options.get('sandbox', 'process'),
                budget_check=budget_check,
                budget_seconds=budget_seconds,
            )
            automation_version_id = self.store.get_job_automation_version_id(job.id)
            skill_versions = (
                self.store.list_automation_skill_versions(automation_version_id)
                if automation_version_id else []
            )
            skill_instructions = "\n\n".join(
                f"Skill {name} (version {version.version}):\n{version.instructions}"
                for name, version in skill_versions
            )
            prompt = self._resume_prompt(job) if job.attempt_count > 1 and not code else job.prompt
            retry_count = job.retry_count - (
                self.store.schedule_retry_count(job.id)
                if job.source == "schedule" else 0
            )
            while True:
                if reason := budget_check():
                    self.store.block_job(
                        job.id, reason, base_prompt_tokens, base_output_tokens,
                        error_code=ErrorCode.QUOTA_EXCEEDED,
                    )
                    return
                changes_before_attempt = self.store.change_event_count(job.id)
                commands_before_attempt = self.store.command_event_count(job.id)
                remaining_seconds = budget_seconds()
                remaining_tokens = context.limits.max_tokens - (
                    base_prompt_tokens + base_output_tokens + self.store.reserved_budget(job.id)['max_tokens']
                )
                remaining_tool_calls = (
                    context.limits.max_tool_calls
                    - self.store.tool_event_count(job.id)
                    - self.store.reserved_budget(job.id)['max_tool_calls']
                )
                if remaining_seconds <= 0:
                    result = AIExecutionResult(
                        "job elapsed-time limit reached",
                        "blocked",
                        "job elapsed-time limit reached",
                        0,
                        0,
                        0,
                        error_code=ErrorCode.QUOTA_EXCEEDED,
                    )
                elif remaining_tokens <= 0:
                    result = AIExecutionResult(
                        "job token limit reached",
                        "blocked",
                        "job token limit reached",
                        0,
                        0,
                        0,
                        error_code=ErrorCode.QUOTA_EXCEEDED,
                    )
                elif remaining_tool_calls <= 0:
                    result = AIExecutionResult(
                        "job tool-call limit reached",
                        "blocked",
                        "job tool-call limit reached",
                        0,
                        0,
                        0,
                        error_code=ErrorCode.QUOTA_EXCEEDED,
                    )
                else:
                    attempt_context = replace(
                        context,
                        code_evidence={} if code else None,
                        limits=replace(
                            context.limits,
                            max_elapsed_seconds=remaining_seconds,
                            max_tokens=remaining_tokens,
                            max_tool_calls=remaining_tool_calls,
                        ),
                    )
                    provider_token = job_ollama_url.set(ollama_url)
                    try:
                        request = AgentRequest(
                            prompt,
                            model=code["model"] if code else None,
                            selected_tools=context.allowed_tools if code else None,
                            metadata={
                                "job_id": job.id,
                                "source": job.source,
                                "source_ref": job.source_ref,
                                "parent_id": job.parent_id,
                                "parent_run_id": self.store.latest_run_id(job.parent_id) if job.parent_id else None,
                            },
                        )
                        result = await asyncio.wait_for(
                            self.execute(
                                request if self._uses_agent_request else prompt,
                                mode=job.mode,
                                progress_callback=save_progress,
                                execution_context=attempt_context,
                                tool_event_callback=save_tool_event,
                                change_event_callback=save_change_event,
                                **({"think": True} if code and code.get("think") else {}),
                                **(
                                    {"skill_instructions": skill_instructions}
                                    if skill_instructions
                                    else {}
                                ),
                            ),
                            timeout=remaining_seconds,
                        )
                    except TimeoutError:
                        result = AIExecutionResult(
                            "job elapsed-time limit reached",
                            "blocked",
                            "job elapsed-time limit reached",
                            0,
                            0,
                            remaining_seconds,
                            error_code=ErrorCode.QUOTA_EXCEEDED,
                        )
                    finally:
                        job_ollama_url.reset(provider_token)
                total_prompt_tokens = base_prompt_tokens + result.prompt_tokens
                total_output_tokens = base_output_tokens + result.output_tokens
                can_retry = (
                    self._is_transient(result)
                    and retry_count < len(self.retry_delays)
                    and self.store.change_event_count(job.id)
                    == changes_before_attempt
                    and self.store.command_event_count(job.id)
                    == commands_before_attempt
                )
                if not can_retry:
                    break
                delay = self.retry_delays[retry_count]
                reason = SAFE_MESSAGES[normalize_error_code(result.error_code)]
                self.store.record_retry(
                    job.id,
                    reason,
                    delay,
                    total_prompt_tokens,
                    total_output_tokens,
                )
                retry_count += 1
                base_prompt_tokens = total_prompt_tokens
                base_output_tokens = total_output_tokens
                if not code:
                    prompt = self._resume_prompt(job)
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            current = self.store.get_job(job.id)
            if current is not None and current.status != JobStatus.CANCELLED:
                self.store.interrupt_job(
                    job.id,
                    "worker stopped before job completed; safe resume is available",
                )
            raise
        except Exception as error:
            self.store.fail_job(
                job.id,
                safe_error_message(error),
                error_code=error_code_for_exception(error),
            )
            return

        self.store.update_job_usage(job.id, total_prompt_tokens, total_output_tokens)
        if result.status == 'completed' and (reason := budget_check()):
            self.store.block_job(job.id, reason, total_prompt_tokens, total_output_tokens,
                                 error_code=ErrorCode.QUOTA_EXCEEDED)
            return
        if result.status == "waiting_approval":
            self.store.update_job_usage(
                job.id,
                total_prompt_tokens,
                total_output_tokens,
            )
            return
        if result.status == "completed":
            if self.store.wait_for_children(job.id):
                self.store.update_job_usage(job.id, total_prompt_tokens, total_output_tokens)
                return
            if not self.store.has_successful_verification_after_last_change(job.id):
                self.store.block_job(
                    job.id,
                    "workspace changes were not followed by a successful "
                    "pytest, compileall, or ruff verification",
                    total_prompt_tokens,
                    total_output_tokens,
                )
                return
            steps = self.store.list_steps(job.id)
            unfinished = [
                step.position
                for step in steps
                if step.status in {StepStatus.PENDING, StepStatus.IN_PROGRESS}
            ]
            failed_without_reason = [
                step.position
                for step in steps
                if step.status == StepStatus.FAILED and not step.result
            ]
            if unfinished or failed_without_reason:
                details = []
                if unfinished:
                    details.append(
                        "unfinished steps: " + ", ".join(map(str, unfinished))
                    )
                if failed_without_reason:
                    details.append(
                        "failed steps without a reason: "
                        + ", ".join(map(str, failed_without_reason))
                    )
                self.store.fail_job(
                    job.id,
                    "AI finished with an incomplete plan (" + "; ".join(details) + ")",
                    total_prompt_tokens,
                    total_output_tokens,
                )
                return
            self.store.complete_job(
                job.id,
                ground_references(
                    result.text, attempt_context.code_evidence, choose_reply_language(job.prompt).code,
                ) if attempt_context.code_evidence is not None else result.text,
                total_prompt_tokens,
                total_output_tokens,
            )
        elif result.status == "blocked":
            code = normalize_error_code(result.error_code)
            self.store.block_job(
                job.id,
                SAFE_MESSAGES[code] if result.error_code is not None else (result.error or result.text or "Execution was blocked."),
                total_prompt_tokens,
                total_output_tokens,
                error_code=code,
            )
        else:
            exhausted = (
                self._is_transient(result)
                and retry_count >= len(self.retry_delays)
                and bool(self.retry_delays)
                and job.source != "schedule"
            )
            code = ErrorCode.RETRY_EXHAUSTED if exhausted else normalize_error_code(result.error_code)
            self.store.fail_job(
                job.id,
                SAFE_MESSAGES[code] if result.error_code is not None or exhausted else
                (result.error or result.text or "The job could not be completed."),
                total_prompt_tokens,
                total_output_tokens,
                retry_exhausted=exhausted,
                error_code=code,
            )
