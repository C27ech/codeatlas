# CodeAtlas

**CodeAtlas 是一个在本地运行的代码搜索工具，帮你读懂和维护刚接手的项目。**

准备改代码时，先搜一下函数名，看哪些地方调用了它。也可以搜字段名，找出谁在读它、谁在改它。点一下搜索结果里的文件名和行号，就能看到对应的代码。

## 只改扣血规则，会影响库存吗？

假设你要让玩家受伤后至少剩 1 点生命值。你在示例项目里找到了一个叫 [`clamp_sub`](examples/health/state.py#L20-L22) 的函数，它保证扣完后不会低于 `0`。能直接把 `0` 改成 `1` 吗？

在 CodeAtlas 里搜 `哪里调用了 clamp_sub？`，能找到三处调用。

| 用途 | 点开看源码 |
| --- | --- |
| 扣生命值 | [`update_health`，第 31 行](examples/health/state.py#L31) |
| 扣护盾值 | [`update_shield`，第 42 行](examples/health/state.py#L42) |
| 扣库存数量 | [`update_inventory`，第 53 行](examples/health/state.py#L53) |

**直接改 `clamp_sub` 会让库存也扣不到零。** 只想改扣血规则，就先看 `update_health`。如果要改共用函数，记得把护盾和库存也一起测一遍。

## 运行示例

准备好 Git 和 Python 3.9 或更高版本。在 macOS 或 Linux 终端运行下面的命令，无需配置 AI 或安装 Node.js。

```bash
git clone https://github.com/C27ech/codeatlas.git
cd codeatlas
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements.txt
python3 -m codeatlas serve
```

打开 [http://127.0.0.1:8765](http://127.0.0.1:8765)，点击 **搜索**，输入 `哪里调用了 clamp_sub？`，按回车。点击结果中的行号，就能逐一查看上面三处代码。

## 用在自己的项目里

在终端按 `Ctrl+C` 停止示例服务。留在 `codeatlas` 目录，把下面的路径换成你的项目目录，再启动服务。

```bash
python3 -m codeatlas serve --root "/你的项目路径" --dist web/dist
```

刷新[本地页面](http://127.0.0.1:8765)，搜一个你认识的函数名。以后在编辑器里改完代码，点击 **版本与构建 → 增量重建**，再搜索就能看到更新后的结果。

## 它是怎么找到这些代码的？

CodeAtlas 读取项目文件，把函数、字段和使用它们的代码行连起来，将这些关系保存在项目的 `data/codeatlas.sqlite3` 中。它不会运行你的程序或修改源码，默认也不会调用 AI。

目前支持部分 Python、C、ARM64 和 x86-64 汇编代码，也能读取约定格式的 JSON 文件。默认会跳过 `tests`、`web` 等目录，复杂的调用也可能漏掉或判断错。**搜不到结果，不能说明没人用。** 修改前请核对源码，改完后运行项目测试。

[更多示例和界面截图](docs/TECHNICAL_REFERENCE.md#界面一览) · [命令和配置](docs/TECHNICAL_REFERENCE.md) · [实现原理](docs/ARCHITECTURE.md) · [最新 CA62-10 交付与已知限制](docs/v062/CA62_10_DELIVERY.md) · [CA62-08/09 交付](docs/v062/CA62_09_DELIVERY.md) · [v0.6.2 首批记录](docs/V062_CA62_00_07_DELIVERY.md) · [MIT 许可](LICENSE)
