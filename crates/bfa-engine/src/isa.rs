//! What a kernel's assembly needs from the CPU, read from its instructions.
//!
//! A port ships assembly only, so the instruction-set extensions it may use
//! are read from that assembly: every instruction is matched against the
//! baseline of its architecture and against tables of extensions (named as
//! Linux names them in `/proc/cpuinfo`). The scan is conservative:
//!
//! * AVX-512 (any `zmm`, mask or high `xmm`/`ymm` register, masking,
//!   broadcast or rounding braces) and SVE (any `z`/`p` register) count as
//!   needing every AVX-512 / SVE extension of the CPU that verified the kernel;
//! * an instruction the tables do not know makes the kernel need every
//!   extension of that CPU, and is reported.

use crate::asm::{classify, Line};
use std::collections::BTreeSet;

#[derive(Clone, Debug, Default, PartialEq)]
pub struct IsaUse {
    /// Extensions the instructions need (cpuinfo names).
    pub features: BTreeSet<String>,
    /// Families whose members are not told apart (`avx512`, `sve`).
    pub families: BTreeSet<&'static str>,
    /// Instructions the tables do not know.
    pub unknown: BTreeSet<String>,
}

impl IsaUse {
    fn need(&mut self, f: &str) {
        self.features.insert(f.to_string());
    }

    /// The extensions to require, given those of the CPU that verified the
    /// kernel: families expand to every member that CPU has, and an unknown
    /// instruction requires all of them.
    pub fn resolve(&self, cpu: &[String]) -> Vec<String> {
        let mut out: BTreeSet<String> = self.features.clone();
        if !self.unknown.is_empty() {
            out.extend(cpu.iter().cloned());
        }
        for fam in &self.families {
            let members: Vec<&String> = cpu.iter().filter(|f| f.starts_with(fam)).collect();
            if members.is_empty() {
                out.insert(if *fam == "avx512" { "avx512f".into() } else { fam.to_string() });
            }
            out.extend(members.into_iter().cloned());
        }
        out.into_iter().collect()
    }

    /// One line for reports.
    pub fn describe(&self, resolved: &[String]) -> String {
        let mut s = if resolved.is_empty() { "the baseline instruction set".to_string() } else { resolved.join(" ") };
        if !self.families.is_empty() {
            s.push_str(&format!(
                " (uses {}: every such extension of the verifying CPU is required)",
                self.families.iter().copied().collect::<Vec<_>>().join(", ")
            ));
        }
        if !self.unknown.is_empty() {
            let u: Vec<&str> = self.unknown.iter().take(6).map(String::as_str).collect();
            s.push_str(&format!(" (unrecognised instructions {u:?}: every extension of the verifying CPU is required)"));
        }
        s
    }
}

/// Scan `text` (GNU assembler syntax; AT&T on x86-64) for `arch`.
pub fn scan(text: &str, arch: &str) -> IsaUse {
    let mut u = IsaUse::default();
    let mut intel = false;
    let (mut code, mut previous, mut stack) = (true, true, vec![]);
    for raw in text.lines() {
        let line = classify(raw);
        if let Line::Directive(d) = &line {
            let mut words = d.split_whitespace();
            let name = words.next().unwrap_or("");
            let rest = d[name.len()..].trim();
            intel |= name == ".intel_syntax";
            intel &= name != ".att_syntax";
            let now = match name {
                ".text" => Some(true),
                ".data" | ".bss" | ".rodata" => Some(false),
                ".section" | ".pushsection" => Some(executable_section(rest)),
                ".previous" => Some(previous),
                ".popsection" => Some(stack.pop().unwrap_or(true)),
                _ => None,
            };
            if let Some(now) = now {
                if name == ".pushsection" {
                    stack.push(code);
                }
                previous = std::mem::replace(&mut code, now);
            } else if code && DATA_DIRECTIVES.contains(&name) {
                // Bytes in code can encode any instruction.
                u.unknown.insert(format!("{name} in an executable section"));
            } else if [".include", ".incbin"].contains(&name) {
                u.unknown.insert(format!("{name} {rest}"));
            }
            continue;
        }
        let Line::Insn { mnemonic, operands } = line else { continue };
        let mnemonic = mnemonic.to_ascii_lowercase();
        match arch {
            "x86_64" if intel => {
                u.unknown.insert(format!(".intel_syntax {mnemonic}"));
            }
            "x86_64" => x86(&mut u, &mnemonic, &operands),
            "aarch64" => arm(&mut u, &mnemonic, &operands),
            _ => {
                u.unknown.insert(mnemonic);
            }
        }
    }
    u
}

/// Directives that put bytes where they are (instructions can hide in them).
const DATA_DIRECTIVES: &[&str] = &[
    ".byte", ".short", ".hword", ".word", ".long", ".int", ".quad", ".octa", ".2byte", ".4byte", ".8byte", ".inst", ".value", ".ascii", ".asciz", ".string",
    ".float", ".single", ".double", ".fill", ".space", ".skip", ".dc", ".dc.b", ".dc.w", ".dc.l", ".dc.a",
];

/// ELF: `.text*` or flags with `x`; Mach-O: `__TEXT,__text` or pure instructions.
fn executable_section(spec: &str) -> bool {
    let parts: Vec<&str> = spec.split(',').map(|p| p.trim().trim_matches('"')).collect();
    let name = parts.first().copied().unwrap_or("");
    if name == "__TEXT" {
        return parts.get(1).is_some_and(|s| *s == "__text") || spec.contains("pure_instructions") || spec.contains("some_instructions");
    }
    if name.starts_with("__") {
        return spec.contains("instructions");
    }
    name.starts_with(".text") || name.starts_with(".init") || name.starts_with(".fini") || parts.get(1).is_some_and(|f| f.contains('x'))
}

// =================================================================== x86-64

const CONDS: &[&str] = &[
    "o", "no", "b", "c", "nae", "ae", "nb", "nc", "e", "z", "ne", "nz", "be", "na", "a", "nbe", "s", "ns", "p", "pe", "np", "po", "l", "nge", "ge", "nl", "le",
    "ng", "g", "nle",
];

/// Integer instructions that take an AT&T size suffix (b/w/l/q).
const X86_GPR: &[&str] = &[
    "mov", "movabs", "add", "sub", "adc", "sbb", "and", "or", "xor", "not", "neg", "inc", "dec", "imul", "mul", "div", "idiv", "cmp", "test", "lea", "push",
    "pop", "xchg", "cmpxchg", "xadd", "shl", "shr", "sar", "sal", "rol", "ror", "rcl", "rcr", "shld", "shrd", "bt", "bts", "btr", "btc", "bsf", "bsr", "bswap",
    "nop", "stos", "lods", "scas", "cmps", "movs", "movnti", "ret", "call", "jmp", "leave",
];

const X86_BASE: &[&str] = &[
    "enter",
    "cbtw",
    "cwtl",
    "cltq",
    "cwtd",
    "cltd",
    "cqto",
    "cbw",
    "cwde",
    "cdqe",
    "cwd",
    "cdq",
    "cqo",
    "ud2",
    "int3",
    "hlt",
    "pause",
    "lfence",
    "mfence",
    "sfence",
    "clflush",
    "prefetcht0",
    "prefetcht1",
    "prefetcht2",
    "prefetchnta",
    "endbr64",
    "endbr32",
    "cmc",
    "clc",
    "stc",
    "cld",
    "std",
    "cpuid",
    "rdtsc",
    "emms",
    "cmpxchg8b",
    "xlat",
    "xlatb",
    "fxsave",
    "fxrstor",
    "fxsave64",
    "fxrstor64",
    "jrcxz",
    "jecxz",
    "loop",
    "loope",
    "loopne",
    "ldmxcsr",
    "stmxcsr",
    "jmpq",
    "callq",
    "retq",
    "leaveq",
];

/// SSE and SSE2 (both part of x86-64) and MMX.
const X86_SSE2: &[&str] = &[
    "addps",
    "addss",
    "andnps",
    "andps",
    "cmpps",
    "cmpss",
    "comiss",
    "cvtpi2ps",
    "cvtps2pi",
    "cvtsi2ss",
    "cvtss2si",
    "cvttps2pi",
    "cvttss2si",
    "divps",
    "divss",
    "maxps",
    "maxss",
    "minps",
    "minss",
    "movaps",
    "movhlps",
    "movhps",
    "movlhps",
    "movlps",
    "movmskps",
    "movntps",
    "movss",
    "movups",
    "mulps",
    "mulss",
    "orps",
    "rcpps",
    "rcpss",
    "rsqrtps",
    "rsqrtss",
    "shufps",
    "sqrtps",
    "sqrtss",
    "subps",
    "subss",
    "ucomiss",
    "unpckhps",
    "unpcklps",
    "xorps",
    "pavgb",
    "pavgw",
    "pextrw",
    "pinsrw",
    "pmaxsw",
    "pmaxub",
    "pminsw",
    "pminub",
    "pmovmskb",
    "pmulhuw",
    "psadbw",
    "pshufw",
    "maskmovq",
    "movntq",
    "addpd",
    "addsd",
    "andnpd",
    "andpd",
    "cmppd",
    "cmpsd",
    "comisd",
    "cvtdq2pd",
    "cvtdq2ps",
    "cvtpd2dq",
    "cvtpd2pi",
    "cvtpd2ps",
    "cvtpi2pd",
    "cvtps2dq",
    "cvtps2pd",
    "cvtsd2si",
    "cvtsd2ss",
    "cvtsi2sd",
    "cvtss2sd",
    "cvttpd2dq",
    "cvttpd2pi",
    "cvttps2dq",
    "cvttsd2si",
    "divpd",
    "divsd",
    "maskmovdqu",
    "maxpd",
    "maxsd",
    "minpd",
    "minsd",
    "movapd",
    "movd",
    "movq",
    "movdq2q",
    "movdqa",
    "movdqu",
    "movhpd",
    "movlpd",
    "movmskpd",
    "movntdq",
    "movntpd",
    "movq2dq",
    "movsd",
    "movupd",
    "mulpd",
    "mulsd",
    "orpd",
    "packssdw",
    "packsswb",
    "packuswb",
    "paddb",
    "paddd",
    "paddq",
    "paddsb",
    "paddsw",
    "paddusb",
    "paddusw",
    "paddw",
    "pand",
    "pandn",
    "pcmpeqb",
    "pcmpeqd",
    "pcmpeqw",
    "pcmpgtb",
    "pcmpgtd",
    "pcmpgtw",
    "pmaddwd",
    "pmulhw",
    "pmullw",
    "pmuludq",
    "por",
    "pshufd",
    "pshufhw",
    "pshuflw",
    "pslld",
    "pslldq",
    "psllq",
    "psllw",
    "psrad",
    "psraw",
    "psrld",
    "psrldq",
    "psrlq",
    "psrlw",
    "psubb",
    "psubd",
    "psubq",
    "psubsb",
    "psubsw",
    "psubusb",
    "psubusw",
    "psubw",
    "punpckhbw",
    "punpckhdq",
    "punpckhqdq",
    "punpckhwd",
    "punpcklbw",
    "punpckldq",
    "punpcklqdq",
    "punpcklwd",
    "pxor",
    "shufpd",
    "sqrtpd",
    "sqrtsd",
    "subpd",
    "subsd",
    "ucomisd",
    "unpckhpd",
    "unpcklpd",
    "xorpd",
];

/// SSE3 and later legacy-encoded vector extensions, by feature.
const X86_VEC_EXT: &[(&str, &[&str])] = &[
    ("pni", &["addsubpd", "addsubps", "haddpd", "haddps", "hsubpd", "hsubps", "lddqu", "movddup", "movshdup", "movsldup"]),
    (
        "ssse3",
        &[
            "pshufb",
            "phaddw",
            "phaddd",
            "phaddsw",
            "phsubw",
            "phsubd",
            "phsubsw",
            "pmaddubsw",
            "pmulhrsw",
            "psignb",
            "psignw",
            "psignd",
            "pabsb",
            "pabsw",
            "pabsd",
            "palignr",
        ],
    ),
    (
        "sse4_1",
        &[
            "blendpd",
            "blendps",
            "blendvpd",
            "blendvps",
            "dppd",
            "dpps",
            "extractps",
            "insertps",
            "movntdqa",
            "mpsadbw",
            "packusdw",
            "pblendvb",
            "pblendw",
            "pcmpeqq",
            "pextrb",
            "pextrd",
            "pextrq",
            "phminposuw",
            "pinsrb",
            "pinsrd",
            "pinsrq",
            "pmaxsb",
            "pmaxsd",
            "pmaxud",
            "pmaxuw",
            "pminsb",
            "pminsd",
            "pminud",
            "pminuw",
            "pmovsxbw",
            "pmovsxbd",
            "pmovsxbq",
            "pmovsxwd",
            "pmovsxwq",
            "pmovsxdq",
            "pmovzxbw",
            "pmovzxbd",
            "pmovzxbq",
            "pmovzxwd",
            "pmovzxwq",
            "pmovzxdq",
            "pmuldq",
            "pmulld",
            "ptest",
            "roundpd",
            "roundps",
            "roundsd",
            "roundss",
        ],
    ),
    ("sse4_2", &["pcmpestri", "pcmpestrm", "pcmpistri", "pcmpistrm", "pcmpgtq"]),
    ("aes", &["aesenc", "aesenclast", "aesdec", "aesdeclast", "aesimc", "aeskeygenassist"]),
    ("pclmulqdq", &["pclmulqdq", "pclmullqlqdq", "pclmulhqlqdq", "pclmullqhqdq", "pclmulhqhqdq"]),
    ("gfni", &["gf2p8affineqb", "gf2p8affineinvqb", "gf2p8mulb"]),
];

/// Integer and other non-vector extensions, by feature.
const X86_GPR_EXT: &[(&str, &[&str])] = &[
    ("pni", &["fisttp", "fisttps", "fisttpl", "fisttpll", "monitor", "mwait"]),
    ("sse4_2", &["crc32"]),
    ("popcnt", &["popcnt"]),
    ("abm", &["lzcnt"]),
    ("bmi1", &["tzcnt", "andn", "bextr", "blsi", "blsmsk", "blsr"]),
    ("bmi2", &["bzhi", "mulx", "pdep", "pext", "rorx", "sarx", "shlx", "shrx"]),
    ("movbe", &["movbe"]),
    ("adx", &["adcx", "adox"]),
    ("sha_ni", &["sha1rnds4", "sha1nexte", "sha1msg1", "sha1msg2", "sha256rnds2", "sha256msg1", "sha256msg2"]),
    ("3dnowprefetch", &["prefetchw"]),
    ("cx16", &["cmpxchg16b"]),
    ("lahf_lm", &["lahf", "sahf"]),
    ("rdrand", &["rdrand"]),
    ("rdseed", &["rdseed"]),
];

const AVX_ONLY: &[&str] = &[
    "vbroadcastss",
    "vbroadcastsd",
    "vbroadcastf128",
    "vinsertf128",
    "vextractf128",
    "vperm2f128",
    "vpermilps",
    "vpermilpd",
    "vmaskmovps",
    "vmaskmovpd",
    "vtestps",
    "vtestpd",
    "vzeroupper",
    "vzeroall",
];
const AVX2_ONLY: &[&str] = &[
    "vpbroadcastb",
    "vpbroadcastw",
    "vpbroadcastd",
    "vpbroadcastq",
    "vbroadcasti128",
    "vinserti128",
    "vextracti128",
    "vperm2i128",
    "vpermd",
    "vpermq",
    "vpermps",
    "vpermpd",
    "vpmaskmovd",
    "vpmaskmovq",
    "vpsllvd",
    "vpsllvq",
    "vpsrlvd",
    "vpsrlvq",
    "vpsravd",
    "vgatherdpd",
    "vgatherdps",
    "vgatherqpd",
    "vgatherqps",
    "vpgatherdd",
    "vpgatherdq",
    "vpgatherqd",
    "vpgatherqq",
    "vpblendd",
];

/// Mnemonics only AVX-512 has (EVEX encoding), also on `xmm`/`ymm` (VL).
const EVEX_ONLY: &[&str] = &[
    "vmovdqu8",
    "vmovdqu16",
    "vmovdqu32",
    "vmovdqu64",
    "vmovdqa32",
    "vmovdqa64",
    "vpermt2",
    "vpermi2",
    "vpmaxsq",
    "vpmaxuq",
    "vpminsq",
    "vpminuq",
    "vpabsq",
    "vpsraq",
    "vpsravq",
    "vpsravw",
    "vpsllvw",
    "vpsrlvw",
    "vpternlog",
    "vpcmp",
    "vpmovm2",
    "vpmovb2m",
    "vpmovw2m",
    "vpmovd2m",
    "vpmovq2m",
    "vpmovqd",
    "vpmovqw",
    "vpmovqb",
    "vpmovdw",
    "vpmovdb",
    "vpmovwb",
    "vpmovs",
    "vpmovus",
    "vcvtqq2",
    "vcvtuqq2",
    "vcvtudq2",
    "vcvtpd2qq",
    "vcvtpd2uqq",
    "vcvtps2qq",
    "vcvtps2uqq",
    "vcvtpd2udq",
    "vcvtps2udq",
    "vcvttpd2qq",
    "vcvttpd2uqq",
    "vcvttps2qq",
    "vcvttps2uqq",
    "vcvttpd2udq",
    "vcvttps2udq",
    "vcvtsd2usi",
    "vcvtss2usi",
    "vcvttsd2usi",
    "vcvttss2usi",
    "vcvtusi2",
    "vrange",
    "vreduce",
    "vgetexp",
    "vgetmant",
    "vscalef",
    "vfixupimm",
    "vrcp14",
    "vrsqrt14",
    "vpconflict",
    "vplzcnt",
    "vpopcnt",
    "vpshufbitqmb",
    "vpexpand",
    "vpcompress",
    "vexpand",
    "vcompress",
    "vblendm",
    "vpblendm",
    "vbroadcasti32x",
    "vbroadcasti64x",
    "vbroadcastf32x",
    "vbroadcastf64x",
    "vextracti32x",
    "vextracti64x",
    "vextractf32x",
    "vextractf64x",
    "vinserti32x",
    "vinserti64x",
    "vinsertf32x",
    "vinsertf64x",
    "vshuff32x4",
    "vshuff64x2",
    "vshufi32x4",
    "vshufi64x2",
    "valignd",
    "valignq",
    "vpmullq",
    "vprold",
    "vprolq",
    "vprolv",
    "vprord",
    "vprorq",
    "vprorv",
    "vpermw",
    "vpermb",
    "vpmultishiftqb",
    "vdbpsadbw",
    "vpshld",
    "vpshrd",
    "vcvtne2ps2bf16",
    "vdpbf16ps",
    "vp2intersect",
    "vfpclass",
    "vpbroadcastm",
    "vpandd",
    "vpandq",
    "vpandnd",
    "vpandnq",
    "vpord",
    "vporq",
    "vpxord",
    "vpxorq",
    "vptestm",
    "vptestnm",
];

fn strip_suffix(m: &str) -> Option<&str> {
    m.strip_suffix(['b', 'w', 'l', 'q'])
}

/// A cc-suffixed integer instruction (`jne`, `setb`, `cmovgeq`).
fn conditional(m: &str) -> bool {
    let cc = |rest: &str| CONDS.contains(&rest);
    if let Some(r) = m.strip_prefix("set") {
        return cc(r) || strip_suffix(r).is_some_and(cc);
    }
    if let Some(r) = m.strip_prefix("cmov") {
        return cc(r) || strip_suffix(r).is_some_and(cc);
    }
    m.strip_prefix('j').is_some_and(cc)
}

/// SSE/SSE2 `cmp<predicate>{ps,pd,ss,sd}`.
fn sse_compare(m: &str) -> bool {
    let Some(r) = m.strip_prefix("cmp") else { return false };
    ["ps", "pd", "ss", "sd"].iter().any(|t| r.strip_suffix(t).is_some_and(|p| ["eq", "lt", "le", "unord", "neq", "nlt", "nle", "ord"].contains(&p)))
}

/// The table entry for a legacy vector mnemonic: `Some(None)` baseline,
/// `Some(Some(feature))` an extension. AT&T adds `l`/`q` to conversions.
fn legacy_vec(m: &str) -> Option<Option<&'static str>> {
    let lookup = |m: &str| -> Option<Option<&'static str>> {
        if X86_SSE2.contains(&m) || sse_compare(m) {
            return Some(None);
        }
        X86_VEC_EXT.iter().find(|(_, ms)| ms.contains(&m)).map(|(f, _)| Some(*f))
    };
    lookup(m).or_else(|| if m.starts_with("cvt") { strip_suffix(m).and_then(lookup) } else { None })
}

fn gpr_ext(m: &str) -> Option<&'static str> {
    let find = |m: &str| X86_GPR_EXT.iter().find(|(_, ms)| ms.contains(&m)).map(|(f, _)| *f);
    find(m).or_else(|| strip_suffix(m).and_then(find))
}

fn x86_base(m: &str) -> bool {
    if X86_BASE.contains(&m) || X86_PREFIXES.contains(&m) || X86_GPR.contains(&m) || strip_suffix(m).is_some_and(|r| X86_GPR.contains(&r)) || conditional(m) {
        return true;
    }
    // movs/movz with two size letters: sign/zero extension.
    if (m.starts_with("movs") || m.starts_with("movz")) && m.len() == 6 && ["bw", "bl", "bq", "wl", "wq", "lq"].contains(&&m[4..]) {
        return true;
    }
    x87(m)
}

/// x87 floating point (part of x86-64), with AT&T size suffixes.
fn x87(m: &str) -> bool {
    const STEMS: &[&str] = &[
        "fld", "fst", "fstp", "fild", "fist", "fistp", "fadd", "faddp", "fiadd", "fsub", "fsubp", "fsubr", "fsubrp", "fisub", "fisubr", "fmul", "fmulp",
        "fimul", "fdiv", "fdivp", "fdivr", "fdivrp", "fidiv", "fidivr", "fcom", "fcomp", "fcompp", "fucom", "fucomp", "fucompp", "fcomi", "fcomip", "fucomi",
        "fucomip", "ficom", "ficomp", "fchs", "fabs", "fsqrt", "fprem", "fprem1", "frndint", "fscale", "fxtract", "fsin", "fcos", "fsincos", "fptan", "fpatan",
        "f2xm1", "fyl2x", "fyl2xp1", "fld1", "fldz", "fldpi", "fldl2e", "fldl2t", "fldlg2", "fldln2", "fxch", "ftst", "fxam", "finit", "fninit", "fclex",
        "fnclex", "fstcw", "fnstcw", "fldcw", "fstsw", "fnstsw", "fstenv", "fnstenv", "fldenv", "fsave", "fnsave", "frstor", "ffree", "ffreep", "fdecstp",
        "fincstp", "fnop", "fwait", "wait", "fbld", "fbstp", "fcmovb", "fcmove", "fcmovbe", "fcmovu", "fcmovnb", "fcmovne", "fcmovnbe", "fcmovnu",
    ];
    STEMS.contains(&m) || ["s", "l", "t", "ll", "q"].iter().any(|s| m.strip_suffix(s).is_some_and(|r| STEMS.contains(&r)))
}

/// Prefixes GNU as accepts on the line of the instruction they modify.
const X86_PREFIXES: &[&str] =
    &["lock", "rep", "repe", "repz", "repne", "repnz", "notrack", "data16", "addr32", "cs", "ds", "es", "ss", "fs", "gs", "rex", "rex64"];

fn x86_registers(u: &mut IsaUse, operands: &[String]) -> (bool, bool) {
    let (mut ymm, mut wide) = (false, false);
    for op in operands {
        if op.contains('{') {
            wide = true; // masking, broadcast, rounding
            u.families.insert("avx512");
        }
        for part in op.split('%').skip(1) {
            let name: String = part.chars().take_while(|c| c.is_ascii_alphanumeric()).collect::<String>().to_ascii_lowercase();
            let num = |p: &str| name.strip_prefix(p).and_then(|n| n.parse::<u32>().ok());
            if let Some(n) = num("ymm") {
                ymm = true;
                u.need("avx");
                if n >= 16 {
                    wide = true;
                    u.families.insert("avx512");
                }
            } else if num("zmm").is_some() || num("k").is_some() || num("xmm").is_some_and(|n| n >= 16) {
                wide = true;
                u.families.insert("avx512");
            } else if num("tmm").is_some() {
                u.unknown.insert(format!("%{name} (AMX)"));
            } else if let Some(n) = name.strip_prefix('r').and_then(|r| r.trim_end_matches(['d', 'w', 'b']).parse::<u32>().ok()) {
                if n >= 16 {
                    u.unknown.insert(format!("%{name} (APX)"));
                }
            }
        }
    }
    (ymm, wide)
}

fn x86(u: &mut IsaUse, m: &str, operands: &[String]) {
    if X86_PREFIXES.contains(&m) && !operands.is_empty() {
        // `lock xaddq %rax, (%rdi)`: the instruction follows the prefix.
        if let Line::Insn { mnemonic, operands } = classify(&format!("\t{}", operands.join(", "))) {
            return x86(u, &mnemonic, &operands);
        }
        return;
    }
    let (ymm, wide) = x86_registers(u, operands);
    if m.starts_with('{') {
        u.unknown.insert(m.to_string()); // {vex}/{evex} encoding pseudo-prefixes
        return;
    }
    if let Some(base) = m.strip_prefix('v').filter(|_| !x86_base(m) && gpr_ext(m).is_none()) {
        u.need("avx");
        let fma = ["vfmadd", "vfmsub", "vfnmadd", "vfnmsub"].iter().any(|p| m.starts_with(p))
            && ["132", "213", "231"].iter().any(|d| m.contains(d))
            && ["ps", "pd", "ss", "sd"].iter().any(|t| m.ends_with(t));
        if fma {
            u.need("fma");
        } else if m == "vcvtph2ps" || m == "vcvtps2ph" {
            u.need("f16c");
        } else if AVX2_ONLY.contains(&m) || ((m == "vbroadcastss" || m == "vbroadcastsd") && operands.first().is_some_and(|o| o.starts_with('%'))) {
            u.need("avx2");
        } else if AVX_ONLY.contains(&m) || (m.starts_with("vcmp") && ["ps", "pd", "ss", "sd"].iter().any(|t| m.ends_with(t))) {
        } else if let Some(ext) = legacy_vec(base) {
            if let Some(f) = ext {
                u.need(f);
            }
            let int = (base.starts_with('p') && base != "ptest" && !base.starts_with("pclmul")) || base == "mpsadbw" || base == "movntdqa";
            if int && ymm {
                u.need("avx2");
            }
            match ext {
                Some("aes") if ymm || wide => u.need("vaes"),
                Some("pclmulqdq") if ymm || wide => u.need("vpclmulqdq"),
                _ => {}
            }
        } else if wide || EVEX_ONLY.iter().any(|p| m.starts_with(p)) {
            u.families.insert("avx512");
        } else {
            u.unknown.insert(m.to_string());
        }
        return;
    }
    if x86_base(m) {
        return;
    }
    match legacy_vec(m).or_else(|| gpr_ext(m).map(Some)) {
        Some(Some(f)) => u.need(f),
        Some(None) => {}
        // On AVX-512 registers (`kmovw %k1, %eax`): covered by the family.
        None if wide => {}
        None => {
            u.unknown.insert(m.to_string());
        }
    }
}

// ================================================================== AArch64

const ARM_BASE: &[&str] = &[
    // integer
    "add", "adds", "sub", "subs", "adc", "adcs", "sbc", "sbcs", "neg", "negs", "ngc", "ngcs", "cmp", "cmn", "tst", "and", "ands", "orr", "orn", "eor", "eon",
    "bic", "bics", "mvn", "mov", "movz", "movn", "movk", "mul", "madd", "msub", "mneg", "smull", "umull", "smulh", "umulh", "smaddl", "umaddl", "smsubl",
    "umsubl", "smnegl", "umnegl", "sdiv", "udiv", "lsl", "lsr", "asr", "ror", "lslv", "lsrv", "asrv", "rorv", "ubfm", "sbfm", "bfm", "ubfx", "sbfx", "bfi",
    "bfxil", "ubfiz", "sbfiz", "extr", "sxtb", "sxth", "sxtw", "uxtb", "uxth", "uxtw", "clz", "cls", "rbit", "rev", "rev16", "rev32", "rev64", "csel", "csinc",
    "csinv", "csneg", "cset", "csetm", "cinc", "cinv", "cneg", "ccmp", "ccmn", "adr", "adrp", "ldr", "ldrb", "ldrh", "ldrsb", "ldrsh", "ldrsw", "ldur",
    "ldurb", "ldurh", "ldursb", "ldursh", "ldursw", "ldp", "ldpsw", "ldnp", "str", "strb", "strh", "stur", "sturb", "sturh", "stp", "stnp", "ldxr", "ldxrb",
    "ldxrh", "ldxp", "stxr", "stxrb", "stxrh", "stxp", "ldaxr", "ldaxrb", "ldaxrh", "ldaxp", "stlxr", "stlxrb", "stlxrh", "stlxp", "ldar", "ldarb", "ldarh",
    "stlr", "stlrb", "stlrh", "prfm", "prfum", "b", "bl", "br", "blr", "ret", "cbz", "cbnz", "tbz", "tbnz", "nop", "yield", "wfe", "wfi", "sev", "sevl", "dmb",
    "dsb", "isb", "hint", "brk", "hlt", "svc", "mrs", "msr", "clrex", "bti", "paciasp", "autiasp", "pacibsp", "autibsp",
    "xpaclri", // hint space: NOPs on older CPUs
    // scalar floating point
    "fmov", "fadd", "fsub", "fmul", "fdiv", "fnmul", "fmadd", "fmsub", "fnmadd", "fnmsub", "fabs", "fneg", "fsqrt", "fmax", "fmin", "fmaxnm", "fminnm", "fcmp",
    "fcmpe", "fccmp", "fccmpe", "fcsel", "fcvt", "fcvtzs", "fcvtzu", "fcvtas", "fcvtau", "fcvtms", "fcvtmu", "fcvtns", "fcvtnu", "fcvtps", "fcvtpu", "scvtf",
    "ucvtf", "frinta", "frinti", "frintm", "frintn", "frintp", "frintx", "frintz", // Advanced SIMD (ARMv8.0)
    "mla", "mls", "addp", "addv", "saddlv", "uaddlv", "smaxv", "sminv", "umaxv", "uminv", "fmaxv", "fminv", "fmaxnmv", "fminnmv", "faddp", "fmaxp", "fminp",
    "fmaxnmp", "fminnmp", "abs", "sqabs", "sqneg", "bsl", "bit", "bif", "not", "movi", "mvni", "dup", "ins", "umov", "smov", "ext", "zip1", "zip2", "uzp1",
    "uzp2", "trn1", "trn2", "tbl", "tbx", "cnt", "cmeq", "cmge", "cmgt", "cmhi", "cmhs", "cmle", "cmlt", "cmtst", "fcmeq", "fcmge", "fcmgt", "fcmle", "fcmlt",
    "facge", "facgt", "shl", "sshl", "ushl", "sshr", "ushr", "srshr", "urshr", "ssra", "usra", "srsra", "ursra", "shrn", "rshrn", "sqshrn", "uqshrn",
    "sqrshrn", "uqrshrn", "sqshrun", "sqrshrun", "sli", "sri", "sqshl", "uqshl", "sqshlu", "sqrshl", "uqrshl", "srshl", "urshl", "sshll", "ushll", "sxtl",
    "uxtl", "xtn", "sqxtn", "uqxtn", "sqxtun", "shll", "saddl", "uaddl", "ssubl", "usubl", "saddw", "uaddw", "ssubw", "usubw", "addhn", "raddhn", "subhn",
    "rsubhn", "sabal", "uabal", "sabdl", "uabdl", "smlal", "umlal", "smlsl", "umlsl", "sqdmull", "sqdmlal", "sqdmlsl", "sqdmulh", "sqrdmulh", "saba", "uaba",
    "sabd", "uabd", "smax", "smin", "umax", "umin", "smaxp", "sminp", "umaxp", "uminp", "sadalp", "uadalp", "saddlp", "uaddlp", "shadd", "uhadd", "srhadd",
    "urhadd", "shsub", "uhsub", "sqadd", "uqadd", "sqsub", "uqsub", "suqadd", "usqadd", "pmul", "pmull", "ld1", "ld2", "ld3", "ld4", "ld1r", "ld2r", "ld3r",
    "ld4r", "st1", "st2", "st3", "st4", "fmla", "fmls", "fmulx", "fabd", "frecpe", "frecps", "frecpx", "frsqrte", "frsqrts", "urecpe", "ursqrte", "fcvtl",
    "fcvtn", "fcvtxn",
];

const ARM_EXT: &[(&str, &[&str])] = &[
    ("asimddp", &["sdot", "udot"]),
    ("i8mm", &["usdot", "sudot", "smmla", "ummla", "usmmla"]),
    ("bf16", &["bfcvt", "bfcvtn", "bfdot", "bfmlalb", "bfmlalt", "bfmmla"]),
    ("asimdrdm", &["sqrdmlah", "sqrdmlsh"]),
    ("fcma", &["fcmla", "fcadd"]),
    ("jscvt", &["fjcvtzs"]),
    ("frint", &["frint32x", "frint32z", "frint64x", "frint64z"]),
    ("crc32", &["crc32b", "crc32h", "crc32w", "crc32x", "crc32cb", "crc32ch", "crc32cw", "crc32cx"]),
    ("aes", &["aese", "aesd", "aesmc", "aesimc"]),
    ("sha1", &["sha1c", "sha1h", "sha1m", "sha1p", "sha1su0", "sha1su1"]),
    ("sha2", &["sha256h", "sha256h2", "sha256su0", "sha256su1"]),
    ("sha512", &["sha512h", "sha512h2", "sha512su0", "sha512su1"]),
    ("sha3", &["eor3", "bcax", "rax1", "xar"]),
    ("lrcpc", &["ldapr", "ldaprb", "ldaprh"]),
];

/// LSE atomics: cas*, swp*, ld<op>*, st<op>*.
fn lse(m: &str) -> bool {
    const OPS: &[&str] = &["add", "clr", "eor", "set", "smax", "smin", "umax", "umin"];
    let tail = |r: &str| ["", "a", "al", "l"].iter().any(|o| ["", "b", "h"].iter().any(|s| r == format!("{o}{s}")));
    if let Some(r) = m.strip_prefix("casp").or_else(|| m.strip_prefix("cas")).or_else(|| m.strip_prefix("swp")) {
        return tail(r);
    }
    for p in ["ld", "st"] {
        if let Some(r) = m.strip_prefix(p) {
            if let Some(op) = OPS.iter().find(|o| r.starts_with(*o)) {
                return tail(&r[op.len()..]);
            }
        }
    }
    false
}

/// SVE instructions whose operands are all general-purpose registers.
const SVE_SCALAR: &[&str] = &[
    "cntb", "cnth", "cntw", "cntd", "incb", "inch", "incw", "incd", "decb", "dech", "decw", "decd", "addvl", "addpl", "rdvl", "sqincb", "sqinch", "sqincw",
    "sqincd", "sqdecb", "sqdech", "sqdecw", "sqdecd", "uqincb", "uqinch", "uqincw", "uqincd", "uqdecb", "uqdech", "uqdecw", "uqdecd", "setffr",
];

fn arm(u: &mut IsaUse, m: &str, operands: &[String]) {
    let text = operands.join(",").to_ascii_lowercase();
    let tokens: Vec<&str> = text.split(|c: char| !c.is_ascii_alphanumeric() && c != '.').filter(|t| !t.is_empty()).collect();
    let reg =
        |t: &str, p: char| t.strip_prefix(p).map(|n| n.split('.').next().unwrap_or("")).is_some_and(|n| !n.is_empty() && n.chars().all(|c| c.is_ascii_digit()));
    // An instruction on SVE registers (or an SVE scalar one) is covered by
    // the SVE family, whatever it is.
    if tokens.iter().any(|t| reg(t, 'z') || reg(t, 'p')) || SVE_SCALAR.contains(&m) {
        u.families.insert("sve");
        return;
    }
    let half_vec = text.contains(".4h") || text.contains(".8h");
    let half_reg = tokens.iter().any(|t| reg(t, 'h'));
    let float_op = m.starts_with('f') || matches!(m, "scvtf" | "ucvtf");
    // Conversions to and from half precision are ARMv8.0; arithmetic is not.
    let conversion = m.starts_with("fcvt");
    if float_op && !conversion {
        if half_vec {
            u.need("asimdhp");
        } else if half_reg {
            u.need("fphp");
        }
    }
    if m.strip_prefix("b.").is_some_and(|c| CONDS_ARM.contains(&c)) || m.strip_prefix('b').is_some_and(|c| CONDS_ARM.contains(&c)) {
        return;
    }
    let base = m.strip_suffix('2').filter(|b| ARM_BASE.contains(b)).unwrap_or(m);
    if ARM_BASE.contains(&base) {
        if base == "pmull" && text.contains(".1q") {
            u.need("pmull");
        }
        return;
    }
    if let Some((f, _)) = ARM_EXT.iter().find(|(_, ms)| ms.contains(&base)) {
        u.need(f);
        return;
    }
    if lse(m) {
        u.need("atomics");
        return;
    }
    u.unknown.insert(m.to_string());
}

const CONDS_ARM: &[&str] = &["eq", "ne", "cs", "hs", "cc", "lo", "mi", "pl", "vs", "vc", "hi", "ls", "ge", "lt", "gt", "le", "al", "nv"];

#[cfg(test)]
mod tests {
    use super::*;
    use std::process::Command;

    fn feats(asm: &str, arch: &str) -> (Vec<String>, Vec<&'static str>, Vec<String>) {
        let u = scan(asm, arch);
        (u.features.into_iter().collect(), u.families.into_iter().collect(), u.unknown.into_iter().collect())
    }

    #[test]
    fn x86_instructions_map_to_extensions() {
        let base = "\tmovq\t%rdi, %rax\n\taddq\t$1, %rax\n\tcmovgeq\t%rcx, %rax\n\tsetne\t%al\n\tjne\t.L1\n\tmovsd\t(%rdi), %xmm0\n\tucomisd\t%xmm1, %xmm0\n\tcvtsi2sdq\t%rax, %xmm1\n\tpaddq\t%xmm1, %xmm2\n\tmovslq\t%esi, %rsi\n\tnopw\t%cs:(%rax,%rax)\n\tcmpltsd\t%xmm1, %xmm0\n\tfldl\t(%rsp)\n\tretq\n";
        assert_eq!(feats(base, "x86_64"), (vec![], vec![], vec![]));
        let (f, fam, unk) = feats(
            "\tvmovupd\t(%rdi), %ymm0\n\tvfmadd231pd\t%ymm1, %ymm2, %ymm0\n\tvpaddq\t%ymm1, %ymm2, %ymm3\n\tpopcntq\t%rax, %rcx\n\tshlxq\t%rax, %rcx, %rdx\n\ttzcntl\t%eax, %ecx\n\tlzcntq\t%rax, %rax\n\troundsd\t$9, %xmm0, %xmm0\n\tpshufb\t%xmm1, %xmm0\n\tcrc32q\t%rax, %rcx\n\tvcvtph2ps\t%xmm0, %ymm1\n",
            "x86_64",
        );
        assert_eq!(f, ["abm", "avx", "avx2", "bmi1", "bmi2", "f16c", "fma", "popcnt", "sse4_1", "sse4_2", "ssse3"]);
        assert!(fam.is_empty() && unk.is_empty(), "{fam:?} {unk:?}");
        // vpaddq on xmm is AVX only; on ymm it is AVX2.
        assert_eq!(feats("\tvpaddq\t%xmm1, %xmm2, %xmm3\n", "x86_64").0, ["avx"]);
        // AVX-512 by register, mask or broadcast; EVEX-only mnemonics are unknown.
        assert_eq!(feats("\tvaddpd\t%zmm1, %zmm2, %zmm3\n", "x86_64").1, ["avx512"]);
        assert_eq!(feats("\tvaddpd\t(%rax){1to4}, %ymm2, %ymm3\n", "x86_64").1, ["avx512"]);
        assert_eq!(feats("\tvpternlogd\t$255, %ymm0, %ymm0, %ymm0\n", "x86_64").1, ["avx512"]);
        assert_eq!(feats("\tkmovw\t%k1, %eax\n", "x86_64"), (vec![], vec!["avx512"], vec![]));
        // XOP (AMD) is not AVX-512: unknown.
        assert_eq!(feats("\tvpcmov\t%xmm1, %xmm2, %xmm3, %xmm4\n", "x86_64").2, ["vpcmov"]);
        assert_eq!(feats("\tfrobq\t%rax\n", "x86_64").2, ["frobq"]);
        assert_eq!(feats("\tfldt\t8(%rsp)\n\tfmulp\t%st, %st(1)\n\tfstpl\t(%rdi)\n\tlock\txaddq\t%rax, (%rdi)\n", "x86_64"), (vec![], vec![], vec![]));
        assert_eq!(feats("\trep bsfq\t%rax, %rcx\n\trep\tpopcntq %rax, %rcx\n", "x86_64").0, ["popcnt"]);
        assert_eq!(feats(".intel_syntax noprefix\n\tadd rax, 1\n", "x86_64").2.len(), 1);
        // Bytes in code are unknown; constants in data sections are fine.
        assert_eq!(feats("\t.text\nf:\n\t.byte 0x62, 0xf1\n\tret\n", "x86_64").2.len(), 1);
        assert_eq!(feats("\t.section .text.hot,\"ax\",@progbits\n\t.long 1\n", "x86_64").2.len(), 1);
        assert_eq!(feats("\t.section .rodata.cst16,\"aM\",@progbits,16\n.LC0:\n\t.quad 1, 2\n\t.text\n\tret\n", "x86_64"), (vec![], vec![], vec![]));
        assert_eq!(
            feats("\t.section __TEXT,__literal16,16byte_literals\n\t.quad 1\n\t.section __TEXT,__text,regular,pure_instructions\n\tretq\n", "x86_64"),
            (vec![], vec![], vec![])
        );
        assert_eq!(feats("\t.pushsection .rodata\n\t.quad 1\n\t.popsection\n\t.byte 1\n", "x86_64").2.len(), 1);
        assert_eq!(feats("\t.include \"other.s\"\n", "x86_64").2.len(), 1);
        assert_eq!(feats("\t.inst 0x4e809400\n", "aarch64").2.len(), 1);
        let u = scan("\tvaddpd\t%zmm1, %zmm2, %zmm3\n\tfrob\n", "x86_64");
        let cpu: Vec<String> = ["avx", "avx2", "avx512f", "avx512bw", "fma"].iter().map(|s| s.to_string()).collect();
        assert_eq!(u.resolve(&cpu), cpu.iter().cloned().collect::<BTreeSet<_>>().into_iter().collect::<Vec<_>>());
        assert_eq!(scan("\tvaddpd\t%zmm1, %zmm2, %zmm3\n", "x86_64").resolve(&cpu), ["avx", "avx512bw", "avx512f"]);
    }

    /// Every instruction form the adapter's AVX2 lowering writes.
    #[test]
    fn the_avx2_lowering_needs_avx_and_avx2() {
        let k = "\tvmovupd\t(%rdi,%r9,8), %ymm7\n\tvmovupd\t%ymm6, 32(%rdi,%r9,8)\n\tvbroadcastsd\t%xmm0, %ymm2\n\tvcmppd\t$1, %ymm7, %ymm2, %ymm8\n\tvandpd\t%ymm9, %ymm8, %ymm8\n\tvorpd\t%ymm9, %ymm8, %ymm8\n\tvxorpd\t%ymm13, %ymm7, %ymm7\n\tvpcmpeqd\t%ymm13, %ymm13, %ymm13\n\tvpsrlq\t$1, %ymm4, %ymm4\n\tvpsllq\t$63, %ymm0, %ymm0\n\tvpsubq\t%ymm8, %ymm5, %ymm5\n\tvpaddq\t%ymm6, %ymm5, %ymm5\n\tvaddpd\t%ymm3, %ymm2, %ymm2\n\tvsubpd\t%ymm3, %ymm6, %ymm6\n\tvmulpd\t%ymm2, %ymm6, %ymm6\n\tvdivpd\t%ymm0, %ymm2, %ymm2\n\tvextracti128\t$1, %ymm5, %xmm13\n\tvpaddq\t%xmm5, %xmm13, %xmm13\n\tvpshufd\t$0x4e, %xmm13, %xmm14\n\tvmovq\t%xmm13, %rcx\n\tvmovq\t%rax, %xmm4\n\tvmovsd\t(%rdi,%r9,8), %xmm3\n\tvmovsd\t%xmm4, (%rdi,%r9,8)\n\tvmovapd\t%xmm3, %xmm4\n\tvucomisd\t%xmm0, %xmm4\n\tvaddsd\t%xmm2, %xmm1, %xmm1\n\tvsubsd\t%xmm3, %xmm4, %xmm4\n\tvmulsd\t%xmm0, %xmm4, %xmm4\n\tvdivsd\t%xmm1, %xmm2, %xmm2\n\tvsqrtsd\t%xmm0, %xmm0, %xmm0\n\tvxorps\t%xmm1, %xmm1, %xmm1\n\tvcvtsi2sdq\t%rax, %xmm1, %xmm1\n\tvcvttsd2siq\t%xmm0, %rax\n\tvzeroupper\n\tret\n";
        assert_eq!(feats(k, "x86_64"), (vec!["avx".to_string(), "avx2".to_string()], vec![], vec![]));
    }

    #[test]
    fn the_hand_written_example_kernel_is_baseline_x86_64() {
        let k = include_str!("../../../examples/python-kernels/candidates/sum_squares_wide.x86_64.s");
        assert_eq!(scan(k, "x86_64"), IsaUse::default());
    }

    #[test]
    fn arm_instructions_map_to_extensions() {
        let base = "\tldr\tq0, [x0], #16\n\tfadd\tv0.2d, v0.2d, v1.2d\n\tadd\tx1, x1, #1\n\tb.ne\t.LBB0_1\n\tfcvt\ts0, h0\n\taddv\ts0, v0.4s\n\tsshll2\tv1.4s, v0.8h, #0\n\tret\n";
        assert_eq!(feats(base, "aarch64"), (vec![], vec![], vec![]));
        let (f, fam, unk) = feats("\tudot\tv0.4s, v1.16b, v2.16b\n\tfadd\tv0.8h, v1.8h, v2.8h\n\tfadd\th0, h1, h2\n\tcrc32cx\tw0, w0, x1\n\tldaddal\tx0, x1, [x2]\n\tpmull\tv0.1q, v1.1d, v2.1d\n", "aarch64");
        assert_eq!(f, ["asimddp", "asimdhp", "atomics", "crc32", "fphp", "pmull"]);
        assert!(fam.is_empty() && unk.is_empty(), "{unk:?}");
        let (_, fam, unk) = feats("\tld1d\t{ z0.d }, p0/z, [x0, x8, lsl #3]\n\tfadd\tz0.d, p0/m, z0.d, z1.d\n\twhilelo\tp0.d, x8, x1\n", "aarch64");
        assert_eq!((fam, unk), (vec!["sve"], vec![]));
    }

    /// Kernels compiled by the local compiler for several targets: the scan
    /// must find nothing at the baseline, never claim more than the flags
    /// allow, and see the extensions specific flags make the compiler use.
    #[test]
    fn scan_agrees_with_the_compiler() {
        const SRC: &str = r#"
#include <stdint.h>
#include <stddef.h>
double sum(const double* x, size_t n){double s=0; for(size_t i=0;i<n;i++) s+=x[i]; return s;}
int64_t isum(const int64_t* x, size_t n){int64_t s=0; for(size_t i=0;i<n;i++) s+=x[i]*3; return s;}
void saxpy(float* restrict y, const float* restrict x, float a, size_t n){for(size_t i=0;i<n;i++) y[i]+=a*x[i];}
int pc(uint64_t x){return __builtin_popcountll(x);}
int lz(uint64_t x){return x?__builtin_clzll(x):64;}
int tz(uint64_t x){return x?__builtin_ctzll(x):64;}
int64_t shifts(int64_t a, int b){return (a<<(b&63)) ^ (a>>(b&63));}
double fl(double x){return __builtin_floor(x);}
int64_t divs(int64_t a, int64_t b){return b ? a/b + a%b : 0;}
int close(const double* x, size_t n, double e){int c=0; for(size_t i=0;i+1<n;i++) c += __builtin_fabs(x[i]-x[i+1]) < e; return c;}
void bytes(uint8_t* restrict o, const uint8_t* restrict a, size_t n){for(size_t i=0;i<n;i++) o[i] = a[i]>128 ? a[i]-128 : a[i]+3;}
int64_t mx(const int64_t* x, size_t n){int64_t m=x[0]; for(size_t i=1;i<n;i++) m = x[i]>m ? x[i] : m; return m;}
double cvt(const int64_t* x, size_t n){double s=0; for(size_t i=0;i<n;i++) s += (double)x[i]; return s;}
int32_t dot8(const int8_t* a, const int8_t* b, size_t n){int32_t s=0; for(size_t i=0;i<n;i++) s += a[i]*b[i]; return s;}
long atom(long* p){return __atomic_fetch_add(p, 1, __ATOMIC_SEQ_CST);}
#ifdef __aarch64__
void hadd(_Float16* restrict o, const _Float16* restrict a, size_t n){for(size_t i=0;i<n;i++) o[i] = a[i]*a[i] + (_Float16)1;}
_Float16 h1(_Float16 a, _Float16 b){return a*b+a;}
#endif
long double ld(long double a, long double b){return a*b+a;}
"#;
        let dir = std::env::temp_dir().join(format!("bfa-isa-{}", std::process::id()));
        let _ = std::fs::create_dir_all(&dir);
        std::fs::write(dir.join("k.c"), SRC).unwrap();
        let compile = |flags: &[&str]| -> Option<String> {
            let out = Command::new("clang")
                .args(flags)
                .args(["-ffreestanding", "-fno-asynchronous-unwind-tables", "-S", "k.c", "-o", "-"])
                .current_dir(&dir)
                .output()
                .ok()?;
            out.status.success().then(|| String::from_utf8_lossy(&out.stdout).to_string())
        };
        // Explicit triples: the scan reads assembly text, and Apple clang's
        // default x86-64 target (a macOS CPU) already has SSSE3 and SSE4.1.
        const X86: &str = "--target=x86_64-linux-gnu";
        const ARM: &str = "--target=aarch64-linux-gnu";
        let x86 = std::env::consts::ARCH == "x86_64" && compile(&[X86, "-O2"]).is_some();
        let arm_ok = compile(&[ARM, "-O2"]).is_some();
        if !x86 && !arm_ok {
            return; // no clang here
        }
        let macros = |flags: &[&str]| -> BTreeSet<String> {
            let out = Command::new("clang").args(flags).args(["-dM", "-E", "-x", "c", "/dev/null"]).output().unwrap();
            String::from_utf8_lossy(&out.stdout).lines().filter_map(|l| l.strip_prefix("#define ")?.split_whitespace().next().map(str::to_string)).collect()
        };
        let allowed = |flags: &[&str], table: &[(&str, &str)]| -> Vec<String> {
            let (on, off) = (macros(flags), macros(&flags[..1]));
            table.iter().filter(|(m, _)| on.contains(*m) && !off.contains(*m)).map(|(_, f)| f.to_string()).collect()
        };
        let mut cases: Vec<(&str, Vec<&str>, Vec<&str>)> = vec![];
        if x86 {
            cases.extend([
                ("x86_64", vec![X86, "-O2"], vec![]),
                ("x86_64", vec![X86, "-O3"], vec![]),
                ("x86_64", vec![X86, "-O3", "-march=x86-64-v2"], vec!["popcnt", "sse4_1"]),
                ("x86_64", vec![X86, "-O3", "-march=x86-64-v3"], vec!["avx2", "bmi1", "bmi2", "abm"]),
                ("x86_64", vec![X86, "-O3", "-mavx2", "-mfma", "-ffp-contract=fast"], vec!["avx2", "fma"]),
                ("x86_64", vec![X86, "-O3", "-march=x86-64-v4"], vec![]),
                ("x86_64", vec![X86, "-O3", "-march=native"], vec![]),
            ]);
        }
        if arm_ok {
            cases.extend([
                ("aarch64", vec![ARM, "-O2"], vec![]),
                ("aarch64", vec![ARM, "-O3"], vec![]),
                ("aarch64", vec![ARM, "-O3", "-march=armv8.1-a"], vec!["atomics"]),
                ("aarch64", vec![ARM, "-O3", "-march=armv8.2-a+fp16+dotprod"], vec!["atomics", "asimdhp", "fphp"]),
                ("aarch64", vec![ARM, "-O3", "-march=armv8-a+sve"], vec![]),
            ]);
        }
        for (arch, flags, expect) in cases {
            let asm = compile(&flags).unwrap_or_else(|| panic!("clang {flags:?} failed"));
            let u = scan(&asm, arch);
            let table = if arch == "x86_64" { crate::toolchain::X86_ISA } else { crate::toolchain::ARM_ISA };
            let base_flags = vec![flags[0], "-O2"];
            let allowed = allowed(&[base_flags.as_slice(), &flags[base_flags.len()..]].concat(), table);
            if flags.len() <= 2 && !flags.iter().any(|f| f.starts_with("-m")) {
                assert!(u.features.is_empty() && u.families.is_empty() && u.unknown.is_empty(), "{flags:?}: baseline code scanned as {u:?}");
            }
            assert!(u.unknown.is_empty(), "{arch} {flags:?}: unknown {:?}", u.unknown);
            for f in &u.features {
                assert!(allowed.contains(f), "{arch} {flags:?}: scan says {f}, but the flags only enable {allowed:?}");
            }
            for f in expect {
                assert!(u.features.contains(f), "{arch} {flags:?}: expected {f} in {:?}", u.features);
            }
            if flags.contains(&"-march=x86-64-v4") || flags.contains(&"-march=armv8-a+sve") {
                assert!(!u.families.is_empty(), "{flags:?}: wide vectors not seen");
            }
        }
        let _ = std::fs::remove_dir_all(&dir);
    }
}
