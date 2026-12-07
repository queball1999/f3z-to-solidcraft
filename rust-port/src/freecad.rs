use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;

use log::{error, info, warn};
use serde_json::{Value, json};

use crate::build::Status;
use crate::config::Config;
use crate::convert::measure;
use crate::errors::ConversionError;
use crate::progress::Progress;
use crate::session::Session;
use crate::solid::Solid;

/// Seconds `solidcraft-cli script` is given to write a design's history as a script.
const SCRIPT_TIMEOUT: Duration = Duration::from_secs(300);

/// What became of one FreeCAD file opened in SolidCraft.
#[derive(Default)]
pub struct FreecadImport {
    pub source: PathBuf,
    /// "features" when SolidCraft rebuilt the sketches and features, "solids" when only the solids came in.
    pub history: String,
    pub features: u64,
    pub errors: u64,
    pub bodies: Vec<String>,
    pub warnings: Vec<String>,
    pub result: Option<Solid>,
    pub reference: Option<Solid>,
    /// The design as SolidCraft saved it, in the work folder.
    pub saved: Option<PathBuf>,
}

/// Copy the FreeCAD file into the work folder: SolidCraft's session only opens local files in folders it is told of.
fn copy_to_work(source: &Path, work: &Path) -> Result<PathBuf, ConversionError> {
    let local = work.join(source.file_name().unwrap_or_default());
    std::fs::copy(source, &local).map_err(|e| {
        error!("Could not copy {} to {}: {e}", source.display(), local.display());
        ConversionError::new(format!("could not copy {} to the work folder: {e}", source.display()))
    })?;
    Ok(local)
}

/// Open the FreeCAD file as the session's design, with its feature history or its solids alone.
fn open_file(session: &mut Session, path: &Path, history: &str) -> Result<Value, ConversionError> {
    match session.execute("doc.open", json!({"path": path, "history": history}), false)? {
        Ok(v) => Ok(v),
        Err(e) => {
            error!("SolidCraft could not open {} (history {history}): {e}", path.display());
            Err(ConversionError::new(format!("SolidCraft could not open {}: {e}", path.display())))
        }
    }
}

/// Open a FreeCAD file in SolidCraft with its feature history and save it as a design; its solids
/// are measured first, opened on their own, to check the rebuilt history against.
pub fn import(config: &Config, source: &Path, work: &Path, design_name: &str, shown: &mut dyn Progress) -> Result<FreecadImport, ConversionError> {
    info!("Importing {} through SolidCraft's FreeCAD reader", source.display());
    shown.begin();
    shown.expect(3)?;
    let local = copy_to_work(source, work)?;
    let file = source.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
    let mut out = FreecadImport { source: source.to_path_buf(), history: "solids".into(), ..FreecadImport::default() };
    let mut session = Session::start(&config.cli(), &[work.to_path_buf()])?;
    let run = (|| -> Result<(), ConversionError> {
        shown.start(&format!("{file}: reading its solids"))?;
        open_file(&mut session, &local, "solids")?;
        out.reference = measure(&mut session)?;
        shown.finish(&format!("{file}: solids {}", out.reference.as_ref().map_or("not measured".into(), Solid::size_text)), "")?;
        shown.start(&format!("{file}: rebuilding its sketches and features"))?;
        let opened = open_file(&mut session, &local, "features")?;
        out.history = opened["history"].as_str().unwrap_or("solids").to_owned();
        out.features = opened["features"].as_u64().unwrap_or(0);
        out.errors = opened["errors"].as_u64().unwrap_or(0);
        out.bodies = opened["bodies"].as_array().into_iter().flatten().filter_map(|b| b.as_str().map(str::to_owned)).collect();
        out.warnings = opened["warnings"].as_array().into_iter().flatten().map(|w| w.as_str().map_or_else(|| w.to_string(), str::to_owned)).collect();
        out.result = measure(&mut session)?;
        let status = if out.history == "features" && out.errors == 0 { Status::Exact } else { Status::Inferred };
        shown.finish(&format!("{file}: {} features, history {}", out.features, out.history), status.word())?;
        shown.start(&format!("{file}: saving"))?;
        let saved = work.join(design_name);
        match session.execute("file.save_as", json!({"path": saved}), false)? {
            Ok(_) if saved.is_file() => {}
            other => {
                let why = other.err().unwrap_or_default();
                error!("SolidCraft could not save {}: {why}", saved.display());
                return Err(ConversionError::new(format!("SolidCraft could not save {design_name}: {why}")));
            }
        }
        out.saved = Some(saved);
        shown.finish(&format!("{file}: saved"), "")?;
        Ok(())
    })();
    session.close();
    run?;
    for w in &out.warnings {
        warn!("{file}: {w}");
    }
    info!("{file}: history {}, {} features, {} failed, bodies {:?}", out.history, out.features, out.errors, out.bodies);
    Ok(out)
}

/// Why the rebuilt history is not the file's own solids, or an empty string when it is.
pub fn check(outcome: &FreecadImport) -> String {
    let Some(result) = &outcome.result else { return "no body was made".into() };
    if outcome.errors > 0 {
        return format!("{} of {} features failed to rebuild", outcome.errors, outcome.features);
    }
    match &outcome.reference {
        Some(r) => result.differs_from(r),
        None => "the file's solids could not be measured to check against".into(),
    }
}

/// The report of a FreeCAD file, as the Python converter writes it.
pub fn report(outcome: &FreecadImport) -> String {
    let name = outcome.source.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
    let how = if outcome.history == "features" {
        format!("{} features rebuilt from its history, {} failed", outcome.features, outcome.errors)
    } else {
        "solids only (SolidCraft could not rebuild its history to match the file; see the warnings)".into()
    };
    let mut lines = vec![format!("{name}: FreeCAD file, {how}"), format!("    bodies: {}", if outcome.bodies.is_empty() { "none".into() } else { outcome.bodies.join(", ") })];
    if let Some(r) = &outcome.result {
        lines.push(format!("    result: size {} mm, {}, {} faces", r.size_text(), r.volume_text(), r.faces));
    }
    if let Some(r) = &outcome.reference {
        lines.push(format!("    original: size {} mm, {}, {} faces", r.size_text(), r.volume_text(), r.faces));
    }
    let problem = check(outcome);
    lines.push(format!("    check: {}", if problem.is_empty() { "same volume and bounds as the file solids".to_owned() } else { format!("MISMATCH: {problem}") }));
    lines.extend(outcome.warnings.iter().map(|w| format!("    warning: {w}")));
    lines.push(String::new());
    lines.push(format!("RESULT: {}", if problem.is_empty() { "the design matches the file's solids" } else { "the design does NOT match the file's solids" }));
    lines.join("\n")
}

/// Write a saved design's history as a SolidCraft command script; false when SolidCraft cannot.
fn write_history_script(config: &Config, design: &Path, script: &Path) -> bool {
    let child = Command::new(config.cli()).arg("script").arg(design).arg("--out").arg(script).spawn();
    let mut child = match child {
        Ok(c) => c,
        Err(e) => {
            error!("SolidCraft could not be run to write the history of {}: {e}", design.display());
            return false;
        }
    };
    let deadline = std::time::Instant::now() + SCRIPT_TIMEOUT;
    loop {
        match child.try_wait() {
            Ok(Some(status)) => return status.success() && script.is_file(),
            Ok(None) if std::time::Instant::now() < deadline => std::thread::sleep(Duration::from_millis(100)),
            _ => {
                error!("SolidCraft did not write the history of {} within {} s", design.display(), SCRIPT_TIMEOUT.as_secs());
                let _ = child.kill();
                return false;
            }
        }
    }
}

/// Save the design, its history as a script and the report, side by side.
pub fn save(config: &Config, outcome: &FreecadImport, text: &str, design: &Path) -> Result<(), ConversionError> {
    let saved = outcome.saved.as_ref().ok_or_else(|| ConversionError::new(format!("{} was not saved by SolidCraft", outcome.source.display())))?;
    let script = design.with_extension("script.json");
    let notes = design.with_extension("report.txt");
    let local_script = saved.with_extension("script.json");
    let io = |e: std::io::Error| {
        error!("Could not write the result of {} to {}: {e}", outcome.source.display(), design.display());
        ConversionError::new(format!("could not write {}: {e}", design.display()))
    };
    if let Some(dir) = design.parent() {
        std::fs::create_dir_all(dir).map_err(io)?;
    }
    std::fs::write(&notes, format!("{text}\n")).map_err(io)?;
    std::fs::copy(saved, design).map_err(io)?;
    if write_history_script(config, saved, &local_script) {
        std::fs::copy(&local_script, &script).map_err(io)?;
    }
    info!("Saved {}", design.display());
    Ok(())
}
