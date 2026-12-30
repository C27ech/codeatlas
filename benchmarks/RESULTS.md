# CodeAtlas 公开跨语言与跨规模验证基准报告

> **项目状态说明**：CodeAtlas 与本验证基准均处于**持续维护与迭代开发阶段**。多语言局部容错解析、SQLite 流式索引压缩与面向 AI Agent 的输出表达密度都会随实测数据持续迭代。

本报告记录 CodeAtlas 主线实现（无私有数据、完全可复现）在公开开源代码库上的受控对照评测结果，覆盖 **Python + JavaScript 跨语言调用链** 与 **C# + JavaScript 小规模（S）→ 全量规模（L，23×）扩展性**，并首次引入**“彻底禁用 `files / grep / read` 的纯结构组（`atlas_pure`） vs 纯 Harness 原生源码组（`source_clean`）”**硬碰硬对照。

---

## 1. 评测协议与防记忆污染设计

- **评测环境与模型**：Python 3.12 + R3 局部容错主线内核；评测模型 `deepseek/deepseek-v4.1-flash-1214`（`temperature=0`，`max_query_turns=10`，`max_output_tokens=16384`，每组每题重复 2 次，共 18 场独立会话）。
- **防预训练记忆污染（Seeded Mutations）**：
  - 在带 `.codeatlas_mutation_sandbox` 标记的隔离沙盒中，以固定种子 `seed=20261228` 对关键阈值、批大小和异步延迟做受控变异（如 Frappe `bulk_workflow_approval` 阈值 `20/500 → 35/750`、`ToDo` 状态列表加入 `Archived`；OrchardCore `_retryAfter` `1h → 45m`、`Chunk(500) → Chunk(250)`、`UnpublishContentTask` 加入 `!content.IsPublished()`、`setTimeout` 设为 `180ms`）。
  - 每个任务同时设有 2 项否定安全（negation-safe）的预训练记忆/同名类混淆陷阱。
- **确定性门禁与防刷分统计（[`benchmarks/eval_core.py`](eval_core.py)）**：
  1. **纯磁盘对照隔离**：`source_clean` 使用纯文件系统工具 `PlainDiskSourceTool`（45 行统一窗口），彻底剥离 SQLite 与静态分析标签。
  2. **三道评分门禁 + 内容充分性区分**：答案涉及的源码位置必须在工具输出中曝光（Gate-1）、显式引用 `±6` 行内行号且剥离行号防数值假阳性（Gate-2）、命中关键语义与变异常量（Gate-3）；同时单列**证据内容充分命中数（`evidence_sufficient_count` / `structural_evidence_sufficient_count`）**，防止把“只触及行号”误算为“工具给出了足够内容”。
  3. **全工具唯一暴露源码行（`unique_exposed_lines_all_tools`）**：统一统计所有工具暴露过的唯一源码行，防止把原文塞进结构输出刷低 `read` 计数。
- **三组对照实验（`MainlineArmHarness`）**：
  - **`source_clean`（纯 Harness 原生组）**：仅提供基础文件系统工具 `files` / `grep` / `read`，完全无 CodeAtlas 索引。
  - **`atlas_pure`（纯 CodeAtlas 结构组，零裸读源码）**：**仅提供 `locate` / `inspect` / `trace` / `compare` 四原语**（附带 `ca-evidence-1` 条件/来源证据与 `context=0..3` 行微上下文），**彻底禁用 `files` / `grep` / `read`**，直接检验纯结构查询自身的信息完备度与 Token 效率。
  - **`atlas_guided_unified`（统一引导 + 局部补读兜底组）**：提供 CodeAtlas 结构四原语及局部 `read` / `grep` / `files` 兜底。

---

## 2. 公开语料与 R3 局部容错建库结果

相比 v1 历史基线，本轮使用 Python 3.12 与 R3 函数/块级局部语法容错（`python_recovery` + `cs_js_recovery`）重建索引，曾整文件丢失的样本已大幅恢复：

| 语料标识 | 开源仓库与固定 Commit | 语言 | 复制候选 / 入库文件 | 构建耗时 | SQLite 体积 | 提取实体 / 函数 / 操作数 | 局部容错恢复对比（v1 → 本轮 R3） |
| --- | --- | --- | ---: | ---: | ---: | ---: | --- |
| `frappe_crosslang` | `frappe/frappe` @ `bf9b89cd` | Python + JS | 193 / 193 | 9.46s | 64.01 MiB | 5,932 / 4,789 / 41,963 | `model/workflow.py` 从 **0 函数**恢复至完整入库（总函数 `4,506 → 4,789`） |
| `orchard_small` (S) | `OrchardCMS/OrchardCore` @ `9fe43a21` | C# + JS | 273 / 273 | 1.27s | 6.91 MiB | 2,609 / 1,331 / 8,126 | 整文件失败 **0**（局部块恢复 `partial_files=8`） |
| `orchard_large` (L) | `OrchardCMS/OrchardCore` @ `9fe43a21` | C# + JS | 6,292 / 6,254 | 37.21s | 162.62 MiB | 62,046 / 29,054 / 207,830 | 整文件失败从 **881 降至 1**（局部块恢复 `partial_files=129`） |

---

## 3. 18 场受控对照实验结果（v1.1：含 `atlas_pure` 纯结构硬对照）

### 3.1 按任务 × 实验组均值（每组每题 2 轮重复）

| 任务 | 实验组 | 核验通过 | 结构内容充分数 | 受控变异通过 | 记忆污染/陷阱 | 平均命令数 | 全工具唯一暴露行 (`read` 行) | 工具输出字符 | 平均有效 Token |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **T1 Frappe**<br>(193 文件, Py+JS) | `source_clean` | 11.00/12 (91.7%) | 0.00/12 | 2.50/3 | 0 / 0 | 48.5 | 1,205.5 (1,169.5) | 59,008 | 61,430 |
| **T1 Frappe**<br>(193 文件, Py+JS) | `atlas_pure` (零 `read`) | 10.00/12 (83.3%) | **11.00/12** | 2.50/3 | 0 / 0 | 104.5 | **438.5 (0.0)** | 157,759 | 149,777 |
| **T1 Frappe**<br>(193 文件, Py+JS) | `atlas_guided_unified` | **11.50/12 (95.8%)** | 0.50/12 | **3.00/3** | 0 / 0 | **44.5** | 1,132.5 (1,126.5) | 60,573 | **40,529 (-34.0%)** |
| **T2 Orchard-S**<br>(273 文件, C#+JS) | `source_clean` | 11.00/12 (91.7%) | 0.00/12 | **4.00/4** | 0 / 0 | **38.5** | 733.0 (713.5) | **48,402** | **35,747** |
| **T2 Orchard-S**<br>(273 文件, C#+JS) | `atlas_pure` (零 `read`) | 9.00/12 (75.0%) | **8.00/12** | 2.50/4 | 0 / 0 | 50.5 | **219.0 (0.0)** | 94,467 | 79,060 |
| **T2 Orchard-S**<br>(273 文件, C#+JS) | `atlas_guided_unified` | **12.00/12 (100.0%)** | 1.00/12 | **4.00/4** | 0 / 0 | 40.5 | 741.5 (731.0) | 63,410 | 43,206 (+20.9%) |
| **T3 Orchard-L**<br>(6,292 文件, C#+JS) | `source_clean` | **12.00/12 (100.0%)** | 0.00/12 | **4.00/4** | 0 / 0 | **36.5** | 798.0 (784.5) | **50,354** | **27,514** |
| **T3 Orchard-L**<br>(6,292 文件, C#+JS) | `atlas_pure` (零 `read`) | 10.00/12 (83.3%) | **11.00/12** | **4.00/4** | 0 / 0 | 71.5 | **304.5 (0.0)** | 129,600 | 100,459 |
| **T3 Orchard-L**<br>(6,292 文件, C#+JS) | `atlas_guided_unified` | **12.00/12 (100.0%)** | 1.00/12 | **4.00/4** | 0 / 0 | 51.0 | 1,029.0 (1,014.5) | 76,185 | 51,399 (+86.8%) |

### 3.2 三组全量汇总（每组 6 场，共 72 项核验点 / 22 项受控变异）

| 实验组 | 总核验通过 | 结构证据内容充分 | 受控变异通过 | 记忆污染 / 陷阱 | 均场唯一暴露源码行 | 均场工具输出字符 | 均场有效 Token | 单事实有效 Token | 工具命令分布 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `source_clean` (纯 Harness) | 68/72 (94.4%) | 0/72 (0.0%) | 21/22 (95.5%) | 0 / 0 | 912.2 行 | **52,588** | **41,563** | **3,667** | `read` 151, `grep` 61, `files` 35 |
| `atlas_pure` (纯 CodeAtlas) | 58/72 (80.6%) | **60/72 (83.3%)** | 18/22 (81.8%) | 0 / 0 | **320.7 行 (-64.8%)** | 127,276 (+142%) | 109,765 (+164%) | 11,355 | `trace` 237, `inspect` 118, `locate` 85, `compare` 13 (`blocked` 0) |
| `atlas_guided_unified` | **71/72 (98.6%)** | 5/72 (6.9%) | **22/22 (100.0%)** | 0 / 0 | 967.7 行 | 66,723 (+26.9%) | 45,044 (+8.4%) | 3,807 | `read` 168, `locate` 67, `grep` 12, `files` 7, `inspect` 7, `trace` 7, `compare` 4 |

完整逐场次与逐命令原始数据见 [`benchmarks/results/sessions.csv`](results/sessions.csv)、[`benchmarks/results/commands.csv`](results/commands.csv) 与 [`benchmarks/results/summary.json`](results/summary.json)。

---

## 4. 本轮实验暴露的核心结论（为什么 `atlas_pure` 对照至关重要）

把 Harness 的 `files / grep / read` 彻底拿掉、强制 Agent 纯用 CodeAtlas（`atlas_pure`）后，直接揭开了此前被 `read` 兜底掩盖的两个关键事实：

### 1. 纯结构索引已能承载 83% 以上的核心事实，且少暴露 65% 的源码行
- 在 **0 次 `read`、0 次 `grep`、0 次 `files`** 的前提下，`atlas_pure` 依靠 `locate / inspect / trace / compare` 让结构工具输出在 **60/72（83.3%）** 的考点上达到了**证据内容充分**（其中 6,292 文件的 `T3 Orchard-L` 两轮受控变异 **8/8 全部答对**，5 场会话拿到 `10–11/12` 核验分，且全场 `0` 记忆陷阱触发）。
- 同时，`atlas_pure` 均场仅接触了 **320.7 行**唯一源码行，比纯 Harness 组（`912.2` 行）**减少了 64.8%**。
- 另外在 `T1 Frappe` 上，随着 R3 恢复 `model/workflow.py` 入库，`atlas_guided_unified` 的核验分升至 `11.50/12`，有效 Token 较 `source_clean` 下降了 **34.0%**（`40,529` vs `61,430`）。

### 2. 揭穿“少读了 65% 源码行，Token 却暴涨 2.6 倍”的三个具体展示层/分页缺陷
此前在 `atlas_guided_unified` 中，模型用 `locate` 找到文件后立刻切回 `read`（`168` 次 `read`），掩盖了 `trace / inspect` 自身的输出膨胀问题。`atlas_pure` 的 453 条命令日志精确暴露出造成 `127,276` 工具字符（比裸读 912 行源码还长 2.4 倍）的三个工程缺陷：

1. **单函数 `trace` 的同行子操作拆分与上下文重复打印（首要膨胀源）**  
   直接 `read` 一个 55 行的 C# 方法（如 `ScheduledPublishingBackgroundTask.DoWorkAsync`）仅需约 **1,900 字符**；但对该函数执行 `trace DoWorkAsync context=3` 时，函数内 52 个子操作（同一行的多次属性 `read`、链式 `call`）每一条都独立打印长操作 ID、4 行证据字段及 **7 行互相重叠的 `context=3` 源码**，导致 55 行函数膨胀为上万字符并在第 5–6 个操作处触发 `3,200` 字符截断。
2. **`trace` 单实体翻页参数错位（`offset` vs `detail_offset`）引发大量无效重试**  
   当单函数 `trace` 被截断后，模型自然传入 `offset=3`、`offset=5` 试图翻看后续操作；但当前 `offset` 翻的是顶层实体行（单函数只有 1 个实体行），导致返回“无匹配项”（仅 `T3` 单场就出现 10+ 次 `120` 字符空翻页），迫使模型把同一个函数按 `kind=branch / write / call / read` 拆成 5–6 次重复查询。
3. **顶层匿名脚本与内嵌 Lambda 碎片化**  
   一个仅 **10 行（420 字节）** 的前端脚本 `audittrail-disabledcontent.js` 因由嵌套箭头函数构成，`trace` 文件节点本身返回 0 条直接操作，模型被迫对 `:<arrow_function@1:47>`、`...<arrow_function@8:81>` 连续发起 **7 次 `inspect`**（消耗约 **8,400 字符**，是原文件体积的 20 倍）才拼全 10 行逻辑。

> **下一步直接整改目标**：① 对函数/文件目标的 `trace` 按源码行合并同行子操作与重叠上下文（并自动汇总内部嵌套 Lambda），保证**任意函数/短文件的单次 `trace` 输出字符数严格小于或可控于其原始源码体积**；② 当 `trace` 命中单一目标实体时，将 `offset` 自动路由至内部操作分页（`detail_offset`），消除空翻页重试。修完这两项后直接重跑 `atlas_pure` vs `source_clean` 检验 Token 降幅。

---

## 5. 本地复现方法

```bash
# 1. 运行基准评分器、固定位置充分性与局部修改套件单测
python3 -B -m unittest tests.test_public_benchmark tests.test_ai_tool_guide -v

# 2. 使用 Python 3.12 运行三组受控对照基准（source_clean vs atlas_pure vs atlas_guided_unified）
python3.12 -B -m benchmarks.run_public_benchmark \
  --frappe-repo /path/to/frappe \
  --orchard-repo /path/to/OrchardCore \
  --work-dir /tmp/codeatlas_bench_work \
  --out-dir benchmarks/results \
  --arms source_clean atlas_pure atlas_guided_unified \
  --reps 2 --workers 4 --max-turns 10 --max-output-tokens 16384
```
