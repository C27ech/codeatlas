# CodeAtlas

> **持续维护与迭代中**：CodeAtlas 目前仍处于**积极开发与持续维护更新阶段**。多语言解析前端、低内存流式索引与面向 AI Agent 的结构化查询引导策略都在随真实工程反馈持续打磨，欢迎关注后续版本更新与反馈问题。

**CodeAtlas 是一个在本地运行的代码理解与维护导航工具，帮人和 AI 在陌生、复杂甚至数 GB 的大型项目里，用尽量少的阅读量把一处代码的“来龙去脉和同类差异”摸清楚。**

平时查小项目，直接搜关键词就够了（CodeAtlas 自己也保留了直接搜原文的能力）。但一旦代码量变大、模块变多，普通搜索很容易卡在三件事上：

1. **搜出几千条，不知道先看哪条**：搜一个核心状态（比如 `velocity`、`health`、`speed`），真正修改它的几处关键逻辑，全被成百上千条普通传参、界面展示和日志打印淹没了。
2. **不知道名字，就永远搜不到**：你看见技能系统里改了移速，但不知道卡牌表里还藏着一个叫 `slow` 的减速函数——只靠猜名字搜，很容易漏掉另一半。
3. **到处长得像，改一处怕踩坑**：项目里有很多写法相似的代码，共用部分反复读很费时间（或白白消耗 AI 的上下文），而某处多出来的一个上限、少乘的一个系数，或者被别的模块共用的一个底层函数，恰恰最容易看漏改错。

**CodeAtlas 的核心目标：当项目的代码量和复杂度不断膨胀时，让人和 AI 搞懂或修改其中某个具体问题所要付出的阅读成本，尽量不跟着暴涨。**

---

## 它具体帮你做什么？

- **先分清主次和全局分布，再按需往下看（定位与分层）**  
  搜一个名字时，自动把**定义声明**、**真正改写它的地方**、**用它做计算或判断的地方**、**只是原样传参或打日志的地方**分开统计和折叠。哪怕全库有几万处引用，首屏也能先看清分布在哪些模块、有哪些主要写法，再选关心的方向展开。
- **顺着因果链追上下游，防同名认错（纵向追踪）**  
  直接查“谁调用了这个函数”、“这个值是从哪写进来的、最后影响了谁”，并带上执行到这里需要满足的条件。遇到只是名字碰巧一样的局部变量或别的类的同名字段，明确提醒区分。
- **不用猜名字，揪出同类逻辑并直接标出差异（横向对照与压缩）**  
  指着一段已知代码，就能找出项目里操作同一个属性或采用相同计算结构的其他地方——**相同的逻辑骨架只说一遍，把每处独有的参数、前置条件和特殊处理并排标出来**。
- **严守“查到多少说多少”（原文回查与边界诚实）**  
  每条结论都能直接点回源码文件和具体行号；严格区分**已确认的事实**、**有语法线索但还需核对的候选**，以及**动态调用或外部配置等尚未解析的边界**。

### 一个直观例子：只改扣血规则，会影响库存吗？

假设你要让玩家受伤后至少剩 1 点生命值。你在示例项目里找到一个叫 [`clamp_sub`](examples/health/state.py#L20-L22) 的函数，它保证扣减后不低于 `0`。能直接把里面的 `0` 改成 `1` 吗？

在 CodeAtlas 里查 `clamp_sub` 的调用位置（`python3 -m codeatlas trace clamp_sub --kind call`，或在网页界面直接点开 `clamp_sub`），会立刻看到三处结构相同但作用对象不同的调用：

| 业务用途 | 写入的目标字段 | 点开看源码 |
| --- | --- | --- |
| 扣生命值 | `PlayerState.field_18` | [`update_health`，第 31 行](examples/health/state.py#L31) |
| 扣护盾值 | `PlayerState.field_24` | [`update_shield`，第 42 行](examples/health/state.py#L42) |
| 扣库存数量 | `InventoryState.field_18` | [`update_inventory`，第 53 行](examples/health/state.py#L53) |

再用 `python3 -m codeatlas compare update_health update_shield` 做双函数结构对比，会直接列出两者共用的 3 步读写/调用骨架，并标出唯一差异槽位 `@0: field_18 ≠ field_24`。**直接改 `clamp_sub` 会让库存也永远扣不到零。** 只想改扣血，就去改 `update_health`；真要改共用函数，就得把护盾和库存一起测一遍。同时注意：虽然玩家血量和库存的字段都叫 `field_18`，CodeAtlas 会按它们所属的对象类型严格分开，不会混为一谈。

---

## 怎么用？

CodeAtlas 的**命令行（CLI）**与**本地网页界面（Web）**完全独立分开，共用同一个本地 SQLite 索引库：

### 1. 命令行直接使用（适合终端排查与 AI Agent 调用）

准备好 Python 3.9 及以上版本（无需配置大模型 API，也无需安装 Node.js）：

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements.txt

# 1) 给项目建立本地 SQLite 索引（大型 C#/JS 项目可加 --mode stream 低内存流式构建）
python3 -m codeatlas build "/你的项目路径"

# 2) 按需执行四类毫秒级索引查询（加 --json 可输出结构化 JSON 给 AI 工具使用）
python3 -m codeatlas locate  --root "/你的项目路径" clamp_sub
python3 -m codeatlas inspect --root "/你的项目路径" clamp_sub --context 2
python3 -m codeatlas trace   --root "/你的项目路径" field_18 --kind write --context 2
python3 -m codeatlas compare --root "/你的项目路径" update_health update_shield

# 3) 面向 AI Agent 的精简路由指南（<200 Token）与统一批量查询壳
python3 -m codeatlas guide
python3 -m codeatlas exec --root "/你的项目路径" "locate clamp_sub" "trace field_18 kind=write"
```

### 2. 打开极简本地网页界面（适合人眼对照看源码与关系图）

需要可视化浏览文件、行级读写标记、追踪明细与一跳关系图时，单独启动 Web 服务：

```bash
python3 -m codeatlas.web_cli --root "/你的项目路径" --dist web/dist
```

浏览器打开 [http://127.0.0.1:8765](http://127.0.0.1:8765) 即可。改完代码后，在右上角点击 **增量重建**（或在终端重新运行 `build`），即可只更新变动受影响的部分。

---

## 它是怎么实现的？

CodeAtlas **不会运行你的程序，不会修改你的源码，默认也不调用任何 AI 模型**。

1. **按文件独立提取，按需读源码**：逐个文件解析出类、函数、字段、条件分支、读写动作和计算结构，把提取出的关系存入本地项目的 `data/codeatlas.sqlite3` 中。查看具体代码时才去读原文件，支持增量缓存与历史快照随时回滚。
2. **织成同一张可查上下游、可比同类的程序网**：阅读定位和修改影响评估共用同一套底层关系——既能顺着调用和读写追因果，也能把重复出现的计算结构归成一组，集中展示共性与例外。
3. **不靠猜，留清边界**：能静态确认的关系标为已确认；遇到重载、动态导入或未指定类型的成员访问，作为“候选”列出供你核对；遇到反射、外部资源或未建模语法，明确标出未覆盖原因。**搜不到结果不等于一定没人用**，修改前请结合源码核对并运行项目测试。

### 当前支持的语言

- **深度逻辑与值流分析**：Python、C（无预处理子集）、ARM64 与 x86-64 汇编、约定格式的 JSON IR。
- **跨文件语法结构、调用候选、参数化结构骨架与流式分区索引（均支持 `--mode stream` 两遍低内存构建）**：
  - **C#（`.cs`）**：命名空间、类/结构体、泛型类型与泛型方法调用、空条件访问/调用（`?.`）、属性 `get/set` 与箭头属性体、按实参个数区分同类重载。
  - **JavaScript（`.js` / `.mjs` / `.cjs` / `.jsx`）**：函数与类方法、对象/数组嵌套解构成员读取、可选链调用、ES `import/export ... from` 重导出链与顶层 CommonJS 解构别名、高阶回调内层调用点。
  - **GDScript 4（`.gd`，纯标准库零第三方依赖）**：`class_name / extends` 继承链、方法与静态函数、块式/简写属性 `get/set`、字典与数组宿主 Lambda 确定性命名、成员与字符串字面量槽读写、`res://` `preload/load` 跨文件链接及局部遮蔽保护。
  - 详见 [C# 与 JavaScript 接入说明](docs/CSHARP_JAVASCRIPT.md) 与 [大型工程 SQLite 索引协议](docs/SQL_INDEX_V1.md)。
- *注：自动扫描默认跳过 `node_modules`、`dist`、`tests`、`web` 等目录，可通过 `codeatlas.config.json` 自定义扫描范围。*

---

## 公开可复现验证基准

仓库内置了一套零私有数据的公开跨语言与跨规模验证基准（[`benchmarks/`](benchmarks/)），基于开源项目 [`frappe/frappe`](https://github.com/frappe/frappe)（Python + JS，193 文件）与 [`OrchardCMS/OrchardCore`](https://github.com/OrchardCMS/OrchardCore)（C# + JS，273 文件小规模 S vs. 6,292 文件全量规模 L），结合确定性受控变异与三道门禁（证据曝光、行号引用、语义核验）检验纯源码组与 CodeAtlas 索引组的真实表现：

- **流式索引构建**：OrchardCore 全量 6,292 个源文件在 `--mode stream --allow-partial` 下耗时 **21.58 秒**完成索引（101.11 MiB SQLite）。
- **跨语言与大规模收益**：在跨语言长链路（Frappe）中，Atlas 组节省 **22%–26.5%** 有效 Token 且避免输出截断；在 6,292 文件全量规模（OrchardCore-L）下，`atlas_guided_unified` 取得 **12/12（100%）** 满核验率，`atlas_raw_dual` 较纯源码组减少 **33% 命令数**与 **10.1% 有效 Token**，全部 12 场 Atlas 会话受控变异存活率 **22/22（100%）**。
- **诚实记录当前短板**：在 <300 文件的小仓上纯 `grep`/`read` 仍更轻量；且模型拿到结构位置后仍习惯发起较高的二次 `read`（约 70%–75%），这也是后续版本重点优化的方向。

完整数据、复现命令与逐场明细见 **[公开验证基准报告 (`benchmarks/RESULTS.md`)](benchmarks/RESULTS.md)**。

---

## 延伸文档

[公开验证基准报告](benchmarks/RESULTS.md) · [命令行与技术参考](docs/TECHNICAL_REFERENCE.md) · [大型工程 SQLite 索引协议](docs/SQL_INDEX_V1.md) · [C# 与 JS 接入说明](docs/CSHARP_JAVASCRIPT.md) · [系统架构与实现原理](docs/ARCHITECTURE.md) · [最新交付记录与已知限制](docs/v062/CA62_10_DELIVERY.md) · [MIT 许可](LICENSE)
