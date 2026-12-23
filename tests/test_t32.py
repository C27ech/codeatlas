"""T32: temporal comparison bases captured_read / pre_store_value(pre_write) / entry_exit."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from codeatlas import acceptance_v03, temporal
from codeatlas.pipeline import build_snapshot

HEADER = ("from dataclasses import dataclass\n@dataclass\nclass Tank:\n    fuel: int\n\n"
          "def charge(t: Tank, d: int, hook: 'Rule') -> int:\n")
BODIES = {
    "captured": "    old = t.fuel\n    hook(d)\n    n = max(0, old - d)\n    t.fuel = n\n    return n\n",
    "unused": ("    old = t.fuel\n    hook(d)\n    current = t.fuel\n"
               "    n = max(0, old - d)\n    t.fuel = n\n    return n\n"),
    "fresh": ("    old = t.fuel\n    hook(d)\n    current = t.fuel\n"
              "    n = max(0, current - d)\n    t.fuel = n\n    return n\n"),
    "clean": "    old = t.fuel\n    n = max(0, old - d)\n    t.fuel = n\n    return n\n",
    "extra_write": ("    old = t.fuel\n    hook(d)\n    n = max(0, old - d)\n"
                    "    t.fuel = n\n    t.fuel = 99\n    return n\n"),
    "write_before_read": ("    t.fuel = 3\n    old = t.fuel\n    hook(d)\n"
                          "    n = max(0, old - d)\n    t.fuel = n\n    return n\n"),
    "unknown_after_write": ("    old = t.fuel\n    hook(d)\n    n = max(0, old - d)\n"
                            "    t.fuel = n\n    hook(d)\n    return n\n"),
    "branch": ("    old = t.fuel\n    if d > 0:\n        n = max(0, old - d)\n"
               "    else:\n        n = max(0, old - d)\n    t.fuel = n\n    return n\n"),
}


def _build(mode: str):
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        (base / "fuel.py").write_text(HEADER + BODIES[mode], encoding="utf-8")
        return build_snapshot(base, mode="full")


class TemporalBasisTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.snaps = {mode: _build(mode) for mode in BODIES}
        cls.groups = {mode: temporal.claims_by_basis(s, function="charge") for mode, s in cls.snaps.items()}

    def _has(self, mode, basis, pred, coverage=None):
        return any(c.get("predicate") == pred and (coverage is None or c.get("coverage") == coverage)
                   for c in self.groups[mode].get(basis, []))

    def test_three_bases_are_distinct_and_pre_write_alias_is_compatible(self):
        self.assertTrue(self._has("captured", "captured_read", "strict_decrease", "partial"))
        self.assertFalse(self._has("captured", "pre_store_value", "strict_decrease"))
        self.assertTrue(self._has("captured", "entry_exit", "entry_exit_strict_decrease", "closed"))
        self.assertTrue(self._has("fresh", "pre_store_value", "strict_decrease", "closed"))
        self.assertFalse(self._has("fresh", "captured_read", "strict_decrease"))
        # alias table, metadata and reader accept the design name pre_write.
        self.assertEqual(temporal.canonical_basis("pre_write"), "pre_store_value")
        self.assertEqual(temporal.canonical_basis("pre_store_value"), "pre_store_value")
        self.assertEqual(temporal.canonical_basis("entry_exit"), "entry_exit")
        self.assertIsNone(temporal.canonical_basis("made_up"))
        meta = self.snaps["fresh"].get("temporal_bases") or {}
        self.assertEqual(meta.get("schema"), "temporal-bases-1")
        self.assertEqual((meta.get("aliases") or {}).get("pre_write"), "pre_store_value")
        alias_claims = temporal.pre_write_claims(self.snaps["fresh"], function="charge")
        self.assertTrue(alias_claims)
        self.assertTrue(all(c["canonical_basis"] == "pre_store_value" for c in alias_claims))
        # A legacy/external claim labelled with the design name is still read as pre_store.
        fake = {"claims": [{"predicate": "strict_decrease", "scope": {"entry": "f",
                                                                       "comparison_basis": "pre_write"}}]}
        got = temporal.claims_by_basis(fake, basis="pre_store_value")
        self.assertEqual(len(got.get("pre_store_value", [])), 1)

    def test_unused_reread_keeps_old_expression_and_entry_exit_but_fresh_uses_new_value(self):
        def old_expr(mode):
            for op in self.snaps[mode]["operations"]:
                f02 = op.get("f02") or {}
                if op.get("kind") == "write" and f02.get("pattern") == "clamp_decrement":
                    return f02.get("old_expr")
            return None
        self.assertEqual(old_expr("captured"), "t.fuel")
        self.assertEqual(old_expr("unused"), "t.fuel")
        self.assertNotEqual(old_expr("fresh"), old_expr("captured"))
        self.assertIn("#v", str(old_expr("fresh")))
        self.assertTrue(self._has("unused", "captured_read", "strict_decrease", "partial"))
        self.assertFalse(self._has("unused", "pre_store_value", "strict_decrease"))
        self.assertTrue(self._has("unused", "entry_exit", "entry_exit_strict_decrease", "closed"))
        self.assertFalse(self._has("fresh", "entry_exit", "entry_exit_strict_decrease"))

    def test_entry_exit_details_and_negative_controls(self):
        ee = next(c for c in self.groups["captured"]["entry_exit"]
                  if c["predicate"] == "entry_exit_strict_decrease")
        scope = ee["scope"]
        self.assertEqual(scope["entry_value"], "t.fuel")
        self.assertIn("max(0, (t.fuel - d))", scope["exit_value"])
        self.assertEqual(scope["entry_read_line"], 7)
        self.assertEqual(scope["write_line"], 10)
        self.assertEqual(scope["condition"], ["入口值 > 0", "d > 0"])
        self.assertEqual(scope["comparison_basis"], "entry_exit")
        self.assertEqual(ee["coverage"], "closed")
        # Extra write after the F02 write, an unknown call after it, a write before
        # the entry read, or a branch must not yield a closed entry_exit decrease.
        for mode in ("extra_write", "unknown_after_write", "write_before_read", "branch"):
            self.assertFalse(self._has(mode, "entry_exit", "entry_exit_strict_decrease"), mode)
        self.assertTrue(self._has("clean", "entry_exit", "entry_exit_strict_decrease", "closed"))
        self.assertTrue(self._has("clean", "pre_store_value", "strict_decrease", "closed"))
        # Witness: entry=10, pre-write=1, d=2 → write 8; historical/entry decrease 2,
        # pre-write direction would be an increase of 7.
        a, pre, d, new = 10, 1, 2, 8
        self.assertEqual(new, max(0, a - d))
        self.assertLess(new, a)
        self.assertGreater(new, pre)
        self.assertEqual(a - new, 2)
        self.assertEqual(new - pre, 7)

    def test_t32_acceptance_passes_and_extended_matrix_updates(self):
        item = acceptance_v03._t32(type("C", (), {"raw": self.snaps["captured"]})())
        self.assertEqual(item["status"], "pass", item["detail"])
        root_snap = build_snapshot(Path(__file__).resolve().parents[1], mode="full")
        ext = acceptance_v03.compute_extended(None, root_snap, root_snap, [])
        statuses = {i["id"]: i["status"] for i in ext["items"]}
        self.assertEqual(statuses["T32"], "pass")
        self.assertEqual((statuses["T27"], statuses["T28"]), ("pass", "pass"))
        self.assertEqual((ext["passed"], ext["partial"], ext["failed"], ext["not_run"], ext["total"]),
                         (4, 1, 0, 9, 14))
        self.assertEqual((statuses["T29"], statuses["T30"], statuses["T31"]), ("partial", "pass", "not_run"))
        self.assertTrue(all(statuses["T%02d" % n] == "not_run" for n in [31] + list(range(33, 41))))


if __name__ == "__main__":
    unittest.main()
