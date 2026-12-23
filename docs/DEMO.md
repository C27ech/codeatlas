# 演示脚本 · 从零到可核对的事实

> 面向第一次打开 CodeAtlas 的读者。全程离线；只有最后一步「可选的远程模型」需要显式配置环境变量。
> 假设当前目录为仓库根目录；访问地址 `http://127.0.0.1:8765`。

## 0. 启动与初始状态

```bash
python3 -m codeatlas serve
```

首次启动会自动读取 `codeatlas.config.json` 并构建、发布 `S1 初始静态快照`。

- 工作区：`CodeAtlas 示例工作区`
- 输入：13 个文件；71 个函数（源码 + 汇编）；109 个实体、276 条关系、144 条结论、420 个操作；4 个真实汇编制品
- 模型 provider：`disabled`，预算已用 0；模型请求数 0
- 已生成 7 个补义待办（M02×3、M01、M04、M03×2）；无批注、无业务名；一条明确标注“演示”的单次轨迹
- 验收矩阵：25 通过 / 1 部分（T10）/ 0 未通过

**预期首屏**：暖纸色编辑部式版面；顶部显示 `S1 / 当前快照`、`模型请求 0 / 20`；大标题「把『读不懂』，变成可核对的事实。」；下方快捷问题与统计。截图见 `docs/screenshots/home.png`。

## 1. 纯静态：搜索三种不同问题

在「搜索」页面依次输入（或直接打开对应 URL 编码查询）：

### 1.1 “哪些函数正常返回零但仍调用外部函数？”

- 命中：`keep_effect`（`examples/dispatch.py:37`）、`called_once`（`examples/dispatch.py:46`）。
- `keep_effect` 卡片：`条件成立 · 正常返回 0（以回调正常返回为前提）`；`flag` 为真时有且仅有一次 `rule(x)` 调用；缺口明确：回调目标、外部写入、异常与终止性未知。
- `called_once`：返回 0，保留一次 `rule(x)` 求值，并复用 `y` 两次。
- **不会命中** `called_twice`：它的返回值是 `($r1 - $r2)`，不能证明两次回调结果相同。

### 1.2 “正常返回结果对所有支持的输入均为 x 的两倍”

- 行为/数值等价查询会召回数值等价族：Python/IR 的 `twice`、`add_self`、`fixed`、`same_result`，C 的 `twice`、`sum`、`fixed`、`same_result`、`split_same`（`u32` 域），以及 O0/O2 汇编中模型化的结果 `(x * 2)`。
- `choice` 不在“恒等于两倍”结果里（它是条件结果 `flag ? 2x : x+10`）。
- 进入 Explorer / 搜索详情可看到：**等价结论只覆盖 `normal_return` 观察项**；`fixed` 仍调用 `apply`、`same_result` 仍有两条条件目标；路径和调用次数不被合并。

### 1.3 “哪里调用了 twice？/ 哪里调用了 apply？”

- 输入 `哪里调用了 twice`：返回条件调用点，如 `apply` 中由 `flag`/`!flag` 控制的实参回调；按入口分别显示；支持按构建（x86-64/ARM64 O0/O2）筛选。
- 输入 `哪里调用了 apply`：返回真实调用点（`fixed`/`choice`/`same_result` 等），不是 `apply` 自身定义；传入 `entry=O2` 的汇编查询返回 **0 条**，覆盖说明解释该优化版本已内联/消除 `apply`。

### 1.4 搜索“哪里会降低生命值？”（尚未补义）

- 结果 3 条：`update_health`（写 `PlayerState.field_18`）、`update_shield`（写 `PlayerState.field_24`）、`update_inventory`（写 `InventoryState.field_18`），均位于 `examples/health/state.py`。
- 解析面板显示：`intent=strict_decrease`，业务对象词“生命值”未找到独立映射；**仅按数学行为兜底**。
- 每条结论都写清：`严格下降（条件成立）当旧值 > 0 且 d > 0`；另有反例 `d=0`/旧值=0；从不表述为“每次调用都会下降”。这不是“玩家掉血”命名，只是“带下界的扣减”行为。

## 2. 观察一条条件路径（Explorer）

打开「代码与关系」，选择：

- 焦点：`examples/dispatch.py::same_result`；入口条件：`same_result`；深度：2；关系类型默认（调用/读写/转移）。

预期局部图（8 节点、7 边）：

- 焦点 `same_result` → 三元选择 `条件 flag`、调用 `apply((flag ? ...))`；
- 调用点 → `apply`（直接调用，已证）；
- `apply` 的 `rule(x)` 调用点分别以 `flag` / `!flag` 指向 `twice` / `add_self`（条件成立）；
- **不出现** `bonus`；可访问路径列表给三条：
  1. `same_result → 调用 apply … → apply`（已证）
  2. `same_result → … → apply → 调用 rule(x) → add_self`（条件 `!flag`）
  3. `same_result → … → apply → 调用 rule(x) → twice`（条件 `flag`）

把入口切换为 `fixed`：只剩 `fixed → apply → twice`，`add_self` 与 `bonus` 均不出现。把焦点切到 `asm:arm64-o2:same_result`、构建 `arm64-o2`：可见 `csel@0x58`、`br@0x60` 与条件尾转移目标，**无 `apply`**。

## 3. 模型补义演示（离线 scripted）

1. 打开「模型补义」。当前 provider 为 `禁用 · 零调用`，7 条待办按优先级排列。
2. 点击「直接切换为 scripted」或选中「脚本模型 · 确定性演示」后点「应用 provider 设置」。右上计数变为 `0 / 20`，provider=scripted。
3. 点击「运行脚本模型 · 3 条」，等待完成：
   - `task_0001 M02 PlayerState.field_18` → 已回应：候选 `health / 生命值`，别名 `生命值、血量`；
   - `task_0002 M02 PlayerState.field_24` → 已回应：候选 `shield / 护盾`，别名 `护盾、盾值`；
   - `task_0003 M01 health 模块职责概览` → 已回应：概览 + 主题词。
   - 其他 4 条保持待处理（可再点「运行脚本模型」运行；Inventory M02 会弃答）。
4. 展开 `task_0001`：
   - 可见证据 E1–E11，包括 `read_health_bar → health_bar` 独立线索、`update_health` 的旧值读取/调用/写回、F02 规则、对 `field_24` 与 `InventoryState.field_18` 的反例/对照；
   - 校验结果：接受候选名称；`always_decrease` 断言被拒并给出 `d = 0`（旧值 > 0 时不变）与旧值 = 0 反例；`strict_decrease` 条件断言被保留；
   - 模型调用日志新增一条 `scripted-v1` 记录，预算已用 3。
5. 再点「运行脚本模型」运行其余任务：
   - `InventoryState.field_18` 的 M02 → **已弃答**：“缺少独立界面/文档线索，不能仅凭相同扣减算法确定业务含义”；
   - M04 仅给共享说明与差异，不给整族名称；M03 只说明通用角色与参数场景。
   - 候选名称只新增 `health`（F18）与 `shield`（F24）；无任何名称写到 Inventory 或通用函数。

> 由于任务缓存，已回应任务再次运行不会重新扣预算；响应缓存命中显示 `requests=0`。

## 4. 命名传播、冲突与撤销

打开「语义命名」：

- 左侧字段索引：`PlayerState.field_18` 显示 `候选 health / 生命值`；`PlayerState.field_24` 显示 `候选 shield / 护盾`；`InventoryState.field_18` 仍是 `未命名 · 保持原名`。
- 选择 `PlayerState.field_18`，下方「传播范围预览」列出命中位置：
  - 读取 `state.field_18`（L30、L60、L73、L75 …）→ `field_label=候选 health`；
  - 调用 `clamp_sub(state.field_18, d)`（L31）→ 第一个实参 `候选 health（更新前值）`（通用函数/形参名不变）；
  - 写回 `state.field_18 = max(...)`（L32）→ `field_label=候选 health`；
  - 其他字段 `field_24`、`InventoryState.field_18`、通用函数 `clamp_sub` **没有**这些标签。
- 点击「用别名检索验证」→ 搜索“哪里会降低生命值？”：只返回 `update_health` 的写回点，标签 `候选 health`；详情说明“别名来自候选批注，不是事实”。
- 在字段 `PlayerState.field_24` 上测试冲突：
  1. 点「新建空白」，显示名填 `guard`、中文名 `守卫`，勾选至少一条证据，点保存。
  2. 出现冲突面板：「与现有生效批注冲突」——已有 `shield`。API 返回 409 `candidate_conflict`。
  3. 选择「允许冲突并提交」：新批注 `ann_0003 guard` 创建为冲突；`effective_labels` 中 `PlayerState.field_24` 的 `display_name=null`、`has_conflict=true`；`shield` 与 `guard` 都不再传播。
  4. 在右侧批注历史找到 `guard` 卡片，点「撤销」→ 确认对话框 →「确认撤销」。页面显示撤销后 `shield` 自动恢复为有效候选，`effective_labels`/操作标签/搜索别名同步更新；底部「撤销后残留检查」显示未发现 `guard` 残留。
  5. 本次操作不会删除数学结论：`update_shield` 的 `strict_decrease` / `non_increasing` 仍在；源码 `health_bar`/`shield_bar` 原文仍在。

## 5. 版本、增量与回滚

打开「版本与构建」：

1. 点「增量重建」→ 生成 `S2`；提示“复用 71，分析 0”（输入未变，全部命中缓存）；`S2` 成为当前；`S1` 保留在时间线中。
2. 在 `S1` 卡片点「设为当前 / 回滚」→ 确认 → 当前快照回到 `S1`；`health`/`shield` 批注在 `S1` 上有效（`valid_from_seq=1`，未撤销）。
3. 切回 `S2` 为当前。
4. 下方构建矩阵对照四份构建：`same_result` 的 O0 保留 `apply` 调用（汇编地址 `0xFE`/`0x134`），O2 只有条件尾转移（`0x7B`/`0x60`）；`split_same` 的 O2 直接算两倍（`0xB4`/`0x80`）。对象哈希前 12 位与文档一致。
5. 运行记录区展示 `run_demo_001`（演示轨迹：ARM64 O2、flag=true → twice），并说明静态目标集合仍为 `{twice, sum}`；可新增一条自己的观察记录（例如 flag=false 走 sum），它只补充该次观察，不压缩静态候选集合。

想从头再来：停止服务，删除 `data/codeatlas.sqlite3*`，重新 `python3 -m codeatlas serve`。

## 6. 验收阅读

打开「验收」：

- 总览 25 / 26 通过，1 部分通过（T10）；0 未通过。
- 分组查看「输入与图 / 数值与效果 / 调用与路径 / 补义与传播 / 模型与边界 / 版本与反馈 / 汇编与跨架构」。
- 每条给出实际计算结果与证据；T10 明确说明“寄存器/栈槽值在求值内部按定义更新，但未发布为独立图节点”，不冒充已通过。
- 右侧显示 API 健康、模式版本、来源哈希、能力边界（循环/动态派发/完整内存等未建模，未知不等于无副作用）。

## 7. 可选：真实远程模型

仅当你明确希望调用 OpenAI 兼容服务时：

```bash
export CODEATLAS_LLM_BASE_URL="https://your-endpoint/v1"
export CODEATLAS_LLM_API_KEY="sk-..."     # 不要写进仓库或截图
export CODEATLAS_LLM_MODEL="your-model"
python3 -m codeatlas serve
```

刷新页面后 provider 选择中的 `openai` 才可选。任务单仅包含固定系统指令、允许的 schema 与当次任务证据白名单；返回仍经同一校验器与候选层，不会直接写事实、工具或文件。仓库默认验证**不使用**任何远程模型。

## 8. 一键回归

```bash
./scripts/verify_all.sh
```

依次运行全部单元/集成/验收测试、检查 `web/dist`、演示 CLI 分析、在临时 SQLite 库上构建并输出 26 项验收矩阵。全程离线，不修改你的 `data/codeatlas.sqlite3`。
