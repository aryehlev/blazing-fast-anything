//! Assembly-level search: constrained mutations of a kernel's assembly.
//!
//! The lab compiles every candidate to assembly, and the assembly is what is
//! verified and shipped. This module derives new candidates from a parent's
//! assembly. Like every generator they are untrusted: the lab's gates
//! (differential, edge cases, fuzzing, guard pages, held-out cases) decide.
//! The mutations are chosen to be usually correct and sometimes faster:
//!
//! * **loop alignment**: align the head of every loop to 16, 32 or 64 bytes
//!   (any architecture);
//! * **scheduling**: swap adjacent instructions inside the innermost loop
//!   when a conservative def/use model (x86-64, AT&T syntax) finds them
//!   independent: no register, flags or memory dependence between them.
//!   Unknown instructions, control flow, implicit-operand instructions and
//!   AVX-512 masking are barriers that are never moved.

use bfa_core::rng::Rng;
use std::collections::{BTreeSet, HashMap};

#[derive(Clone, Debug, PartialEq)]
pub enum Line {
    Label(String),
    Directive(String),
    Insn { mnemonic: String, operands: Vec<String> },
    Other,
}

/// The code part of a line: `//` always starts a comment; `#` does at the
/// start of a line or before whitespace (x86 comments, `# xmm1 = ...`),
/// but not in an AArch64 immediate (`#1`, `#0x10`, `#:lo12:sym`).
fn code_part(line: &str) -> &str {
    let t = line.trim();
    let mut end = t.find("//").unwrap_or(t.len());
    if t.starts_with('#') {
        end = 0;
    }
    let b = t.as_bytes();
    for (i, &c) in b.iter().enumerate().take(end) {
        if c == b'#' && b.get(i + 1).is_none_or(|n| n.is_ascii_whitespace()) {
            end = i;
            break;
        }
    }
    t[..end].trim_end()
}

/// Classify one line.
pub fn classify(raw: &str) -> Line {
    let t = code_part(raw);
    if t.is_empty() {
        return Line::Other;
    }
    let (first, rest) = t.split_once(char::is_whitespace).unwrap_or((t, ""));
    if let Some(name) = first.strip_suffix(':') {
        if !name.is_empty() && !name.contains('"') {
            // `label: insn` is rare; it stays a label, so nothing moves across it.
            return Line::Label(name.to_string());
        }
    }
    if t.starts_with('.') {
        return Line::Directive(t.to_string());
    }
    Line::Insn { mnemonic: first.to_ascii_lowercase(), operands: split_operands(rest.trim()) }
}

/// Split operands at commas outside parentheses and braces.
fn split_operands(s: &str) -> Vec<String> {
    let mut out = vec![];
    let mut depth = 0i32;
    let mut cur = String::new();
    for ch in s.chars() {
        match ch {
            '(' | '{' | '[' => depth += 1,
            ')' | '}' | ']' => depth -= 1,
            ',' if depth == 0 => {
                out.push(cur.trim().to_string());
                cur.clear();
                continue;
            }
            _ => {}
        }
        cur.push(ch);
    }
    if !cur.trim().is_empty() {
        out.push(cur.trim().to_string());
    }
    out
}

/// Conditional and unconditional branches on x86-64 and AArch64.
fn is_branch(m: &str) -> bool {
    const A64: &[&str] =
        &["b", "cbz", "cbnz", "tbz", "tbnz", "beq", "bne", "bcs", "bhs", "bcc", "blo", "bmi", "bpl", "bvs", "bvc", "bhi", "bls", "bge", "blt", "bgt", "ble"];
    m.starts_with('j') || m.starts_with("loop") || m.starts_with("b.") || A64.contains(&m)
}

fn switches_section(l: &Line) -> bool {
    matches!(l, Line::Directive(d) if [".section", ".text", ".data", ".rodata", ".bss", ".previous", ".pushsection", ".popsection"]
        .iter()
        .any(|p| d.split_whitespace().next() == Some(*p)))
}

/// Loops: `(head_label_line, branch_line)` for every branch to a label
/// defined earlier in the same section.
pub fn loops(lines: &[Line]) -> Vec<(usize, usize)> {
    let labels: HashMap<&str, usize> = lines
        .iter()
        .enumerate()
        .filter_map(|(i, l)| match l {
            Line::Label(n) => Some((n.as_str(), i)),
            _ => None,
        })
        .collect();
    let mut out = vec![];
    for (i, l) in lines.iter().enumerate() {
        if let Line::Insn { mnemonic, operands } = l {
            if !is_branch(mnemonic) {
                continue;
            }
            if let Some(&h) = operands.last().and_then(|t| labels.get(t.as_str())) {
                if h < i && !lines[h..i].iter().any(switches_section) {
                    out.push((h, i));
                }
            }
        }
    }
    out.sort();
    out.dedup();
    out
}

/// Set the alignment of every loop head to `2^p2` bytes. `None` when the
/// code has no loops.
pub fn align_loops(text: &str, p2: u32) -> Option<String> {
    let raw: Vec<&str> = text.lines().collect();
    let lines: Vec<Line> = raw.iter().map(|l| classify(l)).collect();
    let heads: BTreeSet<usize> = loops(&lines).into_iter().map(|(h, _)| h).collect();
    if heads.is_empty() {
        return None;
    }
    let mut out: Vec<String> = vec![];
    for (i, l) in raw.iter().enumerate() {
        if heads.contains(&i) {
            // Drop an alignment directive the compiler put right before the label.
            while out.last().is_some_and(|p| {
                let t = p.trim();
                t.starts_with(".p2align") || t.starts_with(".balign") || t.starts_with(".align")
            }) {
                out.pop();
            }
            out.push(format!("\t.p2align\t{p2}"));
        }
        out.push(l.to_string());
    }
    let mut s = out.join("\n");
    if text.ends_with('\n') {
        s.push('\n');
    }
    (s != text).then_some(s)
}

// --------------------------------------------------------------- x86 model
/// What an instruction reads and writes. `flags` and `mem` are pseudo
/// registers; a `None` effect is a barrier.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct Effect {
    pub uses: BTreeSet<String>,
    pub defs: BTreeSet<String>,
}

const FLAGS: &str = "flags";
const MEM: &str = "mem";
const MEM_W: &str = "mem!";

fn reg_family(r: &str) -> Option<String> {
    let r = r.trim_start_matches('%').to_ascii_lowercase();
    let gpr = |base: &str| Some(format!("r{base}"));
    match r.as_str() {
        "rax" | "eax" | "ax" | "al" | "ah" => gpr("ax"),
        "rbx" | "ebx" | "bx" | "bl" | "bh" => gpr("bx"),
        "rcx" | "ecx" | "cx" | "cl" | "ch" => gpr("cx"),
        "rdx" | "edx" | "dx" | "dl" | "dh" => gpr("dx"),
        "rsi" | "esi" | "si" | "sil" => gpr("si"),
        "rdi" | "edi" | "di" | "dil" => gpr("di"),
        "rbp" | "ebp" | "bp" | "bpl" => gpr("bp"),
        "rsp" | "esp" | "sp" | "spl" => gpr("sp"),
        "rip" => Some("rip".into()),
        _ => {
            if let Some(n) = r.strip_prefix('r') {
                let digits: String = n.chars().take_while(char::is_ascii_digit).collect();
                let rest = &n[digits.len()..];
                if !digits.is_empty() && matches!(rest, "" | "d" | "w" | "b") {
                    return Some(format!("r{digits}"));
                }
            }
            for p in ["xmm", "ymm", "zmm"] {
                if let Some(n) = r.strip_prefix(p) {
                    if n.chars().all(|c| c.is_ascii_digit()) && !n.is_empty() {
                        return Some(format!("v{n}"));
                    }
                }
            }
            None
        }
    }
}

/// A partial (8/16-bit) GPR write merges into the old value.
fn partial_gpr(r: &str) -> bool {
    let r = r.trim_start_matches('%');
    matches!(r, "ax" | "bx" | "cx" | "dx" | "si" | "di" | "bp" | "sp" | "al" | "bl" | "cl" | "dl" | "ah" | "bh" | "ch" | "dh" | "sil" | "dil" | "bpl" | "spl")
        || (r.starts_with('r') && (r.ends_with('w') || r.ends_with('b')) && r[1..r.len() - 1].chars().all(|c| c.is_ascii_digit()))
}

/// Registers named in an operand (`%reg`, or base/index of a memory operand).
fn regs_in(op: &str) -> Option<Vec<String>> {
    let mut out = vec![];
    for part in op.split('%').skip(1) {
        let name: String = part.chars().take_while(|c| c.is_ascii_alphanumeric()).collect();
        out.push(reg_family(&name)?);
    }
    Some(out)
}

fn is_mem(op: &str) -> bool {
    !op.starts_with('%') && !op.starts_with('$')
}

#[derive(Clone, Copy, PartialEq)]
enum Kind {
    /// dest written only (mov, lea, cvt, 3-operand AVX, ...)
    Write,
    /// dest read and written (2-operand ALU and legacy SSE)
    ReadWrite,
    /// no destination: every operand is read (cmp, test, ucomisd, ...)
    Compare,
}

/// `(kind, writes flags, reads flags)`, or `None` for a barrier.
fn semantics(m: &str, n_ops: usize) -> Option<(Kind, bool, bool)> {
    use Kind::*;
    const BARRIER: &[&str] = &[
        "call",
        "ret",
        "push",
        "pop",
        "leave",
        "enter",
        "syscall",
        "int",
        "ud2",
        "hlt",
        "cpuid",
        "rdtsc",
        "rdtscp",
        "xchg",
        "cmpxchg",
        "xadd",
        "lock",
        "rep",
        "repe",
        "repne",
        "cqo",
        "cqto",
        "cdq",
        "cltd",
        "cdqe",
        "cltq",
        "cwtl",
        "cbw",
        "cwd",
        "div",
        "idiv",
        "mul",
        "mfence",
        "lfence",
        "sfence",
        "vzeroupper",
        "vzeroall",
        "nop",
        "pause",
        "endbr64",
    ];
    let base = |s: &str| -> String {
        // AT&T size suffixes on GPR instructions.
        for root in [
            "add", "sub", "and", "or", "xor", "adc", "sbb", "cmp", "test", "mov", "lea", "imul", "inc", "dec", "neg", "not", "shl", "shr", "sar", "sal", "rol",
            "ror", "bt", "popcnt", "lzcnt", "tzcnt", "bsf", "bsr", "andn", "movabs", "push", "pop", "div", "idiv", "mul", "xchg",
        ] {
            if s.len() == root.len() + 1 && s.starts_with(root) && matches!(s.as_bytes()[root.len()], b'b' | b'w' | b'l' | b'q') {
                return root.to_string();
            }
        }
        s.to_string()
    };
    let m = base(m);
    if m.starts_with('j') || m.starts_with("loop") || BARRIER.contains(&m.as_str()) {
        return None;
    }
    if m.starts_with("set") {
        return Some((ReadWrite, false, true)); // 8-bit partial write
    }
    if m.starts_with("cmov") {
        return Some((ReadWrite, false, true));
    }
    Some(match m.as_str() {
        "mov" | "movabs" | "lea" => (Write, false, false),
        s if s.starts_with("movz") || (s.starts_with("movs") && s.len() == 6 && !s.ends_with("sd") && !s.ends_with("ss")) => (Write, false, false),
        "add" | "sub" | "and" | "or" | "xor" => (ReadWrite, true, false),
        "adc" | "sbb" => (ReadWrite, true, true),
        // inc/dec keep CF; shifts and rotates keep flags for a zero count, and
        // rotates only write CF/OF: all of these merge into the old flags.
        "inc" | "dec" => (ReadWrite, true, true),
        "neg" => (ReadWrite, true, false),
        "not" => (ReadWrite, false, false),
        "shl" | "shr" | "sar" | "sal" | "rol" | "ror" => (ReadWrite, true, true),
        "imul" if n_ops == 3 => (Write, true, false),
        "imul" if n_ops == 2 => (ReadWrite, true, false),
        "popcnt" | "lzcnt" | "tzcnt" | "bsf" | "bsr" | "andn" => (Write, true, false),
        "cmp" | "test" => (Compare, true, false),
        "bt" => (Compare, true, true),
        "ucomisd" | "comisd" | "ucomiss" | "comiss" | "ptest" => (Compare, true, false),
        s if s.starts_with('v') && ["pcmpestr", "pcmpistr", "gather", "scatter", "mxcsr", "zero"].iter().any(|k| s.contains(k)) => return None,
        s if s.starts_with('v') && (s.contains("comi") || s.starts_with("vtest") || s.starts_with("vptest")) => (Compare, true, false),
        "movsd" | "movss" | "movapd" | "movaps" | "movupd" | "movups" | "movdqa" | "movdqu" | "movd" | "movq" | "movhpd" | "movlpd" => {
            // Legacy SSE moves into a register keep the upper lanes: merge.
            (ReadWrite, false, false)
        }
        s if s.starts_with("cvt") => (ReadWrite, false, false),
        s if s.starts_with("vfmadd") || s.starts_with("vfmsub") || s.starts_with("vfnmadd") || s.starts_with("vfnmsub") => (ReadWrite, false, false),
        s if s.starts_with("vpermi2") || s.starts_with("vpermt2") => (ReadWrite, false, false),
        s if s.starts_with('v') && n_ops >= 2 => (Write, false, false),
        s if [
            "addsd",
            "subsd",
            "mulsd",
            "divsd",
            "addss",
            "subss",
            "mulss",
            "divss",
            "addpd",
            "subpd",
            "mulpd",
            "divpd",
            "addps",
            "subps",
            "mulps",
            "divps",
            "minsd",
            "maxsd",
            "minpd",
            "maxpd",
            "sqrtsd",
            "sqrtpd",
            "andpd",
            "andnpd",
            "orpd",
            "xorpd",
            "andps",
            "andnps",
            "orps",
            "xorps",
            "unpcklpd",
            "unpckhpd",
            "shufpd",
            "shufps",
            "pxor",
            "por",
            "pand",
            "pandn",
            "paddq",
            "paddd",
            "psubq",
            "psubd",
            "pmuludq",
            "pmulld",
            "pcmpeqd",
            "pcmpeqq",
            "pcmpgtd",
            "pcmpgtq",
            "psllq",
            "psrlq",
            "pslld",
            "psrld",
            "psrad",
            "punpcklqdq",
            "punpckhqdq",
            "pshufd",
            "cmpsd",
            "cmppd",
            "roundsd",
        ]
        .contains(&s) =>
        {
            (ReadWrite, false, false)
        }
        _ => return None,
    })
}

/// The effect of an x86-64 AT&T instruction, or `None` for a barrier.
pub fn effect(mnemonic: &str, operands: &[String]) -> Option<Effect> {
    if operands.is_empty() {
        return None; // prefixes, string instructions, implicit-operand forms
    }
    if operands.iter().any(|o| o.contains('{') || o.contains(':') && !o.starts_with('%')) {
        return None; // AVX-512 masking/broadcast, segment overrides
    }
    let (kind, wflags, rflags) = semantics(mnemonic, operands.len())?;
    let mut e = Effect::default();
    let n = operands.len();
    let lea = mnemonic.starts_with("lea");
    for (i, op) in operands.iter().enumerate() {
        let regs = regs_in(op)?;
        let is_dest = kind != Kind::Compare && i + 1 == n && n > 0;
        if is_mem(op) {
            // Address registers are always read.
            e.uses.extend(regs.into_iter().filter(|r| r != "rip"));
            if !lea {
                if is_dest {
                    e.defs.insert(MEM_W.into());
                    if kind == Kind::ReadWrite {
                        e.uses.insert(MEM.into());
                    }
                } else {
                    e.uses.insert(MEM.into());
                }
            }
        } else if op.starts_with('%') {
            if is_dest {
                e.defs.extend(regs.iter().cloned());
                if kind == Kind::ReadWrite || partial_gpr(op) {
                    e.uses.extend(regs);
                }
            } else {
                e.uses.extend(regs);
            }
        }
    }
    if wflags {
        e.defs.insert(FLAGS.into());
    }
    if rflags {
        e.uses.insert(FLAGS.into());
    }
    Some(e)
}

/// Must `a; b` keep its order? `flags_dead`: the flags are overwritten
/// after `b` before anything reads them, so two flag writers may swap.
fn conflicts(a: &Effect, b: &Effect, flags_dead: bool) -> bool {
    let hit = |x: &BTreeSet<String>, y: &BTreeSet<String>| x.iter().any(|r| y.contains(r));
    if hit(&a.defs, &b.uses) || hit(&a.uses, &b.defs) {
        return true;
    }
    if a.defs.iter().any(|r| b.defs.contains(r) && !(flags_dead && r == FLAGS)) {
        return true;
    }
    // Memory: two reads commute; a write conflicts with any access.
    let touches = |e: &Effect| e.uses.contains(MEM) || e.defs.contains(MEM_W);
    (a.defs.contains(MEM_W) && touches(b)) || (b.defs.contains(MEM_W) && touches(a))
}

/// Swappable adjacent instruction pairs `(i, j)` (line indices, `j` the next
/// instruction after `i` with nothing but blanks and comments between)
/// inside `[lo, hi]`.
fn swappable(lines: &[Line], lo: usize, hi: usize) -> Vec<(usize, usize)> {
    let insn = |i: usize| match &lines[i] {
        Line::Insn { mnemonic, operands } => Some((mnemonic.as_str(), operands.as_slice())),
        _ => None,
    };
    // Are the flags dead after line k (overwritten before being read, in this block)?
    let flags_dead_after = |k: usize| {
        for l in lines.iter().take(hi + 1).skip(k + 1) {
            match l {
                Line::Insn { mnemonic, operands } => match effect(mnemonic, operands) {
                    Some(e) if e.uses.contains(FLAGS) => return false,
                    Some(e) if e.defs.contains(FLAGS) => return true,
                    Some(_) => {}
                    None => return false,
                },
                Line::Label(_) | Line::Directive(_) => return false,
                Line::Other => {}
            }
        }
        false
    };
    let mut out = vec![];
    let mut i = lo;
    while i < hi {
        let Some((ma, oa)) = insn(i) else {
            i += 1;
            continue;
        };
        // An instruction after a prefix-only line (`lock`, `rep`, ...) is bound to it.
        let prefixed = lines[..i].iter().rev().find(|l| **l != Line::Other).is_some_and(|l| matches!(l, Line::Insn { operands, .. } if operands.is_empty()));
        if prefixed {
            i += 1;
            continue;
        }
        let mut j = i + 1;
        while j <= hi && lines[j] == Line::Other {
            j += 1;
        }
        if j > hi {
            break;
        }
        if let Some((mb, ob)) = insn(j) {
            if let (Some(a), Some(b)) = (effect(ma, oa), effect(mb, ob)) {
                if !conflicts(&a, &b, flags_dead_after(j)) {
                    out.push((i, j));
                }
            }
        }
        i = j;
    }
    out
}

/// Swap up to `count` independent adjacent pairs in the innermost loop
/// (x86-64 AT&T only). `None` when nothing can be swapped.
pub fn reschedule(text: &str, count: usize, rng: &mut Rng) -> Option<(String, usize)> {
    if text.contains(".intel_syntax") {
        return None;
    }
    let mut raw: Vec<String> = text.lines().map(str::to_string).collect();
    let lines: Vec<Line> = raw.iter().map(|l| classify(l)).collect();
    let ls = loops(&lines);
    let (lo, hi) = ls.iter().min_by_key(|(h, b)| b - h).copied()?;
    let mut pairs = swappable(&lines, lo, hi);
    if pairs.is_empty() {
        return None;
    }
    rng.shuffle(&mut pairs);
    let mut used: BTreeSet<usize> = BTreeSet::new();
    let mut done = 0;
    for (i, j) in pairs {
        if done == count || used.contains(&i) || used.contains(&j) {
            continue;
        }
        raw.swap(i, j);
        used.insert(i);
        used.insert(j);
        done += 1;
    }
    let mut s = raw.join("\n");
    if text.ends_with('\n') {
        s.push('\n');
    }
    Some((s, done))
}

/// The line-comment marker of the target's assembler.
pub fn comment(arch: &str) -> &'static str {
    if arch == "x86_64" {
        "#"
    } else {
        "//"
    }
}

/// `text` without its leading comment lines (the header a port adds).
pub fn strip_comment_header(text: &str) -> &str {
    let mut rest = text;
    while let Some(line) = rest.lines().next() {
        let t = line.trim_start();
        if !(t.starts_with('#') || t.starts_with("//")) {
            break;
        }
        rest = rest.get(line.len() + 1..).unwrap_or("");
    }
    rest
}

/// Do two assembly files contain the same instructions (as a multiset,
/// ignoring order, alignment directives and comments)? Then neither needs
/// an instruction-set extension the other does not.
pub fn same_instructions(a: &str, b: &str) -> bool {
    let bag = |t: &str| {
        let mut v: Vec<String> = t
            .lines()
            .filter_map(|l| match classify(l) {
                Line::Insn { mnemonic, operands } => Some(format!("{mnemonic} {}", operands.join(","))),
                _ => None,
            })
            .collect();
        v.sort();
        v
    };
    bag(a) == bag(b)
}

/// Up to `n` mutations of `text` for `arch`: `(label, assembly)`.
pub fn mutations(text: &str, arch: &str, n: usize, rng: &mut Rng) -> Vec<(String, String)> {
    let mut out: Vec<(String, String)> = vec![];
    let push = |out: &mut Vec<(String, String)>, label: String, s: String| {
        if s != text && !out.iter().any(|(_, t)| *t == s) {
            out.push((label, s));
        }
    };
    let mut aligns = vec![];
    for p2 in [5u32, 6, 4] {
        if let Some(s) = align_loops(text, p2) {
            aligns.push((format!("align{}", 1u32 << p2), s));
        }
    }
    let mut scheds = vec![];
    if arch == "x86_64" {
        for k in 0..n.max(1) {
            if let Some((s, swaps)) = reschedule(text, 1 + k % 3, rng) {
                scheds.push((format!("sched{swaps}"), s));
            }
        }
    }
    // Interleave the two kinds so a small budget tries both.
    let (mut a, mut b) = (aligns.into_iter(), scheds.into_iter());
    while out.len() < n {
        let before = out.len();
        if let Some((l, s)) = a.next() {
            push(&mut out, l, s);
        }
        if out.len() < n {
            if let Some((l, s)) = b.next() {
                push(&mut out, l, s);
            }
        }
        if out.len() == before && a.len() == 0 && b.len() == 0 {
            break;
        }
    }
    out.truncate(n);
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    const LOOP: &str = "\t.text
\t.globl\tk
k:
\txorl\t%eax, %eax
\t.p2align\t4, 0x90
.LBB0_2:
\tmovsd\t(%rdi,%rax,8), %xmm1
\taddq\t$1, %rax
\tvaddsd\t%xmm1, %xmm0, %xmm0
\tcmpq\t%rsi, %rax
\tjne\t.LBB0_2
\tretq
";

    fn e(s: &str) -> Option<Effect> {
        match classify(s) {
            Line::Insn { mnemonic, operands } => effect(&mnemonic, &operands),
            _ => panic!("not an instruction: {s}"),
        }
    }

    #[test]
    fn classifies_lines() {
        assert_eq!(classify(".LBB0_2:"), Line::Label(".LBB0_2".into()));
        assert_eq!(classify("\t.p2align 4, 0x90"), Line::Directive(".p2align 4, 0x90".into()));
        assert_eq!(
            classify("\tmovsd (%rdi,%rax,8), %xmm1 # load"),
            Line::Insn { mnemonic: "movsd".into(), operands: vec!["(%rdi,%rax,8)".into(), "%xmm1".into()] }
        );
        // Compiler labels carry comments; AArch64 immediates are not comments.
        assert_eq!(classify(".LBB0_2:                                #   in Loop: Header=BB0_3 Depth=1"), Line::Label(".LBB0_2".into()));
        assert_eq!(
            classify("\ttbz\tw0, #3, .LBB0_2 // test"),
            Line::Insn { mnemonic: "tbz".into(), operands: vec!["w0".into(), "#3".into(), ".LBB0_2".into()] }
        );
        assert_eq!(classify("# %bb.1:"), Line::Other);
        assert_eq!(classify("#APP"), Line::Other);
        let ls: Vec<Line> = LOOP.lines().map(classify).collect();
        assert_eq!(loops(&ls).len(), 1);
    }

    #[test]
    fn effects_are_conservative() {
        let add = e("addq $1, %rax").unwrap();
        assert!(add.defs.contains("rax") && add.uses.contains("rax") && add.defs.contains(FLAGS));
        let load = e("movsd (%rdi,%rax,8), %xmm1").unwrap();
        assert!(load.uses.contains("rdi") && load.uses.contains("rax") && load.uses.contains(MEM) && load.defs.contains("v1"));
        let store = e("movq %rcx, 8(%rdx)").unwrap();
        assert!(store.defs.contains(MEM_W) && store.uses.contains("rdx"));
        assert!(e("lea 8(%rdi), %rax").unwrap().uses.iter().all(|r| r != MEM));
        assert!(e("jne .L1").is_none() && e("callq f").is_none() && e("cqto").is_none() && e("frobnicate %rax").is_none());
        assert!(e("vaddpd %zmm1, %zmm2, %zmm3 {%k1}").is_none());
        assert!(e("setne %al").unwrap().uses.contains(FLAGS));
        assert!(e("movl %eax, %ecx").unwrap().defs.contains("rcx"));
    }

    #[test]
    fn swaps_only_independent_pairs() {
        let ls: Vec<Line> = LOOP.lines().map(classify).collect();
        let (h, b) = loops(&ls)[0];
        let pairs = swappable(&ls, h, b);
        // movsd uses rax, addq defines rax: dependent. addq/vaddsd: independent.
        // vaddsd/cmpq: independent. cmpq/jne: jne is a barrier.
        let idx = |needle: &str| LOOP.lines().position(|l| l.contains(needle)).unwrap();
        assert!(!pairs.contains(&(idx("movsd"), idx("addq"))));
        assert!(pairs.contains(&(idx("addq"), idx("vaddsd"))));
        assert!(pairs.contains(&(idx("vaddsd"), idx("cmpq"))));
        assert!(!pairs.iter().any(|&(_, j)| j == idx("jne")));
        // Two flag writers commute only when the flags are dead afterwards.
        let two = "L:\n\taddq $1, %rax\n\tsubq $1, %rcx\n\tcmpq %rsi, %rax\n\tjne L\n";
        let ls2: Vec<Line> = two.lines().map(classify).collect();
        assert_eq!(swappable(&ls2, 0, 4), vec![(1, 2)]);
        let live = "L:\n\taddq $1, %rax\n\tsubq $1, %rcx\n\tjne L\n";
        let ls3: Vec<Line> = live.lines().map(classify).collect();
        assert!(swappable(&ls3, 0, 3).is_empty());
        // A store and a load never swap; two loads do.
        let mem = "L:\n\tmovq %rax, (%rdi)\n\tmovq (%rsi), %rcx\n\tmovq (%rdx), %r8\n\tjmp L\n";
        let ls4: Vec<Line> = mem.lines().map(classify).collect();
        assert_eq!(swappable(&ls4, 0, 4), vec![(2, 3)]);
    }

    #[test]
    fn unsound_swaps_are_refused() {
        let pairs = |src: &str| {
            let ls: Vec<Line> = src.lines().map(classify).collect();
            swappable(&ls, 0, ls.len() - 1)
        };
        // A flag reader never moves across the writer it reads, dead flags or not.
        assert!(pairs("L:\n\taddq $1, %rax\n\tsetb %cl\n\tcmpq %rsi, %rax\n\tjne L\n").is_empty());
        // inc keeps CF, so it does not end the life of the flags before `jb`.
        assert!(pairs("L:\n\taddq $1, %rax\n\tsubq $1, %rcx\n\tincq %rdx\n\tjb L\n").iter().all(|&(i, _)| i != 1));
        // `vtestpd` writes the flags; a following flag writer stays put.
        assert!(pairs("L:\n\tvtestpd %ymm1, %ymm0\n\tsubq $1, %rcx\n\tjne L\n").is_empty());
        // The instruction after a `lock` prefix line is bound to it.
        assert!(pairs("L:\n\tlock\n\taddq $1, (%rdi)\n\tmovq %rax, %rcx\n\tjmp L\n").is_empty());
        // Gathers write their mask register; MXCSR changes rounding.
        assert!(e("vgatherdpd %ymm2, (%rax,%xmm1,8), %ymm0").is_none() && e("vldmxcsr (%rsp)").is_none());
        // A reference to an earlier label that is not a branch is not a loop.
        let a64 = ".LCPI0_0:\n\t.xword 1\n\t.text\nk:\n\tadrp x8, .LCPI0_0\n\tret\n";
        assert!(loops(&a64.lines().map(classify).collect::<Vec<_>>()).is_empty());
        let a64_loop = "k:\n.LBB0_1:\n\tadd x0, x0, #1\n\tsubs x1, x1, #1\n\tb.ne .LBB0_1\n\tret\n";
        assert_eq!(loops(&a64_loop.lines().map(classify).collect::<Vec<_>>()), vec![(1, 4)]);
    }

    #[test]
    fn mutations_keep_the_program_shape() {
        let a = align_loops(LOOP, 5).unwrap();
        assert!(a.contains(".p2align\t5\n.LBB0_2:") && !a.contains(".p2align\t4, 0x90"));
        assert_eq!(align_loops(&a, 5), None, "idempotent");
        let mut rng = Rng::new(7);
        let ms = mutations(LOOP, "x86_64", 4, &mut rng);
        assert!(ms.iter().any(|(l, _)| l.starts_with("align")) && ms.iter().any(|(l, _)| l.starts_with("sched")), "{ms:?}");
        for (_, m) in &ms {
            let mut x: Vec<&str> = m.lines().filter(|l| !l.contains("p2align")).collect();
            let mut y: Vec<&str> = LOOP.lines().filter(|l| !l.contains("p2align")).collect();
            x.sort();
            y.sort();
            assert_eq!(x, y, "a mutation only reorders instructions and changes alignment");
        }
        assert!(mutations(LOOP, "aarch64", 4, &mut rng).iter().all(|(l, _)| l.starts_with("align")));
        assert!(ms.iter().all(|(_, m)| same_instructions(m, LOOP)));
        assert!(!same_instructions(LOOP, &LOOP.replace("vaddsd", "vmulsd")));
        let with_header = format!("# one\n# two\n{LOOP}");
        assert_eq!(strip_comment_header(&with_header), LOOP);
        assert!(mutations("f:\n\tret\n", "x86_64", 4, &mut rng).is_empty());
    }
}
