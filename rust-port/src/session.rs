use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, ChildStdout, Command, Stdio};
use std::sync::mpsc::{Receiver, RecvTimeoutError, Sender, channel};
use std::time::{Duration, Instant};

use anyhow::{Context, Result, bail};
use log::{debug, error, info, warn};
use serde_json::{Value, json};

/// Seconds SolidCraft is given to exit once its input is closed.
const CLOSE_TIMEOUT: Duration = Duration::from_secs(30);

/// What one SolidCraft command or tool answered: its result, or the error text it refused with.
pub type Reply = std::result::Result<Value, String>;

/// A headless SolidCraft session: `solidcraft-cli mcp`, one JSON-RPC message per line.
pub struct Session {
    child: Child,
    stdin: Option<ChildStdin>,
    /// The lines SolidCraft writes, read on a thread of their own so a wait can time out.
    lines: Receiver<std::io::Result<String>>,
    id: u64,
    /// The commands that worked, in order: the script.
    pub script: Vec<Value>,
    /// What started it, to start it again after a crash.
    cli: PathBuf,
    folders: Vec<PathBuf>,
    /// How many times it was started again after a crash.
    restarts: usize,
    /// How many commands SolidCraft crashed or hung on, so a caller can stop retrying a feature.
    pub hangs: usize,
}

/// How long one command may take before SolidCraft is taken as hung and started again.
const COMMAND_TIMEOUT: Duration = Duration::from_secs(120);

/// Pass SolidCraft's output on line by line until it closes.
fn read_lines(mut stdout: BufReader<ChildStdout>, tx: Sender<std::io::Result<String>>) {
    loop {
        let mut line = String::new();
        match stdout.read_line(&mut line) {
            Ok(0) => return,
            Ok(_) => {
                if tx.send(Ok(line)).is_err() {
                    return;
                }
            }
            Err(e) => {
                let _ = tx.send(Err(e));
                return;
            }
        }
    }
}

/// How many times a conversion's session is started again after SolidCraft crashes.
const MAX_RESTARTS: usize = 10;

/// Stop `child` and every process it started: `solidcraft-cli` runs `solidcraft.exe` as a child,
/// which outlives a plain kill of its parent.
fn kill_tree(child: &mut Child) {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        let pid = child.id().to_string();
        let _ = Command::new("taskkill").args(["/PID", &pid, "/T", "/F"]).stdout(Stdio::null()).stderr(Stdio::null()).creation_flags(CREATE_NO_WINDOW).status();
    }
    let _ = child.kill();
    let _ = child.wait();
}

/// Tell whether this SolidCraft's MCP server takes `--headless`, from its usage text.
fn supports_headless(cli: &Path) -> bool {
    match Command::new(cli).arg("--help").output() {
        Ok(out) => {
            let text = String::from_utf8_lossy(&out.stdout).into_owned() + &String::from_utf8_lossy(&out.stderr);
            text.contains("--headless")
        }
        Err(e) => {
            error!("Could not read the usage text of {}: {e}", cli.display());
            false
        }
    }
}

impl Session {
    /// Start SolidCraft and open the session, allowing it to read and write in `folders`.
    ///
    /// Returns an error when SolidCraft cannot be started or does not answer.
    pub fn start(cli: &Path, folders: &[PathBuf]) -> Result<Self> {
        let (child, stdin, lines) = Self::spawn(cli, folders)?;
        let mut session = Session { child, stdin: Some(stdin), lines, id: 0, script: Vec::new(), cli: cli.to_path_buf(), folders: folders.to_vec(), restarts: 0, hangs: 0 };
        session.initialize()?;
        Ok(session)
    }

    /// Start `solidcraft-cli mcp` with its pipes.
    fn spawn(cli: &Path, folders: &[PathBuf]) -> Result<(Child, ChildStdin, Receiver<std::io::Result<String>>)> {
        let mut command = Command::new(cli);
        command.arg("mcp");
        if supports_headless(cli) {
            command.arg("--headless");
        }
        for folder in folders {
            command.arg("--allow-path").arg(folder);
        }
        let mut child = command
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .with_context(|| format!("starting {}", cli.display()))?;
        let stdin = child.stdin.take().context("no stdin on SolidCraft")?;
        let stdout = BufReader::new(child.stdout.take().context("no stdout on SolidCraft")?);
        let (tx, rx) = channel();
        std::thread::spawn(move || read_lines(stdout, tx));
        Ok((child, stdin, rx))
    }

    /// Open the MCP session on a freshly started SolidCraft.
    fn initialize(&mut self) -> Result<()> {
        let session = self;
        session.request(
            "initialize",
            json!({"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "f3z2sc", "version": env!("CARGO_PKG_VERSION")}}),
        )?;
        session.send(&json!({"jsonrpc": "2.0", "method": "notifications/initialized"}))?;
        info!("SolidCraft session started (process {})", session.child.id());
        Ok(())
    }

    /// After SolidCraft has crashed: start it again and replay the commands that worked, so the
    /// design is back where it was before the command that crashed it.
    /// A replay that crashes SolidCraft again is started over, up to `MAX_RESTARTS` in all.
    fn restart(&mut self) -> Result<()> {
        loop {
            self.restarts += 1;
            if self.restarts > MAX_RESTARTS {
                anyhow::bail!("SolidCraft crashed {} times; giving up", self.restarts - 1);
            }
            kill_tree(&mut self.child);
            let (child, stdin, lines) = Self::spawn(&self.cli, &self.folders)?;
            self.child = child;
            self.stdin = Some(stdin);
            self.lines = lines;
            self.id = 0;
            match self.replay() {
                Ok(()) => return Ok(()),
                Err(e) if self.lost(&e) => error!("SolidCraft crashed again while replaying: {e:#}"),
                Err(e) => return Err(e),
            }
        }
    }

    /// Open the session on a fresh SolidCraft and run the recorded commands again.
    fn replay(&mut self) -> Result<()> {
        self.initialize()?;
        let script = self.script.clone();
        warn!("SolidCraft crashed; started again, replaying {} commands", script.len());
        for entry in &script {
            if let Err(text) = self.call_once("execute", entry.clone())? {
                anyhow::bail!("SolidCraft crashed, and replaying {} after the restart was refused: {text}", entry["command"]);
            }
        }
        Ok(())
    }

    /// Whether `e` means SolidCraft crashed, hung or closed its pipes, rather than a refusal.
    fn lost(&mut self, e: &anyhow::Error) -> bool {
        let text = format!("{e:#}");
        self.child.try_wait().ok().flatten().is_some()
            || ["closed the connection", "stopped reading", "took longer than", "pipe"].iter().any(|m| text.contains(m))
    }

    /// Write one message to SolidCraft.
    fn send(&mut self, message: &Value) -> Result<()> {
        let stdin = self.stdin.as_mut().context("the session is closed")?;
        writeln!(stdin, "{message}").context("SolidCraft stopped reading")?;
        stdin.flush().context("SolidCraft stopped reading")
    }

    /// Send a request and wait for the reply with the same id.
    ///
    /// Returns an error when SolidCraft closes the connection or sends a line that is not JSON.
    fn request(&mut self, method: &str, params: Value) -> Result<Value> {
        self.id += 1;
        let id = self.id;
        self.send(&json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}))?;
        let deadline = Instant::now() + COMMAND_TIMEOUT;
        loop {
            let left = deadline.saturating_duration_since(Instant::now());
            let line = match self.lines.recv_timeout(left) {
                Ok(line) => line.context("reading from SolidCraft")?,
                Err(RecvTimeoutError::Timeout) => bail!("SolidCraft took longer than {} s over {method}; stopped", COMMAND_TIMEOUT.as_secs()),
                Err(RecvTimeoutError::Disconnected) => bail!("SolidCraft closed the connection during {method}"),
            };
            let reply: Value = serde_json::from_str(&line).with_context(|| format!("SolidCraft sent a line that is not JSON: {:.200}", line))?;
            if reply.get("id").and_then(Value::as_u64) == Some(id) {
                return Ok(reply);
            }
        }
    }

    /// Run one of SolidCraft's tools, such as `execute` or `measure`.
    ///
    /// Returns the decoded result or the refusal text; an error only when the connection fails.
    pub fn call(&mut self, tool: &str, arguments: Value) -> Result<Reply> {
        match self.call_once(tool, arguments.clone()) {
            Ok(reply) => Ok(reply),
            Err(e) if self.lost(&e) => {
                self.hangs += 1;
                error!("SolidCraft crashed during {tool} {:.300}: {e:#}", arguments.to_string());
                self.restart()?;
                Ok(Err(format!("SolidCraft crashed or hung while doing this and was started again: {e}")))
            }
            Err(e) => Err(e),
        }
    }

    /// Run a tool once, without recovering from a crash.
    fn call_once(&mut self, tool: &str, arguments: Value) -> Result<Reply> {
        let reply = self.request("tools/call", json!({"name": tool, "arguments": arguments}))?;
        if let Some(err) = reply.get("error") {
            return Ok(Err(err.get("message").and_then(Value::as_str).unwrap_or("").to_owned()));
        }
        let result = &reply["result"];
        let text = result["content"]
            .as_array()
            .and_then(|blocks| blocks.iter().find(|b| b["type"] == "text"))
            .and_then(|b| b["text"].as_str())
            .unwrap_or("");
        if result["isError"].as_bool() == Some(true) {
            return Ok(Err(text.trim().to_owned()));
        }
        // Some tools answer in plain words; that is their result.
        Ok(Ok(serde_json::from_str(text).unwrap_or_else(|_| Value::String(text.to_owned()))))
    }

    /// Run a SolidCraft command; one that works goes into the script when `record` is set.
    pub fn execute(&mut self, command: &str, params: Value, record: bool) -> Result<Reply> {
        let started = Instant::now();
        let reply = self.call("execute", json!({"command": command, "params": params}))?;
        match &reply {
            Ok(result) => {
                debug!("{command} {} ({} ms)", params.get("name").and_then(Value::as_str).unwrap_or(""), started.elapsed().as_millis());
                if let Some(warning) = result.get("warning").and_then(Value::as_str) {
                    warn!("{command} was built with a warning: {warning}");
                }
                if record {
                    self.script.push(json!({"command": command, "params": params}));
                }
            }
            Err(text) => debug!("{command} {params} was refused: {text}"),
        }
        Ok(reply)
    }

    /// Undo the last change to the design.
    pub fn undo(&mut self) -> Result<()> {
        if let Err(text) = self.call("undo", json!({}))? {
            error!("Undo was refused: {text}");
        }
        Ok(())
    }

    /// Measure every body in the design: name, volume, bounding box, face count.
    pub fn bodies(&mut self) -> Result<Vec<Value>> {
        Ok(match self.call("measure", json!({}))? {
            Ok(result) => result["bodies"].as_array().cloned().unwrap_or_default(),
            Err(text) => {
                error!("SolidCraft could not measure the design: {text}");
                Vec::new()
            }
        })
    }

    /// End the session and wait for SolidCraft to exit, stopping it after `CLOSE_TIMEOUT`.
    pub fn close(mut self) {
        drop(self.stdin.take());
        let deadline = Instant::now() + CLOSE_TIMEOUT;
        loop {
            match self.child.try_wait() {
                Ok(Some(_)) => break,
                Ok(None) if Instant::now() < deadline => std::thread::sleep(Duration::from_millis(100)),
                Ok(None) => {
                    error!("SolidCraft did not exit within {} s; stopping it", CLOSE_TIMEOUT.as_secs());
                    kill_tree(&mut self.child);
                    break;
                }
                Err(e) => {
                    error!("Closing the SolidCraft session failed: {e}");
                    break;
                }
            }
        }
        info!("SolidCraft session closed after {} recorded commands", self.script.len());
    }
}

impl Drop for Session {
    /// A session dropped without `close` (an error ended the conversion) still stops SolidCraft.
    fn drop(&mut self) {
        if matches!(self.child.try_wait(), Ok(None)) {
            kill_tree(&mut self.child);
        }
    }
}
