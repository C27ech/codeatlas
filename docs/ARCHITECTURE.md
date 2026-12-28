# CodeAtlas 架构与实现说明

> 本文对应实现基线 v0.2–v0.6，并在 `ca-2026.12.19`（v1.0.0）补充了**面向大型工程的 SQLite 分区关系索引（`partitions.py` / `stream_build.py` / `index_reader.py`）**、**参数化结构骨架与双函数对比（`skeleton.py` / `peer_diff.py`）**、**C#/JavaScript Tree-sitter 跨文件语法前端（`frontends/tree_frontend.py` / `syntax_index.py`）**，以及**无状态 CLI（`cli.py`）与独立极简三栏 Web 界面（`web_cli.py` / `index_browse.py` / `web/dist`）的彻底解耦**（协议详见 [SQL_INDEX_V1.md](SQL_INDEX_V1.md)）。
> 本文说明目标设计如何落到可运行代码、哪些保证是程序化可复核的、哪些边界被有意保留为缺口。

## 1. 一句话定位

CodeAtlas 是一款**本地优先的跨语言静态语义分析工作台**：给定源码、JSON IR、独立汇编清单或交叉编译制品，它不运行目标程序、默认不调用模型，而是把「哪段代码有这种行为」「这个结论在什么条件下成立」「依据来自哪里」「哪些地方还不知道」组织成同一张带版本、带类型、带证据的关系图，并允许人工或可选模型只针对缺口补充**候选解释**。

与关键词搜索的边界：

| 问题 | CodeAtlas 的数据 | 不把它误当成 |
|---|---|---|
| 哪段代码写着这个词？ | 原文与词项索引，带字节/行列位置 | 不代表这段代码具有该业务行为 |
| 哪段代码具有这种行为？ | 行为结论、数值域、前提、证据、覆盖范围 | 不代表业务名称/领域意图 |
| 给定入口和条件走哪条路径？ | 按 `scope.entry` 分开的调用/读写/转移边和条件 | 单次观察不等于所有可能路径 |

## 2. 全流程落点

| 设计阶段 | 实现位置 | 主要产物 | 失败/缺口策略 |
|---|---|---|---|
| P00 清点 | `pipeline.load_project_inputs`、`scripts/build_assembly.sh` | 文件清单、哈希、角色、构建元数据、对象哈希 | 缺失输入记 `diagnostics`，不视为空库 |
| P01 解析 | `frontends/python_frontend.py`、`c_frontend.py`、`ir_frontend.py`、`asm_frontend.py`、`python_structure.py` | 带精确位置/地址的局部 IR、符号、类型、函数摘要；全部 Python 定义的语法索引与调用/导入候选 | 语法/预处理/未建模操作局部化并保留原文；语义不支持的函数仍保留结构实体和调用位置 |
| P02 严格局部化简 | `engine.py` (`arithmetic`, `make_if`, `merge_returns`) | 折叠/消元值、规则编号、步骤记录 | 仅证明值时才投影；保留调用、读写、异常、条件；`and/or` 按顺序短路并返回实际操作数，局部/导入名优先于内建 |
| P03 结构建图 | `builder.py`、`assembly_adapter.py`、`python_structure.py`、`ownership.py` | 目录/文件/类型/字段/函数/未知目标、`CONTAINS`/`DECLARES`；语法未建模函数标 `structural_only`；候选 `CALLS`/`MAY_CALL` 标明 `verified=false` 与依据；可选清单编译逻辑组、归属边与路径上下文 | 未知目标按未解位置单独建节点；候选绑定只作位置召回，不并入已证结论；每个逻辑归属独立关系记录，实体无单值 `parent_id` |
| P04 控制流与路径 | `engine.py` 路径敏感执行、`builder._make_branch_op`、`graphview.py` | 条件分支、按入口 scoped 的调用与转移、递归分量 | 路径超限/未建模循环 → 显式 unknown，不静默丢路径 |
| P05 值流与版本 | `engine.py` (`Val`, 字段版本, 入口特化)、`builder._make_field_op`；`asm_frontend` + `assembly_adapter` 的 vg-1 值/状态版本 | 字段版本、寄存器/私有定长栈槽的 `value_version`/`state_version`/`storage_location`、`DEFINES/USES/FLOWS_TO/READS/WRITES/VERSION_OF/CONTENT/STATE_IN/STATE_OUT`、`arg_origins` | 环境读取每次产生新版本；未知调用后不复用旧值；vg-1 仅覆盖入口函数自身符号路径，未记录不当作零访问 |
| P06 存储与效果 | `engine.py` 的 `read/write/effect/exceptions`、`F02` | 字段位置、条件写回、钳位扣减、外部效果 | 未知调用保留 `open` 与外部效果缺口 |
| P07 调用 | `engine.invoke_target`、`builder._make_call_op`、`assembly_adapter._make_function_relations` | 调用点、直接/回调/间接/尾调用边、上下文、绑定 | 候选不封闭时保留目标集合与 `tgt_closure=open` |
| P08 跨函数推导 | `engine` 内联展开（入口级特化）+ 递归保护 + `merge_returns`；`pipeline._attach_imported_functions` 解析显式 `from … import …` 顶层函数 | 正常返回表达式、条件、效果、假设；跨文件本地模型带 `module_path` 参与内联，缓存键含导入模型 | 递归→不透明 token + partial；深度/路径预算→unknown；动态分派/属性/星号导入不冒充已解析 |
| P09 分类、结构与相似 | `structure_builder.py` | 行为标签、数值等价族、`clamp-decrement` 模式族、相似对、枢纽 | 相似/同构只给候选；数值等价仅覆盖 `normal_return` |
| P10 初次传播 | `labels.py` | 字段名称仅沿同一 `field_entity` 传播；冲突冻结；原符号保留 | 跨 owner 同名、通用函数、结构族、局部值均不继承 |
| P11 基础索引 | `search.py`（纯函数，不读 DB/网络；只读索引按快照对象复用） | 精确词/符号、行为、调用路径、字段读写、结构/未知查询；“哪里调用了 X”同时返回已证调用点和语法候选调用点 | 未分析区域列入覆盖说明；不把相似度/候选绑定当事实；入口过滤按标识符边界解析 |
| P12 补义计划与模型调用 | `enrichment.plan_tasks`、`server.*`、`store.llm_invocations` | M01–M06 任务单、证据白名单、预算与调用记录 | 默认 `disabled`；缺失配置/预算耗尽/失败均不阻塞静态路径 |
| P13 校验与重传播 | `enrichment.validate_response`、`labels.decorate_snapshot`、`server.run_task` | 候选批注、拒绝项、反例、冲突记录、传播标签 | 虚构证据/位置、越权 scope、`always_decrease` 被拒；候选不写事实层 |
| P14 发布 | `store.save_snapshot`/`activate_snapshot`、`pipeline.build_snapshot` | 不可变快照、`current_snapshot_id` 原子指针、增量缓存 | 失败保留上一当前版本；历史快照不删除 |
| P15 查询与反馈 | `search.py`、`graphview.py`、`server.py`、`web/` | 分层结果、证据/缺口、局部图、批注/撤销/确认、观察记录 | 无匹配返回范围与缺口；不声称未分析范围“不存在” |

## 3. 核心数据：版本化快照

实现见 `codeatlas/builder.py` 与 `docs/INTERNAL_CONTRACT.md` §2。

- 一个快照是**不可变 JSON 文档**，存于 SQLite `snapshots.raw_json`；`project_state.current_snapshot_id` 是唯一“当前发布”指针。
- 一次重建生成新 `seq` 和新 `snapshot_id`；旧快照不被修改。`POST /api/snapshots/{id}/activate` 只移动指针，因此回滚天然可逆。
- 快照包含 `files`、`builds`、`entities`、`relations`、`operations`、`claims`、`structure`、`capabilities`、`diagnostics`、`rebuild` 等。任何前端/读图/检索都消费同一份自描述数据。
- **稳定编号**不依赖显示名、批注、模型或行号以外的可变解释：文件 `file:<path>`、函数 `fn:<path>:<name>`、汇编制品实体 `asm:<build_id>:<symbol>`、字段 `field:<path>:<Owner>.<field>`、操作 `op:<path>:L<line>:C<col>:<kind>:<n>`（汇编替代 `L/C` 为真实字节地址）、结论/关系使用确定性短哈希。改名批注绝不改变实体编号。
- **证据与强度**：每条结论含 `strength`（proved / conditional / observed / candidate / unknown / conflict）、`quantifier`、`coverage`、`scope`、`observables`、`basis`、`evidence`、`assumptions`、`unknowns`、`counterexamples`、`lifecycle`。候选明显不等于事实；数学已证与人工偏好分开存储。
- **路径上下文**：调用/转移/读写边、操作和结论都带 `scope.entry`、`scope.build_id`、`condition`、前提；读取时默认按当前入口过滤，防止把 `fixed` 的绑定拼进 `same_result` 的假路径。

### 3.1 关系目录（已实现）

`CONTAINS`、`DECLARES`、`CALLS`、`MAY_CALL`、`TRANSFERS_TO`、`READS`、`WRITES`、`MAPS_TO`、`EQUIV_FOR`、`SIMILAR_TO`。

- **源代码侧**：调用点 → 目标函数（`CALLS`/`MAY_CALL`），并按每个入口分别记录条件和 `chain`；读/写点 → 字段。
- **汇编侧**：真实指令地址上的 `TRANSFERS_TO`（尾转移/回调/间接转移）；直接调用 `CALLS`；经内联 `apply` 的间接回调既记录真实转移（`apply` 函数体内地址），也在调用者调用点记录一条带 `via` 的 `CALLS` 边用于路径检索；未闭合目标单独建 `unknown_target` 节点，不汇总为共享枢纽。
- **跨输入**：`MAPS_TO` 只在 manifest 来源哈希 + 相同符号匹配时建立，并保留方向（源码→制品）；同地址或同形不自动建立映射。
- **结构**：值等价 `EQUIV_FOR` 只限 `domain + observables=["normal_return"]`；`SIMILAR_TO` 只是相似度候选；`MEMBER_OF` 以 `structure.families.members` 提供，不创建可被误认成实体身份的第二套树。

## 4. 语言中立表达式 IR 与符号引擎

### 4.1 前端

- **Python**（`frontends/python_frontend.py`）：只 `ast.parse`，不导入、不执行。支持顶层函数、dataclass/注解字段、局部赋值/复合赋值、`if/else`、提前返回、三元、算术 `+ - *`、简单比较/布尔、纯 `max/min/abs`、函数值参数与入口回调绑定。循环、`try`、`with`、动态分派、装饰器、依赖运行时值的特性保留原文位置并标记 unknown。
- **C**（`frontends/c_frontend.py`）：`pycparser` 语法解析，不运行预处理器/编译器；支持无预处理指令子集、32 位无符号/`_Bool`、回调 typedef、赋值/`if`/`return`/三元、简单结构体声明。预处理、指针算术、位运算、循环、字符串语义等显式拒绝或 unknown。
- **JSON IR v1**（`frontends/ir_frontend.py`）：与原始原型协议兼容，严格校验未知字段、重复字段、类型；`int`/`u32` 数值域、`+ - *`、`if`、`let`、`call`、`unknown`。
- **汇编**（`asm_frontend.py`）：独立符号执行 ARM64（AAPCS64）与 x86-64（AT&T）子集；真实地址来自 `otool -tvV` 清单与 `.s` 指令序列对齐；把符号重定位、栈槽、条件选择、直接/间接转移、被调函数内联都转为统一事件。实现严格离线、不执行制品；未知指令只影响对应函数/路径并保留已知指令地址。

### 4.2 求值模型

`Val` 是不可变值：字面量、参数、函数值、字段读取、算术、条件、`max/min/abs`、不透明结果 `$rN`。`State` 包含局部环境、对象类型、字段堆（带版本）和路径守卫。`exec_block` 对分支采用路径分裂和状态复制；`merge_returns` 合并多正常返回路径：同值消去；多项式等价时投影为较短可读式并保留分支效果；否则构造条件表达式。

关键行为：

| 场景 | 结果 | 规则与说明 |
|---|---|---|
| `rule(x) - rule(x)` | `$r1 - $r2`，两条效果 | 两次求值独立，不因文本相同合并；`y = rule(x); y - y` 因复用同一已求值版本得 `0`，仍保留一次效果 |
| `rule(x)` 条件调用后乘零 | 值 `0`，`flag` 真时仍保留一次效果 | B03 只消去值依赖，不删除求值动作 |
| `fixed` / `same_result` | `(x * 2)` | 内联已知函数后合并等价分支；`same_result` 仍保留 `twice`（flag）与 `add_self`（!flag）两条条件调用边 |
| `choice` | `(flag ? (x * 2) : (x + 10))` | 条件表达式保留，无外部效果 |
| `square` | `((x + 1) * (x + 1))` | 多项式规范形比较，输出保留较短因式形式，记录 B09 |
| `probe_core` | 条件保留，`proof_gap` unknown 结论 | 32 位无符号 `2^31·x·(x−1)` 的模恒等不由当前系数规则证明；不判相等，也不判不等 |
| 递归函数 | 不透明 `$r1`、partial | 递归调用保留一次外部求值并记录链，不无限展开 |
| 未建模循环 | unknown，无正常返回断言 | 位置、原因、未知操作点均可见；其他函数/文件继续可用 |

### 4.3 F02：钳位扣减的下降判据

对每个写回，引擎比较写前旧值与新表达式。识别 `max(0, old − d)`（同一字段/同一读取版本）后输出：

- `pattern: clamp_decrement`、`lower_bound: 0`、扣减量文本与是否已有非负前提；
- 非增条件：`旧值 ≥ 0`（若 `d ≥ 0` 未被前提给出，则附 `d ≥ 0`）；
- 严格下降条件：`旧值 > 0` 且 `d > 0`；
- 证明范围：数学整数域、扣减前无回绕（仅 `int` 域；u32 不凭此形状下结论）。

`builder` 据此生成三条均标记为 `conditional` 的结论：`strict_decrease`、`non_increasing`、`clamp_lower_bound`，并附反例如 `d = 0`、`旧值 = 0`。因此界面/搜索永远不把“写入执行”或“条件下降”表述为“每次都会掉血”。

### 4.4 值版本

- 字段每次读取分配新的递增编号（`state.field_18#v2`），写入后生成新版本；未知外部调用之后的第二次读取不能与前一次合并。`read_around_unknown` 是验收样例（T25）。
- **汇编 vg-1 值/状态版本（可选扩展，T10/T27/T28）**：`asm_frontend._Session` 在入口函数自身符号路径上维护 `reg_versions`/`mem_versions` 影子映射与 trace，不改变符号求值结果；每次寄存器写入、部分写入、内存装入结果和调用结果产生独立 `value_version`，每次位置写入产生独立 `state_version`，寄存器与私有定长栈槽为 `storage_location`。位段来源按位记录：ARM64 `mov w`/x86 32 位写将高位标为 `zero`，`movk` 等部分写入保留旧版本来历，未初始化高位保持 `unknown` 绝不当作 0。`assembly_adapter._make_value_graph` 把 trace 映射为实体与关系；`builder._finalize` 写入 `snapshot["value_versions"]`（schema `vg-1`、status `recorded`/`not_recorded`、counts、builds）。
- `valuegraph.py` 提供只读查询（`trace_value`、`trace_location`、`function_value_graph`、`extension_status`）；`search.py` 增加 `value_versions` 意图，支持“逻辑摘要”“原始访问”“值版本”“使用了 vN”“来源/下游”等问法。旧快照缺少 `value_versions` 时返回 `not_recorded` 说明，不解释为零访问。

### 4.5 多重归属 DAG 与路径上下文（`ca-ownership-1`）

- **身份与归属分离**：逻辑组是 `kind:"group"` 实体（`id: group:<view>:<group_id>`），成员/函数保持唯一实体编号；同组成员关系只由多条 `CONTAINS` 关系表达，每条关系有独立编号、`scope.view_id/category`，`qualifiers.containment_kind="logical_group"`、`supports`（清单路径、声明 ID、证据）。`source` 与 `member` 均为实体 ID；实体上没有 `parent_id`，首个/唯一上层不决定身份。`ownership` 块保存视图、清单路径、计数与冲突；旧快照 `status:not_recorded`。
- **导入顺序无关**：清单按路径排序后聚合；组名/说明冲突保留确定性首选并记诊断，所有名称保留在 `aliases`；同一上层—成员—类别—视图的多次声明合并 `supports`，直接上层按上层实体去重。归属边只进入 `CONTAINS`，不生成操作、调用点或调用关系；`CALLS` 数量不因导入归属变化。
- **路径与上下文**：`ownership.paths_to` 反向遍历有效逻辑归属边，保留每条根→成员路径的 `node_ids`、`edge_ids`、`path_key`、`supports`、逐路径证据；同一共享成员的两条路径指向同一实体。`context_view` 将说明按 `upper_id` 限定到包含该上层的路径；共享说明（`upper_id=None`）进入摘要。根证据 ID 跨路径聚合，`count` 为经过路径数、`shared=count>1`，共同证据只计一次；路径专属证据（如登录文档）不进入同步路径或全局摘要。
- **撤销与保留**：清单重建移除某个上级归属（或查询时传 `excluded_edge_ids`）后，只删该路径及其专属说明/支持；其他路径、共同证据、函数定义、调用边保留。说明自身保留来源但不再适用于已无该上层的路径；`effective` 视图不展示失效说明。归属撤销目前提供重建/查询级语义，未接独立归属编辑 UI 与持久化审计流。
- **环与 DAG**：仅对严格逻辑分组边（`containment_kind=logical_group`）检查环：按确定顺序加入前测试新父节点能否从子节点可达；成环候选仍保存为 `CONTAINS certainty="conflict"`，`qualifiers.hierarchy_conflict=true`、写入 `ownership.conflicts` 与 `ownership-hierarchy-cycle` 诊断，但不进入 `direct_uppers/paths_to`；`CALLS/MAY_CALL/REFERS_TO`（含递归）不参与该检查且可成环。系统不维护全局单父树。
- **视图隔离与说明身份（审计修复）**：无 `view_id` 时 `paths_to/context_view` 按视图分别遍历并给每条路径返回自己的 `view_id`；说明同时按 `view_id` 与路径节点筛选，视图内共享说明只进入同视图路径，不会跨视图泄漏。未声明 ID 的说明用 `auto:<manifest>:note:<n>` 唯一编号；显式同号但上层/成员/文本/作用域不同会记录 `ownership-note-id-conflict` 并把声明隔离成独立说明，证据不互串。成员先按实体 ID 或 `path+symbol` 解析成同一实体，再合并同一条归属的所有 supports/evidence。
- **统一判环**：组间 `CONTAINS` 不论来自组 `parent` 还是 memberships 的组目标，都进入同一个按视图的可达性检查和冲突隔离；调用/引用/递归关系不参与。`paths_to` 的候选顺序仅由关系 ID/实体 ID 决定，显示名只影响 `path_label`；`path_key = v:<view>|e:<有序关系ID>`，不随更名变化。
- **查询限定与完整性**：`paths_to` 显式 `from_id` 先做起点限定，再应用 `max_paths`/`max_depth`；共享后缀按起点去重并附 `upstream_paths`；`context_view.summary` 带 `complete/truncated/limit/max_depth/truncation_reason/continuation`。搜索对明确但无法解析的起点/终点直接报错，不再退回全图；同名多实体返回歧义候选，不按顺序选择；通用路径/上下文说明不硬编码登录/同步样例。
- **查询与 Web**：`ownership.direct_uppers/group_members/paths_to/paths_bundle/context_view/resolve_node` 为只读 API；`/api/ownership` 提供概览/上下文；`search_snapshot` 的 `ownership` 意图支持“直接上层 / 有什么成员 / 从 X 到 Y 的功能路径 / 用途说明 / 功能上下文”。Explorer 的 `OwnershipNavigator` 按路径显示“展开/折叠”、面包屑切换节点、选中/高亮；状态以 `{snapshot_id, source_hash, view_id, member_id, selection:{path_key,edge_ids,node_id}, expanded:[...]}` 写入 localStorage，刷新后恢复，跨快照先按 `edge_ids` 重新验证（更名可恢复、删边只清理失效项）；状态辅助在 `web/src/lib/ownershipNav.ts`。T01-M2 已通过 Safari 实际复核（两条路径独立展开、切换同步/面包屑、刷新恢复、客户端更名后跨快照恢复、删边后只清理失效路径并保留同步选中/展开）。

## 5. 结构、等价与相似

`structure_builder.py` 在快照构建期计算：

- **数值等价族**：只对 `modeled`、无外部效果、无读写/异常、存在纯多项式 `poly_signature` 的函数分组；同 `(domain, poly_signature)` 且成员 ≥2。族内 `EQUIV_FOR` 成员指向代表，范围固定为 `normal_return`。因此 `twice/add_self/fixed/same_result` 可同族，但不会传播调用次数、路径或业务含义；`u32` 与 `int` 绝不混族。
- **`clamp-decrement` 行为模式族**：由 F02 写回动态生成，只共享计算描述。成员差异逐项列出字段、独立界面线索、位置（如 `health_bar` 对 `shield_bar` 对无线索）；置信度固定为 `candidate`，不证明同义。
- **相似对**：以行为/结构标签、调用与字段邻接、控制形状、效果维度做加权 Jaccard；空维度不伪装成相似；要求有真实可比证据（操作重叠、邻接或数值同形），并显式列出不同点（含数值域）。只用于排序/探索，不授予等价或改名。
- **枢纽**：按入口无关的调用者集合与字段读写操作数统计，不把高入度当业务重要性。

## 6. 命名候选、传播与可撤销

`labels.py` 的确定性规则：

1. 批注生效需同时满足：`valid_from_seq ≤ snapshot.seq`、`revoked_at_seq is None or revoked_at_seq > snapshot.seq`、目标实体存在、未处于终态。撤销不物理删除历史，早于撤销版本的快照仍可读到当时状态。
2. 同一目标存在多个不同 `display_name` 的 active `kind=name` 批注 → 该目标 `has_conflict=true`、`display_name=null`，其所有名称传播冻结；撤销其中一个后剩余候选自动恢复。同名批注兼容合并，`source` 优先级 `user > rule > model`，`confirmed` 任一为真即显示已确认。
3. **同一字段实体**的传播范围：`READS`/`WRITES` 指向该字段的操作；`location.entity_id`/`field_entity` 明确引用的操作；调用实参 `arg_origins` 来源为该字段的调用点，在 `role_labels` 标出“候选 name（更新前值 / 读取值 / 实参值）”，通用函数本身不改名、全局参数不继承。
4. 不传播到：同名不同 owner 字段（`PlayerState.field_18` ↔ `InventoryState.field_18`）、通用函数名/参数名、结构族其他成员、同值/同形局部值、仅结构相似或同一偏移的其他对象。
5. 显示名永远只是显示层：原 `name`、实体编号、源码、数学结论、`README`/证据中的原文保留；`effective_labels` 在 API 响应时按 `(snapshot.seq, annotations)` 实时计算，不写回快照 JSON。
6. 撤销后，API 重建有效标签与搜索别名；独立结论（如 `strict_decrease`）不会随批注撤销而消失。验收 T17 以合成批注验证 health→shield 与撤销残留检查。

## 7. 有界模型补义（默认零调用）

- `enrichment.plan_tasks(snapshot, mode)` 只从当前快照动态装配任务与证据，不写库、不联网；对 health 场景生成 F18/F24/Inventory M02、模块 M01、族 M04、通用函数 M03 等任务。每条证据带真实 `ref`、类型、位置、实体/操作/结论来源；反例/对照证据标 `role="counterexample"`，不参与命名依据。
- 缓存键 `task_cache_key` 包含任务类型、模板版本、目标与作用域、规则版本、直接证据内容、材料范围、模型/参数版本；不含易变 `snapshot_id/seq`。服务端以 `(project, snapshot, cache_key)` 幂等存任务。
- Provider：
  - `DisabledProvider`：默认；不发任何请求。
  - `ScriptedProvider`：确定性离线演示模型（健康字段→health/护盾→shield、无线索库存字段→abstain、M01/M03/M04/M05/M06 结构化响应）。
  - `OpenAICompatibleProvider`：仅设置 `CODEATLAS_LLM_BASE_URL` / `CODEATLAS_LLM_API_KEY` / `CODEATLAS_LLM_MODEL` 后可用；请求只包含固定 system prompt + 当次任务的证据白名单，不包含快照整包或任务私有字段。默认未配置时被 API 以 422 拒绝；测试中不发真实网络请求。
- `validate_response` 在执行器硬核验：
  - 任务号/目标/类型不匹配、非法 disposition、结构错误、未知/越权证据或位置（`entity_id`/`operation_id`/`claim_id`/`location` 含数字等）、重复或互斥命名建议、M04 给整族命名等均被拒绝并保留原因；
  - 命名建议必须引用**被引用且非对照**的独立线索，否则该建议拒绝；全部因此被拒时状态降级为 `abstained`；
  - `always_decrease`/“每次都会下降”断言即使证据只支持条件下降也一律拒绝并附 `d=0`（及旧值=0）反例；其他无法核验断言仅标记未核实，不发布；
  - 接受项只生成 `source=model` 候选批注（`confirmed=false`），不能改写数学结论层；模型冲突候选会被记录为冲突并冻结传播。
- 预算与审计：每次实际非缓存调用（包括失败/被拒响应）记录 provider、model、耗时、token、状态；预算耗尽返回 429，不阻塞静态检索/阅读。任务缓存命中不扣预算、不再请求。任务可忽略；被忽略任务不能被执行（409）。

## 8. 检索

`search.py` 是纯函数 `search_snapshot(decorated_snapshot, query, limit, filters)`：

- 查询预处理识别引号精确词、表达式/符号、`文件:行`、路径、自然语言意图、架构/优化级别（`ARM64 O2`、`x86-64 O0` 等）、限定功能与字段别名；输出可检查的 `parsed`（意图、词项、过滤、解释与缺口）。
- 索引直接从快照结构、有效标签、关系/操作/结论与原文构建；召回渠道包括原文词项、行为标签与结论、调用/路径边、字段读写、结构族/相似与未知点。候选别名命中单独标记，既保留原名又说明依据；冲突候选不提升为业务名。
- 分组顺序：先按资格与问题类型（事实/运行/精确原文），同组再按证据强度 `已证 > 条件成立 > 已观察 > 候选/未知`，然后比较直接操作类型、目标绑定精确性、路径完整度、独立命中渠道数、路径长度与稳定位置。模型相似度不能越级。
- 已覆盖问题族见 `docs/INTERNAL_CONTRACT.md` §5 与 `tests/test_search.py`（73 项）；所有查询都会返回覆盖范围/缺口说明，`limit` 只截断展示并标明总数，不宣称完整。
- 示例：
  - `哪些函数正常返回零但仍调用外部函数？` → `keep_effect`、`called_once`（`called_twice` 排除）；
  - `正常返回结果对所有支持的输入均为 x 的两倍` → 按数值等价族/行为标签召回；
  - `哪里会降低生命值？` 在无候选名时按严格下降/下界扣减兜底并声明业务名未知；在 `health` 候选生效后仅定位 `PlayerState.field_18` 的写回点 `update_health`；
  - `ARM64 O2 里哪里调用 apply` → 0 个且解释该优化版本没有 `apply` 中间调用，值关系仍可命中。

## 9. HTTP API 与 Web 工作台

- `codeatlas/server.py`：仅标准库 `ThreadingHTTPServer`；同源提供 `/api/*` 与 `web/dist` 静态资源（SPA history fallback）。JSON 错误统一 `{error:{code,message,details}}`，状态码 400/404/409/422/429/500。
- API 明确定义见 `docs/INTERNAL_CONTRACT.md` §8；浏览器端 `web/src/api.ts` 严格走同源 `/api`；mock 仅在编译期 `VITE_USE_MOCK=1` 时启用，不影响生产构建。
- `web/`：React 18 + TypeScript + Vite，7 个页面：
  1. 总览 Dashboard：观察简报、工作区、当前快照、统计、快捷问题、证据/能力入口；
  2. 搜索 Search：问题输入、过滤（入口/构建/范围/强度）、解析说明、分组结果、选中详情与证据；
  3. 代码与关系 Explorer：文件/实体索引、原文高亮、焦点档案、局部 SVG 关系图（实线/虚线/点线+图例+可访问路径）、入口条件与深度控制；
  4. 语义命名 Propagation：字段档案、有效标签、提交前影响预览、依据选择、冲突处理（撤销已有/允许冲突）、撤销确认与残留检查、批注历史；
  5. 模型补义 Enrichment：Provider/预算、任务队列、可见证据、校验结果、被拒断言/反例、调用日志；
  6. 版本与构建 Artifacts：快照时间线、增量/全量重建、回滚、四份编译矩阵、`same_result`/`split_same` 对照、运行记录、映射表；
  7. 验收 Verification：T01–T26 分组矩阵、系统健康/完整性、已知边界。
- 设计方向：暖纸色 + 墨色 + 钴蓝/朱红/松绿，衬线大标题与等宽技术数据混排，细网格与分栏；无外部 CDN/字体/图片依赖，`web/dist` 已随仓库提交，启动无需 Node。响应式断点 1024/768/390 下无横向溢出。

## 10. 持久化、并发与一致性

- SQLite WAL；所有写操作在 `RLock` + 事务内完成；快照发布与 `current_snapshot_id` 更新在同一事务；重建失败不会写入/替换当前版本。
- 表：`projects`、`snapshots`、`project_state`、`counters`、`settings`、`annotations`、`tasks`、`analysis_cache`、`observations`、`llm_invocations`、`activity`。
- 分析缓存：源代码函数按“入口 + 可达闭包 + 类型/域/路径 + 规则/分析器版本 + 所有函数名”的 SHA-256 取键；汇编构建按 `.s`+`.lst`+签名+构建元数据取键。全量模式忽略缓存（但仍刷新缓存条目）；增量模式命中即复用，未命中则分析并回填。`tests/test_incremental`（T22）证明修改一处注释/前提后，增量与全量的规范化快照完全一致且只重算受影响闭包。
- 批注时间语义（`valid_from_seq` / `revoked_at_seq`）与快照 seq 解耦于物理行；切换当前快照仅移动指针。
- 活动记录（activity）与模型调用日志用于审计，不参与事实推导。

## 10.5 v0.6 首批（B0–B4：清单/存储证据/自动预处理/只读查询）

- **输入与发布**：`inventory.py` 生成完整 `inventory-1`（路径/内容 ID/角色/选择与分析状态）；`pipeline.build_snapshot(..., batch_limit, batch_offset)` 支持输入分批与续批，中间快照不可发布；`build_snapshot(..., prep_batch_limit, prep_cursor)` 支持预处理累计切片恢复。`Store.save_snapshot` 在发布前验证 `preprocess` 引用端点，失败保持原 current；旧快照无 `preprocess` 返回 `not_recorded`。
- **真实存储证据**：`storage_frontend.py` 驱动真实 Python 求值器逐别名分支产出 `storage_evidence`（V01–V04/V17）；`engine` 区分已知字段字面内容与读取结果版本，直接 `return obj.field` 物化供应写内容，公式读保持独立值版本；`alias_constraints` 仅在显式调用时施加。T29/T31 全量前端与真实生命周期事件仍未接入（均 partial）。
- **自动预处理**：`preprocess.py` 在 `build_snapshot` 返回前调用 `query_index.py`、`usage.py`、`checklist.py`，发布 `preprocess`（schema `prep-1`）含 `manifest/capabilities/indexes/usage/checks/impact_base/packets/dependencies/frontiers`；C01–C07 随适用于已建模对象自动执行，`internal_requests=0`；`validate_preprocess` 校验支持/证据端点与检查唯一性；`diff_preprocess` 计算源集合失效与反例位置。
- **只读查询**：`query_api.py` 仅读已发布快照/预处理，实现 `describe/lookup/walk/inspect`、`ca-query-1` 严格校验、约束保持（`constraint_lost`）、权限过滤与游标作用域绑定；`POST /api/query` 接入，`match/impact/diff` 明确 `unsupported`（B5）。新增 `tests/test_v06_inventory_publish.py`（5）与 `tests/test_v06_query_api.py`（11）；交付报告见 [V06_B01_B04.md](V06_B01_B04.md)。分析版本 `ca-2026.12.11`。

### 10.6 preprocess-a983770 可靠性修复（B1–B4）

- **事实/来源一致**：`storage_frontend` 以各别名分支的实际返回结果决定函数返回与 `normal_return` claim；条件返回发布 `strength=conditional/coverage=partial` 且无无条件 `proved/closed` 归一化数值；`storage_evidence` 按 (entry, field) 发布；提供者按 path+calling function+line+col 定位内联写；未知调用屏障撤销当前 provider（保留 historical/partial/gaps）；`states/read_results` 为独立规范登记，`validate_storage_evidence` 校验根、usage、packet 副本以及真实读写操作/字段，拒绝来源交换、状态/读结果缺失、值篡改与失效操作。
- **发布校验**：`validate_preprocess` 要求 manifest/capabilities/indexes/usage/checks/packets/impact_base/dependencies 齐全、摘要与版本匹配、双向关系索引无缺边/悬空、packet 检查引用有效、全部 storage 证据副本与根一致；`Store.save_snapshot` 在事务前拒绝损坏候选并保持 current。
- **批处理与覆盖**：`run_preprocess` 在非批模式统一推导全部适用主体；在 `prep_batch_limit/prep_cursor` 模式按主体顺序只推导累计所需检查并发布累计前缀，最终切片与全量一致；`batch_offset` 超界显式 `ValueError`；配置选中的排除目录输入进入完整清单；`check_requirements` 可显式注册唯一性条件；C01–C07 记录与函数/值/状态/位置主体覆盖；`known_chains` 枚举上游多路径；开放调用进入 C03/C07 缺项与 `impact_base.unknown_frontier`，写操作进入 `write_anchors`；`C` 能力按实际文件/执行登记。
- **只读查询约束**：`execute_query` 校验请求快照与实际发布快照完全一致（`snapshot_mismatch`），`POST /api/query` 对不存在版本直接错误而无回退；`scope` 全键先验证（entry_id/guard_ids/view_id/path_edges/build_id）；`walk` 按实际 owner/方向返回邻居与正确 id/source/span，开放 CALLS 出向不会被报 closed；游标同时绑定权限摘要、快照、规范化 op/args/scope/limit；`inspect` 受 scope/权限与 limit/cursor 约束，仅返回请求 `parts` 对应投影与顶层材料。
- **工作负载实测**（`docs/review/preprocess-a983770/workload.py`）：1108 个函数全部拥有 C01/C03/C05/C07 与 packets/usage/impact_base，6936 条检查（均为已建模范围 partial，不称全工程闭合）；分析版本 `ca-2026.12.12`。新增 `tests/test_preprocess_audit.py` 14 项。

### 10.7 执行上下文身份（context-37bbe1d）

- **统一身份**：静态实体/操作保留源码身份；分析入口（规范函数 ID + guard）贯穿 engine 求值 trace、`storage_evidence` 分支、usage 事件、关系 `scope.entry` 与查询结果。状态登记 `provider_state` 与读取结果 `read_result` 纳入入口/调用者/事件序号，碰撞显式报错；helper 内联读取全部分配到当前入口并逆查真实提供写。跨 helper 的返回值由入口求值结果决定，等价提取 `p.n`/`get(p)`/`relay(p)` 的 72 个程序与独立 oracle 一致；多对象参数与跨文件同名类型保守未决/局部诊断，不发布错误全称数值。
- **入口作用域查询**：`walk` 对全部边据关系 `scope.entry`（或汇编 `scope.function`）过滤；`CALLS/out` 的 `id/target` 为被调函数；`path_edges` 校验视图与连续链；`inspect` 按 `entry_id/guard_ids` 过滤 usage/证据，互斥 guard 显式拒绝，写操作返回 `provider_consumers`。同名短名歧义入口拒绝。HTTP `/api/query` 与库层同口径。
- **恢复、预算与失效**：`next_cursor` 自描述 `prep-resume-1` 状态（快照/输入/版本/模板/假设绑定 + 已完成主体检查记录 + 发布前缀数），跨进程逐页只推导未完成主体，末页直接完成；游标输入变化拒绝。usage 链枚举有显式预算和 frontier，`diff_preprocess` 以使用投影指纹使上游/写入依赖失效。
- **推导感知发布校验**：`validate_preprocess` 对照真实写操作值、`branch_results`、`normal_return` claims/实体结果、`impact_base` 调用与写锚点、`owner_by_op`、`field_traces` 重算事件与调用图重算 known_chains、packet 主体完整性；所有篡改事务前拒绝。分析版本 `ca-2026.12.13`，新增 `tests/test_context_audit.py` 8 项。

### 10.8 v0.6.2 首批（CA62-00–07：M1 判等、证明契约、旧规则隔离、独立验收）

- **M1 数值判等**：`polynomial.py` 为一次比较建共享绑定原子表，白名单 `int/u32`；u32 字面量先模归一再消零；规范项表相同才出 `equal` 证书，项表不同需有具体可复核输入才报 `different`，否则 `unknown(normal_forms_differ)`；资源上限（深度/项/乘积对/次数/系数位/展示）超限给 reason/usage。engine 的 `make_if/merge_returns/_behavior_tags/_poly_signature` 改用该结果；超限记录 `polynomial_*` proof gap。参考 6320 对全匹配、每域 500 变形 0 误证/0 漏证。
- **证明契约与隔离**：`proof_types.py` 定义 `ca-assertion-1` 四谓词（normal_return/return_scale/strict_decrease/external_call）、形状/引用/语义分层校验与独立根支持结算；`proof_policy.py` 对旧 `.13` 快照生成只读隔离投影（claims/tags/poly_signature/等价族/搜索证明均不得作当前证明，历史值保留为 `legacy_original_*`），搜索/查询/bootstrap/结构构建共用。旧库原文不修改。
- **独立验收**：`scripts/v062_acceptance.py` 校验冻结身份、七表摘要/行数、19 样本、12 个 gate probe 单点变异、M1 实际适配与旧库隔离；未接通项显式 `not_run`。当前分析版本 `ca-2026.12.14`，新增 `tests/test_v062_first_batch.py` 12 项。

## 11. 验证与已知边界

**验证资产**：

- `tests/`：原有 `test_core.py`（旧原型）、`test_observations.py`（8 位穷举）作为回归基线保留；新增引擎/快照/图/API（`test_codeatlas.py`、`test_api.py`）、汇编（`test_asm.py`，47 用例）、检索（`test_search.py`）、传播/补义（`test_enrichment.py`，62 用例）、Python 结构索引（`test_python_structure.py`，23 用例）、验收负对照（`test_acceptance_review.py`，10 用例）、独立评审回归（`test_review_fixes.py`，18 用例）、vg-1 值版本（`test_value_versions.py`，7 用例）、多归属/路径上下文（`test_ownership.py`，9 用例）与 vg-1 独立复测回归（`test_vg_review_fixes.py`，6 用例）、T32 比较基准（`test_t32.py`，4 用例）、多归属审计回归/负对照（`test_ownership_audit.py`，17 用例）、temporal 审计回归（`test_temporal_audit.py`，7 用例）、storage 审计回归（`test_storage_audit.py`，10 用例）、byte-origin 审计回归（`test_byte_origin_audit.py`，6 用例）与 alias-lifetime 审计回归（`test_alias_lifetime_audit.py`，10 用例）。当前共 **379 项**，由 `python3 -B -m unittest discover -s tests -q` 完整列出。
- `codeatlas/acceptance.py` 实时计算 T01–T26，`docs/ACCEPTANCE.md` 由 `scripts/export_acceptance.py` 在临时库上生成。当前 **26 通过 / 0 部分 / 0 未通过**（T10 已由 vg-1 值/状态版本图通过）。
- `codeatlas/acceptance_v03.py` 单独计算 T27–T40（不计入 26 项）：当前 **T27、T28、T30、T32 通过，T29、T31 部分通过，T33–T40 明确 `not_run`**（4 通过 / 2 部分 / 0 失败 / 8 未运行）；另计算 T01 多归属补充 `T01-M1..M5`（**5 通过 / 0 部分 / 0 失败**，M2 的 Web 多路径导航已实机复核），`/api/acceptance` 以 `extended` 与 `ownership_acceptance` 字段分别返回，不混入 T01–T26 计数。
- `experiments/observations.py` 保持原 65,536 输入全量对照结论（值相同/进位不同/日志不同/三项全开）。
- `scripts/verify_all.sh` 离线复跑全部测试、CLI 与验收。
- 独立评审脚本（评审方单独提供，本地 `docs/review/`，未随仓库提交）`recheck.py --check` 在固定 `f89bda4` 输入与当前工作区均 `flags=[]`；复测表与修复详情见 [REVIEW_FIXES.md](REVIEW_FIXES.md)。

**独立评审后的实现补充**：

- **正确性**：`and/or` 三操作数短路/操作数返回、局部与导入名遮蔽内建、比较谓词显示；未知调用导致字段旧值失效时，F02 严格下降降为 `partial` + `captured_read` 基准而非 closed；源码/制品哈希与 manifest 实际比对，失配时隔离映射与签名，不靠名称恢复；ARM64 移位/扩展与 x86 位宽处理，未支持组合显式降级。
- **结构级调用图**：`python_structure.analyze_file` 提取全部函数（顶层/方法/嵌套/异步）、调用点与导入；builder 新增 structural-only 函数实体和语法调用操作。候选边 `certainty=candidate`、`verified=false`，记录 binding basis 与 `target_closure=open`；检索调用点返回它们并显示“绑定未核实”。固定 `f89bda4` 自分析得到 809 个函数实体和 3658 `CALLS` + 36 `MAY_CALL`（语义仍全 unknown）；42 道调用位置题的“哪里调用了 X”从 0/42 提升为 42/42（前五）且首条 42/42，直接符号前五 42/42。
- **独立汇编与输入**：自动发现 `.s/.asm` 并送入汇编前端；没有 listing 时不造地址，用文件/函数/行/序号作键，adapter 按行与条件连接真实转移/调用上下文。
- **验收自身**：T16 传播异常不再被吞；T19 校验真实文件行界、实体/操作/结论存在性、真实两倍集合与真实调用边，title 伪造或 9999 行不再通过。
- **v0.3 第一批值/状态版本（vg-1）**：`asm_frontend` 追踪入口函数自身路径上的寄存器与私有定长栈槽，`assembly_adapter` 发布 `value_version`/`state_version`/`storage_location` 与 `DEFINES/USES/FLOWS_TO/READS/WRITES/VERSION_OF/CONTENT/STATE_IN/STATE_OUT`；`valuegraph.py` 与检索新增值版本/原始访问/使用/来源/下游查询；T10（重开快照后寄存器与栈槽顺序重用、正反查）通过；T27（ARM64 O0 `sum` 栈槽 153 写、154/155 读、加法两个输入槽）与 T28（全写后 `movk` 保留高位 / `mov w` 清零高位 / 未初始化高位保持 unknown）通过；旧快照缺少 `value_versions` 返回未记录；合成 `wide_unknown` 与 T10 反例均有测试。
- **T32 比较基准（版本校验 + 精确绑定）**：`temporal.claims_by_basis` 与 `pre_write_claims`/`entry_exit_claims` 读取三基准。字段事件记录对象身份（`u=t` 与内联参数共享基值）、`read_version`/`pre_write_version`/`post_write_version`/`source_op` 并序列化为 `snapshot.field_traces`；F02 仅当被减数读取版本仍等于写回前版本且无未知调用屏障时发布 closed/`pre_store_value`。显式/别名覆盖后保留历史 `captured_read`（partial）与独立 `entry_exit`；entry_exit 要求首读为入口版本、末次 F02 写后无未知调用且无可能别名写入（两形参可能同址时不给无条件净变化；不降级整个函数）。搜索以 `_claim_exact_for_op` + 精确 predicate + canonical basis（legacy untagged F02 视为 pre_store；`pre_write`→pre_store）过滤 strict/noninc/lower，禁止按字段/函数/行号/谓词子串移植。`test_t32.py` + `test_temporal_audit.py` 验证 20 种程序、`field_traces` 版本/源操作、搜索绑定和故意破坏负对照。
- **storage-4583e12 复审（跨函数状态、顺序、证据身份、读取/存储分离、T30）**：`_invoke_named` 把调用方 `stale_locs`/`unknown_epoch` 传入被调函数，并在正常返回状态上合并回来，因此一层/两层辅助函数与跨文件导入都保留未知回调屏障；unknown 轨迹事件经 path/call op 反查实际调用。复合赋值先记录左侧读取、再求右侧（右侧可写同字段），写前版本取右侧结束后的当前版本，最终用捕获的左侧值与右侧结果计算。字段轨迹带 `path`，builder 以 `(path,caller,line,col,kind,location)` 关联操作（unknown→call），同名函数/字段或内联上下文不再互相覆盖；搜索字段解析保留所有同等强度候选，跨文件同名 `Tank.fuel` 的写/读/严格下降均按字段实体分组。`_write_after_read` 只在真实写入后认定覆盖；两次无写读取共享同一存储状态，任一读取用于 F02 都可保留 pre-store/entry-exit（中间有写入/未知调用则不行）。汇编状态新增字节叠层 `mem_bytes`，覆盖写按小端字节半开区间重组（写1、偏移5写2→偏移4读513），并生成带逐字节来源段（p,q,q,q）的 `memory_reconstruct` 值/合成状态；真正未初始化仍 unknown/未初始化。T30 通过；T29 仅部分通过（对象身份/别名写入与读取状态分离已有，条件同址/分离分支与结果反查未做）；T31 未运行。T32 验收轨迹校验加严：每个事件必须链接真实且同 path/函数/位置/类型的操作、序号与读写时序一致、hook 模式必须保留 unknown 事件与 call source_op；5 种故意破坏全部拒绝。分析版本 `ca-2026.12.8`。

- **byte-origin-eae43f99 复审（地址身份、读取投影、字节来源反查、T31）**：ARM64 `_effective_addr` 只接受 SP 基址 `Addr`；常量基址不得转换成栈偏移（无 SP 具体值证据时 `AsmUnsupported`/unknown，保留原操作与原因），SP+8192 与常量 8192 不再误合并；SP 推导的 stackbase 0/1/4 两架构仍得 2/513/1。`_mem_load` 的字节读取成为存储状态的投影而非写入：逐字节记录 `write_state/content_token/source_byte/store_offset/store_size`；未知宽读不覆盖已有窄槽 `mem_versions`，已有字节读继续指向原写；稳定投影键复用同一合成状态（连续两读两个 memory_read 结果、同一 STATE_IN），逐字节段带写状态/源字节下标；合成状态 `trace_value(..., direction="up")` 返回 `contributors`（原始写操作、值/写状态、字节范围），重复写共享内容值时仍按写状态区分 `[0]` 与 `[0,1,2]`，符号+常量混合保留已知来源依赖。Python `_read_field` 统一普通与复合赋值左侧读取：每次读取独立 `read_seq/read_version`，hook/可能别名后的 `t.fuel += d` 使用新读取；写入挂接该读取身份。`storage_model.py` 提供公共 `FieldAliasStore`（T29 同址/已证分离/未定四行与 T32 写前/历史/净变化对照）和 `LifecycleModel`（T31 合成事件：生命周期复用未初始化+物理残留、同分配点多实例、身份未定条件更新、未知布局候选/撤销/增量重建）；T31 当时标通过，alias-lifetime 复审后改为部分通过（真实前端未派发生命周期/布局事件）；T29 仍部分通过（Python/汇编前端证据未全部接入公共层）。`_t30` 验收核对逐字节提供者、覆盖无缺口/重叠、值/写状态、来源与派生、FLOWS_TO/STATE_IN/STATE_OUT 真实端点及 contributors；7 种破坏全拒。分析版本 `ca-2026.12.9`。

- **alias-lifetime-75447b5 复审（联合条件状态、分支证据、重放撤销、T31 部分）**：`LifecycleModel` 改为显式联合分支（每分支独立 initialized/physical 字节视图），`ambiguous_write` 按当前分支×存活目标克隆并真实写入，返回目标/写前值/条件；`ambiguous_read(same_reference=True)` 跟随上次选中的同一引用，默认跨目标给出可能集合。C=11,D=22 选写99 后读 C/D 为 {11,99}/{22,99}，独立未决读 {11,22,99}，同引用读 {99}；确定写 C=55 保留 {(55,22),(55,99)}；已结束实例不进入 live 写目标；部分初始化读返回已写字节 provenance（B2 的 source_byte 0/1）与两端 A4 残留；直接执行与 JSON 重放/追加写一致。`FieldAliasStore` 的 `_merge_condition_results` 永远保留分支条件/对象/状态（仅提取公共值/provider）；未知别名 q 写99 后读 q 与 state_of 均保留 same/distinct 两分支；缺失字段读给出显式未初始化分支且无 KeyError/半条事件；显式/自动操作号经 used_ops 去重；三引用显式 `NotImplementedError`。T29 场景变量独立，`write_q` 指向写1；未定分支真实按分支写回 p（101/12）并重读出口，输入读取提供者与最终写提供者分开；撤销/重放保留 C 候选、D 有效布局、U 候选，重放后自动写 ID 不冲突。内置 `_t29/_t31` 按条件逐行校验并拒绝 8 种破坏；T31 验收改为联合状态且标 **partial**（模型层通过，真实前端未派发事件）；T29 仍 **partial**（前端桥接未做）。`_t29/_t31` 定点破坏对照见 `validator.py` 10/10。分析版本 `ca-2026.12.10`。

**v0.3 多归属与路径上下文（`ca-ownership-1`，T01-M）**

- 新增 `ownership.py`、示例共享组件 `examples/ownership/network/request.py` 与清单 `examples/ownership/login.json`、`sync.json`，以及共享组件上下文验证 `tests/test_ownership.py`。`request` 只有一个函数实体，归属边为 `group:function_map:login → request`、`group:function_map:sync → request` 和两条客户端分组边；无 `parent_id`。
- 导入顺序、清单重建与查询排除均有测试；多视图说明按 `view_id`/路径隔离，隐式说明按来源编号、显式冲突说明隔离并诊断；`parent` 与 group-target memberships 统一判环；129 上层/33 层深度/共享后缀与稳定 `path_key` 有回归。`T01-M1..M5` 全通过；`T01-M2` 的 Web 多路径导航见 §4.5 与 `web/src/components/OwnershipNavigator.tsx`，经 Safari 实际交互复核。
- **ABI 级数值修复（审计第二轮）**：x86 AL/AH/AX 部分写按物理 64 位合并，保留未被覆盖的高位（18 个组合全为 1，未写对照 6 个全为 1），EAX 32 位写仍清零高位；高位未知时保持 unknown。内存状态 CONTENT 改为实际写入值：`addl $3,-4(%rsp)` 的状态内容依次为 12、15（保留旧内容及加数来源）；`strb`/`str w` 等窄存先按访问宽度得到 8 位实际内容 1，再关联来源值的低 8 位；栈读、CONTENT 边、来源位段与求值一致。

**仍然保留的缺口与明确不声称**：

- **多归属仅覆盖清单声明**：不从目录、调用或同名自动推断职责；模型/人工新用途尚无独立编辑/撤销 UI 与持久化审计流；Web 导航已接入展开/折叠/面包屑/高亮/跨快照状态恢复，但不提供拖拽编辑归属或在线撰写说明。归属路径不是调用路径，不新增调用点；撤销以清单重建与浏览器实测验证；跨视图共享证据单列，不与同视图共享混算。
- **vg-1 的边界**：值/状态版本覆盖入口函数自身符号路径的寄存器与私有定长栈槽；内联被调函数由各自入口另行记录；任意指针/堆对象/条件别名与生命周期仍不在汇编前端内建，但字节读取投影与来源反查已闭合（限小端普通非对齐栈访问）；不含并发/原子/易变/设备访问、循环合流、异常出口与入口出口净变化。T11 仍按属主身份建模。T30 通过；T31 仅在 `storage_model.LifecycleModel` 合成事件模型层通过（验收标部分，前端尚未派发这些事件）；T29 公共别名表完成但前端桥接部分；T32 通过；T33–T34 未运行。
- **T27–T40 是独立扩展目标**：当前 T27/T28/T30/T32 通过，T29/T31 部分通过；T33–T40 为 `not_run`，不计入通过数。T29 的条件分支/提供者在 `storage_model.FieldAliasStore` 中可测（三引用显式不支持），但 Python/汇编 AST 前端及快照 claim 尚未把全部别名证据接入；T31 仅在合成事件模型层验证联合条件写/生命周期复用/多实例/未知布局/选择性重放（验收标部分），前端未派发生命周期/布局证据；T30 限小端普通非对齐栈访问且 ARM64 常量基址保守未建模。分支/循环/事件留给 T33–T34；T35–T39 未实现；T40 未开展。
- **语义覆盖仍不通用**：自分析 809 个函数仍全部 `unknown`；结构图只证明语法位置，不证明动态绑定、返回值或副作用。无注解的 9 个两倍函数仍不会被证明（弃答而非误报），尚无“假设参数为内置整数”模式。
- **跨文件范围**：只精确处理显式 `from … import …`（含相对导入/别名）顶层函数；不处理 `import a; a.fn()`、星号/重导出、实例方法/动态分派、全局可变状态与循环导入。
- **汇编范围**：支持样本相关子集与移位/扩展，但 `ror`、寄存器变量移位、预/后变址、FP/SIMD/原子/复杂内存等仍降级；独立文本无真实地址，无法代替反汇编器或目标执行。
- **验证深度**：T16/T19 已加负对照，其余验收条目尚未逐项变异测试；无真实 LLM 的质量/成本或真人理解时间对照，`evaluation.md` 六组试验未开展；性能基准仅限当前小/中型工程。

**T10 的落地方式（原 `partial` 已关闭）**

- 合成的 `_reuse` ARM64 函数：`mov w0,#1; add w1,w0,#1; mov w0,#2; add w2,w0,#1; str w1,[sp]; str w2,[sp]; ldr w3,[sp]; add w0,w3,#0; ret`。x0 的两次无关装入得到不同值版本与状态版本，第 6/8 行只使用各自前一版本；栈槽两次写入得到不同内容版本与状态版本，第 11 行读取只消费第二状态，第一状态仍可通过 `VERSION_OF/CONTENT/STATE_IN` 查到。快照 JSON 重开后结果不变。
- 图/查询节点与行为由 `tests/test_value_versions.py`、`acceptance._t10`、`acceptance_v03._t27/_t28` 覆盖。T10 的通过只说明该受限值/状态版本图的持久化与定位，不表示已实现通用内存/别名/状态模型（见上列边界）。

**有意不声称的范围**（详见 `README.md` 与 `工程框架/08-实施与验收.md`）：

- 不是任意语言/任意程序的完备分析器或等价验证器；循环、异常处理、动态分派、反射、完整内存/别名/并发、浮点/位运算/未定义行为等多数场景保持 unknown 或 `partial`，并给出原因。未建模不等于无效果。
- 没有运行目标程序、编译源码（除样本 `scripts/build_assembly.sh` 生成制品）或接入真实调试器；不恢复真实 VM/混淆器的通用结构。
- 模型补义默认关闭，仓库内不含任何密钥；`ScriptedProvider` 是确定性验收用演示模型，不代表真实 LLM 效果。未做真实模型准确率/成本评测。
- 原型/目标设计的准确率、真实工程规模性能、`W12` 对照实验尚未开展；验收为确定性语义/工作流测试，不把这些分数写成通用结论。
- 汇编前端仅覆盖 ARM64/x86-64 Apple Clang 样本使用的指令子集（见 `asm_frontend.py` capabilities 与 `tests/test_asm.py`）；不支持的指令/架构保留诊断和已知位置，不抛异常、不盲猜。
- 目录布局与字段偏移仅按 `owner + field` 实体身份建模，未发布字节级布局/别名图；因此 T11 以“按属主分离身份、不按同偏移合并”验收，不声称已做完整布局验证。

## 12. 代码目录

```text
codeatlas/
  frontends/             Python / C / JSON IR 前端
  asm_frontend.py        ARM64 + x86-64 汇编前端（符号值流、地址对齐、转移）
  ir.py                  语言中立 IR（Span/Expr/Stmt/FunctionModel/ProgramModel）
  engine.py              路径敏感符号求值、调用内联、F02、证明缺口
  builder.py             快照构建（实体/关系/操作/结论/证据）
  assembly_adapter.py    汇编结果 → 关系/结论/未知目标/跨入口调用/vg-1 值状态版本
  python_structure.py    Python 只读语法结构索引与候选调用解析
  valuegraph.py          vg-1 值/状态版本与原始访问只读查询
  ownership.py           多归属清单规范化、视图隔离、稳定路径/完整性、上下文/证据查询
  temporal.py            T32 三比较基准读取与 pre_write 别名兼容（claims_by_basis/pre_write_claims）
  acceptance_v03.py      T27–T40 扩展验收（T27/T28/T32 通过，其余 not_run）与 T01-M 补充
  server.py              /api/ownership（多路径导航上下文与成员概览）
web/src/components/OwnershipNavigator.tsx  多路径展开/折叠、面包屑切换、高亮与 localStorage 恢复
web/src/lib/ownershipNav.ts                 路径状态按快照+有序关系ID核对、清理、持久化
  structure_builder.py   数值等价、行为模式族、相似对、枢纽
  graphview.py           局部关系图（0-1 BFS、入口过滤、递归分量）
  labels.py              命名候选传播、冲突冻结、撤销恢复、证据校验
  enrichment.py          M01–M06 任务、Provider、响应校验、防注入
  search.py              意图解析、索引、召回与证据化排序
  pipeline.py            输入发现、缓存键、完整/增量构建
  store.py               SQLite 版本化持久化
  server.py              HTTP API + AppState + 静态站点
  acceptance.py          T01–T26 实时验收
  __main__.py            CLI（serve/demo/build/analyze/search/acceptance）
  config / scripts       codeatlas.config.json、样本构建与验证脚本
web/                     React + TypeScript + Vite 工作台（dist 已提交）
examples/                dispatch.py、logic.json、health/state.py、probe.c
dispatch.c               跨语言核心样本（Apple Clang 生成四份对照）
fixtures/asm/            4 × .s/.lst/.o + manifest（哈希与文档一致）
docs/                    内部契约、架构、验收、演示、截图
工程框架/                原始设计文档（保留为规范来源）
semantic_core/           原始表达式原型（保留兼容，不参与新工作台）
experiments/             有限模型穷举实验
tests/                   自动化与集成测试
```

## 13. 设计取舍记录

- **为什么不用图数据库/JS 后端**：单机工作区、快照 JSON 可重建；SQLite + 纯 Python HTTP 减少部署成本，版本化与原子发布更易审计。代价是超大工程需要分片/索引外部化，当前实现未针对百万级行优化；构建模式与缓存键可迁移。
- **为什么强保留 open/unknown，而不是“尽力猜”**：保证所有结论可追溯到范围；未知影响搜索召回与排序（置后、列缺口），但不阻断已证部分。`limit`/节点上限截断明确显示；路径/函数展开预算触发 unknown，不静默裁剪。
- **为什么模型不能直接写 facts**：模型只产出候选批注与待核实断言；数值/调用/下降等断言回到分析器核验。`ScriptedProvider` 只验证编排和校验，不是“模型准确性”证据。
- **为什么搜索结果不是单分数**：先按资格与证据强度分桶，再做可解释排序；相似度仅用于候选召回与探索，不跨证据层级。


## 12. v0.6.2 R1 首批补验与证明依赖（代码 `0f3a582`）

- **统一内核**：`proof_dependency.py` 提供正向闭包、冲突固定阻断、独立可导出性筛选 `settle_dependency_graph` 与 `settle_support_groups`；`proof_types.resolve_independent_roots`、`proof_policy.resolve_support_groups` 均委托同一实现；576 行依赖输入由该内核 576/576 match（观测字节与独立参考一致 `6c9c1afa…`）。
- **代码侧**：`proof_types.validate_assertion` 必须显式登记表，按形状/引用/语义三层检查主体、槽映射、闭合、前提、见证与冲突；`proof_finalize.py` 在 P11 前从真实源码生成根/断言/支持组/前提/证书（`return.direct_poly`、`return.compose_call`、`call.count_exact`），结算并投影 claims/tags/families/relations；`proof_binding` 绑定输入与分析规则；`revoke_snapshot_proof`/`add_proof_group` 以不可变基线重算并产出可保存新快照。
- **消费端**：inspect `support` 返回 `proof_dependency/support_groups/proof_roots/proof_chain`；`/api/proof` 与 `AppState.proof` 只读返回有限子图；搜索/结构族读投影；冲突/撤销后不再给 proved；旧库 fail-closed 投影、半成品不可切 current、投影异常不回落 raw。
- **范围与残余**：真实 K0–K4 链已贯通；参考 441 偏差（guards/machine）、identity 余 10 项、`core59`/六表/CA62-08 之后仍未运行，不声明 v0.6.2 放行。详见 [R1 报告](v062/R1_FIRST_REPAIR_DELIVERY.md)。


### 10.9 R1 补修第二轮（48d1240 → c4b5a64）

- **源码实证链**：`proof_finalize._inline_function_return` 从源码 AST + operation 跨度重建直写片段的返回式（展开局部/别名、逐调用点代入、全部 operation 必须被解释）；权威表达式须同时匹配引擎实体结果与 carried claim，否则不授予证明并隔离旧标签（V）。依赖改为无环：被调 `normal_return` → 调用者 `normal_return` → 本层 `return_scale`；多调用保留同组多个前提 occurrence、实参与事件；内层无常数倍率仍可通过一般返回式参与外层化简（B/R）。
- **路径敏感计数**：`analyze_call_paths` 枚举可行正常路径（布尔名/非的 if/else 及直写语句），全部路径计数为 1 才支持、存在可行非 1 路径即带见证反驳、其余不支持则不发断言；证书 `event-count-paths-1`；目标只取实际调用+显式/历史登记（无调用者仅对已登记目标做零次对照），消除 caller×callee 笛卡尔积。
- **追加与发布校验**：`_validate_extra_group` 对追加的规则/版本/方向/目标/主体根角色/前提/证书内容逐项重放；合格追加作为 attachments 持久化并可撤销，无效组不改任何消费者，合成冲突夹具仅测试隔离路径。`proof_snapshot_validation_errors` 做绑定/结构/反向/重算结算/证书/投影与（deep）源码重建；保存、事务激活、重开诊断同源，`legacy_state` 对失败 fail-closed。
- **干净测试**：576 输入/期望与 K0–K4 最小源码固定在 `tests/fixtures/r1`；测试/证据脚本不再读取未提交材料。干净归档 440/440（0 error/0 skip）；新 50 项 50/50、旧 114 项全过、576/576、参考 441、identity 49/59、WebKit 8/8。详见 [R1 第二轮补修交付](v062/R1_48D1240_SUPPLEMENT_DELIVERY.md)。


### 10.10 R1 第二轮复审补修（1ba0cea → 84d26cf）

- **版本化入口绑定轨迹**：`replay_call_trace` 对函数全部布尔入口赋值（上限 6 变量/64 路径）按 Python 求值顺序具体执行赋值、翻转、别名、`not`、短路、比较、三元选中支与直接闭合调用；赋值产生新版本，三元未选中支与短路未执行调用不产生事件。`call.count_exact` v3 / `event-count-paths-2` / `entry-bindings-versioned-trace-v2`：所有可行路径次数为 1 才支持，否则须有独立回放命中非 1 路径的入口绑定见证；回放侧从源码/操作独立重放全部绑定，接受按路径执行的条件目标事件但拒绝覆盖不全、错顺序、错绑定与假见证。`return.direct_poly`/`return.compose_call` 同步升 v3。
- **材料摘要与统一消费者视图**：`proof_material_digest` 覆盖源文件内容、全部操作、函数结果/合同字段、claims、等价关系/族与目标规格并写入 `proof_binding.material_digest`；快速校验检查实际摘要，缓存键使用实际材料+实际图摘要，不再复用材料失配前的旧缓存。`legacy_state`/隔离视图移除当前 `proof_graph`、隔离 `proof_summary`、清除实体 proof 字段并把 claim `proof_decision` 降 unknown（原值保留 `legacy_original_*`）；所有查询/搜索/HTTP 不再出现已证。旧规则 v2 或缺少材料摘要的同名旧记录隔离，不宣称自动重算。
- **契约与规模**：倍率槽位取声明形参顺序并在谓词/作用域/答案/证书/回放一致校验（L 3/3）；显式/保护/历史目标三载体并集归一，写入投影基线并由重建恢复（T 2/2）；无调用函数默认只为显式目标或单一全局目标生成零次对照，多目标项目不再产生 N²。bootstrap 与 acceptance 共享 snapshot side 降低 UI 重载成本（WebKit 8/8 于 84d26cf）。详见 [R1 第二轮复审补修交付](v062/R1_SECOND_1BA0CEA_REPAIR_DELIVERY.md)。


### 10.11 R1 第三轮复审补修 + CA62-08 守卫适配器（dedc9e3 → f6df154）

- **旧返回失效依赖**：`analyze_legacy_return_dependencies` 对未迁移但有调用的旧 `normal_return` claim 做赋值版本/分支/三元/短路/选择条件/丢弃表达式的调用结果影响分析，登记 `legacy_dependencies`（`grants_proof:false`，仅撤销资格）。撤销依据根或前提未证 → 旧 claim/标签/族/关系退出确定资格并在 `proof_view`/inspect/`/api/proof`/搜索/HTTP 一致可见；清空撤销后从 `projection_base` 原始 claim 与实体字段恢复；`R-unused`/`R-unused-branch`/`R-pure` 独立事实保留。`_inline_function_return` 只保留真正流入返回值的调用 occurrence，覆盖写不误依赖。桥接未具名/无源码锚点被调保持不透明，不误伤既有 `fixed`/`same_result` 旧结论。
- **版本与校验**：`proof_graph`/`proof_binding` 升 schema v2；旧 schema 记录按历史风险隔离、不自动重算。反向索引新增旧依赖四张表并重算核对；快速/深校验重算依赖状态、投影一致性与整图重建。保留复审者对已保存撤销→恢复的不可变基线修复与证据脚本真实落盘步骤。
- **CA62-08 守卫适配**：`codeatlas/ca62_guards.py` + `scripts/ca62_guard_adapter.py` 对有限布尔守卫输出三键结果（`compatible`, `left_implies_right`）；覆盖规范 3 字符模式及文档化扩展（相同名不同绑定、覆盖写序列、无解/空真、未知/不透明、预算），无解/超预算/未知保守处理。独立判卷 729/729 相容（真值343）、729/729 蕴含（真值125）、不对称0；32 项单测。旧 `search._conditions_compatible` 尚未接线，不宣告完整 CA62-08。详见 [R1 第三轮补修与 CA62-08 交付](v062/R1_DEDC9E3_REPAIR_DELIVERY.md)。


### 10.12 CA62-08 本地修复合并与 CA62-09 结构化条件（c0df37d → 878bfe7）

- **CA62-08 五文件**：保留复审者的 typed guard identity、`!atom`/`not` 同操作数、搜索改用 `analyze_pair`、HTTP 重复 `condition` 按合取、类型化身份与搜索回归。历史 441/729 只作历史记录；当前内部搜索相容 729/729，独立适配器相容/蕴含均 729/729，参考总偏差 153 仅剩 machine。
- **CA62-09**：新增 `conditions.py` 有类型条件 IR（binding 区分入口参数槽位与字段读取版本；条件 ID 与显示文本独立；受限假设语法解析与保守整数边界蕴含）及 `condition_audit.py` 审计。`State.assumptions` 随路径复制；入口 `@pre/@assume`、分支/三元/assert guard、跨函数契约实参代入均记为带入口/函数/调用实例/路径/跨度的 typed assumptions；支持 `assertions_enabled` 关闭断言重跑。F02 始终保留完整非增/严格下降条件，仅当无条件入口前提可证覆盖时才在显示条件省略并记录 `covered_by`；字段旧值/同名形参/入口值按 binding 区分，entry_exit 用入口读 binding 重建而无字符串替换。多路径合并保留全部 path_models，条件不一致或部分路径无 F02 时以 `f02_withheld`/proof_gap 弃答。
- **采集与独立验算**：`scripts/ca62_09_collector.py` 只读无答案 inputs09，每组构建一次→SQLite 保存→重开→按结构化 full condition 与路径前提对具体输入求值，输出三键候选与完整可审计证据；`--validate-evidence` 做内部一致性、逐行重算与源码根复核，拒绝 6 类篡改。oracle09 520 行/1040 判断全部 match；干净/本地测试 495/495。详见 [CA62-09 交付](v062/CA62_09_DELIVERY.md)。


### 10.13 CA62-10 调用事件、逐路径写前来源与链式合同（31f3938 → 00ed7e3）

- 静态 `call_site` 按函数实体/路径/完整 span/节点序号；每次实际分派生成独立 `callinvoke` 事件（入口、父事件、目标绑定、路径内序号），显示链与身份分离。合同前提按槽位代入并绑定事件/参数槽；递归与预算截断保留实际事件和原因；内联字段/分支/断言 binding 与采集器均可反查事件。
- `detect_f02` 为每条路径的字段读生成 typed prewrite provider：入口字段或路径内最近直接写的常量/参数/简单算术 typed term，带写事件/版本/读版本；未知调用、别名写、未覆盖效果或字段依赖返回 unresolved。builder/审计将 provider 纳入每路径模型；采集器逐路径判可行、用自身 full/binding/provider 求值，冲突/未知即弃答。显式写 0/-1、分支顺序、中间变量、未用读取和回调边界均有回归；旧 `captured_read` 与 `pre_write` 分开。
- `conditions.parse_condition_text` 将纯操作数链式比较解析为共享中间操作数的相邻合取，不支持操作数整条 opaque；`condition_feasibility` 对联合入口假设做保守整数/布尔区间可行性，联合矛盾不得用于省略显示条件，opaque 义务仍保留并阻止具体行求值。
- CA62-10：内建整数 `abs(-x)` 规范化为 `abs(x)`（不化为 x），区别本地遮蔽/已解析导入/未解析导入/未绑定内建；双非保留 bool_as_int/原值布尔结果；恒零搜索只含 zero。分析版本 `ca-2026.12.16`，`call_events` 入 proof material digest。独立 preflight10、review、bounds 与完整 518 测试证据见 [CA62-10 交付](v062/CA62_10_DELIVERY.md)。
