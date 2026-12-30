"""R3 review: one request-wide 131072-byte evidence budget (ca-evidence-1).

The budget is measured as the compact-JSON byte difference between evidence=on
and evidence=off for the whole response, including each ``,"evidence":`` key.
It is shared across every row/operation of one request, never reset per subject,
and never changes ids, order, coordinates or pagination.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from codeatlas.store import Store

LIMIT = 131072


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf8")


def size(value):
    return len(compact(value))


def operations(response):
    return [op for row in response["rows"] for op in row["operations"]]


def make_twenty(root):
    files = {}
    for i in range(20):
        files[f"k{i}.js"] = (
            f"class Mod{i} {{ hp=0; tick(d){{ if (d>0){{\n"
            + ("this.hp = d + 1;\n" * 12)
            + "} } }"
        )
    for rel, text in files.items():
        (root / rel).write_text(text, encoding="utf8")


class BudgetTests(unittest.TestCase):
    def _store(self, files):
        td = tempfile.TemporaryDirectory(prefix="backend-r3-")
        self.addCleanup(td.cleanup)
        root = Path(td.name) / "src"
        root.mkdir()
        make_twenty(root) if files == "twenty" else None
        if isinstance(files, dict):
            for rel, text in files.items():
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text, encoding="utf8")
        store = Store(root / "data" / "db.sqlite3", root)
        store.publish_workspace()
        return Store(root / "data" / "db.sqlite3", root, read_only=True)

    def test_twenty_same_named_functions_260_operations_share_one_budget(self):
        ro = self._store("twenty")
        plain = ro.query_indexed("trace", "tick", limit=20)
        with_ev = ro.query_indexed("trace", "tick", limit=20, evidence=True)
        base_ops = operations(plain)
        ev_ops = operations(with_ev)
        self.assertEqual(len(with_ev["rows"]), 20)
        self.assertEqual(len(base_ops), 260)
        self.assertEqual(len(ev_ops), 260)
        self.assertEqual([o["id"] for o in base_ops], [o["id"] for o in ev_ops])
        coords = lambda ops: [(o["kind"], o.get("path"), o["line"], o["col"]) for o in ops]
        self.assertEqual(coords(base_ops), coords(ev_ops))
        diff = size(with_ev) - size(plain)
        self.assertLessEqual(diff, LIMIT)
        evidence_total = sum(size(o["evidence"]) for o in ev_ops if "evidence" in o)
        self.assertLessEqual(evidence_total, LIMIT)
        # Every operation carries either full evidence or an explicit marker;
        # the exact compact JSON difference includes the per-operation key.
        self.assertTrue(all("evidence" in o for o in ev_ops))
        self.assertEqual(diff, sum(12 + size(o["evidence"]) for o in ev_ops))
        omitted = [o for o in ev_ops if o["evidence"].get("omitted")]
        self.assertTrue(omitted)
        for op in omitted:
            ev = op["evidence"]
            self.assertEqual(ev["version"], "ca-evidence-1")
            self.assertIs(ev["more"], True)
            self.assertEqual(ev["reason"], "evidence_budget")
            self.assertIn("evidence_budget", ev["gaps"])
            self.assertEqual(ev["continue"], {"op": "inspect", "id": op["id"]})
            self.assertEqual((ev["site"]["line"], ev["site"]["col"]), (op["line"], op["col"]))
            self.assertEqual(ev["site"]["path"], op["path"])
        full = [o for o in ev_ops if not o["evidence"].get("omitted")]
        self.assertTrue(full)
        # inspect of an omitted operation is still available and complete.
        target = omitted[0]
        inspected = ro.query_indexed("inspect", target["id"], evidence=True)["rows"][0]
        self.assertNotIn("omitted", inspected["evidence"])
        self.assertEqual(inspected["evidence"]["site"]["line"], target["line"])
        self.assertEqual(inspected["evidence"]["site"]["col"], target["col"])
        self.assertEqual(inspected["evidence"]["version"], "ca-evidence-1")
        # inspect of a full operation reproduces the trace evidence exactly.
        same = ro.query_indexed("inspect", full[0]["id"], evidence=True)["rows"][0]
        self.assertEqual(same["evidence"], full[0]["evidence"])
        # Default evidence=False keeps the exact original key set.
        default = ro.query_indexed("trace", "tick", limit=20)
        self.assertEqual(compact(default), compact(plain))
        self.assertTrue(all("evidence" not in o for o in operations(default)))
        base_keys = {frozenset(o) for o in operations(plain)}
        self.assertEqual({frozenset(o) for o in operations(ro.query_indexed(
            "trace", "tick", limit=20, evidence=False))}, base_keys)

    def test_small_page_keeps_full_evidence_and_budget_is_per_request(self):
        ro = self._store("twenty")
        small = ro.query_indexed("trace", "tick", limit=2, evidence=True)
        self.assertEqual(len(operations(small)), 4)
        self.assertTrue(all("evidence" in o and not o["evidence"].get("omitted")
                            for o in operations(small)))
        plain = ro.query_indexed("trace", "tick", limit=2)
        self.assertLessEqual(size(small) - size(plain), LIMIT)
        # Two identical requests each get the full request budget: a second
        # request must not inherit the first one's remaining balance.
        first = ro.query_indexed("trace", "tick", limit=20, evidence=True)
        second = ro.query_indexed("trace", "tick", limit=20, evidence=True)
        diff = size(first) - size(ro.query_indexed("trace", "tick", limit=20))
        self.assertLessEqual(diff, LIMIT)
        self.assertEqual(compact(first), compact(second))
        # Repeating with a different page size is also bounded and ordered.
        eight = ro.query_indexed("trace", "tick", limit=8, evidence=True)
        eight_plain = ro.query_indexed("trace", "tick", limit=8)
        self.assertEqual(len(operations(eight)), 64)
        self.assertEqual([o["id"] for o in operations(eight)],
                         [o["id"] for o in operations(ro.query_indexed("trace", "tick", limit=8))])
        self.assertLessEqual(size(eight) - size(eight_plain), LIMIT)
        self.assertEqual(size(eight) - size(eight_plain),
                         sum(12 + size(o["evidence"]) for o in operations(eight)
                             if "evidence" in o))

    def test_utf8_chinese_evidence_is_counted_in_bytes(self):
        lines = []
        for i in range(6):
            lines.append(f"this.f{i} = \"中文证据数据{i}测试\";")
        src = "class Han {\n  run() {\n    " + "\n    ".join(lines) + "\n  }\n}\n"
        ro = self._store({"han.js": src})
        plain = ro.query_indexed("trace", "Han.run", limit=100)
        with_ev = ro.query_indexed("trace", "Han.run", limit=100, evidence=True)
        ops = operations(with_ev)
        self.assertEqual(len(ops), len(operations(plain)))
        self.assertEqual(len(ops), 6)
        self.assertTrue(any("中文" in json.dumps(o["evidence"], ensure_ascii=False)
                            for o in ops))
        diff = size(with_ev) - size(plain)
        self.assertLessEqual(diff, LIMIT)
        self.assertEqual(diff, sum(12 + size(o["evidence"]) for o in ops))
        # UTF-8 encoding matters: the Chinese payload is larger than its text.
        character_count = sum(
            12 + len(json.dumps(o["evidence"], ensure_ascii=False,
                                separators=(",", ":"))) for o in ops)
        self.assertGreater(diff, character_count)

    def test_budget_boundary_and_overflow_markers(self):
        # One function with many long Chinese value writes. The full evidence
        # sum crosses the 131072-byte boundary part-way through; just below the
        # boundary every operation must stay complete, at/above it the excess
        # must become explicit markers while the total stays inside budget.
        count = 140
        payload = "汉" * 400
        writes = "".join(f'    this.f{i} = "{payload}{i}";\n' for i in range(count))
        src = "class Big {\n  run() {\n" + writes + "  }\n}\n"
        ro = self._store({"big.js": src})
        plain = ro.query_indexed("trace", "Big.run", limit=100)
        all_ops = operations(plain)
        self.assertEqual(len(all_ops), 100)
        # Measure each operation's full evidence size through single-op inspect.
        full_sizes = []
        crossing = None
        for idx, op in enumerate(all_ops, 1):
            ev = ro.query_indexed("inspect", op["id"], evidence=True)["rows"][0]["evidence"]
            self.assertNotIn("omitted", ev)
            full_sizes.append(size(ev))
            if crossing is None and 12 * idx + sum(full_sizes) > LIMIT:
                crossing = idx
        self.assertIsNotNone(crossing, "workload did not cross the budget boundary")
        under = crossing - 1
        self.assertGreater(under, 0)
        under_response = ro.query_indexed("trace", "Big.run", limit=under, evidence=True)
        under_plain = ro.query_indexed("trace", "Big.run", limit=under)
        under_ops = operations(under_response)
        self.assertEqual(len(under_ops), under)
        self.assertTrue(all("evidence" in o and not o["evidence"].get("omitted")
                            for o in under_ops))
        under_diff = size(under_response) - size(under_plain)
        self.assertLessEqual(under_diff, LIMIT)
        self.assertEqual(under_diff, 12 * under + sum(full_sizes[:under]))
        over_response = ro.query_indexed("trace", "Big.run", limit=crossing, evidence=True)
        over_plain = ro.query_indexed("trace", "Big.run", limit=crossing)
        over_ops = operations(over_response)
        self.assertEqual(len(over_ops), crossing)
        self.assertTrue(all("evidence" in o for o in over_ops))
        self.assertTrue(any(o["evidence"].get("omitted") for o in over_ops))
        over_diff = size(over_response) - size(over_plain)
        self.assertLessEqual(over_diff, LIMIT)
        self.assertEqual(over_diff, sum(12 + size(o["evidence"]) for o in over_ops))
        # Overflow page: all 100 operations still returned in original order.
        overflow = ro.query_indexed("trace", "Big.run", limit=100, evidence=True)
        overflow_plain = ro.query_indexed("trace", "Big.run", limit=100)
        overflow_ops = operations(overflow)
        self.assertEqual([o["id"] for o in overflow_ops], [o["id"] for o in all_ops])
        self.assertEqual(overflow["page"], overflow_plain["page"])
        self.assertEqual(overflow["rows"][0]["more_operations"], True)
        self.assertEqual(overflow_plain["rows"][0]["more_operations"], True)
        self.assertLessEqual(size(overflow) - size(overflow_plain), LIMIT)


if __name__ == "__main__":
    unittest.main()
