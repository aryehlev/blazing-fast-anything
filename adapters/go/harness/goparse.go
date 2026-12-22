//go:build ignore

// BFA Go parser: the functions of a Go module as typed syntax trees (JSON).
//
// Run in the project root by BFA's Go adapter (bfa_adapter.py), built from
// this one file with the standard library only:
//
//	bfa-goparse <root>
//
// It asks the go command for the packages of the module (`go list -export
// -deps ./...`), parses every package of the main module with go/parser and
// type-checks it with go/types, importing dependencies from the export data
// the go command produced, so every expression carries its exact type and,
// for constants, its exact value. The output is one JSON object:
//
//	{"module": path, "modroot": dir, "goversion": "1.22", "packages": [
//	   {"path", "name", "dir", "errors": [...], "funcs": [
//	      {"name", "file", "line", "end_line", "recv", "generic",
//	       "params": [{"name", "type", "id"}], "results": [{"name", "type", "id"}],
//	       "body": <statement list>}]}]}
//
// Nodes are {"k": "<go/ast type>", "l": line, ...}; expressions add "t" (the
// type, as types.TypeString writes it, with package paths) and, when
// constant, "c": {"kind": "int"|"float"|"bool", "v": exact value; floats as
// the float64 the compiler would use, in hex}. Identifiers add "obj":
// {"kind": var|const|func|builtin|pkg|type|nil|label, "id": a unique key for
// variables, "global": true for package-level ones}. Anything the
// front-end does not know comes out with its kind only, and the front-end
// declines it.
package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"go/ast"
	"go/constant"
	"go/importer"
	"go/parser"
	"go/token"
	"go/types"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"sort"
	"strconv"
	"strings"
)

type listPkg struct {
	ImportPath string
	Dir        string
	Name       string
	GoFiles    []string
	Export     string
	Standard   bool
	Module     *struct {
		Path      string
		Main      bool
		Dir       string
		GoVersion string
	}
	Error *struct{ Err string }
}

type node = map[string]interface{}

type conv struct {
	fset *token.FileSet
	info *types.Info
	pkg  *types.Package
	root string
}

func main() {
	root := "."
	if len(os.Args) > 1 {
		root = os.Args[1]
	}
	root, _ = filepath.Abs(root)
	out, err := run(root)
	if err != nil {
		fmt.Fprintln(os.Stderr, "bfa-goparse:", err)
		os.Exit(1)
	}
	enc := json.NewEncoder(os.Stdout)
	if err := enc.Encode(out); err != nil {
		fmt.Fprintln(os.Stderr, "bfa-goparse:", err)
		os.Exit(1)
	}
}

func run(root string) (node, error) {
	cmd := exec.Command("go", "list", "-e", "-export", "-deps", "-json=ImportPath,Dir,Name,GoFiles,Export,Standard,Module,Error", "./...")
	cmd.Dir = root
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	raw, err := cmd.Output()
	if err != nil && len(raw) == 0 {
		return nil, fmt.Errorf("go list: %v: %s", err, stderr.String())
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	exports := map[string]string{}
	var mine []listPkg
	modPath, modRoot, goVersion := "", "", ""
	for dec.More() {
		var p listPkg
		if err := dec.Decode(&p); err != nil {
			return nil, err
		}
		if p.Export != "" {
			exports[p.ImportPath] = p.Export
		}
		if !p.Standard && p.Module != nil && p.Module.Main {
			mine = append(mine, p)
			modPath, modRoot, goVersion = p.Module.Path, p.Module.Dir, p.Module.GoVersion
		}
	}
	fset := token.NewFileSet()
	imp := importer.ForCompiler(fset, "gc", func(path string) (io.ReadCloser, error) {
		f, ok := exports[path]
		if !ok {
			return nil, fmt.Errorf("no export data for %s", path)
		}
		return os.Open(f)
	})
	var pkgs []node
	sort.Slice(mine, func(i, j int) bool { return mine[i].ImportPath < mine[j].ImportPath })
	for _, p := range mine {
		pkgs = append(pkgs, onePackage(fset, imp, p, root, goVersion))
	}
	return node{"module": modPath, "modroot": modRoot, "goversion": goVersion, "packages": pkgs,
		"goarch": runtime.GOARCH, "goos": runtime.GOOS}, nil
}

func onePackage(fset *token.FileSet, imp types.Importer, p listPkg, root, goVersion string) node {
	out := node{"path": p.ImportPath, "name": p.Name, "dir": rel(root, p.Dir)}
	var errs []string
	if p.Error != nil {
		errs = append(errs, p.Error.Err)
	}
	var files []*ast.File
	var names []string
	for _, name := range p.GoFiles {
		path := filepath.Join(p.Dir, name)
		names = append(names, rel(root, path))
		src, err := os.ReadFile(path)
		if err != nil {
			errs = append(errs, err.Error())
			continue
		}
		f, err := parser.ParseFile(fset, path, blankHooks(src), parser.ParseComments)
		if err != nil {
			errs = append(errs, err.Error())
			continue
		}
		files = append(files, f)
	}
	info := &types.Info{
		Types:      map[ast.Expr]types.TypeAndValue{},
		Defs:       map[*ast.Ident]types.Object{},
		Uses:       map[*ast.Ident]types.Object{},
		Implicits:  map[ast.Node]types.Object{},
		Selections: map[*ast.SelectorExpr]*types.Selection{},
	}
	cfg := types.Config{Importer: imp, Error: func(err error) { errs = append(errs, err.Error()) },
		Sizes: types.SizesFor("gc", runtime.GOARCH)}
	if goVersion != "" {
		cfg.GoVersion = "go" + goVersion
	}
	tp, _ := cfg.Check(p.ImportPath, fset, files, info)
	c := &conv{fset: fset, info: info, pkg: tp, root: root}
	var funcs []node
	for _, f := range files {
		for _, d := range f.Decls {
			fd, ok := d.(*ast.FuncDecl)
			if !ok || fd.Body == nil {
				continue
			}
			funcs = append(funcs, c.fn(fd))
		}
	}
	if len(errs) > 8 {
		errs = errs[:8]
	}
	out["errors"] = errs
	out["files"] = names
	out["funcs"] = funcs
	return out
}

// blankHooks turns the bfa:native blocks of a ported file to spaces: the file
// as it was, with everything else in its place.
func blankHooks(src []byte) []byte {
	for at := 0; ; {
		i := bytes.Index(src[at:], []byte("--- bfa:native"))
		if i < 0 {
			return src
		}
		from := bytes.LastIndexByte(src[:at+i], '\n') + 1
		j := bytes.Index(src[at+i:], []byte("--- end bfa:native ---"))
		if j < 0 {
			return src
		}
		to := at + i + j
		for to < len(src) && src[to] != '\n' {
			to++
		}
		for k := from; k < to; k++ {
			if src[k] != '\n' && src[k] != '\r' {
				src[k] = ' '
			}
		}
		at = to
	}
}

func rel(root, path string) string {
	r, err := filepath.Rel(root, path)
	if err != nil {
		return path
	}
	return filepath.ToSlash(r)
}

func (c *conv) line(n ast.Node) int { return c.fset.Position(n.Pos()).Line }

func (c *conv) typ(t types.Type) string {
	if t == nil {
		return ""
	}
	return types.TypeString(t, nil)
}

func (c *conv) fields(fl *ast.FieldList) []node {
	var out []node
	if fl == nil {
		return out
	}
	for _, f := range fl.List {
		t := c.typ(c.info.Types[f.Type].Type)
		if len(f.Names) == 0 {
			out = append(out, node{"name": "", "type": t})
		}
		for _, n := range f.Names {
			out = append(out, node{"name": n.Name, "type": t, "id": c.objID(c.info.Defs[n])})
		}
	}
	return out
}

func (c *conv) fn(fd *ast.FuncDecl) node {
	pos := c.fset.Position(fd.Pos())
	start := pos.Line
	if fd.Doc != nil {
		start = c.fset.Position(fd.Doc.Pos()).Line
	}
	return node{
		"name":       fd.Name.Name,
		"file":       rel(c.root, pos.Filename),
		"line":       pos.Line,
		"doc_line":   start,
		"end_line":   c.fset.Position(fd.End()).Line,
		"body_line":  c.fset.Position(fd.Body.Lbrace).Line,
		"recv":       receiver(fd),
		"generic":    fd.Type.TypeParams != nil,
		"params":     c.fields(fd.Type.Params),
		"results":    c.fields(fd.Type.Results),
		"body":       c.stmts(fd.Body.List),
		"lbrace_col": c.fset.Position(fd.Body.Lbrace).Column,
	}
}

// receiver is the name of a method's type, or empty for a function.
func receiver(fd *ast.FuncDecl) string {
	if fd.Recv == nil || len(fd.Recv.List) == 0 {
		return ""
	}
	t := fd.Recv.List[0].Type
	for {
		switch x := t.(type) {
		case *ast.StarExpr:
			t = x.X
		case *ast.ParenExpr:
			t = x.X
		case *ast.IndexExpr:
			t = x.X
		case *ast.IndexListExpr:
			t = x.X
		case *ast.Ident:
			return x.Name
		default:
			return "?"
		}
	}
}

func (c *conv) objID(o types.Object) string {
	if o == nil {
		return ""
	}
	p := c.fset.Position(o.Pos())
	return fmt.Sprintf("%s:%d:%d:%s", filepath.Base(p.Filename), p.Line, p.Column, o.Name())
}

func (c *conv) stmts(list []ast.Stmt) []node {
	out := []node{}
	for _, s := range list {
		out = append(out, c.stmt(s))
	}
	return out
}

func (c *conv) exprs(list []ast.Expr) []node {
	out := []node{}
	for _, e := range list {
		out = append(out, c.expr(e))
	}
	return out
}

func kind(n ast.Node) string {
	return strings.TrimPrefix(fmt.Sprintf("%T", n), "*ast.")
}

func (c *conv) stmt(s ast.Stmt) node {
	if s == nil {
		return nil
	}
	n := node{"k": kind(s), "l": c.line(s)}
	switch s := s.(type) {
	case *ast.AssignStmt:
		n["lhs"], n["rhs"], n["tok"] = c.exprs(s.Lhs), c.exprs(s.Rhs), s.Tok.String()
	case *ast.IncDecStmt:
		n["x"], n["tok"] = c.expr(s.X), s.Tok.String()
	case *ast.ExprStmt:
		n["x"] = c.expr(s.X)
	case *ast.ReturnStmt:
		n["results"] = c.exprs(s.Results)
	case *ast.BlockStmt:
		n["list"] = c.stmts(s.List)
	case *ast.IfStmt:
		n["init"], n["cond"], n["body"] = c.stmt(s.Init), c.expr(s.Cond), c.stmts(s.Body.List)
		if s.Else != nil {
			n["else"] = c.stmt(s.Else)
		}
	case *ast.ForStmt:
		n["init"], n["post"], n["body"] = c.stmt(s.Init), c.stmt(s.Post), c.stmts(s.Body.List)
		if s.Cond != nil {
			n["cond"] = c.expr(s.Cond)
		}
	case *ast.RangeStmt:
		n["tok"], n["x"], n["body"] = s.Tok.String(), c.expr(s.X), c.stmts(s.Body.List)
		if s.Key != nil {
			n["key"] = c.expr(s.Key)
		}
		if s.Value != nil {
			n["value"] = c.expr(s.Value)
		}
	case *ast.DeclStmt:
		gd, ok := s.Decl.(*ast.GenDecl)
		if !ok {
			break
		}
		n["tok"] = gd.Tok.String()
		var specs []node
		for _, sp := range gd.Specs {
			vs, ok := sp.(*ast.ValueSpec)
			if !ok {
				specs = append(specs, node{"k": kind(sp)})
				continue
			}
			var names []node
			for _, id := range vs.Names {
				o := c.info.Defs[id]
				nm := node{"name": id.Name, "id": c.objID(o)}
				if o != nil {
					nm["type"] = c.typ(o.Type())
				}
				names = append(names, nm)
			}
			specs = append(specs, node{"k": "ValueSpec", "names": names, "values": c.exprs(vs.Values)})
		}
		n["specs"] = specs
	case *ast.BranchStmt:
		n["tok"] = s.Tok.String()
		if s.Label != nil {
			n["label"] = s.Label.Name
		}
	case *ast.SwitchStmt:
		n["init"] = c.stmt(s.Init)
		if s.Tag != nil {
			n["tag"] = c.expr(s.Tag)
		}
		var clauses []node
		for _, cc := range s.Body.List {
			cl := cc.(*ast.CaseClause)
			clauses = append(clauses, node{"l": c.line(cl), "list": c.exprs(cl.List), "body": c.stmts(cl.Body),
				"default": cl.List == nil})
		}
		n["clauses"] = clauses
	case *ast.LabeledStmt:
		n["label"], n["stmt"] = s.Label.Name, c.stmt(s.Stmt)
	}
	return n
}

func (c *conv) expr(e ast.Expr) node {
	if e == nil {
		return nil
	}
	n := node{"k": kind(e), "l": c.line(e)}
	if tv, ok := c.info.Types[e]; ok {
		n["t"] = c.typ(tv.Type)
		if tv.Value != nil {
			n["c"] = constVal(tv.Value, tv.Type)
		}
		if tv.IsType() {
			n["istype"] = true
		}
	}
	switch e := e.(type) {
	case *ast.Ident:
		n["name"] = e.Name
		o := c.info.Uses[e]
		if o == nil {
			o = c.info.Defs[e]
		}
		n["obj"] = c.obj(o)
	case *ast.BasicLit:
		n["lit"] = e.Value
	case *ast.ParenExpr:
		n["x"] = c.expr(e.X)
	case *ast.BinaryExpr:
		n["op"], n["x"], n["y"] = e.Op.String(), c.expr(e.X), c.expr(e.Y)
	case *ast.UnaryExpr:
		n["op"], n["x"] = e.Op.String(), c.expr(e.X)
	case *ast.IndexExpr:
		n["x"], n["index"] = c.expr(e.X), c.expr(e.Index)
	case *ast.SliceExpr:
		n["x"] = c.expr(e.X)
	case *ast.CallExpr:
		n["fun"], n["args"] = c.expr(e.Fun), c.exprs(e.Args)
		n["ellipsis"] = e.Ellipsis.IsValid()
	case *ast.SelectorExpr:
		n["x"], n["sel"] = c.expr(e.X), e.Sel.Name
		if id, ok := e.X.(*ast.Ident); ok {
			if pn, ok := c.info.Uses[id].(*types.PkgName); ok {
				n["pkg"] = pn.Imported().Path()
				n["obj"] = c.obj(c.info.Uses[e.Sel])
			}
		}
	case *ast.StarExpr:
		n["x"] = c.expr(e.X)
	}
	return n
}

func (c *conv) obj(o types.Object) node {
	if o == nil {
		return node{"kind": "none"}
	}
	n := node{"name": o.Name()}
	switch o := o.(type) {
	case *types.Var:
		n["kind"] = "var"
		n["id"] = c.objID(o)
		n["type"] = c.typ(o.Type())
		n["global"] = o.Parent() != nil && o.Parent() == o.Pkg().Scope()
		if o.Pkg() != nil && o.Pkg() != c.pkg {
			n["global"] = true
		}
	case *types.Const:
		n["kind"] = "const"
		n["global"] = o.Pkg() != nil && o.Parent() == o.Pkg().Scope()
		n["c"] = constVal(o.Val(), o.Type())
	case *types.Func:
		n["kind"] = "func"
		if o.Pkg() != nil {
			n["pkg"] = o.Pkg().Path()
		}
	case *types.Builtin:
		n["kind"] = "builtin"
	case *types.PkgName:
		n["kind"] = "pkg"
		n["pkg"] = o.Imported().Path()
	case *types.TypeName:
		n["kind"] = "type"
		n["type"] = c.typ(o.Type())
	case *types.Nil:
		n["kind"] = "nil"
	case *types.Label:
		n["kind"] = "label"
	default:
		n["kind"] = "other"
	}
	return n
}

// constVal: the value as the compiler would use it at type t.
func constVal(v constant.Value, t types.Type) node {
	switch v.Kind() {
	case constant.Bool:
		return node{"kind": "bool", "v": constant.BoolVal(v)}
	case constant.Int, constant.Float:
		basic, _ := t.Underlying().(*types.Basic)
		if basic != nil && basic.Info()&types.IsFloat != 0 {
			f, _ := constant.Float64Val(v)
			return node{"kind": "float", "v": strconv.FormatFloat(f, 'x', -1, 64)}
		}
		if v.Kind() == constant.Int {
			return node{"kind": "int", "v": v.ExactString()}
		}
		f, _ := constant.Float64Val(v)
		return node{"kind": "float", "v": strconv.FormatFloat(f, 'x', -1, 64)}
	case constant.String:
		return node{"kind": "string"}
	}
	return node{"kind": "other"}
}
