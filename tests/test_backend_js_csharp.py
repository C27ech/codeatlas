"""C# and JavaScript recovery, diagnostics and guard evidence contracts.

These tests only use small synthetic sources.  Expected facts are derived from
the source text (positions, guard polarity, statements around a bad region),
never from a corpus or from another parser run.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from codeatlas.frontends import parse_source
from codeatlas.pipeline import build_snapshot


def site_list(program, category=None, function=None):
    found = []
    for key, info in program.extra["syntax"].items():
        if function is not None and key != function:
            continue
        for site in info["sites"]:
            if category is None or site["category"] == category:
                found.append(site)
    return found


def calls(program, function=None):
    return [site.get("callee_expr") for site in site_list(program, "call", function)]


def detail_tuples(site):
    return [(item["text"], item["taken"], item["line"])
            for item in site["guard_details"]]


def byte_col(text, line, token):
    data = text.encode("utf8").split(b"\n")[line - 1]
    if isinstance(token, str):
        token = token.encode("utf8")
    return data.index(token) + 1


def assert_partial_diagnostics(test, program, path):
    test.assertEqual(program.extra["syntax_state"], "partial")
    gaps = program.extra["syntax_gaps"]
    test.assertTrue(gaps)
    test.assertEqual(len(program.diagnostics), len(gaps))
    for gap, diag in zip(gaps, program.diagnostics):
        test.assertEqual(gap["stage"], "parse")
        test.assertEqual(gap["code"], "syntax_error")
        test.assertEqual(gap["path"], path)
        test.assertIsInstance(gap["message"], str)
        test.assertTrue(gap["message"])
        test.assertTrue(gap["line"] <= gap["end_line"])
        test.assertIn("col", gap)
        test.assertEqual(diag["severity"], "warning")
        test.assertEqual(diag["code"], "syntax-recovered")
        test.assertEqual(diag["path"], path)
        test.assertEqual(diag["line"], gap["line"])
        test.assertEqual(diag["end_line"], gap["end_line"])
        test.assertEqual(diag["stage"], gap["stage"])
        test.assertEqual(diag["message"], gap["message"])
        test.assertIs(diag["recoverable"], True)


class RecoveryTests(unittest.TestCase):
    def test_javascript_recovers_functions_before_and_after_bad_statement(self):
        text = "function before(){ a(); }\nconst invalid = ;\nfunction after(){ b(); }"
        program = parse_source(text, "a.js")
        assert_partial_diagnostics(self, program, "a.js")
        self.assertEqual(list(program.functions), ["before", "after"])
        gap, = program.extra["syntax_gaps"]
        self.assertEqual((gap["line"], gap["col"], gap["end_line"], gap["end_col"]),
                         (2, 17, 2, 18))
        self.assertEqual(calls(program, "before"), ["a"])
        self.assertEqual(calls(program, "after"), ["b"])
        # Nothing is fabricated from the broken statement.
        self.assertEqual(len(site_list(program)), 2)
        self.assertEqual([site["category"] for site in site_list(program)],
                         ["call", "call"])
        data = text.encode("utf8")
        before = site_list(program, "call", "before")[0]
        after = site_list(program, "call", "after")[0]
        for line, token, site in ((1, b"a()", before), (3, b"b()", after)):
            self.assertEqual(site["line"], line)
            self.assertEqual(site["col"], byte_col(text, line, token))
            self.assertEqual(site["span"]["start_line"], line)
            start, end = site["span"]["start_offset"], site["span"]["end_offset"]
            self.assertEqual(data[start:end], token)
        # The swallowed `function after` keeps its own name, span and scope.
        after_fn = program.functions["after"]
        self.assertEqual((after_fn.span.start_line, after_fn.span.start_col), (3, 1))
        self.assertEqual(data[after_fn.span.start_offset:after_fn.span.end_offset],
                         b"function after(){ b(); }")
        # extra stays JSON-serializable for syntax_cache.
        encoded = json.dumps(program.extra, ensure_ascii=False)
        restored = json.loads(encoded)
        self.assertEqual(restored["syntax_state"], "partial")
        self.assertEqual(restored["syntax_gaps"], program.extra["syntax_gaps"])

    def test_javascript_recovers_operations_around_broken_statements(self):
        text = "function f(){ a(); foo(;); b(); }"
        program = parse_source(text, "a.js")
        assert_partial_diagnostics(self, program, "a.js")
        gap, = program.extra["syntax_gaps"]
        self.assertEqual((gap["line"], gap["col"]), (1, byte_col(text, 1, b";)")))
        self.assertEqual(calls(program, "f"), ["a", "b"])
        self.assertEqual(len(site_list(program, "call")), 2)

        text2 = "function g(){ a(); const x = 1 + ; b(); }"
        program2 = parse_source(text2, "b.js")
        assert_partial_diagnostics(self, program2, "b.js")
        gap2, = program2.extra["syntax_gaps"]
        self.assertEqual((gap2["line"], gap2["col"]), (1, byte_col(text2, 1, b"+ ;")))
        self.assertEqual(calls(program2, "g"), ["a", "b"])
        # A broken variable initializer creates no assignment statement.
        self.assertEqual(len(site_list(program2)), 2)
        self.assertEqual(len(program2.functions["g"].body), 2)
        self.assertEqual([stmt.tag for stmt in program2.functions["g"].body],
                         ["expr", "expr"])

    def test_javascript_recovers_module_statements_and_commonjs(self):
        text = ("import { q } from \"./m.mjs\";\n"
                "const invalid = ;\n"
                "export function g(){ return q(); }\n")
        program = parse_source(text, "m.mjs")
        assert_partial_diagnostics(self, program, "m.mjs")
        self.assertIn({"kind": "import", "module": "./m.mjs", "name": "q", "alias": "q"},
                      program.imports)
        self.assertEqual(program.extra["exports"], {"g": "g"})
        self.assertEqual(calls(program, "g"), ["q"])
        gap, = program.extra["syntax_gaps"]
        self.assertEqual((gap["line"], gap["col"], gap["end_line"], gap["end_col"]),
                         (2, 15, 2, 16))

        text2 = ("function a(){ x(); }\n"
                 "const invalid = ;\n"
                 "module.exports = { a };\n"
                 "function b(){ y(); }\n")
        program2 = parse_source(text2, "c.cjs")
        assert_partial_diagnostics(self, program2, "c.cjs")
        self.assertEqual([key for key in program2.functions if key != "<module>"],
                         ["a", "b"])
        self.assertEqual(program2.extra["exports"], {"a": "a"})
        self.assertEqual(calls(program2, "a"), ["x"])
        self.assertEqual(calls(program2, "b"), ["y"])
        writes = site_list(program2, "write", "<module>")
        self.assertEqual([(site["display"], site["line"], site["col"]) for site in writes],
                         [("module.exports", 3, 1)])

        # A swallowed standalone call is promoted to the module scope too.
        text3 = ("function before(){ x(); }\n"
                 "const invalid = ;\n"
                 "foo();\n"
                 "function after(){ y(); }\n")
        program3 = parse_source(text3, "d.js")
        assert_partial_diagnostics(self, program3, "d.js")
        self.assertEqual(calls(program3, "before"), ["x"])
        self.assertEqual(calls(program3, "after"), ["y"])
        self.assertEqual(calls(program3, "<module>"), ["foo"])
        self.assertEqual([site["line"] for site in site_list(program3, "call", "<module>")],
                         [3])

    def test_javascript_recovers_inside_function_and_top_level_expression(self):
        text = ("function outer(){ const bad = ;\n"
                "  function inner(){ z(); } return inner(); }\n")
        program = parse_source(text, "nested.js")
        assert_partial_diagnostics(self, program, "nested.js")
        self.assertEqual(list(program.functions), ["outer", "outer.inner"])
        self.assertEqual(calls(program, "outer"), ["inner"])
        self.assertEqual(calls(program, "outer.inner"), ["z"])
        self.assertEqual(byte_col(text, 1, b"const bad"), 19)

        text2 = ("function good(){ x(); }\n"
                 "const invalid = ;\n"
                 "/* comment */ class Box { make(){ y(); } }\n")
        program2 = parse_source(text2, "cls.js")
        assert_partial_diagnostics(self, program2, "cls.js")
        self.assertIn("Box", program2.types)
        self.assertIn("Box.make", program2.functions)
        self.assertEqual(calls(program2, "Box.make"), ["y"])

    def test_csharp_recovers_members_and_drops_operations_in_error_span(self):
        text = "class C { void Before(){ A(); } void Bad(){ int x = ; } void After(){ B(); } }"
        program = parse_source(text, "a.cs")
        assert_partial_diagnostics(self, program, "a.cs")
        gap, = program.extra["syntax_gaps"]
        self.assertEqual((gap["line"], gap["col"], gap["end_line"], gap["end_col"]),
                         (1, byte_col(text, 1, b"= ;"), 1, byte_col(text, 1, b"= ;") + 1))
        self.assertEqual(list(program.functions),
                         ["C.Before", "C.Bad", "C.After"])
        self.assertEqual(calls(program, "C.Before"), ["A"])
        self.assertEqual(calls(program, "C.Bad"), [])
        self.assertEqual(calls(program, "C.After"), ["B"])
        self.assertEqual(program.functions["C.Bad"].body, [])
        self.assertEqual(len(site_list(program)), 2)

        text2 = "class C { void F(){ a(); foo(;); b(); } }"
        program2 = parse_source(text2, "b.cs")
        assert_partial_diagnostics(self, program2, "b.cs")
        gap2, = program2.extra["syntax_gaps"]
        self.assertEqual(gap2["line"], 1)
        self.assertEqual(gap2["col"], byte_col(text2, 1, b"foo(;)") + 4)
        self.assertEqual(calls(program2, "C.F"), ["a", "b"])
        self.assertEqual(len(site_list(program2, "call")), 2)

        text3 = "class C { int x = ; void G(){ Y(); } }"
        program3 = parse_source(text3, "c.cs")
        assert_partial_diagnostics(self, program3, "c.cs")
        self.assertEqual(calls(program3, "C.G"), ["Y"])
        self.assertEqual([field.name for field in program3.types["C"].fields], ["x"])

    def test_csharp_recovers_100_functions_with_one_local_bad_body(self):
        lines = ["class Big {"]
        for index in range(100):
            if index == 49:
                body = "int invalid = ;"
            elif index == 0:
                body = 'var s = "fake(;)"; G0();'
            else:
                body = f"G{index}();"
            lines.append(f"    // function fake{index}() {{ ignored(); }}")
            lines.append(f"    void F{index}(){{ {body} }}")
        lines.append("}")
        text = "\n".join(lines)
        program = parse_source(text, "big.cs")
        assert_partial_diagnostics(self, program, "big.cs")
        self.assertEqual(list(program.functions), [f"Big.F{i}" for i in range(100)])
        self.assertEqual(program.functions["Big.F49"].body, [])
        self.assertEqual(calls(program, "Big.F49"), [])
        found = calls(program)
        self.assertEqual(len(found), 99)
        self.assertEqual(set(found), {f"G{i}" for i in range(100) if i != 49})
        gap, = program.extra["syntax_gaps"]
        self.assertEqual(gap["line"], 101)  # class line, then comment+function pairs
        self.assertEqual(program.functions["Big.F99"].span.start_line, 201)

    def test_javascript_recovers_100_functions_with_one_local_bad_body(self):
        lines = []
        for index in range(100):
            if index == 49:
                body = "const invalid = ;"
            elif index == 0:
                body = 'const s = "fake(;)"; g0();'
            else:
                body = f"g{index}();"
            lines.append(f"// function fake{index}() {{ ignored(); }}")
            lines.append(f"function f{index}(){{ {body} }}")
        text = "\n".join(lines)
        program = parse_source(text, "big.js")
        assert_partial_diagnostics(self, program, "big.js")
        self.assertEqual(list(program.functions), [f"f{i}" for i in range(100)])
        self.assertEqual(program.functions["f49"].body, [])
        self.assertEqual(calls(program, "f49"), [])
        found = calls(program)
        self.assertEqual(len(found), 99)
        self.assertEqual(set(found), {f"g{i}" for i in range(100) if i != 49})
        gap, = program.extra["syntax_gaps"]
        self.assertEqual(gap["line"], 100)
        self.assertEqual(program.functions["f0"].span.start_line, 2)
        self.assertEqual(program.functions["f49"].span.start_line, 100)
        self.assertEqual(program.functions["f99"].span.start_line, 200)


class CollectionAndFeatureTests(unittest.TestCase):
    def test_csharp_collection_expressions_are_supported_without_gaps(self):
        text = """namespace N;
class C {
    public int[] A { get; set; } = [];
    public List<int> B { get; set; } = [1, 2];
    public int[] F() => [];
    public int[] G() => [..A, 3];
    void H() {
        int[] empty = [];
        var nonEmpty = [1, 2];
        var spread = [..empty, 3];
        var nested = [..empty ?? []];
        Take([]);
        Take([1, 2]);
        Take([..empty]);
    }
}
"""
        program = parse_source(text, "c.cs")
        self.assertEqual(program.extra["syntax_state"], "ok")
        self.assertEqual(program.extra["syntax_gaps"], [])
        self.assertEqual(program.diagnostics, [])
        self.assertEqual({name: [(field.name, field.type_name) for field in kind.fields]
                          for name, kind in program.types.items()},
                         {"N.C": [("A", "int[]"), ("B", "List<int>")]})
        self.assertEqual(list(program.functions), ["N.C.F", "N.C.G", "N.C.H"])
        self.assertEqual(calls(program, "N.C.H"), ["Take", "Take", "Take"])
        self.assertEqual([site["args"] for site in site_list(program, "call", "N.C.H")],
                         [["[]"], ["[1, 2]"], ["[..empty]"]])
        # Collection expressions map to the shared unknown expression, never raise.
        self.assertEqual([(stmt.tag, stmt.value.tag) for stmt in program.functions["N.C.F"].body],
                         [("return", "unknown")])
        self.assertEqual([(stmt.tag, stmt.value.tag) for stmt in program.functions["N.C.G"].body],
                         [("return", "unknown")])
        self.assertEqual([(stmt.tag, stmt.value.tag) for stmt in program.functions["N.C.H"].body],
                         [("assign", "unknown")] * 4 + [("expr", "call")] * 3)
        # A spread element still recovers the read of the spread receiver.
        reads = site_list(program, "read", "N.C.G")
        self.assertEqual([read["display"] for read in reads], ["A"])

    def test_csharp_existing_feature_list(self):
        text = """using System;
namespace Game;
public partial class Hero(int seed) : Base(seed)
{
    private int hp;
    public int Hp { get => hp; set => hp = value; }
    public int Auto { get; set; }
    public int[] Drops { get; set; } = [];
    public int Pick(int a) => a;
    public int Pick(int a, int b) => a + b;
    public bool Check(bool x, bool y)
    {
        int Local(int n) => n + 1;
        if (x && y) { return !x; }
        var z = x ? 1 : 2;
        var q = x ?? y;
        return Local(1) > 0;
    }
}
public partial class Hero { public void Extra() { Hp = 1; } }
public class Box<T> { public T Value; public void Set(T value) { Value = value; } }
"""
        program = parse_source(text, "f.cs")
        self.assertEqual(program.extra["syntax_state"], "ok")
        self.assertEqual(program.extra["syntax_gaps"], [])
        self.assertEqual(program.diagnostics, [])
        self.assertEqual(program.imports, [{"kind": "using", "module": "System"}])
        self.assertEqual({name: [(field.name, field.type_name) for field in kind.fields]
                          for name, kind in program.types.items()},
                         {"Game.Hero": [("hp", "int"), ("Hp", "int"),
                                        ("Auto", "int"), ("Drops", "int[]")],
                          "Game.Box": [("Value", "T")]})
        names = list(program.functions)
        self.assertIn("Game.Hero.get_Hp", names)
        self.assertIn("Game.Hero.set_Hp", names)
        self.assertIn("Game.Hero.Check", names)
        self.assertIn("Game.Hero.Check.Local", names)
        self.assertIn("Game.Hero.Extra", names)
        self.assertIn("Game.Box.Set", names)
        self.assertEqual(len([name for name in names if name.startswith("Game.Hero.Pick")]), 2)
        self.assertEqual([site["display"] for site in site_list(program, "read", "Game.Hero.get_Hp")],
                         ["hp"])
        self.assertEqual([site["display"] for site in site_list(program, "write", "Game.Hero.set_Hp")],
                         ["hp"])
        self.assertEqual([site["display"] for site in site_list(program, "write", "Game.Hero.Extra")],
                         ["Hp"])
        self.assertEqual([site["display"] for site in site_list(program, "write", "Game.Box.Set")],
                         ["Value"])
        # Primary constructor, local function, expression bodies and partial parts.
        local = program.functions["Game.Hero.Check.Local"].body
        self.assertEqual((local[0].tag, local[0].value.tag, local[0].value.op),
                         ("return", "binop", "+"))
        check = program.functions["Game.Hero.Check"].body
        self.assertEqual([stmt.tag for stmt in check],
                         ["unsupported", "if", "assign", "assign", "return"])
        self.assertEqual((check[1].test.tag, check[1].test.op), ("boolop", "&&"))
        self.assertEqual((check[2].value.tag, check[3].value.tag, check[3].value.op),
                         ("ifexp", "binop", "??"))
        self.assertEqual(program.functions["Game.Hero.Pick"].body[0].tag, "return")

    def test_csharp_semicolon_empty_and_primary_constructor_types_recover(self):
        # The two supported C# wheels share a package version. Grammar ABI
        # 14 needs recovery here, while ABI 15 parses these declarations
        # natively. Both must preserve every original span below.
        import tree_sitter_c_sharp
        from tree_sitter import Language

        grammar = Language(tree_sitter_c_sharp.language())
        abi = getattr(grammar, "abi_version", None) or grammar.version

        def check_status(unit, path):
            if abi == 14:
                assert_partial_diagnostics(self, unit, path)
            else:
                self.assertEqual(unit.extra["syntax_state"], "ok")
                self.assertEqual(unit.extra["syntax_gaps"], [])
                self.assertEqual(unit.diagnostics, [])

        text = ("using X;\n"
                "namespace N;\n"
                "public class Marker;\n"
                "public sealed class Derived : Base;\n"
                "public class WithCtor(int x);\n")
        program = parse_source(text, "s.cs")
        check_status(program, "s.cs")
        self.assertEqual(list(program.types), ["N.Marker", "N.Derived", "N.WithCtor"])
        data = text.encode("utf8")
        for key, expected in (("N.Marker", b"public class Marker;"),
                              ("N.Derived", b"public sealed class Derived : Base;"),
                              ("N.WithCtor", b"public class WithCtor(int x);")):
            span = program.types[key].span
            start = data.index(expected)
            self.assertEqual((span.start_offset, span.end_offset),
                             (start, start + len(expected)))
            self.assertEqual(data[span.start_offset:span.end_offset], expected)

        nested = "public class Outer { public sealed class Inner : Base; public void M(){ X(); } }"
        program2 = parse_source(nested, "nested.cs")
        check_status(program2, "nested.cs")
        self.assertEqual(list(program2.types), ["Outer", "Outer.Inner"])
        inner = program2.types["Outer.Inner"].span
        self.assertEqual(nested.encode()[inner.start_offset:inner.end_offset],
                         b"public sealed class Inner : Base;")
        method = program2.functions["Outer.M"]
        self.assertEqual(nested.encode()[method.span.start_offset:method.span.end_offset],
                         b"public void M(){ X(); }")
        call = site_list(program2, "call", "Outer.M")[0]
        self.assertEqual((call["line"], call["col"]), (1, byte_col(nested, 1, b"X()")))
        self.assertEqual([name for name in program2.functions if name != "Outer.M"], [])

        merged = "class O { public class A; public int X; }"
        program3 = parse_source(merged, "merged.cs")
        self.assertEqual([(field.name, field.type_name)
                          for field in program3.types["O"].fields], [("X", "int")])
        self.assertIn("O.A", program3.types)


class FatalSyntaxTests(unittest.TestCase):
    def test_fatal_javascript_inputs_still_raise(self):
        cases = [
            ("broken.js", "function broken(", 1),
            ("fail.js", "function fail( {", 1),
            ("class.js", "class X { void Oops( {", 1),
            ("prefix.js", "const x = 1;\nfunction fail( {", 2),
            ("string.js", 'const s = "unclosed; function ok(){ a(); }', 1),
            ("template.js", "const s = `unclosed; function ok(){ a(); }", 1),
            ("comment.js", "/* unclosed comment", 1),
            ("lone.js", "const invalid = ;", 1),
        ]
        for path, text, line in cases:
            with self.subTest(path=path):
                with self.assertRaises(SyntaxError) as caught:
                    parse_source(text, path)
                self.assertEqual(getattr(caught.exception, "lineno", None), line)

    def test_fatal_csharp_inputs_still_raise(self):
        cases = [
            ("broken.cs", "class BrokenCs { void Oops( {", 1),
            ("string.cs", 'class C { void F(){ var s = "unclosed; } }', 1),
            ("verbatim.cs", 'class C { void F(){ var s = @"unclosed; } }', 1),
            ("comment.cs", "class C { /* unclosed", 1),
            ("lone.cs", "class C { void F(){ int x = ; }", 1),
        ]
        for path, text, line in cases:
            with self.subTest(path=path):
                with self.assertRaises(SyntaxError) as caught:
                    parse_source(text, path)
                self.assertEqual(getattr(caught.exception, "lineno", None), line)


class JavaScriptFeatureTests(unittest.TestCase):
    def test_jsx_async_template_optional_chain_and_closures(self):
        text = """export async function Screen(items) {
  await load();
  const label = `count ${items.length}`;
  return <ul>{items?.map(x => <li>{x}</li>)}</ul>;
}
"""
        program = parse_source(text, "screen.jsx")
        self.assertEqual(program.extra["syntax_state"], "ok")
        self.assertEqual(program.extra["syntax_gaps"], [])
        self.assertEqual(program.diagnostics, [])
        self.assertIn("Screen", program.functions)
        self.assertTrue(any(name.startswith("Screen.<arrow_function") for name in program.functions))
        self.assertEqual(program.extra["exports"], {"Screen": "Screen"})
        screen = site_list(program, "call", "Screen")
        self.assertEqual([site["callee_expr"] for site in screen], ["load", "items?.map"])
        self.assertTrue(screen[0]["awaited"])
        self.assertEqual([site["display"] for site in site_list(program, "read", "Screen")],
                         ["items.length"])

        closure = """function outer({ a, b: [c, ...rest] }) {
  const f = (x = 1) => () => a + x;
  const [first, , third] = rest;
  return { f, first, third };
}
function destructure(hero) { const { hp } = hero; return hp; }
"""
        program2 = parse_source(closure, "closure.js")
        self.assertEqual(program2.extra["syntax_state"], "ok")
        self.assertIn("outer", program2.functions)
        self.assertIn("outer.f", program2.functions)
        self.assertEqual(sorted(site["display"] for site in site_list(program2, "read", "outer")),
                         ["rest[0]", "rest[2]"])
        self.assertEqual([site["display"] for site in site_list(program2, "read", "destructure")],
                         ["hero.hp"])

    def test_esm_reexports_and_commonjs_preserve_module_information(self):
        lib = """export function alpha(x){ return x; }
function local(x){ return x + 1; }
export { local as renamed };
export default function defaultFn(x){ return x - 1; }
"""
        barrel = """import { alpha as a } from "./lib.mjs";
export { a as reexported };
export { renamed as reRenamed } from "./lib.mjs";
export { default as defaultAlias } from "./lib.mjs";
"""
        main = """import { alpha as beta } from "./lib.mjs";
import { reexported as gamma, reRenamed as delta, defaultAlias as dz } from "./barrel.mjs";
function good(){ return beta(1) + gamma(2) + delta(3) + dz(4); }
"""
        programs = {path: parse_source(text, path)
                    for path, text in (("lib.mjs", lib), ("barrel.mjs", barrel), ("main.mjs", main))}
        for program in programs.values():
            self.assertEqual(program.extra["syntax_state"], "ok")
            self.assertEqual(program.extra["syntax_gaps"], [])
        self.assertEqual(programs["lib.mjs"].extra["exports"],
                         {"alpha": "alpha", "renamed": "local", "default": "defaultFn"})
        self.assertEqual(programs["barrel.mjs"].extra["reexports"],
                         {"reRenamed": ("./lib.mjs", "renamed"),
                          "defaultAlias": ("./lib.mjs", "default")})
        self.assertEqual(programs["barrel.mjs"].extra["exports"], {"reexported": "a"})
        self.assertEqual(calls(programs["main.mjs"], "good"),
                         ["beta", "gamma", "delta", "dz"])

        cjs = """const { twice: mul } = require("./lib.cjs");
function use(x){ return mul(x); }
module.exports = { use };
"""
        program = parse_source(cjs, "c.cjs")
        self.assertEqual(program.extra["syntax_state"], "ok")
        self.assertIn({"kind": "import", "module": "./lib.cjs", "name": "twice", "alias": "mul"},
                      program.imports)
        self.assertEqual(program.extra["exports"], {"use": "use"})
        self.assertEqual(calls(program, "use"), ["mul"])


class GuardDetailTests(unittest.TestCase):
    def test_nested_conditions_include_original_text_and_lines(self):
        text = """class Model { public string Path; public bool Disabled; }
class Settings { public bool AllowUpdatePath; }
class ViewModel { public bool UpdatePath; }
class Writer {
    void Apply(Model model, Settings settings, ViewModel viewModel) {
        if (!model.Disabled) {
            if (settings.AllowUpdatePath && viewModel.UpdatePath) {
                model.Path = string.Empty;
            }
        }
    }
}
"""
        program = parse_source(text, "guard.cs")
        self.assertEqual(program.extra["syntax_state"], "ok")
        write, = site_list(program, "write", "Writer.Apply")
        self.assertEqual(write["display"], "model.Path")
        self.assertEqual((write["line"], write["col"]),
                         (8, byte_col(text, 8, b"model.Path")))
        self.assertEqual(write["guards"],
                         ["!model.Disabled",
                          "settings.AllowUpdatePath && viewModel.UpdatePath"])
        self.assertEqual(detail_tuples(write),
                         [("!model.Disabled", True, 6),
                          ("settings.AllowUpdatePath && viewModel.UpdatePath", True, 7)])
        branch_sites = site_list(program, "branch", "Writer.Apply")
        self.assertEqual([site["test"] for site in branch_sites],
                         ["!model.Disabled",
                          "settings.AllowUpdatePath && viewModel.UpdatePath"])
        self.assertEqual(branch_sites[0]["guard_details"], [])
        self.assertEqual(detail_tuples(branch_sites[1]), [("!model.Disabled", True, 6)])

    def test_else_and_ternary_polarity_keep_text_unwrapped(self):
        cs = """class P {
    int F(bool flag) {
        if (flag) { A(); } else { B(); }
        var r = flag ? C() : D();
        return r;
    }
}
"""
        program = parse_source(cs, "p.cs")
        by_name = {site["callee_expr"]: site for site in site_list(program, "call", "P.F")}
        self.assertEqual(by_name["A"]["guards"], ["flag"])
        self.assertEqual(by_name["B"]["guards"], ["!(flag)"])
        self.assertEqual(by_name["C"]["guards"], ["flag"])
        self.assertEqual(by_name["D"]["guards"], ["!(flag)"])
        self.assertEqual(detail_tuples(by_name["A"]), [("flag", True, 3)])
        self.assertEqual(detail_tuples(by_name["B"]), [("flag", False, 3)])
        self.assertEqual(detail_tuples(by_name["C"]), [("flag", True, 4)])
        self.assertEqual(detail_tuples(by_name["D"]), [("flag", False, 4)])
        for site in by_name.values():
            self.assertEqual(len(site["guard_details"]), 1)

        js = """function f(flag) {
  if (!flag) { a(); } else { b(); }
  return flag ? c() : d();
}
"""
        program2 = parse_source(js, "p.js")
        by_name2 = {site["callee_expr"]: site for site in site_list(program2, "call", "f")}
        self.assertEqual(by_name2["a"]["guards"], ["(!flag)"])
        self.assertEqual(by_name2["b"]["guards"], ["!((!flag))"])
        self.assertEqual(by_name2["c"]["guards"], ["flag"])
        self.assertEqual(by_name2["d"]["guards"], ["!(flag)"])
        # The mandatory if parentheses are not part of the user's condition text.
        self.assertEqual(detail_tuples(by_name2["a"]), [("!flag", True, 2)])
        self.assertEqual(detail_tuples(by_name2["b"]), [("!flag", False, 2)])
        self.assertEqual(detail_tuples(by_name2["c"]), [("flag", True, 3)])
        self.assertEqual(detail_tuples(by_name2["d"]), [("flag", False, 3)])

    def test_elif_chains_accumulate_prior_conditions_as_false(self):
        cs = """class E {
    void F(bool a, bool b) {
        if (a) { X(); }
        else if (b) { Y(); }
        else { Z(); }
    }
}
"""
        program = parse_source(cs, "e.cs")
        by_name = {site["callee_expr"]: site for site in site_list(program, "call", "E.F")}
        self.assertEqual(by_name["X"]["guards"], ["a"])
        self.assertEqual(by_name["Y"]["guards"], ["!(a)", "b"])
        self.assertEqual(by_name["Z"]["guards"], ["!(a)", "!(b)"])
        self.assertEqual(detail_tuples(by_name["X"]), [("a", True, 3)])
        self.assertEqual(detail_tuples(by_name["Y"]), [("a", False, 3), ("b", True, 4)])
        self.assertEqual(detail_tuples(by_name["Z"]), [("a", False, 3), ("b", False, 4)])
        branches = site_list(program, "branch", "E.F")
        self.assertEqual(len(branches), 2)
        self.assertEqual(branches[0]["guards"], [])
        self.assertEqual(branches[0]["guard_details"], [])
        self.assertEqual(branches[1]["guards"], ["!(a)"])
        self.assertEqual(detail_tuples(branches[1]), [("a", False, 3)])

        js = """function f(a, b) {
  if (a) { x(); }
  else if (b) { y(); }
  else { z(); }
}
"""
        program2 = parse_source(js, "e.js")
        by_name2 = {site["callee_expr"]: site for site in site_list(program2, "call", "f")}
        self.assertEqual(by_name2["x"]["guards"], ["(a)"])
        self.assertEqual(by_name2["y"]["guards"], ["!((a))", "(b)"])
        self.assertEqual(by_name2["z"]["guards"], ["!((a))", "!((b))"])
        self.assertEqual(detail_tuples(by_name2["x"]), [("a", True, 2)])
        self.assertEqual(detail_tuples(by_name2["y"]), [("a", False, 2), ("b", True, 3)])
        self.assertEqual(detail_tuples(by_name2["z"]), [("a", False, 2), ("b", False, 3)])

    def test_early_exits_add_implied_fallthrough_guards_without_changing_legacy(self):
        cs = """class E {
    int V;
    void F(bool a, bool b) {
        if (a) return;
        if (b) throw new E();
        V = 1;
    }
    void G(bool a) {
        if (a) { V = 2; } else { return; }
        V = 3;
    }
    void H(bool a) {
        if (a) return; else return;
        V = 4;
    }
    void L(bool a) {
        while (true) {
            if (a) break;
            Work();
        }
        After();
    }
}
"""
        program = parse_source(cs, "exit.cs")
        f_write, = site_list(program, "write", "E.F")
        self.assertEqual(f_write["guards"], [])
        self.assertEqual(detail_tuples(f_write),
                         [("a", False, 4), ("b", False, 5)])
        f_branches = site_list(program, "branch", "E.F")
        self.assertEqual(detail_tuples(f_branches[1]), [("a", False, 4)])
        g_writes = site_list(program, "write", "E.G")
        self.assertEqual([(site["guards"], detail_tuples(site)) for site in g_writes],
                         [(["a"], [("a", True, 9)]),
                          ([], [("a", True, 9)])])
        h_write, = site_list(program, "write", "E.H")
        # Both branches exit: nothing is implied about the unreachable tail.
        self.assertEqual(h_write["guards"], [])
        self.assertEqual(h_write["guard_details"], [])
        l_sites = site_list(program, function="E.L")
        self.assertEqual([site["category"] for site in l_sites], ["branch", "call", "call"])
        self.assertEqual(detail_tuples(l_sites[1]), [("a", False, 18)])
        self.assertEqual(l_sites[2]["callee_expr"], "After")
        self.assertEqual(l_sites[2]["guard_details"], [])

        js = """function f(a, b) {
  if (a) return;
  if (b) throw new Error();
  work();
}
function g(a) {
  while (cond) {
    if (a) break;
    tick();
  }
  after();
}
function h(a) {
  try { if (a) return; } catch (e) {}
  later();
}
"""
        program2 = parse_source(js, "exit.js")
        work = next(site for site in site_list(program2, "call", "f")
                    if site["callee_expr"] == "work")
        self.assertEqual(work["guards"], [])
        self.assertEqual(detail_tuples(work), [("a", False, 2), ("b", False, 3)])
        tick, after = site_list(program2, "call", "g")
        self.assertEqual((tick["callee_expr"], after["callee_expr"]), ("tick", "after"))
        self.assertEqual(detail_tuples(tick), [("a", False, 8)])
        self.assertEqual(after["guard_details"], [])
        later, = site_list(program2, "call", "h")
        self.assertEqual(later["callee_expr"], "later")
        self.assertEqual(later["guard_details"], [])

    def test_guard_details_on_reads_writes_and_destructured_reads(self):
        cs = """class D {
    int hp;
    void F(bool ok, D target) {
        if (ok) {
            target.hp = 3;
            var x = target.hp;
        }
    }
}
"""
        program = parse_source(cs, "d.cs")
        write, = site_list(program, "write", "D.F")
        read, = site_list(program, "read", "D.F")
        self.assertEqual(write["display"], "target.hp")
        self.assertEqual(read["display"], "target.hp")
        self.assertEqual(detail_tuples(write), [("ok", True, 4)])
        self.assertEqual(detail_tuples(read), [("ok", True, 4)])
        self.assertEqual(write["guards"], ["ok"])
        self.assertEqual(read["guards"], ["ok"])
        branch, = site_list(program, "branch", "D.F")
        self.assertEqual(branch["guards"], [])
        self.assertEqual(branch["guard_details"], [])

        js = """function f(hero, ok) {
  if (ok) {
    const { hp } = hero;
    use(hp);
  }
}
"""
        program2 = parse_source(js, "d.js")
        destructured, = site_list(program2, "read", "f")
        self.assertEqual(destructured["display"], "hero.hp")
        self.assertEqual(detail_tuples(destructured), [("ok", True, 2)])
        call, = site_list(program2, "call", "f")
        self.assertEqual(call["callee_expr"], "use")
        self.assertEqual(detail_tuples(call), [("ok", True, 2)])
        self.assertEqual(call["guards"], ["(ok)"])


class SnapshotIntegrationTests(unittest.TestCase):
    def test_partial_frontends_surface_diagnostics_and_recovered_structure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "a.js").write_text(
                "function before(){ a(); }\nconst invalid = ;\nfunction after(){ b(); }\n",
                encoding="utf8")
            (root / "b.cs").write_text(
                "class C { void Before(){ A(); } void Bad(){ int x = ; } void After(){ B(); } }",
                encoding="utf8")
            snapshot = build_snapshot(root)
        ids = {entity["id"] for entity in snapshot["entities"]}
        self.assertIn("fn:a.js:before", ids)
        self.assertIn("fn:a.js:after", ids)
        self.assertIn("fn:b.cs:C.Before", ids)
        self.assertIn("fn:b.cs:C.Bad", ids)
        self.assertIn("fn:b.cs:C.After", ids)
        recovered = [diag for diag in snapshot["diagnostics"]
                     if diag.get("code") == "syntax-recovered"]
        self.assertEqual({diag["path"] for diag in recovered}, {"a.js", "b.cs"})
        self.assertTrue(all(diag["severity"] == "warning" for diag in recovered))
        calls_by_path = {(op["path"], op["callee_expr"]) for op in snapshot["operations"]
                         if op["kind"] == "call"}
        self.assertEqual(calls_by_path,
                         {("a.js", "a"), ("a.js", "b"), ("b.cs", "A"), ("b.cs", "B")})


if __name__ == "__main__":
    unittest.main()
