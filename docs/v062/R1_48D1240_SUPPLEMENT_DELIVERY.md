# CodeAtlas v0.6.2 · R1 补修第二轮交付（48d1240 → c4b5a64）

**开工入口** `docs/review/r1-48d1240/README.md`、`handoff.md`、`review.py`、`cases.csv`、`results/new.json`
**固定起点** `48d1240f75dff4324746297a51c4ef2485b0c5e3`
**最终产品代码提交** `c4b5a64e619c9daaa4eea15c73bab476d531bcf5`（前序产品 `151201d`→`44ec38c`→`c4b5a64`；均为本轮 R1 补修，`a6aaf44` 之后的旧 114 题本与 576 真值未改）
**本轮范围** 关闭 `r1-48d1240` 新 50 项、保持旧 114 项与 576 依赖图真值、固定干净仓库复测；**CA62-08 仍未正式开工**，不声明完整 v0.6.2/R2 放行。

## 1. 实际结果（代码 `c4b5a64`）

| 检查 | 48d1240 起点 | 本轮结果 |
|---|---:|---:|
| 新独立复审 50 项（`r1-48d1240/review.py --check`） | 23 符合 / 27 不符（退出 1） | **50 符合 / 0 不符，退出 0** |
| 旧 114 项（71 review + 20 algebra + 23 validator） | 114/114 | **114/114**（未改旧材料，全部退出 0） |
| 576 行证明依赖图（产品内核 + 独立核对） | 576/576 | **576/576**，M 64/L 512，观测与参考字节一致 `6c9c1afa…` |
| 干净归档完整 unittest | 434 收集：429 通过 / 3 报错 / 2 跳过 | **440 收集：440 通过 / 0 报错 / 0 跳过**（`clean-suite.log`） |
| 本地完整 unittest | 434/434（依赖本机未提交材料） | **440/440**（`local-suite.log`；含新增回归 11 项） |
| C 组 27 行（`n,i,j∈{0,1,2}`） | 8 错收 + 1 错拒 | **精确 27 / 弃答 0 / 错误 0** |
| 规模族 N=4/8/16/32 对调用 | 恰好一次判断 16/64/256/1024，反驳 12/56/240/992，图字节 170,982/459,041/1,418,853/4,872,392 | **4/8/16/32 个判断、0 个反驳**；图字节 127,884/247,454/488,845/973,831（线性） |
| 参考复测 / identity / WebKit | 441 / 49/59 / 8/8（5c321ed） | **441 / 49/59 / 8/8**（均保持；441 与 identity 10 项仍为未修范围） |

## 2. 逐根因修复与范围

### 2.1 源码构建 2x 中止、局部别名撤销不完整、上游声明篡改（B / R / V）

**旧实现**：`_build_and_settle` 对直写片段只内联“返回式里的直接调用”，局部变量 `v=scale(x)`、链式转存、返回式两处调用都绕过调用前提；没有统一源码语义重建，常退回“引擎结果与自身比较”；内层没有常数倍率时直接索引 `factor_assertion[callee]` 抛 KeyError；normal_return 与 return_scale 还在同层互为前提（旧 Q 因子直接以 P 因子为前提）。

**现实现**（`codeatlas/proof_finalize.py`）：
- `_inline_function_return`：只对“只含局部赋值/直接调用/唯一最终 return”的直写片段做 AST 数据流代入；局部变量与别名展开，直接调用按源码 `(行,列)` 对应到引擎 operation，核实所有者、唯一目标、proved/闭合、参数量与参数表达式；每个被调函数以自己源码重建的返回式代入；**所有引擎记录的调用 operation 必须全部在表达式中被解释**，缺一个/死调用/间接调用即不接受。
- 以源码重建的表达式为权威：同时与实体 `result` 和 carried `normal_return` claim 做独立多项式判等。三者同源一致才建证明；不一致（如把 scale 声明改成 `3*x`）不授予证明并隔离旧标签，而不是比较 result 自身或信任声明（V）。
- **无环依赖**：内层 `normal_return` → 外层 `normal_return`（所有调用点前提、每点实参/形参映射/代入式和事件均保留；同一被调命题重复两次仍是同组两个必要 occurrence）→ 该层 `return_scale`（仅以本层 `normal_return` 为前提）。不再让 normal 与 factor 互为前提。
- 倍率从权威返回式推导。内层 `scale(x)=x+1` 无常数倍率，仍可通过其**一般返回式**与实参代入证明外层 `scale(x)-1+x`、`scale(x-1)*2`、`scale(x)+scale(x)-2` 均为 2x（B-0/1/2 不再 KeyError）。
- 撤销内层定义根：scale 的 normal/factor 均未知；direct/local/relay/two-call 四种 outer 的 normal 前提断掉，随后本层 factor 断掉，搜索不保留 proved；独立 `return x+x` 不受影响（R-local/relay/double-call/independent）。

### 2.2 调用次数按可行正常路径计算（C 组 27 项）

**旧实现**：把条件调用 operation 的 `callee_entity`（条件调用时为空）直接计数并忽略分支；所有非无分支调用被当覆盖，结果 K0 类直写与条件路径混淆；并为“全部 caller × 全部 called”生成反证。

**现实现**：
- `analyze_call_paths` 遍历源码正常返回路径：支持顺序语句、`if/else` 以及布尔变量 `flag`/`not flag` 条件（含嵌套/空分支），递归枚举并保留每条路径的条件、所有事件 ID、指向目标的次数及可行布尔赋值见证；不支持的循环/异常/复杂条件/未解析目标/未闭合目标/不可达已记录调用均返回 unsupported（不生成确定判断，不把条件调用当零次）。
- 规则 `call.count_exact` v2：**所有可行正常路径次数均为 1** 且路径集非空才发支持组（+）；存在一条可行正常路径次数不为 1 即发带具体条件/事件/计数的反证组（−）；否则不发断言。`event-count-paths-1` 证书逐路径列出条件、事件、计数及反证见证，扫描根与证书同源。
- 27 行精确：次数分别 `n+i` 与 `n+j`，只有 `(1,1)` 为 proved，其余 refuted；三个无分支正/反控也准确；K2 preview→scale 零次反证保留。
- 目标选择 `_select_count_targets`：只用实际调用目标、显式保护/历史登记目标（`proof_call_targets`/`call_count_protections`/`previous_call_count_targets`）；实际无调用者仅为已登记目标生成零次对照（K2 与 27 行中的 `outer`），叶被调者不反问；不再生成无关笛卡尔积。N 对调用只产生 N 个计数判断、0 个反驳。
- 65,536 项固定矩阵仍通用；本轮只把布尔名/非的简单路径接入确定结论，其余返回无计数。

### 2.3 追加依据必须核实内容（E 组 4 项）

**旧实现**：`settle_snapshot_proof(extra_groups=...)` 只检查 `target` 存在、根存在和 `certificate.type` 非空；取另一函数根、伪造证书类型或只有 `type` 的空证书也能恢复已证。

**现实现**：`_validate_extra_group` 在进入结算前逐项核实：
- 组 ID 不与根/断言/现有组冲突；必填 `direction`（严格 `+`/`-`）、`scope_id`、规则 ID/版本、目标断言存在；规则登记产物类型与证书类型一致；`return.direct_poly`/`return.compose_call` 不支持无见证的反方向。
- 根必须存在、活跃、未撤销且**全部属于目标主体**；按规则检查必要根角色（direct: source+binding+closure；compose: 再加 call_binding；count: source+closure+call_event_scan，扫描根目标/主体匹配）；缺角色/多余角色/跨主体根拒绝。
- 前提必须存在且数量/被调断言匹配；证书内容独立重放：
  - 直接正常返回：表达式、目标式、断言答案三者多项式相等；
  - 倍率：表达式、目标式、`factor*param` 相等，且直接倍率必须以本主体 `normal_return` 为唯一前提并绑定；
  - 复合：所有 occurrence 的 operation 属于本主体、闭合、参数映射/代入式完整、前提对应各 occurrence 的被调 normal 断言，inlined/caller/答案相等，事件顺序一致；
  - 计数：逐路径事件所有权/闭合/目标/计数重放、方向与全一遍历一致、反证见证可行且计数非一、根扫描计数/事件一致；
  - 可选 `digest` 必须绑定自身内容（摘要相等不能代替内容重算）。
- 无效组抛 `ValueError`，输入快照/消费者不变；合格替代支持可被接受并作为 `attachments` 持久化，后续撤销仍可重放（`tests/test_r1_proof.py`）。合成冲突故障注入只存在于测试/证据脚本内部直接调内核的隔离辅助函数，生产追加入口不接受。

### 2.4 保存、激活、重开使用同一套校验（P 组 10 项）

**旧实现**：`Store.save_snapshot` 只校验 preprocess/partial；`activate_snapshot` 只查 ID 后换指针；缺少证明图/绑定、篡改后的 claim、缺根、坏反向索引、过期判定、空证书均可发布成为 current。

**现实现**：
- `proof_snapshot_validation_errors(snapshot, deep)`：
  1. 当前版本必须有 `proof_graph`、`proof_binding`，schema/分析版本/规则版本/snapshot/input digest/图自摘要与绑定摘要逐项一致；运行身份一致；规则登记完整。
  2. 根/断言/组结构、所有权、引用、作用域与生命周期；`verify_reverse_indexes` 并额外核对冲突问题反向表；从正向 root/group/premise 重算闭包并比对 settlement 的每个 decisions/finite/conflict/revoked 列表及断言/组状态。
  3. 对所有组的证书按规则独立重放（表达式/代入/事件路径/见证/摘要自洽），拒绝仅 type、空证书、错误方向或伪造计数。
  4. 从 `projection_base` 重建轻量原始基线并重投影，对比当前 claims/标签/族/关系/查询消费字段；thus 仅改 claim 为 `999` 也会被识别。
  5. `deep=True` 再从真实源码与 operations 重算整个证明图并与存储摘要比对；重建只取必要轻量字段，不复制多 MB preprocess，避免重复展开。
- `Store.save_snapshot` 在事务/切指针前调用 deep 校验，任一错误 `ValueError` 保留原 current 与旧行。`Store.activate_snapshot` 在 `BEGIN IMMEDIATE` 事务内读出 raw、deep proof + preprocess 校验通过后才更新指针；损坏候选抛错回滚。`Store.get_snapshot_raw` 对当前版做快速校验并附带 `proof_validation_errors` 诊断（不改 DB）；`proof_policy.legacy_state` 对缺口/校验失败统一 fail-closed 隔离，不让错误 proved 进入搜索/HTTP。`legacy_state` 的快验按公开证明字段指纹缓存；深层/重建仍在保存/激活执行。
- P-no-graph、no-binding、wrong-claim、missing-root、bad-index、stale-decision、empty-certificate 均由 save 拒绝；保存后被 SQLite 改坏的 missing-root 由 activate 拒绝并保留旧版；正常 clean 仍能保存、激活、重开（2 个正控通过）。

### 2.5 干净仓库可复测与依赖固定（第 0 批）

- 在 `tests/fixtures/r1/` 随仓库固定：
  - `proof_graph_input.jsonl`（SHA-256 `fc3c65a3…`，576 行）与 `proof_graph_expected.jsonl`（`6c9c1afa…`）；
  - `k_cases.json`：K0–K4 展开的最小 Python 源码，取自固定设计样例与已有反例 K4；产品只读源码文本。
- `tests/test_r1_proof.py` 与 `scripts/r1_proof_evidence.py` 只读仓库内 fixtures，不访问 `工程框架/**`、`docs/review/**` 或本机路径。干净 `git archive` 中无 3 报错/2 跳过，440/440。
- 旧 `test_v062_first_batch.LegacyIsolationTests` 的“无图合成当前样例”迁移为**缺证明图/绑定的当前版必须 fail-closed**；`test_v06_inventory_publish` 的真实历史旧版样例明确标 `ca-2026.12.13` 且移除证明图，保留只读历史路径；R1 冲突故障注入改为测试隔离辅助，不再走生产追加入口。旧 429 个测试名与正控均保留，本轮 R1 回归由 5 项扩为 11 项，共 440。
- GitHub 仓库 About 文案属于仓库设置，不在代码/本地测试范围内（见 §4 待同步）。

## 3. 新 50 项逐项表与未决

完整 50 行（48d1240 期望/实测/判定、现行实测/判定、类别、范围）见 [50项复审.csv](r1_48d1240/50项复审.csv)。摘要：

| 组 | 项数 | 48d1240 | c4b5a64 | 处理 |
|---|---:|---:|---:|---|
| B 源码构建 | 3 | 1/3 | **3/3** | 源码代入、无倍率内层可作一般返回前提 |
| C 调用次数 | 27 | 18/27 | **27/27 精确**（abstained 0, wrong 0） | 正常路径条件枚举 + 见证/独立扫描 |
| R 撤销后重开 | 5 | 2/5 | **5/5** | 局部赋值/转存/多次调用依赖同一被调 normal 前提；独立 x+x 保留 |
| V 上游结果不一致 | 1 | 0/1 | **1/1** | 源码/结果/声明独立核对；不一致不授予证明并隔离 |
| E 追加依据 | 4 | 0/4 | **4/4** | 严格内容/证书/根/前提/见证复核，不合格拒绝且无副作用 |
| P 保存与激活 | 10 | 2/10 | **10/10** | 保存/事务激活/重开同一套 deep 校验与 fail-closed 诊断 |

**精确/未决/弃答**：C 组 27 项均给确定判断，无弃答、无误判；支持条件暂未建模的控制流/条件不在 27 行内，产品不生成计数断言（既不证明也不反驳），需要读取者按 `not_recorded`/无断言处理。

## 4. 保留项、残余与尚未运行

- **保留**：旧 114 项（review 71、algebra 20、validator 23）全过；576 图真值字节一致；参考表 441 偏差不变（algebra 6320 对、bytes 13824 行无偏差；guards 288、machine 153 仍未修）；独立 identity 49/59（`L-finite` 已修，余 `C-if, V-normal-return, V-alias-tags, V-alias-signature, V-references, V-slot-map, S-no-wrong-closed, S-reads-unique, S-ternary, S-twice`）；WebKit 既有页面 8/8 通过。
- **范围边界**：数值/返回证明仅覆盖直写纯整数算术 + 直接已知调用（含局部赋值/转存的递归代入）；间接回调、循环、异常、副作用、属性/数组、条件返回不在迁移片段，保持原声明状态而不由证明图提升。调用次数仅支持布尔名/非的 if/else 路径；更复杂控制流/条件保留未建模（不产生确定计数）。代码的符号等价不等于运行时无副作用或终止性；未做外部大规模工程、成本试验或真实模型。
- **规模**：32 对调用从 1024 条判断/4.87MB 降到 32 条/0.97MB（线性），但仍是每对约 30KB 的完整本地证据图，不声称大型项目常数最优；未引入全图懒加载/共享子证明存储。
- **追加依据**：生产入口只接受通过规则/根/证书重放的可信组；`tests` 中合成冲突夹具为隔离注入，不作为生产可填反证路径。有效附加组已验证可保存、重开、撤销；若附件证书未来扩展新规则，需先在 `RULE_REGISTRY`/校验器成对登记。
- **尚未运行**：CA62-08 guards 729 行蕴含矩阵、core59 语义适配器、其余六张数学表语义适配器、真实模型、外部大样本、自动修改工作流；不把本轮 50 项通过换算为产品准确率或放行依据。
- **GitHub About**：建议文案“帮你读懂和维护陌生项目的本地代码搜索工具。搜一个函数或字段，找到谁在用它、哪里改了它。”属于 GitHub 仓库设置；代码仓库本身不含 About 文件，需仓库管理员在设置/接口同步（如授予对应权限可另办）。

## 5. 证据索引与复跑

均在 `docs/v062/r1_48d1240/`：

- `clean-suite.log`（440/440，0 error/skip，`c4b5a64` 的干净 `git archive`）、`local-suite.log`（440/440 本地）
- `review.json`（新 50 项 50/50；含每项期望/实测及 `scale_measurement`）、`50项复审.csv`
- `old-review.json` / `old-algebra.json` / `old-validator.json`（114 项）
- `proof-graph-observed.jsonl`、`proof-graph-observe.json`、`proof-graph-grade.json`（576 项）
- `reference.json`（441 偏差）、`identity.json`（49/59）、`webkit.json`（8/8）
- `summary.json`（提交/树/计数/哈希汇总）

```sh
C=c4b5a64e619c9daaa4eea15c73bab476d531bcf5
OUT=$(mktemp -d); mkdir "$OUT/clean"
git archive "$C" | tar -xf - -C "$OUT/clean"
(cd "$OUT/clean" && python3 -B -m unittest discover -s tests -q)        # 440 OK, no skip
python3 -B docs/review/r1-48d1240/review.py --check                    # 50/50, exit 0
for f in review algebra validator; do python3 -B docs/review/first-a6aaf44/$f.py --check; done  # 114/114
python3 -B scripts/v062_proof_graph.py --input tests/fixtures/r1/proof_graph_input.jsonl \
    --observed "$OUT/observed.jsonl"
python3 -B 核对图结果.py "$OUT/observed.jsonl"   # design bundle checker: match 576
python3 -B scripts/r1_proof_evidence.py --out "$OUT/evidence"          # K0–K4 与撤销回放（仓库 fixtures）
python3 -B docs/review/temporal-5653efe/web_check.py "$C"              # 8/8
```

未修改历史 114 题本、576 真值、K0–K3 设计样例、`docs/review/r1-48d1240/**`、`工程框架/**`、`audit-full/**` 与既有审计材料；新增 fixtures 为测试固定副本。
