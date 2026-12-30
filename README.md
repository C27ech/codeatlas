# CodeAtlas

> **维护状态**：CodeAtlas 处于积极开发与持续维护阶段，多语言局部容错解析、流式关系索引与面向代码理解/修改的证据展示仍在按实测反馈迭代更新。

CodeAtlas 在本地给项目建立一份代码结构与关系索引（**不运行目标程序、不修改源码，默认也不调用任何在线大模型**）。你可以查谁在调用一个函数、谁改写了某个字段、某次写入需要满足什么前置条件，也可以把两段相似的实现放在一起看差别。每条线索都能回到对应源码文件与具体行号。

比如，要让玩家挨打后至少剩 `1` 点生命，能直接把公共扣减函数 [`clamp_sub`](examples/health/state.py#L20-L22) 的下限从 `0` 改到 `1` 吗？查一下会发现，护盾和库存也在调用它。只想改生命规则，就应该从处理生命的那一处入手，而不是改动公共函数误伤护盾和库存。

---

## 一分钟上手验证

准备好 Python 3.9+ 并安装依赖（`python3 -m pip install -r requirements.txt`）后，直接在仓库根目录运行以下三条命令即可复现上述例子：

```sh
python3 -m codeatlas build examples/health
python3 -m codeatlas inspect --root examples/health clamp_sub --context 2
python3 -m codeatlas compare --root examples/health update_health update_shield
```

### 两条查询分别告诉你什么？

1. **`inspect clamp_sub` 直接列出三条指向它的外部 `CALLS` 调用边**（与 `clamp_sub` 内部自己调用 `max` 的去向关系明确分开）：

| 样例中的业务含义（人工解读） | 调用函数与调用行 | 实际写回的目标字段与写回行 |
| --- | --- | --- |
| 扣减生命值（对应 `health_bar`） | [`update_health`，第 31 行](examples/health/state.py#L31) | `PlayerState.field_18`（[第 32 行](examples/health/state.py#L32)） |
| 扣减护盾值（对应 `shield_bar`） | [`update_shield`，第 42 行](examples/health/state.py#L42) | `PlayerState.field_24`（[第 43 行](examples/health/state.py#L43)） |
| 扣减库存数量（`InventoryState`） | [`update_inventory`，第 53 行](examples/health/state.py#L53) | `InventoryState.field_18`（[第 54 行](examples/health/state.py#L54)） |

> 注：合成样例 [`examples/health/state.py`](examples/health/state.py) 故意将字段命名为 `field_18` / `field_24`；表中的“生命值、护盾值、库存”来自人工阅读样例（结合 `health_bar`、`shield_bar` 与类名）后的业务解释。虽然玩家状态和库存状态都有 `field_18`，索引按所属类型将 `PlayerState.field_18` 与 `InventoryState.field_18` 严格区分。

2. **`compare update_health update_shield` 并排对比两处平行实现**：
   两个函数的三个操作（读取旧值、调用 `clamp_sub`、写回新值）共享相同的计算骨架，且三步均体现同一处成员槽位变化（`@0: field_18 ≠ field_24`）。由此可以直接确认：直接改 `clamp_sub` 会连带改变护盾与库存的下限；只改生命值下限应修改 `update_health`。

---

## 现在能用什么？

CodeAtlas 的**命令行（CLI）**与**本地网页界面（Web）**相互独立，共用项目目录下的 `data/codeatlas.sqlite3` 索引库：

- **按结构与操作种类定位和筛选（`locate` / `trace`）**  
  支持按名称、`路径后缀:行号`、`路径::符号` 定位实体，并按读取（`read`）、写入（`write`）、调用（`call`）、分支（`branch`）、所属模块和参数化计算骨架筛选或分组；支持通过 `anchor_entity`、`anchor_path`、`expected_type` 在重名符号间消歧。
- **查看上下游连接与局部执行证据（`inspect` / `trace`）**  
  `inspect` 区分指入与指出关系边；`trace` 在函数目标上明确标注 `[指入·外部]` 与 `[指出·内部]`，并默认展示局部前置/提前返回条件（保留条件真假方向、行号与证据来源）、局部值来源及未解析缺口（区分“无局部前置条件”、“条件未完整提取”与“证据因预算省略”）。
- **双目标或容器批量结构对比（`compare`）**  
  支持单符号结构聚类，以及函数对、类型对、文件对的结构差异对比。仅当槽位、守卫条件、条件次序、关联目标与确定程度（如 `proved` vs `candidate`）一致时才折叠共享操作；存在候选目标差异或控制流种类/常量差异时均显式展开。
- **命令行批量执行与本地网页浏览**  
  - 终端与 AI Agent 调用（加 `--json` 可输出结构化 JSON，加 `--no-evidence` 可关闭细粒度证据）：
    ```sh
    python3 -m codeatlas locate  --root "/你的项目路径" clamp_sub
    python3 -m codeatlas trace   --root "/你的项目路径" field_18 --kind write --context 2
    python3 -m codeatlas guide
    python3 -m codeatlas exec    --root "/你的项目路径" "locate clamp_sub" "trace field_18 kind=write"
    ```
  - 独立启动本地网页工作台（无需 Node.js）：
    ```sh
    python3 -m codeatlas.web_cli --root "/你的项目路径" --dist web/dist
    ```
    浏览器访问 `http://127.0.0.1:8765` 即可对照查看文件、行级读写标记与一跳关系。

---

## 支持范围、构建模式与快照刷新规则

### 1. 构建默认模式与快照刷新机制

- **查询读取的是已发布快照**：所有 CLI、Web 与 AI 工具查询默认读取本地 SQLite 库中**最近一次成功发布的快照**。你在磁盘上修改源码文件后，未重新执行 `build`（或在网页端触发重建）之前，查询看到的仍是旧快照中的记录。
- **`build` 默认模式为 `full`**：直接运行 `python3 -m codeatlas build <路径>` 默认执行全量构建（`--mode full`）。对大型 C# / JavaScript / GDScript 工程，可显式传入 `--mode stream` 使用低内存分区流式构建。
- **流式复用的真实边界**：`--mode stream` 会复用未改动文件的分区解析缓存，但建库时仍会枚举工作区文件、校验分区摘要并重新执行跨文件符号链接，不能等同于“只扫描和计算被修改的那几个文件”。升级分析器规则后若需查看新提取的分支或结构差异，也应重新发布快照。

### 2. 当前语言支持与已知边界

- **Python、C（无预处理子集）、ARM64 与 x86-64 汇编、JSON IR**：支持细粒度条件、写前值与局部证据分析；Python 已支持新语法函数/块级局部降级恢复（尚未切换至 `--mode stream` 分区建库路径）。
- **C#（`.cs`）、JavaScript（`.js` / `.mjs` / `.cjs` / `.jsx`）、GDScript 4（`.gd`）**：支持 `--mode stream` 两遍低内存流式分区建库、局部语法容错恢复、跨文件符号/继承/模块重导出候选链接、局部取证（提前返回与分支条件、局部值来源）及参数化结构骨架对比。
  - 详见 [C# 与 JavaScript 接入说明](docs/CSHARP_JAVASCRIPT.md) 与 [大型工程 SQLite 索引协议](docs/SQL_INDEX_V1.md)。
- **诚实边界提醒**：
  - 当前查询入口**尚不能对所有语言普遍区分“原样透传、参与运算与日志打印”三类传参角色**，也不能对含反射、动态下标、外部框架配置或未知回调的代码承诺完整调用链。
  - 能静态确认的关系标为已确认（`proved` / `conditional`），重载、动态导入或未指定类型的成员访问标为候选（`candidate`），未建模语法或外部回调标出缺口（`gaps`）。**索引中未搜到结果不代表运行时一定没有引用**，修改代码后请结合源码核查并运行项目自身测试。
  - 默认扫描会跳过 `node_modules`、`dist`、`tests`、`web` 等目录，可通过 `codeatlas.config.json` 调整范围。

---

## 公开验证基准与正在推进的工作

### 1. 公开探索基准（v1 → v1.1 纯结构硬对照）与实测结论

仓库内置了基于公开开源项目的可复现基准 [`benchmarks/`](benchmarks/)（[`frappe/frappe`](https://github.com/frappe/frappe) Python + JS 193 文件、[`OrchardCMS/OrchardCore`](https://github.com/OrchardCMS/OrchardCore) C# + JS 273 文件小仓 S 与全量仓 L），配合确定性局部修改与证据充分性评测套件 [`benchmarks/sufficiency_suite.py`](benchmarks/sufficiency_suite.py)：

- **R3 局部容错建库进展**：在 Python 3.12 + R3 函数/块级局部语法容错下，Frappe 曾因 `match` 语法整文件丢失的 `model/workflow.py` 已完整入库（总函数 `4,506 → 4,789`）；OrchardCore 全量仓（`6,292` 候选 → `6,254` 入库）整文件解析失败数从 v1 的 **`881` 个降至 `1` 个**（其余 `129` 个含新语法文件实现局部块恢复，提取操作 `207,830` 条）。
- **18 场三组同条件对照（`source_clean` 纯 Harness vs `atlas_pure` 零 `read` 纯结构 vs `atlas_guided_unified`）**：
  - **准确率与少读行数**：统一引导组取得 **`71/72 (98.6%)`** 总核验率与 **`22/22 (100%)`** 受控变异命中（其中 `T1 Frappe` 有效 Token 较纯 Harness 下降 **34.0%**）；彻底禁用 `files/grep/read` 的纯结构组 `atlas_pure` 在零裸读源码下使结构证据内容充分覆盖达到 **`60/72 (83.3%)`**，均场唯一暴露源码行从 `912.2` 行降至 **`320.7` 行（-64.8%）**。
  - **暴露出的核心瓶颈**：`atlas_pure` 同时揭开了此前被 `read` 兜底掩盖的输出膨胀问题——单函数 `trace` 对同行多个子操作重复打印重叠上下文、`offset` 未自动路由至函数内操作翻页（`detail_offset`）以及顶层脚本内嵌 Lambda 碎片化，导致 `atlas_pure` 工具字符与总有效 Token 反高于直接读源码（`109.8k` vs `41.6k`）。**因此当前阶段仍不能宣称普遍稳定省 Token**，下一优先级正是压缩单函数/文件结构输出体积并修复内部操作翻页。
- 完整实验数据与逐项归因见 **[公开验证基准报告 (`benchmarks/RESULTS.md`)](benchmarks/RESULTS.md)**。

### 2. 正在推进的方向

目前正围绕以下主线推进（详细阶段顺序、验收标准与架构选型方案见 **[CodeAtlas 2.0 演进路线与架构推进档案 (`docs/ROADMAP_V2.md`)](docs/ROADMAP_V2.md)**）：

1. **证据充分性与真实修改闭环评测**：在固定目标位置下检验结构输出能否直接支撑正确判断与局部代码修改，并在证据不足时准确停在“无法确定”。
2. **外部配置绑定与静态/动态键统一建模**：按实测漏项补齐项目配置文件（如全局单例注册、模块路径别名）符号绑定，以及静态属性与字符串键并存时的读写追踪。
3. **跨函数可代入流摘要、传参角色区分与大仓增量**：将反复调用的函数浓缩为“输入 → 条件 → 返回值/写入副作用”摘要，逐步区分原值透传与运算派生，并持续测量多类负载下的局部增量更新与内存开销。

---

## 延伸文档

[2.0 演进路线与架构推进档案](docs/ROADMAP_V2.md) · [公开验证基准报告](benchmarks/RESULTS.md) · [命令行与技术参考](docs/TECHNICAL_REFERENCE.md) · [大型工程 SQLite 索引协议](docs/SQL_INDEX_V1.md) · [C# 与 JS 接入说明](docs/CSHARP_JAVASCRIPT.md) · [系统架构与实现原理](docs/ARCHITECTURE.md) · [历史交付记录与边界](docs/v062/CA62_10_DELIVERY.md) · [MIT 许可](LICENSE)
