//! Tier 2: semantic UI over AT-SPI2 (the accessibility bus).
//!
//! Wire shapes verified live against GNOME 50 (examples/a11y_probe.rs):
//!   Accessible.GetChildren() -> a(so)   pairs of (bus_name, object_path)
//!   Accessible.GetChildAtIndex(i) -> (so)
//!   Accessible.Name / ChildCount      -> properties
//!   Accessible.GetRoleName() -> s, GetInterfaces() -> as, GetState() -> au
//!   Component.GetExtents(u) -> (iiii)   window-relative on Wayland
//!   Action.DoAction(i) -> b, Action.GetActions() -> a(sss)
//!   EditableText.SetTextContents(s) -> b

use std::collections::VecDeque;
use std::path::PathBuf;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value as Json};
use zbus::blocking::connection::Builder as ConnBuilder;
use zbus::blocking::{Connection, Proxy};
use zbus::zvariant::OwnedObjectPath;

use crate::ToolError;
use crate::wm::{self, WinInfo};

/// Hard caps: token budget and walk time.
const MAX_EXAMINED: usize = 500;
const MAX_NODES: usize = 150;
const MAX_DEPTH: usize = 30;

const REGISTRY: &str = "org.a11y.atspi.Registry";
const DESKTOP_PATH: &str = "/org/a11y/atspi/accessible/root";
const ACC: &str = "org.a11y.atspi.Accessible";

fn a11y_err(e: impl std::fmt::Display) -> ToolError {
    ToolError::new("ui_unavailable", e.to_string())
        .with_hint("at-spi2 must be running; it is standard on Ubuntu GNOME")
}

fn connect() -> Result<Connection, ToolError> {
    let session = Connection::session().map_err(|e| ToolError::new("session_bus_unavailable", e.to_string()))?;
    let bus = Proxy::new(&session, "org.a11y.Bus", "/org/a11y/bus", "org.a11y.Bus")
        .map_err(a11y_err)?;
    let addr: String = bus.call("GetAddress", &()).map_err(a11y_err)?;
    ConnBuilder::address(addr.as_str())
        .map_err(a11y_err)?
        .build()
        .map_err(a11y_err)
}

/// (bus_name, path) of an accessible object.
type Obj = (String, String);

fn children(conn: &Connection, bus: &str, path: &str) -> Result<Vec<Obj>, ToolError> {
    let p = Proxy::new(conn, bus, path, ACC).map_err(a11y_err)?;
    let kids: Vec<(String, OwnedObjectPath)> = p.call("GetChildren", &()).map_err(a11y_err)?;
    Ok(kids
        .into_iter()
        .map(|(b, p)| (b, p.as_str().to_string()))
        .collect())
}

fn name_of(conn: &Connection, bus: &str, path: &str) -> String {
    let p = match Proxy::new(conn, bus, path, "org.freedesktop.DBus.Properties") {
        Ok(p) => p,
        Err(_) => return String::new(),
    };
    let v: zbus::zvariant::OwnedValue = match p.call("Get", &(ACC, "Name")) {
        Ok(v) => v,
        Err(_) => return String::new(),
    };
    String::try_from(v).unwrap_or_default()
}

fn role_of(conn: &Connection, bus: &str, path: &str) -> String {
    let p = match Proxy::new(conn, bus, path, ACC) {
        Ok(p) => p,
        Err(_) => return String::new(),
    };
    p.call::<_, _, String>("GetRoleName", &()).unwrap_or_default()
}

fn interfaces_of(conn: &Connection, bus: &str, path: &str) -> Vec<String> {
    let p = match Proxy::new(conn, bus, path, ACC) {
        Ok(p) => p,
        Err(_) => return Vec::new(),
    };
    p.call::<_, _, Vec<String>>("GetInterfaces", &()).unwrap_or_default()
}

fn extents_of(conn: &Connection, bus: &str, path: &str) -> (i32, i32, i32, i32) {
    let p = match Proxy::new(conn, bus, path, "org.a11y.atspi.Component") {
        Ok(p) => p,
        Err(_) => return (0, 0, 0, 0),
    };
    p.call::<_, _, (i32, i32, i32, i32)>("GetExtents", &(0_u32)).unwrap_or((0, 0, 0, 0))
}

fn do_action(conn: &Connection, bus: &str, path: &str) -> bool {
    let p = match Proxy::new(conn, bus, path, "org.a11y.atspi.Action") {
        Ok(p) => p,
        Err(_) => return false,
    };
    p.call::<_, _, bool>("DoAction", &(0_i32)).unwrap_or(false)
}

fn set_text(conn: &Connection, bus: &str, path: &str, text: &str) -> bool {
    let p = match Proxy::new(conn, bus, path, "org.a11y.atspi.EditableText") {
        Ok(p) => p,
        Err(_) => return false,
    };
    p.call::<_, _, bool>("SetTextContents", &(text,)).unwrap_or(false)
}

fn grab_focus(conn: &Connection, bus: &str, path: &str) -> bool {
    let p = match Proxy::new(conn, bus, path, "org.a11y.atspi.Component") {
        Ok(p) => p,
        Err(_) => return false,
    };
    p.call::<_, _, bool>("GrabFocus", &()).unwrap_or(false)
}

/// Layout noise: GTK4 tags many containers with an Action interface, so
/// container roles are never treated as interactive regardless of ifaces.
fn is_container_role(role: &str) -> bool {
    matches!(
        role,
        "generic" | "group" | "window" | "panel" | "frame" | "filler" | "page"
            | "section" | "list" | "table" | "tree" | "scroll pane" | "box"
            | "layered pane" | "split pane" | "root pane" | "application"
            | "document frame" | "web area" | "page tab list" | "toolbar" | "menu bar"
    )
}

fn is_interactive(role: &str, ifaces: &[String]) -> bool {
    if is_container_role(role) {
        return false;
    }
    if ifaces.iter().any(|i| i.ends_with("Action") || i.ends_with("EditableText")) {
        return true;
    }
    matches!(
        role,
        "push button" | "toggle button" | "link" | "check box" | "radio button"
            | "menu item" | "check menu item" | "radio menu item" | "combo box"
            | "spin button" | "slider" | "tab" | "page tab" | "text"
            | "entry" | "list item" | "tree item"
    )
}

// ---- refs store ----

#[derive(Serialize, Deserialize, Clone)]
struct RefEntry {
    bus: String,
    path: String,
    role: String,
    name: String,
}

#[derive(Serialize, Deserialize)]
struct RefStore {
    win_id: u32,
    title: String,
    refs: std::collections::BTreeMap<String, RefEntry>,
}

fn refs_dir() -> Result<PathBuf, ToolError> {
    let base = std::env::var("XDG_RUNTIME_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|_| std::env::temp_dir());
    let dir = base.join("tsuro").join("refs");
    std::fs::create_dir_all(&dir)
        .map_err(|e| ToolError::new("io_error", format!("cannot create {}: {e}", dir.display())))?;
    Ok(dir)
}

fn save_refs(store: &RefStore) -> Result<(), ToolError> {
    let path = refs_dir()?.join(format!("{}.json", store.win_id));
    std::fs::write(&path, serde_json::to_string(store).unwrap_or_default())
        .map_err(|e| ToolError::new("io_error", e.to_string()))?;
    Ok(())
}

fn load_refs(win_id: u32) -> Result<RefStore, ToolError> {
    let path = refs_dir()?.join(format!("{win_id}.json"));
    let txt = std::fs::read_to_string(&path).map_err(|_| {
        ToolError::new("stale_ref", "no ui tree for this window yet")
            .with_hint("run ui tree first, then act on the returned @eN refs")
    })?;
    serde_json::from_str(&txt).map_err(|e| ToolError::new("bad_ref_store", e.to_string()))
}

// ---- app / frame matching ----

fn desktop_apps(conn: &Connection) -> Result<Vec<(Obj, String)>, ToolError> {
    let desktop = Proxy::new(conn, REGISTRY, DESKTOP_PATH, ACC).map_err(a11y_err)?;
    let kids: Vec<(String, OwnedObjectPath)> = desktop.call("GetChildren", &()).map_err(a11y_err)?;
    Ok(kids
        .into_iter()
        .map(|(b, p)| {
            let path = p.as_str().to_string();
            let name = name_of(conn, &b, &path);
            ((b, path), name)
        })
        .collect())
}

fn match_app<'a>(apps: &'a [(Obj, String)], win: &WinInfo) -> Option<&'a (Obj, String)> {
    let wm = win.wm_class.to_lowercase();
    let wm_tail = wm.rsplit('.').next().unwrap_or(&wm).to_string();
    apps.iter()
        .find(|(_, name)| name.to_lowercase() == wm)
        .or_else(|| {
            apps.iter().find(|(_, name)| {
                let n = name.to_lowercase();
                n.contains(&wm_tail) || wm_tail.contains(&n) || n.replace(['-', '_'], "").contains(&wm_tail)
            })
        })
}

fn find_frame(conn: &Connection, app: &Obj, win: &WinInfo) -> Result<Obj, ToolError> {
    let frames = children(conn, &app.0, &app.1)?;
    // prefer a frame whose accessible name matches the window title
    for f in &frames {
        if !win.title.is_empty() && name_of(conn, &f.0, &f.1).eq_ignore_ascii_case(&win.title) {
            return Ok(f.clone());
        }
    }
    frames
        .first()
        .cloned()
        .ok_or_else(|| ToolError::new("ui_unavailable", "application exposes no frames"))
}

// ---- public API ----

/// Cheap capability probe for tool registration.
pub fn check() -> Result<Json, ToolError> {
    let conn = connect()?;
    let apps = desktop_apps(&conn)?;
    Ok(json!({ "ok": true, "apps": apps.len() }))
}

pub fn tree(win: Option<u32>) -> Result<Json, ToolError> {
    let w = wm::find_window(win)?;
    let conn = connect()?;
    let apps = desktop_apps(&conn)?;
    let app = match_app(&apps, &w).ok_or_else(|| {
        ToolError::new(
            "ui_unavailable",
            format!("no a11y application matching wm_class '{}' (title '{}')", w.wm_class, w.title),
        )
        .with_hint("browsers need --force-renderer-accessibility; canvas apps may have no tree")
    })?;
    let frame = find_frame(&conn, &app.0, &w)?;

    let mut nodes: Vec<Json> = Vec::new();
    let mut store = RefStore {
        win_id: w.id,
        title: w.title.clone(),
        refs: Default::default(),
    };
    let mut examined = 0usize;
    let mut truncated = false;
    let mut queue: VecDeque<(Obj, usize)> = VecDeque::new();
    queue.push_back((frame.clone(), 0));

    while let Some(((bus, path), depth)) = queue.pop_front() {
        if examined >= MAX_EXAMINED {
            truncated = true;
            break;
        }
        examined += 1;
        let role = role_of(&conn, &bus, &path);
        let ifaces = interfaces_of(&conn, &bus, &path);
        if is_interactive(&role, &ifaces) && store.refs.len() < MAX_NODES {
            let name = name_of(&conn, &bus, &path);
            let (x, y, ww, hh) = extents_of(&conn, &bus, &path);
            let reference = format!("@e{}", store.refs.len() + 1);
            store.refs.insert(
                reference.clone(),
                RefEntry {
                    bus: bus.clone(),
                    path: path.clone(),
                    role: role.clone(),
                    name: name.clone(),
                },
            );
            nodes.push(json!({
                "ref": reference,
                "role": role,
                "name": if name.len() > 80 { format!("{}…", &name[..80]) } else { name },
                "x": x, "y": y, "w": ww, "h": hh,
            }));
        }
        if depth < MAX_DEPTH {
            for child in children(&conn, &bus, &path).unwrap_or_default() {
                queue.push_back((child, depth + 1));
            }
        }
    }
    truncated = truncated || store.refs.len() >= MAX_NODES || examined >= MAX_EXAMINED;

    save_refs(&store)?;
    let sparse = store.refs.len() < 3;
    Ok(json!({
        "win_id": w.id,
        "title": w.title,
        "wm_class": w.wm_class,
        "sparse": sparse,
        "truncated": truncated,
        "nodes": nodes,
        "coords": "x,y,w,h are window-relative",
        "hint": if sparse {
            json!("few interactive elements exposed; if this is a browser relaunch with --force-renderer-accessibility, else fall back to see")
        } else {
            Json::Null
        },
    }))
}

fn newest_ref_store() -> Result<RefStore, ToolError> {
    let dir = refs_dir()?;
    let mut files: Vec<(std::time::SystemTime, PathBuf)> = std::fs::read_dir(&dir)
        .map_err(|e| ToolError::new("io_error", e.to_string()))?
        .filter_map(|e| e.ok())
        .map(|e| e.path())
        .filter(|p| p.extension().map(|x| x == "json").unwrap_or(false))
        .filter_map(|p| {
            let mtime = std::fs::metadata(&p).and_then(|m| m.modified()).ok()?;
            Some((mtime, p))
        })
        .collect();
    files.sort_by_key(|(t, _)| *t);
    let path = files
        .last()
        .map(|(_, p)| p.clone())
        .ok_or_else(|| {
            ToolError::new("stale_ref", "no ui tree stored yet")
                .with_hint("run ui tree first, then act on the returned @eN refs")
        })?;
    let txt = std::fs::read_to_string(&path)
        .map_err(|e| ToolError::new("io_error", e.to_string()))?;
    serde_json::from_str(&txt).map_err(|e| ToolError::new("bad_ref_store", e.to_string()))
}

fn resolve_ref(reference: &str, win: Option<u32>) -> Result<(WinInfo, RefEntry), ToolError> {
    // explicit window: its tree only. No window given: prefer the focused
    // window's tree, else the most recent one (DoAction is addressed by
    // bus+path, so focus drift between calls is safe).
    let store = match win {
        Some(id) => {
            let w = wm::find_window(Some(id))?;
            load_refs(w.id).map_err(|_| {
                ToolError::new("stale_ref", format!("no ui tree stored for window {id}"))
                    .with_hint("run ui tree for that window first")
            })?
        }
        None => {
            let focused = wm::find_window(None).ok();
            match focused {
                Some(w) if load_refs(w.id).is_ok() => load_refs(w.id)?,
                _ => newest_ref_store()?,
            }
        }
    };
    let w = wm::find_window(Some(store.win_id))?;
    let entry = store.refs.get(reference).cloned().ok_or_else(|| {
        ToolError::new("stale_ref", format!("unknown ref {reference} for this window"))
            .with_hint("re-run ui tree; refs are only valid for the latest tree")
    })?;
    Ok((w, entry))
}

pub fn click(reference: &str, win: Option<u32>) -> Result<Json, ToolError> {
    let (w, entry) = resolve_ref(reference, win)?;
    let conn = connect()?;
    let via_a11y = do_action(&conn, &entry.bus, &entry.path);
    if !via_a11y {
        // fallback: extents are window-relative; add the window origin
        let (x, y, ew, eh) = extents_of(&conn, &entry.bus, &entry.path);
        let cx = w.frame.x + x + ew / 2;
        let cy = w.frame.y + y + eh / 2;
        crate::input::click_abs(cx, cy, None)?;
    }
    Ok(json!({
        "clicked": { "ref": reference, "role": entry.role, "name": entry.name },
        "method": if via_a11y { "a11y-action" } else { "pointer-fallback" },
        "active_window": crate::vision::active_window_note(),
    }))
}

pub fn type_text(reference: &str, text: &str, win: Option<u32>) -> Result<Json, ToolError> {
    let (w, entry) = resolve_ref(reference, win)?;
    let conn = connect()?;
    // the window must be active for real key events, and the widget focused
    let _ = wm::focus(w.id);
    let _ = grab_focus(&conn, &entry.bus, &entry.path);
    let via_a11y = set_text(&conn, &entry.bus, &entry.path, text);
    if !via_a11y {
        crate::vision::type_text(text)?;
    }
    Ok(json!({
        "typed": text,
        "target": { "ref": reference, "role": entry.role, "name": entry.name },
        "method": if via_a11y { "a11y-editabletext" } else { "keyboard-fallback" },
        "active_window": crate::vision::active_window_note(),
    }))
}
