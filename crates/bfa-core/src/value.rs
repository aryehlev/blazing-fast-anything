//! Language-neutral values and observable outcomes.
//!
//! Wire encoding (JSON, shared with every adapter):
//! * `null`, `true`/`false`
//! * integers: JSON numbers of arbitrary size (never rounded through f64)
//! * floats: `{"f": <IEEE-754 binary64 bits as u64>}` so NaN, ±inf and -0.0
//!   survive bit-exactly
//! * bytes: `{"b": "<hex>"}`, bytearray: `{"ba": "<hex>"}`
//! * str: JSON strings
//! * lists: JSON arrays; tuples `{"t": [...]}`; dicts `{"d": [[k, v], ...]}`;
//!   sets `{"set": [...]}` / frozensets `{"fset": [...]}`
//! * arrays of numbers with a type code `{"arr": "d", "v": [...]}`
//! * objects that can be made again from their attributes
//!   `{"new": "module:Type", "a": [["attr", v], ...]}`, others
//!   `{"o": "module.Type", "a": [["attr", v], ...]}`
//! * a mutable value that occurs again in the same case `{"id": n, "v": v}`,
//!   and there `{"ref": n}`: a change made through one place shows in the other
//! * functions, classes and modules by name `{"at": "module:name"}`
//! * anything else `{"r": "<repr>", "ty": "module.Type"}` (compared by repr,
//!   never decoded back into an argument)

use anyhow::{anyhow, bail, Result};
use serde_json::{json, Map, Number, Value as J};
use std::fmt::Write as _;

#[derive(Clone, Debug, PartialEq)]
pub enum Value {
    None,
    Bool(bool),
    /// Canonical decimal representation (arbitrary precision).
    Int(String),
    Float(f64),
    Bytes(Vec<u8>),
    List(Vec<Value>),
    Str(String),
    ByteArray(Vec<u8>),
    Tuple(Vec<Value>),
    /// Insertion order is kept for display; equality ignores it (like Python).
    Dict(Vec<(Value, Value)>),
    Set {
        items: Vec<Value>,
        frozen: bool,
    },
    Array {
        code: String,
        items: Vec<Value>,
    },
    /// An object that an adapter can make again.
    New {
        ty: String,
        attrs: Vec<(String, Value)>,
    },
    /// A value that occurs again, as a `Ref` to its number.
    Shared {
        id: u64,
        value: Box<Value>,
    },
    Ref(u64),
    /// A function, class or module.
    Named(String),
    Object {
        ty: String,
        attrs: Vec<(String, Value)>,
    },
    Opaque {
        ty: String,
        repr: String,
    },
}

impl Value {
    pub fn int(v: i128) -> Value {
        Value::Int(v.to_string())
    }

    pub fn as_i128(&self) -> Option<i128> {
        match self {
            Value::Int(s) => s.parse().ok(),
            Value::Bool(b) => Some(*b as i128),
            _ => None,
        }
    }

    pub fn to_json(&self) -> J {
        match self {
            Value::None => J::Null,
            Value::Bool(b) => J::Bool(*b),
            Value::Int(s) => J::Number(s.parse::<Number>().expect("canonical int")),
            Value::Float(f) => json!({ "f": f.to_bits() }),
            Value::Bytes(b) => json!({ "b": hex(b) }),
            Value::List(items) => J::Array(items.iter().map(Value::to_json).collect()),
            Value::Str(s) => J::String(s.clone()),
            Value::ByteArray(b) => json!({ "ba": hex(b) }),
            Value::Tuple(items) => json!({ "t": items.iter().map(Value::to_json).collect::<Vec<_>>() }),
            Value::Dict(kv) => json!({ "d": kv.iter().map(|(k, v)| json!([k.to_json(), v.to_json()])).collect::<Vec<_>>() }),
            Value::Set { items, frozen } => {
                let a: Vec<J> = items.iter().map(Value::to_json).collect();
                if *frozen {
                    json!({ "fset": a })
                } else {
                    json!({ "set": a })
                }
            }
            Value::Array { code, items } => json!({ "arr": code, "v": items.iter().map(Value::to_json).collect::<Vec<_>>() }),
            Value::Shared { id, value } => json!({ "id": id, "v": value.to_json() }),
            Value::Ref(id) => json!({ "ref": id }),
            Value::Named(name) => json!({ "at": name }),
            Value::New { ty, attrs } | Value::Object { ty, attrs } => {
                let a: Vec<J> = attrs.iter().map(|(k, v)| json!([k, v.to_json()])).collect();
                if matches!(self, Value::New { .. }) {
                    json!({ "new": ty, "a": a })
                } else {
                    json!({ "o": ty, "a": a })
                }
            }
            Value::Opaque { ty, repr } => json!({ "r": repr, "ty": ty }),
        }
    }

    /// Whether this value can be rebuilt as a real argument (objects and
    /// opaque values can only be compared, not replayed).
    pub fn replayable(&self) -> bool {
        match self {
            Value::Object { .. } | Value::Opaque { .. } => false,
            Value::List(v) | Value::Tuple(v) | Value::Set { items: v, .. } => v.iter().all(Value::replayable),
            Value::Dict(kv) => kv.iter().all(|(k, v)| k.replayable() && v.replayable()),
            Value::New { attrs, .. } => attrs.iter().all(|(_, v)| v.replayable()),
            Value::Shared { value, .. } => value.replayable(),
            _ => true,
        }
    }

    /// Canonical text used for order-insensitive comparison and hashing.
    pub fn canonical(&self) -> String {
        match self {
            Value::Dict(kv) => {
                let mut items: Vec<String> = kv.iter().map(|(k, v)| format!("{}:{}", k.canonical(), v.canonical())).collect();
                items.sort();
                format!("{{d:{}}}", items.join(","))
            }
            Value::Set { items, frozen } => {
                let mut v: Vec<String> = items.iter().map(Value::canonical).collect();
                v.sort();
                format!("{{{}:{}}}", if *frozen { "fs" } else { "s" }, v.join(","))
            }
            Value::List(v) => format!("[{}]", v.iter().map(Value::canonical).collect::<Vec<_>>().join(",")),
            Value::Tuple(v) => format!("({})", v.iter().map(Value::canonical).collect::<Vec<_>>().join(",")),
            Value::New { ty, attrs } | Value::Object { ty, attrs } => {
                let mut a: Vec<String> = attrs.iter().map(|(k, v)| format!("{k}={}", v.canonical())).collect();
                a.sort();
                format!("{ty}({})", a.join(","))
            }
            Value::Shared { id, value } => format!("#{id}={}", value.canonical()),
            other => other.to_json().to_string(),
        }
    }

    pub fn from_json(j: &J) -> Result<Value> {
        Ok(match j {
            J::Null => Value::None,
            J::Bool(b) => Value::Bool(*b),
            J::Number(n) => {
                let s = n.to_string();
                if s.contains(['.', 'e', 'E']) {
                    bail!("bare JSON float `{s}` is not allowed; encode floats as {{\"f\": bits}}");
                }
                Value::Int(canonical_int(&s)?)
            }
            J::Array(items) => Value::List(items.iter().map(Value::from_json).collect::<Result<_>>()?),
            J::Object(m) => decode_tagged(m)?,
            J::String(s) => Value::Str(s.clone()),
        })
    }

    /// Short human-readable rendering used in reports and AI feedback.
    pub fn render(&self, max_items: usize) -> String {
        match self {
            Value::None => "None".into(),
            Value::Bool(b) => if *b { "True" } else { "False" }.into(),
            Value::Int(s) => s.clone(),
            Value::Float(f) => render_float(*f),
            Value::Bytes(b) => {
                let shown: Vec<String> = b.iter().take(max_items).map(|x| format!("{x:02x}")).collect();
                let more = if b.len() > max_items { format!(" …(+{})", b.len() - max_items) } else { String::new() };
                format!("b\"{}\"{more} (len {})", shown.join(""), b.len())
            }
            Value::List(items) => {
                let shown: Vec<String> = items.iter().take(max_items).map(|v| v.render(max_items)).collect();
                let more = if items.len() > max_items { format!(", …(+{} more)", items.len() - max_items) } else { String::new() };
                format!("[{}{more}] (len {})", shown.join(", "), items.len())
            }
            Value::Str(s) => {
                let n = s.chars().count();
                if n > max_items * 8 {
                    format!("{:?}… (len {n})", s.chars().take(max_items * 8).collect::<String>())
                } else {
                    format!("{s:?}")
                }
            }
            Value::ByteArray(b) => format!("bytearray({})", Value::Bytes(b.clone()).render(max_items)),
            Value::Tuple(items) => {
                let shown: Vec<String> = items.iter().take(max_items).map(|v| v.render(max_items)).collect();
                let more = if items.len() > max_items { ", …" } else { "" };
                let comma = if items.len() == 1 { "," } else { "" };
                format!("({}{comma}{more})", shown.join(", "))
            }
            Value::Dict(kv) => {
                let shown: Vec<String> = kv.iter().take(max_items).map(|(k, v)| format!("{}: {}", k.render(max_items), v.render(max_items))).collect();
                let more = if kv.len() > max_items { format!(", …(+{} more)", kv.len() - max_items) } else { String::new() };
                format!("{{{}{more}}}", shown.join(", "))
            }
            Value::Set { items, frozen } => {
                let shown: Vec<String> = items.iter().take(max_items).map(|v| v.render(max_items)).collect();
                let more = if items.len() > max_items { ", …" } else { "" };
                let body = format!("{{{}{more}}}", shown.join(", "));
                if *frozen {
                    format!("frozenset({body})")
                } else if items.is_empty() {
                    "set()".into()
                } else {
                    body
                }
            }
            Value::Array { code, items } => format!("array('{code}', {})", Value::List(items.clone()).render(max_items)),
            Value::Shared { value, .. } => value.render(max_items),
            Value::Ref(id) => format!("<value #{id} again>"),
            Value::Named(name) => name.rsplit(':').next().unwrap_or(name).to_string(),
            Value::New { ty, attrs } | Value::Object { ty, attrs } => {
                let shown: Vec<String> = attrs.iter().take(max_items).map(|(k, v)| format!("{k}={}", v.render(max_items))).collect();
                format!("{}({})", ty.rsplit(':').next().unwrap_or(ty), shown.join(", "))
            }
            Value::Opaque { ty, repr } => {
                let r: String = repr.chars().take(80).collect();
                format!("<{ty} {r}>")
            }
        }
    }
}

fn render_float(f: f64) -> String {
    if f.is_nan() {
        "nan".into()
    } else if f.is_infinite() {
        if f > 0.0 {
            "inf".into()
        } else {
            "-inf".into()
        }
    } else if f == 0.0 && f.is_sign_negative() {
        "-0.0".into()
    } else {
        format!("{f:?}")
    }
}

fn canonical_int(s: &str) -> Result<String> {
    let (neg, digits) = match s.strip_prefix('-') {
        Some(d) => (true, d),
        None => (false, s),
    };
    if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
        bail!("invalid integer `{s}`");
    }
    let trimmed = digits.trim_start_matches('0');
    if trimmed.is_empty() {
        return Ok("0".into());
    }
    Ok(if neg { format!("-{trimmed}") } else { trimmed.to_string() })
}

fn decode_tagged(m: &Map<String, J>) -> Result<Value> {
    if let Some(bits) = m.get("f") {
        let bits = bits.as_u64().or_else(|| bits.as_str().and_then(|s| s.parse().ok())).ok_or_else(|| anyhow!("float bits must be a u64"))?;
        return Ok(Value::Float(f64::from_bits(bits)));
    }
    if let Some(h) = m.get("b") {
        let h = h.as_str().ok_or_else(|| anyhow!("bytes must be hex string"))?;
        return Ok(Value::Bytes(unhex(h)?));
    }
    if let Some(h) = m.get("ba") {
        let h = h.as_str().ok_or_else(|| anyhow!("bytearray must be hex string"))?;
        return Ok(Value::ByteArray(unhex(h)?));
    }
    let list = |j: &J| -> Result<Vec<Value>> { j.as_array().ok_or_else(|| anyhow!("expected an array"))?.iter().map(Value::from_json).collect() };
    if let Some(t) = m.get("t") {
        return Ok(Value::Tuple(list(t)?));
    }
    if let Some(s) = m.get("set") {
        return Ok(Value::Set { items: list(s)?, frozen: false });
    }
    if let Some(s) = m.get("fset") {
        return Ok(Value::Set { items: list(s)?, frozen: true });
    }
    if let Some(d) = m.get("d") {
        let pairs = d.as_array().ok_or_else(|| anyhow!("dict must be an array of pairs"))?;
        let mut kv = Vec::with_capacity(pairs.len());
        for p in pairs {
            match p.as_array().map(Vec::as_slice) {
                Some([k, v]) => kv.push((Value::from_json(k)?, Value::from_json(v)?)),
                _ => bail!("dict entries must be [key, value] pairs"),
            }
        }
        return Ok(Value::Dict(kv));
    }
    if let Some(code) = m.get("arr").and_then(J::as_str) {
        return Ok(Value::Array { code: code.to_string(), items: list(m.get("v").unwrap_or(&J::Null))? });
    }
    if let Some(id) = m.get("id").and_then(J::as_u64) {
        return Ok(Value::Shared { id, value: Box::new(Value::from_json(m.get("v").unwrap_or(&J::Null))?) });
    }
    if let Some(id) = m.get("ref").and_then(J::as_u64) {
        return Ok(Value::Ref(id));
    }
    if let Some(name) = m.get("at").and_then(J::as_str) {
        return Ok(Value::Named(name.to_string()));
    }
    let new = m.get("new").and_then(J::as_str);
    if let Some(ty) = new.or_else(|| m.get("o").and_then(J::as_str)) {
        let mut attrs = vec![];
        for p in m.get("a").and_then(J::as_array).cloned().unwrap_or_default() {
            match p.as_array().map(Vec::as_slice) {
                Some([J::String(k), v]) => attrs.push((k.clone(), Value::from_json(v)?)),
                _ => bail!("object attributes must be [name, value] pairs"),
            }
        }
        let ty = ty.to_string();
        return Ok(if new.is_some() { Value::New { ty, attrs } } else { Value::Object { ty, attrs } });
    }
    if let Some(r) = m.get("r").and_then(J::as_str) {
        let ty = m.get("ty").and_then(J::as_str).unwrap_or("?").to_string();
        return Ok(Value::Opaque { ty, repr: r.to_string() });
    }
    bail!("unknown tagged value {:?}", m.keys().collect::<Vec<_>>())
}

pub fn hex(b: &[u8]) -> String {
    let mut s = String::with_capacity(b.len() * 2);
    for x in b {
        let _ = write!(s, "{x:02x}");
    }
    s
}

pub fn unhex(h: &str) -> Result<Vec<u8>> {
    if !h.len().is_multiple_of(2) {
        bail!("odd hex length");
    }
    (0..h.len()).step_by(2).map(|i| u8::from_str_radix(&h[i..i + 2], 16).map_err(|e| anyhow!("bad hex: {e}"))).collect()
}

/// Everything observable about one call of an implementation.
#[derive(Clone, Debug, PartialEq)]
pub struct Outcome {
    pub ret: Value,
    /// Final state of every mutable argument, in parameter order.
    pub mutated: Vec<Value>,
    /// Exception / error *type* raised, if any (messages are not compared).
    pub error: Option<String>,
    /// The native path declined the input and the reference produced the result.
    pub fallback: bool,
    /// The reference did not finish within the per-case time limit.
    pub timeout: bool,
}

impl Outcome {
    pub fn from_json(j: &J) -> Result<Outcome> {
        let o = j.as_object().ok_or_else(|| anyhow!("outcome must be an object"))?;
        // Borrowed, not cloned: `ret` and `mut` can hold large arrays.
        let get = |k: &str| o.get(k).unwrap_or(&J::Null);
        Ok(Outcome {
            ret: Value::from_json(get("ret"))?,
            mutated: match get("mut") {
                J::Array(a) => a.iter().map(Value::from_json).collect::<Result<_>>()?,
                J::Null => vec![],
                other => bail!("`mut` must be an array, got {other}"),
            },
            error: get("error").as_str().map(str::to_string),
            fallback: get("fallback").as_bool().unwrap_or(false),
            timeout: get("timeout").as_bool().unwrap_or(false),
        })
    }

    pub fn render(&self) -> String {
        let mut s = match &self.error {
            Some(e) => format!("raises {e}"),
            None => format!("returns {}", self.ret.render(8)),
        };
        if !self.mutated.is_empty() {
            let m: Vec<String> = self.mutated.iter().map(|v| v.render(8)).collect();
            let _ = write!(s, "; mutated args -> {}", m.join(", "));
        }
        s
    }
}

/// How strictly outputs are compared. Anything looser than bit-exact must be
/// approved by the developer in the contract.
#[derive(Clone, Copy, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
#[serde(default)]
pub struct ComparePolicy {
    /// Maximum distance in units-in-the-last-place for floats (0 = bit exact).
    pub float_ulps: u64,
    /// Maximum relative error for floats (0 = disabled).
    pub float_rel: f64,
    /// Treat any NaN as equal to any NaN (payload/sign ignored).
    pub nan_equal: bool,
}

impl Default for ComparePolicy {
    fn default() -> Self {
        ComparePolicy { float_ulps: 0, float_rel: 0.0, nan_equal: true }
    }
}

impl ComparePolicy {
    pub fn is_exact(&self) -> bool {
        self.float_ulps == 0 && self.float_rel == 0.0
    }
}

fn ulp_distance(a: f64, b: f64) -> u64 {
    // Map to a monotonically ordered integer line.
    fn key(x: f64) -> i128 {
        let bits = x.to_bits() as i64;
        if bits < 0 {
            (i64::MIN as i128) - (bits as i128)
        } else {
            bits as i128
        }
    }
    (key(a) - key(b)).unsigned_abs().min(u64::MAX as u128) as u64
}

pub fn floats_equal(a: f64, b: f64, p: &ComparePolicy) -> bool {
    if a.is_nan() || b.is_nan() {
        return if p.nan_equal { a.is_nan() && b.is_nan() } else { a.to_bits() == b.to_bits() };
    }
    if a.to_bits() == b.to_bits() {
        return true;
    }
    if p.is_exact() {
        return false;
    }
    if a.is_infinite() || b.is_infinite() {
        return a == b;
    }
    if p.float_ulps > 0 && ulp_distance(a, b) <= p.float_ulps {
        return true;
    }
    if p.float_rel > 0.0 {
        let scale = a.abs().max(b.abs());
        return (a - b).abs() <= p.float_rel * scale;
    }
    false
}

pub fn values_equal(a: &Value, b: &Value, p: &ComparePolicy) -> bool {
    match (a, b) {
        (Value::Float(x), Value::Float(y)) => floats_equal(*x, *y, p),
        (Value::List(x), Value::List(y)) | (Value::Tuple(x), Value::Tuple(y)) => x.len() == y.len() && x.iter().zip(y).all(|(u, v)| values_equal(u, v, p)),
        (Value::Dict(x), Value::Dict(y)) => {
            if x.len() != y.len() {
                return false;
            }
            let index: std::collections::HashMap<String, &Value> = y.iter().map(|(k, v)| (k.canonical(), v)).collect();
            x.iter().all(|(k, v)| index.get(&k.canonical()).is_some_and(|w| values_equal(v, w, p)))
        }
        (Value::Set { .. }, Value::Set { .. }) => a.canonical() == b.canonical(),
        (Value::Array { code: c1, items: x }, Value::Array { code: c2, items: y }) => {
            c1 == c2 && x.len() == y.len() && x.iter().zip(y).all(|(u, v)| values_equal(u, v, p))
        }
        // Numbered in the order in which they are met: the same numbers are the same places.
        (Value::Shared { id: i, value: x }, Value::Shared { id: j, value: y }) => i == j && values_equal(x, y, p),
        (Value::New { ty: t1, attrs: a1 }, Value::New { ty: t2, attrs: a2 }) | (Value::Object { ty: t1, attrs: a1 }, Value::Object { ty: t2, attrs: a2 }) => {
            t1 == t2
                && values_equal(
                    &Value::Dict(a1.iter().map(|(k, v)| (Value::Str(k.clone()), v.clone())).collect()),
                    &Value::Dict(a2.iter().map(|(k, v)| (Value::Str(k.clone()), v.clone())).collect()),
                    p,
                )
        }
        _ => a == b,
    }
}

/// Result of comparing a candidate outcome with the reference outcome.
#[derive(Clone, Debug, PartialEq)]
pub enum Verdict {
    Match,
    /// Reference timed out: the case carries no evidence either way.
    Inconclusive,
    Mismatch(String),
}

pub fn compare(reference: &Outcome, candidate: &Outcome, p: &ComparePolicy) -> Verdict {
    if reference.timeout {
        return Verdict::Inconclusive;
    }
    if candidate.timeout {
        return Verdict::Mismatch("candidate timed out".into());
    }
    match (&reference.error, &candidate.error) {
        (Some(a), Some(b)) if a == b => {}
        (None, None) => {}
        _ => return Verdict::Mismatch(format!("expected {}, got {}", reference.render(), candidate.render())),
    }
    if reference.error.is_none() && !values_equal(&reference.ret, &candidate.ret, p) {
        return Verdict::Mismatch(format!("expected return {}, got {}", reference.ret.render(8), candidate.ret.render(8)));
    }
    if reference.mutated.len() != candidate.mutated.len() || !reference.mutated.iter().zip(&candidate.mutated).all(|(a, b)| values_equal(a, b, p)) {
        return Verdict::Mismatch(format!("mutated arguments differ: expected {}, got {}", reference.render(), candidate.render()));
    }
    Verdict::Match
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn json_roundtrip_is_exact() {
        let vals = vec![
            Value::None,
            Value::Bool(true),
            Value::Int("123456789012345678901234567890".into()),
            Value::Int("-5".into()),
            Value::Float(-0.0),
            Value::Float(f64::NAN),
            Value::Float(f64::INFINITY),
            Value::Float(0.1),
            Value::Bytes(vec![0, 255, 16]),
            Value::List(vec![Value::int(1), Value::Float(2.5)]),
            Value::Str("héllo\n".into()),
            Value::ByteArray(vec![1, 2]),
            Value::Tuple(vec![Value::int(1), Value::Str("a".into())]),
            Value::Dict(vec![(Value::Str("k".into()), Value::List(vec![]))]),
            Value::Set { items: vec![Value::int(3), Value::int(1)], frozen: true },
            Value::Object { ty: "m.Point".into(), attrs: vec![("x".into(), Value::int(1))] },
            Value::New { ty: "m:Point".into(), attrs: vec![("x".into(), Value::Float(1.5)), ("next".into(), Value::Ref(2))] },
            Value::Array { code: "d".into(), items: vec![Value::Float(-0.0)] },
            Value::Shared { id: 7, value: Box::new(Value::List(vec![Value::int(1)])) },
            Value::Ref(7),
            Value::Named("m:Point".into()),
            Value::Opaque { ty: "m.Thing".into(), repr: "<Thing>".into() },
        ];
        for v in vals {
            let j = v.to_json();
            let text = serde_json::to_string(&j).unwrap();
            let back = Value::from_json(&serde_json::from_str(&text).unwrap()).unwrap();
            match (&v, &back) {
                (Value::Float(a), Value::Float(b)) => assert_eq!(a.to_bits(), b.to_bits()),
                _ => assert_eq!(v, back),
            }
        }
    }

    #[test]
    fn huge_ints_are_not_rounded() {
        let j: J = serde_json::from_str("[340282366920938463463374607431768211457]").unwrap();
        let v = Value::from_json(&j).unwrap();
        assert_eq!(v, Value::List(vec![Value::Int("340282366920938463463374607431768211457".into())]));
    }

    #[test]
    fn exact_float_policy() {
        let p = ComparePolicy::default();
        assert!(floats_equal(f64::NAN, -f64::NAN, &p));
        assert!(!floats_equal(0.0, -0.0, &p));
        assert!(!floats_equal(1.0, 1.0 + f64::EPSILON, &p));
        let loose = ComparePolicy { float_ulps: 2, ..p };
        assert!(floats_equal(1.0, 1.0 + f64::EPSILON, &loose));
        assert!(floats_equal(0.0, -0.0, &loose));
    }

    #[test]
    fn int_and_float_are_different_types() {
        let p = ComparePolicy::default();
        assert!(!values_equal(&Value::int(1), &Value::Float(1.0), &p));
        assert!(!values_equal(&Value::int(1), &Value::Bool(true), &p));
    }

    #[test]
    fn objects_arrays_and_shared_values() {
        let p = ComparePolicy::default();
        let shared = |id: u64, x: i128| Value::Shared { id, value: Box::new(Value::List(vec![Value::int(x)])) };
        let object = |next: Value| Value::New { ty: "m:Node".into(), attrs: vec![("v".into(), Value::int(1)), ("next".into(), next)] };
        assert!(values_equal(&object(shared(1, 5)), &object(shared(1, 5)), &p));
        assert!(!values_equal(&object(shared(1, 5)), &object(shared(1, 6)), &p));
        // The same list twice is not two equal lists.
        let twice = Value::Tuple(vec![shared(1, 5), Value::Ref(1)]);
        let two = Value::Tuple(vec![Value::List(vec![Value::int(5)]), Value::List(vec![Value::int(5)])]);
        assert!(values_equal(&twice, &twice.clone(), &p) && !values_equal(&twice, &two, &p));
        let array = |code: &str| Value::Array { code: code.into(), items: vec![Value::int(1)] };
        assert!(values_equal(&array("i"), &array("i"), &p) && !values_equal(&array("i"), &array("q"), &p));
        assert!(!values_equal(&array("i"), &Value::List(vec![Value::int(1)]), &p));
        assert!(twice.replayable() && object(array("d")).replayable() && Value::Named("m:f".into()).replayable());
        assert!(!object(Value::Opaque { ty: "t".into(), repr: "r".into() }).replayable());
        assert_eq!(object(array("i")).render(4), "Node(v=1, next=array('i', [1] (len 1)))");
    }

    #[test]
    fn compare_errors_and_mutation() {
        let p = ComparePolicy::default();
        let ok = |r: i128| Outcome { ret: Value::int(r), mutated: vec![], error: None, fallback: false, timeout: false };
        assert_eq!(compare(&ok(1), &ok(1), &p), Verdict::Match);
        assert!(matches!(compare(&ok(1), &ok(2), &p), Verdict::Mismatch(_)));
        let err = Outcome { error: Some("ZeroDivisionError".into()), ..ok(0) };
        assert_eq!(compare(&err, &Outcome { ret: Value::int(99), ..err.clone() }, &p), Verdict::Match);
        assert!(matches!(compare(&err, &ok(0), &p), Verdict::Mismatch(_)));
        let to = Outcome { timeout: true, ..ok(0) };
        assert_eq!(compare(&to, &ok(5), &p), Verdict::Inconclusive);
    }
}
