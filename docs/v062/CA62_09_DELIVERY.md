# CodeAtlas · CA62-08 合并与 CA62-09「结构化假设、条件证明、跨函数代入与独立验算」交付

**本轮起点** `fa491878cd2d76a5593fbf1f3d54ff16932e5345`  
**独立复审五文件合并提交** `c0df37d4a417badd7e16cd3a615119d2f25fba60`  
**CA62-09 产品代码提交** `878bfe72cff6385cf45036298030dd04ef673874`（分析版本 `ca-2026.12.15`，规则 `rules-v0.4`）  
**范围** 保留复审者五个本地改动一并提交；完成 CA62-09 的有限域结构化假设、作用域条件、跨函数前提代入、入口出口重绑定、独立产品采集器、520 行独立判卷与 6 类证据篡改拒绝。**不宣告完整 CA62 或 v0.6.2 放行，CA62-10 未开工。**

## 1. 复审者五文件（原样保留并单独提交 `c0df37d`）

按 `docs/review/ca62-08-fa49187/handoff.md` 核对并合并：

| 文件 | 内容 | 本地复核 |
|---|---|---|
| `codeatlas/ca62_guards.py` | JSON 类型化身份（`"1"` 与 `1` 不同）、`!atom` 与结构化 `not` 同操作数、不透明谓词显示修正 | `tests/test_search_guards.py` 与 `test_ca62_guards.py` 通过 |
| `codeatlas/search.py` | 搜索相容性改用 `ca62_guards.analyze_pair`；未识别/超预算只排除有直接证据的同名冲突；保留大小写/数字后缀/中文名 | `docs/review/ca62-08-fa49187/review.py --check` 退出 0（真实函数库12/12、HTTP12/12） |
| `codeatlas/server.py` | HTTP `condition` 重复参数按合取保留（空值忽略）；其它参数沿用末值 | HTTP 冲突过滤及旧 HTTP 回归通过 |
| `tests/test_api.py` | 冲突重复 condition 对照（`a,!a` / 交换 / 空尾） | `test_api` 通过 |
| `tests/test_search_guards.py`（原未跟踪） | 729 全序合取对、名称/同义、未知不误排除、真实调用过滤、类型不碰撞、`!` 与 `not` 一致 | 与 `test_ca62_guards` 全部通过 |

保留原始历史交付：`docs/v062/R1_FIRST_REPAIR_DELIVERY.md`、`R1_SECOND...`、`R1_DEDC9E3...` 与 `docs/V062_CA62_00_07_DELIVERY.md` 不改写。**历史 441/729 是 CA62-08 修复前旧 `参考复测.py` 的 guards.compatible 口径**；本轮新报告另列基线/实测：

| 项目 | 历史/本地基线 | 最终产品（878bfe7） |
|---|---|---|
| 干净归档单测 | 复审报告：fa49187 478/478，五文件后 484/484 | **495/495，0 error/0 skip** |
| 本地完整单测 | — | **495/495** |
| CA62-08 独立 `review.py --check` | 原版真实函数库成功率低、HTTP 丢条件 | **退出 0：chains 4、lib 12、http 12、typed 18** |
| `formulas.py --check`（4096 对、6208 固定种子） | compatible/entails/vacuity 偏差 516 对 | **compatible/entails/vacuity/asymmetry/wrong 全 0** |
| 搜索内部相容性（直接函数测试） | 旧算法 441/729 | **729/729**；`test_search_guards` 覆盖 |
| 独立守卫适配器相容 / 蕴含 | 旧搜索兼容 204 错收/84 错拒；蕴含未运行 | **729/729 相容（真值343）、729/729 蕴含（真值125）、不对称 0** |
| `参考复测.py` | 历史总偏差 441（guards 288 + machine 153） | **153**（仅剩 machine：x86 48 wrong；arm64 60 wrong +45 unresolved；algebra.int/u32 各3160、guards.compatible 729、bytes 13824 全 match；脚本仍退出1） |
| R1 第三轮 31 / 旧48+HTTP / 旧50 / 旧114 | 通过 | **31 / 48+3 / 50 / 114 全部通过** |
| 576 依赖图 | match | **match** |
| identity 59 | 49/59 | **49/59**（余10未修） |
| WebKit 原时限 | 复审报告原脚本退出 6/step11；本地旧结果有超时 | **本轮原时限退出 1，WebKit 返回 4，最后步骤 9（DOM 等待超时）** |
| WebKit 放宽时限诊断 | 复审报告诊断 8/8、43.65s | **诊断退出 0，8/8；interact 48.63s，三次重建 6.22/7.88/5.87s** |

## 2. CA62-09 复现根因（preflight09 13 组）

`preflight09.py` 只采集产品，不改变量。修复前 13 组中：`disjunction` / `negative` / `substitution` / `conditional_assert` / `prefix` / `other_binding` / `negated_lhs` 丢失或误消 `d ≥ 0` 等必要前提；`shadow` 把字段旧值与同名形参写成两个“入口值/旧值”；`conditional_assert` 丢掉分支条件；`reversed` / `local_contract` 无法用结构化前提覆盖；`bare/zero/positive` 的展示条件依赖不完整文本规则。实际问题包括：

- 假设只存为全局字符串列表，`nonnegative_assumed` 用正则按子串匹配变量；没有入口/函数/调用实例/路径/值版本身份。
- `d >= 0 or d < -10`、`not (d >= 0)`、`-d >= 0`、`delta >= 0`、`数d >= 0` 与 `d >= 0` 被字符串规则混淆；显示文本直接作为推理输入。
- 调用方需求/被调函数 `@pre` 只把原文加入全局列表，未做形参→实参的表达式代入；`require_nonnegative(-d)` 的 `d >= 0` 被误当调用方 `d >= 0`。
- 条件 assert 只 `add_assumption` 文本且丢失“仅该分支/断言开启且成功”的作用域；断言关闭无法重跑。
- 入口出口通过 `.replace("旧值","入口值")` 改显示文本，无法分辨形参 `旧值` 与字段值版本；写操作按行/列合并时只取第一条路径的 F02 模型。

## 3. 本轮实现

### 3.1 有类型、有作用域的条件 IR（`codeatlas/conditions.py`）

- 值项：整数/布尔常量、显式 binding 的引用、一元 `-`/`not`、`+ - *`；条件节点：比较（`> >= < <= == !=`）、`and/or/not`、布尔常量。
- Binding 两类且带完整身份与内容 ID：
  - `param`：入口函数、函数定义、路径、声明槽位、类型、入口/调用实例；
  - `field_read`：入口、函数定义、路径、对象/属主/字段、读取位置、`read_seq/read_version/epoch`、调用实例。
- 条件 ID 仅由去掉显示/label 后的结构内容哈希；显示文本独立派生，不参与身份或推理。原文 `raw` 只供展示与审计。
- 受限假设语法解析：整形/布尔常量、括号、一元负号、参数名、比较、`and/or/not`；未知名称、调用、属性、三元等**不解析为可消条件**，保留 raw 且不用于省略前提。
- 保守整数边界蕴含 `condition_entails`：仅用于判断已证的无条件前提能否覆盖某个必要 side-condition；识别 `0 <= d` 与 `d >= 0`、整数 `d>=1`⇒`d>0`/`d>0`⇒`d>=0`，不把析取、否定、`-d>=0`、不同 binding 当作覆盖；无解前提不用于删条件。
- 条件/前提/覆盖率记录 schema：`ca62-condition-1`、`ca62-binding-1`、`ca62-assumption-1`。

### 3.2 引擎路径假设与跨函数代入（`engine.py`）

- `State.assumptions` 随分支复制；`State.guards` 保留既有展示字段，结构化假设才是覆盖/求解依据。
- 入口 `@pre`/`@assume`/模块 `@assume` 解析到入口参数 binding，来源记为 `entry_pre`/`entry_assume`/`module_assume`，记录入口、函数、路径、调用链、原文与源跨度。
- `if/else`、三元、调用目标选择产生 `if_guard`/`ternary_guard`/`target_guard`；`assert` 只在 `assertions_enabled=True` 且经过该语句的成功路径上加 `assert_guard`。`build_snapshot(..., assertions_enabled=False)` 已贯通 pipeline、builder、分析缓存键、storage evidence 重分析、快照字段与模型；关闭断言时不加前提也不阻断路径。
- 跨函数调用：`_call_contract_assumptions` 将 callee 的 `@pre/@assume` 中形参名字替换为**调用点实参的 typed term**。`require_nonnegative(-d)` 的 `@pre d >= 0` 得到 `-参数 d ≥ 0`（实体参数可回放为 `-d ≥ 0`），不是 `d ≥ 0`；契约记录 `call_pre`、callee 定义、调用实例 `charge->require_nonnegative`、调用点和调用链。正常返回后仅将契约记录并入调用方路径，不泄漏 callee 局部名或 callee 内部分支 guard。
- `detect_f02` 不再使用文本/正则判断。对每类规则生成**完整 typed conditions**：
  - 非增：`写前 field ≥ 0 ∧ 参数 dec ≥ 0`；
  - 严格下降：`写前 field > 0 ∧ 参数 dec > 0`；
  - 字面量扣减仍按整数值化简显示，但完整条件保留并可由结构化求值器核验。
- 显示条件只有在**无条件入口前提**能由整数边界蕴含证明覆盖时省略该项；记录 `covered_by`（assumption ID/source/raw/condition）和 `premises_used`。完全条件 `full` 始终保留。结果：`reversed`/`local_contract` 可省略被 `d>=0` 覆盖的非增 `d≥0`，但严格下降仍保留 `d>0`；析取/否定/`-d`/异名参数均保留 `d≥0`。
- 字段/形参同名（`shadow`）：字段 binding 显示 `写前 fuel`，形参 binding 显示 `参数 旧值`；两者 ID、kind、作用域独立。入口出口用第一条入口读的 typed binding 重建条件，**无字符串 replace**；旧值读取版本必须与入口版本一致且中间无写/未知调用时才生成 entry_exit。
- 多路径相同写行：builder 保留每条路径的 `path_models`（路径 guard、结构化 assumptions、完整/显示条件）。只有所有合并路径都有 F02 且条件结构一致（忽略路径专属 read_seq/version 等执行身份，仅比语义 binding/公式形状）才发布统一 claim；路径条件不同或部分无 F02 时**不发布确定下降 claim**，在写操作上记录 `f02_withheld` 并生成 `proof_gap`（unknown，带具体原因），防止按行去重误用第一条路径。
- `captured_read`（未知回调后）完整条件使用“读取时旧值”且保持 partial；不伪造成写前当前值。

### 3.3 声明、校验与版本

- `structured_condition`（`ca62-structured-condition-1`）写入时间 F02/entry_exit claim：`full`、`displayed`、`requirements`（每个原子完整 ID/条件/是否显示/覆盖前提）、`premises_used`、`path_assumptions`、`path_models`（含每路径完整/显示条件及前提）。旧 `value` 与 `scope.condition` 保留兼容展示。
- 草稿/模型证据安全：结构化元数据键刻意避开 `*_display` 等界面线索后缀，防止模型证据抽取把元数据当线索；`test_acceptance_review` T14 通过。
- `condition_audit.py`：
  - `validate_claim_conditions` 重算条件 ID/显示、要求 `full == ∧(所有 requirements)`、`displayed == ∧(shown requirements)`；核验 coverage 只来自无条件入口假设且确实蕴含；核验 binding 内容 ID、入口作用域、字段位置/入口读版本、字段/形参角色；核验路径模型与写操作 recorded path models 的 guards/assumptions 一致。
  - `validate_snapshot_conditions` 检查快照所有相关 structured claim。
  - collector 的 `validate_evidence_document` 还进行**源码根校验**：用证据内嵌源重新构建，对比 typed assumptions 与结构化 claims；并逐行重算 520 行输出/路径可行性/绑定值，抓取翻转布尔值或改绑定值。6 类负对照（作用域错绑、`-d`→`d`、删分支、入口值塞入参数槽、翻行值、撤掉 `@pre` 但复用旧证据）均被拒绝，测试覆盖。
- 分析/规则身份升级：`ANALYSIS_VERSION=ca-2026.12.15`、`RULES_VERSION=rules-v0.4`；分析缓存键包含断言开关与版本；`proof_material_digest` 纳入结构化 assumptions 与 assertions_enabled。旧 `ca-2026.12.14` 快照降为历史/隔离视图，不自动重算。

### 3.4 独立产品采集器与证据

`scripts/ca62_09_collector.py`：

- 只读取 `--input` 的 520 行无答案 inputs09 JSONL；按 `(path, entry, source, assertions_enabled)` 分组，每组仅构建一次符号快照，写入临时 SQLite、重新打开，记录 build/reopen digest 与搜索稳定性。
- 逐行选择产品 claim（entry 匹配、写前 basis、对应写操作/字段），先经审计验证，再将具体 `before`/`params` 代入完整 typed condition 的 binding；仅当至少一条 typed 路径的 assumptions 在该行成立时求值；否则输出 null（契约不满足/断言矛盾的额外负例走此路径）。**不计算 `max(0, old-d)`，不读取 oracle、参考输出或复审记录。**
- 候选 JSONL 每行恰有 `id, non_increasing, strict_decrease`，后两者为 JSON bool 或 null。
- `--evidence` 写出可复查 JSON：每组源文本/哈希、分析/规则版本、快照 ID、构建/重开摘要、搜索前后结果、typed assumptions、完整相关 claims/operations/field_traces；每行 path/entry/operation/claim/versions/call instances/field events/feasibility/used assumptions/binding concrete values。`--validate-evidence` 可独立重验证据与源一致性。
- 负例（不计入 520）：`local_contract` 契约违反（d=-3）→ null/null；`conditional_assert` 开启断言且 a=True,d=-3 路径被断言阻断 → null/null；同输入关闭断言 → false/false（断言不参与也不阻断）；shadow h=10、参数旧值=1 → true/true；旧值=-5 → false/false。

## 4. CA62-09 独立验算结果

独立判卷器 `docs/review/ca62-08-fa49187/oracle09.py`：

- `--self-test`：`rows=520, checks=1040, control=true, mutations_rejected=5`，退出 0。
- `--candidate docs/v062/ca62_09/observed09.jsonl`：**退出 0，`passed=true`；rows=520、observed=520、missing=0、counts.match=1040**。
- 520 行全部给出布尔结果，0 null；输出分布（不是准确率）：`non_increasing=true` 204、`strict_decrease=true` 96。按场景：

| 场景组 | 行数 | non_increasing=true | strict_decrease=true |
|---|---:|---:|---:|
| bare | 64 | 24 | 12 |
| shadow | 64 | 24 | 12 |
| prefix | 64 | 24 | 12 |
| other_binding | 64 | 24 | 12 |
| conditional_assert | 48 | 24 | 12 |
| disjunction | 40 | 24 | 12 |
| substitution | 40 | 6 | 0 |
| negated_lhs | 40 | 6 | 0 |
| negative | 32 | 0 | 0 |
| reversed | 32 | 24 | 12 |
| local_contract | 32 | 24 | 12 |

- 证据审计：`evidence09-validation.json` = `{"status":"pass","errors":[]}`；520 行逐行重算与 source-rooted claims/assumptions 对比通过。
- 13 组 preflight 最终观测：`preflight-final.json`；全部仍为 `strength=conditional` 且有完整 typed 条件/覆盖证据，没有把条件下降说成无条件“每次都会下降”。`conditional_assert` 无 closed entry_exit（按 T32 保守边界），其写前 claims 保留两条路径模型。

## 5. 自动化测试与边界

- 仓库完整测试：**495 项，干净归档 495/495、本地 495/495，0 error/0 skip**。相对上轮新增 5 项复审者 `test_search_guards.py`、11 项 `test_ca62_09_conditions.py` 等；`test_ca62_09_conditions` 覆盖结构化条件、shadow/entry-exit、覆盖省略证据、断言开关、回调与跨入口、解析/蕴含、6 类证据/快照篡改拒绝、混合分支 withhold、collector 520 行与 build/reopen/search、契约/断言边界。
- 旧回归：R1 31/31（132 绑定）、R1 48/48 + HTTP 3/3、历史 50/50、旧 114/114（71+20+23）、576/576；`参考复测.py` 153 均仅 machine，guards 已恢复 729/729。
- WebKit：原时限 `web_check.py 878bfe7` 退出 1，子进程返回 4，最后步骤 9（DOM 等待超时；与复审者在原时限观察到退出 6/step11 同为时间边界，不是新功能断言失败）；放宽时限诊断 `web_timing.py 878bfe7` 退出 0、**8/8 检查通过**，interact 48.63s，三次重建 6.22/7.88/5.87s。分开列示，不宣称原时限通过。
- 范围边界：
  - 只支持普通数学整数、单变量比较/常量、布尔组合、文档中受限假设语法与顺序路径；无通用算术理论/SMT、跨循环不变式、指针别名/对象不变式、浮点/模回绕或任意 Python 语义。
  - 多路径仅在所有路径 F02 完整条件语义一致时发布统一写前/entry_exit 结论；不同公式/部分路径无 F02 时以 `f02_withheld`/unknown 原因弃答（不猜）；未实现完整任意路径合流证明。
  - `entry_exit` 仍限于单路径、入口读与末次写版本/别名检查通过、写后无未知调用；分支/回调的 entry_exit 不强行生成。
  - 未运行 CA62-10、其余数学表语义适配器、core59、真实模型、外部大样本/自动修改。identity 仍 49/59；machine 153 偏差未修。不将 1040 个判卷匹配或 495 tests 换算为通用准确率/完整放行。
- 未修改历史审计材料、旧参考答案、`工程框架/**`、`docs/review/**` 或既有交付历史；README/技术参考中历史 441/729 明示为历史口径，并链接本报告与当前实测。

## 6. 证据与复跑（878bfe7）

证据目录 `docs/v062/ca62_09/`：

- `oracle09-result.json`（passed true, match1040）、`oracle09-selftest.json`、`observed09.jsonl`、`520项结果.csv`
- `evidence09.json`（完整结构化/逐行证据，约4.6MB）、`evidence09-validation.json`
- `preflight-final.json`（13组）
- `clean-suite.log`（495）、`local-suite.log`（495）
- `ca62_08-review.json`、`ca62_08-formulas.json`、`guards-check.json`、`guards-observed.jsonl`、`guards-explain.jsonl`
- `r1-31.json`、`r1-48.json`、`r1-48-http.json`、`r1-50.json`、`old114-{review,algebra,validator}.json`、`proof-graph-grade.json`、`reference.json`、`identity.json`
- `webkit-original.json/.err`、`webkit-diagnostic.json/.log`
- `summary.json`

```sh
C=878bfe72cff6385cf45036298030dd04ef673874
OUT=$(mktemp -d); mkdir "$OUT/clean"
git archive "$C" | tar -xf - -C "$OUT/clean"
(cd "$OUT/clean" && python3 -B -m unittest discover -s tests -q)            # 495 OK
python3 -B scripts/ca62_09_collector.py \
  --input docs/review/ca62-08-fa49187/inputs09.jsonl \
  --output "$OUT/observed09.jsonl" --evidence "$OUT/evidence09.json"
python3 -B docs/review/ca62-08-fa49187/oracle09.py --candidate "$OUT/observed09.jsonl"  # passed true match1040
python3 -B scripts/ca62_09_collector.py --input docs/review/ca62-08-fa49187/inputs09.jsonl \
  --output "$OUT/unused.jsonl" --validate-evidence "$OUT/evidence09.json"             # pass
python3 -B docs/review/ca62-08-fa49187/review.py --check                   # exit0
python3 -B docs/review/ca62-08-fa49187/formulas.py --check                 # mismatches 0
python3 -B scripts/ca62_guard_adapter.py --input docs/review/r1-dedc9e3/guard-inputs.jsonl \
  --output "$OUT/guards.jsonl"
python3 -B docs/review/first-a6aaf44/guards.py --candidate "$OUT/guards.jsonl" --check  # 729/729 both
python3 -B docs/review/r1-dedc9e3/review.py --check                        # 31/31
python3 -B docs/review/r1-second-1ba0cea/review.py --check                 # 48/48
python3 -B docs/review/r1-48d1240/review.py --check                        # 50/50
for f in review algebra validator; do python3 -B docs/review/first-a6aaf44/$f.py --check; done  # 114/114
python3 -B 工程框架/v0.6.2/参考复测.py                                      # exits1: only machine 153
python3 -B docs/review/temporal-5653efe/web_check.py "$C"                  # original time limit: fails/timeout (env)
python3 -B docs/review/ca62-08-fa49187/web_timing.py "$C"                  # relaxed diagnostic: 8/8
```
