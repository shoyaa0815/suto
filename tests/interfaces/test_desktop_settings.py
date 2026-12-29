"""Desktop routes connect the installed model and the native web search tool."""

from dataclasses import replace
from unittest.mock import AsyncMock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from ai import config
from application.runtime_configuration import RuntimeSettings
from interfaces.api.desktop import DesktopSettings
from interfaces.api.server import STATE, create_app
from mcp_integration import MCPConfig
from tools.search import web as search_web


HEADERS = {"X-Suto-Request": "1"}


async def test_selected_model_and_searxng_reach_real_executor(tmp_path, monkeypatch):
    chats = []
    queries = []

    async def tags(request):
        return web.json_response({"models": [{"name": "selected:9b"}, {"name": "text-only:1b"}]})

    async def show(request):
        model = (await request.json())["model"]
        if model not in {"selected:9b", "text-only:1b"}:
            raise web.HTTPNotFound()
        capabilities = ["completion", "tools"] if model == "selected:9b" else ["completion"]
        return web.json_response({"capabilities": capabilities})

    async def chat(request):
        body = await request.json()
        chats.append(body)
        if len(chats) == 1:
            message = {"content": "", "tool_calls": [{
                "function": {"name": "search_web", "arguments": {"query": "example facts"}},
            }]}
        else:
            message = {"content": "Verified answer from the selected model."}
        return web.json_response({"message": {"role": "assistant", **message}, "done_reason": "stop"})

    async def search(request):
        assert request.query["format"] == "json"
        queries.append(request.query["q"])
        return web.json_response({"results": [{
            "title": "An example source", "url": "https://example.org", "content": "Verified example facts",
        }]})

    providers = web.Application()
    providers.add_routes([
        web.get("/api/tags", tags), web.post("/api/show", show),
        web.post("/api/chat", chat), web.get("/search", search),
    ])
    async with TestServer(providers) as backend:
        base_url = str(backend.make_url("/")).rstrip("/")
        runtime = replace(RuntimeSettings(), base_url=base_url)
        monkeypatch.setattr("interfaces.api.server.load_runtime_settings", lambda: runtime)
        monkeypatch.setattr(config, "AI_PROVIDER", "ollama")
        monkeypatch.setattr(config, "AI_BASE_URL", base_url)
        monkeypatch.setattr("ai.response.detect_language_code", lambda text: "en")
        monkeypatch.setattr("ai.executor.load_mcp_config", MCPConfig)
        monkeypatch.setattr(search_web, "SEARXNG_URL", f"{base_url}/search")
        monkeypatch.setattr(search_web, "_cache", {})
        monkeypatch.setattr(search_web, "_last_call_time", 0)
        monkeypatch.setattr(search_web, "fetch_url", AsyncMock(return_value=""))
        app = create_app(database_path=tmp_path / "suto.db")

        async with TestClient(TestServer(app)) as client:
            catalog = await (await client.get("/desktop/models")).json()
            assert catalog["models"] == ["selected:9b", "text-only:1b"]
            assert await (await client.post("/desktop/search/test", json={}, headers=HEADERS)).json() == {
                "status": "ok",
            }
            assert (await client.post("/desktop/search/test", json={})).status == 403
            assert (await client.post("/desktop/search/test", json={}, headers={
                **HEADERS, "Origin": "https://example.org",
            })).status == 403

            async def run(model, web_search, session_id=None, **fields):
                return await client.post("/runs", json={
                    "message": "Find example facts.", "model": model,
                    "web_search": web_search, "session_id": session_id, **fields,
                }, headers=HEADERS)

            assert (await run("unknown:9b", False)).status == 400
            assert (await run("text-only:1b", True)).status == 400
            assert (await run("selected:9b", True, web_tools=["agent.delegate"])).status == 400
            assert (await run("selected:9b", True, tools=["agent.delegate"])).status == 400
            assert not app[STATE]["runs"]
            assert not chats

            response = await run("selected:9b", True, tools=["search_web"])
            assert response.status == 202
            first = await response.json()
            await app[STATE]["runs"][first["run_id"]].task
            path = f"/runs/{first['run_id']}"
            result = await (await client.get(path)).json()
            assert result["status"] == "completed"
            assert result["result"]["final_text"] == "Verified answer from the selected model."
            assert [call["model"] for call in chats] == ["selected:9b", "selected:9b"]
            assert {
                tool["function"]["name"] for tool in chats[0]["tools"]
            } == {"search_web"}
            assert "Verified example facts" in chats[1]["messages"][-1]["content"]
            assert queries == ["SearXNG", "example facts"]

            response = await run("selected:9b", True, first["session_id"], tools=[])
            assert response.status == 202
            second = await response.json()
            await app[STATE]["runs"][second["run_id"]].task
            assert "tools" not in chats[-1]
            assert [msg["role"] for msg in chats[-1]["messages"]].count("user") == 2

            response = await run("text-only:1b", True, web_tools=[])
            assert response.status == 202
            third = await response.json()
            await app[STATE]["runs"][third["run_id"]].task
            assert chats[-1]["model"] == "text-only:1b"
            assert "tools" not in chats[-1]

            response = await run("selected:9b", True, tools=["get_current_datetime"])
            assert response.status == 202
            fourth = await response.json()
            await app[STATE]["runs"][fourth["run_id"]].task
            assert [tool["function"]["name"] for tool in chats[-1]["tools"]] == ["get_current_datetime"]


async def test_run_server_waits_for_catalog_and_only_starts_once(tmp_path, monkeypatch):
    starts = []
    online = False
    search_online = False
    docker_calls = []
    container_id = "a" * 64

    async def check_search():
        if not search_online:
            raise TimeoutError

    async def docker(*args):
        nonlocal search_online
        docker_calls.append(args)
        if args[0] == "inspect":
            assert args[-1] == "suto-searxng"
            return (
                f"{container_id} searxng/searxng:latest false default "
                '{"8080/tcp":[{"HostIp":"127.0.0.1","HostPort":"8080"}]}'
            )
        assert args == ("start", container_id)
        search_online = True
        return container_id

    async def tags(request):
        if not online:
            raise web.HTTPServiceUnavailable()
        return web.json_response({"models": [{"name": "installed:9b"}]})

    class Process:
        returncode = None

        def terminate(self):
            self.returncode = 0

        async def wait(self):
            return self.returncode

    process = Process()

    async def spawn(*command, **options):
        nonlocal online
        starts.append((command, options["env"]["OLLAMA_HOST"]))
        online = True
        return process

    provider = web.Application()
    provider.router.add_get("/api/tags", tags)
    async with TestServer(provider) as backend:
        runtime = replace(RuntimeSettings(), base_url=str(backend.make_url("/api/chat")))
        monkeypatch.setattr("interfaces.api.server.load_runtime_settings", lambda: runtime)
        monkeypatch.setattr("interfaces.api.desktop.asyncio.create_subprocess_exec", spawn)
        monkeypatch.setattr("interfaces.api.desktop.check_searxng", check_search)
        monkeypatch.setattr("interfaces.api.desktop._docker", docker)
        app = create_app(database_path=tmp_path / "suto.db")
        async with TestClient(TestServer(app)) as client:
            catalog = await (await client.get("/desktop/models")).json()
            assert catalog["can_start"]
            assert catalog["error"]
            for _ in range(2):
                response = await client.post("/desktop/start", json={}, headers=HEADERS)
                assert response.status == 200
                status = await response.json()
                assert status["catalog"]["models"] == ["installed:9b"]
                assert status["search_error"] is None
            assert starts == [(("ollama", "serve"), f"127.0.0.1:{backend.port}")]
            assert [args[0] for args in docker_calls] == ["inspect", "start"]
        assert process.returncode == 0


async def test_start_reports_unsafe_search_binding_without_blocking_model(tmp_path, monkeypatch):
    async def check_search():
        raise TimeoutError

    async def start_ollama(self):
        return ["installed:9b"]

    async def docker(*args):
        assert args[0] == "inspect"
        return (
            f"{'a' * 64} searxng/searxng:latest false default "
            '{"8080/tcp":[{"HostIp":"0.0.0.0","HostPort":"8080"}]}'
        )

    runtime = replace(RuntimeSettings(), provider="openai", model="configured-model")
    monkeypatch.setattr("interfaces.api.server.load_runtime_settings", lambda: runtime)
    monkeypatch.setattr("interfaces.api.desktop.check_searxng", check_search)
    monkeypatch.setattr("interfaces.api.desktop._docker", docker)
    monkeypatch.setattr(DesktopSettings, "_start_ollama", start_ollama)
    async with TestClient(TestServer(create_app(database_path=tmp_path / "suto.db"))) as client:
        assert (await client.post("/desktop/start", json={})).status == 403
        response = await client.post("/desktop/start", json={}, headers=HEADERS)
        assert response.status == 200
        status = await response.json()
        assert status["catalog"]["default_model"] == "configured-model"
        assert status["catalog"]["error"] is None
        assert status["local_catalog"]["models"] == ["installed:9b"]
        assert "bound to 127.0.0.1:8080" in status["search_error"]
