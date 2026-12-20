//go:build linux && (amd64 || arm64)

package bfa_native

import (
	"os"
	"strings"
)

// cpuFeatures: the "flags" (x86-64) or "Features" (arm64) line of
// /proc/cpuinfo, the names BFA records in kernels.json.
func cpuFeatures() []string {
	b, err := os.ReadFile("/proc/cpuinfo")
	if err != nil {
		return nil
	}
	for _, line := range strings.Split(string(b), "\n") {
		i := strings.IndexByte(line, ':')
		if i < 0 {
			continue
		}
		key := strings.TrimSpace(line[:i])
		if key == "flags" || key == "Features" {
			return strings.Fields(line[i+1:])
		}
	}
	return nil
}
