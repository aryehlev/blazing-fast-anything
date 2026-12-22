//! C#: `bfa go --port` on examples/csharp-kernels reaches V4, the applied port
//! runs natively (and runs the C# code for an argument outside the declared
//! domain, or with BFA_DISABLE=1), and undo restores the project.

mod common;

use common::*;
use std::collections::BTreeMap;
use std::path::Path;
use std::process::Command;

const PROBE_PROJECT: &str = r#"<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <OutputType>Exe</OutputType>
    <TargetFramework>net8.0</TargetFramework>
    <RollForward>Major</RollForward>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>disable</Nullable>
  </PropertyGroup>
  <ItemGroup>
    <ProjectReference Include="../project/csharp-kernels.csproj" />
    <RuntimeHostConfigurationOption Include="BfaNative.Directory" Value="$(MSBuildProjectDirectory)/../project/bfa_native" />
  </ItemGroup>
</Project>
"#;

const PROBE: &str = r#"using System.Reflection;
using System.Text.Json;
using BidKernels;

var xs = new double[300];
for (int i = 0; i < xs.Length; i++)
{
    xs[i] = i * 0.001;
}
int a = Kernels.ClosePairs(xs, 0.0015); // native
int b = Kernels.ClosePairs(xs, -1);     // eps outside the declared domain: the C# code runs
var runtime = typeof(Kernels).Assembly.GetType("BfaNative.Runtime");
var status = (string)runtime.GetMethod("Status", BindingFlags.Static | BindingFlags.NonPublic).Invoke(null, null);
var st = JsonDocument.Parse(status).RootElement.GetProperty("BidKernels.Kernels.ClosePairs");
string F(string k) => st.TryGetProperty(k, out var v) ? v.ToString() : "-";
Console.WriteLine($"{a} {b} {F("state")} {F("calls")} {F("fallbacks")}");
"#;

/// Every file under `dir` except build output (bin/, obj/).
fn source_tree(dir: &Path) -> BTreeMap<String, Vec<u8>> {
    tree(dir).into_iter().filter(|(k, _)| !k.split('/').any(|seg| seg == "bin" || seg == "obj")).collect()
}

fn dotnet(dir: &Path, args: &[&str], env: &[(&str, &str)]) -> String {
    let mut c = Command::new("dotnet");
    c.args(args).current_dir(dir).env("DOTNET_CLI_TELEMETRY_OPTOUT", "1").env("DOTNET_NOLOGO", "1").env("MSBUILDDISABLENODEREUSE", "1");
    for (k, v) in env {
        c.env(k, v);
    }
    let out = c.output().unwrap();
    assert!(out.status.success(), "dotnet {args:?}: {}{}", String::from_utf8_lossy(&out.stdout), String::from_utf8_lossy(&out.stderr));
    String::from_utf8_lossy(&out.stdout).to_string()
}

#[test]
fn csharp_port_is_verified_applied_and_undone() {
    if !prerequisites() {
        return;
    }
    if !have("dotnet", "--version") {
        return skip("the .NET SDK (dotnet, 8 or later) is required");
    }
    let _serial = timing();
    let p = Project::new("csharp-kernels", "csharp");
    let before = source_tree(&p.dir);
    let expected = dotnet(&p.dir, &["run", "-c", "Release"], &[]);
    assert!(expected.starts_with("checksum "), "{expected}");

    let scan = p.expect(&["scan"], "measured");
    let t = text(&scan);
    assert!(t.contains("BidKernels.Kernels.ClosePairs") && t.contains("port (exact lowering)"), "{t}");

    let (ok, go, err) = p.bfa(&["go", "--port", "--focus", "BidKernels.Kernels.ClosePairs"]);
    assert!(ok && go["outcome"] == "verified", "go --port: {}\n{}\n{err}", go["outcome"], text(&go));
    let attempt = go["attempt"].as_str().unwrap().to_string();
    assert!(go["summary"].as_str().unwrap().contains("verified at V4"), "{}", go["summary"]);

    let ctx = p.expect(&["context", "--attempt", &attempt], "ready");
    let t = text(&ctx);
    for needle in [
        "scope",
        "native build",
        "`sh bfa_native/build.sh`",
        "generated files",
        "Guard-page harness",
        "Vector lanes & tails",
        "tests",
        "replay",
        "planted bugs",
        "workload",
    ] {
        assert!(t.contains(needle), "context lacks {needle:?}:\n{t}");
    }
    assert!(t.contains("native kernel handled"), "the trial's replay ran the native kernel:\n{t}");

    let diff = p.expect(&["diff", "--attempt", &attempt], "ready");
    let patch = text(&diff);
    assert!(patch.contains("bfa_native/kernels.json") && patch.contains(r#"Runtime.Bind("BidKernels.Kernels.ClosePairs""#), "{patch}");
    for f in [
        "bfa_native/BfaNative.cs",
        "bfa_native/build.sh",
        "bfa_native/kernels/bfa_BidKernels_Kernels_ClosePairs/kernel.s",
        "bfa_native/kernels/bfa_BidKernels_Kernels_ClosePairs/glue.s",
    ] {
        assert!(patch.contains(&format!("+++ b/{f}")), "{f} missing from the patch:\n{patch}");
    }
    for c in ["kernel.c", "glue.c", "#include <", "unsafe "] {
        assert!(!patch.contains(c), "no C and no unsafe code ship ({c}):\n{patch}");
    }
    assert_eq!(source_tree(&p.dir), before, "verification must not touch the project");

    p.expect(&["apply", "--attempt", &attempt], "applied");
    dotnet(&p.dir, &["build", "-c", "Release", "-nodeReuse:false", "-p:UseSharedCompilation=false"], &[]);
    let built = Command::new("sh").args(["bfa_native/build.sh"]).current_dir(&p.dir).output().unwrap();
    assert!(built.status.success(), "build.sh: {}", String::from_utf8_lossy(&built.stderr));
    assert_eq!(dotnet(&p.dir, &["run", "-c", "Release"], &[]), expected, "installed port changed the workload's output");
    assert!(dotnet(&p.dir, &["run", "--project", "test", "-c", "Release"], &[]).contains("ok"));

    // Native, then the C# code for an eps outside [kernel.domain.eps]; with
    // BFA_DISABLE=1 the C# code for both. The probe is a project next to the
    // example (inside it, the example's project would compile it too).
    let probe_dir = p.root.join("probe");
    std::fs::create_dir_all(&probe_dir).unwrap();
    std::fs::write(probe_dir.join("probe.csproj"), PROBE_PROJECT).unwrap();
    std::fs::write(probe_dir.join("Probe.cs"), PROBE).unwrap();
    let native = dotnet(&probe_dir, &["run", "-c", "Release"], &[]).trim().to_string();
    let disabled = dotnet(&probe_dir, &["run", "-c", "Release"], &[("BFA_DISABLE", "1")]).trim().to_string();
    std::fs::remove_dir_all(&probe_dir).unwrap();
    assert_eq!(native, "299 0 native 2 1");
    assert_eq!(disabled, "299 0 disabled (BFA_DISABLE=1) - -");

    p.an_edited_function_runs_its_own_code(["Kernels.cs", "int ClosePairs(", "n = 0", "n = 1000"], &expected, |own| {
        dotnet(&p.dir, &["run", "-c", "Release"], if own { &[("BFA_DISABLE", "1")] } else { &[] })
    });

    p.expect(&["undo", "--attempt", &attempt], "undone");
    assert_eq!(source_tree(&p.dir), before, "undo must restore the project exactly");
}
