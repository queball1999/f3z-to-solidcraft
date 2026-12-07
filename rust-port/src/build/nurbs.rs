use serde_json::Value;

use crate::units::vec3;

/// A NURBS curve in the plane: degree, knots, control points and weights (all 1 when not rational).
pub struct Nurbs {
    pub degree: usize,
    pub knots: Vec<f64>,
    pub points: Vec<[f64; 2]>,
    pub weights: Vec<f64>,
}

/// Knots this close count as one.
const KNOT_EPS: f64 = 1e-12;

impl Nurbs {
    /// Read the `nurbs` geometry of a dump curve (sketch cm), or None when it is not one.
    pub fn from_dump(geometry: &Value) -> Option<Nurbs> {
        let n = geometry.get("nurbs").unwrap_or(geometry);
        let degree = n["degree"].as_u64()? as usize;
        let knots: Vec<f64> = n["knots"].as_array()?.iter().filter_map(Value::as_f64).collect();
        let points: Vec<[f64; 2]> = n["controlPoints"].as_array()?.iter().filter_map(vec3).map(|p| [p[0], p[1]]).collect();
        let mut weights: Vec<f64> = n["weights"].as_array().map(|w| w.iter().filter_map(Value::as_f64).collect()).unwrap_or_default();
        if weights.len() != points.len() {
            weights = vec![1.0; points.len()];
        }
        (degree >= 1 && knots.len() == points.len() + degree + 1).then_some(Nurbs { degree, knots, points, weights })
    }

    /// Whether every weight is 1, so the curve is a plain B-spline.
    pub fn is_polynomial(&self) -> bool {
        self.weights.iter().all(|w| (w - 1.0).abs() < 1e-12)
    }

    /// The point at parameter `t` (de Boor on homogeneous points).
    pub fn at(&self, t: f64) -> [f64; 2] {
        let p = self.degree;
        let n = self.points.len();
        let t = t.clamp(self.knots[p], self.knots[n]);
        let mut k = p;
        while k < n - 1 && t >= self.knots[k + 1] {
            k += 1;
        }
        let mut d: Vec<[f64; 3]> = (0..=p)
            .map(|j| {
                let i = k + j - p;
                let w = self.weights[i];
                [self.points[i][0] * w, self.points[i][1] * w, w]
            })
            .collect();
        for r in 1..=p {
            for j in (r..=p).rev() {
                let i = k + j - p;
                let den = self.knots[i + p + 1 - r] - self.knots[i];
                let a = if den.abs() < KNOT_EPS { 0.0 } else { (t - self.knots[i]) / den };
                for c in 0..3 {
                    d[j][c] = (1.0 - a) * d[j - 1][c] + a * d[j][c];
                }
            }
        }
        [d[p][0] / d[p][2], d[p][1] / d[p][2]]
    }

    /// `count + 1` points along the curve, from its start to its end.
    pub fn sample(&self, count: usize) -> Vec<[f64; 2]> {
        let (a, b) = (self.knots[self.degree], self.knots[self.points.len()]);
        (0..=count).map(|i| self.at(a + (b - a) * i as f64 / count as f64)).collect()
    }

    /// Insert knot `u` once (Boehm), keeping the curve.
    fn insert(&mut self, u: f64) {
        let p = self.degree;
        let n = self.points.len();
        let mut k = p;
        while k < n - 1 && u >= self.knots[k + 1] {
            k += 1;
        }
        let mut pts = Vec::with_capacity(n + 1);
        for i in 0..=n {
            if i + p <= k {
                pts.push(self.points[i]);
            } else if i > k {
                pts.push(self.points[i - 1]);
            } else {
                let den = self.knots[i + p] - self.knots[i];
                let a = if den.abs() < KNOT_EPS { 0.0 } else { (u - self.knots[i]) / den };
                let (q, r) = (self.points[i - 1], self.points[i]);
                pts.push([(1.0 - a) * q[0] + a * r[0], (1.0 - a) * q[1] + a * r[1]]);
            }
        }
        self.knots.insert(k + 1, u);
        self.points = pts;
        self.weights = vec![1.0; self.points.len()];
    }

    /// Split a clamped polynomial B-spline into Bézier pieces of `degree + 1` control points each,
    /// by raising every interior knot to multiplicity `degree`. None when the curve is rational or not clamped.
    pub fn bezier_pieces(&self) -> Option<Vec<Vec<[f64; 2]>>> {
        let p = self.degree;
        if !self.is_polynomial() {
            return None;
        }
        let n = self.points.len();
        let clamped = |range: std::ops::Range<usize>, v: f64| range.clone().all(|i| (self.knots[i] - v).abs() < KNOT_EPS);
        if !clamped(0..p + 1, self.knots[0]) || !clamped(n..n + p + 1, self.knots[n + p]) {
            return None;
        }
        let mut c = Nurbs { degree: p, knots: self.knots.clone(), points: self.points.clone(), weights: self.weights.clone() };
        let interior: Vec<f64> = {
            let mut v: Vec<f64> = c.knots[p + 1..n].to_vec();
            v.dedup_by(|a, b| (*a - *b).abs() < KNOT_EPS);
            v
        };
        for u in interior {
            let mult = c.knots.iter().filter(|k| (**k - u).abs() < KNOT_EPS).count();
            for _ in mult..p {
                c.insert(u);
            }
        }
        let pieces = (c.points.len() - 1) / p;
        Some((0..pieces).map(|i| c.points[i * p..=i * p + p].to_vec()).collect())
    }
}

/// Points along an elliptical arc or ellipse of the dump (sketch cm): centre, major axis direction,
/// radii and angles; `count + 1` points from its start to its end, counter-clockwise about its normal.
pub fn ellipse_points(g: &Value, count: usize) -> Option<Vec<[f64; 2]>> {
    let c = vec3(&g["center"])?;
    let major = vec3(&g["majorAxis"])?;
    let len = major[0].hypot(major[1]);
    let u = [major[0] / len, major[1] / len];
    let flip = vec3(&g["normal"]).is_some_and(|n| n[2] < 0.0);
    let v = if flip { [u[1], -u[0]] } else { [-u[1], u[0]] };
    let (a, b) = (g["majorRadius"].as_f64()?, g["minorRadius"].as_f64()?);
    let (s, mut e) = (g["startAngle"].as_f64().unwrap_or(0.0), g["endAngle"].as_f64().unwrap_or(std::f64::consts::TAU));
    while e <= s {
        e += std::f64::consts::TAU;
    }
    Some(
        (0..=count)
            .map(|i| {
                let t = s + (e - s) * i as f64 / count as f64;
                [c[0] + a * t.cos() * u[0] + b * t.sin() * v[0], c[1] + a * t.cos() * u[1] + b * t.sin() * v[1]]
            })
            .collect(),
    )
}
