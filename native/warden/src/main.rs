//! mediabot-warden — a tiny, zero-dependency supervisor for the bot process.
//!
//! Why it exists: the free BotKeep container has 512 MB RAM for the bot, its
//! yt-dlp/FFmpeg children and the OS page cache. An OOM kill takes down the
//! whole workload (and leaves stale temp files). This supervisor:
//!
//! * spawns the bot in its own process group and forwards SIGTERM/SIGINT;
//! * samples the RSS of the whole process tree from `/proc` (Linux);
//! * logs a rate-limited warning above the soft limit;
//! * sends SIGTERM (clean shutdown: the bot removes temp files) and then
//!   SIGKILL after a grace period when the hard limit is exceeded;
//! * restarts the bot on unexpected exit with exponential backoff and a crash
//!   budget (so a crash-loop does not spin forever);
//! * exits cleanly when the bot exits with code 0 or when it is asked to stop.
//!
//! It uses only the Rust standard library (no crates, no TLS, no async
//! runtime), so the static Linux binary is a few hundred KB and starts in
//! ~1 ms.

use std::env;
#[cfg(target_os = "linux")]
use std::fs;
use std::process::{Child, Command, ExitStatus};
use std::sync::atomic::{AtomicBool, AtomicI32, Ordering};
use std::thread;
use std::time::{Duration, Instant};

static STOP_REQUESTED: AtomicBool = AtomicBool::new(false);
static STOP_SIGNAL: AtomicI32 = AtomicI32::new(0);

// ---------------------------------------------------------------------------
// configuration
// ---------------------------------------------------------------------------
#[derive(Debug, Clone, PartialEq, Eq)]
struct Config {
    soft_mb: u64,
    hard_mb: u64,
    poll: Duration,
    grace: Duration,
    restart_delay: Duration,
    max_restart_delay: Duration,
    max_restarts: u32,
    crash_window: Duration,
    memory_guard: bool,
    cmd: Vec<String>,
}

impl Default for Config {
    fn default() -> Self {
        Self {
            soft_mb: 380,
            hard_mb: 460,
            poll: Duration::from_millis(1000),
            grace: Duration::from_millis(8000),
            restart_delay: Duration::from_millis(1000),
            max_restart_delay: Duration::from_millis(30_000),
            max_restarts: 5,
            crash_window: Duration::from_secs(60),
            memory_guard: true,
            cmd: Vec::new(),
        }
    }
}

fn env_u64(name: &str, default: u64) -> u64 {
    env::var(name).ok().and_then(|v| v.trim().parse().ok()).unwrap_or(default)
}

fn parse_args<I: IntoIterator<Item = String>>(args: I) -> Result<Config, String> {
    let mut cfg = Config::default();
    cfg.soft_mb = env_u64("WARDEN_SOFT_MB", cfg.soft_mb);
    cfg.hard_mb = env_u64("WARDEN_HARD_MB", cfg.hard_mb);
    cfg.poll = Duration::from_millis(env_u64("WARDEN_POLL_MS", 1000).clamp(50, 60_000));

    let mut it = args.into_iter().peekable();
    while let Some(arg) = it.next() {
        match arg.as_str() {
            "--" => {
                cfg.cmd = it.collect();
                break;
            }
            "--soft-mb" => cfg.soft_mb = next_u64(&mut it, "--soft-mb")?,
            "--hard-mb" => cfg.hard_mb = next_u64(&mut it, "--hard-mb")?,
            "--poll-ms" => {
                cfg.poll = Duration::from_millis(next_u64(&mut it, "--poll-ms")?.clamp(50, 60_000))
            }
            "--grace-ms" => cfg.grace = Duration::from_millis(next_u64(&mut it, "--grace-ms")?),
            "--restart-delay-ms" => {
                cfg.restart_delay = Duration::from_millis(next_u64(&mut it, "--restart-delay-ms")?)
            }
            "--max-restart-delay-ms" => {
                cfg.max_restart_delay =
                    Duration::from_millis(next_u64(&mut it, "--max-restart-delay-ms")?)
            }
            "--max-restarts" => cfg.max_restarts = next_u64(&mut it, "--max-restarts")? as u32,
            "--crash-window-ms" => {
                cfg.crash_window = Duration::from_millis(next_u64(&mut it, "--crash-window-ms")?)
            }
            "--no-memory-guard" => cfg.memory_guard = false,
            "-h" | "--help" => return Err(usage()),
            other => return Err(format!("unknown argument: {other}\n{}", usage())),
        }
    }
    if cfg.cmd.is_empty() {
        return Err(format!("missing child command\n{}", usage()));
    }
    if cfg.hard_mb > 0 && cfg.soft_mb > cfg.hard_mb {
        cfg.soft_mb = cfg.hard_mb;
    }
    Ok(cfg)
}

fn next_u64<I: Iterator<Item = String>>(it: &mut I, flag: &str) -> Result<u64, String> {
    let raw = it.next().ok_or_else(|| format!("{flag} requires a value"))?;
    raw.trim()
        .parse::<u64>()
        .map_err(|_| format!("{flag} expects a non-negative integer, got {raw:?}"))
}

fn usage() -> String {
    "usage: mediabot-warden [options] -- <command> [args...]\n\
     options:\n\
     \x20 --soft-mb N              log a warning above this process-tree RSS (0 disables)\n\
     \x20 --hard-mb N              terminate + restart above this RSS (0 disables)\n\
     \x20 --poll-ms N              memory sampling interval (default 1000)\n\
     \x20 --grace-ms N             time between SIGTERM and SIGKILL (default 8000)\n\
     \x20 --restart-delay-ms N     initial restart backoff (default 1000)\n\
     \x20 --max-restart-delay-ms N backoff cap (default 30000)\n\
     \x20 --max-restarts N         crashes allowed inside the window (default 5)\n\
     \x20 --crash-window-ms N      crash budget window (default 60000)\n\
     \x20 --no-memory-guard        disable /proc memory sampling\n\
     env: WARDEN_SOFT_MB, WARDEN_HARD_MB, WARDEN_POLL_MS"
        .to_string()
}

// ---------------------------------------------------------------------------
// /proc helpers (Linux)
// ---------------------------------------------------------------------------
#[cfg_attr(not(target_os = "linux"), allow(dead_code))]
fn parse_vmrss_kb(status: &str) -> Option<u64> {
    for line in status.lines() {
        if let Some(rest) = line.strip_prefix("VmRSS:") {
            return rest.split_whitespace().next()?.parse::<u64>().ok();
        }
    }
    None
}

#[cfg_attr(not(target_os = "linux"), allow(dead_code))]
fn parse_children(text: &str) -> Vec<u32> {
    text.split_whitespace().filter_map(|tok| tok.parse::<u32>().ok()).collect()
}

#[cfg(target_os = "linux")]
fn rss_kb(pid: u32) -> Option<u64> {
    let text = fs::read_to_string(format!("/proc/{pid}/status")).ok()?;
    parse_vmrss_kb(&text)
}

#[cfg(target_os = "linux")]
fn direct_children(pid: u32) -> Vec<u32> {
    let mut out = Vec::new();
    let task_dir = format!("/proc/{pid}/task");
    if let Ok(entries) = fs::read_dir(task_dir) {
        for entry in entries.flatten() {
            let path = entry.path().join("children");
            if let Ok(text) = fs::read_to_string(path) {
                out.extend(parse_children(&text));
            }
        }
    }
    out
}

/// Sum of RSS (KiB) over the process tree rooted at `pid` (Linux only).
#[cfg(target_os = "linux")]
fn tree_rss_kb(root_pid: u32) -> Option<u64> {
    let mut total = 0u64;
    let mut seen = 0u64;
    let mut stack = vec![root_pid];
    let mut visited: Vec<u32> = Vec::new();
    while let Some(pid) = stack.pop() {
        if visited.contains(&pid) {
            continue;
        }
        visited.push(pid);
        if let Some(kb) = rss_kb(pid) {
            total = total.saturating_add(kb);
            seen += 1;
        }
        stack.extend(direct_children(pid));
    }
    if seen == 0 {
        None
    } else {
        Some(total)
    }
}

#[cfg(not(target_os = "linux"))]
fn tree_rss_kb(_root_pid: u32) -> Option<u64> {
    None
}

// ---------------------------------------------------------------------------
// signals (Unix)
// ---------------------------------------------------------------------------
#[cfg(unix)]
mod sys {
    extern "C" {
        fn kill(pid: i32, sig: i32) -> i32;
        fn setsid() -> i32;
        fn signal(signum: i32, handler: usize) -> usize;
    }

    #[allow(dead_code)]
    pub const SIGTERM: i32 = 15;
    #[allow(dead_code)]
    pub const SIGKILL: i32 = 9;

    pub fn new_session() -> i32 {
        unsafe { setsid() }
    }

    pub fn signal_pid(pid: i32, sig: i32) -> i32 {
        unsafe { kill(pid, sig) }
    }

    pub fn install_handler(signum: i32, handler: extern "C" fn(i32)) {
        unsafe {
            signal(signum, handler as usize);
        }
    }
}

#[cfg(unix)]
extern "C" fn on_stop_signal(sig: i32) {
    STOP_SIGNAL.store(sig, Ordering::SeqCst);
    STOP_REQUESTED.store(true, Ordering::SeqCst);
}

fn install_signal_handlers() {
    #[cfg(unix)]
    {
        sys::install_handler(15, on_stop_signal); // SIGTERM
        sys::install_handler(2, on_stop_signal); // SIGINT
        sys::install_handler(1, on_stop_signal); // SIGHUP
    }
}

// ---------------------------------------------------------------------------
// child control
// ---------------------------------------------------------------------------
fn spawn_child(cfg: &Config) -> std::io::Result<Child> {
    let mut command = Command::new(&cfg.cmd[0]);
    command.args(&cfg.cmd[1..]);
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        unsafe {
            command.pre_exec(|| {
                // Own process group so we can signal the whole tree
                // (python + yt-dlp + ffmpeg) and not just the direct child.
                if sys::new_session() == -1 {
                    return Err(std::io::Error::last_os_error());
                }
                Ok(())
            });
        }
    }
    command.spawn()
}

fn signal_child(child: &mut Child, sig: i32) {
    #[cfg(unix)]
    {
        let pid = child.id() as i32;
        // Negative pid targets the whole process group created in pre_exec.
        let rc = sys::signal_pid(-pid, sig);
        if rc != 0 {
            sys::signal_pid(pid, sig);
        }
    }
    #[cfg(not(unix))]
    {
        let _ = sig;
        let _ = child.kill();
    }
}

fn wait_with_grace(child: &mut Child, grace: Duration) -> Option<ExitStatus> {
    let deadline = Instant::now() + grace;
    loop {
        match child.try_wait() {
            Ok(Some(status)) => return Some(status),
            Ok(None) => {
                if Instant::now() >= deadline {
                    return None;
                }
                thread::sleep(Duration::from_millis(25));
            }
            Err(_) => return None,
        }
    }
}

fn terminate_child(child: &mut Child, grace: Duration) -> Option<ExitStatus> {
    signal_child(child, 15); // SIGTERM
    if let Some(status) = wait_with_grace(child, grace) {
        return Some(status);
    }
    log_line("grace_expired force_killing");
    signal_child(child, 9); // SIGKILL
    wait_with_grace(child, Duration::from_secs(2))
}

fn log_line(msg: &str) {
    // Single line, flushed immediately: BotKeep captures stdout/stderr.
    println!("[warden] {msg}");
    let _ = std::io::Write::flush(&mut std::io::stdout());
}

fn exit_code_of(status: &ExitStatus) -> i32 {
    if let Some(code) = status.code() {
        return code;
    }
    #[cfg(unix)]
    {
        use std::os::unix::process::ExitStatusExt;
        if let Some(sig) = status.signal() {
            return 128 + sig;
        }
    }
    1
}

fn sleep_interruptible(total: Duration) {
    let deadline = Instant::now() + total;
    while Instant::now() < deadline {
        if STOP_REQUESTED.load(Ordering::SeqCst) {
            return;
        }
        let remaining = deadline.saturating_duration_since(Instant::now());
        thread::sleep(remaining.min(Duration::from_millis(50)));
    }
}

// ---------------------------------------------------------------------------
// main loop
// ---------------------------------------------------------------------------
fn run(cfg: &Config) -> i32 {
    install_signal_handlers();
    let guard_active = cfg.memory_guard && cfg.hard_mb > 0;
    if guard_active && !cfg!(target_os = "linux") {
        log_line("memory_guard_unavailable platform=non-linux");
    }
    log_line(&format!(
        "starting soft_mb={} hard_mb={} poll_ms={} cmd={}",
        cfg.soft_mb,
        cfg.hard_mb,
        cfg.poll.as_millis(),
        cfg.cmd.join(" ")
    ));

    let mut crash_times: Vec<Instant> = Vec::new();
    let mut delay = cfg.restart_delay;

    loop {
        if STOP_REQUESTED.load(Ordering::SeqCst) {
            log_line(&format!("stopped_before_start signal={}", STOP_SIGNAL.load(Ordering::SeqCst)));
            return 0;
        }
        let mut child = match spawn_child(cfg) {
            Ok(c) => c,
            Err(err) => {
                log_line(&format!("spawn_failed error={err}"));
                return 127;
            }
        };
        log_line(&format!("child_started pid={}", child.id()));
        let started = Instant::now();
        let mut last_warn: Option<Instant> = None;
        let mut last_mem_check: Option<Instant> = None;
        let mut memory_kill = false;

        let status: Option<ExitStatus> = loop {
            if STOP_REQUESTED.load(Ordering::SeqCst) {
                let sig = STOP_SIGNAL.load(Ordering::SeqCst);
                log_line(&format!("stop_requested signal={sig} forwarding"));
                let st = terminate_child(&mut child, cfg.grace);
                log_line("child_stopped");
                let _ = st;
                return 0;
            }
            match child.try_wait() {
                Ok(Some(st)) => break Some(st),
                Ok(None) => {}
                Err(err) => {
                    log_line(&format!("wait_failed error={err}"));
                    break None;
                }
            }
            let due_mem = last_mem_check.map(|t| t.elapsed() >= cfg.poll).unwrap_or(true);
            if due_mem && guard_active && cfg!(target_os = "linux") {
                last_mem_check = Some(Instant::now());
                if let Some(kb) = tree_rss_kb(child.id()) {
                    let mb = kb / 1024;
                    if mb >= cfg.hard_mb {
                        log_line(&format!(
                            "memory_limit_exceeded tree_rss_mb={mb} hard_mb={} action=terminate",
                            cfg.hard_mb
                        ));
                        terminate_child(&mut child, cfg.grace);
                        memory_kill = true;
                        break None;
                    } else if cfg.soft_mb > 0 && mb >= cfg.soft_mb {
                        let due = last_warn.map(|t| t.elapsed() >= Duration::from_secs(30)).unwrap_or(true);
                        if due {
                            log_line(&format!(
                                "memory_warn tree_rss_mb={mb} soft_mb={} hard_mb={}",
                                cfg.soft_mb, cfg.hard_mb
                            ));
                            last_warn = Some(Instant::now());
                        }
                    }
                }
            }
            sleep_interruptible(cfg.poll.min(Duration::from_millis(100)));
        };

        if STOP_REQUESTED.load(Ordering::SeqCst) {
            let _ = terminate_child(&mut child, cfg.grace);
            log_line("child_stopped");
            return 0;
        }

        let code = status.as_ref().map(exit_code_of).unwrap_or(-1);
        if !memory_kill && code == 0 {
            log_line("child_exited code=0 exit=clean");
            return 0;
        }
        let ran = started.elapsed();
        if !memory_kill && ran >= Duration::from_secs(60) {
            // A long healthy run resets the backoff.
            delay = cfg.restart_delay;
        }
        crash_times.retain(|t| t.elapsed() < cfg.crash_window);
        if crash_times.len() as u32 >= cfg.max_restarts {
            log_line(&format!(
                "crash_budget_exhausted crashes={} window_ms={} exit=1",
                crash_times.len(),
                cfg.crash_window.as_millis()
            ));
            return 1;
        }
        crash_times.push(Instant::now());
        let reason = if memory_kill { "memory_limit" } else { "unexpected_exit" };
        log_line(&format!(
            "restarting reason={reason} code={code} uptime_ms={} delay_ms={}",
            ran.as_millis(),
            delay.as_millis()
        ));
        sleep_interruptible(delay);
        delay = (delay * 2).min(cfg.max_restart_delay);
    }
}

fn main() {
    let args: Vec<String> = env::args().skip(1).collect();
    match parse_args(args) {
        Ok(cfg) => std::process::exit(run(&cfg)),
        Err(msg) => {
            eprintln!("[warden] {msg}");
            std::process::exit(2);
        }
    }
}

// ---------------------------------------------------------------------------
// tests
// ---------------------------------------------------------------------------
#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_vmrss_from_proc_status() {
        let status = "Name:\tpython3\nState:\tS (sleeping)\nVmPeak:\t  900000 kB\nVmRSS:\t  123456 kB\nThreads:\t7\n";
        assert_eq!(parse_vmrss_kb(status), Some(123456));
        assert_eq!(parse_vmrss_kb("Name:\tx\n"), None);
    }

    #[test]
    fn parses_children_list() {
        assert_eq!(parse_children(" 123 456  789 \n"), vec![123, 456, 789]);
        assert_eq!(parse_children(""), Vec::<u32>::new());
        assert_eq!(parse_children("abc 42"), vec![42]);
    }

    #[test]
    fn parses_flags_and_command() {
        let cfg = parse_args(
            "--soft-mb 100 --hard-mb 200 --poll-ms 250 --max-restarts 3 -- python main.py --flag"
                .split(' ')
                .map(String::from),
        )
        .unwrap();
        assert_eq!(cfg.soft_mb, 100);
        assert_eq!(cfg.hard_mb, 200);
        assert_eq!(cfg.poll, Duration::from_millis(250));
        assert_eq!(cfg.max_restarts, 3);
        assert_eq!(cfg.cmd, vec!["python", "main.py", "--flag"]);
        assert!(cfg.memory_guard);
    }

    #[test]
    fn soft_limit_is_clamped_to_hard_limit() {
        let cfg = parse_args(
            "--soft-mb 900 --hard-mb 500 --no-memory-guard -- python x"
                .split(' ')
                .map(String::from),
        )
        .unwrap();
        assert_eq!(cfg.soft_mb, 500);
        assert!(!cfg.memory_guard);
    }

    #[test]
    fn rejects_bad_input() {
        assert!(parse_args(Vec::<String>::new()).is_err());
        assert!(parse_args("--hard-mb nope -- python x".split(' ').map(String::from)).is_err());
        assert!(parse_args("--what -- python x".split(' ').map(String::from)).is_err());
        assert!(parse_args("--soft-mb 100".split(' ').map(String::from)).is_err());
    }
}
