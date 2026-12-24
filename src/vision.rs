//! Tier 3: screenshots via the xdg desktop portal.
//!
//! The portal is the only sanctioned path on GNOME 50 (Shell.Screenshot is
//! AccessDenied — probed). The first capture shows a one-time Allow dialog
//! that GNOME remembers. Synthetic clicking needs uinput (ydotool) and stays
//! an honest error until scripts/setup.sh runs.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use serde_json::{json, Value as Json};
use zbus::blocking::{Connection, Proxy};
use zbus::zvariant::{OwnedValue, Value};

use crate::ToolError;

const PORTAL_DEST: &str = "org.freedesktop.portal.Desktop";
const PORTAL_PATH: &str = "/org/freedesktop/portal/desktop";
const SHOT_IFACE: &str = "org.freedesktop.portal.Screenshot";
const REQ_IFACE: &str = "org.freedesktop.portal.Request";
const DC_DEST: &str = "org.gnome.Mutter.DisplayConfig";
const DC_PATH: &str = "/org/gnome/Mutter/DisplayConfig";
const DC_IFACE: &str = "org.gnome.Mutter.DisplayConfig";
const EXT_DEST: &str = "org.gnome.Shell";
const EXT_PATH: &str = "/org/gnome/Shell/Extensions/Tsuro";
const EXT_IFACE: &str = "org.gnome.Shell.Extensions.Tsuro";

/// Long edge of the image handed to the model (token budget).
const MAX_EDGE_PX: u32 = 1280;
/// The first capture waits on a human clicking Allow — be generous.
const WAIT_TIMEOUT: Duration = Duration::from_secs(30);

fn portal_err(e: impl std::fmt::Display) -> ToolError {
    ToolError::new("portal_unavailable", e.to_string())
        .with_hint("xdg-desktop-portal must be running; it is standard on Ubuntu GNOME")
}

fn shots_dir() -> Result<PathBuf, ToolError> {
    let base = std::env::var("XDG_RUNTIME_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|_| std::env::temp_dir());
    let dir = base.join("tsuro").join("shots");
    std::fs::create_dir_all(&dir)
        .map_err(|e| ToolError::new("io_error", format!("cannot create {}: {e}", dir.display())))?;
    Ok(dir)
}

// org.gnome.Mutter.DisplayConfig.GetCurrentState reply shape — we only read
// the primary logical monitor's scale.
type Mode = (String, i32, i32, f64, f64, Vec<f64>, HashMap<String, OwnedValue>);
type Monitor = ((String, String, String, String), Vec<Mode>, HashMap<String, OwnedValue>);
type LogicalMonitor = (
    i32,
    i32,
    f64,
    u32,
    bool,
    Vec<(String, String, String, String)>,
    HashMap<String, OwnedValue>,
);
type DisplayState = (u32, Vec<Monitor>, Vec<LogicalMonitor>, HashMap<String, OwnedValue>);

/// Logical→physical scale of the primary display (1.0 when undetectable).
fn display_scale(conn: &Connection) -> f64 {
    let read = || -> zbus::Result<f64> {
        let p = Proxy::new(conn, DC_DEST, DC_PATH, DC_IFACE)?;
        let state: DisplayState = p.call("GetCurrentState", &())?;
        let primary = state
            .2
            .iter()
            .find(|m| m.4)
            .or_else(|| state.2.first())
            .ok_or_else(|| zbus::Error::Failure("no logical monitors".into()))?;
        Ok(primary.2)
    };
    read().unwrap_or(1.0)
}

/// Silent path: ask our shell extension to call Shell.Screenshot directly
/// (no flash, no shutter sound). Returns Ok when the PNG has landed on disk.
fn try_extension_shot(conn: &Connection, path: &Path) -> Result<(), ToolError> {
    let p = Proxy::new(conn, EXT_DEST, EXT_PATH, EXT_IFACE)
        .map_err(|e| ToolError::new("extension_unavailable", e.to_string()))?;
    let path_s = path.to_string_lossy().to_string();
    let accepted: bool = p
        .call("Shot", &(path_s.as_str(),))
        .map_err(|e| ToolError::new("extension_unavailable", e.to_string()))?;
    if !accepted {
        return Err(ToolError::new("extension_shot_failed", "extension declined the shot"));
    }
    let deadline = Instant::now() + Duration::from_secs(4);
    while Instant::now() < deadline {
        if path.exists() {
            return Ok(());
        }
        thread::sleep(Duration::from_millis(25));
    }
    Err(ToolError::new("extension_shot_timeout", "silent screenshot did not appear"))
}

/// Fallback path: xdg desktop portal (needs the PermissionStore grant; GNOME
/// plays the shutter sound and flash on this one).
fn portal_shot(conn: &Connection, dir: &Path) -> Result<PathBuf, ToolError> {
    let portal = Proxy::new(conn, PORTAL_DEST, PORTAL_PATH, SHOT_IFACE).map_err(portal_err)?;

    // The portal's Response signal arrives on a per-request path we subscribe
    // to *before* calling, so nothing races.
    let token = format!("tsuro{}", std::process::id());
    let unique = conn
        .unique_name()
        .ok_or_else(|| ToolError::new("session_bus_unavailable", "no unique bus name"))?
        .trim_start_matches(':')
        .replace('.', "_");
    let req_path = format!("{PORTAL_PATH}/request/{unique}/{token}");
    let req = Proxy::new(conn, PORTAL_DEST, req_path.as_str(), REQ_IFACE).map_err(portal_err)?;
    let mut signals = req.receive_signal("Response").map_err(portal_err)?;

    let mut opts: HashMap<&str, Value> = HashMap::new();
    opts.insert("handle_token", Value::from(token.as_str()));
    opts.insert("interactive", Value::from(false));
    let _handle: zbus::zvariant::OwnedObjectPath =
        portal.call("Screenshot", &("", opts)).map_err(portal_err)?;

    // Block on Response in a thread so we can enforce a deadline; the process
    // is a short-lived CLI, so a lingering thread on timeout is harmless.
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        if let Some(msg) = signals.next() {
            let _ = tx.send(msg);
        }
    });
    let msg = rx.recv_timeout(WAIT_TIMEOUT).map_err(|_| {
        ToolError::new(
            "screenshot_timeout",
            format!("no portal response within {}s", WAIT_TIMEOUT.as_secs()),
        )
        .with_hint("the first capture shows an Allow dialog — grant it, then retry")
    })?;

    let (response, results): (u32, HashMap<String, OwnedValue>) = msg
        .body()
        .deserialize()
        .map_err(|e| ToolError::new("bad_portal_payload", e.to_string()))?;
    if response != 0 {
        return Err(
            ToolError::new("screenshot_denied", format!("portal response code {response}"))
                .with_hint("the capture was cancelled or denied — grant permission and retry"),
        );
    }
    let uri = results
        .get("uri")
        .ok_or_else(|| ToolError::new("bad_portal_payload", "no uri in portal response"))?;
    let uri = String::try_from(uri.clone())
        .map_err(|e| ToolError::new("bad_portal_payload", e.to_string()))?;
    let src = uri
        .strip_prefix("file://")
        .ok_or_else(|| ToolError::new("bad_portal_payload", format!("unexpected uri {uri}")))?;

    // Copy out of the portal cache so the caller owns a stable file.
    let dest = dir.join(format!("portal-{}.png", millis()));
    std::fs::copy(src, &dest)
        .map_err(|e| ToolError::new("screenshot_copy_failed", format!("{src}: {e}")))?;
    Ok(dest)
}

fn millis() -> u128 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis())
        .unwrap_or(0)
}

pub fn shot() -> Result<Json, ToolError> {
    let conn = Connection::session()
        .map_err(|e| ToolError::new("session_bus_unavailable", e.to_string()))?;
    let dir = shots_dir()?;
    let stamp = millis();

    let raw = dir.join(format!("raw-{stamp}.png"));
    let extension_ok = try_extension_shot(&conn, &raw).is_ok();
    let src = if extension_ok { raw } else { portal_shot(&conn, &dir)? };

    let img = image::open(&src).map_err(|e| {
        ToolError::new("screenshot_read_failed", format!("cannot read {}: {e}", src.display()))
    })?;
    let (w0, h0) = (img.width(), img.height());

    // Portal / shell screenshots are physical pixels. Logical screen coords are
    // physical / display_scale; the image we hand the model is further downscaled.
    let dscale = display_scale(&conn).max(0.01);
    let logical_w = (w0 as f64 / dscale).round().max(1.0) as u32;
    let logical_h = (h0 as f64 / dscale).round().max(1.0) as u32;

    let (nw, nh) = fit(w0, h0, MAX_EDGE_PX);
    let out = if (nw, nh) != (w0, h0) {
        img.resize_exact(nw, nh, image::imageops::FilterType::Triangle)
    } else {
        img
    };
    let dest = dir.join(format!("shot-{stamp}.png"));
    out.save(&dest)
        .map_err(|e| ToolError::new("screenshot_write_failed", e.to_string()))?;
    if extension_ok {
        let _ = std::fs::remove_file(&src);
    }

    // Remember the image-space -> logical mapping for click-xy.
    let meta = ShotMeta {
        img_w: nw,
        img_h: nh,
        logical_w,
        logical_h,
    };
    std::fs::write(
        dir.join(SHOT_META),
        serde_json::to_string(&meta).unwrap_or_default(),
    )
    .map_err(|e| ToolError::new("io_error", e.to_string()))?;

    Ok(json!({
        "path": dest,
        "width": nw,
        "height": nh,
        "logical_width": logical_w,
        "logical_height": logical_h,
        "source": if extension_ok { "extension" } else { "portal" },
        "coords": "click-xy takes x,y as image pixels in this screenshot; tsuro maps them to the screen",
    }))
}

const SHOT_META: &str = "last_shot.json";

#[derive(Serialize, Deserialize)]
pub struct ShotMeta {
    pub img_w: u32,
    pub img_h: u32,
    pub logical_w: u32,
    pub logical_h: u32,
}

fn fit(w: u32, h: u32, max_edge: u32) -> (u32, u32) {
    if w.max(h) <= max_edge {
        return (w, h);
    }
    if w >= h {
        (max_edge, (h.max(1) * max_edge / w).max(1))
    } else {
        ((w * max_edge / h).max(1), max_edge)
    }
}

fn run_ydotool(args: &[&str]) -> Result<(), ToolError> {
    let status = std::process::Command::new("ydotool")
        .args(args)
        .status()
        .map_err(|e| {
            ToolError::new("uinput_unavailable", format!("cannot run ydotool: {e}"))
                .with_hint("run: scripts/setup.sh udev && scripts/setup.sh ydotool")
        })?;
    if !status.success() {
        return Err(
            ToolError::new("uinput_failed", format!("ydotool {:?} exited {status}", args))
                .with_hint("is tsuro-ydotoold running? systemctl --user status tsuro-ydotoold"),
        );
    }
    Ok(())
}

fn map_image_to_logical(x: i32, y: i32, m: &ShotMeta) -> (i32, i32) {
    if m.img_w == 0 || m.img_h == 0 {
        return (x, y);
    }
    let lx = (x as f64 * m.logical_w as f64 / m.img_w as f64).round() as i32;
    let ly = (y as f64 * m.logical_h as f64 / m.img_h as f64).round() as i32;
    (lx.max(0), ly.max(0))
}

fn last_shot_meta() -> Option<ShotMeta> {
    let path = shots_dir().ok()?.join(SHOT_META);
    let txt = std::fs::read_to_string(path).ok()?;
    serde_json::from_str(&txt).ok()
}

/// Click at image pixel (x, y) from the latest screenshot: map to logical
/// screen coordinates, then use a true absolute pointer device.
pub fn click_xy(x: i32, y: i32) -> Result<Json, ToolError> {
    if x < 0 || y < 0 {
        return Err(ToolError::new("bad_request", "coordinates must be non-negative"));
    }
    let meta = last_shot_meta();
    let (lx, ly) = match meta.as_ref() {
        Some(m) => map_image_to_logical(x, y, m),
        None => (x, y),
    };
    crate::input::click_abs(lx, ly, meta.as_ref())
}

/// Drag from image pixel (x1,y1) to (x2,y2) in the latest screenshot: map to
/// logical screen coordinates, then press-move-release with the absolute
/// pointer. This is how the agent draws or rubber-band-selects on canvas.
pub fn drag_xy(x1: i32, y1: i32, x2: i32, y2: i32) -> Result<Json, ToolError> {
    if x1 < 0 || y1 < 0 || x2 < 0 || y2 < 0 {
        return Err(ToolError::new("bad_request", "coordinates must be non-negative"));
    }
    let meta = last_shot_meta();
    let (lx1, ly1, lx2, ly2) = match meta.as_ref() {
        Some(m) => {
            let (a, b) = map_image_to_logical(x1, y1, m);
            let (c, d) = map_image_to_logical(x2, y2, m);
            (a, b, c, d)
        }
        None => (x1, y1, x2, y2),
    };
    crate::input::drag_abs(lx1, ly1, lx2, ly2, meta.as_ref())
}

/// Which window has focus right now (echoed after input so the model knows
/// where its keystrokes landed).
pub(crate) fn active_window_note() -> Option<Json> {
    let v = crate::wm::list(None).ok()?;
    v.get("active_window").cloned()
}

/// Type literal text into whatever has keyboard focus.
pub fn type_text(text: &str) -> Result<Json, ToolError> {
    run_ydotool(&["type", "-d", "6", "--", text])?;
    thread::sleep(Duration::from_millis(80));
    Ok(json!({ "typed": text, "active_window": active_window_note() }))
}

fn keycode(name: &str) -> Option<u16> {
    let n = name.to_lowercase();
    let code = match n.as_str() {
        "ctrl" | "control" => 29,
        "shift" => 42,
        "alt" => 56,
        "super" | "meta" | "win" => 125,
        "enter" | "return" => 28,
        "esc" | "escape" => 1,
        "tab" => 15,
        "space" => 57,
        "backspace" => 14,
        "delete" | "del" => 111,
        "up" => 103,
        "down" => 108,
        "left" => 105,
        "right" => 106,
        "home" => 102,
        "end" => 107,
        "pageup" => 104,
        "pagedown" => 109,
        // Linux evdev keycodes are not alphabetical
        "q" => 16, "w" => 17, "e" => 18, "r" => 19, "t" => 20, "y" => 21,
        "u" => 22, "i" => 23, "o" => 24, "p" => 25, "a" => 30, "s" => 31,
        "d" => 32, "f" => 33, "g" => 34, "h" => 35, "j" => 36, "k" => 37,
        "l" => 38, "z" => 44, "x" => 45, "c" => 46, "v" => 47, "b" => 48,
        "n" => 49, "m" => 50,
        s if s.len() == 1 && s.as_bytes()[0].is_ascii_digit() => {
            let d = s.as_bytes()[0];
            if d == b'0' { 11 } else { 2 + (d - b'1') as u16 }
        }
        "-" => 12,
        "=" => 13,
        "[" => 26,
        "]" => 27,
        ";" => 39,
        "'" => 40,
        "," => 51,
        "." => 52,
        "/" => 53,
        "\\" => 43,
        "`" => 41,
        s if s.starts_with('f') => match s[1..].parse::<u16>() {
            Ok(1) => 59, Ok(2) => 60, Ok(3) => 61, Ok(4) => 62, Ok(5) => 63,
            Ok(6) => 64, Ok(7) => 65, Ok(8) => 66, Ok(9) => 67, Ok(10) => 68,
            Ok(11) => 87, Ok(12) => 88,
            _ => return None,
        },
        _ => return None,
    };
    Some(code)
}

/// Press a key combo like "ctrl+l", "ctrl+shift+t" or "Return".
pub fn press_keys(keys: &str) -> Result<Json, ToolError> {
    let parts: Vec<&str> = keys.split('+').map(str::trim).filter(|s| !s.is_empty()).collect();
    if parts.is_empty() {
        return Err(ToolError::new("bad_request", "empty keys"));
    }
    let mut codes = Vec::new();
    for p in &parts {
        let c = keycode(p).ok_or_else(|| {
            ToolError::new("bad_request", format!("unknown key '{p}'"))
                .with_hint("use names like ctrl, shift, alt, Return, Tab, Escape, letters, digits, F1-F12")
        })?;
        codes.push(c);
    }
    let mut events: Vec<String> = codes.iter().map(|c| format!("{c}:1")).collect();
    events.extend(codes.iter().rev().map(|c| format!("{c}:0")));
    let mut args: Vec<&str> = vec!["key", "-d", "20"];
    args.extend(events.iter().map(|s| s.as_str()));
    run_ydotool(&args)?;
    thread::sleep(Duration::from_millis(80));
    Ok(json!({ "pressed": keys, "active_window": active_window_note() }))
}

#[cfg(test)]
mod tests {
    use super::{fit, keycode, map_image_to_logical, ShotMeta};

    #[test]
    fn fit_keeps_small_images() {
        assert_eq!(fit(800, 600, 1280), (800, 600));
    }

    #[test]
    fn fit_scales_on_the_long_edge() {
        assert_eq!(fit(2560, 1440, 1280), (1280, 720));
        assert_eq!(fit(1440, 2560, 1280), (720, 1280));
    }

    #[test]
    fn maps_screenshot_pixels_to_screen_coords() {
        let m = ShotMeta { img_w: 1280, img_h: 720, logical_w: 1920, logical_h: 1080 };
        assert_eq!(map_image_to_logical(438, 202, &m), (657, 303));
        assert_eq!(map_image_to_logical(0, 0, &m), (0, 0));
        assert_eq!(map_image_to_logical(1280, 720, &m), (1920, 1080));
    }

    #[test]
    fn keycode_covers_common_keys() {
        assert_eq!(keycode("ctrl"), Some(29));
        assert_eq!(keycode("l"), Some(38));
        assert_eq!(keycode("Return"), Some(28));
        assert_eq!(keycode("5"), Some(6));
        assert_eq!(keycode("nope"), None);
    }
}
