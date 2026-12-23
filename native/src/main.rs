//! Claude Setup, native window. A thin client: all sync logic stays in
//! `claude-setup-sync`; this app starts its local API (or reuses a running
//! one), reads the per-launch token from gui.json and draws the data.
use serde_json::{json, Value};
use slint::{ComponentHandle, ModelRc, SharedString, VecModel, Weak};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Mutex};
use std::time::Duration;

slint::include_modules!();

#[derive(Clone)]
struct Backend {
    port: u64,
    token: String,
}

impl Backend {
    fn url(&self, path: &str) -> String {
        format!("http://127.0.0.1:{}{}", self.port, path)
    }
    fn get(&self, path: &str) -> Result<Value, String> {
        let mut r = ureq::get(&self.url(path))
            .header("X-Token", &self.token)
            .call()
            .map_err(|e| e.to_string())?;
        let v: Value = r.body_mut().read_json().map_err(|e| e.to_string())?;
        check(v)
    }
    fn post(&self, path: &str, body: Value) -> Result<Value, String> {
        let mut r = ureq::post(&self.url(path))
            .header("X-Token", &self.token)
            .config()
            .http_status_as_error(false)
            .build()
            .send_json(body)
            .map_err(|e| e.to_string())?;
        let v: Value = r.body_mut().read_json().map_err(|e| e.to_string())?;
        check(v)
    }
}

fn check(v: Value) -> Result<Value, String> {
    match v.get("error").and_then(Value::as_str) {
        Some(e) => Err(e.to_string()),
        None => Ok(v),
    }
}

fn state_dir() -> PathBuf {
    std::env::var_os("XDG_STATE_HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(std::env::var("HOME").unwrap_or_default()).join(".local/state"))
        .join("claude-setup-sync")
}

fn read_gui_file() -> Option<Backend> {
    let t = std::fs::read_to_string(state_dir().join("gui.json")).ok()?;
    let v: Value = serde_json::from_str(&t).ok()?;
    let b = Backend { port: v["port"].as_u64()?, token: v["token"].as_str()?.to_string() };
    b.post("/api/ping", json!({})).ok()?;
    Some(b)
}

fn script() -> PathBuf {
    if let Some(p) = std::env::var_os("CLAUDE_SETUP_SYNC") {
        return PathBuf::from(p);
    }
    PathBuf::from(std::env::var("HOME").unwrap_or_default()).join(".local/bin/claude-setup-sync")
}

/// Reuse a running local API, or start one (and remember the child to stop it at exit).
fn ensure_backend() -> Result<(Backend, Option<Child>), String> {
    if let Some(b) = read_gui_file() {
        return Ok((b, None));
    }
    let child = Command::new(script())
        .args(["gui", "--no-browser"])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| format!("cannot start {}: {e}", script().display()))?;
    for _ in 0..50 {
        std::thread::sleep(Duration::from_millis(200));
        if let Some(b) = read_gui_file() {
            return Ok((b, Some(child)));
        }
    }
    Err("the claude-setup-sync backend did not start".into())
}

fn s(v: &Value, k: &str) -> SharedString {
    v[k].as_str().unwrap_or("").into()
}

fn strs(v: &Value) -> Vec<String> {
    v.as_array().map(|a| a.iter().filter_map(|x| x.as_str().map(String::from)).collect()).unwrap_or_default()
}

struct Data {
    rules: Vec<Rule>,
    rules_info: String,
    skills: Vec<Row>,
    plugins: Vec<Row>,
    mcp: Vec<Row>,
    mcp_note: String,
    mem_projects: Vec<Row>,
    mem_info: String,
    mem_enabled: bool,
    mem_log: String,
    log: String,
    sync_info: String,
}

fn load(b: &Backend) -> Result<Data, String> {
    let skills = b.get("/api/skills")?;
    let plugins = b.get("/api/plugins")?;
    let mcp = b.get("/api/mcp")?;
    let mem = b.get("/api/memory")?;
    let sync = b.get("/api/sync")?;
    let rl = b.get("/api/rules")?;

    let rows = |list: &Value, f: &dyn Fn(&Value) -> Row| -> Vec<Row> {
        list.as_array().map(|a| a.iter().map(f).collect()).unwrap_or_default()
    };
    let skills_rows = rows(&skills["skills"], &|x| Row {
        id: s(x, "name"),
        title: s(x, "title"),
        sub: s(x, "description"),
        badge: "".into(),
        on: x["enabled"].as_bool().unwrap_or(true),
        toggleable: true,
    });
    let plugin_rows = rows(&plugins["plugins"], &|x| Row {
        id: s(x, "id"),
        title: s(x, "name"),
        sub: format!("{} · {}", x["marketplace"].as_str().unwrap_or(""), x["description"].as_str().unwrap_or("")).into(),
        badge: x["version"].as_str().unwrap_or("").chars().take(12).collect::<String>().into(),
        on: x["enabled"].as_bool().unwrap_or(false),
        toggleable: true,
    });
    let labels: std::collections::HashMap<String, String> = mcp["apps"]
        .as_array()
        .map(|a| a.iter().map(|x| (x["id"].as_str().unwrap_or("").to_string(), x["label"].as_str().unwrap_or("").to_string())).collect())
        .unwrap_or_default();
    let mcp_rows = rows(&mcp["servers"], &|x| {
        let apps: Vec<String> = strs(&x["clients"]).iter().map(|c| labels.get(c).cloned().unwrap_or(c.clone())).collect();
        let kind = x["type"].as_str().unwrap_or("");
        let mut sub = format!("{kind} · {}", if apps.is_empty() { "no app".to_string() } else { apps.join(", ") });
        if x["installed"].as_bool() == Some(false) {
            sub.push_str(" · not installed here");
        }
        Row {
            id: s(x, "name"),
            title: s(x, "name"),
            sub: sub.into(),
            badge: if x["shared"].as_bool() == Some(true) { "shared".into() } else { "this computer".into() },
            on: true,
            toggleable: false,
        }
    });
    let mem_enabled = mem["enabled"].as_bool().unwrap_or(false);
    let last = mem["last_sync"].as_f64().map(fmt_time).unwrap_or_else(|| "never".into());
    let mem_info = if mem_enabled {
        format!(
            "Store: {}\nFiles here: {} in {} projects{}\nLast sync: {}\nBackups: {} in {}",
            strs(&mem["remotes"]).join("\n            "),
            mem["file_count"],
            mem["projects"].as_array().map(|a| a.len()).unwrap_or(0),
            if mem["global"].as_array().map(|a| !a.is_empty()).unwrap_or(false) { " + CLAUDE.md" } else { "" },
            last,
            mem["backups"],
            mem["backup_dir"].as_str().unwrap_or("")
        )
    } else {
        "Memory sync is off. Set memory_remotes in ~/.config/claude-setup-sync/config.json to turn it on.".into()
    };
    let mem_projects = rows(&mem["projects"], &|x| {
        let files = strs(&x["files"]);
        Row {
            id: s(x, "slug"),
            title: s(x, "slug"),
            sub: format!("{} file{}: {}", files.len(), if files.len() == 1 { "" } else { "s" }, files.join(", ")).into(),
            badge: "".into(),
            on: true,
            toggleable: false,
        }
    });
    let log_lines = |v: &Value| -> String { strs(v).into_iter().rev().collect::<Vec<_>>().join("\n") };
    let sync_info = format!(
        "Branch: {}\nRemotes:\n  {}\nRuns: at login, about 10 s after a change, and every 15 min",
        sync["branch"].as_str().unwrap_or(""),
        strs(&sync["remotes"]).join("\n  ")
    );
    let mut rules: Vec<Rule> = Vec::new();
    for key in ["global", "projects", "files"] {
        for x in rl[key].as_array().into_iter().flatten() {
            let text = x["text"].as_str().unwrap_or("");
            let preview: String = if text.chars().count() > 260 { text.chars().take(260).collect::<String>() + "…" } else { text.to_string() };
            rules.push(Rule {
                id: s(x, "id"),
                label: s(x, "label"),
                title: if key == "global" { "".into() } else { s(x, "title") },
                text: text.into(),
                preview: preview.into(),
                on: x["enabled"].as_bool().unwrap_or(true),
                editable: x["editable"].as_bool().unwrap_or(false),
            });
        }
    }
    let rules_info = format!(
        "Always-on: about {} tokens in CLAUDE.md, of which the active global rules are about {}. Switched-off rules stay in the file but are ignored.",
        rl["always_on_tokens"], rl["rules_tokens"]
    );
    Ok(Data {
        rules,
        rules_info,
        skills: skills_rows,
        plugins: plugin_rows,
        mcp: mcp_rows,
        mcp_note: format!("Servers shared between the Claude apps on {}. Add, edit or remove them in the web UI (`claude-setup-sync gui`) for now.", mcp["host"].as_str().unwrap_or("this computer")),
        mem_projects,
        mem_info,
        mem_enabled,
        mem_log: { let l = log_lines(&mem["log"]); if l.is_empty() { "No memory changes logged yet. Entries appear when files are sent or received.".into() } else { l } },
        log: log_lines(&sync["log"]),
        sync_info,
    })
}

fn fmt_time(ts: f64) -> String {
    let out = Command::new("date").args(["-d", &format!("@{}", ts as i64), "+%Y-%m-%d %H:%M"]).output();
    out.ok().and_then(|o| String::from_utf8(o.stdout).ok()).map(|t| t.trim().to_string()).unwrap_or_default()
}

fn apply(ui: &MainWindow, d: Data) {
    ui.set_rules(ModelRc::new(VecModel::from(d.rules)));
    ui.set_rules_info(d.rules_info.into());
    ui.set_skills(ModelRc::new(VecModel::from(d.skills)));
    ui.set_plugins(ModelRc::new(VecModel::from(d.plugins)));
    ui.set_mcp(ModelRc::new(VecModel::from(d.mcp)));
    ui.set_mcp_note(d.mcp_note.into());
    ui.set_memory_projects(ModelRc::new(VecModel::from(d.mem_projects)));
    ui.set_memory_info(d.mem_info.into());
    ui.set_memory_enabled(d.mem_enabled);
    ui.set_memory_log(d.mem_log.into());
    ui.set_log_text(d.log.into());
    ui.set_sync_info(d.sync_info.into());
}

fn on_ui(w: &Weak<MainWindow>, f: impl FnOnce(&MainWindow) + Send + 'static) {
    let w = w.clone();
    let _ = slint::invoke_from_event_loop(move || {
        if let Some(ui) = w.upgrade() {
            f(&ui);
        }
    });
}

fn toast(w: &Weak<MainWindow>, msg: String, secs: u64) {
    let msg2 = msg.clone();
    on_ui(w, move |ui| ui.set_toast(msg2.into()));
    std::thread::spawn({
        let w = w.clone();
        move || {
            std::thread::sleep(Duration::from_secs(secs));
            on_ui(&w, move |ui| {
                if ui.get_toast() == msg {
                    ui.set_toast("".into());
                }
            });
        }
    });
}

fn refresh(b: &Backend, w: &Weak<MainWindow>) {
    let (b, w) = (b.clone(), w.clone());
    std::thread::spawn(move || match load(&b) {
        Ok(d) => on_ui(&w, move |ui| apply(ui, d)),
        Err(e) => toast(&w, format!("Could not load: {e}"), 8),
    });
}

/// Run a backend call off the UI thread, show the result, then reload.
fn action(b: &Backend, w: &Weak<MainWindow>, f: impl FnOnce(&Backend) -> Result<Value, String> + Send + 'static) {
    let (b, w) = (b.clone(), w.clone());
    on_ui(&w, |ui| ui.set_busy(true));
    std::thread::spawn(move || {
        match f(&b) {
            Ok(v) => {
                if let Some(m) = v["message"].as_str().filter(|m| !m.is_empty()) {
                    toast(&w, m.to_string(), 4);
                }
            }
            Err(e) => toast(&w, e, 8),
        }
        on_ui(&w, |ui| ui.set_busy(false));
        match load(&b) {
            Ok(d) => on_ui(&w, move |ui| apply(ui, d)),
            Err(e) => toast(&w, format!("Could not load: {e}"), 8),
        }
    });
}

fn main() -> Result<(), slint::PlatformError> {
    let ui = MainWindow::new()?;
    // Wayland takes the icon from the desktop entry that matches this app id;
    // it must be set after the first window exists and before it is shown.
    if let Err(e) = slint::set_xdg_app_id("claude-setup-ui") {
        eprintln!("app id not set: {e}");
    }
    let (backend, child) = match ensure_backend() {
        Ok(x) => x,
        Err(e) => {
            ui.set_status_text(e.into());
            ui.set_status_kind(2);
            return ui.run();
        }
    };
    let child = Arc::new(Mutex::new(child));
    let w = ui.as_weak();
    // For testing: CLAUDE_SETUP_TAB=3 opens the fourth tab.
    if let Some(n) = std::env::var("CLAUDE_SETUP_TAB").ok().and_then(|v| v.parse().ok()) {
        ui.set_tab(n);
    }

    if std::env::var("CLAUDE_SETUP_EDIT").is_ok() {
        ui.set_editing_id("new".into());
    }

    ui.on_reload({ let (b, w) = (backend.clone(), w.clone()); move || refresh(&b, &w) });
    ui.on_sync_now({ let (b, w) = (backend.clone(), w.clone()); move || action(&b, &w, |b| b.post("/api/sync", json!({}))) });
    ui.on_toggle_skill({
        let (b, w) = (backend.clone(), w.clone());
        move |name, on| {
            let name = name.to_string();
            action(&b, &w, move |b| b.post("/api/skill/toggle", json!({"name": name, "enabled": on})))
        }
    });
    ui.on_toggle_plugin({
        let (b, w) = (backend.clone(), w.clone());
        move |id, on| {
            let id = id.to_string();
            action(&b, &w, move |b| b.post("/api/plugin", json!({"action": if on {"enable"} else {"disable"}, "id": id})))
        }
    });
    ui.on_toggle_rule({
        let (b, w) = (backend.clone(), w.clone());
        move |id, on| {
            let id = id.to_string();
            action(&b, &w, move |b| b.post("/api/rules", json!({"action": if on {"enable"} else {"disable"}, "id": id})))
        }
    });
    ui.on_save_rule({
        let (b, w) = (backend.clone(), w.clone());
        move |id, text| {
            let (id, text) = (id.to_string(), text.to_string());
            action(&b, &w, move |b| {
                if id == "new" { b.post("/api/rules", json!({"action": "add", "text": text})) }
                else { b.post("/api/rules", json!({"action": "edit", "id": id, "text": text})) }
            })
        }
    });
    ui.on_delete_rule({
        let (b, w) = (backend.clone(), w.clone());
        move |id| { let id = id.to_string(); action(&b, &w, move |b| b.post("/api/rules", json!({"action": "delete", "id": id}))) }
    });
    ui.on_open_rule({
        let (b, w) = (backend.clone(), w.clone());
        move |id| { let id = id.to_string(); action(&b, &w, move |b| b.post("/api/rules", json!({"action": "open", "id": id}))) }
    });
    ui.on_memory_sync({ let (b, w) = (backend.clone(), w.clone()); move || action(&b, &w, |b| b.post("/api/memory", json!({"action": "sync"}))) });
    ui.on_memory_backups({ let (b, w) = (backend.clone(), w.clone()); move || action(&b, &w, |b| b.post("/api/memory", json!({"action": "open-backups"}))) });
    ui.on_memory_preview_clicked({
        let (b, w) = (backend.clone(), w.clone());
        move || {
            let (b, w) = (b.clone(), w.clone());
            on_ui(&w, |ui| ui.set_busy(true));
            std::thread::spawn(move || {
                let text = match b.post("/api/memory", json!({"action": "preview"})) {
                    Ok(v) => {
                        let c = strs(&v["changes"]);
                        if c.is_empty() { "Nothing to do: this computer and the store are in step.".to_string() }
                        else { format!("A sync now would:\n{}", c.join("\n")) }
                    }
                    Err(e) => e,
                };
                on_ui(&w, move |ui| { ui.set_memory_preview(text.into()); ui.set_busy(false); });
            });
        }
    });

    // Status pill: poll the backend every 3 s; reload when a sync finishes.
    {
        let (b, w) = (backend.clone(), w.clone());
        std::thread::spawn(move || {
            let mut was_running = false;
            loop {
                match b.post("/api/ping", json!({})) {
                    Ok(v) => {
                        let st = &v["sync"];
                        let running = st["running"].as_bool().unwrap_or(false);
                        let line = st["last_line"].as_str().unwrap_or("");
                        let failed = st["failed"].as_array().map_or(0, |a| a.len());
                        let (text, kind) = if running { ("Syncing…".to_string(), 1) }
                            else if failed > 0 && st["sync_error"].is_null() && !line.contains("ERROR") { (format!("{failed} failed, see Sync tab"), 2) }
                            else if st["error"].as_str().is_some() || line.contains("ERROR") { ("Sync error, see Sync tab".to_string(), 2) }
                            else if line.contains("not reachable") { ("Library offline".to_string(), 2) }
                            else if line.is_empty() { ("Not synced yet".to_string(), 0) }
                            else { (format!("In sync · {}", line.get(11..16).unwrap_or("")), 0) };
                        on_ui(&w, move |ui| { ui.set_status_text(text.into()); ui.set_status_kind(kind); });
                        if was_running && !running {
                            if let Ok(d) = load(&b) { on_ui(&w, move |ui| apply(ui, d)); }
                        }
                        was_running = running;
                    }
                    Err(_) => on_ui(&w, |ui| { ui.set_status_text("Backend stopped".into()); ui.set_status_kind(2); }),
                }
                std::thread::sleep(Duration::from_secs(3));
            }
        });
    }

    refresh(&backend, &w);
    let r = ui.run();
    if let Some(mut c) = child.lock().unwrap().take() {
        // SIGINT lets the Python server remove gui.json and exit cleanly.
        let _ = Command::new("kill").args(["-INT", &c.id().to_string()]).status();
        let _ = c.wait();
    }
    r
}
