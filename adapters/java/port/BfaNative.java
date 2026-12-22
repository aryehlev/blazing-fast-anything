package bfa_native;

import java.io.BufferedReader;
import java.io.FileInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.lang.reflect.Method;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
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
 * A kernel stands for one text of its method. Before the first call, the method's
 * bytecode (read from its class file; constants are part of it) is compared with
 * what javac made of the verified text: an edited method runs its own code until
 * it is ported again, and so does one that another compiler built. In a JVM
 * started for a debugger, which can replace a method while it runs (HotSwap),
 * every method stays Java.
 *
 * The project's build need not know this class: Build.java compiles it, and each
 * ported class finds bfa_native/ above its own class file or jar. A program that
 * is deployed without the project takes bfa_native/ along: next to its jar, or
 * anywhere with -Dbfa.native.dir. Without it every method stays Java.
 *
 * It reads _build/kernels.properties (written by Build.java, used only while
 * kernels.json is byte for byte what it was built from) and parses no JSON. CPU
 * extensions come from /proc/cpuinfo on Linux and, on macOS, from sysctl through
 * the kernel's own glue once it is loaded.
 *
 * Every program that uses a kernel pays for what this class does before the first
 * call. So it stays away from what a JVM takes long to set up: MessageDigest (all
 * security providers), String.format, file channels, and `+` on strings where no
 * message is made (javac makes it an invokedynamic call).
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
     * Java code must run. The caller (`holder`, the class's BfaKernels) loads it with
     * System.load, so the JVM binds its native methods, then calls linked().
     */
    public static synchronized String library(String function, Class<?> holder, String key) {
        try {
            if ("1".equals(System.getenv("BFA_DISABLE"))) {
                STATE.put(function, "disabled");
                return null;
            }
            if (editable()) {
                STATE.put(function, "code can change while it runs (a debugger): runs as Java");
                return null;
            }
            Properties p = built();
            if (p == null) {
                STATE.put(function, builtProblem);
                return null;
            }
            String k = join("kernel.", function, ".");
            String lib = p.getProperty(k.concat("lib"));
            if (lib == null) {
                STATE.put(function, "not built (" + function + " is not in _build/kernels.properties)");
                return null;
            }
            String arch = p.getProperty(k.concat("arch")), os = p.getProperty(k.concat("os"));
            if (!arch.equals(machineArch()) || !os.equals(machineOs())) {
                STATE.put(function, "unsupported-platform (built for " + arch + "/" + os + ")");
                return null;
            }
            if (!os.equals("macos")) {
                List<String> missing = missing(p.getProperty(k.concat("features"), ""));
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
            Class<?> top = holder;
            while (top.getDeclaringClass() != null) {
                top = top.getDeclaringClass();
            }
            List<String> codes = new ArrayList<>();
            codes(top, join(holder.getName().replace('.', '/'), ".", key, ".Z"), codes);
            if (codes.isEmpty() || !Arrays.asList(p.getProperty(k.concat("code"), "").split(" ")).containsAll(codes)) {
                STATE.put(function, "edited since its kernel was verified (or not compiled by javac): runs as Java");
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
            Method stats = holder.getDeclaredMethod(key.concat("$stats"), int.class);
            stats.setAccessible(true);
            stats.invoke(null, 0);
            if (machineOs().equals("macos")) {
                List<String> missing = missing(built().getProperty(join("kernel.", function, ".features"), ""));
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

    private static String join(String... parts) {
        StringBuilder sb = new StringBuilder();
        for (String p : parts) {
            sb.append(p);
        }
        return sb.toString();
    }

    private static byte[] read(Path path) throws IOException {
        try (InputStream in = new FileInputStream(path.toFile())) {
            return in.readAllBytes();
        }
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

    /** Whether the debugger's agent (-agentlib:jdwp) is loaded in this JVM. */
    private static boolean editable() throws Exception {
        if (machineOs().equals("linux")) {
            byte[] maps = read(Paths.get("/proc/self/maps"));
            return new String(maps, StandardCharsets.ISO_8859_1).contains("/libjdwp.");
        }
        Object options;
        try {   // by reflection: a project's module need not read java.management, nor an image have it
            Object bean = Class.forName("java.lang.management.ManagementFactory").getMethod("getRuntimeMXBean")
                    .invoke(null);
            options = Class.forName("java.lang.management.RuntimeMXBean").getMethod("getInputArguments").invoke(bean);
        } catch (ClassNotFoundException e) {
            options = Arrays.toString(ProcessHandle.current().info().arguments().orElse(new String[0]));
        }
        return options.toString().contains("jdwp");
    }

    // ------------------------------------------------------------- bytecode
    /** The fingerprints of the methods in c and the classes inside it that call the kernel of `gate`: the ported one,
     *  and any copy of it. */
    private static void codes(Class<?> c, String gate, List<String> out) throws Exception {
        String name = c.getName();
        try (InputStream in = c.getResourceAsStream(name.substring(name.lastIndexOf('.') + 1).concat(".class"))) {
            if (in == null) {
                throw new IllegalStateException("no class file for " + name + " to compare its code with");
            }
            out.addAll(fingerprints(in.readAllBytes(), null, gate));
        }
        for (Class<?> inner : c.getDeclaredClasses()) {
            codes(inner, gate, out);
        }
    }

    /**
     * A hash of the bytecode of `method` (name and descriptor, as `f([DD)I`) or, for null, of each method that reads
     * the field `gate`. Constants and jump targets count by value: where the class keeps its constants does not
     * matter. A leading `if (gate) { ... }` block, the call to the kernel, is not part of it.
     */
    static List<String> fingerprints(byte[] classFile, String method, String gate) throws Exception {
        ByteBuffer b = ByteBuffer.wrap(classFile);
        int[] pool = new int[u2(b, 8)];
        int p = 10;
        for (int i = 1; i < pool.length; i++) {
            pool[i] = p;
            int tag = b.get(p);
            p += tag == 1 ? 3 + u2(b, p + 1) : tag == 5 || tag == 6 ? 9 : tag == 15 ? 4
                    : tag == 7 || tag == 8 || tag == 16 || tag == 19 || tag == 20 ? 3 : 5;
            if (tag == 5 || tag == 6) {
                i++;    // a long or a double takes two places
            }
        }
        int field = 0;  // the constant that names the gate
        for (int i = 1; i < pool.length && field == 0; i++) {
            field = pool[i] > 0 && b.get(pool[i]) == 9 && constant(b, pool, i).equals(gate) ? i : 0;
        }
        List<String> out = new ArrayList<>();
        if (method == null && field == 0) {
            return out;
        }
        p += 6;         // flags, class, superclass
        p += 2 + 2 * u2(b, p);
        for (int kind = 0; kind < 2; kind++) {      // fields, methods
            int members = u2(b, p);
            p += 2;
            for (; members > 0; members--) {
                boolean named = kind == 1 && (method == null
                        || method.equals(constant(b, pool, u2(b, p + 2)).concat(constant(b, pool, u2(b, p + 4)))));
                int attributes = u2(b, p + 6);
                p += 8;
                for (; attributes > 0; attributes--) {
                    if (named && constant(b, pool, u2(b, p)).equals("Code")
                            && (method != null || reads(b, p + 14, b.getInt(p + 10), field))) {
                        out.add(sha256(code(b, pool, p + 10, field).getBytes(StandardCharsets.UTF_8)).substring(0, 32));
                    }
                    p += 6 + b.getInt(p + 2);
                }
            }
        }
        return out;
    }

    /** Whether the code at start has a getstatic of the field. */
    private static boolean reads(ByteBuffer b, int start, int length, int field) {
        for (int at = start; at < start + length; at += size(b, at, start)) {
            if (b.get(at) == (byte) 0xB2 && u2(b, at + 1) == field) {
                return true;
            }
        }
        return false;
    }

    private static String code(ByteBuffer b, int[] pool, int p, int field) {
        int start = p + 4, end = start + b.getInt(p), body = start;
        if (field != 0 && b.get(start) == (byte) 0xB2 && u2(b, start + 1) == field && b.get(start + 3) == (byte) 0x99) {
            body = start + 3 + b.getShort(start + 4);       // getstatic gate; ifeq body
        }
        int[] number = new int[end - start + 1];    // of the instruction at each address, from 1 on
        int n = 0;
        for (int at = body; at < end; at += size(b, at, start)) {
            number[at - start] = ++n;
        }
        number[end - start] = n + 1;
        StringBuilder s = new StringBuilder();
        for (int at = body; at < end; at += size(b, at, start)) {
            int op = b.get(at) & 0xFF, next = at + size(b, at, start);
            if (op == 0x12) {                                                   // ldc
                s.append("ldc ").append(constant(b, pool, b.get(at + 1) & 0xFF));
            } else if (op == 0x13 || op == 0x14) {                              // ldc_w, ldc2_w
                s.append("ldc ").append(constant(b, pool, u2(b, at + 1)));
            } else if (op >= 0xB2 && op <= 0xC5 && op != 0xC4 && next - at > 2) {   // fields, methods, classes
                s.append(op).append(' ').append(constant(b, pool, u2(b, at + 1)));
                for (int i = at + 3; i < next; i++) {
                    s.append(' ').append(b.get(i));
                }
            } else if (op >= 0x99 && op <= 0xA8 || op == 0xC6 || op == 0xC7) {  // jumps
                s.append(op).append(" to ").append(number[at - start + b.getShort(at + 1)]);
            } else if (op == 0xC8 || op == 0xC9) {                              // goto_w, jsr_w
                s.append(op - 33).append(" to ").append(number[at - start + b.getInt(at + 1)]);
            } else if (op == 0xAA || op == 0xAB) {                              // tableswitch, lookupswitch
                int q = operands(at, start);
                s.append(op).append(" to ").append(number[at - start + b.getInt(q)]);
                for (int i = q + 4; i < next; i += 4) {
                    boolean jump = op == 0xAA ? i >= q + 12 : i >= q + 8 && (i - q) % 8 == 4;
                    s.append(' ').append(jump ? number[at - start + b.getInt(i)] : b.getInt(i));
                }
            } else {
                for (int i = at; i < next; i++) {
                    s.append(b.get(i) & 0xFF).append(' ');
                }
            }
            s.append('\n');
        }
        for (int i = 0, at = end + 2; i < u2(b, end); i++, at += 8) {           // the exception table
            s.append("catch ").append(number[u2(b, at)]).append(' ').append(number[u2(b, at + 2)]).append(' ')
                    .append(number[u2(b, at + 4)]).append(' ')
                    .append(u2(b, at + 6) == 0 ? "any" : constant(b, pool, u2(b, at + 6))).append('\n');
        }
        return s.toString();
    }

    private static int u2(ByteBuffer b, int p) {
        return b.getShort(p) & 0xFFFF;
    }

    private static String constant(ByteBuffer b, int[] pool, int index) {
        int p = pool[index], tag = b.get(p);
        switch (tag) {
            case 1:
                return new String(b.array(), p + 3, u2(b, p + 1), StandardCharsets.UTF_8);
            case 3:
            case 4:
                return join(Integer.toString(tag), ":", Integer.toString(b.getInt(p + 1)));
            case 5:
            case 6:
                return join(Integer.toString(tag), ":", Long.toString(b.getLong(p + 1)));
            case 7:
                return constant(b, pool, u2(b, p + 1));
            case 8:
            case 16:
            case 19:
            case 20:
                return join(Integer.toString(tag), ":", constant(b, pool, u2(b, p + 1)));
            case 15:
                return join(Integer.toString(tag), ":", Integer.toString(b.get(p + 1)), constant(b, pool, u2(b, p + 2)));
            case 17:
            case 18:
                return join(Integer.toString(tag), ":", Integer.toString(u2(b, p + 1)), constant(b, pool, u2(b, p + 3)));
            default:    // a field, a method, a name and its type
                return join(constant(b, pool, u2(b, p + 1)), ".", constant(b, pool, u2(b, p + 3)));
        }
    }

    /** Where the operands of the switch at p start: at a multiple of four from the start of the code. */
    private static int operands(int p, int start) {
        return start + (p - start + 4 & ~3);
    }

    /** The length of the instruction at p. */
    private static int size(ByteBuffer b, int p, int start) {
        int op = b.get(p) & 0xFF;
        if (op == 0xAA) {
            int q = operands(p, start);
            return q + 12 + 4 * (b.getInt(q + 8) - b.getInt(q + 4) + 1) - p;
        }
        if (op == 0xAB) {
            int q = operands(p, start);
            return q + 8 + 8 * b.getInt(q + 4) - p;
        }
        if (op == 0xC4) {
            return b.get(p + 1) == (byte) 0x84 ? 6 : 4;
        }
        if (op == 0x10 || op == 0x12 || op >= 0x15 && op <= 0x19 || op >= 0x36 && op <= 0x3A || op == 0xA9
                || op == 0xBC) {
            return 2;
        }
        if (op == 0x11 || op == 0x13 || op == 0x14 || op == 0x84 || op >= 0x99 && op <= 0xA8 || op >= 0xB2 && op <= 0xB8
                || op == 0xBB || op == 0xBD || op == 0xC0 || op == 0xC1 || op == 0xC6 || op == 0xC7) {
            return 3;
        }
        return op == 0xC5 ? 4 : op == 0xB9 || op == 0xBA || op == 0xC8 || op == 0xC9 ? 5 : 1;
    }

    // ---------------------------------------------------------------- build
    private static Properties built() throws Exception {
        if (built != null || builtProblem != null) {
            return built;
        }
        Path dir = locate();
        if (dir == null) {
            builtProblem = "not found (no bfa_native/kernels.json above the classes, or in a folder open to everyone; set -Dbfa.native.dir)";
            return null;
        }
        Path props = dir.resolve("_build").resolve("kernels.properties");
        if (!Files.isRegularFile(props)) {
            builtProblem = "not built (run: java bfa_native/Build.java)";
            return null;
        }
        Properties p = new Properties();
        try (InputStream in = new FileInputStream(props.toFile())) {
            p.load(in);
        }
        if (!sha256(read(dir.resolve("kernels.json"))).equals(p.getProperty("sha"))) {
            builtProblem = "stale build (kernels.json changed since; run: java bfa_native/Build.java)";
            return null;
        }
        p.setProperty("dir", dir.toString());
        built = p;
        return p;
    }

    /**
     * bfa_native/: -Dbfa.native.dir, else above this class's code. Never the working directory: a program started in
     * another's folder must not load its libraries.
     */
    private static Path locate() {
        String set = System.getProperty("bfa.native.dir");
        if (set != null && !set.isEmpty()) {
            Path d = Paths.get(set).toAbsolutePath();
            return Files.isRegularFile(d.resolve("kernels.json")) ? d : null;
        }
        Path code;
        try {
            code = Paths.get(BfaNative.class.getProtectionDomain().getCodeSource().getLocation().toURI());
        } catch (Exception | Error e) {
            return null;    // no code source, or a jar in a jar
        }
        for (Path d = code.toAbsolutePath(); d != null; d = d.getParent()) {
            Path cand = d.resolve("bfa_native");
            if (Files.isRegularFile(cand.resolve("kernels.json"))) {
                return shared(d) ? null : cand;
            }
        }
        return null;
    }

    /** Whether d is a folder like /tmp: open to everyone, and what is in it may be anybody's. */
    private static boolean shared(Path d) {
        try {
            return ((int) Files.getAttribute(d, "unix:mode") & 01002) == 01002;
        } catch (Exception | Error e) {
            return true;
        }
    }

    private static final int[] ROUND = {
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
        0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
        0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
        0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
        0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
        0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
        0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
    };

    /** The SHA-256 of data in hexadecimal digits. */
    static String sha256(byte[] data) {
        int[] h = {0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19};
        ByteBuffer m = ByteBuffer.allocate((data.length + 72) / 64 * 64);
        m.put(data).put((byte) 0x80).putLong(m.capacity() - 8, data.length * 8L);
        int[] w = new int[64], s = new int[8];
        for (int at = 0; at < m.capacity(); at += 64) {
            System.arraycopy(h, 0, s, 0, 8);
            for (int i = 0; i < 64; i++) {
                if (i < 16) {
                    w[i] = m.getInt(at + 4 * i);
                } else {
                    int x = w[i - 15], y = w[i - 2];
                    w[i] = w[i - 16] + w[i - 7] + (turn(x, 7) ^ turn(x, 18) ^ x >>> 3) + (turn(y, 17) ^ turn(y, 19) ^ y >>> 10);
                }
                int a = s[0], e = s[4];
                int t = s[7] + (turn(e, 6) ^ turn(e, 11) ^ turn(e, 25)) + (e & s[5] ^ ~e & s[6]) + ROUND[i] + w[i];
                System.arraycopy(s, 0, s, 1, 7);
                s[4] += t;
                s[0] = t + (turn(a, 2) ^ turn(a, 13) ^ turn(a, 22)) + (a & s[2] ^ a & s[3] ^ s[2] & s[3]);
            }
            for (int i = 0; i < 8; i++) {
                h[i] += s[i];
            }
        }
        StringBuilder sb = new StringBuilder();
        for (int x : h) {
            for (int bit = 28; bit >= 0; bit -= 4) {
                sb.append("0123456789abcdef".charAt(x >>> bit & 15));
            }
        }
        return sb.toString();
    }

    private static int turn(int x, int by) {
        return x >>> by | x << 32 - by;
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
            try (BufferedReader r = new BufferedReader(new InputStreamReader(new FileInputStream("/proc/cpuinfo"),
                                                                             StandardCharsets.UTF_8))) {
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
                    byte[] v = sysctl("hw.optional.".concat(f[1]));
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
