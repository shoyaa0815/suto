"""SuCode's Desktop bridge, durable job scope, and real executor with a fake model."""

import asyncio
import pytest
from aiohttp.test_utils import TestClient, TestServer

from ai.providers.factory import build_provider, job_ollama_url, selected_ollama_model
from application.runtime_configuration import RuntimeSettings
from interfaces.api.desktop import DesktopSettings, SettingsError
from llm.types import ModelResponse, ToolCall
from tests.interfaces.test_api import HEADERS, Model
from tests.interfaces.test_runtime_api import attempt_finished, make_app, running_worker


BASE = "/desktop/sucode"
TOOLS = ["search_workspace", "read_workspace_file"]


@pytest.fixture
def ollama(monkeypatch):
    async def request(self, path, *, model=None):
        if path == "api/tags":
            return {"models": [{"name": name} for name in ("code:3b", "plain:3b", "legacy:3b")]}
        return {
            "code:3b": {"capabilities": ["completion", "tools", "thinking"]},
            "plain:3b": {"capabilities": ["completion"]},
            "legacy:3b": {},
        }[model]

    monkeypatch.setattr(DesktopSettings, "_ollama", request)
    def chat_runtime():
        return RuntimeSettings(provider="openai-compatible", base_url="http://chat.invalid/v1")

    monkeypatch.setattr("interfaces.api.server.load_runtime_settings", chat_runtime)
    monkeypatch.setattr("workflows.runtime.runner.load_runtime_settings", chat_runtime)
    monkeypatch.setattr("ai.config.AI_PROVIDER", "openai-compatible")
    monkeypatch.setattr("ai.config.AI_BASE_URL", "http://chat.invalid/v1")


async def submit(client, workspace, **overrides):
    return await client.post(f"{BASE}/jobs", headers=HEADERS, json={
        "workspace": str(workspace), "message": "Where is the submit handler?",
        "model": "code:3b", "tools": TOOLS, **overrides,
    })


@pytest.mark.parametrize("answer", [
    "Submit is in ui.ts:2+. Other guesses: ui.ts:L3 and escape.ts:1.",
    "Submit is in the source file. Other guesses: ui.ts:3 and escape.ts:1.",
])
async def test_worker_result_returns_through_desktop_contract(tmp_path, monkeypatch, ollama, answer):
    project = tmp_path / "project"
    project.mkdir()
    (project / "ui.ts").write_text("before\nexport function submit() {}\nafter\n")
    (project / ".env").write_text("submit hidden-marker")
    (project / "escape.ts").symlink_to(tmp_path / "outside.ts")
    (tmp_path / "outside.ts").write_text("submit outside-marker")
    model = Model(
        ModelResponse(None, [
            ToolCall("search_workspace", {"query": "submit"}),
            ToolCall("read_workspace_file", {"path": "ui.ts", "start_line": 2, "end_line": 2}),
        ]),
        ModelResponse(answer),
    )

    def model_factory():
        assert selected_ollama_model.get() == "code:3b"
        assert job_ollama_url.get() == RuntimeSettings().base_url
        provider = build_provider()
        assert provider.name == "ollama" and provider.model == "code:3b"
        return model

    app, store = make_app(tmp_path, monkeypatch, model_factory)
    store.heartbeat("running")
    async with TestClient(TestServer(app)) as client:
        catalog = await (await client.get(f"{BASE}/models")).json()
        assert catalog["models"] == ["code:3b"]
        chat = await (await client.get("/desktop/models")).json()
        assert chat["provider"] == "openai-compatible" and chat["models"] == []
        root = await client.get(f"{BASE}/workspace")
        assert root.status == 200
        assert await root.json() == {"workspace": str(tmp_path)}
        response = await client.post(f"{BASE}/workspace", json={"workspace": str(project)}, headers=HEADERS)
        assert await response.json() == {"workspace": str(project)}
        response = await submit(client, project)
        assert response.status == 202
        queued = await response.json()
        assert queued["status"] == "queued"
        job_id = queued["id"]
        stored = store.get_job(job_id)
        assert not stored.allow_write and not stored.allow_command
        assert stored.workspace == str(project)
        assert stored.options["code_question"] == {"model": "code:3b", "tools": TOOLS, "think": True}
        async with running_worker(store) as attempts:
            await attempt_finished(attempts, job_id)
        job = await (await client.get(f"{BASE}/jobs/{job_id}")).json()
        assert job["status"] == "completed"
        assert "ui.ts:2" in job["result"]
        assert "ui.ts:2+" not in job["result"]
        assert "ui.ts:L3" not in job["result"] and "escape.ts:1" not in job["result"]
        assert store.get_job(job_id).result == job["result"]

    for request in model.requests:
        assert request.generation_options["think"] is True
        assert {tool["function"]["name"] for tool in request.available_tools} == set(TOOLS)
    observations = [message["content"] for message in model.requests[1].messages if message["role"] == "tool"]
    assert len(observations) == 2
    assert "ui.ts:2: export function submit() {}" in observations[0]
    assert "[workspace file: ui.ts]\n2: export function submit() {}" in observations[1]
    assert all(marker not in str(observations) for marker in ("before", "after", "outside-marker", "hidden-marker"))


async def test_job_tool_activity_updates_while_worker_is_reading(tmp_path, monkeypatch, ollama):
    from ai.tooling import assembly

    (tmp_path / "ui.ts").write_text("export function submit() {}\n")
    started = asyncio.Event()
    release = asyncio.Event()
    build_workspace_tools = assembly.build_workspace_tools

    def build_tools(*args):
        tools = build_workspace_tools(*args)
        read = tools["read_workspace_file"]

        async def paused_read(**kwargs):
            started.set()
            await release.wait()
            return read(**kwargs)

        tools["read_workspace_file"] = paused_read
        return tools

    monkeypatch.setattr(assembly, "build_workspace_tools", build_tools)
    model = Model(
        ModelResponse(None, [ToolCall("read_workspace_file", {"path": "ui.ts", "start_line": 1, "end_line": 1})]),
        ModelResponse("Submit is in ui.ts:1."),
    )
    app, store = make_app(tmp_path, monkeypatch, lambda: model)
    store.heartbeat("running")
    async with TestClient(TestServer(app)) as client, running_worker(store) as attempts:
        response = await submit(client, tmp_path, tools=["read_workspace_file"])
        assert response.status == 202
        job_id = (await response.json())["id"]
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            job = await (await client.get(f"{BASE}/jobs/{job_id}")).json()
            assert job["status"] == "running"
            activity, = job["tool_activity"]
            assert activity == {"id": activity["id"], "name": "read_workspace_file", "status": "running"}
        finally:
            release.set()
        await attempt_finished(attempts, job_id)
        job = await (await client.get(f"{BASE}/jobs/{job_id}")).json()
        assert job["tool_activity"] == [{**activity, "status": "completed"}]


@pytest.mark.parametrize(("call", "error_code"), [
    (ToolCall("list_workspace_files", {}), "WORKSPACE_PERMISSION_DENIED"),
    (ToolCall("read_workspace_file", {"path": "../outside.txt", "start_line": 1, "end_line": 1}),
     "SANDBOX_VIOLATION"),
    (ToolCall("read_workspace_file", {"path": ".env", "start_line": 1, "end_line": 1}),
     "SANDBOX_VIOLATION"),
    (ToolCall("read_workspace_file", {"path": "link.txt", "start_line": 1, "end_line": 1}),
     "SANDBOX_VIOLATION"),
])
async def test_tool_and_path_permissions(tmp_path, monkeypatch, ollama, call, error_code):
    project = tmp_path / "project"
    project.mkdir()
    (project / ".env").write_text("project-secret-marker")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside-marker")
    (project / "link.txt").symlink_to(outside)
    model = Model(ModelResponse(None, [call]))
    app, store = make_app(tmp_path, monkeypatch, lambda: model)
    store.heartbeat("running")
    async with TestClient(TestServer(app)) as client:
        response = await submit(client, project, tools=["read_workspace_file"])
        assert response.status == 202
        job_id = (await response.json())["id"]
        async with running_worker(store) as attempts:
            await attempt_finished(attempts, job_id)
        job = store.get_job(job_id)
        assert job.status in {"blocked", "failed"}
        assert job.error_code == error_code
        assert not job.result
    assert len(model.requests) == 1


async def test_rejects_unavailable_model_workspace_and_worker(tmp_path, monkeypatch, ollama):
    app, store = make_app(tmp_path, monkeypatch)
    link = tmp_path / "outside"
    link.symlink_to(tmp_path.parent, target_is_directory=True)
    async with TestClient(TestServer(app)) as client:
        for path in (tmp_path.parent, link):
            response = await client.post(f"{BASE}/workspace", json={"workspace": str(path)}, headers=HEADERS)
            assert response.status == 403
            assert str(tmp_path) in (await response.json())["error"]
            assert (await submit(client, path)).status == 403
        for model in ("plain:3b", "legacy:3b", "unknown"):
            assert (await submit(client, tmp_path, model=model)).status == 400
        assert (await submit(client, tmp_path, tools=[])).status == 400
        assert (await submit(client, tmp_path)).status == 503

        async def offline(*args, **kwargs):
            raise SettingsError("Could not reach Ollama at the configured address.")

        monkeypatch.setattr(DesktopSettings, "_ollama", offline)
        assert (await client.get(f"{BASE}/models")).status == 503
        assert (await submit(client, tmp_path)).status == 503
        assert store.list_jobs() == []


async def test_worker_refuses_workspace_replaced_after_submission(tmp_path, monkeypatch, ollama):
    project = tmp_path / "project"
    project.mkdir()
    model = Model()
    app, store = make_app(tmp_path, monkeypatch, lambda: model)
    store.heartbeat("running")
    async with TestClient(TestServer(app)) as client:
        response = await submit(client, project)
        assert response.status == 202
        job_id = (await response.json())["id"]
        project.rmdir()
        project.symlink_to(tmp_path.parent, target_is_directory=True)
        async with running_worker(store) as attempts:
            await attempt_finished(attempts, job_id)
        result = await (await client.get(f"{BASE}/jobs/{job_id}")).json()
        assert result["status"] == "blocked"
        assert result["result"] is None
        assert store.get_job(job_id).error_code == "SANDBOX_VIOLATION"
        assert not model.requests


def test_list_and_read_stay_bounded(tmp_path):
    from capabilities.developer.workspace import build_workspace_tools
    from workflows.runtime.context import ExecutionContext

    for number in range(205):
        (tmp_path / f"f{number}.txt").touch()
    (tmp_path / "code.txt").write_text("\n".join(f"code line {line}" for line in range(1, 351)))
    context = ExecutionContext(job_id="test", workspace=tmp_path, code_evidence={})
    tools = build_workspace_tools(context)
    listing = tools["list_workspace_files"]().splitlines()
    assert len(listing) == 201
    assert listing[-1] == "[results truncated]"

    result = tools["read_workspace_file"]("code.txt", 5, 350)
    assert "5: code line 5\n" in result and "204: code line 204\n" in result
    assert "205: code line 205" not in result
    assert result.endswith("[results truncated]")
    assert set(context.code_evidence) == {("code.txt", line) for line in range(5, 205)}
    assert tools["read_workspace_file"]("missing.txt", 1, 5) == "The requested project path does not exist."


async def test_native_selection_authorizes_only_that_folder_for_new_jobs(tmp_path, monkeypatch, ollama):
    from dataclasses import replace

    from interfaces.api.server import create_app

    configured = tmp_path / "configured"
    project = tmp_path / "outside-configured"
    other = tmp_path / "other"
    protected = tmp_path / ".ssh"
    for folder in (configured, project, other, protected):
        folder.mkdir()
    (project / "ui.ts").write_text("export function submit() {}\n")
    model = Model(
        ModelResponse(None, [ToolCall("read_workspace_file", {"path": "ui.ts", "start_line": 1, "end_line": 1})]),
        ModelResponse("Submit is in ui.ts:1."),
    )
    monkeypatch.setattr("interfaces.api.server.load_runtime_settings",
                        lambda: replace(RuntimeSettings(), workspace=str(configured)))
    monkeypatch.setattr("workflows.runtime.runner.load_runtime_settings",
                        lambda: replace(RuntimeSettings(), workspace=str(configured)))
    key = "test-launcher-key"
    authenticated = {**HEADERS, "X-Suto-Desktop": key}
    monkeypatch.setattr("tests.interfaces.test_api.create_app",
                        lambda **kwargs: create_app(**kwargs, desktop_key=key))
    app, store = make_app(tmp_path, monkeypatch, lambda: model)
    store.heartbeat("running")

    async with TestClient(TestServer(app)) as client:
        selection_url = f"{BASE}/selection"
        response = await client.post(selection_url, json={"workspace": str(project)}, headers=HEADERS)
        assert response.status == 403
        response = await client.post(selection_url, json={"workspace": str(protected)}, headers=authenticated)
        assert response.status == 403

        async def send(path, headers=authenticated):
            return await client.post(
                f"{BASE}/jobs", headers=headers,
                json={"workspace": str(path), "message": "Where is Submit?", "model": "code:3b", "tools": TOOLS},
            )

        assert (await send(project)).status == 403
        response = await client.post(selection_url, json={"workspace": str(project)}, headers=authenticated)
        assert await response.json() == {"workspace": str(project)}
        assert (await send(project, HEADERS)).status == 403
        assert (await send(other)).status == 403
        response = await send(project)
        assert response.status == 202
        job_id = (await response.json())["id"]
        assert store.get_job(job_id).workspace == str(project)
        assert "folder_identity" in store.get_job(job_id).options["code_question"]

        job_url = f"{BASE}/jobs/{job_id}"
        for headers in (HEADERS, {**HEADERS, "X-Suto-Desktop": "wrong-key"}):
            assert (await client.get(job_url, headers=headers)).status == 403
        assert (await client.get(job_url, headers=authenticated)).status == 200

        generic_url = f"/jobs/{job_id}"
        assert (await client.get(generic_url)).status == 404
        assert (await client.get(f"{generic_url}/result")).status == 404
        assert (await client.post(f"{generic_url}/cancel", json={}, headers=HEADERS)).status == 404
        assert store.get_job(job_id).status == "queued"

        response = await client.post(selection_url, json={"workspace": str(other)}, headers=authenticated)
        assert response.status == 200
        assert (await send(project)).status == 403
        response = await client.post(selection_url, json={}, headers=authenticated)
        assert await response.json() == {"workspace": None}
        assert (await send(other)).status == 403

        # The original grant remains pinned to an accepted job, even after a
        # different folder is chosen and then cleared.
        async with running_worker(store) as attempts:
            await attempt_finished(attempts, job_id)
        response = await client.get(job_url, headers=authenticated)
        assert response.status == 200
        assert (await response.json())["result"] == "Submit is in ui.ts:1."
        assert store.get_job(job_id).result == "Submit is in ui.ts:1."
        assert len(model.requests) == 2

        response = await client.post("/jobs", json={"prompt": "Ordinary job", "workspace": str(configured)},
                                     headers=HEADERS)
        assert response.status == 202
        ordinary_id = (await response.json())["id"]
        response = await client.get("/jobs")
        assert [job["id"] for job in (await response.json())["jobs"]] == [ordinary_id]

    async with TestClient(TestServer(create_app(store=store))) as standalone:
        assert (await standalone.get(job_url)).status == 404
        assert (await standalone.get(f"/jobs/{job_id}/result")).status == 404


def test_granted_folder_replaced_at_same_path_cannot_be_read(tmp_path):
    from capabilities.developer.workspace import build_workspace_tools
    from workflows.runtime.code_question import desktop_workspace_identity
    from workflows.runtime.context import ExecutionContext

    selected = tmp_path / "selected"
    selected.mkdir()
    identity = desktop_workspace_identity(str(selected))
    context = ExecutionContext(
        job_id="test", workspace=selected, workspace_identity=identity, code_evidence={},
    )
    selected.rename(tmp_path / "previous")
    selected.mkdir()
    (selected / "unexpected.txt").write_text("different project")
    with pytest.raises(PermissionError) as failure:
        build_workspace_tools(context)["read_workspace_file"]("unexpected.txt", 1, 1)
    assert failure.value.error_code == "SANDBOX_VIOLATION"
    assert context.code_evidence == {}
