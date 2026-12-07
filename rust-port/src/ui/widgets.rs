use std::path::PathBuf;

use eframe::egui::{
    self, Align2, Color32, CornerRadius, CursorIcon, FontId, Id, Pos2, Rect, Response, Sense, Shape, Stroke, StrokeKind, Ui, UiBuilder, Vec2, emath::easing,
};

use super::theme::{Palette, semibold, translucent};

/// How long a section takes to slide open or shut, in seconds (Qt: 160 ms, OutCubic).
const SLIDE_S: f32 = 0.16;
/// The skeleton pulse: one cycle in seconds, how far each bar trails the one above, and its opacity range.
const CYCLE_S: f64 = 1.4;
const STEP_OFFSET: f64 = 0.08;
const ALPHA_MIN: f32 = 0.06;
const ALPHA_RANGE: f32 = 0.10;
/// Bar widths of the skeleton rows, as fractions of the row.
const SKELETON_WIDTHS: [f32; 8] = [0.72, 0.55, 0.82, 0.64, 0.48, 0.77, 0.6, 0.69];
/// The step under way glows between these opacities of the accent.
const STEP_ALPHA_MIN: f32 = 0.18;
const STEP_ALPHA_RANGE: f32 = 0.5;
/// While the total is not known, a segment this share of the bar sweeps across it.
const SWEEP_WIDTH: f32 = 0.3;
/// Height of the drop zone while it is the only thing in the window, and once sources are listed under it.
pub const EMPTY_HEIGHT: f32 = 220.0;
pub const COMPACT_HEIGHT: f32 = 96.0;
/// Height of a row of the source list.
pub const ROW_HEIGHT: f32 = 26.0;

/// Whether a click on `r` should act: egui may run a frame's UI twice with the same input when the
/// first pass is discarded, and an action taken in both passes would happen twice (Convert would
/// start a run and cancel it at once), so actions are taken in the first pass only.
pub fn act(r: &Response) -> bool {
    r.clicked() && r.ctx.current_pass_index() == 0
}

/// Whether this is the first pass of the frame, where input such as dropped files is acted on.
pub fn first_pass(ctx: &egui::Context) -> bool {
    ctx.current_pass_index() == 0
}

/// Where the shared pulse is, from 0 to 1.
pub fn pulse_phase(ui: &Ui) -> f64 {
    (ui.input(|i| i.time) % CYCLE_S) / CYCLE_S
}

/// A titled section that slides open and shut when its title is clicked.
pub struct Section {
    pub title: &'static str,
    pub expanded: bool,
    /// The content's full height at its last layout, for the slide.
    full_height: f32,
    /// Whether the section is on screen; a hidden section that is shown slides in from nothing when open.
    pub visible: bool,
    id: Id,
}

impl Section {
    /// A section, open or collapsed, visible.
    pub fn new(title: &'static str, expanded: bool) -> Self {
        Section { title, expanded, full_height: 0.0, visible: true, id: Id::new(("section", title)) }
    }

    /// How open the section is now, from 0 to 1, moving towards where it is set.
    fn openness(&self, ctx: &egui::Context) -> f32 {
        ctx.animate_bool_with_time_and_easing(self.id.with("open"), self.expanded && self.visible, SLIDE_S, easing::cubic_out)
    }

    /// Whether it is on its way open or shut.
    pub fn is_sliding(&self, ctx: &egui::Context) -> bool {
        let t = self.openness(ctx);
        t > 0.0 && t < 1.0
    }

    /// Show a hidden section; it slides open from nothing when it is set open.
    pub fn slide_in(&mut self, ctx: &egui::Context) {
        if !self.visible {
            ctx.animate_bool_with_time(self.id.with("open"), false, 0.0);
            self.visible = true;
        }
    }

    /// Draw the title and, as far as the slide has got, the content. Returns whether the title was clicked.
    pub fn show(&mut self, ui: &mut Ui, p: &Palette, extra: f32, add: impl FnOnce(&mut Ui, f32)) -> bool {
        if !self.visible {
            return false;
        }
        let header = ui
            .horizontal(|ui| {
                ui.spacing_mut().item_spacing.x = 6.0;
                let (r, _) = ui.allocate_exact_size(Vec2::new(10.0, 16.0), Sense::hover());
                let c = r.center();
                let pts = if self.expanded {
                    vec![Pos2::new(c.x - 3.5, c.y - 1.75), Pos2::new(c.x, c.y + 1.75), Pos2::new(c.x + 3.5, c.y - 1.75)]
                } else {
                    vec![Pos2::new(c.x - 1.75, c.y - 3.5), Pos2::new(c.x + 1.75, c.y), Pos2::new(c.x - 1.75, c.y + 3.5)]
                };
                ui.painter().add(Shape::line(pts, Stroke::new(1.5_f32, p.text)));
                ui.add(egui::Label::new(egui::RichText::new(self.title).font(semibold(12.0)).color(p.text)).selectable(false));
            })
            .response
            .interact(Sense::click());
        let clicked = act(&header.on_hover_cursor(CursorIcon::PointingHand));
        if clicked {
            self.expanded = !self.expanded;
        }
        let t = self.openness(ui.ctx());
        if t <= 0.0 {
            return clicked;
        }
        let width = ui.available_width();
        let shown = if t >= 1.0 { None } else { Some(self.full_height * t) };
        let top = ui.cursor().min;
        let max = Rect::from_min_size(top, Vec2::new(width, f32::INFINITY));
        let mut child = ui.new_child(UiBuilder::new().max_rect(max).layout(egui::Layout::top_down(egui::Align::Min)));
        if let Some(h) = shown {
            child.set_clip_rect(Rect::from_min_size(top, Vec2::new(width, h)).intersect(ui.clip_rect()));
        }
        add(&mut child, if shown.is_some() { 0.0 } else { extra });
        let used = child.min_rect().height();
        if shown.is_none() {
            self.full_height = used;
        }
        ui.allocate_exact_size(Vec2::new(width, shown.unwrap_or(used)), Sense::hover());
        clicked
    }
}

/// Points along a rounded rectangle's outline, for a dashed border.
fn rounded_outline(rect: Rect, r: f32) -> Vec<Pos2> {
    let mut pts = Vec::new();
    let corners = [
        (Pos2::new(rect.max.x - r, rect.min.y + r), -90.0f32),
        (Pos2::new(rect.max.x - r, rect.max.y - r), 0.0),
        (Pos2::new(rect.min.x + r, rect.max.y - r), 90.0),
        (Pos2::new(rect.min.x + r, rect.min.y + r), 180.0),
    ];
    for (c, start) in corners {
        for k in 0..=8 {
            let a = (start + 90.0 * k as f32 / 8.0).to_radians();
            pts.push(Pos2::new(c.x + r * a.cos(), c.y + r * a.sin()));
        }
    }
    pts.push(pts[0]);
    pts
}

/// The area files and folders are dropped on; a click on it asks to browse instead.
pub fn drop_zone(ui: &mut Ui, p: &Palette, title: &str, hint: &str, height: f32, dragging: bool) -> Response {
    let (rect, response) = ui.allocate_exact_size(Vec2::new(ui.available_width(), height), Sense::click());
    let response = response.on_hover_cursor(CursorIcon::PointingHand);
    let enabled = ui.is_enabled();
    response.widget_info(|| egui::WidgetInfo::labeled(egui::WidgetType::Button, enabled, title));
    let painter = ui.painter_at(rect.expand(2.0));
    let inner = rect.shrink(1.0);
    painter.rect_filled(inner, CornerRadius::same(10), if dragging { p.highlight } else { p.card });
    let stroke = Stroke::new(2.0_f32, if dragging { p.accent } else { p.border_strong });
    painter.extend(Shape::dashed_line(&rounded_outline(inner, 10.0), stroke, 6.0, 4.0));
    let fade = |c: Color32| if enabled { c } else { translucent(c, 0.5) };
    let center = rect.center();
    painter.text(Pos2::new(center.x, center.y - 10.0), Align2::CENTER_CENTER, title, semibold(15.0), fade(p.text));
    painter.text(Pos2::new(center.x, center.y + 12.0), Align2::CENTER_CENTER, hint, FontId::proportional(12.0), fade(p.text_muted));
    response
}

/// A path that can be typed or browsed for: a text field with a clear button, and Browse.
pub fn path_field(ui: &mut Ui, p: &Palette, text: &mut String, placeholder: &str, caption: &str, pick_folder: bool) -> Response {
    ui.horizontal(|ui| {
        let browse_width = 76.0;
        let width = (ui.available_width() - browse_width - 6.0).max(80.0);
        let edit = egui::TextEdit::singleline(text)
            .hint_text(egui::RichText::new(placeholder).color(p.text_muted))
            .desired_width(width)
            .margin(egui::Margin::symmetric(8, 6));
        let response = ui.add(edit);
        if !text.is_empty() && (response.hovered() || response.has_focus()) {
            // Qt's clear button: a small cross at the field's right end.
            let r = Rect::from_center_size(Pos2::new(response.rect.max.x - 14.0, response.rect.center().y), Vec2::splat(16.0));
            let clear = ui.interact(r, response.id.with("clear"), Sense::click());
            ui.painter().text(r.center(), Align2::CENTER_CENTER, "\u{2715}", FontId::proportional(11.0), if clear.hovered() { p.text } else { p.text_muted });
            if act(&clear) {
                text.clear();
            }
        }
        if act(&ui.add_sized([browse_width, 30.0], egui::Button::new("Browse"))) {
            let start = PathBuf::from(text.trim().trim_matches('"'));
            let mut dialog = rfd::FileDialog::new().set_title(caption);
            if start.is_dir() {
                dialog = dialog.set_directory(&start);
            }
            let chosen = if pick_folder { dialog.pick_folder() } else { dialog.pick_file() };
            if let Some(c) = chosen {
                *text = c.display().to_string();
            }
        }
        response
    })
    .inner
}

/// Fill a rounded piece of a bar.
fn segment(painter: &egui::Painter, rect: Rect, colour: Color32) {
    if rect.width() <= 0.0 {
        return;
    }
    let r = rect.height().min(rect.width()) / 2.0;
    painter.rect_filled(rect, CornerRadius::same(r.round() as u8), colour);
}

/// A progress bar that keeps moving while work goes on: steps done fill in solid, the step under
/// way pulses ahead of them; with no total yet a segment sweeps across.
pub fn pulsing_bar(ui: &mut Ui, p: &Palette, done: usize, total: usize, width: f32) {
    let (rect, _) = ui.allocate_exact_size(Vec2::new(width, 8.0), Sense::hover());
    let painter = ui.painter_at(rect.expand(1.0));
    let track = rect.shrink(0.5);
    painter.rect(track, CornerRadius::same(4), p.input, Stroke::new(1.0_f32, p.border), StrokeKind::Inside);
    let inner = track.shrink(1.0);
    let phase = pulse_phase(ui) as f32;
    if total == 0 {
        let w = inner.width() * SWEEP_WIDTH;
        let x = inner.min.x - w + phase * (inner.width() + w);
        let seg = Rect::from_min_size(Pos2::new(x, inner.min.y), Vec2::new(w, inner.height())).intersect(inner);
        segment(&painter, seg, p.accent);
    } else {
        let frac = done as f32 / total as f32;
        segment(&painter, Rect::from_min_size(inner.min, Vec2::new(inner.width() * frac.min(1.0), inner.height())), p.accent);
        if frac < 1.0 {
            let glow = translucent(p.accent, STEP_ALPHA_MIN + STEP_ALPHA_RANGE * (1.0 - (2.0 * phase - 1.0).abs()));
            let start = inner.min.x + inner.width() * frac;
            let step = (1.0 / total as f32).min(1.0 - frac);
            segment(&painter, Rect::from_min_size(Pos2::new(start, inner.min.y), Vec2::new(inner.width() * step, inner.height())), glow);
        }
    }
    ui.ctx().request_repaint();
}

/// Shorten `text` in the middle with an ellipsis until it fits `width`, keeping the drive and the file name in view.
pub fn elide_middle(ui: &Ui, text: &str, font: &FontId, width: f32) -> String {
    let measure = |s: &str| ui.ctx().fonts_mut(|f| f.layout_no_wrap(s.to_owned(), font.clone(), Color32::WHITE).size().x);
    if measure(text) <= width {
        return text.to_owned();
    }
    let chars: Vec<char> = text.chars().collect();
    let (mut lo, mut hi) = (0usize, chars.len());
    let make = |keep: usize| {
        let head = keep.div_ceil(2);
        let tail = keep / 2;
        let a: String = chars[..head].iter().collect();
        let b: String = chars[chars.len() - tail..].iter().collect();
        format!("{a}\u{2026}{b}")
    };
    while lo < hi {
        let mid = (lo + hi).div_ceil(2);
        if measure(&make(mid)) <= width { lo = mid } else { hi = mid - 1 }
    }
    make(lo)
}

/// The list of what was dropped: real rows, then pulsing placeholder rows while more are being checked.
/// Grows with its rows up to `visible` of them, then scrolls. Returns the row clicked, if any.
pub fn source_list(ui: &mut Ui, p: &Palette, rows: &[String], skeletons: usize, visible: usize, selected: Option<usize>) -> Option<usize> {
    let count = (rows.len() + skeletons).min(visible).max(1);
    let height = count as f32 * ROW_HEIGHT + 6.0;
    let mut clicked = None;
    egui::Frame::new().fill(p.input).stroke(Stroke::new(1.0_f32, p.border)).corner_radius(CornerRadius::same(6)).inner_margin(egui::Margin::same(3)).show(ui, |ui| {
        ui.set_width(ui.available_width());
        egui::ScrollArea::vertical().max_height(height - 6.0).min_scrolled_height(height - 6.0).auto_shrink([false, true]).show(ui, |ui| {
            let font = FontId::proportional(12.0);
            for (i, row) in rows.iter().enumerate() {
                let (rect, response) = ui.allocate_exact_size(Vec2::new(ui.available_width(), ROW_HEIGHT), Sense::click());
                if selected == Some(i) {
                    ui.painter().rect_filled(rect, CornerRadius::same(4), p.selected);
                } else if response.hovered() && ui.is_enabled() {
                    ui.painter().rect_filled(rect, CornerRadius::same(4), p.hover);
                }
                let text = elide_middle(ui, row, &font, rect.width() - 12.0);
                let colour = if ui.is_enabled() { p.text } else { p.text_muted };
                ui.painter().text(Pos2::new(rect.min.x + 6.0, rect.center().y), Align2::LEFT_CENTER, text, font.clone(), colour);
                if act(&response) {
                    clicked = Some(i);
                }
            }
            let phase = pulse_phase(ui);
            for k in 0..skeletons {
                let index = rows.len() + k;
                let (rect, _) = ui.allocate_exact_size(Vec2::new(ui.available_width(), ROW_HEIGHT), Sense::hover());
                let t = (phase + index as f64 * STEP_OFFSET) % 1.0;
                let alpha = ALPHA_MIN + ALPHA_RANGE * (1.0 - (2.0 * t as f32 - 1.0).abs());
                let w = (rect.width() - 12.0) * SKELETON_WIDTHS[index % SKELETON_WIDTHS.len()];
                let bar = Rect::from_min_size(Pos2::new(rect.min.x + 6.0, rect.center().y - 5.0), Vec2::new(w, 10.0));
                ui.painter().rect_filled(bar, CornerRadius::same(5), translucent(p.text, alpha));
            }
            if skeletons > 0 {
                ui.ctx().request_repaint();
            }
        });
    });
    clicked
}

/// A plain button as the style sheet draws it, at least `min_width` wide.
pub fn button(ui: &mut Ui, text: &str, min_width: f32, padding: Vec2) -> Response {
    ui.scope(|ui| {
        ui.spacing_mut().button_padding = padding;
        ui.add(egui::Button::new(text).min_size(Vec2::new(min_width, 0.0)))
    })
    .inner
}

/// The Convert button: the accent colour, or a red outline while it cancels; greyed when disabled.
pub fn convert_button(ui: &mut Ui, p: &Palette, text: &str, cancel_mode: bool, enabled: bool) -> Response {
    let font = semibold(12.0);
    let galley = ui.ctx().fonts_mut(|f| f.layout_no_wrap(text.to_owned(), font.clone(), p.text));
    let size = Vec2::new(galley.size().x + 56.0, 34.0);
    let (rect, response) = ui.allocate_exact_size(size, if enabled { Sense::click() } else { Sense::hover() });
    let hovered = enabled && response.hovered();
    let (fill, border, colour) = if !enabled {
        (p.border, p.border, p.text_muted)
    } else if cancel_mode {
        (if hovered { p.hover } else { p.input }, p.danger, p.danger)
    } else {
        (p.accent, if hovered { p.text } else { p.accent }, p.on_accent)
    };
    ui.painter().rect(rect, CornerRadius::same(6), fill, Stroke::new(1.0_f32, border), StrokeKind::Inside);
    ui.painter().text(rect.center(), Align2::CENTER_CENTER, text, font, colour);
    response.widget_info(|| egui::WidgetInfo::labeled(egui::WidgetType::Button, enabled, text));
    if enabled { response.on_hover_cursor(CursorIcon::PointingHand) } else { response }
}

/// A checkbox as the Windows style draws it: a small square, filled with the accent and ticked when checked.
pub fn checkbox(ui: &mut Ui, p: &Palette, checked: &mut bool, text: &str) -> Response {
    let font = FontId::proportional(12.0);
    let galley = ui.ctx().fonts_mut(|f| f.layout_no_wrap(text.to_owned(), font.clone(), p.text));
    let size = Vec2::new(16.0 + 8.0 + galley.size().x, 20.0_f32.max(galley.size().y));
    let (rect, mut response) = ui.allocate_exact_size(size, Sense::click());
    let enabled = ui.is_enabled();
    if act(&response) && enabled {
        *checked = !*checked;
        response.mark_changed();
    }
    response.widget_info(|| egui::WidgetInfo::selected(egui::WidgetType::Checkbox, enabled, *checked, text));
    let boxr = Rect::from_min_size(Pos2::new(rect.min.x, rect.center().y - 8.0), Vec2::splat(16.0));
    let fade = |c: Color32| if enabled { c } else { translucent(c, 0.5) };
    if *checked {
        ui.painter().rect_filled(boxr, CornerRadius::same(3), fade(p.accent));
        let c = boxr.center();
        let tick = vec![Pos2::new(c.x - 4.0, c.y), Pos2::new(c.x - 1.0, c.y + 3.0), Pos2::new(c.x + 4.5, c.y - 3.5)];
        ui.painter().add(Shape::line(tick, Stroke::new(1.6_f32, fade(p.on_accent))));
    } else {
        let fill = if response.hovered() && enabled { p.hover } else { p.input };
        ui.painter().rect(boxr, CornerRadius::same(3), fill, Stroke::new(1.0_f32, fade(p.text_muted)), StrokeKind::Inside);
    }
    ui.painter().text(Pos2::new(boxr.max.x + 8.0, rect.center().y), Align2::LEFT_CENTER, text, font, fade(p.text));
    response
}
