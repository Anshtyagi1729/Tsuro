mod wm;

use clap::{Parser, Subcommand};
use serde_json::json;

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
