use std::collections::{BTreeSet, HashMap};

use serde_json::Value;

use crate::units::{MM_PER_CM, vec3};

/// Points per full turn when an arc or circle is turned into straight segments.
const SEGMENTS_PER_TURN: f64 = 64.0;
/// Heights, as fractions of a region's height, at which a line is run across it to find a point inside.
const SCAN_FRACTIONS: [f64; 7] = [0.5, 0.37, 0.63, 0.23, 0.77, 0.11, 0.89];

/// A closed polygon in sketch millimetres.
type Polygon = Vec<[f64; 2]>;

/// Points along an arc from angle `a0` to `a1` (radians) about `c`, counter-clockwise.
fn arc_points(c: [f64; 2], r: f64, a0: f64, mut a1: f64) -> Vec<[f64; 2]> {
    while a1 <= a0 {
        a1 += std::f64::consts::TAU;
    }
    let n = (((a1 - a0) / std::f64::consts::TAU) * SEGMENTS_PER_TURN).ceil().max(2.0) as usize;
    (0..=n).map(|i| a0 + (a1 - a0) * i as f64 / n as f64).map(|a| [c[0] + r * a.cos(), c[1] + r * a.sin()]).collect()
}

/// A dump sketch curve as points along it in its own direction, in mm; None for a type not handled.
fn dump_curve_points(curve: &Value) -> Option<Vec<[f64; 2]>> {
    let g = &curve["geometry"];
    let mm = |p: [f64; 3]| [p[0] * MM_PER_CM, p[1] * MM_PER_CM];
    match curve["type"].as_str()? {
        "SketchLine" => Some(vec![mm(vec3(&g["startPoint"])?), mm(vec3(&g["endPoint"])?)]),
        "SketchCircle" => Some(arc_points(mm(vec3(&g["center"])?), g["radius"].as_f64()? * MM_PER_CM, 0.0, std::f64::consts::TAU)),
        "SketchArc" => {
            let u = vec3(&g["referenceVector"])?;
            let flip = vec3(&g["normal"]).is_some_and(|n| n[2] < 0.0);
            let base = u[1].atan2(u[0]);
            let (s, e) = (g["startAngle"].as_f64()?, g["endAngle"].as_f64()?);
            let c = mm(vec3(&g["center"])?);
            let r = g["radius"].as_f64()? * MM_PER_CM;
            // About -z the stored angles run clockwise in the sketch.
            Some(if flip {
                let mut p = arc_points(c, r, base - e, base - s);
                p.reverse();
                p
            } else {
                arc_points(c, r, base + s, base + e)
            })
        }
        "SketchEllipse" | "SketchEllipticalArc" => Some(super::nurbs::ellipse_points(g, 48)?.into_iter().map(|p| [p[0] * MM_PER_CM, p[1] * MM_PER_CM]).collect()),
        "SketchFittedSpline" | "SketchFixedSpline" | "SketchControlPointSpline" => {
            Some(super::nurbs::Nurbs::from_dump(g)?.sample(48).into_iter().map(|p| [p[0] * MM_PER_CM, p[1] * MM_PER_CM]).collect())
        }
        _ => None,
    }
}

/// How close (mm) two curve ends must be to count as joined.
const JOINED_MM: f64 = 1e-6;

/// Distance between two points.
fn d(a: [f64; 2], b: [f64; 2]) -> f64 {
    (a[0] - b[0]).hypot(a[1] - b[1])
}

/// Append to `chain` the piece among `pieces` with an end nearest the chain's end (within
/// `limit`), turned round when needed. Returns false when no piece is that near.
fn extend_once(chain: &mut Polygon, pieces: &mut Vec<Polygon>, limit: f64) -> bool {
    let end = *chain.last().unwrap_or(&[0.0, 0.0]);
    let best = (0..pieces.len())
        .flat_map(|i| [(i, false), (i, true)])
        .map(|(i, flip)| (i, flip, d(if flip { *pieces[i].last().unwrap_or(&end) } else { pieces[i][0] }, end)))
        .filter(|&(_, _, dist)| dist <= limit)
        .min_by(|a, b| a.2.total_cmp(&b.2));
    let Some((i, flip, _)) = best else { return false };
    let mut next = pieces.remove(i);
    if flip {
        next.reverse();
    }
    chain.extend(next);
    true
}

/// Join pieces whose ends meet into chains, growing each chain at both ends.
fn exact_chains(mut pieces: Vec<Polygon>) -> Vec<Polygon> {
    let mut chains = Vec::new();
    while !pieces.is_empty() {
        let mut chain = pieces.remove(0);
        while extend_once(&mut chain, &mut pieces, JOINED_MM) {}
        chain.reverse();
        while extend_once(&mut chain, &mut pieces, JOINED_MM) {}
        chains.push(chain);
    }
    chains
}

/// Join the pieces of a loop into one polygon. The file lists a loop's curves in no particular
/// order, so pieces whose ends meet are chained first; where curves are missing the chains are
/// then joined nearest end first, which leaves a straight chord across each gap.
fn chain(pieces: Vec<Polygon>) -> Polygon {
    let mut chains = exact_chains(pieces);
    if chains.is_empty() {
        return Polygon::new();
    }
    let mut poly = chains.remove(0);
    while extend_once(&mut poly, &mut chains, f64::INFINITY) {}
    poly
}

/// The loops of one profile the file selected, as polygons. A curve of the loop the sketch no
/// longer has (or only a piece of a curve) is left out and bridged by a chord. Returns the
/// polygons and how many curves were left out.
fn dump_polygons(loops: &[Value], curves: &HashMap<&str, &Value>) -> (Vec<Polygon>, usize) {
    let mut missing = 0;
    let polygons = loops
        .iter()
        .map(|lp| {
            let mut pieces = Vec::new();
            for c in lp["curves"].as_array().into_iter().flatten() {
                let whole = c["pieces"].as_u64().unwrap_or(1) == 1;
                match c["id"].as_str().and_then(|i| curves.get(i)).filter(|_| whole).and_then(|cv| dump_curve_points(cv)) {
                    Some(pts) => pieces.push(pts),
                    None => missing += 1,
                }
            }
            chain(pieces)
        })
        .collect();
    (polygons, missing)
}

/// A curve of SolidCraft's `sketch.inspect` as points along it, in mm.
fn sc_curve_points(c: &Value) -> Option<Vec<[f64; 2]>> {
    let p = |k: &str| vec3(&c[k]).map(|v| [v[0], v[1]]);
    match c["type"].as_str()? {
        "line" => Some(vec![p("start_at")?, p("end_at")?]),
        "circle" => Some(arc_points(p("center_at")?, c["radius"].as_f64()?, 0.0, std::f64::consts::TAU)),
        "arc" => {
            let (m, s, e) = (p("center_at")?, p("start_at")?, p("end_at")?);
            Some(arc_points(m, c["radius"].as_f64()?, (s[1] - m[1]).atan2(s[0] - m[0]), (e[1] - m[1]).atan2(e[0] - m[0])))
        }
        // Splines and ellipses: SolidCraft lists their sample points, else their ends (a chord).
        _ => match c["points_at"].as_array().or_else(|| c["samples"].as_array()) {
            Some(pts) => Some(pts.iter().filter_map(vec3).map(|v| [v[0], v[1]]).collect()),
            None => Some(vec![p("start_at")?, p("end_at")?]),
        },
    }
}

/// Segments of a set of curves, as pairs of points.
fn segments(chains: &[Vec<[f64; 2]>], closed: bool) -> Vec<([f64; 2], [f64; 2])> {
    let mut out = Vec::new();
    for chain in chains {
        out.extend(chain.windows(2).map(|w| (w[0], w[1])));
        if closed && chain.len() > 2 {
            out.push((chain[chain.len() - 1], chain[0]));
        }
    }
    out
}

/// Where a horizontal line at `y` crosses the segments, sorted.
fn crossings(segs: &[([f64; 2], [f64; 2])], y: f64) -> Vec<f64> {
    let mut xs: Vec<f64> = segs
        .iter()
        .filter(|(a, b)| (a[1] > y) != (b[1] > y))
        .map(|(a, b)| a[0] + (y - a[1]) * (b[0] - a[0]) / (b[1] - a[1]))
        .collect();
    xs.sort_by(f64::total_cmp);
    xs
}

/// Whether a point is inside the area the segments bound (even-odd rule, so holes are outside).
fn inside(segs: &[([f64; 2], [f64; 2])], p: [f64; 2]) -> bool {
    crossings(segs, p[1]).iter().filter(|&&x| x > p[0]).count() % 2 == 1
}

/// A point well inside the area the segments bound: the middle of the widest inside span on a
/// few horizontal lines across it.
fn interior_point(segs: &[([f64; 2], [f64; 2])]) -> Option<[f64; 2]> {
    let (lo, hi) = segs.iter().flat_map(|(a, b)| [a[1], b[1]]).fold((f64::INFINITY, f64::NEG_INFINITY), |(l, h), y| (l.min(y), h.max(y)));
    let mut best: Option<(f64, [f64; 2])> = None;
    for f in SCAN_FRACTIONS {
        let y = lo + (hi - lo) * f;
        for span in crossings(segs, y).chunks_exact(2) {
            let width = span[1] - span[0];
            if best.is_none_or(|(w, _)| width > w) {
                best = Some((width, [(span[0] + span[1]) / 2.0, y]));
            }
        }
    }
    best.map(|(_, p)| p)
}

/// One region SolidCraft lists: its outer curve ids and a point inside it.
pub struct ScRegion {
    pub curves: Vec<String>,
    /// Its holes, each a loop of curve ids.
    pub holes: Vec<Vec<String>>,
    pub point: [f64; 2],
}

/// The regions of a `sketch.inspect` reply, each with a point inside it.
pub fn sc_regions(inspected: &Value) -> Vec<ScRegion> {
    let curves: HashMap<&str, &Value> = inspected["curves"].as_array().into_iter().flatten().filter_map(|c| Some((c["id"].as_str()?, c))).collect();
    let chain = |ids: &Value| -> Vec<Vec<[f64; 2]>> { ids.as_array().into_iter().flatten().filter_map(|i| curves.get(i.as_str()?)).filter_map(|c| sc_curve_points(c)).collect() };
    let mut out = Vec::new();
    for p in inspected["profiles"].as_array().into_iter().flatten() {
        let mut all = chain(&p["curves"]);
        for hole in p["holes"].as_array().into_iter().flatten() {
            all.extend(chain(hole));
        }
        // Curves of a loop are open pieces; the even-odd rule works on the soup of their segments.
        if let Some(point) = interior_point(&segments(&all, false)) {
            let ids = |v: &Value| v.as_array().into_iter().flatten().filter_map(|c| c.as_str().map(str::to_owned)).collect::<Vec<String>>();
            let holes = p["holes"].as_array().into_iter().flatten().map(ids).collect();
            out.push(ScRegion { curves: ids(&p["curves"]), holes, point });
        }
    }
    out
}

/// The SolidCraft curve ids of the drawn curves of a stored loop (pieces of a curve folded
/// together; a curve the sketch no longer has is left out).
fn loop_ids(lp: &Value, drawn: &HashMap<String, String>) -> BTreeSet<String> {
    lp["curves"].as_array().into_iter().flatten().filter_map(|c| c["id"].as_str().and_then(|i| drawn.get(i)).cloned()).collect()
}

/// The SolidCraft region a stored region (its loops: one outer, the rest holes) is, by curve ids:
/// the smallest region whose outer loop holds every drawn curve of the stored outer loop, with as
/// many holes, each holding the drawn curves of a stored hole. An exact match is the smallest there
/// is; curves the sketch no longer has, or that the file lists as one, make the stored sets smaller.
fn match_by_ids<'r>(region: &[Value], drawn: &HashMap<String, String>, sc: &'r [ScRegion]) -> Option<&'r ScRegion> {
    let outer = loop_ids(region.iter().find(|l| l["outer"].as_bool() == Some(true))?, drawn);
    if outer.is_empty() {
        return None;
    }
    let holes: Vec<BTreeSet<String>> = region.iter().filter(|l| l["outer"].as_bool() != Some(true)).map(|l| loop_ids(l, drawn)).collect();
    sc.iter()
        .filter(|r| {
            let theirs: BTreeSet<String> = r.curves.iter().cloned().collect();
            let their_holes: Vec<BTreeSet<String>> = r.holes.iter().map(|h| h.iter().cloned().collect()).collect();
            outer.is_subset(&theirs) && their_holes.len() == holes.len() && holes.iter().all(|h| their_holes.iter().any(|t| h.is_subset(t)))
        })
        .min_by_key(|r| r.curves.len())
}

/// The regions of a stored profile: the pieces the sketch splits it into when it lists them, else the profile itself.
fn stored_regions(profile: &Value) -> Vec<Vec<Value>> {
    let children: Vec<Vec<Value>> = profile["children"].as_array().into_iter().flatten().filter_map(|c| c.as_array().cloned()).collect();
    if children.is_empty() { vec![profile["loops"].as_array().cloned().unwrap_or_default()] } else { children }
}

/// Which of SolidCraft's regions are the profiles a feature selected: matched by their curves where
/// every curve of the stored loops was drawn, else by area (the SolidCraft regions lying inside the
/// stored loops). Returns the regions' outer curve ids and how many stored curves the sketch no longer has.
pub fn pick(profile_loops: &Value, sketch: &Value, drawn: &HashMap<String, String>, sc: &[ScRegion]) -> (Vec<Vec<String>>, usize) {
    let curves: HashMap<&str, &Value> = sketch["curves"].as_array().into_iter().flatten().filter_map(|c| Some((c["id"].as_str()?, c))).collect();
    let mut picked: Vec<Vec<String>> = Vec::new();
    let mut missing = 0;
    for profile in profile_loops.as_array().into_iter().flatten() {
        let by_ids: Option<Vec<&ScRegion>> = stored_regions(profile).iter().map(|r| match_by_ids(r, drawn, sc)).collect();
        let found: Vec<&ScRegion> = match by_ids {
            Some(regions) => regions,
            None => {
                for (k, r) in stored_regions(profile).iter().enumerate() {
                    let ids: Vec<BTreeSet<String>> = r.iter().map(|l| loop_ids(l, drawn)).collect();
                    let raw: Vec<Vec<&str>> = r.iter().map(|l| l["curves"].as_array().into_iter().flatten().map(|c| c["id"].as_str().unwrap_or("?")).collect()).collect();
                    log::debug!("stored region {k}: loops {raw:?} as drawn {ids:?}");
                }
                log::debug!("SolidCraft regions: {:?}", sc.iter().map(|r| (&r.curves, &r.holes)).collect::<Vec<_>>());
                let loops = profile["loops"].as_array().cloned().unwrap_or_default();
                let (polygons, gone) = dump_polygons(&loops, &curves);
                missing += gone;
                let segs = segments(&polygons, true);
                log::debug!("file loops as polygons (mm): {polygons:?}; SolidCraft region points: {:?}", sc.iter().map(|r| (r.point, &r.curves)).collect::<Vec<_>>());
                sc.iter().filter(|r| inside(&segs, r.point)).collect()
            }
        };
        for r in found {
            if !picked.contains(&r.curves) {
                picked.push(r.curves.clone());
            }
        }
    }
    (picked, missing)
}
