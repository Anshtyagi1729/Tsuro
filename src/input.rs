//! Tier 3 input: a true EV_ABS pointing device via uinput.
//!
//! ydotool's "absolute" mouse move is emulated through relative motion, which
//! drifts under GNOME pointer acceleration (its own docs admit it). A device
//! with real ABS_X/ABS_Y axes is treated like a drawing tablet: coordinates
//! land exactly where we say, every time.

use std::fs::{File, OpenOptions};
use std::io::Write;
use std::os::unix::io::AsRawFd;
use std::thread::sleep;
use std::time::Duration;

use serde_json::{json, Value as Json};

use crate::ToolError;
use crate::vision::ShotMeta;

// uinput ioctl numbers (linux/uinput.h)
const UI_SET_EVBIT: libc::c_ulong = 0x40045564;
const UI_SET_KEYBIT: libc::c_ulong = 0x40045565;
const UI_SET_ABSBIT: libc::c_ulong = 0x40045567;
const UI_DEV_CREATE: libc::c_ulong = 0x5501;
const UI_DEV_DESTROY: libc::c_ulong = 0x5502;

const EV_KEY: u16 = 0x01;
const EV_ABS: u16 = 0x03;
const SYN_REPORT: u16 = 0x00;
const ABS_X: u16 = 0x00;
const ABS_Y: u16 = 0x01;
const BTN_LEFT: u16 = 0x110;
const ABS_CNT: usize = 64;

#[repr(C)]
struct InputId {
    bustype: u16,
    vendor: u16,
    product: u16,
    version: u16,
}

#[repr(C)]
struct UinputUserDev {
    name: [u8; 80],
    id: InputId,
    ff_effects_max: i32,
    absmax: [i32; ABS_CNT],
    absmin: [i32; ABS_CNT],
    absfuzz: [i32; ABS_CNT],
    absflat: [i32; ABS_CNT],
}

impl Default for UinputUserDev {
    fn default() -> Self {
        Self {
            name: [0u8; 80],
            id: InputId::default(),
            ff_effects_max: 0,
            absmax: [0i32; ABS_CNT],
            absmin: [0i32; ABS_CNT],
            absfuzz: [0i32; ABS_CNT],
            absflat: [0i32; ABS_CNT],
        }
    }
}

impl Default for InputId {
    fn default() -> Self {
        Self { bustype: 0x03, vendor: 0x1234, product: 0x5678, version: 1 }
    }
}

#[repr(C)]
#[derive(Default, Clone, Copy)]
struct InputEvent {
    sec: i64,
    usec: i64,
    kind: u16,
    code: u16,
    value: i32,
}

impl InputEvent {
    fn new(kind: u16, code: u16, value: i32) -> Self {
        Self { sec: 0, usec: 0, kind, code, value }
    }

    fn bytes(&self) -> [u8; 24] {
        let mut buf = [0u8; 24];
        buf[0..8].copy_from_slice(&self.sec.to_ne_bytes());
        buf[8..16].copy_from_slice(&self.usec.to_ne_bytes());
        buf[16..18].copy_from_slice(&self.kind.to_ne_bytes());
        buf[18..20].copy_from_slice(&self.code.to_ne_bytes());
        buf[20..24].copy_from_slice(&self.value.to_ne_bytes());
        buf
    }
}

fn io_err(e: impl std::fmt::Display) -> ToolError {
    ToolError::new("uinput_failed", e.to_string())
}

fn create_pointer(logical_w: u32, logical_h: u32) -> Result<File, ToolError> {
    let f = OpenOptions::new().read(true).write(true).open("/dev/uinput")
        .map_err(|e| {
            ToolError::new(
                "uinput_unavailable",
                format!("cannot open /dev/uinput: {e}"),
            )
            .with_hint("run scripts/setup.sh udev, then log out/in")
        })?;
    let fd = f.as_raw_fd();
    unsafe {
        for (req, arg) in [
            (UI_SET_EVBIT, EV_KEY as libc::c_int),
            (UI_SET_EVBIT, EV_ABS as libc::c_int),
            (UI_SET_KEYBIT, BTN_LEFT as libc::c_int),
            (UI_SET_ABSBIT, ABS_X as libc::c_int),
            (UI_SET_ABSBIT, ABS_Y as libc::c_int),
        ] {
            if libc::ioctl(fd, req, arg) != 0 {
                return Err(io_err("uinput ioctl failed"));
            }
        }
    }
    let mut dev = UinputUserDev::default();
    let name = b"tsuro-pointer";
    dev.name[..name.len()].copy_from_slice(name);
    dev.absmax[0] = logical_w.saturating_sub(1) as i32;
    dev.absmax[1] = logical_h.saturating_sub(1) as i32;
    let bytes = unsafe {
        std::slice::from_raw_parts(
            &dev as *const UinputUserDev as *const u8,
            std::mem::size_of::<UinputUserDev>(),
        )
    };
    let mut f = f;
    f.write_all(bytes).map_err(io_err)?;
    unsafe {
        if libc::ioctl(fd, UI_DEV_CREATE, 0u64 as libc::c_ulong) != 0 {
            return Err(io_err("UI_DEV_CREATE failed"));
        }
    }
    Ok(f)
}

fn emit(f: &mut File, events: &[InputEvent]) -> Result<(), ToolError> {
    for e in events {
        f.write_all(&e.bytes()).map_err(io_err)?;
    }
    Ok(())
}

/// Click at logical screen coordinates with a true absolute pointer device.
/// Falls back to ydotool when /dev/uinput is not usable.
pub fn click_abs(lx: i32, ly: i32, meta: Option<&ShotMeta>) -> Result<Json, ToolError> {
    let (logical_w, logical_h) = match meta {
        Some(m) => (m.logical_w as i32, m.logical_h as i32),
        None => (1920, 1080),
    };
    let lx = lx.clamp(0, logical_w - 1);
    let ly = ly.clamp(0, logical_h - 1);

    let mut f = match create_pointer(logical_w as u32, logical_h as u32) {
        Ok(f) => f,
        Err(_) => return click_ydotool(lx, ly),
    };
    // mutter/libinput need a moment to recognize a freshly created device
    sleep(Duration::from_millis(300));
    emit(
        &mut f,
        &[
            InputEvent::new(EV_ABS, ABS_X, lx),
            InputEvent::new(EV_ABS, ABS_Y, ly),
            InputEvent::new(0, SYN_REPORT, 0),
        ],
    )?;
    sleep(Duration::from_millis(40));
    emit(
        &mut f,
        &[
            InputEvent::new(EV_KEY, BTN_LEFT, 1),
            InputEvent::new(0, SYN_REPORT, 0),
        ],
    )?;
    sleep(Duration::from_millis(30));
    emit(
        &mut f,
        &[
            InputEvent::new(EV_KEY, BTN_LEFT, 0),
            InputEvent::new(0, SYN_REPORT, 0),
        ],
    )?;
    sleep(Duration::from_millis(50));
    let fd = f.as_raw_fd();
    unsafe {
        libc::ioctl(fd, UI_DEV_DESTROY, 0u64 as libc::c_ulong);
    }
    Ok(json!({
        "clicked": { "x": lx, "y": ly },
        "device": "uinput-abs",
    }))
}

fn run_ydotool(args: &[&str]) -> Result<(), ToolError> {
    let status = std::process::Command::new("ydotool")
        .args(args)
        .status()
        .map_err(|e| ToolError::new("uinput_unavailable", format!("cannot run ydotool: {e}")))?;
    if !status.success() {
        return Err(ToolError::new(
            "uinput_failed",
            format!("ydotool {:?} exited {status}", args),
        ));
    }
    Ok(())
}

fn click_ydotool(lx: i32, ly: i32) -> Result<Json, ToolError> {
    let xs = lx.to_string();
    let ys = ly.to_string();
    run_ydotool(&["mousemove", "--absolute", "-x", &xs, "-y", &ys])?;
    sleep(Duration::from_millis(40));
    run_ydotool(&["click", "0xC0"])?;
    Ok(json!({ "clicked": { "x": lx, "y": ly }, "device": "ydotool-fallback" }))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn input_event_layout_matches_kernel_64bit() {
        // struct input_event on 64-bit: timeval (2 x i64) + u16 + u16 + i32
        assert_eq!(std::mem::size_of::<InputEvent>(), 24);
        assert_eq!(std::mem::size_of::<UinputUserDev>(), 1116);
    }
}
