# CodeAtlas v0.6.2 · R1 第三轮复审补修 + CA62-08 守卫适配器交付（dedc9e3 → f6df154）

**本轮起点** `dedc9e3df0c603f64610f91f3db76f0151562605`（独立复审 [r1-dedc9e3](../review/r1-dedc9e3/README.md)）  
**最终产品代码提交** `f6df154ee73d58ab5ad435f6707d9a5076224e24`  
**本轮范围** 保留并提交复审者在工作区的“已保存撤销→恢复”修复（`proof_finalize.py` / `scripts/r1_proof_evidence.py` / `tests/test_r1_proof.py`），补齐其指出的最后一段撤销依赖；同时交付 CA62-08 条件守卫相容/蕴含适配器与 729 对独立判卷。**不宣告完整 CA62-08 数学表或 R1 全面放行。**

## 1. 实际结果（f6df154）

| 检查 | dedc9e3 原版 | 复审本地修复 | f6df154 最终 |
|---|---:|---:|---:|
| 本轮 31 项独立复审（`r1-dedc9e3/review.py --check`） | 21 符合 / 10 不符 | 26 符合 / 5 不符 | **31/31 符合，退出 0** |
| 确定计数事件/反例（B 组精确程序） | 18/18 程序，132/132 组输入 | 同左 | **18/18 程序，132/132 组输入精确；0 错误确定** |
| `B-cap7`（>6 布尔形参） | 明确未决 | 未决 | **未决/弃答，不猜零** |
| `B-and-call` / `B-or-call` | 观察未确定 | 观察未确定 | **观察项，无错误确定判定** |
| R 撤销依赖与恢复 10 项 | 0/10 | 5/10 | **10/10 撤销符合 + 10/10 恢复/保存/重开/HTTP 符合** |
| 干净归档完整 unittest | 443/443 | 444/444 | **478/478，0 error / 0 skip** |
| 本地完整 unittest | — | — | **478/478，0 error / 0 skip** |
| 上一轮 48 项 + HTTP | 48/48，3/3 | 48/48，3/3 | **48/48，3/3** |
| 历史 50 项 | 50/50 | 50/50 | **50/50** |
| 旧 114（71+20+23） | 114/114 | 114/114 | **114/114** |
| 576 行证明依赖图 | 576/576 | 576/576 | **576/576，M 64/L 512，字节同参考** |
| R1 K0–K4/撤销/回放证据脚本 | 成功（恢复未真正经过保存态） | 成功（真实保存/重开/恢复） | **成功；6 步均落盘/新进程重开，恢复自第二次撤销状态** |
| CA62-08 守卫 729 对独立判卷 | 未接入 | 未接入 | **729/729 相容 + 729/729 蕴含；有序对 729、相容不对称 0** |
| 参考复测 / identity（抽查回归） | 441 / 49/59 | 同左 | **441 / 49/59，不变** |

干净归档 478 项由 443 项基线 + 复审者恢复回归 1 项 + 本轮新增旧返回依赖回归 1 项 + schema 隔离回归 1 项 + CA62 守卫 32 项组成。独立复审材料 `docs/review/**`、旧 114 题本、576 真值、`工程框架/**` 未修改。

## 2. 本轮 R1 最后阻断项：撤销数值依据不得经旧返回声明复活

### 2.1 复审者已修部分（保留并提交）

- `project_snapshot_from_graph` 对已迁移 claim 始终从 `projection_base` 的不可变原始 claim 重投影，不继承上次隔离留下的 `legacy_original_strength`、`proof_gap`、`unknowns`；发布核对同时检查 `unknowns`。
- `scripts/r1_proof_evidence.py` 每一步真正写库/重开：K0 → 撤销 scale 定义根 → 从已保存撤销版再撤销 preview 调用扫描根 → 清空撤销集合并保存 → SQLite 重开，核对恢复后 claims 与原 K0 一致。
- `tests/test_r1_proof.py::test_restore_from_saved_revocations_matches_original_claims` 覆盖保存/重开/父版本/旧版不变。此项作为本轮代码提交的一部分保留，不再重复修改语义。

### 2.2 剩余 5 项与根因

`R-ternary`、`R-one`、`R-local-branch`、`R-if`、`R-expression` 的函数不在数值迁移片段（条件返回/局部后置分支/独立表达式语句），因此没有 `normal_return` 证明断言；旧返回 claim 原样保留为 proved，相关 `returns_double` 标签与搜索/HTTP 也不受撤销影响。`R-unused`/`R-unused-branch` 虽有调用但返回值完全来自 `x+x`，不能因“函数含调用”而一并撤销。

### 2.3 现实现：仅撤销资格的旧返回依赖（invalidation-only）

在 `proof_finalize.py` 新增：

- **静态值/选择依赖分析** `analyze_legacy_return_dependencies`：
  - 按赋值版本维护局部环境：`v = scale(x)` 将调用结果 operation 依赖绑定到 `v`；`w = v` 传播；覆盖写 `v = x+x` 使用新版本并丢弃旧依赖；之后读取只沿当前绑定。
  - 覆盖 `return`、`if/else` 分支（分别复制状态、先返回路径停止执行）、三元 `IfExp`（测试条件调用也算选择依赖，两支都分析）、`BoolOp` 短路、比较/算术/容器/属性访问；属性/下标赋值保留右侧调用状态依赖（普通 `p.n = 0` 不导致依赖不明）。
  - 丢弃结果的独立表达式（`scale(x)` 后 `return x+x`）只保留调用事件，不把调用结果放进返回依赖；`if a: scale(x)` 后独立返回同理。返回式两次调用只计返回式实际使用的操作。
  - 超范围语句/间接调用等且函数有调用时标记 `incomplete/ambiguous`，其旧返回结论保守隔离；无调用的函数不创建依赖记录，也不把空依赖当新证明。
- **依赖记录** `legacy_dependencies`：
  - 每个未迁移且确有调用的旧 `normal_return` claim 对应一条 `legdep:<sid>:normal_return`，字段含 `operations`（实际影响返回值/选择的操作）、`observed_call_operations`（函数全部调用事件）、`callees`、`basis_root_ids`、`premise_assertions`、`analysis`、`ambiguous`、`grants_proof: false`、`status`、`withdrawn_*`、原因。
  - `basis_root_ids` 包含函数自身 source/binding/exit 根，以及直接/传递被调函数的基础根（source/binding/exit）或可解析迁移被调的 normal 断言前提；已识别但无源码锚点的被调（如编译样例 `apply`）保持不透明，不凭空造根，也不因此误伤既有 `fixed`/`same_result` 旧结论。
  - 依赖状态完全由当前 `revoked_roots`、已结算 `premise` decisions 计算：任一 basis root 被撤销或前提非 proved → `withdrawn`；无事实撤销则 `active`；**从不把 active 解释为新的证明资格**，原有 claim 强度/资格只来自不可变基线。
- **投影与恢复**：
  - 依赖 withdrawn 时，旧 claim 从基线复制后设置 `strength=unknown`、`lifecycle=quarantined`、`proof_eligible=false`、`coverage=unproved`、`proof_decision=unknown`、`proof_gap=dependency_withdrawn`，记录撤销根/断言与原因到 `proof_dependency_*` 和 `unknowns`；原强度与旧 proof_decision 放 `legacy_original_*`。
  - 实体只撤销返回相关标签（`returns_double/returns_zero/returns_constant/returns_input/conditional_result/pure_candidate`），**保留**独立写入/状态声明产生的 `strict_decrease`/`clamp_decrement` 等标签；`proof_eligible=false`、记录依赖 id/原因。关联结构族与等价关系同步隔离。
  - 无依赖影响时沿用原记录；trace/恢复时从 `projection_base` 原始 claim/原始实体字段重建，旧标记、临时 unknowns 不会累积。清空撤销集合并重新结算后，旧 claim/标签/搜索/HTTP 回到撤销前结果；旧版本行与父版本保持不变。
- **消费者与索引统一**：
  - `proof_view` 输出新增 `legacy_dependencies`（含状态、失效原因、`grants_proof:false`）；`inspect` 顶层 `proof_dependency`、行级 `proof_legacy_dependencies`、`/api/proof`、HTTP 搜索、标签、claims、模型/任务证据资格字段都走同一投影结果。`search` 关键词不再返回已撤资格函数为 proved。
  - 反向索引新增 `subject_to_legacy_dependencies`、`root_to_dependent_legacy_dependencies`、`assertion_to_dependent_legacy_dependencies`、`claim_to_legacy_dependencies`，`verify_reverse_indexes` 重算比对并拒绝悬空根/断言。
  - 快速/深校验核对依赖表结构、仅撤销标志、状态与当前撤销/结算一致；深校验从原始基线重建包括旧依赖记录在内的整图并比较摘要；发布前/激活/重开同一套。
- **迁移内覆盖写同步修正**：`_inline_function_return` 用依赖分析只保留实际流入返回值的调用 occurrence；`v=scale(x); v=x+x; return v` 现在按纯 `x+x` 证明，撤销 scale 不再误撤；`v=scale(x); w=v; v=x+x; return w` 仍依赖 scale，撤销后失效。`R-unused`/`R-unused-branch` 的无关独立返回保持 proved，调用次数证据保持独立结论。

### 2.4 判据结果（31 项）

- `R-direct`、`R-local`：保持/通过；撤销 scale 后仅 `independent` proved，调用次数仍 proved，恢复回全 proved。
- `R-ternary`、`R-one`、`R-local-branch`、`R-if`、`R-expression`：由不符转通过；撤销后旧 claim 为 unknown、搜索/HTTP 仅 `independent`、无错误反证宣称，调用次数按实际执行保持 proved/refuted；恢复/重开与 HTTP 检查通过。
- `R-unused`、`R-unused-branch`、`R-pure`：撤销 scale 后 `outer` 仍 proved（返回值/证明完全独立于 scale），调用次数各自保持 proved/refuted/无登记；测试中也确认无关事实不掉。
- 恢复来源：从已保存的第二撤销快照清空撤销集合，保存并重新打开后 claims 与原构建完全相等，父版本与历史版本不变；`r1-evidence/revocation-playback.json` 第 5 步的真实快照 ID/decision/claims 已记录。
- `grants_proof=false` 且 `proof_view` 明示失效依赖不授予证明；对原 claim 本就未证或分析不完整的情况不会把空/未知依赖升级为 proved。

### 2.5 版本隔离

本轮改变了旧图语义（新增旧依赖记录/投影状态）及消费视图，`proof_graph` / `proof_binding` schema 升为 **`proof-graph-2` / `proof-binding-2`**（规则仍为 v3）。旧 `proof-graph-1`/`proof-binding-1`（含同名 `ca-2026.12.14` 已发布记录）不再被当前校验接受：

- `legacy_state`/`Store.get_snapshot_raw` 将其作为历史/风险视图隔离，移除当前 proof graph、隐藏 proved 结论；`Store.save_snapshot`/`activate_snapshot` 拒绝作为现行发布；
- 不自动重算旧图；若需旧库结论纳入新契约，从源重新构建新快照。
- 回归 `test_previous_proof_schema_records_are_quarantined_not_trusted` 固定此行为。

## 3. CA62-08：守卫条件相容与蕴含适配器

新增产品文件：

- `codeatlas/ca62_guards.py`：有限布尔域守卫求值 API（`analyze_pair`、`explain_record`、`public_row`、`GuardLimits`、`GuardDecision`）。
- `scripts/ca62_guard_adapter.py`：JSONL CLI；输入为无答案问题行，输出每行**恰好** `id`、`compatible`、`left_implies_right`，后两者为 JSON 布尔；`--explain` 输出独立诊断。
- `tests/test_ca62_guards.py`（32 项）与 `tests/fixtures/ca62/guard-inputs.jsonl`（729 行输入原样固定，SHA-256 `82772a5a…cd996df`，README 记录来源；测试不读取审计答案，不依赖 `docs/review`）。
- 独立判卷证据：`docs/v062/r1_dedc9e3/guards-check.json`、`guards-observed.jsonl`、`guards-explain.jsonl`。

语义与结果：

- 规范三字符 `*01` 条件按有序变量 a,b,c 映射为赋值集合。`L∩R≠∅` 才 `compatible=true`；`L⊆R` 才 `left_implies_right=true`。空前提/无解条件给出 `compatible=false`、`left_implies_right=true`（空真）并在诊断标 `infeasible/vacuous`、无 witness，不作为可执行路径。
- 独立判卷（只读输入路径生成，不读参考答案）：**`status=pass`、729/729 相容、729/729 蕴含；相容期望为真 343 项、蕴含期望为真 125 项、相容不对称 0**；候选输出 SHA-256 `0258e5ef…2f717b`，与复审者记录一致。
- 适配器/库还在单测中覆盖：同名不同定义/版本独立、显式 binding、覆盖写后读取新值、旧 guard 约束保留、RHS 读取旧绑定、局部状态不泄漏到另一侧、无解、未知/不透明原子（不凭猜测给相容 true）、布尔骨架可证蕴含、预算超额保守 false/false、CLI 三键输出/重复 id/拒绝覆盖输入。
- 范围边界：本模块求解有限布尔守卫及文档化扩展结构；一般算术/外部谓词为不透明原子，不声称通用 SMT 求解；**未修改旧 `search._conditions_compatible`**，本轮交付为独立适配器与判卷证据；后续是否接入搜索/前向分析属于下一接线范围。

## 4. 测试与回归明细

- 仓库新增/调整测试：本轮 478 项（`tests/test_ca62_guards.py` 32 项；`test_r1_proof.py` 现 17 项含复审者恢复 1 项 + 旧依赖 1 项 + schema 隔离 1 项）。
- 干净归档：`git archive HEAD` 解出后 `python3 -B -m unittest discover -s tests -q` → **Ran 478 tests, OK**，0 error/0 skip。
- 本地：同命令 **Ran 478 tests, OK**。
- 旧 48/HTTP 3/3、旧 50、旧 114 全部在最终提交重新运行通过；576 图判卷 match；R1 证据回放 6 步通过。
- 参考表 441 偏差、identity 49/59 未变（仅作回归抽查，不宣称本轮处理其未修项）。
- **WebKit**：本轮独立复审未复跑；本机最终提交尝试默认 `web_check.py` 两次均在最终重建后的 DOM 等待超时（返回 4，最后步骤 11），未取得 8/8 通过，故不列为通过项；bootstrap/HTTP/UI 相关后端单测在 478 项中通过。此前 84d26cf 的 WebKit 8/8 保留为历史证据，不改写为本轮结果。

## 5. 残余与未运行

- **R1 范围**：旧返回依赖只对未迁移、带被调结果的旧 `normal_return` 声明做撤销资格/恢复，不为其生成新的分支合流证明；超范围依赖不明的旧结论被隔离；已识别但无源码锚点的被调（如编译样例 `apply`）保持不透明，不因未知被调误撤，也不因此新增证明。迁移数值证明仍限直写纯整数算术/局部赋值/别名/直接闭合调用；条件调用计数仍限版本化布尔入口/64 路径。
- **版本迁移**：`proof-graph-1`/`proof-binding-1` 旧库历史隔离，不自动重算；新契约需要从源重建。
- **CA62-08**：本轮仅完成守卫相容/蕴含 729 对与边界单测；未运行/未完成其余数学表、span/等价/put/get 语义、core59、`search._conditions_compatible` 产品接线、真实模型/外部大样本/自动修改。不要把守卫 729 对通过换算为整个 CA62-08 或 R1 放行。
- 未改 `docs/review/**`、`工程框架/**`、`audit-full/**` 或历史审阅答案。

## 6. 证据与复跑（f6df154）

证据目录 `docs/v062/r1_dedc9e3/`：

- `review.json`（31 项完整期望/实测/观测；31/31）、`31项复审.csv`、`summary.json`
- `clean-suite.log`（478/478 干净归档）、`local-suite.log`（478/478 本地）
- `old48.json`、`old48-http.json`、`old50.json`、`old114-{review,algebra,validator}.json`
- `proof-graph-grade.json`（576 match）、`reference.json`（441）、`identity.json`（49/59）
- `r1-evidence/real-chain-evidence.json`、`r1-evidence/revocation-playback.json`（保存→撤销→撤销→清空恢复→重开）
- `guards-observed.jsonl`（729 行三键）、`guards-explain.jsonl`、`guards-check.json`（独立判卷 pass）

```sh
C=f6df154ee73d58ab5ad435f6707d9a5076224e24
OUT=$(mktemp -d); mkdir "$OUT/clean"
git archive "$C" | tar -xf - -C "$OUT/clean"
(cd "$OUT/clean" && python3 -B -m unittest discover -s tests -q)            # 478 OK
python3 -B docs/review/r1-dedc9e3/review.py --check                        # 31/31, exit 0
python3 -B scripts/ca62_guard_adapter.py \
    --input docs/review/r1-dedc9e3/guard-inputs.jsonl \
    --output "$OUT/guards-observed.jsonl"
python3 -B docs/review/first-a6aaf44/guards.py --candidate "$OUT/guards-observed.jsonl" --check  # 729/729 both, exit 0
python3 -B docs/review/r1-second-1ba0cea/review.py --check                 # 48/48
python3 -B docs/review/r1-second-1ba0cea/http_check.py                     # 3/3
python3 -B docs/review/r1-48d1240/review.py --check                        # 50/50
for f in review algebra validator; do python3 -B docs/review/first-a6aaf44/$f.py --check; done  # 114/114
python3 -B scripts/r1_proof_evidence.py --out "$OUT/r1"                    # 保存/恢复回放
python3 -B scripts/v062_proof_graph.py --input tests/fixtures/r1/proof_graph_input.jsonl --observed "$OUT/g.jsonl"
python3 -B 核对图结果.py "$OUT/g.jsonl"                                    # 576 match
```
