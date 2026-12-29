"""Own the local desktop, API, and worker processes for a launcher session."""

import os
import secrets
import select
import signal
import subprocess
import sys
import time
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DESKTOP_BINARY = PROJECT_ROOT / "desktop/src-tauri/target/release/suto-desktop"
NATIVE_DESKTOP_BINARY = PROJECT_ROOT / "desktop/native/target/release/suto-desktop"
NATIVE_LAUNCHER_BINARY = NATIVE_DESKTOP_BINARY.with_name("suto-launcher")
NATIVE_DESKTOP_BUILD = (
    "cargo", "build", "--locked", "--release", "--manifest-path", "desktop/native/Cargo.toml",
)
SHUTDOWN_TIMEOUT = 15
API_INIT_FD = "SUTO_INTERNAL_API_INIT_FD"
DESKTOP_KEY = "SUTO_INTERNAL_DESKTOP_KEY"


def desktop_binary() -> Path:
    if os.environ.get("SUTO_DESKTOP_NATIVE") == "1":
        return NATIVE_DESKTOP_BINARY
    return DESKTOP_BINARY


def _signal_group(process: subprocess.Popen, signum: signal.Signals) -> None:
    try:
        os.killpg(process.pid, signum)
    except ProcessLookupError:
        pass


def _stop_processes(processes: dict[str, subprocess.Popen]) -> None:
    active = [process for process in processes.values() if process.poll() is None]
    for process in active:
        _signal_group(process, signal.SIGTERM)

    deadline = time.monotonic() + SHUTDOWN_TIMEOUT
    for process in active:
        try:
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            _signal_group(process, signal.SIGKILL)
            process.wait()


def _start_process(processes, name, command, **options) -> bool:
    try:
        processes[name] = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, start_new_session=True, **options,
        )
    except OSError as error:
        print(f"{name} could not start ({error.strerror}).", file=sys.stderr, flush=True)
        if name == "Desktop" and not Path(command[0]).is_file():
            build = (
                " ".join(NATIVE_DESKTOP_BUILD) if Path(command[0]) == NATIVE_DESKTOP_BINARY
                else "npm ci --prefix desktop and npm run desktop:build --prefix desktop"
            )
            print(f"Build the desktop with {build}.", file=sys.stderr, flush=True)
        return False
    print(f"{name} process started.", flush=True)
    return True


def run() -> int:
    python = [sys.executable, "-u", str(PROJECT_ROOT / "main.py")]
    processes = {}
    stopping = False

    def request_stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    signals = (signal.SIGINT, signal.SIGTERM)
    previous_handlers = {signum: signal.signal(signum, request_stop) for signum in signals}
    init_read, init_write = os.pipe()
    try:
        desktop_env = {**os.environ, DESKTOP_KEY: secrets.token_hex(32)}
        failed = not _start_process(processes, "Desktop", [str(desktop_binary())], env=desktop_env)
        try:
            if not stopping:
                api_started = _start_process(
                    processes, "API", [*python, "api"], pass_fds=(init_write,),
                    env={**desktop_env, API_INIT_FD: str(init_write)},
                )
                failed |= not api_started
        finally:
            os.close(init_write)

        if processes and not stopping:
            print("Press Ctrl+C to stop services started by this launcher.", flush=True)
        worker_pending = True
        while (processes or worker_pending) and not stopping:
            # EOF means API initialization finished or the child failed before it could finish.
            if worker_pending and select.select([init_read], [], [], 0)[0]:
                worker_pending = False
                failed |= not _start_process(processes, "Worker", [*python, "worker"])
            for name, process in list(processes.items()):
                status = process.poll()
                if status is None:
                    continue
                del processes[name]
                if name == "Desktop" and status == 0:
                    print("Desktop closed.", flush=True)
                else:
                    failed = True
                    print(f"{name} stopped unexpectedly (exit {status}).", file=sys.stderr, flush=True)
            if processes:
                time.sleep(0.2)
    finally:
        os.close(init_read)
        try:
            _stop_processes(processes)
        finally:
            for signum, handler in previous_handlers.items():
                signal.signal(signum, handler)
    return int(failed)
