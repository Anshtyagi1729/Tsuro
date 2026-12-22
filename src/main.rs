mod vision;
mod wm;

use clap::{Parser, Subcommand};
use serde_json::{json, Value};

/// The error half of the single-line-JSON contract shared by every subcommand.
#[derive(Debug)]
pub struct ToolError {
    pub code: &'static str,
    pub message: String,
    pub hint: Option<String>,
}

impl ToolError {
    pub fn new(code: &'static str, message: impl Into<String>) -> Self {
        Self { code, message: message.into(), hint: None }
    }

    pub fn with_hint(mut self, hint: impl Into<String>) -> Self {
        self.hint = Some(hint.into());
        self
    }

    pub fn as_json(&self) -> Value {
        json!({ "code": self.code, "message": self.message, "hint": self.hint })
    }
}

/// tsuro — OS-facing CLI for the desktop agent.
/// Contract: exactly one line of JSON on stdout; exit code mirrors `ok`.
#[derive(Parser)]
#[command(name = "tsuro", version, about = "OS-facing CLI for the tsuro desktop agent")]
struct Cli {
    #[command(subcommand)]
    cmd: Cmd,
}

#[derive(Subcommand)]
enum Cmd {
    /// List windows; optional substring filter on wm_class/title
    Windows { pattern: Option<String> },
    /// Focus (activate) a window by id
    Focus { id: u32 },
    /// Move and resize a window (unmaximizes first)
    Move { id: u32, x: i32, y: i32, w: i32, h: i32 },
    /// Close a window by id
    Close { id: u32 },
    /// Tile: `tile 2x2 <ids...>` or `tile 2x2 --match <cls> --count N`
    Tile {
        layout: String,
        ids: Vec<u32>,
        #[arg(long)]
        r#match: Option<String>,
        #[arg(long, default_value_t = 4)]
        count: usize,
        #[arg(long, default_value_t = 5000)]
        timeout_ms: u64,
    },
    /// Print the primary monitor work area
    Workarea,
    /// Screenshot the whole screen via the xdg portal (PNG, downscaled)
    Shot,
    /// Synthetic click at logical coordinates (needs uinput; stubbed until setup)
    ClickXy { x: i32, y: i32 },
}

fn main() {
    let cli = Cli::parse();
    let result = match cli.cmd {
        Cmd::Windows { pattern } => wm::list(pattern.as_deref()),
        Cmd::Focus { id } => wm::focus(id),
        Cmd::Move { id, x, y, w, h } => wm::move_resize(id, x, y, w, h),
        Cmd::Close { id } => wm::close(id),
        Cmd::Tile { layout, ids, r#match, count, timeout_ms } => {
            wm::tile(&layout, &ids, r#match.as_deref(), count, timeout_ms)
        }
        Cmd::Workarea => wm::workarea(),
        Cmd::Shot => vision::shot(),
        Cmd::ClickXy { x, y } => vision::click_xy(x, y),
    };
    match result {
        Ok(data) => {
            println!("{}", json!({ "ok": true, "data": data }));
        }
        Err(e) => {
            println!("{}", json!({ "ok": false, "error": e.as_json() }));
            std::process::exit(1);
        }
    }
}
