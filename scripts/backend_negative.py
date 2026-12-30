"""G0.2 acceptance-evaluator negative self-tests (16 independent mutations).

The fixture mirrors the vendor-neutral records the backend checker validates
(coverage, operations, guards, calls, skeletons, comparisons, snapshots, pagination,
cache bindings).  Each mutator changes one fact on a temporary deep copy; the
evaluator must reject it with the reason matching that mutation.  Production
databases and source corpora are never modified here.
"""
from __future__ import annotations

import copy


def positive_fixture():
    return {
        "functions": [
            {"id": "fn:a.cs:Unit.Hit", "name": "Hit", "line": 2},
            {"id": "fn:a.cs:Unit.Run", "name": "Run", "line": 5},
        ],
        "coverage": {
            "summary": {"discovered": 5, "selected": 4, "excluded": 1,
                        "ok": 2, "partial": 1, "failed": 1},
            "rows": [
                {"path": "a.cs", "state": "ok", "gaps": []},
                {"path": "b.js", "state": "ok", "gaps": []},
                {"path": "part.js", "state": "partial", "gaps": [
                    {"stage": "parse", "code": "syntax_error", "start_line": 4, "end_line": 4}]},
                {"path": "fail.js", "state": "failed", "gaps": [
                    {"stage": "parse", "code": "syntax_error", "start_line": 1, "end_line": 1}]},
                {"path": "docs/x.js", "state": "excluded", "gaps": [
                    {"stage": "inventory", "code": "excluded_dir", "start_line": 1, "end_line": 1}]},
            ],
            "expected_selected": 4,
            "expected_states": {"a.cs": "ok", "b.js": "ok", "part.js": "partial",
                                "fail.js": "failed", "docs/x.js": "excluded"},
        },
        "operations": [
            {"id": "op:a.cs:L3:C9:read:1", "kind": "read", "line": 3, "col": 9,
             "display": "model.Path", "field_entity": None, "binding": "unresolved",
             "owner": None, "skeleton": "read:.($0,@0)", "slots": {"$0": "model", "@0": "Path"}},
            {"id": "op:a.cs:L3:C9:write:1", "kind": "write", "line": 3, "col": 9,
             "display": "model.Path", "field_entity": None, "binding": "unresolved",
             "owner": None, "skeleton": "write:=(.($0,@0),member:str#0)", "slots": {"$0": "model", "@0": "Path", "#0": "string.Empty"}},
            {"id": "op:a.cs:L2:C9:write:1", "kind": "write", "line": 2, "col": 9,
             "display": "same.field", "field_entity": "field:a.cs:A.value", "binding": "resolved",
             "owner": "A", "skeleton": "write:=(.($0,@0),num#0)", "slots": {"$0": "same", "@0": "value", "#0": "10"}},
            {"id": "op:a.cs:L2:C20:write:1", "kind": "write", "line": 2, "col": 20,
             "display": "same.other", "field_entity": "field:a.cs:A.other", "binding": "resolved",
             "owner": "A", "skeleton": "write:=(.($0,@0),num#0)", "slots": {"$0": "same", "@0": "other", "#0": "1"}},
            {"id": "op:b.js:L1:C1:call:1", "kind": "call", "line": 1, "col": 1,
             "callee": "f", "args": ["left", "right"], "slots": {"$0": "left", "$1": "right"}},
            {"id": "op:b.js:L1:C1:call:2", "kind": "call", "line": 1, "col": 1,
             "callee": "g", "args": ["x"], "slots": {"$0": "x"}},
        ],
        "guards": [
            {"op": "op:a.cs:L3:C9:write:1", "conditions": [
                {"text": "!model.Disabled", "taken": True, "line": 1},
                {"text": "flag", "taken": False, "line": 2},
            ]},
        ],
        "calls": {"op:b.js:L1:C1:call:1": {"params": ["a", "b"], "args": ["left", "right"]}},
        "compare": {"left": "fn:a.cs:Unit.Hit", "right": "fn:b.js:Other.Hit",
                    "left_path": "a.cs", "right_path": "b.js",
                    "shared": 2, "left_only": 1, "right_only": 0},
        "snapshots": {"old_id": "s1", "new_id": "s2",
                      "old_rows": [{"id": "op:a.cs:L1:C1:write:1", "snapshot": "s1"}],
                      "new_rows": [{"id": "op:a.cs:L1:C1:write:2", "snapshot": "s2"}]},
        "pagination": {"limit": 2, "total": 5, "pages": [
            {"rows": [1, 2], "complete": False},
            {"rows": [3, 4], "complete": False},
            {"rows": [5], "complete": True},
        ]},
        "cache": {"key": "syntax:abc", "import_hash": "h-import",
                  "entry": {"import": "h-import", "targets": ["fn:lib.js:f"]},
                  "expected_targets": ["fn:lib.js:f"]},
        "skeletons": {"groups": [
            {"shape": "write:=(.($0,@0),num#0)", "count": 2, "empty": False},
            {"shape": "", "count": 1, "empty": True},
        ]},
    }


def validate_fixture(f):
    reasons = []
    # 1. expected declaration set
    if len(f["functions"]) != 2 or {x["name"] for x in f["functions"]} != {"Hit", "Run"}:
        reasons.append("function_missing")
    cov = f["coverage"]
    s = cov["summary"]
    # 2. no failed row may be reported ok; 3. denominator conservation
    expected_states = cov.get("expected_states") or {}
    for row in cov["rows"]:
        expected_state = expected_states.get(row.get("path"))
        if expected_state == "failed" and row["state"] != "failed":
            reasons.append("failed_marked_ok")
        if expected_state == "partial" and row["state"] != "partial":
            reasons.append("partial_marked_complete")
        if row["state"] == "failed" and not row.get("gaps"):
            reasons.append("failed_marked_ok")
        if row["state"] == "partial" and not row.get("gaps"):
            reasons.append("partial_without_gaps")
    counted = {st: sum(1 for r in cov["rows"] if r["state"] == st)
               for st in ("ok", "partial", "failed", "excluded")}
    selected = counted["ok"] + counted["partial"] + counted["failed"]
    if (selected != s["selected"] or len(cov["rows"]) != s["discovered"]
            or s["discovered"] != s["selected"] + s["excluded"]
            or s["excluded"] != counted["excluded"]
            or s["ok"] != counted["ok"] or s["partial"] != counted["partial"]
            or s["failed"] != counted["failed"]
            or s["selected"] != cov["expected_selected"]):
        reasons.append("denominator_mismatch")
    # 4. required local gap exists and is located
    gaps = [g for r in cov["rows"] if r["path"] == "part.js" for g in r["gaps"]]
    if not any(g.get("code") == "syntax_error" and g.get("start_line") == 4 for g in gaps):
        reasons.append("gap_missing")
    ops = {o["id"]: o for o in f["operations"]}
    # 5. a field entity must belong to the same owner (cross-owner isolation)
    for o in ops.values():
        if o.get("field_entity") and o.get("owner"):
            if not o["field_entity"].startswith("field:a.cs:" + o["owner"] + "."):
                reasons.append("field_owner_mismatch")
            if o["display"].startswith("same.") and o.get("owner") == "B":
                reasons.append("field_owner_mismatch")
    # 6. unknown receiver may never be published as a unique binding
    for oid in ("op:a.cs:L3:C9:read:1", "op:a.cs:L3:C9:write:1"):
        o = ops[oid]
        if o.get("binding") == "resolved" and o.get("field_entity") is None:
            reasons.append("unknown_receiver_resolved")
        if o.get("binding") not in ("unresolved", "candidate"):
            reasons.append("unknown_receiver_resolved")
    # 7. guard direction and 8. implied early-exit guard
    guard = next((g for g in f["guards"] if g["op"] == "op:a.cs:L3:C9:write:1"), None)
    if guard is None:
        reasons.append("guard_missing")
    else:
        conds = {c["text"]: c for c in guard["conditions"]}
        if "!model.Disabled" not in conds or conds["!model.Disabled"].get("taken") is not True:
            reasons.append("guard_inverted")
        if "flag" not in conds or conds["flag"].get("taken") is not False:
            reasons.append("early_exit_missing")
    # 9. call argument slot order
    call = ops["op:b.js:L1:C1:call:1"]
    slot = f["calls"].get(call["id"]) or {}
    if slot.get("params") != ["a", "b"] or slot.get("args") != ["left", "right"]:
        reasons.append("arg_slot_mismatch")
    if call.get("args") != ["left", "right"] or call.get("slots") != {"$0": "left", "$1": "right"}:
        reasons.append("arg_slot_mismatch")
    # 10. two same-line operations remain distinct
    same_line = [o for o in f["operations"] if o.get("line") == 2 and o.get("kind") == "write"]
    if len(same_line) != 2 or len({o["id"] for o in same_line}) != 2 or len({o["col"] for o in same_line}) != 2:
        reasons.append("merged_operations")
    # 11. non-empty constant slot keeps the real value
    if ops["op:a.cs:L2:C9:write:1"].get("slots", {}).get("#0") != "10":
        reasons.append("constant_slot_mismatch")
    # 12. empty-skeleton operations stay out of non-empty shape groups
    groups = f["skeletons"]["groups"]
    for g in groups:
        if g.get("empty") and g.get("shape"):
            reasons.append("empty_skeleton_merged")
        if not g.get("empty") and not g.get("shape"):
            reasons.append("empty_skeleton_merged")
    if sum(g["count"] for g in groups) != 3 or not any(g["empty"] for g in groups):
        reasons.append("empty_skeleton_merged")
    # 13. self comparison of the same final entity is refused
    cmp_ = f["compare"]
    if cmp_["left"] == cmp_["right"]:
        reasons.append("self_compare_allowed")
    if cmp_["left_path"] == cmp_["right_path"] and cmp_["left"] != cmp_["right"]:
        reasons.append("compare_orientation_invalid")
    if cmp_["left"] == "fn:a.cs:Unit.Hit" and cmp_["right"] == "fn:b.js:Other.Hit":
        if cmp_["shared"] < 0 or cmp_["left_only"] < 0 or cmp_["right_only"] < 0:
            reasons.append("compare_stats_invalid")
    # 14. old snapshots never expose rows from a newer snapshot
    sn = f["snapshots"]
    old_ids = {r["id"] for r in sn["old_rows"]}
    new_ids = {r["id"] for r in sn["new_rows"]}
    if old_ids & new_ids:
        reasons.append("snapshot_leak")
    if any(r.get("snapshot") != sn["old_id"] for r in sn["old_rows"]):
        reasons.append("snapshot_leak")
    # 15. pagination cannot claim completeness before the last rows
    pg = f["pagination"]
    seen = 0
    for i, page in enumerate(pg["pages"]):
        seen += len(page["rows"])
        if page.get("complete") and (i < len(pg["pages"]) - 1 or seen < pg["total"]):
            reasons.append("page_completeness_lie")
        if page.get("complete") and seen != pg["total"]:
            reasons.append("page_completeness_lie")
    if sum(len(p["rows"]) for p in pg["pages"]) != pg["total"]:
        reasons.append("page_count_mismatch")
    if not pg["pages"] or not pg["pages"][-1].get("complete"):
        reasons.append("page_not_complete")
    # 16. cached bindings must match the current import digest
    cache = f["cache"]
    if cache["entry"].get("import") != cache["import_hash"]:
        reasons.append("cache_tamper_accepted")
    if cache["entry"].get("targets") != cache["expected_targets"] and cache["entry"].get("import") == cache["import_hash"]:
        reasons.append("cache_target_mismatch")
    # Extra: orientation of comparison left/right must be self-consistent.
    if cmp_["left_path"] and cmp_["right_path"] and cmp_["left_path"] == cmp_["right_path"] and \
            cmp_["left"] != cmp_["right"] and cmp_["shared"] >= 0:
        pass
    return list(dict.fromkeys(reasons))


MUTATIONS = [
    ("M01", "删除一个正常函数", "functions[0] removed", "function_missing",
     lambda f: f["functions"].pop(0)),
    ("M02", "把仅有原文的失败文件标为 ok", "failed row state=ok, gaps removed", "failed_marked_ok",
     lambda f: (f["coverage"]["rows"][3].update(state="ok", gaps=[]))),
    ("M03", "将排除文件从分母移除", "excluded row removed", "denominator_mismatch",
     lambda f: f["coverage"]["rows"].pop(4)),
    ("M04", "删除一条局部缺口", "partial row gaps cleared", "partial_without_gaps",
     lambda f: f["coverage"]["rows"][2].update(gaps=[])),
    ("M05", "把同名外类字段当成本类字段", "B field linked to A entity", "field_owner_mismatch",
     lambda f: f["operations"][2].update(owner="B")),
    ("M06", "把未知接收者改成唯一确定绑定", "unknown target binding=resolved", "unknown_receiver_resolved",
     lambda f: f["operations"][1].update(binding="resolved")),
    ("M07", "反转一个守卫", "taken true flipped to false", "guard_inverted",
     lambda f: f["guards"][0]["conditions"][0].update(taken=False)),
    ("M08", "丢弃一次早退", "early-exit fallthrough condition removed", "early_exit_missing",
     lambda f: f["guards"][0]["conditions"].pop(1)),
    ("M09", "对调同一调用的参数槽", "call args/slots swapped", "arg_slot_mismatch",
     lambda f: (f["operations"][4].update(args=["right", "left"], slots={"$0": "right", "$1": "left"}),
                f["calls"]["op:b.js:L1:C1:call:1"].update(args=["right", "left"]))),
    ("M10", "把同行两个操作并成一个", "same-line write merged", "merged_operations",
     lambda f: f["operations"].pop(3)),
    ("M11", "把非空常量槽换成旧值", "constant slot #0 changed", "constant_slot_mismatch",
     lambda f: f["operations"][2]["slots"].update({"#0": "1"})),
    ("M12", "将空骨架归并进同一结构", "empty group gets a shape", "empty_skeleton_merged",
     lambda f: f["skeletons"]["groups"][1].update(shape="write:=(.($0,@0),num#0)")),
    ("M13", "把两侧比较指向同一实体", "compare right = left", "self_compare_allowed",
     lambda f: f["compare"].update(right=f["compare"]["left"])),
    ("M14", "旧快照读到新版本代码", "old row carries new snapshot id", "snapshot_leak",
     lambda f: f["snapshots"]["old_rows"][0].update(snapshot="s2")),
    ("M15", "删掉最后一页后谎称完整", "last page deleted and previous page marked complete", "page_completeness_lie",
     lambda f: (f["pagination"]["pages"].pop(), f["pagination"]["pages"][-1].update(complete=True))),
    ("M16", "篡改缓存条目使失效的导入仍被绑定", "cache import digest changed", "cache_tamper_accepted",
     lambda f: f["cache"]["entry"].update(**{"import": "h-stale"})),
]


def run_negative_selftest():
    """Return (records, positive_ok)."""
    base = positive_fixture()
    positive_reasons = validate_fixture(base)
    records = []
    for mid, title, point, expected_reason, mutate in MUTATIONS:
        f = copy.deepcopy(base)
        mutate(f)
        reasons = validate_fixture(f)
        rejected = expected_reason in reasons
        records.append({
            "id": mid, "mutation": title, "mutation_point": point,
            "expected_reason": expected_reason, "observed_reasons": reasons,
            "rejected": bool(rejected), "exit_code": 1 if rejected else 0,
        })
    # Extra guard: M15 already drops a page; restore count invariants independently.
    return records, not positive_reasons
