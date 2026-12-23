import json
from pathlib import Path
import subprocess
import sys
import unittest

from semantic_core import Function, Program, Unsupported, analyze
from semantic_core.frontends import as_dict, c, from_json, load, python

ROOT = Path(__file__).absolute().parents[1]


class SharedSemantics(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = load(ROOT / "dispatch.c")
        cls.py = load(ROOT / "examples/dispatch.py")
        cls.ir = load(ROOT / "examples/logic.json")

    def test_three_paths_one_analysis(self):
        for p in (self.c, self.py, self.ir):
            with self.subTest(domain=p.domain):
                r = analyze(p, "same_result")
                self.assertEqual((r["status"], r["result"], r["effects"]),
                                 ("modeled", "(x * 2)", []))

    def test_six_c_entries(self):
        expected = {"fixed": "(x * 2)", "choice": "(flag ? (x * 2) : (x + 10))",
                    "split_choice": "(flag ? (x * 2) : (x + 10))",
                    "same_result": "(x * 2)", "split_same": "(x * 2)", "external": "$r1"}
        self.assertEqual({n: analyze(self.c, n)["result"] for n in expected}, expected)

    def test_export_import_is_lossless(self):
        for p in (self.c, self.py, self.ir):
            new = from_json(json.dumps(as_dict(p)))
            for entry in p.functions:
                self.assertEqual(analyze(p, entry), analyze(new, entry))

    def test_conditional_differs_from_unconditional(self):
        for p in (self.c, self.py):
            self.assertEqual(analyze(p, "choice")["result"], "(flag ? (x * 2) : (x + 10))")
            self.assertEqual(analyze(p, "fixed")["result"], "(x * 2)")

    def test_two_arithmetic_domains(self):
        a = c.parse("unsigned f(void) {return 4294967295u + 1u;}")
        b = python.parse("def f() -> int: return 4294967295 + 1")
        self.assertEqual(analyze(a, "f")["result"], "0")
        self.assertEqual(analyze(b, "f")["result"], "4294967296")

    def test_polynomial_identity(self):
        report = analyze(self.py, "square")
        self.assertEqual(report["result"], "((x + 1) * (x + 1))")
        self.assertTrue(any("多项式" in step for step in report["steps"]))
        c_program = c.parse("unsigned f(unsigned x, unsigned y) {"
                            "return (x+y)*(x-y) - (x*x-y*y);}")
        self.assertEqual(analyze(c_program, "f")["result"], "0")

    def test_ring_specific_proof(self):
        fn = Function({"x": "num"}, ["-", ["*", ["*", "x", 65536], 65536], 0])
        # The double multiplication is identically zero only modulo 2**32.
        self.assertEqual(analyze(Program("u32", {"f": fn}), "f")["result"], "0")
        self.assertNotEqual(analyze(Program("int", {"f": fn}), "f")["result"], "0")

    def test_near_miss_identity(self):
        p = python.parse('def f(x: int, b: bool) -> int: '
                         'return (x + 1) * (x + 1) if b else x * x + 2 * x')
        self.assertIn("?", analyze(p, "f")["result"])

    def test_polynomial_with_effects(self):
        p = python.parse('def f(x: int, r: "Rule") -> int: return (r(x)+1) - (1+r(x))')
        r = analyze(p, "f")
        self.assertNotEqual(r["result"], "0")
        self.assertEqual(len(r["effects"]), 2)

    def test_repeat_call_is_not_a_repeat_value(self):
        a = analyze(self.py, "called_twice")
        b = analyze(self.py, "called_once")
        self.assertEqual((a["result"], len(a["effects"])), ("($r1 - $r2)", 2))
        self.assertEqual((b["result"], len(b["effects"])), ("0", 1))
        self.assertEqual((a["status"], b["status"]), ("partial", "partial"))

    def test_effect_survives_constant_result(self):
        r = analyze(self.py, "keep_effect")
        self.assertEqual((r["status"], r["result"]), ("partial", "0"))
        self.assertEqual(r["effects"][0]["when"], ["flag"])
        self.assertEqual(r["effects"][0]["call"], "rule(x)")

    def test_effects_survive_equal_branches(self):
        p = python.parse('def f(b: bool, r: "Rule", x: int) -> int: return 0 if b else 0 * r(x)')
        r = analyze(p, "f")
        self.assertEqual(r["result"], "0")
        self.assertEqual(r["effects"][0]["when"], ["!b"])

    def test_binding_is_local_and_explicit(self):
        for p in (self.c, self.py):
            a = analyze(p, "external")
            b = analyze(p, "external", {"rule": "twice"})
            self.assertEqual(a["status"], "partial")
            self.assertEqual(b["result"], "(x * 2)")
            self.assertIn("twice", b["assumptions"][-1])
            self.assertEqual(analyze(p, "external"), a)
            with self.assertRaises(Unsupported):
                analyze(p, "external", {"rule": "choice"})

    def test_call_by_value(self):
        p = python.parse('def g(x: int) -> int: return x + x\n'
                         'def f(rule: "Rule", x: int) -> int: return g(rule(x))')
        r = analyze(p, "f")
        self.assertEqual((r["result"], len(r["effects"])), ("($r1 * 2)", 1))

    def test_recursive_summary_keeps_remaining_call(self):
        p = python.parse("def f(x: int) -> int: return f(x) * 0")
        r = analyze(p, "f")
        self.assertEqual((r["status"], r["result"]), ("partial", "0"))
        self.assertEqual(r["effects"][0]["reason"], "递归调用")

    def test_unknown_loop_is_not_dead(self):
        p = python.parse("def f(x: int) -> int:\n    while x: x -= 1\n    return 0")
        self.assertEqual(analyze(p, "f")["status"], "unknown")
        self.assertIsNone(analyze(p, "f")["result"])

    def test_no_evaluation_of_python_input(self):
        with self.assertRaises(Unsupported):
            python.parse('raise RuntimeError("target was executed")')
        p = python.parse('def f() -> int: return __import__("os").getpid()')
        self.assertEqual(analyze(p, "f")["status"], "unknown")

    def test_wrong_types_rejected(self):
        with self.assertRaises(Unsupported):
            python.parse('def f(x: float) -> int: return x - x')
        with self.assertRaises(Unsupported):
            c.parse('int f(int x) {return x+x;}')
        with self.assertRaises(Unsupported):
            c.parse('unsigned f(volatile unsigned x) {return x+x;}')
        with self.assertRaises(Unsupported):
            c.parse('#include <stdio.h>\nunsigned f(void){return 0u;}')
        p = python.parse('def f(x: bool) -> int: return x + x')
        self.assertEqual(analyze(p, "f")["status"], "unknown")

    def test_unknown_body_does_not_block_other_entries(self):
        p = c.parse('unsigned f(unsigned x) {return x / x;} unsigned g(unsigned x){return x;}')
        self.assertEqual(analyze(p, "f")["status"], "unknown")
        self.assertEqual(analyze(p, "g")["result"], "x")

    def test_unbound_local_does_not_resolve_as_global(self):
        p = python.parse('def f(x: int) -> int: return x\n'
                         'def g(x: int) -> int:\n    v = f(x)\n    f = x\n    return v')
        self.assertEqual(analyze(p, "g")["status"], "unknown")

    def test_other_frontend_and_unknown_operation(self):
        p = Program("int", {"a": Function({"x": "num"}, ["let", "y", "x", ["+", "y", 0]]),
                            "b": Function({}, ["unmodeled", 42])})
        self.assertEqual(analyze(p, "a")["result"], "x")
        self.assertEqual(analyze(p, "b")["status"], "unknown")

    def test_invalid_json_rejected(self):
        for s in ('{"version": 1, "version": 2}', '{}', '[]'):
            with self.assertRaises(Unsupported):
                from_json(s)
        data = as_dict(self.ir)
        data["functions"]["twice"]["effects"] = ["write"]
        with self.assertRaises(Unsupported):
            from_json(json.dumps(data))

    def test_cli(self):
        output = subprocess.check_output(
            [sys.executable, "-m", "semantic_core", "dispatch.c", "external", "--json",
             "--assume", "rule=bonus"], cwd=ROOT, text=True)
        self.assertEqual(json.loads(output)[0]["result"], "(x + 10)")


if __name__ == "__main__":
    unittest.main()
