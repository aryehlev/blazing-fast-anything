package bfa_native

import "embed"

// kernels.json, kernels/<symbol>/{kernel.s,glue.s,contract.json,function.txt}
// and, once built, _build/<symbol>.img.
//
//go:embed [_k]*
var files embed.FS
