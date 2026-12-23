"""Tests for the static ARM64 / x86-64 assembly frontend.

Run with either::

    python3 -m unittest tests.test_asm -v
    python3 -m unittest discover -s tests -p 'test_asm.py' -v

Only the standard library is used.  No target program is ever executed and no
network access is made; every expectation below is derived from the checked-in
``.s`` / ``.lst`` reference builds and the static semantics in
``docs/INTERNAL_CONTRACT.md`` §6.
"""

import hashlib
import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from codeatlas import asm_frontend  # noqa: E402

ASM_DIR = ROOT / "fixtures" / "asm"
MANIFEST = json.loads((ASM_DIR / "manifest.json").read_text(encoding="utf-8"))
BUILD_IDS = ("x86_64-o0", "x86_64-o2", "arm64-o0", "arm64-o2")
O0_IDS = ("x86_64-o0", "arm64-o0")
O2_IDS = ("x86_64-o2", "arm64-o2")

# Signatures exactly as the pipeline derives them from dispatch.c.
SIGNATURES = {
    "fixed": {"params": [{"name": "x", "kind": "num"}], "result": "num"},
    "twice": {"params": [{"name": "x", "kind": "num"}], "result": "num"},
    "bonus": {"params": [{"name": "x", "kind": "num"}], "result": "num"},
    "sum": {"params": [{"name": "x", "kind": "num"}], "result": "num"},
    "apply": {"params": [{"name": "rule", "kind": "callback"},
                         {"name": "x", "kind": "num"}], "result": "num"},
    "choice": {"params": [{"name": "flag", "kind": "bool"},
                          {"name": "x", "kind": "num"}], "result": "num"},
    "external": {"params": [{"name": "rule", "kind": "callback"},
                            {"name": "x", "kind": "num"}], "result": "num"},
    "same_result": {"params": [{"name": "flag", "kind": "bool"},
                               {"name": "x", "kind": "num"}], "result": "num"},
    "split_choice": {"params": [{"name": "flag", "kind": "bool"},
                                {"name": "x", "kind": "num"}], "result": "num"},
    "split_same": {"params": [{"name": "flag", "kind": "bool"},
                              {"name": "x", "kind": "num"}], "result": "num"},
}

O0_FUNCTIONS = {
    "fixed", "apply", "twice", "choice", "bonus", "external",
    "same_result", "sum", "split_choice", "split_same",
}
O2_FUNCTIONS = {
    "fixed", "twice", "choice", "bonus", "external",
    "same_result", "sum", "split_choice", "split_same",
}

EXPECTED_RESULTS = {
    "fixed": "(x * 2)",
    "twice": "(x * 2)",
    "bonus": "(x + 10)",
    "sum": "(x * 2)",
    "apply": "$r1",
    "choice": "(flag ? (x * 2) : (x + 10))",
    "external": "$r1",
    "same_result": "(x * 2)",
    "split_choice": "(flag ? (x * 2) : (x + 10))",
    "split_same": "(x * 2)",
}
PARTIAL_FUNCTIONS = {"apply", "external"}

ENTRY_ADDRESSES = {
    "x86_64-o0": {
        "fixed": 0x0, "apply": 0x20, "twice": 0x40, "choice": 0x50, "bonus": 0x90,
        "external": 0xA0, "same_result": 0xD0, "sum": 0x110,
        "split_choice": 0x120, "split_same": 0x170,
    },
    "x86_64-o2": {
        "fixed": 0x0, "twice": 0x10, "choice": 0x20, "bonus": 0x40,
        "external": 0x50, "same_result": 0x60, "sum": 0x80,
        "split_choice": 0x90, "split_same": 0xB0,
    },
    "arm64-o0": {
        "fixed": 0x0, "apply": 0x2C, "twice": 0x58, "choice": 0x70, "bonus": 0xB8,
        "external": 0xD0, "same_result": 0xFC, "sum": 0x144,
        "split_choice": 0x160, "split_same": 0x1C0,
    },
    "arm64-o2": {
        "fixed": 0x0, "twice": 0x8, "choice": 0x10, "bonus": 0x30,
        "external": 0x38, "same_result": 0x44, "sum": 0x64,
        "split_choice": 0x6C, "split_same": 0x80,
    },
}

ALLOWED_OP_KINDS = {"compute", "select", "transfer", "call", "return", "unknown"}
X86_ALIASES = {"jmpq": "jmp", "callq": "call", "retq": "ret",
               "pushq": "push", "popq": "pop"}


def _mnemonic(text):
    return text.split()[0].lower()


def _listing_rows(listing_text):
    """address -> list of instruction mnemonics in an otool -tvV listing."""

    rows = {}
    for line in listing_text.splitlines():
        m = re.match(r"^([0-9a-fA-F]{16})\t(.*)$", line)
        if not m:
            continue
        addr = int(m.group(1), 16)
        rest = m.group(2).split(";")[0].strip()
        if not rest:
            continue
        mnem = _mnemonic(rest)
        rows.setdefault(addr, []).append(mnem)
    return rows


def _ops(record, address):
    return [op for op in record["operations"] if op["address"] == address]


def _op_with(record, needle, address=None):
    hits = [op for op in record["operations"] if needle in op["label"]]
    if address is not None:
        hits = [op for op in hits if op["address"] == address]
    return hits


def _transfer_by_target(record, target, entries=None):
    hits = [t for t in record["transfers"] if t.get("target") == target]
    if entries is not None:
        hits = [t for t in hits if entries in t.get("entries", [])]
    return hits


def _ctx_by_target(record, target):
    return [c for c in record.get("call_contexts", []) if c.get("target") == target]


def _insert_after(asm_text, function_label, anchor, new_line):
    """Insert one line right after ``anchor`` inside a function region."""

    lines = asm_text.splitlines(keepends=True)
    start = next(i for i, line in enumerate(lines) if line.startswith(function_label + ":"))
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if (re.match(r"^[A-Za-z_.$][\w.$]*:", lines[i])
                and not lines[i].startswith("L")):
            end = i
            break
    region = lines[start:end]
    idx = next(i for i, line in enumerate(region) if anchor in line)
    region.insert(idx + 1, new_line + "\n")
    lines[start:end] = region
    return "".join(lines)


_TOKEN_RE = re.compile(
    r"\s*(>>s|>>|<<|!=|==|<=|>=|&&|\|\||[()?:!<>&|^+*\-]|[A-Za-z_]\w*|\d+)")


class _ExprParser:
    """Tiny evaluator for the result expressions emitted by the frontend.

    It exists only to check that the printed expression means the u32 formula we
    expect (e.g. ``(x * 2)`` at ``x = 2**31`` is 0); it never executes any target
    program or Python source from the fixtures.
    """

    def __init__(self, text):
        self.tokens = _TOKEN_RE.findall(text)
        self.i = 0

    def peek(self):
        return self.tokens[self.i] if self.i < len(self.tokens) else None

    def take(self, expected=None):
        tok = self.peek()
        if expected is not None and tok != expected:
            raise AssertionError("expected %r, got %r in %r" % (expected, tok, self.tokens))
        self.i += 1
        return tok

    def parse(self):
        value = self.expr()
        if self.i != len(self.tokens):
            raise AssertionError("unconsumed tokens: %r" % self.tokens[self.i:])
        return value

    def expr(self):
        cond = self.comparison()
        if self.peek() == "?":
            self.take("?")
            yes = self.expr()
            self.take(":")
            no = self.expr()
            return ("if", cond, yes, no)
        return cond

    def comparison(self):
        left = self.additive()
        if self.peek() in ("==", "!=", "<", ">", "<=", ">="):
            op = self.take()
            right = self.additive()
            return ("cmp", op, left, right)
        return left

    def additive(self):
        value = self.multiplicative()
        while self.peek() in ("+", "-"):
            op = self.take()
            value = ("bin", op, value, self.multiplicative())
        return value

    def multiplicative(self):
        value = self.unary()
        while self.peek() in ("*", "&", "|", "^", ">>", ">>s", "<<"):
            op = self.take()
            value = ("bin", op, value, self.unary())
        return value

    def unary(self):
        if self.peek() == "!":
            self.take("!")
            return ("not", self.unary())
        if self.peek() == "-":
            self.take("-")
            return ("neg", self.unary())
        return self.primary()

    def primary(self):
        tok = self.take()
        if tok == "(":
            value = self.expr()
            self.take(")")
            return value
        if tok.isdigit():
            return int(tok)
        if tok == "true":
            return True
        if tok == "false":
            return False
        if tok in ("sext8", "sext16", "sext32"):
            self.take("(")
            arg = self.expr()
            self.take(")")
            return ("sext", int(tok[4:]), arg)
        return ("var", tok)


def _eval_expr(text, env, bits=32):
    """Evaluate an emitted expression in ``bits``-bit unsigned arithmetic.

    Supports arithmetic, comparisons, shifts and the frontend's ``sextN(x)``
    node so the tests can check both 32-bit and 64-bit semantics numerically.
    """

    mask = (1 << bits) - 1

    def ev(node):
        if isinstance(node, (int, bool)):
            return node
        tag = node[0]
        if tag == "var":
            return env[node[1]]
        if tag == "not":
            return not ev(node[1])
        if tag == "neg":
            return (-ev(node[1])) & mask
        if tag == "if":
            return ev(node[2]) if ev(node[1]) else ev(node[3])
        if tag == "sext":
            frm = node[1]
            v = ev(node[2]) & ((1 << frm) - 1)
            if v & (1 << (frm - 1)):
                v -= 1 << frm
            return v & mask
        if tag == "bin":
            a, b = ev(node[2]), ev(node[3])
            if node[1] == "+":
                return (a + b) & mask
            if node[1] == "-":
                return (a - b) & mask
            if node[1] == "*":
                return (a * b) & mask
            if node[1] == "&":
                return a & b
            if node[1] == "|":
                return a | b
            if node[1] == "^":
                return a ^ b
            if node[1] == "<<":
                return (a << b) & mask
            if node[1] == ">>":
                return (a & mask) >> b
            if node[1] == ">>s":
                signed = a & mask
                if signed & (1 << (bits - 1)):
                    signed -= 1 << bits
                return (signed >> b) & mask
            raise AssertionError("unknown binary op %r" % node[1])
        if tag == "cmp":
            a, b = ev(node[2]), ev(node[3])
            return {"==": a == b, "!=": a != b, "<": a < b,
                    ">": a > b, "<=": a <= b, ">=": a >= b}[node[1]]
        raise AssertionError("unknown node %r" % (node,))

    return ev(_ExprParser(text).parse())


class ManifestTests(unittest.TestCase):
    def test_manifest_hashes_match_checked_in_artifacts(self):
        self.assertEqual(MANIFEST["schema_version"], 1)
        self.assertEqual(MANIFEST["source"], "dispatch.c")
        source = (ROOT / "dispatch.c").read_bytes()
        self.assertEqual(hashlib.sha256(source).hexdigest(), MANIFEST["source_hash"])
        self.assertEqual({b["id"] for b in MANIFEST["builds"]}, set(BUILD_IDS))
        for build in MANIFEST["builds"]:
            with self.subTest(build=build["id"]):
                obj = (ROOT / build["object"]).read_bytes()
                self.assertEqual(hashlib.sha256(obj).hexdigest(), build["object_hash"])
                self.assertEqual(build["source_hash"], MANIFEST["source_hash"])
                self.assertTrue((ROOT / build["assembly"]).is_file())
                self.assertTrue((ROOT / build["listing"]).is_file())
                self.assertIn("clang", build["compiler"])
                self.assertIn("-O", build["flags"])
                self.assertIn(build["optimization"], build["flags"])

    def test_configuration_matrix(self):
        pairs = {(b["architecture"], b["optimization"]) for b in MANIFEST["builds"]}
        self.assertEqual(pairs, {("x86_64", "O0"), ("x86_64", "O2"),
                                 ("arm64", "O0"), ("arm64", "O2")})


class FrontendTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.builds = {b["id"]: b for b in MANIFEST["builds"]}
        cls.asm = {bid: (ROOT / cls.builds[bid]["assembly"]).read_text(encoding="utf-8")
                   for bid in BUILD_IDS}
        cls.listing = {bid: (ROOT / cls.builds[bid]["listing"]).read_text(encoding="utf-8")
                       for bid in BUILD_IDS}
        cls.outputs = {
            bid: asm_frontend.analyze_build(cls.builds[bid], cls.asm[bid],
                                            cls.listing[bid], SIGNATURES)
            for bid in BUILD_IDS
        }
        cls.outputs_no_sig = {
            bid: asm_frontend.analyze_build(cls.builds[bid], cls.asm[bid], cls.listing[bid])
            for bid in BUILD_IDS
        }
        # No signatures, no listing: the stand-alone .s case from §6.
        cls.outputs_no_listing = {
            bid: asm_frontend.analyze_build(cls.builds[bid], cls.asm[bid], None)
            for bid in BUILD_IDS
        }

    # -- contract shape ---------------------------------------------------

    def test_top_level_shape_and_build_metadata(self):
        for bid in BUILD_IDS:
            out = self.outputs[bid]
            with self.subTest(build=bid):
                self.assertEqual(set(out), {"build", "functions", "diagnostics", "capabilities"})
                self.assertEqual(set(out["build"]), {
                    "id", "architecture", "optimization", "object_hash",
                    "compiler", "flags", "section"})
                meta = self.builds[bid]
                self.assertEqual(out["build"]["id"], bid)
                self.assertEqual(out["build"]["architecture"], meta["architecture"])
                self.assertEqual(out["build"]["optimization"], meta["optimization"])
                self.assertEqual(out["build"]["object_hash"], meta["object_hash"])
                self.assertEqual(out["build"]["compiler"], meta["compiler"])
                self.assertEqual(out["build"]["flags"], meta["flags"])
                self.assertEqual(out["build"]["section"], "__TEXT,__text")
                self.assertTrue(out["diagnostics"])
                self.assertIsInstance(out["capabilities"], dict)

    def test_function_names_and_counts(self):
        for bid in BUILD_IDS:
            expected = O0_FUNCTIONS if bid in O0_IDS else O2_FUNCTIONS
            got = set(self.outputs[bid]["functions"])
            with self.subTest(build=bid):
                self.assertEqual(got, expected)
                self.assertEqual(len(got), 10 if bid in O0_IDS else 9)
                self.assertNotIn("apply", got if bid in O2_IDS else set())

    def test_every_function_has_the_contract_fields(self):
        function_keys = {
            "name", "entry_address", "entry_hex", "span", "status", "result",
            "result_kind", "params", "summary", "steps", "assumptions", "unknowns",
            "effects", "operations", "transfers", "calls", "reads", "writes", "tags",
        }
        span_keys = {"start_line", "start_col", "end_line", "end_col",
                     "address", "address_hex", "section"}
        for bid in BUILD_IDS:
            for name, rec in self.outputs[bid]["functions"].items():
                with self.subTest(build=bid, function=name):
                    self.assertTrue(function_keys <= set(rec),
                                    "missing keys: %s" % sorted(function_keys - set(rec)))
                    self.assertEqual(set(rec["span"]), span_keys)
                    self.assertEqual(rec["name"], name)
                    self.assertEqual(rec["result_kind"], "num")
                    self.assertIn(rec["status"], {"modeled", "partial", "unknown"})
                    self.assertIsInstance(rec["summary"], str)
                    self.assertTrue(rec["summary"])
                    self.assertIsInstance(rec["steps"], list)
                    self.assertIsInstance(rec["assumptions"], list)
                    self.assertIsInstance(rec["unknowns"], list)
                    self.assertIsInstance(rec["reads"], list)
                    self.assertIsInstance(rec["writes"], list)
                    self.assertIsInstance(rec["effects"], list)
                    self.assertIsInstance(rec["tags"], list)
                    for p in rec["params"]:
                        self.assertTrue({"name", "kind", "register"} <= set(p))
                        self.assertIn(p["kind"], {"num", "bool", "callback"})
                    for op in rec["operations"]:
                        self.assertIn(op["kind"], ALLOWED_OP_KINDS)
                        self.assertTrue({"kind", "address", "address_hex", "line",
                                         "col", "label", "detail", "condition"} <= set(op))
                        self.assertIsInstance(op["condition"], list)
                    for t in rec["transfers"]:
                        self.assertTrue({"address", "address_hex", "via", "entries",
                                         "condition", "target", "certainty"} <= set(t))
                        self.assertIsInstance(t["via"], list)
                        self.assertIsInstance(t["entries"], list)
                        self.assertTrue(t["via"])
                        self.assertTrue(t["entries"])
                    for c in rec["calls"]:
                        self.assertTrue({"target", "address", "condition", "kind",
                                         "certainty"} <= set(c))
                    for c in rec.get("call_contexts", []):
                        self.assertTrue({"address", "address_hex", "via", "entries",
                                         "condition", "target", "certainty"} <= set(c))
                        self.assertIsInstance(c["via"], list)
                        self.assertEqual(c["entries"], [name])

    def test_output_is_json_serialisable_and_lossless(self):
        for bid in BUILD_IDS:
            out = self.outputs[bid]
            raw = json.dumps(out, ensure_ascii=False)
            self.assertEqual(json.loads(raw), out)
            self.assertNotIn("\u0000", raw)

    def test_span_matches_entry_and_instructions(self):
        for bid in BUILD_IDS:
            lines = self.asm[bid].splitlines()
            for name, rec in self.outputs[bid]["functions"].items():
                with self.subTest(build=bid, function=name):
                    self.assertEqual(rec["span"]["address"], rec["entry_address"])
                    self.assertEqual(rec["span"]["address_hex"], rec["entry_hex"])
                    self.assertEqual(rec["span"]["start_col"], 1)
                    self.assertEqual(rec["span"]["section"], "__TEXT,__text")
                    self.assertLessEqual(rec["span"]["start_line"], rec["span"]["end_line"])
                    label_line = lines[rec["span"]["start_line"] - 1]
                    self.assertIn(":", label_line)
                    for op in rec["operations"]:
                        self.assertGreaterEqual(op["line"], rec["span"]["start_line"])
                        self.assertLessEqual(op["line"], rec["span"]["end_line"])
                        src_line = lines[op["line"] - 1]
                        self.assertIn(op["label"].split()[0], src_line)
                        self.assertEqual(op["col"], 2)  # clang .s uses one leading tab

    def test_capability_counts_and_fixture_diagnostics(self):
        for bid in BUILD_IDS:
            out = self.outputs[bid]
            caps = out["capabilities"]
            with self.subTest(build=bid):
                self.assertEqual(caps["architecture"], self.builds[bid]["architecture"])
                self.assertIsInstance(caps["parsed_instructions"], int)
                self.assertIsInstance(caps["interpreted_instructions"], int)
                self.assertEqual(caps["unsupported"], [])
                op_count = sum(len(r["operations"]) for r in out["functions"].values())
                self.assertEqual(caps["parsed_instructions"], op_count)
                self.assertEqual(caps["interpreted_instructions"], op_count)
                self.assertGreater(op_count, 0)
                codes = {d.get("code") for d in out["diagnostics"]}
                self.assertIn("asm-listing-addresses", codes)
                self.assertIn("asm-signatures", codes)
                self.assertFalse([d for d in out["diagnostics"]
                                  if d.get("severity") in ("warning", "error")])
                # Every fixture instruction is supported.
                for rec in out["functions"].values():
                    self.assertNotIn("unknown", [op["kind"] for op in rec["operations"]])

    # -- real addresses ----------------------------------------------------

    def test_entry_addresses_match_listing(self):
        for bid in BUILD_IDS:
            expected = ENTRY_ADDRESSES[bid]
            for name, rec in self.outputs[bid]["functions"].items():
                with self.subTest(build=bid, function=name):
                    self.assertEqual(rec["entry_address"], expected[name])
                    self.assertEqual(rec["entry_hex"], hex(expected[name]))
                    self.assertEqual(rec["span"]["address"], expected[name])
                    self.assertEqual(rec["span"]["address_hex"], hex(expected[name]))
                    self.assertIsNotNone(rec["entry_address"])

    def test_all_operation_addresses_are_real_listing_rows(self):
        for bid in BUILD_IDS:
            rows = _listing_rows(self.listing[bid])
            for name, rec in self.outputs[bid]["functions"].items():
                for op in rec["operations"]:
                    with self.subTest(build=bid, function=name, label=op["label"]):
                        self.assertIsNotNone(op["address"])
                        self.assertEqual(op["address_hex"], hex(op["address"]))
                        self.assertIn(op["address"], rows)
                        got = op["label"].split()[0].lower()
                        expected_mnems = rows[op["address"]]
                        normalised = X86_ALIASES.get(got, got)
                        self.assertIn(normalised, [X86_ALIASES.get(m, m)
                                                   for m in expected_mnems])

    def test_required_real_addresses(self):
        cases = [
            ("arm64-o2", "same_result", "csel", [0x58]),
            ("arm64-o2", "same_result", "br x2", [0x60]),
            ("arm64-o2", "split_same", "lsl", [0x80]),
            ("x86_64-o2", "same_result", "cmovneq", [0x74]),
            ("x86_64-o2", "same_result", "jmpq", [0x7B]),
            ("x86_64-o2", "split_same", "leal", [0xB4]),
            ("arm64-o0", "same_result", "csel", [0x12C]),
            ("arm64-o0", "same_result", "bl _apply", [0x134]),
            ("arm64-o0", "apply", "blr", [0x48]),
            ("x86_64-o0", "same_result", "cmovneq", [0xF7]),
            ("x86_64-o0", "same_result", "callq _apply", [0xFE]),
            ("x86_64-o0", "apply", "callq *%rax", [0x36]),
            ("arm64-o0", "split_same", "bl _apply", [0x1EC, 0x204]),
            ("x86_64-o0", "split_choice", "callq _apply", [0x143, 0x157]),
            ("arm64-o0", "split_choice", "bl _apply", [0x18C, 0x1A4]),
            ("x86_64-o0", "split_same", "callq _apply", [0x193, 0x1A7]),
        ]
        for bid, fn, label, expected in cases:
            rec = self.outputs[bid]["functions"][fn]
            got = sorted(op["address"] for op in rec["operations"]
                         if op["label"] == label or op["label"].startswith(label))
            if len(expected) == 1:
                # "blr" also matches "blr x8"; cmovneq etc. are unique.
                got = got[:1] if got else got
            with self.subTest(build=bid, function=fn, label=label):
                self.assertEqual(got, expected)

    def test_key_instruction_lines_and_kinds(self):
        cases = [
            ("arm64-o2", "same_result", "csel x2, x9, x8, ne", 73, "select", 0x58),
            ("arm64-o2", "same_result", "br x2", 75, "transfer", 0x60),
            ("arm64-o2", "split_same", "lsl w0, w1, #1", 105, "compute", 0x80),
            ("x86_64-o2", "same_result", "cmovneq %rax, %rcx", 97, "select", 0x74),
            ("x86_64-o2", "same_result", "jmpq *%rcx", 100, "transfer", 0x7B),
            ("x86_64-o2", "split_same", "leal (%rsi,%rsi), %eax", 148, "compute", 0xB4),
            ("arm64-o0", "same_result", "csel x0, x8, x9, ne", 139, "select", 0x12C),
            ("arm64-o0", "same_result", "bl _apply", 141, "call", 0x134),
            ("arm64-o0", "apply", "blr x8", 38, "call", 0x48),
            ("x86_64-o0", "same_result", "cmovneq %rax, %rdi", 142, "select", 0xF7),
            ("x86_64-o0", "same_result", "callq _apply", 144, "call", 0xFE),
            ("x86_64-o0", "apply", "callq *%rax", 37, "call", 0x36),
        ]
        for bid, fn, label, line, kind, address in cases:
            rec = self.outputs[bid]["functions"][fn]
            hits = [op for op in rec["operations"]
                    if op["label"] == label and op["address"] == address]
            with self.subTest(build=bid, function=fn, label=label):
                self.assertEqual(len(hits), 1)
                op = hits[0]
                self.assertEqual(op["line"], line)
                self.assertEqual(op["kind"], kind)
                self.assertEqual(op["address_hex"], hex(address))

    def test_arm64_relocation_placeholder_is_not_a_self_loop(self):
        for bid in ("arm64-o0",):
            out = self.outputs[bid]
            # otool prints the bl at 0x134 as "bl 0x134"; the real target is apply@0x2c.
            sm = out["functions"]["same_result"]
            self.assertEqual(sm["calls"][0]["target"], "apply")
            self.assertEqual(sm["calls"][0]["address"], 0x134)
            self.assertNotIn("same_result", [t["target"] for t in sm["transfers"]])
            self.assertFalse(any(t["target"] == "same_result" for t in sm["transfers"]))
            apply = out["functions"]["apply"]
            self.assertEqual(apply["entry_address"], 0x2C)
            # The only transfer/call target in apply is a callback, not itself.
            self.assertIsNone(apply["calls"][0]["target"])
            self.assertTrue(any(d["code"] == "asm-arm64-relocation-symbols"
                                for d in out["diagnostics"]))

    # -- core semantics ----------------------------------------------------

    def test_all_entry_results_and_statuses(self):
        for bid in BUILD_IDS:
            fns = self.outputs[bid]["functions"]
            for name, rec in fns.items():
                with self.subTest(build=bid, function=name):
                    self.assertEqual(rec["result"], EXPECTED_RESULTS[name])
                    expected_status = "partial" if name in PARTIAL_FUNCTIONS else "modeled"
                    self.assertEqual(rec["status"], expected_status)
            self.assertEqual(fns["same_result"]["result"], "(x * 2)")
            self.assertEqual(fns["split_same"]["result"], "(x * 2)")
            self.assertEqual(fns["choice"]["result"],
                             "(flag ? (x * 2) : (x + 10))")
            self.assertEqual(fns["split_choice"]["result"],
                             "(flag ? (x * 2) : (x + 10))")

    def test_same_result_and_split_same_are_double_in_u32(self):
        for bid in BUILD_IDS:
            fns = self.outputs[bid]["functions"]
            for name in ("same_result", "split_same", "fixed", "twice", "sum"):
                with self.subTest(build=bid, function=name):
                    self.assertEqual(fns[name]["result"], "(x * 2)")
                    self.assertEqual(fns[name]["status"], "modeled")
                    self.assertIn("returns_double", fns[name]["tags"])
            self.assertEqual(fns["bonus"]["result"], "(x + 10)")

    def test_o2_same_result_has_conditional_tail_transfers_and_no_apply(self):
        for bid, transfer_addr, select_addr in (
                ("arm64-o2", 0x60, 0x58), ("x86_64-o2", 0x7B, 0x74)):
            out = self.outputs[bid]
            rec = out["functions"]["same_result"]
            with self.subTest(build=bid):
                self.assertEqual(rec["calls"], [])
                self.assertEqual(len(rec["transfers"]), 2)
                by_target = {t["target"]: t for t in rec["transfers"]}
                self.assertEqual(set(by_target), {"twice", "sum"})
                self.assertEqual(by_target["twice"]["condition"], ["flag"])
                self.assertEqual(by_target["sum"]["condition"], ["!flag"])
                for target, t in by_target.items():
                    self.assertEqual(t["address"], transfer_addr)
                    self.assertEqual(t["address_hex"], hex(transfer_addr))
                    self.assertEqual(t["target_kind"], "tail_call")
                    self.assertEqual(t["certainty"], "conditional")
                    self.assertEqual(t["closure"], "conditional")
                    self.assertEqual(t["entries"], ["same_result"])
                    self.assertTrue(t["via"])
                self.assertIn("returns_double", rec["tags"])
                self.assertIn("conditional_target", rec["tags"])
                self.assertIn("tail_transfer", rec["tags"])
                self.assertNotIn("apply", rec["tags"])
                sel = _ops(rec, select_addr)[0]
                self.assertEqual(sel["kind"], "select")
                self.assertEqual(sel["targets"], ["twice", "sum"])
                self.assertIn("flag", sel["condition"])
                tr = _ops(rec, transfer_addr)[0]
                self.assertEqual(tr["kind"], "transfer")
                self.assertEqual(tr["targets"], ["twice", "sum"])
                self.assertEqual(tr["transfer_kind"], "tail_call")
                self.assertIn("flag", tr["condition"])
                # apply must not appear in any function, call, operation target
                # or transfer target of the O2 build.
                for fn_name, fn_rec in out["functions"].items():
                    self.assertNotEqual(fn_name, "apply")
                    for c in fn_rec["calls"]:
                        self.assertNotEqual(c.get("target"), "apply")
                    for t in fn_rec["transfers"]:
                        self.assertNotEqual(t.get("target"), "apply")
                    for op in fn_rec["operations"]:
                        self.assertNotEqual(op.get("callee_name"), "apply")
                        self.assertNotIn("apply", op.get("targets", []))

    def test_o2_choice_conditional_tail_transfers(self):
        for bid, transfer_addr in (("arm64-o2", 0x2C), ("x86_64-o2", 0x3B)):
            rec = self.outputs[bid]["functions"]["choice"]
            with self.subTest(build=bid):
                self.assertEqual(rec["calls"], [])
                by_target = {t["target"]: t for t in rec["transfers"]}
                self.assertEqual(set(by_target), {"twice", "bonus"})
                self.assertEqual(by_target["twice"]["condition"], ["flag"])
                self.assertEqual(by_target["bonus"]["condition"], ["!flag"])
                for t in by_target.values():
                    self.assertEqual(t["address"], transfer_addr)
                    self.assertEqual(t["target_kind"], "tail_call")
                    self.assertEqual(t["certainty"], "conditional")
                self.assertEqual(rec["result"], "(flag ? (x * 2) : (x + 10))")
                self.assertIn("conditional_result", rec["tags"])
                self.assertIn("conditional_target", rec["tags"])
                self.assertIn("tail_transfer", rec["tags"])

    def test_o0_same_result_keeps_apply_call_and_inline_candidates(self):
        for bid, call_addr, blr_addr in (
                ("arm64-o0", 0x134, 0x48), ("x86_64-o0", 0xFE, 0x36)):
            out = self.outputs[bid]
            sm = out["functions"]["same_result"]
            apply = out["functions"]["apply"]
            with self.subTest(build=bid):
                # The direct call is kept, with its real address; no fake transfer
                # inside same_result's own body.
                self.assertEqual(len(sm["calls"]), 1)
                call = sm["calls"][0]
                self.assertEqual(call["target"], "apply")
                self.assertEqual(call["address"], call_addr)
                self.assertEqual(call["condition"], [])
                self.assertEqual(call["kind"], "direct")
                self.assertEqual(call["certainty"], "proved")
                self.assertEqual(sm["transfers"], [])
                # The inlined indirect transfer candidates live on call_contexts ...
                self.assertEqual(len(sm["call_contexts"]), 2)
                ctx_targets = {c["target"]: c for c in sm["call_contexts"]}
                self.assertEqual(set(ctx_targets), {"twice", "sum"})
                self.assertEqual(ctx_targets["twice"]["condition"], ["flag"])
                self.assertEqual(ctx_targets["sum"]["condition"], ["!flag"])
                for c in ctx_targets.values():
                    self.assertEqual(c["address"], blr_addr)
                    self.assertEqual(c["address_hex"], hex(blr_addr))
                    self.assertEqual(c["call_address"], call_addr)
                    self.assertEqual(c["call_address_hex"], hex(call_addr))
                    self.assertEqual(c["via"], ["apply"])
                    self.assertEqual(c["entries"], ["same_result"])
                    self.assertEqual(c["callee"], "apply")
                    self.assertEqual(c["target_kind"], "callback")
                    self.assertEqual(c["certainty"], "conditional")
                    self.assertEqual(c["closure"], "conditional")
                # ... and on apply.transfers, context-scoped by entries/condition.
                from_same = [t for t in apply["transfers"]
                             if "same_result" in t["entries"]]
                self.assertEqual({t["target"] for t in from_same}, {"twice", "sum"})
                self.assertEqual({t["target"]: t["condition"] for t in from_same},
                                 {"twice": ["flag"], "sum": ["!flag"]})
                for t in from_same:
                    self.assertEqual(t["address"], blr_addr)
                    self.assertEqual(t["via"], ["apply"])
                    self.assertEqual(t["target_kind"], "callback")
                    self.assertEqual(t["certainty"], "conditional")
                entries = set()
                for t in apply["transfers"]:
                    entries.update(t["entries"])
                self.assertTrue({"fixed", "choice", "same_result", "external"} <= entries)
                # apply itself is partial and reports a callback effect at the blr.
                self.assertEqual(apply["status"], "partial")
                self.assertEqual(apply["result"], "$r1")
                self.assertEqual(apply["calls"][0]["target"], None)
                self.assertEqual(apply["calls"][0]["address"], blr_addr)
                self.assertEqual(apply["calls"][0]["kind"], "callback")
                self.assertEqual(apply["effects"][0]["address"], blr_addr)
                self.assertEqual(apply["effects"][0]["result"], "$r1")
                self.assertEqual(sm["status"], "modeled")
                self.assertEqual(sm["result"], "(x * 2)")

    def test_o0_conditional_calls_and_other_call_contexts(self):
        # fixed: unconditional apply(twice)
        for bid, call_addr, blr_addr, call_context_target in (
                ("arm64-o0", 0x1C, 0x48, 0x1C), ("x86_64-o0", 0x15, 0x36, 0x15)):
            fns = self.outputs[bid]["functions"]
            fixed = fns["fixed"]
            ctx = fixed["call_contexts"]
            self.assertEqual(len(ctx), 1)
            self.assertEqual(ctx[0]["target"], "twice")
            self.assertEqual(ctx[0]["condition"], [])
            self.assertEqual(ctx[0]["via"], ["apply"])
            self.assertEqual(ctx[0]["entries"], ["fixed"])
            self.assertEqual(ctx[0]["address"], blr_addr)
            self.assertEqual(ctx[0]["call_address"], call_addr)
            ch = fns["choice"]
            self.assertEqual(ch["calls"][0]["condition"], [])
            self.assertEqual({c["target"]: c["condition"] for c in ch["call_contexts"]},
                             {"twice": ["flag"], "bonus": ["!flag"]})
            ext = fns["external"]
            self.assertEqual(len(ext["call_contexts"]), 1)
            self.assertIsNone(ext["call_contexts"][0]["target"])
            self.assertEqual(ext["call_contexts"][0]["condition"], [])
            self.assertEqual(ext["call_contexts"][0]["via"], ["apply"])
            self.assertEqual(ext["call_contexts"][0]["closure"], "open")
            self.assertEqual(ext["call_contexts"][0]["certainty"], "unknown")
            # split_choice / split_same calls are conditional and carry the branch guard.
            sc = fns["split_choice"]
            self.assertEqual({c["address"] for c in sc["calls"]},
                             {0x143, 0x157} if bid == "x86_64-o0" else {0x18C, 0x1A4})
            self.assertEqual(sorted(c["condition"][0] for c in sc["calls"]),
                             ["!flag", "flag"])
            self.assertEqual({c["target"]: c["condition"] for c in sc["call_contexts"]},
                             {"twice": ["flag"], "bonus": ["!flag"]})
            ss = fns["split_same"]
            self.assertEqual({c["target"]: c["condition"] for c in ss["call_contexts"]},
                             {"twice": ["flag"], "sum": ["!flag"]})
            self.assertEqual({c["condition"][0] for c in ss["calls"]}, {"flag", "!flag"})
        # O2 keeps calls empty.
        for bid in O2_IDS:
            for name, rec in self.outputs[bid]["functions"].items():
                self.assertEqual(rec["calls"], [], "%s/%s" % (bid, name))
                self.assertEqual(rec["call_contexts"], [])

    def test_result_expressions_mean_the_u32_formulas(self):
        samples = [(0, 0), (0, 1), (1, 0), (1, 10), (1, 0x80000000),
                   (1, 0xFFFFFFFF), (0, 0xFFFFFFFF), (1, 2)]
        for bid in BUILD_IDS:
            fns = self.outputs[bid]["functions"]
            for flag_i, x in samples:
                flag = bool(flag_i)
                expectations = {
                    "twice": x * 2, "sum": x * 2, "fixed": x * 2,
                    "same_result": x * 2, "split_same": x * 2,
                    "bonus": x + 10,
                    "choice": x * 2 if flag else x + 10,
                    "split_choice": x * 2 if flag else x + 10,
                }
                for name, expected in expectations.items():
                    rec = fns[name]
                    names = [p["name"] for p in rec["params"]]
                    if len(names) == 1:
                        env = {names[0]: x}
                    else:
                        env = {names[0]: flag, names[1]: x}
                    with self.subTest(build=bid, function=name, flag=flag, x=hex(x)):
                        got = _eval_expr(rec["result"], env) & 0xFFFFFFFF
                        self.assertEqual(got, expected & 0xFFFFFFFF)

    def test_split_same_o2_is_direct_lsl_or_lea(self):
        arm = self.outputs["arm64-o2"]["functions"]["split_same"]
        op = _ops(arm, 0x80)[0]
        self.assertEqual(op["kind"], "compute")
        self.assertIn("lsl", op["label"])
        self.assertEqual(op["value"], "(x * 2)")
        self.assertEqual(arm["calls"], [])
        self.assertEqual(arm["transfers"], [])
        self.assertNotIn("select", [o["kind"] for o in arm["operations"]])
        x86 = self.outputs["x86_64-o2"]["functions"]["split_same"]
        op = _ops(x86, 0xB4)[0]
        self.assertEqual(op["kind"], "compute")
        self.assertIn("leal", op["label"])
        self.assertEqual(op["value"], "(x * 2)")
        self.assertEqual(x86["calls"], [])
        self.assertEqual(x86["transfers"], [])
        self.assertIn("returns_double", arm["tags"])
        self.assertIn("returns_double", x86["tags"])

    def test_external_is_partial_with_open_callback(self):
        expected = {
            "arm64-o2": (0x40, "transfer"),
            "x86_64-o2": (0x5A, "transfer"),
            "arm64-o0": (0x48, "call"),
            "x86_64-o0": (0x36, "call"),
        }
        for bid, (addr, kind) in expected.items():
            out = self.outputs[bid]
            rec = out["functions"]["external"]
            with self.subTest(build=bid):
                self.assertEqual(rec["status"], "partial")
                self.assertEqual(rec["result"], "$r1")
                self.assertTrue(rec["unknowns"])
                self.assertTrue(any("rule" in u for u in rec["unknowns"]))
                self.assertEqual(len(rec["effects"]), 1)
                eff = rec["effects"][0]
                self.assertEqual(eff["result"], "$r1")
                self.assertEqual(eff["address"], addr)
                self.assertEqual(eff["when"], [])
                self.assertTrue(eff.get("reason"))
                if kind == "transfer":
                    self.assertEqual(rec["calls"], [])
                    self.assertEqual(len(rec["transfers"]), 1)
                    t = rec["transfers"][0]
                    self.assertIsNone(t["target"])
                    self.assertEqual(t["address"], addr)
                    self.assertEqual(t["target_kind"], "tail_call")
                    self.assertEqual(t["certainty"], "unknown")
                    self.assertEqual(t["closure"], "open")
                    self.assertEqual(t["entries"], ["external"])
                    self.assertIn("tail_transfer", rec["tags"])
                else:
                    self.assertEqual(rec["calls"][0]["target"], "apply")
                    self.assertEqual(rec["call_contexts"][0]["target"], None)
                    self.assertEqual(rec["call_contexts"][0]["address"], addr)
                    self.assertEqual(rec["call_contexts"][0]["closure"], "open")
                    self.assertEqual(rec["call_contexts"][0]["certainty"], "unknown")
                # No concrete callback target may be invented for external.
                for t in rec["transfers"]:
                    self.assertNotIn(t["target"], {"twice", "bonus", "sum"})
                self.assertIn("external_callback", rec["tags"])
                self.assertIn("unknown_target", rec["tags"])
                self.assertIn("partial", rec["tags"])

    def test_apply_unknowns_and_candidate_annotation(self):
        for bid in O0_IDS:
            apply = self.outputs[bid]["functions"]["apply"]
            with self.subTest(build=bid):
                self.assertEqual(apply["status"], "partial")
                self.assertEqual(apply["result"], "$r1")
                self.assertEqual(len(apply["effects"]), 1)
                self.assertTrue(any("rule" in u for u in apply["unknowns"]))
                self.assertEqual(apply["calls"][0]["target"], None)
                self.assertEqual(apply["calls"][0]["kind"], "callback")
                self.assertEqual(apply["calls"][0]["certainty"], "unknown")
                self.assertEqual(apply["calls"][0]["candidates"],
                                 ["twice", "bonus", "sum"])
                self.assertTrue(any(t["target"] is None and t["closure"] == "open"
                                    for t in apply["transfers"]))
                self.assertTrue({"fixed", "choice", "same_result", "external"}
                                <= set(apply["calls"][0]["entries"]))

    def test_steps_assumptions_and_summary_are_readable(self):
        for bid in BUILD_IDS:
            for name, rec in self.outputs[bid]["functions"].items():
                with self.subTest(build=bid, function=name):
                    self.assertTrue(rec["steps"])
                    self.assertTrue(rec["assumptions"])
                    joined = "\n".join(rec["steps"])
                    self.assertIn("入口", rec["steps"][0])
                    if rec["result"] and not rec["result"].startswith("$r"):
                        self.assertTrue(any(rec["result"] in s for s in rec["steps"]))
                    self.assertIn(rec["result"] or "unknown", joined)
                    self.assertTrue(rec["summary"])
                    self.assertIn("ARM64" if "arm64" in bid else "x86-64",
                                  rec["summary"])
                    self.assertIn("u32", "\n".join(rec["assumptions"]))
                    self.assertTrue(any("不运行" in a or "静态" in a
                                        for a in rec["assumptions"]))
        # Operator-visible strings are Chinese, not raw English placeholders.
        sm = self.outputs["arm64-o2"]["functions"]["same_result"]
        self.assertTrue(any("尾转移" in s for s in sm["steps"]))
        self.assertTrue(any("没有 apply" in s for s in sm["steps"]))

    # -- no-signature and no-listing modes --------------------------------

    def test_without_signatures_uses_arg_names_and_still_proves_double(self):
        for bid in BUILD_IDS:
            fns = self.outputs_no_sig[bid]["functions"]
            sm = fns["same_result"]
            with self.subTest(build=bid):
                self.assertEqual(sm["result"], "(arg1 * 2)")
                self.assertEqual([p["name"] for p in sm["params"]], ["arg0", "arg1"])
                self.assertEqual([p["kind"] for p in sm["params"]], ["num", "num"])
                self.assertNotIn("flag", sm["result"])
                self.assertNotIn(" x", sm["result"])
                if bid == "arm64-o2":
                    self.assertEqual([p["register"] for p in sm["params"]], ["w0", "w1"])
                elif bid == "x86_64-o2":
                    self.assertEqual([p["register"] for p in sm["params"]], ["edi", "esi"])
                self.assertEqual(fns["split_same"]["result"], "(arg1 * 2)")
                self.assertEqual(fns["fixed"]["result"], "(arg0 * 2)")
                self.assertEqual(fns["twice"]["result"], "(arg0 * 2)")
                self.assertEqual(fns["sum"]["result"], "(arg0 * 2)")
                self.assertEqual(fns["bonus"]["result"], "(arg0 + 10)")
                self.assertEqual(fns["external"]["status"], "partial")
                self.assertEqual(fns["external"]["result"], "$r1")
                if bid in O0_IDS:
                    self.assertIn("arg0", fns["choice"]["result"])
                    self.assertIn("arg1", fns["choice"]["result"])
            # No business names leak into the params.
            for fn_rec in fns.values():
                for p in fn_rec["params"]:
                    self.assertNotIn(p["name"], {"flag", "rule", "x"})

    def test_without_signatures_conditions_use_arg_names(self):
        for bid in O2_IDS:
            fns = self.outputs_no_sig[bid]["functions"]
            sm = fns["same_result"]
            by_target = {t["target"]: t for t in sm["transfers"]}
            self.assertEqual(set(by_target), {"twice", "sum"})
            self.assertEqual(by_target["twice"]["condition"], ["arg0 != 0"])
            self.assertEqual(by_target["sum"]["condition"], ["arg0 == 0"])
            self.assertEqual(fns["choice"]["result"],
                             "(arg0 != 0 ? (arg1 * 2) : (arg1 + 10))")
        for bid in O0_IDS:
            fns = self.outputs_no_sig[bid]["functions"]
            choice = fns["choice"]
            self.assertIn("arg0", choice["result"])
            self.assertIn("& 1", choice["result"])
            for c in fns["same_result"]["call_contexts"]:
                self.assertTrue(any("arg0" in s for s in c["condition"]))
            ext = fns["external"]
            self.assertEqual(ext["params"][0]["kind"], "callback")
            self.assertEqual(ext["params"][0]["name"], "arg0")

    def test_standalone_s_without_listing_still_proves_double(self):
        for bid in BUILD_IDS:
            out = self.outputs_no_listing[bid]
            fns = out["functions"]
            sm = fns["same_result"]
            with self.subTest(build=bid):
                self.assertEqual(sm["status"], "modeled")
                self.assertEqual(sm["result"], "(arg1 * 2)")
                self.assertEqual(fns["split_same"]["result"], "(arg1 * 2)")
                self.assertIsNone(sm["entry_address"])
                self.assertIsNone(sm["entry_hex"])
                self.assertIsNone(sm["span"]["address"])
                self.assertTrue(all(op["address"] is None for op in sm["operations"]))
                self.assertTrue(all(t["address"] is None for t in sm["transfers"]))
                # Semantics and targets survive; only addresses are absent.
                self.assertEqual({t["target"] for t in sm["transfers"]},
                                 {"twice", "sum"} if bid in O2_IDS else set())
                self.assertTrue(any(d["code"] == "asm-no-listing"
                                    for d in out["diagnostics"]))
                # The .s line numbers are still present.
                self.assertTrue(all(isinstance(op["line"], int) and op["line"] > 0
                                    for op in sm["operations"]))

    def test_no_signing_fallback_via_source_functions(self):
        meta = self.builds["arm64-o2"]
        out = asm_frontend.analyze_build(
            meta, self.asm["arm64-o2"], self.listing["arm64-o2"], None,
            ["same_result", "fixed", "choice", "external"])
        self.assertEqual(out["functions"]["same_result"]["result"], "(arg1 * 2)")
        self.assertEqual(out["functions"]["same_result"]["params"][0]["name"], "arg0")
        # A fully malformed signature shape must not crash either.
        out2 = asm_frontend.analyze_build(
            meta, self.asm["arm64-o2"], self.listing["arm64-o2"], {"same_result": "oops"})
        self.assertEqual(out2["functions"]["same_result"]["result"], "(arg1 * 2)")

    # -- degradation -------------------------------------------------------

    def test_unknown_instruction_only_breaks_affected_function(self):
        modified = _insert_after(self.asm["arm64-o2"], "_same_result",
                                 "\tmov\tx0, x1", "\tuxtw\tx0, w0")
        out = asm_frontend.analyze_build(self.builds["arm64-o2"], modified, None, SIGNATURES)
        fns = out["functions"]
        self.assertEqual(fns["same_result"]["status"], "unknown")
        self.assertIsNone(fns["same_result"]["result"])
        self.assertTrue(fns["same_result"]["unknowns"])
        self.assertTrue(any("uxtw" in u for u in fns["same_result"]["unknowns"]))
        # Known operations before the gap are preserved, with real .s line info.
        ops = fns["same_result"]["operations"]
        self.assertTrue(any(op["kind"] == "select" and "csel" in op["label"] for op in ops))
        unknown_ops = [op for op in ops if op["kind"] == "unknown"]
        self.assertEqual(len(unknown_ops), 1)
        self.assertIn("uxtw", unknown_ops[0]["label"])
        self.assertIn("未建模", unknown_ops[0]["detail"])
        # The rest of the build is untouched.
        base = self.outputs["arm64-o2"]["functions"]
        for name, rec in fns.items():
            if name == "same_result":
                continue
            self.assertEqual(rec["result"], base[name]["result"])
            self.assertEqual(rec["status"], base[name]["status"])
        codes = [d["code"] for d in out["diagnostics"]]
        self.assertIn("asm-unsupported-instruction", codes)
        self.assertTrue(out["capabilities"]["unsupported"])
        self.assertLess(out["capabilities"]["interpreted_instructions"],
                        out["capabilities"]["parsed_instructions"])
        # Unknown diagnostics carry the .s line of the bad instruction.
        bad = [d for d in out["diagnostics"]
               if d["code"] == "asm-unsupported-instruction"]
        self.assertTrue(any("uxtw" in d["message"] for d in bad))
        self.assertTrue(all(d["line"] == unknown_ops[0]["line"] for d in bad))

    def test_unknown_instruction_keeps_real_addresses_when_listing_given(self):
        # Insert after the bl so the real call is still observed before the gap.
        modified = _insert_after(self.asm["arm64-o0"], "_same_result",
                                 "\tbl\t_apply", "\tuxtw\tx0, w0")
        out = asm_frontend.analyze_build(self.builds["arm64-o0"], modified,
                                         self.listing["arm64-o0"], SIGNATURES)
        sm = out["functions"]["same_result"]
        self.assertEqual(sm["status"], "unknown")
        self.assertIsNone(sm["result"])
        # Operations before and after the inserted instruction keep their real addresses.
        select = [op for op in sm["operations"] if op["kind"] == "select"][0]
        self.assertEqual(select["address"], 0x12C)
        call = [op for op in sm["operations"] if op["kind"] == "call"][0]
        self.assertEqual(call["address"], 0x134)
        self.assertEqual([c["target"] for c in sm["calls"]], ["apply"])
        unk = [op for op in sm["operations"] if op["kind"] == "unknown"]
        self.assertEqual(len(unk), 1)
        self.assertIsNone(unk[0]["address"])  # cannot match a row for the inserted insn
        self.assertTrue(any(d["code"] == "asm-address-partial"
                            for d in out["diagnostics"]))
        # Other functions still use their real addresses.
        self.assertEqual(out["functions"]["apply"]["entry_address"], 0x2C)
        self.assertEqual(out["functions"]["fixed"]["calls"][0]["address"], 0x1C)

    def test_unknown_instruction_in_callee_propagates_to_dependents(self):
        modified = _insert_after(self.asm["arm64-o2"], "_bonus",
                                 "\tadd\tw0, w0, #10", "\tuxtw\tx0, w0")
        out = asm_frontend.analyze_build(self.builds["arm64-o2"], modified, None, SIGNATURES)
        fns = out["functions"]
        self.assertEqual(fns["bonus"]["status"], "unknown")
        # choice tail-transfers to bonus when flag is false, so its result is unknown.
        self.assertEqual(fns["choice"]["status"], "unknown")
        self.assertIsNone(fns["choice"]["result"])
        self.assertTrue(any("unknown" in u or "uxtw" in u for u in fns["choice"]["unknowns"]))
        # Functions that do not depend on bonus are unaffected.
        for name in ("fixed", "twice", "sum", "same_result", "external"):
            self.assertEqual(fns[name]["result"],
                             self.outputs["arm64-o2"]["functions"][name]["result"])
        self.assertEqual(fns["sum"]["status"], "modeled")

    def test_uninitialized_register_read_is_unknown_not_an_exception(self):
        asm = (
            "\t.section\t__TEXT,__text,regular,pure_instructions\n"
            "_f:\n"
            "\tpushq\t%rbp\n"
            "\tmovq\t%rsp, %rbp\n"
            "\tmovl\t%r10d, %eax\n"
            "\tpopq\t%rbp\n"
            "\tretq\n"
        )
        out = asm_frontend.analyze_build(
            {"id": "tiny", "architecture": "x86_64", "optimization": "O0"}, asm)
        rec = out["functions"]["f"]
        self.assertEqual(rec["status"], "unknown")
        self.assertIsNone(rec["result"])
        self.assertTrue(any("未初始化" in u for u in rec["unknowns"]))
        self.assertEqual([o["kind"] for o in rec["operations"] if o["kind"] == "unknown"], [])
        self.assertFalse([d for d in out["diagnostics"] if d["severity"] == "error"])

    def test_recursive_function_is_bounded_unknown(self):
        asm = (
            "\t.section\t__TEXT,__text,regular,pure_instructions\n"
            "_f:\n"
            "\tbl\t_f\n"
            "\tret\n"
        )
        out = asm_frontend.analyze_build(
            {"id": "rec", "architecture": "arm64", "optimization": "O0"}, asm)
        rec = out["functions"]["f"]
        self.assertEqual(rec["status"], "unknown")
        self.assertIsNone(rec["result"])
        self.assertTrue(any("递归" in u for u in rec["unknowns"]))
        self.assertEqual(rec["calls"][0]["target"], "f")
        self.assertTrue(out["functions"]["f"]["operations"])

    def test_unknown_architecture_and_malformed_inputs_do_not_raise(self):
        out = asm_frontend.analyze_build(
            {"id": "mips-o2", "architecture": "mips", "optimization": "O2"},
            "foo:\n\taddiu $2, $2, 1\n\tjr $31\n")
        self.assertEqual(out["build"]["architecture"], "mips")
        self.assertIn("foo", out["functions"])
        self.assertEqual(out["functions"]["foo"]["status"], "unknown")
        self.assertIsNone(out["functions"]["foo"]["result"])
        self.assertIn("unsupported-architecture",
                      [d["code"] for d in out["diagnostics"]])
        self.assertTrue(out["capabilities"]["unsupported"])
        for call_args in [({}, ""), (None, None), ({"architecture": "arm64"}, "not asm"),
                          ({"architecture": "x86_64"}, "\tud2\n")]:
            with self.subTest(args=call_args):
                res = asm_frontend.analyze_build(*call_args)
                self.assertIn("functions", res)
                self.assertIn("diagnostics", res)
                self.assertIn("capabilities", res)
                # must be JSON-serialisable, no exception escaped
                json.dumps(res)

    def test_unparsable_or_mismatched_listing_never_invents_addresses(self):
        meta = self.builds["arm64-o2"]
        # Listing text that is not otool output at all.
        out = asm_frontend.analyze_build(meta, self.asm["arm64-o2"], "garbage\nnot a listing\n")
        self.assertIsNone(out["functions"]["same_result"]["entry_address"])
        self.assertTrue(all(op["address"] is None
                            for op in out["functions"]["same_result"]["operations"]))
        self.assertEqual(out["functions"]["same_result"]["result"], "(arg1 * 2)")
        codes = [d["code"] for d in out["diagnostics"]]
        self.assertIn("asm-listing-unparsed", codes)
        # A listing from the other architecture must be rejected, not aligned by
        # coincidental mnemonics.
        wrong = self.listing["x86_64-o2"]
        out2 = asm_frontend.analyze_build(meta, self.asm["arm64-o2"], wrong)
        for name, rec in out2["functions"].items():
            with self.subTest(function=name):
                self.assertIsNone(rec["entry_address"])
                self.assertTrue(all(op["address"] is None for op in rec["operations"]))
        self.assertTrue(any(d["code"] == "asm-address-mismatch"
                            for d in out2["diagnostics"]))
        self.assertEqual(out2["functions"]["same_result"]["result"], "(arg1 * 2)")

    # -- invariants --------------------------------------------------------

    def test_transfer_and_call_addresses_refer_to_real_operations(self):
        for bid in BUILD_IDS:
            fns = self.outputs[bid]["functions"]
            op_addresses = {
                name: {op["address"] for op in rec["operations"]}
                for name, rec in fns.items()
            }
            for name, rec in fns.items():
                for t in rec["transfers"]:
                    # aggregated apply transfers live in apply's own body
                    owner = "apply" if (name == "apply") else name
                    if owner == "apply":
                        self.assertIn(t["address"], op_addresses["apply"])
                    else:
                        self.assertIn(t["address"], op_addresses[name])
                    self.assertEqual(t["address_hex"], hex(t["address"]))
                for c in rec["calls"]:
                    self.assertIn(c["address"], op_addresses[name])
                for c in rec.get("call_contexts", []):
                    callee = c["callee"]
                    self.assertIn(c["address"], op_addresses[callee])
                    self.assertIn(c["call_address"], op_addresses[name])
                    self.assertEqual(c["address_hex"], hex(c["address"]))
                    self.assertEqual(c["call_address_hex"], hex(c["call_address"]))
                    self.assertEqual(c["via"], [callee])

    def test_aggregated_apply_transfers_are_context_scoped(self):
        for bid in O0_IDS:
            apply = self.outputs[bid]["functions"]["apply"]
            with self.subTest(build=bid):
                known = [t for t in apply["transfers"] if t["target"] is not None]
                open_ones = [t for t in apply["transfers"] if t["target"] is None]
                self.assertTrue(open_ones)
                self.assertTrue(all(t["closure"] == "open" for t in open_ones))
                self.assertTrue({"twice", "bonus", "sum"} <= {t["target"] for t in known})
                # fixed passes twice unconditionally.
                fixed_twice = [t for t in known
                               if t["target"] == "twice" and "fixed" in t["entries"]]
                self.assertEqual(len(fixed_twice), 1)
                self.assertEqual(fixed_twice[0]["condition"], [])
                self.assertEqual(fixed_twice[0]["certainty"], "proved")
                self.assertEqual(fixed_twice[0]["via"], ["apply"])
                self.assertTrue(fixed_twice[0]["callsites"])
                # choice passes twice when flag and bonus otherwise.
                choice_bonus = [t for t in known if t["target"] == "bonus"
                                and "choice" in t["entries"]]
                self.assertEqual(choice_bonus[0]["condition"], ["!flag"])
                # same_result passes twice when flag, sum otherwise.
                sm_twice = [t for t in known if t["target"] == "twice"
                            and "same_result" in t["entries"]]
                sm_sum = [t for t in known if t["target"] == "sum"
                          and "same_result" in t["entries"]]
                self.assertEqual(sm_twice[0]["condition"], ["flag"])
                self.assertEqual(sm_sum[0]["condition"], ["!flag"])
                # external can pass an arbitrary rule: the open group includes it.
                self.assertEqual({e for t in open_ones for e in t["entries"]},
                                 {"apply", "external"})

    def test_all_transfer_entries_have_lead_required_fields(self):
        for bid in BUILD_IDS:
            for name, rec in self.outputs[bid]["functions"].items():
                for t in rec["transfers"]:
                    with self.subTest(build=bid, fn=name, target=t.get("target")):
                        self.assertTrue({"address", "address_hex", "via", "entries",
                                         "condition", "target", "certainty"} <= set(t))
                        self.assertIsInstance(t["via"], list)
                        self.assertTrue(t["via"])
                        self.assertIsInstance(t["entries"], list)
                        self.assertTrue(t["entries"])
                        self.assertTrue(set(t["entries"]) <= set(self.outputs[bid]["functions"]))
                        self.assertIn(t["certainty"], {"proved", "conditional", "unknown"})
                        self.assertTrue(t["address_hex"].startswith("0x"))
                for c in rec.get("call_contexts", []):
                    with self.subTest(build=bid, fn=name, ctx=c.get("target")):
                        self.assertTrue({"address", "address_hex", "via", "entries",
                                         "condition", "target", "certainty",
                                         "call_address", "call_address_hex"} <= set(c))
                        self.assertIn("apply", c["via"])
                        self.assertEqual(c["entries"], [name])
                        self.assertEqual(c["callee"], "apply")

    def test_no_reads_or_writes_are_invented_for_stack_traffic(self):
        # Local stack slots are described in operations/steps, not as field
        # reads/writes (there are no global data accesses in these builds).
        for bid in BUILD_IDS:
            for rec in self.outputs[bid]["functions"].values():
                self.assertEqual(rec["reads"], [])
                self.assertEqual(rec["writes"], [])
                # Stack traffic is still visible in operation details.
        o0 = self.outputs["arm64-o0"]["functions"]["same_result"]
        text = "\n".join(op["detail"] for op in o0["operations"])
        self.assertIn("栈槽", text)


ARM_SHIFT_REPRO = """    .section    __TEXT,__text,regular,pure_instructions
    .globl  _thrice
    .p2align 2
_thrice:
    .cfi_startproc
    add w0, w0, w0, lsl #1
    ret
    .cfi_endproc
    .globl  _duo
    .p2align 2
_duo:
    .cfi_startproc
    lsl w0, w0, #1
    ret
    .cfi_endproc
"""


def _arm_analyze(instructions, signatures=None):
    asm = (
        "\t.section\t__TEXT,__text,regular,pure_instructions\n"
        "_f:\n"
        + "".join("\t" + line + "\n" for line in instructions)
    )
    out = asm_frontend.analyze_build(
        {"id": "arm-mod", "architecture": "arm64", "optimization": "O2"},
        asm, None, signatures)
    return out, out["functions"]["f"]


def _arm_single(instruction, signatures=None):
    return _arm_analyze([instruction, "ret"], signatures)


class ArmOperandModifierTests(unittest.TestCase):
    """Regression tests for the independent review's ARM_SHIFT finding.

    `add w0, w0, w0, lsl #1` is x + (x << 1) = 3x, not x * 2.  Modifiers must
    be applied in the 32/64-bit domain of the destination register, and any
    unmodelled modifier combination must degrade to unknown instead of being
    silently ignored.
    """

    def test_arm_shift_reproducer_thrice_is_not_double(self):
        out = asm_frontend.analyze_build(
            {"id": "fresh", "architecture": "arm64", "optimization": "O2"},
            ARM_SHIFT_REPRO, None, None)
        fns = out["functions"]
        self.assertEqual(set(fns), {"thrice", "duo"})
        thrice, duo = fns["thrice"], fns["duo"]
        self.assertEqual(thrice["status"], "modeled")
        self.assertEqual(duo["status"], "modeled")
        # No signatures: arg0 naming.  The 3x expression may be written as
        # (arg0 * 3) or as an equivalent shifted-add expression, but must never
        # be the buggy 2x result.
        self.assertIn(thrice["result"],
                      {"(arg0 * 3)", "(arg0 + (arg0 * 2))", "(arg0 + (arg0 << 1))"})
        self.assertNotEqual(thrice["result"], "(arg0 * 2)")
        self.assertEqual(duo["result"], "(arg0 * 2)")
        for x in (0, 1, 2, 3, 7, 0x7FFFFFFF, 0x80000000, 0xFFFFFFFF):
            got = _eval_expr(thrice["result"], {"arg0": x})
            self.assertEqual(got, (3 * x) & 0xFFFFFFFF,
                             "thrice(%#x) should be 3x mod 2^32" % x)
            self.assertEqual(_eval_expr(duo["result"], {"arg0": x}),
                             (2 * x) & 0xFFFFFFFF)
            if x:
                self.assertNotEqual(got, (2 * x) & 0xFFFFFFFF)
        # It must not acquire the double-family tag.
        self.assertNotIn("returns_double", thrice["tags"])
        self.assertIn("returns_double", duo["tags"])
        add_op = [op for op in thrice["operations"]
                  if op["label"] == "add w0, w0, w0, lsl #1"][0]
        self.assertEqual(add_op["kind"], "compute")
        self.assertIn("lsl #1", add_op["detail"])
        self.assertEqual(add_op["value"], thrice["result"])
        self.assertEqual(out["capabilities"]["unsupported"], [])
        self.assertFalse([d for d in out["diagnostics"]
                          if d.get("severity") in ("warning", "error")])

    def test_arm_shift_reproducer_with_signatures(self):
        sig = {
            "thrice": {"params": [{"name": "x", "kind": "num"}], "result": "num"},
            "duo": {"params": [{"name": "x", "kind": "num"}], "result": "num"},
        }
        out = asm_frontend.analyze_build(
            {"id": "fresh", "architecture": "arm64", "optimization": "O2"},
            ARM_SHIFT_REPRO, None, sig)
        thrice = out["functions"]["thrice"]
        duo = out["functions"]["duo"]
        self.assertEqual(thrice["result"], "(x * 3)")
        self.assertEqual(duo["result"], "(x * 2)")
        self.assertNotIn("returns_double", thrice["tags"])
        self.assertIn("returns_double", duo["tags"])
        self.assertEqual([p["name"] for p in thrice["params"]], ["x"])

    def test_shifted_register_operands_are_applied(self):
        cases = [
            ("add w0, w1, w2, lsl #2", "(arg1 + (arg2 * 4))"),
            ("sub w0, w1, w2, lsl #2", "(arg1 - (arg2 * 4))"),
            ("add w0, w1, w2, lsr #1", "(arg1 + (arg2 >> 1))"),
            ("add w0, w1, w2, asr #1", "(arg1 + (arg2 >>s 1))"),
            ("and w0, w1, w2, lsl #1", "(arg1 & (arg2 * 2))"),
            ("orr w0, w1, w2, lsr #2", "(arg1 | (arg2 >> 2))"),
            ("eor w0, w1, w2, asr #2", "(arg1 ^ (arg2 >>s 2))"),
            ("bic w0, w1, w2, lsl #1", "(arg1 & ((arg2 * 2) ^ 4294967295))"),
            ("add x0, x1, x2, lsl #1", "(arg1 + (arg2 * 2))"),
            ("sub x0, x1, x2, lsl #2", "(arg1 - (arg2 * 4))"),
            ("orr x0, x1, x2, lsl #1", "(arg1 | (arg2 * 2))"),
            ("mov w0, w1, lsl #2", "(arg1 * 4)"),
            ("add w0, w1, #1, lsl #12", "(arg1 + 4096)"),
            ("sub w0, w1, #1, lsl #12", "(arg1 - 4096)"),
            ("add w0, w1, w2, lsl #0", "(arg1 + arg2)"),
        ]
        for instruction, expected in cases:
            with self.subTest(instruction=instruction):
                out, rec = _arm_single(instruction)
                self.assertEqual(rec["status"], "modeled")
                self.assertEqual(rec["result"], expected)
                self.assertEqual(out["capabilities"]["unsupported"], [])
                op = [o for o in rec["operations"] if o["kind"] == "compute"][0]
                self.assertIn(expected, op["value"])
        # The shifted add must not collapse to the unshifted (x + y) or 2x form.
        _, shifted = _arm_single("add w0, w1, w1, lsl #1")
        self.assertEqual(shifted["result"], "(arg1 * 3)")
        _, plain = _arm_single("add w0, w1, w1")
        self.assertEqual(plain["result"], "(arg1 * 2)")
        # Numeric check for logical vs arithmetic right shift.
        self.assertEqual(_eval_expr("(arg1 + (arg2 >> 1))", {"arg1": 0, "arg2": 0x80000000}), 0x40000000)
        self.assertEqual(_eval_expr("(arg1 + (arg2 >>s 1))", {"arg1": 0, "arg2": 0x80000000}), 0xC0000000)

    def test_shift_width_is_32_or_64_bits(self):
        cases = [
            ("lsl w0, w1, #31", 32, "(arg1 * 2147483648)", {"arg1": 3}, 0x80000000),
            ("lsr w0, w1, #31", 32, "(arg1 >> 31)", {"arg1": 0x80000000}, 1),
            ("asr w0, w1, #31", 32, "(arg1 >>s 31)", {"arg1": 0x80000000}, 0xFFFFFFFF),
            ("lsl x0, x1, #32", 64, "(arg1 * 4294967296)", {"arg1": 3}, 3 * (1 << 32)),
            ("lsr x0, x1, #32", 64, "(arg1 >> 32)", {"arg1": (1 << 32) + 5}, 1),
            ("asr x0, x1, #32", 64, "(arg1 >>s 32)", {"arg1": 1 << 63}, 0xFFFFFFFF80000000),
        ]
        for instruction, bits, expected, env, value in cases:
            with self.subTest(instruction=instruction):
                out, rec = _arm_single(instruction)
                self.assertEqual(rec["status"], "modeled")
                self.assertEqual(rec["result"], expected)
                self.assertEqual(_eval_expr(rec["result"], env, bits=bits), value)
        # Width mismatch / out-of-domain amounts must not be silently truncated.
        for instruction in ("lsl w0, w1, #32", "lsr w0, w1, #32", "asr w0, w1, #32",
                            "lsl x0, x1, #64", "add w0, w1, w2, lsl #32",
                            "add w0, w1, w2, lsr #32", "add w0, w1, w2, asr #64"):
            with self.subTest(instruction=instruction):
                out, rec = _arm_single(instruction)
                self.assertEqual(rec["status"], "unknown")
                self.assertIsNone(rec["result"])
                self.assertIn("asm-unsupported-instruction",
                              [d["code"] for d in out["diagnostics"]])
        # Same logical shift, different declared width: 64-bit keeps the high word.
        _, wide = _arm_single("lsl x0, x1, #32")
        self.assertEqual(_eval_expr(wide["result"], {"arg1": 1}, bits=64), 1 << 32)
        self.assertNotEqual(_eval_expr(wide["result"], {"arg1": 1}, bits=64), 0)

    def test_extended_register_operands_are_applied(self):
        cases = [
            ("add x0, x1, w2, uxtw", "(arg1 + arg2)"),
            ("add x0, x1, w2, sxtw", "(arg1 + (sext32(arg2)))"),
            ("add x0, x1, w2, uxtb", "(arg1 + (arg2 & 255))"),
            ("add w0, w1, w2, sxtb", "(arg1 + (sext8(arg2)))"),
            ("add x0, x1, w2, uxtb #2", "(arg1 + ((arg2 & 255) * 4))"),
            ("add x0, x1, w2, sxtw #2", "(arg1 + ((sext32(arg2)) * 4))"),
            ("sub x0, x1, w2, uxth", "(arg1 - (arg2 & 65535))"),
            ("add x0, x1, x2, uxtb", "(arg1 + (arg2 & 255))"),
            ("add x0, x1, x2, sxtb", "(arg1 + (sext8(arg2)))"),
            ("add x0, x1, x2, uxtx", "(arg1 + arg2)"),
            ("add x0, x1, x2, uxtw", "(arg1 + (arg2 & 4294967295))"),
            ("add w0, w1, w2, uxtb #1", "(arg1 + ((arg2 & 255) * 2))"),
        ]
        for instruction, expected in cases:
            with self.subTest(instruction=instruction):
                out, rec = _arm_single(instruction)
                self.assertEqual(rec["status"], "modeled")
                self.assertEqual(rec["result"], expected)
                self.assertEqual(out["capabilities"]["unsupported"], [])
        # Numeric checks for zero/sign extension in the destination width.
        self.assertEqual(_eval_expr("(arg1 + arg2)", {"arg1": 0, "arg2": 0xFFFFFFFF}, bits=64),
                         0xFFFFFFFF)  # uxtw: zero-extended, not sign-extended
        self.assertEqual(_eval_expr("(arg1 + (sext32(arg2)))", {"arg1": 1, "arg2": 0xFFFFFFFF}, bits=64), 0)
        self.assertEqual(_eval_expr("(arg1 + (sext8(arg2)))", {"arg1": 0, "arg2": 0xFF}, bits=32), 0xFFFFFFFF)
        self.assertEqual(_eval_expr("(arg1 + ((arg2 & 255) * 4))", {"arg1": 0, "arg2": 0x1FF}, bits=64), 1020)
        self.assertEqual(_eval_expr("(arg1 + (arg2 & 65535))", {"arg1": 0, "arg2": 0x12345}, bits=64), 0x2345)
        self.assertEqual(_eval_expr("(arg1 + (arg2 & 4294967295))",
                                    {"arg1": 0, "arg2": 0x100000001}, bits=64), 1)
        self.assertEqual(_eval_expr("(arg1 + ((sext32(arg2)) * 4))",
                                    {"arg1": 0, "arg2": 0xFFFFFFFF}, bits=64),
                         (1 << 64) - 4)

    def test_shifted_operands_drive_compare_and_adds_flags(self):
        cases = [
            (["cmp w1, w2, lsl #1", "csel w0, w3, w4, eq", "ret"],
             "(arg1 == (arg2 * 2) ? arg3 : arg4)"),
            (["cmp w1, w2, lsr #1", "csel w0, w3, w4, eq", "ret"],
             "(arg1 == (arg2 >> 1) ? arg3 : arg4)"),
            (["cmp w1, w2, asr #1", "csel w0, w3, w4, eq", "ret"],
             "(arg1 == (arg2 >>s 1) ? arg3 : arg4)"),
            (["cmp w1, w2, uxtb", "csel w0, w3, w4, eq", "ret"],
             "(arg1 == (arg2 & 255) ? arg3 : arg4)"),
            (["cmn w1, w2, lsl #1", "csel w0, w3, w4, eq", "ret"],
             "(arg1 == (0 - (arg2 * 2)) ? arg3 : arg4)"),
            (["adds w1, w2, w3, lsl #1", "csel w0, w4, w5, ne", "ret"],
             "((arg2 + (arg3 * 2)) != 0 ? arg4 : arg5)"),
            (["subs w1, w2, w3, lsl #1", "csel w0, w4, w5, ne", "ret"],
             "((arg2 - (arg3 * 2)) != 0 ? arg4 : arg5)"),
            (["ands w1, w2, w3, lsl #1", "csel w0, w4, w5, ne", "ret"],
             "((arg2 & (arg3 * 2)) != 0 ? arg4 : arg5)"),
            (["tst w1, w2, lsl #1", "csel w0, w3, w4, eq", "ret"],
             "((arg1 & (arg2 * 2)) != 0 ? arg4 : arg3)"),
            (["cmp w0, #1, lsl #12", "csel w0, w1, w2, eq", "ret"],
             "(arg0 == 4096 ? arg1 : arg2)"),
            (["cmp w1, w2, asr #1", "b.eq L1", "mov w0, #1", "ret",
              "L1:", "mov w0, #2", "ret"],
             "(arg1 == (arg2 >>s 1) ? 2 : 1)"),
        ]
        for instructions, expected in cases:
            with self.subTest(instructions=instructions):
                out, rec = _arm_analyze(instructions)
                self.assertEqual(rec["status"], "modeled")
                self.assertEqual(rec["result"], expected)
        # The comparison must use the shifted operand, not the bare register.
        self.assertNotIn("(arg1 == arg2 ?", _arm_analyze(cases[0][0])[1]["result"])

    def test_unsupported_modifier_combinations_degrade_to_unknown(self):
        unsupported = [
            "add w0, w1, w2, ror #1",          # ROR not modelled
            "and w0, w1, w2, ror #1",
            "add w0, w1, w2, lsl #32",         # out of 32-bit domain
            "add w0, w1, w2, lsr #32",
            "add w0, w1, w2, asr #64",
            "and w0, w1, w2, uxtw",            # extend not allowed for logical
            "orr w0, w1, w2, sxtb",
            "add w0, w1, w2, uxtw #5",         # extend shift amount must be 0..4
            "add w0, w1, w2, foo #1",          # unknown modifier
            "add w0, w1, w2, lsl w3",          # register shift amount not modelled
            "add w0, w1, w2, lsl #1, lsl #2",  # two modifiers
            "add w0, w1, x2, lsl #1",          # width mismatch
            "add w0, w1, #1, lsl #1",          # immediate shift must be 0 or 12
            "add w0, w1, #1, uxtw",
            "cmp w0, w1, w2, lsl #1",          # too many operands
            "add w0, w1, w2, lsl",             # missing shift amount
            "csel w0, w1, w2, eq, lsl #1",     # extra csel operand
            "ret x1",                          # only x30 return is modelled
            "ldr w0, [sp, #4], #4",            # post-index addressing unsupported
        ]
        for instruction in unsupported:
            with self.subTest(instruction=instruction):
                out, rec = _arm_single(instruction)
                self.assertEqual(rec["status"], "unknown")
                self.assertIsNone(rec["result"])
                self.assertTrue(rec["unknowns"])
                self.assertIn("asm-unsupported-instruction",
                              [d["code"] for d in out["diagnostics"]])
                self.assertTrue(out["capabilities"]["unsupported"])
                self.assertEqual([o["kind"] for o in rec["operations"]], ["unknown", "return"])
        # A bad modifier in one function must not corrupt a valid sibling.
        asm = (
            "\t.section\t__TEXT,__text,regular,pure_instructions\n"
            "_good:\n\tadd w0, w0, w0, lsl #1\n\tret\n"
            "_bad:\n\tadd w0, w0, w0, ror #1\n\tret\n"
        )
        out = asm_frontend.analyze_build(
            {"id": "mix", "architecture": "arm64", "optimization": "O2"}, asm, None, None)
        self.assertEqual(out["functions"]["good"]["status"], "modeled")
        self.assertEqual(out["functions"]["good"]["result"], "(arg0 * 3)")
        self.assertEqual(out["functions"]["bad"]["status"], "unknown")

    def test_arm_shift_reproducer_not_in_double_search_or_equiv(self):
        import hashlib
        import json
        import tempfile
        from codeatlas.pipeline import build_snapshot
        from codeatlas.search import search_snapshot

        source = ("unsigned thrice(unsigned x){return 3u*x;}\n"
                  "unsigned duo(unsigned x){return x+x;}\n")
        manifest = {
            "source": "k.c",
            "source_hash": hashlib.sha256(source.encode()).hexdigest(),
            "builds": [{"id": "fresh", "source": "k.c", "assembly": "k.s",
                        "architecture": "arm64", "optimization": "O2"}],
        }
        config = {"sources": ["k.c"], "assembly_manifest": "manifest.json"}
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "k.s").write_text(ARM_SHIFT_REPRO, encoding="utf-8")
            (base / "k.c").write_text(source, encoding="utf-8")
            (base / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            (base / "codeatlas.config.json").write_text(json.dumps(config), encoding="utf-8")
            snap = build_snapshot(base)

            claims = {c["subject"]: (c["value"], c["strength"])
                      for c in snap["claims"] if c.get("predicate") == "normal_return"}
            self.assertEqual(claims["asm:fresh:thrice"], ("(x * 3)", "proved"))
            self.assertEqual(claims["asm:fresh:duo"], ("(x * 2)", "proved"))
            self.assertNotEqual(claims["asm:fresh:thrice"],
                                ("(x * 2)", "proved"))

            equiv = [(r["source"], r["target"]) for r in snap["relations"]
                     if r["type"] == "EQUIV_FOR"]
            self.assertNotIn(("asm:fresh:thrice", "asm:fresh:duo"), equiv)
            self.assertNotIn(("asm:fresh:duo", "asm:fresh:thrice"), equiv)
            for source_id, target_id in equiv:
                pair = {source_id, target_id}
                self.assertNotEqual(pair, {"asm:fresh:thrice", "asm:fresh:duo"})

            entities = {e["id"]: e for e in snap["entities"]}
            thrice_entity = entities["asm:fresh:thrice"]
            self.assertNotIn("returns_double", thrice_entity.get("behavior_tags") or [])
            self.assertIn("returns_double", entities["asm:fresh:duo"].get("behavior_tags") or [])

            hits = search_snapshot(snap, "哪些函数恒等于输入的两倍？",
                                   filters={"build_id": "fresh"})["results"]
            ids = [h.get("entity_id") for h in hits]
            self.assertIn("asm:fresh:duo", ids)
            self.assertNotIn("asm:fresh:thrice", ids)


if __name__ == "__main__":
    unittest.main()
