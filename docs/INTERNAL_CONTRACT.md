# CodeAtlas 内部接口契约（v1）

本文件是并行开发的唯一数据形状基准。后端、汇编前端、补义引擎和 Web 工作台都按此契约工作；字段名使用 `snake_case`，面向用户的文案使用中文。

## 1. 版本与规则

- 应用版本：`1.0.0`
- 快照 `schema_version`：`1`
- 分析器版本：`ca-2026.12.14`
- 规则版本：`rules-v0.3`
- 默认数据库：`data/codeatlas.sqlite3`
- 默认监听：`127.0.0.1:8765`

## 2. 快照（snapshot）形状

`GET /api/bootstrap` 返回的 `snapshot`、`POST /api/rebuild` 返回的 `snapshot` 都遵循此形状。**装饰字段**（`annotations`、`effective_labels`）由 API 层根据当前有效批注实时计算，不写回原始快照。原始快照存于 SQLite，保证原子发布与回滚。

```jsonc
{
  "schema_version": 1,
  "id": "snap_000001_ab12cd34",
  "seq": 1,
  "label": "初始完整构建",
  "status": "published",             // published | failed
  "is_current": true,
  "created_at": "2026-12-23T08:00:00+08:00",
  "published_at": "2026-12-23T08:00:01+08:00",
  "parent_id": null,
  "source_hash": "…",
  "analysis_version": "ca-2026.12.14",
  "rules_version": "rules-v0.3",
  "workspace": {"name": "CodeAtlas 示例工作区", "root_name": "代码可读性改良", "description": "…"},
  "stats": {
    "files": 0, "entities": 0, "functions": 0, "fields": 0, "relations": 0,
    "claims": 0, "operations": 0, "unknowns": 0, "assembly_builds": 0,
    "languages": ["python", "c", "assembly", "ir"],
    "model_requests": 0, "candidate_names": 0
  },
  "files": [{
    "id": "file:examples/dispatch.py", "path": "examples/dispatch.py",
    "language": "python", "role": "example", "title": "dispatch.py",
    "lines": 52, "hash": "…", "size": 1234, "content": "…",
    "build_ids": []
  }],
  "builds": [{
    "id": "arm64-o2", "label": "ARM64 · O2", "architecture": "arm64",
    "optimization": "O2", "file_id": "file:fixtures/asm/arm64_O2.s",
    "listing_file_id": "file:fixtures/asm/arm64_O2.lst",
    "object_hash": "1349ea28647f…", "object_hash_short": "1349ea28647f",
    "source_file_id": "file:dispatch.c", "source_hash": "aa968b2dd8a1…",
    "compiler": "Apple clang version 21.0.0 …",
    "flags": "-std=c17 -target arm64-apple-macos13 -O2",
    "section": "__TEXT,__text", "is_default": false,
    "functions": [{"name": "same_result", "entity_id": "asm:arm64-o2:same_result",
                   "entry_address": 68, "entry_hex": "0x44"}]
  }],
  "entities": [
    // 函数
    {
      "id": "fn:examples/dispatch.py:twice", "kind": "function",
      "name": "twice", "qualified_name": "examples/dispatch.py::twice",
      "path": "examples/dispatch.py", "file_id": "file:examples/dispatch.py",
      "language": "python", "domain": "int",
      "span": {"start_line": 4, "start_col": 1, "end_line": 5, "end_col": 14,
               "start_offset": 0, "end_offset": 0},
      "signature": "(x: int) -> int",
      "params": [{"name": "x", "kind": "num", "type": "int"}],
      "return_kind": "num", "status": "modeled", "result": "(x * 2)",
      "normal_return": "(x * 2)", "summary": "正常返回 x * 2。",
      "behavior_tags": ["returns_double", "pure_candidate", "expression"],
      "structure_tags": ["arithmetic", "no_branch"],
      "metrics": {"cyclomatic": 1, "branches": 0, "calls": 0, "external_calls": 0,
                  "reads": 0, "writes": 0, "unknowns": 0, "lines": 2},
      "call_count": 0, "caller_count": 2, "is_entry_candidate": true,
      "build_id": null, "architecture": null, "optimization": null,
      "entry_address": null, "entry_hex": null
    },
    // 汇编函数：id 形如 asm:<build_id>:<symbol>；path 为汇编文件路径；span.address 为十进制字节偏移
    {
      "id": "asm:arm64-o2:same_result", "kind": "function", "name": "same_result",
      "qualified_name": "arm64-o2::same_result", "path": "fixtures/asm/arm64_O2.s",
      "file_id": "file:fixtures/asm/arm64_O2.s", "language": "assembly", "domain": "u32",
      "span": {"start_line": 49, "start_col": 1, "end_line": 63, "end_col": 16,
               "address": 68, "address_hex": "0x44", "section": "__TEXT,__text"},
      "signature": "(w0, w1) -> w0", "params": [{"name": "flag", "kind": "bool", "register": "w0"},
                                                {"name": "x", "kind": "num", "register": "w1"}],
      "return_kind": "num", "status": "modeled", "result": "(x * 2)",
      "normal_return": "(x * 2)", "summary": "…",
      "behavior_tags": ["returns_double", "conditional_target", "tail_transfer"],
      "structure_tags": ["select", "indirect_transfer"],
      "metrics": {"cyclomatic": 2, "branches": 0, "calls": 0, "external_calls": 0,
                  "reads": 0, "writes": 0, "unknowns": 0, "lines": 12},
      "call_count": 0, "caller_count": 0, "is_entry_candidate": true,
      "build_id": "arm64-o2", "architecture": "arm64", "optimization": "O2",
      "entry_address": 68, "entry_hex": "0x44"
    },
    // 字段
    {"id": "field:examples/health/state.py:PlayerState.field_18", "kind": "field",
     "name": "field_18", "qualified_name": "PlayerState.field_18",
     "owner_type": "PlayerState", "owner_id": "type:examples/health/state.py:PlayerState",
     "path": "examples/health/state.py", "file_id": "file:examples/health/state.py",
     "language": "python", "domain": "int", "type": "int", "span": {…},
     "summary": "PlayerState 的字段声明", "behavior_tags": [], "structure_tags": []},
    // 类型
    {"id": "type:examples/health/state.py:PlayerState", "kind": "type", "name": "PlayerState",
     "qualified_name": "examples/health/state.py::PlayerState", "path": "…", "file_id": "…",
     "language": "python", "span": {…}, "summary": "…", "fields": ["field:…"], "behavior_tags": [], "structure_tags": []},
    // 文件与目录（用于 CONTAINS 关系，与函数共享同一套实体编号）
    {"id": "file:examples/dispatch.py", "kind": "file", "name": "examples/dispatch.py",
     "qualified_name": "examples/dispatch.py", "path": "examples/dispatch.py", "file_id": "file:examples/dispatch.py",
     "language": "python", "span": {…}, "summary": "文件", "behavior_tags": [], "structure_tags": []},
    {"id": "dir:examples", "kind": "directory", "name": "examples", "qualified_name": "examples",
     "path": "examples", "file_id": null, "language": null, "span": null, "summary": "目录", "behavior_tags": [], "structure_tags": []}
  ],
  "relations": [{
    "id": "rel:…", "type": "CALLS", "source": "op:…", "target": "fn:…:apply",
    "label": "调用 apply", "certainty": "proved",   // proved | conditional | possible | candidate | unknown
    "span": {…}, "condition": ["flag"], "scope": {"entry": "fixed", "build_id": null},
    "qualifiers": {"call_kind": "direct"},
    "evidence_ids": ["claim:…"]
  }],
  "operations": [{
    "id": "op:examples/dispatch.py:L17:C12:call:1", "kind": "call",
    "entity_id": "fn:examples/dispatch.py:apply", "function": "apply",
    "path": "examples/dispatch.py", "file_id": "file:examples/dispatch.py",
    "language": "python", "span": {…}, "line": 17, "col": 12,
    "label": "调用 rule(x)", "detail": "外部回调 rule(x)",
    "condition": [], "strength": "conditional", "evidence_ids": ["claim:…"],
    // call 专属
    "callee_name": "rule", "callee_entity": null,
    "targets": [{"entity_id": "fn:…:twice", "name": "twice", "condition": ["flag"], "certainty": "conditional"}],
    "target_closure": "conditional",        // closed | conditional | open
    "call_kind": "direct",                  // direct | callback | indirect | tail_call | unknown
    "result": "$r1", "effect": true, "args": ["x"], "param_map": {"x": "x"},
    "binding_scope": {"entry": "fixed", "context": "specialized"},
    "address": null, "address_hex": null, "build_id": null,
    // read / write 专属
    "location": null,                       // {"key": "PlayerState.field_18", "entity_id": "field:…"}
    "field_entity": null, "value": null, "old_value": null, "new_value": null,
    "role_labels": []                       // 装饰：如 [{"index": 0, "label": "候选 health（更新前值）", "annotation_ids": ["ann_…"]}]
  }],
  "claims": [{
    "id": "claim:…", "subject": "fn:examples/dispatch.py:keep_effect", "subject_type": "function",
    "predicate": "normal_return", "predicate_label": "正常返回值",
    "value": "0", "summary": "正常返回零",
    "strength": "proved",                  // proved | conditional | observed | candidate | unknown | conflict
    "quantifier": "all",                   // all | exists | possible | single | unknown
    "coverage": "closed",                  // closed | partial | unknown
    "scope": {"entry": "keep_effect", "domain": "int", "preconditions": []},
    "observables": ["normal_return"],      // normal_return | external_calls | writes | exceptions | termination | machine_state
    "basis": "rule",                       // source | rule | derivation | contract | observation | annotation | model
    "evidence": [{"kind": "source", "ref": "examples/dispatch.py:37-48", "label": "入口定义",
                  "span": {…}, "entity_id": "fn:…"},
                 {"kind": "rule", "ref": "B03", "label": "乘零消去值依赖，保留求值动作",
                  "span": null, "entity_id": null}],
    "assumptions": ["精确整数域"],
    "unknowns": ["回调 rule 的外部写入、异常与终止性未知"],
    "counterexamples": [],                 // [{"inputs": "…", "difference": "…"}]
    "lifecycle": "active", "derived_from": []
  }],
  "structure": {
    "families": [{
      "id": "family:clamp-decrement", "title": "钳位扣减（下界 0）", "kind": "behavior_pattern",
      "confidence": "candidate", "rule": "F02/F11",
      "shared_summary": "读取字段旧值，对非负扣减量做下界为零的截断减法，并写回同一字段。",
      "members": [{"entity_id": "fn:…:update_health", "name": "update_health", "path": "…",
                   "line": 14, "shared": ["…"], "differences": ["字段：PlayerState.field_18", "外部线索：health_bar"]}],
      "notes": "共享的只是计算说明；名称按字段范围分别传播。"
    }],
    "similar_pairs": [{"source": "fn:…", "target": "fn:…", "score": 0.82,
                       "dimensions": {"operations": 0.9, "adjacency": 0.8, "control": 0.7, "effects": 0.9},
                       "shared": ["…"], "differences": ["…"]}],
    "hubs": {"functions": [{"entity_id": "fn:…:apply", "name": "apply", "in_degree": 5, "out_degree": 1}],
             "fields": [{"entity_id": "field:…", "name": "field_18", "readers": 2, "writers": 2}]}
  },
  "capabilities": [{"id": "python", "title": "Python 前端", "level": "支持子集",
                    "supported": ["顶层函数", "局部赋值", "条件返回", "算术/布尔", "对象字段读写"],
                    "limitations": ["循环、异常处理等仅定位并标未知"]}],
  "diagnostics": [{"severity": "warning", "code": "unsupported-loop", "path": "…", "line": 12, "message": "…"}],
  "rebuild": {"mode": "full", "duration_ms": 120, "reused_functions": 0, "analyzed_functions": 62, "cache_hits": 0},
  // ---- API 装饰字段（不落库）----
  "annotations": [ /* 对当前快照有效的批注，见 §4 */ ],
  "effective_labels": {
    "entities": {
      "field:…PlayerState.field_18": {
        "display_name": "health",           // 冲突时为 null
        "original_name": "field_18", "kind": "candidate", "source": "model",
        "confirmed": false, "has_conflict": false,
        "display_name_zh": "生命值", "aliases": ["血量", "生命值"],
        "annotation_ids": ["ann_…"]
      }
    },
    "operations": {
      "op:…": {"field_label": "候选 health", "role_labels": [{"index": 0, "label": "候选 health（更新前值）"}], "annotation_ids": ["ann_…"]}
    }
  }
}
```

### 2.1 实体编号稳定性

- 文件：`file:<workspace 相对路径>`
- 目录：`dir:<workspace 相对路径>`
- 源码函数：`fn:<path>:<name>`
- 汇编函数：`asm:<build_id>:<symbol>`（`symbol` 不含前导下划线）
- 类型：`type:<path>:<name>`；字段：`field:<path>:<Owner>.<field>`
- 操作：`op:<path>:L<line>:C<col>:<kind>:<n>`；汇编：`op:asm:<build_id>:<symbol>:<address_hex>:<kind>:<n>`
- 关系：`rel:<type>:<source>:<target>:<short-hash>`
- 结论：`claim:<subject>:<predicate>:<scope-entry-or-general>:<short-hash>`

编号不包含显示名、批注或模型结果；显示名变化不能改变实体 ID。

### 2.2 关系类型

`CONTAINS`（容器→成员）、`DECLARES`（文件/类型→声明）、`REFERS_TO`（操作/函数→被引用声明）、`CALLS`（调用点→本地目标）、`MAY_CALL`（调用点→开放候选/未知）、`TRANSFERS_TO`（汇编转移→目标函数）、`READS` / `WRITES`（操作→字段）、`BINDS`（调用点→目标函数，`qualifiers.param_map`）、`RETURNS_TO`（被调函数→调用点）、`MAPS_TO`（汇编函数→源码函数，`scope.build_id`）、`EQUIV_FOR`（成员→代表，限定观察项与域）、`SIMILAR_TO`（相似邻居）、`MEMBER_OF`（成员→结构族）、`OBSERVED_AT`（关系/结论→运行事件，运行时从 observations 叠加，不写入静态快照）。

`scope.entry` 与 `condition` 必须保留；同一调用点在 `fixed` / `choice` / `same_result` 下有不同边时，不能混拼路径。

**语法候选（第二阶段补充，向后兼容）**：语义求值未覆盖的 Python 函数/方法/嵌套体仍登记为 `kind=function`、`status=unknown`、`behavior_tags` 含 `structural_only` 的实体；它们与顶层未建模函数上的调用点可带 `syntactic=true`、`strength=candidate`、`target_closure=open`、`callee_name/callee_expr`，目标候选写进 `targets` 并以 `CALLS`（局部定义/显式导入）或 `MAY_CALL`（模块属性/唯一全局名启发式）关系发布。此类关系的 `certainty` 为 `candidate`，`qualifiers` 至少含 `binding`、`verified=false`、`syntactic=true`，不得被当作已证运行时绑定、数值等价依据或传播到其他实体的证明。矩阵/验收中对“候选调用位置”的计数必须与已证调用分列。

**哈希校验（第二阶段补充）**：`builds[].source_hash`/`object_hash` 是从实际文件重算的值；`manifest_source_hash`/`manifest_object_hash` 保存清单声明；`source_hash_matches`、`object_hash_matches`、`source_verified` 记录核对结果。只有 `source_verified=true` 才可携带源码签名并发布 `MAPS_TO`；失配发布 `asm-source-hash-mismatch` / `asm-object-hash-mismatch` 诊断，保留独立汇编分析。无 listing 的汇编操作 `address/address_hex` 为 `null`，操作 ID 使用文件/函数/行/序号键，不生成伪地址。

### 2.3 可选扩展：vg-1 值/状态版本（v0.3 第一批）

`snapshot.value_versions` 是可选块；旧快照没有该键，网关/检索必须报告 `status: "not_recorded"`，不得解释为零访问。已记录时：

```jsonc
"value_versions": {
  "schema": "vg-1", "status": "recorded",
  "counts": {"values": 661, "states": 734, "locations": 388,
             "uses": 595, "defs": 422, "reads": 686, "writes": 382, "flows_to": 298},
  "builds": [{"build_id": "arm64-o0", "architecture": "arm64", "optimization": "O0",
              "function": "sum", "values": 7, "states": 8, "locations": 5}],
  "note": "仅入口函数自身符号路径；未记录/未建模路径不发布，也不等于无访问。"
}
```

- 实体 `kind: "storage_location"`：`id: "loc:asm:<build>:<fn>:reg:<canon>"` 或 `...:stack:<offset>:<size>`；字段 `space(register|stack)`、`register`、`offset`、`size`、`width`、`function_entity_id`、`build_id`。
- 实体 `kind: "value_version"`：`id: "val:asm:<build>:<fn>:<token>"`（`token` 如 `v4`），`value_kind`（`entry|definition|partial_definition|memory_read|read_unknown|call_result|stored_value`）、`value`、`width`、`status`（`modeled|unknown`）、`segments`、`derived_from`、`defined_by_operation/line`、`guards`。`segments` 为 `[{start,end,source,role}]` 的位段覆盖：`source` 是定义值 token、`"zero"` 或 `"unknown"`，`role` 标明 `definition/zero_extend/preserved/entry/memory/uninitialized`。
- 实体 `kind: "state_version"`：`id: "state:asm:<build>:<fn>:<token>"`（`s4`），`location_id`、`version`（同一位置递增）、`state_kind(entry|write)`、`content_value_id/content_token`（可空）、`status`、`defined_by_operation/line`、`guards`。
- 关系：`DEFINES`(op→value)、`USES`(op→value，`qualifiers.input_slot` 按读取顺序，两个槽分别成边)、`FLOWS_TO`(value→value，`qualifiers.via/segments`)、`READS`(op→location，`qualifiers.state/value/bits`)、`WRITES`(op→location，`qualifiers.state_in/state_out/value/bits`)、`STATE_IN`(op→state)、`STATE_OUT`(op→state)、`VERSION_OF`(state→location)、`CONTENT`(state→value)。`scope` 至少带 `entry/build_id`，读写在 `guards` 下条件成立；`certainty` 为 `proved/conditional/unknown`。
- 覆盖限制：只发布入口函数自身符号路径上的寄存器与私有定长栈槽；内联被调函数由各自入口记录。无任意指针/堆对象/别名/重叠字节/生命周期/并发/原子/设备/循环合流/异常出口/入口出口净变化。
- 查询：`codeatlas.valuegraph.trace_value(snapshot, token_or_id, build_id=, function=, direction=)`、`trace_location(...)`、`function_value_graph(...)`、`extension_status(snapshot)`；`search_snapshot` 的 `value_versions` 意图识别“逻辑摘要 / 原始访问 / 值版本 / 使用了 vN / 来源 / 下游”，返回 `kind` 为 `value_version|state_version|storage_location|operation|function` 的结果并带 `token/segments/operation_id` 等扩展字段。

### 2.4 可选扩展：ca-ownership-1 逻辑归属与路径上下文

`snapshot.ownership` 是可选块。旧快照缺失时 `status: "not_recorded"`，查询返回未记录说明，不当作“没有上层/成员”。清单文件通过 `codeatlas.config.json` 的 `ownership_files`（路径字符串或 `{path}`）显式导入，文件以 `role:"ownership"` 记录、不进入源码解析，不执行。

```jsonc
// 清单 schema=ca-ownership-1（可多文件、任意导入顺序）
{
  "schema": "ca-ownership-1",
  "view": {"id": "function_map", "title": "功能地图"},
  "groups": [{"id": "client", "name": "客户端"},
             {"id": "login", "name": "登录", "parent": "client"}],
  "memberships": [{"id": "login-request", "upper": "login",
                   "member": {"path": "examples/ownership/network/request.py", "symbol": "request"},
                   "category": "功能归属", "evidence": [{"id": "ev:shared-contract", "label": "..."}]}],
  "context_notes": [{"id": "login-session", "upper": "login",
                     "member": {"path": "examples/ownership/network/request.py", "symbol": "request"},
                     "note": "登录路径：校验并续期会话令牌", "evidence": [{"id": "ev:login-doc", "label": "..."}]}]
}
```

- 实体：`kind:"group"`，`id:"group:<view>:<gid>"`，字段 `view_id`、`group_id`、`supports`、`aliases`；`kind:"context_note"`，`id:"note:ownership:<view>:<note_id>"`（发生显式编号冲突时隔离为 `<note_id>~conflict~k`），字段 `view_id`、`upper_id`（共享为 null）、`member_id`、`context_scope`（`upper|shared`）、`note`、`evidence`、`supports`、`source_note_id`。无实体的单值 `parent_id`/“主归属”字段。未声明 ID 的说明规范化为 `auto:<manifest>:note:<n>`，不同清单不合并。
- 关系：每个上层→成员/子组一条 `CONTAINS`，`scope={"view_id","category"}`，`qualifiers={"containment_kind":"logical_group","view_id","category","supports":[{manifest,declaration,evidence?}],"hierarchy_sources":["parent"|"membership"],"categories":[...]}`；成员类别默认 `功能归属`、层级类别 `功能分组`。等价成员引用（实体 ID / `{path,symbol}` / `{entity_id}`）先解析为同一 member 实体，再合并全部 supports/evidence；直接上层按上层实体去重。`REFERS_TO`（note→member）`scope` 带 `view_id/context_scope/context_upper`。归属边不生成操作、调用点或执行路径。
- 环：全部组间逻辑 `CONTAINS`——来自 `parent` 或 memberships 的组目标——统一按视图、按确定顺序检查可达性；成环候选仍写为关系，`certainty:"conflict"`、`qualifiers.hierarchy_conflict=true`、`conflict_reason`、`hierarchy_sources`，并列入 `ownership.conflicts` 与 `ownership-hierarchy-cycle` 诊断；有效上层/路径查询排除 `conflict`。`CALLS/MAY_CALL/REFERS_TO` 等调用/引用/递归关系不参与，调用数不变。显式同号说明冲突记 `ownership-note-id-conflict` 诊断，不同声明隔离为独立说明，不共享证据。
- `snapshot.ownership`：`{schema, status, views, conflicts:[{view_id,parent,child,reason,supports,sources}], note_conflicts:[...], manifest_paths, counts:{groups,hierarchy_edges,memberships,context_notes,hierarchy_conflicts,note_id_conflicts}, note}`。
- 查询模块 `codeatlas.ownership`：`ownership_info`、`direct_uppers(snapshot, member_id, view_id=, excluded_edge_ids=)`、`group_members`、`paths_to(snapshot, member_id, view_id=, from_id=, excluded_edge_ids=, max_paths=, max_depth=)` / `paths_bundle`（返回路径与完整性元数据）、`context_view(...)`、`resolve_node`。`paths_to` 每条路径含 `view_id/node_ids/edge_ids/path_key/supports/evidence`，同一成员实体可出现于多条路径；`path_key = "v:<view>|e:<ordered relation ids>"`，不含显示名。`from_id` 先限定起点再限制数量/深度；同一显式起点下去重共享后缀，原完整路径列在 `upstream_paths`（`upstream_path_count`）。`context_view.summary` 含 `complete,truncated,limit,max_depth,depth_truncated,truncation_reason,continuation,direct_upper_count,path_count,returned_path_count,shared_note_count,view_shared_evidence_count,cross_view_shared_evidence_count,shared_evidence,shared_notes,views`。
- 视图/说明/证据隔离：无 `view_id` 时 `paths_to/context_view/direct_uppers` 返回多个视图的路径与直接上层，每条路径携带自己的 `view_id`；说明必须同视图且（共享说明 `upper_id=null` 或 `upper_id` 在路径节点中）才纳入。`evidence[]` 含 `paths,sources,views,count,path_count,shared,view_shared,cross_view_shared`；`summary.shared_evidence` 为多路径共同证据，`shared_notes` 仅视图内共享说明；跨视图共享证据另列 `cross_view_shared_evidence`。`excluded_edge_ids` 用于撤销/排除某条归属边后的预览。
- 检索：`search_snapshot` 的 `ownership` 意图识别“直接上层 / 成员 / 功能路径 / 用途说明 / 功能上下文 / 共享组件”等线索；结果 `kind` 可为 `group`、`member`、`ownership_path`、`ownership_context`，并带 `view_id/edge_ids/path_key/node_ids/notes/evidence/upstream_paths/complete/truncated` 等。明确指定但无法解析的起点/终点返回错误与 `total=0`，不回退全图；同名多实体返回歧义（包含候选 ID），不取第一个当 proved。
- Web/API：`GET /api/ownership?snapshot_id=&member_id=&view_id=&from_id=&excluded_edge_ids=`；无 `member_id` 返回 `{status,views,members:[{id,name,view,path,direct_upper_count,views}],snapshot_id,source_hash}`，有则返回 `context_view` 加 `snapshot_id/source_hash/snapshot_seq/snapshot_label`。Explorer `OwnershipNavigator` 持久化 `{version:1,snapshot_id,source_hash,member_id,view_id,selection:{path_key,edge_ids,node_id},expanded:[{path_key,edge_ids}]}` 到 `localStorage`（key `codeatlas.ownership.nav.v1:<member>:<view>`）；跨快照按有序 `edge_ids` 重新验证，更名保留选择，删边只清理失效项。
- 验收：`/api/acceptance` 额外返回 `ownership_acceptance`，为 T01 补充 `T01-M1..M5`（**5 通过 / 0 部分 / 0 失败**）；不计入 26 项或 T27–T40 的计数。`T01-M2` Web 多路径导航通过（独立展开/折叠、面包屑切换、高亮、刷新/更名/删边后的恢复）；`T01-M4/M5` 使用真实 `go→request` 与 `recur→recur` 输入和负对照。

### 2.5 可选扩展：temporal_bases 比较基准与 T32 claims

`snapshot.temporal_bases` 是记录比较基准约定的可选元数据（旧快照缺失时读取器按无 basis 的 F02 claim 视为 `pre_store_value`，不当作零结论）：

```jsonc
"temporal_bases": {
  "schema": "temporal-bases-1", "status": "recorded",
  "canonical": ["captured_read", "pre_store_value", "entry_exit"],
  "aliases": {"pre_write": "pre_store_value"},
  "note": "设计名 pre_write 与实际线上名 pre_store_value 的兼容映射"
}
```

- `captured_read`：写回表达式中实际比较的历史读取值；读取后存在未展开调用时 F02 `strict_decrease`/`non_increasing` 仍可发布，但 `coverage="partial"`、`scope.comparison_basis="captured_read"`，不得满足默认 `pre_write` 严格下降。未使用重读不会把参与计算的旧读取换成新版本。
- `pre_store_value`：写回前紧邻状态。无未知干扰（或重新读取的新值被实际用于计算且之后无干扰）时为 `closed`；有未知调用且仍用旧值时为 `partial`/`captured_read`。`scope.comparison_basis_design="pre_write"` 标注设计名；`codeatlas.temporal.canonical_basis("pre_write") == "pre_store_value"`，`claims_by_basis(..., basis="pre_write")` 与 `pre_write_claims` 接受该别名。默认“严格下降”查询只使用 `pre_store_value` 写向结论或显式入口出口谓词，不用 captured_read 填充。
- `entry_exit`：入口状态到正常返回出口状态的净变化。`scope.comparison_basis="entry_exit"`；独立谓词 `entry_exit_strict_decrease` / `entry_exit_non_increasing`，`scope` 含 `entry_value`、`exit_value`、`entry_read_line`、`write_line`、`condition`（如 `入口值 > 0`、`d > 0`）与 `entry_exit_kind="normal_return"`。仅当函数无分支/异常、该字段首事件为 epoch=0 的入口读、末次字段写是该 F02 写、且写后无未知调用时发布；写后另有写入、入口先写、分支、写后未知调用均不发布。仅支持单一已知字段、普通整数、单一路径正常返回。
- T32 见证：入口 10、回调可能改为 1、d=2、写回 8——历史下降 2、入口→出口净下降 2；写回前若为 1 则本次写入上升 7，故事实上不发布 `pre_store_value` 严格下降。
- `codeatlas.temporal` API：`canonical_basis`、`claim_basis`、`claims_by_basis(snapshot, function=, field_entity=, basis=)`、`pre_write_claims`、`entry_exit_claims`、`temporal_metadata`。返回分组按 canonical basis；filter basis 接受设计别名 `pre_write`。旧 claim 无 `comparison_basis` 时仅 `strict_decrease`/`non_increasing` 视为 `pre_store_value`。批量读取入口出口时不会把它混入 `strict_decrease` 集合。
- **版本与字段轨迹（temporal 审计修复）**：`snapshot.field_traces` 为 `{function_entity_id: [event]}`；事件含 `seq, kind("read"|"write"|"unknown"), caller, line, col, epoch, location, object_id, owner_type, field, read_seq, read_version, value, source_op`；write 另含 `old_value, new_value, pre_write_version, post_write_version` 与（若为 F02）`f02, pattern, comparison_basis, coverage, intervening_unknown, intervening_write, version_match, possible_alias_before, old_expr, new_expr`。`source_op` 精确指向对应 read/write operation ID。
- **F02 版本校验**：`claim.scope` 增加 `location, object_id, read_seq, read_version, pre_write_version, post_write_version, version_match, possible_alias_before, source_op`；`entry_exit_*` claim 另含 `entry_read_version, entry_read_seq, final_read_version, pre_write_version, post_write_version, location, object_id, source_op`。仅当公式实际采用的字段 Val 版本等于写回前当前版本（同一对象身份）且无未知调用屏障，才发布 `pre_store_value/closed`；显式同字段写、复合赋值或别名写导致版本失配时，`strict_decrease`/`non_increasing` 降为 `captured_read/partial` 并记录 `intervening_write=true`，独立 `entry_exit` 仍可成立。写入键使用对象身份（`u=t` 共享相同 `object_id`；调用参数保留调用方对象身份），显示名才使用语法变量名；不同对象形参同类型视为可能别名，只阻断受影响的退出净变化，不给无条件结论。
- **搜索绑定**：普通写操作结果只接收 `subject==operation_id`、entry/path 相容、精确 `predicate`、canonical `pre_store_value`（legacy 无 tag F02 等价 pre_store；`pre_write` 别名兼容）的结论；`entry_exit_*` 单独分类，绝不进入 strict_decrease/non_increase/lower_bound 集合，也不计入写前严格下降。字段/函数级聚合结论不得按字段名/ID/函数名/行号移植到某个写操作；规则兜底（f02 元数据）同样检查 basis、blocked 和精确 operation。`哪里写入 fuel` 中普通后续写入不继承另一写入的零下界/非增说明。
- **T32 验收**：`acceptance_v03._t32` 缓存构建 20 个固定单字段程序（clean/hook/unused/fresh/hook_both/write_before/write_after/negative_after/set1/set8/set9/set1_unused/set1_fresh/aug/alias_mid/alias_after/inline_after/possible_alias/same_line/other_function），逐个核对 claims 的 subject/entry/predicate/coverage/basis、`field_traces` 版本与 source_op 绑定、搜索正例/负例与字段写入下界；并跑三种故意破坏对照（串换 subject、入口出口谓词改挂写前、删除覆盖写依赖及 version mismatch），全部必须被拒。分析版本 `ca-2026.12.14`。
- 验收：扩展矩阵 T27–T40 当前 T27、T28、T30、T32 通过，T29、T31 部分通过（**4 通过 / 2 部分 / 0 失败 / 8 未运行**）；T32 验收已扩展为 20 种固定构造 + 逐事件来源/时序校验 + 6 组（完整与 5 种破坏）对照。`test_t32.py` 4 项、`test_temporal_audit.py` 7 项、`test_storage_audit.py` 10 项、`test_byte_origin_audit.py` 6 项、`test_alias_lifetime_audit.py` 10 项为回归保护。

### 2.6 storage-4583e12：跨函数状态、顺序、证据身份、读取/存储分离与字节叠层

- **跨函数状态**：`_invoke_named` 用调用方的 `stale_locs`/`unknown_epoch` 初始化被调 State，正常返回时把各返回 State 的 stale 并集与最大 epoch 合并回调用方；heap 共享，局部绑定不泄漏。一层/两层辅助函数与 `from helpers import touch` 跨文件辅助函数都保留未知回调屏障；`/api` 等上层无需变化。
- **复合赋值顺序**：字段 `x.f += rhs` 先解析目标并读取左侧值（产生带版本 read 事件），再求 `rhs`（可写入同一字段），之后取写前当前状态并写入“捕获左侧值 op rhs”。`read_version` 记录左侧捕获版本，`pre_write_version` 记录 RHS 后的当前版本；`t.fuel += change(t)` 轨迹为 read(charge,10)→write(change,1)→write(charge,12)，`-=` 为 10→1→8；普通赋值 `t.fuel = change(t)` 仍为 write(change,1)→write(charge,2)。
- **证据身份**：`field_traces` 事件带 `path`；builder 关联键含 path/caller/line/col/kind/object-field location；unknown 事件映射 call op。`_resolve_fields` 现在返回全部同等强度的候选字段实体（此前只留第一个），同名跨文件 `Tank.fuel` 的 `哪里写入`/`严格下降` 查询按实体分组返回所有适用写入（或明确歧义），交换文件内容不改变结果；不再按字段名/行号串联证据。
- **读取结果 vs 存储状态**：`_write_after_read` 扫描捕获读取之后的真实 `write` 事件（含同 owner/field 的可能别名写），而非比较读取 Val 版本；两次无写读取产生不同 `read_seq/read_version` 但共享同一存储状态，F02 的 pre_store 仍为 closed。entry_exit 允许末次 F02 使用“入口读之后、无任何 write/unknown 夹在其间”的后续读取（同一存储状态），有写入或未知调用则不再算入口等价；显式覆盖/复合赋值/别名覆盖仍按版本失配降为 captured_read。
- **T30 字节叠层**：汇编 State 新增 `mem_bytes`（每字节 `known/byte/store_offset/store_size/content_token`），精确槽快路径保留；重叠写后按半开区间逐字节覆盖并小端重组，`out` 为 `memory_reconstruct` 值（每字节 8 位来源段 + `derived_from` 各写 content 值），并记录合成状态。偏移4写1、偏移5写2 后偏移4读得 513，来源按地址为 p、q、q、q；偏移0/1/8 等全部 18×2 组匹配；真正未初始化仍 `unknown` 且说明“未初始化”；部分重叠不再误标。符号写重叠时保留覆盖/未解字节说明，不猜测。
- **T29 / T31 状态（storage 审计轮）**：当时 T29 部分通过、T31 未运行；后续 byte-origin 轮新增公共 `FieldAliasStore` 四行/T32 对照与 `LifecycleModel` 合成事件验收（T31 通过，T29 仍部分），详见 §2.7。分析版本现为 `ca-2026.12.14`。

### 2.7 byte-origin-eae43f99：地址身份、读取投影、字节来源反查与 T31 生命周期模型

- **地址身份（ARM64）**：`asm_frontend._effective_addr` 仅把 SP 基址 `Addr` 与常量位移组合为栈地址；纯数值基址（`Const`/`mov x9,#8192`）不再转成 `Addr`，而是抛出 `AsmUnsupported` 并保留原操作/原因，使实体保守为 `unknown`，不会把 `SP+8192` 与常量 `8192` 误证为同址。SP 推导的地址仍按偏移/宽度/字节叠层工作；x86 常量基址继续 `unknown`。`Addr` 运算仍不把任意整数视作地址。
- **读取投影 vs 存储状态（汇编）**：`_mem_store` 为每个有效字节写入 `mem_bytes` 字段：`known/byte`、`store_offset/store_size`、`source_byte`、`write_state`（写后状态 token）、`content_token`。`_mem_load` 的精确槽/覆盖槽快路径保持一致；字节叠层命中时构造只读投影：`state_kind="composite"`（无 `op`/无 STATE_OUT/DEFINES），逐字节段 `{start,end,source,role:"memory_byte",write_state,source_byte,store_offset,store_size,known_byte}`。投影按 `(function, loc_key, [(byte,write_state,content,source_byte,known)])` 稳定缓存：同一底层状态重复读取共用 `STATE_IN` 状态，但每次读取仍生成独立 `memory_read` 结果值。未知宽读不再写入/覆盖 `mem_versions`；已有窄写状态保留，后续窄读继续 `STATE_IN` 原写。仅真正未写入的位置才建立 `entry/read_unknown`。
- **来源反查**：`valuegraph.trace_value` 返回 `contributors`：把合成状态的 content 值逐段 `write_state` 解析为原始写状态/写操作（不把读指令当写入），并给出每段 `range/source_byte/store_offset/store_size`。`FLOWS_TO` 仍从各写内容值指向重组值（用于值流），`STATE_IN→composite`、`STATE_OUT←write` 分别保留读取与写入端点；content `segments` 保留来源 token 与字节元数据。共享内容值的两次写入仍由不同 `write_state/source_byte` 区分。
- **Python 读取身份**：`engine._read_field` 统一普通属性读取与复合赋值左侧读取；每次读取分配独立 `read_seq/read_version` 并写 read 事件，读取结果与存储状态分开。`t.fuel += d` 先读目标（含 hook/可能别名写之后的新读取），再求右侧，取 RHS 后当前状态作写前版本；写入 `read_seq/read_version` 挂接该次读取。`t.fuel = t.fuel + d` 的两次读取也各自独立。
- **公共存储层 `codeatlas/storage_model.py`**：
  - `FieldAliasStore(alias="same"|"disjoint"|"unknown", refs, field, entry_value)`：对象字段状态/写入（`write` 返回每分支 `pre_value/pre_state/post_state/provider/delta/direction`）和读取（`read` 返回独立 read 结果、实际提供者，未定时按 `same_object`/`distinct_objects` 分支合并）。`t29_alias_scenarios()` 固定四行：写1读回2/1/条件；入口10、q写1、p写8（写前 +7 / −2 / 条件，历史与净 −2）；q写99、重读+2（101/12/条件）；先降到8再 q写99（首个写证明保留，净 +89/−2/条件）。这是 T29 的公共可测内核；前端尚未全部接入（T29 仍部分）。
  - `LifecycleModel`：`allocate(instance_id, site, address, layout=..., candidate_layouts=...)`、`end_lifetime`、`write`、`read`、`ambiguous_write/ambiguous_read`、`revoke_layout_mapping`、`replay`。语言级初始化字节与物理残留字节分开：同地址新生命周期首读 `uninitialized`、`value=None`，仅以 `residual_bytes/residual_from` 暴露旧实例/旧字段残留，不继承业务字段或状态证明；同分配点同时存活实例按已知地址独立；身份未定只做条件化写/读分支；未知布局保留 `offset/width/candidate fields`，`business_name=None`，撤销映射后仍保留物理偏移与候选，增量 `replay` 重建值且不保留未经证实名称。`_t31` 以合成事件验收；alias-lifetime 复审后验收改查联合条件状态并把 T31 标为**部分通过**（模型层可用，真实前端尚未派发生命周期/布局事件）。
- **T30 验收（`_t30`）**：两架构固定程序（unit0/1/5/8、pattern5、empty）仍检查数值；`_t30_unit5_provenance` 额外校验逐字节应有提供者（写状态、内容 token、源字节下标与 store_size/offset）、段覆盖恰为连续 [0,32) 无缺口/重叠、`derived_from` 为两个真实写内容、`FLOWS_TO` 从两来源到重组值、两个 `STATE_OUT` 真实写操作、合成状态的 `STATE_IN` 来自读取操作，以及 `trace_value` contributors 的写操作/范围覆盖。非法来源 token、交换来源、重叠段与删边均失败。分析版本 `ca-2026.12.14`。

### 2.8 alias-lifetime-75447b5：联合条件状态、分支证据、选择性重放与 T31 部分

- **`LifecycleModel` 联合分支**：内部 `_branches` 每项含 `condition/initialized/physical/last_choice`。`ambiguous_write(candidates, offset,width,value,op)` 过滤 `alive` 实例，按现有分支×目标克隆并实际写入 `_write_branch`；返回 `conditional/branches[{condition,target,address,offset,width,value,op,pre_value,...}]`。C=11,D=22 选写99 后直接读 C/D 得分支值 {99,11}/{22,99}；`ambiguous_read(..., same_reference=False)` 跨分支×候选列出 11/22/99，`same_reference=True` 按 `last_choice` 只给 99。确定写 C=55 在所有分支更新 C，保留条件与 D 的联合 {(55,22),(55,99)}；已结束实例 `read` 返回 `ended_lifetime`，`write` 与 `ambiguous_write` 不把其当作活动目标。`_read_branch` 在部分初始化时返回已初始化字节的 `provenance`（`byte_offset/write_op/source_byte/...`）并把未写/旧生命周期字节列入 `residual_bytes/missing_bytes`。
- **`FieldAliasStore` 分支语义**：`_merge_condition_results` 只有单分支才合并；多分支始终保留 `branches`（各自 `condition/object/state/value/provider`），仅提取所有分支共有的值和 provider。`read`/`state_of` 不再用相同值/provider 擦除对象/状态；缺失字段的 slot 视为显式未初始化（不抛 KeyError，且所有分支算完后再追加事件）；`write_branches` 用于按分支写回；操作号经 `_used_ops` 去重，显式 `op="w1"` 后自动编号不再生成 `w1`。三引用以上在构造时抛 `NotImplementedError`（完整五分区未实现，不能退回全同/全分离）。`t29_alias_scenarios` 四行输入分离：`write_q` 只指 `write:q=1`；`reread_plus` 未定分支真实写回 p 并重读出口，输入 provider 与最终 provider 分开；`reduce_then_other_write.net` 分支由最终 p 读产出且 provider 与条件对应。
- **重放/选择性撤销**：`allocate` 事件保存 `layout/candidate_layouts`；`revoke_layout_mapping` 把布局保留为候选并记 `revoke_layout` 事件；`replay` 重放分配、写、结束、条件写、撤销并恢复所有事件（含读）的操作编号空间；`revoke C` 后 C 的 `business_name=None,candidates=["fuel"]`，D 仍已知 fuel，U 保留 hp/fuel 候选；重放后新自动写 ID 不与旧 ID 冲突。
- **验收/负对照**：`_t29`/`_t31` 逐条件检查值、提供者、对象、状态、写前/写后/首写证明/联合状态/重放/撤销/已结束实例；T31 状态改 `partial`（公共模型层），T29 仍 `partial`（真实前端未接入）。`docs/review/alias-lifetime-75447b5/validator.py` 10/10：原样 T29/T31 通过、8 种破坏全部拒绝（错值、条件交换、净变化提供者交换、缺中间写、T31 错值、清空来源、条件值篡改、忽略撤销）。分析版本 `ca-2026.12.14`。

### 2.9 v0.6 首批（B0–B4）接口：清单、存储证据、预处理与只读查询

- **输入清单 `inventory-1`**：`build_inventory(root, include=..., config_path=..., batch_offset=0, batch_limit=None)` 返回 `entries[]`（`path_id,path,content_id,hash,length,role,build_refs,selected,input_state,analysis_state,diagnostic_refs`）、`scope/counts/batch/selected_paths/batch_paths/digest`。`build_snapshot(..., batch_limit, batch_offset)` 将清单挂到 `snapshot.inventory` 并写 `batch_state`；批次快照 `status=partial` 且 `Store.save_snapshot` 拒绝把它作为完整版本发布。`build_snapshot(..., prep_batch_limit, prep_cursor)` 以累计切片发布 `preprocess`（部分时 manifest `publish_state=partial`、`next_cursor`）；最终切片恢复为与全量相同的 `preprocess`。
- **存储证据 `storage_evidence`（`storage-evidence-1`）**：`entries[{entry_id,function,path,field_id,params,object_params,branches[{guard,condition,value,provider_line,provider_col,provider_op,provider_event{entry_id,event_seq,line,location,object_id,value,post_write_version},provider_state,read_line,read_col,read_op,read_result,read_value,object_id,location,field_id,storage_value,entry_id,context_id,guard_ids,assumption_refs,basis,coverage,gaps}],branch_results,assumptions}]` + `by_entry/by_field/assumptions`。真实 Python 普通整数字段：`build_snapshot(..., alias_assumptions={fn: "distinct_objects"|"same_object"|{pair:...}})` 只在本次构建施加上下文；默认对两个同类型对象参数保留 `same_object` 与 `distinct_objects` 两支；无字段契约的首次读产出 `symbolic_or_unknown/value=None/provider=None`，不继承演示默认值。`query_api.inspect` 对函数/字段返回证据。
- **预处理 `preprocess`（`prep-1`）**：`manifest{snapshot_id,analysis_version,rules_version,template_version,input_digest,partition_refs,publish_state,coverage,limits,template_ids,internal_requests,...}`、`capabilities`、`indexes`（`query-index-1`：关系双向表、owner_by_op、events_by_op、field_reads/writes、call_ops_by_target、call_targets_by_op、incoming_by_target）、`usage`（字段：`read_sites/write_sites` 为操作 ID，`read_site_positions/write_site_positions` 为行:列，`read_entries/read_entry_ids/read_events/proved_call_sites/candidate_call_sites/open_effects/raw_projection/direct_reader_ids/direct_reader_callers/known_chain/counters/dependencies` 与 `storage_evidence`）、`checks`（C01–C07 记录及 `direct_reader_functions` 反例）、`impact_base`、`packets`、`dependencies.source_set_digest`、`frontiers`。`validate_preprocess(snapshot)` 校验支持/证据端点、检查唯一性、manifest/packet 引用与索引端点。`diff_preprocess(old,new,new_snapshot)` 返回 `source_set_invalidated/invalidated_subjects/counterexample_line/counterexamples`。
- **只读查询 `ca-query-1`**：`query_api.validate_request(request)` 与 `execute_query(snapshot, request, envelope=None)`；`POST /api/query` 接受与库函数相同的请求（或 `{request,envelope}` 包装）。仅支持 `describe/lookup/walk/inspect`；`match/impact/diff` 与编辑操作明确 `unsupported`/`invalid_query`（B5）。响应总含 `snapshot,status,applied,unapplied,rows,candidates,gaps,coverage,page`，错误为 `invalid_query/unsupported/unresolved_id/constraint_lost/not_recorded` 且 `executed=false`。`envelope.locked` 保留会话锁定约束；`envelope.permission`（`allow_entity_ids/allow_operation_ids/allow_paths/allow_ids`）在读取前裁剪结果/使用/检查/证据与计数，游标绑定快照与权限摘要。分析版本 `ca-2026.12.14`。

### 2.10 preprocess-a983770 可靠性契约（B1–B4 修正）

- **存储证据发布**：`storage_evidence.entries` 按 `(entry_id, field_id)` 唯一；`branches[{guard,condition,value,provider_line,provider_col,provider_op,provider_event,provider_state,read_line,read_col,read_op,read_result,read_value,...,return_value,field_id,coverage,gaps,historical_provider?}]`；根另含 `states{provider_state→规范写定义}`、`read_results{read_result→规范读取定义}`。函数 `result`/`normal_return` claims 仅由别名分支的实际返回结果决定：分支相同则单一值；不同/未知则条件表达式或 `if(alias(p,q),…)`、`strength=conditional/coverage=partial`、scope/guard_ids 显式条件，不保留无条件 `proved/closed` 数值 claim；显式 `alias_assumptions` 构建记录 assumption 并仅影响该次构建。提供者按 trace 事件 path+caller+line+col 对应真实写操作；未知调用（`kind=unknown`）位于提供写与读取之间时当前 provider 清空、保留 historical、coverage=partial、gaps 说明；无写入/无契约读取 `symbolic_or_unknown`。
- **证据校验**：`validate_storage_evidence` 核对真实 read/write 操作 kind/path/line/col/field、字段/条目/索引一致、状态/读取登记、provider 值/事件、`coverage=closed` 必有 provider、gaps 非空；并对比根与 `preprocess.usage[field].storage_evidence`、`preprocess.packets[field].storage_evidence` 必须逐项对应。`validate_preprocess` 额外要求 manifest/capabilities/indexes/usage/checks/packets/impact_base/dependencies 全在，摘要/版本/snapshot_id 匹配，关系双向索引每个 relation 两端与无悬空边，packet 的 checks 均在 checks，目录/检查支持引用有效；Store 在事务前拒绝损坏候选。
- **自动预处理与真实批次**：`run_preprocess(snapshot, batch_limit, cursor, requirements)` 顺序为 fields（排序）→functions（排序）→value_version/state_version/storage_location（排序）；`batch_limit` 模式逐主体调用 `derive_checks(..., subjects=[sid])` 并仅在达到累计前缀所需时停止，`manifest.batch/next_cursor` 记录，最终片段等于全量；`check_requirements=[{subject_id,observation,only:[...]}]` 显式注册唯一性假设（默认 `direct_reader_functions` 只发布 `observed_readers`，不自动给 `only`）。`C03` 对开放/候选调用给 `partial` 与 missing/next_actions；`impact_base` 包含 `reverse_callers/callees/observable_exits/write_anchors/unknown_frontier/downstream`；`usage` 提供 `known_chains/known_chain_ids` 枚举多上游链（有界）；能力表按实际文件/执行登记 `python/c/assembly`，其他语言 `not_recorded`；所有函数（含 unknown）与值/状态/位置实体进入 `checks`/`packets`/`usage`。
- **查询绑定与投影**：`execute_query` 首先验证 `request.snapshot == snapshot.id`，否则 `snapshot_mismatch`；`POST /api/query` 不存在快照直接返回 `unresolved_id` 不回退当前。`scope` 先校验 `entry_id/guard_ids/view_id/path_edges/build_id`；`walk` 支持边方向与 owner/scope 过滤，CALLS/out 遇 `target_closure!=closed`/无目标产生 `gaps/open_frontier` 且 `coverage.closed=false`；游标绑定 permission 摘要+快照+规范化 op/args/scope/limit；`inspect` 支持 `limit/cursor`，按请求 `parts` 只返回对应字段（`definition/source/support[checks]/context[usage]/effects/guards/gaps/alternatives/storage_evidence/packet`），不请求材料不带 packet/usage/checks 等，且单 ID 才给顶层便利字段；scope entry 限于可达函数/相应材料。分析版本 `ca-2026.12.14`。

### 2.11 context-37bbe1d 执行上下文与恢复契约

- **存储/事件身份**：`storage_evidence.entries[{entry_id,function,path,field_id,object_params,conservative,branches,branch_results}]`；branch 含 `entry_id/guard/guard_ids/context_id/provider_op/provider_event/provider_state/read_op/read_result/read_value/return_value/...`；`states/read_results` 规范登记。`provider_state` 含分析入口、条件、调用者与事件序号；`read_result` 含入口/条件/read_seq/位置/读取函数。`provider_event` 记录 writer 入口与真实写事件。未知调用屏障/跨文件类型未证/多对象参数显式 gaps；保守函数撤销无条件数值 claim。`alias_assumptions` 规范键 `fn:path:name` 仅作用于对应入口；短名跨文件歧义抛 `ValueError`。
- **作用域查询**：`scope.entry_id`（函数实体）、`guard_ids`（已登记 guard 身份，非实体/操作/关系）、`view_id/path_edges`（关系必须属于视图且按顺序首尾相接并连到 seed）。`walk` 对 READS/WRITES/CALLS/FLOWS_TO/CONTAINS 等边均按关系 scope 入口过滤；CALLS/out 返回被调函数 ID；`inspect` 的 field usage.event_refs 按入口过滤、storage evidence 按 guard 求交过滤；互斥 `same_object`/`distinct_objects` 拒绝；操作 inspect 返回 `provider_consumers`。同名函数入口短名歧义返回 `ambiguous_entry_scope`。
- **恢复游标**：`manifest.next_cursor` 形如 `{schema:"prep-resume-1",snapshot_id,input_digest,analysis_version,rules_version,template_version,requirements_digest,next_subject_index,published_count,derived_checks}`；跨进程仅对未处理主体调用 `derive_checks`，从游标恢复已完成检查，末页 `publish_state=published` 且等于全量；输入/版本/模板/假设改变或游标损坏抛出 `ValueError`；只读查询不推进。
- **路径预算与失效**：field usage 含 `truncated/paths_truncated/path_budget/path_frontiers`，默认 per_reader=128/total=512；`frontiers` 含 `path_budget_truncated` / `total_path_budget_truncated` 与续查信息。`diff_preprocess` 返回 `invalidated_subjects`、`dependency_changed_subjects`、`source_set_invalidated`、`counterexample_line(s)`。分析版本 `ca-2026.12.14`。

### 2.12 v0.6.2 首批（CA62-00–07）：证明契约、M1 判等与旧规则隔离

- **M1 数值判等 `poly-cert-1`**：`codeatlas/polynomial.py` 提供 `compare_polynomials(a,b,domain,limits=None,search_witness=True)`、`polynomial_equivalent`（布尔兼容，True 仅当有相等证书）、`is_zero_polynomial`、`evaluate_polynomial`；engine 再导出 `polynomial_certificate` / `verify_polynomial_witness`。允许域仅内部代码 `int`→`math_int`、`u32`→`u32_mod`；非 NUM/未知域/布尔/非支持值返回 `unknown`（reason `unsupported_domain/unsupported_value`）。一次比较共享绑定原子表（非按出现顺序）；u32 字面量与系数先模 `2^32` 再消零，math-int 不舍入；支持 `+ - *` 与一元负号。证书含 `atoms/left_terms/right_terms/difference_terms/same_term_table/display_full_chars`。项表相同→`equal`；不同时仅在具体输入复算得到差异时→`different` + `witness{bindings,left,right}`；否则 `unknown(normal_forms_differ)`，不以表不同声明处处不等。预算默认 `PolyLimits(max_depth=128,max_terms=4096,max_product_pairs=65536,max_degree=128,max_coeff_bits=16384,max_display_chars=4096,max_witness_atoms=3,max_witness_samples=256)`；乘法前按剩余预算检查项对，零乘单列；超限返回 `unknown` 与 `reason/limits/budget`；展示截断只在比较完成后作用于文本。engine 的 `make_if/merge_returns/_behavior_tags/_poly_signature/_detect_proof_gap` 使用新接口，算力超限时保留原分支并记录 `polynomial_*` proof gap。
- **证明交换契约 `ca-assertion-1`**：`proof_types.py` 定义四谓词参数（`normal_return.expr_id`；`return_scale.input_slot/factor/slot_map_id`；`strict_decrease.basis/location_id/before_id/after_id`；`external_call.polarity/reach/boundary_id`），`validate_assertion_shape` 分层形状校验（标准库实现 schema 2020-12 子集，schema 存于 `codeatlas/assertion_schema.json`），`ProofRegistry/validate_assertion` 做运行/作用域/主体/槽/域/过期规则/生命周期/支持与反证/独立根语义判定，返回 `AssertionAssessment`；`resolve_independent_roots` 与 `resolve_support_groups` 只承认独立根（循环互证不成立；两组支持删一组仍保留另一组）。`validate_assertion_shape` 只判形状，资格不得由形状通过代替。
- **旧规则隔离与读视图**：`proof_policy.py` 注册旧风险窗口（M1–M5，版本 `<=ca-2026.12.13`）；`legacy_state/isolation` 对旧快照或显式 `legacy_rule_unverified` 快照生成深拷贝投影：claims 保留历史值但 `strength=unknown/lifecycle=quarantined/proof_eligible=false/legacy_rule_unverified=true` 及 `legacy_original_*`；实体历史结果/标签/poly_signature 保存 `legacy_original_*` 后置空/清空并 `status=legacy_unverified`；EQUIV_FOR/structure value family 标 `quarantined`；原 SQLite 快照不改写。`search._cached_index`、`query_api.execute_query`、server `_snapshot_side`、`structure_builder` 使用该投影；`current_proof_eligible` 拒绝旧/隔离/非活跃/非 proved 记录。显式当前独立根 (`legacy_rule_unverified=false, current_analysis=true, rule_version=current`) 在投影保留资格。无版本合成夹具不自动隔离以避免破坏旧测试；真实旧库带版本自动命中。
- **独立验收**：`codeatlas/v062_acceptance.py` + `scripts/v062_acceptance.py`（`--bundle/--audit/--out`）校验 24 套冻结 ID/计数/源摘要、7 表目录摘要/行数/列/唯一 ID、19 断言样本、12 个 gate probe 单点变异、代数 M1 参考矩阵/变形/证书/见证、旧库隔离；未接通语义表/core59 记 `not_run` 并列原因；退出码 0 仅表示本批声明范围通过。分析版本 `ca-2026.12.14`。

## 3. 源码分析模块输出（`codeatlas/engine.py`）

`analyze_program(model, entry=None, bindings=None, collect_... )` 留给核心实现；外部只依赖其生成的 `AnalysisResult` 再经快照构建器转成上节形状。

## 4. 批注（annotation）与生效规则

```jsonc
{
  "id": "ann_000003", "kind": "name",            // name | role | concept | note
  "target_id": "field:examples/health/state.py:PlayerState.field_18",
  "display_name": "health", "display_name_zh": "生命值",
  "aliases": ["生命值", "血量"],
  "scope": {"type": "PlayerState", "layout": "V2", "label": "仅 PlayerState 字段"},
  "note": "依据 read_health_bar 中的健康条线索；不是原始字段名。",
  "source": "model",                              // user | model | rule
  "confirmed": false,                             // 人工确认只表示显示偏好，不是数学证明
  "evidence": [{"kind": "source", "ref": "read_health_bar → health_bar", "label": "独立使用线索"},
               {"kind": "model", "ref": "task_…", "label": "脚本模型 M02 建议"}],
  "task_id": "task_…", "status": "active",        // active | conflict（冲突批注仍在表中，但不参与传播）
  "valid_from_seq": 1, "revoked_at_seq": null,
  "created_at": "…", "updated_at": "…", "revoked_at": null
}
```

- 生效条件：`valid_from_seq <= snapshot.seq` 且（`revoked_at_seq is None` 或 `revoked_at_seq > snapshot.seq`）且目标实体存在于快照。
- 同一目标上若有两个不同 `display_name` 的 active 批注，则两者均被视为冲突：`effective_labels.entities[target]` 为 `has_conflict: true, display_name: null`，操作上不传播名字。通过 `allow_conflict` 显式创建；撤销其中一个后恢复另一个。
- `kind="name"` 的批注按字段/实体范围传播：目标实体本身；`REFERS_TO`/`READS`/`WRITES` 指向同一目标的操作，`field_label="候选 …"`；调用点实参来源属于该字段的操作，在 `role_labels` 标出参数角色；**不传播到同名但不同 owner 的字段、不传播到通用函数的全局参数、不传播到同名值或相似结构族**。
- 撤销：立即失效并从 effective labels 与搜索别名中移除；不删除原始源码词项、数学结论和独立批注。

## 5. 搜索 `search_snapshot(snapshot, query, limit=20, filters=None) -> dict`

```jsonc
{
  "query": "哪里会降低生命值",
  "parsed": {"intent": "decrease_writes", "terms": ["生命值", "降低"], "filters": {...}, "explanation": "…"},
  "groups": [{"id": "direct", "title": "直接命中", "results": ["res:…"]}],
  "results": [{
    "id": "res:…", "kind": "operation",            // function | operation | field | claim | file | family
    "entity_id": "fn:…:update_health", "operation_id": "op:…", "claim_id": null,
    "title": "update_health", "original_name": "PlayerState.field_18", "display_name": "候选 health",
    "location": {"path": "examples/health/state.py", "line": 20, "col": 5,
                 "end_line": 20, "end_col": 34, "address": null, "address_hex": null,
                 "label": "examples/health/state.py:20"},
    "behavior": "写回候选 health；当旧值 > 0 且 d > 0 时严格下降。",
    "strength": "conditional", "strength_label": "条件成立",
    "evidence": [{"kind": "source", "ref": "…", "label": "…", "location": {"path": "…", "line": 20}},
                 {"kind": "rule", "ref": "F02", "label": "…"}],
    "gaps": ["写入前未证明旧值非负", "外部接收者未知"],
    "tags": ["write", "strict_decrease", "candidate_name"],
    "score": 0.93, "matched_by": ["alias", "write", "decrease_claim"],
    "reason": "别名“生命值”命中 PlayerState.field_18，沿 WRITES 定位到写回点",
    "highlight": {"location": "examples/health/state.py:20"}
  }],
  "total": 1,
  "coverage": {"scope": "当前快照", "note": "仅返回已分析范围，未分析区域见 diagnostics", "truncated": false},
  "suggestions": ["哪里调用了 apply", "哪些函数正常返回零但仍有外部调用"]
}
```

排序大组：资格筛选后，已证 > 条件成立 > 已观察 > 候选/未知；同组依次比较：直接回答操作类型、目标是否精确绑定、路径证据完整、独立命中渠道数、路径长度、位置稳定顺序。不得把模型相似度当事实。精确原文命中只按原文排序。

必须支持的问题族（自然语言 + 英文/符号）：
1. 精确词/符号定位：`remaining_health`、`* 2`、`apply`、`flag ? twice : bonus`、文件路径/`file:line`。
2. 行为筛选：正常返回零且仍调用外部函数；哪些函数对所有支持输入都等于 `x * 2` / 算两倍；哪些有下界为零的扣减 / 严格下降；哪些存在条件分支调用；纯计算候选。
3. 调用与路径：谁调用 `apply`；经 `apply` 会到 `twice`；给定入口 / `flag` 条件；四个入口（fixed、choice、same_result、external）要分开；`split_same` 与 `same_result` 的编译差异。
4. 字段写入/读取与业务候选：`where is health written`、`哪里修改生命值`、`生命值下降`；在存在候选别名 `health` 时通过别名/中文同义词召回 `WRITES` 与 F02 结论。若没有候选别名，仅通过“严格下降/下界为零”命中并说明业务名未知。
5. 结构/相似/未知：哪些地方需要优先研究；未知区域、未闭合调用。
6. 汇编：限定架构/优化级别（`arm64 O2`、`x86-64 O0`）与入口；`where does arm64 O2 call apply` 必须返回 0 个并解释该优化版本没有 apply 中间调用；值关系仍可命中。

## 6. 汇编分析接口（`codeatlas/asm_frontend.py`）

```python
def analyze_build(build_meta, asm_text, listing_text=None, signatures=None, source_functions=None) -> dict
```

- `build_meta`: manifest 中的一条 build（含 `id, architecture, optimization, flags, object_hash, source, source_hash, compiler`）。`pipeline` 在加载时以实际文件摘要覆盖 `source_hash/object_hash` 并附 `manifest_*`、`*_matches`、`source_verified`；调用方不要用清单声明替代实际核对。
- `asm_text`: `.s` 原文；`listing_text`: `otool -tvV` 输出（可选，用于取真实地址）。
- `signatures`: `{function_name: {"params":[{"name","kind"}], "result": "…"}}`，来自匹配源码；可为空。`kind` 取 `num` 或 `bool`，`result` 为 `num`。
- 返回值：

```jsonc
{
  "build": {"id": "arm64-o2", "architecture": "arm64", "optimization": "O2",
            "object_hash": "…", "compiler": "…", "flags": "…", "section": "__TEXT,__text"},
  "functions": {
    "same_result": {
      "name": "same_result", "entry_address": 68, "entry_hex": "0x44",
      "span": {"start_line": 49, "start_col": 1, "end_line": 62, "end_col": 12,
               "address": 68, "address_hex": "0x44"},
      "status": "modeled",                    // modeled | partial | unknown
      "result": "(x * 2)", "result_kind": "num",
      "params": [{"name": "flag", "kind": "bool", "register": "w0"},
                 {"name": "x", "kind": "num", "register": "w1"}],
      "summary": "…", "steps": ["…"], "assumptions": ["…"], "unknowns": [],
      "effects": [{"result": "$r1", "call": "blr x8", "when": ["flag"], "reason": "间接调用", "address": 72}],
      "operations": [
        {"kind": "select", "address": 88, "address_hex": "0x58", "line": 57, "col": 2,
         "label": "csel x2, x9, x8, ne", "detail": "条件选择函数地址：非零 → twice，零 → sum",
         "condition": ["flag"], "value": "twice | sum", "targets": ["twice", "sum"]},
        {"kind": "transfer", "address": 96, "address_hex": "0x60", "line": 59, "col": 2,
         "label": "br x2", "detail": "尾转移至所选函数", "condition": ["flag"],
         "targets": ["twice", "sum"], "target_closure": "conditional", "transfer_kind": "tail_call"}
      ],
      "transfers": [{"address": 96, "address_hex": "0x60", "target": "twice", "target_kind": "tail_call",
                     "condition": ["flag"], "certainty": "conditional", "closure": "conditional"}],
      "calls": [{"target": "apply", "address": 76, "condition": [], "kind": "direct", "certainty": "proved"}],
      "reads": [], "writes": [],
      "tags": ["returns_double", "conditional_target", "tail_transfer"]
    }
  },
  "diagnostics": [{"severity": "info", "path": "fixtures/asm/arm64_O2.s", "line": 1, "message": "…"}],
  "capabilities": {"architecture": "arm64", "parsed_instructions": 0, "interpreted_instructions": 0, "unsupported": []}
}
```

语义要求：
- 必须保持地址真实：ARM64 O2 `same_result` 的选择在 `+0x58`，转移到 `+0x60`；`split_same` 在 `+0x80` 计算左移；x86-64 O2 `same_result` 的选择在 `+0x74`、转移到 `+0x7B`，`split_same` 在 `+0xB4` 用 `LEA` 计算两倍；O0 的 x86-64/ARM64 `same_result` 都会先调用 `apply` 再经间接转移，不能把路径合并或把 `apply` 从 O2 补回来。
- 未知指令、未闭合间接目标、超出预算：仅把受影响函数/区域标为 `unknown/partial`，保留已知的 `operations` 和真实地址；不能丢弃未知路径。不得为分析而执行目标程序。
- 给定三个 32 位无符号/布尔输入函数 `twice(x)=x*2u`, `bonus(x)=x+10u`, `sum(x)=x+x`, `apply(rule,x)=rule(x)`，对 `same_result`/`split_same` 都应得到 `(x * 2)`（u32）；`choice` 为 `(flag ? (x * 2) : (x + 10))`。`same_result` 的选择边带条件：flag 真 → `twice`，假 → `sum`。O2 的 `same_result` 报告 `calls: []`（无 apply 调用），但有两条条件 `transfers`。
- `external` 的参数 `rule` 为未知回调，应保留对参数目标的外部调用（`status: "partial"`, `result: "$r1"` 或按签名同样表示）而不能凭空定目标。
- 仅给定独立 `.s`（无源码签名、无符号/重定位说明）时：结果变量命名为 `arg0`/`arg1` 或 `w0`/`w1`，保留可证明的数值关系和选择/转移，不能宣称具体业务名。
- 对任意未知指令/架构，返回对应的能力缺口与诊断，不抛未处理异常。

## 7. 补义引擎（`codeatlas/enrichment.py`）

```python
plan_tasks(snapshot) -> list[dict]
validate_response(task, response, known_evidence_ids) -> dict
class Provider: name; generate(task, config) -> dict
class DisabledProvider(Provider)
class ScriptedProvider(Provider)
class OpenAICompatibleProvider(Provider)
```

- 任务类型：`M01` 模块概览、`M02` 实体命名、`M03` 函数与参数角色、`M04` 结构族差异、`M05` 冲突复核、`M06` 搜索解释。
- 默认 provider=`disabled`，不发出任何模型请求；`scripted` 为确定性演示模型；`openai` 仅在环境变量 `CODEATLAS_LLM_BASE_URL`、`CODEATLAS_LLM_API_KEY`、`CODEATLAS_LLM_MODEL` 齐全时可用。不得在代码或仓库里写入密钥。
- 脚本模型 M02 场景：目标 `field:examples/health/state.py:PlayerState.field_18` 且可见证据含 `health_bar` → 建议 `display_name:"health"`, `display_name_zh:"生命值"`, `aliases:["生命值","血量"]`；`PlayerState.field_24` 含 `shield_bar` → `shield`/`护盾`；无界面线索的字段（如 `InventoryState.field_18`）→ `abstain`。
- 响应格式：

```jsonc
{
  "task_id": "task_…", "kind": "M02", "target_id": "field:…", "disposition": "suggest",  // suggest | abstain | conflict | need_evidence
  "summary": "…",
  "suggestions": [{
    "kind": "name", "display_name": "health", "display_name_zh": "生命值",
    "aliases": ["生命值", "血量"], "scope": "仅 PlayerState 字段（布局 V2）",
    "summary": "玩家当前生命值候选",
    "evidence_refs": ["E1", "E2"],          // 必须来自本任务可见证据
    "alternatives": ["某替代解释"], "warnings": ["不能据此命名 InventoryState 的同偏移字段"],
    "assertions": [{"text": "每次写入都会降低数值", "claim": "always_decrease"}]  // 可选；仅作待核实断言，验证器不得直接发布为事实
  }],
  "abstain_reason": null, "missing_evidence": ["…"]
}
```

- 验证器必须拒绝：任务号/目标不匹配、引用不存在的证据编号、结构不合法、重复冲突、越权范围。响应中任何形如 `always_decrease`/“每次都会下降”的断言必须经静态核验，不通过则拒绝该断言并保留反例（如 `d=0`）；建议名称可独立保留为候选。虚构位置/实体同样拒绝并记录原因。未知字段缺界面线索时，脚本模型必须弃答；验证器保留弃答状态。
- 写库由 API 层负责；引擎只返回校验结果，包括 `accepted_suggestions`, `rejected_items`, `assertions` 和 `status`（`answered` / `abstained` / `rejected` / `conflict` / `need_evidence`）。

## 8. HTTP API（`codeatlas/server.py`）

- 所有响应 `application/json; charset=utf-8`；错误 `{"error":{"code":"…","message":"…","details":{…}}}`，状态码 400/404/409/422/500。
- `GET /api/health` → `{"status":"ok","name":"CodeAtlas","version":"1.0.0"}`
- `GET /api/bootstrap?snapshot_id=` → `{app, snapshots, current_snapshot_id, snapshot(装饰后), annotations, all_annotations, tasks, llm, observations, activity, acceptance}`。`snapshot` 可为空（尚未构建）。`snapshots` 每项为摘要：`{id, seq, label, created_at, parent_id, is_current, status, stats, rebuild}`。
- `GET /api/snapshots` → `{snapshots, current_snapshot_id}`
- `POST /api/rebuild` `{mode?: "incremental"|"full", label?: string}` → `{"snapshot_id", "snapshot"(装饰后), "current_snapshot_id"}`。默认 incremental；`full` 强制清空重算（但仍保留旧快照）。失败不得替换当前已发布快照。
- `POST /api/snapshots/{id}/activate` → `{"current_snapshot_id": id}`，历史路径保留。
- `POST /api/annotations` `{target_id, display_name, display_name_zh?, aliases?, scope?, note?, evidence_refs?, source?, allow_conflict?}` → `{annotation, effective_labels, conflicts, warnings}`。普通用户创建时 `source` 强制为 `"user"`，`confirmed: true`；模型任务由引擎写库。证据可引用已有 claim/op id，或字符串依据；不存在的引用返回 422。目标不存在 404。未 `allow_conflict` 且与现有不同名称冲突时返回 409 `candidate_conflict`，`details.existing` 给出已有批注。
- `POST /api/annotations/{id}/revoke` → `{revoked_id, affected_entities, affected_operations, effective_labels}`
- `POST /api/annotations/{id}/confirm` → 将 `confirmed` 置 true（用户确认显示偏好）。
- `GET /api/search?q=…&snapshot_id=&limit=20` → 见 §5。
- `GET /api/ownership?snapshot_id=&member_id=&view_id=&from_id=&excluded_edge_ids=` → 无 `member_id` 时为成员/视图概览；有则返回 §2.4 的 `context_view` 加 `snapshot_id/source_hash/snapshot_seq`。未记录归属返回 `status:"not_recorded"`；非法/未匹配的显式起点由检索与调用方报错，不静默放宽。
- `GET /api/graph?focus=<entity_id>&snapshot_id=&depth=2&entry=<entry>&relations=…` → `{focus, depth, nodes:[{id,label,original_name,kind,language,status,strength,badges:[],is_focus}], edges:[{id,type,source,target,label,certainty,condition,scope}], groups:[{id,label,kind,members:[ids],entry,exit}], truncated:false, note:"…"}`；节点包含一跳邻域、确定/条件/可能/候选/未知线型信息由 `certainty` 给出；支持入口与条件过滤，未选定条件时同时展示可能分支。
- `GET /api/tasks?snapshot_id=` → `{tasks}`；`POST /api/tasks/plan` `{mode?: "health"|"all"}` → `{tasks, created}`，幂等（同快照+同 cache key 不重复创建）；`POST /api/tasks/{id}/run` → `{task, annotation?, validation, llm}`；`POST /api/tasks/run` `{max?: 3}` → `{tasks, results, llm}`；`POST /api/tasks/{id}/dismiss` → `{task}`。
- `GET /api/settings/llm` → `{provider, model, available_providers, remote_configured, budget}`；`POST /api/settings/llm` `{provider, model?, budget?}` → 同形。远程不可用而选择 `openai` 时返回 422。
- `GET /api/observations?snapshot_id=` → `{observations}`；`POST /api/observations` `{run_id?, build_id, entry, target_name?, inputs?, events?:[], note?}` → 写入演示/手工运行记录；`DELETE /api/observations/{id}` 删除自己添加的记录。
- `GET /api/acceptance?snapshot_id=` → `{items:[{id:"T01", title, group, status:"pass"|"partial"|"fail", evidence, detail}], passed, partial, failed, total, extended}`。`items/passed/...` 只计 T01–T26；`extended` 为 v0.3 的 T27–T40 独立矩阵（当前 T27/T28/T32 pass），状态取 `pass|partial|fail|not_run`，`not_run` 不计入通过数。可由验收模块基于实时快照/批注计算，并在响应头 `X-CodeAtlas-Acceptance` 写计数。
- `GET /api/activity?limit=30` → `{activity:[{id, at, kind, title, detail, snapshot_id}]}`。
- 静态资源：`GET /` 返回 `web/dist/index.html`；`GET /assets/*` 返回构建产物；未知非 `/api/` 路径回退到 `index.html`；`/api/*` 未匹配返回 JSON 404。支持 `--port`，测试可传 `port=0` 由 `ThreadingHTTPServer` 选端口。

前端在 API 不可用时无需 mock（开发脚本里可用本地 `web/dist` 预览）；统一通过 `web/src/api.ts` 调用，错误用 toast + 空态展示。搜索、详情、补义、批注、快照、关系图、验收页均由上述 API 驱动。

## 9. Web 工作台（`web/`）

- React 18 + TypeScript + Vite；`pnpm build` 输出到 `web/dist`；构建产物提交入库，`python3 -m codeatlas serve` 直接可用。
- 视觉方向：**编辑部级技术观察站 / CodeAtlas**——暖纸色底（`#F5F2EA`）、墨色正文、钴蓝主色、朱红强调，搭配深色墨版面作为重点卡片；等宽字体展示表达式、地址、行号；细网格与 1px 描边；避免通用紫色 SaaS 渐变。中文排版优先，标题可使用有辨识度的衬线字体（系统可用字体降级），细部用无衬线。
- 页面：总览 Dashboard、搜索 Search、代码/关系图 Explorer、语义命名 Propagation、模型补义 Enrichment、版本与构建 Artifacts、验收 Verification。要求 1440 桌面精致，1024/768 响应式不破版；所有交互有 hover/focus/加载/空态/错误态；键盘可达；不依赖外部 CDN/字体/图片（图标用内联 SVG 或 lucide-react，如需网络字体则用本地系统栈）。
- 重要交互：全局搜索并跳转详情；高亮关键行；结果证据/缺口展开；关系图可点击节点聚焦、边区分线型、未知/条件/候选清晰；字段命名（应用/撤销/修正）、传播范围预览；运行脚本模型并展示校验/弃答/拒绝；重建/回滚/切换构建与入口条件；验收矩阵。
- 不把模型候选写成事实，界面固定区分文案：`已证`、`条件成立`、`已观察`、`候选`、`未知`、`冲突`、`反例`。

## 10. 可并行写作用域

| 模块 | 所有者 | 写作用域 |
|---|---|---|
| 契约、源码分析、快照构建、存储/API、验收 | lead | `codeatlas/{contracts,engine,frontends/*,pipeline,store,acceptance,server,...}.py`, `tests/test_*.py`（除下述） |
| 汇编前端 | asm agent | `codeatlas/asm_frontend.py`, `tests/test_asm.py` |
| 搜索 | search agent | `codeatlas/search.py`, `tests/test_search.py` |
| 补义引擎/标签传播 | enrichment agent | `codeatlas/enrichment.py`, `codeatlas/labels.py`, `tests/test_enrichment.py` |
| Web 工作台 | web agent | `web/**`（除 `web/dist` 由构建生成） |
| QA / 验收 | qa agent | `tests/test_acceptance.py`, `tests/test_e2e.py`, `scripts/verify_all.sh` |

并行期间不要修改他人作用域；需要接口变动先通知 lead。所有模块遵守 Python 3.9+ 语法（系统 `python3` 为 3.9.6）与标准库优先；汇编模块只用标准库；补义模块只用标准库 + `urllib.request`。


## 4. v0.6.2 R1 增补契约（2026-12-26，代码 `0f3a582`）

- `proof_dependency.settle_dependency_graph(claims, active_roots, groups)`：每组含 `id,target,direction(+|-),roots,premises`；先候选正向闭包（前提须 proved），冲突为同断言正反均有候选；冲突断言及其组阻断后清空重算，仅将禁用本组目标后仍可导出全部前提的组收入 `finite_groups`；返回 `decisions/finite_groups/conflict_groups` 等。`settle_support_groups(groups, corrupted_or_removed, expired_rules, current_rules)` 为根/前提统一结算；`observe_dependency_rows` 只读输入行。
- `proof_types.validate_assertion(record, registry=None)`：`registry=None` 不再默认样例表，直接不可授予；`default_reference_registry()` 只用于样例/验收显式传入；形状/引用/语义分层与 scope/entry/context/guard/assumption/profile、对象属主、槽、闭合、见证、前提闭包均由语义层判定。
- `proof_finalize`：`finalize_proof(snapshot)` 在 `run_preprocess` 之前写入 `proof_graph`（schema `proof-graph-1`）、`proof_summary`、`proof_binding`（含 `proof_graph_digest`）并投影；`settle_snapshot_proof(snapshot, revoked_roots, revoked_groups, extra_groups, replace)` 只读重结算；`revoke_snapshot_proof`/`add_proof_group` 生成新快照 ID/唯一 seq、刷新 preprocess 内的快照标识与证明绑定、保留旧版本；`proof_view(snapshot, subject_id|assertion_id|group_id)` 返回夹带有限链的子图；`verify_reverse_indexes(graph)` 必须为空。`proof_policy.legacy_state` 仅对“当前版本+匹配 proof_binding+摘要”判当前；版本不符/未来/缺失（完整制品）/仅改顶层/旧 `.13`/自报标记一律投影；旧投影幂等，自报 claim 不豁免；`Store.save_snapshot` 拒绝 partial 预处理或输入分批中间态成为 current。
- `scripts/v062_acceptance.py --out ... [--bundle --audit --audit-full --dependency-dir]`：外部锚点+一次读取；独立重放 `poly-terms-1` 全部左/右/差项与见证；调真实 `proof_dependency` 内核并由独立 `核对图结果.py` 判 576 行；任何输入异常 `invalid_run` 2，范围通过 0、有效行为失败 1。旧独立脚本/参考表不改。


## 5. v0.6.2 R1 补修第二轮增补契约（2026-12-26，代码 `c4b5a64`）

- **证明片段与无环方向**：仅直写纯整数算术/局部赋值/别名/直接闭合已知调用的函数进入迁移片段；权威返回式由源码 AST + operation 跨度重算并与实体 `result`、claim `value` 多项式核验（不一致不证明并隔离旧标签）。依赖弧仅允许 callee `normal_return` → caller `normal_return`（同组全部调用 occurrence 前提及各自实参映射/事件）→ caller `return_scale`（仅以本层 normal 为前提）；禁止 normal/factor 同层互依。片段外（间接回调/循环/条件返回等）不迁移、不提升。
- **调用计数规则 v2**：`call.count_exact` 证书 `event-count-paths-1`，`paths` 至少一条可行正常路径（条件为布尔名/非的 if/else）；全路径 count==1 才 direction `+`，否则须有可行非 1 路径的 witness 才 direction `-`；不支持的路径/条件/目标/调用不生成断言（非零假设、非确定反驳）。目标集合 = 实际调用目标 ∪ `proof_call_targets/call_count_protections/previous_call_count_targets`；无实际调用者仅在已有登记目标时生成零次对照。
- **追加证据**：`add_proof_group`/`settle_snapshot_proof(extra_groups=...)` 逐项校验 id 唯一、scope、规则/版本、方向、目标主体、根角色/所有权/活跃未撤销、前提、证书类型与内容重放（表达式/倍率/复合 occurrence/事件路径与见证）；合格组记入 `graph.attachments` 参与重建与持久化；无效抛 `ValueError` 且不改输入/消费者。测试专用合成冲突仅通过直接内核辅助，不属于生产登记入口。
- **发布与重开**：`proof_snapshot_validation_errors(snapshot, deep=True)` 校验 `proof_graph`/`proof_binding`/运行身份、结构引用、反向索引（含冲突问题）、重算 settlement、证书重放、基于 `projection_base` 的公开投影一致性以及从源码/operation 的整图重建；`Store.save_snapshot` 发布前、`Store.activate_snapshot` 事务内执行 deep 校验，失败保留旧 current；`Store.get_snapshot_raw` 对当前版做带缓存的快速校验并附 `proof_validation_errors`，`legacy_state` 对任何校验失败 fail-closed 隔离。旧版本/无版本历史材料按原 legacy 投影可读；未来版本拒绝。
- **仓库 fixtures**：`tests/fixtures/r1/{proof_graph_input.jsonl,proof_graph_expected.jsonl,k_cases.json}` 固定 576 输入/期望与 K0–K4 展开源码；测试与 `scripts/r1_proof_evidence.py` 仅读仓库内 fixtures。


## 6. v0.6.2 R1 第二轮复审增补契约（2026-12-26，代码 `84d26cf`）

- **计数规则 v3**：`call.count_exact` v3 证书 `event-count-paths-2`，条件模型 `entry-bindings-versioned-trace-v2`。布尔入口变量上限 6、完整路径上限 64；证书必须列出全部入口布尔赋值；每项 `bindings` 交独立源码/操作回放（赋值即新版本、按求值顺序、三元/短路只执行选中支），逐项核对分支轨迹/条件/事件序列/目标次数。所有路径次数为 1 → `+`；否则须有独立回放次数 !=1 的入口绑定见证 → `-`；否则不生成断言。条件调用目标唯一且已解析时允许按实际路径执行事件；不要求其无条件 `target_closure=closed`；开放/多目标仍拒绝。追加/保存/激活共用同一回放校验。
- **规则版本迁移**：`return.direct_poly`、`return.compose_call`、`call.count_exact` 均为 v3；组/规则版本、证书类型、槽位、绑定材料摘要必须与当前登记匹配。上一版 `ca-2026.12.14` v2 或缺少 `material_digest` 的旧图只作历史隔离，保存/激活拒绝当作现行；不自动重算，需要时从源码构建新快照。`analysis_version` 字符串本身不决定有效性。
- **材料摘要**：`proof_binding.material_digest = proof_material_digest(snapshot)` 覆盖源文件路径/内容 SHA、operations、函数实体结果/合同字段、claims、EQUIV 关系/结构族、目标规格；保存/激活/快速读取验证实际材料。快速缓存键包含实际材料摘要、实际图摘要、绑定和诊断标记；任何材料/图字段改动使旧缓存失效。`Store.get_snapshot_raw` 对损坏当前版附 `proof_validation_errors`；隔离视图不得含当前 `proof_graph`/proved `proof_summary`/claim `proof_decision=proved`/实体 proof 断言，历史原值置于 `legacy_original_*`。
- **槽位**：倍率 `input_slot` 为函数声明形参顺序索引（`param_names.index(x)`），写进 predicate、answer、scope、`declared_slots`、证书 `input_slot/param_name/slot_map_id`；外部追加和回放按实体声明参数校验。若未来改用独立数值槽命名空间需另交显式映射，不在本契约内。
- **显式目标**：`proof_call_targets`、`call_count_protections`、`previous_call_count_targets` 取并集归一；`projection_base.call_target_specs` 持久化，重建时恢复为 `proof_call_targets` 并参与深重建。无真实调用者仅为显式目标或（恰有一个全局已调用目标时）该目标生成零次对照；多目标项目不穷举无调用函数。实际调用边始终保留。内部登记已贯通保存/重开；外部 UI/配置接线未声明。
- **展示一致性**：bootstrap/acceptance 共享同一 snapshot side；所有 `/api/proof`、`/api/query` inspect 行级/顶层支持与搜索读取经隔离的有效视图。审计历史字段明确标 `legacy_original_*`。


## 7. v0.6.2 R1 第三轮复审 + CA62-08 守卫契约（2026-12-27，代码 `f6df154`）

- **旧返回失效依赖（仅撤销资格）**：`legacy_dependencies` 每条 `schema=legacy-return-dependency-1`、`rule=invalidation-only`、`grants_proof=false`，记录 `subject_id/claim_id/operations/observed_call_operations/callees/premise_assertions/basis_root_ids/analysis/ambiguous/status/withdrawn_*`。状态由当前 `revoked_roots` 与已结算前提 decisions 计算：basis 根被撤销或前提非 `proved` → withdrawn；analysis incomplete/ambiguous → withdrawn；否则 active 仅表示未失依据，**不是证明资格**。投影从 `projection_base` 原始 claim/实体字段/族/关系重建；withdrawn 旧 claim 变 unknown/quarantined、`proof_gap=dependency_withdrawn`、记录 `proof_dependency_*`；只撤返回相关 `LEGACY_RETURN_TAGS`，不撤 `strict_decrease/clamp_decrement` 等状态标签；恢复回到原值且父/旧版本不变。不透明被调（无源码锚点的旧函数）不造根也不新增证明。
- **迁移内覆盖写**：`return` 数值证明只保留实际流入返回值的调用 occurrence；被覆盖/丢弃的调用由调用计数独立处理；`v=scale(x); v=x+x; return v` 不依赖 scale，别名读到旧版本时仍依赖。
- **schema v2**：`GRAPH_SCHEMA=proof-graph-2`、`BINDING_SCHEMA=proof-binding-2`；旧 schema1 记录按历史风险隔离且不可保存/激活为当前，不自动重算；重建须从源码生成新图。`verify_reverse_indexes` 增 `subject_to_legacy_dependencies`、`root_to_dependent_legacy_dependencies`、`assertion_to_dependent_legacy_dependencies`、`claim_to_legacy_dependencies`。`proof_view` 增 `legacy_dependencies`；inspect 行级 `proof_legacy_dependencies`；claims/entities/族/关系与搜索/HTTP 全部同源。
- **CA62-08 守卫适配器**：命令行输入 JSONL，逐行恰输出 `{id, compatible, left_implies_right}`（后两项 JSON bool）。规范输入 `*01` 三字符按 a,b,c 建模：`compatible = L∩R≠∅`，`left_implies_right = L⊆R`（空 L 时蕴含为真但诊断标空真/无解，不宣称可执行）。`--explain` 可选输出诊断；未知/不透明、预算超额（默认12原子/512节点/64深度/256步）保守 false/false 并不伪造 witness。扩展结构（literal/bound_bool/not/and/or/opaque/sequence assign+guard 等）见 `codeatlas/ca62_guards.py` 文档；一般算术/外部谓词不透明。旧搜索兼容函数未接线，不属本契约交付。


## 8. CA62-08 合并与 CA62-09 结构化条件契约（2026-12-27，代码 `878bfe7`）

- **CA62-08 搜索/HTTP**：`search._conditions_compatible` 通过 `ca62_guards.analyze_pair` 判断；仅排除可证冲突，未知/超预算不用于排除；名称大小写/数字后缀/中文保留；HTTP `/api/search` 将重复非空 `condition` 合并为合取，其余参数取末值；绑定/不透明谓词使用 JSON 类型化身份（数字与字符串不碰撞）。
- **条件与绑定 schema**：`ca62-condition-1`（term：const/ref/unary/binary；condition：compare/and/or/not/bool_const/truthy；去掉 display/label 后哈希为 `cond:...` ID）、`ca62-binding-1`（param：entry/function/path/slot/name；field_read：entry/function/path/location/object/field/read_seq/read_version/epoch）、`ca62-assumption-1`（source ∈ module_assume/entry_pre/entry_assume/call_pre/call_assume/if_guard/ternary_guard/target_guard/assert_guard，entry/function/call_instance/call_chain/source_span/valid_from/raw/condition/id）。
- **路径与代入**：`State.assumptions` 按路径复制；branch/ternary/target guard 仅进入所走路径；assert 只在 `assertions_enabled` 且成功路径上加入；调用契约将 callee 形参映射为调用点 typed 实参表达式，正常返回后并入调用方路径且不泄漏 callee 局部名/内部 guard。`build_snapshot(..., assertions_enabled=False)` 贯通分析、storage evidence 重分析、缓存键与快照。
- **F02/显示契约**：`structured_condition`（`ca62-structured-condition-1`）含 `full`（始终完整）、`displayed`、`requirements`（每个原子 condition、`shown`、`covered_by`）、`premises_used`、`path_assumptions`、`path_models`。仅当无条件入口假设（entry_pre/entry_assume/module_assume）经整数边界蕴含覆盖某 side-condition 时才可 `shown=false`；`full` 仍包含全部要求。只有所有合并写路径均有 F02 且条件结构语义一致时发布统一 claim，否则写操作 `f02_withheld` 并生成 unknown `proof_gap`。尚未支持的假设自由变量/调用/三元保持 opaque，不用于省略。
- **版本与审计**：分析版本 `ca-2026.12.15`、规则 `rules-v0.4`；旧 `.14` 快照历史隔离；`proof_material_digest` 包含 `condition_assumptions` 与 `assertions_enabled`。`condition_audit.validate_claim_conditions` 由结构重算 ID/显示/合取/覆盖/路径模型；CA62-09 证据 validator 另以嵌入源码重建快照并逐行重算。采集器只读 inputs09，不得计算 max、读取 oracle/参考输出。


## 9. CA62-10 调用事件与逐路径写前提供者契约（2026-12-27，代码 `00ed7e3`）

- **调用身份**：`call_site`（`id` 含调用方函数实体、路径、起止行列、节点序号、callee 摘要）；`call_events`（`ca62-call-event-1`）一行实际执行一个事件，ID 由入口/父事件/调用点/目标绑定/深度/路径出现序号派生。记录 `display_chain`/`call_chain` 供展示、`target_binding`、`parameter_slots`（形参槽、形参名、实参 typed term）、`contract_assumption_ids`、outcome/原因（含递归/预算）。合同假设 `call_instance = call_event_id`，`parameter_bindings` 必须等于事件 `parameter_slots`，`entry/call_site/target/chain` 与事件一致；检查器拒绝错绑前提或槽位。
- **typed prewrite provider**（`ca62-prewrite-provider-1`）：字段读 binding 的 `read_binding_id/entry/location/field/owner_type/object_id/read_seq/read_version` 必须匹配；来源为 `entry_field` 或 `write`（`value_term` 只能含整数常量/参数引用/一元负/加减乘，`write_event_id` 必须指向同位置真实写事件）；未解析写/回调/别名写给 `status=unresolved` 与 `reason`。每路径模型携带自身 provider，路径签名包含它。
- **采集器求值**：逐路径模型各自代入 binding/provider；assumption 假 → infeasible；opaque/缺 provider/绑定不可得 → unresolved；可行路径结果冲突 → null；只发布一致结果。当前候选求值基准为 `pre_store_value`；`captured_read` 保留历史证据但不等同当前写前值。证据重放从输入重新采集并逐路径复算；`--validate-evidence` 同时做事件图、结构、源码根与整文件一致性校验。
- **链式假设**：纯操作数相邻比较为共享中间项的 conjunction，任何不支持段整条 opaque；联合受支持入口前提须可行才可用于覆盖显示省略，矛盾集合不得覆盖；opaque 前提保留在 `condition_assumptions` 且阻止该行具体求值。分析版本 `ca-2026.12.16`；`call_events` 纳入材料摘要。
