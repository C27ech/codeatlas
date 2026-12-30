"""Independent R3 controls. All database restores and faults use temporary files."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
import zlib

from codeatlas import local_flow
from codeatlas.pipeline import build_snapshot
from codeatlas.store import Store
from scripts import backend_r3_a, backend_r3_strict


class ReviewTests(unittest.TestCase):
    def publish(self, files, full=False):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name) / "src"
        root.mkdir()
        for name, text in files.items():
            (root / name).write_bytes(text.encode())
        db = Path(temp.name) / "index.sqlite"
        store = Store(db, root)
        if full:
            store.save_snapshot(build_snapshot(root, snapshot_id="s", seq=1))
        else:
            store.publish_workspace(snapshot_id="s")
        return Store(db, root, read_only=True)

    def trace(self, store, target):
        result = store.query_indexed("trace", target, snapshot_id="s", evidence=True)
        row, = result["rows"]
        self.assertFalse(row["more_operations"])
        return row["operations"]

    def test_control_differences_reach_function_and_container_compare(self):
        left = """function Run(x){while(x<8){Save(x);}}
function Each(xs){for(const k of xs) Consume(k);}
function Select(x){switch(x){case 1:Save(x);break;default:Skip(x);}}
function Nested(x){switch(x){case x?1:2:Save(x);}}
function Limit(x){while(x<8){Save(x);}}
function Same(x){while(x<8){Save(x);}}
function Empty(){for(;;){break;}}"""
        right = (left.replace("while(x<8){Save(x);}", "do{Save(x);}while(x<8);", 1)
                 .replace(" of xs", " in xs").replace("case 1", "case 5")
                 .replace("x?1:2", "x?1:3").replace("Limit(x){while(x<8", "Limit(x){while(x<9"))
        for full in (False, True):
            with self.subTest(full=full):
                store = self.publish({"a.js": left, "b.js": right}, full)
                def compare(a, b):
                    return store.query_indexed("compare", a, peer_target=b, snapshot_id="s")["rows"][0]
                result = compare("a.js", "b.js")
                pairs = {p["name"]: p for p in result["paired_functions"]}
                self.assertEqual({n for n, p in pairs.items() if p["has_differences"]},
                                 {"Run", "Each", "Select", "Nested", "Limit"})
                for name in ("Run", "Each"):
                    d = compare("a.js::" + name, "b.js::" + name)
                    for side in ("left_only", "right_only"):
                        self.assertEqual([o["kind"] for o in d[side]], ["branch"])
                for name, values in (("Select", ("1", "5")), ("Nested", ("2", "3")), ("Limit", ("8", "9"))):
                    d = compare("a.js::" + name, "b.js::" + name)
                    branch, = [r for r in d["shared"]
                               if r["kind"] == "branch" and r["slot_differences"]]
                    change, = branch["slot_differences"]
                    self.assertEqual((change["left"], change["right"]), values)

    def test_empty_js_for_has_no_punctuation_as_condition(self):
        js = "function Empty(){for(;;){break;}}"
        for full in (False, True):
            op, = self.trace(self.publish({"a.js": js}, full), "Empty")
            control = op["evidence"]["control"]
            self.assertEqual(control["test"], "")
            self.assertTrue(control["condition_absent"])
            self.assertFalse(control.get("zero_iterations"))
            self.assertEqual(set(control["regions"]), {"body"})

    def test_every_for_expression_is_inside_its_phase(self):
        cs = ("class E{ void F(){/*汉*/for(Init(1, 2), More(); Test(); "
              "Step(),\n Tick()){Work();}} }")
        def verify(regions):
            for phase, text in (("init", "Init(1, 2), More()"), ("condition", "Test()"),
                                ("update", "Step(),\n Tick()")):
                begin, end = regions[phase][4:]
                self.assertEqual(cs.encode()[begin:end].decode(), text)
        for full in (False, True):
            ops = self.trace(self.publish({"a.cs": cs}, full), "F")
            self.assertEqual(sum(o["kind"] == "call" for o in ops), 6)
            branch, = [o for o in ops if o["kind"] == "branch"]
            verify(branch["evidence"]["control"]["regions"])
        truth = backend_r3_a.strict_csharp_truth(cs)
        verify(truth["branches"][0]["regions"])
        self.assertEqual([(c["callee_name"], c["phase"]) for c in truth["calls"]],
                         [("Init", "for_init"), ("More", "for_init"), ("Test", "for_condition"),
                          ("Step", "for_update"), ("Tick", "for_update"), ("Work", "for_body")])
        verify(backend_r3_strict.strict_csharp_branches(cs)[0]["control"]["regions"])

    def test_in_place_restore_does_not_reuse_stale_flow(self):
        local_flow.clear_cache()
        self.addCleanup(local_flow.clear_cache)
        def make(n):
            return self.publish({"a.js": "//" + "z"*256 + "\nfunction F(){let x=%d; Use(x);}" % n})
        a, b = make(13), make(92)
        def check(reader, n):
            op, = self.trace(reader, "F")
            row, = reader.query_indexed("inspect", op["id"], snapshot_id="s", evidence=True)["rows"]
            self.assertIn("x=%d" % n, row["source_line"])
            for observed in (row, op):
                self.assertEqual(observed["evidence"]["inputs"][0]["origin"]["text"], str(n))
        check(a, 13)
        self.assertGreater(local_flow.cache_stats()["entries"], 0)
        inode = a.path.stat().st_ino
        with closing(sqlite3.connect(b.path)) as src, closing(sqlite3.connect(a.path)) as dst:
            src.backup(dst)
        self.assertEqual(a.path.stat().st_ino, inode)
        restored = Store(a.path, a.root, read_only=True)
        check(restored, 92)
        local_flow.clear_cache()
        check(restored, 92)

    def test_inconsistent_block_directory_cannot_report_complete(self):
        src = "/*" + "a" * (1 << 20) + "*/\r\n//OnlyHere\n"
        store = self.publish({"a.js": src})
        def search():
            return store.search_indexed_text("OnlyHere", snapshot_id="s")
        self.assertEqual([h["line"] for h in search()["hits"]], [2])
        with closing(sqlite3.connect(store.path)) as db:
            part, payload = db.execute("SELECT part,meta FROM ca_source_meta").fetchone()
            original = json.loads(zlib.decompress(payload))
            starts = original["starts"]
            cases = [
                {"starts": starts[:-1]}, {"total_lines": 0}, {"total_lines": 1},
                {"total_bytes": 1 << 20}, {"starts": [1] + starts[1:]},
                {"starts": [0, starts[1] + 1] + starts[2:]},
            ]
            for mutation in cases:
                with self.subTest(mutation=mutation):
                    changed = zlib.compress(json.dumps({**original, **mutation}).encode())
                    db.execute("UPDATE ca_source_meta SET meta=? WHERE part=?", (changed, part))
                    db.commit()
                    with self.assertRaisesRegex(ValueError, "source"):
                        search()
            db.execute("UPDATE ca_source_meta SET meta=? WHERE part=?", (payload, part))
            db.execute("UPDATE ca_source_block SET start_byte=start_byte+1 WHERE part=? AND block=1", (part,))
            db.commit()
            with self.assertRaisesRegex(ValueError, "source block range"):
                search()
