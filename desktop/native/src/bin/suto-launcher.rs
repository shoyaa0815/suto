#[cfg(not(target_os = "linux"))]
fn main() -> std::process::ExitCode {
    eprintln!("The Suto Native Desktop launcher requires Linux.");
    std::process::ExitCode::FAILURE
}

#[cfg(target_os = "linux")]
fn main() -> std::process::ExitCode {
    match linux::run() {
        Ok(false) => std::process::ExitCode::SUCCESS,
        Ok(true) => std::process::ExitCode::FAILURE,
        Err(error) => {
            eprintln!("Suto launcher failed ({error}).");
            std::process::ExitCode::FAILURE
        }
    }
}

#[cfg(target_os = "linux")]
mod linux {
    use std::env;
    use std::fmt::Write as _;
    use std::fs;
    use std::io::{self, PipeReader};
    use std::os::fd::{AsRawFd, RawFd};
    use std::os::unix::process::{CommandExt, ExitStatusExt};
    use std::path::Path;
    use std::process::{Child, Command, Stdio};
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::thread;
    use std::time::{Duration, Instant};

    const DESKTOP_KEY: &str = "SUTO_INTERNAL_DESKTOP_KEY";
    const API_INIT_FD: &str = "SUTO_INTERNAL_API_INIT_FD";
    const SHUTDOWN_TIMEOUT: Duration = Duration::from_secs(15);
    const POLL_INTERVAL: Duration = Duration::from_millis(200);
    static STOPPING: AtomicBool = AtomicBool::new(false);

    extern "C" fn request_stop(_: libc::c_int) {
        STOPPING.store(true, Ordering::Relaxed);
    }

    fn install_signal_handlers() -> io::Result<()> {
        // The handler only sets a lock-free flag. Process handling stays in the main loop.
        unsafe {
            let mut action: libc::sigaction = std::mem::zeroed();
            action.sa_sigaction = request_stop as *const () as usize;
            libc::sigemptyset(&mut action.sa_mask);
            for signal in [libc::SIGINT, libc::SIGTERM] {
                if libc::sigaction(signal, &action, std::ptr::null_mut()) == -1 {
                    return Err(io::Error::last_os_error());
                }
            }
        }
        Ok(())
    }

    fn desktop_key() -> io::Result<String> {
        let mut bytes = [0u8; 32];
        getrandom::fill(&mut bytes).map_err(|error| io::Error::other(error.to_string()))?;
        let mut key = String::with_capacity(bytes.len() * 2);
        for byte in bytes {
            write!(key, "{byte:02x}").expect("writing to a String cannot fail");
        }
        Ok(key)
    }

    fn protect_inherited_fds() -> io::Result<()> {
        // The launcher is single-threaded. Rust opens its own pipe and process
        // bookkeeping descriptors close-on-exec after this point.
        for entry in fs::read_dir("/proc/self/fd")? {
            let name = entry?.file_name();
            let Some(fd) = name.to_str().and_then(|name| name.parse::<RawFd>().ok()) else {
                continue;
            };
            if fd > libc::STDERR_FILENO
                && unsafe { libc::fcntl(fd, libc::F_SETFD, libc::FD_CLOEXEC) } == -1
            {
                let error = io::Error::last_os_error();
                if error.raw_os_error() != Some(libc::EBADF) {
                    return Err(error);
                }
            }
        }
        Ok(())
    }

    fn spawn(command: &mut Command, init_fd: Option<RawFd>) -> io::Result<Child> {
        command.stdin(Stdio::null());
        // Match the separate sessions used by the Python launcher. Only the API
        // inherits the close-on-exec pipe's write end.
        unsafe {
            command.pre_exec(move || {
                if libc::setsid() == -1 {
                    return Err(io::Error::last_os_error());
                }
                if let Some(fd) = init_fd {
                    if libc::fcntl(fd, libc::F_SETFD, 0) == -1 {
                        return Err(io::Error::last_os_error());
                    }
                }
                Ok(())
            });
        }
        command.spawn()
    }

    fn api_initialized(pipe: &PipeReader) -> io::Result<bool> {
        let mut fd = libc::pollfd {
            fd: pipe.as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        };
        // EOF arrives when API initialization finishes or the API exits.
        if unsafe { libc::poll(&mut fd, 1, 0) } >= 0 {
            return Ok(fd.revents & (libc::POLLIN | libc::POLLHUP) != 0);
        }
        let error = io::Error::last_os_error();
        if error.kind() == io::ErrorKind::Interrupted {
            return Ok(false);
        }
        Err(error)
    }

    struct Processes(Vec<(&'static str, Child)>);

    impl Processes {
        fn start(
            &mut self,
            name: &'static str,
            command: &mut Command,
            init_fd: Option<RawFd>,
        ) -> bool {
            match spawn(command, init_fd) {
                Ok(child) => {
                    self.0.push((name, child));
                    println!("{name} process started.");
                    true
                }
                Err(error) => {
                    eprintln!("{name} could not start ({error}).");
                    false
                }
            }
        }

        fn poll(&mut self, failed: &mut bool) -> io::Result<()> {
            for index in (0..self.0.len()).rev() {
                let (name, child) = &mut self.0[index];
                let Some(status) = child.try_wait()? else {
                    continue;
                };
                if *name == "Desktop" && status.success() {
                    println!("Desktop closed.");
                } else {
                    let code = status
                        .code()
                        .or_else(|| status.signal().map(|signal| -signal));
                    eprintln!("{name} stopped unexpectedly (exit {}).", code.unwrap_or(1));
                    *failed = true;
                }
                self.0.remove(index);
            }
            Ok(())
        }

        fn stop(&mut self) -> bool {
            let mut failed = false;
            for (name, child) in &self.0 {
                failed |= !signal_group(name, child, libc::SIGTERM);
            }
            let deadline = Instant::now() + SHUTDOWN_TIMEOUT;
            for (name, mut child) in self.0.drain(..) {
                loop {
                    if matches!(child.try_wait(), Ok(Some(_))) {
                        break;
                    }
                    let remaining = deadline.saturating_duration_since(Instant::now());
                    if remaining.is_zero() {
                        failed |= !signal_group(name, &child, libc::SIGKILL);
                        if let Err(error) = child.wait() {
                            eprintln!("Could not reap {name} ({error}).");
                            failed = true;
                        }
                        break;
                    }
                    thread::sleep(remaining.min(POLL_INTERVAL));
                }
            }
            failed
        }
    }

    impl Drop for Processes {
        fn drop(&mut self) {
            if !self.0.is_empty() {
                self.stop();
            }
        }
    }

    fn signal_group(name: &str, child: &Child, signal: libc::c_int) -> bool {
        let group = child.id() as libc::pid_t;
        if unsafe { libc::kill(-group, signal) } == 0 {
            return true;
        }
        let error = io::Error::last_os_error();
        if error.raw_os_error() == Some(libc::ESRCH) {
            return true;
        }
        eprintln!("Could not signal {name} ({error}).");
        false
    }

    fn service_command(root: &Path, service: &str) -> Command {
        let mut command = Command::new(root.join("venv/bin/python"));
        command
            .arg("-u")
            .arg(root.join("main.py"))
            .arg(service)
            .env_remove(DESKTOP_KEY)
            .env_remove(API_INIT_FD);
        command
    }

    fn supervise(processes: &mut Processes, root: &Path, desktop: &Path) -> io::Result<bool> {
        let key = desktop_key()?;
        let (init_read, init_write) = io::pipe()?;
        let mut failed = !processes.start(
            "Desktop",
            Command::new(desktop)
                .env(DESKTOP_KEY, &key)
                .env_remove(API_INIT_FD),
            None,
        );
        if failed && !desktop.is_file() {
            eprintln!("Build the desktop with cargo build --locked --release --manifest-path desktop/native/Cargo.toml.");
        }
        if !STOPPING.load(Ordering::Relaxed) {
            let fd = init_write.as_raw_fd();
            failed |= !processes.start(
                "API",
                service_command(root, "api")
                    .env(DESKTOP_KEY, &key)
                    .env(API_INIT_FD, fd.to_string()),
                Some(fd),
            );
        }
        drop(init_write);

        if !processes.0.is_empty() && !STOPPING.load(Ordering::Relaxed) {
            println!("Press Ctrl+C to stop services started by this launcher.");
        }
        let mut worker_pending = true;
        while (!processes.0.is_empty() || worker_pending) && !STOPPING.load(Ordering::Relaxed) {
            if worker_pending && api_initialized(&init_read)? && !STOPPING.load(Ordering::Relaxed) {
                worker_pending = false;
                failed |= !processes.start("Worker", &mut service_command(root, "worker"), None);
            }
            processes.poll(&mut failed)?;
            if !processes.0.is_empty() || worker_pending {
                thread::sleep(POLL_INTERVAL);
            }
        }
        Ok(failed)
    }

    pub(super) fn run() -> io::Result<bool> {
        install_signal_handlers()?;
        let executable = env::current_exe()?;
        let root = executable
            .ancestors()
            .skip(1)
            .find(|path| {
                path.join("desktop/native/Cargo.toml").is_file() && path.join("main.py").is_file()
            })
            .ok_or_else(|| io::Error::other("keep suto-launcher inside the Suto checkout"))?;
        env::set_current_dir(root)?;
        protect_inherited_fds()?;
        let mut processes = Processes(Vec::new());
        let result = supervise(
            &mut processes,
            root,
            &executable.with_file_name("suto-desktop"),
        );
        let shutdown_failed = processes.stop();
        result.map(|failed| failed || shutdown_failed)
    }
}
