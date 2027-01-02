fn main() {
    println!("cargo:rerun-if-changed=app-icon.rc");
    println!("cargo:rerun-if-changed=../web/icon.ico");
    #[cfg(windows)]
    embed_resource::compile("app-icon.rc", embed_resource::NONE)
        .manifest_required()
        .expect("embed AutoFind application icon");
}
