# 验收矩阵 · T01–T26

> 由 `python3 scripts/export_acceptance.py` 在临时数据库上重新构建快照并运行实时检查生成；不依赖本机批注或历史。

**结果：25 通过 / 1 部分 / 0 未通过，共 26 项。**

`partial` 不是“平均分”，而是明确的能力边界：已交付部分可复核，未交付部分在此列出，不冒充已证。

## 输入与图

| 编号 | 验收场景 | 状态 | 依据与已知边界 |
|---|---|---|---|
| T01 | 目录、文件与调用路径共享实体身份 | **通过** | 实体编号唯一（重复 0）；目录→文件→函数→调用目标均解析到同一身份表；共 109 个实体。 依据：CONTAINS dir:examples→file:examples/dispatch.py；DECLARES file→fn:examples/dispatch.py:same_result；调用边目标均在同一实体/操作映射中。 |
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
| T26 | 关闭模型时静态构建与检索的模型请求数为零 | **通过** | 静态构建阶段模型请求数 model_requests=0；快照含 109 实体、276 关系、144 结论且检索可用。后续显式模型调用另计（当前预算已用 0 次）；关闭 provider 时这些调用不会发生。 依据：pipeline 构建全程不访问网络/模型；当前任务计划只做确定性材料装配；bootstrap 的静态读取不写模型调用记录。 |

## 版本与反馈

| 编号 | 验收场景 | 状态 | 依据与已知边界 |
|---|---|---|---|
| T17 | 名称纠正/撤销只撤依赖批注，不抹去数学事实 | **通过** | 合成候选 health → 写回点标签 候选 health；撤销 health 并改为 shield 后标签 候选 shield，原候选已不在当前标签中；严格下降结论 1 条保持不变，原文 health_bar 仍可检索。 依据：撤销沿反向依赖重算有效标签；normal_return/strict_decrease 等独立规则结论不变，原始词项保留。 |
| T22 | 修改契约/注释后增量与全量同版一致，历史可回退 | **通过** | 临时同源工程：先构建 s1，再改注释与函数前提重建；全量(2 分析) 与增量(复用 1/分析 1) 的规范化快照一致=True。历史快照独立保留，可通过 activate 回切；回切不会把后续批注带入旧版本。 依据：比较剔除 id/seq/标签/时间/rebuild 统计后的规范快照；分析缓存按函数闭包与版本取键；发布使用指针切换。 |

## 汇编与跨架构

| 编号 | 验收场景 | 状态 | 依据与已知边界 |
|---|---|---|---|
| T10 | 同一寄存器/栈槽顺序装入不沿用旧值身份 | **部分通过** | 汇编前端在符号求值内部按定义版本跟踪寄存器/栈槽（76 条装入/移动操作可见）；快照层保留每条指令与取值说明，但尚未单独发布寄存器值版本节点及使用点边，无法在图谱中直接验收“两版本、各自使用点”。 依据：四份构建共 38 个汇编函数；每条 operation 含真实地址/指令/值说明；未将同寄存器后续装入与前值合并。 |
| T18 | 单次观察与静态可能目标并存 | **通过** | 演示轨迹 run_demo_001（flag=true）仅经过 twice@0x60；静态 ARM64 O2 same_result 仍保留条件目标 ['sum', 'twice']（twice←flag，sum←!flag），未因一次轨迹删去另一分支。观察记录标注为演示/单次范围。 依据：observations[obs_demo_001] 与静态 TRANSFERS_TO/CALLS 分离；轨迹不缩小全局候选集合。 |

## 如何复跑

```sh
python3 -m unittest discover -s tests -v       # 自动化测试
python3 -m codeatlas acceptance --verbose      # 实时验收矩阵（本机 data/ 数据库）
python3 scripts/export_acceptance.py           # 重新生成本文件（临时数据库）
```

实时验收在服务端每次查询当前发布版本、生效批注与任务状态时重新计算；缓存键包含来源摘要、快照、批注与任务状态。
