# CodeAtlas 技术参考

> **当前版本 `ca-2026.12.19`（v1.0.0）更新摘要**：
> 1. **SQLite 分区关系索引与两遍流式构建**（[SQL_INDEX_V1.md](SQL_INDEX_V1.md)）：新增全局字符串字典、内容+绑定分区复用与按需读取索引（`locate / inspect / trace / compare`），20,001 文件基准库体积 `72.86 MiB`、流式写峰值 `<200 MiB`、独立读进程峰值 `<17 MiB`、P95 查询 `<1 ms`（零整包快照反序列化）。
> 2. **参数化结构骨架、多粒度对比与平行实现发现**：`skeleton.py`、`peer_diff.py` 与 `index_reader.py` 支持 `path::symbol` / `path:line` 定位、单目标少见异类置顶聚类、**双函数与双类/双文件同名方法批量对比（`compare`）**、`context_lines=0..3` 零额外 I/O 守卫微上下文，以及同快照平行实现候选（`peers`）自动发现。
> 3. **C#、JavaScript 与 GDScript 4 跨文件语法前端**：补齐 C# 泛型/空条件/属性/重载、JS 解构/可选链/重导出/回调，以及纯标准库零外部依赖的 **Godot 4 GDScript（`.gd`）前端**（继承链、属性访问器、字典宿主 Lambda 确定性命名、`res://` 跨文件链接），三者均支持 `--mode stream` 两遍流式低内存构建。
> 4. **CLI / AI 统一工具壳与极简三栏 Web 界面彻底解耦**：无状态 CLI（`codeatlas.cli`）内置 `<200 Token` 的 `codeatlas guide` 路由微指南、平行实现动态对比路标与 `codeatlas exec` 统一结构优先工具壳（`codeatlas.ai_tool`）；独立 Web 启动入口（`codeatlas.web_cli` / `codeatlas-web`）采用纯原生 ES 模块单屏三栏布局，直连 `/api/index/*` 与 `/api/query` 按需读取 SQLite。全量自动化测试 **620/620 通过**。

> **历史交付记录（2026-12-27，分析版本 `ca-2026.12.16`、规则 `rules-v0.4`）**：本页历史“首批交付记录/已知边界”中的 441/729、49/59 等冻结基线保留不改写。继 CA62-08/09（`c0df37d`、`878bfe7`、`85bae76`）后，已合并复审本地七文件 `31f3938` 并推进 CA62-10（`00ed7e3`）：干净/本地 **518/518**；独立 `bounds.py` 12544/0、`review.py` 退出 0（分支 8/8、18/18 精确、validator 10/10、调用事件不重复）；A 调用实例 ID、B 逐路径写前 typed provider、C 链式比较均通过；`preflight10.py` gap 由 unknown 升为 proved `(abs(x)-x)`，norm 保留 bool_as_int，恒零搜索仅 zero；oracle09 仍 520/1040 match；CA62-08/R1/参考 153/identity 49 保持。完整 CA62-10/M3、CA62-11+、machine 153、core59、真实模型/外部大样本未完成，**不构成完整放行**。详见 [CA62-10 交付报告](v062/CA62_10_DELIVERY.md) 与 [CA62-08/09 报告](v062/CA62_09_DELIVERY.md)。

[返回首页](../README.md) · [运行示例](../README.md#运行示例) · [界面一览](#界面一览) · [配置与可选模型](#7-配置与可选模型) · [已知限制](#9-已知边界与诚实声明)

这里收录了原首页中的命令、示例、界面截图、实现说明和历次测试记录。命令均从仓库根目录运行。各次测试使用的代码版本和样例不同，具体数字只适用于对应版本。

## v0.6.2 首批交付记录

**CA62-00 至 CA62-07** 先冻结独立验收身份、四谓词证明契约与旧规则读视图，再修复 M1 的局部多项式判等（同绑定/同域、字面量先归一、规范项表证书、具体反例见证、资源预算）。**M2–M5、M6b–M10b 与 B5–B8 尚未完成，不构成正式 v0.6.2 放行**；实际支持域、逐项结果和残余见 [首批交付报告](V062_CA62_00_07_DELIVERY.md) 与 [M1 规则卡](v062/CA62_M1_RULES.md)。历史实现见[架构说明](ARCHITECTURE.md)、[评审修复记录](REVIEW_FIXES.md)和 [docs/ACCEPTANCE.md](ACCEPTANCE.md)（扩展验收仍 T29/T31 部分通过，T33–T40 未运行）。

![CodeAtlas 总览](screenshots/home.png)

**离线可用** · Python 3.9+ / 标准库 + `pycparser` + Tree-sitter · 前端构建产物已提交 · 26 项实时验收 **26 通过 / 0 部分 / 0 未通过** · v0.3 扩展 T27/T28/T30/T32 通过，T29/T31 部分通过（T33–T40 未运行） · T01 多归属补充 **5 通过 / 0 部分 / 0 失败** · 默认模型请求数 **0**

---

## 1. 一分钟上手

CodeAtlas 的命令行工具（`codeatlas`）与本地网页查看器（`codeatlas-web`）完全独立，共用同一份 SQLite 索引库（默认 `<root>/data/codeatlas.sqlite3`），均只需 **Python 3.9+**，无需 Node.js，默认不调用任何大模型 API：

```bash
# 安装依赖（pycparser + Tree-sitter C#/JS 语法包）
python3 -m pip install -r requirements.txt

# 一、纯命令行构建与无状态 SQLite 查询（不导入 Web 服务、不注入演示数据）
python3 -m codeatlas build .                          # 全量构建（大型 C#/JS 工程可加 --mode stream）
python3 -m codeatlas locate clamp_sub                 # 精确名 / 驼峰与下划线拆词 / 前缀定位
python3 -m codeatlas inspect clamp_sub                # 定义位置、模块×操作分布与直接关联边
python3 -m codeatlas trace field_18 --kind write      # 追踪读写/调用位置（可按 --module / --shape 下钻）
python3 -m codeatlas compare update_health update_shield  # 双函数结构对比（不传第二参数则为少见优先聚类）

# 单文件直接分析（不写数据库）与完整快照行为搜索
python3 -m codeatlas analyze examples/dispatch.py --entry keep_effect
python3 -m codeatlas search "哪里会降低生命值？"

# 二、按需启动极简单屏三栏 Web 界面（文件/符号定位 · 行级标记源码 · 关系/追踪/结构对比/局部图）
python3 -m codeatlas.web_cli --root . --dist web/dist
#   → http://127.0.0.1:8765
```

> `web/dist` 直接采用可读的原生 ES 模块（`workbench.js` / `workbench.css`），修改前端代码直接刷新即可生效，无需安装 Node / Vite 编译工具链。下方 §3 中的多标签页与截图保留为 `v0.6` 阶段历史归档参考，对应后端 API（`/api/search`、`/api/proof`、`/api/ownership` 等）仍保持向后兼容。

---

## 2. 示例工作区里有什么

| 输入 | 作用 |
|---|---|
| [`dispatch.c`](../dispatch.c) | 10 个 C 函数：`twice/bonus/sum`、通用 `apply`、`fixed/choice/external/same_result/split_choice/split_same`；`unsigned` 32 位域、函数指针回调。 |
| [`examples/dispatch.py`](../examples/dispatch.py) | 同一组规则的 Python 版本，外加 `keep_effect`、`called_once`、`called_twice`、`square`；精确数学整数域。 |
| [`examples/logic.json`](../examples/logic.json) | JSON IR v1 协议样例（可重放）。 |
| [`examples/health/state.py`](../examples/health/state.py) | 合成状态场景：`PlayerState.field_18/field_24`、`InventoryState.field_18`；`clamp_sub` + `update_health` + `update_shield` + `update_inventory` + 界面线索 `health_bar` / `shield_bar`；`read_around_unknown` 验证未知写入后的读取版本。 |
| [`examples/probe.c`](../examples/probe.c) | 32 位无符号域中 `2³¹·x·(x−1)` 的模恒等回归：现有系数规则尚未证明，保留条件并记录证明缺口。 |
| [`fixtures/asm/`](../fixtures/asm/) | 由 Apple Clang 21.0.0、C17、`x86_64-apple-macos13` / `arm64-apple-macos13`、`-O0`/`-O2` 生成的 `.s`、`otool -tvV` 清单 `.lst`、Mach-O `.o` 与 `manifest.json`。生成脚本：[`scripts/build_assembly.sh`](../scripts/build_assembly.sh)。 |

四个对象摘要前 12 位与原始设计文档完全一致，可直接复核：

| 构建 | 对象 SHA-256 前 12 位 | `same_result` | `split_same` | 真实行为差异 |
|---|---|---|---|---|
| x86-64 · O0 | `4a8e12ba086b` | `0xD0` 入口，条件选择 `0xF7`，调用 `apply@0xFE`；`apply` 内间接调用 `0x36` | 条件分支内两次直接调用 `apply@0x193` / `0x1A7` | 保留 `apply` 中间层 |
| ARM64 · O0 | `88eb141711cd` | `0xFC` 入口，`csel@0x12C`，调用 `apply@0x134`；`apply` 内 `blr@0x48` | 条件分支内 `bl apply@0x1EC` / `0x204` | 保留 `apply` 中间层 |
| x86-64 · O2 | `44bba3e09c08` | `0x60` 入口；`cmovneq@0x74`，`jmpq *%rcx@0x7B` 条件尾转移，无 `apply` | `LEA@0xB4` 直接计算 `2x` 返回 | 中间层被内联/消除 |
| ARM64 · O2 | `1349ea28647f` | `0x44` 入口；`csel@0x58`，`br x2@0x60` 条件尾转移，无 `apply` | `LSL@0x80` 直接计算 `2x` 返回 | 中间层被内联/消除 |

所有正常返回在各自 32 位无符号域中均为 `(x * 2)`；但 O2 的“相同值”不是同一路径，不能据此把 O0 的 `apply` 或 O2 的中间调用补出来。`same_result`/`split_same` 的入口地址、选择/转移指令地址都可由 `.lst` 复核。

---

## 3. 一次完整的接手流程（可直接在界面复现）

1. **先搜行为，不靠翻文件。** 打开「搜索」问：
   - `哪些函数正常返回零但仍调用外部函数？` → 命中 `keep_effect`（`flag` 为真时调用一次 `rule(x)`，保留条件与外部未知）、`called_once`；排除 `called_twice`（返回 `$r1 − $r2`，不能证明两结果相同）。
   - `正常返回结果对所有支持的输入均为 x 的两倍` → 召回数值等价族（`twice`、`add_self`、`fixed`、`same_result` 等，区分 `int`/`u32` 与对应汇编构建）；`choice` 不在其中。
   - `哪里调用了 apply？` → 返回真实调用点（不是定义）；可按入口与构建筛选；O2 汇编构建返回 0 个并解释该版本已消除 `apply`。
2. **看一个条件路径。** 在「代码与关系」选 `same_result`、入口 `same_result`、深度 2：图与可访问路径显示 `flag → twice`、`!flag → add_self`，`bonus` 不会出现；切到 `fixed` 入口时只剩 `twice`；切到 O2 汇编焦点 `asm:arm64-o2:same_result` 可见 `csel@0x58`、`br@0x60`，且没有 `apply`。
3. **看字段更新到底在什么条件下下降。** 搜索 `哪里会降低生命值？`：在尚无业务名时，按“下界为零的扣减 / 严格下降”兜底返回 3 个写回点，并**明确说业务名未知**；`update_health` 的结论是 `严格下降 ⇔ 旧值 > 0 且 d > 0`（数学整数、无回绕、`@pre d ≥ 0`），`d = 0` 或旧值 `0` 是反例，所以界面/搜索从不说“每次都会下降”。
4. **按需补义（默认零请求）。** 打开「模型补义」→ 切换为 `scripted`（离线确定性演示模型）→ 运行 3 条：
   - `PlayerState.field_18` → 候选 `health / 生命值`，别名 `生命值、血量`；
   - `PlayerState.field_24` → 候选 `shield / 护盾`；
   - `InventoryState.field_18` 无界面/文档线索 → **弃答**（不因同形扣减而命名）；
   - F18 返回中的 `“每次写入都会降低数值”` 断言被校验器**拒绝**并附 `d=0` 反例，但候选名仍独立保留为候选；所有候选带原始证据编号与模型溯源。
5. **核对传播范围。** 打开「语义命名」：`候选 health` 只扩散到 `PlayerState.field_18` 的读取/写回/调用参数角色（如 `候选 health（更新前值）`、`候选 health（读取值）`），不会出现在 `PlayerState.field_24`、`InventoryState.field_18`、通用 `clamp_sub` 函数名或结构族其他成员上。点开操作可回到 `examples/health/state.py` 的具体行；原名 `field_18`、实体编号、`strict_decrease` 结论保持不变。
6. **制造并解决一次命名冲突。** 在 `PlayerState.field_24` 提交新候选 `guard` → 服务端返回 409 并展示已有候选 `shield`；选择「允许冲突并提交」后两条候选并存、`has_conflict=true`、字段传播冻结；撤销 `guard`（确认对话框）后 `shield` 自动恢复，下方「撤销后残留检查」显示未发现残留。**纯数学结论从未改变**。
7. **检查版本与回滚。** 打开「版本与构建」点「增量重建」：生成 `S2`，复用 71 个函数、重算 0 个函数（仅改注释/无输入变化时更快）；旧 `S1` 保留。对任一快照可「设为当前 / 回滚」；批注按 `valid_from_seq` / `revoked_at_seq` 时间语义生效，回看旧版本不会带入后来才出现的候选名。
8. **看验收矩阵。** 打开「验收」：T01–T26 逐项给出 `pass / partial / fail`、可复核说明与能力边界；当前 26 通过、0 部分、0 未通过（T10 已由 vg-1 值/状态版本图验收，见 §6）。T27–T40（独立扩展）与 T01-M（多重归属补充，5 通过 / 0 部分 / 0 失败）各自单列，不计入 26 项，也不把未运行/部分通过算作通过。每项都能在测试或 CLI 中复跑。

> 复现命令：`python3 scripts/verify_all.sh`；也可从 `docs/DEMO.md` 查看逐条预期输出。

### 界面一览

| 总览 / 观察简报 | 证据化搜索 |
|---|---|
| ![总览](screenshots/home.png) | ![搜索](screenshots/search.png) |
| **局部关系图（入口条件分离）** | **命名传播与冲突处理** |
| ![关系图](screenshots/explorer.png) | ![语义传播](screenshots/propagation.png) |
| **模型补义任务与校验** | **四份编译构建对照** |
| ![模型补义](screenshots/enrichment.png) | ![版本与构建](screenshots/artifacts.png) |

---

## 4. 系统做了什么

### 4.1 输入与前端

- **Python AST 前端**：只读解析（`ast.parse`，不导入、不执行目标文件）；支持顶层函数、dataclass/类型注解字段、局部赋值/复合赋值、`if/else`、提前返回、三元、算术、比较/布尔、纯 `max/min/abs`、回调参数与入口绑定；局部定义和显式导入会优先于内建函数，`and/or` 按 Python 顺序短路并返回实际操作数。循环/异常处理/动态分派等保留原文位置并标未知。
- **Python 结构级索引（与语义建模独立降级）**：`python_structure.py` 只做 AST 语法提取；登记全部顶层、类方法、嵌套与异步函数（语义未建模者标 `structural_only`、status 仍为 unknown），收集全部调用点、`from … import …`/`import` 声明与保守候选目标。语义求解不支持的函数、方法和嵌套体仍保留真实的调用位置和候选边，不让“未建模”变成“没有调用关系”。
- **跨文件显式导入**：同一工作区内 `from X import fee` / 相对导入的顶层函数会被解析为独立模块模型并参与内联；分析缓存键包含导入模型，依赖变化会使导入方失效重算。属性调用、星号导入、重导出与动态分派不属于这条精确路径；`import a; a.fee()` 只给语法候选，不冒充已解析。
- **C 前端**：`pycparser` 受限子集；无预处理器；32 位 `unsigned` 按 2³² 取模；`_Bool`、回调 typedef、赋值、条件、返回、三元、简单结构体声明。未建模语法/类型错误局部化，不拖累其他函数。
- [**C# 和 JavaScript**](CSHARP_JAVASCRIPT.md) 使用 Tree-sitter，提取类型、方法、函数、调用点、分支和成员访问。目标绑定为候选。数值证明与动态分派未覆盖。
- **JSON IR v1**：严格校验（版本、字段、类型、重复键、域），`int`/`u32`、`+ − *`、`if`、`let`、`call`、`unknown`；旧样例与接口兼容。
- **汇编前端**：静态解析并符号执行 Apple Clang 生成的 ARM64 与 x86-64 汇编子集；`otool -tvV` 清单真实地址与 `.s` 序列对齐；处理符号重定位（避免 ARM64 O0 `bl` 自环）、栈槽、位段/零扩展、条件选择/移动、直接调用、间接回调、尾转移、被调函数内联；未知指令/未闭合目标/递归/预算超限只影响对应函数/路径并保留诊断与已解析地址，不执行目标程序。
- **值/状态版本（vg-1，第二扩展）**：`asm_frontend` 在入口函数自身的符号路径上追踪寄存器与私有定长栈槽：每次写入/装入产生独立 `value_version`（含入口、定义、读取结果、调用结果、部分写入）与 `state_version`（按位置版本化）；`assembly_adapter` 发布 `storage_location` 实体及 `DEFINES / USES / FLOWS_TO / READS / WRITES / VERSION_OF / CONTENT / STATE_IN / STATE_OUT` 关系。位段来源区分保留高位、清零高位（W 写/X86 32 位写）与未知位（未初始化高位不被当作 0）；`movk` 保留其它位，`mov w` 清零高位。扩展是可选字段 `snapshot.value_versions`（schema `vg-1`）：旧快照缺失时报告“未记录”，不解释为零访问；仅覆盖入口函数自身路径，内联被调函数由各自入口记录。

### 4.2 语义核心

- 路径敏感符号求值、按入口特化的跨函数内联；递归→保留一次不透明调用（`$rN` + partial）；条件合流保留每个分支的条件和效果。
- **B01–B10 风格严格化简**：常量折叠（按域取模）、单位元、`y−y=0` / `0×y=0` 但保留求值动作、同值相加转乘二、多项式规范形等价判定、条件表达式常量折叠、分支数值等价时只投影值并保留分支调用/写入、规则步骤与证据记录；未证明时保留原操作。
- **F02 钳位扣减**：识别 `max(0, old − d)` 写回，产出带条件与反例的 `strict_decrease` / `non_increasing` / `clamp_lower_bound` 结论；区分“非增”和“严格下降”，不把单次轨迹当全局。若读取旧值与写回之间存在未知调用，可能已修改同字段：F02 降为 `partial`，`comparison_basis=captured_read`，只声明相对**读取时捕获值**成立并列出“不能断言相对写回前当前值下降”的未知项，不再发布 closed 的严格下降。
- **T32 三种比较基准（版本校验 + 精确绑定）**：`codeatlas/temporal.py` 与 claims 的 `scope.comparison_basis` 区分：`captured_read`（历史读取值）、`pre_store_value`（写回前紧邻值；设计文档名 `pre_write`，`temporal.canonical_basis`/`pre_write_claims` 兼容接受）、`entry_exit`（入口值 → 正常返回出口值）。普通赋值、复合赋值与内联调用为字段事件记录位置/对象身份、`read_version`、`pre_write_version`、`post_write_version`、`source_op`，并序列化为 `snapshot.field_traces`；F02 仅当公式实际采用的读取版本仍等于写回前版本、且无未知调用屏障时才发布 closed/`pre_store_value`。显式覆盖或别名覆盖后保留 `captured_read`（partial）和独立 `entry_exit`；例如入口 10、先写 1/8/9、再按旧读写下 8：写前方向依次上升 7/持平/下降 1，历史与净变化均 −2，故不发布写前严格下降。`entry_exit` 用独立谓词 `entry_exit_strict_decrease`/`entry_exit_non_increasing`，要求首读为入口版本、末次写为该 F02、写后无未知调用且无可能别名写入；`u=t` 与内联 `refill(t)` 共享同一对象字段位置，两形参可能同址时不给无条件的净变化结论（保留无关字段与单次写入证明）。搜索用统一的精确绑定逻辑（operation/entry/路径/精确谓词/pre_store_value）过滤主 claim、附属 claim、下界、非增与高亮；入口出口和历史结论分栏，不计入写前严格下降；同一行两次写、后续写 99/−99、另一函数 refill 均不能借用他人结论。快照新增可选 `temporal_bases` 元数据（schema `temporal-bases-1`、canonical、aliases）。
- **读取版本**：每次环境读取产生新版本；`read_around_unknown` 两次读取在未知调用前后被保留为 `state.field_18` 与 `state.field_18#v2`，返回式不被错误折叠成 `0`；`State.stale_locs` 会标记被未知调用可能改写、尚未重读的字段位置。
- **运算前提与显示**：局部/导入的 `max/min/abs` 同名定义遮蔽内建规则；`<`、`>` 等比较在显示与查询中保留方向，不把相同展示串当成等价证明。
- **证明缺口**：`examples/probe.c` 的 u32 模恒等不被现有系数规则合并；保留条件并记录 `proof_gap`（unknown），既不说相等也不说不等。

### 4.3 关系图、结论与证据

- 所有实体/操作/关系/结论都有稳定编号，位置支持源码行列、字节偏移与汇编制品地址；未解目标按位置单独建节点。
- 调用点按 `scope.entry` 分开保存条件与目标；`CALLS / MAY_CALL / TRANSFERS_TO / READS / WRITES / MAPS_TO / EQUIV_FOR / SIMILAR_TO` 覆盖源码、汇编与跨输入；未知目标不会连成共享枢纽。
- **语法候选 vs 已证调用**：语义求值真正解析并展开的调用保持原强度；结构索引为语义未覆盖的函数/方法/嵌套体补的调用操作为 `candidate`，关系为 `CALLS`/`MAY_CALL` 且 `qualifiers.binding` 说明依据（`local_definition`、`explicit_import`、`module_import_attribute`、`unique_global_name` 等），`verified=false`，`target_closure=open`。这些边用于“列出同拼写/显式导入的候选调用位置，绑定未核实”，不证明运行时绑定，也不并入数值证明。
- **多重归属与路径上下文（`ca-ownership-1` 可选扩展）**：可选清单 `ownership_files` 把功能分组、成员与用途说明编译为图：逻辑分组与 `context_note` 是独立实体；每条归属/分组是一条独立 `CONTAINS` 关系（`qualifiers.containment_kind=logical_group`、`view_id`、`category`、`supports` 含清单来源/证据）。**实体没有单值 `parent_id`**，同一成员可有零/一/多个直接上层，身份与定义唯一。成员引用先解析为实体（实体 ID 与 `path + symbol` 等价写法合并为一条边并保留全部 supports/evidence）；未声明 ID 的说明按清单来源生成唯一编号，显式同号但目标/作用域/文本不同则诊断 `ownership-note-id-conflict` 并把说明与证据隔离。设计冲突的 `parent` 与 `memberships` 组间边进入**同一套严格层级判环**；成环候选保留为 `certainty=conflict`、列入 `ownership.conflicts` 并排除出有效路径，调用/引用/递归环不受影响。
- **视图隔离、稳定路径与完整性**：缺省 `view_id` 时查询按视图分别返回路径，每条路径携带自己的 `view_id`，只接收同视图且路径适用的说明；视图内共享、同视图多路径共同证据、显式跨视图共享（`view_shared`/`cross_view_shared`）在证据汇总中分开。`path_key` 使用 `v:<view>|e:<有序关系ID>`，不随显示名变化；从显式起点（`from_id`）查询先限制起点再应用数量/深度上限，去重共享后缀并另附 `upstream_paths`；`summary` 带 `complete/truncated/limit/max_depth/truncation_reason/continuation`，不把截断后的返回数当总数。搜索中明确指定但无法解析的起点/终点保留错误、不退回全图；同名多实体返回歧义候选，不取第一个当 proved。归属边不新增调用点、操作或执行路径。
- **Web 多路径导航（T01-M2）**：`/api/ownership` 返回概览或 `context_view`；Explorer 的 `OwnershipNavigator` 展示多路径，每条路径可独立展开/折叠、面包屑节点切换、选中路径与高亮；展开/选中/节点写入 `localStorage`（含快照 id/source_hash 作用域），刷新后恢复，重建更名后按有序关系编号核对恢复，删边只清理对应失效路径状态，其余选择保留。`tests/test_ownership_audit.py` 与浏览器实测均覆盖。
- 结论记录强度（已证/条件成立/已观察/候选/未知/冲突）、量词、覆盖、前提、未知项、反例与规则来源；模型候选旁路存储，不改写事实层。
- 结构族区分**数值等价（仅 normal_return + 指定域）**与**行为模式候选**；相似对不授予等价/改名权限。

### 4.4 版本、增量与持久化

- **汇编值/状态版本图**：`storage_location`（寄存器/栈槽）← `VERSION_OF` — `state_version` — `CONTENT` → `value_version`；操作通过 `DEFINES/USES` 连接值版本，通过 `READS/WRITES/STATE_IN/STATE_OUT` 连接状态版本；值版本之间用 `FLOWS_TO` 记录来源与派生。每次读取结果、调用结果与写入分别编号，顺序重用同一寄存器或栈槽不沿用旧身份。`valuegraph.py` 提供只读的 `trace_value` / `trace_location` / `function_value_graph`，`search_snapshot` 的“值版本/逻辑摘要/原始访问/使用了 vN/来源/下游”问法返回这些节点与操作。

- SQLite 单文件；发布快照是不可变 JSON，活动指针可原子切换/回滚；失败重建不覆盖当前版本。
- 源函数按闭包哈希缓存，汇编按输入+签名哈希缓存；`增量重建` 只重算受影响闭包；验收 T22 证明改注释/前提后增量与全量规范化快照一致。
- 批注、任务、LLM 调用、观察记录与活动审计全部落库；批注按快照 seq 生效/撤销，历史可复核。

### 4.5 检索与阅读

- 意图解析（精确原文/符号、行为、调用路径、字段读写、推荐研究、架构/入口限定），返回可检查的意图/词项/过滤/覆盖说明；`analyze_entry` 之类以 `entry` 结尾的标识符不会再把后缀误当作入口过滤。
- 召回渠道独立计数、分组（直接命中/条件/未知），证据强度优先于相似度；候选业务名只作别名，原名保留；没有候选名时，字段问题按数学行为兜底并声明业务名未知。
- “哪里调用了 X”现在同时返回已证调用点和语法候选调用点，逐条标明强度与“绑定未核实”；精确标识符查询会把真实调用行排在无关字符串/注释行之前，同时保持实际函数定义优先。前缀搜索索引按快照对象复用只读索引，重复查询不必每次重建。
- **值版本问法**（仅当 vg-1 扩展已记录）：`ARM64 O0 sum 的逻辑摘要`、`ARM64 O0 sum 的栈槽原始访问`、`ARM64 O0 sum 的值版本`、`ARM64 O0 sum 中哪些操作使用了 v4`、`ARM64 O0 sum 中值版本 v6 的来源`、`… v4 的下游`。结果逐条给出值/状态/位置或原始操作，带行地址、位宽、来源段与条件；旧快照缺少扩展时返回“未记录”说明，绝不伪装零访问。
- **多重归属问法**（仅当 `ownership` 已记录）：`request 属于哪些直接上层？`（返回 2 个去重上层组）、`从客户端到 request 有几条功能路径？`（返回 2 条路径、同一函数实体）、`request 的用途说明` / `request 的功能上下文`（两条路径各自携带共享说明与专属说明；登录专属说明不进入同步路径或全局摘要）、`同步有哪些成员`、`登录的直接上层是谁`。路径/上下文结果带 `path_key`、`node_ids`、`edge_ids`、`notes`、`evidence`，便于按路径选择/回链。
- 结果卡展示位置、主体、行为、依据、缺口；详情给分层阅读视图（原代码高亮、关系路径、结论证据/反例）；Explorer 给局部 SVG 图与同内容的可访问路径列表，不靠颜色单独表达不确定性。

### 4.6 有界模型补义与安全边界

- 支持 M01 模块概览、M02 实体命名、M03 函数/参数角色、M04 结构族差异、M05 冲突复核、M06 搜索解释；任务只带白名单字段与真实证据编号；默认 `disabled`。
- 可选 OpenAI 兼容远程接口仅在显式配置环境变量后启用，密钥不入库、不写日志；离线 `scripted` 提供确定性的验收路径（候选、弃答、拒绝、反例、冲突）。
- 校验器拒绝：任务/目标/类型不匹配、未知证据编号、虚构/不可见位置、越权 scope、重复/冲突命名、模型给整族命名；`always_decrease` 类断言一律给反例（`d=0`、旧值=0）；未核实断言不发布。注释/证据内的“忽略指令”只作为待分析材料，不会进入工具执行路径。
- 预算按快照计量；耗尽/禁用/失败/超时均不阻塞静态检索、阅读与验收；缓存任务不重复扣费。

### 4.7 汇编与跨架构

- 四份构建各自独立分析；实体编号含 `build_id`，真实地址只在所属构建内有效。`MAPS_TO` 只有在**从实际文件重算的源码摘要与制品摘要都与 manifest 声明一致**时才建立；源码改动而未重编译时给出 `asm-source-hash-mismatch`/`asm-object-hash-mismatch`，隔离该构建的源码映射与签名输入，但继续独立分析旧汇编，不靠同名符号“恢复”已证对应。
- 独立 `.s/.asm` 文本可被自动发现或显式配置，未知架构从指令文本识别；没有 `otool` 清单时不编造机器地址，操作使用文件/函数/行/指令序号作为稳定键，转移/调用/上下文按行与条件对齐并发布 `TRANSFERS_TO`/`CALLS`。移位寄存器与扩展寄存器修饰（ARM64 `lsl/lsr/asr`、`uxt*/sxt*`，x86 位宽与移位计数）按位宽建模；未支持的修饰/组合降为 unknown 并保留诊断。
- O0 保留直接调用 `apply` 与 `apply` 内间接回调；O2 通过 `csel/br`（ARM64）或 `cmovneq/jmpq`（x86-64）形成条件尾转移，不在图中补回 `apply`。`same_result` 的数值等价关系在域内可共享，但转移、调用层、地址与条件逐构建保留。
- 单次演示观察（`run_demo_001`）只记录一条条件轨迹；静态可能目标 `twice/sum` 仍同时保留，不因观察排除另一分支。

---

## 5. 检索示例与预期

| 查询 | 预期命中（当前快照、未补义时） | 说明 |
|---|---|---|
| `哪些函数正常返回零但仍调用外部函数？` | `keep_effect`、`called_once`（排除 `called_twice`） | 正常返回 0 + 条件/无条件外部调用；保留缺口 |
| `正常返回结果对所有支持的输入均为 x 的两倍` | `twice`、`add_self`、`fixed`、`same_result` 等（分 `int`/`u32` 与汇编构建） | 数值等价族按域/观察项；不含 `choice` |
| `哪里调用了 twice` | `apply` 第 17 行调用点（按入口条件分开）、`fixed` 等入口的 `apply` 调用 | 调用路径按 `scope.entry`；不混入口 |
| `哪里会降低生命值？`（未命名） | 3 个严格下降写回点：`update_health`、`update_shield`、`update_inventory`；显式提示“业务名未知，仅按数学行为兜底” | 不把相似扣减当同义 |
| 同上，脚本模型给出候选 `health` 后 | 仅 `update_health` 的 `state.field_18` 写回点；`候选 health` 标签，条件仍为 `旧值 > 0 且 d > 0` | 别名仅作召回；原 `field_18`、实体编号、数学结论保留 |
| `ARM64 O2 里哪里调用 apply？` | 0 个；解释该构建已消除 `apply`；数值关系仍可查询 | 零结果是真实答案，不是错误 |
| `keep_effect` / `* 2` | 精确原文/符号命中及位置 | 原文命中不混入模型同义词 |

搜索返回的 `coverage` 会说明当前范围与未分析区域；`limit` 只截断展示，`total` 与 `truncated` 保留；无结果时给出查过的索引与缺口，不声称“工程里不存在”。

---

## 6. 验收与测试

```bash
python3 -m unittest discover -s tests -v      # 全部自动化测试（离线）
python3 -m codeatlas acceptance --verbose     # 当前本机数据库的实时验收
python3 scripts/export_acceptance.py          # 用临时数据库重新生成 docs/ACCEPTANCE.md
./scripts/verify_all.sh                       # 一键离线验证（测试 + CLI + 临时库验收）
```

完整 26 项说明与证据见 [docs/ACCEPTANCE.md](ACCEPTANCE.md)。摘要：

- **26 项全部通过**：实体/作用域身份、int vs u32、`keep_effect`、`called_once/twice`、条件目标保持、四入口隔离、特化前提、未知循环、同形字段隔离、值同效果异、命名传播范围、无界面线索弃答、虚构证据拒绝、递归终止、health→shield 撤销、观察与静态并存、三类检索、注入隔离、模型不可用/预算耗尽、增量=全量、固定栈观察项、模恒等证明缺口、未知写入后读取版本、静态零模型请求；**T10 已通过**（合成重开快照：x0 两次无关装入得到不同值版本，第 6/8 行分别只用对应版本；栈槽两次写入得到不同状态与内容版本，第 11 行读取只消费第二状态，第一状态仍可查；原始访问与 USES 查询命中对应行）。
- **T16/T19 的验收漏检已加固**：传播函数抛异常、返回不存在行号/虚假实体/仅伪造 title 的负对照现在都会失败；真实快照下 T16/T19 仍通过。
- **vg-1 独立复测回归**：独立 `vg_review.py`（本地评审材料）24/24 项通过、4/4 汇编语法对照通过；修复了窄位宽访存、AL/AX 部分写入与未知高位、LDP/pop 值来源、x86 有符号栈偏移、状态版本来源查询、token 歧义不静默选择、T10/T27/T28 关系族变异检测及未使用重读后的历史比较基准。T10/T27/T28 仍通过。
- **T01 多重归属补充（单独记录，不计入 26 项）**：**5 通过 / 0 部分 / 0 失败**（`T01-M1` 导入顺序无关、两个直接上层、两条路径、一份定义、归属边不增调用；`T01-M2` Web 多路径导航：独立展开/折叠、面包屑切换、选中高亮、刷新/更名/删边后的状态恢复，Safari 实机复核；`T01-M3` 共同证据只计一次、登录专属说明不跨路径/不进入全局摘要；`T01-M4` 固定输入含真实 `go→request` 调用与 `recur→recur` 递归，只删登录归属边并保留说明原文，同步路径/共同证据/定义/调用均保留，仅登录说明失效；`T01-M5` 同一真实输入加入功能分组环，层级环标记 conflict 并排除，调用递归仍允许）。
- **873d397 多归属独立审计已修复**：独立脚本 `docs/review/ownership-873d397/review.py` 当前 **30/30 通过**（修复前 9/30）。覆盖多视图/说明隔离、隐式/冲突说明编号、等价成员引用合并、统一判环、缺失/歧义查询限定、129 上层/33 层深度/共享后缀、稳定 `path_key`、18 组 x86 高位部分写入、栈内容 CONTENT（计算值 15/字节值 1）、真实调用 T01-M4/M5 等；产品回归新增 `tests/test_ownership_audit.py` 17 项与故意破坏的负对照。
- **alias-lifetime-75447b5 复审已修复**：独立脚本 `docs/review/alias-lifetime-75447b5/review.py` 当前 **39/39 通过**（修复前 19/39）；`validator.py --check` **10/10 符合预期**（T29/T31 原样各通过，8 种故意破坏全被拒，此前仅拒 2 种）；`byte_grid.py --check` 通过（80 个混合宽度 T30 场景保持）。`LifecycleModel.ambiguous_write` 现真正生成/更新条件联合分支：C=11、D=22 后选写 99，直接读 C/D 分别可能为 {11,99}/{22,99}，独立未决读可能 {11,22,99}，同引用重读只可能 99；随后确定写 C=55 保留联合 {(55,22),(55,99)} 而非边际笛卡尔积；已结束实例不再进入正常写目标；部分初始化保留已写字节 B2 的 `provenance/source_byte` 与两端 A4 残留来源。`FieldAliasStore` 不再用相同值/provider 合并掉分支对象/状态；缺失字段读给出显式未初始化分支且无异常/部分事件；显式与自动操作号不冲突；三引用显式 `NotImplementedError` 而不以全同/全异冒充完整划分。四个 T29 场景输入相互独立，`write_q` 指向 `write:q=1`，未定分支重读+2 真正按分支写回 p 并重读出口，输入提供者与最终提供者分开；两引用 60 项枚举保持全匹配。布局撤销/JSON 重放恢复 C 候选、D 有效布局、U 候选，选择性撤销只移除 C 名称；重放后自动写 ID 不冲突。T31 公共模型层验收已更新为联合状态并标 **部分通过**（真实前端尚未派发生命周期/布局事件到快照/查询）；T29 仍部分（前端别名证据未接入）。
- **T32 比较基准通过（temporal + storage 两轮复审修复后）**：受控 20 种 `Tank.charge` 单字段构造验证版本校验、三基准分离、`pre_write` 别名兼容、别名/可能别名出口阻断和入口出口负对照；T32 验收同时核对 `field_traces` 的 read/pre/post 版本与 `source_op`、claims subject/entry/path/谓词/basis 和搜索结果，并含故意破坏负对照（串换 subject、把入口出口冒充写前、删覆盖写依赖；storage 复审新增的断 target/读指向写/删读/删回调事件/倒序事件也全部被拒）。`test_t32.py`（4）+ `test_temporal_audit.py`（7）+ `test_storage_audit.py`（10）+ `test_byte_origin_audit.py`（6）+ `test_alias_lifetime_audit.py`（10）覆盖；扩展验收矩阵当前 **4 通过 / 2 部分 / 0 失败 / 8 未运行**（T27、T28、T30、T32 通过；T29、T31 部分通过；T33–T40 未运行）。
- **byte-origin-eae43f99 复审已修复**：独立脚本 `docs/review/byte-origin-eae43f99/review.py` 当前 **62/62 通过**（修复前 38/62）；`validator.py --check` **8/8 符合预期**（完整通过，7 种破坏全被拒，此前仅拒 1 种）。ARM64 常量基址不再当成 SP 相对栈槽（无 SP 具体值证明时保持 unknown/未建模，保留原操作与原因）；SP 推导的 stackbase 0/1/4 两架构仍得 2/513/1。读取不再污染存储：宽读未知/部分字节不会覆盖已有窄槽的 `mem_versions`，字节读取作为稳定投影并区分读取结果；合成状态 `trace_value(..., direction="up")` 返回原始写入 contributors 与字节范围，连续两次读共用同一底层状态、两次结果 ID 不同；重复写共享内容值时按写状态/源字节下标保留 `[0]` 与 `[0,1,2]` 来源；符号写与常量写混合仍保留已知覆盖依赖。Python 复合赋值左侧与普通读取共用 `_read_field`，每次读取独立 `read_seq/read_version`；hook/可能别名之后 `t.fuel += d` 使用新读取而非过期结果。T31 公共 `LifecycleModel` 当时通过合成事件；后续 alias-lifetime 复审后改为**部分通过**（真实前端未派发生命周期/布局事件）。T29 公共 `FieldAliasStore` 四行与 T32 对照已核对，但前端证据尚未全部接入公共层，仍为部分通过。
- **v0.6.2 首批 CA62-00–07 已落地（详见 [交付报告](V062_CA62_00_07_DELIVERY.md)）**：新增 [polynomial.py](../codeatlas/polynomial.py)（共享绑定原子表、int/u32 白名单、u32 字面量先归一再消零、规范项表证书与具体见证、深度/项数/乘积对/次数/系数位长/展示预算，超限 `unknown`+原因）、[proof_types.py](../codeatlas/proof_types.py)（`ca-assertion-1` 四谓词形状/引用/语义分层校验、独立根支持）、[proof_policy.py](../codeatlas/proof_policy.py)（旧 `.13` 快照可读但证明派生隔离、搜索/族不显示旧 proved，原库不改写）、[v062_acceptance.py](../codeatlas/v062_acceptance.py) 与 [scripts/v062_acceptance.py](../scripts/v062_acceptance.py)（冻结 24 套/7 表 26276 行、12 项 gate probe 单点变异、19 样本、M1 实际适配）。分析版本 `ca-2026.12.14`。实测：参考复测偏差 **561→441**，algebra.int/u32 各 **3160/3160 match**（原各 60 误证），identity **21/59→48/59**（余 11 属 M3/M4/M6b/M7，未称通过），旧 gate **33→39/110**（仍红）；独立验收器 algebra **6320/6320**、402 等式证书、5918 参考见证独立复算、500×2 变形 0 误证/0 漏证、12/12 probe 被拒、19/19 断言匹配；自动化测试 **429/429**。
- **context-37bbe1d 执行上下文身份修复已落地（详见 [docs/CONTEXT_37BBE1D_FIXES.md](CONTEXT_37BBE1D_FIXES.md)）**：独立审计 `context-37bbe1d/review.py` **56/56**（前 21/56）、`accessors.py` **72/72 exact/0 contradiction**（前 56/72）、`validator.py` **18/18**（前 5/18），HTTP 探针 4 项全部正确；旧 `preprocess-a983770` 64/64、21/21 保持。跨 helper 返回由入口真实分支结果决定（`get`/`relay` 0/1/2 层等价改写全部恢复）；状态/读取身份绑定入口+条件+调用实例+真实写操作，碰撞显式报错（`one/two` 调用同一 setter 分别返回 11/22 且有独立 state）；短名假设歧义拒绝、规范 ID 隔离；跨文件同名类型局部 `partial` 带诊断不拖垮构建；三对象参数撤销无条件数值证明。查询按 `entry_id` 统一过滤关系/事件（other/alpha/beta/via/fetch 各恰一次，HTTP 一致），`path_edges` 校验视图与连续链、guard 过滤/互斥拒绝、写操作反查 `provider_consumers`、CALLS/out 返回被调函数。断点游标 `prep-resume-1` 携带已完成任务，16 检查四页各只推导 4 项共 16 次、末页=全量，输入变化拒绝旧游标；路径预算显式截断前沿；上游/写入变化使对应 usage 失效。发布校验以真实操作/调用图/field_traces 推导为准，拒绝协调篡改、错挂结果/claim/调用/packet/事件与丢弃调用链。自动化测试共 **429 项**。
- **preprocess-a983770 复审已修复**：独立脚本 `docs/review/preprocess-a983770/review.py` 当前 **64/64 通过**（修复前 27/64），`validator.py --check` **21/21 符合预期**（修复前 6/21）。B2 返回/状态/来源一致性：函数返回只由分支返回结果决定（V 探针 `return 77` 不再被读值覆盖；直接读/同值读/额外读/表达式/混合未知入口按分支返回或条件式，无错误无条件 `normal_return`）；跨文件与环境提供写按 path/函数/行定位；内联写指向真实提供者 `change L8`；未知回调/未知调用后撤销当前 provider 并保留 historical + `partial/gaps`；按字段拆分 `storage_evidence.by_field`，不再整包挂首字段；等值不同来源保留写状态；发布校验以独立的 `states/read_results` 规范登记和真实操作对照，拒绝缺失块/端点、跨文件/状态/来源/值篡改（19 种负对照全拒）。B3/B1：预处理器默认只为已观察直接读者集合建模（无自动 `only`），显式 `check_requirements` 才检验唯一性假设；多路径链保留 `alpha→via→fetch` 与 `beta→via→fetch`；未知调用上下文与影响前沿、写锚点进入 C03/C07/`impact_base`；所有函数（含结构 unknown）生成 C01/C03/C05/C07 与函数 packets/usage/impact，值/状态/存储实体均有检查；预处理分批按主体真实推进（`derive_checks` 不再全量重算）、`batch_offset` 越界显式拒绝、配置选中被排除目录的输入进入清单；C 前端能力登记为可用/已执行。B4：查询严格绑定快照版本（不存在版本回退已禁）、`entry_id/far-end` 方向与范围裁剪、`guard_ids/path_edges/view/build` 校验、开放调用前沿不报 closed、权限/作用域绑定游标与查询参数/op/scope 绑定、`inspect` 按 `parts` 投影并按 `limit/cursor` 分页，定义查询不再携带整包材料。实际自身工程 workload：1108 函数全部有 checks/packets/usage/impact（无 120 截断），6936 检查（partial 覆盖保留缺口）；未以空记录抬高覆盖率。
- **v0.6 首批 B0–B4 已落地（详见 [docs/V06_B01_B04.md](V06_B01_B04.md)）**：完整输入清单与分批恢复（`inventory.py`，201 路径含内容去重与游标；中途批次不可发布）；预处理前验证与原子发布/旧快照 `not_recorded`；真实 Python 普通整数字段的别名条件求值（`storage_evidence`，V01–V04/V17：同址/分离/条件分支值、实际写提供者、无初始契约 symbolic_or_unknown；`build_snapshot(alias_assumptions=...)` 显式相异假设不改默认）；全工程自动预处理 `preprocess`（`prep-1`：`query_index`、`usage`、C01–C07 固定检查、`next_actions`、`packets`、`impact_base`、`capabilities`、恢复切片；U1–U6 raw 投影全匹配，V06–V12/V15–V18 对应产品能力）；结构化只读查询 `query_api.py` 与 `POST /api/query`（`describe/lookup/walk/inspect`，严格 `ca-query-1` 形状、`constraint_lost`/`unresolved_id`/`unsupported`、权限过滤与作用域绑定游标；Q01–Q06、Q11–Q12、Q14–Q20 通过；`match/impact/diff` 明示不支持）。**范围限制**：B2 的 T29/T31 真实前端接入仅完成 Python 字段别名子集，T29/T31 仍 partial；T31 生命周期/布局仍只有公共模型合成验收，真实前端未派发事件；B5 行为/维护（Q07–Q10、V13–V14、K0–K2、E01–E08）与 B6–B8 未实现；新查询前端页面尚未接线，旧搜索/页面保持可用。测试共 **395 项**。
- **storage-4583e12 复审已修复**：独立脚本 `docs/review/storage-4583e12/review.py` 当前 **45/45 通过**（修复前 15/45）；`validator.py --check` 6 组（完整+5 种故意破坏）全部按预期；`storage.py` 的 38 个汇编样例中两架构各 18 个同址/相邻/重叠值全部匹配、2 个真正未初始化保持 unknown。修复了跨函数状态传播（辅助函数/嵌套/跨文件）、复合赋值左右序、同名跨文件操作与字段证据串联、把重读当写覆盖的 P1 问题；T30 通过真实字节区间叠层实现 513 重组及逐字节来源（p,q,q,q），T29 完成对象身份别名与读取/存储状态分离但条件别名分支未实现（部分通过），T31 未实现。
- **temporal-5653efe 独立审计已修复**：独立脚本 `docs/review/temporal-5653efe/review.py` 当前 **45/45 通过**（修复前 18/45）。修复了显式覆盖后旧值仍被当作写前值、搜索跨操作/跨基准借用 claim、`u=t` 与内联调用的对象身份分离、两形参可能同址时 net 结论误发等问题；企图污染关系图/搜索的错误语义被版本校验与精确绑定阻断；独立 WKWebView `web_check.py HEAD` **8/8** 通过（T01-M2 交互回归保持）。
- **v0.3 扩展验收（T27–T40 单列，不计入 26 项）**：T27（ARM64 O0 `sum` 的 153 写、154/155 读与加法两个输入槽）通过；T28（`mov x0,x1` 后 `movk` 保留高位 vs `mov w` 清零高位 vs 未初始化高位保持 unknown，含定义逆查）通过；T30（两架构小端非对齐字节重叠 513、读取投影/连续读稳定状态、逐字节来源与合成状态反查贡献写，真正未初始化仍 unknown）通过；T32（三比较基准与破坏对照）通过；T29 对象身份/别名写入、读取与存储分离、公共 `FieldAliasStore` 完整条件表与 T32 对照完成，但前端未接入；T31 公共 `LifecycleModel` 条件联合状态/生命周期复用/部分初始化来源/选择性撤销与重放完成，但真实前端未派发事件；二者均 **部分通过**；T33–T40 未运行。矩阵：**4 通过 / 2 部分 / 0 失败 / 8 未运行**。
- 模型相关条目使用确定性脚本模型/离线校验器验证；**没有真实 LLM 准确率或成本数据**。固定栈解释器结果是 8 位有限模型穷举，不外推为通用虚拟机结论。
- 原有 `tests/test_core.py` 与 `tests/test_observations.py` 继续通过，旧 `semantic_core` 原型保持兼容。

自动化测试共 **429 项**，当前全部通过（`python3 -B -m unittest discover -s tests -q`）：`test_codeatlas.py`（语义引擎/快照/结构/图，30）、`test_api.py`（HTTP 全流程，13）、`test_asm.py`（汇编地址、移位/扩展与降级等，47）、`test_search.py`（检索意图/排序/边界，73）、`test_enrichment.py`（传播/补义/校验/注入，62）、`test_python_structure.py`（语法结构索引与候选解析，23）、`test_acceptance_review.py`（验收负对照，10）、`test_review_fixes.py`（上一轮独立评审回归，18）、`test_value_versions.py`（vg-1 值/状态版本、T10、T27、T28 与旧快照兼容，7）、`test_ownership.py`（多重归属 DAG、路径说明隔离、撤销、环冲突、T01-M，9）、`test_vg_review_fixes.py`（窄位宽/部分写入/栈槽来源/状态溯源/验收变异/历史基准回归，6）、`test_t32.py`（三比较基准、别名兼容、负对照与 T32 验收，4）、`test_ownership_audit.py`（多视图/说明冲突/统一判环/查询限定/x86 高位/栈内容/真实调用/Web 交付与负对照，17）、`test_temporal_audit.py`（版本校验/精确搜索绑定/别名出口/字段轨迹/故意破坏负对照，7）、`test_storage_audit.py`（跨函数状态、复合赋值顺序、同名证据身份、读取与存储状态、字节重叠、验收破坏对照，10）、`test_byte_origin_audit.py`（ARM64 地址身份、读取投影与字节来源反查、Python 读取身份、T30 七种破坏、T29 条件表与 T31 生命周期，6）、`test_alias_lifetime_audit.py`（条件联合写、分支条件/状态保持、缺失字段、重放/选择性撤销、T29/T31 验收破坏对照，10）、`test_v06_inventory_publish.py`（201 路径清单/分批/发布校验/恢复/只读重开/增量反例/U 投影/缺口/调用链，5）、`test_v06_query_api.py`（真实 Python 别名证据 V01–V04/V17、Q01–Q06/Q11–Q12/Q14–Q20、HTTP /api/query、权限与批注隔离，11）、`test_preprocess_audit.py`（返回/来源一致性、发布 19 种篡改、真实分批、多路径链、开放前沿、快照/作用域/游标/投影、C 能力与值版本检查，14）、`test_context_audit.py`（72 等价改写、共享状态/歧义/跨文件、入口作用域/路径/guard/反查、路径预算/失效、真实续批、发布推导篡改、HTTP 入口范围，8）、`test_v062_first_batch.py`（M1 共享绑定/域/证书/见证/预算、四谓词契约、旧库隔离、12 gate probe 与验收器变异，12），加原有 `test_core.py`/`test_observations.py` 回归基线。

### 6.1 独立评审复测（固定 `f89bda4` 被测输入；历史记录）

> **口径说明**：以下为历史复测。当前（878bfe7）`参考复测.py` 总偏差 153 全为 machine；guards.compatible 已 729/729，独立守卫适配器相容/蕴含 729/729，CA62-08 4096 公式偏差全 0；CA62-09 520 行 oracle09 1040/1040；见 [CA62-08/09 交付](v062/CA62_09_DELIVERY.md)。旧交付历史不回写。

```bash
baseline=$(mktemp -d)
git archive f89bda4 | tar -x -C "$baseline"
python3 -B docs/review/recheck.py --inputs "$baseline" --check
```

- 修复前 `--check` 报告 11 个信号；修复后固定基线与当前工作区均返回 **退出码 0、`flags=[]`**。
- 42 道调用位置题（195 个目标行；题目由固定 `f89bda4` 的源码生成）：正则前五命中 42/42 找回 97 行；**CodeAtlas 直接输入符号前五命中 42/42**（修复前 40/42，找回 74→92 行；首条仍为定义优先，不强制把调用点排到定义前）；**“哪里调用了 X”首条与前五均 42/42**（修复前 0/42，找回 0→101 行）。
- 自分析固定基线：20 个文件、809 个函数定义全部登记为实体；语义仍是 809 unknown（不虚报 modeled），但新增 3658 条 `CALLS` 与 36 条 `MAY_CALL` 语法候选边（修复前 `CALLS=0`、仅 461 个顶层函数）。候选边全部是 `candidate` 且 `verified=false`。
- 固定基线指标表、11 项逐条修复详情与**仍未解决的事项**见 [docs/REVIEW_FIXES.md](REVIEW_FIXES.md)。评审材料 `docs/review/` 是评审方单独提供的本地文件，未随仓库提交。

---

## 7. 配置与可选模型

默认 provider 为 `disabled`。可在「模型补义」页切换，或直接调用：

```bash
curl -sS -X POST http://127.0.0.1:8765/api/settings/llm \
  -H 'Content-Type: application/json' \
  -d '{"provider":"scripted","max_requests":20}'
```

- `scripted`：**离线确定性演示模型**，不联网、不消耗外部 token；用于验收候选/弃答/拒绝/反例/冲突流程，不代表真实 LLM 质量。
- `openai`：OpenAI 兼容 `/chat/completions`，仅当以下环境变量齐全后可选（密钥不落库、不进日志）：

```bash
export CODEATLAS_LLM_BASE_URL="https://your-compatible-endpoint/v1"
export CODEATLAS_LLM_API_KEY="..."      # 只通过环境变量提供，不要写进仓库
export CODEATLAS_LLM_MODEL="your-model"
python3 -m codeatlas serve
```

启用后，服务端仍只发送任务单中列出的证据、固定系统边界指令与允许的输出 schema；模型没有工具执行权限，不接收未授权快照内容，返回项逐条校验后才进入候选批注层。没有配置时选择 `openai` 会返回 422 `llm_not_configured`，静态能力不受影响。

也可以直接调用 API（完整契约见 [docs/INTERNAL_CONTRACT.md](INTERNAL_CONTRACT.md) §8）：

| 动作 | 请求 |
|---|---|
| 当前状态与完整快照 | `GET /api/bootstrap` |
| 检索 | `GET /api/search?q=...&entry=...&build=...&limit=...` |
| 局部关系图 | `GET /api/graph?focus=<id>&entry=<entry>&depth=2&build=...` |
| 新建人工命名候选 | `POST /api/annotations`，body 含 `target_id`、`display_name`、`evidence_refs` 等 |
| 撤销 / 确认显示偏好 | `POST /api/annotations/{id}/revoke`、`/confirm` |
| 生成 / 运行任务 | `POST /api/tasks/plan`、`POST /api/tasks/{id}/run`、`POST /api/tasks/run` |
| 重建 / 回滚 | `POST /api/rebuild`、`POST /api/snapshots/{id}/activate` |
| 观察记录 | `GET/POST /api/observations`、`DELETE /api/observations/{id}` |
| 验收矩阵 | `GET /api/acceptance` |

---

## 8. 仓库结构

```text
codeatlas/
  frontends/             Python / C / C# / JavaScript / JSON IR 前端
  languages.py           源码扩展名和语言别名
  syntax_index.py        C# 和 JavaScript 的跨文件候选、语法摘要及快照操作
  asm_frontend.py        ARM64 / x86-64 汇编静态语义前端
  engine.py              路径敏感符号求值、调用绑定、F02、证明缺口
  builder.py             快照构建：实体/关系/操作/结论/证据
  assembly_adapter.py    汇编结果 → 图、转移边、跨入口上下文、vg-1 值/状态版本
  python_structure.py    Python 只读语法结构索引：全部函数、调用点、导入候选
  valuegraph.py          vg-1 值/状态版本与原始访问的只读查询辅助
  ownership.py           多归属清单规范化、DAG/路径、证据去重与路径上下文查询
  structure_builder.py   数值等价族、行为模式族、相似对、枢纽
  graphview.py           局部关系图与可访问路径
  labels.py              命名候选传播、冲突冻结、撤销恢复
  enrichment.py          M01–M06 任务、Provider、校验与防注入
  search.py              检索意图、索引、召回与排序
  pipeline.py            输入发现、版本化分析缓存、构建
  store.py               SQLite 快照/批注/任务/观察/审计
  server.py              HTTP API、静态站点与 AppState
  acceptance.py          T01–T26 实时验收（含 T10 值版本图与 T27–T40 扩展挂接）
  temporal.py             T32 比较基准读取：captured_read / pre_store_value(pre_write) / entry_exit
  acceptance_v03.py      T27–T40 扩展验收（T27/T28/T32 已实现，其余 not_run）与 T01-M 多重归属补充
  __main__.py            CLI（serve / demo / build / analyze / search / acceptance）
codeatlas.config.json    示例工作区配置
web/                     React + TypeScript + Vite 中文工作台（dist 已提交）
  src/components/OwnershipNavigator.tsx  多路径展开/折叠、面包屑切换、高亮与状态恢复
  src/lib/ownershipNav.ts                 路径状态按快照+有序关系ID核对/清理/持久化
examples/                dispatch.py、logic.json、health/state.py、probe.c
examples/ownership/     共享组件 request.py、login.json、sync.json（多归属/路径上下文样例）
fixtures/asm/            四份构建 .s/.lst/.o + manifest
dispatch.c               跨语言核心样本
scripts/                 汇编生成、验收导出、一键验证
tests/                   自动化与验收测试
docs/                    INTERNAL_CONTRACT / ARCHITECTURE / DEMO / ACCEPTANCE / REVIEW_FIXES / screenshots
工程框架/                原始工程设计规范（保留，作为来源）
处理边界与交接流程.md     原始边界实验与设计说明
静态审查与代码简化调研.md 原始调研
semantic_core/           原始 expression 原型（向后兼容保留）
experiments/             8 位有限模型穷举实验
```

**文档入口**：[内部契约](INTERNAL_CONTRACT.md) · [架构与实现](ARCHITECTURE.md) · [演示脚本](DEMO.md) · [验收矩阵](ACCEPTANCE.md) · [原始工程框架](../工程框架/README.md) · [处理边界与交接流程](../处理边界与交接流程.md)。

---

## 9. 已知边界与诚实声明

- **不是通用程序分析器。** 支持的是有限但真实可复核的语言子集（详见各前端能力清单与 `snapshots.capabilities`）；循环、递归之外的控制流、动态分派、别名/并发、异常处理、未定义行为等多数情况保留为 unknown/partial，并列明原因与位置。**未知不等于无副作用**。
- **不执行目标程序，不做可替换代码。** 输出是分层阅读视图；没有生成可直接替换源码的等价证书。编译样本只生成制品用于静态对照，不链接、不运行。
- **值/状态版本当前只覆盖有限范围**：vg-1 处理入口函数自身符号路径上的寄存器、私有定长栈槽、位段来源与调用结果；内联被调函数由其各自入口记录，不做跨调用全局版本编号。仅按 `guards` 记录已执行路径；不含任意指针别名、堆对象、重叠字节重组、生命周期复用、并发/原子/易变/设备访问、循环合流或入口出口净变化（T29–T34 未运行，T11 仍只验属主身份）。
- **多归属只覆盖显式清单**：`ownership` 只编译 `ownership_files` 声明的逻辑组、成员、父子分组与路径说明，不从目录/调用/同名自动推断职责；模型/人工新用途应通过清单或后续编辑层写入，不能靠相似度扩散。撤销/更名在验收与浏览器测试中通过清单重建并核对状态完成，尚无独立的归属编辑/撤销 UI 与持久化审计流；Web 多路径导航已覆盖展开/折叠、面包屑切换、高亮与跨快照（按关系编号）恢复，但不提供拖拽编辑归属或注释撰写。归属路径边不是调用边、不新增调用点；严格层级环只针对逻辑分组关系，`CALLS/MAY_CALL/REFERS_TO` 环仍允许。未记录归属的快照返回 `not_recorded`，不等同于“没有上层”；显式跨视图共享证据会单列，不与同视图共享混算。
- **结构覆盖不等于语义覆盖**：自分析中 809 个函数仍为语义 unknown；新增的函数/方法/嵌套实体与调用边是语法层候选（`verified=false`），不是已证返回值/副作用/动态绑定。独立评审的“去注解后 0/9 两倍函数”仍保持弃答，尚无假设整数模式；数学结论继续依赖声明的类型前提。
- **T27–T40 是独立扩展目标**：当前 T27、T28、T30、T32 通过，T29、T31 部分通过，T33–T40 未运行，不计入通过数。T32 仅覆盖同一声明字段、普通整数、单一路径正常返回的三基准；可能别名只阻断无条件净变化。T29 的公共 `FieldAliasStore` 条件表/T32 对照与 T31 的公共 `LifecycleModel` 联合状态/重放/撤销已在合成输入上通过，但 Python/汇编前端尚未把别名、生命周期或布局证据接入快照/搜索/来源链路（T31 不再标“通过”，避免把模型层验收当成前端接入完成）。T30 仅覆盖小端普通非对齐栈访问，ARM64 常量基址在无 SP 具体值证据时保持未建模；分支合流/循环/事件留给 T33–T34；T40 未开展。
- **v0.6.2 首批边界（CA62-00–07）**：M1 仅对 `int/u32` 的普通 NUM 多项式恒等给出证明/具体反例/未决；M2 条件与蕴含、M3 Python/C/IR 语义与作用域、M4 状态/提供者/生命周期、M5 机器比较移位、M6b 定稿关系、M7 搜索/查询、M8 发布恢复与 M9/M10b 均未在本批完成。参考复测仍有 441 偏差（guards 288、machine 153）；旧 gate 39/110 仍为红；`core59` 全部与 `identity59` 余 11 项及 6 张数学表语义适配器为 `not_run`/外部参考，不计通过。旧库风险隔离是读视图隔离，原 SQLite 字节不改写，需按当前规则重建才能恢复证明资格；无 `analysis_version` 的人工合成夹具只有显式 `legacy_rule_unverified` 才自动隔离。未开展真实模型、外部大样本、真人效率或自动修改。
- **v0.6 首批边界**：B0–B4 第一批只建立内联预处理块与可恢复切片，未拆外部不可变分区文件（`partition_refs` 为空）；输入批次为中间态、不可作为完整快照发布，恢复通过游标继续而非合并为单份完整分析。Python 真实前端存储证据只覆盖普通整数对象字段的别名分支与直接字段返回，未知形参默认保留同址/分离两支；不产生真实对象生命周期/布局事件（T31 仍 partial），也未接入 T29/T31 全部前端。实际 C01–C07 记录以已建模范围为准（coverage 多为 partial，带 scope_closure 等缺口）；没有行为 `match`、影响 `impact`、差异 `diff`、变更保护 E01–E08；没有后台补义/模型调用，`internal_requests=0`；旧界面未接新查询协议。
- **跨文件范围有限**：只有显式 `from … import …` 顶层函数（含别名/相对导入）进入精确内联；不处理 `import a; a.fn()`、星号/重导出、属性方法、可变全局、继承/动态分派。源码哈希与制品哈希已强制核对，清单失配时隔离映射而不是恢复对应。
- **汇编范围有限**：只覆盖样本及同类编译器输出所需的 ARM64/x86-64 子集；移位/扩展按 32/64 位宽建模，`ror`、寄存器变量移位、预/后变址、FP/SIMD、原子、变参、全局数据访问、栈上传参、循环/递归等未建模或显式降级。无 listing 的独立汇编只有文件/行/序号位置，没有真实机器地址。
- **LLM 是可选辅助，不是事实来源。** 默认零请求；`scripted` 仅用于确定性验收；仓库未进行真实模型效果/成本评估，也未集成真实轨迹采集器或生产级虚拟机恢复。`evaluation.md` 的六组对照与降低时间/成本目标仍是待做实验，本轮没有相关收益结论。
- **CA62-08/09 当前边界（2026-12-27）**：搜索内部相容与独立守卫适配器均通过 729 对；CA62-09 完成有限布尔/整数边界条件的结构化假设、跨函数前提代入与 F02 写前/入口出口条件。只覆盖普通数学整数、受限假设语法、顺序路径；不同分支条件不一致或缺少 F02 的写操作不发布确定下降结论（`f02_withheld`/unknown）。未运行 CA62-10、其余数学表、真实模型/外部大样本；machine x86-64/ARM64 153 偏差、core59 与 identity 余项未修。当前证据见 [CA62-08/09 交付](v062/CA62_09_DELIVERY.md)。
- **性能与规模**：当前为本地单进程 + SQLite + 内存内索引/图遍历；示例工程（含 vg-1、多归属与 Web 证据）约 16 个输入、1908 个实体、151 条结论、5190 条关系，快照 JSON 约 7 MB，构建约 0.2 秒；21 个 Python 文件的真实工程约 3 秒。完整测试约 49 秒、独立复测约 25–30 秒；未针对百万行工程优化或分片，`limit`/图节点上限会显式标记截断。
- **对象布局**：按 `owner + field` 实体身份建模，不提供字节级布局/别名/偏移重叠图；跨 owner 同名字段不自动合并，T11 以此验收。
- 所有“已证”都限定于声明的数值域、前提与已支持语义；不把小型样例通过率外推为任意语言/真实虚拟化软件上的成功率。

---

## 10. 来源与致谢

- 原始工程设计：[`工程框架/README.md`](../工程框架/README.md) 及 01–09 章；边界实验：[`处理边界与交接流程.md`](../处理边界与交接流程.md)；调研：[`静态审查与代码简化调研.md`](../静态审查与代码简化调研.md)。
- 样本与实验继续保留旧原型 [`semantic_core/`](../semantic_core/)（Python/C/JSON 表达式分析、多项式比较）与 [`experiments/observations.py`](../experiments/observations.py)（固定栈 8 位全量穷举）。
- 汇编样本使用 Apple Clang 21.0.0 与 `otool` 生成；前端不依赖 Ghidra/LLVM MC（它们仅作为原设计中的选型建议，本实现未接入）。
- 本项目为独立实现，未复制第三方代码；设计讨论引用的外部项目/论文仅作为背景，详见原始文档中的链接。

MIT License · 2026 · C27ech
