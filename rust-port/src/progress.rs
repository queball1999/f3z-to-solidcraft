use std::io::Write;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::Sender;

use crate::errors::{CANCELLED, ConversionError};

/// Where a conversion shows its progress, and where a cancel takes effect: the terminal or the window.
pub trait Progress {
    /// Start counting a new file from nothing.
    fn begin(&mut self);
    /// Add steps to the total; it grows as the documents are read.
    fn expect(&mut self, steps: usize) -> Result<(), ConversionError>;
    /// Show the step now in progress.
    fn start(&mut self, what: &str) -> Result<(), ConversionError>;
    /// Report a finished step (with one of the outcome statuses, or none) and move on.
    fn finish(&mut self, what: &str, status: &str) -> Result<(), ConversionError>;
}

/// The error a run stops with when `flag` is set.
fn check(flag: &AtomicBool) -> Result<(), ConversionError> {
    if flag.load(Ordering::SeqCst) { Err(ConversionError::new(CANCELLED)) } else { Ok(()) }
}

/// Progress on the terminal: a counter and a line per finished step on stderr.
pub struct Terminal {
    done: usize,
    total: usize,
    cancel: Arc<AtomicBool>,
}

impl Terminal {
    /// A terminal display, cancelled when `cancel` is set (Ctrl+C).
    pub fn new(cancel: Arc<AtomicBool>) -> Self {
        Terminal { done: 0, total: 0, cancel }
    }
}

impl Progress for Terminal {
    fn begin(&mut self) {
        self.done = 0;
        self.total = 0;
    }

    fn expect(&mut self, steps: usize) -> Result<(), ConversionError> {
        check(&self.cancel)?;
        self.total += steps;
        Ok(())
    }

    fn start(&mut self, what: &str) -> Result<(), ConversionError> {
        check(&self.cancel)?;
        eprint!("\r\x1b[2K[{}/{}] {what}", self.done, self.total);
        let _ = std::io::stderr().flush();
        Ok(())
    }

    fn finish(&mut self, what: &str, status: &str) -> Result<(), ConversionError> {
        self.done += 1;
        let colour = match status {
            "exact" => "\x1b[32m",
            "inferred" => "\x1b[33m",
            "FAILED" => "\x1b[31m",
            "skipped" => "\x1b[2m",
            _ => "",
        };
        eprintln!("\r\x1b[2K  {colour}{status:<8}\x1b[0m {what}");
        check(&self.cancel)
    }
}

/// What the conversion thread tells the window.
#[derive(Debug, Clone)]
pub enum Event {
    /// Steps done and known in the current file; a total of 0 shows the bar as busy.
    Progressed(usize, usize),
    StepStarted(String),
    StepFinished(String, String),
    /// number, total, path
    FileStarted(usize, usize, String),
    /// outcome, detail
    FileFinished(String, String),
    /// A line worth showing that is not about one file.
    Noted(String),
    /// Why nothing could be converted at all.
    Stopped(String),
    /// saved, total, and the designs saved
    AllFinished(usize, usize, Vec<std::path::PathBuf>),
}

/// Progress sent to the window over a channel; a cancel from the window takes effect between steps.
pub struct Channel {
    done: usize,
    total: usize,
    tx: Sender<Event>,
    cancel: Arc<AtomicBool>,
    repaint: Box<dyn Fn() + Send>,
}

impl Channel {
    /// A display that sends to `tx`, asks the window to repaint after each event, and stops when `cancel` is set.
    pub fn new(tx: Sender<Event>, cancel: Arc<AtomicBool>, repaint: Box<dyn Fn() + Send>) -> Self {
        Channel { done: 0, total: 0, tx, cancel, repaint }
    }

    /// Send an event to the window.
    pub fn send(&self, event: Event) {
        let _ = self.tx.send(event);
        (self.repaint)();
    }

    /// Whether the window asked to cancel.
    pub fn cancelled(&self) -> bool {
        self.cancel.load(Ordering::SeqCst)
    }
}

impl Progress for Channel {
    fn begin(&mut self) {
        self.done = 0;
        self.total = 0;
        self.send(Event::Progressed(0, 0));
    }

    fn expect(&mut self, steps: usize) -> Result<(), ConversionError> {
        check(&self.cancel)?;
        self.total += steps;
        self.send(Event::Progressed(self.done, self.total));
        Ok(())
    }

    fn start(&mut self, what: &str) -> Result<(), ConversionError> {
        check(&self.cancel)?;
        self.send(Event::StepStarted(what.to_owned()));
        Ok(())
    }

    fn finish(&mut self, what: &str, status: &str) -> Result<(), ConversionError> {
        self.done += 1;
        self.send(Event::StepFinished(what.to_owned(), status.to_owned()));
        self.send(Event::Progressed(self.done, self.total));
        check(&self.cancel)
    }
}
