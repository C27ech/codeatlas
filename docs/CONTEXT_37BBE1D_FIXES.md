# CodeAtlas · context-37bbe1d 执行上下文身份修复

基线：`37bbe1da2f878444265491398f036bc3f750274c`（`ca-2026.12.12`）；本次分析版本 `ca-2026.12.13`。设计依据为本地 `docs/review/context-37bbe1d/` 独立审计报告与 `handoff.md`（审计材料保持原样、不纳入提交）。

## 结果

| 检查 | 基线 | 修复后 |
|---|---:|---:|
| `docs/review/context-37bbe1d/review.py --check` | 21/56 | **56/56** |
| `docs/review/context-37bbe1d/accessors.py --check` | 56/72（16 反例） | **72/72 exact，0 contradiction** |
| `docs/review/context-37bbe1d/validator.py --check` | 5/18 | **18/18** |
| `context-37bbe1d/http_probe.py` | 两处入口偏差 | **4 项全部 `correct`，模型调用 0** |
| `docs/review/preprocess-a983770/review.py --check` | 64/64 | **64/64** |
| `docs/review/preprocess-a983770/validator.py --check` | 21/21 | **21/21** |
| 自动化测试 | 409/409 | **417/417**（新增 `test_context_audit.py` 8 项） |

工作负载（现有 `preprocess-a983770/workload.py`）：当前源码 1,118 个函数全部有 C01/C03/C05/C07 检查、函数包、usage 与 impact_base，共 6,976 条检查，全部为 `partial` 覆盖并保留缺口；固定旧源码对照见独立审计 README。未运行真实 LLM 成本/读者实验或外部大型汇编样本。

## 统一身份规则

- **静态实体/操作**：保持原有 `entity_id / operation_id` 与源范围；操作属主只说明定义位置，不再被当作执行入口。
- **分析入口与条件**：`storage_evidence` 每条分支带规范 `entry_id` 与 `guard`；同一 helper 在 `probe`、`one`、`two` 等不同入口/条件分析下生成各自分支、上下文 ID 与读取/提供写归因。`alias_assumptions` 以规范 `fn:path:name` 隔离；短名在同名多函数间歧义时显式 `ValueError`，不广播到两个文件。
- **调用实例/读写事件**：`storage_evidence` 的 `states` / `read_results` 规范登记包含分析入口、条件、调用者、事件序号与位置；`provider_state` 与 `read_result` 标识符纳入入口身份，碰撞时构建直接报错，不再静默覆盖。`provider_event` 与真实写操作按 path/function/line/col 交叉绑定。
- **函数出口**：跨 helper 调用仍从入口求值器获得真实分支返回结果；helper 内联 trace 的所有字段读取归属当前分析入口并逆查真实提供写。`return p.n`、`get(p)`、`relay(p)` 三种层级的普通整数读写样例全部与独立 oracle 一致（0/1/2 层各 24/24 exact）。
- **跨文件同名类型**：缺少等价证据时不合并类型；对应分支带 `unmodeled/cross_file_type_identity`、provider 为空、局部 `partial`，函数撤销无条件数值证明并附诊断，构建不失败。
- **多对象参数**：三个及以上对象参数暂不精确枚举别名，撤销无条件数值证明并标记 `partial`；不再发布错误全称数值 claim。

## 查询范围与路径

- `entry_id` 统一解释为“以此函数为入口的分析事件”；关系 `scope.entry`（以及汇编 `FLOWS_TO` 的 `scope.function/entry`）过滤所有 walk 边。`other/alpha/beta/via/fetch` 的 READS/in 与 inspect 事件入口各恰为一次；`scope.entry_id` 必须为函数，`guard_ids` 必须为已登记 guard，不能传实体/操作/关系。
- `walk CALLS/out` 返回真实被调函数为 `id/target`，原调用操作保留在 `source/span`；共享读操作按入口上下文区分。
- `scope.path_edges` 必须逐边存在、属于 `view_id`、相邻边首尾相接并连到 seed；不连续路径拒绝。左右归属路径分别只返回对应上层，未指定路径时保留两个上层。
- `scope.guard_ids` 对 inspect 证据按分支过滤；同址/分离互斥 guard 同时请求显式 `invalid_query`；单 guard 只返回对应分支。写操作 inspect 输出 `provider_consumers`（读取结果 ID、读取操作、guard、入口、状态），支持从提供写到消费读取/条件反查。
- 两个模块同名函数导致关系短名入口歧义时，作用域 walk 拒绝并返回 `ambiguous_entry_scope`，不混合两个文件。

## 真实断点恢复、失效与路径预算

- `manifest.next_cursor` 为自描述 `prep-resume-1` 状态：绑定 snapshot/input digest/analysis/rules/template/requirements、下一个主体索引、已推导检查记录与已发布数量。每页只对尚未推导的主体调用 `derive_checks`；已完成任务随游标恢复，不再重算。四函数 16 检查、每页 4 项、每页新进程：发布 4/8/12/16，四页结束，无第五页，16 个任务各推导一次，末页等于全量。
- 输入/版本/模板/假设变化时旧游标被拒绝（`ValueError`）；构建失败不产出推进后的游标；只读查询不推进队列（已有回归）。
- 路径枚举按每个 reader 128、总计 512 的预算；超出时 `paths_truncated/truncated` 为真，`frontiers` 含 `path_budget_truncated/total_path_budget_truncated`、缺失调用者与续查位置；50 个调用者全部保留。递归按 visited 集合保留回边，不展开无限路径。
- `diff_preprocess` 保留直接读取摘要原义，新增基于 usage 投影指纹的依赖失效：新增直接读者、上游转调者、写入者使字段失效；无关新函数不使该字段失效；返回 `invalidated_subjects` 与 `dependency_changed_subjects`。

## 发布校验

`validate_preprocess` 在原有结构/端点/副本检查上，新增以真实操作、图和 derive 结果为依据的校验：

- 要求预处理发布带有 `storage_evidence`；校验根、usage、packet 副本与 `states/read_results` 一致，提供写操作的值/新值与分支、状态、storage_value 对齐（参数化符号写不做字面比较）；缺失存储块拒绝。
- 函数 `result`、`normal_return` 条件/无条件 claim 必须与 `branch_results` 的 guard/值一致：错误实体结果、错误 claim 值、把同址证明挂到分离条件、同步篡改全部副本的读取值（真实写操作仍为原值）、同步篡改 `branch_results` 均被拒绝。
- 全量发布要求所有函数/字段有材料包，函数有 C01；packet 只能引用本主体的有效检查，禁止跨主体交换检查或缺失材料包。
- `impact_base` 逐函数对照真实 CALLS 目标、写操作、claim 与开放前沿；错挂调用、悬空调用被拒。`owner_by_op` 对照操作真实属主；`usage.event_refs` 对照 `field_traces`；`known_chains` 对照调用图重算；丢弃 caller 上下文或依赖上游被拒。
- 损坏候选在 Store 事务切换前拒绝，旧 current 与内容保持；正常候选继续发布。

## 保留边界

- T29/T31 仍为 `partial`（真实前端生命周期/布局事件未接入）；扩展矩阵仍为 4 通过 / 2 部分 / 0 失败 / 8 未运行。
- B5 行为 `match/impact/diff`、变更影响结论与维护闭环尚未实现/发布；本轮只让影响基础和上下文一致，可开始准备 B5 测试输入。
- 新结构化查询页面尚未接线；旧页面/WebKit 8/8 保持。
- C01–C07 对已建模主体保持 `partial` 与范围缺口，不宣称全工程覆盖闭合；真实 LLM 成本、读者效率、外部大型汇编样本未测。
