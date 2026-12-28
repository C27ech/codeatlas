# 用 CodeAtlas 看 C# 和 JavaScript

已经能查到函数和方法定义、谁可能调用它、哪些地方读写成员、操作所在的分支条件，以及参数化计算结构骨架。**候选**表示找到了相关源码语法线索，实际运行时分派到哪个实现、写到哪个对象实例仍需结合源码核对。

## 用两份扣血代码试一下

在仓库根目录运行。无需安装 .NET 或 Node.js。

```bash
python3 -m pip install -r requirements.txt

# 1) 构建本地 SQLite 索引（纯 C#/JS 大型项目可加 --mode stream 走两遍流式低内存构建）
python3 -m codeatlas build examples/languages --mode stream

# 2) 按需执行无状态毫秒级查询（加 --json 输出结构化结果）
python3 -m codeatlas locate  --root examples/languages remaining
python3 -m codeatlas trace   --root examples/languages Health --kind write
python3 -m codeatlas trace   --root examples/languages health --kind write
python3 -m codeatlas compare --root examples/languages Demo.Player.Hit Player.hit
```

| 语言 | 调用和写入发生在哪里 | 候选定义 |
| --- | --- | --- |
| C# | [Player.cs 第 10 行](../examples/languages/Player.cs#L10) 把 `Rules.Remaining` 的结果写回 `Health` | [Rules.cs 第 5 行](../examples/languages/Rules.cs#L5) |
| JavaScript | [player.js 第 8 行](../examples/languages/player.js#L8) 把 `afterHit` 的结果写回 `this.health` | [rules.mjs 第 1 行](../examples/languages/rules.mjs#L1) 的 `remaining` 在导入时改名为 `afterHit` |

只有传入的伤害大于零时，两个示例才进入写入分支。两份代码采用相似的计算结构，但 CodeAtlas 不会跨语言自动断言两者对所有运行时输入都行为等价。

想单独分析某个文件，或启动本地三栏网页查看器，可运行：

```bash
python3 -m codeatlas analyze examples/languages/Player.cs --entry Hit
python3 -m codeatlas analyze examples/languages/player.js --entry Player.hit --json

# 独立启动极简本地网页界面（与 CLI 解耦）
python3 -m codeatlas.web_cli --root examples/languages --dist web/dist
```

`analyze` 逐文件解析，不写数据库；跨文件定位、追踪和对比请先运行 `build`。自动扫描默认跳过 `node_modules`、`dist`、`web`、`scripts`、`tests` 等目录；如果目标项目代码就在名为 `web` 的目录下，可直接把该目录传给 `build` 或 `--root`。

## 覆盖范围

| 语言 | 已接入 | 暂时的限制 |
| --- | --- | --- |
| C#（`.cs`） | 命名空间、类/结构体、构造函数、方法、属性 `get/set` 与箭头属性体、泛型类型与泛型方法调用（`Foo<int>.Bar<string>()`）、空条件成员访问与调用（`p?.Run(this)`）、按实参个数（arity）区分同类重载、常见 lambda | 不加载项目 NuGet 依赖或运行编译器。同参数个数的类型重载仍保留多个候选；虚方法多态分派、扩展方法、条件编译和跨文件分部类可能未闭合 |
| JavaScript（`.js`、`.mjs`、`.cjs`、`.jsx`） | 普通函数、箭头函数、类方法、嵌套函数、对象/数组解构成员读取（含嵌套、默认值、别名、稀疏数组与解构赋值，自动跳过 `require(...)` 伪成员读）、可选链访问与调用（`a?.b?.(x)`）、ES `import/export ... from` 重导出链、顶层 CommonJS 解构别名、高阶回调内层调用点、`new` / `await` 独立结构骨架 | 动态计算属性（`obj[expr]` / `obj?.[key]`）不瞎猜字段读；动态 `import()`、打包器路径别名、原型链运行期改写与 TypeScript（`.ts/.tsx`）暂未接入 |

- 同一行两次调用分别保留位置。`hp += d` 和 `hp++` 对已识别的成员各记一读一写。普通对象的 `p.hp` 即便找不到声明也能按成员名搜索，结果会提示对象类型待确认。
- 分支条件来自 `if/else` 和三元表达式；早退、短路、异常和循环等可能进一步限制实际执行。语法有误的文件会记入构建诊断，不中断其他文件索引。

## 底层接入与测试

- [tree_frontend.py](../codeatlas/frontends/tree_frontend.py)：基于 Tree-sitter 提取声明、读写、调用、分支与表达式骨架，位置按 1 起始行列和 UTF-8 字节偏移记录。
- [syntax_index.py](../codeatlas/syntax_index.py)：跨文件符号绑定、泛型名归一、重载参数个数过滤、ES/CommonJS 导入导出别名解析与局部同名遮蔽保护。
- [skeleton.py](../codeatlas/skeleton.py) 与 [stream_build.py](../codeatlas/stream_build.py)：参数化结构骨架提取及两遍流式分区入库（协议详见 [SQL_INDEX_V1.md](SQL_INDEX_V1.md)）。

复测命令：

```bash
python3 -B -m unittest tests.test_csharp_javascript tests.test_csharp_javascript_syntax_expansion -v
```
