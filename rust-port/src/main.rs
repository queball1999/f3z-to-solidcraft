mod build;
mod cli;
mod config;
mod convert;
mod document;
mod errors;
mod freecad;
mod logs;
mod original;
mod progress;
mod session;
mod solid;
mod ui;
mod units;

use std::process::ExitCode;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};

use clap::Parser;
use log::{error, info};

/// Print a file's decoded designs as JSON (`--dump`).
fn dump(source: &std::path::Path) -> Result<(), errors::ConversionError> {
    let designs = document::read(source)?;
    let out: Vec<serde_json::Value> = designs.iter().map(|d| serde_json::json!({"label": d.label, "name": d.name, "linked": d.linked, "dump": d.dump})).collect();
    println!("{}", serde_json::to_string_pretty(&out).unwrap_or_default());
    Ok(())
}

/// Run the converter: the window with --gui, else at the terminal. Logs its start, its end and anything that stops it.
fn main() -> ExitCode {
    let args = cli::Args::parse();
    if args.source.is_none() && !args.gui {
        eprintln!("error: SOURCE is required unless --gui is given");
        return ExitCode::from(2);
    }
    let log_path = match logs::init() {
        Ok(p) => p,
        Err(e) => {
            eprintln!("error: could not start logging: {e:#}");
            return ExitCode::from(1);
        }
    };
    info!("Started: {:?}", std::env::args().collect::<Vec<_>>());
    let cancel = Arc::new(AtomicBool::new(false));
    if !args.gui {
        let flag = cancel.clone();
        // Ctrl+C stops the run between steps; a second one ends the program at once.
        let _ = ctrlc_handler(move || {
            if flag.swap(true, Ordering::SeqCst) {
                std::process::exit(130);
            }
            eprintln!("\nInterrupted; stopping after the current step.");
        });
    }
    let result = if args.dump {
        dump(args.source.as_deref().unwrap_or_else(|| std::path::Path::new(""))).map(|_| 0)
    } else if args.gui {
        ui::launch(&args, &log_path).map(|_| 0)
    } else {
        cli::run(&args, &cancel)
    };
    match result {
        Ok(0) => {
            info!("Finished");
            ExitCode::SUCCESS
        }
        Ok(failed) => {
            error!("Finished with {failed} file(s) not converted");
            eprintln!("{failed} file(s) could not be converted (details in {})", log_path.display());
            ExitCode::from(1)
        }
        Err(e) if e.is_cancel() => {
            error!("Interrupted by the user");
            eprintln!("Interrupted.");
            ExitCode::from(130)
        }
        Err(e) => {
            error!("Stopped: {e}");
            eprintln!("error: {e} (details in {})", log_path.display());
            ExitCode::from(1)
        }
    }
}

/// Call `handler` on Ctrl+C (Windows console control handler).
#[cfg(windows)]
fn ctrlc_handler(handler: impl Fn() + Send + Sync + 'static) -> std::io::Result<()> {
    use std::sync::OnceLock;
    static HANDLER: OnceLock<Box<dyn Fn() + Send + Sync>> = OnceLock::new();
    unsafe extern "system" fn on_ctrl(kind: u32) -> i32 {
        // CTRL_C_EVENT is 0, CTRL_BREAK_EVENT 1.
        if kind <= 1
            && let Some(h) = HANDLER.get()
        {
            h();
            return 1;
        }
        0
    }
    unsafe extern "system" {
        fn SetConsoleCtrlHandler(handler: Option<unsafe extern "system" fn(u32) -> i32>, add: i32) -> i32;
    }
    let _ = HANDLER.set(Box::new(handler));
    // SAFETY: registers a handler with the documented signature; it only reads a OnceLock.
    if unsafe { SetConsoleCtrlHandler(Some(on_ctrl), 1) } == 0 { Err(std::io::Error::last_os_error()) } else { Ok(()) }
}

/// No Ctrl+C handling off Windows; the default handler ends the program.
#[cfg(not(windows))]
fn ctrlc_handler(_handler: impl Fn() + Send + Sync + 'static) -> std::io::Result<()> {
    Ok(())
}
