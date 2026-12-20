package bfa_runner;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Random;
import java.util.Set;

/**
 * Argument capture: the instrumented copy of the project calls record() at
 * the start of each function BFA asked for, before the body can change an
 * array. Calls are reservoir-sampled per function; arguments are encoded
 * (deep-copied) only when a call is kept.
 */
public final class Capture {
    private static List<String> functions = List.of();
    private static int limit = 160;
    private static long maxElems = 1 << 16;
    private static Random rng = new Random(0);
    private static List<List<Object>> samples;
    private static long[] seen;
    private static long[] skipped;
    private static List<Set<Integer>> distinct;

    private Capture() {
    }

    static void configure(String spec) {
        Map<String, Object> m = Runner.obj(Json.parse(spec));
        functions = Runner.strings(m.get("functions"));
        limit = ((Number) m.get("limit")).intValue();
        maxElems = ((Number) m.get("max_elems")).longValue();
        rng = new Random(((Number) m.get("seed")).longValue());
        samples = new ArrayList<>();
        distinct = new ArrayList<>();
        for (int k = 0; k < functions.size(); k++) {
            samples.add(new ArrayList<>());
            distinct.add(new HashSet<>());
        }
        seen = new long[functions.size()];
        skipped = new long[functions.size()];
    }

    private static long size(Object a) {
        if (a != null && a.getClass().isArray()) {
            return 1 + java.lang.reflect.Array.getLength(a);
        }
        return 1;
    }

    private static int hash(Object[] args) {
        int h = 1;
        for (Object a : args) {
            int x;
            if (a instanceof double[]) {
                x = Arrays.hashCode((double[]) a);
            } else if (a instanceof long[]) {
                x = Arrays.hashCode((long[]) a);
            } else if (a instanceof int[]) {
                x = Arrays.hashCode((int[]) a);
            } else if (a instanceof byte[]) {
                x = Arrays.hashCode((byte[]) a);
            } else if (a instanceof Object[]) {
                x = Arrays.deepHashCode((Object[]) a);
            } else {
                x = a == null ? 0 : a.hashCode();
            }
            h = 31 * h + x;
        }
        return h;
    }

    public static synchronized void record(int fn, Object[] args) {
        if (samples == null) {
            return;
        }
        long n = 0;
        for (Object a : args) {
            n += size(a);
        }
        if (n > maxElems) {
            skipped[fn]++;
            return;
        }
        seen[fn]++;
        Set<Integer> d = distinct.get(fn);
        if (d.size() < 100_000) {
            d.add(hash(args));
        }
        List<Object> s = samples.get(fn);
        int slot = -1;
        if (s.size() < limit) {
            slot = s.size();
            s.add(null);
        } else {
            long j = (long) (rng.nextDouble() * seen[fn]);
            if (j < limit) {
                slot = (int) j;
            }
        }
        if (slot >= 0) {
            List<Object> enc = new ArrayList<>();
            for (Object a : args) {
                enc.add(Runner.enc(a));
            }
            s.set(slot, enc);
        }
    }

    static synchronized Map<String, Object> result() {
        Map<String, Object> smp = Json.map(), calls = Json.map(), skip = Json.map(), dist = Json.map();
        for (int k = 0; k < functions.size(); k++) {
            String f = functions.get(k);
            smp.put(f, samples.get(k));
            calls.put(f, seen[k]);
            skip.put(f, skipped[k]);
            dist.put(f, (long) distinct.get(k).size());
        }
        return Json.map("samples", smp, "calls", calls, "skipped", skip, "distinct", dist);
    }
}
