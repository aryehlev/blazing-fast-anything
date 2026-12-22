package bfa_runner;

import com.sun.source.tree.*;
import com.sun.source.util.JavacTask;
import com.sun.source.util.SourcePositions;
import com.sun.source.util.TreePath;
import com.sun.source.util.Trees;

import javax.lang.model.element.Element;
import javax.lang.model.element.ElementKind;
import javax.lang.model.element.ExecutableElement;
import javax.lang.model.element.Modifier;
import javax.lang.model.element.TypeElement;
import javax.lang.model.element.VariableElement;
import javax.lang.model.type.TypeMirror;
import javax.lang.model.util.Elements;
import javax.tools.Diagnostic;
import javax.tools.DiagnosticCollector;
import javax.tools.JavaCompiler;
import javax.tools.JavaFileObject;
import javax.tools.SimpleJavaFileObject;
import javax.tools.StandardJavaFileManager;
import javax.tools.ToolProvider;
import java.io.File;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * The front half of the Java front-end: javac parses and attributes the
 * project's sources (com.sun.source, the compiler's public tree API) and
 * this writes every class and method as JSON, with the type of every
 * expression, constant values and source positions. bfa_java_front.py
 * translates a method from this JSON to the annotated Python BFA lowers.
 */
final class Front {
    private final Trees trees;
    private final Elements elements;
    private final SourcePositions pos;
    private CompilationUnitTree cu;
    private String text;

    private Front(JavacTask task) {
        trees = Trees.instance(task);
        elements = task.getElements();
        pos = trees.getSourcePositions();
    }

    /** {"files": [{"file", "package", "classes"}...], "errors": [...]} for the given files (relative to root). */
    static Map<String, Object> parse(String root, List<String> files, List<String> classpath, String text) throws Exception {
        JavaCompiler javac = ToolProvider.getSystemJavaCompiler();
        if (javac == null) {
            throw new IllegalStateException("no Java compiler in this runtime (a JDK is needed, not a JRE)");
        }
        DiagnosticCollector<JavaFileObject> diags = new DiagnosticCollector<>();
        StandardJavaFileManager fm = javac.getStandardFileManager(diags, null, StandardCharsets.UTF_8);
        List<JavaFileObject> units = new ArrayList<>();
        Map<String, String> rel = new LinkedHashMap<>();
        if (text != null) {
            String name = files.get(0);
            units.add(new SimpleJavaFileObject(URI.create("string:///" + name.replace('\\', '/')), JavaFileObject.Kind.SOURCE) {
                @Override
                public CharSequence getCharContent(boolean ignore) {
                    return text;
                }
            });
            rel.put(units.get(0).toUri().toString(), name);
        } else {
            for (String f : files) {
                File abs = new File(root, f);
                String src = Files.readString(abs.toPath());
                if (src.contains("--- bfa:native")) {
                    String plain = blankHooks(src);
                    units.add(new SimpleJavaFileObject(abs.toURI(), JavaFileObject.Kind.SOURCE) {
                        @Override
                        public CharSequence getCharContent(boolean ignore) {
                            return plain;
                        }
                    });
                    rel.put(abs.toURI().toString(), f);
                    continue;
                }
                for (JavaFileObject o : fm.getJavaFileObjects(abs)) {
                    units.add(o);
                    rel.put(o.toUri().toString(), f);
                }
            }
        }
        List<String> opts = new ArrayList<>(List.of("-proc:none", "-implicit:none", "-Xlint:none", "-encoding", "UTF-8"));
        if (!classpath.isEmpty()) {
            opts.add("-classpath");
            opts.add(String.join(File.pathSeparator, classpath));
        }
        JavacTask task = (JavacTask) javac.getTask(null, fm, diags, opts, null, units);
        Iterable<? extends CompilationUnitTree> parsed = task.parse();
        if (text == null) {
            task.analyze();
        }
        Front fr = new Front(task);
        List<Object> out = new ArrayList<>();
        for (CompilationUnitTree unit : parsed) {
            fr.cu = unit;
            fr.text = unit.getSourceFile().getCharContent(true).toString();
            Map<String, Object> m = new LinkedHashMap<>();
            m.put("file", rel.get(unit.getSourceFile().toUri().toString()));
            m.put("package", unit.getPackageName() == null ? "" : unit.getPackageName().toString());
            List<Object> classes = new ArrayList<>();
            for (Tree t : unit.getTypeDecls()) {
                if (t instanceof ClassTree) {
                    classes.add(fr.cls(new TreePath(new TreePath(unit), t), true));
                }
            }
            m.put("classes", classes);
            out.add(m);
        }
        List<Object> errors = new ArrayList<>();
        for (Diagnostic<? extends JavaFileObject> d : diags.getDiagnostics()) {
            if (d.getKind() == Diagnostic.Kind.ERROR) {
                String src = d.getSource() == null ? "?" : rel.getOrDefault(d.getSource().toUri().toString(), "?");
                errors.add(src + ":" + d.getLineNumber() + ": " + d.getMessage(null));
            }
        }
        return Json.map("files", out, "errors", errors);
    }

    /** The bfa:native blocks of a ported file turned to spaces: the file as it was, the rest in its place. */
    static String blankHooks(String src) {
        Matcher m = Pattern.compile("(?ms)^[^\\n]*--- bfa:native.*?--- end bfa:native ---[^\\n]*").matcher(src);
        return m.replaceAll(r -> Matcher.quoteReplacement(r.group().replaceAll("[^\\r\\n]", " ")));
    }

    private long line(long p) {
        return p < 0 ? 0 : cu.getLineMap().getLineNumber(p);
    }

    private String indentOf(long p) {
        int start = (int) p;
        while (start > 0 && text.charAt(start - 1) != '\n') {
            start--;
        }
        int k = start;
        while (k < text.length() && (text.charAt(k) == ' ' || text.charAt(k) == '\t')) {
            k++;
        }
        return text.substring(start, k);
    }

    /** Only whitespace or a line comment after position p on its line. */
    private boolean restOfLineEmpty(long p) {
        int k = (int) p;
        while (k < text.length() && text.charAt(k) != '\n') {
            char c = text.charAt(k);
            if (c == '/' && k + 1 < text.length() && text.charAt(k + 1) == '/') {
                return true;
            }
            if (c != ' ' && c != '\t' && c != '\r') {
                return false;
            }
            k++;
        }
        return true;
    }

    /** Only whitespace before position p on its line. */
    private boolean lineStartsAt(long p) {
        int k = (int) p - 1;
        while (k >= 0 && text.charAt(k) != '\n') {
            if (text.charAt(k) != ' ' && text.charAt(k) != '\t') {
                return false;
            }
            k--;
        }
        return true;
    }

    private String typeName(TypeMirror t) {
        return t == null ? "?" : t.toString();
    }

    private String outer = "";

    private Map<String, Object> cls(TreePath path, boolean topLevel) {
        ClassTree c = (ClassTree) path.getLeaf();
        Map<String, Object> m = new LinkedHashMap<>();
        Element el = trees.getElement(path);
        m.put("name", c.getSimpleName().toString());
        String simple = c.getSimpleName().toString();
        String fallback;   // without attribution (parsing text alone): package, then $-separated nesting
        if (topLevel) {
            ExpressionTree pk = cu.getPackageName();
            fallback = pk == null ? simple : pk + "." + simple;
        } else {
            fallback = outer + "$" + simple;
        }
        String binary = el instanceof TypeElement ? elements.getBinaryName((TypeElement) el).toString() : fallback;
        m.put("binary", binary);
        m.put("kind", c.getKind().toString());
        m.put("static", topLevel || c.getModifiers().getFlags().contains(Modifier.STATIC)
                || c.getKind() != Tree.Kind.CLASS);
        long start = pos.getStartPosition(cu, c);
        long end = pos.getEndPosition(cu, c);
        m.put("line", line(start));
        m.put("indent", indentOf(start));
        // the closing brace is the last character of the declaration
        long close = end - 1;
        m.put("close_line", line(close));
        m.put("close_ok", close >= 0 && close < text.length() && text.charAt((int) close) == '}' && lineStartsAt(close));
        List<Object> members = new ArrayList<>();
        Map<String, Object> consts = new LinkedHashMap<>();
        List<Object> methods = new ArrayList<>();
        List<Object> nested = new ArrayList<>();
        for (Tree t : c.getMembers()) {
            TreePath p = new TreePath(path, t);
            if (t instanceof MethodTree) {
                MethodTree mt = (MethodTree) t;
                members.add(mt.getName().toString());
                if (mt.getBody() != null && !mt.getName().contentEquals("<init>")) {
                    methods.add(method(p));
                }
            } else if (t instanceof VariableTree) {
                VariableTree v = (VariableTree) t;
                members.add(v.getName().toString());
                Element ve = trees.getElement(p);
                if (ve instanceof VariableElement && ((VariableElement) ve).getConstantValue() != null) {
                    consts.put(v.getName().toString(), constant(((VariableElement) ve).getConstantValue()));
                }
            } else if (t instanceof ClassTree) {
                members.add(((ClassTree) t).getSimpleName().toString());
                String saved = outer;
                outer = binary;
                nested.add(cls(p, false));
                outer = saved;
            }
        }
        m.put("members", members);
        m.put("consts", consts);
        m.put("methods", methods);
        m.put("classes", nested);
        return m;
    }

    static Map<String, Object> constant(Object v) {
        if (v instanceof Integer) {
            return Json.map("t", "int", "v", ((Integer) v).longValue());
        }
        if (v instanceof Long) {
            return Json.map("t", "long", "v", v);
        }
        if (v instanceof Short) {
            return Json.map("t", "short", "v", ((Short) v).longValue());
        }
        if (v instanceof Byte) {
            return Json.map("t", "byte", "v", ((Byte) v).longValue());
        }
        if (v instanceof Character) {
            return Json.map("t", "char", "v", (long) (Character) v);
        }
        if (v instanceof Boolean) {
            return Json.map("t", "boolean", "v", v);
        }
        if (v instanceof Double) {
            return Json.map("t", "double", "v", String.format("%016x", Double.doubleToRawLongBits((Double) v)));
        }
        if (v instanceof Float) {
            return Json.map("t", "float", "v", String.format("%08x", Float.floatToRawIntBits((Float) v)));
        }
        return Json.map("t", "java.lang.String", "v", String.valueOf(v));
    }

    private Map<String, Object> method(TreePath path) {
        MethodTree mt = (MethodTree) path.getLeaf();
        Map<String, Object> m = new LinkedHashMap<>();
        m.put("name", mt.getName().toString());
        long start = pos.getStartPosition(cu, mt);
        long end = pos.getEndPosition(cu, mt);
        long nameLine = line(start);
        m.put("start_line", line(start));
        m.put("end_line", line(end - 1));
        m.put("indent", indentOf(start));
        BlockTree body = mt.getBody();
        long open = pos.getStartPosition(cu, body);
        m.put("body_line", line(open));
        m.put("body_eol", text.charAt((int) open) == '{' && restOfLineEmpty(open + 1));
        m.put("body_offset", open + 1);
        // the line of the name: after annotations and modifiers
        long mods = pos.getEndPosition(cu, mt.getModifiers());
        if (mods > 0) {
            nameLine = line(mods);
        }
        m.put("line", nameLine);
        List<Object> flags = new ArrayList<>();
        for (Modifier f : mt.getModifiers().getFlags()) {
            flags.add(f.toString());
        }
        m.put("mods", flags);
        m.put("annotations", mt.getModifiers().getAnnotations().size());
        m.put("tparams", mt.getTypeParameters().size());
        List<Object> params = new ArrayList<>();
        for (VariableTree v : mt.getParameters()) {
            Element e = trees.getElement(new TreePath(path, v));
            params.add(Json.map("name", v.getName().toString(),
                    "t", e != null ? typeName(e.asType()) : v.getType().toString(),
                    "final", v.getModifiers().getFlags().contains(Modifier.FINAL)));
        }
        m.put("params", params);
        Element me = trees.getElement(path);
        m.put("ret", me instanceof ExecutableElement ? typeName(((ExecutableElement) me).getReturnType())
                : String.valueOf(mt.getReturnType()));
        m.put("varargs", me instanceof ExecutableElement && ((ExecutableElement) me).isVarArgs());
        m.put("body", node(new TreePath(path, body)));
        return m;
    }

    private List<Object> nodes(TreePath parent, List<? extends Tree> ts) {
        List<Object> out = new ArrayList<>();
        if (ts != null) {
            for (Tree t : ts) {
                out.add(node(new TreePath(parent, t)));
            }
        }
        return out;
    }

    private Object child(TreePath parent, Tree t) {
        return t == null ? null : node(new TreePath(parent, t));
    }

    private Map<String, Object> node(TreePath path) {
        Tree t = path.getLeaf();
        Map<String, Object> m = new LinkedHashMap<>();
        Tree.Kind k = t.getKind();
        m.put("k", k.toString());
        m.put("l", line(pos.getStartPosition(cu, t)));
        if (t instanceof ExpressionTree) {
            TypeMirror ty = trees.getTypeMirror(path);
            if (ty != null) {
                m.put("t", typeName(ty));
            }
        }
        switch (k) {
            case BLOCK:
                m.put("s", nodes(path, ((BlockTree) t).getStatements()));
                m.put("static", ((BlockTree) t).isStatic());
                break;
            case VARIABLE: {
                VariableTree v = (VariableTree) t;
                Element e = trees.getElement(path);
                m.put("name", v.getName().toString());
                m.put("t", e != null ? typeName(e.asType()) : v.getType().toString());
                m.put("init", child(path, v.getInitializer()));
                break;
            }
            case EXPRESSION_STATEMENT:
                m.put("e", child(path, ((ExpressionStatementTree) t).getExpression()));
                break;
            case IF: {
                IfTree x = (IfTree) t;
                m.put("c", child(path, x.getCondition()));
                m.put("then", child(path, x.getThenStatement()));
                m.put("else", child(path, x.getElseStatement()));
                break;
            }
            case WHILE_LOOP:
                m.put("c", child(path, ((WhileLoopTree) t).getCondition()));
                m.put("body", child(path, ((WhileLoopTree) t).getStatement()));
                break;
            case DO_WHILE_LOOP:
                m.put("c", child(path, ((DoWhileLoopTree) t).getCondition()));
                m.put("body", child(path, ((DoWhileLoopTree) t).getStatement()));
                break;
            case FOR_LOOP: {
                ForLoopTree x = (ForLoopTree) t;
                m.put("init", nodes(path, x.getInitializer()));
                m.put("c", child(path, x.getCondition()));
                m.put("update", nodes(path, x.getUpdate()));
                m.put("body", child(path, x.getStatement()));
                break;
            }
            case ENHANCED_FOR_LOOP: {
                EnhancedForLoopTree x = (EnhancedForLoopTree) t;
                m.put("var", child(path, x.getVariable()));
                m.put("e", child(path, x.getExpression()));
                m.put("body", child(path, x.getStatement()));
                break;
            }
            case RETURN:
                m.put("e", child(path, ((ReturnTree) t).getExpression()));
                break;
            case BREAK:
                m.put("label", ((BreakTree) t).getLabel() == null ? null : ((BreakTree) t).getLabel().toString());
                break;
            case CONTINUE:
                m.put("label", ((ContinueTree) t).getLabel() == null ? null : ((ContinueTree) t).getLabel().toString());
                break;
            case THROW:
                m.put("e", child(path, ((ThrowTree) t).getExpression()));
                break;
            case PARENTHESIZED:
                m.put("e", child(path, ((ParenthesizedTree) t).getExpression()));
                break;
            case ASSIGNMENT:
                m.put("var", child(path, ((AssignmentTree) t).getVariable()));
                m.put("e", child(path, ((AssignmentTree) t).getExpression()));
                break;
            case CONDITIONAL_EXPRESSION: {
                ConditionalExpressionTree x = (ConditionalExpressionTree) t;
                m.put("c", child(path, x.getCondition()));
                m.put("a", child(path, x.getTrueExpression()));
                m.put("b", child(path, x.getFalseExpression()));
                break;
            }
            case TYPE_CAST:
                m.put("type", typeName(trees.getTypeMirror(new TreePath(path, ((TypeCastTree) t).getType()))));
                m.put("e", child(path, ((TypeCastTree) t).getExpression()));
                break;
            case ARRAY_ACCESS:
                m.put("e", child(path, ((ArrayAccessTree) t).getExpression()));
                m.put("i", child(path, ((ArrayAccessTree) t).getIndex()));
                break;
            case IDENTIFIER:
                m.put("name", ((IdentifierTree) t).getName().toString());
                symbol(path, m);
                break;
            case MEMBER_SELECT:
                m.put("name", ((MemberSelectTree) t).getIdentifier().toString());
                m.put("e", child(path, ((MemberSelectTree) t).getExpression()));
                symbol(path, m);
                break;
            case METHOD_INVOCATION: {
                MethodInvocationTree x = (MethodInvocationTree) t;
                TreePath sel = new TreePath(path, x.getMethodSelect());
                m.put("m", child(path, x.getMethodSelect()));
                Element e = trees.getElement(sel);
                if (e instanceof ExecutableElement) {
                    ExecutableElement ee = (ExecutableElement) e;
                    m.put("owner", ee.getEnclosingElement() instanceof TypeElement
                            ? elements.getBinaryName((TypeElement) ee.getEnclosingElement()).toString() : "?");
                    m.put("name", ee.getSimpleName().toString());
                    m.put("static", ee.getModifiers().contains(Modifier.STATIC));
                    List<Object> ps = new ArrayList<>();
                    for (VariableElement p : ee.getParameters()) {
                        ps.add(typeName(p.asType()));
                    }
                    m.put("sig", ps);
                }
                m.put("args", nodes(path, x.getArguments()));
                break;
            }
            case INT_LITERAL:
            case LONG_LITERAL:
                m.put("v", ((Number) ((LiteralTree) t).getValue()).longValue());
                break;
            case DOUBLE_LITERAL:
                m.put("v", String.format("%016x", Double.doubleToRawLongBits((Double) ((LiteralTree) t).getValue())));
                break;
            case FLOAT_LITERAL:
                m.put("v", String.format("%08x", Float.floatToRawIntBits((Float) ((LiteralTree) t).getValue())));
                break;
            case BOOLEAN_LITERAL:
                m.put("v", ((LiteralTree) t).getValue());
                break;
            case CHAR_LITERAL:
                m.put("v", (long) (Character) ((LiteralTree) t).getValue());
                break;
            case STRING_LITERAL:
                m.put("v", ((LiteralTree) t).getValue());
                break;
            case LABELED_STATEMENT:
                m.put("label", ((LabeledStatementTree) t).getLabel().toString());
                m.put("body", child(path, ((LabeledStatementTree) t).getStatement()));
                break;
            default:
                if (t instanceof BinaryTree) {
                    m.put("a", child(path, ((BinaryTree) t).getLeftOperand()));
                    m.put("b", child(path, ((BinaryTree) t).getRightOperand()));
                } else if (t instanceof CompoundAssignmentTree) {
                    m.put("var", child(path, ((CompoundAssignmentTree) t).getVariable()));
                    m.put("e", child(path, ((CompoundAssignmentTree) t).getExpression()));
                } else if (t instanceof UnaryTree) {
                    m.put("e", child(path, ((UnaryTree) t).getExpression()));
                }
                // anything else: the kind alone; the front-end declines it
        }
        return m;
    }

    /** What an identifier or member select names. */
    private void symbol(TreePath path, Map<String, Object> m) {
        Element e = trees.getElement(path);
        if (e == null) {
            m.put("sym", "?");
            return;
        }
        ElementKind ek = e.getKind();
        m.put("sym", ek.toString());
        if (ek == ElementKind.FIELD || ek == ElementKind.ENUM_CONSTANT) {
            Element owner = e.getEnclosingElement();
            m.put("owner", owner instanceof TypeElement ? elements.getBinaryName((TypeElement) owner).toString() : "?");
            m.put("static", e.getModifiers().contains(Modifier.STATIC));
            m.put("final", e.getModifiers().contains(Modifier.FINAL));
            Object cv = e instanceof VariableElement ? ((VariableElement) e).getConstantValue() : null;
            if (cv != null) {
                m.put("const", constant(cv));
            }
        } else if (ek.isClass() || ek.isInterface()) {
            m.put("owner", e instanceof TypeElement ? elements.getBinaryName((TypeElement) e).toString() : "?");
        }
    }
}
