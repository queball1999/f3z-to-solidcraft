pub mod features;
pub mod fonts;
pub mod nurbs;
pub mod params;
pub mod regions;
pub mod sketch;
pub mod solids;

use std::collections::{HashMap, HashSet};

use log::{error, info};
use serde_json::Value;

use crate::document::Document;
use crate::errors::ConversionError;
use crate::progress::Progress;
use crate::session::Session;
use crate::solid::{Solid, measured, py_list};
use sketch::Drawn;

/// How one timeline step came out, as the Python converter's report words it.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Status {
    /// Rebuilt from what the file records.
    Exact,
    /// Rebuilt, with some details worked out rather than read.
    Inferred,
    /// Could not be rebuilt.
    Failed,
    /// Feature type not rebuilt yet.
    Skipped,
}

impl Status {
    /// The word the report and the progress display print.
    pub fn word(self) -> &'static str {
        match self {
            Status::Exact => "exact",
            Status::Inferred => "inferred",
            Status::Failed => "FAILED",
            Status::Skipped => "skipped",
        }
    }
}

/// What became of one Fusion timeline entry.
#[derive(Clone, Debug)]
pub struct Outcome {
    pub feature: String,
    pub status: Status,
    pub detail: String,
}

/// Replays one document's timeline into a session.
pub struct Builder<'a> {
    session: &'a mut Session,
    shown: &'a mut dyn Progress,
    doc: &'a Document,
    /// Feature names get the document's name in front for a linked document.
    prefix: String,
    params: params::Params,
    /// Fusion sketch name to the sketch as drawn.
    sketches: HashMap<String, Drawn>,
    /// Names of the bodies that were there before this document was built.
    before: HashSet<String>,
    split_edges: usize,
    /// The step that already built the next one's edges, when two were made as one feature.
    merged_into: Option<String>,
    pub outcomes: Vec<Outcome>,
    pub notes: Vec<String>,
}

/// A name usable in a parameter name: letters, digits and underscores.
/// A body smaller than this (mm3), and a billionth of the largest, is a sliver a cut left.
const SLIVER_MM3: f64 = 1e-6;

pub fn slug(text: &str) -> String {
    let s: String = text.chars().map(|c| if c.is_alphanumeric() { c } else { '_' }).collect();
    let s = s.trim_matches('_').to_owned();
    if s.is_empty() { "doc".into() } else { s }
}

impl<'a> Builder<'a> {
    /// Get ready to rebuild a document in `session`.
    pub fn new(session: &'a mut Session, shown: &'a mut dyn Progress, doc: &'a Document, split_edges: usize) -> Result<Self, ConversionError> {
        let before = session.bodies()?.iter().filter_map(|b| b["name"].as_str().map(str::to_owned)).collect();
        let prefix = if doc.linked { format!("{}: ", doc.name) } else { String::new() };
        Ok(Builder {
            session,
            shown,
            doc,
            prefix,
            params: params::Params::default(),
            sketches: HashMap::new(),
            before,
            split_edges,
            merged_into: None,
            outcomes: Vec::new(),
            notes: Vec::new(),
        })
    }

    /// The bodies this document has made, as SolidCraft measures them.
    pub fn own_bodies(&mut self) -> Result<Vec<Value>, ConversionError> {
        Ok(self.session.bodies()?.into_iter().filter(|b| b["name"].as_str().is_some_and(|n| !self.before.contains(n))).collect())
    }

    /// What this document's bodies measure together now.
    pub fn result(&mut self) -> Result<Option<Solid>, ConversionError> {
        Ok(measured(&self.own_bodies()?))
    }

    /// The timeline items of the document.
    fn items(&self) -> Vec<Value> {
        self.doc.dump["timeline"]["items"].as_array().cloned().unwrap_or_default()
    }

    /// Create the document's parameters.
    pub fn parameters(&mut self) -> Result<(), ConversionError> {
        let prefix = if self.doc.linked { format!("{}_", slug(&self.doc.name)) } else { String::new() };
        self.params = params::create_all(self.session, &self.doc.dump, &prefix)?;
        self.notes.extend(self.params.refused.iter().cloned());
        Ok(())
    }

    /// Rebuild the document: its parameters, then each timeline entry in order.
    pub fn run(&mut self) -> Result<(), ConversionError> {
        let items = self.items();
        info!("{}: rebuilding {} timeline steps", self.doc.name, items.len());
        self.parameters()?;
        for (index, item) in items.iter().enumerate() {
            let name = item["name"].as_str().unwrap_or("?").to_owned();
            self.shown.start(&format!("{}: {name}", self.doc.name))?;
            let (status, detail) = match self.build(item, items.get(index + 1)) {
                Ok(r) => r,
                Err(e) => {
                    error!("{}: {name} could not be rebuilt: {e:#}", self.doc.name);
                    (Status::Failed, format!("{e:#}"))
                }
            };
            let mut detail = detail;
            if item["objectType"] != "Sketch"
                && let Some(solid) = self.result()?
            {
                let volume = solid.volume.map_or("open surfaces".to_owned(), |v| format!("{v:.0} mm3"));
                detail += &format!("  [now {} mm, {volume}]", py_list(&solid.size(), 4));
            }
            let log = if status == Status::Failed { log::Level::Error } else { log::Level::Info };
            log::log!(log, "{}: {name} {}: {detail}", self.doc.name, status.word());
            self.outcomes.push(Outcome { feature: name.clone(), status, detail });
            self.shown.finish(&format!("{}: {name}", self.doc.name), status.word())?;
        }
        self.remove_slivers()?;
        Ok(())
    }

    /// Remove the bodies of no real volume a cut can leave where SolidCraft's faces and the file's
    /// meet at a corner: Fusion keeps none, and they would widen the result's bounding box.
    fn remove_slivers(&mut self) -> Result<(), ConversionError> {
        let bodies = self.own_bodies()?;
        let volume = |b: &Value| b["volume_mm3"].as_f64().or_else(|| b["volume"].as_f64());
        let largest = bodies.iter().filter_map(volume).fold(0.0, f64::max);
        let slivers: Vec<String> = bodies
            .iter()
            .filter(|b| volume(b).is_some_and(|v| v.abs() < SLIVER_MM3 && v.abs() < largest * 1e-9))
            .filter_map(|b| b["name"].as_str().map(str::to_owned))
            .collect();
        if slivers.is_empty() {
            return Ok(());
        }
        match self.session.execute("solid.remove", serde_json::json!({"bodies": slivers, "name": "Remove slivers"}), true)? {
            Ok(_) => info!("{}: removed {} sliver bodies of no real volume: {}", self.doc.name, slivers.len(), slivers.join(", ")),
            Err(text) => error!("{}: the sliver bodies {} could not be removed: {text}", self.doc.name, slivers.join(", ")),
        }
        Ok(())
    }

    /// Rebuild the document by inserting its original solid (STEP), without feature history; its
    /// bodies are renamed after the document.
    pub fn insert_original(&mut self, step: Option<&std::path::Path>) -> Result<(), ConversionError> {
        let name = self.doc.name.clone();
        self.parameters()?;
        self.shown.start(&format!("{name}: inserting the original solid"))?;
        let path = step.map(|p| p.display().to_string()).unwrap_or_default();
        match self.session.execute("file.insert_step", serde_json::json!({"path": path, "name": format!("{name} (exact solid)")}), true)? {
            Ok(_) => self.shown.finish(&format!("{name}: original solid inserted"), "")?,
            Err(e) => {
                error!("{name}: the original solid could not be inserted: {e}");
                self.shown.finish(&format!("{name}: {e}"), Status::Failed.word())?;
            }
        }
        for (i, body) in self.own_bodies()?.iter().enumerate() {
            let wanted = if i == 0 { name.clone() } else { format!("{name} {}", i + 1) };
            if body["name"].as_str() != Some(wanted.as_str()) {
                if let Err(e) = self.session.execute("body.rename", serde_json::json!({"body": body["name"], "name": wanted}), true)? {
                    error!("{name}: body {} could not be renamed: {e}", body["name"]);
                }
            }
        }
        Ok(())
    }

    /// Rebuild one timeline entry.
    fn build(&mut self, item: &Value, next: Option<&Value>) -> anyhow::Result<(Status, String)> {
        let kind = item["objectType"].as_str().unwrap_or("unknown");
        let fusion_name = item["name"].as_str().unwrap_or("?");
        let name = format!("{}{fusion_name}", self.prefix);
        let detail = &item["detail"];
        if item["isSuppressed"].as_bool() == Some(true) {
            return Ok((Status::Skipped, "suppressed in the file".into()));
        }
        if item["isRolledBack"].as_bool() == Some(true) {
            return Ok((Status::Skipped, "after the timeline marker in the file".into()));
        }
        if let Some(by) = self.merged_into.take() {
            return Ok((Status::Exact, format!("its edges were made with {by}, as one feature")));
        }
        let partner = next.filter(|n| n["objectType"] == item["objectType"] && features::can_merge(detail, &n["detail"])).map(|n| &n["detail"]);
        let (session, params, split, sketches) = (&mut *self.session, &self.params, self.split_edges, &mut self.sketches);
        Ok(match kind {
            "Sketch" => {
                let (drawn, status, text) = sketch::build(session, &name, detail, params)?;
                sketches.insert(fusion_name.to_owned(), drawn);
                (status, text)
            }
            "ExtrudeFeature" if detail["profile"][0]["kind"] == "face" => features::face_extrude(session, &name, detail, params)?,
            "ExtrudeFeature" => match profile_sketch(sketches, detail) {
                Ok(drawn) => features::extrude(session, &name, detail, drawn, params)?,
                Err(why) => (Status::Failed, why),
            },
            "RevolveFeature" => match profile_sketch(sketches, detail) {
                Ok(drawn) => solids::revolve(session, &name, detail, drawn, sketches, params)?,
                Err(why) => (Status::Failed, why),
            },
            "SweepFeature" => match profile_sketch(sketches, detail) {
                Ok(drawn) => solids::sweep(session, &name, detail, drawn, sketches, params)?,
                Err(why) => (Status::Failed, why),
            },
            "ChamferFeature" | "FilletFeature" => {
                let (status, text, merged) = features::dressup(session, &name, detail, params, kind == "ChamferFeature", split, partner)?;
                if merged {
                    self.merged_into = Some(name.clone());
                }
                (status, text)
            }
            "HoleFeature" => solids::hole(session, &name, detail, params)?,
            "ShellFeature" => solids::shell(session, &name, detail, params)?,
            "CylinderFeature" | "SphereFeature" | "BoxFeature" => solids::primitive(session, &name, kind, detail, params)?,
            "ConstructionPlane" => solids::plane(session, &name, detail, params)?,
            "MoveFeature" => solids::moves(session, &name, detail)?,
            "CombineFeature" => solids::combine(session, &name, detail)?,
            "Canvas" => (Status::Skipped, "canvases (reference images) are not rebuilt".into()),
            "Occurrence" | "ComponentInsert" => (Status::Skipped, "placed components are not rebuilt; their bodies are in the original solid".into()),
            other => (Status::Skipped, format!("{other} features are not rebuilt yet")),
        })
    }

}

/// The drawn sketch an extrude, revolve or sweep takes its profile from, or why there is none.
fn profile_sketch<'s>(sketches: &'s HashMap<String, Drawn>, detail: &Value) -> Result<&'s Drawn, String> {
    let profile = &detail["profile"][0];
    match profile["sketch"].as_str() {
            Some(s) if !s.is_empty() => sketches.get(s).ok_or_else(|| format!("its sketch {s} was not drawn")),
            _ => Err(format!(
                "its profile is {} rather than a sketch region; not rebuilt yet",
                profile["kind"].as_str().or(profile["objectType"].as_str()).unwrap_or("not decoded")
            )),
        }
    }
