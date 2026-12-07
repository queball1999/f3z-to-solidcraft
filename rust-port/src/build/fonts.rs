//! The installed fonts' capital heights: Fusion sizes sketch text by the font's size (its em),
//! SolidCraft by the height of its capitals, so a Fusion height is scaled by the font's ratio.

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::{Mutex, OnceLock};

use log::{debug, warn};

/// Capital height over em of a typical sans font, for a font that cannot be read.
const DEFAULT_CAP_RATIO: f64 = 0.72;

/// The font files Windows lists: lower-case family or full name to file.
#[cfg(windows)]
fn installed() -> HashMap<String, PathBuf> {
    use winreg::RegKey;
    use winreg::enums::{HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE};
    let windir = std::env::var_os("WINDIR").map(PathBuf::from).unwrap_or_else(|| PathBuf::from(r"C:\Windows"));
    let mut out = HashMap::new();
    for root in [HKEY_LOCAL_MACHINE, HKEY_CURRENT_USER] {
        let Ok(key) = RegKey::predef(root).open_subkey(r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts") else { continue };
        for (name, _) in key.enum_values().flatten() {
            let Ok(file) = key.get_value::<String, _>(&name) else { continue };
            let path = PathBuf::from(&file);
            let path = if path.is_absolute() { path } else { windir.join("Fonts").join(path) };
            // "Arial Bold (TrueType)", "Cambria & Cambria Math (TrueType)": each name before the kind.
            let names = name.rsplit_once(" (").map_or(name.as_str(), |(n, _)| n).to_owned();
            for n in names.split(" & ") {
                out.entry(n.trim().to_lowercase()).or_insert_with(|| path.clone());
            }
        }
    }
    out
}

#[cfg(not(windows))]
fn installed() -> HashMap<String, PathBuf> {
    HashMap::new()
}

/// Capital height over em of `font` as read from its file, else `None`.
fn read_ratio(font: &str) -> Option<f64> {
    static FILES: OnceLock<HashMap<String, PathBuf>> = OnceLock::new();
    let path = FILES.get_or_init(installed).get(&font.to_lowercase())?;
    let data = std::fs::read(path).ok()?;
    let face = ttf_parser::Face::parse(&data, 0).ok()?;
    let em = f64::from(face.units_per_em());
    let cap = face
        .capital_height()
        .filter(|h| *h > 0)
        .map(f64::from)
        .or_else(|| face.glyph_index('H').and_then(|g| face.glyph_bounding_box(g)).map(|b| f64::from(b.y_max)))?;
    let ratio = cap / em;
    debug!("Font {font} ({}): capitals {ratio:.3} of its em", path.display());
    (0.3..1.2).contains(&ratio).then_some(ratio)
}

/// Capital height over em of `font`, read once per font; a typical value when it cannot be read.
pub fn cap_ratio(font: &str) -> f64 {
    static CACHE: OnceLock<Mutex<HashMap<String, f64>>> = OnceLock::new();
    let cache = CACHE.get_or_init(Default::default);
    if let Some(r) = cache.lock().ok().and_then(|c| c.get(font).copied()) {
        return r;
    }
    let ratio = read_ratio(font).unwrap_or_else(|| {
        warn!("Font {font:?} could not be read; its text is sized as a typical font's");
        DEFAULT_CAP_RATIO
    });
    if let Ok(mut c) = cache.lock() {
        c.insert(font.to_owned(), ratio);
    }
    ratio
}
