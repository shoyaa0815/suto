import errno
import os
import signal
import subprocess

from application import launcher


class Process:
    def __init__(self, pid, status=None):
        self.pid = pid
        self.status = status
        self.waited = False

    def poll(self):
        return self.status

    def wait(self, *, timeout=None):
        self.waited = True
        if self.status is None:
            raise subprocess.TimeoutExpired("child", timeout)
        return self.status


def test_closing_desktop_leaves_services_running_until_interrupt(monkeypatch, capsys):
    monkeypatch.delenv("SUTO_DESKTOP_NATIVE", raising=False)
    api, worker, desktop = Process(11), Process(12), Process(13, 0)
    launched = iter([desktop, api, worker])
    commands = []
    signals = []
    api_pipe = None

    def spawn(command, **options):
        nonlocal api_pipe
        assert options["stdin"] == subprocess.DEVNULL and options["start_new_session"]
        if command[-1] == "api":
            (fd,) = options["pass_fds"]
            assert options["env"][launcher.API_INIT_FD] == str(fd)
            api_pipe = os.dup(fd)
        commands.append(command)
        return next(launched)

    def observe_open_services(_seconds):
        nonlocal api_pipe
        if api_pipe is not None:
            assert [command[-1] for command in commands] == [str(launcher.DESKTOP_BINARY), "api"]
            os.close(api_pipe)
            api_pipe = None
            return
        assert api.poll() is None and worker.poll() is None
        assert not signals
        signal.raise_signal(signal.SIGINT)

    def signal_process(pid, signum):
        signals.append((pid, signum))
        {11: api, 12: worker}[pid].status = 0

    monkeypatch.setattr(launcher.subprocess, "Popen", spawn)
    monkeypatch.setattr(launcher.time, "sleep", observe_open_services)
    monkeypatch.setattr(launcher.os, "killpg", signal_process)
    previous = signal.getsignal(signal.SIGINT)

    assert launcher.run() == 0
    assert [command[-1] for command in commands] == [str(launcher.DESKTOP_BINARY), "api", "worker"]
    assert "Desktop closed." in capsys.readouterr().out
    assert signals == [(11, signal.SIGTERM), (12, signal.SIGTERM)]
    assert api.waited and worker.waited and not desktop.waited
    assert signal.getsignal(signal.SIGINT) is previous


def test_startup_failures_do_not_prevent_other_children_from_running(monkeypatch, capsys):
    monkeypatch.delenv("SUTO_DESKTOP_NATIVE", raising=False)
    commands = []

    def spawn(command, **_options):
        commands.append(command[-1])
        if command[-1] == "api":
            return Process(11, 1)
        if command[-1] == "worker":
            raise OSError(errno.EAGAIN, "resource unavailable")
        return Process(13, 0)

    monkeypatch.setattr(launcher.subprocess, "Popen", spawn)

    assert launcher.run() == 1
    assert commands == [str(launcher.DESKTOP_BINARY), "api", "worker"]
    result = capsys.readouterr()
    assert "API stopped unexpectedly (exit 1)." in result.err
    assert "Worker could not start (resource unavailable)." in result.err
    assert "Desktop closed." in result.out


def test_stalled_child_is_killed_after_grace_period(monkeypatch):
    child = Process(11)
    signals = []

    def signal_process(pid, signum):
        signals.append((pid, signum))
        if signum == signal.SIGKILL:
            child.status = -signal.SIGKILL

    monkeypatch.setattr(launcher.os, "killpg", signal_process)

    launcher._stop_processes({"Worker": child})

    assert signals == [(11, signal.SIGTERM), (11, signal.SIGKILL)]
    assert child.waited


def test_native_preview_uses_same_launcher_key_and_shutdown(monkeypatch):
    desktop, api, worker = Process(21), Process(22), Process(23)
    calls = []

    def spawn(command, **options):
        calls.append((command, options))
        return {str(launcher.NATIVE_DESKTOP_BINARY): desktop, "api": api, "worker": worker}[command[-1]]

    def signal_process(pid, signum):
        assert signum == signal.SIGTERM
        {21: desktop, 22: api, 23: worker}[pid].status = 0

    monkeypatch.setenv("SUTO_DESKTOP_NATIVE", "1")
    monkeypatch.delenv(launcher.DESKTOP_KEY, raising=False)
    monkeypatch.setattr(launcher.subprocess, "Popen", spawn)
    monkeypatch.setattr(launcher.os, "killpg", signal_process)
    monkeypatch.setattr(launcher.time, "sleep", lambda _: signal.raise_signal(signal.SIGINT))

    assert launcher.run() == 0
    assert [command[-1] for command, _ in calls] == [str(launcher.NATIVE_DESKTOP_BINARY), "api", "worker"]
    key = calls[0][1]["env"][launcher.DESKTOP_KEY]
    assert len(key) == 64 and calls[1][1]["env"][launcher.DESKTOP_KEY] == key
    assert "env" not in calls[2][1]
    assert all(process.waited for process in (desktop, api, worker))
