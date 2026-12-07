use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use log::{error, info};
use serde_yaml::Value;

use crate::errors::ConversionError;

/// Names of the headless command line, newest first. SolidCraft was SolveCraft before 0.5.
const CLI_NAMES: [&str; 2] = ["solidcraft-cli.exe", "solvecraft-cli.exe"];
/// Names of the desktop application, newest first.
const APP_NAMES: [&str; 2] = ["solidcraft.exe", "solvecraft.exe"];

/// The project folder: the one holding `config.yaml` and `assets`, above this crate.
pub fn project_dir() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).parent().map(Path::to_path_buf).unwrap_or_default()
}

/// The configuration read when `--config` is not given: config.yaml beside the program, else in the project folder.
pub fn default_config() -> PathBuf {
    let beside = std::env::current_exe().ok().and_then(|e| e.parent().map(|p| p.join("config.yaml")));
    match beside {
        Some(p) if p.is_file() => p,
        _ => project_dir().join("config.yaml"),
    }
}

/// The file named by `--config`, else the default one when it exists, else none.
pub fn config_path(given: Option<&Path>) -> Option<PathBuf> {
    match given {
        Some(p) => Some(p.to_path_buf()),
        None => Some(default_config()).filter(|p| p.is_file()),
    }
}

/// Where the tools the converter drives are, and where its output goes.
#[derive(Clone, Debug)]
pub struct Config {
    pub solidcraft_dir: PathBuf,
    pub output_dir: Option<PathBuf>,
    /// A fillet or chamfer of more edges than this is made in groups of at most this many; 0 tries all edges as one first.
    pub fillet_split_edges: usize,
}

/// The first of `names` that exists in `folder`, else the newest name.
fn first_existing(folder: &Path, names: &[&str]) -> PathBuf {
    names.iter().map(|n| folder.join(n)).find(|p| p.is_file()).unwrap_or_else(|| folder.join(names[0]))
}

impl Config {
    /// SolidCraft's headless command line.
    pub fn cli(&self) -> PathBuf {
        first_existing(&self.solidcraft_dir, &CLI_NAMES)
    }

    /// SolidCraft's desktop application.
    pub fn app(&self) -> PathBuf {
        first_existing(&self.solidcraft_dir, &APP_NAMES)
    }
}

/// Expand `%VAR%` and `$VAR` references and a leading `~` in a setting.
fn expand(text: &str) -> String {
    let mut out = String::new();
    let mut rest = text;
    while let Some(start) = rest.find('%') {
        out.push_str(&rest[..start]);
        let after = &rest[start + 1..];
        match after.find('%') {
            Some(end) if end > 0 => {
                let name = &after[..end];
                out.push_str(&std::env::var(name).unwrap_or_else(|_| format!("%{name}%")));
                rest = &after[end + 1..];
            }
            _ => {
                out.push('%');
                rest = after;
            }
        }
    }
    out.push_str(rest);
    if let Some(tail) = out.strip_prefix('~')
        && let Some(home) = std::env::var_os("USERPROFILE").or_else(|| std::env::var_os("HOME"))
    {
        return format!("{}{tail}", home.to_string_lossy());
    }
    out
}

/// Read the settings of a YAML configuration file as text, by name.
pub fn read_settings(path: &Path) -> Result<BTreeMap<String, String>, ConversionError> {
    let text = std::fs::read_to_string(path).map_err(|e| {
        error!("Could not read the configuration {}: {e}", path.display());
        ConversionError::new(format!("could not read the configuration {}: {e}", path.display()))
    })?;
    let value: Value = serde_yaml::from_str(&text).map_err(|e| {
        error!("Could not parse the configuration {}: {e}", path.display());
        ConversionError::new(format!("could not read the configuration {}: {e}", path.display()))
    })?;
    let Value::Mapping(map) = value else {
        error!("The configuration {} is not a mapping of settings", path.display());
        return Err(ConversionError::new(format!("the configuration {} is not a mapping of settings", path.display())));
    };
    Ok(map
        .into_iter()
        .filter_map(|(k, v)| {
            let key = k.as_str()?.to_owned();
            let text = match v {
                Value::String(s) => s,
                Value::Number(n) => n.to_string(),
                Value::Bool(b) => b.to_string(),
                _ => String::new(),
            };
            Some((key, text))
        })
        .collect())
}

/// A path setting with environment variables expanded, or None when it is empty.
fn path_setting(raw: &BTreeMap<String, String>, key: &str) -> Option<PathBuf> {
    raw.get(key).filter(|v| !v.trim().is_empty()).map(|v| PathBuf::from(expand(v.trim())))
}

/// Put the configuration together from the file and the overrides (non-empty overrides win),
/// and check that SolidCraft is where it says.
pub fn load(path: Option<&Path>, overrides: &BTreeMap<String, String>) -> Result<Config, ConversionError> {
    let mut raw = match path {
        Some(p) => read_settings(p)?,
        None => BTreeMap::new(),
    };
    for (k, v) in overrides {
        if !v.trim().is_empty() {
            raw.insert(k.clone(), v.clone());
        }
    }
    // solvecraft_dir is the setting's name from before SolidCraft was renamed.
    let folder = path_setting(&raw, "solidcraft_dir").or_else(|| path_setting(&raw, "solvecraft_dir")).unwrap_or_default();
    let split = match raw.get("fillet_split_edges").map(|s| s.trim()).filter(|s| !s.is_empty()) {
        None => 0,
        Some(s) => s.parse::<usize>().map_err(|_| {
            error!("The setting fillet_split_edges is {s:?}, not a whole number");
            ConversionError::new(format!("the setting fillet_split_edges must be a whole number of 0 or more, not {s:?}"))
        })?,
    };
    let config = Config { solidcraft_dir: folder, output_dir: path_setting(&raw, "output_dir"), fillet_split_edges: split };
    if !config.cli().is_file() {
        error!("None of {CLI_NAMES:?} found in {}", config.solidcraft_dir.display());
        return Err(ConversionError::new(format!(
            "{} not found in {} (set solidcraft_dir in the configuration, or pass --solidcraft-dir)",
            CLI_NAMES[0],
            config.solidcraft_dir.display()
        )));
    }
    info!(
        "Configuration from {}: SolidCraft in {}, output to {}, fillets split above {} edges",
        path.map_or("the command line".into(), |p| p.display().to_string()),
        config.cli().display(),
        config.output_dir.as_ref().map_or("the source's folder".into(), |p| p.display().to_string()),
        if config.fillet_split_edges == 0 { "no number of".into() } else { config.fillet_split_edges.to_string() }
    );
    Ok(config)
}
