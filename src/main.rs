mod fs;
use fs::TsuroFs;
use fuser::Config;

fn main() {
    let mountpoint = "/tmp/ai";
    std::fs::create_dir_all(mountpoint).expect("failed to create /tmp/ai");
    let mut config = Config::default();
    config
        .mount_options
        .push(fuser::MountOption::FSName("tsuro".to_string()));
    println!("Mounting tsuro at {mountpoint} (ctrl c to stop) ...");
    fuser::mount(TsuroFs, mountpoint, &config).expect("failed to mount FUSE filesystem");
}
