# CodeAtlas v0.6.2 · 首批 CA62-00 至 CA62-07 交付与复测

**起点** `8c27cc9c01a0e78c492523ae9dc57d45a8c7bdfe`（分析版本 `ca-2026.12.13`、规则 `rules-v0.3`）
**本批代码提交** `0b7dd24ee2b5dc719805f2bffa926e17e8d072ad`；分析版本升至 **`ca-2026.12.14`**（M1 判等规则变更），规则版本保持 `rules-v0.3`。
**范围** 只完成工单首批 CA62-00..07（M0/M10a/M6a + M1），不把 M2–M5、M6b–M10b 或后续 B5–B8 记为已通过；不启动真实模型、外部大样本或自动修改。

## 1. 基线、环境与冻结复采

- 工作区：独立临时数据库/观测目录；产品根 `/Users/czt/Documents/ChatGPT/代码可读性改良`。未改历史审计、旧参考表、`工程框架/v0.6.2/` 与 `docs/review/` 材料。
- 环境：Python 3.9.6、pycparser 2.23、Apple clang 21.0.0、macOS arm64；本机 PATH 无 Node（不影响首批：未构建前端、未做真实浏览器录测，WebKit 旧回归另列）。
- 基线已保存到 [docs/v062/ca62_00_07/before/](v062/ca62_00_07/before/)：
  - 原单元测试 **417/417**；
  - 独立 identity 复审 **21/59**（38 偏差）；独立关系观察 `relations.py` 可运行；
  - 旧 gate **33/110**（预期红基线）；
  - 只读参考复测 **21903 行 / 561 偏差**：algebra.int 60 错证、algebra.u32 60 错证；guards 204 错收+84 错拒；machine x86 48 错、ARM64 60 错+45 未决； bytes 0 偏差；
  - 首次查询/工作负载记录：`workload.py` 基线见审计材料；本轮修改后另存（函数 1186、检查 8248，全部已建模覆盖为 partial）。
- 原始冻结清单 24 套、26276 行七张参考表；身份/列/摘要/唯一 ID 由新验收器复核（见 §4）。

## 2. CA62-00..07 逐项结果

| 工单 | 状态 | 实现与证据 |
|---|---|---|
| CA62-00 版本基线与定位 | **完成首批** | 保存起点/环境/417/identity21/gate33/参考561 于 `before/`；本报告与规则卡公开当前实际支持和缺口；README 更新当前 v0.6.2 首批状态和残余；旧历史成绩不当作修后成绩 |
| CA62-01 M10a 冻结身份 | **完成** | `codeatlas/v062_acceptance.py` 校验 24 套冻结 suites：缺组、重号、空正控、计数不符、空/缺源摘要均报 invalid；候选 `scripts/v062_acceptance.py` 复核冻结清单计数、源 SHA、`验算表/目录.json` 及七表 SHA/列/行数/唯一 ID |
| CA62-02 M10a 独立判据 | **完成（首批范围）** | 新独立入口 `scripts/v062_acceptance.py`：12 个 gate probe 在绿色夹具上逐一单点变异并命中指定 probe 码（12/12）；19 份断言样例 shape 19/19、资格 19/19；7 表输入完整性 26276 行；M1 代数实际适配 6320/6320 全对；其余 6 表及 core59 适配器按规则留 `not_run` 并写出原因；identity59 作为历史外部参考单独观察（48/59） |
| CA62-03 M6a 类型与证据 | **完成首批** | `codeatlas/proof_types.py`：`ca-assertion-1` 四谓词（`normal_return / return_scale / strict_decrease / external_call`）类型化参数、形状校验（独立标准库 JSON-Schema 2020-12 子集）、引用层与语义层分离；支持组/独立根闭环；断言 19/19 符合样例的 shape 与资格；错误样例覆盖空域、错槽、异主体、过期规则、生命周期 quaran 隔离、冲突、错误 quantifier/exit |
| CA62-04 M0 旧规则隔离 | **完成首批** | `codeatlas/proof_policy.py` 注册五类旧风险窗口（M1–M5，版本 `<=ca-2026.12.13`），旧快照读取投影保留原值/summary/证据但标 `legacy_rule_unverified`、`proof_eligible=false`、`strength=unknown`、`lifecycle=quarantined`；实体旧 `result/tags/poly_signature` 保留为 `legacy_original_*` 且不再进入新数值证明搜索；`EQUIV_FOR`/structure value families 标 quarantined；旧库原 SQLite 内容不被改写；搜索不再把旧记录列 `proved`；旧新两组独立根支持删一组仍有另一组（环互证不成立）；断点/查询不触发旧风险传播 |
| CA62-05 M1.1 局部判等 | **完成** | `codeatlas/polynomial.py` + engine 接入：一次比较共享绑定原子表；域白名单 int/u32；字面量先按 u32 模归一再消零；x=y、2x=2y、x−y=y−x 不证等；u32 2^32 判零、int 不判零；支持 + - *、一元负号、交换/分配/消零 |
| CA62-06 M1.2 证书与见证 | **完成首批** | `compare_polynomials` 返回 `poly-cert-1`：域映射（int→math_int,u32→u32_mod）、原子表、左右规范项表、差项表、预算用量和限制；项表相同出 `equal` 证书；项表不同仅在有具体可复算输入时出 `different+witness`，否则 `unknown(normal_forms_differ)`；`engine.polynomial_certificate / verify_polynomial_witness` 暴露；6320 参考对与每域 500 变形由独立算法复测 |
| CA62-07 预算与终止 | **完成首批** | 深度128、有效项4096、累计乘积对65536、次数128、系数位长16384、展示4096；乘法前按剩余预算检查项对、零乘单列；超限 `unknown` + reason + usage/limits；展示截断只在比较后发生，不影响判等；阈值前/恰好/超一资源记录 19 条已存 |

## 3. 修复前后差异（实际运行）

| 观测 | 修复前 `8c27cc9` | 修复后 `ca-2026.12.14` |
|---|---:|---:|
| 旧自动化测试 | 417/417 | **429/429**（+12 `test_v062_first_batch.py`，全部通过） |
| 参考复测总偏差 | 561 | **441**（-120） |
| algebra.int | 3100 match / **60 false_equal** | **3160 match / 0 false_equal** |
| algebra.u32 | 3100 match / **60 false_equal** | **3160 match / 0 false_equal** |
| guards.compatible（未在本批修） | 441 match / 204 FP / 84 FN | 不变（留 CA62-08/09） |
| machine.x86_64 / arm64（未在本批修） | 442/48；435/60+45 | 不变（留 CA62-21..24） |
| bytes.model | 13824 match | 不变 |
| 独立 identity 复审 | 21/59 | **48/59**（+27 精确修复，余 11 按工单归属） |
| 旧 gate（历史口径，保持原样运行） | 33/110（77 未满足） | **39/110**（71 未满足；+6：identity-int/u32、commute-int/u32、permutation-int/u32；0 回归） |
| 新独立验收器首轮 | 未建 | algebra **6320/6320**；12/12 gate probes 被拒；19+19 断言匹配；26276 行完整性通过 |
| 500 变形×2 域 | 未接通 | 各 500/384 distinct、返回真 174、false_equal 0、missed_equal 0、交换律漏判 0 |
| 本文工作负载（当前源码） | — | 1186 函数全有 C01/C03/C05/C07、packets、usage、impact；8248 checks 全 `partial` |

**identity 剩余 11 项及归属（未声称通过）**：`C-if`→M3；`S-no-wrong-closed / S-reads-unique / S-ternary / S-twice`→M4；`V-normal-return / V-alias-tags / V-alias-signature / V-references / V-slot-map`→M6b；`L-finite`→M7。

**旧 gate 残余**：仍为红（71/110 未满足），包括 guards/machine、C/Python/IR 前端、state 证据、搜索否定、结构/模型等后续批次；不能用本批 39/110 宣布产品放行。

## 4. 独立复测命令与产物

```sh
# 本批新增独立验收（读冻结材料，只读产品）
python3 -B scripts/v062_acceptance.py --out docs/v062/ca62_00_07/after/acceptance-first.json

# 原始只读参考适配器（基线红，代数部分修复后仅余 guards/machine 偏差）
python3 -B 工程框架/v0.6.2/参考复测.py --data-only
python3 -B 工程框架/v0.6.2/参考复测.py > docs/v062/ca62_00_07/after/reference-after.json

# 原有历史检查保持可用（不修改）
python3 -B docs/review/identity-8c27cc9/review.py --check   # 48/59，剩余11项已列
python3 -B docs/review/identity-8c27cc9/relations.py --check
python3 -B audit-full/run.py --gate                         # 39/110，仍红基线

# 旧独立回归（逐条带 --check；http_probe.py 无参数），本轮全部退出 0
python3 -B docs/review/context-37bbe1d/review.py --check
python3 -B docs/review/context-37bbe1d/validator.py --check
python3 -B docs/review/context-37bbe1d/accessors.py --check
python3 -B docs/review/context-37bbe1d/http_probe.py
python3 -B docs/review/preprocess-a983770/review.py --check
python3 -B docs/review/preprocess-a983770/validator.py --check
python3 -B docs/review/alias-lifetime-75447b5/review.py --check
python3 -B docs/review/alias-lifetime-75447b5/validator.py --check
python3 -B docs/review/alias-lifetime-75447b5/byte_grid.py --check
python3 -B docs/review/byte-origin-eae43f99/review.py --check
python3 -B docs/review/byte-origin-eae43f99/validator.py --check
python3 -B docs/review/storage-4583e12/review.py --check
python3 -B docs/review/storage-4583e12/validator.py --check
python3 -B docs/review/temporal-5653efe/review.py --check
python3 -B docs/review/vg1-6e74377/vg_review.py --check
python3 -B docs/review/ownership-873d397/review.py --check
python3 -B -m unittest discover -s tests -v
```

说明：上面循环仅为示意，实际执行时分别带 `--check`（`http_probe.py` 无参数）逐条记录退出码；本批实际运行的完整清单与输出保存于 `docs/v062/ca62_00_07/after/`（`acceptance-first.json`、`reference-after.json`、`legacy-gate.json`、`identity-review.json`、`relations.json`、`resource-budgets.json`）。

- 新独立验收器 `acceptance-first.json`：`status=pass`；frozen 24套/源摘要通过；26276 行/七表摘要通过；algebra 6320/6320；19/19 断言 shape+eligibility；12/12 probes；legacy isolation checks 全过；meta 500×2 pass；core59 `not_run`（M2–M5 适配器未接通，明确列 59 项及分组）；identity59 外部参考 observation 48/59；其它 6 表 `not_run`（仅输入完整性，不计通过）。
- 参考表只读重判：402 个等式证书（201/域）左右项表一致；5918 个参考反例（2959/域）独立复算见证通过；产品自携见证搜索每域 2608 行给出 `different` 可复算见证，351 行保留 `unknown(normal_forms_differ)`（没有把不同表直接当不等式证明）；0 误证/0 漏判。
- 资源记录 `resource-budgets.json` 19 条：depth/terms/product_pairs/degree/coefficient_bits/display 的阈值前、恰好、超一与 u32 先归一对照，均符合规则卡。

## 5. 残余问题、未运行与边界（供独立复审）

1. **只修到 M1 数值判等**：M2 条件/假设、M3 Python/C/IR 前端与作用域、M4 状态/提供者/生命周期、M5 机器语义、M6b 定稿/关系、M7 搜索/查询、M8 发布恢复、M9 图/统计均不在本批；`guards`、`machine` 等参考偏差仍在。
2. **旧规则隔离是读视图隔离，不是重建**：旧 `.13` 快照保留可读历史字段与原始 SQLite 内容，但所有旧版证明派生在当前消费视图降为 `unknown/quarantined`、不进入 `proved`；旧快照的完整恢复需按 `ca-2026.12.14` 重建（M0 后续重建/解除规则在 M8/M10b 完整落实）。`proof_policy` 对无 `analysis_version` 的人工合成快照仅在显式 `legacy_rule_unverified` 标记时隔离，以避免破坏未标版本的历史单元夹具；真实旧库带 `ca-2026.12.13` 自动命中。
3. **证明交换格式仅四种谓词**：其它谓词/作用域/模型任务须后续注册；`ca-assertion-1` schema 外键只验证已声明注册表；本批不把模型候选升级为程序事实。
4. **预算**：超限返回 unknown+原因，不宣称复杂输入下无限终止；多项式模块仅处理 `int/u32` 内建整数，不含位宽、浮点、布尔转换、重载、异常/效果；M3 才能扩展。
5. **未做**：真实模型请求/费用、外部大型汇编样本、真人阅读/维护效果、WebKit 建站录测、M2–M9 完整范围；扩展验收仍为 4 通过 / 2 部分 / 0 失败 / 8 未运行（T29/T31 partial 不变）；B5 未启动。
6. **本批覆盖边界**：workload 8248 检查全部为 `partial`（按已建模范围，不称全工程闭合）；新验收器 `core59` 全部 59 项、`identity59` 中 11 项、6 张数学表语义适配器为 `not_run`，不是通过；旧 gate 仍 71/110 未满足，禁止以本报告宣布 v0.6.2 正式放行。

## 6. 实际提交与产物

- 代码/测试/文档提交：`0b7dd24ee2b5dc719805f2bffa926e17e8d072ad`（[commit](https://github.com/C27ech/codeatlas/commit/0b7dd24ee2b5dc719805f2bffa926e17e8d072ad)，父提交 `8c27cc9`；随后仅提交交付记录/占位符更新）。
- 变更文件：`codeatlas/polynomial.py`（新）、`codeatlas/proof_types.py`（新）、`codeatlas/proof_policy.py`（新）、`codeatlas/v062_acceptance.py`（新）、`codeatlas/assertion_schema.json`（新，产品侧交换 schema）、`codeatlas/engine.py`、`codeatlas/search.py`、`codeatlas/query_api.py`、`codeatlas/server.py`、`codeatlas/structure_builder.py`、`codeatlas/__init__.py`、`scripts/v062_acceptance.py`、`tests/test_v062_first_batch.py`、`tests/test_enrichment.py`、`web/src/mock/data.ts`、文档；未改 `docs/review/`、`工程框架/`、`audit-full/`。
- 复跑材料：`docs/v062/ca62_00_07/before/`、`docs/v062/ca62_00_07/after/`、`docs/v062/CA62_M1_RULES.md`、`docs/v062/ca62_00_07/delivery.csv`。
