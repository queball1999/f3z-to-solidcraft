use std::path::{Path, PathBuf};
use std::process::Command;

use log::{error, info};
use serde_json::{Value, json};

use crate::build::{Builder, Outcome, Status, slug};
use crate::config::Config;
use crate::document::{self, Document};
use crate::errors::ConversionError;
use crate::original::{self, Original};
use crate::progress::Progress;
use crate::session::Session;
use crate::solid::{Solid, measured};

/// Extension of a saved design.
pub const DESIGN_SUFFIX: &str = "sc";
/// Extensions a design may be saved under when asked for by name.
pub const DESIGN_SUFFIXES: [&str; 4] = ["sc", "solidcraft", "json", "solvecraft"];
/// The kinds of file a folder is searched for (lower case, without the dot).
pub const SOURCE_SUFFIXES: [&str; 3] = ["f3z", "f3d", "fcstd"];

/// How a part is rebuilt.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Route {
    /// Replay the timeline.
    History,
    /// Insert the original solid, without feature history.
    Exact,
}

/// One Fusion document being rebuilt, and what it has to match.
pub struct Part {
    pub doc: Document,
    pub original: Original,
    pub route: Route,
    pub outcomes: Vec<Outcome>,
    pub notes: Vec<String>,
    pub result: Option<Solid>,
}

/// Whether a path names a file the converter reads.
pub fn is_source(path: &Path) -> bool {
    path.extension().is_some_and(|e| SOURCE_SUFFIXES.iter().any(|s| e.eq_ignore_ascii_case(s)))
}

/// Whether a path names a FreeCAD file, read through SolidCraft's own import.
pub fn is_freecad(path: &Path) -> bool {
    path.extension().is_some_and(|e| e.eq_ignore_ascii_case("fcstd"))
}

/// Create the temporary folder one conversion works in.
pub fn make_work_folder() -> Result<PathBuf, ConversionError> {
    tempfile::Builder::new().prefix("f3z2sc-").tempdir().map(|d| d.keep()).map_err(|e| {
        error!("Could not create a temporary folder: {e}");
        ConversionError::new(format!("could not create a temporary folder: {e}"))
    })
}

/// Read every document of a Fusion file, with the progress Python shows for it.
fn read_parts(source: &Path, shown: &mut dyn Progress) -> Result<Vec<Part>, ConversionError> {
    let name = source.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
    shown.start(&format!("Opening {name}"))?;
    let docs = document::read(source)?;
    shown.expect(3 * docs.len())?;
    let mut parts = Vec::new();
    for doc in docs {
        shown.start(&format!("{}: reading the timeline", doc.name))?;
        let items = doc.dump["timeline"]["items"].as_array().map_or(0, Vec::len);
        let sketches = doc.dump["timeline"]["items"].as_array().map_or(0, |a| a.iter().filter(|i| i["objectType"] == "Sketch").count());
        let params: usize = ["user", "model"].iter().map(|k| doc.dump["parameters"][k].as_array().map_or(0, Vec::len)).sum();
        shown.expect(items)?;
        shown.finish(&format!("{}: {items} timeline steps, {sketches} sketches, {params} parameters", doc.name), "")?;
        parts.push(Part { doc, original: Original::default(), route: Route::History, outcomes: Vec::new(), notes: Vec::new(), result: None });
    }
    Ok(parts)
}

/// Build the whole design in a new session, each part by its route. Returns the session, which
/// holds the script that made it.
fn rebuild(config: &Config, parts: &mut [Part], work: &Path, shown: &mut dyn Progress) -> Result<Session, ConversionError> {
    let mut folders = vec![work.to_path_buf()];
    folders.extend(parts.iter().filter_map(|p| p.original.step.as_ref()?.parent().map(Path::to_path_buf)));
    folders.dedup();
    let mut session = Session::start(&config.cli(), &folders)?;
    for part in parts.iter_mut() {
        if let Err(e) = rebuild_part(config, &mut session, part, shown) {
            // Failed or cancelled part way: SolidCraft is not left running.
            session.close();
            return Err(e);
        }
    }
    Ok(session)
}

/// Build one part into the session.
fn rebuild_part(config: &Config, session: &mut Session, part: &mut Part, shown: &mut dyn Progress) -> Result<(), ConversionError> {
    if part.doc.linked {
        if let Err(e) = session.execute("component.create", json!({"name": part.doc.name}), true)? {
            error!("{}: its component could not be created: {e}", part.doc.name);
        }
    }
    let (outcomes, notes, result) = {
        let mut builder = Builder::new(session, shown, &part.doc, config.fillet_split_edges)?;
        match part.route {
            Route::History => builder.run()?,
            Route::Exact => builder.insert_original(part.original.step.as_deref())?,
        }
        let result = builder.result()?;
        (std::mem::take(&mut builder.outcomes), std::mem::take(&mut builder.notes), result)
    };
    part.outcomes = outcomes;
    part.notes = notes;
    part.result = result;
    if part.doc.linked {
        if let Err(e) = session.execute("component.activate", json!({"component": "root"}), true)? {
            error!("{}: the root component could not be made active again: {e}", part.doc.name);
        }
    }
    Ok(())
}

/// Why a rebuilt part is not its original, or an empty string when it is.
pub fn check(part: &Part) -> String {
    let Some(result) = &part.result else { return "no body was made".into() };
    match &part.original.reference {
        Some(reference) => result.differs_from(reference),
        None => "there is no original solid to check against".into(),
    }
}

/// The lines of the report about one part, as the Python converter writes them.
fn part_report(part: &Part) -> Vec<String> {
    let name = &part.doc.name;
    let mut lines = Vec::new();
    if part.route == Route::Exact {
        lines.push(format!("{name}: original solid inserted (no feature history)"));
    } else {
        let count = |s: Status| part.outcomes.iter().filter(|o| o.status == s).count();
        lines.push(format!(
            "{name}: {} timeline steps: {} as recorded, {} with parts inferred, {} failed, {} skipped",
            part.outcomes.len(),
            count(Status::Exact),
            count(Status::Inferred),
            count(Status::Failed),
            count(Status::Skipped)
        ));
        let width = part.outcomes.iter().map(|o| o.feature.chars().count()).max().unwrap_or(0);
        for (i, o) in part.outcomes.iter().enumerate() {
            lines.push(format!("  {:>3}  {:<width$}  {:<8}  {}", i + 1, o.feature, o.status.word(), o.detail));
        }
    }
    if let Some(r) = &part.result {
        lines.push(format!("    result: size {} mm, {}, {} faces", r.size_text(), r.volume_text(), r.faces));
    }
    if let Some(r) = &part.original.reference {
        lines.push(format!("    original: size {} mm, {}, {} faces", r.size_text(), r.volume_text(), r.faces));
    }
    let problem = check(part);
    lines.push(format!("    check: {}", if problem.is_empty() { "same volume and bounds as the original solid".to_owned() } else { format!("MISMATCH: {problem}") }));
    lines.extend(part.original.notes.iter().chain(&part.notes).map(|n| format!("    note: {n}")));
    lines.push(String::new());
    lines
}

/// The report of the whole run, ending with whether every part matches its original.
pub fn report(parts: &[Part]) -> String {
    let mut lines: Vec<String> = parts.iter().flat_map(part_report).collect();
    let consistent = parts.iter().all(|p| check(p).is_empty());
    lines.push(format!("RESULT: {}", if consistent { "every part matches its original" } else { "NOT every part matches its original" }));
    lines.join("\n")
}

/// Read a Fusion file and rebuild it in SolidCraft. Returns the parts with their outcomes, and the
/// commands that rebuilt the design.
pub fn convert(config: &Config, source: &Path, work: &Path, exact_on_mismatch: bool, shown: &mut dyn Progress) -> Result<(Vec<Part>, Vec<Value>), ConversionError> {
    shown.begin();
    let mut parts = read_parts(source, shown)?;
    for part in &mut parts {
        shown.start(&format!("{}: converting the original solid", part.doc.name))?;
        part.original = original::read(config, &part.doc.name, &part.doc.bytes, work, &slug(&part.doc.name));
        let found = part.original.reference.as_ref().map_or("not available".to_owned(), |r| format!("{} mm, {} faces", r.size_text(), r.faces));
        shown.finish(&format!("{}: original solid {found}", part.doc.name), "")?;
    }
    let mut session = rebuild(config, &mut parts, work, shown)?;
    let mut script = std::mem::take(&mut session.script);
    session.close();
    let mismatched: Vec<usize> = (0..parts.len()).filter(|&i| !check(&parts[i]).is_empty() && parts[i].original.step.is_some()).collect();
    if exact_on_mismatch && !mismatched.is_empty() {
        info!("Inserting the original solid for {:?}", mismatched.iter().map(|&i| &parts[i].doc.name).collect::<Vec<_>>());
        for &i in &mismatched {
            parts[i].route = Route::Exact;
        }
        // A second pass: parts that matched are replayed, the rest get their original solid.
        let steps: usize = parts.iter().map(|p| 1 + if p.route == Route::History { p.doc.dump["timeline"]["items"].as_array().map_or(0, Vec::len) } else { 1 }).sum();
        shown.expect(steps)?;
        let mut session = rebuild(config, &mut parts, work, shown)?;
        script = std::mem::take(&mut session.script);
        session.close();
    }
    shown.start("Done")?;
    Ok((parts, script))
}

/// Write the commands as a SolidCraft script; any STEP file it inserts is copied next to it.
pub fn write_script(commands: &[Value], source: &Path, path: &Path) -> Result<(), ConversionError> {
    let stem = path.file_name().map(|n| n.to_string_lossy().trim_end_matches(".script.json").to_owned()).unwrap_or_default();
    let mut written = Vec::new();
    for entry in commands {
        let mut entry = entry.clone();
        if entry["command"] == "file.insert_step"
            && let Some(step) = entry["params"]["path"].as_str().map(PathBuf::from)
        {
            let copy = path.with_file_name(format!("{stem}.{}", step.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default()));
            if copy != step {
                std::fs::copy(&step, &copy).map_err(|e| ConversionError::new(format!("could not copy {}: {e}", step.display())))?;
            }
            entry["params"]["path"] = json!(copy.display().to_string());
        }
        written.push(entry);
    }
    let name = source.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
    let script = json!({"description": format!("Rebuilt from {name} by f3z2sc (see the report)."), "commands": written});
    let text = serde_json::to_string_pretty(&script).map_err(|e| ConversionError::new(e.to_string()))?;
    std::fs::write(path, text).map_err(|e| {
        error!("Could not write the script {}: {e}", path.display());
        ConversionError::new(format!("could not write the script {}: {e}", path.display()))
    })?;
    info!("Wrote {} commands to {}", written.len(), path.display());
    Ok(())
}

/// Run a script through SolidCraft and save the design it builds.
pub fn save_design(config: &Config, script: &Path, design: &Path) -> Result<(), ConversionError> {
    let out = Command::new(config.cli())
        .arg("run")
        .arg(script)
        .arg("--save")
        .arg(design)
        .arg("--quiet")
        .output()
        .map_err(|e| ConversionError::new(format!("SolidCraft could not be run: {e}")))?;
    if !out.status.success() {
        let stderr = String::from_utf8_lossy(&out.stderr);
        error!("SolidCraft could not build {} from {} ({}): {stderr}", design.display(), script.display(), out.status);
        let tail: String = stderr.trim().chars().rev().take(500).collect::<Vec<_>>().into_iter().rev().collect();
        return Err(ConversionError::new(format!("SolidCraft could not save {}: {tail}", design.display())));
    }
    info!("Saved {}", design.display());
    Ok(())
}

/// Open a design in the SolidCraft desktop application.
pub fn open_design(config: &Config, design: &Path) -> Result<(), ConversionError> {
    Command::new(config.app()).arg(design).spawn().map_err(|e| {
        error!("Could not start {}: {e}", config.app().display());
        ConversionError::new(format!("could not start {}: {e}", config.app().display()))
    })?;
    info!("Opened {} in the SolidCraft UI", design.display());
    Ok(())
}

/// A design path with the design extension, unless it already has one of the accepted ones.
pub fn design_path(path: &Path) -> PathBuf {
    let ok = path.extension().is_some_and(|e| DESIGN_SUFFIXES.iter().any(|s| e.eq_ignore_ascii_case(s)));
    if ok { path.to_path_buf() } else { path.with_extension(DESIGN_SUFFIX) }
}

/// Where a design of `source` goes by default: the output folder, else beside the source.
pub fn default_design(config: &Config, source: &Path) -> PathBuf {
    let folder = config.output_dir.clone().unwrap_or_else(|| source.parent().map(Path::to_path_buf).unwrap_or_default());
    let stem = source.file_stem().map(|s| s.to_string_lossy().into_owned()).unwrap_or_default();
    folder.join(format!("{stem}.{DESIGN_SUFFIX}"))
}

/// Save the design, the script that builds it and the report, side by side.
pub fn save_result(config: &Config, source: &Path, commands: &[Value], text: &str, design: &Path, also_open: bool) -> Result<(), ConversionError> {
    let script = design.with_extension("script.json");
    let notes = design.with_extension("report.txt");
    if let Some(dir) = design.parent() {
        std::fs::create_dir_all(dir).map_err(|e| ConversionError::new(format!("could not create {}: {e}", dir.display())))?;
    }
    std::fs::write(&notes, format!("{text}\n")).map_err(|e| {
        error!("Could not write {}: {e}", notes.display());
        ConversionError::new(format!("could not write {}: {e}", notes.display()))
    })?;
    write_script(commands, source, &script)?;
    save_design(config, &script, design)?;
    println!("Saved {}\n      {}\n      {}", design.display(), script.display(), notes.display());
    if also_open {
        open_design(config, design)?;
    }
    Ok(())
}

/// Build the design in a temporary folder and open it in the UI.
pub fn open_result(config: &Config, source: &Path, commands: &[Value], work: &Path) -> Result<(), ConversionError> {
    let stem = source.file_stem().map(|s| s.to_string_lossy().into_owned()).unwrap_or_default();
    let script = work.join(format!("{stem}.script.json"));
    let design = work.join(format!("{stem}.{DESIGN_SUFFIX}"));
    write_script(commands, source, &script)?;
    save_design(config, &script, &design)?;
    open_design(config, &design)?;
    println!("Opened {} (a temporary copy; use Save As in the app to keep it)", design.display());
    Ok(())
}

/// The Fusion and FreeCAD files of a folder (and its subfolders when `recursive`), sorted by path.
pub fn find_sources(folder: &Path, recursive: bool) -> Result<Vec<PathBuf>, ConversionError> {
    fn walk(dir: &Path, recursive: bool, out: &mut Vec<PathBuf>) -> std::io::Result<()> {
        for entry in std::fs::read_dir(dir)? {
            let path = entry?.path();
            if path.is_dir() {
                if recursive {
                    walk(&path, recursive, out)?;
                }
            } else if is_source(&path) {
                out.push(path);
            }
        }
        Ok(())
    }
    let mut sources = Vec::new();
    walk(folder, recursive, &mut sources).map_err(|e| {
        error!("Could not list {}: {e}", folder.display());
        ConversionError::new(format!("could not list {}: {e}", folder.display()))
    })?;
    sources.sort();
    if sources.is_empty() {
        let where_ = if recursive { "or its subfolders" } else { "(use --recursive to look in subfolders)" };
        return Err(ConversionError::new(format!("no .f3z, .f3d or .FCStd file in {} {where_}", folder.display())));
    }
    info!("Found {} source files in {}{}", sources.len(), folder.display(), if recursive { " and its subfolders" } else { "" });
    Ok(sources)
}

/// What the bodies of a session measure (used by the FreeCAD route).
pub fn measure(session: &mut Session) -> Result<Option<Solid>, ConversionError> {
    Ok(measured(&session.bodies()?))
}
