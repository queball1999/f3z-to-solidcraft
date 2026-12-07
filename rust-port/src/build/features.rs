use anyhow::Result;
use log::warn;
use serde_json::{Map, Value, json};

use super::params::Params;
use super::regions;
use super::solids::operation;
use super::Status;
use crate::session::Session;
use super::sketch::Drawn;
use crate::units::{vec3, xyz_mm};

/// A distance field: the parameter's name, negated when its value is negative, and whether it was.
fn signed(reference: &Value, params: &Params) -> Option<(String, bool)> {
    let e = params.expr(reference)?;
    let negative = reference["value"].as_f64().is_some_and(|v| v < 0.0);
    Some((if negative { format!("-({e})") } else { e }, negative))
}

/// The extent fields of `solid.extrude`, or why this test cannot give them.
fn extent(detail: &Value, params: &Params) -> std::result::Result<Map<String, Value>, String> {
    let mut out = Map::new();
    let one = &detail["extentOne"];
    match (detail["extentType"].as_str(), one["_type"].as_str()) {
        (Some("OneSideFeatureExtentType"), Some("DistanceExtentDefinition")) => {
            let (d, negative) = signed(&one["distance"], params).ok_or("no distance")?;
            out.insert("distance".into(), json!(d));
            if negative {
                out.insert("direction".into(), json!("negative"));
            }
        }
        (Some("OneSideFeatureExtentType"), Some("ThroughAllExtentDefinition")) => {
            out.insert("through_all".into(), json!(true));
            if one["isPositiveDirection"].as_bool() == Some(false) {
                out.insert("direction".into(), json!("negative"));
            }
        }
        (Some("SymmetricFeatureExtentType"), _) => {
            out.insert("distance".into(), json!(params.expr(&one["distance"]).ok_or("no distance")?));
            out.insert("direction".into(), json!("symmetric"));
            if one["isFullLength"].as_bool() != Some(true) {
                out.insert("convention".into(), json!("legacy_per_side"));
            }
        }
        (Some("TwoSidesFeatureExtentType"), Some("DistanceExtentDefinition")) if detail["extentTwo"]["_type"] == "DistanceExtentDefinition" => {
            let (d, negative) = signed(&one["distance"], params).ok_or("no distance")?;
            out.insert("distance".into(), json!(d));
            if negative {
                out.insert("direction".into(), json!("negative"));
            }
            out.insert("distance2".into(), json!(params.expr(&detail["extentTwo"]["distance"]).ok_or("no second distance")?));
        }
        (kind, def) => return Err(format!("extent {} / {} not translated", kind.unwrap_or("?"), def.unwrap_or("?"))),
    }
    if detail["taperAngleOne"]["value"].as_f64().is_some_and(|v| v != 0.0) {
        out.insert("taper".into(), json!(params.expr(&detail["taperAngleOne"])));
    }
    Ok(out)
}

/// Rebuild an extrude on the regions the file names. `drawn` is the sketch it extrudes.
pub fn extrude(session: &mut Session, name: &str, detail: &Value, drawn: &Drawn, params: &Params) -> Result<(Status, String)> {
    if detail["isThinExtrude"].as_bool() == Some(true) {
        return Ok((Status::Skipped, "thin extrude not translated".into()));
    }
    let Some(op) = detail["operation"].as_str().and_then(operation) else {
        return Ok((Status::Failed, format!("operation {} not translated", detail["operation"])));
    };
    if let Some(texts) = detail["_f3d_text_profiles"]["texts"].as_array().filter(|_| detail["_f3d_text_profiles"]["only"] == true) {
        return text_extrude(session, name, detail, drawn, params, op, texts);
    }
    if detail["_f3d_profile_loops"].as_array().is_none_or(Vec::is_empty) {
        return Ok((Status::Failed, "the file names no profile loops".into()));
    }
    let Ok(inspected) = session.execute("sketch.inspect", json!({"sketch": drawn.name}), false)? else {
        return Ok((Status::Failed, format!("SolidCraft cannot inspect {}", drawn.name)));
    };
    let (picked, missing) = regions::pick(&detail["_f3d_profile_loops"], &drawn.detail, &drawn.curves, &regions::sc_regions(&inspected));
    if picked.is_empty() {
        return Ok((Status::Failed, "no SolidCraft region lies in the profiles the file names".into()));
    }
    let profiles: Vec<Value> = picked.iter().map(|c| json!({"curves": c})).collect();
    let fields = match extent(detail, params) {
        Ok(f) => f,
        Err(why) => return Ok((Status::Skipped, why)),
    };
    let mut p = json!({"sketch": drawn.name, "operation": op, "name": name, "profiles": profiles});
    p.as_object_mut().map(|m| m.extend(fields));
    Ok(match session.execute("solid.extrude", p, true)? {
        Ok(_) if missing > 0 => (
            Status::Exact,
            format!("{op}, {} region(s) of {} in the profile the file names ({missing} of its stored curves are no longer in the sketch)", picked.len(), drawn.name),
        ),
        Ok(_) => (Status::Exact, format!("{op}, {} region(s) of {} in the profile the file names", picked.len(), drawn.name)),
        Err(text) => (Status::Failed, text),
    })
}

/// Rebuild an extrude whose profile is only texts of the sketch, by the links SolidCraft gave them.
fn text_extrude(session: &mut Session, name: &str, detail: &Value, drawn: &Drawn, params: &Params, op: &str, texts: &[Value]) -> Result<(Status, String)> {
    let links: Vec<&String> = texts.iter().filter_map(|t| drawn.texts.get(t.as_str()?)).collect();
    if links.is_empty() {
        return Ok((Status::Failed, format!("none of its {} texts was drawn in {}", texts.len(), drawn.name)));
    }
    let fields = match extent(detail, params) {
        Ok(f) => f,
        Err(why) => return Ok((Status::Skipped, why)),
    };
    let mut p = json!({"sketch": drawn.name, "operation": op, "name": name, "profiles": {"type": "text_regions", "links": links}});
    p.as_object_mut().map(|m| m.extend(fields));
    let what = format!("{op}, {} of {} texts of {} (SolidCraft's letters, so the volume differs a little)", links.len(), texts.len(), drawn.name);
    let first = match session.execute("solid.extrude", p.clone(), true)? {
        Ok(_) => return Ok((Status::Inferred, what)),
        Err(text) => text,
    };
    // Other curves of the sketch cut into the letters (guide lines they stand on): the texts alone
    // in a sketch of their own on the same plane.
    let alone = match super::sketch::text_sketch(session, drawn)? {
        Ok(d) => d,
        Err(why) => return Ok((Status::Failed, format!("{first}; {why}"))),
    };
    let links: Vec<&String> = texts.iter().filter_map(|t| alone.texts.get(t.as_str()?)).collect();
    p["sketch"] = json!(alone.name);
    p["profiles"] = json!({"type": "text_regions", "links": links});
    Ok(match session.execute("solid.extrude", p, true)? {
        Ok(_) => (Status::Inferred, format!("{what}; drawn again alone in {}, as other curves of {} cut into the letters", alone.name, drawn.name)),
        Err(text) => (Status::Failed, format!("{first}; alone in {}: {text}", alone.name)),
    })
}

/// The picks of an edge set: each edge's midpoint in mm, as the file stores it, once each
/// (a set can name one edge twice).
fn edge_picks(set: &Value) -> Vec<Value> {
    let mut out: Vec<Value> = Vec::new();
    for p in set["edges"].as_array().into_iter().flatten().filter_map(|e| vec3(&e["mid_point"]).map(xyz_mm)) {
        if !out.contains(&p) {
            out.push(p);
        }
    }
    out
}

/// The size fields of a chamfer edge set, or why this test cannot give them.
fn chamfer_size(set: &Value, params: &Params) -> std::result::Result<Map<String, Value>, String> {
    let mut out = Map::new();
    if let Some(d) = params.expr(&set["distance"]) {
        out.insert("distance".into(), json!(d));
        if let Some(a) = params.expr(&set["angle"]) {
            out.insert("angle".into(), json!(a));
        }
    } else if let (Some(a), Some(b)) = (params.expr(&set["distanceOne"]), params.expr(&set["distanceTwo"])) {
        out.insert("distance".into(), json!(a));
        out.insert("distance2".into(), json!(b));
    } else {
        return Err("chamfer size not decoded".into());
    }
    if let Some(flip) = set["isFlipped"].as_bool() {
        out.insert("flip".into(), json!(flip));
    }
    Ok(out)
}

/// The size field of a fillet edge set, or why this test cannot give it.
fn fillet_size(set: &Value, params: &Params) -> std::result::Result<Map<String, Value>, String> {
    if set["_type"].as_str().is_some_and(|t| t != "ConstantRadiusFilletEdgeSet") {
        return Err(format!("{} not translated", set["_type"]));
    }
    let mut out = Map::new();
    out.insert("radius".into(), json!(params.expr(&set["radius"]).ok_or("fillet radius not decoded")?));
    Ok(out)
}

/// The group size a fillet or chamfer is made in after SolidCraft hung on its whole set.
const HUNG_GROUP: usize = 8;

/// How many times SolidCraft may crash or hang on one fillet or chamfer before its edges stop
/// being tried: each costs `COMMAND_TIMEOUT` and a replay of the whole design.
const MAX_FEATURE_HANGS: usize = 2;

/// Whether SolidCraft builds the fillet or chamfer on `edges`, tried and undone at once.
fn builds(session: &mut Session, command: &str, base: &Value, edges: &[Value]) -> Result<bool> {
    let mut trial = base.clone();
    trial["edges"] = json!(edges);
    trial["name"] = json!("__probe");
    let ok = session.execute(command, trial, false)?.is_ok();
    if ok {
        session.undo()?;
    }
    Ok(ok)
}

/// Add to `kept` as many of `group` as SolidCraft builds together with `kept`: the whole group
/// when it builds, else each half in turn, down to single edges, which are dropped when refused.
fn take_group(session: &mut Session, command: &str, base: &Value, kept: &mut Vec<Value>, group: &[Value], hang_limit: usize) -> Result<()> {
    if group.is_empty() || session.hangs >= hang_limit {
        return Ok(());
    }
    let mut trial = kept.clone();
    trial.extend_from_slice(group);
    if builds(session, command, base, &trial)? {
        kept.extend_from_slice(group);
        return Ok(());
    }
    if group.len() == 1 {
        return Ok(());
    }
    let (a, b) = group.split_at(group.len() / 2);
    take_group(session, command, base, kept, a, hang_limit)?;
    take_group(session, command, base, kept, b, hang_limit)
}

/// The largest subset of `picks` SolidCraft builds as one feature, found by bisection: a group
/// is tried with the edges already taken and split in half when refused, so the edges kept always
/// build together, and a set with few refused edges needs few trials.
/// Trials stop once SolidCraft's hang count reaches `hang_limit`; the edges kept so far stand.
fn accepted_edges(session: &mut Session, command: &str, base: &Value, picks: &[Value], hang_limit: usize) -> Result<Vec<Value>> {
    let mut kept = Vec::new();
    let (a, b) = picks.split_at(picks.len() / 2);
    take_group(session, command, base, &mut kept, a, hang_limit)?;
    take_group(session, command, base, &mut kept, b, hang_limit)?;
    if session.hangs >= hang_limit {
        warn!("{command}: SolidCraft hung {MAX_FEATURE_HANGS} times on these edges; keeping the {} found so far", kept.len());
    }
    Ok(kept)
}

/// After a fillet or chamfer of `kept` is built: try the rest of `picks` again as one more
/// feature named `name`, as edges refused together with others often build once those are rounded.
/// Returns how many more edges were made.
fn second_pass(session: &mut Session, command: &str, base: &Value, picks: &[Value], kept: &[Value], name: String, hang_limit: usize) -> Result<usize> {
    let rest: Vec<Value> = picks.iter().filter(|e| !kept.contains(e)).cloned().collect();
    if rest.is_empty() || kept.is_empty() || session.hangs >= hang_limit {
        return Ok(0);
    }
    let mut q = base.clone();
    q["name"] = json!(name);
    q["tangent_chain"] = json!(false);
    let more = accepted_edges(session, command, &q, &rest, hang_limit)?;
    if more.is_empty() {
        return Ok(0);
    }
    q["edges"] = json!(more);
    Ok(if session.execute(command, q, true)?.is_ok() { more.len() } else { 0 })
}

/// The one size of a single-set fillet or chamfer (mm), for telling whether two can be made as one.
fn single_size(detail: &Value) -> Option<f64> {
    let sets = detail["edgeSets"].as_array()?;
    let [set] = sets.as_slice() else { return None };
    ["radius", "distance"].iter().find_map(|k| set[*k].is_object().then(|| Params::value(&set[*k])).flatten())
}

/// Whether `next` can be made together with `detail`: both one edge set of the same size.
pub fn can_merge(detail: &Value, next: &Value) -> bool {
    matches!((single_size(detail), single_size(next)), (Some(a), Some(b)) if (a - b).abs() < 1e-9)
}

/// Rebuild a fillet or chamfer on the edges the file names, one command per edge set. `partner`
/// is the next timeline step when it is the same kind and size: when SolidCraft refuses this set
/// whole, the two are tried as one feature, as SolidCraft often builds corners only when every
/// edge meeting there is cut together. The flag says whether the partner was used.
pub fn dressup(session: &mut Session, name: &str, detail: &Value, params: &Params, chamfer: bool, split: usize, partner: Option<&Value>) -> Result<(Status, String, bool)> {
    let sets = detail["edgeSets"].as_array().cloned().unwrap_or_default();
    if sets.is_empty() {
        return Ok((Status::Failed, "no edge sets decoded".into(), false));
    }
    let (command, tangent_default) = if chamfer { ("solid.chamfer", &detail["isTangentChain"]) } else { ("solid.fillet", &detail["isTangentChain"]) };
    let (mut made, mut edges, mut problems, mut partial) = (0, 0, Vec::new(), false);
    let hang_limit = session.hangs + MAX_FEATURE_HANGS;
    for (i, set) in sets.iter().enumerate() {
        let picks = edge_picks(set);
        if picks.is_empty() {
            problems.push(format!("set {} names no edges", i + 1));
            continue;
        }
        let size = if chamfer { chamfer_size(set, params) } else { fillet_size(set, params) };
        let size = match size {
            Ok(s) => s,
            Err(why) => {
                problems.push(why);
                continue;
            }
        };
        let tangent = set["isTangentChain"].as_bool().or(tangent_default.as_bool()).unwrap_or(false);
        let set_name = if i == 0 { name.to_owned() } else { format!("{name}_{}", i + 1) };
        let mut p = json!({"edges": picks, "tangent_chain": tangent, "name": set_name});
        p.as_object_mut().map(|m| m.extend(size));
        let count = picks.len();
        // A large set is made in groups when the configuration asks, without trying it whole first.
        let mut split = split;
        let mut first = None;
        if split == 0 || count <= split {
            match session.execute(command, p.clone(), true)? {
                Ok(_) => {
                    made += 1;
                    edges += count;
                    continue;
                }
                // SolidCraft hung on the whole set and was started again: smaller groups, no more whole tries.
                Err(text) if text.contains("started again") && count > HUNG_GROUP => split = HUNG_GROUP,
                Err(text) => first = Some(text),
            }
        }
        if split > 0 && count > split {
            let mut kept = 0;
            for (g, group) in picks.chunks(split).enumerate() {
                let mut q = p.clone();
                q["edges"] = json!(group);
                q["name"] = json!(format!("{set_name}_part{}", g + 1));
                q["tangent_chain"] = json!(false);
                let group_kept = accepted_edges(session, command, &q, group, hang_limit)?;
                if !group_kept.is_empty() {
                    let base = q.clone();
                    q["edges"] = json!(group_kept);
                    if session.execute(command, q, true)?.is_ok() {
                        kept += group_kept.len();
                        kept += second_pass(session, command, &base, group, &group_kept, format!("{set_name}_part{}b", g + 1), hang_limit)?;
                    }
                }
            }
            if kept > 0 {
                made += 1;
                edges += kept;
            }
            if kept < count {
                problems.push(format!("set {}: SolidCraft took {kept} of its {count} edges, in groups of {split}", i + 1));
                partial = true;
            }
            continue;
        }
        let first = first.unwrap_or_default();
        // The picks already list every edge the file rounds, so SolidCraft's own chain is left off from here.
        if tangent && session.hangs < hang_limit {
            p["tangent_chain"] = json!(false);
            if session.execute(command, p.clone(), true)?.is_ok() {
                made += 1;
                edges += count;
                continue;
            }
        }
        if let Some(other) = partner.filter(|_| sets.len() == 1 && session.hangs < hang_limit) {
            let mut union = picks.clone();
            for e in other["edgeSets"].as_array().into_iter().flatten().flat_map(edge_picks) {
                if !union.contains(&e) {
                    union.push(e);
                }
            }
            let mut q = p.clone();
            q["edges"] = json!(union);
            q["tangent_chain"] = json!(false);
            if session.execute(command, q, true)?.is_ok() {
                let text = format!("{count} edge(s) as the file names them, made as one feature with the next step's {} (SolidCraft refuses them apart)", union.len() - count);
                return Ok((Status::Exact, text, true));
            }
        }
        let kept = accepted_edges(session, command, &p, &picks, hang_limit)?;
        if kept.is_empty() {
            problems.push(format!("set {}: {first}", i + 1));
            continue;
        }
        let base = p.clone();
        p["edges"] = json!(kept);
        match session.execute(command, p, true)? {
            Ok(_) => {
                made += 1;
                let taken = kept.len() + second_pass(session, command, &base, &picks, &kept, format!("{set_name}_rest"), hang_limit)?;
                edges += taken;
                if taken < count {
                    problems.push(format!("set {}: SolidCraft took {taken} of its {count} edges", i + 1));
                    partial = true;
                }
            }
            Err(text) => problems.push(format!("set {}: {text}", i + 1)),
        }
    }
    let mut text = format!("{made} of {} edge set(s), {edges} edge(s) as the file names them", sets.len());
    if !problems.is_empty() {
        text += &format!("; {}", problems.join("; "));
    }
    let status = if made == 0 {
        Status::Failed
    } else if made < sets.len() || partial {
        Status::Inferred
    } else {
        Status::Exact
    };
    Ok((status, text, false))
}

/// Rebuild an extrude of planar faces of a body (its profile is faces, not sketch regions), at the
/// points the file stores on those faces.
pub fn face_extrude(session: &mut Session, name: &str, detail: &Value, params: &Params) -> Result<(Status, String)> {
    let Some(op) = detail["operation"].as_str().and_then(operation) else {
        return Ok((Status::Failed, format!("operation {} not translated", detail["operation"])));
    };
    let points: Vec<Value> = detail["profile"].as_array().into_iter().flatten().filter(|p| p["kind"] == "face").filter_map(|p| vec3(&p["point_on_face"]).map(xyz_mm)).collect();
    if points.is_empty() {
        return Ok((Status::Failed, "the file names no point on its faces".into()));
    }
    let fields = match extent(detail, params) {
        Ok(f) => f,
        Err(why) => return Ok((Status::Skipped, why)),
    };
    let mut p = json!({"operation": op, "name": name});
    if points.len() == 1 {
        p["face"] = points[0].clone();
    } else {
        p["faces"] = json!(points);
    }
    if let Some(m) = p.as_object_mut() {
        m.extend(fields);
    }
    let count = points.len();
    Ok(match session.execute("solid.extrude", p, true)? {
        Ok(_) => (Status::Exact, format!("{op}, {count} face(s) of the body, as the file names them")),
        Err(text) => (Status::Failed, text),
    })
}
