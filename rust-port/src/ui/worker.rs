use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::AtomicBool;
use std::sync::mpsc::Sender;

use log::{error, info};

use crate::config::{self, Config};
use crate::convert::{self, check, is_freecad, is_source, make_work_folder};
use crate::errors::ConversionError;
use crate::freecad;
use crate::progress::{Channel, Event};

/// What became of one source file.
pub const CONVERTED: &str = "converted";
pub const MISMATCH: &str = "mismatch";
pub const NOT_SAVED: &str = "not saved";
pub const FAILED: &str = "failed";
pub const CANCELLED: &str = "cancelled";

/// What the window asks for: the sources and how to export them.
#[derive(Clone, Debug, Default)]
pub struct ConversionOptions {
    /// Files and folders, as dropped.
    pub items: Vec<PathBuf>,
    pub recursive: bool,
    pub force: bool,
    pub exact_on_mismatch: bool,
    pub also_open: bool,
    pub config_path: Option<PathBuf>,
    /// Settings that replace the configuration file's when not empty.
    pub overrides: BTreeMap<String, String>,
}

/// The files to convert: the dropped files, and the Fusion and FreeCAD files of the dropped folders, each once.
fn gather_sources(options: &ConversionOptions, shown: &Channel) -> Result<Vec<PathBuf>, ConversionError> {
    let mut sources: Vec<PathBuf> = Vec::new();
    for item in &options.items {
        if !item.is_dir() {
            sources.push(item.clone());
            continue;
        }
        match convert::find_sources(item, options.recursive) {
            Ok(found) => sources.extend(found),
            // One folder without files to convert does not stop the others.
            Err(e) => shown.send(Event::Noted(format!("Skipped: {e}"))),
        }
    }
    let mut seen = std::collections::HashSet::new();
    sources.retain(|s| seen.insert(s.clone()));
    if sources.is_empty() {
        return Err(ConversionError::new("there is no .f3z, .f3d or .FCStd file to convert"));
    }
    Ok(sources)
}

/// Convert one file and save the design, its script and the report. Returns the outcome, a sentence about it, and the design when saved.
fn convert_source(config: &Config, options: &ConversionOptions, source: &Path, shown: &mut Channel) -> Result<(&'static str, String, Option<PathBuf>), ConversionError> {
    let design = convert::default_design(config, source);
    // Asked before converting: a conversion takes minutes.
    if design.exists() && !options.force {
        info!("{} exists and was not overwritten", design.display());
        return Ok((NOT_SAVED, format!("{} exists (tick Overwrite existing designs)", design.display()), None));
    }
    let work = make_work_folder()?;
    let report_name = design.with_extension("report.txt").file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
    if is_freecad(source) {
        info!("Converting {} through SolidCraft's FreeCAD import", source.display());
        let name = design.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
        let outcome = freecad::import(config, source, &work, &name, shown)?;
        let text = freecad::report(&outcome);
        info!("Report for {}:\n{text}", source.display());
        freecad::save(config, &outcome, &text, &design)?;
        if options.also_open {
            convert::open_design(config, &design)?;
        }
        return Ok(if freecad::check(&outcome).is_empty() {
            (CONVERTED, format!("saved {}; it matches the file's solids", design.display()), Some(design))
        } else {
            (MISMATCH, format!("saved {}; it does NOT match the file's solids (see {report_name})", design.display()), Some(design))
        });
    }
    info!("Converting {}", source.display());
    let (parts, commands) = convert::convert(config, source, &work, options.exact_on_mismatch, shown)?;
    let text = convert::report(&parts);
    info!("Report for {}:\n{text}", source.display());
    convert::save_result(config, source, &commands, &text, &design, options.also_open)?;
    Ok(if parts.iter().all(|p| check(p).is_empty()) {
        (CONVERTED, format!("saved {}; it matches its original", design.display()), Some(design))
    } else {
        (MISMATCH, format!("saved {}; it does NOT match its original (see {report_name})", design.display()), Some(design))
    })
}

/// Read the configuration, list the files and convert them one after another, carrying on past one that fails.
pub fn run_conversion(options: ConversionOptions, mut shown: Channel) {
    info!("Window run started: {options:?}");
    let config = match config::load(options.config_path.as_deref(), &options.overrides) {
        Ok(c) => c,
        Err(e) => {
            error!("Window run stopped: {e}");
            shown.send(Event::Stopped(e.to_string()));
            return;
        }
    };
    let sources = match gather_sources(&options, &shown) {
        Ok(s) => s,
        Err(e) => {
            error!("Window run stopped: {e}");
            shown.send(Event::Stopped(e.to_string()));
            return;
        }
    };
    let mut saved = Vec::new();
    for (n, source) in sources.iter().enumerate() {
        if shown.cancelled() {
            info!("Cancelled before {}", source.display());
            break;
        }
        shown.send(Event::FileStarted(n + 1, sources.len(), source.display().to_string()));
        let (outcome, detail) = match convert_source(&config, &options, source, &mut shown) {
            Ok((outcome, detail, design)) => {
                saved.extend(design);
                (outcome, detail)
            }
            Err(e) if e.is_cancel() => {
                info!("Cancelled while converting {}", source.display());
                shown.send(Event::FileFinished(CANCELLED.into(), "nothing saved".into()));
                break;
            }
            Err(e) => {
                error!("Could not convert {}: {e}", source.display());
                (FAILED, e.to_string())
            }
        };
        shown.send(Event::FileFinished(outcome.into(), detail));
    }
    info!("Window run finished: {} of {} saved", saved.len(), sources.len());
    shown.send(Event::AllFinished(saved.len(), sources.len(), saved));
}

/// Sort dropped or chosen items into what can be converted (each with whether it is a folder), and count the rest.
pub fn check_sources(paths: &[PathBuf]) -> (Vec<(PathBuf, bool)>, usize) {
    let usable: Vec<(PathBuf, bool)> = paths
        .iter()
        .filter_map(|p| {
            if p.is_dir() {
                Some((p.clone(), true))
            } else if p.is_file() && is_source(p) {
                Some((p.clone(), false))
            } else {
                None
            }
        })
        .collect();
    let ignored = paths.len() - usable.len();
    (usable, ignored)
}

/// A cancel flag shared with a run.
pub fn cancel_flag() -> Arc<AtomicBool> {
    Arc::new(AtomicBool::new(false))
}

/// The configuration the window's fields describe, for opening a saved design.
pub fn window_config(config_path: Option<&Path>, overrides: &BTreeMap<String, String>) -> Result<Config, ConversionError> {
    config::load(config_path, overrides)
}

/// Run `f` on a new thread and send its result over `tx`.
pub fn spawn_check(paths: Vec<PathBuf>, tx: Sender<(Vec<(PathBuf, bool)>, usize, usize)>, id: usize, repaint: impl Fn() + Send + 'static) {
    std::thread::spawn(move || {
        let (usable, ignored) = check_sources(&paths);
        let _ = tx.send((usable, ignored, id));
        repaint();
    });
}
