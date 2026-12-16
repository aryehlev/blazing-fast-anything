//! Portable BFA types and their mapping onto the native kernel ABI.
//!
//! Language adapters describe a function's parameters with these types. The
//! type says both what values the *reference* implementation accepts (for
//! input generation) and how the value crosses into native code (for the ABI).
//!
//! `bigint` is the interesting one: it models an arbitrary-precision integer
//! (Python `int`, JavaScript `BigInt`). It crosses the ABI as `int64_t`; any
//! value outside that range must be handled by the adapter's boundary glue
//! falling back to the reference implementation.

use serde::{Deserialize, Serialize};
use std::fmt;
use std::str::FromStr;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub enum Scalar {
    BigInt,
    I64,
    I32,
    U64,
    U32,
    U8,
    F64,
    F32,
    Bool,
}

impl Scalar {
    pub const ALL: [Scalar; 9] = [
        Scalar::BigInt,
        Scalar::I64,
        Scalar::I32,
        Scalar::U64,
        Scalar::U32,
        Scalar::U8,
        Scalar::F64,
        Scalar::F32,
        Scalar::Bool,
    ];

    pub fn name(self) -> &'static str {
        match self {
            Scalar::BigInt => "bigint",
            Scalar::I64 => "i64",
            Scalar::I32 => "i32",
            Scalar::U64 => "u64",
            Scalar::U32 => "u32",
            Scalar::U8 => "u8",
            Scalar::F64 => "f64",
            Scalar::F32 => "f32",
            Scalar::Bool => "bool",
        }
    }

    /// C type used at the kernel ABI.
    pub fn c_type(self) -> &'static str {
        match self {
            Scalar::BigInt | Scalar::I64 => "int64_t",
            Scalar::I32 => "int32_t",
            Scalar::U64 => "uint64_t",
            Scalar::U32 => "uint32_t",
            Scalar::U8 => "uint8_t",
            Scalar::F64 => "double",
            Scalar::F32 => "float",
            Scalar::Bool => "bool",
        }
    }

    /// Size in bytes of one element at the ABI.
    pub fn abi_size(self) -> usize {
        match self {
            Scalar::BigInt | Scalar::I64 | Scalar::U64 | Scalar::F64 => 8,
            Scalar::I32 | Scalar::U32 | Scalar::F32 => 4,
            Scalar::U8 | Scalar::Bool => 1,
        }
    }

    pub fn is_float(self) -> bool {
        matches!(self, Scalar::F64 | Scalar::F32)
    }

    pub fn is_int(self) -> bool {
        !self.is_float() && self != Scalar::Bool
    }

    /// Inclusive range of values representable at the ABI (integers only).
    pub fn abi_int_range(self) -> Option<(i128, i128)> {
        Some(match self {
            Scalar::BigInt | Scalar::I64 => (i64::MIN as i128, i64::MAX as i128),
            Scalar::I32 => (i32::MIN as i128, i32::MAX as i128),
            Scalar::U64 => (0, u64::MAX as i128),
            Scalar::U32 => (0, u32::MAX as i128),
            Scalar::U8 => (0, u8::MAX as i128),
            _ => return None,
        })
    }

    /// Inclusive range of values the *reference* accepts (None = unbounded).
    pub fn source_int_range(self) -> Option<(i128, i128)> {
        match self {
            Scalar::BigInt => None,
            other => other.abi_int_range(),
        }
    }
}

impl fmt::Display for Scalar {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.name())
    }
}

impl FromStr for Scalar {
    type Err = String;
    fn from_str(s: &str) -> Result<Self, Self::Err> {
        Scalar::ALL
            .iter()
            .copied()
            .find(|k| k.name() == s.trim())
            .ok_or_else(|| format!("unknown scalar type `{s}`"))
    }
}

/// A parameter type.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(try_from = "String", into = "String")]
pub enum Ty {
    Scalar(Scalar),
    /// Read-only sequence. ABI: `const T* p, size_t p_len`.
    Slice(Scalar),
    /// Sequence the function mutates in place. ABI: `T* p, size_t p_len`.
    MutSlice(Scalar),
}

impl Ty {
    pub fn elem(self) -> Scalar {
        match self {
            Ty::Scalar(s) | Ty::Slice(s) | Ty::MutSlice(s) => s,
        }
    }
    pub fn is_seq(self) -> bool {
        !matches!(self, Ty::Scalar(_))
    }
    pub fn is_mut(self) -> bool {
        matches!(self, Ty::MutSlice(_))
    }
}

impl fmt::Display for Ty {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Ty::Scalar(s) => write!(f, "{s}"),
            Ty::Slice(s) => write!(f, "slice<{s}>"),
            Ty::MutSlice(s) => write!(f, "mut_slice<{s}>"),
        }
    }
}

impl FromStr for Ty {
    type Err = String;
    fn from_str(s: &str) -> Result<Self, Self::Err> {
        let s = s.trim();
        let inner = |prefix: &str| -> Option<&str> {
            s.strip_prefix(prefix).and_then(|r| r.strip_suffix('>'))
        };
        if let Some(e) = inner("mut_slice<") {
            Ok(Ty::MutSlice(e.parse()?))
        } else if let Some(e) = inner("slice<") {
            Ok(Ty::Slice(e.parse()?))
        } else {
            Ok(Ty::Scalar(s.parse()?))
        }
    }
}

impl TryFrom<String> for Ty {
    type Error = String;
    fn try_from(s: String) -> Result<Self, Self::Error> {
        s.parse()
    }
}

impl From<Ty> for String {
    fn from(t: Ty) -> String {
        t.to_string()
    }
}

/// A return type.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(try_from = "String", into = "String")]
pub enum RetTy {
    Void,
    Scalar(Scalar),
}

impl fmt::Display for RetTy {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            RetTy::Void => f.write_str("void"),
            RetTy::Scalar(s) => write!(f, "{s}"),
        }
    }
}

impl FromStr for RetTy {
    type Err = String;
    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s.trim() {
            "void" | "none" | "" => Ok(RetTy::Void),
            other => Ok(RetTy::Scalar(other.parse()?)),
        }
    }
}

impl TryFrom<String> for RetTy {
    type Error = String;
    fn try_from(s: String) -> Result<Self, Self::Error> {
        s.parse()
    }
}

impl From<RetTy> for String {
    fn from(t: RetTy) -> String {
        t.to_string()
    }
}

const C_RESERVED: &[&str] = &[
    "auto", "break", "case", "char", "const", "continue", "default", "do", "double", "else",
    "enum", "extern", "float", "for", "goto", "if", "inline", "int", "long", "register",
    "restrict", "return", "short", "signed", "sizeof", "static", "struct", "switch", "typedef",
    "union", "unsigned", "void", "volatile", "while", "bool", "true", "false", "out", "main",
    "NULL", "asm", "typeof",
];

/// Map a source-level parameter name onto a safe C identifier.
pub fn c_ident(name: &str) -> String {
    let mut s: String = name
        .chars()
        .map(|c| if c.is_ascii_alphanumeric() || c == '_' { c } else { '_' })
        .collect();
    if s.is_empty() || s.as_bytes()[0].is_ascii_digit() {
        s.insert(0, '_');
    }
    if C_RESERVED.contains(&s.as_str()) || s.starts_with("bfa_") || s.starts_with("__") {
        s.push('_');
    }
    s
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ty_roundtrip() {
        for s in ["bigint", "f64", "slice<u8>", "mut_slice<f64>", "slice<bigint>"] {
            let t: Ty = s.parse().unwrap();
            assert_eq!(t.to_string(), s);
        }
        assert!("slice<nope>".parse::<Ty>().is_err());
        assert_eq!("void".parse::<RetTy>().unwrap(), RetTy::Void);
    }

    #[test]
    fn c_identifiers_are_safe() {
        assert_eq!(c_ident("xs"), "xs");
        assert_eq!(c_ident("int"), "int_");
        assert_eq!(c_ident("out"), "out_");
        assert_eq!(c_ident("bfa_x"), "bfa_x_");
    }
}
