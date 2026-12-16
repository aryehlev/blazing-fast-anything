"""Generate the CPython boundary glue for a BFA kernel.

The glue is a tiny extension module (METH_FASTCALL, no ctypes) that:

1. checks every argument's *exact* type (list / int / float / bool / bytes);
2. converts arguments to ABI buffers at C speed, declining anything that does
   not fit (e.g. an int beyond int64);
3. enforces the developer-declared input domain (ranges, lengths, NaN/inf),
   so the native path only ever sees inputs inside the verified envelope;
4. re-checks the module constants and builtin names the kernel relies on;
5. calls the kernel and converts the result back;
6. otherwise — or when the kernel returns BFA_FALLBACK — calls the original
   Python function with the untouched arguments (vectorcall, kwargs preserved).

Mutable sequences are copied in and written back only on BFA_OK, so fallback
is transactional.
"""

import math
import sys
import sysconfig

ELEM = {
    "bigint": ("int64_t", "PyLong_CheckExact", "int"),
    "f64": ("double", "PyFloat_CheckExact", "float"),
    "u8": ("uint8_t", None, "bytes"),
}


def build_flags():
    inc = sysconfig.get_paths()["include"]
    ldflags = ["-undefined", "dynamic_lookup"] if sys.platform == "darwin" else []
    return {"cflags": [f"-I{inc}"], "ldflags": ldflags}


def _const_check(i, name, value):
    if isinstance(value, dict) and "float" in value:
        typ = "PyFloat_Type"
    elif type(value) is bool:
        typ = "PyBool_Type"
    else:
        typ = "PyLong_Type"
    return (
        f'    {{ PyObject* v = PyDict_GetItemString(g_globals, "{name}");\n'
        f"      if (v == NULL || !Py_IS_TYPE(v, &{typ})) return 0;\n"
        f"      if (v != g_consts[{i}]) {{ int eq = PyObject_RichCompareBool(v, g_consts[{i}], Py_EQ);"
        f" if (eq != 1) {{ PyErr_Clear(); return 0; }} }} }}\n"
    )


INT64_MIN, INT64_MAX = -(1 << 63), (1 << 63) - 1


def _int_lit(v):
    return "(-INT64_C(9223372036854775807) - 1)" if v == INT64_MIN else f"INT64_C({v})"


def _float_lit(v):
    return float(v).hex()


def _scalar_guard(var, d, is_float, indent="    "):
    """C statements that jump to fb_free when `var` is outside domain `d`."""
    out = []
    if not d:
        return out
    lo, hi = d.get("min"), d.get("max")
    if is_float:
        if lo is not None and math.isfinite(float(lo)):
            out.append(f"{indent}if (!({var} >= {_float_lit(lo)})) goto fb_free;")
        if hi is not None and math.isfinite(float(hi)):
            out.append(f"{indent}if (!({var} <= {_float_lit(hi)})) goto fb_free;")
        if d.get("allow_nan") is False:
            out.append(f"{indent}if ({var} != {var}) goto fb_free;")
        if d.get("allow_inf") is False:
            out.append(f"{indent}if (isinf({var})) goto fb_free;")
    else:
        if lo is not None:
            lo = math.ceil(lo)
            if lo > INT64_MAX:
                out.append(f"{indent}goto fb_free;")
            elif lo > INT64_MIN:
                out.append(f"{indent}if ((int64_t){var} < {_int_lit(lo)}) goto fb_free;")
        if hi is not None:
            hi = math.floor(hi)
            if hi < INT64_MIN:
                out.append(f"{indent}goto fb_free;")
            elif hi < INT64_MAX:
                out.append(f"{indent}if ((int64_t){var} > {_int_lit(hi)}) goto fb_free;")
    return out


def _len_guard(n, d):
    out = []
    if d and d.get("min_len") is not None:
        out.append(f"    if ({n} < (Py_ssize_t){int(d['min_len'])}) goto fb_free;")
    if d and d.get("max_len") is not None:
        out.append(f"    if ({n} > (Py_ssize_t){int(d['max_len'])}) goto fb_free;")
    return out


def generate(contract, ext_name):
    params = contract["params"]
    ret = contract["returns"]
    sym = contract["symbol"]
    adapter = contract.get("adapter") or {}
    consts = adapter.get("consts", {})
    builtins_used = adapter.get("builtins", [])
    domain = contract.get("domain") or {}
    n = len(params)

    L = []
    w = L.append
    w("/* BFA CPython boundary glue (generated). */")
    w("#define PY_SSIZE_T_CLEAN")
    w("#include <Python.h>")
    w('#include "bfa_kernel.h"')
    w("#include <string.h>")
    w("#include <math.h>")
    w("static PyObject* g_original = NULL;")
    w("static PyObject* g_globals = NULL;")
    const_names = sorted(consts)
    w(f"static PyObject* g_consts[{max(1, len(const_names))}];")
    w("static unsigned long long g_calls = 0, g_fallbacks = 0;")
    w("")
    w("static int guards_ok(void) {")
    w("    if (g_globals == NULL) return 0;")
    for i, name in enumerate(const_names):
        L.append(_const_check(i, name, consts[name]))
    for b in builtins_used:
        w(f'    if (PyDict_GetItemString(g_globals, "{b}") != NULL) return 0; /* builtin shadowed */')
    w("    return 1;")
    w("}")
    w("")
    w("static PyObject* fallback(PyObject* const* args, Py_ssize_t nargs, PyObject* kwnames) {")
    w("    g_fallbacks++;")
    w("    if (g_original == NULL) { PyErr_SetString(PyExc_RuntimeError, \"BFA kernel not bound\"); return NULL; }")
    w("    return PyObject_Vectorcall(g_original, args, nargs, kwnames);")
    w("}")
    w("")
    w("static PyObject* call(PyObject* self, PyObject* const* args, Py_ssize_t nargs, PyObject* kwnames) {")
    w("    (void)self;")
    w("    g_calls++;")
    w(f"    if (kwnames != NULL || nargs != {n} || !guards_ok()) return fallback(args, nargs, kwnames);")
    call_args = []
    frees = []
    writeback = []
    for i, p in enumerate(params):
        t = p["type"]
        if t == "mut_slice<u8>":
            w(f"    uint8_t* a{i} = NULL;")
            frees.append(f"PyMem_Free(a{i});")
        elif t.startswith(("slice<", "mut_slice<")) and t != "slice<u8>":
            ctype = ELEM[t[t.index("<") + 1:-1]][0]
            w(f"    {ctype} st{i}[64]; {ctype}* a{i} = NULL;")
            frees.append(f"if (a{i} != st{i}) PyMem_Free(a{i});")
    for i, p in enumerate(params):
        t = p["type"]
        c = f"a{i}"
        d = domain.get(p["name"])
        w(f"    PyObject* o{i} = args[{i}];")
        if t == "bigint":
            w(f"    if (!PyLong_CheckExact(o{i})) goto fb_free;")
            w(f"    int ovf{i} = 0; long long {c} = PyLong_AsLongLongAndOverflow(o{i}, &ovf{i});")
            w(f"    if (ovf{i}) goto fb_free;")
            w(f"    if ({c} == -1 && PyErr_Occurred()) {{ PyErr_Clear(); goto fb_free; }}")
            L.extend(_scalar_guard(c, d, False))
            call_args.append(f"(int64_t){c}")
        elif t == "f64":
            w(f"    if (!PyFloat_CheckExact(o{i})) goto fb_free;")
            w(f"    double {c} = PyFloat_AS_DOUBLE(o{i});")
            L.extend(_scalar_guard(c, d, True))
            call_args.append(c)
        elif t == "bool":
            w(f"    if (!PyBool_Check(o{i})) goto fb_free;")
            w(f"    bool {c} = (o{i} == Py_True);")
            call_args.append(c)
        elif t == "slice<u8>":
            w(f"    if (!PyBytes_CheckExact(o{i})) goto fb_free;")
            w(f"    Py_ssize_t n{i} = PyBytes_GET_SIZE(o{i});")
            L.extend(_len_guard(f"n{i}", d))
            w(f"    const uint8_t* {c} = n{i} ? (const uint8_t*)PyBytes_AS_STRING(o{i}) : NULL;")
            g = _scalar_guard(f"{c}[k]", d, False, "        ")
            if g:
                w(f"    for (Py_ssize_t k = 0; k < n{i}; k++) {{")
                L.extend(g)
                w("    }")
            call_args += [c, f"(size_t)n{i}"]
        elif t == "mut_slice<u8>":
            w(f"    if (!PyByteArray_CheckExact(o{i})) goto fb_free;")
            w(f"    Py_ssize_t n{i} = PyByteArray_GET_SIZE(o{i});")
            L.extend(_len_guard(f"n{i}", d))
            w(f"    if (n{i}) {{ {c} = (uint8_t*)PyMem_Malloc((size_t)n{i}); if (!{c}) goto nomem; "
              f"memcpy({c}, PyByteArray_AS_STRING(o{i}), (size_t)n{i}); }}")
            g = _scalar_guard(f"{c}[k]", d, False, "        ")
            if g:
                w(f"    for (Py_ssize_t k = 0; k < n{i}; k++) {{")
                L.extend(g)
                w("    }")
            writeback.append(f"    if (n{i}) memcpy(PyByteArray_AS_STRING(o{i}), {c}, (size_t)n{i});")
            call_args += [c, f"(size_t)n{i}"]
        elif t.startswith(("slice<", "mut_slice<")):
            elem = t[t.index("<") + 1:-1]
            ctype, check, _ = ELEM[elem]
            mut = t.startswith("mut")
            w(f"    if (!PyList_CheckExact(o{i})) goto fb_free;")
            w(f"    Py_ssize_t n{i} = PyList_GET_SIZE(o{i});")
            L.extend(_len_guard(f"n{i}", d))
            w(f"    if (n{i}) {{ {c} = n{i} <= 64 ? st{i} : ({ctype}*)PyMem_Malloc((size_t)n{i} * sizeof({ctype})); "
              f"if (!{c}) goto nomem; }}")
            w(f"    for (Py_ssize_t k = 0; k < n{i}; k++) {{")
            w(f"        PyObject* it = PyList_GET_ITEM(o{i}, k);")
            w(f"        if (!{check}(it)) goto fb_free;")
            if elem == "bigint":
                w("        int ov = 0; long long v = PyLong_AsLongLongAndOverflow(it, &ov);")
                w("        if (ov || (v == -1 && PyErr_Occurred())) { PyErr_Clear(); goto fb_free; }")
                w(f"        {c}[k] = (int64_t)v;")
            else:
                w(f"        {c}[k] = PyFloat_AS_DOUBLE(it);")
            L.extend(_scalar_guard(f"{c}[k]", d, elem == "f64", "        "))
            w("    }")
            call_args += [c, f"(size_t)n{i}"]
            if mut:
                conv = "PyLong_FromLongLong((long long)" if elem == "bigint" else "PyFloat_FromDouble("
                writeback.append(
                    f"    for (Py_ssize_t k = 0; k < n{i}; k++) {{ PyObject* v = {conv}{c}[k]); "
                    f"if (!v) goto error_free; PyList_SetItem(o{i}, k, v); }}"
                )
        else:
            raise ValueError(f"unsupported parameter type {t}")
    index = {p["name"]: i for i, p in enumerate(params)}
    for group in contract.get("equal_len") or []:
        idx = [index[g] for g in group if g in index]
        for j in idx[1:]:
            w(f"    if (n{idx[0]} != n{j}) goto fb_free; /* developer: equal lengths */")
    if ret != "void":
        ctype = {"bigint": "int64_t", "f64": "double", "bool": "bool", "i64": "int64_t"}[ret]
        w(f"    {ctype} out = 0;")
        call_args.append("&out")
    w(f"    int32_t st = {sym}({', '.join(call_args)});")
    w("    if (st != BFA_OK) goto fb_free;")
    L.extend(writeback)
    w("    PyObject* result;")
    if ret == "void":
        w("    result = Py_NewRef(Py_None);")
    elif ret == "f64":
        w("    result = PyFloat_FromDouble(out);")
    elif ret == "bool":
        w("    result = PyBool_FromLong(out);")
    else:
        w("    result = PyLong_FromLongLong((long long)out);")
    for f in frees:
        w(f"    {f}")
    w("    return result;")
    if writeback:
        w("error_free:")
        for f in frees:
            w(f"    {f}")
        w("    return NULL;")
    w("fb_free:")
    for f in frees:
        w(f"    {f}")
    w("    goto fb;")
    w("nomem:")
    for f in frees:
        w(f"    {f}")
    w("    return PyErr_NoMemory();")
    w("fb:")
    w("    return fallback(args, nargs, kwnames);")
    w("}")
    w("")
    w("static PyObject* bind(PyObject* self, PyObject* args) {")
    w("    (void)self; PyObject *orig, *globals;")
    w('    if (!PyArg_ParseTuple(args, "OO!", &orig, &PyDict_Type, &globals)) return NULL;')
    w("    Py_XSETREF(g_original, Py_NewRef(orig));")
    w("    Py_XSETREF(g_globals, Py_NewRef(globals));")
    for i, name in enumerate(const_names):
        w(f'    {{ PyObject* v = PyDict_GetItemString(globals, "{name}");')
        w(f'      if (!v) {{ PyErr_SetString(PyExc_RuntimeError, "BFA: module constant {name} missing"); return NULL; }}')
        w(f"      Py_XSETREF(g_consts[{i}], Py_NewRef(v)); }}")
    w("    Py_RETURN_NONE;")
    w("}")
    w("")
    w("static PyObject* stats(PyObject* self, PyObject* unused) {")
    w("    (void)self; (void)unused;")
    w('    return Py_BuildValue("(KK)", g_calls, g_fallbacks);')
    w("}")
    w("")
    w("static PyMethodDef methods[] = {")
    w(f'    {{"call", (PyCFunction)(void(*)(void))call, METH_FASTCALL | METH_KEYWORDS, '
      f'"Native BFA kernel for {contract["function"]} (falls back to the original)."}},')
    w('    {"bind", bind, METH_VARARGS, "bind(original, module_globals)"},')
    w('    {"stats", stats, METH_NOARGS, "(calls, fallbacks)"},')
    w("    {NULL, NULL, 0, NULL}")
    w("};")
    w(f'static struct PyModuleDef moddef = {{PyModuleDef_HEAD_INIT, "{ext_name}", NULL, -1, methods}};')
    w(f"PyMODINIT_FUNC PyInit_{ext_name}(void) {{ return PyModule_Create(&moddef); }}")
    return "\n".join(L) + "\n"
