use serde_json::{Value, json};

/// Millimetres per centimetre: the dump keeps lengths in cm, SolidCraft takes mm.
pub const MM_PER_CM: f64 = 10.0;

/// Read a dump vector `[x, y, z]` in cm.
pub fn vec3(v: &Value) -> Option<[f64; 3]> {
    let a = v.as_array()?;
    Some([a.first()?.as_f64()?, a.get(1)?.as_f64()?, a.get(2).and_then(Value::as_f64).unwrap_or(0.0)])
}

/// A sketch-space point in cm as SolidCraft's `[x, y]` in mm.
pub fn xy_mm(p: [f64; 3]) -> Value {
    json!([p[0] * MM_PER_CM, p[1] * MM_PER_CM])
}

/// A model-space point in cm as SolidCraft's `[x, y, z]` in mm.
pub fn xyz_mm(p: [f64; 3]) -> Value {
    json!([p[0] * MM_PER_CM, p[1] * MM_PER_CM, p[2] * MM_PER_CM])
}

/// Distance between two points in the plane, ignoring z.
pub fn dist2(a: [f64; 3], b: [f64; 3]) -> f64 {
    (a[0] - b[0]).hypot(a[1] - b[1])
}

/// The cross product `a x b`.
pub fn cross(a: [f64; 3], b: [f64; 3]) -> [f64; 3] {
    [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]
}
