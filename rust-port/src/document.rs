use std::io::Read;
use std::path::Path;

use log::{error, info};
use serde_json::Value;

use crate::errors::ConversionError;

/// One Fusion document of a source file: its decoded design and its own bytes.
pub struct Document {
    /// Its name, as Fusion shows it (the file's name for a lone .f3d).
    pub name: String,
    /// Mitcad's label (`name.f3d`, or `package.f3z!<entry>`).
    pub label: String,
    /// Whether the root design inserts it (it is built as a component first).
    pub linked: bool,
    /// Mitcad's decoded design.
    pub dump: Value,
    /// The document's .f3d bytes, for cadmpeg.
    pub bytes: Vec<u8>,
}

/// The file's name without its extension.
fn stem(path: &Path) -> String {
    path.file_stem().map(|s| s.to_string_lossy().into_owned()).unwrap_or_default()
}

/// The bytes of the `.f3d` entry of a package whose name starts with `prefix`.
fn package_entry(path: &Path, prefix: &str) -> Result<(String, Vec<u8>), ConversionError> {
    let file = std::fs::File::open(path).map_err(|e| ConversionError::new(format!("could not open {}: {e}", path.display())))?;
    let mut zip = zip::ZipArchive::new(file).map_err(|e| ConversionError::new(format!("could not open {}: {e}", path.display())))?;
    let name = zip
        .file_names()
        .find(|n| n.starts_with(prefix) && n.to_lowercase().ends_with(".f3d"))
        .map(str::to_owned)
        .ok_or_else(|| ConversionError::new(format!("{} has no .f3d entry {prefix}", path.display())))?;
    let mut bytes = Vec::new();
    zip.by_name(&name)
        .and_then(|mut e| e.read_to_end(&mut bytes).map_err(Into::into))
        .map_err(|e| ConversionError::new(format!("could not unpack {name} from {}: {e}", path.display())))?;
    Ok((name, bytes))
}

/// Read every 3D design of a .f3z or .f3d file: linked documents first, the root last, as the
/// root inserts them before it uses them.
pub fn read(path: &Path) -> Result<Vec<Document>, ConversionError> {
    info!("Opening {}", path.display());
    let package = mitcad_f3d::design::package(path).map_err(|e| {
        error!("Could not open {}: {e}", path.display());
        ConversionError::new(format!("could not open {}: {e}", path.display()))
    })?;
    let is_package = path.extension().is_some_and(|e| e.eq_ignore_ascii_case("f3z"));
    let root = package.root.clone();
    let mut docs = Vec::new();
    for doc in package.documents() {
        let doc = doc.map_err(|e| ConversionError::new(format!("could not open a document of {}: {e}", path.display())))?;
        let label = doc.label().to_owned();
        let design = mitcad_f3d::design::decode_document(&doc, &label).map_err(|e| {
            error!("Could not decode {label}: {e}");
            ConversionError::new(format!("could not read {label}: {e}"))
        })?;
        let Some(dump) = design.dump else {
            info!("{label}: no design segment; left out");
            continue;
        };
        let dump = serde_json::to_value(dump).map_err(|e| ConversionError::new(format!("{label}: {e}")))?;
        let (name, bytes) = if is_package {
            let prefix = label.rsplit('!').next().unwrap_or_default();
            let (entry, bytes) = package_entry(path, prefix)?;
            let described = package.described.iter().find(|(l, _)| *l == label).and_then(|(_, d)| d.name.clone());
            (described.unwrap_or_else(|| stem(Path::new(&entry))), bytes)
        } else {
            (stem(path), std::fs::read(path).map_err(|e| ConversionError::new(format!("could not read {}: {e}", path.display())))?)
        };
        docs.push(Document { name, label, linked: false, dump, bytes });
    }
    if docs.is_empty() {
        error!("{} holds no 3D design", path.display());
        let what = if is_package { "only electronics or other documents" } else { "no design segment" };
        return Err(ConversionError::new(format!("{} holds no 3D design to convert ({what})", path.display())));
    }
    // The root design is the one the package's manifest names; an electronics package's root is
    // its project, so its 3D model (the first design) stands in for it.
    let main = root.as_ref().and_then(|r| docs.iter().position(|d| &d.label == r)).unwrap_or(0);
    let main_doc = docs.remove(main);
    for d in &mut docs {
        d.linked = true;
    }
    docs.push(main_doc);
    info!("{}: {} design(s): {:?}", path.display(), docs.len(), docs.iter().map(|d| &d.name).collect::<Vec<_>>());
    Ok(docs)
}
