"""Independent DS-CS / DS-JS syntax expansion tests.

Covers C# generic type/method calls, null-conditional member/call syntax,
property accessors and expression-bodied properties, argument-count overload
candidates; JavaScript object/array destructuring reads, optional chains,
ES module / top-level CommonJS alias mappings and preserved callback calls.
Every category includes a same-name local shadow positive/negative pair and
checks that a non-empty expression skeleton is available where supported.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from codeatlas.engine import analyze_program
from codeatlas.frontends import parse_source
from codeatlas.pipeline import build_snapshot
from codeatlas.skeleton import skeleton
from codeatlas.store import Store


def build(files: dict[str, str]):
    directory = tempfile.TemporaryDirectory(prefix="ds-cs-js-")
    root = Path(directory.name)
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf8")
    snapshot = build_snapshot(root)
    return directory, root, snapshot


def ops(snapshot, kind, function=None):
    return [o for o in snapshot["operations"]
            if o["kind"] == kind and (function is None or o["function"] == function)]


def ids(op):
    return [t["entity_id"] for t in op.get("targets") or []]


def nonempty(op):
    shape, _slots = skeleton(op)
    return bool(shape)


def key_of(entity_id):
    # fn:<path>:<function key>
    return entity_id.split(":", 2)[2]


class CSharpSyntaxExpansion(unittest.TestCase):
    def test_generic_type_and_method_calls_with_local_shadow_and_rename(self):
        source = """namespace Game;
class Foo<T> { public static void Bar<U>() {} }
class Other { public void Bar<U>() {} }
class RenamedBox<T> { public static void Take<U>() {} }
class Demo {
  void Positive(Foo<int> typed) {
    Foo<int>.Bar<string>();
    typed?.Bar<string>();
  }
  void Renamed(RenamedBox<int> box) { RenamedBox<int>.Take<string>(); }
  void Shadow(Other Foo) { Foo.Bar<string>(); Foo?.Bar<string>(); }
  void Unknown() { UnknownBox<int>.Bar<string>(); }
}
"""
        directory, _root, snap = build({"g.cs": source})
        self.addCleanup(directory.cleanup)
        calls = ops(snap, "call")
        by_expr = {o["callee_expr"]: o for o in calls}
        self.assertEqual(set(by_expr), {
            "Foo<int>.Bar<string>", "typed?.Bar<string>",
            "RenamedBox<int>.Take<string>", "Foo.Bar<string>", "Foo?.Bar<string>",
            "UnknownBox<int>.Bar<string>"})
        self.assertEqual(ids(by_expr["Foo<int>.Bar<string>"]), ["fn:g.cs:Game.Foo.Bar"])
        self.assertEqual(ids(by_expr["typed?.Bar<string>"]), ["fn:g.cs:Game.Foo.Bar"])
        self.assertEqual(ids(by_expr["RenamedBox<int>.Take<string>"]), ["fn:g.cs:Game.RenamedBox.Take"])
        # Local variable Foo has type Other: it shadows the generic type receiver.
        self.assertEqual(ids(by_expr["Foo.Bar<string>"]), ["fn:g.cs:Game.Other.Bar"])
        self.assertEqual(ids(by_expr["Foo?.Bar<string>"]), ["fn:g.cs:Game.Other.Bar"])
        self.assertEqual(ids(by_expr["UnknownBox<int>.Bar<string>"]), [])
        self.assertEqual(by_expr["UnknownBox<int>.Bar<string>"]["binding_basis"], "unresolved")
        self.assertTrue(all(o["binding_basis"] == "member_name" for o in calls
                            if o is not by_expr["UnknownBox<int>.Bar<string>"]))
        self.assertTrue(all(nonempty(o) for o in calls), [o["callee_expr"] for o in calls if not nonempty(o)])
        # Renamed generic forms have the same structural call shape apart from member name.
        a = skeleton(dict(kind="call", callee_expr="Foo<T>.Bar<U>", args=["x"]))[0]
        b = skeleton(dict(kind="call", callee_expr="Alpha<X>.Bar<Y>", args=["x"]))[0]
        self.assertTrue(a)
        self.assertEqual(a, b)

    def test_null_conditional_member_calls_this_argument_and_shadowing(self):
        source = """class Hero {
  int hp;
  public void Run() {}
  public void Run(int n) {}
  public int Read(Hero h) { int hp = 7; var x = h?.hp ?? hp; return x; }
  public void Call(Hero h) { h?.Run(); h?.Run(1); }
  public void ShadowLocal(Hero h) { int Run = 3; Run(); h?.Run(); }
}
class Other {
  int hp;
  public void Run() {}
  public void Run(int n) {}
  public int Read(Other h) { return h?.hp ?? 0; }
}
class Demo {
  void Shadow(Other h) { h?.Run(); h?.Run(1); }
}
"""
        directory, _root, snap = build({"n.cs": source})
        self.addCleanup(directory.cleanup)
        parsed = parse_source(source, "n.cs")

        hero_reads = ops(snap, "read", "Hero.Read")
        self.assertEqual([(o["display"], o["field_entity"]) for o in hero_reads],
                         [("h?.hp", "field:n.cs:Hero.hp")])
        other_reads = ops(snap, "read", "Other.Read")
        self.assertEqual([(o["display"], o["field_entity"]) for o in other_reads],
                         [("h?.hp", "field:n.cs:Other.hp")])

        hero_calls = ops(snap, "call", "Hero.Call")
        self.assertEqual([o["callee_expr"] for o in hero_calls], ["h?.Run", "h?.Run"])
        self.assertEqual([o["args"] for o in hero_calls], [[], ["1"]])
        for op in hero_calls:
            self.assertEqual(len(ids(op)), 1, op)
            arity = len(parsed.functions[key_of(ids(op)[0])].params)
            self.assertEqual(arity, len(op["args"]), (ids(op), op["args"]))
        self.assertEqual(ids(hero_calls[0]), ["fn:n.cs:Hero.Run"])
        self.assertEqual(len(ids(hero_calls[1])), 1)
        self.assertNotEqual(ids(hero_calls[0]), ids(hero_calls[1]))

        demo_calls = ops(snap, "call", "Demo.Shadow")
        self.assertEqual([o["args"] for o in demo_calls], [[], ["1"]])
        self.assertTrue(all("fn:n.cs:Other.Run" in ids(o) or any(i.startswith("fn:n.cs:Other.Run@") for i in ids(o))
                            for o in demo_calls))
        self.assertFalse(any(i.startswith("fn:n.cs:Hero.Run") for o in demo_calls for i in ids(o)))

        shadow_local = ops(snap, "call", "Hero.ShadowLocal")
        self.assertTrue(any(o["callee_expr"] == "Run" for o in shadow_local))
        local_run = next(o for o in shadow_local if o["callee_expr"] == "Run")
        self.assertFalse(any(i.startswith("fn:n.cs:Hero.Run") for i in ids(local_run)))
        conditional = next(o for o in shadow_local if o["callee_expr"] == "h?.Run")
        self.assertEqual(ids(conditional), ["fn:n.cs:Hero.Run"])
        self.assertTrue(all(nonempty(o) for o in hero_reads + other_reads + hero_calls + demo_calls + shadow_local))

    def test_property_accessors_arrow_body_and_local_shadow(self):
        source = """class P {
  int hp;
  public int Hp => hp;
  public int Shield { get => hp; set => hp = value; }
  public int Auto { get; set; }
  public int GetterCall() => this.Hp;
  public int Use() { var a = this.Hp; var b = Hp; var c = Shield; this.Shield = 3; Shield = 4; this.Auto = 5; return a + b + c; }
  public int Shadow() { int Hp = 1; var d = Hp; return d + this.Hp; }
}
class Ward { int life; public int Armor => life; }
"""
        directory, _root, snap = build({"p.cs": source})
        self.addCleanup(directory.cleanup)
        self.assertTrue({"fn:p.cs:P.get_Hp", "fn:p.cs:P.get_Shield", "fn:p.cs:P.set_Shield",
                         "fn:p.cs:Ward.get_Armor"}
                        <= {e["id"] for e in snap["entities"] if e["kind"] == "function"})
        gets = ops(snap, "read", "P.get_Hp")
        self.assertEqual([(o["display"], o["field_entity"]) for o in gets],
                         [("hp", "field:p.cs:P.hp")])
        self.assertEqual([(o["display"], o["field_entity"]) for o in ops(snap, "read", "P.get_Shield")],
                         [("hp", "field:p.cs:P.hp")])
        self.assertEqual([(o["display"], o["field_entity"]) for o in ops(snap, "write", "P.set_Shield")],
                         [("hp", "field:p.cs:P.hp")])
        self.assertEqual([(o["display"], o["field_entity"]) for o in ops(snap, "read", "Ward.get_Armor")],
                         [("life", "field:p.cs:Ward.life")])
        use_reads = {(o["display"], o["field_entity"]) for o in ops(snap, "read", "P.Use")}
        self.assertTrue({("this.Hp", "field:p.cs:P.Hp"), ("Hp", "field:p.cs:P.Hp"),
                         ("Shield", "field:p.cs:P.Shield")} <= use_reads)
        use_writes = {(o["display"], o["field_entity"]) for o in ops(snap, "write", "P.Use")}
        self.assertTrue({("this.Shield", "field:p.cs:P.Shield"), ("Shield", "field:p.cs:P.Shield"),
                         ("this.Auto", "field:p.cs:P.Auto")} <= use_writes)
        # The local int Hp shadows unqualified Hp, but this.Hp still reads the property.
        shadow_reads = ops(snap, "read", "P.Shadow")
        self.assertEqual([(o["display"], o["field_entity"]) for o in shadow_reads],
                         [("this.Hp", "field:p.cs:P.Hp")])
        self.assertTrue(all(nonempty(o) for o in ops(snap, "read") + ops(snap, "write")))
        self.assertTrue(nonempty(ops(snap, "call", "P.GetterCall")[0]) if ops(snap, "call", "P.GetterCall") else True)

    def test_overloads_are_partitioned_by_argument_count_and_local_shadow(self):
        source = """class Calc {
  public int Add(int a) => a;
  public int Add(int a, int b) => a + b;
  public int Add(string s) => 0;
  public int Pick(int a) => a;
  public int Pick(int a, int b) => a + b;
  void Good() { this.Add(1); this.Add(1, 2); Add(1); Pick(1); Pick(1, 2); this.Add(); }
  void Shadow() { var Add = 3; Add(1); this.Add(1); }
}
"""
        directory, _root, snap = build({"o.cs": source})
        self.addCleanup(directory.cleanup)
        parsed = parse_source(source, "o.cs")
        good = ops(snap, "call", "Calc.Good")
        self.assertEqual([len(o["args"]) for o in good], [1, 2, 1, 1, 2, 0])
        self.assertEqual([len(ids(o)) for o in good], [2, 1, 2, 1, 1, 0])
        for op in good:
            self.assertTrue(all(len(parsed.functions[key_of(i)].params) == len(op["args"]) for i in ids(op)), op)
            self.assertTrue(nonempty(op))
        self.assertEqual(good[-1]["binding_basis"], "unresolved_overload_arity")
        shadow = ops(snap, "call", "Calc.Shadow")
        local_var_call, member_call = shadow
        self.assertEqual(local_var_call["callee_expr"], "Add")
        self.assertEqual(ids(local_var_call), [])  # local variable shadows class overloads
        self.assertEqual(local_var_call["binding_basis"], "shadowed")
        self.assertEqual(member_call["callee_expr"], "this.Add")
        self.assertEqual(len(ids(member_call)), 2)  # only the one-argument overloads
        self.assertTrue(all(len(parsed.functions[key_of(i)].params) == 1 for i in ids(member_call)))


class JavaScriptSyntaxExpansion(unittest.TestCase):
    def test_object_array_destructuring_reads_and_local_shadow(self):
        source = """export class Player { constructor(){ this.hp = 10; this.stats = new Stats(); } }
export class Stats { hit(){ return 1; } }
export class Enemy { constructor(){ this.hp = 2; } }
const hero = new Player();
function good(){ const { hp, max = 10 } = hero; return hp + max; }
function shadow(hero){ const { hp } = hero; return hp; }
function typedShadow(){ const hero = new Enemy(); const { hp } = hero; return hp; }
let assigned; ({ hp: assigned } = hero);
function array(items){ const [first, second = 2] = items; return first + second; }
function holes(items){ const [first, , third] = items; return first + third; }
function computed(obj, key){ const { [key]: value } = obj; return value; }
function dynamic(obj, key){ return obj[key]; }
function nested(){ const { stats: { hit } } = hero; return hit; }
"""
        directory, _root, snap = build({"d.js": source})
        self.addCleanup(directory.cleanup)
        good = ops(snap, "read", "good")
        good_map = {(o["display"], o["field_entity"]) for o in good}
        self.assertIn(("hero.hp", "field:d.js:Player.hp"), good_map)
        self.assertIn(("hero.max", None), good_map)
        self.assertEqual(len(good), 2)
        shadow = ops(snap, "read", "shadow")
        self.assertEqual([(o["display"], o["field_entity"], o["binding_basis"]) for o in shadow],
                         [("hero.hp", None, "unresolved")])
        typed = ops(snap, "read", "typedShadow")
        self.assertEqual([(o["display"], o["field_entity"]) for o in typed],
                         [("hero.hp", "field:d.js:Enemy.hp")])
        assigned_reads = [o for o in ops(snap, "read") if o["display"] == "hero.hp"
                          and o["field_entity"] == "field:d.js:Player.hp" and o["function"] == "<module>"]
        self.assertEqual(len(assigned_reads), 1)
        arr = ops(snap, "read", "array")
        self.assertEqual([(o["display"], o["field_entity"]) for o in arr],
                         [("items[0]", None), ("items[1]", None)])
        holes = ops(snap, "read", "holes")
        self.assertEqual([(o["display"], o["field_entity"]) for o in holes],
                         [("items[0]", None), ("items[2]", None)])
        nested = {(o["display"], o["field_entity"]) for o in ops(snap, "read", "nested")}
        self.assertEqual(nested, {("hero.stats", "field:d.js:Player.stats"),
                                  ("hero.stats.hit", None)})
        # Dynamic/computed keys must never be guessed as member reads.
        for fn in ("computed", "dynamic"):
            hits = ops(snap, "read", fn)
            self.assertEqual(hits, [], fn)
        self.assertTrue(all(nonempty(o) for o in good + shadow + typed + arr + ops(snap, "read", "nested")))

    def test_optional_chain_access_calls_and_local_shadow(self):
        source = """export class Player { constructor(){ this.hp = 10; this.stats = new Stats(); } run(x){ return x; } }
export class Stats { hit(){ return 2; } }
export class Enemy { constructor(){ this.hp = 2; } run(x){ return x; } }
export class Actor { constructor(){ this.power = 3; } act(){ return 2; } }
const hero = new Player();
const actor = new Actor();
function goodRead(){ return hero?.hp; }
function goodCall(){ return hero?.run(1); }
function optionalCall(){ return hero?.run?.(1); }
function chain(){ return hero?.stats?.hit(); }
function shadow(hero){ return hero?.run(1); }
function typedShadow(){ const hero = new Enemy(); return hero?.run(1); }
function renamed(){ return actor?.power + actor?.act(); }
function dynamic(obj, key){ return obj?.[key]; }
"""
        directory, _root, snap = build({"o.js": source})
        self.addCleanup(directory.cleanup)
        self.assertEqual([(o["display"], o["field_entity"]) for o in ops(snap, "read", "goodRead")],
                         [("hero?.hp", "field:o.js:Player.hp")])
        good_call, = ops(snap, "call", "goodCall")
        self.assertEqual(good_call["callee_expr"], "hero?.run")
        self.assertEqual(good_call["args"], ["1"])
        self.assertEqual(ids(good_call), ["fn:o.js:Player.run"])
        optional_call, = ops(snap, "call", "optionalCall")
        self.assertEqual((optional_call["callee_expr"], optional_call["args"], ids(optional_call)),
                         ("hero?.run", ["1"], ["fn:o.js:Player.run"]))
        self.assertTrue(nonempty(optional_call))
        chain = ops(snap, "call", "chain")
        self.assertEqual([(o["callee_expr"], o["callee_name"], o["args"], ids(o)) for o in chain],
                         [("hero?.stats?.hit", "hit", [], [])])
        self.assertEqual([(o["display"], o["field_entity"]) for o in ops(snap, "read", "chain")],
                         [("hero?.stats", "field:o.js:Player.stats")])
        shadow_call, = ops(snap, "call", "shadow")
        self.assertEqual((shadow_call["callee_expr"], shadow_call["args"], ids(shadow_call),
                          shadow_call["binding_basis"]), ("hero?.run", ["1"], [], "unresolved"))
        typed_call, = [o for o in ops(snap, "call", "typedShadow") if o["callee_expr"] == "hero?.run"]
        self.assertEqual(ids(typed_call), ["fn:o.js:Enemy.run"])
        renamed_reads = ops(snap, "read", "renamed")
        self.assertEqual([(o["display"], o["field_entity"]) for o in renamed_reads],
                         [("actor?.power", "field:o.js:Actor.power")])
        renamed_calls = ops(snap, "call", "renamed")
        self.assertEqual([ids(o) for o in renamed_calls], [["fn:o.js:Actor.act"]])
        self.assertEqual(ops(snap, "read", "dynamic"), [])
        self.assertTrue(all(nonempty(o) for o in
                            [good_call, chain[0], shadow_call, typed_call, renamed_calls[0],
                             ops(snap, "read", "goodRead")[0], ops(snap, "read", "chain")[0],
                             renamed_reads[0]]))

    def test_esm_import_export_alias_chains_and_shadow(self):
        lib = """export function alpha(x){ return x; }
function local(x){ return x + 1; }
export { local as renamed };
export default function defaultFn(x){ return x - 1; }
"""
        barrel = """import { alpha as a } from "./lib.mjs";
export { a as reexported };
export { renamed as reRenamed } from "./lib.mjs";
export { default as defaultAlias } from "./lib.mjs";
"""
        main = """import { alpha as beta } from "./lib.mjs";
import { reexported as gamma, reRenamed as delta, defaultAlias as dz } from "./barrel.mjs";
function good(){ return beta(1) + gamma(2) + delta(3) + dz(4); }
function shadow(beta, gamma, delta){ return beta(1) + gamma(2) + delta(3); }
"""
        directory, _root, snap = build({"lib.mjs": lib, "barrel.mjs": barrel, "main.mjs": main})
        self.addCleanup(directory.cleanup)
        good = {o["callee_expr"]: o for o in ops(snap, "call", "good")}
        self.assertEqual(ids(good["beta"]), ["fn:lib.mjs:alpha"])
        self.assertEqual(ids(good["gamma"]), ["fn:lib.mjs:alpha"])
        self.assertEqual(ids(good["delta"]), ["fn:lib.mjs:local"])
        self.assertEqual(ids(good["dz"]), ["fn:lib.mjs:defaultFn"])
        self.assertTrue(all(o["binding_basis"] == "explicit_import" for o in good.values()))
        for o in ops(snap, "call", "shadow"):
            self.assertEqual(ids(o), [], o["callee_expr"])
            self.assertEqual(o["binding_basis"], "shadowed")
        self.assertTrue(all(nonempty(o) for o in good.values()))
        self.assertTrue(all(nonempty(o) for o in ops(snap, "call", "shadow")))

    def test_top_level_commonjs_destructured_alias_and_default(self):
        lib = """function twice(x){ return 2*x; }
function thrice(x){ return 3*x; }
module.exports = { twice, three: thrice };
"""
        main = """const { twice: mul, three: triple = null } = require("./lib.cjs");
const { missing: nope } = require("./lib.cjs");
function good(){ return mul(1) + triple(2); }
function shadow(mul){ return mul(1); }
function unknown(){ return nope(1); }
"""
        directory, _root, snap = build({"lib.cjs": lib, "main.cjs": main})
        self.addCleanup(directory.cleanup)
        good = {o["callee_expr"]: o for o in ops(snap, "call", "good")}
        self.assertEqual(ids(good["mul"]), ["fn:lib.cjs:twice"])
        self.assertEqual(ids(good["triple"]), ["fn:lib.cjs:thrice"])
        shadow_call, = ops(snap, "call", "shadow")
        self.assertEqual((shadow_call["callee_expr"], ids(shadow_call), shadow_call["binding_basis"]),
                         ("mul", [], "shadowed"))
        unknown_call, = ops(snap, "call", "unknown")
        self.assertEqual((unknown_call["callee_expr"], ids(unknown_call), unknown_call["binding_basis"]),
                         ("nope", [], "unresolved_import"))
        self.assertTrue(all(nonempty(o) for o in list(good.values()) + [shadow_call, unknown_call]))

    def test_higher_order_callbacks_preserve_inner_calls_and_binding_gaps(self):
        lib = "export function render(x, y){ return x + y; }\n"
        main = """import { render as paint } from "./lib.mjs";
function mapped(items){ return items.map((x, i) => paint(x, i)); }
function wrapped(items){ return unknownOuter(items.filter(x => paint(x))); }
function shadow(items, paint){ return items.map(x => paint(x)); }
function arrowShadow(items){ return items.map(paint => paint(1)); }
function objectLiteral(items){ return { out: items.map(x => paint(x)) }; }
function optionalCallback(items){ return items?.map(x => paint(x)); }
function parameterCallback(items, cb){ return items.map(x => cb(x)); }
function functionCallback(items){ return items.map(function(x){ return paint(x); }); }
function destructuredShadow(items){ return items.map(({ paint }) => paint(1)); }
"""
        directory, _root, snap = build({"lib.mjs": lib, "main.mjs": main})
        self.addCleanup(directory.cleanup)
        def inner_calls(prefix, name="paint"):
            return [o for o in ops(snap, "call") if o["callee_name"] == name
                    and o["function"].startswith(prefix)]
        mapped = ops(snap, "call", "mapped")
        inner = inner_calls("mapped")
        self.assertEqual(len(inner), 1)
        self.assertEqual(inner[0]["args"], ["x", "i"])
        self.assertEqual(ids(inner[0]), ["fn:lib.mjs:render"])
        self.assertEqual(inner[0]["binding_basis"], "explicit_import")
        self.assertTrue(nonempty(inner[0]))
        wrapped = ops(snap, "call", "wrapped")
        self.assertTrue(any(o["callee_expr"] == "unknownOuter" for o in wrapped))
        w_inner = inner_calls("wrapped")
        self.assertEqual(len(w_inner), 1)
        self.assertEqual(ids(w_inner[0]), ["fn:lib.mjs:render"])
        self.assertTrue(nonempty(w_inner[0]))
        shadow_inner = inner_calls("shadow")
        self.assertEqual(len(shadow_inner), 1)
        self.assertEqual((shadow_inner[0]["args"], ids(shadow_inner[0]), shadow_inner[0]["binding_basis"]),
                         (["x"], [], "shadowed"))
        self.assertTrue(nonempty(shadow_inner[0]))
        arrow_inner = inner_calls("arrowShadow")
        self.assertEqual(len(arrow_inner), 1)
        self.assertEqual((arrow_inner[0]["args"], ids(arrow_inner[0]), arrow_inner[0]["binding_basis"]),
                         (["1"], [], "shadowed"))
        self.assertTrue(nonempty(arrow_inner[0]))
        object_inner = inner_calls("objectLiteral")
        self.assertEqual(len(object_inner), 1)
        self.assertEqual(ids(object_inner[0]), ["fn:lib.mjs:render"])
        optional_inner = inner_calls("optionalCallback")
        self.assertEqual(len(optional_inner), 1)
        self.assertEqual(ids(optional_inner[0]), ["fn:lib.mjs:render"])
        # A callback parameter called inside a higher-order closure must stay
        # as a call point even though the parameter's target is unresolved.
        param_inner = inner_calls("parameterCallback", "cb")
        self.assertEqual(len(param_inner), 1)
        self.assertEqual((param_inner[0]["args"], ids(param_inner[0]), param_inner[0]["binding_basis"]),
                         (["x"], [], "shadowed"))
        self.assertTrue(nonempty(param_inner[0]))
        func_inner = inner_calls("functionCallback")
        self.assertEqual(len(func_inner), 1)
        self.assertEqual(ids(func_inner[0]), ["fn:lib.mjs:render"])
        self.assertTrue(nonempty(func_inner[0]))
        destr_inner = inner_calls("destructuredShadow")
        self.assertEqual(len(destr_inner), 1)
        self.assertEqual((destr_inner[0]["args"], ids(destr_inner[0]), destr_inner[0]["binding_basis"]),
                         (["1"], [], "shadowed"))
        self.assertTrue(nonempty(destr_inner[0]))

    def test_unresolved_external_packages_and_dynamic_keys_stay_unresolved(self):
        main = """import { remote } from "external-package";
import * as ext from "./missing.mjs";
function run(obj, key) {
  remote(1);
  ext?.go();
  obj?.remote();
  const { [key]: value } = obj;
  return obj?.[key] + value;
}
"""
        directory, _root, snap = build({"main.mjs": main})
        self.addCleanup(directory.cleanup)
        calls = {o["callee_expr"]: o for o in ops(snap, "call", "run")}
        self.assertEqual(set(calls), {"remote", "ext?.go", "obj?.remote"})
        for expr, basis in (("remote", "unresolved_import"), ("ext?.go", "unresolved_import"),
                            ("obj?.remote", "unresolved")):
            self.assertEqual(ids(calls[expr]), [], expr)
            self.assertEqual(calls[expr]["binding_basis"], basis)
            self.assertTrue(nonempty(calls[expr]), expr)
        # Dynamic/computed accesses must not be guessed as a concrete field.
        self.assertEqual(ops(snap, "read", "run"), [])

    def test_new_syntax_operations_reopen_and_skeleton_contract(self):
        cs = """namespace Game;
class Box<T> { public static void Bar<U>() {} }
class P {
  int hp;
  public int Hp => hp;
  public int Read(P p) { int hp = 1; return p?.Hp ?? hp; }
  public void Call() { Box<int>.Bar<string>(); }
}
"""
        js = """export class Hero { constructor(){ this.hp = 10; } }
const hero = new Hero();
function read(player){ const { hp } = player; return player?.hp; }
function good(){ const { hp } = hero; return hero?.hp; }
"""
        directory, root, snap = build({"z.cs": cs, "z.js": js})
        self.addCleanup(directory.cleanup)
        db = root / "ds.sqlite3"
        Store(db, root).save_snapshot(snap)
        reopened = Store(db, root, read_only=True).get_snapshot_raw()
        self.assertEqual(reopened["operations"], snap["operations"])
        generic = next(o for o in ops(reopened, "call") if o["callee_expr"] == "Box<int>.Bar<string>")
        self.assertEqual(ids(generic), ["fn:z.cs:Game.Box.Bar"])
        self.assertTrue(nonempty(generic))
        optional_reads = [o for o in ops(reopened, "read") if o["display"] == "player?.hp"]
        self.assertEqual(len(optional_reads), 1)
        self.assertEqual(optional_reads[0]["field_entity"], None)
        self.assertTrue(nonempty(optional_reads[0]))
        destruct_reads = [o for o in ops(reopened, "read") if o["display"] == "hero.hp"]
        self.assertEqual(len(destruct_reads), 1)
        self.assertTrue(all(o["field_entity"] == "field:z.js:Hero.hp" for o in destruct_reads))
        optional_hero = [o for o in ops(reopened, "read") if o["display"] == "hero?.hp"]
        self.assertEqual(len(optional_hero), 1)
        self.assertEqual(optional_hero[0]["field_entity"], "field:z.js:Hero.hp")
        self.assertTrue(all(nonempty(o) for o in destruct_reads + optional_hero))
        # Direct skeleton checks: generic and optional-chain forms are non-empty,
        # and renaming receiver/type arguments keeps the same structural shape.
        self.assertTrue(skeleton(dict(kind="call", callee_expr="Foo<T>.Bar<U>", args=["x"]))[0])
        self.assertEqual(skeleton(dict(kind="call", callee_expr="Foo<T>.Bar<U>", args=["x"]))[0],
                         skeleton(dict(kind="call", callee_expr="Alpha<Q>.Bar<R>", args=["x"]))[0])
        self.assertTrue(skeleton(dict(kind="call", callee_expr="obj?.Run<string>", args=["1"]))[0])
        self.assertTrue(skeleton(dict(kind="read", display="hero?.hp"))[0])
        self.assertTrue(skeleton(dict(kind="read", display="hero.hp"))[0])


if __name__ == "__main__":
    unittest.main()
