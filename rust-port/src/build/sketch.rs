use std::collections::{BTreeMap, HashMap};

use anyhow::Result;
use log::{debug, warn};
use serde_json::{Value, json};

use super::params::Params;
use super::Status;
use crate::session::Session;
use super::nurbs::{Nurbs, ellipse_points};
use crate::units::{MM_PER_CM, cross, dist2, vec3, xy_mm, xyz_mm};

/// How far (mm) a SolidCraft point may be from a dump point and still be taken as it.
const POINT_MATCH_MM: f64 = 1e-4;
/// How far (mm) a point may move when the constraints and dimensions are solved before the report says so.
const DRIFT_MM: f64 = 1e-3;

/// A sketch as drawn in SolidCraft: its name and the ids its curves and points got there.
#[derive(Default)]
pub struct Drawn {
    pub name: String,
    /// Dump curve id (`c5`) to SolidCraft curve id (`l3`).
    pub curves: HashMap<String, String>,
    /// Dump point id (`p2`) to SolidCraft point id (`l3.end`, `origin`).
    pub points: HashMap<String, String>,
    /// The sketch as the dump has it.
    pub detail: Value,
    /// Dump text id (`t0`) to the link id SolidCraft gave the text (`j1`).
    pub texts: HashMap<String, String>,
}

/// What became of a sketch's constraints or dimensions.
#[derive(Default)]
struct Tally {
    done: usize,
    total: usize,
    /// Type name to how many this test has no translation for.
    unsupported: BTreeMap<String, usize>,
    /// Driven (reference) dimensions, left out.
    driven: usize,
    /// Refused by SolidCraft, or taken back because they moved the sketch.
    taken_back: usize,
}

impl Tally {
    /// One line for the report, such as `9 of 9 constraints`.
    fn summary(&self, what: &str) -> String {
        let mut s = format!("{} of {} {what}", self.done, self.total);
        if self.taken_back > 0 {
            s += &format!(" ({} refused or taken back as they moved the sketch)", self.taken_back);
        }
        if self.driven > 0 {
            s += &format!(" ({} driven left out)", self.driven);
        }
        if !self.unsupported.is_empty() {
            let kinds: Vec<String> = self.unsupported.iter().map(|(k, n)| format!("{k} x{n}")).collect();
            s += &format!(" (not translated: {})", kinds.join(", "));
        }
        s
    }
}

/// The plane argument of `sketch.create`: `XY` for the world XY plane, else origin and axes in mm.
fn plane(detail: &Value) -> Value {
    let frame = &detail["model_frame"];
    let origin = vec3(&frame["origin"]).unwrap_or_default();
    let x = vec3(&frame["x_axis"]).unwrap_or([1.0, 0.0, 0.0]);
    let y = vec3(&frame["y_axis"]).unwrap_or([0.0, 1.0, 0.0]);
    let is = |a: [f64; 3], b: [f64; 3]| a.iter().zip(b).all(|(p, q)| (p - q).abs() < 1e-12);
    if is(origin, [0.0; 3]) && is(x, [1.0, 0.0, 0.0]) && is(y, [0.0, 1.0, 0.0]) {
        return json!("XY");
    }
    json!({"origin": xyz_mm(origin), "x_dir": x, "y_dir": y})
}

/// Positions of a sketch's points by id, in cm.
fn point_positions(detail: &Value) -> HashMap<String, [f64; 3]> {
    detail["points"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|p| Some((p["id"].as_str()?.to_owned(), vec3(&p["xyz"])?)))
        .collect()
}

/// The stored position of a curve's end point `key` (`startSketchPoint`), else `fallback`.
fn end_at(curve: &Value, key: &str, points: &HashMap<String, [f64; 3]>, fallback: Option<[f64; 3]>) -> Option<[f64; 3]> {
    curve[key].as_str().and_then(|id| points.get(id).copied()).or(fallback)
}

/// The command that draws an arc: centre, start and end counter-clockwise in the sketch.
/// The ends are the sketch's own points, so they land exactly on the curves they meet.
fn arc_command(curve: &Value, points: &HashMap<String, [f64; 3]>) -> Option<(&'static str, Value)> {
    let g = &curve["geometry"];
    let c = vec3(&g["center"])?;
    let r = g["radius"].as_f64()?;
    let u = vec3(&g["referenceVector"])?;
    let n = vec3(&g["normal"]).unwrap_or([0.0, 0.0, 1.0]);
    let v = cross(n, u);
    let at = |a: f64| [c[0] + r * (a.cos() * u[0] + a.sin() * v[0]), c[1] + r * (a.cos() * u[1] + a.sin() * v[1]), 0.0];
    let (a0, a1) = (at(g["startAngle"].as_f64()?), at(g["endAngle"].as_f64()?));
    // Take the stored point nearest each computed end, so the arc meets the lines exactly.
    let ends: Vec<[f64; 3]> = ["startSketchPoint", "endSketchPoint"].iter().filter_map(|k| end_at(curve, k, points, None)).collect();
    let snap = |p: [f64; 3]| ends.iter().copied().min_by(|a, b| dist2(*a, p).total_cmp(&dist2(*b, p))).filter(|q| dist2(*q, p) < 1e-6).unwrap_or(p);
    let (mut s, mut e) = (snap(a0), snap(a1));
    // An arc about -z runs clockwise in the sketch: give its ends the other way round.
    if n[2] < 0.0 {
        std::mem::swap(&mut s, &mut e);
    }
    let centre = end_at(curve, "centerSketchPoint", points, Some(c))?;
    Some(("sketch.arc.center_point", json!({"center": xy_mm(centre), "start": xy_mm(s), "end": xy_mm(e)})))
}

/// How many pieces an elliptical arc or a rational spline is drawn through.
const APPROX_SAMPLES: usize = 24;

/// The commands that draw a spline: one control-point spline per Bezier piece of a polynomial
/// spline (exact), else a spline through points along it (close, not exact). The ends are put on
/// the sketch's own end points so the curve meets its neighbours. The flag says whether it is exact.
fn spline_commands(curve: &Value, points: &HashMap<String, [f64; 3]>) -> Option<(Vec<(&'static str, Value)>, bool)> {
    let n = Nurbs::from_dump(&curve["geometry"])?;
    let snap = |mut pts: Vec<[f64; 2]>| {
        if let (Some(s), Some(e)) = (end_at(curve, "startSketchPoint", points, None), end_at(curve, "endSketchPoint", points, None)) {
            let (first, last) = (pts[0], pts[pts.len() - 1]);
            let d = |a: [f64; 2], b: [f64; 3]| (a[0] - b[0]).hypot(a[1] - b[1]);
            let (s, e) = if d(first, s) + d(last, e) <= d(first, e) + d(last, s) { (s, e) } else { (e, s) };
            pts[0] = [s[0], s[1]];
            let k = pts.len() - 1;
            pts[k] = [e[0], e[1]];
        }
        pts
    };
    let mm = |p: [f64; 2]| json!([p[0] * MM_PER_CM, p[1] * MM_PER_CM]);
    if let Some(pieces) = n.bezier_pieces() {
        let count = pieces.len();
        let mut out = Vec::new();
        for (i, mut piece) in pieces.into_iter().enumerate() {
            // Only the curve's own ends are snapped; inner joints are shared by neighbouring pieces.
            let whole = snap(n.sample(1));
            if i == 0 {
                piece[0] = whole[0];
            }
            if i + 1 == count {
                let k = piece.len() - 1;
                piece[k] = whole[1];
            }
            let degree = piece.len() - 1;
            out.push(("sketch.spline.control_point", json!({"points": piece.into_iter().map(mm).collect::<Vec<_>>(), "degree": degree})));
        }
        return Some((out, true));
    }
    let through = snap(n.sample(APPROX_SAMPLES));
    Some((vec![("sketch.spline.fit_point", json!({"points": through.into_iter().map(mm).collect::<Vec<_>>()}))], false))
}

/// The commands that draw one curve, and whether they draw it exactly; None for a curve type not drawn.
fn curve_commands(curve: &Value, points: &HashMap<String, [f64; 3]>) -> Option<(Vec<(&'static str, Value)>, bool)> {
    let g = &curve["geometry"];
    let (mut commands, exact) = match curve["type"].as_str()? {
        "SketchLine" => {
            let s = end_at(curve, "startSketchPoint", points, vec3(&g["startPoint"]))?;
            let e = end_at(curve, "endSketchPoint", points, vec3(&g["endPoint"]))?;
            (vec![("sketch.line", json!({"points": [xy_mm(s), xy_mm(e)]}))], true)
        }
        "SketchCircle" => {
            let c = end_at(curve, "centerSketchPoint", points, vec3(&g["center"]))?;
            (vec![("sketch.circle.center", json!({"center": xy_mm(c), "radius": g["radius"].as_f64()? * MM_PER_CM}))], true)
        }
        "SketchArc" => (vec![arc_command(curve, points)?], true),
        "SketchEllipse" => {
            let c = end_at(curve, "centerSketchPoint", points, vec3(&g["center"]))?;
            let major = vec3(&g["majorAxis"])?;
            let len = major[0].hypot(major[1]);
            let a = g["majorRadius"].as_f64()?;
            let end = [c[0] + major[0] / len * a, c[1] + major[1] / len * a, 0.0];
            let minor = g["minorRadius"].as_f64()? * MM_PER_CM;
            (vec![("sketch.ellipse", json!({"center": xy_mm(c), "major": xy_mm(end), "minor_radius": minor, "axes": false}))], true)
        }
        "SketchEllipticalArc" => {
            let mut pts = ellipse_points(g, APPROX_SAMPLES)?;
            for (key, at) in [("startSketchPoint", 0usize), ("endSketchPoint", pts.len() - 1)] {
                if let Some(p) = end_at(curve, key, points, None) {
                    pts[at] = [p[0], p[1]];
                }
            }
            let mm: Vec<Value> = pts.into_iter().map(|p| json!([p[0] * MM_PER_CM, p[1] * MM_PER_CM])).collect();
            (vec![("sketch.spline.fit_point", json!({"points": mm}))], false)
        }
        "SketchFittedSpline" | "SketchFixedSpline" | "SketchControlPointSpline" => spline_commands(curve, points)?,
        _ => return None,
    };
    if curve["isConstruction"].as_bool() == Some(true) || curve["isCenterLine"].as_bool() == Some(true) {
        for (_, params) in &mut commands {
            params["construction"] = json!(true);
        }
    }
    Some((commands, exact))
}

/// Where `sketch.text` is to place a text the file sets in a box: the box's side or middle the
/// text is aligned to, measured along and across its baseline (`angle`, rad). Sketch cm in, mm out.
fn text_anchor(detail: &Value, text: &Value, angle: f64) -> Option<[f64; 2]> {
    let lines = text["definition"]["rectangleLines"].as_array()?;
    let mut corners = Vec::new();
    for line in lines {
        let id = line["id"].as_str()?;
        let curve = detail["curves"].as_array()?.iter().find(|c| c["id"] == id)?;
        for key in ["startPoint", "endPoint"] {
            corners.push(vec3(&curve["geometry"][key])?);
        }
    }
    if corners.is_empty() {
        return None;
    }
    let (u, v) = ([angle.cos(), angle.sin()], [-angle.sin(), angle.cos()]);
    let along = |p: &[f64; 3], d: [f64; 2]| p[0] * d[0] + p[1] * d[1];
    let span = |d: [f64; 2]| corners.iter().map(|p| along(p, d)).fold((f64::MAX, f64::MIN), |(lo, hi), x| (lo.min(x), hi.max(x)));
    let ((u0, u1), (v0, v1)) = (span(u), span(v));
    let a = match text["definition"]["horizontalAlignment"].as_str() {
        Some("LeftHorizontalAlignment") => u0,
        Some("RightHorizontalAlignment") => u1,
        _ => (u0 + u1) / 2.0,
    };
    let b = match text["definition"]["verticalAlignment"].as_str() {
        Some("TopVerticalAlignment") => v1,
        Some("BottomVerticalAlignment") => v0,
        _ => (v0 + v1) / 2.0,
    };
    Some([(a * u[0] + b * v[0]) * MM_PER_CM, (a * u[1] + b * v[1]) * MM_PER_CM])
}

/// Draw a sketch's texts with `sketch.text`; returns how many were drawn and how many there are.
/// The font's letters are SolidCraft's: width factors and the file's exact outlines are not kept.
fn draw_texts(session: &mut Session, detail: &Value, drawn: &mut Drawn) -> Result<(usize, usize)> {
    let texts = detail["texts"].as_array().cloned().unwrap_or_default();
    let mut made = 0;
    for text in &texts {
        let (Some(id), Some(words)) = (text["id"].as_str(), text["text"].as_str()) else { continue };
        let angle = text["angle"].as_f64().unwrap_or(0.0);
        // Fusion's height is the font's size; SolidCraft's the height of its capitals.
        let font = text["fontName"].as_str().filter(|f| !f.is_empty()).unwrap_or("Arial");
        let height = text["height"].as_f64().unwrap_or(0.5) * MM_PER_CM * super::fonts::cap_ratio(font);
        let mut p = json!({"text": words, "height": height, "angle": angle.to_degrees()});
        if let Some(at) = text_anchor(detail, text, angle) {
            let align = match text["definition"]["horizontalAlignment"].as_str() {
                Some("LeftHorizontalAlignment") => "left",
                Some("RightHorizontalAlignment") => "right",
                _ => "center",
            };
            let vertical = match text["definition"]["verticalAlignment"].as_str() {
                Some("TopVerticalAlignment") => "top",
                Some("BottomVerticalAlignment") => "bottom",
                _ => "middle",
            };
            p["at"] = json!(at);
            p["align"] = json!(align);
            p["vertical_align"] = json!(vertical);
        } else if let Some(pos) = vec3(&text["position"]) {
            p["at"] = xy_mm(pos);
        } else {
            continue;
        }
        if let Some(font) = text["fontName"].as_str().filter(|f| !f.is_empty()) {
            p["font"] = json!(font);
        }
        if text["_f3d"]["weight"].as_i64().is_some_and(|w| w >= 700) {
            p["bold"] = json!(true);
        }
        match session.execute("sketch.text", p, true)? {
            Ok(result) => {
                if let Some(link) = result["link"].as_str() {
                    drawn.texts.insert(id.to_owned(), link.to_owned());
                    made += 1;
                }
            }
            Err(why) => warn!("{}: sketch.text for {id} was refused: {why}", drawn.name),
        }
    }
    Ok((made, texts.len()))
}

/// Draw the texts of `drawn` again, alone in a new sketch on its plane, for an extrude of its
/// texts that other curves of the sketch cut into. Returns the new sketch, or why there is none.
pub fn text_sketch(session: &mut Session, drawn: &Drawn) -> Result<std::result::Result<Drawn, String>> {
    let name = format!("{}_text", drawn.name);
    let mut out = Drawn { name: name.clone(), detail: drawn.detail.clone(), ..Drawn::default() };
    if let Err(text) = session.execute("sketch.create", json!({"plane": plane(&drawn.detail), "name": name}), true)? {
        return Ok(Err(text));
    }
    let (made, _) = draw_texts(session, &drawn.detail, &mut out)?;
    if let Err(text) = session.execute("sketch.finish", json!({}), true)? {
        warn!("{name}: sketch.finish was refused: {text}");
    }
    Ok(if made == 0 { Err(format!("no text could be drawn in {name}")) } else { Ok(out) })
}

/// What became of a sketch's curves.
#[derive(Default)]
struct Curves {
    drawn: usize,
    refused: usize,
    /// Drawn close to the file's curve, not exactly (elliptical arcs, rational splines).
    approximated: usize,
    /// Type name to how many have no translation.
    skipped: BTreeMap<String, usize>,
}

/// Draw a sketch's curves, once each.
fn draw_curves(session: &mut Session, detail: &Value, drawn: &mut Drawn) -> Result<Curves> {
    let points = point_positions(detail);
    let mut out = Curves::default();
    for curve in detail["curves"].as_array().into_iter().flatten() {
        let id = curve["id"].as_str().unwrap_or_default();
        let Some((commands, exact)) = curve_commands(curve, &points) else {
            *out.skipped.entry(curve["type"].as_str().unwrap_or("?").to_owned()).or_insert(0) += 1;
            continue;
        };
        let mut ok = true;
        for (command, params) in commands {
            match session.execute(command, params, true)? {
                Ok(result) => {
                    if let Some(sc) = result["created"]["curves"][0].as_str() {
                        drawn.curves.entry(id.to_owned()).or_insert_with(|| sc.to_owned());
                    }
                }
                Err(text) => {
                    warn!("{}: {command} for {id} was refused: {text}", drawn.name);
                    ok = false;
                }
            }
        }
        if ok {
            out.drawn += 1;
            out.approximated += usize::from(!exact);
        } else {
            out.refused += 1;
        }
    }
    Ok(out)
}

/// SolidCraft's view of the active sketch (`sketch.inspect`).
fn inspect(session: &mut Session, name: &str) -> Result<Option<Value>> {
    Ok(session.execute("sketch.inspect", json!({"sketch": name}), false)?.ok())
}

/// Match each dump point to the SolidCraft point at the same place. Where several are there,
/// one on a curve the dump point belongs to wins, so line ends are not taken as the origin.
fn map_points(detail: &Value, inspected: &Value, drawn: &mut Drawn) {
    let sc_points: Vec<(String, [f64; 3])> = inspected["points"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|p| Some((p["id"].as_str()?.to_owned(), vec3(&p["at"])?)))
        .collect();
    for p in detail["points"].as_array().into_iter().flatten() {
        let (Some(id), Some(xyz)) = (p["id"].as_str(), vec3(&p["xyz"])) else { continue };
        let at = [xyz[0] * MM_PER_CM, xyz[1] * MM_PER_CM, 0.0];
        let own: Vec<&str> = p["connected"].as_array().into_iter().flatten().filter_map(|c| drawn.curves.get(c.as_str()?)).map(String::as_str).collect();
        let near: Vec<&(String, [f64; 3])> = sc_points.iter().filter(|(_, q)| dist2(*q, at) < POINT_MATCH_MM).collect();
        let pick = near
            .iter()
            .find(|(sc, _)| own.iter().any(|c| sc.split('.').next() == Some(*c)))
            .or_else(|| near.iter().find(|(sc, _)| own.is_empty() && sc == "origin"))
            .or_else(|| near.first());
        if let Some((sc, _)) = pick {
            drawn.points.insert(id.to_owned(), sc.clone());
        }
    }
}

/// A dump entity id (`p3`, `c5`) as the SolidCraft id it was drawn as.
fn entity(drawn: &Drawn, id: &str) -> Option<String> {
    if id.starts_with('p') { drawn.points.get(id).cloned() } else { drawn.curves.get(id).cloned() }
}

/// The command for one constraint: Ok(None) when it already holds, Err(type) when this test has no translation for it.
fn constraint_command(c: &Value, drawn: &Drawn) -> std::result::Result<Option<(String, Value)>, String> {
    let kind = c["type"].as_str().unwrap_or("?");
    let ids: Vec<&str> = c["refs"]["entities"].as_array().into_iter().flatten().filter_map(Value::as_str).collect();
    let sc: Option<Vec<String>> = ids.iter().map(|i| entity(drawn, i)).collect();
    let sc = sc.ok_or_else(|| format!("{kind} on undrawn geometry"))?;
    let pair = || -> std::result::Result<Value, String> {
        match sc.as_slice() {
            [a, b] => Ok(json!({"a": a, "b": b})),
            _ => Err(format!("{kind} with {} entities", sc.len())),
        }
    };
    let command = match kind {
        "HorizontalConstraint" | "VerticalConstraint" => {
            let name = if kind.starts_with('H') { "horizontal" } else { "vertical" };
            let params = if sc.len() == 1 { json!({"line": sc[0]}) } else { json!({"points": sc}) };
            return Ok(Some((format!("sketch.constraint.{name}"), params)));
        }
        "CoincidentConstraint" if sc.len() == 2 && sc[0] == sc[1] => return Ok(None),
        "CoincidentConstraint" => "coincident",
        "PerpendicularConstraint" => "perpendicular",
        "ParallelConstraint" => "parallel",
        "CollinearConstraint" => "collinear",
        "TangentConstraint" => "tangent",
        "EqualConstraint" => "equal",
        "ConcentricConstraint" => "concentric",
        "MidPointConstraint" => "midpoint",
        _ => return Err(kind.to_owned()),
    };
    Ok(Some((format!("sketch.constraint.{command}"), pair()?)))
}

/// A drawn curve further than this (mm) from where it was is one a constraint moved.
const MOVED_MM: f64 = 1e-4;

/// Every curve's numbers as SolidCraft lists them: its ends, centre and radius.
fn curve_positions(inspected: &Value) -> HashMap<String, Vec<f64>> {
    inspected["curves"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|c| {
            let mut v: Vec<f64> = ["start_at", "end_at", "center_at"].iter().flat_map(|k| c[*k].as_array().into_iter().flatten().filter_map(Value::as_f64)).collect();
            v.extend(c["radius"].as_f64());
            Some((c["id"].as_str()?.to_owned(), v))
        })
        .collect()
}

/// Whether any curve moved from `shape` (or is gone) in the sketch as it now stands.
fn moved(session: &mut Session, name: &str, shape: &HashMap<String, Vec<f64>>) -> Result<bool> {
    let Some(now) = inspect(session, name)? else { return Ok(true) };
    let after = curve_positions(&now);
    Ok(shape.iter().any(|(id, before)| after.get(id).is_none_or(|a| a.len() != before.len() || a.iter().zip(before).any(|(x, y)| (x - y).abs() > MOVED_MM))))
}

/// Add one constraint or dimension, keeping it only if it solves and the sketch stays where the
/// file draws it; otherwise it is undone and left out of the script. Returns whether it was kept.
fn keep(session: &mut Session, name: &str, shape: &HashMap<String, Vec<f64>>, command: &str, params: Value) -> Result<bool> {
    let result = match session.execute(command, params, true)? {
        Ok(r) => r,
        Err(text) => {
            debug!("{name}: {command} refused: {text}");
            return Ok(false);
        }
    };
    let solved = result["sketch"]["solved"].as_bool().unwrap_or(true);
    if solved && !moved(session, name, shape)? {
        return Ok(true);
    }
    debug!("{name}: {command} taken back: {}", if solved { "it moved the sketch" } else { "it could not be solved" });
    session.undo()?;
    session.script.pop();
    Ok(false)
}

/// Carry a sketch's constraints over, one command each.
fn constrain(session: &mut Session, detail: &Value, drawn: &Drawn, shape: &HashMap<String, Vec<f64>>) -> Result<Tally> {
    let mut tally = Tally::default();
    for c in detail["constraints"].as_array().into_iter().flatten() {
        tally.total += 1;
        match constraint_command(c, drawn) {
            Ok(None) => tally.done += 1,
            Ok(Some((command, params))) => {
                if keep(session, &drawn.name, shape, &command, params)? {
                    tally.done += 1;
                } else {
                    tally.taken_back += 1;
                }
            }
            Err(kind) => *tally.unsupported.entry(kind).or_insert(0) += 1,
        }
    }
    Ok(tally)
}

/// SolidCraft's dimension type for a dump dimension, or None when this test has no translation.
fn dimension_type(d: &Value) -> Option<&'static str> {
    Some(match d["type"].as_str()? {
        "SketchLinearDimension" => match d["props"]["orientation"].as_str() {
            Some("HorizontalDimensionOrientation") => "horizontal",
            Some("VerticalDimensionOrientation") => "vertical",
            _ => "distance",
        },
        "SketchOffsetDimension" => "distance",
        "SketchDiameterDimension" => "diameter",
        "SketchRadialDimension" => "radius",
        "SketchAngularDimension" => "angle",
        _ => return None,
    })
}

/// Carry a sketch's dimensions over on the entities the file names, driven by the file's parameters.
fn dimension(session: &mut Session, detail: &Value, drawn: &Drawn, params: &Params, shape: &HashMap<String, Vec<f64>>) -> Result<Tally> {
    let mut tally = Tally::default();
    for d in detail["dimensions"].as_array().into_iter().flatten() {
        tally.total += 1;
        let kind = d["type"].as_str().unwrap_or("?");
        if d["isDriving"].as_bool() == Some(false) {
            tally.driven += 1;
            continue;
        }
        let Some(typ) = dimension_type(d) else {
            *tally.unsupported.entry(kind.to_owned()).or_insert(0) += 1;
            continue;
        };
        let ids: Vec<&str> = d["refs"]["entities"].as_array().into_iter().flatten().filter_map(Value::as_str).collect();
        let Some(entities) = ids.iter().map(|i| entity(drawn, i)).collect::<Option<Vec<_>>>() else {
            *tally.unsupported.entry(format!("{kind} on undrawn geometry")).or_insert(0) += 1;
            continue;
        };
        let value = if d["parameter"].is_object() { params.expr(&d["parameter"]) } else { d["_f3d"]["expression"].as_str().map(str::to_owned) };
        let mut p = json!({"entities": entities, "type": typ, "if_redundant": "driven", "scale_sketch": false});
        if let Some(v) = value {
            p["value"] = json!(v);
        }
        if let Some(t) = vec3(&d["textPosition"]) {
            p["text_at"] = xy_mm(t);
        }
        if keep(session, &drawn.name, shape, "sketch.dimension", p)? {
            tally.done += 1;
        } else {
            tally.taken_back += 1;
        }
    }
    Ok(tally)
}

/// The largest distance (mm) any mapped point moved from where the file has it.
fn drift(detail: &Value, inspected: &Value, drawn: &Drawn) -> f64 {
    let now: HashMap<&str, [f64; 3]> =
        inspected["points"].as_array().into_iter().flatten().filter_map(|p| Some((p["id"].as_str()?, vec3(&p["at"])?))).collect();
    point_positions(detail)
        .iter()
        .filter_map(|(id, xyz)| {
            let at = now.get(drawn.points.get(id)?.as_str())?;
            Some(dist2(*at, [xyz[0] * MM_PER_CM, xyz[1] * MM_PER_CM, 0.0]))
        })
        .fold(0.0, f64::max)
}

/// Rebuild one sketch: its plane, curves, constraints and dimensions.
/// Returns the drawn sketch, its status and the report's detail line.
pub fn build(session: &mut Session, name: &str, detail: &Value, params: &Params) -> Result<(Drawn, Status, String)> {
    let mut drawn = Drawn { name: name.to_owned(), detail: detail.clone(), ..Drawn::default() };
    if let Err(text) = session.execute("sketch.create", json!({"plane": plane(detail), "name": name}), true)? {
        return Ok((drawn, Status::Failed, text));
    }
    let curves = draw_curves(session, detail, &mut drawn)?;
    let inspected = inspect(session, name)?;
    if let Some(i) = &inspected {
        map_points(detail, i, &mut drawn);
    }
    let shape = inspected.as_ref().map(curve_positions).unwrap_or_default();
    let constraints = constrain(session, detail, &drawn, &shape)?;
    let dimensions = dimension(session, detail, &drawn, params, &shape)?;
    let moved = inspect(session, name)?.map(|i| drift(detail, &i, &drawn)).unwrap_or(0.0);
    let (texts, text_total) = draw_texts(session, detail, &mut drawn)?;
    if let Err(text) = session.execute("sketch.finish", json!({}), true)? {
        warn!("{name}: sketch.finish was refused: {text}");
    }
    let total = detail["curves"].as_array().map_or(0, Vec::len);
    let mut text = format!("{} of {total} curves on its own plane", curves.drawn);
    if curves.refused > 0 {
        text += &format!(", {} refused", curves.refused);
    }
    if curves.approximated > 0 {
        text += &format!(", {} drawn through points on them (elliptical arcs and rational splines have no exact SolidCraft curve)", curves.approximated);
    }
    if !curves.skipped.is_empty() {
        let kinds: Vec<String> = curves.skipped.iter().map(|(k, n)| format!("{k} x{n}")).collect();
        text += &format!(", not drawn: {}", kinds.join(", "));
    }
    text += &format!("; {}; {}", constraints.summary("constraints"), dimensions.summary("dimensions"));
    if moved > DRIFT_MM {
        text += &format!("; geometry moved up to {moved:.4} mm when solved");
    }
    if text_total > 0 {
        text += &format!("; {texts} of {text_total} texts in SolidCraft's letters of the file's font and size");
    }
    let status = if total > 0 && curves.drawn == 0 {
        Status::Failed
    } else if curves.refused > 0 || curves.approximated > 0 || !curves.skipped.is_empty() || moved > DRIFT_MM || text_total > 0 {
        Status::Inferred
    } else {
        Status::Exact
    };
    Ok((drawn, status, text))
}
