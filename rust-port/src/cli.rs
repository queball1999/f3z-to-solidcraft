use std::collections::BTreeMap;
use std::io::{BufRead, IsTerminal, Write};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::AtomicBool;

use clap::Parser;
use log::{error, info};

use crate::config::{self, Config};
use crate::convert::{self, check, default_design, design_path, is_freecad, make_work_folder};
use crate::errors::ConversionError;
use crate::freecad;
use crate::progress::Terminal;

const ABOUT: &str = "\
Recreate a Fusion .f3z/.f3d design or a FreeCAD .FCStd file in SolidCraft, feature by feature.

The Fusion timeline is replayed as SolidCraft features: the same sketches,
extrudes, holes and fillets, in the same order and under the same names. Each
part is then measured against its original solid. A report lists what
became of every timeline step: rebuilt as recorded, rebuilt with parts inferred,
failed, or skipped.

A FreeCAD .FCStd file is read by SolidCraft's own FreeCAD import (0.42 and
newer), which rebuilds its sketches and features; the result is checked
against the file's solids the same way.";

const AFTER: &str = "\
examples:
  f3z2sc design.f3z                         convert, then ask whether to save or open
  f3z2sc design.f3z --save                  save next to design.f3z without asking
  f3z2sc design.f3z --save out\\part.sc --force
  f3z2sc bracket.FCStd --save               rebuild a FreeCAD file's history and save it
  f3z2sc design.f3z --open                  open a temporary copy in the SolidCraft UI
  f3z2sc design.f3z --save --exact-on-mismatch
  f3z2sc design.f3z --solidcraft-dir C:\\Tools\\solidcraft --output-dir D:\\Converted
  f3z2sc C:\\Archive --save                  convert every .f3z/.f3d in the folder
  f3z2sc C:\\Archive --recursive --save --output-dir D:\\Converted --force
  f3z2sc --gui                              open a window to drop files or folders on

saving writes three files side by side: NAME.sc (the design),
NAME.script.json (the commands that build it) and NAME.report.txt.";

/// The command line, as main.py takes it.
#[derive(Parser, Debug, Clone, Default)]
#[command(name = "f3z2sc", version, about = ABOUT, after_help = AFTER)]
pub struct Args {
    /// the Fusion .f3z or .f3d file or FreeCAD .FCStd file to convert, or a folder of them; optional with --gui
    #[arg(value_name = "SOURCE")]
    pub source: Option<PathBuf>,
    /// when SOURCE is a folder, convert the files in its subfolders too
    #[arg(long)]
    pub recursive: bool,
    /// open a window to drop files or folders on instead of converting at the terminal
    #[arg(long)]
    pub gui: bool,
    /// save the design, its script and the report without asking; PATH is the .sc file, for a single file only
    #[arg(long, value_name = "PATH", num_args = 0..=1, default_missing_value = "")]
    pub save: Option<String>,
    /// open the result in the SolidCraft UI; with --save, opens the saved design
    #[arg(long)]
    pub open: bool,
    /// overwrite an existing design instead of asking
    #[arg(long)]
    pub force: bool,
    /// for a part whose rebuilt history does not match the original solid, insert the original solid instead
    #[arg(long)]
    pub exact_on_mismatch: bool,
    /// YAML configuration file (default: config.yaml beside the program or in the project folder)
    #[arg(long, value_name = "FILE")]
    pub config: Option<PathBuf>,
    /// folder holding solidcraft-cli.exe and solidcraft.exe
    #[arg(long = "solidcraft-dir", alias = "solvecraft-dir", value_name = "DIR")]
    pub solidcraft_dir: Option<String>,
    /// folder saved designs go to (default: beside each source file)
    #[arg(long, value_name = "DIR")]
    pub output_dir: Option<String>,
    /// make a fillet or chamfer of more than N edges in groups of at most N (0 = off, the default)
    #[arg(long, value_name = "N")]
    pub fillet_split_edges: Option<String>,
    /// print Mitcad's decoded design of SOURCE as JSON and exit
    #[arg(long, hide = true)]
    pub dump: bool,
}

impl Args {
    /// The settings given on the command line, to override the configuration file's.
    pub fn overrides(&self) -> BTreeMap<String, String> {
        let mut m = BTreeMap::new();
        for (k, v) in [("solidcraft_dir", &self.solidcraft_dir), ("output_dir", &self.output_dir), ("fillet_split_edges", &self.fillet_split_edges)] {
            if let Some(v) = v {
                m.insert(k.to_owned(), v.clone());
            }
        }
        m
    }

    /// The configuration from the file and the command line.
    pub fn configuration(&self) -> Result<Config, ConversionError> {
        config::load(config::config_path(self.config.as_deref()).as_deref(), &self.overrides())
    }
}

/// Ask a question at the terminal; an empty answer when there is no input.
fn ask(question: &str) -> String {
    print!("{question}");
    let _ = std::io::stdout().flush();
    let mut line = String::new();
    match std::io::stdin().lock().read_line(&mut line) {
        Ok(0) | Err(_) => {
            error!("No input to read for the question {:?}; taking the default", question.trim());
            println!();
            String::new()
        }
        Ok(_) => line.trim().to_owned(),
    }
}

/// What to do with the result: `s` save, `o` open, anything else neither.
fn choose_action(args: &Args, many: bool) -> String {
    if args.save.is_some() {
        return "s".into();
    }
    if args.open {
        return "o".into();
    }
    if !std::io::stdin().is_terminal() {
        println!("{}", if many { "\nNothing will be saved: run again with --save or --open." } else { "\nNothing saved. Run again with --save [PATH] or --open." });
        return String::new();
    }
    let q = if many {
        "[s] save each design with its script   [o] open each in the SolidCraft UI   [n] report only: "
    } else {
        "\n[s] save the design with the script   [o] open in the SolidCraft UI   [q] quit: "
    };
    ask(q).to_lowercase().chars().take(1).collect()
}

/// Where the design is saved, asking when the terminal allows; None when an existing design is not overwritten.
fn choose_target(args: &Args, default: &Path, ask_path: bool) -> Option<PathBuf> {
    let mut target = args.save.as_ref().filter(|s| !s.is_empty()).map(PathBuf::from);
    if ask_path && args.save.is_none() && std::io::stdin().is_terminal() {
        let typed = ask(&format!("Save as [{}]: ", default.display())).trim_matches('"').to_owned();
        target = (!typed.is_empty()).then(|| PathBuf::from(typed));
    }
    let design = design_path(&target.unwrap_or_else(|| default.to_path_buf()));
    if design.exists() && !args.force {
        let yes = std::io::stdin().is_terminal() && ask(&format!("{} exists. Overwrite? [y/N]: ", design.display())).to_lowercase() == "y";
        if !yes {
            println!("Not overwritten (use --force).");
            info!("{} exists and was not overwritten", design.display());
            return None;
        }
    }
    Some(design)
}

/// Convert one Fusion or FreeCAD file, print its report, and save or open the result.
/// Returns whether the design matches its original.
fn convert_file(config: &Config, source: &Path, args: &Args, choice: Option<&str>, cancel: &Arc<AtomicBool>) -> Result<bool, ConversionError> {
    let mut shown = Terminal::new(cancel.clone());
    let work = make_work_folder()?;
    if is_freecad(source) {
        info!("Converting {} through SolidCraft's FreeCAD import", source.display());
        let stem = source.file_stem().map(|s| s.to_string_lossy().into_owned()).unwrap_or_default();
        let name = format!("{stem}.{}", convert::DESIGN_SUFFIX);
        let outcome = freecad::import(config, source, &work, &name, &mut shown)?;
        let text = freecad::report(&outcome);
        info!("Report for {}:\n{text}", source.display());
        println!("\n{text}");
        let decided = choice.is_some();
        let choice = choice.map(str::to_owned).unwrap_or_else(|| choose_action(args, false));
        if choice == "s" {
            if let Some(design) = choose_target(args, &default_design(config, source), !decided) {
                freecad::save(config, &outcome, &text, &design)?;
                println!("Saved {}", design.display());
                if args.open {
                    convert::open_design(config, &design)?;
                }
            }
        } else if choice == "o"
            && let Some(saved) = &outcome.saved
        {
            convert::open_design(config, saved)?;
            println!("Opened {} (a temporary copy; use Save As in the app to keep it)", saved.display());
        }
        return Ok(freecad::check(&outcome).is_empty());
    }
    info!("Converting {}", source.display());
    let (parts, commands) = convert::convert(config, source, &work, args.exact_on_mismatch, &mut shown)?;
    let text = convert::report(&parts);
    info!("Report for {}:\n{text}", source.display());
    println!("\n{text}");
    let decided = choice.is_some();
    let choice = choice.map(str::to_owned).unwrap_or_else(|| choose_action(args, false));
    if choice == "s" {
        if let Some(design) = choose_target(args, &default_design(config, source), !decided) {
            convert::save_result(config, source, &commands, &text, &design, args.open)?;
        }
    } else if choice == "o" {
        convert::open_result(config, source, &commands, &work)?;
    } else {
        info!("Nothing saved or opened");
    }
    Ok(parts.iter().all(|p| check(p).is_empty()))
}

/// Convert every file of a folder, carrying on past one that fails. Returns how many failed.
fn convert_folder(config: &Config, sources: &[PathBuf], args: &Args, cancel: &Arc<AtomicBool>) -> usize {
    println!("{} files to convert.", sources.len());
    let choice = choose_action(args, true);
    let mut results = Vec::new();
    for (n, source) in sources.iter().enumerate() {
        println!("\n[{}/{}] {}", n + 1, sources.len(), source.display());
        match convert_file(config, source, args, Some(&choice), cancel) {
            Ok(true) => results.push((source, "matches its original".to_owned())),
            Ok(false) => results.push((source, "converted; does NOT match its original (see its report)".to_owned())),
            Err(e) if e.is_cancel() => {
                results.push((source, "FAILED: cancelled".to_owned()));
                break;
            }
            Err(e) => {
                error!("Could not convert {}: {e}", source.display());
                eprintln!("error: {e}");
                results.push((source, format!("FAILED: {e}")));
            }
        }
    }
    let failed = results.iter().filter(|(_, o)| o.starts_with("FAILED")).count();
    let summary: Vec<String> = results.iter().map(|(s, o)| format!("  {}: {o}", s.file_name().map(|n| n.to_string_lossy()).unwrap_or_default())).collect();
    info!("Folder done: {} of {} converted\n{}", sources.len() - failed, sources.len(), summary.join("\n"));
    println!("\nSUMMARY: {} of {} files converted\n{}", sources.len() - failed, sources.len(), summary.join("\n"));
    failed
}

/// Convert the file or folder named on the command line. Returns how many files could not be converted.
pub fn run(args: &Args, cancel: &Arc<AtomicBool>) -> Result<usize, ConversionError> {
    let source = args.source.clone().ok_or_else(|| ConversionError::new("SOURCE is required unless --gui is given"))?;
    if source.is_file() {
        convert_file(&args.configuration()?, &source, args, None, cancel)?;
        return Ok(0);
    }
    if !source.is_dir() {
        return Err(ConversionError::new(format!("not a file or a folder: {}", source.display())));
    }
    if args.save.as_ref().is_some_and(|s| !s.is_empty()) {
        return Err(ConversionError::new("--save PATH names one design; for a folder use --save with --output-dir DIR"));
    }
    let config = args.configuration()?;
    let sources = convert::find_sources(&source, args.recursive)?;
    Ok(convert_folder(&config, &sources, args, cancel))
}
