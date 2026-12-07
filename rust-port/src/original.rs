use std::io::Cursor;
use std::path::{Path, PathBuf};
use std::process::Command;

use anyhow::{Context, Result};
use cadmpeg_codec_f3d::F3dCodec;
use cadmpeg_codec_step::{StepCodec, StepWriteOptions};
use cadmpeg_ir::codec::{Codec, DecodeOptions, EncodeInput, Encoder};
use log::{error, info};
use serde_json::Value;

use crate::config::Config;
use crate::solid::{Solid, measured};

/// A document's original solid: the STEP cadmpeg wrote of it, what SolidCraft measures that as,
/// and notes for the report.
#[derive(Default)]
pub struct Original {
    pub step: Option<PathBuf>,
    pub reference: Option<Solid>,
    pub notes: Vec<String>,
}

/// Decode a document with cadmpeg and write its bodies as STEP to `step`. Returns the notes worth
/// reporting: losses cadmpeg reports as errors, and surfaces it had to alter to write STEP.
fn write_step(bytes: &[u8], step: &Path, product: &str) -> Result<Vec<String>> {
    let decoded = F3dCodec.decode(&mut Cursor::new(bytes), &DecodeOptions::default()).context("cadmpeg could not read the document")?;
    let mut notes = Vec::new();
    let errors: std::collections::BTreeSet<String> = decoded
        .report()
        .losses
        .iter()
        .filter(|l| format!("{:?}", l.severity).eq_ignore_ascii_case("error"))
        .map(|l| l.code.to_string())
        .collect();
    if !errors.is_empty() {
        notes.push(format!("cadmpeg reported {} errors reading the original solid", errors.into_iter().collect::<Vec<_>>().join(", ")));
    }
    let options = StepWriteOptions { product_name: product.to_owned(), ..StepWriteOptions::default() };
    let plan = StepCodec { options }.plan(EncodeInput { ir: decoded.ir(), fidelity: None }).context("cadmpeg could not write STEP")?;
    let mut out = Vec::new();
    let report = plan.write_to(&mut out).context("cadmpeg could not write STEP")?;
    let altered: usize = report.losses.iter().filter(|l| l.code.to_string().contains("analytic-surface-normalized")).count();
    if altered > 0 {
        notes.push(format!(
            "cadmpeg altered surface(s) of the original solid to write it as STEP ({altered} report(s)); the original's volume, and so the check, can be off where those are"
        ));
    }
    std::fs::write(step, out).with_context(|| format!("writing {}", step.display()))?;
    Ok(notes)
}

/// Measure a STEP file with `solidcraft-cli eval`.
fn evaluate(config: &Config, step: &Path) -> Result<Option<Solid>> {
    let out = Command::new(config.cli()).arg("eval").arg(step).output().with_context(|| format!("running {}", config.cli().display()))?;
    let reply: Value = serde_json::from_slice(&out.stdout).with_context(|| format!("SolidCraft's eval of {} is not JSON", step.display()))?;
    Ok(measured(reply["bodies"].as_array().map(Vec::as_slice).unwrap_or_default()))
}

/// Read a document's original solid: written as STEP in-process by cadmpeg, then measured by SolidCraft.
pub fn read(config: &Config, name: &str, bytes: &[u8], work: &Path, slug: &str) -> Original {
    let mut out = Original::default();
    let step = work.join(format!("{slug}.step"));
    match write_step(bytes, &step, name) {
        Ok(notes) => out.notes.extend(notes),
        Err(e) => {
            error!("{name}: cadmpeg could not convert the original solid: {e:#}");
            out.notes.push("cadmpeg could not convert the original solid to STEP; nothing to check the rebuild against".into());
            return out;
        }
    }
    match evaluate(config, &step) {
        Ok(Some(solid)) => {
            if solid.volume.is_none() {
                out.notes.push(
                    "SolidCraft reads the original solid's STEP as open surfaces, not a closed solid, so it has no volume; only its bounds are checked".into(),
                );
            }
            info!("{name}: original solid {} mm, {} faces", solid.size_text(), solid.faces);
            out.reference = Some(solid);
            out.step = Some(step);
        }
        Ok(None) => out.notes.push("SolidCraft could not read the STEP of the original solid; nothing to check the rebuild against".into()),
        Err(e) => {
            error!("{name}: SolidCraft could not read {}: {e:#}", step.display());
            out.notes.push("SolidCraft could not read the STEP of the original solid; nothing to check the rebuild against".into());
        }
    }
    out
}
