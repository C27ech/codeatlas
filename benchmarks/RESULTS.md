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

> 注：OrchardCore 全量 6,292 文件在 `--mode stream --allow-partial` 下以低内存流式完成索引构建，仅需 **21.58 秒**，单文件平均约 3.4 ms。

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

## 4. 关键发现与坦诚的瓶颈分析

### 已验证的优势
1. **规模膨胀时的鲁棒性与查询收敛（S → L，23× 规模放大）**：
   - 在 273 文件小仓（`T2`）上，纯 `grep`/`read` 已经足够轻量（27.3k Token，12/12）；但当代码库扩大 23 倍至 6,292 文件（`T3`）时，`source_clean` 的命令数暴涨 **+82.5%**（31.5 → 57.5），有效 Token 暴涨 **+61.5%**（27.3k → 44.1k），且出现遗漏语义点（`O07`）。
   - 同期 `atlas_raw_dual` 命令数反而微降（41.5 → 38.5），有效 Token 仅增长 **+22.7%**，在 6,292 文件大仓上比 `source_clean` 节省 **10.1% Token** 与 **33.0% 命令数**；`atlas_guided_unified` 在全量 6,292 文件大仓取得全场唯一的 **双次满分 12/12（100%）**，其中第 2 次仅用 7 轮、29,291 Token 即达成 12/12。
2. **跨语言复杂长链路省 Token 且防截断（`T1 Frappe`）**：
   - `source_clean` 两轮全部触及 16,384 输出上限（`finish_reason=length`），均场耗费 73,799 Token，且漏掉 1 项受控变异（`F12`）。
   - `atlas_raw_dual` 与 `atlas_guided_unified` 分别节省 **26.5%** 和 **22.3%** 有效 Token，且受控变异全部 **3/3（100%）** 精准命中。
3. **引导壳显著拉升结构化工具使用率**：
   - 裸双工具组（`atlas_raw_dual`）中模型仅 12.7% 的命令调用结构化索引，且 6 场中 `compare` 为 0 次、`trace` 仅 2 次；加入统一引导壳（`atlas_guided_unified`）后，结构化命令占比翻倍至 **28.9%**，并主动触发 `compare`（7 次）、`inspect`（10 次）与 `trace`（5 次）。
   - 两个 Atlas 组在全部 12 场会话中受控变异存活率均为 **22/22（100%）**，无任何预训练记忆污染或陷阱触发。

### 仍需持续优化的真实短板（Ongoing Work）
1. **二次 `read` 占比仍然偏高（约 70%–77%）**：
   - 即使 `locate`/`inspect`/`compare` 已暴露关键行号，模型出于“核实精确行号与逐字细节”的保守习惯，仍会对目标文件执行大量 `read`（`atlas_guided_unified` 6 场共 174 次 `read`，甚至略高于 `source_clean` 的 155 次），抵消了结构查询在 Token 上的部分红利，导致 `atlas_guided_unified` 总体均场 Token（48,084）与 `source_clean`（48,427）基本持平。
2. **小规模仓（<300 文件）存在引导开销**：
   - 在 `T2_orchard_small`（273 文件）上，结构化探索与多轮 `locate` 带来了额外的工具往返，有效 Token 高于纯 `grep`/`read`（37.4k vs 27.3k）。这印证了 README 中的定位：**小仓直接搜原文往往更快，CodeAtlas 的收益随项目规模和跨模块复杂度上升而显现**。
3. **后续迭代重点**：
   - 为 `locate` / `inspect` / `compare` 提供更紧凑的“关键源码切片内联”，减少模型拿到位置后再次发起整段 `read` 的冲动；
   - 进一步优化 `atlas_guided_unified` 在小仓库下的路由阈值，避免不必要的 `locate` 探针开销；
   - 持续扩充多语言前端语法覆盖（如 C# 12+ 集合表达式、TypeScript 完整类型解析等）。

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
