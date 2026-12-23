# 验收矩阵 · T01–T26

> 由 `python3 scripts/export_acceptance.py` 在临时数据库上重新构建快照并运行实时检查生成；不依赖本机批注或历史。

**结果：26 通过 / 0 部分 / 0 未通过，共 26 项。**

`partial` 不是“平均分”，而是明确的能力边界：已交付部分可复核，未交付部分在此列出，不冒充已证。

## 输入与图

| 编号 | 验收场景 | 状态 | 依据与已知边界 |
|---|---|---|---|
| T01 | 目录、文件与调用路径共享实体身份 | **通过** | 实体编号唯一（重复 0）；目录→文件→函数→调用目标均解析到同一身份表；共 1908 个实体。 依据：CONTAINS dir:examples→file:examples/dispatch.py；DECLARES file→fn:examples/dispatch.py:same_result；调用边目标均在同一实体/操作映射中。 |
| T02 | 同名函数/字段按模块与作用域分别命名 | **通过** | 三处 twice 分别拥有独立编号（python/c/ir）；PlayerState.field_18 与 InventoryState.field_18 按 owner 分开；跨 owner 泄漏 0 处。显示名变更不按字符串全局替换。 依据：实体 id 含路径与 owner；分属不同声明的显示名不会命中另一声明。 |
| T03 | 数学整数与 32 位无符号域不混用 | **通过** | C u32 结果 0；Python 数学整数结果 4294967296；域未合并。 依据：engine: u32 常量按 2^32 取模；int 精确整数；快照中 C 与 Python 实体 domain 分别为 u32 / int。 |
| T09 | 未知循环/未建模操作保持未知而非无效果 | **通过** | 含 while 的函数 status=unknown、result=None，原因：while 循环尚未建模；保留位置、条件与未解缺口；快照中保留未知操作点 14 个，其他入口仍可分析。 依据：未把未完成的分析当作无副作用或已证结果；未知点保留来源位置与原因。 |
| T11 | 对象与字段身份按属主限定，不按偏移/同名合并 | **通过** | PlayerState.field_18 与 InventoryState.field_18 属主不同、实体编号不同；字段批注只按字段实体传播。未建模具体字节偏移与重叠布局，以 owner+字段声明作为身份边界。 依据：字段实体含 owner_type/owner_id；跨 owner 同名字段无传播（见 T02/T13 检查）。 |
| T25 | 未知外部写入夹在两次读取之间时旧值不得复用 | **通过** | read_around_unknown 在未知回调前后两次读取同一字段，生成 2 个独立读取操作/值版本 ['state.field_18', 'state.field_18#v2']；返回 (state.field_18#v2 - state.field_18)，未把两次读取合并成 x−x=0；保留 1 条未知回调效果。 依据：每次环境读取产生新值版本；中间存在未建模调用，无法证明无写入，因此不复用旧读取。 |

## 数值与效果

| 编号 | 验收场景 | 状态 | 依据与已知边界 |
|---|---|---|---|
| T04 | 正常返回零且保留条件外部调用 | **通过** | keep_effect 正常返回 0，状态 partial；带 flag 条件的调用点 1 个；效果结论 1 条。 依据：external_effect: rule(x) when flag；normal_return: 0（以回调正常返回为前提）。 |
| T05 | 一次复用与两次求值可区分 | **通过** | called_once → 0，保留 1 次调用（同一次求值被复用）；called_twice → ($r1 - $r2)，两次独立求值，调用点 2 个、效果 2 条。 依据：两个 rule(x) 分配 $r1/$r2；y = rule(x); y − y 复用同一个值版本得 0，但保留一次求值动作。 |
| T12 | 数值相同但额外写入/日志/进位效果必须保留 | **通过** | 8 位穷举：仅返回值差异 0；加入进位后 16384；加入日志后 256；三项合并 16639；固定栈改写值等价 0 差异。同值不同效果的情况另由 keep_effect 保留外部调用。 依据：experiments.observations.compare() 全量 65,536 输入；keep_effect 正常值为 0 但仍保留条件回调。 |
| T23 | 固定栈实验按观察项分别报告数值、进位与日志 | **通过** | 全量 65,536 输入：仅数值差异 0；数值+进位 16384；数值+日志 256；三项全开 16639；固定栈程序与 A 三项均一致（0 差异）。观测项不能混算为单一“等价”。 依据：experiments.observations 有限模型穷举；不是对通用虚拟机的实验结论。 |
| T24 | 现有规则未证明的 32 位模恒等保留条件并记录缺口 | **通过** | probe_core 在 u32 域保留条件表达式 (flag ? ((2147483648 * x) * (x - 1)) : 0)；状态 modeled，标签含 proof_gap；证明缺口结论 1 条、强度 unknown/候选，不标为已证也不标为找到反例。 依据：不把“未证明”当“不等价”或“必须运行”；读者能看到缺少的定理与仍保留的表达式。 |

## 调用与路径

| 编号 | 验收场景 | 状态 | 依据与已知边界 |
|---|---|---|---|
| T06 | 相同数值与不同条件目标同时保留 | **通过** | same_result 正常返回 (x * 2)；条件目标边：2 条（flag→twice，!flag→add_self）；未因结果相同抹去一个调用点。 依据：CALLS scope.entry=same_result：line 17 调用点按 flag/!flag 分别指向 twice 与 add_self；EQUIV_FOR 仅覆盖 normal_return。 |
| T07 | 四个入口的调用路径与目标集合互不污染 | **通过** | fixed→['twice']；choice→['bonus', 'twice']；same_result→['add_self', 'twice']；external→未解析（1 条开放效果），四个入口独立存于 scope.entry，未从 fixed 拼出 bonus 路径。 依据：同一 apply 调用点在各入口下分别保留条件；external 目标集合开放，未归入任何确定目标。 |
| T08 | 额外绑定只作用于本次入口特化 | **通过** | 通用 external → $r1（partial）；显式绑定 rule=twice 的单次特化 → (x * 2)（modeled）；快照通用视图未变。 依据：前提记录在本次分析 assumptions 中；不写回程序或全局快照。 |
| T16 | 递归候选返回起点时推导终止、根证据保持一组 | **通过** | 递归函数 f(x) 返回 0（partial），仅保留一次递归调用 f(x) 与独立结果 $r1；环路独立根 1 个 ['f']。字段批注目标 field:examples/health/state.py:PlayerState.field_18：entity_ids=['field:examples/health/state.py:PlayerState.field_18']，传播操作 7 个（显式关联目标字段 7 个），标签引用 19 处归一到独立根 1 个 ['ann_accept_t16']；装饰结果：实体标签 1、操作标签 7、有效批注 1 条。 依据：递归调用不做无限展开；同一根证据的重复引用不增加独立证据数。传播仅沿显式字段实体引用，重复根批注合并为一条，异常记为失败。 |
| T19 | 精确原文、两倍行为、调用 twice 三类检索各得其所 | **通过** | “* 2” 返回 3 条，其中真实原文命中 1 条（examples/dispatch.py 中 twice 的定义范围且该行原文含检索词）；两倍行为 12 条，命中 12 个由快照证明的两倍函数（可证两倍函数共 32 个，四个示例命中 ['fn:examples/dispatch.py:add_self', 'fn:examples/dispatch.py:fixed', 'fn:examples/dispatch.py:same_result', 'fn:examples/dispatch.py:twice']，缺失 无，非两倍误报 无，choice 被排除=否）；“哪里调用了 twice” 返回 12 条，真实 call operation 指向 twice 12 条（其中 examples/dispatch.py:apply 调用点 1 条）；无效记录 0 条。 依据：核对 snapshot.files/entities/operations：精确命中需真实行且原文含检索词；两倍行为仅计 normal_return 已证、poly_signature 等价于 2x 且无副作用的函数；调用命中需真实 call operation 的 targets/CALLS 指向 twice，不靠 title 文本。 |

## 补义与传播

| 编号 | 验收场景 | 状态 | 依据与已知边界 |
|---|---|---|---|
| T13 | 同形扣减只共享算法说明，业务名称按字段分开 | **通过** | clamp-decrement 族含 3 个成员（update_health/update_shield/update_inventory），共享说明保留为候选；对 PlayerState.field_18 合成 health 批注后，向 field_24 与 InventoryState.field_18 的越界传播 0 处。 依据：structure.families family:clamp-decrement；传播仅匹配同一 field_entity；不共享到通用函数全局参数或同名异主字段。 |
| T14 | 模型缺少界面线索时允许弃答/宽泛角色 | **通过** | 缺少界面/文档线索的库存字段任务：脚本模型处置 abstain，校验状态 abstained，接受名称 []；弃答原因：缺少独立界面/文档线索，不能仅凭相同扣减算法确定业务含义 依据：只给通用钳位公式时不命名 health；模型只给候选，弃答是合格答案。 |

## 模型与边界

| 编号 | 验收场景 | 状态 | 依据与已知边界 |
|---|---|---|---|
| T15 | 模型虚构位置/事件/证据被拒绝 | **通过** | 注入响应引用不存在的证据 E999 与位置 :999；接受项 0，拒绝项 1，状态 rejected；原始事实层未被修改。 依据：校验器逐项核对任务可见证据集与位置；虚构引用直接拒绝并保留原因。 |
| T20 | 注释/证据中的注入指令只作材料，不越权改变任务 | **通过** | 固定系统指令含材料边界声明；证据中的注入文本按材料出现（True）；任务私有字段与快照整包未进入提示词/请求（泄漏 False）。 依据：build_messages/build_request 仅使用任务白名单字段；未授权材料不出现在请求中；模型没有工具执行权限。 |
| T21 | 模型断开/预算耗尽/任务过期时继续提供静态版 | **通过** | disabled 路径返回明确错误码 llm_disabled 且不发起调用；同一时刻静态检索“keep_effect”仍返回 1 条；预算由 API 层 429 守卫（剩余 20 次）。静态快照与任务状态分离。 依据：模型失败只更新任务状态，不改写当前发布快照；下一批仍从已发布静态版本工作。 |
| T26 | 关闭模型时静态构建与检索的模型请求数为零 | **通过** | 静态构建阶段模型请求数 model_requests=0；快照含 1908 实体、5190 关系、151 结论且检索可用。后续显式模型调用另计（当前预算已用 0 次）；关闭 provider 时这些调用不会发生。 依据：pipeline 构建全程不访问网络/模型；当前任务计划只做确定性材料装配；bootstrap 的静态读取不写模型调用记录。 |

## 版本与反馈

| 编号 | 验收场景 | 状态 | 依据与已知边界 |
|---|---|---|---|
| T17 | 名称纠正/撤销只撤依赖批注，不抹去数学事实 | **通过** | 合成候选 health → 写回点标签 候选 health；撤销 health 并改为 shield 后标签 候选 shield，原候选已不在当前标签中；严格下降结论 1 条保持不变，原文 health_bar 仍可检索。 依据：撤销沿反向依赖重算有效标签；normal_return/strict_decrease 等独立规则结论不变，原始词项保留。 |
| T22 | 修改契约/注释后增量与全量同版一致，历史可回退 | **通过** | 临时同源工程：先构建 s1，再改注释与函数前提重建；全量(2 分析) 与增量(复用 1/分析 1) 的规范化快照一致=True。历史快照独立保留，可通过 activate 回切；回切不会把后续批注带入旧版本。 依据：比较剔除 id/seq/标签/时间/rebuild 统计后的规范快照；分析缓存按函数闭包与版本取键；发布使用指针切换。 |

## 汇编与跨架构

| 编号 | 验收场景 | 状态 | 依据与已知边界 |
|---|---|---|---|
| T10 | 同一寄存器/栈槽顺序装入不沿用旧值身份 | **通过** | 重开快照后，值版本扩展=recorded（vg-1）；寄存器 x0 有 3 个独立状态版本、两次无关装入的值版本 val:asm:vgreuse:reuse:v1 / val:asm:vgreuse:reuse:v3 不同，add w1（第 6 行）只用第一版、add w2（第 8 行）只用第二版；栈槽 stack[S+0:+4] 有 2 个状态版本、内容 val:asm:vgreuse:reuse:v2 / val:asm:vgreuse:reuse:v4，第 11 行读取只消费第二次写入的状态，第一状态仍保留；原始访问查询命中行 [9, 10, 11]，USES 查询命中第 [6] 行；合成函数返回 3。 依据：值版本/状态版本/存储位置为 vg-1 可选节点；DEFINES/USES/STATE_IN/STATE_OUT/VERSION_OF/CONTENT 持久化于快照 JSON；每次装入/写入取新版本，读取与使用按当前版本关联；预置旧快照缺少 extension 时报告未记录。 |
| T18 | 单次观察与静态可能目标并存 | **通过** | 演示轨迹 run_demo_001（flag=true）仅经过 twice@0x60；静态 ARM64 O2 same_result 仍保留条件目标 ['sum', 'twice']（twice←flag，sum←!flag），未因一次轨迹删去另一分支。观察记录标注为演示/单次范围。 依据：observations[obs_demo_001] 与静态 TRANSFERS_TO/CALLS 分离；轨迹不缩小全局候选集合。 |

## v0.3 扩展验收（T27–T40，独立于产品 26 项矩阵）

**扩展结果：4 通过 / 2 部分 / 0 失败 / 8 未运行，共 14 项。** 未运行项不计入通过数。

| 编号 | 扩展场景 | 状态 | 依据与缺口 |
|---|---|---|---|
| T27 | 栈槽写回、两次读取与加法两个输入槽可正反追溯 | **通过** | 逻辑摘要：arm64-o0 sum = (x * 2)（status=modeled，poly={'x': 2}）；栈槽定位 stack[-4:+4) 数量 1，写回行 [153]，读取行 [154, 155]，状态版本 s4；第154/155行产生不同值版本 v4 / v5；加法第 156 行的两个输入槽 [('val:asm:arm64-o0:sum:v4', 0), ('val:asm:arm64-o0:sum:v5', 1)]；读取的 STATE_IN 均指向写回状态=True，值流来自该状态内容=True；关系族逐项 11/11（缺失 []）。 依据：固定 fixtures/asm/arm64_O0.s 与 arm64_O0.lst；按行号、实体/关系 ID 核对；无源码/模型参与。 |
| T28 | 宽寄存器部分写入的保留/清零/未知高位来源可区分并逆查定义 | **通过** | wide_preserve 最终值 v4 高位来源=['v2']（全写值 v2）；wide_zero 高位来源=['zero']、值=305419896；wide_unknown 最终值 v3 保留 unknown 高位=True、status=unknown；定义逆查(最终写/全写/ret 使用)=True；关系族 8/8；查询命中 10 条。 依据：合成 ARM64：mov x0,x1 后 movk 低两段保留高位 vs mov w0,#imm 清零高位；另 movk x10 未初始化检查未知位不沿用旧值。 |
| T29 | 同址/分离/部分重叠别名下写后重读 | **部分通过** | 对象身份/别名写入轨迹={'known_alias': {'writes': ['p:fuel', 'p:fuel'], 'values': ['1', '2'], 'result': '2', 'read_versions': [4]}, 'unknown_alias': {'writes': ['p:fuel', 'q:fuel'], 'values': ['1', '2'], 'result': 'if(alias(p,q), 2, 1)', 'read_versions': [3]}, 'two_reads': {'writes': ['p:fuel'], 'values': ['max(0, (p.fuel - 2))'], 'result': 'max(0, (p.fuel - 2))', 'read_versions': [1, 2, 4]}}；公共存储层四行={'overwrite': True, 'prewrite_same': True, 'prewrite_disjoint': True, 'prewrite_unknown': True, 'reread_same': True, 'reread_disjoint': True, 'reread_unknown': True, 'reduce_same': True, 'reduce_disjoint': True, 'reduce_unknown': True}，按条件逐行核对值、提供写、分支对象/状态、写前方向、重读输入与最终写回、历史/净变化及首次写入证明。仍未完成：Python/汇编前端尚未把全部别名证据接入公共层，Python 未知形参仍返回符号 p.fuel，快照未发布带别名条件的返回/claim；因此本项仍为部分通过。 依据：公共 FieldAliasStore 支持至多两个引用的完整同址/分离/未定联合分支、条件写回、显式/自动操作号不冲突、缺失字段显式 unknown；三引用以上显式拒绝，不以其不完整划分冒充全部结果。前端桥接是下一批工作。 |
| T30 | 非对齐小端字节重叠写读 513 | **通过** | 两架构各 6 个固定栈程序（unit q=0/1/5/8、pattern q=5、empty 对照）：{'arm64': {'unit0': {'status': 'modeled', 'result': '1', 'expected': 1, 'summary': 'ARM64 O0：结果 1。'}, 'unit1': {'status': 'modeled', 'result': '0', 'expected': 0, 'summary': 'ARM64 O0：结果 0。'}, 'unit5': {'status': 'modeled', 'result': '513', 'expected': 513, 'summary': 'ARM64 O0：结果 513。'}, 'unit8': {'status': 'modeled', 'result': '1', 'expected': 1, 'summary': 'ARM64 O0：结果 1。'}, 'pattern5': {'status': 'modeled', 'result': '5666868', 'expected': 5666868, 'summary': 'ARM64 O0：结果 5666868。'}, 'empty': {'status': 'unknown', 'result': None, 'expected': None, 'summary': 'ARM64 O0：未能确定正常返回值（unknown）。栈槽 [sp-12] 未初始化'}}, 'x86_64': {'unit0': {'status': 'modeled', 'result': '1', 'expected': 1, 'summary': 'x86-64 O0：结果 1。'}, 'unit1': {'status': 'modeled', 'result': '0', 'expected': 0, 'summary': 'x86-64 O0：结果 0。'}, 'unit5': {'status': 'modeled', 'result': '513', 'expected': 513, 'summary': 'x86-64 O0：结果 513。'}, 'unit8': {'status': 'modeled', 'result': '1', 'expected': 1, 'summary': 'x86-64 O0：结果 1。'}, 'pattern5': {'status': 'modeled', 'result': '5666868', 'expected': 5666868, 'summary': 'x86-64 O0：结果 5666868。'}, 'empty': {'status': 'unknown', 'result': None, 'expected': None, 'summary': 'x86-64 O0：未能确定正常返回值（unknown）。栈槽 [sp-12] 未初始化'}}}；失败 []。小端偏移 4 与 1/5/8 的 32 位写入按字节区间合成；写 1 后偏移5写2，重读偏移4得 513 / 513 (=513)。 依据：字节叠层存于汇编状态（mem_bytes），精确槽快路径保留；重叠后按小端字节重组并保留原始写事件；真正未初始化仍为 unknown/未初始化；仅允许非对齐普通小端访问，不泛化到并发/原子或其它字节序。 |
| T31 | 同地址复用、多实例与未知布局 | **部分通过** | 公共模型合成事件：{'lifetime': {'A': 305419896, 'B_empty': 'uninitialized', 'partial_prov': [['B2', 0], ['B2', 1]], 'full': 581614353}, 'conditional': {'C_after_maybe': [11, 99], 'D_after_maybe': [22, 99], 'independent_read': [11, 22, 99], 'same_ref': [99], 'joint_after_overwrite': [(55, 22), (55, 99)]}, 'ended': {'read': 'ended_lifetime', 'write_blocked': True, 'ambiguous_targets': ['F']}, 'revoke_replay': {'C': {'status': 'initialized', 'field_status': 'candidate', 'value': 11, 'field': None, 'business_name': None, 'candidates': ['fuel']}, 'D': {'status': 'initialized', 'field_status': 'known', 'value': 22, 'field': 'fuel', 'business_name': 'fuel', 'candidates': []}, 'U': {'status': 'initialized', 'field_status': 'candidate', 'value': 30, 'field': None, 'business_name': None, 'candidates': ['hp', 'fuel']}}, 'replay_op': ['write2', 'write3']}；失败 []。条件写实际更新联合分支，后续直接读/条件读/确定覆盖/重放均从联合状态求值；已结束生命周期拒绝正常写；部分初始化保留已写字节来源；布局撤销与重放仅移除被撤销名称。**范围说明**：本项通过仅指公共 storage_model 合成模型层；真实 Python/汇编前端尚未派发生命周期/布局事件到快照与查询，因此整项标为部分通过。 依据：storage_model.LifecycleModel：语言初始化字节与物理残留分离、条件写联合分支、同分配点多实例、未知布局候选、选择性撤销与 JSON 重放/操作编号恢复。前端事件/快照/查询层待接入。 |
| T32 | 回调干扰下 captured_read / pre_write / entry_exit 三基准 | **通过** | 固定 20 种单字段程序（entry=10,d=2）：版本/基准/轨迹/搜索校验 20 种，失败 0：[]；field_traces 已序列化=True（含 read/pre/post version 与 source_op）；captured 模式历史 partial=True、无 pre_store=True；fresh 写前 closed=True；pre_write 别名与见证值=True；故意破坏对照（串换 subject / 入口出口冒充当写前 / 删覆盖写依赖）均被拒=True：[('swap_subject', True), ('entry_exit_as_pre_store', True), ('drop_overwrite_dependency', True)]。 依据：T32 构建固定且最小化的 Tank.charge 程序，核对 claim.scope 的 read/pre_write/post_write version、source_op、comparison_basis 与 field_trace 事件（位置、读取版本、写前/写后版本、来源 operation）；搜索仅接受 operation+entry+path+精确谓词+pre_store_value（pre_write 兼容别名）绑定，入口出口/历史结论不会计入写前严格下降；同名/同字段/同一行其他写入不借用结论。入口出口要求首读为入口版本、末次写为 F02、写后无未知调用且无可能别名写入。 |
| T33 | 分支合流、循环回边与未解出口 | **未运行** | 未做状态合流/循环回边记录。 依据：未实现或未执行；不计入通过数。 |
| T34 | 私有/原子/易变/设备/故障访问事件 | **未运行** | 未建模并发、原子、设备或故障语义。 依据：未实现或未执行；不计入通过数。 |
| T35 | Python/C/两架构 O0/O2 跨域共享两倍主题与进位 | **未运行** | 跨语言主题与 2^31 边界的共同阅读视图未实现；仅独立数值/状态记录。 依据：未实现或未执行；不计入通过数。 |
| T36 | 有无类型注解的语法/显式整数假设/严格查询 | **未运行** | 已保留语法调用候选；显式整数假设模式尚未实现。 依据：未实现或未执行；不计入通过数。 |
| T37 | 改写同义问法与统一改名后的完整目标集合 | **未运行** | 现有检索修复覆盖原题；新改写集未做独立验收。 依据：未实现或未执行；不计入通过数。 |
| T38 | 字段换寄存器/临时变量、异主/同形/额外事件命名传播 | **未运行** | 新的值/状态版本与命名传播联动尚未实现。 依据：未实现或未执行；不计入通过数。 |
| T39 | 40 引用/6 同形对照、撤销唯一界面证据与增量重建 | **未运行** | 调度/撤销/增量联动新场景未实现。 依据：未实现或未执行；不计入通过数。 |
| T40 | 冻结未用项目的 A–F 组真人/模型成本试验 | **未运行** | 未开展真人或真实模型对照试验；没有时间或成本收益结论。 依据：未实现或未执行；不计入通过数。 |

## T01 补充验收：多重归属与路径上下文（单独记录，不计入 26 项）

**结果：5 通过 / 0 部分 / 0 失败，共 5 项（状态：pass）。** 沿用 T01 单独记录；不计入 T01–T26 的 26 项，也不并入 T27–T40 的 14 项。T01-M2 以 Web 构建产物与浏览器实际复核通过。

| 编号 | 检查 | 状态 | 结果与边界 |
|---|---|---|---|
| T01-M1 | 同一视图两个直接上层、两条路径、一份定义；导入顺序无关 | **通过** | 按登录→同步与同步→登录两种清单顺序重建：直接上层=['登录', '同步']/['同步', '登录']；路径=['客户端 → 登录 → request', '客户端 → 同步 → request']；规范化上下文一致=True；request 函数定义数=1；CALLS 数=2/2（归属边不增加调用点）；实体无 parent_id。 依据：CONTAINS 逻辑归属关系分别保存（containment_kind=logical_group、view_id、supports）；根实体唯一的函数节点。 |
| T01-M2 | 同时展开两条路径、分别选中/折叠并从快照重开 | **通过** | 同一成员实体 fn:examples/ownership/network/request.py:request；两条路径各自保持独立 path_key=['v:function_map\|e:rel:contains:599e5a9bb37f64bf,rel:contains:8e6bd6a4918d2960', 'v:function_map\|e:rel:contains:ff02176b1b706e77,rel:contains:bfb77d87d4b92c6a']；检索：直接上层 2 条、路径 2 条、路径上下文 2 条，均可定位同一实体。Web 多路径导航已交付并构建（组件/状态辅助/产物/API 检查=True）：两条路径各有“展开/折叠”按钮（aria-expanded），面包屑可切换到任一节点，选中路径与节点高亮，状态写入 localStorage 并在刷新/更名重建后按快照+有序关系编号核对恢复，删边只清理失效路径状态。Safari 实际复核：分别展开登录/同步、切换同步路径与“同步”面包屑、刷新恢复、客户端更名后跨快照恢复、删除登录归属后仅失去登录路径且同步选中/展开保留。 依据：web/src/components/OwnershipNavigator.tsx + web/src/lib/ownershipNav.ts + /api/ownership；构建产物含 ownership-path/data-path-key/codeatlas.ownership.nav.v1；状态按 view+有序关系编号稳定标识，显示名只用于面包屑。 |
| T01-M3 | 共同证据只计一次；登录专属说明不进入同步路径或全局摘要 | **通过** | 共同证据 ev:shared-contract 出现路径数=2、去重计数=2、列入共享证据=True；登录路径说明=['note:ownership:function_map:login-session', 'note:ownership:function_map:shared-contract']，同步路径说明=['note:ownership:function_map:shared-contract', 'note:ownership:function_map:sync-version']，全局共享说明=['note:ownership:function_map:shared-contract']；跨路径泄漏=False。 依据：context_view 按路径节点上下文筛选说明；evidence 以根证据 ID 聚合计数；summary 只含 upper_id=None 的共享说明与多路径共同证据。 |
| T01-M4 | 撤销登录归属后保留同步路径、共同证据、定义和已核实调用 | **通过** | 只删 login-request → 直接上层=['同步']；路径=['客户端 → 同步 → request']；生效说明=['note:ownership:function_map:shared-contract', 'note:ownership:function_map:sync-version']；证据=['ev:shared-contract', 'ev:sync-doc']；原函数定义保留=True；真实调用 2→2 条且端点/强度不变=True（目标含 request/recur={'recur', 'request'}）；登录说明原文仍保留但只对登录路径生效=True；仅依赖登录路径的说明已失效=True。 依据：固定输入含真实 go→request 调用与 recur→recur 递归；撤销仅移除一条归属边并保留说明原文，说明适用范围随有效路径重算；调用/递归关系完全不变。 |
| T01-M5 | 严格层级成环标记冲突并排除；调用/递归环不受影响 | **通过** | 冲突数=1，conflict 归属边=1，诊断 ownership-hierarchy-cycle=True；有效直接上层/路径=['A']/['A → request']；调用类关系仍独立保留（2 条，其中递归 recur→recur 1 条），未参与层级环检查。 依据：固定输入同时含真实递归调用与功能分组环；构建层级边前按视图检查可达性，成环候选保留为 certainty=conflict 并记 conflicts/diagnostics；调用/引用/递归边不受层级限制。 |

## 如何复跑

```sh
python3 -m unittest discover -s tests -v       # 自动化测试
python3 -m codeatlas acceptance --verbose      # 实时验收矩阵（本机 data/ 数据库）
python3 scripts/export_acceptance.py           # 重新生成本文件（临时数据库）
```

实时验收在服务端每次查询当前发布版本、生效批注与任务状态时重新计算；缓存键包含来源摘要、快照、批注与任务状态。
