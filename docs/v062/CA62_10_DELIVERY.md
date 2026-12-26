# CodeAtlas · CA62-09 复审修复合并与 CA62-10「调用实例、写前来源、链式比较与前端推进」交付

**起点** `85bae76142da583933e2415c34c194ac30e20e98`  
**复审七文件合并提交** `31f393852fc8f800b900c07b127c9fce1a631319`  
**CA62-10 / A–D 产品代码提交** `00ed7e3a878d76b06dd502edc3074bcf1f6ef41a`（分析版本 `ca-2026.12.16`，规则 `rules-v0.4`）  
**范围** 独立保留并提交复审者七个文件及新回归；完成 A 调用实例身份、B 写前值来源、C 链式比较；推进 CA62-10 的整数内建 `abs`/双非/前端区分与 preflight10。未宣告完整 M3/CA62-10 全批、CA62-11 或完整 CA62 放行。

## 1. 复审七文件（原样保留独立提交 `31f3938`）

| 文件 | 合并内容 | 复核 |
|---|---|---|
| `codeatlas/__init__.py` | `ANALYSIS_VERSION=ca-2026.12.16` | 旧 `.15` 快照隔离 |
| `codeatlas/conditions.py` | 边界/时间/路径身份、空世界与约束保留、业务显示不参与推理 | 独立 `bounds.py --check` 12544/0 |
| `codeatlas/engine.py` | 路径专属写入保留、回调/未知效果/版本来源边界、类型化条件 | 独立 `review.py` 分支 8/8 |
| `codeatlas/builder.py` | entry_exit 保留路径模型与 guard、混合回调写前来源不继承首路径 | 独立 `review.py` 分支 8/8 |
| `codeatlas/condition_audit.py` | 常量省略必须真为常量、不得以角色名冒充 | 条件审计通过 |
| `scripts/ca62_09_collector.py` | 输入证据重放（`--validate-evidence` 从输入重新采集）、来源/路径保护 | 10 类证据破坏全拒 |
| `tests/test_ca62_09_review.py`（新增） | 9 项复审回归 | 保留并增补链式/提供者更新，共 10 项 |

复审本地最终归档 **504/504**；其首次本地运行 503/504 的唯一失败为语法分析 1.610s 超 1.5s 门槛，单独复跑三次及同归档复跑 504/504 通过。保留耗时波动记录，不声称稳定性能余量。完整测试最终与干净归档均为 **518/518**（495 + 复审新 9 + 增补 1 + 本轮新 13）。

## 2. 任务 A：调用实例身份与共享调用点

### 实现

- **静态调用点**：`call_site` 含所属函数定义实体 ID、相对路径、完整起止行列、`node_ordinal`、被调表达式摘要和 `callsite:...` 内容 ID。同一源码调用点跨入口分析保持同一 static ID。
- **运行调用事件** `call_events`（`ca62-call-event-1`）：每次实际分派产生独立 `callinvoke:...` ID，哈希输入含入口、父调用事件、调用点、目标绑定、深度及路径专属出现序号；路径 guard/assumptions 区分同语法点的不同路径。相同实参连续调用、同一行两个调用、不同入口经过同一 helper 到同一调用点均各自成事件。
- **显示与身份分离**：`display_chain`/`call_chain` 保留读者可见的 `charge->need`；`call_instance` 为运行事件 ID，同时记录 `call_site_id`、`parent_call_event_id`、`target_binding`、`parameter_slots`、`contract_assumption_ids`。`display_chain` 亦挂到合同假设。
- **参数代入按槽位**：事件 `parameter_slots` 存 callee 形参槽、名称、类型、实参 typed term；调用方/被调方同名或异名均按槽位映射，合同假设的 `parameter_bindings` 必须与事件槽位一致。`-d` 仍得到 `-参数 d ≥ 0`。
- **递归/预算截断**：实际尝试时保留 `recursive_call_opaque` / `inline_budget_exceeded` 事件与原因，不因未内联丢弃。
- **反查与校验**：内联字段读、分支/断言路径假设、F02 条件 binding 可带所属 `call_event_id`；快照/证据校验检查事件唯一性、父子存在、callsite/target/槽位/合同链接。互换事件前提关联或参数槽会被 `condition_audit` 与证据重放拒绝。
- **采集器**：行证据 `call_instances` 只列已登记事件 ID，并附 `call_events` 可反查；证据组保存全部事件，深校验从源码重建比对事件一致性。

### 复核

- 两次跨行调用：2 个不同 callsite + 2 个不同 `callinvoke`；行 9 / 行 10；两份 `call_pre` 分别独立 ID、条件 `参数 d ≥ 0` 与 `-参数 d ≥ 0`。
- 同一行 `need(d); need(-d)`：2 个 callsite、2 个事件；篡改事件参数槽/假设事件关联被拒。
- 同一语法点 `mid->need` 由 `mid`、`charge_a`、`charge_b` 三个入口分别分析：**1 个静态 callsite，3 个不同运行事件**。
- 递归 `f -> f` 保留 `recursive_call_opaque` 事件与原因，函数结论未误证。

## 3. 任务 B：写前值来源与逐路径求值

### 实现

- 引擎在 F02 检测时为每个路径的 `field_read` binding 生成 **typed prewrite provider**（`ca62-prewrite-provider-1`）：
  - 记录入口、所属函数、路径 guards/assumption IDs、读 binding ID、字段位置/属主/对象、`read_seq`、`read_version`；
  - 在该路径**自身**的字段事件序列中，于目标读之前寻找最近的直接写：
    - 入口初始值 → `kind=entry_field`；
    - 直接写入的 RHS 可表示为常量/参数/一元负/加减乘的 typed value term（不引用字段读）→ `kind=write`，记录写事件 ID、行列、写前/写后版本与 value term；
    - 未建模表达式、字段间读取、未知回调、可能别名写且未被后续直接写覆盖 → `status=unresolved` + 具体 reason。
  - 未知调用后被后续显式直接写覆盖时，以覆盖写为来源；在最后一次写之后出现回调/未知效果则弃答。
  - **不执行或重构 `max(0, old-d)`**：来源恢复只允许对直接写入的简单 typed term 做常量/参数算术求值，禁止字符串 `eval` 或整条公式重算。
- provider 同时写入写操作 `f02.path_models`、claim `structured_condition.prewrite_provider` 与各路径模型；`path_models` 按路径保留自身 provider，审计核对 provider 与 binding 元数据、写事件存在/位置/类型、value term 形状。`proof_material_digest` 纳入 `call_events`。
- 采集器重写为**逐条路径模型**求值：
  1. 先以该路径自己的 typed assumptions 和 binding 判可行性；明确假即不可行，不可解析/opaque 即未决；
  2. 可行的路径用**自身** `full` 的 binding 与**自身** provider 求值；绝不套用第一条路径的 binding/读版本；
  3. 一条可行路径未决即整行弃答（不忽略坏路径）；多条可行路径结果冲突也弃答；
  4. 证据保存每路径状态、条件 ID、prewrite provider、binding 值/来源、可行数；validator 对每行逐路径重算并核对值、路径状态、绑定/调用实例。
- 保留历史比较与写前比较区分：`old=t.fuel` 先捕获、后覆写字段时，`captured_read` 与 `pre_store_value` 不混用；采集器只对发布为 `pre_store_value` 的 claim 出写前比较，捕获旧值/未知回调不伪作当前写前值。

### 实测（收集器与证据）

- `if a: t.fuel=0`：a=true（d=1,h=10）写前实际为 0 → `(non_increasing=true, strict_decrease=false)`；a=false 写前仍为入口 10 → `(true,true)`。`if a: t.fuel=-1`：a=true → `(false,false)`；a=false → `(true,true)`。
- `if not a` 反写分支、`z=0; t.fuel=z` 中间变量改名、写后插入未使用读取 `v=t.fuel` 均得到相同结果；两个路径模型的 provider 类型分别保留为 `write` 与 `entry_field`。
- 真回调 `hook:'Rule'`：回调后直接读字段再写、显式写 0 后再回调、字段间加一写入、捕获旧值后覆写 → 无法恢复/比较基不同 → 两谓词均 `null`（证据通过校验）；回调后显式写 0 再计算时由覆盖写恢复，结果 `(true,false)`。
- 采集器 520 行输入仍 **observed 520 / missing 0 / oracle counts.match 1040 / passed=true**；证据 `{"status":"pass","errors":[]}`，11 组 build/reopen 与搜索一致。
- 证据篡改重放：翻转行值、改参数、删谓词、重复 ID、修改事件槽/绑定等均被内部+源码根+输入重放拒绝。

## 4. 任务 C：链式比较与假设联合可行性

- `conditions.parse_condition_text` 对纯操作数链式比较 `a < b < c` 建立**相邻比较的合取**并共享中间操作数 binding；`-10 < d < 0` 解析为 `compare(d) ∧ compare(d)`，同一 `d` binding ID。任一段出现调用、属性、`is`/`in` 等不支持形式则**整条为 opaque**，不做部分化简。
- 整数边界求值/蕴含支持链式条件；新增保守 `condition_feasibility`：DNF 每个合取按 binding 区间/否定约束判可行，支持 bool 域 0..1、常数比较、未知/opaque 返回 `None`，不冒充完整求解器。
- 显示省略只可采用**受支持的联合前提**且联合可行时；同一入口多条独立前提联合矛盾（如 `@pre d>=0` + `@pre d<0`）时不得用它们省略要求，显示保留 `d ≥ 0`；未解析的 opaque 义务继续登记于 assumptions 并阻止具体行求值。与既有健康示例兼容：无关注释性模块假设不阻断由明确 `@pre d>=0` 支持的省略，但 `abs(d)>10` 等 opaque 入口义务仍使采集器弃答。
- 链式助记合同：`need(-d)` 遇到 `@pre -10 < n < 0` 实际为 `-10 < -参数 d 且 -参数 d < 0`；d=1 时合同成立、写前条件成立 → `(true,true)`；d=-1 时合同不成立 → `(null,null)`。
- 独立 `bounds.py --check`：**12544 检查、56 原子、50 世界、0 errors**（必要保留 9712 / 不可行保留 944 / 合法省略 1888），与复审基线一致。
- 独立 `review.py --check` 最终退出 0：**分支 8/8、行 18/18 全精确（wrong/error/abstain 均 0）、validator 10/10、调用实例 2 个且不重复**。

## 5. CA62-10 推进（preflight10 与前端内建）

- **整数内建 `abs`**：仅在确定命中未遮蔽内建整数时，`abs(-x)` 规范化为 `abs(x)`（幂等 `abs(abs(x))→abs(x)`），绝不化简为 `x`，不假设 `x≥0`。`gap(x)=abs(-x)-x` 结果由旧 `unknown` / `(abs((-x)) - x)` 变为 **`proved` / `(abs(x) - x)`**，实体 modeled。
- **遮蔽与未解析区分**：局部同名 `abs` 解析到本地函数（返回 5）；显式导入且解析到模型时使用被导入函数（`x*x`）；显式导入但未解析（`from nowhere import abs`）登记外部/未解析调用，结果 `$r1`、状态 `partial`，不再误当内建；真正未绑定同名才走内建。
- **双非**：`not not x` 保留真值转换 `(!(!x))`，不返回原值 x；用于减法保留 `bool_as_int((!(!x)))` 与 `proof_gap`，不凭数值域当普通多项式化简。`norm(2)` 语义为 `1-2=-1`，不进入恒零集合。
- **正常返回/搜索/重开**：`preflight10.py` 重开后 `equal=true`；只有 `zero` 进入正常返回恒零已证搜索（`zero: proved 0`）；gap/norm 的 `normal_return` claim 值分别为 `(abs(x) - x)`、`(bool_as_int((!(!x))) - x)`，均不标 `returns_zero`。
- **弃答/异常未决**：未绑定局部名（局部赋值前读取同名）返回 `unknown` 且记录“未绑定的名称 x”，不回退全局值/不证明为 1；缺失外部调用返回 `partial`/`$r1`，不是 proved zero。
- **已发生事件**：回调/前置字段路径事件、递归调用事件、调用点与写前 provider 均保留在快照/证据；未把内建 `abs` 的语法索引占位当作未解析用户依赖（`proof_finalize` 排除此类纯内建结构占位）。

## 6. 验证与回归

| 检查 | 基线 | 最终（代码 `00ed7e3`） |
|---|---:|---:|
| 干净归档完整单测 | 复审 504/504 | **518/518，0 error / 0 failure / 0 skip** |
| 本地完整单测 | 复审 504/504 | **518/518** |
| 独立 `bounds.py --check` | 12544 / 0 errors | **12544 / 0 errors** |
| 独立 `review.py --check` | 退出 1：分支 8/8、validator 10/10、行 15 exact + 3 abstain、调用重复 | **退出 0：分支 8/8、行 18/18 exact、validator 10/10、调用不重复** |
| `preflight10.py` | gap unknown；norm/zero proved；仅 zero 搜索 | **gap proved `(abs(x)-x)`；norm/zero 保留；仅 zero 搜索；equal=true** |
| oracle09 原 520 | 520 / 1040 match | **520 / match1040 / passed=true；自检控制 true、5 变异拒绝** |
| 证据重放/校验 | pass | **pass（11 组、逐路径重算、调用事件图通过）** |
| CA62-08 review / formulas / guards | 4+12+12+18；4096对0；729/729 | **保持** |
| R1 31 / 48+HTTP / 50 / 旧114 / 576 | 全过 | **31 / 48+3 / 50 / 114 / 576，全部保持** |
| `参考复测.py` / identity | 153（仅 machine）/ 49/59 | **153 / 49/59，保持** |

- 新增 `tests/test_ca62_10_delivery.py` 13 项：调用事件独立/同点跨入口/递归、事件槽与证据篡改、分支/else 反写/中间变量/未用读取 provider、回调/不支持提供者/保留旧值、链式解析/求值/助记合同、联合矛盾/opaque 义务、preflight10/遮蔽/双非/未绑定/未知返回。
- 更新 `tests/test_ca62_09_review.py` 中被本轮能力接管的旧预期：显式写 0/-1 从“必须 abstain”升为真实 provider 结果 `(true,false)/(false,false)`；链式合同从 opaque 升为 typed 合取精确求值（不支持操作数仍 opaque）。保留所有其他复审断言，并新增 1 项链式测试。

## 7. 边界与未完成

- **CA62-10 仅为该批预检与内建/前端切片**：未完成整章 M3.1 的所有作用域/重复定义/异常出口/短路副作用/别名/C/JSON IR 项，未运行 CA62-11–15；不把 preflight10 通过写成完整 M3 或完整 CA62-10 放行。
- 写前 provider 仅覆盖直接写入的常量/参数/简单算术 typed term；字段间依赖、`max`/调用/复杂表达式写入返回 unresolved 并弃答，不猜。多条可行路径结果冲突/未知/opaque 均保守弃答；采集器只求 `pre_store_value`，`captured_read` 保留为独立证据类别。
- 链式比较只解析无副作用纯操作数；函数调用/属性/动态类型/带副作用比较整条 opaque；整数区间可行性不是通用 SMT，不覆盖浮点/模回绕/任意算术理论。
- 旧的 machine 153 偏差、core59、identity 余 10 未修；真实模型、外部大样本、自动修改未运行；WebKit 本轮未改 UI，沿用上一轮原时限失败/放宽诊断记录，不重新宣称通过。
- 历史 `工程框架/**`、参考答案、`docs/review/**` 与既有交付报告均未修改；本报告与证据独立新增于 `docs/v062/CA62_10_DELIVERY.md`、`docs/v062/ca62_10/`。

## 8. 复跑入口

```sh
C=00ed7e3a878d76b06dd502edc3074bcf1f6ef41a
R=docs/review/ca62-09-85bae76
OUT=$(mktemp -d); mkdir "$OUT/clean"
git archive "$C" | tar -xf - -C "$OUT/clean"
(cd "$OUT/clean" && python3 -B -m unittest discover -s tests -q)                 # 518 OK
python3 -B "$R/bounds.py" --check                                                 # 12544 / 0 errors
python3 -B "$R/review.py" --check                                                 # exit 0: 8/8, 18/18, 10/10, calls unique
python3 -B "$R/preflight10.py"                                                    # gap proved abs(x)-x; only zero search
python3 -B scripts/ca62_09_collector.py \
  --input docs/review/ca62-08-fa49187/inputs09.jsonl \
  --output "$OUT/observed09.jsonl" --evidence "$OUT/evidence09.json"
python3 -B docs/review/ca62-08-fa49187/oracle09.py --candidate "$OUT/observed09.jsonl"
python3 -B scripts/ca62_09_collector.py --input docs/review/ca62-08-fa49187/inputs09.jsonl \
  --output "$OUT/unused.jsonl" --validate-evidence "$OUT/evidence09.json"
```

证据目录 `docs/v062/ca62_10/`：`review-result.json`、`bounds-result.json`、`preflight10-result.json`、`reviewer-*.log`（基线/耗时记录）、`observed09.jsonl`、`evidence09.json`、`oracle09-result.json`、`oracle09-selftest.json`、`evidence09-validation.json`、`520项结果.csv`、`clean-suite.log`、`local-suite.log`、`reg-*.json`、`summary.json`。
