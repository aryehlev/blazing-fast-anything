//go:build darwin && (amd64 || arm64)

package bfa_native

import (
	"runtime"
	"strings"
	"syscall"
)

// macOS reports CPU features through sysctl, under other names: [cpuinfo
// name, macOS name]. x86-64 names are words of machdep.cpu.{features,
// leaf7_features,extfeatures}; arm64 names are hw.optional.<name> keys set
// to 1. BFA's engine (toolchain.rs) uses the same tables.
var darwinX86 = [][2]string{
	{"pni", "SSE3"}, {"ssse3", "SSSE3"}, {"sse4_1", "SSE4.1"}, {"sse4_2", "SSE4.2"}, {"popcnt", "POPCNT"},
	{"cx16", "CX16"}, {"lahf_lm", "LAHF"}, {"movbe", "MOVBE"}, {"avx", "AVX1.0"}, {"avx2", "AVX2"},
	{"fma", "FMA"}, {"f16c", "F16C"}, {"bmi1", "BMI1"}, {"bmi2", "BMI2"}, {"abm", "LZCNT"},
	{"avx512f", "AVX512F"}, {"avx512dq", "AVX512DQ"}, {"avx512bw", "AVX512BW"}, {"avx512vl", "AVX512VL"},
	{"avx512cd", "AVX512CD"}, {"avx512ifma", "AVX512IFMA"}, {"avx512vbmi", "AVX512VBMI"}, {"aes", "AES"},
	{"pclmulqdq", "PCLMULQDQ"}, {"sha_ni", "SHA"}, {"adx", "ADX"}, {"rdrand", "RDRAND"},
	{"rdseed", "RDSEED"}, {"3dnowprefetch", "PREFETCHW"},
}

var darwinARM = [][2]string{
	{"asimddp", "arm.FEAT_DotProd"}, {"asimdhp", "arm.FEAT_FP16"}, {"fphp", "arm.FEAT_FP16"},
	{"i8mm", "arm.FEAT_I8MM"}, {"bf16", "arm.FEAT_BF16"}, {"asimdrdm", "arm.FEAT_RDM"},
	{"crc32", "armv8_crc32"}, {"crc32", "arm.FEAT_CRC32"}, {"atomics", "arm.FEAT_LSE"},
	{"atomics", "armv8_1_atomics"}, {"aes", "arm.FEAT_AES"}, {"pmull", "arm.FEAT_PMULL"},
	{"sha1", "arm.FEAT_SHA1"}, {"sha2", "arm.FEAT_SHA256"}, {"lrcpc", "arm.FEAT_LRCPC"},
	{"sha3", "arm.FEAT_SHA3"}, {"sha3", "armv8_2_sha3"}, {"sha512", "arm.FEAT_SHA512"},
	{"sha512", "armv8_2_sha512"}, {"jscvt", "arm.FEAT_JSCVT"}, {"fcma", "arm.FEAT_FCMA"},
	{"fcma", "armv8_3_compnum"}, {"frint", "arm.FEAT_FRINTTS"}, {"sve", "arm.FEAT_SVE"},
	{"sve2", "arm.FEAT_SVE2"},
}

func cpuFeatures() []string {
	var out []string
	if runtime.GOARCH == "amd64" {
		words := map[string]bool{}
		for _, n := range []string{"machdep.cpu.features", "machdep.cpu.leaf7_features", "machdep.cpu.extfeatures"} {
			v, err := syscall.Sysctl(n)
			if err != nil {
				continue
			}
			for _, w := range strings.Fields(strings.ToUpper(v)) {
				words[w] = true
			}
		}
		for _, p := range darwinX86 {
			if words[p[1]] {
				out = append(out, p[0])
			}
		}
		return out
	}
	for _, p := range darwinARM {
		if v, err := syscall.SysctlUint32("hw.optional." + p[1]); err == nil && v == 1 {
			out = append(out, p[0])
		}
	}
	return out
}
