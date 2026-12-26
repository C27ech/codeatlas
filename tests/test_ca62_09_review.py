"""CA62-09 regressions for path identity and evidence from saved snapshots."""
import copy
import json
from pathlib import Path
import tempfile
import unittest

from codeatlas import conditions as C
from codeatlas.condition_audit import validate_claim_conditions, validate_snapshot_conditions
from scripts import ca62_09_collector as collector


HEAD = """from dataclasses import dataclass
@dataclass
class Tank:
    fuel: int

def charge(t: Tank, d: int, a: bool, hook: 'Rule') -> int:
    """
WRITE = "t.fuel = max(0, t.fuel - d)\nreturn t.fuel"


def sample(body):
    return dict(id="r1", source=HEAD + body.replace("\n", "\n    ") + "\n",
                path="calc.py", entry="charge", assertions_enabled=True,
                params={"a": False, "d": 1}, before={"t.fuel": 10})


def snapshot(body):
    return collector._build_group(collector._group_key(sample(body)))["snapshot"]


def claims(snap, pred):
    return [c for c in snap["claims"] if c["predicate"] == pred]


class ReviewTests(unittest.TestCase):
    def test_nonvacuous_bounds(self):
        def parse(text):
            def resolve(name):
                return C.term_ref({"id": name, "name": name,
                                   "type": "bool" if name == "a" else "int"}, name)
            return C.parse_condition_text(text, resolve)

        goal = parse("d >= 0")
        for p in ("not a", "d==0 and d!=0", "0>1 and d>=0",
                  "d>=0 and x<0 and x>=0", "d>=0 and a and not a",
                  "d>=0 and a>1", "d>=0 and d<=1 and d!=0 and d!=1"):
            self.assertFalse(C.condition_entails(parse(p), goal), p)
        for p in ("not a and d>=0", "d > -1", "-d <= 0", "not (d <= -1)",
                  "d >= -1 and d != -1"):
            self.assertTrue(C.condition_entails(parse(p), goal), p)

    def test_negated_boolean_precondition_keeps_the_claim(self):
        s = snapshot('"""@pre not a"""\n' + WRITE)
        self.assertEqual(len(claims(s, "strict_decrease")), 1)
        self.assertEqual(len(claims(s, "non_increasing")), 1)

    def test_successful_assert_guards_follow_the_exit(self):
        s = snapshot("assert a\n" + WRITE)
        self.assertEqual(validate_snapshot_conditions(s), [])
        c, = claims(s, "entry_exit_non_increasing")
        self.assertEqual(c["structured_condition"]["path_models"][0]["guards"], ["a"])

    def test_unsupported_contract_never_disappears(self):
        prefix = '"""@pre abs(d) > 10"""\n'
        row = sample(prefix + WRITE)
        s = snapshot(prefix + WRITE)
        c, = claims(s, "non_increasing")
        detail = collector._evaluate_claim(c, s, row)
        self.assertIsNone(detail["value"])
        self.assertEqual(c["structured_condition"]["path_assumptions"][0]["condition"]["node"],
                         "opaque")

    def test_chained_contract_is_typed_conjunction_not_opaque(self):
        prefix = '"""@pre -10 < d < 0"""\n'
        s = snapshot(prefix + WRITE)
        c, = claims(s, "non_increasing")
        cond = c["structured_condition"]["path_assumptions"][0]["condition"]
        self.assertEqual(cond["node"], "and")
        self.assertEqual([a["node"] for a in cond["args"]], ["compare", "compare"])
        self.assertTrue(cond["args"][0]["right"]["binding"]["name"] == "d")
        self.assertTrue(cond["args"][1]["left"]["binding"]["name"] == "d")
        ok = collector._evaluate_claim(c, s, sample(prefix + WRITE, ))
        # default d=1 violates the chain; use a concrete satisfying parameter.
        row = sample(prefix + WRITE); row["params"]["d"] = -1
        ok = collector._evaluate_claim(c, s, row)
        self.assertEqual((ok["value"], ok["feasible_paths"]), (False, 1))
        invalid = collector._evaluate_claim(c, s, sample(prefix + WRITE))
        self.assertIsNone(invalid["value"])
        self.assertEqual(invalid["error"], "no_feasible_typed_path")
        # A chain with any unsupported/call operand stays opaque as a whole.
        unsupported = '"""@pre -10 < abs(d) < 0"""\n'
        su = snapshot(unsupported + WRITE)
        cu, = claims(su, "non_increasing")
        self.assertEqual(cu["structured_condition"]["path_assumptions"][0]["condition"]["node"],
                         "opaque")
        self.assertIsNone(collector._evaluate_claim(cu, su, row)["value"])

    def test_mixed_comparison_bases_do_not_inherit_the_first_arm(self):
        for effect in ["hook(d)", "t.fuel = 1"]:
            for x, y in [(effect, "v = 1"), ("v = 1", effect)]:
                s = snapshot(f"old=t.fuel\nif a:\n    {x}\nelse:\n    {y}\n"
                             "t.fuel=max(0,old-d)\nreturn t.fuel")
                self.assertTrue(any(o.get("f02_withheld") for o in s["operations"]))
                for pred in ("strict_decrease", "non_increasing"):
                    self.assertFalse(claims(s, pred), (x, y))

    def test_sibling_write_never_intervenes_in_a_clean_branch(self):
        s = snapshot("if a:\n    n=max(0,t.fuel-d)\nelse:\n    n=max(0,t.fuel-d)\n"
                     "t.fuel=n\nreturn n")
        c, = claims(s, "strict_decrease")
        self.assertEqual(c["scope"]["comparison_basis"], "pre_store_value")
        self.assertEqual(len(c["structured_condition"]["path_models"]), 2)

    def test_symbolic_requirement_requires_real_support(self):
        s = snapshot('"""@pre d >= 0"""\n' + WRITE)
        c, = claims(s, "non_increasing")
        sc = c["structured_condition"]
        req = sc["requirements"][1]
        self.assertTrue(req["covered_by"])
        req["covered_by"] = []
        sc["premises_used"] = []
        self.assertIn("omitted_requirement_without_premise:1", validate_claim_conditions(c, s))

    def test_collector_does_not_apply_entry_value_to_an_overwritten_field(self):
        rows = [sample(WRITE), sample("t.fuel=0\n" + WRITE), sample("t.fuel=-1\n" + WRITE)]
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp) / "cases.jsonl"
            p.write_text("".join(json.dumps(dict(r, id=str(i)))+"\n"
                                 for i, r in enumerate(rows)), encoding="utf-8")
            answers, evidence = collector.collect(p)
            self.assertIs(answers[0]["non_increasing"], True)
            self.assertIs(answers[0]["strict_decrease"], True)
            # Explicit write providers resolve the actual pre-write value 0/-1
            # instead of reusing the entry value 10 (and without max evaluation).
            self.assertIs(answers[1]["non_increasing"], True)
            self.assertIs(answers[1]["strict_decrease"], False)
            self.assertIs(answers[2]["non_increasing"], False)
            self.assertIs(answers[2]["strict_decrease"], False)
            providers = [row["predicates"]["non_increasing"]["paths"][0]["binding_values"]
                         for row in evidence["row_evaluations"][1:]]
            for values, expected in zip(providers, (0, -1)):
                field_meta = next(v["provider"] for v in values.values()
                                  if v["provider"].get("kind") == "write")
                self.assertEqual(field_meta["kind"], "write")
                self.assertTrue(field_meta["provider_event_id"].startswith("fieldevent:"))
                self.assertTrue(field_meta["value_term"]["node"] == "const")
                self.assertEqual(field_meta["value_term"]["value"], expected)

    def test_validation_replays_the_input_including_ids_and_nulls(self):
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp) / "cases.jsonl"
            p.write_text(json.dumps(sample(WRITE))+"\n", encoding="utf-8")
            _, evidence = collector.collect(p)
            self.assertEqual(collector.verify_input_evidence(evidence, p), [])
            for mutation in ["id", "predicates", "params"]:
                changed = copy.deepcopy(evidence)
                changed["row_evaluations"][0][mutation] = "wrong" if mutation == "id" else {}
                self.assertTrue(collector.verify_input_evidence(changed, p), mutation)
            p.write_text(json.dumps(dict(sample(WRITE), id="different"))+"\n", encoding="utf-8")
            self.assertEqual(collector.verify_input_evidence(evidence,p), ["input_digest_mismatch"])
