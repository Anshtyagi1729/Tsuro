//! Tier 3: screenshots via the xdg desktop portal.
//!
//! The portal is the only sanctioned path on GNOME 50 (Shell.Screenshot is
//! AccessDenied — probed). The first capture shows a one-time Allow dialog
//! that GNOME remembers. Synthetic clicking needs uinput (ydotool) and stays
//! an honest error until scripts/setup.sh runs.

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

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

pub fn shot() -> Result<Json, ToolError> {
    let conn = Connection::session()
        .map_err(|e| ToolError::new("session_bus_unavailable", e.to_string()))?;
    let portal = Proxy::new(&conn, PORTAL_DEST, PORTAL_PATH, SHOT_IFACE).map_err(portal_err)?;

    // The portal's Response signal arrives on a per-request path we subscribe
    // to *before* calling, so nothing races.
    let token = format!("tsuro{}", std::process::id());
    let unique = conn
        .unique_name()
        .ok_or_else(|| ToolError::new("session_bus_unavailable", "no unique bus name"))?
        .trim_start_matches(':')
        .replace('.', "_");
    let req_path = format!("{PORTAL_PATH}/request/{unique}/{token}");
    let req = Proxy::new(&conn, PORTAL_DEST, req_path.as_str(), REQ_IFACE).map_err(portal_err)?;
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
    let uri =
        String::try_from(uri.clone()).map_err(|e| ToolError::new("bad_portal_payload", e.to_string()))?;
    let src = uri
        .strip_prefix("file://")
        .ok_or_else(|| ToolError::new("bad_portal_payload", format!("unexpected uri {uri}")))?;

    // Copy out of the portal cache, then shrink for the token budget.
    let millis = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis())
        .unwrap_or(0);
    let dest = shots_dir()?.join(format!("shot-{millis}.png"));
    let img = image::open(src)
        .map_err(|e| ToolError::new("screenshot_read_failed", format!("cannot read {src}: {e}")))?;
    let (w, h) = (img.width(), img.height());
    let (nw, nh) = fit(w, h, MAX_EDGE_PX);
    let img = if (nw, nh) != (w, h) {
        img.resize_exact(nw, nh, image::imageops::FilterType::Triangle)
    } else {
        img
    };
    img.save(&dest)
        .map_err(|e| ToolError::new("screenshot_write_failed", e.to_string()))?;

    Ok(json!({
        "path": dest,
        "width": nw,
        "height": nh,
        "scale": display_scale(&conn),
        "coords": "x/y here are image pixels; logical screen coords = pixel / scale",
    }))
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

/// Move the pointer to logical (x, y) and left-click via ydotool + ydotoold.
pub fn click_xy(x: i32, y: i32) -> Result<Json, ToolError> {
    if x < 0 || y < 0 {
        return Err(ToolError::new("bad_request", "coordinates must be non-negative"));
    }
    let xs = x.to_string();
    let ys = y.to_string();
    run_ydotool(&["mousemove", "--absolute", "-x", &xs, "-y", &ys])?;
    std::thread::sleep(std::time::Duration::from_millis(40));
    run_ydotool(&["click", "0xC0"])?;
    Ok(json!({ "clicked": { "x": x, "y": y } }))
}

#[cfg(test)]
mod tests {
    use super::fit;

    #[test]
    fn fit_keeps_small_images() {
        assert_eq!(fit(800, 600, 1280), (800, 600));
    }

    #[test]
    fn fit_scales_on_the_long_edge() {
        assert_eq!(fit(2560, 1440, 1280), (1280, 720));
        assert_eq!(fit(1440, 2560, 1280), (720, 1280));
    }
}
