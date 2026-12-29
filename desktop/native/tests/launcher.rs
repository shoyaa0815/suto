#![cfg(target_os = "linux")]

use std::fs;
use std::io::{BufRead, BufReader};
use std::os::fd::AsRawFd;
use std::os::unix::fs::PermissionsExt;
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{self, Receiver};
use std::thread;
use std::time::{Duration, Instant};

const CHILD_SCRIPT: &str = r#"#!/usr/bin/env python3
import hashlib
import os
from pathlib import Path
import signal
import sys

key_name = 'SUTO_INTERNAL_DESKTOP_KEY'
fd_name = 'SUTO_INTERNAL_API_INIT_FD'
assert os.getsid(0) == os.getpid()
assert os.read(0, 1) == b''
try:
    inherited = os.readlink(f'/proc/self/fd/{os.environ["TEST_PARENT_FD"]}')
except FileNotFoundError:
    pass
else:
    assert inherited != str(Path.cwd() / 'parent-only')
if len(sys.argv) == 1:
    assert fd_name not in os.environ
    key = os.environ[key_name]
    assert len(bytes.fromhex(key)) == 32
    Path('desktop-digest').write_text(hashlib.sha256(key.encode()).hexdigest())
    sys.exit(0)

assert sys.argv[1] == '-u'
assert Path(sys.argv[2]) == Path.cwd() / 'main.py'
role = sys.argv[3]
if role == 'api':
    fd = int(os.environ[fd_name])
    assert os.get_inheritable(fd)
    digest = hashlib.sha256(os.environ[key_name].encode()).hexdigest()
    if Path('fail-api').exists():
        print('API exiting before initialization', flush=True)
        sys.exit(7)
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1})
    print(f'API waiting {os.getpid()}', flush=True)
    assert signal.sigwait({signal.SIGUSR1}) == signal.SIGUSR1
    assert digest == Path('desktop-digest').read_text()
    Path('api-initialized').touch()
    os.close(fd)
else:
    assert role == 'worker'
    assert key_name not in os.environ and fd_name not in os.environ
    if Path('fail-api').exists():
        print('Worker ran after API failure', flush=True)
        sys.exit(9)
    assert Path('api-initialized').exists()

def stop(*_):
    print(f'{role} received SIGTERM', flush=True)
    if role == 'worker' and Path('stall-worker').exists():
        return
    sys.exit(0)

signal.signal(signal.SIGTERM, stop)
print(f'{role} ready', flush=True)
while True:
    signal.pause()
"#;

struct Session {
    child: Child,
    lines: Receiver<String>,
}

impl Session {
    fn start(root: &Path) -> Self {
        let native = root.join("desktop/native");
        let target = native.join("target/debug");
        fs::create_dir_all(&target).unwrap();
        fs::write(native.join("Cargo.toml"), "").unwrap();
        let launcher = target.join("suto-launcher");
        fs::copy(env!("CARGO_BIN_EXE_suto-launcher"), &launcher).unwrap();
        fs::create_dir_all(root.join("venv/bin")).unwrap();
        fs::write(root.join("main.py"), "").unwrap();
        for path in [target.join("suto-desktop"), root.join("venv/bin/python")] {
            fs::write(&path, CHILD_SCRIPT).unwrap();
            fs::set_permissions(&path, fs::Permissions::from_mode(0o700)).unwrap();
        }
        let parent_file = fs::File::create(root.join("parent-only")).unwrap();
        let fd = parent_file.as_raw_fd();
        let mut command = Command::new(launcher);
        command
            .current_dir(&target)
            .env("SUTO_INTERNAL_DESKTOP_KEY", "stale")
            .env("SUTO_INTERNAL_API_INIT_FD", "stale")
            .env("TEST_PARENT_FD", fd.to_string())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        unsafe {
            command.pre_exec(move || {
                if libc::fcntl(fd, libc::F_SETFD, 0) == -1 {
                    return Err(std::io::Error::last_os_error());
                }
                Ok(())
            });
        }
        let mut child = command.spawn().unwrap();
        let stdout = child.stdout.take().unwrap();
        let (sender, lines) = mpsc::channel();
        thread::spawn(move || {
            for line in BufReader::new(stdout).lines().map_while(Result::ok) {
                if sender.send(line).is_err() {
                    break;
                }
            }
        });
        Self { child, lines }
    }

    fn read_until(&self, finished: impl Fn(&[String]) -> bool) -> Vec<String> {
        let mut seen = Vec::new();
        while !finished(&seen) {
            let line = self.lines.recv_timeout(Duration::from_secs(5));
            seen.push(line.unwrap_or_else(|error| panic!("{error}: {seen:?}")));
        }
        seen
    }

    fn signal(&self, signal: libc::c_int) {
        send_signal(self.child.id() as libc::pid_t, signal);
    }

    fn initialize_api(&self) {
        let seen = self.read_until(|lines| {
            lines.iter().any(|line| line.starts_with("API waiting "))
                && lines.iter().any(|line| line == "Desktop closed.")
        });
        assert!(!seen.iter().any(|line| line.contains("Worker")));
        let api_pid = seen
            .iter()
            .find_map(|line| line.strip_prefix("API waiting "))
            .unwrap();
        send_signal(api_pid.parse().unwrap(), libc::SIGUSR1);
        self.read_until(|lines| {
            lines.iter().any(|line| line == "api ready")
                && lines.iter().any(|line| line == "worker ready")
        });
    }

    fn finish(&mut self) -> (i32, Vec<String>, String) {
        use std::io::Read;

        let mut stdout = Vec::new();
        loop {
            match self.lines.recv_timeout(Duration::from_secs(20)) {
                Ok(line) => stdout.push(line),
                Err(mpsc::RecvTimeoutError::Disconnected) => break,
                Err(error) => panic!("launcher did not finish: {error}: {stdout:?}"),
            }
        }
        let status = self.child.wait().unwrap();
        let mut stderr = String::new();
        self.child
            .stderr
            .take()
            .unwrap()
            .read_to_string(&mut stderr)
            .unwrap();
        (status.code().unwrap(), stdout, stderr)
    }
}

impl Drop for Session {
    fn drop(&mut self) {
        if matches!(self.child.try_wait(), Ok(None)) {
            unsafe { libc::kill(self.child.id() as libc::pid_t, libc::SIGTERM) };
            let _ = self.child.wait();
        }
    }
}

fn send_signal(pid: libc::pid_t, signal: libc::c_int) {
    assert_eq!(unsafe { libc::kill(pid, signal) }, 0);
}

#[test]
fn desktop_close_leaves_services_running_and_interrupt_stops_them() {
    let root = tempfile::tempdir().unwrap();
    let mut session = Session::start(root.path());
    session.initialize_api();

    session.signal(libc::SIGINT);
    let (code, stdout, stderr) = session.finish();
    assert_eq!(code, 0, "{stderr}");
    assert!(stdout.iter().any(|line| line == "api received SIGTERM"));
    assert!(stdout.iter().any(|line| line == "worker received SIGTERM"));
    assert!(stderr.is_empty(), "{stderr}");
}

#[test]
fn interrupt_during_api_initialization_does_not_start_the_worker() {
    let root = tempfile::tempdir().unwrap();
    let mut session = Session::start(root.path());
    session.read_until(|lines| lines.iter().any(|line| line.starts_with("API waiting ")));

    session.signal(libc::SIGINT);
    let (code, stdout, stderr) = session.finish();
    assert_eq!(code, 0, "{stderr}");
    assert!(!stdout.iter().any(|line| line == "Worker process started."));
    assert!(!root.path().join("api-initialized").exists());
    assert!(stderr.is_empty(), "{stderr}");
}

#[test]
fn sigterm_kills_a_worker_that_stays_running_after_the_grace_period() {
    let root = tempfile::tempdir().unwrap();
    fs::write(root.path().join("stall-worker"), "").unwrap();
    let mut session = Session::start(root.path());
    session.initialize_api();

    let started = Instant::now();
    session.signal(libc::SIGTERM);
    let (code, stdout, stderr) = session.finish();
    assert_eq!(code, 0, "{stderr}");
    assert!(started.elapsed() >= Duration::from_secs(15));
    assert!(stdout.iter().any(|line| line == "api received SIGTERM"));
    assert!(stdout.iter().any(|line| line == "worker received SIGTERM"));
    assert!(stderr.is_empty(), "{stderr}");
}

#[test]
fn reports_child_failures_and_attempts_worker_after_api_exit() {
    let root = tempfile::tempdir().unwrap();
    fs::write(root.path().join("fail-api"), "").unwrap();
    let mut session = Session::start(root.path());
    let (code, stdout, stderr) = session.finish();
    assert_eq!(code, 1);
    assert!(stdout.iter().any(|line| line == "Desktop closed."));
    assert!(stdout
        .iter()
        .any(|line| line == "Worker ran after API failure"));
    assert!(
        stderr.contains("API stopped unexpectedly (exit 7)."),
        "{stderr}"
    );
    assert!(
        stderr.contains("Worker stopped unexpectedly (exit 9)."),
        "{stderr}"
    );
}
