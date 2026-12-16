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

use crate::types::{c_ident, RetTy, Ty};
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
    /// C identifier used at the kernel ABI (filled by `Contract::normalize`).
    #[serde(default)]
    pub c_name: String,
}

/// A number in a domain bound: integers stay exact.
#[derive(Clone, Copy, Debug, PartialEq, Serialize, Deserialize)]
#[serde(untagged)]
pub enum Num {
    Int(i64),
    Float(f64),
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

impl Contract {
    /// Fill derived fields and synthesize developer facts from the domain and
    /// comparison policy. Idempotent.
    pub fn normalize(&mut self) {
        let mut used = std::collections::HashSet::new();
        for p in &mut self.params {
            let mut c = c_ident(&p.name);
            while !used.insert(c.clone()) {
                c.push('_');
            }
            p.c_name = c;
        }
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

    /// Kernel ABI v1 prototype, without trailing semicolon.
    pub fn c_prototype(&self) -> String {
        let mut args: Vec<String> = vec![];
        for p in &self.params {
            let ct = p.ty.elem().c_type();
            match p.ty {
                Ty::Scalar(_) => args.push(format!("{ct} {}", p.c_name)),
                Ty::Slice(_) => {
                    args.push(format!("const {ct}* {}", p.c_name));
                    args.push(format!("size_t {}_len", p.c_name));
                }
                Ty::MutSlice(_) => {
                    args.push(format!("{ct}* {}", p.c_name));
                    args.push(format!("size_t {}_len", p.c_name));
                }
            }
        }
        if let RetTy::Scalar(s) = self.returns {
            args.push(format!("{}* out", s.c_type()));
        }
        if args.is_empty() {
            args.push("void".into());
        }
        format!("int32_t {}({})", self.symbol, args.join(", "))
    }

    /// The header every candidate is compiled against. A candidate whose
    /// definition disagrees with this prototype fails to compile, which is the
    /// first ABI check.
    pub fn header(&self) -> String {
        let mut h = String::new();
        let _ = writeln!(h, "/* Generated by BlazinglyFastAnything — kernel ABI v1. Do not edit. */");
        let _ = writeln!(h, "/* Contract: {} ({}) */", self.function, self.language);
        h.push_str(
            "#ifndef BFA_KERNEL_H\n#define BFA_KERNEL_H\n#include <stdint.h>\n#include <stddef.h>\n#include <stdbool.h>\n\
             #define BFA_OK 0\n#define BFA_FALLBACK 1\n#define BFA_EXPORT __attribute__((visibility(\"default\")))\n",
        );
        let _ = writeln!(h, "BFA_EXPORT {};", self.c_prototype());
        h.push_str("#endif\n");
        h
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
            params: vec![Param { name: "xs".into(), ty: Ty::Slice(Scalar::BigInt), c_name: String::new() }],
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
            approved: vec![],
            source: String::new(),
            adapter: serde_json::Value::Null,
        };
        c.normalize();
        c
    }

    #[test]
    fn prototype_and_header() {
        let c = sample();
        assert_eq!(c.c_prototype(), "int32_t bfa_k_sum_squares(const int64_t* xs, size_t xs_len, int64_t* out)");
        assert!(c.header().contains("#define BFA_FALLBACK 1"));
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
}
