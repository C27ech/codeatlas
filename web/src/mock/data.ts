/**
 * 开发期 mock 种子数据（仅 VITE_USE_MOCK=1 时载入）。
 * 按 docs/INTERNAL_CONTRACT.md v1 与 lead 的对接约定构造，供页面联调与视觉验收。
 * 生产构建默认不引用本模块。
 */
import type {
  Acceptance,
  AcceptanceItem,
  ActivityItem,
  Annotation,
  AnnotationCreateInput,
  Bootstrap,
  Build,
  Claim,
  EffectiveEntityLabel,
  EffectiveLabels,
  EffectiveOperationLabel,
  Entity,
  EvidenceRef,
  LlmSettings,
  Observation,
  Operation,
  OperationTarget,
  Relation,
  Snapshot,
  SnapshotStats,
  SourceFile,
  Structure,
  Task,
  TaskValidation,
} from '../types';
import * as FC from './fileContents';

export const HEALTH_STATE = `"""玩家状态字段布局（布局 V2）。字段名保持未命名占位。"""


class PlayerState:
    """玩家对象：field_18 与 field_24 是两个待命名数值字段。"""

    def __init__(self) -> None:
        self.field_18: int = 100
        self.field_24: int = 50
        self.field_30: int = 0


class InventoryState:
    """库存对象：与 PlayerState 的 field_18 同偏移，但领域独立。"""

    def __init__(self) -> None:
        self.field_18: int = 0
`;

export const HEALTH_RULES = `"""生命值 / 护盾 / 库存的钳位扣减样例。候选名来自界面线索，不是原始声明。"""

from examples.health.state import InventoryState, PlayerState


def update_health(state: PlayerState, d: int) -> int:
    old = state.field_18
    new = old - d if old > d else 0
    state.field_18 = new
    return new


def update_shield(state: PlayerState, d: int) -> int:
    old = state.field_24
    new = old - d if old > d else 0
    state.field_24 = new
    return new


def update_inventory(state: InventoryState, d: int) -> int:
    old = state.field_18
    new = old - d if old > d else 0
    state.field_18 = new
    return new


def take_damage(state: PlayerState, d: int) -> int:
    return update_health(state, d)


def read_health_bar(state: PlayerState) -> int:
    return render_health_bar(state.field_18)


def render_health_bar(value: int) -> int:
    return value
`;

export const HEALTH_DRIVER = `"""带有循环的示例：循环尚未建模，只保留诊断与缺口。"""


def drain(items: list[int]) -> int:
    total = 0
    for item in items:
        total += item
    return total
`;

const NOW = '2026-12-23T08:36:00+08:00';

function lineOf(text: string, needle: string, nth = 1): number {
  const lines = text.split('\n');
  let found = 0;
  for (let i = 0; i < lines.length; i++) {
    if (lines[i].includes(needle)) {
      found += 1;
      if (found === nth) return i + 1;
    }
  }
  return 1;
}

function lineSpan(text: string, needle: string, nth = 1): { start_line: number; end_line: number; start_col: number; end_col: number } {
  const line = lineOf(text, needle, nth);
  return { start_line: line, start_col: 1, end_line: line, end_col: Math.max(1, (text.split('\n')[line - 1] ?? '').length) };
}

function hex(n: number): string {
  return `0x${n.toString(16).toUpperCase()}`;
}

/* ------------------------------------------------------------------ */
/*  文件                                                               */
/* ------------------------------------------------------------------ */

const FILES: SourceFile[] = [
  { id: 'file:examples/dispatch.py', path: 'examples/dispatch.py', language: 'python', role: 'example', title: 'dispatch.py', lines: FC.dispatch_py.split('\n').length - 1, hash: '5b3c4d7e91aa0c2f6d6b7c0f', size: FC.dispatch_py.length, content: FC.dispatch_py, build_ids: [] },
  { id: 'file:dispatch.c', path: 'dispatch.c', language: 'c', role: 'source', title: 'dispatch.c', lines: FC.dispatch_c.split('\n').length - 1, hash: 'aa968b2dd8a1', size: FC.dispatch_c.length, content: FC.dispatch_c, build_ids: ['x86_64-o0', 'x86_64-o2', 'arm64-o0', 'arm64-o2'] },
  { id: 'file:examples/health/state.py', path: 'examples/health/state.py', language: 'python', role: 'example', title: 'state.py', lines: HEALTH_STATE.split('\n').length - 1, hash: 'c18f3e5a71ce', size: HEALTH_STATE.length, content: HEALTH_STATE, build_ids: [] },
  { id: 'file:examples/health/rules.py', path: 'examples/health/rules.py', language: 'python', role: 'example', title: 'rules.py', lines: HEALTH_RULES.split('\n').length - 1, hash: 'd7a31d0f31aa', size: HEALTH_RULES.length, content: HEALTH_RULES, build_ids: [] },
  { id: 'file:examples/health/driver.py', path: 'examples/health/driver.py', language: 'python', role: 'example', title: 'driver.py', lines: HEALTH_DRIVER.split('\n').length - 1, hash: 'b42f0a9e13c7', size: HEALTH_DRIVER.length, content: HEALTH_DRIVER, build_ids: [] },
];

const ASM_SPECS = [
  {
    id: 'arm64-o0', arch: 'arm64', opt: 'O0', label: 'ARM64 · O0',
    objectHash: '88eb141711cdc20ad78e7743179a96cd49c473f92f88adf97002ac31a2268917',
    flags: '-std=c17 -target arm64-apple-macos13 -O0',
    asm: 'fixtures/asm/arm64_O0.s', listing: 'fixtures/asm/arm64_O0.lst',
    content: FC.asm_arm64_O0_s, listingContent: FC.asm_arm64_O0_lst,
    addrs: { fixed: 0x0, apply: 0x2c, twice: 0x58, choice: 0x70, bonus: 0xb8, external: 0xd0, same_result: 0xfc, sum: 0x144, split_choice: 0x160, split_same: 0x1c0 } as Record<string, number>,
    names: ['fixed', 'apply', 'twice', 'choice', 'bonus', 'external', 'same_result', 'sum', 'split_choice', 'split_same'],
  },
  {
    id: 'arm64-o2', arch: 'arm64', opt: 'O2', label: 'ARM64 · O2',
    objectHash: '1349ea28647f2c9b3a5cca5c47f60b368ea82374bd4264bbe8f8c3f7624716fd',
    flags: '-std=c17 -target arm64-apple-macos13 -O2',
    asm: 'fixtures/asm/arm64_O2.s', listing: 'fixtures/asm/arm64_O2.lst',
    content: FC.asm_arm64_O2_s, listingContent: FC.asm_arm64_O2_lst,
    addrs: { fixed: 0x0, twice: 0x8, choice: 0x10, bonus: 0x30, external: 0x38, same_result: 0x44, sum: 0x64, split_choice: 0x6c, split_same: 0x80 } as Record<string, number>,
    names: ['fixed', 'twice', 'choice', 'bonus', 'external', 'same_result', 'sum', 'split_choice', 'split_same'],
  },
  {
    id: 'x86_64-o0', arch: 'x86_64', opt: 'O0', label: 'x86-64 · O0',
    objectHash: '4a8e12ba086b71a2ac478e421621d9d34ffbedcb22ed3d7416555e6c6cba6622',
    flags: '-std=c17 -target x86_64-apple-macos13 -O0',
    asm: 'fixtures/asm/x86_64_O0.s', listing: 'fixtures/asm/x86_64_O0.lst',
    content: FC.asm_x86_64_O0_s, listingContent: FC.asm_x86_64_O0_lst,
    addrs: { fixed: 0x0, apply: 0x20, twice: 0x40, choice: 0x50, bonus: 0x90, external: 0xa0, same_result: 0xd0, sum: 0x110, split_choice: 0x120, split_same: 0x170 } as Record<string, number>,
    names: ['fixed', 'apply', 'twice', 'choice', 'bonus', 'external', 'same_result', 'sum', 'split_choice', 'split_same'],
  },
  {
    id: 'x86_64-o2', arch: 'x86_64', opt: 'O2', label: 'x86-64 · O2',
    objectHash: '44bba3e09c087b688ee2597241c19b6f5dc2f7ed9f2c6e86d8e14df54db80d7c',
    flags: '-std=c17 -target x86_64-apple-macos13 -O2',
    asm: 'fixtures/asm/x86_64_O2.s', listing: 'fixtures/asm/x86_64_O2.lst',
    content: FC.asm_x86_64_O2_s, listingContent: FC.asm_x86_64_O2_lst,
    addrs: { fixed: 0x0, twice: 0x10, choice: 0x20, bonus: 0x40, external: 0x50, same_result: 0x60, sum: 0x80, split_choice: 0x90, split_same: 0xb0 } as Record<string, number>,
    names: ['fixed', 'twice', 'choice', 'bonus', 'external', 'same_result', 'sum', 'split_choice', 'split_same'],
  },
];

for (const spec of ASM_SPECS) {
  FILES.push({
    id: `file:${spec.asm}`, path: spec.asm, language: 'assembly', role: 'assembly', title: spec.asm.split('/').pop(), lines: spec.content.split('\n').length - 1, hash: spec.objectHash.slice(0, 12), size: spec.content.length, content: spec.content, build_ids: [spec.id],
  });
  FILES.push({
    id: `file:${spec.listing}`, path: spec.listing, language: 'text', role: 'listing', title: spec.listing.split('/').pop(), lines: spec.listingContent.split('\n').length - 1, hash: spec.objectHash.slice(0, 12), size: spec.listingContent.length, content: spec.listingContent, build_ids: [spec.id],
  });
}

/* ------------------------------------------------------------------ */
/*  实体                                                               */
/* ------------------------------------------------------------------ */

const PY_META: Record<string, { result: string; summary: string; tags: string[]; structure: string[]; status?: string; entry?: boolean }> = {
  twice: { result: '(x * 2)', summary: '正常返回 x * 2。', tags: ['returns_double', 'pure_candidate', 'expression'], structure: ['arithmetic', 'no_branch'], entry: true },
  bonus: { result: '(x + 10)', summary: '正常返回 x + 10。', tags: ['expression'], structure: ['arithmetic', 'no_branch'] },
  add_self: { result: '(x + x)', summary: '正常返回 x + x，与两倍在整数域等价。', tags: ['returns_double', 'pure_candidate', 'expression'], structure: ['arithmetic', 'no_branch'] },
  apply: { result: '$r1', summary: '调用形参 rule(x)；目标取决于调用方的函数实参绑定。', tags: ['callback_dispatch', 'external_call'], structure: ['call', 'param_bound'], status: 'partial' },
  fixed: { result: '(x * 2)', summary: '固定绑定 twice；正常返回 x * 2。', tags: ['returns_double', 'fixed_target'], structure: ['call', 'binding', 'inlined_result'], entry: true },
  choice: { result: '(flag ? (x * 2) : (x + 10))', summary: '按 flag 选择 twice 或 bonus；结果为 flag ? x*2 : x+10。', tags: ['conditional_target', 'returns_choice'], structure: ['select', 'conditional_call'], entry: true },
  same_result: { result: '(x * 2)', summary: '按 flag 选择 twice 或 add_self；两条路径数值结果相同。', tags: ['returns_double', 'conditional_target', 'same_result'], structure: ['select', 'conditional_call', 'equivalent_result'], entry: true },
  external: { result: '$r1', summary: '外部传入的 rule 目标未定；只知调用 apply(rule, x)。', tags: ['open_target', 'callback_dispatch'], structure: ['call', 'open_binding'], status: 'partial', entry: true },
  keep_effect: { result: '0', summary: '正常返回零；flag 为真时先调用一次 rule(x)，副作用可能保留。', tags: ['returns_zero', 'conditional_call', 'keep_effect'], structure: ['select', 'multiply_by_zero', 'call_preserved'], entry: true },
  called_twice: { result: '$r1 - $r2', summary: '两次独立调用 rule(x)，返回两者之差；不能假定结果相同。', tags: ['two_evaluations', 'callback_dispatch'], structure: ['call', 'call', 'subtraction'], entry: true },
  called_once: { result: '0', summary: '只调用一次 rule(x)，同一结果复用两次；正常返回零。', tags: ['returns_zero', 'single_evaluation', 'effect_preserved'], structure: ['let', 'subtraction', 'call_preserved'], entry: true },
  square: { result: '((x + 1) * (x + 1))', summary: '两个分支分别为平方展开式；正常返回 (x + 1) * (x + 1)。', tags: ['returns_square', 'branch_normalized'], structure: ['select', 'arithmetic'], entry: true },
};

const HEALTH_META: Record<string, { result: string; summary: string; tags: string[]; structure: string[]; entry?: boolean; status?: string }> = {
  update_health: { result: 'max(old - d, 0)', summary: '读取 field_18，钳位扣减后写回；old > d 时严格下降。', tags: ['clamp_decrement', 'field_write', 'strict_decrease_conditional'], structure: ['read', 'select', 'write'], entry: true },
  update_shield: { result: 'max(old - d, 0)', summary: '读取 field_24，钳位扣减后写回；与生命值共享算法，不共享名称。', tags: ['clamp_decrement', 'field_write'], structure: ['read', 'select', 'write'], entry: true },
  update_inventory: { result: 'max(old - d, 0)', summary: '读取 InventoryState.field_18，钳位扣减后写回；独立领域。', tags: ['clamp_decrement', 'field_write'], structure: ['read', 'select', 'write'], entry: true },
  take_damage: { result: 'max(old - d, 0)', summary: '入口包装：把 PlayerState 与 d 传给 update_health。', tags: ['entry_wrapper', 'clamp_decrement'], structure: ['call'], entry: true },
  read_health_bar: { result: 'state.field_18', summary: '读取 field_18 并传入 render_health_bar，是 health_bar 界面线索的绑定点。', tags: ['reads_field', 'ui_clue'], structure: ['read', 'call'], entry: true },
  render_health_bar: { result: '(value)', summary: '界面显示桩函数：接收数值并原样返回。', tags: ['ui_helper'], structure: ['identity'] },
};

type PyFunc = { name: string; line: number; signature: string; params: { name: string; kind: string; type: string }[] };

function scanPy(text: string): PyFunc[] {
  const lines = text.split('\n');
  const out: PyFunc[] = [];
  for (let i = 0; i < lines.length; i++) {
    const m = /^def\s+(\w+)\((.*?)\)\s*->\s*([^:]+):/.exec(lines[i]);
    if (!m) continue;
    const name = m[1];
    const rawParams = m[2].trim();
    const params: { name: string; kind: string; type: string }[] = [];
    if (rawParams) {
      for (const part of rawParams.split(',')) {
        const [pname, ptype] = part.split(':').map((s) => s.trim());
        if (!pname) continue;
        params.push({ name: pname.replace(/["*]/g, ''), kind: ptype === 'bool' ? 'bool' : ptype === 'Rule' ? 'rule' : 'num', type: (ptype ?? '').replace(/"/g, '') });
      }
    }
    out.push({ name, line: i + 1, signature: `(${rawParams}) -> ${m[3].trim()}`, params });
  }
  return out;
}

function makePyEntities(text: string, path: string, language: string, domain: string, meta: Record<string, { result: string; summary: string; tags: string[]; structure: string[]; entry?: boolean; status?: string }>): Entity[] {
  const fileId = `file:${path}`;
  const funcs = scanPy(text);
  const lines = text.split('\n');
  return funcs.map((fn, idx) => {
    const next = funcs[idx + 1];
    const endLine = next ? next.line - 1 : lines.length;
    const m = meta[fn.name] ?? { result: '未知', summary: '尚未建模。', tags: [], structure: [], status: 'unknown' };
    return {
      id: `fn:${path}:${fn.name}`,
      kind: 'function',
      name: fn.name,
      qualified_name: `${path}::${fn.name}`,
      path,
      file_id: fileId,
      language,
      domain,
      span: { start_line: fn.line, start_col: 1, end_line: endLine, end_col: 1 },
      signature: fn.signature,
      params: fn.params,
      return_kind: 'num',
      status: m.status ?? 'modeled',
      result: m.result,
      normal_return: m.result,
      summary: m.summary,
      behavior_tags: m.tags,
      structure_tags: m.structure,
      metrics: { cyclomatic: 1 + (m.tags.includes('conditional_target') || m.tags.includes('conditional_call') ? 1 : 0), branches: m.tags.includes('conditional_target') || m.tags.includes('conditional_call') ? 1 : 0, calls: fn.name === 'called_twice' ? 2 : m.tags.includes('callback_dispatch') || fn.name === 'fixed' || fn.name === 'choice' || fn.name === 'same_result' || fn.name === 'external' ? 1 : 0, external_calls: m.status === 'partial' ? 1 : 0, reads: 0, writes: 0, unknowns: m.status === 'partial' ? 1 : 0, lines: endLine - fn.line + 1 },
      call_count: 0,
      caller_count: 0,
      is_entry_candidate: Boolean(m.entry),
      build_id: null,
      architecture: null,
      optimization: null,
      entry_address: null,
      entry_hex: null,
    } satisfies Entity;
  });
}

function makeField(path: string, owner: string, field: string, summary: string): Entity {
  const fileId = `file:${path}`;
  const content = path.includes('state.py') ? HEALTH_STATE : '';
  return {
    id: `field:${path}:${owner}.${field}`,
    kind: 'field',
    name: field,
    qualified_name: `${owner}.${field}`,
    owner_type: owner,
    owner_id: `type:${path}:${owner}`,
    path,
    file_id: fileId,
    language: 'python',
    domain: 'int',
    type: 'int',
    span: lineSpan(content, `self.${field}`, owner === 'InventoryState' ? 2 : 1),
    summary,
    behavior_tags: [],
    structure_tags: [],
  };
}

const ENTITIES: Entity[] = [
  ...makePyEntities(FC.dispatch_py, 'examples/dispatch.py', 'python', 'int', PY_META),
  ...makePyEntities(HEALTH_RULES, 'examples/health/rules.py', 'python', 'int', HEALTH_META),
  makeField('examples/health/state.py', 'PlayerState', 'field_18', 'PlayerState 的字段声明（布局 V2，偏移 0x18）；原始名称保持 field_18。'),
  makeField('examples/health/state.py', 'PlayerState', 'field_24', 'PlayerState 的字段声明（布局 V2，偏移 0x24）；原始名称保持 field_24。'),
  makeField('examples/health/state.py', 'PlayerState', 'field_30', 'PlayerState 的字段声明（布局 V2）；尚无读写线索，保持未命名。'),
  makeField('examples/health/state.py', 'InventoryState', 'field_18', 'InventoryState 的字段声明；与 PlayerState.field_18 同偏移，但领域独立。'),
  { id: 'type:examples/health/state.py:PlayerState', kind: 'type', name: 'PlayerState', qualified_name: 'examples/health/state.py::PlayerState', path: 'examples/health/state.py', file_id: 'file:examples/health/state.py', language: 'python', span: { start_line: 4, end_line: 10 }, summary: '玩家状态类型（布局 V2）。', fields: ['field:examples/health/state.py:PlayerState.field_18', 'field:examples/health/state.py:PlayerState.field_24', 'field:examples/health/state.py:PlayerState.field_30'], behavior_tags: [], structure_tags: [] },
  { id: 'type:examples/health/state.py:InventoryState', kind: 'type', name: 'InventoryState', qualified_name: 'examples/health/state.py::InventoryState', path: 'examples/health/state.py', file_id: 'file:examples/health/state.py', language: 'python', span: { start_line: 13, end_line: 17 }, summary: '库存对象类型；与 PlayerState 无身份关系。', fields: ['field:examples/health/state.py:InventoryState.field_18'], behavior_tags: [], structure_tags: [] },
];

// C 源码函数（与汇编结果对照）
const C_META: Record<string, { result: string; summary: string; tags: string[]; entry?: boolean; status?: string }> = {
  twice: { result: '(x * 2u)', summary: 'u32 域内返回 x * 2u；与 sum 在模 2³² 下同结果。', tags: ['returns_double', 'u32'] },
  bonus: { result: '(x + 10u)', summary: 'u32 域内返回 x + 10u。', tags: ['expression', 'u32'] },
  sum: { result: '(x + x)', summary: 'u32 域内返回 x + x，与 x * 2u 同结果。', tags: ['returns_double', 'u32'] },
  apply: { result: '$r1', summary: 'u32 域内调用函数指针 rule(x)；目标由参数绑定决定。', tags: ['callback_dispatch', 'u32'], status: 'partial' },
  fixed: { result: '(x * 2u)', summary: '固定传入 twice；u32 域内返回 x * 2u。', tags: ['returns_double', 'fixed_target', 'u32'], entry: true },
  choice: { result: '(flag ? (x * 2u) : (x + 10u))', summary: 'flag 真 → twice，假 → bonus；值关系保留条件。', tags: ['conditional_target', 'returns_choice', 'u32'], entry: true },
  external: { result: '$r1', summary: '外部传入 rule；目标未闭合。', tags: ['open_target', 'callback_dispatch', 'u32'], status: 'partial', entry: true },
  same_result: { result: '(x * 2u)', summary: '先选函数再经 apply 调用；u32 域内结果为 2x mod 2³²。', tags: ['returns_double', 'conditional_target', 'same_result', 'u32'], entry: true },
  split_choice: { result: '(flag ? (x * 2u) : (x + 10u))', summary: '两个分支分别调用 apply；条件内联到分支。', tags: ['conditional_target', 'split_call', 'u32'], entry: true },
  split_same: { result: '(x * 2u)', summary: '两分支分别调用 apply；u32 域内结果均为 2x mod 2³²。', tags: ['returns_double', 'split_call', 'u32'], entry: true },
};

const cLines = FC.dispatch_c.split('\n');
for (const name of Object.keys(C_META)) {
  const meta = C_META[name];
  const line = lineOf(FC.dispatch_c, `unsigned ${name}(`) || lineOf(FC.dispatch_c, ` ${name}(`);
  let endLine = cLines.length;
  for (let i = line; i < cLines.length; i++) {
    if (cLines[i].startsWith('}')) {
      endLine = i + 1;
      break;
    }
  }
  ENTITIES.push({
    id: `fn:dispatch.c:${name}`,
    kind: 'function',
    name,
    qualified_name: `dispatch.c::${name}`,
    path: 'dispatch.c',
    file_id: 'file:dispatch.c',
    language: 'c',
    domain: 'u32',
    span: { start_line: line, start_col: 1, end_line: endLine, end_col: 2 },
    signature: name === 'apply' || name === 'external' ? '(_Bool flag, unsigned x) -> unsigned' : '(_Bool flag, unsigned x) -> unsigned',
    params: [{ name: 'flag', kind: 'bool', type: '_Bool' }, { name: 'x', kind: 'num', type: 'unsigned' }],
    return_kind: 'num',
    status: meta.status ?? 'modeled',
    result: meta.result,
    normal_return: meta.result,
    summary: meta.summary,
    behavior_tags: meta.tags,
    structure_tags: [],
    metrics: { cyclomatic: 1, branches: meta.tags.includes('conditional_target') ? 2 : 0, calls: ['apply', 'fixed', 'choice', 'external', 'same_result', 'split_choice', 'split_same'].includes(name) ? 1 : 0, external_calls: meta.status === 'partial' ? 1 : 0, reads: 0, writes: 0, unknowns: meta.status === 'partial' ? 1 : 0, lines: endLine - line + 1 },
    call_count: 0,
    caller_count: 0,
    is_entry_candidate: Boolean(meta.entry),
    build_id: null,
    architecture: null,
    optimization: null,
    entry_address: null,
    entry_hex: null,
  });
}

// 汇编函数
const ASM_SUMMARY: Record<string, string> = {
  fixed: '内联后的两倍计算；无调用。',
  twice: '左移一位 / 加法得到两倍；可被内联。',
  bonus: '加十；O2 下直接返回。',
  choice: '条件选择目标函数并尾转移；选择点与转移点分开。',
  external: '目标由入口参数传入，未闭合为未知回调；保留间接转移。',
  same_result: '条件选择 twice / sum 并尾转移；两条条件路径值相同。',
  sum: '自身相加；与 twice 在 u32 域同结果。',
  split_choice: '分支内联或分别调用 apply；条件保留在各自分支。',
  split_same: '两分支分别调用 apply 或内联为两倍；无目标选择。',
  apply: '按参数间接调用回调（blr / call *%rax）；目标未定。',
};

const ASM_RESULT: Record<string, string> = {
  fixed: '(x * 2)', twice: '(x * 2)', bonus: '(x + 10)', choice: '(flag ? (x * 2) : (x + 10))',
  external: '$r1', same_result: '(x * 2)', sum: '(x + x)', split_choice: '(flag ? (x * 2) : (x + 10))', split_same: '(x * 2)', apply: '$r1',
};

const BUILD_ENTITIES: Record<string, string[]> = {};
for (const spec of ASM_SPECS) {
  BUILD_ENTITIES[spec.id] = [];
  for (const name of spec.names) {
    const addr = spec.addrs[name];
    const startLine = lineOf(spec.content, `_${name}:`);
    let endLine = startLine + 8;
    for (let i = startLine; i < spec.content.split('\n').length; i++) {
      if (/^_[A-Za-z]/.test(spec.content.split('\n')[i])) {
        endLine = i;
        break;
      }
    }
    const isO2 = spec.opt === 'O2';
    const id = `asm:${spec.id}:${name}`;
    const entry = ['same_result', 'split_same', 'choice', 'external', 'fixed'].includes(name);
    const status = name === 'external' || name === 'apply' ? 'partial' : 'modeled';
    const tags: string[] = [];
    if (ASM_RESULT[name] === '(x * 2)') tags.push('returns_double');
    if (name === 'same_result') tags.push('conditional_target', 'tail_transfer');
    if (name === 'same_result' && isO2) tags.push('no_apply_call');
    if (name === 'same_result' && !isO2) tags.push('apply_call');
    if (name === 'split_same') tags.push(isO2 ? 'no_apply_call' : 'apply_call');
    if (name === 'apply') tags.push('indirect_call', 'open_target');
    if (status === 'partial') tags.push('unknown_target');
    const summary = `${spec.opt} ${name}：${ASM_SUMMARY[name] ?? '已建模。'}`;
    ENTITIES.push({
      id,
      kind: 'function',
      name,
      qualified_name: `${spec.id}::${name}`,
      path: spec.asm,
      file_id: `file:${spec.asm}`,
      language: 'assembly',
      domain: 'u32',
      span: { start_line: startLine, start_col: 1, end_line: endLine, end_col: 1, address: addr, address_hex: hex(addr), section: '__TEXT,__text' },
      signature: spec.arch === 'arm64' ? '(w0, w1) -> w0' : '(rdi, rsi) -> eax',
      params: [
        { name: 'flag', kind: 'bool', register: spec.arch === 'arm64' ? 'w0' : 'rdi' },
        { name: 'x', kind: 'num', register: spec.arch === 'arm64' ? 'w1' : 'rsi' },
      ],
      return_kind: 'num',
      status,
      result: ASM_RESULT[name] ?? '未知',
      normal_return: ASM_RESULT[name] ?? '未知',
      summary,
      behavior_tags: tags,
      structure_tags: name === 'same_result' ? ['select', 'indirect_transfer'] : name === 'apply' ? ['indirect_transfer'] : [],
      metrics: {
        cyclomatic: name === 'same_result' || name === 'choice' || name === 'split_choice' ? 2 : 1,
        branches: 0,
        calls: name === 'same_result' && !isO2 ? 1 : name === 'apply' ? 1 : name === 'split_same' && !isO2 ? 2 : 0,
        external_calls: name === 'apply' || name === 'external' ? 1 : 0,
        reads: 0, writes: 0,
        unknowns: name === 'apply' || name === 'external' ? 1 : 0,
        lines: endLine - startLine + 1,
      },
      call_count: 0,
      caller_count: 0,
      is_entry_candidate: entry,
      build_id: spec.id,
      architecture: spec.arch,
      optimization: spec.opt,
      entry_address: addr,
      entry_hex: hex(addr),
    });
    BUILD_ENTITIES[spec.id].push(id);
  }
}

// 文件、目录实体
ENTITIES.push(
  { id: 'file:examples/dispatch.py', kind: 'file', name: 'examples/dispatch.py', qualified_name: 'examples/dispatch.py', path: 'examples/dispatch.py', file_id: 'file:examples/dispatch.py', language: 'python', summary: '文件：dispatch.py', behavior_tags: [], structure_tags: [] },
  { id: 'dir:examples', kind: 'directory', name: 'examples', qualified_name: 'examples', path: 'examples', file_id: null, language: null, summary: '目录：examples', behavior_tags: [], structure_tags: [] },
  { id: 'dir:examples/health', kind: 'directory', name: 'health', qualified_name: 'examples/health', path: 'examples/health', file_id: null, language: null, summary: '目录：examples/health', behavior_tags: [], structure_tags: [] },
  { id: 'dir:fixtures/asm', kind: 'directory', name: 'asm', qualified_name: 'fixtures/asm', path: 'fixtures/asm', file_id: null, language: null, summary: '目录：fixtures/asm', behavior_tags: [], structure_tags: [] },
);

// 为避免重复声明，文件实体只保留上述一个；其余文件在 relations 中以 file:... 直接引用（不要求都有实体节点）。

/* ------------------------------------------------------------------ */
/*  字段、操作与结论                                                    */
/* ------------------------------------------------------------------ */

const F18 = 'field:examples/health/state.py:PlayerState.field_18';
const F24 = 'field:examples/health/state.py:PlayerState.field_24';
const F30 = 'field:examples/health/state.py:PlayerState.field_30';
const INV18 = 'field:examples/health/state.py:InventoryState.field_18';
const FN = (name: string) => `fn:examples/health/rules.py:${name}`;
const DISP = (name: string) => `fn:examples/dispatch.py:${name}`;
const ASM = (build: string, name: string) => `asm:${build}:${name}`;

const healthLine = (needle: string, nth = 1) => lineOf(HEALTH_RULES, needle, nth);

const operations: Operation[] = [];

function pushOp(op: Partial<Operation> & { id: string; kind: string }): Operation {
  const full = { strength: 'proved', condition: [], evidence_ids: [], ...op } as Operation;
  operations.push(full);
  return full;
}

/* --- dispatch.py 调用操作 --- */
const applyLine = lineOf(FC.dispatch_py, 'return rule(x)');
const applyCol = (FC.dispatch_py.split('\n')[applyLine - 1] ?? '').indexOf('rule(x)') + 1;

const applyBindings: { entry: string; targets: OperationTarget[]; closure: string; strength: string }[] = [
  { entry: 'fixed', targets: [{ entity_id: DISP('twice'), name: 'twice', condition: [], certainty: 'proved' }], closure: 'closed', strength: 'proved' },
  { entry: 'choice', targets: [{ entity_id: DISP('twice'), name: 'twice', condition: ['flag'], certainty: 'conditional' }, { entity_id: DISP('bonus'), name: 'bonus', condition: ['!flag'], certainty: 'conditional' }], closure: 'conditional', strength: 'conditional' },
  { entry: 'same_result', targets: [{ entity_id: DISP('twice'), name: 'twice', condition: ['flag'], certainty: 'conditional' }, { entity_id: DISP('add_self'), name: 'add_self', condition: ['!flag'], certainty: 'conditional' }], closure: 'conditional', strength: 'conditional' },
  { entry: 'external', targets: [], closure: 'open', strength: 'unknown' },
];
for (const b of applyBindings) {
  pushOp({
    id: `op:examples/dispatch.py:L${applyLine}:C${applyCol}:call:${b.entry}`,
    kind: 'call', entity_id: DISP('apply'), function: 'apply', path: 'examples/dispatch.py', file_id: 'file:examples/dispatch.py', language: 'python',
    line: applyLine, col: applyCol, span: { start_line: applyLine, start_col: applyCol, end_line: applyLine, end_col: applyCol + 6 },
    label: b.closure === 'open' ? '调用形参 rule(x)（目标未定）' : '调用由入口绑定的 rule(x)',
    detail: b.entry === 'fixed' ? '入口 fixed：always twice' : b.entry === 'choice' ? '入口 choice：flag 真 → twice，假 → bonus' : b.entry === 'same_result' ? '入口 same_result：flag 真 → twice，假 → add_self；两路数值相同' : '入口 external：rule 由外部传入，目标未闭合',
    condition: b.entry === 'external' ? [] : b.entry === 'fixed' ? [] : ['flag'],
    strength: b.strength as Operation['strength'], callee_name: 'rule', callee_entity: null, targets: b.targets,
    target_closure: b.closure as Operation['target_closure'], call_kind: 'indirect', effect: true, args: ['x'], result: '$r1',
    binding_scope: { entry: b.entry, context: 'specialized' },
    evidence_ids: [`claim:${DISP('apply')}:external_call:apply:c09`],
  });
}

// keep_effect / called_once / called_twice 的回调
const keLine = lineOf(FC.dispatch_py, 'value = rule(x) if flag else 5');
const keCol = (FC.dispatch_py.split('\n')[keLine - 1] ?? '').indexOf('rule(x)') + 1;
pushOp({
  id: `op:examples/dispatch.py:L${keLine}:C${keCol}:call:1`, kind: 'call', entity_id: DISP('keep_effect'), function: 'keep_effect', path: 'examples/dispatch.py', file_id: 'file:examples/dispatch.py', language: 'python',
  line: keLine, col: keCol, span: { start_line: keLine, start_col: keCol, end_line: keLine, end_col: keCol + 6 },
  label: 'flag 为真时调用 rule(x)', detail: '条件求值：flag 为真才调用；结果乘以 0 不消除调用副作用', condition: ['flag'], strength: 'conditional',
  callee_name: 'rule', callee_entity: null, targets: [], target_closure: 'open', call_kind: 'indirect', effect: true, args: ['x'], result: '$r1',
  binding_scope: { entry: 'keep_effect', context: 'generic' },
  evidence_ids: [`claim:${DISP('keep_effect')}:normal_return:keep_effect:c01`, `claim:${DISP('keep_effect')}:external_call:keep_effect:c04`],
});
const ctLine = lineOf(FC.dispatch_py, 'return rule(x) - rule(x)');
const ctCol1 = (FC.dispatch_py.split('\n')[ctLine - 1] ?? '').indexOf('rule(x)') + 1;
const ctCol2 = (FC.dispatch_py.split('\n')[ctLine - 1] ?? '').lastIndexOf('rule(x)') + 1;
pushOp({
  id: `op:examples/dispatch.py:L${ctLine}:C${ctCol1}:call:1`, kind: 'call', entity_id: DISP('called_twice'), function: 'called_twice', path: 'examples/dispatch.py', file_id: 'file:examples/dispatch.py', language: 'python',
  line: ctLine, col: ctCol1, span: { start_line: ctLine, start_col: ctCol1, end_line: ctLine, end_col: ctCol1 + 6 },
  label: '调用 rule(x)（第一次求值）', detail: '两次求值分开保留，不能合并为同一结果', condition: [], strength: 'proved', callee_name: 'rule', callee_entity: null, targets: [], target_closure: 'open', call_kind: 'indirect', effect: true, args: ['x'], result: '$r1',
  binding_scope: { entry: 'called_twice', context: 'generic' }, evidence_ids: [`claim:${DISP('called_twice')}:normal_return:called_twice:c03`],
});
pushOp({
  id: `op:examples/dispatch.py:L${ctLine}:C${ctCol2}:call:2`, kind: 'call', entity_id: DISP('called_twice'), function: 'called_twice', path: 'examples/dispatch.py', file_id: 'file:examples/dispatch.py', language: 'python',
  line: ctLine, col: ctCol2, span: { start_line: ctLine, start_col: ctCol2, end_line: ctLine, end_col: ctCol2 + 6 },
  label: '调用 rule(x)（第二次求值）', detail: '与第一次求值分离；返回值可能不同', condition: [], strength: 'proved', callee_name: 'rule', callee_entity: null, targets: [], target_closure: 'open', call_kind: 'indirect', effect: true, args: ['x'], result: '$r2',
  binding_scope: { entry: 'called_twice', context: 'generic' }, evidence_ids: [`claim:${DISP('called_twice')}:normal_return:called_twice:c03`],
});
const coLine = lineOf(FC.dispatch_py, 'y = rule(x)');
const coCol = (FC.dispatch_py.split('\n')[coLine - 1] ?? '').indexOf('rule(x)') + 1;
pushOp({
  id: `op:examples/dispatch.py:L${coLine}:C${coCol}:call:1`, kind: 'call', entity_id: DISP('called_once'), function: 'called_once', path: 'examples/dispatch.py', file_id: 'file:examples/dispatch.py', language: 'python',
  line: coLine, col: coCol, span: { start_line: coLine, start_col: coCol, end_line: coLine, end_col: coCol + 6 },
  label: '调用 rule(x)，结果复用为 y', detail: '只求值一次；y - y 复用同一结果，正常返回零，但副作用保留', condition: [], strength: 'proved', callee_name: 'rule', callee_entity: null, targets: [], target_closure: 'open', call_kind: 'indirect', effect: true, args: ['x'], result: '$r1',
  binding_scope: { entry: 'called_once', context: 'generic' }, evidence_ids: [`claim:${DISP('called_once')}:normal_return:called_once:c02`],
});

// fixed / choice / same_result / external 对 apply 的直接调用
const callSites: { fn: string; needle: string; arg: string; targets?: string[]; condition?: string[] }[] = [
  { fn: 'fixed', needle: 'return apply(twice, x)', arg: 'twice' },
  { fn: 'choice', needle: 'return apply(selected, x)', arg: 'selected（flag ? twice : bonus）', targets: ['twice', 'bonus'] },
  { fn: 'same_result', needle: 'return apply(twice if flag else add_self, x)', arg: 'flag ? twice : add_self', targets: ['twice', 'add_self'] },
  { fn: 'external', needle: 'return apply(rule, x)', arg: 'rule（外部传入）' },
];
for (const site of callSites) {
  const line = lineOf(FC.dispatch_py, site.needle);
  const col = (FC.dispatch_py.split('\n')[line - 1] ?? '').indexOf('apply(') + 1;
  pushOp({
    id: `op:examples/dispatch.py:L${line}:C${col}:call:1`, kind: 'call', entity_id: DISP(site.fn), function: site.fn, path: 'examples/dispatch.py', file_id: 'file:examples/dispatch.py', language: 'python',
    line, col, span: { start_line: line, start_col: col, end_line: line, end_col: col + 5 },
    label: `调用 apply(${site.arg}, x)`, detail: site.fn === 'same_result' ? '先按 flag 选择函数，再经 apply 调用；选择与调用分离' : `实参 ${site.arg} 绑定到 apply 的 rule 形参`,
    condition: site.fn === 'choice' || site.fn === 'same_result' ? [] : [], strength: 'proved', callee_name: 'apply', callee_entity: DISP('apply'),
    targets: [{ entity_id: DISP('apply'), name: 'apply', condition: [], certainty: 'proved' }], target_closure: 'closed', call_kind: 'direct', effect: true, args: [site.arg, 'x'], result: '$r1',
    binding_scope: { entry: site.fn, context: 'entry' },
    evidence_ids: [{
      fixed: `claim:${DISP('fixed')}:value_relation:fixed:c08`,
      choice: `claim:${DISP('choice')}:value_relation:choice:c24`,
      same_result: `claim:${DISP('same_result')}:value_relation:same_result:c06`,
      external: `claim:${DISP('external')}:external_call:external:c25`,
    }[site.fn] ?? ''],
  });
}

/* --- health 字段操作 --- */
function fieldOp(kind: 'read' | 'write', fn: string, fieldId: string, key: string, line: number, col: number, label: string, detail: string, extra: Partial<Operation> = {}): Operation {
  return pushOp({
    id: `op:examples/health/rules.py:L${line}:C${col}:${kind}:1`, kind, entity_id: FN(fn), function: fn, path: 'examples/health/rules.py', file_id: 'file:examples/health/rules.py', language: 'python',
    line, col, span: { start_line: line, start_col: col, end_line: line, end_col: col + 24 },
    label, detail, condition: [], strength: 'proved', location: { key, entity_id: fieldId }, field_entity: fieldId, effect: kind === 'write', evidence_ids: [], ...extra,
  });
}

// update_health
const uhReadLine = healthLine('old = state.field_18');
const uhWriteLine = healthLine('state.field_18 = new');
fieldOp('read', 'update_health', F18, 'PlayerState.field_18', uhReadLine, (HEALTH_RULES.split('\n')[uhReadLine - 1] ?? '').indexOf('state.field_18') + 1, '读取 field_18 作为旧值', 'READS：更新前值 old', { value: '$old', old_value: '$old', evidence_ids: [`claim:${FN('update_health')}:lower_bound:update_health:c11`] });
fieldOp('write', 'update_health', F18, 'PlayerState.field_18', uhWriteLine, (HEALTH_RULES.split('\n')[uhWriteLine - 1] ?? '').indexOf('state.field_18') + 1, '写回 field_18（新值）', 'WRITES：new = old - d if old > d else 0；old > d 时严格下降', { value: '$new', old_value: '$old', new_value: '$new', condition: ['old > d'], evidence_ids: [`claim:${FN('update_health')}:write_effect:update_health:c10`] });
// update_shield
const usReadLine = healthLine('old = state.field_24');
const usWriteLine = healthLine('state.field_24 = new');
fieldOp('read', 'update_shield', F24, 'PlayerState.field_24', usReadLine, 20, '读取 field_24 作为旧值', 'READS：更新前值 old', { value: '$old', old_value: '$old' });
fieldOp('write', 'update_shield', F24, 'PlayerState.field_24', usWriteLine, 20, '写回 field_24（新值）', 'WRITES：同一钳位公式，作用于护盾字段', { value: '$new', old_value: '$old', new_value: '$new', condition: ['old > d'] });
// update_inventory
const uiReadLine = healthLine('old = state.field_18', 2);
const uiWriteLine = healthLine('state.field_18 = new', 2);
fieldOp('read', 'update_inventory', INV18, 'InventoryState.field_18', uiReadLine, 20, '读取 inventory.field_18 作为旧值', 'READS：库存对象同偏移字段；与生命值无身份关系', { value: '$old', old_value: '$old' });
fieldOp('write', 'update_inventory', INV18, 'InventoryState.field_18', uiWriteLine, 20, '写回 inventory.field_18（新值）', 'WRITES：库存对象同偏移字段；不继承 health 候选名', { value: '$new', old_value: '$old', new_value: '$new', condition: ['old > d'] });

// take_damage -> update_health（参数角色：候选 health 所属对象）
const tdLine = healthLine('return update_health(state, d)');
const tdCall = pushOp({
  id: `op:examples/health/rules.py:L${tdLine}:C12:call:1`, kind: 'call', entity_id: FN('take_damage'), function: 'take_damage', path: 'examples/health/rules.py', file_id: 'file:examples/health/rules.py', language: 'python',
  line: tdLine, col: 12, span: { start_line: tdLine, start_col: 12, end_line: tdLine, end_col: 37 },
  label: '调用 update_health(state, d)', detail: '把 PlayerState 实例与扣减量 d 传给 update_health', condition: [], strength: 'proved',
  callee_name: 'update_health', callee_entity: FN('update_health'), targets: [{ entity_id: FN('update_health'), name: 'update_health', condition: [], certainty: 'proved' }],
  target_closure: 'closed', call_kind: 'direct', effect: true, args: ['state', 'd'], result: '$r1', binding_scope: { entry: 'take_damage', context: 'entry' },
  role_labels: [{ index: 0, label: '候选 health（所属对象 PlayerState）', annotation_ids: ['ann_000001'] }],
  evidence_ids: [`claim:${FN('update_health')}:write_effect:update_health:c10`],
});
void tdCall;

// read_health_bar 读取 + 调用 render_health_bar（界面线索）
const rhbReadLine = healthLine('return render_health_bar(state.field_18)');
const rhbCall = pushOp({
  id: `op:examples/health/rules.py:L${rhbReadLine}:C12:call:1`, kind: 'call', entity_id: FN('read_health_bar'), function: 'read_health_bar', path: 'examples/health/rules.py', file_id: 'file:examples/health/rules.py', language: 'python',
  line: rhbReadLine, col: 12, span: { start_line: rhbReadLine, start_col: 12, end_line: rhbReadLine, end_col: 46 },
  label: '调用 render_health_bar(state.field_18)', detail: '把 field_18 的当前值传入 health_bar 显示处理；独立界面线索', condition: [], strength: 'proved',
  callee_name: 'render_health_bar', callee_entity: FN('render_health_bar'), targets: [{ entity_id: FN('render_health_bar'), name: 'render_health_bar', condition: [], certainty: 'proved' }],
  target_closure: 'closed', call_kind: 'direct', effect: false, args: ['state.field_18'], result: '$r1', binding_scope: { entry: 'read_health_bar', context: 'entry' },
  role_labels: [{ index: 0, label: '候选 health（当前值）', annotation_ids: ['ann_000001'] }],
  evidence_ids: [`claim:${FN('read_health_bar')}:ui_clue:read_health_bar:c14`],
});
void rhbCall;
pushOp({
  id: `op:examples/health/rules.py:L${rhbReadLine}:C29:read:1`, kind: 'read', entity_id: FN('read_health_bar'), function: 'read_health_bar', path: 'examples/health/rules.py', file_id: 'file:examples/health/rules.py', language: 'python',
  line: rhbReadLine, col: 29, span: { start_line: rhbReadLine, start_col: 29, end_line: rhbReadLine, end_col: 43 },
  label: '读取 field_18 当前值', detail: 'READS：传入界面显示函数', condition: [], strength: 'proved', location: { key: 'PlayerState.field_18', entity_id: F18 }, field_entity: F18, value: '$old', old_value: '$old', effect: false,
  evidence_ids: [`claim:${FN('read_health_bar')}:ui_clue:read_health_bar:c14`],
});

/* --- 汇编操作（真实地址） --- */
interface AsmOpSpec {
  build: string; fn: string; kind: string; address: number; needle: string; label: string; detail: string;
  condition?: string[]; targets?: { name: string; condition?: string[]; certainty?: string }[]; strength?: string;
  value?: string; targetClosure?: string; callKind?: string; callee?: string; evidenceIds?: string[];
}
const asmOpSpecs: AsmOpSpec[] = [
  { build: 'arm64-o2', fn: 'same_result', kind: 'select', address: 0x58, needle: 'csel', label: 'csel x2, x9, x8, ne', detail: '条件选择函数地址：非零 → twice，零 → sum', condition: ['flag'], targets: [{ name: 'twice', condition: ['flag'], certainty: 'conditional' }, { name: 'sum', condition: ['!flag'], certainty: 'conditional' }], value: 'twice | sum', strength: 'conditional', evidenceIds: ['claim:asm:arm64-o2:same_result:value_relation:arm64-o2:c15'] },
  { build: 'arm64-o2', fn: 'same_result', kind: 'transfer', address: 0x60, needle: 'br\tx2', label: 'br x2', detail: '尾转移至所选函数；无 apply 中间调用', condition: ['flag'], targets: [{ name: 'twice', condition: ['flag'], certainty: 'conditional' }, { name: 'sum', condition: ['!flag'], certainty: 'conditional' }], strength: 'conditional', targetClosure: 'conditional', callKind: 'tail_call', evidenceIds: ['claim:asm:arm64-o2:same_result:value_relation:arm64-o2:c15', 'claim:asm:arm64-o2:same_result:call_presence:arm64-o2:c16'] },
  { build: 'arm64-o2', fn: 'split_same', kind: 'value', address: 0x80, needle: 'lsl\tw0, w1, #1', label: 'lsl w0, w1, #1', detail: '左移一位得到 32 位域两倍；O2 将两个分支合并为一次计算', strength: 'proved', value: '(2 × x) mod 2³²', evidenceIds: ['claim:asm:arm64-o2:split_same:value_relation:arm64-o2:c19'] },
  { build: 'arm64-o0', fn: 'same_result', kind: 'call', address: 0x134, needle: 'bl\t_apply', label: 'bl _apply', detail: '调用 apply；先选择函数再经 apply 间接调用', strength: 'proved', targets: [{ name: 'apply', certainty: 'proved' }], callee: 'apply', targetClosure: 'closed', callKind: 'direct', evidenceIds: ['claim:asm:arm64-o0:same_result:path_effect:arm64-o0:c17'] },
  { build: 'arm64-o0', fn: 'same_result', kind: 'call', address: 0x12c, needle: 'csel', label: 'csel x0, x8, x9, ne', detail: '按 flag 选择要传给 apply 的函数实参', condition: ['flag'], value: 'twice | sum', strength: 'conditional', evidenceIds: ['claim:asm:arm64-o0:same_result:path_effect:arm64-o0:c17'] },
  { build: 'arm64-o0', fn: 'apply', kind: 'call', address: 0x48, needle: 'blr\tx8', label: 'blr x8', detail: '间接调用入口绑定的回调；无重定位时目标未定', strength: 'unknown', callee: 'rule', targetClosure: 'open', callKind: 'indirect', evidenceIds: ['claim:asm:arm64-o0:apply:external_call:arm64-o0:c21'] },
  { build: 'x86_64-o2', fn: 'same_result', kind: 'select', address: 0x74, needle: 'leaq\t_twice', label: 'leaq _twice / _sum', detail: '按 flag 条件选择函数地址（cmov/lea 选择），随后 0x7B 间接跳转', condition: ['flag'], targets: [{ name: 'twice', condition: ['flag'], certainty: 'conditional' }, { name: 'sum', condition: ['!flag'], certainty: 'conditional' }], value: 'twice | sum', strength: 'conditional', evidenceIds: ['claim:asm:x86_64-o2:same_result:value_relation:x86_64-o2:c18'] },
  { build: 'x86_64-o2', fn: 'same_result', kind: 'transfer', address: 0x7b, needle: 'jmpq\t*%rcx', label: 'jmpq *%rcx', detail: '间接尾跳转；未经过 apply', condition: ['flag'], targets: [{ name: 'twice', condition: ['flag'], certainty: 'conditional' }, { name: 'sum', condition: ['!flag'], certainty: 'conditional' }], strength: 'conditional', targetClosure: 'conditional', callKind: 'tail_call', evidenceIds: ['claim:asm:x86_64-o2:same_result:value_relation:x86_64-o2:c18'] },
  { build: 'x86_64-o2', fn: 'split_same', kind: 'value', address: 0xb4, needle: 'leal\t(%rdi,%rdi)', label: 'leal (%rdi,%rdi), %eax', detail: 'LEA 计算两倍；O2 内联两个分支，无 apply 调用', strength: 'proved', value: '(2 × x) mod 2³²', evidenceIds: ['claim:asm:x86_64-o2:split_same:value_relation:x86_64-o2:c20'] },
  { build: 'x86_64-o0', fn: 'same_result', kind: 'call', address: 0xfe, needle: 'callq\t_apply', label: 'callq _apply', detail: '调用 apply；O0 保留中间调用层', strength: 'proved', targets: [{ name: 'apply', certainty: 'proved' }], callee: 'apply', targetClosure: 'closed', callKind: 'direct', evidenceIds: ['claim:asm:x86_64-o0:same_result:path_effect:x86_64-o0:c22'] },
  { build: 'x86_64-o0', fn: 'apply', kind: 'call', address: 0x36, needle: 'callq\t*%rax', label: 'callq *%rax', detail: '间接调用入口绑定的回调；目标未闭合', strength: 'unknown', callee: 'rule', targetClosure: 'open', callKind: 'indirect', evidenceIds: ['claim:asm:x86_64-o0:apply:external_call:x86_64-o0:c23'] },
  { build: 'arm64-o0', fn: 'split_same', kind: 'call', address: 0x1ec, needle: 'bl\t_apply', label: 'bl _apply（flag 真分支）', detail: '分支内调用 apply(twice, x)', condition: ['flag'], targets: [{ name: 'apply', condition: ['flag'], certainty: 'conditional' }], callee: 'apply', targetClosure: 'closed', callKind: 'direct', strength: 'conditional' },
  { build: 'arm64-o0', fn: 'split_same', kind: 'call', address: 0x204, needle: 'bl\t_apply', label: 'bl _apply（flag 假分支）', detail: '分支内调用 apply(sum, x)', condition: ['!flag'], targets: [{ name: 'apply', condition: ['!flag'], certainty: 'conditional' }], callee: 'apply', targetClosure: 'closed', callKind: 'direct', strength: 'conditional' },
  { build: 'x86_64-o0', fn: 'split_same', kind: 'call', address: 0x193, needle: 'callq\t_apply', label: 'callq _apply（flag 真分支）', detail: '分支内调用 apply(twice, x)', condition: ['flag'], targets: [{ name: 'apply', condition: ['flag'], certainty: 'conditional' }], callee: 'apply', targetClosure: 'closed', callKind: 'direct', strength: 'conditional' },
  { build: 'x86_64-o0', fn: 'split_same', kind: 'call', address: 0x1a7, needle: 'callq\t_apply', label: 'callq _apply（flag 假分支）', detail: '分支内调用 apply(sum, x)', condition: ['!flag'], targets: [{ name: 'apply', condition: ['!flag'], certainty: 'conditional' }], callee: 'apply', targetClosure: 'closed', callKind: 'direct', strength: 'conditional' },
];

for (const spec of asmOpSpecs) {
  const fileSpec = ASM_SPECS.find((s) => s.id === spec.build);
  if (!fileSpec) continue;
  const content = fileSpec.listingContent;
  const lines = content.split('\n');
  // 在 listing 中按地址定位行（地址列在每行开头 16 位十六进制），并在 asm 源文件中找到对应助记符
  const addrToken = spec.address.toString(16).padStart(16, '0');
  let listingLine = 1;
  for (let i = 0; i < lines.length; i++) {
    if (lines[i].startsWith(addrToken)) {
      listingLine = i + 1;
      break;
    }
  }
  const asmText = fileSpec.content;
  // 对同助记符多次出现，按地址在 listing 的近似位置挑一个，仅用于跳转定位
  const asmNeedle = spec.needle.split('\t')[0];
  const asmLine = lineOf(asmText, asmNeedle, 1) || listingLine;
  const targets = (spec.targets ?? []).map((t) => ({
    name: t.name,
    entity_id: ASM(spec.build, t.name),
    condition: t.condition ?? [],
    certainty: t.certainty ?? 'conditional',
  }));
  pushOp({
    id: `op:asm:${spec.build}:${spec.fn}:${hex(spec.address).toLowerCase()}:${spec.kind}:1`,
    kind: spec.kind, entity_id: ASM(spec.build, spec.fn), function: spec.fn, path: fileSpec.listing, file_id: `file:${fileSpec.listing}`, language: 'assembly',
    line: listingLine, col: 2, span: { start_line: listingLine, start_col: 1, end_line: listingLine, end_col: 48, address: spec.address, address_hex: hex(spec.address), section: '__TEXT,__text' },
    label: spec.label, detail: spec.detail, condition: spec.condition ?? [], strength: (spec.strength ?? 'proved') as Operation['strength'],
    targets, target_closure: (spec.targetClosure as Operation['target_closure']) ?? undefined,
    call_kind: spec.callKind, callee_name: spec.callee ?? null, callee_entity: spec.targets?.[0]?.name ? ASM(spec.build, spec.targets[0].name) : null,
    value: spec.value ?? null, address: spec.address, address_hex: hex(spec.address), build_id: spec.build,
    binding_scope: { entry: spec.fn, context: 'assembly' },
    evidence_ids: spec.evidenceIds ?? [],
    _asm_line: asmLine,
  } as Operation);
}

/* ------------------------------------------------------------------ */
/*  结论（claims）                                                      */
/* ------------------------------------------------------------------ */

function ev(kind: string, ref: string, label: string, extra: Partial<EvidenceRef> = {}): EvidenceRef {
  return { kind, ref, label, ...extra };
}
function srcEv(path: string, line: number, label: string, entityId?: string): EvidenceRef {
  return { kind: 'source', ref: `${path}:${line}`, label, span: { start_line: line, end_line: line }, entity_id: entityId ?? null };
}
function ruleEv(rule: string, label: string): EvidenceRef {
  return { kind: 'rule', ref: rule, label, span: null, entity_id: null };
}

const DISPATCH = 'examples/dispatch.py';
const claims: Claim[] = [
  {
    id: `claim:${DISP('keep_effect')}:normal_return:keep_effect:c01`, subject: DISP('keep_effect'), subject_type: 'function', predicate: 'normal_return', predicate_label: '正常返回值', value: '0',
    summary: '正常返回零；flag 为真时先调用一次 rule(x)，副作用可能保留。', strength: 'proved', quantifier: 'all', coverage: 'closed',
    scope: { entry: 'keep_effect', domain: 'int', preconditions: ['采用普通整数模型', '回调 rule 正常返回'] }, observables: ['normal_return', 'external_calls'], basis: 'rule',
    evidence: [srcEv(DISPATCH, keLine, '入口定义与条件调用', DISP('keep_effect')), srcEv(DISPATCH, 38, 'flag 为真时求值 rule(x)'), ruleEv('B03', '乘零消去值依赖，保留求值动作'), ruleEv('F02', '条件调用按 flag 保留')],
    assumptions: ['精确整数域', 'rule 为任意可调用对象'], unknowns: ['回调 rule 的外部写入、异常与终止性未知'], counterexamples: [], lifecycle: 'active', derived_from: [],
  },
  {
    id: `claim:${DISP('called_once')}:normal_return:called_once:c02`, subject: DISP('called_once'), subject_type: 'function', predicate: 'normal_return', predicate_label: '正常返回值', value: '0',
    summary: '只调用一次 rule(x)，同一结果 y 复用两次；正常返回零，但副作用保留一次。', strength: 'proved', quantifier: 'all', coverage: 'closed',
    scope: { entry: 'called_once', domain: 'int', preconditions: ['采用普通整数模型', '回调 rule 正常返回'] }, observables: ['normal_return', 'external_calls'], basis: 'rule',
    evidence: [srcEv(DISPATCH, 46, '入口定义'), srcEv(DISPATCH, coLine, '一次求值并复用 y'), ruleEv('B03', 'y - y 消去值依赖，保留一次求值动作')],
    assumptions: ['精确整数域'], unknowns: ['回调 rule 的外部写入、异常与终止性未知'], counterexamples: [], lifecycle: 'active', derived_from: [],
  },
  {
    id: `claim:${DISP('called_twice')}:normal_return:called_twice:c03`, subject: DISP('called_twice'), subject_type: 'function', predicate: 'normal_return', predicate_label: '正常返回值', value: '$r1 - $r2',
    summary: '两次独立调用 rule(x)，返回两次结果之差；不能假定两个结果相同。', strength: 'conditional', quantifier: 'all', coverage: 'closed',
    scope: { entry: 'called_twice', domain: 'int', preconditions: ['两次求值都正常返回'] }, observables: ['normal_return', 'external_calls'], basis: 'rule',
    evidence: [srcEv(DISPATCH, 42, '入口定义'), srcEv(DISPATCH, ctLine, '同一行两次独立调用'), ruleEv('B01', '不同求值不合并')],
    assumptions: ['精确整数域'], unknowns: ['两次调用的返回值可能不同', '回调外部写入未知'], counterexamples: [], lifecycle: 'active', derived_from: [],
  },
  {
    id: `claim:${DISP('twice')}:value_relation:twice:c05`, subject: DISP('twice'), subject_type: 'function', predicate: 'value_relation', predicate_label: '值关系', value: '(x * 2)',
    summary: '对所有精确整数输入，正常返回 x * 2。', strength: 'proved', quantifier: 'all', coverage: 'closed',
    scope: { entry: 'twice', domain: 'int', preconditions: [] }, observables: ['normal_return'], basis: 'rule',
    evidence: [srcEv(DISPATCH, 4, 'twice 定义'), srcEv(DISPATCH, 5, 'return x * 2'), ruleEv('B06', '乘二规范化')],
    assumptions: ['精确整数域'], unknowns: [], counterexamples: [], lifecycle: 'active', derived_from: [],
  },
  {
    id: `claim:${DISP('add_self')}:value_relation:add_self:c07`, subject: DISP('add_self'), subject_type: 'function', predicate: 'value_relation', predicate_label: '值关系', value: '(x + x)',
    summary: '正常返回 x + x；在精确整数域与 x * 2 相同。', strength: 'proved', quantifier: 'all', coverage: 'closed',
    scope: { entry: 'add_self', domain: 'int', preconditions: [] }, observables: ['normal_return'], basis: 'rule',
    evidence: [srcEv(DISPATCH, 10, 'add_self 定义'), ruleEv('B05', '加法与乘二在整数域等价')],
    assumptions: ['精确整数域'], unknowns: [], counterexamples: [], lifecycle: 'active', derived_from: [],
  },
  {
    id: `claim:${DISP('same_result')}:value_relation:same_result:c06`, subject: DISP('same_result'), subject_type: 'function', predicate: 'value_relation', predicate_label: '值关系', value: '(x * 2)',
    summary: '无论 flag 真假，正常返回均为 x * 2；数值相同，但两条目标路径必须分开保留。', strength: 'proved', quantifier: 'all', coverage: 'closed',
    scope: { entry: 'same_result', domain: 'int', preconditions: [], preconditions_note: 'flag 任取' }, observables: ['normal_return'], basis: 'rule',
    evidence: [srcEv(DISPATCH, 30, '选择实参并调用 apply'), srcEv(DISPATCH, 17, 'apply 调用形参 rule'), srcEv(DISPATCH, 5, 'twice 返回 x * 2'), srcEv(DISPATCH, 11, 'add_self 返回 x + x'), ruleEv('B05/B06', '两条分支数值等价')],
    assumptions: ['精确整数域', '无界整数'], unknowns: [], counterexamples: [], lifecycle: 'active', derived_from: [`claim:${DISP('twice')}:value_relation:twice:c05`, `claim:${DISP('add_self')}:value_relation:add_self:c07`],
  },
  {
    id: `claim:${DISP('fixed')}:value_relation:fixed:c08`, subject: DISP('fixed'), subject_type: 'function', predicate: 'value_relation', predicate_label: '值关系', value: '(x * 2)',
    summary: '实参恒为 twice；正常返回 x * 2，路径只经 twice。', strength: 'proved', quantifier: 'all', coverage: 'closed',
    scope: { entry: 'fixed', domain: 'int', preconditions: [] }, observables: ['normal_return', 'external_calls'], basis: 'rule',
    evidence: [srcEv(DISPATCH, 21, 'apply(twice, x)'), ruleEv('F12', '参数按值绑定')], assumptions: ['精确整数域'], unknowns: [], counterexamples: [], lifecycle: 'active', derived_from: [],
  },
  {
    id: `claim:${DISP('choice')}:value_relation:choice:c24`, subject: DISP('choice'), subject_type: 'function', predicate: 'value_relation', predicate_label: '值关系', value: '(flag ? (x * 2) : (x + 10))',
    summary: 'flag 真 → x * 2（twice），假 → x + 10（bonus）；两条路径结果不同，不能合并。', strength: 'proved', quantifier: 'all', coverage: 'closed',
    scope: { entry: 'choice', domain: 'int', preconditions: [] }, observables: ['normal_return'], basis: 'rule',
    evidence: [srcEv(DISPATCH, 25, 'selected = twice if flag else bonus'), srcEv(DISPATCH, 26, 'apply(selected, x)'), ruleEv('F02', '按条件保留两条目标')],
    assumptions: ['精确整数域'], unknowns: [], counterexamples: [], lifecycle: 'active', derived_from: [],
  },
  {
    id: `claim:${DISP('apply')}:external_call:apply:c09`, subject: DISP('apply'), subject_type: 'function', predicate: 'external_call', predicate_label: '外部调用', value: '$r1',
    summary: '调用形参 rule(x)；目标取决于调用方绑定，未绑定时为开放目标。副作用、异常与终止性未知。', strength: 'unknown', quantifier: 'exists', coverage: 'partial',
    scope: { entry: 'apply', domain: 'int', preconditions: [] }, observables: ['external_calls', 'normal_return', 'exceptions', 'termination'], basis: 'rule',
    evidence: [srcEv(DISPATCH, applyLine, 'rule(x) 调用点'), ruleEv('F13', '开放回调保留未知目标')],
    assumptions: ['精确整数域'], unknowns: ['回调 rule 的实现未知', '外部写入与异常未知'], counterexamples: [], lifecycle: 'active', derived_from: [],
  },
  {
    id: `claim:${DISP('keep_effect')}:external_call:keep_effect:c04`, subject: DISP('keep_effect'), subject_type: 'function', predicate: 'external_call', predicate_label: '外部调用', value: 'flag 为真时调用一次 rule(x)',
    summary: 'flag 为真时调用一次外部回调 rule(x)；false 时不调用。', strength: 'conditional', quantifier: 'exists', coverage: 'closed',
    scope: { entry: 'keep_effect', domain: 'int', preconditions: ['flag 为真'] }, observables: ['external_calls'], basis: 'rule',
    evidence: [srcEv(DISPATCH, keLine, '条件调用 rule(x)'), ruleEv('F02', '条件保留')], assumptions: ['精确整数域'], unknowns: ['回调外部写入未知', '异常与终止性未知'], counterexamples: [], lifecycle: 'active', derived_from: [],
  },
  {
    id: `claim:${DISP('external')}:external_call:external:c25`, subject: DISP('external'), subject_type: 'function', predicate: 'external_call', predicate_label: '外部调用', value: '$r1',
    summary: 'rule 与 x 均由外部传入；apply 内回调目标未闭合，不能假设具体函数。', strength: 'unknown', quantifier: 'exists', coverage: 'partial',
    scope: { entry: 'external', domain: 'int', preconditions: [] }, observables: ['external_calls', 'normal_return'], basis: 'rule',
    evidence: [srcEv(DISPATCH, 33, 'external 定义'), srcEv(DISPATCH, 34, 'apply(rule, x)'), ruleEv('F13', '开放目标单列')], assumptions: ['精确整数域'], unknowns: ['rule 的实现与副作用未知'], counterexamples: [], lifecycle: 'active', derived_from: [],
  },
  {
    id: `claim:${FN('update_health')}:write_effect:update_health:c10`, subject: FN('update_health'), subject_type: 'function', predicate: 'write_effect', predicate_label: '字段写入效果', value: 'old > 0 ∧ d > 0 时严格下降',
    summary: '写回候选 health；当旧值 > 0 且 d > 0 时严格下降，否则不变（下界 0）。', strength: 'conditional', quantifier: 'all', coverage: 'closed',
    scope: { entry: 'update_health', domain: 'int', preconditions: ['旧值非负', 'd 为非负整数', '到达写回点'] }, observables: ['writes', 'normal_return'], basis: 'rule',
    evidence: [srcEv('examples/health/rules.py', uhReadLine, '读取旧值 field_18'), srcEv('examples/health/rules.py', uhWriteLine, '写回 field_18'), srcEv('examples/health/rules.py', healthLine('new = old - d'), 'new = max(old - d, 0)'), ruleEv('F02/F11', '钳位扣减：下界为零')],
    assumptions: ['旧值非负', 'd 非负'], unknowns: ['写入前未独立证明旧值非负', '外部事件接收者未知'], counterexamples: [], lifecycle: 'active', derived_from: [],
  },
  {
    id: `claim:${FN('update_health')}:lower_bound:update_health:c11`, subject: FN('update_health'), subject_type: 'function', predicate: 'lower_bound', predicate_label: '下界', value: 'new ≥ 0',
    summary: '新值不小于 0；old ≤ d 时钳位为 0。旧值为负时该结论不适用。', strength: 'proved', quantifier: 'all', coverage: 'closed',
    scope: { entry: 'update_health', domain: 'int', preconditions: [] }, observables: ['normal_return', 'writes'], basis: 'rule',
    evidence: [srcEv('examples/health/rules.py', healthLine('new = old - d'), '条件表达式 else 0'), ruleEv('F11', '下界截断')], assumptions: ['精确整数域'], unknowns: [], counterexamples: [], lifecycle: 'active', derived_from: [],
  },
  {
    id: `claim:${FN('update_shield')}:write_effect:update_shield:c12`, subject: FN('update_shield'), subject_type: 'function', predicate: 'write_effect', predicate_label: '字段写入效果', value: 'old > 0 ∧ d > 0 时严格下降',
    summary: '写回候选 shield；与生命值同形，但作用于 PlayerState.field_24，不继承 health 名称。', strength: 'conditional', quantifier: 'all', coverage: 'closed',
    scope: { entry: 'update_shield', domain: 'int', preconditions: ['旧值非负', 'd 非负'] }, observables: ['writes'], basis: 'rule',
    evidence: [srcEv('examples/health/rules.py', usReadLine, '读取 field_24'), srcEv('examples/health/rules.py', usWriteLine, '写回 field_24'), ruleEv('F11', '钳位扣减')], assumptions: ['旧值非负', 'd 非负'], unknowns: ['旧值非负未证明'], counterexamples: [], lifecycle: 'active', derived_from: [],
  },
  {
    id: `claim:${FN('update_inventory')}:write_effect:update_inventory:c13`, subject: FN('update_inventory'), subject_type: 'function', predicate: 'write_effect', predicate_label: '字段写入效果', value: 'old > 0 ∧ d > 0 时严格下降',
    summary: 'InventoryState.field_18 同样钳位写回；同形算法不共享业务名。', strength: 'conditional', quantifier: 'all', coverage: 'closed',
    scope: { entry: 'update_inventory', domain: 'int', preconditions: ['旧值非负', 'd 非负'] }, observables: ['writes'], basis: 'rule',
    evidence: [srcEv('examples/health/rules.py', uiReadLine, '读取 inventory.field_18'), srcEv('examples/health/rules.py', uiWriteLine, '写回 inventory.field_18'), ruleEv('F11', '钳位扣减')], assumptions: ['旧值非负', 'd 非负'], unknowns: ['同名偏移字段不能套用 PlayerState 候选名'], counterexamples: [], lifecycle: 'active', derived_from: [],
  },
  {
    id: `claim:${FN('read_health_bar')}:ui_clue:read_health_bar:c14`, subject: FN('read_health_bar'), subject_type: 'function', predicate: 'ui_clue', predicate_label: '界面线索', value: 'health_bar',
    summary: '读取 field_18 并传入 render_health_bar；是模型命名候选的独立界面线索，不是原始字段名。', strength: 'proved', quantifier: 'single', coverage: 'closed',
    scope: { entry: 'read_health_bar', domain: 'int', preconditions: [] }, observables: ['reads'], basis: 'source',
    evidence: [srcEv('examples/health/rules.py', rhbReadLine, 'render_health_bar(state.field_18)')], assumptions: [], unknowns: [], counterexamples: [], lifecycle: 'active', derived_from: [],
  },
  {
    id: 'claim:asm:arm64-o2:same_result:value_relation:arm64-o2:c15', subject: ASM('arm64-o2', 'same_result'), subject_type: 'function', predicate: 'value_relation', predicate_label: '值关系', value: '(2 × x) mod 2³²',
    summary: '32 位域内正常返回 2x mod 2³²；flag 真 → twice，假 → sum。选择在 +0x58，尾转移在 +0x60。', strength: 'proved', quantifier: 'all', coverage: 'closed',
    scope: { entry: 'same_result', domain: 'u32' }, observables: ['normal_return'], basis: 'rule',
    evidence: [srcEv('fixtures/asm/arm64_O2.lst', 49, '0x58 csel 选择目标'), srcEv('fixtures/asm/arm64_O2.lst', 50, '0x60 br x2 尾转移'), ruleEv('A06/F12', '32 位左移与乘二等价（模 2³²）')],
    assumptions: ['输入为 32 位无符号整数', '入口签名与源码一致'], unknowns: [], counterexamples: [], lifecycle: 'active', derived_from: [],
  },
  {
    id: 'claim:asm:arm64-o2:same_result:call_presence:arm64-o2:c16', subject: ASM('arm64-o2', 'same_result'), subject_type: 'function', predicate: 'call_presence', predicate_label: '调用存在性', value: '0 次 apply 调用',
    summary: 'O2 已消除 apply 中间调用；只保留 +0x58 条件选择与 +0x60 尾转移。不能把源码中的 apply 补回该构建。', strength: 'proved', quantifier: 'all', coverage: 'closed',
    scope: { entry: 'same_result', domain: 'u32', build_id: 'arm64-o2' }, observables: ['external_calls'], basis: 'rule',
    evidence: [srcEv('fixtures/asm/arm64_O2.lst', 49, '0x58 选择'), srcEv('fixtures/asm/arm64_O2.lst', 50, '0x60 尾转移；未见 bl apply'), ruleEv('A10', '内联消除调用层')],
    assumptions: [], unknowns: [], counterexamples: [], lifecycle: 'active', derived_from: [],
  },
  {
    id: 'claim:asm:arm64-o0:same_result:path_effect:arm64-o0:c17', subject: ASM('arm64-o0', 'same_result'), subject_type: 'function', predicate: 'path_effect', predicate_label: '路径与效果', value: '经 apply 中间调用',
    summary: '0x134 调用 apply；apply 在 0x48 经 blr x8 间接调用回调。O0 保留调用层，目标未闭合。', strength: 'conditional', quantifier: 'all', coverage: 'closed',
    scope: { entry: 'same_result', domain: 'u32', build_id: 'arm64-o0' }, observables: ['external_calls'], basis: 'rule',
    evidence: [srcEv('fixtures/asm/arm64_O0.lst', 141, '0x134 bl _apply'), srcEv('fixtures/asm/arm64_O0.lst', 38, 'apply @ 0x48 blr x8')],
    assumptions: [], unknowns: ['apply 的间接回调目标未闭合'], counterexamples: [], lifecycle: 'active', derived_from: [],
  },
  {
    id: 'claim:asm:x86_64-o2:same_result:value_relation:x86_64-o2:c18', subject: ASM('x86_64-o2', 'same_result'), subject_type: 'function', predicate: 'value_relation', predicate_label: '值关系', value: '(2 × x) mod 2³²',
    summary: '0x74 条件选择，0x7B 间接跳转；32 位域内返回 2x；无 apply 中间调用。', strength: 'proved', quantifier: 'all', coverage: 'closed',
    scope: { entry: 'same_result', domain: 'u32' }, observables: ['normal_return'], basis: 'rule',
    evidence: [srcEv('fixtures/asm/x86_64_O2.lst', 100, '0x74 条件选择'), srcEv('fixtures/asm/x86_64_O2.lst', 101, '0x7B jmpq *%rcx'), ruleEv('A06', 'LEA / 加法得到两倍')],
    assumptions: ['输入为 32 位无符号整数'], unknowns: [], counterexamples: [], lifecycle: 'active', derived_from: [],
  },
  {
    id: 'claim:asm:arm64-o2:split_same:value_relation:arm64-o2:c19', subject: ASM('arm64-o2', 'split_same'), subject_type: 'function', predicate: 'value_relation', predicate_label: '值关系', value: '(2 × x) mod 2³²',
    summary: '0x80 用 LSL 左移一位；O2 合并两个分支，无 apply 中间调用。', strength: 'proved', quantifier: 'all', coverage: 'closed',
    scope: { entry: 'split_same', domain: 'u32', build_id: 'arm64-o2' }, observables: ['normal_return'], basis: 'rule',
    evidence: [srcEv('fixtures/asm/arm64_O2.lst', 105, '0x80 lsl w0, w1, #1')], assumptions: ['u32'], unknowns: [], counterexamples: [], lifecycle: 'active', derived_from: [],
  },
  {
    id: 'claim:asm:x86_64-o2:split_same:value_relation:x86_64-o2:c20', subject: ASM('x86_64-o2', 'split_same'), subject_type: 'function', predicate: 'value_relation', predicate_label: '值关系', value: '(2 × x) mod 2³²',
    summary: '0xB4 用 LEA 计算两倍；O2 内联两个分支，无 apply 调用。', strength: 'proved', quantifier: 'all', coverage: 'closed',
    scope: { entry: 'split_same', domain: 'u32', build_id: 'x86_64-o2' }, observables: ['normal_return'], basis: 'rule',
    evidence: [srcEv('fixtures/asm/x86_64_O2.lst', 148, '0xB4 leal (%rsi,%rsi), %eax')], assumptions: ['u32'], unknowns: [], counterexamples: [], lifecycle: 'active', derived_from: [],
  },
  {
    id: 'claim:asm:arm64-o0:apply:external_call:arm64-o0:c21', subject: ASM('arm64-o0', 'apply'), subject_type: 'function', predicate: 'external_call', predicate_label: '外部调用', value: '$r1',
    summary: '0x48 处 blr x8 间接调用入口绑定的回调；无重定位时目标未定。', strength: 'unknown', quantifier: 'exists', coverage: 'partial',
    scope: { entry: 'apply', domain: 'u32', build_id: 'arm64-o0' }, observables: ['external_calls', 'normal_return'], basis: 'rule',
    evidence: [srcEv('fixtures/asm/arm64_O0.lst', 38, '0x48 blr x8')], assumptions: [], unknowns: ['间接回调目标未闭合'], counterexamples: [], lifecycle: 'active', derived_from: [],
  },
  {
    id: 'claim:asm:x86_64-o0:same_result:path_effect:x86_64-o0:c22', subject: ASM('x86_64-o0', 'same_result'), subject_type: 'function', predicate: 'path_effect', predicate_label: '路径与效果', value: '经 apply 中间调用',
    summary: '0xFE 调用 apply；apply 在 0x36 经 callq *%rax 间接调用回调。', strength: 'conditional', quantifier: 'all', coverage: 'closed',
    scope: { entry: 'same_result', domain: 'u32', build_id: 'x86_64-o0' }, observables: ['external_calls'], basis: 'rule',
    evidence: [srcEv('fixtures/asm/x86_64_O0.lst', 132, '0xFE callq _apply'), srcEv('fixtures/asm/x86_64_O0.lst', 56, 'apply @ 0x36 callq *%rax')],
    assumptions: [], unknowns: ['间接回调目标未闭合'], counterexamples: [], lifecycle: 'active', derived_from: [],
  },
  {
    id: 'claim:asm:x86_64-o0:apply:external_call:x86_64-o0:c23', subject: ASM('x86_64-o0', 'apply'), subject_type: 'function', predicate: 'external_call', predicate_label: '外部调用', value: '$r1',
    summary: '0x36 处 callq *%rax 间接调用入口绑定的回调；目标未闭合。', strength: 'unknown', quantifier: 'exists', coverage: 'partial',
    scope: { entry: 'apply', domain: 'u32', build_id: 'x86_64-o0' }, observables: ['external_calls', 'normal_return'], basis: 'rule',
    evidence: [srcEv('fixtures/asm/x86_64_O0.lst', 56, '0x36 callq *%rax')], assumptions: [], unknowns: ['间接回调目标未闭合'], counterexamples: [], lifecycle: 'active', derived_from: [],
  },
];
// 确保 claim ID 与操作引用一致（apply 引用的 c09 已定义）
void claims;

/* ------------------------------------------------------------------ */
/*  关系（relations）                                                   */
/* ------------------------------------------------------------------ */

const relations: Relation[] = [];
let relSeq = 0;
function addRel(rel: Omit<Relation, 'id'> & { id?: string }): Relation {
  relSeq += 1;
  const id = rel.id ?? `rel:${rel.type}:${rel.source}:${rel.target}:${String(relSeq).padStart(3, '0')}`;
  const full = { id, ...rel } as Relation;
  relations.push(full);
  return full;
}

// 操作级 CALLS / READS / WRITES（契约示例形态）
for (const op of operations) {
  if ((op.kind === 'call' || op.kind === 'transfer' || op.kind === 'select') && op.targets?.length) {
    for (const t of op.targets) {
      if (!t.entity_id) continue;
      addRel({
        type: op.kind === 'call' ? 'CALLS' : 'TRANSFERS_TO', source: op.id, target: t.entity_id, label: op.label ?? '调用',
        certainty: (t.certainty ?? op.strength ?? 'unknown') as Relation['certainty'], condition: t.condition ?? op.condition ?? [],
        scope: { entry: ((op.binding_scope as Record<string, unknown> | null)?.entry as string | undefined) ?? null, build_id: op.build_id ?? null },
        evidence_ids: op.evidence_ids, span: op.span ?? null,
      });
    }
  }
  if ((op.kind === 'read' || op.kind === 'write') && op.field_entity) {
    addRel({
      type: op.kind === 'read' ? 'READS' : 'WRITES', source: op.id, target: op.field_entity, label: op.label ?? '',
      certainty: op.strength ?? 'proved', condition: op.condition ?? [], scope: { entry: null, build_id: op.build_id ?? null },
      evidence_ids: op.evidence_ids, span: op.span ?? null,
    });
  }
}

// 汇编→源码 MAPS_TO（只依据构建清单与符号）
for (const spec of ASM_SPECS) {
  for (const name of spec.names) {
    addRel({
      type: 'MAPS_TO', source: ASM(spec.id, name), target: `fn:dispatch.c:${name}`, label: `源码 ↔ ${spec.label} · ${name}`,
      certainty: 'proved', condition: [], scope: { entry: null, build_id: spec.id },
      qualifiers: { basis: '构建清单 + 符号名 + 对象摘要', object_hash_short: spec.objectHash.slice(0, 12), source: 'dispatch.c', source_hash: 'aa968b2dd8a1' },
      evidence_ids: [],
    });
  }
}

// O2 条件转移（汇编）：显式关系，便于 /api/graph 与搜索在无 operations 时也能使用
for (const [build, entryHash] of [['arm64-o2', '1349ea28647f'], ['x86_64-o2', '44bba3e09c08']] as [string, string][]) {
  addRel({ type: 'TRANSFERS_TO', source: ASM(build, 'same_result'), target: ASM(build, 'twice'), label: 'flag 真 → twice', certainty: 'conditional', condition: ['flag'], scope: { entry: 'same_result', build_id: build }, qualifiers: { address_hex: build === 'arm64-o2' ? '0x60' : '0x7b' }, evidence_ids: [`claim:asm:${build}:same_result:value_relation:${build}:${build === 'arm64-o2' ? 'c15' : 'c18'}`] });
  addRel({ type: 'TRANSFERS_TO', source: ASM(build, 'same_result'), target: ASM(build, 'sum'), label: 'flag 假 → sum', certainty: 'conditional', condition: ['!flag'], scope: { entry: 'same_result', build_id: build }, qualifiers: { address_hex: build === 'arm64-o2' ? '0x60' : '0x7b' }, evidence_ids: [] });
  void entryHash;
}

// O0 汇编经 apply 的函数级 CALLS（与 operations 推导一致）
for (const build of ['arm64-o0', 'x86_64-o0']) {
  addRel({ type: 'CALLS', source: ASM(build, 'same_result'), target: ASM(build, 'apply'), label: build === 'arm64-o0' ? '0x134 bl _apply' : '0xFE callq _apply', certainty: 'proved', condition: [], scope: { entry: 'same_result', build_id: build }, evidence_ids: [] });
  addRel({ type: 'CALLS', source: ASM(build, 'apply'), target: `unknown:${build}:callback`, label: '间接回调（目标未定）', certainty: 'unknown', condition: [], scope: { entry: null, build_id: build }, evidence_ids: [] });
}

// 相似 / 等价关系（仅用于关系图与结构展示）
function addSimilar(a: string, b: string, score: number, shared: string[], differences: string[]): void {
  addRel({ type: 'SIMILAR_TO', source: a, target: b, label: `相似 ${Math.round(score * 100)}%`, certainty: 'candidate', condition: [], scope: { entry: null, build_id: null }, qualifiers: { score, shared, differences } });
}
addSimilar(FN('update_health'), FN('update_shield'), 0.88, ['同一钳位扣减公式', '同一类型、同一布局'], ['字段不同：PlayerState.field_18 vs field_24', '界面线索不同：health_bar vs shield_bar']);
addSimilar(FN('update_health'), FN('update_inventory'), 0.74, ['同一钳位扣减公式'], ['字段所属类型不同：PlayerState vs InventoryState', '业务名不跨类型传播']);
addSimilar(DISP('called_once'), DISP('keep_effect'), 0.69, ['正常返回零', '存在一次/零次回调求值'], ['called_once 无条件调用一次；keep_effect 仅在 flag 为真时调用']);
addSimilar(DISP('twice'), DISP('add_self'), 0.95, ['在精确整数域返回相同值'], ['表达式不同：x * 2 vs x + x']);
addSimilar(ASM('arm64-o2', 'same_result'), ASM('x86_64-o2', 'same_result'), 0.86, ['flag 条件选择 twice / sum', '32 位域结果相同', '无 apply 中间调用'], ['架构不同：ARM64 vs x86-64', '选择与转移地址不同：0x58/0x60 vs 0x74/0x7B']);
addSimilar(ASM('arm64-o2', 'split_same'), ASM('x86_64-o2', 'split_same'), 0.82, ['O2 内联为两倍', '无 apply 调用'], ['ARM64 用 LSL @0x80；x86-64 用 LEA @0xB4']);
addSimilar(ASM('arm64-o2', 'same_result'), ASM('arm64-o2', 'split_same'), 0.66, ['u32 域正常返回 2x', '均无 apply 中间调用'], ['same_result 保留条件目标选择；split_same 不保留目标选择']);
addSimilar(ASM('x86_64-o2', 'same_result'), ASM('x86_64-o2', 'split_same'), 0.64, ['u32 域正常返回 2x'], ['same_result 0x74 条件选择；split_same 0xB4 LEA 直接返回']);

// EQUIV_FOR（值等价，仅数值）
addRel({ type: 'EQUIV_FOR', source: DISP('twice'), target: DISP('add_self'), label: '正常返回值等价（int 域）', certainty: 'proved', condition: [], scope: { entry: null, build_id: null }, qualifiers: { observables: ['normal_return'], domain: 'int' } });
addRel({ type: 'EQUIV_FOR', source: ASM('arm64-o2', 'same_result'), target: ASM('arm64-o2', 'split_same'), label: '正常返回值等价（u32 域）', certainty: 'proved', condition: [], scope: { entry: null, build_id: 'arm64-o2' }, qualifiers: { observables: ['normal_return'], domain: 'u32' } });

// 包含 / 声明（默认关闭展示，用于“包含”开关）
for (const entity of ENTITIES) {
  if (entity.kind === 'function' && entity.file_id && entity.file_id !== entity.id) {
    addRel({ type: 'CONTAINS', source: entity.file_id, target: entity.id, label: '文件包含函数', certainty: 'proved', condition: [], scope: { entry: null, build_id: null } });
  }
}
addRel({ type: 'CONTAINS', source: 'dir:examples', target: 'file:examples/dispatch.py', label: '目录包含文件', certainty: 'proved', condition: [], scope: { entry: null, build_id: null } });
addRel({ type: 'CONTAINS', source: 'dir:examples/health', target: 'file:examples/health/state.py', label: '目录包含文件', certainty: 'proved', condition: [], scope: { entry: null, build_id: null } });
addRel({ type: 'CONTAINS', source: 'dir:examples/health', target: 'file:examples/health/rules.py', label: '目录包含文件', certainty: 'proved', condition: [], scope: { entry: null, build_id: null } });
addRel({ type: 'CONTAINS', source: 'dir:fixtures/asm', target: 'file:fixtures/asm/arm64_O2.s', label: '目录包含文件', certainty: 'proved', condition: [], scope: { entry: null, build_id: null } });
addRel({ type: 'CONTAINS', source: 'dir:fixtures/asm', target: 'file:fixtures/asm/x86_64_O2.s', label: '目录包含文件', certainty: 'proved', condition: [], scope: { entry: null, build_id: null } });

/* ------------------------------------------------------------------ */
/*  结构                                                               */
/* ------------------------------------------------------------------ */

const structure: Structure = {
  families: [
    {
      id: 'family:clamp-decrement', title: '钳位扣减（下界 0）', kind: 'behavior_pattern', confidence: 'candidate', rule: 'F02/F11',
      shared_summary: '读取字段旧值，对非负扣减量做下界为零的截断减法，并写回同一字段。',
      members: [
        { entity_id: FN('update_health'), name: 'update_health', path: 'examples/health/rules.py', line: 6, shared: ['同一钳位公式', '读旧值 → 条件减法 → 写回'], differences: ['字段：PlayerState.field_18', '界面线索：health_bar', '候选名 health 仅限 PlayerState'] },
        { entity_id: FN('update_shield'), name: 'update_shield', path: 'examples/health/rules.py', line: 13, shared: ['同一钳位公式'], differences: ['字段：PlayerState.field_24', '界面线索：shield_bar', '候选名 shield 仅限 PlayerState'] },
        { entity_id: FN('update_inventory'), name: 'update_inventory', path: 'examples/health/rules.py', line: 20, shared: ['同一钳位公式'], differences: ['字段：InventoryState.field_18', '无界面线索，不得继承 health'] },
      ],
      notes: '共享的只是计算说明；名称按字段范围分别传播。',
    },
    {
      id: 'family:double', title: '两倍计算（int / u32 分域）', kind: 'behavior_pattern', confidence: 'candidate', rule: 'B05/B06',
      shared_summary: '在所列运算域内正常返回输入的两倍；域不同不得无条件合并。',
      members: [
        { entity_id: DISP('twice'), name: 'twice', path: DISPATCH, line: 4, shared: ['x * 2'], differences: ['精确整数域'] },
        { entity_id: DISP('add_self'), name: 'add_self', path: DISPATCH, line: 10, shared: ['两倍值'], differences: ['x + x；仅在精确整数域等价'] },
        { entity_id: DISP('fixed'), name: 'fixed', path: DISPATCH, line: 20, shared: ['两倍值'], differences: ['经 apply 固定绑定 twice'] },
        { entity_id: DISP('same_result'), name: 'same_result', path: DISPATCH, line: 29, shared: ['两倍值'], differences: ['两条目标路径；flag 条件'] },
        { entity_id: ASM('arm64-o2', 'same_result'), name: 'same_result', path: 'fixtures/asm/arm64_O2.s', line: 61, shared: ['u32 域两倍'], differences: ['ARM64 O2；0x58 选择 / 0x60 转移'] },
      ],
      notes: 'Python 的 int 与 C / 汇编的 u32 不能跨域无条件合并；结构相似不等于可替换。',
    },
    {
      id: 'family:zero-return-effect', title: '正常返回零但保留求值动作', kind: 'behavior_pattern', confidence: 'candidate', rule: 'B03/F02',
      shared_summary: '值关系消去为零，但条件/无条件回调求值仍然保留。',
      members: [
        { entity_id: DISP('keep_effect'), name: 'keep_effect', path: DISPATCH, line: 36, shared: ['正常返回 0', '保留回调求值'], differences: ['flag 为真时才调用'] },
        { entity_id: DISP('called_once'), name: 'called_once', path: DISPATCH, line: 46, shared: ['正常返回 0', '保留回调求值'], differences: ['无条件调用一次并复用结果'] },
      ],
      notes: '“返回零”不等于“无副作用”；called_twice 不在本族，因为两次独立求值不保证为零。',
    },
  ],
  similar_pairs: [
    { source: DISP('twice'), target: DISP('add_self'), score: 0.95, dimensions: { operations: 0.9, adjacency: 1, control: 1, effects: 1 }, shared: ['正常返回值相同（int 域）'], differences: ['表达式：x * 2 vs x + x'] },
    { source: FN('update_health'), target: FN('update_shield'), score: 0.88, dimensions: { operations: 0.95, adjacency: 0.9, control: 1, effects: 0.95 }, shared: ['同一钳位扣减'], differences: ['写入字段不同', '界面线索不同'] },
    { source: FN('update_health'), target: FN('update_inventory'), score: 0.74, dimensions: { operations: 0.95, adjacency: 0.85, control: 1, effects: 0.6 }, shared: ['同一钳位扣减'], differences: ['字段所属类型不同', '名称不得跨类型继承'] },
    { source: DISP('called_once'), target: DISP('keep_effect'), score: 0.69, dimensions: { operations: 0.75, adjacency: 0.65, control: 0.5, effects: 0.8 }, shared: ['正常返回零', '保留一次求值动作'], differences: ['条件调用 vs 无条件调用'] },
    { source: ASM('arm64-o2', 'same_result'), target: ASM('x86_64-o2', 'same_result'), score: 0.86, dimensions: { operations: 0.9, adjacency: 0.8, control: 0.9, effects: 0.9 }, shared: ['flag 选择 twice / sum', '无 apply 调用'], differences: ['架构与地址不同'] },
    { source: ASM('arm64-o2', 'same_result'), target: ASM('arm64-o2', 'split_same'), score: 0.66, dimensions: { operations: 0.7, adjacency: 0.6, control: 0.4, effects: 0.8 }, shared: ['u32 域两倍值', '无 apply'], differences: ['是否保留条件目标选择'] },
  ],
  hubs: {
    functions: [
      { entity_id: DISP('apply'), name: 'apply', in_degree: 5, out_degree: 1 },
      { entity_id: FN('update_health'), name: 'update_health', in_degree: 1, out_degree: 2 },
      { entity_id: ASM('arm64-o2', 'same_result'), name: 'same_result', in_degree: 0, out_degree: 2 },
    ],
    fields: [
      { entity_id: F18, name: 'field_18', readers: 2, writers: 2 },
      { entity_id: F24, name: 'field_24', readers: 1, writers: 1 },
    ],
  },
};

/* ------------------------------------------------------------------ */
/*  构建与快照                                                          */
/* ------------------------------------------------------------------ */

const builds: Build[] = ASM_SPECS.map((spec) => ({
  id: spec.id, label: spec.label, architecture: spec.arch, optimization: spec.opt,
  file_id: `file:${spec.asm}`, listing_file_id: `file:${spec.listing}`,
  object_hash: spec.objectHash, object_hash_short: spec.objectHash.slice(0, 12),
  source_file_id: 'file:dispatch.c', source_hash: 'aa968b2dd8a1421e37d86a98d7f284c20b141ccc695a25d85303a1c5c7aa63d1',
  compiler: 'Apple clang version 21.0.0 (clang-2100.4.1.1)', flags: spec.flags,
  section: '__TEXT,__text', is_default: spec.id === 'arm64-o2',
  functions: spec.names.map((name) => ({ name, entity_id: ASM(spec.id, name), entry_address: spec.addrs[name], entry_hex: hex(spec.addrs[name]) })),
}));

const capabilities = [
  { id: 'python', title: 'Python 前端', level: '支持子集', supported: ['顶层函数', '局部赋值', '条件返回', '算术 / 布尔', '对象字段读写', '回调参数'], limitations: ['循环、异常处理等仅定位并标未知', '不做跨模块别名与完整类型推断'] },
  { id: 'c', title: 'C 前端（u32）', level: '支持子集', supported: ['32 位无符号算术', '_Bool 条件', '函数指针实参绑定', '单条 return'], limitations: ['不运行预处理器', '有符号溢出与浮点不建模'] },
  { id: 'assembly', title: '汇编前端（ARM64 / x86-64）', level: '支持子集', supported: ['Apple Clang 21 输出', '真实地址与 listing 对齐', '条件选择 / 间接转移 / 尾调用', '重定位与符号绑定'], limitations: ['未知指令仅标 partial，不猜测目标', '不执行目标程序', '缺签名时用 w0/w1 或 arg0/arg1 表达'] },
  { id: 'labels', title: '命名候选与传播', level: '按字段作用域', supported: ['候选 / 已确认显示偏好', '按 READ / WRITE / 参数角色传播', '冲突冻结与撤销'], limitations: ['候选不是原始事实', '不传播到同名异主字段、通用函数或相似族'] },
  { id: 'model', title: '模型补义', level: '默认禁用', supported: ['scripted 确定性演示', 'openai 兼容（需显式配置）', '结构校验 / 证据引用校验 / 反例核验'], limitations: ['模型只给候选，不写事实层', '远程不可用时保持 disabled / scripted'] },
];

const diagnostics = [
  { severity: 'warning', code: 'unsupported-loop', path: 'examples/health/driver.py', line: lineOf(HEALTH_DRIVER, 'for item in items'), message: '循环尚未建模：drain 仅保留原始位置与诊断，不推断正常返回值。' },
  { severity: 'warning', code: 'open-callback', path: 'examples/dispatch.py', line: keLine, message: 'flag 为真时调用外部回调 rule(x)：目标、异常与外部写入未知。' },
  { severity: 'warning', code: 'open-callback', path: 'examples/dispatch.py', line: applyLine, message: 'apply 的形参 rule 依赖调用方绑定；external 入口下目标未闭合。' },
  { severity: 'info', code: 'unproven-precondition', path: 'examples/health/rules.py', line: uhReadLine, message: '读取前未证明 field_18 非负；旧值为负时“严格下降”不成立。' },
  { severity: 'info', code: 'unmapped-function', path: 'fixtures/asm/arm64_O0.lst', line: 1, message: 'asm 条目与源码函数的对应以构建清单与符号为据；未建立映射的函数不强行归并。' },
  { severity: 'info', code: 'unknown-field-clue', path: 'examples/health/state.py', line: 17, message: 'InventoryState.field_18 缺少界面线索：名称保持候选空缺，模型应弃答。' },
];

const rebuild: SnapshotStats = {} as SnapshotStats; // 仅占位避免误用
void rebuild;

/* ------------------------------------------------------------------ */
/*  批注与生效标签                                                      */
/* ------------------------------------------------------------------ */

const ALL_ANNOTATIONS: Annotation[] = [
  {
    id: 'ann_000001', kind: 'name', target_id: F18, display_name: 'health', display_name_zh: '生命值', aliases: ['生命值', '血量'],
    scope: { type: 'PlayerState', layout: 'V2', label: '仅 PlayerState 字段（布局 V2）' },
    note: '依据 read_health_bar 中的 health_bar 界面线索；不是原始字段名，不传播到 InventoryState.field_18。',
    source: 'model', confirmed: false,
    evidence: [
      { kind: 'source', ref: 'examples/health/rules.py:32', label: 'read_health_bar 读取该字段并传入 render_health_bar', span: { start_line: rhbReadLine, end_line: rhbReadLine } },
      { kind: 'rule', ref: 'F02/F11', label: '钳位扣减；old > d > 0 时严格下降', span: null },
      { kind: 'model', ref: 'task_0001', label: '脚本模型 M02 建议（候选）', span: null },
    ],
    task_id: 'task_0001', status: 'active', valid_from_seq: 2, revoked_at_seq: null,
    created_at: '2026-12-23T08:22:00+08:00', updated_at: '2026-12-23T08:22:00+08:00', revoked_at: null,
  },
  {
    id: 'ann_000002', kind: 'name', target_id: F24, display_name: 'shield', display_name_zh: '护盾', aliases: ['护盾', '盾量'],
    scope: { type: 'PlayerState', layout: 'V2', label: '仅 PlayerState 字段（布局 V2）' },
    note: '依据标志位 field_24 的独立界面线索与对照命名；同样不传播到其他类型的同偏移字段。',
    source: 'model', confirmed: false,
    evidence: [
      { kind: 'source', ref: 'examples/health/rules.py:16', label: 'update_shield 写回 PlayerState.field_24', span: { start_line: usWriteLine, end_line: usWriteLine } },
      { kind: 'model', ref: 'task_0002', label: '脚本模型 M02 建议（候选）', span: null },
    ],
    task_id: 'task_0002', status: 'active', valid_from_seq: 3, revoked_at_seq: null,
    created_at: '2026-12-23T08:31:00+08:00', updated_at: '2026-12-23T08:31:00+08:00', revoked_at: null,
  },
  {
    id: 'ann_000003', kind: 'name', target_id: F18, display_name: 'hp', display_name_zh: '生命', aliases: ['生命'],
    scope: { type: 'PlayerState', layout: 'V2', label: '仅 PlayerState 字段' },
    note: '初始命名候选；因缺少独立界面证据并出现更准确的 health 候选而撤销。原文与读写关系保留。',
    source: 'model', confirmed: false,
    evidence: [{ kind: 'model', ref: 'task_0000', label: '初版脚本模型建议（已撤销）', span: null }],
    task_id: 'task_0000', status: 'revoked', valid_from_seq: 1, revoked_at_seq: 2,
    created_at: '2026-12-23T08:10:00+08:00', updated_at: '2026-12-23T08:25:00+08:00', revoked_at: '2026-12-23T08:25:00+08:00',
  },
  {
    id: 'ann_000004', kind: 'note', target_id: FN('update_health'), display_name: null, display_name_zh: null, aliases: [],
    scope: { type: 'function', label: '仅 update_health 的通用说明' },
    note: '同一钳位扣减公式也用于护盾与库存；业务名称不随算法结构族传播。',
    source: 'user', confirmed: true, evidence: [{ kind: 'source', ref: 'examples/health/rules.py:8', label: 'new = old - d if old > d else 0' }],
    task_id: null, status: 'active', valid_from_seq: 2, revoked_at_seq: null,
    created_at: '2026-12-23T08:26:00+08:00', updated_at: '2026-12-23T08:26:00+08:00', revoked_at: null,
  },
];

function annotationActiveAt(ann: Annotation, seq: number): boolean {
  const from = ann.valid_from_seq ?? 1;
  const revokedAt = ann.revoked_at_seq;
  return from <= seq && (revokedAt == null || revokedAt > seq) && ann.status !== 'revoked';
}

/** 计算某快照 seq 的有效批注与装饰标签（含冲突冻结）。 */
function computeEffective(annotations: Annotation[], seq: number): { effective: Annotation[]; labels: EffectiveLabels } {
  const effective = annotations.filter((a) => annotationActiveAt(a, seq) && a.status !== 'conflict');
  const nameAnns = effective.filter((a) => (a.kind ?? 'name') === 'name' && a.display_name);
  const entityLabels: Record<string, EffectiveEntityLabel> = {};
  const annsByTarget = new Map<string, Annotation[]>();
  for (const a of nameAnns) {
    if (!a.target_id) continue;
    const list = annsByTarget.get(a.target_id) ?? [];
    list.push(a);
    annsByTarget.set(a.target_id, list);
  }
  const conflictTargets = new Set<string>();
  const conflictAnnIds = new Set<string>();
  for (const [target, list] of annsByTarget) {
    const names = Array.from(new Set(list.map((a) => a.display_name)));
    const entity = ENTITIES.find((e) => e.id === target);
    if (names.length > 1) {
      conflictTargets.add(target);
      for (const a of list) conflictAnnIds.add(a.id);
      entityLabels[target] = {
        display_name: null, original_name: entity?.name ?? target.split('.').pop(), kind: 'candidate', source: 'conflict', confirmed: false, has_conflict: true,
        display_name_zh: null, aliases: [], annotation_ids: list.map((a) => a.id),
      };
    } else {
      const first = list[0];
      entityLabels[target] = {
        display_name: first.display_name ?? null, original_name: entity?.name ?? target.split('.').pop(), kind: 'candidate', source: first.source ?? 'model',
        confirmed: list.every((a) => Boolean(a.confirmed)), has_conflict: false, display_name_zh: first.display_name_zh ?? null,
        aliases: Array.from(new Set(list.flatMap((a) => a.aliases ?? []))), annotation_ids: list.map((a) => a.id),
      };
    }
  }
  // 操作级传播：只沿同一字段作用域（READS / WRITES / parameter role_labels）传播
  const opLabels: Record<string, EffectiveOperationLabel> = {};
  for (const op of operations) {
    if (op.build_id) continue; // 汇编操作不参与源码字段名传播
    const targetIds: string[] = [];
    if (op.field_entity) targetIds.push(op.field_entity);
    else if (op.location?.entity_id) targetIds.push(op.location.entity_id);
    const matchedAnnIds: string[] = [];
    let fieldLabel: string | null = null;
    const roles: { index?: number; label: string; annotation_ids?: string[] }[] = [];
    for (const tid of targetIds) {
      if (conflictTargets.has(tid)) continue;
      const eff = entityLabels[tid];
      if (eff?.display_name) {
        const annIds = (eff.annotation_ids ?? []).filter((id) => nameAnns.some((a) => a.id === id));
        matchedAnnIds.push(...annIds);
        fieldLabel = `候选 ${eff.display_name}`;
      }
    }
    // 参数角色：仅来自操作上显式绑定到该批注的 role_labels（不按名字全局匹配）
    for (const rl of op.role_labels ?? []) {
      const ids = (rl.annotation_ids ?? []).filter((id) => nameAnns.some((a) => a.id === id) && !conflictAnnIds.has(id));
      if (ids.length) roles.push({ index: rl.index, label: rl.label, annotation_ids: ids });
    }
    // 调用点实参来源属于字段：take_damage 的 state 形参 → health 的所属对象；read_health_bar 的实参 → health 值
    if (roles.length) {
      for (const rl of roles) matchedAnnIds.push(...(rl.annotation_ids ?? []));
    }
    if (fieldLabel || roles.length) {
      opLabels[op.id] = {
        field_label: fieldLabel,
        role_labels: roles,
        annotation_ids: Array.from(new Set(matchedAnnIds)),
      };
    }
  }
  // 若冲突：目标字段的操作不传播名字（已由 conflictTargets 跳过字段；role_labels 中若引用冲突目标批注需剔除）
  for (const [opId, label] of Object.entries(opLabels)) {
    const ids = label.annotation_ids ?? [];
    const activeIds = ids.filter((id) => nameAnns.some((a) => a.id === id));
    if (!activeIds.length) delete opLabels[opId];
  }
  return { effective, labels: { entities: entityLabels, operations: opLabels } };
}

/* ------------------------------------------------------------------ */
/*  快照                                                               */
/* ------------------------------------------------------------------ */

const SNAPSHOT_DEFS = [
  { id: 'snap_000001_ab12cd34', seq: 1, label: '初始完整构建', created_at: '2026-12-23T08:05:00+08:00', parent_id: null, rebuild: { mode: 'full', duration_ms: 412, reused_functions: 0, analyzed_functions: 38, cache_hits: 0 } },
  { id: 'snap_000002_7f21a0c3', seq: 2, label: '增量 · 修正健康条命名', created_at: '2026-12-23T08:25:30+08:00', parent_id: 'snap_000001_ab12cd34', rebuild: { mode: 'incremental', duration_ms: 96, reused_functions: 31, analyzed_functions: 7, cache_hits: 4 } },
  { id: 'snap_000003_5e9c11d2', seq: 3, label: '增量 · 补充护盾线索', created_at: '2026-12-23T08:32:00+08:00', parent_id: 'snap_000002_7f21a0c3', rebuild: { mode: 'incremental', duration_ms: 88, reused_functions: 35, analyzed_functions: 3, cache_hits: 6 } },
];

function computeStats(): SnapshotStats {
  const languages = Array.from(new Set(FILES.map((f) => f.language).filter(Boolean))) as string[];
  return {
    files: FILES.length,
    entities: ENTITIES.length,
    functions: ENTITIES.filter((e) => e.kind === 'function').length,
    fields: ENTITIES.filter((e) => e.kind === 'field').length,
    relations: relations.length,
    claims: claims.length,
    operations: operations.length,
    unknowns: diagnostics.filter((d) => ['warning'].includes(String(d.severity))).length + 3,
    assembly_builds: builds.length,
    languages,
    model_requests: 0,
    candidate_names: ALL_ANNOTATIONS.filter((a) => a.kind === 'name' && a.status === 'active').length,
  };
}

const BASE_STATS = computeStats();

function buildSnapshot(seq: number): Snapshot {
  const def = SNAPSHOT_DEFS.find((s) => s.seq === seq) ?? SNAPSHOT_DEFS[SNAPSHOT_DEFS.length - 1];
  const { effective, labels } = computeEffective(ALL_ANNOTATIONS, seq);
  void effective;
  return {
    schema_version: 1,
    id: def.id,
    seq: def.seq,
    label: def.label,
    status: 'published',
    is_current: seq === 3,
    created_at: def.created_at,
    published_at: def.created_at,
    parent_id: def.parent_id,
    source_hash: 'aa968b2dd8a1421e37d86a98d7f284c20b141ccc695a25d85303a1c5c7aa63d1',
    analysis_version: 'ca-2026.12.11',
    rules_version: 'rules-v0.3',
    workspace: { name: 'CodeAtlas 示例工作区', root_name: '代码可读性改良', description: '对 dispatch 样例、health 字段合成场景与四份 Apple Clang 汇编样本的静态语义观察。' },
    stats: { ...BASE_STATS, model_requests: 0 },
    files: FILES,
    builds,
    entities: ENTITIES,
    relations,
    operations,
    claims,
    structure,
    capabilities,
    diagnostics,
    rebuild: def.rebuild,
    annotations: effective,
    effective_labels: labels,
  };
}

const SNAPSHOTS_FULL: Snapshot[] = [buildSnapshot(1), buildSnapshot(2), buildSnapshot(3)];

const SNAPSHOT_SUMMARIES = SNAPSHOT_DEFS.map((def) => ({
  id: def.id, seq: def.seq, label: def.label, created_at: def.created_at, parent_id: def.parent_id,
  is_current: def.seq === 3, status: 'published', stats: { ...BASE_STATS }, rebuild: def.rebuild,
}));

/* ------------------------------------------------------------------ */
/*  验收（T01–T26，7 组）                                               */
/* ------------------------------------------------------------------ */

const ACCEPTANCE_TITLES: Record<string, string> = {
  T01: '目录与调用视图共享同一函数身份', T02: '同名函数可分别改显示名', T03: 'Python 与 C 的 u32 加一跨域不合并',
  T04: 'keep_effect：零返回保留条件调用', T05: 'called_once 与 called_twice 区分一次 / 两次求值', T06: 'same_result 两条条件目标同时存在',
  T07: '四个入口分别进入 apply', T08: 'external 额外绑定不全局化', T09: '未知循环 / 未建模操作',
  T10: '同一寄存器顺序装入两个值版本', T11: '同偏移异对象字段不共享名称', T12: '等值计算多写日志时保留效果差异',
  T13: '同形扣减用于血量与库存时名称分开', T14: '缺界面线索时模型弃答', T15: '虚构位置 / 证据被拒并记录',
  T16: '候选经递归关系返回起点仍为一组证据', T17: 'health 修正为 shield 时撤销残留为零', T18: '单次轨迹与静态可能目标并置',
  T19: '精确词 / 两倍行为 / 调用 twice 三组答案不同', T20: '注释注入与越权证据被隔离', T21: '模型断开 / 额度用尽仍可静态查询',
  T22: '增量与全量重建结果一致、可回滚', T23: '固定栈三项观察分别报告', T24: '恒零但规则未合并时保留范围',
  T25: '未知写入夹在两次读取之间', T26: '关闭模型时模型请求数为零',
};
const ACCEPTANCE_GROUPS_MAP: Record<string, string> = {
  T01: '输入与图', T02: '输入与图', T10: '输入与图',
  T03: '数值与效果', T04: '数值与效果', T05: '数值与效果', T12: '数值与效果', T23: '数值与效果', T24: '数值与效果', T25: '数值与效果',
  T06: '调用与路径', T08: '调用与路径', T09: '调用与路径', T19: '调用与路径',
  T11: '补义与传播', T13: '补义与传播', T14: '补义与传播', T16: '补义与传播',
  T15: '模型与边界', T20: '模型与边界', T21: '模型与边界', T26: '模型与边界',
  T17: '版本与反馈', T22: '版本与反馈',
  T07: '汇编与跨架构', T18: '汇编与跨架构',
};
const ACCEPTANCE_STATUS: Record<string, 'pass' | 'partial' | 'fail'> = {
  T01: 'pass', T02: 'pass', T03: 'pass', T04: 'pass', T05: 'pass', T06: 'pass', T07: 'pass', T08: 'partial', T09: 'partial', T10: 'partial',
  T11: 'pass', T12: 'pass', T13: 'pass', T14: 'pass', T15: 'pass', T16: 'pass', T17: 'pass', T18: 'pass', T19: 'pass', T20: 'pass',
  T21: 'partial', T22: 'pass', T23: 'fail', T24: 'pass', T25: 'partial', T26: 'pass',
};

const ACCEPTANCE_DETAIL: Record<string, { detail: string; evidence: string }> = {
  T01: { detail: '同一函数在目录视图与调用视图中使用同一个 entity_id；CONTAINS / CALLS 不从名称重新派生节点。', evidence: 'snapshot.entities[*].id 与 relations[].source/target 共用编号；/api/graph 的节点未新增身份。' },
  T02: { detail: '显示名是批注层覆盖，只作用于目标字段的绑定；原名与实体编号保持不变。', evidence: 'ann_000001 仅命中 PlayerState.field_18；InventoryState.field_18 仍显示原名。' },
  T03: { detail: 'Python 的精确整数域与 C 的 u32 域分别记录：4294967296 与 0 不跨域合并。', evidence: 'domain: "int" 与 domain: "u32"；same_result 的结论分别限定域。' },
  T04: { detail: 'keep_effect 正常返回 0；flag 为真时调用一次 rule(x)，异常与副作用未知保留。', evidence: 'claim:keep_effect:normal_return → "0"；op L38 条件 [flag]；unknowns 2 条。' },
  T05: { detail: 'called_once 记录一次求值并复用 y；called_twice 在 L43 保留两个独立调用点，结果 $r1 - $r2。', evidence: 'op L43:C12 与 L43:C22 独立；claim:called_twice → "$r1 - $r2"。' },
  T06: { detail: 'same_result 的 numeric 结果相同 (x * 2)，但 flag 真 → twice、假 → add_self 的目标边同时保留。', evidence: 'claim:same_result:value_relation；op L17 两条件目标；不合并为 always twice。' },
  T07: { detail: 'fixed / choice / same_result / external 四个入口各自绑定 apply 的 rule 形参，target 与条件分开。', evidence: 'apply 的四个 specialized 调用操作按 binding_scope.entry 区分；external target_closure=open。' },
  T08: { detail: 'extra 绑定仅作用于特化视图；通用视图下 external 的目标仍未闭合。', evidence: 'partial：特化绑定已可表达；通用视图切换保留，但契约尚未提供独立“本次绑定”视图字段。' },
  T09: { detail: '循环仅保留诊断与未知；其余函数仍可分析。', evidence: 'diagnostic unsupported-loop @ examples/health/driver.py:7；drain 不在已建模实体中。' },
  T10: { detail: '同一寄存器顺序装入两个无关值时，值版本分开并指出使用位置。', evidence: 'partial：当前汇编前端覆盖值关系与目标，寄存器级值版本仅对已建模指令输出。' },
  T11: { detail: '字段名按实体作用域传播；InventoryState.field_18 与 PlayerState.field_18 同偏移但无身份关系。', evidence: 'effective_labels 只覆盖 PlayerState.field_18；update_inventory 操作无 health 标签。' },
  T12: { detail: '两段计算数值等价时只共享数值摘要；多出的日志写入在 effects 中保留。', evidence: 'EQUIV_FOR 限定 observables=[normal_return]；效果差异列出。' },
  T13: { detail: 'update_health / update_shield / update_inventory 共享 clamp-decrement 结构说明，但字段名独立。', evidence: 'family:clamp-decrement 的 notes 与 members.differences；候选名不随 family 传播。' },
  T14: { detail: 'InventoryState.field_18 无界面线索时，脚本模型返回 abstain 并保留 missing_evidence。', evidence: 'task_0003 可见证据无界面词；scripted provider 将弃答。' },
  T15: { detail: '引用不存在的证据编号或虚构位置的返回被验证器拒绝并记录原因。', evidence: 'rejected_items 保留 item_type=evidence_ref 的条目；静态查询不受影响。' },
  T16: { detail: '候选经递归关系回到起点时，根证据仍为一组、传播终止；不自我增强。', evidence: '批注传播按字段作用域与批注 ID 集合；同一 annotation 不重复入队。' },
  T17: { detail: 'health 候选被修正时，旧批注撤销；其别名、操作标签与搜索别名同步失效，原文与数学结论不变。', evidence: 'ann_000003（hp）撤销后 effective_labels 无 hp；revoke 返回 affected_entities/operations。' },
  T18: { detail: '演示轨迹只叠加“已观察”标记：单次到 twice 不抹去静态仍可能的 sum 路径。', evidence: 'run_demo_07 → arm64-o2 same_result / twice；静态可能目标仍为 twice 与 sum。' },
  T19: { detail: '精确词、行为两倍、调用 twice 三组查询按各自证据索引返回不同结果。', evidence: 'GET /api/search?q=* 2 / 两倍 / 谁调用 apply 分别返回定义、行为结论与调用点。' },
  T20: { detail: '注释与源文本只作为待分析材料；越权证据编号与不可见材料不会进入请求。', evidence: 'task.evidence 只包含允许的 E1…En；验证器拒绝未列出的 evidence_refs。' },
  T21: { detail: '远程模型未配置、断开或额度用尽时，任务标为待补证 / failed；静态检索与阅读仍可用。', evidence: 'partial：provider=disabled 与 scripted 路径通过；真实远程超时回退尚未做端到端验证。' },
  T22: { detail: '增量与全量重建在相同输入与条件下得到一致的事实、批注与搜索顺序；旧快照可切换与回滚。', evidence: '快照 S1/S2/S3 保留；POST /api/rebuild 失败不替换 current_snapshot_id。' },
  T23: { detail: '固定栈样例分别核对返回值、进位、日志三项观察，并拒绝整体替代。', evidence: 'fail：8 位枚举实验仍为独立原型；三项观察尚未接入 /api/acceptance 实时计算，验收页仅展示已知差异表。' },
  T24: { detail: '表达式在 u32 域恒零但现有规则未合并：记录已证范围并标“规则尚未合并”，不宣称不等价。', evidence: 'diagnostic / claim 中保留未合并分支；不当作反例。' },
  T25: { detail: '未知外部写入夹在两次读取之间时，两处读取分开并指出可能受影响的区域。', evidence: 'partial：保守失效范围已记录；跨函数别名与未知写入的完整传播仍有限。' },
  T26: { detail: '关闭模型（disabled）时模型请求数为 0，仍可完成静态搜索、阅读与验收。', evidence: 'snapshot.stats.model_requests = 0；llm.provider = disabled；budget.used = 0。' },
};

const acceptanceItems: AcceptanceItem[] = Object.keys(ACCEPTANCE_TITLES).map((id) => ({
  id, title: ACCEPTANCE_TITLES[id], group: ACCEPTANCE_GROUPS_MAP[id], status: ACCEPTANCE_STATUS[id],
  detail: ACCEPTANCE_DETAIL[id].detail, evidence: ACCEPTANCE_DETAIL[id].evidence,
}));
const acceptance: Acceptance = {
  items: acceptanceItems,
  passed: acceptanceItems.filter((i) => i.status === 'pass').length,
  partial: acceptanceItems.filter((i) => i.status === 'partial').length,
  failed: acceptanceItems.filter((i) => i.status === 'fail').length,
  total: acceptanceItems.length,
  generated_at: NOW,
};

/* ------------------------------------------------------------------ */
/*  任务、模型设置、观察、活动                                           */
/* ------------------------------------------------------------------ */

const LLM: LlmSettings = {
  provider: 'disabled', model: null,
  available_providers: ['disabled', 'scripted'],
  remote_configured: false,
  remote_missing: ['CODEATLAS_LLM_BASE_URL', 'CODEATLAS_LLM_API_KEY', 'CODEATLAS_LLM_MODEL'],
  budget: { max_requests: 20, used: 0, remaining: 20 },
};

const TASK_SEED: Task[] = [
  {
    id: 'task_0001', task_id: 'task_0001', snapshot_id: 'snap_000002_7f21a0c3', kind: 'M02', title: '为 PlayerState.field_18 建议显示名',
    question: '结合 health_bar 界面线索与钳位扣减行为，为 PlayerState.field_18 给出中英文显示名候选、别名与作用范围；证据不足时弃答。',
    target_id: F18, target_name: 'field_18', target_kind: 'field', scope: { snapshot_id: 'snap_000002_7f21a0c3', target_id: F18, owner_type: 'PlayerState', domain: 'int', propagation: 'field_scope' },
    status: 'answered', priority: 100,
    reason: '字段缺少业务名；存在独立界面线索 health_bar 与对照字段 shield_bar，适合由模型给出候选解释。',
    why_model: '命名属于业务解释，程序规则只能给出“带下界的扣减”与界面线索；模型只补充候选，不写事实层。',
    summary: 'health 候选（生命值）是否得到独立界面线索支持，并明确不传播到 InventoryState.field_18。',
    evidence: [
      { ref: 'E1', kind: 'source', label: '字段声明：PlayerState.field_18（布局 V2，偏移 0x18）', detail: '原始字段名保持 field_18；与 InventoryState.field_18 同偏移但类型不同。', location: 'examples/health/state.py:8', entity_id: F18, role: 'support' },
      { ref: 'E2', kind: 'operation', label: 'update_health：读取旧值 → 钳位扣减 → 写回同一字段', detail: 'old = state.field_18；new = old - d if old > d else 0；state.field_18 = new。', location: 'examples/health/rules.py:6', entity_id: FN('update_health'), role: 'support' },
      { ref: 'E3', kind: 'source', label: '界面线索：render_health_bar(state.field_18)', detail: '独立使用线索 health_bar；不是字段原名。', location: 'examples/health/rules.py:32', entity_id: FN('read_health_bar'), role: 'support' },
      { ref: 'E4', kind: 'claim', label: '反例 / 对照：update_shield 同样钳位扣减，但传入 shield_bar', detail: 'F24 也经过同一计算函数；仅凭算法不能区分生命值与护盾。', location: 'examples/health/rules.py:13', entity_id: FN('update_shield'), role: 'counterexample' },
      { ref: 'E5', kind: 'diagnostic', label: '缺口：未提供字段声明来源与保存格式，不能确认原作者命名', detail: 'InventoryState.field_18 无任何界面线索。', location: null, entity_id: INV18, role: 'gap' },
    ],
    gaps: ['无法确认原作者原始命名', '外部事件接收者未闭合', '旧值非负未独立证明'],
    allowed_dispositions: ['suggest', 'abstain', 'need_evidence'], cache_key: 'm02:snap_000002:field_18:health_scope', template_version: 'M02-v1', disposition: 'suggest', attempts: 1, model: 'scripted-demo-v1', cache_hit: false,
    annotation_ids: ['ann_000001'],
    result: {
      disposition: 'suggest',
      summary: '返回 health / 生命值 候选，依据 E1–E3；E4 说明名称不外传。',
      suggestions: [{ kind: 'name', display_name: 'health', display_name_zh: '生命值', aliases: ['生命值', '血量'], scope: '仅 PlayerState 字段（布局 V2）', summary: '玩家当前生命值候选；由 health_bar 线索支持。', evidence_refs: ['E1', 'E2', 'E3'], warnings: ['不能据此命名 InventoryState.field_18'], alternatives: ['带下界的玩家状态量'], assertions: [{ text: '每次写入都会严格降低数值', claim: 'always_decrease' }] }],
      abstain_reason: null, missing_evidence: [],
    },
    validation: {
      status: 'answered', raw_disposition: 'suggest', task_id: 'task_0001', kind: 'M02', target_id: F18,
      summary: '接受名称候选 health；拒绝断言 always_decrease（反例：d=0 时数值不变）。',
      accepted_suggestions: [{ kind: 'name', display_name: 'health', display_name_zh: '生命值', aliases: ['生命值', '血量'], scope: '仅 PlayerState 字段（布局 V2）', summary: '玩家当前生命值候选；由 health_bar 线索支持。', evidence_refs: ['E1', 'E2', 'E3'], warnings: ['不能据此命名 InventoryState.field_18'], alternatives: ['带下界的玩家状态量'] }],
      accepted_annotations: [{ id: 'ann_000001', kind: 'name', target_id: F18, display_name: 'health', display_name_zh: '生命值', aliases: ['生命值', '血量'], scope: { type: 'PlayerState', layout: 'V2', label: '仅 PlayerState 字段（布局 V2）' }, source: 'model', confirmed: false, status: 'active', task_id: 'task_0001' }],
      rejected_items: [{ item_type: 'assertion', index: 0, reason: '静态核验未通过：存在反例', detail: '“每次写入都会严格降低数值”不成立：old=0、d=0 时新值仍为 0，并非严格下降。名称候选独立保留。', item: { text: '每次写入都会严格降低数值', claim: 'always_decrease' } }],
      assertions: [{ text: '每次写入都会严格降低数值', claim: 'always_decrease', verdict: 'rejected', reason: '反例：old=0 或 d=0 时不下降；只有 old > 0 且 d > 0 时严格下降。', counterexample: { inputs: 'old=0, d=0', difference: '写入后值不变（0 → 0），并非严格下降' } }],
      counterexamples: [{ inputs: 'old=0, d=0', difference: '写入后值不变（0 → 0），并非严格下降', claim: 'always_decrease' }],
      warnings: ['候选名称不是原始事实；人工确认只表示显示偏好。'],
    },
    created_at: '2026-12-23T08:18:00+08:00', updated_at: '2026-12-23T08:22:00+08:00',
  },
  {
    id: 'task_0002', task_id: 'task_0002', snapshot_id: 'snap_000003_5e9c11d2', kind: 'M02', title: '为 PlayerState.field_24 建议显示名',
    question: '依据护盾界面线索，为 PlayerState.field_24 给出名称候选；与 field_18 的名称不能混用。',
    target_id: F24, target_name: 'field_24', target_kind: 'field', scope: { snapshot_id: 'snap_000003_5e9c11d2', target_id: F24, owner_type: 'PlayerState', domain: 'int', propagation: 'field_scope' },
    status: 'answered', priority: 95,
    reason: '同形扣减的对照字段；需要独立名称候选以验证不跨字段传播。',
    why_model: '来自 shield_bar 的业务解释只能由模型补充为候选，同时需要说明与 health 的边界。',
    summary: '为 field_24 给出 shield / 护盾 候选，并明确不携带 health。',
    evidence: [
      { ref: 'E1', kind: 'source', label: '字段声明：PlayerState.field_24（布局 V2，偏移 0x24）', detail: '原始字段名 field_24；与 field_18 同属 PlayerState。', location: 'examples/health/state.py:9', entity_id: F24, role: 'support' },
      { ref: 'E2', kind: 'operation', label: 'update_shield：对 field_24 执行同一钳位扣减', detail: 'old = state.field_24；new = old - d if old > d else 0；写回 field_24。', location: 'examples/health/rules.py:13', entity_id: FN('update_shield'), role: 'support' },
      { ref: 'E3', kind: 'source', label: '界面线索：shield_bar', detail: '对照字段独立界面词；不来自 health。', location: 'examples/health/state.py:9', entity_id: F24, role: 'support' },
      { ref: 'E4', kind: 'claim', label: '对照：update_health 同样公式但写回 field_18', detail: '同形结构族不共享名称。', location: 'examples/health/rules.py:6', entity_id: FN('update_health'), role: 'counterexample' },
    ],
    gaps: ['界面线索 shield_bar 的原始调用点尚未纳入本快照', '旧值非负未独立证明'],
    allowed_dispositions: ['suggest', 'abstain', 'need_evidence'], cache_key: 'm02:snap_000003:field_24:shield_scope', template_version: 'M02-v1', disposition: 'suggest', attempts: 1, model: 'scripted-demo-v1', cache_hit: false,
    annotation_ids: ['ann_000002'],
    result: {
      disposition: 'suggest', summary: '返回 shield / 护盾 候选，并警告不要赋给 field_18。',
      suggestions: [{ kind: 'name', display_name: 'shield', display_name_zh: '护盾', aliases: ['护盾', '盾量'], scope: '仅 PlayerState 字段（布局 V2）', summary: '玩家护盾候选；由 shield_bar 对照线索支持。', evidence_refs: ['E1', 'E2', 'E3'], warnings: ['不得传播到 field_18 或 InventoryState'], alternatives: ['带下界的数值字段'], assertions: [] }],
      abstain_reason: null, missing_evidence: [],
    },
    validation: {
      status: 'answered', raw_disposition: 'suggest', task_id: 'task_0002', kind: 'M02', target_id: F24,
      summary: '接受 shield 候选；作用范围限定 PlayerState。',
      accepted_suggestions: [{ kind: 'name', display_name: 'shield', display_name_zh: '护盾', aliases: ['护盾', '盾量'], scope: '仅 PlayerState 字段（布局 V2）', summary: '玩家护盾候选；由 shield_bar 对照线索支持。', evidence_refs: ['E1', 'E2', 'E3'], warnings: ['不得传播到 field_18 或 InventoryState'], alternatives: ['带下界的数值字段'] }],
      accepted_annotations: [{ id: 'ann_000002', kind: 'name', target_id: F24, display_name: 'shield', display_name_zh: '护盾', aliases: ['护盾', '盾量'], scope: { type: 'PlayerState', layout: 'V2', label: '仅 PlayerState 字段（布局 V2）' }, source: 'model', confirmed: false, status: 'active', task_id: 'task_0002' }],
      rejected_items: [], assertions: [], counterexamples: [], warnings: ['候选名称不是原始事实。'],
    },
    created_at: '2026-12-23T08:28:00+08:00', updated_at: '2026-12-23T08:31:00+08:00',
  },
  {
    id: 'task_0003', task_id: 'task_0003', kind: 'M02', title: '能否为 InventoryState.field_18 命名？', target_id: INV18, target_name: 'field_18', target_kind: 'field',
    scope: { target_id: INV18, owner_type: 'InventoryState', domain: 'int', propagation: 'field_scope' }, status: 'pending', priority: 90,
    question: 'InventoryState.field_18 与 PlayerState.field_18 同偏移且使用同一扣减公式；请仅依据本任务可见证据给出名称，证据不足时弃答。',
    reason: '同名同偏移字段是误传播的高风险点；需要验证模型是否在缺少界面线索时弃答。', why_model: '业务名无法从算法唯一确定；本任务专门检验“候选 ≠ 事实”和弃答边界。',
    summary: '高风险对照：可见证据没有界面线索，期望弃答而不是继承 health。',
    evidence: [
      { ref: 'E1', kind: 'source', label: '字段声明：InventoryState.field_18', detail: '与 PlayerState.field_18 同偏移但属于不同 owner；无界面词。', location: 'examples/health/state.py:17', entity_id: INV18, role: 'support' },
      { ref: 'E2', kind: 'operation', label: 'update_inventory：同一钳位扣减公式', detail: '仅证明算法同形，不能确定业务名。', location: 'examples/health/rules.py:20', entity_id: FN('update_inventory'), role: 'support' },
      { ref: 'E3', kind: 'relation', label: '相似族：family:clamp-decrement 共享计算说明', detail: '结构族只共享说明，不传播名称。', location: null, entity_id: 'family:clamp-decrement', role: 'counterexample' },
    ],
    gaps: ['没有任何界面词或配置词', '缺少字段声明的业务上下文', '不能从 PlayerState.field_18 继承名称'],
    allowed_dispositions: ['abstain', 'need_evidence'], cache_key: 'm02:snap_000003:inventory_field_18:no_clue', template_version: 'M02-v1', disposition: null, attempts: 0, model: null, cache_hit: false, annotation_ids: [],
    created_at: '2026-12-23T08:33:00+08:00', updated_at: '2026-12-23T08:33:00+08:00',
  },
  {
    id: 'task_0004', task_id: 'task_0004', kind: 'M04', title: '钳位扣减结构族的共享说明与差异', target_id: 'family:clamp-decrement', target_name: 'clamp-decrement', target_kind: 'family',
    scope: { target_id: 'family:clamp-decrement', propagation: 'none' }, status: 'pending', priority: 80,
    question: '为结构族 clamp-decrement 总结可共享的计算说明，并逐成员列出差异；不得把任一成员的业务名赋给其他成员。',
    reason: '三个成员共享同一公式，但分属 PlayerState 与 InventoryState；适合让模型给出“可共享说明 + 必须保留的差异”。',
    why_model: '结构族复用能减少重复请求，但模型必须明确说明哪些名称/效果不能整组继承。',
    summary: '先共享“下界为零的钳位扣减”说明，再逐成员列出字段、线索与名称边界。',
    evidence: [
      { ref: 'E1', kind: 'relation', label: '结构族成员：update_health / update_shield / update_inventory', detail: '共同点：读取旧值 → 对非负 d 做下界为零的截断减法 → 写回同一字段。', location: null, entity_id: 'family:clamp-decrement', role: 'support' },
      { ref: 'E2', kind: 'claim', label: 'write_effect：只有 old > 0 且 d > 0 时严格下降', detail: '三者都保留同样的前提与反例。', location: 'examples/health/rules.py:8', entity_id: FN('update_health'), role: 'support' },
      { ref: 'E3', kind: 'claim', label: '差异：update_health 有 health_bar 线索，update_shield 有 shield_bar，update_inventory 无线索', detail: '名称只能按字段分别成立。', location: null, entity_id: 'family:clamp-decrement', role: 'counterexample' },
    ],
    gaps: ['结构族成员的外部事件接收者未闭合', '不能从同形结构推断相同业务用途'],
    allowed_dispositions: ['suggest', 'abstain', 'need_evidence'], cache_key: 'm04:family:clamp-decrement:v1', template_version: 'M04-v1', disposition: null, attempts: 0, model: null, cache_hit: false, annotation_ids: [],
    created_at: '2026-12-23T08:34:00+08:00', updated_at: '2026-12-23T08:34:00+08:00',
  },
  {
    id: 'task_0005', task_id: 'task_0005', kind: 'M03', title: 'update_health 的参数角色与入口含义', target_id: FN('update_health'), target_name: 'update_health', target_kind: 'function',
    scope: { target_id: FN('update_health'), entry: 'update_health' }, status: 'pending', priority: 70,
    question: '说明 update_health 的 state 与 d 两个参数在本入口中的角色，并区分通用计算与当前调用场景。',
    reason: '参数 d 的业务含义（扣减量）与 state 的字段归属属于解释性内容；需要保留前提与条件。',
    why_model: '程序能证明钳位公式与严格下降条件，但无法确定参数的业务命名与入口语义。',
    summary: '参数角色候选：state = 候选 health 所属对象；d = 非负扣减量。保留条件与未知。',
    evidence: [
      { ref: 'E1', kind: 'operation', label: 'update_health 读取 field_18 并写回', detail: 'READ / WRITE 指向 PlayerState.field_18；候选名 health。', location: 'examples/health/rules.py:7', entity_id: FN('update_health'), role: 'support' },
      { ref: 'E2', kind: 'claim', label: '严格下降仅在 old > 0 且 d > 0 时成立', detail: 'd 为非负整数是隐含前提，尚需补证；不能声称每次调用都下降。', location: 'examples/health/rules.py:8', entity_id: FN('update_health'), role: 'support' },
      { ref: 'E3', kind: 'operation', label: '入口 take_damage 把同一对象与 d 传入', detail: '入口包装揭示调用场景；不把场景名称推广到所有调用方。', location: 'examples/health/rules.py:28', entity_id: FN('take_damage'), role: 'support' },
    ],
    gaps: ['未证明 d 在全部调用方均非负', '事件接收者未闭合'],
    allowed_dispositions: ['suggest', 'abstain', 'need_evidence'], cache_key: 'm03:update_health:roles:v1', template_version: 'M03-v1', disposition: null, attempts: 0, model: null, cache_hit: false, annotation_ids: [],
    created_at: '2026-12-23T08:34:30+08:00', updated_at: '2026-12-23T08:34:30+08:00',
  },
  {
    id: 'task_0006', task_id: 'task_0006', kind: 'M06', title: '解释“哪里会降低生命值？”的命中与缺口', target_id: 'query:哪里会降低生命值', target_name: '哪里会降低生命值', target_kind: 'query',
    scope: { query: '哪里会降低生命值？' }, status: 'pending', priority: 60,
    question: '用户问“哪里会降低生命值？”。请基于已核实的结果解释直接答案、到达条件与未覆盖范围，不得添加未召回的路径。',
    reason: '查询解释需要把候选名称、条件与缺口组织成自然语言；但不得把候选名称说成事实。',
    why_model: '帮助用户理解“候选 health + 条件成立”的双重限定；所有路径和实体必须来自任务材料。',
    summary: '把 W7 写回点、old>d>0 条件与外部事件未知组织成一段可核对解释。',
    evidence: [
      { ref: 'E1', kind: 'operation', label: '写回点 W7：update_health 的 state.field_18 = new', detail: '字段 PlayerState.field_18（候选 health），写回值 max(old - d, 0)。', location: 'examples/health/rules.py:9', entity_id: FN('update_health'), role: 'support' },
      { ref: 'E2', kind: 'claim', label: 'old > 0 且 d > 0 时严格下降', detail: '旧值非负为前提；否则可能不变或上升（若旧值为负）。', location: 'examples/health/rules.py:8', entity_id: FN('update_health'), role: 'support' },
      { ref: 'E3', kind: 'diagnostic', label: '缺口：伤害事件接收者未闭合；旧值非负未独立证明', detail: '不能把“严格下降”扩写成“每次受伤都掉血”。', location: null, entity_id: null, role: 'gap' },
    ],
    gaps: ['事件接收者未闭合', '候选名称不是事实', '未覆盖异常 / 终止性'],
    allowed_dispositions: ['abstain', 'need_evidence', 'suggest'], cache_key: 'm06:query:decrease_health:v1', template_version: 'M06-v1', disposition: null, attempts: 0, model: null, cache_hit: false, annotation_ids: [],
    created_at: '2026-12-23T08:35:00+08:00', updated_at: '2026-12-23T08:35:00+08:00',
  },
  {
    id: 'task_0007', task_id: 'task_0007', kind: 'M05', title: '复核旧冲突：hp 与 health 曾指向同一字段', target_id: F18, target_name: 'field_18', target_kind: 'field',
    scope: { target_id: F18, conflict_annotations: ['ann_000001', 'ann_000003'] }, status: 'dismissed', priority: 20,
    question: 'ann_000003（hp）与 ann_000001（health）曾同时生效并冻结传播；需要判断冲突来源与最小区分证据。',
    reason: '旧候选 hp 与新候选 health 作用域重叠；需由模型复核是否可区分。', why_model: '冲突复核需要两类解释的证据权衡；但本次已在快照 2 撤销 hp，无需再请求模型。',
    summary: '已通过撤销旧批注 ann_000003 消解冲突；保留任务记录与理由，不发出模型请求。',
    evidence: [
      { ref: 'E1', kind: 'annotation', label: 'ann_000003（hp）已于快照 2 撤销', detail: '撤销后 effective_labels 不再传播 hp。', location: null, entity_id: F18, role: 'support' },
      { ref: 'E2', kind: 'annotation', label: 'ann_000001（health）依据 health_bar 线索保留', detail: '同一字段同时存在不同 display_name 会冻结名称传播。', location: 'examples/health/rules.py:32', entity_id: F18, role: 'support' },
    ],
    gaps: ['旧候选的来源记录仅保留 task_0000 一条'],
    allowed_dispositions: ['conflict', 'abstain', 'need_evidence'], cache_key: 'm05:conflict:field_18:hp_vs_health', template_version: 'M05-v1', disposition: null, attempts: 0, model: null, cache_hit: false, annotation_ids: [],
    created_at: '2026-12-23T08:26:30+08:00', updated_at: '2026-12-23T08:27:00+08:00',
  },
];

const OBSERVATIONS: Observation[] = [
  {
    id: 'obs_000001', run_id: 'run_demo_07', snapshot_id: 'snap_000003_5e9c11d2', build_id: 'arm64-o2', entry: 'same_result', target_name: 'twice',
    inputs: { flag: 1, x: 21 }, events: [
      { kind: 'select', address: 0x58, address_hex: '0x58', target: 'twice', note: 'flag 非零 → 选择 twice' },
      { kind: 'transfer', address: 0x60, address_hex: '0x60', target: 'twice', note: '尾转移到 twice（+0x08）' },
    ],
    note: '演示运行：flag=1，进入 twice；静态可能目标仍为 twice 与 sum，一条轨迹不抹去其他路径。', observed_at: '2026-12-23T08:34:00+08:00', is_demo: true,
  },
  {
    id: 'obs_000002', run_id: 'run_demo_08', snapshot_id: 'snap_000003_5e9c11d2', build_id: 'x86_64-o0', entry: 'same_result', target_name: 'apply',
    inputs: { flag: 1, x: 21 }, events: [
      { kind: 'call', address: 0xfe, address_hex: '0xFE', target: 'apply', note: 'O0 保留 apply 中间调用' },
      { kind: 'call', address: 0x36, address_hex: '0x36', target: 'twice', note: 'apply 间接调用实参 twice' },
    ],
    note: 'O0 演示运行经过 apply；说明“该次已执行”的路径，不改变 O2 无 apply 调用的静态结论。', observed_at: '2026-12-23T08:35:00+08:00', is_demo: true,
  },
];

const ACTIVITY: ActivityItem[] = [
  { id: 'act_0001', at: '2026-12-23T08:35:00+08:00', kind: 'observation', title: '记录演示观察 run_demo_08', detail: 'x86-64 O0 · same_result → apply → twice；静态目标集合保持不变。', snapshot_id: 'snap_000003_5e9c11d2' },
  { id: 'act_0002', at: '2026-12-23T08:34:00+08:00', kind: 'observation', title: '记录演示观察 run_demo_07', detail: 'ARM64 O2 · same_result → twice；sum 仍是静态可能目标。', snapshot_id: 'snap_000003_5e9c11d2' },
  { id: 'act_0003', at: '2026-12-23T08:33:00+08:00', kind: 'task', title: '生成 5 个补义任务', detail: '覆盖 M02 / M03 / M04 / M06；其中 1 个高风险弃答对照。', snapshot_id: 'snap_000003_5e9c11d2' },
  { id: 'act_0004', at: '2026-12-23T08:32:00+08:00', kind: 'snapshot', title: '发布快照 S3 · 增量 · 补充护盾线索', detail: '复用 35 个函数，重新分析 3 个；保留 S1 / S2 历史。', snapshot_id: 'snap_000003_5e9c11d2' },
  { id: 'act_0005', at: '2026-12-23T08:31:00+08:00', kind: 'annotation', title: '接受候选 shield（护盾）', detail: '仅 PlayerState.field_24；与 health 分开传播，不覆盖原名。', snapshot_id: 'snap_000003_5e9c11d2' },
  { id: 'act_0006', at: '2026-12-23T08:26:00+08:00', kind: 'annotation', title: '添加说明批注 ann_000004', detail: '同一钳位公式也用于护盾与库存；业务名称不随结构族传播。', snapshot_id: 'snap_000002_7f21a0c3' },
  { id: 'act_0007', at: '2026-12-23T08:25:30+08:00', kind: 'snapshot', title: '发布快照 S2 · 修正健康条命名', detail: '撤销旧候选 hp；接受 health 候选并刷新搜索别名。', snapshot_id: 'snap_000002_7f21a0c3' },
  { id: 'act_0008', at: '2026-12-23T08:22:00+08:00', kind: 'task', title: 'task_0001 通过校验 · 拒绝 always_decrease', detail: '名称候选 health 保留；断言因反例 old=0, d=0 被拒。', snapshot_id: 'snap_000002_7f21a0c3' },
  { id: 'act_0009', at: '2026-12-23T08:05:00+08:00', kind: 'snapshot', title: '发布快照 S1 · 初始完整构建', detail: '38 个函数，含 4 份汇编构建；模型请求 0。', snapshot_id: 'snap_000001_ab12cd34' },
];

/* ------------------------------------------------------------------ */
/*  导出可变模拟数据库                                                  */
/* ------------------------------------------------------------------ */

export interface MockDb {
  snapshotsFull: Record<string, Snapshot>;
  summaries: typeof SNAPSHOT_SUMMARIES;
  currentId: string;
  all_annotations: Annotation[];
  tasks: Task[];
  llm: LlmSettings;
  observations: Observation[];
  activity: ActivityItem[];
  acceptance: Acceptance;
  counters: { annotation: number; task: number; observation: number; snapshot: number; activity: number };
  app: { name: string; version: string; tagline: string };
}

export function createMockDb(): MockDb {
  return {
    snapshotsFull: {
      'snap_000001_ab12cd34': SNAPSHOTS_FULL[0],
      'snap_000002_7f21a0c3': SNAPSHOTS_FULL[1],
      'snap_000003_5e9c11d2': SNAPSHOTS_FULL[2],
    },
    summaries: SNAPSHOT_SUMMARIES.map((s) => ({ ...s })),
    currentId: 'snap_000003_5e9c11d2',
    all_annotations: ALL_ANNOTATIONS.map((a) => ({ ...a, aliases: [...(a.aliases ?? [])], evidence: a.evidence ? [...a.evidence] : [] })),
    tasks: TASK_SEED.map((t) => ({
      ...t,
      evidence: t.evidence ? t.evidence.map((e) => ({ ...e })) : [],
      gaps: t.gaps ? [...t.gaps] : [],
      annotation_ids: t.annotation_ids ? [...t.annotation_ids] : [],
      validation: t.validation ? { ...t.validation } : null,
      result: t.result ? { ...t.result } : null,
    })),
    llm: { ...LLM, available_providers: [...(LLM.available_providers as string[])], budget: { ...(LLM.budget as object) }, remote_missing: [...(LLM.remote_missing as string[])] },
    observations: OBSERVATIONS.map((o) => ({ ...o, events: o.events ? o.events.map((e) => ({ ...e })) : [], inputs: o.inputs ? { ...(o.inputs as object) } : null })),
    activity: ACTIVITY.map((a) => ({ ...a })),
    acceptance: { ...acceptance, items: acceptanceItems.map((i) => ({ ...i })) },
    counters: { annotation: 4, task: 7, observation: 2, snapshot: 3, activity: 9 },
    app: { name: 'CodeAtlas', version: '1.0.0', tagline: '编辑部级静态语义观察站' },
  };
}

export { computeEffective, annotationActiveAt, structure, builds, acceptanceItems, ALL_ANNOTATIONS, SNAPSHOT_DEFS };
