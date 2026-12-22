// BFA runner for C#: runs the project's code for BFA's C# adapter
// (bfa_adapter.py). Test scaffolding: never part of a port.
//
// The protocol is in adapters/common/bfa_host.py: JSON lines on the file
// descriptors named by BFA_RUNNER_FDS; whatever user code prints goes to the
// adapter's stderr. The adapter enforces timeouts by killing this process.
//
// The project is compiled here, in memory, with the C# compiler of the
// installed .NET SDK (Roslyn, referenced from the SDK directory), from the
// exact inputs MSBuild evaluates for the project (the adapter runs MSBuild
// and passes them in BFA_CS_PROJECT): its Compile items, implicit usings,
// language version, preprocessor symbols and checked/unchecked arithmetic.
// The same compilation gives the front-end its typed operation trees
// (`parse`), runs the workload with timing probes (`profile`) or argument
// probes (`capture`) inserted, and builds the variants planted bugs need.
// Functions are called through small shims that the adapter generates; a
// native shim declares the kernel library exactly as a port's hook does.

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Numerics;
using System.Reflection;
using System.Runtime.CompilerServices;
using System.Runtime.InteropServices;
using System.Runtime.Loader;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;
using Microsoft.CodeAnalysis.CSharp.Syntax;
using Microsoft.CodeAnalysis.Operations;
using Microsoft.Win32.SafeHandles;

namespace BfaRunner
{
    public sealed class RunnerError : Exception
    {
        public RunnerError(string m) : base(m) { }
    }

    /// An argument the C# parameter cannot hold (both sides see the same error).
    public sealed class BfaArgumentRange : Exception
    {
        public BfaArgumentRange(string m) : base(m) { }
    }

    // ------------------------------------------------------------------ values
    public static class Codec
    {
        const long Exact = 1L << 53;

        public static object Dec(JsonNode j, Type t)
        {
            if (j == null)
            {
                if (t.IsValueType) throw new BfaArgumentRange("null for " + t.Name);
                return null;
            }
            if (t == typeof(object)) return DecAny(j);
            if (t.IsArray)
            {
                var et = t.GetElementType();
                if (j is JsonObject bo && (bo.ContainsKey("b") || bo.ContainsKey("ba")) && (et == typeof(byte) || et == typeof(sbyte)))
                {
                    var bytes = Convert.FromHexString((string)(bo["b"] ?? bo["ba"]));
                    if (et == typeof(byte)) return bytes;
                    return bytes.Select(b => unchecked((sbyte)b)).ToArray();
                }
                if (j is not JsonArray ja) throw new BfaArgumentRange("not an array for " + t.Name);
                var arr = Array.CreateInstance(et, ja.Count);
                for (int i = 0; i < ja.Count; i++) arr.SetValue(Dec(ja[i], et), i);
                return arr;
            }
            if (t == typeof(double) || t == typeof(float))
            {
                double d;
                if (j is JsonObject fo && fo.ContainsKey("f"))
                    d = BitConverter.Int64BitsToDouble(unchecked((long)ulong.Parse((string)fo["f"], NumberStyles.HexNumber)));
                else if (j is JsonValue v && v.TryGetValue(out long l) && Math.Abs(l) <= Exact) d = l;
                else throw new BfaArgumentRange("not a float for " + t.Name);
                if (t == typeof(float))
                {
                    float f = (float)d;
                    if ((double)f != d && !double.IsNaN(d)) throw new BfaArgumentRange("not a float32");
                    return f;
                }
                return d;
            }
            if (t == typeof(bool))
            {
                if (j is JsonValue bv && bv.TryGetValue(out bool b)) return b;
                throw new BfaArgumentRange("not a bool");
            }
            if (t == typeof(string))
            {
                if (j is JsonValue sv && sv.TryGetValue(out string s)) return s;
                throw new BfaArgumentRange("not a string");
            }
            if (t == typeof(char))
            {
                if (j is JsonValue sv && sv.TryGetValue(out string s) && s.Length == 1) return s[0];
                throw new BfaArgumentRange("not a char");
            }
            if (IsInteger(t))
            {
                BigInteger bi = Integer(j);
                var (lo, hi) = Range(t);
                if (bi < lo || bi > hi) throw new BfaArgumentRange($"{bi} does not fit in {t.Name}");
                if (t == typeof(ulong)) return (ulong)bi;
                long x = (long)bi;
                return Convert.ChangeType(x, t, CultureInfo.InvariantCulture);
            }
            throw new BfaArgumentRange("cannot decode a " + t.FullName);
        }

        public static BigInteger Integer(JsonNode j)
        {
            if (j is JsonObject io && io.ContainsKey("i")) return BigInteger.Parse((string)io["i"], CultureInfo.InvariantCulture);
            if (j is JsonValue v)
            {
                if (v.TryGetValue(out long l)) return l;
                if (v.TryGetValue(out ulong u)) return u;
                if (v.TryGetValue(out double d) && d == Math.Floor(d) && Math.Abs(d) <= Exact) return new BigInteger(d);
            }
            throw new BfaArgumentRange("not an integer");
        }

        public static bool IsInteger(Type t) =>
            t == typeof(long) || t == typeof(int) || t == typeof(short) || t == typeof(sbyte) ||
            t == typeof(ulong) || t == typeof(uint) || t == typeof(ushort) || t == typeof(byte);

        static (BigInteger, BigInteger) Range(Type t)
        {
            if (t == typeof(long)) return (long.MinValue, long.MaxValue);
            if (t == typeof(int)) return (int.MinValue, int.MaxValue);
            if (t == typeof(short)) return (short.MinValue, short.MaxValue);
            if (t == typeof(sbyte)) return (sbyte.MinValue, sbyte.MaxValue);
            if (t == typeof(ulong)) return (ulong.MinValue, ulong.MaxValue);
            if (t == typeof(uint)) return (uint.MinValue, uint.MaxValue);
            if (t == typeof(ushort)) return (ushort.MinValue, ushort.MaxValue);
            return (byte.MinValue, byte.MaxValue);
        }

        static object DecAny(JsonNode j)
        {
            switch (j)
            {
                case JsonArray a: return a.Select(DecAny).ToArray();
                case JsonObject o when o.ContainsKey("f"): return Dec(j, typeof(double));
                case JsonObject o when o.ContainsKey("i"): return (long)Integer(j);
                case JsonObject o when o.ContainsKey("b"): return Convert.FromHexString((string)o["b"]);
                case JsonValue v when v.TryGetValue(out bool b): return b;
                case JsonValue v when v.TryGetValue(out long l): return l;
                case JsonValue v when v.TryGetValue(out string s): return s;
            }
            throw new BfaArgumentRange("cannot decode " + j.ToJsonString());
        }

        public static JsonNode Enc(object v, int depth = 0)
        {
            switch (v)
            {
                case null: return null;
                case bool b: return JsonValue.Create(b);
                case double d: return F(d);
                case float f: return F(f);
                case long l: return Int(l);
                case int i: return JsonValue.Create(i);
                case short s: return JsonValue.Create(s);
                case sbyte sb: return JsonValue.Create(sb);
                case byte by: return JsonValue.Create(by);
                case ushort us: return JsonValue.Create(us);
                case uint ui: return JsonValue.Create(ui);
                case ulong ul: return ul <= (ulong)Exact ? JsonValue.Create(ul) : new JsonObject { ["i"] = ul.ToString(CultureInfo.InvariantCulture) };
                case char c: return JsonValue.Create(c.ToString());
                case string str: return JsonValue.Create(str);
                case byte[] bytes: return new JsonObject { ["b"] = Convert.ToHexString(bytes).ToLowerInvariant() };
            }
            if (depth > 64) return new JsonObject { ["r"] = "...", ["ty"] = v.GetType().FullName };
            if (v is Array arr && arr.Rank == 1)
            {
                var ja = new JsonArray();
                foreach (var x in arr) ja.Add(Enc(x, depth + 1));
                return ja;
            }
            string r;
            try { r = v.ToString(); } catch (Exception) { r = "?"; }
            return new JsonObject { ["r"] = r.Length > 200 ? r.Substring(0, 200) : r, ["ty"] = v.GetType().FullName };
        }

        static JsonNode F(double d) =>
            new JsonObject { ["f"] = unchecked((ulong)BitConverter.DoubleToInt64Bits(d)).ToString("x16") };

        static JsonNode Int(long l) =>
            Math.Abs((double)l) <= Exact && l != long.MinValue ? JsonValue.Create(l) : new JsonObject { ["i"] = l.ToString(CultureInfo.InvariantCulture) };

        public static bool Replayable(JsonNode j)
        {
            if (j is JsonArray a) return a.All(Replayable);
            if (j is JsonObject o) return !o.ContainsKey("r");
            return true;
        }

        public static long Size(object v, long cap)
        {
            if (v is byte[] b) return 1 + b.Length / 8;
            if (v is string s) return 1 + s.Length / 8;
            if (v is Array a)
            {
                if (a.GetType().GetElementType().IsPrimitive) return 1 + a.Length;
                long n = 1;
                foreach (var x in a)
                {
                    n += Size(x, cap);
                    if (n > cap) break;
                }
                return n;
            }
            return 1;
        }

        // Whether Enc(v) would contain no {"r": ...} placeholder, without encoding it.
        public static bool Replayable(object v, int depth = 0)
        {
            switch (v)
            {
                case null: case bool _: case double _: case float _: case long _: case int _: case short _:
                case sbyte _: case byte _: case ushort _: case uint _: case ulong _: case char _: case string _: case byte[] _:
                    return true;
            }
            if (depth > 64 || !(v is Array a) || a.Rank != 1) return false;
            var et = a.GetType().GetElementType();
            if (et.IsPrimitive && et != typeof(IntPtr) && et != typeof(UIntPtr)) return true;
            foreach (var x in a)
                if (!Replayable(x, depth + 1)) return false;
            return true;
        }

        // A 128-bit fingerprint of argument values (for counting distinct calls without keeping them).
        public sealed class Fingerprint
        {
            ulong a = 0x243F6A8885A308D3UL, b = 0x13198A2E03707344UL;

            public void Add(ulong x)
            {
                a = BitOperations.RotateLeft((a ^ x) * 0x9E3779B97F4A7C15UL, 31);
                b = BitOperations.RotateLeft((b + x) * 0xC2B2AE3D27D4EB4FUL, 27) ^ a;
            }

            public (ulong, ulong) Value => (a, b);

            void AddWords(ReadOnlySpan<ulong> words)
            {
                ulong x0 = a, x1 = b;
                foreach (var x in words)
                {
                    x0 = BitOperations.RotateLeft((x0 ^ x) * 0x9E3779B97F4A7C15UL, 31);
                    x1 = BitOperations.RotateLeft((x1 + x) * 0xC2B2AE3D27D4EB4FUL, 27) ^ x0;
                }
                a = x0;
                b = x1;
            }

            public void Add(object v)
            {
                switch (v)
                {
                    case null: Add(1UL); return;
                    case bool x: Add(x ? 3UL : 2UL); return;
                    case double x: Add(4UL); Add((ulong)BitConverter.DoubleToInt64Bits(x)); return;
                    case float x: Add(5UL); Add((ulong)BitConverter.SingleToInt32Bits(x)); return;
                    case string x: Add(6UL); Add((ulong)x.Length); foreach (var c in x) Add(c); return;
                    case double[] x: Add(7UL); Add((ulong)x.Length); AddWords(MemoryMarshal.Cast<double, ulong>(x)); return;
                    case long[] x: Add(8UL); Add((ulong)x.Length); AddWords(MemoryMarshal.Cast<long, ulong>(x)); return;
                    case int[] x: Add(9UL); Add((ulong)x.Length); foreach (var w in x) Add((ulong)(uint)w); return;
                    case byte[] x: Add(10UL); Add((ulong)x.Length); foreach (var w in x) Add(w); return;
                    case Array x:
                        Add(11UL); Add((ulong)x.Length);
                        foreach (var e in x) Add(e);
                        return;
                }
                Add(12UL);
                Add(Convert.ToString(v, CultureInfo.InvariantCulture) ?? "");
            }
        }

        public static object Copy(object v) => v is Array a ? a.Clone() : v;

        public static object DeepCopy(object v)
        {
            if (!(v is Array a)) return v;
            var c = (Array)a.Clone();
            if (!a.GetType().GetElementType().IsPrimitive)
                for (int i = 0; i < c.Length; i++) c.SetValue(DeepCopy(c.GetValue(i)), i);
            return c;
        }
    }

    // ------------------------------------------------------------------ the project
    public sealed class ProjectInfo
    {
        public string Csproj, Dir, AssemblyName, OutputType, LangVersion, Nullable, State;
        public List<string> Defines = new List<string>(), Compile = new List<string>(), References = new List<string>();
        public List<(string Name, string Alias, bool Static)> Usings = new List<(string, string, bool)>();
        public bool Unsafe, Checked, Optimize;

        public static ProjectInfo Load(string path)
        {
            var j = JsonNode.Parse(File.ReadAllText(path));
            var p = new ProjectInfo
            {
                Csproj = (string)j["csproj"],
                Dir = (string)j["dir"],
                AssemblyName = (string)j["assembly"] ?? "project",
                OutputType = (string)j["output"] ?? "Library",
                LangVersion = (string)j["lang"] ?? "",
                Nullable = (string)j["nullable"] ?? "",
                State = (string)j["state"],
                Unsafe = (bool?)j["unsafe"] ?? false,
                Checked = (bool?)j["checked"] ?? false,
                Optimize = (bool?)j["optimize"] ?? true,
            };
            foreach (var d in j["defines"].AsArray()) p.Defines.Add((string)d);
            foreach (var d in j["compile"].AsArray()) p.Compile.Add((string)d);
            foreach (var d in (j["references"] as JsonArray) ?? new JsonArray()) p.References.Add((string)d);
            foreach (var u in j["usings"].AsArray())
                p.Usings.Add(((string)u["name"], (string)u["alias"] ?? "", (bool?)u["static"] ?? false));
            return p;
        }
    }

    public sealed class Build
    {
        public Assembly Assembly;
        public string Key;
    }

    public static class Compiler
    {
        static List<MetadataReference> frameworkRefs;
        static readonly Dictionary<string, Build> builds = new Dictionary<string, Build>();
        static readonly Dictionary<string, Assembly> shims = new Dictionary<string, Assembly>();
        public static ProjectInfo Project;

        public static List<MetadataReference> Framework()
        {
            if (frameworkRefs != null) return frameworkRefs;
            var dir = Path.GetDirectoryName(typeof(object).Assembly.Location);
            var tpa = ((string)AppContext.GetData("TRUSTED_PLATFORM_ASSEMBLIES") ?? "").Split(Path.PathSeparator);
            frameworkRefs = tpa.Where(p => p.Length > 0 && Path.GetDirectoryName(p) == dir && p.EndsWith(".dll"))
                .Select(p => (MetadataReference)MetadataReference.CreateFromFile(p)).ToList();
            return frameworkRefs;
        }

        public static CSharpParseOptions ParseOptions()
        {
            var p = Project;
            LanguageVersion lv = LanguageVersion.Default;
            if (!string.IsNullOrEmpty(p.LangVersion) && !LanguageVersionFacts.TryParse(p.LangVersion, out lv))
                lv = LanguageVersion.Latest;
            return new CSharpParseOptions(lv, DocumentationMode.None, SourceCodeKind.Regular, p.Defines);
        }

        public static string GlobalUsings()
        {
            var sb = new StringBuilder("// <auto-generated/>\n");
            foreach (var (name, alias, stat) in Project.Usings)
            {
                if (alias.Length > 0) sb.Append($"global using {alias} = global::{name};\n");
                else if (stat) sb.Append($"global using static global::{name};\n");
                else sb.Append($"global using global::{name};\n");
            }
            return sb.ToString();
        }

        static readonly Regex Hooks = new Regex(@"^[^\n]*--- bfa:native.*?--- end bfa:native ---[^\n]*",
            RegexOptions.Multiline | RegexOptions.Singleline);

        /// A file's text with its bfa:native blocks turned to spaces: a ported file as it was, the rest in its place.
        public static string Plain(string text) => Hooks.Replace(text, m => Regex.Replace(m.Value, @"[^\r\n]", " "));

        /// The project's sources (`plain`: without their bfa:native blocks), some of them replaced.
        public static List<SyntaxTree> Trees(Dictionary<string, string> replace = null, bool plain = false)
        {
            var po = ParseOptions();
            var trees = new List<SyntaxTree>();
            foreach (var f in Project.Compile)
            {
                string text = replace != null && replace.TryGetValue(f, out var r) ? r
                    : plain ? Plain(File.ReadAllText(f)) : File.ReadAllText(f);
                trees.Add(CSharpSyntaxTree.ParseText(text, po, f, Encoding.UTF8));
            }
            if (Project.Usings.Count > 0)
                trees.Add(CSharpSyntaxTree.ParseText(GlobalUsings(), po, Path.Combine(Project.State, "BfaGlobalUsings.g.cs"), Encoding.UTF8));
            return trees;
        }

        /// `style`: the compiler flags that decide how IL is emitted (the default: the project's in Release).
        public static CSharpCompilation Compilation(List<SyntaxTree> trees, bool withProbe = false, string style = null)
        {
            var p = Project;
            var kind = p.OutputType.Equals("Exe", StringComparison.OrdinalIgnoreCase) ? OutputKind.ConsoleApplication
                : p.OutputType.Equals("WinExe", StringComparison.OrdinalIgnoreCase) ? OutputKind.WindowsApplication
                : OutputKind.DynamicallyLinkedLibrary;
            var nullable = p.Nullable.ToLowerInvariant() switch
            {
                "enable" => NullableContextOptions.Enable,
                "warnings" => NullableContextOptions.Warnings,
                "annotations" => NullableContextOptions.Annotations,
                _ => NullableContextOptions.Disable,
            };
            var flags = (style ?? (p.Optimize ? "/optimize+" : "/optimize-")).Split(' ');
            var opts = CSharpCommandLineParser.Default.Parse(flags, p.State, null).CompilationOptions.WithOutputKind(kind)
                .WithOverflowChecks(p.Checked).WithAllowUnsafe(p.Unsafe).WithNullableContextOptions(nullable)
                .WithDeterministic(true).WithConcurrentBuild(false);
            var refs = new List<MetadataReference>(Framework());
            foreach (var r in p.References) refs.Add(MetadataReference.CreateFromFile(r));
            if (withProbe) refs.Add(MetadataReference.CreateFromFile(typeof(Probe).Assembly.Location));
            return CSharpCompilation.Create(p.AssemblyName, trees, refs, opts);
        }

        static string Hash(IEnumerable<string> parts)
        {
            using var h = SHA256.Create();
            var sb = new StringBuilder();
            foreach (var s in parts) sb.Append(s.Length).Append(':').Append(s).Append('\n');
            return Convert.ToHexString(h.ComputeHash(Encoding.UTF8.GetBytes(sb.ToString()))).Substring(0, 24).ToLowerInvariant();
        }

        /// The project compiled (or a variant: sources replaced, probes inserted), loaded in its own context.
        public static Build Get(string label, Func<List<SyntaxTree>> make, bool withProbe = false)
        {
            var trees = make();
            var key = Hash(new[] { label, withProbe ? "probe" : "", Project.OutputType, Project.LangVersion, string.Join(";", Project.Defines),
                Project.Checked.ToString(), Project.Unsafe.ToString(), Project.Optimize.ToString(), Project.Nullable,
                string.Join(";", Project.References), RuntimeInformation.FrameworkDescription }
                .Concat(trees.Select(t => t.FilePath + "\n" + t.GetText().ToString())));
            if (builds.TryGetValue(key, out var hit)) return hit;
            var cacheDir = Path.Combine(Project.State, "asm");
            Directory.CreateDirectory(cacheDir);
            var cached = Path.Combine(cacheDir, key + ".dll");
            byte[] image;
            if (File.Exists(cached)) image = File.ReadAllBytes(cached);
            else
            {
                image = Emit(Compilation(trees, withProbe));
                var tmp = cached + ".tmp" + Environment.ProcessId;
                File.WriteAllBytes(tmp, image);
                File.Move(tmp, cached, true);
            }
            var b = new Build { Assembly = Load(image, label + "-" + key), Key = key };
            builds[key] = b;
            return b;
        }

        public static byte[] Emit(CSharpCompilation comp)
        {
            using var ms = new MemoryStream();
            var res = comp.Emit(ms);
            if (!res.Success)
            {
                var errs = res.Diagnostics.Where(d => d.Severity == DiagnosticSeverity.Error).Take(5).Select(d => d.ToString());
                throw new RunnerError("the project does not compile: " + string.Join("; ", errs));
            }
            return ms.ToArray();
        }

        public static Assembly Load(byte[] image, string label) => new ProjectContext(label).LoadFromStream(new MemoryStream(image));

        public static Build Current() => Get("current", () => Trees());

        public static Assembly Shim(string source)
        {
            var key = Hash(new[] { source });
            if (shims.TryGetValue(key, out var hit)) return hit;
            var tree = CSharpSyntaxTree.ParseText(source, new CSharpParseOptions(LanguageVersion.Latest), "bfa_shim.cs", Encoding.UTF8);
            var comp = CSharpCompilation.Create("bfa_shim_" + key, new[] { tree }, Framework(),
                new CSharpCompilationOptions(OutputKind.DynamicallyLinkedLibrary, optimizationLevel: OptimizationLevel.Release));
            using var ms = new MemoryStream();
            var res = comp.Emit(ms);
            if (!res.Success)
                throw new RunnerError("shim: " + string.Join("; ", res.Diagnostics.Where(d => d.Severity == DiagnosticSeverity.Error).Take(5)));
            ms.Position = 0;
            var asm = AssemblyLoadContext.Default.LoadFromStream(ms);
            shims[key] = asm;
            return asm;
        }
    }

    /// One load context per compiled variant; the project's references resolve by name.
    sealed class ProjectContext : AssemblyLoadContext
    {
        public ProjectContext(string name) : base(name) { }

        protected override Assembly Load(AssemblyName name)
        {
            foreach (var r in Compiler.Project.References)
                if (string.Equals(Path.GetFileNameWithoutExtension(r), name.Name, StringComparison.OrdinalIgnoreCase) && File.Exists(r))
                    return LoadFromAssemblyPath(r);
            return null;
        }
    }

    // ------------------------------------------------------------------ ids and the typed tree
    public static class Ids
    {
        public static IEnumerable<SyntaxNode> Containers(SyntaxNode n)
        {
            var list = new List<SyntaxNode>();
            for (var p = n.Parent; p != null; p = p.Parent)
                if (p is BaseNamespaceDeclarationSyntax || p is TypeDeclarationSyntax) list.Add(p);
            list.Reverse();
            return list;
        }

        /// `Ns.Outer.Inner.Method`, with `(T1,T2)` when the name is overloaded in its type.
        public static string Of(MethodDeclarationSyntax m)
        {
            var parts = new List<string>();
            foreach (var c in Containers(m))
            {
                if (c is BaseNamespaceDeclarationSyntax ns) parts.Add(ns.Name.ToString().Replace(" ", ""));
                else if (c is TypeDeclarationSyntax t) parts.Add(t.Identifier.Text);
            }
            var cu = m.SyntaxTree.GetCompilationUnitRoot();
            parts.Add(m.Identifier.Text);
            var id = string.Join(".", parts);
            if (m.Parent is TypeDeclarationSyntax owner &&
                owner.Members.OfType<MethodDeclarationSyntax>().Count(x => x.Identifier.Text == m.Identifier.Text) > 1)
                id += "(" + string.Join(",", m.ParameterList.Parameters.Select(p => (p.Type?.ToString() ?? "?").Replace(" ", ""))) + ")";
            return id;
        }

        /// The reflection name of the method's type: `Ns.Outer+Inner`.
        public static string ClrType(MethodDeclarationSyntax m)
        {
            string ns = "";
            var types = new List<string>();
            foreach (var c in Containers(m))
            {
                if (c is BaseNamespaceDeclarationSyntax n) ns = ns.Length == 0 ? n.Name.ToString().Replace(" ", "") : ns + "." + n.Name.ToString().Replace(" ", "");
                else if (c is TypeDeclarationSyntax t)
                    types.Add(t.Identifier.Text + (t.TypeParameterList != null ? "`" + t.TypeParameterList.Parameters.Count : ""));
            }
            var tn = string.Join("+", types);
            return ns.Length == 0 ? tn : ns + "." + tn;
        }

        public static int Line(SyntaxNode n) => n.GetLocation().GetLineSpan().StartLinePosition.Line + 1;
        public static int Line(SyntaxToken t) => t.GetLocation().GetLineSpan().StartLinePosition.Line + 1;
    }

    public sealed class Dumper
    {
        readonly SemanticModel model;
        readonly Dictionary<ILocalSymbol, int> locals = new Dictionary<ILocalSymbol, int>(SymbolEqualityComparer.Default);
        readonly Dictionary<ILabelSymbol, int> labels = new Dictionary<ILabelSymbol, int>(SymbolEqualityComparer.Default);

        public Dumper(SemanticModel model) { this.model = model; }

        public static string TypeName(ITypeSymbol t)
        {
            if (t == null) return null;
            if (t is IArrayTypeSymbol a)
                return TypeName(a.ElementType) + (a.Rank == 1 && a.IsSZArray ? "[]" : "[" + new string(',', a.Rank - 1) + "]");
            switch (t.SpecialType)
            {
                case SpecialType.System_Boolean: return "bool";
                case SpecialType.System_Byte: return "byte";
                case SpecialType.System_SByte: return "sbyte";
                case SpecialType.System_Int16: return "short";
                case SpecialType.System_UInt16: return "ushort";
                case SpecialType.System_Int32: return "int";
                case SpecialType.System_UInt32: return "uint";
                case SpecialType.System_Int64: return "long";
                case SpecialType.System_UInt64: return "ulong";
                case SpecialType.System_Single: return "float";
                case SpecialType.System_Double: return "double";
                case SpecialType.System_Decimal: return "decimal";
                case SpecialType.System_Char: return "char";
                case SpecialType.System_String: return "string";
                case SpecialType.System_Object: return "object";
                case SpecialType.System_Void: return "void";
                case SpecialType.System_IntPtr: return "nint";
                case SpecialType.System_UIntPtr: return "nuint";
            }
            return t.ToDisplayString(SymbolDisplayFormat.FullyQualifiedFormat);
        }

        static JsonNode Const(object v)
        {
            switch (v)
            {
                case null: return new JsonObject { ["null"] = true };
                case bool b: return JsonValue.Create(b);
                case double d: return new JsonObject { ["f"] = unchecked((ulong)BitConverter.DoubleToInt64Bits(d)).ToString("x16") };
                case float f: return new JsonObject { ["f32"] = unchecked((ulong)BitConverter.DoubleToInt64Bits(f)).ToString("x16") };
                case string s: return new JsonObject { ["s"] = s };
                case char c: return new JsonObject { ["ch"] = (int)c };
                case decimal m: return new JsonObject { ["dec"] = m.ToString(CultureInfo.InvariantCulture) };
                case ulong ul: return new JsonObject { ["i"] = ul.ToString(CultureInfo.InvariantCulture) };
                case long l: return new JsonObject { ["i"] = l.ToString(CultureInfo.InvariantCulture) };
                case int i: return new JsonObject { ["i"] = i.ToString(CultureInfo.InvariantCulture) };
                case uint ui: return new JsonObject { ["i"] = ui.ToString(CultureInfo.InvariantCulture) };
                case short sh: return new JsonObject { ["i"] = sh.ToString(CultureInfo.InvariantCulture) };
                case ushort us: return new JsonObject { ["i"] = us.ToString(CultureInfo.InvariantCulture) };
                case byte by: return new JsonObject { ["i"] = by.ToString(CultureInfo.InvariantCulture) };
                case sbyte sb: return new JsonObject { ["i"] = sb.ToString(CultureInfo.InvariantCulture) };
            }
            return new JsonObject { ["other"] = v.ToString() };
        }

        int Local(ILocalSymbol l)
        {
            if (!locals.TryGetValue(l, out var id)) { id = locals.Count + 1; locals[l] = id; }
            return id;
        }

        int Label(ILabelSymbol l)
        {
            if (l == null) return 0;
            if (!labels.TryGetValue(l, out var id)) { id = labels.Count + 1; labels[l] = id; }
            return id;
        }

        static JsonObject Conv(CommonConversion c) => new JsonObject
        {
            ["identity"] = c.IsIdentity, ["numeric"] = c.IsNumeric, ["implicit"] = c.IsImplicit,
            ["user"] = c.IsUserDefined, ["exists"] = c.Exists,
        };

        JsonArray All(IEnumerable<IOperation> ops)
        {
            var a = new JsonArray();
            foreach (var o in ops) a.Add(Op(o));
            return a;
        }

        /// Two kinds have two names each, and which one ToString gives differs between .NET versions.
        static string Name(OperationKind k) => k switch
        {
            OperationKind.Binary => "Binary",
            OperationKind.Unary => "Unary",
            _ => k.ToString(),
        };

        public JsonNode Op(IOperation op)
        {
            if (op == null) return null;
            var j = new JsonObject { ["k"] = Name(op.Kind), ["line"] = Ids.Line(op.Syntax) };
            if (op.Type != null) j["t"] = TypeName(op.Type);
            if (op.ConstantValue.HasValue) j["c"] = Const(op.ConstantValue.Value);
            if (op.IsImplicit) j["implicit"] = true;
            switch (op)
            {
                case IBlockOperation b:
                    j["ops"] = All(b.Operations);
                    break;
                case IVariableDeclarationGroupOperation g:
                {
                    var decls = new JsonArray();
                    foreach (var d in g.Declarations)
                    {
                        if (d.Initializer != null) { j["unsupported"] = "a declaration with a shared initializer"; continue; }
                        foreach (var v in d.Declarators)
                            decls.Add(new JsonObject
                            {
                                ["local"] = Local(v.Symbol), ["name"] = v.Symbol.Name, ["t"] = TypeName(v.Symbol.Type),
                                ["ref"] = v.Symbol.RefKind.ToString(), ["const"] = v.Symbol.IsConst,
                                ["init"] = Op(v.Initializer?.Value),
                            });
                    }
                    j["decls"] = decls;
                    break;
                }
                case IExpressionStatementOperation e:
                    j["x"] = Op(e.Operation);
                    break;
                case IReturnOperation r:
                    j["x"] = Op(r.ReturnedValue);
                    break;
                case IConditionalOperation c:
                    j["cond"] = Op(c.Condition);
                    j["then"] = Op(c.WhenTrue);
                    j["else"] = Op(c.WhenFalse);
                    j["isref"] = c.IsRef;
                    break;
                case IForLoopOperation f:
                    j["before"] = All(f.Before);
                    j["cond"] = Op(f.Condition);
                    j["atEnd"] = All(f.AtLoopBottom);
                    j["body"] = Op(f.Body);
                    j["cont"] = Label(f.ContinueLabel);
                    j["exit"] = Label(f.ExitLabel);
                    break;
                case IWhileLoopOperation w:
                    j["cond"] = Op(w.Condition);
                    j["body"] = Op(w.Body);
                    j["top"] = w.ConditionIsTop;
                    j["until"] = w.ConditionIsUntil;
                    j["cont"] = Label(w.ContinueLabel);
                    j["exit"] = Label(w.ExitLabel);
                    if (w.IgnoredCondition != null) j["unsupported"] = "a loop with an ignored condition";
                    break;
                case IForEachLoopOperation fe:
                {
                    j["coll"] = Op(fe.Collection);
                    j["body"] = Op(fe.Body);
                    j["cont"] = Label(fe.ContinueLabel);
                    j["exit"] = Label(fe.ExitLabel);
                    j["async"] = fe.IsAsynchronous;
                    if (fe.LoopControlVariable is IVariableDeclaratorOperation vd)
                    {
                        j["var"] = Local(vd.Symbol);
                        j["name"] = vd.Symbol.Name;
                        j["vt"] = TypeName(vd.Symbol.Type);
                    }
                    else j["unsupported"] = "a foreach loop that deconstructs or assigns an existing variable";
                    if (fe.Collection is IConversionOperation cc) j["collType"] = TypeName(cc.Operand.Type);
                    break;
                }
                case IBranchOperation br:
                    j["branch"] = br.BranchKind.ToString();
                    j["target"] = Label(br.Target);
                    break;
                case ILocalReferenceOperation lr:
                    j["local"] = Local(lr.Local);
                    j["name"] = lr.Local.Name;
                    j["decl"] = lr.IsDeclaration;
                    break;
                case IParameterReferenceOperation pr:
                    j["name"] = pr.Parameter.Name;
                    j["ordinal"] = pr.Parameter.Ordinal;
                    break;
                case IFieldReferenceOperation fr:
                    j["name"] = fr.Field.Name;
                    j["owner"] = TypeName(fr.Field.ContainingType);
                    j["static"] = fr.Field.IsStatic;
                    j["const"] = fr.Field.IsConst;
                    j["readonly"] = fr.Field.IsReadOnly;
                    j["inst"] = Op(fr.Instance);
                    break;
                case IPropertyReferenceOperation p:
                    j["name"] = p.Property.Name;
                    j["owner"] = TypeName(p.Property.ContainingType);
                    j["inst"] = Op(p.Instance);
                    j["nargs"] = p.Arguments.Length;
                    break;
                case IArrayElementReferenceOperation ae:
                    j["arr"] = Op(ae.ArrayReference);
                    j["idx"] = All(ae.Indices);
                    break;
                case IBinaryOperation bo:
                    j["op"] = bo.OperatorKind.ToString();
                    j["checked"] = bo.IsChecked;
                    j["user"] = bo.OperatorMethod != null;
                    j["lifted"] = bo.IsLifted;
                    j["l"] = Op(bo.LeftOperand);
                    j["r"] = Op(bo.RightOperand);
                    break;
                case IUnaryOperation u:
                    j["op"] = u.OperatorKind.ToString();
                    j["checked"] = u.IsChecked;
                    j["user"] = u.OperatorMethod != null;
                    j["lifted"] = u.IsLifted;
                    j["x"] = Op(u.Operand);
                    break;
                case IConversionOperation cv:
                    j["x"] = Op(cv.Operand);
                    j["checked"] = cv.IsChecked;
                    j["conv"] = Conv(cv.Conversion);
                    j["from"] = TypeName(cv.Operand.Type);
                    break;
                case IInvocationOperation inv:
                {
                    j["name"] = inv.TargetMethod.Name;
                    j["owner"] = TypeName(inv.TargetMethod.ContainingType);
                    j["static"] = inv.TargetMethod.IsStatic;
                    j["ptypes"] = new JsonArray(inv.TargetMethod.Parameters.Select(p => (JsonNode)JsonValue.Create(TypeName(p.Type))).ToArray());
                    j["generic"] = inv.TargetMethod.IsGenericMethod;
                    j["inst"] = Op(inv.Instance);
                    j["args"] = All(inv.Arguments.OrderBy(a => a.Parameter?.Ordinal ?? 0).Select(a => a.Value));
                    j["argkinds"] = new JsonArray(inv.Arguments.Select(a => (JsonNode)JsonValue.Create(a.ArgumentKind.ToString())).ToArray());
                    break;
                }
                case ISimpleAssignmentOperation sa:
                    j["target"] = Op(sa.Target);
                    j["value"] = Op(sa.Value);
                    j["isref"] = sa.IsRef;
                    break;
                case ICompoundAssignmentOperation ca:
                    j["op"] = ca.OperatorKind.ToString();
                    j["checked"] = ca.IsChecked;
                    j["user"] = ca.OperatorMethod != null;
                    j["target"] = Op(ca.Target);
                    j["value"] = Op(ca.Value);
                    j["inconv"] = Conv(ca.InConversion);
                    j["outconv"] = Conv(ca.OutConversion);
                    break;
                case IIncrementOrDecrementOperation inc:
                    j["postfix"] = inc.IsPostfix;
                    j["checked"] = inc.IsChecked;
                    j["user"] = inc.OperatorMethod != null;
                    j["target"] = Op(inc.Target);
                    break;
                case IThrowOperation th:
                    j["x"] = Op(th.Exception);
                    break;
                case IObjectCreationOperation oc:
                    j["ctype"] = TypeName(oc.Type);
                    break;
                case ILiteralOperation:
                case IEmptyOperation:
                    break;
                default:
                {
                    var text = op.Syntax.ToString();
                    j["text"] = text.Length > 120 ? text.Substring(0, 120) : text;
                    break;
                }
            }
            return j;
        }

        public static JsonObject Method(MethodDeclarationSyntax m, SemanticModel model, bool withBody)
        {
            var sym = model.GetDeclaredSymbol(m);
            var span = m.GetLocation().GetLineSpan();
            int first = m.Modifiers.Count > 0 ? Ids.Line(m.Modifiers[0]) : Ids.Line(m.ReturnType);
            var j = new JsonObject
            {
                ["function"] = Ids.Of(m),
                ["name"] = m.Identifier.Text,
                ["clr_type"] = Ids.ClrType(m),
                ["file"] = m.SyntaxTree.FilePath,
                ["line"] = first,
                ["end_line"] = span.EndLinePosition.Line + 1,
                ["decl_line"] = span.StartLinePosition.Line + 1,
                ["static"] = sym?.IsStatic ?? false,
                ["generic"] = (sym?.IsGenericMethod ?? false) || Ids.Containers(m).OfType<TypeDeclarationSyntax>().Any(t => t.TypeParameterList != null),
                ["async"] = sym?.IsAsync ?? false,
                ["extern"] = sym?.IsExtern ?? false,
                ["abstract"] = sym?.IsAbstract ?? false,
                ["iterator"] = m.Body != null && m.Body.DescendantNodes().OfType<YieldStatementSyntax>().Any(),
                ["unsafe"] = m.Modifiers.Any(t => t.IsKind(SyntaxKind.UnsafeKeyword)),
                ["expr_body"] = m.ExpressionBody != null,
                ["has_body"] = m.Body != null,
                ["ret"] = TypeName(sym?.ReturnType),
                ["ret_ref"] = sym?.RefKind.ToString() ?? "None",
                ["owner_kind"] = (m.Parent as TypeDeclarationSyntax)?.Keyword.Text ?? "",
                ["owner_name"] = (m.Parent as TypeDeclarationSyntax)?.Identifier.Text ?? "",
                ["type_display"] = string.Join(".", Ids.Containers(m).OfType<TypeDeclarationSyntax>().Select(t => t.Identifier.Text)),
                ["owner_static"] = (m.Parent as TypeDeclarationSyntax)?.Modifiers.Any(t => t.IsKind(SyntaxKind.StaticKeyword)) ?? false,
            };
            var ps = new JsonArray();
            foreach (var p in sym?.Parameters ?? System.Collections.Immutable.ImmutableArray<IParameterSymbol>.Empty)
                ps.Add(new JsonObject
                {
                    ["name"] = p.Name, ["t"] = TypeName(p.Type), ["ref"] = p.RefKind.ToString(),
                    ["params"] = p.IsParams, ["default"] = p.HasExplicitDefaultValue,
                    ["clr"] = p.Type is IArrayTypeSymbol at ? ClrName(at.ElementType) + "[]" : ClrName(p.Type),
                });
            j["params"] = ps;
            if (m.Body != null)
            {
                j["body_line"] = Ids.Line(m.Body.OpenBraceToken);
                j["body_close_line"] = Ids.Line(m.Body.CloseBraceToken);
                var tok = m.Body.OpenBraceToken.GetNextToken();
                j["body_brace_alone"] = Ids.Line(tok) > Ids.Line(m.Body.OpenBraceToken) || tok == m.Body.CloseBraceToken && Ids.Line(tok) > Ids.Line(m.Body.OpenBraceToken);
                var trailing = m.Body.OpenBraceToken.TrailingTrivia.Any(t => t.IsKind(SyntaxKind.MultiLineCommentTrivia));
                if (trailing) j["body_brace_alone"] = false;
                var next = m.Body.CloseBraceToken.GetNextToken();
                j["close_alone"] = next.IsKind(SyntaxKind.None) || Ids.Line(next) > Ids.Line(m.Body.CloseBraceToken);
                j["indent"] = Indent(m);
            }
            if (withBody)
            {
                var d = new Dumper(model);
                try
                {
                    var op = model.GetOperation(m);
                    if (op is IMethodBodyOperation mb)
                        j["body"] = d.Op((IOperation)mb.BlockBody ?? mb.ExpressionBody);
                    else j["body"] = d.Op(op);
                }
                catch (Exception e)
                {
                    j["body_error"] = e.Message;
                }
            }
            return j;
        }

        static string Indent(MethodDeclarationSyntax m)
        {
            var text = m.SyntaxTree.GetText();
            var line = text.Lines[m.GetLocation().GetLineSpan().StartLinePosition.Line].ToString();
            int i = 0;
            while (i < line.Length && (line[i] == ' ' || line[i] == '\t')) i++;
            return line.Substring(0, i);
        }

        static string ClrName(ITypeSymbol t)
        {
            if (t is INamedTypeSymbol n && n.SpecialType != SpecialType.None)
                return n.ContainingNamespace.ToDisplayString() + "." + n.MetadataName;
            return t.ToDisplayString();
        }
    }

    // ------------------------------------------------------------------ probes (profile, capture)
    /// Counts and times the calls of methods. The books are those of the C and C++ packs' probe: of methods that take less
    /// than 200 ns on average, one call in about 32 is timed and counts for the others; the others only keep the books
    /// right. What the probes themselves take is measured first, and the clock that they read leaves it out. Each thread has
    /// books of its own. Times are in 1/1024 ticks.
    public static class Probe
    {
        const MethodImplOptions Fast = MethodImplOptions.AggressiveOptimization;    // as fast at the first call as later

        /// What a call must still know when it ends.
        public struct Call
        {
            public long Start, Below;
            public int Id, Up, Weight;
            public bool Outer;
        }

        /// Of a method's calls within another call of it, or of the others.
        struct Part
        {
            public long Sum;
            public int Timed;
            public byte Left, Each;
        }

        struct Row
        {
            public long Calls, Self, Total;
            public long Noted;          // so many calls are in `Callers`
            public long Since, Low;     // of a timed call that is not within another one of the method, and not over:
            public int By;              // its start, `Below` and `Weight`
            public int From;
            public bool Open;
            public Part Inner, Outer;
            public Dictionary<int, long> Callers;
        }

        sealed class Books
        {
            public int Run;
            public int Top;             // the innermost method, from 1
            public long Child, Lost;    // the time spent below the innermost call, and what the probes took
            public ulong Rand = 88172645463325252;
            public Row[] Rows;
        }

        [ThreadStatic] static Books mine;
        static Books main;              // those of the thread that the program starts in
        static readonly List<Books> all = new List<Books>();
        static Books[] ended;           // those of the program that is over
        static int run, methods;
        static readonly long[] cost = new long[4];  // of a method's call of itself, of one not timed, of one timed; what that one sees
        static long least;                          // what a call of an empty method takes
        static readonly long brief = Stopwatch.Frequency * 1024 / 5000000;      // 200 ns
        public static Func<int, object[], bool> OnCapture;

        public static void Reset(int n)
        {
            methods = n;
            Array.Clear(cost, 0, cost.Length);
            Measure(Start());
            lock (all) all.Clear();
            main = Start();
        }

        static Books Start()
        {
            lock (all)
            {
                if (mine != null && mine.Run == run) run++;     // Reset: a pool's threads still have the books of the last run
                mine = new Books { Run = run, Rows = new Row[methods + 1] };    // room for one more, to measure the probes with
                all.Add(mine);
            }
            return mine;
        }

        [MethodImpl(Fast)]
        static long Now(Books b) => Stopwatch.GetTimestamp() * 1024 - b.Lost;

        /// How many calls the timed one stands for (17 to 48), and how many there are to the next one.
        [MethodImpl(Fast)]
        static int Next(Books b, ref Part p)
        {
            int w = p.Each;
            b.Rand ^= b.Rand << 13;
            b.Rand ^= b.Rand >> 7;
            b.Rand ^= b.Rand << 17;
            p.Left = p.Each = (byte)(17 + (int)(b.Rand & 31));
            return w;
        }

        [MethodImpl(Fast)]
        public static void Enter(int id, out Call c)
        {
            var b = mine;
            if (b == null || b.Run != run) b = Start();
            ref Row r = ref b.Rows[id];
            r.Calls++;
            c.Start = 0;
            c.Weight = 0;
            c.Outer = false;
            c.Below = b.Child;
            int up = c.Up = b.Top;
            if (up == id + 1)
            {
                c.Id = -1;                      // calls itself: the call it is in is enough
                return;
            }
            if (r.From != up) From(ref r, up);
            c.Id = id;
            b.Top = id + 1;
            ref Part p = ref r.Inner;
            if (!r.Open)
            {
                r.Open = c.Outer = true;
                p = ref r.Outer;
            }
            if (p.Left == 0) c.Weight = 1;
            else if (--p.Left == 0) c.Weight = Next(b, ref p);
            else return;
            c.Start = Now(b);
            if (!c.Outer) return;
            r.Since = c.Start;
            r.Low = c.Below;
            r.By = c.Weight;
        }

        [MethodImpl(MethodImplOptions.NoInlining)]
        static void From(ref Row r, int up)
        {
            Note(ref r, r.Calls - 1);
            r.From = up;
        }

        static void Note(ref Row r, long calls)
        {
            if (calls == r.Noted) return;
            r.Callers ??= new Dictionary<int, long>();
            r.Callers[r.From - 1] = r.Callers.GetValueOrDefault(r.From - 1) + calls - r.Noted;
            r.Noted = calls;
        }

        [MethodImpl(Fast)]
        public static void Leave(ref Call c)
        {
            var b = mine;
            if (c.Id < 0)
            {
                b.Lost += cost[0];
                return;
            }
            ref Row r = ref b.Rows[c.Id];
            if (c.Weight != 0) Time(b, ref r, ref c, Now(b));
            else
            {
                b.Child = c.Below;              // those that are timed count for it
                b.Lost += cost[1];
            }
            b.Top = c.Up;
            if (c.Outer) r.Open = false;
        }

        [MethodImpl(MethodImplOptions.NoInlining | Fast)]
        static void Time(Books b, ref Row r, ref Call c, long end)
        {
            ref Part p = ref (c.Outer ? ref r.Outer : ref r.Inner);
            long took = end - c.Start - cost[3];
            r.Self += c.Weight * (took - (b.Child - c.Below));
            b.Child = c.Below + c.Weight * took;
            if (c.Outer)
            {
                r.Total += c.Weight * took;
                r.Since = 0;
            }
            p.Sum += took;
            if (++p.Timed % 256 == 0)
            {
                if (p.Sum / 256 >= brief) p.Left = 0;
                else if (p.Left == 0) Next(b, ref p);
                p.Sum = 0;
            }
            b.Lost += cost[2];
        }

        [MethodImpl(MethodImplOptions.NoInlining | Fast)]
        static void Bare() { }

        [MethodImpl(MethodImplOptions.NoInlining | Fast)]
        static void Noted()
        {
            Enter(methods, out Call c);
            try { }
            finally { Leave(ref c); }
        }

        /// The least of some rounds of calls of an empty method, without and with the probes. In a real program the processor
        /// does a little of it at the same time, so an eighth is left of calls that are not timed.
        [MethodImpl(MethodImplOptions.NoInlining | Fast)]
        static void Measure(Books b)
        {
            const int calls = 240;
            ref Row r = ref b.Rows[methods];
            var found = new long[4];
            for (int kind = -1; kind < 3; kind++)
            {
                long best = long.MaxValue;
                for (int round = 0; round < 32; round++)
                {
                    r.Self = 0;
                    r.Outer = new Part { Left = (byte)(kind == 1 ? 255 : 0) };
                    b.Top = kind == 0 ? methods + 1 : 0;
                    long t = Stopwatch.GetTimestamp();
                    for (int i = 0; i < calls; i++)
                    {
                        if (kind < 0) Bare();
                        else Noted();
                    }
                    t = (Stopwatch.GetTimestamp() - t) * 1024 / calls;
                    if (t >= best) continue;
                    best = t;
                    if (kind == 2) found[3] = r.Self / calls;
                }
                if (kind < 0) least = best;
                else found[kind] = best > least ? (best - least) * (kind == 2 ? 8 : 7) / 8 : 0;
            }
            found.CopyTo(cost, 0);
        }

        public static void Capture(int id, object[] args)
        {
            OnCapture?.Invoke(id, args);
        }

        /// The program is over, maybe within some calls: `Environment.Exit` was called there, or a thread still runs. It goes
        /// on with other books. The latest call first, as the others called it.
        public static void End()
        {
            lock (all)
            {
                run++;
                ended = all.ToArray();
            }
            foreach (var b in ended)
            {
                long now = Now(b), child = b.Child;
                while (true)
                {
                    int last = -1;
                    for (int k = 0; k < methods; k++)
                        if (b.Rows[k].Since != 0 && (last < 0 || b.Rows[k].Since > b.Rows[last].Since)) last = k;
                    if (last < 0) break;
                    ref Row r = ref b.Rows[last];
                    long took = now - r.Since;
                    r.Self += r.By * (took - (child - r.Low));
                    r.Total += r.By * took;
                    child = r.Low + r.By * took;
                    r.Since = 0;
                }
            }
        }

        /// In ticks: what the probes took in the program's first thread, what one takes in a call that is not timed, and what a
        /// call takes of a method that does nothing.
        public static (double Lost, double Timer, double Call) Costs => (main.Lost / 1024.0, cost[1] / 1024.0, least / 1024.0);

        /// Of one method: its calls, the ticks that they took, without and with the methods that it calls, and how often each
        /// method called it (-1: other code).
        public static (long Calls, double Self, double Total, Dictionary<int, long> Callers) Read(int id)
        {
            long calls = 0, self = 0, total = 0;
            var callers = new Dictionary<int, long>();
            foreach (var b in ended)
            {
                ref Row r = ref b.Rows[id];
                if (r.Calls == 0) continue;
                Note(ref r, r.Calls);
                calls += r.Calls;
                self += r.Self;
                total += r.Total;
                foreach (var (caller, n) in r.Callers) callers[caller] = callers.GetValueOrDefault(caller) + n;
            }
            return (calls, self / 1024.0, total / 1024.0, callers);
        }
    }

    /// Inserts probes into method bodies (profile: every method; capture: the chosen ones).
    sealed class Instrument : CSharpSyntaxRewriter
    {
        public readonly List<(string Id, string File, int Line, string Name, bool Portable)> Methods = new List<(string, string, int, string, bool)>();
        readonly Dictionary<string, int> want;  // capture: function id -> index
        readonly HashSet<int> without;          // profile: the methods that get none
        readonly string entryFile;

        public Instrument(Dictionary<string, int> want, string entryFile, HashSet<int> without = null)
        {
            this.want = want;
            this.entryFile = entryFile;
            this.without = without ?? new HashSet<int>();
        }

        static bool Iterator(MethodDeclarationSyntax m) =>
            (m.Body ?? (SyntaxNode)m.ExpressionBody)?.DescendantNodes().Any(n => n is YieldStatementSyntax) ?? false;

        public override SyntaxNode VisitMethodDeclaration(MethodDeclarationSyntax m)
        {
            var visited = (MethodDeclarationSyntax)base.VisitMethodDeclaration(m);
            if (m.Body == null && m.ExpressionBody == null) return visited;
            if (m.Modifiers.Any(t => t.IsKind(SyntaxKind.AsyncKeyword)) || Iterator(m)) return visited;
            if (m.ReturnType is RefTypeSyntax) return visited;
            var id = Ids.Of(m);
            bool isVoid = m.ReturnType is PredefinedTypeSyntax pt && pt.Keyword.IsKind(SyntaxKind.VoidKeyword);
            BlockSyntax body = visited.Body;
            if (body == null)
            {
                var e = visited.ExpressionBody.Expression;
                body = SyntaxFactory.Block(e is ThrowExpressionSyntax thrown ? SyntaxFactory.ThrowStatement(thrown.Expression)
                    : isVoid ? (StatementSyntax)SyntaxFactory.ExpressionStatement(e) : SyntaxFactory.ReturnStatement(e));
            }
            if (want != null)
            {
                if (!want.TryGetValue(id, out int idx)) return visited;
                if (m.ParameterList.Parameters.Any(p => p.Modifiers.Any(t => t.IsKind(SyntaxKind.OutKeyword) || t.IsKind(SyntaxKind.RefKeyword))))
                    return visited;
                var args = string.Join(", ", m.ParameterList.Parameters.Select(p => "(object)" + p.Identifier.Text));
                var stmt = SyntaxFactory.ParseStatement($"global::BfaRunner.Probe.Capture({idx}, new object[] {{ {args} }});");
                return visited.WithBody(body.WithStatements(body.Statements.Insert(0, stmt))).WithExpressionBody(null)
                    .WithSemicolonToken(default);
            }
            int k = Methods.Count;
            bool portable = m.Modifiers.Any(t => t.IsKind(SyntaxKind.StaticKeyword)) && m.SyntaxTree.FilePath != entryFile
                && m.Identifier.Text != "Main";
            Methods.Add((id, m.SyntaxTree.FilePath, Ids.Line(m), m.Identifier.Text, portable));
            if (without.Contains(k)) return visited;
            var call = SyntaxFactory.ParseStatement("global::BfaRunner.Probe.Call __bfa_call;");
            var enter = SyntaxFactory.ParseStatement($"global::BfaRunner.Probe.Enter({k}, out __bfa_call);");
            var tryStmt = SyntaxFactory.TryStatement(body, default,
                SyntaxFactory.FinallyClause(SyntaxFactory.Block(SyntaxFactory.ParseStatement("global::BfaRunner.Probe.Leave(ref __bfa_call);"))));
            return visited.WithBody(SyntaxFactory.Block(call, enter, tryStmt)).WithExpressionBody(null).WithSemicolonToken(default);
        }
    }

    // ------------------------------------------------------------------ the runner
    public static class Program
    {
        static Stream output;
        static Action exiting;          // while a workload runs: what to do when it calls Environment.Exit
        static readonly Dictionary<string, (List<JsonArray> Cases, int[] Mut)> corpora = new Dictionary<string, (List<JsonArray>, int[])>();
        static readonly Dictionary<string, JsonArray> cases = new Dictionary<string, JsonArray>();
        static string root;

        public static int Main(string[] argv)
        {
            var fds = (Environment.GetEnvironmentVariable("BFA_RUNNER_FDS") ?? "").Split(',');
            if (fds.Length != 2)
            {
                Console.Error.WriteLine("BfaRunner: BFA_RUNNER_FDS is not set");
                return 2;
            }
            var input = new StreamReader(new FileStream(new SafeFileHandle((IntPtr)int.Parse(fds[0]), true), FileAccess.Read), new UTF8Encoding(false));
            output = new FileStream(new SafeFileHandle((IntPtr)int.Parse(fds[1]), true), FileAccess.Write);
            root = Directory.GetCurrentDirectory();
            AppContext.SetData("BfaNative.Directory", Path.Combine(root, "bfa_native"));
            var pj = Environment.GetEnvironmentVariable("BFA_CS_PROJECT");
            if (!string.IsNullOrEmpty(pj)) Compiler.Project = ProjectInfo.Load(pj);
            // User code writes to the adapter's stderr, never to the protocol.
            var err = new StreamWriter(Console.OpenStandardError()) { AutoFlush = true };
            Console.SetOut(err);
            AppDomain.CurrentDomain.ProcessExit += (sender, e) => exiting?.Invoke();
            string line;
            while ((line = input.ReadLine()) != null)
            {
                if (line.Trim().Length == 0) continue;
                JsonNode req;
                try { req = JsonNode.Parse(line); } catch (Exception) { continue; }
                var id = req["id"]?.GetValue<long>() ?? 0;
                var method = (string)req["method"];
                var p = req["params"] as JsonObject ?? new JsonObject();
                try
                {
                    serving = id;
                    var result = Dispatch(method, p, item => Write(new JsonObject { ["id"] = id, ["item"] = item }));
                    Write(new JsonObject { ["id"] = id, ["result"] = result ?? new JsonObject() });
                }
                catch (Exception e)
                {
                    Write(new JsonObject { ["id"] = id, ["error"] = Said(e) });
                }
            }
            return 0;
        }

        static long serving;            // the id of the request

        static string Said(Exception e)
        {
            var inner = e is TargetInvocationException tie && tie.InnerException != null ? tie.InnerException : e;
            return inner.GetType().Name + ": " + inner.Message;
        }

        /// A JSON number as a long (any integral representation), else `def`.
        static long Num(JsonNode n, long def)
        {
            if (n is JsonValue v)
            {
                if (v.TryGetValue(out long l)) return l;
                if (v.TryGetValue(out ulong u)) return unchecked((long)u);
                if (v.TryGetValue(out double d) && !double.IsNaN(d)) return d >= 9.2e18 ? long.MaxValue : d <= -9.2e18 ? long.MinValue : (long)d;
            }
            return def;
        }

        static void Write(JsonObject msg)
        {
            var bytes = Encoding.UTF8.GetBytes(msg.ToJsonString() + "\n");
            lock (output)
            {
                output.Write(bytes, 0, bytes.Length);
                output.Flush();
            }
        }

        static JsonNode Dispatch(string method, JsonObject p, Action<JsonNode> item)
        {
            switch (method)
            {
                case "hello":
                    return new JsonObject { ["runtime"] = "dotnet", ["version"] = RuntimeInformation.FrameworkDescription };
                case "parse": return Parse(p);
                case "locate": return Locate(p);
                case "code": return Code(p);
                case "load_corpus": return LoadCorpus(p);
                case "drop":
                    corpora.Remove((string)p["id"]);
                    cases.Remove((string)p["id"]);
                    return new JsonObject();
                case "execute": return Execute(p, item);
                case "bench": return Bench(p);
                case "load_cases":
                    cases[(string)p["id"]] = (JsonArray)p["cases"].DeepClone();
                    return new JsonObject { ["cases"] = cases[(string)p["id"]].Count };
                case "run_cases": return RunCases(p, item);
                case "native_status": return NativeStatus();
                case "compile":
                {
                    NeedProject();
                    try
                    {
                        var file = (string)p["file"];
                        var text = (string)p["text"];
                        Compiler.Get("variant", () => Compiler.Trees(new Dictionary<string, string> { [file] = text }));
                        return new JsonObject { ["ok"] = true };
                    }
                    catch (RunnerError e)
                    {
                        return new JsonObject { ["ok"] = false, ["error"] = e.Message };
                    }
                }
                case "profile": return Profile(p);
                case "capture": return Capture(p);
            }
            throw new RunnerError("unknown method " + method);
        }

        static void NeedProject()
        {
            if (Compiler.Project == null) throw new RunnerError("no project (BFA_CS_PROJECT is not set)");
        }

        // ------------------------------------------------------------ parse
        static readonly HashSet<string> Simple = new HashSet<string> { "int", "long", "double", "bool", "byte", "uint", "void",
            "int[]", "long[]", "double[]", "byte[]" };

        static JsonNode Parse(JsonObject p)
        {
            NeedProject();
            var trees = Compiler.Trees(plain: true);
            var comp = Compiler.Compilation(trees);
            var errors = comp.GetDiagnostics().Where(d => d.Severity == DiagnosticSeverity.Error).Take(3).Select(d => d.ToString()).ToList();
            var files = new JsonArray();
            var want = p["files"] as JsonArray;
            var only = want == null ? null : new HashSet<string>(want.Select(x => (string)x));
            foreach (var t in trees)
            {
                if (t.FilePath.EndsWith("BfaGlobalUsings.g.cs")) continue;
                if (only != null && !only.Contains(t.FilePath)) continue;
                var model = comp.GetSemanticModel(t);
                var methods = new JsonArray();
                foreach (var m in t.GetRoot().DescendantNodes().OfType<MethodDeclarationSyntax>())
                {
                    if (m.Parent is not TypeDeclarationSyntax) continue;
                    var sym = model.GetDeclaredSymbol(m);
                    bool simple = sym != null && sym.IsStatic && !sym.IsGenericMethod &&
                                  Simple.Contains(Dumper.TypeName(sym.ReturnType)) &&
                                  sym.Parameters.All(x => Simple.Contains(Dumper.TypeName(x.Type)) && x.RefKind == RefKind.None);
                    methods.Add(Dumper.Method(m, model, simple));
                }
                files.Add(new JsonObject { ["file"] = t.FilePath, ["methods"] = methods });
            }
            var entry = comp.GetEntryPoint(default);
            return new JsonObject
            {
                ["files"] = files,
                ["errors"] = new JsonArray(errors.Select(e => (JsonNode)JsonValue.Create(e)).ToArray()),
                ["entry_file"] = entry?.Locations.FirstOrDefault()?.SourceTree?.FilePath,
            };
        }

        /// The lines of a method's braces in a file's text.
        static JsonNode Locate(JsonObject p)
        {
            NeedProject();
            var root = CSharpSyntaxTree.ParseText(Compiler.Plain((string)p["text"]), Compiler.ParseOptions()).GetRoot();
            var m = root.DescendantNodes().OfType<MethodDeclarationSyntax>()
                .FirstOrDefault(x => x.Parent is TypeDeclarationSyntax && x.Body != null && Ids.Of(x) == (string)p["function"]);
            return m == null ? new JsonObject()
                : new JsonObject { ["open"] = Ids.Line(m.Body.OpenBraceToken), ["close"] = Ids.Line(m.Body.CloseBraceToken) };
        }

        /// The fingerprints (the port's: BfaNative.cs) of a method that has its hook, compiled the ways a build may.
        static JsonNode Code(JsonObject p)
        {
            NeedProject();
            var replace = new Dictionary<string, string> { [(string)p["file"]] = (string)p["text"], [(string)p["runtime"]] = (string)p["runtime_text"] };
            var trees = Compiler.Trees(replace, plain: true);
            if (!trees.Any(t => t.FilePath == (string)p["runtime"]))
                trees.Add(CSharpSyntaxTree.ParseText((string)p["runtime_text"], Compiler.ParseOptions(), (string)p["runtime"], Encoding.UTF8));
            var hashes = new SortedSet<string>();
            foreach (var flags in new[] { "/optimize+", "/optimize+ /debug+", "/debug+" })
                hashes.Add(BfaNative.Runtime.Fingerprint(Find(Compiler.Load(Compiler.Emit(Compiler.Compilation(trees, style: flags)), "code"), p["clr"])));
            return new JsonObject { ["code"] = new JsonArray(hashes.Select(h => (JsonNode)JsonValue.Create(h)).ToArray()) };
        }

        // ------------------------------------------------------------ calling functions
        sealed class Callable
        {
            public MethodInfo Method;
            public object Shim;
            public Func<object[], object> Call;
            public Func<object[][], int, long> Bench;
            public Func<long> Fallbacks;
            public Type[] Types;
        }

        static readonly Dictionary<string, Callable> callables = new Dictionary<string, Callable>();

        static MethodInfo Find(Assembly asm, JsonNode clr)
        {
            var tn = (string)clr["type"];
            var type = asm.GetType(tn, false) ?? throw new RunnerError($"no type {tn} in the compiled project");
            var ptypes = clr["params"].AsArray().Select(x => ResolveType((string)x)).ToArray();
            var m = type.GetMethod((string)clr["method"], BindingFlags.Static | BindingFlags.Public | BindingFlags.NonPublic, null, ptypes, null);
            return m ?? throw new RunnerError($"no static method {clr["method"]} in {tn}");
        }

        static Type ResolveType(string name)
        {
            if (name.EndsWith("[]")) return ResolveType(name.Substring(0, name.Length - 2)).MakeArrayType();
            return Type.GetType(name, true);
        }

        /// The function in `build`, called through the shim the adapter generated (native: through the kernel library).
        static Callable Get(Build build, JsonObject impl, string fn)
        {
            var shimSrc = (string)impl["shim"] ?? throw new RunnerError("no shim for " + fn);
            // Functions with the same signature get the same shim source: the method is part of the key.
            var key = build.Key + "\n" + fn + "\n" + impl["clr"]?.ToJsonString() + "\n" + (string)impl["kind"] + "\n" + shimSrc;
            if (callables.TryGetValue(key, out var hit)) return hit;
            var m = Find(build.Assembly, impl["clr"]);
            var asm = Compiler.Shim(shimSrc);
            var t = asm.GetType("BfaShim") ?? throw new RunnerError("shim has no type BfaShim");
            var shim = Activator.CreateInstance(t, m);
            bool native = (string)impl["kind"] == "native";
            var call = t.GetMethod(native ? "Nat" : "Ref");
            var bench = t.GetMethod("Bench");
            var fb = t.GetField("Fallbacks");
            var c = new Callable
            {
                Method = m,
                Shim = shim,
                Types = m.GetParameters().Select(x => x.ParameterType).ToArray(),
                Call = a => call.Invoke(shim, new object[] { a }),
                Bench = (cs, inner) => (long)bench.Invoke(shim, new object[] { cs, inner, native }),
                Fallbacks = () => (long)fb.GetValue(shim),
            };
            callables[key] = c;
            return c;
        }

        static JsonObject Outcome(Callable c, object[] args, int[] mut)
        {
            var rec = new JsonObject { ["ret"] = null, ["mut"] = new JsonArray(), ["error"] = null, ["fallback"] = false };
            try
            {
                rec["ret"] = Codec.Enc(c.Call(args));
            }
            catch (Exception e)
            {
                var inner = e;
                while (inner is TargetInvocationException tie && tie.InnerException != null) inner = tie.InnerException;
                rec["error"] = inner is BfaArgumentRange ? "BfaArgumentRange" : inner.GetType().Name;
            }
            var ma = new JsonArray();
            foreach (var k in mut) ma.Add(Codec.Enc(args[k]));
            rec["mut"] = ma;
            return rec;
        }

        static object[] Decode(JsonArray raw, Type[] types)
        {
            if (raw.Count != types.Length) throw new BfaArgumentRange($"{raw.Count} arguments for {types.Length} parameters");
            var a = new object[types.Length];
            for (int i = 0; i < types.Length; i++) a[i] = Codec.Dec(raw[i], types[i]);
            return a;
        }

        static JsonNode LoadCorpus(JsonObject p)
        {
            var types = p["types"].AsArray().Select(x => (string)x).ToList();
            var mut = Enumerable.Range(0, types.Count).Where(i => types[i].StartsWith("mut_")).ToArray();
            var list = p["cases"].AsArray().Select(c => (JsonArray)c.DeepClone()).ToList();
            corpora[(string)p["id"]] = (list, mut);
            return new JsonObject { ["cases"] = list.Count };
        }

        static Build BuildFor(JsonObject impl)
        {
            NeedProject();
            if ((string)impl["kind"] == "source")
            {
                var file = (string)impl["file"];
                var text = (string)impl["text"];
                return Compiler.Get("variant", () => Compiler.Trees(new Dictionary<string, string> { [file] = text }));
            }
            return Compiler.Current();
        }

        static JsonNode Execute(JsonObject p, Action<JsonNode> item)
        {
            var impl = (JsonObject)p["impl"];
            var c = Get(BuildFor(impl), impl, (string)p["function"]);
            var (list, mut) = corpora[(string)p["id"]];
            int start = (int)Num(p["start"], 0);
            for (int i = start; i < list.Count; i++)
            {
                JsonObject rec;
                object[] args;
                try { args = Decode(list[i], c.Types); }
                catch (BfaArgumentRange)
                {
                    item(new JsonObject { ["ret"] = null, ["mut"] = new JsonArray(), ["error"] = "BfaArgumentRange", ["fallback"] = false });
                    continue;
                }
                long before = c.Fallbacks();
                rec = Outcome(c, args, mut);
                rec["fallback"] = c.Fallbacks() > before;
                item(rec);
            }
            return new JsonObject();
        }

        static JsonNode Bench(JsonObject p)
        {
            var impl = (JsonObject)p["impl"];
            var c = Get(BuildFor(impl), impl, (string)p["function"]);
            var (list, _) = corpora[(string)p["id"]];
            var decoded = new List<object[]>();
            foreach (var raw in list)
            {
                try { decoded.Add(Decode(raw, c.Types)); } catch (BfaArgumentRange) { }
            }
            int inner = (int)Num(p["inner"], 1);
            GC.Collect();
            GC.WaitForPendingFinalizers();
            long ns = c.Bench(decoded.ToArray(), inner);
            return new JsonObject { ["ns"] = ns };
        }

        static JsonNode RunCases(JsonObject p, Action<JsonNode> item)
        {
            var impl = (JsonObject)p["impl"];
            var c = Get(BuildFor(impl), impl, (string)p["function"]);
            var list = cases[(string)p["id"]];
            int start = (int)Num(p["start"], 0);
            int end = Math.Min((int)Num(p["end"], list.Count), list.Count);
            var all = Enumerable.Range(0, c.Types.Length).ToArray();
            for (int i = start; i < end; i++)
            {
                object[] args;
                try { args = Decode((JsonArray)list[i], c.Types); }
                catch (BfaArgumentRange)
                {
                    item(new JsonObject { ["ret"] = null, ["mut"] = new JsonArray(), ["error"] = "BfaArgumentRange", ["fallback"] = false });
                    continue;
                }
                item(Outcome(c, args, all));
            }
            JsonNode native = null;
            if ((string)impl["kind"] != "source")
            {
                var st = NativeStatus()["kernels"] as JsonObject;
                native = st?[(string)p["function"]]?.DeepClone();
            }
            return new JsonObject { ["native"] = native };
        }

        static JsonObject NativeStatus()
        {
            var present = File.Exists(Path.Combine(root, "bfa_native", "kernels.json"));
            var res = new JsonObject { ["present"] = present, ["imported"] = false, ["kernels"] = new JsonObject() };
            if (!present || Compiler.Project == null) return res;
            Build b;
            try { b = Compiler.Current(); } catch (RunnerError) { return res; }
            var rt = b.Assembly.GetType("BfaNative.Runtime", false);
            var status = rt?.GetMethod("Status", BindingFlags.Static | BindingFlags.Public | BindingFlags.NonPublic);
            if (status == null) return res;
            res["imported"] = true;
            res["kernels"] = JsonNode.Parse((string)status.Invoke(null, null));
            return res;
        }

        // ------------------------------------------------------------ workloads
        /// `dotnet <project>.dll args`, `dotnet run [options] [-- args]` or the apphost: the arguments for Main.
        static string[] WorkloadArgs(JsonArray run)
        {
            var argv = run.Select(x => (string)x).ToList();
            if (argv.Count == 0) throw new RunnerError("empty workload command");
            var asmName = Compiler.Project.AssemblyName;
            var exe = Path.GetFileName(argv[0]);
            if (exe == "dotnet" || exe == "dotnet.exe")
            {
                if (argv.Count >= 2 && argv[1] == "run")
                {
                    int i = 2;
                    var rest = new List<string>();
                    while (i < argv.Count)
                    {
                        var a = argv[i];
                        if (a == "--") { rest.AddRange(argv.Skip(i + 1)); break; }
                        if (a is "-c" or "--configuration" or "-f" or "--framework" or "-r" or "--runtime" or "--project" or "-p" or "--launch-profile" or "-v" or "--verbosity")
                        {
                            i += 2;
                            continue;
                        }
                        if (a.StartsWith("-")) { i++; continue; }
                        rest.Add(a);
                        i++;
                    }
                    return rest.ToArray();
                }
                if (argv.Count >= 2 && string.Equals(Path.GetFileNameWithoutExtension(argv[1]), asmName, StringComparison.OrdinalIgnoreCase)
                    && argv[1].EndsWith(".dll", StringComparison.OrdinalIgnoreCase))
                    return argv.Skip(2).ToArray();
            }
            else if (string.Equals(Path.GetFileNameWithoutExtension(exe), asmName, StringComparison.OrdinalIgnoreCase))
                return argv.Skip(1).ToArray();
            throw new RunnerError($"the C# runner runs workloads of the form `dotnet {asmName}.dll [args]`, `dotnet run [-- args]` " +
                                  $"or the {asmName} executable, not `{string.Join(" ", argv)}`");
        }

        /// Runs the program, and `result` with the seconds that it took. A program that ends with Environment.Exit ends this
        /// process: then the answer to the request is given on the way out.
        static JsonNode RunWorkload(Assembly asm, string[] args, Func<double, JsonObject> result)
        {
            var entry = asm.EntryPoint ?? throw new RunnerError("the project has no entry point (Main) to run as the workload");
            var saved = Console.Out;
            var savedErr = Console.Error;
            var sw = Stopwatch.StartNew();
            exiting = () =>
            {
                double took = sw.Elapsed.TotalSeconds;
                var answer = new JsonObject { ["id"] = serving, ["last"] = true };
                try
                {
                    if (Environment.ExitCode != 0) throw new RunnerError($"the workload exited with {Environment.ExitCode}");
                    answer["result"] = result(took);
                }
                catch (Exception e) { answer["error"] = Said(e); }
                Write(answer);
            };
            try
            {
                Console.SetOut(TextWriter.Null);
                object r = entry.GetParameters().Length == 0 ? entry.Invoke(null, null) : entry.Invoke(null, new object[] { args });
                if (r is System.Threading.Tasks.Task task) task.GetAwaiter().GetResult();
                if (r is int code && code != 0) throw new RunnerError($"the workload returned {code}");
                double took = sw.Elapsed.TotalSeconds;
                exiting = null;
                return result(took);
            }
            finally
            {
                exiting = null;
                Console.SetOut(saved);
                Console.SetError(savedErr);
            }
        }

        static string EntryFile()
        {
            var comp = Compiler.Compilation(Compiler.Trees());
            return comp.GetEntryPoint(default)?.Locations.FirstOrDefault()?.SourceTree?.FilePath;
        }

        static bool ProjectFile(string f)
        {
            var rel = Path.GetRelativePath(root, f).Replace('\\', '/');
            return !rel.StartsWith("../") && !rel.StartsWith("bfa_native/") && !rel.Contains("/obj/") && !rel.StartsWith("obj/");
        }

        static JsonNode Profile(JsonObject p)
        {
            NeedProject();
            var args = WorkloadArgs((JsonArray)p["run"]);
            // The methods that get no probe, by their place among all.
            var ins = new Instrument(null, EntryFile(), ((JsonArray)p["without"]).Select(k => (int)k).ToHashSet());
            var build = Compiler.Get("profile", () => Compiler.Trees().Select(t => ProjectFile(t.FilePath)
                ? t.WithRootAndOptions(ins.Visit(t.GetRoot()), t.Options) : t).ToList(), withProbe: true);
            Probe.Reset(ins.Methods.Count);
            return RunWorkload(build.Assembly, args, wall =>
            {
                Probe.End();
                double tick = 1.0 / Stopwatch.Frequency;
                var costs = Probe.Costs;
                var funcs = new JsonArray();
                for (int k = 0; k < ins.Methods.Count; k++)
                {
                    var r = Probe.Read(k);
                    if (r.Calls == 0) continue;
                    var m = ins.Methods[k];
                    funcs.Add(new JsonObject
                    {
                        ["k"] = k, ["function"] = m.Id, ["file"] = Path.GetRelativePath(root, m.File).Replace('\\', '/'), ["name"] = m.Name,
                        ["line"] = m.Line, ["portable"] = m.Portable, ["calls"] = r.Calls, ["self"] = r.Self * tick,
                        ["total"] = r.Total * tick,
                        ["callers"] = new JsonArray(r.Callers.Select(c => (JsonNode)new JsonArray(c.Key, c.Value)).ToArray()),
                    });
                }
                return new JsonObject
                {
                    ["wall_s"] = wall - costs.Lost * tick, ["timer_s"] = costs.Timer * tick, ["call_s"] = costs.Call * tick,
                    ["functions"] = funcs,
                };
            });
        }

        static JsonNode Capture(JsonObject p)
        {
            NeedProject();
            var args = WorkloadArgs((JsonArray)p["run"]);
            var functions = p["functions"].AsArray().Select(x => (string)x).ToList();
            int limit = (int)Num(p["limit"], 160);
            int maxElems = (int)Num(p["max_elems"], (1 << 16));
            var rng = new Random((int)(Num(p["seed"], 0) & 0x7FFFFFFF));
            var want = new Dictionary<string, int>();
            for (int i = 0; i < functions.Count; i++) want[functions[i]] = i;
            var samples = functions.Select(_ => new List<object[]>()).ToList();
            var seen = new long[functions.Count];
            var skipped = new long[functions.Count];
            var distinct = functions.Select(_ => new HashSet<(ulong, ulong)>()).ToList();
            var gate = new object();
            Probe.OnCapture = (id, a) =>
            {
                long size = 0;
                foreach (var x in a) size += Codec.Size(x, maxElems + 1L);
                if (size > maxElems || !a.All(x => Codec.Replayable(x))) { lock (gate) skipped[id]++; return true; }
                lock (gate)
                {
                    seen[id]++;
                    if (distinct[id].Count < 100_000)
                    {
                        var fp = new Codec.Fingerprint();
                        foreach (var x in a) fp.Add(x);
                        distinct[id].Add(fp.Value);
                    }
                    // Reservoir sampling; a kept call is copied now (the method may change its arrays) and
                    // encoded at the end.
                    int slot = samples[id].Count < limit ? -1 : (int)Math.Min(rng.NextInt64(seen[id]), int.MaxValue);
                    if (slot >= limit) return true;
                    var copy = a.Select(Codec.DeepCopy).ToArray();
                    if (slot < 0) samples[id].Add(copy);
                    else samples[id][slot] = copy;
                }
                return true;
            };
            var ins = new Instrument(want, null);
            var build = Compiler.Get("capture:" + string.Join(",", functions), () => Compiler.Trees().Select(t => ProjectFile(t.FilePath)
                ? t.WithRootAndOptions(ins.Visit(t.GetRoot()), t.Options) : t).ToList(), withProbe: true);
            try
            {
                return RunWorkload(build.Assembly, args, _ =>
                {
                    var so = new JsonObject();
                    var calls = new JsonObject();
                    var sk = new JsonObject();
                    var di = new JsonObject();
                    lock (gate)
                        for (int i = 0; i < functions.Count; i++)
                        {
                            so[functions[i]] = new JsonArray(samples[i]
                                .Select(x => (JsonNode)new JsonArray(x.Select(v => Codec.Enc(v)).ToArray())).ToArray());
                            calls[functions[i]] = seen[i];
                            sk[functions[i]] = skipped[i];
                            di[functions[i]] = distinct[i].Count;
                        }
                    return new JsonObject { ["samples"] = so, ["calls"] = calls, ["skipped"] = sk, ["distinct"] = di };
                });
            }
            finally { Probe.OnCapture = null; }
        }
    }
}
