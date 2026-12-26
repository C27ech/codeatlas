# 独立评审修复复测记录

> 基线提交：`f89bda4`（初版交付）。独立评审材料位于本地 `docs/review/`，由评审方单独提供，**不随本仓库上传**，也未修改其中任何文件。本记录只描述修复后的可复跑结果、仍未解决的问题与边界，不把回归通过写成通用准确率。

## 1. 复跑方式

```sh
# 当前工作区（代码库变化后题目会随源码重新生成）
python3 -B docs/review/recheck.py --inputs . --check

# 固定被测输入（f89bda4 的源码作为数据，分析器用当前版本）
baseline=$(mktemp -d)
git archive f89bda4 | tar -x -C "$baseline"
python3 -B docs/review/recheck.py --inputs "$baseline" --check

# 产品自身测试与实时验收
python3 -B -m unittest discover -s tests -q      # 303 tests
python3 -B scripts/export_acceptance.py           # 临时库生成 docs/ACCEPTANCE.md
```

## 2. 11 个评审 flags

`recheck.py --check` 在固定 `f89bda4` 输入与当前工作区上均返回退出码 0，`flags == []`。修复前固定基线触发 11 项；负对照现在返回 `fail` 而不是 `pass`。

| 评审信号 | 修复前现象 | 修复内容 | 回归测试 |
|---|---|---|---|
| `PY_BOOL` | `True and False and True` 得 True；`0 or 9 or 4` 得 4，且标已证 | `engine` 按 Python 求值顺序遍历全部 `and/or`，短路时返回实际操作数，不再只看首尾；未知真值保留剩余操作数表达式，不折叠常量 | `tests/test_review_fixes.py` 穷举三操作数及数值操作数；`test_codeatlas` 原样例 |
| `PY_BINDING` | 局部 `max(x,y)=x-y` 被内置纯函数遮蔽，`max(2,5)` 得 5 已证 | 名字先解析局部定义与显式导入；仅真正未绑定的内建才走纯函数规则；导入函数同样参与遮蔽与内联 | 同文件与跨文件导入的 `max` 回归，均得 −3 |
| `PY_PREDICATE` | `< 0` 与 `> 0` 都显示成 `compare(x, 0)` | 比较值展示读取元数据中的真实运算符；条件仍保留独立元数据，不把相同展示串当等价证明 | 两个条件的字符串与查询差异断言 |
| `STATE_CALL_BARRIER` | 读取旧值后经未知外部调用写回，仍发布 `closed` 的严格下降 | `State.stale_locs` 在未知调用后标记字段旧值；显式重读清除标记。存在未解写入时 F02 结论降为 `partial`、`comparison_basis=captured_read`，只断言相对**读取时捕获值**成立，未知项说明不能断言相对写回前当前值下降 | 合成 `Tank.charge`：屏障存在时无 closed/空 unknowns 的 strict claim、无 strict_decrease 标签；无屏障的 F02 保持 closed；builder 仍保留公式与外部效果 |
| `ARM_SHIFT` | `add w0,w0,w0,lsl #1` 被算成 `x*2` 已证并进入两倍族 | 汇编前端新增按 32/64 位宽的值模型、位宽/扩展、ARM64 移位（`lsl/lsr/asr`）与扩展寄存器修饰解析；`x + (x<<1)` 化简为 `x*3`。不支持的修饰/位宽/越界一律 `AsmUnsupported` → unknown + 诊断，不静默丢弃 | `tests/test_asm.py` 新增 8 项（三倍反例、带签名、移位/扩展操作数、32/64 位、unsupported 降级、搜索与等价族） |
| `STALE_MAP` | 源码改成三倍而制品未重编译，仍有 38 条已证映射，含改过的 `twice` | `pipeline` 始终从实际文件重算源/制品摘要，并与 manifest 声明比对；`source_hash_matches && object_hash_matches` 才允许签名输入、源码映射与 `MAPS_TO`。失配时给出 `asm-source-hash-mismatch`（或 `asm-object-hash-mismatch`）诊断，构建不绑定源码但保留独立汇编分析 | 临时副本把 `dispatch.c` 改为三倍：`MAPS_TO=0`、4 个构建 `source_verified=false`、源码 `twice=(x*3)`、汇编仍独立得 `(arg0*2)`；未改清单时正常保留映射 |
| `ASM_TEXT` | 独立 `.s` 自动输入报未注册格式；显式配置无 listing 时无转移边 | 自动发现把 `.s/.asm` 路由到汇编构建而非源码解析；无地址操作键使用文件/函数/行/指令序号，绝不编造地址；adapter 按被调函数行/调用行与条件匹配无地址 call/transfer/context 操作并发布 `TRANSFERS_TO/CALLS` | 自动发现 `arm64_O2.s` 得 1 构建/9 函数/`TRANSFERS_TO`；显式无 listing `arm64_O0.s` 保留上下文转移与调用边，且所有汇编操作 `address=null` |
| `CROSS_FILE` | 同文件 `pay→fee` 得 `(n*2)` proved，移到另一文件并显式导入后变成 `$r1` conditional | Python 前端保留显式导入；pipeline 解析同包/相对 `from … import …` 顶层函数并以带 `module_path` 的模型挂到导入模块；engine 调用解析/内联与 builder `CALLS` 目标跨文件；分析缓存键包含导入模型和依赖摘要 | 跨文件 `pay` 与同文件 `pay` 的 normal_return claim 集合相等；相对导入；改写依赖后增量缓存使 `pay` 重算为 `n*3` |
| `REAL_CALL_GRAPH` | 自分析 20 个文件仅 461 顶层函数全 unknown、零调用边、调用位置查询 0/42 | 新增 `python_structure.py`（只读 AST）：全部顶层/方法/嵌套/异步定义、全部调用点、导入解析、保守候选解析；builder 登记 `structural_only` 函数实体（status 仍为 unknown），为语义未覆盖的位置补语法调用操作与候选 `CALLS`/`MAY_CALL`（`verified=false`）。搜索调用点意图与原文调用位置可检索这些语法候选 | `tests/test_python_structure.py` 23 项；`test_review_fixes.py` 方法/嵌套调用图和“哪里调用了 helper”；下节实测 |
| `T16_FALSE_PASS` | 传播函数抛异常被 `except: pass` 吞掉，验收仍 pass | `_t16` 不再吞异常；传播失败返回 fail。核对真实目标字段实体、操作集合、标签归属、单独立根与去重后的批注根 | `tests/test_acceptance_review.py` 10 项：抛错/空传播/异根→非 pass；真实快照 T16 pass |
| `T19_FALSE_PASS` | 替身返回不存在的第 9999 行、虚假 entity 仍 pass | `_t19` 要求位置路径存在、行号在文件行数内、引用的 entity/operation/claim 真实存在；精确题落在真实 `twice` 定义/返回行且原文含 `* 2`；行为题动态核对 proved 两倍集合；调用题要求真实 call op 且指向 `twice` | 负对照 9999 行/未知 entity/title-only/非 twice 调用/混入坏记录→fail；真实快照 T19 pass |

另外修复了搜索解析器的两个相邻缺陷：查询 `哪里调用了 analyze_entry` 会把标识符后缀 `entry` 误读成 `entry=analyze_` 过滤（现在按标识符边界解析，45/45 任务命中）；纯标识符精确查询会把真实调用行压在无关字符串/注释行之后（现在对命中 `callee_name/callee_expr/target` 的调用行给适度排序，仍保持函数定义优先，如 `apply`）。

## 3. 独立复测指标（固定 `f89bda4` 被测输入）

`--inputs` 指向 `git archive f89bda4` 解出的只读副本，因此题目、调用位置真值与评审原始 `results.json` 对齐：**42 个唯一顶层函数、195 个调用位置**。

| 渠道 | 修复前（评审 `results.json`） | 修复后（当前分析器，固定输入） |
|---|---|---|
| 正则：首条正确 / 前五命中 / 前五找回目标行 | 16/42、42/42、97/195 | 16/42、42/42、97/195（基线，不变） |
| CodeAtlas 直接输入符号：首条 / 前五 / 找回 | 0/42、40/42、74/195 | 0/42、**42/42**、**92/195** |
| CodeAtlas “哪里调用了 X”：首条 / 前五 / 找回 | 0/42、0/42、0/195 | **42/42**、**42/42**、**101/195** |

- 第一项首条/前五计数是“首条正确题数/前五有正确位置题数”，最后一项是前五总共找回的目标行数；本题只检验某个拼写出现在调用表达式中，**不**表示动态绑定已被证明。
- 固定输入下的自分析覆盖：`codeatlas` 的 20 个文件、809 个函数定义均被登记为实体（语义状态仍是 809 unknown；没有虚报 modeled），关系含 **3658 `CALLS` + 36 `MAY_CALL`** 语法候选边（修复前 `CALLS=0`、`MAY_CALL=0`、函数 461 个）。候选边 `certainty=candidate`、qualifiers 标明 `verified=false` 与 binding basis；结构层不声称已证明动态目标。
- 当前工作区因为新增模块/测试而由脚本重新生成 **45 个任务、201 个调用位置**：正则 18/45、45/45、101；符号 0/45、45/45、96；调用意图 45/45、45/45、105。与上一行固定基线不可混为同一张表，故分开列出。
- 产品内置验收仍是 **25 通过 / 1 部分 / 0 未通过**；唯一 partial 仍是 T10。负对照 `t16_propagation_error` 与 `t19_nonexistent_line` 均为 `fail`（不再假通过）。
- 自动化测试 **244 → 303 项**全部通过；新增 `test_python_structure.py`（23）、`test_acceptance_review.py`（10）、`test_review_fixes.py`（18），`test_asm.py` 由 39 增至 47。后端与构建统计可在当前机器复跑。

## 4. 还没有解决或不声称解决的问题

1. **语义建模覆盖没有变成“通用”**：自分析快照 809 个函数仍全部是 `unknown`，新增的是**语法结构图与候选调用关系**，不是对任意 Python 的语义建模。方法/嵌套函数只作结构节点，未做返回值、类型、别名或副作用推导。
2. **元数/类型注解仍影响数学判定**：评审的 18 函数对照里，去掉类型注解的 9 个真正两倍函数仍不会被证明（弃答而非误报）；尚无“若参数为内置整数则成立”的可选假设模式或语法候选数学榜。带注解组仍为 9/9、0 误报。
3. **T10、T11 尚未完成评审建议的扩展**：寄存器/栈槽版本仍只在求值内部维护，未发布为独立图节点；T11 仍只按 `owner+field` 身份与跨属主分离验收，未增加重叠字节/生命周期/未知布局的实证用例。
4. **跨文件只覆盖显式 `from … import …` 顶层函数/别名（含相对导入）**：不处理 `import pkg; pkg.fn()` 的语义内联、属性/实例方法解析、星号导入、重导出、可变全局、类继承/动态分派、条件导入。调用图对属性调用只给基于名称/模块别名或全局唯一名的候选，且未证绑定。
5. **数学/引擎边界仍是有意义的一部分**：循环、异常处理、通用递归（仅有限保护）、别名/完整堆模型、浮点/位运算/未定义行为等仍未建模。未知外部调用出现在写入链中时，本修复选择降级为 `partial` 并给出缺口，不是证明其无干扰。
6. **汇编输入的通用性**：已覆盖移位/扩展寄存器等样本相关子集，仍有 `ror`、寄存器变量移位、预/后变址、SIMD/FP、原子、复杂内存等显式降级；独立无 listing 文本没有地址，只按文件/函数/行/序号定位，不能提供真实地址或反汇编交叉验证。本修复不等于任意编译器的通用反汇编器。
7. **验收仍不是完整正确性证明**：T16/T19 的负对照已通过，但本轮只针对评审展示的替身故障加固；其余 24 项没有逐一做同类变异测试，验收结果也不能替代独立盲测。
8. **真实效果没有测量**：未运行任何真实 LLM、没有真人理解时间或 token 成本对照。`docs/review/evaluation.md` 的六组试验/目标仍是待做实验；本轮没有任何“降低 25% 时间/30% 成本”的结论。
9. **性能**：当前 21 个源文件的构建约 3 秒，独立复测一次约 26 秒；未对大型仓库做规模/内存基准，结构调用图会随调用点数线性增长。

## 5. v0.3 第一批实施（vg-1 值/状态版本；接续 534002f）

> 上一节第 1–4 节保留为 534002f 的评审修复记录；以下为本轮按 `工程框架/11-评审回归与交付顺序.md` 第 2 步与第 1 步接口兼容要求继续实施的结果。`工程框架/` 的 v0.3 设计文档由另一侧补充，作为设计规范提交；`docs/review/` 仍为本地评审材料，不随仓库上传。

- **新增可选扩展 `value_versions`（schema `vg-1`）**：快照新增 `storage_location`、`value_version`、`state_version` 实体，以及 `DEFINES / USES / FLOWS_TO / READS / WRITES / VERSION_OF / CONTENT / STATE_IN / STATE_OUT` 关系；`snapshot.value_versions` 声明 `recorded` / `not_recorded`、计数与按构建/函数明细。旧快照或纯 Python 快照缺少该块时查询返回“未记录”，不当作零访问；快照协议仍为 v1，新增字段为可选扩展。
- **实现范围**：入口函数自身的寄存器与私有定长栈槽；每次寄存器/栈槽写入、内存装入结果、调用结果产生独立值版本与状态版本；寄存器/栈槽写入与读取逐次连接；`movk` 保留高位（来源为原值版本）、`mov w`/x86 32 位写清零高位（来源 `zero`）、未初始化高位保持 `unknown`；`FLOWS_TO` 记录数据来源；`STATE_IN/STATE_OUT/CONTENT/VERSION_OF` 记录状态版本链。
- **查询与验收**：`valuegraph.py` 提供 `trace_value` / `trace_location` / `function_value_graph`；`search_snapshot` 新识别“逻辑摘要 / 原始访问 / 值版本 / 使用了 vN / 来源 / 下游”问法。核心矩阵 **T10 已通过**（26 通过 / 0 部分 / 0 未通过）；v0.3 扩展新增 `acceptance_v03.py`，**T27、T28 通过**，T29–T40 明确 `not_run`（**2 通过 / 0 部分 / 0 失败 / 12 未运行**，不计入 26 项，不计作通过）。`/api/acceptance` 以独立 `extended` 字段返回。
- **测试**：新增 `tests/test_value_versions.py` 7 项；自动化测试 **303 → 310 项**，全部通过。原始 11 项 independent `recheck.py --check` 在固定 `f89bda4` 输入上仍为 `flags=[]`。快照示例 JSON 约 6.6 MB、构建约 0.2 秒；完整测试约 43 秒；本轮未做大型工程性能优化。
- **仍未完成（详见 `docs/ACCEPTANCE.md` 的扩展矩阵）**：T29–T34（对象/别名/重叠字节/生命周期/合流/并发与事件）、T35–T37（跨语言共同主题、显式整数假设、改写同义集）、T38–T39（新版本与命名传播/调度联动）、T40（真人/真实模型成本试验）均未实施或未实测；vg-1 仅限入口函数符号路径，不含内联被调函数的跨调用版本、任意指针/堆、循环合流与入口出口净变化。本轮通过只关闭 T10 与 T27/T28，不代表 v0.3 全目标完成。

## 6. v0.3 后续：多直接上层与路径上下文（ca-ownership-1）

设计规范后续补充了「实体身份唯一、归属关系可有多个；上下层相对视图/路径；语义传播按路径区分；严层级为 DAG、调用图允许成环」。本轮已落地并测试：

- 新增 `codeatlas/ownership.py` 与 `examples/ownership/` 共享组件样例（`network/request.py` 的 `request` 同时属于登录、同步两个直接上层，客户端为共同上层）；`codeatlas.config.json` 导入 `login.json`、`sync.json` 两个清单，导入顺序交换不改变实体、关系 ID 或上下文结果。
- 每条归属是独立 `CONTAINS` 关系（`containment_kind=logical_group`、`view_id`、`category`、`supports`、证据）；实体无单值 `parent_id`，直接上层按上层实体去重；归属边不新增操作/调用点。`request` 只有一个函数实体，两条功能路径 `客户端 → 登录 → request`、`客户端 → 同步 → request` 共享该实体。
- 路径上下文 `ownership.context_view`：共同证据 `ev:shared-contract` 跨两条路径只计一次（`count=2, shared=true`，仅进 `summary.shared_evidence` 一次）；登录专属说明只在登录路径出现，不进入同步路径或全局摘要；共享说明进入所有路径及摘要。撤销登录归属（移除清单成员或查询排除关系 ID）后，同步路径、共同证据、定义与调用边保留，仅登录专属说明失效。
- 层级环：只检查严格逻辑分组边；成环候选保留为 `CONTAINS certainty=conflict` + `ownership.conflicts` + `ownership-hierarchy-cycle` 诊断，不进入有效上层/路径；`CALLS/MAY_CALL/REFERS_TO` 包括递归调用不参与该检查。归属清单缺失/成员无法解析时报告诊断，不按名称猜测。
- 检索：`ownership` 意图支持“request 属于哪些直接上层？”（2 条去重上层）、“从客户端到 request 有几条功能路径？”（2 条路径、同一实体）、“request 的用途说明/功能上下文”（逐路径说明与证据）、“同步有哪些成员”、“登录的直接上层是谁”。旧快照或无归属清单快照返回“未记录”，不等同于没有上层。
- 验收：`/api/acceptance` 与 `docs/ACCEPTANCE.md` 新增独立 T01 补充 `T01-M1..M5`，**4 通过 / 1 部分 / 0 失败**（`T01-M2` 部分通过：图/查询层可独立保留并定位两条路径，但 Web 树形导航的持久化展开/折叠、面包屑和多路径高亮尚未接入前端）。核心 T01–T26 保持 26/0/0，T27–T40 扩展保持 2 通过 / 12 未运行；自动化测试 **310 → 325 项**全部通过（新增 `tests/test_ownership.py` 9 项）。
- 仍未完成：归属编辑/撤销的 API/界面与持久化审计流、Web 树导航状态、从目录/调用自动推断职责（设计上明确不从同名/唯一父猜）、以及 `工程框架/10`、T29–T40 的其余状态/内存/评测目标。

## 7. vg-1 独立复测后的修复（本地 `docs/review/vg1-6e74377/`，不上传）

另一侧对 `6e74377` 的 vg-1 做了独立手算/汇编语法复测（24 项测试 + 4 项 clang 汇编语法对照）。修复前多项失败，现已全部通过：`vg_review.py --check` 退出码 0（24/24 通过），`assembly_syntax` 4/4 pass。未修改评审脚本或结果文件；完整命令为 `python3 -B docs/review/vg1-6e74377/vg_review.py --check`（材料仍为本地未提交）。

- **窄位宽访存**：`strb/strh/ldrb/ldrh` 按访问宽度截断/零扩展；32 位宽度网格 27/27 与手算一致；`ldrb` 后的 `w0+w0` 不再被证明为无条件 `2*x`，而是 `((x & 255) * 2)`。
- **x86 部分写入**：`movb $86,%al` 在 `movl $4660,%eax` 后产生完整 EAX=`4694`（再 `addl $1` = 4695）；未初始化寄存器的 `movb $7,%al; addl $1,%eax` 保持 unknown，不再假定高位为零。新增冻结值 `Partial(low, known_bits, width, reason)`：窄读仍精确（保留条件 `flag/!flag`），宽读为 unknown。`movk w0` 的 W 写现在把 `[32,64)` 标为 `zero`。
- **栈槽与调用来源**：内存读取队列按实际装入值匹配写入目标，`ldp x0,x1` 两输出分别来自 11/22；x86 `popq %rbp` 的 rsp 更新来自旧 rsp 版本，rbp 来自 `stack:-8:8` 保存内容，不再互相错配。
- **x86 有符号栈偏移**：负位移不再先经无符号 `_const` 归一化；`-4(%rsp)`/`-12(%rbp)` 得到 S-4/S-12（例如 12(%rsp) 在 sub 后仍读回 11），不产生 2^64 回绕地址。
- **查询与歧义**：`trace_value` 遇到多个同 token 候选（无构建/函数限定）返回 `status:"ambiguous"` 与候选列表，不静默取第一个；`trace_value` 对 `state_version` 按 `STATE_OUT` 返回定义写操作、按 `STATE_IN` 返回消费读取；“状态版本 s4 的来源”只返回操作行 153，不回传 154/155。
- **验收变异**：T10 增加 `VERSION_OF`/`CONTENT` 关系族要求；T27 增加逐项关系族（STATE_IN 154/155、STATE_OUT 153、CONTENT、VERSION_OF、DEFINES 154/155、FLOWS_TO、USES 156 两槽）；T28 增加 FLOWS_TO/CONTENT/DEFINES 关系族。删除任一关系族（评审的变异对照）现在均失败。`T28_ASM` 改为可汇编的 `movz w0,#0x5678; movk w0,#0x1234,lsl #16`；clang 汇编语法 4/4 通过。
- **未使用重读保留历史基准**：`State.unknown_epoch` 按路径递增并由字段读取记录捕获 epoch；F02 从 `max(0, left-d)` 取实际比较的 `left` 作为基准，而非堆中“最新读取”。未使用重读后，旧值比较仍是 `partial + captured_read`；改用重读值比较才是 `closed + pre_store_value`。
- 新增 `tests/test_vg_review_fixes.py` 6 项，自动化测试 **319 → 325 项**全部通过；原有 26 项验收保持 26/0/0，扩展 T27/T28 与 T01-M 结果不变。仍未解决的是原评审材料中标注的设计性/下游问题（真实效果评测、更多语言/内存/并发范围等），不是本轮已清零的数值/来源缺陷。

## 8. 审计后续：T32 比较基准（captured_read / pre_write / entry_exit）

阅读独立审计 `docs/review/vg1-6e74377/README.md` 与 `plan.md` 后，按建议顺序在 `873d397`（已完成多上层和 vg-1 数值/来源/定位修复，独立 vg_review 24/24）基础上完成 T32 的第一批范围。

- **审计报告中的 P0/P1 现状**：新增 `tests/test_vg_review_fixes.py` 后，`vg_review.py --check` 在当前工作区为 24/24 通过 + 汇编语法 4/4；窄位宽、部分写入、LDP/pop 来源、栈偏移、状态来源/消费、token 歧义、T10/T27/T28 变异检测和未使用重读历史基准均已修复并保留回归（详见第 7 节）。审计方对 `6e74377` 的原始结果不回写，仍留在本地 `docs/review/`。
- **T32 范围落地**：`engine.Session.field_events` 按序记录字段读/写/未知调用；`temporal_bases` 元数据申明 `captured_read`、`pre_store_value`（设计别名 `pre_write`）、`entry_exit`。新增 `codeatlas/temporal.py`，`claims_by_basis` / `pre_write_claims` / `entry_exit_claims` / `canonical_basis` 接受设计别名并提供兼容读取；旧无 basis 的 F02 写向 claim 只推断为 `pre_store_value`。
- **三基准分离与见证**：历史 `captured_read`（有未知回调时 `partial`）、写回前 `pre_store_value`（无干扰或重读新值实际参与计算且之后无干扰时 `closed`）、入口出口 `entry_exit` 分别发布。受控 `Tank.charge`：入口 10、回调可改为 1、d=2、写 8——历史/入口出口均下降 2，但相对写回前 1→8 上升 7；captured 模式不发布 `pre_store_value` 严格下降。
- **入口出口限制**：当前仅支持单一已知字段、普通整数、单一路径正常返回；要求无分支/异常、首事件为入口读、末次字段写为该 F02 写、写后无未知调用。额外写、入口先写、分支、写后未知调用不发布 `entry_exit` 结论（负对照）；结论用独立谓词 `entry_exit_strict_decrease` / `entry_exit_non_increasing`，不混入默认 `strict_decrease`/“谁降低了字段”的 pre-write 结论。
- **未使用重读历史**：读取 `current = t.fuel` 但公式仍用旧 `old` 时保留 `captured_read` 结论与原 `old_expr`；测试同时验证旧表达式不变，而 `fresh` 改用 `current` 时 `old_expr` 含新版本号并得到 `closed/pre_store_value`。
- **验收与测试**：T32 移出占位并加入扩展矩阵，当前 **3 通过（T27/T28/T32）/ 0 部分 / 0 失败 / 11 未运行**；核心 T01–T26 保持 26/0/0；T01-M 保持 4/1/0。新增 `tests/test_t32.py` 4 项，自动化测试 **325 → 329 项**全部通过；分析版本 `ca-2026.12.5`。文档/契约更新；`docs/review/` 仍为本地未提交材料。
- **仍未完成（按审计计划）**：T29–T31（对象/别名/字节重叠/生命周期与布局，之后把 T32 扩展到可能别名场景）、T33–T34（合流/循环/事件）、T35–T37（跨语言共同阅读与显式假设）、T38–T39（传播与调度联动）、T40（真人/真实模型成本试验）、T32 的多字段/分支/循环/写后干扰扩展，以及工作台最小值阅读路径的界面实现。

## 9. 873d397 多归属与值图第二轮审计修复（Web 多路径 + T01-M2 实机通过）

独立审计材料 `docs/review/ownership-873d397/`（本地、未提交）对 `873d397` 的 30 组检查修复前为 9 通过 / 21 未达预期。本轮在不修改任何评审材料的前提下修复并复核：**`review.py --check` 30/30 通过**；旧 `vg_review.py --check` 仍为 24/24 + 汇编语法 4/4；原自动化测试从 329 增至 **346 项全部通过**（新增 `tests/test_ownership_audit.py` 17 项）；核心 26/0/0；扩展 T27/T28/T32 通过，T29–T31/T33–T40 仍 `not_run`；T01-M 从 4 通过/1 部分变为 **5 通过/0 部分/0 失败**。分析版本 `ca-2026.12.6`。

- **视图/说明隔离、证据与编号**：无 `view_id` 时路径逐个携带 view 并只接收同视图说明；共享说明仅在同视图内生效；同视图多路径证据（`view_shared`）、跨视图共享证据（`cross_view_shared`）分列。未指定说明 ID 时生成 `auto:<manifest>:note:<n>` 唯一键；显式同号但目标/作用域/文本冲突时记 `ownership-note-id-conflict`，隔离说明和证据。成员引用先解析成实体再合并，同一归属的等价 ID/`path+symbol` 形式保留 2 份 supports 与全部证据。
- **统一判环**：`parent` 与 group-target `memberships` 混用也能查出环（`CYCLE_BY_MEMBER` 现为 1 条有效边 + 1 冲突）；调用和递归关系不参与且保持原端点/强度。
- **查询限定与路径**：明确但无法解析的起点不再回退全图，返回解析失败；同名多 request 返回歧义候选，不取首个作 proved；129 个上层时摘要返回 129/完整；先按显式 `from_id` 限定起点再数量/深度限制（第 129 个上层与 33 层链一步可达均可查）；共享后缀在同起点下按有序关系去重并附两条 `upstream_paths`；`path_key = v:<view>|e:<ordered relation ids>`，仅改显示名不变；`summary` 带 `complete/truncated/limit/max_depth/truncation_reason/continuation`。
- **x86 物理宽度部分写**：`AL/AH/AX` 在 64 位物理寄存器上合并，不再清除已知高 32 位；18 个 `HIGH_*` 组合全部从 0 变 1（6 个 skip 保持 1），EAX 32 位写仍正确清零高位；未初始化高位仍为 unknown。
- **内存状态 CONTENT**：`addl $3,-4(%rsp)`（立即数或寄存器加数）的状态内容由旧 12 变为实际计算值 15，并保留旧内容和加数来源；`strb`/`movb %al` 写 257 的低字节后内容为 8 位值 1，来源链指回 257 的源值；读取、CONTENT 边、来源位段与结果一致。LDP/pop/路径来源与 vg-1 关系族回归保持通过。
- **T01-M4/M5 真调用与 UI**：T01-M 验收固定输入加入 `go→request` 与 `recur→recur`；M4 仅移除 login-request 归属边（说明原文保留，生效说明按有效路径重算；计数保留 3 条 context_note），CALLS/递归端点数与强度前后一致；M5 同一输入叠加功能分组环，冲突被隔离而递归仍保留。新增故意破坏的负对照（跨视图说明不泄漏、同名绑定不静默选择、删除调用边后调用签名比较失败、错误 CONTENT 状态被检测）。
- **Web 多路径导航（T01-M2 通过）**：新增 `/api/ownership`、`web/src/components/OwnershipNavigator.tsx`、`web/src/lib/ownershipNav.ts`；Explorer 中每条路径独立展开/折叠、面包屑切换、选中路径/节点高亮；状态按 `{snapshot_id, source_hash, member_id, view_id, selection:{path_key,edge_ids,node_id}, expanded}` 写 localStorage，并在加载时按当前 `edge_ids` 校验。**Safari 实际复核**：分别展开登录/同步两条路径并保留各自说明、切换同步路径与“同步”面包屑、刷新后展开/选中恢复、将客户端显示名改“终端”重建后按关系编号跨快照恢复（breadcrumb 显示终端、选择仍为同步）、删登录归属后仅清理失效登录状态并保留同步选中/展开，恢复清单后重新出现两条路径且原选择保持。`web/dist` 已重建并包含新资源。
- **仍存在/未做**：T29–T31 的对象/别名/字节重叠/生命周期、T33–T34 合流/事件、T35–T39 跨语言与传播调度、T40 真实评测均未实现；Web 导航尚不提供拖拽编辑归属/在线写说明；审计方材料 `docs/review/` 保持本地未提交；上述“通过”只针对 30 组定向检查与所列回归，不代表总体错误率或 v0.3 全面完成。

## 10. temporal-5653efe 复审：T32 版本校验、精确证据绑定与别名出口（45/45）

独立复审 `docs/review/temporal-5653efe/`（本地、未提交）针对 `5653efe` 的 45 条断言修复前 18 通过 / 27 未达预期。本轮保留全部原始预期并修复，**`review.py --check` 45/45 通过**；旧 346 项、vg-1 24/24、ownership 30/30 与旧 recheck `flags=[]` 保持通过；原测试 + 新增 `test_temporal_audit.py` 7 项 = **353 项全部通过**。分析版本 `ca-2026.12.7`。

- **字段版本校验（P0）**：普通赋值、复合赋值、别名赋值及内联调用统一使用对象身份（`u=t`、`refill(t)` 与 `t` 共用 `object_id`；写键改为对象身份+字段，显示仍用语法名）；字段事件记录 `read_version/pre_write_version/post_write_version/source_op` 并序列化 `snapshot.field_traces`。F02 仅当公式实际采用的读取版本等于写回前当前版本且无未知调用屏障时才得 `pre_store_value/closed`；显式中途写 1/8/9、复合赋值或别名写导致版本失配时保留 `captured_read/partial`（`intervening_write=true`）与独立 `entry_exit`；入口 10/d=2/终写 8 的写前方向 +7/0/−1 与历史/净变化 −2 区分，不再发布错误的前写严格下降。
- **搜索证据绑定（P0）**：新增 `_claim_exact_for_op` 与 canonical basis 检查：写操作只接收 `subject==operation_id`、entry/path 相容、精确 predicate、`pre_store_value`（兼容 `pre_write` 别名/legacy 无 tag F02）的 strict/noninc/lower 结论；`entry_exit_*` 单独分类绝不进入严格下降/非增/下界集合。字段/函数/行号/谓词子串不再跨操作移植结论；同一行两次写、后写 99/−99、另一函数 refill、写后回调等均按精确绑定返回；`哪里写入 fuel` 中普通后续写不再继承另一写入的零下界或“非增结论”。
- **出口与可能别名（P0）**：`u=t` 与内联 `refill(t)` 共享对象身份，后续写入 99 进入同一字段轨迹，`charge` 返回 8 但字段出口 99 时不再发布 closed `entry_exit`；两个同类型对象形参视为可能别名，写后可能改写出口时仅阻断受影响的净变化结论（保留无关字段与单次写入证明，不降级整个函数）。
- **验收加固**：T32 验收重写为固定 20 种单字段程序（覆盖 clean/hook/unused/fresh/hook_both、显式覆盖 set1/8/9、set1_unused、aug、别名、inline、possible_alias、same_line、other_function 等），逐项核对 claims 的 subject/entry/谓词/覆盖/basis、`field_traces` 的版本与 source_op 绑定、搜索正例/负例/后续写下界，并加入 3 种故意破坏对照：串换两次写入的 subject、把入口出口谓词改挂写前、删除覆盖写依赖与 version mismatch——全部被 T32 验收拒绝。`field_traces` 的 source_op 指向真实读/写 operation；`temporal.py` 别名 API 和领域语义保持兼容。
- **真实 Web 回归**：T01-M2 的已提交 `web/dist` 未改动；在 macOS 上对提交 `06e7e2e` 运行 `python3 -B docs/review/temporal-5653efe/web_check.py HEAD`，独立 WKWebView **8/8 通过**（expand_both、select_sync、collapse_only_login、reload_collapsed、reload_expanded、rename_keep_keys、remove_login、restore_without_stale_state）。`docs/review/` 保留本地未提交。
- **仍未实现**：T29–T31 对象实例/别名分支条件求值、字节范围/字节序/重叠布局、地址复用/多实例/生命期与未知布局；T33–T34 合流/循环/事件；T35–T39 跨语言主题与传播调度；T40 真实评测。当前“别名”只覆盖同一对象身份传播与可能别名的保守阻断，不产生“同址=2 / 分离=1”的条件分支结论，也不建模字节重叠；T29–T31 保持 `not_run`，不以 unknown 降级冒充完成。

## 11. storage-4583e12 复审：跨函数状态、复合赋值顺序、证据身份与字节叠层（45/45；T30 通过、T29 部分）

独立复审 `docs/review/storage-4583e12/`（本地、未提交）针对 `4583e12` 的 45 条断言修复前 **15/45 通过**，T32 验收器 5 种故意破坏仅识别 1 种。本轮修复后：**`review.py --check` 45/45 通过；`validator.py --check` 6 组（完整 + 5 种破坏）全部符合预期；`storage.py` 两架构各 18 个同址/相邻/部分重叠样例全部值与预期一致、2 个真正未初始化保持 unknown；旧 353 项与新增 `test_storage_audit.py` 10 项 = 363 项全部通过；vg-1 24/24、ownership 30/30、temporal 45/45、旧 recheck `flags=[]` 全部保持。分析版本 `ca-2026.12.8`。

- **P0-1 跨函数状态传播**：`_invoke_named` 初始被调 State 时继承调用方 `stale_locs` 与 `unknown_epoch`，正常返回时把返回 State 的 stale 并集与最大 epoch 合并回调用方；heap 仍共享而局部绑定不泄漏。直接回调、一层/两层辅助函数及跨文件 `from helpers import touch` 的未知调用均保留 epoch/屏障；`touch(hook,d)` 后目标写不再发布 closed pre_store，`entry_exit` 与 captured_read 分工恢复。辅助函数先写再首读时，首读 epoch=1 不再发布无条件 entry_exit，但本次基于当前值的 pre_store 成立；辅助函数写后重新读取并使用新值时 pre_store 恢复 closed。unknown 字段事件带 `path` 并精确指向实际 call operation。
- **P0-2 复合赋值执行顺序**：字段 `x.f += rhs` 先解析目标并记录左侧读取（带版本），再求 `rhs`（右侧可写同一字段），之后读取写前当前状态并用捕获的左侧值计算，最后写回。`t.fuel += change(t)`（change 先写 1 返回 2）轨迹为 read(charge,10)→write(change,1)→write(charge,12)，`-=` 为 10→1→8；`read_version=1`、`pre_write_version=2`、`post_write_version` 区分；普通赋值 `t.fuel = change(t)` 保持 write(change,1)→write(charge,2)。
- **P0-3 同名证据身份与字段消歧**：builder 用 `(path, caller, line, col, kind, object-field location)` 关联字段轨迹与操作，unknown→call；不同文件同名同坐标 `charge`/`Tank.fuel` 的证据各自指向本文件，内联 `change` 的 `u:fuel`（自身入口）与 `t:fuel`（调用上下文）分别绑定且可反查。`_resolve_fields` 返回全部同等强度候选（而非静默只留第一个）；跨文件同名 `fuel` 的 `哪里写入` 返回两处，`严格下降` 返回真正有结论的一处；交换文件内容结果保持；同文件多处结果/无冲突字段行为保持。
- **P1 读取结果 vs 存储状态**：新增 `_write_after_read` 只在捕获读取之后存在真实 write（含同 owner/field 的可能别名写）时判覆盖；不再把第二次无写读取当成中间写入。`old=t.fuel; again=t.fuel; t.fuel=max(0,old-d)` 及使用 `again` / 别名重读的版本，pre_store 与 entry_exit 均保留 closed、无 invented `intervening_write`，搜索仍只命中该写。entry_exit 允许末次 F02 使用入口读之后、夹在中间的只有读取（无 write/unknown）的读取；有显式写或未知调用时仍阻断。
- **T30 字节范围**：汇编 State 增加按字节的 `mem_bytes` 叠层（已知字节、写偏移/宽度、所属 content token）；重叠写不再删掉所有旧覆盖信息。精确槽快路径保留；重叠区间按半开字节范围逐字节覆盖并小端重组，偏移4写 32 位 1、偏移5写 32 位 2 后重读偏移4得 **513**（`01 02 00 00`），两架构相同。生成 `memory_reconstruct` 值（`derived_from` 两个写内容版本）及逐字节来源段（p,q,q,q）与合成状态；真正未初始化仍 unknown/“未初始化”；符号写重叠保留“无法按字节完整重组”的未知原因，不猜测。两架构各 18 个样例全部匹配，空程序 unknown 对照保持。
- **T29 部分通过**：对象身份别名（`q=p` 后两次写同一 `p:fuel`）、别名/可能别名覆盖阻断、两次无写读取共享存储状态已实现；尚无两形参可能同址时按互斥条件同时给 2/1、已证分离给 1、以及逐结果反查提供内容的写入，也未将该三组约束接入 T32 三基准。**T31 仍未实现**（地址复用、同分配点同时存活多实例、未知布局与生命周期）；T33–T40 未运行。没有用统一 unknown 掩盖已有能力。
- **验收器加固**：`_t32_case_errors` 现逐事件校验 `source_op` 必须存在、kind/path/函数/行列/location 与真实操作一致、event seq 连续、target 的捕获读取在写入之前、上述 hook 样例必须保留 unknown 事件并指向 call。`validator.py` 的断 target、读指向写、删读、删回调事件、倒序事件 5 种破坏全部被拒（完整样例仍通过）；同时保留新增的 T29/T30 验收（20+ 固定样例与来源段断言）。
- **尚存边界**：T29 的条件别名分支/结果反查、T31 生命周期/实例/未知布局、T33–T34 合流/循环/事件、T35–T39 跨语言主题与传播、T40 真实评测均未完成；T30 只覆盖小端普通非对齐栈访问；T32 仍限同一声明字段、普通整数、单一路径正常返回。本轮通过只说明上述定向检查与回归，不代表 v0.3 全目标完成。

## 12. byte-origin-eae43f99 复审：地址身份、读取投影、字节来源反查与 T31（62/62；validator 8/8）

独立复审 `docs/review/byte-origin-eae43f99/`（本地、未提交）针对 `eae43f99` 的 62 条断言修复前 **38 通过 / 24 未达预期**；T30 校验器对 7 种故意破坏仅拒绝 1 种。本轮修复后：**`review.py --check` 62/62 通过；`validator.py --check` 8/8 符合预期（完整通过，7 种破坏全被拒）**；原 363 项 + 新增 `test_byte_origin_audit.py` 6 项 = **369 项全部通过**；vg-1 24/24、ownership 30/30、temporal 45/45、storage 45/45、storage validator 6/6、`storage.py` 两架构各 18 个值匹配+2 个未初始化对照保持；旧 recheck `flags=[]`。分析版本 `ca-2026.12.9`。

- **P0-1 ARM64 地址身份**：`_effective_addr` 不再把 `Const` 基址转成栈 `Addr`（抛出 `AsmUnsupported` 保持 unknown，保留原操作/原因）；仅 SP 基址 `Addr` 与常量位移合成栈地址。SP 推导的 `stackbase0/1/4` 两架构仍得 2/513/1；`absolute0/1/4` 中 ARM64 不再发布已证 2/513，也不新增 SP 相对写入；x86 继续 unknown；`normal_return` 无错误 `proved` claim，摘要检索不传播错误位置。
- **P0-2 读取不污染存储状态**：`_mem_load` 将字节重叠/部分字节读取改为**只读投影**：不再写入或覆盖 `mem_versions`，宽读七字节未知时已有窄写状态保留，后续窄读 `STATE_IN` 仍指向原写且 `derived_from` 保留。未知宽读本身返回 unknown 并保留一字节已知/七字节未写原因；普通精确槽/覆盖槽快路径保持不变。
- **P1-1 合成来源与反查**：`mem_bytes` 每字节记录 `write_state/content_token/source_byte/store_offset/store_size`；投影/合成状态逐字节段携带 `write_state/source_byte/...`，并按底层覆盖键缓存（连续两次读共用同一 composite 状态，但生成两个独立 `memory_read` 结果）；`trace_value(state composite, direction="up")` 新增 `contributors`，解析到**原始写入操作**与写状态、字节范围，不把读指令当写入。`single` 两个来源与范围 [0,8)/[8,32)；`twice` 无额外 entry；`repeated` 两次写共享内容值仍按不同 `write_state/source_byte` 区分 `[0]` 与 `[0,1,2]`；`symbolic` 混合符号/常量写保留已知字节依赖且不猜测常数。
- **P1-2 Python 读取身份**：`engine._read_field` 统一普通属性读取与复合赋值左侧；每次读取分配独立 `read_seq/read_version` 与事件。`old=t.fuel; hook(d); t.fuel += d` 中第三次读取/写入不再复用旧结果：三次读取独立，hook/可能别名后期望的 `reads[0].read_version != reads[1].read_version`，复合写挂接 post-interference 读取；`hook`、`may_alias`、`same`、`clean` 与普通赋值/`+=` 对照全部通过；左侧先于右侧求值及真实写前状态保持。
- **验收器加固（7 种破坏全拒）**：`_t30_unit5_provenance` 按字节独立计算应有提供者并校验 `write_state`、内容 `source`（与写状态 content 一致）、`source_byte`、`store_size/offset`；段必须连续覆盖 [0,32) 无缺口/无重叠；`derived_from` 与两个写内容一致；每个来源须有到重组值的 `FLOWS_TO`；两个写状态须有真实操作 `STATE_OUT`；合成状态须有读取操作 `STATE_IN`；`trace_value` contributors 的写操作/范围须覆盖正确。改 513→514、交换 p/q 来源、不存在来源编号、段全重叠 [0,8)、删除 FLOWS_TO、删 STATE_IN、删 STATE_OUT 均被拒。
- **T31 通过（合成事件公共模型）与 T29 仍部分**：新增 `codeatlas/storage_model.py`。`LifecycleModel` 用 `allocate/end_lifetime/write/read` 分离语言级初始化字节与物理残留字节：A 在地址 X 写 7、生命周期结束后 B 在 X 首读为 `uninitialized`/无值，仅 `residual_bytes/residual_from` 暴露旧实例/旧字段，不继承业务名或状态证明；B 自行写 9 后来源仅指向 B 写；同分配点同时存活两实例（已知分离地址）各读回 11/22；身份未定只产生条件写入/条件读取分支；未知布局保留 offset/width/候选字段、`business_name=None`，撤销映射与 `replay` 增量重建保持值和候选且不保留未经证实名称。`_t31` 验收 **pass**。`FieldAliasStore` 完成 T29 四行与 T32 对照（同址/已证分离/未定；写前 +7/−2/条件、历史/净、重读+2 的 101/12/条件、先降后他写保留证明与净 +89/−2/条件；实际写提供者逐分支绑定）；但 Python/汇编前端尚未把全部别名证据接入该公共层、快照未发布带别名条件的返回/claim，T29 仍 **partial**。
- **扩展矩阵与边界**：当前 **5 通过（T27/T28/T30/T31/T32）/ 1 部分（T29）/ 0 失败 / 8 未运行（T33–T40）**；T31 通过仅指公共模型合成事件层，真实前端尚未派发生命周期/布局事件；T29 前端桥接、T33–T34 控制流/事件、T35–T39 跨语言主题、T40 真实评测未完成。T30 仍限小端普通非对齐栈访问，ARM64 常量基址在无 SP 具体值证据时保守未建模；未用统一 unknown 掩盖已有能力。

## 13. alias-lifetime-75447b5 复审：联合条件状态、分支证据、选择性重放与 T31 部分（39/39；validator 10/10）

独立复审 `docs/review/alias-lifetime-75447b5/`（本地、未提交）针对 `75447b5` 的 39 项公共模型检查修复前 19 通过 / 20 未达预期；T29/T31 验收器 8 种破坏仅拒 2 种。本轮修复后：**`review.py --check` 39/39 通过；`validator.py --check` 10/10 符合预期（原样 T29/T31 各通过，8 种破坏全部拒绝）；`byte_grid.py --check` 仍通过（80 个混合宽度 T30 场景）**；原 369 项 + 新增 `tests/test_alias_lifetime_audit.py` 10 项 = **379 项全部通过**；既有 vg-1 24/24、ownership 30/30、temporal 45/45、storage 45/45 与验证器、byte-origin 62/62 与验证器、旧 recheck 均保持。分析版本 `ca-2026.12.10`。

- **批次一：条件写入真正进入后续状态**：`LifecycleModel` 改为显式联合分支。`ambiguous_write` 过滤已结束实例，按现有分支×存活目标克隆并真实写入字节，返回目标/值/写前值/条件并记录条件事件；直接读、条件读、确定覆盖、重放都从联合状态求值。C=11、D=22 选写99 后 C/D 可能值 {11,99}/{22,99}；独立未决读 {11,22,99}；同引用重读仅 {99}；确定写 C=55 后仅 {(55,22),(55,99)}；结束生命周期实例不得作为正常写目标。部分初始化读现在保留已写字节 B2 的 `provenance`（byte_offset 1/2，source_byte 0/1）与未写两端 A4 的 `residual_bytes`。`_t31` 第三项改为联合状态、每分支写前值、重放追加写、结束实例过滤与部分来源核对，并标 **partial**（模型层完成，真实前端未派发生命周期/布局事件）。
- **批次二：条件别名与提供者**：`_merge_condition_results` 不再以相同值/provider 擦除分支对象/状态；`read`/`state_of` 对未知别名始终保留 `branches`（q 写99 后两条件各自对象与状态）。缺失字段读构造显式未初始化分支，不抛 KeyError、不留下半条事件；显式/自动操作号经 `_used_ops` 去重；三引用以上显式 `NotImplementedError`，不再用全同/全分离冒充五种划分。四个 `t29_alias_scenarios` 输入独立：`write_q` 指 `write:q=1`；未定 `reread_plus` 真实按分支写回 p（101/12）并重读出口，输入读取提供者与最终写入提供者分开；`reduce_then_other_write.net` 的每个条件与最终读/写提供者对应。两引用 60 项枚举保持全匹配；`_t29` 逐条件核对值、提供者、对象/状态、写前方向、重读来源、最终写回、首写证明并标 partial（前端别名证据未接入）。
- **批次三：重放等价与选择性撤销**：`allocate` 事件保存确定布局与候选布局，`revoke_layout_mapping` 保留候选并记录撤销；`replay` 恢复分配/写/生命周期结束/条件写/撤销，并登记读等全部事件的操作编号。撤销 C 后 C 仅保留燃料候选（名称撤销）、D 仍为已证 fuel、U 保留 hp/fuel 候选；JSON 往返重放后视图与数值完全一致；重放后自动写 ID 不与旧 ID 冲突，追加操作与直接执行一致。
- **验收器负对照**：`_t29` 逐条件检查（值、提供者、guard/条件映射、净变化来源、中间写存在）可拒绝错值、条件交换、净变化提供者交换、删除中间写；`_t31` 检查条件写分支值/目标/写前值、B 完整值与来源、撤销后映射和重放新操作 ID，可拒绝错值、清空活动实例来源、篡改条件值、忽略撤销。
- **仍未完成（批次四）**：Python/汇编前端尚未把别名、生命周期、布局证据接入公共 `FieldAliasStore`/`LifecycleModel` 并发布到 `build_snapshot → JSON 重开 → 查询 → 反查` 链路；T29 缺省未知别名仍显示符号 `p.fuel` 且未发布带别名条件的结果/claim；T31 真实前端不派发对象生命周期/分配点/布局事件，快照与检索尚无生命周期/布局扩展字段。因此 **T29、T31 均保持 partial**；T33–T40 未运行。现有实现只把模型层验证作为可测内核，不用它冒充前端端到端完成，也未以统一 unknown 掩盖已有能力。

## 14. v0.6 首批交付（B0–B4，基于 4c17952）

按 `工程框架/00-v0.6工程总方案.md` 与 `v0.6开发交接与验收.md` 落地首批能力，详见 [V06_B01_B04.md](V06_B01_B04.md)。分析版本升至 `ca-2026.12.11`；原 379 项测试与全部历史独立审计保持通过，新增 `test_v06_inventory_publish.py`（5）与 `test_v06_query_api.py`（11）后共 **395 项**。

- **B1**：完整输入清单（201 路径全部保留，内容 ID 可共享）、输入分批/续批与中间态不可发布、预处理累计切片恢复一致、发布前引用校验与旧快照 `not_recorded`。
- **B2（部分）**：真实 Python 普通整数字段按别名分支求值并发布 `storage_evidence`（V01–V04/V17；同址/显式分离/未知两支、实际写提供者与写后状态、无初始契约 symbolic）；T29/T31 全量前端（T31 真实生命周期/布局事件）仍未接入，两行仍为 partial；T30 原范围保持通过。
- **B3**：`pipeline.build_snapshot` 在返回前自动执行 `preprocess`（索引、U1–U6 全匹配使用投影、C01–C07 固定检查、包/影响基础/依赖前沿、验证）；零查询构建后禁用求值/预处理/构建入口，首次 `inspect` 仍返回同一材料；U1→U4 源集合失效与反例位置 28；批注与业务候选不改写程序事实。
- **B4**：`query_api` 与 `POST /api/query` 实现严格 `ca-query-1` 的 `describe/lookup/walk/inspect`、Q01–Q06/Q11–Q12/Q14–Q20、`constraint_lost` 锁定保持、`unresolved_id`、权限裁剪与游标作用域绑定；`match/impact/diff` 明示留给 B5。
- **未完成（不计通过）**：B2 的 T31 真实事件与 T29 全量前端；B5（`match/impact/diff`、K0–K2、E01–E08、V13–V14）；B6–B8；新查询页面接入；外部不可变分区文件与大工程资源实测。

## 15. preprocess-a983770 复审修复（B1–B4 可靠性；64/64、21/21）

独立复审 `docs/review/preprocess-a983770/`（本地、未提交）针对 `a983770` 的 64 项功能检查原 27 通过 / 37 未达预期；21 项发布变异检查原 6 通过。本轮修复后：**`review.py --check` 64/64 通过；`validator.py --check` 21/21 符合预期**；新增 `tests/test_preprocess_audit.py` 14 项后自动化测试 **409/409 通过**；原 alias-lifetime/byte-origin/storage/temporal/vg-1/ownership 审计与 recheck 保留；分析版本 `ca-2026.12.12`。

- **返回/状态/提供者/来源一致（B2）**：函数返回只取各别名分支实际返回结果，字段读取不再覆盖 `return 77` 等出口；直接读、额外读、表达式、同值、混合未知入口均按分支结果给条件式/未知表达式；条件出口删除无条件 `proved/closed normal_return` claim，改为条件 claim/guard/assumption。提供写按 path/caller/line/col 绑定（内联 `change` 指向真实 L8 写，a/b 同名函数分别指向各自文件）。未知回调/未知调用位于写与读取之间时撤销当前 provider，保留 `historical_provider`、`coverage=partial` 与 gaps。证据按 `(entry, field)` 拆分；等值不同来源保留各自 provider/state；`states/read_results` 规范登记与根/usage/packet 副本校验拒绝 19 种篡改（缺失块/端点、跨文件提供者、读取当写入、缺失状态/读结果、值篡改、等值来源交换、摘要错误、索引缺反向边、悬空 packet 检查等），失败候选不发布且旧 current 保持。
- **只读查询约束（B4）**：执行器严格校验请求快照=发布快照，HTTP 不存在版本直接 `unresolved_id` 无当前回退；`walk` 的 `READS/in` 按范围和 owner 正确返回读取操作、`out` 返回字段，开放 CALLS 出向不报 closed 并给 gaps/candidates；`guard_ids/entry_id` 等 scope 缺项先拒绝；分页游标绑定权限/快照/规范化 op+args+scope+limit，换查询前缀或权限被拒；`inspect` 支持 limit/cursor 和 parts 投影，definition-only 不再携带 usage/checks/packet/storage_evidence，冷读仍返回已发布的完整 usage/checks/packet 且零重算。
- **自动预处理覆盖、真实批次与多路径（B3/B1）**：移除 120 函数截断，所有函数生成 C01/C03/C05/C07 及函数 packets/usage/impact_base，值/状态/存储实体均生成检查；`workload.py` 实测 1108 函数/1108 有检查与包/6936 条检查（均标 partial 缺口）；`known_chains` 保留 `alpha→via→fetch` 与 `beta→via→fetch`；默认不自动发布唯一性 `only`，通过 `check_requirements` 显式注册并由新增读取反驳；未知调用进入 C03 缺口、C07/impact_base `unknown_frontier`，写操作进入 `write_anchors`；C 前端能力可用/已执行；组装值版本均纳入检查。预处理批处理按主体真实求值（两次 limit=1 不再全量 `derive_checks`），累计前缀 1/2、最终等于全量；`batch_offset` 超界显式 ValueError；配置选中被排除目录输入进入 `selected` 清单。
- **未完成**：T29/T31 全量真实前端（T31 真实生命周期/布局事件）仍 partial；B5 行为 `match/impact/diff`、变更保护 E/K、B6–B8、查询 UI 接线、外部大样本/真实成本实验仍未实现或未运行；`C01–C07` 覆盖保持 `partial` 与缺口，不宣称全范围闭合。

## 16. context-37bbe1d 执行上下文身份修复（56/56、72/72、18/18）

独立复审 `docs/review/context-37bbe1d/` 针对 `37bbe1d` 的 56 项上下文/续批判定原 21 通过、72 项等价改写原 56 精确（16 矛盾）、18 项发布变异原 5 通过。本轮修复后：**`review.py --check` 56/56；`accessors.py --check` 72/72 exact；`validator.py --check` 18/18；`http_probe.py` 4/4 correct（0 模型调用）**；旧 `preprocess-a983770` 64/64 与 21/21 保持；新增 `tests/test_context_audit.py` 8 项后自动化测试 **417/417**；分析版本 `ca-2026.12.13`。

- **第一批（跨函数返回、别名条件、共享状态身份）**：helper 内联 trace 的所有读取归属当前分析入口并绑定真实提供写；`storage_evidence` 分支带入口/条件/上下文；`get/relay` 0–2 层 72 等价改写全部独立 oracle 精确，零矛盾；函数返回与条件 claim 一致。状态/读取登记纳入入口+条件+调用者+事件序号并检测碰撞，`one/two` 调同一 setter 分别 11/22 且独立 state，同写 11 也独立；短名假设歧义拒绝、规范 ID 隔离；跨文件同名类型局部未决带诊断不阻断构建；三对象参数撤销无条件数值证明。未知回调屏障、常量、多字段等上轮能力保持。
- **第二批（统一入口、路径、条件与查询范围）**：`walk` 全边按关系 scope 入口过滤，`reads/in` 与 `inspect` 事件在各入口恰一次；CALLS/out 返回被调函数；`path_edges` 校验视图/连续链拒绝断开；scope 类型严格、guard 过滤与互斥拒绝；写操作反查 `provider_consumers`；汇编 FLOWS_TO 作用域与全局一致；同名入口短名歧义拒绝；HTTP 与库层同口径。
- **第三批（推导感知发布校验）**：发布必须带 storage block；校验真实写操作值/分支/状态/读取副本，协调改全部副本仍被真实操作拒绝；实体结果/claim 值/条件 guard 与 `branch_results` 对齐；packet 主体完整性/防跨主体交换/缺包；impact_base 对照真实调用/写/claim/前沿；owner_by_op、event_refs、known_chains 由真实图与 trace 重算；13 类既有漏检现全部拒绝，正常候选与旧 current 保持。
- **第四批（恢复、失效、路径预算）**：`prep-resume-1` 游标跨进程携带已完成检查；4 函数 16 检查每页 4 项四页完成（4/8/12/16），实际推导合计 16 次、无第五页、末页等于全量；输入变化拒绝旧游标；只读查询不推进。50 调用者路径全保留，超预算显式截断前沿；新增上游/写入使相关 usage 失效，无关函数不误伤。
- **保留/未做**：T29/T31 仍 partial；B5 `match/impact/diff` 与修改影响结论未发布（只准备了一致性基础）；查询前端未接线；C01–C07 覆盖保持 partial 缺口；未做真实 LLM 成本/读者实验/外部大型汇编样本。


## 17. v0.6.2 首批 CA62-00–07（M1 / M6a / M10a / M0）

按 `工程框架/v0.6.2/` 开工单与第 19/20/25/26 章完成首批，分析版本 `ca-2026.12.14`。独立验收：`scripts/v062_acceptance.py` 输出 `pass`（algebra 6320/6320、500×2 变形 0 误证/0 漏证、19/19 断言 shape+资格、12/12 gate probes、旧库隔离通过；其余六表与 core59 显式 `not_run`）。旧参考适配器偏差 561→441，algebra 各 3160/3160；identity 复审 21→48/59（余 11 留 M3/M4/M6b/M7）；旧 gate 33→39/110 仍红；原 417 项与新增 12 项共 429/429 通过；旧 context/preprocess/alias/byte-origin/storage/temporal/vg-1/ownership 独立审计全部保持。详细前后差异、规则卡、资源预算与残余见 [V062_CA62_00_07_DELIVERY.md](V062_CA62_00_07_DELIVERY.md) 与 [v062/CA62_M1_RULES.md](v062/CA62_M1_RULES.md)。不宣称 v0.6.2 正式放行。


## 18. v0.6.2 R1 首批补验（a6aaf44 → 0f3a582）

按 `工程框架/v0.6.2-首批补修与证明依赖图` 第 27/28 章与 `docs/review/first-a6aaf44`：114 项独立复审当前全通过（39 保持、59 修复/加固、16 隔离/短期拦截，逐项见 `docs/v062/r1/逐项复审-修复后.csv`）；576 行证明依赖图经真实内核 576/576 match；自动化 429+5=434/434；identity 48→49/59（L-finite 修复，余 10）；参考 441 偏差保持不变（guards/machine）。新增 `proof_dependency.py`、`proof_finalize.py`、`scripts/v062_proof_graph.py`、`scripts/r1_proof_evidence.py`、`tests/test_r1_proof.py`；`scripts/v062_acceptance.py` 使用外部锚点/独立证书重放/依赖内核+独立 checker。真实 K0–K4 链、六步撤销回放、冲突隔离与 HTTP/SQLite/查询/检索消费已交付；详情、残余（旧 gate 历史脚本接口冲突、CA62-08 未开始、core59 等 not_run）见 [R1_FIRST_REPAIR_DELIVERY.md](v062/R1_FIRST_REPAIR_DELIVERY.md)。


## 19. R1 补修第二轮（48d1240 → c4b5a64）

按 `docs/review/r1-48d1240`：新 50 项由 23 符合/27 不符修至 **50/50**（C 27 项精确、0 弃答/0 错误；B/R/V/E/P 全过）；旧 114 项保持全过，576 依赖图 match，参考 441 与 identity 49/59 保持。源码 AST+operation 数据流重建返回式并强制 callee normal → caller normal → caller factor 的无环前提；局部/别名/双调用撤销可传播，内层无倍率不再 KeyError，上游声明与源码不一致时拒绝提升。调用计数改布尔 if/else 可行正常路径全枚举与见证；只生成实际/登记目标，32 对调用从 1024 判断降至 32（线性图大小）。追加证据严格内容/证书/根/前提重放并持久化合格附件；保存/事务激活/重开统一 deep 校验与 fail-closed 诊断。测试固定 `tests/fixtures/r1` 后干净归档 **440/440（0 error/0 skip）**，WebKit 8/8。仍不宣告 CA62-08/R2 或参考 guards/machine/identity 余项通过；详见 [R1_48D1240_SUPPLEMENT_DELIVERY.md](v062/R1_48D1240_SUPPLEMENT_DELIVERY.md)。


## 20. R1 第二轮复审补修（1ba0cea → 84d26cf）

独立复审 `docs/review/r1-second-1ba0cea`：新 48 项由 7 符合/41 不符修至 **48/48**（C 27 行内存/保存/新进程重开全精确；A 10/10、S 1/1、L 3/3、D 5/5、T 2/2；HTTP direct/fixed/if_else 3/3）。源码/操作回放按有限入口布尔绑定具体执行赋值、翻转、别名、短路与三元选中支；计数规则升 v3、证书 event-count-paths-2，保存/追加/激活接受按路径执行的条件目标事件并完整重放验证。材料实际摘要写入 proof_binding，快速缓存按实际材料/图摘要失效，隔离视图移除证明图/当前判定并保留 legacy_original_*；D-source/result/operation/root 暖冷均无 proved。参数槽位改声明顺序；三类显式目标并集归一入投影基线与重建；无调用函数不再产生 N²（N=4/8/16/32 加旁观：断言 4/8/16/32，字节 159468/311530/617634/1232656）。旧 50、114、576、参考 441、identity 49/59、WebKit 8/8、干净/local 443 均通过。仍不宣告 CA62-08/R2 或未修语义范围；详见 [R1_SECOND_1BA0CEA_REPAIR_DELIVERY.md](v062/R1_SECOND_1BA0CEA_REPAIR_DELIVERY.md)。


## 21. R1 第三轮复审补修与 CA62-08 守卫适配（dedc9e3 → f6df154）

按 `docs/review/r1-dedc9e3`：保留并提交复审者已保存撤销→恢复修复；补齐最后 5 项 R（`R-ternary/R-one/R-local-branch/R-if/R-expression`），新 31 项由原版 21/31、本地修复 26/31 到最终 **31/31**（B 精确 18 程序132/132绑定、cap7 弃答1、观察2；R 10 撤销+恢复全过）。新增 invalidation-only 旧返回依赖（值/选择/覆盖写/丢弃语义）贯穿投影/恢复/反向索引/校验/消费者；schema 升 proof-graph-2/proof-binding-2，旧同名记录隔离不自动重算；独立 `R-unused*`/`R-pure` 保留。CA62-08 守卫适配器 `codeatlas/ca62_guards.py` + `scripts/ca62_guard_adapter.py` 独立判卷 **729/729 相容（真值343）/729/729 蕴含（真值125）/不对称0**，32 项单测；未接线旧搜索，未完成其余 CA62 数学表。干净/local 完整测试 **478/478**，旧48+HTTP3/3、旧50、旧114、576、441、identity49 保持；WebKit 本轮默认检查在最终重建 DOM 等待超时未通过，如实列残余。详见 [R1_DEDC9E3_REPAIR_DELIVERY.md](v062/R1_DEDC9E3_REPAIR_DELIVERY.md)。


## 22. CA62-08 本地五文件合并与 CA62-09 交付（fa49187 → 878bfe7）

先独立提交复审者五文件 `c0df37d`（typed guard identity、`!`/`not` 同操作数、搜索 `_conditions_compatible` 接 `analyze_pair`、HTTP 重复 condition 合取、`test_search_guards.py` + `test_api` 回归）；独立 `ca62-08/review.py --check` 退出0（chains4/lib12/http12/typed18），`formulas.py` 4096 对全部 0 偏差，搜索内部相容 729/729、适配器相容/蕴含 729/729；`参考复测.py` 总偏差由历史 441 降到 **153（仅 machine）**。CA62-09：新增类型化条件/假设 IR、受限解析与整数边界蕴含、路径/assert/跨函数实参代入、assertions_enabled、F02 完整条件与覆盖证据、字段/参数/入口 binding 区分与 entry_exit typed 重绑定、多路径一致才发布否则 withhold+proof_gap；`ca62_09_collector.py` 仅读 inputs09，真实构建→保存→重开→结构化求值，oracle09 **520 行 / 1040 判断全 match、missing0**；证据 validator 拒绝作用域错绑、`-d`→`d`、删分支、入口→参数、翻行值、撤前提6类篡改。分析/规则身份升 `ca-2026.12.15`/`rules-v0.4`，旧快照隔离。干净与本地测试 **495/495**；R1 31/31、48+HTTP3/3、50、114、576、identity49 保持。WebKit 原时限本轮超时（返回4 step9），放宽诊断 8/8、48.63s；不宣告原时限通过。未运行 CA62-10/其余表/真实模型，machine 153 等仍余。


## 23. CA62-09 复审七文件合并与 CA62-10 A–D 交付（85bae76 → 00ed7e3）

先原样提交复审者七文件 `31f3938`（含新增 `tests/test_ca62_09_review.py` 9 项）；复审基线 504/504（首次全测 503/504 仅语法分析 1.610s 超时，孤立三次与同归档复跑均过，保留波动记录）。完成 A：静态调用点/运行事件独立 ID（入口、父事件、callsite、目标、路径出现序号；显示链保留；参数按槽位；递归/预算留原因；快照/证据/采集器反查、换槽拒绝）。B：逐路径 typed prewrite provider（入口/最近直接写常量/参数/简单算术；未知回调/别名/字段依赖 unresolved），采集器逐路径判可行并各自求值，显式 0/-1、分支反写、中间变量、未用读取结果正确；回调/不支持提供者/捕获旧值弃答；原 520 oracle 仍 1040/1040。C：链式比较纯操作数相邻合取、不支持整条 opaque；联合可行性与矛盾前提不用于省略显示条件；`bounds.py` 12544/0；`review.py` 最终退出0（分支8/8、行18/18精确、validator10/10、调用不重复）。D：`abs(-x)→abs(x)`（不化为 x）、本地/已解析导入/未解析导入/未绑定区分、双非保留 bool_as_int、`preflight10` gap 由 unknown 升 proved `(abs(x)-x)`、norm 保留、恒零搜索仅 zero；未绑定局部 unknown 不回退全局。分析/规则 `ca-2026.12.16`/`rules-v0.4`；完整测试 **518/518** 干净/本地；CA62-08/R1/参考153/identity49 保持。余 M3 全批、CA62-11+、machine153、core59、真实模型未做。
