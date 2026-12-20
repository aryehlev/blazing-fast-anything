package bfa_native;

import java.io.BufferedReader;
import java.io.InputStream;
import java.lang.reflect.Method;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Properties;
import java.util.Set;

/**
 * Native kernels for this project, generated and verified by BlazinglyFastAnything.
 *
 * Each kernel in kernels.json replaces one static Java method. The kernel is the
 * verified assembly in kernels/&lt;symbol&gt;/kernel.s; the boundary glue (glue.s, also
 * assembly) implements the JNI native methods of the class's nested BfaKernels
 * class, checks and converts the arguments and, for any input the kernel does
 * not handle, answers "fallback": the Java method then runs its own code with the
 * untouched arguments. Behaviour is unchanged; only speed differs.
 *
 *     java bfa_native/Build.java    # assemble and link (clang, cc or gcc as driver)
 *     BFA_DISABLE=1                 # run the original Java everywhere
 *
 * A kernel runs only on the platform it was verified for, and only if this CPU
 * has every instruction-set extension its assembly may use. Otherwise, or if a
 * kernel is not built, its build is older than kernels.json, or it fails to
 * load, the method stays Java. Nothing here throws.
 *
 * This class must be compiled with the project (bfa_native/ as a source root, or
 * this file copied into the source tree); without it every method stays Java.
 * It reads _build/kernels.properties (written by Build.java, used only while
 * kernels.json is byte for byte what it was built from) and parses no JSON. CPU
 * extensions come from /proc/cpuinfo on Linux and, on macOS, from sysctl through
 * the kernel's own glue once it is loaded.
 */
public final class BfaNative {
    // macOS reports CPU features through sysctl, under other names: {cpuinfo name, macOS name}. x86-64
    // names are words of machdep.cpu.{features,leaf7_features,extfeatures}; AArch64 names are
    // hw.optional.<name> keys set to 1.
    private static final String[][] DARWIN_X86 = {
        {"pni", "SSE3"}, {"ssse3", "SSSE3"}, {"sse4_1", "SSE4.1"}, {"sse4_2", "SSE4.2"}, {"popcnt", "POPCNT"},
        {"cx16", "CX16"}, {"lahf_lm", "LAHF"}, {"movbe", "MOVBE"}, {"avx", "AVX1.0"}, {"avx2", "AVX2"},
        {"fma", "FMA"}, {"f16c", "F16C"}, {"bmi1", "BMI1"}, {"bmi2", "BMI2"}, {"abm", "LZCNT"},
        {"avx512f", "AVX512F"}, {"avx512dq", "AVX512DQ"}, {"avx512bw", "AVX512BW"}, {"avx512vl", "AVX512VL"},
        {"avx512cd", "AVX512CD"}, {"avx512ifma", "AVX512IFMA"}, {"avx512vbmi", "AVX512VBMI"}, {"aes", "AES"},
        {"pclmulqdq", "PCLMULQDQ"}, {"sha_ni", "SHA"}, {"adx", "ADX"}, {"rdrand", "RDRAND"},
        {"rdseed", "RDSEED"}, {"3dnowprefetch", "PREFETCHW"},
    };
    private static final String[][] DARWIN_ARM = {
        {"asimddp", "arm.FEAT_DotProd"}, {"asimdhp", "arm.FEAT_FP16"}, {"fphp", "arm.FEAT_FP16"},
        {"i8mm", "arm.FEAT_I8MM"}, {"bf16", "arm.FEAT_BF16"}, {"asimdrdm", "arm.FEAT_RDM"},
        {"crc32", "armv8_crc32"}, {"crc32", "arm.FEAT_CRC32"}, {"atomics", "arm.FEAT_LSE"},
        {"atomics", "armv8_1_atomics"}, {"aes", "arm.FEAT_AES"}, {"pmull", "arm.FEAT_PMULL"},
        {"sha1", "arm.FEAT_SHA1"}, {"sha2", "arm.FEAT_SHA256"}, {"lrcpc", "arm.FEAT_LRCPC"},
        {"sha3", "arm.FEAT_SHA3"}, {"sha3", "armv8_2_sha3"}, {"sha512", "arm.FEAT_SHA512"},
        {"sha512", "armv8_2_sha512"}, {"jscvt", "arm.FEAT_JSCVT"}, {"fcma", "arm.FEAT_FCMA"},
        {"fcma", "armv8_3_compnum"}, {"frint", "arm.FEAT_FRINTTS"}, {"sve", "arm.FEAT_SVE"},
        {"sve2", "arm.FEAT_SVE2"},
    };

    private static final Map<String, String> STATE = new LinkedHashMap<>();
    private static final Map<String, Method> STATS = new LinkedHashMap<>();
    private static Properties built;
    private static String builtProblem;
    private static Set<String> features;

    private BfaNative() {
    }

    /**
     * The absolute path of the library with `function`'s kernel, or null when the
     * Java code must run. The caller (the class's BfaKernels) loads it with
     * System.load, so the JVM binds its native methods, then calls linked().
     */
    public static synchronized String library(String function) {
        try {
            if ("1".equals(System.getenv("BFA_DISABLE"))) {
                STATE.put(function, "disabled");
                return null;
            }
            Properties p = built();
            if (p == null) {
                STATE.put(function, builtProblem);
                return null;
            }
            String k = "kernel." + function + ".";
            String lib = p.getProperty(k + "lib");
            if (lib == null) {
                STATE.put(function, "not built (" + function + " is not in _build/kernels.properties)");
                return null;
            }
            String arch = p.getProperty(k + "arch"), os = p.getProperty(k + "os");
            if (!arch.equals(machineArch()) || !os.equals(machineOs())) {
                STATE.put(function, "unsupported-platform (built for " + arch + "/" + os + ")");
                return null;
            }
            if (!os.equals("macos")) {
                List<String> missing = missing(p.getProperty(k + "features", ""));
                if (!missing.isEmpty()) {
                    STATE.put(function, "unsupported-cpu (missing " + String.join(" ", missing) + ")");
                    return null;
                }
            }
            Path path = Paths.get(p.getProperty("dir"), "_build", lib);
            if (!Files.isRegularFile(path)) {
                STATE.put(function, "not built (" + lib + " is missing)");
                return null;
            }
            STATE.put(function, "load failed");
            return path.toAbsolutePath().toString();
        } catch (Throwable e) {
            STATE.put(function, "error: " + e);
            return null;
        }
    }

    /**
     * After System.load: binds `key$stats` (which proves the JVM found the glue's
     * native methods) and, on macOS, checks the CPU now that sysctl is reachable.
     * True when the kernel may run.
     */
    public static synchronized boolean linked(String function, Class<?> holder, String key) {
        try {
            Method stats = holder.getDeclaredMethod(key + "$stats", int.class);
            stats.setAccessible(true);
            stats.invoke(null, 0);
            if (machineOs().equals("macos")) {
                List<String> missing = missing(built().getProperty("kernel." + function + ".features", ""));
                if (!missing.isEmpty()) {
                    STATE.put(function, "unsupported-cpu (missing " + String.join(" ", missing) + ")");
                    return false;
                }
            }
            STATS.put(function, stats);
            STATE.put(function, "native");
            return true;
        } catch (Throwable e) {
            STATE.put(function, "not linked: " + e);
            return false;
        }
    }

    /** {function: {"state", "calls", "fallbacks"}} as JSON, for every kernel looked up so far. */
    public static synchronized String status() {
        StringBuilder sb = new StringBuilder("{");
        for (Map.Entry<String, String> e : STATE.entrySet()) {
            if (sb.length() > 1) {
                sb.append(", ");
            }
            sb.append(quote(e.getKey())).append(": {\"state\": ").append(quote(e.getValue()));
            Method m = STATS.get(e.getKey());
            if (m != null) {
                try {
                    sb.append(", \"calls\": ").append(m.invoke(null, 0));
                    sb.append(", \"fallbacks\": ").append(m.invoke(null, 1));
                } catch (ReflectiveOperationException x) {
                    // no counts
                }
            }
            sb.append('}');
        }
        return sb.append('}').toString();
    }

    private static String quote(String s) {
        StringBuilder sb = new StringBuilder("\"");
        for (char c : s.toCharArray()) {
            if (c == '"' || c == '\\') {
                sb.append('\\').append(c);
            } else if (c < 0x20) {
                sb.append(String.format("\\u%04x", (int) c));
            } else {
                sb.append(c);
            }
        }
        return sb.append('"').toString();
    }

    // ---------------------------------------------------------------- build
    private static Properties built() throws Exception {
        if (built != null || builtProblem != null) {
            return built;
        }
        Path dir = locate();
        if (dir == null) {
            builtProblem = "not found (no bfa_native/kernels.json above the working directory or the classes; "
                    + "set -Dbfa.native.dir)";
            return null;
        }
        Path props = dir.resolve("_build").resolve("kernels.properties");
        if (!Files.isRegularFile(props)) {
            builtProblem = "not built (run: java bfa_native/Build.java)";
            return null;
        }
        Properties p = new Properties();
        try (InputStream in = Files.newInputStream(props)) {
            p.load(in);
        }
        String sha = hex(MessageDigest.getInstance("SHA-256").digest(Files.readAllBytes(dir.resolve("kernels.json"))));
        if (!sha.equals(p.getProperty("sha"))) {
            builtProblem = "stale build (kernels.json changed since; run: java bfa_native/Build.java)";
            return null;
        }
        p.setProperty("dir", dir.toString());
        built = p;
        return p;
    }

    /** bfa_native/: -Dbfa.native.dir, else above this class's code, else above the working directory. */
    private static Path locate() {
        String set = System.getProperty("bfa.native.dir");
        if (set != null && !set.isEmpty()) {
            Path d = Paths.get(set).toAbsolutePath();
            return Files.isRegularFile(d.resolve("kernels.json")) ? d : null;
        }
        List<Path> starts = new ArrayList<>();
        try {
            starts.add(Paths.get(BfaNative.class.getProtectionDomain().getCodeSource().getLocation().toURI()));
        } catch (Exception | Error e) {
            // no code source
        }
        starts.add(Paths.get(System.getProperty("user.dir")));
        for (Path s : starts) {
            for (Path d = s.toAbsolutePath(); d != null; d = d.getParent()) {
                Path cand = d.resolve("bfa_native");
                if (Files.isRegularFile(cand.resolve("kernels.json"))) {
                    return cand;
                }
            }
        }
        return null;
    }

    private static String hex(byte[] b) {
        StringBuilder sb = new StringBuilder();
        for (byte x : b) {
            sb.append(String.format("%02x", x & 0xFF));
        }
        return sb.toString();
    }

    // ---------------------------------------------------------------- machine
    static String machineArch() {
        String a = System.getProperty("os.arch", "").toLowerCase(Locale.ROOT);
        switch (a) {
            case "amd64":
            case "x86_64":
            case "x64":
                return "x86_64";
            case "aarch64":
            case "arm64":
                return "aarch64";
            default:
                return a;
        }
    }

    static String machineOs() {
        String o = System.getProperty("os.name", "").toLowerCase(Locale.ROOT);
        return o.startsWith("mac") || o.contains("darwin") ? "macos" : o.startsWith("linux") ? "linux" : o;
    }

    private static List<String> missing(String need) {
        List<String> out = new ArrayList<>();
        if (need == null || need.isBlank()) {
            return out;
        }
        Set<String> have = cpuFeatures();
        for (String f : need.trim().split("\\s+")) {
            if (!have.contains(f)) {
                out.add(f);
            }
        }
        return out;
    }

    private static Set<String> cpuFeatures() {
        if (features != null) {
            return features;
        }
        Set<String> out = new HashSet<>();
        if (machineOs().equals("macos")) {
            darwinFeatures(out);
        } else {
            try (BufferedReader r = Files.newBufferedReader(Paths.get("/proc/cpuinfo"), StandardCharsets.UTF_8)) {
                String line;
                while ((line = r.readLine()) != null) {
                    int c = line.indexOf(':');
                    if (c < 0) {
                        continue;
                    }
                    String key = line.substring(0, c).trim();
                    if (key.equals("flags") || key.equals("Features")) {
                        out.addAll(Arrays.asList(line.substring(c + 1).trim().split("\\s+")));
                        break;
                    }
                }
            } catch (Exception e) {
                // unknown: kernels that need an extension stay Java
            }
        }
        features = out;
        return out;
    }

    /** sysctlbyname through the loaded glue (macOS only): the value's bytes copied into out, its length, or -1. */
    private static native int sysctl0(byte[] name, byte[] out);

    private static byte[] sysctl(String name) {
        byte[] out = new byte[512];
        int n = sysctl0(name.getBytes(StandardCharsets.US_ASCII), out);
        return n < 0 ? null : Arrays.copyOf(out, n);
    }

    private static void darwinFeatures(Set<String> out) {
        try {
            if (machineArch().equals("x86_64")) {
                Set<String> words = new HashSet<>();
                for (String n : new String[]{"machdep.cpu.features", "machdep.cpu.leaf7_features",
                                             "machdep.cpu.extfeatures"}) {
                    byte[] v = sysctl(n);
                    if (v != null) {
                        String s = new String(v, StandardCharsets.US_ASCII);
                        int z = s.indexOf('\0');
                        words.addAll(Arrays.asList((z >= 0 ? s.substring(0, z) : s).toUpperCase(Locale.ROOT)
                                .trim().split("\\s+")));
                    }
                }
                for (String[] f : DARWIN_X86) {
                    if (words.contains(f[1])) {
                        out.add(f[0]);
                    }
                }
            } else {
                for (String[] f : DARWIN_ARM) {
                    byte[] v = sysctl("hw.optional." + f[1]);
                    long x = 0;
                    for (int i = 0; v != null && i < v.length && i < 8; i++) {
                        x |= (long) (v[i] & 0xFF) << (8 * i);
                    }
                    if (v != null && x == 1) {
                        out.add(f[0]);
                    }
                }
            }
        } catch (Throwable e) {
            // unknown: kernels that need an extension stay Java
        }
    }
}
