// See shapes.js. In Java == compares objects by identity, and a class of its own may have an equals without a hashCode.
import java.util.*;
import java.util.regex.Pattern;
import java.util.stream.*;

class Shapes {
    enum Color { RED, GREEN }
    record Pair(int a, String b) {}
    record Holder(int[] values) {}
    static final class Odd {
        final int n;
        Odd(int n) { this.n = n; }
        @Override public boolean equals(Object o) { return o instanceof Odd x && x.n == n; }
        @Override public int hashCode() { return System.identityHashCode(this); }
        @Override public String toString() { return "odd" + n; }
    }

    static List<Integer> okContains(int[] input) {
        var seen = new ArrayList<Integer>();
        for (int value : input) if (!seen.contains(value)) seen.add(value);
        return seen;
    }

    static List<String> okIndexOf(List<String> input) {
        List<String> seen = new ArrayList<>(input.size());
        for (String s : input) {
            if (seen.indexOf(s) == -1) {
                seen.add(s);
            }
        }
        Collections.reverse(seen);
        return seen;
    }

    static int okLoop(int[] input) {
        final List<Integer> seen = new ArrayList<>(16);
        for (int i = 0; i < input.length; i++) {
            boolean found = false;
            int value = input[i];
            for (int prior : seen) {
                if (prior == value) {
                    found = true;
                    break;
                }
            }
            if (!found) seen.add(value);
        }
        return seen.size();
    }

    static List<String> okEquals(List<String> input) {
        List<String> seen = new LinkedList<>();
        outer:
        for (String s : input) {
            for (String t : seen) {
                if (t.equals(s)) continue outer;
            }
            seen.add(s);
        }
        return seen;
    }

    static int okGet(int[] input) {
        List<Integer> seen = new ArrayList<>();
        for (int value : input) {
            boolean dup = false;
            for (int j = 0; j < seen.size(); j++) {
                if (seen.get(j) == value) { dup = true; break; }
            }
            if (!dup) { seen.add(value); }
        }
        return seen.size();
    }

    static List<Double> okStream(double[] input) {
        List<Double> seen = new ArrayList<Double>();
        for (Double d : input) {
            if (seen.stream().noneMatch(x -> x.equals(d))) seen.add(d);
        }
        return seen;
    }

    static List<Pair> okRecord(List<Pair> input) {
        List<Pair> seen = new ArrayList<>();
        input.forEach(p -> {
            if (!seen.contains(p)) seen.add(p);
        });
        return seen;
    }

    static List<Color> okComputed(int[] input) {
        List<Color> seen = new ArrayList<>();
        for (int value : input) {
            if (!seen.contains(Color.values()[Math.abs(value) % 2])) {
                seen.add(Color.values()[Math.abs(value) % 2]);
            }
        }
        return seen;
    }

    static int okPattern(List<String> words) {
        int n = 0;
        for (String w : words) if (w != null && Pattern.compile("^[a-m]+$", Pattern.CASE_INSENSITIVE).matcher(w).matches()) n++;
        return n;
    }

    static List<Odd> noHash(List<Odd> input) {
        List<Odd> seen = new ArrayList<>();
        for (Odd o : input) if (!seen.contains(o)) seen.add(o);
        return seen;
    }

    static int noIdentity(Integer[] input) {
        List<Integer> seen = new ArrayList<>();
        for (Integer v : input) {
            boolean found = false;
            for (Integer s : seen) if (s == v) { found = true; break; }
            if (!found) seen.add(v);
        }
        return seen.size();
    }

    static List<Integer> noRemove(int[] input) {
        List<Integer> seen = new ArrayList<>();
        for (int value : input) {
            if (!seen.contains(value)) seen.add(value);
            if (seen.size() > 2) seen.remove(0);
        }
        return seen;
    }

    static List<Integer> noAlias(int[] input) {
        List<Integer> seen = new ArrayList<>();
        List<Integer> other = seen;
        for (int value : input) {
            if (!seen.contains(value)) seen.add(value);
            if (other.size() > 2) other.clear();
        }
        return seen;
    }

    // once: one insertion into the set answers the search and keeps the value; twice: it would keep values that never get
    // into the list, or miss some that do.
    static List<Integer> okOnceGuarded(int[] input) {
        List<Integer> seen = new ArrayList<>();
        for (int value : input) {
            if (value != 3 && value < 900 && !seen.contains(value)) {
                seen.add(value);
            }
        }
        return seen;
    }

    static List<Integer> okOnceEither(int[] input) {
        List<Integer> seen = new ArrayList<>();
        for (int value : input) {
            if (value == 2 || seen.contains(value)) continue;
            seen.add(value);
        }
        return seen;
    }

    static String okOnceElse(int[] input) {
        List<Integer> seen = new ArrayList<>();
        int again = 0;
        for (int value : input) {
            if (again > 1 || seen.contains(value)) again++;
            else seen.add(value);
        }
        return seen + " " + again;
    }

    static String okTwiceNotFirst(int[] input) {
        List<Integer> seen = new ArrayList<>();
        int asked = 0;
        for (int value : input) {
            if (!seen.contains(value)) {
                asked++;
                if (value == 3 || value == 1000) continue;
                seen.add(value);
            }
        }
        return seen + " " + asked;
    }

    static String okTwiceEither(int[] input) {
        List<Integer> seen = new ArrayList<>();
        int again = 0;
        for (int i = 0; i < input.length; i++) {
            int value = input[i];
            if (i == 0 || seen.contains(value)) {
                again++;
            }
            seen.add(value);
        }
        return seen + " " + again;
    }

    static List<Integer> okTwiceBoth(int[] input) {
        List<Integer> seen = new ArrayList<>();
        for (int i = 0; i < input.length; i++) {
            int value = input[i];
            if (i > 1 && seen.contains(value)) continue;
            seen.add(value);
        }
        return seen;
    }

    static List<Integer> noParallel(List<Integer> input) {
        List<Integer> seen = new ArrayList<>();
        input.parallelStream().sequential().forEach(v -> { if (!seen.contains(v)) seen.add(v); });
        return seen;
    }

    static int okArrays(List<Holder> input) {
        List<Holder> seen = new ArrayList<>();
        for (Holder h : input) if (!seen.contains(h)) seen.add(h);
        return seen.size();
    }

    static List<Integer> noOther(List<Integer> start, int[] input) {
        List<Integer> seen = new ArrayList<>(start);
        for (int value : input) if (!seen.contains(value)) seen.add(value);
        return seen;
    }

    static List<Integer> noInsert(int[] input) {
        List<Integer> seen = new ArrayList<>();
        for (int value : input) if (!seen.contains(value)) seen.add(0, value);
        return seen;
    }

    public static void main(String[] args) {
        for (int[] v : new int[][] {{3, 1, 2, 3, 1}, {}, {1, 1, 1}, {1000, 1000, 5, -5, 4, 5}}) {
            System.out.println(okContains(v) + " " + okLoop(v) + " " + okGet(v) + " " + okComputed(v) + " " + noRemove(v) + " " + noAlias(v) + " "
                + noIdentity(Arrays.stream(v).boxed().toArray(Integer[]::new)) + " " + noParallel(Arrays.stream(v).boxed().toList()) + " "
                + noOther(List.of(1, 2), v) + " " + noInsert(v));
            System.out.println(okOnceGuarded(v) + " " + okOnceEither(v) + " " + okOnceElse(v) + " " + okTwiceNotFirst(v) + " " + okTwiceEither(v) + " "
                + okTwiceBoth(v));
        }
        List<String> words = Arrays.asList("b", "a", "b", null, "c", null, "Abc", "xyz", new String("a"));
        System.out.println(okIndexOf(words) + " " + okPattern(words) + " " + okEquals(List.of("b", "a", "b", "c", "a")));
        System.out.println(okStream(new double[] {1, Double.NaN, 0.0, -0.0, Double.NaN, 1}));
        System.out.println(okRecord(List.of(new Pair(1, "a"), new Pair(1, "a"), new Pair(2, null), new Pair(2, null))));
        System.out.println(noHash(List.of(new Odd(1), new Odd(1), new Odd(2))) + " " + okArrays(List.of(new Holder(new int[1]), new Holder(new int[1]))));
        System.out.println(IntStream.range(0, 3).boxed().collect(Collectors.toList()));
    }
}
