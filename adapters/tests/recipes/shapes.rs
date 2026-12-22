// See shapes.js. In Rust a value that is kept twice must be a copy or a clone, and floating-point numbers have no hash.
use std::collections::BTreeMap;

#[derive(Clone, PartialEq, Eq, Hash, Debug)]
struct Item {
    id: u32,
    name: String,
}

fn ok_contains(ids: &[i32]) -> usize {
    let mut seen = Vec::new();
    for x in ids {
        if !seen.contains(x) {
            seen.push(*x);
        }
    }
    seen.len()
}

fn ok_pattern(ids: &[i32]) -> Vec<i32> {
    let mut seen: Vec<i32> = Vec::with_capacity(ids.len());
    for &x in ids {
        if seen.contains(&x) {
            continue;
        }
        seen.push(x);
    }
    seen.sort();
    seen
}

fn ok_owned(words: Vec<String>) -> Vec<String> {
    let mut seen = vec![];
    for w in words {
        if !seen.contains(&w) {
            seen.push(w);
        }
    }
    seen
}

fn ok_any(items: &[Item]) -> Vec<Item> {
    let mut seen: Vec<Item> = Vec::new();
    for item in items.iter() {
        if !seen.iter().any(|x| x == item) {
            seen.push(item.clone());
        }
    }
    seen
}

fn ok_loop(ids: &[u64]) -> Vec<u64> {
    let mut seen = Vec::new();
    'outer: for &id in ids {
        for &s in &seen {
            if s == id {
                continue 'outer;
            }
        }
        seen.push(id);
    }
    seen
}

fn ok_flag(ids: &[u8]) -> usize {
    let mut seen: Vec<u8> = Vec::new();
    for i in 0..ids.len() {
        let id = ids[i];
        let mut found = false;
        for s in seen.iter() {
            if *s == id {
                found = true;
                break;
            }
        }
        if !found {
            seen.push(id);
        }
    }
    seen.len()
}

fn ok_borrowed<'a>(words: &[&'a str]) -> Vec<&'a str> {
    let mut seen: Vec<&'a str> = Vec::new();
    for w in words {
        if !seen.contains(w) {
            seen.push(w);
        }
    }
    seen
}

fn ok_field(items: &[Item]) -> Vec<String> {
    let mut names = Vec::new();
    for item in items {
        if !names.contains(&item.name) {
            names.push(item.name.clone());
        }
    }
    names
}

fn ok_computed(words: &[&str]) -> Vec<String> {
    let mut seen: Vec<String> = Vec::new();
    for w in words {
        if !seen.contains(&w.to_lowercase()) {
            seen.push(w.to_lowercase());
        }
    }
    seen
}

// once: one insertion into the set answers the search and keeps the value; twice: it would keep values that never get
// into the list, or miss some that do.
fn ok_once_guarded(ids: &[i32]) -> Vec<i32> {
    let mut seen = Vec::new();
    for x in ids {
        if *x != 3 && *x < 900 && !seen.contains(x) {
            seen.push(*x);
        }
    }
    seen
}

fn ok_once_either(ids: &[i32]) -> Vec<i32> {
    let mut seen = Vec::new();
    for &x in ids {
        if x == 2 || seen.contains(&x) {
            continue;
        }
        seen.push(x);
    }
    seen
}

fn ok_once_else(ids: &[i32]) -> (Vec<i32>, usize) {
    let mut seen = Vec::new();
    let mut again = 0;
    for &x in ids {
        if again > 1 || seen.contains(&x) {
            again += 1;
        } else {
            seen.push(x);
        }
    }
    (seen, again)
}

fn ok_twice_not_first(ids: &[i32]) -> (Vec<i32>, usize) {
    let mut seen = Vec::new();
    let mut asked = 0;
    for &x in ids {
        if !seen.contains(&x) {
            asked += 1;
            if x == 3 || x == 1000 {
                continue;
            }
            seen.push(x);
        }
    }
    (seen, asked)
}

fn ok_twice_either(ids: &[i32]) -> (Vec<i32>, usize) {
    let mut seen = Vec::new();
    let mut again = 0;
    for &x in ids {
        if again == 0 || seen.contains(&x) {
            again += 1;
        }
        seen.push(x);
    }
    (seen, again)
}

fn ok_twice_both(ids: &[i32]) -> Vec<i32> {
    let mut seen = Vec::new();
    for (i, &x) in ids.iter().enumerate() {
        if i > 1 && seen.contains(&x) {
            continue;
        }
        seen.push(x);
    }
    seen
}

fn ok_pairs(ids: &[i32]) -> Vec<(usize, i32)> {
    let (mut seen, mut out) = (0, Vec::new());
    let mut known: Vec<i32> = Vec::new();
    for (at, id) in ids.iter().enumerate() {
        if !known.contains(id) {
            known.push(*id);
            out.push((at, *id));
        }
        seen += 1;
    }
    out.push((seen, 0));
    out
}

fn no_float(values: &[f64]) -> usize {
    let mut seen: Vec<f64> = Vec::new();
    for v in values {
        if !seen.contains(v) {
            seen.push(*v);
        }
    }
    seen.len()
}

fn no_retain(ids: &[i32]) -> usize {
    let mut seen = Vec::new();
    for x in ids {
        if !seen.contains(x) {
            seen.push(*x);
        }
        seen.retain(|v| *v != 2);
    }
    seen.len()
}

fn no_changed(ids: &[i32]) -> usize {
    let mut seen = Vec::new();
    for x in ids {
        if !seen.contains(x) {
            seen.push(*x);
        }
        let first = &mut seen[0];
        *first += 1;
    }
    seen.len()
}

fn no_given(ids: &[i32], start: Vec<i32>) -> usize {
    let mut seen = start;
    for x in ids {
        if !seen.contains(x) {
            seen.push(*x);
        }
    }
    seen.len()
}

fn main() {
    for v in [&[3, 1, 2, 3, 1][..], &[], &[1, 1, 1], &[1000, 1000, 5, -5, 4, 5]] {
        println!("{} {:?} {} {} {}", ok_contains(v), ok_pattern(v), no_retain(v), no_changed(v), no_given(v, vec![1, 2]));
        println!("{:?} {:?} {:?}", ok_once_guarded(v), ok_once_either(v), ok_once_else(v));
        println!("{:?} {:?} {:?} {:?}", ok_twice_not_first(v), ok_twice_either(v), ok_twice_both(v), ok_pairs(v));
    }
    println!("{:?} {}", ok_loop(&[5, u64::MAX, 5, 0]), ok_flag(b"abcab"));
    let words = ["b", "a", "b", "", "B"];
    println!("{:?} {:?} {:?}", ok_owned(words.iter().map(|w| w.to_string()).collect()), ok_borrowed(&words), ok_computed(&words));
    let item = |id, name: &str| Item { id, name: name.to_string() };
    let items = [item(1, "a"), item(1, "a"), item(2, "a"), item(1, "b")];
    println!("{:?} {:?}", ok_any(&items), ok_field(&items));
    println!("{} {:?}", no_float(&[1.0, f64::NAN, 0.0, -0.0, f64::NAN]), BTreeMap::from([(1, 2)]));
}
