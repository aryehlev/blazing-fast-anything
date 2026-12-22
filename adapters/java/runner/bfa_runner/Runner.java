package bfa_runner;

import javax.tools.Diagnostic;
import javax.tools.DiagnosticCollector;
import javax.tools.JavaCompiler;
import javax.tools.JavaFileObject;
import javax.tools.StandardJavaFileManager;
import javax.tools.ToolProvider;
import java.io.BufferedReader;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.lang.reflect.Modifier;
import java.math.BigInteger;
import java.net.URL;
import java.net.URLClassLoader;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.nio.file.StandardCopyOption;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashMap;
import java.util.HexFormat;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.HashSet;
import java.util.Set;
import java.util.function.Consumer;
import java.util.jar.Attributes;
import java.util.jar.JarEntry;
import java.util.jar.JarOutputStream;
import java.util.jar.Manifest;
import jdk.jfr.consumer.RecordedEvent;
import jdk.jfr.consumer.RecordedFrame;
import jdk.jfr.consumer.RecordedMethod;
import jdk.jfr.consumer.RecordedStackTrace;
import jdk.jfr.consumer.RecordingFile;
import java.util.stream.Stream;

/**
 * BFA runner for Java: runs the project's code for BFA's Java adapter
 * (bfa_adapter.py). The protocol is in adapters/common/bfa_host.py: JSON
 * lines on the file descriptors named by BFA_RUNNER_FDS. The adapter enforces
 * timeouts by killing this process, so nothing here interrupts user code.
 *
 * The project's sources are compiled (javax.tools, in process) into a cache
 * under the session's state directory and loaded in their own class loader.
 * A native candidate is loaded the way a port loads it: through a class
 * whose binary name is the one its JNI glue was generated for
 * (pkg.Outer$BfaKernels), defined in a fresh class loader per library.
 * Workloads run as the developer wrote them (the adapter starts them): this
 * runner reads their JFR recordings (jfr) and builds the capture agent
 * (agent, bfa_runner.Agent) and the instrumented classes it swaps in
 * (instrument).
 */
public final class Runner {
    static final long DOUBLE_FALLBACK = 0x7ff8bfa0fa11bac5L;
    static final long LONG_FALLBACK = 0x8000bfa0fa11bac5L;
    static final long EXACT = 1L << 53;
    static final List<String> SKIP_DIRS = List.of("target", "build", "out", "bin", "node_modules", "test", "tests",
            "_build", "testing");

    static String pending;   // library path a holder class loads in its static initializer

    final String root;
    final Path state;
    final List<String> extraCp = new ArrayList<>();
    OutputStream out;
    Path classes;
    Path plainClasses;      // without local variable tables, made when asked for
    String classesKey;
    URLClassLoader project;
    final Map<String, Corpus> corpora = new HashMap<>();
    final Map<String, List<Object>> cases = new HashMap<>();
    final Map<String, Impl> natives = new HashMap<>();
    final Map<String, byte[]> holderBytes = new HashMap<>();
    final Map<String, Impl> mutants = new HashMap<>();
    int seq;

    /** Called from a candidate's holder class (static initializer). */
    public static String pendingLib() {
        return pending;
    }

    Runner(String root, Path state) {
        this.root = root;
        this.state = state;
        System.setProperty("bfa.native.dir", new File(root, "bfa_native").getPath());   // the classes are in `state`
        String cp = System.getenv("BFA_JAVA_CLASSPATH");
        if (cp != null && !cp.isEmpty()) {
            for (String p : cp.split(File.pathSeparator)) {
                extraCp.add(new File(root, p).getAbsolutePath());
            }
        }
    }

    public static void main(String[] args) throws Exception {
        String[] fds = System.getenv("BFA_RUNNER_FDS").split(",");
        String root = new File(".").getCanonicalPath();
        String st = System.getProperty("bfa.state");
        Path state = Paths.get(st != null ? st : System.getProperty("java.io.tmpdir"), "bfa-java");
        Files.createDirectories(state);
        Runner r = new Runner(root, state);
        r.serve(new FileInputStream("/dev/fd/" + fds[0].trim()), new FileOutputStream("/dev/fd/" + fds[1].trim()));
    }

    void serve(FileInputStream in, OutputStream o) throws IOException {
        out = o;
        BufferedReader br = new BufferedReader(new InputStreamReader(in, StandardCharsets.UTF_8));
        String line;
        while ((line = br.readLine()) != null) {
            if (line.isBlank()) {
                continue;
            }
            @SuppressWarnings("unchecked")
            Map<String, Object> req = (Map<String, Object>) Json.parse(line);
            Object id = req.get("id");
            String method = (String) req.get("method");
            @SuppressWarnings("unchecked")
            Map<String, Object> p = (Map<String, Object>) req.getOrDefault("params", new LinkedHashMap<>());
            try {
                Object result = dispatch(method, p == null ? new LinkedHashMap<>() : p,
                        item -> write(Json.map("id", id, "item", item)));
                write(Json.map("id", id, "result", result));
            } catch (Throwable e) {
                Throwable c = e instanceof InvocationTargetException ? e.getCause() : e;
                write(Json.map("id", id, "error", c.getClass().getSimpleName() + ": " + c.getMessage()));
            }
        }
    }

    synchronized void write(Map<String, Object> m) {
        try {
            out.write((Json.write(m) + "\n").getBytes(StandardCharsets.UTF_8));
            out.flush();
        } catch (IOException e) {
            throw new RuntimeException(e);
        }
    }

    Object dispatch(String method, Map<String, Object> p, Consumer<Object> item) throws Throwable {
        switch (method) {
            case "hello":
                return Json.map("runtime", "java", "version", System.getProperty("java.version"),
                        "vm", System.getProperty("java.vm.name"));
            case "parse":
                return Front.parse(root, strings(p.get("files")), classpathFor(false), (String) p.get("text"));
            case "compile":
                ensureCompiled();
                return Json.map("classes", classes.toString());
            case "code":
                return code(p);
            case "load_corpus":
                return loadCorpus(p);
            case "drop":
                corpora.remove((String) p.get("id"));
                cases.remove((String) p.get("id"));
                return Json.map();
            case "execute":
                return execute(p, item);
            case "bench":
                return bench(p);
            case "load_cases":
                cases.put((String) p.get("id"), list(p.get("cases")));
                return Json.map("cases", list(p.get("cases")).size());
            case "run_cases":
                return runCases(p, item);
            case "native_status":
                return nativeStatus();
            case "compile_check":
                return compileCheck(p);
            case "instrument":
                return instrument(p);
            case "agent":
                return Json.map("jar", agentJar());
            case "jfr":
                return jfr(strings(p.get("files")));
            default:
                throw new IllegalArgumentException("unknown method " + method);
        }
    }

    // ------------------------------------------------------------ compiling
    static List<String> strings(Object o) {
        List<String> out = new ArrayList<>();
        if (o != null) {
            for (Object x : list(o)) {
                out.add((String) x);
            }
        }
        return out;
    }

    @SuppressWarnings("unchecked")
    static List<Object> list(Object o) {
        return (List<Object>) o;
    }

    @SuppressWarnings("unchecked")
    static Map<String, Object> obj(Object o) {
        return (Map<String, Object>) o;
    }

    List<String> classpathFor(boolean withProject) {
        List<String> cp = new ArrayList<>(extraCp);
        if (withProject && classes != null) {
            cp.add(0, classes.toString());
        }
        return cp;
    }

    /** Every .java file of the project (relative paths), tests and build outputs excluded. */
    List<String> sources() throws IOException {
        List<String> out = new ArrayList<>();
        Path base = Paths.get(root);
        try (Stream<Path> s = Files.walk(base)) {
            s.filter(f -> f.toString().endsWith(".java") && Files.isRegularFile(f)).forEach(f -> {
                Path rel = base.relativize(f);
                String name = f.getFileName().toString();
                if (name.endsWith("Test.java") || name.endsWith("Tests.java") || name.equals("module-info.java")) {
                    return;  // as bfa_adapter.py: tests need JUnit, a module cannot see the runner
                }
                for (int k = 0; k < rel.getNameCount() - 1; k++) {
                    String seg = rel.getName(k).toString();
                    if (seg.startsWith(".") || SKIP_DIRS.contains(seg)) {
                        return;
                    }
                }
                out.add(rel.toString().replace(File.separatorChar, '/'));
            });
        }
        out.sort(null);
        return out;
    }

    static String sha256(byte[]... parts) throws Exception {
        MessageDigest md = MessageDigest.getInstance("SHA-256");
        for (byte[] b : parts) {
            md.update(b);
            md.update((byte) 0);
        }
        return HexFormat.of().formatHex(md.digest());
    }

    /** Compile the project once per distinct source tree (cached on disk). */
    void ensureCompiled() throws Exception {
        List<String> files = sources();
        List<byte[]> parts = new ArrayList<>();
        parts.add(System.getProperty("java.version").getBytes(StandardCharsets.UTF_8));
        parts.add(String.join(File.pathSeparator, extraCp).getBytes(StandardCharsets.UTF_8));
        for (String f : files) {
            parts.add(f.getBytes(StandardCharsets.UTF_8));
            parts.add(Files.readAllBytes(Paths.get(root, f)));
        }
        String key = sha256(parts.toArray(new byte[0][])).substring(0, 20);
        if (key.equals(classesKey)) {
            return;
        }
        Path dir = compiled(files, "classes-" + key, "-g");
        plainClasses = null;
        classes = dir;
        classesKey = key;
        List<URL> urls = new ArrayList<>();
        urls.add(dir.toUri().toURL());
        for (String c : extraCp) {
            urls.add(new File(c).toURI().toURL());
        }
        project = new URLClassLoader(urls.toArray(new URL[0]), Runner.class.getClassLoader());
        natives.clear();
        mutants.clear();
    }

    /** The project's classes, compiled into `name` under the state directory unless they are there. */
    private Path compiled(List<String> files, String name, String debug) throws IOException {
        Path dir = state.resolve(name);
        if (!Files.isDirectory(dir)) {
            Path tmp = Files.createTempDirectory(state, "compile-");
            List<String> abs = new ArrayList<>();
            for (String f : files) {
                abs.add(Paths.get(root, f).toString());
            }
            String err = compile(abs, tmp, extraCp, debug);
            if (err != null) {
                throw new IllegalStateException("the project does not compile:\n" + err);
            }
            try {
                Files.move(tmp, dir, StandardCopyOption.ATOMIC_MOVE);
            } catch (IOException e) {
                if (!Files.isDirectory(dir)) {
                    throw e;
                }
            }
        }
        return dir;
    }

    /**
     * What a port compares a method's bytecode with (bfa_native.BfaNative's fingerprint, compiled here from the same
     * source): one hash for javac -g, as Maven and Gradle run it, and one for javac's own default if it differs (a
     * final local with a constant value is only stored with -g).
     */
    Object code(Map<String, Object> p) throws Exception {
        ensureCompiled();
        if (plainClasses == null) {
            plainClasses = compiled(sources(), "classes-" + classesKey + "-plain", "-g:source,lines");
        }
        String file = ((String) p.get("class")).replace('.', '/') + ".class";
        Set<Object> out = new LinkedHashSet<>();
        for (Path dir : List.of(classes, plainClasses)) {
            List<String> h = BfaNative.fingerprints(Files.readAllBytes(dir.resolve(file)), (String) p.get("method"),
                    (String) p.get("gate"));
            if (h.size() != 1) {
                throw new IllegalStateException("no " + p.get("method") + " in " + file);
            }
            out.addAll(h);
        }
        return Json.map("code", new ArrayList<>(out));
    }

    /** javac in process; null on success, else the diagnostics. */
    static String compile(List<String> files, Path outDir, List<String> cp, String debug) throws IOException {
        JavaCompiler javac = ToolProvider.getSystemJavaCompiler();
        DiagnosticCollector<JavaFileObject> diags = new DiagnosticCollector<>();
        try (StandardJavaFileManager fm = javac.getStandardFileManager(diags, null, StandardCharsets.UTF_8)) {
            List<String> opts = new ArrayList<>(List.of("-d", outDir.toString(), "-proc:none", "-encoding", "UTF-8",
                    "-nowarn", "-Xlint:none", debug));
            if (!cp.isEmpty()) {
                opts.add("-classpath");
                opts.add(String.join(File.pathSeparator, cp));
            }
            Iterable<? extends JavaFileObject> units = fm.getJavaFileObjectsFromStrings(files);
            boolean ok = javac.getTask(null, fm, diags, opts, null, units).call();
            if (ok) {
                return null;
            }
            StringBuilder b = new StringBuilder();
            for (Diagnostic<? extends JavaFileObject> d : diags.getDiagnostics()) {
                if (d.getKind() == Diagnostic.Kind.ERROR) {
                    b.append(d.getSource() == null ? "" : d.getSource().getName()).append(':')
                            .append(d.getLineNumber()).append(": ").append(d.getMessage(null)).append('\n');
                }
            }
            return b.toString();
        }
    }

    static String runnerDir() throws Exception {
        return Paths.get(Runner.class.getProtectionDomain().getCodeSource().getLocation().toURI()).toString();
    }

    // ----------------------------------------------------------- functions
    /** `pkg.Outer.Inner.name` or `pkg.Outer.name(double[],int)`: the static method. */
    static Method resolve(ClassLoader loader, String fn) throws Exception {
        String sig = null;
        int paren = fn.indexOf('(');
        if (paren >= 0) {
            sig = fn.substring(paren + 1, fn.length() - 1).replace(" ", "");
            fn = fn.substring(0, paren);
        }
        int dot = fn.lastIndexOf('.');
        String name = fn.substring(dot + 1);
        String cls = fn.substring(0, dot);
        Class<?> c = null;
        while (true) {
            try {
                c = Class.forName(cls, false, loader);
                break;
            } catch (ClassNotFoundException e) {
                int d = cls.lastIndexOf('.');
                if (d < 0) {
                    throw new ClassNotFoundException(fn);
                }
                cls = cls.substring(0, d) + "$" + cls.substring(d + 1);
            }
        }
        Method found = null;
        for (Method m : c.getDeclaredMethods()) {
            if (!m.getName().equals(name) || !Modifier.isStatic(m.getModifiers()) || m.isSynthetic()) {
                continue;
            }
            if (sig != null) {
                List<String> ps = new ArrayList<>();
                for (Class<?> t : m.getParameterTypes()) {
                    ps.add(t.getTypeName());
                }
                if (!String.join(",", ps).equals(sig)) {
                    continue;
                }
            }
            if (found != null) {
                throw new IllegalArgumentException(fn + " is overloaded: name it with its parameter types");
            }
            found = m;
        }
        if (found == null) {
            throw new NoSuchMethodException("no static method " + fn);
        }
        found.setAccessible(true);
        return found;
    }

    interface Impl {
        Object call(Object[] args) throws Throwable;

        default long fallbacks() {
            return 0;
        }
    }

    static Impl reflective(Method m) {
        return args -> {
            try {
                return m.invoke(null, args);
            } catch (InvocationTargetException e) {
                throw e.getCause();
            }
        };
    }

    Impl implFor(String fn, Map<String, Object> impl) throws Throwable {
        ensureCompiled();
        Method ref = resolve(project, fn);
        String kind = (String) impl.getOrDefault("kind", "reference");
        switch (kind) {
            case "reference":
            case "current":
                return reflective(ref);
            case "native":
                return nativeImpl(fn, ref, impl);
            case "source":
                return mutant(fn, impl);
            default:
                throw new IllegalArgumentException("unknown implementation " + kind);
        }
    }

    /** The holder class a candidate's glue was generated for, loading `lib`. */
    Impl nativeImpl(String fn, Method ref, Map<String, Object> impl) throws Throwable {
        String lib = (String) impl.get("lib");
        String key = (String) impl.get("key");
        String cacheKey = fn + "\0" + lib;
        Impl hit = natives.get(cacheKey);
        if (hit != null) {
            return hit;
        }
        Class<?> owner = ref.getDeclaringClass();
        String holder = owner.getName() + "$BfaKernels";
        Class<?> rt = ref.getReturnType();
        String nret = rt == double.class ? "double" : rt == long.class || rt == int.class ? "long"
                : rt == boolean.class || rt == void.class ? "int" : null;
        if (nret == null) {
            throw new IllegalArgumentException("return type " + rt);
        }
        StringBuilder ps = new StringBuilder();
        Class<?>[] pts = ref.getParameterTypes();
        for (int k = 0; k < pts.length; k++) {
            ps.append(k > 0 ? ", " : "").append(pts[k].getTypeName()).append(" a").append(k);
        }
        String pkg = owner.getPackageName();
        String simple = holder.substring(holder.lastIndexOf('.') + 1);
        String src = (pkg.isEmpty() ? "" : "package " + pkg + ";\n")
                + "final class " + simple + " {\n"
                + "    static { System.load(bfa_runner.Runner.pendingLib()); }\n"
                + "    static native " + nret + " " + key + "(" + ps + ");\n"
                + "    static native long " + key + "$stats(int which);\n"
                + "}\n";
        byte[] bytes = holderBytes.get(src);
        if (bytes == null) {
            Path dir = Files.createTempDirectory(state, "holder-");
            Path file = dir.resolve("Holder.java");
            Files.writeString(file, src);
            String err = compile(List.of(file.toString()), dir.resolve("out"), List.of(runnerDir()), "-g");
            if (err != null) {
                throw new IllegalStateException("holder class: " + err);
            }
            bytes = Files.readAllBytes(dir.resolve("out").resolve(holder.replace('.', '/') + ".class"));
            holderBytes.put(src, bytes);
        }
        final byte[] code = bytes;
        ClassLoader loader = new ClassLoader(Runner.class.getClassLoader()) {
            @Override
            protected Class<?> findClass(String name) throws ClassNotFoundException {
                if (name.equals(holder)) {
                    return defineClass(name, code, 0, code.length);
                }
                throw new ClassNotFoundException(name);
            }
        };
        pending = lib;
        Class<?> h = Class.forName(holder, true, loader);
        Method nat = h.getDeclaredMethod(key, pts);
        Method stats = h.getDeclaredMethod(key + "$stats", int.class);
        nat.setAccessible(true);
        stats.setAccessible(true);
        Impl orig = reflective(ref);
        Impl n = new Impl() {
            @Override
            public Object call(Object[] args) throws Throwable {
                Object r;
                try {
                    r = nat.invoke(null, args);
                } catch (InvocationTargetException e) {
                    throw e.getCause();
                }
                // what the hook in a ported method does with the glue's answer
                if (rt == double.class) {
                    if (Double.doubleToRawLongBits((Double) r) != DOUBLE_FALLBACK) {
                        return r;
                    }
                } else if (rt == long.class) {
                    if ((Long) r != LONG_FALLBACK) {
                        return r;
                    }
                } else if (rt == int.class) {
                    long v = (Long) r;
                    if (v == (int) v) {
                        return (int) v;
                    }
                } else if (rt == boolean.class) {
                    if ((Integer) r != 2) {
                        return (Integer) r != 0;
                    }
                } else if ((Integer) r == 0) {
                    return null;
                }
                return orig.call(args);
            }

            @Override
            public long fallbacks() {
                try {
                    return (Long) stats.invoke(null, 1);
                } catch (ReflectiveOperationException e) {
                    return -1;
                }
            }
        };
        natives.put(cacheKey, n);
        return n;
    }

    /** A planted bug: the function's file with the function replaced, compiled against the project. */
    Impl mutant(String fn, Map<String, Object> impl) throws Throwable {
        String src = (String) impl.get("source");
        String file = (String) impl.get("file");
        long first = ((Number) impl.get("start_line")).longValue();
        long last = ((Number) impl.get("end_line")).longValue();
        String key = fn + "\0" + src;
        Impl hit = mutants.get(key);
        if (hit != null) {
            return hit;
        }
        Path dir = Files.createTempDirectory(state, "mutant-");
        String err = compileVariant(file, first, last, src, dir);
        if (err != null) {
            throw new IllegalStateException("the planted bug does not compile: " + err);
        }
        ClassLoader loader = new ClassLoader(project) {
            @Override
            protected Class<?> loadClass(String name, boolean resolve) throws ClassNotFoundException {
                synchronized (getClassLoadingLock(name)) {
                    Class<?> c = findLoadedClass(name);
                    if (c == null) {
                        Path f = dir.resolve("out").resolve(name.replace('.', '/') + ".class");
                        if (Files.isRegularFile(f)) {
                            try {
                                byte[] b = Files.readAllBytes(f);
                                c = defineClass(name, b, 0, b.length);
                            } catch (IOException e) {
                                throw new ClassNotFoundException(name, e);
                            }
                        } else {
                            return super.loadClass(name, resolve);
                        }
                    }
                    return c;
                }
            }
        };
        Impl m = reflective(resolve(loader, fn));
        mutants.put(key, m);
        return m;
    }

    String compileVariant(String file, long first, long last, String src, Path dir) throws Exception {
        List<String> lines = new ArrayList<>(Arrays.asList(Files.readString(Paths.get(root, file)).split("\n", -1)));
        List<String> repl = new ArrayList<>(Arrays.asList(src.split("\n", -1)));
        if (!repl.isEmpty() && repl.get(repl.size() - 1).isEmpty()) {
            repl.remove(repl.size() - 1);
        }
        List<String> outLines = new ArrayList<>(lines.subList(0, (int) first - 1));
        outLines.addAll(repl);
        outLines.addAll(lines.subList((int) last, lines.size()));
        Path f = dir.resolve("src").resolve(Paths.get(file).getFileName());
        Files.createDirectories(f.getParent());
        Files.writeString(f, String.join("\n", outLines));
        return compile(List.of(f.toString()), dir.resolve("out"), classpathFor(true), "-g");
    }

    Object compileCheck(Map<String, Object> p) throws Exception {
        ensureCompiled();
        List<Object> ok = new ArrayList<>();
        for (String src : strings(p.get("sources"))) {
            Path dir = Files.createTempDirectory(state, "check-");
            String err = compileVariant((String) p.get("file"), ((Number) p.get("start_line")).longValue(),
                    ((Number) p.get("end_line")).longValue(), src, dir);
            ok.add(err == null);
        }
        return Json.map("ok", ok);
    }

    // -------------------------------------------------------------- values
    static Object dec(Object j, Class<?> t) {
        if (t == double.class) {
            if (j instanceof Map) {
                return Double.longBitsToDouble(Long.parseUnsignedLong((String) obj(j).get("f"), 16));
            }
            return ((Number) j).doubleValue();
        }
        if (t == long.class || t == int.class || t == short.class || t == byte.class || t == char.class) {
            BigInteger v = j instanceof Map ? new BigInteger((String) obj(j).get("i"))
                    : j instanceof BigInteger ? (BigInteger) j : BigInteger.valueOf(((Number) j).longValue());
            long lo = t == long.class ? Long.MIN_VALUE : t == int.class ? Integer.MIN_VALUE
                    : t == short.class ? Short.MIN_VALUE : t == byte.class ? Byte.MIN_VALUE : 0;
            long hi = t == long.class ? Long.MAX_VALUE : t == int.class ? Integer.MAX_VALUE
                    : t == short.class ? Short.MAX_VALUE : t == byte.class ? Byte.MAX_VALUE : Character.MAX_VALUE;
            if (v.compareTo(BigInteger.valueOf(lo)) < 0 || v.compareTo(BigInteger.valueOf(hi)) > 0) {
                throw new IllegalArgumentException("BFA:ArgRange");
            }
            long x = v.longValue();
            return t == long.class ? (Object) x : t == int.class ? (Object) (int) x : t == short.class
                    ? (Object) (short) x : t == byte.class ? (Object) (byte) x : (Object) (char) x;
        }
        if (t == boolean.class) {
            return (Boolean) j;
        }
        if (t == byte[].class) {
            if (j instanceof Map) {
                return HexFormat.of().parseHex((String) obj(j).get("b"));
            }
            List<Object> l = list(j);
            byte[] a = new byte[l.size()];
            for (int k = 0; k < a.length; k++) {
                a[k] = (byte) ((Number) l.get(k)).longValue();
            }
            return a;
        }
        if (t.isArray() && t.getComponentType().isPrimitive()) {
            List<Object> l = list(j);
            Class<?> e = t.getComponentType();
            Object a = java.lang.reflect.Array.newInstance(e, l.size());
            for (int k = 0; k < l.size(); k++) {
                java.lang.reflect.Array.set(a, k, dec(l.get(k), e));
            }
            return a;
        }
        if (t == String.class) {
            return (String) j;
        }
        throw new IllegalArgumentException("BFA:ArgType");
    }

    static Object enc(Object v) {
        if (v == null || v instanceof Boolean || v instanceof String) {
            return v;
        }
        if (v instanceof Double || v instanceof Float) {
            return Json.map("f", String.format("%016x", Double.doubleToRawLongBits(((Number) v).doubleValue())));
        }
        if (v instanceof Long || v instanceof Integer || v instanceof Short || v instanceof Byte) {
            long x = ((Number) v).longValue();
            return Math.abs(x) <= EXACT && x != Long.MIN_VALUE ? (Object) x : Json.map("i", Long.toString(x));
        }
        if (v instanceof Character) {
            return (long) (Character) v;
        }
        if (v instanceof byte[]) {
            return Json.map("b", HexFormat.of().formatHex((byte[]) v));
        }
        if (v.getClass().isArray()) {
            int n = java.lang.reflect.Array.getLength(v);
            List<Object> l = new ArrayList<>(n);
            for (int k = 0; k < n; k++) {
                l.add(enc(java.lang.reflect.Array.get(v, k)));
            }
            return l;
        }
        return Json.map("r", String.valueOf(v), "ty", v.getClass().getName());
    }

    static Object copy(Object a) {
        if (a == null || !a.getClass().isArray()) {
            return a;
        }
        int n = java.lang.reflect.Array.getLength(a);
        Object b = java.lang.reflect.Array.newInstance(a.getClass().getComponentType(), n);
        System.arraycopy(a, 0, b, 0, n);
        return b;
    }

    static final class Corpus {
        final List<Object[]> cases = new ArrayList<>();
        final List<String> errors = new ArrayList<>();
        final List<Integer> mut = new ArrayList<>();
    }

    Object loadCorpus(Map<String, Object> p) throws Exception {
        ensureCompiled();
        Method m = resolve(project, (String) p.get("function"));
        Class<?>[] pts = m.getParameterTypes();
        Corpus c = new Corpus();
        List<String> types = strings(p.get("types"));
        for (int k = 0; k < types.size(); k++) {
            if (types.get(k).startsWith("mut_")) {
                c.mut.add(k);
            }
        }
        for (Object cs : list(p.get("cases"))) {
            List<Object> l = list(cs);
            Object[] args = new Object[pts.length];
            String err = null;
            try {
                if (l.size() != pts.length) {
                    throw new IllegalArgumentException("BFA:ArgCount");
                }
                for (int k = 0; k < pts.length; k++) {
                    args[k] = dec(l.get(k), pts[k]);
                }
            } catch (RuntimeException e) {
                err = e.getMessage() != null && e.getMessage().startsWith("BFA:") ? e.getMessage() : "BFA:ArgType";
            }
            c.cases.add(args);
            c.errors.add(err);
        }
        corpora.put((String) p.get("id"), c);
        return Json.map("cases", c.cases.size());
    }

    static Map<String, Object> runOne(Impl impl, Object[] args) {
        Map<String, Object> rec = Json.map("ret", null, "mut", new ArrayList<>(), "error", null, "fallback", false);
        try {
            rec.put("ret", enc(impl.call(args)));
        } catch (Throwable e) {
            rec.put("error", e.getClass().getName());
        }
        return rec;
    }

    Object execute(Map<String, Object> p, Consumer<Object> item) throws Throwable {
        Corpus c = corpora.get((String) p.get("id"));
        Impl impl = implFor((String) p.get("function"), obj(p.get("impl")));
        int start = p.get("start") == null ? 0 : ((Number) p.get("start")).intValue();
        for (int i = start; i < c.cases.size(); i++) {
            if (c.errors.get(i) != null) {
                item.accept(Json.map("ret", null, "mut", new ArrayList<>(), "error", c.errors.get(i), "fallback", false));
                continue;
            }
            Object[] args = c.cases.get(i).clone();
            for (int k : c.mut) {
                args[k] = copy(args[k]);
            }
            long before = impl.fallbacks();
            Map<String, Object> rec = runOne(impl, args);
            List<Object> mut = new ArrayList<>();
            for (int k : c.mut) {
                mut.add(enc(args[k]));
            }
            rec.put("mut", mut);
            rec.put("fallback", impl.fallbacks() > before);
            item.accept(rec);
        }
        return Json.map();
    }

    Object bench(Map<String, Object> p) throws Throwable {
        Corpus c = corpora.get((String) p.get("id"));
        Impl impl = implFor((String) p.get("function"), obj(p.get("impl")));
        int inner = p.get("inner") == null ? 1 : ((Number) p.get("inner")).intValue();
        List<Object[]> ok = new ArrayList<>();
        for (int i = 0; i < c.cases.size(); i++) {
            if (c.errors.get(i) == null) {
                ok.add(c.cases.get(i));
            }
        }
        System.gc();
        long total = 0;
        if (c.mut.isEmpty()) {
            long t0 = System.nanoTime();
            for (int r = 0; r < inner; r++) {
                for (Object[] a : ok) {
                    try {
                        impl.call(a);
                    } catch (Throwable e) {
                        // timed like any other call
                    }
                }
            }
            total = System.nanoTime() - t0;
        } else {
            for (int r = 0; r < inner; r++) {
                for (Object[] a0 : ok) {
                    Object[] a = a0.clone();
                    for (int k : c.mut) {
                        a[k] = copy(a[k]);
                    }
                    long t0 = System.nanoTime();
                    try {
                        impl.call(a);
                    } catch (Throwable e) {
                        // timed like any other call
                    }
                    total += System.nanoTime() - t0;
                }
            }
        }
        return Json.map("ns", total);
    }

    // -------------------------------------------------------------- replay
    Object runCases(Map<String, Object> p, Consumer<Object> item) throws Throwable {
        String fn = (String) p.get("function");
        Map<String, Object> implSpec = obj(p.get("impl"));
        Impl impl = implFor(fn, implSpec == null ? Json.map("kind", "current") : implSpec);
        Method m = resolve(project, fn);
        Class<?>[] pts = m.getParameterTypes();
        List<Object> cs = cases.get((String) p.get("id"));
        int start = p.get("start") == null ? 0 : ((Number) p.get("start")).intValue();
        int end = p.get("end") == null ? cs.size() : Math.min(cs.size(), ((Number) p.get("end")).intValue());
        for (int i = start; i < end; i++) {
            List<Object> l = list(cs.get(i));
            Object[] args = new Object[pts.length];
            Map<String, Object> rec;
            try {
                if (l.size() != pts.length) {
                    throw new IllegalArgumentException("BFA:ArgCount");
                }
                for (int k = 0; k < pts.length; k++) {
                    args[k] = dec(l.get(k), pts[k]);
                }
                rec = runOne(impl, args);
                List<Object> mut = new ArrayList<>();
                for (Object a : args) {
                    mut.add(enc(a));
                }
                rec.put("mut", mut);
            } catch (RuntimeException e) {
                rec = Json.map("ret", null, "mut", new ArrayList<>(), "error", "BFA:ArgType", "fallback", false);
            }
            item.accept(rec);
        }
        Object st = obj(nativeStatus().get("kernels")).get(fn);
        return Json.map("native", st);
    }

    Map<String, Object> nativeStatus() throws Exception {
        boolean present = Files.isRegularFile(Paths.get(root, "bfa_native", "BfaNative.java"));
        if (!present || project == null) {
            return Json.map("present", present, "imported", false, "kernels", Json.map());
        }
        try {
            Class<?> c = Class.forName("bfa_native.BfaNative", true, project);
            Method s = c.getMethod("status");
            return Json.map("present", true, "imported", true, "kernels", Json.parse((String) s.invoke(null)));
        } catch (ClassNotFoundException e) {
            return Json.map("present", true, "imported", false, "kernels", Json.map());
        }
    }

    // ----------------------------------------------------------- workloads
    /** Compile the project with capture calls at the start of the given functions (a copy, never the tree). */
    Object instrument(Map<String, Object> p) throws Exception {
        Path dir = Files.createTempDirectory(state, "capture-");
        Map<String, List<Map<String, Object>>> byFile = new LinkedHashMap<>();
        for (Object t : list(p.get("targets"))) {
            Map<String, Object> m = obj(t);
            byFile.computeIfAbsent((String) m.get("file"), k -> new ArrayList<>()).add(m);
        }
        List<String> files = new ArrayList<>();
        for (String f : sources()) {
            Path src = Paths.get(root, f);
            List<Map<String, Object>> ts = byFile.get(f);
            if (ts == null) {
                files.add(src.toString());
                continue;
            }
            String text = Files.readString(src);
            ts.sort((a, b) -> Long.compare(((Number) b.get("offset")).longValue(), ((Number) a.get("offset")).longValue()));
            for (Map<String, Object> t : ts) {
                int off = ((Number) t.get("offset")).intValue();
                String call = " bfa_runner.Capture.record(" + t.get("index") + ", new Object[]{"
                        + String.join(", ", strings(t.get("params"))) + "});";
                text = text.substring(0, off) + call + text.substring(off);
            }
            Path copy = dir.resolve("src").resolve(f);
            Files.createDirectories(copy.getParent());
            Files.writeString(copy, text);
            files.add(copy.toString());
        }
        List<String> cp = new ArrayList<>(extraCp);
        cp.add(runnerDir());
        String err = compile(files, dir.resolve("classes"), cp, "-g");
        if (err != null) {
            throw new IllegalStateException("the instrumented project does not compile:\n" + err);
        }
        return Json.map("classes", dir.resolve("classes").toString(), "runner", runnerDir());
    }

    /** The capture agent: a jar of this runner's classes with Premain-Class bfa_runner.Agent. */
    String agentJar() throws Exception {
        Path dir = Paths.get(runnerDir());
        List<Path> classFiles;
        try (Stream<Path> st = Files.walk(dir.resolve("bfa_runner"))) {
            classFiles = st.filter(f -> f.toString().endsWith(".class")).sorted().toList();
        }
        MessageDigest md = MessageDigest.getInstance("SHA-256");
        for (Path f : classFiles) {
            md.update(dir.relativize(f).toString().getBytes(StandardCharsets.UTF_8));
            md.update(Files.readAllBytes(f));
        }
        Path jar = state.resolve("agent-" + HexFormat.of().formatHex(md.digest()).substring(0, 16) + ".jar");
        if (Files.isRegularFile(jar)) {
            return jar.toString();
        }
        Manifest mf = new Manifest();
        mf.getMainAttributes().put(Attributes.Name.MANIFEST_VERSION, "1.0");
        mf.getMainAttributes().put(new Attributes.Name("Premain-Class"), "bfa_runner.Agent");
        Files.createDirectories(state);
        Path tmp = Files.createTempFile(state, "agent", ".tmp");
        try (JarOutputStream out = new JarOutputStream(Files.newOutputStream(tmp), mf)) {
            for (Path f : classFiles) {
                out.putNextEntry(new JarEntry(dir.relativize(f).toString().replace(File.separatorChar, '/')));
                out.write(Files.readAllBytes(f));
                out.closeEntry();
            }
        }
        Files.move(tmp, jar, StandardCopyOption.REPLACE_EXISTING, StandardCopyOption.ATOMIC_MOVE);
        return jar.toString();
    }

    /** Stack samples of JFR recordings, per file (one JVM each) and method: self (top frame) and
     *  total samples, callers. */
    static Map<String, Object> jfr(List<String> files) throws Exception {
        List<Object> out = new ArrayList<>();
        for (String file : files) {
            List<RecordedEvent> events;
            try {
                events = RecordingFile.readAllEvents(Paths.get(file));
            } catch (IOException e) {
                continue;   // a JVM that did not finish its recording
            }
            Map<String, long[]> stats = new LinkedHashMap<>();   // key -> [self, total, line]
            Map<String, Set<String>> callers = new HashMap<>();
            long samples = 0;
            for (RecordedEvent e : events) {
                String type = e.getEventType().getName();
                if (!type.equals("jdk.ExecutionSample") && !type.equals("jdk.NativeMethodSample")) {
                    continue;
                }
                RecordedStackTrace st = e.getStackTrace();
                if (st == null || st.getFrames().isEmpty()) {
                    continue;
                }
                samples++;
                Set<String> seen = new HashSet<>();
                List<RecordedFrame> frames = st.getFrames();
                String below = null;
                for (int i = frames.size() - 1; i >= 0; i--) {
                    RecordedFrame fr = frames.get(i);
                    if (!fr.isJavaFrame()) {
                        continue;
                    }
                    RecordedMethod rm = fr.getMethod();
                    String key = rm.getType().getName() + "\t" + rm.getName() + "\t" + rm.getDescriptor();
                    long[] s = stats.computeIfAbsent(key, x -> new long[]{0, 0, fr.getLineNumber()});
                    if (seen.add(key)) {
                        s[1]++;
                    }
                    if (i == 0) {
                        s[0]++;
                    }
                    if (below != null && !below.equals(key)) {
                        callers.computeIfAbsent(key, x -> new HashSet<>()).add(below);
                    }
                    below = key;
                }
            }
            List<Object> fns = new ArrayList<>();
            for (Map.Entry<String, long[]> en : stats.entrySet()) {
                String[] p = en.getKey().split("\t");
                long[] s = en.getValue();
                List<Object> cs = new ArrayList<>();
                for (String c : callers.getOrDefault(en.getKey(), Set.of())) {
                    String[] q = c.split("\t");
                    cs.add(Json.map("class", q[0], "method", q[1], "desc", q[2]));
                }
                fns.add(Json.map("class", p[0], "method", p[1], "desc", p[2], "self", s[0], "total", s[1],
                        "line", s[2], "callers", cs));
            }
            out.add(Json.map("file", file, "samples", samples, "functions", fns));
        }
        return Json.map("files", out);
    }
}
