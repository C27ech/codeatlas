> **后续补修提示（2026-12-27）**：本轮之后 `docs/review/r1-dedc9e3` 指出被撤销数值依据仍可经未迁移旧返回声明出现；已由代码 `f6df154` 补修（旧返回依赖仅撤销/恢复、schema v2），并交付 CA62-08 守卫适配器。最新结果见 [R1 第三轮交付](R1_DEDC9E3_REPAIR_DELIVERY.md)。

# CodeAtlas v0.6.2 · R1 第二轮复审补修交付（1ba0cea → 84d26cf）

**独立复审工单** `docs/review/r1-second-1ba0cea/README.md`、`handoff.md`、`review.py`、`http_check.py`、`cases.csv`、`results/new.json`  
**本轮起点** `1ba0cea38adf21b4ca87989ac0e0564cf19e018b`  
**最终产品代码提交** `84d26cf74f04e04555ec36e9c72f765473d9c27d`（在 `74a52ae` 基础上补入 WebKit 发布链路加速：bootstrap 与 acceptance 共享同一 snapshot side）  
**最终交付/证据提交** 紧随 `84d26cf` 的 `docs(v0.6.2): record R1 second-review repair...` 提交（即本报告与 `docs/v062/r1_second_1ba0cea/` 所在提交）  
**保留项** 上轮源码代入/无环依赖、旧 50/114/576 内核；**CA62-08 未开工**，仍不签发 R1 放行。

## 1. 实际结果（84d26cf）

| 检查 | 1ba0cea 基线 | 84d26cf 本轮 |
|---|---:|---:|
| 新独立复审 48 项（`r1-second-1ba0cea/review.py --check`） | **7 符合 / 41 不符** | **48/48 符合，退出 0** |
| C 条件调用端到端 27 行（内存→深校验→保存→新进程重开→查询） | 内存 27/27 精确；保存 **3/27**（24 条件调用被 `count_operation_open` 拒）；3/3 重开 | **27/27 内存、27/27 深校验/保存、27/27 新进程重开与查询**，0 弃答/0 误判 |
| A 赋值/翻转/别名/三元 10 项 | 2/10（仅嵌套真值 `nested` 与 `direct` 通过） | **10/10**（含 `always/local/flip/flip-back/alias/ternary/ternary-both`；允许未决的两项也已给正确确定结论） |
| S 首次启动 `S-first-start` | 失败：`ValueError: proof validation failed: count_operation_open:…` | **通过**：首次启动、HTTP 200、`/api/query` 返回 proved |
| HTTP 三例（`http_check.py`） | direct 通过；if_else 启动失败；fixed 启动成功但错报 refuted | **direct / fixed / if_else 全通过，全部 HTTP 200 `status=ok`，计数判定 `["proved"]`** |
| L 参数声明位置（L-0/1/2） | 1/3（只有单数值参数槽 0 对） | **3/3**：`x` 在声明位置 0/1/2，三处槽位/证书一致 |
| D 发布后材料失配（干净+source/result/operation/root） | 1/5（仅 clean；warm/cold 仍有 proved 消费者） | **5/5**：四种损坏均诊断、隔离、无 proved；暖缓存与新进程一致 |
| T 显式/历史检查目标（2 字段） | 0/2（可生成零次反驳但保存重建不一致） | **2/2**：相加归一、写入投影基线、深重建一致，保存/重开得到零次 refuted |
| 旧独立复审 50 项（c4b5a64→） | 50/50 | **50/50**（C 27 精确、保存/重开同过；无退化） |
| 旧 114 项（71 review + 20 algebra + 23 validator） | 114/114 | **114/114**（原件未改） |
| 576 行证明依赖图 | 576/576 match | **576/576 match**，M 64/L 512，观测与参考字节一致 `6c9c1afa…` |
| 干净归档完整 unittest | 440/440 | **443/443，0 error/0 skip**（`clean-suite.log`） |
| 本地完整 unittest | 440/440 | **443/443**（`local-suite.log`；含新增 3 项回归） |
| 参考复测 / identity / WebKit | 441 / 49/59 / 8/8 | **441 / 49/59 / 8/8**（WebKit 在 84d26cf 实测 8/8） |
| R1 证据回放（K0–K4 / 撤销 / 冲突隔离） | 通过 | **通过**（`r1-evidence/`，新规则/材料摘要下重生成） |

## 2. P0-1：调用事实在分析、证书、保存、重开与展示间统一

### 2.1 为什么 27 个答案全对仍不能发布

- 上一版只按名字处理分支：`if flag` 的条件字符串是自由布尔名，不跟踪 `flag = True`、`flag = not flag`、`not flag`、局部别名，也不跟踪赋值版本；A-always / local / flip / flip-back / alias 因此把已覆写的入口变量当作新自由输入，产生 `flag=False` 等不存在的反例路径。
- 表达式用 `ast.walk` 遍历全树：`scale(x) if flag else x+x` 两支都计调用，把实际只执行一支的三元误算；短路表达式同理不按执行顺序。
- 分析器接受条件调用（目标唯一但 `target_closure=conditional`），证书回放器却只接受无条件 `closed`；因此 24 个条件矩阵在内存中看起来正确，深校验/保存全部失败，普通含 `if/else` 调用的新项目在 `AppState` 初始化就抛 ValueError。
- 布尔值域的路径条件若仍靠字符串列表，不可能独立验证入口绑定与执行顺序。

### 2.2 现实现：有界入口绑定的具体轨迹回放

`codeatlas/proof_finalize.py` 新增 `replay_call_trace` / `analyze_call_paths`：

1. **入口绑定有限域**：从函数实体参数元数据取真实布尔形参（如 `flag`），对全部 `2^n` 个布尔入口赋值逐一回放；上限 **6 个布尔变量 / 64 条路径**，超限或任何未支持语法返回不支持（不生成计数判断）。数值形参只作符号值，条件若依赖它就未决。
2. **赋值产生新值**：每条轨迹有当前名字到值的环境；`flag = True` 后条件为真；`flag = not flag` 读取旧值再覆盖；`other = not flag` 绑定当时的值；`b=a` 等局部别名按当前环境解析；`not flag` 重新求值；不存在“入口名被重新赋值后还按入口输入分支”。返回路径记录实际 `bindings`、分支 `branch_trace`、条件文本、全部事件及目标事件序列。
3. **按 Python 求值顺序**：只支持直写语句、if/else、局部赋值/注解赋值、布尔常量/形参/赋值、`not`、局部布尔别名、`and/or` 短路、比较、条件表达式（只求值被选中支）、直接闭合已知调用、整数加减乘及函数调用（先实参后调用事件）。循环、生成器、lambda、属性/下标调用、关键字/间接调用、未知条件或自由变量等直接不支持，**不猜零、不发确定判断**。
4. **事件回放与目标契约**：每个实际执行的调用按源码 `(line,col)` 唯一匹配引擎 call operation；目标从 `callee_entity/targets` 唯一解析；`target_closure` 为 `closed` 或 `conditional` 均须目标唯一已知，`open`/多目标/未知拒绝；事件按真实发生次序记录；条件调用在未选中的分支不产生事件。扫描根仍覆盖本函数某次路径实际可能到达的所有操作；不可达事件与未访问操作分别记录。
5. **计数结论**：`call.count_exact` 升 **v3**，证书 `event-count-paths-2`，模型 `entry-bindings-versioned-trace-v2`：
   - 枚举全部入口布尔赋值并回放；**所有可行正常路径目标次数均为 1** → direction `+` proved；
   - 存在任一可行路径次数不为 1 → direction `-` refuted，且必须给出该路径的入口 `bindings`、分支轨迹、事件序列与观测次数；
   - 其他一切情况不发断言（未决/弃答），不会为了“全绿”猜零或删条件调用。
6. **回放校验不读证书自称结果**：`_count_certificate_errors` 从快照源码、函数参数与原始 operations 独立重放每条证书入口绑定，核对：
   - 证书必须覆盖全部 `2^n` 个入口布尔赋值且无重复/缺失；路径 `bindings` 形状、分支轨迹、条件、全事件与目标事件、次数逐个等于独立回放；
   - 规则方向与 `all_paths_one` 一致；正例无 witness；反例 witness 必须在独立回放该 bindings 时确实落到次数 !=1 的路径（不是“某列表里有0”）；
   - 扫描根路径/事件/计数/布尔变量/路径上限与证书一致；`all_operation_ids`/未访问操作也与源操作集合一致。
   - 校验接受按实际路径条件执行的条件目标事件（不要求无条件 `closed`），但必须通过上述完整轨迹回放；伪造/缺失/错顺序/错绑定/错事件码/错条件/错次数的证书不能恢复 proved。

对应：`A-if`、`C-001…C-222`、`S-first-start` 保存/重开通过；`A-always/local/flip/alias` proved；`A-flip-back/ternary/nested` refuted；`A-ternary-both/direct` proved；HTTP fixed 展示 proved。

### 2.3 规则/证书版本与同名旧记录

本轮更改了调用计数以及倍率槽位语义，规则 `return.direct_poly`、`return.compose_call`、`call.count_exact` 登记版本均为 **3**（v2 图不再被当作现行有效）。判断有效性不依赖顶层 `analysis_version` 字符串：

- 图内每条规则/组版本必须与当前 `RULE_REGISTRY` 对应，证书类型、条件模型、槽位、绑定摘要逐项匹配；
- 上一版 `ca-2026.12.14` 的 v2 图（或缺少 `material_digest` 的旧绑定）在快速/深校验中报 `rule_registry_mismatch` / `proof_binding_digest_mismatch` / `material_digest_mismatch`，`legacy_state` fail-closed 隔离，`Store.save_snapshot`/`activate_snapshot` 拒绝当作现行版本发布；
- 旧库仍可通过 raw 读取历史材料，但不展示为当前已证；本轮不自动重算历史图，若用户要把旧库纳入新规则须从源码重新构建新版本。旧 50/114/576 使用冻结材料或新建当前规则图，均保持通过。

## 3. P0-2：材料一致与所有读取入口统一

### 3.1 实际材料摘要（不是只看图自称摘要）

`proof_material_digest(snapshot)` 对证明含义相关原始材料做独立 SHA-256：

- 源文件 `id/path/language/hash/size` 与**文件内容实际 SHA-256**；
- 全部 operations（调用解析/目标/条件/参数/结果等）；
- 函数实体的结果/正常返回/域/参数/跨度/行为标签及证明投影字段；
- 全部 claims（含 value/strength/lifecycle/证明字段等）；
- EQUIV_FOR 关系、结构族（含 confidence/投影字段）、显式/历史计数目标规格。

构建/定稿/结算/身份刷新均把 `material_digest` 写入 `proof_binding`（`pipeline.py`、`finalize_proof`、`settle_snapshot_proof`、`_refresh_graph_identity`）。快速校验每次核对 `binding.material_digest == proof_material_digest(snapshot)`；深校验另从源文件/操作重建图并与绑定摘要/图自摘要/重建摘要比对。

### 3.2 快速缓存按实际内容失效

`_quick_validation_fingerprint` 不再引用图自称的 digest 当缓存键的全部：现在包含**实际材料摘要**、由当前图对象重算的实际图 digest、绑定、快速诊断标记。修改临时库里的源文件、实体 `result`、调用目标引用、根列表任一字段都会改变实际材料摘要/图摘要，进而使旧的快速通过缓存失效，重新校验得到错误；进程内预热不能复用干净时的旧结论。

### 3.3 失效后的消费者统一隔离

- `Store.get_snapshot_raw` 对当前版本做快速校验；有错时返回副本附 `proof_validation_errors`（不改数据库），`Store.activate_snapshot` 事务内 deep 校验通过才切指针。
- `proof_policy.isolate_snapshot_for_current_use` 对历史/校验失败视图：
  - **移除 `proof_graph`**，把原图摘要/结算仅放到 `legacy_original_*` 历史字段；
  - `proof_summary` 改为 `proof-summary-legacy-isolation`/`quarantined`，不含当前 proved 决定；
  - claim 的 `proof_decision` 改为 `unknown`，原值存 `legacy_original_proof_decision`；`proof_eligible=false`、`lifecycle=quarantined`、strength/coverage 降级；
  - 实体 proof 断言/倍率字段清空并保留 `legacy_original_*`，行为标签/族/关系隔离。
- 因而 `execute_query` 的顶层 `proof_dependency`、行级数值 `decision`、`/api/proof`、搜索 proved 结果、HTTP 详情全部不再声称原结论已证；审计仍可看 `legacy_original_*` 与 raw 原文。
- D-source/result/operation/root 在 `load_current`（同进程暖缓存）与子进程 cold reopen 均报诊断且无 proved；D-clean 对照保持正常 proved；`tests/test_r1_proof.py` 新增材料实际篡改/消费者隔离回归。
- 发布链路加速：`AppState.bootstrap` 将已取得的同一 snapshot side 传给 `acceptance_view(..., side=...)`，避免重复深拷贝/标注/验收读取；仓库 bootstrap 暖缓存约 1.3–1.6s（此前约 2.2s），WebKit 既有导航 8/8 在 84d26cf 整体通过。该优化不改验收计算或 HTTP 契约。

## 4. P1：声明顺序槽位、显式目标与规模

### 4.1 L 参数声明位置（3/3）

- 正式契约采用**函数声明的形参顺序槽位**（`outer(x:int, a:bool, b:bool)` 中 `x` 为槽 0；`outer(a:bool, x:int, b:bool)` 中为槽 1）。不再用常量 0。
- `source_info` 保存声明顺序 `param_names`；倍率命题 `input_slot = param_names.index(x)`，同步写入 factor predicate、answer、scope、`declared_slots`、证书 `input_slot/param_name/slot_map_id` 与 question key；外部追加校验及证书回放按实体声明参数核对槽位与形参名。
- L-0/L-1/L-2 均通过，保存/重开槽位为各自声明位置；数值返回与旧单参数槽 0 样例不变。

### 4.2 T 显式与历史检查目标（2/2）

- `_normalize_call_target_specs` 将 `proof_call_targets`、`call_count_protections`、`previous_call_count_targets` 三种载体（映射或记录列表）**取并集、去重、排序**，不再只取第一个真值。
- 归一化规格写入 `graph["projection_base"]["call_target_specs"]`；从投影基线重建（深校验/激活/重开）恢复为 `proof_call_targets`；`finalize_proof` 刷新 proof binding 的图摘要/材料摘要，`Store.save_snapshot` deep 重建与持久图一致。
- T 的两个字段分别登记 `outer→scale` / `outer→spare`，无真实调用的两个目标均有可保存的零次 refuted；并保留真实已调用目标，旧/新清单相加。仅在内部登记/测试入口验证；未宣称外部配置/UI 已完成接线。

### 4.3 规模：不再产生 N²（实测两族）

`_select_count_targets` 保留实际调用边为默认；无实际调用者：

- 优先只生成显式/保护/历史登记目标；
- 若项目恰有**单一**已调用目标，则为无调用非叶函数保留该目标的零次对照（保留 C-000 `outer→scale` 与 K2 `preview→scale` 的零次结果）；
- 多个已调用目标时不为所有无调用函数合成零次反证；叶被调者不反问；
- 显式登记始终生效（见 T）。

新增/更新生成只按真实执行路径计数，所以“普通 `if/else` 调用”有 2 条入口路径、各 1 次 → proved；`scale(x);scale(x)` 实际两次 → refuted；`scale(x)` + 旁观函数不再有笛卡尔积。

| N 调用对 + N 旁观函数（新复审测量族） | 1ba0cea 断言/反驳/图字节 | 84d26cf 断言/反驳/图字节 |
|---:|---|---|
| 4 | 20 / 16 / 225,436 | **4 / 0 / 159,468** |
| 8 | 72 / 64 / 580,173 | **8 / 0 / 311,530** |
| 16 | 272 / 256 / 1,708,184 | **16 / 0 / 617,634** |
| 32 | 1,056 / 1,024 / 5,636,999 | **32 / 0 / 1,232,656** |

| N 调用对（旧 50 测量族，无旁观） | 84d26cf 断言/反驳/图字节 |
|---:|---|
| 4 | **4 / 0 / 130,176** |
| 8 | **8 / 0 / 251,878** |
| 16 | **16 / 0 / 497,545** |
| 32 | **32 / 0 / 991,091** |

两族断言数均为 N、零次反驳 0、字节数近线性（每对约 30–39KB 完整本地证明）。不声称常数最优或外部大项目性能；仅消除平方增长。

## 5. 新 48 项逐项表

完整 48 行（1ba0cea 期望/实测、84d26cf 实测/判定、处理类别、残余范围、证据定位）见 [48项复审.csv](r1_second_1ba0cea/48项复审.csv)。分组数字：

| 组 | 项数 | 1ba0cea 通过 | 84d26cf 通过 | 修复要点 |
|---|---:|---:|---:|---|
| C 条件调用端到端计数 | 27 | 3 | **27** | 版本化入口赋值/三元/短路/别名回放；证书/保存/重开统一允许按路径执行的条件目标事件，完整覆盖与见证复核 |
| A 赋值/局部/翻转/别名/三元 | 10 | 2 | **10** | 真实求值顺序与赋值版本；未支持保持未决，不猜零 |
| S 首次启动 | 1 | 0 | **1** | 条件调用证书可深校验保存，`AppState`/HTTP 正常启动 |
| L 声明参数槽 | 3 | 1 | **3** | 声明顺序槽写入谓词/作用域/证书/答案并核对 |
| D 发布后材料失配 | 5 | 1 | **5** | 实际材料摘要 + 缓存失效 + 隔离视图移除证明图/当前判定 |
| T 显式/历史目标 | 2 | 0 | **2** | 三类目标并集归一入投影基线与重建；最终图/绑定一致 |
| 合计 | **48** | **7** | **48** | 0 项未决/0 项跳过；不把检查数换算准确率 |

独立 HTTP 复测（不叠加计入 48）：`direct`、`fixed`、`if_else` 三场景均 HTTP 200、`status=ok`、计数判定 proved；`fixed` 的证书 witness 为 null（两次入口布尔值均执行一次），不再出现忽略赋值的 `flag=False` 假反例。

## 6. 保留项、范围边界与未运行

- **保留且重跑通过**：旧 50/50；旧 114/114；576/576；参考 441 偏差；identity 49/59（余 10 项未修）；WebKit 既有 8/8；R1 K0–K4/撤销/冲突隔离证据回放。
- **未运行/仍未修**：CA62-08 guards 729 矩阵、core59、其余六张数学表语义适配器、真实模型、外部大样本、自动修改工作流；不把本轮 48 项通过当作 R1 放行或整体准确率。
- **计数范围**：布尔入口参数至多 6 个、路径至多 64；支持直写、布尔赋值/翻转/别名/`not`/`and/or` 短路/比较/三元选中支/整数浅算术/直接闭合调用；循环、生成器、复杂函数调用、属性/下标、异常控制流等不接入确定计数，保持未决/不生成断言。未接入的合法源码在定稿前保守处理，尽量不影响其余材料保存（S 的条件调用现已支持）。
- **发布材料一致性**：材料实际摘要覆盖源文件内容、调用操作、函数结果、claims、等价关系/族和目标规格；图/证明投影的非法改写在发布/激活/读取时被拒或隔离。历史 v2/缺材料摘要记录不自动重写，只做历史隔离；如要纳入新规则需从源码重建成新快照。未修改用户数据库、旧 114/576/设计/audit 原件。
- **L 契约**：当前明确采用声明顺序槽位；不提供独立“仅数值参数子序号”命名空间及映射表；若后续需要该替代契约，应单独立项并保持谓词/作用域/证书/回放/映射同步。
- **T 契约**：内部登记/测试入口已贯通保存与重建；未提供 CLI/配置/HTTP 管理显式目标的外部产品开关，也未宣称外部接线完成。

## 7. 证据与复现（84d26cf）

证据目录 `docs/v062/r1_second_1ba0cea/`：

- `review.json`（48 项完整期望/实测/测量；48/48）、`48项复审.csv`
- `http.json`（direct/fixed/if_else 三例 HTTP 证书）
- `old50.json`、`old-review.json`、`old-algebra.json`、`old-validator.json`
- `proof-graph-observed.jsonl`、`proof-graph-grade.json`（576/576）
- `reference.json`（441 偏差）、`identity.json`（49/59）、`webkit.json`（84d26cf 8/8）
- `clean-suite.log`（干净归档 443/443，0 error/0 skip）、`local-suite.log`（本地 443/443）
- `r1-evidence/real-chain-evidence.json`、`r1-evidence/revocation-playback.json`、`r1-evidence-run.json`
- `summary.json`（提交/树/规则版本/测量/计数）

```sh
C=84d26cf74f04e04555ec36e9c72f765473d9c27d
OUT=$(mktemp -d); mkdir "$OUT/clean"
git archive "$C" | tar -xf - -C "$OUT/clean"
(cd "$OUT/clean" && python3 -B -m unittest discover -s tests -q)            # 443 OK, no skip
python3 -B docs/review/r1-second-1ba0cea/review.py --check                 # 48/48, exit 0
python3 -B docs/review/r1-second-1ba0cea/http_check.py                     # 3/3, exit 0
python3 -B docs/review/r1-48d1240/review.py --check                        # 50/50, exit 0
for f in review algebra validator; do python3 -B docs/review/first-a6aaf44/$f.py --check; done  # 114/114
python3 -B scripts/v062_proof_graph.py --input tests/fixtures/r1/proof_graph_input.jsonl \
    --observed "$OUT/observed.jsonl"
python3 -B 核对图结果.py "$OUT/observed.jsonl"                             # design checker: match 576
python3 -B scripts/r1_proof_evidence.py --out "$OUT/evidence"              # K0–K4/撤销/冲突隔离
python3 -B docs/review/temporal-5653efe/web_check.py "$C"                  # 84d26cf 8/8
```

未修改 `docs/review/**`、`工程框架/**`、`audit-full/**`、旧 114 题本/576 真值或冻结 K 样例；`tests/fixtures/r1` 继续为仓库固定复测材料。本轮新增回归：`tests/test_r1_proof.py` 由 11 项扩为 14 项（赋值/翻转/三元/保存重开、声明槽与显式目标、材料篡改暖/冷隔离），仓库测试总数 443。
