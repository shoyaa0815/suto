"""Prepare local Suto dependencies without replacing existing services."""

import asyncio
import os
import secrets
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

import aiohttp
from dotenv import load_dotenv

from application.launcher import (
    NATIVE_DESKTOP_BINARY,
    NATIVE_DESKTOP_BUILD,
    NATIVE_LAUNCHER_BINARY,
    PROJECT_ROOT,
    desktop_binary,
)
from application.runtime_configuration import RuntimeSettings, load_runtime_settings
from tools.search.web import check_searxng


SEARXNG_CONFIG = Path("data/searxng/settings.yml")


def prepare_desktop() -> None:
    binary = desktop_binary()
    native = binary == NATIVE_DESKTOP_BINARY
    binaries = (binary, NATIVE_LAUNCHER_BINARY) if native else (binary,)
    if all(path.is_file() and os.access(path, os.X_OK) for path in binaries):
        print("Using the existing Suto Desktop build.", flush=True)
        return

    if native:
        subprocess.run(NATIVE_DESKTOP_BUILD, check=True)
    else:
        lock = Path("desktop/package-lock.json")
        installed_lock = Path("desktop/node_modules/.package-lock.json")
        if (
            not Path("desktop/node_modules/.bin/tauri").is_file()
            or not installed_lock.is_file()
            or installed_lock.stat().st_mtime_ns < lock.stat().st_mtime_ns
        ):
            subprocess.run(["npm", "ci", "--prefix", "desktop"], check=True)
        subprocess.run(["npm", "run", "desktop:build", "--prefix", "desktop"], check=True)
    for path in binaries:
        if not path.is_file() or not os.access(path, os.X_OK):
            raise RuntimeError(f"The desktop build did not create an executable {path.name}.")


async def prepare_model(runtime: RuntimeSettings) -> None:
    from interfaces.api.desktop import DesktopSettings, SettingsError

    desktop = DesktopSettings(runtime)
    if not desktop._can_start:
        print("Using the externally managed model provider from runtime settings.", flush=True)
        return

    model = runtime.model
    if ":" not in model.rsplit("/", 1)[-1]:
        model += ":latest"
    try:
        models = await desktop._start_ollama()
        if runtime.model in models or model in models:
            print("Using the installed Ollama model.", flush=True)
            return
        print("Downloading the configured Ollama model.", flush=True)
        subprocess.run(
            ["ollama", "pull", "--", model], check=True,
            env={**os.environ, "OLLAMA_HOST": desktop._bind},
        )
        models = await desktop._models()
        if runtime.model not in models and model not in models:
            raise RuntimeError("The configured model is still missing from Ollama's catalog.")
    except SettingsError as error:
        raise RuntimeError(error.message) from None
    finally:
        await desktop.close()


def ensure_search_config() -> None:
    if SEARXNG_CONFIG.exists():
        return
    SEARXNG_CONFIG.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=SEARXNG_CONFIG.parent) as config:
        config.write(
            "use_default_settings: true\n"
            "server:\n"
            f"  secret_key: '{secrets.token_hex(32)}'\n"
            "  limiter: false\n"
            "search:\n"
            "  formats: [html, json]\n"
        )
        config.flush()
        # SearXNG runs as a container user. The host directory protects the key.
        os.fchmod(config.fileno(), 0o644)
        try:
            os.link(config.name, SEARXNG_CONFIG)
        except FileExistsError:
            pass


async def prepare_search() -> None:
    from interfaces.api.desktop import SEARXNG_CONTAINER, _docker, _start_search

    try:
        await check_searxng()
    except (aiohttp.ClientError, TimeoutError, ValueError):
        pass
    else:
        print("Using the running SearXNG instance.", flush=True)
        return

    try:
        existing = await _docker(
            "ls", "--all", "--filter", f"name=^/{SEARXNG_CONTAINER}$", "--format", "{{.Names}}",
        )
    except (OSError, TimeoutError):
        raise RuntimeError("SearXNG needs access to the local Docker daemon or a running JSON search endpoint.") from None

    if not existing:
        print("Creating the local SearXNG container.", flush=True)
        ensure_search_config()
        subprocess.run([
            "docker", "--host", "unix:///var/run/docker.sock", "container", "create",
            "--name", SEARXNG_CONTAINER, "--pull", "missing",
            "--publish", "127.0.0.1:8080:8080",
            "--env", "SEARXNG_SETTINGS_PATH=/suto-settings.yml",
            "--mount", f"type=bind,source={SEARXNG_CONFIG.resolve()},target=/suto-settings.yml,readonly",
            "searxng/searxng:latest",
        ], check=True)

    error = await _start_search(ready_timeout=45)
    if error is not None:
        raise RuntimeError(error)
    print("SearXNG is ready.", flush=True)


def main() -> int:
    load_dotenv(Path(".env").resolve())
    try:
        runtime = load_runtime_settings()
        prepare_desktop()
        asyncio.run(prepare_search())
        asyncio.run(prepare_model(runtime))
    except (RuntimeError, ValueError) as error:
        print(error, file=sys.stderr)
    except subprocess.CalledProcessError as error:
        print(f"{error.cmd[0]} exited with status {error.returncode}. Fix the error above and rerun setup.", file=sys.stderr)
    except OSError as error:
        print(f"Setup could not access a required command or file ({error.strerror}).", file=sys.stderr)
    else:
        command = (
            NATIVE_LAUNCHER_BINARY.relative_to(PROJECT_ROOT)
            if desktop_binary() == NATIVE_DESKTOP_BINARY else "venv/bin/python main.py"
        )
        print(f"Setup complete. Start Suto with {command}.")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
