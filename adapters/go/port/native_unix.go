//go:build (linux || darwin) && (amd64 || arm64)

package bfa_native

import (
	"errors"
	"os"
	"syscall"
	"unsafe"
)

// callNative calls fn(arg) with the platform's C calling convention on a
// stack inside its own frame and returns its 32-bit status (call_*.s).
//
//go:noescape
func callNative(fn uintptr, arg unsafe.Pointer) int32

// flushCode makes freshly written code visible to instruction fetch (arm64;
// nothing to do on amd64).
//
//go:noescape
func flushCode(start, end uintptr)

func supported() bool { return true }

// bytesOf: the n bytes at p (p points into a live Go slice held by a Frame).
func bytesOf(p unsafe.Pointer, n int) []byte {
	return (*[1 << 40]byte)(p)[:n:n]
}

func mapCode(img *image) (*Kernel, error) {
	ps := os.Getpagesize()
	n := (int(img.size) + ps - 1) / ps * ps
	if n == 0 {
		return nil, errors.New("empty image")
	}
	mem, err := syscall.Mmap(-1, 0, n, syscall.PROT_READ|syscall.PROT_WRITE, syscall.MAP_PRIVATE|syscall.MAP_ANON)
	if err != nil {
		return nil, err
	}
	fail := func(e error) (*Kernel, error) {
		syscall.Munmap(mem)
		return nil, e
	}
	at := uint64(0)
	for _, sg := range img.segs {
		copy(mem[sg.off:sg.off+sg.stored], img.data[at:at+sg.stored])
		at += sg.stored
	}
	base := uintptr(unsafe.Pointer(&mem[0]))
	if err := applyRelocs(img, mem, base); err != nil {
		return fail(err)
	}
	prots, err := pageProts(img, n/ps, ps)
	if err != nil {
		return fail(err)
	}
	flushCode(base, base+uintptr(n))
	for p := 0; p < n/ps; {
		q := p + 1
		for q < n/ps && prots[q] == prots[p] {
			q++
		}
		prot := syscall.PROT_NONE
		switch prots[p] {
		case "r":
			prot = syscall.PROT_READ
		case "rw":
			prot = syscall.PROT_READ | syscall.PROT_WRITE
		case "rx":
			prot = syscall.PROT_READ | syscall.PROT_EXEC
		}
		if err := syscall.Mprotect(mem[p*ps:q*ps], prot); err != nil {
			return fail(err)
		}
		p = q
	}
	return &Kernel{entry: base + uintptr(img.entry), mem: mem}, nil
}
