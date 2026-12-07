use std::fs::{self, File};
use std::path::PathBuf;

use anyhow::{Context, Result};
use log::LevelFilter;
use simplelog::{ColorChoice, CombinedLogger, ConfigBuilder, TermLogger, TerminalMode, WriteLogger};

/// Name of the application folder under `%LOCALAPPDATA%`, shared with the Python converter.
const APP_DIR: &str = "f3z-to-solidcraft";
/// Name of this program's log file in that folder's `logs` folder.
const LOG_FILE: &str = "f3z2sc.log";

/// Where the log file goes: `%LOCALAPPDATA%\f3z-to-solidcraft\logs\f3z2sc.log`.
///
/// Returns an error when `LOCALAPPDATA` is not set.
pub fn log_path() -> Result<PathBuf> {
    let base = std::env::var_os("LOCALAPPDATA").context("LOCALAPPDATA is not set")?;
    Ok(PathBuf::from(base).join(APP_DIR).join("logs").join(LOG_FILE))
}

/// Start logging: INFO and up to the terminal, DEBUG and up to the log file, each line with its time and level.
///
/// Returns an error when the log folder or file cannot be created.
pub fn init() -> Result<PathBuf> {
    let path = log_path()?;
    if let Some(dir) = path.parent() {
        fs::create_dir_all(dir).with_context(|| format!("creating {}", dir.display()))?;
    }
    let file = File::options().create(true).append(true).open(&path).with_context(|| format!("opening {}", path.display()))?;
    let config = ConfigBuilder::new().set_time_format_rfc3339().build();
    CombinedLogger::init(vec![
        TermLogger::new(LevelFilter::Info, config.clone(), TerminalMode::Stderr, ColorChoice::Auto),
        WriteLogger::new(LevelFilter::Debug, config, file),
    ])
    .context("starting the logger")?;
    Ok(path)
}
