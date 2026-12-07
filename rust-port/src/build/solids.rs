use std::collections::HashMap;

use anyhow::Result;
use serde_json::{Map, Value, json};

use super::params::Params;
use super::regions;
use super::sketch::Drawn;
use super::Status;
use crate::session::Session;
use crate::units::{MM_PER_CM, vec3, xyz_mm};

/// How far (mm) an edge point of a body may lie outside a SolidCraft body's box and still be on it.
const BOX_SLACK_MM: f64 = 0.01;

/// SolidCraft's operation for a Fusion feature operation.
pub fn operation(fusion: &str) -> Option<&'static str> {
    Some(match fusion {
        "NewBodyFeatureOperation" | "NewComponentFeatureOperation" => "new",
        "JoinFeatureOperation" => "join",
        "CutFeatureOperation" => "cut",
        "IntersectFeatureOperation" => "intersect",
        _ => return None,
    })
}

/// The SolidCraft body a dump body reference names: the smallest body whose box holds every
/// point the file stores on that body's edges.
pub fn body_for(session: &mut Session, reference: &Value) -> Result<Option<String>> {
    let points: Vec<[f64; 3]> = reference["_f3d"]["edge_points"].as_array().into_iter().flatten().filter_map(vec3).map(|p| p.map(|v| v * MM_PER_CM)).collect();
    if points.is_empty() {
        return Ok(None);
    }
    let bodies = session.bodies()?;
    let size = |b: &Value| (0..3).map(|i| b["bbox"]["max"][i].as_f64().unwrap_or(0.0) - b["bbox"]["min"][i].as_f64().unwrap_or(0.0)).product::<f64>();
    Ok(bodies
        .iter()
        .filter(|b| {
            points.iter().all(|p| {
                (0..3).all(|i| {
                    let (lo, hi) = (b["bbox"]["min"][i].as_f64().unwrap_or(f64::INFINITY), b["bbox"]["max"][i].as_f64().unwrap_or(f64::NEG_INFINITY));
                    p[i] >= lo - BOX_SLACK_MM && p[i] <= hi + BOX_SLACK_MM
                })
            })
        })
        .min_by(|a, b| size(a).total_cmp(&size(b)))
        .and_then(|b| b["name"].as_str().map(str::to_owned)))
}

/// The SolidCraft body names for a list of dump body references; None when one is not found.
fn bodies_for(session: &mut Session, references: &Value) -> Result<Option<Vec<String>>> {
    let mut out = Vec::new();
    for r in references.as_array().into_iter().flatten() {
        match body_for(session, r)? {
            Some(n) if !out.contains(&n) => out.push(n),
            Some(_) => {}
            None => return Ok(None),
        }
    }
    Ok(Some(out))
}

/// A 4x4 dump matrix (row-major, cm).
fn matrix(v: &Value) -> Option<[[f64; 4]; 4]> {
    let rows = v.as_array()?;
    let mut m = [[0.0; 4]; 4];
    for (r, row) in rows.iter().take(4).enumerate() {
        for (c, x) in row.as_array()?.iter().take(4).enumerate() {
            m[r][c] = x.as_f64()?;
        }
    }
    Some(m)
}

/// The product of two 4x4 matrices.
fn mul(a: [[f64; 4]; 4], b: [[f64; 4]; 4]) -> [[f64; 4]; 4] {
    let mut m = [[0.0; 4]; 4];
    for (r, row) in m.iter_mut().enumerate() {
        for (c, cell) in row.iter_mut().enumerate() {
            *cell = (0..4).map(|k| a[r][k] * b[k][c]).sum();
        }
    }
    m
}

/// A primitive's placement: `frame * placement` (either may be absent: the identity).
fn primitive_matrix(detail: &Value) -> [[f64; 4]; 4] {
    let id = [[1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0], [0.0, 0.0, 1.0, 0.0], [0.0, 0.0, 0.0, 1.0]];
    mul(matrix(&detail["frame"]).unwrap_or(id), matrix(&detail["placement"]).unwrap_or(id))
}

/// The point (cm) a matrix puts the origin at, in mm.
fn origin_mm(m: &[[f64; 4]; 4]) -> Value {
    xyz_mm([m[0][3], m[1][3], m[2][3]])
}

/// Extend the params of a feature with `fields`.
fn with(mut p: Value, fields: Map<String, Value>) -> Value {
    if let Some(m) = p.as_object_mut() {
        m.extend(fields);
    }
    p
}

/// The outcome of one command: exact when SolidCraft built it, failed with its words otherwise.
fn outcome(session: &mut Session, command: &str, params: Value, detail: String) -> Result<(Status, String)> {
    Ok(match session.execute(command, params, true)? {
        Ok(_) => (Status::Exact, detail),
        Err(text) => (Status::Failed, text),
    })
}

/// The profiles of a revolve or sweep, read from the loops the file stores, as SolidCraft profile picks.
fn profiles(session: &mut Session, detail: &Value, drawn: &Drawn) -> Result<Option<Vec<Value>>> {
    let Ok(inspected) = session.execute("sketch.inspect", json!({"sketch": drawn.name}), false)? else { return Ok(None) };
    let (picked, _) = regions::pick(&detail["_f3d_profile_loops"], &drawn.detail, &drawn.curves, &regions::sc_regions(&inspected));
    Ok((!picked.is_empty()).then(|| picked.into_iter().map(|c| json!({"curves": c})).collect()))
}

/// A revolve axis as `solid.revolve` takes it, or None when the file's axis is not translated.
fn axis_ref(axis: &Value, own: &Drawn, sketches: &HashMap<String, Drawn>) -> Option<Value> {
    match axis["kind"].as_str()? {
        "construction_axis" => match axis["origin"].as_str() {
            Some(o @ ("X" | "Y" | "Z")) => Some(json!(o)),
            _ => {
                let g = &axis["geometry"];
                Some(json!({"origin": xyz_mm(vec3(&g["origin"])?), "dir": vec3(&g["direction"]).or_else(|| vec3(&g["axis"]))?}))
            }
        },
        "sketch_entity" => {
            let id = axis["id"].as_str()?;
            let sketch = axis["sketch"].as_str()?;
            let drawn = if sketch == own.name { own } else { sketches.get(sketch)? };
            let curve = drawn.curves.get(id)?;
            Some(if sketch == own.name { json!(curve) } else { json!({"sketch": drawn.name, "curve": curve}) })
        }
        "edge" => Some(json!({"edge": xyz_mm(vec3(&axis["mid_point"]).or_else(|| vec3(&axis["start_point"]))?)})),
        "face" => Some(json!({"face": xyz_mm(vec3(&axis["point_on_face"])?)})),
        _ => None,
    }
}

/// Rebuild a revolve from its stored profile loops, axis and angle.
pub fn revolve(session: &mut Session, name: &str, detail: &Value, drawn: &Drawn, sketches: &HashMap<String, Drawn>, params: &Params) -> Result<(Status, String)> {
    let Some(op) = detail["operation"].as_str().and_then(operation) else {
        return Ok((Status::Failed, format!("operation {} not translated", detail["operation"])));
    };
    let Some(axis) = axis_ref(&detail["axis"], drawn, sketches) else {
        return Ok((Status::Failed, format!("its axis ({}) is not translated", detail["axis"]["kind"].as_str().unwrap_or("not decoded"))));
    };
    let Some(profiles) = profiles(session, detail, drawn)? else {
        return Ok((Status::Failed, "no SolidCraft region lies in the profiles the file names".into()));
    };
    let mut p = json!({"sketch": drawn.name, "profiles": profiles, "axis": axis, "operation": op, "name": name});
    let ext = &detail["extentDefinition"];
    let mut how = "full turn".to_owned();
    match ext["_type"].as_str() {
        Some("TwoSidesAngleExtentDefinition") => {
            p["angle"] = json!(params.expr(&ext["angleOne"]));
            p["angle2"] = json!(params.expr(&ext["angleTwo"]));
            how = "two sides".into();
        }
        Some(_) if ext["angle"].is_object() => {
            let deg = Params::value(&ext["angle"]).unwrap_or(360.0).abs();
            let expr = params.expr(&ext["angle"]).unwrap_or_default();
            if ext["isSymmetric"].as_bool() == Some(true) {
                // Fusion turns a symmetric revolve by its angle to each side; SolidCraft splits one total across both.
                if 2.0 * deg < 360.0 - 1e-9 {
                    p["angle"] = json!(format!("2 * ({expr})"));
                    p["direction"] = json!("symmetric");
                    how = format!("{deg:.4} deg to each side");
                } else {
                    how = format!("full turn ({deg:.4} deg to each side)");
                }
            } else if (deg - 360.0).abs() > 1e-9 {
                p["angle"] = json!(expr);
                how = format!("{deg:.4} deg");
            }
        }
        _ => {}
    }
    let count = p["profiles"].as_array().map_or(0, Vec::len);
    outcome(session, "solid.revolve", p, format!("{op}, {how} of {count} region(s) of {} about the file's axis", drawn.name))
}

/// The name of the body whose bounding box holds every point in `points` (mm), within 0.01 mm;
/// the smallest such box when several do.
fn edge_body(session: &mut Session, points: &[Value]) -> Result<Option<String>> {
    const TOL: f64 = 0.01;
    let inside = |body: &Value, pt: &Value| {
        (0..3).all(|i| {
            let (lo, hi, v) = (body["bbox"]["min"][i].as_f64(), body["bbox"]["max"][i].as_f64(), pt[i].as_f64());
            matches!((lo, hi, v), (Some(lo), Some(hi), Some(v)) if v >= lo - TOL && v <= hi + TOL)
        })
    };
    let size = |body: &Value| (0..3).map(|i| body["bbox"]["max"][i].as_f64().unwrap_or(0.0) - body["bbox"]["min"][i].as_f64().unwrap_or(0.0)).product::<f64>();
    Ok(session
        .bodies()?
        .iter()
        .filter(|b| points.iter().all(|pt| inside(b, pt)))
        .min_by(|a, b| size(a).total_cmp(&size(b)))
        .and_then(|b| b["name"].as_str().map(str::to_owned)))
}

/// Rebuild a sweep of stored profile loops along the stored path.
pub fn sweep(session: &mut Session, name: &str, detail: &Value, drawn: &Drawn, sketches: &HashMap<String, Drawn>, params: &Params) -> Result<(Status, String)> {
    let Some(op) = detail["operation"].as_str().and_then(operation) else {
        return Ok((Status::Failed, format!("operation {} not translated", detail["operation"])));
    };
    let Some(profiles) = profiles(session, detail, drawn)? else {
        return Ok((Status::Failed, "no SolidCraft region lies in the profiles the file names".into()));
    };
    let entries: Vec<&Value> = detail["path"].as_array().into_iter().flatten().map(|e| &e["entity"]).collect();
    if entries.is_empty() {
        return Ok((Status::Failed, "the file names no path".into()));
    }
    let mut p = json!({"sketch": drawn.name, "profiles": profiles, "operation": op, "name": name});
    if entries.iter().all(|e| e["kind"] == "sketch_entity") {
        let first = entries[0]["sketch"].as_str().unwrap_or_default();
        let Some(path_sketch) = sketches.get(first).or((first == drawn.name).then_some(drawn)) else {
            return Ok((Status::Failed, format!("its path sketch {first:?} was not drawn")));
        };
        let mut path = Vec::new();
        for e in &entries {
            let sketch = e["sketch"].as_str().unwrap_or_default();
            let Some(d) = sketches.get(sketch).or((sketch == drawn.name).then_some(drawn)) else {
                return Ok((Status::Failed, format!("its path sketch {sketch:?} was not drawn")));
            };
            let Some(curve) = e["id"].as_str().and_then(|i| d.curves.get(i)) else {
                return Ok((Status::Failed, format!("a path curve of {sketch} was not drawn")));
            };
            path.push(if sketch == first { json!(curve) } else { json!({"sketch": d.name, "curve": curve}) });
        }
        p["path_sketch"] = json!(path_sketch.name);
        p["path"] = json!(path);
    } else {
        let edges: Vec<Value> = entries.iter().filter_map(|e| vec3(&e["mid_point"]).map(xyz_mm)).collect();
        if edges.len() != entries.len() {
            return Ok((Status::Failed, "its path mixes sketch curves and edges, or names edges without their points".into()));
        }
        // SolidCraft finds edge points only on a named body: the one whose box holds every point.
        let Some(body) = edge_body(session, &edges)? else {
            return Ok((Status::Failed, "no body holds every edge of its path".into()));
        };
        p["path_body"] = json!(body);
        p["path_edges"] = json!(edges);
    }
    if detail["orientation"] == "ParallelOrientationType" {
        p["orientation"] = json!("parallel");
    }
    if Params::value(&detail["twistAngle"]).is_some_and(|v| v.abs() > 1e-9) {
        p["twist"] = json!(params.expr(&detail["twistAngle"]));
    }
    let mut note = String::new();
    if detail["distanceOne"]["value"].as_f64().is_some_and(|v| (v - 1.0).abs() > 1e-9) {
        note = "; the file sweeps only part of the path, SolidCraft the whole".into();
    }
    if Params::value(&detail["taperAngle"]).is_some_and(|v| v.abs() > 1e-9) {
        note += "; its taper is not translated";
    }
    let count = p["profiles"].as_array().map_or(0, Vec::len);
    let (status, text) = outcome(session, "solid.sweep", p, format!("{op}, {count} region(s) of {} along {} path curve(s){note}", drawn.name, entries.len()))?;
    Ok((if status == Status::Exact && !note.is_empty() { Status::Inferred } else { status }, text))
}

/// Rebuild a hole at each position the file stores.
pub fn hole(session: &mut Session, name: &str, detail: &Value, params: &Params) -> Result<(Status, String)> {
    let mut positions: Vec<[f64; 3]> = detail["_f3d_positions"].as_array().into_iter().flatten().filter_map(vec3).collect();
    if positions.is_empty() {
        positions.extend(vec3(&detail["position"]));
    }
    let Some(diameter) = params.expr(&detail["holeDiameter"]) else {
        return Ok((Status::Failed, "its diameter was not decoded".into()));
    };
    if positions.is_empty() {
        return Ok((Status::Failed, "its positions were not decoded".into()));
    }
    let mut base = json!({"diameter": diameter});
    let ext = &detail["extentDefinition"];
    let mut how = "through all".to_owned();
    if let Some(depth) = ext["distance"].is_object().then(|| params.expr(&ext["distance"])).flatten() {
        base["depth"] = json!(depth);
        how = "to its depth".into();
    }
    match detail["holeType"].as_str() {
        Some("CounterboreHoleType") => {
            base["type"] = json!("counterbore");
            base["cb_diameter"] = json!(params.expr(&detail["counterboreDiameter"]));
            base["cb_depth"] = json!(params.expr(&detail["counterboreDepth"]));
        }
        Some("CountersinkHoleType") => {
            base["type"] = json!("countersink");
            base["cs_diameter"] = json!(params.expr(&detail["countersinkDiameter"]));
            if let Some(a) = Params::value(&detail["countersinkAngle"]) {
                base["cs_angle"] = json!(format!("{a:.6} deg"));
            }
        }
        _ => {}
    }
    if let Some(tip) = Params::value(&detail["tipAngle"]).filter(|a| *a > 0.0 && *a < 180.0 - 1e-9) {
        base["tip_angle"] = json!(format!("{tip:.6} deg"));
    }
    if let Some(n) = vec3(&detail["holePositionDefinition"]["planarEntity"]["normal_at_point"]) {
        base["direction"] = json!([-n[0], -n[1], -n[2]]);
    }
    let (mut made, mut problems) = (0, Vec::new());
    for (i, pos) in positions.iter().enumerate() {
        let mut p = base.clone();
        p["position"] = xyz_mm(*pos);
        p["name"] = json!(if i == 0 { name.to_owned() } else { format!("{name}_{}", i + 1) });
        match session.execute("solid.hole", p, true)? {
            Ok(_) => made += 1,
            Err(text) => problems.push(text),
        }
    }
    let mut text = format!("{made} of {} hole(s) at the file's positions, {how}", positions.len());
    if !problems.is_empty() {
        text += &format!("; {}", problems.join("; "));
    }
    Ok((if made == 0 { Status::Failed } else if made < positions.len() { Status::Inferred } else { Status::Exact }, text))
}

/// Rebuild a shell: the faces the file removes, or a closed hollow body.
pub fn shell(session: &mut Session, name: &str, detail: &Value, params: &Params) -> Result<(Status, String)> {
    let (thickness, direction) = if detail["insideThickness"].is_object() && detail["outsideThickness"].is_object() {
        (params.expr(&detail["insideThickness"]), "both")
    } else if detail["outsideThickness"].is_object() {
        (params.expr(&detail["outsideThickness"]), "outside")
    } else {
        (params.expr(&detail["insideThickness"]), "inside")
    };
    let Some(thickness) = thickness else { return Ok((Status::Failed, "its thickness was not decoded".into())) };
    let inputs: Vec<&Value> = detail["inputEntities"].as_array().into_iter().flatten().collect();
    let faces: Vec<Value> = inputs.iter().filter(|e| e["kind"] == "face").filter_map(|e| vec3(&e["point_on_face"]).map(xyz_mm)).collect();
    let mut p = json!({"faces": faces, "thickness": thickness, "direction": direction, "name": name});
    if let Some(t) = detail["isTangentChain"].as_bool() {
        p["tangent_chain"] = json!(t);
    }
    if faces.is_empty() {
        let body = inputs.iter().find(|e| e["kind"] == "body").map(|b| body_for(session, b)).transpose()?.flatten();
        match body {
            Some(b) => p["body"] = json!(b),
            None if !inputs.is_empty() => return Ok((Status::Failed, "its body was not found among the rebuilt ones".into())),
            None => {}
        }
    }
    let count = p["faces"].as_array().map_or(0, Vec::len);
    outcome(session, "solid.shell", p, format!("{direction}, {count} face(s) removed, as the file names them"))
}

/// Rebuild a cylinder, sphere or box primitive where the file places it.
pub fn primitive(session: &mut Session, name: &str, kind: &str, detail: &Value, params: &Params) -> Result<(Status, String)> {
    let Some(op) = detail["operation"].as_str().and_then(operation) else {
        return Ok((Status::Failed, format!("operation {} not translated", detail["operation"])));
    };
    let m = primitive_matrix(detail);
    let mut fields = Map::new();
    let command = match kind {
        "CylinderFeature" => {
            fields.insert("diameter".into(), json!(params.expr(&detail["diameter"])));
            fields.insert("height".into(), json!(params.expr(&detail["height"])));
            fields.insert("base".into(), origin_mm(&m));
            fields.insert("axis".into(), json!([m[0][2], m[1][2], m[2][2]]));
            "solid.cylinder"
        }
        "SphereFeature" => {
            fields.insert("diameter".into(), json!(params.expr(&detail["diameter"])));
            fields.insert("center".into(), origin_mm(&m));
            "solid.sphere"
        }
        _ => return Ok((Status::Skipped, format!("{kind} not translated yet"))),
    };
    if fields.values().any(Value::is_null) {
        return Ok((Status::Failed, "its sizes were not decoded".into()));
    }
    outcome(session, command, with(json!({"operation": op, "name": name}), fields), format!("{op}, where the file places it"))
}

/// Rebuild a construction plane at an offset from an origin plane, another plane or a face.
pub fn plane(session: &mut Session, name: &str, detail: &Value, params: &Params) -> Result<(Status, String)> {
    let def = &detail["definition"];
    if def["_type"] == "ConstructionPlaneOffsetDefinition" {
        let entity = &def["planarEntity"];
        let base = match entity["kind"].as_str() {
            Some("construction_plane") => entity["origin"].as_str().or(entity["name"].as_str()).map(|s| json!(s)),
            Some("face") => vec3(&entity["point_on_face"]).map(|p| json!({"face": xyz_mm(p)})),
            _ => None,
        };
        if let (Some(base), Some(offset)) = (base, params.expr(&def["offset"])) {
            return outcome(session, "construct.plane.offset", json!({"base": base, "offset": offset, "name": name}), "offset plane, as the file defines it".into());
        }
    }
    // Another definition: a plane parallel to an origin plane is rebuilt as an offset from it.
    let g = &detail["geometry"];
    if let (Some(n), Some(o)) = (vec3(&g["normal"]), vec3(&g["origin"])) {
        for (base, axis) in [("XY", 2), ("XZ", 1), ("YZ", 0)] {
            if (n[axis].abs() - 1.0).abs() < 1e-9 {
                let offset = format!("{} mm", o[axis] * MM_PER_CM);
                let (status, text) = outcome(session, "construct.plane.offset", json!({"base": base, "offset": offset, "name": name}), format!("offset plane {offset} from {base}, where the file has it (its definition {} is not translated)", def["_type"].as_str().unwrap_or("?")))?;
                return Ok((if status == Status::Exact { Status::Inferred } else { status }, text));
            }
        }
    }
    Ok((Status::Skipped, format!("{} planes are not translated yet", def["_type"].as_str().unwrap_or("these"))))
}

/// Rebuild a move of bodies by the file's transform.
pub fn moves(session: &mut Session, name: &str, detail: &Value) -> Result<(Status, String)> {
    let Some(m) = matrix(&detail["transform"]).or_else(|| matrix(&detail["definition"]["transform"])) else {
        return Ok((Status::Failed, "its transform was not decoded".into()));
    };
    let Some(bodies) = bodies_for(session, &detail["inputEntities"])? else {
        return Ok((Status::Failed, "a body it moves was not found among the rebuilt ones".into()));
    };
    if bodies.is_empty() {
        return Ok((Status::Skipped, "it moves no body (faces or components are not translated)".into()));
    }
    let rows: Vec<Value> = (0..3).map(|r| json!([m[r][0], m[r][1], m[r][2], m[r][3] * MM_PER_CM])).collect();
    outcome(session, "solid.move", json!({"bodies": bodies, "matrix": rows, "name": name, "tolerance": 1e-6}), format!("{} body(ies) by the file's transform", bodies.len()))
}

/// Rebuild a combine of the bodies the file names.
pub fn combine(session: &mut Session, name: &str, detail: &Value) -> Result<(Status, String)> {
    let op = match detail["operation"].as_str() {
        Some("JoinFeatureOperation") => "join",
        Some("CutFeatureOperation") => "cut",
        Some("IntersectFeatureOperation") => "intersect",
        _ => return Ok((Status::Failed, format!("operation {} not translated", detail["operation"]))),
    };
    let (Some(target), Some(tools)) = (body_for(session, &detail["targetBody"])?, bodies_for(session, &detail["toolBodies"])?) else {
        return Ok((Status::Failed, "a body it combines was not found among the rebuilt ones".into()));
    };
    let tools: Vec<String> = tools.into_iter().filter(|t| *t != target).collect();
    if tools.is_empty() {
        return Ok((Status::Failed, "its tool bodies are the target as rebuilt".into()));
    }
    let keep = detail["isKeepToolBodies"].as_bool().unwrap_or(false);
    outcome(session, "solid.combine", json!({"target": target, "tools": tools, "operation": op, "keep_tools": keep, "name": name}), format!("{op} of {} tool body(ies) into {target}", tools.len()))
}
