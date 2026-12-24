//! Which of the hot functions to port.
//!
//! A kernel may have what its function calls worked in, as Python's kernels do. One for the caller is then worth more than
//! one for each function below it, since no call is left inside. So the outermost functions that can have such a kernel come
//! first, and what only they call needs none. If nearly all of the time of several goes through one function that they share,
//! that one stands for them: one kernel to verify instead of several.

use crate::model::{Profiled, Target};
use std::collections::HashSet;

/// What calling a kernel from the program costs, about, in seconds.
const CROSSING: f64 = 0.2e-6;
/// The part of some time that counts as all of it.
const NEARLY: f64 = 0.95;

/// Set `within` of every target and put those to port first, in the order of what they can save. Without a kernel that has
/// helpers worked in, the order of the profile stays.
pub fn choose(targets: &mut [Target], profile: &[Profiled]) {
    let can = |t: &Target| t.native && t.lowerable;
    if !targets.iter().any(|t| can(t) && !t.helpers.is_empty()) {
        return;
    }
    let row = |f: &str| profile.iter().filter(|p| p.function == f).max_by(|a, b| a.total_s.total_cmp(&b.total_s));
    let gain = |t: &Target| match row(&t.function) {
        Some(p) if p.total_s > 0.0 => p.total_share * (1.0 - (p.calls as f64 * CROSSING / p.total_s).min(1.0)),
        _ => 0.0,
    };
    // A helper's own helpers are its caller's too, so a caller has more of them than any function below it.
    let mut order: Vec<usize> = (0..targets.len()).filter(|&i| can(&targets[i])).collect();
    order.sort_by_key(|&i| std::cmp::Reverse(targets[i].helpers.len()));
    let mut chosen: Vec<usize> = vec![];
    let mut inside: HashSet<&str> = HashSet::new();
    for &i in &order {
        let t = &targets[i];
        let from_inside: f64 = row(&t.function).map_or(0.0, |p| p.callers.iter().filter(|(c, _)| inside.contains(c.as_str())).map(|(_, x)| x).sum());
        if from_inside < NEARLY {
            chosen.push(i);
            inside.insert(&t.function);
            inside.extend(t.helpers.iter().map(String::as_str));
        }
    }
    let mut shared: Vec<usize> = order.iter().copied().filter(|i| !chosen.contains(i)).collect();
    shared.sort_by(|&a, &b| gain(&targets[b]).total_cmp(&gain(&targets[a])));
    for k in shared {
        let above: Vec<usize> = chosen.iter().copied().filter(|&i| targets[i].helpers.contains(&targets[k].function)).collect();
        let all: f64 = above.iter().map(|&i| gain(&targets[i])).sum();
        if above.len() > 1 && !above.iter().any(|&i| targets[i].ported) && gain(&targets[k]) >= NEARLY * all {
            chosen.retain(|i| !above.contains(i));
            chosen.push(k);
        }
    }
    let within: Vec<Vec<String>> = order
        .iter()
        .map(|&i| {
            let t = &targets[i];
            let related = |c: &&usize| targets[**c].helpers.contains(&t.function) || t.helpers.contains(&targets[**c].function);
            if chosen.contains(&i) {
                return vec![];
            }
            let by: Vec<String> = chosen.iter().filter(related).map(|&c| targets[c].function.clone()).collect();
            // What a function that made way called itself.
            if by.is_empty() {
                chosen.iter().map(|&c| targets[c].function.clone()).collect()
            } else {
                by
            }
        })
        .collect();
    let worth: Vec<f64> = targets.iter().map(|t| if can(t) && !t.helpers.is_empty() { gain(t) } else { t.share }).collect();
    for (&i, w) in order.iter().zip(within) {
        targets[i].within = w;
    }
    for (t, w) in targets.iter_mut().zip(worth) {
        t.worth = if t.within.is_empty() || t.recipe.is_some() { w } else { w - 1.0 };
    }
    targets.sort_by(|a, b| b.worth.total_cmp(&a.worth));
}

#[cfg(test)]
mod tests {
    use super::*;

    fn target(function: &str, own: f64, total: f64, helpers: &[&str]) -> Target {
        Target {
            function: function.into(),
            share: own,
            total_share: total,
            native: true,
            lowerable: true,
            helpers: helpers.iter().map(|h| h.to_string()).collect(),
            ..Default::default()
        }
    }

    /// A program of one second.
    fn row(t: &Target, calls: u64, callers: &[(&str, f64)]) -> Profiled {
        Profiled {
            function: t.function.clone(),
            file: String::new(),
            line: 1,
            self_s: t.share,
            total_s: t.total_share,
            calls,
            share: t.share,
            total_share: t.total_share,
            outside: 0.0,
            portable: true,
            workload: "main".into(),
            why: None,
            callers: callers.iter().map(|(c, x)| (c.to_string(), *x)).collect(),
        }
    }

    fn first(mut targets: Vec<Target>, profile: Vec<Profiled>) -> Vec<String> {
        choose(&mut targets, &profile);
        targets.into_iter().filter(|t| t.within.is_empty()).map(|t| t.function).collect()
    }

    #[test]
    fn callers_take_a_small_function_along() {
        let (f, a, b) = (target("f", 0.6, 0.6, &[]), target("a", 0.2, 0.5, &["f"]), target("b", 0.1, 0.4, &["f"]));
        let rows = |other: f64| vec![row(&f, 1_000_000, &[("a", 0.6 - other), ("b", 0.4), ("main", other)]), row(&a, 100, &[]), row(&b, 100, &[])];
        assert_eq!(first(vec![f.clone(), a.clone(), b.clone()], rows(0.0)), ["a", "b"]);
        // Called from somewhere else as well, it is worth a kernel of its own.
        assert_eq!(first(vec![f.clone(), a.clone(), b.clone()], rows(0.3)), ["f", "a", "b"]);
    }

    #[test]
    fn one_function_stands_for_its_callers() {
        let inner = target("inner", 0.9, 0.97, &["swap"]);
        let swap = target("swap", 0.07, 0.07, &[]);
        let there = target("there", 0.01, 0.49, &["inner", "swap"]);
        let back = target("back", 0.01, 0.5, &["inner", "swap"]);
        let rows = vec![row(&inner, 300, &[("there", 0.5), ("back", 0.5)]), row(&swap, 300, &[("inner", 1.0)]), row(&there, 150, &[]), row(&back, 150, &[])];
        let mut targets = vec![inner, swap, there, back];
        choose(&mut targets, &rows);
        assert_eq!(targets[0].function, "inner");
        assert!(targets[0].within.is_empty() && targets[1..].iter().all(|t| t.within == ["inner"]), "{targets:?}");
    }

    #[test]
    fn plain_kernels_keep_the_order_of_the_profile() {
        let targets = vec![target("a", 0.5, 0.5, &[]), target("b", 0.3, 0.9, &[])];
        let rows = targets.iter().map(|t| row(t, 10, &[])).collect();
        assert_eq!(first(targets, rows), ["a", "b"]);
    }
}
