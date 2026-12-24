//! Behavioral contracts.
//!
//! A contract is the machine-readable description of what an optimized
//! implementation must preserve. Every fact carries its provenance:
//!
//! * `language`  – follows from the source language's semantics
//! * `inferred`  – derived by static analysis (may be wrong; needs approval
//!   before a candidate may *rely* on it, unless it is runtime-guarded)
//! * `developer` – explicitly approved by the developer in `bfa.toml`
//!
//! Candidates (especially AI-generated ones) must declare the facts they rely
//! on. A candidate cannot invent a convenient precondition: any assumption
//! that is not a language/developer fact, or an inferred fact the developer
//! approved, blocks acceptance.

use crate::types::{RetTy, Scalar, Ty};
use crate::value::ComparePolicy;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::fmt::Write as _;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Provenance {
    Language,
    Inferred,
    Developer,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Fact {
    pub id: String,
    pub text: String,
    pub provenance: Provenance,
    /// Checked at run time by the adapter's boundary glue (e.g. a module
    /// constant still has its value); relying on it is always safe.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub guarded: bool,
    /// A precondition of native replacement as a whole (e.g. purity). Shown
    /// prominently in reports; candidates may rely on it.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub precondition: bool,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Param {
    pub name: String,
    #[serde(rename = "type")]
    pub ty: Ty,
}

/// A number in a domain bound: integers stay exact.
#[derive(Clone, Copy, Debug, PartialEq, Serialize)]
#[serde(untagged)]
pub enum Num {
    Int(i64),
    Float(f64),
}

/// By hand rather than `#[serde(untagged)]`: with serde_json's
/// `arbitrary_precision`, a buffered untagged number arrives as a map, and a
/// float bound such as `min = 0.0` failed to parse in the guard harness.
impl<'de> Deserialize<'de> for Num {
    fn deserialize<D: serde::Deserializer<'de>>(d: D) -> Result<Num, D::Error> {
        struct V;
        impl<'de> serde::de::Visitor<'de> for V {
            type Value = Num;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("a number")
            }
            fn visit_i64<E: serde::de::Error>(self, v: i64) -> Result<Num, E> {
                Ok(Num::Int(v))
            }
            fn visit_u64<E: serde::de::Error>(self, v: u64) -> Result<Num, E> {
                i64::try_from(v).map(Num::Int).map_err(|_| E::custom(format!("{v} is out of the int64 range")))
            }
            fn visit_f64<E: serde::de::Error>(self, v: f64) -> Result<Num, E> {
                Ok(Num::Float(v))
            }
            fn visit_str<E: serde::de::Error>(self, v: &str) -> Result<Num, E> {
                if let Ok(i) = v.parse::<i64>() {
                    return Ok(Num::Int(i));
                }
                v.parse::<f64>().map(Num::Float).map_err(|_| E::custom(format!("{v:?} is not a number")))
            }
            // serde_json with arbitrary_precision: {"$serde_json::private::Number": "1.5"}.
            fn visit_map<A: serde::de::MapAccess<'de>>(self, mut m: A) -> Result<Num, A::Error> {
                let (_, text): (String, String) = m.next_entry()?.ok_or_else(|| serde::de::Error::custom("empty map is not a number"))?;
                self.visit_str(&text)
            }
        }
        d.deserialize_any(V)
    }
}

impl Num {
    pub fn as_f64(self) -> f64 {
        match self {
            Num::Int(i) => i as f64,
            Num::Float(f) => f,
        }
    }
    pub fn as_i128_floor(self) -> i128 {
        match self {
            Num::Int(i) => i as i128,
            Num::Float(f) => f.floor() as i128,
        }
    }
    pub fn as_i128_ceil(self) -> i128 {
        match self {
            Num::Int(i) => i as i128,
            Num::Float(f) => f.ceil() as i128,
        }
    }
}

/// Developer-approved restriction of one parameter's input domain. For
/// sequences, `min`/`max` bound the elements.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct ParamDomain {
    pub min: Option<Num>,
    pub max: Option<Num>,
    pub min_len: Option<usize>,
    pub max_len: Option<usize>,
    pub allow_nan: Option<bool>,
    pub allow_inf: Option<bool>,
}

impl ParamDomain {
    pub fn describe(&self) -> String {
        let mut parts = vec![];
        if let Some(m) = self.min {
            parts.push(format!("min {}", num_str(m)));
        }
        if let Some(m) = self.max {
            parts.push(format!("max {}", num_str(m)));
        }
        if let Some(m) = self.min_len {
            parts.push(format!("len ≥ {m}"));
        }
        if let Some(m) = self.max_len {
            parts.push(format!("len ≤ {m}"));
        }
        if self.allow_nan == Some(false) {
            parts.push("no NaN".into());
        }
        if self.allow_inf == Some(false) {
            parts.push("no ±inf".into());
        }
        parts.join(", ")
    }
}

fn num_str(n: Num) -> String {
    match n {
        Num::Int(i) => i.to_string(),
        Num::Float(f) => format!("{f:?}"),
    }
}

/// What tests may make up for a parameter whose numbers say how much memory the function takes.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Size {
    /// Numbers up to this one, below zero too.
    pub most: u32,
    /// And some for which no memory is enough: the function fails at once, and its kernel has to hand the call back.
    #[serde(default)]
    pub huge: bool,
}

/// What of a parameter belongs to the structure of the arguments.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Fixed {
    /// Its value, or all of its values.
    All,
    /// How many values it has.
    Length,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Contract {
    /// Fully qualified source function, e.g. `kernels.sum_squares`.
    pub function: String,
    pub language: String,
    /// Native kernel symbol, e.g. `bfa_kernels_sum_squares`.
    pub symbol: String,
    pub params: Vec<Param>,
    pub returns: RetTy,
    #[serde(default)]
    pub facts: Vec<Fact>,
    #[serde(default)]
    pub domain: BTreeMap<String, ParamDomain>,
    /// Groups of sequence parameters that must have equal length (developer).
    #[serde(default)]
    pub equal_len: Vec<Vec<String>>,
    #[serde(default)]
    pub compare: ComparePolicy,
    /// The arguments come in memory, not in registers: the kernel's only argument is the address of a block with one
    /// 8-byte word for each. For functions with more arguments than a kernel's registers hold.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub block: bool,
    /// Parameters that say how the arguments hang together, where the source language passes objects or lists of lists
    /// and the kernel gets their numbers: where each row lies, how many items there are. Made-up values there belong to
    /// no arguments of the function at all, so tests keep them as they are in calls that exist.
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub structure: BTreeMap<String, Fixed>,
    /// Parameters whose numbers say how much memory the function takes, and how large made-up ones may be.
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub sizes: BTreeMap<String, Size>,
    /// Inferred fact ids the developer has approved candidates to rely on.
    #[serde(default)]
    pub approved: Vec<String>,
    /// Original source of the function (for humans and AI context).
    #[serde(default)]
    pub source: String,
    /// Opaque adapter data (runtime guards etc.); the core never interprets it.
    #[serde(default)]
    pub adapter: serde_json::Value,
}

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct AssumptionCheck {
    /// (fact id, provenance) pairs that are allowed.
    pub approved: Vec<(String, Provenance)>,
    /// Inferred facts relied upon without developer approval.
    pub needs_approval: Vec<String>,
    /// Assumptions that match no fact in the contract.
    pub unknown: Vec<String>,
}

impl AssumptionCheck {
    pub fn ok(&self) -> bool {
        self.needs_approval.is_empty() && self.unknown.is_empty()
    }
}

/// Register class of a kernel argument.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ArgClass {
    /// Integers, booleans, addresses and lengths.
    Int,
    Float,
}

impl ArgClass {
    pub fn of(s: Scalar) -> ArgClass {
        if s.is_float() {
            ArgClass::Float
        } else {
            ArgClass::Int
        }
    }
}

/// One kernel argument, in ABI order.
#[derive(Clone, Debug, PartialEq)]
pub struct AbiArg {
    pub class: ArgClass,
    pub name: String,
    pub what: String,
}

fn scalar_meaning(s: Scalar) -> String {
    match s {
        Scalar::Bool => "bool (only the low byte is defined: 0 or 1)".into(),
        Scalar::F32 => "f32 (the low 32 bits of the register)".into(),
        Scalar::F64 => "f64".into(),
        s if s.abi_size() < 8 => format!("{s} (only the low {} bits are defined)", s.abi_size() * 8),
        s => format!("{s} scalar"),
    }
}

/// The registers of the kernel ABI on one architecture.
pub struct AbiRegs {
    pub convention: &'static str,
    pub int: &'static [&'static str],
    pub float: &'static [&'static str],
    pub ret: &'static str,
    pub preserve: &'static str,
}

impl AbiRegs {
    pub fn of(arch: &str) -> Option<AbiRegs> {
        match arch {
            "x86_64" => Some(AbiRegs {
                convention: "System V AMD64",
                int: &["rdi", "rsi", "rdx", "rcx", "r8", "r9"],
                float: &["xmm0", "xmm1", "xmm2", "xmm3", "xmm4", "xmm5", "xmm6", "xmm7"],
                ret: "eax",
                preserve: "rbx, rbp, r12-r15 and rsp, the MXCSR and x87 control bits, and a clear direction flag",
            }),
            "aarch64" => Some(AbiRegs {
                convention: "AAPCS64",
                int: &["x0", "x1", "x2", "x3", "x4", "x5", "x6", "x7"],
                float: &["d0", "d1", "d2", "d3", "d4", "d5", "d6", "d7"],
                ret: "w0",
                preserve: "x19-x29, sp, the low 64 bits of d8-d15, and FPCR",
            }),
            _ => None,
        }
    }
}

impl Contract {
    /// Fill derived fields and synthesize developer facts from the domain and
    /// comparison policy. Idempotent.
    pub fn normalize(&mut self) {
        self.facts.retain(|f| !f.id.starts_with("dev."));
        for (name, d) in &self.domain {
            self.facts.push(Fact {
                id: format!("dev.domain.{name}"),
                text: format!("`{name}` is restricted to: {}", d.describe()),
                provenance: Provenance::Developer,
                guarded: false,
                precondition: false,
            });
        }
        for group in &self.equal_len {
            self.facts.push(Fact {
                id: format!("dev.equal_len.{}", group.join("_")),
                text: format!("sequences {} always have equal length", group.join(", ")),
                provenance: Provenance::Developer,
                guarded: false,
                precondition: false,
            });
        }
        if !self.compare.is_exact() {
            self.facts.push(Fact {
                id: "dev.float_tolerance".into(),
                text: format!(
                    "float results may differ by ≤ {} ulps or ≤ {} relative error (reassociation/FMA allowed)",
                    self.compare.float_ulps, self.compare.float_rel
                ),
                provenance: Provenance::Developer,
                guarded: false,
                precondition: false,
            });
        }
        for id in self.approved.clone() {
            if let Some(f) = self.facts.iter().find(|f| f.id == id) {
                if f.provenance == Provenance::Inferred {
                    let text = f.text.clone();
                    self.facts.push(Fact {
                        id: format!("dev.approved.{id}"),
                        text: format!("developer approved inferred fact `{id}`: {text}"),
                        provenance: Provenance::Developer,
                        guarded: false,
                        precondition: false,
                    });
                }
            }
        }
    }

    pub fn fact(&self, id: &str) -> Option<&Fact> {
        self.facts.iter().find(|f| f.id == id)
    }

    pub fn has_mutation(&self) -> bool {
        self.params.iter().any(|p| p.ty.is_mut())
    }

    pub fn param_domain(&self, name: &str) -> Option<&ParamDomain> {
        self.domain.get(name)
    }

    /// Whether the function makes things as long as a number says, for all one can see: a guess by the words in it.
    pub fn makes_memory(&self) -> bool {
        let words: &[&str] = match self.language.as_str() {
            "python" => &[
                "] *",
                "* [",
                ",) *",
                "' *",
                "\" *",
                "* '",
                "* \"",
                "bytearray(",
                "bytes(",
                "list(range(",
                "tuple(range(",
                "array(",
                "zeros(",
                "ones(",
                "full(",
                "empty(",
                "arange(",
                "linspace(",
                "repeat(",
                "tile(",
                "just(",
                "center(",
                "zfill(",
            ],
            "ruby" => &["Array.new", "String.new", "] *", "' *", "\" *", "just(", "center(", "to_a"],
            "javascript" => &["Array(", "Array.from", "Buffer", "repeat(", "pad"],
            "php" => &["array_fill", "array_pad", "range(", "repeat(", "str_pad", "SplFixedArray"],
            "lua" => &["rep(", "table.create"],
            "r" => {
                &["numeric(", "integer(", "double(", "logical(", "character(", "complex(", "raw(", "vector(", "matrix(", "array(", "rep", "seq", ":", "diag("]
            }
            "go" => &["make(", "Repeat("],
            "java" => &["new ", "repeat(", "nCopies("],
            "csharp" => &["new ", "Repeat(", "Range(", "stackalloc"],
            "c" | "cpp" => &["alloc", "new ", "vector", "string", "resize(", "reserve(", "assign("],
            "rust" => &["vec!", "with_capacity", "Vec<", "repeat(", "resize(", "collect"],
            _ => &[],
        };
        // x ** 2 is a number like others, and x ** n one of any length.
        let power = |(i, _): (usize, &str)| !self.source[i + 2..].trim_start().starts_with(|c: char| c.is_ascii_digit());
        words.iter().any(|w| self.source.contains(w)) || ["python", "ruby"].contains(&self.language.as_str()) && self.source.match_indices("**").any(power)
    }

    /// The contract that made-up cases keep to: a number that says how much memory the function takes stays small, unless the
    /// developer says what it may be. Which ones do, adapters know of functions that they can lower.
    pub fn for_cases(&self) -> Contract {
        let mut c = self.clone();
        if self.adapter["lowerable"] != true && self.makes_memory() {
            let any = self.params.iter().filter(|p| p.ty.elem().is_int() && p.ty.elem() != Scalar::U8);
            c.sizes.extend(any.map(|p| (p.name.clone(), Size { most: 64, huge: true })));
        }
        for (name, size) in &c.sizes {
            let d = c.domain.entry(name.clone()).or_default();
            let most = size.most as i128;
            let int = |x: i128| Some(Num::Int(x.clamp(i64::MIN as i128, i64::MAX as i128) as i64));
            match (d.min, d.max) {
                (None, None) => {
                    (d.min, d.max) = (int(-most), int(most));
                    d.allow_nan = d.allow_nan.or(Some(true));
                }
                (Some(low), None) => d.max = int(most.max(low.as_i128_ceil().saturating_add(most))),
                (None, Some(high)) => d.min = int((-most).min(high.as_i128_floor().saturating_sub(most))),
                _ => {}
            }
        }
        c
    }

    pub fn check_assumptions(&self, assumptions: &[String]) -> AssumptionCheck {
        let mut out = AssumptionCheck::default();
        for a in assumptions {
            let a = a.trim();
            match self.fact(a) {
                Some(f) => match f.provenance {
                    Provenance::Language | Provenance::Developer => out.approved.push((f.id.clone(), f.provenance)),
                    Provenance::Inferred => {
                        if f.guarded || f.precondition || self.approved.iter().any(|x| x == a) {
                            out.approved.push((f.id.clone(), Provenance::Developer))
                        } else {
                            out.needs_approval.push(a.to_string())
                        }
                    }
                },
                None => out.unknown.push(a.to_string()),
            }
        }
        out
    }

    /// The kernel's arguments in ABI order: per scalar parameter one value,
    /// per sequence its address and its length, then the result's address.
    pub fn abi_args(&self) -> Vec<AbiArg> {
        let mut v = vec![];
        let mut push = |class, name: String, what: String| v.push(AbiArg { class, name, what });
        for p in &self.params {
            let e = p.ty.elem();
            match p.ty {
                Ty::Scalar(s) => push(ArgClass::of(s), p.name.clone(), scalar_meaning(s)),
                Ty::Slice(_) | Ty::MutSlice(_) => {
                    let access = if p.ty.is_mut() { "read and written in place" } else { "read-only" };
                    push(
                        ArgClass::Int,
                        p.name.clone(),
                        format!("address of the first element ({access}, {e} elements of {} byte(s); may be NULL when empty)", e.abi_size()),
                    );
                    push(ArgClass::Int, format!("{}_len", p.name), "number of elements (u64)".into());
                }
            }
        }
        if let RetTy::Scalar(s) = self.returns {
            push(ArgClass::Int, "out".into(), format!("where to store the result ({s}, {} byte(s)) before returning BFA_OK", s.abi_size()));
        }
        v
    }

    /// Whether a kernel can get its arguments on `arch`: each in a register, or all of them in a block.
    pub fn abi_fits(&self, arch: &str) -> Result<(), String> {
        let regs = AbiRegs::of(arch).ok_or_else(|| format!("no kernel ABI for {arch}"))?;
        if self.block {
            return Ok(());
        }
        let args = self.abi_args();
        for (class, have, what) in [(ArgClass::Int, regs.int.len(), "integer/pointer"), (ArgClass::Float, regs.float.len(), "floating-point")] {
            let n = args.iter().filter(|a| a.class == class).count();
            if n > have {
                return Err(format!(
                    "{}: {n} {what} arguments, but the kernel ABI on {arch} passes every argument in a register and has {have}",
                    self.function
                ));
            }
        }
        Ok(())
    }

    /// The kernel ABI on `arch`, register by register: what a kernel written
    /// by hand or by a model has to implement.
    pub fn abi(&self, arch: &str, os: &str) -> String {
        let Some(regs) = AbiRegs::of(arch) else { return format!("no kernel ABI for {arch}") };
        let mut t = String::new();
        let mangled = if os == "macos" { format!(" (Mach-O symbol `_{}`)", self.symbol) } else { String::new() };
        let how = if self.block { "the arguments come in a block of 8-byte words" } else { "every argument travels in a register" };
        let _ = writeln!(t, "Kernel ABI v1 on {arch} ({}); {how}.", regs.convention);
        let _ = writeln!(t, "symbol  `{}`{mangled}: global, exported", self.symbol);
        if self.block {
            let _ = writeln!(t, "{:<7} args: address of the block, which is read-only; its words, by their byte offsets:", regs.int[0]);
        }
        let (mut ni, mut nf) = (0, 0);
        for (k, a) in self.abi_args().into_iter().enumerate() {
            if self.block {
                let _ = writeln!(t, "{:<7} {}: {}", format!("+{}", 8 * k), a.name, a.what.replace("the register", "the word"));
                continue;
            }
            let reg = match a.class {
                ArgClass::Int => {
                    ni += 1;
                    regs.int.get(ni - 1).copied()
                }
                ArgClass::Float => {
                    nf += 1;
                    regs.float.get(nf - 1).copied()
                }
            };
            let _ = writeln!(t, "{:<7} {}: {}", reg.unwrap_or("(none)"), a.name, a.what);
        }
        let _ = writeln!(t, "{:<7} status: 0 = BFA_OK (result stored), 1 = BFA_FALLBACK (the caller runs the original instead)", regs.ret);
        let _ = writeln!(t, "Preserve {}; the guard harness checks them on every call.", regs.preserve);
        t.push_str("Touch no byte outside the inputs and the result: inputs end flush against an unmapped page, and read-only inputs are mapped read-only.\n");
        if let Err(e) = self.abi_fits(arch) {
            let _ = writeln!(t, "Does not fit: {e}.");
        }
        t
    }

    /// Stable content hash: anything that changes what "correct" means changes it.
    pub fn hash(&self) -> String {
        let mut c = self.clone();
        c.source = c.source.trim().to_string();
        let text = serde_json::to_string(&c).expect("contract serializes");
        let mut h = Sha256::new();
        h.update(text.as_bytes());
        crate::hash::hex_prefix(&h.finalize(), 16)
    }

    pub fn summary(&self) -> String {
        let params: Vec<String> = self.params.iter().map(|p| format!("{}: {}", p.name, p.ty)).collect();
        format!("{}({}) -> {}", self.function, params.join(", "), self.returns)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::types::Scalar;

    pub fn sample() -> Contract {
        let mut c = Contract {
            function: "k.sum_squares".into(),
            language: "python".into(),
            symbol: "bfa_k_sum_squares".into(),
            params: vec![Param { name: "xs".into(), ty: Ty::Slice(Scalar::BigInt) }],
            returns: RetTy::Scalar(Scalar::BigInt),
            facts: vec![
                Fact {
                    id: "lang.int_arbitrary_precision".into(),
                    text: "ints are unbounded".into(),
                    provenance: Provenance::Language,
                    guarded: false,
                    precondition: false,
                },
                Fact { id: "inferred.pure".into(), text: "no side effects".into(), provenance: Provenance::Inferred, guarded: false, precondition: false },
                Fact { id: "inferred.const.K".into(), text: "K == 3".into(), provenance: Provenance::Inferred, guarded: true, precondition: false },
            ],
            domain: BTreeMap::new(),
            equal_len: vec![],
            compare: ComparePolicy::default(),
            block: false,
            structure: BTreeMap::new(),
            sizes: BTreeMap::new(),
            approved: vec![],
            source: String::new(),
            adapter: serde_json::Value::Null,
        };
        c.normalize();
        c
    }

    #[test]
    fn abi_is_described_register_by_register() {
        let c = sample();
        let x = c.abi("x86_64", "linux");
        assert!(x.contains("rdi     xs: address of the first element (read-only, bigint elements of 8 byte(s)"), "{x}");
        assert!(x.contains("rsi     xs_len: number of elements"));
        assert!(x.contains("rdx     out: where to store the result"));
        assert!(x.contains("eax     status: 0 = BFA_OK"));
        let a = c.abi("aarch64", "macos");
        assert!(a.contains("x2      out:") && a.contains("_bfa_k_sum_squares") && a.contains("x19-x29"), "{a}");
        let mut wide = sample();
        wide.params = (0..4).map(|i| Param { name: format!("s{i}"), ty: Ty::Slice(Scalar::F64) }).collect();
        assert!(wide.abi_fits("x86_64").unwrap_err().contains("9 integer/pointer arguments"));
        assert!(wide.abi_fits("aarch64").unwrap_err().contains("has 8"));
        wide.params.pop();
        assert!(wide.abi_fits("aarch64").is_ok() && wide.abi_fits("x86_64").is_err());
        // More than registers hold: a block, the same on every machine.
        wide.block = true;
        assert!(wide.abi_fits("x86_64").is_ok());
        let x = wide.abi("x86_64", "linux");
        assert!(x.contains("in a block of 8-byte words") && x.contains("rdi     args: address of the block"), "{x}");
        assert!(x.contains("+0      s0: address") && x.contains("+8      s0_len:") && x.contains("+48     out: where"), "{x}");
    }

    #[test]
    fn what_most_contracts_do_not_say_leaves_no_trace() {
        // Contracts are stored in ports and compared as text.
        let mut c = sample();
        let text = serde_json::to_string(&c).unwrap();
        assert!(!text.contains("block") && !text.contains("structure") && !text.contains("sizes"), "{text}");
        c.block = true;
        c.structure.insert("xs".into(), Fixed::Length);
        let back: Contract = serde_json::from_str(&serde_json::to_string(&c).unwrap()).unwrap();
        assert_eq!(back, c);
        assert!(serde_json::to_string(&c).unwrap().contains(r#""structure":{"xs":"length"}"#));
    }

    #[test]
    fn sizes_keep_made_up_numbers_small() {
        let domain = |min: Option<i64>, max: Option<i64>| {
            let mut c = sample();
            c.sizes.insert("xs".into(), Size { most: 64, huge: true });
            if min.is_some() || max.is_some() {
                c.domain.insert("xs".into(), ParamDomain { min: min.map(Num::Int), max: max.map(Num::Int), ..Default::default() });
            }
            let d = c.for_cases().domain.remove("xs").unwrap();
            (d.min.unwrap().as_i128_ceil(), d.max.unwrap().as_i128_floor())
        };
        assert_eq!(domain(None, None), (-64, 64));
        assert_eq!(domain(Some(1), None), (1, 65));
        assert_eq!(domain(Some(-500), None), (-500, 64));
        assert_eq!(domain(None, Some(1000)), (-64, 1000));
        assert_eq!(domain(None, Some(-1000)), (-1064, -1000));
        assert_eq!(domain(Some(1), Some(5000)), (1, 5000), "the developer knows");
        assert_eq!(domain(Some(i64::MAX - 1), None), (i64::MAX as i128 - 1, i64::MAX as i128));
        assert!(sample().for_cases().domain.is_empty());
        // Of a function that BFA cannot lower, its words are all there is to go by.
        let sizes = |language: &str, source: &str, lowerable: bool| {
            let mut c = sample();
            (c.language, c.source, c.adapter) = (language.into(), source.into(), serde_json::json!({"lowerable": lowerable}));
            c.for_cases().sizes.contains_key("xs")
        };
        assert!(sizes("python", "return [0] * n", false) && !sizes("python", "return [0] * n", true));
        assert!(!sizes("python", "return n * 3 + n ** 2", false) && sizes("python", "return 3 ** n", false));
        assert!(sizes("java", "int[] a = new int[n];", false) && !sizes("java", "return n + 1;", false));
    }

    #[test]
    fn assumptions_need_provenance() {
        let mut c = sample();
        let r = c.check_assumptions(&["lang.int_arbitrary_precision".into(), "inferred.pure".into(), "xs_is_sorted".into()]);
        assert_eq!(r.approved.len(), 1);
        assert_eq!(r.needs_approval, vec!["inferred.pure".to_string()]);
        assert_eq!(r.unknown, vec!["xs_is_sorted".to_string()]);
        assert!(!r.ok());
        assert!(c.check_assumptions(&["inferred.const.K".into()]).ok(), "guarded facts are safe");
        c.approved.push("inferred.pure".into());
        c.normalize();
        assert!(c.check_assumptions(&["inferred.pure".into()]).ok());
    }

    #[test]
    fn developer_facts_are_synthesized() {
        let mut c = sample();
        c.domain.insert("xs".into(), ParamDomain { max_len: Some(10), ..Default::default() });
        c.compare.float_ulps = 4;
        c.normalize();
        assert!(c.fact("dev.domain.xs").is_some());
        assert!(c.fact("dev.float_tolerance").is_some());
        c.normalize();
        assert_eq!(c.facts.iter().filter(|f| f.id == "dev.domain.xs").count(), 1);
    }

    #[test]
    fn hash_changes_with_semantics() {
        let a = sample();
        let mut b = sample();
        b.compare.float_ulps = 1;
        assert_ne!(a.hash(), b.hash());
    }

    #[test]
    fn domain_bounds_parse_as_ints_and_floats_through_buffering() {
        // An untagged enum around ParamDomain buffers its content: the
        // guard harness reads contracts this way.
        #[derive(serde::Deserialize)]
        #[serde(untagged)]
        enum Wrap {
            D(ParamDomain),
        }
        for (text, min, max) in [(r#"{"min": 0.0, "max": 2.5}"#, Num::Float(0.0), Num::Float(2.5)), (r#"{"min": -3, "max": 7}"#, Num::Int(-3), Num::Int(7))] {
            let Wrap::D(d) = serde_json::from_str::<Wrap>(text).unwrap();
            assert_eq!((d.min, d.max), (Some(min), Some(max)), "{text}");
            let d: ParamDomain = serde_json::from_str(text).unwrap();
            assert_eq!((d.min, d.max), (Some(min), Some(max)), "{text}");
        }
    }
}
