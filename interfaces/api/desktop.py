"""Settings operations over trusted provider configuration."""

import asyncio
from contextlib import suppress
from dataclasses import dataclass
import json
import os
import re
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from application.runtime_configuration import RuntimeSettings
from tools.search.web import check_searxng


SEARXNG_CONTAINER = "suto-searxng"


@dataclass(frozen=True)
class SettingsError(Exception):
    message: str
    status: int = 503

    def response(self) -> web.Response:
        return web.json_response({"error": self.message}, status=self.status)


class DesktopSettings:
    def __init__(self, runtime: RuntimeSettings):
        self.runtime = runtime
        self._process: asyncio.subprocess.Process | None = None
        self._start_lock = asyncio.Lock()
        self._services_lock = asyncio.Lock()
        self._base_url = runtime.base_url.rstrip("/").removesuffix("/api/chat")
        url = urlsplit(self._base_url)
        self._can_start = (
            runtime.provider == "ollama" and url.scheme == "http" and not url.path
            and url.hostname in {"localhost", "127.0.0.1", "::1"}
        )
        self._bind = (
            f"{'[::1]' if url.hostname == '::1' else '127.0.0.1'}:{url.port or 80}"
            if self._can_start else ""
        )

    async def _ollama(self, path: str, *, model: str | None = None) -> dict:
        timeout = aiohttp.ClientTimeout(total=3)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.request(
                    "GET" if model is None else "POST", f"{self._base_url}/{path}",
                    json={"model": model} if model is not None else None,
                    allow_redirects=False,
                ) as response:
                    if response.status == 404 and model is not None:
                        raise SettingsError("This model is no longer installed. Refresh the model list.", 400)
                    if response.status != 200:
                        raise SettingsError("Ollama did not return a valid response.")
                    data = await response.json()
                    if isinstance(data, dict):
                        return data
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise SettingsError("Could not reach Ollama at the configured address.") from None
        raise SettingsError("Ollama did not return a valid response.")

    async def _models(self) -> list[str]:
        data = await self._ollama("api/tags")
        models = data.get("models")
        if not isinstance(models, list):
            raise SettingsError("Ollama did not return a model list.")
        return sorted({
            name for info in models if isinstance(info, dict)
            if isinstance(name := info.get("name"), str) and 0 < len(name) <= 256
        })

    async def model_supports_tools(self, model: str) -> bool:
        if self.runtime.provider != "ollama":
            raise SettingsError("Model selection is available for the Ollama provider.", 400)
        data = await self._ollama("api/show", model=model)
        capabilities = data.get("capabilities")
        if not isinstance(capabilities, list):
            # Older Ollama releases do not return capabilities.
            return True
        if "completion" not in capabilities:
            raise SettingsError("This model does not support chat. Select a completion model.", 400)
        return "tools" in capabilities

    def _catalog(self, models: list[str], error: str | None = None) -> dict:
        return {
            "provider": self.runtime.provider,
            "default_model": self.runtime.model,
            "can_start": self._can_start,
            "models": models,
            "error": error,
        }

    async def _model_catalog(self) -> dict:
        if self.runtime.provider != "ollama":
            return self._catalog([])
        try:
            return self._catalog(await self._models())
        except SettingsError as error:
            return self._catalog([], error.message)

    async def models(self, request: web.Request) -> web.Response:
        return web.json_response(await self._model_catalog())

    async def _start_ollama(self) -> list[str]:
        if not self._can_start:
            raise SettingsError("Set the runtime to a local HTTP Ollama server to start it here.", 400)
        async with self._start_lock:
            try:
                return await self._models()
            except SettingsError:
                if self._process is None or self._process.returncode is not None:
                    try:
                        self._process = await asyncio.create_subprocess_exec(
                            "ollama", "serve", env={**os.environ, "OLLAMA_HOST": self._bind},
                            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                            stderr=asyncio.subprocess.DEVNULL,
                        )
                    except FileNotFoundError:
                        raise SettingsError("Ollama is missing from PATH. Install Ollama first.") from None
                    except OSError:
                        raise SettingsError("Could not start the Ollama process.") from None

                deadline = asyncio.get_running_loop().time() + 12
                while True:
                    try:
                        return await self._models()
                    except SettingsError:
                        if self._process.returncode is not None:
                            raise SettingsError("Ollama exited before it was ready. Check the configured port.") from None
                        if asyncio.get_running_loop().time() >= deadline:
                            raise SettingsError("Ollama is still starting. Try Run again shortly.") from None
                        await asyncio.sleep(0.25)

    async def start_ollama(self, request: web.Request) -> web.Response:
        try:
            return web.json_response(self._catalog(await self._start_ollama()))
        except SettingsError as error:
            return error.response()

    async def _start_models(self) -> dict:
        if self._can_start:
            try:
                return self._catalog(await self._start_ollama())
            except SettingsError as error:
                return self._catalog([], error.message)
        return await self._model_catalog()

    async def start_services(self, request: web.Request) -> web.Response:
        async with self._services_lock:
            catalog, search_error = await asyncio.gather(self._start_models(), _start_search())
        return web.json_response({"catalog": catalog, "search_error": search_error})

    async def close(self, app: web.Application | None = None) -> None:
        process = self._process
        if process is None or process.returncode is not None:
            return
        try:
            process.terminate()
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(process.wait(), timeout=3)
        except TimeoutError:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()


async def search_status(request: web.Request) -> web.Response:
    try:
        await check_searxng()
    except (aiohttp.ClientError, TimeoutError, ValueError):
        return SettingsError(
            "SearXNG is unavailable. Check localhost:8080 and enable JSON output."
        ).response()
    return web.json_response({"status": "ok"})


async def _docker(*args: str) -> str:
    process = await asyncio.create_subprocess_exec(
        "docker", "--host", "unix:///var/run/docker.sock", "container", *args,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), timeout=5)
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    if process.returncode != 0:
        raise OSError("Could not access the local SearXNG container")
    return output.decode().strip()


async def _start_search(*, ready_timeout: float = 6) -> str | None:
    try:
        await check_searxng()
        return None
    except (aiohttp.ClientError, TimeoutError, ValueError):
        pass

    try:
        details = await _docker(
            "inspect", "--format",
            "{{.Id}} {{.Config.Image}} {{.HostConfig.Privileged}} {{.HostConfig.NetworkMode}} "
            "{{json .HostConfig.PortBindings}}", SEARXNG_CONTAINER,
        )
        container_id, image, privileged, network_mode, ports = details.split(" ", 4)
        if (
            not re.fullmatch(r"[0-9a-f]{64}", container_id)
            or image not in {"searxng/searxng:latest", "docker.io/searxng/searxng:latest"}
            or privileged != "false" or network_mode not in {"default", "bridge"}
            or json.loads(ports) != {"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8080"}]}
        ):
            return "SearXNG needs a local suto-searxng container bound to 127.0.0.1:8080."
        await _docker("start", container_id)
    except (OSError, TimeoutError, ValueError):
        return "Start SearXNG on localhost:8080 or configure the local suto-searxng container."

    try:
        async with asyncio.timeout(ready_timeout):
            while True:
                try:
                    await check_searxng()
                    return None
                except (aiohttp.ClientError, ValueError):
                    await asyncio.sleep(0.25)
    except TimeoutError:
        return "SearXNG started but its JSON search did not respond. Try Run again shortly."
