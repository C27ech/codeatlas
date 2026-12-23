# CodeAtlas Web 工作台

> 编辑部级技术观察站 —— 把静态语义分析里的证据、条件、候选名称、缺口与跨架构差异，变成可核对的阅读视图。

React 18 + TypeScript + Vite 构建；无外部 CDN、远程字体或图片依赖。暖纸 / 墨色 / 钴蓝 / 朱红 / 松石绿；衬线大标题 + 无衬线正文 + 等宽数字与表达式。构建产物在 `web/dist`，由 Python 后端同源托管。

## 运行

环境没有全局 node/npm。以下命令在仓库 `web/` 目录执行：

```sh
export PATH="/Users/czt/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/node/bin:$PATH"
PNPM="node /Users/czt/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/pnpm/bin/pnpm.mjs"

$PNPM install              # 首次
$PNPM build                # tsc --noEmit + vite build → web/dist
$PNPM dev                  # 开发：http://127.0.0.1:5173，/api 代理到 127.0.0.1:8765
$PNPM preview              # 预览 web/dist：http://127.0.0.1:4173，/api 代理到 8765
```

- **默认走真实同源 `/api/*`**（相对路径，无硬编码主机端口）。生产由 `python3 -m codeatlas serve` 同源提供 `web/dist` 与 API。
- **仅开发用的 mock**：`VITE_USE_MOCK=1` 时在内存中模拟契约路由（`src/mock/`）；生产构建默认不包含 mock 代码（独立 `dist-mock` 构建才载入，`src/mock/` 不被入口引用）。命令：`$PNPM build:mock && $PNPM preview:mock`（http://127.0.0.1:4174）。
- 构建注记：DSH 运行时 Node 启用了 hardened runtime，无法 `dlopen` 采用 ad-hoc 签名的 rollup 原生二进制。`scripts/prepare-build.mjs` 会在存在 `@rollup/wasm-node` 时把 vite 解析的 rollup 指向 WASM 版本（产物一致）；正常 Node 环境也可直接工作。`pnpm` 11 不再读取 `package.json#pnpm`，因此不依赖 overrides。

## 路由

| 路由 | 页面 | 核心内容 |
|---|---|---|
| `/` | **总览** | 品牌/工作区状态；大标题与核心叙事；统计（函数 / 关系 / 结论 / 未知 / 汇编构建 / 模型请求）；6 个快捷问题（点击直达并执行）；证据强度台账；关键断言（可展开证据/前提/缺口/反例）；入口函数表；快照重建（增量/全量）与构建速览；最近活动；候选命名与补义待办；验收进度；阅读约定 |
| `/search?q=&kind=&entry=&build=&strength=&sel=` | **搜索** | 强搜索框 + 示例 chips + 过滤器（全部/行为/调用/字段/汇编 → 后端 `kind`/`language`，入口、构建、强度）；`GET /api/search`；按强度分组结果卡（位置、主体/候选名与原名、一句话行为、证据、缺口、命中原因）；右侧（<1180px 为抽屉）分层详情：首屏结论、条件/路径、原始片段、claim/evidence/反例；支持 URL 参数、空态/加载/错误/无结果（含范围说明） |
| `/explorer?focus=&file=&line=&op=&entry=&build=&depth=&rel=&entries=1` | **代码与关系** | 索引：实体 / 文件双标签（语言、仅入口、构建限定、搜索）；阅读视图（行号、主体 span、命中行、操作点轨标、原始功能）；操作点列表（关键操作优先 + 可展开证据 / 全部操作点）+ 结论与证据；焦点档案；自绘 SVG 局部关系图（`GET /api/graph`，失败回退客户端构图）：节点可点选、双击/设为焦点重新构图、关系开关、深度、自动入口条件、未知目标独立节点、折叠组、可访问路径列表、键盘可达 |
| `/propagation?field=` | **语义命名** | 字段索引 + 快照版本时间线；字段档案；**传播范围预览**（READS / WRITES / role_labels，明确不传播的边界：同偏移异主、结构族、通用形参）；交互命名表单（显示名、中文名、别名、作用域、备注、依据证据多选）；409 冲突面板（撤销已有并采用新名称 / 允许冲突并提交 / 改用已有名称 / 取消）；批注历史（确认 / 修正 / 撤销，撤销后实时残留检查）；候选 ≠ 事实、原名保留 |
| `/enrichment?plan=1&task=` | **模型补义** | provider 面板（disabled 零调用 / scripted 演示 / openai 未配置不可选；预算上限、已用/剩余、请求记录、tokens）；切换 provider（`POST /api/settings/llm`）；任务队列（类型 / 状态 / 优先级过滤与排序）；生成任务计划（health/all，幂等）；运行脚本模型（批量最多 3 条）/ 逐条运行 / 忽略；可展开任务卡：问题、为什么需要模型、可见证据、缺口；校验结果：通过的候选、待核实断言与反例、被拒项（原因代码 + 说明 + 原始条目）、弃答原因与缺失材料、原始校验对象 |
| `/artifacts` | **版本与构建** | 快照历史时间线（seq / label / 时间 / 统计 / rebuild 复用、分析、缓存、耗时；当前 / 正在查看 / 失败）；增量/全量重建；查看历史、设为当前/回滚；构建矩阵（x86-64/ARM64 × O0/O2：对象哈希前 12、编译器、flags、入口地址、函数表）；`same_result` / `split_same` 跨构建对照（值关系、apply 中间调用、条件选择/转移、结论）；演示观察记录与 T18（已观察边 vs 静态可能目标）、新增/删除演示观察；`MAPS_TO` 映射依据与边界 |
| `/verification` | **验收** | `GET /api/acceptance`：T01–T26 × 7 组（输入与图 / 数值与效果 / 调用与路径 / 补义与传播 / 模型与边界 / 版本与反馈 / 汇编与跨架构）；pass / partial / fail 三态徽章 + 证据 + 说明（可展开）；状态与能力域过滤；`/api/health` 健康检查与快照完整性；capabilities 支持子集与限制、diagnostics 未分析区域；接口失败显示明确错误与重试（保留已加载数据并标记） |
| `*` | 404 | 不补造内容；给出索引与命令面板入口 |

### 全局交互

- **命令面板**：`⌘K` / `Ctrl+K` 或 `/`（不在输入框时）打开；搜索页面、快捷问题、实体、文件；`↑ ↓` 选择、`↵` 打开、`esc` 关闭；顶部搜索按钮与移动端搜索图标也可打开。
- 顶栏：当前/历史快照 pill（→ 版本与构建）、模型请求 `used / max`（→ 模型补义）、API 状态（`/api` 或 `MOCK` 标识）、刷新当前快照、手动刷新按钮。
- 历史快照：从版本页“查看此版本”进入只读历史视图；全局横幅提供“返回当前视图 / 将 Sx 设为当前”；批注与标签按该快照 seq 的生效规则展示。
- 写操作统一走自绘 Toast；重建/回滚/撤销/忽略/删除等有确认对话框；不用 `alert()`。
- URL 可分享：搜索 `q/kind/entry/build/strength/sel`、Explorer `focus/file/line/op/entry/build/depth/rel/entries`、命名 `field`、补义 `task`、`plan=1`、验收 `#Txx`。
- 可访问性：语义化按钮/表单 label、`aria-expanded / aria-selected / aria-pressed / aria-current`、focus-visible、跳转到主要内容、模态焦点循环与 Esc、图表文字+形状冗余（强度不仅靠颜色）、关系图同内容可达路径列表、`prefers-reduced-motion`。
- 响应式：1440 精排；1024 两栏/降级侧栏；768 单栏；390 移动端（详见各 `*.css` 媒体查询）。无横向溢出。

## 数据接口（全部按 `docs/INTERNAL_CONTRACT.md` §2/§4/§5/§8）

`src/api.ts` 是唯一 API 入口；统一解析 `{error:{code,message,details}}` 为 `ApiError`，网络失败/非 JSON/空响应都有明确中文提示与重试路径；单个接口失败不会导致白屏（页面级 error/empty 状态 + 全局 ErrorBoundary）。

- 读取：`GET /api/health`、`/api/bootstrap?snapshot_id=`、`/api/search`、`/api/graph`、`/api/tasks`、`/api/settings/llm`、`/api/observations`、`/api/acceptance`、`/api/activity`、`/api/snapshots`。
- 写入：`POST /api/annotations`、`/api/annotations/{id}/revoke`、`/api/annotations/{id}/confirm`；`POST /api/tasks/plan`、`/api/tasks/run`、`/api/tasks/{id}/run`、`/api/tasks/{id}/dismiss`；`POST /api/settings/llm`；`POST /api/observations`、`DELETE /api/observations/{id}`；`POST /api/rebuild`、`/api/snapshots/{id}/activate`。
- 检索过滤按后端约定：`kind` 传结果种类（行为 → `claim`，调用 → `operation`，字段 → `field`），汇编 → `language=assembly`；`entry` 传入口函数名；`build` 传 `snapshot.builds[].id`；`strength` 传 proved/conditional/observed/candidate/unknown；`architecture/optimization/language` 亦可透传。结果强度优先展示 `strength_label`（如“原文命中”）。
- `GET /api/graph` 的 `relations` 传关系类型名（`CALLS,MAY_CALL,READS,WRITES,TRANSFERS_TO,MAPS_TO` 等）；接口失败或返回空图时自动使用快照的 operations/relations 在客户端构图（`src/lib/graph.ts`，同一套节点/边的线型语义）。mock 的 `/api/graph` 复用同一构图实现。
- 关系图与详情路径**不跨入口/构建拼路径**；未闭合目标显示为独立未知节点（`unknown_target` 兼容）；`OWNS`、`BINDS` 等关系有展示名。

## 设计系统

- 色板（`src/styles/base.css` `:root`）：纸 `#F5F2EA`、纸面 `#FBF9F4`、墨 `#171915`、墨版面 `#141713`、钴蓝 `#2446B5`、朱红 `#C7462C`、松石绿 `#1D6B57`、赭石 `#A2762A`、细描边 `#D8D2C2`。无紫色渐变；少量深墨面板作为重点（总览本版速览、传播契约、补义 provider、页脚 CTA）。
- 字体：`Iowan Old Style / Palatino / Georgia / Songti SC / STSong` 衬线标题；`PingFang SC` 等无衬线正文；`SF Mono / JetBrains Mono / ui-monospace` 展示表达式、地址与数字。不加载远程字体。
- 强度语义（颜色 + 形状 + 文字）：已证（松石绿实心圆，实线边）、条件成立（钴蓝半圆，虚线边）、已观察（墨色双环，点线边）、候选（赭石菱形，点线边）、未知（灰色空心圆，短虚线边）、冲突（朱红叉形，长短划线）；另有 `possible` 映射到条件线型。
- 组件：`components/ui.tsx`（Button / StrengthBadge / Tag / PageHeader / SectionHead / EmptyState / ErrorState / Skeleton / TextField / SelectField / SegmentedControl / Modal / ConfirmDialog / Callout 等）；`EvidenceView.tsx`（证据列表、可展开 ClaimBlock、缺口、反例）；`CodeViewer.tsx`（带轻量词法着色的只读阅读视图 + 行标记）；`GraphView.tsx`（自绘 SVG，布局/线型/标签/折叠组/路径/节点详情）；`SearchDetail.tsx`；`CommandPalette.tsx`；`Layout.tsx`。
- 动效克制：页面淡入上移 0.4s、模态 0.22s、hover 位移/描边、骨架 shimmer、加载条；`prefers-reduced-motion` 全场降级。

## 目录

```text
web/
  index.html  vite.config.ts  tsconfig.json  package.json
  scripts/prepare-build.mjs        # hardened Node 下的 rollup → wasm 解析修正
  src/
    api.ts  types.ts  App.tsx  main.tsx
    lib/     format.ts adapters.ts graph.ts hooks.ts nav.tsx
    state/   AppContext.tsx ToastContext.tsx
    components/ ui.tsx Layout.tsx CommandPalette.tsx EvidenceView.tsx CodeViewer.tsx GraphView.tsx SearchDetail.tsx
    pages/   DashboardPage SearchPage ExplorerPage PropagationPage EnrichmentPage ArtifactsPage VerificationPage NotFoundPage
    styles/  base.css chrome.css dashboard.css search.css explorer.css propagation.css enrichment.css artifacts.css verification.css misc.css index.css
    mock/    data.ts fileContents.ts search.ts mockApi.ts   # 仅 VITE_USE_MOCK=1
  dist/        # 构建产物（index.html + assets/*，随仓库提交/由后端托管）
  dist-mock/   # 可选开发 mock 预览构建（.gitignore）
```

## 已知限制 / 说明

- mock 为内存态（刷新页面恢复种子数据），仅用于无后端预览；真实构建不引用。`dist-mock` 可删，不影响 `dist`。
- 搜索的边界与范围说明完全以 `GET /api/search` 的 `parsed` / `coverage` 为准；后端在部分查询路径（如调用者检索）出现内部降级时，前端会原样展示 `coverage.note` 与提示，不把它当作完整答案。`coverage.truncated` 会显示“仅展示前 N 条”。
- 传播表单的 `evidence_refs` 只提供快照中可校验的 claim / operation id；任务内的 `E1…` 编号不是快照证据引用，避免触发 422。`role_labels` 完全来自 `effective_labels.operations` / 操作上的显式绑定，不按名称字符串推断。
- 观察记录按契约只叠加“已观察”标记，不改写静态目标集合；T18 文案动态读取演示记录。
- 固定栈三项观察（T23）等后端未接入验收实时计算的项目，以 `/api/acceptance` 返回为准；前端只展示并解释，不自行打分。
- 尚未实现：专门的快照 diff 视图、关系图缩放/拖动（节点较多时依赖深度/入口/关系过滤与图内横向滚动）、批量选择多个入口（后端支持数组，前端当前为单入口选择）。
