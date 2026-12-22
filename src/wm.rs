//! Tier 1: GNOME window control over D-Bus, via the vendored tsuro-wm extension.
//!
//! Every public fn is one CLI subcommand and returns the single-line-JSON `data`
//! payload. Errors are `ToolError` values with a code the agent can act on.

use std::thread::sleep;
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use zbus::blocking::{Connection, Proxy};

use crate::ToolError;

const DEST: &str = "org.gnome.Shell";
const PATH: &str = "/org/gnome/Shell/Extensions/Tsuro";
const IFACE: &str = "org.gnome.Shell.Extensions.Tsuro";

/// Cap on windows echoed back to the agent (token budget).
const LIST_CAP: usize = 30;

type ToolResult = Result<Value, ToolError>;

fn extension_err(e: impl std::fmt::Display) -> ToolError {
    ToolError::new("extension_unavailable", e.to_string())
        .with_hint("install/enable tsuro-wm and log back in: scripts/setup.sh ext")
}

fn connect() -> Result<Connection, ToolError> {
    Connection::session()
        .map_err(|e| ToolError::new("session_bus_unavailable", e.to_string()))
}

fn proxy<'a>(conn: &'a Connection) -> Result<Proxy<'a>, ToolError> {
    Proxy::new(conn, DEST, PATH, IFACE).map_err(extension_err)
}

fn call<B, R>(conn: &Connection, method: &str, args: &B) -> Result<R, ToolError>
where
    B: serde::Serialize + zbus::zvariant::DynamicType,
    R: for<'d> zbus::zvariant::DynamicDeserialize<'d>,
{
    proxy(conn)?.call(method, args).map_err(extension_err)
}

// ---- shared shapes (must match the extension's JSON exactly) ----

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Frame {
    pub x: i32,
    pub y: i32,
    pub w: i32,
    pub h: i32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct WinInfo {
    pub id: u32,
    pub workspace: i32,
    pub wm_class: String,
    pub title: String,
    pub pid: u32,
    pub frame: Frame,
    pub focused: bool,
}

#[derive(Debug, Clone, Copy, Deserialize)]
pub struct WorkArea {
    pub x: i32,
    pub y: i32,
    pub width: i32,
    pub height: i32,
}

fn list_all(conn: &Connection) -> Result<Vec<WinInfo>, ToolError> {
    let raw: String = call(conn, "ListWindows", &(-1_i32))?;
    serde_json::from_str(&raw)
        .map_err(|e| ToolError::new("bad_extension_payload", format!("ListWindows JSON: {e}")))
}

fn work_area(conn: &Connection) -> Result<WorkArea, ToolError> {
    let raw: String = call(conn, "GetWorkArea", &())?;
    serde_json::from_str(&raw)
        .map_err(|e| ToolError::new("bad_extension_payload", format!("GetWorkArea JSON: {e}")))
}

fn matches_pattern(w: &WinInfo, pattern: &str) -> bool {
    let p = pattern.to_lowercase();
    w.wm_class.to_lowercase().contains(&p) || w.title.to_lowercase().contains(&p)
}

fn active_of(wins: &[WinInfo]) -> Option<&WinInfo> {
    wins.iter().find(|w| w.focused)
}

fn window_json(w: &WinInfo) -> Value {
    serde_json::to_value(w).unwrap_or_default()
}

/// Fresh post-mutation state: compact window list + focused window.
fn after_state(conn: &Connection) -> Value {
    let wins = list_all(conn).unwrap_or_default();
    json!({
        "windows": wins.iter().take(LIST_CAP).map(window_json).collect::<Vec<_>>(),
        "active_window": active_of(&wins).map(window_json),
        "truncated": wins.len() > LIST_CAP,
    })
}

fn bad_id(id: u32) -> ToolError {
    ToolError::new("bad_id", format!("no window with id {id}"))
        .with_hint("ids come from `tsuro windows`; re-run it")
}

/// The window with this id, or the focused window when None.
pub(crate) fn find_window(id: Option<u32>) -> Result<WinInfo, ToolError> {
    let conn = connect()?;
    let all = list_all(&conn)?;
    match id {
        Some(id) => all.into_iter().find(|w| w.id == id).ok_or_else(|| bad_id(id)),
        None => all.into_iter().find(|w| w.focused).ok_or_else(|| {
            ToolError::new("no_focused_window", "no window currently has focus")
        }),
    }
}

// ---- CLI subcommands ----

pub fn list(pattern: Option<&str>) -> ToolResult {
    let conn = connect()?;
    let all = list_all(&conn)?;
    let filtered: Vec<&WinInfo> = match pattern {
        Some(p) => all.iter().filter(|w| matches_pattern(w, p)).collect(),
        None => all.iter().collect(),
    };
    Ok(json!({
        "windows": filtered.iter().take(LIST_CAP).map(|w| window_json(w)).collect::<Vec<_>>(),
        "active_window": active_of(&all).map(window_json),
        "total_matches": filtered.len(),
        "truncated": filtered.len() > LIST_CAP,
    }))
}

pub fn focus(id: u32) -> ToolResult {
    let conn = connect()?;
    let ok: bool = call(&conn, "Focus", &(id,))?;
    if !ok {
        return Err(bad_id(id));
    }
    // Give mutter a beat so the after-state reports the new focus truthfully.
    sleep(Duration::from_millis(120));
    Ok(json!({ "focused": id, "after": after_state(&conn) }))
}

pub fn move_resize(id: u32, x: i32, y: i32, w: i32, h: i32) -> ToolResult {
    let conn = connect()?;
    let ok: bool = call(&conn, "MoveResize", &(id, x, y, w, h))?;
    if !ok {
        return Err(bad_id(id));
    }
    Ok(json!({
        "moved": { "id": id, "x": x, "y": y, "w": w, "h": h },
        "after": after_state(&conn),
    }))
}

pub fn close(id: u32) -> ToolResult {
    let conn = connect()?;
    let ok: bool = call(&conn, "Close", &(id,))?;
    if !ok {
        return Err(bad_id(id));
    }
    // Window close is a request the app confirms asynchronously.
    sleep(Duration::from_millis(250));
    Ok(json!({ "closed": id, "after": after_state(&conn) }))
}

pub fn workarea() -> ToolResult {
    let conn = connect()?;
    let a = work_area(&conn)?;
    Ok(json!({ "x": a.x, "y": a.y, "width": a.width, "height": a.height }))
}

/// Poll until `count` windows match `pattern`; returns them with after-state.
pub fn wait(pattern: &str, count: usize, timeout_ms: u64) -> ToolResult {
    let conn = connect()?;
    let deadline = Instant::now() + Duration::from_millis(timeout_ms.max(250));
    loop {
        let all = list_all(&conn)?;
        let matched: Vec<&WinInfo> = all.iter().filter(|w| matches_pattern(w, pattern)).collect();
        if matched.len() >= count {
            // focus the newest matched window so keyboard input lands there
            let newest = *matched.iter().rev().next().unwrap();
            let _ = call::<_, bool>(&conn, "Focus", &(newest.id,));
            sleep(Duration::from_millis(120));
            let all = list_all(&conn)?;
            let matched: Vec<&WinInfo> =
                all.iter().filter(|w| matches_pattern(w, pattern)).collect();
            return Ok(json!({
                "matched": matched.len(),
                "windows": matched.iter().take(LIST_CAP).map(|w| window_json(w)).collect::<Vec<_>>(),
                "active_window": active_of(&all).map(window_json),
            }));
        }
        if Instant::now() >= deadline {
            return Err(ToolError::new(
                "wait_timeout",
                format!(
                    "only {} of {} windows matching '{pattern}' after {timeout_ms} ms",
                    matched.len(),
                    count
                ),
            )
            .with_hint("the app may still be starting; retry or check with bash ps"));
        }
        sleep(Duration::from_millis(150));
    }
}

/// Pure: the four 2x2 quadrant rects (TL, TR, BL, BR).
pub fn quadrants_2x2(a: WorkArea) -> [(i32, i32, i32, i32); 4] {
    fn split(n: i32) -> (i32, i32) {
        (n / 2, n - n / 2)
    }
    let (w0, w1) = split(a.width);
    let (h0, h1) = split(a.height);
    [
        (a.x, a.y, w0, h0),
        (a.x + w0, a.y, w1, h0),
        (a.x, a.y + h0, w0, h1),
        (a.x + w0, a.y + h0, w1, h1),
    ]
}

fn resolve_ids(
    conn: &Connection,
    ids: &[u32],
    pattern: Option<&str>,
    count: usize,
    timeout_ms: u64,
) -> Result<Vec<u32>, ToolError> {
    if !ids.is_empty() {
        if ids.len() != 4 {
            return Err(ToolError::new("bad_request", "2x2 tiling needs exactly 4 ids")
                .with_hint("pass 4 ids from `tsuro windows`, or use --match"));
        }
        return Ok(ids.to_vec());
    }
    let pattern = pattern.ok_or_else(|| {
        ToolError::new("bad_request", "tile needs window ids or --match")
            .with_hint("example: tile 2x2 --match Google-chrome --count 4")
    })?;
    if count != 4 {
        return Err(ToolError::new("bad_request", "2x2 tiling needs --count 4"));
    }
    let deadline = Instant::now() + Duration::from_millis(timeout_ms.max(250));
    loop {
        let matched: Vec<u32> = list_all(conn)?
            .iter()
            .filter(|w| matches_pattern(w, pattern))
            .map(|w| w.id)
            .collect();
        if matched.len() >= count {
            return Ok(matched.into_iter().take(count).collect());
        }
        if Instant::now() >= deadline {
            return Err(ToolError::new(
                "tile_timeout",
                format!(
                    "only {} of {} windows matching '{pattern}' after {timeout_ms} ms",
                    matched.len(),
                    count
                ),
            )
            .with_hint("launch them first (bash), or raise --timeout-ms"));
        }
        sleep(Duration::from_millis(250));
    }
}

pub fn tile(
    layout: &str,
    ids: &[u32],
    pattern: Option<&str>,
    count: usize,
    timeout_ms: u64,
) -> ToolResult {
    if layout != "2x2" {
        return Err(ToolError::new("bad_request", format!("unsupported layout '{layout}'"))
            .with_hint("v0 supports 2x2 only"));
    }
    let conn = connect()?;
    let targets = resolve_ids(&conn, ids, pattern, count, timeout_ms)?;
    let cells = quadrants_2x2(work_area(&conn)?);

    let mut placed = Vec::new();
    for (i, id) in targets.iter().enumerate() {
        let (x, y, w, h) = cells[i];
        let ok: bool = call(&conn, "MoveResize", &(*id, x, y, w, h))?;
        if !ok {
            return Err(bad_id(*id));
        }
        placed.push(json!({ "id": id, "x": x, "y": y, "w": w, "h": h }));
    }
    // Focus one tiled window so the grid is immediately visible.
    let _ = call::<_, bool>(&conn, "Focus", &(targets[0],));
    sleep(Duration::from_millis(120));
    Ok(json!({
        "layout": "2x2",
        "tiled": targets,
        "cells": placed,
        "after": after_state(&conn),
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn quadrants_cover_the_work_area_exactly() {
        let a = WorkArea { x: 12, y: 34, width: 1920, height: 1043 };
        let q = quadrants_2x2(a);
        assert_eq!(q[0].0 + q[0].2 + q[1].2, a.x + a.width); // TL + both widths
        assert_eq!(q[0].2 + q[1].2, a.width); // top row spans the width
        assert_eq!(q[2].2 + q[3].2, a.width); // bottom row spans the width
        assert_eq!(q[0].3 + q[2].3, a.height); // left column spans the height
        assert_eq!(q[1].3 + q[3].3, a.height); // right column spans the height
        assert_eq!(q[0].0, a.x);
        assert_eq!(q[0].1, a.y);
        assert_eq!(q[3].0 + q[3].2, a.x + a.width);
        assert_eq!(q[3].1 + q[3].3, a.y + a.height);
    }

    #[test]
    fn quadrants_handle_odd_sizes() {
        let q = quadrants_2x2(WorkArea { x: 0, y: 0, width: 101, height: 51 });
        assert_eq!(q[1].0, 50);
        assert_eq!(q[1].2, 51);
        assert_eq!(q[3].1, 25);
        assert_eq!(q[3].3, 26);
    }

    #[test]
    fn parses_extension_listwindows_payload() {
        let raw = r#"[{"id":2497529088,"workspace":0,"wm_class":"Google-chrome","title":"YouTube","pid":433605,"frame":{"x":0,"y":0,"w":960,"h":540},"focused":true}]"#;
        let wins: Vec<WinInfo> = serde_json::from_str(raw).unwrap();
        assert_eq!(wins.len(), 1);
        assert_eq!(wins[0].id, 2497529088);
        assert_eq!(wins[0].wm_class, "Google-chrome");
        assert_eq!(wins[0].frame.w, 960);
        assert!(wins[0].focused);
    }

    #[test]
    fn tool_error_serializes_with_hint() {
        let e = ToolError::new("bad_id", "no window").with_hint("re-run windows");
        let v = e.as_json();
        assert_eq!(v["code"], "bad_id");
        assert_eq!(v["hint"], "re-run windows");
    }
}
