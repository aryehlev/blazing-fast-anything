//! Embeds every file under `adapters/` (except tests and caches) so the
//! `bfa` binary is self-contained: a language pack is a directory there with
//! a `language.json`, and nothing in the engine has to list its files.

use std::path::{Path, PathBuf};

fn walk(dir: &Path, out: &mut Vec<PathBuf>) {
    let mut entries: Vec<_> = std::fs::read_dir(dir).expect("adapters/ is readable").flatten().collect();
    entries.sort_by_key(|e| e.file_name());
    for e in entries {
        let p = e.path();
        let name = e.file_name().to_string_lossy().to_string();
        if name.starts_with('.') || name == "__pycache__" || name == "node_modules" || name == "target" {
            continue;
        }
        if p.is_dir() {
            if name != "tests" {
                walk(&p, out);
            }
        } else if !name.ends_with(".pyc") {
            out.push(p);
        }
    }
}

fn main() {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../adapters").canonicalize().expect("adapters/ exists");
    println!("cargo:rerun-if-changed={}", root.display());
    let mut files = vec![];
    walk(&root, &mut files);
    let mut src = String::from("/// Adapter sources: (path relative to `adapters/`, contents).\npub const ADAPTER_FILES: &[(&str, &[u8])] = &[\n");
    for f in &files {
        println!("cargo:rerun-if-changed={}", f.display());
        let rel = f.strip_prefix(&root).unwrap().to_string_lossy().replace('\\', "/");
        src.push_str(&format!("    ({rel:?}, include_bytes!({:?})),\n", f.display().to_string()));
    }
    src.push_str("];\n");
    // Directories are watched for added files too.
    let mut dirs = vec![root.clone()];
    while let Some(d) = dirs.pop() {
        for e in std::fs::read_dir(&d).unwrap().flatten() {
            if e.path().is_dir() {
                println!("cargo:rerun-if-changed={}", e.path().display());
                dirs.push(e.path());
            }
        }
    }
    let out = PathBuf::from(std::env::var("OUT_DIR").unwrap()).join("adapter_files.rs");
    std::fs::write(out, src).unwrap();
}
