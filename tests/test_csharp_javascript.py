"""End-to-end syntax support, with adversarial bindings and exact positions."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from codeatlas.engine import AnalysisInputError, analyze_entry, analyze_program
from codeatlas.frontends import parse_source
from codeatlas.inventory import build_inventory
from codeatlas.pipeline import build_snapshot, load_project_inputs
from codeatlas.search import search_snapshot
from codeatlas.store import Store

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "languages"


def ops(snapshot, kind):
    return [op for op in snapshot["operations"] if op["kind"] == kind]


class Frontends(unittest.TestCase):
    def test_common_expression_tree_does_not_license_integer_proof(self):
        programs = [
            parse_source("namespace N; class C { int F(int x, int y) => x - y * 2; }", "a.cs"),
            parse_source("export const f = (x,y) => x - y * 2;", "a.mjs"),
        ]
        for program in programs:
            key, fn = next(iter(program.functions.items()))
            stmt, = fn.body
            self.assertEqual((stmt.tag, stmt.value.tag, stmt.value.op), ("return", "binop", "-"))
            self.assertEqual(stmt.value.args[1].op, "*")
            self.assertEqual(stmt.value.args[1].args[1].value, 2)
            report = analyze_entry(program, key)
            self.assertEqual(report["status"], "unknown")
            self.assertIsNone(report["result"])
            self.assertIsNone(report["poly_signature"])
            with self.assertRaises(AnalysisInputError):
                analyze_entry(program, key, bindings={"x": "f"})

    def test_ir_control_flow_and_field_target(self):
        for path, text in [("f.cs", "class A { int x; void F(int d){ if(d>0) this.x -= d; } }"),
                           ("f.js", "class A { F(d){ if(d>0) this.x -= d; } }")]:
            p = parse_source(text, path)
            branch, = p.functions["A.F"].body
            self.assertEqual((branch.tag, branch.test.tag, branch.test.op), ("if", "compare", ">"))
            assign, = branch.body
            self.assertEqual((assign.tag, assign.target.base, assign.target.field), ("augassign", "this", "x"))

    def test_utf8_offsets_guards_same_line_and_comments(self):
        for filename, text in [
            ("a.js", 'function f(条件) { /* fake() */ if (条件) { 实际(1); 实际(2); } else log("实际(3)"); }'),
            ("b.cs", 'class A { void F(bool 条件) { /* fake() */ if (条件) { 实际(1); 实际(2); } else Log("实际(3)"); } }'),
        ]:
            report, = analyze_program(parse_source(text, filename)).values()
            calls = report["calls"]
            self.assertEqual(len(calls), 3)
            self.assertEqual(len({c["op_key"] for c in calls}), 3)
            self.assertEqual(len({c["col"] for c in calls}), 3)
            self.assertTrue(calls[2]["guards"][0].startswith("!"))
            for i, c in enumerate(calls[:2], 1):
                start, end = c["span"]["start_offset"], c["span"]["end_offset"]
                self.assertEqual(text.encode()[start:end].decode(), f"实际({i})")
                self.assertEqual(start + 1, c["col"])
                self.assertIn("条件", c["guards"][0])

    def test_accessors_constructor_and_shadowed_field(self):
        p = parse_source("""namespace Game {
        class Hero {
            int hp;
            public int Health { get => hp; set { hp = value; } }
            Hero(int hp) { this.hp = hp; }
            int Add(int d){ hp++; hp += d; return hp; }
            int Local() { int hp = 1; return hp; }
        }}""", "Hero.cs")
        r = analyze_program(p)
        self.assertEqual(len(r["Game.Hero.get_Health"]["reads"]), 1)
        self.assertEqual(len(r["Game.Hero.set_Health"]["writes"]), 1)
        self.assertEqual(len(r["Game.Hero.Hero"]["writes"]), 1)
        self.assertFalse(r["Game.Hero.Hero"]["reads"])
        self.assertFalse(r["Game.Hero.Local"]["reads"])
        self.assertEqual(len(r["Game.Hero.Add"]["reads"]), 3)
        self.assertEqual(len(r["Game.Hero.Add"]["writes"]), 2)

    def test_jsx_nested_callback_and_async(self):
        p = parse_source("""export async function Screen(items) {
            await setup();
            return <main>{items.map(x => render(x))}</main>
        }""", "a.jsx")
        results = analyze_program(p)
        outer = results.pop("Screen")
        self.assertEqual([c["callee_expr"] for c in outer["calls"]], ["setup", "items.map"])
        inner, = results.values()
        self.assertEqual([c["callee_expr"] for c in inner["calls"]], ["render"])

    def test_cli(self):
        cmd = [sys.executable, "-m", "codeatlas", "analyze", str(EXAMPLE / "Player.cs"),
               "--entry", "Hit", "--json"]
        result = subprocess.run(cmd, cwd=ROOT, check=True, capture_output=True, text=True)
        report, = json.loads(result.stdout)
        self.assertEqual(report["name"], "Demo.Player.Hit")
        self.assertEqual(report["calls"][0]["line"], 10)


class Workspace(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def write(self, path, text):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf8")

    def test_inventory_config_and_batch(self):
        for name in ("a.JS", "b.mjs", "c.cjs", "d.jsx", "e.cs"):
            self.write(name, "")
        self.write("node_modules/ignore/index.js", "f()")
        self.write("package.json", '{"version":"1.0.0"}')
        self.write("package-lock.json", '{"version":"1.0.0"}')
        self.assertEqual(build_inventory(self.root)["selected_paths"],
                         ["a.JS", "b.mjs", "c.cjs", "d.jsx", "e.cs"])
        self.assertEqual(len(load_project_inputs(self.root).source_programs), 5)
        self.assertEqual(build_snapshot(self.root, batch_limit=2)["stats"]["files"], 2)
        self.write("codeatlas.config.json", json.dumps({"sources": [
            {"path": "e.cs", "language": "C#"}, {"path": "d.jsx", "language": "JS"}]}))
        self.assertEqual(build_snapshot(self.root)["stats"]["languages"], ["csharp", "javascript"])

    def test_mixed_project_and_search_after_sqlite_reopen(self):
        snapshot = build_snapshot(EXAMPLE)
        self.assertFalse(snapshot["diagnostics"])
        self.assertFalse(snapshot["claims"])
        self.assertEqual(len(ops(snapshot, "call")), 2)
        self.assertEqual(len(ops(snapshot, "branch")), 4)
        self.assertEqual(len(ops(snapshot, "write")), 2)
        self.assertEqual(len(ops(snapshot, "read")), 2)
        db = self.root / "atlas.sqlite3"
        Store(db, self.root).save_snapshot(snapshot)
        s = Store(db, self.root).get_snapshot_raw()
        for lang, alias, path, target in [
            ("csharp", "C#", "Player.cs", "fn:Rules.cs:Demo.Rules.Remaining"),
            ("javascript", "js", "player.js", "fn:rules.mjs:remaining"),
        ]:
            self.assertTrue(s["preprocess"]["capabilities"][lang]["executed"])
            calls = s["preprocess"]["impact_base"][target]["reverse_callers"]
            self.assertEqual(len(calls), 1)
            for query in ("哪里调用了 remaining？", "哪里读取了 health？", "哪里写入了 health？"):
                hit, = search_snapshot(s, query, filters={"language": alias})["results"]
                self.assertEqual(hit["strength"], "candidate")
                self.assertEqual(hit["location"]["path"], path)
                self.assertTrue(hit["condition"])
                if "调用" in query:
                    self.assertIn(hit["operation_id"], calls)
                    self.assertIn("未验证", hit["behavior"])
        self.assertFalse(search_snapshot(s, "正常返回恒为零")["results"])

    def test_search_alias_receiver_and_fully_qualified_name(self):
        s = build_snapshot(EXAMPLE)
        for term, path, definition in [
            ("afterHit", "player.js", "rules.mjs::remaining"),
            ("Rules.Remaining", "Player.cs", "Rules.cs::Demo.Rules.Remaining"),
            ("Demo.Rules.Remaining", "Player.cs", "Rules.cs::Demo.Rules.Remaining"),
        ]:
            hit, = search_snapshot(s, f"哪里调用了 {term}？")["results"]
            self.assertEqual(hit["location"]["path"], path)
            self.assertIn(definition, hit["behavior"])
            self.assertEqual(hit["strength"], "candidate")

    def test_overloads_namespace_and_typed_receiver(self):
        self.write("A.cs", """namespace Game;
          class A {public int Hp {get;set;} public int F(int n)=>n; public int F(string s)=>0;}""")
        self.write("Other.cs", "namespace Other; class A {int F(int n)=>0;}")
        self.write("B.cs", "using Game; class B { void Run(A a){a.Hp += a.F(3);} }")
        s = build_snapshot(self.root)
        call, = ops(s, "call")
        self.assertEqual(call["target_closure"], "open")
        self.assertIsNone(call["callee_entity"])
        self.assertEqual(len({t["entity_id"] for t in call["targets"]}), 2)
        self.assertTrue(all(t["entity_id"].startswith("fn:A.cs:Game.A.F") for t in call["targets"]))
        self.assertEqual(ops(s, "write")[0]["field_entity"], "field:A.cs:Game.A.Hp")
        self.assertFalse(any(r["type"] == "CALLS" for r in s["relations"]))

    def test_shadowed_and_unknown_receiver_do_not_link_to_namesake(self):
        self.write("a.js", """function run() {}
          function caller(run, obj) { run(); obj.run(); }""")
        self.write("b.js", "function run() {}")
        s = build_snapshot(self.root)
        self.assertEqual(len(ops(s, "call")), 2)
        self.assertFalse(any(op["targets"] for op in ops(s, "call")))
        self.assertFalse(s["preprocess"]["impact_base"]["fn:a.js:run"]["reverse_callers"])
        for hit in search_snapshot(s, "哪里调用了 run？")["results"]:
            self.assertIn("待确认", hit["behavior"])

    def test_untyped_property_stays_searchable_without_declaring_a_type(self):
        self.write("a.js", "function reduce(p,d){p.hp -= d; return p.hp;}")
        s = build_snapshot(self.root)
        self.assertEqual(s["stats"]["fields"], 0)
        self.assertEqual(search_snapshot(s, "谁读取了 hp？")["total"], 2)
        hit, = search_snapshot(s, "哪里写入了 hp？")["results"]
        self.assertIsNone(hit.get("field_id"))
        self.assertIn("p.hp", hit["behavior"])
        self.assertEqual(hit["strength"], "candidate")

    def test_js_modules_and_missing_exports(self):
        self.write("math.mjs", "export default function sum(a,b){return a+b;} export const inc=x=>x+1;")
        self.write("sub/main.js", """import add, {hidden} from '../math.mjs';
            import * as m from '../math.mjs';
            function f(){ hidden(); return add(1,m.inc(2)); }""")
        self.write("lib.cjs", "function twice(x){return 2*x;} module.exports={twice};")
        self.write("index.cjs", "const {twice:mul}=require('./lib'); function use(x){return mul(x);}")
        s = build_snapshot(self.root)
        targets = {op["callee_expr"]: [t["entity_id"] for t in op["targets"]] for op in ops(s, "call")}
        self.assertEqual(targets["hidden"], [])
        self.assertEqual(targets["add"], ["fn:math.mjs:sum"])
        self.assertEqual(targets["m.inc"], ["fn:math.mjs:inc"])
        self.assertEqual(targets["mul"], ["fn:lib.cjs:twice"])

    def test_imported_class_constructor_members_and_dynamic_keys(self):
        self.write("p.js", """export class Player {
            constructor() { this["hp"] = 10; }
            step(key) { this.hp--; this[key] = 2; }
        }""")
        self.write("main.js", """import {Player as P} from "./p.js";
            function run(){const p = new P(); p.step(); return p.hp;}""")
        s = build_snapshot(self.root)
        targets = [t["entity_id"] for o in ops(s, "call") for t in o["targets"]]
        self.assertEqual(targets, ["fn:p.js:Player.constructor", "fn:p.js:Player.step"])
        field, = [e for e in s["entities"] if e["kind"] == "field"]
        self.assertTrue(field["inferred"])
        self.assertEqual((field["name"], field["read_count"], field["write_count"]), ("hp", 2, 2))
        declaration, = [r for r in s["relations"] if r["type"] == "DECLARES" and r["target"] == field["id"]]
        self.assertEqual(declaration["certainty"], "candidate")

    def test_csharp_null_conditional_and_javascript_nested_this(self):
        self.write("p.cs", "class A { int n; void F(A a){ a?.F(a); var r=a?.n; } }")
        self.write("q.js", """class Item { count = 0; run() {
            function different() { this.count++; }
            const same = () => this.count++;
        }}""")
        s = build_snapshot(self.root)
        call, = ops(s, "call")
        self.assertEqual(call["targets"][0]["entity_id"], "fn:p.cs:A.F")
        reads = {o["function"]: o["field_entity"] for o in ops(s, "read")}
        self.assertEqual(reads["A.F"], "field:p.cs:A.n")
        self.assertIsNone(reads["Item.run.different"])
        self.assertEqual(reads["Item.run.same"], "field:q.js:Item.count")

    def test_incremental_drops_old_export_and_matches_clean_build(self):
        self.write("lib.js", "export function f(){return 1;}")
        self.write("main.js", "import {f} from './lib.js'; function g(){return f();}")
        cache = {}
        before = build_snapshot(self.root, analysis_cache=cache)
        self.assertTrue(ops(before, "call")[0]["targets"])
        same = build_snapshot(self.root, mode="incremental", analysis_cache=cache)
        self.assertEqual(same["rebuild"]["reused_functions"], 2)
        self.write("lib.js", "function f(){return 1;}")
        after = build_snapshot(self.root, mode="incremental", analysis_cache=cache)
        self.assertEqual(ops(after, "call")[0]["targets"], [])
        self.assertEqual(after["operations"], build_snapshot(self.root)["operations"])

    def test_parse_error_isolated_and_old_language_proof_unchanged(self):
        self.write("broken.js", "const x = 1;\nfunction fail( {")
        self.write("demo.py", "def twice(x:int) -> int:\n    return x+x\n")
        self.write("math.js", "function twice(x){return x+x;}")
        s = build_snapshot(self.root)
        self.assertTrue(any(d["path"] == "broken.js" and d["line"] == 2 for d in s["diagnostics"]))
        rows = {e["language"]: (e["status"], e["result"]) for e in s["entities"] if e["kind"] == "function"}
        self.assertEqual(rows, {"python": ("modeled", "(x * 2)"), "javascript": ("unknown", None)})
