//! Built-in same-language edits where the calls of a function cannot be
//! replayed: what the whole program does has to speak for the edit, and it can
//! only do so where its output depends on the function.

mod common;

use common::*;

const PROOF: &str = "\n[proof]\nruns = 5\nmax_runs = 15\nplanted_bugs = 2\n\n[ai]\nprovider = \"none\"\n";

/// `bfa scan` and `bfa go --same` on a project whose one hot function searches a list it is building.
fn edit_is_verified(p: &Project, function: &str, file: &str, run: &dyn Fn() -> String) {
    let before = tree(&p.dir);
    let expected = run();
    let scan = p.expect(&["scan"], "measured");
    let t = text(&scan);
    assert!(scan["data"]["targets"][0]["function"] == function && t.contains("built-in edit"), "{t}");
    let go = p.expect(&["go", "--same"], "verified");
    let attempt = go["attempt"].as_str().unwrap();
    assert!(!go["summary"].as_str().unwrap().contains("at V"), "no level without a replay: {}", go["summary"]);
    let t = text(&p.expect(&["context", "--attempt", attempt], "ready"));
    let evidence = format!("the calls of {function} cannot be replayed, so the evidence is what the whole program does");
    assert!(t.contains("planted bugs: 1/1 caught by the program's output and tests") && t.contains(&evidence), "{t}");
    let patch = text(&p.expect(&["diff", "--attempt", attempt], "ready"));
    assert_eq!(patch.matches("diff --git").count(), 1, "{patch}");
    assert!(patch.contains(&format!("+++ b/{file}")), "{patch}");
    p.expect(&["apply", "--attempt", attempt], "applied");
    assert_eq!(run(), expected);
    p.expect(&["undo", "--attempt", attempt], "undone");
    assert!(tree(&p.dir).get(file) == before.get(file), "undo must restore {file} exactly");
}

#[test]
fn a_javascript_module_is_edited() {
    if !prerequisites() {
        return;
    }
    if !have("node", "--version") {
        return skip("node (Node.js 18 or later) is required");
    }
    let _serial = timing();
    let p = Project::empty("edit-js");
    p.write(
        "ids.mjs",
        "export function distinct(values) {\n  const kept = [];\n  for (const value of values) {\n    if (!kept.includes(value)) kept.push(value);\n  }\n  return kept;\n}\n",
    );
    let main = "import { distinct } from \"./ids.mjs\";\n\nconst values = Array.from({ length: 90000 }, (_, i) => (i * 193) % 60013);\nconst kept = distinct(values);\n";
    p.write("main.mjs", &format!("{main}console.log(kept.length, kept[kept.length - 1]);\n"));
    p.write(
        "bfa.toml",
        &format!("[project]\nname = \"ids\"\nlanguage = \"javascript\"\n\n[[workload]]\nname = \"ids\"\nrun = [\"node\", \"main.mjs\"]\n{}", PROOF),
    );
    edit_is_verified(&p, "ids.distinct", "ids.mjs", &|| p.run("node", &["main.mjs"]));

    // The same function in a program that prints nothing of what it returns: faster, and nobody knows whether it is right.
    p.write("main.mjs", &format!("{main}console.log(\"done\");\n"));
    p.expect(&["scan"], "measured");
    let (_, go, err) = p.bfa(&["go", "--same"]);
    assert_eq!(go["outcome"], "inconclusive", "{}\n{err}", text(&go));
    let ids = attempt_ids(&go);
    let t = text(&p.expect(&["context", "--attempt", &ids[0].0], "ready"));
    assert!(t.contains("the checks noticed only 0/"), "{t}");
}

#[test]
fn a_c_program_with_its_own_build_command_is_edited() {
    if !prerequisites() {
        return;
    }
    if !have("cc", "--version") {
        return skip("a C++ compiler is required");
    }
    let _serial = timing();
    let p = Project::empty("edit-cpp");
    p.write(
        "main.cpp",
        "#include <algorithm>\n#include <cstdio>\n#include <vector>\n\nstatic int distinct(const std::vector<int> &ids) {\n    std::vector<int> seen;\n    for (int id : ids) {\n        if (std::find(seen.begin(), seen.end(), id) == seen.end()) {\n            seen.push_back(id);\n        }\n    }\n    return static_cast<int>(seen.size());\n}\n\nint main() {\n    std::vector<int> ids;\n    for (int i = 0; i < 300000; i++) ids.push_back(static_cast<int>(i * 193LL % 20011));\n    std::printf(\"%d\\n\", distinct(ids));\n}\n",
    );
    p.write(
        "bfa.toml",
        &format!(
            "[project]\nname = \"ids\"\nlanguage = \"cpp\"\n\n[[workload]]\nname = \"ids\"\nrun = [\"./app\"]\n\n[checks]\nbuild = [\"c++\", \"-O2\", \"-std=c++17\", \"main.cpp\", \"-o\", \"app\"]\n{}",
            PROOF
        ),
    );
    let run = || {
        p.run("c++", &["-O2", "-std=c++17", "main.cpp", "-o", "app"]);
        p.run("./app", &[])
    };
    edit_is_verified(&p, "main.distinct", "main.cpp", &run);
    // The profile comes from a copy built with that command.
    let scan = p.expect(&["scan"], "measured");
    assert!(scan["data"]["targets"][0]["share"].as_f64().unwrap() > 0.5, "{}", text(&scan));
}
