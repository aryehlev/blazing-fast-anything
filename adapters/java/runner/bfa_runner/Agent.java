package bfa_runner;

import java.lang.instrument.ClassFileTransformer;
import java.lang.instrument.Instrumentation;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.security.ProtectionDomain;
import java.util.Map;

/**
 * The agent BFA adds to a workload's JVM (through JAVA_TOOL_OPTIONS) to capture
 * the arguments of real calls:
 *
 *     -javaagent:<bfa-agent.jar>=<spec.json>
 *
 * spec.json: {"classes": dir, "out": dir, "functions": [...], "limit", "max_elems", "seed"}.
 * Classes compiled from the project's sources with a capture call at the start of
 * each target function (Runner.instrument) replace the workload's own copies as
 * they load; nothing else changes. At exit the agent writes what it captured to
 * out/capture-<pid>.json (every JVM the workload starts writes its own file).
 */
public final class Agent {
    private static volatile boolean written;

    private Agent() {
    }

    public static void premain(String arg, Instrumentation inst) throws Exception {
        String spec = Files.readString(Paths.get(arg));
        @SuppressWarnings("unchecked")
        Map<String, Object> s = (Map<String, Object>) Json.parse(spec);
        Path classes = Paths.get((String) s.get("classes"));
        Path out = Paths.get((String) s.get("out")).resolve("capture-" + ProcessHandle.current().pid() + ".json");
        Capture.configure(spec);
        inst.addTransformer(new ClassFileTransformer() {
            @Override
            public byte[] transform(ClassLoader loader, String name, Class<?> redefined, ProtectionDomain pd,
                                    byte[] bytes) {
                if (loader == null || name == null || redefined != null) {
                    return null;
                }
                Path f = classes.resolve(name + ".class");
                try {
                    return Files.isRegularFile(f) ? Files.readAllBytes(f) : null;
                } catch (Exception e) {
                    return null;
                }
            }
        });
        Runtime.getRuntime().addShutdownHook(new Thread(() -> finish(out)));
    }

    static synchronized void finish(Path out) {
        if (written) {
            return;
        }
        written = true;
        try {
            Files.writeString(out, Json.write(Capture.result()));
        } catch (Exception e) {
            // nothing captured from this JVM
        }
    }
}
