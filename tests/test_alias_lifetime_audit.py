"""Regression tests from alias-lifetime-75447b5: joint conditional writes,
branch-preserving alias results, writeback providers, partial byte provenance,
selective layout revocation/replay and built-in validator negative controls."""
from __future__ import annotations

import copy
import json
import unittest
from unittest.mock import patch

from codeatlas import acceptance_v03 as acc
from codeatlas import storage_model as sm
from codeatlas.storage_model import FieldAliasStore, LifecycleModel, t29_alias_scenarios


def rows(row):
    return row.get("branches") if isinstance(row, dict) and row.get("branches") else [row]


def possible(row):
    return sorted({r.get("value") for r in rows(row) if isinstance(r.get("value"), int)})


def by_cond(row):
    return {r.get("condition"): r for r in rows(row)}


def dual_store():
    m = LifecycleModel()
    for name, address, value in (("C", 100, 11), ("D", 116, 22)):
        m.allocate(name, "S", address, layout={"fuel": (0, 4)})
        m.write(name, 0, 4, value, op="init_" + name)
    return m


class LifecycleConditionalTests(unittest.TestCase):
    def test_conditional_write_updates_joint_states_and_subsequent_overwrite(self):
        m = dual_store()
        self.assertEqual([m.read(k, 0, 4)["value"] for k in "CD"], [11, 22])
        w = m.ambiguous_write(["C", "D"], 0, 4, 99, op="choose")
        self.assertEqual(sorted(x["target"] for x in w["branches"]), ["C", "D"])
        self.assertTrue(all(x["value"] == 99 for x in w["branches"]))
        self.assertEqual({x["target"]: x["pre_value"] for x in w["branches"]}, {"C": 11, "D": 22})
        self.assertEqual(possible(m.read("C", 0, 4)), [11, 99])
        self.assertEqual(possible(m.read("D", 0, 4)), [22, 99])
        amb = m.ambiguous_read(["C", "D"], 0, 4)
        self.assertEqual(possible(amb), [11, 22, 99])
        same_ref = m.ambiguous_read(["C", "D"], 0, 4, same_reference=True)
        self.assertEqual(possible(same_ref), [99])
        # Replay the conditional prefix, then deterministic overwrite preserves joint correlation.
        rp = m.replay(json.loads(json.dumps(m.events)))
        self.assertEqual(possible(rp.read("C", 0, 4)), [11, 99])
        self.assertEqual(possible(rp.read("D", 0, 4)), [22, 99])
        rp.write("C", 0, 4, 55, op="overwrite_C")
        rc, rd = rp.read("C", 0, 4), rp.read("D", 0, 4)
        self.assertEqual(possible(rc), [55])
        self.assertEqual(possible(rd), [22, 99])
        cm, dm = by_cond(rc), by_cond(rd)
        self.assertEqual({(cm[k]["value"], dm[k]["value"]) for k in cm},
                         {(55, 22), (55, 99)})

    def test_conditional_and_ended_instances_are_not_live_write_targets(self):
        m = dual_store()
        m.end_lifetime("C")
        self.assertEqual(m.read("C", 0, 4)["status"], "ended_lifetime")
        with self.assertRaises((ValueError, KeyError)):
            m.write("C", 0, 4, 77)
        w = m.ambiguous_write(["C", "D"], 0, 4, 77, op="after_end")
        self.assertNotIn("C", [x.get("target") for x in w["branches"]])
        # With C ended, D is the only live target, so the conditional write is
        # deterministic for D and C is never a normal write branch.
        self.assertEqual(possible(m.read("D", 0, 4)), [77])

    def test_partial_initialization_keeps_own_provenance_and_old_residual(self):
        m = LifecycleModel()
        m.allocate("A", "S", 100, layout={"fuel": (0, 4)})
        m.write("A", 0, 4, 0x12345678, op="A4")
        m.end_lifetime("A")
        m.allocate("B", "S", 100, layout={"hp": (0, 4)})
        empty = m.read("B", 0, 4)
        self.assertEqual([empty.get(k) for k in ("status", "value", "business_name", "residual_from")],
                         ["uninitialized", None, None, ["A"]])
        m.write("B", 1, 2, 0xAABB, op="B2")
        part = m.read("B", 0, 4)
        self.assertEqual(part["missing_bytes"], [0, 3])
        self.assertEqual([[x["byte_offset"], x["previous_op"]] for x in part["residual_bytes"]],
                         [[0, "A4"], [3, "A4"]])
        self.assertEqual([[x["byte_offset"], x["write_op"], x["source_byte"]]
                          for x in part["provenance"]], [[1, "B2", 0], [2, "B2", 1]])
        m.write("B", 0, 1, 0x11, op="B0")
        m.write("B", 3, 1, 0x22, op="B3")
        full = m.read("B", 0, 4)
        self.assertEqual(full["value"], 0x22AABB11)
        self.assertEqual([x["write_op"] for x in full["provenance"]], ["B0", "B2", "B2", "B3"])
        self.assertEqual(full["business_name"], "hp")


class AliasEvidenceTests(unittest.TestCase):
    def test_conditions_are_preserved_even_when_values_and_providers_match(self):
        st = FieldAliasStore("unknown", entry_value=10)
        q = st.write("q", 99, "set_q")
        r = st.read("q", "inspect_q")
        self.assertEqual(possible(r), [99])
        want = sorted((x["condition"], x["object"], x["post_state"]) for x in q["branches"])
        for row in (r, st.state_of("q")):
            got = sorted((v["condition"], v["object"], v["state"]) for v in row["branches"])
            self.assertEqual(got, want)
            self.assertTrue(row["conditional"])

    def test_other_field_is_unknown_not_exception_or_partial_mutation(self):
        st = FieldAliasStore("unknown", entry_value=10)
        st.write("p", 2, field_name="other")
        n = len(st.events)
        result = st.read("q", field_name="other")
        self.assertTrue(result.get("conditional"))
        self.assertIn(2, possible(result))
        self.assertEqual(st.events[n:], [e for e in st.events[n:] if e.get("field") == "other"])
        # A branch without the field has an explicit uninitialized result.
        self.assertTrue(any(b.get("initialized") is False for b in rows(result)))
        self.assertTrue(any(v.get("value") is None for v in rows(result)))

    def test_generated_operations_do_not_collide_and_three_refs_are_explicitly_rejected(self):
        st = FieldAliasStore("same", entry_value=10)
        w1 = st.write("p", 3, op="w1")
        w2 = st.write("q", 4)
        self.assertNotEqual(w1["op"], w2["op"])
        with self.assertRaises((ValueError, NotImplementedError)):
            FieldAliasStore("unknown", refs=["p", "q", "r"], entry_value=0)
        # Two-reference unknown enumeration (writes p=1,q=2): q may alias p or be distinct.
        st2 = FieldAliasStore("unknown", refs=["p", "q"], entry_value=0)
        st2.write("p", 1, op="event_1")
        st2.write("q", 2, op="event_2")
        def pairs(key):
            return sorted({(b["value"], "entry" if str(b["provider"]).startswith("entry:") else b["provider"])
                           for b in rows(st2.read(key))})
        self.assertEqual(pairs("p"), [(1, "event_1"), (2, "event_2")])
        self.assertEqual(pairs("q"), [(2, "event_2")])

    def test_t29_scenarios_use_independent_inputs_and_real_conditional_writeback(self):
        t = t29_alias_scenarios()
        for mode in ("same", "disjoint", "unknown"):
            z = t[mode]["prewrite_direction"]
            self.assertEqual(possible(z["write_q"]), [1])
            self.assertTrue(all(r.get("provider") == "write:q=1" for r in rows(z["write_q"])))
            self.assertEqual(possible(z["old_read"]), [10])
        self.assertEqual(t["same"]["prewrite_direction"]["prewrite_delta"], 7)
        self.assertEqual(t["disjoint"]["prewrite_direction"]["prewrite_delta"], -2)
        self.assertEqual(t["unknown"]["prewrite_direction"]["prewrite_delta"], [7, -2])
        third = t["unknown"]["reread_plus"]
        self.assertEqual(possible(third["write_p"]), [12, 101])
        self.assertTrue(all(r.get("provider") == "write:p=reread+2" for r in rows(third["write_p"])))
        rm, em = by_cond(third["reread"]), by_cond(third["exit"])
        self.assertEqual(rm["same_object"]["value"], 99)
        self.assertEqual(rm["same_object"]["provider"], "write:q=99")
        self.assertEqual(rm["distinct_objects"]["value"], 10)
        self.assertTrue(str(rm["distinct_objects"]["provider"]).startswith("entry:"))
        self.assertEqual({k: em[k]["value"] for k in em}, {"same_object": 101, "distinct_objects": 12})
        self.assertTrue(all(rm[k]["provider"] != em[k]["provider"] for k in rm))
        fourth = t["unknown"]["reduce_then_other_write"]
        fm, nm = by_cond(fourth["final_read"]), by_cond(fourth["net"])
        self.assertEqual(fm["same_object"]["provider"], "write:q=99")
        self.assertEqual(fm["distinct_objects"]["provider"], "write:p=8")
        self.assertEqual(nm["same_object"]["delta"], 89)
        self.assertEqual(nm["same_object"]["provider"], "write:q=99")
        self.assertEqual(nm["distinct_objects"]["delta"], -2)
        self.assertEqual(nm["distinct_objects"]["provider"], "write:p=8")


class ReplayAndValidatorTests(unittest.TestCase):
    def test_selective_revoke_and_json_replay_are_equivalent_to_direct_execution(self):
        m = dual_store()
        m.allocate("U", "S", 132, candidate_layouts=[{"hp": (0, 4)}, {"fuel": (0, 4)}])
        m.write("U", 0, 4, 30, op="init_U")
        m.revoke_layout_mapping("C")
        rebuilt = m.replay(json.loads(json.dumps(copy.deepcopy(m.events))))
        expected = {
            "C": {"status": "initialized", "field_status": "candidate", "value": 11, "field": None,
                  "business_name": None, "candidates": ["fuel"]},
            "D": {"status": "initialized", "field_status": "known", "value": 22, "field": "fuel",
                  "business_name": "fuel", "candidates": []},
            "U": {"status": "initialized", "field_status": "candidate", "value": 30, "field": None,
                  "business_name": None, "candidates": ["hp", "fuel"]},
        }
        for model in (m, rebuilt):
            for k, want in expected.items():
                r = model.read(k, 0, 4)
                self.assertEqual({key: r.get(key) for key in want}, want)
        # Auto op after replay must not reuse an earlier operation identity.
        mo = LifecycleModel()
        mo.allocate("E", "S", 200)
        mo.read("E", 0, 4)
        old = mo.write("E", 0, 4, 20)
        b = mo.replay(copy.deepcopy(mo.events))
        new = b.write("E", 0, 4, 30)
        self.assertNotEqual(old["op"], new["op"])
        self.assertEqual(b.read("E", 0, 4)["value"], 30)

    def test_builtin_t29_t31_acceptance_rejects_tampered_evidence(self):
        # Intact model checks pass (both remain partial until real frontends connect).
        with patch.object(sm, "t29_alias_scenarios", side_effect=lambda: t29_alias_scenarios()):
            self.assertEqual(acc._t29(None)["status"], "partial")
        with patch.object(sm, "LifecycleModel", LifecycleModel):
            self.assertEqual(acc._t31(None)["status"], "partial")
        base = t29_alias_scenarios()
        mutations = []
        def mutate(kind):
            table = copy.deepcopy(base)
            if kind == "guard":
                b = table["unknown"]["alias_overwrite_read"]["read_p"]["branches"]
                b[0]["condition"], b[1]["condition"] = b[1]["condition"], b[0]["condition"]
            elif kind == "exit_source":
                b = table["unknown"]["reduce_then_other_write"]["net"]["branches"]
                b[0]["provider"], b[1]["provider"] = b[1]["provider"], b[0]["provider"]
            elif kind == "drop_write_q":
                for mode in ("same", "disjoint", "unknown"):
                    table[mode]["prewrite_direction"].pop("write_q")
            return table
        for kind in ("guard", "exit_source", "drop_write_q"):
            with patch.object(sm, "t29_alias_scenarios", side_effect=lambda k=kind: mutate(k)):
                self.assertEqual(acc._t29(None)["status"], "fail", kind)
            mutations.append(kind)
        self.assertEqual(len(mutations), 3)

    def test_builtin_t31_rejects_conditional_value_corruption_and_ignored_revoke(self):
        class CorruptValues(LifecycleModel):
            def ambiguous_write(self, *args, **kwargs):
                out = super().ambiguous_write(*args, **kwargs)
                for b in out["branches"]:
                    b["value"] = -123
                return out
        class IgnoreRevoke(LifecycleModel):
            def revoke_layout_mapping(self, instance_id):
                return None
        with patch.object(sm, "LifecycleModel", CorruptValues):
            self.assertEqual(acc._t31(None)["status"], "fail")
        with patch.object(sm, "LifecycleModel", IgnoreRevoke):
            self.assertEqual(acc._t31(None)["status"], "fail")


if __name__ == "__main__":
    unittest.main()
