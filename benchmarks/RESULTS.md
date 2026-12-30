# CodeAtlas 公开跨语言与跨规模验证基准报告

> **项目状态说明**：CodeAtlas 与本验证基准均处于**持续维护与迭代开发阶段**。语言前端（Python / C# / JavaScript / GDScript / C / 汇编）、SQLite 流式索引压缩与面向 AI Agent 的结构化引导策略都会随后续版本持续演进与优化。

本报告记录 CodeAtlas 主线实现（无私有数据、完全可复现）在公开开源代码库上的受控对照评测结果，覆盖 **Python + JavaScript 跨语言调用链** 与 **C# + JavaScript 小规模（S）→ 全量规模（L，23×）扩展性** 两个维度。

---

## 1. 评测协议与防记忆污染设计

- **评测模型**：`deepseek/deepseek-v4.1-flash-1214`（`temperature=0`，`max_query_turns=10`，`max_output_tokens=16384`，每组每题重复 2 次，共 18 场独立会话）
- **防预训练记忆污染（Seeded Mutations）**：
  - 在独立沙盒副本（带 `.codeatlas_mutation_sandbox` 安全标记）中，以固定种子 `seed=20261228` 对关键常量、阈值、批大小和异步延迟做受控变异（例如 Frappe `bulk_workflow_approval` 阈值 `20/500 → 35/750`、`ToDo` 状态列表加入 `Archived`；OrchardCore `_retryAfter` `1h → 45m`、`Chunk(500) → Chunk(250)`、`setTimeout` `100ms → 180ms` 等）。
  - 每个任务同时设有 2 项否定安全（negation-safe）的记忆污染/同名类混淆陷阱。
- **三道门禁确定性评分（`benchmarks/eval_core.py`）**：
  1. **Gate-1（证据曝光 `exposed`）**：答案涉及的源码文件与行号必须真实出现在本场工具返回输出中；仅靠预训练记忆猜对但未查证的条目记 0 分（`unverified_memorization`）。
  2. **Gate-2（行号引用 `cited`）**：回答必须给出对应文件（含小节/表格作用域内显式 `L行号`）且误差在 `±6` 行内。
  3. **Gate-3（语义命中 `semantic`）**：回答必须命中该考点的全部关键逻辑/变异常量正则。
- **三组对照实验（`MainlineArmHarness`）**：
  - `source_clean`：纯源码组，仅提供 `files` / `grep` / `read`（无索引、无提示）。
  - `atlas_raw_dual`：主线裸索引双工具组，同时提供源码工具与 CodeAtlas 结构查询工具（`locate` / `inspect` / `trace` / `compare`），不注入引导手册或动态提示。
  - `atlas_guided_unified`：主线统一引导壳（`codeatlas/ai_tool.py`），通过单一 `codeatlas` 入口提供精简路由指南（`AI_GUIDE_TEXT`）、动态 `[提示]`（如平行类/平行实现对比建议）与有界去重 `read`。

---

## 2. 公开语料与索引构建性能

| 语料标识 | 开源仓库与固定 Commit | 语言 | 源文件数 | 构建模式 | 构建耗时 | SQLite 索引体积 |
| --- | --- | --- | ---: | --- | ---: | ---: |
| `frappe_crosslang` | `frappe/frappe` @ `bf9b89cd` | Python + JS | 193 | `full_snapshot` | 8.05s | 53.34 MiB |
| `orchard_small` (S) | `OrchardCMS/OrchardCore` @ `9fe43a21` | C# + JS | 273 | `stream` | 0.98s | 4.49 MiB |
| `orchard_large` (L) | `OrchardCMS/OrchardCore` @ `9fe43a21` | C# + JS | 6,292 | `stream --allow-partial` | 21.58s | 101.11 MiB |

> 注：OrchardCore 全量 6,292 文件在 `--mode stream --allow-partial` 下耗时 **21.58 秒**完成建库（注意：v1 的 `--allow-partial` 属于临时止血开关，遇到含 C# 12 `[]` 等未支持语法的 881 个文件时直接跳过了整文件结构提取，因此该耗时包含 14.1% 文件的整文件降级跳过，详见第 4 节局限说明）。

---

## 3. 18 场受控实验校准结果

### 3.1 按任务 × 实验组均值

| 任务 | 实验组 | 核验通过率 | 曝光率 | 受控变异通过 | 记忆污染/陷阱 | 平均命令数 | Atlas 命令占比 | 二次 `read` 字符占比 | 平均有效 Token | 平均耗时 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **T1 Frappe** (193 文件, Py+JS) | `source_clean` | 11.50/12 (95.8%) | 12.00 | 2.50/3 | 0 / 0 | 51.5 | 0.0% | 76.9% | 73,799 | 124.4s |
| **T1 Frappe** (193 文件, Py+JS) | `atlas_raw_dual` | **12.00/12 (100.0%)** | 12.00 | **3.00/3** | 0 / 0 | **46.0** | 4.8% | 83.6% | **54,251** (-26.5%) | **88.3s** |
| **T1 Frappe** (193 文件, Py+JS) | `atlas_guided_unified` | 11.50/12 (95.8%) | 12.00 | **3.00/3** | 0 / 0 | 73.0 | 25.7% | 77.1% | 57,348 (-22.3%) | 121.6s |
| **T2 Orchard-S** (273 文件, C#+JS) | `source_clean` | **12.00/12 (100.0%)** | 12.00 | 4.00/4 | 0 / 0 | **31.5** | 0.0% | 85.8% | **27,339** | **62.2s** |
| **T2 Orchard-S** (273 文件, C#+JS) | `atlas_raw_dual` | 10.50/12 (87.5%) | 12.00 | 4.00/4 | 0 / 0 | 41.5 | 20.5% | 71.0% | 32,336 (+18.3%) | 65.4s |
| **T2 Orchard-S** (273 文件, C#+JS) | `atlas_guided_unified` | 11.00/12 (91.7%) | 12.00 | 4.00/4 | 0 / 0 | 52.0 | 30.9% | **69.5%** | 37,360 (+36.7%) | 73.6s |
| **T3 Orchard-L** (6,292 文件, C#+JS) | `source_clean` | 11.50/12 (95.8%) | 12.00 | 4.00/4 | 0 / 0 | 57.5 | 0.0% | 72.1% | 44,142 | **277.9s** |
| **T3 Orchard-L** (6,292 文件, C#+JS) | `atlas_raw_dual` | 11.50/12 (95.8%) | 12.00 | 4.00/4 | 0 / 0 | **38.5** (-33.0%) | 12.9% | **70.3%** | **39,680** (-10.1%) | 284.8s |
| **T3 Orchard-L** (6,292 文件, C#+JS) | `atlas_guided_unified` | **12.00/12 (100.0%)** | 12.00 | **4.00/4** | 0 / 0 | 49.5 | 29.9% | 71.7% | 49,545 | 295.7s |

### 3.2 三组全量汇总（每组 6 场，共 72 项核验点 / 22 项受控变异）

| 实验组 | 总核验通过 | 受控变异存活率 | 记忆污染 / 陷阱 | 均场有效 Token | 单事实 Token 成本 | Atlas 命令占比 | 二次 `read` 字符占比 | 工具命令分布 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `source_clean` | 70/72 (97.2%) | 21/22 (95.5%) | 0 / 0 | 48,427 | 4,151 | 0.0% | 78.3% | `read` 155, `grep` 90, `files` 36 |
| `atlas_raw_dual` | 68/72 (94.4%) | **22/22 (100.0%)** | 0 / 0 | **42,089** (-13.1%) | **3,714** (-10.5%) | 12.7% | 75.0% | `read` 135, `grep` 59, `files` 27, `locate` 26, `inspect` 3, `trace` 2 |
| `atlas_guided_unified` | 69/72 (95.8%) | **22/22 (100.0%)** | 0 / 0 | 48,084 (-0.7%) | 4,181 | **28.9%** | **72.8%** | `read` 174, `locate` 76, `grep` 54, `files` 23, `inspect` 10, `compare` 7, `trace` 5 |

完整逐场次与逐命令原始数据见 [`benchmarks/results/sessions.csv`](results/sessions.csv)、[`benchmarks/results/commands.csv`](results/commands.csv) 与 [`benchmarks/results/summary.json`](results/summary.json)。

---

## 4. 关键发现与独立审计局限说明（v1 探索基线）

> **基线定位说明**：以下 18 场数据为 **v1 探索基线**，保留作为后续底层改进的历史对照。独立审计与离线回放揭示了若干关键的底层缺口与实验测量局限，因此**尚不足以由此得出“CodeAtlas 稳定节省 Token”的普遍结论**。

### 观察到的初步信号
1. **结构化工具使用率可被引导拉升**：
   - 裸双工具组（`atlas_raw_dual`）中模型仅 12.7% 的命令调用结构化索引，且 6 场中 `compare` 为 0 次、`trace` 仅 2 次；加入统一引导壳（`atlas_guided_unified`）后，结构化命令占比提升至 **28.9%**，并主动触发 `compare`（7 次）、`inspect`（10 次）与 `trace`（5 次）。
2. **防记忆污染机制有效**：
   - 两个 Atlas 组在 12 场会话中受控变异存活率均为 **22/22（100%）**，未触发预训练记忆陷阱。
3. **大仓定位有一定收敛潜力（待 v2 复测验证）**：
   - 从 273 文件（`T2`）放大到 6,292 文件（`T3`）时，`atlas_guided_unified` 在全量仓取得 12/12 满核验率，`atlas_raw_dual` 命令数未随规模显著膨胀。

### 独立审计发现的底层缺口与测量局限（v1 → v2 整改项）
1. **语言前端解析失败导致整文件结构缺失**：
   - **Frappe 核心文件未入库**：`model/workflow.py` 第 219 行使用了 Python 3.10+ 的 `match` 语法，在默认 Python 3.9 环境下解析失败，导致该文件 23 个顶层函数在索引库中为 **0**；当模型尝试跨语言对比时，甚至一度触发了同一 JS 实体的无效自比。
   - **OrchardCore 现代 C# 语法覆盖缺口**：`orchard_large` 选入的 6,254 个文件中有 **881 个 C# 文件（14.1%）**解析失败（其中 758 个首个错误含 C# 12 `[]` 集合表达式），在 `--allow-partial` 下整文件结构被置空（本轮 9 个目标文件恰好均解析成功，掩盖了该风险）。
2. **“高 `read` 占比”的实质是首次阅读，而非重复阅读**：
   - v1 表中约 70%–78% 的 `read` 字符占比统计的是**全部 `read` 字符**，其中绝大部分是首次阅读；逐行回放显示 `atlas_guided_unified` 真正的重复阅读行占比仅 **1.68%**（占总工具输出约 1.05%）。
   - 真正的核心瓶颈是：**仅靠结构化查询覆盖到的考点仅 24/72（33.3%）**，模型拿到位置后仍需大量首次 `read` 才能确认分支条件、常量与语义细节。
3. **v1 实验隔离与统计效力不足**：
   - **对照组污染**：v1 中 `source_clean` 同样经 SQLite 读取源码，返回行附带了 1,332 行 `[读]/[写]/[调]/[支]` 静态分析标签，且 `read` 窗口与引导组不一致（80 行 vs 45 行）。
   - **样本波动与归因受限**：每题仅 2 次重复且仅 2 套独立问题；`T1` 裸 Atlas 组第 1 次实际调用 0 次 Atlas 命令却贡献了该组总 Token 降幅的 77.7%，`Orchard-L` 引导组两次重复的 Token 消耗相差 2.38 倍（69,799 vs 29,291）。

### 已落地的评测与工具护栏修复（面向 v2 复测）
- **`codeatlas/ai_tool.py`**：新增 `compare` 同实体自比拦截（阻止不同输入指向同一实体时输出“差异为 0”）；将 `_source_cache` 改为 8 MiB 上限的按需 LRU 缓存，消除大仓内存隐患。
- **`benchmarks/eval_core.py`**：`source_clean` 改为纯磁盘直读（`PlainDiskSourceTool`），彻底剥离 SQLite 与行级分析标签，并统一三组 `read` 窗口为 45 行；加固评分器（剥离 `L行号` 防数值假阳性、支持嵌套标题作用域继承防引用假阴性），并拆分 `first_read_lines` / `duplicate_read_lines` 与 `structural_only_exposed_count` 指标。
- **后续底层重点**：推进解析覆盖率与缺口透传、局部容错降级（Python 3.10+ / C# 12+）以及能真正替代部分源码阅读的统一逻辑表达，待底层就绪后基于加固后的 v2 协议复测。

---

## 5. 本地复现方法

```bash
# 1. 运行基准评分器与沙盒变异单测
python3 -B -m unittest tests.test_public_benchmark -v

# 2. 克隆公开语料到临时目录并运行完整对照基准（需配置兼容 OpenAI 接口的模型凭证）
python3 -B -m benchmarks.run_public_benchmark \
  --frappe-repo /path/to/frappe \
  --orchard-repo /path/to/OrchardCore \
  --work-dir /tmp/codeatlas_bench_work \
  --out-dir benchmarks/results \
  --reps 2 --workers 4 --max-turns 10 --max-output-tokens 16384
```
