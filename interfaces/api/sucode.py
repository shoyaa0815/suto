"""SuCode Desktop endpoints over the durable job service."""

import asyncio

from aiohttp import web

from application.automation import JobService
from workflows.errors import ErrorCode, SAFE_MESSAGES, WorkflowError, normalize_error_code
from workflows.runtime.code_question import SOURCE, desktop_workspace_identity, resolve_code_workspace_root, validate_code_workspace
from workflows.runtime.options import validate_options

from .desktop import DesktopSettings, SettingsError, authorized_desktop
from .runtime import _body, _invalid
from .tool_activity import tool_activity


def required_text(body: dict, key: str, maximum: int) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or "\x00" in value:
        raise _invalid()
    return value


def add_sucode_routes(
    app: web.Application, jobs: JobService, desktop: DesktopSettings, *, desktop_key: str | None,
) -> None:
    selected_folder: tuple[str, tuple[int, int]] | None = None

    def require_desktop(request):
        if not authorized_desktop(request, desktop_key):
            raise web.HTTPForbidden()

    async def select_folder(request):
        nonlocal selected_folder
        require_desktop(request)
        body = await _body(request, {"workspace"})
        if not body:
            selected_folder = None
            return web.json_response({"workspace": None})
        path = required_text(body, "workspace", 4096)
        try:
            identity = desktop_workspace_identity(path)
        except WorkflowError as error:
            return workspace_error(error)
        selected_folder = (path, identity)
        return web.json_response({"workspace": path})


    def workspace(body: dict) -> str:
        return validate_code_workspace(required_text(body, "workspace", 4096), jobs.runtime.workspace)

    def workspace_error(error: WorkflowError) -> web.Response:
        if error.error_code == ErrorCode.WORKSPACE_PERMISSION_DENIED:
            return SettingsError(str(error), 403).response()
        if error.error_code == ErrorCode.WORKSPACE_INVALID:
            return SettingsError(str(error), 400).response()
        raise error

    async def workspace_root(request):
        try:
            root = resolve_code_workspace_root(jobs.runtime.workspace)
        except WorkflowError as error:
            return workspace_error(error)
        return web.json_response({"workspace": str(root)})

    async def validate_workspace(request):
        try:
            return web.json_response({"workspace": workspace(await _body(request, {"workspace"}))})
        except WorkflowError as error:
            return workspace_error(error)

    async def eligible_model(name: str) -> list | None:
        capabilities = await desktop.ollama_model_capabilities(name)
        if capabilities and "completion" in capabilities and "tools" in capabilities:
            return capabilities
        return None

    async def models(request):
        try:
            installed = await desktop.installed_ollama_models()
            semaphore = asyncio.Semaphore(8)

            async def check(name):
                async with semaphore:
                    try:
                        return await eligible_model(name)
                    except SettingsError as error:
                        if error.status == 400:
                            return None
                        raise

            async with asyncio.timeout(15), asyncio.TaskGroup() as group:
                checks = {name: group.create_task(check(name)) for name in installed}
            ready = [name for name, result in checks.items() if result.result()]
        except SettingsError as error:
            return error.response()
        except (TimeoutError, ExceptionGroup):
            return SettingsError("Could not check installed Ollama models. Refresh models to retry.").response()
        return web.json_response({
            "provider": "ollama",
            "default_model": desktop.runtime.model,
            "models": ready,
            "error": None if ready else "No installed Ollama model reports tool calling support.",
        })

    async def submit(request):
        body = await _body(request, {"message", "workspace", "model", "tools"})
        message = required_text(body, "message", 8000)
        model = required_text(body, "model", 256)
        options = {"model": model, "tools": body.get("tools")}
        try:
            validate_options({"code_question": options})
        except ValueError:
            raise _invalid() from None
        try:
            if desktop_key:
                require_desktop(request)
                selected = required_text(body, "workspace", 4096)
                if selected_folder is None or selected_folder[0] != selected:
                    raise SettingsError("Choose this project folder in SuCode before sending.", 403)
                options["folder_identity"] = list(selected_folder[1])
            else:
                selected = workspace(body)
            capabilities = (
                await eligible_model(model) if model in await desktop.installed_ollama_models() else None
            )
            if capabilities is None:
                raise SettingsError("Select an installed Ollama model with tool calling support.", 400)
        except SettingsError as error:
            return error.response()
        except WorkflowError as error:
            return workspace_error(error)
        if not jobs.worker_ready:
            raise WorkflowError(ErrorCode.WORKER_UNAVAILABLE, "The automation worker is unavailable.")
        options["think"] = "thinking" in capabilities
        try:
            job = jobs.submit(message, workspace=selected, source=SOURCE, code_question=options)
        except WorkflowError as error:
            if error.error_code == ErrorCode.SANDBOX_VIOLATION:
                return SettingsError("The project folder changed. Choose it again in SuCode.", 403).response()
            return workspace_error(error)
        return web.json_response({"id": job.id, "status": job.status}, status=202)

    async def get_job(request):
        if desktop_key:
            require_desktop(request)
        job = jobs.get(request.match_info["job_id"])
        if (job is None or job.source != SOURCE
                or (not desktop_key and "folder_identity" in job.options.get("code_question", {}))):
            raise WorkflowError(ErrorCode.JOB_NOT_FOUND, "Job not found.")
        return web.json_response({
            "id": job.id, "status": job.status, "result": job.result,
            "tool_activity": tool_activity(
                jobs.tool_activity_events(job.id), active=job.status in {"queued", "running"},
            ),
            "error": SAFE_MESSAGES[normalize_error_code(job.error_code)] if job.error_code else None,
        })

    app.router.add_get("/desktop/sucode/models", models)
    app.router.add_get("/desktop/sucode/workspace", workspace_root)
    app.router.add_post("/desktop/sucode/workspace", validate_workspace)
    app.router.add_post("/desktop/sucode/selection", select_folder)
    app.router.add_post("/desktop/sucode/jobs", submit)
    app.router.add_get("/desktop/sucode/jobs/{job_id}", get_job)
