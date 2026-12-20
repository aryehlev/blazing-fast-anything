//go:build !((linux || darwin) && (amd64 || arm64))

package bfa_native

import (
	"errors"
	"unsafe"
)

// Kernels run only on Linux and macOS, x86-64 and arm64: elsewhere every
// function runs as written.

func supported() bool { return false }

func callNative(fn uintptr, arg unsafe.Pointer) int32 { return 1 }

func mapCode(img *image) (*Kernel, error) { return nil, errors.New("unsupported platform") }

func cpuFeatures() []string { return nil }

func bytesOf(p unsafe.Pointer, n int) []byte { return nil }
