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

/// The copies a program is measured and verified in have its installed packages, and what `[project] needs` names.
#[test]
fn a_program_with_packages_and_ignored_data_is_edited() {
    if !prerequisites() {
        return;
    }
    if !have("node", "--version") {
        return skip("node (Node.js 18 or later) is required");
    }
    let _serial = timing();
    let p = Project::empty("edit-packages");
    p.run("git", &["init", "-q"]);
    p.write(".gitignore", "node_modules/\ndata/\n");
    p.write("package.json", "{\"name\": \"ids\", \"private\": true}\n");
    // A package that finds the program by where it is itself, as some do.
    p.write("node_modules/find-app/package.json", "{\"name\": \"find-app\", \"version\": \"1.0.0\"}\n");
    p.write("node_modules/find-app/index.js", "module.exports = require(\"path\").resolve(__dirname, \"..\", \"..\");\n");
    p.write("data/count.txt", "45000\n");
    p.write(
        "ids.mjs",
        "export function distinct(values) {\n  const kept = [];\n  for (const value of values) {\n    if (!kept.includes(value)) kept.push(value);\n  }\n  return kept;\n}\n",
    );
    p.write(
        "main.mjs",
        "import app from \"find-app\";\nimport { readFileSync } from \"fs\";\n\nconst { distinct } = await import(`${app}/ids.mjs`);\nconst count = Number(readFileSync(`${app}/data/count.txt`, \"utf8\"));\nconst kept = distinct(Array.from({ length: count }, (_, i) => (i * 193) % 60013));\nconsole.log(kept.length, kept[kept.length - 1]);\n",
    );
    let config = |needs: &str| {
        let run = "[[workload]]\nname = \"ids\"\nrun = [\"node\", \"main.mjs\"]\n";
        p.write("bfa.toml", &format!("[project]\nname = \"ids\"\nlanguage = \"javascript\"\n{needs}\n{run}{PROOF}"));
    };
    config("");
    let (ok, scan, _) = p.bfa(&["scan"]);
    let said = scan["summary"].as_str().unwrap();
    assert!(!ok && said.contains("Not in the snapshot: data (") && said.contains("name them in `[project] needs`"), "{said}");
    config("needs = [\"data\"]\n");
    let before = tree(&p.dir.join("node_modules"));
    edit_is_verified(&p, "ids.distinct", "ids.mjs", &|| p.run("node", &["main.mjs"]));
    assert!(tree(&p.dir.join("node_modules")) == before);

    // Only the last three sessions keep their copies; an older one makes its own again when it needs it.
    let state = std::fs::read_dir(p.home.join("v1")).unwrap().next().unwrap().unwrap().path().join("sessions");
    let copies = || {
        let mut ids: Vec<_> = std::fs::read_dir(&state).unwrap().map(|e| e.unwrap().file_name().to_string_lossy().to_string()).collect();
        ids.sort();
        ids.into_iter().map(|id| (state.join(&id).join("lab").exists(), id)).collect::<Vec<_>>()
    };
    for _ in 0..3 {
        p.expect(&["scan", "--quick"], "measured");
    }
    let now = copies();
    assert_eq!(now.iter().map(|(has, _)| *has).collect::<Vec<_>>(), [false, false, true, true, true], "{now:?}");
    let first = &now[1].1;
    let t = text(&p.expect(&["context", "--session", first, "--focus", "ids.distinct", "--details"], "ready"));
    assert!(t.contains("kept.includes(value)") && copies()[1].0, "{t}");
}

#[test]
fn a_cpp_program_with_its_own_build_command_is_edited() {
    if !prerequisites() {
        return;
    }
    if !have("c++", "--version") {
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

/// What an edit can gain is part of what the command takes, and a command can take longer to start a program than the
/// program runs.
#[test]
fn a_slow_start_limits_the_estimate() {
    if !prerequisites() {
        return;
    }
    let _serial = timing();
    let p = Project::empty("slow-start");
    p.write(
        "ids.py",
        "def distinct(values):\n    kept = []\n    for value in values:\n        if value not in kept:\n            kept.append(value)\n    return kept\n",
    );
    p.write("main.py", "from ids import distinct\n\nprint(len(distinct([(i * 193) % 6007 for i in range(20000)])))\n");
    p.write("python3", "#!/bin/sh\nsleep 3\nexec python3 \"$@\"\n");
    std::fs::set_permissions(p.dir.join("python3"), std::os::unix::fs::PermissionsExt::from_mode(0o755)).unwrap();
    let config =
        |run: &str| format!("[project]\nname = \"ids\"\nlanguage = \"python\"\n\n[[workload]]\nname = \"ids\"\nrun = [\"{run}\", \"main.py\"]\n{PROOF}");
    let scan = |run: &str| {
        p.write("bfa.toml", &config(run));
        let scan = p.expect(&["scan"], "measured");
        let most = p.expect(&["plan"], "planned")["data"]["items"][0]["est_max"].as_f64().unwrap();
        (scan["data"]["baselines"][0]["own_s"].as_f64(), most, text(&scan))
    };
    let (own, most, t) = scan("python3");
    assert!(own.is_none() && most > 2.0 && !t.contains("starting or building"), "{most} {t}");
    let (own, most, t) = scan("./python3");
    assert!(own.is_some() && most < 2.0 && t.contains("starting or building it, which no edit makes faster"), "{most} {t}");
}

/// Where BFA can do nothing itself, a scan says where the time goes, and offers a workspace for an edit by hand.
#[test]
fn a_scan_without_targets_shows_the_profile() {
    if !prerequisites() {
        return;
    }
    let p = Project::empty("no-target");
    p.write(
        "main.py",
        "class Report:\n    def __init__(self, rows):\n        self.rows = rows\n\n    def width(self):\n        n = 0\n        for row in self.rows:\n            n += len(str(row))\n        return n\n\n\nprint(Report(range(600000)).width())\n",
    );
    p.write(
        "bfa.toml",
        &format!("[project]\nname = \"report\"\nlanguage = \"python\"\n\n[[workload]]\nname = \"report\"\nrun = [\"python3\", \"main.py\"]\n{PROOF}"),
    );
    let scan = p.expect(&["scan"], "measured");
    let (t, hot) = (text(&scan), &scan["data"]["hottest"][0]);
    assert!(scan["data"]["targets"].as_array().unwrap().is_empty() && t.contains("where the time goes") && t.contains("main.py:5"), "{t}");
    assert!(hot["file"] == "main.py" && hot["line"] == 5 && hot["share"].as_f64().unwrap() > 0.5, "{hot}");
    let (_, go, err) = p.bfa(&["go"]);
    assert_eq!(go["outcome"], "needs-input", "{}\n{err}", text(&go));
    let argv: Vec<&str> = go["actions"].as_array().unwrap().iter().find(|a| a["tool"] == "bfa_prepare").unwrap()["argv"]
        .as_array()
        .unwrap()
        .iter()
        .skip(1)
        .map(|a| a.as_str().unwrap())
        .collect();
    let made = p.expect(&argv, "needs-edit");
    assert!(text(&made).contains("width"), "{}", text(&made));
}
