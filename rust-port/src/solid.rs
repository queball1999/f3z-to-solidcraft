use serde_json::Value;

/// Bounding boxes closer than this (mm) count as the same size.
pub const BOUNDS_TOLERANCE: f64 = 0.05;
/// Volumes closer than this fraction count as the same.
pub const VOLUME_TOLERANCE: f64 = 1e-4;

/// What a set of bodies measures: what a rebuild and its original are compared by.
#[derive(Clone, Debug, PartialEq)]
pub struct Solid {
    /// None when SolidCraft cannot close the bodies into a solid, so has no volume for them.
    pub volume: Option<f64>,
    pub low: [f64; 3],
    pub high: [f64; 3],
    pub faces: u64,
}

/// A number rounded to `places` decimals, printed as Python prints a float (`33.0`, `26.5`).
pub fn py_float(value: f64, places: i32) -> String {
    let scale = 10f64.powi(places);
    let v = (value * scale).round() / scale + 0.0;
    let text = format!("{v}");
    if text.contains('.') || text.contains('e') || text.contains("inf") || text.contains("NaN") { text } else { format!("{text}.0") }
}

/// A list of numbers as Python prints one: `[33.0, 26.5, 6.5]`.
pub fn py_list(values: &[f64], places: i32) -> String {
    format!("[{}]", values.iter().map(|v| py_float(*v, places)).collect::<Vec<_>>().join(", "))
}

impl Solid {
    /// The bounding box's size, rounded as the report prints it.
    pub fn size(&self) -> [f64; 3] {
        [0, 1, 2].map(|i| ((self.high[i] - self.low[i]) * 1e4).round() / 1e4)
    }

    /// The size as the report prints it.
    pub fn size_text(&self) -> String {
        py_list(&self.size(), 4)
    }

    /// The volume as the report prints it.
    pub fn volume_text(&self) -> String {
        match self.volume {
            None => "volume unknown (open surfaces)".into(),
            Some(v) => format!("volume {v:.1} mm3"),
        }
    }

    /// Why this solid is not `other`, or an empty string when it is (same volume and bounds).
    pub fn differs_from(&self, other: &Solid) -> String {
        if let (Some(a), Some(b)) = (self.volume, other.volume)
            && (a - b).abs() > VOLUME_TOLERANCE * b.abs().max(1.0)
        {
            return format!("volume {a:.1} against {b:.1} mm3");
        }
        let apart = (0..3).any(|i| (self.low[i] - other.low[i]).abs() > BOUNDS_TOLERANCE || (self.high[i] - other.high[i]).abs() > BOUNDS_TOLERANCE);
        if apart {
            return format!("bounds {}..{} against {}..{}", py_list(&self.low, 4), py_list(&self.high, 4), py_list(&other.low, 4), py_list(&other.high, 4));
        }
        String::new()
    }
}

/// Add up what SolidCraft measured of some bodies (`measure` or `eval` replies), or None when there are none.
pub fn measured(bodies: &[Value]) -> Option<Solid> {
    let boxes: Vec<&Value> = bodies.iter().map(|b| &b["bbox"]).filter(|b| b.is_object()).collect();
    if boxes.is_empty() {
        return None;
    }
    let volumes: Vec<Option<f64>> = bodies.iter().map(|b| b["volume_mm3"].as_f64()).collect();
    let volume = if volumes.iter().any(Option::is_none) { None } else { Some(volumes.iter().flatten().sum()) };
    let pick = |key: &str, i: usize, best: fn(f64, f64) -> f64, start: f64| {
        let v = boxes.iter().filter_map(|b| b[key][i].as_f64()).fold(start, best);
        (v * 1e4).round() / 1e4
    };
    Some(Solid {
        volume,
        low: [0, 1, 2].map(|i| pick("min", i, f64::min, f64::INFINITY)),
        high: [0, 1, 2].map(|i| pick("max", i, f64::max, f64::NEG_INFINITY)),
        faces: bodies.iter().filter_map(|b| b["faces"].as_u64()).sum(),
    })
}
