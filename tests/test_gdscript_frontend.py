"""Independent stdlib-only GDScript 4 frontend, linker and indexed query tests."""
from __future__ import annotations

import ast
import json
import tempfile
import time
import unittest
from pathlib import Path

from codeatlas.frontends import parse_source
from codeatlas.frontends.gdscript_frontend import parse
from codeatlas.pipeline import build_snapshot
from codeatlas.skeleton import skeleton
from codeatlas.store import Store
from codeatlas.syntax_index import link_syntax
from codeatlas.frontends import syntax_cache


def write_project(files: dict[str, str], *, project_file: str | None = None):
    td = tempfile.TemporaryDirectory(prefix="gdscript-tests-")
    root = Path(td.name)
    for name, text in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf8")
    if project_file:
        p = root / project_file
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("config_version=5\n", encoding="utf8")
    return td, root


def ops(snapshot, kind, function=None):
    return [o for o in snapshot["operations"]
            if o["kind"] == kind and (function is None or o["function"] == function)]


def target_ids(op):
    return [t["entity_id"] for t in op.get("targets") or []]


def shapes(snapshot):
    from collections import Counter
    return Counter(skeleton(o)[0] for o in snapshot["operations"] if skeleton(o)[0])


class GdscriptParseContractTests(unittest.TestCase):
    def test_class_name_extends_fields_annotations_and_inner_class(self):
        source = '''class_name HeroRule
extends BaseRule
@export var speed_scale: float = 1.0
@onready var sprite: Sprite2D = $Sprite
signal died(who: String)
const LIMIT := 5
static var shared_count: int = 0
var hp: int = 10
class Inner:
    var value: int = 2
    func read_value() -> int:
        return value
func base_call() -> int:
    return 1
'''
        prog = parse(source, "rules/hero_rule.gd")
        self.assertEqual((prog.language, prog.domain), ("gdscript", "syntax"))
        self.assertEqual(prog.extra["class_name"], "HeroRule")
        self.assertEqual(prog.extra["script_class"], "HeroRule")
        self.assertEqual(prog.extra["extends"], "BaseRule")
        self.assertEqual(prog.extra["inherits"]["HeroRule"], "BaseRule")
        self.assertIn("HeroRule", prog.types)
        self.assertIn("HeroRule.Inner", prog.types)
        fields = {f.name: f for f in prog.types["HeroRule"].fields}
        self.assertEqual(set(fields), {"speed_scale", "sprite", "died", "LIMIT", "shared_count", "hp"})
        self.assertEqual(fields["shared_count"].type_name, "int")
        self.assertEqual(fields["speed_scale"].type_name, "float")
        self.assertEqual(fields["sprite"].type_name, "Sprite2D")
        self.assertEqual(fields["died"].type_name, "signal")
        self.assertEqual([f.name for f in prog.types["HeroRule.Inner"].fields], ["value"])
        self.assertIn("HeroRule.Inner.read_value", prog.functions)
        self.assertEqual(prog.functions["HeroRule.Inner.read_value"].return_type, "int")
        self.assertEqual(prog.functions["HeroRule.Inner.read_value"].signature(), "() -> int")

    def test_unlabelled_script_class_is_deterministic_and_not_global(self):
        loose = "var hp: int = 1\nfunc ping() -> int:\n    return hp\n"
        p1 = parse(loose, "actors/loose_tool.gd")
        p2 = parse(loose, "actors/loose_tool.gd")
        self.assertIsNone(p1.extra["class_name"])
        self.assertEqual(p1.extra["script_class"], "LooseTool")
        self.assertEqual(list(p1.types), ["LooseTool"])
        self.assertEqual(list(p2.types), ["LooseTool"])
        td, root = write_project({
            "actors/loose_tool.gd": loose,
            "unrelated.gd": "func bad():\n    LooseTool.ping()\n",
            "client.gd": 'const Tool = preload("res://actors/loose_tool.gd")\nfunc good():\n    Tool.ping()\n',
        })
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        bad = next(o for o in ops(snap, "call", "Unrelated.bad"))
        self.assertEqual(target_ids(bad), [])
        good = next(o for o in ops(snap, "call", "Client.good"))
        self.assertEqual(target_ids(good), ["fn:actors/loose_tool.gd:LooseTool.ping"])
        self.assertEqual(good["binding_basis"], "explicit_import")

    def test_property_accessors_block_and_shorthand_generate_accessors(self):
        source = '''class_name PropHost
var speed_scale: float = 1.0:
    get:
        return speed_scale
    set(value):
        speed_scale = clamp(value, 0.1, 10.0)
var alias_prop: int:
    get = _get_alias, set = _set_alias
func _get_alias() -> int:
    return 7
func _set_alias(value: int) -> void:
    pass
'''
        td, root = write_project({"prop_host.gd": source})
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        funs = {e["id"] for e in snap["entities"] if e["kind"] == "function"}
        for name in ("get_speed_scale", "set_speed_scale", "get_alias_prop", "set_alias_prop"):
            self.assertIn(f"fn:prop_host.gd:PropHost.{name}", funs)
        getter_names = [o["display"] for o in ops(snap, "read", "PropHost.get_speed_scale")]
        self.assertEqual(getter_names, ["speed_scale"])
        self.assertEqual(ops(snap, "read", "PropHost.get_speed_scale")[0]["field_entity"],
                         "field:prop_host.gd:PropHost.speed_scale")
        setter_writes = ops(snap, "write", "PropHost.set_speed_scale")
        self.assertEqual({o["display"] for o in setter_writes}, {"speed_scale"})
        self.assertTrue(all(o["field_entity"] == "field:prop_host.gd:PropHost.speed_scale"
                            for o in setter_writes))
        # Shorthand accessors call the named getter/setter methods.
        get_call, = ops(snap, "call", "PropHost.get_alias_prop")
        set_call, = ops(snap, "call", "PropHost.set_alias_prop")
        self.assertEqual(target_ids(get_call), ["fn:prop_host.gd:PropHost._get_alias"])
        self.assertEqual(target_ids(set_call), ["fn:prop_host.gd:PropHost._set_alias"])
        self.assertEqual(set_call["args"], ["value"])

    def test_dictionary_and_array_hosted_lambdas_have_deterministic_host_paths(self):
        source = '''class_name CardHost
var CARDS = {
    "N14": {
        "on_kill": func(ctx):
            ctx["damage"] = 5
            inner_note(ctx)
    },
    "N20": {
        "on_kill": func(ctx):
            other_note(ctx)
    }
}
var ITEMS = [
    func(value): work(value),
    func(value): other(value)
]
func use_callbacks(items):
    return items.map(func(item): return handle(item))
'''
        td, root = write_project({"card_host.gd": source})
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        names = {e["name"] for e in snap["entities"] if e["kind"] == "function"}
        for expected in ("CARDS.N14.on_kill", "CARDS.N20.on_kill", "ITEMS[0]", "ITEMS[1]"):
            self.assertIn(expected, names)
        self.assertEqual(len(names & {"CARDS.N14.on_kill", "CARDS.N20.on_kill"}), 2)
        self.assertFalse(any("<lambda>" in n for n in names))
        by_name = {e["name"]: e["id"] for e in snap["entities"] if e["kind"] == "function"}
        self.assertEqual(by_name["CARDS.N14.on_kill"], "fn:card_host.gd:CARDS.N14.on_kill")
        self.assertEqual(by_name["CARDS.N20.on_kill"], "fn:card_host.gd:CARDS.N20.on_kill")
        inner = ops(snap, "call", "CARDS.N14.on_kill")
        self.assertEqual([o["callee_name"] for o in inner], ["inner_note"])
        self.assertEqual(inner[0]["args"], ["ctx"])
        self.assertEqual(ops(snap, "call", "CARDS.N20.on_kill")[0]["callee_name"], "other_note")
        self.assertEqual(ops(snap, "call", "ITEMS[0]")[0]["callee_name"], "work")
        callback_inner = [o for o in ops(snap, "call") if o["callee_name"] == "handle"]
        self.assertEqual(len(callback_inner), 1)
        self.assertEqual(callback_inner[0]["args"], ["item"])
        self.assertTrue(callback_inner[0]["function"].startswith("CardHost.use_callbacks."))
        # Rebuilding/parsing produces identical deterministic lambda keys.
        prog2 = parse(source, "card_host.gd")
        self.assertEqual({k for k in prog2.functions if prog2.extra["syntax"][k].get("lambda")}, {
            "CARDS.N14.on_kill", "CARDS.N20.on_kill", "ITEMS[0]", "ITEMS[1]",
            next(k for k in prog2.functions if k.startswith("CardHost.use_callbacks.lambda@")),
        })

    def test_compound_assignment_expands_binary_source_and_nonempty_skeleton(self):
        source = '''class_name Combatant
var hp: int = 10
var velocity: Vector2 = Vector2.ZERO
var reg: Dictionary = {}
func hit(damage: float) -> void:
    self.hp -= damage
    velocity *= 2.0
    self.reg["damage"] += 5
'''
        td, root = write_project({"combatant.gd": source})
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        writes = {o["display"]: o for o in ops(snap, "write", "Combatant.hit")}
        self.assertEqual(writes["self.hp"]["source"], "self.hp = self.hp - damage")
        self.assertEqual(skeleton(writes["self.hp"])[0],
                         "write:=(.($0,@0),-(.($0,@0),$1))")
        self.assertEqual(skeleton(writes["self.hp"])[1],
                         {"$0": "self", "@0": "hp", "$1": "damage"})
        self.assertEqual(writes["velocity"]["source"], "velocity = velocity * 2.0")
        self.assertTrue(skeleton(writes["velocity"])[0])
        self.assertIn("reg", writes['self.reg["damage"]']["display"])
        self.assertTrue(writes['self.reg["damage"]']["source"].endswith("+ 5"))
        self.assertTrue(skeleton(writes['self.reg["damage"]'])[0])
        reads = ops(snap, "read", "Combatant.hit")
        self.assertTrue(any(r["display"] == "self.hp" and r["operator"] == "-=" for r in reads))
        self.assertTrue(any(r["display"] == "velocity" and r["operator"] == "*=" for r in reads))

    def test_all_four_compound_operators_expand_and_keep_nonempty_skeletons(self):
        source = '''class_name OpsHost
var hp: int = 10
var reg: Dictionary = {}
func run(damage: float) -> void:
    self.hp += 1
    self.hp -= damage
    self.hp *= 2
    self.hp /= 2
    reg["x"] += 3
'''
        td, root = write_project({"ops_host.gd": source})
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        writes = ops(snap, "write", "OpsHost.run")
        sources = [o["source"] for o in writes]
        self.assertEqual(sources, [
            "self.hp = self.hp + 1",
            "self.hp = self.hp - damage",
            "self.hp = self.hp * 2",
            "self.hp = self.hp / 2",
            'reg["x"] = reg["x"] + 3',
        ])
        self.assertTrue(all(skeleton(o)[0] for o in writes))
        self.assertTrue(all(skeleton(o)[0].startswith("write:=") for o in writes))
        reads = ops(snap, "read", "OpsHost.run")
        self.assertEqual([o["operator"] for o in reads if o["display"] == "self.hp"],
                         ["+=", "-=", "*=", "/="])
        slot = next(o for o in writes if o["display"] == 'reg["x"]')
        self.assertIsNone(slot["field_entity"])

    def test_member_reads_string_slots_and_dynamic_subscripts(self):
        source = '''class_name SlotHost
var hp: int = 10
func apply(data: Dictionary, key: String) -> int:
    self.hp = 3
    data["run_seed"] = 5
    var a = data["run_seed"]
    var b = data[key]
    var c = data["nested"]["value"]
    return a + b + c
'''
        td, root = write_project({"slot_host.gd": source})
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        reads = ops(snap, "read", "SlotHost.apply")
        displays = [o["display"] for o in reads]
        self.assertIn('data["run_seed"]', displays)
        self.assertIn('data["nested"]["value"]', displays)
        self.assertTrue(any(o["member_name"] == "run_seed" for o in reads))
        self.assertTrue(all('data[key]' != o["display"] for o in reads))
        self.assertFalse(any(o["member_name"] == "key" for o in reads))
        self.assertTrue(all(o["field_entity"] is None for o in reads if o["display"].startswith("data[")))
        writes = ops(snap, "write", "SlotHost.apply")
        self.assertEqual(len(writes), 2)
        by_display = {o["display"]: o for o in writes}
        self.assertEqual(by_display['data["run_seed"]']["source"], 'data["run_seed"] = 5')
        self.assertTrue(skeleton(by_display['data["run_seed"]'])[0])
        self.assertEqual(by_display["self.hp"]["field_entity"], "field:slot_host.gd:SlotHost.hp")

    def test_local_and_parameter_shadowing_protect_class_fields(self):
        source = '''class_name ShadowHost
var hp: int = 1
var speed_scale: float = 1.0
var velocity: Vector2 = Vector2.ZERO
func shadowed(speed_scale: float) -> float:
    var hp = 3
    var x = speed_scale + hp
    hp += 1
    speed_scale += 1.0
    self.hp += 1
    self.speed_scale = 2.0
    return x
func unshadowed() -> float:
    var y = hp + speed_scale
    velocity = velocity * 2.0
    return y
'''
        td, root = write_project({"shadow_host.gd": source})
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        shadow_reads = ops(snap, "read", "ShadowHost.shadowed")
        self.assertEqual([o["display"] for o in shadow_reads], ["self.hp"])
        shadow_writes = ops(snap, "write", "ShadowHost.shadowed")
        self.assertEqual({o["display"] for o in shadow_writes}, {"self.hp", "self.speed_scale"})
        self.assertTrue(all(o["field_entity"] in {
            "field:shadow_host.gd:ShadowHost.hp",
            "field:shadow_host.gd:ShadowHost.speed_scale"} for o in shadow_writes))
        unshadowed = ops(snap, "read", "ShadowHost.unshadowed")
        self.assertEqual({o["display"] for o in unshadowed}, {"hp", "speed_scale", "velocity"})
        self.assertTrue(all(o["field_entity"] for o in unshadowed))
        bare_write, = ops(snap, "write", "ShadowHost.unshadowed")
        self.assertEqual(bare_write["display"], "velocity")
        self.assertEqual(bare_write["field_entity"], "field:shadow_host.gd:ShadowHost.velocity")
        self.assertEqual(bare_write["source"], "velocity = velocity * 2.0")
        self.assertTrue(skeleton(bare_write)[0])

    def test_if_elif_else_and_ternary_branch_guards(self):
        source = '''class_name BranchHost
func decide(hp: int, threat: bool) -> int:
    if hp > 0 and threat:
        alarm()
    elif hp < -5:
        heal()
    else:
        rest()
    var result = hit() if threat else calm()
    return result
'''
        td, root = write_project({"branch_host.gd": source})
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        branches = ops(snap, "branch", "BranchHost.decide")
        self.assertEqual([b["test"] for b in branches], ["hp > 0 and threat", "hp < -5", "threat"])
        self.assertEqual([b["branch_kind"] for b in branches], ["if", "elif", "ternary"])
        self.assertTrue(all(skeleton(b)[0] for b in branches))
        calls = {o["callee_name"]: o for o in ops(snap, "call", "BranchHost.decide")}
        self.assertEqual(calls["alarm"]["condition"], ["hp > 0 and threat"])
        self.assertEqual(calls["heal"]["condition"], ["!(hp > 0 and threat)", "hp < -5"])
        self.assertEqual(calls["rest"]["condition"],
                         ["!(hp > 0 and threat)", "!(hp < -5)"])
        self.assertEqual(calls["hit"]["condition"], ["threat"])
        self.assertEqual(calls["calm"]["condition"], ["!(threat)"])

    def test_calls_super_signals_chains_and_callback_points(self):
        base = '''class_name BaseRule
func take_damage(amount: float) -> void:
    pass
'''
        child = '''class_name TurnRule
extends BaseRule
signal died(who: String)
func take_damage(amount: float) -> void:
    super(amount)
    super.take_damage(amount)
func go(node, items):
    died.emit("x")
    node.pressed.connect(_on_pressed)
    get_node("Child").run().done()
    items.map(func(item): return handle(item))
func _on_pressed() -> void:
    pass
'''
        td, root = write_project({"base_rule.gd": base, "turn_rule.gd": child})
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        take = ops(snap, "call", "TurnRule.take_damage")
        by_expr = {o["callee_expr"]: o for o in take}
        self.assertEqual(target_ids(by_expr["super"]), ["fn:base_rule.gd:BaseRule.take_damage"])
        self.assertEqual(target_ids(by_expr["super.take_damage"]),
                         ["fn:base_rule.gd:BaseRule.take_damage"])
        go = ops(snap, "call", "TurnRule.go")
        names = {o["callee_expr"] for o in go}
        self.assertTrue({"died.emit", "node.pressed.connect", "get_node",
                         'get_node("Child").run', 'get_node("Child").run().done'}.issubset(names))
        emit = next(o for o in go if o["callee_expr"] == "died.emit")
        self.assertEqual((emit["callee_name"], emit["args"]), ("emit", ['"x"']))
        connect = next(o for o in go if o["callee_expr"] == "node.pressed.connect")
        self.assertEqual(connect["args"], ["_on_pressed"])
        handle = [o for o in ops(snap, "call") if o["callee_name"] == "handle"]
        self.assertEqual(len(handle), 1)
        self.assertEqual(handle[0]["args"], ["item"])
        self.assertTrue(handle[0]["function"].startswith("TurnRule.go.lambda@"))
        self.assertTrue(skeleton(handle[0])[0])
        self.assertTrue(skeleton(emit)[0])

    def test_multiline_signature_comments_continuations_and_utf8_spans(self):
        source = '''class_name ParseHost
func many(
        a: float = 1.0, # comment
        b: int = 2,
        c: Array[int] = []
    ) -> bool:
    # 中文注释不影响字节列
    var text = "func fake_from_string(): pass # 不是注释"
    var data = {
        "x": 1,
        "y": [1, 2],
    }
    if (a > 0.0 and
            b >= 0):
        actual(
            a,
            data,
        )
    return true
'''
        td, root = write_project({"parse_host.gd": source})
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        fn = next(e for e in snap["entities"] if e["kind"] == "function" and e["name"] == "many")
        calls = ops(snap, "call", "ParseHost.many")
        self.assertEqual([o["callee_expr"] for o in calls], ["actual"])
        self.assertEqual(calls[0]["args"], ["a", "data"])
        self.assertEqual(calls[0]["line"], 15)
        # UTF-8 byte columns/offsets point into the real call token.
        raw = source.encode("utf8")
        span = calls[0]["span"]
        self.assertEqual(raw[span["start_offset"]:span["end_offset"]].decode("utf8"),
                         "actual(\n            a,\n            data,\n        )")
        self.assertEqual(span["start_col"], source.splitlines()[14].encode("utf8").index(b"actual") + 1)
        branches = ops(snap, "branch", "ParseHost.many")
        self.assertEqual(" ".join(branches[0]["test"].split()), "(a > 0.0 and b >= 0)")
        self.assertTrue(skeleton(branches[0])[0])
        prog = parse(source, "parse_host.gd")
        params = prog.functions["ParseHost.many"].params
        self.assertEqual([(p.name, p.type_name) for p in params],
                         [("a", "float"), ("b", "int"), ("c", "Array[int]")])
        self.assertEqual(prog.functions["ParseHost.many"].return_type, "bool")
        self.assertEqual([k for k in prog.functions if k.startswith("ParseHost.")],
                         ["ParseHost.many"])


class GdscriptLinkingAndEndToEndTests(unittest.TestCase):
    def test_res_subroot_preload_extends_global_class_and_typed_members(self):
        files = {
            "game/project.godot": "config_version=5\n",
            "game/base/base_actor.gd": '''class_name BaseActor
extends Node
var hp: int = 10
func take_damage(amount: float) -> void:
    hp -= amount
''',
            "game/stats/actor_stats.gd": '''class_name ActorStats
var speed_scale: float = 1.0
var bonus: int = 0
''',
            "game/rules/turn_rule.gd": '''class_name TurnRule
extends BaseActor
const Stats = preload("res://stats/actor_stats.gd")
var stats: ActorStats
func use_stats(s: ActorStats) -> float:
    s.speed_scale = 2.0
    stats.speed_scale += 1.0
    return s.speed_scale
func take_damage(amount: float) -> void:
    super(amount)
    super.take_damage(amount)
func spawn() -> TurnRule:
    return TurnRule.new()
func drain_bare() -> int:
    hp -= 1
    var remaining = hp
    hp = remaining + 2
    return hp
static func static_tag() -> int:
    return 7
''',
            "game/rules/path_child.gd": '''class_name PathChild
extends "res://base/base_actor.gd"
func hit() -> void:
    super.take_damage(1.0)
    hp -= 2
''',
            "game/store/global_store.gd": '''class_name GlobalStore
func load_data() -> int:
    return 1
''',
            "game/main/main.gd": '''extends Node
const Rule = preload("res://rules/turn_rule.gd")
const Stats = preload("res://stats/actor_stats.gd")
func run() -> void:
    var rule = Rule.new()
    var s: ActorStats = Stats.new()
    s.speed_scale = 3.0
    rule.take_damage(2.0)
    rule.use_stats(s)
    var g: GlobalStore = GlobalStore.new()
    g.load_data()
    var spawned: TurnRule = rule.spawn()
    spawned.use_stats(s)
    rule.drain_bare()
    var tag = TurnRule.static_tag()
''',
        }
        td, root = write_project(files)
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        self.assertEqual([d for d in snap.get("diagnostics", []) if d.get("severity") == "error"], [])
        calls = {o["callee_expr"]: o for o in ops(snap, "call")}
        self.assertEqual(target_ids(calls["Rule.new"]), ["fn:game/rules/turn_rule.gd:TurnRule._init"]
                         if "fn:game/rules/turn_rule.gd:TurnRule._init" in {e["id"] for e in snap["entities"]}
                         else [])
        # Rule has no explicit _init; constructor target remains unresolved but call preserved.
        self.assertEqual(calls["Rule.new"]["targets"], [])
        self.assertEqual(target_ids(calls["s.speed_scale"]) if "s.speed_scale" in calls else [], [])
        self.assertEqual(target_ids(calls["rule.take_damage"]),
                         ["fn:game/rules/turn_rule.gd:TurnRule.take_damage"])
        self.assertEqual(target_ids(calls["rule.use_stats"]),
                         ["fn:game/rules/turn_rule.gd:TurnRule.use_stats"])
        self.assertEqual(target_ids(calls["super"]),
                         ["fn:game/base/base_actor.gd:BaseActor.take_damage"])
        self.assertEqual(target_ids(calls["super.take_damage"]),
                         ["fn:game/base/base_actor.gd:BaseActor.take_damage"])
        self.assertEqual(target_ids(calls["GlobalStore.new"]), [])
        self.assertEqual(target_ids(calls["g.load_data"]),
                         ["fn:game/store/global_store.gd:GlobalStore.load_data"])
        self.assertEqual(target_ids(calls["spawned.use_stats"]),
                         ["fn:game/rules/turn_rule.gd:TurnRule.use_stats"])
        writes = {(o["display"], o["field_entity"]) for o in ops(snap, "write")}
        self.assertIn(("s.speed_scale", "field:game/stats/actor_stats.gd:ActorStats.speed_scale"), writes)
        self.assertIn(("stats.speed_scale", "field:game/stats/actor_stats.gd:ActorStats.speed_scale"), writes)
        self.assertIn(("hp", "field:game/base/base_actor.gd:BaseActor.hp"), writes)
        path_call, = ops(snap, "call", "PathChild.hit")
        self.assertEqual(target_ids(path_call), ["fn:game/base/base_actor.gd:BaseActor.take_damage"])
        self.assertEqual(path_call["callee_expr"], "super.take_damage")
        self.assertEqual({o["field_entity"] for o in ops(snap, "write", "PathChild.hit")},
                         {"field:game/base/base_actor.gd:BaseActor.hp"})
        self.assertEqual(target_ids(calls["rule.drain_bare"]),
                         ["fn:game/rules/turn_rule.gd:TurnRule.drain_bare"])
        self.assertEqual(target_ids(calls["TurnRule.static_tag"]),
                         ["fn:game/rules/turn_rule.gd:TurnRule.static_tag"])
        drains = ops(snap, "write", "TurnRule.drain_bare")
        self.assertEqual({o["display"] for o in drains}, {"hp"})
        self.assertEqual({o["field_entity"] for o in drains},
                         {"field:game/base/base_actor.gd:BaseActor.hp"})
        drain_reads = ops(snap, "read", "TurnRule.drain_bare")
        self.assertTrue(drain_reads)
        self.assertTrue(all(o["field_entity"] == "field:game/base/base_actor.gd:BaseActor.hp"
                            for o in drain_reads))
        self.assertTrue(all(skeleton(o)[0] for o in ops(snap, "write")))

    def test_relative_preload_extends_and_inherited_bare_fields(self):
        files = {
            "actors/base.gd": '''class_name RelBase
var hp: int = 5
func take_damage(amount: float) -> void:
    hp -= amount
''',
            "actors/child.gd": '''class_name RelChild
extends "base.gd"
func own() -> int:
    hp -= 1
    take_damage(1.0)
    return hp
''',
            "actors/main.gd": '''const Child = preload("child.gd")
func run() -> void:
    var c = Child.new()
    c.own()
    c.take_damage(2.0)
''',
        }
        td, root = write_project(files)
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        self.assertEqual([d for d in snap.get("diagnostics", []) if d.get("severity") == "error"], [])
        calls = {o["callee_expr"]: o for o in ops(snap, "call")}
        self.assertEqual(target_ids(calls["c.own"]), ["fn:actors/child.gd:RelChild.own"])
        self.assertEqual(target_ids(calls["c.take_damage"]),
                         ["fn:actors/base.gd:RelBase.take_damage"])
        own_calls = ops(snap, "call", "RelChild.own")
        self.assertEqual([o["callee_expr"] for o in own_calls], ["take_damage"])
        self.assertEqual(target_ids(own_calls[0]), ["fn:actors/base.gd:RelBase.take_damage"])
        own_writes = ops(snap, "write", "RelChild.own")
        self.assertEqual({o["field_entity"] for o in own_writes},
                         {"field:actors/base.gd:RelBase.hp"})
        own_reads = ops(snap, "read", "RelChild.own")
        self.assertTrue(any(o["field_entity"] == "field:actors/base.gd:RelBase.hp" for o in own_reads))

    def test_internal_class_instantiation_and_member_link(self):
        source = '''class_name OuterBox
class Inner:
    var value: int = 1
    func bump() -> void:
        value += 1
func use_inner() -> int:
    var one = Inner.new()
    one.bump()
    return one.value
'''
        td, root = write_project({"outer_box.gd": source})
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        self.assertIn("field:outer_box.gd:OuterBox.Inner.value",
                      {e["id"] for e in snap["entities"] if e["kind"] == "field"})
        call = next(o for o in ops(snap, "call", "OuterBox.use_inner") if o["callee_expr"] == "one.bump")
        self.assertEqual(target_ids(call), ["fn:outer_box.gd:OuterBox.Inner.bump"])
        inner_write = ops(snap, "write", "OuterBox.Inner.bump")[0]
        self.assertEqual(inner_write["field_entity"], "field:outer_box.gd:OuterBox.Inner.value")

    def test_same_named_fields_are_isolated_between_owners(self):
        # A GDScript file cannot declare two class_name declarations; split into files.
        files = {
            "alpha_unit.gd": '''class_name AlphaUnit
var hp: int = 10
func hit(d: int) -> void:
    hp -= d
''',
            "beta_unit.gd": '''class_name BetaUnit
var hp: int = 20
func hit(d: int) -> void:
    self.hp -= d
''',
            "cross.gd": '''extends Node
func cross(alpha: AlphaUnit, beta: BetaUnit) -> void:
    alpha.hp = 1
    beta.hp = 2
''',
        }
        td, root = write_project(files)
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        fields = [e for e in snap["entities"] if e["kind"] == "field" and e["name"] == "hp"]
        self.assertEqual({e["id"] for e in fields}, {
            "field:alpha_unit.gd:AlphaUnit.hp", "field:beta_unit.gd:BetaUnit.hp"})
        self.assertEqual(ops(snap, "write", "AlphaUnit.hit")[0]["field_entity"],
                         "field:alpha_unit.gd:AlphaUnit.hp")
        self.assertEqual(ops(snap, "write", "BetaUnit.hit")[0]["field_entity"],
                         "field:beta_unit.gd:BetaUnit.hp")
        writes = {o["display"]: o["field_entity"] for o in ops(snap, "write", "Cross.cross")}
        self.assertEqual(writes, {"alpha.hp": "field:alpha_unit.gd:AlphaUnit.hp",
                                  "beta.hp": "field:beta_unit.gd:BetaUnit.hp"})

    def test_dynamic_subscripts_and_unknown_receiver_do_not_guess(self):
        source = '''class_name GuardHost
var hp: int = 1
func guard(obj, key, unknown) -> void:
    obj[key] = 1
    var x = obj[key]
    var y = unknown.hp
    unknown.run()
    var z = obj["known"]
'''
        td, root = write_project({"guard_host.gd": source})
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        reads = ops(snap, "read", "GuardHost.guard")
        self.assertNotIn("obj[key]", [o["display"] for o in reads])
        self.assertFalse(any(o["member_name"] == "key" for o in reads))
        dynamic_write = [o for o in ops(snap, "write", "GuardHost.guard") if o["display"] == "obj[key]"]
        self.assertEqual(dynamic_write, [])
        y_read = next(o for o in reads if o["display"] == "unknown.hp")
        self.assertIsNone(y_read["field_entity"])
        self.assertEqual(y_read["binding_basis"], "unresolved")
        run_call = next(o for o in ops(snap, "call", "GuardHost.guard") if o["callee_expr"] == "unknown.run")
        self.assertEqual(target_ids(run_call), [])
        self.assertEqual(run_call["binding_basis"], "unresolved")
        known = next(o for o in reads if o["display"] == 'obj["known"]')
        self.assertEqual((known["member_name"], known["field_entity"]), ("known", None))

    def test_query_indexed_locate_trace_compare_end_to_end(self):
        files = {
            "base_actor.gd": '''class_name BaseActor
extends Node
var hp: int = 10
func take_damage(amount: float) -> void:
    hp -= amount
''',
            "actor_stats.gd": '''class_name ActorStats
var speed_scale: float = 1.0
''',
            "turn_rule.gd": '''class_name TurnRule
extends BaseActor
var stats: ActorStats
var speed_scale: float = 1.0
var CARDS = {
    "N14": {
        "on_kill": func(ctx):
            ctx["damage"] = 5
            stats.speed_scale += 1.0
            hp -= 1
    }
}
func use_stats(s: ActorStats) -> float:
    s.speed_scale = 2.0
    speed_scale = 3.0
    return s.speed_scale
''',
            "main.gd": '''extends Node
const Rule = preload("res://turn_rule.gd")
func run() -> void:
    var r = Rule.new()
    var s: ActorStats = ActorStats.new()
    r.use_stats(s)
    r.take_damage(1.0)
''',
        }
        td, root = write_project(files)
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        db = root / "data" / "index.sqlite3"
        store = Store(db, root)
        store.save_snapshot(snap)
        q = store.query_indexed
        located = q("locate", "CARDS.N14.on_kill")
        self.assertTrue(any(r.get("id") == "fn:turn_rule.gd:CARDS.N14.on_kill"
                            for r in located["rows"]))
        rule_calls = q("locate", "take_damage")["rows"]
        self.assertTrue(any(r.get("id") == "fn:base_actor.gd:BaseActor.take_damage"
                            for r in rule_calls))
        hp_trace = q("trace", "field:base_actor.gd:BaseActor.hp")["rows"]
        self.assertTrue(hp_trace)
        self.assertTrue(any(c.get("n", 0) >= 1 for c in hp_trace[0]["counts"]))
        cmp_rows = q("compare", "speed_scale", kind="write")["rows"]
        ids = {r["id"] for r in cmp_rows}
        self.assertIn("field:actor_stats.gd:ActorStats.speed_scale", ids)
        self.assertIn("field:turn_rule.gd:TurnRule.speed_scale", ids)
        self.assertTrue(all(len(r.get("groups") or []) >= 1 for r in cmp_rows))
        # Query API never loads raw snapshot and still returns GDScript skeleton shapes.
        self.assertTrue(any(op.get("shape") for r in cmp_rows for op in
                            [g.get("example") for g in r.get("groups") or []] if op))

    def test_syntax_cache_roundtrip_and_parse_source_route(self):
        source = '''class_name CacheHost
var hp: int = 1
func ping(x: int) -> bool:
    if x > 0:
        return helper(x)
    return false
'''
        prog = parse_source(source, "cache_host.gd", "gdscript")
        self.assertEqual(prog.language, "gdscript")
        self.assertEqual(parse_source(source, "cache_host.gd").domain, "syntax")
        record = {"language": "gdscript", "path": "cache_host.gd",
                  "hash": prog.source_hash, "content": source}
        cache = {}
        first = syntax_cache.for_snapshot(record, cache, False)
        second = syntax_cache.for_snapshot(record, cache, True)
        self.assertEqual(set(first.extra["syntax"]), set(first.functions))
        self.assertEqual(set(second.extra["syntax"]), set(second.functions))
        self.assertEqual(first.extra["syntax"], second.extra["syntax"])
        self.assertEqual({k: [vars(p) for p in f.params] for k, f in first.functions.items()},
                         {k: [vars(p) for p in f.params] for k, f in second.functions.items()})
        self.assertEqual(first.extra["inherits"], second.extra["inherits"])
        self.assertEqual(len(cache), 1)

    def test_syntax_error_is_single_file_diagnostic_and_build_continues(self):
        bad = "func broken(\n    pass\n"
        with self.assertRaises(SyntaxError) as ctx:
            parse(bad, "bad.gd")
        self.assertEqual(getattr(ctx.exception, "lineno", None), 1)
        td, root = write_project({
            "bad.gd": bad,
            "good.gd": '''class_name GoodHost
var hp: int = 1
func ping() -> int:
    hp += 1
    return hp
''',
        })
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        errs = [d for d in snap.get("diagnostics", []) if d.get("code") == "frontend-error"]
        self.assertEqual(len(errs), 1)
        self.assertEqual(errs[0]["path"], "bad.gd")
        self.assertEqual(errs[0]["line"], 1)
        self.assertIn("fn:good.gd:GoodHost.ping",
                      {e["id"] for e in snap["entities"] if e["kind"] == "function"})
        self.assertTrue(ops(snap, "write", "GoodHost.ping"))


if __name__ == "__main__":
    unittest.main()
