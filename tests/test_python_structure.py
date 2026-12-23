"""Tests for the syntax-only Python structure layer (no third-party deps)."""
from __future__ import annotations

import ast
import json
import re
import time
import unittest
from pathlib import Path

from codeatlas.python_structure import (
    analyze_file,
    resolve_call_candidates,
    resolve_import_targets,
)


ROOT = Path(__file__).resolve().parents[1]


def _line_of(text: str, needle: str, start: int = 0) -> int:
    """1-based line number of the first occurrence of ``needle``."""
    index = text.index(needle, start)
    return text.count("\n", 0, index) + 1


def _by_key(info: dict) -> dict:
    return {func["key"]: func for func in info["functions"]}


def _calls_on(info: dict, line: int):
    return [call for call in info["calls"] if call["line"] == line]


class StructureAnalysisTests(unittest.TestCase):
    maxDiff = None

    def test_top_level_method_nested_async_keys_qualnames_and_flags(self):
        source = (
            "def outer(a: int) -> int:\n"
            "    def inner(x: int) -> int:\n"
            "        return x\n"
            "    return inner(a)\n"
            "\n"
            "async def fetch():\n"
            "    async def retry():\n"
            "        return 1\n"
            "    return await retry()\n"
            "\n"
            "class Service:\n"
            "    def run(self):\n"
            "        return 1\n"
            "\n"
            "    async def stop(self):\n"
            "        return 2\n"
            "\n"
            "    class Inner:\n"
            "        def ping(self):\n"
            "            return 3\n"
            "\n"
            "def with_local_class():\n"
            "    class Local:\n"
            "        def act(self):\n"
            "            return 4\n"
            "    return Local\n"
            "\n"
            "identity = lambda value: value\n"
        )
        info = analyze_file("nested_demo.py", source)
        self.assertTrue(info["ok"])
        self.assertIsNone(info["error"])
        self.assertEqual(
            [f["key"] for f in info["functions"]],
            [
                "outer",
                "outer.inner",
                "fetch",
                "fetch.retry",
                "Service.run",
                "Service.stop",
                "Service.Inner.ping",
                "with_local_class",
                "with_local_class.Local.act",
            ],
        )
        funcs = _by_key(info)

        self.assertEqual(funcs["outer"]["qualname"], "outer")
        self.assertIsNone(funcs["outer"]["parent_key"])
        self.assertIsNone(funcs["outer"]["class_name"])
        self.assertIsNone(funcs["outer"]["class_key"])
        self.assertFalse(funcs["outer"]["is_method"])
        self.assertFalse(funcs["outer"]["is_nested"])
        self.assertFalse(funcs["outer"]["is_async"])

        inner = funcs["outer.inner"]
        self.assertEqual(inner["qualname"], "outer.inner")
        self.assertEqual(inner["parent_key"], "outer")
        self.assertIsNone(inner["class_name"])
        self.assertFalse(inner["is_method"])
        self.assertTrue(inner["is_nested"])

        self.assertTrue(funcs["fetch"]["is_async"])
        self.assertTrue(funcs["fetch.retry"]["is_async"])
        self.assertTrue(funcs["fetch.retry"]["is_nested"])
        self.assertEqual(funcs["fetch.retry"]["parent_key"], "fetch")

        run = funcs["Service.run"]
        self.assertEqual(run["qualname"], "Service.run")
        self.assertIsNone(run["parent_key"])
        self.assertEqual(run["class_name"], "Service")
        self.assertEqual(run["class_qualname"], "Service")
        self.assertEqual(run["class_key"], "Service")
        self.assertTrue(run["is_method"])
        self.assertFalse(run["is_nested"])

        stop = funcs["Service.stop"]
        self.assertTrue(stop["is_async"])
        self.assertTrue(stop["is_method"])
        self.assertEqual(stop["class_name"], "Service")

        ping = funcs["Service.Inner.ping"]
        self.assertEqual(ping["qualname"], "Service.Inner.ping")
        self.assertIsNone(ping["parent_key"])
        self.assertEqual(ping["class_name"], "Inner")
        self.assertEqual(ping["class_qualname"], "Service.Inner")
        self.assertEqual(ping["class_key"], "Service.Inner")
        self.assertTrue(ping["is_method"])
        self.assertFalse(ping["is_nested"])

        local_act = funcs["with_local_class.Local.act"]
        self.assertEqual(local_act["qualname"], "with_local_class.Local.act")
        self.assertEqual(local_act["parent_key"], "with_local_class")
        self.assertEqual(local_act["class_name"], "Local")
        self.assertEqual(local_act["class_qualname"], "with_local_class.Local")
        self.assertEqual(local_act["class_key"], "with_local_class.Local")
        self.assertTrue(local_act["is_method"])
        self.assertTrue(local_act["is_nested"])

        # A lambda is not a function definition, and no key mentions it.
        self.assertEqual(len(info["functions"]), 9)
        self.assertFalse(any("lambda" in key for key in funcs))
        self.assertEqual(
            [cls["key"] for cls in info["classes"]],
            ["Service", "Service.Inner", "with_local_class.Local"],
        )
        classes = {cls["key"]: cls for cls in info["classes"]}
        self.assertEqual(classes["Service"]["method_keys"],
                         ["Service.run", "Service.stop"])
        self.assertEqual(classes["Service.Inner"]["method_keys"],
                         ["Service.Inner.ping"])
        self.assertEqual(classes["with_local_class.Local"]["method_keys"],
                         ["with_local_class.Local.act"])
        self.assertEqual(
            [(item["kind"], item["name"]) for item in info["top_level"]],
            [("function", "outer"), ("function", "fetch"),
             ("class", "Service"), ("function", "with_local_class")],
        )
        self.assertEqual(info["exports"],
                         ["outer", "fetch", "Service", "with_local_class"])
        self.assertEqual(info["duplicate_keys"], [])

    def test_spans_are_one_based_offsets_zero_and_exclude_decorators(self):
        source = (
            "@decorate\n"
            "def target(\n"
            "    a: int,\n"
            ") -> int:\n"
            "    return a\n"
            "\n"
            "def plain():\n"
            "    pass\n"
        )
        info = analyze_file("spans.py", source)
        funcs = _by_key(info)
        target = funcs["target"]
        self.assertEqual(target["decorators"], ["decorate"])
        self.assertEqual(
            target["span"],
            {
                "start_line": 2,
                "start_col": 1,
                "end_line": 5,
                "end_col": len("    return a") + 1,
                "start_offset": 0,
                "end_offset": 0,
            },
        )
        self.assertEqual(target["line"], 2)
        self.assertEqual(
            funcs["plain"]["span"],
            {
                "start_line": 7,
                "start_col": 1,
                "end_line": 8,
                "end_col": len("    pass") + 1,
                "start_offset": 0,
                "end_offset": 0,
            },
        )

    def test_params_decorators_defaults_and_annotations(self):
        source = (
            "import functools\n"
            "\n"
            "@functools.lru_cache(maxsize=None)\n"
            "@custom\n"
            "def complicated(a: int, /, b: \"Node\", c=1, *args: str, "
            "d: bool = False, e: Optional[int] = None, **kwargs: object) "
            "-> Optional[str]:\n"
            "    return None\n"
            "\n"
            "def defaults(a=1, /, b=2, *, c=3):\n"
            "    return a + b + c\n"
            "\n"
            "async def async_params(x: int) -> None:\n"
            "    return None\n"
        )
        info = analyze_file("params.py", source)
        funcs = _by_key(info)
        complicated = funcs["complicated"]
        self.assertEqual(
            complicated["decorators"],
            ["functools.lru_cache(maxsize=None)", "custom"],
        )
        self.assertEqual(
            [(p["name"], p["kind"]) for p in complicated["params"]],
            [
                ("a", "posonly"),
                ("b", "arg"),
                ("c", "arg"),
                ("args", "vararg"),
                ("d", "kwonly"),
                ("e", "kwonly"),
                ("kwargs", "kwarg"),
            ],
        )
        by_name = {p["name"]: p for p in complicated["params"]}
        self.assertEqual(by_name["a"]["annotation"], "int")
        self.assertEqual(by_name["b"]["annotation"].strip("'\""), "Node")
        self.assertIsNone(by_name["c"]["annotation"])
        self.assertEqual(by_name["args"]["annotation"], "str")
        self.assertEqual(by_name["e"]["annotation"], "Optional[int]")
        self.assertEqual(by_name["kwargs"]["annotation"], "object")
        self.assertEqual(complicated["returns"], "Optional[str]")
        self.assertEqual(complicated["default_count"], 3)  # c, d, e
        self.assertFalse(complicated["is_async"])

        defaults = funcs["defaults"]
        self.assertEqual(
            [(p["name"], p["kind"]) for p in defaults["params"]],
            [("a", "posonly"), ("b", "arg"), ("c", "kwonly")],
        )
        self.assertEqual(defaults["default_count"], 3)
        self.assertIsNone(defaults["returns"])
        self.assertEqual(defaults["decorators"], [])

        async_params = funcs["async_params"]
        self.assertTrue(async_params["is_async"])
        self.assertEqual(async_params["returns"], "None")
        self.assertEqual(async_params["params"][0]["annotation"], "int")
        self.assertEqual(async_params["default_count"], 0)

    def test_duplicate_keys_are_unique_and_calls_follow_instance(self):
        source = (
            "import os\n"
            "\n"
            "if os.name:\n"
            "    def pick(x):\n"
            "        return helper(x)\n"
            "else:\n"
            "    def pick(x):\n"
            "        return helper(x)\n"
            "\n"
            "class C:\n"
            "    def run(self):\n"
            "        return self.run()\n"
            "\n"
            "    def run(self):\n"
            "        return 1\n"
        )
        info = analyze_file("dupes.py", source)
        self.assertTrue(info["ok"])
        keys = [f["key"] for f in info["functions"]]
        self.assertEqual(keys, ["pick", "pick#2", "C.run", "C.run#2"])
        self.assertEqual(len(set(keys)), 4)
        self.assertEqual(info["duplicate_keys"], ["pick", "C.run"])
        funcs = _by_key(info)
        self.assertEqual(funcs["pick#2"]["qualname"], "pick")
        self.assertEqual(funcs["C.run#2"]["qualname"], "C.run")
        self.assertTrue(funcs["C.run#2"]["is_method"])

        helper_lines = [i for i, line in enumerate(source.splitlines(), 1)
                        if "return helper(x)" in line]
        self.assertEqual(len(helper_lines), 2)
        helper_calls = [c for c in info["calls"] if c["callee_name"] == "helper"]
        self.assertEqual([c["line"] for c in helper_calls], helper_lines)
        self.assertEqual([c["caller_key"] for c in helper_calls], ["pick", "pick#2"])
        self.assertEqual([c["caller_qualname"] for c in helper_calls], ["pick", "pick"])

        self_call = [c for c in info["calls"] if c["callee_spelling"] == "self.run"][0]
        self.assertEqual(self_call["caller_key"], "C.run")
        self.assertEqual(self_call["caller_qualname"], "C.run")
        for call in info["calls"]:
            self.assertIn(call["caller_key"], set(keys) | {""})
        self.assertEqual(info["classes"][0]["method_keys"], ["C.run", "C.run#2"])
        self.assertEqual(info["exports"], ["pick", "C"])

    def test_module_class_body_and_member_call_scopes(self):
        source = (
            "RESULT = compute(1) + compute(2, 3)\n"
            "\n"
            "def f(a, b):\n"
            "    return helper(a, key=b)\n"
            "\n"
            "class C:\n"
            "    value = factory()\n"
            "\n"
            "    def m(self):\n"
            "        return self.helper()\n"
            "\n"
            "class D(make_base()):\n"
            "    pass\n"
        )
        info = analyze_file("scopes.py", source)
        self.assertEqual(len(info["calls"]), 6)
        self.assertEqual(len(info["calls"]), sum(
            isinstance(node, ast.Call)
            for node in ast.walk(ast.parse(source))
        ))
        by_line = {}
        for call in info["calls"]:
            by_line.setdefault(call["line"], []).append(call)
        self.assertEqual(
            [c["caller_key"] for c in by_line[1]], ["", ""]
        )
        self.assertEqual(by_line[4][0]["caller_key"], "f")
        self.assertEqual(by_line[7][0]["caller_key"], "")
        self.assertEqual(by_line[7][0]["callee_name"], "factory")
        self.assertEqual(by_line[10][0]["caller_key"], "C.m")
        self.assertEqual(by_line[10][0]["callee_spelling"], "self.helper")
        self.assertEqual(by_line[10][0]["callee_name"], "helper")
        self.assertEqual(by_line[12][0]["caller_key"], "")
        self.assertEqual(by_line[12][0]["callee_name"], "make_base")
        # Module-level / class-body calls use empty caller strings.
        for line in (1, 7, 12):
            for call in by_line[line]:
                self.assertEqual(call["caller_key"], "")
                self.assertEqual(call["caller_qualname"], "")

    def test_multiline_same_line_chained_attribute_and_args(self):
        source = (
            "def run(handlers, factory, pipeline, more, options, xs, opts, a, b, c):\n"
            "    first = f() + f()\n"
            "    chained = f()()\n"
            "    obj = get().run(1)\n"
            "    indexed = handlers[0]()\n"
            "    value = pipeline.build(\n"
            "        first,\n"
            "        *more,\n"
            "        key=first,\n"
            "        **options,\n"
            "    )\n"
            "    parse(a, b, key=c)\n"
            "    parse(a, *xs, key=b, **opts)\n"
            "    nested(inner(x))\n"
            "    return 0\n"
        )
        info = analyze_file("calls.py", source)
        self.assertEqual(len(info["calls"]), 12)
        self.assertEqual(len(info["calls"]), sum(
            isinstance(node, ast.Call)
            for node in ast.walk(ast.parse(source))
        ))
        self.assertTrue(all(c["caller_key"] == "run" for c in info["calls"]))

        first_line = _line_of(source, "first = f() + f()")
        f_calls = [c for c in _calls_on(info, first_line) if c["callee_name"] == "f"]
        self.assertEqual(len(f_calls), 2)
        self.assertNotEqual(f_calls[0]["col"], f_calls[1]["col"])
        line_text = source.splitlines()[first_line - 1]
        self.assertEqual(f_calls[0]["col"], line_text.index("f()") + 1)
        self.assertEqual(f_calls[1]["col"], line_text.index("f()", line_text.index("f()") + 1) + 1)
        self.assertEqual(f_calls[0]["callee_spelling"], "f")
        self.assertFalse(f_calls[0]["is_attribute"])
        for call in f_calls:
            self.assertEqual(
                call["span"],
                {
                    "start_line": first_line,
                    "start_col": call["col"],
                    "end_line": first_line,
                    "end_col": call["col"] + 3,
                    "start_offset": 0,
                    "end_offset": 0,
                },
            )

        chain_line = _line_of(source, "chained = f()()")
        chain_calls = _calls_on(info, chain_line)
        self.assertEqual(len(chain_calls), 2)
        self.assertEqual(len({c["col"] for c in chain_calls}), 1)  # same column
        self.assertEqual(sorted(c["callee_name"] for c in chain_calls), ["", "f"])
        self.assertEqual(sorted(c["end_col"] for c in chain_calls),
                         sorted([chain_calls[0]["col"] + 3, chain_calls[0]["col"] + 5]))
        outer = [c for c in chain_calls if c["callee_name"] == ""][0]
        self.assertEqual(outer["callee_spelling"], "f()")

        get_line = _line_of(source, "obj = get().run(1)")
        get_calls = _calls_on(info, get_line)
        run_call = [c for c in get_calls if c["callee_spelling"] == "get().run"][0]
        self.assertTrue(run_call["is_attribute"])
        self.assertEqual(run_call["callee_name"], "run")
        self.assertEqual(run_call["callee_base"], "get()")
        self.assertTrue(any(c["callee_name"] == "get" for c in get_calls))

        indexed_line = _line_of(source, "indexed = handlers[0]()")
        indexed = _calls_on(info, indexed_line)[0]
        self.assertEqual(indexed["callee_name"], "")
        self.assertEqual(indexed["callee_spelling"], "handlers[0]")
        self.assertFalse(indexed["is_attribute"])

        build_line = _line_of(source, "value = pipeline.build(")
        build = [c for c in info["calls"] if c["callee_name"] == "build"][0]
        self.assertEqual(build["line"], build_line)
        self.assertEqual(build["end_line"], build_line + 5)
        self.assertEqual(build["end_col"], len("    )") + 1)
        self.assertEqual(build["callee_spelling"], "pipeline.build")
        self.assertEqual(build["callee_base"], "pipeline")
        self.assertTrue(build["is_attribute"])
        self.assertEqual(build["args_count"], 4)
        self.assertEqual(build["positional_count"], 2)
        self.assertEqual(build["keyword_count"], 2)
        self.assertTrue(build["has_star_args"])
        self.assertTrue(build["has_kwargs"])
        self.assertEqual(build["span"]["start_line"], build_line)
        self.assertEqual(build["span"]["end_line"], build_line + 5)
        self.assertEqual(build["span"]["start_col"], source.splitlines()[build_line - 1].index("pipeline") + 1)

        parse_lines = [i for i, line in enumerate(source.splitlines(), 1)
                       if line.strip().startswith("parse(")]
        self.assertEqual(len(parse_lines), 2)
        first_parse = _calls_on(info, parse_lines[0])[0]
        self.assertEqual(first_parse["args_count"], 3)
        self.assertEqual(first_parse["positional_count"], 2)
        self.assertEqual(first_parse["keyword_count"], 1)
        self.assertFalse(first_parse["has_star_args"])
        self.assertFalse(first_parse["has_kwargs"])
        second_parse = _calls_on(info, parse_lines[1])[0]
        self.assertEqual(second_parse["args_count"], 4)
        self.assertEqual(second_parse["positional_count"], 2)
        self.assertEqual(second_parse["keyword_count"], 2)
        self.assertTrue(second_parse["has_star_args"])
        self.assertTrue(second_parse["has_kwargs"])

        nested_line = _line_of(source, "nested(inner(x))")
        nested_calls = _calls_on(info, nested_line)
        self.assertEqual(sorted(c["callee_name"] for c in nested_calls),
                         ["inner", "nested"])

    def test_calls_in_decorators_defaults_annotations_use_enclosing_scope(self):
        source = (
            "def deco(*args, **kwargs):\n"
            "    return lambda fn: fn\n"
            "\n"
            "@deco(\"decorator\")\n"
            "def top(x=deco(\"default\"), y: deco(\"ann\") = None) -> deco(\"ret\"):\n"
            "    return deco(\"body\")\n"
        )
        info = analyze_file("deco_scope.py", source)
        deco_calls = [c for c in info["calls"] if c["callee_name"] == "deco"]
        self.assertEqual(len(deco_calls), 5)
        by_line = {}
        for call in deco_calls:
            by_line.setdefault(call["line"], []).append(call)
        self.assertEqual(
            [c["caller_key"] for c in by_line[_line_of(source, "@deco(")]], [""]
        )
        self.assertEqual(
            [c["caller_key"] for c in by_line[_line_of(source, "def top(")]],
            ["", "", ""],
        )
        self.assertEqual(
            [c["caller_key"] for c in by_line[_line_of(source, "return deco(")]],
            ["top"],
        )
        self.assertTrue(all(c["caller_key"] == "" for c in by_line[_line_of(source, "def top(")]))
        # The decorator/default/annotation calls are not attributed to ``top``.
        self.assertEqual(
            len([c for c in info["calls"] if c["caller_key"] == "top"]), 1
        )

    def test_lambda_is_not_function_but_calls_are_attributed(self):
        source = (
            "def outer():\n"
            "    fn = lambda x: inner(x)\n"
            "    return fn(1)\n"
        )
        info = analyze_file("lambda_demo.py", source)
        self.assertEqual([f["key"] for f in info["functions"]], ["outer"])
        self.assertEqual(sorted(c["callee_name"] for c in info["calls"]),
                         ["fn", "inner"])
        self.assertTrue(all(c["caller_key"] == "outer" for c in info["calls"]))
        self.assertEqual([c["caller_qualname"] for c in info["calls"]],
                         ["outer", "outer"])

    def test_syntax_error_empty_bom_and_json_friendliness(self):
        bad = analyze_file("bad.py", "def broken(:\n    pass\n")
        self.assertFalse(bad["ok"])
        self.assertIsInstance(bad["error"], str)
        self.assertTrue(bad["error"])
        self.assertEqual(bad["line_count"], 2)
        self.assertEqual(bad["functions"], [])
        self.assertEqual(bad["calls"], [])
        self.assertEqual(bad["imports"], [])
        json.dumps(bad)

        null_bytes = analyze_file("nul.py", "x = 1\x00\n")
        self.assertFalse(null_bytes["ok"])
        self.assertTrue(null_bytes["error"])
        self.assertEqual(null_bytes["line_count"], 1)
        json.dumps(null_bytes)

        empty = analyze_file("empty.py", "")
        self.assertTrue(empty["ok"])
        self.assertIsNone(empty["error"])
        self.assertEqual(empty["line_count"], 0)
        self.assertEqual(empty["functions"], [])
        self.assertEqual(empty["calls"], [])
        self.assertEqual(empty["imports"], [])
        json.dumps(empty)

        comment_only = analyze_file("comment.py", "# only a comment\n")
        self.assertTrue(comment_only["ok"])
        self.assertEqual(comment_only["functions"], [])

        bom = analyze_file("bom.py", "\ufeffdef bom_func():\n    return 1\n")
        self.assertTrue(bom["ok"])
        self.assertEqual([f["key"] for f in bom["functions"]], ["bom_func"])
        self.assertEqual(bom["line_count"], 2)

    def test_json_roundtrip_and_determinism(self):
        source = (
            "from . import pipeline\n"
            "\n"
            "class C:\n"
            "    def m(self, x: int = 1) -> int:\n"
            "        return pipeline.build(x)\n"
        )
        first = analyze_file("pkg/mod.py", source)
        second = analyze_file("pkg/mod.py", source)
        self.assertEqual(first, second)
        roundtrip = json.loads(json.dumps(first))
        self.assertEqual(roundtrip, first)
        self.assertEqual(
            set(roundtrip),
            {
                "path", "ok", "error", "line_count", "functions", "calls",
                "imports", "classes", "top_level", "exports",
                "duplicate_keys", "duplicate_class_keys",
            },
        )


class ImportExtractionTests(unittest.TestCase):
    maxDiff = None

    def test_import_records_absolute_alias_star_and_levels(self):
        source = (
            "import os\n"
            "import a.b as ab\n"
            "import x, y.z\n"
            "from pkg.sub import thing, other as alias\n"
            "from a import *\n"
            "from . import pipeline\n"
            "from .server import AppState\n"
            "from ..pkg import value as v\n"
        )
        info = analyze_file("imports_demo.py", source)
        imports = info["imports"]
        self.assertEqual(len(imports), 9)
        for item in imports:
            self.assertEqual(
                set(item),
                {"kind", "module", "names", "level", "line", "inside_key"},
            )
        self.assertEqual(imports[0], {
            "kind": "import", "module": "os",
            "names": [{"name": "os", "alias": None}],
            "level": 0, "line": 1, "inside_key": None,
        })
        self.assertEqual(imports[1], {
            "kind": "import", "module": "a.b",
            "names": [{"name": "a.b", "alias": "ab"}],
            "level": 0, "line": 2, "inside_key": None,
        })
        # ``import x, y.z`` is split into one record per alias.
        self.assertEqual(
            [(i["module"], i["names"], i["line"]) for i in imports[2:4]],
            [
                ("x", [{"name": "x", "alias": None}], 3),
                ("y.z", [{"name": "y.z", "alias": None}], 3),
            ],
        )
        self.assertEqual(imports[4], {
            "kind": "from", "module": "pkg.sub",
            "names": [{"name": "thing", "alias": None},
                      {"name": "other", "alias": "alias"}],
            "level": 0, "line": 4, "inside_key": None,
        })
        self.assertEqual(imports[5], {
            "kind": "from", "module": "a",
            "names": [{"name": "*", "alias": None}],
            "level": 0, "line": 5, "inside_key": None,
        })
        self.assertEqual(imports[6], {
            "kind": "from", "module": "",
            "names": [{"name": "pipeline", "alias": None}],
            "level": 1, "line": 6, "inside_key": None,
        })
        self.assertEqual(imports[7], {
            "kind": "from", "module": "server",
            "names": [{"name": "AppState", "alias": None}],
            "level": 1, "line": 7, "inside_key": None,
        })
        self.assertEqual(imports[8], {
            "kind": "from", "module": "pkg",
            "names": [{"name": "value", "alias": "v"}],
            "level": 2, "line": 8, "inside_key": None,
        })
        self.assertTrue(all(item["inside_key"] is None for item in imports))

    def test_import_records_inside_functions_nested_and_class_body(self):
        source = (
            "from . import pipeline\n"
            "from .server import AppState\n"
            "from ..pkg import value as v\n"
            "import topmod\n"
            "\n"
            "def worker():\n"
            "    from local import util as u\n"
            "    import inside.mod\n"
            "    def inner():\n"
            "        from deepest import n\n"
            "        return n\n"
            "    return inner()\n"
            "\n"
            "class K:\n"
            "    from classbody import C\n"
            "    def m(self):\n"
            "        from methodlevel import thing\n"
            "        return thing\n"
        )
        info = analyze_file("inside_imports.py", source)
        imports = info["imports"]
        self.assertEqual(len(imports), 9)
        interesting = [(i["kind"], i["module"], i["names"], i["level"],
                        i["line"], i["inside_key"]) for i in imports]
        self.assertEqual(interesting, [
            ("from", "", [{"name": "pipeline", "alias": None}], 1, 1, None),
            ("from", "server", [{"name": "AppState", "alias": None}], 1, 2, None),
            ("from", "pkg", [{"name": "value", "alias": "v"}], 2, 3, None),
            ("import", "topmod", [{"name": "topmod", "alias": None}], 0, 4, None),
            ("from", "local", [{"name": "util", "alias": "u"}], 0, 7, "worker"),
            ("import", "inside.mod", [{"name": "inside.mod", "alias": None}],
             0, 8, "worker"),
            ("from", "deepest", [{"name": "n", "alias": None}], 0, 10,
             "worker.inner"),
            ("from", "classbody", [{"name": "C", "alias": None}], 0, 15, None),
            ("from", "methodlevel", [{"name": "thing", "alias": None}], 0, 17, "K.m"),
        ])


class RealCorpusTests(unittest.TestCase):
    maxDiff = None

    def test_examples_dispatch_and_health(self):
        dispatch_path = ROOT / "examples" / "dispatch.py"
        dispatch = analyze_file("examples/dispatch.py",
                                dispatch_path.read_text(encoding="utf-8"))
        self.assertTrue(dispatch["ok"])
        self.assertIsNone(dispatch["error"])
        self.assertEqual(len(dispatch["functions"]), 12)
        self.assertEqual(
            [f["name"] for f in dispatch["functions"]],
            ["twice", "bonus", "add_self", "apply", "fixed", "choice",
             "same_result", "external", "keep_effect", "called_twice",
             "called_once", "square"],
        )
        self.assertTrue(all(f["parent_key"] is None for f in dispatch["functions"]))
        self.assertTrue(all(f["is_method"] is False for f in dispatch["functions"]))
        self.assertEqual(dispatch["imports"], [])
        self.assertEqual(len(dispatch["calls"]), 9)
        self.assertEqual(len(dispatch["calls"]), sum(
            isinstance(node, ast.Call)
            for node in ast.walk(ast.parse(dispatch_path.read_text(encoding="utf-8")))
        ))
        apply_callers = sorted(c["caller_key"] for c in dispatch["calls"]
                               if c["callee_name"] == "apply")
        self.assertEqual(apply_callers,
                         ["choice", "external", "fixed", "same_result"])
        called_twice_calls = [c for c in dispatch["calls"]
                              if c["caller_key"] == "called_twice"]
        self.assertEqual([c["callee_name"] for c in called_twice_calls],
                         ["rule", "rule"])
        called_twice_line = _line_of(
            dispatch_path.read_text(encoding="utf-8"),
            "return rule(x) - rule(x)")
        self.assertEqual(len(_calls_on(dispatch, called_twice_line)), 2)

        health_path = ROOT / "examples" / "health" / "state.py"
        health_text = health_path.read_text(encoding="utf-8")
        health = analyze_file("examples/health/state.py", health_text)
        self.assertTrue(health["ok"])
        self.assertIsNone(health["error"])
        self.assertEqual(
            [f["key"] for f in health["functions"]],
            ["clamp_sub", "update_health", "update_shield", "update_inventory",
             "read_health_bar", "read_shield_bar", "read_around_unknown"],
        )
        self.assertEqual([cls["key"] for cls in health["classes"]],
                         ["PlayerState", "InventoryState"])
        self.assertTrue(all(cls["method_keys"] == [] for cls in health["classes"]))
        self.assertEqual(len(health["imports"]), 1)
        self.assertEqual(health["imports"][0]["module"], "dataclasses")
        self.assertEqual(health["imports"][0]["names"],
                         [{"name": "dataclass", "alias": None}])
        callers = {}
        for call in health["calls"]:
            callers.setdefault(call["callee_name"], []).append(call["caller_key"])
        self.assertEqual(sorted(callers["clamp_sub"]),
                         ["update_health", "update_inventory", "update_shield"])
        self.assertEqual(callers["max"], ["clamp_sub"])
        self.assertEqual(callers["health_bar"], ["read_health_bar"])
        self.assertEqual(callers["shield_bar"], ["read_shield_bar"])
        self.assertEqual(callers["probe"], ["read_around_unknown"])
        self.assertEqual(len(health["calls"]), 7)

    def test_pipeline_parse_source_call_sites(self):
        path = ROOT / "codeatlas" / "pipeline.py"
        text = path.read_text(encoding="utf-8")
        info = analyze_file("codeatlas/pipeline.py", text)
        self.assertTrue(info["ok"])
        self.assertIsNone(info["error"])
        # Do NOT hard-code the line: find every textual ``parse_source(`` site.
        expected_lines = [
            line_number
            for line_number, line in enumerate(text.splitlines(), 1)
            if re.search(r"\bparse_source\s*\(", line)
        ]
        self.assertTrue(expected_lines)
        funcs = _by_key(info)
        top_level = {f["key"]: f for f in info["functions"]
                     if f["parent_key"] is None and not f["is_method"]
                     and f["qualname"] == f["key"]}
        for line_number in expected_lines:
            matching = [c for c in info["calls"]
                        if c["line"] == line_number
                        and c["callee_name"] == "parse_source"]
            self.assertTrue(matching,
                            "no parse_source call parsed on line %s" % line_number)
            for call in matching:
                self.assertNotEqual(call["caller_key"], "")
                self.assertIn(call["caller_key"], funcs)
                caller = funcs[call["caller_key"]]
                self.assertEqual(caller["qualname"], caller["key"])
                self.assertIsNone(caller["parent_key"])
                self.assertFalse(caller["is_method"])
                self.assertFalse(caller["is_nested"])
                self.assertEqual(call["caller_qualname"], caller["qualname"])
                self.assertLessEqual(caller["span"]["start_line"], line_number)
                self.assertGreaterEqual(caller["span"]["end_line"], line_number)
                self.assertIn(call["caller_key"], top_level)
        # Every AST Call node in this real module is represented exactly once.
        tree = ast.parse(text)
        self.assertEqual(len(info["calls"]), sum(
            isinstance(node, ast.Call) for node in ast.walk(tree)
        ))
        self.assertEqual(len(info["functions"]), sum(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            for node in ast.walk(tree)
        ))
        keys = {f["key"] for f in info["functions"]}
        for call in info["calls"]:
            self.assertTrue(call["caller_key"] == "" or call["caller_key"] in keys)
        self.assertGreaterEqual(len(info["functions"]), 10)

    def test_codeatlas_corpus_scale_validity_and_speed(self):
        paths = sorted((ROOT / "codeatlas").rglob("*.py"))
        self.assertGreaterEqual(len(paths), 20)
        started = time.perf_counter()
        infos = []
        total_functions = 0
        total_calls = 0
        for path in paths:
            rel = path.relative_to(ROOT).as_posix()
            text = path.read_text(encoding="utf-8")
            info = analyze_file(rel, text)
            infos.append((rel, info, text))
            self.assertTrue(info["ok"], "%s failed: %s" % (rel, info["error"]))
            total_functions += len(info["functions"])
            total_calls += len(info["calls"])
        elapsed = time.perf_counter() - started
        # Review baseline: 809 function definitions over 20 files, >400 calls.
        # Bounds are deliberately loose; only a sanity floor, never exact counts.
        self.assertGreaterEqual(total_functions, 500)
        self.assertGreater(total_calls, 400)
        self.assertLess(elapsed, 1.5,
                        "syntax analysis of codeatlas/ took %.3fs" % elapsed)

        for rel, info, text in infos:
            tree = ast.parse(text)
            expected_funcs = sum(
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                for node in ast.walk(tree)
            )
            expected_calls = sum(isinstance(node, ast.Call)
                                 for node in ast.walk(tree))
            self.assertEqual(len(info["functions"]), expected_funcs, rel)
            self.assertEqual(len(info["calls"]), expected_calls, rel)
            keys = [func["key"] for func in info["functions"]]
            self.assertEqual(len(keys), len(set(keys)), rel)
            key_set = set(keys)
            for func in info["functions"]:
                self.assertEqual(
                    set(func) >= {"key", "name", "qualname", "span", "parent_key",
                                  "class_name", "is_method", "is_nested",
                                  "is_async", "decorators", "params", "returns",
                                  "default_count"},
                    True, rel,
                )
                if func["parent_key"] is not None:
                    self.assertIn(func["parent_key"], key_set, rel)
                    self.assertLessEqual(
                        _by_key(info)[func["parent_key"]]["span"]["start_line"],
                        func["span"]["start_line"], rel,
                    )
                span = func["span"]
                self.assertLessEqual(span["start_line"], span["end_line"], rel)
                self.assertEqual(span["start_offset"], 0)
                self.assertEqual(span["end_offset"], 0)
            for call in info["calls"]:
                self.assertTrue(call["caller_key"] == ""
                                or call["caller_key"] in key_set, rel)
                self.assertEqual(call["col"], call["span"]["start_col"], rel)
                self.assertEqual(call["line"], call["span"]["start_line"], rel)
                self.assertEqual(call["end_line"], call["span"]["end_line"], rel)
                self.assertEqual(call["end_col"], call["span"]["end_col"], rel)
                self.assertEqual(call["span"]["start_offset"], 0)
                self.assertEqual(call["span"]["end_offset"], 0)
                self.assertIsInstance(call["has_star_args"], bool)
                self.assertIsInstance(call["has_kwargs"], bool)
            json.dumps(info)


class ImportResolutionTests(unittest.TestCase):
    maxDiff = None

    def test_resolve_absolute_caller_dir_root_and_suffix(self):
        source = (
            "from a import fee, bar as baz\n"
            "import x.y as xy\n"
            "from pkg import mod\n"
            "from pkg import something\n"
            "from pkg.mod import f\n"
            "from only import g\n"
        )
        known = [
            "a.py", "pkg/__init__.py", "pkg/mod.py", "x/y.py",
            "src/deep/only.py",
        ]
        imports = analyze_file("b.py", source)["imports"]
        results = resolve_import_targets("b.py", imports, known)
        self.assertEqual(len(results), 7)
        self.assertEqual([r["target_path"] for r in results], [
            "a.py", "a.py", "x/y.py", "pkg/mod.py",
            "pkg/__init__.py", "pkg/mod.py", "src/deep/only.py",
        ])
        self.assertEqual([r["name"] for r in results],
                         ["fee", "bar", "x.y", "mod", "something", "f", "g"])
        self.assertEqual([r["alias"] for r in results],
                         [None, "baz", "xy", None, None, None, None])
        self.assertEqual([r["module"] for r in results],
                         ["a", "a", "x.y", "pkg", "pkg", "pkg.mod", "only"])
        self.assertEqual([r["level"] for r in results], [0] * 7)
        self.assertEqual([r["kind"] for r in results],
                         ["from", "from", "import", "from", "from", "from", "from"])
        self.assertTrue(all(r["caller_path"] == "b.py" for r in results))
        for row in results:
            self.assertEqual(
                set(row),
                {"caller_path", "module", "name", "alias", "target_path",
                 "level", "kind"},
            )

        # 1) caller directory wins over project-root and suffix candidates.
        imports = analyze_file("codeatlas/x.py", "from a import fee\n")["imports"]
        chosen = resolve_import_targets(
            "codeatlas/x.py", imports,
            ["codeatlas/a.py", "a.py", "other/a.py"],
        )
        self.assertEqual(chosen[0]["target_path"], "codeatlas/a.py")
        # 2) no local a.py -> project-root a.py (not a deeper suffix match).
        root_choice = resolve_import_targets(
            "codeatlas/x.py", imports, ["a.py", "other/a.py"],
        )
        self.assertEqual(root_choice[0]["target_path"], "a.py")
        # 3) no local/root candidate -> unique suffix match anywhere.
        imports = analyze_file("codeatlas/x.py", "from only import g\n")["imports"]
        suffix_choice = resolve_import_targets(
            "codeatlas/x.py", imports, ["src/deep/only.py"],
        )
        self.assertEqual(suffix_choice[0]["target_path"], "src/deep/only.py")

        # Absolute package paths and import-kind package __init__ resolution.
        pkg_imports = analyze_file("codeatlas/__main__.py", (
            "from codeatlas.pipeline import parse_source\n"
            "import codeatlas.pipeline as pl\n"
            "from a.b import thing\n"
        ))["imports"]
        pkg_known = [
            "codeatlas/__init__.py", "codeatlas/pipeline.py",
            "a/b/__init__.py",
        ]
        pkg_results = resolve_import_targets("codeatlas/__main__.py",
                                             pkg_imports, pkg_known)
        self.assertEqual([r["target_path"] for r in pkg_results], [
            "codeatlas/pipeline.py", "codeatlas/pipeline.py",
            "a/b/__init__.py",
        ])

    def test_resolve_relative_and_package_init(self):
        known = [
            "codeatlas/__init__.py",
            "codeatlas/pipeline.py",
            "codeatlas/server.py",
            "codeatlas/sub/__init__.py",
            "codeatlas/sub/mod.py",
            "codeatlas/sub/util.py",
            "codeatlas/sub/deep/__init__.py",
            "codeatlas/sub/deep/leaf.py",
            "codeatlas/sub/pkg/__init__.py",
            "codeatlas/sub/pkg/inner.py",
            "codeatlas/pkg/__init__.py",
            "codeatlas/pkg/x.py",
        ]
        source = (
            "from . import util\n"
            "from .util import helper\n"
            "from .pkg import inner\n"
            "from .pkg import value\n"
            "from ..server import AppState\n"
            "from ..pipeline import build_snapshot\n"
            "from . import deep\n"
            "from .deep.leaf import go\n"
            "from ..sub.util import helper as h\n"
            "from .. import pipeline\n"
            "from . import *\n"
        )
        imports = analyze_file("codeatlas/sub/mod.py", source)["imports"]
        results = resolve_import_targets("codeatlas/sub/mod.py", imports, known)
        self.assertEqual([r["target_path"] for r in results], [
            "codeatlas/sub/util.py",
            "codeatlas/sub/util.py",
            "codeatlas/sub/pkg/inner.py",
            "codeatlas/sub/pkg/__init__.py",
            "codeatlas/server.py",
            "codeatlas/pipeline.py",
            "codeatlas/sub/deep/__init__.py",
            "codeatlas/sub/deep/leaf.py",
            "codeatlas/sub/util.py",
            "codeatlas/pipeline.py",
            "codeatlas/sub/__init__.py",
        ])
        self.assertEqual([r["level"] for r in results],
                         [1, 1, 1, 1, 2, 2, 1, 1, 2, 2, 1])
        self.assertEqual([r["name"] for r in results], [
            "util", "helper", "inner", "value", "AppState", "build_snapshot",
            "deep", "go", "helper", "pipeline", "*",
        ])
        self.assertEqual(results[8]["alias"], "h")

        # from . import missing -> package __init__ fallback (attribute import).
        imports = analyze_file("codeatlas/sub/mod.py",
                               "from . import missing\n")["imports"]
        fallback = resolve_import_targets(
            "codeatlas/sub/mod.py", imports,
            ["codeatlas/sub/__init__.py"],
        )
        self.assertEqual(fallback[0]["target_path"], "codeatlas/sub/__init__.py")

        # Package __init__ and submodule preference in a separate tree.
        app_known = [
            "app/__init__.py", "app/main.py",
            "app/pkg/__init__.py", "app/pkg/mod.py",
            "app/pkg/sub/__init__.py", "app/pkg/sub/deep.py",
            "a/b/__init__.py",
        ]
        app_source = (
            "from pkg import mod\n"
            "from pkg import value\n"
            "import pkg.sub.deep as d\n"
            "from a.b import x\n"
        )
        app_imports = analyze_file("app/main.py", app_source)["imports"]
        app_results = resolve_import_targets("app/main.py", app_imports, app_known)
        self.assertEqual([r["target_path"] for r in app_results], [
            "app/pkg/mod.py",
            "app/pkg/__init__.py",
            "app/pkg/sub/deep.py",
            "a/b/__init__.py",
        ])

    def test_resolve_ambiguity_never_guesses(self):
        cases = [
            (
                "codeatlas/x.py", "from a import fee\n",
                ["codeatlas/a.py", "codeatlas/a/__init__.py", "a.py"],
                "local file/package ambiguity (must not fall back to root)",
            ),
            (
                "codeatlas/x.py", "from only import g\n",
                ["one/only.py", "two/only.py"],
                "two suffix matches",
            ),
            (
                "codeatlas/x.py", "from a import fee\n",
                ["a.py", "a/__init__.py"],
                "root file/package ambiguity",
            ),
            (
                "codeatlas/sub/mod.py", "from . import thing\n",
                ["codeatlas/sub/thing.py", "codeatlas/sub/thing/__init__.py"],
                "relative submodule file/package ambiguity",
            ),
            (
                "codeatlas/sub/mod.py", "from . import missing\n",
                ["other/missing.py"],
                "relative imports do not fall back to suffix matches",
            ),
            (
                "b.py", "from ..x import y\n", ["x.py"],
                "relative level goes above the workspace root",
            ),
            (
                "b.py", "from nowhere import thing\n", ["a.py"],
                "missing module",
            ),
            (
                "b.py", "from a import fee\n", ["a.pyc", "a.pyi", "a.txt"],
                "non-Python known files are ignored",
            ),
            (
                "codeatlas/x.py", "import x.y as z\n",
                ["one/x/y.py", "two/x/y.py"],
                "ambiguous import kind",
            ),
            (
                "codeatlas/x.py", "from codeatlas.pipeline import f\n",
                ["other/codeatlas/pipeline.py", "src/codeatlas/pipeline.py"],
                "two suffix matches for a dotted module",
            ),
        ]
        for caller, source, known, label in cases:
            with self.subTest(label=label):
                imports = analyze_file(caller, source)["imports"]
                results = resolve_import_targets(caller, imports, known)
                self.assertEqual(len(results), 1)
                self.assertIsNone(results[0]["target_path"])
                self.assertEqual(results[0]["module"], imports[0]["module"])

        # With no known paths at all, every target is unresolved, not guessed.
        imports = analyze_file("b.py", "from a import fee\nimport x.y\n")["imports"]
        self.assertEqual(
            [r["target_path"] for r in resolve_import_targets("b.py", imports, [])],
            [None, None],
        )

    def test_resolve_normalizes_paths_ignores_non_python(self):
        imports = analyze_file("./codeatlas/x.py", (
            "from a import fee\n"
            "from pkg import mod\n"
            "import y.z as yz\n"
        ))["imports"]
        known = [
            "./codeatlas/a.py", "pkg\\__init__.py", "pkg/mod.py",
            "y/z.py", "docs/readme.txt", "y/z.pyi",
        ]
        results = resolve_import_targets("./codeatlas/x.py", imports, known)
        self.assertEqual([r["target_path"] for r in results],
                         ["codeatlas/a.py", "pkg/mod.py", "y/z.py"])
        self.assertEqual({r["caller_path"] for r in results},
                         {"codeatlas/x.py"})

        no_py = resolve_import_targets(
            "b.py",
            analyze_file("b.py", "from a import fee\n")["imports"],
            ["a.pyi", "a.txt", "notes/a.json"],
        )
        self.assertIsNone(no_py[0]["target_path"])

    def test_resolve_shape_and_order_for_multi_name_imports(self):
        imports = [
            {"kind": "from", "module": "m",
             "names": [{"name": "a", "alias": None},
                       {"name": "b", "alias": "bee"}], "level": 0},
            {"kind": "import", "module": "x",
             "names": [{"name": "x", "alias": None},
                       {"name": "y", "alias": "yy"}], "level": 0},
            {"kind": "from", "module": "missing",
             "names": [{"name": "z", "alias": None}], "level": 0},
        ]
        results = resolve_import_targets("caller.py", imports,
                                         ["m.py", "x.py", "y.py"])
        self.assertEqual([r["target_path"] for r in results],
                         ["m.py", "m.py", "x.py", "y.py", None])
        self.assertEqual([r["name"] for r in results], ["a", "b", "x", "y", "z"])
        self.assertEqual([r["alias"] for r in results],
                         [None, "bee", None, "yy", None])
        self.assertEqual([r["module"] for r in results],
                         ["m", "m", "x", "y", "missing"])
        self.assertEqual([r["kind"] for r in results],
                         ["from", "from", "import", "import", "from"])
        self.assertEqual([r["level"] for r in results], [0, 0, 0, 0, 0])
        self.assertEqual([r["caller_path"] for r in results], ["caller.py"] * 5)


class CallCandidateTests(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.path = "pkg/main.py"
        self.source = (
            "from .helpers import compute as run_it\n"
            "from . import pipeline\n"
            "import worker as w\n"
            "\n"
            "def local_helper(x):\n"
            "    return x\n"
            "\n"
            "class K:\n"
            "    def run(self):\n"
            "        return self.stop()\n"
            "    def stop(self):\n"
            "        return 1\n"
            "\n"
            "def caller():\n"
            "    local_helper(1)\n"
            "    run_it(2)\n"
            "    pipeline.build(3)\n"
            "    w.run(4)\n"
            "    external_unknown(5)\n"
        )
        self.info = analyze_file(self.path, self.source)
        self.known = [
            "pkg/__init__.py", "pkg/main.py", "pkg/helpers.py",
            "pkg/pipeline.py", "pkg/worker.py",
        ]
        self.symbols = {
            "compute": [{"path": "pkg/helpers.py", "name": "compute",
                         "key": "compute"}],
            "build": [{"path": "pkg/pipeline.py", "name": "build",
                       "key": "build"}],
            "run": [{"path": "pkg/worker.py", "name": "run", "key": "run"}],
            "external_unknown": [{"path": "other.py",
                                  "name": "external_unknown",
                                  "key": "external_unknown"}],
        }

    def _call(self, spelling):
        return [c for c in self.info["calls"]
                if c["callee_spelling"] == spelling][0]

    def test_candidates_local_explicit_import_module_attribute_and_unique_global(self):
        local = resolve_call_candidates(
            self._call("local_helper"), self.info, self.symbols, self.known)
        self.assertEqual(local["basis"], "local_definition")
        self.assertEqual(local["target_module"], "pkg/main.py")
        self.assertEqual(local["target_symbol"], "local_helper")
        self.assertEqual([c["key"] for c in local["candidates"]],
                         ["local_helper"])

        explicit = resolve_call_candidates(
            self._call("run_it"), self.info, self.symbols, self.known)
        self.assertEqual(explicit["basis"], "explicit_import")
        self.assertEqual(explicit["target_module"], "pkg/helpers.py")
        self.assertEqual(explicit["target_symbol"], "compute")
        self.assertEqual([c["key"] for c in explicit["candidates"]], ["compute"])

        module_attr = resolve_call_candidates(
            self._call("pipeline.build"), self.info, self.symbols, self.known)
        self.assertEqual(module_attr["basis"], "module_import_attribute")
        self.assertEqual(module_attr["target_module"], "pkg/pipeline.py")
        self.assertEqual(module_attr["target_symbol"], "build")
        self.assertEqual([c["key"] for c in module_attr["candidates"]], ["build"])

        aliased_module = resolve_call_candidates(
            self._call("w.run"), self.info, self.symbols, self.known)
        self.assertEqual(aliased_module["basis"], "module_import_attribute")
        self.assertEqual(aliased_module["target_module"], "pkg/worker.py")
        self.assertEqual(aliased_module["target_symbol"], "run")

        unique = resolve_call_candidates(
            self._call("external_unknown"), self.info, self.symbols, self.known)
        self.assertEqual(unique["basis"], "unique_global_name")
        self.assertEqual(unique["target_module"], "other.py")
        self.assertEqual(unique["target_symbol"], "external_unknown")
        self.assertEqual(len(unique["candidates"]), 1)

        # A single entity (not a list) is accepted as a simple mapping too.
        single = resolve_call_candidates(
            self._call("external_unknown"), self.info,
            {"external_unknown": {"path": "other.py",
                                  "name": "external_unknown"}},
            self.known,
        )
        self.assertEqual(single["basis"], "unique_global_name")
        self.assertEqual(len(single["candidates"]), 1)

    def test_candidates_self_methods_and_ambiguous_names(self):
        self_method = resolve_call_candidates(
            self._call("self.stop"), self.info, self.symbols, self.known)
        self.assertEqual(self_method["basis"], "local_definition")
        self.assertEqual(self_method["target_module"], "pkg/main.py")
        self.assertEqual(self_method["target_symbol"], "stop")
        self.assertEqual([c["key"] for c in self_method["candidates"]],
                         ["K.stop"])

        ambiguous = resolve_call_candidates(
            self._call("external_unknown"), self.info,
            {"external_unknown": [
                {"path": "one.py", "name": "external_unknown"},
                {"path": "two.py", "name": "external_unknown"},
            ]},
            self.known,
        )
        self.assertIsNone(ambiguous["basis"])
        self.assertIsNone(ambiguous["target_module"])
        self.assertIsNone(ambiguous["target_symbol"])
        self.assertEqual(ambiguous["candidates"], [])

        empty = resolve_call_candidates(
            {"callee_spelling": "nobody", "callee_name": "nobody",
             "is_attribute": False, "caller_key": "", "callee_base": None},
            {"path": "x.py", "functions": [], "classes": [], "imports": []},
            {}, [],
        )
        self.assertEqual(empty, {
            "target_module": None, "target_symbol": None,
            "basis": None, "candidates": [],
        })

        # Without known_paths, import evidence cannot name a target file.
        unresolved_import = resolve_call_candidates(
            self._call("run_it"), self.info, self.symbols, None)
        self.assertIsNone(unresolved_import["basis"])
        self.assertEqual(unresolved_import["candidates"], [])

    def test_candidates_alias_call_and_imported_submodule_attribute(self):
        source = (
            "from . import pipeline as pl\n"
            "from .helpers import helper as make\n"
            "def caller():\n"
            "    pl.build(1)\n"
            "    make(2)\n"
        )
        info = analyze_file("pkg/mod.py", source)
        known = ["pkg/__init__.py", "pkg/mod.py", "pkg/pipeline.py",
                 "pkg/helpers.py"]
        symbols = {
            "build": [{"path": "pkg/pipeline.py", "name": "build"}],
            "helper": [{"path": "pkg/helpers.py", "name": "helper"}],
        }
        calls = {c["callee_spelling"]: c for c in info["calls"]}
        attr = resolve_call_candidates(calls["pl.build"], info, symbols, known)
        self.assertEqual(attr["basis"], "module_import_attribute")
        self.assertEqual(attr["target_module"], "pkg/pipeline.py")
        self.assertEqual(attr["target_symbol"], "build")
        direct = resolve_call_candidates(calls["make"], info, symbols, known)
        self.assertEqual(direct["basis"], "explicit_import")
        self.assertEqual(direct["target_module"], "pkg/helpers.py")
        self.assertEqual(direct["target_symbol"], "helper")
        self.assertEqual([c["name"] for c in direct["candidates"]], ["helper"])


if __name__ == "__main__":
    unittest.main()
