# CodeAtlas 大型工程索引 v1 · 后端及 DS 交接

## 稳定入口

纯 C#/JavaScript 语法索引用 `Store.publish_workspace()`。第一遍收集声明并把文件分析结果写到临时文件，第二遍逐文件绑定、入库；内存仍随声明数量和最大文件增长。跨快照复用内容和解析绑定都未变的分区，仍会重新解析、绑定并计算快照聚合。快照、索引、当前指针在同一事务发布。

```python
from codeatlas.store import Store
store = Store(db_path, root)
sid = store.publish_workspace()['snapshot_id']
reader = Store(db_path, root, read_only=True)
hits = reader.query_indexed('locate', 'hurt', snapshot_id=sid)
diff = reader.query_indexed('compare', 'onHurtBox', peer_target='_on_hurt_box_hurt', snapshot_id=sid)['rows'][0]
```

省略 snapshot_id 时在单次读事务内取当前版本。其他语言、制品或需要完整预处理的项目仍用 `build_snapshot` + `Store.save_snapshot`。CLI/Web 不自动切换。流式库不提供旧 ca-query-1 inspect 材料；显式 `get_snapshot_raw` 用存档源码在临时目录重新构建，需要相同分析版本和全量资源。旧物理索引迁移时保留为 legacy 表，不自动瘦身；旧快照可完整读取，缺新索引须重新发布，禁止查询时退回全文扫描。

现有 POST /api/query 也可发送如下请求。版本独立于 ca-query-1。不创建新页面，不改 Web 交互。未实现的 permission、locked 和 scope 请求必须拒绝，不得退回不受约束的查询。原 ca-query-1 无附加范围的 inspect 沿用原渲染器，按需取单个主体材料。带范围或权限的旧 inspect 暂不支持，需在接入前核对兼容性。旧 walk、lookup、完整快照、自然语言搜索及启动界面不在本次 SQL 快路径中。

```json
{"v":"ca-index-1","snapshot":"快照原始编号","op":"compare","args":{"target":"hp","expected_type":"Hero","kind":"write","limit":8}}
```

- `target` 是精确符号名、限定名或原始实体 ID，inspect 还接受原始操作 ID。locate 给出实体，inspect 给出位置、邻接关系及对应操作，trace 枚举主体的一跳操作，compare 在各主体内按操作类型和结构分组、少见优先。可用结果里的 ID 继续展开。未做跨多跳路径证明或行为等价判定。
- `anchor_entity` 优先同一实体、直接关系和共用操作的对象，`anchor_path` 是精确仓库相对路径，`expected_type` 优先精确的声明属主类型。均为排序提示，非权限或硬过滤，不推断跨项目同名类型相容。每路最多 32 个候选，主体内部按锚点调用方及路径各查前 128 处，提升最多约 32 处。未提升的对象可继续翻页。没有线索时不能承诺在同频写入中自动猜出用户目标。
- `limit` 默认 12，1–100，同时限定主体和各明细列表。`offset` 翻主体，`detail_offset` 翻明细，分别看 page.next_offset 和 more_edges、more_groups、more_counts、more_operations。翻页固定快照、排序参数和限制。`kind` 是操作类型。`module` 是操作所在目录（根目录 `.`），`shape` 为 compare 样例返回的结构串，二者用于 trace 下钻，不用于 compare。counts 是按目录和操作的计数，不随 shape 改变。source_line 为前 1024 字符，原始坐标保留。结果没有覆盖闭合保证，候选不得升级为运行事实。

- 只有 `locate` 在精确匹配后扩展：下划线、驼峰拆词，大小写折叠，按 `ca_token` 主键范围查词元和前缀，按实体去重。`matched_by` 标明命中依据。
- `compare` 加 `peer_target` 时两边必须分别唯一解析为函数，重名用实体 ID。按操作种类与骨架保留重复次数，返回 `shared`、`left_only`、`right_only` 和守卫、槽位、边及次序差异。每方最多 4096 个已记录操作，超限拒绝而不截断。此模式不分页、不接受锚点和下钻筛选；相同骨架不证明行为等价。

## 表与骨架约定

DDL 见 [partitions.py](../codeatlas/partitions.py)。`ca_string` 全库共享整数 ID，64 位指纹仅缩小候选，最终比对完整字符串。`ca_files/ca_path_lookup` 选择快照的 `ca_partition`，按分区解压源码取行。实体、边、操作、主体引用分别存于 `ca_node/ca_edge/ca_operation/ca_use`，`ca_near` 存邻接，`ca_counts/ca_cluster` 存聚合。`ca_ready` 表示发布完成。流式发布不写 `ca_detail`；完整分页快照的 usage、checks、packet 仅引用已有页，小快照仍内联兼容材料。调用方和目标可引用同一操作，不能对主体计数直接求和。

`codeatlas.frontends.tree_frontend.operation_skeleton(op)` 与 `codeatlas.skeleton.skeleton(op)` 是同一函数。输入为发布前操作字典：kind、language、write.source 或 display/new_value、read.display、call.callee_expr/callee_name 及有序 args、branch.test。输出 `(shape, slots)`。保留操作符、嵌套、调用末名和重复拼写的对应。`$` 是局部/接收者，`@` 是成员，`#` 是独立字面量槽，均为结构内变量，不作全库地址。用规范化骨架字符串的字典 ID 而非整行文本作键。`new Type(...)`、`await expr` 分别保留构造和等待节点，不与普通调用合并。按快照、主体、操作、字段身份隔离。未知字段绑定或空骨架单独保留，不许用空串聚在一起。首版处理公共表达式子集，无类型等价保证，最多 4096 字符、每片段 256 token、128 参数。结构或索引含义变化需升级协议和快照版本，重跑验收。

## 复测

```sh
python3 -m pip install -r requirements.txt
python3 -B -m unittest discover -s tests -p 'test_skeleton.py' -v
python3 -B -m unittest discover -s tests -p 'test_relational.py' -v
python3 -B -m unittest discover -s tests -q
python3 -B scripts/benchmark_large_workspace.py 20001 --padding-kib 0 --indexed
```

加 `--db 新路径` 可以留库，`--query-only --db 已有路径` 独立复测。读端在打开前拦截完整快照读取和页解码。每类先查高重名 hp，再查跨 C#、JS 的 100 个字段身份。报告各类首次与 P95、读进程峰值。读进程首次请求含 SQLite 首次连接，未清操作系统文件缓存。门槛 <200 MiB、首查及 P95 <30ms。写端独立记账。开发机一次无填充实测 20,001 文件，40,002 函数，100,005 操作，160,008 关系，源码 2,214,569 字节，库 743,575,552 字节，构建 31.27 秒、发布 25.05 秒，写进程峰值 2,632 MiB。样本为生成的小文件，不等同几 GB 真实复杂工程。这组数据为旧完整快照基线。

新流式基准（必须传 `--indexed`）：同一生成器，新库 76,402,688 字节（72.86 MiB），构建和发布 33.57 秒，写进程峰值 197.97 MiB。读进程峰值 16.39 MiB，全量入口调用 0 次。首次 locate 2.87 ms，101 次 P95 0.58 ms；另测 100 次高频前缀 P95 0.80 ms。首查有波动，早一轮为 7.83 ms。未清系统缓存。新门槛为库 <80 MiB、写峰 <400 MiB、两组 locate P95 均 <5 ms。上述旧基线持久化完整预处理，不能把差异全归因于字典压缩。

## 已落地模块与后续扩展工单

1. **DS-CS（已完成）**：C# 泛型类型/方法调用、空条件 `?.` 访问与调用、属性 `get/set` 与箭头属性体、按参数个数过滤同类重载（含同名遮蔽测试，见 `tests/test_csharp_javascript_syntax_expansion.py`）。
2. **DS-JS（已完成）**：JS 对象/数组嵌套解构成员读、可选链、ES `import/export ... from` 重导出链、顶层 CommonJS 解构别名及高阶回调调用点保留。
3. **CLI / Web 分离与按需浏览接口（已完成）**：无状态命令行入口 `codeatlas/cli.py`（禁止导入 `server.py`，直接只读调用 `Store.query_indexed`）与独立 Web 入口 `codeatlas/web_cli.py` + `codeatlas/index_browse.py`（`/api/index/status|files|entities|source`，流式库零整包反序列化，见 `tests/test_cli_web_separation.py`）。全量测试 **574/574 通过**。
4. **后续待扩展项（DS-TS / DS-TEST / MCP）**：在现有骨架与 SQL 协议稳定基线上继续扩充 TypeScript 类型擦除适配、极端高重名边界回归与面向 AI Agent 的只读 MCP 包装。
