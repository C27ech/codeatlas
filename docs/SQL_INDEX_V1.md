# CodeAtlas 大型工程索引 v1 · 后端及 DS 交接

## 稳定入口

已注册且由 `syntax_cache.for_snapshot` 产出 `domain == "syntax"` 的语法前端可用 `Store.publish_workspace()`。第一遍收集声明并把文件分析结果写到临时文件，第二遍逐文件绑定、入库；内存仍随声明数量和最大文件增长。跨快照复用内容和解析绑定都未变的分区，仍会重新解析、绑定并计算快照聚合。快照、索引、当前指针在同一事务发布。

```python
from codeatlas.store import Store
store = Store(db_path, root)
sid = store.publish_workspace()['snapshot_id']
reader = Store(db_path, root, read_only=True)
hits = reader.query_indexed('locate', 'hurt', snapshot_id=sid)
diff = reader.query_indexed('compare', 'onHurtBox', peer_target='_on_hurt_box_hurt', snapshot_id=sid)['rows'][0]
```

省略 snapshot_id 时在单次读事务内取当前版本。Python、C、JSON IR、未注册的输入、配置了外部制品或归属清单的工作区、需要完整预处理的项目仍用 `build_snapshot` + `Store.save_snapshot`。CLI/Web 不自动切换。流式库不提供旧 ca-query-1 inspect 材料；显式 `get_snapshot_raw` 用存档源码在临时目录重新构建，需要相同分析版本和全量资源。旧物理索引迁移时保留为 legacy 表，不自动瘦身；旧快照可完整读取，缺新索引须重新发布，禁止查询时退回全文扫描。

现有 POST /api/query 也可发送如下请求。版本独立于 ca-query-1。不创建新页面，不改 Web 交互。未实现的 permission、locked 和 scope 请求必须拒绝，不得退回不受约束的查询。原 ca-query-1 无附加范围的 inspect 沿用原渲染器，按需取单个主体材料。带范围或权限的旧 inspect 暂不支持，需在接入前核对兼容性。旧 walk、lookup、完整快照、自然语言搜索及启动界面不在本次 SQL 快路径中。

```json
{"v":"ca-index-1","snapshot":"快照原始编号","op":"compare","args":{"target":"hp","expected_type":"Hero","kind":"write","limit":8}}
```

- `target` 是精确符号名、限定名或原始实体 ID，inspect 还接受原始操作 ID。locate 给出实体，inspect 给出位置、邻接关系及对应操作，trace 枚举主体的一跳操作，compare 在各主体内按操作类型和结构分组、少见优先。可用结果里的 ID 继续展开。未做跨多跳路径证明或行为等价判定。
- `anchor_entity` 优先同一实体、直接关系和共用操作的对象，`anchor_path` 是精确仓库相对路径，`expected_type` 优先精确的声明属主类型。均为排序提示，非权限或硬过滤，不推断跨项目同名类型相容。每路最多 32 个候选，主体内部按锚点调用方及路径各查前 128 处，提升最多约 32 处。未提升的对象可继续翻页。没有线索时不能承诺在同频写入中自动猜出用户目标。
- `limit` 默认 12，1–100，同时限定主体和各明细列表。`offset` 翻主体，`detail_offset` 翻明细，分别看 page.next_offset 和 more_edges、more_groups、more_counts、more_operations。翻页固定快照、排序参数和限制。`kind` 是操作类型。`module` 是操作所在目录（根目录 `.`），`shape` 为 compare 样例返回的结构串，二者用于 trace 下钻，不用于 compare。counts 是按目录和操作的计数，不随 shape 改变。source_line 为前 1024 字符，原始坐标保留。结果没有覆盖闭合保证，候选不得升级为运行事实。

- 只有 `locate` 在精确匹配后扩展：下划线、驼峰拆词，大小写折叠，按 `ca_token` 主键范围查词元和前缀，按实体去重。`matched_by` 标明命中依据。
### 带文件位置的目标

四个操作都接受 `路径::符号` 和 `路径:行号`。例如用 `src/player.js::Player.hit` 指定类里的方法，用 `player.js:25` 查包含第 25 行的最内层函数。先选当前快照的精确相对路径，否则按完整路径段匹配唯一后缀。两个文件同名时，即使只有一个包含目标符号，也会报错并列出候选路径。指定文件后只匹配准确名字或限定名，不扩大到其他文件或前缀。同一行的并列函数保留多个候选。

### 双目标比较

```python
def compare(a, b):
    return reader.query_indexed('compare', a, peer_target=b, snapshot_id=sid)['rows'][0]

pair = compare('actors/a.js::A.hit', 'b.js:25')
classes = compare('A', 'B')
files = compare('actors/a.js', 'actors/b.js')
```

- 两个函数返回 `mode="function_pair"` 和原有的全部字段。按操作种类与非空骨架保留重复次数，返回 `shared`、`left_only`、`right_only` 和守卫、槽位、边及次序差异。名称不唯一时，错误中附上最多 6 个候选实体 ID，可直接用 ID 重试。
- 两个类型或两个文件返回一行 `mode="container_pair"`。类型只取该分区下属主匹配的函数，文件取整个分区的函数。按同名一对一配对，任一侧重名均列入 `ambiguous_functions`。只有单侧存在且无重名的函数分别列在 `left_only_functions`、`right_only_functions`。
- `paired_functions` 的每项包含 `name`、`left_function`、`right_function`、`has_differences` 和 `diff`。有差异的排在前面，组内按左侧源码位置排序。未配对操作、顺序改变、守卫、槽位或边的差异都会计入 `changed_pairs`。其余配对计入 `identical_skeleton_pairs`，包括两边均无记录操作的情况。相同结果不能证明运行行为相同。
- 双目标不接受锚点、下钻筛选或分页偏移。两侧合计超过 4,096 个操作或超过 64 对函数时拒绝整个请求。操作预算包括单侧和重载函数。

### 微上下文与平行候选

```json
{"v":"ca-index-1","snapshot":"快照原始编号","op":"trace","args":{"target":"player.js::hit","context_lines":2}}
```

`context_lines` 只接受整数 0 到 3。默认 0 省略上下文。正数时 `trace` 的每条操作和 `inspect` 的每个结果主体都带 `context`，按行号列出命中行和上下各指定行数。文件边界自动收窄。每项包含 `line`、`text`（前 1,024 字符）和 `is_target`。直接复用该行所属分区已经解压的源码，不读取快照页。

`locate` 和 `inspect` 的函数行带 `peers`，最多 5 个，可取其 `id` 作为 `peer_target`。同名且属主不同的函数优先，属主按分区和类型一起区分，依据为 `same_method_name`。同一页复用同名候选。仅 `inspect` 在名额未满时补查写同一字段或共享少见写入、调用骨架的函数，依据为 `shared_target_or_shape`。整页共享补查预算，最多 15 次 SQL 索引查询，单函数含同名查询不超过 16 次。每个主体最多取 32 条本地写入或调用作线索，先查字段，再查非空骨架。骨架在快照中命中第 17 处即跳过。候选只作比较提示，空列表不表明没有平行实现。

### 如何判断一个值的来源

给 `trace` 或按操作 ID 查询的 `inspect` 加上 `evidence=True`。分析器按需从快照内的文件提取赋值和条件，单次查询可以复用同一文件的分析结果。大型文件的第一次取证可能明显慢于只查行号。

```python
page = reader.query_indexed("trace", "player.js::hit", snapshot_id=sid, evidence=True)
for row in page["rows"]:
    for op in row["operations"]:
        ev = op.get("evidence", page.get("evidence_default", {}))
        if ev.get("omitted"):
            print("可用 inspect 继续查询", op["id"])
            continue
        for item in ev.get("inputs", []):
            origin = item.get("origin") or {}
            print(op["line"], item["slot"], origin, ev.get("gaps", []))
```

先看 `multi_source` 和 `gaps`。若有多条来源，查看 `origin.sources` 的条件和位置，不能把其中一条当成确定答案。两个条件写法相同，期间若变量被重新赋值，后一次判断可能得到不同结果。局部变量直接取反时，分析器会跟踪方向变化。遇到重新赋值后无法判定的关系，保留可能来源。字段的 `initializer_only` 只记录初始表达式，方法执行前的实际值仍未知。

每次响应新增证据的紧凑 UTF-8 JSON 总量上限为 128 KiB。超限后保留原操作、ID 和坐标。通常每条受影响的操作有 `evidence.omitted`。若连精简标记也放不下，顶层 `evidence_default` 统一说明所有缺少 `evidence` 的操作。继续查询可用 `reader.query_indexed("inspect", op["id"], snapshot_id=sid, evidence=True)`。

### 文本检索、分页与超长行

`reader.search_indexed_text(pattern, snapshot_id=sid, scope=path)` 默认逐行查字面量。始终固定相同快照、范围、表达式和模式。结果中 `next_offset` 用于同一查询翻页，`continuations` 用于继续扫描超长行。对每个不同的续查位置单独传入 `cursor`，并从偏移 0 开始。按行和字节列号合并结果。首次查询也会扫描超长行以后的其他行，续查只覆盖指定行。

默认窗口为 8 MiB。字面量续查从未命中的尾部适当回退以覆盖跨窗口的词。正则模式 `mode="regex"` 在独立进程中执行，时间预算为 2 秒。正则按完整行匹配，首段返回在窗口内结束的命中。跨窗口及后续命中留给续查，避免把分块边界误认为行首或行尾。超过 16 MiB 的单行正则返回 `regex_line_limit`，超时返回 `regex_timeout`。两者均为不完整结果。只有所有分页和续查都已处理完、没有遗留缺口，才能据此判断没有命中。

## 表与骨架约定

DDL 见 [partitions.py](../codeatlas/partitions.py)。`ca_string` 全库共享整数 ID，64 位指纹仅缩小候选，最终比对完整字符串。`ca_files/ca_path_lookup` 选择快照的 `ca_partition`，按分区解压源码取行。实体、边、操作、主体引用分别存于 `ca_node/ca_edge/ca_operation/ca_use`，`ca_near` 存邻接，`ca_counts/ca_cluster` 存聚合。`ca_ready` 表示发布完成。流式发布不写 `ca_detail`；完整分页快照的 usage、checks、packet 仅引用已有页，小快照仍内联兼容材料。调用方和目标可引用同一操作，不能对主体计数直接求和。

`codeatlas.frontends.tree_frontend.operation_skeleton(op)` 与 `codeatlas.skeleton.skeleton(op)` 是同一函数。输入为发布前操作字典：kind、language、write.source 或 display/new_value、read.display、call.callee_expr/callee_name 及有序 args、branch.test。输出 `(shape, slots)`。保留操作符、嵌套、调用末名和重复拼写的对应。`$` 是局部/接收者，`@` 是成员，`#` 是独立字面量槽，均为结构内变量，不作全库地址。用规范化骨架字符串的字典 ID 而非整行文本作键。`new Type(...)`、`await expr` 分别保留构造和等待节点，不与普通调用合并。按快照、主体、操作、字段身份隔离。未知字段绑定或空骨架单独保留，不许用空串聚在一起。首版处理公共表达式子集，无类型等价保证，最多 4096 字符、每片段 256 token、128 参数。结构或索引含义变化需升级协议和快照版本，重跑验收。

`ca_path_tail` 用倒序路径前缀查后缀，`ca_fn_span` 按分区记录函数起止位置，`ca_op_shape` 按骨架和操作类型查询。`ca_extras` 标记已发布辅助索引的快照。协议继续使用 `ca-index-1`。旧库可直接按原接口只读查询。需要后缀路径、函数范围或容器配对时，请重新发布一次，新快照会为复用的分区补齐索引。历史快照缺少这些信息时明确报错。

## 复测

```sh
python3 -m pip install -r requirements.txt
python3 -B -m unittest discover -s tests -p 'test_skeleton.py' -v
python3 -B -m unittest discover -s tests -p 'test_relational.py' -v
python3 -B -m unittest discover -s tests -p 'test_index_v1_upgrades.py' -v
python3 -B -m unittest discover -s tests -q
python3 -B scripts/benchmark_large_workspace.py 20001 --padding-kib 0 --indexed
```

加 `--db 新路径` 可以留库，`--query-only --db 已有路径` 独立复测。读端在打开前拦截完整快照读取和页解码。每类先查高重名 hp，再查跨 C#、JS 的 100 个字段身份。报告各类首次与 P95、读进程峰值。读进程首次请求含 SQLite 首次连接，未清操作系统文件缓存。门槛 <200 MiB、首查及 P95 <30ms。写端独立记账。开发机一次无填充实测 20,001 文件，40,002 函数，100,005 操作，160,008 关系，源码 2,214,569 字节，库 743,575,552 字节，构建 31.27 秒、发布 25.05 秒，写进程峰值 2,632 MiB。样本为生成的小文件，不等同几 GB 真实复杂工程。这组数据为旧完整快照基线。

新流式基准（必须传 `--indexed`）：同一生成器，新库 76,402,688 字节（72.86 MiB），构建和发布 33.57 秒，写进程峰值 197.97 MiB。读进程峰值 16.39 MiB，全量入口调用 0 次。首次 locate 2.87 ms，101 次 P95 0.58 ms；另测 100 次高频前缀 P95 0.80 ms。首查有波动，早一轮为 7.83 ms。未清系统缓存。新门槛为库 <80 MiB、写峰 <400 MiB、两组 locate P95 均 <5 ms。上述旧基线持久化完整预处理，不能把差异全归因于字典压缩。

### 多格式查询升级复测

同机以 `cd6fd6b` 为基线，各用 `--indexed` 新建一个 20,001 文件库。共 40,002 个函数、100,005 个操作、160,008 条关系。两次独立运行均通过脚本门槛，完整读取次数均为 0。

| 独立运行 | 基线 | 升级后 |
|---|---:|---:|
| 建库与发布（秒） | 23.67 | 24.41 |
| 库体积（MiB） | 72.88 | 75.18 |
| 写端峰值（MiB） | 194.31 | 195.70 |
| 读端峰值（MiB） | 16.83 | 16.67 |
| 四类查询中最慢的首次请求（ms） | 2.84 | 2.91 |
| 四类查询中最高 P95（ms） | 0.87 | 1.06 |
| 高频前缀 P95（ms） | 0.63 | 0.74 |

另以相同脚本的 `query_benchmark` 交替启动新旧读端各 8 次，各读各自版本的库。下表给出最后一组交替复测中各轮 P95 的中位数（ms）。单轮与交替跑的相对次序会变化，不据此宣称每项都加速。

| 读端 | locate | inspect | trace | compare | 高频前缀 |
|---|---:|---:|---:|---:|---:|
| 基线 | 1.25 | 1.58 | 1.29 | 1.26 | 1.00 |
| 升级后 | 1.02 | 1.19 | 0.87 | 0.99 | 0.94 |

额外按 `k = 0, 200, …, 19800` 取 `H{k}.cs::Hit` 各查询 100 次。带 peers 的 locate、带三行上下文的 inspect 和 trace、与 `H{k+1}.js::hit` 比较、与 `H{k+2}.cs` 整文件比较，P95 分别为 1.98、2.50、4.29、2.54、2.32 ms。拦截整包读取和快照页解码共 0 次。该语料每个文件仅一行，跨行上下文、嵌套和后缀歧义由单测另行覆盖。模拟的第三种语法前端走过两遍构建和显式回放，实际 GDScript 工程仍需合流验证。

## 已落地模块与后续扩展工单

1. **DS-CS（已完成）**：C# 泛型类型/方法调用、空条件 `?.` 访问与调用、属性 `get/set` 与箭头属性体、按参数个数过滤同类重载（含同名遮蔽测试，见 `tests/test_csharp_javascript_syntax_expansion.py`）。
2. **DS-JS（已完成）**：JS 对象/数组嵌套解构成员读、可选链、ES `import/export ... from` 重导出链、顶层 CommonJS 解构别名及高阶回调调用点保留。
3. **CLI / Web 分离与按需浏览接口（已完成）**：无状态命令行入口 `codeatlas/cli.py`（禁止导入 `server.py`，直接只读调用 `Store.query_indexed`）与独立 Web 入口 `codeatlas/web_cli.py` + `codeatlas/index_browse.py`（`/api/index/status|files|entities|source`，流式库零整包反序列化，见 `tests/test_cli_web_separation.py`）。全量测试 **574/574 通过**。
4. **后续待扩展项（DS-TS / DS-TEST / MCP）**：在现有骨架与 SQL 协议稳定基线上继续扩充 TypeScript 类型擦除适配、极端高重名边界回归与面向 AI Agent 的只读 MCP 包装。
