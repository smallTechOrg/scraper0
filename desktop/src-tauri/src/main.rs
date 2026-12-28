// The desktop app around the local runner: an icon by the clock (or in the Mac menu bar), a small window, start at
// login and updates. It does no work itself: it starts the packaged runner (`scraper0-engine app`, see
// src/scraper0/agent/app.py), passes the window's commands to it and shows the state it sends back.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::fs::{self, File, OpenOptions};
use std::io::{BufRead, BufReader, Write};
use std::path::PathBuf;
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::thread;
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tauri::image::Image;
use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Emitter, Manager, RunEvent, WindowEvent};
use tauri_plugin_autostart::ManagerExt;
use tauri_plugin_notification::NotificationExt;
use tauri_plugin_opener::OpenerExt;
use tauri_plugin_updater::{Update, UpdaterExt};

const HIDDEN: &str = "--hidden"; // started at login: no window
const QUIT_WAIT: Duration = Duration::from_secs(35); // longer than the runner takes to stop a job and close Chrome
const UPDATE_EVERY: Duration = Duration::from_secs(6 * 60 * 60);
const UPDATE_RETRY: Duration = Duration::from_secs(10 * 60); // after a failed look or download, then twice as long each time
const CONNECT_WAIT: Duration = Duration::from_secs(40); // shared by a server's addresses: GitHub's downloads have four
const STALL_WAIT: Duration = Duration::from_secs(60); // a download that brings nothing for this long has failed

struct Shared {
    stdin: Mutex<Option<ChildStdin>>,
    child: Mutex<Option<Child>>,
    state: Mutex<Value>,
    menu: Mutex<Option<TrayMenu>>,
    update: Mutex<Option<String>>, // the version being installed, for the window
    stopping: AtomicBool,          // the app is quitting or updating: the runner is not started again
    notified: AtomicBool,          // the sign-in notification was shown for this sign-out
}

struct TrayMenu {
    status: MenuItem<tauri::Wry>,
    pause: MenuItem<tauri::Wry>,
    sign_in: MenuItem<tauri::Wry>,
    watch: MenuItem<tauri::Wry>,
}

fn home(app: &AppHandle) -> PathBuf {
    let base = app.path().home_dir().unwrap_or_else(|_| PathBuf::from("."));
    base.join(".scraper0").join("app")
}

fn marker(app: &AppHandle, name: &str) -> PathBuf {
    app.path().app_data_dir().unwrap_or_else(|_| home(app)).join(name)
}

fn touch(path: &PathBuf) {
    if let Some(dir) = path.parent() {
        let _ = fs::create_dir_all(dir);
    }
    let _ = File::create(path);
}

// ------------------------------------------------------------------ the runner process

fn engine_path(app: &AppHandle) -> Option<PathBuf> {
    let name = if cfg!(windows) { "scraper0-engine.exe" } else { "scraper0-engine" };
    app.path().resource_dir().ok().map(|d| d.join("engine").join(name))
}

fn log_path(app: &AppHandle) -> Option<PathBuf> {
    app.path().app_log_dir().ok().map(|d| d.join("runner.log"))
}

fn log_file(app: &AppHandle) -> Option<File> {
    let path = log_path(app)?;
    fs::create_dir_all(path.parent()?).ok()?;
    if fs::metadata(&path).map(|m| m.len() > 5_000_000).unwrap_or(false) {
        let _ = fs::rename(&path, path.with_extension("old.log"));
    }
    OpenOptions::new().create(true).append(true).open(path).ok()
}

fn spawn_engine(app: &AppHandle) -> std::io::Result<Child> {
    let path = engine_path(app).ok_or_else(|| std::io::Error::other("no resource folder"))?;
    let mut cmd = Command::new(path);
    cmd.arg("--home").arg(home(app)).arg("app");
    cmd.stdin(Stdio::piped()).stdout(Stdio::piped());
    cmd.stderr(log_file(app).map(Stdio::from).unwrap_or_else(Stdio::null));
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }
    cmd.spawn()
}

/// Keep one runner going until the app stops: read its state lines, and start it again when it ends by itself.
fn run_engine(app: AppHandle) {
    let shared = app.state::<Shared>();
    while !shared.stopping.load(Ordering::SeqCst) {
        match spawn_engine(&app) {
            Ok(mut child) => {
                let stdout = child.stdout.take();
                *shared.stdin.lock().unwrap() = child.stdin.take();
                *shared.child.lock().unwrap() = Some(child);
                if let Some(out) = stdout {
                    for line in BufReader::new(out).lines() {
                        let Ok(line) = line else { break };
                        if let Ok(msg) = serde_json::from_str::<Value>(&line) {
                            on_message(&app, msg);
                        }
                    }
                }
                *shared.stdin.lock().unwrap() = None;
                if let Some(mut child) = shared.child.lock().unwrap().take() {
                    let _ = child.wait();
                }
            }
            Err(e) => on_message(
                &app,
                json!({"type": "state", "phase": "error", "detail": format!("The runner could not start: {e}")}),
            ),
        }
        if !shared.stopping.load(Ordering::SeqCst) {
            thread::sleep(Duration::from_secs(5));
        }
    }
}

fn on_message(app: &AppHandle, msg: Value) {
    let shared = app.state::<Shared>();
    if msg["type"] == "state" {
        *shared.state.lock().unwrap() = msg.clone();
        let handle = app.clone();
        let state = msg.clone();
        let _ = app.run_on_main_thread(move || show_on_tray(&handle, &state));
        if msg["attention"]["kind"] == "sign_in" {
            if !shared.notified.swap(true, Ordering::SeqCst) {
                let _ = app
                    .notification()
                    .builder()
                    .title("LinkedIn needs you to sign in")
                    .body("Open the scraper0 runner by the clock and choose Sign in.")
                    .show();
            }
        } else {
            shared.notified.store(false, Ordering::SeqCst);
        }
    }
    let _ = app.emit("engine", msg);
}

fn send(app: &AppHandle, msg: &Value) -> Result<(), String> {
    let shared = app.state::<Shared>();
    let mut stdin = shared.stdin.lock().unwrap();
    let pipe = stdin.as_mut().ok_or("The runner is starting. Try again in a moment.")?;
    writeln!(pipe, "{msg}").and_then(|_| pipe.flush()).map_err(|e| e.to_string())
}

/// Ask the runner to stop (it ends the running job and closes Chrome), and wait for it.
fn stop_engine(app: &AppHandle) {
    let shared = app.state::<Shared>();
    shared.stopping.store(true, Ordering::SeqCst);
    let _ = send(app, &json!({"cmd": "quit"}));
    let until = Instant::now() + QUIT_WAIT;
    while Instant::now() < until {
        match shared.child.lock().unwrap().as_mut() {
            None => return,
            Some(child) => {
                if !matches!(child.try_wait(), Ok(None)) {
                    return;
                }
            }
        }
        thread::sleep(Duration::from_millis(100));
    }
    if let Some(child) = shared.child.lock().unwrap().as_mut() {
        let _ = child.kill();
    };
}

fn quit(app: &AppHandle) {
    if app.state::<Shared>().stopping.load(Ordering::SeqCst) {
        return; // already on its way out
    }
    if let Some(w) = app.get_webview_window("main") {
        let _ = w.hide();
    }
    let app = app.clone();
    thread::spawn(move || {
        stop_engine(&app);
        app.exit(0);
    });
}

// ------------------------------------------------------------------ the tray icon

fn icon(name: &str) -> Image<'static> {
    let bytes: &'static [u8] = match name {
        "ready" => include_bytes!("../icons/tray-ready.png"),
        "working" => include_bytes!("../icons/tray-working.png"),
        "attention" => include_bytes!("../icons/tray-attention.png"),
        _ => include_bytes!("../icons/tray-off.png"),
    };
    Image::from_bytes(bytes).expect("a packaged icon")
}

/// → (the icon, the line at the top of the menu)
fn summary(state: &Value) -> (&'static str, String) {
    if state["attention"]["kind"] == "sign_in" && state["phase"] != "signing_in" {
        return ("attention", "LinkedIn needs you to sign in".into());
    }
    let (icon, text) = match state["phase"].as_str().unwrap_or("starting") {
        "ready" => ("ready", "Ready"),
        "working" => ("working", state["job"]["title"].as_str().unwrap_or("Working")),
        "paused" => ("off", "Paused"),
        "unpaired" => ("attention", "Not paired yet"),
        "revoked" => ("attention", "Disconnected in scraper0"),
        "chrome_missing" => ("attention", "Google Chrome is not installed"),
        "update_required" => ("attention", "Updating…"),
        "signing_in" => ("working", "Waiting for you to sign in"),
        "offline" => ("off", "No connection to scraper0"),
        "error" => ("attention", "Something went wrong"),
        _ => ("off", "Starting…"),
    };
    (icon, text.chars().take(80).collect())
}

fn show_on_tray(app: &AppHandle, state: &Value) {
    let (name, text) = summary(state);
    if let Some(tray) = app.tray_by_id("main") {
        let _ = tray.set_icon(Some(icon(name)));
        let _ = tray.set_tooltip(Some(format!("scraper0 runner: {text}")));
    }
    if let Some(menu) = app.state::<Shared>().menu.lock().unwrap().as_ref() {
        let paired = !state["runner"].is_null();
        let _ = menu.status.set_text(&text);
        let _ = menu.pause.set_text(if state["paused"] == true { "Resume" } else { "Pause" });
        let _ = menu.pause.set_enabled(paired);
        let _ = menu.sign_in.set_enabled(paired && state["phase"] != "signing_in");
        let _ = menu.watch.set_text(if state["window"] == "shown" { "Hide browser" } else { "Watch live" });
        let _ = menu.watch.set_enabled(state["phase"] == "working" || state["phase"] == "ready");
    }
}

fn show_window(app: &AppHandle) {
    if let Some(w) = app.get_webview_window("main") {
        let _ = w.unminimize();
        let _ = w.show();
        let _ = w.set_focus();
    }
}

fn watch(app: &AppHandle) -> Result<(), String> {
    // Windows lets only the program in use put another one's window in front: hand that right on to Chrome
    #[cfg(windows)]
    unsafe {
        windows_sys::Win32::UI::WindowsAndMessaging::AllowSetForegroundWindow(u32::MAX);
    }
    send(app, &json!({"cmd": "watch"}))
}

fn build_tray(app: &AppHandle) -> tauri::Result<()> {
    let status = MenuItem::with_id(app, "status", "Starting…", false, None::<&str>)?;
    let open = MenuItem::with_id(app, "open", "Open", true, None::<&str>)?;
    let watch_item = MenuItem::with_id(app, "watch", "Watch live", false, None::<&str>)?;
    let pause = MenuItem::with_id(app, "pause", "Pause", false, None::<&str>)?;
    let sign_in = MenuItem::with_id(app, "sign_in", "Sign in to LinkedIn…", false, None::<&str>)?;
    let quit_item = MenuItem::with_id(app, "quit", "Quit", true, None::<&str>)?;
    let line = PredefinedMenuItem::separator(app)?;
    let line2 = PredefinedMenuItem::separator(app)?;
    let menu = Menu::with_items(
        app,
        &[&status, &line, &open, &watch_item, &pause, &sign_in, &line2, &quit_item],
    )?;
    TrayIconBuilder::with_id("main")
        .icon(icon("off"))
        .tooltip("scraper0 runner")
        .menu(&menu)
        .show_menu_on_left_click(cfg!(target_os = "macos"))
        .on_menu_event(|app, event| match event.id().as_ref() {
            "open" => show_window(app),
            "watch" => {
                let shown = app.state::<Shared>().state.lock().unwrap()["window"] == "shown";
                let _ = if shown { send(app, &json!({"cmd": "hide"})) } else { watch(app) };
            }
            "pause" => {
                let paused = app.state::<Shared>().state.lock().unwrap()["paused"] == true;
                let _ = send(app, &json!({"cmd": if paused { "resume" } else { "pause" }}));
            }
            "sign_in" => {
                show_window(app);
                let _ = send(app, &json!({"cmd": "sign_in", "site": "linkedin-com"}));
            }
            "quit" => quit(app),
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click { button: MouseButton::Left, button_state: MouseButtonState::Up, .. } = event {
                if !cfg!(target_os = "macos") {
                    show_window(tray.app_handle());
                }
            }
        })
        .build(app)?;
    *app.state::<Shared>().menu.lock().unwrap() = Some(TrayMenu { status, pause, sign_in, watch: watch_item });
    Ok(())
}

// ------------------------------------------------------------------ updates

fn busy(app: &AppHandle) -> bool {
    let phase = app.state::<Shared>().state.lock().unwrap()["phase"].clone();
    phase == "working" || phase == "signing_in"
}

/// One line in the runner's log (this program has nowhere to print to): what failed and its innermost cause. The outer
/// ones carry the whole download address.
fn log_failure(app: &AppHandle, what: &str, error: &dyn std::error::Error) {
    let mut cause = error;
    while let Some(inner) = cause.source() {
        cause = inner;
    }
    let file = log_path(app).and_then(|p| OpenOptions::new().create(true).append(true).open(p).ok());
    if let Some(mut file) = file {
        let _ = writeln!(file, "{what} error={cause}");
    }
}

/// Look for a new version every few hours, download it, and install it between two jobs. A look or a download that
/// fails (offline, a server that does not answer) is tried again soon. A failed installation is not: it stops the
/// runner each time.
fn keep_updated(app: AppHandle) {
    thread::sleep(Duration::from_secs(20));
    let mut retry = UPDATE_RETRY;
    loop {
        let wait = match tauri::async_runtime::block_on(fetch_update(&app)) {
            Ok(found) => {
                retry = UPDATE_RETRY;
                if let Some((update, bytes)) = found {
                    if let Err(e) = install_update(&app, update, bytes) {
                        log_failure(&app, "app_update_install_failed", &e);
                    }
                }
                UPDATE_EVERY
            }
            Err(e) => {
                let wait = retry;
                retry = (retry * 2).min(UPDATE_EVERY);
                log_failure(&app, &format!("app_update_failed retry_in_s={}", wait.as_secs()), &e);
                wait
            }
        };
        let until = Instant::now() + wait;
        while Instant::now() < until {
            thread::sleep(Duration::from_secs(60));
            if app.state::<Shared>().state.lock().unwrap()["phase"] == "update_required" {
                thread::sleep(Duration::from_secs(240)); // the server refuses this version: look every 5 minutes
                break;
            }
        }
    }
}

/// The new version and its file, if there is one. The file is checked against the public key in tauri.conf.json.
/// Without the two limits, one address that does not answer holds this up for minutes, and a stalled download forever.
async fn fetch_update(app: &AppHandle) -> Result<Option<(Update, Vec<u8>)>, tauri_plugin_updater::Error> {
    let updater = app
        .updater_builder()
        .configure_client(|client| client.connect_timeout(CONNECT_WAIT).read_timeout(STALL_WAIT))
        .build()?;
    let Some(update) = updater.check().await? else { return Ok(None) };
    let bytes = update.download(|_, _| {}, || {}).await?;
    Ok(Some((update, bytes)))
}

fn install_update(app: &AppHandle, update: Update, bytes: Vec<u8>) -> Result<(), tauri_plugin_updater::Error> {
    while busy(app) {
        thread::sleep(Duration::from_secs(2));
    }
    if app.state::<Shared>().stopping.load(Ordering::SeqCst) {
        return Ok(()); // quitting
    }
    *app.state::<Shared>().update.lock().unwrap() = Some(update.version.clone());
    let _ = app.emit("updating", update.version.clone());
    stop_engine(app); // its files are about to be replaced
    touch(&marker(app, "updated")); // the new version starts without opening the window
    match update.install(bytes) {
        Ok(()) => app.restart(), // Windows does not get here: the installer ends this program and starts the new one
        Err(e) => {
            let _ = fs::remove_file(marker(app, "updated"));
            *app.state::<Shared>().update.lock().unwrap() = None;
            app.state::<Shared>().stopping.store(false, Ordering::SeqCst);
            let again = app.clone();
            thread::spawn(move || run_engine(again));
            Err(e)
        }
    }
}

// ------------------------------------------------------------------ what the window can ask for

#[tauri::command]
fn engine(app: AppHandle, msg: Value) -> Result<(), String> {
    match msg["cmd"].as_str() {
        Some("watch") => watch(&app),
        Some("quit") => {
            quit(&app);
            Ok(())
        }
        _ => send(&app, &msg),
    }
}

#[tauri::command]
fn current(app: AppHandle) -> Value {
    let shared = app.state::<Shared>();
    let state = shared.state.lock().unwrap().clone();
    let updating = shared.update.lock().unwrap().clone();
    json!({
        "state": state, "updating": updating, "version": app.package_info().version.to_string(),
        "autostart": app.autolaunch().is_enabled().unwrap_or(false),
    })
}

#[tauri::command]
fn set_autostart(app: AppHandle, on: bool) -> Result<bool, String> {
    let auto = app.autolaunch();
    if on { auto.enable() } else { auto.disable() }.map_err(|e| e.to_string())?;
    Ok(auto.is_enabled().unwrap_or(on))
}

/// Open one of the app's few places in the person's browser. The window cannot open anything else.
#[tauri::command]
fn open_page(app: AppHandle, place: String, id: Option<String>) -> Result<(), String> {
    let server = app.state::<Shared>().state.lock().unwrap()["server_url"]
        .as_str()
        .unwrap_or("https://scraper0.smalltech.in")
        .trim_end_matches('/')
        .to_string();
    let url = match place.as_str() {
        "runners" => format!("{server}/app/runners"),
        "chrome" => "https://www.google.com/chrome/".to_string(),
        "job" => {
            let id = id.unwrap_or_default();
            if id.is_empty() || !id.chars().all(|c| c.is_ascii_alphanumeric() || c == '-') {
                return Err("not a job".into());
            }
            format!("{server}/app/jobs/{id}")
        }
        _ => return Err("unknown page".into()),
    };
    app.opener().open_url(url, None::<&str>).map_err(|e| e.to_string())
}

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _, _| show_window(app)))
        .plugin(tauri_plugin_autostart::init(
            tauri_plugin_autostart::MacosLauncher::LaunchAgent,
            Some(vec![HIDDEN]),
        ))
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_updater::Builder::new().build())
        .manage(Shared {
            stdin: Mutex::new(None),
            child: Mutex::new(None),
            state: Mutex::new(json!({"type": "state", "phase": "starting"})),
            menu: Mutex::new(None),
            update: Mutex::new(None),
            stopping: AtomicBool::new(false),
            notified: AtomicBool::new(false),
        })
        .invoke_handler(tauri::generate_handler![engine, current, set_autostart, open_page])
        .setup(|app| {
            #[cfg(target_os = "macos")]
            app.set_activation_policy(tauri::ActivationPolicy::Accessory); // a menu bar icon, not a Dock one
            let handle = app.handle().clone();
            build_tray(&handle)?;
            let first = marker(&handle, "autostart-set");
            if !first.exists() && !cfg!(debug_assertions) {
                let _ = handle.autolaunch().enable(); // on by default; the window can turn it off
                touch(&first);
            }
            let updated = fs::remove_file(marker(&handle, "updated")).is_ok();
            if !updated && !std::env::args().any(|a| a == HIDDEN) {
                show_window(&handle);
            }
            let runner = handle.clone();
            thread::spawn(move || run_engine(runner));
            thread::spawn(move || keep_updated(handle));
            Ok(())
        })
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                api.prevent_close(); // closing the window leaves the runner working
                let _ = window.hide();
            }
        })
        .build(tauri::generate_context!())
        .expect("the app could not start")
        .run(|app, event| match event {
            // Cmd+Q or the system shutting down: stop the runner first, so Chrome closes properly
            RunEvent::ExitRequested { api, code, .. } => {
                if code.is_none() && !app.state::<Shared>().stopping.load(Ordering::SeqCst) {
                    api.prevent_exit();
                    quit(app);
                }
            }
            #[cfg(target_os = "macos")]
            RunEvent::Reopen { .. } => show_window(app),
            _ => {}
        });
}
