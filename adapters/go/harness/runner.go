//go:build ignore

// BFA Go runner (test scaffolding; never part of a port).
//
// bfa_adapter.py builds this file and a generated table of the project's
// functions into one program inside the user's module (`go build -overlay`:
// nothing is written to the project), so it calls the project's functions
// directly. It speaks the runner protocol of adapters/common/bfa_host.py:
// JSON lines on the descriptors named by BFA_RUNNER_FDS.
//
// Native implementations ({"kind": "native", "lib", "ext"}) are shared
// libraries the engine linked from kernel + glue. bfa.local/bfa_native is a
// copy of the port's runtime (bfa_native.go, the trampolines, build.go's
// converter) in the adapter's state directory, added to the build by an
// overlay of go.mod: a library is turned into an image and mapped exactly as
// the port does it, and called through the same Frame code as the hook in
// the ported function, so what is tested is what ships.
package main

import (
	"bufio"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"runtime"
	"runtime/debug"
	"strconv"
	"strings"
	"time"

	bn "bfa.local/bfa_native"
)

// fnSpec: one function the runner can call (generated in zz_funcs.go).
type fnSpec struct {
	types  []string // Go types of the parameters
	ret    string   // Go type of the result ("" for none)
	call   func(a []interface{}) interface{}
	native func(k *bn.Kernel, a []interface{}) (interface{}, bool)
}

var registry = map[string]*fnSpec{}

func register(id string, s *fnSpec) { registry[id] = s }

// nativeStatus: bfa_native.Status of the project's own port, when this
// build includes it (set by the generated file).
var portStatus func() map[string]map[string]interface{}
var nativePresent bool

type corpus struct {
	fn    string
	cases [][]interface{} // decoded arguments (pristine)
	mut   []int
}

type runner struct {
	out     *bufio.Writer
	corpora map[string]*corpus
	cases   map[string][]json.RawMessage
	natives map[string]*bn.Kernel
}

// ------------------------------------------------------------------ values

func num(v interface{}) (json.Number, bool) {
	switch x := v.(type) {
	case json.Number:
		return x, true
	case map[string]interface{}:
		if s, ok := x["i"].(string); ok && len(x) == 1 {
			return json.Number(s), true
		}
	}
	return "", false
}

func decInt(v interface{}, bits int) (int64, error) {
	n, ok := num(v)
	if !ok {
		return 0, fmt.Errorf("not an integer: %v", v)
	}
	i, err := strconv.ParseInt(string(n), 10, bits)
	if err != nil {
		return 0, fmt.Errorf("integer out of range for int%d: %s", bits, n)
	}
	return i, nil
}

func decFloat(v interface{}) (float64, error) {
	switch x := v.(type) {
	case map[string]interface{}:
		if s, ok := x["f"].(string); ok {
			b, err := strconv.ParseUint(s, 16, 64)
			return math.Float64frombits(b), err
		}
	case json.Number:
		return x.Float64()
	}
	return 0, fmt.Errorf("not a float: %v", v)
}

func decBytes(v interface{}) ([]byte, error) {
	switch x := v.(type) {
	case nil:
		return nil, nil
	case string:
		return []byte(x), nil
	case map[string]interface{}:
		if s, ok := x["b"].(string); ok {
			return hex.DecodeString(s)
		}
	case []interface{}:
		out := make([]byte, len(x))
		for i, e := range x {
			n, err := decInt(e, 64)
			if err != nil || n < 0 || n > 255 {
				return nil, fmt.Errorf("not a byte: %v", e)
			}
			out[i] = byte(n)
		}
		return out, nil
	}
	return nil, fmt.Errorf("not bytes: %v", v)
}

func decList(v interface{}) ([]interface{}, error) {
	if v == nil {
		return nil, nil
	}
	if l, ok := v.([]interface{}); ok {
		return l, nil
	}
	if m, ok := v.(map[string]interface{}); ok {
		if l, ok := m["t"].([]interface{}); ok {
			return l, nil
		}
	}
	return nil, fmt.Errorf("not a list: %v", v)
}

// decode converts a runner value to a fresh Go value of Go type t.
func decode(t string, v interface{}) (interface{}, error) {
	switch t {
	case "int":
		i, err := decInt(v, 64)
		return int(i), err
	case "int64":
		return decInt(v, 64)
	case "int32":
		i, err := decInt(v, 32)
		return int32(i), err
	case "float64":
		return decFloat(v)
	case "bool":
		b, ok := v.(bool)
		if !ok {
			return nil, fmt.Errorf("not a bool: %v", v)
		}
		return b, nil
	case "string":
		b, err := decBytes(v)
		return string(b), err
	case "[]byte", "[]uint8":
		return decBytes(v)
	}
	l, err := decList(v)
	if err != nil {
		return nil, err
	}
	switch t {
	case "[]float64":
		out := make([]float64, len(l))
		for i, e := range l {
			if out[i], err = decFloat(e); err != nil {
				return nil, err
			}
		}
		if l == nil {
			out = nil
		}
		return out, nil
	case "[]int", "[]int64", "[]int32":
		bits := 64
		if t == "[]int32" {
			bits = 32
		}
		ints := make([]int64, len(l))
		for i, e := range l {
			if ints[i], err = decInt(e, bits); err != nil {
				return nil, err
			}
		}
		switch t {
		case "[]int":
			out := make([]int, len(l))
			for i, x := range ints {
				out[i] = int(x)
			}
			if l == nil {
				out = nil
			}
			return out, nil
		case "[]int64":
			if l == nil {
				ints = nil
			}
			return ints, nil
		default:
			out := make([]int32, len(l))
			for i, x := range ints {
				out[i] = int32(x)
			}
			if l == nil {
				out = nil
			}
			return out, nil
		}
	}
	return nil, fmt.Errorf("unsupported type %s", t)
}

func encInt(i int64) interface{} {
	if i >= -(1<<53) && i <= 1<<53 {
		return i
	}
	return map[string]string{"i": strconv.FormatInt(i, 10)}
}

func encFloat(f float64) interface{} {
	return map[string]string{"f": fmt.Sprintf("%016x", math.Float64bits(f))}
}

// encode converts a Go value to a runner value.
func encode(v interface{}) interface{} {
	switch x := v.(type) {
	case nil:
		return nil
	case int:
		return encInt(int64(x))
	case int64:
		return encInt(x)
	case int32:
		return encInt(int64(x))
	case float64:
		return encFloat(x)
	case bool:
		return x
	case string:
		return map[string]string{"b": hex.EncodeToString([]byte(x))}
	case []byte:
		return map[string]string{"b": hex.EncodeToString(x)}
	case []float64:
		out := make([]interface{}, len(x))
		for i, e := range x {
			out[i] = encFloat(e)
		}
		return out
	case []int:
		out := make([]interface{}, len(x))
		for i, e := range x {
			out[i] = encInt(int64(e))
		}
		return out
	case []int64:
		out := make([]interface{}, len(x))
		for i, e := range x {
			out[i] = encInt(e)
		}
		return out
	case []int32:
		out := make([]interface{}, len(x))
		for i, e := range x {
			out[i] = encInt(int64(e))
		}
		return out
	}
	return map[string]string{"r": fmt.Sprint(v), "ty": fmt.Sprintf("%T", v)}
}

// clone copies a slice argument (a case is run many times).
func clone(v interface{}) interface{} {
	switch x := v.(type) {
	case []float64:
		if x == nil {
			return x
		}
		return append([]float64{}, x...)
	case []int:
		if x == nil {
			return x
		}
		return append([]int{}, x...)
	case []int64:
		if x == nil {
			return x
		}
		return append([]int64{}, x...)
	case []int32:
		if x == nil {
			return x
		}
		return append([]int32{}, x...)
	case []byte:
		if x == nil {
			return x
		}
		return append([]byte{}, x...)
	}
	return v
}

// ------------------------------------------------------------------ calls

type outcome struct {
	Ret      interface{}   `json:"ret"`
	Mut      []interface{} `json:"mut"`
	Error    interface{}   `json:"error"`
	Fallback bool          `json:"fallback"`
}

func errorName(r interface{}) string {
	if e, ok := r.(runtime.Error); ok {
		msg := e.Error()
		// "runtime error: index out of range [3] with length 3" -> its kind, not its numbers
		for _, k := range []string{"index out of range", "slice bounds out of range", "integer divide by zero",
			"invalid memory address", "makeslice", "integer overflow"} {
			if strings.Contains(msg, k) {
				return "runtime error: " + k
			}
		}
		return fmt.Sprintf("%T", r)
	}
	return fmt.Sprintf("panic(%T)", r)
}

// invoke runs f(args) (or the native kernel first), recovering a panic.
func invoke(s *fnSpec, k *bn.Kernel, args []interface{}) (rec outcome) {
	defer func() {
		if r := recover(); r != nil {
			rec.Ret = nil
			rec.Error = errorName(r)
		}
	}()
	if k != nil {
		if s.native == nil {
			panic(errors.New("bfa: no native call for this function"))
		}
		if r, ok := s.native(k, args); ok {
			rec.Ret = encode(r)
			return rec
		}
		rec.Fallback = true
	}
	rec.Ret = encode(s.call(args))
	return rec
}

func (r *runner) spec(fn string) (*fnSpec, error) {
	s := registry[fn]
	if s == nil {
		return nil, fmt.Errorf("unknown function %s (the runner was built without it)", fn)
	}
	return s, nil
}

func (r *runner) impl(p map[string]interface{}) (*bn.Kernel, error) {
	imp, _ := p["impl"].(map[string]interface{})
	kind, _ := imp["kind"].(string)
	switch kind {
	case "", "reference", "current":
		return nil, nil
	case "native":
		lib, _ := imp["lib"].(string)
		ext, _ := imp["ext"].(string)
		key := lib + "\x00" + ext
		if k := r.natives[key]; k != nil {
			return k, nil
		}
		k, err := bn.LoadLibrary(lib, ext)
		if err != nil {
			return nil, err
		}
		r.natives[key] = k
		return k, nil
	}
	return nil, fmt.Errorf("unknown implementation %q", kind)
}

func decodeCase(s *fnSpec, raw []interface{}) ([]interface{}, error) {
	if len(raw) != len(s.types) {
		return nil, fmt.Errorf("%d arguments for %d parameters", len(raw), len(s.types))
	}
	out := make([]interface{}, len(raw))
	for i, t := range s.types {
		v, err := decode(t, raw[i])
		if err != nil {
			return nil, err
		}
		out[i] = v
	}
	return out, nil
}

// ------------------------------------------------------------------ methods

func (r *runner) loadCorpus(p map[string]interface{}) (interface{}, error) {
	fn, _ := p["function"].(string)
	s, err := r.spec(fn)
	if err != nil {
		return nil, err
	}
	c := &corpus{fn: fn}
	types, _ := p["types"].([]interface{})
	for i, t := range types {
		if ts, _ := t.(string); strings.HasPrefix(ts, "mut_") {
			c.mut = append(c.mut, i)
		}
	}
	cases, _ := p["cases"].([]interface{})
	for _, cs := range cases {
		raw, _ := cs.([]interface{})
		args, err := decodeCase(s, raw)
		if err != nil {
			return nil, err
		}
		c.cases = append(c.cases, args)
	}
	id, _ := p["id"].(string)
	r.corpora[id] = c
	return map[string]interface{}{"cases": len(c.cases)}, nil
}

func fresh(args []interface{}) []interface{} {
	out := make([]interface{}, len(args))
	for i, a := range args {
		out[i] = clone(a)
	}
	return out
}

func (r *runner) execute(id int64, p map[string]interface{}) (interface{}, error) {
	cid, _ := p["id"].(string)
	c := r.corpora[cid]
	if c == nil {
		return nil, fmt.Errorf("no corpus %s", cid)
	}
	s, err := r.spec(c.fn)
	if err != nil {
		return nil, err
	}
	k, err := r.impl(p)
	if err != nil {
		return nil, err
	}
	start := 0
	if n, ok := num(p["start"]); ok {
		v, _ := n.Int64()
		start = int(v)
	}
	for i := start; i < len(c.cases); i++ {
		args := fresh(c.cases[i])
		rec := invoke(s, k, args)
		rec.Mut = []interface{}{}
		for _, m := range c.mut {
			rec.Mut = append(rec.Mut, encode(args[m]))
		}
		r.item(id, rec)
	}
	return map[string]interface{}{}, nil
}

var sink interface{}

func (r *runner) bench(p map[string]interface{}) (interface{}, error) {
	cid, _ := p["id"].(string)
	c := r.corpora[cid]
	if c == nil {
		return nil, fmt.Errorf("no corpus %s", cid)
	}
	s, err := r.spec(c.fn)
	if err != nil {
		return nil, err
	}
	k, err := r.impl(p)
	if err != nil {
		return nil, err
	}
	inner := 1
	if n, ok := num(p["inner"]); ok {
		v, _ := n.Int64()
		inner = int(v)
	}
	run := func(args []interface{}) {
		defer func() { recover() }()
		if k != nil && s.native != nil {
			if v, ok := s.native(k, args); ok {
				sink = v
				return
			}
		}
		sink = s.call(args)
	}
	runtime.GC()
	old := debug.SetGCPercent(-1)
	defer debug.SetGCPercent(old)
	var total time.Duration
	if len(c.mut) == 0 {
		t0 := time.Now()
		for j := 0; j < inner; j++ {
			for _, a := range c.cases {
				run(a)
			}
		}
		total = time.Since(t0)
	} else {
		for j := 0; j < inner; j++ {
			for _, a := range c.cases {
				args := fresh(a)
				t0 := time.Now()
				run(args)
				total += time.Since(t0)
			}
		}
	}
	return map[string]interface{}{"ns": total.Nanoseconds()}, nil
}

func (r *runner) runCases(id int64, p map[string]interface{}) (interface{}, error) {
	fn, _ := p["function"].(string)
	s, err := r.spec(fn)
	if err != nil {
		return nil, err
	}
	if _, err := r.impl(p); err != nil {
		return nil, err
	}
	cid, _ := p["id"].(string)
	cases, ok := r.cases[cid]
	if !ok {
		return nil, fmt.Errorf("no cases %s", cid)
	}
	start, end := 0, len(cases)
	if n, ok := num(p["start"]); ok {
		v, _ := n.Int64()
		start = int(v)
	}
	if n, ok := num(p["end"]); ok {
		v, _ := n.Int64()
		if int(v) < end {
			end = int(v)
		}
	}
	for i := start; i < end; i++ {
		var raw []interface{}
		d := json.NewDecoder(strings.NewReader(string(cases[i])))
		d.UseNumber()
		var rec outcome
		var args []interface{}
		if err := d.Decode(&raw); err == nil {
			args, err = decodeCase(s, raw)
			if err != nil {
				rec.Error = "bfa: " + err.Error()
			}
		}
		if args != nil {
			rec = invoke(s, nil, args)
			rec.Mut = []interface{}{}
			for _, a := range args {
				rec.Mut = append(rec.Mut, encode(a))
			}
		}
		if rec.Mut == nil {
			rec.Mut = []interface{}{}
		}
		r.item(id, rec)
	}
	st := r.nativeStatus()
	var native interface{}
	if ks, ok := st["kernels"].(map[string]map[string]interface{}); ok {
		if v, ok := ks[fn]; ok {
			native = v
		}
	}
	return map[string]interface{}{"native": native}, nil
}

func (r *runner) nativeStatus() map[string]interface{} {
	if !nativePresent {
		return map[string]interface{}{"present": false, "imported": false,
			"kernels": map[string]map[string]interface{}{}}
	}
	return map[string]interface{}{"present": true, "imported": portStatus != nil,
		"kernels": portStatus()}
}

// ------------------------------------------------------------------ serve

func (r *runner) item(id int64, v interface{}) {
	r.write(map[string]interface{}{"id": id, "item": v})
}

func (r *runner) write(v interface{}) {
	b, err := json.Marshal(v)
	if err != nil {
		b, _ = json.Marshal(map[string]interface{}{"id": nil, "error": err.Error()})
	}
	r.out.Write(b)
	r.out.WriteByte('\n')
	r.out.Flush()
}

func (r *runner) dispatch(id int64, method string, p map[string]interface{}) (res interface{}, err error) {
	defer func() {
		if x := recover(); x != nil {
			err = fmt.Errorf("%s: %v", errorName(x), x)
		}
	}()
	switch method {
	case "hello":
		arch, _ := bn.Machine()
		return map[string]interface{}{"runtime": "go", "version": strings.TrimPrefix(runtime.Version(), "go"),
			"arch": arch, "fuses": bn.Fuses()}, nil
	case "load_corpus":
		return r.loadCorpus(p)
	case "drop":
		cid, _ := p["id"].(string)
		delete(r.corpora, cid)
		delete(r.cases, cid)
		return map[string]interface{}{}, nil
	case "execute":
		return r.execute(id, p)
	case "bench":
		return r.bench(p)
	case "load_cases":
		cid, _ := p["id"].(string)
		raw, _ := p["cases"].([]interface{})
		var cs []json.RawMessage
		for _, c := range raw {
			b, _ := json.Marshal(c)
			cs = append(cs, b)
		}
		r.cases[cid] = cs
		return map[string]interface{}{"cases": len(cs)}, nil
	case "run_cases":
		return r.runCases(id, p)
	case "native_status":
		return r.nativeStatus(), nil
	}
	return nil, errors.New("unknown method " + method)
}

func main() {
	fds := strings.Split(os.Getenv("BFA_RUNNER_FDS"), ",")
	if len(fds) != 2 {
		fmt.Fprintln(os.Stderr, "bfa go runner: BFA_RUNNER_FDS not set")
		os.Exit(2)
	}
	in, _ := strconv.Atoi(fds[0])
	outFd, _ := strconv.Atoi(fds[1])
	r := &runner{out: bufio.NewWriter(os.NewFile(uintptr(outFd), "bfa-out")), corpora: map[string]*corpus{},
		cases: map[string][]json.RawMessage{}, natives: map[string]*bn.Kernel{}}
	sc := bufio.NewReader(os.NewFile(uintptr(in), "bfa-in"))
	for {
		line, err := sc.ReadBytes('\n')
		if len(strings.TrimSpace(string(line))) > 0 {
			var req struct {
				ID     int64                  `json:"id"`
				Method string                 `json:"method"`
				Params map[string]interface{} `json:"params"`
			}
			d := json.NewDecoder(strings.NewReader(string(line)))
			d.UseNumber()
			if e := d.Decode(&req); e != nil {
				r.write(map[string]interface{}{"id": nil, "error": e.Error()})
			} else {
				res, e := r.dispatch(req.ID, req.Method, req.Params)
				if e != nil {
					r.write(map[string]interface{}{"id": req.ID, "error": e.Error()})
				} else {
					r.write(map[string]interface{}{"id": req.ID, "result": res})
				}
			}
		}
		if err != nil {
			return
		}
	}
}
