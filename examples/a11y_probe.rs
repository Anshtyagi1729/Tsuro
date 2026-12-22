// Probe the live AT-SPI bus with the exact zbus calls a11y.rs will use.
// Run: cargo run --example a11y_probe

use zbus::blocking::connection::Builder as ConnectionBuilder;
use zbus::blocking::{Connection, Proxy};
use zbus::zvariant::OwnedObjectPath;
use zbus::zvariant::OwnedValue;

fn prop(conn: &Connection, dest: &str, path: &str, name: &str) -> Option<OwnedValue> {
    let p = Proxy::new(conn, dest, path, "org.freedesktop.DBus.Properties").ok()?;
    p.call::<_, _, OwnedValue>("Get", &("org.a11y.atspi.Accessible", name)).ok()
}

fn prop_s(conn: &Connection, dest: &str, path: &str, name: &str) -> String {
    prop(conn, dest, path, name)
        .and_then(|v| String::try_from(v).ok())
        .unwrap_or_default()
}

fn children(conn: &Connection, dest: &str, path: &str) -> Vec<(String, OwnedObjectPath)> {
    let p = match Proxy::new(conn, dest, path, "org.a11y.atspi.Accessible") {
        Ok(p) => p,
        Err(_) => return Vec::new(),
    };
    p.call("GetChildren", &()).unwrap_or_default()
}

fn introspect(conn: &Connection, dest: &str, path: &str) -> Option<String> {
    let p = Proxy::new(conn, dest, path, "org.freedesktop.DBus.Introspectable").ok()?;
    p.call::<_, _, String>("Introspect", &()).ok()
}

fn main() {
    let session = Connection::session().expect("session bus");
    let bus = Proxy::new(&session, "org.a11y.Bus", "/org/a11y/bus", "org.a11y.Bus").unwrap();
    let addr: String = bus.call("GetAddress", &()).expect("a11y address");
    let a11y = ConnectionBuilder::address(addr.as_str()).unwrap().build().unwrap();

    // find the clocks app
    let desktop = Proxy::new(
        &a11y,
        "org.a11y.atspi.Registry",
        "/org/a11y/atspi/accessible/root",
        "org.a11y.atspi.Accessible",
    )
    .unwrap();
    let kids: Vec<(String, OwnedObjectPath)> =
        desktop.call::<_, _, Vec<(String, OwnedObjectPath)>>("GetChildren", &()).expect("children");
    let clocks = kids
        .iter()
        .find(|(d, _)| prop_s(&a11y, d, "/org/a11y/atspi/accessible/root", "Name").contains("clocks"))
        .map(|(d, p)| (d.clone(), p.as_str().to_string()))
        .expect("clocks app");

    // walk to find nodes with Action interface
    let frames = children(&a11y, &clocks.0, &clocks.1);
    println!("frames: {}", frames.len());
    let mut stack: Vec<(String, String)> = Vec::new();
    for (d, p) in &frames {
        stack.push((d.clone(), p.as_str().to_string()));
    }

    let mut seen = 0;
    let mut action_node: Option<(String, String)> = None;
    while let Some((d, p)) = stack.pop() {
        if seen > 60 {
            break;
        }
        seen += 1;
        let name = prop_s(&a11y, &d, &p, "Name");
        let ifaces: Vec<String> =
            Proxy::new(&a11y, d.as_str(), p.as_str(), "org.a11y.atspi.Accessible")
                .and_then(|x| x.call::<_, _, Vec<String>>("GetInterfaces", &()))
                .unwrap_or_default();
        if ifaces.iter().any(|i| i.ends_with("Action")) && action_node.is_none() {
            action_node = Some((d.clone(), p.clone()));
        }
        println!("node {} name={name:?} ifaces={:?}", p, ifaces.iter().map(|s| s.rsplit('.').next().unwrap_or("")).collect::<Vec<_>>());
        for (cd, cp) in children(&a11y, &d, &p) {
            stack.push((cd, cp.as_str().to_string()));
        }
    }

    if let Some((d, p)) = action_node {
        println!("\n=== action node: {d} {p} ===");
        let xml = introspect(&a11y, &d, &p).unwrap_or_default();
        for line in xml.lines() {
            let t = line.trim();
            if t.starts_with("<interface") || t.starts_with("<method") || t.starts_with("<property") {
                println!("  {t}");
            }
        }
        // try the new-style action methods
        for (m, sig) in [
            ("GetActions", "()"),
            ("GetActionName", "(u)"),
            ("DoAction", "(u)"),
        ] {
            let r: Result<zbus::zvariant::OwnedValue, _> =
                Proxy::new(&a11y, d.as_str(), p.as_str(), "org.a11y.atspi.Action")
                    .and_then(|x| x.call::<_, _, zbus::zvariant::OwnedValue>(m, &()));
            println!("Action.{m}: {:?}", r.map_err(|e| e.to_string()));
            let _ = sig;
        }
        let ext: Result<(i32, i32, i32, i32), _> =
            Proxy::new(&a11y, d.as_str(), p.as_str(), "org.a11y.atspi.Component")
                .and_then(|x| x.call::<_, _, (i32, i32, i32, i32)>("GetExtents", &(0_u32)));
        println!("GetExtents(u32): {:?}", ext.map_err(|e| e.to_string()));
        let st: Result<Vec<u32>, _> =
            Proxy::new(&a11y, d.as_str(), p.as_str(), "org.a11y.atspi.Accessible")
                .and_then(|x| x.call::<_, _, Vec<u32>>("GetState", &()));
        println!("GetState(au): {:?}", st.map_err(|e| e.to_string()));
    }
}
