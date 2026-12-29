from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from application import setup_local
from application.runtime_configuration import RuntimeSettings
from interfaces.api import desktop


async def test_setup_creates_searxng_once_and_reuses_running_instance(tmp_path, monkeypatch):
    config = tmp_path / "searxng" / "settings.yml"
    container_id = "a" * 64
    check = AsyncMock(side_effect=[TimeoutError, TimeoutError, None, None])
    docker = AsyncMock(side_effect=[
        "",
        f'{container_id} searxng/searxng:latest false default '
        '{"8080/tcp":[{"HostIp":"127.0.0.1","HostPort":"8080"}]}',
        container_id,
    ])
    create = Mock()
    monkeypatch.setattr(setup_local, "SEARXNG_CONFIG", config)
    monkeypatch.setattr(setup_local, "check_searxng", check)
    monkeypatch.setattr(desktop, "check_searxng", check)
    monkeypatch.setattr(desktop, "_docker", docker)
    monkeypatch.setattr(setup_local.subprocess, "run", create)

    await setup_local.prepare_search()
    original_settings = config.read_text()
    await setup_local.prepare_search()

    create.assert_called_once()
    command = create.call_args.args[0]
    assert command[4] == "create"
    assert command[command.index("--pull") + 1] == "missing"
    assert command[command.index("--publish") + 1] == "127.0.0.1:8080:8080"
    assert config.read_text() == original_settings
    assert "json" in yaml.safe_load(original_settings)["search"]["formats"]
    assert [call.args[0] for call in docker.await_args_list] == ["ls", "inspect", "start"]


async def test_setup_keeps_existing_container_when_search_cannot_start(monkeypatch):
    check = AsyncMock(side_effect=TimeoutError)
    docker = AsyncMock(side_effect=["suto-searxng", "invalid container details"])
    create = Mock()
    monkeypatch.setattr(setup_local, "check_searxng", check)
    monkeypatch.setattr(desktop, "check_searxng", check)
    monkeypatch.setattr(desktop, "_docker", docker)
    monkeypatch.setattr(setup_local.subprocess, "run", create)

    with pytest.raises(RuntimeError, match="configure the local suto-searxng container"):
        await setup_local.prepare_search()

    create.assert_not_called()
    assert [call.args[0] for call in docker.await_args_list] == ["ls", "inspect"]


@pytest.mark.parametrize("installed", [True, False])
async def test_setup_pulls_only_missing_configured_model_and_closes_server(installed, monkeypatch):
    start = AsyncMock(return_value=["custom:latest"] if installed else [])
    models = AsyncMock(return_value=["custom:latest"])
    close = AsyncMock()
    pull = Mock()
    monkeypatch.setattr(desktop.DesktopSettings, "_start_ollama", start)
    monkeypatch.setattr(desktop.DesktopSettings, "_models", models)
    monkeypatch.setattr(desktop.DesktopSettings, "close", close)
    monkeypatch.setattr(setup_local.subprocess, "run", pull)

    await setup_local.prepare_model(RuntimeSettings(model="custom", base_url="http://localhost:11435"))

    if installed:
        pull.assert_not_called()
        models.assert_not_awaited()
    else:
        pull.assert_called_once()
        assert pull.call_args.args[0] == ["ollama", "pull", "--", "custom:latest"]
        assert pull.call_args.kwargs["env"]["OLLAMA_HOST"] == "127.0.0.1:11435"
        models.assert_awaited_once()
    close.assert_awaited_once()


def test_native_setup_rebuilds_an_existing_desktop_without_the_launcher(tmp_path, monkeypatch):
    binary = tmp_path / "suto-desktop"
    launcher_binary = tmp_path / "suto-launcher"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o700)
    monkeypatch.setenv("SUTO_DESKTOP_NATIVE", "1")
    monkeypatch.setattr("application.launcher.NATIVE_DESKTOP_BINARY", binary)
    monkeypatch.setattr(setup_local, "NATIVE_DESKTOP_BINARY", binary)
    monkeypatch.setattr(setup_local, "NATIVE_LAUNCHER_BINARY", launcher_binary)

    def build(_command, *, check):
        assert check
        launcher_binary.write_text("#!/bin/sh\n")
        launcher_binary.chmod(0o700)

    process = Mock(side_effect=build)
    monkeypatch.setattr(setup_local.subprocess, "run", process)
    setup_local.prepare_desktop()
    setup_local.prepare_desktop()
    process.assert_called_once_with(setup_local.NATIVE_DESKTOP_BUILD, check=True)
