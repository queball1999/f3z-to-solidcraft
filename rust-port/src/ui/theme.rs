use eframe::egui::{self, Color32, CornerRadius, FontData, FontDefinitions, FontFamily, FontId, Stroke, TextStyle, Visuals};
use log::{error, info};

/// The accent used when the system's cannot be read, as in QSnippet.
const FALLBACK_ACCENT: Color32 = Color32::from_rgb(0x9c, 0x00, 0x00);
/// A system highlight colour less saturated than this (0 to 255) is a grey, not an accent.
const MINIMUM_SATURATION: f32 = 20.0;
/// Above this brightness an accent takes black text, below it white.
const LIGHT_ACCENT: f32 = 150.0;

/// The window's colours by role: the Windows 11 palettes of QSnippet's ThemeManager, as the Qt window uses them.
#[derive(Clone, Copy, Debug)]
pub struct Palette {
    pub dark: bool,
    pub window: Color32,
    pub panel: Color32,
    pub card: Color32,
    pub input: Color32,
    pub hover: Color32,
    pub selected: Color32,
    pub text: Color32,
    pub text_muted: Color32,
    pub border: Color32,
    pub border_strong: Color32,
    pub danger: Color32,
    pub warning: Color32,
    pub success: Color32,
    pub accent: Color32,
    pub on_accent: Color32,
    pub highlight: Color32,
}

/// A colour at `alpha` (0 to 1) opacity.
pub fn translucent(c: Color32, alpha: f32) -> Color32 {
    Color32::from_rgba_unmultiplied(c.r(), c.g(), c.b(), (alpha * 255.0).round() as u8)
}

/// White or black at `alpha` opacity.
fn tint(white: bool, alpha: f32) -> Color32 {
    let v = if white { 255 } else { 0 };
    Color32::from_rgba_unmultiplied(v, v, v, (alpha * 255.0).round() as u8)
}

/// Qt's HSV saturation (0 to 255) of a colour.
fn saturation(c: Color32) -> f32 {
    let (r, g, b) = (c.r() as f32, c.g() as f32, c.b() as f32);
    let max = r.max(g).max(b);
    let min = r.min(g).min(b);
    if max == 0.0 { 0.0 } else { (max - min) / max * 255.0 }
}

/// Black for a light background, white for a dark one.
fn contrast_text(c: Color32) -> Color32 {
    let luminance = 0.299 * c.r() as f32 + 0.587 * c.g() as f32 + 0.114 * c.b() as f32;
    if luminance > LIGHT_ACCENT { Color32::BLACK } else { Color32::WHITE }
}

/// The system accent colour (Windows: the DWM accent), or the fallback when it is a grey or cannot be read.
fn system_accent() -> Color32 {
    #[cfg(windows)]
    {
        use winreg::RegKey;
        use winreg::enums::HKEY_CURRENT_USER;
        let key = RegKey::predef(HKEY_CURRENT_USER).open_subkey(r"Software\Microsoft\Windows\DWM");
        match key.and_then(|k| k.get_value::<u32, _>("AccentColor")) {
            // Stored as 0xAABBGGRR.
            Ok(v) => {
                let c = Color32::from_rgb((v & 0xff) as u8, ((v >> 8) & 0xff) as u8, ((v >> 16) & 0xff) as u8);
                if saturation(c) > MINIMUM_SATURATION {
                    return c;
                }
            }
            Err(e) => error!("The system accent colour could not be read: {e}"),
        }
    }
    FALLBACK_ACCENT
}

/// Whether the system is in dark mode (Windows: apps use the dark theme); dark when it does not say.
pub fn system_is_dark() -> bool {
    #[cfg(windows)]
    {
        use winreg::RegKey;
        use winreg::enums::HKEY_CURRENT_USER;
        let key = RegKey::predef(HKEY_CURRENT_USER).open_subkey(r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize");
        if let Ok(v) = key.and_then(|k| k.get_value::<u32, _>("AppsUseLightTheme")) {
            return v == 0;
        }
    }
    true
}

impl Palette {
    /// The palette for dark or light mode, with the system accent.
    pub fn new(dark: bool) -> Palette {
        let accent = system_accent();
        let base = if dark {
            Palette {
                dark,
                window: Color32::from_rgb(0x20, 0x20, 0x20),
                panel: Color32::from_rgb(0x2b, 0x2b, 0x2b),
                card: tint(true, 0.05),
                input: tint(true, 0.06),
                hover: Color32::from_rgb(0x39, 0x39, 0x39),
                selected: Color32::from_rgb(0x58, 0x58, 0x58),
                text: Color32::WHITE,
                text_muted: tint(true, 0.6),
                border: tint(true, 0.08),
                border_strong: tint(true, 0.28),
                danger: Color32::from_rgb(0xfc, 0x4f, 0x4f),
                warning: Color32::from_rgb(0xff, 0xd7, 0x5e),
                success: Color32::from_rgb(0x6c, 0xc4, 0x6c),
                accent,
                on_accent: contrast_text(accent),
                highlight: translucent(accent, 0.18),
            }
        } else {
            Palette {
                dark,
                window: Color32::from_rgb(0xf3, 0xf3, 0xf3),
                panel: Color32::WHITE,
                card: tint(false, 0.04),
                input: Color32::WHITE,
                hover: Color32::from_rgb(0xec, 0xec, 0xec),
                selected: Color32::from_rgb(0xdc, 0xdc, 0xdc),
                text: Color32::BLACK,
                text_muted: tint(false, 0.55),
                border: tint(false, 0.08),
                border_strong: tint(false, 0.3),
                danger: Color32::from_rgb(0xc4, 0x2b, 0x1c),
                warning: Color32::from_rgb(0x8a, 0x61, 0x00),
                success: Color32::from_rgb(0x15, 0x73, 0x47),
                accent,
                on_accent: contrast_text(accent),
                highlight: translucent(accent, 0.18),
            }
        };
        base
    }

    /// The colour of a status (`ok`, `warning`, `error`), or the text colour for none.
    pub fn state(&self, state: &str) -> Color32 {
        match state {
            "ok" => self.success,
            "warning" => self.warning,
            "error" => self.danger,
            _ => self.text,
        }
    }
}

/// Load Windows' own UI fonts (Segoe UI, Segoe UI Semibold, Consolas) so the window reads as the Qt one does.
pub fn install_fonts(ctx: &egui::Context) {
    let mut fonts = FontDefinitions::default();
    let dir = std::env::var("WINDIR").map(|w| std::path::PathBuf::from(w).join("Fonts")).unwrap_or_default();
    let mut add = |name: &str, file: &str, family: FontFamily| match std::fs::read(dir.join(file)) {
        Ok(bytes) => {
            fonts.font_data.insert(name.to_owned(), std::sync::Arc::new(FontData::from_owned(bytes)));
            fonts.families.entry(family).or_default().insert(0, name.to_owned());
        }
        Err(e) => error!("Font {file} could not be loaded: {e}"),
    };
    add("segoe", "segoeui.ttf", FontFamily::Proportional);
    add("consolas", "consola.ttf", FontFamily::Monospace);
    if let Ok(bytes) = std::fs::read(dir.join("seguisb.ttf")) {
        fonts.font_data.insert("segoe-semibold".into(), std::sync::Arc::new(FontData::from_owned(bytes)));
        fonts.families.insert(FontFamily::Name("semibold".into()), vec!["segoe-semibold".into(), "segoe".into()]);
    } else {
        fonts.families.insert(FontFamily::Name("semibold".into()), fonts.families[&FontFamily::Proportional].clone());
    }
    if let Ok(bytes) = std::fs::read(dir.join("segoeuib.ttf")) {
        fonts.font_data.insert("segoe-bold".into(), std::sync::Arc::new(FontData::from_owned(bytes)));
        fonts.families.insert(FontFamily::Name("bold".into()), vec!["segoe-bold".into(), "segoe".into()]);
    } else {
        fonts.families.insert(FontFamily::Name("bold".into()), fonts.families[&FontFamily::Proportional].clone());
    }
    ctx.set_fonts(fonts);
}

/// A semibold (600) font of `size` points.
pub fn semibold(size: f32) -> FontId {
    FontId::new(size, FontFamily::Name("semibold".into()))
}

/// A bold (700) font of `size` points.
pub fn bold(size: f32) -> FontId {
    FontId::new(size, FontFamily::Name("bold".into()))
}

/// Style egui's own widgets as the Qt style sheet styles them: inputs, buttons, checkboxes, scroll bars, tooltips.
pub fn apply(ctx: &egui::Context, p: &Palette) {
    let mut visuals = if p.dark { Visuals::dark() } else { Visuals::light() };
    visuals.panel_fill = p.window;
    visuals.window_fill = p.panel;
    visuals.extreme_bg_color = p.input;
    visuals.faint_bg_color = p.card;
    visuals.override_text_color = Some(p.text);
    visuals.hyperlink_color = p.accent;
    visuals.selection.bg_fill = p.selected;
    visuals.selection.stroke = Stroke::new(1.0_f32, p.accent);
    visuals.text_cursor.stroke = Stroke::new(1.5_f32, p.text);
    let radius = CornerRadius::same(6);
    for (w, fill) in [
        (&mut visuals.widgets.noninteractive, p.input),
        (&mut visuals.widgets.inactive, p.input),
        (&mut visuals.widgets.hovered, p.hover),
        (&mut visuals.widgets.active, p.selected),
        (&mut visuals.widgets.open, p.input),
    ] {
        w.bg_fill = fill;
        w.weak_bg_fill = fill;
        w.corner_radius = radius;
        w.bg_stroke = Stroke::new(1.0_f32, p.border);
        w.fg_stroke = Stroke::new(1.0_f32, p.text);
        w.expansion = 0.0;
    }
    visuals.widgets.noninteractive.bg_stroke = Stroke::new(1.0_f32, p.border);
    visuals.widgets.noninteractive.fg_stroke = Stroke::new(1.0_f32, p.text);
    visuals.widgets.inactive.fg_stroke = Stroke::new(1.0_f32, p.text);
    visuals.window_stroke = Stroke::new(1.0_f32, p.border);
    visuals.window_corner_radius = CornerRadius::same(4);
    visuals.popup_shadow = egui::Shadow::NONE;
    ctx.set_visuals(visuals);
    ctx.style_mut(|s| {
        s.spacing.item_spacing = egui::vec2(6.0, 6.0);
        s.spacing.button_padding = egui::vec2(12.0, 6.0);
        s.spacing.interact_size.y = 30.0;
        s.spacing.scroll = egui::style::ScrollStyle { bar_width: 8.0, floating: true, ..egui::style::ScrollStyle::solid() };
        s.text_styles.insert(TextStyle::Body, FontId::proportional(12.0));
        s.text_styles.insert(TextStyle::Button, FontId::proportional(12.0));
        s.text_styles.insert(TextStyle::Monospace, FontId::monospace(12.0));
        s.text_styles.insert(TextStyle::Small, FontId::proportional(11.0));
        s.visuals.widgets.inactive.fg_stroke = Stroke::new(1.0_f32, p.text);
    });
    info!("Theme applied: {}", if p.dark { "dark" } else { "light" });
}
