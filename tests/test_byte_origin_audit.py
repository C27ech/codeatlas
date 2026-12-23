"""Regression tests for byte-origin-eae43f99: address identity, read
projections, byte provenance/reverse lookup, Python read identities, T30
validator sabotage, T29 alias table and T31 lifecycle isolation."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codeatlas import acceptance_v03 as acc
from codeatlas import pipeline, temporal, valuegraph
from codeatlas.pipeline import build_snapshot
from codeatlas.storage_model import LifecycleModel, t29_alias_scenarios

ROOT = Path(__file__).resolve().parents[1]


def build_asm(code: str, arch: str):
    with tempfile.TemporaryDirectory(prefix="codeatlas-byte-test-") as tmp:
        base = Path(tmp)
        (base / "check.s").write_text(code, encoding="utf-8")
        (base / "codeatlas.config.json").write_text(json.dumps({
            "sources": [], "assembly_files": [{"id": "abi", "path": "check.s",
                                               "architecture": arch, "optimization": "O0"}]}),
            encoding="utf-8")
        return build_snapshot(base, mode="full")


def asm_code(cases):
    return ".text\n" + "".join(".globl _%s\n_%s:\n" % (n, n) +
                               "".join("    " + op + "\n" for op in ops)
                               for n, ops in cases.items())


def fixtures(arch):
    if arch == "x86_64":
        sub, end = ["subq $16, %rsp"], ["addq $16, %rsp", "retq"]
        write = ["movl $1, 4(%rsp)", "movl $2, 5(%rsp)"]
        load, wide, narrow = "movl 4(%rsp), %eax", "movq 4(%rsp), %rdx", "movzbl 4(%rsp), %eax"
        small = ["movb $5, 4(%rsp)"]
        repeated = ["movl $513, %ecx", "movl %ecx, 4(%rsp)", "movl %ecx, 5(%rsp)"]
        sym = ["movl %edi, 4(%rsp)", "movb $1, 5(%rsp)"]
    else:
        sub, end = ["sub sp, sp, #16"], ["add sp, sp, #16", "ret"]
        write = ["mov w2, #1", "str w2, [sp, #4]", "mov w3, #2", "stur w3, [sp, #5]"]
        load, wide, narrow = "ldr w0, [sp, #4]", "ldur x4, [sp, #4]", "ldrb w0, [sp, #4]"
        small = ["mov w2, #5", "strb w2, [sp, #4]"]
        repeated = ["mov w2, #513", "str w2, [sp, #4]", "stur w2, [sp, #5]"]
        sym = ["str w0, [sp, #4]", "mov w2, #1", "strb w2, [sp, #5]"]
    return {
        "single": sub + write + [load] + end,
        "twice": sub + write + [load, load] + end,
        "repeated": sub + repeated + [load] + end,
        "symbolic": sub + sym + [load] + end,
        "partial": sub + small + [wide, narrow] + end,
        "control": sub + small + [narrow] + end,
    }


def address_program(arch, via_sp, shift):
    if arch == "arm64":
        base = "add x9, sp, #2, lsl #12" if via_sp else "mov x9, #8192"
        return ["mov w2, #1", "str w2, [sp, #8192]", base, "mov w3, #2",
                "stur w3, [x9, #%d]" % shift, "ldr w0, [sp, #8192]", "ret"]
    base = "leaq 8192(%rsp), %rcx" if via_sp else "movq $8192, %rcx"
    return ["movl $1, 8192(%rsp)", base, "movl $2, %d(%%rcx)" % shift,
            "movl 8192(%rsp), %eax", "retq"]


def graph(s, name):
    return valuegraph.function_value_graph(s, build_id="abi", function=name)


class AddressIdentityTests(unittest.TestCase):
    def test_constant_base_is_not_a_stack_offset_and_sp_derived_stays_exact(self):
        for arch in ("arm64", "x86_64"):
            cases = {}
            for via in ("stack", "absolute"):
                for shift in (0, 1, 4):
                    cases[via + str(shift)] = address_program(arch, via == "stack", shift)
            snap = build_asm(asm_code(cases), arch)
            with self.subTest(arch=arch):
                for via, shift, expected in (("stack", 0, "2"), ("stack", 1, "513"),
                                             ("stack", 4, "1")):
                    ent = next(e for e in snap["entities"] if e["id"] == "asm:abi:" + via + str(shift))
                    self.assertEqual(ent.get("status"), "modeled")
                    self.assertEqual(str(ent.get("result")), expected)
                    g = graph(snap, via + str(shift))
                    self.assertTrue(any(r["type"] == "STATE_OUT"
                                        and (r.get("qualifiers") or {}).get("space") == "stack"
                                        for r in g["relations"]))
                for shift, bad in ((0, "2"), (1, "513")):
                    name = "absolute" + str(shift)
                    ent = next(e for e in snap["entities"] if e["id"] == "asm:abi:" + name)
                    self.assertEqual(ent.get("status"), "unknown",
                                     "absolute numeric base must be unknown, never modeled %s" % bad)
                    g = graph(snap, name)
                    stack_writes = [r for r in g["relations"] if r["type"] == "STATE_OUT"
                                    and (r.get("qualifiers") or {}).get("space") == "stack"]
                    self.assertLessEqual(len(stack_writes), 1)
                    proved = [c for c in snap["claims"] if c.get("subject") == ent["id"]
                              and c.get("predicate") == "normal_return" and c.get("strength") == "proved"]
                    self.assertEqual(proved, [])


class ByteProjectionAndOriginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.snaps = {arch: build_asm(asm_code(fixtures(arch)), arch) for arch in ("arm64", "x86_64")}

    def test_partial_read_does_not_pollute_narrow_state_or_source(self):
        for arch, snap in self.snaps.items():
            with self.subTest(arch=arch):
                ent = next(e for e in snap["entities"] if e["id"] == "asm:abi:partial")
                self.assertEqual(str(ent.get("result")), "5")  # narrow load still returns 5
                g = graph(snap, "partial")
                states = [x for x in g["states"] if ":stack:" in str(x.get("location_id"))]
                state_ids = {x["id"] for x in states}
                writes = [r for r in g["relations"] if r["type"] == "STATE_OUT" and r["target"] in state_ids]
                reads = [r for r in g["relations"] if r["type"] == "STATE_IN" and r["target"] in state_ids]
                lo = [v for v in g["values"] if v.get("value_kind") == "memory_read"]
                self.assertEqual(len(writes), 1)
                self.assertGreaterEqual(len(reads), 2)
                self.assertEqual(len(lo), len(reads))
                self.assertEqual(lo[0].get("status"), "unknown")   # wide read unknown
                self.assertTrue(lo[-1].get("derived_from"))         # narrow read still from write
                self.assertEqual(reads[-1]["target"], writes[0]["target"])
                # All written bytes were accounted; no extra entry state replaces the narrow write.
                self.assertFalse(any(st.get("state_kind") == "entry" for st in states))

    def test_composite_projection_traces_writes_ranges_and_stable_state(self):
        for arch, snap in self.snaps.items():
            with self.subTest(arch=arch):
                # single: 513, two providers, no entry state, state lookup returns original writes.
                g = graph(snap, "single")
                states = [x for x in g["states"] if ":stack:" in str(x.get("location_id"))]
                self.assertFalse(any(x.get("state_kind") == "entry" for x in states))
                comps = [x for x in states if x.get("state_kind") == "composite"]
                self.assertEqual(len(comps), 1)
                tr = valuegraph.trace_value(snap, comps[0]["id"], direction="up")
                self.assertTrue(tr.get("found"))
                contrib = tr.get("contributors") or []
                self.assertEqual(len(contrib), 2)
                self.assertTrue(all(c.get("write_operation_id") for c in contrib))
                cover = {}
                for c in contrib:
                    for rng in c["ranges"]:
                        cover.setdefault(c["write_state"], set()).update(range(rng["start"], rng["end"]))
                self.assertEqual(sorted(map(sorted, cover.values())), [[0, 1, 2, 3, 4, 5, 6, 7],
                                                                        list(range(8, 32))])
                # twice: two distinct read results share one logical projection state; no extra entry.
                g2 = graph(snap, "twice")
                states2 = [x for x in g2["states"] if ":stack:" in str(x.get("location_id"))]
                self.assertFalse(any(x.get("state_kind") == "entry" for x in states2))
                comps2 = [x for x in states2 if x.get("state_kind") == "composite"]
                self.assertEqual(len(comps2), 1)
                reads2 = [r for r in g2["relations"] if r["type"] == "STATE_IN" and r["target"] == comps2[0]["id"]]
                self.assertEqual(len(reads2), 2)
                lo2 = [v for v in g2["values"] if v.get("value_kind") == "memory_read"]
                self.assertEqual(len(lo2), 2)
                self.assertNotEqual(lo2[0]["id"], lo2[1]["id"])
                # repeated: shared content value allowed, but byte origins distinguish two writes.
                g3 = graph(snap, "repeated")
                ent3 = next(e for e in snap["entities"] if e["id"] == "asm:abi:repeated")
                self.assertEqual(str(ent3.get("result")), "131329")
                comp3 = [x for x in g3["states"] if x.get("state_kind") == "composite"
                         and ":stack:" in str(x.get("location_id"))]
                tr3 = valuegraph.trace_value(snap, comp3[0]["id"], direction="up")
                c3 = tr3.get("contributors") or []
                self.assertEqual(len(c3), 2)
                origin = {}
                for c in c3:
                    origin[c["write_state"]] = sorted(rng.get("source_byte") for rng in c["ranges"])
                self.assertEqual(sorted(origin.values()), [[0], [0, 1, 2]])
                # symbolic: unknown value still retains both original writes as dependencies.
                g4 = graph(snap, "symbolic")
                ent4 = next(e for e in snap["entities"] if e["id"] == "asm:abi:symbolic")
                self.assertEqual(ent4.get("status"), "unknown")
                lo4 = [v for v in g4["values"] if v.get("value_kind") == "memory_read"]
                self.assertTrue(any(v.get("derived_from") for v in lo4))


class PythonReadIdentityTests(unittest.TestCase):
    def _run_trace(self, mode, aug):
        header = "from dataclasses import dataclass\n@dataclass\nclass Tank:\n    fuel: int\n\n"
        sig = ", hook: 'Rule'" if mode == "hook" else (", u: Tank" if mode == "may_alias" else "")
        mid = {"hook": "hook(d)", "may_alias": "u.fuel = 99",
               "same": "u = t\n    u.fuel = 99", "clean": "d = d"}[mode]
        op = "+= d" if aug else "= t.fuel + d"
        src = (header + "def charge(t: Tank, d: int" + sig + ") -> int:\n    old = t.fuel\n    " +
               mid + "\n    t.fuel " + op + "\n    return t.fuel\n")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "case.py").write_text(src, encoding="utf-8")
            snap = build_snapshot(base, mode="full")
        return snap, snap["field_traces"]["fn:case.py:charge"]

    def test_augassign_reads_are_distinct_and_do_not_reuse_stale_result(self):
        for mode in ("hook", "may_alias", "same", "clean"):
            for aug in (True, False):
                with self.subTest(mode=mode, aug=aug):
                    snap, trace = self._run_trace(mode, aug)
                    reads = [e for e in trace if e["kind"] == "read" and e["caller"] == "charge"]
                    self.assertEqual(len(reads), 3)
                    self.assertEqual(len({e["read_seq"] for e in reads}), 3)
                    if mode in ("hook", "may_alias") and aug:
                        self.assertNotEqual(reads[0]["read_version"], reads[1]["read_version"])
                    if aug and mode in ("hook", "may_alias"):
                        # The augmented write must carry the post-interference read as input,
                        # not the original captured read identity.
                        writes = [e for e in trace if e["kind"] == "write"]
                        self.assertTrue(writes)
                        self.assertTrue(any(w.get("read_seq") == reads[1]["read_seq"] for w in writes),
                                        "augmented write must consume the post-interference read")


class ValidatorAndModelTests(unittest.TestCase):
    def test_t30_acceptance_rejects_seven_sabotage_modes(self):
        real = pipeline.build_snapshot

        def run(mode):
            touched = []

            def instrument(*args, **kwargs):
                s = real(*args, **kwargs)
                vals = [v for v in s["entities"] if v.get("value_kind") == "memory_reconstruct"
                        and v.get("function") == "unit5"]
                if len(vals) != 1:
                    raise ValueError("fixture adapter needs one unit5 reconstruction")
                v = vals[0]
                segs = v["segments"]
                if mode == "intact":
                    return s
                if mode == "bad_result":
                    next(e for e in s["entities"] if e["id"] == "asm:abi:unit5")["result"] = "514"
                elif mode == "swap_p_q":
                    a, b = segs[0]["source"], segs[1]["source"]
                    v["segments"] = [dict(seg, source=(a if seg["source"] == b else b)) for seg in segs]
                elif mode == "unknown_values":
                    v["segments"] = [dict(seg, source="missing_q" if i else "missing_p")
                                     for i, seg in enumerate(segs)]
                    v["derived_from"] = ["missing_p", "missing_q"]
                elif mode == "overlap_segments":
                    v["segments"] = [dict(seg, start=0, end=8) for seg in segs]
                elif mode in ("no_flows", "no_state_in", "no_state_out"):
                    kind = {"no_flows": "FLOWS_TO", "no_state_in": "STATE_IN",
                            "no_state_out": "STATE_OUT"}[mode]
                    def affected(r):
                        if r["type"] != kind:
                            return False
                        return r["target"] == v["id"] if kind == "FLOWS_TO" else ":abi:unit5:" in r["target"]
                    old = s["relations"]
                    s["relations"] = [r for r in old if not affected(r)]
                    assert len(old) > len(s["relations"])
                touched.append(v["id"])
                return s

            with patch.object(pipeline, "build_snapshot", side_effect=instrument):
                res = acc._t30(None)
            if mode != "intact":
                self.assertEqual(len(touched), 2, mode)
            expected = "pass" if mode == "intact" else "fail"
            return res["status"] == expected

        for mode in ("intact", "bad_result", "swap_p_q", "unknown_values",
                     "overlap_segments", "no_flows", "no_state_in", "no_state_out"):
            with self.subTest(mode=mode):
                self.assertTrue(run(mode))

    def test_t29_alias_table_t31_lifecycle_and_extended_matrix(self):
        t = t29_alias_scenarios()
        self.assertEqual(t["same"]["alias_overwrite_read"]["read_p"]["value"], 2)
        self.assertEqual(t["same"]["alias_overwrite_read"]["read_p"]["provider"], "write:q=2")
        self.assertEqual(t["disjoint"]["alias_overwrite_read"]["read_p"]["value"], 1)
        self.assertEqual(t["disjoint"]["alias_overwrite_read"]["read_p"]["provider"], "write:p=1")
        self.assertEqual({b["value"] for b in t["unknown"]["alias_overwrite_read"]["read_p"]["branches"]}, {1, 2})
        self.assertEqual(t["same"]["prewrite_direction"]["prewrite_delta"], 7)
        self.assertEqual(t["disjoint"]["prewrite_direction"]["prewrite_delta"], -2)
        self.assertEqual(t["unknown"]["prewrite_direction"]["prewrite_delta"], [7, -2])
        self.assertEqual(t["same"]["reread_plus"]["result"]["value"], 101)
        self.assertEqual(t["disjoint"]["reread_plus"]["result"]["value"], 12)
        self.assertEqual(t["same"]["reduce_then_other_write"]["net"]["delta"], 89)
        self.assertEqual(t["disjoint"]["reduce_then_other_write"]["net"]["delta"], -2)
        root = build_snapshot(ROOT, mode="full")
        t29 = acc._t29(type("C", (), {"raw": root})())
        t31 = acc._t31(type("C", (), {"raw": root})())
        self.assertEqual(t29["status"], "partial")
        self.assertEqual(t31["status"], "partial", t31["detail"])
        ext = acc.compute_extended(None, root, root, [])
        st = {i["id"]: i["status"] for i in ext["items"]}
        self.assertEqual((st["T29"], st["T30"], st["T31"], st["T32"]),
                         ("partial", "pass", "partial", "pass"))
        self.assertEqual((ext["passed"], ext["partial"], ext["failed"], ext["not_run"], ext["total"]),
                         (4, 2, 0, 8, 14))


if __name__ == "__main__":
    unittest.main()
