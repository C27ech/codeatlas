> **后续补修提示（2026-12-26）**：本报告记录 48d1240 之前首批结果；其后 `docs/review/r1-48d1240` 复审指出的源码代入/局部别名/条件计数/追加校验/发布校验问题已在代码 `c4b5a64` 补修，证明依赖方向改为 callee normal → caller normal → caller factor，旧报告中 Q 因子直接以 P 因子为前提的规则卡已被取代。最新结果与证据见 [R1_48D1240_SUPPLEMENT_DELIVERY.md](R1_48D1240_SUPPLEMENT_DELIVERY.md)。

# CodeAtlas v0.6.2 · R1 首批补验、证明依赖图与真实链路交付

**开工入口** `工程框架/v0.6.2-首批补修与证明依赖图/README.md`（按第 27/28 章及 `docs/review/first-a6aaf44/`）
**起点** `a6aaf44`（产品代码 `0b7dd24` 的后继交付记录；分析版本 `ca-2026.12.14`，规则 `rules-v0.3`）
**本轮代码提交** `5c321ed55653c306582ff4f8e37ec536c6c5ac0b`（[提交记录](https://github.com/C27ech/codeatlas/commit/5c321ed55653c306582ff4f8e37ec536c6c5ac0b) 待推送后可用；本提交为 `0f3a582` 的投影基线压缩后继）
**本轮范围** 只完成第 28 章第 1–5 步（R1 补验）及 576 行证明依赖图的真实内核接入；**未进入 CA62-08 及之后**，不把本轮写成完整 v0.6.2/25/26/31/32 或 B5–B8 放行。

## 1. 总览（全部来自本轮实际运行）

| 检查 | 本轮结果 | 说明 |
|---|---:|---|
| 114 行独立复审记录 | **114/114 当前通过** | 原 `a6aaf44` 39 行已符合、75 行未满足；当前 39 行保持、75 行关闭（59 行修复/加固 + 16 行隔离/短期拦截，逐项见 §4 与 CSV） |
| 新增 576 行数学验算输入 | **576/576 match** | 产品 `cd.observe_dependency_rows` 调真实 `settle_dependency_graph`；独立 `核对图结果.py` 判 match，M 64/64、L 512/512，观测字节与参考摘要一致 `6c9c1afa…` |
| 自动化测试 | **434/434** | 原 429 项名称保留并全通过（3 处夹具显式迁移见 §8）；新增 `tests/test_r1_proof.py` 5 项；原首批回归不删 |
| 独立 identity 复审 | **49/59** | 上批 48/59；本轮 `L-finite` 变通过（有限采样不再签发全称），余 10 项列于 §7，不称通过 |
| 原始参考表适配 | **441 偏差（不变）** | algebra.int/u32 各 3160/3160，bytes 13824；余 guards 288、machine 153，非本轮范围 |
| 首批独立验收器 | **pass**（commit `0f3a582`） | 114 证书/判卷、19 样本、12 probes、M1 6320、旧库隔离、576 依赖图均通过；`core59` 等仍 `not_run` |
| 历史旧 gate | **不作为本轮通过依据** | `audit-full` 脚本未改；其 `random_check.py` 仍要求把 partial 预处理保存为 current，新安全策略拒绝，旧脚本因此报错。历史基线 `a6aaf44` 曾 39/110；本轮改用 114+576 独立判据，详见 §8 |

## 2. 六步中的实际改动

### 2.1 第 1–2 步：冻结身份与独立判卷（CA62-00–02）

- `scripts/v062_acceptance.py`：内置外部锚点（冻结清单 `5133c7…`、核心 CSV `bcec…`、断言样例 `69cc…`、Schema `6351…`、algebra `ff76…`），先按外部锚点校验，再在同一份读取字节上解析/摘要/运行；`--bundle/--audit/--audit-full/--dependency-dir` 同源；所有输入一次装载、缓存读取。缺失/替换/重号/重复 JSON 键/空正控/计数不符/核心 ID 或摘要变化/异常一律结构化 `invalid_run` 退出 2；有效输入但产品不符才 `fail` 退出 1；基线绿 0。
- 代数检查从“看 `same_term_table`/参考表”升级为独立重放：`_indep_terms` 由原式独立展开 x/y 指数表，逐项核对产品 `poly-terms-1` 的原子表、域映射、左/右/差项、系数文本与整数、无重复/无零项、差表、状态与布尔适配、具体见证独立复算；`different` 必须绑定集合完整、u32 规范化、按原式复算左右不等。统计改为每域 **equal 201 / different 2959（无参常量空绑定全部给具体见证）/ unknown 0**；参考见证 5918 与产品见证 5918 分列。
- 记录判据补齐：Q02 期望 IDs 与行 ID/kind 精确；否定实体解析对照期望集合并与排除集合分离；路径逐段必须有原图边且不得同时在 reachable/unreachable；重放按 g0/g1/g2、事件与追加操作；K 序列、常量 96/96、别名 27 行/120 赋值、模型正反控分别固定。12 个 gate probe 在绿色夹具上逐项命中指定代码，未变异记录在补齐拒绝证据后仍为 0 错误。
- `codeatlas/v062_acceptance.py` 同步加严；旧 `baseline_acceptance_fixture` 正控不被削弱。

### 2.2 第 3 步：一个结算内核、三种入口、真实依赖图（CA62-03/04）

- 新 `codeatlas/proof_dependency.py`：
  - `settle_dependency_graph` 实现第 27 章 §3.3：候选闭包只做正向累积（反证不能证明前提）、同范围正反候选判冲突、冲突与被影响派生清空后重算、再按“禁用本组目标断言后仍可导出全部前提”筛 `finite_groups`；无根无前提不自发启动，循环不互证，根必须是有效独立根。
  - `settle_support_groups` 为唯一根/前提结算实现；`proof_types.resolve_independent_roots` 与 `proof_policy.resolve_support_groups` 都委托它（旧签名兼容保留）。组内必要条件全与、组间或；删任一直接根、缺前提、过期规则、隔离生命周期都拒绝；A/R 全部负例与两组合法替代正例通过。
  - `observe_dependency_rows` 是 576 行输入的真实产品适配器（只接输入，不读期望/ID 答案）。
- `codeatlas/proof_types.py`：`validate_assertion(record, registry=None)` **必须显式传登记表**，内置 `default_reference_registry` 只供样例/验收调用；缺省直接不可授予证明。按形状/引用/语义三层分离：运行+作用域（入口/上下文/guard/假设/转换档）、精确主体域、槽映射目标、按谓词核验全部对象（expr/边界/位置/写前/写后）、闭合记录必须覆盖本主体/观察/域/出口、前提支持组可结算、见证方向与量词/可行性、轨迹与冲突拒绝。19 份原始样例 shape 19/19、资格 19/19；A 组新增全部拒绝项通过。
- 新 `codeatlas/proof_finalize.py`：`finalize_proof` 在 P11 预处理之前从真实源码生成根/断言/支持组/前提/证书/反向索引并结算，再投影回 claims/tags/families/relations；`proof_binding` 绑定运行、快照、输入摘要、`proof_graph_digest`。`revoke_snapshot_proof`/`settle_snapshot_proof`/`add_proof_group` 提供撤销、恢复、追加证据与冲突隔离；`proof_view` 供读端展开有限链。
- 三条登记规则（在快照 `proof_graph.rules` 中带版本/输入角色/证书/预算/正反例/失败原因）：
  - `return.direct_poly` v1（直接返回表达式的规范多项式证书）
  - `return.compose_call` v1（被调函数返回前提 + 实参/参数映射 + 上下文代入，前提未决/反证/冲突时不可用）
  - `call.count_exact` v1（正常路径直接调用次数，独立于返回值的数值证明；K2 为零次给出反证）
- 反向索引在工作区内由正向表和 `settlement` 派生（`verify_reverse_indexes` 重算比对）；缺失根/前提、悬空引用直接拒绝发布，修订后重新核验。

### 2.3 第 4 步：保留 M1 修复并补齐边界（CA62-05–07）

- `polynomial.py` 保留共享绑定原子表、`int/u32` 域白名单、u32 字面量先归一再消零、规范项表 equal、具体见证 different、`normal_forms_differ` unknown。
- 补齐：空绑定是合法见证（常量差 `0` vs `1` 得 `{}` 见证）；非法/浮点/bool/字符串绑定与缺绑定拒绝（`int(1.9)` 转换消除），u32 见证必须规范；数组/对象操作白名单（未知操作/未登记普通调用不能悄悄成为原子；未知调用只接受已求值结果 token）；序列化原子行带字段/对象/版本/身份来源，`p.n` 与 `q.n` 证书不再相同；预算系数按位长精确预检：`m+n≤B` 直接乘、`m+n-1>B` 提前拒绝、边界按实际乘积比较，`128×1`(B8)、`8×8`(B7)、`2^16383×1`(默认) 成功而 `128×2`(B8) 拒绝；深度计入不透明子树（`abs(x+1)` 超 depth_limit）；展示截断仍不参与比较。

### 2.4 第 5 步前的短期拦截与旧规则隔离（不改历史材料）

- 引擎：`abs(-x)` 不再无前提化为 `x`；双非只恢复布尔（`x:bool` 算术仍未知；`not not x` 对数值保留显式布尔化）；真正 `zero` 仍 proved。
- 检索：删除有限样本签发“两倍”的路径，改 `_expr_is_double` 调规范多项式精确判等（覆盖 `x*2`、`x+x`、`2*x`、`x<<1`、条件两支同值；finite 反例不命中）；否定外部查询独立意图 `no_external_calls`，仅返回闭合边界下可证无外调者，`ext` 不出现在否定结果。
- Enrichment：模型断言只能由 proved/verified 且活跃的 claim/rule 证据核验；conditional/unknown/conflict/candidate 证据进入 `unverified/rejected`，不进入接受建议/传播；`M-*` 四项闭合。
- 旧规则与投影：旧 `.13`、未来/缺失版本、仅改顶层版本、缺失有效绑定的快照全部按只读风险投影；`strength=unknown/quarantined`，标签/`poly_signature`/历史结果存 `legacy_original_*`，原 raw 不改写；投影幂等（第二次不再被 null 覆盖、不重复拼提示）；`legacy_state` 对无版本普通合成夹具保留仅其最小单元兼容入口；自报 `current_analysis=true/legacy_rule_unverified=false` 的 claim 不能逃脱；投影异常 fail-closed；HTTP/详情/搜索/结构族一致带风险；`Store.save_snapshot` 拒绝 partial 续批或输入分批中间态切 current；`D-checkpoint` 保持旧 S 当前，完整 C 才可发布。
- 冲突隔离：`settle_dependency_graph` 对同范围同时有支持与反证的断言标 `conflict`；冲突断言的正反组均不进 `finite_groups`，其依赖前提的派生出局，无关独立结论（如 C 的调用计数）保留；`project_snapshot_from_graph` 将被冲突数值因子的 carried normal_return claim 一并降为 `unknown/quarantined`，标签、族、EQUIV_FOR 关系隔离，raw 原证据保留，reverse 索引含 `question_to_possible_conflicts`。`revoke_snapshot_proof` 以不可变投影基线重算并生成新快照 ID/唯一 seq，可保存/重开而不覆盖旧版。

## 3. 576 行数学验算与真实内核

- 输入：`工程框架/v0.6.2-首批补修与证明依赖图/图输入.jsonl`（sha256 `fc3c65a3…`，576 行：M 64、L 512）。
- 产品入口：`scripts/v062_proof_graph.py` 仅把 `id, claims, active_roots, groups` 送入 `codeatlas.proof_dependency.observe_dependency_rows` → `settle_dependency_graph`，输出 `docs/v062/r1/proof-graph-observed.jsonl`；产品内核不读取 `图期望.jsonl`。
- 独立核对：`核对图结果.py` 对观测逐行校验，`status=match`、576/576（M 64、L 512），0 失败；观测摘要 `6c9c1afa76ae0f96cc6a26912c4fad14bc1ace5589d2da27ec34313d84da658c` 与参考字节一致。`scripts/v062_acceptance.py` 调同一产品内核并调用独立 checker，报告 `dependency_graph.status=pass`。
- 逐项观测另存：`docs/v062/r1/576项数学验算观测.csv`（576 数据行）和 `proof-graph-observed.jsonl`。

## 4. 上轮 114 项逐项检查

完整 114 行（含原始预期/原观测与新观测/首次失真层/处理类别/是否阻断/残余/提交/证据路径）在 [逐项复审-修复后.csv](r1/逐项复审-修复后.csv)。原始 [逐项复审表.csv](../review/first-a6aaf44/逐项复审表.csv) 未改。分类按“实际能力”而非总通过数：

- **保持通过 39 项**：`CLI-baseline, CLI-remove-graph, REC-untouched, REC-wrong-C, ALG-baseline, ALG-wrong-witness, A-fixtures, A-wrong-slot, A-expired, R-independent, R-none, D-baseline, D-choose, D-zero, D-external, D-true-zero, D-double, H-new-double, H-new-inspect, H-old-double, H-old-finite, D-old-view, D-old-double, D-project-once, D-old-DB-unchanged, D-inspect-current, D-checkpoint-fixture, D-complete, M-name, finite-zero, u32-normalize-first, x-and-y, not-supported, degree-limit, coeff-control, coeff-over, depth-expression, valid-binding, different-bindings-not-merged`。
- **已修复：独立判卷/证书重放/入口异常 17 项**：`CLI-replace-Q02, CLI-core-wrong-ID, CLI-repeat-positive, CLI-duplicate-key, REC-wrong-Q-both, REC-forbidden-negative, REC-graph-contradiction, REC-no-new-generation, REC-missing-appended-op, REC-K3-changed, REC-only-one-constant, REC-only-one-alias, REC-opposite-model-controls, ALG-no-terms, ALG-false-difference, ALG-absent-witness, ALG-different-to-equal`。
- **已修复：完整命题契约/统一支持组结算 25 项**：`A-closure-subject, A-guard-weakened, A-unregistered-entry, A-unregistered-context, A-unregistered-profile, A-unregistered-assumptions, A-wrong-owner, A-wrong-kind, A-wrong-before, A-wrong-after, A-wrong-map-target, A-wrong-support-slot, A-wrong-support-exit, A-wrong-support-observation, A-unresolved-premise, A-different-run, A-wrong-witness, A-no-explicit-registry, R-loop, R-loop-with-unrelated-root, R-removed-premise, R-one-of-two-roots, R-dead-ancestor, R-expired-prereq, R-direct-helper`。
- **已修复：否定约束独立判定 4 项**：`D-negative, H-new-negative, H-old-negative, D-old-negative`；**已修复/加固消费端与检索边界 11 项**：`D-server-search, coeff-exact, coeff-exact-2, coeff-default, depth-opaque, unregistered-op-0, unregistered-op-1, witness-fraction, witness-bool, witness-string, certificate-origin`；**已修复投影异常 fail-closed 1 项**：`D-projection-error`；**已修复精确规范形证等 1 项**：`H-new-finite`。
- **已隔离（旧规则只读投影/版本与证明绑定/幂等风险清单）8 项**：`H-old-inspect, D-project-twice, D-inspect-old, D-future, D-version-only, D-missing, D-eligibility-raw, D-self-mark`；**已隔离（半成品不可切 current）1 项**：`D-checkpoint`；**已隔离/短期拦截（M3 完整数值与布尔语义后置）3 项**：`D-abs-zero, D-abs-normal, D-norm-normal`；**已隔离（错误模型断言不发布）4 项**：`M-conditional, M-unknown, M-conflict, M-candidate`。

**首次失真层与修复位置**：判卷/采集（`scripts/v062_acceptance.py`、`codeatlas/v062_acceptance.py`）；契约/根结算（`proof_types.py`、`proof_policy.py`、`proof_dependency.py`）；求值前端（`engine.py` eval_builtin/unary）；检索（`search.py` 精确两倍/否定外调）；断言核验（`enrichment._decrease_context`）；发布/投影（`store.save_snapshot`、`proof_policy`、`proof_finalize`）。逐行见 CSV。

## 5. 真实源码到最终消费端的完整链路（K0–K4）

真实 Python 源码经 `pipeline.build_snapshot` → `finalize_proof`（P11 前）→ SQLite 保存/重开 → `query_api.execute_query(inspect, parts=["support"])` → `search_snapshot` → HTTP `/api/proof`、`/api/search` 全链；源码改动重建后重新结算，不沿用旧证书。可复跑：`python3 -B scripts/r1_proof_evidence.py --out docs/v062/r1`；实际观测在 [real-chain-evidence.json](r1/real-chain-evidence.json)。

| 版本 | 源码关键变化 | 倍率断言（scale / preview / publish） | 调用次数断言 | 搜索“两倍”实际结果 |
|---|---|---|---|---:|
| K0 | 原样 `scale=x*2; preview=scale(x); publish=scale(x)` | proved / proved / proved（2,2,2；Q/J 前提为 P） | proved / proved（各 1 次） | scale, preview, publish（均 proved） |
| K1 | 公共 `scale` 改 `x*3` | proved / proved / proved（3,3,3；重建后旧 2 倍证书失效） | proved / proved | 无（0 条） |
| K2 | 仅改 `preview=x*3`（不再调用 scale） | proved / proved / proved（2,3,2） | preview 为 **refuted**（0 次反证），publish proved | scale, publish |
| K3 | `preview=scale(x)+x` | proved / proved / proved（2,3,2；Q 以 P 为 premise，代入 `2x+x=3x` 新证书） | 两者 proved（各 1 次；C 不依赖 P） | scale, publish |
| K4（反例） | `preview=scale(x+1)+x`（=3x+2） | scale/publish 2x proved；preview 无 3 倍/2 倍肯定，不重用旧证书 | preview proved（仍恰好 1 次调用） | scale, publish（不含 preview） |

证据要点：K0/K3/K4 HTTP `/api/proof` 返回 200/`ok` 与完整子图；SQLite 重开后 raw 与生成时一致；`/api/search` 与 `preview` 投影一致。`reverse_index_errors` 全为空。`proof_view.finite_chain` 展示 P→Q 的有限链并保留其它组/根/缺口。

### 六步撤销/冲突回放（实际 API 输出）

[revocation-playback.json](r1/revocation-playback.json)（基线 K0 全程不被修改；增量结算与从空集全量重建闭包逐项一致 `incremental_matches_fresh_closure=true`）：

| 步 | 动作 | scale factor | preview factor | preview normal | preview call | publish factor | 搜索结果（两倍） |
|---:|---|---|---|---|---|---|---|
| 1 | K0 结算，scale 定义根与独立调用事件根均有效 | proved | proved | proved | proved | proved | scale/preview/publish proved |
| 2 | 无撤销重结算（验证幂等与绑定刷新） | proved | proved | proved | proved | proved | 同上 |
| 3 | 撤销 scale 定义根 | unknown | unknown | unknown | **proved** | unknown | 三项 unknown，无 proved |
| 4 | 再撤销 preview 调用扫描根 | unknown | unknown | unknown | unknown | unknown | 三项 unknown，无 proved |
| 5 | 从不可变投影基线以空撤销集恢复 | proved | proved | proved | proved | proved | 三项 proved |
| 6 | 追加对 preview 2 倍的具体反例组 | proved | **conflict** | unknown（冲突传播） | **proved** | proved | scale/publish proved，preview unknown |

第 6 步的注入组仅用于冲突隔离故障对照（`payload.fault_injection=true`）；实际反例 K4 由真实源码构建（无预览倍率断言，C 仍 proved）。冲突时 preview 的 carried claim 降为 `unknown/quarantined`，`returns_double`/族/EQUIV_FOR 被隔离，raw 与旧版本保留；`question_to_possible_conflicts` 指向冲突组，`verify_reverse_indexes=[]`。

## 6. 规则卡（新增/加固部分）

| 规则 | 前提 | 推导/证据 | 正例 | 反例/拒绝 | 未决条件 |
|---|---|---|---|---|---|
| `return.direct_poly` v1 | 真实函数正常出口全覆盖且 closed；声明域 int/u32；返回值是可规范化纯多项式 | 源锚点+绑定合同+闭合根 → `_poly_equal(result, target)`；证书绑定域/目标/摘要 | scale `(x*2)` 对 `2*x`；preview K2 `(x*3)` 对 `3*x` | 未闭合/含调用未代入/域不支持→不建组；结果不规范化→unknown；不把合取变松 | 条件/多出口/指针/别名/异常未迁入最小链，保留原状不 promotion |
| `return.compose_call` v1 | 被调函数断言 P 已结算可用；调用为已解析直接目标且 closure closed；实参/形参映射与返回上下文可代入；合取证书对 caller 返回式与目标成立 | P + 调用事件/绑定 + 实参替换+上下文 → 多项式规范证书（K3 `((x*2)+x)==3*x`） | K0/K1 preview/publish；K3 `+x` 上下文；Q 因子断言依赖 P 因子、normal_return 也依赖 P 与该因子 | 缺 P、P 反证/冲突/过期、映射错、上下文不同（K4 3x+2→不匹配 3x）→不可用；不缓存旧证书跨快照复用 | 多调用/循环调用/条件分支/别名调用需后续规则；本批只覆盖单直接闭合调用 |
| `call.count_exact` v1 | 源码正常出口闭合；全部已观察调用目标闭合（无未解外部/间接）；扫描事件范围完整 | 独立直接调用扫描计数（K0/K1/K3/K4=1 支持；K2=0 反证）；证书列操作 ID/扫描全集/期望/实测/闭合标志 | preview/publish 各 1 次；K2 preview 0 次 refuted | 未闭合目标不生成缺席证明；不能由 P 的撤销推出 C，也不能由 C 的 1 次推出 P 的数值；非“一次外调”通用谓词 | 间接/多态/递归/异常退出计次为后续语言规则；不声称通用外调计数已交付 |
| 统一根/支持组结算 | 组内所有必要前提已由有效方向导出且组有有效独立根（直接根全部有效或继承自可用前提）；规则/生命周期有效；不与已确认反证冲突 | 正向最小闭包→冲突固定阻断集→清空重算→禁用目标断言复验独立性；`finite_groups` 只留独立可导出组 | 两个独立单根组删一留一；有根合法分支删环后保留；P 撤销后 Q/J 失效而 C 独立保留 | 无根无前提不启动；环互证拒绝；删一根拒绝；缺前提/过期/隔离前提拒绝；冲突不靠同轮解禁 | 更复杂共享子证明/多快照增量缓存/大图分区索引未在本批宣称完成；`proof_graph` 为确定性局部闭包 |

## 7. 残余问题、仍有偏差与尚未运行

**仍有偏差（未关闭，未计入 R1 通过）**
- 原始参考适配 441 偏差：guards.compatible 441 match / **204 错收 / 84 错拒**；machine x86_64 442 match / **48 错**；ARM64 435 match / **60 错 + 45 未决**；algebra.int/u32 各 3160/3160、bytes 13824 全 match。历史 `参考复测.py` 仍退出 1，是未修批次的真实偏差，不是脚本异常。
- 独立 identity 49/59：剩余 10 项 `C-if, V-normal-return, V-alias-tags, V-alias-signature, V-references, V-slot-map, S-no-wrong-closed, S-reads-unique, S-ternary, S-twice`，归属 M3/M4/M6b/M7，未称通过。
- 旧历史 gate：`audit-full/run.py --gate` 本轮不能完整运行，因为未修改的 `random_check.py` 仍把 partial 预处理保存为 current 并要求 current 切换；新策略故意拒绝该不安全接口。旧基线 `a6aaf44` 的 39/110 只是既往观测，不作为本轮放行；映射与拒绝证据见 §8。

**尚未运行/未接入**
- CA62-08 尚未正式开工：guards 729 行蕴含矩阵适配器未接（旧 compat 参考另计，见上）；不声称条件/蕴含规则或布尔前端已修复。
- `core59` 仍 `not_run`（M2–M5 各自语义适配器未接通）；其余六张数学表（guards/aliases/temporal/machine/bytes/graph）仅完整性校验通过，语义适配器 `not_run`；M6b 关系定稿、M7 搜索/查询完整化、M8 发布恢复、M9/M10b 后续批次未运行。
- 未调用真实模型/在线模型，未做外部大样本、真人效率或自动修改；B5–B8、R2 完整放行未做。
- 真实浏览器/WebKit 回归已在代码提交 `5c321ed` 执行：`web_check.py 5c321ed` **8/8 通过**（`webkit-after-r1.json`）。本批只回归既有页面，不宣称本轮新增了前端编辑/上传能力。
- 最小真实链只覆盖声明的 Python 直接调用+算术返回范围；未迁移函数/语言保留原状，不被本批自动提升或重写。旧库只读隔离不等于已按新规则重建。

## 8. 兼容性迁移、历史材料与复跑

- **未改历史材料**：`工程框架/**`、`docs/review/**`、`audit-full/**`、历史 ZIP/根审计报告均未修改、未提交；只新增 `docs/v062/r1/**`、本报告并追加架构/契约/修复记录。独立设计/审计材料保持未提交。
- **429 身份与三处显式迁移**（能力不降级）：
  1. `test_v062_first_batch.ProofContractTests`：`validate_assertion` 改为显式传 `default_reference_registry()`；另由 `A-no-explicit-registry` 与新增测试证明省略登记表不能获资格。
  2. `test_v062_first_batch.LegacyIsolationTests`：旧断言“旧快照里自报独立当前 claim 可保留 proved”按 D-self-mark 改为**拒绝自报**，并新增当前快照必须匹配 `proof_binding`、未来/仅改版本/缺失版本失败关闭、投影幂等断言；旧 raw 保持不变。
  3. `test_v062_first_batch.ProofContractTests` 过期规则拒绝理由由旧 `["expired_rule"]` 升级为带规则 ID 的 `["expired_rule:rule:B06"]`，仍为明确拒绝且更可诊断。
- **旧审计接口冲突映射**：`audit-full/evidence/random_check.py`（未改）预期 `save_snapshot(partial)` 把 partial 设为 current；现由 `Store.save_snapshot` 拒绝该行为，改由 `tests/test_v062_first_batch.py`、`validator.py D-checkpoint`、`acceptance` 的 checkpoint 行为作等强/更强验证；旧脚本错误原样存 `legacy-random-check-failure.txt`，不当作成功或新判据。
- **最终复跑**：代码 `5c321ed` 上 434/434（`tests-434.log`）、114 项（20+71+23）全过、576 项 match、参考 441、identity 49/59、WebKit 8/8；历史专项全部退出 0（随机旧脚本例外见上）。
- **独立回归**：context 56/56、accessors 72/72、validator 18/18、HTTP 4/4；preprocess 64/64、validator 21/21；alias/byte-origin/storage/temporal/vg-1/ownership 全部退出 0。`reference 441` 与上批相同（algebra/bytes 全对，guards/machine 未修）。
- **复跑命令**：
  ```sh
  python3 -B -m unittest discover -s tests -q                         # 434 OK
  python3 -B scripts/v062_acceptance.py --out docs/v062/r1/acceptance-r1.json  # pass; 576 dependency pass
  python3 -B scripts/v062_proof_graph.py --input 工程框架/v0.6.2-首批补修与证明依赖图/图输入.jsonl \
      --observed docs/v062/r1/proof-graph-observed.jsonl
  python3 -B 工程框架/v0.6.2-首批补修与证明依赖图/核对图结果.py docs/v062/r1/proof-graph-observed.jsonl  # match 576
  python3 -B scripts/r1_proof_evidence.py --out docs/v062/r1             # K0–K4 + 六步回放
  for f in algebra review validator; do python3 -B docs/review/first-a6aaf44/$f.py --check; done  # 20/20,71/71,23/23
  ```
- **证据索引**（均在 `docs/v062/r1/`）：`acceptance-r1.json`、`r1-summary.json`、`逐项复审-修复后.csv`、`576项数学验算观测.csv`、`proof-graph-observed.jsonl`、`proof-graph-grade.json`、`r1-algebra.json`、`r1-review.json`、`r1-validator.json`、`real-chain-evidence.json`、`revocation-playback.json`、`reference-after-r1.json`、`identity-after-r1-observation.json`、`legacy-random-check-failure.txt`、`legacy-gate-after-r1.json`（unavailable 说明）、`workload-after-r1.json`、`tests-434.log`、`webkit-after-r1.json`、`commit-metadata.json`。
