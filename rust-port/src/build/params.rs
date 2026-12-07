use std::collections::HashMap;

use log::{error, info};
use serde_json::{Value, json};

use crate::errors::ConversionError;
use crate::session::Session;

/// The design's parameters as created in SolidCraft: Fusion name to SolidCraft name.
#[derive(Default)]
pub struct Params {
    names: HashMap<String, String>,
    /// Parameters SolidCraft refused, with why.
    pub refused: Vec<String>,
    /// How many the file has.
    pub total: usize,
}

impl Params {
    /// The expression a feature or dimension field should get for a dump parameter reference:
    /// the parameter's name when it was created, else its own expression.
    pub fn expr(&self, reference: &Value) -> Option<String> {
        let name = reference.get("name").and_then(Value::as_str);
        if let Some(sc) = name.and_then(|n| self.names.get(n)) {
            return Some(sc.clone());
        }
        reference.get("expression").and_then(Value::as_str).map(str::to_owned)
    }

    /// The value of a dump parameter reference in mm (lengths) or degrees (angles).
    pub fn value(reference: &Value) -> Option<f64> {
        let v = reference.get("value")?.as_f64()?;
        Some(match reference.get("unit").and_then(Value::as_str) {
            Some("deg") | Some("rad") => v.to_degrees(),
            Some("") | None => v,
            _ => v * crate::units::MM_PER_CM,
        })
    }

    /// How many were created.
    pub fn created(&self) -> usize {
        self.names.len()
    }
}

/// Rewrite the parameter names in an expression to the names they get in SolidCraft.
fn rename(expression: &str, wanted: &HashMap<String, String>) -> String {
    let mut out = String::new();
    let mut word = String::new();
    let flush = |word: &mut String, out: &mut String| {
        if !word.is_empty() {
            out.push_str(wanted.get(word.as_str()).map_or(word.as_str(), String::as_str));
            word.clear();
        }
    };
    for c in expression.chars() {
        if c.is_alphanumeric() || c == '_' || (!word.is_empty() && c.is_ascii_digit()) {
            word.push(c);
        } else {
            flush(&mut word, &mut out);
            out.push(c);
        }
    }
    flush(&mut word, &mut out);
    out
}

/// Create one parameter; its expression may name parameters not created yet.
fn create_one(session: &mut Session, p: &Value, name: &str, expression: &str) -> Result<std::result::Result<(), String>, ConversionError> {
    let mut params = json!({"name": name, "expression": expression});
    if let Some(unit) = p["unit"].as_str().filter(|u| !u.is_empty()) {
        params["unit"] = json!(unit);
    }
    if let Some(comment) = p["comment"].as_str().filter(|c| !c.is_empty()) {
        params["comment"] = json!(comment);
    }
    Ok(session.execute("parameters.change", params, true)?.map(|_| ()))
}

/// Create the user and model parameters before any feature, so that sketch dimensions and
/// features can name them. A linked document's get its name as a prefix, and expressions are
/// rewritten to match. One that names a parameter not made yet is tried again after the others,
/// until a round makes no progress.
pub fn create_all(session: &mut Session, dump: &Value, prefix: &str) -> Result<Params, ConversionError> {
    let all: Vec<&Value> = ["user", "model"]
        .iter()
        .flat_map(|k| dump["parameters"][k].as_array().into_iter().flatten())
        .filter(|p| p["name"].as_str().is_some_and(|n| !n.is_empty()))
        .collect();
    let wanted: HashMap<String, String> =
        all.iter().filter_map(|p| p["name"].as_str()).map(|n| (n.to_owned(), format!("{prefix}{n}"))).collect();
    let mut out = Params { total: all.len(), ..Params::default() };
    let mut pending = all;
    loop {
        let mut left = Vec::new();
        let mut last = HashMap::new();
        for p in &pending {
            let name = p["name"].as_str().unwrap_or_default();
            let raw = p["expression"].as_str().unwrap_or_default();
            let expression = if prefix.is_empty() { raw.to_owned() } else { rename(raw, &wanted) };
            match create_one(session, p, &wanted[name], &expression)? {
                Ok(()) => {
                    out.names.insert(name.to_owned(), wanted[name].clone());
                }
                Err(text) => {
                    last.insert(name.to_owned(), text);
                    left.push(*p);
                }
            }
        }
        if left.is_empty() || left.len() == pending.len() {
            for p in &left {
                let name = p["name"].as_str().unwrap_or_default();
                let why = last.remove(name).unwrap_or_default();
                error!("Parameter {name} = {:?} was refused: {why}", p["expression"]);
                out.refused.push(format!("parameter {name} = {:?} was refused: {why}", p["expression"].as_str().unwrap_or_default()));
            }
            break;
        }
        pending = left;
    }
    info!("{} of {} parameters created", out.created(), out.total);
    Ok(out)
}
