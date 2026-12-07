mod theme;
mod widgets;
mod worker;

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{Receiver, Sender, channel};

use eframe::egui::{self, Align, CornerRadius, FontId, Layout, RichText, Stroke, TextureHandle, Vec2};
use log::{error, info};

use crate::cli::Args;
use crate::config::{self, config_path};
use crate::errors::ConversionError;
use crate::progress::{Channel, Event};
use theme::{Palette, bold, semibold, translucent};
use widgets::{COMPACT_HEIGHT, EMPTY_HEIGHT, Section};
use worker::{CANCELLED, CONVERTED, ConversionOptions, FAILED, MISMATCH};

const WINDOW_TITLE: &str = "f3z to SolidCraft";
/// The line under the title in the window's header.
const APP_TAGLINE: &str = "Convert Fusion .f3z and .f3d designs and FreeCAD .FCStd files to SolidCraft, keeping the feature history";
/// Side of the logo in the header, in pixels.
const LOGO_SIZE: f32 = 52.0;
/// Groups the window under its own taskbar button, with its own icon.
const APP_USER_MODEL_ID: &str = "f3z-to-solidcraft.converter";
/// The source list grows with its rows up to this many, then scrolls.
const VISIBLE_SOURCES: usize = 4;
/// How spare height is shared out: a third to the upload section and two thirds to the run log;
/// the filler under them takes next to nothing beside those, and all of it once both are collapsed.
const UPLOAD_STRETCH: f32 = 100.0;
const LOGS_STRETCH: f32 = 200.0;
const FILLER_STRETCH: f32 = 1.0;
/// The run log's least height.
const LOG_MIN_HEIGHT: f32 = 170.0;
/// The window's least width, and the height it opens at.
const MIN_WIDTH: f32 = 620.0;
const START_HEIGHT: f32 = 406.0;

/// A run under way: its events, its cancel flag and its thread.
struct Run {
    rx: Receiver<Event>,
    cancel: Arc<AtomicBool>,
    thread: Option<std::thread::JoinHandle<()>>,
}

/// The converter's window: drop sources, choose how to export, convert.
struct ConverterApp {
    args: Args,
    log_path: PathBuf,
    palette: Palette,
    logo: Option<TextureHandle>,
    sources: Vec<(PathBuf, bool)>,
    selected: Option<usize>,
    /// Checks of dropped items still running: their id and how many items each has.
    checks: Vec<(usize, usize)>,
    check_tx: Sender<(Vec<(PathBuf, bool)>, usize, usize)>,
    check_rx: Receiver<(Vec<(PathBuf, bool)>, usize, usize)>,
    next_check: usize,
    output_dir: String,
    solidcraft_dir: String,
    open_check: bool,
    recursive: bool,
    force: bool,
    exact: bool,
    upload: Section,
    output: Section,
    advanced: Section,
    logs: Section,
    run: Option<Run>,
    cancel_requested: bool,
    run_done: bool,
    /// The worst outcome of the run so far, for the status line's colour.
    run_state: &'static str,
    file_number: usize,
    file_total: usize,
    done: usize,
    total: usize,
    /// True from the start of a run until its log, progress bar and footer are shown, which waits for the sections above to close.
    logs_pending: bool,
    progress_visible: bool,
    status: String,
    status_state: &'static str,
    run_log: String,
    banner: Option<(&'static str, String, String)>,
    saved: Vec<PathBuf>,
    close_pending: bool,
    /// The height the window opened at, and what its content needed at the last fit.
    start_height: Option<f32>,
    fitted: f32,
    /// The content's natural height last frame, to share out the spare height.
    natural: f32,
}

/// The logo, for the header and the window icon.
fn load_logo() -> Option<image::RgbaImage> {
    let path = config::project_dir().join("assets").join("icon.png");
    match image::open(&path) {
        Ok(img) => Some(img.to_rgba8()),
        Err(e) => {
            error!("The logo could not be read from {}: {e}", path.display());
            None
        }
    }
}

/// Tell Windows this is its own application, so the taskbar shows its icon.
fn set_taskbar_identity() {
    #[cfg(windows)]
    {
        #[link(name = "shell32")]
        unsafe extern "system" {
            fn SetCurrentProcessExplicitAppUserModelID(id: *const u16) -> i32;
        }
        let wide: Vec<u16> = APP_USER_MODEL_ID.encode_utf16().chain(std::iter::once(0)).collect();
        // SAFETY: a null-terminated UTF-16 string that outlives the call.
        let hr = unsafe { SetCurrentProcessExplicitAppUserModelID(wide.as_ptr()) };
        if hr != 0 {
            error!("The taskbar identity could not be set: HRESULT {hr:#x}");
        }
    }
}

/// Open a file or folder with the system's own program for it.
fn open_path(path: &Path) -> Result<(), String> {
    #[cfg(windows)]
    let result = std::process::Command::new("explorer").arg(path).spawn();
    #[cfg(not(windows))]
    let result = std::process::Command::new("xdg-open").arg(path).spawn();
    result.map(|_| info!("Opened {}", path.display())).map_err(|e| {
        error!("The system could not open {}: {e}", path.display());
        format!("Could not open {}", path.display())
    })
}

impl ConverterApp {
    /// Build the window and fill it from the command line and the configuration.
    fn new(cc: &eframe::CreationContext<'_>, args: Args, log_path: PathBuf) -> Self {
        theme::install_fonts(&cc.egui_ctx);
        let palette = Palette::new(theme::system_is_dark());
        theme::apply(&cc.egui_ctx, &palette);
        let logo = load_logo().map(|img| {
            let size = [img.width() as usize, img.height() as usize];
            cc.egui_ctx.load_texture("logo", egui::ColorImage::from_rgba_unmultiplied(size, img.as_raw()), egui::TextureOptions::LINEAR)
        });
        let (check_tx, check_rx) = channel();
        let mut logs = Section::new("Logs", true);
        logs.visible = false;
        let mut app = ConverterApp {
            args,
            log_path,
            palette,
            logo,
            sources: Vec::new(),
            selected: None,
            checks: Vec::new(),
            check_tx,
            check_rx,
            next_check: 0,
            output_dir: String::new(),
            solidcraft_dir: String::new(),
            open_check: false,
            recursive: false,
            force: false,
            exact: false,
            upload: Section::new("Upload", true),
            output: Section::new("Output", true),
            advanced: Section::new("Advanced", false),
            logs,
            run: None,
            cancel_requested: false,
            run_done: false,
            run_state: "ok",
            file_number: 0,
            file_total: 0,
            done: 0,
            total: 0,
            logs_pending: false,
            progress_visible: false,
            status: String::new(),
            status_state: "",
            run_log: String::new(),
            banner: None,
            saved: Vec::new(),
            close_pending: false,
            start_height: None,
            fitted: 0.0,
            natural: 0.0,
        };
        app.load_initial_values(&cc.egui_ctx);
        app
    }

    /// Fill the options from the command line, then from the configuration file.
    fn load_initial_values(&mut self, ctx: &egui::Context) {
        let settings = match config_path(self.args.config.as_deref()) {
            Some(p) => config::read_settings(&p).unwrap_or_else(|e| {
                error!("The window starts without the configuration: {e}");
                self.set_status(&e.to_string(), "error");
                BTreeMap::new()
            }),
            None => BTreeMap::new(),
        };
        let pick = |given: &Option<String>, keys: &[&str]| given.clone().filter(|s| !s.is_empty()).or_else(|| keys.iter().find_map(|k| settings.get(*k).filter(|v| !v.is_empty()).cloned())).unwrap_or_default();
        self.output_dir = pick(&self.args.output_dir, &["output_dir"]);
        self.solidcraft_dir = pick(&self.args.solidcraft_dir, &["solidcraft_dir", "solvecraft_dir"]);
        self.open_check = self.args.open;
        self.recursive = self.args.recursive;
        self.force = self.args.force;
        self.exact = self.args.exact_on_mismatch;
        if let Some(source) = self.args.source.clone() {
            self.add_paths(ctx, vec![source]);
        }
    }

    /// Whether a conversion is under way.
    fn is_running(&self) -> bool {
        self.run.is_some()
    }

    /// Show a line beside the Convert button, coloured by `state` (`ok`, `warning`, `error`, or none).
    fn set_status(&mut self, text: &str, state: &'static str) {
        self.status = text.to_owned();
        self.status_state = state;
    }

    /// Check dropped or chosen items on a worker thread; what can be converted is added when it is done.
    fn add_paths(&mut self, ctx: &egui::Context, paths: Vec<PathBuf>) {
        let id = self.next_check;
        self.next_check += 1;
        self.checks.push((id, paths.len()));
        self.set_status(&format!("Checking {} item(s)", paths.len()), "");
        let repaint = ctx.clone();
        worker::spawn_check(paths, self.check_tx.clone(), id, move || repaint.request_repaint());
    }

    /// Add checked items to the sources.
    fn on_sources_checked(&mut self, usable: Vec<(PathBuf, bool)>, ignored: usize, id: usize) {
        self.checks.retain(|(c, _)| *c != id);
        if !usable.is_empty() && self.run_done {
            // Something new starts over: the last run's log makes way for the next.
            self.reset_run();
        }
        let added = usable.len();
        for (path, folder) in usable {
            if !self.sources.iter().any(|(p, _)| *p == path) {
                self.sources.push((path, folder));
            }
        }
        info!("Sources now {}; ignored {ignored} of {} added", self.sources.len(), added + ignored);
        if ignored > 0 {
            self.set_status(&format!("Ignored {ignored} item(s) that are not .f3z, .f3d or .FCStd files or folders"), "warning");
        } else {
            self.set_status("", "");
        }
    }

    /// Ask for Fusion and FreeCAD files and add them.
    fn choose_files(&mut self, ctx: &egui::Context) {
        if let Some(files) = rfd::FileDialog::new().set_title("Choose Fusion or FreeCAD files").add_filter("Fusion and FreeCAD designs", &["f3z", "f3d", "FCStd"]).pick_files() {
            self.add_paths(ctx, files);
        }
    }

    /// Ask for a folder of Fusion and FreeCAD files and add it.
    fn choose_folder(&mut self, ctx: &egui::Context) {
        if let Some(folder) = rfd::FileDialog::new().set_title("Choose a folder of Fusion or FreeCAD files").pick_folder() {
            self.add_paths(ctx, vec![folder]);
        }
    }

    /// Forget every source.
    fn clear_sources(&mut self) {
        self.sources.clear();
        self.selected = None;
        self.set_status("", "");
    }

    /// Put the window back as it opened: no run log, no status, the button reading Convert.
    fn reset_run(&mut self) {
        info!("Run log cleared");
        self.run_done = false;
        self.logs_pending = false;
        self.run_log.clear();
        self.logs.visible = false;
        self.banner = None;
        self.set_status("", "");
        // Closed since the run began; the advanced options keep its place if they are open.
        self.upload.expanded = !self.advanced.expanded;
    }

    /// The settings the window's fields set, to override the configuration file's.
    fn overrides(&self) -> BTreeMap<String, String> {
        let mut m = BTreeMap::new();
        m.insert("solidcraft_dir".into(), self.solidcraft_dir.trim().trim_matches('"').to_owned());
        m.insert("output_dir".into(), self.output_dir.trim().trim_matches('"').to_owned());
        if let Some(n) = &self.args.fillet_split_edges {
            m.insert("fillet_split_edges".into(), n.clone());
        }
        m
    }

    /// Read what the window is set to.
    fn collect_options(&self) -> ConversionOptions {
        ConversionOptions {
            items: self.sources.iter().map(|(p, _)| p.clone()).collect(),
            recursive: self.recursive,
            force: self.force,
            exact_on_mismatch: self.exact,
            also_open: self.open_check,
            config_path: config_path(self.args.config.as_deref()),
            overrides: self.overrides(),
        }
    }

    /// Do what the button reads: cancel the run, clear the finished one, or convert what is listed.
    fn on_convert_clicked(&mut self, ctx: &egui::Context) {
        if self.is_running() {
            self.cancel_conversion();
        } else if self.run_done {
            self.reset_run();
        } else {
            self.start_conversion(ctx);
        }
    }

    /// Ask the run to stop at the end of the step under way; nothing of the file being converted is saved.
    fn cancel_conversion(&mut self) {
        let Some(run) = &self.run else { return };
        if self.cancel_requested {
            return;
        }
        info!("Cancel asked for");
        self.cancel_requested = true;
        run.cancel.store(true, Ordering::SeqCst);
        self.set_status("Cancelling after the current step", "warning");
    }

    /// Start converting the sources on a worker thread.
    fn start_conversion(&mut self, ctx: &egui::Context) {
        if self.is_running() || !self.checks.is_empty() || self.sources.is_empty() {
            return;
        }
        self.run_state = "ok";
        self.cancel_requested = false;
        // What was dropped and the options are not needed during the run; collapsed, they leave the room to the log.
        self.advanced.expanded = false;
        self.upload.expanded = false;
        self.output.expanded = false;
        self.run_log.clear();
        self.banner = None;
        self.logs_pending = true;
        self.file_number = 0;
        self.file_total = 0;
        self.done = 0;
        self.total = 0;
        self.saved.clear();
        self.set_status("Starting", "");
        let (tx, rx) = channel();
        let cancel = worker::cancel_flag();
        let repaint_ctx = ctx.clone();
        let channel = Channel::new(tx, cancel.clone(), Box::new(move || repaint_ctx.request_repaint()));
        let options = self.collect_options();
        let thread = std::thread::spawn(move || worker::run_conversion(options, channel));
        self.run = Some(Run { rx, cancel, thread: Some(thread) });
    }

    /// Show the progress bar and the footer and slide the run log in, once a run has started and the sections above have closed.
    fn show_pending_logs(&mut self, ctx: &egui::Context) {
        if !self.logs_pending || self.upload.is_sliding(ctx) || self.output.is_sliding(ctx) {
            return;
        }
        self.logs_pending = false;
        self.progress_visible = self.is_running();
        self.logs.slide_in(ctx);
    }

    /// Add a line to the run log.
    fn log_line(&mut self, line: &str) {
        self.run_log.push_str(line);
        self.run_log.push('\n');
    }

    /// The progress label: the file's place when the run has several, then the percentage.
    fn progress_label(&self) -> String {
        let percent = if self.total > 0 { format!("{}%", 100 * self.done / self.total) } else { "\u{2026}".into() };
        let place = if self.file_total > 1 { format!("{}/{} \u{00B7} ", self.file_number, self.file_total) } else { String::new() };
        place + &percent
    }

    /// Handle what the run sent.
    fn on_event(&mut self, event: Event) {
        match event {
            Event::Progressed(done, total) => {
                self.done = done;
                self.total = total;
            }
            Event::StepStarted(what) => self.set_status(&what, ""),
            Event::StepFinished(what, status) => self.log_line(&format!("  {status:<8} {what}")),
            Event::FileStarted(n, total, source) => {
                self.log_line(&format!("[{n}/{total}] {source}"));
                self.file_number = n;
                self.file_total = total;
                self.done = 0;
                self.total = 0;
            }
            Event::FileFinished(outcome, detail) => {
                let state = match outcome.as_str() {
                    CONVERTED => "ok",
                    MISMATCH | CANCELLED => "warning",
                    FAILED => "error",
                    _ => "warning",
                };
                if state == "error" || (state == "warning" && self.run_state == "ok") {
                    self.run_state = state;
                }
                self.log_line(&format!("  {}: {detail}\n", outcome.to_uppercase()));
            }
            Event::Noted(line) => self.log_line(&line),
            Event::Stopped(reason) => {
                self.log_line(&format!("Stopped: {reason}"));
                self.set_status(&format!("Could not start: {reason}"), "error");
                self.advanced.expanded = true;
            }
            Event::AllFinished(saved, total, designs) => self.on_all_finished(saved, total, designs),
        }
    }

    /// Sum the run up in the result banner and empty the source list, leaving the run log to read.
    fn on_all_finished(&mut self, saved: usize, total: usize, designs: Vec<PathBuf>) {
        self.run_done = true;
        self.saved = designs;
        // The banner says it now; the status line would only repeat it.
        self.set_status("", "");
        let noun = if total == 1 { "design" } else { "designs" };
        let log = self.log_path.display().to_string();
        if self.cancel_requested {
            // The sources stay listed, so the run can be started again.
            self.banner = Some(("warning", "Conversion cancelled".into(), format!("{saved} of {total} {noun} saved before the cancel.")));
            self.log_line(&format!("Cancelled: {saved} of {total} saved. Details in {log}"));
            return;
        }
        let state = if saved == total { self.run_state } else { "error" };
        self.banner = Some(match state {
            "ok" => ("ok", "Conversion complete".into(), format!("{saved} of {total} {noun} saved, matching the original.")),
            "warning" => ("warning", "Saved with differences".into(), format!("{saved} of {total} {noun} saved; the log says what differs.")),
            _ => ("error", "Not everything was converted".into(), format!("{saved} of {total} {noun} saved; the log says why.")),
        });
        self.log_line(&format!("Done: {saved} of {total} saved. Details in {log}"));
        self.sources.clear();
        self.selected = None;
    }

    /// Put the window back in its waiting state once the run's thread has ended, or close it if that was asked for.
    fn on_thread_finished(&mut self, ctx: &egui::Context) {
        if let Some(mut run) = self.run.take()
            && let Some(t) = run.thread.take()
        {
            let _ = t.join();
        }
        self.progress_visible = false;
        // A finished run keeps the upload section closed until its log is cleared; a run that could not
        // start has nothing to clear, so the section is back at once, unless the advanced options opened in its place.
        if !self.run_done {
            self.upload.expanded = !self.advanced.expanded;
        }
        self.output.expanded = true;
        if self.close_pending {
            ctx.send_viewport_cmd(egui::ViewportCommand::Close);
        }
    }

    /// Open what the last run saved: its one design in SolidCraft, or the folder of its first when it saved several.
    fn open_saved(&mut self) {
        let Some(first) = self.saved.first().cloned() else { return };
        if self.saved.len() > 1 {
            if let Err(e) = open_path(first.parent().unwrap_or(Path::new("."))) {
                self.set_status(&e, "error");
            }
            return;
        }
        let opened = worker::window_config(config_path(self.args.config.as_deref()).as_deref(), &self.overrides()).and_then(|c| crate::convert::open_design(&c, &first));
        if let Err(e) = opened {
            error!("The saved design could not be opened: {e}");
            self.set_status(&e.to_string(), "error");
        }
    }

    /// Take in what the background threads sent since the last frame.
    fn poll(&mut self, ctx: &egui::Context) {
        while let Ok((usable, ignored, id)) = self.check_rx.try_recv() {
            self.on_sources_checked(usable, ignored, id);
            if self.close_pending && self.checks.is_empty() && !self.is_running() {
                ctx.send_viewport_cmd(egui::ViewportCommand::Close);
            }
        }
        let mut finished = false;
        if let Some(run) = &self.run {
            let events: Vec<Event> = run.rx.try_iter().collect();
            finished = run.thread.as_ref().is_some_and(|t| t.is_finished());
            for e in events {
                self.on_event(e);
            }
        }
        if finished {
            // Events sent just before the thread ended.
            if let Some(run) = &self.run {
                let rest: Vec<Event> = run.rx.try_iter().collect();
                for e in rest {
                    self.on_event(e);
                }
            }
            self.on_thread_finished(ctx);
        }
    }

    /// Cancel a run and hold the window open until it stops, so SolidCraft is not left running,
    /// and until dropped items are checked.
    fn handle_close(&mut self, ctx: &egui::Context) {
        if !ctx.input(|i| i.viewport().close_requested()) {
            return;
        }
        if !self.is_running() && self.checks.is_empty() {
            return;
        }
        ctx.send_viewport_cmd(egui::ViewportCommand::CancelClose);
        self.close_pending = true;
        if self.is_running() {
            info!("Close asked for during a run; cancelling it first");
            self.cancel_conversion();
            ctx.send_viewport_cmd(egui::ViewportCommand::Title(format!("{WINDOW_TITLE} (closing after the current step)")));
        } else {
            info!("Close asked for while dropped items are checked; closing when that is done");
        }
    }

    /// The header: the logo, the application's name and a line saying what it does.
    fn header(&self, ui: &mut egui::Ui) {
        let p = self.palette;
        ui.horizontal(|ui| {
            ui.spacing_mut().item_spacing.x = 12.0;
            match &self.logo {
                Some(t) => {
                    ui.add(egui::Image::new(t).fit_to_exact_size(Vec2::splat(LOGO_SIZE)));
                }
                None => {
                    ui.allocate_exact_size(Vec2::splat(LOGO_SIZE), egui::Sense::hover());
                }
            }
            ui.vertical(|ui| {
                ui.spacing_mut().item_spacing.y = 2.0;
                ui.add_space(6.0);
                ui.label(RichText::new(WINDOW_TITLE).font(bold(18.0)).color(p.text));
                ui.add(egui::Label::new(RichText::new(APP_TAGLINE).color(p.text_muted)).wrap());
            });
        });
    }

    /// The Upload section: the drop zone and the source list. `extra` is the spare height it is given.
    fn upload_section(&mut self, ui: &mut egui::Ui, ctx: &egui::Context, extra: f32) {
        let p = self.palette;
        let running = self.is_running();
        let has_sources = !self.sources.is_empty();
        let checking: usize = self.checks.iter().map(|(_, n)| n).sum();
        let dragging = !running && ctx.input(|i| !i.raw.hovered_files.is_empty());
        let (title, hint) = if has_sources {
            (format!("{} item(s) to convert", self.sources.len()), "Drop more, or click to choose files")
        } else {
            ("Drop Fusion or FreeCAD files or folders here".to_owned(), ".f3z, .f3d and .FCStd, or click to choose files")
        };
        let mut choose_files = false;
        let mut choose_folder = false;
        let mut clear = false;
        let rows: Vec<String> = self.sources.iter().map(|(p, folder)| if *folder { format!("{}\\", p.display()) } else { p.display().to_string() }).collect();
        let mut selected = self.selected;
        let toggled = self.upload.show(ui, &p, extra, |ui, extra| {
            ui.spacing_mut().item_spacing.y = 12.0;
            let base = if has_sources || checking > 0 { COMPACT_HEIGHT } else { EMPTY_HEIGHT };
            ui.add_enabled_ui(!running, |ui| {
                if widgets::act(&widgets::drop_zone(ui, &p, &title, hint, base + extra, dragging)) {
                    choose_files = true;
                }
            });
            if has_sources || checking > 0 {
                ui.add_enabled_ui(!running, |ui| {
                    ui.spacing_mut().item_spacing.y = 6.0;
                    if let Some(i) = widgets::source_list(ui, &p, &rows, checking.min(VISIBLE_SOURCES), VISIBLE_SOURCES, selected) {
                        selected = Some(i);
                    }
                    ui.horizontal(|ui| {
                        if widgets::act(&widgets::button(ui, "Add folder", 0.0, Vec2::new(12.0, 6.0))) {
                            choose_folder = true;
                        }
                        ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                            if widgets::act(&widgets::button(ui, "Clear", 0.0, Vec2::new(12.0, 6.0))) {
                                clear = true;
                            }
                        });
                    });
                });
            }
        });
        self.selected = selected;
        if toggled {
            info!("Upload section {}", if self.upload.expanded { "opened" } else { "closed" });
        }
        if choose_files {
            self.choose_files(ctx);
        }
        if choose_folder {
            self.choose_folder(ctx);
        }
        if clear {
            self.clear_sources();
        }
    }

    /// The Output section: where designs are saved, opening them, and the advanced options.
    fn output_section(&mut self, ui: &mut egui::Ui) {
        let p = self.palette;
        let running = self.is_running();
        let mut advanced_toggled = false;
        let (output_dir, open_check, recursive, force, exact, solidcraft_dir, advanced) =
            (&mut self.output_dir, &mut self.open_check, &mut self.recursive, &mut self.force, &mut self.exact, &mut self.solidcraft_dir, &mut self.advanced);
        self.output.show(ui, &p, 0.0, |ui, _| {
            egui::Frame::new()
                .fill(p.card)
                .stroke(Stroke::new(1.0_f32, p.border))
                .corner_radius(CornerRadius::same(8))
                .inner_margin(egui::Margin::symmetric(14, 12))
                .show(ui, |ui| {
                    ui.set_width(ui.available_width());
                    ui.spacing_mut().item_spacing.y = 10.0;
                    ui.add_enabled_ui(!running, |ui| {
                        ui.horizontal(|ui| {
                            ui.label(RichText::new("Save to").color(p.text_muted));
                            widgets::path_field(ui, &p, output_dir, "Next to each source file", "Choose where designs are saved", true)
                                .on_hover_text("Each source saves NAME.sc, NAME.script.json and NAME.report.txt here");
                        });
                        widgets::checkbox(ui, &p, open_check, "Open each design in SolidCraft when it is saved");
                    });
                    advanced_toggled = advanced.show(ui, &p, 0.0, |ui, _| {
                        ui.add_enabled_ui(!running, |ui| {
                            ui.spacing_mut().item_spacing.y = 8.0;
                            ui.indent("advanced", |ui| {
                                widgets::checkbox(ui, &p, recursive, "Include subfolders of dropped folders");
                                widgets::checkbox(ui, &p, force, "Overwrite existing designs");
                                widgets::checkbox(ui, &p, exact, "Insert the original solid when the rebuilt history does not match").on_hover_text("A part this happens to has no feature history");
                                ui.horizontal(|ui| {
                                    ui.label(RichText::new("SolidCraft folder").color(p.text_muted));
                                    widgets::path_field(ui, &p, solidcraft_dir, "Folder holding solidcraft-cli.exe", "Choose the SolidCraft folder", true);
                                });
                            });
                        });
                    });
                });
        });
        // The advanced options take the upload section's place while open, so the window stays near its size.
        if advanced_toggled && !self.is_running() && !self.run_done {
            self.upload.expanded = !self.advanced.expanded;
        }
    }

    /// The banner that says how a finished run went, with buttons to open the log file and what was saved.
    fn result_banner(&mut self, ui: &mut egui::Ui) {
        let Some((state, title, detail)) = self.banner.clone() else { return };
        let p = self.palette;
        let colour = p.state(state);
        let mut open_log = false;
        let mut open_saved = false;
        let saved = self.saved.len();
        egui::Frame::new().fill(translucent(colour, 0.12)).stroke(Stroke::new(1.0_f32, colour)).corner_radius(CornerRadius::same(8)).inner_margin(egui::Margin::symmetric(14, 10)).show(ui, |ui| {
            ui.set_width(ui.available_width());
            ui.horizontal(|ui| {
                let buttons = if saved > 0 { 190.0 } else { 90.0 };
                ui.vertical(|ui| {
                    ui.set_width((ui.available_width() - buttons).max(120.0));
                    ui.spacing_mut().item_spacing.y = 2.0;
                    ui.label(RichText::new(&title).font(semibold(12.0)).color(colour));
                    ui.add(egui::Label::new(RichText::new(&detail).color(p.text)).wrap());
                });
                ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                    if saved > 0 {
                        let (text, tip) = if saved == 1 { ("Open design", "Open the saved design in SolidCraft") } else { ("Open folder", "Open the folder the first design was saved in") };
                        if widgets::act(&widgets::button(ui, text, 0.0, Vec2::new(12.0, 4.0)).on_hover_text(tip).on_hover_cursor(egui::CursorIcon::PointingHand)) {
                            open_saved = true;
                        }
                    }
                    if widgets::act(&widgets::button(ui, "Open log", 0.0, Vec2::new(12.0, 4.0))
                        .on_hover_text("Open the log file, which has every step of the run and the report of each design")
                        .on_hover_cursor(egui::CursorIcon::PointingHand))
                    {
                        open_log = true;
                    }
                });
            });
        });
        if open_log && let Err(e) = open_path(&self.log_path.clone()) {
            self.set_status(&e, "error");
        }
        if open_saved {
            self.open_saved();
        }
    }

    /// The status line with the Close and Convert buttons.
    fn run_row(&mut self, ui: &mut egui::Ui, ctx: &egui::Context) {
        let p = self.palette;
        let running = self.is_running();
        let (text, enabled) = if running {
            (if self.cancel_requested { "Cancelling" } else { "Cancel" }, !self.cancel_requested)
        } else {
            (if self.run_done { "Clear" } else { "Convert" }, self.run_done || (!self.sources.is_empty() && self.checks.is_empty()))
        };
        let mut convert = false;
        let mut close = false;
        ui.horizontal(|ui| {
            ui.spacing_mut().item_spacing.x = 12.0;
            let close_visible = self.run_done && !running;
            let buttons = 140.0 + if close_visible { 110.0 } else { 0.0 };
            ui.allocate_ui_with_layout(Vec2::new((ui.available_width() - buttons).max(100.0), 34.0), Layout::left_to_right(Align::Center), |ui| {
                ui.add(egui::Label::new(RichText::new(&self.status).color(p.state(self.status_state))).wrap());
            });
            ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                if widgets::act(&widgets::convert_button(ui, &p, text, running, enabled)) {
                    convert = true;
                }
                if close_visible && widgets::act(&widgets::button(ui, "Close", 0.0, Vec2::new(28.0, 8.0)).on_hover_text("Close the converter")) {
                    close = true;
                }
            });
        });
        if convert {
            self.on_convert_clicked(ctx);
        }
        if close {
            ctx.send_viewport_cmd(egui::ViewportCommand::Close);
        }
    }

    /// The progress bar and its label.
    fn progress_row(&self, ui: &mut egui::Ui) {
        if !self.progress_visible {
            return;
        }
        let p = self.palette;
        ui.horizontal(|ui| {
            ui.spacing_mut().item_spacing.x = 10.0;
            let label = self.progress_label();
            let width = (ui.available_width() - 70.0).max(50.0);
            ui.allocate_ui_with_layout(Vec2::new(width, 16.0), Layout::left_to_right(Align::Center), |ui| widgets::pulsing_bar(ui, &p, self.done, self.total, width));
            ui.with_layout(Layout::right_to_left(Align::Center), |ui| ui.label(RichText::new(label).color(p.text_muted)));
        });
    }

    /// The run log in the Logs section. `extra` is the spare height it is given.
    fn logs_section(&mut self, ui: &mut egui::Ui, extra: f32) {
        let p = self.palette;
        let log = &self.run_log;
        self.logs.show(ui, &p, extra, |ui, extra| {
            let height = LOG_MIN_HEIGHT + extra;
            egui::Frame::new().fill(p.input).stroke(Stroke::new(1.0_f32, p.border)).corner_radius(CornerRadius::same(6)).inner_margin(egui::Margin::same(6)).show(ui, |ui| {
                ui.set_width(ui.available_width());
                egui::ScrollArea::both().min_scrolled_height(height - 12.0).max_height(height - 12.0).stick_to_bottom(true).auto_shrink([false, false]).show(ui, |ui| {
                    ui.add(egui::Label::new(RichText::new(log.as_str()).font(FontId::monospace(12.0)).color(p.text)).extend());
                });
            });
        });
    }

    /// Lay the window out, top to bottom, sharing spare height as the Qt layout's stretch factors do.
    fn layout(&mut self, ui: &mut egui::Ui, ctx: &egui::Context) {
        let spare = (ui.available_height() - self.natural).max(0.0);
        let upload_open = self.upload.expanded && !self.upload.is_sliding(ctx);
        let logs_open = self.logs.visible && self.logs.expanded && !self.logs.is_sliding(ctx);
        let weights = (if upload_open { UPLOAD_STRETCH } else { 0.0 }) + (if logs_open { LOGS_STRETCH } else { 0.0 }) + FILLER_STRETCH;
        let upload_extra = if upload_open { spare * UPLOAD_STRETCH / weights } else { 0.0 };
        let logs_extra = if logs_open { spare * LOGS_STRETCH / weights } else { 0.0 };
        let top = ui.cursor().min.y;
        ui.spacing_mut().item_spacing.y = 12.0;
        self.header(ui);
        self.upload_section(ui, ctx, upload_extra);
        self.output.visible = !self.sources.is_empty();
        if self.sources.is_empty() {
            // The advanced options go with the Output section; closing them brings the drop zone back.
            if self.advanced.expanded && !self.is_running() && !self.run_done {
                self.upload.expanded = true;
            }
            self.advanced.expanded = false;
        }
        self.output_section(ui);
        self.result_banner(ui);
        self.run_row(ui, ctx);
        self.progress_row(ui);
        self.logs_section(ui, logs_extra);
        if self.is_running() && !self.logs_pending {
            ui.vertical_centered(|ui| ui.label(RichText::new("This can take a while, please be patient.").color(self.palette.text_muted)));
        }
        self.natural = ui.cursor().min.y - top - 12.0 - upload_extra - logs_extra;
    }

    /// Bring the window's height back to the one it opened at, or to what is showing needs when that is more.
    fn fit_window(&mut self, ctx: &egui::Context) {
        let Some(start) = self.start_height else { return };
        if ctx.input(|i| i.viewport().maximized.unwrap_or(false) || i.viewport().fullscreen.unwrap_or(false)) {
            return;
        }
        let needed = (self.natural + 36.0).ceil();
        if (needed - self.fitted).abs() < 1.0 {
            return;
        }
        self.fitted = needed;
        let height = start.max(needed);
        let current = ctx.input(|i| i.viewport().inner_rect.map(|r| r.height())).unwrap_or(height);
        if (height - current).abs() >= 1.0 {
            let width = ctx.input(|i| i.viewport().inner_rect.map(|r| r.width())).unwrap_or(MIN_WIDTH);
            ctx.send_viewport_cmd(egui::ViewportCommand::InnerSize(Vec2::new(width, height)));
        }
    }
}

impl eframe::App for ConverterApp {
    fn update(&mut self, ctx: &egui::Context, _frame: &mut eframe::Frame) {
        self.poll(ctx);
        self.handle_close(ctx);
        if !self.is_running() && widgets::first_pass(ctx) {
            let dropped: Vec<PathBuf> = ctx.input(|i| i.raw.dropped_files.iter().filter_map(|f| f.path.clone()).collect());
            if !dropped.is_empty() {
                info!("Dropped {} item(s)", dropped.len());
                self.add_paths(ctx, dropped);
            }
        }
        self.show_pending_logs(ctx);
        egui::CentralPanel::default().frame(egui::Frame::new().fill(self.palette.window).inner_margin(egui::Margin::same(18))).show(ctx, |ui| {
            self.layout(ui, ctx);
        });
        if self.start_height.is_none() {
            self.start_height = ctx.input(|i| i.viewport().inner_rect.map(|r| r.height()));
            self.fitted = (self.natural + 36.0).ceil();
        } else {
            self.fit_window(ctx);
        }
        if self.is_running() || !self.checks.is_empty() || self.upload.is_sliding(ctx) || self.output.is_sliding(ctx) || self.logs.is_sliding(ctx) || self.advanced.is_sliding(ctx) {
            ctx.request_repaint();
        }
    }
}

/// Show the converter's window and run until it is closed.
pub fn launch(args: &Args, log_path: &Path) -> Result<(), ConversionError> {
    set_taskbar_identity();
    let mut viewport = egui::ViewportBuilder::default()
        .with_title(WINDOW_TITLE)
        .with_inner_size([653.0, START_HEIGHT])
        .with_min_inner_size([MIN_WIDTH, 200.0])
        .with_app_id(APP_USER_MODEL_ID)
        .with_drag_and_drop(true);
    if let Some(img) = load_logo() {
        viewport = viewport.with_icon(Arc::new(egui::IconData { width: img.width(), height: img.height(), rgba: img.into_raw() }));
    }
    let options = eframe::NativeOptions { viewport, centered: true, ..Default::default() };
    let args = args.clone();
    let log_path = log_path.to_path_buf();
    info!("Window opened");
    eframe::run_native(WINDOW_TITLE, options, Box::new(move |cc| Ok(Box::new(ConverterApp::new(cc, args, log_path)))))
        .map_err(|e| ConversionError::new(format!("the window could not be opened: {e}")))?;
    info!("Window closed");
    Ok(())
}
