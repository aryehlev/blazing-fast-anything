// See shapes.js. In C# a class compares by its own Equals, == may convert, and NaN equals itself in a list and a set, but not by ==.
using System.Text.RegularExpressions;

enum Color { Red, Green }
readonly record struct Pair(int A, string B);
sealed class Odd(int n) {
    public int N => n;
    public override bool Equals(object? o) => o is Odd x && x.N == N;
    public override int GetHashCode() => System.Runtime.CompilerServices.RuntimeHelpers.GetHashCode(this);
}

static class Shapes {
    static List<int> OkContains(int[] ids) {
        var output = new List<int>();
        foreach (var id in ids) if (!output.Contains(id)) output.Add(id);
        return output;
    }

    static List<string?> OkIndexOf(IEnumerable<string?> words) {
        List<string?> seen = new();
        foreach (var w in words) {
            if (seen.IndexOf(w) < 0) {
                seen.Add(w);
            }
        }
        seen.Reverse();
        return seen;
    }

    static int OkLoop(int[] ids) {
        List<int> seen = new List<int>(ids.Length);
        for (int i = 0; i < ids.Length; i++) {
            bool found = false;
            int id = ids[i];
            foreach (int prior in seen) {
                if (prior == id) {
                    found = true;
                    break;
                }
            }
            if (!found) seen.Add(id);
        }
        return seen.Count;
    }

    static int OkIndex(int[] ids) {
        List<int> seen = [];
        foreach (int id in ids) {
            bool dup = false;
            for (var j = 0; j < seen.Count; j++) if (seen[j] == id) { dup = true; break; }
            if (dup) continue;
            seen.Add(id);
        }
        return seen.Count;
    }

    static List<double> OkDouble(double[] values) {
        var seen = new List<double>();
        foreach (var v in values) if (!seen.Contains(v)) seen.Add(v);
        return seen;
    }

    static List<Color?> OkNullable(Color?[] values) {
        var seen = new List<Color?>();
        foreach (var v in values) if (!seen.Contains(v)) seen.Add(v);
        return seen;
    }

    static int OkAny(int[] ids) {
        var seen = new List<int>();
        foreach (int id in ids) {
            if (seen.Any(x => x == id)) continue;
            seen.Add(id);
        }
        return seen.Count;
    }

    static List<int> OkComputed(string[] words) {
        var seen = new List<int>();
        foreach (var w in words) {
            if (!seen.Contains(w.Trim().Length)) {
                seen.Add(w.Trim().Length);
            }
        }
        return seen;
    }

    static List<int> OkEach(List<int> ids) {
        var seen = new List<int>();
        ids.ForEach(id => { if (!seen.Contains(id)) seen.Add(id); });
        return seen;
    }

    static int OkPattern(string[] words) {
        int n = 0;
        foreach (var w in words) if (new Regex("^[a-m]+$", RegexOptions.IgnoreCase).IsMatch(w)) n++;
        return n;
    }

    static int NoNan(double[] values) {
        var seen = new List<double>();
        foreach (double v in values) {
            bool found = false;
            foreach (double s in seen) if (s == v) { found = true; break; }
            if (!found) seen.Add(v);
        }
        return seen.Count;
    }

    static int NoHash(Odd[] values) {
        var seen = new List<Odd>();
        foreach (var v in values) if (!seen.Contains(v)) seen.Add(v);
        return seen.Count;
    }

    static List<int> NoRemove(int[] ids) {
        var seen = new List<int>();
        foreach (var id in ids) {
            if (!seen.Contains(id)) seen.Add(id);
            if (seen.Count > 2) seen.RemoveAt(0);
        }
        return seen;
    }

    // Once: one insertion into the set answers the search and keeps the value; Twice: it would keep values that never get
    // into the list, or miss some that do.
    static List<int> OkOnceGuarded(int[] ids) {
        var seen = new List<int>();
        foreach (var id in ids) {
            if (id != 3 && id < 900 && !seen.Contains(id)) {
                seen.Add(id);
            }
        }
        return seen;
    }

    static List<int> OkOnceEither(int[] ids) {
        var seen = new List<int>();
        foreach (var id in ids) {
            if (id == 2 || seen.Contains(id)) continue;
            seen.Add(id);
        }
        return seen;
    }

    static string OkOnceElse(int[] ids) {
        var seen = new List<int>();
        var again = 0;
        foreach (var id in ids) {
            if (again > 1 || seen.Contains(id)) again++;
            else seen.Add(id);
        }
        return Show(seen) + " " + again;
    }

    static string OkTwiceNotFirst(int[] ids) {
        var seen = new List<int>();
        var asked = 0;
        foreach (var id in ids) {
            if (!seen.Contains(id)) {
                asked++;
                if (id == 3 || id == 1000) continue;
                seen.Add(id);
            }
        }
        return Show(seen) + " " + asked;
    }

    static string OkTwiceEither(int[] ids) {
        var seen = new List<int>();
        var again = 0;
        for (var i = 0; i < ids.Length; i++) {
            int id = ids[i];
            if (i == 0 || seen.Contains(id)) {
                again++;
            }
            seen.Add(id);
        }
        return Show(seen) + " " + again;
    }

    static List<int> OkTwiceBoth(int[] ids) {
        var seen = new List<int>();
        for (var i = 0; i < ids.Length; i++) {
            int id = ids[i];
            if (i > 1 && seen.Contains(id)) continue;
            seen.Add(id);
        }
        return seen;
    }

    static List<int> NoLazy(int[] ids) {
        var seen = new List<int>();
        var fresh = ids.Where(id => !seen.Contains(id));
        foreach (var id in fresh) seen.Add(id);
        return seen;
    }

    static string NoText(int[] ids) {
        var seen = new List<int>();
        var text = "";
        foreach (var id in ids) {
            if (!seen.Contains(id)) seen.Add(id);
            text += $"{seen.Remove(2)} ";
        }
        return text;
    }

    static int NoOut(int[] ids) {
        var seen = new List<int>();
        foreach (var id in ids) {
            if (!seen.Contains(id)) seen.Add(id);
            Renew(ref seen);
        }
        return seen.Count;
    }

    static void Renew(ref List<int> list) { if (list.Count > 2) list = new List<int>(); }

    static string Show<T>(IEnumerable<T> values) => "[" + string.Join(", ", values.Select(v => v is null ? "null" : v.ToString())) + "]";

    static void Main() {
        foreach (var v in new[] { new[] { 3, 1, 2, 3, 1 }, Array.Empty<int>(), new[] { 1, 1, 1 }, new[] { 1000, 1000, 5, -5, 4, 5 } })
            Console.WriteLine($"{Show(OkContains(v))} {OkLoop(v)} {OkIndex(v)} {OkAny(v)} {Show(OkEach(v.ToList()))} {Show(NoRemove(v))} {Show(NoLazy(v))} {NoText(v)} {NoOut(v)} "
                + $"{Show(OkOnceGuarded(v))} {Show(OkOnceEither(v))} {OkOnceElse(v)} {OkTwiceNotFirst(v)} {OkTwiceEither(v)} {Show(OkTwiceBoth(v))}");
        Console.WriteLine(Show(OkIndexOf(new[] { "b", "a", "b", null, "c", null })) + Show(OkComputed(new[] { "a", " b ", "cc", "" })) + OkPattern(new[] { "abc", "xyz", "Kilim" }));
        var doubles = new[] { 1, double.NaN, 0.0, -0.0, double.NaN, 1 };
        Console.WriteLine(Show(OkDouble(doubles)) + " " + NoNan(doubles) + " " + Show(OkNullable(new Color?[] { Color.Red, null, Color.Green, null, Color.Red })));
        Console.WriteLine(NoHash(new[] { new Odd(1), new Odd(1), new Odd(2) }));
    }
}
