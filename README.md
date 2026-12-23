# CodeAtlas · 跨语言静态代码搜索与语义传播工作台

**把「读不懂」，变成可核对的事实。**

CodeAtlas 不运行被分析的程序，默认不调用模型。它把源码、JSON IR、独立汇编清单与交叉编译制品放进同一张带版本、带类型、带证据的关系图：从一个词、一种行为或一个位置出发，给出**实际调用点 / 读写处、成立条件、证据来源、未解缺口**，并允许按需补充**带范围约束的候选业务名**。模型只能提交候选，不能改写数学事实；人工确认只表示显示偏好，不冒充已证。

> 面向「接手一段陌生代码」的场景：先看它凭什么这么说，再决定要不要相信。
> 设计规范来自 [工程框架](工程框架/README.md)；本仓库将其落成一个可运行、可测试、可回滚的本地工作台。

![CodeAtlas 总览](docs/screenshots/home.png)

**离线可用** · Python 3.9+ / 标准库 + `pycparser` · 前端构建产物已提交 · 26 项实时验收 **25 通过 / 1 部分 / 0 未通过** · 默认模型请求数 **0**

---

## 1. 一分钟上手

```bash
# 在仓库根目录；仅 C 前端需要 pycparser
python3 -m pip install -r requirements.txt   # 或使用已有环境

# 启动工作台：首次启动会自动导入示例工作区并发布 S1 静态快照
python3 -m codeatlas serve
#   → http://127.0.0.1:8765
```

要求 **Python 3.9+**。`web/dist` 已随仓库提供，启动不需要 Node。默认使用 `data/codeatlas.sqlite3` 持久化，模型 provider 为 `disabled`；开始使用时模型请求数为 0。可选参数：`--port 8765`、`--root <工作区>`、`--db <sqlite>`、`--config <json>`、`--no-seed`。

**只有修改前端源码时才需要 Node**（本仓库验证环境 Node 24 + pnpm 11）：

```bash
cd web
pnpm install
pnpm build      # 生成 / 更新 web/dist
cd ..
python3 -m codeatlas serve
```

不启动页面也可以直接用 CLI：

```bash
# 对单个文件做入口级静态分析（不写库、不执行目标程序）
python3 -m codeatlas analyze examples/dispatch.py --entry keep_effect
python3 -m codeatlas analyze dispatch.c --entry same_result --json
python3 -m codeatlas analyze examples/dispatch.py --entry external --assume rule=twice

# 构建、查询、验收
python3 -m codeatlas build --mode full
python3 -m codeatlas search "哪里会降低生命值？"
python3 -m codeatlas acceptance --verbose
```

> `analyze` 使用 `--entry` 指定入口（与 `sources...` 位置参数区分）。示例：`python3 -m codeatlas analyze examples/dispatch.py --entry keep_effect`。

---

## 2. 示例工作区里有什么

| 输入 | 作用 |
|---|---|
| [`dispatch.c`](dispatch.c) | 10 个 C 函数：`twice/bonus/sum`、通用 `apply`、`fixed/choice/external/same_result/split_choice/split_same`；`unsigned` 32 位域、函数指针回调。 |
| [`examples/dispatch.py`](examples/dispatch.py) | 同一组规则的 Python 版本，外加 `keep_effect`、`called_once`、`called_twice`、`square`；精确数学整数域。 |
| [`examples/logic.json`](examples/logic.json) | JSON IR v1 协议样例（可重放）。 |
| [`examples/health/state.py`](examples/health/state.py) | 合成状态场景：`PlayerState.field_18/field_24`、`InventoryState.field_18`；`clamp_sub` + `update_health` + `update_shield` + `update_inventory` + 界面线索 `health_bar` / `shield_bar`；`read_around_unknown` 验证未知写入后的读取版本。 |
| [`examples/probe.c`](examples/probe.c) | 32 位无符号域中 `2³¹·x·(x−1)` 的模恒等回归：现有系数规则尚未证明，保留条件并记录证明缺口。 |
| [`fixtures/asm/`](fixtures/asm/) | 由 Apple Clang 21.0.0、C17、`x86_64-apple-macos13` / `arm64-apple-macos13`、`-O0`/`-O2` 生成的 `.s`、`otool -tvV` 清单 `.lst`、Mach-O `.o` 与 `manifest.json`。生成脚本：[`scripts/build_assembly.sh`](scripts/build_assembly.sh)。 |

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
8. **看验收矩阵。** 打开「验收」：T01–T26 逐项给出 `pass / partial / fail`、可复核说明与能力边界；当前 25 通过、1 部分（T10 寄存器版本图，见 §6）、0 未通过。每项都能在测试或 CLI 中复跑。

> 复现命令：`python3 scripts/verify_all.sh`；也可从 `docs/DEMO.md` 查看逐条预期输出。

### 界面一览

| 总览 / 观察简报 | 证据化搜索 |
|---|---|
| ![总览](docs/screenshots/home.png) | ![搜索](docs/screenshots/search.png) |
| **局部关系图（入口条件分离）** | **命名传播与冲突处理** |
| ![关系图](docs/screenshots/explorer.png) | ![语义传播](docs/screenshots/propagation.png) |
| **模型补义任务与校验** | **四份编译构建对照** |
| ![模型补义](docs/screenshots/enrichment.png) | ![版本与构建](docs/screenshots/artifacts.png) |

---

## 4. 系统做了什么

### 4.1 输入与前端

- **Python AST 前端**：只读解析（`ast.parse`，不导入、不执行目标文件）；支持顶层函数、dataclass/类型注解字段、局部赋值/复合赋值、`if/else`、提前返回、三元、算术、比较/布尔、纯 `max/min/abs`、回调参数与入口绑定。循环/异常处理/动态分派等保留原文位置并标未知。
- **C 前端**：`pycparser` 受限子集；无预处理器；32 位 `unsigned` 按 2³² 取模；`_Bool`、回调 typedef、赋值、条件、返回、三元、简单结构体声明。未建模语法/类型错误局部化，不拖累其他函数。
- **JSON IR v1**：严格校验（版本、字段、类型、重复键、域），`int`/`u32`、`+ − *`、`if`、`let`、`call`、`unknown`；旧样例与接口兼容。
- **汇编前端**：静态解析并符号执行 Apple Clang 生成的 ARM64 与 x86-64 汇编子集；`otool -tvV` 清单真实地址与 `.s` 序列对齐；处理符号重定位（避免 ARM64 O0 `bl` 自环）、栈槽、位段/零扩展、条件选择/移动、直接调用、间接回调、尾转移、被调函数内联；未知指令/未闭合目标/递归/预算超限只影响对应函数/路径并保留诊断与已解析地址，不执行目标程序。

### 4.2 语义核心

- 路径敏感符号求值、按入口特化的跨函数内联；递归→保留一次不透明调用（`$rN` + partial）；条件合流保留每个分支的条件和效果。
- **B01–B10 风格严格化简**：常量折叠（按域取模）、单位元、`y−y=0` / `0×y=0` 但保留求值动作、同值相加转乘二、多项式规范形等价判定、条件表达式常量折叠、分支数值等价时只投影值并保留分支调用/写入、规则步骤与证据记录；未证明时保留原操作。
- **F02 钳位扣减**：识别 `max(0, old − d)` 写回，产出带条件与反例的 `strict_decrease` / `non_increasing` / `clamp_lower_bound` 结论；区分“非增”和“严格下降”，不把单次轨迹当全局。
- **读取版本**：每次环境读取产生新版本；`read_around_unknown` 两次读取在未知调用前后被保留为 `state.field_18` 与 `state.field_18#v2`，返回式不被错误折叠成 `0`。
- **证明缺口**：`examples/probe.c` 的 u32 模恒等不被现有系数规则合并；保留条件并记录 `proof_gap`（unknown），既不说相等也不说不等。

### 4.3 关系图、结论与证据

- 所有实体/操作/关系/结论都有稳定编号，位置支持源码行列、字节偏移与汇编制品地址；未解目标按位置单独建节点。
- 调用点按 `scope.entry` 分开保存条件与目标；`CALLS / MAY_CALL / TRANSFERS_TO / READS / WRITES / MAPS_TO / EQUIV_FOR / SIMILAR_TO` 覆盖源码、汇编与跨输入；未知目标不会连成共享枢纽。
- 结论记录强度（已证/条件成立/已观察/候选/未知/冲突）、量词、覆盖、前提、未知项、反例与规则来源；模型候选旁路存储，不改写事实层。
- 结构族区分**数值等价（仅 normal_return + 指定域）**与**行为模式候选**；相似对不授予等价/改名权限。

### 4.4 版本、增量与持久化

- SQLite 单文件；发布快照是不可变 JSON，活动指针可原子切换/回滚；失败重建不覆盖当前版本。
- 源函数按闭包哈希缓存，汇编按输入+签名哈希缓存；`增量重建` 只重算受影响闭包；验收 T22 证明改注释/前提后增量与全量规范化快照一致。
- 批注、任务、LLM 调用、观察记录与活动审计全部落库；批注按快照 seq 生效/撤销，历史可复核。

### 4.5 检索与阅读

- 意图解析（精确原文/符号、行为、调用路径、字段读写、推荐研究、架构/入口限定），返回可检查的意图/词项/过滤/覆盖说明。
- 召回渠道独立计数、分组（直接命中/条件/未知），证据强度优先于相似度；候选业务名只作别名，原名保留；没有候选名时，字段问题按数学行为兜底并声明业务名未知。
- 结果卡展示位置、主体、行为、依据、缺口；详情给分层阅读视图（原代码高亮、关系路径、结论证据/反例）；Explorer 给局部 SVG 图与同内容的可访问路径列表，不靠颜色单独表达不确定性。

### 4.6 有界模型补义与安全边界

- 支持 M01 模块概览、M02 实体命名、M03 函数/参数角色、M04 结构族差异、M05 冲突复核、M06 搜索解释；任务只带白名单字段与真实证据编号；默认 `disabled`。
- 可选 OpenAI 兼容远程接口仅在显式配置环境变量后启用，密钥不入库、不写日志；离线 `scripted` 提供确定性的验收路径（候选、弃答、拒绝、反例、冲突）。
- 校验器拒绝：任务/目标/类型不匹配、未知证据编号、虚构/不可见位置、越权 scope、重复/冲突命名、模型给整族命名；`always_decrease` 类断言一律给反例（`d=0`、旧值=0）；未核实断言不发布。注释/证据内的“忽略指令”只作为待分析材料，不会进入工具执行路径。
- 预算按快照计量；耗尽/禁用/失败/超时均不阻塞静态检索、阅读与验收；缓存任务不重复扣费。

### 4.7 汇编与跨架构

- 四份构建各自独立分析；实体编号含 `build_id`，真实地址只在所属构建内有效；`MAPS_TO` 依据 manifest 来源哈希+同名符号建立，不跨构建猜映射。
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

完整 26 项说明与证据见 [docs/ACCEPTANCE.md](docs/ACCEPTANCE.md)。摘要：

- **25 项通过**：实体/作用域身份、int vs u32、`keep_effect`、`called_once/twice`、条件目标保持、四入口隔离、特化前提、未知循环、同形字段隔离、值同效果异、命名传播范围、无界面线索弃答、虚构证据拒绝、递归终止、health→shield 撤销、观察与静态并存、三类检索、注入隔离、模型不可用/预算耗尽、增量=全量、固定栈观察项、模恒等证明缺口、未知写入后读取版本、静态零模型请求。
- **1 项部分通过 — T10 寄存器/栈槽值版本图**：汇编前端在符号求值内部已按定义更新寄存器/栈槽并驱动路径与转移；快照也保留每条指令的取值说明与真实地址。但“把同一寄存器的两次装入发布为两个独立图节点并显式连到各自使用点”尚未作为图谱实体输出，因此不标通过。它是下一步最明确的扩展点（见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) §11）。
- 除 T10 外，模型相关条目使用确定性脚本模型/离线校验器验证；**没有真实 LLM 准确率或成本数据**。固定栈解释器结果是 8 位有限模型穷举，不外推为通用虚拟机结论。
- 原有 `tests/test_core.py` 与 `tests/test_observations.py` 继续通过，旧 `semantic_core` 原型保持兼容。

本轮交付的自动化测试位于 `tests/`：`test_codeatlas.py`（语义引擎/快照/结构/图）、`test_api.py`（HTTP 全流程）、`test_asm.py`（39 项汇编地址与语义）、`test_search.py`（检索意图/排序/边界，73 项）、`test_enrichment.py`（传播/补义/校验/注入，62 项），加上原有回归基线共 **244 项**，当前全部通过。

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

也可以直接调用 API（完整契约见 [docs/INTERNAL_CONTRACT.md](docs/INTERNAL_CONTRACT.md) §8）：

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
  frontends/             Python / C / JSON IR 前端
  asm_frontend.py        ARM64 / x86-64 汇编静态语义前端
  engine.py              路径敏感符号求值、调用绑定、F02、证明缺口
  builder.py             快照构建：实体/关系/操作/结论/证据
  assembly_adapter.py    汇编结果 → 图、转移边、跨入口上下文
  structure_builder.py   数值等价族、行为模式族、相似对、枢纽
  graphview.py           局部关系图与可访问路径
  labels.py              命名候选传播、冲突冻结、撤销恢复
  enrichment.py          M01–M06 任务、Provider、校验与防注入
  search.py              检索意图、索引、召回与排序
  pipeline.py            输入发现、版本化分析缓存、构建
  store.py               SQLite 快照/批注/任务/观察/审计
  server.py              HTTP API、静态站点与 AppState
  acceptance.py          T01–T26 实时验收
  __main__.py            CLI（serve / demo / build / analyze / search / acceptance）
codeatlas.config.json    示例工作区配置
web/                     React + TypeScript + Vite 中文工作台（dist 已提交）
examples/                dispatch.py、logic.json、health/state.py、probe.c
fixtures/asm/            四份构建 .s/.lst/.o + manifest
dispatch.c               跨语言核心样本
scripts/                 汇编生成、验收导出、一键验证
tests/                   自动化与验收测试
docs/                    INTERNAL_CONTRACT / ARCHITECTURE / DEMO / ACCEPTANCE / screenshots
工程框架/                原始工程设计规范（保留，作为来源）
处理边界与交接流程.md     原始边界实验与设计说明
静态审查与代码简化调研.md 原始调研
semantic_core/           原始 expression 原型（向后兼容保留）
experiments/             8 位有限模型穷举实验
```

**文档入口**：[内部契约](docs/INTERNAL_CONTRACT.md) · [架构与实现](docs/ARCHITECTURE.md) · [演示脚本](docs/DEMO.md) · [验收矩阵](docs/ACCEPTANCE.md) · [原始工程框架](工程框架/README.md) · [处理边界与交接流程](处理边界与交接流程.md)。

---

## 9. 已知边界与诚实声明

- **不是通用程序分析器。** 支持的是有限但真实可复核的语言子集（详见各前端能力清单与 `snapshots.capabilities`）；循环、递归之外的控制流、动态分派、别名/并发、异常处理、未定义行为等多数情况保留为 unknown/partial，并列明原因与位置。**未知不等于无副作用**。
- **不执行目标程序，不做可替换代码。** 输出是分层阅读视图；没有生成可直接替换源码的等价证书。编译样本只生成制品用于静态对照，不链接、不运行。
- **T10 部分通过**：寄存器级版本节点尚未发布到图（见 §6）；领域内的“值流/转移/数值等价证明”仍可通过测试与图谱核对。
- **汇编范围有限**：只覆盖样本及同类编译器输出所需的 ARM64/x86-64 子集；FP/SIMD、原子、变参、全局数据访问、栈上传参、循环/递归等未建模，遇到时局部降级并保留诊断。
- **LLM 是可选辅助，不是事实来源。** 默认零请求；`scripted` 仅用于确定性验收；仓库未进行真实模型效果/成本评估，也未集成真实轨迹采集器或生产级虚拟机恢复。
- **性能与规模**：当前为本地单进程 + SQLite + 内存内索引/图遍历；单次约 100ms 构建当前示例；未针对百万行工程优化或分片，`limit`/图节点上限会显式标记截断。
- **对象布局**：按 `owner + field` 实体身份建模，不提供字节级布局/别名/偏移重叠图；跨 owner 同名字段不自动合并，T11 以此验收。
- 所有“已证”都限定于声明的数值域、前提与已支持语义；不把小型样例通过率外推为任意语言/真实虚拟化软件上的成功率。

---

## 10. 来源与致谢

- 原始工程设计：[`工程框架/README.md`](工程框架/README.md) 及 01–09 章；边界实验：[`处理边界与交接流程.md`](处理边界与交接流程.md)；调研：[`静态审查与代码简化调研.md`](静态审查与代码简化调研.md)。
- 样本与实验继续保留旧原型 [`semantic_core/`](semantic_core/)（Python/C/JSON 表达式分析、多项式比较）与 [`experiments/observations.py`](experiments/observations.py)（固定栈 8 位全量穷举）。
- 汇编样本使用 Apple Clang 21.0.0 与 `otool` 生成；前端不依赖 Ghidra/LLVM MC（它们仅作为原设计中的选型建议，本实现未接入）。
- 本项目为独立实现，未复制第三方代码；设计讨论引用的外部项目/论文仅作为背景，详见原始文档中的链接。

MIT License · 2026 · C27ech
